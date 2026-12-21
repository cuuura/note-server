"""영역(개인/업무·소속·주제): 첫 정리, 물려받기, 기본 소속, 찾기·일정 거르기, 지난 소속, 고객사 → 소속 바꾸기."""

import pytest

from note_server.core.errors import NoteError, Problems


def _task(vault, agent, title, **props):
    return vault.create(agent, type="task", title=title, properties={"due": "2099-01-05", **props},
                        sections={"내용": title})


def test_ensure_areas_first_run(vault, full):
    vault.sched.set_categories([{"name": "업무"}, {"name": "회의"}, {"name": "개인"}])
    _task(vault, full, "B사 점검", category="업무")
    _task(vault, full, "치과 예약", category="개인")
    _task(vault, full, "주간 회의", category="회의")
    r = vault.ensure_areas()
    assert r["done"] and r["made"] == ["업무", "개인"]
    view = vault.areas()
    assert [x["path"] for x in view.tree()] == ["업무", "개인"]
    # 고객사·허브·일정에 영역이 적히고, 프로젝트는 고객사에서 물려받는다
    assert vault.read("A사")["area"] == "업무"
    assert vault.read("데이터베이스")["area"] == "업무"
    assert vault.read("A사 차세대 시스템 구축")["area"] == "업무"
    assert vault.read("A사 차세대 시스템 구축").get("area_from") == "customer"
    personal = vault.read("치과 예약")
    assert personal["area"] == "개인" and "category" not in personal["properties"]
    assert "category" not in vault.read("B사 점검")["properties"]
    assert vault.read("주간 회의")["properties"]["category"] == "회의"
    assert [c["name"] for c in vault.sched.categories()] == ["회의"]
    # 두 번째는 아무것도 안 한다
    assert vault.ensure_areas()["done"] is False


def test_inherit_default_and_filters(vault, full, drafter):
    vault.ensure_areas()
    r = vault.create(full, type="area", title="C회사", properties={"parent": "[[업무]]", "kind": "org"}, sections={})
    assert r["filled_by_server"]["area"] == "업무/C회사"
    vault.create(full, type="area", title="취미", properties={"parent": "[[개인]]"}, sections={})
    vault.create(full, type="area", title="기타연주", properties={"parent": "[[취미]]"}, sections={})
    vault.set_default_area("C회사")
    # 고객사를 C회사로 옮기면 프로젝트·일지가 함께 옮겨 간다
    vault.set_note_area("jspark", "A사", "C회사")
    assert vault.read("A사 차세대 시스템 구축")["area"] == "업무/C회사"
    log = vault.create(drafter, type="log", title="", properties={"project": "[[A사 차세대 시스템 구축]]"},
                       sections={"한 일": "a", "변경 사항": "b", "다음 할 일": "c"})
    assert log["filled_by_server"]["area"] == "업무/C회사" and "area_guessed" not in log["filled_by_server"]
    assert vault.read(log["path"])["area"] == "업무/C회사"
    # 단서가 없으면 기본 소속을 적고 추정이라고 알린다
    ref = vault.create(drafter, type="reference", title="사내 메신저 설정",
                       properties={"hubs": ["[[서버·OS]]"], "source": "직접 입력"}, sections={"내용": "x"})
    assert ref["filled_by_server"]["area"] == "업무/C회사" and ref["filled_by_server"]["area_guessed"]
    assert vault.read("사내 메신저 설정")["properties"]["area"] == "[[C회사]]"
    # 직접 준 영역
    t = _task(vault, drafter, "기타 레슨", area="기타연주")
    assert t["filled_by_server"]["area"] == "개인/취미/기타연주"
    # 찾기·일정 거르기: 하위 영역까지
    names = {h["title"] for h in vault.search("", area="개인", limit=50)["results"]}
    assert "기타 레슨" in names and "사내 메신저 설정" not in names
    work = {h["title"] for h in vault.search("", area="업무", limit=50)["results"]}
    assert {"사내 메신저 설정", "A사", "A사 차세대 시스템 구축"} <= work and "기타 레슨" not in work
    sch = vault.schedule(start="2099-01-01", end="2099-01-31", area="취미")
    assert [i["title"] for i in sch["items"]] == ["기타 레슨"] and sch["items"][0]["area"] == "개인/취미/기타연주"
    with pytest.raises(NoteError) as e:
        vault.search("", area="없는영역")
    assert e.value.code == "unknown_area"


