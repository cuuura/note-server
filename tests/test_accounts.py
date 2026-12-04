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
