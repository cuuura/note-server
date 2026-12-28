"""회원이 들어오고 나가는 화면.

- /join/<초대>: 초대받은 사람이 아이디와 비밀번호를 정하고 바로 들어온다.
- /join: 가입 신청. 관리자가 켜 둔 동안만 열리고, 승인 전에는 로그인되지 않는다.
- /notes/welcome: 새 회원의 첫 화면(AI 앱 연결 안내).
- 설정 › 회원 나가기: 노트 내려받기(ZIP)와 나가기.
"""

from __future__ import annotations

import html
import time
from datetime import datetime
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response, StreamingResponse

from ..core import bundle
from ..core.usage import human
from .accounts import User, client_ip
from .members import APPLY_DAYS, DAY, KEEP_DAYS
from .review import COOKIE, _auth_card, _csrf
from .secret_lock import unlock_url

MAX_FORM = 4000  # 로그인 없는 자리라 큰 요청은 읽지 않는다

LEAVE_CSS = """<style>
#leave ol{margin:8px 0 0;padding-left:20px;display:grid;gap:18px}#leave small{display:block;color:var(--mut);font-size:13px;margin:2px 0 8px}
#leave .ck{display:block;font-size:14px;margin:0 0 10px}#leave .ck small{display:inline;margin:0}
#leave .pwl{display:block;font-size:14px;margin:6px 0 12px}#leave .pwl input{display:block;width:100%;max-width:300px;height:40px;
box-sizing:border-box;margin-top:5px;border:1px solid var(--line);border-radius:8px;padding:0 12px;background:var(--bg);color:inherit;font:inherit}
#leave .red{color:var(--err,#b42318)}
</style>"""


def day_ko(ts: float, tz: str) -> str:
    d = datetime.fromtimestamp(ts, ZoneInfo(tz))
    return f"{d.month}월 {d.day}일"


def erase_note(members, u: User, tz: str) -> str:
    """관리 기록에 남길, 나간 회원을 지우는 날."""
    return f"{day_ko(u.left_at + KEEP_DAYS * DAY, tz)}에 {'모두 삭제' if members.notes_go(u) else '계정 삭제'}"


def _fields(name: str = "") -> str:
    return (f'<label for="u">아이디</label><input id="u" name="username" value="{html.escape(name)}" autocomplete="username" '
            'autocapitalize="none" spellcheck="false" minlength="2" maxlength="32" required autofocus>'
            '<p class="hint">영문 소문자·숫자·-·_</p>'
            '<label for="p">비밀번호</label><input id="p" name="password" type="password" autocomplete="new-password" minlength="12" required>'
            '<p class="hint">12자 이상</p>'
            '<label for="p2">비밀번호 확인</label><input id="p2" name="password2" type="password" autocomplete="new-password" minlength="12" required>')


async def _form(request: Request):
    """작은 폼만 읽는다. 크거나 길이를 밝히지 않은 요청은 None."""
    size = request.headers.get("content-length", "")
    return await request.form(max_files=0, max_fields=8) if size.isdigit() and int(size) <= MAX_FORM else None


