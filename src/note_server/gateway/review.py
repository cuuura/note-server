"""초안 승인 화면 (/review). 사람만 쓴다.

- 로그인은 노트 서버 계정(ID/PW) 중 reviewer 표시가 있는 계정만 된다.
  에이전트용 계정은 reviewer가 아니므로 자기 초안을 승인할 수 없다.
- 승인하면 status가 verified가 되고, git 커밋 작성자는 검토한 사람이다.
- 의견을 남기면 노트 끝 '검토 의견' 섹션에 쌓이고 초안으로 남는다. 에이전트가 읽고 고친다.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import re
from urllib.parse import quote

from markdown_it import MarkdownIt
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from ..core.errors import NoteError
from ..core.spaces import Spaces
from ..core.vault import Vault
from .accounts import Accounts, User

COOKIE = "note_review"
NEXT_PAGES = ("/review", "/schedule", "/notes")  # 로그인 뒤 돌아갈 수 있는 곳
_MD = MarkdownIt("commonmark", {"html": False}).enable("table")
_WIKI = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]")
TYPE_KO = {
    "howto": "절차", "troubleshooting": "장애", "decision": "결정", "reference": "참고", "project": "프로젝트",
    "log": "일지", "meeting": "회의", "entity": "서버·시스템", "customer": "고객사", "concept": "개념",
    "hub": "허브", "person": "사람",
}


APP_HEAD = ('<link rel="manifest" href="/notes/manifest.webmanifest"><meta name="theme-color" content="#2f5d50">'
            '<link rel="icon" href="/notes/icon.svg"><script src="/notes/app.js" defer></script>')


BRAND_ICON = ('<svg viewBox="0 0 64 64" aria-hidden="true"><rect width="64" height="64" rx="14" fill="#2f5d50"/>'
              '<path d="M18 16h20l8 8v24H18z" fill="#f6f6f4"/><path d="M24 30h16M24 37h16M24 44h10" stroke="#2f5d50" '
              'stroke-width="3"/></svg>')


def _csrf(sid: str) -> str:
    return hashlib.sha256(("csrf:" + sid).encode()).hexdigest()[:32]


def _wikilinks(md: str) -> str:
    def rep(m: re.Match) -> str:
        target, label = m.group(1).strip(), (m.group(2) or m.group(1)).strip()
        return f"[{label}](/review/open?title={quote(target)})"

    return _WIKI.sub(rep, md)


class ReviewApp:
    """사람 화면(승인·일정·노트 보기)의 공통 부분. 로그인한 계정의 공간 볼트만 쓴다."""

    def __init__(self, spaces: Spaces, accounts: Accounts, public_url: str):
        self.spaces = spaces
        self.accounts = accounts
        self.secure = public_url.startswith("https://")

    def vault_for(self, user: User) -> Vault:
        return self.spaces.vault(user.space)

    # --- 공통 ---
    def _user(self, request: Request):
        return self.accounts.session_user(request.cookies.get(COOKIE, ""))

    def _page(self, title: str, body: str, status: int = 200, user=None, sid: str = "", app: bool = False
              ) -> HTMLResponse:
        """app=True: 노트 보기(웹 앱). 홈 화면 설치(manifest)와 오프라인 사본(service worker) 스크립트를 허용한다."""
        top = ""
        if user:
            top = (f'<nav class="top"><a class="brand" href="/notes">{BRAND_ICON}<span>제2의 뇌</span></a>'
                   f'<span class="links"><a href="/notes">노트</a><a href="/review">승인 대기</a><a href="/schedule">일정</a></span>'
                   f'<form method="post" action="/review/logout"><input type="hidden" name="csrf" value="{_csrf(sid)}">'
                   f'<span>{html.escape(user.username)}</span><button class="link">로그아웃</button></form></nav>')
        return HTMLResponse(f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>{APP_HEAD if app else ""}
<style>
:root{{color-scheme:light dark;--bg:#f6f6f4;--card:#fff;--fg:#1f2421;--mut:#5b625e;--line:#e2e4df;--acc:#2f5d50;--acc-fg:#fff;--err:#b42318}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161716;--card:#212321;--fg:#e9ece9;--mut:#a3aaa6;--line:#333633;--acc:#7fb8a6;--acc-fg:#10201a;--err:#f08a7a}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.6 "Pretendard","Noto Sans KR",system-ui,sans-serif}}
main{{max-width:820px;margin:0 auto;padding:24px 16px 48px}}a{{color:var(--acc);text-decoration:none}}a:hover{{text-decoration:underline}}
nav.top{{display:flex;flex-wrap:wrap;gap:12px 20px;align-items:center;padding:10px 20px;background:var(--card);border-bottom:1px solid var(--line)}}
nav.top .brand{{display:flex;align-items:center;gap:10px;color:var(--fg);font-weight:700}}nav.top .brand svg{{width:28px;height:28px}}
nav.top .links{{display:flex;gap:4px;flex:1;font-size:14px}}nav.top .links a{{padding:8px 10px;color:var(--fg);border-radius:8px}}
nav.top .links a:hover{{background:rgba(127,127,127,.12);text-decoration:none}}
nav.top form{{display:flex;gap:8px;align-items:center;color:var(--mut);font-size:13px;margin:0}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin:12px 0}}
.row{{display:block;text-decoration:none;color:inherit}}.row:hover{{border-color:var(--acc)}}
.meta{{color:var(--mut);font-size:14px}}.tag{{display:inline-block;font-size:12px;padding:1px 8px;border:1px solid var(--line);border-radius:99px;margin-right:6px}}
input,textarea{{width:100%;padding:10px;border:1px solid var(--line);border-radius:8px;background:transparent;color:inherit;font:inherit}}
button{{padding:10px 16px;border:0;border-radius:8px;background:var(--acc);color:var(--acc-fg);font:inherit;cursor:pointer}}
button.ghost{{background:transparent;color:var(--fg);border:1px solid var(--line)}}button.link{{background:none;color:var(--acc);padding:0}}
.err{{color:var(--err)}}.body{{overflow-wrap:anywhere}}.body pre{{overflow-x:auto;background:rgba(127,127,127,.12);padding:12px;border-radius:8px}}
.body table{{border-collapse:collapse;display:block;overflow-x:auto}}.body td,.body th{{border:1px solid var(--line);padding:4px 8px}}
.props{{font-size:14px;color:var(--mut)}}.props dt{{font-weight:600;color:var(--fg)}}.props dd{{margin:0 0 6px}}
.actions{{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}}
.pick{{display:flex;gap:12px;align-items:flex-start}}.pick input[type=checkbox]{{width:20px;height:20px;margin-top:4px;flex:none}}
.pick .row{{flex:1;min-width:0}}.notice{{padding:10px 14px}}
</style></head><body>{top}<main>{body}</main></body></html>""", status_code=status, headers={
            "X-Frame-Options": "DENY", "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"
            + ("; script-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'self'; img-src 'self'"
               if app else ""),
            "Referrer-Policy": "no-referrer",
        })

    def _login_page(self, error: str = "", status: int = 200, next_: str = "/review") -> HTMLResponse:
        err = f'<p class="err" role="alert">{html.escape(error)}</p>' if error else ""
        nxt = next_ if next_ in NEXT_PAGES else "/review"
        where = {"/notes": "노트 보기", "/schedule": "일정", "/review": "노트 검토"}[nxt]
        page = f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>로그인 · 제2의 뇌</title>
