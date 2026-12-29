"""노트 첫 화면: 보기(종류별·한 목록·고객사별)와 필터(기간·종류·고객사·끝난 일)."""

import re
from datetime import date, timedelta
from urllib.parse import quote

import pytest
from starlette.datastructures import QueryParams

from note_server.core.spaces import Spaces
from note_server.gateway.accounts import Accounts
from note_server.gateway.home_list import Filter, due_text, short_title
from note_server.gateway.mcp_app import build

from .test_spaces import PW, _login, _settings

TODAY = date(2026, 12, 29)


def _put(root, folder, title, **props):
    (root / folder).mkdir(parents=True, exist_ok=True)
    head = "".join(f"{k}: '{v}'\n" for k, v in props.items())
    (root / folder / f"{title}.md").write_text(f"---\n{head}---\n\n본문\n", encoding="utf-8")


@pytest.fixture
def web(vault_dir, tmp_path):
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    sp = Spaces(s)
    Accounts(s.auth_db).add_user("me", PW, "full", reviewer=True)
    v = sp.vault(None)
    now = v._now().date()
    old = (now - timedelta(days=60)).isoformat()
    a = {"customer": "[[A사]]"}
    _put(vault_dir, "50-schedule", "A사 서버 점검", type="task", state="doing", due=now.isoformat(), updated=now.isoformat(), **a)
    _put(vault_dir, "50-schedule", "A사 지난 배포", type="task", state="done", due=old, updated=old, completed=old, **a)
    _put(vault_dir, "40-logs", f"{old} A사 착수 회의", type="meeting", date=old, updated=now.isoformat(), project="[[A사 차세대 시스템 구축]]")
    _put(vault_dir, "10-notes", "A사 접속 장애", type="troubleshooting", updated=old, status="verified", **a)
    _put(vault_dir, "10-notes", "공통 절차 <b>", type="howto", updated=now.isoformat(), status="verified")
    _put(vault_dir, "15-concepts", "김철수", type="person", updated=now.isoformat(), status="verified")
    v.index.sync()
    return _login(build(s, spaces=sp).streamable_http_app(), "me"), now, old, v


def _main(page: str) -> str:
    return page.split("<main>", 1)[1].split("</main>", 1)[0]


def _titles(page: str) -> list[str]:
    return re.findall(r'<span class="nt">([^<]+)</span>', _main(page))


def _secs(page: str) -> list[str]:
    return re.findall(r"<h2>(?:<i.*?</i>)?<b>([^<]+)</b>", _main(page))


def test_three_views_and_memory(web):
    c, *_ = web
    page = c.get("/notes").text  # 처음엔 종류별
    assert _secs(page) == ["하는 일", "최근 기록", "최근 지식", "대상"]
    assert "서버 점검" in _titles(page) and "지난 배포" not in _titles(page) and "끝난 일 1건" in page
    assert "김철수" in _main(page) and "김철수" not in _titles(page)  # 사람은 대상 칸에 이름만
    assert "검증됨" not in _main(page) and "공통 절차 &lt;b&gt;" in page and "공통 절차 <b>" not in page
    flat = c.get("/notes?v=list").text
    assert _secs(flat) == [] and {"서버 점검", "지난 배포", "김철수"} <= set(_titles(flat)) and 'class="nr dn"' in flat
    assert _secs(c.get("/notes").text) == []  # 고른 보기를 기억한다
    group = c.get("/notes?v=group").text
    assert _secs(group) == ["A사", "고객사 없음"]
    # 하는 일 → 나머지 → 끝난 일. 고객사가 빈 회의는 프로젝트의 고객사를 따른다
    assert _titles(group)[:4] == ["서버 점검", "착수 회의", "접속 장애", "지난 배포"]
    assert _secs(c.get("/notes?v=zz").text) == ["A사", "고객사 없음"]


