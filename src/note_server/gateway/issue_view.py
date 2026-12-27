"""요청·장애 노트 화면: 맨 위 카드(상태·기한·담당·마지막 경과), 경과 목록, 항목 순서.

'지금 상황'을 따로 쓰지 않는다. 마지막 경과(기한 변경 문장은 빼고)를 맨 위에 보여 준다.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from typing import Any

from ..core import progress
from ..core.note import Note
from ..core.schedule import parse_when

STATES = {"todo": "할 일", "doing": "진행 중", "hold": "보류", "done": "끝남"}
ORDER = (progress.SECTION, "다음 할 일", "요청 내용", "원인", "완료 조건")
LOG = "진행 기록"
SHOWN = 10  # 앞뒤 일의 경과는 이만큼만 펴 두고 나머지는 접는다
SLOT = "nn-progress-slot"  # 본문을 그린 뒤 경과 목록으로 바꿀 자리
_WEEK = "월화수목금토일"
_LOG_LINE = re.compile(r"^- (\d{4}-\d\d-\d\d) (\d\d:\d\d) ([^:\n]{1,80}?): (.*)$")
_CHANGE = re.compile(r"^(\w+): (.*?) → (.*)$")

CSS = """
.wcard{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 20px;margin:20px 0 0}
.wcard .wtop{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;margin:0 0 14px;font-size:14px;color:var(--mut)}
.wcard .wtop span,.wcard .wtop b{display:inline}.wcard .wtop b{color:var(--fg);font-weight:600}.wst{display:inline-flex;margin:0;border-radius:9px;background:var(--soft);padding:3px}
.wst button{border:0;background:none;font:inherit;font-size:13px;padding:6px 12px;border-radius:7px;color:var(--mut);cursor:pointer}
.wst button.on{background:var(--acc);color:var(--acc-fg);font-weight:600;cursor:default}
.wcard h2{margin:0 0 6px;font-size:14px;font-weight:600;color:var(--mut)}
.wcard .now{font-size:18px;line-height:1.6;overflow-wrap:anywhere}.wcard .now p{margin:0}.wcard .now.none{font-size:15px;color:var(--mut)}
.body .tl{list-style:none;margin:12px 0 0;padding:0}.body .tl>li{display:grid;margin:0;grid-template-columns:84px minmax(0,1fr);gap:14px;padding:0 0 16px}
.tl .d{color:var(--mut);font-size:14px;padding-top:2px}.tl .x p{margin:0}.tl small{display:block;color:var(--mut);font-size:12.5px;margin-top:2px}
.wadd{margin:-34px 0 0;font-size:13px}.wadd summary{list-style:none;width:max-content;margin-left:auto;color:var(--acc);cursor:pointer;padding:4px 0}
.wadd summary::-webkit-details-marker{display:none}.wadd form{display:flex;flex-direction:column;gap:8px;margin:8px 0 4px}
.wadd textarea{width:100%;box-sizing:border-box;font:inherit;font-size:16px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--card);color:var(--fg)}
.wadd button{align-self:flex-end;cursor:pointer;font:inherit}
.chain{margin:14px 0 0;padding:12px 0 0;border-top:1px solid var(--line);font-size:14px;line-height:1.5;display:flex;flex-direction:column;gap:8px}
.wcard.only .chain{margin:0;padding:0;border:0}
.chain .ln{display:grid;grid-template-columns:52px minmax(0,1fr) auto;gap:10px;color:var(--fg)}.chain .k{color:var(--mut)}.chain .st{white-space:nowrap}
.tls{margin-top:12px}.tls>.sep{font-size:14px;color:var(--mut);border-top:1px solid var(--line);margin:6px 0 0;padding:14px 0 0}
.tls>.sep:first-child{border:0;margin:0;padding:0}.tls .old summary{font-size:14px;color:var(--acc);cursor:pointer;margin:0 0 12px}
@media(max-width:600px){.chain .ln{grid-template-columns:48px minmax(0,1fr)}.chain .st{grid-column:2}.wcard{padding:16px}.body .tl>li{grid-template-columns:66px minmax(0,1fr);gap:10px}
.wst{display:grid;grid-template-columns:repeat(4,1fr);width:100%}.wst button{padding:9px 4px}}
"""


def is_issue(props: dict[str, Any]) -> bool:
    return props.get("type") == "task" and props.get("form") == "issue"


def day_ko(v: Any) -> str:
    """'12월 29일(화) 15:00'. 날짜로 읽을 수 없으면 적힌 그대로."""
    try:
        w = parse_when(v)
    except ValueError:
        return str(v)
    if isinstance(w, str):
        return f"{day_ko(w[:10])} {w[11:16]}"
    return f"{w.month}월 {w.day}일({_WEEK[w.weekday()]})"


def split(body: str) -> tuple[str, list[progress.Entry] | None, dict[str, str]]:
    """본문을 (화면 순서로 다시 놓은 마크다운, 경과 항목, 진행 기록)으로.
    경과를 목록으로 읽을 수 없으면 항목은 None이고 쓴 그대로 본문에 남긴다."""
    note = Note.parse(body)
    logs = note.section(LOG)
    kept = [s for s in note.sections if s.name != LOG]
    sec = note.section(progress.SECTION)
    entries = progress.parse(sec.content) if sec else []
    kept.sort(key=lambda s: ORDER.index(s.name) if s.name in ORDER else len(ORDER))
    parts = [note.lead.strip()] if note.lead.strip() else []
    if entries is not None:
        parts.append(f"## {progress.SECTION}\n\n{SLOT}")
        kept = [s for s in kept if s.name != progress.SECTION]
    parts += [f"## {s.name}\n\n{s.content.strip()}" for s in kept if s.content.strip()]
    return "\n\n".join(parts), entries, _log(logs.content if logs else "")


def _log(content: str) -> dict[str, str]:
    """진행 기록 줄 → {'2026-12-25 17:46\\t누가': '기한: ... → ...'}."""
    out: dict[str, str] = {}
    for x in content.splitlines():
        m = _LOG_LINE.match(x.strip())
        if m:
            key = f"{m[1]} {m[2]}\t{m[3]}"
            out[key] = "; ".join(y for y in (out.get(key), m[4]) if y)
    return out


def say_change(text: str, names: dict[str, str], values: dict[str, dict]) -> str:
    """'state: doing → done; 일정 페이지에서' → '상태: 진행 중 → 끝남; 일정 페이지에서'."""
    out = []
    for part in text.split("; "):
        bits = []
        for x in part.split(", "):
            m = _CHANGE.match(x)
            if m and m[1] in names:
                v = values.get(m[1], {})
                x = f"{names[m[1]]}: {v.get(m[2], m[2])} → {v.get(m[3], m[3])}"
            bits.append(x)
        out.append(", ".join(bits))
    return "; ".join(out)


def done_day(completed: Any) -> str:
    """'12월 23일 끝남'."""
    return (day_ko(str(completed)[:10]).split("(")[0] + " " if completed else "") + "끝남"


def _state(props: dict[str, Any]) -> str:
    """'12월 23일 끝남' 또는 '할 일 · 기한 12월 28일(월)'."""
    state = str(props.get("state") or "todo")
    if state == "done":
        return done_day(props.get("completed"))
    return STATES.get(state, state) + (f" · 기한 {day_ko(props['due'])}" if props.get("due") else "")


def links(chain: dict[str, list[dict]], url: Callable[[str], str]) -> str:
    """카드 아래 '앞선 일'·'다음 일' 줄."""
    rows = "".join(
        f'<a class="ln" href="{url(x["path"])}"><span class="k">{label}</span><span>'
        + (f'<span class="k">#{x["number"]}</span> ' if x["number"] else "")
        + f'{html.escape(x["title"])}</span><span class="k st">{html.escape(_state(x))}</span></a>'
        for label, key in (("앞선 일", "prev"), ("다음 일", "next")) for x in chain[key])
    return f'<div class="chain">{rows}</div>' if rows else ""


def _entries(body: str) -> list[progress.Entry] | None:
    sec = Note.parse(body).section(progress.SECTION)
    return progress.parse(sec.content) if sec else []


def card(props: dict[str, Any], entries: list[progress.Entry] | None, ref: str, csrf: str,
         render: Callable[[str], str], chain: dict[str, list[dict]], url: Callable[[str], str],
         foot: str = "") -> str:
    """맨 위 카드. foot은 카드 아래쪽에 붙일 것(지식 노트로 정리)."""
    state = str(props.get("state") or "todo")
    buttons = "".join(
        f'<button name="state" value="{k}"{" class=on aria-current=true disabled" if k == state else ""}>{v}</button>'
        for k, v in STATES.items())
    facts = "".join(f"<span>{label} <b>{html.escape(v)}</b></span>" for label, v in (
        ("기한" if props.get("due") else "날짜", day_ko(props.get("due") or props.get("date")) if props.get("due") or props.get("date") else ""),
        ("담당", re.sub(r"[\[\]]", "", str(props.get("owner") or "")))) if v)
    e, label = progress.last(entries), "마지막 경과"
    if not e and entries == []:  # 막 이어받은 일이면 앞선 일이 어디까지 됐는지
        e, label = next((x for p in chain["prev"] if (x := progress.last(_entries(p["body"])))), None), "앞선 일의 마지막 경과"
    if e:
        now = f'<h2>{label}{" · " + html.escape(e.when) if e.when else ""}</h2><div class="now">{render(e.text)}</div>'
    else:
        now = '<div class="now none">아직 적힌 경과가 없어요.</div>'
    return (f'<section class="wcard" aria-label="지금 상태"><div class="wtop"><form class="wst" method="post" action="/notes/progress">'
            f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="n" value="{html.escape(ref)}">{buttons}</form>'
            f'{facts}</div>{now}{links(chain, url)}{foot}</section>')


def timeline(entries: list[progress.Entry], ref: str, csrf: str, render: Callable[[str], str],
             who: Callable[[str], str], source: Callable[[int], str], props: dict[str, Any],
             chain: dict[str, list[dict]], url: Callable[[str], str]) -> str:
    """이 일의 경과에 앞뒤 일의 경과를 이어 붙인다. 최근 것이 위라서 다음 일이 먼저, 앞선 일이 나중이다."""
    def part(label: str, x: dict) -> str:
        found = _entries(x["body"])
        if found is None:
            inner = f'<div class="x">{render(Note.parse(x["body"]).section(progress.SECTION).content)}</div>'
        else:
            inner = _items(found, render, who, source, SHOWN) or '<p class="empty">아직 적힌 경과가 없어요.</p>'
        no = f"#{x['number']}" if x["number"] else html.escape(x["title"])
        return f'<div class="sep">{label} <a href="{url(x["path"])}">{no}</a> · {html.escape(_state(x))}</div>{inner}'

    own = _items(entries, render, who, source) or ('<p class="empty">이 일에는 아직 적힌 경과가 없어요.</p>'
                                                   if chain["prev"] or chain["next"] else '<p class="empty">아직 없어요.</p>')
    body = "".join(part("다음 일", x) for x in reversed(chain["next"]))
    body += (f'<div class="sep">이 일 · {html.escape(_state(props))}</div>' if body else "") + own
    body += "".join(part("앞선 일", x) for x in chain["prev"])
    return ('<details class="wadd"><summary>직접 적기</summary><form method="post" action="/notes/progress">'
            f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="n" value="{html.escape(ref)}">'
            '<textarea name="memo" rows="3" maxlength="2000" required aria-label="경과"></textarea>'
            f'<button class="pri">남기기</button></form></details><div class="tls">{body}</div>')


def _items(entries: list[progress.Entry], render: Callable[[str], str], who: Callable[[str], str],
           source: Callable[[int], str], shown: int = 0) -> str:
    """경과 목록. shown을 주면 그보다 오래된 것은 접어 둔다."""
    items = []
    for e in entries:
        links = ", ".join(x for x in map(source, e.sources) if x)
        by = " · ".join(x for x in (html.escape(who(e.who)) if e.who else "", f"{links}에서" if links else "") if x)
        items.append(f'<li><span class="d">{html.escape(e.when)}</span><div class="x">{render(e.text)}'
                     + (f"<small>{by}</small>" if by else "") + "</div></li>")
    if not items:
        return ""
    head, rest = (items[:shown], items[shown:]) if shown and len(items) > shown + 2 else (items, [])
    return f'<ul class="tl">{"".join(head)}</ul>' + (
        f'<details class="old"><summary>이전 경과 {len(rest)}개 더 보기</summary><ul class="tl">{"".join(rest)}</ul></details>' if rest else "")
