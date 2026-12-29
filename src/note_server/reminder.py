"""일정 알림: 웹 푸시(설치한 웹앱·브라우저)로 알림과 일정 페이지 링크를 보내고, 알림함에 남긴다.

- 매일 요약(기본 08:30): 업무와 개인을 나눠 급한 순서로(core.daylist). 기한 지남은 done·hold가 될 때까지 나온다.
  쉬는 날(토·일·공휴일)에는 개인 일정과 그날 날짜가 잡힌 업무만 담고, 담을 것이 없으면 보내지 않는다.
- 시작 알림: 시각이 있는 일정은 시작 30분 전(기본).
- 기한 알림: 기한 전날 18:00(기본). 기준은 '기한 당일 18:00'이고 그보다 1일 앞이 기본값이다.
  내부 마감이 있으면 그것도 같은 때 알린다.
  업무는 그 전날이 쉬는 날이면 마지막 근무일로 당긴다(remind를 직접 정한 일정은 그대로).
- 일정의 remind 속성(30m·2h·1d, 쉼표로 여럿, none)이 기본 간격을 바꾼다.
- 미룬 알림: 알림함·알림 버튼·AI가 미룬 일정은 그 시각에 다시 알린다(그사이 끝났으면 안 보냄).
- 조용한 시간(공간 설정, 기본 꺼짐): 그동안의 알림은 알림함에만 쌓고, 끝나면 한 번에 묶어 보낸다.

보낸 알림은 볼트 밖의 상태 파일에 키로 남겨 다시 보내지 않는다. 서버가 꺼져 있던 사이의 알림은
그 알림의 기준 시각 전까지만 늦게라도 보낸다(지난 일을 몰아서 보내지 않는다).
등록한 기기가 없어도 알림함에는 남는다.
"""

from __future__ import annotations

import json
import os
import tempfile
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from .core.areas import PERSONAL
from .core.daylist import (CONFIRM, GROUPS, DOING, INNER, LASTDAY, LATE, POSTPONED_MIN, TODAY, confirm_day, group_of, is_off, on_day_off,
                           postponed_count, workday_on_or_before)
from .core.note import Note, link_targets
from .core.checks import sensitive_summary
from .core.schema import CHECK, INBOX
from .core.schedule import day_of, deadline, inner_deadline, parse_offset, parse_remind, parse_when
from .core.schedule_settings import holiday_map
from .core.shares import ShareWatch
from .push import PushStore, http_post, in_quiet

WEEKDAYS = "월화수목금토일"
CLOSED = ("done", "hold")
DAILY_LINES = 8  # 아침 요약의 묶음마다 보일 줄 수
BODY_BYTES = 2800  # 웹 푸시는 암호화한 뒤 4KB까지라 본문을 이만큼에서 자른다


@dataclass
class RemindConfig:
    tz: str = "Asia/Seoul"
    daily: time = time(8, 30)
    daily_grace: timedelta = timedelta(hours=3)
    start_before: list[timedelta] = field(default_factory=lambda: [timedelta(minutes=30)])
    due_before: list[timedelta] = field(default_factory=lambda: [timedelta(days=1)])
    due_at: time = time(18, 0)
    titles: bool = True
    state_path: Path = Path("./data/reminders.json")
    push_db: Path = Path("./data/push.sqlite3")
    public_url: str = ""


def _hm(v: str) -> time:
    h, m = v.strip().split(":")
    return time(int(h), int(m))


def config_from_env(env: dict[str, str] | None = None) -> RemindConfig:
    e = env if env is not None else os.environ
    index = Path(e.get("NOTE_INDEX", "./data/index.sqlite3"))

    def offsets(name: str, default: str) -> list[timedelta]:
        v = parse_remind(e.get(name) or default)
        return v if v is not None else [parse_offset(default)]

    return RemindConfig(
        tz=e.get("NOTE_TZ", "Asia/Seoul"),
        daily=_hm(e.get("NOTE_REMIND_DAILY") or "08:30"),
        start_before=offsets("NOTE_REMIND_START_BEFORE", "30m"),
        due_before=offsets("NOTE_REMIND_DUE_BEFORE", "1d"),
        due_at=_hm(e.get("NOTE_REMIND_DUE_AT") or "18:00"),
        titles=(e.get("NOTE_REMIND_TITLES", "true").strip().lower() in ("1", "true", "yes", "on")),
        state_path=Path(e.get("NOTE_REMIND_STATE") or index.parent / "reminders.json"),
        push_db=Path(e.get("NOTE_PUSH_DB") or index.parent / "push.sqlite3"),
        public_url=e.get("NOTE_PUBLIC_URL", "").rstrip("/"),
    )


