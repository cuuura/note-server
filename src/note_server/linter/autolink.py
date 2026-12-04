"""자동 링크: 개념·대상 노트(15-concepts)의 제목과 별칭이 본문에 처음 나올 때 링크로 바꾼다.

- 한 노트 안에서는 첫 등장만 링크한다.
- 코드, 이미 있는 링크, 주소 안은 건드리지 않는다.
- 이미 그 개념을 (속성이든 본문이든) 링크한 노트는 건너뛴다.
- 긴 이름부터 맞춰서 "Oracle 19c"가 "Oracle"보다 먼저 잡힌다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..core.note import code_spans

_PROTECT = re.compile(
    r"`[^`\n]*`"  # 인라인 코드
    r"|\[\[[^\]]*\]\]"  # 위키링크
    r"|!?\[[^\]]*\]\([^)]*\)"  # 마크다운 링크·이미지
    r"|https?://\S+"  # 주소
    r"|<[^>\n]*>"  # 자리표시자, HTML
)
_ASCII_WORD = re.compile(r"[A-Za-z0-9_]")


@dataclass(frozen=True)
class Term:
    text: str  # 본문에서 찾을 말
    target: str  # 링크할 노트 제목


@dataclass(frozen=True)
class Change:
    term: str
    target: str
    line: int


def _protected(text: str) -> list[tuple[int, int]]:
    spans = list(code_spans(text))
    spans += [(m.start(), m.end()) for m in _PROTECT.finditer(text)]
    return spans


def _find(text: str, term: str) -> int:
    """경계를 지키는 첫 위치. 없으면 -1."""
    flags = re.IGNORECASE if term.isascii() else 0
    spans = _protected(text)
    for m in re.finditer(re.escape(term), text, flags):
        s, e = m.start(), m.end()
        if any(a <= s < b or a < e <= b for a, b in spans):
            continue
        if s > 0 and (text[s - 1].isalnum() or text[s - 1] == "_"):
            continue
        if e < len(text) and _ASCII_WORD.match(term[-1]) and _ASCII_WORD.match(text[e]):
            continue
        # 줄 맨 앞의 제목(#) 줄은 건드리지 않는다
        line_start = text.rfind("\n", 0, s) + 1
        if text[line_start:s].lstrip().startswith("#"):
            continue
        return s
    return -1


def link_first(text: str, terms: list[Term], skip_targets: set[str]) -> tuple[str, list[Change]]:
    """terms 순서와 상관없이 긴 말부터 첫 등장을 링크한다. skip_targets(소문자)는 건너뛴다."""
    done = set(skip_targets)
    changes: list[Change] = []
    for t in sorted(terms, key=lambda t: -len(t.text)):
        key = t.target.lower()
        if key in done:
            continue
        pos = _find(text, t.text)
        if pos < 0:
            continue
        found = text[pos: pos + len(t.text)]
        link = f"[[{t.target}]]" if found == t.target else f"[[{t.target}|{found}]]"
        text = text[:pos] + link + text[pos + len(found):]
        changes.append(Change(found, t.target, text.count("\n", 0, pos) + 1))
        done.add(key)
    return text, changes
