"""노트 보기 웹 앱 (/notes). 사람 계정(검토자)만, 자기 공간의 노트만 본다.

- 읽기 전용: 검색, 최근 노트, 폴더별 목록, 노트 본문(링크 이동, 백링크).
- 비밀 노트(80-private)는 링크를 따라가면 /notes/secret에서 열린다. 창구 컨테이너에 비밀 노트 폴더를
  읽기 전용으로 마운트했을 때만(NOTE_PRIVATE_DIR·NOTE_SPACES_PRIVATE_DIR). 이 폴더는 볼트 밖이라
  MCP 도구·색인·검색은 여전히 이름만 알고 본문은 못 읽는다. 비밀 노트 화면은 기기 사본을 남기지 않는다(no-store).
- 홈 화면에 설치할 수 있다(manifest). 한 번 연 노트는 기기에 사본을 두어 오프라인에서도 열린다.
  로그아웃하면 기기 사본을 지운다(로그아웃 응답의 Clear-Site-Data).
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import quote

from markdown_it import MarkdownIt
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from ..core.errors import NoteError
from ..core.schema import (
    CONCEPTS,
    CUSTOMERS,
    HUBS,
    INBOX,
    LOGS,
    META,
    NOTES,
    PRIVATE,
    PROJECTS,
    SCHEDULE,
    SEALED_FOLDERS,
)
from ..masking.private import _split
from .review import COOKIE, TYPE_KO, ReviewApp

_MD = MarkdownIt("commonmark", {"html": False}).enable("table").enable("strikethrough")
_WIKI = re.compile(r"(!?)\[\[([^\]|#]+)(#[^\]|]*)?(?:\|([^\]]+))?\]\]")
FOLDERS = [
    (NOTES, "노트"), (CONCEPTS, "개념"), (PROJECTS, "프로젝트"), (CUSTOMERS, "고객사"), (HUBS, "허브"),
    (LOGS, "일지"), (SCHEDULE, "일정"), (INBOX, "수집함"), (META, "관리"),
]
FOLDER_KO = dict(FOLDERS)
STATUS_KO = {"draft": "초안", "verified": "검증됨", "outdated": "지난 내용", "new": "새 수집"}

APP_JS = """'use strict';
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/notes/sw.js', {scope: '/notes'});
"""

# 네트워크 우선. 실패(오프라인)할 때만 기기 사본을 보여 준다. 로그인 화면으로 돌려보내진 응답은 저장하지 않는다.
SW_JS = """'use strict';
const CACHE = 'notes-v1';
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (url.origin !== location.origin) return;
  if (e.request.method !== 'GET' || !url.pathname.startsWith('/notes')) return;
  e.respondWith(fetch(e.request).then(r => {
    if (r.ok && !r.redirected && r.headers.get('X-Note-Page') === '1') {
      const copy = r.clone();
      caches.open(CACHE).then(c => c.put(e.request, copy));
    }
    return r;
  }).catch(() => caches.match(e.request).then(r => r || new Response(
    '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">' +
    '<p style="font:16px system-ui;padding:16px">오프라인입니다. 이 노트는 기기에 사본이 없습니다.</p>',
    {headers: {'Content-Type': 'text/html; charset=utf-8'}}))));
});
"""

ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#2f5d50"/>
<path d="M18 16h20l8 8v24H18z" fill="#f6f6f4"/><path d="M24 30h16M24 37h16M24 44h10" stroke="#2f5d50" stroke-width="3"/></svg>"""


def _links(md: str) -> str:
    def rep(m: re.Match) -> str:
        if m.group(1):  # ![[첨부]] 는 아직 보여 주지 않는다
            return f"*(첨부: {m.group(2).strip()})*"
        target, label = m.group(2).strip(), (m.group(4) or m.group(2)).strip()
        return f"[{label}](/notes/open?title={quote(target)})"

    return _WIKI.sub(rep, md)


def _when(v: str) -> str:
    return str(v)[:16].replace("T", " ")