def open_store(cfg: RemindConfig) -> PushStore:
    return PushStore(cfg.push_db, cfg.public_url)


@dataclass
class Task:
    path: str
    title: str
    state: str
    start: date | None
    start_at: datetime | None  # 시작 시각이 있을 때
    end: date | None
    due: date | None
    due_at: datetime | None  # 기한에 시각이 있을 때
    remind: list[timedelta] | None
    customer: str = ""
    issue: bool = False  # 요청·장애
    personal: bool = False  # 개인 영역. 영역이 없으면 업무로 본다
    postponed: int = 0  # 미룬 횟수
    confirm: bool = False  # 날짜를 추정으로 둔 반복 일정
    inner: date | None = None  # 기한과 다른 날의 내부 마감
    inner_only: bool = False  # 기한 없이 내부 마감만 있어 due가 내부 마감인 일


def _at(v: Any, tz: ZoneInfo) -> datetime | None:
    try:
        w = parse_when(v)
    except ValueError:
        return None
    return datetime.fromisoformat(w).replace(tzinfo=tz) if isinstance(w, str) else None


def task_from_props(path: str, title: str, pr: dict, tz: ZoneInfo, *, personal: bool = False,
                    postponed: int = 0) -> Task | None:
    """일정 노트의 속성을 알림용으로. 날짜가 없으면 요청·장애와 진행 중인 일만 남긴다."""
    try:
        remind = parse_remind(pr.get("remind"))
    except ValueError:
        remind = None
    t = Task(
        path=path, title=title, state=str(pr.get("state") or "todo"),
        start=day_of(pr.get("date")), start_at=_at(pr.get("date"), tz) if pr.get("date") else None,
        end=day_of(pr.get("end")), due=deadline(pr),
        due_at=_at(pr.get("due"), tz) if pr.get("due") else None,
        remind=remind, customer=", ".join(link_targets(pr.get("customer"))),
        issue=pr.get("form") == "issue", personal=personal, postponed=postponed,
        confirm=bool(pr.get("repeat")) and pr.get("estimated") is True,
        inner=inner_deadline(pr), inner_only=bool(deadline(pr)) and not day_of(pr.get("due")),
    )
    return t if (t.start or t.due or t.issue or t.state == "doing") else None


def load_tasks(vault) -> list[Task]:
    vault.maybe_sync()
    out = []
    areas = vault.areas()
    for m in vault.index.list(type="task"):
        p = vault.root / m["path"]
        try:
            note = Note.parse(p.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        area = areas.area_of(m["path"])
        log = note.section("진행 기록")
        t = task_from_props(m["path"], m["title"], note.properties, vault.tz,
                            personal=bool(area) and areas.root_of(area) == PERSONAL,
                            postponed=postponed_count(log.content) if log else 0)
        if t:
            out.append(t)
    return out


@dataclass
class Alert:
    key: str
    title: str
    body: str
    url: str = "/schedule"
    task: str = ""  # 일정 노트 경로(하나짜리 알림만)

    @property
    def kind(self) -> str:
        return self.key.split("|", 1)[0]

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.body}".strip()


def _md(d: date) -> str:
    return f"{d.month}/{d.day}"


def _day_url(d: date) -> str:
    return "/schedule?" + urlencode({"view": "day", "d": d.isoformat()})


