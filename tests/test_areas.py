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


def test_ai_cannot_edit_area_tree_directly(vault, full, drafter):
    vault.ensure_areas()
    with pytest.raises(Problems) as p:
        vault.create(drafter, type="area", title="몰래", properties={"parent": "[[업무]]"}, sections={})
    assert any(x.code == "forbidden" for x in p.value.items)
    vault.create(full, type="area", title="E회사", properties={"parent": "[[업무]]", "kind": "org"}, sections={})
    a = vault.read("E회사")
    with pytest.raises(NoteError):
        vault.set_properties(drafter, path="E회사", base_hash=a["version"], properties={"parent": "[[개인]]"})


def test_rename_move_merge_delete(vault, full):
    vault.ensure_areas()
    vault.create(full, type="area", title="F회사", properties={"parent": "[[업무]]", "kind": "org"}, sections={})
    vault.create(full, type="area", title="F팀", properties={"parent": "[[F회사]]"}, sections={})
    vault.create(full, type="area", title="취미", properties={"parent": "[[개인]]"}, sections={})
    vault.set_default_area("F회사")
    _task(vault, full, "F 일", area="F회사")
    _task(vault, full, "팀 일", area="F팀")
    no = vault.read("F회사")["number"]
    # 이름 바꾸기: 파일·링크·기본 소속이 따라가고 예전 이름은 별칭
    r = vault.rename_area("jspark", "F회사", "G회사")
    assert r["area"] == "업무/G회사" and r["path"] == "05-areas/G회사.md"
    g = vault.read("G회사")
    assert g["number"] == no and "F회사" in g["properties"]["aliases"]
    assert not (vault.root / "05-areas/F회사.md").exists()
    assert vault.read("F 일")["area"] == "업무/G회사" and vault.read("팀 일")["area"] == "업무/G회사/F팀"
    assert vault.areas().default_org() == "G회사"
    with pytest.raises(NoteError):
        vault.rename_area("jspark", "업무", "일")
    with pytest.raises(NoteError):
        vault.rename_area("jspark", "G회사", "A사")  # 다른 노트 이름
    # 옮기기: 자기 하위로는 안 됨
    with pytest.raises(NoteError):
        vault.move_area("jspark", "G회사", "F팀")
    vault.move_area("jspark", "F팀", "업무")
    assert vault.read("팀 일")["area"] == "업무/F팀"
    # 합치기: 노트가 옮겨 가고 영역 노트는 휴지통
    r = vault.merge_area("jspark", "F팀", "G회사")
    assert r["notes_updated"] == 1 and vault.read("팀 일")["area"] == "업무/G회사"
    assert vault.areas().node("F팀") is None and "F팀" in vault.read("G회사")["properties"]["aliases"]
    assert any(t["title"] == "F팀" for t in vault.trash())
    # 지우기: 노트는 바로 위로, 기본 소속은 업무 아래 소속이 아니면 비운다
    r = vault.delete_area("jspark", "G회사")
    assert vault.read("F 일")["area"] == "업무" and vault.read("팀 일")["area"] == "업무"
    assert vault.area_settings.default == ""
    with pytest.raises(NoteError):
        vault.delete_area("jspark", "개인")


def test_area_request_flow(vault, full, drafter):
    from note_server.core import area_requests as ar

    vault.ensure_areas()
    vault.create(full, type="customer", title="우리회사", properties={}, sections={"개요": "a", "요청·접근 절차": "b"})
    _task(vault, full, "회사 행사", customer="[[우리회사]]")
    t = _task(vault, full, "기타 레슨")  # 검증된 노트(사람이 씀)
    # 문제가 있으면 요청 전체를 받지 않는다(변경 번호와 함께)
    with pytest.raises(NoteError) as e:
        ar.new_request(vault, drafter.name, "", [{"op": "create", "name": "H회사", "parent": "없는곳"},
                                                 {"op": "delete", "area": "업무"}, {"op": "fly"}], "x")
    probs = e.value.details["problems"]
    assert [x["change"] for x in probs] == [1, 2, 3]
    # 앞 변경을 뒤에서 쓸 수 있다
    req = ar.new_request(vault, drafter.name, "Claude", [
        {"op": "convert", "customer": "우리회사", "parent": "업무"},
        {"op": "default", "area": "우리회사"},
        {"op": "create", "name": "moon", "parent": "[[업무]]", "kind": "org", "aliases": ["달"]},
        {"op": "create", "name": "취미", "parent": "개인"},
        {"op": "create", "name": "기타연주", "parent": "취미"},
        {"op": "set_area", "notes": [t["path"]], "area": "기타연주"},
        {"op": "rename", "area": "moon", "to": "moonline"},
    ], "통화 결과 반영")
    assert req["status"] == "pending" and vault.area_requests.pending()
    assert vault.areas().node("moon") is None  # 아직 안 바뀜
    # 마지막 이름 바꾸기만 빼고 반영
    res = ar.decide(vault, "jspark", req["id"], [0, 1, 2, 3, 4, 5], "이름은 그대로")
    assert res["status"] == "applied" and res["applied"] == 6 and res["failed"] == 0
    assert vault.areas().default_org() == "우리회사"
    assert vault.read("회사 행사")["area"] == "업무/우리회사"
    assert vault.areas().path_of("moon") == "업무/moon"
    assert vault.read("기타 레슨")["area"] == "개인/취미/기타연주"
    done = vault.area_requests.get(req["id"])
    assert [o["state"] for o in done["ops"]][-1] == "rejected" and done["comment"] == "이름은 그대로"
    assert not vault.area_requests.pending()
    with pytest.raises(NoteError):
        ar.decide(vault, "jspark", req["id"], [6])
    # 전부 반려
    r2 = ar.new_request(vault, drafter.name, "", [{"op": "close", "area": "moon"}], "안 씀")
    ar.decide(vault, "jspark", r2["id"], None, "아직 씀")
    assert vault.area_requests.get(r2["id"])["status"] == "rejected" and not vault.areas().is_past("moon")


