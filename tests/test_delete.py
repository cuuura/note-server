import re
import subprocess

import pytest

from note_server.core.errors import NoteError
from note_server.core.vault import TRASH_DIR, Agent

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS
from .test_review import PW, _client, _csrf


def _task(vault, agent, title="A사 정기 점검"):
    return vault.create(agent, type="task", title=title, properties={"date": "2026-12-10"},
                        sections={"내용": "월간 점검"})


def _git_files(root):
    return subprocess.run(["git", "-C", str(root), "-c", "core.quotePath=false", "ls-files"],
                          capture_output=True, text=True, check=False).stdout


def test_delete_and_restore_keeps_number(vault, full, vault_dir):
    r = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    no = vault.read(r["path"])["number"]
    d = vault.delete(full, note=f"#{no}", base_hash=vault.read(r["path"])["version"], reason="중복")
    assert d["deleted"] == r["path"] and not (vault_dir / r["path"]).exists()
    assert r["path"] not in _git_files(vault_dir)
    with pytest.raises(NoteError):
        vault.read(r["path"])
    assert vault.search("이관")["count"] == 0
    items = vault.trash()
    assert items[0]["path"] == r["path"] and items[0]["reason"] == "중복" and items[0]["number"] == no
    back = vault.restore(full, d["trash_id"])
    assert back["path"] == r["path"] and vault.read(f"#{no}")["path"] == r["path"]
    assert r["path"] in _git_files(vault_dir) and vault.trash() == []


def test_delete_conflict_and_restore_blocked_by_new_note(vault, full, vault_dir):
    r = _task(vault, full)
    with pytest.raises(NoteError) as e:
        vault.delete(full, note=r["path"], base_hash="stale")
    assert e.value.code == "conflict"
    d = vault.delete(full, note=r["path"])
    _task(vault, full)  # 같은 이름으로 새로 만듦
    with pytest.raises(NoteError) as e:
        vault.restore(full, d["trash_id"])
    assert e.value.code == "exists"


