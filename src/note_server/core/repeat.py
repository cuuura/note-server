"""반복 일정의 규칙: 저장 형식, 한국어 표시, 다음 회차의 날짜와 제목.

규칙은 일정의 repeat 속성에 한 줄로 적는다.
- weekly:mon,thu        매주 월·목요일
- monthly:28            매월 28일 (그달에 없으면 말일)
- monthly:4thu          매월 넷째 목요일 (마지막은 lastthu)
- monthly:lastday       매월 말일
- monthly:lastworkday   매월 마지막 근무일
- yearly:03-02          매년 3월 2일
- after:30d             끝낸 날부터 30일 뒤
'weekly/2', 'monthly/3', 'yearly/2'처럼 간격을 붙일 수 있다. 끝에 '?'가 있으면 회차마다 날짜를 추정으로 두고,
일주일 전 아침에 날짜를 확인받는다.

한 회차의 날짜를 옮겨도 다음 회차는 흔들리지 않게, 규칙이 정한 날(repeat_day)을 일정에 따로 적어 두고 거기서 센다.
"""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Container
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any

from .daylist import is_off, next_workday, workday_on_or_before

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WD = "월화수목금토일"
NTH = {1: "첫째", 2: "둘째", 3: "셋째", 4: "넷째", -1: "마지막"}
FORMS = ("weekly:mon,thu · monthly:28 · monthly:4thu(넷째 목요일) · monthly:lastfri · monthly:lastday · "
         "monthly:lastworkday · yearly:03-02 · after:30d(끝낸 날부터). 간격은 weekly/2, monthly/3. "
         "날짜가 회차마다 바뀔 수 있으면 끝에 ?")

_RULE = re.compile(r"^(weekly|monthly|yearly|after)(?:/(\d{1,2}))?:([a-z0-9,\-]+)(\?)?$")


@dataclass(frozen=True)
class Rule:
    kind: str
    every: int = 1
    days: tuple[int, ...] = ()  # weekly의 요일들, monthly의 요일 하나
    nth: int = 0  # monthly: 몇째 주 요일(-1은 마지막)
    mday: int = 0  # monthly·yearly의 날. 31은 말일까지로 줄인다
    month: int = 0  # yearly
    workday: bool = False  # 마지막 근무일
    after: int = 0
    check: bool = False  # 날짜를 추정으로 두고 확인받는다

    def __str__(self) -> str:
        if self.kind == "weekly":
            body = ",".join(DAYS[d] for d in self.days)
        elif self.kind == "after":
            body = f"{self.after}d"
        elif self.kind == "yearly":
            body = f"{self.month:02d}-{self.mday:02d}"
        elif self.nth:
            body = ("last" if self.nth < 0 else str(self.nth)) + DAYS[self.days[0]]
        else:
            body = "lastworkday" if self.workday else "lastday" if self.mday == 31 else str(self.mday)
        return f"{self.kind}{f'/{self.every}' if self.every > 1 else ''}:{body}{'?' if self.check else ''}"

    @property
    def on_weekend(self) -> bool:
        """일부러 토·일로 정한 규칙인가. 이런 규칙은 쉬는 날을 피하지 않는다."""
        return any(d >= 5 for d in self.days)

    def _in_month(self, y: int, m: int) -> date:
        last = monthrange(y, m)[1]
        if not self.nth:
            return date(y, m, min(self.mday, last))
        if self.nth < 0:
            d = date(y, m, last)
            return d - timedelta(days=(d.weekday() - self.days[0]) % 7)
        d = date(y, m, 1)
        return d + timedelta(days=(self.days[0] - d.weekday()) % 7 + 7 * (self.nth - 1))

    def _month_off(self, d: date, n: int) -> date:
        y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
        return self._in_month(y, m + 1)

    def nearest(self, d: date) -> date:
        """규칙이 정하는 날 가운데 d에 가장 가까운 날."""
        if self.kind == "after":
            return d
        if self.kind == "weekly":
            near = [x for n in range(-3, 4) if (x := d + timedelta(days=n)).weekday() in self.days]
            near = near or [d + timedelta(days=n) for n in range(-6, 7) if (d + timedelta(days=n)).weekday() in self.days]
        elif self.kind == "yearly":
            near = [date(y, self.month, min(self.mday, monthrange(y, self.month)[1])) for y in (d.year - 1, d.year, d.year + 1)]
        else:
            near = [self._month_off(d, n) for n in (-1, 0, 1)]
        return min(near, key=lambda x: abs((x - d).days))

    def next_slot(self, slot: date) -> date:
        """규칙이 정한 날 slot의 다음 번."""
        if self.kind == "weekly":
            monday = slot - timedelta(days=slot.weekday())
            later = [d for d in self.days if d > slot.weekday()]
            return monday + (timedelta(days=later[0]) if later else timedelta(days=7 * self.every + self.days[0]))
        if self.kind == "yearly":
            y = slot.year + self.every
            return date(y, self.month, min(self.mday, monthrange(y, self.month)[1]))
        return self._month_off(slot, self.every)

    def place(self, slot: date, holidays: Container[date], personal: bool) -> date:
        """실제로 잡을 날. 업무는 쉬는 날이면 그 앞 근무일로 당긴다(끝낸 날부터 세는 규칙은 뒤 근무일로)."""
        if (personal and not self.workday) or self.on_weekend or not is_off(slot, holidays):
            return slot
        return next_workday(slot, holidays) if self.kind == "after" else workday_on_or_before(slot, holidays)

    def following(self, slot: date, today: date, holidays: Container[date], personal: bool) -> tuple[date, date]:
        """다음 회차의 (규칙이 정한 날, 실제로 잡을 날). 매월·매년은 늦게 끝내도 건너뛰지 않고,
        매주는 이미 지나간 번을 건너뛴다."""
        if self.kind == "after":
            slot = today + timedelta(days=self.after)
            return slot, self.place(slot, holidays, personal)
        prev = slot
        for _ in range(3000):
            slot = self.next_slot(slot)
            day = self.place(slot, holidays, personal)
            if self.kind != "weekly" or (day > prev and day >= today):
                break
        return slot, day


