"""패스키(WebAuthn) 로그인·등록. 웹 화면 전용(AI 앱 MCP 연결에는 쓰지 않는다).

- 패스키만으로 로그인한다(아이디·비밀번호·TOTP 없이). 대신 기기 잠금 확인(지문·얼굴·PIN)을 꼭 요구해
  패스키 하나가 '가진 것 + 아는 것/나 자신' 두 단계를 다 한다.
- 계정 이름 없이 고르는 방식(discoverable credential)이라 로그인 화면에 버튼 하나만 있다.
- 공개 주소(NOTE_PUBLIC_URL, https)에서만 된다. 브라우저가 주소(도메인)를 확인하기 때문이다.
"""

from __future__ import annotations

import base64
import hmac
import json
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .accounts import Accounts

RP_NAME = "NeuroNote"
MAX_BODY = 64 * 1024


def rp_of(public_url: str) -> tuple[str, str] | None:
    """(rp_id, origin). https 공개 주소(또는 시험용 localhost)일 때만."""
    u = urlsplit((public_url or "").strip())
    if not u.hostname or not (u.scheme == "https" or (u.scheme == "http" and u.hostname == "localhost")):
        return None
    return u.hostname, f"{u.scheme}://{u.netloc}"


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class PasskeyApp:
    def __init__(self, review):
        self.r = review
        self.acc: Accounts = review.accounts

    # --- 공통 ---
    def _ok_origin(self, request: Request) -> bool:
        return bool(self.r.rp) and request.headers.get("origin", "") == self.r.rp[1]

    @staticmethod
    def _err(msg: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"ok": False, "error": msg}, status_code=status, headers={"Cache-Control": "no-store"})

    async def _json(self, request: Request) -> dict | None:
        body = await request.body()
        if len(body) > MAX_BODY:
            return None
        try:
            d = json.loads(body or b"{}")
        except ValueError:
            return None
        return d if isinstance(d, dict) else None

    def _take(self, pid: str, kind: str) -> dict | None:
        """한 번만 쓰는 도전값(challenge). 꺼내면 지운다."""
        p = self.acc.load_pending(pid) if pid else None
        if not p or p[0] != kind:
            return None
        self.acc.drop_pending(pid)
        return p[1]

    # --- 로그인 ---
    async def login_options(self, request: Request) -> Response:
        from webauthn import generate_authentication_options, options_to_json
        from webauthn.helpers.structs import UserVerificationRequirement

        if not self._ok_origin(request):
            return self._err("이 주소에서는 패스키를 쓸 수 없어요.", 403)
        opts = generate_authentication_options(rp_id=self.r.rp[0],
                                               user_verification=UserVerificationRequirement.REQUIRED)
        pid = self.acc.save_pending("pk-login", {"challenge": _b64u(opts.challenge)}, ttl=300)
        return JSONResponse({"ok": True, "id": pid, "options": json.loads(options_to_json(opts))},
                            headers={"Cache-Control": "no-store"})

    async def login(self, request: Request) -> Response:
        from .review import NEXT_PAGES

        if not self._ok_origin(request):
            return self._err("이 주소에서는 패스키를 쓸 수 없어요.", 403)
        d = await self._json(request)
        if d is None:
            return self._err("잘못된 요청이에요.")
        user, bad = self._verify(d, "pk-login")
        if bad:
            return bad
        nxt = str(d.get("next", "/review"))
        nxt = nxt if nxt in NEXT_PAGES else "/review"
        return self.r.set_session(JSONResponse({"ok": True, "next": nxt}, headers={"Cache-Control": "no-store"}),
                                  request, user)

    def _verify(self, d: dict, kind: str, username: str = ""):
        """패스키 서명 확인: (계정, None) 또는 (None, 오류 응답). username을 주면 그 계정의 패스키만 받는다."""
        from webauthn import verify_authentication_response
        from webauthn.helpers import base64url_to_bytes

        ch = self._take(str(d.get("id", "")), kind)
        if not ch:
            return None, self._err("시간이 지났어요. 다시 눌러 주세요.")
        cred = d.get("credential") if isinstance(d.get("credential"), dict) else {}
        pk = self.acc.passkey(str(cred.get("id", "")))
        fail = "등록되지 않은 패스키예요. 설정에서 이 기기의 패스키를 추가했는지 확인해 주세요."
        if not pk or (username and pk["username"] != username):
            return None, self._err(fail, 401)
        try:
            v = verify_authentication_response(
                credential=cred, expected_challenge=base64url_to_bytes(ch["challenge"]),
                expected_rp_id=self.r.rp[0], expected_origin=self.r.rp[1],
                credential_public_key=pk["public_key"], credential_current_sign_count=pk["sign_count"],
                require_user_verification=True)
        except Exception:  # noqa: BLE001 - 서명·도전값·주소가 하나라도 틀리면 실패
            return None, self._err("패스키 확인에 실패했어요. 다시 해 주세요.", 401)
        handle = (cred.get("response") or {}).get("userHandle")
        if handle and not hmac.compare_digest(str(handle), _b64u(self.acc.webauthn_user_id(pk["username"]))):
            return None, self._err(fail, 401)
        user = self.acc.get_user(pk["username"])
        if not user or user.disabled or not user.reviewer:
            return None, self._err("로그인할 수 없는 계정이에요.", 403)
        self.acc.passkey_used(str(cred.get("id")), v.new_sign_count)
        return user, None

    # --- 비밀 노트 열 때(로그인한 사람의 재확인) ---
    async def _unlock_user(self, request: Request):
        """(계정, 요청 본문, 오류 응답)."""
        if not self._ok_origin(request):
            return None, {}, self._err("이 주소에서는 패스키를 쓸 수 없어요.", 403)
        d = await self._json(request) or {}
        user = self._session_user(request, d)
        if not user:
            return None, d, self._err("로그인이 풀렸거나 요청이 만료됐어요. 새로고침해 주세요.", 401)
        if "passkey" not in self.acc.secret_methods(user):
            return None, d, self._err("패스키로 열도록 설정하지 않았어요.", 403)
        return user, d, None

    async def unlock_options(self, request: Request) -> Response:
        from webauthn import generate_authentication_options, options_to_json
        from webauthn.helpers import base64url_to_bytes
        from webauthn.helpers.structs import PublicKeyCredentialDescriptor, UserVerificationRequirement

        user, _, bad = await self._unlock_user(request)
        if bad:
            return bad
        opts = generate_authentication_options(
            rp_id=self.r.rp[0], user_verification=UserVerificationRequirement.REQUIRED,
            allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(p["id"]))
                               for p in self.acc.passkeys(user.username)])
        pid = self.acc.save_pending(f"pk-secret:{user.username}", {"challenge": _b64u(opts.challenge)}, ttl=300)
        return JSONResponse({"ok": True, "id": pid, "options": json.loads(options_to_json(opts))},
                            headers={"Cache-Control": "no-store"})

    async def unlock(self, request: Request) -> Response:
        from .review import COOKIE
        from .secret_lock import safe_next

        user, d, bad = await self._unlock_user(request)
        if bad:
            return bad
        _, bad = self._verify(d, f"pk-secret:{user.username}", user.username)
        if bad:
            return bad
        self.acc.open_secret(request.cookies.get(COOKIE, ""), user.username)
        return JSONResponse({"ok": True, "next": safe_next(str(d.get("next", "")))}, headers={"Cache-Control": "no-store"})

    # --- 등록(설정 화면) ---
    def _session_user(self, request: Request, d: dict):
        from .review import COOKIE

        sid = request.cookies.get(COOKIE, "")
        user = self.acc.session_user(sid)
        if not user or not self.r._check_csrf(sid, d):
            return None
        return user

    async def register_options(self, request: Request) -> Response:
        from webauthn import generate_registration_options, options_to_json
        from webauthn.helpers.structs import (
            AuthenticatorSelectionCriteria,
            PublicKeyCredentialDescriptor,
            ResidentKeyRequirement,
            UserVerificationRequirement,
        )
        from webauthn.helpers import base64url_to_bytes

        from .accounts import client_ip

        if not self._ok_origin(request):
            return self._err("패스키는 공개 주소로 접속했을 때만 추가할 수 있어요.", 403)
        d = await self._json(request)
        user = self._session_user(request, d or {})
        if not user:
            return self._err("로그인이 풀렸거나 요청이 만료됐어요. 새로고침해 주세요.", 401)
        if not self.acc.confirm_password(user.username, str(d.get("password", "")), client_ip(request)):
            return self._err("비밀번호가 맞지 않아요.", 401)
        opts = generate_registration_options(
            rp_id=self.r.rp[0], rp_name=RP_NAME, user_name=user.username, user_display_name=user.display,
            user_id=self.acc.webauthn_user_id(user.username),
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED),
            exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(p["id"]))
                                 for p in self.acc.passkeys(user.username)])
        pid = self.acc.save_pending(f"pk-reg:{user.username}", {"challenge": _b64u(opts.challenge)}, ttl=300)
        return JSONResponse({"ok": True, "id": pid, "options": json.loads(options_to_json(opts))},
                            headers={"Cache-Control": "no-store"})

    async def register(self, request: Request) -> Response:
        from webauthn import verify_registration_response
        from webauthn.helpers import base64url_to_bytes

        if not self._ok_origin(request):
            return self._err("패스키는 공개 주소로 접속했을 때만 추가할 수 있어요.", 403)
        d = await self._json(request)
        user = self._session_user(request, d or {})
        if not user:
            return self._err("로그인이 풀렸거나 요청이 만료됐어요. 새로고침해 주세요.", 401)
        ch = self._take(str(d.get("id", "")), f"pk-reg:{user.username}")
        if not ch:
            return self._err("시간이 지났어요. 다시 해 주세요.")
        cred = d.get("credential") if isinstance(d.get("credential"), dict) else {}
        try:
            v = verify_registration_response(
                credential=cred, expected_challenge=base64url_to_bytes(ch["challenge"]),
                expected_rp_id=self.r.rp[0], expected_origin=self.r.rp[1], require_user_verification=True)
        except Exception:  # noqa: BLE001
            return self._err("패스키를 확인하지 못했어요. 다시 해 주세요.")
        cid = _b64u(v.credential_id)
        if self.acc.passkey(cid):
            return self._err("이미 등록된 패스키예요.")
        self.acc.passkey_add(user.username, cid, v.credential_public_key, v.sign_count, str(d.get("name", "")))
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    async def script(self, request: Request) -> Response:
        return Response(PASSKEY_JS, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    def mount(self, server) -> None:
        server.custom_route("/review/passkey.js", methods=["GET"], include_in_schema=False)(self.script)
        server.custom_route("/review/passkey/options", methods=["POST"], include_in_schema=False)(self.login_options)
        server.custom_route("/review/passkey/login", methods=["POST"], include_in_schema=False)(self.login)
        server.custom_route("/review/passkey/unlock/options", methods=["POST"], include_in_schema=False)(self.unlock_options)
        server.custom_route("/review/passkey/unlock", methods=["POST"], include_in_schema=False)(self.unlock)
        server.custom_route("/review/passkey/register/options", methods=["POST"],
                            include_in_schema=False)(self.register_options)
        server.custom_route("/review/passkey/register", methods=["POST"], include_in_schema=False)(self.register)


PASSKEY_JS = r"""(function () {
  "use strict";
  var enc = function (buf) {
    var b = new Uint8Array(buf), s = "";
    for (var i = 0; i < b.length; i++) s += String.fromCharCode(b[i]);
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  };
  var dec = function (s) {
    s = s.replace(/-/g, "+").replace(/_/g, "/");
    while (s.length % 4) s += "=";
    var bin = atob(s), out = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out.buffer;
  };
  var ids = function (list) { (list || []).forEach(function (c) { c.id = dec(c.id); }); };
  var asJSON = function (c) {
    var r = c.response, o = { id: c.id, rawId: enc(c.rawId), type: c.type,
      clientExtensionResults: c.getClientExtensionResults ? c.getClientExtensionResults() : {},
      response: { clientDataJSON: enc(r.clientDataJSON) } };
    if (c.authenticatorAttachment) o.authenticatorAttachment = c.authenticatorAttachment;
    if (r.attestationObject) {
      o.response.attestationObject = enc(r.attestationObject);
      if (r.getTransports) o.response.transports = r.getTransports();
    }
    if (r.authenticatorData) {
      o.response.authenticatorData = enc(r.authenticatorData);
      o.response.signature = enc(r.signature);
      if (r.userHandle) o.response.userHandle = enc(r.userHandle);
    }
    return o;
  };
  var post = function (url, body) {
    return fetch(url, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body) }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (j) {
        if (!res.ok || !j.ok) throw new Error(j.error || "요청이 실패했어요. 잠시 뒤 다시 해 주세요.");
        return j;
      });
    });
  };
  var why = function (e) {
    if (e && (e.name === "NotAllowedError" || e.name === "AbortError")) return "취소했거나 시간이 지났어요.";
    if (e && e.name === "InvalidStateError") return "이 기기에는 이미 이 계정의 패스키가 있어요.";
    return (e && e.message) || "패스키를 쓰지 못했어요.";
  };
  var ok = !!(window.PublicKeyCredential && navigator.credentials);

  var login = document.querySelector("[data-passkey-login]");
  if (login && ok && location.origin === login.getAttribute("data-origin")) {
    var box = document.querySelector("[data-passkey-box]"), msg = document.querySelector("[data-passkey-msg]");
    if (box) box.hidden = false;
    var url = login.getAttribute("data-url") || "/review/passkey/login", csrf = login.getAttribute("data-csrf") || "";
    var no = document.querySelector("[data-passkey-no]");
    if (no) no.hidden = true;
    login.addEventListener("click", function () {
      login.disabled = true;
      if (msg) msg.hidden = true;
      post(csrf ? url + "/options" : "/review/passkey/options", { csrf: csrf }).then(function (o) {
        ids(o.options.allowCredentials);
        o.options.challenge = dec(o.options.challenge);
        return navigator.credentials.get({ publicKey: o.options }).then(function (c) {
          return post(url, { csrf: csrf, id: o.id, credential: asJSON(c), next: login.getAttribute("data-next") });
        });
      }).then(function (r) { location.href = r.next; }).catch(function (e) {
        login.disabled = false;
        if (msg) { msg.textContent = why(e); msg.hidden = false; }
      });
    });
  }

  var add = document.querySelector("form[data-passkey-add]");
  if (add) {
    var amsg = add.querySelector("[data-passkey-msg]");
    if (!ok || location.origin !== add.getAttribute("data-origin")) {
      if (amsg) { amsg.textContent = ok ? "패스키는 " + add.getAttribute("data-origin") + " 주소로 접속했을 때만 추가할 수 있어요."
        : "이 브라우저는 패스키를 지원하지 않아요."; amsg.hidden = false; }
      add.querySelector("button").disabled = true;
    }
    add.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var btn = add.querySelector("button"), f = new FormData(add), csrf = f.get("csrf");
      btn.disabled = true;
      if (amsg) amsg.hidden = true;
      post("/review/passkey/register/options", { csrf: csrf, password: f.get("password") }).then(function (o) {
        var p = o.options;
        p.challenge = dec(p.challenge);
        p.user.id = dec(p.user.id);
        ids(p.excludeCredentials);
        return navigator.credentials.create({ publicKey: p }).then(function (c) {
          return post("/review/passkey/register", { csrf: csrf, id: o.id, credential: asJSON(c), name: f.get("name") });
        });
      }).then(function () {
        location.href = "/notes/settings?at=security&ok=" + encodeURIComponent("패스키를 추가했어요.") + "#security";
      }).catch(function (e) {
        btn.disabled = false;
        if (amsg) { amsg.textContent = why(e); amsg.hidden = false; }
      });
    });
  }
})();
"""
