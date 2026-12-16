"""회원 관리 콘솔 (/admin). 관리자 계정만 쓴다.

- 회원(계정) 목록: 공간·등급·검토자·관리자·WebDAV·꺼짐·연결된 앱 수.
- 새 회원: 사람(노트 화면 로그인, 승인) 또는 AI 에이전트(MCP로 쓰기). 공간을 고르거나 아이디 이름으로 새로 만든다.
  비밀번호를 비우면 서버가 만들어 한 번만 보여 준다. WebDAV 비밀번호도 같이 만들 수 있다.
- 회원 한 명: 등급·에이전트 이름·검토자·관리자, 공간 옮기기, 비밀번호 재설정, WebDAV 발급·끄기,
  연결 끊기(발급한 토큰 모두), 끄기·켜기, 삭제.
- 공간 만들기. 공간 지우기는 노트가 사라지므로 화면에 두지 않는다.

관리자는 note-server user admin 아이디 on 으로 정한다. 처음 버전을 올리면 기본 공간의 검토자가 관리자가 된다.
자기 계정은 끄거나 지울 수 없고, 마지막 관리자는 해제·끄기·삭제가 안 된다.
"""

from __future__ import annotations

import html
import secrets
from datetime import datetime
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.spaces import check_name
from ..core.vault import GRADES
from .accounts import User
from .review import COOKIE, ReviewApp, _csrf

GRADE_KO = {"read": "읽기", "draft": "초안 쓰기", "full": "전체"}
GRADE_DESC = {"read": "검색·읽기만", "draft": "초안까지(사람이 승인)", "full": "검증된 노트도 바로 고침"}

CSS = """<style>
.adm .phead{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}.adm .cnt{color:var(--mut);font-size:14px}
.adm h2.sub{margin:28px 0 10px}.adm .ulist{display:grid;gap:8px}
.adm .urow{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.adm .urow b{font-size:16px}
.adm .pills{display:flex;gap:6px;flex-wrap:wrap}.adm .pill{font-size:12px}
.adm .pill.on{background:var(--ok-bg);color:var(--ok-fg)}.adm .pill.off{background:#fde7e4;color:#9f1f13}
.adm .card.off{opacity:.6}.adm .grid2{display:grid;grid-template-columns:1fr 1fr;gap:0 14px}
.adm .box{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:6px 18px 18px;margin:0 0 14px}
.adm .box h3{margin:14px 0 4px;font-size:15px}.adm .box p.tiny{margin:4px 0 0}
.adm .row2{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:14px}.adm .row2 form{margin:0}
.adm .ck{display:flex!important;gap:8px;align-items:flex-start;font-weight:400!important}.adm .ck input{margin-top:4px;accent-color:var(--acc)}
.adm .ck span{font-size:12px;color:var(--mut);display:block}
.adm .secret{font:600 18px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--soft);padding:10px 14px;border-radius:8px;
user-select:all;word-break:break-all;margin:6px 0 12px}
.adm dl.kv{display:grid;grid-template-columns:max-content 1fr;gap:6px 16px;margin:12px 0 16px;font-size:14px}.adm dl.kv dt{color:var(--mut)}
.adm dl.kv dd{margin:0}.adm .danger{border-color:#e9b4ad}.adm .danger .gh{color:#9f1f13}
.adm .spaces{display:flex;gap:8px;flex-wrap:wrap}.adm .form .go{width:auto;padding:10px 20px}
@media (max-width:640px){.adm .grid2{grid-template-columns:1fr}}
@media (prefers-color-scheme:dark){.adm .pill.off{background:#3a1d19;color:#f4a596}.adm .danger{border-color:#6b2d25}}
</style>"""


def _new_password() -> str:
    return secrets.token_urlsafe(12)  # 16자


def _day(ts: float, tz) -> str:
    return datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%Y-%m-%d") if ts else "-"


