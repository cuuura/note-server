"""읽기 전용 WebDAV (`note-server webdav`). 옵시디언 Remotely Save가 볼트를 받아 가는 길.

- 로그인은 노트 서버 계정 + 그 계정의 WebDAV 전용 비밀번호(`note-server user webdav 아이디`로 발급).
  로그인 비밀번호와 따로 둔다: 동기화 앱은 비밀번호를 기기에 저장하기 때문이다.
- 계정은 자기 공간 폴더 하나만 본다. 주소는 /dav/<폴더>/ 이고, 폴더 이름은 공간 이름
  (기본 공간만 NOTE_DAV_FOLDER, 기본 work. 예전 설정을 그대로 쓰게).
- 볼트 안 80-private 자리에는 그 공간의 비밀 노트 폴더를 겹쳐 보여 준다. 창구의 MCP 도구는 이 폴더를 보지 않는다(웹 보기만 읽기 전용으로 연다).
- 읽기만 한다: OPTIONS, PROPFIND, GET, HEAD. 쓰기 요청은 403.
- 점(.)으로 시작하는 파일·폴더(.git, 잠금 파일 등)는 .obsidian 말고는 보이지도 열리지도 않는다.
"""

from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
import threading
import time
from email.utils import formatdate
from pathlib import Path
from urllib.parse import quote, unquote
from xml.sax.saxutils import escape

import anyio
from starlette.requests import Request
from starlette.responses import FileResponse, Response

from .config import Settings
from .core.schema import PRIVATE
from .core.spaces import Spaces
from .gateway.accounts import Accounts

PREFIX = "/dav"
ALLOWED_DOT = {".obsidian"}
CACHE_SECONDS = 600
READ_METHODS = "OPTIONS, PROPFIND, GET, HEAD"


def _visible(name: str) -> bool:
    return not name.startswith(".") or name in ALLOWED_DOT


