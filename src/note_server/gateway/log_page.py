"""관리 기록 화면 (/admin/log). 관리자만 본다. 적는 일은 audit.py."""

from __future__ import annotations

import html
import re
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from starlette.requests import Request
from starlette.responses import Response

from .admin_page import AdminPage
from .audit import KINDS, AdminLog

PAGE = 200

CSS = """<style>.fil{display:flex;gap:8px;margin:14px 0 4px;flex-wrap:wrap}.fil select{height:38px;border:1px solid var(--line);border-radius:8px;
padding:0 10px;background:var(--bg);color:inherit;font:inherit;font-size:14px;max-width:100%}
.log{list-style:none;padding:0;margin:0}.log li{display:grid;grid-template-columns:52px minmax(0,1fr) auto;gap:12px;border-top:1px solid var(--line);
padding:12px 0;align-items:baseline;overflow-wrap:anywhere}.log li:first-child{border-top:0}.log li:last-child{padding-bottom:0}
.log time{color:var(--mut);font-size:14px;font-variant-numeric:tabular-nums}.log small{display:block;color:var(--mut);font-size:13px;margin-top:1px}
.log em{font-style:normal;color:var(--mut);font-size:14px}</style>"""


class LogPage:
    def __init__(self, admin: AdminPage):
        self.admin = admin
        self.log = AdminLog(admin.acc)

    async def index(self, request: Request) -> Response:
        me, deny = self.admin._admin(request)
        if deny:
            return deny
        q, e = request.query_params, html.escape
        names, tz = self.log.names(), ZoneInfo(self.admin.spaces.settings.tz)
        who = q.get("u", "") if q.get("u") in names else ""
        kind = q.get("k", "") if q.get("k") in KINDS else ""
        before = q.get("before", "")
        rows = self.log.rows(who, kind, int(before) if re.fullmatch(r"\d{1,12}", before) else 0, PAGE + 1)
        more, rows = len(rows) > PAGE, rows[:PAGE]

        def opts(first: str, items, now: str) -> str:
            return f'<option value="">{first}</option>' + "".join(
                f'<option value="{e(v)}"{" selected" if v == now else ""}>{e(t)}</option>' for v, t in items)

        days: dict[str, list[str]] = {}
        year = datetime.now(tz).year
        for r in rows:
            t = datetime.fromtimestamp(r["at"], tz)
            day = f"{f'{t.year}년 ' if t.year != year else ''}{t.month}월 {t.day}일"
            days.setdefault(day, []).append(
                f'<li><time>{t:%H:%M}</time><span>{e(r["text"]).replace("{}", f"<b>{e(r["target"])}</b>")}'
                f'{f"<small>{e(r["detail"])}</small>" if r["detail"] else ""}</span><em>{e(r["actor"])}</em></li>')
        body = "".join(f'<h2 class="sub">{d}</h2><div class="box"><ul class="log">{"".join(x)}</ul></div>' for d, x in days.items())
        if more:
            body += f'<p><a class="gh" href="/admin/log?{e(urlencode({"u": who, "k": kind, "before": rows[-1]["id"]}))}">더 보기</a></p>'
        return self.admin._page(request, me, "관리 기록", (
            f'{CSS}<a class="crumb" href="/admin">← 회원 관리</a><div class="phead"><h1 class="title">관리 기록</h1></div>'
            '<p class="cnt">회원과 권한을 바꾼 일을 1년 동안 남겨요. 비밀번호 같은 값은 적지 않아요.</p>'
            f'<form class="fil"><select name="u" aria-label="회원">{opts("모든 회원", [(n, n) for n in names], who)}</select>'
            f'<select name="k" aria-label="일 종류">{opts("모든 일", KINDS.items(), kind)}</select><button class="gh">보기</button></form>'
            + (body or '<p class="empty">아직 기록이 없어요.</p>')))

    def mount(self, server) -> None:
        server.custom_route("/admin/log", methods=["GET"], include_in_schema=False)(self.index)
