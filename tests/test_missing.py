"""빠진 연결: 뜻이 비슷한 짝 고르기, 빼기, 내 Claude로 잇기, 결과와 끊기."""
import re

import numpy as np
import pytest

from note_server.core import claude_link
from note_server.core.errors import NoteError
from note_server.core.vault import Agent
from note_server.gateway.accounts import Accounts

from .test_check import _start
from .test_claude_link import ID, TOKEN, WATCH, Claude
from .test_issue_progress import AI, _login
from .test_query import _put

ME = Agent("me", "full")
TOPICS = ("차트", "백업", "인증")
WHY = "같은 화면을 이어서 고친 일"


def embed(text):
    v = np.array([float(w in text) for w in TOPICS] + [0.01], np.float32)
    return v / np.linalg.norm(v)


def _sync(vault):
    vault.index.sync()
    vault.meaning.embed = embed
    vault.meaning.refresh()


@pytest.fixture
def notes(vault):
    _put(vault, "10-notes", "차트 항목 누락", "## 내용\n\n결과 차트에 빠진 항목이 있어서 다시 그렸다.", type="howto", number=901, status="draft")
    _put(vault, "10-notes", "막대 차트로 바꾸기", "## 내용\n\n가로 막대 차트로 바꾸는 절차를 적는다.", type="howto", number=902, status="verified")
    _put(vault, "10-notes", "백업 실패", "백업이 멈췄다.", type="howto", number=903, status="verified")
    _put(vault, "50-schedule", "백업 용량 늘리기", "백업 공간을 늘린다.", type="task", number=904, status="verified")
    _put(vault, "10-notes", "인증 안내", "인증 방법", type="howto", number=905, status="draft")
    _put(vault, "10-notes", "옛 인증 안내", "인증", type="howto", number=906, status="outdated")
    _put(vault, "80-private", "인증 비밀", "인증", type="secret", number=907)
    _put(vault, "50-schedule", "인증서 점검", "인증", type="task", number=908, status="draft", repeat="매월")
    _sync(vault)
    return vault


def _pairs(vault):
    return {tuple(sorted((x["a"], x["b"]))) for x in vault.missing_links()}


def _related(vault, n):
    return vault.read(f"#{n}")["properties"].get("related")


@pytest.fixture
def claude(monkeypatch):
    c = Claude()
    monkeypatch.setattr(claude_link, "_open", c)
    return c


def test_pairs_skip_linked_cut_secret_old_and_repeating(notes):
    assert _pairs(notes) == {(901, 902), (903, 904)}
    assert any("차트" in x["text"] for x in notes.missing_links())
    notes.missing_skip("me", 902, 901)
    assert _pairs(notes) == {(903, 904)}
    notes.missing_skip("me", 901, 902, False)
    _put(notes, "10-notes", "차트 항목 누락", "차트", type="howto", number=901, status="draft", related=f"'[[막대 차트로 바꾸기]] {WHY}'")
    _sync(notes)
    assert _pairs(notes) == {(903, 904)}
    notes.cut_link("me", "#901", "#902")
    assert _pairs(notes) == {(903, 904)}
    with pytest.raises(NoteError):
        notes.missing_skip("me", 901, 9999)


def test_link_notes_only_the_batch(notes):
    inbox = notes.missing_start(ME, auto=True)
    assert notes.missing_start(ME, auto=True) is None  # 도는 중에는 다시 맡기지 않는다
    order = notes.read_for_agent(f"#{inbox}")
    assert "#901" in order["body"] and "link_notes" in order["body"]
    ok = {"note": "#902", "to": "#901", "why": WHY}
    for bad, code in (([ok, {"note": "#901", "to": "#905", "why": WHY}], "not_in_batch"), ([ok, ok], "not_in_batch"),
                      ([{**ok, "why": ""}], "bad_reason"), ([{**ok, "why": "가" * 81}], "bad_reason")):
        with pytest.raises(NoteError) as e:
            notes.link_notes(AI, inbox=f"#{inbox}", links=bad)
        assert e.value.code == code and not _related(notes, 901)  # 하나라도 틀리면 아무것도 잇지 않는다
    with pytest.raises(NoteError):
        notes.link_notes(AI, inbox="#905", links=[ok])
    with pytest.raises(NoteError):
        notes.link_notes(Agent("x", "read"), inbox=f"#{inbox}", links=[ok])
    r = notes.link_notes(AI, inbox=f"#{inbox}", links=[ok])
    assert len(r["linked"]) == 1 and r["not_related"] == 1
    assert _related(notes, 901) == [f"[[막대 차트로 바꾸기]] {WHY}"] and not _related(notes, 902)  # 검증 전 노트에 적는다
    assert notes.index.get_meta(notes.path_of_ref(inbox))["status"] == "done"
    _sync(notes)
    st = notes.missing_state()
    assert st["items"] == [] and st["run"] is None and st["last"]["made"] == 1 and st["last"]["none"] == 1
    with pytest.raises(NoteError):
        notes.link_notes(AI, inbox=f"#{inbox}", links=[ok])  # 끝난 것은 다시 받지 않는다


