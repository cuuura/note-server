"""노트 파일의 파싱과 직렬화.

노트 = YAML 프론트매터 + 본문. 본문은 머리말(선택)과 `## 섹션` 들로 나뉜다.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

import yaml
from markdown_it import MarkdownIt

_FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
_SECTION_RE = re.compile(r"^## +(.+?)\s*$", re.MULTILINE)
# 길이 상한: 닫히지 않은 "[[" 가 많은 긴 글에서 매번 끝까지 훑지 않게 한다(제곱 시간 방지)
WIKILINK_RE = re.compile(r"\[\[([^\]|#^\n]{1,300})(?:[#^][^\]|\n]{0,300})?(?:\|[^\]\n]{0,300})?\]\]")


def version_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def lf(text: str) -> str:
    """줄바꿈을 \\n 하나로. 웹 입력창과 윈도우 파일은 \\r\\n으로 들어온다."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def same_version(data: bytes, expect: str) -> bool:
    """파일이 그 버전인지. read_text로 읽은 글은 \\r\\n이 \\n으로 바뀌므로, 그렇게 잰 버전도 같은 것으로 본다."""
    if version_hash(data) == expect:
        return True
    return b"\r" in data and version_hash(data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")) == expect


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
            try:
                loaded = yaml.safe_load(m.group(1)) or {}
            except yaml.YAMLError as e:
                raise ValueError(f"프론트매터를 읽을 수 없습니다: {str(e).splitlines()[0]}") from e
            if not isinstance(loaded, dict):
                raise ValueError("프론트매터가 키-값 형식이 아닙니다.")
            props = loaded
            body = text[m.end():]
        matches = _section_headings(body)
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


_FENCE_RE = re.compile(r"^(```|~~~)")


def code_spans(text: str) -> list[tuple[int, int]]:
    """펜스 코드 블록의 (시작, 끝) 위치들. 그 안의 ## 와 [[ ]] 는 노트 구조가 아니다."""
    spans, start, fence, pos = [], None, None, 0
    for line in text.splitlines(keepends=True):
        m = _FENCE_RE.match(line.lstrip())
        if m:
            if start is None:
                start, fence = pos, m.group(1)
            elif m.group(1) == fence:
                spans.append((start, pos + len(line)))
                start = None
        pos += len(line)
    if start is not None:
        spans.append((start, len(text)))
    return spans


_CM = MarkdownIt("commonmark")


def close_fences(text: str) -> str:
    """닫히지 않은 채 글 끝까지 이어지는 코드 블록(```)을 닫는다.

    그대로 두면 뒤에 붙이는 '## 가린 값' 같은 섹션까지 코드로 보인다.
    목록 안(- ```)에서 연 블록도 마크다운 해석기 기준으로 찾아 같은 들여쓰기로 닫는다.
    """
    lines = text.rstrip().split("\n")
    n = len(lines)
    for t in reversed(_CM.parse("\n".join(lines))):
        if t.type != "fence" or not t.map or t.map[1] < n:
            continue
        start, end = t.map
        last = lines[end - 1].strip() if end - start >= 2 else ""
        ch = t.markup[0]
        if last and set(last) == {ch} and len(last) >= len(t.markup):
            return text  # 닫혀 있다
        head = lines[start]
        # 여는 줄의 앞부분(들여쓰기, > 인용)은 살리고 목록 기호(- , 1. )는 같은 폭의 공백으로
        pad = re.sub(r"(?:[-*+]|\d+[.)])(?=\s)", lambda m: " " * len(m.group()), head[:head.find(t.markup)])
        return text.rstrip() + f"\n{pad}{t.markup}" + ("\n" if text.endswith("\n") else "")
    return text


_GFM = MarkdownIt("commonmark").enable("table")


def close_tables(text: str) -> str:
    """표 바로 아래에 빈 줄 없이 붙은 문장을 표에서 떼어 낸다.

    GFM은 빈 줄이 나올 때까지 '|' 없는 줄도 표의 한 행으로 읽는다. 그러면 긴 문장이 첫 칸에 들어가
    표 전체가 무너진다(옵시디언도 같다). '|' 가 없는 줄 앞에 빈 줄을 넣어 표를 끝낸다.
    """
    if "|" not in text:
        return text
    lines = text.split("\n")
    cut = []
    for t in _GFM.parse(text):
        if t.type != "table_open" or t.level or not t.map:
            continue
        start, end = t.map
        if lines[start].lstrip().startswith(">"):
            continue
        for i in range(start + 2, min(end, len(lines))):
            if "|" not in lines[i] and lines[i].strip():
                cut.append(i)
                break
    for i in reversed(cut):
        lines.insert(i, "")
    return "\n".join(lines)


def _section_headings(body: str) -> list[re.Match]:
    spans = code_spans(body)
    return [m for m in _SECTION_RE.finditer(body) if not any(a <= m.start() < b for a, b in spans)]


_FILE_EXT = re.compile(r"\.(base|canvas|png|jpe?g|gif|webp|svg|pdf|mp3|mp4|m4a|wav)$", re.IGNORECASE)


def body_links(text: str) -> list[str]:
    """본문의 노트 위키링크 대상. 코드 블록 안과 파일 임베드(.base, 그림 등)는 뺀다."""
    spans = code_spans(text)
    return [
        m.group(1).strip() for m in WIKILINK_RE.finditer(text)
        if not any(a <= m.start() < b for a, b in spans) and not _FILE_EXT.search(m.group(1).strip())
    ]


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
