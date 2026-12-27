"""서버 상태 (/admin/status). 서비스마다 살아 있는지, 지금·직전 버전, 남은 공간, 멈췄던 기록을 보여 준다.

기록과 알림은 watch.py가 맡고, 이 화면은 읽기만 한다. 관리자 계정만 들어온다.
"""

from __future__ import annotations

import html
import shutil
import time
from zoneinfo import ZoneInfo

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from ..config import Settings
from ..core.savecount import SaveCount
from ..core.usage import human
from ..watch import GRACE, LLM, SERVICES, State, Watch, build_version, span, when
from .admin_page import AdminPage

CSS = """<style>
.adm .stop{border-radius:12px;padding:16px 18px;margin:14px 0;background:var(--ok-bg);color:var(--ok-fg)}
.adm .stop b{font-size:17px;display:block}.adm .stop p{margin:2px 0 0;font-size:14px}.adm .stop.bad{background:#fde7e4;color:#9f1f13}
.adm .stl{list-style:none;padding:0;margin:6px 0 -12px}
.adm .stl li{display:grid;grid-template-columns:10px 1fr auto;gap:2px 12px;align-items:center;border-top:1px solid var(--line);padding:12px 0}
.adm .stl li:first-child,.adm .his li:first-child{border-top:0}.adm .stl i{width:10px;height:10px;border-radius:50%;background:#2f8f63}
.adm .stl i.bad{background:#c5301f}.adm .stl i.idle{background:#b9beb8}.adm .stl small{grid-column:2/4;color:var(--mut);font-size:13px}
.adm .stl em{font-style:normal;font-size:13px;color:var(--mut)}.adm .stl em.bad{color:#9f1f13;font-weight:600}
.adm .his{list-style:none;padding:0;margin:8px 0 0;font-size:14px}
.adm .his li{display:flex;justify-content:space-between;gap:12px;padding:8px 0;border-top:1px solid var(--line)}.adm .his span+span{color:var(--mut)}
@media (prefers-color-scheme:dark){.adm .stop.bad{background:#3a1d19;color:#f4a596}.adm .stl em.bad{color:#f4a596}}
</style>"""


def _ago(sec: float) -> str:
    return f"{max(0, int(sec))}초 전" if sec < 60 else f"{span(sec)} 전"


class StatusPage:
    def __init__(self, admin: AdminPage, settings: Settings):
        self.admin, self.settings = admin, settings
        self.tz = ZoneInfo(settings.tz)
        self.watch = Watch(settings)
        self.saves = SaveCount(settings.push_path.parent)

    def _row(self, s: State, now: float) -> str:
        cls, word = ("bad", "멈춤") if s.down else ("", "정상")
        info = f"마지막 확인 {when(s.at, self.tz, now)}" if s.down else f"{_ago(now - s.at)}에 확인"
        if s.name == LLM:
            if now - s.at <= GRACE:
                info = f"{_ago(now - s.at)}에 확인" + (f" · 기다리는 자료 {s.waiting}건" if s.waiting else "")
            elif now - s.seen > GRACE:
                cls, word, info = "idle", "모름", "새로 넣기가 멈춰서 확인하지 못해요"
            elif s.waiting:
                cls, word = "bad", "응답 없음"
                info = f"{when(s.since, self.tz, now)}부터 · 기다리는 자료 {s.waiting}건. PC를 켜면 이어서 해요"
            else:
                cls, word, info = "idle", "PC 꺼짐", "기다리는 자료가 없어서 알리지 않아요"
        elif not s.down and s.every > 60:
            info += f" · {round(s.every / 60)}분마다 돌아요"
        return (f'<li><i class="{cls}"></i><b>{s.service.label}</b><em class="{"bad" if cls == "bad" else ""}">{word}</em>'
                f'<small>{info}</small></li>')

    def _top(self, states: list[State], now: float) -> str:
        down = [s for s in states if s.down]
        if not states:
            return '<div class="stop"><b>확인하는 중이에요</b><p>1분쯤 뒤에 다시 열어 주세요.</p></div>'
        if not down:
            return '<div class="stop"><b>모두 정상이에요</b></div>'
        return "".join(
            f'<div class="stop bad" role="alert"><b>{s.service.down}</b><p>{when(s.since, self.tz, now)}부터 · '
            f'{f"기다리는 자료 {s.waiting}건이 있어요. " if s.name == LLM else ""}{s.service.effect}'
            + (f" Komodo에서 {s.service.container}를 다시 시작해 주세요." if s.service.container else "") + "</p></div>" for s in down)

    def html(self, now: float | None = None) -> str:
        now = now or time.time()
        states, builds, tz = self.watch.states(now), self.watch.builds(), self.tz
        cur = builds[0] if builds and builds[0]["version"] == build_version() else None
        info = [("지금 버전", f'{cur["version"]} · {when(cur["at"], tz, now)} 배포' if cur else "모름")]
        if cur and len(builds) > 1:
            info.append(("직전 버전", builds[1]["version"]))
        info.append(("남은 공간", human(shutil.disk_usage(self.settings.vault).free)))
        ok, bad, why = self.saves.week(now)
        info.append(("AI 저장", (f"지난 7일 {ok + bad}번 가운데 {bad}번 거부" + (f" · 많은 까닭 {', '.join(why)}" if why else ""))
                     if ok + bad else "지난 7일 동안 없음"))
        his = "".join(
            f'<li><span>{SERVICES[o["name"]].label}</span><span>{when(o["start"], tz, now)}'
            f'{" · " + span(o["end"] - o["start"]) if o["end"] else "부터"}</span></li>'
            for o in self.watch.history() if o["name"] in SERVICES)
        return (f'{CSS}<a class="crumb" href="/admin">← 회원 관리</a><div class="phead"><h1 class="title">서버 상태</h1></div>'
                f'{self._top(states, now)}'
                + (f'<div class="box"><ul class="stl">{"".join(self._row(s, now) for s in states)}</ul></div>' if states else "")
                + '<div class="box"><h3>버전과 저장</h3><dl class="kv" style="margin-bottom:0">'
                + "".join(f"<dt>{k}</dt><dd>{html.escape(v)}</dd>" for k, v in info) + "</dl></div>"
                f'<div class="box"><h3>멈췄던 기록</h3>{f"""<ul class="his">{his}</ul>""" if his else """<p class="tiny">없어요</p>"""}</div>')

    async def page(self, request: Request) -> Response:
        user, deny = self.admin._admin(request)
        if deny:
            return deny
        return self.admin._page(request, user, "서버 상태", await run_in_threadpool(self.html))

    def mount(self, server) -> None:
        server.custom_route("/admin/status", methods=["GET"], include_in_schema=False)(self.page)
