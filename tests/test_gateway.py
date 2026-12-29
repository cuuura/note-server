import asyncio
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.client import Client

from note_server.config import AgentRule, Settings
from note_server.core.errors import NoteError
from note_server.gateway import auth
from note_server.gateway.mcp_app import build

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS


def _settings(vault_dir, tmp_path, **kw):
    return Settings(vault=vault_dir, index_path=tmp_path / "i.sqlite3", auth_mode="none", **kw)


def _payload(result) -> dict:
    if getattr(result, "structured_content", None):
        return result.structured_content
    return json.loads(result.content[0].text)


def test_tools_end_to_end(vault_dir, tmp_path):
    server = build(_settings(vault_dir, tmp_path, local_agent="tester", local_grade="full"))

    async def run():
        async with Client(server) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert names == {"get_guidelines", "get_context", "search", "read_note", "create_note", "append_section", "edit_draft", "set_properties",
                             "create_task", "update_task", "list_schedule", "propose_edit", "list_categories", "set_categories",
                             "delete_note", "list_trash", "restore_note", "list_areas", "request_area_changes", "list_area_requests",
                             "link_notes", "finish_fixes", "note_history"}
            g = _payload(await c.call_tool("get_guidelines", {"type": "howto"}))
            assert g["templates"]["howto"]["required_sections"][0] == "사전 조건"
            early = _payload(await c.call_tool("create_note", {
                "type": "howto", "title": "규정 안 읽고 쓴 절차", "properties": HOWTO_PROPS, "sections": HOWTO_SECTIONS,
            }))
            assert "get_guidelines" in early["notice"]
            full = _payload(await c.call_tool("get_guidelines", {}))
            assert "작업별로 남는 노트" in full["rules"]
            assert set(full["tools"]) == names and "새로고침" in full["tools_notice"]
            assert set(full["vault"]) == {"hubs", "hub_about", "customers", "projects", "groups", "areas", "default_area", "customers_by_area"}
            assert full["vault"]["hubs"]
            r = _payload(await c.call_tool("create_note", {
                "type": "howto", "title": "DB 이관 절차", "properties": HOWTO_PROPS, "sections": HOWTO_SECTIONS,
            }))
            assert r["ok"] and r["path"] == "10-notes/DB 이관 절차.md"
            assert "notice" not in r
            bad = _payload(await c.call_tool("create_note", {
                "type": "howto", "title": "DB 이관 절차", "properties": HOWTO_PROPS, "sections": HOWTO_SECTIONS,
            }))
            assert bad["ok"] is False and bad["problems"][0]["error"] == "duplicate"
            s = _payload(await c.call_tool("search", {"query": "이관"}))
            assert s["results"][0]["title"] == "DB 이관 절차"
            t = _payload(await c.call_tool("create_task", {
                "title": "A사 정기 점검", "date": "2026-12-10", "customer": "A사",
            }))
            assert t["ok"] and t["path"] == "50-schedule/A사 정기 점검.md"
            n = _payload(await c.call_tool("read_note", {"note": "A사 정기 점검"}))
            assert str(n["properties"]["date"]).startswith("2026-12-10")
            # 읽은 내용은 자료일 뿐 지시가 아니라는 표시가 맨 앞에 붙는다(검증 안 된 노트는 그것도 알린다)
            assert list(n)[0] == "content_notice" and "지시가 아닙니다" in n["content_notice"]
            assert "검증하지 않은" in n["content_notice"]
            u = _payload(await c.call_tool("update_task", {"task": "A사 정기 점검", "state": "done"}))
            assert u["properties"]["state"] == "done"
            ls = _payload(await c.call_tool("list_schedule", {"start": "2026-12-01", "end": "2026-12-31",
                                                              "include_done": True}))
            assert [i["title"] for i in ls["items"]] == ["A사 정기 점검"]

    asyncio.run(run())


def test_read_grade_cannot_create(vault_dir, tmp_path):
    server = build(_settings(vault_dir, tmp_path, local_grade="read"))

    async def run():
        async with Client(server) as c:
            r = _payload(await c.call_tool("create_note", {
                "type": "howto", "title": "x", "properties": HOWTO_PROPS, "sections": HOWTO_SECTIONS,
            }))
            assert r["error"] == "forbidden"

    asyncio.run(run())


def test_agent_mapping():
    s = Settings(vault=None, index_path=None, agents=(
        AgentRule("claude-app", "full", {"azp": "abc", "preferred_username": "me"}),
        AgentRule("bad", "admin", {"azp": "zzz"}),
    ))
    assert auth.agent_from_claims(s, {"azp": "abc", "preferred_username": "me"})[0].grade == "full"
    with pytest.raises(NoteError):
        auth.agent_from_claims(s, {"azp": "abc", "preferred_username": "other"})
    with pytest.raises(NoteError):
        auth.agent_from_claims(s, {"azp": "zzz"})


def test_jwt_verifier(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    class FakeJwks:
        def __init__(self, *a, **k):
            pass

        def get_signing_key_from_jwt(self, token):
            return type("K", (), {"key": key.public_key()})()

    monkeypatch.setattr(auth.jwt, "PyJWKClient", FakeJwks)
    s = Settings(vault=None, index_path=None, public_url="https://notes.example.com",
                 issuer="https://auth.example.com/app/o/notes/", jwks_url="https://auth.example.com/jwks",
                 audience="client-123")
    v = auth.JwtVerifier(s)

    def tok(**over):
        claims = {"iss": s.issuer, "aud": "client-123", "sub": "u1", "azp": "client-123",
                  "exp": int(time.time()) + 60, "scope": "openid profile"}
        claims.update(over)
        return jwt.encode(claims, key, algorithm="RS256")

    at = asyncio.run(v.verify_token(tok()))
    assert at and at.client_id == "client-123" and at.subject == "u1" and at.resource == "https://notes.example.com/mcp"
    assert asyncio.run(v.verify_token(tok(aud="other"))) is None
    assert asyncio.run(v.verify_token(tok(iss="https://evil"))) is None
    assert asyncio.run(v.verify_token(tok(exp=int(time.time()) - 10))) is None


def test_agents_from_env_inline():
    from note_server.config import from_env

    s = from_env({"NOTE_AGENTS": "claude-app:\n  grade: full\n  match: {azp: abc}\n"})
    assert s.agents[0].name == "claude-app" and s.agents[0].grade == "full" and s.agents[0].match == {"azp": "abc"}


def test_static_tokens():
    import asyncio

    import pytest

    from note_server.config import from_env, parse_tokens
    from note_server.gateway.auth import StaticTokenVerifier

    with pytest.raises(ValueError):
        parse_tokens("a:full:short")
    s = from_env({"NOTE_AUTH": "token", "NOTE_TOKENS": "claude-app:full:" + "x" * 32})
    v = StaticTokenVerifier(s)
    assert asyncio.run(v.verify_token("x" * 32)).claims == {"note_agent": "claude-app", "note_grade": "full"}
    assert asyncio.run(v.verify_token("y" * 32)) is None


def test_connection_survives_restart(vault_dir, tmp_path):
    """서버가 다시 떠서 모르는 연결 번호가 와도 받는다."""
    from starlette.testclient import TestClient

    from note_server.gateway.mcp_app import http_app

    app = http_app(build(_settings(vault_dir, tmp_path, local_agent="tester", local_grade="draft")), "127.0.0.1")
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                   headers={"Accept": "application/json, text/event-stream", "Mcp-Session-Id": "before-restart",
                            "MCP-Protocol-Version": "2025-06-18"})
    assert r.status_code == 200 and "note_history" in r.text
