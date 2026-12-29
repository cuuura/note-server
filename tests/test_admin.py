import re

import pytest
from starlette.testclient import TestClient

from note_server.config import Settings
from note_server.gateway.accounts import Accounts
from note_server.gateway.mcp_app import build

PW = "correct horse battery"


def _setup(vault, tmp_path):
    s = Settings(vault=vault.root, index_path=tmp_path / "idx.db", auth_mode="local",
                 public_url="http://localhost", auth_db=tmp_path / "auth.sqlite3",
                 spaces_dir=tmp_path / "spaces")
    acc = Accounts(s.auth_db)
    acc.add_user("boss", PW, "full", admin=True)
    acc.add_user("me", PW, "full", reviewer=True)
    app = build(s, vault).streamable_http_app()
    return TestClient(app, base_url="http://localhost"), acc, s


def _login(c, name):
    r = c.post("/review/login", data={"username": name, "password": PW, "next": "/admin"}, follow_redirects=False)
    assert r.status_code == 303


def _csrf(text):
    return re.search(r'name="csrf" value="([^"]+)"', text).group(1)


def test_admin_requires_admin(vault, tmp_path):
    c, acc, _ = _setup(vault, tmp_path)
    assert "회원 관리" in c.get("/admin").text and "로그인" in c.get("/admin").text
    _login(c, "me")
    r = c.get("/admin")
    assert r.status_code == 403 and 'href="/admin"' not in c.get("/notes").text
    r = c.post("/admin/user/add", data={"csrf": "x", "username": "evil", "kind": "person"})
    assert r.status_code == 403 and acc.get_user("evil") is None


def test_admin_create_and_edit(vault, tmp_path):
    c, acc, s = _setup(vault, tmp_path)
    _login(c, "boss")
    page = c.get("/admin").text
    assert '<option value="__new__" selected>' in page  # 기본은 회원마다 새 공간
    assert "boss" in page and "me" in page and 'href="/admin"' in page
    tok = _csrf(page)
    # 사람 + 새 공간 + 비밀번호 자동 + WebDAV
    r = c.post("/admin/user/add", data={"csrf": tok, "kind": "person", "username": "mom", "space": "__new__",
                                        "grade": "", "password": "", "webdav": "1"})
    assert r.status_code == 200 and "한 번만" in r.text
    pw = re.findall(r'class="secret">([^<]+)<', r.text)
    assert len(pw) == 2 and "mom-ai" in r.text
    # MCP: 같은 아이디·비밀번호, AI 등급은 따로
    assert acc.get_user("mom").ai_name == "mom-ai" and acc.get_user("mom").mcp_grade == "draft"
    c.post("/admin/user", data={"csrf": tok, "u": "me", "action": "mcp_grade", "grade": "read"})
    assert acc.get_user("me").mcp_grade == "read"
    acc.save_token("s1", "session", "review", "me", [], None, None, None)
    acc.save_token("a1", "access", "c", "me", [], None, None, None)
    c.post("/admin/user", data={"csrf": tok, "u": "me", "action": "mcp_logout"})
    assert acc.load_token("a1", "access") is None and acc.load_token("s1", "session")
    u = acc.get_user("mom")
    assert u.space == "mom" and u.grade == "full" and u.reviewer and not u.admin
    assert (s.spaces_dir / "mom" / "10-notes").is_dir()
    assert acc.authenticate("mom", pw[0])[0] and acc.check_dav("mom", pw[1])
    # 에이전트
    r = c.post("/admin/user/add", data={"csrf": tok, "kind": "agent", "username": "mom-gpt", "space": "mom",
                                        "password": "", "admin": "1"})
    u = acc.get_user("mom-gpt")
    assert u.grade == "draft" and not u.reviewer and not u.admin and u.space == "mom"
    assert "http://localhost/mcp" in r.text
    # 잘못된 아이디·CSRF
    r = c.post("/admin/user/add", data={"csrf": tok, "kind": "person", "username": "Bad Name", "space": ""})
    assert "아이디는" in r.text
    r = c.post("/admin/user/add", data={"csrf": "nope", "kind": "person", "username": "zz", "space": ""})
    assert "만료" in r.text and acc.get_user("zz") is None
    # 권한 저장
    edit = c.get("/admin/user", params={"u": "me"}).text
    c.post("/admin/user", data={"csrf": tok, "u": "me", "action": "perms", "grade": "draft", "agent": "me-app",
                                "reviewer": "1", "admin": "1"})
    u = acc.get_user("me")
    assert u.grade == "draft" and u.agent == "me-app" and u.admin and u.reviewer
    assert "권한" in edit
    # 공간 옮기기, 끄기, 연결 끊기
    acc.save_token("t1", "access", "c", "mom", [], None, None, None)
    r = c.post("/admin/user", data={"csrf": tok, "u": "mom", "action": "space", "space": s.default_space})
    assert acc.get_user("mom").space == "" and acc.load_token("t1", "access") is None
    c.post("/admin/user", data={"csrf": tok, "u": "mom", "action": "disable"})
    assert acc.get_user("mom").disabled and acc.authenticate("mom", pw[0])[0] is None
    c.post("/admin/user", data={"csrf": tok, "u": "mom", "action": "enable"})
    assert not acc.get_user("mom").disabled
    # 비밀번호 재설정(자동)
    r = c.post("/admin/user", data={"csrf": tok, "u": "mom", "action": "password", "password": ""})
    new = re.search(r'class="secret">([^<]+)<', r.text).group(1)
    assert acc.authenticate("mom", new)[0]
    # WebDAV 끄기
    c.post("/admin/user", data={"csrf": tok, "u": "mom", "action": "webdav_off"})
    assert not acc.has_dav("mom")
    # 자기 계정은 못 끔, 삭제는 아이디 확인
    r = c.post("/admin/user", data={"csrf": tok, "u": "boss", "action": "disable"})
    assert not acc.get_user("boss").disabled and "자기 계정" in r.text
    c.post("/admin/user", data={"csrf": tok, "u": "mom-gpt", "action": "delete", "confirm": "x"})
    assert acc.get_user("mom-gpt")
    c.post("/admin/user", data={"csrf": tok, "u": "mom-gpt", "action": "delete", "confirm": "mom-gpt"})
    assert acc.get_user("mom-gpt") is None
    # 공간 만들기
    c.post("/admin/space/add", data={"csrf": tok, "name": "kids"})
    assert (s.spaces_dir / "kids").is_dir()


