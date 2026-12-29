"""뜻으로 찾기. 모델 대신 낱말 묶음으로 뜻을 정하는 가짜를 쓴다."""
import numpy as np
import pytest

from note_server.core.semantic import by_meaning, pieces

from .test_query import _put, titles
from .test_review import PW, _client

TOPICS = (("배관", "하수구"), ("돈", "수리비", "분담금"), ("배포", "빌드"), ("점검",))


class Fake:
    calls = 0

    def __call__(self, text):
        self.calls += 1
        v = np.array([float(any(w in text for w in t)) for t in TOPICS] + [0.0], np.float32)
        return v / (np.linalg.norm(v) or 1)


@pytest.fixture
def notes(vault):
    _put(vault, "50-schedule", "집주인에게 받을 것", "## 내용\n\n집주인이 수리비 일부를 부담하기로 했다. 하수구가 막혔다.\n\n## 진행 기록\n\n- 배관 돈", type="task")
    _put(vault, "10-notes", "옛 하수구 수리비", "하수구 수리비", type="howto", status="outdated")
    _put(vault, "10-notes", "빌드 절차", "빌드하는 차례를 적는다. 그다음 확인한다.", type="howto")
    _put(vault, "80-private", "하수구 수리비 계좌", "하수구 수리비 계좌", type="secret")
    vault.index.sync()
    vault.meaning.embed = Fake()
    vault.meaning.refresh()
    return vault


def test_finds_by_meaning_with_passage(notes):
    r = notes.search("배관 고친 돈 돌려받기")
    [hit] = r["results"]  # 지난 내용과 비밀 노트는 나오지 않는다
    assert hit["title"] == "집주인에게 받을 것" and hit["matched_in"] == ["meaning"]
    assert hit["section"] == "내용" and "하수구가 막혔다" in hit["passage"]
    assert "뜻이 비슷한" in r["hint"]


def test_letters_first_and_filters(notes):
    assert titles(notes, "배포 빌드 배관")  # 일부만 맞는 말도 뜻으로 찾는다
    r = notes.search("빌드")["results"]
    assert r[0]["title"] == "빌드 절차" and "meaning" not in r[0]["matched_in"]
    assert notes.search("배관 고친 돈", type="howto")["count"] == 0
    assert notes.search("전혀 상관없는 말")["count"] == 0


def test_only_changed_pieces_are_computed(notes):
    m, before = notes.meaning, notes.meaning.embed.calls
    assert m.refresh() == 0
    _put(notes, "10-notes", "빌드 절차", "빌드하는 차례를 적는다. 그다음 확인한다.\n\n새로 붙인 글이고 충분히 긴 다른 대목이다. 점검한다.", type="howto")
    notes.index.sync()
    assert m.refresh() == 1 and m.embed.calls == before + 1
    (notes.root / "50-schedule" / "집주인에게 받을 것.md").unlink()
    notes.index.sync()
    m.refresh()
    assert notes.search("배관 고친 돈 돌려받기")["count"] == 0


def test_without_model_letters_still_work(vault):
    _put(vault, "10-notes", "빌드 절차", "빌드한다", type="howto")
    vault.index.sync()
    assert vault.meaning.refresh() == 0
    assert titles(vault, "빌드") == ["빌드 절차"]


def test_pieces_skip_code_and_history():
    body = "머리말이다.\n\n## 원인\n\n- [[노트|이름]]이 `값`을 잘못 읽어서 멈춘 것으로 보인다.\n\n```\nrm -rf\n```\n\n| 가 | 나 |\n| --- | --- |\n\n## 진행 기록\n\n- 바뀜"
    got = pieces(body)
    assert [p.section for p in got] == ["", "원인", "원인"]
    assert got[1].text == "이름이 값을 잘못 읽어서 멈춘 것으로 보인다." and got[2].text == "가 · 나"
    assert all(len(p.text) <= 220 for p in pieces("가" * 1000))


@pytest.mark.parametrize("q,yes", [("배포가 안 돼요", True), ("ORA-01555", False), ("app.py", False), ("#12", False),
                                   ("how to deploy", True)])
def test_by_meaning(q, yes):
    assert by_meaning(q) is yes


def test_web(notes, tmp_path):
    c = _client(notes, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    q = {"q": "배관 고친 돈 돌려받기"}
    page = c.get("/notes", params=q).text
    assert '<h2 class="sim">뜻이 비슷한 노트</h2>' in page and "<small>내용</small>" in page and "일부만 맞는" not in page
    d = c.get("/notes/find", params=q).json()
    assert d["total"] == 1 and d["items"][0]["meaning"] and d["items"][0]["url"].split("#")[1]
    page = c.get("/notes", params={"q": "빌드"}).text
    assert "<mark>빌드</mark>" in page and 'class="sim"' not in page


def test_model_process_death_keeps_letter_search(notes, tmp_path):
    from note_server.core.semantic import Remote

    with pytest.raises(RuntimeError):  # 모델 파일이 없으면 프로세스가 꺼지고, 여기서는 오류로만 안다
        Remote(tmp_path)

    def dead(text):
        raise RuntimeError("꺼짐")

    notes.meaning.embed = dead
    assert titles(notes, "빌드") == ["빌드 절차"]
    assert notes.meaning.embed is None and notes.search("배관 고친 돈")["count"] == 0


def test_unreadable_model_does_not_stop_server(tmp_path, monkeypatch):
    """폴더 권한이 막히면 is_file()은 오류를 낸다. 그래도 창구는 떠야 한다(2026-12-26 장애)."""
    from pathlib import Path

    from note_server.core import semantic

    def denied(self, **kw):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "stat", denied)
    monkeypatch.setattr(semantic.os, "access", lambda *a: False)
    assert semantic.start(tmp_path, lambda: []) is None


def test_far_meanings_only_when_letters_miss(notes):
    """글자가 맞는 노트가 있으면 뜻만 어렴풋이 비슷한 노트(0.5)는 붙이지 않는다."""
    q = "점검 하수구"
    assert titles(notes, q) == ["집주인에게 받을 것"]
    _put(notes, "10-notes", "하수구 점검 차례", "차례대로 한다.", type="howto")
    notes.index.sync()
    assert titles(notes, q) == ["하수구 점검 차례"]
    # 글자가 맞는 노트가 필터에 걸려 빠져도 어렴풋한 것으로 채우지 않는다
    q = "점검 분담금"
    assert notes.search(q, type="task")["count"] == 1
    _put(notes, "10-notes", "분담금 점검 차례", "차례대로 한다.", type="howto")
    notes.index.sync()
    assert notes.search(q, type="task")["count"] == 0
    assert notes.search("분담금", type="task")["count"] == 1  # 뜻이 가까우면 그대로 붙는다


def test_embeds_are_not_text():
    assert [p.text for p in pieces("![[관련 노트.base]]\n\n본문이 여기에 있다.")] == ["본문이 여기에 있다."]
