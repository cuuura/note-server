"""형식으로 알아볼 수 있는 민감 정보 감지.

입력 처리기, 창구, 중계기가 같은 규칙을 쓴다. 감지 결과에는 값을 담지 않고 위치와 종류만 담는다.
`<IP-1>` 같은 자리표시자는 이미 가려진 값이므로 감지하지 않는다.
"""

from __future__ import annotations

import ipaddress
import re
from bisect import bisect_right
from dataclasses import dataclass

from .shapes import shape_spans


@dataclass(frozen=True)
class Finding:
    kind: str
    line: int  # 1부터
    column: int  # 1부터

    def to_dict(self) -> dict:
        return {"kind": self.kind, "line": self.line, "column": self.column}


# 뒤에 조사가 바로 붙거나("10.1.1.1에서") 문장이 끝나도("10.1.1.1.") 값이다. 1.2.3.4.5 같은 번호는 아니다.
_IPV4 = re.compile(r"(?<![A-Za-z0-9_.])(\d{1,3}(?:\.\d{1,3}){3})(?:/\d{1,2})?(?![A-Za-z0-9_]|\.\w)")
_IPV6 = re.compile(r"(?<![\w:])((?:[0-9A-Fa-f]{1,4}:){2,7}[0-9A-Fa-f]{0,4}(?:::?[0-9A-Fa-f]{1,4})*)(?![\w:])")
# 이미 가린 값: 맨 자리표시자 <PASSWORD-1> 또는 비밀 노트 링크 [[원격 PC 접속정보|<PASSWORD-1>]]
_MASKED = r"(?!<[A-Z]+-\d+>)(?!\[\[[^\[\]\n]*\|<[A-Z]+-\d+>\]\])"
# 값 자리에 온 설명 낱말("비밀번호: 별도 보관", "PW는 비밀 노트 참고")
_MASKED_AT = re.compile(r"<[A-Z]+-\d+>|\[\[[^\[\]\n]*\|<[A-Z]+-\d+>\]\]")


def masked_at(text: str, pos: int) -> bool:
    return bool(_MASKED_AT.match(text, pos))


_NOT_VALUE = (r"(?!(?:별도|비밀\s*노트|비밀노트|참고|참조|없음|미정|동일|생략|위|아래|해당|변경|확인|추후|담당자|링크|다음|이번|지금|나중에|아직)"
              r"(?:\s|$|[.,)]))")
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_PASSWORD_LINE = re.compile(
    r"(?i)(?:password|passwd|pwd|pass|(?<![A-Za-z])pw(?![A-Za-z])|secret|token|api[_-]?key|비밀번호|비번|패스워드|암호)"
    r"\s*(?:[:=]|는|은|:)\s*" + _MASKED + _NOT_VALUE + r"(?![\s\"']*$)\S+"
)
# 계정 ID. "계정: jspark", "user=oracle", "로그인 ID는 admin", "원격 PC 계정명 : CORP\\jspark".
# 값은 영문·숫자로 된 것만 본다(한글 설명 문장은 값이 아니다). 키워드 뒤에 구분자(: = 는 은 괄호)가 있어야 한다.
_ACCOUNT_KW = (
    r"(?:계정\s*명|계정\s*ID|계정|아이디|사용자\s*(?:명|ID|아이디|계정)|접속\s*(?:ID|계정)|로그인\s*(?:ID|계정)"
    r"|(?<![A-Za-z])(?:user\s*name|username|user\s*id|userid|user|login\s*id|login|account|uid|id)(?![A-Za-z]))"
)
_ACCOUNT_VALUE = r"(?!<[A-Z]+-\d+>)([A-Za-z0-9_.\\$@-]+)"
_ACCOUNT_LINE = re.compile(r"(?i)" + _ACCOUNT_KW + r"\s*(?:[:=：]\s*|(?:는|은)\s+|\(\s*)" + _ACCOUNT_VALUE)
# 구분자 없이 한글 키워드 바로 뒤에 값이 오는 꼴("계정 jspark로 접속"). 입력 처리기만 쓴다(오탐은 로컬 AI가 걸러 냄).
_ACCOUNT_LOOSE = re.compile(r"(?i)(?:계정\s*명|계정|아이디|사용자\s*명)\s+" + _ACCOUNT_VALUE)
# "ID/PW: admin / 1234" 꼴. 앞은 계정, 뒤는 비밀번호.
_ID_PW = re.compile(
    r"(?i)(?<![A-Za-z])(?:id|계정|아이디)\s*/\s*(?:pw|pwd|passwd|password|비번|비밀번호|패스워드|암호)"
    r"\s*[:=：]?\s*([^\s/]+)\s*/\s*(\S+)"
)
# 비밀번호 자리에 온 설명 문장("패스워드는 동일합니다", "비밀번호는 만료됩니다")은 값이 아니다. 한글로만 된 것만 본다.
_PROSE = re.compile(r"([가-힣]+)[.,)\]~…·\"']*(?:\([가-힣.,)]*)?")
_PROSE_STEM = re.compile(r"(?:동일|똑같|같(?:습|아|은|음|고)|별도|참고|참조|없(?:습|어|음|고)|미정|생략|변경|초기화|만료|모르|모름|모릅|"
                         r"문의|요청|기존|이전과|아래와|위와|따로|추후)[가-힣]*")
