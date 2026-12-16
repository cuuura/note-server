"""원본 텍스트 가리기. 입력 처리기(수집)가 쓴다.

가리는 것: IP, 계정 ID, 비밀번호(접속 문자열·개인키 포함), 고유식별정보(주민번호·사번·전화·이메일),
사용자가 올린 핵심 로직. 서버명(호스트)·경로·DB 이름(SID)은 가리지 않는다.

1. 사전 대조: 80-private 비밀 노트에 적힌 값과 핵심 로직이 나오면 자리표시자로 바꾼다.
2. 형식 감지: 처음 보는 IP, 비밀번호 줄, 접속 문자열, 개인키, 주민번호, 전화, 이메일도 자리표시자로 바꾼다.
3. 로컬 AI가 찾은 값도 같은 방식으로 더한다(Masker.add).
4. 마지막에 자리표시자를 그 값이 적힌 비밀 노트 링크 `[[A사 WAS|<IP-1>]]`로 바꾼다(Masker.link).

한 수집물(노트 한 건) 안에서는 같은 값이 늘 같은 번호를 받는다. 자리표시자와 원래 값의 대응은
원본 폴더에만 남겨(.mask.json) 나중에 비밀 노트가 바뀌면 링크를 다시 맞춘다.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from .detect import (
    _ACCOUNT_LINE,
    _ACCOUNT_LOOSE,
    _CONN_USERPASS,
    _EMAIL,
    _ID_PW,
    _IP_ALLOW,
    _IPV4,
    _IPV6,
    _JDBC,
    _PASSWORD_LINE,
    _PHONE,
    _RRN,
    _is_ip,
    account_value,
    masked_at,
)

# 비밀 노트 속성으로 적는 종류(마스킹 사전). logic은 노트 본문이 값이다.
DICT_KINDS = ("ip", "account", "password", "id", "key", "conn")
KINDS = DICT_KINDS + ("logic",)
# 자리표시자는 영문 대문자로 둔다. 감지 규칙이 <ABC-1> 꼴을 이미 가린 값으로 보고 건너뛴다.
LABEL = {"ip": "IP", "account": "ACCOUNT", "password": "PASSWORD", "id": "ID", "key": "KEY", "conn": "CONN",
         "logic": "LOGIC"}
# 예전 자리표시자 이름 -> 종류. host·path는 이제 가리지 않으므로 되살린다.
LABEL_KIND = {**{v: k for k, v in LABEL.items()}, "RRN": "id", "PHONE": "id", "EMAIL": "id", "SECRET": "password",
              "HOST": "host", "PATH": "path"}
RESTORE_KINDS = ("host", "path")

PLACEHOLDER = re.compile(r"<([A-Z]+)-(\d+)>")
# 링크로 감싼 자리표시자 또는 맨 자리표시자
TOKEN = re.compile(r"\[\[([^\[\]|\n]+)\|<([A-Z]+-\d+)>\]\]|<([A-Z]+-\d+)>")

_PRIVATE_KEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_TOKEN_SPLIT = re.compile(r"[\s,;()\[\]{}<>\"'`|=]+")
_PW_VALUE = re.compile(r"(?:[:=]|는|은)\s*(\S+)$")


def norm(value: str) -> str:
    return value.strip().lower()


def value_hash(value: str) -> str:
    return hashlib.sha256(("note-secret:" + norm(value)).encode()).hexdigest()


def norm_line(line: str) -> str:
    return re.sub(r"\s+", " ", line.strip()).lower()


def line_hash(line: str) -> str:
    """핵심 로직 줄 대조용. 공백 차이는 무시한다."""
    return "L" + hashlib.sha256(("note-logic:" + norm_line(line)).encode()).hexdigest()


def logic_lines(text: str) -> list[str]:
    """대조에 쓰는 핵심 로직 줄. 너무 짧은 줄(괄호, end 등)은 뺀다."""
    return [norm_line(x) for x in text.splitlines() if len(norm_line(x)) >= 8]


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
    kind: str  # DICT_KINDS 또는 logic
    note: str  # 비밀 노트 이름


def _dict_rx(s: Secret) -> re.Pattern | None:
    if s.kind == "logic":
        return None
    if len(s.value) < (4 if s.kind == "password" else 3):
        return None
    flags = 0 if s.kind == "password" else re.IGNORECASE
    return re.compile(r"(?<![\w.-])" + re.escape(s.value) + r"(?![\w-]|\.\w)", flags)


def _logic_spans(text: str, logic: list[Secret]) -> list[tuple[int, int, Secret]]:
    """핵심 로직 줄이 연달아(3줄 이상, 로직이 더 짧으면 그 줄 수만큼) 나오는 구간."""
    if not logic:
        return []
    lines, pos = [], 0
    for raw in text.splitlines(keepends=True):
        body = raw.rstrip("\r\n")
        lines.append((pos, pos + len(body), norm_line(body)))
        pos += len(raw)
    out = []
    for s in logic:
        wanted = set(logic_lines(s.value))
        need = min(3, len(wanted))
        if not need:
            continue
        i = 0
        while i < len(lines):
            if lines[i][2] not in wanted:
                i += 1
                continue
            j, last, hits = i, i, 0
            while j < len(lines) and (lines[j][2] in wanted or not lines[j][2]):
                if lines[j][2]:
                    last, hits = j, hits + 1
                j += 1
            if hits >= need:
                out.append((lines[i][0], lines[last][1], s))
            i = j
    return out


@dataclass
class Masker:
    """노트 한 건을 가리는 동안 번호와 값 대응을 들고 있는다."""

    secrets: list[Secret] = field(default_factory=list)
    allow: frozenset[str] | set[str] = frozenset()
    excluded: frozenset[str] | set[str] = frozenset()  # AI가 비밀이 아니라고 뺀 값(norm)
    mapping: dict[str, tuple[str, str]] = field(default_factory=dict)  # "IP-1" -> (종류, 원래 값)
    counts: dict[str, int] = field(default_factory=dict)

    def __post_init__(self):
        self._numbers: dict[tuple[str, str], str] = {}
        self._counter: dict[str, int] = {}
        self._known = {norm(s.value): s for s in self.secrets if s.kind != "logic"}
        self._rx = [(s, rx) for s in sorted(self.secrets, key=lambda s: -len(s.value)) if (rx := _dict_rx(s))]
        self._logic = [s for s in self.secrets if s.kind == "logic"]

    def note_of(self, value: str) -> str | None:
        s = self._known.get(norm(value))
        return s.note if s else None

    def placeholder(self, kind: str, value: str) -> str:
        key = (kind, norm(value) if kind != "logic" else value)
        if key not in self._numbers:
            label = LABEL[kind]
            self._counter[label] = self._counter.get(label, 0) + 1
            ph = f"{label}-{self._counter[label]}"
            self._numbers[key] = ph
            self.mapping[ph] = (kind, value)
        return self._numbers[key]

    def _skip(self, value: str) -> bool:
        return value in self.allow or norm(value) in self.excluded

    def mask(self, text: str) -> str:
        spans: list[tuple[int, int, str, str, bool]] = []  # (시작, 끝, 종류, 값, 사전 여부)
        for start, stop, s in _logic_spans(text, self._logic):
            spans.append((start, stop, "logic", s.note, True))
        for s, rx in self._rx:
            for m in rx.finditer(text):
                spans.append((m.start(), m.end(), s.kind, m.group(0), True))

        allowed = _IP_ALLOW | set(self.allow)
        for m in _PRIVATE_KEY_BLOCK.finditer(text):
            spans.append((m.start(), m.end(), "key", m.group(0), False))
        for m in _IPV4.finditer(text):
            ip = m.group(1)
            if _is_ip(ip) and ip not in allowed and not self._skip(ip):
                spans.append((m.start(1), m.end(1), "ip", ip, False))
        for m in _IPV6.finditer(text):
            c = m.group(1)
            if c.count(":") >= 2 and _is_ip(c) and c not in allowed and c != "::1" and not self._skip(c):
                spans.append((m.start(1), m.end(1), "ip", c, False))
        idpw: list[tuple[int, int]] = []
        for m in _ID_PW.finditer(text):
            idpw.append((m.start(1), m.end(2)))
            if not masked_at(text, m.start(1)) and account_value(m.group(1)) and not self._skip(m.group(1)):
                spans.append((m.start(1), m.end(1), "account", m.group(1), False))
            if not masked_at(text, m.start(2)):
                spans.append((m.start(2), m.end(2), "password", m.group(2), False))
        for rx in (_ACCOUNT_LINE, _ACCOUNT_LOOSE):
            for m in rx.finditer(text):
                v = m.group(1).rstrip(".-")
                if account_value(v) and not self._skip(v):
                    spans.append((m.start(1), m.start(1) + len(v), "account", v, False))
        for m in _PASSWORD_LINE.finditer(text):
            val = _PW_VALUE.search(m.group(0))
            if val:
                s = m.start() + val.start(1)
                if any(a <= s < b for a, b in idpw):
                    continue
                spans.append((s, m.end(), "password", val.group(1), False))
        for rx, kind in ((_CONN_USERPASS, "conn"), (_JDBC, "conn"), (_RRN, "id"), (_PHONE, "id"), (_EMAIL, "id")):
            for m in rx.finditer(text):
                if not self._skip(m.group(0)):
                    spans.append((m.start(), m.end(), kind, m.group(0), False))

        # 겹침 정리: 앞선 것, 같은 시작이면 긴 것, 사전 대조 우선
        spans.sort(key=lambda x: (x[0], -(x[1] - x[0]), not x[4]))
        out, pos = [], 0
        for start, stop, kind, value, from_dict in spans:
            if start < pos:
                continue
            if from_dict and kind != "logic":
                kind = self._known[norm(value)].kind
            ph = self.placeholder(kind, value)
            out.append(text[pos:start])
            out.append(f"<{ph}>")
            self.counts[kind] = self.counts.get(kind, 0) + 1
            pos = stop
        out.append(text[pos:])
        return "".join(out)

    def add(self, text: str, found: dict[str, str]) -> str:
        """로컬 AI가 찾은 값(값 -> 종류)을 긴 것부터 가린다."""
        for value in sorted(found, key=len, reverse=True):
            if value not in text or self._skip(value):
                continue
            kind = found[value]
            # 짧은 값(계정 sa 등)이 다른 낱말 속에서 바뀌지 않게 낱말 경계에서만 바꾼다
            rx = re.compile(r"(?<![\w.-])" + re.escape(value) + r"(?![\w-]|\.\w)")
            n = len(rx.findall(text))
            if not n:
                continue
            ph = self.placeholder(kind, value)
            self.counts[kind] = self.counts.get(kind, 0) + n
            text = rx.sub(lambda _m, ph=ph: f"<{ph}>", text)
        return text

    def new_values(self) -> dict[str, tuple[str, str]]:
        """사전에 없던 값의 자리표시자."""
        return {ph: kv for ph, kv in self.mapping.items() if kv[0] != "logic" and norm(kv[1]) not in self._known}

    def notes(self) -> dict[str, str]:
        """사전에 있던 값의 자리표시자 -> 비밀 노트 이름."""
        out = {}
        for ph, (kind, value) in self.mapping.items():
            if kind == "logic":
                out[ph] = value
            elif norm(value) in self._known:
                out[ph] = self._known[norm(value)].note
        return out

    @property
    def total(self) -> int:
        return sum(self.counts.values())


def link(text: str, notes: dict[str, str]) -> str:
    """맨 자리표시자 `<IP-1>`를 `[[비밀 노트|<IP-1>]]`로 바꾼다. 이미 링크인 것은 둔다."""

    def sub(m: re.Match) -> str:
        if m.group(1):
            return m.group(0)
        ph = m.group(3)
        return f"[[{notes[ph]}|<{ph}>]]" if ph in notes else m.group(0)

    return TOKEN.sub(sub, text)


def legend(text: str, notes: dict[str, str]) -> str:
    """노트 끝에 붙이는 '가린 값' 목록. 코드 블록 안의 링크는 눌리지 않으므로 따로 모아 준다."""
    by_note: dict[str, list[str]] = {}
    for m in TOKEN.finditer(text):
        ph = m.group(2) or m.group(3)
        note = notes.get(ph) or m.group(1)
        if note and f"<{ph}>" not in by_note.setdefault(note, []):
            by_note[note].append(f"<{ph}>")
    return "\n".join(f"- [[{n}]]: {', '.join(phs)}" for n, phs in sorted(by_note.items()))


def align(masked: str, raw: str) -> dict[str, str]:
    """가린 사본과 원본을 맞대어 자리표시자의 원래 값을 찾는다. 확실하지 않으면 거기서 멈춘다."""
    parts = TOKEN.split(masked)
    # split 결과: [글자, 링크 노트, 링크 자리표시자, 맨 자리표시자, 글자, ...]
    lits = parts[0::4]
    phs = [parts[i + 1] or parts[i + 2] for i in range(1, len(parts), 4)]
    out: dict[str, str] = {}
    first = lits[0].lstrip()
    pos = raw.find(first) if first else 0
    if pos < 0:
        return out
    pos += len(first)
    for i, ph in enumerate(phs):
        nxt = lits[i + 1].rstrip() if i == len(phs) - 1 else lits[i + 1]
        if nxt:
            end = raw.find(nxt, pos)
            if end < 0:
                break
        elif i == len(phs) - 1:
            end = raw.find("\n", pos)
            end = len(raw) if end < 0 else end
        else:
            break  # 자리표시자가 붙어 있으면 경계를 모른다
        val = raw[pos:end]
        if not val or ("\n" in val and not ph.startswith(("KEY-", "LOGIC-"))):
            break
        if ph in out and norm(out[ph]) != norm(val):
            break
        out.setdefault(ph, val)
        pos = end + len(nxt)
    return out
