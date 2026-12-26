"""이유가 보이는 연결: 이유·누가 이었는지, 언급한 문장, 끊기와 되돌리기, AI가 다시 잇지 못함."""
import pytest

from note_server.core.errors import NoteError
from note_server.core.relate import keep_reasons, reason_of, sentence_with
from note_server.core.vault import Agent

from .test_review import PW, _client, _csrf

AI = Agent("me", "draft", via="Claude")
ME = Agent("me", "full")
WHY = "같은 종류의 문제. 그때 고친 방법 참고"


def _ref(vault, title, body="내용", **props):
    return vault.create(AI, type="reference", title=title, properties={"hubs": ["[[데이터베이스]]"], "source": "직접 확인", **props},
                        sections={"내용": body})


@pytest.fixture
def pair(vault):
    a = _ref(vault, "메뉴 인증 오류 조치")
    b = _ref(vault, "외부링크 로그인 우회", "[[메뉴 인증 오류 조치]]", related=[f"[[메뉴 인증 오류 조치]] {WHY}"])
    return vault, a, b


def _related(vault, path):
    return vault.read(path)["properties"].get("related")


def test_text_helpers():
    assert reason_of("[[가]] — 같은 원인") == "같은 원인" and reason_of("[[가|나]]") == ""
    assert keep_reasons(["[[가]]", "[[다]]"], ["[[가]] 이유", "[[나]] 이유"]) == ["[[가]] 이유", "[[다]]"]
    body = "```\n[[가]]\n```\n- 앞 문장이다. [[가|그 노트]]를 보고 고쳤다. 뒤 문장이다."
    assert sentence_with(body, "가") == ("그 노트를 보고 고쳤다.", "그 노트")


def test_reason_and_who_on_both_sides(pair):
    vault, a, b = pair
    for here, there in ((a, b), (b, a)):
        [x] = vault.connections(here["path"])["related"]
        assert (x["path"], x["why"], x["by"]) == (there["path"], WHY, "Claude")
    c = _ref(vault, "주간 정리", "이번 주에는 [[메뉴 인증 오류 조치]]를 다시 봤다.")
    got = vault.connections(a["path"])
    assert [(m["path"], m["text"]) for m in got["mentions"]] == [(c["path"], "이번 주에는 메뉴 인증 오류 조치를 다시 봤다.")]


def test_cut_from_either_side_and_ai_cannot_relink(pair):
    vault, a, b = pair
    vault.cut_link("me", a["path"], b["path"])  # 적힌 곳은 b인데 a 화면에서 끊는다
    assert not _related(vault, b["path"]) and vault.connections(a["path"])["related"] == []
    ver = lambda x: vault.read(x["path"])["version"]  # noqa: E731
    for here, there in ((a, "외부링크 로그인 우회"), (b, "메뉴 인증 오류 조치")):
        with pytest.raises(NoteError) as e:
            vault.set_properties(AI, path=here["path"], base_hash=ver(here), properties={"related": [f"[[{there}]] 다시"]})
        assert e.value.code == "cut_link"
    vault.uncut_link("me", b["path"], a["path"])
    assert _related(vault, b["path"]) == [f"[[메뉴 인증 오류 조치]] {WHY}"]
    [x] = vault.connections(b["path"])["related"]
    assert x["by"] == "Claude" and vault.connections(b["path"])["cut"] == []


def test_person_relinking_lifts_the_cut(pair):
    vault, a, b = pair
    vault.cut_link("me", b["path"], a["path"])
    r = vault.set_properties(ME, path=b["path"], base_hash=vault.read(b["path"])["version"],
                             properties={"related": ["[[메뉴 인증 오류 조치]]"]})
    assert vault.connections(b["path"])["cut"] == []
    r = vault.set_properties(AI, path=b["path"], base_hash=r["version"], properties={"related": [f"[[메뉴 인증 오류 조치]] {WHY}"]})
    assert r["ok"]


def test_verified_note_keeps_status_and_proposal_is_checked(pair):
    vault, a, b = pair
    p = vault.root / b["path"]
    p.write_text(p.read_text(encoding="utf-8").replace("status: draft", "status: verified"), encoding="utf-8")
    vault.index.sync()
    vault.cut_link("me", b["path"], a["path"])
    d = vault.read(b["path"])
    assert d["properties"]["status"] == "verified" and not d["properties"].get("related")
    with pytest.raises(NoteError) as e:
        vault.propose_edit(AI, note=b["path"], base_hash=d["version"], reason="잇기",
                           properties={"related": ["[[메뉴 인증 오류 조치]] 다시"]})
    assert e.value.code == "cut_link"


def test_hints_ask_for_reason(vault):
    _ref(vault, "메뉴 인증 오류 조치")
    r = _ref(vault, "외부링크 로그인 우회", related=["[[메뉴 인증 오류 조치]]"])
    assert "no_reason" in {h["code"] for h in r["link_hints"]}
    r = _ref(vault, "다른 노트", related=[f"[[메뉴 인증 오류 조치]] {WHY}"])
    assert "no_reason" not in {h["code"] for h in r.get("link_hints", [])}


def test_web_cut_and_undo(pair, tmp_path):
    vault, a, b = pair
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    url = f"/notes/n/{b['number']}" if b.get("number") else f"/notes/n/{vault.ref_of(b['path'])}"
    page = c.get(url).text
    assert "관련 노트 1" in page and WHY in page and "Claude가 이음" in page
    data = {"csrf": _csrf(page), "n": vault.ref_of(b["path"]), "to": vault.ref_of(a["path"]), "act": "cut"}
    assert c.post("/notes/unlink", data={**data, "csrf": "x"}).status_code == 400 and _related(vault, b["path"])
    page = c.post("/notes/unlink", data=data).text
    assert "연결을 끊었어요" in page and "관련 노트 0" in page and not _related(vault, b["path"])
    page = c.post("/notes/unlink", data={**data, "act": "undo"}).text
    assert "관련 노트 1" in page and "연결을 끊었어요" not in page
