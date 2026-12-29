"""노트의 두 때를 견준 글(AI에게 이력을 줄 때). 바뀐 줄에 -·+를 붙이고 앞뒤 두 줄만 남긴다."""

from __future__ import annotations

import difflib

from .note import Note

# 저장할 때마다 서버가 새로 적는 속성: 비교에서 뺀다
NOISE = frozenset({"updated", "updated_by", "number", "created_by"})
DIFF_MAX = 6000  # AI에게 한 번에 주는 글자 수


def readable(text: str, label=lambda k: k) -> str:
    """비교에 쓸 글: 속성은 '이름: 값' 줄로, 그 아래 본문."""
    try:
        note = Note.parse(text)
    except ValueError:
        return text
    rows = []
    for k, v in note.properties.items():
        if k in NOISE or v in (None, "", []):
            continue
        rows.append(f"{label(k)}: {', '.join(map(str, v)) if isinstance(v, list) else v}")
    return "\n".join([*rows, "", note.body.strip()])


def diff(before: str, after: str) -> str:
    lines = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=2))[2:]
    return "\n".join("..." if x.startswith("@@") else x for x in lines)
