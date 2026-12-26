import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from note_server.core.errors import NoteError
from note_server.core.repeat import next_title, parse, retitle, rule_ko
from note_server.core.schedule_settings import holiday_map
from note_server.core.vault import Agent
from note_server.gateway.alerts_page import task_action
from note_server.push import PushStore
from note_server.reminder import load_tasks, plan

from .test_reminder import cfg
from .test_review import PW, _client

TZ = ZoneInfo("Asia/Seoul")
AI = Agent("jspark-ai", "draft", via="Claude")
D = date


@pytest.fixture
def clock(vault, monkeypatch):
    now = [datetime(2027, 1, 28, 10, 0, tzinfo=TZ)]
    monkeypatch.setattr(vault, "_now", lambda: now[0])

    def at(*a):
        now[0] = datetime(*a, tzinfo=TZ)

    return at


def props(vault, ref):
    return vault.read(ref)["properties"]


@pytest.mark.parametrize("rule,ko,slot,nxt", [
    ("weekly:thu,mon", "매주 월·목요일", D(2027, 1, 28), D(2027, 2, 1)),
    ("weekly/2:mon", "2주마다 월요일", D(2027, 1, 4), D(2027, 1, 18)),
    ("weekly:mon,tue,wed,thu,fri", "평일마다", D(2027, 1, 29), D(2027, 2, 1)),
    ("monthly:31", "매월 말일", D(2027, 1, 31), D(2027, 2, 28)),
    ("monthly:28", "매월 28일", D(2027, 1, 28), D(2027, 2, 28)),
    ("monthly:4thu", "매월 넷째 목요일", D(2027, 1, 28), D(2027, 2, 25)),
    ("monthly:lastfri?", "매월 마지막 금요일", D(2027, 1, 29), D(2027, 2, 26)),
    ("monthly/3:15", "3개월마다 15일", D(2026, 11, 15), D(2027, 2, 15)),
    ("yearly:02-29", "매년 2월 29일", D(2028, 2, 29), D(2029, 2, 28)),
])
def test_rules(rule, ko, slot, nxt):
    r = parse(rule)
    assert rule_ko(rule) == ko and r.nearest(slot) == slot and r.next_slot(slot) == nxt
    assert parse(str(r)) == r


@pytest.mark.parametrize("bad", ["", "매월", "monthly:0", "monthly:32", "monthly:5thu", "weekly:", "weekly:xx", "after:0d", "after/2:3d",
                                 "yearly:02-30", "monthly/0:3", "daily"])
def test_bad_rules(bad):
    with pytest.raises(ValueError):
        parse(bad)


def test_following_days_off_and_lateness():
    hol = holiday_map("KR", D(2026, 12, 1), D(2027, 12, 31))
    # 쉬는 날이면 앞 근무일(2/28은 일요일), 개인은 그대로
    assert parse("monthly:28").following(D(2027, 1, 28), D(2027, 1, 28), hol, False) == (D(2027, 2, 28), D(2027, 2, 26))
    assert parse("monthly:28").following(D(2027, 1, 28), D(2027, 1, 28), hol, True)[1] == D(2027, 2, 28)
    assert parse("monthly:lastworkday").following(D(2027, 1, 31), D(2027, 1, 29), hol, True)[1] == D(2027, 2, 26)
    # 매월은 늦게 끝내도 건너뛰지 않고, 매주는 지나간 번을 건너뛴다
    assert parse("monthly:4thu").following(D(2027, 1, 28), D(2027, 4, 2), hol, False)[0] == D(2027, 2, 25)
    assert parse("weekly:thu").following(D(2027, 1, 7), D(2027, 1, 22), hol, False)[1] == D(2027, 1, 28)
    # 설 연휴 월요일(2/8)은 앞 금요일로, 일부러 토요일로 정한 것은 그대로
    assert parse("weekly:mon").following(D(2027, 2, 1), D(2027, 2, 1), hol, False)[1] == D(2027, 2, 5)
    assert parse("weekly:sat").following(D(2027, 1, 30), D(2027, 1, 30), hol, False)[1] == D(2027, 2, 6)
    # 끝낸 날부터 세는 규칙은 뒤 근무일로
    assert parse("after:1d").following(D(2027, 1, 1), D(2027, 1, 29), hol, False)[1] == D(2027, 2, 1)