def test_filters(web):
    c, now, old, _ = web
    def got(q):
        return set(_titles(c.get("/notes?v=list&" + q).text))
    assert got("p=d7") == {"서버 점검", "착수 회의", "공통 절차 &lt;b&gt;", "김철수"}  # 고친 날 기준
    assert got(f"p=custom&a={old}&b={old}&by=date") >= {"지난 배포", "착수 회의"}  # 적힌 날 기준
    assert "서버 점검" not in got(f"p=custom&a={old}&b={old}&by=date")
    assert got(f"p=custom&b={old}") >= {"지난 배포", "접속 장애"} and "서버 점검" not in got(f"p=custom&b={old}")
    assert "지난 배포" not in got("hd=1") and "서버 점검" in got("hd=1")
    assert got("c=" + quote("a사") + "&k=" + quote("지식")) == {"접속 장애"}
    assert "공통 절차 &lt;b&gt;" in got("c=-") and "접속 장애" not in got("c=-")
    page = c.get("/notes?v=list&p=d7&c=" + quote("없는 곳")).text
    assert "조건에 맞는 노트가 없어요" in page and "필터 지우기" in page
    # 보기를 바꿔도 필터는 남는다
    assert "v=group&amp;c=A%EC%82%AC&amp;p=d7" in c.get("/notes?v=list&p=d7&c=" + quote("A사")).text
    done = c.get("/notes?v=kind&k=" + quote("할 일·일정")).text
    assert _secs(done) == ["하는 일", "끝난 일"] and 'id=done' in done


def test_list_shows_more(web, vault_dir):
    c, now, _, v = web
    for i in range(40):
        _put(vault_dir, "10-notes", f"절차 {i:02d}", type="howto", updated=now.isoformat())
    v.index.sync()
    page = c.get("/notes?v=list").text
    assert len(_titles(page)) == 30 and "건 더 보기" in page and "n=80" in page
    assert len(_titles(c.get("/notes?v=list&n=80").text)) > 40


def test_tree_marks_kind_and_done(web):
    c, *_ = web
    tree = c.get("/notes").text.split('class="tree', 1)[1].split("</nav>", 1)[0]
    cust = tree.split('class="tp tp-c"', 1)[1].split('class="tp tp-p"', 1)[0]
    assert '<span class="tt">접속 장애</span>' in cust and 'title="A사 접속 장애"' in cust
    assert re.search(r'<a class="dn"[^>]*><i class="ki k1 sm".*?지난 배포', cust)


def test_period_span():
    def span(**q):
        return Filter.read(QueryParams(q), None).span(TODAY)
    assert span(p="d7") == (date(2026, 12, 23), TODAY) and span(p="today") == (TODAY, TODAY)
    assert span(p="month") == (date(2026, 12, 1), date(2026, 12, 31))
    assert span(p="last") == (date(2026, 11, 1), date(2026, 11, 30))
    assert span(p="custom", a="2026-12-20", b="2026-12-10") == (date(2026, 12, 10), date(2026, 12, 20))
    assert span(p="custom", a="2026-12-20") == (date(2026, 12, 20), date.max)
    assert span(p="custom", a="엉터리") is None and span(p="zz") is None and span() is None


def test_due_text_and_short_title():
    assert due_text({"due": "2026-12-29"}, TODAY) == ("오늘까지", "soon")
    assert due_text({"due": "2026-12-26"}, TODAY) == ("3일 지남", "late")
    assert due_text({"due": "2027-02-25"}, TODAY) == ("2월 25일까지", "")
    assert due_text({"internal_due": "2026-12-29"}, TODAY) == ("오늘 내부 마감", "soon")
    assert due_text({"due": "2027-01-05", "internal_due": "2026-12-30"}, TODAY) == ("내일 내부 마감", "soon")
    assert due_text({"due": "2027-01-05", "internal_due": "2026-12-20"}, TODAY) == ("1월 5일까지", "")
    assert due_text({"date": "2026-12-30T14:00"}, TODAY) == ("내일 14:00", "soon")
    assert due_text({"date": "2026-12-28", "end": "2026-12-31"}, TODAY) == ("진행 중", "soon")
    assert due_text({}, TODAY) == ("기한 없음", "")
    assert short_title("A사 서버 점검", ["A사"]) == "서버 점검" and short_title("A사", ["A사"]) == "A사"
    assert short_title("A사업부 회의", ["A사"]) == "A사업부 회의"
    assert short_title("2026-12-10 A사 회의", ["A사"], True) == "회의"