def _line(t: Task, group: str) -> str:
    head = f"{t.start_at.strftime('%H:%M')} " if t.start_at and group == TODAY else ""
    notes = []
    if group in (LATE, LASTDAY, DOING) and t.due:
        notes.append(f"{'내부 마감' if t.inner_only else '기한'} {_md(t.due)}")
    if group == INNER:
        notes.append(_md(t.inner) + (f", 기한 {_md(t.due)}" if t.due else ""))
    if group == CONFIRM:
        d = t.due or t.start
        notes.append(f"추정 {_md(d)} {WEEKDAYS[d.weekday()]}요일")
    if t.postponed >= POSTPONED_MIN:
        notes.append(f"{t.postponed}번 미룸")
    return head + t.title + (f" ({', '.join(notes)})" if notes else "")


def _order(t: Task) -> tuple:
    """묶음 안의 순서: 날짜, 시각, 제목."""
    return t.due or t.start or date.max, t.start_at.time() if t.start_at else time.min, t.title


def _daily(open_: list[Task], today: date, hol: dict[date, str], cfg: RemindConfig, checks: int) -> Alert | None:
    """아침 요약 하나. 업무와 개인을 나누고 급한 순서로 묶는다. 쉬는 날에는 개인과 그날 날짜가 잡힌 업무만 담는다."""
    off = is_off(today, hol)
    sides: list[tuple[str, dict[str, list[Task]]]] = []
    for name, personal in (("업무", False), ("개인", True)):
        groups: dict[str, list[Task]] = {}
        for t in open_:
            if t.personal != personal or (off and not personal and not on_day_off(t.start, t.end, today)):
                continue
            at = t.due or t.start
            # 날짜 확인은 일주일 전 아침에 한 번만 알린다. 일정 화면에는 답할 때까지 남는다
            ask = t.confirm and at is not None and confirm_day(at, personal, hol) == today
            g = group_of(state=t.state, start=t.start, end=t.end, due=t.due, issue=t.issue, personal=personal,
                         day=today, holidays=hol, confirm=ask, inner=t.inner)
            if g:
                groups.setdefault(g, []).append(t)
        if groups:
            sides.append((name, {g: sorted(groups[g], key=_order) for g in GROUPS if g in groups}))
    if not sides and (off or not checks):
        return None
    counts = [f"{name} {sum(map(len, groups.values()))}건" for name, groups in sides]
    if checks:
        counts.append(f"확인할 자료 {checks}건")
    head = f"{today.month}월 {today.day}일({WEEKDAYS[today.weekday()]}) " + (f"{hol[today]} · " if today in hol else "")
    parts = []
    for name, groups in sides:
        if cfg.titles:
            lines = [f"[{name}]"]
            for g, ts in groups.items():
                if len(ts) == 1:
                    lines.append(f"{GROUPS[g]}: {_line(ts[0], g)}")
                    continue
                lines.append(f"{GROUPS[g]} {len(ts)}건")
                lines += [f"- {_line(t, g)}" for t in ts[:DAILY_LINES]]
                if len(ts) > DAILY_LINES:
                    lines.append(f"외 {len(ts) - DAILY_LINES}건")
            parts.append("\n".join(lines))
        else:
            parts.append(f"{name}: " + ", ".join(f"{GROUPS[g]} {len(ts)}건" for g, ts in groups.items()))
    if checks:
        parts.append(f"확인할 자료 {checks}건")
    url = _day_url(today) if sides else "/alerts"
    if sides and off and all(name == "개인" for name, _ in sides):
        url += "&" + urlencode({"area": PERSONAL})
    return Alert(f"daily|{today.isoformat()}", head + " · ".join(counts), ("\n\n" if cfg.titles else "\n").join(parts), url)


def _due_fire(t: Task, ref: datetime, off: timedelta, hol: dict[date, str]) -> tuple[datetime, datetime]:
    """기한 알림을 보낼 구간. 업무의 기본 알림이 쉬는 날에 걸리면 그 앞 마지막 근무일로 당기고, 그날 안에만 보낸다."""
    fire = ref - off
    if t.personal or t.remind is not None or not is_off(fire.date(), hol):
        return fire, ref
    fire = datetime.combine(workday_on_or_before(fire.date(), hol), fire.timetz())
    return fire, datetime.combine(fire.date() + timedelta(days=1), time.min, fire.tzinfo)