def test_titles():
    m, a, b = parse("monthly:4thu"), (D(2026, 12, 24),) * 2, (D(2027, 1, 28),) * 2
    assert next_title("교통대 12월 점검 결과", m, a, b) == "교통대 1월 점검 결과"
    assert next_title("2026년 12월 점검(11월분)", m, a, b) == "2027년 1월 점검(12월분)"
    assert next_title("3개월 점검 (2026-12-24)", m, a, b) == "3개월 점검"
    assert next_title("12월 24일 회의", m, a, b) == "1월 28일 회의"
    assert next_title("4분기 보고", parse("monthly/3:28"), (D(2026, 10, 28),) * 2, (D(2027, 1, 28),) * 2) == "1분기 보고"
    assert next_title("2027년 연말정산", parse("yearly:01-20"), (D(2027, 1, 20),) * 2, (D(2028, 1, 20),) * 2) == "2028년 연말정산"
    assert next_title("1월 주간 회의", parse("weekly:mon"), a, b) == "1월 주간 회의"
    assert retitle("12월 보고서. 11월에 바뀐 양식을 쓴다", m, a, b, same_month=True) == "1월 보고서. 11월에 바뀐 양식을 쓴다"


def test_done_makes_next_and_undo_takes_it_back(vault, full, clock):
    r = vault.create(AI, type="task", title="1월 보고서 제출", strict=True, sections={"내용": "1월 보고서를 낸다."},
                     properties={"due": "2027-01-28", "internal_due": "2027-01-26", "owner": "나", "priority": "high",
                                 "repeat": "Monthly:4thu", "estimated": True})
    p = props(vault, r["path"])
    assert p["repeat"] == "monthly:4thu?" and str(p["repeat_day"]) == "2027-01-28"
    out = vault.update_task(full, task=r["path"], state="done")
    n = out["next"]
    assert (n["title"], n["due"], n["estimated"]) == ("2월 보고서 제출", "2027-02-25", True)
    nxt = vault.read(n["path"])
    q = nxt["properties"]
    assert (q["state"], q["priority"], q["owner"], q["due_basis"]) == ("todo", "high", "나", "rule")
    assert str(q["internal_due"]) == "2027-02-23" and "completed" not in q and "2월 보고서를 낸다" in nxt["body"]
    assert q["related"] == ["[[1월 보고서 제출]] 바로 앞 회차"] and props(vault, r["path"])["repeat_next"] == n["number"]
    # 다시 '끝남'을 눌러도 하나만
    assert "next" not in vault.update_task(full, task=r["path"], state="done")
    # 되돌리면 손대지 않은 다음 회차는 휴지통으로, 다시 끝내면 다시 만든다
    back = vault.update_task(full, task=r["path"], state="todo")
    assert back["next_removed"] == n["path"] and "repeat_next" not in props(vault, r["path"])
    with pytest.raises(NoteError):
        vault.read(n["path"])
    n = vault.update_task(full, task=r["path"], state="done")["next"]
    # 다음 회차를 고쳤으면 남기고, 또 만들지도 않는다
    clock(2027, 1, 29, 9)
    vault.update_task(full, task=n["path"], due="2027-02-24")
    assert "estimated" not in props(vault, n["path"])  # 사람이 날짜를 고쳤으면 확인한 것
    assert "next_removed" not in vault.update_task(full, task=r["path"], state="doing")
    assert "next" not in vault.update_task(full, task=r["path"], state="done")
    # 이번만 옮긴 날짜는 다음 회차에 영향을 주지 않는다
    clock(2027, 3, 4, 9)
    vault.update_task(full, task=n["path"], due="2027-03-03")
    assert vault.update_task(full, task=n["path"], state="done")["next"]["due"] == "2027-03-25"