def test_verified_pair_changes_related_only(notes):
    before = notes.read("#903")
    inbox = notes.missing_start(ME, auto=False)
    notes.link_notes(AI, inbox=f"#{inbox}", links=[{"note": "#903", "to": "#904", "why": "[[늘린]] 까닭"}])
    after = [notes.read(f"#{n}") for n in (903, 904)]
    [host] = [x for x in after if x["properties"].get("related")]
    assert host["properties"]["status"] == "verified" and host["properties"]["related"][0].endswith("]] 늘린 까닭")
    assert after[0]["body"] == before["body"]


def test_web(notes, tmp_path, claude):
    c = _login(notes, tmp_path)
    acc = Accounts(tmp_path / "auth.sqlite3")

    def page():
        return c.get("/notes/graph?mode=all&check=1").text.split('class="ml"', 1)[1].split('data-sec="isolated"', 1)[0]

    t = page()
    assert "빠진 연결 2" in t and "차트 항목 누락" in t and "인증 비밀" not in t
    csrf = re.search(r'name="csrf" value="([^"]+)"', t).group(1)

    def post(quiet=False, **d):
        return c.post("/notes/missing", data={"csrf": csrf, **d}, headers={"X-Quiet": "1"} if quiet else {})

    assert "만료" in post(do="start", csrf="x").text and post(True, do="skip", a="1x", b="2").status_code == 400
    assert post(True, do="skip", kind="skip", a="903", b="904").status_code == 204 and "빠진 연결 1" in page()
    assert post(True, do="undo", kind="skip", a="903", b="904").status_code == 204 and "빠진 연결 2" in page()

    # 연결하지 않았으면 요청문, 그만두면 목록으로 돌아온다
    post(do="start")
    assert "요청문 복사" in page() and "내 Claude를 연결하면" in page() and not claude.seen
    post(do="cancel")
    assert "빠진 연결 2" in page() and not notes.index.list(folder="00-inbox")

    acc.set_claude("me", ID, TOKEN)
    claude.fail = 429
    post(do="start")
    assert "10분쯤 뒤" in page() and "다시 잇기" in page()
    claude.fail = None
    post(do="start")
    t = page()
    assert "내 Claude가 잇고 있어요" in t and WATCH in t and "✕" not in t
    inbox = notes.missing.load()["run"]["inbox"]
    assert [x[2] for x in claude.seen] == [f"#{inbox}"] * 2  # 번호만 보낸다
    assert "잇고 있어요" in post(do="cancel").text

    notes.link_notes(AI, inbox=f"#{inbox}", links=[{"note": "#901", "to": "#902", "why": WHY}])
    t = page()
    assert "1개를 이었어요" in t and "1개는 읽어 보니" in t and WHY in t and "끊기" in t
    assert post(True, do="cut", kind="cut", a="901", b="902").status_code == 204
    assert not _related(notes, 901) and WHY not in page()
    assert post(True, do="undo", kind="cut", a="901", b="902").status_code == 204
    assert _related(notes, 901) and WHY in page()


def test_intake_knows_it_is_running(notes, tmp_path):
    _, _, c = _start(notes, tmp_path)
    notes.missing_start(ME, auto=True)
    st = c.get("/collect/status").text
    assert "정리 중" in st and "노트 잇기: 2짝" in st


def test_without_vectors(vault):
    assert vault.missing_links() == []
    with pytest.raises(NoteError):
        vault.missing_start(ME, auto=False)
