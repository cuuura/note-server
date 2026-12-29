"""검색어 풀기(조사·같은 뜻의 말)와 결과 차례."""
import pytest

from note_server.core.errors import NoteError
from note_server.core.query import parse


def _put(vault, path, title, body, **props):
    p = vault.root / path / f"{title}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    head = "\n".join(f"{k}: {v}" for k, v in {"status": "verified", **props}.items())
    p.write_text(f"---\n{head}\n---\n\n{body}\n", encoding="utf-8")


@pytest.fixture
def notes(vault):
    _put(vault, "10-notes", "로그인 후 패스워드 초기화 실패", "패스워드 초기화가 진행되지 않았다.", type="troubleshooting")
    _put(vault, "10-notes", "옛 비밀번호 초기화 비밀번호", "비밀번호 초기화 비밀번호 초기화", type="troubleshooting", status="outdated")
    _put(vault, "10-notes", "인증번호가 다르게 표시됨", "OTP와 서버 시각이 다르다.", type="troubleshooting")
    _put(vault, "10-notes", "웹훅 자동 배포", "빌드 뒤에 배포한다. jdbc 설정.", type="howto")
    _put(vault, "00-inbox", "배포 배포 원본", "배포 배포 배포 배포", type="inbox", status="done")
    _put(vault, "15-concepts", "김하은", "동료", type="person", aliases="[하은 과장]")
    _put(vault, "15-concepts", "김하나", "다른 사람", type="person")
    vault.index.sync()
    return vault


def titles(vault, q, **kw):
    return [r["title"] for r in vault.search(q, **kw)["results"]]


def test_same_meaning_and_old_notes_last(notes):
    assert titles(notes, "비밀번호 초기화") == ["로그인 후 패스워드 초기화 실패", "옛 비밀번호 초기화 비밀번호"]
    assert "ambiguous" not in notes.search("비밀번호 초기화")


@pytest.mark.parametrize("q", ["배포가 안 될 때", "배포를", "배포하는"])
def test_particles_and_fillers(notes, q):
    assert titles(notes, q) == ["웹훅 자동 배포", "배포 배포 원본"]


def test_partial_only_when_nothing_matches_all(notes):
    r = notes.search("OTP 번호가 안 맞아요")
    assert r["partial"] and r["results"][0]["title"] == "인증번호가 다르게 표시됨"
    assert "partial" not in notes.search("인증번호 표시")
    assert notes.search("전혀없는말")["count"] == 0
    assert notes.search("전혀없는말 또없는말 배포")["count"] == 0  # 절반이 안 되게 맞으면 내놓지 않는다


def test_names_keep_their_last_letter(notes):
    assert titles(notes, "김하은") == ["김하은"]
    assert titles(notes, "김하은이") == ["김하은"]


def test_short_english_word_is_a_whole_word(notes):
    assert notes.search("데이터베이스 배포").get("partial")  # db가 jdbc에 맞지 않는다
    assert "웹훅 자동 배포" in titles(notes, "jdbc")


def test_parse():
    assert [t.alts[0].text for t in parse("2차 인증이 왜 안 돼요?")] == ["2차 인증"]
    assert [t.alts[0].text for t in parse("안")] == ["안"]
    assert parse("") == []
    assert {"초기화가", "초기화"} <= {a.text for a in parse("초기화가")[0].alts}


def test_paging_says_how_many_are_left(vault):
    for i in range(12):
        _put(vault, "00-inbox", f"자료 {i:02}", "글", type="inbox", status="new")
    vault.index.sync()
    a = vault.search("", type="inbox", limit=10)
    assert (a["count"], a["total"], a["has_more"], a["next_offset"]) == (10, 12, True, 10) and "ambiguous" not in a
    b = vault.search("", type="inbox", limit=10, offset=10)
    assert b["count"] == 2 and "has_more" not in b
    assert len({r["path"] for r in a["results"] + b["results"]}) == 12
    end = vault.search("", type="inbox", offset=12)
    assert end["count"] == 0 and end["total"] == 12 and "이 뒤로는" in end["hint"]


def test_type_takes_template_names(vault):
    _put(vault, "50-schedule", "접속 장애", "글", type="task", form="issue", date="2026-12-29")
    _put(vault, "50-schedule", "정기 점검", "글", type="task", date="2026-12-30")
    _put(vault, "50-schedule", "견적 보내기", "글", type="task", due="2026-12-30")
    vault.index.sync()
    assert titles(vault, "", type="issue") == titles(vault, "", type="요청·장애") == ["접속 장애"]
    assert titles(vault, "", type="event") == ["정기 점검"] and titles(vault, "", type="todo") == ["견적 보내기"]
    assert len(titles(vault, "", type="task")) == 3
    with pytest.raises(NoteError):
        vault.search("", type="없는 종류")
