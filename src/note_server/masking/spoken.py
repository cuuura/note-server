"""말로 불러 준 값 찾기. 통화·회의 받아쓰기에는 비밀번호나 IP가 "에이비씨 일이삼 골뱅이", "십 점 이십 점 삼 점 십오"처럼
소리 나는 대로 적힌다. 값이 될 수 있는 말(글자 이름·숫자·기호)만으로 된 낱말이 이어질 때 그 구간을 돌려준다.

- 비밀번호·계정: 앞(몇 줄 안)에 '비밀번호'·'아이디' 같은 말이 나왔을 때만 본다. 애매하면 가린다.
- IP·휴대전화 번호: 모양이 뚜렷해서 앞말이 없어도 본다.
"""

from __future__ import annotations

import re

# 값 뒤에 붙는 말. 값에는 넣지 않는다.
ENDING = (r"(?:이에요|예요|에요|이예요|이고요|이구요|고요|구요|이고|입니다|이라고|라고|인데요|이요|이야|으로|"
          r"에서|에는|에|은|는|을|를|이|가|로|야|요|과|와|의|도)")

_LETTERS = ("에이치|더블유|더블류|브이|에이|에프|제이|케이|에스|엑스|와이|아이|제트|비|씨|시|디|이|지|엘|엠|엔|오|피|큐|알|티|유")
_DIGITS = "하나|다섯|여섯|일곱|여덟|아홉|공|영|일|이|삼|사|오|육|륙|칠|팔|구|둘|셋|넷"
_SYMBOLS = "골뱅이|느낌표|물음표|언더바|언더스코어|하이픈|대문자|소문자|특수문자|별표|우물정|샵|달러|퍼센트"
_ASCII = r"[A-Za-z0-9!@#$%^&*_+=-]"
_UNIT = re.compile(f"{_SYMBOLS}|{_LETTERS}|{_DIGITS}|별|개|점|{_ASCII}")
_WORD = re.compile(rf"((?:{_SYMBOLS}|{_LETTERS}|{_DIGITS}|별|개|점|{_ASCII})+?)({ENDING})?[.,?~…]*")
_SYMBOL = re.compile(_SYMBOLS)
_HANGUL = re.compile("[가-힣]")

_KEYWORD = re.compile(r"(비밀번호|비번|패스워드|암호)|(계정|아이디)")
_REACH = 200  # 앞말에서 이만큼 안에서만 찾는다
# 값 앞뒤에 우연히 이어 붙은 보통 낱말(글자 이름으로도 풀리는 것)
_NOT_HEAD = {"아이디", "이", "이유", "이사", "유지", "공지", "공유", "오", "지", "개", "점", "시", "일", "비"}
_NOT_TAIL = {"이유", "이사", "유지", "공지", "공유"}
_MIN = 4  # 값으로 볼 가장 짧은 길이(글자 이름·숫자 하나가 1)

_NUM = r"(?:\d{1,3}|[공영일이삼사오육륙칠팔구십백]{1,6})"
_IP = re.compile(rf"(?<![\w.]){_NUM}(?:\s*(?:점|쩜)\s*{_NUM}){{3}}(?={ENDING}?(?!\w))")
_D = "[공영일이삼사오육륙칠팔구]"
_PHONE = re.compile(rf"(?<!\w)공일{_D}[\s,-]*{_D}{{3,4}}[\s,-]*{_D}{{4}}(?={ENDING}?(?!\w))"
                    r"|(?<!\d)01[016789][ .]\d{3,4}[ .]\d{4}(?!\d)")


def spoken_phone(text: str) -> bool:
    """이 글 전체가 말로 부른 휴대전화 번호인가."""
    return bool(_PHONE.fullmatch(text.strip()))


def spoken_spans(text: str) -> list[tuple[int, int, str]]:
    """(시작, 끝, 종류) 목록. 종류는 password·account·ip·id."""
    out = [(m.start(), m.end(), "ip") for m in _IP.finditer(text)]
    out += [(m.start(), m.end(), "id") for m in _PHONE.finditer(text)]
    keys = [(m.end(), "password" if m.group(1) else "account") for m in _KEYWORD.finditer(text)]
    if not keys:
        return out
    run: list[tuple[int, int, str]] = []  # 이어진 낱말 (시작, 끝, 글)
    k, near, last = 0, None, 0

    def flush():
        while run and run[0][2] in _NOT_HEAD:
            run.pop(0)
        while run and run[-1][2] in _NOT_TAIL:
            run.pop()
        if run and near:
            words = [w for _, _, w in run]
            units = sum(len(_UNIT.findall(w)) for w in words)
            korean = sum(1 for w in words for u in _UNIT.findall(w) if _HANGUL.match(u))
            if units >= _MIN and (korean >= 2 or any(_SYMBOL.search(w) for w in words)):
                out.append((run[0][0], run[-1][1], near))
        run.clear()

    for m in re.finditer(r"\S+", text):
        if run and "\n" in text[last:m.start()]:
            flush()
        last = m.end()
        w = None if _KEYWORD.search(m.group()) else _WORD.fullmatch(m.group())
        if not w:
            flush()
        while k < len(keys) and keys[k][0] <= m.end():
            near, at = keys[k][1], keys[k][0]
            k += 1
        if near and not run and m.start() - at > _REACH:
            near = None
        if w:
            run.append((m.start(), m.start() + w.end(1), w.group(1)))
            if w.group(2):  # "골뱅이예요"처럼 말이 끝났다
                flush()
    flush()
    return out


def spoken_value(text: str) -> bool:
    """이 글 전체가 말로 부른 값으로 보이는가(글자 이름·숫자·기호만 4개 이상)."""
    words = [_WORD.fullmatch(w) for w in text.split()]
    return bool(words) and all(words) and sum(len(_UNIT.findall(m.group(1))) for m in words) >= _MIN