_PROSE_END = re.compile(r"[가-힣]+(?:합니다|됩니다|습니다|하세요|주세요|해요|돼요|한다|된다)")


def prose_value(value: str, particle: bool = False) -> bool:
    """값이 아니라 설명 문장인가. particle: 앞이 조사("비밀번호는 …")라 서술어가 이어지는 자리인가.
    "비밀번호: 사랑합니다"처럼 구분자 뒤의 말은 값일 수 있어 뚜렷한 낱말만 문장으로 본다.
    "홍길동입니다"는 앞말이 값일 수 있어 문장으로 보지 않는다."""
    m = _PROSE.fullmatch(value.strip())
    if not m:
        return False
    word = m.group(1)
    return bool(_PROSE_STEM.fullmatch(word) or (particle and _PROSE_END.fullmatch(word)))


# 비밀번호 줄에서 (구분자, 값)
PW_VALUE = re.compile(r"([:=]|는|은)\s*(\S+)$")


def _prose_line(matched: str) -> bool:
    m = PW_VALUE.search(matched)
    return bool(m) and prose_value(m.group(2), m.group(1) in ("는", "은"))


_ACCOUNT_STOP = {"tbd", "none", "null", "n/a", "na", "todo", "xxx", "the", "and", "or", "is"}


def account_value(value: str) -> bool:
    """계정 ID로 볼 만한 값인가. 영문자가 있어야 하고, 2자 이상, 흔한 빈칸 표시는 뺀다."""
    v = value.strip(".-")
    return len(v) >= 2 and any(c.isascii() and c.isalpha() for c in v) and v.lower() not in _ACCOUNT_STOP


# 길이 상한과 앞쪽 경계: 공백 없는 긴 줄에서 시작 위치마다 끝까지 훑지 않게(제곱 시간 방지)
_CONN_USERPASS = re.compile(r"[a-zA-Z][\w+.-]{0,30}://[^\s/:@]{1,200}:[^\s/@]{1,200}@")
_JDBC = re.compile(r"(?i)(?<![a-z0-9])jdbc:[a-z0-9]{1,30}:[^\s]{0,500}(?:password|user)=[^\s;&]+")
_RRN = re.compile(r"(?<!\d)\d{6}-?[1-8]\d{6}(?!\d)")
_PHONE = re.compile(r"(?<!\d)(?:01[016789]|0[2-6]\d?)-?\d{3,4}-?\d{4}(?!\d)")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9가-힣-]+(?:\.[A-Za-z0-9-]+)+")

CONTACT_KINDS = frozenset({"phone", "email"})  # 연락처. 공간 설정으로 일반 노트에 그대로 둘 수 있다


