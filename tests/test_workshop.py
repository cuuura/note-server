"""비밀 작업실: 사람이 비밀 노트를 고치기(값 표·본문·옛 값 유지·버전·이름 바꾸기·합치기·지우기)."""

import json
import re

from starlette.testclient import TestClient

from .test_intake import PW, _app

NOTE = "A사 WAS 1 접속정보"


def _client(app, user="me"):
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": user, "password": PW})
    return c


def _edit(c, title=NOTE):
    page = c.get("/collect/secret/edit", params={"t": title})
    assert page.status_code == 200, page.text
    ver = re.search(r'data-version="([^"]+)"', page.text).group(1)
    csrf = re.search(r'data-csrf="([^"]+)"', page.text).group(1)
    return page, ver, csrf


def _save(c, csrf, **payload):
    return c.post("/collect/secret/save", content=json.dumps(payload), headers={"X-CSRF": csrf,
                                                                             "Content-Type": "application/json"})


def test_only_reviewer_can_open(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    app.accounts.add_user("chatgpt", PW, "draft")
    c = _client(app, "chatgpt")
    assert "비밀 노트 이름" not in c.get("/collect/secret").text  # 로그인 화면
    assert c.post("/collect/secret/save", content="{}").status_code == 401
    anon = TestClient(app.app(), base_url="http://localhost")
    assert NOTE not in anon.get("/collect/secret").text


def test_edit_values_keeps_old_and_masks(vault, vault_dir, tmp_path):
    app, s = _app(vault, tmp_path)
    c = _client(app)
    lst = c.get("/collect/secret")
    assert NOTE in lst.text and lst.headers["cache-control"] == "no-store"
    page, ver, csrf = _edit(c)
    assert 'type="password" value="10.20.3.15"' in page.text  # 값은 기본으로 가림
    # 비밀번호 추가, 계정 바꿈(appadmin -> appadmin2)
    r = _save(c, csrf, title=NOTE, version=ver, body=None,
              values=[["ip", "10.20.3.15"], ["account", "appadmin2"], ["password", "N3w!pass"]],
              new=[["password", "N3w!pass", "관리자 비밀번호"], ["account", "appadmin2", "관리 계정"]])
    assert r.status_code == 200 and r.json()["ok"], r.text
    text = (tmp_path / "private" / f"{NOTE}.md").read_text(encoding="utf-8")
    assert "old_account:\n- appadmin" in text and "password:\n- N3w!pass" in text
    assert "- 관리자 비밀번호: `N3w!pass`" in text and "비밀 작업실(me)" in text and "메모" in text
    # 옛 값도 새 값도 수집하면 가려진다
    res = app.process("me", "appadmin 이랑 appadmin2, 비번 N3w!pass 로 접속", "", [])
    inbox = (vault_dir / res["path"]).read_text(encoding="utf-8")
    assert f"[[{NOTE}|<ACCOUNT-1>]]" in inbox and f"[[{NOTE}|<ACCOUNT-2>]]" in inbox and "N3w!pass" not in inbox
    # 창구용 해시에도 옛 값이 있다
    from note_server.masking.mask import value_hash
    hashes = s.secret_hashes.read_text().split()
    assert value_hash("appadmin") in hashes and value_hash("N3w!pass") in hashes
    # 변경 기록에는 값이 없다
    log = (tmp_path / "private" / ".changes.jsonl").read_text(encoding="utf-8")
    assert "편집" in log and "N3w!pass" not in log and "appadmin" not in log
    # 같은 버전으로 다시 저장하면 충돌
    r2 = _save(c, csrf, title=NOTE, version=ver, body="x", values=[["ip", "10.20.3.15"]])
    assert r2.status_code == 409


def test_body_edit_version_restore(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    _, ver, csrf = _edit(c)
    assert _save(c, csrf, title=NOTE, version=ver, body="새 본문", values=None).json()["ok"]
    p = tmp_path / "private" / f"{NOTE}.md"
    assert "새 본문" in p.read_text(encoding="utf-8") and "appadmin" in p.read_text(encoding="utf-8")
    page, ver2, csrf = _edit(c)
    stamp = re.search(r'name="stamp" value="([^"]+)"', page.text).group(1)
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "restore", "t": NOTE, "version": ver2,
                                               "stamp": stamp}, follow_redirects=False)
    assert r.status_code == 303 and "ok=restored" in r.headers["location"]
    assert "메모" in p.read_text(encoding="utf-8")


def test_new_rename_relinks_vault_and_merge_delete(vault, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    res = app.process("me", "10.20.3.15 접속 확인", "", [])
    inbox = vault_dir / res["path"]
    assert f"[[{NOTE}|<IP-1>]]" in inbox.read_text(encoding="utf-8")
    _, ver, csrf = _edit(c)
    # 값이 든 이름은 거부
    bad = c.post("/collect/secret/action", data={"csrf": csrf, "op": "rename", "t": NOTE, "version": ver,
                                                 "new": "WAS 10.20.3.15"})
    assert "쓸 수 없어요" in bad.text
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "rename", "t": NOTE, "version": ver,
                                               "new": "A사 운영 WAS"}, follow_redirects=False)
    assert r.status_code == 303
    t = inbox.read_text(encoding="utf-8")
    assert "[[A사 운영 WAS|<IP-1>]]" in t and NOTE not in t
    # 새 노트 만들고 합치기
    r = c.post("/collect/secret/new", data={"csrf": csrf, "title": "A사 WAS 2", "kind": "secret"},
               follow_redirects=False)
    assert r.status_code == 303
    _, v2, _ = _edit(c, "A사 WAS 2")
    assert _save(c, csrf, title="A사 WAS 2", version=v2, body=None, values=[["ip", "10.20.3.16"]],
                 new=[["ip", "10.20.3.16", "WAS 2 IP"]]).json()["ok"]
    _, v2, _ = _edit(c, "A사 WAS 2")
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "merge", "t": "A사 WAS 2", "version": v2,
                                               "into": "A사 운영 WAS"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    merged = (tmp_path / "private" / "A사 운영 WAS.md").read_text(encoding="utf-8")
    assert "10.20.3.16" in merged and "10.20.3.15" in merged
    assert not (tmp_path / "private" / "A사 WAS 2.md").exists()
    # 값이 있는 노트는 못 지우고, 빈 노트는 지운다
    _, v, _ = _edit(c, "A사 운영 WAS")
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "delete", "t": "A사 운영 WAS", "version": v})
    assert "지울 수 없어요" in r.text
    c.post("/collect/secret/new", data={"csrf": csrf, "title": "빈 노트", "kind": "secret"})
    _, v, _ = _edit(c, "빈 노트")
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "delete", "t": "빈 노트", "version": v},
               follow_redirects=False)
    assert r.status_code == 303 and not (tmp_path / "private" / "빈 노트.md").exists()


def test_logic_old_body_still_masked(vault, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    old = "SELECT secret_col FROM login_user WHERE pw = custom_hash(:pw)"
    app.private.add_logic("A사 로그인 로직", old, "test", "2026-12-20")
    _, ver, csrf = _edit(c, "A사 로그인 로직")
    assert _save(c, csrf, title="A사 로그인 로직", version=ver,
                 body="SELECT new_col FROM login_user2 WHERE pw = custom_hash2(:pw)").json()["ok"]
    res = app.process("me", "예전 쿼리:\n" + old + "\n끝", "", [])
    text = (vault_dir / res["path"]).read_text(encoding="utf-8")
    assert "secret_col" not in text and "A사 로그인 로직" in text
