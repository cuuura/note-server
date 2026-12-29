"""일정 페이지 (/schedule). 사람만 쓴다. 로그인은 승인 화면과 같다(검토자 계정).

보기: 월간(달력 + 진행판), 주간, 일간, 칸반(진행판). 화면 틀은 노트 보기와 같다.
버튼으로 완료·진행 중·보류·할 일로 되돌리기·하루/일주일 미루기를 한다. 칸반은 카드를 끌어 옮길 수도 있다.
바꾼 내용은 일정 노트의 '진행 기록'에 남고, git 커밋 작성자는 로그인한 사람이다.
"""

from __future__ import annotations

import html
from calendar import monthrange
from datetime import date, timedelta
from urllib.parse import parse_qs, quote, urlencode

from starlette.datastructures import QueryParams
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.areas import PERSONAL, WORK
from ..core.daylist import CONFIRM, DUE, GROUPS, INNER, LASTDAY, LATE, TODAY, group_of
from ..core.errors import NoteError, Problems
from ..core.relate import keep_reasons
from ..core.repeat import rule_ko
from ..core.schema import CUSTOMERS, DUE_BASIS_KO, PRIORITY_KO, PROJECTS, TASK_PRIORITIES
from ..core.schedule_settings import country_name, holiday_map, supported_countries
from ..core.vault import Agent
from .home_list import STATE_KO
from .links import flash_ref, flash_text, next_ref, note_url, ref_q, target
from .review import COOKIE, ReviewApp, _csrf
from .viewer import _json_attr

ACTIONS = {"done": "완료", "doing": "진행 중", "todo": "할 일로", "hold": "보류",
           "later1": "하루 미룸", "later7": "일주일 미룸"}
LATER = {"later1": 1, "later7": 7}  # 미룰 날 수. 업무는 쉬는 날에 걸리면 다음 근무일로 간다
VIEWS = {"month": "월간", "week": "주간", "day": "일간", "board": "칸반"}
PERIODS = {"w1": "1주", "m1": "한 달", "m3": "3달", "all": "전체"}  # 칸반에 앞으로 언제 일정까지 보일지
PERIOD = "m1"
WD = "월화수목금토일"
MAX_CHIPS = 3
KEY = '<span class="key"><i class="k-work"></i>업무<i class="k-me"></i>개인</span>'
LAST_VIEW = "sched_view"  # 마지막으로 본 보기·날짜·필터(쿠키). 노트 화면을 거쳐 편집해도 저장 뒤 여기로 돌아간다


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


def _due(it: dict) -> date | None:
    """기한. 없으면 내부 마감(core.schedule.deadline과 같은 규칙)."""
    return _d(it.get("due")) or _d(it.get("internal_due"))


def _span(it: dict) -> tuple[date, date] | None:
    """화면에 놓을 날짜 구간(core.schedule.task_span과 같은 규칙)."""
    s, e, due = _d(it.get("date")), _d(it.get("end")), _due(it)
    if s:
        return s, max(x for x in (s, e, due) if x)
    return (due, due) if due else None


def _until(period: str, today: date) -> date | None:
    """칸반 기간의 끝 날. '전체'면 None. 다음 달에 같은 날이 없으면 그달 말일."""
    if period == "all":
        return None
    if period == "w1":
        return today + timedelta(days=7)
    y, m = divmod(today.month - 1 + (3 if period == "m3" else 1), 12)
    y, m = today.year + y, m + 1
    return date(y, m, min(today.day, monthrange(y, m)[1]))


def _when(it: dict) -> str:
    parts = []
    if it.get("date"):
        parts.append(_md(it["date"]) + (f" ~ {_md(it['end'])}" if it.get("end") else ""))
    if it.get("due"):
        parts.append(f"기한 {_md(it['due'])}")
    if it.get("internal_due"):
        parts.append(f"내부 마감 {_md(it['internal_due'])}")
    return " · ".join(parts)


def _me(it: dict) -> bool:
    """개인 영역의 일정인가."""
    return (it.get("area") or "").split("/", 1)[0] == PERSONAL


def _cls(it: dict) -> str:
    return ("late" if it.get("overdue") else it["state"]) + (" me" if _me(it) else "")


class _Filtered:
    """보기 함수들이 부르는 vault.schedule에 화면 필터(구분·검색어)를 덧붙인다."""

    def __init__(self, vault, flt: dict):
        self._v, self._f = vault, flt

    def schedule(self, **kw):
        return self._v.schedule(**{**self._f, **kw})

    def __getattr__(self, name):
        return getattr(self._v, name)


def _hol(data: dict) -> dict[date, str]:
    return {date.fromisoformat(h["date"]): h["name"] for h in data.get("holidays") or []}


SETTINGS_URL = "/notes/settings"
_ICO = ('<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{}</svg>')
I_SEARCH = _ICO.format('<circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/>')
I_GEAR = _ICO.format('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1'
                     'a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3'
                     'l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1'
                     'a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9'
                     'a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1'
                     'a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1'
                     'a1.7 1.7 0 0 0-1.5 1z"/>')


NEW_GRAY = "#8a948f"


