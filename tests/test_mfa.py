"""2단계 인증: TOTP(웹·수집·MCP 로그인)와 패스키(WebAuthn) 로그인·등록."""

import base64
import hashlib
import json
import re
import struct
import time

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from starlette.testclient import TestClient

from note_server.config import Settings
from note_server.gateway import mfa
from note_server.gateway.accounts import MAX_FAILURES, Accounts
from note_server.gateway.mcp_app import build

PW = "correct horse battery"
ORIGIN = "http://localhost"


def _now_code(secret: str, offset: int = 0) -> str:
    return mfa.code_at(secret, int(time.time() // mfa.STEP) + offset)


def test_totp_rfc6238_vector():
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert mfa.code_at(secret, 59 // 30) == "287082"  # RFC 6238 부록 B, 8자리 94287082의 끝 6자리
    assert mfa.match_step(secret, "287082", now=59) == 1
    assert mfa.match_step(secret, "287082", last_step=1, now=59) is None  # 한 번 쓴 코드는 다시 안 됨
    assert mfa.match_step(secret, "28708", now=59) is None


def _enable(acc: Accounts, name: str) -> tuple[str, list[str]]:
    pid, secret = acc.totp_setup(name)
    with pytest.raises(ValueError):
        acc.totp_enable(name, pid, "000000" if _now_code(secret) != "000000" else "111111")
    codes = acc.totp_enable(name, pid, _now_code(secret))
    return secret, codes


def test_accounts_totp(tmp_path):
    acc = Accounts(tmp_path / "auth.sqlite3")
    acc.add_user("me", PW, "full", reviewer=True)
    u = acc.get_user("me")
    assert not u.totp and not acc.needs_totp(u, mcp=True)
    secret, codes = _enable(acc, "me")
    u = acc.get_user("me")
    assert u.totp and u.totp_web and acc.needs_totp(u, mcp=False) and acc.needs_totp(u, mcp=True)
    assert len(codes) == 10 and acc.recovery_left("me") == 10
    assert not acc.check_totp("me", _now_code(secret))  # 켤 때 쓴 코드 재사용 안 됨
    assert acc.check_totp("me", _now_code(secret, 1))
    assert acc.check_totp("me", codes[0].upper().replace("-", " "))  # 복구 코드: 대소문자·구분자 무시
    assert not acc.check_totp("me", codes[0]) and acc.recovery_left("me") == 9
    acc.set_totp_web("me", False)
    u = acc.get_user("me")
    assert not acc.needs_totp(u, mcp=False) and acc.needs_totp(u, mcp=True)  # MCP는 항상
    # 2단계 표: 다른 곳(where)에서는 못 쓰고, 틀리면 잠긴다
    tok = acc.begin_mfa("me", "web")
    assert acc.finish_mfa(tok, "mcp:x", codes[1]) == (None, "expired")
    for _ in range(MAX_FAILURES):
        assert acc.finish_mfa(tok, "web", "000000")[1] == "invalid"
    assert acc.finish_mfa(tok, "web", codes[1]) == (None, "locked")
    acc.totp_disable("me")
    assert not acc.get_user("me").totp and acc.recovery_left("me") == 0


def _client(vault, tmp_path):
    s = Settings(vault=vault.root, index_path=tmp_path / "idx.db", auth_mode="local",
                 public_url=ORIGIN, auth_db=tmp_path / "auth.sqlite3")
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    app = build(s, vault).streamable_http_app()
    return TestClient(app, base_url=ORIGIN), acc


def _csrf(text):
    return re.search(r'name="csrf" value="([^"]+)"', text).group(1)


def _mfa(text):
    return re.search(r'name="mfa" value="([^"]+)"', text).group(1)


def test_web_login_with_totp_and_settings(vault, tmp_path):
    c, acc = _client(vault, tmp_path)
    # 설정 화면에서 켜기: 비밀번호 확인 → QR → 코드
    assert c.post("/review/login", data={"username": "me", "password": PW, "next": "/notes/settings"},
                  follow_redirects=False).status_code == 303
    page = c.get("/notes/settings").text
    assert "로그인 보안" in page and "TOTP 켜기" in page and "패스키 추가" in page
    tok = _csrf(page)
    bad = c.post("/notes/settings/security", data={"csrf": tok, "action": "totp_start", "password": "wrong"})
    assert "비밀번호가 맞지 않아요" in bad.text
    r = c.post("/notes/settings/security", data={"csrf": tok, "action": "totp_start", "password": PW})
    assert "<svg" in r.text and "직접 넣는 키" in r.text
    pid = re.search(r'name="pid" value="([^"]+)"', r.text).group(1)
    secret = acc.totp_setup_secret("me", pid)
    done = c.post("/notes/settings/security", data={"csrf": tok, "action": "totp_enable", "pid": pid,
                                                     "code": _now_code(secret)})
    assert "복구 코드" in done.text and len(re.findall(r"<span>[a-z0-9]{5}-[a-z0-9]{5}</span>", done.text)) == 10
    assert acc.get_user("me").totp
    # 새 브라우저: 비밀번호 다음에 6자리
    c2 = TestClient(c.app, base_url=ORIGIN)
    step1 = c2.post("/review/login", data={"username": "me", "password": PW, "next": "/notes"}, follow_redirects=False)
    assert step1.status_code == 200 and "2단계 인증" in step1.text and "note_review" not in step1.headers.get("set-cookie", "")
    m = _mfa(step1.text)
    wrong = c2.post("/review/login", data={"mfa": m, "code": "abcdef", "next": "/notes"}, follow_redirects=False)
    assert wrong.status_code == 401 and "코드가 맞지 않아요" in wrong.text
    ok = c2.post("/review/login", data={"mfa": m, "code": _now_code(secret, 1), "next": "/notes"},
                 follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/notes" and "note_review=" in ok.headers["set-cookie"]
    again = c2.post("/review/login", data={"mfa": m, "code": _now_code(secret, 1)}, follow_redirects=False)
    assert "시간이 지났어요" in again.text  # 2단계 표는 한 번만
    # 웹에서는 묻지 않기 → 비밀번호만
    c.post("/notes/settings/security", data={"csrf": tok, "action": "totp_web", "on": "0"})
    c3 = TestClient(c.app, base_url=ORIGIN)
    assert c3.post("/review/login", data={"username": "me", "password": PW}, follow_redirects=False).status_code == 303


def test_mcp_login_always_asks_totp(vault, tmp_path):
    c, acc = _client(vault, tmp_path)
    secret, _ = _enable(acc, "me")
    acc.set_totp_web("me", False)  # 웹 옵션과 상관없이 MCP는 묻는다
    acc.save_client("cli", {"client_id": "cli", "redirect_uris": ["http://localhost:9/cb"], "client_name": "Claude"})
    pid = acc.save_pending("cli", {"redirect_uri": "http://localhost:9/cb", "state": "s", "code_challenge": "x" * 43,
                                   "redirect_uri_provided_explicitly": True, "scopes": []})
    r = c.post("/login", data={"req": pid, "username": "me", "password": PW, "action": "login"}, follow_redirects=False)
    assert r.status_code == 200 and "6자리" in r.text and "패스키" not in r.text
    m = _mfa(r.text)
    assert c.post("/login", data={"req": pid, "mfa": m, "code": "000001" if _now_code(secret, 1) != "000001" else "000002",
                                  "action": "login"}, follow_redirects=False).status_code == 401
    ok = c.post("/login", data={"req": pid, "mfa": m, "code": _now_code(secret, 1), "action": "login"},
                follow_redirects=False)
    assert ok.status_code == 302 and ok.headers["location"].startswith("http://localhost:9/cb?code=")


def test_admin_resets_second_factors(vault, tmp_path):
    c, acc = _client(vault, tmp_path)
    acc.set_admin("me", True)
    acc.add_user("kim", PW, "full", reviewer=True)
    _enable(acc, "kim")
    acc.passkey_add("kim", "cred-1", b"k", 0, "폰")
    c.post("/review/login", data={"username": "me", "password": PW}, follow_redirects=False)
    page = c.get("/admin/user", params={"u": "kim"}).text
    assert "TOTP 끄기" in page and "패스키 1개" in page
    tok = _csrf(page)
    c.post("/admin/user", data={"csrf": tok, "u": "kim", "action": "totp_reset"})
    c.post("/admin/user", data={"csrf": tok, "u": "kim", "action": "passkey_clear"})
    assert not acc.get_user("kim").totp and acc.passkeys("kim") == []


# --- 패스키: 소프트웨어 인증기로 실제 WebAuthn 검증을 거친다 ---
def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class SoftKey:
    def __init__(self, rp_id: str = "localhost", origin: str = ORIGIN):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = b"soft-" + bytes(range(11))
        self.rp_hash = hashlib.sha256(rp_id.encode()).digest()
        self.origin = origin
        self.count = 0
        self.user_handle = b""

    def create(self, options: dict) -> dict:
        self.user_handle = _d(options["user"]["id"])
        n = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        auth = (self.rp_hash + bytes([0x45]) + struct.pack(">I", 0) + bytes(16)
                + struct.pack(">H", len(self.cred_id)) + self.cred_id + cose)
        cdj = json.dumps({"type": "webauthn.create", "challenge": options["challenge"], "origin": self.origin}).encode()
        return {"id": _b64u(self.cred_id), "rawId": _b64u(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": _b64u(cdj),
                             "attestationObject": _b64u(cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth}))}}

    def get(self, options: dict, uv: bool = True) -> dict:
        self.count += 1
        auth = self.rp_hash + bytes([0x05 if uv else 0x01]) + struct.pack(">I", self.count)
        cdj = json.dumps({"type": "webauthn.get", "challenge": options["challenge"], "origin": self.origin}).encode()
        sig = self.key.sign(auth + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": _b64u(self.cred_id), "rawId": _b64u(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": _b64u(cdj), "authenticatorData": _b64u(auth), "signature": _b64u(sig),
                             "userHandle": _b64u(self.user_handle)}}


def test_passkey_register_and_login(vault, tmp_path):
    c, acc = _client(vault, tmp_path)
    h = {"Origin": ORIGIN}
    c.post("/review/login", data={"username": "me", "password": PW}, follow_redirects=False)
    tok = _csrf(c.get("/notes/settings").text)
    assert c.post("/review/passkey/register/options", json={"csrf": tok, "password": "wrong"}, headers=h).status_code == 401
    assert c.post("/review/passkey/register/options", json={"csrf": tok, "password": PW},
                  headers={"Origin": "https://evil.example"}).status_code == 403
    o = c.post("/review/passkey/register/options", json={"csrf": tok, "password": PW}, headers=h).json()
    assert o["options"]["authenticatorSelection"]["residentKey"] == "required"
    assert o["options"]["authenticatorSelection"]["userVerification"] == "required"
    key = SoftKey()
    reg = c.post("/review/passkey/register", json={"csrf": tok, "id": o["id"], "credential": key.create(o["options"]),
                                                   "name": "테스트 기기"}, headers=h)
    assert reg.json() == {"ok": True}
    assert [p["name"] for p in acc.passkeys("me")] == ["테스트 기기"]
    assert "테스트 기기" in c.get("/notes/settings").text

    # 새 브라우저: 패스키만으로 로그인(TOTP가 켜져 있어도 묻지 않음)
    _enable(acc, "me")
    c2 = TestClient(c.app, base_url=ORIGIN)
    login = c2.get("/notes").text
    assert "패스키로 로그인" in login and "/review/passkey.js" in login
    lo = c2.post("/review/passkey/options", json={}, headers=h).json()
    r = c2.post("/review/passkey/login", json={"id": lo["id"], "credential": key.get(lo["options"]), "next": "/notes"},
                headers=h)
    assert r.json() == {"ok": True, "next": "/notes"} and "note_review=" in r.headers["set-cookie"]
    assert "로그인 보안" in c2.get("/notes/settings").text
    # 도전값 재사용·기기 잠금 확인(UV) 없는 서명·다른 주소는 거부
    assert c2.post("/review/passkey/login", json={"id": lo["id"], "credential": key.get(lo["options"])},
                   headers=h).status_code == 400
    lo = c2.post("/review/passkey/options", json={}, headers=h).json()
    assert c2.post("/review/passkey/login", json={"id": lo["id"], "credential": key.get(lo["options"], uv=False)},
                   headers=h).status_code == 401
    assert c2.post("/review/passkey/options", json={}, headers={"Origin": "http://127.0.0.1"}).status_code == 403
    # 지운 패스키는 못 씀
    acc.passkey_clear("me")
    lo = c2.post("/review/passkey/options", json={}, headers=h).json()
    assert c2.post("/review/passkey/login", json={"id": lo["id"], "credential": key.get(lo["options"])},
                   headers=h).status_code == 401


def test_collect_login_asks_totp(vault, tmp_path):
    from .test_intake import _app

    app, s = _app(vault, tmp_path)
    acc = Accounts(s.auth_db)
    secret, _ = _enable(acc, "me")
    c = TestClient(app.app(), base_url=ORIGIN)
    assert "패스키로 로그인" in c.get("/collect").text
    r = c.post("/collect/login", data={"username": "me", "password": PW}, follow_redirects=False)
    assert r.status_code == 200 and "2단계 인증" in r.text and 'action="/collect/login"' in r.text
    ok = c.post("/collect/login", data={"mfa": _mfa(r.text), "code": _now_code(secret, 1)}, follow_redirects=False)
    assert ok.status_code == 303 and "note_review=" in ok.headers["set-cookie"]
