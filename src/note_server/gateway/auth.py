"""OAuth 토큰 검증과 에이전트 식별.

창구는 토큰을 발급하지 않는다. authentik이 발급한 JWT를 JWKS로 검증하고,
토큰의 클레임을 agents.yaml 규칙에 맞춰 에이전트 이름과 등급으로 바꾼다.
"""

from __future__ import annotations

import hmac
from urllib.parse import parse_qs

import anyio
import jwt
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken

from ..config import Settings
from ..core.actors import account_ai, ai_app
from ..core.errors import NoteError
from ..core.vault import GRADES, Agent


class JwtVerifier:
    def __init__(self, settings: Settings):
        if not (settings.jwks_url and settings.issuer):
            raise ValueError("NOTE_OAUTH_JWKS_URL과 NOTE_OAUTH_ISSUER가 필요합니다.")
        self.settings = settings
        self.audience = settings.audience or settings.resource_url
        self._jwks = jwt.PyJWKClient(settings.jwks_url, cache_keys=True, lifespan=3600)

    def _decode(self, token: str) -> dict:
        key = self._jwks.get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            key.key,
            algorithms=["RS256", "ES256", "EdDSA"],
            audience=self.audience,
            issuer=self.settings.issuer,
            options={"require": ["exp", "iss", "aud"]},
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = await anyio.to_thread.run_sync(self._decode, token)
        except (jwt.PyJWTError, OSError):
            return None
        scope = claims.get("scope") or ""
        return AccessToken(
            token=token,
            client_id=str(claims.get("azp") or claims.get("client_id") or ""),
            scopes=scope.split() if isinstance(scope, str) else list(scope),
            expires_at=claims.get("exp"),
            resource=self.settings.resource_url,
            subject=claims.get("sub"),
            claims=claims,
        )


def agent_from_claims(settings: Settings, claims: dict) -> tuple[Agent, str]:
    for rule in settings.agents:
        if rule.match and all(str(claims.get(k)) == str(v) for k, v in rule.match.items()):
            if rule.grade not in GRADES:
                break
            return Agent(rule.name, rule.grade), rule.space
    raise NoteError(
        "unknown_agent",
        "인증은 됐지만 등록되지 않은 에이전트입니다. 관리자가 agents.yaml에 등록해야 합니다.",
    )


class StaticTokenVerifier:
    """auth_mode=token: 고정 토큰을 에이전트로 바꾼다. OAuth를 붙이기 전 임시 모드."""

    def __init__(self, settings: Settings):
        self.settings = settings

    async def verify_token(self, token: str) -> AccessToken | None:
        for tok, (name, grade) in self.settings.tokens.items():
            if hmac.compare_digest(token.encode(), tok.encode()):
                return AccessToken(token=token, client_id=name, scopes=[], expires_at=None,
                                   resource=self.settings.resource_url,
                                   claims={"note_agent": name, "note_grade": grade})
        return None


class QueryKeyMiddleware:
    """?key=<토큰>을 Authorization 헤더로 옮긴다. 헤더를 못 넣는 클라이언트용.
    주소에 든 토큰은 프록시 접근 로그에 남을 수 있다."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = list(scope.get("headers") or [])
            if not any(k == b"authorization" for k, _ in headers):
                key = (parse_qs(scope.get("query_string", b"").decode()).get("key") or [""])[0]
                if key:
                    scope = dict(scope, headers=headers + [(b"authorization", f"Bearer {key}".encode())])
        await self.app(scope, receive, send)


def client_app(accounts, client_id: str | None) -> str:
    """토큰을 받은 AI 앱이 연결할 때 등록한 이름(client_name)으로 'Claude'·'ChatGPT' 같은 앱 이름."""
    info = accounts.load_client(client_id) if accounts and client_id else None
    return ai_app((info or {}).get("client_name"))


def current_agent(settings: Settings, accounts=None) -> Agent:
    return current_identity(settings, accounts)[0]


def current_identity(settings: Settings, accounts=None) -> tuple[Agent, str]:
    """(에이전트, 공간 이름). 공간 이름이 비면 기본 공간."""
    if settings.auth_mode == "none":
        return Agent(settings.local_agent, settings.local_grade), ""
    token = get_access_token()
    if token is None:
        raise NoteError("unauthenticated", "인증 정보가 없습니다.")
    if settings.auth_mode == "local":
        user = accounts.get_user(token.subject or "") if accounts else None
        if user is None or user.disabled:
            raise NoteError("unauthenticated", "계정이 없거나 꺼져 있습니다.")
        if user.reviewer:  # 사람 계정으로 연결한 AI: 따로 정한 등급과 이름(<에이전트>-ai)
            return Agent(user.ai_name, user.mcp_grade, via=client_app(accounts, token.client_id)), user.space
        return Agent(user.agent, user.grade, via=account_ai(user.agent)), user.space
    claims = dict(token.claims or {})
    if settings.auth_mode == "token":
        name, _, space = claims["note_agent"].partition("@")
        return Agent(name, claims["note_grade"]), space
    return agent_from_claims(settings, claims)
