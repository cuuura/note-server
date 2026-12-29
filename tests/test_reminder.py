import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from note_server.core.daylist import next_workday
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
    assert "기한 지남: 늦은 일 (기한 12/8)" in daily.text
    assert "오늘 일정 2건\n- 긴 작업\n- 14:00 A사 점검" in daily.text
    assert "오늘 기한: B사 견적" in daily.text
    assert "보류" not in daily.text and "끝난 일" not in daily.text
    assert daily.title == "12월 10일(목) 업무 4건" and daily.url == "/schedule?view=day&d=2026-12-10"
    assert "확인할 자료" not in daily.text
    only = plan([], at(2026, 12, 10, 8, 31), cfg(), 2)[0]
    assert only.body == "확인할 자료 2건" and only.url == "/alerts"
    assert "daily" not in keys(plan(tasks, at(2026, 12, 10, 8, 29), cfg()))
    assert "daily" not in keys(plan(tasks, at(2026, 12, 10, 12, 0), cfg()))  # 3시간 지나면 안 보냄
    # 제목 끄기
    off = [x for x in plan(tasks, at(2026, 12, 10, 8, 31), cfg(titles=False)) if x.key.startswith("daily")][0]
    assert "A사" not in off.text and "기한 지남 1건, 오늘 일정 2건, 오늘 기한 1건" in off.text


HOL = {date(2027, 1, 1): "신정"}


def test_daily_digest_groups_work_and_personal_in_order():
    def P(title, **pr):
        return task_from_props(f"50-schedule/{title}.md", title, pr, TZ, personal=True)

    late = task_from_props("50-schedule/늦은 일.md", "늦은 일", {"due": "2026-12-28"}, TZ, postponed=2)
    tasks = [T("장애", form="issue"), T("언젠가", state="todo", date=None), T("진행", due="2027-01-20", state="doing"),
             T("신정 기한", due="2027-01-01"), T("월요일 기한", due="2027-01-04"), late, P("저녁 약속", date="2026-12-31T18:30"),
             P("집세", due="2027-01-01")]
    tasks = [t for t in tasks if t]
    a = plan(tasks, at(2026, 12, 31, 8, 31), cfg(), holidays=HOL)[0]
    assert a.title == "12월 31일(목) 업무 4건 · 개인 1건"
    assert a.body == ("[업무]\n기한 지남: 늦은 일 (기한 12/28, 2번 미룸)\n오늘이 마지막 근무일: 신정 기한 (기한 1/1)\n"
                      "진행 중: 진행 (기한 1/20)\n날짜 없는 요청·장애: 장애\n\n[개인]\n오늘 일정: 18:30 저녁 약속")
    # 공휴일: 개인만. 업무는 그날 날짜가 잡힌 것만
    a = plan(tasks, at(2027, 1, 1, 8, 31), cfg(), holidays=HOL)[0]
    assert a.title == "1월 1일(금) 신정 · 개인 1건" and a.body == "[개인]\n오늘 기한: 집세" and "area=" in a.url
    a = plan([*tasks, T("서버 작업", date="2027-01-01T10:00")], at(2027, 1, 1, 8, 31), cfg(), holidays=HOL)[0]
    assert "[업무]\n오늘 일정: 10:00 서버 작업" in a.body and "area=" not in a.url and "늦은 일" not in a.body
    # 쉬는 날에 알릴 것이 없으면 보내지 않는다
    assert plan([late], at(2027, 1, 2, 8, 31), cfg(), 3, HOL) == []


def test_due_alert_moves_to_last_workday():
    work = [T("보고서", due="2027-01-04")]  # 월요일 기한 → 전날은 일요일, 금요일은 신정
    assert keys(plan(work, at(2026, 12, 31, 18, 1), cfg(), holidays=HOL)) == ["due"]
    for now in (at(2026, 12, 31, 17, 59), at(2027, 1, 1, 9), at(2027, 1, 3, 18, 1), at(2027, 1, 4, 0, 1)):
        assert "due" not in keys(plan(work, now, cfg(), holidays=HOL)), now
    mine = [task_from_props("a.md", "a", {"due": "2027-01-04"}, TZ, personal=True)]
    assert "due" in keys(plan(mine, at(2027, 1, 3, 18, 1), cfg(), holidays=HOL))
    asked = [T("보고서", due="2027-01-04", remind="1d")]
    assert "due" in keys(plan(asked, at(2027, 1, 3, 18, 1), cfg(), holidays=HOL))


