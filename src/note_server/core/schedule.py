"""일정(task) 노트의 날짜 처리, 기간 계산, 회의록 '할 일' 줄 해석.

일정 노트의 날짜 속성:
- date: 시작(약속·작업일). 시각이 있으면 YYYY-MM-DDTHH:MM
- end:  끝(여러 날에 걸치는 일정). date가 있어야 한다
- due:  기한(할 일)
- internal_due: 내부 취합 마감. due가 없으면 이것을 기한으로 본다
넷 다 없으면 날짜를 정하지 않은 일이다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ](\d{1,2}):(\d{2})(?::\d{2})?)?$")


def parse_when(value: Any) -> date | str:
    """날짜 값을 저장 형식으로. 날짜만이면 date, 시각이 있으면 'YYYY-MM-DDTHH:MM' 문자열.
    알아볼 수 없으면 ValueError."""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%dT%H:%M")
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValueError(f"날짜가 아닙니다: {value!r}")
    v = value.strip().replace(".", "-").replace("/", "-")
    m = _DATE_RE.match(v)
    if not m:
        raise ValueError(f"날짜 형식이 아닙니다: {value!r}")
    y, mo, d, hh, mm = m.groups()
    day = date(int(y), int(mo), int(d))  # 없는 날짜면 ValueError
    if hh is None:
        return day
    if not (0 <= int(hh) < 24 and 0 <= int(mm) < 60):
        raise ValueError(f"시각이 잘못됐습니다: {value!r}")
    return f"{day.isoformat()}T{int(hh):02d}:{mm}"


def day_of(value: Any) -> date | None:
    """저장된 날짜 값의 날짜 부분. 없거나 잘못됐으면 None."""
    if value in (None, ""):
        return None
    try:
        v = parse_when(value)
    except ValueError:
        return None
    return v if isinstance(v, date) else date.fromisoformat(v[:10])


def deadline(props: dict) -> date | None:
    """이 일의 기한. 기한이 없고 내부 마감만 있으면 내부 마감이 기한이다."""
    return day_of(props.get("due")) or day_of(props.get("internal_due"))


def inner_deadline(props: dict) -> date | None:
    """기한과 따로 챙길 내부 마감. 기한이 없거나 같은 날이면 None."""
    due, inner = day_of(props.get("due")), day_of(props.get("internal_due"))
    return inner if due and inner != due else None


def task_span(props: dict) -> tuple[date, date] | None:
    """일정이 차지하는 날짜 구간. 시작~끝(또는 시작 하루), 기한만 있으면 기한 하루.
    시작과 기한이 다 있으면 시작부터 기한까지."""
    start, end, due = day_of(props.get("date")), day_of(props.get("end")), deadline(props)
    if start:
        last = max(x for x in (start, end, due) if x)
        return start, last
    if due:
        return due, due
    return None


_OFFSET_RE = re.compile(r"^(\d{1,4})\s*(m|h|d|분|시간|일)$")


def parse_offset(value: str) -> timedelta:
    m = _OFFSET_RE.match(value.strip().lower())
    if not m:
        raise ValueError(f"알림 간격 형식이 아닙니다: {value!r}")
    n, unit = int(m.group(1)), m.group(2)
    if unit in ("m", "분"):
        return timedelta(minutes=n)
    if unit in ("h", "시간"):
        return timedelta(hours=n)
    return timedelta(days=n)


def parse_remind(value: Any) -> list[timedelta] | None:
    """일정의 remind 속성. 없으면 None(기본 알림), 'none'이면 [](알림 끔), 아니면 간격 목록.
    값은 '30m', '2h', '1d' 또는 쉼표로 여럿('1d, 2h')."""
    if value is False:  # YAML의 off
        return []
    if value in (None, ""):
        return None
    items = value if isinstance(value, list) else str(value).split(",")
    items = [str(x).strip() for x in items if str(x).strip()]
    if not items:
        return None
    if [x.lower() for x in items] in (["none"], ["off"], ["없음"]):
        return []
    return [parse_offset(x) for x in items]


RANGES = ("today", "tomorrow", "this_week", "next_week", "this_month", "next_month")


def resolve_range(name: str, today: date) -> tuple[date, date]:
    """이름으로 준 기간(주는 월요일 시작)을 날짜 구간으로."""
    if name == "today":
        return today, today
    if name == "tomorrow":
        t = today + timedelta(days=1)
        return t, t
    if name in ("this_week", "next_week"):
        mon = today - timedelta(days=today.weekday())
        if name == "next_week":
            mon += timedelta(days=7)
        return mon, mon + timedelta(days=6)
    if name in ("this_month", "next_month"):
        first = today.replace(day=1)
        if name == "next_month":
            first = (first + timedelta(days=32)).replace(day=1)
        nxt = (first + timedelta(days=32)).replace(day=1)
        return first, nxt - timedelta(days=1)
    raise ValueError(name)


# --- 회의록 '할 일' 줄 ---

_ITEM_RE = re.compile(r"^(\s*[-*+]\s+(?:\[[ xX]\]\s+)?)(.+?)\s*$")
_OWNER_RE = re.compile(r"(?:담당(?:자)?\s*[:：]\s*|@)([^\s,;()（）\[\]/]+(?:\s*[·/]\s*[^\s,;()（）\[\]/:：·]+)*)")
_DUE_RE = re.compile(
    r"(?:기한|마감|까지|due)\s*[:：]?\s*"
    r"(\d{4}[-./]\d{1,2}[-./]\d{1,2}|\d{1,2}[-./]\d{1,2}|\d{1,2}\s*월\s*\d{1,2}\s*일)"
    r"|(\d{4}[-./]\d{1,2}[-./]\d{1,2}|\d{1,2}[-./]\d{1,2}|\d{1,2}\s*월\s*\d{1,2}\s*일)\s*까지"
    r"|~\s*(\d{4}[-./]\d{1,2}[-./]\d{1,2}|\d{1,2}[-./]\d{1,2})",
    re.IGNORECASE,
)
_PAREN_RE = re.compile(r"[(（]([^()（）]*)[)）]")
DONE_MARK = "→ [["
_BAD_TITLE = re.compile(r'[\\/:*?"<>|#^\[\]]')


@dataclass
class ActionItem:
    line_no: int
    text: str  # 담당·기한을 뺀 할 일 내용
    owner: str
    due: date


def _resolve_day(raw: str, base: date) -> date | None:
    raw = raw.strip()
    m = re.match(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", raw)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        y = None
    else:
        parts = re.split(r"[-./]", raw)
        if len(parts) == 3:
            y, mo, d = (int(x) for x in parts)
        else:
            y, (mo, d) = None, (int(x) for x in parts)
    try:
        if y is not None:
            return date(y, mo, d)
        cand = date(base.year, mo, d)
        # 연도 없는 날짜는 회의일 이후로 본다 (12월 회의의 '1/5'는 다음 해)
        if cand < base - timedelta(days=31):
            cand = date(base.year + 1, mo, d)
        return cand
    except ValueError:
        return None


def parse_action_items(section: str, base: date) -> list[ActionItem]:
    """'할 일' 섹션에서 담당과 기한이 모두 있는 목록 줄을 찾는다. 이미 일정으로 만든 줄(→ [[...]])은 건너뛴다."""
    items = []
    for i, line in enumerate(section.splitlines()):
        m = _ITEM_RE.match(line)
        if not m or DONE_MARK in line:
            continue
        body = m.group(2)
        om, dm = _OWNER_RE.search(body), _DUE_RE.search(body)
        if not om or not dm:
            continue
        due = _resolve_day(next(g for g in dm.groups() if g), base)
        if not due:
            continue
        owner = re.sub(r"\s*[·/]\s*", "·", om.group(1)).strip(" ,·/")
        text = body
        # 담당·기한이 든 괄호는 통째로, 아니면 그 부분만 뺀다
        for pm in list(_PAREN_RE.finditer(body)):
            inner = pm.group(1)
            if _OWNER_RE.search(inner) or _DUE_RE.search(inner):
                text = text.replace(pm.group(0), " ")
        text = _OWNER_RE.sub(" ", text)
        text = _DUE_RE.sub(" ", text)
        text = re.sub(r"\s*[,;/|·-]\s*$", "", re.sub(r"\s+", " ", text)).strip(" ,;:-—–")
        if not text:
            continue
        items.append(ActionItem(i, text, owner, due))
    return items


def task_title(text: str) -> str:
    t = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]+)\]\]", r"\1", text)
    t = _BAD_TITLE.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > 60:
        t = t[:60].rstrip() + "…"
    return t
