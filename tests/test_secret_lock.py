"""비밀 노트 열 때 인증(설정에서 켠 사람만): 보기·검색·비밀 작업실, 비밀번호·TOTP·패스키."""

import json
import time

import pytest
from starlette.testclient import TestClient

from note_server.config import Settings
from note_server.gateway.accounts import MAX_FAILURES, Accounts
from note_server.gateway.mcp_app import build
from note_server.gateway.secret_lock import HOME, safe_next

from .test_intake import _app
from .test_mfa import ORIGIN, PW, SoftKey, _csrf, _enable, _now_code

NOTE = "A사 WAS 1 접속정보"


@pytest.fixture
def web(vault, tmp_path):
    """창구와 수집(비밀 작업실)이 같은 계정 파일을 쓰는 실제 배치."""
    intake, s = _app(vault, tmp_path)
    s2 = Settings(vault=vault.root, index_path=tmp_path / "idx.db", auth_mode="local", public_url=ORIGIN,
                  auth_db=s.auth_db, private_dir=tmp_path / "private")
    c = TestClient(build(s2, vault).streamable_http_app(), base_url=ORIGIN)
    c.post("/review/login", data={"username": "me", "password": PW}, follow_redirects=False)
    w = TestClient(intake.app(), base_url=ORIGIN)
    w.cookies.set("note_review", c.cookies["note_review"])
    return c, w, Accounts(s.auth_db)


def _set(c, *methods, password=PW):
    tok = _csrf(c.get("/notes/settings").text)
    return c.post("/notes/settings/security",
                  data={"csrf": tok, "action": "secret_lock", "password": password, "m": list(methods)})


def _url(c):
    return c.get("/notes/open", params={"title": NOTE}, follow_redirects=False).headers["location"]


def _unlock(c, how, **data):
    tok = _csrf(c.get("/review/unlock").text)
    return c.post("/review/unlock", data={"csrf": tok, "how": how, "next": HOME, **data}, follow_redirects=False)


def test_off_by_default(web):
    c, w, acc = web
    assert acc.get_user("me").secret_lock == ""
    r = c.get(_url(c), follow_redirects=False)
    assert r.status_code == 200 and "10.20.3.15" in r.text and "refresh" not in r.headers
    assert NOTE in w.get("/collect/secret").text
    page = c.get("/notes/settings").text
    assert '비밀 노트 열 때 인증 <span class="st">꺼짐' in page


