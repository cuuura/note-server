import pytest

from note_server.gateway.accounts import MAX_FAILURES, Accounts


def test_users_and_lockout(tmp_path):
    acc = Accounts(tmp_path / "auth.sqlite3")
    acc.add_user("me", "correct horse battery", "full", "claude-app")
    with pytest.raises(ValueError):
        acc.add_user("short", "abc", "full")
    with pytest.raises(ValueError):
        acc.add_user("me", "correct horse battery", "full")
    u, _ = acc.authenticate("me", "correct horse battery")
    assert u and u.agent == "claude-app" and u.grade == "full"
    for _ in range(MAX_FAILURES):
        assert acc.authenticate("me", "wrong")[1] == "invalid"
    assert acc.authenticate("me", "correct horse battery") == (None, "locked")
    assert acc.authenticate("nobody", "x")[1] == "invalid"


def test_password_change_revokes_tokens_and_identity_link(tmp_path):
    acc = Accounts(tmp_path / "auth.sqlite3")
    acc.add_user("me", "correct horse battery", "draft")
    acc.save_token("tok", "access", "c1", "me", [], None, None, None)
    assert acc.load_token("tok", "access")
    acc.set_password("me", "another long password")
    assert acc.load_token("tok", "access") is None
    acc.link_identity("authentik", "sub-123", "me")
    assert acc.user_for_identity("authentik", "sub-123").username == "me"
    acc.delete_user("me")
    assert acc.user_for_identity("authentik", "sub-123") is None


def test_lockout_is_per_ip_and_known_device(tmp_path):
    """남이 틀린 비밀번호를 보내도 다른 곳에서 오는 주인과 전에 로그인한 기기는 잠기지 않는다."""
    from note_server.gateway.accounts import IP_MAX_FAILURES, USER_MAX_FAILURES

    acc = Accounts(tmp_path / "auth.sqlite3")
    pw = "correct horse battery"
    acc.add_user("me", pw, "full")
    acc.add_user("you", pw, "full")
    for _ in range(MAX_FAILURES):
        assert acc.authenticate("me", "wrong", "8.8.4.9")[1] == "invalid"
    assert acc.authenticate("me", pw, "8.8.4.9") == (None, "locked")  # 그 IP에서는 맞는 비밀번호도 잠김
    u, _ = acc.authenticate("me", pw, "9.9.9.7")  # 다른 IP의 주인은 들어온다
    assert u and u.username == "me"
    # IP 하나가 아이디를 바꿔 가며 찔러 보면 그 IP 전체가 잠긴다
    for i in range(IP_MAX_FAILURES):
        acc.authenticate(f"user{i}", "wrong", "8.8.4.50")
    assert acc.authenticate("you", pw, "8.8.4.50") == (None, "locked")
    assert acc.authenticate("you", pw, "9.9.9.7")[0]
    # 사설망 주소(프록시·집 안)는 IP 전체 잠금을 걸지 않는다
    for i in range(IP_MAX_FAILURES + 5):
        acc.authenticate(f"user{i}", "wrong", "192.168.0.50")
    assert acc.authenticate("you", pw, "192.168.0.50")[0]
    # 여러 IP에서 한 아이디를 찔러 보면 그 아이디가 잠기지만, 아는 기기는 들어온다
    dev = acc.device_token("me")
    assert acc.device_token("me", dev) == dev and acc.device_token("you", dev) != dev
    for i in range(USER_MAX_FAILURES):
        acc.authenticate("me", "wrong", f"8.8.4.{100 + i}")
    assert acc.authenticate("me", pw, "9.9.9.8") == (None, "locked")
    assert acc.authenticate("me", pw, "9.9.9.8", dev)[0]
    # 기기 쿠키가 있어도 그 기기의 연속 실패는 잠긴다(쿠키를 훔쳐도 무제한 대입은 안 됨)
    for _ in range(MAX_FAILURES):
        acc.authenticate("me", "wrong", "9.9.9.8", dev)
    assert acc.authenticate("me", pw, "9.9.9.8", dev) == (None, "locked")
    acc.set_password("you", "another long password")  # 비밀번호를 바꾸면 기기 쿠키도 무효
    d2 = acc.device_token("you")
    acc.set_password("you", "third long password!")
    assert acc.load_token(d2, "device") is None


def test_dav_lockout_per_ip(tmp_path):
    acc = Accounts(tmp_path / "auth.sqlite3")
    acc.add_user("me", "correct horse battery", "full")
    pw = acc.set_dav("me")
    for _ in range(MAX_FAILURES):
        assert not acc.check_dav("me", "wrong", "8.8.4.9")
    assert not acc.check_dav("me", pw, "8.8.4.9")
    assert acc.check_dav("me", pw, "9.9.9.7")


def test_web_login_lasts_while_used(tmp_path, monkeypatch):
    import note_server.gateway.accounts as m

    now = [1_800_000_000.0]
    monkeypatch.setattr(m.time, "time", lambda: now[0])
    acc = Accounts(tmp_path / "auth.sqlite3")
    acc.add_user("me", "correct horse battery", "full", reviewer=True)
    sid = acc.new_session("me")
    for _ in range(3):  # 20일마다 쓰면 60일이 지나도 그대로
        now[0] += 20 * 86400
        assert acc.session_user(sid)
    assert Accounts(tmp_path / "auth.sqlite3").session_user(sid)  # 서버를 다시 띄워도
    now[0] += 31 * 86400
    assert acc.session_user(sid) is None
