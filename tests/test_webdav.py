"""읽기 전용 WebDAV: 계정별 비밀번호, 자기 공간 폴더만, 80-private 겹쳐 보이기."""

import base64
import re
from pathlib import Path

from starlette.testclient import TestClient

from note_server.config import Settings
from note_server.core.spaces import Spaces
from note_server.gateway.accounts import Accounts
from note_server.webdav import DavApp

PW = "correct horse battery"


def _h(user, pw):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


def _setup(vault_dir: Path, tmp_path: Path):
    s = Settings(vault=vault_dir, index_path=tmp_path / "data" / "index.sqlite3",
                 auth_db=tmp_path / "data" / "auth.sqlite3", private_dir=tmp_path / "private-main",
                 spaces_dir=tmp_path / "spaces", spaces_private_dir=tmp_path / "private-root")
    sp = Spaces(s)
    fam = sp.create("family")
    (fam.vault / "10-notes" / "김장 순서.md").write_text("배추", encoding="utf-8")
    fam.private.mkdir(parents=True, exist_ok=True)
    (fam.private / "공유기.md").write_text("비밀번호 메모", encoding="utf-8")
    (tmp_path / "private-main").mkdir()
    (tmp_path / "private-main" / "A사 접속.md").write_text("10.1.2.3", encoding="utf-8")
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    acc.add_user("mom", PW, "full", reviewer=True, space="family")
    acc.add_user("nodav", PW, "full", reviewer=True)
    keys = {"me": acc.set_dav("me"), "mom": acc.set_dav("mom")}
    c = TestClient(DavApp(s, acc, sp), base_url="http://localhost")
    return acc, c, keys


def _hrefs(xml: str) -> list[str]:
    return re.findall(r"<D:href>([^<]+)</D:href>", xml)


def test_dav_per_account(vault_dir, tmp_path):
    acc, c, keys = _setup(vault_dir, tmp_path)
    assert c.request("PROPFIND", "/dav/").status_code == 401
    assert c.request("PROPFIND", "/dav/", headers=_h("me", PW)).status_code == 401  # 로그인 비밀번호로는 안 된다
    assert c.request("PROPFIND", "/dav/", headers=_h("nodav", PW)).status_code == 401

    root = c.request("PROPFIND", "/dav/", headers={**_h("me", keys["me"]), "Depth": "1"})
    assert root.status_code == 207 and _hrefs(root.text) == ["/dav/", "/dav/work/"]
    mine = c.request("PROPFIND", "/dav/work/", headers={**_h("me", keys["me"]), "Depth": "1"}).text
    assert "/dav/work/80-private/" in mine and "/dav/work/.git" not in mine
    deep = c.request("PROPFIND", "/dav/work/", headers={**_h("me", keys["me"]), "Depth": "infinity"}).text
    assert "/dav/work/80-private/A%EC%82%AC%20%EC%A0%91%EC%86%8D.md" in deep  # 비밀 노트 폴더를 겹쳐 보여 준다
    assert "김장" not in deep and "%EA%B9%80%EC%9E%A5" not in deep
    g = c.get("/dav/work/80-private/A%EC%82%AC%20%EC%A0%91%EC%86%8D.md", headers=_h("me", keys["me"]))
    assert g.status_code == 200 and g.text == "10.1.2.3" and g.headers["etag"]
    assert c.get("/dav/work/.git/config", headers=_h("me", keys["me"])).status_code == 404
    assert c.get("/dav/work/../spaces/family/10-notes/x.md", headers=_h("me", keys["me"])).status_code == 404
    assert c.get("/dav/family/10-notes/%EA%B9%80%EC%9E%A5%20%EC%88%9C%EC%84%9C.md",
                 headers=_h("me", keys["me"])).status_code == 404

    mom = _h("mom", keys["mom"])
    assert _hrefs(c.request("PROPFIND", "/dav/", headers={**mom, "Depth": "1"}).text) == ["/dav/", "/dav/family/"]
    fam = c.request("PROPFIND", "/dav/family/", headers={**mom, "Depth": "infinity"}).text
    assert "%EA%B9%80%EC%9E%A5" in fam and "/dav/family/80-private/%EA%B3%B5%EC%9C%A0%EA%B8%B0.md" in fam
    assert "A%EC%82%AC" not in fam
    assert c.get("/dav/family/10-notes/%EA%B9%80%EC%9E%A5%20%EC%88%9C%EC%84%9C.md", headers=mom).text == "배추"
    assert c.request("PROPFIND", "/dav/work/", headers=mom).status_code == 404

    # 읽기 전용
    assert c.put("/dav/family/10-notes/x.md", content=b"x", headers=mom).status_code == 403
    assert c.request("DELETE", "/dav/family/10-notes/x.md", headers=mom).status_code == 403
    assert c.request("MKCOL", "/dav/family/new/", headers=mom).status_code == 403
    assert c.options("/dav/").headers["DAV"] == "1"

    # 비밀번호를 새로 만들면 예전 것은 바로 안 된다, 끄면 바로 막힌다
    new = acc.set_dav("mom")
    assert c.request("PROPFIND", "/dav/", headers=mom).status_code == 401
    assert c.request("PROPFIND", "/dav/", headers=_h("mom", new)).status_code == 207
    acc.clear_dav("mom")
    assert c.request("PROPFIND", "/dav/", headers=_h("mom", new)).status_code == 401


def test_dav_lockout(vault_dir, tmp_path):
    acc, c, keys = _setup(vault_dir, tmp_path)
    for _ in range(5):
        c.request("PROPFIND", "/dav/", headers=_h("me", "wrong"))
    assert c.request("PROPFIND", "/dav/", headers=_h("me", keys["me"])).status_code == 401
    assert acc.authenticate("me", PW)[0] is not None  # 화면 로그인은 따로 잠긴다
