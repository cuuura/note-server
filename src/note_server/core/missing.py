"""빠진 연결: 뜻이 비슷한데 서로 이어지지 않은 노트 짝을 보여 주고, 사람이 맡기면 AI가 읽어 보고 잇는다.

- 짝은 뜻으로 찾기(semantic)가 계산해 둔 벡터로만 고른다(AI를 부르지 않는다). 비밀 노트는 그 계산에 없어서 나오지 않는다.
- '내 Claude로 잇기'를 누르면 짝의 노트 번호를 적은 수집함 노트를 만들어 그 번호로 회원의 Claude를 실행한다(지식 후보와 같은 방식).
- AI는 link_notes로 한 번에 답한다. 맡긴 짝만 이을 수 있고, 답에서 뺀 짝은 '관련 없음'으로 적어 다시 보이지 않는다.
- 맡긴 짝은 사람이 이으라고 고른 것이라 검증된 노트에도 잇는다. 바뀌는 것은 related뿐이고 끊기로 되돌린다.
- 맡긴 기록·결과·뺀 짝은 볼트의 .note-server/missing.json에 노트 번호로 둔다.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from .errors import NoteError
from .knowledge import RUN_WAIT
from .note import Note, link_targets
from .relate import cut_between, items_of
from .schema import INBOX, LOGS, NOTES, SCHEDULE

if TYPE_CHECKING:
    from .vault import Agent

FILE = ".note-server/missing.json"
PAIR_MIN = 0.65  # 실제 노트 47개로 잰 값. 이보다 낮으면 고객사만 같은 짝이 많이 섞인다
MAX_BATCH = 10  # 한 번에 맡기는 짝
PER_NOTE = 3  # 노트 하나가 목록에 나오는 짝. related도 이만큼 차면 더 권하지 않는다
MAX_WHY = 80
KEEP_LAST = 7 * 24 * 3600  # 결과를 보여 주는 시간(초)


class MissingStore:
    """{"skip": [{"a","b","who","at"}], "run": {"inbox","pairs","at","by","url","error","auto"} 또는 없음,
    "last": {"at","links": [[a, b, 이유]], "none": 안 이은 짝 수} 또는 없음}"""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, Any]:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return {"skip": list(d.get("skip") or []), "run": d.get("run"), "last": d.get("last")}
        except (OSError, ValueError, AttributeError, TypeError):
            return {"skip": [], "run": None, "last": None}

    def save(self, d: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)


class MissingMixin:
    """Vault에 얹는 빠진 연결 기능."""

    def missing_run(self, d: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """맡긴 상태: ask(요청문을 붙여 넣을 차례)·running·failed. 맡긴 것이 없거나 끝났으면 None."""
        run = (d or self.missing.load())["run"]
        if not run:
            return None
        try:
            rel = self.path_of_ref(str(run["inbox"]))
        except NoteError:
            return None  # 수집함 노트를 지웠다
        if not rel.startswith(INBOX + "/") or (self.index.get_meta(rel) or {}).get("status") != "new":
            return None
        if not run.get("auto"):
            state = "ask"
        elif not run.get("error") and time.time() - run["at"] < RUN_WAIT:
            state = "running"
        else:
            state = "failed"
        return {**run, "state": state, "path": rel}

    def missing_links(self) -> list[dict[str, Any]]:
        """뜻이 비슷한데 이어지지 않은 짝, 비슷한 것부터: {"a","b": 노트 번호, "paths", "text": 닮은 대목}."""
        rows = {r["path"]: r for r in self.index.context_rows()
                if r["path"].split("/", 1)[0] in (NOTES, LOGS, SCHEDULE) and r["number"] and r["status"] != "outdated"
                and r["type"] != "person" and not r["props"].get("repeat")}  # 반복 일정은 회차끼리 늘 비슷하다
        near = self.meaning.pairs(PAIR_MIN)
        if not rows or not near:
            return []
        names, linked = self.index.titles(), set()
        for r in self.index.link_rows():
            linked |= {frozenset((r["path"], names.get(t.lower()))) for t in (*r["links"], *r["src"])}
        d, cuts = self.missing.load(), self.links.load()
        skip = {frozenset((x["a"], x["b"])) for x in d["skip"]}
        full = {p for p, r in rows.items() if len(link_targets(r["props"].get("related"))) >= PER_NOTE}
        used: dict[str, int] = {}
        out = []
        for a, b, text in near:
            if a not in rows or b not in rows or frozenset((a, b)) in linked or (a in full and b in full):
                continue
            na, nb = rows[a]["number"], rows[b]["number"]
            if frozenset((na, nb)) in skip or cut_between(cuts, na, nb) or max(used.get(a, 0), used.get(b, 0)) >= PER_NOTE:
                continue
            used[a], used[b] = used.get(a, 0) + 1, used.get(b, 0) + 1
            out.append({"a": na, "b": nb, "paths": [a, b], "text": text})
        return out

    def missing_state(self) -> dict[str, Any]:
        """점검 칸용: {"items": 남은 짝, "run": 맡긴 상태(짝 포함), "last": 최근 결과}. 끊은 짝은 결과에서 뺀다."""
        d = self.missing.load()
        run, last = self.missing_run(d), d["last"]
        if last and time.time() - last["at"] < KEEP_LAST:
            cuts = self.links.load()
            links = [{"a": a, "b": b, "paths": p, "why": why} for a, b, why in last["links"]
                     if not cut_between(cuts, a, b) and (p := self._pair_paths(a, b))]
            last = {"made": len(last["links"]), "links": links, "none": last["none"]}
        else:
            last = None
        if run:
            run["items"] = [{"a": a, "b": b, "paths": p, "text": ""} for a, b in run["pairs"] if (p := self._pair_paths(a, b))]
        return {"items": [] if run else self.missing_links(), "run": run, "last": last}

    def _pair_paths(self, a: int, b: int) -> list[str] | None:
        try:
            return [self.path_of_ref(str(a)), self.path_of_ref(str(b))]
        except NoteError:
            return None

    def missing_skip(self, who: str, a: int, b: int, on: bool = True) -> None:
        """사람이 '✕'로 뺀 짝과 되돌리기."""
        with self._write_lock():
            d = self.missing.load()
            d["skip"] = [x for x in d["skip"] if {x["a"], x["b"]} != {a, b}]
            if on:
                if a == b or not self._pair_paths(a, b):
                    raise NoteError("not_found", "노트를 찾지 못했어요.")
                d["skip"].append({"a": a, "b": b, "who": who, "at": self._now().isoformat(timespec="seconds")})
            self.missing.save(d)

    def missing_start(self, agent: Agent, *, auto: bool) -> str | None:
        """짝을 맡길 수집함 노트를 만든다(다시 맡길 때는 있던 것을 쓴다). 그 번호를 돌려준다. 이미 도는 중이면 None."""
        with self._write_lock():
            d = self.missing.load()
            run = self.missing_run(d)
            if run and run["state"] == "running":
                return None
            if run:
                inbox, pairs = str(run["inbox"]), run["pairs"]
            else:
                pairs = [[x["a"], x["b"]] for x in self.missing_links()[:MAX_BATCH]]
                if not pairs:
                    raise NoteError("not_found", "이을 짝이 없어요.")
                inbox = self._missing_note(agent, pairs)
            d["run"] = {"inbox": inbox, "pairs": pairs, "at": time.time(), "by": agent.name, "url": "", "error": "", "auto": auto}
            self.missing.save(d)
            return inbox

    def _missing_note(self, agent: Agent, pairs: list[list[int]]) -> str:
        order = ["짝마다 두 노트를 read_note로 읽고, 한쪽을 볼 때 다른 쪽이 정말 도움이 되는지 판단한다. 고객사나 제품만 같으면 잇지 않는다.",
                 "다 읽은 뒤 link_notes를 한 번만 부른다. inbox에는 이 수집함 노트의 번호를, links에는 이을 짝만 이유와 함께 넣는다. "
                 "넣지 않은 짝은 관련 없음으로 적힌다. 이을 짝이 없으면 links를 빈 목록으로 보낸다.",
                 "이유는 왜 함께 볼지 40자 안팎으로 쓴다. 제목을 되풀이하지 않고, 노트에 없는 내용은 지어내지 않는다.",
                 "검증된 노트도 link_notes로 이을 수 있다. 노트를 새로 만들거나 다른 도구로 고치지 않는다. 짝에 없는 노트는 잇지 않는다."]
        return self._order_note(agent, source="빠진 연결", summary=f"노트 잇기: {len(pairs)}짝", name=f"노트 잇기 {len(pairs)}짝", message="노트 잇기 맡김",
                                body="사용자가 점검 화면에서 이을 짝을 맡긴 것.\n\n- 종류: 노트 잇기\n- 할 일: 없음\n- 짝\n"
                                + "\n".join(f"  - #{a} 와 #{b}" for a, b in pairs) + "\n- 지시\n" + "\n".join(f"  - {x}" for x in order))

    def missing_ran(self, url: str, error: str) -> None:
        with self._write_lock():
            d = self.missing.load()
            if d["run"]:
                d["run"] |= {"url": url, "error": error}
                self.missing.save(d)

    def missing_cancel(self, agent: Agent) -> None:
        """맡긴 것을 거두고 목록으로 돌아간다. 도는 중이면 거두지 않는다."""
        with self._write_lock():
            d = self.missing.load()
            run = self.missing_run(d)
            if run and run["state"] == "running":
                raise NoteError("bad_request", "지금 Claude가 잇고 있어요.")
            d["run"] = None
            self.missing.save(d)
        if run:
            self.delete(agent, note=run["path"], reason="노트 잇기 그만둠")

    def missing_runs(self) -> dict[str, dict[str, Any]]:
        """수집함 노트 번호("#95") → 내 Claude를 실행한 기록. 수집 화면이 같은 것을 두 번 맡기지 않게."""
        run = self.missing.load()["run"]
        return {f"#{run['inbox']}": {k: run[k] for k in ("at", "by", "url", "error")}} if run and run.get("auto") else {}

    def link_notes(self, agent: Agent, *, inbox: str, links: list[dict[str, Any]]) -> dict[str, Any]:
        """AI가 맡은 짝을 잇는다. 넣지 않은 짝은 관련 없음으로 적고 수집함 노트를 정리됨으로 바꾼다."""
        agent.require("draft")
        with self._write_lock():
            self.index.sync()
            d = self.missing.load()
            run = self.missing_run(d)
            if not run or self.locate(inbox) != run["path"]:
                raise NoteError("not_found", "맡긴 노트 잇기가 아니거나 이미 끝났습니다.",
                                fix="사용자가 점검 화면에서 맡긴 수집함 노트의 번호를 inbox에 넣으세요. 평소 연결은 related에 적습니다.")
            left = {frozenset(p) for p in run["pairs"]}
            todo: list[tuple[int, int, str]] = []
            for x in links:  # 하나라도 잘못됐으면 아무것도 잇지 않는다
                a, b = ((self.index.get_meta(self.locate(str(x.get(k) or ""))) or {}).get("number") for k in ("note", "to"))
                if frozenset((a, b)) not in left:
                    raise NoteError("not_in_batch", f"맡긴 짝이 아니거나 두 번 넣었습니다: {x.get('note')} 와 {x.get('to')}",
                                    fix="수집함 노트의 '짝'에 있는 것만 한 번씩 넣어 다시 보내세요.")
                why = " ".join(re.sub(r"[\[\]]", " ", str(x.get("why") or "")).split())
                if not why or len(why) > MAX_WHY:
                    raise NoteError("bad_reason", f"#{a} 와 #{b}: 이유가 없거나 {MAX_WHY}자를 넘습니다.", fix="왜 함께 볼지 40자 안팎으로 적으세요.")
                left.discard(frozenset((a, b)))
                todo.append((a, b, why))
            cuts = self.links.load()
            made = [[a, b, why] for a, b, why in todo if not cut_between(cuts, a, b) and self._link_pair(agent, a, b, why)]
            at = self._now().isoformat(timespec="seconds")
            d["skip"] += [{"a": min(p), "b": max(p), "who": agent.actor or agent.name, "at": at} for p in left]
            d["run"], d["last"] = None, {"at": time.time(), "links": made, "none": len(run["pairs"]) - len(made)}
            self._mark_inbox_done(f"[[{PurePosixPath(run['path']).stem}]]", "", agent)
            self.missing.save(d)
        return {"ok": True, "linked": [f"#{a} 와 #{b}: {why}" for a, b, why in made], "not_related": len(left)}

    def _link_pair(self, agent: Agent, a: int, b: int, why: str) -> bool:
        """한쪽 노트의 related에 적는다: 검증 전 노트 먼저, 그다음 관련 노트가 적은 쪽. 이미 이어져 있으면 False."""
        notes: list[tuple[str, Path, Note]] = []
        for n in (a, b):
            rel = self.locate(f"#{n}")
            self._writable(rel)
            full = self._resolve(rel)[1]
            notes.append((rel, full, Note.parse(full.read_text(encoding="utf-8"))))
        for (_, _, note), (other, _, _) in (notes, notes[::-1]):
            if any(self.index.path_of(t) == other for t in link_targets(note.properties.get("related"))):
                return False
        host, there = sorted(notes, key=lambda x: (x[2].properties.get("status") == "verified",
                                                   len(link_targets(x[2].properties.get("related")))))
        rel, full, note = host
        name = PurePosixPath(there[0]).stem
        note.properties["related"] = [*items_of(note.properties.get("related")), f"[[{name}]] {why}"]
        note.properties["updated"] = self._now().isoformat(timespec="seconds")
        self._write(rel, full, note.render(), agent, f"노트 잇기: {rel} ↔ {there[0]}")
        return True
