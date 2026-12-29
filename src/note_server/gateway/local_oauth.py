"""NOTE_AUTH=local: 서버가 직접 OAuth 인가 서버가 된다. 로그인은 ID/PW.

Claude 앱 같은 MCP 클라이언트는 표준 OAuth(동적 등록, PKCE)로 붙고,
인가 단계에서 이 서버의 /login 화면이 뜬다. 코드·PKCE·redirect_uri 검사는 SDK가 한다.
나중에 authentik을 붙이면 /login 화면에 외부 로그인 버튼을 더하고,
돌아온 계정을 accounts.identities 로 내 계정에 연결한다.
"""

from __future__ import annotations

import html
import secrets
import time

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .accounts import DEVICE_COOKIE, Accounts, client_ip, set_device_cookie


class _Client(OAuthClientInformationFull):
    """여러 클라이언트(Claude, ChatGPT, Gemini CLI)와 맞추기 위한 완화.

    - 범위(scope): 등록 때 말하지 않은 범위(openid, offline_access 등)를 나중에 요청해도 받는다.
      이 서버는 범위로 권한을 나누지 않는다. 권한은 계정 등급이 정한다.
    - 루프백 주소: CLI 도구는 실행마다 다른 포트를 쓴다. RFC 8252 7.3에 따라
      http://localhost·127.0.0.1 주소는 포트만 다르면 같은 주소로 본다.
    """

    def validate_scope(self, requested_scope):
        return requested_scope.split() if requested_scope else None

    def validate_redirect_uri(self, redirect_uri):
        if redirect_uri is not None and self.redirect_uris and redirect_uri not in self.redirect_uris:
            for r in self.redirect_uris:
                if (redirect_uri.scheme == r.scheme == "http" and redirect_uri.host in _LOOPBACK
                        and r.host == redirect_uri.host and (r.path or "/") == (redirect_uri.path or "/")):
                    return redirect_uri
        return super().validate_redirect_uri(redirect_uri)


_LOOPBACK = {"localhost", "127.0.0.1", "[::1]", "::1"}

# 토큰은 요청마다 DB에서 확인하므로 연결을 끊거나 비밀번호를 바꾸면 남은 시간과 관계없이 바로 막힌다.
# 1시간이면 갱신이 잦고, 갱신을 빠뜨리는 앱은 그때마다 다시 연결해야 했다(2026-12-29).
ACCESS_TTL = 7 * 24 * 3600
REFRESH_TTL = 30 * 24 * 3600
RETRY_TTL = 24 * 3600  # 새 토큰이 한 번도 쓰이지 않았으면 옛 refresh로 다시 받을 수 있는 시간
OVERLAP = 60  # 새 토큰이 쓰인 뒤 옛 refresh를 더 받는 시간(함께 갱신한 요청)
OLD_ACCESS = 3600  # 갱신한 뒤 옛 access 토큰이 남는 시간