def test_password_lock_covers_every_way_in(web):
    c, w, acc = web
    url = _url(c)
    csrf = w.get("/collect/secret/edit", params={"t": NOTE}).text.split('data-csrf="')[1].split('"')[0]
    assert "비밀번호가 맞지 않아요" in _set(c, "password", password="wrong").text and not acc.get_user("me").secret_lock
    assert "이제 비밀 노트를 열 때 인증해요" in _set(c, "password").text
    # 보기
    r = c.get(url, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/review/unlock?next=%2Fnotes%2Fsecret%3Fk%3D")
    r = c.get(url.replace("/notes/secret", "/notes/graph"), follow_redirects=False)  # 비밀 노트 가운데 그래프도 같다
    assert r.status_code == 303 and r.headers["location"].startswith("/review/unlock?next=%2Fnotes%2Fgraph%3Fk%3D")
    # 검색: 맞는 비밀 노트가 있는지도 보이지 않는다
    s = c.get("/notes", params={"q": "WAS 메모"}).text
    assert "인증하고 비밀 노트도 찾기" in s and "sec-search" not in s
    # 비밀 작업실: 모든 화면과 요청
    for path in ("/collect/secret", f"/collect/secret/edit?t={NOTE}"):
        r = w.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/review/unlock"), path
    for path in ("new", "action"):
        r = w.post(f"/collect/secret/{path}", data={"csrf": csrf, "title": "새 노트", "t": NOTE}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/review/unlock"), path
    for path in ("save", "ai", "ask"):
        r = w.post(f"/collect/secret/{path}", content="{}", headers={"X-CSRF": csrf})
        assert r.status_code == 423 and r.json()["unlock"].startswith("/review/unlock"), path
    # 틀리면 그대로, 맞으면 보던 곳으로
    page = c.get(r"/review/unlock", params={"next": url}).text
    assert "비밀번호" in page and "6자리" not in page and "패스키로 열기" not in page
    assert _unlock(c, "password", password="wrong").status_code == 401
    assert _unlock(c, "totp", code="123456").status_code == 400  # 고르지 않은 방법
    assert c.get(url, follow_redirects=False).status_code == 303
    ok = _unlock(c, "password", password=PW, next=url)
    assert ok.status_code == 303 and ok.headers["location"] == url
    r = c.get(url, follow_redirects=False)
    assert "10.20.3.15" in r.text and 0 < int(r.headers["refresh"]) <= 901
    assert "sec-search" in c.get("/notes", params={"q": "WAS 메모"}).text
    assert NOTE in w.get("/collect/secret").text
    # 다른 로그인은 따로 인증해야 한다
    c2 = TestClient(c.app, base_url=ORIGIN)
    c2.post("/review/login", data={"username": "me", "password": PW}, follow_redirects=False)
    assert c2.get(url, follow_redirects=False).status_code == 303
    # 시간이 지나면 다시 묻는다
    acc._x("update tokens set expires=? where kind='secret'", (time.time() - 1,))
    assert c.get(url, follow_redirects=False).status_code == 303
    assert w.get("/collect/secret", follow_redirects=False).status_code == 303
    # 끄면 다시 바로 열린다
    assert "묻지 않아요" in _set(c).text
    assert c.get(url, follow_redirects=False).status_code == 200


def test_workshop_use_extends_but_view_does_not(web):
    c, w, acc = web
    url = _url(c)
    _set(c, "password")
    _unlock(c, "password", password=PW)
    soon = time.time() + 60
    acc._x("update tokens set expires=? where kind='secret'", (soon,))
    c.get(url)
    assert acc._x("select expires from tokens where kind='secret'")[0][0] == soon
    w.get("/collect/secret")
    assert acc._x("select expires from tokens where kind='secret'")[0][0] > soon + 600


def test_totp_and_fallback(web):
    c, _, acc = web
    url = _url(c)
    assert "먼저 켜 주세요" in _set(c, "totp").text and not acc.get_user("me").secret_lock
    secret, codes = _enable(acc, "me")
    _set(c, "totp")
    page = c.get("/review/unlock").text
    assert "6자리" in page and 'name="password"' not in page
    assert _unlock(c, "password", password=PW).status_code == 400
    assert _unlock(c, "totp", code=_now_code(secret, 1)).status_code == 303
    assert c.get(url, follow_redirects=False).status_code == 200
    _set(c, "totp")  # 다시 저장하면 열린 것도 닫힌다
    for _ in range(MAX_FAILURES):
        assert _unlock(c, "totp", code="abcdef").status_code == 401
    assert _unlock(c, "totp", code=codes[0]).status_code == 429
    # TOTP를 끄면 잠금이 풀리는 게 아니라 비밀번호를 묻는다
    acc.totp_disable("me")
    assert c.get(url, follow_redirects=False).status_code == 303
    assert _unlock(c, "password", password=PW).status_code == 303


def test_passkey(web):
    c, w, acc = web
    h = {"Origin": ORIGIN}
    tok = _csrf(c.get("/notes/settings").text)
    o = c.post("/review/passkey/register/options", json={"csrf": tok, "password": PW}, headers=h).json()
    key = SoftKey()
    c.post("/review/passkey/register", json={"csrf": tok, "id": o["id"], "credential": key.create(o["options"])}, headers=h)
    assert c.post("/review/passkey/unlock/options", json={"csrf": tok}, headers=h).status_code == 403  # 안 켬
    _set(c, "passkey")
    page = c.get("/review/unlock").text
    assert "패스키로 열기" in page and "/review/passkey.js" in page and 'name="password"' not in page
    assert c.post("/review/passkey/unlock/options", json={}, headers=h).status_code == 401  # csrf 없음
    o = c.post("/review/passkey/unlock/options", json={"csrf": tok}, headers=h).json()
    assert len(o["options"]["allowCredentials"]) == 1
    # 로그인용 도전값으로는 열 수 없다
    lo = c.post("/review/passkey/options", json={}, headers=h).json()
    assert c.post("/review/passkey/unlock", json={"csrf": tok, "id": lo["id"], "credential": key.get(lo["options"])},
                  headers=h).status_code == 400
    r = c.post("/review/passkey/unlock", json={"csrf": tok, "id": o["id"], "credential": key.get(o["options"]),
                                               "next": "https://evil.example/"}, headers=h)
    assert r.json() == {"ok": True, "next": HOME}
    assert NOTE in w.get("/collect/secret").text
    # 남의 패스키로는 못 연다
    acc.add_user("kim", PW, "full", reviewer=True)
    acc._x("update passkeys set username='kim'")
    acc.passkey_add("me", "bWluZQ", b"k", 0, "내 것")
    _set(c, "passkey")
    o = c.post("/review/passkey/unlock/options", json={"csrf": tok}, headers=h).json()
    assert c.post("/review/passkey/unlock", json={"csrf": tok, "id": o["id"], "credential": key.get(o["options"])},
                  headers=h).status_code == 401
    assert w.post("/collect/secret/save", content=json.dumps({})).status_code == 423


def test_safe_next():
    assert safe_next("/notes/secret?k=k0123") == "/notes/secret?k=k0123"
    assert safe_next("/collect/secret/edit?t=%EA%B0%80") == "/collect/secret/edit?t=%EA%B0%80"
    for bad in ("", "//evil.example", "https://evil.example/notes", "/\\evil.example", "/review/logout", "notes",
                "/notes\r\nX: 1", "http://["):
        assert safe_next(bad) == HOME


def test_minutes(web):
    c, w, acc = web
    url = _url(c)
    assert acc.get_user("me").secret_minutes == 15

    def save(minutes):
        tok = _csrf(c.get("/notes/settings").text)
        return c.post("/notes/settings/security", data={"csrf": tok, "action": "secret_lock", "password": PW,
                                                        "m": ["password"], "minutes": minutes}).text

    def left():
        return acc._x("select expires from tokens where kind='secret'")[0][0] - time.time()

    assert '<option value="5" selected>5분' in save("5")
    assert "5분 동안 열려 있어요" in c.get("/review/unlock").text
    _unlock(c, "password", password=PW)
    assert 290 < left() <= 300 and int(c.get(url).headers["refresh"]) <= 301
    w.get("/collect/secret")
    assert 290 < left() <= 300  # 늘릴 때도 정한 시간만큼
    save("720")
    assert "로그아웃할 때까지 열려 있어요" in c.get("/review/unlock").text  # 바꾸면 다시 인증
    _unlock(c, "password", password=PW)
    assert left() > 11 * 3600
    assert "목록에서 골라" in save("99999") and acc.get_user("me").secret_minutes == 720
    _set(c)  # 껐다 켜도 고른 시간은 남는다
    assert acc.get_user("me").secret_minutes == 720
