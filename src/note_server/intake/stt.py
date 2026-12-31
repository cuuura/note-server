"""녹음 받아쓰기와, 휴대폰 스크립트와의 대조.

받아쓰기는 로컬 AI와 같은 PC의 Ollama가 한다(모델만 다르다). 녹음은 집 밖으로 나가지 않는다.
받아쓰기 모델은 짧은 녹음(약 1분)만 잘 다루므로, 조용한 곳에서 잘라 한 조각씩 보낸다.
"""

from __future__ import annotations

import io
import os
import re
import wave
from array import array
from collections.abc import Iterator
from difflib import SequenceMatcher
from pathlib import Path

RATE = 16000
CHUNK = 55  # 초. 60초가 넘으면 정확도가 떨어진다
_CUT_FROM = 35  # 이 뒤에서 가장 조용한 곳을 찾아 자른다
_WIN = RATE // 5  # 0.2초
_QUIET = 80  # 가장 큰 구간도 이보다 작으면 말이 없는 조각(없는 말을 지어내지 않게 보내지 않는다)
SUFFIX = ".받아쓰기.txt"  # 원본 폴더에 <녹음 이름>.받아쓰기.txt로 둔다


class BadAudio(Exception):
    pass


def _levels(pcm: array) -> list[float]:
    """0.2초마다 평균 크기(8개에 하나만 본다)."""
    out = []
    for i in range(0, len(pcm) - _WIN + 1, _WIN):
        part = pcm[i:i + _WIN:8]
        out.append(sum(map(abs, part)) / len(part))
    return out


def _wav(pcm: array) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def pcm(path: Path, seconds: int = 30) -> Iterator[array]:
    """16kHz 모노로 푼 소리를 이 길이만큼씩. 끝의 0.2초 미만은 버린다."""
    buf = array("h")
    for part in _decode(path):
        buf.extend(part)
        if len(buf) >= seconds * RATE:
            yield buf[:seconds * RATE]
            del buf[:seconds * RATE]
    if len(buf) >= _WIN:
        yield buf


def _decode(path: Path) -> Iterator[array]:
    import av

    try:
        with av.open(str(path)) as c:
            if not c.streams.audio:
                raise BadAudio("소리가 없는 파일")
            rs = av.AudioResampler(format="s16", layout="mono", rate=RATE)

            def frames():
                for f in c.decode(c.streams.audio[0]):
                    yield from rs.resample(f)
                yield from rs.resample(None)

            for f in frames():
                part = array("h")
                part.frombytes(bytes(f.planes[0])[:f.samples * 2])
                yield part
    except (av.error.FFmpegError, OSError, ValueError) as e:
        raise BadAudio(f"녹음을 열 수 없음({type(e).__name__})") from e


