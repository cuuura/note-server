import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from note_server.core.errors import Problems
from note_server.core.schedule import parse_remind
from note_server.push import PushStore
from note_server.reminder import RemindConfig, config_from_env, plan, run_once, task_from_props

from .test_review import PW, _client

TZ = ZoneInfo("Asia/Seoul")


def at(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=TZ)


def T(title, **pr):
    return task_from_props(f"50-schedule/{title}.md", title, pr, TZ)


def cfg(**kw):
    return RemindConfig(**kw)


def keys(alerts):
    return [a.key.split("|")[0] for a in alerts]


def test_parse_remind():
    assert parse_remind(None) is None
    assert parse_remind("none") == [] and parse_remind(False) == []
    assert parse_remind("1d, 2h") == [timedelta(days=1), timedelta(hours=2)]
    with pytest.raises(ValueError):
        parse_remind("soon")


def test_daily_digest_contents_and_window():
    tasks = [
        T("A사 점검", date="2026-12-10T14:00"),
        T("B사 견적", due="2026-12-10"),
        T("늦은 일", due="2026-12-08"),
        T("보류한 늦은 일", due="2026-12-01", state="hold"),
        T("끝난 일", date="2026-12-10", state="done"),
        T("긴 작업", date="2026-12-09", end="2026-12-11"),
    ]
    a = plan(tasks, at(2026, 12, 10, 8, 31), cfg())
    daily = [x for x in a if x.key == "daily|2026-12-10"][0]
    assert "12월 10일(목)" in daily.text
    assert "기한 지남 1건\n- (기한 12/8) 늦은 일" in daily.text
    assert "오늘 일정 2건\n- 긴 작업\n- 14:00 A사 점검" in daily.text
    assert "오늘 기한 1건\n- B사 견적" in daily.text
    assert "보류" not in daily.text and "끝난 일" not in daily.text
    assert daily.title == "📅 12월 10일(목) 일정" and daily.url == "/schedule?view=day&d=2026-12-10"
    assert "확인할 자료" not in daily.text
    only = plan([], at(2026, 12, 10, 8, 31), cfg(), 2)[0]
    assert only.body == "확인할 자료 2건" and only.url == "/alerts"
    assert "daily" not in keys(plan(tasks, at(2026, 12, 10, 8, 29), cfg()))
    assert "daily" not in keys(plan(tasks, at(2026, 12, 10, 12, 0), cfg()))  # 3시간 지나면 안 보냄
    # 제목 끄기
    off = [x for x in plan(tasks, at(2026, 12, 10, 8, 31), cfg(titles=False)) if x.key.startswith("daily")][0]
    assert "A사" not in off.text and "기한 지남 1건, 오늘 일정 2건, 오늘 기한 1건" in off.text


def test_start_and_due_alerts():
    tasks = [T("A사 점검", date="2026-12-10T14:00"), T("B사 견적", due="2026-12-11")]
    assert keys(plan(tasks, at(2026, 12, 10, 13, 29), cfg())) == []
    a = plan(tasks, at(2026, 12, 10, 13, 31), cfg())
    assert keys(a) == ["start"] and "30분 뒤 시작" in a[0].title and a[0].body == "A사 점검"
    assert a[0].task == "50-schedule/A사 점검.md"
    assert keys(plan(tasks, at(2026, 12, 10, 14, 0), cfg())) == []  # 시작이 지나면 안 보냄
    a = plan(tasks, at(2026, 12, 10, 18, 0), cfg())
    assert "due" in keys(a) and "기한 내일까지" in [x for x in a if x.key.startswith("due")][0].text


def test_remind_property_overrides():
    tasks = [T("A사 점검", date="2026-12-10T14:00", remind="2h"), T("B사 견적", due="2026-12-11", remind="none")]
    assert keys(plan(tasks, at(2026, 12, 10, 12, 1), cfg())) == ["start"]
    assert keys(plan(tasks, at(2026, 12, 10, 18, 0), cfg())) == []


