"""원본 텍스트 가리기. 입력 처리기(수집)가 쓴다.

1. 사전 대조: 80-private 비밀 노트에 적힌 값(IP, 호스트명, 계정명, 경로)이 나오면
   `[[비밀 노트 이름|<IP-1>]]`처럼 비밀 노트 링크로 바꾼다. 그래프에 연결이 남는다.
2. 형식 감지: 처음 보는 IP, 비밀번호 줄, 접속 문자열, 개인키, 주민번호, 전화, 이메일은
   `<IP-1>` 같은 번호 붙은 자리표시자로 바꾼다. 같은 값은 같은 번호.
결과에는 새로 발견한 값(비밀번호 제외)을 돌려줘 비밀 노트에 자동 보관할 수 있게 한다.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from .detect import (
    _CONN_USERPASS, _EMAIL, _IP_ALLOW, _IPV4, _IPV6, _JDBC, _PASSWORD_LINE, _PHONE, _RRN, _is_ip,
)

SECRET_KINDS = ("ip", "host", "account", "path")
# 자리표시자는 영문 대문자로 둔다. 감지 규칙이 <ABC-1> 꼴을 이미 가린 값으로 보고 건너뛴다.
LABEL = {"ip": "IP", "host": "HOST", "account": "ACCOUNT", "path": "PATH", "password": "PASSWORD",
         "connection_string": "CONN", "private_key": "KEY", "resident_number": "RRN",
         "phone": "PHONE", "email": "EMAIL"}
_PRIVATE_KEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_TOKEN_SPLIT = re.compile(r"[\s,;()\[\]{}<>\"'`|=]+")


def norm(value: str) -> str:
    return value.strip().lower()


def value_hash(value: str) -> str:
    return hashlib.sha256(("note-secret:" + norm(value)).encode()).hexdigest()


def tokens(text: str) -> set[str]:
    """해시 대조용 토큰. 공백·구두점으로 나누고, 끝의 마침표·콜론은 뗀다."""
    out = set()
    for t in _TOKEN_SPLIT.split(text):
        t = t.strip(".:")
        if len(t) >= 3:
            out.add(norm(t))
            if "@" in t:  # user@host
                out.update(norm(x) for x in t.split("@") if len(x) >= 3)
    return out


@dataclass
class Secret:
    value: str
    kind: str  # ip | host | account | path
    note: str  # 비밀 노트 이름


@dataclass
class MaskResult:
    text: str
    counts: dict[str, int] = field(default_factory=dict)  # 종류 -> 가린 개수
    linked: set[str] = field(default_factory=set)  # 연결된 비밀 노트 이름
    new_values: list[tuple[str, str]] = field(default_factory=list)  # (종류, 값) 사전에 없던 IP 등
    passwords: list[int] = field(default_factory=list)  # 비밀번호가 나온 줄 번호 (값은 남기지 않음)


def mask(text: str, secrets: list[Secret], allow: set[str] | frozenset[str] = frozenset()) -> MaskResult:
    res = MaskResult(text)
    spans: list[tuple[int, int, str, str, str | None]] = []  # (시작, 끝, 종류, 원래 값, 비밀 노트)

    # 1. 사전 대조 (긴 값부터)
    for s in sorted(secrets, key=lambda s: -len(s.value)):
        if len(s.value) < 3:
            continue
        rx = re.compile(r"(?<![\w.-])" + re.escape(s.value) + r"(?![\w-]|\.\w)", re.IGNORECASE)
        for m in rx.finditer(text):
            spans.append((m.start(), m.end(), s.kind, m.group(0), s.note))

    # 2. 형식 감지
    allowed = _IP_ALLOW | set(allow)
    for m in _PRIVATE_KEY_BLOCK.finditer(text):
        spans.append((m.start(), m.end(), "private_key", "", None))
    for m in _IPV4.finditer(text):
        if _is_ip(m.group(1)) and m.group(1) not in allowed:
            spans.append((m.start(1), m.end(1), "ip", m.group(1), None))
    for m in _IPV6.finditer(text):
        c = m.group(1)
        if c.count(":") >= 2 and _is_ip(c) and c not in allowed and c != "::1":
            spans.append((m.start(1), m.end(1), "ip", c, None))
    for m in _PASSWORD_LINE.finditer(text):
        # 값 부분만: 구분자 뒤 첫 토큰
        val = re.search(r"(?:[:=]|는|은)\s*(\S+)$", m.group(0))
        if val:
            s = m.start() + val.start(1)
            spans.append((s, m.end(), "password", "", None))
            res.passwords.append(text.count("\n", 0, s) + 1)
    for rx, kind in ((_CONN_USERPASS, "connection_string"), (_JDBC, "connection_string"), (_RRN, "resident_number"),
                     (_PHONE, "phone"), (_EMAIL, "email")):
        for m in rx.finditer(text):
            if m.group(0) not in allowed:
                spans.append((m.start(), m.end(), kind, m.group(0) if kind == "email" else "", None))

    # 겹침 정리: 앞선 것, 같은 시작이면 긴 것, 사전 대조 우선
    spans.sort(key=lambda x: (x[0], -(x[1] - x[0]), x[4] is None))
    chosen, end = [], -1
    for sp in spans:
        if sp[0] >= end:
            chosen.append(sp)
            end = sp[1]

    numbers: dict[tuple[str, str], int] = {}
    counter: dict[str, int] = {}
    known = {norm(s.value) for s in secrets}
    out, pos = [], 0
    for start, stop, kind, value, note in chosen:
        key = (kind, norm(value) if value else f"@{start}")
        if key not in numbers:
            counter[kind] = counter.get(kind, 0) + 1
            numbers[key] = counter[kind]
        ph = f"<{LABEL[kind]}-{numbers[key]}>"
        out.append(text[pos:start])
        if note:
            out.append(f"[[{note}|{ph}]]")
            res.linked.add(note)
        else:
            out.append(ph)
            if kind == "ip" and norm(value) not in known and (kind, value) not in res.new_values:
                res.new_values.append((kind, value))
        res.counts[kind] = res.counts.get(kind, 0) + 1
        pos = stop
    out.append(text[pos:])
    res.text = "".join(out)
    return res