def settings_forms(vault, sid: str) -> str:
    """회원 설정 화면에 넣는 일정 설정(거주 국가·프로젝트 고르기·업무 구분). 값은 공간(볼트)에 저장돼 모든 기기에 같다."""
    e = html.escape
    csrf = f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
    act = 'method="post" action="/schedule/settings" class="card"'
    cur = vault.sched.country
    opts = '<option value="">공휴일 표시 안 함</option>' + "".join(
        f'<option value="{c}"{" selected" if c == cur else ""}>{e(n)}{"" if n == c else f" ({c})"}</option>'
        for c, n in supported_countries())
    country = (f'<form {act}><h3>거주 국가 (공휴일)</h3>{csrf}'
               f'<div class="row"><select name="country">{opts}</select>'
               '<button class="pri" name="action" value="country">저장</button></div>'
               '<p class="tiny">이 나라의 공휴일·대체공휴일·선거일이 달력에 자동으로 보이고, 에이전트가 날짜를 정할 때도 참고해요. '
               '회원마다 따로 정해요.</p></form>')
    dice = '<button type="button" class="gh cdice" hidden title="다른 추천 색" aria-label="다른 추천 색">🎲</button>'
    rows = "".join(
        f'<div class="crow"><input type="hidden" name="old" value="{e(c["name"])}">'
        f'<input name="name" value="{e(c["name"])}" maxlength="30" aria-label="이름">'
        f'<input type="color" name="color" value="{e(c.get("color") or "#8a948f")}" aria-label="색">{dice}'
        f'<label class="chk"><input type="checkbox" name="del" value="{e(c["name"])}"> 빼기</label></div>'
        for c in vault.sched.categories())
    # 새 줄: 색은 회색으로 두면 저장할 때 서버가 추천 색을 넣는다(JS가 꺼진 경우). JS가 있으면 이름을 쓰는 대로 추천 색이 들어간다.
    rows += ('<div class="crow" data-auto="1"><input type="hidden" name="old" value="">'
             '<input name="name" value="" maxlength="30" placeholder="새 구분 이름">'
             f'<input type="color" name="color" value="{NEW_GRAY}" aria-label="색">{dice}</div>')
    cats = (f'<form {act} data-cats><h3>업무 구분</h3>{csrf}<div class="crows">{rows}</div>'
            '<div class="row"><button type="button" class="gh cadd" hidden>+ 구분 추가</button>'
            '<button class="pri" name="action" value="categories">저장</button></div>'
            '<p class="tiny">이름을 바꾸면 그 구분을 쓰던 일정도 함께 바뀌어요. 다른 구분과 같은 이름으로 바꾸면 합쳐져요. '
            '끝나지 않은 일정이 쓰는 구분은 뺄 수 없어요. 30개까지. '
            '새 구분은 이름을 쓰면 지금 테마에서 잘 보이고 다른 구분과 겹치지 않는 색이 추천돼요. 🎲를 누르면 다른 추천 색으로 바뀌어요.</p></form>')
    on = vault.sched.project_by_customer
    projview = (f'<form {act}><h3>프로젝트 고르기</h3>{csrf}'
                f'<label class="tgl"><input type="checkbox" name="by_customer" value="1"{" checked" if on else ""}>'
                '<span class="sw" aria-hidden="true"></span><span><b>고객사별로 묶어 보기</b>'
                '<small>일정 편집의 프로젝트 칸 목록을 프로젝트 노트의 고객사로 묶어 보여 줘요. 고객사 칸에 적은 고객사가 '
                '맨 위에 와요. 끄면 이름순 한 목록이에요. 어느 쪽이든 글자를 넣으면 목록이 걸러져요.</small></span></label>'
                '<div class="row"><button class="pri" name="action" value="project_view">저장</button></div></form>')
    return country + projview + cats


