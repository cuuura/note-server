"""지식 후보: 끝난 일 고르기, 내 Claude로 정리, 요청문, 남기지 않음."""

import json
import re

import pytest

from note_server.core import claude_link
from note_server.core.errors import NoteError
from note_server.core.vault import Agent
from note_server.gateway.accounts import Accounts

from .test_check import _start
from .test_claude_link import ID, TOKEN, WATCH, Claude
from .test_issue_progress import AI, _login

ME = Agent("me", "full")
TS = {"증상": "로그인하면 화면이 비어 있다.", "환경": "운영", "원인": "권한이 두 개면 첫 화면을 정하지 못한다.",
      "해결": "첫 화면을 고르는 조건을 고친다.", "재발 방지": "없음"}
TS_PROPS = {"hubs": ["[[데이터베이스]]"], "customer": "[[A사]]", "applies_to": ["로그인"], "summary": "빈 화면"}


@pytest.fixture
def claude(monkeypatch):
    c = Claude()
    monkeypatch.setattr(claude_link, "_open", c)
    return c


def _done(vault, title="A사 로그인 후 빈 화면", cause="권한이 두 개인 사용자의 첫 화면을 정하지 못했다.", state="done", **props):
    r = vault.create(AI, type="issue", title=title, properties={"customer": "[[A사]]", **props},
                     sections={"요청 내용": "로그인하면 빈 화면이 나온다.", **({"원인": cause} if cause else {})})
    vault.update_task(AI, task=r["path"], state=state, memo="첫 화면을 고르는 조건을 고쳤다.")
    return r


def _nums(vault):
    return [c["number"] for c in vault.knowledge_candidates()]


def test_only_solved_work_with_a_cause(vault):
    a = _done(vault)
    _done(vault, "A사 보고서 깨짐", "조사 중")
    _done(vault, "A사 인증서 교체", "")
    _done(vault, "A사 메일 지연", "대기열이 막혔다.", state="doing")
    [c] = vault.knowledge_candidates()
    assert c["number"] == a["number"] and c["fix"] == "첫 화면을 고르는 조건을 고쳤다." and c["run"] is None
    # 이어진 다음 일이 남아 있으면 기다리고, 끝나면 그 일의 마지막 경과를 해결로 보인다
    b = _done(vault, "A사 빈 화면 운영 반영", "", state="todo", follows=[f"#{a['number']}"])
    assert _nums(vault) == []
    vault.update_task(AI, task=b["path"], state="done", memo="운영에도 반영했다.")
    assert vault.knowledge_candidates()[0]["fix"] == "운영에도 반영했다."
    # 이미 문제 해결 노트가 있으면 뺀다
    vault.create(AI, type="troubleshooting", title="로그인 후 빈 화면", sections=TS,
                 properties={**TS_PROPS, "related": [f"[[{a['title']}]]"]})
    assert _nums(vault) == []


def test_similar_note(vault):
    k = vault.create(AI, type="troubleshooting", title="로그인 후 빈 화면", properties=TS_PROPS, sections=TS)
    for t, x in (("백업 실패", "저장 공간이 모자라 백업이 멈춘다."), ("메일 지연", "대기열이 막혀 메일이 늦게 나간다."), ("인쇄 깨짐", "용지 크기가 달라 표가 잘린다.")):
        vault.create(AI, type="troubleshooting", title=t, properties={**TS_PROPS, "applies_to": ["기타"], "summary": t},
                     sections={**TS, "증상": x, "원인": x, "해결": "설정을 바꾼다."})
    _done(vault)
    [c] = vault.knowledge_candidates(similar=True)
    assert c["similar"]["path"] == k["path"]


