"""회원 들어오기(초대 링크·가입 신청)와 나가기(30일 보관·되살리기·완전 삭제)."""

import io
import re
import time
import zipfile

import pytest
from starlette.testclient import TestClient

from note_server.core.shares import Shares
from note_server.core.spaces import Spaces
from note_server.gateway.accounts import Accounts
from note_server.gateway.mcp_app import build
from note_server.gateway.members import DAY, Members
from note_server.intake.app import IntakeRouter
from note_server.push import PushStore

from .test_spaces import PW, _settings

ORIGIN = "http://localhost"


@pytest.fixture
def srv(vault_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(PushStore, "broadcast", lambda self, space, msg, **k: None)
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    acc = Accounts(s.auth_db)
    acc.add_user("boss", PW, "full", reviewer=True, admin=True)

    class Srv:
        settings, accounts, spaces = s, acc, Spaces(s)
        members = Members(acc, spaces)
        push = PushStore(s.push_path)
        app = build(s, spaces=spaces).streamable_http_app()

        def client(self):
            return TestClient(self.app, base_url=ORIGIN)

        def login(self, name, pw=PW):
            c = self.client()
            r = c.post("/review/login", data={"username": name, "password": pw, "next": "/notes"}, follow_redirects=False)
            assert r.status_code == 303, r.text
            return c, re.search(r'name="csrf" value="([^"]+)"', c.get("/notes/settings").text).group(1), r.headers["location"]

    return Srv()


def _new(name="mom", pw=PW, **kw):
    return {"username": name, "password": pw, "password2": pw, **kw}


def _member(srv, name="mom"):
    """노트·비밀 노트·원본이 있는 회원."""
    srv.members.join(srv.members.invite("", "boss"), name, PW)
    p = srv.spaces.paths(name)
    (p.vault / "10-notes" / "여행.md").write_text("---\ntitle: 여행\n---\n여권 챙기기\n", encoding="utf-8")
    (p.vault / "그림.png").write_bytes(b"png")
    p.private.mkdir(parents=True, exist_ok=True)
    (p.private / "은행.md").write_text("비밀 값", encoding="utf-8")
    p.raw.mkdir(parents=True, exist_ok=True)
    (p.raw / "녹음.txt").write_text("원본", encoding="utf-8")
    return p


def test_invite_link_works_once(srv):
    boss, tok, _ = srv.login("boss")
    r = boss.post("/admin/join", data={"csrf": tok, "action": "invite", "memo": "엄마"})
    path = "/join/" + re.search(r"/join/([\w-]+)", r.text).group(1)
    assert "엄마에게 보낼 링크예요" in r.text and path not in boss.get("/admin").text  # 주소는 한 번만 보인다
    c = srv.client()
    assert "boss 님이 초대했어요" in c.get(path).text
    assert "비밀번호가 달라요" in c.post(path, data={**_new(), "password2": "x" * 12}).text
    for bad in ("boss", "main", "a.b", "../x", "x"):
        assert c.post(path, data=_new(bad)).status_code == 400
    assert c.post(path, data={**_new(), "x": "y" * 5000}).status_code == 413
    r = c.post(path, data=_new("Mom"), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/notes/welcome"
    assert "/mcp" in c.get("/notes/welcome").text
    u = srv.accounts.get_user("mom")
    assert u.space == "mom" and u.reviewer and not u.admin and not u.must_change and srv.spaces.exists("mom")
    assert srv.client().get(path).status_code == 404 and srv.client().post(path, data=_new("dad")).status_code == 404
    assert srv.login("mom")[2] == "/notes"  # 안내는 한 번만


def test_invite_expires_and_can_be_cancelled(srv):
    boss, tok, _ = srv.login("boss")
    old, gone = srv.members.invite("", "boss"), srv.members.invite("", "boss")
    srv.accounts._x("update invites set expires=? where token_hash=?", (time.time() - 1, srv.members.invites()[1]["id"]))
    assert len(srv.members.invites()) == 1
    r = boss.post("/admin/join", data={"csrf": tok, "action": "cancel", "id": srv.members.invites()[0]["id"]})
    assert "취소했어요" in r.text
    assert srv.client().get(f"/join/{old}").status_code == srv.client().get(f"/join/{gone}").status_code == 404


def test_new_member_cannot_take_over_leftover_notes(srv):
    """계정만 지워지고 노트가 남은 공간 이름은 새 회원의 아이디가 될 수 없다."""
    srv.spaces.create("old")
    (srv.spaces.paths("hid").private).mkdir(parents=True)
    (srv.spaces.paths("hid").private / "a.md").write_text("x")
    t = srv.members.invite("", "boss")
    for name in ("old", "hid"):
        with pytest.raises(ValueError):
            srv.members.join(t, name, PW)
    assert srv.members.invited(t) and not srv.accounts.get_user("old")


def test_failed_space_leaves_no_account(srv, monkeypatch):
    t = srv.members.invite("", "boss")

    def boom(name):
        raise OSError("disk")

    monkeypatch.setattr(srv.spaces, "create", boom)
    with pytest.raises(OSError):
        srv.members.join(t, "mom", PW)
    assert not srv.accounts.get_user("mom") and srv.members.invited(t)


def test_apply_needs_switch_and_approval(srv):
    boss, tok, _ = srv.login("boss")
    c = srv.client()
    assert c.get("/join").status_code == 404 and c.post("/join", data=_new("su")).status_code == 404
    assert "가입 신청" not in c.get("/notes").text and not srv.members.applications()
    boss.post("/admin/join", data={"csrf": tok, "action": "apply_on"})
    assert 'href="/join"' in c.get("/notes").text
    r = c.post("/join", data=_new("su", note="<b>친구</b>"))
    assert "신청했어요" in r.text
    assert c.post("/join", data=_new("su")).status_code == 400  # 같은 아이디로 또 신청 못 함
    bad = c.post("/review/login", data={"username": "su", "password": PW, "next": "/notes"}, follow_redirects=False)
    assert bad.status_code == 401
    assert "가입 신청: su" in boss.get("/alerts").text
    page = boss.get("/admin").text
    assert "&lt;b&gt;친구" in page and "<b>친구" not in page
    assert "승인했어요: su" in boss.post("/admin/join", data={"csrf": tok, "action": "approve", "id": "su"}).text
    assert srv.login("su")[2] == "/notes/welcome" and srv.accounts.get_user("su").space == "su"
    c.post("/join", data=_new("spam"))
    boss.post("/admin/join", data={"csrf": tok, "action": "reject", "id": "spam"})
    assert not srv.members.applications() and not srv.accounts.get_user("spam")


def test_apply_is_rate_limited(srv):
    srv.members.set_apply(True)
    for i in range(10):
        srv.members.apply(f"user{i}", PW, "", "8.8.8.8")
    with pytest.raises(ValueError, match="너무 많이"):
        srv.members.apply("more", PW, "", "8.8.8.8")
    for i in range(10, 20):
        srv.members.apply(f"user{i}", PW, "", "9.9.9.9")
    with pytest.raises(ValueError, match="신청이 많아"):
        srv.members.apply("more", PW, "", "7.7.7.7")
    srv.accounts._x("update applications set created=?", (time.time() - 31 * DAY,))
    assert not srv.members.applications()


def test_join_admin_actions_need_admin(srv):
    _member(srv)
    mom, tok, _ = srv.login("mom")
    for path, data in (("/admin/join", {"action": "invite"}), ("/admin/left", {"action": "erase", "u": "boss"})):
        assert mom.post(path, data={"csrf": tok, **data}).status_code == 403
        assert srv.client().post(path, data=data).status_code in (200, 401)
    boss, _, _ = srv.login("boss")
    assert "만료" in boss.post("/admin/join", data={"csrf": "x", "action": "apply_on"}).text
    assert not srv.members.invites() and not srv.members.apply_on


def test_export_zip(srv):
    p = _member(srv)
    mom, tok, _ = srv.login("mom")
    (p.vault / "link.png").symlink_to(p.private / "은행.md")

    def names(**data):
        r = mom.post("/notes/settings/export", data={"csrf": tok, **data})
        z = zipfile.ZipFile(io.BytesIO(r.content))
        assert z.testzip() is None
        return z, set(z.namelist())

    z, got = names()
    assert {"10-notes/여행.md", "그림.png"} <= got and not any(
        n.startswith((".", "80-private")) or n == "link.png" for n in got) and "여권" in z.read("10-notes/여행.md").decode()
    z, got = names(secret="1")
    assert "80-private/은행.md" in got and z.read("80-private/은행.md").decode() == "비밀 값"
    srv.accounts.set_secret_lock("mom", ["password"])  # 비밀 노트를 열 때 인증하는 회원은 인증부터
    r = mom.post("/notes/settings/export", data={"csrf": tok, "secret": "1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/review/unlock")


def test_leave_blocks_everything_and_restore(srv):
    p = _member(srv)
    srv.accounts.add_user("mom-gpt", PW, "draft", space="mom")
    srv.accounts.add_user("mom-off", PW, "draft", space="mom")
    srv.accounts.set_disabled("mom-off", True)
    srv.accounts.save_token("app", "access", "cli", "mom", [], None, None, None)
    dav = srv.accounts.set_dav("mom")
    srv.accounts.set_claude("mom", "trig_x", "tok")
    share = Shares(p.vault).create(lambda e: e.get("path"), "10-notes/여행.md", None, "mom")
    mom, tok, _ = srv.login("mom")
    assert srv.client().get(f"/share/{share}").status_code == 200
    assert "맞지 않아요" in mom.post("/notes/settings/leave", data={"csrf": tok, "password": "wrong"}).text
    r = mom.post("/notes/settings/leave", data={"csrf": tok, "password": PW})
    assert "나갔어요" in r.text and "storage" in r.headers["clear-site-data"]
    assert 'id="leave"' not in mom.get("/notes/settings").text
    acc = srv.accounts
    assert not acc.authenticate("mom", PW)[0] and not acc.load_token("app", "access") and not acc.check_dav("mom", dav)
    assert not acc.claude("mom") and acc.get_user("mom-gpt").disabled and srv.client().get(f"/share/{share}").status_code == 404
    assert (p.vault / "10-notes" / "여행.md").exists()
    boss, btok, _ = srv.login("boss")
    page = boss.get("/admin").text
    assert "나간 회원 1" in page and "모두 삭제" in page and 'value="mom"' not in page.split('id="ns"')[1].split("</select>")[0]
    with pytest.raises(ValueError):
        acc.set_disabled("mom", False)
    assert "되살렸어요" in boss.post("/admin/left", data={"csrf": btok, "action": "restore", "u": "mom"}).text
    assert acc.authenticate("mom", PW)[0] and not acc.get_user("mom-gpt").disabled and acc.get_user("mom-off").disabled


def test_last_admin_cannot_leave(srv):
    boss, tok, _ = srv.login("boss")
    assert "혼자라서 나갈 수 없어요" in boss.get("/notes/settings").text
    assert "마지막 관리자" in boss.post("/notes/settings/leave", data={"csrf": tok, "password": PW}).text
    assert not srv.accounts.get_user("boss").left_at


def test_erased_after_30_days(srv):
    p = _member(srv)
    keep = _member(srv, "dad")
    srv.accounts.add_user("mom-gpt", PW, "draft", space="mom")
    gw = srv.spaces.vault("mom")  # 창구가 열어 둔 볼트
    gw.maybe_sync()
    assert "여행" in str(gw.index.titles())
    router = IntakeRouter(srv.settings, srv.accounts)
    app = router.space_app("mom")
    app.start_worker(), app.start_queue(), app.start_check(), app.start_maintenance(), app.start_sweep()
    srv.push.record("mom", key="k", kind="x", title="t", body="b", status="none")
    left = srv.members.leave("mom", srv.push).left_at
    assert router.sweep_left(left + 26 * DAY) == 0 and not srv.push.alerts("main", username="boss")
    for _ in range(2):  # 사흘 전에 한 번만 알린다
        assert router.sweep_left(left + 27 * DAY + 1) == 0
    assert len(srv.push.alerts("main", username="boss")) == 1 and p.vault.exists()
    assert router.sweep_left(left + 30 * DAY + 1) == 1
    for d in (p.vault, p.private, p.raw, p.index.parent, p.vault.with_name(".gone-mom")):
        assert not d.exists(), d
    assert not srv.accounts.get_user("mom") and not srv.accounts.get_user("mom-gpt") and not srv.push.alerts("mom")
    assert not any(t.is_alive() for t in app._workers)
    assert (keep.vault / "10-notes" / "여행.md").exists() and (keep.private / "은행.md").exists() and (keep.raw / "녹음.txt").exists()
    # 같은 아이디로 다시 들어와도 옛 노트가 보이지 않고, 창구가 옛 색인을 붙들고 있지 않다
    srv.members.join(srv.members.invite("", "boss"), "mom", PW)
    now = srv.spaces.vault("mom")
    now.maybe_sync()
    assert now is not gw and "여행" not in str(now.index.titles())


def test_erase_now_retries_after_failure(srv, monkeypatch):
    p = _member(srv)
    router = IntakeRouter(srv.settings, srv.accounts)
    srv.members.leave("mom")
    boss, tok, _ = srv.login("boss")
    assert "지우기 시작" in boss.post("/admin/left", data={"csrf": tok, "action": "erase", "u": "mom"}).text
    with pytest.raises(ValueError):  # 지우기 시작하면 되살릴 수 없다
        srv.members.restore("mom")
    import note_server.core.spaces as mod

    real = mod.shutil.rmtree
    monkeypatch.setattr(mod.shutil, "rmtree", lambda d, **k: (_ for _ in ()).throw(OSError("busy")))
    assert router.sweep_left() == 0 and srv.accounts.get_user("mom") and "mom" not in srv.spaces.names()
    assert boss.get("/admin").status_code == 200 and "지우는 중" in boss.get("/admin").text
    monkeypatch.setattr(mod.shutil, "rmtree", real)
    assert router.sweep_left() == 1 and not p.private.exists() and not srv.accounts.get_user("mom")


def test_shared_space_keeps_notes(srv):
    p = _member(srv)
    srv.accounts.add_user("dad", PW, "full", reviewer=True, space="mom")
    boss, tok, _ = srv.login("boss")
    r = boss.post("/admin/user", data={"csrf": tok, "u": "dad", "action": "delete", "confirm": "dad"})
    assert "내보냈어요" in r.text and "계정만 삭제" in r.text
    router = IntakeRouter(srv.settings, srv.accounts)
    assert router.sweep_left(time.time() + 31 * DAY) == 1
    assert not srv.accounts.get_user("dad") and srv.accounts.get_user("mom") and (p.private / "은행.md").exists()


def test_two_members_leaving_one_space(srv):
    p = _member(srv)
    srv.accounts.add_user("dad", PW, "full", reviewer=True, space="mom")
    srv.members.leave("mom"), srv.members.leave("dad")
    assert srv.members.held_spaces() == {"mom"}
    router = IntakeRouter(srv.settings, srv.accounts)
    assert router.sweep_left(time.time() + 31 * DAY) == 2 and not p.vault.exists() and not p.private.exists()


def test_erase_refuses_default_space_and_other_containers(srv):
    with pytest.raises(ValueError):
        srv.spaces.erase("main")
    import dataclasses

    _member(srv)
    gw = Spaces(dataclasses.replace(srv.settings, spaces_raw_dir=None))  # 창구처럼 원본이 없는 곳
    with pytest.raises(ValueError):
        gw.erase("mom")
    assert srv.spaces.exists("mom")


def test_other_containers_forget_erased_space(srv, tmp_path):
    import dataclasses

    _member(srv)
    lint = Spaces(dataclasses.replace(srv.settings, index_path=tmp_path / "lint" / "index.sqlite3"))
    lint.vault("mom")
    idx = lint.paths("mom").index.parent
    lint.forget_gone()
    assert idx.exists()
    srv.spaces.erase("mom")
    lint.forget_gone()
    assert not idx.exists()
