"""회원이 스스로 관리: 비밀번호 바꾸기, 임시 비밀번호, 로그인한 기기·AI 앱 목록과 끊기, 로그인 알림."""

import re

import pytest
from starlette.testclient import TestClient

from note_server.config import Settings
from note_server.gateway.accounts import Accounts
from note_server.gateway.mcp_app import build
from note_server.push import PushStore

PW = "correct horse battery"
NEW = "another long password"
ORIGIN = "http://localhost"
WIN = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/150.0 Safari/537"}
AND = {"User-Agent": "Mozilla/5.0 (Linux; Android 16) Chrome/150.0 Mobile Safari/537"}


@pytest.fixture
def web(vault, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(PushStore, "broadcast", lambda self, space, msg, **k: sent.append((space, msg, k["only"])))
    s = Settings(vault=vault.root, index_path=tmp_path / "idx.db", auth_mode="local",
                 public_url=ORIGIN, auth_db=tmp_path / "auth.sqlite3")
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    acc.add_user("kim", PW, "full", reviewer=True)
    app = build(s, vault).streamable_http_app()
    return (lambda ua=WIN: TestClient(app, base_url=ORIGIN, headers=ua)), acc, PushStore(s.push_path), sent


def _login(c, name="me", pw=PW):
    r = c.post("/review/login", data={"username": name, "password": pw, "next": "/notes"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return re.search(r'name="csrf" value="([^"]+)"', c.get("/notes/settings").text).group(1)


def _in(c):
    return 'id="connections"' in c.get("/notes/settings").text


def _act(c, tok, action, **data):
    return c.post("/notes/settings/security", data={"csrf": tok, "action": action, **data})


def _connect(acc, c, cid="cli", name="Claude", user="me", pw=PW):
    acc.save_client(cid, {"client_id": cid, "redirect_uris": ["http://localhost:9/cb"], "client_name": name})
    pid = acc.save_pending(cid, {"redirect_uri": "http://localhost:9/cb", "state": "s", "code_challenge": "x" * 43,
                                 "redirect_uri_provided_explicitly": True, "scopes": []})
    return c.post("/login", data={"req": pid, "username": user, "password": pw, "action": "login"}, follow_redirects=False)


def test_change_password_keeps_only_this_device(web):
    client, acc, _, _ = web
    pc, phone = client(), client(AND)
    tok = _login(pc)
    _login(phone)
    acc.save_token("app", "access", "cli", "me", [], None, None, None)
    acc.save_code("code", {"subject": "me", "client_id": "cli"})
    acc.save_code("kims", {"subject": "kim", "client_id": "cli"})
    assert "지금 비밀번호가 맞지 않아요" in _act(pc, tok, "password", password="wrong", new=NEW, new2=NEW).text
    assert "두 개가 달라요" in _act(pc, tok, "password", password=PW, new=NEW, new2=NEW + "x").text
    assert "12자 이상이어야" in _act(pc, tok, "password", password=PW, new="short", new2="short").text
    assert "다른 비밀번호를" in _act(pc, tok, "password", password=PW, new=PW, new2=PW).text
    assert _in(phone) and acc.load_token("app", "access")
    r = _act(pc, tok, "password", password=PW, new=NEW, new2=NEW)
    assert "비밀번호를 바꿨어요" in r.text and "마지막으로 바꾼 날" in r.text
    assert _in(pc) and not _in(phone)
    assert acc.load_token("app", "access") is None and acc.load_code("code") is None and acc.load_code("kims")
    assert acc.authenticate("me", NEW)[0] and not acc.authenticate("me", PW)[0]


def test_temporary_password_must_be_replaced(web):
    client, acc, _, _ = web
    acc.set_admin("me", True)
    admin = client()
    tok = _login(admin)
    r = admin.post("/admin/user/add", data={"csrf": tok, "username": "mom", "kind": "person"})
    pw = re.search(r'class="secret">([^<]+)<', r.text).group(1)
    assert "본인이 새 비밀번호를 정해요" in r.text and acc.get_user("mom").must_change
    c = client(AND)
    assert _connect(acc, c, user="mom", pw=pw).status_code == 403  # AI 앱은 새 비밀번호를 정한 뒤에
    step = c.post("/review/login", data={"username": "mom", "password": pw, "next": "/notes"}, follow_redirects=False)
    assert step.status_code == 200 and "새 비밀번호" in step.text and "note_review" not in step.headers.get("set-cookie", "")
    assert not _in(c)  # 정하기 전에는 로그인되지 않는다
    t = re.search(r'name="newpw" value="([^"]+)"', step.text).group(1)

    def send(a, b, token=t):
        return c.post("/review/login", data={"newpw": token, "password": a, "password2": b, "next": "/notes"},
                      follow_redirects=False)

    assert send(NEW, "x").status_code == 400 and send(pw, pw).status_code == 400 and send("short", "short").status_code == 400
    assert send(NEW, NEW, "bogus").status_code == 401
    ok = send(NEW, NEW)
    assert ok.status_code == 303 and ok.headers["location"] == "/notes/welcome" and _in(c)  # 새 회원은 AI 앱 연결 안내부터
    assert not acc.get_user("mom").must_change and send(NEW + "2", NEW + "2").status_code == 401  # 표는 한 번만
    # 관리자가 남의 비밀번호를 다시 정하면 또 임시, 에이전트 계정은 웹에 못 들어오므로 임시로 두지 않는다
    admin.post("/admin/user", data={"csrf": tok, "u": "mom", "action": "password"})
    assert acc.get_user("mom").must_change and not _in(c)
    admin.post("/admin/user/add", data={"csrf": tok, "username": "bot", "kind": "agent"})
    assert not acc.get_user("bot").must_change


def test_devices_list_and_cut_one(web):
    client, acc, push, _ = web
    pc, phone = client(), client(AND)
    tok = _login(pc)
    _login(phone)
    _login(phone)  # 같은 기기에서 다시 로그인해도 한 줄
    page = pc.get("/notes/settings").text
    assert "기기 2대" in page and "Windows · Chrome" in page and "안드로이드 · Chrome" in page
    assert page.count("지금 이 기기") == 1
    here = acc.device_key(pc.cookies["note_review"])
    other = next(d["key"] for d in acc.devices("me") if d["key"] != here)
    push._x("insert into subs (space, username, endpoint, p256dh, auth, created, device) values "
            "('main','me','https://p/1','k','a',1,?), ('main','me','https://p/2','k','a',1,'')", (other,))
    assert "로그아웃으로 끊어" in _act(pc, tok, "device_drop", id=here).text and _in(pc)
    # 남의 기기는 열쇠를 알아도 끊지 못한다
    kim = client()
    ktok = _login(kim, "kim")
    assert "이미 끊긴" in _act(kim, ktok, "device_drop", id=other).text and _in(phone)
    assert "기기를 끊었어요" in _act(pc, tok, "device_drop", id=other).text
    assert not _in(phone) and _in(pc) and _in(kim)
    assert [s.endpoint for s in push.subs("main", "me")] == ["https://p/2"]
    assert not acc.knows_device("me", phone.cookies["note_dev"])


def test_drop_others(web):
    client, acc, _, _ = web
    pc, phone = client(), client(AND)
    tok = _login(pc)
    _login(phone)
    acc.save_token("app", "refresh", "cli", "me", [], None, None, None)
    assert "모두 끊었어요" in _act(pc, tok, "drop_others").text
    assert _in(pc) and not _in(phone) and acc.apps("me") == [] and acc.knows_device("me", pc.cookies["note_dev"])


def test_new_device_alert_and_not_me(web):
    client, acc, push, sent = web
    pc = client()
    _login(pc)
    assert push.unread("main", "me") == 0  # 첫 기기는 알리지 않는다
    push._x("insert into subs (space, username, endpoint, p256dh, auth, created) values ('main','me','https://p/1','k','a',1)")
    _login(pc)
    assert push.unread("main", "me") == 0  # 아는 기기
    thief = client(AND)
    ttok = _login(thief)
    assert push.unread("main", "me") == 1 and push.unread("main", "kim") == 0
    page = pc.get("/alerts").text
    assert "새 기기에서 로그인했어요" in page and "안드로이드 · Chrome" in page and "내가 아니에요" in page
    aid = re.search(r'data-c="account".*?name="id" value="(\d+)"', page, re.S).group(1)
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    # 같은 공간의 다른 회원에게는 안 보이고, 모두 확인을 눌러도 남의 것은 그대로
    kim = client()
    ktok = _login(kim, "kim")
    assert "새 기기에서" not in kim.get("/alerts").text
    kim.post("/alerts", data={"csrf": ktok, "action": "read_all"})
    assert "지난 알림" in kim.post("/alerts", data={"csrf": ktok, "id": aid, "action": "notme"}).text
    assert push.unread("main", "me") == 1
    # 그 기기에서 스스로를 끊는 것은 막는다
    assert "지금 쓰고 있는 이 기기" in thief.post("/alerts", data={"csrf": ttok, "id": aid, "action": "notme"}).text
    r = pc.post("/alerts", data={"csrf": csrf, "id": aid, "action": "notme"})
    assert "이제 비밀번호를 바꿔" in r.text and "<details open><summary>비밀번호 바꾸기" in r.text
    assert not _in(thief) and _in(pc) and push.unread("main", "me") == 0


def test_app_alert_list_and_cut(web):
    import asyncio
    from types import SimpleNamespace

    from note_server.gateway.local_oauth import LocalOAuthProvider
    from note_server.gateway.logins import LoginAlerts

    client, acc, push, _ = web
    pc = client()
    tok = _login(pc)
    p = LocalOAuthProvider(acc, ORIGIN)
    p.logins = LoginAlerts(push, "main", "Asia/Seoul")
    acc.save_client("cli", {"client_id": "cli", "client_name": "Claude <b>"})
    cli = SimpleNamespace(client_id="cli")

    def connect():
        code = SimpleNamespace(code="c", subject="me", scopes=[], resource=None)
        return asyncio.run(p.exchange_authorization_code(cli, code))

    t = connect()
    assert push.unread("main", "me") == 1 and "새 AI 앱이 연결됐어요" in pc.get("/alerts").text
    connect()
    assert push.unread("main", "me") == 1  # 이미 연결한 앱은 다시 알리지 않는다
    assert asyncio.run(p.load_access_token(t.access_token)).subject == "me"
    page = pc.get("/notes/settings").text
    assert "AI 앱 1개" in page and "Claude &lt;b&gt;" in page and "방금 사용" in page
    assert "AI 앱 연결을 끊었어요" in _act(pc, tok, "app_drop", id="cli").text
    assert asyncio.run(p.load_access_token(t.access_token)) is None and acc.apps("me") == [] and _in(pc)
    connect()
    assert push.unread("main", "me") == 2  # 끊은 뒤 다시 연결하면 알린다


def test_sessions_and_apps_from_before_the_upgrade(web):
    client, acc, _, _ = web
    pc = client()
    _login(pc)
    acc._x("delete from sessions")  # 이 기능 전에 로그인한 세션
    acc.save_token("old", "refresh", "gone", "me", [], None, None, None)
    page = pc.get("/notes/settings").text
    assert "이름 모를 기기" in page and "지금 이 기기" in page and "이름 없는 앱" in page
    acc.touch_app("me", "gone")
    assert acc.apps("me")[0]["created"] == 0 and acc.link_app("me", "gone") is False
