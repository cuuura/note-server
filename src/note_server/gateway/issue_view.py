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
@media(max-width:600px){.wcard{padding:16px}.body .tl>li{grid-template-columns:66px minmax(0,1fr);gap:10px}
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


def card(props: dict[str, Any], entries: list[progress.Entry] | None, ref: str, csrf: str,
         render: Callable[[str], str]) -> str:
    state = str(props.get("state") or "todo")
    buttons = "".join(
        f'<button name="state" value="{k}"{" class=on aria-current=true disabled" if k == state else ""}>{v}</button>'
        for k, v in STATES.items())
    facts = "".join(f"<span>{label} <b>{html.escape(v)}</b></span>" for label, v in (
        ("기한" if props.get("due") else "날짜", day_ko(props.get("due") or props.get("date")) if props.get("due") or props.get("date") else ""),
        ("담당", re.sub(r"[\[\]]", "", str(props.get("owner") or "")))) if v)
    e = progress.last(entries)
    if e:
        now = f'<h2>마지막 경과{" · " + html.escape(e.when) if e.when else ""}</h2><div class="now">{render(e.text)}</div>'
    else:
        now = '<div class="now none">아직 적힌 경과가 없어요.</div>'
    return (f'<section class="wcard" aria-label="지금 상태"><div class="wtop"><form class="wst" method="post" action="/notes/progress">'
            f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="n" value="{html.escape(ref)}">{buttons}</form>'
            f'{facts}</div>{now}</section>')


def timeline(entries: list[progress.Entry], ref: str, csrf: str, render: Callable[[str], str],
             who: Callable[[str], str], source: Callable[[int], str]) -> str:
    items = []
    for e in entries:
        links = ", ".join(x for x in map(source, e.sources) if x)
        by = " · ".join(x for x in (html.escape(who(e.who)) if e.who else "", f"{links}에서" if links else "") if x)
        items.append(f'<li><span class="d">{html.escape(e.when)}</span><div class="x">{render(e.text)}'
                     + (f"<small>{by}</small>" if by else "") + "</div></li>")
    return ('<details class="wadd"><summary>직접 적기</summary><form method="post" action="/notes/progress">'
            f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="n" value="{html.escape(ref)}">'
            '<textarea name="memo" rows="3" maxlength="2000" required aria-label="경과"></textarea>'
            '<button class="pri">남기기</button></form></details>'
            + (f'<ul class="tl">{"".join(items)}</ul>' if items else '<p class="empty">아직 없어요.</p>'))
