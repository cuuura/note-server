"""누가 노트를 만들고 고쳤는지(AI 앱 구분) 기록과 이력."""
import os
import subprocess

from note_server.core.actors import ai_app, stamp, what_of
from note_server.core.vault import Agent

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS


def test_ai_app_names():
    assert ai_app("Claude") == "Claude"
    assert ai_app("claude.ai") == "Claude"
    assert ai_app("ChatGPT") == "ChatGPT"
    assert ai_app("OpenAI ChatGPT Connector") == "ChatGPT"
    assert ai_app("Google Gemini") == "Gemini"
    assert ai_app("My Tool <script>") == "My Tool script"
    assert ai_app("") == "AI" and ai_app(None) == "AI"


def test_stamp_keeps_other_lines():
    text = "---\ntype: howto\nauthor: me-ai\nupdated: '2026-12-01'\n---\n\n본문   그대로\n"
    t1 = stamp(text, "Claude", created_by="Claude")
    assert "created_by: Claude\nupdated_by: Claude" in t1 and t1.endswith("본문   그대로\n")
    t2 = stamp(t1, "ChatGPT", created_by="ChatGPT")
    assert "created_by: Claude" in t2 and "updated_by: ChatGPT" in t2 and "Claude\nupdated_by: Claude" not in t2
    assert stamp("본문만", "Claude") == "본문만"
    assert what_of("create_note: 10-notes/a.md") == "만듦"
    assert what_of("웹 편집: a.md") == "본문 고침(웹)"


def test_created_and_updated_by_follow_ai_app(vault, vault_dir):
    claude = Agent("me-ai", "full", via="Claude")
    gpt = Agent("me-ai", "full", via="ChatGPT")
    vault.create(claude, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    p = vault.read("DB 이관 절차")["properties"]
    assert p["created_by"] == "Claude" and p["updated_by"] == "Claude" and p["author"] == "me-ai"
    v = vault.read("DB 이관 절차")["version"]
    vault.append_section(gpt, path="DB 이관 절차", base_hash=v, section="절차", content="4. 확인")
    p = vault.read("DB 이관 절차")["properties"]
    assert p["created_by"] == "Claude" and p["updated_by"] == "ChatGPT"
    # 사람이 웹에서 고치면 사람 이름
    v = vault.read("DB 이관 절차")["version"]
    vault.set_properties(Agent("me", "full"), path="DB 이관 절차", base_hash=v, properties={"summary": "바뀜"})
    assert vault.read("DB 이관 절차")["properties"]["updated_by"] == "me"
    trailer = subprocess.run(["git", "-C", str(vault_dir), "log", "-3", "--format=%(trailers:key=Note-Actor,valueonly)%x1e"],
                             capture_output=True, text=True, check=True).stdout
    assert "ChatGPT" in trailer and "Claude" in trailer

    rows = vault.history("DB 이관 절차")
    assert [(r["who"], r["what"]) for r in rows] == [("me", "속성 바꿈"), ("ChatGPT", "내용 덧붙임"), ("Claude", "만듦")]


def test_ai_cannot_set_actor_properties(vault, full):
    import pytest

    from note_server.core.errors import NoteError, Problems

    with pytest.raises((NoteError, Problems)):
        vault.create(full, type="howto", title="가짜", properties={**HOWTO_PROPS, "created_by": "사람"},
                     sections=HOWTO_SECTIONS)
    vault.create(full, type="howto", title="진짜", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    v = vault.read("진짜")["version"]
    with pytest.raises(NoteError):
        vault.set_properties(full, path="진짜", base_hash=v, properties={"updated_by": "사람"})


def test_old_ai_commits_marked(vault, vault_dir):
    vault.create(Agent("me-ai", "full"), type="howto", title="옛 노트", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    # 앱 이름 없이 기록된 예전 커밋처럼 만든다
    subprocess.run(["git", "-C", str(vault_dir), "commit", "-q", "--amend", "-m", "create_note: 10-notes/옛 노트.md"],
                   check=True, capture_output=True,
                   env={**os.environ, "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    assert vault.history("옛 노트")[0]["who"] == "AI(구분 전)"


def test_history_table_and_client_app(vault, tmp_path):
    from note_server.gateway.accounts import Accounts
    from note_server.gateway.auth import client_app

    from .test_review import PW, _client

    c = _client(vault, tmp_path)
    acc = Accounts(tmp_path / "auth.sqlite3")
    acc.save_client("cid-1", {"client_id": "cid-1", "client_name": "ChatGPT"})
    assert client_app(acc, "cid-1") == "ChatGPT" and client_app(acc, "없음") == "AI"

    r = vault.create(Agent("me-ai", "full", via="Claude"), type="howto", title="DB 이관 절차",
                     properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    v = vault.read(r["path"])["version"]
    vault.set_properties(Agent("me", "full"), path=r["path"], base_hash=v, properties={"summary": "바뀜"})
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/view", params={"path": r["path"]}).text
    assert "작성·수정 이력 2" in page
    assert "🤖 Claude" in page and "👤 me" in page and "만든이" in page and "고친이" in page
