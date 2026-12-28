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
    assert "볼트 점검" in page and "속성을 읽을 수 없는 노트" in page and "깨진 노트" in page
    assert "고칠 것 1건" in c.get("/notes").text
    # 빈 속성·항목은 한국어 이름으로 모아 보인다. 이어지지 않은 노트는 점검 뒤에 바뀌었어도(영역 채움 등) 남는다
    (vault_dir / "10-notes" / "외딴 메모.md").write_text("---\ntype: reference\nstatus: draft\n---\n\n글\n", encoding="utf-8")
    run(vault, LintOptions(), now=time.time() - 60)
    page = c.get("/notes/lint").text
    assert "허브, 요약" in page or "허브, 출처" in page
    assert "연결이 없는 노트" in page


def _ref(vault_dir, name, body, props="hubs: ['[[데이터베이스]]']\nsummary: 요약\nstatus: verified\n"):
    p = vault_dir / "10-notes" / f"{name}.md"
    p.parent.mkdir(exist_ok=True)
    p.write_text(f"---\ntype: reference\n{props}---\n\n{body}\n", encoding="utf-8")
    return p


def test_format_problems_are_fixed_by_server(vault, vault_dir):
    """뜻이 바뀌지 않는 형식 위반은 린터가 고치고 목록에 올리지 않는다."""
    p = _ref(vault_dir, "연결 정리", "## 내용\n\n[[데이터베이스|DB]]와 [[데이터베이스]]. [[2026-12-10]] 확인.\n\n```\n[[데이터베이스]]\n```")
    q = _ref(vault_dir, "이름만", "## 내용\n\n글", "hubs: 데이터베이스\nsummary: '[[데이터베이스]] 요약'\nstatus: draft\n")
    vault.index.sync()
    rep = run(vault, LintOptions(), now=LATER).report
    text = p.read_text(encoding="utf-8")
    assert "DB와 데이터베이스. 2026-12-10 확인." in text and "```\n[[데이터베이스]]\n```" in text
    assert "status: verified" in text  # 형식만 고쳤으니 검증됨은 그대로
    note = Note.parse(q.read_text(encoding="utf-8"))
    assert note.properties["hubs"] == ["[[데이터베이스]]"] and note.properties["summary"] == "데이터베이스 요약"
    left = {v["code"] for rel in ("10-notes/연결 정리.md", "10-notes/이름만.md") for v in rep["violations"].get(rel, [])}
    assert not left & {"repeated_link", "link_not_allowed", "bad_link"}


def test_format_fix_respects_ignored_rules(vault, vault_dir):
    p = _ref(vault_dir, "그대로 둘 것", "## 내용\n\n[[데이터베이스]]")
    vault.index.sync()
    vault.profile.set_ignore(["repeated_link"])
    run(vault, LintOptions(), now=LATER)
    assert "\n[[데이터베이스]]" in p.read_text(encoding="utf-8")


def test_leftover_corrections():
    from note_server.linter.findings import leftovers

    def found(body, status="verified"):
        return [x["section"] for x in leftovers(Note.parse(f"---\ntype: reference\nstatus: {status}\n---\n\n{body}\n"))]

    assert found("## 원인\n\n추정.\n\n**정정 (작업자 확인):** 설정이 달랐다.") == ["원인"]
    assert found("## 환경\n\n- 위의 '확인 전'은 작성 당시 상태이며 확인 완료로 정정한다.") == ["환경"]
    assert found("## 해결\n\n이 내용이 앞의 통화 중간 상황을 대체한다.") == ["해결"]
    # 이미 고쳐 쓴 것, 본문 내용, 경과, 코드, 지난 내용은 잡지 않는다
    assert found("## 원인\n\n표기를 '김윤희'로 정정했다.") == []
    assert found("## 할 일\n\n기존 장비를 새 장비로 대체한다. 사용자 정정에서 정했다.") == []
    assert found("## 경과\n\n- 정정: 날짜가 달랐다.") == []
    assert found("## 절차\n\n```\n정정: 1\n```") == []
    assert found("## 원인\n\n정정: 달랐다.", "outdated") == []


def test_not_a_problem_stays_hidden(vault, full, vault_dir, tmp_path):
    """'문제 아님'을 누르면 다시 점검해도 나오지 않고, 내용이 바뀌어 새 문제가 되면 나온다. 되돌릴 수 있다."""
    import html
    import re

    from .test_review import PW, _client

    p = _ref(vault_dir, "장애 정리", "## 내용\n\n추정.\n\n정정: 설정이 달랐다.\n\n[[A사]]")
    vault.index.sync()
    run(vault, LintOptions(), now=time.time())
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})

    def section(page):
        m = re.search(r'<details class="lsec" id="leftovers".*?</details>', page, re.S)
        return m.group(0) if m else ""

    def form(part):
        return {"csrf": re.search(r'name="csrf" value="(\w+)"', part).group(1),
                "k": [html.unescape(k) for k in re.findall(r'name="k" value="([^"]+)"', part)]}

    page = section(c.get("/notes/lint").text)
    assert "장애 정리" in page and "정정: 설정이 달랐다." in page and "AI에 줄 말 복사" in page
    assert "요청이 만료됐어요" in c.post("/notes/lint/ok", data={"k": form(page)["k"]}).text
    r = c.post("/notes/lint/ok", data=form(page))
    assert "문제 아님으로 뒀어요" in r.text and not section(r.text)
    run(vault, LintOptions(), now=LATER)
    page = c.get("/notes/lint").text
    assert not section(page) and "문제 아님으로 둔 것" in page

    # 고친 노트는 다음 점검을 기다리지 않고 다시 본다. 새로 덧붙은 정정만 나온다
    p.write_text(p.read_text(encoding="utf-8") + "\n정정: 날짜도 달랐다.\n", encoding="utf-8")
    run(vault, LintOptions(), now=time.time() - 60)
    part = section(c.get("/notes/lint").text)
    assert "날짜도 달랐다" in part and "설정이 달랐다" not in part

    undo = re.search(r'<details class="lsec" id="hidden".*?</details>', c.get("/notes/lint").text, re.S).group(0)
    assert "다시 목록에 올렸어요" in c.post("/notes/lint/undo", data=form(undo)).text
    assert "설정이 달랐다" in section(c.get("/notes/lint").text)

    p.write_text(re.sub(r"정정: .*\n", "", p.read_text(encoding="utf-8")), encoding="utf-8")
    assert not section(c.get("/notes/lint").text)  # 고치면 바로 사라진다
