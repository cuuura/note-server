"""일정 페이지 (/schedule). 사람만 쓴다. 로그인은 승인 화면과 같다(검토자 계정).

보기: 월간(달력 + 업무 진행판), 주간, 일간, 칸반(업무 진행판). 화면 틀은 노트 보기와 같다.
버튼으로 완료·진행 중·보류·할 일로 되돌리기·하루/일주일 미루기를 한다. 칸반은 카드를 끌어 옮길 수도 있다.
바꾼 내용은 일정 노트의 '진행 기록'에 남고, git 커밋 작성자는 로그인한 사람이다.
"""

from __future__ import annotations

import html
from datetime import date, timedelta
from urllib.parse import quote, urlencode

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.errors import NoteError
from ..core.vault import Agent
from .review import COOKIE, ReviewApp, _csrf

STATE_KO = {"todo": "할 일", "doing": "진행 중", "hold": "보류", "done": "끝남"}
ACTIONS = {"done": "완료", "doing": "진행 중", "todo": "할 일로", "hold": "보류",
           "later1": "하루 미룸", "later7": "일주일 미룸"}
VIEWS = {"month": "월간", "week": "주간", "day": "일간", "board": "칸반"}
WD = "월화수목금토일"
MAX_CHIPS = 3


def _d(v: str | None) -> date | None:
    try:
        return date.fromisoformat(v[:10]) if v else None
    except ValueError:
        return None


def _time(v: str | None) -> str:
    return v[11:16] if v and len(v) > 10 else ""


def _md(v: str | None) -> str:
    d = _d(v)
    if not d:
        return ""
    t = _time(v)
    return f"{d.month}/{d.day}({WD[d.weekday()]})" + (f" {t}" if t else "")


def _span(it: dict) -> tuple[date, date] | None:
    """화면에 놓을 날짜 구간(core.schedule.task_span과 같은 규칙)."""
    s, e, due = _d(it.get("date")), _d(it.get("end")), _d(it.get("due"))
    if s:
        return s, max(x for x in (s, e, due) if x)
    return (due, due) if due else None


def _when(it: dict) -> str:
    parts = []
    if it.get("date"):
        parts.append(_md(it["date"]) + (f" ~ {_md(it['end'])}" if it.get("end") else ""))
    if it.get("due"):
        parts.append(f"기한 {_md(it['due'])}")
    return " · ".join(parts)


def _cls(it: dict) -> str:
    return "late" if it.get("overdue") else it["state"]


