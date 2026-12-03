"""노트 파일의 파싱과 직렬화.

노트 = YAML 프론트매터 + 본문. 본문은 머리말(선택)과 `## 섹션` 들로 나뉜다.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

_FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
_SECTION_RE = re.compile(r"^## +(.+?)\s*$", re.MULTILINE)
WIKILINK_RE = re.compile(r"\[\[([^\]|#^]+)(?:[#^][^\]|]*)?(?:\|[^\]]*)?\]\]")


def version_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


@dataclass
class Section:
    name: str
    content: str


@dataclass
class Note:
    properties: dict[str, Any] = field(default_factory=dict)
    lead: str = ""
    sections: list[Section] = field(default_factory=list)

    # --- 읽기 ---
    @classmethod
    def parse(cls, text: str) -> "Note":
        props: dict[str, Any] = {}
        body = text
        m = _FM_RE.match(text)
        if m:
            loaded = yaml.safe_load(m.group(1)) or {}
            if not isinstance(loaded, dict):
                raise ValueError("프론트매터가 키-값 형식이 아닙니다.")
            props = loaded
            body = text[m.end():]
        matches = list(_SECTION_RE.finditer(body))
        if not matches:
            return cls(props, body.strip("\n"), [])
        lead = body[: matches[0].start()].strip("\n")
        sections = []
        for i, sm in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
            sections.append(Section(sm.group(1).strip(), body[sm.end():end].strip("\n")))
        return cls(props, lead, sections)

    @property
    def body(self) -> str:
        parts = []
        if self.lead.strip():
            parts.append(self.lead.strip("\n"))
        for s in self.sections:
            block = f"## {s.name}"
            if s.content.strip():
                block += "\n\n" + s.content.strip("\n")
            parts.append(block)
        return "\n\n".join(parts)

    def section(self, name: str) -> Section | None:
        for s in self.sections:
            if s.name == name:
                return s
        return None

    # --- 쓰기 ---
    def render(self) -> str:
        fm = yaml.safe_dump(
            self.properties, allow_unicode=True, sort_keys=False, default_flow_style=False
        ).strip()
        return f"---\n{fm}\n---\n\n{self.body}\n"


def link_targets(value: Any) -> list[str]:
    """속성 값(문자열 또는 목록)에 든 위키링크 대상 이름들."""
    values = value if isinstance(value, list) else [value]
    out = []
    for v in values:
        if isinstance(v, str):
            out.extend(m.group(1).strip() for m in WIKILINK_RE.finditer(v))
    return out


def as_link(name: str) -> str:
    return f"[[{name}]]"
