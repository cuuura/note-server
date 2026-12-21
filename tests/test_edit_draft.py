import pytest

from note_server.core.errors import NoteError

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS


def test_edit_draft_replaces_sections(vault, full):
    vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    v = vault.read("DB 이관 절차")["version"]
    r = vault.edit_draft(full, path="DB 이관 절차", base_hash=v, sections={"절차": "1. 새로 쓴 절차", "참고": "추가"})
    note = vault.read("DB 이관 절차")
    assert r["version"] == note["version"]
    assert "1. 새로 쓴 절차" in note["body"] and "참고" in note["sections"]
    assert HOWTO_SECTIONS["절차"] not in note["body"]
    with pytest.raises(NoteError) as e:
        vault.edit_draft(full, path="DB 이관 절차", base_hash=v, sections={"절차": "x"})
    assert e.value.code == "conflict"


def test_edit_draft_keeps_rules(vault, full, drafter):
    vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    v = vault.read("DB 이관 절차")["version"]
    with pytest.raises(NoteError) as e:
        vault.edit_draft(drafter, path="DB 이관 절차", base_hash=v, sections={"절차": "x"})
    assert e.value.code == "forbidden"
    with pytest.raises(NoteError) as e:
        vault.edit_draft(full, path="A사", base_hash=vault.read("A사")["version"], sections={"개요": "x"})
    assert e.value.code == "verified_note"
    with pytest.raises(NoteError) as e:
        vault.edit_draft(full, path="DB 이관 절차", base_hash=v, sections={"절차": HOWTO_SECTIONS["절차"]})
    assert e.value.code == "no_change"


INBOX = """---
type: inbox
status: new
source: 수집 페이지
---

## 지시

파일 업로드 정리
"""


def test_set_source_marks_inbox_with_trailing_space_title(vault, full, vault_dir):
    title = "2026-12-17 1552 파일 업로드시 "
    rel = f"00-inbox/{title}.md"
    vault.system_write(rel, INBOX, "me", "수집", expect=None)
    vault.create(full, type="howto", title="업로드 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    v = vault.read("업로드 절차")["version"]
    r = vault.set_properties(full, path="업로드 절차", base_hash=v, properties={"source": f"[[{title}]]"})
    assert r["inbox_done"] == [rel]
    t = (vault_dir / rel).read_text(encoding="utf-8")
    assert "status: done" in t and "[[업로드 절차]]" in t