class AdminPage:
    def __init__(self, review: ReviewApp, public_url: str = ""):
        self.r = review
        self.acc = review.accounts
        self.spaces = review.spaces
        self.public_url = public_url.rstrip("/")
        import os

        self.dav_folder = os.environ.get("NOTE_DAV_FOLDER", "work").strip() or "work"

    # --- 공통 ---
    def _admin(self, request: Request) -> tuple[User | None, Response | None]:
        user = self.r._user(request)
        if not user:
            return None, self.r._login_page(next_="/admin")
        if not user.admin:
            return None, self.r.ui(request, user, "관리", '<div class="inner"><p class="flash err">관리자만 들어올 수 있어요.</p>'
                                   '<a href="/notes">노트로 돌아가기</a></div>', tab="admin", status=403)
        return user, None

    def _page(self, request: Request, user: User, title: str, body: str, status: int = 200) -> Response:
        return self.r.ui(request, user, title, f'{CSS}<div class="inner adm">{body}</div>', tab="admin", status=status)

    def _space(self, u: User) -> str:
        return u.space or self.spaces.default

    def _dav_folder(self, u: User) -> str:
        return self.dav_folder if self._space(u) == self.spaces.default else self._space(u)

    @staticmethod
    def _flash(q) -> str:
        msg = q.get("ok", "")
        err = q.get("err", "")
        if err:
            return f'<p class="flash err" role="alert">{html.escape(err)}</p>'
        return f'<p class="flash" role="status">✓ {html.escape(msg)}</p>' if msg else ""

    def _pills(self, u: User, has_dav: bool) -> str:
        p = [f'<span class="pill">{html.escape(self._space(u))}</span>',
             f'<span class="pill">{GRADE_KO.get(u.grade, u.grade)}</span>']
        if u.admin:
            p.append('<span class="pill on">관리자</span>')
        if u.reviewer:
            p.append('<span class="pill">사람·검토자</span>')
        else:
            p.append('<span class="pill">에이전트</span>')
        if u.reviewer and self.acc.has_mcp(u.username):
            p.append('<span class="pill">MCP</span>')
        if has_dav:
            p.append('<span class="pill">WebDAV</span>')
        if u.disabled:
            p.append('<span class="pill off">꺼짐</span>')
        return '<span class="pills">' + "".join(p) + "</span>"

    def _space_options(self, selected: str = "", new: bool = False) -> str:
        """new: 맨 앞에 '아이디 이름으로 새 공간'을 두고 기본으로 고른다(회원마다 자기 노트 폴더)."""
        new = new and self.spaces.settings.spaces_dir is not None
        opts = ('<option value="__new__" selected>새 공간 (아이디와 같은 이름, 이 회원만의 노트 폴더)</option>'
                if new else "")
        opts += "".join(f'<option value="{html.escape(n)}"{" selected" if n == selected else ""}>'
                       f'{html.escape(n)}{" (기본)" if n == self.spaces.default else ""}</option>'
                       for n in self.spaces.names())
        return opts

    # --- 목록 ---
    async def index(self, request: Request) -> Response:
        user, deny = self._admin(request)
        if deny:
            return deny
        sid = request.cookies.get(COOKIE, "")
        users = self.acc.list_users()
        tokens = self.acc.token_counts()
        members: dict[str, int] = {}
        for u in users:
            members[self._space(u)] = members.get(self._space(u), 0) + 1

        def row(u: User) -> str:
            t = tokens.get(u.username, {})
            apps = t.get("access", 0)
            sub = (f"에이전트 이름 {html.escape(u.agent)} · 만든 날 {_day(u.created, self.spaces.settings.tz)}"
                   + (f" · 연결된 앱 {apps}" if apps else ""))
            return (f'<a class="card{" off" if u.disabled else ""}" href="/admin/user?u={quote(u.username)}">'
                    f'<div class="urow"><b>{html.escape(u.username)}</b>{self._pills(u, self.acc.has_dav(u.username))}</div>'
                    f'<div class="tiny">{sub}</div></a>')

        people = [u for u in users if u.reviewer]
        agents = [u for u in users if not u.reviewer]
        grade_opts = "".join(f'<option value="{g}">{GRADE_KO[g]} — {GRADE_DESC[g]}</option>' for g in GRADES)
        add = f"""<h2 class="sub" id="add">새 회원</h2>
<form method="post" action="/admin/user/add" class="form box"><input type="hidden" name="csrf" value="{_csrf(sid)}">
<label>종류</label><div class="kinds">
<label><input type="radio" name="kind" value="person" checked><div><b>사람</b><span>노트 화면에 로그인하고 초안을 승인해요. AI 앱도 같은 아이디에 MCP 비밀번호로 연결해요</span></div></label>
<label><input type="radio" name="kind" value="agent"><div><b>에이전트 계정</b><span>사람과 상관없는 AI 전용 계정이 따로 필요할 때</span></div></label></div>
<div class="grid2"><div><label for="nu">아이디 <small>영문 소문자·숫자</small></label>
<input id="nu" name="username" required pattern="[a-z0-9][a-z0-9._\\-]{{1,31}}" autocomplete="off" autocapitalize="off" spellcheck="false"></div>
<div><label for="ns">공간 <small>기본은 이 회원만의 새 노트 폴더</small></label><select id="ns" name="space">{self._space_options(new=True)}</select></div>
<div><label for="ng">등급 <small>비우면 사람 전체, 에이전트 초안 쓰기</small></label>
<select id="ng" name="grade"><option value="">자동</option>{grade_opts}</select></div>
<div><label for="np">비밀번호 <small>비우면 만들어서 한 번 보여 줘요</small></label>
<input id="np" name="password" type="password" minlength="12" autocomplete="new-password"></div></div>
<label class="ck"><input type="checkbox" name="mcp" value="1" checked><div>MCP 비밀번호도 만들기<span>ChatGPT·Claude·Gemini 등 AI 앱이 같은 아이디에 이 비밀번호로 연결해요. AI는 초안 쓰기 등급. 사람 계정만</span></div></label>
<label class="ck"><input type="checkbox" name="webdav" value="1"><div>WebDAV 비밀번호도 만들기<span>옵시디언 동기화(Remotely Save)용. 사람 계정만</span></div></label>
<label class="ck"><input type="checkbox" name="admin" value="1"><div>관리자<span>이 화면에 들어올 수 있어요. 사람 계정만</span></div></label>
<button class="go">회원 만들기</button></form>"""
        sp = "".join(f'<span class="pill">{html.escape(n)}{" (기본)" if n == self.spaces.default else ""} · '
                     f'{members.get(n, 0)}명</span>' for n in self.spaces.names())
        can_space = self.spaces.settings.spaces_dir is not None
        space_form = (f'<form method="post" action="/admin/space/add" class="form row2">'
                      f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                      f'<input name="name" required placeholder="새 공간 이름" aria-label="새 공간 이름" '
                      f'pattern="[a-z0-9][a-z0-9_\\-]{{0,31}}" autocapitalize="off" style="max-width:240px">'
                      f'<button class="gh">공간 만들기</button></form>') if can_space else (
            '<p class="tiny">서버에 NOTE_SPACES_DIR이 없어 새 공간을 만들 수 없어요.</p>')
        body = (f'<div class="phead"><h1 class="title">회원 관리</h1><span class="cnt">{len(users)}명</span></div>'
                f'{self._flash(request.query_params)}'
                f'<h2 class="sub">사람 {len(people)}</h2><div class="ulist">{"".join(map(row, people)) or "<p class=none>없어요</p>"}</div>'
                f'<h2 class="sub">에이전트 계정 {len(agents)}</h2><div class="ulist">{"".join(map(row, agents)) or "<p class=none>없어요</p>"}</div>'
                f'{add}<h2 class="sub">공간</h2><div class="box"><p class="tiny">공간마다 볼트·비밀 노트·수집 원본이 따로 있어요. '
                f'회원은 자기 공간만 봐요.</p><div class="spaces" style="margin-top:10px">{sp}</div>{space_form}</div>')
        return self._page(request, user, "회원 관리", body)

    def _back(self, err: str = "", ok: str = "", u: str = "") -> RedirectResponse:
        q = {k: v for k, v in (("u", u), ("err", err), ("ok", ok)) if v}
        return RedirectResponse(("/admin/user?" if u else "/admin?") + urlencode(q), status_code=303)

    def _resolve_space(self, choice: str, username: str) -> str:
        """계정에 적을 공간 값(기본 공간은 빈 값). __new__이면 아이디 이름으로 만든다."""
        if choice == "__new__":
            check_name(username)
            if not self.spaces.exists(username):
                self.spaces.create(username)
            choice = username
        if not choice or choice == self.spaces.default:
            return ""
        check_name(choice)
        if not self.spaces.exists(choice):
            raise ValueError(f"없는 공간입니다: {choice}")
        return choice

    # --- 만들기 ---
    async def add_user(self, request: Request) -> Response:
        user, deny = self._admin(request)
        if deny:
            return deny
        sid = request.cookies.get(COOKIE, "")
        form = await request.form()
        if not self.r._check_csrf(sid, form):
            return self._back(err="요청이 만료됐습니다. 다시 시도해 주세요.")
        name = str(form.get("username", "")).strip()
        person = form.get("kind", "person") != "agent"
        grade = str(form.get("grade", "")) or ("full" if person else "draft")
        pw = str(form.get("password", ""))
        generated = not pw
        pw = pw or _new_password()
        try:
            if self.acc.get_user(name):
                raise ValueError(f"이미 있는 계정입니다: {name}")
            if grade not in GRADES:
                raise ValueError("등급을 골라 주세요.")
            space = self._resolve_space(str(form.get("space", "")), name)
            self.acc.add_user(name, pw, grade, reviewer=person, space=space,
                              admin=person and form.get("admin") == "1")
        except ValueError as e:
            return self._back(err=str(e))
        dav = self.acc.set_dav(name) if person and form.get("webdav") == "1" else ""
        u = self.acc.get_user(name)
        mcp = self.acc.set_mcp(name) if person and form.get("mcp") == "1" else ""
        return self._done(request, user, u, f"회원을 만들었어요: {name}", pw if generated else "", dav, mcp)

    def _mcp_box(self, u: User, pw: str) -> str:
        return (f'<div class="box"><h3>MCP 비밀번호 (AI 앱 연결)</h3><div class="secret">{html.escape(pw)}</div>'
                f'<dl class="kv"><dt>MCP 주소</dt><dd>{html.escape(self.public_url or "")}/mcp</dd>'
                f'<dt>아이디</dt><dd>{html.escape(u.username)}</dd></dl>'
                '<p class="tiny">ChatGPT·Claude·Gemini 등 쓰는 AI 앱마다 이 주소를 추가하고, 연결할 때 나오는 로그인 화면에 '
                f'이 아이디와 MCP 비밀번호를 넣어요. AI가 쓴 노트는 작성자가 {html.escape(u.ai_name)}로 남아요.</p></div>')

    def _done(self, request: Request, user: User, u: User, title: str, pw: str = "", dav: str = "",
              mcp: str = "") -> Response:
        """비밀번호를 한 번만 보여 주는 화면. 이동하면 다시 볼 수 없다."""
        parts = [f'<div class="phead"><h1 class="title">{html.escape(title)}</h1></div>',
                 '<p class="flash err">아래 비밀번호는 지금 한 번만 보여요. 복사해서 전달하세요.</p>'
                 if pw or dav or mcp else ""]
        if pw:
            parts.append(f'<div class="box"><h3>로그인 비밀번호</h3><div class="secret">{html.escape(pw)}</div>'
                         + ("<p class=\"tiny\">노트 화면 로그인에 써요.</p>" if u.reviewer else
                            "<p class=\"tiny\">AI 앱에서 MCP를 연결할 때 나오는 로그인 화면에 이 아이디와 비밀번호를 넣어요.</p>")
                         + "</div>")
        if dav:
            parts.append(f'<div class="box"><h3>WebDAV 비밀번호</h3><div class="secret">{html.escape(dav)}</div>'
                         f'<dl class="kv"><dt>서버 주소</dt><dd>{html.escape(self.public_url or "")}/dav</dd>'
                         f'<dt>아이디</dt><dd>{html.escape(u.username)}</dd>'
                         f'<dt>원격 기본 폴더</dt><dd>{html.escape(self._dav_folder(u))}</dd></dl></div>')
        if mcp:
            parts.append(self._mcp_box(u, mcp))
        if not u.reviewer and self.public_url:
            parts.append(f'<div class="box"><h3>AI 앱 연결</h3><dl class="kv"><dt>MCP 주소</dt>'
                         f'<dd>{html.escape(self.public_url)}/mcp</dd><dt>아이디</dt><dd>{html.escape(u.username)}</dd></dl></div>')
        parts.append(f'<div class="row2"><a class="btn" href="/admin/user?u={quote(u.username)}">회원 정보</a>'
                     '<a class="gh" href="/admin">목록으로</a></div>')
        return self._page(request, user, title, "".join(parts))

    async def add_space(self, request: Request) -> Response:
        _, deny = self._admin(request)
        if deny:
            return deny
        form = await request.form()
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return self._back(err="요청이 만료됐습니다. 다시 시도해 주세요.")
        name = str(form.get("name", "")).strip()
        try:
            if self.spaces.exists(name):
                raise ValueError(f"이미 있는 공간입니다: {name}")
            self.spaces.create(name)
        except (ValueError, OSError) as e:
            return self._back(err=str(e))
        return self._back(ok=f"공간을 만들었어요: {name}")

    # --- 한 명 ---
    async def user(self, request: Request) -> Response:
        me, deny = self._admin(request)
        if deny:
            return deny
        sid = request.cookies.get(COOKIE, "")
        if request.method == "POST":
            form = await request.form()
            name = str(form.get("u", ""))
            if not self.r._check_csrf(sid, form):
                return self._back(err="요청이 만료됐습니다. 다시 시도해 주세요.", u=name)
            return self._act(request, me, name, form)
        name = request.query_params.get("u", "")
        u = self.acc.get_user(name)
        if not u:
            return self._page(request, me, "없는 회원", '<p class="empty">없는 회원이에요.</p><a href="/admin">목록으로</a>',
                              status=404)
        t = self.acc.token_counts().get(u.username, {})
        hid = f'<input type="hidden" name="csrf" value="{_csrf(sid)}"><input type="hidden" name="u" value="{html.escape(u.username)}">'
        me_self = u.username == me.username
        grade_opts = "".join(f'<option value="{g}"{" selected" if g == u.grade else ""}>{GRADE_KO[g]} — {GRADE_DESC[g]}</option>'
                             for g in GRADES)
        has_dav = self.acc.has_dav(u.username)

        def btn(action: str, label: str, cls: str = "gh") -> str:
            return (f'<form method="post" action="/admin/user">{hid}<input type="hidden" name="action" value="{action}">'
                    f'<button class="{cls}">{label}</button></form>')

        info = (f'<dl class="kv"><dt>공간</dt><dd>{html.escape(self._space(u))}</dd>'
                f'<dt>만든 날</dt><dd>{_day(u.created, self.spaces.settings.tz)}</dd>'
                f'<dt>로그인 중인 기기</dt><dd>{t.get("session", 0)}</dd>'
                f'<dt>연결된 앱</dt><dd>{t.get("access", 0)} <span class="tiny">(MCP로 연결한 AI 앱)</span></dd></dl>')
        perms = f"""<form method="post" action="/admin/user" class="form box">{hid}<input type="hidden" name="action" value="perms">
<h3>권한</h3><div class="grid2"><div><label for="g">등급</label><select id="g" name="grade">{grade_opts}</select></div>
<div><label for="ag">에이전트 이름 <small>git 커밋에 남는 이름</small></label><input id="ag" name="agent" value="{html.escape(u.agent)}" required></div></div>
<label class="ck"><input type="checkbox" name="reviewer" value="1"{" checked" if u.reviewer else ""}><div>사람·검토자<span>노트 화면에 로그인하고 초안을 승인해요. 끄면 에이전트 계정이 돼요(계정 비밀번호로 MCP 연결)</span></div></label>
<label class="ck"><input type="checkbox" name="admin" value="1"{" checked" if u.admin else ""}><div>관리자<span>이 화면에 들어올 수 있어요(검토자도 같이 켜져요)</span></div></label>
<button class="go">저장</button></form>"""
        space = f"""<form method="post" action="/admin/user" class="form box">{hid}<input type="hidden" name="action" value="space">
<h3>공간 옮기기</h3><p class="tiny">옮기면 이 계정에 연결된 앱과 로그인이 모두 끊겨요. 노트 파일은 옮기지 않아요.</p>
<select name="space" aria-label="공간" style="margin-top:10px">{self._space_options(self._space(u))}</select>
<button class="go">옮기기</button></form>"""
        pw = f"""<form method="post" action="/admin/user" class="form box">{hid}<input type="hidden" name="action" value="password">
<h3>비밀번호 재설정</h3><p class="tiny">바꾸면 연결된 앱과 로그인이 모두 끊겨요.</p>
<label for="pw">새 비밀번호 <small>비우면 만들어서 한 번 보여 줘요</small></label>
<input id="pw" name="password" type="password" minlength="12" autocomplete="new-password">
<button class="go">비밀번호 바꾸기</button></form>"""
        dav = ('<div class="box"><h3>WebDAV (옵시디언 동기화)</h3><p class="tiny">'
               + (f'켜져 있어요. 원격 기본 폴더는 {html.escape(self._dav_folder(u))}. 새로 만들면 예전 비밀번호는 바로 안 돼요.'
                  if has_dav else "꺼져 있어요.")
               + '</p><div class="row2">'
               + btn("webdav", "새 비밀번호 만들기" if has_dav else "WebDAV 켜기", "pri")
               + (btn("webdav_off", "WebDAV 끄기") if has_dav else "") + "</div></div>")
        mcp = ""
        if u.reviewer:
            on = self.acc.has_mcp(u.username)
            mg = "".join(f'<option value="{g}"{" selected" if g == u.mcp_grade else ""}>{GRADE_KO[g]} — {GRADE_DESC[g]}</option>'
                         for g in GRADES)
            mcp = ('<div class="box"><h3>AI 앱 연결 (MCP)</h3><p class="tiny">'
                   + (f'켜져 있어요. AI 앱이 아이디 {html.escape(u.username)}와 MCP 비밀번호로 연결하고, '
                      f'작성자는 {html.escape(u.ai_name)}로 남아요. 새로 만들면 예전 비밀번호로 연결한 앱은 끊겨요.'
                      if on else "꺼져 있어요. 켜면 MCP 전용 비밀번호를 만들어요(화면 로그인 비밀번호와 따로).")
                   + '</p><div class="row2">' + btn("mcp", "새 MCP 비밀번호 만들기" if on else "MCP 켜기", "pri")
                   + (btn("mcp_off", "MCP 끄기") if on else "") + "</div>"
                   + f'<form method="post" action="/admin/user" class="form">{hid}<input type="hidden" name="action" value="mcp_grade">'
                   f'<label for="mg">AI 등급</label><select id="mg" name="grade">{mg}</select>'
                   '<div class="row2"><button class="gh">AI 등급 저장</button></div></form></div>')
        conn = ('<div class="box"><h3>연결 끊기</h3><p class="tiny">로그인한 기기와 MCP로 연결한 AI 앱을 모두 끊어요. '
                '비밀번호는 그대로라 다시 로그인하면 돼요.</p><div class="row2">' + btn("logout", "모두 끊기") + "</div></div>")
        if me_self:
            danger = '<div class="box danger"><h3>끄기·삭제</h3><p class="tiny">자기 계정은 여기서 끄거나 지울 수 없어요.</p></div>'
        else:
            toggle = btn("enable", "다시 켜기", "pri") if u.disabled else btn("disable", "계정 끄기")
            danger = (f'<div class="box danger"><h3>끄기·삭제</h3><p class="tiny">끄면 로그인·MCP·WebDAV가 모두 막혀요. '
                      f'다시 켜면 예전 비밀번호 그대로 써요. 지워도 노트는 남아요.</p><div class="row2">{toggle}</div>'
                      f'<form method="post" action="/admin/user" class="form">{hid}<input type="hidden" name="action" value="delete">'
                      f'<label for="cf">지우려면 아이디 <b>{html.escape(u.username)}</b>를 똑같이 적어 주세요</label>'
                      f'<input id="cf" name="confirm" autocomplete="off" autocapitalize="off" required>'
                      f'<div class="row2"><button class="gh">계정 삭제</button></div></form></div>')
        body = (f'<a class="crumb" href="/admin">← 회원 관리</a>'
                f'<div class="phead"><h1 class="title">{html.escape(u.username)}</h1>{self._pills(u, has_dav)}</div>'
                f'{self._flash(request.query_params)}{info}{perms}{space}{pw}{mcp}{dav}{conn}{danger}')
        return self._page(request, me, u.username, body)

    def _act(self, request: Request, me: User, name: str, form) -> Response:
        action = str(form.get("action", ""))
        u = self.acc.get_user(name)
        if not u:
            return self._back(err=f"없는 계정입니다: {name}")
        try:
            if action == "perms":
                grade = str(form.get("grade", u.grade))
                admin, reviewer = form.get("admin") == "1", form.get("reviewer") == "1"
                if u.admin and not admin:  # 해제부터(마지막 관리자면 여기서 막힌다)
                    self.acc.set_admin(name, False)
                if admin and not u.admin:
                    self.acc.set_admin(name, True)
                if not admin:
                    self.acc.set_reviewer(name, reviewer)
                if grade != u.grade:
                    self.acc.set_grade(name, grade)
                agent = str(form.get("agent", u.agent)).strip()
                if agent != u.agent:
                    self.acc.set_agent(name, agent)
                return self._back(ok="권한을 저장했어요.", u=name)
            if action == "space":
                space = self._resolve_space(str(form.get("space", "")), name)
                if space == u.space:
                    return self._back(ok="같은 공간이에요.", u=name)
                self.acc.set_space(name, space)
                return self._back(ok=f"공간을 옮기고 연결을 모두 끊었어요: {space or self.spaces.default}", u=name)
            if action == "password":
                pw = str(form.get("password", ""))
                generated = not pw
                pw = pw or _new_password()
                self.acc.set_password(name, pw)
                if not generated:
                    return self._back(ok="비밀번호를 바꾸고 연결을 모두 끊었어요.", u=name)
                return self._done(request, me, self.acc.get_user(name), f"비밀번호를 바꿨어요: {name}", pw)
            if action == "webdav":
                dav = self.acc.set_dav(name)
                return self._done(request, me, self.acc.get_user(name), f"WebDAV 비밀번호를 만들었어요: {name}", dav=dav)
            if action == "mcp":
                if not u.reviewer:
                    raise ValueError("MCP 비밀번호는 사람 계정에만 있어요. 에이전트 계정은 계정 비밀번호로 연결해요.")
                return self._done(request, me, u, f"MCP 비밀번호를 만들었어요: {name}", mcp=self.acc.set_mcp(name))
            if action == "mcp_off":
                self.acc.clear_mcp(name)
                return self._back(ok="MCP를 끄고 연결된 AI 앱을 끊었어요.", u=name)
            if action == "mcp_grade":
                self.acc.set_mcp_grade(name, str(form.get("grade", "")))
                return self._back(ok="AI 등급을 저장했어요.", u=name)
            if action == "webdav_off":
                self.acc.clear_dav(name)
                return self._back(ok="WebDAV를 껐어요.", u=name)
            if action == "logout":
                self.acc.revoke_user_tokens(name)
                return self._back(ok="연결을 모두 끊었어요.", u=name)
            if action in ("disable", "enable", "delete") and name == me.username:
                raise ValueError("자기 계정은 끄거나 지울 수 없습니다.")
            if action in ("disable", "enable"):
                self.acc.set_disabled(name, action == "disable")
                return self._back(ok="계정을 껐어요." if action == "disable" else "계정을 다시 켰어요.", u=name)
            if action == "delete":
                if str(form.get("confirm", "")).strip() != name:
                    raise ValueError("확인용 아이디가 맞지 않아요.")
                self.acc.delete_user(name)
                return self._back(ok=f"계정을 지웠어요: {name}")
        except ValueError as e:
            return self._back(err=str(e), u=name)
        return self._back(err="알 수 없는 요청이에요.", u=name)

    def mount(self, server) -> None:
        server.custom_route("/admin", methods=["GET"], include_in_schema=False)(self.index)
        server.custom_route("/admin/user", methods=["GET", "POST"], include_in_schema=False)(self.user)
        server.custom_route("/admin/user/add", methods=["POST"], include_in_schema=False)(self.add_user)
        server.custom_route("/admin/space/add", methods=["POST"], include_in_schema=False)(self.add_space)

