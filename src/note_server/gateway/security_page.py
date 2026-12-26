"""설정 › 로그인 보안: TOTP(인증 앱)와 패스키 관리.

비밀번호는 본인이 바꾼다. 로그인한 기기와 연결된 AI 앱은 아래 칸(connections_box)에서 하나씩 끊는다.
바꾸는 일(TOTP 켜기·끄기, 복구 코드 새로 받기, 패스키 추가·지우기, 비밀 노트 열 때 인증)은 지금 비밀번호를 한 번 더 확인한다.
웹 비밀번호 로그인 때 TOTP를 물을지만 비밀번호 없이 바꾼다(더 안전한 쪽으로 켜는 것과 같은 무게라서).
"""

from __future__ import annotations

import html
import time
from datetime import datetime
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from .accounts import DEVICE_COOKIE, SECRET_MINUTES, User, client_ip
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
.sec .cks{display:flex;gap:6px 18px;flex-wrap:wrap;width:100%}.sec .ck{display:flex;gap:6px;align-items:center;margin:0;font-size:14px}
.sec .ck input{width:auto;margin:0}.sec .dur{width:100%}.sec .dur select{height:38px;border:1px solid var(--line);border-radius:8px;padding:0 10px;
font:inherit;background:var(--bg);color:inherit}.sec form:not(:has(.ck input:checked)) .dur{display:none}
.sec .ck small{color:var(--mut)}
.sec .pwf{display:grid;gap:4px;max-width:380px;margin-top:12px}.sec .pwf label{font-size:14px;margin-top:8px}
.sec .pwf label small{color:var(--mut)}.sec .pwf input[type=password]{width:100%;height:40px;box-sizing:border-box;border:1px solid var(--line);
border-radius:8px;padding:0 12px;background:var(--bg);color:inherit;font:inherit}.sec .pwf p{margin:8px 0}.sec .pwf .pri{justify-self:start}
.sec .cn li{padding:11px 0;flex-wrap:nowrap}.sec .cn li>span{min-width:0;overflow-wrap:anywhere}.sec .cn small{margin-top:2px}
.sec .cn form{flex:none;margin:0}.sec .cnall{border-top:1px solid var(--line);padding-top:14px;margin:6px 0 0}
.sec details{margin-top:6px}.sec details summary{cursor:pointer;color:var(--mut);font-size:14px}
</style>"""


def _day(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "없음"


def _ago(ts: float, now: float, tz) -> str:
    """마지막으로 쓴 때."""
    if not ts:
        return ""
    if now - ts < 300:
        return "방금 사용"
    if now - ts < 3600:
        return f"{int((now - ts) // 60)}분 전 사용"
    d, n = datetime.fromtimestamp(ts, tz), datetime.fromtimestamp(now, tz)
    return f"오늘 {d:%H:%M} 사용" if d.date() == n.date() else f"{d.month}월 {d.day}일 사용"


def _at(ts: float, tz, what: str, clock: bool = True) -> str:
    if not ts:
        return ""
    d = datetime.fromtimestamp(ts, tz)
    return f"{d.month}월 {d.day}일" + (f" {d:%H:%M}" if clock else "") + f" {what}"


GRADE_KO = {"read": "읽기", "draft": "초안 쓰기", "full": "전체"}


def connections_box(review, request: Request, user: User, notice: str = "") -> str:
    """로그인한 기기와 연결된 AI 앱. 하나씩 또는 한 번에 끊는다."""
    acc, sid, now = review.accounts, request.cookies.get(COOKIE, ""), time.time()
    tz, here, e = review.vault_for(user).tz, acc.device_key(sid), html.escape
    csrf = f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'

    def row(name: str, info: list[str], action: str, key: str, mine: bool = False) -> str:
        cut = "" if mine else (
            f'<form method="post" action="/notes/settings/security">{csrf}<input type="hidden" name="action" value="{action}">'
            f'<input type="hidden" name="id" value="{e(key)}"><button class="gh" aria-label="{e(name)} 끊기">끊기</button></form>')
        return (f'<li><span><b>{e(name)}</b>{" <span class=\'st on\'>지금 이 기기</span>" if mine else ""}'
                f'<small>{" · ".join(x for x in info if x)}</small></span>{cut}</li>')

    devs, apps = acc.devices(user.username), acc.apps(user.username)
    devs.sort(key=lambda d: d["key"] != here)
    drows = "".join(row(d["label"] or "이름 모를 기기",
                        ["지금 사용 중" if d["key"] == here else _ago(d["last"], now, tz),
                         _at(d["created"], tz, "로그인") or "예전에 로그인"], "device_drop", d["key"], d["key"] == here)
                    for d in devs)
    arows = "".join(row(a["name"], [_ago(a["last"], now, tz), _at(a["created"], tz, "연결", clock=False),
                                    GRADE_KO.get(user.mcp_grade, user.mcp_grade)], "app_drop", a["id"]) for a in apps)
    cut_all = (f'<form method="post" action="/notes/settings/security" class="cnall">{csrf}'
               '<input type="hidden" name="action" value="drop_others"><button class="gh">이 기기만 남기고 모두 끊기</button>'
               '</form>') if len(devs) + len(apps) > 1 else ""
    return (f'<section class="setbox sec" id="connections"><h2>로그인한 기기와 AI 앱</h2>{notice}'
            f'<h3>기기 {len(devs)}대</h3><ul class="pk cn">{drows}</ul><h3>AI 앱 {len(apps)}개</h3>'
            + (f'<ul class="pk cn">{arows}</ul>' if arows else '<p class="tiny">연결된 앱이 없어요.</p>') + cut_all + '</section>')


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

    # --- 비밀번호 ---
    pw = ('<h3>비밀번호</h3>'
          + (f'<p class="tiny">마지막으로 바꾼 날 {_day(user.pw_changed)}</p>' if user.pw_changed else "")
          + f'<details{" open" if request.query_params.get("pw") else ""}><summary>비밀번호 바꾸기</summary>'
          f'<form method="post" action="/notes/settings/security" class="pwf">{csrf}<input type="hidden" name="action" value="password">'
          f'<input type="text" name="username" value="{e(user.username)}" autocomplete="username" hidden>{_pw("cp")}'
          '<label for="np1">새 비밀번호 <small>12자 이상</small></label>'
          '<input id="np1" name="new" type="password" autocomplete="new-password" minlength="12" required>'
          '<label for="np2">새 비밀번호 다시</label>'
          '<input id="np2" name="new2" type="password" autocomplete="new-password" minlength="12" required>'
          '<p class="tiny">바꾸면 이 기기만 남고, 다른 기기와 AI 앱은 새 비밀번호로 다시 연결해야 해요.</p>'
          '<button class="pri">비밀번호 바꾸기</button></form></details>')

    # --- TOTP ---
    setup = request.query_params.get("totp", "")
    secret = acc.totp_setup_secret(user.username, setup) if setup and not user.totp else None
    if secret:
        uri = otpauth_uri(secret, user.username)
        totp = (f'<h3>인증 앱(TOTP) <span class="st">설정 중</span></h3>'
                '<p class="tiny">인증 앱으로 QR을 찍고 6자리를 넣어 주세요.</p>'
                f'<div class="qrw">{qr_svg(uri)}<div><p class="tiny">직접 입력 키</p><code class="key">{e(group(secret))}</code>'
                '</div></div>'
                + form("totp_enable", f'<input type="hidden" name="pid" value="{e(setup)}">'
                       '<label for="tc">6자리 코드</label><input id="tc" name="code" inputmode="numeric" '
                       'autocomplete="one-time-code" maxlength="6" required autofocus>', "확인하고 켜기")
                + '<p class="tiny"><a href="/notes/settings?at=security#security">그만두기</a></p>')
    elif user.totp:
        left = acc.recovery_left(user.username)
        totp = ('<h3>인증 앱(TOTP) <span class="st on">✓ 활성화됨</span></h3>'
                + form("totp_web", f'<input type="hidden" name="on" value="{0 if user.totp_web else 1}">'
                       f'<span>웹 로그인에도 묻기 <b>{"켬" if user.totp_web else "끔"}</b></span>',
                       "끄기" if user.totp_web else "켜기", "gh")
                + f'<p class="tiny">AI 앱 연결 때는 항상 물어요 · 복구 코드 {left}개 남음</p>'
                + '<details><summary>복구 코드 새로 받기 · TOTP 끄기</summary>'
                + form("recovery", _pw("rp"), "복구 코드 새로 받기", "gh")
                + form("totp_off", _pw("op"), "TOTP 끄기", "gh") + "</details>")
    else:
        totp = ('<h3>인증 앱(TOTP) <span class="st">꺼짐</span></h3>'
                '<p class="tiny">비밀번호 다음에 인증 앱 6자리를 한 번 더 넣어요.</p>'
                + form("totp_start", _pw("sp"), "TOTP 켜기"))

    # --- 패스키 ---
    rows = "".join(
        f'<li><span><b>{e(p["name"])}</b><small>추가 {_day(p["created"])} · 사용 {_day(p["last_used"])}</small></span>'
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
        add = '<p class="tiny">https 공개 주소에서만 쓸 수 있어요.</p>'
    pk = ('<h3>패스키</h3><p class="tiny">지문·얼굴·PIN만으로 웹에 로그인해요.</p>'
          + (f'<ul class="pk">{rows}</ul>' if rows else '<p class="tiny">아직 없어요.</p>') + add)
    # --- 비밀 노트 열 때 인증 ---
    picked = user.secret_lock.split(",") if user.secret_lock else []
    ready = {"password": "", "totp": "" if user.totp else "TOTP를 먼저 켜 주세요",
             "passkey": "" if rows and origin else "패스키를 먼저 추가해 주세요"}
    boxes = "".join(
        f'<label class="ck"><input type="checkbox" name="m" value="{m}"{" checked" if m in picked and not why else ""}'
        f'{" disabled" if why else ""}> {name}{f" <small>{why}</small>" if why else ""}</label>'
        for m, name in (("password", "비밀번호"), ("totp", "인증 앱(TOTP)"), ("passkey", "패스키")) for why in (ready[m],))
    times = "".join(f'<option value="{n}"{" selected" if n == user.secret_minutes else ""}>{t}</option>'
                    for n, t in SECRET_MINUTES.items())
    lock = (f'<h3>비밀 노트 열 때 인증 <span class="st{" on" if picked else ""}">{"✓ 켜짐" if picked else "꺼짐"}</span></h3>'
            '<p class="tiny">고른 방법 중 하나로 인증해야 열려요. 모두 빼면 꺼져요.</p>'
            + form("secret_lock", f'<div class="cks">{boxes}</div><div class="dur"><label for="lm">인증 유지 시간</label>'
                   f'<select id="lm" name="minutes">{times}</select></div>{_pw("lp")}', "저장"))
    return f'<section class="setbox sec" id="security"><h2>로그인 보안</h2>{CSS}{notice}{pw}{totp}{pk}{lock}</section>'


def _codes_page(review, request: Request, user: User, codes: list[str], title: str) -> Response:
    items = "".join(f"<span>{html.escape(c)}</span>" for c in codes)
    main = (f'<div class="inner"><div class="phead"><h1 class="title">{html.escape(title)}</h1></div>'
            f'<section class="setbox sec">{CSS}<h2>복구 코드</h2>'
            '<p class="lead">휴대폰 분실 때 6자리 대신 한 번씩 써요. <b>다시 볼 수 없으니</b> 적어 두세요.</p>'
            f'<div class="codes">{items}</div>'
            '<p><a class="pri btn" href="/notes/settings?at=security#security">적어 두었어요</a></p></section></div>')
    return review.ui(request, user, title, main, tab="settings")


class SecurityPage:
    def __init__(self, review):
        self.r = review
        self.acc = review.accounts

    def _back(self, ok: str = "", err: str = "", **extra: str) -> RedirectResponse:
        q = {"at": "security", **({"ok": ok} if ok else {}), **({"err": err} if err else {}), **extra}
        return RedirectResponse(f"/notes/settings?{urlencode(q)}#{q['at']}", status_code=303)

    def _drop(self, request: Request, name: str, action: str, key: str) -> Response:
        """기기·AI 앱 끊기. 더 안전해지는 쪽이라 비밀번호를 묻지 않는다."""
        sid = request.cookies.get(COOKIE, "")
        here, push = self.acc.device_key(sid), self.r.push
        if action == "app_drop":
            ok = self.acc.drop_app(name, key)
            return self._back(at="connections", **({"ok": "AI 앱 연결을 끊었어요."} if ok else {"err": "이미 끊긴 앱이에요."}))
        if action == "device_drop":
            if key == here:
                return self._back(at="connections", err="지금 쓰는 기기는 로그아웃으로 끊어 주세요.")
            ok = self.acc.drop_device(name, key)
            if push:
                push.drop_device(name, key)
            return self._back(at="connections", **({"ok": "기기를 끊었어요. 그 기기로 가던 알림도 꺼졌어요."} if ok
                                                   else {"err": "이미 끊긴 기기예요."}))
        self.acc.revoke_user_tokens(name, keep=(sid, "secret:" + sid, request.cookies.get(DEVICE_COOKIE, "")))
        if push:
            push.keep_device(name, here)
        return self._back(at="connections", ok="이 기기만 남기고 모두 끊었어요. 끊은 기기로 가던 알림도 꺼졌어요.")

    async def save(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes/settings")
        form = await request.form(max_files=0, max_fields=8, max_part_size=4096)
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return self._back(err="요청이 만료됐습니다. 다시 시도해 주세요.")
        action = str(form.get("action", ""))
        name = user.username
        if action in ("device_drop", "app_drop", "drop_others"):
            return self._drop(request, name, action, str(form.get("id", "")))
        if action == "password":
            new = str(form.get("new", ""))
            if new != str(form.get("new2", "")):
                return self._back(err="새 비밀번호 두 개가 달라요.", pw="1")
            if not self.acc.confirm_password(name, str(form.get("password", "")), client_ip(request)):
                return self._back(err="지금 비밀번호가 맞지 않아요.", pw="1")
            try:
                self.acc.change_password(name, new, request.cookies.get(COOKIE, ""), request.cookies.get(DEVICE_COOKIE, ""))
            except ValueError as ex:
                return self._back(err=str(ex), pw="1")
            return self._back(ok="비밀번호를 바꿨어요. 다른 기기와 AI 앱은 새 비밀번호로 다시 연결해 주세요.")
        if action in ("totp_start", "totp_off", "recovery", "passkey_del", "secret_lock"):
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
                return self._back(ok="웹 로그인에도 6자리를 물어요." if on else "웹 로그인에서는 6자리를 묻지 않아요.")
            if action == "totp_off":
                self.acc.totp_disable(name)
                return self._back(ok="TOTP를 껐어요.")
            if action == "recovery":
                codes = self.acc.new_recovery_codes(name)
                return _codes_page(self.r, request, user, codes, "복구 코드를 새로 만들었어요")
            if action == "secret_lock":
                methods = [str(m) for m in form.getlist("m")]
                minutes = str(form.get("minutes", ""))
                self.acc.set_secret_lock(name, methods, int(minutes) if minutes.isdecimal() else None)
                return self._back(ok="이제 비밀 노트를 열 때 인증해요." if self.acc.get_user(name).secret_lock
                                  else "비밀 노트를 열 때 묻지 않아요.")
            if action == "passkey_del":
                if self.acc.passkey_delete(name, str(form.get("id", ""))):
                    return self._back(ok="패스키를 지웠어요.")
                return self._back(err="이미 지워진 패스키예요.")
        except ValueError as ex:
            return self._back(err=str(ex))
        return self._back(err="알 수 없는 요청이에요.")

    def mount(self, server) -> None:
        server.custom_route("/notes/settings/security", methods=["POST"], include_in_schema=False)(self.save)