def test_area_request_review_page(vault, full, drafter, tmp_path):
    import re

    from note_server.core import area_requests as ar

    from .test_review import PW, _client

    vault.ensure_areas()
    req = ar.new_request(vault, drafter.name, "Claude", [
        {"op": "create", "name": "J회사", "parent": "업무", "kind": "org"},
        {"op": "default", "area": "J회사"},
    ], "새 소속")
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/review"})
    s = c.get("/review").text
    assert "영역 변경<i>1</i>" in s and f"/review/areas?id={req['id']}" in s
    d = c.get(f"/review/areas?id={req['id']}").text
    assert "영역 만들기: 업무/J회사" in d and "기본 소속: J회사" in d and "새 소속" in d
    csrf = re.search(r'name="csrf" value="([^"]+)"', d).group(1)
    r = c.post("/review/areas", data={"csrf": csrf, "id": req["id"], "action": "apply", "pick": ["0", "1"]})
    assert "영역 변경을 반영했어요" in r.text
    assert vault.areas().default_org() == "J회사"
    assert "반영함" in c.get(f"/review/areas?id={req['id']}").text



def test_settings_area_tree(vault, full, tmp_path):
    import re

    from .test_review import PW, _client

    vault.ensure_areas()
    vault.create(full, type="area", title="K회사", properties={"parent": "[[업무]]", "kind": "org"}, sections={})
    vault.create(full, type="area", title="K팀", properties={"parent": "[[K회사]]"}, sections={})
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/notes/settings"})
    s = c.get("/notes/settings").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', s).group(1)
    assert 'class="atree"' in s and 'data-name="K팀"' in s and 'id="amove"' in s and "⠿" in s
    k = s.split('data-name="K회사"')[1].split("</li>")[0]
    assert '<option value="K팀"' not in k.split('name="target"')[1].split("</select>")[0]  # 자기 하위로는 못 옮김
    assert "pointerdown" in c.get("/notes/app.js").text
    # 끌어 놓기와 같은 요청
    c.post("/notes/areas", data={"csrf": csrf, "action": "move", "area": "K팀", "target": "개인"})
    assert vault.areas().path_of("K팀") == "개인/K팀"
    r = c.post("/notes/areas", data={"csrf": csrf, "action": "rename", "area": "K팀", "to": "L팀"})
    assert "이름 바꿈" in r.text and vault.areas().node("L팀")
    c.post("/notes/areas", data={"csrf": csrf, "action": "merge", "area": "L팀", "into": "K회사", "target": "개인"})
    assert vault.areas().node("L팀") is None and "L팀" in vault.read("K회사")["properties"]["aliases"]


def test_settings_customer_tree(vault, full, tmp_path):
    import re

    from .test_review import PW, _client

    vault.ensure_areas()
    vault.create(full, type="area", title="K회사", properties={"parent": "[[업무]]", "kind": "org"}, sections={})
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/notes/settings"})
    s = c.get("/notes/settings").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', s).group(1)

    def row(page: str) -> str:
        t = page.split('id="ctree"')[1].split("</ul>")[0]
        return next(x for x in t.split("<li ") if 'data-id="25-customers/A사.md"' in x)

    assert 'data-parent="K회사"' not in row(s) and "⠿" in row(s)
    assert 'data-src="cust" data-dst="carea"' in s
    # 끌어 놓기와 같은 요청
    r = c.post("/notes/areas", data={"csrf": csrf, "action": "customers", "cust": "25-customers/A사.md", "carea": "K회사"})
    assert "A사 → 업무/K회사" in r.text
    assert 'data-parent="K회사" data-depth="2"' in row(r.text)
    # 소속을 안 고른 요청은 이미 정한 소속을 지우지 않는다
    r = c.post("/notes/areas", data={"csrf": csrf, "action": "customers", "cust": "25-customers/A사.md", "carea": ""})
    assert "옮길 소속을 골라 주세요" in r.text and vault.areas().area_of("25-customers/A사.md") == "K회사"
