"""영역(area): 한 공간 안에서 노트를 개인/업무와 그 아래 소속(회사·단체)·주제로 나눈다.

- 영역은 노트(05-areas, type: area)다. parent로 상위 영역을 가리켜 나무를 이룬다. 최상위는 '업무'와 '개인'.
- 노트는 area 속성으로 영역을 직접 달거나, 프로젝트·고객사에서 물려받는다(직접 > 프로젝트 > 고객사).
- 영역이 없는 수집함 원본은 정리된 결과 노트의 영역을 따른다. 결과가 여러 영역이면 첫 결과의 영역으로 보이고, 찾기는 모두에서 된다.
  물려받는 값은 파일에 쓰지 않고 여기서 계산하므로, 고객사의 영역을 바꾸면 딸린 노트가 함께 옮겨 간다.
- 아무것도 없는 노트는 만들 때 서버가 기본 소속을 직접 적어 둔다(나중에 기본 소속을 바꿔도 옛 노트는 그대로).
- 영역으로 거를 때는 그 영역과 하위 영역 전부가 들어간다.

공간 설정(기본 소속)은 볼트 안 `.note-server/areas.json`에 둔다.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .note import Note, link_targets
from .schema import AREA_ROOTS

if TYPE_CHECKING:
    from .index import Index

WORK, PERSONAL = AREA_ROOTS


@dataclass
class AreaNode:
    name: str
    path: str
    parent: str | None = None
    kind: str = "topic"
    state: str = "active"
    number: int | None = None
    summary: str = ""
    aliases: list[str] = field(default_factory=list)
    extras: str = ""  # 이 영역의 노트에 함께 정리할 항목(예: 병원, 처방, 다음 예약)


class AreaSettings:
    """공간별 영역 설정: 기본 소속(AI가 영역을 못 정할 때 쓰는 업무 영역)."""

    def __init__(self, root: Path):
        self.path = Path(root) / ".note-server" / "areas.json"

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return data if isinstance(data, dict) else {}

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    @property
    def default(self) -> str:
        return str(self.load().get("default") or "")

    def set(self, **kw: Any) -> dict[str, Any]:
        d = self.load()
        d.update(kw)
        self.save(d)
        return d

    def mtime(self) -> int:
        try:
            return self.path.stat().st_mtime_ns
        except OSError:
            return 0


class AreaView:
    """영역 나무와 노트별 영역(직접·물려받음). 색인 한 시점의 계산 결과다."""

    def __init__(self, nodes: dict[str, AreaNode], rows: list[tuple], default: str = "",
                 results: dict[str, list[str]] | None = None):
        self.nodes = nodes  # 소문자 이름 -> 노드
        self._rows = rows
        self.default_name = default
        by_title = {r[1].lower(): r for r in rows}
        self._eff: dict[str, str | None] = {}
        self._why: dict[str, str] = {}
        self._personal: dict[str | None, bool] = {}

        def norm(name: str | None) -> str | None:
            if not name:
                return None
            n = self.nodes.get(name.lower())
            return n.name if n else name

        def eff(row: tuple, depth: int = 0) -> tuple[str | None, str]:
            path, title, ty, area, cust, proj = row
            if ty == "area":
                return title, "self"
            if area:
                return norm(area), "area"
            if depth > 3:
                return None, ""
            for key, why in ((proj, "project"), (cust, "customer")):
                for t in (key or "").split(","):
                    src = by_title.get(t.strip().lower()) if t.strip() else None
                    if src is not None and src[0] != path:
                        got, _ = eff(src, depth + 1)
                        if got:
                            return got, why
            return None, ""

        for r in rows:
            a, why = eff(r)
            self._eff[r[0]] = a
            if why:
                self._why[r[0]] = why
        self._also: dict[str, set[str]] = {}  # 결과가 여러 영역에 걸친 수집함 원본 → 그 영역들(소문자)
        for path, names in (results or {}).items():
            if self._eff.get(path):
                continue
            got = [a for n in names if (src := by_title.get(n.lower())) and (a := self._eff.get(src[0]))]
            if got:
                self._eff[path], self._why[path] = got[0], "notes"
                self._also[path] = {a.lower() for a in got}

    # --- 나무 ---
    def node(self, name: str | None) -> AreaNode | None:
        return self.nodes.get((name or "").strip().lower()) if name else None

    def chain(self, name: str) -> list[AreaNode]:
        """맨 위 영역부터 name까지. 고리가 있어도 멈춘다."""
        out: list[AreaNode] = []
        seen: set[str] = set()
        n = self.node(name)
        while n is not None and n.name.lower() not in seen:
            seen.add(n.name.lower())
            out.append(n)
            n = self.node(n.parent)
        return list(reversed(out))

    def path_of(self, name: str | None) -> str:
        """'업무/아카넷' 꼴. 모르는 이름이면 그 이름 그대로."""
        if not name:
            return ""
        ch = self.chain(name)
        return "/".join(n.name for n in ch) if ch else name

    def root_of(self, name: str | None) -> str | None:
        ch = self.chain(name or "")
        return ch[0].name if ch else None

    def is_past(self, name: str | None) -> bool:
        """그 영역이나 상위 영역 중 하나라도 지난(past) 영역인가."""
        return any(n.state == "past" for n in self.chain(name or ""))

    def descendants(self, name: str) -> set[str]:
        """name과 그 아래 모든 영역의 소문자 이름."""
        root = self.node(name)
        if root is None:
            return {name.strip().lower()}
        kids: dict[str, list[str]] = {}
        for n in self.nodes.values():
            if n.parent:
                kids.setdefault(n.parent.lower(), []).append(n.name.lower())
        out, todo = set(), [root.name.lower()]
        while todo:
            k = todo.pop()
            if k in out:
                continue
            out.add(k)
            todo.extend(kids.get(k, []))
        return out

    # --- 노트 ---
    def area_of(self, path: str) -> str | None:
        return self._eff.get(path)

    def is_personal(self, path: str) -> bool:
        """'개인' 영역(하위 포함)에 드는 노트인가. 영역이 없는 노트는 업무로 본다."""
        a = self._eff.get(path)
        if a not in self._personal:
            self._personal[a] = self.root_of(a) == PERSONAL
        return self._personal[a]

    def personal_paths(self) -> set[str]:
        return {p for p in self._eff if self.is_personal(p)}

    def source_of(self, path: str) -> str:
        """영역을 어디서 얻었나: area(직접)·project·customer·self(영역 노트)·notes(정리된 결과) 또는 ''(없음)."""
        return self._why.get(path, "")

    def paths_in(self, name: str) -> set[str]:
        """그 영역(과 하위 영역)에 드는 노트 경로. 영역 노트 자신들도 들어간다."""
        keys = self.descendants(name)
        return {p for p, a in self._eff.items() if a and (a.lower() in keys or self._also.get(p, set()) & keys)}

    def counts(self) -> dict[str, int]:
        """영역(소문자) -> 그 영역에 직접 든 노트 수(영역 노트 제외)."""
        out: dict[str, int] = {}
        for r in self._rows:
            a = self._eff.get(r[0])
            if a and r[2] != "area":
                out[a.lower()] = out.get(a.lower(), 0) + 1
        return out

    def customer_counts(self) -> dict[str, int]:
        """고객사 이름(소문자) -> 그 고객사를 단 노트 수."""
        out: dict[str, int] = {}
        for r in self._rows:
            for t in {t.strip().lower() for t in (r[4] or "").split(",") if t.strip()}:
                out[t] = out.get(t, 0) + 1
        return out

    def unassigned(self) -> list[str]:
        return sorted(r[0] for r in self._rows if not self._eff.get(r[0]) and not r[0].startswith("00-inbox/"))

    def default_org(self) -> str | None:
        """AI가 영역을 못 정한 업무 노트에 쓸 영역: 기본 소속(지금 쓰는 소속이면), 없으면 '업무'."""
        d = self.node(self.default_name)
        if d is not None and not self.is_past(d.name):
            return d.name
        w = self.node(WORK)
        return w.name if w else None

    def tree(self) -> list[dict[str, Any]]:
        """나무 순서(깊이 우선, 이름순)로 펼친 목록."""
        counts = self.counts()
        kids: dict[str, list[AreaNode]] = {}
        roots: list[AreaNode] = []
        for n in self.nodes.values():
            p = self.node(n.parent)
            if p is None:
                roots.append(n)
            else:
                kids.setdefault(p.name.lower(), []).append(n)
        order = {r.lower(): i for i, r in enumerate(AREA_ROOTS)}
        roots.sort(key=lambda n: (order.get(n.name.lower(), 99), n.name))
        out: list[dict[str, Any]] = []
        seen: set[str] = set()

        def walk(n: AreaNode, depth: int) -> None:
            if n.name.lower() in seen:
                return
            seen.add(n.name.lower())
            total = sum(counts.get(k, 0) for k in self.descendants(n.name))
            out.append({
                "name": n.name, "path": self.path_of(n.name), "parent": self.node(n.parent).name if self.node(n.parent) else None,
                "kind": n.kind, "state": n.state, "depth": depth, "number": n.number, "summary": n.summary, "extras": n.extras,
                "aliases": n.aliases, "notes": counts.get(n.name.lower(), 0), "notes_with_children": total,
                "note_path": n.path, "default": n.name.lower() == (self.default_name or "").lower(),
            })
            for k in sorted(kids.get(n.name.lower(), []), key=lambda x: x.name):
                walk(k, depth + 1)

        for r in roots:
            walk(r, 0)
        return out


def build(index: Index, vault_root: Path, default: str = "") -> AreaView:
    rows = index.area_rows()
    nodes: dict[str, AreaNode] = {}
    for path, title, ty, parent, _c, _p in rows:
        if ty != "area":
            continue
        try:
            pr = Note.parse((vault_root / path).read_text(encoding="utf-8")).properties
        except (OSError, ValueError, UnicodeDecodeError):
            pr = {}
        kind = pr.get("kind") if pr.get("kind") in ("org", "topic") else "topic"
        state = pr.get("state") if pr.get("state") in ("active", "past") else "active"
        num = pr.get("number")
        nodes[title.lower()] = AreaNode(
            title, path, parent, kind, state, num if isinstance(num, int) else None,
            str(pr.get("summary") or ""), [str(a) for a in (pr.get("aliases") or []) if a],
            str(pr.get("extras") or ""),
        )
    return AreaView(nodes, rows, default, index.inbox_results())


def area_link(name: str) -> str:
    return f"[[{name}]]"


def first_target(v: Any) -> str | None:
    t = link_targets(v)
    return t[0] if t else None