class DavApp:
    def __init__(self, settings: Settings, accounts: Accounts | None = None, spaces: Spaces | None = None,
                 default_folder: str = "work"):
        self.settings = settings
        self.accounts = accounts or Accounts(settings.auth_db)
        self.spaces = spaces or Spaces(settings)
        self.default_folder = default_folder
        self._ok: dict[str, float] = {}  # 맞은 (아이디, 비밀번호) 해시 -> 만료. 요청마다 scrypt를 돌리지 않게
        self._lock = threading.Lock()

    # --- 인증 ---
    def _auth(self, request: Request) -> tuple[str, str] | None:
        """(아이디, 공간 이름) 또는 None."""
        h = request.headers.get("authorization", "")
        if not h.lower().startswith("basic "):
            return None
        ip = request.client.host if request.client else ""
        try:
            user, _, pw = base64.b64decode(h[6:]).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            return None
        stamp = self.accounts.dav_stamp(user)  # 꺼진 계정, 비밀번호를 지우거나 바꾼 계정은 바로 막힌다
        if stamp is None:
            self.accounts.check_dav(user, pw, ip)  # 실패 횟수를 센다
            return None
        key = hashlib.sha256(f"{user}\0{pw}\0{stamp}".encode()).hexdigest()
        now = time.monotonic()
        with self._lock:
            fresh = self._ok.get(key, 0) > now
        if not fresh:
            if not self.accounts.check_dav(user, pw, ip):
                return None
            with self._lock:
                self._ok = {k: v for k, v in self._ok.items() if v > now}
                self._ok[key] = now + CACHE_SECONDS
        u = self.accounts.get_user(user)
        if u is None:
            return None
        return u.username, self.spaces.key(u.space)

    def folder_of(self, space: str) -> str:
        return self.default_folder if space == self.spaces.default else space

    # --- 경로 ---
    def _locate(self, space: str, parts: list[str]) -> Path | None:
        """폴더 안 경로 조각 -> 실제 파일. 공간 밖, 숨김 파일, 링크로 빠져나가는 경로는 None."""
        if any(p in ("", ".", "..") or not _visible(p) or "\\" in p or "\0" in p for p in parts):
            return None
        sp = self.spaces.paths(space)
        if parts and parts[0] == PRIVATE:
            if sp.private is None:
                return None
            base, rest = sp.private, parts[1:]
        else:
            base, rest = sp.vault, parts
        try:
            root = base.resolve(strict=True)
            target = (root / Path(*rest)).resolve(strict=True) if rest else root
        except (OSError, RuntimeError):
            return None
        if target != root and root not in target.parents:
            return None
        return target

    def _children(self, space: str, parts: list[str], path: Path) -> list[tuple[str, Path]]:
        out = []
        try:
            entries = sorted(os.scandir(path), key=lambda e: e.name)
        except OSError:
            return out
        for e in entries:
            if not _visible(e.name):
                continue
            if not parts and e.name == PRIVATE:
                continue  # 아래에서 비밀 노트 폴더로 바꿔 넣는다
            child = self._locate(space, [*parts, e.name])
            if child is not None:
                out.append((e.name, child))
        if not parts:
            priv = self._locate(space, [PRIVATE])
            if priv is not None and priv.is_dir():
                out.append((PRIVATE, priv))
                out.sort(key=lambda x: x[0])
        return out

    # --- 응답 ---
    @staticmethod
    def _etag(st: os.stat_result) -> str:
        return f'"{st.st_mtime_ns:x}-{st.st_size:x}"'

    def _entry(self, href: str, path: Path | None, name: str) -> str:
        if path is None or path.is_dir():
            if not href.endswith("/"):
                href += "/"
            mtime = path.stat().st_mtime if path is not None else time.time()
            props = (f"<D:resourcetype><D:collection/></D:resourcetype>"
                     f"<D:getlastmodified>{formatdate(mtime, usegmt=True)}</D:getlastmodified>")
        else:
            st = path.stat()
            ctype = mimetypes.guess_type(name)[0] or ("text/markdown" if name.endswith(".md")
                                                      else "application/octet-stream")
            props = ("<D:resourcetype/>"
                     f"<D:getcontentlength>{st.st_size}</D:getcontentlength>"
                     f"<D:getlastmodified>{formatdate(st.st_mtime, usegmt=True)}</D:getlastmodified>"
                     f"<D:getetag>{escape(self._etag(st))}</D:getetag>"
                     f"<D:getcontenttype>{escape(ctype)}</D:getcontenttype>")
        return (f"<D:response><D:href>{escape(href)}</D:href><D:propstat><D:prop>"
                f"<D:displayname>{escape(name)}</D:displayname>{props}</D:prop>"
                f"<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>")

    @staticmethod
    def _href(parts: list[str]) -> str:
        return PREFIX + "/" + "/".join(quote(p) for p in parts)

    def _propfind(self, space: str, folder: str, parts: list[str], depth: str) -> Response:
        out: list[str] = []
        if not parts:  # /dav/ : 자기 폴더 하나만 보인다
            out.append(self._entry(PREFIX + "/", None, ""))
            if depth != "0":
                root = self._locate(space, [])
                if root is not None:
                    out.append(self._entry(self._href([folder]) + "/", root, folder))
                    if depth == "infinity":
                        self._walk(space, folder, [], root, out)
        else:
            if parts[0] != folder:
                return Response(status_code=404)
            inner = parts[1:]
            path = self._locate(space, inner)
            if path is None:
                return Response(status_code=404)
            out.append(self._entry(self._href(parts), path, parts[-1]))
            if path.is_dir() and depth != "0":
                if depth == "infinity":
                    self._walk(space, folder, inner, path, out)
                else:
                    for name, child in self._children(space, inner, path):
                        out.append(self._entry(self._href([folder, *inner, name]), child, name))
        body = ('<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">'
                + "".join(out) + "</D:multistatus>")
        return Response(body, status_code=207, media_type="application/xml; charset=utf-8")

    def _walk(self, space: str, folder: str, parts: list[str], path: Path, out: list[str]) -> None:
        for name, child in self._children(space, parts, path):
            out.append(self._entry(self._href([folder, *parts, name]), child, name))
            if child.is_dir():
                self._walk(space, folder, [*parts, name], child, out)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        response = await self.handle(request)
        await response(scope, receive, send)

    async def handle(self, request: Request) -> Response:
        path = request.url.path
        if path == "/dav/health":
            return Response("ok", media_type="text/plain")
        if path != PREFIX and not path.startswith(PREFIX + "/"):
            return Response(status_code=404)
        method = request.method.upper()
        if method == "OPTIONS":
            return Response(status_code=200, headers={"DAV": "1", "Allow": READ_METHODS,
                                                      "MS-Author-Via": "DAV"})
        who = await anyio.to_thread.run_sync(self._auth, request)
        if who is None:
            return Response("로그인이 필요합니다.", status_code=401, media_type="text/plain; charset=utf-8",
                            headers={"WWW-Authenticate": 'Basic realm="note-server", charset="UTF-8"'})
        _, space = who
        if method not in ("PROPFIND", "GET", "HEAD"):
            return Response("읽기 전용입니다.", status_code=403, media_type="text/plain; charset=utf-8",
                            headers={"Allow": READ_METHODS})
        parts = [unquote(p) for p in path[len(PREFIX):].split("/") if p]
        folder = self.folder_of(space)
        if method == "PROPFIND":
            depth = request.headers.get("depth", "infinity").strip().lower()
            if depth not in ("0", "1"):
                depth = "infinity"
            return await anyio.to_thread.run_sync(self._propfind, space, folder, parts, depth)
        if not parts or parts[0] != folder:
            return Response(status_code=404)
        target = self._locate(space, parts[1:])
        if target is None or not target.is_file():
            return Response(status_code=404)
        st = target.stat()
        etag = self._etag(st)
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return FileResponse(target, stat_result=st, headers={"ETag": etag, "Cache-Control": "no-cache"})