def chunks(path: Path) -> Iterator[tuple[int, bytes | None]]:
    """(시작 초, 16kHz WAV). 말이 없는 조각은 WAV 자리에 None."""
    buf, start = array("h"), 0

    def piece(pcm: array) -> bytes | None:
        levels = _levels(pcm)
        return _wav(pcm) if levels and max(levels) >= _QUIET else None

    for part in _decode(path):
        buf.extend(part)
        while len(buf) >= CHUNK * RATE:
            lv = _levels(buf[_CUT_FROM * RATE:CHUNK * RATE])
            cut = _CUT_FROM * RATE + (lv.index(min(lv)) * _WIN + _WIN // 2)
            yield start // RATE, piece(buf[:cut])
            start += cut
            del buf[:cut]
    if len(buf) >= RATE // 2:
        yield start // RATE, piece(buf)


def stamp(sec: int) -> str:
    h, m, s = sec // 3600, sec // 60 % 60, sec % 60
    return f"[{h}:{m:02}:{s:02}]" if h else f"[{m:02}:{s:02}]"


_LOOP = re.compile(r"(\S.{0,40}?)(?:\s*\1){5,}")


def clean(text: str) -> str:
    """모델 답에서 받아쓴 글만. 앞의 언어 표시와 끝 표지를 떼고, 같은 말을 끝없이 되풀이한 것은 한 번으로 줄인다."""
    text = text.split("<asr_text>", 1)[-1]
    text = re.sub(r"<\|[^|>]*\|>|</?asr_text>", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return _LOOP.sub(r"\1 …", text[:4000])


# --- 스크립트와 대조 ---
_HEADER = re.compile(r"^\s*(?:화자|참석자|발신자|수신자|speaker)\s*\d*\s*:?\s*$|"
                     r"^\s*(?:화자|참석자|speaker)\s*\d+\s*[:(]?|"
                     r"[\[(]?(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)[\])]?", re.I | re.M)
_PH = re.compile(r"<(IP|ACCOUNT|PASSWORD|ID|KEY|CONN|OTHER)-\d+>")
_FILLER = {"네", "예", "어", "음", "아", "그", "저", "응", "뭐", "막", "이제", "그냥", "네네", "어어", "아아", "자"}
_MAX_VALUE_WORDS = 8

Word = tuple[int, int, str]  # 시작, 끝, 비교용 글


def _words(text: str) -> list[Word]:
    blank = _HEADER.sub(lambda m: " " * len(m.group(0)), text)
    out = []
    for m in re.finditer(r"\S+", blank):
        n = re.sub(r"[^\w<>-]", "", m.group()).lower()
        if n and n not in _FILLER:
            out.append((m.start(), m.end(), n))
    return out


def _ops(a: list[Word], b: list[Word]):
    sm = SequenceMatcher(None, [w[2] for w in a], [w[2] for w in b], autojunk=False)
    return sm.get_opcodes()


def similarity(a: str, b: str) -> float:
    """b(받아쓴 글)의 낱말 가운데 a에도 있는 비율. 같은 통화인지 어림잡는다."""
    wa, wb = {w[2] for w in _words(a)}, {w[2] for w in _words(b)}
    return len(wa & wb) / max(1, min(len(wa), len(wb)))


def cross_mask(script: str, heard: str, value) -> tuple[str, str]:
    """한쪽에서만 가린 값은 다른 쪽의 같은 자리도 가린다. value(자리표시자, 그 자리의 글) -> 넣을 자리표시자."""
    a, b = _words(script), _words(heard)
    edits: tuple[list, list] = ([], [])
    for op, i1, i2, j1, j2 in _ops(a, b):
        if op != "replace" or i2 - i1 > _MAX_VALUE_WORDS or j2 - j1 > _MAX_VALUE_WORDS:
            continue
        ta, tb = script[a[i1][0]:a[i2 - 1][1]], heard[b[j1][0]:b[j2 - 1][1]]
        pa, pb = _PH.search(ta), _PH.search(tb)
        if pa and not pb:
            edits[1].append((b[j1][0], b[j2 - 1][1], value(pa.group(0)[1:-1], tb)))
        elif pb and not pa:
            edits[0].append((a[i1][0], a[i2 - 1][1], value(pb.group(0)[1:-1], ta)))
    out = []
    for text, ed in ((script, edits[0]), (heard, edits[1])):
        for s, e, ph in reversed(ed):
            text = f"{text[:s]}<{ph}>{text[e:]}"
        out.append(text)
    return out[0], out[1]


# --- 뜻이 같은 표기 맞추기(다른 곳을 고를 때만 쓴다. 가리기는 적힌 그대로의 _words로 한다) ---
_SAID = re.compile(r"(?:네|넵|예|아|어|음|응|오|야|그|저|뭐|막|자|좀|이제|그냥|아니|오케이|에이|아유|아이고)+")  # 맞장구·군말
_SINO = {c: i for i, c in enumerate("영일이삼사오육칠팔구")} | {"공": 0, "륙": 6}
_TENS = {"십": 10, "백": 100, "천": 1000}
_NATIVE = {"한": 1, "하나": 1, "두": 2, "둘": 2, "세": 3, "셋": 3, "네": 4, "넷": 4, "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8,
           "아홉": 9, "열": 10, "열한": 11, "열두": 12, "스무": 20, "스물": 20}
_UNIT = ("시간|시|개월|개|번|명|분|병|달|살|돈|대|장|배|곳|군데|건|가지|주일|주|사람|잔|줄|차|년|월|일|초|원|호|층|프로|퍼센트|학기|학년|"
         "회|단계|점|등|급|킬로|미터|도|세|메가|기가|좌석|자리|권|쪽|페이지|팀")
_TAIL = ("(?:에서|에는|에|은|는|이|가|을|를|까지|부터|정도|쯤|이요|요|이에요|예요|이고|으로|로|의|도|만|짜리|입니다|이라서|인데|인가|이나|"
         "마다|동안|간|안|후|전|씩|당|이면|면|이라고|라고){0,4}")
_NUMBER = re.compile(
    rf"(?<!\w)(?:(?P<n>(?:\d+(?:[,.]\d+)*+|[영공일이삼사오육륙칠팔구십백천만억])++)|(?P<k>열\s?한|열\s?두|{'|'.join(sorted(_NATIVE, key=len, reverse=True))}))"
    rf"(?:\s?(?P<u>{_UNIT}))?(?P<r>{_TAIL})(?!\w)")
_SAME = ((re.compile("이야기"), "얘기"), (re.compile("되어"), "돼"), (re.compile("하여"), "해"), (re.compile("니깐"), "니까"),
         (re.compile("^(?:거|것|건|게|걸)(?:은|는|이|가|을|를)?$"), "거"), (re.compile("것"), "거"), (re.compile("^그치$"), "그렇지"),
         (re.compile("^(?:네|니|너)가$"), "네가"), (re.compile("^니네"), "너네"), (re.compile("같애"), "같아"))
_JOSA = re.compile(r"(?<=\w\w)(?:으로|은|는|이|가|을|를|로)$")
_THIS = {"이", "이거", "이건", "이게", "그거", "그건", "그게", "저거", "한"}  # 가리키는 말만 다르면 뜻은 같다
_NOT = re.compile(r"안|못|말고|없\w*|아니\w+|않\w*")  # 한쪽에만 있으면 뜻이 뒤집히는 말


def _amount(text: str) -> str:
    """'25만', '이십오만', '3만5천' -> 값. 자릿수 말이 없으면 불러 준 숫자로 본다(일이삼 -> 123)."""
    parts = re.findall(r"\d+(?:\.\d+)?|.", text.replace(",", ""))
    if not any(p in _TENS or p in "만억" for p in parts):
        return "".join(str(_SINO.get(p, p)) for p in parts)
    total = part = 0.0
    num: float | None = None
    for p in parts:
        if p in _TENS:
            part += (1 if num is None else num) * _TENS[p]
            num = None
        elif p in ("만", "억"):
            total = (total + ((part + (num or 0)) or 1)) * 10000 if p == "만" else (total + ((part + (num or 0)) or 1)) * 10 ** 8
            part, num = 0.0, None
        else:
            num = float(_SINO.get(p, p))
    return f"{total + part + (num or 0):g}" if total + part + (num or 0) < 10 ** 5 else str(int(total + part + (num or 0)))


def _same(word: str) -> str:
    """맞대어 볼 때 쓰는 꼴. 존댓말 끝의 '요'와 조사, 같은 말의 다른 표기를 맞춘다."""
    w = re.sub(r"[^\w<>-]", "", word).lower()
    for rx, to in _SAME:
        w = rx.sub(to, w)
    return _JOSA.sub("", re.sub(r"(?<=\w)요$", "", w))


def _terms(text: str) -> list[Word]:
    blank = _HEADER.sub(lambda m: " " * len(m.group(0)), text)
    out: list[Word] = []

    def put(s: int, e: int, w: str) -> None:
        if w and not (out and out[-1][2] == w and not w.startswith("#")):  # 더듬은 말은 한 번만
            out.append((s, e, w))

    pos, stop = 0, True
    while m := re.compile(r"\S+").search(blank, pos):
        n = _NUMBER.match(blank, m.start())
        plain = re.sub(r"[^\w<>-]", "", m.group())
        if stop and m.group() == "2.":  # 휴대폰은 '네'를 '2.'로 적기도 한다
            n = plain = None
        elif n and len(n["n"] or "") <= 20 and (n["u"] or (n["n"] and (re.search(r"\d", n["n"]) or len(n["n"]) > 1))):
            unit = "" if n["u"] in (None, "원") else n["u"]
            value = _amount(n["n"]) if n["n"] else str(_NATIVE[re.sub(r"\s", "", n["k"])])
            last = out[-1] if out else (0, 0, "")
            if (re.search(r"[만억]\s*$", blank[last[0]:last[1]]) and not blank[last[1]:m.start()].strip() and last[2][1:].isdigit()
                    and value.isdigit() and 100 <= int(value) < 10000 and unit == ""):  # '삼만 오천 원' = '3만5천원'
                out[-1] = (last[0], n.end(), f"#{int(last[2][1:]) + int(value)}")
            else:
                put(m.start(), n.end(), f"#{value}{unit}")
            pos = max(n.end(), m.end())
            stop = blank[pos - 1] in ".?!"
            continue
        if plain and not _SAID.fullmatch(plain):
            put(m.start(), m.end(), _same(m.group()))
        pos, stop = m.end(), m.group()[-1] in ".?!" or bool(plain and _SAID.fullmatch(plain))
    return out


def _trim(a: list[Word], b: list[Word]) -> tuple[list[Word], list[Word]]:
    """앞뒤에서 띄어쓰기만 다른 낱말을 떼어 낸다('외부링크에서 로그인하게' / '웹링크에서 로그인 하게')."""
    for end in (True, False):
        again = True
        while again and a and b:
            again = False
            for n in range(1, min(4, len(a)) + 1):
                for k in range(1, min(4, len(b)) + 1):
                    x, y = (a[-n:], b[-k:]) if end else (a[:n], b[:k])
                    if "".join(w[2] for w in x) == "".join(w[2] for w in y):
                        a, b = (a[:-n], b[:-k]) if end else (a[n:], b[k:])
                        again = True
                        break
                if again:
                    break
    return a, b


def _core(a: str, b: str) -> tuple[str, str]:
    """앞뒤의 같은 글자를 뗀 것('외부링크에서'/'웹링크에서'와 '외부링크'/'웹링크'를 같은 곳으로 센다). 숫자는 그대로 둔다."""
    if "#" in a + b or not a or not b:
        return a, b
    n = len(os.path.commonprefix([a, b]))
    a, b = a[n:], b[n:]
    n = len(os.path.commonprefix([a[::-1], b[::-1]]))
    return a[:len(a) - n], b[:len(b) - n]


Diff = tuple[list[Word], list[Word], int, int, bool]  # 스크립트 낱말들, 녹음 낱말들, 양쪽의 낱말 자리, 급한 것(숫자·부정)


def _diffs(a: list[Word], b: list[Word]) -> Iterator[Diff]:
    """두 글(_terms)의 뜻이 다른 곳. 숫자를 한글로 적은 것, 띄어쓰기, 조사·말끝, 맞장구처럼 표기만 다른 곳은 뺀다."""
    for op, i1, i2, j1, j2 in _ops(a, b):
        if op == "equal":
            continue
        x, y = _trim(a[i1:i2], b[j1:j2])
        if "".join(w[2] for w in x) == "".join(w[2] for w in y) or all(w[2] in _THIS for w in (*x, *y)):
            continue
        big = any(w[2].startswith("#") for w in (*x, *y)) or any(_NOT.fullmatch(w[2]) for w in (*x, *y))
        if (not x or not y) and len(x or y) < 3 and not big:  # 한쪽에만 있는 짧은 말
            continue
        yield x, y, i1, j1, big


def spans(script: str, heard: str) -> list[tuple[int, int, str]]:
    """재생 화면에서 스크립트 줄 안에 보일 다른 곳: (스크립트의 시작, 끝, 받아쓴 말). 스크립트에 없는 말이면 시작과 끝이 같다."""
    a, b = _terms(script), _terms(heard)
    out = []
    for x, y, i, _, _ in _diffs(a, b):
        said = re.sub(r"\s+", " ", _HEADER.sub(" ", heard[y[0][0]:y[-1][1]])).strip(" .,?!") if y else ""
        at = a[i - 1][1] if i else 0
        out.append((x[0][0], x[-1][1], said) if x else (at, at, said))
    return out


def differences(script: str, heard: str, limit: int = 60) -> list[str]:
    """두 글의 뜻이 다른 곳. 어느 쪽이 맞는지 정하지 않고 두 표현을 함께 적는다. 같은 것이 되풀이되면 한 번만 적는다."""
    a, b = _terms(script), _terms(heard)
    marks = [(m.start(), m.group(0)) for m in re.finditer(r"^\[[\d:]+\]", heard, re.M)]
    show = lambda t: re.sub(r"\s+", " ", _HEADER.sub(" ", t)).strip(" .,?!")  # noqa: E731
    cut = lambda t: t if len(t) <= 120 else t[:120] + "…"  # noqa: E731
    found: dict[tuple[str, str], list] = {}  # 같은 꼴 -> [급한 것, 때, 앞말, 스크립트, 녹음, 곳 수]
    for x, y, i1, j1, big in _diffs(a, b):
        ta, tb = (show(t[w[0][0]:w[-1][1]]) if w else "" for t, w in ((script, x), (heard, y)))
        key = _core("".join(w[2] for w in x), "".join(w[2] for w in y))
        if key in found:
            found[key][5] += 1
            continue
        pos = y[0][0] if y else b[min(j1, len(b) - 1)][0] if b else 0
        at = next((t for p, t in reversed(marks) if p <= pos), "")
        k = a.index(x[0]) if x else i1
        found[key] = [big, at, show(script[a[k - 1][0]:a[k - 1][1]]) if k else "", ta, tb, 1]
    rows = list(found.values())
    if len(rows) > limit:  # 숫자와 부정하는 말이 다른 곳을 먼저 남긴다
        keep = sorted(range(len(rows)), key=lambda i: (not rows[i][0], i))[:limit]
        rows, more = [rows[i] for i in sorted(keep)], len(rows) - limit
    else:
        more = 0
    out = [f"- {at} {before + ' … ' if before else ''}스크립트 “{cut(ta) or '없음'}” / 녹음 “{cut(tb) or '없음'}”"
           + (f" (같은 차이 {n}번)" if n > 1 else "") for _, at, before, ta, tb, n in rows]
    return out + ([f"- 그 밖에 {more}곳"] if more else [])


# --- 녹음과 스크립트 짝짓기 ---
def _name_key(name: str) -> str:
    name = re.sub(r"\.(?:[A-Za-z0-9]{2,5})$", "", name.removesuffix(SUFFIX))
    name = re.sub(r"(?i)(?:[\s_-]*(?:original|script|transcript|text|summary|스크립트|텍스트|변환))+$|\s*\(\d+\)$", "", name)
    return re.sub(r"[\W_]+", "", name).lower()


def pairs(scripts: list[tuple[str, str]], heard: list[tuple[str, str]]) -> list[tuple[int, int]]:
    """(스크립트 번호, 녹음 번호). 이름이 같은 것끼리 먼저, 남은 것은 내용이 가장 비슷한 것끼리 하나씩 짝짓는다."""
    out: list[tuple[int, int]] = []
    score = {(i, j): similarity(s, h) for i, (_, s) in enumerate(scripts) for j, (_, h) in enumerate(heard)}
    named = {k for k in score if _name_key(scripts[k[0]][0]) == _name_key(heard[k[1]][0]) and score[k] >= 0.15}
    for k in sorted(score, key=lambda k: (k not in named, -score[k])):
        if (k in named or score[k] >= 0.3) and all(k[0] != i and k[1] != j for i, j in out):
            out.append(k)
    return sorted(out, key=lambda k: k[1])