def plan(tasks: list[Task], now: datetime, cfg: RemindConfig, checks: int = 0,
         holidays: dict[date, str] | None = None) -> list[Alert]:
    """지금 보내야 할 알림들. 보낸 기록은 여기서 보지 않는다(호출하는 쪽이 키로 거른다)."""
    tz = now.tzinfo
    today = now.date()
    hol = holidays or {}
    alerts: list[Alert] = []
    open_ = [t for t in tasks if t.state not in CLOSED]

    # 매일 요약
    fire = datetime.combine(today, cfg.daily, tz)
    if fire <= now < fire + cfg.daily_grace:
        a = _daily(open_, today, hol, cfg, checks)
        if a:
            alerts.append(a)

    for t in open_:
        offs = t.remind
        # 시작 알림: 시각이 있는 일정만
        if t.start_at:
            for off in (cfg.start_before if offs is None else offs):
                if t.start_at - off <= now < t.start_at:
                    head = f"⏰ {_ago(off)} 시작 ({t.start_at.strftime('%m/%d %H:%M')})"
                    body = t.title if cfg.titles else "시작하는 일정이 있습니다."
                    alerts.append(Alert(f"start|{t.path}|{t.start_at.isoformat()}|{off}", head, body,
                                        _day_url(t.start_at.date()), t.path))
        # 기한 알림: 기준은 기한 당일 due_at(기한에 시각이 있으면 그 시각). 내부 마감이 따로 있으면 그것도 같은 때 알린다
        for day, at, word in ((t.due, t.due_at, "내부 마감" if t.inner_only else "기한"), (t.inner, None, "내부 마감")):
            if not day:
                continue
            ref = at or datetime.combine(day, cfg.due_at, tz)
            for off in (cfg.due_before if offs is None else offs):
                fire, until = _due_fire(t, ref, off, hol)
                if fire <= now < until:
                    dd = (day - today).days
                    when = "오늘" if dd <= 0 else "내일" if dd == 1 else f"{dd}일 뒤({_md(day)})"
                    body = t.title if cfg.titles else "기한이 다가오는 일정이 있습니다."
                    alerts.append(Alert(f"due|{t.path}|{day.isoformat()}|{off}", f"⏳ {word} {when}까지", body,
                                        _day_url(day), t.path))
    return alerts