def test_same_title_times_and_end_of_repeat(vault, full, clock):
    r = vault.create(full, type="task", title="주간 회의", sections={"내용": "-"},
                     properties={"date": "2027-01-28T14:00", "repeat": "weekly:thu"})
    a = vault.update_task(full, task=r["path"], state="done")["next"]
    assert a["title"] == "주간 회의 (2027-02-04)" and "estimated" not in a
    assert props(vault, a["path"])["date"] == "2027-02-04T14:00"
    clock(2027, 2, 4, 15)
    b = vault.update_task(full, task=a["path"], state="done")["next"]
    assert b["title"] == "주간 회의 (2027-02-11)"
    vault.update_task(full, task=b["path"], extra={"repeat": ""})
    assert "repeat_day" not in props(vault, b["path"])
    assert "next" not in vault.update_task(full, task=b["path"], state="done")


def test_rule_change_bad_rule_and_existing_next(vault, full, clock):
    r = vault.create(full, type="task", title="1월 점검", sections={"내용": "-"}, properties={"due": "2027-01-28"})
    with pytest.raises(NoteError) as e:
        vault.update_task(full, task=r["path"], extra={"repeat": "매월 넷째 목요일"})
    assert "monthly:4thu" in e.value.fix
    vault.update_task(full, task=r["path"], extra={"repeat": "monthly:4thu"})
    assert "반복 규칙" not in vault.read(r["path"])["body"] and "매월 넷째 목요일" in vault.read(r["path"])["body"]
    # 이미 등록해 둔 2월 일정이 있으면 그것에 이어 준다(날짜는 그대로)
    pre = vault.create(full, type="task", title="2월 점검", sections={"내용": "-"}, properties={"due": "2027-02-24"})
    n = vault.update_task(full, task=r["path"], state="done")["next"]
    assert n["existing"] and n["number"] == pre["number"]
    p = props(vault, pre["path"])
    assert p["repeat"] == "monthly:4thu" and str(p["due"]) == "2027-02-24" and str(p["repeat_day"]) == "2027-02-25"
    with pytest.raises(NoteError):
        vault.create(full, type="task", title="날짜 없음", sections={"내용": "-"}, properties={"repeat": "monthly:3"})


def test_confirm_morning_and_page(vault, full, clock, tmp_path):
    r = vault.create(full, type="task", title="1월 보고서", sections={"내용": "-"},
                     properties={"due": "2027-01-28", "repeat": "monthly:4thu", "estimated": True})
    hol = holiday_map("KR", D(2027, 1, 1), D(2027, 2, 28))
    body = lambda d: next((a.body for a in plan(load_tasks(vault), datetime(2027, 1, d, 8, 31, tzinfo=TZ), cfg(), 0, hol)  # noqa: E731
                           if a.kind == "daily"), "")
    assert "날짜 확인: 1월 보고서 (추정 1/28 목요일)" in body(21)
    assert not body(20) and not body(22)  # 한 번만 알린다
    clock(2027, 1, 22, 9)
    with _client(vault, tmp_path) as c:
        c.post("/review/login", data={"username": "me", "password": PW, "next": "/schedule"})
        url = "/schedule?view=day&d=2027-01-22"
        page = c.get(url).text.split('class="daylist"', 1)[1]
        assert "<h3>날짜 확인</h3>" in page and "추정 1/28(목) · 매월 넷째 목요일" in page and ">맞음</button>" in page
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        act = lambda a: c.post("/schedule", data={"csrf": csrf, "path": r["path"], "action": a, "back": url}).text  # noqa: E731
        assert "날짜 확인" in act("confirm") and "estimated" not in props(vault, r["path"])
        assert ">맞음</button>" not in c.get(url).text
        assert "완료. 다음 회차를 만들었어요: 2월 보고서 · 추정 2/25(목)" in act("done")
        assert "다음 회차는 휴지통으로 옮겼어요" in act("todo")
        edit = c.get("/schedule/edit", params={"path": r["path"]}).text
        assert "반복 끝내기" in edit and "매월 넷째 목요일" in edit
        note = c.get(f"/notes/n/{r['number']}").text
        assert "매월 넷째 목요일" in note and "repeat_day" not in note
    # 알림의 완료 버튼도 다음 회차를 만든다
    assert task_action(vault, PushStore(tmp_path / "p.db"), "main", "me", r["path"], "done") == "1월 보고서: 완료. 다음 회차 2월 보고서"