def test_drafter_can_delete_tasks_and_drafts_not_verified(vault, full, drafter):
    t = _task(vault, full)
    assert vault.delete(drafter, note=t["path"])["ok"]
    other = vault.create(full, type="howto", title="다른 초안", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    with pytest.raises(NoteError) as e:  # 남이 만든 노트는 초안이어도 못 지운다
        vault.delete(drafter, note=other["path"])
    assert e.value.code == "forbidden"
    mine = vault.create(drafter, type="howto", title="내 초안", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    assert vault.delete(drafter, note=mine["path"])["ok"]
    vault.ensure_areas()
    with pytest.raises(NoteError) as e:  # 영역 노트(최상위 포함)는 AI가 못 지운다
        vault.delete(drafter, note="업무")
    assert e.value.code == "forbidden"
    v = vault.create(full, type="howto", title="검증 노트", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    vault.review("me", path=v["path"], base_hash=v["version"], action="approve")
    with pytest.raises(NoteError) as e:
        vault.delete(drafter, note=v["path"])
    assert e.value.code == "verified_note"
    with pytest.raises(NoteError):
        vault.delete(full, note="80-private/A사 운영 WAS 1 접속")


def test_purge_old_trash(vault, full, vault_dir):
    d = vault.delete(full, note=_task(vault, full)["path"])
    assert vault.purge_trash() == 0
    old = vault_dir / TRASH_DIR / ("20000101000000-" + d["trash_id"].split("-")[1])
    (vault_dir / TRASH_DIR / d["trash_id"]).rename(old)
    assert vault.purge_trash() == 1 and vault.trash() == []


def test_web_delete_and_restore(vault, full, vault_dir, tmp_path):
    r = _task(vault, full)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    assert "/notes/delete?n=" in c.get("/notes/view", params={"path": r["path"]}).text
    assert "/notes/delete?n=" in c.get("/schedule/edit", params={"path": r["path"]}).text
    page = c.get("/notes/delete", params={"path": r["path"]}).text
    assert "휴지통으로 옮기기" in page
    version = re.search(r'name="version" value="([^"]+)"', page).group(1)
    res = c.post("/notes/delete", data={"csrf": _csrf(page), "path": r["path"], "version": version, "reason": "잘못 등록"})
    assert "휴지통으로 옮김" in res.text and "잘못 등록" in res.text
    assert not (vault_dir / r["path"]).exists()
    tid = re.search(r'name="id" value="([^"]+)"', res.text).group(1)
    back = c.post("/notes/trash", data={"csrf": _csrf(res.text), "id": tid})
    assert back.status_code == 200 and (vault_dir / r["path"]).exists()
    assert "휴지통이 비었어요" in c.get("/notes/trash").text


INBOX_NOTE = """---
type: inbox
status: new
source: 수집 페이지
author: me
created: 2026-12-17T15:52:00+09:00
---

## 지시

정리해 주세요.

## 메모

파일 업로드 절차
"""


def _inbox(vault, title="2026-12-17 1552 파일 업로드 절차"):
    rel = f"00-inbox/{title}.md"
    vault.system_write(rel, INBOX_NOTE, "me", "수집", expect=None)
    return rel


def test_inbox_delete_human_only(vault, full, drafter, vault_dir):
    rel = _inbox(vault)
    with pytest.raises(NoteError) as e:
        vault.delete(drafter, note=rel)
    assert e.value.code == "forbidden"
    d = vault.delete(full, note=rel)
    assert not (vault_dir / rel).exists()
    vault.restore(full, d["trash_id"])
    assert (vault_dir / rel).exists()


def test_reopen_inbox(vault, full, vault_dir):
    rel = _inbox(vault)
    v = vault.read(rel)["version"]
    with pytest.raises(NoteError) as e:  # 정리 전 노트는 의견 없이 다시 보낼 것이 없다
        vault.reopen_inbox("me", path=rel, base_hash=v)
    assert e.value.code == "empty_comment"
    vault.create(full, type="howto", title="파일 업로드 절차", properties={**HOWTO_PROPS, "source": f"[[{rel[9:-3]}]]"},
                 sections=HOWTO_SECTIONS)
    data = vault.read(rel)
    assert data["properties"]["status"] == "done"
    r = vault.reopen_inbox("me", path=rel, base_hash=data["version"], comment="작업 방법 말고 회의록으로")
    after = vault.read(rel)
    assert r["status"] == "new" and after["properties"]["status"] == "new"
    assert "검토 의견" not in after["body"]
    assert [c["comment"] for c in after["review_comments"]] == ["작업 방법 말고 회의록으로"]
    row = vault.history(rel)[0]
    assert (row["what"], row["note"], row["open"]) == ("다시 정리 요청", "작업 방법 말고 회의록으로", "1")
    assert after["properties"]["notes"] == ["[[파일 업로드 절차]]"]


def test_web_inbox_delete_and_again(vault, full, vault_dir, tmp_path):
    rel = _inbox(vault)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    view = c.get("/notes/view", params={"path": rel}).text
    assert "/notes/again?" in view and "/collect/recheck?" in view
    page = c.get("/notes/again", params={"path": rel}).text
    version = re.search(r'name="version" value="([^"]+)"', page).group(1)
    c.post("/notes/again", data={"csrf": _csrf(page), "path": rel, "version": version, "comment": "다시 봐 줘"})
    assert vault.read(rel)["review_comments"][0]["comment"] == "다시 봐 줘"
    page = c.get("/notes/delete", params={"path": rel}).text
    version = re.search(r'name="version" value="([^"]+)"', page).group(1)
    res = c.post("/notes/delete", data={"csrf": _csrf(page), "path": rel, "version": version})
    assert "휴지통으로 옮김" in res.text and not (vault_dir / rel).exists()


def test_web_trash_bulk_restore_erase_empty(vault, full, vault_dir, tmp_path):
    ids = [vault.delete(full, note=_task(vault, full, f"점검 {i}")["path"])["trash_id"] for i in range(4)]
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/trash").text
    assert "모두 고르기" in page and "휴지통 비우기" in page
    assert 'href="/notes/trash"' in c.get("/notes").text  # 계정 메뉴(휴대폰 포함)
    tok = _csrf(page)
    r = c.post("/notes/trash", data={"csrf": tok, "action": "restore", "id": ids[:2]})
    assert "2개 되돌림" in r.text and (vault_dir / "50-schedule/점검 0.md").exists()
    # 영구 삭제는 확인 화면을 거친다
    r = c.post("/notes/trash", data={"csrf": tok, "action": "erase", "id": [ids[2]]})
    assert "되돌릴 수 없어요" in r.text and len(vault.trash()) == 2
    r = c.post("/notes/trash", data={"csrf": tok, "action": "erase", "id": [ids[2]], "confirm": "1"})
    assert "1개 영구 삭제" in r.text and [m["id"] for m in vault.trash()] == [ids[3]]
    r = c.post("/notes/trash", data={"csrf": tok, "action": "empty"})
    assert "휴지통 비우기" in r.text and len(vault.trash()) == 1
    r = c.post("/notes/trash", data={"csrf": tok, "action": "empty", "confirm": "1"})
    assert "휴지통이 비었어요" in r.text and vault.trash() == []
    with pytest.raises(NoteError):
        vault.erase(Agent("bot", "draft"), None)
