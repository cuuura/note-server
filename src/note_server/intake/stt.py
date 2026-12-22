"""녹음 받아쓰기와, 휴대폰 스크립트와의 대조.

받아쓰기는 로컬 AI와 같은 PC의 Ollama가 한다(모델만 다르다). 녹음은 집 밖으로 나가지 않는다.
받아쓰기 모델은 짧은 녹음(약 1분)만 잘 다루므로, 조용한 곳에서 잘라 한 조각씩 보낸다.
"""

from __future__ import annotations

import io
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


def chunks(path: Path) -> Iterator[tuple[int, bytes | None]]:
    """(시작 초, 16kHz WAV). 말이 없는 조각은 WAV 자리에 None."""
    import av

    buf, start = array("h"), 0

    def piece(pcm: array) -> bytes | None:
        levels = _levels(pcm)
        return _wav(pcm) if levels and max(levels) >= _QUIET else None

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
                buf.frombytes(bytes(f.planes[0])[:f.samples * 2])
                while len(buf) >= CHUNK * RATE:
                    lv = _levels(buf[_CUT_FROM * RATE:CHUNK * RATE])
                    cut = _CUT_FROM * RATE + (lv.index(min(lv)) * _WIN + _WIN // 2)
                    yield start // RATE, piece(buf[:cut])
                    start += cut
                    del buf[:cut]
    except (av.error.FFmpegError, OSError, ValueError) as e:
        raise BadAudio(f"녹음을 열 수 없음({type(e).__name__})") from e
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
_PH = re.compile(r"<(IP|ACCOUNT|PASSWORD|ID|KEY|CONN)-\d+>")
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


def differences(script: str, heard: str, limit: int = 60) -> list[str]:
    """두 글이 다르게 적은 곳. 어느 쪽이 맞는지 정하지 않고 두 표현을 함께 적는다."""
    a, b = _words(script), _words(heard)
    marks = [(m.start(), m.group(0)) for m in re.finditer(r"^\[[\d:]+\]", heard, re.M)]
    out = []
    flat = lambda t: re.sub(r"[^\w<>-]", "", t).lower()  # noqa: E731
    for op, i1, i2, j1, j2 in _ops(a, b):
        if op == "equal":
            continue
        ta = script[a[i1][0]:a[i2 - 1][1]] if i2 > i1 else ""
        tb = heard[b[j1][0]:b[j2 - 1][1]] if j2 > j1 else ""
        ta, tb = (re.sub(r"\s+", " ", _HEADER.sub(" ", t)).strip(" .,?!") for t in (ta, tb))
        if flat(ta) == flat(tb):  # 띄어쓰기만 다름
            continue
        if (not ta or not tb) and max(i2 - i1, j2 - j1) < 3:  # 한쪽에만 있는 짧은 말
            continue
        pos = b[min(j1, len(b) - 1)][0] if b else 0
        at = next((t for p, t in reversed(marks) if p <= pos), "")
        before = script[a[i1 - 1][0]:a[i1 - 1][1]] if i1 else ""
        cut = lambda t: t if len(t) <= 120 else t[:120] + "…"  # noqa: E731
        out.append(f"- {at} {before + ' … ' if before else ''}스크립트 “{cut(ta) or '없음'}” / 녹음 “{cut(tb) or '없음'}”")
    if len(out) > limit:
        out = out[:limit] + [f"- 그 밖에 {len(out) - limit}곳"]
    return out