class Viewer:
    def __init__(self, review: ReviewApp):
        self.r = review

    def _row(self, d: dict) -> str:
        tag = TYPE_KO.get(d.get("type") or "", d.get("type") or "")
        st = STATUS_KO.get(d.get("status") or "", "")
        meta = " · ".join(x for x in (st, _when(d.get("updated") or "")) if x)
        return (f'<a class="card row" href="/notes/view?path={quote(d["path"])}">'
                + (f'<span class="tag">{html.escape(tag)}</span>' if tag else "")
                + f'<b>{html.escape(d["title"])}</b>'
                + (f'<div class="meta">{html.escape((d.get("summary") or "")[:140])}</div>' if d.get("summary") else "")
                + (f'<div class="meta">{html.escape(meta)}</div>' if meta else "") + "</a>")

    def _secret_file(self, user, title: str) -> Path | None:
        """그 회원 공간의 비밀 노트 폴더에서 제목이 같은 .md를 찾는다. 폴더 밖·숨김 파일은 보지 않는다."""
        root = self.r.spaces.paths(user.space).private
        if root is None or not root.is_dir():
            return None
        name = title.strip().removeprefix("[[").removesuffix("]]").split("|", 1)[0].split("#", 1)[0]
        name = name.removesuffix(".md").rsplit("/", 1)[-1].strip()
        if not name or name.startswith("."):
            return None
        base = root.resolve()
        for p in sorted(root.rglob("*.md")):
            rel = p.relative_to(root)
            if p.stem != name or any(part.startswith(".") for part in rel.parts):
                continue
            full = p.resolve()
            if base in full.parents and full.is_file():
                return full
        return None

    def _search_box(self, q: str = "") -> str:
        return ('<form method="get" action="/notes" class="actions" role="search">'
                f'<input name="q" value="{html.escape(q)}" placeholder="노트 검색" '
                'aria-label="노트 검색" style="flex:1"><button>검색</button></form>')

    def _respond(self, title: str, body: str, user, request: Request, status: int = 200) -> Response:
        r = self.r._page(title, body, status, user=user, sid=request.cookies.get(COOKIE, ""), app=True)
        if status == 200:
            r.headers["X-Note-Page"] = "1"  # 기기 사본으로 남겨도 되는 화면
        return r

    async def index(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        vault.maybe_sync()
        q = request.query_params.get("q", "").strip()
        if q:
            res = vault.search(q, limit=50)
            rows = "".join(self._row(d) for d in res["results"]) or '<p class="meta">찾은 노트가 없습니다.</p>'
            body = f"{self._search_box(q)}<h1>검색 <small class='meta'>{res['count']}건</small></h1>{rows}"
            return self._respond(f"검색: {q}", body, user, request)
        counts = {f: len(vault.index.list(folder=f)) for f, _ in FOLDERS}
        folders = "".join(
            f'<a class="tag" href="/notes/folder?f={quote(f)}">{html.escape(label)} {counts[f]}</a>'
            for f, label in FOLDERS if counts[f]
        )
        recent = "".join(self._row(d) for d in vault.index.recent(30)) or '<p class="meta">아직 노트가 없습니다.</p>'
        body = (f"{self._search_box()}<p>{folders}</p><h1>최근 노트</h1>{recent}")
        return self._respond("노트", body, user, request)

    async def folder(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return RedirectResponse("/notes", status_code=303)
        f = request.query_params.get("f", "")
        if f not in FOLDER_KO:
            return RedirectResponse("/notes", status_code=303)
        vault = self.r.vault_for(user)
        vault.maybe_sync()
        items = vault.index.recent(500, folder=f)
        rows = "".join(self._row(d) for d in items) or '<p class="meta">노트가 없습니다.</p>'
        body = (f'<p><a href="/notes">← 노트</a></p><h1>{html.escape(FOLDER_KO[f])} '
                f"<small class='meta'>{len(items)}건</small></h1>{rows}")
        return self._respond(FOLDER_KO[f], body, user, request)

    async def open_title(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return RedirectResponse("/notes", status_code=303)
        title = request.query_params.get("title", "")
        vault = self.r.vault_for(user)
        try:
            path = vault.locate(title)
        except NoteError:
            path = None
        if (not path or path.split("/", 1)[0] in SEALED_FOLDERS) and self._secret_file(user, title):
            return RedirectResponse(f"/notes/secret?title={quote(title)}", status_code=303)
        if not path:
            body = (f'<p><a href="/notes">← 노트</a></p><h1>{html.escape(title)}</h1>'
                    '<p class="meta">아직 없는 노트입니다.</p>')
            return self._respond("없는 노트", body, user, request, 404)
        return RedirectResponse(f"/notes/view?path={quote(path)}", status_code=303)

    async def view(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return RedirectResponse("/notes", status_code=303)
        vault = self.r.vault_for(user)
        try:
            data = vault.read(request.query_params.get("path", ""))
        except NoteError as e:
            body = f'<p><a href="/notes">← 노트</a></p><p class="err">{html.escape(e.message)}</p>'
            return self._respond("오류", body, user, request, 404)
        back = '<p><a href="/notes">← 노트</a></p>'
        if data.get("sealed"):
            if self._secret_file(user, data["title"]):
                return RedirectResponse(f"/notes/secret?title={quote(data['title'])}", status_code=303)
            body = (f'{back}<h1>{html.escape(data["title"])}</h1><p class="meta">비밀 노트는 웹에서 보이지 않습니다. '
                    "옵시디언(기기 동기화)에서 확인하세요.</p>")
            return self._respond(data["title"], body, user, request)
        props_d = data["properties"]
        props = "".join(
            f"<dt>{html.escape(k)}</dt><dd>{_links(html.escape(', '.join(map(str, v)) if isinstance(v, list) else str(v)))}</dd>"
            for k, v in props_d.items()
        )
        # 속성 값 안의 [[링크]]도 누를 수 있게: 이스케이프한 뒤 마크다운 링크 대신 a 태그로 바꾼다
        props = re.sub(r"\[([^\]]+)\]\((/notes/open\?title=[^)]+)\)", r'<a href="\2">\1</a>', props)
        rendered = _MD.render(_links(data["body"]))
        status = props_d.get("status")
        meta = " · ".join(x for x in (
            TYPE_KO.get(str(props_d.get("type") or ""), ""), STATUS_KO.get(str(status or ""), ""),
            _when(props_d.get("updated") or props_d.get("created") or ""),
        ) if x)
        backlinks = ""
        if data.get("backlinks"):
            backlinks = "<h2>이 노트를 가리키는 노트</h2>" + "".join(
                f'<a class="card row" href="/notes/view?path={quote(p)}">{html.escape(p.rsplit("/", 1)[-1].removesuffix(".md"))}'
                f'<div class="meta">{html.escape(FOLDER_KO.get(p.split("/", 1)[0], ""))}</div></a>'
                for p in data["backlinks"]
            )
        review = (f' · <a href="/review/note?path={quote(data["path"])}">승인 화면에서 보기</a>'
                  if status == "draft" else "")
        body = (f'{back}<h1>{html.escape(data["title"])}</h1><p class="meta">{html.escape(meta)}{review}</p>'
                f'<details class="card"><summary>속성</summary><dl class="props">{props}</dl></details>'
                f'<div class="card body">{rendered}</div>{backlinks}')
        return self._respond(data["title"], body, user, request)

    async def secret(self, request: Request) -> Response:
        """비밀 노트 보기. 사람 계정(로그인)만, 자기 공간의 비밀 노트만. 기기·프록시에 사본을 남기지 않는다."""
        user = self.r._user(request)
        if not user:
            return RedirectResponse("/notes", status_code=303)
        title = request.query_params.get("title", "")
        full = self._secret_file(user, title)
        if not full:
            body = (f'<p><a href="/notes">← 노트</a></p><h1>{html.escape(title)}</h1>'
                    '<p class="meta">비밀 노트를 찾지 못했습니다.</p>')
            r = self.r._page("없는 노트", body, 404, user=user, sid=request.cookies.get(COOKIE, ""), app=True)
            r.headers["Cache-Control"] = "no-store"
            return r
        props_d, text = _split(full.read_text(encoding="utf-8"))
        props = "".join(
            f"<dt>{html.escape(str(k))}</dt><dd>"
            + html.escape(", ".join(map(str, v)) if isinstance(v, list) else str(v)) + "</dd>"
            for k, v in props_d.items()
        )
        rendered = _MD.render(_links(text))
        body = (f'<p><a href="/notes">← 노트</a></p><h1>{html.escape(full.stem)}</h1>'
                f'<p class="meta">비밀 노트 · {html.escape(PRIVATE)} · 이 화면은 기기에 사본을 남기지 않습니다.</p>'
                + (f'<details class="card" open><summary>값</summary><dl class="props">{props}</dl></details>'
                   if props else "")
                + f'<div class="card body">{rendered}</div>')
        r = self.r._page(full.stem, body, 200, user=user, sid=request.cookies.get(COOKIE, ""), app=True)
        r.headers["Cache-Control"] = "no-store"
        return r

    # --- 웹 앱 파일 ---
    async def manifest(self, request: Request) -> Response:
        return JSONResponse({
            "name": "노트", "short_name": "노트", "start_url": "/notes", "scope": "/notes", "display": "standalone",
            "background_color": "#f6f6f4", "theme_color": "#2f5d50", "lang": "ko",
            "icons": [{"src": "/notes/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
        }, media_type="application/manifest+json")

    async def app_js(self, request: Request) -> Response:
        return Response(APP_JS, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    async def sw_js(self, request: Request) -> Response:
        return Response(SW_JS, media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/notes"})

    async def icon(self, request: Request) -> Response:
        return Response(ICON, media_type="image/svg+xml", headers={"Cache-Control": "max-age=86400"})

    def mount(self, server) -> None:
        for path, fn in (("/notes", self.index), ("/notes/folder", self.folder), ("/notes/open", self.open_title),
                         ("/notes/view", self.view), ("/notes/secret", self.secret),
                         ("/notes/manifest.webmanifest", self.manifest),
                         ("/notes/app.js", self.app_js), ("/notes/sw.js", self.sw_js), ("/notes/icon.svg", self.icon)):
            server.custom_route(path, methods=["GET"], include_in_schema=False)(fn)
