"""알림함 (/alerts)과 웹 푸시 창구(/push/*). 사람만 쓴다(검토자 로그인, 승인·일정과 같은 계정).

- 확인 대기: 넣은 자료의 1차 정리를 훑어보고 '정리'를 누르는 곳(수집 컨테이너의 /collect/check). 누르기 전에는 외부 AI가 못 본다.
- 넣기 처리: 새로 넣기로 넣은 것의 처리 상황(수집 컨테이너의 /collect/status를 불러온다). 취소·다시 시도·목록 지우기.
- 알림함: 알림 서비스가 보낸(또는 조용한 시간에 쌓아 둔) 알림. 지금 알림 / 놓친 알림 / 이전 기록.
  같은 일정의 알림은 한 줄로 접고 "N회"로 보인다. 행마다 완료·1시간 뒤·내일 아침·확인·열기.
- 이 기기에서 알림 받기: 브라우저 푸시 구독을 등록한다(아이폰은 홈 화면에 추가한 웹앱에서만).
- 등록한 기기 목록·해제·시험 알림, 조용한 시간 설정.
- /push/act: 알림에 달린 버튼(안드로이드)이 부른다. 로그인 대신 알림마다 넣은 서명(7일)을 확인한다.
"""

from __future__ import annotations

import hmac
import html
import json
import re
import time
from datetime import datetime
from urllib.parse import quote, urlencode

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from ..core.errors import NoteError
from ..core.vault import Agent
from ..push import PushStore, quiet_window, send_test_message, snooze_until
from .accounts import device_label
from .review import COOKIE, ReviewApp, _csrf

NOW_HOURS = 24  # 이보다 오래된 안 읽은 알림은 '놓친 알림'
STATUS_KO = {"held": "조용한 시간", "held_sent": "조용한 시간", "none": "받을 기기 없음", "failed": "보내기 실패"}


def _code_ko(code: int) -> str:
    """푸시 서버 응답을 사람 말로."""
    if 200 <= code < 300:
        return "전달됨"
    if code in (404, 410):
        return "구독이 끝나 해제함(다시 켜 주세요)"
    if code == 0:
        return "푸시 서버에 연결 못 함"
    if code in (401, 403):
        return f"푸시 서버가 거절({code})"
    return f"실패({code})"


def _when(ts: float, now: float, tz=None) -> str:
    d = datetime.fromtimestamp(ts, tz)
    n = datetime.fromtimestamp(now, tz)
    if d.date() == n.date():
        return d.strftime("%H:%M")
    return f"{d.month}/{d.day} {d.strftime('%H:%M')}"


