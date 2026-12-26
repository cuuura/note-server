"""웹 로그인 마무리(창구·수집 공통)와 새 기기·새 AI 앱 알림.

처음 보는 기기에서 로그인하거나 새 AI 앱이 연결되면 본인의 알림함에 남기고, 등록한 기기로 푸시를 보낸다.
알림의 key는 `아이디|dev|기기 열쇠` 또는 `아이디|app|client_id`. 같은 공간의 다른 회원에게는 보이지 않는다.
"""

from __future__ import annotations

import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from .accounts import DEVICE_COOKIE, SESSION_TTL, Accounts, User, device_label, set_device_cookie


def open_session(r, request, accounts: Accounts, user: User, *, cookie: str, secure: bool, alerts: "LoginAlerts | None"):
    """세션 쿠키와 아는 기기 쿠키를 준다. 다른 기기를 쓰던 회원이 처음 보는 기기로 들어오면 알린다."""
    label = device_label(request.headers.get("user-agent", ""))
    fresh = (accounts.has_devices(user.username)
             and not accounts.knows_device(user.username, request.cookies.get(DEVICE_COOKIE, "")))
    dev = set_device_cookie(r, accounts, request, user.username, secure)
    sid = accounts.new_session(user.username, label=label, device=dev)
    r.set_cookie(cookie, sid, max_age=SESSION_TTL, path="/", httponly=True, secure=secure, samesite="lax")
    if fresh and alerts:
        alerts.device(user, accounts.device_key(sid), label)
    return r


class LoginAlerts:
    def __init__(self, push, default_space: str, tz: str):
        self.push, self.default_space, self.tz = push, default_space, ZoneInfo(tz)

    def device(self, user: User, key: str, label: str) -> None:
        self._send(user, f"{user.username}|dev|{key}", "새 기기에서 로그인했어요", label)

    def app(self, user: User, client_id: str, name: str) -> None:
        self._send(user, f"{user.username}|app|{client_id}", "새 AI 앱이 연결됐어요", name)

    def _send(self, user: User, key: str, title: str, what: str) -> None:
        now = datetime.now(self.tz)
        body = (f"{what}, {now.month}월 {now.day}일 {now:%H:%M}. "
                "본인이 아니면 바로 끊고 비밀번호를 바꿔 주세요.")
        space = user.space or self.default_space
        try:
            subs = self.push.subs(space, user.username)
            self.push.record(space, key=key, kind="login", title=title, body=body, url="/alerts",
                             status="sent" if subs else "none")
        except Exception as e:  # noqa: BLE001 - 알림을 못 남겨도 로그인은 되어야 한다
            print(f"[로그인 알림] 남기지 못함: {type(e).__name__}", flush=True)
            return
        if subs:  # 푸시 서버가 느려도 로그인이 기다리지 않게 따로 보낸다. 안전 알림이라 조용한 시간에도 보낸다
            msg = {"title": title, "body": body, "url": "/alerts", "tag": f"login-{key[-16:]}"}
            threading.Thread(target=self.push.broadcast, args=(space, msg),
                             kwargs={"urgency": "high", "only": subs}, daemon=True).start()
