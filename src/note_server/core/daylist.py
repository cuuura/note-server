"""하루 목록: 그날 챙길 일정을 업무와 개인으로 나누고 급한 순서로 묶는다.

아침 알림(reminder)과 일정 화면의 일간 보기(schedule_page)가 같은 순서를 쓴다.
쉬는 날은 토·일과 공휴일이다. 쉬는 날 아침에는 개인 일정과, 바로 그날 시작하거나 끝나는 업무만 챙긴다.
"""

from __future__ import annotations

import re
from collections.abc import Container
from datetime import date, timedelta

LATE, TODAY, DUE, INNER, LASTDAY, CONFIRM, DOING, UNDATED = (
    "late", "today", "due", "inner", "lastday", "confirm", "doing", "undated")
GROUPS = {
    LATE: "기한 지남", TODAY: "오늘 일정", DUE: "오늘 기한", INNER: "내부 마감", LASTDAY: "오늘이 마지막 근무일",
    CONFIRM: "날짜 확인",
    DOING: "진행 중", UNDATED: "날짜 없는 요청·장애",
}
CONFIRM_DAYS = 7  # 추정한 날짜를 며칠 전에 확인받을지
POSTPONED_MIN = 2  # 이만큼 미룬 일부터 '2번 미룸'으로 표시한다


def is_off(d: date, holidays: Container[date] = ()) -> bool:
    return d.weekday() >= 5 or d in holidays


def next_workday(d: date, holidays: Container[date] = ()) -> date:
    """d 다음의 첫 근무일."""
    d += timedelta(days=1)
    while is_off(d, holidays):
        d += timedelta(days=1)
    return d


def workday_on_or_before(d: date, holidays: Container[date] = ()) -> date:
    while is_off(d, holidays):
        d -= timedelta(days=1)
    return d


def confirm_day(day: date, personal: bool, holidays: Container[date] = ()) -> date:
    """추정으로 잡은 반복 일정의 날짜를 확인할 날: 일주일 전. 업무는 쉬는 날이면 그 앞 근무일."""
    d = day - timedelta(days=CONFIRM_DAYS)
    return d if personal else workday_on_or_before(d, holidays)


def group_of(*, state: str, start: date | None, end: date | None, due: date | None, issue: bool, personal: bool,
             day: date, holidays: Container[date] = (), confirm: bool = False,
             inner: date | None = None) -> str | None:
    """끝나지 않은 일정이 그날 목록의 어느 묶음에 드는지. 그날 챙길 일이 아니면 None.
    confirm은 날짜가 추정이라 확인받을 반복 일정인지. due는 기한(core.schedule.deadline), inner는 기한과 다른 날의 내부 마감."""
    def last_chance(d: date) -> bool:
        """d가 다음 근무일 전이라 오늘이 마지막 근무일인지."""
        return not personal and not is_off(day, holidays) and day < d < next_workday(day, holidays)

    if due and due < day:
        return LATE
    if start and start <= day <= max(start, end or start):
        return TODAY
    if due == day:
        return DUE
    if inner and (inner == day or last_chance(inner)):
        return INNER
    if due and last_chance(due):
        return LASTDAY
    if confirm and (at := due or start) and confirm_day(at, personal, holidays) <= day < at:
        return CONFIRM
    if state == "doing" and (start is None or start <= day):
        return DOING
    if start and due and start <= day:  # 시작일이 지났고 기한이 남은 일
        return DOING
    return UNDATED if issue and not start and not due else None


def on_day_off(start: date | None, end: date | None, day: date) -> bool:
    """쉬는 날에도 알릴 업무인지: 바로 그날 시작하거나 끝나는 일정."""
    return day in (start, end)


_MOVED = re.compile(r"(?:^|[\s;,])(?:due|date|internal_due): (\d{4}-\d\d-\d\d\S*) → (\d{4}-\d\d-\d\d\S*)")


def postponed_count(log: str) -> int:
    """'진행 기록'에서 날짜를 뒤로 미룬 횟수. 한 번에 시작과 기한을 함께 옮긴 것은 한 번으로 센다."""
    return sum(1 for line in log.splitlines()
               if any(b.rstrip(";,") > a for a, b in _MOVED.findall(line)))


def postponed_to(*, due: date | None, start: date | None, today: date, days: int,
                 holidays: Container[date] | None = None) -> date:
    """미룬 뒤의 날. 누른 날이 아니라 기준(기한, 없으면 시작)에서 센다(2026-12-28 사용자 확인).
    오래 지나서 그렇게 세어도 오늘 뒤가 아니면, 주 단위는 같은 요일로 더 넘기고 나머지는 오늘부터 센다.
    holidays를 주면(업무) 쉬는 날에 걸릴 때 다음 근무일로 옮긴다. 개인 일정은 None을 준다."""
    anchor = due or start
    to = anchor + timedelta(days=days)
    if to <= today:
        to = to + timedelta(days=((today - to).days // 7 + 1) * 7) if days % 7 == 0 else today + timedelta(days=days)
    if holidays is None or not is_off(to, holidays):
        return to
    if not due and anchor.weekday() >= 5 and days % 7 == 0:
        return to  # 일부러 주말로 잡은 작업은 다음 주말로
    return next_workday(to, holidays)
