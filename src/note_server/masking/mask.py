"""원본 텍스트 가리기. 입력 처리기(수집)가 쓴다.

가리는 것: IP, 계정 ID, 비밀번호(접속 문자열·개인키 포함), 고유식별정보(주민번호·사번),
사용자가 올린 핵심 로직. 서버명(호스트)·경로·DB 이름(SID)은 가리지 않는다.
전화번호·이메일은 공간 설정(off_kinds의 contact)에 따른다. 기본은 가리지 않는다.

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
    PW_VALUE,
    _PHONE,
    _RRN,
    _is_ip,
    is_contact,
    account_value,
    masked_at,
    prose_value,
)
from .shapes import shape_spans
from .spoken import ENDING, spoken_phone, spoken_spans

# 비밀 노트 속성으로 적는 종류(마스킹 사전). logic은 노트 본문이 값이다.
DICT_KINDS = ("ip", "account", "password", "id", "key", "conn", "other")
KINDS = DICT_KINDS + ("logic",)
# 자리표시자는 영문 대문자로 둔다. 감지 규칙이 <ABC-1> 꼴을 이미 가린 값으로 보고 건너뛴다.
LABEL = {"ip": "IP", "account": "ACCOUNT", "password": "PASSWORD", "id": "ID", "key": "KEY", "conn": "CONN",
         "other": "OTHER", "logic": "LOGIC"}
# 예전 자리표시자 이름 -> 종류. host·path는 이제 가리지 않으므로 되살린다.
LABEL_KIND = {**{v: k for k, v in LABEL.items()}, "RRN": "id", "PHONE": "id", "EMAIL": "id", "SECRET": "password",
              "HOST": "host", "PATH": "path"}
RESTORE_KINDS = ("host", "path")

PLACEHOLDER = re.compile(r"<([A-Z]+)-(\d+)>")
# 링크로 감싼 자리표시자 또는 맨 자리표시자
TOKEN = re.compile(r"\[\[([^\[\]|\n]+)\|<([A-Z]+-\d+)>\]\]|<([A-Z]+-\d+)>")

_PRIVATE_KEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_TOKEN_SPLIT = re.compile(r"[\s,;()\[\]{}<>\"'`|=]+")
_ASCII_VALUE = re.compile(rf"([!-~]+){ENDING}[.,]?$")


def sub_outside(rx: re.Pattern, repl: str, text: str) -> tuple[str, int]:
    """이미 가린 자리(자리표시자와 그 링크)는 빼고 바꾼다. (바꾼 글, 바꾼 수).
    자리표시자 이름(ACCOUNT-1)을 값으로 알고 또 가리면 원래 값과의 대응이 끊긴다."""
    out, pos, n = [], 0, 0
    for m in [*TOKEN.finditer(text), None]:
        part, k = rx.subn(lambda _m: repl, text[pos:m.start() if m else len(text)])
        n += k
        out += [part, m.group(0) if m else ""]
        pos = m.end() if m else 0
    return "".join(out), n


def nested(mapping: dict) -> dict[str, str]:
    """자리표시자 이름을 값으로 잘못 알고 한 번 더 가린 것: 겉 자리표시자 -> 진짜 값을 가리키는 자리표시자."""
    out = {}
    for ph in mapping:
        cur, seen = ph, {ph}
        while (kv := mapping.get(cur)) and kv[0] != "logic" and mapping.get(kv[1]) and kv[1] not in seen:
            cur = kv[1]
            seen.add(cur)
        if cur != ph:
            out[ph] = cur
    return out


def unnest(text: str, mapping: dict) -> str:
    """두 번 가린 자리 `<[[노트|<ACCOUNT-2>]]>`를 진짜 값의 자리표시자 `<ACCOUNT-1>`로 되돌린다."""
    twice = nested(mapping)
    if not twice:
        return text
    names = "|".join(map(re.escape, twice))
    rx = re.compile(rf"<?(?:\[\[[^\[\]|\n]+\|<(?P<a>{names})>\]\]|<(?P<b>{names})>)>?")
    return rx.sub(lambda m: f"<{twice[m['a'] or m['b']]}>", text)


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


def homes(secrets: list[Secret]) -> dict[str, list[str]]:
    """값(norm) -> 그 값이 적힌 비밀 노트들(지금 값으로 적힌 노트가 먼저). 갈 곳이 정해졌으면 '미분류'는 뺀다."""
    out: dict[str, list[str]] = {}
    for s in secrets:
        if s.kind != "logic":
            lst = out.setdefault(norm(s.value), [])
            if s.note not in lst:
                lst.append(s.note)
    return {v: [n for n in lst if n != "미분류"] or lst for v, lst in out.items()}


def _bounded(value: str, flags: int = 0) -> re.Pattern:
    """값이 다른 낱말 속에서 바뀌지 않게 경계를 둔 패턴. 조사가 바로 붙은 것("appadmin으로")은 값으로 본다."""
    head = r"(?<![\w.-])" if "가" <= value[0] <= "힣" else r"(?<![A-Za-z0-9_.-])"
    tail = rf"(?={ENDING}?(?![\w-]))" if "가" <= value[-1] <= "힣" else r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])"
    return re.compile(head + re.escape(value) + tail, flags)


def _dict_rx(s: Secret) -> re.Pattern | None:
    if s.kind == "logic":
        return None
    if len(s.value) < (4 if s.kind == "password" else 3):
        return None
    flags = 0 if s.kind == "password" else re.IGNORECASE
    return _bounded(s.value, flags)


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
    off_kinds: frozenset[str] | set[str] = frozenset()  # 공간 설정으로 끈 종류(ip·account·contact·id). 사전 값은 계속 가린다
    mapping: dict[str, tuple[str, str]] = field(default_factory=dict)  # "IP-1" -> (종류, 원래 값)
    counts: dict[str, int] = field(default_factory=dict)

    def __post_init__(self):
        self._numbers: dict[tuple[str, str], str] = {}
        self.asks: dict[str, object] = {}  # 무엇인지 몰라 사람이 정할 값(norm -> ground 판단). 사전에 적지 않는다
        self.clear: set[str] = set()  # 표의 ID·PW 칸이나 접속 명령처럼 자리가 분명했던 값
        self._counter: dict[str, int] = {}
        self._known: dict[str, Secret] = {}
        for s in self.secrets:  # 여러 노트에 있으면 앞의 것(지금 값이 옛 값보다 앞에 온다)
            if s.kind != "logic":
                self._known.setdefault(norm(s.value), s)
        self._rx = [(s, rx) for s in sorted(self.secrets, key=lambda s: -len(s.value)) if (rx := _dict_rx(s))]
        self._logic = [s for s in self.secrets if s.kind == "logic"]
        self._homes = homes(self.secrets)

    def seed(self, mapping: dict) -> None:
        """이미 가린 노트의 대응표를 이어받는다: 같은 값은 같은 번호, 새 값은 그다음 번호."""
        for ph, kv in mapping.items():
            label, _, n = ph.rpartition("-")
            self._counter[label] = max(self._counter.get(label, 0), int(n))
            if kv:
                kind, value = kv
                self.mapping[ph] = (kind, value)
                self._numbers.setdefault((kind, norm(value) if kind != "logic" else value), ph)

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

    def _off(self, kind: str, value: str) -> bool:
        """공간 설정으로 가리지 않는 값인가. 주민등록번호는 종류를 꺼도 늘 가린다."""
        if kind == "id":
            if _RRN.fullmatch(value):
                return False
            if is_contact(value) or spoken_phone(value):
                return "contact" in self.off_kinds
        return kind in self.off_kinds

    def spans(self, text: str) -> list[tuple[int, int, str, str, bool]]:
        """가릴 자리 (시작, 끝, 종류, 값, 사전 여부). 앞에서부터, 겹치지 않게."""
        spans: list[tuple[int, int, str, str, bool]] = []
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
            if not masked_at(text, m.start(2)) and not prose_value(m.group(2)):
                spans.append((m.start(2), m.end(2), "password", m.group(2), False))
        for rx in (_ACCOUNT_LINE, _ACCOUNT_LOOSE):
            for m in rx.finditer(text):
                v = m.group(1).rstrip(".-")
                if account_value(v) and not self._skip(v):
                    spans.append((m.start(1), m.start(1) + len(v), "account", v, False))
        for m in _PASSWORD_LINE.finditer(text):
            val = PW_VALUE.search(m.group(0))
            if val and not prose_value(val.group(2), val.group(1) in ("는", "은")):
                s = m.start() + val.start(2)
                if any(a <= s < b for a, b in idpw):
                    continue
                v = val.group(2)
                if bare := _ASCII_VALUE.match(v):  # "abc123!이에요"는 abc123!만 값
                    v = bare.group(1)
                spans.append((s, s + len(v), "password", v, False))
        for start, stop, kind in shape_spans(text):
            if not self._skip(text[start:stop]):
                spans.append((start, stop, kind, text[start:stop], False))
                self.clear.add(text[start:stop])
        for start, stop, kind in spoken_spans(text):
            if not self._skip(text[start:stop]):
                spans.append((start, stop, kind, text[start:stop], False))
        for rx, kind in ((_CONN_USERPASS, "conn"), (_JDBC, "conn"), (_RRN, "id"), (_PHONE, "id"), (_EMAIL, "id")):
            for m in rx.finditer(text):
                if not self._skip(m.group(0)):
                    spans.append((m.start(), m.end(), kind, m.group(0), False))

        # 이미 가린 자리 안(자리표시자 이름, 비밀 노트 이름)은 값이 아니다
        busy = [m.span() for m in TOKEN.finditer(text)]
        if busy:
            spans = [sp for sp in spans if not any(a <= sp[0] and sp[1] <= b for a, b in busy)]
        if self.off_kinds:
            spans = [sp for sp in spans if sp[4] or not self._off(sp[2], sp[3])]
        # 겹침 정리: 앞선 것, 같은 시작이면 긴 것, 사전 대조 우선
        spans.sort(key=lambda x: (x[0], -(x[1] - x[0]), not x[4]))
        out, pos = [], 0
        for start, stop, kind, value, from_dict in spans:
            if start < pos:
                continue
            if from_dict and kind != "logic":
                kind = self._known[norm(value)].kind
            out.append((start, stop, kind, value, from_dict))
            pos = stop
        return out

    def mask(self, text: str) -> str:
        out, pos = [], 0
        for start, stop, kind, value, _ in self.spans(text):
            ph = self.placeholder(kind, value)
            out.append(text[pos:start])
            out.append(f"<{ph}>")
            self.counts[kind] = self.counts.get(kind, 0) + 1
            pos = stop
        out.append(text[pos:])
        return "".join(out)

    def cut(self, text: str, segments: list[str], note: str) -> str:
        """핵심 로직 코드(원문 그대로)를 그 비밀 노트의 자리표시자로 바꾼다. 마스킹 전에 쓴다."""
        for seg in sorted({x for x in segments if x.strip()}, key=len, reverse=True):
            n = text.count(seg)
            if not n:
                continue
            ph = self.placeholder("logic", note)
            self.counts["logic"] = self.counts.get("logic", 0) + n
            text = text.replace(seg, f"<{ph}>")
        return text

    def add(self, text: str, found: dict[str, str]) -> str:
        """로컬 AI가 찾은 값(값 -> 종류)을 긴 것부터 가린다."""
        for value in sorted(found, key=len, reverse=True):
            if value not in text or self._skip(value) or self._off(found[value], value):
                continue
            # 계정으로 적힌 이메일은 규칙이 이미 가렸다. 남은 것을 AI가 계정이라 해도 연락처로 본다
            if found[value] == "account" and "contact" in self.off_kinds and is_contact(value):
                continue
            kind = found[value]
            if kind == "password" and prose_value(value):  # "동일합니다" 같은 설명
                continue
            # 짧은 값(계정 sa 등)이 다른 낱말 속에서 바뀌지 않게 낱말 경계에서만 바꾼다
            rx = _bounded(value)
            if not sub_outside(rx, "", text)[1]:
                continue
            ph = self.placeholder(kind, value)
            text, n = sub_outside(rx, f"<{ph}>", text)
            self.counts[kind] = self.counts.get(kind, 0) + n
        return text

    def new_values(self) -> dict[str, tuple[str, str]]:
        """사전에 없던 값의 자리표시자."""
        new = {ph: kv for ph, kv in self.mapping.items()
               if kv[0] != "logic" and norm(kv[1]) not in self._known and norm(kv[1]) not in self.asks}
        named = {norm(v) for k, v in new.values() if k != "other"}  # 다른 자리에서 종류가 밝혀진 값
        return {ph: kv for ph, kv in new.items() if kv[0] != "other" or norm(kv[1]) not in named}

    def notes(self) -> dict[str, str]:
        """사전에 있던 값의 자리표시자 -> 비밀 노트 이름. 여러 노트에 있는 값은 뺀다(자리마다 달라 나중에 정한다)."""
        out = {}
        for ph, (kind, value) in self.mapping.items():
            if kind == "logic":
                out[ph] = value
            elif norm(value) in self._known and len(self._homes[norm(value)]) == 1:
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


# --- 핵심 로직 코드 찾기 ---
# 핵심 로직으로 판단된 수집물에서 코드 부분만 떼어 비밀 노트로 보낸다. 설명 글은 그대로 노트로 남긴다.
_FENCE_OPEN = re.compile(r"^[ \t]*(`{3,}|~{3,})[^\n]*$", re.M)
_SQL_STRONG = re.compile(r"^(select|insert|update|delete|merge|create|alter|drop|declare|exec|execute|call|truncate|"
                         r"def|function|class|public|private|protected|static|import|package|const|let|var|"
                         r"procedure|cursor)\b", re.I)
_SQL_WEAK = re.compile(r"^(from|where|and|or|not|join|left|right|inner|outer|cross|full|group\s+by|order\s+by|having|"
                       r"values|set|union|with|case|when|then|else|elsif|end|begin|into|on|return|if|for|foreach|"
                       r"while|loop|commit|rollback|try|catch|finally|throw|new|await|async|limit|offset)\b", re.I)
_CODE_SIGN = re.compile(r"[A-Za-z_]\w*\s*\([^)]*\)\s*[;{]|==|!=|&&|\|\||->|=>|:=|\+\+|\+=|-=|[A-Za-z_]\w*\.[A-Za-z_]\w*\(")
_COMMENT = re.compile(r"^(--|//|/\*|\*/|\* )")
_HANGUL = re.compile(r"[가-힣]")


def code_score(line: str) -> int:
    """2: 분명한 코드 줄, 1: 코드 사이에 있으면 코드로 보는 줄(SQL 이어지는 절, 주석, 괄호), 0: 글."""
    s = line.strip()
    if not s:
        return 0
    if _COMMENT.match(s):
        return 1
    if s in ("{", "}", "};", ")", ");", "(", "end;", "END;", "/"):
        return 1
    if s.startswith(("- ", "* ", "> ", "|", "#")) or re.match(r"^\d+[.)] ", s):
        return 0  # 마크다운 목록·인용·표·제목
    text = re.sub(r"(--|//).*$", "", s)  # 줄 끝 주석의 한글은 세지 않는다
    letters = [c for c in text if not c.isspace()]
    hangul = len(_HANGUL.findall(text))
    if letters and hangul / len(letters) > 0.3:
        return 0
    if _SQL_STRONG.match(s) or s.endswith((";", "{", "}")) or _CODE_SIGN.search(s):
        return 2
    if _SQL_WEAK.match(s) or line[:1] in (" ", "\t"):
        return 1
    return 0


def _runs(lines: list[str]) -> list[tuple[int, int]]:
    """코드 줄이 이어지는 구간(줄 번호, 끝 포함). 분명한 코드 줄이 있고 두 줄 이상이거나 ;로 끝나는 한 줄."""
    out, i = [], 0
    while i < len(lines):
        if not code_score(lines[i]):
            i += 1
            continue
        j, last, strong, n = i, i, 0, 0
        while j < len(lines):
            sc = code_score(lines[j])
            if sc:
                last, n = j, n + 1
                strong += sc == 2
            elif lines[j].strip():
                break
            j += 1
        if strong and (n >= 2 or lines[i].rstrip().endswith(";") or _SQL_STRONG.match(lines[i].strip())):
            out.append((i, last))
        i = last + 1
    return out


def code_segments(text: str) -> list[str]:
    """글에서 코드 부분(원문 그대로). 코드 블록(```)은 안에 코드 줄이 있으면 통째로, 블록 밖은 코드 줄이 이어지는 곳."""
    out: list[str] = []
    lines = text.splitlines()
    plain: list[str] = []  # 코드 블록을 빈 줄로 바꾼 글
    i = 0
    while i < len(lines):
        m = _FENCE_OPEN.match(lines[i])
        if not m:
            plain.append(lines[i])
            i += 1
            continue
        mark = m.group(1)
        j = i + 1
        while j < len(lines) and not lines[j].strip().startswith(mark[0] * len(mark)):
            j += 1
        inner = lines[i + 1:j]
        if any(code_score(x) == 2 for x in inner) and "\n".join(inner).strip():
            out.append("\n".join(inner).strip("\n"))
        plain.extend([""] * (min(j, len(lines) - 1) - i + 1))
        i = j + 1
    for a, b in _runs(plain):
        out.append("\n".join(plain[a:b + 1]))
    return out


KIND_KO = {"ip": "IP", "account": "계정", "password": "비밀번호", "id": "고유식별정보", "key": "키", "conn": "접속 정보",
           "other": "기타", "logic": "핵심 로직"}
_WIKILINK = re.compile(r"!?\[\[[^\]\n]{0,900}\]\]")


def link_known(text: str, secrets: list[Secret], excluded: frozenset[str] | set[str] = frozenset(),
               choose=None) -> tuple[str, int]:
    """비밀 노트(마스킹 사전)에 이미 있는 값만 그 비밀 노트 링크 `[[A사 WAS|🔒비밀번호]]`로 바꾼다.

    AI·사람이 일반 노트에 쓴 글을 저장할 때 쓴다(2026-12-19 결정: 거부하지 않고, 이미 비밀로 분류된 값만 링크로).
    사전에 없는 새 값은 건드리지 않는다. 이미 있는 [[링크]] 안은 건드리지 않는다. (바꾼 글, 바꾼 개수).
    choose(종류, 값, 자리): 그 자리에 맞는 비밀 노트. 빈 글이면 잇지 않고 가리기만 한다.
    """
    if not secrets or not text:
        return text, 0
    busy = [m.span() for rx in (_WIKILINK, PLACEHOLDER) for m in rx.finditer(text)]
    spans: list[tuple[int, int, str, str]] = []
    for start, stop, s in _logic_spans(text, [s for s in secrets if s.kind == "logic"]):
        spans.append((start, stop, "logic", s.note))
    for s in sorted((s for s in secrets if s.kind != "logic"), key=lambda s: -len(s.value)):
        if norm(s.value) in excluded:
            continue
        rx = _dict_rx(s)
        if rx is None:
            continue
        for m in rx.finditer(text):
            spans.append((m.start(), m.end(), s.kind, s.note))
    spans = [sp for sp in spans if not any(a < sp[1] and sp[0] < b for a, b in busy)]
    if not spans:
        return text, 0
    spans.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    out, pos, n = [], 0, 0
    for start, stop, kind, note in spans:
        if start < pos:
            continue
        if choose and kind != "logic":
            note = choose(kind, text[start:stop], start)
        out.append(text[pos:start])
        label = f"🔒{KIND_KO.get(kind, kind)}"
        out.append(f"[[{note}|{label}]]" if note else label)
        pos, n = stop, n + 1
    out.append(text[pos:])
    return "".join(out), n