def test_tidy_with_my_claude(vault, tmp_path, claude):
    a = _done(vault)
    c = _login(vault, tmp_path)
    acc = Accounts(tmp_path / "auth.sqlite3")
    acc.set_claude("me", ID, TOKEN)
    page = c.get("/review?tab=know").text
    assert "지식 후보<i>1</i>" in page and "권한이 두 개인 사용자의" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    n = str(a["number"])

    def post(**d):
        return c.post("/review/knowledge", data={"csrf": csrf, "n": n, "do": "tidy", **d}).text

    assert "만료" in post(csrf="x") and not claude.seen
    page = post()
    assert "내 Claude가 정리하고 있어요" in page and WATCH in page and "<textarea" not in page
    inbox = json.loads((vault.root / ".note-server/knowledge.json").read_text())[n]["inbox"]
    assert [x[2] for x in claude.seen] == [f"#{inbox}"]  # 번호만 보낸다
    order = vault.read_for_agent(f"#{inbox}")
    assert f"#{n}를 read_note로" in order["body"] and order["properties"]["status"] == "new"
    post()
    assert len(claude.seen) == 1  # 도는 중에는 다시 맡기지 않는다
    assert vault.knowledge_runs()[f"#{inbox}"]["url"] == WATCH

    # 오래 끝나지 않으면 같은 수집함 노트로 다시 맡긴다
    d = vault.knowledge.load()
    d[n]["at"] -= 3600
    vault.knowledge.save(d)
    page = c.get("/review?tab=know").text
    assert "아직 끝내지 못했어요" in page and "다시 정리" in page and f"#{inbox} 노트를 정리해 줘" in page
    claude.fail = 429
    assert "10분쯤 뒤" in post() and acc.claude("me")["error"]
    claude.fail = None
    assert "정리하고 있어요" in post(back=n) and claude.seen[-1][2] == f"#{inbox}"

    # AI가 노트를 만들면 후보에서 빠지고 일정 화면에 지식 노트가 보인다
    vault.create(AI, type="troubleshooting", title="권한이 둘일 때 빈 화면", sections=TS,
                 properties={**TS_PROPS, "source": f"[[{order['title']}]]", "related": [f"[[{a['title']}]]"]})
    assert "지식 후보<i>0</i>" in c.get("/review?tab=know").text
    page = c.get(f"/notes/n/{n}").text
    assert "지식 노트: <a" in page and "권한이 둘일 때 빈 화면" in page and "지식 노트로 정리" not in page


def test_request_text_without_claude_and_skip(vault, tmp_path, claude):
    a = _done(vault)
    n = str(a["number"])
    c = _login(vault, tmp_path)
    page = c.get(f"/notes/n/{n}").text
    assert "지식 노트로 정리" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/review/knowledge", data={"csrf": csrf, "n": n, "do": "tidy", "back": n})
    assert r.url.path == f"/notes/n/{n}" and "요청문 복사" in r.text and "내 Claude를 연결하면" in r.text and not claude.seen
    assert vault.knowledge_runs() == {} and len(vault.index.list(folder="00-inbox")) == 1
    r = c.post("/review/knowledge", data={"csrf": csrf, "n": n, "do": "skip", "back": n})
    assert "지식으로 남기지 않아요" in r.text and _nums(vault) == [] and "지식 노트로 정리" not in c.get(f"/notes/n/{n}").text
    assert not vault.index.list(folder="00-inbox")
    c.post("/review/knowledge", data={"csrf": csrf, "n": n, "do": "undo"})
    assert _nums(vault) == [a["number"]]
    with pytest.raises(NoteError):
        vault.knowledge_start(ME, "9999", auto=False)


def test_intake_knows_it_is_running(vault, full, tmp_path, claude):
    app, _, c = _start(vault, tmp_path)
    n = str(_done(vault)["number"])
    inbox = vault.knowledge_start(ME, n, auto=True)
    st = c.get("/collect/status").text
    assert "정리 중" in st and "지식 정리: A사 로그인 후 빈 화면" in st
    app.accounts.set_claude("me", ID, TOKEN)
    app.tidy_again("me")
    assert not claude.seen
    vault.knowledge_ran(n, "", "Claude 실행 한도에 닿았어요.")
    assert "한도에 닿았어요" in c.get("/collect/status").text
    app.tidy_again("me")
    assert claude.seen[-1][2] == f"#{inbox}"
