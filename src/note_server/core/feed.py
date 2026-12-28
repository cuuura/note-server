"""알림 화면의 한 줄 목록. 창구(알림함)와 수집 컨테이너(확인 대기·넣기 처리·가린 비밀값)가 따로 그린 줄을
화면에서 시각순(최근 것 먼저)으로 섞는다. 구획은 display:contents라 줄마다 준 order대로 놓인다."""

from __future__ import annotations

from datetime import datetime


def at(ts: float) -> str:
    """목록 한 줄에 붙이는 속성. 최근일수록 order가 작다."""
    n = max(0, min(int(ts), 2_000_000_000))
    return f' data-at="{n}" style="order:-{n}"'


def when(ts: float, now: float, tz=None) -> str:
    d, n = datetime.fromtimestamp(ts, tz), datetime.fromtimestamp(now, tz)
    return d.strftime("%H:%M") if d.date() == n.date() else f"{d.month}/{d.day} {d.strftime('%H:%M')}"


def stamp(iso: str, tz=None) -> float:
    """ISO 시각 → 초. 읽을 수 없으면 0(맨 아래). 시간대가 없으면 tz로 본다."""
    try:
        d = datetime.fromisoformat(str(iso))
    except ValueError:
        return 0
    return (d if d.tzinfo else d.replace(tzinfo=tz)).timestamp()