def test_last_admin_guard(tmp_path):
    acc = Accounts(tmp_path / "a.db")
    acc.add_user("boss", PW, "full", admin=True)
    for f in (lambda: acc.set_admin("boss", False), lambda: acc.set_disabled("boss", True),
              lambda: acc.delete_user("boss"), lambda: acc.set_reviewer("boss", False)):
        with pytest.raises(ValueError):
            f()
    acc.add_user("two", PW, "full", admin=True)
    acc.set_admin("boss", False)
    assert not acc.get_user("boss").admin and acc.get_user("two").reviewer


def test_admin_migration(tmp_path):
    import sqlite3

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript("create table users (username text primary key, pw_hash text not null, grade text not null, "
                      "agent text not null, created real not null, disabled integer not null default 0, "
                      "reviewer integer not null default 0, space text not null default '', dav_hash text);"
                      "insert into users values ('jo','x','full','jo',0,0,1,'',null);"
                      "insert into users values ('mom','x','full','mom',0,0,1,'family',null);"
                      "insert into users values ('bot','x','draft','bot',0,0,0,'',null);")
    con.commit()
    con.close()
    acc = Accounts(db)
    assert [u.username for u in acc.list_users() if u.admin] == ["jo"]


def test_first_visitor_becomes_admin(vault, tmp_path):
    s = Settings(vault=vault.root, index_path=tmp_path / "idx.db", auth_mode="local",
                 public_url="http://localhost", auth_db=tmp_path / "auth.sqlite3",
                 spaces_dir=tmp_path / "spaces")
    acc = Accounts(s.auth_db)
    c = TestClient(build(s, vault).streamable_http_app(), base_url="http://localhost")
    # 계정이 없으면 어느 로그인 화면이든 첫 관리자 만들기로
    for path in ("/notes", "/admin", "/review", "/schedule"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/setup"
    assert "관리자 계정 만들기" in c.get("/setup").text
    assert "/setup" in c.get("/login").text  # AI 앱 연결(OAuth) 로그인도 안내
    r = c.post("/setup", data={"username": "boss", "password": PW, "password2": "different pw!!"})
    assert r.status_code == 400 and not acc.has_users()
    r = c.post("/setup", data={"username": "boss", "password": "short", "password2": "short"})
    assert r.status_code == 400 and "12자" in r.text
    r = c.post("/setup", data={"username": "Boss", "password": PW, "password2": PW}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    u = acc.get_user("boss")
    assert u.admin and u.reviewer and u.grade == "full" and u.space == "" and not u.disabled
    assert c.get("/admin").status_code == 200  # 바로 로그인돼 있다
    # 한 번 만들고 나면 닫힌다
    c2 = TestClient(build(s, vault).streamable_http_app(), base_url="http://localhost")
    r = c2.post("/setup", data={"username": "evil", "password": PW, "password2": PW}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/notes" and acc.get_user("evil") is None
    assert "로그인" in c2.get("/notes").text
    assert acc.create_first_admin("evil2", PW) is False


def test_admin_usage(vault, tmp_path):
    from note_server.core.spaces import SpacePaths
    from note_server.core.usage import human, measure, save_raw

    c, acc, s = _setup(vault, tmp_path)
    _login(c, "me")
    assert c.get("/admin/usage").status_code == 403
    _login(c, "boss")
    d = s.spaces_dir / "mom"
    for rel, n in {"10-notes/a.md": 100, "10-notes/그림.png": 2048, "40-logs/b.md": 50, ".git/x": 30,
                   ".note-server/trash/t/n.md": 20, ".obsidian/app.json": 5, "80-private/s.md": 7}.items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_bytes(b"x" * n)
    (d / "10-notes" / "밖.md").symlink_to(tmp_path / "none")
    private, raw = tmp_path / "priv", tmp_path / "raw"
    private.mkdir(), raw.mkdir()
    (private / "p.md").write_bytes(b"x" * 3)
    (raw / "r.txt").write_bytes(b"x" * 3 * 1024 * 1024)
    page = c.get("/admin/usage").text
    assert "확인 전" in page  # 수집 컨테이너가 아직 재지 않음
    save_raw(tmp_path, "mom", raw)
    u = measure(SpacePaths("mom", d, tmp_path / "i", private), tmp_path)
    assert (u.attach.bytes, u.secret.bytes, u.history.bytes, u.trash.bytes, u.system.bytes) == (2048, 10, 30, 20, 5)
    assert u.raw.bytes == 3 * 1024 * 1024 and u.raw.files == 1
    assert u.notes.files == 3 and u.folders["40-logs"].bytes == 50
    page = c.get("/admin/usage").text
    assert "3.0MB" in page and "2.0KB" in page and "mom" in page and "그림" not in page
    assert 'href="/admin/usage"' in c.get("/admin").text
    assert [human(n) for n in (0, 1023, 1024, 1024**2 - 1, 1024**3)] == ["0B", "1023B", "1.0KB", "1.0MB", "1.0GB"]


def test_intake_records_raw_usage(vault, tmp_path):
    import time

    from note_server.core.usage import load_raw
    from note_server.intake.app import IntakeApp

    s = Settings(vault=vault.root, index_path=tmp_path / "idx.db", auth_db=tmp_path / "auth.sqlite3",
                 private_dir=tmp_path / "priv", raw_dir=tmp_path / "raw")
    app = IntakeApp(s, vault)
    (app.raw / "a.txt").write_bytes(b"x" * 500)
    app.start_queue()
    for _ in range(100):
        got, at = load_raw(tmp_path, s.default_space)
        if got:
            break
        time.sleep(0.05)
    assert got and got.bytes >= 500 and at > 0


def test_admin_categories(vault, tmp_path):
    """회원 관리와 회원 한 명의 화면은 카테고리로 나뉘고, 저장하면 그 카테고리로 돌아와 결과를 한 번 보여 준다."""
    c, acc, _ = _setup(vault, tmp_path)
    _login(c, "boss")
    page = c.get("/admin").text
    nav = page[page.index('<nav class="setn"'):]
    nav = nav[:nav.index("</nav>")]
    assert re.findall(r'<a href="([^"]+)"', nav) == ["#g-people", "#g-join", "#g-space", "/admin/status", "/admin/usage", "/admin/log"]
    assert 'class="setw home"' in page and '<div class="setp on" id="g-people"' in page
    tok = _csrf(page)
    r = c.post("/admin/space/add", data={"csrf": tok, "name": "kids"}).text
    assert '<div class="setp on" id="g-space"' in r and 'class="setw"' in r and r.count("공간을 만들었어요") == 1
    # 저마다 주소가 있는 카테고리도 같은 메뉴를 보인다
    for key in ("status", "usage", "log"):
        t = c.get(f"/admin/{key}").text
        assert f'<a href="/admin/{key}" aria-current=true>' in t and '<a href="/admin#g-people">' in t and len(re.findall(r'<div class="setp[ "]', t)) == 1
    # 회원 한 명
    t = c.get("/admin/user", params={"u": "me"}).text
    assert re.findall(r'<a href="#g-(\w+)"', t) == ["account", "login", "sync", "end"]
    r = c.post("/admin/user", data={"csrf": tok, "u": "me", "action": "logout"}).text
    assert '<div class="setp on" id="g-login"' in r and r.count("연결을 모두 끊었어요") == 1
    # 나간 회원은 있을 때만
    r = c.post("/admin/user", data={"csrf": tok, "u": "me", "action": "delete", "confirm": "me"}).text
    assert '<div class="setp on" id="g-left"' in r and "내보냈어요: me" in r