<meta name="theme-color" content="#2f5d50"><link rel="icon" href="/notes/icon.svg"><style>
:root{{color-scheme:light dark;--bg:#f6f6f4;--card:#fff;--fg:#1f2421;--mut:#5b625e;--line:#d7dad4;--acc:#2f5d50;--acc-fg:#fff;--err:#b42318}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161716;--card:#212321;--fg:#e9ece9;--mut:#a3aaa6;--line:#3a3d3a;--acc:#7fb8a6;--acc-fg:#10201a;--err:#f08a7a}}}}
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;
background:var(--bg);color:var(--fg);font:16px/1.6 "Pretendard","Noto Sans KR",system-ui,sans-serif}}
.box{{width:100%;max-width:380px;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:36px 32px;
box-shadow:0 8px 30px rgba(0,0,0,.06)}}
.brand{{display:flex;align-items:center;gap:12px;margin-bottom:6px}}.brand svg{{width:40px;height:40px}}
h1{{font-size:22px;margin:0}}.sub{{color:var(--mut);font-size:14px;margin:0 0 24px}}
label{{display:block;font-size:13px;font-weight:500;margin:0 0 6px}}
input{{width:100%;height:46px;padding:0 14px;border:1px solid var(--line);border-radius:10px;background:transparent;color:inherit;
font:inherit;margin:0 0 16px}}input:focus{{outline:2px solid var(--acc);outline-offset:1px;border-color:transparent}}
button{{width:100%;height:48px;border:0;border-radius:10px;background:var(--acc);color:var(--acc-fg);font:inherit;font-weight:600;
cursor:pointer;margin-top:4px}}.err{{color:var(--err);font-size:14px;margin:0 0 16px}}
.foot{{color:var(--mut);font-size:12px;text-align:center;margin:20px 0 0}}
</style></head><body><main class="box"><div class="brand">{BRAND_ICON}<h1>제2의 뇌</h1></div>
<p class="sub">{where} · 로그인이 필요해요</p>{err}
<form method="post" action="/review/login"><input type="hidden" name="next" value="{nxt}">
<label for="u">아이디</label><input id="u" name="username" autocomplete="username" required autofocus>
<label for="p">비밀번호</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<button>로그인</button></form><p class="foot">노트 보기 · 승인 · 일정이 같은 계정을 써요</p></main></body></html>"""
        return HTMLResponse(page, status_code=status, headers={
            "X-Frame-Options": "DENY", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; img-src 'self'",
        })

    def _check_csrf(self, sid: str, form) -> bool:
        return hmac.compare_digest(str(form.get("csrf", "")), _csrf(sid))

    # --- 라우트 ---
    async def index(self, request: Request) -> Response:
        user = self._user(request)
        if not user:
            return self._login_page()
        sid = request.cookies.get(COOKIE, "")
        items = self.vault_for(user).drafts()
        notice = self._bulk_notice(request.query_params)
        if not items:
            body = f'<h1>승인 대기</h1>{notice}<p class="meta">검토할 초안이 없습니다.</p>'
        else:
            rows = "".join(
                f'<div class="card pick"><input type="checkbox" name="sel" id="d{i}" '
                f'value="{html.escape(d["version"] + ":" + d["path"])}" aria-label="{html.escape(d["title"])} 선택">'
                f'<input type="hidden" name="all" value="{html.escape(d["version"] + ":" + d["path"])}">'
                f'<a class="row" href="/review/note?path={quote(d["path"])}">'
                f'<span class="tag">{html.escape(TYPE_KO.get(d["type"] or "", d["type"] or "?"))}</span>'
                f'<b>{html.escape(d["title"])}</b>'
                f'<div class="meta">{html.escape(d["summary"][:120])}</div>'
                f'<div class="meta">{html.escape(d["path"])} · {html.escape(str(d["updated"])[:16].replace("T", " "))}</div></a></div>'
                for i, d in enumerate(items)
            )
            bar = ('<div class="actions bulk"><button name="action" value="selected">선택한 노트 승인</button>'
                   f'<button class="ghost" name="action" value="all">전체 승인 ({len(items)}건)</button></div>')
            body = (f"<h1>승인 대기 <small class='meta'>{len(items)}건</small></h1>{notice}"
                    f'<form method="post" action="/review/bulk"><input type="hidden" name="csrf" value="{_csrf(sid)}">'
                    f'{bar}{rows}</form>')
        return self._page("승인 대기", body, user=user, sid=sid)

    @staticmethod
    def _bulk_notice(q) -> str:
        try:
            done, skip = int(q.get("done", "-1")), int(q.get("skip", "0"))
        except ValueError:
            return ""
        if done < 0:
            return ""
        msg = f"{done}건 승인했습니다." if done or skip else "선택한 노트가 없습니다."
        if skip:
            msg += f" {skip}건은 그사이 바뀌었거나 이미 처리돼 건너뛰었습니다. 다시 확인해 주세요."
        return f'<p class="card notice" role="status">{html.escape(msg)}</p>'

    async def bulk(self, request: Request) -> Response:
        """여러 초안을 한 번에 승인한다. 목록을 본 뒤 바뀐 노트는 버전이 달라 건너뛴다."""
        user = self._user(request)
        if not user:
            return RedirectResponse("/review", status_code=303)
        sid = request.cookies.get(COOKIE, "")
        form = await request.form()
        if not self._check_csrf(sid, form):
            return self._page("승인 대기", '<p class="err">요청이 만료됐습니다. 다시 시도해 주세요.</p>'
                              '<a href="/review">돌아가기</a>', 400, user=user, sid=sid)
        picked = form.getlist("all" if form.get("action") == "all" else "sel")
        vault = self.vault_for(user)
        done = skip = 0
        for item in dict.fromkeys(map(str, picked)):
            version, _, path = item.partition(":")
            if not version or not path:
                continue
            try:
                vault.review(user.username, path=path, base_hash=version, action="approve")
                done += 1
            except NoteError:
                skip += 1
        return RedirectResponse(f"/review?done={done}&skip={skip}", status_code=303)

    async def login(self, request: Request) -> Response:
        form = await request.form()
        nxt = str(form.get("next", "/review"))
        nxt = nxt if nxt in NEXT_PAGES else "/review"
        user, why = self.accounts.authenticate(str(form.get("username", "")).strip(), str(form.get("password", "")))
        if not user or not user.reviewer:
            msg = ("로그인 실패가 많아 10분 동안 잠겼습니다." if why == "locked"
                   else "아이디나 비밀번호가 맞지 않거나, 검토 권한이 없는 계정입니다.")
            return self._login_page(msg, 401, nxt)
        sid = self.accounts.new_session(user.username)
        r = RedirectResponse(nxt, status_code=303)
        # 승인 화면과 일정 페이지가 같은 로그인을 쓴다
        r.set_cookie(COOKIE, sid, max_age=12 * 3600, path="/", httponly=True, secure=self.secure,
                     samesite="lax")
        return r

    async def logout(self, request: Request) -> Response:
        sid = request.cookies.get(COOKIE, "")
        form = await request.form()
        if sid and self._check_csrf(sid, form):
            self.accounts.drop_token(sid)
        r = RedirectResponse("/notes", status_code=303)
        r.headers["Clear-Site-Data"] = '"cache", "storage"'  # 노트 보기 앱이 기기에 둔 사본을 지운다
        r.delete_cookie(COOKIE, path="/")
        r.delete_cookie(COOKIE, path="/review")
        return r

    async def open_title(self, request: Request) -> Response:
        user = self._user(request)
        if not user:
            return RedirectResponse("/review", status_code=303)
        path = self.vault_for(user).index.path_of(request.query_params.get("title", ""))
        if not path:
            return self._page("없는 노트", '<p class="meta">아직 없는 노트입니다.</p><a href="/review">돌아가기</a>',
                              404, user=user, sid=request.cookies.get(COOKIE, ""))
        return RedirectResponse(f"/review/note?path={quote(path)}", status_code=303)

    async def note(self, request: Request) -> Response:
        user = self._user(request)
        if not user:
            return RedirectResponse("/review", status_code=303)
        sid = request.cookies.get(COOKIE, "")
        error = ""
        if request.method == "POST":
            form = await request.form()
            path = str(form.get("path", ""))
            if not self._check_csrf(sid, form):
                error = "요청이 만료됐습니다. 다시 시도해 주세요."
            else:
                try:
                    res = self.vault_for(user).review(user.username, path=path, base_hash=str(form.get("version", "")),
                                            action=str(form.get("action", "")), comment=str(form.get("comment", "")))
                    if res["status"] == "verified":
                        return RedirectResponse("/review", status_code=303)
                    return RedirectResponse(f"/review/note?path={quote(res['path'])}", status_code=303)
                except NoteError as e:
                    error = e.message
        else:
            path = request.query_params.get("path", "")
        try:
            data = self.vault_for(user).read(path)
        except NoteError as e:
            return self._page("오류", f'<p class="err">{html.escape(e.message)}</p><a href="/review">돌아가기</a>',
                              404, user=user, sid=sid)
        return self._page(data["title"], self._note_body(data, error, sid), user=user, sid=sid)

    def _note_body(self, data: dict, error: str, sid: str) -> str:
        if data.get("sealed"):
            return f'<p><a href="/review">← 승인 대기</a></p><p class="meta">{html.escape(data["message"])}</p>'
        props_d = data["properties"]
        props = "".join(
            f"<dt>{html.escape(k)}</dt><dd>{html.escape(', '.join(map(str, v)) if isinstance(v, list) else str(v))}</dd>"
            for k, v in props_d.items()
        )
        rendered = _MD.render(_wikilinks(data["body"]))
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        status = props_d.get("status")
        actions = ""
        if status == "draft":
            hidden = (f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                      f'<input type="hidden" name="path" value="{html.escape(data["path"])}">'
                      f'<input type="hidden" name="version" value="{html.escape(data["version"])}">')
            actions = f"""<div class="card"><form method="post" action="/review/note">{hidden}
