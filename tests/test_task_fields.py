import re

import pytest

from note_server.core.errors import NoteError, Problems
from note_server.core.schedule_settings import holidays_between

from .test_review import PW, _client


@pytest.fixture(autouse=True)
def _old_categories(vault):
    """이 파일의 시험은 예전 기본 구분(업무·회의·개인)을 쓴다. 새 기본값은 회의·작업·마감."""
    vault.sched.set_categories([{"name": "업무", "color": "#2f5d50"}, {"name": "회의", "color": "#6f8fb8"},
                                {"name": "개인", "color": "#c9a56a"}])
    vault.area_settings.set(version=vault.AREAS_VERSION)  # 영역 첫 정리(구분 '업무'·'개인'을 영역으로 옮김)는 건너뛴다


def test_holidays_kr_and_other_country():
    from datetime import date

    kr = {h["date"]: h["name"] for h in holidays_between("KR", date(2026, 2, 1), date(2026, 3, 5))}
    assert kr["2026-02-17"] == "설날" and "대체" in kr["2026-03-02"]
    us = {h["date"] for h in holidays_between("US", date(2026, 7, 1), date(2026, 7, 31))}
    assert "2026-07-03" in us or "2026-07-04" in us
    assert holidays_between("", date(2026, 1, 1), date(2026, 12, 31)) == []


def test_task_new_fields_number_and_completed(vault, full):
    r = vault.create(full, type="task", title="A사 견적서 보내기", properties={
        "due": "2026-12-18", "priority": "high", "category": "업무", "internal_due": "2026-12-17",
        "condition": "결재 후", "done_check": "회신 확인", "due_basis": "source", "estimated": True,
        "links": ["https://example.com/a", "[요청 메일](https://mail.example.com/x)"],
        "related": ["[[A사 차세대 시스템 구축]]"], "project": "[[A사 차세대 시스템 구축]]",
    }, sections={"내용": "x"})
    first = r["filled_by_server"]["number"]  # 예시 볼트의 노트가 먼저 번호를 받는다
    assert first > 1
    r2 = vault.create(full, type="task", title="둘째 일", properties={"due": "2026-12-19"}, sections={"내용": "x"})
    assert r2["filled_by_server"]["number"] == first + 1
    n = vault.read("A사 견적서 보내기")["properties"]
    assert n["priority"] == "high" and n["customer"] == "[[A사]]" and n["number"] == first
    # 없는 구분, 잘못된 링크·중요도
    with pytest.raises(Problems) as e:
        vault.create(full, type="task", title="셋째 일", properties={
            "due": "2026-12-19", "category": "없는구분", "links": ["ftp://x"], "priority": "top"},
            sections={"내용": "x"})
    codes = {p.code for p in e.value.items}
    assert {"unknown_category", "bad_property"} <= codes
    assert vault.create(full, type="task", title="넷째 일", properties={"due": "2026-12-19"},
                        sections={"내용": "x"})["filled_by_server"]["number"] == first + 2  # 실패한 것은 번호를 안 씀
    # 완료 시각
    vault.update_task(full, task="둘째 일", state="done")
    assert vault.read("둘째 일")["properties"].get("completed")
    vault.update_task(full, task="둘째 일", state="todo")
    p = vault.read("둘째 일")
    assert "completed" not in p["properties"] and "done → todo" in p["body"]
    # 목록 필터·필드·공휴일
    out = vault.schedule(start="2026-12-14", end="2026-12-31", category="업무")
    assert [i["title"] for i in out["items"]] == ["A사 견적서 보내기"]
    it = out["items"][0]
    assert it["priority"] == "high" and it["number"] == first and it["estimated"] is True
    assert {"date": "2026-12-25", "name": "기독탄신일"} in out["holidays"]
    # 편집 충돌
    with pytest.raises(NoteError) as c:
        vault.update_task(full, task="둘째 일", extra={"priority": "low"}, base_hash="old")
    assert c.value.code == "conflict"


def test_set_categories_rename_and_in_use(vault, full):
    vault.create(full, type="task", title="회의 준비", properties={"due": "2099-01-05", "category": "회의"},
                 sections={"내용": "x"})
    with pytest.raises(NoteError) as e:
        vault.set_categories(full, [{"name": "업무"}], {})
    assert e.value.code == "category_in_use"
    r = vault.set_categories(full, [{"name": "업무", "color": "#112233"}, {"name": "미팅"}], {"회의": "미팅"})
    assert r["renamed_tasks"] == 1 and vault.read("회의 준비")["properties"]["category"] == "미팅"
    assert vault.sched.color_of("업무") == "#112233"


