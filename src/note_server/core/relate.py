"""이유가 보이는 연결: 관련 노트(related)마다 왜 이었는지 한 줄, 누가 이었는지, 사람이 끊은 연결.

- 이유는 노트 속성에 링크와 함께 둔다: related: ["[[노트 이름]] 이은 이유"]. 이름을 바꾸거나 되돌려도 따라간다.
- 누가 이었는지와 사람이 끊은 짝은 볼트의 .note-server/links.json에 노트 번호로 둔다(본문·속성이 아니라서 노트가 지저분해지지 않는다).
- 끊은 짝은 AI가 어느 쪽에서도 다시 잇지 못한다. 사람이 다시 이으면 풀린다(2026-12-26 사용자 결정: AI가 잇고 사람은 끊기만).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from .errors import NoteError
from .note import WIKILINK_RE, Note, code_spans, link_targets
from .semantic import plain

if TYPE_CHECKING:
    from .vault import Agent

LINK_FILE = ".note-server/links.json"
MAX_MENTIONS = 50
_LEAD = " \t:：|·,-–—()"
_SENT = re.compile(r"(?<=[.!?。])\s+")


def items_of(value: Any) -> list[str]:
    return [str(x) for x in (value if isinstance(value, list) else [value]) if x not in (None, "")]


def reason_of(item: str) -> str:
    """'[[노트]] 이은 이유' → '이은 이유'. 이유가 없으면 빈 글."""
    return " ".join(WIKILINK_RE.sub(" ", item).split()).strip(_LEAD)


def as_links(value: Any) -> list[str]:
    """이유를 뺀 링크만. 속성 표처럼 이름만 보일 곳에 쓴다."""
    return [f"[[{t}]]" for t in link_targets(value)] or items_of(value)


def keep_reasons(new: Any, old: Any) -> list[str]:
    """이유 없이 이름만 온 목록(웹 편집 칸)에 예전 이유를 다시 붙인다."""
    had = {t.lower(): x for x in items_of(old) for t in link_targets(x)[:1]}
    return [had.get(t[0].lower(), x) if (t := link_targets(x)) and not reason_of(x) else x for x in items_of(new)]


def sentence_with(body: str, title: str) -> tuple[str, str]:
    """본문에서 [[title]]이 나오는 문장과, 그 안에서 링크가 보이는 말. 없으면 빈 글 둘."""
    spans = code_spans(body)
    for m in WIKILINK_RE.finditer(body):
        if m.group(1).strip().lower() != title.lower() or any(a <= m.start() < b for a, b in spans):
            continue
        start = body.rfind("\n", 0, m.start()) + 1
        end = body.find("\n", m.end())
        line = body[start:end if end >= 0 else len(body)]
        label = plain(m.group(0))
        text = plain(line.lstrip("# "))
        return next((s for s in _SENT.split(text) if label in s), text), label
    return "", ""


class LinkStore:
    """{"by": {노트 번호: {이은 노트 번호: 누가}}, "cuts": [{"a","b","at","who","items": [[노트 번호, 끊기 전 항목]]}]}"""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, Any]:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return {"by": dict(d.get("by") or {}), "cuts": list(d.get("cuts") or [])}
        except (OSError, ValueError, AttributeError, TypeError):
            return {"by": {}, "cuts": []}

    def save(self, d: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)


def cut_between(d: dict[str, Any], a: int | None, b: int | None) -> dict[str, Any] | None:
    return next((c for c in d["cuts"] if a and b and {c.get("a"), c.get("b")} == {a, b}), None)


class RelateMixin:
    """Vault에 얹는 연결 기능."""

    def _number_at(self, title: str) -> int | None:
        p = self.index.path_of(title)
        return (self.index.get_meta(p) or {}).get("number") if p else None

    def _related_added(self, old: Any, new: Any) -> list[tuple[str, int]]:
        had = {t.lower() for t in link_targets(old)}
        return [(t, n) for t in link_targets(new) if t.lower() not in had and (n := self._number_at(t))]

    def check_cuts(self, number: int | None, old: Any, new: Any, agent: Agent) -> None:
        """AI가 사람이 끊은 짝을 다시 이으려 하면 거절한다. old·new는 related 값."""
        if not self._by_ai(agent) or not number:
            return
        added = self._related_added(old, new)
        d = self.links.load() if added else None
        bad = [t for t, n in added if cut_between(d, number, n)]
        if bad:
            raise NoteError("cut_link", f"사용자가 끊은 연결입니다: {', '.join(bad)}",
                            fix="related에서 이 노트를 빼고 다시 보내세요. 다른 방법으로 다시 잇지 마세요.", details={"links": bad})

    def _by_ai(self, agent: Agent) -> bool:
        from .actors import AI_UNKNOWN, account_ai

        return bool(agent.via or account_ai(agent.name) or agent.actor == AI_UNKNOWN)

    def _note_links(self, number: int | None, old: Any, new: Any, agent: Agent) -> None:
        """저장한 뒤: 새로 이은 사람(AI)을 적고, 사람이 다시 이은 짝은 끊음을 푼다."""
        added = self._related_added(old, new)
        if not number or not added or not agent.actor:
            return
        d = self.links.load()
        by = d["by"].setdefault(str(number), {})
        for _, n in added:
            by[str(n)] = agent.actor
            if c := cut_between(d, number, n):
                d["cuts"].remove(c)
        self.links.save(d)

    def _note_at(self, rel: str) -> Note | None:
        try:
            return Note.parse(self._resolve(rel)[1].read_text(encoding="utf-8"))
        except (NoteError, OSError, ValueError):
            return None

    def connections(self, rel: str) -> dict[str, Any]:
        """노트 화면의 연결. related: 서로 이은 노트(이유·누가·끊을 수 있음), mentions: 이 노트를 언급한 노트(그 문장이나 속성 이름).
        cut: 끊어 둔 짝의 노트 번호."""
        me = self._note_at(rel)
        if me is None:
            return {"related": [], "mentions": [], "cut": []}
        title, d = PurePosixPath(rel).stem, self.links.load()
        number = me.properties.get("number")
        by = lambda a, b: (d["by"].get(str(a)) or {}).get(str(b), "")  # noqa: E731
        related: dict[str, dict[str, Any]] = {}
        for item in items_of(me.properties.get("related")):
            for t in link_targets(item)[:1]:
                p = self.index.path_of(t)
                if p and p != rel:
                    n = (self.index.get_meta(p) or {}).get("number")
                    related.setdefault(p, {"path": p, "why": reason_of(item) or sentence_with(me.body, t)[0], "by": by(number, n)})
        mentions = []
        back = self._backlinks(title)
        for p in back[:MAX_MENTIONS]:
            n = self._note_at(p) if p != rel else None
            if n is None:
                continue
            mine = [x for x in items_of(n.properties.get("related")) if title.lower() in (t.lower() for t in link_targets(x))]
            text, label = sentence_with(n.body, title)
            if mine:
                got = related.setdefault(p, {"path": p, "why": "", "by": by(n.properties.get("number"), number)})
                got["why"] = got["why"] or reason_of(mine[0]) or text
            elif p not in related:
                props = [k for k, v in n.properties.items() if title.lower() in (t.lower() for t in link_targets(v))]
                mentions.append({"path": p, "text": text, "label": label, "props": props})
        return {"related": list(related.values()), "mentions": mentions, "more": max(0, len(back) - MAX_MENTIONS),
                "cut": [c["b"] if c["a"] == number else c["a"] for c in d["cuts"] if number in (c.get("a"), c.get("b"))]}

    def cut_link(self, who: str, ref: str, other: str) -> None:
        """사람이 관련 노트 연결을 끊는다. 어느 쪽 노트에 적혔든 빼고, AI가 다시 잇지 못하게 적어 둔다."""
        with self._write_lock():
            self.index.sync()
            pair = [self.locate(ref), self.locate(other)]
            for p in pair:
                self._writable(p)
                self.guard_work(p)
            numbers = [(self.index.get_meta(p) or {}).get("number") for p in pair]
            if None in numbers or pair[0] == pair[1]:
                raise NoteError("bad_request", "끊을 수 없는 연결입니다.")
            taken = []
            for here, there, number in ((pair[0], pair[1], numbers[0]), (pair[1], pair[0], numbers[1])):
                note = self._note_at(here) if here.endswith(".md") else None
                name = PurePosixPath(there).stem.lower()
                items = items_of(note.properties.get("related")) if note else []
                gone = [x for x in items if name in (t.lower() for t in link_targets(x))
                        or any(self.index.path_of(t) == there for t in link_targets(x))]
                if not gone:
                    continue
                left = [x for x in items if x not in gone]
                self._system_props_as(here, {"related": left} if left else {}, ("related",), who,
                                      f"연결 끊기: {here} ↔ {there}")
                taken += [[number, x] for x in gone]
            if not taken:
                return  # 이미 끊겼다
            d = self.links.load()
            if (old := cut_between(d, *numbers)) is not None:
                d["cuts"].remove(old)
            d["cuts"].append({"a": numbers[0], "b": numbers[1], "at": self._now().isoformat(timespec="seconds"),
                              "who": who, "items": taken})
            self.links.save(d)

    def uncut_link(self, who: str, ref: str, other: str) -> None:
        """끊은 것을 되돌린다: 끊기 전 항목(이유 포함)을 원래 노트에 다시 넣는다."""
        with self._write_lock():
            self.index.sync()
            numbers = [(self.index.get_meta(self.locate(x)) or {}).get("number") for x in (ref, other)]
            d = self.links.load()
            c = cut_between(d, *numbers)
            if c is None:
                return
            by = {k: dict(v) for k, v in d["by"].items()}
            for number, item in c.get("items") or []:
                try:
                    rel = self.locate(f"#{number}")
                except NoteError:
                    continue
                note = self._note_at(rel)
                items = items_of(note.properties.get("related")) if note else []
                had = {t.lower() for t in link_targets(items)}
                if note is not None and not had & {t.lower() for t in link_targets(item)}:
                    self._system_props_as(rel, {"related": [*items, item]}, (), who, f"연결 되돌리기: {rel}")
            d = self.links.load()
            d["cuts"] = [x for x in d["cuts"] if {x.get("a"), x.get("b")} != set(numbers)]
            d["by"] = {**d["by"], **by}  # 처음에 이은 이름을 되살린다
            self.links.save(d)