def test_postponed_count_and_day_page(vault, full, tmp_path):
    from note_server.core.daylist import postponed_count

    log = ("- 2026-12-25 17:46 a: due: 2026-12-23 → 2027-01-01; 미룸\n- 2026-12-26 09:00 a: due: 2027-01-01 → 2026-12-30\n"
           "- 2026-12-27 09:00 a: date: 2026-12-30T10:00 → 2026-12-31T10:00, due: 2026-12-30 → 2026-12-31\n"
           "- 2026-12-27 10:00 a: state: todo → doing")
    assert postponed_count(log) == 2
    today = vault._now().date()
    props = {"늦은 일": {"due": (today - timedelta(days=3)).isoformat()}, "오늘 일": {"due": today.isoformat()},
             "진행 일": {"due": (today + timedelta(days=40)).isoformat(), "state": "doing"},
             "먼 일": {"due": (today + timedelta(days=40)).isoformat()}, "언젠가": {}}
    for t, pr in props.items():
        vault.create(full, type="task", title=t, properties=pr, sections={"내용": "x"})
    for _ in range(2):
        vault.postpone_task(full, task="진행 일", days=7)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/schedule"})
    page = c.get("/schedule?view=day").text
    body = page.split('class="daylist"', 1)[1]
    order = [body.index(x) for x in ("기한 지남", "늦은 일", "오늘 기한", "오늘 일", "진행 일", "날짜 없는 할 일 1건")]
    assert order == sorted(order) and "먼 일" not in body and "2번 미룸" in body
    assert 'class="dfilt"' in page and "+ 일정" in page
    # 다른 날에는 그날 일정만
    far = c.get("/schedule", params={"view": "day", "d": (today + timedelta(days=40)).isoformat()}).text
    day = far.split('class="daylist"', 1)[1]
    assert "먼 일" in day and "늦은 일" not in day


def test_push_body_fits_in_one_record():
    from note_server.reminder import Alert, _message

    m = _message(Alert("daily|x", "제목", "가" * 3000))
    assert len(m["body"].encode()) < 2900 and m["body"].endswith("…")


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


def test_postpone_when_overdue(vault, full):
    today = vault._now().date()
    vault.create(full, type="task", title="늦은 일", properties={"due": (today - timedelta(days=3)).isoformat()},
                 sections={"내용": "x"})
    r = vault.postpone_task(full, task="늦은 일", days=1)
    assert r["properties"]["due"] == next_workday(today, vault.rest_days("", today)).isoformat()
    vault.create(full, type="task", title="회의", properties={"date": "2099-01-05T10:00", "end": "2099-01-06"},
                 sections={"내용": "x"})
    r = vault.postpone_task(full, task="회의", days=7)
    assert r["properties"]["date"] == "2099-01-12T10:00" and r["properties"]["end"] == "2099-01-13"


def test_postpone_avoids_days_off_for_work_only(vault, full, monkeypatch, tmp_path):
    monkeypatch.setattr(type(vault), "_now", lambda self: at(2026, 12, 25, 17, 46))  # 금요일(성탄절)
    vault.ensure_areas()
    mk = lambda title, **pr: vault.create(full, type="task", title=title, properties=pr, sections={"내용": "x"})["path"]
    due = lambda path, days: vault.postpone_task(full, task=path, days=days)["properties"]["due"]
    assert due(mk("업무 1주", due="2026-12-23"), 7) == "2026-12-30"  # 누른 날이 아니라 원래 기한에서 일주일
    assert due(mk("업무 1주 신정", due="2026-12-25"), 7) == "2027-01-04"  # 신정(금) → 월요일
    assert due(mk("오래 지난 업무", due="2026-12-08"), 7) == "2026-12-29"  # 지난 날이 되지 않게 같은 요일로 더 넘긴다
    assert due(mk("업무 하루", due="2026-12-31"), 1) == "2027-01-04"
    assert due(mk("업무 평일", due="2026-12-28"), 1) == "2026-12-29"
    assert due(mk("개인", due="2026-12-25", area="개인"), 7) == "2027-01-01"
    # 일부러 주말로 잡은 작업은 다음 주말로
    r = vault.postpone_task(full, task=mk("토요일 작업", date="2026-12-26T22:00"), days=7)
    assert r["properties"]["date"] == "2027-01-02T22:00"
    mk("버튼", due="2026-12-24")
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/schedule"})
    page = c.get("/schedule?view=day").text
    assert '일주일 미룸 <i class="to">12/31(목)</i>' in page and '하루 미룸 <i class="to">12/28(월)</i>' in page
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/schedule", data={"csrf": token, "path": "50-schedule/버튼.md", "action": "later7"})
    assert "버튼: 일주일 미룸 → 12/31(목)" in r.text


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
    to = vault.postpone_day("", due=today - timedelta(days=2), start=None, days=7)
    assert vault.read("늦은 일")["properties"]["due"] == to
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


