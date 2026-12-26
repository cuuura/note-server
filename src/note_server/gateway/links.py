"""웹 화면의 노트 주소. 주소에 제목(파일 이름)이 드러나지 않게 노트를 번호(또는 짧은 열쇠)로 가리킨다.

- 노트 보기: /notes/n/12 (번호가 없는 노트는 /notes/n/k1a2b3c4d5e6f)
- 다른 화면: ?n=12 (편집, 지우기, 그래프, 승인 화면, 일정 편집)
- 비밀 노트: /notes/secret?k=...

예전 주소(?path=폴더/제목.md)도 그대로 받는다. 노트 보기는 새 주소로 넘긴다.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Any

from ..core.errors import NoteError


def note_url(vault: Any, path: str) -> str:
    return f"/notes/n/{vault.ref_of(path)}"


def ref_q(vault: Any, path: str) -> str:
    """쿼리에 붙일 열쇠: n=12"""
    return f"n={vault.ref_of(path)}"


def target(vault: Any, params: Mapping[str, str], path_key: str = "path") -> str:
    """요청이 가리키는 노트 경로. n(열쇠)을 먼저 보고, 없으면 예전 path를 그대로 돌려준다(검사는 vault.read가 한다)."""
    ref = str(params.get("n", "") or "").strip()
    if ref:
        return vault.path_of_ref(ref)
    legacy = str(params.get(path_key, "") or "")
    if not legacy:
        raise NoteError("not_found", "노트를 찾지 못했습니다.")
    return legacy


_FLASH = re.compile(r"^((?:완료\. (?:이미 있는 다음 회차|다음 회차를 만들었어요): )?)(?:#(\d+)|@(k[0-9a-f]{12}))(?=:| · )")


def flash_ref(vault: Any, path: str) -> str:
    """주소(?ok=)에 남길 알림 글의 노트 표시: 제목 대신 #12(또는 @열쇠). 화면에 낼 때 flash_text가 제목으로 바꾼다."""
    ref = vault.ref_of(path)
    return f"#{ref}" if ref.isdigit() else f"@{ref}"


def next_ref(vault: Any, out: dict[str, Any]) -> str:
    """완료·완료 취소 결과(update_task)에서 반복 일정에 대해 알릴 말. 없으면 빈 글."""
    if n := out.get("next"):
        d = date.fromisoformat(str(n.get("due") or n.get("date"))[:10])
        when = f"{'추정 ' if n.get('estimated') else ''}{d.month}/{d.day}({'월화수목금토일'[d.weekday()]})"
        return f"{'이미 있는 다음 회차' if n.get('existing') else '다음 회차를 만들었어요'}: {flash_ref(vault, n['path'])} · {when}"
    if out.get("next_removed"):
        return "만들어 둔 다음 회차는 휴지통으로 옮겼어요"
    return str(out.get("next_failed") or "")


def flash_text(vault: Any, text: str) -> str:
    """알림 글의 노트 표시(맨 앞이나 '다음 회차…: ' 뒤의 #12·@열쇠)를 노트 제목으로 바꾼다. 못 찾으면 그대로."""
    def rep(m: re.Match) -> str:
        try:
            path = vault.path_of_ref(m.group(2) or m.group(3))
        except NoteError:
            return m.group(0)
        return m.group(1) + path.rsplit("/", 1)[-1].removesuffix(".md")

    return _FLASH.sub(rep, text, count=1)
