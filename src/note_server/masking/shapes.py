"""줄 하나의 '키워드: 값' 꼴이 아닌 비밀값: 표 칸, 한글 계정 이름, 접속 명령, 토큰.

감지(detect)와 가리기(mask)가 같이 쓴다. 자리가 분명한 것만 본다. 애매한 것은 로컬 AI 몫이다.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

Span = tuple[int, int, str]  # (시작, 끝, "account" | "password")

_KEY = re.compile(r"[\s*_`()\[\]:：.-]+")
_PW = {"pw", "pwd", "pass", "passwd", "password", "비번", "비밀번호", "패스워드", "암호", "접속비밀번호", "로그인비밀번호",
       "초기비밀번호", "token", "토큰", "secret", "시크릿", "apikey", "api키"}
_ID = {"계정", "계정명", "계정id", "아이디", "접속계정", "접속id", "접속아이디", "로그인id", "로그인아이디", "로그인계정", "db계정"}
_ID_WEAK = {"id", "user", "username", "userid", "login", "loginid", "account", "사용자", "사용자명", "사용자id"}  # 비밀번호 칸이 함께 있을 때만
_ID_PW = re.compile(r"(?:id|계정|아이디|user)(?:/|및|,)(?:pw|pwd|password|비번|비밀번호|패스워드|암호)")
_HANGUL = re.compile(r"[가-힣]")
# DB 명세 표의 자료형·필수 여부는 값이 아니다
_TYPE = re.compile(r"(?i)(?:n?varchar2?|n?char|number|numeric|decimal|date|datetime|timestamp|int|integer|bigint|smallint|clob|blob|text|"
                   r"string|str|bool|boolean|float|double|long|object|array|enum|password|passwd|y|n|yes|no|o|x|null|not null|pk|fk|"
                   r"true|false|required|optional|none|n/a|na|tbd|todo)(?:\s*\(.*\))?")
_NOT = re.compile(r"(?:별도|비밀\s*노트|참고|참조|없음|미정|동일|생략|위와|아래|해당|변경|확인|추후|담당자|다음|나중에|아직|미기재|미확인|"
                  r"불명|모름|문의|요청|상동|공란|관리자에게|필수|선택|초기화|만료)")
_MASKED = re.compile(r"<[A-Z]+-\d+>|\[\[|🔒|●|\*{3,}")


def _label(cell: str) -> str:
    k = _KEY.sub("", cell).lower()
    if k in _PW:
        return "pw"
    if k in _ID:
        return "id"
    if k in _ID_WEAK:
        return "weak"
    return "both" if _ID_PW.fullmatch(k) else ""


def code_like(v: str) -> bool:
    """비밀값이 아니라 변수·함수·자리표시(`${pw}`, `getPw()`, `<비밀번호>`)로 보이는 글자."""
    return bool(re.search(r"[${<%]\{|\(\)|^[<{\[$%]|\w\(|^\w+(?:\.[A-Za-z_]\w*)+$", v.rstrip("();,")) or "()" in v)


def _cells(line: str, base: int) -> list[tuple[int, str]]:
    """표 줄의 칸 (글 안의 위치, 앞뒤 공백을 뗀 글). `[[노트|이름]]` 안의 |는 칸 나누기로 보지 않는다."""
    hidden = re.sub(r"\[\[[^\]\n]*\]\]|\\\|", lambda m: "\0" * len(m.group(0)), line)
    out, start = [], hidden.index("|") + 1
    while start <= len(line):
        end = hidden.find("|", start)
        raw = line[start:end if end >= 0 else len(line)]
        if end >= 0 or raw.strip():
            out.append((base + start + len(raw) - len(raw.lstrip()), raw.strip()))
        if end < 0:
            break
        start = end + 1
    return out


def _value(at: int, cell: str, kind: str, sure: bool) -> Span | None:
    """칸 안의 값. sure: 계정과 비밀번호가 함께 있는 표라 한글 계정 이름도 값으로 본다."""
    if not cell or _MASKED.search(cell):
        return None
    lead = len(cell) - len(cell.lstrip("`*\"'"))
    body = cell[lead:].rstrip("`*\"'")
    m = re.match(r"\S+", body)
    if not m or _label(body) or _TYPE.fullmatch(body) or _NOT.match(body) or code_like(m.group(0)):
        return None
    v = m.group(0).rstrip(",`")
    if kind == "password":
        ok = len(v) >= 4 and re.search(r"[!-~]", v) and not re.fullmatch(r"[가-힣().,/]+", v)
    elif _HANGUL.search(v):
        # 설명 문장이 아니라 이름 하나만 적힌 칸
        ok = sure and v == body and 2 <= len(v) <= 20 and re.fullmatch(r"[가-힣A-Za-z0-9_.-]+", v)
    else:
        ok = len(v) >= 2 and re.search(r"[A-Za-z]", v) and re.fullmatch(r"[A-Za-z0-9_.\\$@-]+", v)
    return (at + lead, at + lead + len(v), kind) if ok else None


def _tables(text: str) -> Iterator[Span]:
    block: list[list[tuple[int, str]]] = []
    pos = 0
    for line in [*text.splitlines(keepends=True), ""]:
        if line.lstrip().startswith("|") and len(line) <= 2000:
            block.append(_cells(line.rstrip("\r\n"), pos))
        elif block:
            yield from _table(block)
            block = []
        pos += len(line)


def _table(rows: list[list[tuple[int, str]]]) -> Iterator[Span]:
    rule = next((i for i, r in enumerate(rows) if r and all(re.fullmatch(r":?-+:?", c) for _, c in r)), None)
    body = [r for i, r in enumerate(rows) if i != rule and r]
    labels = {_label(c) for r in body for _, c in r}
    sure = "pw" in labels
    head = body[0] if rule is not None and body else []
    # 머리글이 칸 이름인 표: 머리글에 이름표가 있고, 두 칸짜리 '이름 | 값' 표가 아니다
    tall = bool(head) and any(_label(c) for _, c in head) and not (
        len(head) == 2 and _label(head[0][1]) and not _label(head[1][1]))
    if tall:
        for i, (_, name) in enumerate(head):
            kind = _label(name)
            for r in body[1:]:
                if i < len(r):
                    yield from _pick(r[i], kind, sure)
        return
    top: list[tuple[int, str]] = []  # 구분선 없는 표(문서·엑셀에서 옮긴 것)의 머리글 줄
    for r in body:
        kinds = [_label(c) for _, c in r]
        if any(kinds):
            top = r if rule is None and _heading(r, kinds, sure) else []
        for i, cell in enumerate(r):
            if top:
                if r is not top and i < len(top):
                    yield from _pick(cell, _label(top[i][1]), sure)
            elif i:
                yield from _pick(cell, kinds[i - 1], sure)


def _heading(row: list[tuple[int, str]], kinds: list[str], sure: bool) -> bool:
    """칸 이름만 적힌 줄인가. 이름표가 나란하거나(계정 | 비밀번호), 이름표 옆에 값이 없으면 그렇다."""
    if len(row) > 2 and any(a and b for a, b in zip(kinds, kinds[1:])):
        return True
    return len(row) > 1 and not any(
        list(_pick(cell, kind, sure)) or cell[1] == "" for kind, cell in zip(kinds, row[1:]) if kind)


def _pick(cell: tuple[int, str], kind: str, sure: bool) -> Iterator[Span]:
    at, text = cell
    if kind == "both":
        m = re.fullmatch(r"(\S+)\s*/\s*(\S+)", text)
        if m and not _MASKED.search(text):
            for g, k in ((1, "account"), (2, "password")):
                if s := _value(at + m.start(g), m.group(g), k, True):
                    yield s
    elif kind == "pw" or kind == "id" or (kind == "weak" and sure):
        if s := _value(at, text, "password" if kind == "pw" else "account", sure):
            yield s


# "ID: 행정실7"처럼 줄에 이름 하나만 적힌 한글 계정. 숫자가 섞였거나 바로 옆 줄이 비밀번호일 때만
_KO_ACCOUNT = re.compile(r"(?im)^[ \t>*•-]*(?:접속\s*|로그인\s*)?(?:ID|아이디|계정\s*명?|계정\s*ID)\s*[:：=]\s*"
                         r"(?=[^\n]*[가-힣])([가-힣A-Za-z0-9_]{2,20})[ \t]*$")
_PW_LINE = re.compile(r"(?i)^[ \t>*•-]*(?:접속\s*|로그인\s*)?(?:pw|pwd|password|비번|비밀번호|패스워드|암호)\s*[:：=]")


def _ko_accounts(text: str) -> Iterator[Span]:
    for m in _KO_ACCOUNT.finditer(text):
        v = m.group(1)
        if _NOT.match(v):
            continue
        prev = text[:m.start()].rstrip("\n").rsplit("\n", 1)[-1]
        after = text[m.end():].lstrip("\n").split("\n", 1)[0]
        if re.search(r"\d", v) or _PW_LINE.match(prev) or _PW_LINE.match(after):
            yield m.start(1), m.end(1), "account"


# "비번 Abcd!234", "비밀번호가 Abcd!234 입니다": 구분 기호가 없는 글. 숫자와 글자(또는 기호)가 섞인 것만
_LOOSE_PW = re.compile(r"(?:비밀번호|비번|패스워드|암호)(?:가|이|를)?[ \t]+([!-~]{6,64})(?![!-~])"
                       r"(?!\s*(?:암호화|복호화|해시|컬럼|칼럼|방식|알고리즘|필드|테이블|자리|이상|이하|버전|함수|파일|오류|규칙|정책))")
_ALGO = re.compile(r"(?i)(?:sha|aes|aria|seed|md5|rsa|des|3des|bcrypt|scrypt|pbkdf2|hmac|base64|utf|http|https|otp|totp|sso|ldap|oauth2?|tls|ssl)"
                   r"(?:[-_/]?\w*)*[.,)]*")
_CMD = (
    # sqlplus scott/tiger@ORCL
    re.compile(r"(?i)(?<![\w/.-])(?:sqlplus|sqlldr|expdp|impdp|(?:exp|imp|rman)(?=[^\n]*(?:@|file=|userid=))|tbsql|tbloader|tbexport|tbimport)(?:\.exe)?\b[^\n|]{0,80}?[ \t]"
               r"(?:userid=)?[\"']?(?P<account>[A-Za-z][\w$#]{0,60})/(?P<password>[^\s@/\"'|]{2,64})(?=[\s@\"'|]|$)"),
    re.compile(r"(?i)(?<![\w/.-])curl\b[^\n]{0,200}?[ \t](?:-u|--user)[ \t]*[\"']?(?P<account>[^\s:\"']{2,64}):(?P<password>[^\s\"']{2,64})"),
    re.compile(r"(?i)(?<![\w/.-])sshpass[ \t]+-p[ \t]*[\"']?(?P<password>[^\s\"']{2,64})"),
    re.compile(r"(?i)(?<![\w/.-])redis-cli\b[^\n]{0,200}?[ \t]-a[ \t]+[\"']?(?P<password>[^\s\"']{2,64})"),
    re.compile(r"(?i)\bidentified[ \t]+by[ \t]+[\"']?(?P<password>[^\s;\"']{2,64})"),
)
_MYSQL = re.compile(r"(?i)(?<![\w/.-])(?:mysql|mysqldump|mysqladmin|mariadb|mariadb-dump)\b[^\n|]{0,300}")
_MYSQL_P = re.compile(r"[ \t]-p[\"']?([^\s\"']{3,64})")
_MYSQL_U = re.compile(r"[ \t]-u[ \t]*[\"']?([A-Za-z][\w.-]{1,60})")
_TOKENS = (
    re.compile(r"(?i)\b(?:Bearer|Basic)[ \t]+(?=[A-Za-z._~+/=-]*\d)([A-Za-z0-9._~+/=-]{16,2000})"),
    re.compile(r"(?<![A-Za-z0-9])((?:AKIA|ASIA)[A-Z0-9]{16})(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9_-])(gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_\w{40,255}|glpat-[\w-]{20,64}|xox[abprs]-[\w-]{10,200}|"
               r"AIza[\w-]{35}|sk-(?=[\w-]*\d)[\w-]{20,200})(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![\w-])(eyJ[\w-]{8,2000}\.[\w-]{8,4000}(?:\.[\w-]{1,1000})?)"),
    re.compile(r"(?i:\b(?:otp|totp))[ \t]*(?i:시크릿|비밀[ \t]*키|secret|key|키)[ \t]*[:=]?[ \t]*([A-Z2-7]{16,128})(?![A-Za-z0-9])"),
)


def _commands(text: str) -> Iterator[Span]:
    for rx in _CMD:
        for m in rx.finditer(text):
            for kind in ("account", "password"):
                if kind in rx.groupindex and m.group(kind) and not code_like(m.group(kind)):
                    yield m.start(kind), m.end(kind), kind
    for c in _MYSQL.finditer(text):
        if p := _MYSQL_P.search(c.group(0)):
            for m, kind in ((p, "password"), (_MYSQL_U.search(c.group(0)), "account")):
                if m and not code_like(m.group(1)):
                    yield c.start() + m.start(1), c.start() + m.end(1), kind


def shape_spans(text: str) -> list[Span]:
    """글 전체에서 찾은 (시작, 끝, 종류). 이미 가린 자리는 넣지 않는다."""
    out = [*_tables(text), *_ko_accounts(text), *_commands(text)]
    for m in _LOOSE_PW.finditer(text):
        v = m.group(1).rstrip(".,)")
        classes = sum(bool(re.search(p, v)) for p in (r"[A-Za-z]", r"\d", r"[^A-Za-z0-9]"))
        if (classes >= 2 and re.search(r"\d", v) and not _ALGO.fullmatch(v) and not _MASKED.search(v) and not code_like(v)
                and not re.fullmatch(r"[A-Z0-9]+(?:_[A-Z0-9]+)+", v)):
            out.append((m.start(1), m.start(1) + len(v), "password"))
    for rx in _TOKENS:
        out += [(m.start(1), m.end(1), "password") for m in rx.finditer(text)]
    return out
