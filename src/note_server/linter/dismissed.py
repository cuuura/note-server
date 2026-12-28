"""볼트 점검에서 '문제 아님'을 누른 항목. 볼트의 .note-server/lint-ok.json 에 둔다(git·WebDAV·색인 밖).

{열쇠: {at, who, kind, refs, text}}. 열쇠에는 노트 번호가 들어 있어 노트를 옮기거나 이름을 바꿔도 따라간다.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path

FILE = ".note-server/lint-ok.json"
_LOCK = threading.Lock()  # 창구만 쓴다


class Dismissed:
    def __init__(self, root: Path):
        self.path = Path(root) / FILE

    def load(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def add(self, keys: list[str] | tuple[str, ...], who: str, kind: str, refs: list[str], text: str, now: datetime) -> None:
        with _LOCK:
            data = self.load()
            for k in keys:
                data[k] = {"at": now.isoformat(timespec="seconds"), "who": who, "kind": kind, "refs": refs, "text": text[:200]}
            self._save(data)

    def remove(self, keys: list[str]) -> bool:
        with _LOCK:
            data = self.load()
            hit = [k for k in keys if data.pop(k, None) is not None]
            if hit:
                self._save(data)
            return bool(hit)

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
