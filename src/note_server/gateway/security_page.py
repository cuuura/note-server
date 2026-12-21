"""설정 › 로그인 보안: TOTP(인증 앱)와 패스키 관리.

바꾸는 일(TOTP 켜기·끄기, 복구 코드 새로 받기, 패스키 추가·지우기)은 지금 비밀번호를 한 번 더 확인한다.
웹 비밀번호 로그인 때 TOTP를 물을지만 비밀번호 없이 바꾼다(더 안전한 쪽으로 켜는 것과 같은 무게라서).
"""

from __future__ import annotations

import html
import time
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from .accounts import User, client_ip
from .mfa import group, otpauth_uri, qr_svg
from .review import COOKIE, _csrf

CSS = """<style>
.sec h3{font-size:15px;margin:18px 0 6px}.sec h3:first-of-type{margin-top:4px}
.sec .st{display:inline-block;font-size:12px;padding:1px 8px;border-radius:99px;margin-left:6px;vertical-align:1px;
background:var(--line);color:var(--mut)}.sec .st.on{background:var(--acc);color:var(--acc-fg,#fff)}
.sec .qrw{display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start;margin:10px 0}
.sec .qrw svg{width:200px;height:200px;max-width:100%;border-radius:8px;flex:none;shape-rendering:crispEdges}
.sec code.key{font-size:15px;letter-spacing:.06em;word-break:break-all}
.sec .codes{display:grid;grid-template-columns:repeat(2,max-content);gap:6px 24px;font:16px/1.5 ui-monospace,monospace;
background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:14px 18px;margin:10px 0}
.sec .pk{list-style:none;padding:0;margin:8px 0}.sec .pk li{display:flex;gap:10px;align-items:center;justify-content:space-between;
border-top:1px solid var(--line);padding:8px 0;flex-wrap:wrap}.sec .pk li:first-child{border-top:0}
.sec .pk small{color:var(--mut);display:block}.sec .msg{color:var(--err,#b42318);font-size:14px;margin:6px 0 0}
.sec details{margin-top:6px}.sec details summary{cursor:pointer;color:var(--mut);font-size:14px}
</style>"""


