from datetime import date, timedelta

import pytest
import yaml

from note_server.core.errors import Problems
from note_server.core.schedule import parse_action_items, resolve_range, task_span
from note_server.linter.bases import BASES


def codes(exc: Problems) -> set[str]:
    return {e.code for e in exc.items}


def test_task_create_defaults_and_customer_from_project(vault, full):
    r = vault.create(full, type="task", title="A사 정기 점검",
                     properties={"date": "2026-12-10", "project": "[[A사 차세대 시스템 구축]]"},
                     sections={"내용": "월간 점검"})
    assert r["path"] == "50-schedule/A사 정기 점검.md"
    assert r["filled_by_server"]["state"] == "todo"
    props = vault.read("A사 정기 점검")["properties"]
    assert props["customer"] == "[[A사]]"
    assert props["date"] == date(2026, 12, 10)  # 따옴표 없는 YAML 날짜로 저장


def test_task_dates_are_optional_but_checked(vault, full):
    with pytest.raises(Problems) as e:
        vault.create(full, type="task", title="잘못된 상태", properties={"state": "later"}, sections={"내용": "x"})
    assert codes(e.value) == {"bad_property"}
    vault.create(full, type="task", title="날짜 없는 일", sections={"내용": "x"})
    s = vault.schedule(range="today")
    assert [x["title"] for x in s["undated"]] == ["날짜 없는 일"] and s["items"] == []
    vault.update_task(full, task="날짜 없는 일", state="done")
    assert "undated" not in vault.schedule(range="today")
    with pytest.raises(Problems) as e:
        vault.create(full, type="task", title="잘못된 날짜", properties={"date": "2026-13-01"}, sections={"내용": "x"})
    assert "bad_date" in codes(e.value)
    with pytest.raises(Problems) as e:
        vault.create(full, type="task", title="거꾸로", properties={"date": "2026-12-10", "end": "2026-12-09"},
                     sections={"내용": "x"})
    assert "bad_date" in codes(e.value)


def test_same_task_title_gets_date_suffix(vault, full):
    vault.create(full, type="task", title="A사 정기 점검", properties={"date": "2026-11-10"}, sections={"내용": "x"})
    r = vault.create(full, type="task", title="A사 정기 점검", properties={"date": "2026-12-10"}, sections={"내용": "x"})
    assert r["path"] == "50-schedule/A사 정기 점검 (2026-12-10).md"


def test_time_is_kept(vault, full):
    vault.create(full, type="task", title="A사 회의", properties={"date": "2026-12-10 14:00"}, sections={"내용": "x"})
    assert vault.read("A사 회의")["properties"]["date"] == "2026-12-10T14:00"


def test_parse_action_items():
    text = "\n".join([
        "- [ ] 백업 정책 정리 (담당: 김철수, 기한: 2026-12-15)",
        "- 패치 일정 공유 @이영희 12/20까지",
        "- [ ] 방화벽 신청 (담당: 박민수·최지우, 기한: 1월 5일)",
        "- 담당 없는 일 (기한: 2026-12-20)",
        "- [ ] 이미 만든 일 (담당: 김철수, 기한: 2026-12-15) → [[이미 만든 일]]",
        "그냥 문장 담당: 누구 기한: 2026-12-01",
    ])
    items = parse_action_items(text, date(2026, 12, 9))
    assert [(i.line_no, i.text, i.owner, i.due) for i in items] == [
        (0, "백업 정책 정리", "김철수", date(2026, 12, 15)),
        (1, "패치 일정 공유", "이영희", date(2026, 12, 20)),
        (2, "방화벽 신청", "박민수·최지우", date(2027, 1, 5)),
    ]


def test_meeting_action_items_become_tasks(vault, full):
    r = vault.create(full, type="meeting", title="A사 주간 회의", properties={
        "date": "2026-12-09", "source": "회의 메모", "project": "[[A사 차세대 시스템 구축]]",
    }, sections={
        "참석자": "김철수, 이영희", "논의 요약": "점검 일정", "결정 사항": "월간 점검 유지",
        "할 일": "- [ ] 백업 정책 정리 (담당: 김철수, 기한: 2026-12-15)\n- [ ] 다음 회의 준비",
    })
    assert r["tasks"]["created"] == ["50-schedule/백업 정책 정리.md"]
    task = vault.read("백업 정책 정리")["properties"]
    assert task["due"] == date(2026, 12, 15)
    assert task["owner"] == "김철수"
    assert task["source"] == "[[2026-12-09 A사 주간 회의]]"
    assert task["customer"] == "[[A사]]"
    m = vault.read("2026-12-09 A사 주간 회의")
    assert "- [ ] 백업 정책 정리 (담당: 김철수, 기한: 2026-12-15) → [[백업 정책 정리]]" in m["body"]
    assert m["version"] == r["version"]

    # 할 일을 덧붙이면 새 줄만 일정이 된다
    r2 = vault.append_section(full, path=m["path"], base_hash=m["version"], section="할 일",
                              content="- [ ] 점검표 갱신 (담당: 이영희, 기한: 12/18)")
    assert r2["tasks"]["created"] == ["50-schedule/점검표 갱신.md"]

    # 끝내면 회의록 체크박스도 맞춘다
    u = vault.update_task(full, task="백업 정책 정리", state="done")
    assert u["meeting_updated"] == m["path"]
    assert "- [x] 백업 정책 정리" in vault.read(m["path"])["body"]