def parse(value: Any) -> Rule:
    """규칙 글을 읽는다. 알아볼 수 없으면 ValueError."""
    m = _RULE.match(re.sub(r"\s+", "", str(value)).lower())
    if not m:
        raise ValueError(f"반복 규칙 형식이 아닙니다: {value!r}")
    kind, every, body, check = m[1], int(m[2] or 1), m[3], bool(m[4])
    bad = ValueError(f"반복 규칙 형식이 아닙니다: {value!r}")
    if every < 1 or (kind == "after" and m[2]):
        raise bad
    base = Rule(kind, every, check=check)
    if kind == "weekly":
        names = body.split(",")
        if any(x not in DAYS for x in names):
            raise bad
        return replace(base, days=tuple(sorted({DAYS.index(x) for x in names})))
    if kind == "after":
        a = re.fullmatch(r"(\d{1,4})d", body)
        if not a or not 1 <= int(a[1]) <= 3660:
            raise bad
        return replace(base, after=int(a[1]))
    if kind == "yearly":
        a = re.fullmatch(r"(\d{1,2})-(\d{1,2})", body)
        try:
            date(2028, int(a[1]), int(a[2]))  # 윤년으로 확인한다(2월 29일)
        except (TypeError, ValueError):
            raise bad from None
        return replace(base, month=int(a[1]), mday=int(a[2]))
    if body in ("lastday", "lastworkday"):
        return replace(base, mday=31, workday=body == "lastworkday")
    if a := re.fullmatch(r"(last|[1-4])(" + "|".join(DAYS) + ")", body):
        return replace(base, nth=-1 if a[1] == "last" else int(a[1]), days=(DAYS.index(a[2]),))
    if body.isdigit() and 1 <= int(body) <= 31:
        return replace(base, mday=int(body))
    raise bad