class JoinPage:
    def __init__(self, review, public_url: str = ""):
        self.r = review
        self.acc, self.members = review.accounts, review.members
        self.public_url = public_url.rstrip("/")

    @property
    def tz(self) -> str:
        return self.r.spaces.settings.tz

    # --- 초대 링크 ---
    async def join(self, request: Request) -> Response:
        token = request.path_params["token"]
        inv = self.members.invited(token)
        if not inv:
            return self._closed("이 초대 링크는 이미 썼거나 기간이 지났어요. 보낸 사람에게 새 링크를 받아 주세요.")
        host = self.acc.get_user(inv["by"])

        def page(error: str = "", name: str = "", status: int = 200) -> Response:
            who = html.escape(host.display if host else inv["by"])
            return _auth_card("초대", f"{who} 님이 초대했어요. 쓸 아이디와 비밀번호를 정해 주세요", error,
                              f'<form method="post">{_fields(name)}<button>시작하기</button></form>',
                              "이 링크는 한 번만 쓸 수 있어요. 다른 회원은 내 노트를 볼 수 없어요", status)

        if request.method == "GET":
            return page()
        form = await _form(request)
        if form is None:
            return page("입력한 내용이 너무 길어요.", status=413)
        name, pw = str(form.get("username", "")).strip().lower(), str(form.get("password", ""))
        if pw != str(form.get("password2", "")):
            return page("두 비밀번호가 달라요.", name, 400)
        try:
            user = await run_in_threadpool(self.members.join, token, name, pw)
        except ValueError as e:
            return page(str(e), name, 400)
        except OSError as e:
            print(f"새 회원 공간 만들기 실패: {type(e).__name__}: {e}", flush=True)
            return page("서버에서 노트 공간을 만들지 못했어요. 초대한 사람에게 알려 주세요.", name, 500)
        if not user:
            return self._closed("이 초대 링크는 방금 다른 사람이 썼어요. 보낸 사람에게 새 링크를 받아 주세요.")
        return self.r.start_session(request, user, "/notes")

    @staticmethod
    def _closed(why: str, status: int = 404) -> Response:
        return _auth_card("열 수 없는 화면", html.escape(why), "", "", '<a href="/notes">로그인 화면으로</a>', status)

    # --- 가입 신청 ---
    async def apply(self, request: Request) -> Response:
        if not self.members.apply_on:
            return self._closed("지금은 가입 신청을 받지 않아요.")

        def page(error: str = "", name: str = "", note: str = "", status: int = 200) -> Response:
            return _auth_card("가입 신청", "가입 신청 · 관리자가 승인하면 들어올 수 있어요", error,
                              f'<form method="post">{_fields(name)}<label for="n">관리자에게 한마디</label>'
                              f'<input id="n" name="note" value="{html.escape(note)}" maxlength="100" placeholder="누구인지 적어 주세요">'
                              '<button>신청하기</button></form>', '이미 계정이 있으면 <a href="/notes">로그인</a>', status)

        if request.method == "GET":
            return page()
        form = await _form(request)
        if form is None:
            return page("입력한 내용이 너무 길어요.", status=413)
        name, pw = str(form.get("username", "")).strip().lower(), str(form.get("password", ""))
        note = str(form.get("note", ""))[:100]
        if pw != str(form.get("password2", "")):
            return page("두 비밀번호가 달라요.", name, note, 400)
        try:
            await run_in_threadpool(self.members.apply, name, pw, note, client_ip(request))
        except ValueError as e:
            return page(str(e), name, note, 400)
        if self.r.logins:
            self.r.logins.admins(self.acc, name, f"가입 신청: {name}", "회원 관리에서 승인하거나 거절해 주세요.", "/admin#apply")
        return _auth_card("신청 완료", "신청했어요", "",
                          '<p style="margin:0">관리자에게 알렸어요. 승인되면 방금 정한 아이디와 비밀번호로 로그인하세요.</p>',
                          f'{APPLY_DAYS}일 안에 승인되지 않으면 신청은 지워져요<br><a href="/notes">로그인 화면으로</a>', 200)

    # --- 첫 화면 ---
    async def welcome(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        base = self.public_url or str(request.base_url).rstrip("/")
        url = html.escape(f"{base}/mcp")
        body = ('<div class="inner"><div class="phead"><h1 class="title">뉴로노트를 시작해요</h1></div>'
                '<section class="setbox"><h2>AI 앱 연결하기</h2>'
                '<p class="lead">쓰는 AI 앱(ChatGPT·Claude·Gemini)의 커넥터 설정에 이 주소를 넣어요.</p>'
                f'<p><code>{url}</code> <button type="button" class="gh" data-shcopy="{url}">링크 복사</button></p>'
                f'<p class="lead">연결할 때 나오는 로그인 화면에는 아이디 <b>{html.escape(user.username)}</b>와 방금 쓴 비밀번호를 넣어요.</p>'
                '</section><p style="margin-top:16px"><a class="pri btn" href="/notes">노트로 가기</a></p></div>'
                '<script src="/notes/viewer.js" defer></script>')
        return self.r.ui(request, user, "시작하기", body, tab="notes")

    # --- 나가기 ---
    def box(self, request: Request, user: User, notice: str = "") -> str:
        """설정 화면의 '회원 나가기' 칸."""
        csrf = f'<input type="hidden" name="csrf" value="{_csrf(request.cookies.get(COOKIE, ""))}">'
        paths = self.r.spaces.paths(user.space)
        n, size = bundle.summary(bundle.files(paths))
        down = ('<b>내 노트 내려받기</b><small>노트와 첨부 파일을 ZIP 한 개로 받아요. 비밀 노트는 따로 골라 넣어요.</small>'
                f'<form method="post" action="/notes/settings/export">{csrf}'
                + ('<label class="ck"><input type="checkbox" name="secret" value="1"> 비밀 노트도 넣기 '
                   '<small>가려지지 않은 값이 들어가요</small></label>' if paths.private is not None else "")
                + f'<button class="gh">내려받기 (노트 {n:,}개, {human(size)})</button></form>')
        try:
            self.acc._keep_last_admin(user)
        except ValueError:
            return (f'<section class="setbox" id="leave">{LEAVE_CSS}<h2>노트 내려받기·회원 나가기</h2>{notice}{down}'
                    '<p class="tiny">관리자가 혼자라서 나갈 수 없어요.</p></section>')
        end = day_ko(time.time() + KEEP_DAYS * DAY, self.tz)
        keep = (f"마음이 바뀌면 관리자에게 되살려 달라고 하세요. {end}이 지나면 비밀 노트와 넣은 원본까지 모두 지워져요."
                if self.members.notes_go(user) else
                f"마음이 바뀌면 관리자에게 되살려 달라고 하세요. {end}이 지나면 계정이 지워져요. 노트는 함께 쓰는 공간에 남아요.")
        return (f'<section class="setbox" id="leave">{LEAVE_CSS}<h2>회원 나가기</h2>{notice}'
                '<p class="lead">나가면 바로 로그아웃되고 AI 앱 연결과 공개 링크도 모두 끊겨요.</p>'
                f'<ol><li>{down}</li><li><b>{KEEP_DAYS}일 동안 보관</b><small>{keep}</small></li>'
                f'<li><b>나가기</b><form method="post" action="/notes/settings/leave">{csrf}'
                '<label class="pwl">지금 비밀번호<input name="password" type="password" autocomplete="current-password" required></label>'
                '<button class="gh red">나가기</button></form></li></ol></section>')

    @staticmethod
    def _back(err: str) -> Response:
        return RedirectResponse(f"/notes/settings?{urlencode({'at': 'leave', 'err': err})}#leave", status_code=303)

    async def export(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes/settings")
        sid = request.cookies.get(COOKIE, "")
        form = await request.form(max_files=0, max_fields=4)
        if not self.r._check_csrf(sid, form):
            return self._back("요청이 만료됐습니다. 다시 시도해 주세요.")
        secret = form.get("secret") == "1"
        if secret and not self.acc.secret_left(sid, user):  # 비밀 노트 열 때 인증을 켜 둔 회원
            return RedirectResponse(unlock_url("/notes/settings"), status_code=303)
        items = await run_in_threadpool(bundle.files, self.r.spaces.paths(user.space), secret)
        name = f"neuronote-{user.username}-{datetime.now(ZoneInfo(self.tz)):%Y%m%d}.zip"
        return StreamingResponse(bundle.stream(items), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{quote(name)}"', "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff"})

    async def leave(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes/settings")
        form = await request.form(max_files=0, max_fields=4)
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return self._back("요청이 만료됐습니다. 다시 시도해 주세요.")
        if not self.acc.confirm_password(user.username, str(form.get("password", "")), client_ip(request)):
            return self._back("비밀번호가 맞지 않아요.")
        try:
            left = self.members.leave(user.username, self.r.push)
        except ValueError as e:
            return self._back(str(e))
        self.members.log.add(user.username, "join", "{} 님이 나감", user.username, erase_note(self.members, left, self.tz))
        what = "노트를 되살릴" if self.members.notes_go(left) else "계정을 되살릴"
        r = _auth_card("나갔어요", "나갔어요", "",
                       f'<p style="margin:0">{day_ko(left.left_at + KEEP_DAYS * DAY, self.tz)}까지는 {what} 수 있어요. '
                       '되살리려면 관리자에게 알려 주세요.</p>', "그동안 고마웠어요", 200)
        r.headers["Clear-Site-Data"] = '"cache", "storage"'  # 기기에 둔 노트 사본을 지운다
        r.delete_cookie(COOKIE, path="/")
        return r

    def mount(self, server) -> None:
        for path, methods, fn in (("/join", ["GET", "POST"], self.apply), ("/join/{token}", ["GET", "POST"], self.join),
                                  ("/notes/welcome", ["GET"], self.welcome),
                                  ("/notes/settings/export", ["POST"], self.export),
                                  ("/notes/settings/leave", ["POST"], self.leave)):
            server.custom_route(path, methods=methods, include_in_schema=False)(fn)
