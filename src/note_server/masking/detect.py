"""형식으로 알아볼 수 있는 민감 정보 감지.

입력 처리기, 창구, 중계기가 같은 규칙을 쓴다. 감지 결과에는 값을 담지 않고 위치와 종류만 담는다.
`<IP-1>` 같은 자리표시자는 이미 가려진 값이므로 감지하지 않는다.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Finding:
    kind: str
    line: int  # 1부터
    column: int  # 1부터

    def to_dict(self) -> dict:
        return {"kind": self.kind, "line": self.line, "column": self.column}


_IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?:/\d{1,2})?(?![\w.])")
_IPV6 = re.compile(r"(?<![\w:])((?:[0-9A-Fa-f]{1,4}:){2,7}[0-9A-Fa-f]{0,4}(?:::?[0-9A-Fa-f]{1,4})*)(?![\w:])")
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_PASSWORD_LINE = re.compile(
    r"(?i)(?:password|passwd|pwd|pass|(?<![A-Za-z])pw(?![A-Za-z])|secret|token|api[_-]?key|비밀번호|비번|패스워드|암호)"
    r"\s*(?:[:=]|는|은|:)\s*(?!<[A-Z]+-\d+>)(?![\s\"']*$)\S+"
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
    r"\s*[:=：]?\s*(?!<[A-Z]+-\d+>)([^\s/]+)\s*/\s*(?!<[A-Z]+-\d+>)(\S+)"
)
_ACCOUNT_STOP = {"tbd", "none", "null", "n/a", "na", "todo", "xxx", "the", "and", "or", "is"}


def account_value(value: str) -> bool:
    """계정 ID로 볼 만한 값인가. 영문자가 있어야 하고, 2자 이상, 흔한 빈칸 표시는 뺀다."""
    v = value.strip(".-")
    return len(v) >= 2 and any(c.isascii() and c.isalpha() for c in v) and v.lower() not in _ACCOUNT_STOP


_CONN_USERPASS = re.compile(r"[a-zA-Z][\w+.-]*://[^\s/:@]+:[^\s/@]+@")
_JDBC = re.compile(r"(?i)jdbc:[a-z0-9]+:[^\s]*(?:password|user)=[^\s;&]+")
_RRN = re.compile(r"(?<!\d)\d{6}-?[1-8]\d{6}(?!\d)")
_PHONE = re.compile(r"(?<!\d)(?:01[016789]|0[2-6]\d?)-?\d{3,4}-?\d{4}(?!\d)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

# 버전 번호나 예시로 흔한 값은 IP로 보지 않는다
_IP_ALLOW = {"0.0.0.0", "127.0.0.1", "255.255.255.255", "255.255.255.0"}


def _is_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def detect(text: str, allow: set[str] | frozenset[str] = frozenset()) -> list[Finding]:
    findings: list[Finding] = []
    allowed = _IP_ALLOW | set(allow)
    for lineno, line in enumerate(text.splitlines(), start=1):
        def add(kind: str, m: re.Match) -> None:
            findings.append(Finding(kind, lineno, m.start() + 1))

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
        for m in _ID_PW.finditer(line):
            if account_value(m.group(1)) and m.group(1) not in allowed:
                add("account", m)
        for rx, kind in (
            (_PRIVATE_KEY, "private_key"),
            (_PASSWORD_LINE, "password"),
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
    return findings
