"""웹 주소에 노트 제목이 드러나지 않는지: 번호 주소(/notes/n/12)와 예전 주소 넘기기."""

import re
from urllib.parse import quote

from note_server.core.numbers import title_key

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS
from .test_review import PW, _client


def _login(vault, tmp_path):
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/notes"})
    return c


def _hrefs(page: str) -> list[str]:
    return re.findall(r'(?:href|action)="([^"]*)"', page)


def test_vault_refs(vault, full):
    r = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    no = vault.read(r["path"])["number"]
    assert vault.ref_of(r["path"]) == str(no) and vault.path_of_ref(str(no)) == r["path"]
    meta = vault.root / "90-meta" / "관리 메모.md"
    meta.parent.mkdir(exist_ok=True)
    meta.write_text("---\ntype: meta\n---\n메모\n", encoding="utf-8")
    vault.index.sync()
    key = vault.ref_of("90-meta/관리 메모.md")
    assert key == title_key("90-meta/관리 메모.md") and vault.path_of_ref(key) == "90-meta/관리 메모.md"
    for bad in ("", "0", "99999", "kzz", "../x", "DB 이관 절차"):
        try:
            vault.path_of_ref(bad)
            raise AssertionError(bad)
        except Exception as e:  # noqa: BLE001
            assert getattr(e, "code", "") == "not_found"


def test_note_pages_use_number_urls(vault, full, tmp_path):
    a = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS,
                     sections={**HOWTO_SECTIONS, "절차": "1. [[A사]] 확인\n2. [[없는 노트]] 보기"})
    no = vault.read(a["path"])["number"]
    hub_no = vault.read("30-hubs/데이터베이스.md")["number"]
    c = _login(vault, tmp_path)

    old = c.get("/notes/view", params={"path": a["path"]}, follow_redirects=False)
    assert old.status_code == 301 and old.headers["location"] == f"/notes/n/{no}"
    page = c.get(f"/notes/n/{no}")
    assert page.status_code == 200 and "DB 이관 절차" in page.text
    links = _hrefs(page.text)
    # 있는 노트로 가는 주소에는 제목·경로가 없다. 아직 없는 노트 링크만 제목 주소로 남는다.
    for h in links:
        if h.startswith("/notes/open?title="):
            assert h in (f"/notes/open?title={quote('없는 노트')}", f"/notes/open?title={quote('Oracle 19c')}")
            continue
        assert "path=" not in h and quote("DB 이관 절차") not in h and quote("데이터베이스") not in h, h
    assert quote("A사") not in "".join(links)
    assert f"/notes/n/{hub_no}" in links and f"/notes/n/{vault.read('25-customers/A사.md')['number']}" in links
    assert f"/notes/edit?n={no}" in links and f"/notes/delete?n={no}" in links and f"/notes/graph?n={no}" in links
    assert c.get(f"/notes/edit?n={no}").status_code == 200
    assert c.get(f"/notes/graph?n={no}").status_code == 200
    assert c.get("/notes/n/99999").status_code == 404
    # 목록·검색·그래프의 노트 주소도 번호
    for url in ("/notes", "/notes?q=이관", "/notes/graph"):
        t = c.get(url).text
        assert "/notes/view?path=" not in t and "?path=" not in t, url


def test_secret_and_flash_urls(vault, full, tmp_path):
    t = vault.create(full, type="task", title="B사 점검", properties={"due": "2026-12-21"}, sections={"내용": "x"})
    no = vault.read(t["path"])["number"]
    c = _login(vault, tmp_path)
    page = c.get("/schedule/edit", params={"n": str(no)}).text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/schedule", data={"csrf": csrf, "path": t["path"], "action": "hold",
                                  "back": "/schedule?view=board"}, follow_redirects=False)
    loc = r.headers["location"]
    assert quote("B사 점검") not in loc and quote(f"#{no}") in loc
    assert "B사 점검: 보류" in c.get(loc).text  # 화면에는 제목으로 보인다


def test_task_has_no_draft_pill(vault, full, tmp_path):
    """일정은 승인 대상이 아니라서 노트 화면에 '초안'으로 보이면 안 된다. 다른 초안은 그대로 표시한다."""
    pill = '<span class="pill draft">초안</span>'
    t = vault.create(full, type="task", title="B사 점검", properties={"due": "2026-12-21"}, sections={"내용": "x"})
    n = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    c = _login(vault, tmp_path)
    assert pill not in c.get(f"/notes/n/{vault.read(t['path'])['number']}").text
    assert pill in c.get(f"/notes/n/{vault.read(n['path'])['number']}").text
    assert pill not in c.get("/notes?q=B사 점검").text
    assert pill in c.get("/notes?q=이관").text
    assert c.get("/notes").text.count(pill) == 1
    assert [d["path"] for d in vault.drafts()] == [n["path"]]