def _day(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "아직 안 씀"


def _pw(i: str) -> str:
    return (f'<label for="{i}">지금 비밀번호</label><input id="{i}" name="password" type="password" '
            'autocomplete="current-password" required>')


def security_box(review, request: Request, user: User, notice: str = "") -> str:
    acc = review.accounts
    sid = request.cookies.get(COOKIE, "")
    e = html.escape
    csrf = f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'

    def form(action: str, inner: str, btn: str, cls: str = "pri") -> str:
        return (f'<form method="post" action="/notes/settings/security" class="nickf">{csrf}'
                f'<input type="hidden" name="action" value="{action}">{inner}<button class="{cls}">{btn}</button></form>')

    # --- TOTP ---
    setup = request.query_params.get("totp", "")
    secret = acc.totp_setup_secret(user.username, setup) if setup and not user.totp else None
    if secret:
        uri = otpauth_uri(secret, user.username)
        totp = (f'<h3>인증 앱(TOTP) <span class="st">설정 중</span></h3>'
                '<p class="tiny">휴대폰의 인증 앱(Google Authenticator, Microsoft Authenticator, Authy, 1Password 등)으로 '
                'QR 코드를 찍고, 앱에 나온 6자리를 넣어 주세요. 찍을 수 없으면 아래 키를 직접 넣어요.</p>'
                f'<div class="qrw">{qr_svg(uri)}<div><p class="tiny">직접 넣는 키</p><code class="key">{e(group(secret))}</code>'
                '<p class="tiny">종류: 시간 기준 · 6자리 · 30초</p></div></div>'
                + form("totp_enable", f'<input type="hidden" name="pid" value="{e(setup)}">'
                       '<label for="tc">6자리 코드</label><input id="tc" name="code" inputmode="numeric" '
                       'autocomplete="one-time-code" maxlength="6" required autofocus>', "확인하고 켜기")
                + '<p class="tiny"><a href="/notes/settings?at=security#security">그만두기</a></p>')
    elif user.totp:
        left = acc.recovery_left(user.username)
        web = ("켜짐: 비밀번호로 로그인하면 6자리도 물어요." if user.totp_web
               else "꺼짐: 웹은 비밀번호만으로 로그인해요(AI 앱 연결은 그래도 물어요).")
        totp = (f'<h3>인증 앱(TOTP) <span class="st on">켜짐</span></h3>'
                '<p class="tiny">AI 앱(MCP)을 연결할 때는 항상 6자리를 물어요.</p>'
                f'<p class="tiny"><b>웹 비밀번호 로그인에도 묻기</b> — {web}</p>'
                + form("totp_web", f'<input type="hidden" name="on" value="{0 if user.totp_web else 1}">',
                       "웹에서는 묻지 않기" if user.totp_web else "웹에서도 묻기", "gh")
                + f'<p class="tiny">남은 복구 코드 {left}개. 휴대폰을 잃었을 때 6자리 대신 한 번씩 써요.</p>'
                + '<details><summary>복구 코드 새로 받기 · TOTP 끄기</summary>'
                + form("recovery", _pw("rp"), "복구 코드 새로 받기", "gh")
                + '<p class="tiny">새로 받으면 예전 복구 코드는 모두 안 돼요.</p>'
                + form("totp_off", _pw("op"), "TOTP 끄기", "gh") + "</details>")
    else:
        totp = ('<h3>인증 앱(TOTP) <span class="st">꺼짐</span></h3>'
                '<p class="tiny">비밀번호 다음에 휴대폰 인증 앱의 6자리를 한 번 더 넣게 해요. 켜면 AI 앱(MCP) 연결 때는 '
                '항상 묻고, 웹 비밀번호 로그인 때 물을지는 켠 뒤에 고를 수 있어요.</p>'
                + form("totp_start", _pw("sp"), "TOTP 켜기"))

    # --- 패스키 ---
    rows = "".join(
        f'<li><span><b>{e(p["name"])}</b><small>추가 {_day(p["created"])} · 마지막 사용 {_day(p["last_used"])}</small></span>'
        f'<details><summary>지우기</summary>{form("passkey_del", _pw("dp" + str(i)) + f"""<input type="hidden" name="id" value="{e(p["id"])}">""", "지우기", "gh")}</details></li>'
        for i, p in enumerate(acc.passkeys(user.username)))
    origin = review.rp[1] if review.rp else ""
    if origin:
        add = (f'<form class="nickf" data-passkey-add data-origin="{e(origin)}">{csrf}'
               '<label for="pn">이름</label><input id="pn" name="name" maxlength="40" placeholder="예: 회사 PC, 아이폰">'
               f'{_pw("ap")}<button class="pri">패스키 추가</button>'
               '<p class="msg" data-passkey-msg role="alert" hidden></p></form>'
               '<script src="/review/passkey.js" defer></script>')
    else:
        add = '<p class="tiny">서버 공개 주소(NOTE_PUBLIC_URL)가 https일 때만 패스키를 쓸 수 있어요.</p>'
    pk = ('<h3>패스키</h3><p class="tiny">지문·얼굴·PIN으로 잠금을 푸는 것만으로 웹 화면에 로그인해요(아이디·비밀번호·6자리 없이). '
          '기기마다 하나씩 추가하세요. 휴대폰 패스키는 PC 로그인 화면의 QR로도 쓸 수 있어요. AI 앱(MCP) 연결에는 쓰지 않아요.</p>'
          + (f'<ul class="pk">{rows}</ul>' if rows else '<p class="tiny">아직 없어요.</p>') + add)
    return f'<section class="setbox sec" id="security"><h2>로그인 보안</h2>{CSS}{notice}{totp}{pk}</section>'


def _codes_page(review, request: Request, user: User, codes: list[str], title: str) -> Response:
    items = "".join(f"<span>{html.escape(c)}</span>" for c in codes)
    main = (f'<div class="inner"><div class="phead"><h1 class="title">{html.escape(title)}</h1></div>'
            f'<section class="setbox sec">{CSS}<h2>복구 코드</h2>'
            '<p class="lead">휴대폰을 잃어버렸을 때 6자리 대신 넣는 코드예요. 하나씩 한 번만 쓸 수 있어요. '
            '<b>이 화면을 닫으면 다시 볼 수 없으니</b> 비밀번호 관리자나 종이에 적어 두세요.</p>'
            f'<div class="codes">{items}</div>'
            '<p><a class="pri btn" href="/notes/settings?at=security#security">적어 두었어요</a></p></section></div>')
    return review.ui(request, user, title, main, tab="settings")


class SecurityPage:
    def __init__(self, review):
        self.r = review
        self.acc = review.accounts

    def _back(self, ok: str = "", err: str = "", **extra: str) -> RedirectResponse:
        q = {"at": "security", **({"ok": ok} if ok else {}), **({"err": err} if err else {}), **extra}
        return RedirectResponse(f"/notes/settings?{urlencode(q)}#security", status_code=303)

    async def save(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes/settings")
        form = await request.form(max_files=0, max_fields=8, max_part_size=4096)
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return self._back(err="요청이 만료됐습니다. 다시 시도해 주세요.")
        action = str(form.get("action", ""))
        name = user.username
        if action in ("totp_start", "totp_off", "recovery", "passkey_del"):
            if not self.acc.confirm_password(name, str(form.get("password", "")), client_ip(request)):
                return self._back(err="비밀번호가 맞지 않아요.")
        try:
            if action == "totp_start":
                if user.totp:
                    return self._back(err="이미 켜져 있어요.")
                pid, _ = self.acc.totp_setup(name)
                return self._back(totp=pid)
            if action == "totp_enable":
                pid = str(form.get("pid", ""))
                try:
                    codes = self.acc.totp_enable(name, pid, str(form.get("code", "")))
                except ValueError as ex:
                    return self._back(err=str(ex), totp=pid)
                return _codes_page(self.r, request, self.acc.get_user(name), codes, "인증 앱(TOTP)을 켰어요")
            if action == "totp_web":
                on = form.get("on") == "1"
                self.acc.set_totp_web(name, on)
                return self._back(ok="웹 비밀번호 로그인 때도 6자리를 물어요." if on
                                  else "웹은 비밀번호만으로 로그인해요. AI 앱 연결 때는 계속 6자리를 물어요.")
            if action == "totp_off":
                self.acc.totp_disable(name)
                return self._back(ok="TOTP를 껐어요. 복구 코드도 모두 지웠어요.")
            if action == "recovery":
                codes = self.acc.new_recovery_codes(name)
                return _codes_page(self.r, request, user, codes, "복구 코드를 새로 만들었어요")
            if action == "passkey_del":
                if self.acc.passkey_delete(name, str(form.get("id", ""))):
                    return self._back(ok="패스키를 지웠어요. 기기(또는 비밀번호 관리자)에 남은 패스키도 지워 주세요.")
                return self._back(err="이미 지워진 패스키예요.")
        except ValueError as ex:
            return self._back(err=str(ex))
        return self._back(err="알 수 없는 요청이에요.")

    def mount(self, server) -> None:
        server.custom_route("/notes/settings/security", methods=["POST"], include_in_schema=False)(self.save)
