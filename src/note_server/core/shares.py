"""노트 공개 링크: 로그인 없이 읽기만 할 수 있는 주소(/share/<토큰>).

볼트 안 `.note-server/shares.json`에 둔다(노트가 아니라 색인·동기화 대상이 아니다).
토큰은 추측할 수 없는 무작위 값이고, 받는 사람마다 링크가 따로다(이름을 안 적으면 '이름 없음' 하나).
만료 기본 30일(무제한도 가능), 지나면 열리지 않는다. 링크를 끄면 토큰을 지운다(다시 켜면 새 주소).
비밀번호는 고른 링크에만 건다. 다시 복사할 수 있게 원문으로 둔다: 같은 폴더에 노트 원문이 있어 해시로 두어도 더 지키는 것이 없고,
사람이 정한 값이 아니라 브라우저가 만든 무작위 값만 받는다.
노트는 번호로 찾아(옮기거나 이름을 바꿔도 유지) 번호가 없으면 경로로 찾는다. 노트가 지워지면 링크도 열리지 않는다.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .errors import NoteError
from .schema import SEALED_FOLDERS

TOKEN = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
DEFAULT_DAYS = 30  # 기본 만료: 한 달. 0이면 무제한
DAY_CHOICES = (1, 7, 30, 90, 365, 0)
MAX_NAME = 40
MAX_PEOPLE = 8  # 다시 고를 수 있게 기억하는 받는 사람 수
PASSWORD = re.compile(r"^[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")  # 헷갈리는 글자(I·O·0·1)는 뺀다


def clean_name(name: Any) -> str:
    """받는 사람 이름: 제어 문자를 빼고 빈칸을 하나로."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(name or "")).split())[:MAX_NAME].strip()


def password_ok(entry: dict[str, Any], given: str) -> bool:
    """소문자로 적거나 줄표·빈칸을 빼고 적어도 맞는 것으로 본다."""
    want = re.sub(r"[^A-Z0-9]", "", str(entry.get("password") or ""))
    got = re.sub(r"[^A-Z0-9]", "", str(given or "")[:64].upper())
    return bool(want) and hmac.compare_digest(want, got)


def unlock_key(token: str, entry: dict[str, Any]) -> str:
    """비밀번호를 맞힌 기기에 주는 쿠키 값. 비밀번호가 바뀌거나 링크가 꺼지면 맞지 않는다."""
    return hashlib.sha256(f"share|{token}|{entry.get('password')}".encode()).hexdigest()


