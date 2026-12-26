"""AI 보정: AI가 헷갈린 곳만 묻고, 답을 누르면 서버가 그 자리에 넣는다."""
import re

import pytest

from note_server.core.asks import Ask, put
from note_server.core.errors import NoteError
from note_server.core.vault import Agent

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS
from .test_review import PW, _client, _csrf

ME = Agent("me", "full")
AI = Agent("me-ai", "draft", via="Claude")
WHO = {"kind": "value", "question": "담당자 이름이 김민수인가요, 김민서인가요?", "why": "통화 녹음에서 김민수, 김민서 두 가지로 들렸어요.",
       "text": "김민수", "options": ["김민수", "김민서"]}
PORT = {"kind": "differs", "question": "포트가 9090으로 바뀌었나요?", "text": "9090", "options": ["9090", "8080"]}


def _note(vault, title="접속 방법", body="1. 김민수에게 연락한다.\n2. 포트는 9090으로 넣는다.", unsure=(WHO,), **kw):
    return vault.create(AI, type="howto", title=title, properties={**HOWTO_PROPS, "summary": "김민수에게 받는 접속 방법"},
                        sections={**HOWTO_SECTIONS, "절차": body}, unsure=list(unsure), **kw)


def _refs(vault):
    return [[n["ref"] for n in g["notes"]] for g in vault.ask_groups()]


def test_only_unsure_notes_wait(vault):
    sure = _note(vault, "바로 쓰는 노트", unsure=())
    r = _note(vault)
    assert "unsure" not in sure and r["unsure"] == 1 and "AI 보정" in r["unsure_message"]
    assert not vault.needs_approval(sure["path"]) and vault.needs_approval(r["path"])
    seen = vault.read(r["path"])["unsure"][0]
    assert seen["text"] == "김민수" and seen["options"] == ["김민수", "김민서"]


def test_answer_changes_spot_and_verifies(vault):
    r = _note(vault, unsure=(WHO, PORT))
    who, port = _refs(vault)
    vault.answer_asks(ME, who, "pick", "김민서")
    now = vault.read(r["path"])
    assert "김민서에게" in now["body"] and "김민수" not in now["body"] and now["properties"]["summary"].startswith("김민서")
    assert now["properties"]["status"] == "draft"  # 질문이 하나 남았다
    vault.answer_asks(ME, port, "pick", "9090")
    now = vault.read(r["path"])
    assert now["properties"]["status"] == "verified" and "unsure" not in now and not vault.open_asks()
    assert [(h["who"], h["what"]) for h in vault.history(r["path"])][:2] == [("me", "AI 보정")] * 2
    with pytest.raises(NoteError, match="이미 답한"):
        vault.answer_asks(ME, port, "pick", "8080")


def test_same_question_in_many_notes(vault):
    paths = [_note(vault, f"접속 방법 {i}")["path"] for i in range(3)]
    (refs,) = _refs(vault)
    assert len(refs) == 3
    res = vault.answer_asks(ME, refs, "pick", "김민서")
    assert res["done"] == 3 and all("김민서" in vault.read(p)["body"] for p in paths)
    assert vault.undo_answer(ME, res["batch"]) == 3
    assert all("김민수" in vault.read(p)["body"] and vault.read(p)["properties"]["status"] == "draft" for p in paths)
    assert len(_refs(vault)[0]) == 3


def test_undo_refused_after_later_edit(vault):
    r = _note(vault)
    res = vault.answer_asks(ME, _refs(vault)[0], "pick", "김민서")
    v = vault.read(r["path"])
    vault.edit_body(ME, path=r["path"], base_hash=v["version"], base=v["body"], body=v["body"] + "\n끝.")
    with pytest.raises(NoteError, match="이력"):
        vault.undo_answer(ME, res["batch"])


def test_leave_to_ai(vault):
    r = _note(vault)
    res = vault.answer_asks(ME, _refs(vault)[0], "ai", "김민수 부장이고 부서도 적어 줘")
    now = vault.read(r["path"])
    assert now["properties"]["status"] == "draft" and "부서도" in now["review_comments"][0]["comment"]
    assert [n["path"] for n in vault.waiting_ai()] == [r["path"]] and not vault.ask_groups()
    vault.undo_answer(ME, res["batch"])
    assert not vault.waiting_ai() and vault.ask_groups()


def test_edit_closes_and_replaces_questions(vault):
    r = _note(vault, unsure=(WHO, PORT))
    out = vault.edit_draft(AI, path=r["path"], base_hash=r["version"], sections={"절차": "1. 김민서에게 연락한다.\n2. 포트는 9090으로 넣는다."})
    # 요약에 아직 김민수가 남아 있어 질문도 남는다
    out = vault.set_properties(AI, path=r["path"], base_hash=out["version"], properties={"summary": "접속 방법"})
    assert [a.text for a in vault.open_asks()[r["path"]]] == ["9090"]
    out = vault.edit_draft(AI, path=r["path"], base_hash=out["version"], unsure=[])  # 대화에서 맞다고 답했다
    assert not vault.open_asks() and vault.read(r["path"])["properties"]["status"] == "draft"