def rule_of(props: dict[str, Any]) -> Rule | None:
    """일정의 반복 규칙. 없거나 손으로 고치다 깨졌으면 None."""
    try:
        return parse(props["repeat"]) if props.get("repeat") else None
    except ValueError:
        return None


def rule_ko(value: Any) -> str:
    """'매월 넷째 목요일'. 못 읽는 값은 그대로."""
    try:
        r = value if isinstance(value, Rule) else parse(value)
    except ValueError:
        return str(value)
    if r.kind == "after":
        return f"끝낸 날부터 {r.after}일 뒤"
    if r.kind == "weekly":
        head = "매주" if r.every == 1 else f"{r.every}주마다"
        if r.every == 1 and len(r.days) == 7:
            return "매일"
        if r.every == 1 and r.days == (0, 1, 2, 3, 4):
            return "평일마다"
        return f"{head} {'·'.join(WD[d] for d in r.days)}요일"
    if r.kind == "yearly":
        return f"{'매년' if r.every == 1 else f'{r.every}년마다'} {r.month}월 {r.mday}일"
    head = "매월" if r.every == 1 else f"{r.every}개월마다"
    if r.nth:
        return f"{head} {NTH[r.nth]} {WD[r.days[0]]}요일"
    return f"{head} {'마지막 근무일' if r.workday else '말일' if r.mday == 31 else f'{r.mday}일'}"


_WHEN = re.compile(r"(?<!\d)(\d{4})년(\s*)(\d{1,2})월(?:(\s*)(\d{1,2})일)?|(?<!\d)(\d{4})(?=년|학년도)"
                   r"|(?<!\d)(\d{1,2})월(?:(\s*)(\d{1,2})일)?|(?<!\d)([1-4])(?=분기)")
_DATED = re.compile(r"\s*\(\d{4}-\d\d-\d\d\)$")


def retitle(text: str, rule: Rule, old: tuple[date, date], new: tuple[date, date], *, same_month: bool = False) -> str:
    """'1월 보고서' → '2월 보고서'. old와 new는 (규칙이 정한 날, 실제 날짜). 매월·매년 규칙에서만 바꾼다.
    same_month면 지난 회차의 달을 가리키는 말만 바꾼다(본문에 섞인 다른 달은 그대로)."""
    if rule.kind not in ("monthly", "yearly"):
        return text
    (a, was), (b, now) = old, new
    shift = (b.year - a.year) * 12 + b.month - a.month

    def rep(m: re.Match) -> str:
        if m[6]:  # 연도만
            return str(int(m[6]) + b.year - a.year) if not same_month or int(m[6]) == a.year else m[0]
        if m[10]:  # 분기
            if rule.kind != "monthly" or rule.every % 3 or same_month:
                return m[0]
            return str((int(m[10]) - 1 + shift // 3) % 4 + 1)
        year, mon, day = m[1], m[3] or m[7], m[5] or m[9]
        if not 1 <= int(mon) <= 12 or (same_month and (int(mon) != a.month or (year and int(year) != a.year))):
            return m[0]
        if day:
            if (int(mon), int(day)) != (was.month, was.day):
                return m[0]
            y, n, d = now.year, now.month, now.day
        else:
            y, n = divmod(int(year or a.year) * 12 + int(mon) - 1 + shift, 12)
            n, d = n + 1, 0
        pad = lambda v, was_: f"{v:02d}" if was_[0] == "0" else str(v)  # noqa: E731 - '01월'처럼 쓴 것은 그 모양대로
        out = f"{pad(n, mon)}월" + (f"{m[4] or m[8] or ''}{pad(d, day)}일" if day else "")
        return f"{y}년{m[2]}{out}" if year else out

    return _WHEN.sub(rep, text)


def next_title(title: str, rule: Rule, old: tuple[date, date], new: tuple[date, date]) -> str:
    """다음 회차의 제목. 같은 이름을 구분하려고 서버가 붙인 날짜는 떼고 다시 정한다."""
    return retitle(_DATED.sub("", title), rule, old, new)
