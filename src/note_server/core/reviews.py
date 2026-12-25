"""노트별 검토 기록: 사람의 검토 의견과 에이전트가 남긴 반영 내용.

예전에는 노트 본문 끝 '검토 의견' 섹션에 쌓았다. 의견은 노트 내용이 아니라 이력이라 본문 밖에 둔다
(2026-12-25 사용자 결정). 볼트의 .note-server/reviews/<키>.json 에 두고(git·WebDAV·색인 밖), 웹에서는
'작성·수정 이력' 표의 비고로, 에이전트에게는 read_note의 review_comments로 보인다.

키는 노트 번호다. 노트를 옮기거나 이름을 바꾸거나 휴지통에서 되돌려도 번호는 그대로라 기록이 따라간다.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from .note import _section_headings

REVIEW_DIR = ".note-server/reviews"
SECTION = "검토 의견"  # 예전 본문 섹션 이름


@dataclass
class Entry:
    at: str  # ISO 시각
    who: str
    kind: str  # comment(사람의 의견) | reply(반영 내용)
    text: str
    done: str = ""  # 의견이 처리된 시각. 비어 있으면 아직 반영 전
    commit: str = ""  # 함께 저장된 git 커밋. 이력 표에서 그 줄의 비고가 된다


class ReviewLog:
    def __init__(self, folder: Path):
        self.folder = folder

    def _file(self, number: int | None, rel: str) -> Path:
        key = f"n{number}" if number is not None else "p" + hashlib.sha256(rel.encode("utf-8")).hexdigest()[:20]
        return self.folder / f"{key}.json"

    def load(self, number: int | None, rel: str) -> list[Entry]:
        return self._read(self._file(number, rel))

    @staticmethod
    def _read(path: Path) -> list[Entry]:
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
            known = Entry.__dataclass_fields__
            return [Entry(**{k: v for k, v in r.items() if k in known}) for r in rows]
        except (OSError, ValueError, TypeError, AttributeError):
            return []

    def save(self, number: int | None, rel: str, entries: list[Entry]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.folder, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump([asdict(e) for e in entries], fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self._file(number, rel))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def remove(self, number: int) -> None:
        self._file(number, "").unlink(missing_ok=True)

    def open_counts(self) -> dict[int, int]:
        """아직 반영하지 않은 의견이 있는 노트 번호 -> 의견 수."""
        out: dict[int, int] = {}
        if self.folder.is_dir():
            for f in self.folder.glob("n*.json"):
                n = len(pending(self._read(f)))
                if n and f.stem[1:].isdigit():
                    out[int(f.stem[1:])] = n
        return out


def pending(entries: list[Entry]) -> list[Entry]:
    return [e for e in entries if e.kind == "comment" and not e.done]


def close(entries: list[Entry], now: str) -> bool:
    """남은 의견을 모두 처리된 것으로 한다. 바뀐 것이 있으면 True."""
    todo = pending(entries)
    for e in todo:
        e.done = now
    return bool(todo)


# --- 예전 '검토 의견' 섹션 읽기 ---
_LINE = re.compile(r"^- (\d{4}-\d\d-\d\d \d\d:\d\d) ([^:\n]{1,80}?): (.*)$")
_REPLY = re.compile(r"^\s*[-*]\s*\**반영함\**\s*[:：]?\s*(.*)$")
_REPLY_TEXT = re.compile(r"^\**반영함\**\s*[:：]?\s*")


def cut_section(text: str) -> tuple[str, str]:
    """노트 원문에서 '검토 의견' 섹션을 떼어 (나머지, 섹션 내용)으로. 없으면 내용이 빈 글. 다른 곳은 건드리지 않는다."""
    hs = _section_headings(text)
    for i, m in enumerate(hs):
        if m.group(1).strip() == SECTION:
            end = hs[i + 1].start() if i + 1 < len(hs) else len(text)
            head, tail = text[:m.start()].rstrip(), text[end:]
            return head + ("\n\n" + tail if tail.strip() else "\n"), text[m.end():end].strip()
    return text, ""


def parse_section(content: str) -> list[Entry] | None:
    """예전 섹션 내용을 기록으로. at은 'YYYY-MM-DD HH:MM'(반영함 줄은 시각이 없어 빈 글).
    의견 줄로 시작하지 않으면(사람이 다르게 쓴 섹션) None."""
    out: list[Entry] = []
    for line in content.splitlines():
        m, r = _LINE.match(line), _REPLY.match(line)
        if m:
            at, who, text = m.groups()
            reply = _REPLY_TEXT.match(text)
            out.append(Entry(at, who, "reply", text[reply.end():]) if reply else Entry(at, who, "comment", text))
        elif not out:
            if line.strip():
                return None
        elif r:
            out.append(Entry("", "", "reply", r.group(1)))
        else:
            out[-1].text += "\n" + line
    if not out or out[0].kind != "comment":
        return None
    for e in out:
        e.text = e.text.strip()
    return out


def reply_text(content: str) -> str:
    """에이전트가 예전 방식('검토 의견' 섹션에 '- 반영함: ...')으로 보낸 글에서 반영 내용만."""
    out = []
    for line in content.strip().splitlines():
        if _LINE.match(line) and "반영함" not in line:
            continue  # 섹션을 통째로 다시 보내며 옮겨 적은 사람의 의견
        m = _REPLY.match(line)
        out.append(m.group(1) if m else line)
    return "\n".join(out).strip()
