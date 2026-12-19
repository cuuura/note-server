import subprocess
import time

from note_server.core.note import Note, body_links
from note_server.linter import LintOptions, load_report, run
from note_server.linter.autolink import Term, link_first

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

CONCEPT = """---
type: concept
aliases: [오라클]
status: draft
---

## 정의

DBMS

## 버전별 주의점

확인 필요
"""

LATER = time.time() + 3600  # 조용한 시간이 지난 시점


def _seed_concepts(vault_dir):
    (vault_dir / "15-concepts").mkdir(exist_ok=True)
    (vault_dir / "15-concepts" / "Oracle.md").write_text(CONCEPT, encoding="utf-8")
    (vault_dir / "15-concepts" / "Oracle 19c.md").write_text(CONCEPT.replace("[오라클]", "[]"), encoding="utf-8")


def _author_log(vault_dir):
    return subprocess.run(["git", "-C", str(vault_dir), "log", "--format=%an %s"],
                          capture_output=True, text=True, check=True).stdout


def test_parser_ignores_headings_and_links_in_code():
    n = Note.parse("---\ntype: howto\n---\n\n## 절차\n\n```md\n## 예시 제목\n[[가짜]]\n```\n\n[[진짜]]\n")
    assert [s.name for s in n.sections] == ["절차"]
    assert body_links(n.body) == ["진짜"]


def test_link_first_rules():
    terms = [Term("Oracle", "Oracle"), Term("오라클", "Oracle"), Term("Oracle 19c", "Oracle 19c")]
    text = "## 절차\n\n`Oracle` 명령. Oracle 19c에서 이관. 오라클 백업. OracleX 아님.\n"
    out, ch = link_first(text, terms, set())
    assert "[[Oracle 19c]]에서" in out
    assert "[[Oracle|오라클]]" in out
    assert "`Oracle`" in out and "OracleX" in out
    assert {c.target for c in ch} == {"Oracle 19c", "Oracle"}
    out2, ch2 = link_first(text, terms, {"oracle"})
    assert all(c.target != "Oracle" for c in ch2)


def test_report_mode_normalizes_but_does_not_link(vault, full, vault_dir):
    _seed_concepts(vault_dir)
    vault.index.sync()
    secs = {**HOWTO_SECTIONS, "절차": "Oracle 19c 덤프\n\n\n\n오라클 적재   "}
    r = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=secs)
    res = run(vault, LintOptions(), now=LATER)
    text = (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "\n\n\n" not in text and "적재   " not in text
    assert "[[Oracle" not in text.split("---", 2)[2]
    assert res.linked[r["path"]] == ["Oracle"]  # Oracle 19c는 속성(applies_to)에 이미 있음
    assert "linter lint: 형식 정리" in _author_log(vault_dir)
    report = load_report(vault)["report"]
    assert report["autolink"] == {"mode": "report", "candidates": {r["path"]: ["Oracle"]}}
    assert not (vault_dir / "90-meta" / "린터 보고.md").exists()
    status = subprocess.run(["git", "-C", str(vault_dir), "status", "--porcelain"],
                            capture_output=True, text=True, check=True).stdout
    assert ".note-server/" not in status  # 보고 파일은 git에 안 들어간다


def test_apply_mode_links_and_skips_recent_files(vault, full, vault_dir):
    _seed_concepts(vault_dir)
    vault.index.sync()
    secs = {**HOWTO_SECTIONS, "절차": "오라클 적재"}
    r = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=secs)
    run(vault, LintOptions(autolink="apply"), now=time.time())  # 방금 쓴 파일은 건드리지 않음
    assert "[[Oracle|오라클]]" not in (vault_dir / r["path"]).read_text(encoding="utf-8")
    run(vault, LintOptions(autolink="apply"), now=LATER)
    assert "[[Oracle|오라클]] 적재" in (vault_dir / r["path"]).read_text(encoding="utf-8")


def test_unchanged_vault_writes_nothing(vault, vault_dir):
    run(vault, LintOptions(), now=LATER)
    before = _author_log(vault_dir)
    res = run(vault, LintOptions(), now=LATER)
    assert res.normalized == [] and res.report_written is False
    assert _author_log(vault_dir) == before


def test_report_findings(vault, full, vault_dir):
    (vault_dir / "10-notes").mkdir(exist_ok=True)
    (vault_dir / "10-notes" / "외딴 메모.md").write_text("---\ntype: reference\n---\n\n그냥 글\n", encoding="utf-8")
    (vault_dir / "10-notes" / "깨진 노트.md").write_text("---\n: : :\n---\n", encoding="utf-8")
    for i in range(3):
        (vault_dir / "10-notes" / f"참조 {i}.md").write_text(
            f"---\ntype: reference\n---\n\n[[없는 노트]] {i}\n", encoding="utf-8")
    (vault_dir / "10-notes" / "DB-이관 절차.md").write_text("---\ntype: reference\n---\n\n[[A사]]\n", encoding="utf-8")
    (vault_dir / "10-notes" / "DB 이관절차.md").write_text("---\ntype: reference\n---\n\n[[A사]]\n", encoding="utf-8")
    vault.index.sync()
    rep = run(vault, LintOptions(), now=LATER).report
    assert "10-notes/외딴 메모.md" in rep["orphans"]
    assert "10-notes/깨진 노트.md" in rep["broken_frontmatter"]
    assert rep["ghost_candidates"]["없는 노트"] == [f"10-notes/참조 {i}.md" for i in range(3)]
    assert ["10-notes/DB 이관절차.md", "10-notes/DB-이관 절차.md"] in rep["duplicates"]
    items = rep["violations"]["10-notes/외딴 메모.md"]
    hit = next(v for v in items if v["message"] == "reference 노트에는 'hubs' 속성이 필요합니다.")
    assert hit["code"] == "missing_property" and hit["rule"] == "필수 속성 없음"
    assert any(v["code"] == "missing_section" and v.get("fix") for v in items)