class LocalOAuthProvider:
    def __init__(self, accounts: Accounts, public_url: str):
        self.accounts = accounts
        self.public_url = public_url.rstrip("/")
        self.logins = None  # 새 AI 앱 알림(LoginAlerts). mcp_app이 넣는다

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        info = self.accounts.load_client(client_id)
        return _Client.model_validate(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.accounts.save_client(client_info.client_id, client_info.model_dump(mode="json", exclude_none=True))

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        pid = self.accounts.save_pending(client.client_id, params.model_dump(mode="json"))
        return f"{self.public_url}/login?req={pid}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        d = self.accounts.load_code(authorization_code)
        if not d or d["client_id"] != client.client_id:
            return None
        return AuthorizationCode(code=authorization_code, **d)

    def _issue(self, client_id: str, username: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = time.time()
        self.accounts.save_token(access, "access", client_id, username, scopes, resource, now + ACCESS_TTL, refresh)
        self.accounts.save_token(refresh, "refresh", client_id, username, scopes, resource, now + REFRESH_TTL, access)
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh,
                          scope=" ".join(scopes) or None)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        self.accounts.drop_code(authorization_code.code)
        user = self.accounts.get_user(authorization_code.subject or "")
        if user and self.accounts.link_app(user.username, client.client_id) and user.reviewer and self.logins:
            self.logins.app(user, client.client_id, self.accounts.app_name(client.client_id))
        return self._issue(client.client_id, authorization_code.subject or "", authorization_code.scopes,
                           authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        d = self.accounts.load_token(refresh_token, "refresh")
        d = d or self.accounts.load_token(refresh_token, "retired")
        if not d or d["client_id"] != client.client_id or not self._active(d["username"]):
            why = "없거나 기한이 지난 토큰" if not d else "다른 앱의 토큰" if d["client_id"] != client.client_id else "멈춘 계정"
            print(f"[MCP 토큰 갱신 거부] {self.accounts.app_name(client.client_id)}: {why}", flush=True)
            return None
        return RefreshToken(token=refresh_token, client_id=d["client_id"], scopes=d["scopes"],
                            expires_at=int(d["expires"]) if d["expires"] else None,
                            resource=d["resource"], subject=d["username"])

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        new = self._issue(client.client_id, refresh_token.subject or "", scopes or refresh_token.scopes,
                          refresh_token.resource)
        now = time.time()
        self.accounts.retire_token(refresh_token.token, new.access_token, now + RETRY_TTL, now + OLD_ACCESS)
        return new

    async def load_access_token(self, token: str) -> AccessToken | None:
        d = self.accounts.load_token(token, "access")
        if not d or not self._active(d["username"]):
            return None
        self.accounts.settle_token(token, time.time() + OVERLAP)
        self.accounts.touch_app(d["username"], d["client_id"])
        return AccessToken(token=token, client_id=d["client_id"], scopes=d["scopes"],
                           expires_at=int(d["expires"]) if d["expires"] else None,
                           resource=d["resource"], subject=d["username"])

    async def revoke_token(self, token) -> None:
        self.accounts.drop_token(token.token)

    def _active(self, username: str) -> bool:
        u = self.accounts.get_user(username)
        return bool(u and not u.disabled)

    # --- 로그인 화면 ---
    async def login(self, request: Request) -> Response:
        if request.method == "GET":
            pid = request.query_params.get("req", "")
            return self._page(pid, "")
        form = await request.form()
        pid = str(form.get("req", ""))
        pending = self.accounts.load_pending(pid)
        if not pending:
            return self._page("", "로그인 요청이 만료됐습니다. 앱에서 다시 연결해 주세요.", status=400)
        client_id, params = pending
        if form.get("action") == "cancel":
            self.accounts.drop_pending(pid)
            return RedirectResponse(construct_redirect_uri(params["redirect_uri"], error="access_denied",
                                                           state=params.get("state"), iss=self.public_url), status_code=302)
        ip, dev = client_ip(request), request.cookies.get(DEVICE_COOKIE, "")
        mfa = str(form.get("mfa", ""))
        if mfa:  # 2단계: 인증 앱 코드(TOTP를 등록한 계정은 AI 앱 연결 때 항상 묻는다)
            user, why = self.accounts.finish_mfa(mfa, f"mcp:{pid}", str(form.get("code", "")), ip, dev)
            if why == "expired":
                return self._page(pid, "시간이 지났어요. 아이디·비밀번호부터 다시 넣어 주세요.", status=401)
            if not user:
                return self._page(pid, "코드를 너무 많이 틀려 10분 동안 잠겼습니다." if why == "locked"
                                  else "코드가 맞지 않아요. 인증 앱에 지금 보이는 6자리를 넣어 주세요.", status=401, mfa=mfa)
        else:
            user, why = self.accounts.authenticate(str(form.get("username", "")).strip(),
                                                   str(form.get("password", "")), ip, dev)
            if not user:
                msg = ("로그인 실패가 많아 10분 동안 잠겼습니다." if why == "locked"
                       else "아이디나 비밀번호가 맞지 않습니다.")
                return self._page(pid, msg, status=401)
            if self.accounts.needs_totp(user, mcp=True):
                return self._page(pid, "", mfa=self.accounts.begin_mfa(user.username, f"mcp:{pid}"))
        if user.must_change:  # 임시 비밀번호로는 AI 앱을 연결하지 않는다
            return self._page(pid, f"먼저 {self.public_url}/notes 에 로그인해 새 비밀번호를 정한 뒤, "
                              "여기에 새 비밀번호를 넣어 주세요.", status=403)
        code = secrets.token_urlsafe(32)
        self.accounts.save_code(code, {
            "scopes": params.get("scopes") or [],
            "expires_at": time.time() + 300,
            "client_id": client_id,
            "code_challenge": params["code_challenge"],
            "redirect_uri": params["redirect_uri"],
            "redirect_uri_provided_explicitly": params["redirect_uri_provided_explicitly"],
            "resource": params.get("resource"),
            "subject": user.username,
        })
        self.accounts.drop_pending(pid)
        r = RedirectResponse(construct_redirect_uri(params["redirect_uri"], code=code, state=params.get("state"),
                                                    iss=self.public_url),
                             status_code=302)
        set_device_cookie(r, self.accounts, request, user.username, self.public_url.startswith("https://"))
        return r

    def _page(self, pid: str, error: str, status: int = 200, mfa: str = "") -> Response:
        if not self.accounts.has_users():
            error, status, pid = (f"아직 계정이 없습니다. 먼저 {self.public_url.rstrip('/')}/setup 에서 "
                                  "관리자 계정을 만든 뒤 앱에서 다시 연결해 주세요."), 503, ""
        pending = self.accounts.load_pending(pid) if pid else None
        if not pending and not error:
            error, status = "로그인 요청이 없거나 만료됐습니다. 앱에서 다시 연결해 주세요.", 400
        client = self.accounts.load_client(pending[0]) if pending else None
        name = html.escape((client or {}).get("client_name") or (pending[0] if pending else ""))
        redirect = html.escape(pending[1]["redirect_uri"]) if pending else ""
        fields = (f"""<input type="hidden" name="mfa" value="{html.escape(mfa)}">
  <label>인증 앱의 6자리 코드<input name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="12" required autofocus></label>
  <p class="who"><small>휴대폰을 잃어버렸으면 복구 코드(xxxxx-xxxxx)를 넣어도 돼요. 5분 안에 넣어 주세요.</small></p>"""
                  if mfa else """
  <label>아이디<input name="username" autocomplete="username" required autofocus></label>
  <label>비밀번호<input name="password" type="password" autocomplete="current-password" required></label>""")
        form = "" if not pending else f"""
<p class="who"><b>{name}</b> 앱이 노트 서버 접근을 요청합니다.<br><small>돌아갈 주소: {redirect}</small></p>
<form method="post" action="/login">
  <input type="hidden" name="req" value="{html.escape(pid)}">{fields}
  <button name="action" value="login" type="submit">{"확인하고 허용" if mfa else "로그인하고 허용"}</button>
  <button name="action" value="cancel" type="submit" formnovalidate class="ghost">거부</button>
</form>"""
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>로그인 · NeuroNote</title>
<style>
:root{{color-scheme:light dark;--bg:#f6f6f4;--card:#fff;--fg:#1d1d1b;--mut:#6b6b66;--line:#d9d9d4;--acc:#2f5d50;--err:#a33}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161615;--card:#20201e;--fg:#ececea;--mut:#a3a39d;--line:#3a3a37;--acc:#7fb8a6;--err:#e88}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;padding:16px;box-sizing:border-box}}
main{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:24px;width:100%;max-width:360px;box-sizing:border-box}}
h1{{font-size:20px;margin:0 0 12px}} .who{{color:var(--mut);font-size:14px;word-break:break-all}}
label{{display:block;margin:12px 0;font-size:14px}} input{{display:block;width:100%;box-sizing:border-box;margin-top:4px;padding:10px;border:1px solid var(--line);border-radius:8px;background:transparent;color:inherit;font:inherit}}
button{{width:100%;padding:10px;margin-top:8px;border:0;border-radius:8px;background:var(--acc);color:var(--card);font:inherit;cursor:pointer}}
button.ghost{{background:transparent;color:var(--mut);border:1px solid var(--line)}} .err{{color:var(--err)}}
</style></head><body><main><h1>노트 서버 로그인</h1>{err}{form}</main></body></html>"""
        return HTMLResponse(body, status_code=status, headers={
            "X-Frame-Options": "DENY", "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
        })
