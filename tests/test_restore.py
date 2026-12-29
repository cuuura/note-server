"""이력에서 바뀐 내용 비교와 예전 내용으로 되돌리기."""
import re
import subprocess

import pytest

from note_server.core.errors import NoteError
from note_server.core.vault import Agent

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS
from .test_review import PW, _client, _csrf

ME = Agent("me", "full")
AI = Agent("me-ai", "draft", via="Claude")


def _note(vault, title="DB 이관 절차"):
    return vault.create(AI, type="howto", title=title, properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)["path"]


def _edit(vault, path, text, agent=AI, **props):
    out = vault.edit_draft(agent, path=path, base_hash=vault.read(path)["version"], sections={"절차": text})
    if props:
        out = vault.set_properties(agent, path=path, base_hash=out["version"], properties=props)
    return out


def test_restore_undoes_edit_and_later_ones(vault):
    path = _note(vault)
    first = vault.read(path)
    _edit(vault, path, "1. 잘못 고친 절차")
    _edit(vault, path, "1. 또 고친 절차", summary="바뀐 요약")
    bad = vault.history(path)[2]
    rev = vault.revision(path, bad["commit"])
    assert rev["later"] == 2 and "잘못 고친" in rev["after"] and "잘못 고친" not in rev["before"]
    vault.restore_revision(ME, ref=path, commit=bad["commit"], base_hash=vault.read(path)["version"])
    now = vault.read(path)
    assert now["body"] == first["body"] and now["properties"]["summary"] == first["properties"]["summary"]
    assert now["number"] == first["number"] and now["properties"]["created_by"] == "Claude"
    assert now["properties"]["updated_by"] == "me"
    top = vault.history(path)[0]
    assert (top["who"], top["what"]) == ("me", "예전 내용으로 되돌림")
    # 되돌린 것도 되돌린다
    vault.restore_revision(ME, ref=path, commit=top["commit"], base_hash=now["version"])
    assert "또 고친" in vault.read(path)["body"] and vault.read(path)["properties"]["summary"] == "바뀐 요약"


def test_restore_keeps_verified(vault):
    path = _note(vault)
    _edit(vault, path, "1. 고친 절차")
    row = vault.history(path)[0]
    vault.review("me", path=path, base_hash=vault.read(path)["version"], action="approve")
    vault.restore_revision(ME, ref=path, commit=row["commit"], base_hash=vault.read(path)["version"])
    assert vault.read(path)["properties"]["status"] == "verified"


def test_restore_guards(vault):
    path = _note(vault)
    _edit(vault, path, "1. 고친 절차")
    rows, v = vault.history(path), vault.read(path)["version"]
    with pytest.raises(NoteError, match="등급"):
        vault.restore_revision(AI, ref=path, commit=rows[0]["commit"], base_hash=v)
    with pytest.raises(NoteError, match="바뀌었습니다"):
        vault.restore_revision(ME, ref=path, commit=rows[0]["commit"], base_hash="sha256:x")
    with pytest.raises(NoteError, match="처음"):
        vault.restore_revision(ME, ref=path, commit=rows[1]["commit"], base_hash=v)
    other = _note(vault, "다른 노트")
    for commit in (vault.history(other)[0]["commit"], "--help", "HEAD"):
        with pytest.raises(NoteError, match="이력에 없는"):
            vault.revision(path, commit)


def test_restore_follows_rename(vault, vault_dir):
    path = _note(vault)
    _edit(vault, path, "1. 고친 절차")
    commit = vault.history(path)[0]["commit"]
    new = path.replace("DB 이관 절차", "DB 옮기는 절차")
    git = ["git", "-C", str(vault_dir), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "mv", path, new], check=True)
    subprocess.run([*git, "commit", "-qm", "이름 바꿈"], check=True)
    vault.index.sync()
    vault.restore_revision(ME, ref=new, commit=commit, base_hash=vault.read(new)["version"])
    assert "고친 절차" not in vault.read(new)["body"]


def test_history_page(vault, tmp_path):
    path = _note(vault)
    _edit(vault, path, "1. <b>고친</b> 절차")
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/view", params={"path": path}).text
    link = re.search(r'href="(/notes/history\?[^"]+)"', page).group(1)
    got = c.get(link).text
    assert "이 수정에서 바뀐 부분" in got and "&lt;b&gt;고친&lt;/b&gt;" in got and "이 수정 전으로 되돌리기" in got
    form = {k: re.search(rf'name="{k}" value="([^"]+)"', got).group(1) for k in ("n", "c", "version")}
    assert "만료" in c.post("/notes/history", data=form).text and "고친" in vault.read(path)["body"]
    r = c.post("/notes/history", data={**form, "csrf": _csrf(got)}, follow_redirects=False)
    assert r.status_code == 303 and "고친" not in vault.read(path)["body"]
    assert c.get("/notes/history", params={"n": form["n"], "c": "x"}).status_code == 404


def test_history_for_ai(vault):
    vault.reject_sensitive = False
    path = _note(vault)
    _edit(vault, path, "1. 서버 10.9.8.7에 접속한다\n2. 백업한다")
    _edit(vault, path, "1. 서버에 접속한다\n2. 백업한다")
    got = vault.history_for_agent(path, limit=2)
    assert [r["who"] for r in got["changes"]] == ["Claude", "Claude"] and got["has_more"] is True
    top = vault.history_for_agent(f"#{got['number']}", got["changes"][0]["change"])
    assert "+1. 서버에 접속한다" in top["diff"] and top["later_changes"] == 0 and top["created"] is False
    assert "10.9.8.7" not in str(top) and "가림" in top["diff"]  # 지금 노트에 없는 민감한 값은 이력으로도 나가지 않는다
    first = vault.history_for_agent(path)["changes"][-1]
    assert vault.history_for_agent(path, first["change"])["created"] is True
    for bad in ("abc", "0" * 40):
        with pytest.raises(NoteError):
            vault.history_for_agent(path, bad)
    with pytest.raises(NoteError):
        vault.history_for_agent("A사 운영 WAS 1 접속")