<label>의견 (고칠 점을 적으면 노트의 '검토 의견' 섹션에 남고, 에이전트가 읽고 고칩니다)
<textarea name="comment" rows="3"></textarea></label>
<div class="actions"><button name="action" value="approve">승인 (검증됨)</button>
<button class="ghost" name="action" value="comment">의견만 남기기</button></div></form></div>"""
        return (f'<p><a href="/review">← 승인 대기</a></p>{err}<h1>{html.escape(data["title"])}</h1>'
                f'<p class="meta">{html.escape(data["path"])} · 상태 {html.escape(str(status))}</p>'
                f'<details class="card"><summary>속성</summary><dl class="props">{props}</dl></details>'
                f'<div class="card body">{rendered}</div>{actions}')

    def mount(self, server) -> None:
        server.custom_route("/review", methods=["GET"], include_in_schema=False)(self.index)
        server.custom_route("/review/login", methods=["POST"], include_in_schema=False)(self.login)
        server.custom_route("/review/logout", methods=["POST"], include_in_schema=False)(self.logout)
        server.custom_route("/review/open", methods=["GET"], include_in_schema=False)(self.open_title)
        server.custom_route("/review/bulk", methods=["POST"], include_in_schema=False)(self.bulk)
        server.custom_route("/review/note", methods=["GET", "POST"], include_in_schema=False)(self.note)