class SchedulePage:
    def __init__(self, review: ReviewApp):
        self.r = review
        self._colors: dict[str, str] = {}

    # --- 조각 ---
    def _hidden(self, sid: str, it: dict, back: str) -> str:
        return (f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                f'<input type="hidden" name="path" value="{html.escape(it["path"])}">'
                f'<input type="hidden" name="back" value="{html.escape(back)}">')

    def _actions(self, it: dict, sid: str, back: str, *, compact: bool = False, edit: bool = False,
                 confirm: bool = False) -> str:
        """상태·미루기 버튼. compact면 ⋯ 안에 접고, edit면 '완료'를 빼고(밖에 따로 있다) 편집을 넣는다.
        confirm이면 밖의 버튼이 날짜 확인이라 완료도 안에 둔다."""
        st = it["state"]
        keys = [a for a in ACTIONS if a != st and (_span(it) or not a.startswith("later"))]  # 날짜가 없으면 미룰 것도 없다
        if st == "done":
            keys = ["todo"]
        if edit:
            keys = [a for a in keys if a not in (() if confirm else ("done",)) + ("todo",) or (a == "todo" and st != "done")]
        btns = "".join(f'<button class="{"pri" if a == "done" else "gh"}" name="action" value="{a}">{ACTIONS[a]}{self._to(it, a)}</button>'
                       for a in keys)
        if edit:
            btns += f'<a href="/schedule/edit?{ref_q(self._vault, it["path"])}&amp;back={quote(back)}">편집</a>'
        form = f'<form method="post" action="/schedule" class="acts">{self._hidden(sid, it, back)}{btns}</form>'
        if compact:
            return f'<details class="mv"><summary aria-label="옮기기·미루기">⋯</summary>{form}</details>'
        return form

    def _to(self, it: dict, action: str) -> str:
        """미룸 버튼에 붙일, 옮겨 갈 날짜."""
        if action not in LATER:
            return ""
        d = self._vault.postpone_day(it["path"], due=_due(it), start=_d(it.get("date")), days=LATER[action])
        return f' <i class="to">{_md(d.isoformat())}</i>'

    def _link(self, it: dict) -> str:
        return note_url(self._vault, it["path"])


    def _cstyle(self, it: dict) -> str:
        c = self._colors.get(it.get("category") or "")
        return f' style="border-left:3px solid {c}"' if c else ""

    def _chip(self, it: dict) -> str:
        t = _time(it.get("date")) or _time(it.get("due"))
        pri = "❗" if it.get("priority") in ("high", "urgent") else ""
        return (f'<a class="ev {_cls(it)}"{self._cstyle(it)} href="{self._link(it)}" title="{html.escape(it["title"])}">'
                + (f"<i>{t}</i>" if t else "") + f'{pri}{html.escape(it["title"])}</a>')

    def _tags(self, it: dict) -> str:
        """구분·중요도·추정 표시."""
        out = '<span class="pill me">개인</span>' if _me(it) else ""
        cat = it.get("category")
        if cat:
            c = self._colors.get(cat) or "#8a948f"
            out += f'<span class="pill cat" style="border-left:3px solid {c}">{html.escape(cat)}</span>'
        pr = it.get("priority")
        if pr and pr != "normal":
            out += f'<span class="pill pr-{pr}">{PRIORITY_KO.get(pr, pr)}</span>'
        if it.get("estimated"):
            out += '<span class="pill est">추정</span>'
        return out

    def _meta(self, it: dict) -> str:
        bits = [it.get("number") and f"#{it['number']}", _when(it) or "날짜 없음",
                it.get("repeat") and rule_ko(it["repeat"]), it.get("owner") and f"담당 {it['owner']}", it.get("customer"), it.get("project")]
        return html.escape(" · ".join(str(x) for x in bits if x))

    def _row(self, it: dict, sid: str, back: str) -> str:
        late = '<span class="pill late">기한 지남</span>' if it.get("overdue") else ""
        edit = f'<a class="gh edit" href="/schedule/edit?{ref_q(self._vault, it["path"])}&amp;back={quote(back)}">편집</a>'
        return (f'<div class="card task {_cls(it)}"{self._cstyle(it)}><div class="row"><a href="{self._link(it)}"><b>'
                f'{html.escape(it["title"])}</b></a><span class="pills">{self._tags(it)}{late}'
                f'<span class="pill st-{it["state"]}">{STATE_KO.get(it["state"], it["state"])}</span></span></div>'
                f'<div class="tiny">{self._meta(it)}</div><div class="arow">{self._actions(it, sid, back)}{edit}</div></div>')

    def _kcard(self, it: dict, sid: str, back: str) -> str:
        late = '<span class="pill late">기한 지남</span>' if it.get("overdue") else ""
        return (f'<div class="kcard {_cls(it)}" draggable="true" data-path="{html.escape(it["path"])}">'
                f'<div class="row"><a href="/schedule/edit?{ref_q(self._vault, it["path"])}&amp;back={quote(back)}">'
                f'{html.escape(it["title"])}</a>{self._actions(it, sid, back, compact=True)}</div>'
                f'<div class="tiny">{self._tags(it)}{late}{self._meta(it)}</div></div>')

    def _board(self, vault, today: date, sid: str, back: str, period: str = PERIOD) -> str:
        """진행판. 지난 일은 늘 보이고, 앞으로의 할 일·보류는 고른 기간까지만 보인다.
        진행 중·완료(최근 7일)와 날짜 없는 일은 기간과 상관없이 보인다."""
        data = vault.schedule(start=date.min.isoformat(), end=date.max.isoformat(), include_done=True)
        until = _until(period, today)
        lanes = {k: [] for k in STATE_KO}
        out_n = 0
        for it in [*data.get("overdue", []), *data["items"], *data.get("undated", [])]:
            sp = _span(it)
            if it["state"] == "done":
                # 일정 날짜가 오래됐어도 최근에 끝냈으면 보인다
                last = max((x for x in (sp and sp[1], _d(it.get("completed"))) if x), default=None)
                if not last or last < today - timedelta(days=7):
                    continue
            elif it["state"] != "doing" and until and sp and sp[0] > until:
                out_n += 1
                continue
            lanes.setdefault(it["state"], []).append(it)
        q = {k: v[0] for k, v in parse_qs(back.partition("?")[2]).items() if k != "p"}
        seg = "".join(
            f'<a class="{"on" if k == period else ""}" '
            f'href="/schedule?{html.escape(urlencode({**q, **({"p": k} if k != PERIOD else {})}))}">{v}</a>'
            for k, v in PERIODS.items())
        span = f"지난 업무 ~ {_md(until.isoformat())}" if until else "모든 날짜"
        bar = (f'<div class="bbar"><div class="seg" role="group" aria-label="칸반 기간">{seg}</div><span>{span}'
               + (f" · 이후 {out_n}건 숨김" if out_n else "") + '</span></div>')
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
        return f'{bar}<div class="board">{"".join(out)}</div>{drop}'

    def _month(self, vault, anchor: date, today: date) -> str:
        first = anchor.replace(day=1)
        nxt = (first + timedelta(days=32)).replace(day=1)
        lo = first - timedelta(days=first.weekday())
        hi = nxt - timedelta(days=1)
        hi += timedelta(days=6 - hi.weekday())
        data = vault.schedule(start=lo.isoformat(), end=hi.isoformat(), include_done=True)
        hol = _hol(data)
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
                                        "sun" if d.weekday() == 6 or d in hol else "",
                                        "sat" if d.weekday() == 5 and d not in hol else "") if x)
            num = f'<span class="tn">{d.day}</span>' if d == today else str(d.day)
            hn = f'<span class="hn" title="{html.escape(hol[d])}">{html.escape(hol[d])}</span>' if d in hol else ""
            cells.append(f'<div class="cell {cls}"><a class="dn" href="/schedule?view=day&amp;d={d}">{num}</a>{hn}'
                         f'<div class="evs">{chips}</div><div class="dots">{dots}</div></div>')
            d += timedelta(days=1)
        head = "".join(f'<div class="wh{" sun" if i == 6 else " sat" if i == 5 else ""}">{w}</div>'
                       for i, w in enumerate(WD))
        # 휴대폰에선 칸이 좁아 아래에 이번 달 일정 목록을 같이 보여 준다
        agenda = []
        for day in sorted({*(k for k in by_day if k.month == first.month), *(k for k in hol if k.month == first.month)}):
            rows = "".join(f'<li><a href="{self._link(i)}" class="{_cls(i)}">'
                           + (f"<i>{_time(i.get('date')) or _time(i.get('due'))}</i>" if _time(i.get("date")) or _time(i.get("due")) else "")
                           + f'{html.escape(i["title"])}</a></li>' for i in by_day.get(day, []))
            if day in hol:
                rows = f'<li class="hli">{html.escape(hol[day])}</li>' + rows
            agenda.append(f'<div class="ag{" today" if day == today else ""}{" sun" if day in hol else ""}">'
                          f'<a class="agd" href="/schedule?view=day&amp;d={day}">'
                          f'{day.day}<small>{WD[day.weekday()]}</small></a><ul>{rows}</ul></div>')
        ag = f'<div class="agenda">{"".join(agenda) or "<p class=none>이번 달 일정이 없어요</p>"}</div>'
        return f'<div class="month">{head}{"".join(cells)}</div>{ag}'

    def _week(self, vault, anchor: date, today: date, sid: str, back: str) -> str:
        mon = anchor - timedelta(days=anchor.weekday())
        data = vault.schedule(start=mon.isoformat(), end=(mon + timedelta(days=6)).isoformat(), include_done=True)
        hol = _hol(data)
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
            cls = " ".join(x for x in ("today" if d == today else "", "sun" if i == 6 or d in hol else "",
                                        "sat" if i == 5 and d not in hol else "") if x)
            hn = f'<span class="hn">{html.escape(hol[d])}</span>' if d in hol else ""
            cols.append(f'<section class="wcol {cls}"><a class="wd" href="/schedule?view=day&amp;d={d}">'
                        f'<small>{WD[i]}</small><b>{d.day}</b></a>{hn}{cards}</section>')
        return f'<div class="week">{"".join(cols)}</div>'

    def _item(self, it: dict, sid: str, back: str, group: str = "") -> str:
        """하루 목록의 한 줄: 제목, 번호와 날짜, 완료 버튼, 나머지는 ⋯ 안에."""
        st = it["state"]
        bits = [it.get("number") and f"#{it['number']}",
                _time(it.get("date")) if group in (TODAY, "") else _md(it.get("date")),
                it.get("end") and f"~ {_md(it['end'])}",
                it.get("due") and (group != DUE or _time(it["due"])) and
                f"{'추정' if group == CONFIRM else '기한'} {_md(it['due'])}",
                it.get("repeat") and rule_ko(it["repeat"]),
                it.get("internal_due") and f"내부 마감 {_md(it['internal_due'])}",
                it.get("owner") not in (None, "", "나") and f"담당 {it['owner']}", it.get("customer")]
        tags = (f'<span class="pill late">{it["postponed"]}번 미룸</span>' if it.get("postponed") else "")
        if st != "todo":
            tags += f'<span class="pill st-{st}">{STATE_KO.get(st, st)}</span>'
        tags += self._tags({**it, "area": ""})  # 개인·업무는 묶음 제목에 있다
        if group == CONFIRM:
            tags = tags.replace('<span class="pill est">추정</span>', "")
        main = "todo" if st == "done" else "done"
        btn = (f'<form method="post" action="/schedule" class="acts">{self._hidden(sid, it, back)}'
               f'<button class="{"gh" if st == "done" else "pri"}" name="action" value="{main}">{ACTIONS[main]}</button></form>')
        if group == CONFIRM:
            btn = (f'<form method="post" action="/schedule" class="acts two">{self._hidden(sid, it, back)}'
                   '<button class="pri" name="action" value="confirm">맞음</button>'
                   f'<a class="gh" href="/schedule/edit?{ref_q(self._vault, it["path"])}&amp;back={quote(back)}">바꾸기</a></form>')
        return (f'<div class="it {_cls(it)}"><div class="tx"><a href="{self._link(it)}">{html.escape(it["title"])}</a>'
                f'<div class="tiny">{tags}{html.escape(" · ".join(str(x) for x in bits if x))}</div></div>'
                f'{btn}{self._actions(it, sid, back, compact=True, edit=True, confirm=group == CONFIRM)}</div>')

    def _day(self, vault, anchor: date, today: date, sid: str, back: str) -> str:
        """하루 목록. 업무와 개인으로 나누고 급한 순서로 묶는다(아침 알림과 같은 순서).
        기한 지난 일·진행 중인 일·날짜 없는 요청·장애는 오늘 목록에만 넣는다."""
        data = vault.schedule(start=date.min.isoformat(), end=date.max.isoformat(), include_done=True)
        hol = holiday_map(self._vault.sched.country, anchor - timedelta(days=31), anchor + timedelta(days=31))
        now = anchor == today
        labels = {k: v if now else v.replace("오늘이", "이날이").replace("오늘 ", "") for k, v in GROUPS.items()}
        labels |= {"hold": "보류", "done": "끝난 일"}
        sides: dict[bool, dict[str, list[dict]]] = {False: {}, True: {}}
        for it in [*data["items"], *data.get("undated", [])]:
            me, st, span = _me(it), it["state"], _span(it)
            if st in ("hold", "done"):
                here = span and span[0] <= anchor <= span[1]
                g = st if here or (st == "hold" and now and it.get("overdue")) else None
            else:
                g = group_of(state=st, start=_d(it.get("date")), end=_d(it.get("end")), due=_due(it),
                             issue=it.get("form") == "issue", personal=me, day=anchor, holidays=hol,
                             confirm=bool(it.get("repeat") and it.get("estimated")),
                             inner=_d(it.get("internal_due")) if it.get("due") else None)
                if not now and g not in (TODAY, DUE) and not (g in (LASTDAY, INNER) and anchor > today):
                    g = "doing" if g == "doing" and span and span[0] <= anchor <= span[1] else None
            if g:
                sides[me].setdefault(g, []).append(it)
        out = ""
        for me, name in ((False, "업무"), (True, "개인")):
            groups = sides[me]
            if not groups:
                continue
            n = sum(len(v) for k, v in groups.items() if k != "done")
            out += f'<section class="{"me" if me else "work"}"><h2><i></i>{name} <span>{n}건</span></h2>'
            for g, label in labels.items():
                rows = sorted(groups.get(g, []), key=lambda i: (
                    str(_due(i) or _d(i.get("date")) or "9"), _time(i.get("date")) or _time(i.get("due")),
                    i["title"]))
                if rows:
                    out += (f'<h3{" class=late" if g == LATE else ""}>{label}</h3>'
                            + "".join(self._item(i, sid, back, g) for i in rows))
            out += "</section>"
        banner = f'<p class="holbar">🎌 {html.escape(hol[anchor])}</p>' if anchor in hol else ""
        return banner + (f'<div class="daylist">{out}</div>' if out else '<p class="none">이 날 일정이 없어요.</p>')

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
            q = QueryParams(back.partition("?")[2])  # 실패해도 보던 화면 그대로 그린다
        elif q.get("ok"):
            notice = f'<p class="flash">✓ {html.escape(flash_text(self.r.vault_for(user), q["ok"][:200]))}</p>'

        raw = self.r.vault_for(user)
        raw.maybe_sync()
        today = raw._now().date()
        view = q.get("view") if q.get("view") in VIEWS else "month"
        anchor = _d(q.get("d")) or today
        anchor = min(max(anchor, date(1, 2, 1)), date(9999, 11, 30))
        cats = raw.sched.categories()
        self._colors = {c["name"]: c.get("color") or "" for c in cats}
        self._vault = raw
        cat = q.get("cat", "") if q.get("cat", "") in self._colors else ""
        text = q.get("q", "").strip()[:60]
        raw.ensure_areas()
        aview = raw.areas()
        area = aview.node(q.get("area", "")).name if aview.node(q.get("area", "")) else ""
        custs = [r["title"] for r in raw.index.list(folder=CUSTOMERS)]
        cust = q.get("cust", "") if q.get("cust", "") in custs else ""
        period = q.get("p") if q.get("p") in PERIODS else PERIOD
        flt = {k: v for k, v in (("category", cat), ("query", text), ("area", area), ("customer", cust)) if v}
        fparams = {k: v for k, v in (("cat", cat), ("q", text), ("area", area), ("cust", cust),
                                     ("p", period if period != PERIOD else "")) if v}
        fq = ("&amp;" + html.escape(urlencode(fparams))) if fparams else ""
        vault = _Filtered(raw, flt)
        back = "/schedule?" + urlencode({"view": view, "d": anchor.isoformat(), **fparams})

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
            title, prev, nxt = "진행판", None, None

        late = vault.schedule(range="overdue")["items"]
        around = vault.schedule(start=(today - timedelta(days=365)).isoformat(), end=(today + timedelta(days=365)).isoformat())
        undated = around.get("undated", [])
        open_n = len(around["items"]) + len(undated)

        seg = "".join(f'<a class="{"on" if k == view else ""}" href="/schedule?view={k}&amp;d={anchor}{fq}" '
                      f'data-key="Ctrl+Alt+{i}">{v}</a>' for i, (k, v) in enumerate(VIEWS.items(), 1))
        nav = ""
        if prev:
            nav = (f'<div class="pager"><a class="ib" aria-label="이전" data-key="Ctrl+Alt+←" href="/schedule?view={view}&amp;d={prev}{fq}">‹</a>'
                   f'<a class="ib" aria-label="다음" data-key="Ctrl+Alt+→" href="/schedule?view={view}&amp;d={nxt}{fq}">›</a>'
                   f'<a class="today-btn" data-key="Ctrl+Alt+0" href="/schedule?view={view}{fq}">오늘</a></div>')
        opts = '<option value="">모든 구분</option>' + "".join(
            f'<option{" selected" if c["name"] == cat else ""}>{html.escape(c["name"])}</option>' for c in cats)
        aopts = '<option value="">모든 영역</option>' + "".join(
            f'<option value="{html.escape(x["name"])}"{" selected" if x["name"] == area else ""}>'
            f'{"\u2003" * x["depth"]}{html.escape(x["name"])}</option>' for x in aview.tree())
        copts = '<option value="">모든 고객사</option>' + "".join(
            f'<option{" selected" if c == cust else ""}>{html.escape(c)}</option>' for c in sorted(custs))
        root = aview.root_of(area) if area else ""
        rest = {k: v for k, v in fparams.items() if k != "area"}
        who = "".join(
            f'<a class="{"on" if root == a else ""}" href="/schedule?{html.escape(urlencode({"view": view, "d": anchor.isoformat(), **rest, **({"area": a} if a else {})}))}">'
            f'{label}</a>' for a, label in (("", "전체"), (PERSONAL, "개인"), (WORK, "업무")))
        who = (f'<div class="whobar"><div class="seg" role="group" aria-label="개인·업무">{who}</div>'
               f'{KEY}</div>')
        add = f'<a class="pri addbtn" data-key="Alt+T" href="/schedule/edit?d={anchor}&amp;back={quote(back)}">+ 일정</a>'
        filt = (f'<form class="sfilter" method="get" action="/schedule"><input type="hidden" name="view" value="{view}">'
                f'<input type="hidden" name="d" value="{anchor}">'
                + (f'<input type="hidden" name="p" value="{period}">' if period != PERIOD else "")
                + f'<select name="area" aria-label="영역">{aopts}</select>'
                + (f'<select name="cust" aria-label="고객사">{copts}</select>' if custs else "")
                + f'<select name="cat" aria-label="구분">{opts}</select>'
                f'<input type="search" name="q" value="{html.escape(text)}" placeholder="제목 검색" aria-label="제목 검색">'
                f'<button class="gh ico">{I_SEARCH}검색</button>'
                + (f'<a class="gh" href="/schedule?view={view}&amp;d={anchor}">필터 지우기</a>' if fparams else "")
                + f'<span class="sp"></span><a class="gh ico" href="/notes/settings#sched">{I_GEAR}구분·공휴일 설정</a>'
                + ("" if view == "day" else add) + '</form>')
        if view == "day":  # 목록이 바로 보이게 필터를 버튼 하나로 접는다
            used = sum(1 for v in (cat, text, cust, area if area not in ("", PERSONAL, WORK) else "") if v)
            filt = who.replace(KEY, f'<span class="sp"></span><details class="dfilt"><summary class="gh">필터'
                                    f'{f" {used}" if used else ""}</summary>{filt}</details>{add}')
        else:
            filt = who + filt
        head = (f'<div class="shead"><div class="st"><h1>{title}</h1><span class="sum">미완료 {open_n}건'
                + (f' · <b class="lt">기한 지남 {len(late)}건</b>' if late else "") + f'</span></div>{nav}'
                f'<div class="seg">{seg}</div></div>{filt}')
        lateblk = ""
        if late and (view in ("month", "week") or (view == "day" and anchor != today)):  # 오늘 목록에는 이미 들어 있다
            rows = "".join(self._row(i, sid, back) for i in late[:20])
            lateblk = (f'<details class="lateblk"><summary>기한 지남 {len(late)}건</summary>'
                       f'<div class="inner">{rows}</div></details>')
        if undated and view in ("week", "day"):  # 월간·칸반에서는 진행판에 함께 나온다
            if view == "day" and anchor == today:  # 요청·장애와 진행 중인 일은 오늘 목록에 있다
                undated = [i for i in undated if i.get("form") != "issue" and i["state"] != "doing"]
            rows = "".join(self._row(i, sid, back) for i in undated[:50])
            lateblk += "" if not undated else (f'<details class="lateblk nodate"><summary>날짜 없는 할 일 {len(undated)}건</summary>'
                        f'<div class="inner">{rows}</div></details>')
        if view == "month":
            body = (self._month(vault, anchor, today)
                    + '<h2 class="sec board-h">진행판</h2>' + self._board(vault, today, sid, back, period))
        elif view == "week":
            body = self._week(vault, anchor, today, sid, back)
        elif view == "day":
            body = self._day(vault, anchor, today, sid, back)
            if anchor == today:  # 날짜 없는 할 일은 오늘 목록 아래에
                body, lateblk = body + lateblk, ""
        else:
            body = self._board(vault, today, sid, back, period)
        main = (f'<div class="sched v-{view}">{head}{notice}{lateblk}{body}'
                '<p class="foot">일정은 여기서 추가·편집하거나 에이전트에게 말해 주세요. 칸반은 카드를 끌거나 ⋯ 버튼으로 옮겨요. '
                f'공휴일: {html.escape(country_name(raw.sched.country) or "표시 안 함")}</p>'
                '</div><script src="/notes/viewer.js" defer></script>')
        resp = self.r.ui(request, user, "일정", main, tab="schedule")
        resp.set_cookie(LAST_VIEW, back, max_age=12 * 3600, path="/schedule", httponly=True,
                        secure=self.r.secure, samesite="lax")
        return resp

    @staticmethod
    def _back(v: str) -> str:
        """돌아갈 주소. 이 페이지 안의 보기만 허용한다."""
        if not v.startswith("/schedule?"):
            return "/schedule"
        p = parse_qs(v.split("?", 1)[1])
        view = (p.get("view") or ["month"])[0]
        d = _d((p.get("d") or [""])[0])
        qs = {"view": view if view in VIEWS else "month"}
        if d:
            qs["d"] = d.isoformat()
        for k, size in (("cat", 60), ("q", 60), ("area", 200), ("cust", 200), ("p", 3)):
            v = (p.get(k) or [""])[0][:size]
            if v:
                qs[k] = v
        return "/schedule?" + urlencode(qs)

    def _act(self, user, path: str, action: str) -> str:
        who = Agent(user.username, "full")
        vault = self.r.vault_for(user)
        try:
            if action in ("done", "doing", "todo", "hold"):
                r = vault.update_task(who, task=path, state=action, via="일정 페이지에서")
                if more := next_ref(vault, r):
                    return f"완료. {more}" if r.get("next") else f"{flash_ref(vault, r['path'])}: {ACTIONS[action]}. {more}"
            elif action == "confirm":
                r = vault.update_task(who, task=path, extra={"estimated": ""}, via="날짜 확인")
                return f"{flash_ref(vault, r['path'])}: 날짜 확인"
            elif action in LATER:
                r = vault.postpone_task(who, task=path, days=LATER[action], via=f"일정 페이지에서 {ACTIONS[action]}")
                to = next((v for k in ("due", "internal_due", "date") if (v := r["properties"].get(k))), None)
                return f"{flash_ref(vault, r['path'])}: {ACTIONS[action]} → {_md(str(to))}"
            else:
                return "!알 수 없는 동작입니다."
        except NoteError as e:
            return "!" + e.message
        return f"{flash_ref(vault, r['path'])}: {ACTIONS[action]}"


    # --- 일정 추가·편집 (/schedule/edit) ---
    @staticmethod
    def _split_when(v) -> tuple[str, str]:
        if v in (None, ""):
            return "", ""
        v = v.isoformat() if hasattr(v, "isoformat") else str(v)
        return v[:10], (v[11:16] if len(v) > 10 else "")

    @staticmethod
    def _join_when(d: str, t: str) -> str:
        d, t = (d or "").strip(), (t or "").strip()
        if not d:
            return ""
        return f"{d}T{t}" if t else d

    def _titles(self, vault, folder: str | None = None) -> list[str]:
        try:
            return sorted(m["title"] for m in vault.index.list(folder=folder))[:3000]
        except Exception:  # noqa: BLE001
            return []

    def _form(self, vault, sid: str, *, path: str, vals: dict, version: str, back: str, error: str = "") -> str:
        from ..core.note import link_targets

        e = html.escape

        def v(k: str) -> str:
            return e(str(vals.get(k) or ""))

        def sel(name: str, options: list[tuple[str, str]], cur: str) -> str:
            return f'<select name="{name}" id="f-{name}">' + "".join(
                f'<option value="{e(k)}"{" selected" if k == cur else ""}>{e(lbl)}</option>' for k, lbl in options) + "</select>"

        def row(label: str, inner: str, hint: str = "") -> str:
            return (f'<div class="frow"><label>{label}</label><div>{inner}'
                    + (f'<small class="tiny">{hint}</small>' if hint else "") + "</div></div>")

        cats = [("", "(없음)")] + [(c["name"], c["name"]) for c in vault.sched.categories()]
        if vals.get("category") and vals["category"] not in dict(cats):
            cats.append((vals["category"], vals["category"] + " (목록에 없음)"))
        sd, stt = self._split_when(vals.get("date"))
        ed, _ = self._split_when(vals.get("end"))
        dd, dt = self._split_when(vals.get("due"))
        idd, _ = self._split_when(vals.get("internal_due"))
        rel = "\n".join(link_targets(vals.get("related")))
        links = vals.get("links") or []
        links = "\n".join(links if isinstance(links, list) else [str(links)])
        cust = (link_targets(vals.get("customer")) or [""])[0]
        proj = (link_targets(vals.get("project")) or [""])[0]
        vault.ensure_areas()
        aview = vault.areas()
        cur_area = (link_targets(vals.get("area")) or [str(vals.get("area") or "")])[0]
        inherited = aview.path_of(aview.area_of(path)) if path and not cur_area else ""
        areas = [("", "(프로젝트·고객사에서 물려받기)" if not inherited else f"(물려받음: {inherited})")] + [
            (x["name"], "\u2003" * x["depth"] + x["name"]) for x in aview.tree() if x["state"] == "active" or x["name"] == cur_area]
        new = not path
        title = (row("제목", f'<input name="title" value="{v("title")}" required maxlength="200" '
                            'placeholder="고객사 + 대상 + 할 일 (예: A사 정기 점검)">') if new else "")
        dl = ('<datalist id="dl-cust">' + "".join(f'<option value="{e(t)}">' for t in self._titles(vault, CUSTOMERS))
              + '</datalist><datalist id="dl-all">' + "".join(f'<option value="{e(t)}">' for t in self._titles(vault))
              + "</datalist>")
        # 프로젝트 칸: 글자를 넣으면 거르는 목록(app.js). 설정에서 켜면 고객사별로 묶어 보인다
        try:
            projs = [{"t": t, "c": c} for t, c in vault.index.titles_with_customer(PROJECTS)][:3000]
        except Exception:  # noqa: BLE001
            projs = []
        dl += ('<script type="application/json" id="proj-data">'
               + _json_attr({"items": projs, "group": vault.sched.project_by_customer}) + "</script>")
        err = f'<p class="flash err">{e(error)}</p>' if error else ""
        return (f'<form method="post" action="/schedule/edit" class="tform">{err}'
                f'<input type="hidden" name="csrf" value="{_csrf(sid)}"><input type="hidden" name="path" value="{e(path)}">'
                f'<input type="hidden" name="version" value="{e(version)}"><input type="hidden" name="back" value="{e(back)}">'
                + title
                + '<h3 class="sec">일정</h3>'
                + row("시작", f'<input type="date" name="date_d" value="{sd}"><input type="time" name="date_t" value="{stt}">',
                      "약속·작업일. 시작과 기한을 모두 비우면 날짜 없는 할 일이 돼요.")
                + row("끝", f'<input type="date" name="end_d" value="{ed}">', "여러 날에 걸칠 때")
                + row("기한", f'<input type="date" name="due_d" value="{dd}"><input type="time" name="due_t" value="{dt}">')
                + row("내부 마감", f'<input type="date" name="internal_due" value="{idd}">', "내부 취합 마감")
                + row("마감 조건", f'<input name="condition" value="{v("condition")}" maxlength="500" placeholder="예: 결재 완료 후 발송">')
                + row("마감 근거", sel("due_basis", [("", "(없음)")] + list(DUE_BASIS_KO.items()), str(vals.get("due_basis") or ""))
                      + f'<label class="chk"><input type="checkbox" name="estimated" value="true"'
                        f'{" checked" if vals.get("estimated") in (True, "true") else ""}> 추정 기한</label>')
                + (row("반복", f'{e(rule_ko(vals["repeat"]))}<label class="chk"><input type="checkbox" name="repeat_end" value="1"'
                              f'{" checked" if vals.get("repeat_end") else ""}> 반복 끝내기</label>',
                       "여기서 날짜를 바꾸면 이번 회차만 옮겨져요.") if vals.get("repeat") else "")
                + row("알림", f'<input name="remind" value="{v("remind")}" placeholder="비우면 기본 · 예: 2h, 1d · none">')
                + '<h3 class="sec">내용</h3>'
                + row("상태", sel("state", list(STATE_KO.items()), str(vals.get("state") or "todo")))
                + row("중요도", sel("priority", [(k, PRIORITY_KO[k]) for k in TASK_PRIORITIES], str(vals.get("priority") or "normal")))
                + row("영역", sel("area", areas, cur_area),
                      "개인/업무·소속. 비워 두면 프로젝트·고객사의 영역을 따르고, 둘 다 없으면 기본 소속에 들어가요.")
                + row("구분", sel("category", cats, str(vals.get("category") or "")),
                      '<a href="/notes/settings#sched">구분 목록 고치기</a>')
                + row("담당", f'<input name="owner" value="{v("owner")}" placeholder="본인은 나">')
                + row("고객사", f'<input name="customer" value="{e(cust)}" list="dl-cust" placeholder="기존 고객사 노트">')
                + row("프로젝트", f'<div class="combo"><input name="project" value="{e(proj)}" class="combo-in" '
                                 'data-combo="proj-data" autocomplete="off" role="combobox" aria-autocomplete="list" '
                                 'aria-expanded="false" placeholder="기존 프로젝트 노트 (입력해서 찾기)"></div>')
                + row("관련 노트", f'<input name="related_add" list="dl-all" placeholder="노트 이름 찾아 넣기">'
                                 f'<textarea name="related" rows="3" placeholder="한 줄에 하나">{e(rel)}</textarea>',
                      "위 칸에서 고른 노트는 저장할 때 아래 목록에 더해져요.")
                + row("링크", f'<textarea name="links" rows="2" placeholder="https://… 또는 [이름](https://…) 한 줄에 하나">{e(links)}</textarea>',
                      "10개까지")
                + row("완료 확인 문구", f'<input name="done_check" value="{v("done_check")}" maxlength="500" '
                                    'placeholder="예: 회신 메일 받았는지 확인">')
                + (row("내용", f'<textarea name="details" rows="4">{v("details")}</textarea>') if new
                   else row("변경 메모", '<input name="memo" placeholder="진행 기록에 남길 한 줄(선택)">'))
                + f'<div class="acts fbar"><button class="pri">{"추가" if new else "저장"}</button>'
                f'<a class="gh" href="{e(back)}">취소</a></div></form>{dl}')

    def _collect(self, form) -> tuple[dict, list[str]]:
        """폼 값 → (값, 관련 노트 목록)."""
        g = lambda k: str(form.get(k, "") or "").strip()  # noqa: E731
        related = [x.strip().removeprefix("[[").removesuffix("]]") for x in g("related").splitlines() if x.strip()]
        if g("related_add") and g("related_add") not in related:
            related.append(g("related_add"))
        vals = {
            "title": g("title"), "state": g("state") or "todo", "priority": g("priority") or "normal",
            "category": g("category"), "area": g("area"), "owner": g("owner"), "customer": g("customer"), "project": g("project"),
            "date": self._join_when(g("date_d"), g("date_t")), "end": g("end_d"),
            "due": self._join_when(g("due_d"), g("due_t")), "internal_due": g("internal_due"),
            "condition": g("condition"), "done_check": g("done_check"), "due_basis": g("due_basis"),
            "estimated": g("estimated") == "true", "remind": g("remind"),
            "repeat_end": g("repeat_end") == "1",
            "links": [x.strip() for x in g("links").splitlines() if x.strip()],
            "related": [f"[[{x}]]" for x in related], "details": g("details"), "memo": g("memo"),
        }
        return vals, related

    async def edit(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/schedule")
        sid = request.cookies.get(COOKIE, "")
        vault = self.r.vault_for(user)
        vault.maybe_sync()
        q = request.query_params
        error = ""
        if request.method == "POST":
            form = await request.form()
            path, back = str(form.get("path", "")), self._back(str(form.get("back", "")))
            vals, _ = self._collect(form)
            version = str(form.get("version", ""))
            if not self.r._check_csrf(sid, form):
                error = "요청이 만료됐습니다. 다시 시도해 주세요."
            else:
                try:
                    msg = self._save(user, vault, path, vals, version)
                    sep = "&" if "?" in back else "?"
                    return RedirectResponse(f"{back}{sep}ok={quote(msg)}", status_code=303)
                except Problems as p:
                    error = " / ".join(x.message for x in p.items)
                except NoteError as ex:
                    error = ex.message + (f" {ex.fix}" if ex.fix else "")
            if path:
                try:
                    vals["repeat"] = vault.read(path)["properties"].get("repeat")
                except NoteError:
                    pass
        else:
            try:
                path = target(vault, q) if (q.get("n") or q.get("path")) else ""
            except NoteError as ex:
                return self.r.ui(request, user, "일정", f'<div class="inner"><p class="flash err">{html.escape(ex.message)}</p></div>',
                                 tab="schedule", status=404)
            back = self._back(q.get("back", "") or request.cookies.get(LAST_VIEW, "")
                              or (f"/schedule?view=day&d={q.get('d')}" if _d(q.get("d")) else ""))
            version = ""
            if path:
                try:
                    n = vault.read(path)
                except NoteError as ex:
                    return self.r.ui(request, user, "일정", f'<div class="inner"><p class="flash err">{html.escape(ex.message)}</p></div>',
                                     tab="schedule", status=404)
                if n["properties"].get("type") != "task":
                    return self.r.ui(request, user, "일정", '<div class="inner"><p class="flash err">일정 노트가 아닙니다.</p></div>',
                                     tab="schedule", status=400)
                path, version = n["path"], n["version"]
                vals = {**n["properties"], "title": n["title"]}
            else:
                d = _d(q.get("d"))
                vals = {"state": "todo", "priority": "normal", "due": d.isoformat() if d else ""}
        if path:
            head_title = html.escape(str(vals.get("title") or path.rsplit("/", 1)[-1].removesuffix(".md")))
            no = vals.get("number")
            head = (f'<div class="shead"><div class="st"><h1>{head_title}</h1>'
                    + (f'<span class="sum">#{no}</span>' if no else "")
                    + f'</div><a class="gh" href="{note_url(vault, path)}">노트 보기</a>'
                    f'<a class="gh" href="/notes/delete?{ref_q(vault, path)}">삭제</a></div>')
        else:
            head = '<div class="shead"><div class="st"><h1>새 일정</h1></div></div>'
        main = (f'<div class="inner sched-edit">{head}'
                + self._form(vault, sid, path=path, vals=vals, version=version, back=back, error=error) + "</div>")
        return self.r.ui(request, user, "일정 편집", main, tab="schedule")

    def _save(self, user, vault, path: str, vals: dict, version: str) -> str:
        who = Agent(user.username, "full")
        extra = {k: vals.get(k, "") for k in ("priority", "category", "internal_due", "condition", "done_check",
                                              "due_basis", "project", "customer", "area")}
        extra["estimated"] = True if vals["estimated"] else ""
        if vals.get("repeat_end"):
            extra["repeat"] = ""
        extra["links"] = vals["links"] or ""
        extra["related"] = vals["related"] or ""
        if path and vals["related"]:  # 화면에는 이름만 보이므로 이은 이유를 지우지 않게
            extra["related"] = keep_reasons(vals["related"], vault.read(path)["properties"].get("related"))
        if extra["priority"] == "normal":
            extra["priority"] = ""  # 일반은 따로 적지 않는다
        if path:
            r = vault.update_task(who, task=path, state=vals["state"], date=vals["date"], end=vals["end"],
                                  due=vals["due"], owner=vals["owner"], remind=vals["remind"],
                                  memo=vals["memo"], via="일정 화면에서 편집", extra=extra, base_hash=version or None)
            if more := next_ref(vault, r):
                return f"완료. {more}" if r.get("next") else f"{flash_ref(vault, r['path'])}: 저장. {more}"
            return f"{flash_ref(vault, r['path'])}: {'바뀐 것 없음' if r.get('unchanged') else '저장'}"
        if not vals["title"]:
            raise NoteError("bad_request", "제목을 넣어 주세요.")
        props = {"state": vals["state"]}
        for k in ("date", "end", "due", "owner", "remind"):
            if vals[k]:
                props[k] = vals[k]
        for k, val in extra.items():
            if val not in ("", None, []):
                props[k] = f"[[{val}]]" if k in ("project", "customer", "area") else val
        r = vault.create(who, type="task", title=vals["title"], properties=props,
                         sections={"내용": vals["details"] or vals["title"]})
        no = r["filled_by_server"].get("number")
        return f"{flash_ref(vault, r['path'])}: 추가(#{no})"

    # --- 설정: 화면은 회원 설정(/notes/settings)의 '일정' 칸. 여기는 저장만 받고 그 화면으로 돌려보낸다 ---
    async def settings(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes/settings")
        if request.method != "POST":
            return RedirectResponse(SETTINGS_URL + "#sched", status_code=303)
        sid = request.cookies.get(COOKIE, "")
        form = await request.form()
        if not self.r._check_csrf(sid, form):
            q = {"err": "요청이 만료됐습니다. 다시 시도해 주세요."}
        else:
            try:
                q = {"ok": self._save_settings(user, self.r.vault_for(user), form)}
            except (NoteError, ValueError) as ex:
                q = {"err": getattr(ex, "message", str(ex))}
        return RedirectResponse(f"{SETTINGS_URL}?{urlencode(q)}#sched", status_code=303)

    def _save_settings(self, user, vault, form) -> str:
        action = str(form.get("action", ""))
        if action == "country":
            code = vault.sched.set_country(str(form.get("country", "")))
            return f"공휴일: {country_name(code) or '표시 안 함'}"
        if action == "project_view":
            on = vault.sched.set_project_by_customer(bool(form.get("by_customer")))
            return "프로젝트 목록: " + ("고객사별로 묶어 보기" if on else "이름순 한 목록")
        if action != "categories":
            raise ValueError("알 수 없는 동작입니다.")
        olds, names, colors = form.getlist("old"), form.getlist("name"), form.getlist("color")
        dels = set(form.getlist("del"))
        items, rename, seen = [], {}, set()
        for old, name, color in zip(olds, names, colors):
            old, name = str(old).strip(), str(name).strip()
            if old and old in dels:
                continue
            if not name:
                if old:
                    raise ValueError(f"'{old}'의 이름이 비었습니다. 빼려면 '빼기'를 고르세요.")
                continue
            if old and old != name:
                rename[old] = name
            if name.lower() in seen:
                continue  # 같은 이름으로 바꾸면 합친다
            seen.add(name.lower())
            color = str(color).strip()
            if not old and color.lower() == NEW_GRAY:
                color = ""  # 새 줄의 색을 고르지 않았으면 서버가 추천 색을 넣는다
            items.append({"name": name, "color": color})
        r = vault.set_categories(Agent(user.username, "full"), items, rename)
        return f"구분 {len(r['categories'])}개 저장" + (f", 일정 {r['renamed_tasks']}건 이름 변경" if r["renamed_tasks"] else "")

    def mount(self, server) -> None:
        server.custom_route("/schedule", methods=["GET", "POST"], include_in_schema=False)(self.index)
        server.custom_route("/schedule/edit", methods=["GET", "POST"], include_in_schema=False)(self.edit)
        server.custom_route("/schedule/settings", methods=["GET", "POST"], include_in_schema=False)(self.settings)
