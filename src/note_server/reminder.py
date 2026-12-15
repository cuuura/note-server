"""일정 알림: 텔레그램으로 알림과 일정 페이지 링크만 보낸다. 입력은 받지 않는다.

- 매일 요약(기본 08:30): 오늘 일정, 오늘 기한, 기한 지남. 기한 지남은 done·hold가 될 때까지 매일 나온다.
- 시작 알림: 시각이 있는 일정은 시작 30분 전(기본).
- 기한 알림: 기한 전날 18:00(기본). 기준은 '기한 당일 18:00'이고 그보다 1일 앞이 기본값이다.
- 일정의 remind 속성(30m·2h·1d, 쉼표로 여럿, none)이 기본 간격을 바꾼다.

보낸 알림은 볼트 밖의 상태 파일에 키로 남겨 다시 보내지 않는다. 서버가 꺼져 있던 사이의 알림은
그 알림의 기준 시각 전까지만 늦게라도 보낸다(지난 일을 몰아서 보내지 않는다).
"""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import time as _time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .core.note import Note, link_targets
from .core.schedule import day_of, parse_offset, parse_remind, parse_when

WEEKDAYS = "월화수목금토일"
CLOSED = ("done", "hold")


@dataclass
class RemindConfig:
    token: str = ""
    chat_id: str = ""
    link: str = ""  # 일정 페이지 주소
    tz: str = "Asia/Seoul"
    daily: time = time(8, 30)
    daily_grace: timedelta = timedelta(hours=3)
    start_before: list[timedelta] = field(default_factory=lambda: [timedelta(minutes=30)])
    due_before: list[timedelta] = field(default_factory=lambda: [timedelta(days=1)])
    due_at: time = time(18, 0)
    titles: bool = True
    state_path: Path = Path("./data/reminders.json")

    @property
    def ready(self) -> bool:
        return bool(self.token and self.chat_id)


def _hm(v: str) -> time:
    h, m = v.strip().split(":")
    return time(int(h), int(m))


def config_from_env(env: dict[str, str] | None = None) -> RemindConfig:
    e = env if env is not None else os.environ
    public = e.get("NOTE_PUBLIC_URL", "").rstrip("/")
    index = Path(e.get("NOTE_INDEX", "./data/index.sqlite3"))

    def offsets(name: str, default: str) -> list[timedelta]:
        v = parse_remind(e.get(name) or default)
        return v if v is not None else [parse_offset(default)]

    return RemindConfig(
        token=e.get("NOTE_TELEGRAM_TOKEN", "").strip(),
        chat_id=e.get("NOTE_TELEGRAM_CHAT_ID", "").strip(),
        link=(public + "/schedule") if public else "",
        tz=e.get("NOTE_TZ", "Asia/Seoul"),
        daily=_hm(e.get("NOTE_REMIND_DAILY") or "08:30"),
        start_before=offsets("NOTE_REMIND_START_BEFORE", "30m"),
        due_before=offsets("NOTE_REMIND_DUE_BEFORE", "1d"),
        due_at=_hm(e.get("NOTE_REMIND_DUE_AT") or "18:00"),
        titles=(e.get("NOTE_REMIND_TITLES", "true").strip().lower() in ("1", "true", "yes", "on")),
        state_path=Path(e.get("NOTE_REMIND_STATE") or index.parent / "reminders.json"),
    )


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
    text: str


def _md(d: date) -> str:
    return f"{d.month}/{d.day}"


def _line(t: Task, show_date: bool = False) -> str:
    bits = []
    if t.start_at:
        bits.append(t.start_at.strftime("%H:%M"))
    if show_date and t.due:
        bits.append(f"(기한 {_md(t.due)})")
    head = " ".join(bits)
    return f"- {head + ' ' if head else ''}{t.title}"


def plan(tasks: list[Task], now: datetime, cfg: RemindConfig) -> list[Alert]:
    """지금 보내야 할 알림들. 보낸 기록은 여기서 보지 않는다(호출하는 쪽이 키로 거른다)."""
    tz = now.tzinfo
    today = now.date()
    link = f"\n\n일정 페이지: {cfg.link}" if cfg.link else ""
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
        if todays or due_today or late:
            head = f"📅 {today.month}월 {today.day}일({WEEKDAYS[today.weekday()]}) 일정"
            if cfg.titles:
                parts = [head]
                if late:
                    parts.append(f"기한 지남 {len(late)}건\n" + "\n".join(_line(t, True) for t in late))
                if todays:
                    parts.append(f"오늘 일정 {len(todays)}건\n" + "\n".join(_line(t) for t in todays))
                if due_today:
                    parts.append(f"오늘 기한 {len(due_today)}건\n" + "\n".join(_line(t) for t in due_today))
                text = "\n\n".join(parts)
            else:
                counts = [f"{n} {len(x)}건" for n, x in (("기한 지남", late), ("오늘 일정", todays),
                                                         ("오늘 기한", due_today)) if x]
                text = head + ": " + ", ".join(counts)
            alerts.append(Alert(f"daily|{today.isoformat()}", text + link))

    for t in open_:
        offs = t.remind
        # 시작 알림: 시각이 있는 일정만
        if t.start_at:
            for off in (cfg.start_before if offs is None else offs):
                if t.start_at - off <= now < t.start_at:
                    when = _ago(off)
                    body = (f"⏰ {when} 시작 ({t.start_at.strftime('%m/%d %H:%M')})\n{t.title}" if cfg.titles
                            else f"⏰ {when} 시작하는 일정이 있습니다.")
                    alerts.append(Alert(f"start|{t.path}|{t.start_at.isoformat()}|{off}", body + link))
        # 기한 알림: 기준은 기한 당일 due_at(기한에 시각이 있으면 그 시각)
        if t.due:
            ref = t.due_at or datetime.combine(t.due, cfg.due_at, tz)
            for off in (cfg.due_before if offs is None else offs):
                if ref - off <= now < ref:
                    dd = (t.due - today).days
                    when = "오늘" if dd <= 0 else "내일" if dd == 1 else f"{dd}일 뒤({_md(t.due)})"
                    body = (f"⏳ 기한 {when}까지\n{t.title}" if cfg.titles
                            else f"⏳ 기한이 {when}인 일정이 있습니다.")
                    alerts.append(Alert(f"due|{t.path}|{t.due.isoformat()}|{off}", body + link))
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