def test_context_points_to_one_place(vault):
    body = "1. 1월 6일에 신청한다.\n2. 다음 회의는 1월 6일이다. 담당은 김민수다."
    day = {"kind": "value", "question": "회의가 1월 6일인가요?", "text": "1월 6일", "context": "다음 회의는 1월 6일이다. 담당은 김민수다.",
           "options": ["1월 6일", "1월 16일"]}
    name = {**WHO, "context": "다음 회의는 1월 6일이다. 담당은 김민수다."}
    r = _note(vault, body=body, unsure=(day, name))
    a, b = _refs(vault)
    vault.answer_asks(ME, a, "pick", "1월 16일")
    vault.answer_asks(ME, b, "pick", "김민서")
    text = vault.read(r["path"])["body"]
    assert "1. 1월 6일에 신청" in text and "회의는 1월 16일이다. 담당은 김민서다" in text
    assert put("11월 6일과 1월 6일", Ask("x", "", "", "value", "q", text="1월 6일"), "1월 7일") == "11월 6일과 1월 7일"


def test_property_question_and_task(vault):
    r = vault.create(AI, type="task", title="점검 회신", properties={"due": "2027-01-06"}, sections={"내용": "회신한다"}, strict=True,
                     unsure=[{"kind": "value", "question": "기한이 언제인가요?", "property": "due", "options": ["2027-01-06", "2027-01-16"]},
                             {"kind": "owner", "question": "어느 고객사 일인가요?", "property": "customer", "options": ["A사"]}])
    due, cust = _refs(vault)
    vault.answer_asks(ME, due, "pick", "2027-01-16")
    with pytest.raises(NoteError, match="없는 이름"):
        vault.answer_asks(ME, cust, "pick", "없는 회사")
    vault.answer_asks(ME, cust, "pick", "A사")
    p = vault.read(r["path"])["properties"]
    assert str(p["due"]) == "2027-01-16" and p["customer"] == "[[A사]]" and p["status"] == "draft"  # 일정은 검증됨을 붙이지 않는다


@pytest.mark.parametrize("bad, why", [
    ({**WHO, "kind": "x"}, "kind"), ({**WHO, "text": "박철수"}, "노트에 없습니다"), ({**WHO, "question": ""}, "question"),
    ({"kind": "value", "question": "q", "options": ["a"]}, "넣을 자리"), ({**WHO, "context": "없는 문장"}, "context"),
    ({"kind": "owner", "question": "q", "property": "status"}, "property"), ({**WHO, "options": list("abcde")}, "options")])
def test_bad_unsure_blocks_save(vault, bad, why):
    with pytest.raises(NoteError, match=why):
        _note(vault, unsure=(bad,))
    assert not vault.index.path_of("접속 방법")


def test_risky_command_asked_once(vault):
    r = _note(vault, body="1. `rm -rf /data/old`를 친다.", unsure=())
    assert r["unsure"] == 1 and vault.ask_groups()[0]["ask"].kind == "risky"
    out = vault.append_section(AI, path=r["path"], base_hash=r["version"], section="확인 방법", content="끝.")
    assert out["unsure"] == 1 and len(vault.ask_groups()) == 1
    vault.answer_asks(ME, _refs(vault)[0], "keep")
    assert vault.read(r["path"])["properties"]["status"] == "verified"


def test_any_ai_edits_unverified_note(vault):
    r = _note(vault, unsure=())
    vault.append_section(Agent("other-ai", "draft", via="ChatGPT"), path=r["path"], base_hash=r["version"], section="절차", content="3. 끝")
    assert "3. 끝" in vault.read(r["path"])["body"]
    with pytest.raises(NoteError, match="등급"):
        vault.answer_asks(AI, ["1:x"], "keep")


def test_pages(vault, tmp_path):
    a = _note(vault, unsure=(WHO, PORT))["path"]
    _note(vault, "다른 접속 방법")
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/review").text
    assert "AI 보정<i>2</i>" in page and "이름·숫자·날짜<span>1" in page and "노트 2개에 모두" in page and "<mark>김민서</mark>" in page
    assert c.post("/review/ask", data={"ref": _refs(vault)[0], "pick": "김민서"}).text.count("만료") == 1
    note = c.get("/review/note", params={"path": a}).text
    assert "AI 보정 2건" in note and '<mark class="spot">9090</mark>' in note and "AI 보정 필요" in note
    who = next(g for g in vault.ask_groups() if g["ask"].text == "김민수")
    done = c.post("/review/ask", data={"csrf": _csrf(page), "ref": [n["ref"] for n in who["notes"]], "act": "pick", "text": "김<b>민준"}).text
    assert "김&lt;b&gt;민준" in done and "되돌리기" in done and "김<b>민준" not in done
    batch = re.search(r'name="batch" value="([^"]+)"', done).group(1)
    assert "질문을 다시 열었어요" in c.post("/review/ask/undo", data={"csrf": _csrf(page), "batch": batch}).text
    view = c.get("/notes/view", params={"path": a}).text
    assert "AI 보정에 답하기" in view
    sure = _note(vault, "확실한 노트", unsure=())
    view = c.get("/notes/view", params={"path": sure["path"]}).text
    assert "확인했어요" in view and "초안</span>" not in view
    r = c.post("/review/note", data={"csrf": _csrf(page), "path": sure["path"], "version": sure["version"], "back": "note",
                                     "action": "approve"}, follow_redirects=False)
    assert r.headers["location"].startswith("/notes/n/") and vault.read(sure["path"])["properties"]["status"] == "verified"
