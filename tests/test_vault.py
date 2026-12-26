import subprocess

import pytest

from note_server.core.errors import NoteError, Problems
from note_server.core.vault import Agent

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS


def codes(exc: Problems) -> set[str]:
    return {e.code for e in exc.items}


def test_create_fills_server_values_and_commits(vault, full, vault_dir):
    r = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    assert r["path"] == "10-notes/DB 이관 절차.md"
    note = vault.read("DB 이관 절차")
    assert note["properties"]["status"] == "draft"
    assert note["properties"]["author"] == "claude-app"
    assert note["sections"] == ["사전 조건", "절차", "확인 방법", "되돌리기"]
    log = subprocess.run(
        ["git", "-C", str(vault_dir), "log", "-1", "--format=%an|%s"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert log == "claude-app|create_note: 10-notes/DB 이관 절차.md"


def test_missing_section_and_property_reported_together(vault, full):
    secs = dict(HOWTO_SECTIONS)
    secs.pop("되돌리기")
    with pytest.raises(Problems) as e:
        vault.create(full, type="howto", title="절차 하나", properties={"hubs": ["[[데이터베이스]]"]}, sections=secs)
    assert {"missing_section", "missing_property"} <= codes(e.value)


def test_hub_must_exist(vault, full):
    with pytest.raises(Problems) as e:
        vault.create(full, type="howto", title="절차 둘", properties={**HOWTO_PROPS, "hubs": ["[[없는 허브]]"]},
                     sections=HOWTO_SECTIONS)
    assert "missing_link_target" in codes(e.value)


def test_duplicate_title_rejected(vault, full):
    vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    with pytest.raises(Problems) as e:
        vault.create(full, type="howto", title="db 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    assert "duplicate" in codes(e.value)


def test_date_prefix_rejected(vault, full):
    with pytest.raises(Problems) as e:
        vault.create(full, type="howto", title="2026-12-03 이관", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    assert "bad_title" in codes(e.value)


def test_sensitive_values_rejected_without_echo(vault, full):
    secs = {**HOWTO_SECTIONS, "절차": "10.20.30.40 에 접속\npassword: Hunter2!"}
    with pytest.raises(Problems) as e:
        vault.create(full, type="howto", title="접속 절차", properties=HOWTO_PROPS, sections=secs)
    d = e.value.to_dict()
    kinds = {f["kind"] for p in d["problems"] if p["error"] == "sensitive_content" for f in p["details"]["findings"]}
    assert {"ip", "password"} <= kinds
    assert "10.20.30.40" not in str(d) and "Hunter2" not in str(d)


def test_placeholder_is_fine(vault, full):
    secs = {**HOWTO_SECTIONS, "절차": "<IP-1> 서버에서 덤프"}
    vault.create(full, type="howto", title="덤프 절차", properties=HOWTO_PROPS, sections=secs)


def test_repeated_link_in_body_rejected(vault, full):
    secs = {**HOWTO_SECTIONS, "절차": "[[데이터베이스]] 참고"}
    with pytest.raises(Problems) as e:
        vault.create(full, type="howto", title="절차 셋", properties=HOWTO_PROPS, sections=secs)
    assert "repeated_link" in codes(e.value)


def test_log_name_and_customer_copied(vault, full):
    r = vault.create(
        full, type="log", title="", properties={"project": "[[A사 차세대 시스템 구축]]", "date": "2026-12-03"},
        sections={"한 일": "DB 이관", "변경 사항": "문자셋 변경", "다음 할 일": "검증"},
    )
    assert r["path"] == "40-logs/2026-12-03 A사 차세대 시스템 구축.md"
    assert r["filled_by_server"]["customer"] == "[[A사]]"


def test_reserved_properties_rejected(vault, full):
    with pytest.raises(NoteError) as e:
        vault.create(full, type="howto", title="x", properties={**HOWTO_PROPS, "status": "verified"},
                     sections=HOWTO_SECTIONS)
    assert e.value.code == "reserved_property"


def test_append_requires_current_version(vault, full):
    vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    v = vault.read("DB 이관 절차")["version"]
    vault.append_section(full, path="DB 이관 절차", base_hash=v, section="절차", content="4. 인덱스 재생성")
    with pytest.raises(NoteError) as e:
        vault.append_section(full, path="DB 이관 절차", base_hash=v, section="절차", content="5. 통계 갱신")
    assert e.value.code == "conflict"
    body = vault.read("DB 이관 절차")["body"]
    assert "4. 인덱스 재생성" in body and "5." not in body


def test_draft_grade_edits_any_unverified_note(vault, full, drafter):
    vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    v = vault.read("DB 이관 절차")["version"]
    vault.append_section(drafter, path="DB 이관 절차", base_hash=v, section="절차", content="x")
    with pytest.raises(NoteError) as e:
        vault.append_section(drafter, path="A사", base_hash=vault.read("A사")["version"], section="개요", content="x")
    assert e.value.code == "verified_note"


def test_verified_note_not_editable(vault, full):
    v = vault.read("A사")["version"]
    with pytest.raises(NoteError) as e:
        vault.append_section(full, path="A사", base_hash=v, section="개요", content="추가")
    assert e.value.code == "verified_note"


def test_read_grade_cannot_write(vault):
    with pytest.raises(NoteError) as e:
        vault.create(Agent("viewer", "read"), type="howto", title="x", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    assert e.value.code == "forbidden"


def test_set_properties_outdated_needs_replacement(vault, full):
    vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    v = vault.read("DB 이관 절차")["version"]
    with pytest.raises(NoteError):
        vault.set_properties(full, path="DB 이관 절차", base_hash=v, properties={"status": "outdated"})
    with pytest.raises(NoteError):
        vault.set_properties(full, path="DB 이관 절차", base_hash=v, properties={"status": "verified"})
    r = vault.set_properties(full, path="DB 이관 절차", base_hash=v,
                             properties={"aliases": ["마이그레이션 절차"]})
    assert r["ok"]
    assert vault.read("마이그레이션 절차")["path"] == "10-notes/DB 이관 절차.md"


def test_set_properties_cannot_break_required(vault, full):
    vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    v = vault.read("DB 이관 절차")["version"]
    with pytest.raises(Problems) as e:
        vault.set_properties(full, path="DB 이관 절차", base_hash=v, properties={"hubs": None})
    assert "missing_property" in codes(e.value)


def test_sealed_folder_returns_name_only(vault):
    r = vault.read("A사 운영 WAS 1 접속")
    assert r["sealed"] is True and "body" not in r
    assert "10.1.2.3" not in str(r)


def test_path_traversal_and_sealed_writes_blocked(vault, full):
    with pytest.raises(NoteError):
        vault.read("../etc/passwd")
    with pytest.raises(NoteError):
        vault.append_section(full, path="80-private/A사 운영 WAS 1 접속.md", base_hash="x", section="a", content="b")


def test_search_korean_short_words_and_filters(vault, full):
    vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    r = vault.search("이관 덤프")
    assert r["results"][0]["path"] == "10-notes/DB 이관 절차.md"
    assert vault.search("이관", type="troubleshooting")["count"] == 0
    assert vault.search("이관", hub="데이터베이스")["count"] == 1
    assert "10.1.2.3" not in str(vault.search("10.1"))


def test_backlinks(vault):
    r = vault.read("A사")
    assert "20-projects/A사 차세대 시스템 구축.md" in r["backlinks"]


def test_sensitive_values_accepted_by_default(vault_dir, tmp_path, full):
    # 기본 설정: 에이전트가 쓴 계정·비밀번호는 거부하지 않는다
    from note_server.core.vault import Vault

    v = Vault(vault_dir, tmp_path / "idx2.sqlite3", sync_interval=0)
    secs = {**HOWTO_SECTIONS, "절차": "원격 PC 계정명: 행정실7\n비밀번호: Hunter2!"}
    r = v.create(full, type="howto", title="원격 접속 절차", properties=HOWTO_PROPS, sections=secs)
    assert r["ok"] and "Hunter2!" in (vault_dir / r["path"]).read_text(encoding="utf-8")


def test_note_size_limit_and_title_chars(vault, drafter):
    from note_server.core.checks import MAX_BODY, MAX_PROP

    def codes(**kw):
        args = dict(type="howto", title="큰 노트", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
        args.update(kw)
        with pytest.raises(Problems) as e:
            vault.create(drafter, **args)
        return [x.code for x in e.value.items]

    assert codes(sections=dict(HOWTO_SECTIONS, 절차="가" * (MAX_BODY + 1))) == ["too_large"]
    assert codes(properties=dict(HOWTO_PROPS, summary="가" * (MAX_PROP + 1))) == ["too_large"]
    for bad in ("a\nb", "tab\there", "\u202egnp.exe", ".hidden", "-rf", "끝.", "a\x00b"):
        assert "bad_title" in codes(title=bad), bad
    r = vault.create(drafter, type="howto", title="크기 안쪽", properties=HOWTO_PROPS,
                     sections=dict(HOWTO_SECTIONS, 절차="가나다 " * 40_000))
    note = vault.read(r["path"])
    with pytest.raises(Problems) as e:  # 덧붙여서 상한을 넘는 것도 막는다
        vault.append_section(drafter, path=r["path"], base_hash=note["version"], section="절차", content="가" * 50_000)
    assert [x.code for x in e.value.items] == ["too_large"]
