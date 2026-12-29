"""노트 첫 화면의 목록: 보기(종류별·한 목록·고객사별)와 필터(기간·종류·고객사·끝난 일).

노트마다 종류 아이콘·색을 붙이고, 고객사 이름은 제목 앞에서 떼어 꼬리표로 보인다(화면에서만. 파일의 제목은 그대로).
보기는 쿠키로 기억하고(viewer.index), 필터는 주소에만 있다: 다시 열었을 때 노트가 빠져 보이지 않게.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import lru_cache
from typing import Any
from urllib.parse import urlencode

from ..core.colors import suggest
from ..core.schedule import day_of
from ..core.schema import AREAS, CONCEPTS, CUSTOMERS, HUBS, INBOX, LOGS, NOTES, PROJECTS, SCHEDULE
from ..core.templates import TYPE_KIND, label_of

VIEWS = ("kind", "list", "group")
VIEW_COOKIE = "note_view"
TASK, RECORD, MEMO, KNOWLEDGE, THING, BOX, SORT, ETC = "할 일·일정", "기록", "메모", "지식", "대상", "수집함", "분류", "그 밖"
ORDER = (TASK, RECORD, MEMO, KNOWLEDGE, BOX, THING, SORT, ETC)
STATE_KO = {"todo": "할 일", "doing": "진행 중", "hold": "보류", "done": "끝남"}
PERIODS = (("", "전체 기간"), ("today", "오늘"), ("d7", "최근 7일"), ("d30", "최근 30일"), ("month", "이번 달"),
           ("last", "지난달"), ("custom", "직접 고르기"))
NONE = "-"  # 고객사(주제) 없음
PAGE = 50  # '더 보기' 한 번에 늘리는 수
SECTION, OPEN_MAX, GROUP_MAX, THINGS_MAX = 5, 10, 6, 12

_CLASS = {TASK: "k1", RECORD: "k2", MEMO: "k6", KNOWLEDGE: "k3", THING: "k4", BOX: "k6", SORT: "k5", ETC: "k5"}
_PATH = {
    TASK: '<rect x="4" y="4" width="16" height="16" rx="4"/><path d="M8 12l3 3 5-6"/>',
    RECORD: '<path d="M4 5h16v11H11l-5 4v-4H4z"/><path d="M8 9h8M8 12h5"/>',
    MEMO: '<path d="M5 4h14v11l-5 5H5z"/><path d="M14 20v-5h5"/>',
    KNOWLEDGE: '<path d="M12 6c-2-1.500-5-2-8-1.500v13c3-.5 6 0 8 1.500 2-1.500 5-2 8-1.500v-13c-3-.5-6 0-8 1.500zM12 6v13"/>',
    THING: '<circle cx="12" cy="8" r="4"/><path d="M4 20c1-4 4-6 8-6s7 2 8 6"/>',
    SORT: '<path d="M3 6h7l2 2h9v11H3z"/>',
    BOX: '<path d="M4 13l3-8h10l3 8v6H4z"/><path d="M4 13h5l1 2h4l1-2h5"/>',
    ETC: '<circle cx="6" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="18" cy="12" r="1"/>',
}
FOLDER_KIND = {NOTES: KNOWLEDGE, CONCEPTS: THING, PROJECTS: THING, CUSTOMERS: THING, AREAS: SORT, HUBS: SORT,
               LOGS: RECORD, SCHEDULE: TASK, INBOX: BOX}
_e = html.escape


def kind_of(ntype: str | None) -> str:
    return TYPE_KIND.get(ntype or "") or {"hub": SORT, "area": SORT, "inbox": BOX}.get(ntype or "", ETC)


def icon(kind: str, small: bool = False) -> str:
    return (f'<i class="ki {_CLASS.get(kind, "k5")}{" sm" if small else ""}" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" '
            f'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{_PATH.get(kind, _PATH[ETC])}</svg></i>')


def short_title(title: str, names: Iterable[str] = (), record: bool = False) -> str:
    """제목 앞의 고객사 이름과 기록의 날짜를 뗀 것. 떼면 남는 것이 없으면 그대로."""
    t = re.sub(r"^\d{4}-\d\d-\d\d\s+", "", title) if record else title
    for n in names:
        if n and t.lower().startswith(n.lower() + " "):
            t = t[len(n) + 1:].lstrip()
            break
    return t or title


@dataclass
class Row:
    path: str
    title: str
    kind: str
    label: str
    status: str
    summary: str
    number: int | None
    updated: str
    created: str
    groups: list[str]  # 업무는 고객사, 개인은 주제
    props: dict[str, Any]

    @property
    def done(self) -> bool:
        return self.kind == TASK and self.props.get("state") == "done"

    @property
    def open(self) -> bool:
        return self.kind == TASK and not self.done


def make_rows(raw: list[dict], view, personal: bool) -> list[Row]:
    """색인의 줄 → 화면의 줄. 업무 노트에 고객사가 없으면 프로젝트의 고객사를 쓴다."""
    owner = {r["title"].lower(): r["customer"] for r in raw if r["type"] == "project"}
    out = []
    for r in raw:
        kind = kind_of(r["type"])
        if personal:
            groups = [r["title"]] if r["type"] in ("group", "project") else r["project"]
            area = view.area_of(r["path"]) if r["type"] != "area" else None
            if not groups and area and (n := view.node(area)) and n.parent:
                groups = [area]
        elif r["type"] == "customer":
            groups = [r["title"]]
        else:
            groups = r["customer"] or [c for p in r["project"] for c in owner.get(p.lower(), [])]
        out.append(Row(r["path"], r["title"], kind, label_of(r["type"], r["props"].get("form")),
                       r["status"] or "", r["summary"], r["number"], r["updated"], r["created"], list(dict.fromkeys(groups)), r["props"]))
    names: dict[str, str] = {}  # 대소문자만 다른 이름은 하나로
    for x in out:
        x.groups = list(dict.fromkeys(names.setdefault(g.lower(), g) for g in x.groups))
    return out


@dataclass(frozen=True)
class Filter:
    view: str = "kind"
    kind: str = ""
    group: str = ""
    period: str = ""
    start: str = ""
    end: str = ""
    by: str = ""  # ""=고친 날, date=노트에 적힌 날
    hide_done: bool = False
    limit: int = 0

    @classmethod
    def read(cls, qp, saved: str | None) -> Filter:
        v = next((x for x in (qp.get("v"), saved) if x in VIEWS), "kind")
        p = qp.get("p", "")
        s, t = (d.isoformat() if (d := day_of(qp.get(k, ""))) else "" for k in ("a", "b"))
        if s and t and t < s:
            s, t = t, s
        n = qp.get("n", "")
        return cls(view=v, kind=k if (k := qp.get("k", "")) in ORDER else "", group=qp.get("c", "").strip()[:200],
                   period=p if p in dict(PERIODS) else "", start=s if p == "custom" else "", end=t if p == "custom" else "",
                   by="date" if qp.get("by") == "date" else "", hide_done=qp.get("hd") == "1",
                   limit=min(int(n), 5000) if re.fullmatch(r"\d{1,4}", n) else 0)

    @property
    def on(self) -> bool:
        return bool(self.kind or self.group or self.period or self.hide_done)

    def params(self) -> dict[str, str]:
        return {k: v for k, v in (("v", self.view), ("k", self.kind), ("c", self.group), ("p", self.period), ("a", self.start),
                                  ("b", self.end), ("by", self.by if self.period else ""), ("hd", "1" if self.hide_done else ""),
                                  ("n", str(self.limit) if self.limit else "")) if v}

    def url(self, **over) -> str:
        return "/notes?" + urlencode(replace(self, **{"limit": 0, **over}).params())

    def span(self, today: date) -> tuple[date, date] | None:
        first = today.replace(day=1)
        if self.period == "today":
            return today, today
        if self.period in ("d7", "d30"):
            return today - timedelta(days=int(self.period[1:]) - 1), today
        if self.period == "month":
            return first, (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        if self.period == "last":
            return (first - timedelta(days=1)).replace(day=1), first - timedelta(days=1)
        if self.period == "custom" and (self.start or self.end):
            return day_of(self.start) or date.min, day_of(self.end) or date.max
        return None


def _days(r: Row, by: str) -> tuple[date, date] | None:
    """기간 필터가 보는 날. 고친 날이거나, 노트에 적힌 날(일정은 시작부터 기한까지, 기록은 그날, 나머지는 만든 날)."""
    if by == "date":
        ds = [d for k in ("date", "end", "due") if (d := day_of(r.props.get(k)))]
        d = day_of(r.created[:10])
        return (min(ds), max(ds)) if ds else (d, d) if d else None
    d = day_of((r.updated or r.created)[:10])
    return (d, d) if d else None


def pick(rows: list[Row], f: Filter, today: date) -> list[Row]:
    """종류를 뺀 필터를 건 줄. 종류별 건수를 이것으로 센다."""
    span = f.span(today)
    out = []
    for r in rows:
        if f.group and (r.groups if f.group == NONE else f.group.lower() not in [g.lower() for g in r.groups]):
            continue
        if f.hide_done and r.done:
            continue
        if span and not ((d := _days(r, f.by)) and d[0] <= span[1] and span[0] <= d[1]):
            continue
        out.append(r)
    return out


def _md(d: date, today: date) -> str:
    return (f"{d.year}년 " if abs((d - today).days) > 300 else "") + f"{d.month}월 {d.day}일"


def due_text(props: dict[str, Any], today: date) -> tuple[str, str]:
    """일정 오른쪽에 보일 때와 강조(late·soon). 내부 마감이 먼저 오면 그것을 보인다."""
    due, inner, start = (day_of(props.get(k)) for k in ("due", "internal_due", "date"))
    tail = "까지"
    if inner and (not due or today <= inner < due):
        due, tail = inner, " 내부 마감"
    if due:
        left = (due - today).days
        if left < 0:
            return (f"내부 마감 {-left}일 지남" if tail != "까지" else f"{-left}일 지남"), "late"
        return {0: "오늘", 1: "내일"}.get(left, _md(due, today)) + tail, "soon" if left <= 1 else ""
    if start:
        end, left = day_of(props.get("end")) or start, (start - today).days
        if left < 0 <= (end - today).days:
            return "진행 중", "soon"
        m = re.search(r"[T ](\d\d:\d\d)", str(props.get("date")))
        return {0: "오늘", 1: "내일"}.get(left, _md(start, today)) + (f" {m[1]}" if m else ""), "soon" if left in (0, 1) else ""
    return "기한 없음", ""


def _next(r: Row) -> tuple[date, int, str]:
    """하는 일의 순서: 가까운 날 먼저, 날짜 없는 일은 뒤. 같은 날이면 진행 중·할 일·보류 순."""
    ds = [d for k in ("due", "internal_due", "date") if (d := day_of(r.props.get(k)))]
    return min(ds, default=date.max), {"doing": 0, "hold": 2}.get(str(r.props.get("state")), 1), r.title


@lru_cache(maxsize=64)
def _colors(names: tuple[str, ...]) -> dict[str, str]:
    out: dict[str, str] = {}
    for n in names:
        out[n] = suggest(n, list(out.values()), "both")
    return out


class HomeList:
    def __init__(self, rows: list[Row], f: Filter, today: date, url: Callable[[str], str], personal: bool,
                 needs: Callable[[str], bool]):
        self.all, self.f, self.today, self.url, self.personal, self.needs = rows, f, today, url, personal, needs
        self.names = sorted({g for r in rows for g in r.groups}, key=str.lower)
        self.color = _colors(tuple(self.names[:40]))
        self.rows = sorted(pick(rows, f, today), key=lambda r: (r.updated or r.created, r.path), reverse=True)
        self.what = "주제" if personal else "고객사"

    # --- 줄 ---
    def row(self, r: Row, *, mark: bool = True, group: bool = True) -> str:
        if r.kind == TASK:
            st = str(r.props.get("state") or "todo")
            tag = f'<span class="st {_e(st)}">{STATE_KO.get(st, _e(st))}</span>'
            if r.done:
                d = day_of(str(r.props.get("completed") or r.updated)[:10])
                right, cls = _md(d, self.today) if d else "", ""
            else:
                right, cls = due_text(r.props, self.today)
        else:
            tag = f"<span>{_e(r.label)}</span>" if r.label else ""
            d = (day_of(r.props.get("date")) if r.kind == RECORD else None) or day_of((r.updated or r.created)[:10])
            right, cls = _md(d, self.today) if d else "", ""
        ask = '<span class="st hold">AI 보정 필요</span>' if self.needs(r.path) else ""
        cu = "".join(f'<span class="cu"><i style="background:{self.color.get(g, "var(--mut)")}"></i>{_e(g)}</span>' for g in r.groups[:2]) if group else ""
        cat = f'<span>{_e(str(r.props["category"]))}</span>' if r.kind == TASK and r.props.get("category") else ""
        no = f"<span>#{r.number}</span>" if r.number else ""
        return (f'<a class="nr{" dn" if r.done else ""}" href="{self.url(r.path)}" title="{_e(r.title)}">{icon(r.kind) if mark else ""}'
                f'<span class="nb"><span class="nt">{_e(short_title(r.title, r.groups, r.kind == RECORD))}</span>'
                f'<span class="nm">{tag}{ask}{cu}{cat}{no}<span class="nw in {cls}">{right}</span></span></span><span class="nw {cls}">{right}</span></a>')

    def sec(self, name: str, n: int, body: str, kind: str = "", more: str = "", label: str = "모두 보기", ident: str = "") -> str:
        link = f'<a href="{_e(more)}">{_e(label)} →</a>' if more else ""
        return (f'<section class="ks"{f" id={ident}" if ident else ""}><h2>{icon(kind, True) if kind else ""}<b>{_e(name)}</b>'
                f'<small>{n}</small>{link}</h2><div class="box">{body}</div></section>')

    def _more(self, total: int, shown: int) -> str:
        return (f'<a class="moreline" href="{_e(self.f.url(limit=shown + PAGE))}"><span>{total - shown}건 더 보기</span>'
                '<span aria-hidden="true">→</span></a>') if total > shown else ""

    @staticmethod
    def _by_state(rows: list[Row]) -> list[Row]:
        """하는 일(가까운 날 먼저) → 나머지(최근 먼저) → 끝난 일."""
        return [*sorted((r for r in rows if r.open), key=_next), *(r for r in rows if r.kind != TASK), *(r for r in rows if r.done)]

    # --- 보기 ---
    def _kinds(self) -> str:
        by: dict[str, list[Row]] = {}
        for r in self.rows:
            by.setdefault(r.kind, []).append(r)
        out = []
        tasks = by.get(TASK, [])
        todo, done = sorted((r for r in tasks if r.open), key=_next), [r for r in tasks if r.done]
        past = {"more": self.f.url(kind=TASK) + "#done", "label": f"끝난 일 {len(done)}건"} if done else {}
        if todo:
            out.append(self.sec("하는 일", len(todo), "".join(self.row(r, mark=False) for r in todo[:OPEN_MAX]), TASK,
                                **(past or ({"more": self.f.url(kind=TASK)} if len(todo) > OPEN_MAX else {}))))
        elif done:
            out.append(self.sec("하는 일", 0, '<p class="none">하는 일이 없어요</p>', TASK, **past))
        for kind in (RECORD, MEMO, KNOWLEDGE, BOX, ETC):
            if rows := by.get(kind):
                out.append(self.sec(kind if kind in (BOX, ETC) else f"최근 {kind}", len(rows),
                                    "".join(self.row(r, mark=False) for r in rows[:SECTION]), kind,
                                    self.f.url(kind=kind) if len(rows) > SECTION else ""))
        if things := by.get(THING):
            labels: dict[str, list[Row]] = {}
            for r in things:
                labels.setdefault(r.label or THING, []).append(r)
            body = ""
            for name, rows in sorted(labels.items(), key=lambda kv: -len(kv[1])):
                links = " · ".join(f'<a href="{self.url(r.path)}">{_e(r.title)}</a>' for r in rows[:THINGS_MAX])
                rest = f' · <a href="{_e(self.f.url(kind=THING))}">외 {len(rows) - THINGS_MAX}건</a>' if len(rows) > THINGS_MAX else ""
                body += f"<div><span>{_e(name)} {len(rows)}</span><p>{links}{rest}</p></div>"
            out.append(self.sec(THING, len(things), f'<div class="ob">{body}</div>', THING, self.f.url(kind=THING)))
        return "".join(out)

    def _one_kind(self) -> str:
        """종류 하나만 골랐을 때(종류별 보기): 할 일은 하는 일과 끝난 일로, 대상은 고객사·사람처럼 이름별로 나눈다."""
        rows, top = [r for r in self.rows if r.kind == self.f.kind], self.f.limit or 100
        if self.f.kind == TASK:
            parts = [("하는 일", sorted((r for r in rows if r.open), key=_next), ""), ("끝난 일", [r for r in rows if r.done], "done")]
        elif self.f.kind in (THING, SORT, ETC):
            labels: dict[str, list[Row]] = {}
            for r in rows:
                labels.setdefault(r.label or self.f.kind, []).append(r)
            parts = [(k, sorted(v, key=lambda r: r.title), "") for k, v in sorted(labels.items(), key=lambda kv: -len(kv[1]))]
        else:
            parts = [(self.f.kind, rows, "")]
        out, left = "", top
        for name, items, ident in parts:
            if items and left > 0:
                out += self.sec(name, len(items), "".join(self.row(r, mark=False) for r in items[:left]), self.f.kind, ident=ident)
                left -= len(items)
        return out + self._more(len(rows), min(top, len(rows)))

    def _list(self) -> str:
        rows, top = [r for r in self.rows if r.kind == self.f.kind or not self.f.kind and r.kind != SORT], self.f.limit or 30
        return f'<div class="box">{"".join(self.row(r) for r in rows[:top])}</div>{self._more(len(rows), top)}' if rows else ""

    def _groups(self) -> str:
        rows = [r for r in self.rows if r.kind == self.f.kind or not self.f.kind and r.kind not in (THING, SORT)]
        by: dict[str, list[Row]] = {}
        for r in rows:  # 최근에 고친 노트가 있는 묶음 먼저
            for g in r.groups or [""]:
                by.setdefault(g, []).append(r)
        if self.f.group and self.f.group != NONE:
            by = {g: v for g, v in by.items() if g.lower() == self.f.group.lower()}
        rest = by.pop("", None)
        out = []
        for g, items in [*by.items(), *([("", rest)] if rest else [])]:
            top = (self.f.limit or 100) if self.f.group else GROUP_MAX
            more = self.f.url(group=g or NONE) if len(items) > top and not self.f.group else ""
            out.append(self.sec(g or f"{self.what} 없음", len(items), "".join(self.row(r, group=False) for r in self._by_state(items)[:top]), more=more)
                       + (self._more(len(items), top) if self.f.group else ""))
        return "".join(out)

    # --- 위쪽 버튼 ---
    def chips(self) -> str:
        f = replace(self.f, kind="")
        n: dict[str, int] = {}
        for r in self.rows:
            n[r.kind] = n.get(r.kind, 0) + 1
        out = f'<a{"" if self.f.kind else " class=on aria-current=true"} href="{_e(f.url())}">전체</a>'
        for k in ORDER:
            if n.get(k) or k == self.f.kind:
                on = ' on" aria-current="true' if k == self.f.kind else ""
                out += f'<a class="nk{on}" href="{_e(f.url(kind=k))}">{icon(k, True)}{k} {n.get(k, 0)}</a>'
        return f'<div class="chips nks" role="group" aria-label="종류">{out}</div>'

    def bar(self) -> str:
        f = self.f
        names = {"kind": "종류별", "list": "한 목록", "group": f"{self.what}별"}
        seg = "".join(f'<a href="{_e(f.url(view=v))}"{" class=on aria-current=true" if v == f.view else ""}>{names[v]}</a>' for v in VIEWS)
        def opts(items, cur):
            return "".join(f'<option value="{_e(v)}"{" selected" if v == cur else ""}>{_e(t)}</option>' for v, t in items)
        cur = next((g for g in self.names if g.lower() == f.group.lower()), f.group)
        groups = [("", f"{self.what} 전체"), *((g, g) for g in self.names), (NONE, f"{self.what} 없음")]
        if cur and cur not in dict(groups):
            groups.append((cur, cur))
        keep = "".join(f'<input type="hidden" name="{k}" value="{_e(v)}">' for k, v in (("v", f.view), ("k", f.kind)) if v)
        clear = f'<a class="nclr" href="{_e(Filter(view=f.view).url())}">필터 지우기</a>' if f.on else ""
        return (f'<form class="nfil" method="get" action="/notes">{keep}<div class="nf1"><div class="seg" role="group" aria-label="보기">{seg}</div>'
                f'<select name="p" aria-label="기간"{" class=on" if f.period else ""}>{opts(PERIODS, f.period)}</select>'
                f'<select name="c" aria-label="{self.what}"{" class=on" if f.group else ""}>{opts(groups, cur)}</select>'
                f'<label class="nhd"><input type="checkbox" name="hd" value="1"{" checked" if f.hide_done else ""}>끝난 일 숨기기</label>{clear}</div>'
                f'<div class="nf2" data-p="{f.period}"><span class="nday"><input type="date" name="a" value="{f.start}" aria-label="시작 날짜">'
                f'<span>~</span><input type="date" name="b" value="{f.end}" aria-label="끝 날짜"></span>'
                f'<select name="by" aria-label="기간 기준">{opts((("", "고친 날 기준"), ("date", "일정·기록 날짜 기준")), f.by)}</select>'
                '<button class="nap">적용</button></div></form>')

    def render(self) -> str:
        f = self.f
        if f.view == "list":
            body = self._list()
        elif f.view == "group":
            body = self._groups()
        else:
            body = self._one_kind() if f.kind else self._kinds()
        if not body:
            body = ('<p class="empty">조건에 맞는 노트가 없어요.</p>' if f.on else
                    '<p class="empty">아직 개인 노트가 없어요. AI에게 "개인 메모로 남겨 줘"처럼 말하면 여기에 보여요.</p>' if self.personal else
                    '<p class="empty">아직 노트가 없습니다.</p>')
        return self.chips() + self.bar() + body


CSS = """
:root{--k1:#2f5f96;--k1b:#e3ecf7;--k2:#8a5a0f;--k2b:#f8ecd4;--k3:#22684c;--k3b:#dcefe4;--k4:#994a33;--k4b:#f8e5de;--k5:#66509a;--k5b:#ece6f7;--k6:#53605a;--k6b:#e6eae7}
@media(prefers-color-scheme:dark){:root{--k1:#a5c6ee;--k1b:#22344a;--k2:#ecc583;--k2b:#40321a;--k3:#9fd8b8;--k3b:#1f3a2c;--k4:#f0b09c;--k4b:#46291f;--k5:#c9b8ee;--k5b:#33294a;--k6:#c3ccc7;--k6b:#343a36}}
.ki{flex:none;width:32px;height:32px;border-radius:9px;display:inline-flex;align-items:center;justify-content:center}.ki svg{width:18px;height:18px}
.ki.sm{width:22px;height:22px;border-radius:6px}.ki.sm svg{width:13px;height:13px}
.k1{color:var(--k1);background:var(--k1b)}.k2{color:var(--k2);background:var(--k2b)}.k3{color:var(--k3);background:var(--k3b)}
.k4{color:var(--k4);background:var(--k4b)}.k5{color:var(--k5);background:var(--k5b)}.k6{color:var(--k6);background:var(--k6b)}
.nks{align-items:center;margin-bottom:12px}.chips a.nk{display:inline-flex;align-items:center;gap:7px;padding:5px 12px 5px 6px}
.nfil{margin:0 0 20px}.nf1,.nf2{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.nf2{margin-top:8px}
.nf2[data-p=""]{display:none}.nf2:not([data-p=custom]) .nday{display:none}.nday{display:inline-flex;align-items:center;gap:6px}
.nfil select,.nfil input[type=date],.nap{height:36px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);font:inherit;font-size:13px;padding:0 8px;max-width:190px}
.nfil select.on{border-color:var(--acc);color:var(--acc);font-weight:600}.nhd{display:inline-flex;align-items:center;gap:6px;font-size:13px;white-space:nowrap;cursor:pointer;min-height:36px}
.nclr{font-size:13px;white-space:nowrap}.nf2:not([data-p=custom]) .nap{display:none}.nf1 .seg{flex:none}
.ks{margin:0 0 22px;scroll-margin-top:70px}.ks h2{display:flex;align-items:center;gap:8px;font-size:16px;margin:0 0 8px}.ks h2 small{color:var(--mut);font-weight:400;font-size:13px}
.ks h2 a{margin-left:auto;font-size:13px;font-weight:500}.ks .box{margin:0}.ks .none{margin:0;padding:12px 16px;color:var(--mut);font-size:14px}
.nr{display:flex;align-items:center;gap:12px;padding:10px 16px;border-top:1px solid var(--line);color:var(--fg)}.nr:first-child{border-top:0}
.nr:hover{background:var(--soft);text-decoration:none}.nb{flex:1;min-width:0}.nt{display:block;font-weight:500;font-size:15px;line-height:1.45;overflow-wrap:anywhere}
.nm{display:flex;flex-wrap:wrap;gap:2px 9px;align-items:center;font-size:12.5px;color:var(--mut);margin-top:3px}
.nw{flex:none;font-size:13px;color:var(--mut)}.nw.soon{color:var(--draft-fg);font-weight:600}.nw.late{color:#b42318;font-weight:600}
.nm .st{padding:0 8px;border-radius:99px;background:var(--soft);color:var(--fg)}.nm .st.doing{background:var(--k1b);color:var(--k1);font-weight:600}
.nm .st.hold{background:var(--draft-bg);color:var(--draft-fg)}.nm .st.done{background:none;padding:0;color:var(--mut)}
.nw.in{display:none;margin-left:auto}.dn .nt{color:var(--mut);font-weight:400}.dn .ki{opacity:.55}.cu{color:var(--fg);display:inline-flex;align-items:center;gap:5px}.cu i{width:8px;height:8px;border-radius:3px;flex:none}
.ob>div{display:grid;grid-template-columns:96px 1fr;gap:12px;padding:9px 16px;border-top:1px solid var(--line);font-size:14px}.ob>div:first-child{border-top:0}
.ob span{color:var(--mut);font-size:13px;line-height:1.7}.ob p{margin:0;line-height:1.7}.ob a{color:var(--fg)}
.card .row>.ki{margin-top:2px}.card .row>.ki+b{flex:1}
.tree summary,.tree details>a{align-items:center}.tree a .tt{flex:1;min-width:0}.tree a.dn .tt{color:var(--mut)}.tree a.dn .ki{opacity:.55}.tree a.cur .tt{color:inherit}
.tree details>a .ki{width:18px;height:18px;border-radius:5px;align-self:flex-start;margin-top:1px}.tree details>a .ki svg{width:11px;height:11px}
@media(prefers-color-scheme:dark){.nw.late{color:#f08a7a}}
@media(max-width:860px){.nr{padding:11px 14px}.nr>.nw{display:none}.nw.in{display:inline}.ob>div{grid-template-columns:80px 1fr;padding:9px 14px}.ob a{display:inline-block;padding:2px 0}
.nks,.nf1{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;margin-left:-18px;margin-right:-18px;padding:0 18px}.nks a,.nf1>*{flex:none}
.nfil select,.nfil input[type=date],.nap{height:40px;font-size:16px}.nf1 .seg a{padding:9px 12px}}
"""

# 고르면 바로 적용한다. '직접 고르기'만 날짜 칸을 먼저 보여 준다.
JS = r"""
document.querySelectorAll('form.nfil').forEach(f => {
  const p = f.elements.p, box = f.querySelector('.nf2');
  const go = () => { f.querySelectorAll('input,select').forEach(x => { if (!x.value || (p.value !== 'custom' && (x.name === 'a' || x.name === 'b'))) x.disabled = true; }); f.submit(); };
  f.addEventListener('submit', e => { e.preventDefault(); go(); });
  f.addEventListener('change', e => {
    if (e.target === p) { box.dataset.p = p.value; if (p.value === 'custom') { f.elements.a.focus(); return; } }
    if (e.target.type !== 'date') go();
  });
});
addEventListener('pageshow', () => document.querySelectorAll('form.nfil :disabled').forEach(x => { x.disabled = false; }));
"""
