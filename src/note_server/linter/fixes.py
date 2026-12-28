"""볼트 점검의 '고치기': 고른 항목을 회원의 Claude에 맡기고, 고치는 중·결과를 기억한다.

- 누르면 무엇을 고칠지 적은 수집함 노트를 만들어 그 번호로 회원의 Claude를 실행한다(지식 후보·빠진 연결과 같은 방식).
- AI는 검증 전 노트는 바로 고치고, 검증된 노트에는 수정 제안을 올린다. 끝나면 finish_fixes로 항목마다 결과를 한 줄씩 알린다.
- 정말 고쳐졌는지는 AI의 말이 아니라 점검으로 본다. 고쳐지면 목록에서 사라지고, 남아 있으면 AI가 남긴 말과 함께 그대로 보인다.
- 기록은 볼트의 .note-server/fixes.json에 둔다. 항목은 종류와 노트 번호(Item.id)로 가리킨다.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core.errors import NoteError
from ..core.knowledge import RUN_WAIT
from ..core.schema import INBOX
from .findings import Item, items
from .lint import load_report

if TYPE_CHECKING:
    from ..core.vault import Agent, Vault

FILE = ".note-server/fixes.json"
MAX_BATCH = 10  # 한 번에 맡기는 항목
MAX_NOTE = 100
KEEP = 7 * 24 * 3600  # 결과를 보여 주는 시간(초)
RESULTS = ("fixed", "proposed", "none")


class Fixes:
    """{"runs": [{"inbox", "ids": [항목], "at", "by", "url", "error"}], "said": {항목: {"result", "note", "at", "keys", "refs"}}}"""

    def __init__(self, vault: Vault):
        self.v = vault
        self.path = vault.root / FILE

    # --- 기록 ---
    def load(self) -> dict[str, Any]:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return {"runs": list(d.get("runs") or []), "said": dict(d.get("said") or {})}
        except (OSError, ValueError, AttributeError, TypeError):
            return {"runs": [], "said": {}}

    def _save(self, d: dict[str, Any]) -> None:
        d["said"] = {k: v for k, v in d["said"].items() if time.time() - v["at"] < KEEP}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def _rel(self, run: dict[str, Any]) -> str:
        """아직 정리되지 않은 수집함 노트의 경로. 끝났거나 지웠으면 빈 글."""
        try:
            rel = self.v.path_of_ref(str(run["inbox"]))
        except NoteError:
            return ""
        return rel if rel.startswith(INBOX + "/") and (self.v.index.get_meta(rel) or {}).get("status") == "new" else ""

    @staticmethod
    def _running(run: dict[str, Any]) -> bool:
        return not run["error"] and time.time() - run["at"] < RUN_WAIT

    def todo(self) -> list[Item]:
        data = load_report(self.v)
        return items(self.v, data) if data else []

    # --- 화면 ---
    def state(self, todo: list[Item]) -> dict[str, dict[str, Any]]:
        """항목마다 보일 상태: running·failed(url, error), proposed(proposal), said(AI가 남긴 말). 없으면 넣지 않는다."""
        d, out = self.load(), {}
        waiting: dict[str, str] = {}
        for p in self.v.pending_proposals():
            waiting.setdefault(p.path, p.id)
        for run in d["runs"]:
            if self._rel(run):
                for i in run["ids"]:
                    out[i] = {"state": "running" if self._running(run) else "failed", "url": run["url"], "error": run["error"]}
        for it in todo:
            now = out.get(it.id)
            if now and now["state"] == "running":
                continue
            said = d["said"].get(it.id)
            if pid := next((waiting[p] for p in it.paths if p in waiting), ""):
                out[it.id] = {"state": "proposed", "proposal": pid}
            elif not now and said and set(it.keys) <= set(said["keys"]) and said["note"]:
                out[it.id] = {"state": "said", "note": said["note"]}
        return out

    def fixed(self, todo: list[Item]) -> list[dict[str, Any]]:
        """요즘 AI가 고쳤고 목록에서도 사라진 것, 최근 것부터: {kind, refs, note, at}."""
        left = {it.id for it in todo}
        rows = [{"kind": k.split(":", 1)[0], **v} for k, v in self.load()["said"].items()
                if v["result"] == "fixed" and k not in left and time.time() - v["at"] < KEEP]
        return sorted(rows, key=lambda r: -r["at"])

    def runs(self) -> dict[str, dict[str, Any]]:
        """수집함 노트 번호("#95") → 실행 기록. 수집 화면이 같은 것을 두 번 맡기지 않게."""
        return {f"#{r['inbox']}": {k: r[k] for k in ("at", "by", "url", "error")} for r in self.load()["runs"]}

    def notes(self, inbox: str) -> list[str]:
        """맡긴 실행이 고칠 노트 번호."""
        run = next((r for r in self.load()["runs"] if str(r["inbox"]) == inbox), None)
        return [n for i in (run["ids"] if run else []) for n in i.split(":", 1)[1].split(",") if n.isdecimal()]

    # --- 맡기기 ---
    def start(self, agent: Agent, ids: list[str]) -> str | None:
        """고른 항목(비우면 고칠 수 있는 것 앞에서부터 MAX_BATCH개)을 적은 수집함 노트를 만들고 번호를 돌려준다.
        고른 것이 이미 도는 중이면 None. 실패한 실행에 든 것을 다시 맡기면 그 실행은 거둔다."""
        drop: list[str] = []
        with self.v._write_lock():
            todo = self.todo()
            state = self.state(todo)
            free = [it for it in todo if it.ask and state.get(it.id, {}).get("state") not in ("running", "proposed")]
            if ids:
                pick = [it for it in free if it.id in ids]
                if not pick and any(state.get(i, {}).get("state") == "running" for i in ids):
                    return None
            else:  # 모두: AI가 보고 고칠 것이 없다고 한 것은 다시 맡기지 않는다
                pick = [it for it in free if state.get(it.id, {}).get("state") != "said"]
            pick = pick[:MAX_BATCH]
            if not pick:
                raise NoteError("not_found", "이미 고쳤거나 고칠 수 없는 항목이에요.")
            chosen, d, runs = {it.id for it in pick}, self.load(), []
            for run in d["runs"]:
                rel = self._rel(run)
                if rel and chosen & set(run["ids"]):
                    drop.append(rel)
                elif rel:
                    runs.append(run)
            inbox = self._order(agent, pick)
            for i in chosen:
                d["said"].pop(i, None)
            d["runs"] = [*runs, {"inbox": inbox, "ids": [it.id for it in pick], "keys": {it.id: list(it.keys) for it in pick},
                                 "at": time.time(), "by": agent.name, "url": "", "error": ""}]
            self._save(d)
        for rel in drop:
            self.v.delete(agent, note=rel, reason="다시 고치기")
        return inbox

    def _order(self, agent: Agent, pick: list[Item]) -> str:
        what = "\n".join(f"  - 항목 {n}: " + it.ask.replace("\n", "\n    ") for n, it in enumerate(pick, 1))
        order = ["항목마다 그 노트를 read_note로 읽고 적힌 대로 고친다. 노트에 없는 내용은 지어내지 않는다.",
                 "검증 전 노트는 바로 고친다. 검증된(verified) 노트는 propose_edit로 수정 제안을 올린다. "
                 "같은 노트의 항목이 여럿이면 한 번에 고친다.",
                 "고치는 도구의 inbox에는 이 수집함 노트를 넣지 않는다. 노트나 일정을 새로 만들지 않는다.",
                 "다 끝나면 finish_fixes를 한 번 부른다. inbox에는 이 수집함 노트의 번호를, results에는 항목마다 결과를 넣는다: "
                 "고쳤으면 fixed, 수정 제안을 올렸으면 proposed, 고칠 것이 없거나 못 고쳤으면 none. note에는 무엇을 고쳤는지 또는 왜 못 고쳤는지 "
                 "사용자가 읽을 한 줄을 쓴다."]
        return self.v._order_note(
            agent, source="볼트 점검", summary=f"노트 고치기: {len(pick)}건", name=f"노트 고치기 {len(pick)}건", message="노트 고치기 맡김",
            body="사용자가 볼트 점검에서 고치기를 맡긴 것.\n\n- 종류: 노트 고치기\n- 할 일: 없음\n- 고칠 것\n" + what
            + "\n- 지시\n" + "\n".join(f"  - {x}" for x in order))

    def ran(self, inbox: str, url: str, error: str) -> None:
        """내 Claude를 실행한 결과를 적는다."""
        with self.v._write_lock():
            d = self.load()
            for run in d["runs"]:
                if str(run["inbox"]) == inbox:
                    run |= {"url": url, "error": error}
                    self._save(d)

    def settle(self, todo: list[Item]) -> None:
        """끝을 알리지 않고 멈춘 실행 가운데 항목이 모두 사라진 것은 끝난 것으로 한다."""
        left = {it.id for it in todo}
        if not any(not self._running(r) and not left & set(r["ids"]) for r in self.load()["runs"]):
            return
        with self.v._write_lock():
            d, runs = self.load(), []
            for run in d["runs"]:
                rel = self._rel(run)
                if rel and (self._running(run) or left & set(run["ids"])):
                    runs.append(run)
                elif rel:
                    self._close(rel)
            d["runs"] = runs
            self._save(d)

    def _close(self, rel: str) -> None:
        from ..core.vault import Agent

        self.v._mark_inbox_done(f"[[{Path(rel).stem}]]", "", Agent("note-server", "full"))

    # --- AI의 답 ---
    def finish(self, agent: Agent, inbox: str, results: list[dict[str, Any]]) -> dict[str, Any]:
        agent.require("draft")
        with self.v._write_lock():
            self.v.index.sync()
            d, rel = self.load(), self.v.locate(inbox)
            run = next((r for r in d["runs"] if self._rel(r) == rel), None)
            if not run:
                raise NoteError("not_found", "맡긴 노트 고치기가 아니거나 이미 끝났습니다.",
                                fix="'노트 고치기' 수집함 노트의 번호를 inbox에 넣으세요.")
            said: dict[str, tuple[str, str]] = {}
            for x in results:  # 하나라도 잘못됐으면 아무것도 적지 않는다
                n, res = str(x.get("item") or "").strip(), str(x.get("result") or "")
                if not n.isdecimal() or not 1 <= int(n) <= len(run["ids"]) or run["ids"][int(n) - 1] in said:
                    raise NoteError("bad_item", f"항목 번호가 없거나 두 번 넣었습니다: {n or '(빈 값)'}",
                                    fix=f"수집함 노트의 항목 번호 1~{len(run['ids'])}을 한 번씩 넣으세요.")
                if res not in RESULTS:
                    raise NoteError("bad_result", f"항목 {n}: result는 {', '.join(RESULTS)} 중 하나입니다.")
                note = " ".join(str(x.get("note") or "").split())
                if not note or len(note) > MAX_NOTE:
                    raise NoteError("bad_note", f"항목 {n}: note가 없거나 {MAX_NOTE}자를 넘습니다.", fix="사용자가 읽을 한 줄로 적으세요.")
                said[run["ids"][int(n) - 1]] = (res, note)
            if len(said) < len(run["ids"]):
                miss = [str(n) for n, i in enumerate(run["ids"], 1) if i not in said]
                raise NoteError("missing_item", f"결과가 빠진 항목: {', '.join(miss)}", fix="모든 항목의 결과를 한 번에 보내세요.")
            for i, (res, note) in said.items():
                d["said"][i] = {"result": res, "note": note, "at": time.time(), "keys": run["keys"][i],
                                "refs": i.split(":", 1)[1].split(",")}
            d["runs"] = [r for r in d["runs"] if r is not run]
            self._close(rel)
            self._save(d)
        left = {it.id for it in self.todo()}
        still = [n for n, i in enumerate(run["ids"], 1) if said[i][0] == "fixed" and i in left]
        return {"ok": True, "message": "사용자의 볼트 점검 화면에 결과를 보였습니다.",
                **({"still_listed": still, "hint": "이 항목은 점검에 아직 걸립니다. 다시 읽고 남은 것이 있으면 고치세요."} if still else {})}