def test_shared_note_sensitive_alert(vault, full, tmp_path):
    from note_server.core.shares import Shares, resolver

    from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

    r = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    Shares(vault.root).create(resolver(vault), r["path"], r["number"], "me", to="A")
    store = PushStore(tmp_path / "p.db")
    c = cfg(state_path=tmp_path / "r.json", titles=False)
    now = at(2026, 12, 10, 13)
    assert not [k for k in run_once(vault, c, store, "main", now) if k.startswith("share")]
    n = vault.read(r["path"])
    vault.edit_body(full, path=r["path"], base_hash=n["version"], base=n["body"], body=n["body"] + "\n\n담당 010-1234-5678")
    assert [k for k in run_once(vault, c, store, "main", now) if k.startswith("share")]
    [a] = [a for a in store.alerts("main") if a["kind"] == "share"]
    assert a["body"] == "전화번호 1곳. 공개 링크 1개가 열려 있어요." and a["url"] == f"/notes/n/{r['number']}"


def test_reminder_opens_read_only_space_with_inbox_left(vault_dir, tmp_path, monkeypatch):
    """알림 컨테이너는 볼트를 읽기 전용으로 붙인다. 정리 안 한 수집함 노트나 번호 없는 노트가 있어도 알림이 나가야 한다."""
    from contextlib import contextmanager

    from note_server.core.vault import Vault
    from note_server.reminder import loop_spaces

    (vault_dir / "00-inbox").mkdir(exist_ok=True)
    (vault_dir / "00-inbox" / "받은 글.md").write_text("---\ntype: inbox\nstatus: new\n---\n\n## 넣은 글\n\nx\n", encoding="utf-8")
    soon = (datetime.now(TZ) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M")
    (vault_dir / "50-schedule").mkdir(exist_ok=True)
    (vault_dir / "50-schedule" / "점검.md").write_text(f"---\ntype: task\nstate: todo\ndate: '{soon}'\n---\n\n## 내용\n\nx\n",
                                                     encoding="utf-8")

    @contextmanager
    def read_only(self):
        raise OSError(30, "Read-only file system")
        yield

    monkeypatch.setattr(Vault, "_write_lock", read_only)

    class Spaces:
        default = "main"

        def names(self):
            return ["main"]

        def forget_gone(self):
            pass

        def vault(self, name, **kw):
            return Vault(vault_dir, tmp_path / "i.db", **kw)

    class Stop(Exception):
        pass

    def stop(_):
        raise Stop

    monkeypatch.setattr("note_server.reminder._time.sleep", stop)
    c = cfg(state_path=tmp_path / "s.json", push_db=tmp_path / "p.db", daily=(datetime.now(TZ) + timedelta(hours=5)).time())
    with pytest.raises(Stop):
        loop_spaces(Spaces(), c, 60)
    assert [a["body"] for a in PushStore(tmp_path / "p.db").alerts("main")] == ["점검"]


def test_internal_deadline_is_a_deadline():
    only, both = T("취합", internal_due="2026-12-30"), T("보고서", due="2027-01-08", internal_due="2026-12-30")
    body = plan([only, both], at(2026, 12, 30, 8, 31), cfg(), holidays=HOL)[0].body
    assert body == "[업무]\n오늘 기한: 취합\n내부 마감: 보고서 (12/30, 기한 1/8)"
    eve = [a for a in plan([only, both], at(2026, 12, 29, 18, 1), cfg(), holidays=HOL) if a.kind == "due"]
    assert [a.title for a in eve] == ["⏳ 내부 마감 내일까지"] * 2 and len({a.key for a in eve}) == 2
    assert "기한 지남: 취합 (내부 마감 12/30)" in plan([only], at(2026, 12, 31, 8, 31), cfg(), holidays=HOL)[0].body
    # 쉬는 날에 걸리면 마지막 근무일에
    off = T("신정 취합", due="2027-01-08", internal_due="2027-01-01")
    assert "내부 마감: 신정 취합 (1/1, 기한 1/8)" in plan([off], at(2026, 12, 31, 8, 31), cfg(), holidays=HOL)[0].body