def _ago(off: timedelta) -> str:
    mins = int(off.total_seconds() // 60)
    if mins % 1440 == 0:
        return f"{mins // 1440}일 뒤"
    if mins % 60 == 0:
        return f"{mins // 60}시간 뒤"
    return f"{mins}분 뒤"


class SentLog:
    """보낸 알림 키 -> 보낸 시각. 60일 지난 기록은 지운다."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def __contains__(self, key: str) -> bool:
        return key in self.data

    def add(self, key: str, now: datetime) -> None:
        self.data[key] = now.isoformat(timespec="seconds")
        cut = (now - timedelta(days=60)).isoformat()
        self.data = {k: v for k, v in self.data.items() if v >= cut}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=0)
        os.replace(tmp, self.path)


def _message(a: Alert) -> dict[str, Any]:
    raw = a.body.encode()
    body = a.body if len(raw) <= BODY_BYTES else raw[:BODY_BYTES].decode(errors="ignore") + "…"
    msg: dict[str, Any] = {"title": a.title, "body": body, "url": a.url, "tag": a.key[:120]}
    if a.task:
        msg["task"] = a.task
    return msg


def run_once(vault, cfg: RemindConfig, store: PushStore, space: str, now: datetime | None = None,
             post=http_post) -> list[str]:
    """보낼 알림을 보내고(조용한 시간이면 알림함에만) 처리한 키를 돌려준다."""
    now = now or datetime.now(ZoneInfo(cfg.tz))
    log = SentLog(cfg.state_path)
    tasks = load_tasks(vault)
    by_path = {t.path: t for t in tasks}
    today = now.date()
    hol = holiday_map(vault.sched.country, today - timedelta(days=31), today + timedelta(days=31))
    alerts = plan(tasks, now, cfg, sum(1 for m in vault.index.list(folder=INBOX) if m["status"] == CHECK), hol)
    for s in store.due_snoozes(space, now):
        store.fire_snooze(s["id"])
        t = by_path.get(s["task"])
        if t is None or t.state in CLOSED:
            continue  # 그사이 끝났거나 지운 일정
        day = t.start or t.due or now.date()
        alerts.append(Alert(f"snooze|{s['id']}", "🔔 미뤄 둔 알림", t.title if cfg.titles else "미뤄 둔 일정이 있습니다.",
                            _day_url(day), t.path))
    for path, more, people in ShareWatch(cfg.state_path.with_name("share-watch.json")).check(vault):
        title = path.rsplit("/", 1)[-1].removesuffix(".md")
        alerts.append(Alert(f"share|{path}|{now.isoformat()}", "공유 중인 노트에 민감한 값이 늘었어요",
                            (f"{title}: " if cfg.titles else "") + f"{sensitive_summary(more)}. 공개 링크 {people}개가 열려 있어요.",
                            f"/notes/n/{vault.ref_of(path)}"))
    quiet = in_quiet(store.prefs(space), now)
    done = []
    for a in alerts:
        if a.key in log:
            continue
        if quiet:
            status = "held"
        else:
            status = store.broadcast(space, _message(a), urgency="high" if a.kind in ("daily", "start", "snooze") else "normal",
                                     post=post).status
        store.record(space, key=a.key, kind=a.kind, title=a.title, body=a.body, url=a.url, task=a.task,
                     status=status, now=now.timestamp())
        log.add(a.key, now)
        done.append(a.key)
    if not quiet:
        held = store.held(space)
        if held:
            store.release_held(space)
            lines = "\n".join(f"- {h['title']}" + (f" · {h['body']}" if h["task"] and cfg.titles else "")
                              for h in held[:10])
            if len(held) > 10:
                lines += f"\n외 {len(held) - 10}건"
            a = Alert(f"quiet|{now.isoformat(timespec='minutes')}", f"🌙 조용한 시간 동안 챙길 알림 {len(held)}건",
                      lines if cfg.titles else "알림함에서 확인하세요.", "/alerts")
            st = store.broadcast(space, _message(a), post=post).status
            store.record(space, key=a.key, kind="quiet", title=a.title, body=a.body, url=a.url, status=st,
                         now=now.timestamp())
            done.append(a.key)
    return done


def send_test(store: PushStore, space: str, username: str | None = None, post=http_post) -> Any:
    from .push import send_test_message

    return send_test_message(store, space, username, post)


def space_config(cfg: RemindConfig, name: str, default: str) -> RemindConfig:
    """공간별 설정: 보낸 기록 파일만 다르다."""
    if name == default:
        return cfg
    import dataclasses

    return dataclasses.replace(cfg, state_path=cfg.state_path.parent / "spaces" / name / cfg.state_path.name)


def loop_spaces(spaces, cfg: RemindConfig, every: float, beat=lambda: None) -> None:
    """모든 공간을 돌며 알림을 보낸다. 새로 만든 공간도 다음 바퀴에 들어온다. beat: 살아 있다는 기록(watch.py)."""
    store = open_store(cfg)
    print(f"일정 알림 시작: 웹 푸시, 알림함 {cfg.push_db}", flush=True)
    while True:
        spaces.forget_gone()
        for name in spaces.names():
            try:
                beat()
                sent = run_once(spaces.vault(name, git=False, readonly=True), space_config(cfg, name, spaces.default), store, name)
                if sent:
                    print(json.dumps({"space": name, "sent": sent}, ensure_ascii=False), flush=True)
            except Exception as e:  # noqa: BLE001 - 한 공간의 오류가 다른 공간 알림을 막지 않게
                print(f"알림 처리 중 오류({name}): {type(e).__name__}: {e}", flush=True)
        _time.sleep(every)