def resolver(vault):
    """공개 링크 항목 → 지금 노트 경로(번호 우선, 옮겨도 따라감). 지워졌거나 비밀 폴더면 None."""
    def resolve(e: dict) -> str | None:
        path = None
        n = e.get("number")
        if isinstance(n, int):
            try:
                path = vault.path_of_ref(str(n))
            except NoteError:
                path = None
        if path is None:
            p = str(e.get("path") or "")
            path = p if p and vault.index.get_meta(p) else None
        if path is None or path.split("/", 1)[0] in SEALED_FOLDERS:
            return None
        return path
    return resolve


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

    def _data(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _live(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        links = data.get("links")
        now = datetime.now(UTC)  # 만료된 링크는 없는 것으로 본다(다음 저장 때 파일에서도 빠진다)
        return {k: v for k, v in (links if isinstance(links, dict) else {}).items()
                if isinstance(v, dict) and TOKEN.match(k) and not _expired(v, now)}

    def load(self) -> dict[str, dict[str, Any]]:
        return self._live(self._data())

    def people(self) -> list[str]:
        """최근에 보낸 사람 이름(최근 순)."""
        got = self._data().get("people")
        return [p for p in got if isinstance(p, str)][:MAX_PEOPLE] if isinstance(got, list) else []

    def _save(self, links: dict[str, dict[str, Any]], people: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"links": links, "people": people}, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def get(self, token: str) -> dict[str, Any] | None:
        if not TOKEN.match(token or ""):
            return None
        return self.load().get(token)

    def of(self, resolve, path: str) -> list[tuple[str, dict[str, Any]]]:
        """이 노트에 켜 둔 링크들(최근에 보낸 순)."""
        got = [(t, e) for t, e in self.load().items() if resolve(e) == path]
        return sorted(got, key=lambda x: str(x[1].get("sent") or x[1].get("created") or ""), reverse=True)

    def create(self, resolve, path: str, number: int | None, by: str, days: int = DEFAULT_DAYS, *,
               to: str = "", password: str = "") -> str:
        """링크를 켠다. 같은 사람에게 이미 켰으면 주소는 두고 기간과 비밀번호만 새로 정한다. days=0이면 무제한."""
        days = days if days in DAY_CHOICES else DEFAULT_DAYS
        to = clean_name(to)
        now = datetime.now(UTC)
        with self._lock:
            links, people = self.load(), self.people()
            tok = next((t for t, e in links.items()
                        if str(e.get("to") or "").casefold() == to.casefold() and resolve(e) == path), None)
            if tok is None:
                tok = secrets.token_urlsafe(18)
                links[tok] = {"path": path, "number": number, "by": by, "to": to,
                              "created": now.isoformat(timespec="seconds")}
            links[tok]["sent"] = now.isoformat()
            links[tok]["expires"] = (now + timedelta(days=days)).isoformat(timespec="seconds") if days else None
            links[tok].pop("password", None)
            if password:
                links[tok]["password"] = password
            if to:
                people = [to, *(p for p in people if p.casefold() != to.casefold())][:MAX_PEOPLE]
            self._save(links, people)
            return tok

    def revoke(self, resolve, path: str, token: str | None = None) -> bool:
        """이 노트의 링크를 끈다. token을 주면 그 링크만."""
        with self._lock:
            links = self.load()
            gone = [t for t, e in links.items() if (token is None or t == token) and resolve(e) == path]
            for t in gone:
                del links[t]
            if gone:
                self._save(links, self.people())
            return bool(gone)

    def clear(self, by: str = "") -> int:
        """회원이 나갈 때: 켜 둔 링크를 모두 끈다. by를 주면 그 회원이 켠 것만."""
        with self._lock:
            links = self.load()
            keep = {t: e for t, e in links.items() if by and e.get("by") != by}
            if len(keep) != len(links):
                self._save(keep, self.people())
            return len(links) - len(keep)

    def revoke_token(self, token: str) -> bool:
        with self._lock:
            links = self.load()
            if token not in links:
                return False
            del links[token]
            self._save(links, self.people())
            return True


class ShareWatch:
    """공유 중인 노트에 민감한 값이 늘었는지 본다(알림 컨테이너가 1분마다).

    처음 본 때(또는 다시 보낸 때)의 종류별 개수를 기준으로 두고, 그보다 늘면 한 번 알리고 기준을 올린다. 값은 남기지 않는다.
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def check(self, vault) -> list[tuple[str, dict[str, int], int]]:
        """[(노트 경로, 늘어난 종류별 개수, 볼 수 있는 링크 수)]"""
        try:
            old = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
        old = old if isinstance(old, dict) else {}
        resolve = resolver(vault)
        notes: dict[str, list[str]] = {}
        for e in Shares(vault.root).load().values():
            path = resolve(e)
            if path:
                notes.setdefault(path, []).append(str(e.get("sent") or e.get("created") or ""))
        new, out = {}, []
        for path, sent in notes.items():
            last = max(sent)
            was = old.get(path)
            try:
                mtime = (vault.root / path).stat().st_mtime_ns
                if was and was["mtime"] == mtime and was["sent"] == last:
                    new[path] = was
                    continue
                kinds = vault.sensitive_kinds(vault.read(path)["body"], contacts=True)
            except (OSError, NoteError):
                if was:
                    new[path] = was
                continue
            if was and was["sent"] == last:
                more = {k: n - was["kinds"].get(k, 0) for k, n in kinds.items() if n > was["kinds"].get(k, 0)}
                if more:
                    out.append((path, more, len(sent)))
            new[path] = {"mtime": mtime, "sent": last, "kinds": kinds}
        if new != old:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(new, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        return out