Sender = Callable[[str], None]


class TelegramError(RuntimeError):
    pass


def telegram_call(token: str, method: str, params: dict[str, Any], opener=urllib.request.urlopen) -> Any:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode()
    try:
        with opener(urllib.request.Request(url, data=data), timeout=20) as r:
            body = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read().decode()).get("description", "")
        except ValueError:
            desc = ""
        raise TelegramError(f"텔레그램 오류 {e.code}: {desc}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise TelegramError(f"텔레그램에 연결하지 못했습니다: {type(e).__name__}") from None
    if not body.get("ok"):
        raise TelegramError(f"텔레그램 오류: {body.get('description', '')}")
    return body.get("result")


def telegram_sender(cfg: RemindConfig) -> Sender:
    def send(text: str) -> None:
        telegram_call(cfg.token, "sendMessage", {
            "chat_id": cfg.chat_id, "text": text, "disable_web_page_preview": "true",
        })

    return send


def run_once(vault, cfg: RemindConfig, send: Sender, now: datetime | None = None) -> list[str]:
    """보낼 알림을 보내고 보낸 키를 돌려준다. 보내다 실패한 것은 다음 번에 다시 시도한다."""
    now = now or datetime.now(ZoneInfo(cfg.tz))
    log = SentLog(cfg.state_path)
    sent = []
    for a in plan(load_tasks(vault), now, cfg):
        if a.key in log:
            continue
        try:
            send(a.text)
        except TelegramError as e:
            print(f"알림 실패: {e}", flush=True)
            continue
        log.add(a.key, now)
        sent.append(a.key)
    return sent


def chats(token: str) -> list[dict]:
    """봇에게 최근 말을 건 대화방 목록(채팅 ID 찾기용)."""
    seen: dict[str, dict] = {}
    for u in telegram_call(token, "getUpdates", {"timeout": 0}) or []:
        msg = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        c = msg.get("chat") or {}
        if "id" in c:
            name = c.get("title") or " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x)
            seen[str(c["id"])] = {"chat_id": str(c["id"]), "type": c.get("type", ""), "name": name}
    return list(seen.values())


def loop(vault, cfg: RemindConfig, every: float) -> None:
    if not cfg.ready:
        print("NOTE_TELEGRAM_TOKEN과 NOTE_TELEGRAM_CHAT_ID가 없어 알림을 보내지 않습니다.", flush=True)
    send = telegram_sender(cfg)
    while True:
        if cfg.ready:
            try:
                sent = run_once(vault, cfg, send)
                if sent:
                    print(json.dumps({"sent": sent}, ensure_ascii=False), flush=True)
            except Exception as e:  # noqa: BLE001 - 알림 하나 때문에 서비스가 죽지 않게
                print(f"알림 처리 중 오류: {type(e).__name__}: {e}", flush=True)
        _time.sleep(every)


# --- 회원 공간 ---
def parse_chats(raw: str) -> dict[str, str]:
    """NOTE_TELEGRAM_CHATS="공간:채팅ID,공간:채팅ID". 기본 공간은 NOTE_TELEGRAM_CHAT_ID를 쓴다."""
    out = {}
    for item in (raw or "").split(","):
        name, _, chat = item.strip().partition(":")
        if name and chat.strip():
            out[name.strip()] = chat.strip()
    return out


def for_space(cfg: RemindConfig, name: str, default: str, chat_map: dict[str, str]) -> RemindConfig:
    """공간별 설정: 채팅방과 보낸 기록 파일만 다르다. 일정 페이지 링크는 같고, 로그인한 계정의 공간이 열린다."""
    if name == default:
        return dataclasses.replace(cfg, chat_id=chat_map.get(name) or cfg.chat_id)
    state = cfg.state_path.parent / "spaces" / name / cfg.state_path.name
    return dataclasses.replace(cfg, chat_id=chat_map.get(name, ""), state_path=state)


def loop_spaces(spaces, cfg: RemindConfig, chat_map: dict[str, str], every: float) -> None:
    """모든 공간을 돌며 알림을 보낸다. 채팅방이 없는 공간은 건너뛴다. 새로 만든 공간도 다음 바퀴에 들어온다."""
    if not cfg.token:
        print("NOTE_TELEGRAM_TOKEN이 없어 알림을 보내지 않습니다.", flush=True)
    while True:
        if cfg.token:
            for name in spaces.names():
                c = for_space(cfg, name, spaces.default, chat_map)
                if not c.ready:
                    continue
                try:
                    sent = run_once(spaces.vault(name, git=False), c, telegram_sender(c))
                    if sent:
                        print(json.dumps({"space": name, "sent": sent}, ensure_ascii=False), flush=True)
                except Exception as e:  # noqa: BLE001 - 한 공간의 오류가 다른 공간 알림을 막지 않게
                    print(f"알림 처리 중 오류({name}): {type(e).__name__}: {e}", flush=True)
        _time.sleep(every)
