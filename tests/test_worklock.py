"""AI가 작업하는 동안의 잠금과, 겹친 저장이 되돌아가거나 덮어쓰지 않는지."""

import asyncio
import json
import re
import time

import pytest
from mcp.client import Client

from note_server.core import claude_link
from note_server.core.errors import NoteError
from note_server.core.knowledge import RUN_WAIT
from note_server.core.vault import Agent
from note_server.gateway.mcp_app import build
from note_server.linter import Fixes

from .test_claude_link import ID, TOKEN, WATCH, Claude
from .test_fixes import _post, claude, three  # noqa: F401
from .test_gateway import _payload, _settings
from .test_inbox_merge import _draft, _props, _put
from .test_intake import _app, _Recheck
from .test_issue_progress import _login

ME, AI = Agent("me", "full"), Agent("me-ai", "draft", via="Claude")


def _no(vault, rel):
    return str(_props(vault, rel)["number"])


def _code(fn, *a, **kw):
    with pytest.raises(NoteError) as e:
        fn(*a, **kw)
    return e.value.code


def test_inbox_locked_until_ai_is_done(vault):
    rel = _put(vault, "자료 하나")
    vault.work_start("me", _no(vault, rel))
    v = vault.read(rel)["version"]
    assert _code(vault.delete, ME, note=rel) == "working"
    assert _code(vault.tidy_inbox, "me", path=rel, base_hash=v) == "working"
    assert _code(vault.reopen_inbox, "me", path=rel, base_hash=v, comment="다시") == "working"
    assert _draft(vault, source="[[자료 하나]]")["ok"]  # AI는 막지 않는다
    assert vault.work_of(rel) is None and _props(vault, rel)["status"] == "done"  # 정리되면 저절로 풀린다
    vault.reopen_inbox("me", path=rel, base_hash=vault.read(rel)["version"], comment="다시")
    assert vault.work_of(rel) is None  # 정리 전으로 돌아와도 옛 잠금은 살아나지 않는다


def test_lock_covers_target_notes_and_expires(vault):
    rel, n, t = _put(vault, "노트 고치기"), _draft(vault), vault.create(AI, type="task", title="점검", properties={"due": "2026-12-30"},
                                                                     sections={"내용": "원래"})
    vault.work_start("me", _no(vault, rel), [n["number"], t["number"]])
    b = vault.read(n["path"])["body"]
    assert _code(vault.edit_body, ME, path=n["path"], base_hash=n["version"], base=b, body="앞줄\n" + b) == "working"
    assert _code(vault.update_task, ME, task=t["path"], state="done") == "working"
    assert vault.update_task(AI, task=t["path"], memo="해 봄")["ok"]
    vault.work_free(n["path"])  # 그 노트만 푼다
    assert vault.work_of(n["path"]) is None and vault.work_of(t["path"])
    rows = vault.locks.load()
    vault.locks.save([{**r, "at": time.time() - RUN_WAIT - 1} for r in rows])
    assert vault.update_task(ME, task=t["path"], state="done")["ok"]


def test_free_on_order_note_frees_all(vault):
    rel, n = _put(vault, "노트 고치기"), _draft(vault)
    vault.work_start("me", _no(vault, rel), [n["number"]])
    vault.work_free(rel)
    assert vault.locks.load() == []


def test_fix_run_locks_note_page(three, tmp_path, claude):  # noqa: F811
    vault, c = three, _login(three, tmp_path)
    c.get("/notes/lint")
    acc = vault_accounts(tmp_path)
    acc.set_claude("me", ID, TOKEN)
    _post(c, "/notes/lint/fix")
    run = Fixes(vault).load()["runs"][0]
    path = vault.path_of_ref("101")
    assert vault.work_of(path)["inbox"] == run["inbox"] and vault.work_of(path)["url"] == WATCH
    page = c.get("/notes/n/101").text
    assert "내 Claude가 작업하고 있어요" in page and WATCH in page
    assert "/notes/edit?" not in page.split('class="meta"')[1].split("</div>")[0] and "gh delx" not in page
    assert c.get("/notes/edit?n=101", follow_redirects=False).headers["location"].endswith("/notes/n/101")
    assert c.get("/notes/work?n=101").json() == {"working": True}
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert "만료" in c.post("/notes/work", data={"csrf": "x", "n": "101"}).text and vault.work_of(path)
    assert "gh delx" in c.post("/notes/work", data={"csrf": csrf, "n": "101"}).text
    assert vault.work_of(path) is None and vault.work_of(vault.path_of_ref("102"))


def test_failed_start_leaves_no_lock(three, tmp_path, claude):  # noqa: F811
    c = _login(three, tmp_path)
    vault_accounts(tmp_path).set_claude("me", ID, TOKEN)
    claude.fail = 500
    _post(c, "/notes/lint/fix")
    assert Fixes(three).load()["runs"][0]["error"] and three.locks.load() == []


def vault_accounts(tmp_path):
    from note_server.gateway.accounts import Accounts

    return Accounts(tmp_path / "auth.sqlite3")


