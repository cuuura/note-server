"""지식 후보: 끝난 일 가운데 원인이 확인된 것을 보여 주고, 사람이 고른 것만 AI가 지식 노트로 정리한다.

- 후보는 규칙으로만 고른다(AI를 부르지 않는다): 끝났고, '원인'이 적혀 있고 조사 중이 아니며, 이어진 다음 일도 모두 끝났고,
  아직 문제 해결 노트와 이어지지 않은 일정.
- '정리'를 누르면 무엇을 할지 적은 수집함 노트를 하나 만들어 그 번호로 회원의 Claude를 실행한다. 회원이 예약 작업에 넣어 둔
  지시문은 수집함 노트만 다루므로, 이렇게 하면 지시문을 바꾸지 않아도 된다. 정리하면 수집함 노트가 처리됨이 되어 끝난 것을 안다.
- 누른 기록과 '남기지 않음'은 볼트의 .note-server/knowledge.json에 일정 번호로 둔다.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from . import progress
from .errors import NoteError
from .graph_check import suggest
from .note import Note, link_targets
from .sametask import not_sure
from .schema import CONCEPTS, INBOX, NOTES
from .semantic import plain
from .situation import links_of

if TYPE_CHECKING:
    from .vault import Agent

FILE = ".note-server/knowledge.json"
RUN_WAIT = 30 * 60  # 맡긴 뒤 이 시간(초)이 지나도 그대로면 끝나지 않은 것으로 본다
_CAUSE = re.compile(r"^## 원인[ \t]*$", re.M)
_KIND = "troubleshooting"


class KnowledgeStore:
    """{일정 번호: {"skip": 남기지 않은 때} 또는 {"inbox": 수집함 노트 번호, "at", "by", "url", "error", "auto": 내 Claude로 실행했는지}}"""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, dict[str, Any]]:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return {str(k): v for k, v in d.items() if isinstance(v, dict)}
        except (OSError, ValueError, AttributeError):
            return {}

    def save(self, d: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)


def _last(body: str) -> progress.Entry | None:
    sec = Note.parse(body).section(progress.SECTION)
    return progress.last(progress.parse(sec.content)) if sec else None


class KnowledgeMixin:
    """Vault에 얹는 지식 후보 기능."""

    def _knowledge_inbox(self, rec: dict[str, Any]) -> tuple[str, str]:
        """누른 기록의 수집함 노트 (경로, 상태). 지웠으면 빈 글 둘."""
        try:
            rel = self.path_of_ref(str(rec.get("inbox") or ""))
        except NoteError:
            return "", ""
        return (rel, (self.index.get_meta(rel) or {}).get("status") or "") if rel.startswith(INBOX + "/") else ("", "")

    def _knowledge_run(self, rec: dict[str, Any] | None) -> dict[str, Any] | None:
        """정리를 맡긴 상태: ask(요청문을 붙여 넣을 차례)·running·failed·done. 맡긴 적이 없으면 None."""
        if not rec or not rec.get("inbox"):
            return None
        rel, status = self._knowledge_inbox(rec)
        if not rel:
            return None
        if status != "new":  # 새 노트를 만들었거나(done) 합쳤거나(merged) 수정 제안을 냈다(proposed)
            state = "done"
        elif not rec.get("auto"):
            state = "ask"
        elif not rec.get("error") and time.time() - rec["at"] < RUN_WAIT:
            state = "running"
        else:
            state = "failed"
        return {**rec, "state": state, "path": rel}

    def knowledge_candidates(self, *, similar: bool = False) -> list[dict[str, Any]]:
        """지식으로 남길 만한 끝난 일. 최근에 끝난 것 먼저. similar면 비슷한 지식 노트도 찾는다."""
        self.maybe_sync()
        rows = {r["path"]: r for r in self.index.context_rows()}
        found = [r for r in rows.values() if r["type"] == "task" and r["number"] and r["props"].get("state") == "done"
                 and _CAUSE.search(r["body"])]
        if not found:
            return []
        names, recs = self.index.titles(), self.knowledge.load()
        after: dict[str, list[str]] = {}
        for p, r in rows.items():
            for t in link_targets(r["props"].get("follows")) if r["type"] == "task" else ():
                if q := names.get(t.lower()):
                    after.setdefault(q, []).append(p)
        solved = {p: {names.get(x) for x in links_of(r)} for p, r in rows.items()
                  if r["type"] == _KIND and r["status"] != "outdated"}
        out = []
        for r in found:
            cause = Note.parse(r["body"]).section("원인")
            text = plain(cause.content).strip() if cause else ""
            if not text or not_sure(text) or recs.get(str(r["number"]), {}).get("skip"):
                continue
            mine = {names.get(x) for x in links_of(r)}
            if any(r["path"] in to or p in mine for p, to in solved.items()):
                continue  # 이미 문제 해결 노트가 있다
            rest, queue = [], [r["path"]]
            while queue:
                for q in after.get(queue.pop(0), ()):
                    if q != r["path"] and q not in rest:
                        rest.append(q)
                        queue.append(q)
            if any(rows[q]["props"].get("state") != "done" for q in rest):
                continue  # 남은 일이 끝나야 해결된 것이다
            run = self._knowledge_run(recs.get(str(r["number"])))
            if run and run["state"] == "done":
                continue
            fix = next((e for q in [*reversed(rest), r["path"]] if (e := _last(rows[q]["body"]))), None)
            out.append({"path": r["path"], "title": r["title"], "number": r["number"], "cause": text,
                        "completed": str(r["props"].get("completed") or ""), "project": r["props"].get("project"),
                        "fix": plain(fix.text).strip() if fix else "", "similar": None, "run": run})
        out.sort(key=lambda c: (c["completed"], c["number"]), reverse=True)
        if similar and out:
            pool = {p: {k: r[k] for k in ("title", "aliases", "body")} for p, r in rows.items()
                    if r["status"] != "outdated" and p.split("/", 1)[0] in (NOTES, CONCEPTS) and r["type"] != "person"}
            tasks = [c["path"] for c in out]
            got = suggest({**pool, **{p: {k: rows[p][k] for k in ("title", "aliases", "body")} for p in tasks}}, tasks,
                          {p: set(tasks) for p in tasks})
            for c in out:
                p = next((x["path"] for x in got.get(c["path"], []) if x["path"].startswith(NOTES + "/")), None)
                if p:
                    c["similar"] = {"path": p, "title": rows[p]["title"], "number": rows[p]["number"]}
        return out

    def knowledge_of(self, rel: str) -> dict[str, Any] | None:
        """노트 화면용: 이 일정이 후보면 그 정보, 정리를 마쳤으면 {"made": [만든 노트 경로]}, 아니면 None."""
        meta = self.index.get_meta(rel) or {}
        run = self._knowledge_run(self.knowledge.load().get(str(meta.get("number"))))
        if run and run["state"] == "done":
            props = self._inbox_props(run["path"])
            made = [p for t in link_targets(props.get("notes")) if (p := self.index.path_of(t))]
            return {"made": made} if made else None
        return next((c for c in self.knowledge_candidates() if c["path"] == rel), None)

    def _inbox_props(self, rel: str) -> dict[str, Any]:
        try:
            return Note.parse(self._resolve(rel)[1].read_text(encoding="utf-8")).properties
        except (OSError, ValueError, NoteError):
            return {}

    def knowledge_start(self, agent: Agent, number: str, *, auto: bool) -> str | None:
        """정리를 맡길 수집함 노트를 만든다(다시 맡길 때는 있던 것을 쓴다). 그 번호를 돌려준다. 이미 정리 중이면 None."""
        with self._write_lock():
            c = next((c for c in self.knowledge_candidates(similar=True) if str(c["number"]) == number), None)
            if not c:
                raise NoteError("not_found", "이미 정리했거나 후보가 아닌 일이에요.")
            if c["run"] and c["run"]["state"] == "running":
                return None
            inbox = str(c["run"]["inbox"]) if c["run"] else self._knowledge_note(agent, c)
            self.knowledge.save({**self.knowledge.load(), number: {
                "inbox": inbox, "at": time.time(), "by": agent.name, "url": "", "error": "", "auto": auto}})
            return inbox

    def _knowledge_note(self, agent: Agent, c: dict[str, Any]) -> str:
        order = [f"끝난 일정 #{c['number']}를 read_note로 읽는다. 이어진 앞뒤 일이 있으면 함께 읽는다.",
                 "원인과 해결을, 다음에 같은 일이 생겼을 때 쓸 문제 해결 노트(troubleshooting)로 정리한다. 그 일에만 해당하는 "
                 "경과·일정·연락 내용은 빼고, 노트에 없는 내용은 지어내지 않는다.",
                 f"비슷한 지식 노트가 있는지 먼저 찾고{', 특히 #' + str(c['similar']['number']) + '를 읽어 보고' if c['similar'] else ''}, "
                 "같은 문제면 새로 만들지 말고 거기에 합친다.",
                 f"정리한 노트의 related에 #{c['number']}의 제목을 넣는다. 일정은 새로 만들지 않는다."]
        return self._order_note(agent, source="지식 후보", summary=f"지식 정리: {c['title']}", name=f"지식 정리 {c['number']}번",
                                message=f"지식 정리 맡김: {PurePosixPath(c['path']).stem}", project=c["project"],
                                body="사용자가 지식 후보에서 골라 정리를 맡긴 것.\n\n- 종류: 문제 해결\n- 할 일: 없음\n- 지시\n"
                                + "\n".join(f"  - {x}" for x in order))

    def _order_note(self, agent: Agent, *, source: str, summary: str, name: str, body: str, message: str, project: Any = None) -> str:
        """내 Claude에 맡길 일을 적은 수집함 노트를 만들고 번호를 돌려준다. 잠금 안에서 부른다."""
        now = self._now()
        props = {"type": "inbox", "status": "new", "source": source, "author": agent.name,
                 "created": now.isoformat(timespec="seconds"), "confirmed": now.isoformat(timespec="seconds"),
                 "confirmed_by": agent.name, "summary": summary}
        if project:
            props["project"] = project
        base = f"{INBOX}/{now:%Y-%m-%d %H%M} {name}"
        rel, n = f"{base}.md", 2
        while (self.root / rel).exists():
            rel, n = f"{base} ({n}).md", n + 1
        rel, full = self._resolve(rel)
        note = Note.parse(f"## 확인한 내용\n\n{body}")
        note.properties = props
        self._write(rel, full, note.render(), agent, message)
        return str(self._number_of(full))

    def knowledge_ran(self, number: str, url: str, error: str) -> None:
        """내 Claude를 실행한 결과를 적는다."""
        with self._write_lock():
            d = self.knowledge.load()
            if number in d:
                d[number] |= {"url": url, "error": error}
                self.knowledge.save(d)

    def knowledge_skip(self, agent: Agent, number: str, on: bool = True) -> None:
        """'남기지 않음'과 되돌리기. 맡기려고 만든 수집함 노트가 아직 그대로면 휴지통으로 보낸다."""
        with self._write_lock():
            c = next((c for c in self.knowledge_candidates() if str(c["number"]) == number), None)
            if on and not c:
                raise NoteError("not_found", "이미 정리했거나 후보가 아닌 일이에요.")
            if on and c["run"]:
                self.guard_work(c["run"]["path"])
            d = self.knowledge.load()
            d.pop(number, None)
            if on:
                d[number] = {"skip": self._now().isoformat(timespec="seconds")}
            self.knowledge.save(d)
        if on and c["run"]:
            self.delete(agent, note=c["run"]["path"], reason="지식으로 남기지 않음")

    def knowledge_runs(self) -> dict[str, dict[str, Any]]:
        """수집함 노트 번호("#95") → 내 Claude를 실행한 기록. 수집 화면이 같은 것을 두 번 맡기지 않게."""
        return {f"#{r['inbox']}": {k: r[k] for k in ("at", "by", "url", "error")}
                for r in self.knowledge.load().values() if r.get("inbox") and r.get("auto")}
