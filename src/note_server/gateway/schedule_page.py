"""일정 페이지 (/schedule). 사람만 쓴다. 로그인은 승인 화면과 같다(검토자 계정).

기한 지남·오늘·이번 주·다음 주 일정을 보여 주고, 완료와 하루·일주일 미루기 버튼을 둔다.
바꾼 내용은 일정 노트의 '진행 기록'에 남고, git 커밋 작성자는 로그인한 사람이다.
텔레그램 알림의 링크가 이 페이지로 온다.
"""

from __future__ import annotations

import html
from datetime import date
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.errors import NoteError
from ..core.vault import Agent
from .review import COOKIE, ReviewApp, _csrf

STATE_KO = {"todo": "할 일", "doing": "진행 중", "done": "끝남", "hold": "보류"}
ACTIONS = {"done": "완료", "doing": "진행 중", "later1": "하루 미룸", "later7": "일주일 미룸"}


def _md(v: str | None) -> str:
    if not v:
        return ""
    d = date.fromisoformat(v[:10])
    t = f" {v[11:16]}" if len(v) > 10 else ""
    return f"{d.month}/{d.day}({'월화수목금토일'[d.weekday()]}){t}"


class SchedulePage:
    def __init__(self, review: ReviewApp):
        self.r = review

    def _row(self, it: dict, sid: str) -> str:
        when = []
        if it.get("date"):
            when.append(_md(it["date"]) + (f" ~ {_md(it['end'])}" if it.get("end") else ""))
        if it.get("due"):
            when.append(f"기한 {_md(it['due'])}")
        meta = " · ".join(x for x in (
            " / ".join(when), it.get("owner") and f"담당 {it['owner']}", it.get("customer"), it.get("project"),
        ) if x)
        late = '<span class="tag err">기한 지남</span>' if it.get("overdue") else ""
        state = f'<span class="tag">{html.escape(STATE_KO.get(it["state"], it["state"]))}</span>'
        buttons = "".join(
            f'<button class="{"" if a == "done" else "ghost"}" name="action" value="{a}">{label}</button>'
            for a, label in ACTIONS.items() if not (a == "doing" and it["state"] == "doing")
        )
        return (
            f'<div class="card">{state}{late}<a href="/review/note?path={quote(it["path"])}"><b>'
            f'{html.escape(it["title"])}</b></a><div class="meta">{html.escape(meta)}</div>'
            f'<form method="post" action="/schedule" class="actions">'
            f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
            f'<input type="hidden" name="path" value="{html.escape(it["path"])}">{buttons}</form></div>'
        )

    async def index(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/schedule")
        sid = request.cookies.get(COOKIE, "")
        notice = ""
        if request.method == "POST":
            form = await request.form()
            if not self.r._check_csrf(sid, form):
                notice = '<p class="err">요청이 만료됐습니다. 다시 시도해 주세요.</p>'
            else:
                notice = self._act(user, str(form.get("path", "")), str(form.get("action", "")))
                if not notice.startswith('<p class="err">'):
                    return RedirectResponse("/schedule?ok=" + quote(notice), status_code=303)
        elif request.query_params.get("ok"):
            notice = f'<p class="meta">✓ {html.escape(request.query_params["ok"][:200])}</p>'

        vault = self.r.vault_for(user)
        late = vault.schedule(range="overdue")
        today = vault.schedule(range="today")
        week = vault.schedule(range="this_week")
        nxt = vault.schedule(range="next_week")
        shown = {i["path"] for i in late["items"]} | {i["path"] for i in today["items"]}
        rest = [i for i in week["items"] if i["path"] not in shown and (i.get("date") or i.get("due") or "") > today["today"]]
        shown |= {i["path"] for i in rest}
        nxt_items = [i for i in nxt["items"] if i["path"] not in shown]

        def block(title: str, items: list[dict], empty: str) -> str:
            rows = "".join(self._row(i, sid) for i in items) or f'<p class="meta">{empty}</p>'
            return f"<h2>{title} <small class='meta'>{len(items)}건</small></h2>{rows}"

        t = date.fromisoformat(today["today"])
        body = (
            f"<h1>일정 <small class='meta'>{t.month}월 {t.day}일({today['weekday']})</small></h1>{notice}"
            + (block("기한 지남", late["items"], "") if late["items"] else "")
            + block("오늘", today["items"], "오늘 일정이 없습니다.")
            + block("이번 주", rest, "남은 일정이 없습니다.")
            + block("다음 주", nxt_items, "다음 주 일정이 없습니다.")
            + '<p class="meta">끝난 일정은 목록에서 빠집니다. 다른 변경은 에이전트에게 말해 주세요.</p>'
        )
        return self.r._page("일정", body, user=user, sid=sid)

    def _act(self, user, path: str, action: str) -> str:
        who = Agent(user.username, "full")
        vault = self.r.vault_for(user)
        try:
            if action in ("done", "doing"):
                r = vault.update_task(who, task=path, state=action, memo="일정 페이지에서")
            elif action in ("later1", "later7"):
                days = 1 if action == "later1" else 7
                r = vault.postpone_task(who, task=path, days=days, memo=f"일정 페이지에서 {days}일 미룸")
            else:
                return '<p class="err">알 수 없는 동작입니다.</p>'
        except NoteError as e:
            return f'<p class="err">{html.escape(e.message)}</p>'
        title = r["path"].rsplit("/", 1)[-1].removesuffix(".md")
        return f"{title}: {ACTIONS[action]}"

    def mount(self, server) -> None:
        server.custom_route("/schedule", methods=["GET", "POST"], include_in_schema=False)(self.index)