class _Act(_Recheck):
    """로컬 AI가 일하는 사이에 act를 한 번 부른다."""

    def __init__(self, act):
        super().__init__()
        self.act, self.did = act, False

    def find(self, text, allow, **kw):
        if not self.did:
            self.did = True
            self.act()
        return super().find(text, allow, **kw)


def test_recheck_locks_and_never_overwrites(vault, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    rel = app.process("me", "배치 작업 코드명은 Kestrel 이고 서버는 10.7.7.7 이다", "", [])["path"]
    raw, before = str(_props(vault, rel)["raw"]), (vault_dir / rel).read_bytes()
    mapping, codes = app.flow.load_mapping(raw), []

    def tries():
        codes.append(_code(vault.delete, ME, note=rel))
        codes.append(_code(vault.create, AI, type="memo", title="x", properties={"source": f"[[{rel[9:-3]}]]"}, sections={}))
        codes.append(_code(app.recheck_inbox, "me", rel))
        vault.work_free(rel)  # 사람이 풀고 지웠다
        vault.delete(ME, note=rel)

    app.checker = _Act(tries)
    assert _code(app.recheck_inbox, "me", rel) == "conflict"
    assert codes == ["working", "inbox_working", "working"]
    assert not (vault_dir / rel).exists() and app.flow.load_mapping(raw) == mapping and vault.locks.load() == []
    vault.restore(ME, vault.trash()[0]["id"])
    assert (vault_dir / rel).read_bytes() == before
    app.checker = _Recheck()
    app.recheck_inbox("me", rel)
    assert "Kestrel" not in (vault_dir / rel).read_text(encoding="utf-8") and vault.work_of(rel) is None


def test_recheck_keeps_what_ai_finished(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    rel = app.process("me", "배치 작업 코드명은 Kestrel 이다", "", [])["path"]

    def done():
        vault.work_free(rel)
        vault.tidy_inbox("me", path=rel, base_hash=vault.read(rel)["version"])

    app.checker = _Act(done)
    assert _code(app.recheck_inbox, "me", rel) == "conflict"
    assert _props(vault, rel)["status"] == "done"
    app.checker = _Recheck()
    app.recheck_inbox("me", rel)  # 다시 검사해도 사람이 정리했다는 표시는 남는다
    assert _props(vault, rel)["tidied_by"] == "me" and _props(vault, rel)["status"] == "done"


def test_ai_cannot_reuse_what_person_finished(vault):
    a, b = _put(vault, "자료 하나"), _put(vault, "자료 둘")
    vault.tidy_inbox("me", path=a, base_hash=vault.read(a)["version"])
    vault.delete(ME, note=b)
    assert _code(_draft, vault, source="[[자료 하나]]") == "inbox_tidied"
    assert _code(_draft, vault, source="[[자료 둘]]") == "inbox_deleted"
    n = _draft(vault)
    assert _code(vault.append_section, AI, path=n["path"], base_hash=n["version"], section="참고", content="x",
                 inbox=["자료 하나"]) == "inbox_tidied"
    vault.reopen_inbox("me", path=a, base_hash=vault.read(a)["version"])  # 다시 맡기면 된다
    assert _draft(vault, title="새 절차", source="[[자료 하나]]")["ok"]
    assert _draft(vault, title="둘째 절차", source="[[자료 하나]]")["ok"]  # 한 자료로 노트를 여럿 만드는 것은 그대로 된다


def test_task_sections_need_latest_read(vault_dir, tmp_path):
    from note_server.core.vault import Vault

    s = _settings(vault_dir, tmp_path, local_agent="me-ai", local_grade="draft")
    vault = Vault(vault_dir, tmp_path / "v.sqlite3", sync_interval=0)
    t = vault.create(ME, type="task", title="점검", properties={"due": "2026-12-30"}, sections={"내용": "원래"})
    ref = f"#{t['number']}"

    def person(old, new):
        r = vault.read(t["path"])
        vault.edit_body(ME, path=t["path"], base_hash=r["version"], base=r["body"], body=r["body"].replace(old, new))

    async def go():
        async with Client(build(s, vault)) as c:
            async def call(name, **kw):
                return _payload(await c.call_tool(name, kw))

            new = {"sections": {"내용": "AI가 고침"}, "task": ref}
            assert (await call("update_task", **new))["error"] == "read_first"
            await call("read_note", note=ref)
            person("원래", "사람이 고침")
            assert (await call("update_task", **new))["error"] == "conflict"
            assert (await call("update_task", task=ref, memo="확인함"))["ok"]  # 덧붙이기는 막지 않지만 읽은 것으로 치지도 않는다
            assert (await call("update_task", **new))["error"] == "conflict"
            assert "사람이 고침" in vault.read(t["path"])["body"]
            v = (await call("read_note", note=ref))["version"]
            assert (await call("update_task", **new, base_hash=v))["ok"]
            assert (await call("update_task", task=ref, sections={"내용": "또 고침"}))["ok"]  # 제가 쓴 뒤에는 이어서 고친다

    asyncio.run(go())