def test_update_task_by_other_drafter_and_log(vault, full, drafter):
    vault.create(full, type="task", title="A사 점검", properties={"date": "2026-12-10"}, sections={"내용": "x"})
    r = vault.update_task(drafter, task="A사 점검", state="done", memo="정상 종료")
    assert r["properties"]["state"] == "done"
    n = vault.read("A사 점검")
    assert "진행 기록" in n["sections"]
    assert "state: todo → done; 정상 종료" in n["body"]
    r = vault.update_task(drafter, task="A사 점검", date="2026-12-12", end="2026-12-13")
    assert r["properties"]["date"] == "2026-12-12" and r["properties"]["end"] == "2026-12-13"


def test_update_task_rejects_non_task(vault, full):
    from note_server.core.errors import NoteError

    with pytest.raises(NoteError) as e:
        vault.update_task(full, task="A사 차세대 시스템 구축", state="done")
    assert e.value.code == "not_task"


def test_schedule_ranges(vault, full):
    today = vault._now().date()
    mk = lambda t, **p: vault.create(full, type="task", title=t, properties=p, sections={"내용": "x"})  # noqa: E731
    mk("오늘 일", date=today.isoformat())
    mk("내일 일", due=(today + timedelta(days=1)).isoformat())
    mk("긴 작업", date=(today - timedelta(days=3)).isoformat(), end=(today + timedelta(days=2)).isoformat())
    mk("늦은 일", due=(today - timedelta(days=2)).isoformat())
    mk("끝난 일", date=today.isoformat(), state="done")

    r = vault.schedule(range="today")
    assert [i["title"] for i in r["items"]] == ["긴 작업", "오늘 일"]
    assert r["today"] == today.isoformat()
    assert [i["title"] for i in r["overdue"]] == ["늦은 일"]
    r = vault.schedule(range="today", include_done=True)
    assert "끝난 일" in [i["title"] for i in r["items"]]
    r = vault.schedule(range="overdue")
    assert [i["title"] for i in r["items"]] == ["늦은 일"]
    r = vault.schedule(start=(today + timedelta(days=1)).isoformat())
    assert [i["title"] for i in r["items"]] == ["긴 작업", "내일 일"]
    assert vault.schedule(range="today", query="긴")["count"] == 1


def test_resolve_range_and_span():
    wed = date(2026, 12, 9)
    assert resolve_range("this_week", wed) == (date(2026, 12, 7), date(2026, 12, 13))
    assert resolve_range("next_month", wed) == (date(2027, 1, 1), date(2027, 1, 31))
    assert task_span({"date": "2026-12-01", "due": "2026-12-05"}) == (date(2026, 12, 1), date(2026, 12, 5))


def test_schedule_base_is_valid_yaml():
    d = yaml.safe_load(BASES["일정.base"])
    assert {v["type"] for v in d["views"]} == {"table", "kanban", "calendar"}


def test_tasks_are_not_in_review_queue(vault, full):
    vault.create(full, type="task", title="A사 점검", properties={"date": "2026-12-10"}, sections={"내용": "x"})
    assert "A사 점검" not in [d["title"] for d in vault.drafts()]


def test_update_task_link_fields_progress_line(vault, full):
    """영역·프로젝트·관련 노트를 바꿔도 진행 기록에 링크를 다시 쓰지 않아 저장이 막히지 않는다."""
    me = full
    vault.ensure_areas()
    vault.create(me, type="task", title="링크 바꾸기", properties={"due": "2026-12-30"}, sections={"내용": "x"})
    vault.update_task(me, task="링크 바꾸기", extra={"area": "개인"})
    vault.update_task(me, task="링크 바꾸기", extra={"area": "", "project": "A사 차세대 시스템 구축"})
    vault.update_task(me, task="링크 바꾸기", extra={"related": ["데이터베이스"]})
    n = vault.read("링크 바꾸기")
    assert n["properties"]["project"] == "[[A사 차세대 시스템 구축]]"
    assert n["properties"]["related"] == ["[[데이터베이스]]"]
    log = n["body"].split("## 진행 기록", 1)[1]
    assert "[[" not in log and "area: 업무 → 개인" in log and "related: None → 데이터베이스" in log



def test_ai_changes_verified_task_area(vault, full, drafter):
    """검증된 일정도 AI가 영역을 승인 없이 바로 바꾼다(2026-12-21 사용자 결정)."""
    vault.ensure_areas()
    r = vault.create(full, type="task", title="검증 일정", properties={"due": "2026-12-30"}, sections={"내용": "x"})
    vault.review("me", path=r["path"], base_hash=vault.read(r["path"])["version"], action="approve")
    assert vault.read(r["path"])["properties"]["status"] == "verified"
    assert vault.update_task(drafter, task=r["path"], extra={"area": "개인"})["ok"]
    assert vault.read(r["path"])["properties"]["area"] == "[[개인]]"