class SchedulePage:
    def __init__(self, review: ReviewApp):
        self.r = review

    # --- 조각 ---
    def _hidden(self, sid: str, it: dict, back: str) -> str:
        return (f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                f'<input type="hidden" name="path" value="{html.escape(it["path"])}">'
                f'<input type="hidden" name="back" value="{html.escape(back)}">')

    def _actions(self, it: dict, sid: str, back: str, *, compact: bool = False) -> str:
        st = it["state"]
        keys = [a for a in ACTIONS if a != st and not (a == "todo" and st == "todo")]
        if st == "done":
            keys = ["todo"]
        btns = "".join(f'<button class="{"pri" if a == "done" else "gh"}" name="action" value="{a}">{ACTIONS[a]}</button>'
                       for a in keys)
        form = f'<form method="post" action="/schedule" class="acts">{self._hidden(sid, it, back)}{btns}</form>'
        if compact:
            return f'<details class="mv"><summary aria-label="옮기기·미루기">⋯</summary>{form}</details>'
        return form

    def _link(self, it: dict) -> str:
        return f'/notes/view?path={quote(it["path"])}'

    def _chip(self, it: dict) -> str:
        t = _time(it.get("date")) or _time(it.get("due"))
        return (f'<a class="ev {_cls(it)}" href="{self._link(it)}" title="{html.escape(it["title"])}">'
                + (f"<i>{t}</i>" if t else "") + f'{html.escape(it["title"])}</a>')

    def _meta(self, it: dict) -> str:
        bits = [_when(it), it.get("owner") and f"담당 {it['owner']}", it.get("customer"), it.get("project")]
        return html.escape(" · ".join(x for x in bits if x))

    def _row(self, it: dict, sid: str, back: str) -> str:
        late = '<span class="pill late">기한 지남</span>' if it.get("overdue") else ""
        return (f'<div class="card task {_cls(it)}"><div class="row"><a href="{self._link(it)}"><b>'
                f'{html.escape(it["title"])}</b></a><span class="pills">{late}'
                f'<span class="pill st-{it["state"]}">{STATE_KO.get(it["state"], it["state"])}</span></span></div>'
                f'<div class="tiny">{self._meta(it)}</div>{self._actions(it, sid, back)}</div>')

    def _kcard(self, it: dict, sid: str, back: str) -> str:
        late = '<span class="pill late">기한 지남</span>' if it.get("overdue") else ""
        return (f'<div class="kcard {_cls(it)}" draggable="true" data-path="{html.escape(it["path"])}">'
                f'<div class="row"><a href="{self._link(it)}">{html.escape(it["title"])}</a>'
                f'{self._actions(it, sid, back, compact=True)}</div>'
                f'<div class="tiny">{late}{self._meta(it)}</div></div>')

    def _board(self, vault, today: date, sid: str, back: str) -> str:
        data = vault.schedule(start=(today - timedelta(days=365)).isoformat(),
                              end=(today + timedelta(days=365)).isoformat(), include_done=True)
        seen, items = set(), []
        for it in [*data.get("overdue", []), *data["items"]]:
            if it["path"] not in seen:
                seen.add(it["path"])
                items.append(it)
        lanes = {k: [] for k in STATE_KO}
        for it in items:
            if it["state"] == "done":
                sp = _span(it)
                if not sp or sp[1] < today - timedelta(days=7):
                    continue
            lanes.setdefault(it["state"], []).append(it)
        out = []
        for k, label in STATE_KO.items():
            cards = "".join(self._kcard(i, sid, back) for i in lanes[k][:60]) or '<p class="none">비어 있어요</p>'
            more = f'<p class="none">외 {len(lanes[k]) - 60}건</p>' if len(lanes[k]) > 60 else ""
            head = label + (" (최근 7일)" if k == "done" else "")
            out.append(f'<section class="lane l-{k}" data-state="{k}"><h3>{head}<span class="n">{len(lanes[k])}</span></h3>'
                       f'{cards}{more}</section>')
        drop = (f'<form method="post" action="/schedule" id="kdrop" hidden><input type="hidden" name="csrf" '
                f'value="{_csrf(sid)}"><input type="hidden" name="path"><input type="hidden" name="action">'
                f'<input type="hidden" name="back" value="{html.escape(back)}"></form>')
        return f'<div class="board">{"".join(out)}</div>{drop}'

    def _month(self, vault, anchor: date, today: date) -> str:
        first = anchor.replace(day=1)
        nxt = (first + timedelta(days=32)).replace(day=1)
        lo = first - timedelta(days=first.weekday())
        hi = nxt - timedelta(days=1)
        hi += timedelta(days=6 - hi.weekday())
        data = vault.schedule(start=lo.isoformat(), end=hi.isoformat(), include_done=True)
        by_day: dict[date, list] = {}
        for it in data["items"]:
            sp = _span(it)
            if not sp:
                continue
            d = max(sp[0], lo)
            while d <= min(sp[1], hi):
                by_day.setdefault(d, []).append(it)
                d += timedelta(days=1)
        cells, d = [], lo
        while d <= hi:
            evs = sorted(by_day.get(d, []), key=lambda i: (i["state"] == "done", _time(i.get("date")) or "99"))
            chips = "".join(self._chip(i) for i in evs[:MAX_CHIPS])
            if len(evs) > MAX_CHIPS:
                chips += f'<a class="more" href="/schedule?view=day&amp;d={d}">+{len(evs) - MAX_CHIPS}</a>'
            dots = "".join(f'<i class="dot {_cls(i)}"></i>' for i in evs[:4])
            cls = " ".join(x for x in ("out" if d.month != first.month else "", "today" if d == today else "",
                                        "sun" if d.weekday() == 6 else "", "sat" if d.weekday() == 5 else "") if x)
            num = f'<span class="tn">{d.day}</span>' if d == today else str(d.day)
            cells.append(f'<div class="cell {cls}"><a class="dn" href="/schedule?view=day&amp;d={d}">{num}</a>'
                         f'<div class="evs">{chips}</div><div class="dots">{dots}</div></div>')
            d += timedelta(days=1)
        head = "".join(f'<div class="wh{" sun" if i == 6 else " sat" if i == 5 else ""}">{w}</div>'
                       for i, w in enumerate(WD))
        # 휴대폰에선 칸이 좁아 아래에 이번 달 일정 목록을 같이 보여 준다
        agenda = []
        for day in sorted(k for k in by_day if k.month == first.month):
            rows = "".join(f'<li><a href="{self._link(i)}" class="{_cls(i)}">'
                           + (f"<i>{_time(i.get('date')) or _time(i.get('due'))}</i>" if _time(i.get("date")) or _time(i.get("due")) else "")
                           + f'{html.escape(i["title"])}</a></li>' for i in by_day[day])
            agenda.append(f'<div class="ag{" today" if day == today else ""}"><a class="agd" href="/schedule?view=day&amp;d={day}">'
                          f'{day.day}<small>{WD[day.weekday()]}</small></a><ul>{rows}</ul></div>')
        ag = f'<div class="agenda">{"".join(agenda) or "<p class=none>이번 달 일정이 없어요</p>"}</div>'
        return f'<div class="month">{head}{"".join(cells)}</div>{ag}'

    def _week(self, vault, anchor: date, today: date, sid: str, back: str) -> str:
        mon = anchor - timedelta(days=anchor.weekday())
        data = vault.schedule(start=mon.isoformat(), end=(mon + timedelta(days=6)).isoformat(), include_done=True)
        cols = []
        for i in range(7):
            d = mon + timedelta(days=i)
            evs = [it for it in data["items"] if (sp := _span(it)) and sp[0] <= d <= sp[1]]
            evs.sort(key=lambda it: (it["state"] == "done", _time(it.get("date")) or _time(it.get("due")) or "99"))
            cards = "".join(
                f'<a class="wcard {_cls(it)}" href="{self._link(it)}">'
                + (f'<i>{_time(it.get("date")) or _time(it.get("due"))}</i>' if _time(it.get("date")) or _time(it.get("due")) else "")
                + f'<b>{html.escape(it["title"])}</b><small>{STATE_KO.get(it["state"], "")}'
                + (" · 기한 지남" if it.get("overdue") else "") + "</small></a>"
                for it in evs) or '<p class="none">—</p>'
            cls = " ".join(x for x in ("today" if d == today else "", "sun" if i == 6 else "", "sat" if i == 5 else "") if x)
            cols.append(f'<section class="wcol {cls}"><a class="wd" href="/schedule?view=day&amp;d={d}">'
                        f'<small>{WD[i]}</small><b>{d.day}</b></a>{cards}</section>')
        return f'<div class="week">{"".join(cols)}</div>'

    def _day(self, vault, anchor: date, today: date, sid: str, back: str) -> str:
        data = vault.schedule(start=anchor.isoformat(), end=anchor.isoformat(), include_done=True)
        items = sorted(data["items"], key=lambda it: (it["state"] == "done",
                                                       _time(it.get("date")) or _time(it.get("due")) or "99"))
        rows = "".join(self._row(i, sid, back) for i in items) or '<p class="none">이 날 일정이 없어요.</p>'
        return f'<div class="inner">{rows}</div>'

    # --- 화면 ---
    async def index(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/schedule")
        sid = request.cookies.get(COOKIE, "")
        q = request.query_params
        notice = ""
        if request.method == "POST":
            form = await request.form()
            back = self._back(str(form.get("back", "")))
            if not self.r._check_csrf(sid, form):
                notice = '<p class="flash err">요청이 만료됐습니다. 다시 시도해 주세요.</p>'
            else:
                msg = self._act(user, str(form.get("path", "")), str(form.get("action", "")))
                if not msg.startswith("!"):
                    sep = "&" if "?" in back else "?"
                    return RedirectResponse(f"{back}{sep}ok={quote(msg)}", status_code=303)
                notice = f'<p class="flash err">{html.escape(msg[1:])}</p>'
        elif q.get("ok"):
            notice = f'<p class="flash">✓ {html.escape(q["ok"][:200])}</p>'

        vault = self.r.vault_for(user)
        vault.maybe_sync()
        today = vault._now().date()
        view = q.get("view") if q.get("view") in VIEWS else "month"
        anchor = _d(q.get("d")) or today
        anchor = min(max(anchor, date(1, 2, 1)), date(9999, 11, 30))
        back = "/schedule?" + urlencode({"view": view, "d": anchor.isoformat()})

        if view == "month":
            title = f"{anchor.year}년 {anchor.month}월"
            prev = (anchor.replace(day=1) - timedelta(days=1)).replace(day=1)
            nxt = (anchor.replace(day=1) + timedelta(days=32)).replace(day=1)
        elif view == "week":
            mon = anchor - timedelta(days=anchor.weekday())
            sun = mon + timedelta(days=6)
            title = f"{mon.month}월 {mon.day}일 – {'' if sun.month == mon.month else f'{sun.month}월 '}{sun.day}일"
            prev, nxt = anchor - timedelta(days=7), anchor + timedelta(days=7)
        elif view == "day":
            title = f"{anchor.month}월 {anchor.day}일 ({WD[anchor.weekday()]})"
            prev, nxt = anchor - timedelta(days=1), anchor + timedelta(days=1)
        else:
            title, prev, nxt = "업무 진행판", None, None

        late = vault.schedule(range="overdue")["items"]
        open_n = len(vault.schedule(start=(today - timedelta(days=365)).isoformat(),
                                    end=(today + timedelta(days=365)).isoformat())["items"])

        seg = "".join(f'<a class="{"on" if k == view else ""}" href="/schedule?view={k}&amp;d={anchor}">{v}</a>'
                      for k, v in VIEWS.items())
        nav = ""
        if prev:
            nav = (f'<div class="pager"><a class="ib" aria-label="이전" href="/schedule?view={view}&amp;d={prev}">‹</a>'
                   f'<a class="ib" aria-label="다음" href="/schedule?view={view}&amp;d={nxt}">›</a>'
                   f'<a class="today-btn" href="/schedule?view={view}">오늘</a></div>')
        head = (f'<div class="shead"><div class="st"><h1>{title}</h1><span class="sum">미완료 {open_n}건'
                + (f' · <b class="lt">기한 지남 {len(late)}건</b>' if late else "") + f'</span></div>{nav}'
                f'<div class="seg">{seg}</div></div>')
        lateblk = ""
        if late and view in ("month", "week", "day"):
            rows = "".join(self._row(i, sid, back) for i in late[:20])
            lateblk = (f'<details class="lateblk"{" open" if view == "day" else ""}><summary>기한 지남 {len(late)}건</summary>'
                       f'<div class="inner">{rows}</div></details>')
        if view == "month":
            body = (self._month(vault, anchor, today)
                    + '<h2 class="sec board-h">업무 진행판</h2>' + self._board(vault, today, sid, back))
        elif view == "week":
            body = self._week(vault, anchor, today, sid, back)
        elif view == "day":
            body = self._day(vault, anchor, today, sid, back)
        else:
            body = self._board(vault, today, sid, back)
        main = (f'<div class="sched v-{view}">{head}{notice}{lateblk}{body}'
                '<p class="foot">일정 추가와 다른 변경은 에이전트에게 말해 주세요. 칸반은 카드를 끌거나 ⋯ 버튼으로 옮겨요.</p>'
                '</div><script src="/notes/viewer.js" defer></script>')
        return self.r.ui(request, user, "일정", main, tab="schedule")

    @staticmethod
    def _back(v: str) -> str:
        """돌아갈 주소. 이 페이지 안의 보기만 허용한다."""
        if not v.startswith("/schedule?"):
            return "/schedule"
        from urllib.parse import parse_qs
        p = parse_qs(v.split("?", 1)[1])
        view = (p.get("view") or ["month"])[0]
        d = _d((p.get("d") or [""])[0])
        qs = {"view": view if view in VIEWS else "month"}
        if d:
            qs["d"] = d.isoformat()
        return "/schedule?" + urlencode(qs)

    def _act(self, user, path: str, action: str) -> str:
        who = Agent(user.username, "full")
        vault = self.r.vault_for(user)
        try:
            if action in ("done", "doing", "todo", "hold"):
                r = vault.update_task(who, task=path, state=action, memo="일정 페이지에서")
            elif action in ("later1", "later7"):
                days = 1 if action == "later1" else 7
                r = vault.postpone_task(who, task=path, days=days, memo=f"일정 페이지에서 {days}일 미룸")
            else:
                return "!알 수 없는 동작입니다."
        except NoteError as e:
            return "!" + e.message
        title = r["path"].rsplit("/", 1)[-1].removesuffix(".md")
        return f"{title}: {ACTIONS[action]}"

    def mount(self, server) -> None:
        server.custom_route("/schedule", methods=["GET", "POST"], include_in_schema=False)(self.index)
