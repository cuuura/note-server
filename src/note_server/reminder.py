"""일정 알림: 웹 푸시(설치한 웹앱·브라우저)로 알림과 일정 페이지 링크를 보내고, 알림함에 남긴다.

- 매일 요약(기본 08:30): 오늘 일정, 오늘 기한, 기한 지남. 기한 지남은 done·hold가 될 때까지 매일 나온다.
- 시작 알림: 시각이 있는 일정은 시작 30분 전(기본).
- 기한 알림: 기한 전날 18:00(기본). 기준은 '기한 당일 18:00'이고 그보다 1일 앞이 기본값이다.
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

from .core.note import Note, link_targets
from .core.schema import CHECK, INBOX
from .core.schedule import day_of, parse_offset, parse_remind, parse_when
from .push import PushStore, http_post, in_quiet

WEEKDAYS = "월화수목금토일"
CLOSED = ("done", "hold")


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


def _at(v: Any, tz: ZoneInfo) -> datetime | None:
    try:
        w = parse_when(v)
    except ValueError:
        return None
    return datetime.fromisoformat(w).replace(tzinfo=tz) if isinstance(w, str) else None


def task_from_props(path: str, title: str, pr: dict, tz: ZoneInfo) -> Task | None:
    try:
        remind = parse_remind(pr.get("remind"))
    except ValueError:
        remind = None
    t = Task(
        path=path, title=title, state=str(pr.get("state") or "todo"),
        start=day_of(pr.get("date")), start_at=_at(pr.get("date"), tz) if pr.get("date") else None,
        end=day_of(pr.get("end")), due=day_of(pr.get("due")),
        due_at=_at(pr.get("due"), tz) if pr.get("due") else None,
        remind=remind, customer=", ".join(link_targets(pr.get("customer"))),
    )
    return t if (t.start or t.due) else None


def load_tasks(vault) -> list[Task]:
    vault.maybe_sync()
    out = []
    for m in vault.index.list(type="task"):
        p = vault.root / m["path"]
        try:
            pr = Note.parse(p.read_text(encoding="utf-8")).properties
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        t = task_from_props(m["path"], m["title"], pr, vault.tz)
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


def _line(t: Task, show_date: bool = False) -> str:
    bits = []
    if t.start_at:
        bits.append(t.start_at.strftime("%H:%M"))
    if show_date and t.due:
        bits.append(f"(기한 {_md(t.due)})")
    head = " ".join(bits)
    return f"- {head + ' ' if head else ''}{t.title}"


def plan(tasks: list[Task], now: datetime, cfg: RemindConfig, checks: int = 0) -> list[Alert]:
    """지금 보내야 할 알림들. 보낸 기록은 여기서 보지 않는다(호출하는 쪽이 키로 거른다)."""
    tz = now.tzinfo
    today = now.date()
    alerts: list[Alert] = []
    open_ = [t for t in tasks if t.state not in CLOSED]

    # 매일 요약
    fire = datetime.combine(today, cfg.daily, tz)
    if fire <= now < fire + cfg.daily_grace:
        todays = sorted(
            (t for t in open_ if t.start and t.start <= today <= max(x for x in (t.start, t.end) if x)),
            key=lambda t: (t.start_at or datetime.combine(today, time.min, tz), t.title),
        )
        due_today = sorted((t for t in open_ if t.due == today and t not in todays), key=lambda t: t.title)
        late = sorted((t for t in open_ if t.due and t.due < today), key=lambda t: (t.due, t.title))
        if todays or due_today or late or checks:
            head = f"📅 {today.month}월 {today.day}일({WEEKDAYS[today.weekday()]}) 일정"
            if cfg.titles:
                parts = []
                if late:
                    parts.append(f"기한 지남 {len(late)}건\n" + "\n".join(_line(t, True) for t in late))
                if todays:
                    parts.append(f"오늘 일정 {len(todays)}건\n" + "\n".join(_line(t) for t in todays))
                if due_today:
                    parts.append(f"오늘 기한 {len(due_today)}건\n" + "\n".join(_line(t) for t in due_today))
                if checks:
                    parts.append(f"확인할 자료 {checks}건")
                text = "\n\n".join(parts)
            else:
                text = ", ".join(f"{n} {len(x)}건" for n, x in (("기한 지남", late), ("오늘 일정", todays),
                                                               ("오늘 기한", due_today)) if x)
                if checks:
                    text += (", " if text else "") + f"확인할 자료 {checks}건"
            alerts.append(Alert(f"daily|{today.isoformat()}", head, text,
                                _day_url(today) if todays or due_today or late else "/alerts"))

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
        # 기한 알림: 기준은 기한 당일 due_at(기한에 시각이 있으면 그 시각)
        if t.due:
            ref = t.due_at or datetime.combine(t.due, cfg.due_at, tz)
            for off in (cfg.due_before if offs is None else offs):
                if ref - off <= now < ref:
                    dd = (t.due - today).days
                    when = "오늘" if dd <= 0 else "내일" if dd == 1 else f"{dd}일 뒤({_md(t.due)})"
                    body = t.title if cfg.titles else "기한이 다가오는 일정이 있습니다."
                    alerts.append(Alert(f"due|{t.path}|{t.due.isoformat()}|{off}", f"⏳ 기한 {when}까지", body,
                                        _day_url(t.due), t.path))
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
    body = a.body if len(a.body) <= 1500 else a.body[:1500] + "…"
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
    alerts = plan(tasks, now, cfg, sum(1 for m in vault.index.list(folder=INBOX) if m["status"] == CHECK))
    for s in store.due_snoozes(space, now):
        store.fire_snooze(s["id"])
        t = by_path.get(s["task"])
        if t is None or t.state in CLOSED:
            continue  # 그사이 끝났거나 지운 일정
        day = t.start or t.due or now.date()
        alerts.append(Alert(f"snooze|{s['id']}", "🔔 미뤄 둔 알림", t.title if cfg.titles else "미뤄 둔 일정이 있습니다.",
                            _day_url(day), t.path))
    quiet = in_quiet(store.prefs(space), now)
    done = []
    for a in alerts:
        if a.key in log:
            continue
        if quiet:
            status = "held"
        else:
            status = store.broadcast(space, _message(a), urgency="high" if a.kind in ("start", "snooze") else "normal",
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


def loop_spaces(spaces, cfg: RemindConfig, every: float) -> None:
    """모든 공간을 돌며 알림을 보낸다. 새로 만든 공간도 다음 바퀴에 들어온다."""
    store = open_store(cfg)
    print(f"일정 알림 시작: 웹 푸시, 알림함 {cfg.push_db}", flush=True)
    while True:
        for name in spaces.names():
            try:
                sent = run_once(spaces.vault(name, git=False), space_config(cfg, name, spaces.default), store, name)
                if sent:
                    print(json.dumps({"space": name, "sent": sent}, ensure_ascii=False), flush=True)
            except Exception as e:  # noqa: BLE001 - 한 공간의 오류가 다른 공간 알림을 막지 않게
                print(f"알림 처리 중 오류({name}): {type(e).__name__}: {e}", flush=True)
        _time.sleep(every)
