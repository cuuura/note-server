"""수정 제안을 바뀐 노트 위에 다시 얹기(3-way 병합).

제안은 '제안할 때의 노트(base) → 제안한 노트'의 차이다. 그 사이 노트가 다른 이유로 바뀌었으면
(번호 채우기, 사람의 편집 등) 그 바뀐 노트 위에 제안이 바꾼 부분만 다시 얹는다.
같은 곳을 양쪽이 다르게 고쳤으면 겹친 것으로 보고 None을 돌려준다(사람이 반려하고 다시 제안받는다).

프론트매터는 속성(키) 단위로, 본문은 줄 단위로 합친다. 속성은 줄 순서가 아니라 키로 비교해야
'번호 줄이 끼어든 자리'와 '제안이 새 속성을 넣은 자리'가 같은 줄이어도 겹치지 않는다.
"""

from __future__ import annotations

import difflib
from typing import Any

from .note import Note

_MISSING = object()
# 반영할 때 서버가 다시 정하는 속성: 비교에서 뺀다
_IGNORED = {"updated"}


def _hunks(base: list[str], other: list[str]) -> list[tuple[int, int, list[str]]]:
    sm = difflib.SequenceMatcher(None, base, other, autojunk=False)
    return [(i1, i2, other[j1:j2]) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"]


def merge_lines(base: list[str], ours: list[str], theirs: list[str]) -> list[str] | None:
    """줄 단위 3-way 병합. 양쪽 변경이 겹치거나 맞닿으면(같은 내용이 아니면) None."""
    if ours == base:
        return list(theirs)
    if theirs == base or ours == theirs:
        return list(ours)
    a, b = _hunks(base, ours), _hunks(base, theirs)
    hunks: list[tuple[int, int, list[str]]] = []
    i = j = 0
    while i < len(a) or j < len(b):
        if j >= len(b) or (i < len(a) and a[i][1] < b[j][0]):
            hunks.append(a[i])
            i += 1
        elif i >= len(a) or b[j][1] < a[i][0]:
            hunks.append(b[j])
            j += 1
        elif a[i] == b[j]:  # 겹치거나 맞닿았는데 똑같은 변경이면 한 번만
            hunks.append(a[i])
            i += 1
            j += 1
        else:
            return None  # 같은 곳을 다르게 고쳤다
    out: list[str] = []
    pos = 0
    for s, e, lines in hunks:
        out.extend(base[pos:s])
        out.extend(lines)
        pos = e
    out.extend(base[pos:])
    return out


def merge_sources(base: Any, current: Any, proposed: Any) -> list[Any] | None:
    """출처 목록은 여러 병합이 하나씩 덧붙인다. 양쪽이 덧붙이거나 뺀 것만이면 합치고, 목록으로 볼 수 없으면 None."""
    def items(v: Any) -> list[Any]:
        return [] if v is _MISSING or v in (None, "") else list(v) if isinstance(v, list) else [v]

    b, c, p = items(base), items(current), items(proposed)
    if any(x not in c for x in b) and any(x not in p for x in b):
        return None  # 양쪽이 원래 출처를 바꿨다
    out = [x for x in c if x in p or x not in b]
    return out + [x for x in p if x not in b and x not in out]


def merge_props(base: dict[str, Any], current: dict[str, Any], proposed: dict[str, Any]) -> dict[str, Any] | None:
    out = dict(current)
    for key in list(base) + [k for k in proposed if k not in base]:
        if key in _IGNORED:
            continue
        bv, pv = base.get(key, _MISSING), proposed.get(key, _MISSING)
        if bv == pv:
            continue  # 제안이 건드리지 않은 속성: 지금 값을 둔다
        cv = current.get(key, _MISSING)
        if cv != bv and cv != pv:
            sources = merge_sources(bv, cv, pv) if key == "source" else None
            if sources:
                out[key] = sources
                continue
            return None  # 양쪽이 같은 속성을 다르게 바꿨다
        if pv is _MISSING:
            out.pop(key, None)
        else:
            out[key] = pv
    return out


def rebase(base_text: str, current_text: str, proposed_text: str) -> str | None:
    """제안(base → proposed)을 지금 노트(current) 위에 다시 얹은 전체 글. 겹치면 None."""
    try:
        base, cur, prop = Note.parse(base_text), Note.parse(current_text), Note.parse(proposed_text)
    except ValueError:
        return None
    props = merge_props(base.properties, cur.properties, prop.properties)
    if props is None:
        return None
    body = merge_lines(base.body.split("\n"), cur.body.split("\n"), prop.body.split("\n"))
    if body is None:
        return None
    merged = Note.parse("\n".join(body))
    merged.properties = props
    return merged.render()


def apply_edit(base: list[str], ours: list[str], theirs: list[str]) -> list[str]:
    """웹 편집기가 낸 변경(base → theirs)을 원래 노트(ours)에 얹는다. 겹치면 편집기(사람이 고친) 쪽을 따른다.

    편집기는 노트를 불러오면서 표·글머리 기호·역슬래시 같은 표기를 제 방식으로 바꿔 쓴다(ours → base).
    사람이 손댄 곳만 theirs에서 가져오고, 손대지 않은 줄은 원래 노트(ours) 그대로 둔다.
    """
    if theirs == base:
        return list(ours)
    hunks = sorted([(s, e, ln, "a") for s, e, ln in _hunks(base, ours)]
                   + [(s, e, ln, "b") for s, e, ln in _hunks(base, theirs)], key=lambda h: (h[0], h[1]))
    clusters: list[list[tuple[int, int, list[str], str]]] = []
    end = -1
    for h in hunks:
        s, e = h[0], h[1]
        if clusters and (s < end or (s == e == end and any(x[0] == x[1] == end for x in clusters[-1]))):
            clusters[-1].append(h)
            end = max(end, e)
        else:
            clusters.append([h])
            end = e
    out: list[str] = []
    pos = 0
    for c in clusters:
        start, stop = min(h[0] for h in c), max(h[1] for h in c)
        use = [h for h in c if h[3] == "b"] or c  # 겹치면 사람이 고친 쪽
        out.extend(base[pos:start])
        cur = start
        for s, e, ln, _ in use:
            out.extend(base[cur:s])
            out.extend(ln)
            cur = e
        out.extend(base[cur:stop])
        pos = stop
    out.extend(base[pos:])
    return out
