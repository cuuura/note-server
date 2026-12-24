"""검토 의견과 반영 내용은 노트 본문이 아니라 검토 기록(이력의 비고)에 남는다."""
import json

import pytest

from note_server.core.errors import NoteError
from note_server.core.reviews import cut_section, parse_section
from note_server.core.vault import Agent, Vault

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

AI = Agent("me-ai", "draft", via="Claude")


def _draft(vault, title="DB 이관 절차", agent=AI):
    return vault.create(agent, type="howto", title=title, properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)


def _comment(vault, r, text):
    v = vault.read(r["path"])["version"]
    return vault.review("me", path=r["path"], base_hash=v, action="comment", comment=text)


def test_comment_then_ai_reply(vault, vault_dir):
    r = _draft(vault)
    before = (vault_dir / r["path"]).read_bytes()
    _comment(vault, r, "되돌리기 절차 보강")
    assert (vault_dir / r["path"]).read_bytes() == before
    got = vault.read(r["path"])
    assert [(c["who"], c["comment"]) for c in got["review_comments"]] == [("me", "되돌리기 절차 보강")]
    found = vault.search("", commented=True)["results"]
    assert [(x["path"], x["review_comments"]) for x in found] == [(r["path"], 1)]

    # 알리지 않고 고치면 결과로 일러 주고, 의견은 남아 있다
    out = vault.edit_draft(AI, path=r["path"], base_hash=got["version"], sections={"되돌리기": "백업본을 다시 넣는다."})
    assert out["open_review_comments"] == 1 and "review_note" in out["review_hint"]
    out = vault.edit_draft(AI, path=r["path"], base_hash=out["version"], sections={"되돌리기": "백업본으로 바꾼 뒤 확인한다."},
                           review_note="되돌리기에 확인 단계 추가")
    assert "open_review_comments" not in out
    got = vault.read(r["path"])
    assert "review_comments" not in got and "확인 단계 추가" not in got["body"]
    assert vault.search("", commented=True)["results"] == []
    rows = vault.history(r["path"])
    # 같은 초에 끝나면 순서는 정해지지 않으니 내용만 본다
    assert {(x["who"], x["what"], x["note"]) for x in rows if x["note"]} == {
        ("Claude", "초안 다시 씀", "되돌리기에 확인 단계 추가"), ("me", "검토 의견", "되돌리기 절차 보강")}
    assert len(rows) == 4 and not any(x["open"] for x in rows)


def test_note_only_and_old_way(vault):
    r = _draft(vault)
    _comment(vault, r, "요약 다듬기")
    out = vault.edit_draft(AI, path=r["path"], base_hash=r["version"], review_note="이미 고쳐져 있음")
    assert out["version"] == r["version"] and "review_comments" not in vault.read(r["path"])
    # 예전 안내대로 본문 섹션에 '반영함'을 적어도 기록으로 간다
    _comment(vault, r, "제목 확인")
    vault.append_section(AI, path=r["path"], base_hash=r["version"], section="검토 의견", content="- 반영함: 제목 확인함")
    got = vault.read(r["path"])
    assert "검토 의견" not in got["body"] and "review_comments" not in got
    assert vault.history(r["path"])[0]["note"] == "제목 확인함"
    with pytest.raises(NoteError):  # 남이 만든 초안에는 못 적는다
        vault.edit_draft(Agent("other", "draft"), path=r["path"], base_hash=r["version"], review_note="x")


def test_approve_closes_and_secret_value_linked(vault, tmp_path):
    vault.private_root = tmp_path / "vault" / "80-private"
    (vault.private_root / "A사 운영 WAS 1 접속.md").write_text("---\ntype: secret\nip: 10.1.2.3\n---\n", encoding="utf-8")
    r = _draft(vault)
    _comment(vault, r, "주소가 10.1.2.3 인지 확인")
    stored = next((vault.root / ".note-server/reviews").glob("n*.json")).read_text(encoding="utf-8")
    assert "10.1.2.3" not in stored and "A사 운영 WAS 1 접속" in stored
    vault.review("me", path=r["path"], base_hash=r["version"], action="approve")
    assert "review_comments" not in vault.read(r["path"])


def test_log_follows_trash_and_erase(vault, full):
    r = _draft(vault)
    _comment(vault, r, "보강")
    d = vault.delete(full, note=r["path"])
    vault.restore(full, d["trash_id"])
    assert vault.read(r["path"])["review_comments"][0]["comment"] == "보강"
    d = vault.delete(full, note=r["path"])
    vault.erase(full, [d["trash_id"]])
    assert not list((vault.root / ".note-server/reviews").glob("n*.json"))


OLD = """## 검토 의견

- 2026-12-20 10:00 me: 되돌리기 보강
둘째 줄
- 반영함: 되돌리기 추가
- 2026-12-21 11:00 me: 제목 고치기"""


def test_parse_old_section():
    rest, content = cut_section(f"---\ntype: howto\n---\n\n## 절차\n\n1. 가\n\n{OLD}\n\n## 뒤\n\n글\n")
    assert rest == "---\ntype: howto\n---\n\n## 절차\n\n1. 가\n\n## 뒤\n\n글\n"
    assert [(e.kind, e.text) for e in parse_section(content)] == [
        ("comment", "되돌리기 보강\n둘째 줄"), ("reply", "되돌리기 추가"), ("comment", "제목 고치기")]
    assert parse_section("사람이 직접 쓴 글") is None


def test_move_old_sections_once(vault, vault_dir, tmp_path):
    a, b, c = _draft(vault), _draft(vault, "승인된 절차"), _draft(vault, "직접 쓴 절차")
    for r, sec in ((a, OLD), (b, OLD), (c, "## 검토 의견\n\n내가 쓴 글")):
        p = vault_dir / r["path"]
        t = p.read_text(encoding="utf-8")
        if r is b:
            t = t.replace("status: draft", "status: verified")
        p.write_text(t.rstrip() + "\n\n" + sec + "\n", encoding="utf-8")
    (vault_dir / ".note-server/reviews/.moved").unlink()
    v = Vault(vault_dir, tmp_path / "index.sqlite3", sync_interval=0)
    got = v.read(a["path"])
    assert "검토 의견" not in got["body"] and [x["comment"] for x in got["review_comments"]] == ["제목 고치기"]
    assert "검토 의견" not in v.read(b["path"])["body"] and "review_comments" not in v.read(b["path"])
    assert "내가 쓴 글" in v.read(c["path"])["body"]
    notes = [(x["who"], x["what"], x["note"]) for x in v.history(a["path"]) if x["note"]]
    assert ("me", "검토 의견", "제목 고치기") in notes and ("AI", "의견 답변", "되돌리기 추가") in notes
    n = len(json.loads(next((vault_dir / ".note-server/reviews").glob(f"n{a['number']}.json")).read_text(encoding="utf-8")))
    Vault(vault_dir, tmp_path / "index.sqlite3", sync_interval=0)  # 다시 떠도 그대로
    assert n == 3 and len(v.reviews.load(a["number"], a["path"])) == 3