def is_contact(value: str) -> bool:
    """값 전체가 전화번호나 이메일인가."""
    v = value.strip()
    return bool(_EMAIL.fullmatch(v) or _PHONE.fullmatch(re.sub(r"[\s.()-]", "", v)))


# 버전 번호나 예시로 흔한 값은 IP로 보지 않는다
_IP_ALLOW = {"0.0.0.0", "127.0.0.1", "255.255.255.255", "255.255.255.0"}


def _is_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


MAX_SEGMENT = 2000
_NEWLINE = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")  # str.splitlines와 같은 줄 나눔


def _segments(line: str):
    """아주 긴 줄(한 줄짜리 JSON·base64·로그)을 (시작 위치, 조각)으로 나눈다. 되도록 공백에서 자른다.
    패턴이 줄 길이에 따라 느려지더라도 조각 길이로 묶이게 하는 안전판이다."""
    if len(line) <= MAX_SEGMENT:
        yield 0, line
        return
    pos = 0
    while pos < len(line):
        end = min(pos + MAX_SEGMENT, len(line))
        if end < len(line):
            cut = max(line.rfind(" ", pos + MAX_SEGMENT // 2, end), line.rfind("\t", pos + MAX_SEGMENT // 2, end))
            if cut > pos:
                end = cut + 1
        yield pos, line[pos:end]
        pos = end


def detect(text: str, allow: set[str] | frozenset[str] = frozenset()) -> list[Finding]:
    findings: list[Finding] = []
    allowed = _IP_ALLOW | set(allow)
    for lineno, whole in enumerate(text.splitlines(), start=1):
        for offset, line in _segments(whole):
            _detect_line(line, lineno, offset, allowed, findings)
    # 표·접속 명령·토큰은 글 전체를 보고 찾는다. 같은 자리를 두 번 세지 않는다
    seen = {(f.kind, f.line, f.column) for f in findings}
    lines = [0, *(m.end() for m in _NEWLINE.finditer(text))]
    for start, stop, kind in shape_spans(text):
        lineno = bisect_right(lines, start)
        f = Finding(kind, lineno, start - lines[lineno - 1] + 1)
        if text[start:stop] not in allowed and (f.kind, f.line, f.column) not in seen:
            findings.append(f)
    return findings


def _detect_line(line: str, lineno: int, offset: int, allowed: set[str], findings: list[Finding]) -> None:
    def add(kind: str, m: re.Match) -> None:
        findings.append(Finding(kind, lineno, offset + m.start() + 1))

    for m in _IPV4.finditer(line):
        ip = m.group(1)
        if _is_ip(ip) and ip not in allowed:
            add("ip", m)
    for m in _IPV6.finditer(line):
        cand = m.group(1)
        if cand.count(":") >= 2 and _is_ip(cand) and cand not in allowed and cand != "::1":
            add("ip", m)
    for m in _ACCOUNT_LINE.finditer(line):
        v = m.group(1).strip(".-")
        if account_value(v) and v not in allowed:
            add("account", m)
    idpw = []
    for m in _ID_PW.finditer(line):
        idpw.append((m.start(1), m.end(2)))
        if not masked_at(line, m.start(1)) and account_value(m.group(1)) and m.group(1) not in allowed:
            add("account", m)
        if not masked_at(line, m.start(2)) and m.group(2) not in allowed and not prose_value(m.group(2)):
            findings.append(Finding("password", lineno, offset + m.start(2) + 1))
    for m in _PASSWORD_LINE.finditer(line):
        # "ID/PW: a / b"의 PW 뒤 값은 계정이다. 위에서 따로 봤다.
        if m.group(0) not in allowed and not _prose_line(m.group(0)) and not any(a <= m.end() - 1 < b for a, b in idpw):
            add("password", m)
    for rx, kind in (
        (_PRIVATE_KEY, "private_key"),
        (_CONN_USERPASS, "connection_string"),
        (_JDBC, "connection_string"),
        (_RRN, "resident_number"),
        (_PHONE, "phone"),
        (_EMAIL, "email"),
    ):
        for m in rx.finditer(line):
            if m.group(0) in allowed:
                continue
            add(kind, m)
