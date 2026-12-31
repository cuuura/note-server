"""로컬 AI가 '비밀값'이라고 한 값을 그대로 믿지 않고, 값 옆의 글자에 근거가 있는지 본다(2026-12-31).

포트 번호가 '고유식별정보'로 등록되고 이름까지 'DB 관리자 계정'이 붙던 일을 막는다.
- 숫자만 있는 값과 고유번호는 옆에 '계정'·'사번'·'비밀번호' 같은 말이 있어야 그 종류로 본다.
- 옆말이 '포트'이거나 `주소:숫자`면 비밀값이 아니다.
- 근거가 없으면 'ask': 가리되 사람이 정한다.
"""

from __future__ import annotations

import re

from .detect import _RRN, is_contact
from .mask import _bounded
from .spoken import spoken_phone

_WORDS = {
    "port": r"(?<![a-z])ports?(?![a-z])|포트",
    "account": r"계정|아이디|사용자\s*(?:명|id)|(?<![a-z])(?:id|user(?:[ _-]?(?:name|id))?|login|account|uid)(?![a-z])",
    "id": r"사번|학번|교번|직번|(?:사원|직원|교직원|학생|고객|회원|환자|수험|주민(?:등록)?|외국인(?:등록)?|여권|면허|계좌|카드)\s*번호",
    "password": r"비밀번호|비번|패스워드|암호|핀\s*번호|토큰|시크릿|인증\s*(?:번호|키)|"
                r"(?<![a-z])(?:pw|pwd|pass(?:word|wd)?|pin|token|secret|api[ _-]?key)(?![a-z])",
    "plain": r"버전|(?<![a-z])ver(?:sion)?(?![a-z])|건수|금액",
}
_WORD = re.compile("(?i)" + "|".join(f"(?P<{k}>{v})" for k, v in _WORDS.items()))
_UNIT = re.compile(r"(?i)\s?(?:건|원|개|명|년|월|번째|페이지|줄|행|회|[kmgt]b|ms|%)(?![A-Za-z0-9])")
# 주소 바로 뒤의 `:숫자`
_HOST = re.compile(r"(?:\d{1,3}(?:\.\d{1,3}){3}|<IP-\d+>(?:\]\])?|🔒IP[^\[\]\n]{0,8}\]\]|localhost|[A-Za-z0-9][\w-]*(?:\.[\w-]+)*\.[A-Za-z]{2,}):$")
_IP = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
_CELL = re.compile(r"(?<!\\)\|(?![^\[\]\n]*\]\])")


def numeric(value: str) -> bool:
    return bool(re.fullmatch(r"\d[\d\s.,-]*", value))


def _port(value: str) -> bool:
    return value.isdigit() and 1 <= int(value) <= 65535


def _label(text: str, start: int, stop: int) -> tuple[str, str, str]:
    """값 자리의 (바로 앞말, 뒷말, 표의 칸 이름). 앞말이 없는 줄이면 윗줄을 앞말로 본다."""
    a = text.rfind("\n", 0, start) + 1
    b = text.find("\n", stop)
    b = b if b >= 0 else len(text)
    before, after = text[a:start], text[stop:b]
    if before.lstrip().startswith("|"):
        col, head = len(_CELL.findall(before)), ""
        for line in reversed(text[:a].splitlines()):
            if not line.lstrip().startswith("|"):
                break
            head = line
        cells = _CELL.split(head)
        return before[-80:], "", cells[col] if col < len(cells) else ""
    if not re.search(r"\w", before):
        above = [ln for ln in text[:a].splitlines() if ln.strip() and not re.match(r"\s*(?:`{3,}|~{3,})", ln)]
        before = above[-1] + "\n" if above else ""
    return before[-60:], after[:14], ""


def _reason(text: str, start: int, stop: int) -> str:
    """이 자리에서 값이 무엇인지 알려 주는 말의 종류. 없으면 빈 글."""
    before, after, head = _label(text, start, stop)
    value = text[start:stop]
    if _port(value) and _HOST.search(before):
        return "port"
    if numeric(value) and _UNIT.match(after):
        return "plain"
    for part, last in ((before, True), (head, True), (after, False)):  # 가까운 말부터
        if hits := [m.lastgroup for m in _WORD.finditer(part)]:
            got = hits[-1] if last else hits[0]
            return "" if got == "port" and not _port(value) else got
    return ""