def test_edit_and_settings_pages(vault, full, tmp_path):
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/schedule"})
    page = c.get("/schedule/edit", params={"d": "2026-12-21"}).text
    assert "새 일정" in page and 'value="2026-12-21"' in page and "A사 차세대 시스템 구축" in page  # 프로젝트 목록
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/schedule/edit", data={
        "csrf": csrf, "path": "", "version": "", "back": "/schedule?view=day&d=2026-12-21",
        "title": "B사 점검", "state": "todo", "priority": "urgent", "category": "업무", "due_d": "2026-12-21",
        "due_t": "15:00", "project": "A사 차세대 시스템 구축", "related_add": "데이터베이스",
        "links": "https://example.com", "estimated": "true", "details": "정기 점검"})
    m = re.search(r"B사 점검: 추가\(#(\d+)\)", r.text)
    assert m
    no = f"#{m.group(1)}"
    n = vault.read("B사 점검")
    pr = n["properties"]
    assert pr["due"] == "2026-12-21T15:00" and pr["priority"] == "urgent" and pr["related"] == ["[[데이터베이스]]"]
    assert pr["customer"] == "[[A사]]" and pr["estimated"] is True
    # 편집: 버전이 맞으면 저장, 다르면 충돌
    page = c.get("/schedule/edit", params={"path": n["path"]}).text
    ver = re.search(r'name="version" value="([^"]+)"', page).group(1)
    base = {"csrf": csrf, "path": n["path"], "back": "/schedule", "state": "doing", "priority": "urgent",
            "category": "개인", "due_d": "2026-12-22", "due_t": "", "project": "A사 차세대 시스템 구축",
            "customer": "A사", "related": "데이터베이스", "links": ""}
    r = c.post("/schedule/edit", data={**base, "version": ver})
    assert "B사 점검: 저장" in r.text
    pr = vault.read("B사 점검")["properties"]
    assert pr["state"] == "doing" and pr["category"] == "개인" and "links" not in pr and str(pr["due"]) == "2026-12-22"
    r = c.post("/schedule/edit", data={**base, "version": ver, "state": "hold"})
    assert "바뀌었습니다" in r.text
    # 화면: 구분 칩·번호·공휴일
    month = c.get("/schedule", params={"view": "month", "d": "2026-12-01"}).text
    assert "기독탄신일" in month and "B사 점검" in month
    day = c.get("/schedule", params={"view": "day", "d": "2026-12-22", "cat": "개인"}).text
    assert no in day and "개인" in day
    assert "B사 점검" not in c.get("/schedule", params={"view": "day", "d": "2026-12-22", "cat": "업무"}).text
    # 설정: 나라 바꾸기, 구분 이름 바꾸기
    s = c.get("/schedule/settings").text
    assert "대한민국" in s
    c.post("/schedule/settings", data={"csrf": csrf, "action": "country", "country": "JP"})
    assert vault.sched.country == "JP"
    assert "기독탄신일" not in c.get("/schedule", params={"view": "month", "d": "2026-12-01"}).text
    r = c.post("/schedule/settings", data={
        "csrf": csrf, "action": "categories", "old": ["업무", "회의", "개인", ""],
        "name": ["업무", "회의", "사적", "점검"], "color": ["#2f5d50", "#6f8fb8", "#c9a56a", "#aa3300"]})
    assert "일정 1건 이름 변경" in r.text
    assert [x["name"] for x in vault.sched.categories()] == ["업무", "회의", "사적", "점검"]
    assert vault.read("B사 점검")["properties"]["category"] == "사적"


def test_note_view_task_has_edit_and_korean_values(vault, full, tmp_path):
    r = vault.create(full, type="task", title="C사 점검", properties={"due": "2026-12-18", "state": "doing",
                                                                   "priority": "high"}, sections={"내용": "x"})
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/notes"})
    page = c.get("/notes/view", params={"path": r["path"]}).text
    assert "일정 편집" in page and "/schedule/edit?n=" in page
    assert "진행 중" in page and "중요" in page and f"#{r['number']}" in page


