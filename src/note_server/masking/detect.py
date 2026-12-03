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
    r"(?i)(?:password|passwd|pwd|pass|secret|token|api[_-]?key|비밀번호|패스워드|암호)"
    r"\s*(?:[:=]|는|은|:)\s*(?!<[A-Z]+-\d+>)(?![\s\"']*$)\S+"
)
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
