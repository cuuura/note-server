import re

from starlette.testclient import TestClient

from note_server.config import Settings
from note_server.gateway.accounts import Accounts
from note_server.gateway.mcp_app import build

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

PW = "correct horse battery"


def _client(vault, tmp_path):
    s = Settings(vault=vault.root, index_path=tmp_path / "idx.db", auth_mode="local",
                 public_url="http://localhost", auth_db=tmp_path / "auth.sqlite3")
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    acc.add_user("bot", PW, "full")
    app = build(s, vault).streamable_http_app()
    return TestClient(app, base_url="http://localhost")


def _csrf(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_review_flow(vault, full, vault_dir, tmp_path):
    r = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    c = _client(vault, tmp_path)
    assert "노트 검토" in c.get("/review").text and "로그인" in c.get("/review").text
    bad = c.post("/review/login", data={"username": "bot", "password": PW}, follow_redirects=False)
    assert bad.status_code == 401  # 검토 권한 없는 에이전트 계정
    ok = c.post("/review/login", data={"username": "me", "password": PW}, follow_redirects=False)
    assert ok.status_code == 303
    page = c.get("/review").text
    assert "DB 이관 절차" in page and "1건" in page
    note = c.get("/review/note", params={"path": r["path"]}).text
    token, version = _csrf(note), re.search(r'name="version" value="([^"]+)"', note).group(1)
    # CSRF 없으면 거부
    nocsrf = c.post("/review/note", data={"path": r["path"], "version": version, "action": "approve"})
    assert "만료" in nocsrf.text
    c.post("/review/note", data={"csrf": token, "path": r["path"], "version": version,
                                 "action": "comment", "comment": "되돌리기 절차 보강"})
    text = (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "## 검토 의견" in text and "me: 되돌리기 절차 보강" in text and "status: draft" in text
    note = c.get("/review/note", params={"path": r["path"]}).text
    version = re.search(r'name="version" value="([^"]+)"', note).group(1)
    assert note.index('value="comment"') < note.index('value="approve"')  # 두 버튼은 따로 떨어진 상자
    assert note.count('<form method="post" action="/review/note"') >= 2
    done = c.post("/review/note", data={"csrf": token, "path": r["path"], "version": version, "action": "approve"})
    assert "status: verified" in (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "검토할 초안이 없습니다" in done.text and "승인했어요" in done.text and 'value="reopen"' in done.text
    # 잘못 누른 승인 되돌리기
    v2 = re.search(r'name="version" value="([^"]+)"', done.text).group(1)
    c.post("/review/note", data={"csrf": token, "path": r["path"], "version": v2, "action": "reopen"})
    assert "status: draft" in (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "DB 이관 절차" in c.get("/review").text


def test_bulk_approve(vault, full, vault_dir, tmp_path):
    a = vault.create(full, type="howto", title="첫 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    b = vault.create(full, type="howto", title="둘째 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    d = vault.create(full, type="howto", title="셋째 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/review").text
    assert "전체 승인 (3건)" in page and "선택한 노트 승인" in page
    token = _csrf(page)
    sel = {p: v for v, p in re.findall(r'name="sel" id="d\d+" value="([0-9a-f]+):([^"]+)"', page)}
    # CSRF 없으면 아무것도 승인하지 않는다
    c.post("/review/bulk", data={"action": "selected", "sel": [f"{sel[a['path']]}:{a['path']}"]})
    assert "status: draft" in (vault_dir / a["path"]).read_text(encoding="utf-8")
    # 선택 승인: a만
    r = c.post("/review/bulk", data={"csrf": token, "action": "selected", "sel": [f"{sel[a['path']]}:{a['path']}"]})
    assert "1건 승인했습니다" in r.text and "2건" in r.text
    assert "status: verified" in (vault_dir / a["path"]).read_text(encoding="utf-8")
    assert "status: draft" in (vault_dir / b["path"]).read_text(encoding="utf-8")
    # 전체 승인: 목록을 본 뒤 d가 바뀌면 d는 건너뛴다 (a는 이미 승인돼 건너뜀)
    vault.review("me", path=d["path"], base_hash=sel[d["path"]], action="comment", comment="보강")
    all_items = re.findall(r'name="all" value="([^"]+)"', page)
    r = c.post("/review/bulk", data={"csrf": token, "action": "all", "all": all_items})
    assert "1건 승인했습니다" in r.text and "2건은" in r.text
    assert "status: verified" in (vault_dir / b["path"]).read_text(encoding="utf-8")
    assert "status: draft" in (vault_dir / d["path"]).read_text(encoding="utf-8")
    # 아무것도 고르지 않으면 안내만
    assert "선택한 노트가 없습니다" in c.post("/review/bulk", data={"csrf": token, "action": "selected"}).text
