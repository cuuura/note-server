"""노트 공개 링크: 로그인 없이 읽기만 할 수 있는 주소(/share/<토큰>).

볼트 안 `.note-server/shares.json`에 둔다(노트가 아니라 색인·동기화 대상이 아니다).
토큰은 추측할 수 없는 무작위 값이고, 노트 하나에 링크 하나. 만료 기본 30일(무제한도 가능), 지나면 열리지 않는다. 링크를 끄면 토큰을 지운다(다시 켜면 새 주소).
노트는 번호로 찾아(옮기거나 이름을 바꿔도 유지) 번호가 없으면 경로로 찾는다. 노트가 지워지면 링크도 열리지 않는다.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

TOKEN = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
DEFAULT_DAYS = 30  # 기본 만료: 한 달. 0이면 무제한
DAY_CHOICES = (1, 7, 30, 90, 365, 0)


def _expired(e: dict[str, Any], now: datetime | None = None) -> bool:
    exp = e.get("expires")
    if not exp:
        return False
    try:
        return datetime.fromisoformat(str(exp)) <= (now or datetime.now(UTC))
    except ValueError:
        return True


class Shares:
    def __init__(self, root: Path):
        self.path = Path(root) / ".note-server" / "shares.json"
        self._lock = threading.Lock()

    def load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        links = data.get("links") if isinstance(data, dict) else None
        now = datetime.now(UTC)  # 만료된 링크는 없는 것으로 본다(다음 저장 때 파일에서도 빠진다)
        return {k: v for k, v in (links or {}).items()
                if isinstance(v, dict) and TOKEN.match(k) and not _expired(v, now)}

    def _save(self, links: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"links": links}, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def get(self, token: str) -> dict[str, Any] | None:
        if not TOKEN.match(token or ""):
            return None
        return self.load().get(token)

    def token_for(self, resolve, path: str) -> str | None:
        """이 노트에 켜 둔 링크의 토큰. resolve(entry)는 링크가 가리키는 지금 경로(없으면 None)."""
        for tok, e in self.load().items():
            if resolve(e) == path:
                return tok
        return None

    def create(self, resolve, path: str, number: int | None, by: str, days: int = DEFAULT_DAYS) -> str:
        """링크를 켠다. 이미 있으면 같은 주소를 두고 만료만 새로 정한다. days=0이면 무제한."""
        days = days if days in DAY_CHOICES else DEFAULT_DAYS
        now = datetime.now(UTC)
        expires = (now + timedelta(days=days)).isoformat(timespec="seconds") if days else None
        with self._lock:
            links = self.load()
            tok = next((t for t, e in links.items() if resolve(e) == path), None)
            if tok:
                links[tok]["expires"] = expires
            else:
                tok = secrets.token_urlsafe(18)
                links[tok] = {"path": path, "number": number, "by": by,
                              "created": now.isoformat(timespec="seconds"), "expires": expires}
            self._save(links)
            return tok

    def revoke(self, resolve, path: str) -> bool:
        with self._lock:
            links = self.load()
            gone = [t for t, e in links.items() if resolve(e) == path]
            for t in gone:
                del links[t]
            if gone:
                self._save(links)
            return bool(gone)

    def revoke_token(self, token: str) -> bool:
        with self._lock:
            links = self.load()
            if token not in links:
                return False
            del links[token]
            self._save(links)
            return True
