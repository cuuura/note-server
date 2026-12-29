"""상황 모으기: 일 하나·고객사(프로젝트)·오늘에 이어진 노트와 일정을 AI에게 한 번에 준다(MCP get_context).

노트에 이미 있는 속성(고객사·프로젝트·관련 노트·기한)과 링크를 따라 모으고, 말이 달라도 뜻이 비슷한 노트를 더한다(core.semantic).
본문은 이어 할 노트 하나만 주고, 나머지는 번호·제목·한 줄 요약이다. 폐기된 노트는 빼고 검증된 노트를 앞에 둔다.
목록이 길어 잘리면 more에 남은 건수를 적는다. AI가 전부 본 것처럼 답하지 않게 하기 위해서다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from . import progress
from .errors import NoteError
from .graph_check import suggest
from .note import Note, body_links, link_targets
from .schedule import day_of, deadline, inner_deadline, task_span
from .schema import AREAS, CONCEPTS, CUSTOMERS, HUBS, INBOX, LOGS, META, NOTES, PROJECTS, UNCHECKED

if TYPE_CHECKING:
    from .vault import Vault

TODAY = frozenset({"", "today", "오늘"})
LIMIT = 10  # 목록 하나에 담는 건수
DONE_DAYS = 30  # '최근에 끝난 일'로 보는 기간
SOON_DAYS = 7  # '다가오는 일'로 보는 기간
STALE_DAYS = 7  # 이만큼 바뀌지 않았으면 '멈춘 일'
BODY_MAX = 8000
CASES = 5  # 고객사·프로젝트에서 비슷한 사례를 찾아볼 일의 수, 보여 줄 사례의 수
_TEXT_MAX = 200
_KNOWLEDGE = frozenset({NOTES, CONCEPTS, LOGS})
_OUTSIDE = frozenset({HUBS, AREAS, META, INBOX, CUSTOMERS, PROJECTS})  # 관련 노트로 치지 않는 폴더
_WIKI = re.compile(r"\[\[(?:[^\]|]*\|)?([^\]]+)\]\]")


def gather(vault: Vault, about: str = "") -> dict[str, Any]:
    vault.maybe_sync()
    vault.fresh_inbox()
    rows = _load(vault)
    about = (about or "").strip()
    if about.lower() in TODAY:
        return _day(vault, rows)
    rel = _find(vault, rows, about)
    vault.guard_unchecked(rel)
    if rel in rows and rel.split("/", 1)[0] in (CUSTOMERS, PROJECTS):
        return _subject(vault, rows, rel)
    return _note(vault, rows, rel)


# --- 자료 읽기 ---
def _load(vault: Vault) -> dict[str, dict[str, Any]]:
    """경로 → 노트 한 건. 비밀 노트와 사용자가 아직 확인하지 않은 수집함 노트는 뺀다."""
    return {r["path"]: r for r in vault.index.context_rows() if r["status"] not in UNCHECKED}


def _find(vault: Vault, rows: dict[str, dict], about: str) -> str:
    """경로·제목·별칭·번호로 찾고, 없으면 고객사·프로젝트 이름의 일부('배재대')로 찾는다."""
    try:
        return vault.locate(about)
    except NoteError as e:
        if e.code != "not_found":
            raise
    key = about.lower().replace(" ", "")
    if len(key) >= 2:
        for folder in (CUSTOMERS, PROJECTS):
            hits = [r for p, r in rows.items() if p.startswith(folder + "/") and r["status"] != "outdated"
                    and any(key in n.lower().replace(" ", "") for n in (r["title"], *r["aliases"]))]
            if len(hits) == 1:
                return hits[0]["path"]
            if hits:
                raise NoteError("ambiguous", f"'{about}'에 맞는 것이 여럿입니다.", fix="사용자에게 어느 것인지 물어보세요.",
                                details={"candidates": [{"number": r["number"], "title": r["title"]} for r in hits[:LIMIT]]})
    found = [h for h in vault.search(about, limit=5)["results"] if h["path"] in rows]
    if found:
        raise NoteError("not_found", f"그 이름의 노트가 없습니다: {about}",
                        fix="candidates는 글자나 뜻이 비슷한 노트입니다. 맞는 것이 있으면 그 번호로 다시 부르고, 확실하지 않으면 사용자에게 물어보세요.",
                        details={"candidates": [_brief(rows[h["path"]]) for h in found]})
    raise NoteError("not_found", f"노트를 찾지 못했습니다: {about}",
                    fix="낱말을 줄여 search로 찾은 뒤 번호('#12')나 고객사·프로젝트 이름으로 다시 부르세요.")


def _is_task(r: dict) -> bool:
    return r["type"] == "task"


def _is_open(r: dict) -> bool:
    return _is_task(r) and (r["props"].get("state") or "todo") != "done"


def _cut(text: str, size: int = _TEXT_MAX) -> str:
    text = " ".join(_WIKI.sub(r"\1", text).split())
    return text if len(text) <= size else text[:size].rstrip() + "…"


def _last(r: dict) -> str:
    """요청·장애의 마지막 경과 '12월 23일: ...'. 기한 변경 문장은 건너뛴다."""
    sec = Note.parse(r["body"]).section(progress.SECTION)
    e = progress.last(progress.parse(sec.content)) if sec else None
    return _cut(f"{e.when}: {e.text}" if e.when else e.text) if e else ""


def _brief(r: dict, **more: Any) -> dict[str, Any]:
    """목록에 넣을 한 줄. 일정이면 상태·날짜·마지막 경과를 함께."""
    out: dict[str, Any] = {"number": r["number"], "title": r["title"], "type": r["type"], "status": r["status"]}
    if r["number"] is None:  # 번호가 없으면 경로로 읽는다
        out["path"] = r["path"]
    last = ""
    if _is_task(r):
        pr = r["props"]
        out["state"] = pr.get("state") or "todo"
        out.update({k: pr[k] for k in ("date", "end", "due", "internal_due", "owner", "priority", "form", "completed")
                    if pr.get(k) not in (None, "")})
        last = _last(r)
        if last:
            out["last_progress"] = last
    if not last and r["summary"]:
        out["summary"] = _cut(r["summary"])
    return {**out, **more}


def _put(out: dict[str, Any], key: str, items: Iterable[dict], limit: int = LIMIT) -> None:
    items = list(items)
    if items:
        out[key] = items[:limit]
    if len(items) > limit:
        out.setdefault("more", {})[key] = len(items) - limit


def _in_order(tasks: Iterable[dict]) -> list[dict]:
    """기한(없으면 날짜)이 이른 것부터. 날짜 없는 일은 뒤."""
    def key(r: dict):
        d = deadline(r["props"]) or day_of(r["props"].get("date"))
        return d or date.max, r["title"]
    return sorted(tasks, key=key)


def _best(rows: Iterable[dict]) -> list[dict]:
    """검증된 노트 먼저, 그 안에서는 최근에 고친 것 먼저."""
    return sorted(sorted(rows, key=lambda r: r["updated"], reverse=True), key=lambda r: r["status"] != "verified")


def _done_since(rows: Iterable[dict], since: date) -> list[dict]:
    done = [(day_of(str(r["props"].get("completed") or r["updated"])[:10]), r) for r in rows
            if _is_task(r) and r["props"].get("state") == "done"]
    return [r for d, r in sorted((x for x in done if x[0] and x[0] >= since), key=lambda x: x[0], reverse=True)]


def _belongs(rows: dict[str, dict], key: str, title: str) -> list[dict]:
    low = title.lower()
    return [r for r in rows.values() if r["status"] != "outdated" and r["path"].split("/", 1)[0] != INBOX
            and low in (x.lower() for x in link_targets(r["props"].get(key)))]


def _pool(rows: dict[str, dict]) -> dict[str, dict]:
    """비슷한 노트로 보일 수 있는 것: 지식·기록·일정. 지난 내용은 뺀다."""
    return {p: r for p, r in rows.items() if r["status"] != "outdated"
            and (p.split("/", 1)[0] in (NOTES, LOGS) or _is_task(r)) and r["type"] != "person"}


def _cases(vault: Vault, rows: dict[str, dict], tasks: list[dict], mine: list[dict]) -> list[dict]:
    """끝나지 않은 일마다, 다른 곳에서 겪은 뜻이 비슷한 노트. for는 어느 일과 비슷한지."""
    pool = _pool(rows).keys() - {r["path"] for r in mine}
    out: dict[str, dict] = {}
    for t in tasks[:CASES]:
        for p, passage in vault.alike(t["path"], pool):
            if p in out:
                out[p]["for"].append(t["number"])
                continue
            who = link_targets(rows[p]["props"].get("customer"))
            out[p] = _brief(rows[p], passage=_cut(passage), **({"customer": who[0]} if who else {}), **{"for": [t["number"]]})
    return list(out.values())


# --- 고객사·프로젝트 ---
def _subject(vault: Vault, rows: dict[str, dict], rel: str) -> dict[str, Any]:
    me = rows[rel]
    kind = "customer" if rel.startswith(CUSTOMERS + "/") else "project"
    today = vault._now().date()
    mine = _belongs(rows, kind, me["title"])
    out: dict[str, Any] = {"ok": True, "kind": kind, "today": today.isoformat(), "about": _brief(me)}
    body = me["body"].strip()
    out["about"]["body"] = body[:BODY_MAX]
    if len(body) > BODY_MAX:
        out["about"]["body_cut"] = True
    if kind == "customer":
        _put(out, "projects", (_brief(r, project_state=r["props"].get("state")) for r in mine if r["type"] == "project"))
    tasks = _in_order(r for r in mine if _is_open(r))
    _put(out, "open_tasks", (_brief(r) for r in tasks), 20)
    _put(out, "recently_done", (_brief(r) for r in _done_since(mine, today - timedelta(days=DONE_DAYS))))
    _put(out, "knowledge", (_brief(r) for r in _best(r for r in mine if r["path"].split("/", 1)[0] in _KNOWLEDGE
                                                     and r["type"] != "person")))
    _put(out, "people", (_brief(r) for r in _best(r for r in mine if r["type"] == "person")))
    _put(out, "similar_cases", _cases(vault, rows, [r for r in tasks if r["props"].get("state") != "hold"], mine), CASES)
    return out


# --- 노트 하나 ---
def links_of(r: dict) -> set[str]:
    out = set(body_links(r["body"]))
    for k, v in r["props"].items():
        if k not in ("area", "parent"):
            out.update(link_targets(v))
    return {x.lower() for x in out}


def _note(vault: Vault, rows: dict[str, dict], rel: str) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True, "kind": "note", "today": vault._now().date().isoformat()}
    note = vault.read_for_agent(rel)
    note.pop("ok", None)
    note.pop("backlinks", None)  # 아래 linked에 요약과 함께 준다
    if len(note.get("body") or "") > BODY_MAX:
        note["body"] = note["body"][:BODY_MAX]
        note["body_cut"] = "본문이 길어 앞부분만 있습니다. 전체는 read_note로 읽으세요."
    out["note"] = note
    if note.get("sealed") or rel not in rows:
        return out
    me, names = rows[rel], vault.index.titles()
    to = {p for x in links_of(me) if (p := names.get(x)) in rows} - {rel}
    back = {p for p, r in rows.items() if p != rel and any(names.get(x) == rel for x in links_of(r))}
    near = [rows[p] for p in sorted(to | back) if rows[p]["status"] != "outdated"]
    source = {p for x in link_targets(me["props"].get("source")) if (p := names.get(x.lower())) in rows}
    shown = {rel}

    def take(key: str, items: Iterable[dict], limit: int = LIMIT) -> None:
        items = [r for r in items if r["path"] not in shown]
        shown.update(r["path"] for r in items)
        _put(out, key, (_brief(r, **({"passage": says[r["path"]]} if r["path"] in says else {})) for r in items), limit)

    says: dict[str, str] = {}  # 뜻이 비슷한 노트 → 비슷한 대목
    take("sources", (rows[p] for p in sorted(source)))
    take("people", (r for r in near if r["type"] == "person"))
    linked = [r for r in near if r["path"].split("/", 1)[0] not in _OUTSIDE]
    take("linked", [*_in_order(r for r in linked if _is_open(r)), *_best(r for r in linked if not _is_open(r))])

    pool = _pool(rows)
    says = {p: _cut(t) for p, t in vault.alike(rel, pool.keys() - shown)}
    pool[rel] = me
    found = suggest({p: {k: r[k] for k in ("title", "aliases", "body")} for p, r in pool.items()}, [rel], {rel: shown})
    take("similar", (rows[p] for p in dict.fromkeys([*says, *(x["path"] for x in found.get(rel, []))])))
    # 같은 고객사(없으면 같은 프로젝트)의 진행 중인 일과 지식
    for key in ("customer", "project"):
        titles = link_targets(me["props"].get(key))
        if titles:
            same = _belongs(rows, key, titles[0])
            out["same"] = {key: titles[0]}
            take("same_open_tasks", _in_order(r for r in same if _is_open(r)))
            take("same_knowledge", _best(r for r in same if r["path"].split("/", 1)[0] in (NOTES, CONCEPTS)
                                         and r["type"] != "person"))
            break
    return out


# --- 오늘 ---
def _mine(owner: Any) -> bool:
    who = _WIKI.sub(r"\1", str(owner or "")).strip()
    return not who or "나" in re.split(r"[·,/\s]+", who)


def _day(vault: Vault, rows: dict[str, dict]) -> dict[str, Any]:
    today = vault._now().date()
    out: dict[str, Any] = {"ok": True, "kind": "day", "today": today.isoformat(), "weekday": "월화수목금토일"[today.weekday()]}
    groups: dict[str, list[dict]] = {k: [] for k in ("overdue", "today_tasks", "upcoming", "stale", "undated")}
    held = 0
    for r in _in_order(r for r in rows.values() if _is_open(r)):
        pr = r["props"]
        if pr.get("state") == "hold":
            held += 1
            continue
        span, due, inner = task_span(pr), deadline(pr), inner_deadline(pr)
        touched = day_of(r["updated"][:10])
        if span and (span[1] < today or (due and due < today)):
            group = "overdue"
        elif inner == today:
            group = "today_tasks"
        elif span and span[0] <= today and (due is None or due == today or day_of(pr.get("date"))):
            group = "today_tasks"
        elif span and min(span[0], inner if inner and inner > today else span[0]) <= today + timedelta(days=SOON_DAYS):
            group = "upcoming"
        elif touched and (today - touched).days >= STALE_DAYS:
            group = "stale"
        elif not span:
            group = "undated"
        else:
            continue  # 한참 뒤의 일
        more: dict[str, Any] = {k: link_targets(pr.get(k))[0] for k in ("customer", "project") if link_targets(pr.get(k))}
        if not _mine(pr.get("owner")):
            more["waiting"] = True  # 다른 사람이 할 차례다
        if touched and (today - touched).days >= STALE_DAYS:
            more["days_unchanged"] = (today - touched).days
        groups[group].append(_brief(r, **more))
    for k, items in groups.items():
        _put(out, k, items)
    counts = {
        "unsure": len(vault.ask_groups()), "edit_proposals": len(vault.pending_proposals()),
        "area_requests": len(vault.area_requests.pending()),
        "inbox_to_check": sum(1 for r in vault.index.list(folder=INBOX) if r["status"] == "check"),
        "inbox_to_organize": sum(1 for r in vault.index.list(folder=INBOX) if r["status"] == "new"),
        "tasks_on_hold": held,
    }
    out["waiting_for_user"] = {k: v for k, v in counts.items() if v}
    plan = vault.schedule(start=today.isoformat(), end=(today + timedelta(days=SOON_DAYS)).isoformat())
    out["holidays"] = plan["holidays"]
    return out
