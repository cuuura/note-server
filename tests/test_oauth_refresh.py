"""AI 앱의 토큰 갱신: 응답을 잃거나 동시에 갱신해도 다시 로그인하지 않게 한다."""

import asyncio
import time
from types import SimpleNamespace

import pytest

import note_server.gateway.accounts as accounts_mod
from note_server.gateway.accounts import Accounts
from note_server.gateway.local_oauth import LocalOAuthProvider

APP = SimpleNamespace(client_id="cli")
run = asyncio.run


@pytest.fixture
def clock(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(accounts_mod.time, "time", lambda: now[0])
    return now


@pytest.fixture
def oauth(tmp_path):
    p = LocalOAuthProvider(Accounts(tmp_path / "a.sqlite3"), "https://x.test")
    p.accounts.add_user("me", "correct horse battery", "draft")
    return p


def refresh(p, token):
    r = run(p.load_refresh_token(APP, token))
    return run(p.exchange_refresh_token(APP, r, [])) if r else None


def works(p, access):
    return run(p.load_access_token(access)) is not None


def test_lost_answer_can_be_retried_until_new_token_is_used(oauth, clock):
    first = oauth._issue("cli", "me", [], None)
    assert refresh(oauth, first.refresh_token)  # 앱은 이 응답을 받지 못했다
    clock[0] += 3600
    second = refresh(oauth, first.refresh_token)
    assert second and works(oauth, second.access_token)
    clock[0] += 61  # 새 토큰을 썼으니 옛 토큰은 곧 막힌다
    assert refresh(oauth, first.refresh_token) is None
    assert works(oauth, second.access_token) and refresh(oauth, second.refresh_token)


def test_unused_answer_does_not_keep_old_token_forever(oauth, clock):
    first = oauth._issue("cli", "me", [], None)
    refresh(oauth, first.refresh_token)
    clock[0] += 24 * 3600 + 1
    assert refresh(oauth, first.refresh_token) is None


def test_two_refreshes_at_once(oauth, clock):
    first = oauth._issue("cli", "me", [], None)
    a = refresh(oauth, first.refresh_token)
    assert works(oauth, a.access_token) and works(oauth, first.access_token)
    clock[0] += 5
    b = refresh(oauth, first.refresh_token)
    assert b and works(oauth, b.access_token) and works(oauth, a.access_token)
    clock[0] += 3601
    assert not works(oauth, first.access_token)


@pytest.mark.parametrize("cut", [lambda p, t: p.accounts.drop_app("me", "cli"),
                                 lambda p, t: p.accounts.revoke_app_tokens("me"),
                                 lambda p, t: p.accounts.set_password("me", "another long password"),
                                 lambda p, t: run(p.revoke_token(SimpleNamespace(token=t.refresh_token)))])
def test_cut_app_cannot_come_back_with_old_token(oauth, clock, cut):
    first = oauth._issue("cli", "me", [], None)
    new = refresh(oauth, first.refresh_token)
    cut(oauth, new)
    assert refresh(oauth, first.refresh_token) is None and refresh(oauth, new.refresh_token) is None
    assert not works(oauth, new.access_token)


def test_other_app_cannot_use_retired_token(oauth, capsys):
    first = oauth._issue("cli", "me", [], None)
    refresh(oauth, first.refresh_token)
    assert run(oauth.load_refresh_token(SimpleNamespace(client_id="other"), first.refresh_token)) is None
    out = capsys.readouterr().out
    assert "토큰 갱신 거부" in out and first.refresh_token not in out
