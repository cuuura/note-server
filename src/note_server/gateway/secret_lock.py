"""비밀 노트 열 때 인증 화면(/review/unlock).

- 설정 › 로그인 보안에서 켠 사람만 쓴다(기본은 꺼짐). 고른 방법(비밀번호·TOTP·패스키) 중 하나를 통과하면
  이 로그인에서만 정한 시간(기본 15분) 동안 비밀 노트 보기·비밀 노트 검색·비밀 작업실이 열린다.
- 비밀 작업실은 수집 컨테이너에 있지만 계정 파일을 같이 쓰므로 인증은 여기서만 받는다.
"""

from __future__ import annotations

import html
import re
from urllib.parse import quote, urlsplit

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from .accounts import DEVICE_COOKIE, SECRET_MINUTES, client_ip
from .review import COOKIE, I_KEY, _auth_card, _csrf

HOME = "/collect/secret"
_NEXT = ("/notes", "/notes/settings", "/notes/secret", "/notes/graph", "/collect/secret", "/collect/secret/edit")
_NOTE = re.compile(r"/notes/n/[0-9a-z]+")


def safe_next(url: str) -> str:
    """인증 뒤 돌아갈 곳. 이 서버의 비밀 노트 화면과 노트 보기(녹음 듣기)만(바깥 주소로 보내지 않는다)."""
    if any(c in url for c in "\\\r\n\t"):
        return HOME
    try:
        u = urlsplit(url)
    except ValueError:
        return HOME
    return url if not u.scheme and not u.netloc and url.startswith("/") and (u.path in _NEXT or _NOTE.fullmatch(u.path)) else HOME


def unlock_url(next_: str) -> str:
    return "/review/unlock?next=" + quote(next_, safe="")


def keep_for(minutes: int) -> str:
    name = SECRET_MINUTES.get(minutes, f"{minutes}분")
    return name if name.endswith("까지") else name + " 동안"


class SecretLock:
    def __init__(self, review):
        self.r = review
        self.acc = review.accounts

    def _page(self, request: Request, user, next_: str, error: str = "", status: int = 200) -> Response:
        e = html.escape
        csrf = _csrf(request.cookies.get(COOKIE, ""))
        methods = self.acc.secret_methods(user, passkey_ok=bool(self.r.rp))
        hidden = f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="next" value="{e(next_)}">'
        parts = []
        if "passkey" in methods:
            parts.append(
                '<div data-passkey-box hidden>'
                f'<button type="button" class="pk" data-passkey-login data-origin="{e(self.r.rp[1])}" '
                f'data-url="/review/passkey/unlock" data-csrf="{csrf}" data-next="{e(next_)}">{I_KEY}패스키로 열기</button>'
                '<p class="err" data-passkey-msg role="alert" hidden></p></div>'
                '<p class="hint" style="margin:0" data-passkey-no>이 브라우저나 주소에서는 패스키를 쓸 수 없어요.</p>')
        if "totp" in methods:
            parts.append(
                f'<form method="post" action="/review/unlock">{hidden}<input type="hidden" name="how" value="totp">'
                '<label for="c">인증 앱의 6자리 코드</label><input id="c" name="code" class="code" inputmode="numeric" '
                'autocomplete="one-time-code" maxlength="12" required autofocus><button>열기</button></form>')
        if "password" in methods:
            parts.append(
                f'<form method="post" action="/review/unlock">{hidden}<input type="hidden" name="how" value="password">'
                f'<input type="hidden" name="username" value="{e(user.username)}" autocomplete="username">'
                '<label for="p">비밀번호</label><input id="p" name="password" type="password" '
                f'autocomplete="current-password" required{"" if "totp" in methods else " autofocus"}>'
                '<button>열기</button></form>')
        script = '<script src="/review/passkey.js" defer></script>' if "passkey" in methods else ""
        return _auth_card("비밀 노트 열기", "비밀 노트 · 본인 확인이 필요해요", error,
                          '<div class="or">또는</div>'.join(parts) + script,
                          f'{keep_for(user.secret_minutes)} 열려 있어요 · <a href="/notes" style="color:inherit">노트로 돌아가기</a>',
                          status, script=bool(script))

    async def page(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        nxt = safe_next(request.query_params.get("next", ""))
        if self.acc.secret_left(request.cookies.get(COOKIE, ""), user):
            return RedirectResponse(nxt, status_code=303)
        return self._page(request, user, nxt)

    async def submit(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        sid = request.cookies.get(COOKIE, "")
        form = await request.form(max_files=0, max_fields=8, max_part_size=4096)
        nxt = safe_next(str(form.get("next", "")))
        if not self.r._check_csrf(sid, form):
            return self._page(request, user, nxt, "요청이 만료됐어요. 다시 해 주세요.", 400)
        how = str(form.get("how", ""))
        if how not in ("password", "totp") or how not in self.acc.secret_methods(user, passkey_ok=bool(self.r.rp)):
            return self._page(request, user, nxt, "이 방법으로는 열 수 없어요.", 400)
        ip, dev = client_ip(request), request.cookies.get(DEVICE_COOKIE, "")
        if how == "password":
            why = self.acc.authenticate(user.username, str(form.get("password", "")), ip, dev)[1]
        else:
            why = self.acc.verify_totp(user.username, str(form.get("code", "")), ip, dev)
        if why == "locked":
            return self._page(request, user, nxt, "여러 번 틀려서 잠시 잠겼어요. 10분 뒤에 다시 해 주세요.", 429)
        if why:
            return self._page(request, user, nxt, "비밀번호가 맞지 않아요." if how == "password" else
                              "코드가 맞지 않아요. 방금 쓴 코드라면 다음 코드가 나온 뒤 넣어 주세요.", 401)
        self.acc.open_secret(sid, user.username)
        return RedirectResponse(nxt, status_code=303)

    def mount(self, server) -> None:
        server.custom_route("/review/unlock", methods=["GET"], include_in_schema=False)(self.page)
        server.custom_route("/review/unlock", methods=["POST"], include_in_schema=False)(self.submit)