def test_run_once_dedupes(vault, full, tmp_path):
    soon = (vault._now() + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M")
    vault.create(full, type="task", title="A사 점검", properties={"date": soon}, sections={"내용": "x"})
    c = cfg(state_path=tmp_path / "sent.json", daily=(vault._now() + timedelta(hours=5)).time())
    store = PushStore(tmp_path / "push.db")
    assert len(run_once(vault, c, store, "main")) == 1
    assert run_once(vault, c, store, "main") == []
    rows = store.alerts("main")
    assert len(rows) == 1 and rows[0]["body"] == "A사 점검" and rows[0]["status"] == "none"  # 기기 없음
    assert store.unread("main") == 1
    assert soon[:10] in (tmp_path / "sent.json").read_text()


def test_remind_validated_on_task(vault, full):
    with pytest.raises(Problems):
        vault.create(full, type="task", title="잘못된 알림", properties={"due": "2026-12-10", "remind": "곧"},
                     sections={"내용": "x"})


def test_config_from_env(tmp_path):
    c = config_from_env({"NOTE_PUBLIC_URL": "https://notes.example/", "NOTE_INDEX": str(tmp_path / "i.db"),
                         "NOTE_REMIND_DAILY": "07:45", "NOTE_REMIND_TITLES": "false"})
    assert c.public_url == "https://notes.example" and c.daily.hour == 7 and not c.titles
    assert c.state_path == tmp_path / "reminders.json" and c.push_db == tmp_path / "push.sqlite3"
    assert config_from_env({"NOTE_PUSH_DB": "/shared/p.db"}).push_db.as_posix() == "/shared/p.db"


def test_postpone_from_today_when_overdue(vault, full):
    today = vault._now().date()
    vault.create(full, type="task", title="늦은 일", properties={"due": (today - timedelta(days=3)).isoformat()},
                 sections={"내용": "x"})
    r = vault.postpone_task(full, task="늦은 일", days=1)
    assert r["properties"]["due"] == (today + timedelta(days=1)).isoformat()
    vault.create(full, type="task", title="회의", properties={"date": "2099-01-05T10:00", "end": "2099-01-06"},
                 sections={"내용": "x"})
    r = vault.postpone_task(full, task="회의", days=7)
    assert r["properties"]["date"] == "2099-01-12T10:00" and r["properties"]["end"] == "2099-01-13"


def test_schedule_page(vault, full, tmp_path):
    today = vault._now().date()
    vault.create(full, type="task", title="A사 점검", properties={"date": today.isoformat()}, sections={"내용": "x"})
    vault.create(full, type="task", title="늦은 일", properties={"due": (today - timedelta(days=2)).isoformat()},
                 sections={"내용": "x"})
    c = _client(vault, tmp_path)
    page = c.get("/schedule").text
    assert 'name="next" value="/schedule"' in page  # 로그인 화면
    ok = c.post("/review/login", data={"username": "me", "password": PW, "next": "/schedule"},
                follow_redirects=False)
    assert ok.headers["location"] == "/schedule"
    page = c.get("/schedule").text
    assert "A사 점검" in page and "기한 지남" in page and "늦은 일" in page
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/schedule", data={"csrf": token, "path": "50-schedule/A사 점검.md", "action": "done"})
    assert "A사 점검: 완료" in r.text
    n = vault.read("A사 점검")
    assert n["properties"]["state"] == "done" and "me: state: todo → done; 일정 페이지에서" in n["body"]
    c.post("/schedule", data={"csrf": token, "path": "50-schedule/늦은 일.md", "action": "later7"})
    assert vault.read("늦은 일")["properties"]["due"] == today + timedelta(days=7)
    bad = c.post("/schedule", data={"csrf": "x", "path": "50-schedule/늦은 일.md", "action": "done"})
    assert "만료" in bad.text
    # 외부 주소로 돌려보내지 않는다
    ev = c.post("/review/login", data={"username": "me", "password": PW, "next": "https://evil.example"},
                follow_redirects=False)
    assert ev.headers["location"] == "/review"


def test_schedule_views_and_board_move(vault, full, tmp_path):
    today = vault._now().date()
    vault.create(full, type="task", title="B사 회의", properties={"date": today.isoformat() + "T10:00"},
                 sections={"내용": "x"})
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/schedule"})
    for view, mark in (("month", 'class="month"'), ("week", 'class="week"'), ("day", "B사 회의"),
                       ("board", 'data-state="doing"')):
        page = c.get("/schedule", params={"view": view, "d": today.isoformat()}).text
        assert mark in page and "B사 회의" in page, view
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/schedule", data={"csrf": token, "path": "50-schedule/B사 회의.md", "action": "hold",
                                  "back": "/schedule?view=board"})
    assert "B사 회의: 보류" in r.text and "view=board" in str(r.url)
    assert vault.read("B사 회의")["properties"]["state"] == "hold"
    # 다른 곳으로 돌려보내지 않는다
    r = c.post("/schedule", data={"csrf": token, "path": "50-schedule/B사 회의.md", "action": "todo",
                                  "back": "https://evil.example"}, follow_redirects=False)
    assert r.headers["location"].startswith("/schedule?")