class AlertsPage:
    def __init__(self, review: ReviewApp, store: PushStore):
        self.r = review
        self.store = store
        self.tz = None  # 화면을 그릴 때 그 공간 볼트의 시간대로 바꾼다
        review.push = store  # 화면 틀이 안 읽은 알림 수를 보인다

    def space(self, user) -> str:
        return user.space or self.r.spaces.default

    # --- 알림함 ---
    def _group(self, rows: list[dict]) -> list[tuple[dict, int]]:
        """같은 일정(일정이 없으면 같은 알림)은 한 줄로. 가장 최근 것을 보인다."""
        seen: dict[str, list] = {}
        out = []
        for a in rows:
            k = a["task"] or f"#{a['id']}"
            if k in seen:
                seen[k][1] += 1
                continue
            seen[k] = [a, 1]
            out.append(seen[k])
        return [(a, n) for a, n in out]

    def _morning(self, task: str) -> str:
        """'내일 아침' 버튼 이름. 업무이고 내일이 쉬는 날이면 다음 근무일의 요일로 쓴다."""
        now = self.vault._now()
        d = snooze_until("tomorrow", now, rest=self.vault.rest_days(task, now.date())).date()
        return "내일 아침" if (d - now.date()).days == 1 else f"{'월화수목금토일'[d.weekday()]}요일 아침"

    def _row(self, a: dict, n: int, csrf: str, now: float, *, unread: bool) -> str:
        st = STATUS_KO.get(a["status"])
        pills = (f'<span class="pill">{n}회</span>' if n > 1 else "") + (f'<span class="pill hold">{st}</span>' if st else "")
        body = html.escape(a["body"]).replace("\n", "<br>")
        hid = f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="id" value="{a["id"]}">'
        btns = ""
        if unread:
            if a["task"]:
                btns += ('<button class="pri" name="action" value="done">완료</button>'
                         '<button class="gh" name="action" value="snooze60">1시간 뒤</button>'
                         '<button class="gh" name="action" value="snooze_tomorrow">'
                         f'{self._morning(a["task"])}</button>')
            btns += '<button class="gh" name="action" value="read">확인</button>'
        btns += '<button class="gh" name="action" value="open">열기</button>'
        return (f'<div class="card alert{" unread" if unread else ""}"><div class="row"><b>{html.escape(a["title"])}</b>'
                f'<span class="pills">{pills}<span class="tiny">{_when(a["created"], now, self.tz)}</span></span></div>'
                f'<div class="sm">{body}</div>'
                f'<form method="post" action="/alerts" class="acts">{hid}{btns}</form></div>')

    def _devices(self, user, csrf: str, now: float) -> str:
        mine = self.store.subs(self.space(user), user.username)
        rows = "".join(
            f'<div class="card dev" data-endpoint="{html.escape(s.endpoint)}"><div class="row"><b>{html.escape(s.label or "기기")}</b>'
            f'<span class="tiny">등록 {_when(s.created, now, self.tz)}'
            + (f" · 마지막 전달 {_when(s.last_ok, now, self.tz)}" if s.last_ok else "") + '</span></div>'
            f'<form method="post" action="/alerts" class="acts"><input type="hidden" name="csrf" value="{csrf}">'
            f'<input type="hidden" name="sub" value="{s.id}"><button class="gh" name="action" value="unsub">해제</button>'
            '</form></div>' for s in mine)
        test = (f'<form method="post" action="/alerts" class="acts"><input type="hidden" name="csrf" value="{csrf}">'
                '<button class="gh" name="action" value="test" data-busy="시험 알림 보내는 중이에요">등록한 기기로 시험 알림</button>'
                '</form><p class="tiny">‘전달됨’인데 휴대폰에 안 뜨면: 휴대폰 설정에서 Chrome(또는 설치한 앱)의 알림이 '
                '켜져 있는지, 방해 금지 모드가 아닌지 확인해 주세요.</p>') if mine else ""
        return (f'<div id="pushbox" class="card" data-csrf="{csrf}" data-key="{self.store.public_key()}">'
                '<div class="row"><b>이 기기</b><span id="pushstate" class="tiny">확인 중…</span></div>'
                '<p id="pushhint" class="sm" hidden></p>'
                '<div class="acts"><button id="pushon" class="pri" hidden>이 기기에서 알림 받기</button>'
                '<button id="pushoff" class="gh" hidden>이 기기 알림 끄기</button></div></div>'
                + (f'<h3 class="sec">등록한 기기 {len(mine)}대</h3>{rows}{test}' if mine else
                   '<p class="sm">아직 알림을 받을 기기가 없어요. 알림은 이 화면(알림함)에만 쌓입니다.</p>'))

    def _quiet(self, user, csrf: str) -> str:
        p = self.store.prefs(self.space(user))
        on = p.get("quiet") == "on"
        a, b = p.get("quiet_start") or "22:00", p.get("quiet_end") or "07:00"
        return (f'<form method="post" action="/alerts" class="card quiet"><input type="hidden" name="csrf" value="{csrf}">'
                f'<label class="row"><span><input type="checkbox" name="quiet" value="on"{" checked" if on else ""}> '
                '<b>조용한 시간</b></span></label>'
                f'<div class="row"><input type="time" name="quiet_start" value="{a}" aria-label="시작"> ~ '
                f'<input type="time" name="quiet_end" value="{b}" aria-label="끝">'
                '<button class="gh" name="action" value="quiet">저장</button></div>'
                '<p class="tiny">이 시간에는 알림을 보내지 않고 알림함에만 쌓아 두었다가, 끝나면 한 번에 묶어 보내요.</p></form>')

    def _logins(self, rows: list[dict], csrf: str, now: float) -> str:
        """안 읽은 로그인 알림(새 기기·새 AI 앱). 맨 위에 보인다."""
        if not rows:
            return ""
        def btns(a: dict) -> str:
            if a["key"].split("|")[1] == "member":  # 관리자에게 온 가입 신청·삭제 예정·서버 멈춤
                return ('<button class="pri" name="action" value="open">열기</button>'
                        '<button class="gh" name="action" value="read">확인</button>')
            return ('<button class="pri" name="action" value="read">내가 했어요</button>'
                    '<button class="gh" name="action" value="notme">내가 아니에요</button>')

        cards = "".join(
            f'<div class="card alert unread"><div class="row"><b>{html.escape(a["title"])}</b>'
            f'<span class="pills"><span class="tiny">{_when(a["created"], now, self.tz)}</span></span></div>'
            f'<div class="sm">{html.escape(a["body"])}</div>'
            f'<form method="post" action="/alerts" class="acts"><input type="hidden" name="csrf" value="{csrf}">'
            f'<input type="hidden" name="id" value="{a["id"]}">{btns(a)}</form></div>' for a in rows)
        return f'<section class="ablk" id="logins"><h2>로그인·관리 알림</h2>{cards}</section>'

    def _not_me(self, user, a: dict, sid: str) -> tuple[str, str]:
        """'내가 아니에요': 그 기기나 AI 앱을 바로 끊고 비밀번호 바꾸기로 보낸다."""
        _, kind, key = a["key"].split("|", 2)
        if kind not in ("dev", "app"):
            return "!로그인 알림이 아니에요.", ""
        acc = self.r.accounts
        if kind == "dev":
            if key == acc.device_key(sid):
                return "!지금 쓰고 있는 이 기기예요. 다른 기기에서 눌러 주세요.", ""
            acc.drop_device(user.username, key)
            self.store.drop_device(user.username, key)
        else:
            acc.drop_app(user.username, key)
        self.store.mark_read(self.space(user), alert_id=a["id"])
        q = urlencode({"at": "security", "pw": "1", "ok": "연결을 끊었어요. 이제 비밀번호를 바꿔 주세요."})
        return "", f"/notes/settings?{q}#security"

    async def index(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/alerts")
        sid = request.cookies.get(COOKIE, "")
        csrf = _csrf(sid)
        space = self.space(user)
        q = request.query_params
        notice = ""
        if request.method == "POST":
            form = await request.form()
            if not self.r._check_csrf(sid, form):
                notice = '<p class="flash err">요청이 만료됐습니다. 다시 시도해 주세요.</p>'
            else:
                # 푸시 발송·볼트 쓰기는 기기마다 최대 20초 걸릴 수 있어 이벤트 루프를 막지 않게 따로 돌린다
                msg, go = await run_in_threadpool(self._act, user, form, sid)
                if go:
                    return RedirectResponse(go, status_code=303)
                if not msg.startswith("!"):
                    return RedirectResponse(f"/alerts?ok={quote(msg)}", status_code=303)
                notice = f'<p class="flash err">{html.escape(msg[1:])}</p>'
        elif q.get("ok"):
            notice = f'<p class="flash">✓ {html.escape(q["ok"][:200])}</p>'

        now = time.time()
        self.vault = self.r.vault_for(user)
        self.tz = self.vault.tz
        every = self.store.alerts(space, username=user.username)
        logins = [a for a in every if a["kind"] == "login" and a["read_at"] is None]
        rows = [a for a in every if a["kind"] != "login"]
        unread = [a for a in rows if a["read_at"] is None]
        fresh = [a for a in unread if a["status"] not in ("held", "held_sent") and now - a["created"] < NOW_HOURS * 3600]
        missed = [a for a in unread if a not in fresh]
        old = [a for a in rows if a["read_at"] is not None][:50]

        def sec(title: str, items: list[dict], *, unread_: bool, empty: str = "") -> str:
            if not items:
                return f'<h3 class="sec">{title}</h3><p class="none">{empty}</p>' if empty else ""
            g = self._group(items)
            return f'<h3 class="sec">{title} {len(items)}건</h3>' + "".join(
                self._row(a, n, csrf, now, unread=unread_) for a, n in g)

        snoozed = self.store.pending_snoozes(space)
        snz = ""
        if snoozed:
            snz = '<h3 class="sec">미뤄 둔 알림</h3>' + "".join(
                f'<div class="card"><div class="row"><b>{html.escape(s["title"])}</b>'
                f'<span class="tiny">{_when(s["until"], now, self.tz)}에 다시</span></div></div>' for s in snoozed)
        readall = (f'<form method="post" action="/alerts"><input type="hidden" name="csrf" value="{csrf}">'
                   '<button class="gh" name="action" value="read_all">모두 확인</button></form>') if unread or logins else ""
        head = (f'<div class="shead"><div class="st"><h1>알림</h1><span class="sum">안 읽은 알림 {len(unread) + len(logins)}건</span>'
                f'</div>{readall}</div>')
        main = (f'<div class="inner alerts">{head}{notice}'
                + self._logins(logins, csrf, now)
                + '<section class="ablk" id="check"><h2>확인 대기<span id="cksum"></span></h2><div id="ckbox"><p class="none">불러오는 중…</p></div></section>'
                + '<section class="ablk" id="masked" hidden><h2>가린 비밀값</h2><div id="mkbox"></div></section>'
                # 수집 컨테이너(/collect)가 그 공간의 처리 상황을 HTML 조각으로 준다
                + '<section class="ablk" id="put"><h2>넣기 처리</h2><div id="cstat"><p class="none">불러오는 중…</p></div></section>'
                + '<section class="ablk"><h2>일정 알림</h2>'
                + sec("지금 알림", fresh, unread_=True, empty="새 알림이 없어요.")
                + sec("놓친 알림", missed, unread_=True) + snz + sec("이전 기록", old, unread_=False) + '</section>'
                + '<section class="ablk"><h2>기기와 설정</h2>'
                + '<details class="lsec asec"' + ("" if self.store.subs(space, user.username) else " open")
                + '><summary>알림 받을 기기</summary>' + self._devices(user, csrf, now) + '</details>'
                + '<details class="lsec asec"><summary>알림 설정</summary>' + self._quiet(user, csrf) + '</details></section>'
                + '</div><div class="busy" id="pushbusy" hidden role="status" aria-live="polite"><div class="bx">'
                '<span class="spin" aria-hidden="true"></span><b class="bt">처리 중이에요</b>'
                '<p class="bm">잠시만 기다려 주세요.</p></div></div>'
                '<script src="/notes/push.js" defer></script><script src="/collect/status.js" defer></script>')
        return self.r.ui(request, user, "알림", main, tab="alerts")

    def _act(self, user, form, sid: str = "") -> tuple[str, str]:
        space = self.space(user)
        action = str(form.get("action", ""))
        if action == "read_all":
            n = self.store.mark_read(space, username=user.username)
            return f"{n}건 확인", ""
        if action == "quiet":
            vals = {"quiet": "on" if form.get("quiet") == "on" else "off"}
            for k in ("quiet_start", "quiet_end"):
                v = str(form.get(k, ""))
                if not re.fullmatch(r"\d{2}:\d{2}", v):
                    return "!시각은 HH:MM 형식입니다.", ""
                vals[k] = v
            self.store.set_prefs(space, vals)
            w = quiet_window(vals)
            return ("조용한 시간 " + (f"{vals['quiet_start']}~{vals['quiet_end']}" if w else "끔")), ""
        if action == "unsub":
            try:
                n = self.store.unsubscribe(int(str(form.get("sub", "0"))), username=user.username)
            except ValueError:
                n = 0
            return ("기기 해제" if n else "!이미 해제된 기기입니다."), ""
        if action == "test":
            r = send_test_message(self.store, space, user.username)
            each = ", ".join(f"{label}: {_code_ko(code)}" for label, code in r.details)
            if not r.ok:
                return f"!시험 알림을 보내지 못했습니다 — {each or '등록한 기기 없음'}", ""
            return f"시험 알림을 보냈습니다 — {each}", ""
        try:
            aid = int(str(form.get("id", "")))
        except ValueError:
            return "!알 수 없는 알림입니다.", ""
        a = next((x for x in self.store.alerts(space, 500, user.username) if x["id"] == aid), None)
        if a is None:
            return "!지난 알림입니다.", ""
        if action == "notme" and a["kind"] == "login":
            return self._not_me(user, a, sid)
        if action == "read":
            self.store.mark_read(space, task=a["task"]) if a["task"] else self.store.mark_read(space, alert_id=aid)
            return "확인", ""
        if action == "open":
            self.store.mark_read(space, task=a["task"]) if a["task"] else self.store.mark_read(space, alert_id=aid)
            url = a["url"] if a["url"].startswith("/") and not a["url"].startswith("//") else "/schedule"
            return "", url
        if not a["task"]:
            return "!일정 알림이 아닙니다.", ""
        return task_action(self.r.vault_for(user), self.store, space, user.username, a["task"], action), ""

    # --- 푸시 창구 ---
    async def key(self, request: Request) -> Response:
        if not self.r._user(request):
            return JSONResponse({"error": "login"}, status_code=401)
        return JSONResponse({"key": self.store.public_key()}, headers={"Cache-Control": "no-store"})

    async def subscribe(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return JSONResponse({"error": "login"}, status_code=401)
        sid = request.cookies.get(COOKIE, "")
        if not hmac.compare_digest(request.headers.get("X-CSRF", ""), _csrf(sid)):
            return JSONResponse({"error": "csrf"}, status_code=403)
        try:
            data = json.loads(await request.body())
            sub = data.get("subscription") or {}
            if request.url.path.endswith("/unsubscribe"):
                n = self.store.unsubscribe(endpoint=str(sub.get("endpoint") or data.get("endpoint") or ""))
                return JSONResponse({"ok": True, "removed": n})
            sid_ = self.store.subscribe(self.space(user), user.username, sub,
                                        device_label(request.headers.get("user-agent", "")),
                                        device=self.r.accounts.device_key(sid))
        except (ValueError, AttributeError) as e:
            return JSONResponse({"error": str(e) or "bad"}, status_code=400)
        return JSONResponse({"ok": True, "id": sid_})

    async def act(self, request: Request) -> Response:
        """알림 버튼(완료·1시간 뒤). 로그인 쿠키 없이 알림에 든 서명으로만 한다."""
        try:
            data = json.loads(await request.body())
        except ValueError:
            return JSONResponse({"error": "bad"}, status_code=400)
        tok = self.store.verify(str(data.get("token", "")))
        action = {"done": "done", "later": "snooze60", "tomorrow": "snooze_tomorrow"}.get(str(data.get("action")))
        if not tok or not action:
            return JSONResponse({"error": "token"}, status_code=403)
        user = self.r.accounts.get_user(str(tok.get("u", "")))
        if not user or user.disabled or not user.reviewer or self.space(user) != tok.get("s"):
            return JSONResponse({"error": "user"}, status_code=403)
        msg = task_action(self.r.vault_for(user), self.store, tok["s"], user.username, str(tok.get("p", "")), action)
        return JSONResponse({"ok": not msg.startswith("!"), "message": msg.lstrip("!")},
                            status_code=200 if not msg.startswith("!") else 400)

    def mount(self, server) -> None:
        server.custom_route("/alerts", methods=["GET", "POST"], include_in_schema=False)(self.index)
        server.custom_route("/push/key", methods=["GET"], include_in_schema=False)(self.key)
        server.custom_route("/push/subscribe", methods=["POST"], include_in_schema=False)(self.subscribe)
        server.custom_route("/push/unsubscribe", methods=["POST"], include_in_schema=False)(self.subscribe)
        server.custom_route("/push/act", methods=["POST"], include_in_schema=False)(self.act)


def task_action(vault, store: PushStore, space: str, username: str, task: str, action: str) -> str:
    """완료·미루기. 결과 문구('!'로 시작하면 오류)."""
    title = task.rsplit("/", 1)[-1].removesuffix(".md")
    try:
        if action == "done":
            r = vault.update_task(Agent(username, "full"), task=task, state="done", memo="알림에서 완료")
            store.mark_read(space, task=task)
            more = f"다음 회차 {r['next']['title']}" if r.get("next") else r.get("next_failed", "")
            return f"{title}: 완료" + (f". {more}" if more else "")
        if action in ("snooze60", "snooze_tomorrow"):
            vault.locate(task)  # 없는 일정이면 오류
            now = vault._now()
            until = (snooze_until("60", now) if action == "snooze60"
                     else snooze_until("tomorrow", now, rest=vault.rest_days(task, now.date())))
            store.snooze(space, task, title, until)
            return f"{title}: {until.strftime('%m/%d %H:%M')}에 다시 알림"
    except NoteError as e:
        return "!" + e.message
    return "!알 수 없는 동작입니다."

