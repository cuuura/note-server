import re

import pytest

from note_server.core.errors import NoteError, Problems
from note_server.core.merge import apply_edit

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS
from .test_review import PW, _client


def test_apply_edit_keeps_untouched_lines():
    ours = ["- 하나 [[A]]", "", "|---|---|", "| a | b_c |", "", "끝 줄"]
    base = ["* 하나 [[A]]", "", "| --- | --- |", "| a | b\\_c |", "", "끝 줄"]  # 편집기가 바꿔 쓴 표기
    theirs = ["* 하나 [[A]]", "", "| --- | --- |", "| a | b\\_c |", "", "끝 줄 고침", "새 줄"]
    assert apply_edit(base, ours, theirs) == ["- 하나 [[A]]", "", "|---|---|", "| a | b_c |", "", "끝 줄 고침", "새 줄"]
    # 편집기가 바꿔 쓴 줄을 사람이 고쳤으면 고친 쪽을 따른다
    theirs2 = ["* 둘 [[A]]", *base[1:]]
    assert apply_edit(base, ours, theirs2) == ["* 둘 [[A]]", *ours[1:]]
    assert apply_edit(base, ours, list(base)) == ours


def _howto(vault, full):
    return vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)


def test_edit_body_human_can_edit_verified(vault, full, drafter):
    r = _howto(vault, full)
    vault.review("me", path=r["path"], base_hash=r["version"], action="approve")
    note = vault.read(r["path"])
    body = note["body"].replace(HOWTO_SECTIONS["절차"].splitlines()[0], "1. 고친 첫 단계", 1)
    with pytest.raises(NoteError):
        vault.edit_body(drafter, path=r["path"], base_hash=note["version"], base=note["body"], body=body)
    out = vault.edit_body(full, path=r["path"], base_hash=note["version"], base=note["body"], body=body)
    after = vault.read(r["path"])
    assert "1. 고친 첫 단계" in after["body"] and after["properties"]["status"] == "verified"
    assert after["number"] == note["number"] and out["version"] == after["version"]
    with pytest.raises(NoteError) as e:  # 옛 버전으로 다시 저장
        vault.edit_body(full, path=r["path"], base_hash=note["version"], base=note["body"], body=body + "\n더")
    assert e.value.code == "conflict"
    with pytest.raises(NoteError) as e:
        vault.edit_body(full, path=r["path"], base_hash=after["version"], base=after["body"], body=after["body"])
    assert e.value.code == "no_change"


def test_edit_body_rejects_new_problems(vault, full):
    r = _howto(vault, full)
    note = vault.read(r["path"])
    body = re.sub(r"## 절차\n\n[\s\S]*?(?=\n## |\Z)", "", note["body"])
    with pytest.raises((Problems, NoteError)):
        vault.edit_body(full, path=r["path"], base_hash=note["version"], base=note["body"], body=body)


def test_web_edit_flow(vault, full, tmp_path):
    r = _howto(vault, full)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    assert "/notes/edit?path=" in c.get("/notes/view", params={"path": r["path"]}).text
    page = c.get("/notes/edit", params={"path": r["path"]})
    assert page.status_code == 200 and "toastui-editor.js" in page.text and "style-src 'self'" in page.headers[
        "content-security-policy"]
    csrf = re.search(r'data-csrf="([^"]+)"', page.text).group(1)
    version = re.search(r'data-version="([^"]+)"', page.text).group(1)
    note = vault.read(r["path"])
    payload = {"path": r["path"], "version": version, "base": note["body"], "body": note["body"] + "\n\n추가한 문단"}
    assert c.post("/notes/edit", json=payload).status_code == 403  # CSRF 없음
    res = c.post("/notes/edit", json=payload, headers={"X-CSRF": csrf})
    assert res.status_code == 200 and res.json()["ok"]
    assert "추가한 문단" in vault.read(r["path"])["body"]
    again = c.post("/notes/edit", json=payload, headers={"X-CSRF": csrf})
    assert again.status_code == 409
    for name in ("toastui-editor.js", "toastui-editor.css", "note-edit.js"):
        assert c.get(f"/notes/static/{name}").status_code == 200
    assert c.get("/notes/static/..%2Fviewer.py").status_code == 404


def test_web_edit_blocks_inbox(vault, full, tmp_path):
    r = _howto(vault, full)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    csrf = re.search(r'data-csrf="([^"]+)"', c.get("/notes/edit", params={"path": r["path"]}).text).group(1)
    res = c.post("/notes/edit", json={"path": "00-inbox/x.md", "version": "v", "base": "", "body": "x"},
                 headers={"X-CSRF": csrf})
    assert res.status_code == 403
