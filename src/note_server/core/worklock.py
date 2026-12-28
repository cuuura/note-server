"""AI가 작업하는 동안 사람의 조작을 막는 잠금.

- 서버가 시작을 아는 작업만 잠근다: 내 Claude에 맡긴 것(수집함 정리·지식 정리·노트 잇기·노트 고치기)과 로컬 AI 재검토.
  대화창에서 바로 시킨 AI는 시작과 끝을 알 수 없어 저장할 때의 버전 비교로만 막는다.
- 맡긴 수집함 노트가 '정리 전(new)'에서 벗어나면 끝난 것으로 보고 푼다(Vault._write가 부른다). 끝을 알리지 않아도 RUN_WAIT 뒤에는 풀린다.
- 급하면 사람이 '잠금 풀기'로 푼다. AI를 멈추지는 못하므로, 그 뒤의 겹침은 버전 비교가 막는다.
- 창구와 수집 컨테이너가 함께 본다: 볼트의 .note-server/work-locks.json. 노트는 번호로 가리킨다(이름이 바뀌어도 그대로).
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .actors import SYSTEM_ACTORS
from .errors import NoteError
from .knowledge import RUN_WAIT

if TYPE_CHECKING:
    from .vault import Agent

FILE = ".note-server/work-locks.json"


class LockStore:
    """[{"inbox": 맡긴 수집함 노트 번호, "notes": [잠근 노트 번호], "local": 로컬 AI인지, "by", "at", "url"}]"""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> list[dict[str, Any]]:
        """아직 살아 있는 잠금."""
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
            return [r for r in rows if time.time() - r["at"] < RUN_WAIT]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def save(self, rows: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)


def is_person(agent: Agent) -> bool:
    """웹 화면의 사람인지(AI 앱·서버 작업이 아닌지)."""
    return agent.grade == "full" and not agent.via and agent.name not in SYSTEM_ACTORS


class WorkLockMixin:
    """Vault에 얹는 작업 잠금."""

    def _lock_no(self, rel: str) -> str:
        return str((self.index.get_meta(rel) or {}).get("number") or "")

    def work_of(self, rel: str) -> dict[str, Any] | None:
        """이 노트를 다루고 있는 AI 작업. 없으면 None."""
        rows = self.locks.load()
        no = self._lock_no(rel) if rows else ""
        return next((r for r in rows if no and no in r["notes"]), None)

    def guard_work(self, rel: str, agent: Agent | None = None) -> None:
        """작업 중인 노트면 거부한다. agent를 주면 사람일 때만."""
        if agent is not None and not is_person(agent):
            return
        if w := self.work_of(rel):
            raise NoteError("working", f"{'로컬 AI' if w['local'] else '내 Claude'}가 작업하고 있는 노트예요. 끝나면 저절로 풀려요.",
                            fix="급하면 노트 화면에서 '잠금 풀기'를 누르세요.")

    def work_start(self, by: str, inbox: str, notes: Iterable[str] = (), url: str = "") -> None:
        """내 Claude에 맡긴 수집함 노트와, 그 일로 고칠 노트를 잠근다(번호로)."""
        with self._write_lock():
            rows = [r for r in self.locks.load() if r["inbox"] != inbox]
            rows.append({"inbox": inbox, "notes": list(dict.fromkeys([inbox, *map(str, notes)])), "local": False,
                         "by": by, "at": time.time(), "url": url})
            self.locks.save(rows)

    def work_url(self, inbox: str, url: str) -> None:
        with self._write_lock():
            rows = self.locks.load()
            for r in rows:
                if r["inbox"] == inbox and not r["local"]:
                    r["url"] = url
            self.locks.save(rows)

    def _work_done(self, no: str) -> None:
        """맡긴 수집함 노트의 일이 끝났다. 쓰기 잠금 안에서 부른다."""
        rows = self.locks.load()
        left = [r for r in rows if r["local"] or r["inbox"] != no]
        if len(left) < len(rows):
            self.locks.save(left)

    def work_end(self, inbox: str) -> None:
        with self._write_lock():
            self._work_done(inbox)

    def work_free(self, rel: str) -> None:
        """사람이 누른 '잠금 풀기'. 맡긴 수집함 노트면 함께 잠근 노트도, 아니면 그 노트만 푼다."""
        with self._write_lock():
            no, rows = self._lock_no(rel), []
            for r in self.locks.load():
                if no and r["inbox"] == no:
                    continue
                r["notes"] = [n for n in r["notes"] if n != no]
                rows.append(r)
            self.locks.save([r for r in rows if r["notes"]])

    @contextmanager
    def work_local(self, rel: str, by: str) -> Iterator[None]:
        """로컬 AI가 이 노트를 다시 쓰는 동안 잠근다. 이미 다른 AI가 다루고 있으면 거부한다."""
        with self._write_lock():
            self.guard_work(rel)
            no, at = self._lock_no(rel), time.time()
            if no:
                self.locks.save([*self.locks.load(), {"inbox": no, "notes": [no], "local": True, "by": by, "at": at, "url": ""}])
        try:
            yield
        finally:
            with self._write_lock():
                rows = self.locks.load()
                left = [r for r in rows if not (r["local"] and r["inbox"] == no and r["at"] == at)]
                if len(left) < len(rows):
                    self.locks.save(left)

    def work_clear_local(self) -> None:
        """수집 서비스가 다시 떴다: 하다 만 로컬 AI 작업의 잠금을 푼다."""
        with self._write_lock():
            rows = self.locks.load()
            if any(r["local"] for r in rows):
                self.locks.save([r for r in rows if not r["local"]])

    # --- AI가 마지막으로 본 버전 ---
    def saw(self, agent: Agent, rel: str, version: str) -> None:
        """이 AI가 노트의 이 버전을 읽었거나 썼다."""
        self._seen[(agent.name, agent.via, rel)] = version

    def seen(self, agent: Agent, rel: str) -> str | None:
        return self._seen.get((agent.name, agent.via, rel))