def test_ignored_rules_drop_from_report_and_allow_save(vault, full, vault_dir):
    """공간 설정에서 무시한 규칙은 점검에 안 뜨고, 그 규칙만 어긋난 노트는 저장된다."""
    (vault_dir / "10-notes").mkdir(exist_ok=True)
    (vault_dir / "10-notes" / "메모.md").write_text("---\ntype: reference\nstatus: draft\n---\n\n그냥 글\n", encoding="utf-8")
    vault.index.sync()
    codes = {v["code"] for v in run(vault, LintOptions(), now=LATER).report["violations"]["10-notes/메모.md"]}
    assert {"missing_property", "missing_section"} <= codes

    vault.profile.set_ignore(["missing_property", "missing_section"])
    rep = run(vault, LintOptions(), now=LATER).report
    assert "10-notes/메모.md" not in rep["violations"]
    r = vault.create(full, type="howto", title="속성 없는 절차", properties={}, sections={"절차": "1. 끝"})
    assert r["ok"]

    import pytest

    with pytest.raises(ValueError):
        vault.profile.set_ignore(["unknown_type"])


def test_sensitive_not_reported_when_saves_accept_it(vault, full, vault_dir):
    """저장 때 민감 정보를 받는 설정이면(기본) 점검에서도 '저장 규칙 위반'으로 띄우지 않는다."""
    vault.create(full, type="howto", title="접속 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    p = vault_dir / "10-notes" / "접속 절차.md"
    p.write_text(p.read_text(encoding="utf-8") + "\n접속 10.1.2.3 비밀번호: Abcd1234!\n", encoding="utf-8")
    vault.index.sync()
    vault.reject_sensitive = False
    rep = run(vault, LintOptions(), now=LATER).report
    assert "10-notes/접속 절차.md" not in rep["violations"]
    assert rep["sensitive"]["10-notes/접속 절차.md"] == {"ip": 1, "password": 1}  # 막지 않고 경고로
    vault.reject_sensitive = True
    items = run(vault, LintOptions(), now=LATER).report["violations"]["10-notes/접속 절차.md"]
    assert [v["rule"] for v in items] == ["민감 정보"]
    assert run(vault, LintOptions(), now=LATER).report["sensitive"] == {}


def test_big_hub_and_too_common(vault, full, vault_dir):
    _seed_concepts(vault_dir)
    vault.index.sync()
    for i in range(3):
        vault.create(full, type="howto", title=f"절차 {i}",
                     properties={"hubs": ["[[데이터베이스]]" if i else "[[서버·OS]]"], "applies_to": ["[[Oracle]]"]},
                     sections=HOWTO_SECTIONS)
    rep = run(vault, LintOptions(hub_max=1, common_min=3, common_hubs=2), now=LATER).report
    assert rep["big_hubs"] == {"데이터베이스": 2}
    assert "Oracle" in rep["too_common"]


def test_bases_created_and_hub_embed(vault, full, vault_dir):
    run(vault, LintOptions(), now=LATER)
    assert (vault_dir / "90-meta" / "대시보드.base").exists()
    assert (vault_dir / "90-meta" / "허브 노트.base").exists()
    assert (vault_dir / "90-meta" / "수집함.base").exists()
    (vault_dir / "90-meta" / "대시보드.base").write_text("filters: {}\n", encoding="utf-8")
    run(vault, LintOptions(), now=LATER)  # 사람이 고친 것은 덮지 않는다
    assert (vault_dir / "90-meta" / "대시보드.base").read_text(encoding="utf-8") == "filters: {}\n"
    r = vault.create(full, type="hub", title="네트워크·보안", sections={})
    text = (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "![[허브 노트.base]]" in text
    rep = run(vault, LintOptions(), now=LATER).report
    assert "허브 노트.base" not in rep["ghosts"]


def test_old_report_note_is_removed(vault, vault_dir):
    (vault_dir / "90-meta").mkdir(exist_ok=True)
    (vault_dir / "90-meta" / "린터 보고.md").write_text("# 린터 보고\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(vault_dir), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(vault_dir), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "old"],
                   check=True)
    run(vault, LintOptions(), now=LATER)
    assert not (vault_dir / "90-meta" / "린터 보고.md").exists()
    assert "linter lint: 보고 노트 지움" in _author_log(vault_dir)


def test_lint_page(vault, full, vault_dir, tmp_path):
    from .test_review import PW, _client

    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    assert "아직 점검 결과가 없어요" in c.get("/notes/lint").text
    (vault_dir / "10-notes").mkdir(exist_ok=True)
    (vault_dir / "10-notes" / "깨진 노트.md").write_text("---\ntype: [\n---\n본문\n", encoding="utf-8")
    run(vault, LintOptions(), now=LATER)
    page = c.get("/notes/lint").text
    assert "볼트 점검" in page and "깨진 프론트매터" in page and "깨진 노트" in page
    assert "고쳐야 할 노트" in c.get("/notes").text