def test_project_picker_filter_data_and_group_setting(vault, full, tmp_path):
    import json

    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/schedule"})
    page = c.get("/schedule/edit").text
    data = json.loads(re.search(r'<script type="application/json" id="proj-data">(.*?)</script>', page).group(1))
    assert data["group"] is False  # 기본은 꺼짐
    assert {"t": "A사 차세대 시스템 구축", "c": ["A사"]} in data["items"]
    assert 'data-combo="proj-data"' in page and 'list="dl-proj"' not in page
    s = c.get("/notes/settings").text
    assert "고객사별로 묶어 보기" in s and 'name="by_customer" value="1">' in s
    csrf = re.search(r'name="csrf" value="([^"]+)"', s).group(1)
    c.post("/schedule/settings", data={"csrf": csrf, "action": "project_view", "by_customer": "1"})
    assert vault.sched.project_by_customer is True
    page = c.get("/schedule/edit").text
    assert '"group": true' in page
    c.post("/schedule/settings", data={"csrf": csrf, "action": "project_view"})
    assert vault.sched.project_by_customer is False


def test_save_returns_to_last_view(vault, full, tmp_path):
    """저장하면 월간이 아니라 직전에 보던 보기·날짜·필터로 돌아간다."""
    import html
    from urllib.parse import parse_qs, urlsplit

    vault.create(full, type="task", title="주간 점검", properties={
        "due": "2027-03-10", "category": "업무", "project": "[[A사 차세대 시스템 구축]]"}, sections={"내용": "x"})
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/schedule"})

    def field(page: str, name: str) -> str:
        return html.unescape(re.search(rf'name="{name}" value="([^"]*)"', page).group(1))

    def qs(url: str) -> dict:
        return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items() if k != "ok"}

    def save(page: str, **kw) -> dict:
        data = {k: field(page, k) for k in ("csrf", "path", "version", "back")}
        r = c.post("/schedule/edit", data={**data, "state": "doing", "due_d": "2027-03-11", **kw},
                   follow_redirects=False)
        assert r.status_code == 303, r.text
        return qs(r.headers["location"])

    # 주간 보기 → 노트 화면 → '일정 편집'(돌아갈 주소가 없는 링크) → 저장
    seen = {"view": "week", "d": "2027-03-10", "cat": "업무", "cust": "A사"}
    week = c.get("/schedule", params=seen).text
    note = c.get(re.search(r'class="wcard[^"]*" href="([^"]+)"', week).group(1)).text
    edit = html.unescape(re.search(r'href="(/schedule/edit\?[^"]+)">일정 편집', note).group(1))
    assert save(c.get(edit).text) == seen
    # 달력의 '+ 일정'도 보던 보기로 (예전에는 일간으로 갔다)
    seen = {"view": "month", "d": "2027-03-10"}
    month = c.get("/schedule", params=seen).text
    add = html.unescape(re.search(r'href="(/schedule/edit\?[^"]+)">\+ 일정', month).group(1))
    assert save(c.get(add).text, title="새로 넣은 일") == seen
    # 버튼 처리에 실패해도 보던 화면을 그대로 그린다
    r = c.post("/schedule", data={"csrf": field(month, "csrf"), "path": "없는.md", "action": "done",
                                  "back": "/schedule?view=day&d=2027-03-10"})
    assert "flash err" in r.text and "3월 10일 (수)" in r.text


def test_late_box_action_returns_page_without_that_card(vault, full, tmp_path):
    """'기한 지남' 상자는 버튼 응답으로 받은 일정 화면을 그대로 바꿔 끼운다. 응답에 누른 카드만 빠진 상자가 있어야 한다."""
    from .test_note_urls import _login

    paths = [vault.create(full, type="task", title=t, properties={"due": "2020-01-02"}, sections={"내용": "x"})["path"]
             for t in ("지난 점검", "지난 보고")]
    c = _login(vault, tmp_path)
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/schedule?view=month").text).group(1)
    page = c.post("/schedule", data={"csrf": csrf, "path": paths[0], "action": "later7", "back": "/schedule?view=month"}).text
    box = re.search(r'<details class="lateblk".*?</details>', page, re.S).group(0)
    assert '<div class="sched ' in page and "기한 지남 1건" in box
    assert "지난 보고" in box and "지난 점검" not in box
    js = c.get("/notes/viewer.js").text
    assert ".lateblk form.acts" in js
