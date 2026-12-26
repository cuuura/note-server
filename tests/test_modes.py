"""노트 화면의 개인·업무 모드와 일정 필터."""

import re
from datetime import date, timedelta
from urllib.parse import quote

import pytest

from note_server.core.spaces import Spaces
from note_server.core.vault import Agent
from note_server.gateway.accounts import Accounts
from note_server.gateway.mcp_app import build
from note_server.gateway.schedule_page import SchedulePage, _until

from .test_spaces import PW, _login, _settings

AI = Agent("claude", "draft")


@pytest.fixture
def web(vault_dir, tmp_path):
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    sp = Spaces(s)
    Accounts(s.auth_db).add_user("me", PW, "full", reviewer=True)
    v = sp.vault(None)
    v.ensure_areas()
    v.create(AI, type="person", title="지민", properties={"area": "개인", "summary": "친구"}, sections={"관계": "친구"}, strict=True)
    v.create(AI, type="talk", title="지민과 통화", sections={"나눈 이야기": "보일러 이야기를 했다."}, strict=True,
             properties={"area": "개인", "summary": "책을 받기로 했다", "people": ["[[지민]]"], "date": "2026-11-02"})
    v.create(AI, type="memo", title="읽을 책", properties={"area": "개인", "summary": "소설 두 권"}, sections={"내용": "소설"}, strict=True)
    v.create(AI, type="term", title="고윳값", properties={"area": "개인", "summary": "배수"}, sections={"뜻": "배수"}, strict=True)
    v.create(AI, type="talk", title="A사 통화", properties={"area": "업무", "summary": "보일러 견적"},
             sections={"나눈 이야기": "보일러 견적을 물었다."}, strict=True)
    today = v._now().date().isoformat()
    v.create(AI, type="task", title="집들이", properties={"area": "개인", "due": today}, sections={"내용": "집들이"})
    v.create(AI, type="task", title="월말 정산", properties={"area": "업무", "due": today}, sections={"내용": "정산"})
    v.create(AI, type="task", title="언젠가 정리", properties={"area": "개인"}, sections={"내용": "정리"})
    return _login(build(s, spaces=sp).streamable_http_app(), "me"), v


def _tree(page: str) -> str:
    return page.split('class="tree', 1)[1].split("</nav>", 1)[0]


def test_notes_are_split_by_mode(web):
    c, _ = web
    work = c.get("/notes").text  # 처음엔 업무
    assert 'data-mode="work"' in work and "A사 통화" in _tree(work) and "지민과 통화" not in work
    mine = c.get("/notes?mode=personal").text
    tree = _tree(mine)
    assert [t for t in re.findall(r'<label for="tv-\w"[^>]*>([^<]+)', tree)] == ["날짜", "종류", "주제", "사람"]
    assert "2026년 11월" in tree and "A사 통화" not in mine
    people = tree.split('class="tp tp-u"', 1)[1]
    assert "<span>지민</span>" in people and "지민과 통화" in people
    assert "다가오는 일정" in mine and "집들이" in mine and "최근 메모" in mine
    # 고른 모드는 다음에 열 때도 그대로다
    assert 'data-mode="personal"' in c.get("/notes").text
    kinds = c.get("/notes/folder?k=" + quote("기록")).text
    assert "지민과 통화" in kinds and "A사 통화" not in kinds


def test_opening_a_note_follows_its_mode(web):
    c, v = web
    def url(title):
        return f"/notes/open?title={quote(title)}"
    page = c.get(url("지민과 통화")).text
    assert 'data-mode="personal"' in page and "함께한 사람" in page
    # 헷갈린 곳이 없는 노트는 업무든 개인이든 바로 쓰인다. 사람이 '확인했어요'를 누를 수는 있다
    for title in ("지민과 통화", "고윳값", "A사 통화"):
        page = c.get(url(title)).text
        assert "AI 보정" not in page and ">초안</span>" not in page and "확인했어요" in page
    assert 'data-mode="work"' in c.get("/notes").text


def test_search_shows_mode_first_and_links_to_other(web):
    c, _ = web
    r = c.get("/notes?mode=personal&q=" + quote("보일러")).text
    main = r.split("<main>", 1)[1]
    assert "지민과 통화" in main and "A사 통화" not in main and "업무에서 1건 더 보기" in main
    items = c.get("/notes/find?q=" + quote("통화")).json()["items"]
    assert items[0]["title"] == "지민과 통화" and items[-1]["kind"].endswith("업무")


def test_schedule_filter_and_undated(web):
    c, _ = web
    both = c.get("/schedule?view=day").text
    assert "집들이" in both and "월말 정산" in both and "날짜 없는 할 일 1건" in both
    mine = c.get("/schedule?view=day&area=" + quote("개인")).text
    assert "집들이" in mine and "월말 정산" not in mine
    board = c.get("/schedule?view=board").text
    assert "언젠가 정리" in board and "날짜 없음" in board


def test_board_period(web):
    c, v = web
    today = v._now().date()
    def add(title, days, state="todo"):
        due = (today + timedelta(days=days)).isoformat()
        path = v.create(AI, type="task", title=title, properties={"area": "업무", "due": due}, sections={"내용": "-"})["path"]
        if state != "todo":
            v.update_task(AI, task=path, state=state)
    add("오래 밀린 일", -500)
    add("스무날 뒤 일", 20)
    add("두 달 뒤 일", 60)
    add("두 달 뒤 보류", 60, "hold")
    add("두 달 뒤 진행", 60, "doing")
    add("예전 기한 완료", -40, "done")
    add("두 해 뒤 일", 800)
    always = {"오래 밀린 일", "두 달 뒤 진행", "예전 기한 완료", "언젠가 정리"}
    month = always | {"스무날 뒤 일"}
    quarter = month | {"두 달 뒤 일", "두 달 뒤 보류"}
    for p, want in (("", month), ("&p=zz", month), ("&p=w1", always), ("&p=m3", quarter), ("&p=all", quarter | {"두 해 뒤 일"})):
        page = c.get("/schedule?view=board" + p).text
        cards = set(re.findall(r'<div class="kcard.*?<a [^>]*>([^<]+)</a>', page, re.S))
        assert cards == want | {"집들이", "월말 정산"}, p
    assert "이후 3건 숨김" in c.get("/schedule?view=board").text
    # 고른 기간은 다른 필터·카드 처리 뒤에도 남는다
    page = c.get("/schedule?view=board&p=m3&area=" + quote("업무")).text
    assert '<input type="hidden" name="p" value="m3">' in page
    assert SchedulePage._back("/schedule?view=board&p=m3") == "/schedule?view=board&p=m3"


def test_board_period_month_end():
    assert _until("m1", date(2027, 1, 31)) == date(2027, 2, 28)
    assert _until("m3", date(2026, 12, 25)) == date(2027, 3, 25)
    assert _until("all", date(2026, 12, 25)) is None


def test_describe_area_from_settings(web):
    c, v = web
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/notes/settings").text)[1]
    c.post("/notes/areas", data={"csrf": csrf, "action": "describe", "area": "개인", "summary": "내 생활", "extras": "장소"})
    n = v.areas().node("개인")
    assert (n.summary, n.extras) == ("내 생활", "장소")