def test_area_rules(vault, full, drafter):
    vault.ensure_areas()
    # 최상위가 아니면 parent가 꼭 있다
    with pytest.raises(Problems):
        vault.create(full, type="area", title="떠돌이", properties={}, sections={})
    vault.create(full, type="area", title="옛회사", properties={"parent": "[[업무]]", "kind": "org"}, sections={})
    vault.create(full, type="area", title="옛팀", properties={"parent": "[[옛회사]]"}, sections={})
    # 자기 하위로 옮기기 금지
    a = vault.read("옛회사")
    with pytest.raises(NoteError):
        vault.set_properties(full, path="옛회사", base_hash=a["version"], properties={"parent": "[[옛팀]]"})
    # 지난 소속: AI는 새로 못 쓰고, 사람(full)은 쓸 수 있다. 하위 영역도 막힌다.
    vault.set_area_state("jspark", "옛회사", "past")
    with pytest.raises(Problems) as p:
        _task(vault, drafter, "옛 일 정리", area="옛팀")
    assert any(x.code == "past_area" for x in p.value.items)
    _task(vault, full, "옛 일 정리", area="옛팀")
    # 기본 소속은 업무 아래 지금 영역만
    with pytest.raises(NoteError):
        vault.set_default_area("옛회사")
    with pytest.raises(NoteError):
        vault.set_default_area("개인")
    with pytest.raises(NoteError):
        vault.set_default_area("업무")  # 소속(회사·단체)만
    # 고객사 없는 프로젝트는 영역을 받는다(안 주면 기본 소속을 추정으로)
    g = vault.create(full, type="project", title="사내 도구", properties={"state": "active", "period": "2026"},
                     sections={"범위": "a", "대상 서버": "b"})
    assert g["filled_by_server"]["area_guessed"] and g["filled_by_server"]["area"] == "업무"
    vault.create(full, type="project", title="홈서버 구축", properties={"state": "active", "period": "2026", "area": "개인"},
                 sections={"범위": "a", "대상 서버": "b"})
    assert vault.read("홈서버 구축")["area"] == "개인"


def test_convert_customer_to_area(vault, full):
    vault.ensure_areas()
    vault.create(full, type="customer", title="우리회사", properties={}, sections={"개요": "a", "요청·접근 절차": "b"})
    no = vault.read("우리회사")["number"]
    vault.create(full, type="project", title="우리회사 사내 과제",
                 properties={"customer": "[[우리회사]]", "state": "active", "period": "2026"},
                 sections={"범위": "a", "대상 서버": "b"})
    _task(vault, full, "사내 과제 보고", project="[[우리회사 사내 과제]]")
    _task(vault, full, "회사 행사", customer="[[우리회사]]")
    r = vault.convert_to_area("jspark", "우리회사", "업무")
    assert r["path"] == "05-areas/우리회사.md" and r["area"] == "업무/우리회사"
    a = vault.read("우리회사")
    assert a["properties"]["type"] == "area" and a["number"] == no and a["properties"]["kind"] == "org"
    assert not (vault.root / "25-customers/우리회사.md").exists()
    proj = vault.read("우리회사 사내 과제")
    assert "customer" not in proj["properties"] and proj["area"] == "업무/우리회사"
    assert vault.read("사내 과제 보고")["area"] == "업무/우리회사"
    ev = vault.read("회사 행사")
    assert "customer" not in ev["properties"] and ev["area"] == "업무/우리회사"
    vault.set_default_area("우리회사")
    assert vault.areas().default_org() == "우리회사"


def test_settings_page_area_forms(vault, full, tmp_path):
    import re

    from .test_review import PW, _client

    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/notes/settings"})
    s = c.get("/notes/settings").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', s).group(1)
    assert 'id="areas"' in s and "영역 나무" in s and "고객사 소속" in s
    assert "아직 소속(회사·단체)이 없어요" in s  # 소속이 없으면 '업무'를 기본 소속처럼 보이지 않는다
    r = c.post("/notes/areas", data={"csrf": csrf, "action": "add", "name": "D회사", "parent": "업무", "kind": "org"})
    assert "영역 추가" in r.text
    s = c.get("/notes/settings").text
    assert "(정하지 않음: 업무 공통에 넣기)" in s and '<option value="업무"' not in s.split("기본 소속")[1].split("</form>")[0]
    c.post("/notes/areas", data={"csrf": csrf, "action": "default", "area": "D회사"})
    assert vault.areas().default_org() == "D회사"
    c.post("/notes/areas", data={"csrf": csrf, "action": "customers", "cust": ["25-customers/A사.md"], "carea": ["D회사"]})
    assert vault.read("A사 차세대 시스템 구축")["area"] == "업무/D회사"
    page = c.get("/schedule", params={"area": "D회사"}).text
    assert 'name="area"' in page and "D회사" in page