def trim(value: str, kind: str) -> str:
    """`10.0.0.1:443`처럼 한 덩어리로 답한 IP는 주소만 남긴다."""
    m = _IP.search(value) if kind == "ip" else None
    return m.group(0) if m else value


def judge(text: str, value: str, kind: str) -> tuple[str, str]:
    """('ok', 종류) | ('drop', 비밀이 아닌 까닭) | ('ask', 종류)."""
    found = {_reason(text, m.start(), m.end()) for m in _bounded(value).finditer(text)}
    for k in (kind, "password", "account", "id"):
        if k in found and k in ("password", "account", "id") and (numeric(value) or kind in ("id", "other")):
            return "ok", k
    if numeric(value) and kind != "ip" and found & {"port", "plain"}:
        return "drop", "포트 번호" if "port" in found else "버전·수량 같은 숫자"
    if kind == "id" and (_RRN.fullmatch(value) or is_contact(value) or spoken_phone(value)):
        return "ok", kind
    if kind in ("id", "other") or (numeric(value) and kind in ("account", "password")):
        return "ask", kind
    return "ok", kind


def proven(text: str, value: str, evidence: str) -> bool:
    """로컬 AI가 근거라고 댄 글자가 정말 값 옆에 있는가."""
    ev = evidence.strip().strip("|:*`'\" ")
    if len(ev) < 2 or value in ev or ev in value or not re.search(r"[A-Za-z가-힣]", ev):
        return False
    return any(ev.lower() in part.lower() for m in _bounded(value).finditer(text) for part in _label(text, m.start(), m.end()))


def snippet(text: str, value: str) -> str:
    """값이 나온 줄. 가까운 소제목을 앞에 붙인다(사람이 무엇인지 알아보게)."""
    hits = list(_bounded(value).finditer(text))
    if not hits:
        return ""
    # 옆말이 있는 줄이 있으면 그 줄을 보인다
    m = next((m for m in hits if re.search(r"\w", text[text.rfind("\n", 0, m.start()) + 1:m.start()])), hits[0])
    a, b = text.rfind("\n", 0, m.start()) + 1, text.find("\n", m.end())
    line = text[max(a, m.start() - 120):min(b if b >= 0 else len(text), m.end() + 80)].strip().strip("|").strip()
    heads = re.findall(r"(?m)^#{1,6}[ \t]+(\S.*)$", text[:a])
    return re.sub(r"\s+", " ", (heads[-1].strip()[:60] + " › " if heads else "") + line)


def around(text: str, value: str, lines: int = 4) -> str:
    """값 하나를 다시 물을 때 보낼 앞뒤 글."""
    m = next(iter(_bounded(value).finditer(text)), None)
    if not m:
        return text[:1500]
    head, tail = text[:m.start()].splitlines(keepends=True), text[m.end():].splitlines(keepends=True)
    return "".join(head[-lines - 1:])[-1200:] + m.group(0) + "".join(tail[:lines + 1])[:800]


# 이름에 들어간 종류 말
_NAMED = {"account": r"계정(?!\s*정보)|아이디", "password": r"비밀번호|패스워드|비번|암호", "ip": r"(?<![A-Za-z])IP(?![A-Za-z])"}
_TAIL = r"\s*(?:관리자|접속|로그인)?\s*(?:{})(?:\s*주소)?$"


def fit_label(label: str, kind: str) -> str:
    """종류와 맞지 않는 설명("DB 관리자 계정"인데 계정이 아님)은 버린다."""
    own = re.search(_NAMED[kind], label) if kind in _NAMED else None
    return "" if not own and any(re.search(rx, label) for k, rx in _NAMED.items() if k != kind) else label


def fit_note(name: str, kind: str) -> str:
    """새로 짓는 비밀 노트 이름 끝에 다른 종류의 말이 붙었으면 뗀다."""
    for k, rx in _NAMED.items():
        if k != kind:
            name = re.sub(_TAIL.format(rx), "", name)
    return name.strip()
