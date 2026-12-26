"""서비스가 살아 있는지 서로 확인하고, 멈추면 관리자에게 알린다.

- 서비스마다 살아 있다는 기록을 남긴다. 자리는 창구·수집·알림·WebDAV가 같이 쓰는 폴더(푸시 DB 옆)의 watch.sqlite3.
  웹 서비스는 자기 주소를 스스로 불러 답이 올 때만 적는다. 프로세스는 있는데 응답이 없는 것도 잡기 위해서다.
  점검(lint)은 그 폴더가 없어 기본 볼트의 .note-server/lint-beat.json에 적는다(git·WebDAV·색인 밖).
- 창구와 알림 서비스가 함께 지켜본다. 한쪽이 멈추면 다른 쪽이 알린다. 같은 일은 DB에서 먼저 잡은 쪽만 보낸다.
- 5분 넘게 기록이 없으면 멈춘 것으로 보고 한 번, 돌아오면 한 번 더 알린다. 조용한 시간이면 끝난 뒤에 보내고,
  그사이 돌아왔으면 보내지 않는다(서버 상태 화면의 '멈췄던 기록'에는 남는다).
- 로컬 AI는 PC라 꺼져 있을 때가 많다. 기다리는 자료가 있을 때만 알린다.

서버 전체의 전원이나 인터넷이 끊긴 것은 여기서 알 수 없다. 새 버전이 뜨지 않은 것은 배포 작업(.github/deploy.sh)이 확인한다.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from .config import Settings
from .push import PushStore, in_quiet

GRACE = 300  # 이만큼 넘게 기록이 없으면 멈춘 것으로 본다
BEAT = 30
KEEP = 90 * 86400
LINT_BEAT = ".note-server/lint-beat.json"
LLM = "llm"


@dataclass(frozen=True)
class Service:
    label: str
    container: str
    down: str  # 알림 제목
    effect: str  # 그동안 안 되는 것
    up: str
    after: str = ""


SERVICES = {
    "gateway": Service("노트 화면·AI 연결", "note-gateway", "노트 화면과 AI 연결이 멈췄어요",
                       "그동안 노트를 열거나 AI로 저장할 수 없어요.", "노트 화면과 AI 연결이 다시 돼요"),
    "intake": Service("새로 넣기", "note-intake", "새로 넣기가 멈췄어요", "그동안 자료를 넣을 수 없어요.", "새로 넣기가 다시 돼요"),
    "reminder": Service("일정 알림", "note-reminder", "일정 알림이 멈췄어요", "그동안 일정 알림이 가지 않아요.",
                        "일정 알림이 다시 돼요", "때가 지나지 않은 알림은 이제 보내요."),
    "linter": Service("노트 점검", "note-linter", "노트 점검이 멈췄어요", "노트를 쓰는 데는 문제없어요.", "노트 점검이 다시 돼요"),
    "webdav": Service("WebDAV", "note-webdav", "WebDAV가 멈췄어요", "그동안 WebDAV로 노트를 받을 수 없어요.", "WebDAV가 다시 돼요"),
    LLM: Service("로컬 AI", "", "로컬 AI가 응답하지 않아요", "PC를 켜면 이어서 해요.", "로컬 AI가 다시 돼요",
                 "기다리던 자료를 이어서 해요."),
}


@dataclass
class State:
    name: str
    at: float  # 마지막으로 살아 있던 때
    every: float
    down: bool
    since: float = 0  # 멈춘 때
    waiting: int = 0  # 로컬 AI를 기다리는 자료
    seen: float = 0  # 로컬 AI가 되는지 마지막으로 물어본 때

    @property
    def limit(self) -> float:
        """기록이 이만큼 넘게 없으면 멈춘 것. 가끔 도는 서비스는 그 간격만큼 더 기다린다."""
        return GRACE if self.every <= 60 else self.every + GRACE

    @property
    def service(self) -> Service:
        return SERVICES[self.name]


def when(ts: float, tz: ZoneInfo, now: float) -> str:
    d, n = datetime.fromtimestamp(ts, tz), datetime.fromtimestamp(now, tz)
    return f"{d:%H:%M}" if d.date() == n.date() else f"{d.month}월 {d.day}일 {d:%H:%M}"


def span(sec: float) -> str:
    m = max(1, round(sec / 60))
    if m < 60:
        return f"{m}분"
    if m < 1440:
        return f"{m // 60}시간" + (f" {m % 60}분" if m % 60 else "")
    return f"{m // 1440}일" + (f" {m % 1440 // 60}시간" if m % 1440 // 60 else "")


class Watch:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.tz = ZoneInfo(settings.tz)
        path = settings.push_path.parent / "watch.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        create table if not exists beats (name text primary key, at real not null, every real not null,
            info text not null default '{}');
        create table if not exists outages (id integer primary key, name text not null, start real not null, end real,
            back integer not null default 0);
        create unique index if not exists outages_open on outages(name) where end is null;
        create table if not exists notices (outage integer not null, username text not null, what text not null,
            primary key (outage, username, what));
        create table if not exists admins (username text primary key, space text not null);
        create table if not exists builds (id integer primary key, version text not null, at real not null);
        """)
        self.db.commit()
        self._from = self._last = 0.0  # 지켜보기 시작한 때, 마지막으로 본 때

    def _x(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    # --- 살아 있다는 기록 ---
    def beat(self, name: str, every: float = BEAT, info: dict | None = None, at: float | None = None) -> None:
        self._x("insert into beats (name, at, every, info) values (?,?,?,?) on conflict(name) do update set "
                "at=excluded.at, every=excluded.every, info=excluded.info",
                (name, time.time() if at is None else at, every, json.dumps(info or {})))

    def llm(self, ok: bool, waiting: int, now: float | None = None) -> None:
        """로컬 AI가 답했는지와 기다리는 자료 수. at에는 마지막으로 답한 때가 남는다."""
        now = now or time.time()
        r = self._x("select at, info from beats where name=?", (LLM,)).fetchone()
        old = json.loads(r["info"]) if r else {}
        self.beat(LLM, info={"seen": now, "waiting": waiting,
                             "from": (old.get("from") or now) if waiting else 0},
                  at=now if ok else r["at"] if r else 0)

    def states(self, now: float | None = None, watching: float = 0) -> list[State]:
        """기록을 남긴 적이 있는 서비스들. watching: 지켜보기 시작한 때. 서버를 껐다 켠 동안을 멈춤으로 보지 않게 한다."""
        now = now or time.time()
        rows = {r["name"]: (r["at"], r["every"], json.loads(r["info"])) for r in self._x("select * from beats")}
        lint = read_lint_beat(self.settings.vault)
        if lint:
            rows["linter"] = (*lint, {})
        out = []
        for name in SERVICES:
            if name not in rows:
                continue
            at, every, info = rows[name]
            if name == LLM:
                n, seen = int(info.get("waiting", 0)), float(info.get("seen", 0))
                since = max(at, float(info.get("from") or 0))
                # 수집이 멈춰 물어보지 못한 것은 로컬 AI 탓이 아니다
                down = n > 0 and seen > at and now - seen <= GRACE and now - max(since, watching) > GRACE
                out.append(State(name, at, every, down, since, n, seen))
            else:
                s = State(name, at, every, False, at)
                s.down = now - max(at, watching) > s.limit
                out.append(s)
        return out

    # --- 지켜보기 ---
    def set_admins(self, admins: list[tuple[str, str]]) -> None:
        """알림 받을 관리자(아이디, 공간). 알림 서비스는 계정 파일을 보지 않아서 창구가 적어 둔다."""
        with self._lock:
            if [tuple(r) for r in self.db.execute("select username, space from admins order by username")] == sorted(admins):
                return
            self.db.execute("delete from admins")
            self.db.executemany("insert into admins values (?,?)", admins)
            self.db.commit()

    def tick(self, push: PushStore, now: float | None = None) -> None:
        now = now or time.time()
        if now - self._last > GRACE / 2:  # 막 시작했거나 서버가 잠들었다 깨어남: 다른 서비스가 적을 틈을 준다
            self._from = now
        self._last = now
        for s in self.states(now, self._from):
            if s.down:
                self._x("insert or ignore into outages (name, start) values (?,?)", (s.name, s.since))
            elif s.name == LLM:
                if now - s.at <= GRACE or (not s.waiting and now - s.seen <= GRACE):
                    self._x("update outages set end=?, back=? where name=? and end is null",
                            (now, int(now - s.at <= GRACE), s.name))
            elif now - s.at <= s.limit:
                self._x("update outages set end=?, back=1 where name=? and end is null", (now, s.name))
        self._tell(push, now)
        self._x("delete from outages where end<?", (now - KEEP,))
        self._x("delete from notices where outage not in (select id from outages)")

    def _tell(self, push: PushStore, now: float) -> None:
        from .gateway.logins import LoginAlerts

        alerts = LoginAlerts(push, self.settings.default_space, self.settings.tz)
        rows = self._x("select * from outages where end is null or (back=1 and end>?)", (now - 86400,)).fetchall()
        if not rows:
            return
        for u in self._x("select * from admins").fetchall():
            if in_quiet(push.prefs(u["space"]), datetime.fromtimestamp(now, self.tz)):
                continue
            for o in rows:
                s = SERVICES[o["name"]]
                if o["end"] is None:
                    what, title = "down", s.down
                    body = f"{when(o['start'], self.tz, now)}부터예요. {s.effect}"
                    if o["name"] == LLM:
                        n = next((x.waiting for x in self.states(now) if x.name == LLM), 0)
                        body = f"기다리는 자료 {n}건이 있어요. {s.effect}"
                else:
                    if not self._told(o["id"], u["username"], "down"):  # 멈췄다고 알린 사람에게만
                        continue
                    what, title = "up", s.up
                    body = f"{span(o['end'] - o['start'])} 멈췄어요. {s.after}".strip()
                if self._x("insert or ignore into notices values (?,?,?)", (o["id"], u["username"], what)).rowcount:
                    alerts._post(SimpleNamespace(username=u["username"], space=u["space"]),
                                 f"{u['username']}|member|watch-{o['id']}-{what}", title, body, "/admin/status")

    def _told(self, outage: int, username: str, what: str) -> bool:
        return self._x("select 1 from notices where outage=? and username=? and what=?",
                       (outage, username, what)).fetchone() is not None

    def history(self, limit: int = 10) -> list[dict]:
        return [dict(r) for r in self._x("select * from outages order by start desc limit ?", (limit,))]

    # --- 버전 ---
    def started(self, version: str, now: float | None = None) -> None:
        """창구가 이 버전으로 떴다."""
        last = self._x("select version from builds order by id desc limit 1").fetchone()
        if version and (not last or last["version"] != version):
            self._x("insert into builds (version, at) values (?,?)", (version, now or time.time()))

    def builds(self) -> list[dict]:
        """지금 버전과 직전 버전."""
        return [dict(r) for r in self._x("select version, at from builds order by id desc limit 2")]


def build_version() -> str:
    """이미지를 만들 때 넣은 커밋 앞 7자리. 이미지가 아니면 빈 값."""
    return os.environ.get("NOTE_BUILD", "").strip()


def write_lint_beat(vault: Path, every: float) -> None:
    f = Path(vault) / LINT_BEAT
    try:
        f.parent.mkdir(exist_ok=True)
        tmp = f.with_name(f".tmp-{f.name}")
        tmp.write_text(json.dumps({"at": time.time(), "every": every}), encoding="utf-8")
        tmp.replace(f)
    except OSError as e:
        print(f"점검 기록을 남기지 못함: {e}", flush=True)


def read_lint_beat(vault: Path) -> tuple[float, float] | None:
    try:
        d = json.loads((Path(vault) / LINT_BEAT).read_text(encoding="utf-8"))
        return float(d["at"]), float(d["every"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _answers(url: str) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=10) as r:
            return r.status == 200
    except OSError:
        return False


def _loop(name: str, every: float, fn) -> threading.Thread:
    def run():
        while True:
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - 지켜보는 일이 서비스를 멈추면 안 된다
                print(f"상태 확인 오류({name}): {type(e).__name__}: {e}", flush=True)
            time.sleep(every)

    t = threading.Thread(target=run, name=f"note-{name}", daemon=True)
    t.start()
    return t


def start_beat(watch: Watch, name: str, port: int, path: str) -> threading.Thread:
    """웹 서비스: 자기 주소가 답할 때마다 적는다. 30초마다 부르는 것이 접속 기록을 덮지 않게 뺀다."""
    logging.getLogger("uvicorn.access").addFilter(lambda r: f"GET {path} " not in r.getMessage())

    def once():
        if _answers(f"http://127.0.0.1:{port}{path}"):
            watch.beat(name)

    return _loop(f"beat-{name}", BEAT, once)


def start_watch(watch: Watch, push: PushStore, admins=None) -> threading.Thread:
    """admins: 관리자 목록을 돌려주는 함수(창구만)."""
    def once():
        if admins:
            watch.set_admins(admins())
        watch.tick(push)

    return _loop("watch", 60, once)
