import asyncio

from mcp import Client

from note_server.core.savecount import SaveCount
from note_server.gateway.mcp_app import build

from .test_gateway import _payload, _settings


def test_counts_saves_and_reasons(tmp_path):
    c = SaveCount(tmp_path)
    assert c.week() == (0, 0, [])
    c.count({"ok": True})
    c.count({"ok": False, "error": "validation_failed", "problems": [{"error": "too_long"}, {"error": "too_long"}, {"error": "duplicate"}]})
    c.count({"ok": False, "error": "not_found"})
    ok, bad, why = c.week()
    assert (ok, bad) == (1, 2) and sorted(why) == ["duplicate 1번", "not_found 1번", "too_long 1번"]


def test_broken_counter_does_not_stop_saving(tmp_path):
    (tmp_path / "saves.sqlite3").mkdir()
    c = SaveCount(tmp_path)
    c.count({"ok": True})
    assert c.week() == (0, 0, [])


def test_only_writes_are_counted(vault_dir, tmp_path):
    s = _settings(vault_dir, tmp_path, local_agent="tester", local_grade="full")
    server = build(s)

    async def run():
        async with Client(server) as c:
            await c.call_tool("get_guidelines", {})
            a = _payload(await c.call_tool("create_task", {"title": "앞선 일"}))
            b = _payload(await c.call_tool("create_task", {"title": "뒤의 일", "related": ["앞선 일"]}))
            assert a["ok"] and b["ok"]
            assert (await c.call_tool("create_task", {"title": "앞선 일"})) is not None
            g = _payload(await c.call_tool("get_context", {"about": "뒤의 일"}))
            assert g["linked"] and "linked_notice" in g
            assert "linked_notice" not in _payload(await c.call_tool("get_context", {}))

    asyncio.run(run())
    assert SaveCount(s.push_path.parent).week()[:2] == (2, 1)
