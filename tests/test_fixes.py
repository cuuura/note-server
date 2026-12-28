"""볼트 점검의 '고치기': 내 Claude에 맡기기, 결과, 수정 제안, 실패와 다시 고치기."""

import html
import json
import re
import time

import pytest

from note_server.core import claude_link
from note_server.core.errors import NoteError
from note_server.core.vault import Agent
from note_server.gateway.accounts import Accounts
from note_server.linter import Fixes, run

from .test_claude_link import ID, TOKEN, WATCH, Claude
from .test_issue_progress import _login
from .test_linter import _ref

ME, AI = Agent("me", "full"), Agent("me-ai", "draft", via="Claude")
BODY = "## 내용\n\n추정.\n\n정정: 설정이 달랐다.\n\n[[A사]]"
DRAFT = "hubs: ['[[데이터베이스]]']\nsource: 통화\nsummary: 요약\nstatus: draft\nnumber: {}\n"


@pytest.fixture
def claude(monkeypatch):
    c = Claude()
    monkeypatch.setattr(claude_link, "_open", c)
    return c


@pytest.fixture
def three(vault, vault_dir):
    """초안 둘과 검증된 노트 하나에 정정이 덧붙어 있다."""
    _ref(vault_dir, "장애 가", BODY, DRAFT.format(101))
    _ref(vault_dir, "장애 나", BODY, DRAFT.format(102))
    _ref(vault_dir, "장애 다", BODY, DRAFT.format(103).replace("draft", "verified"))
    vault.index.sync()
    run(vault, now=time.time())  # 앞선 시각이면 바로 뒤에 고친 노트를 '점검 뒤에 고침'으로 보지 않는다
    return vault


def _post(c, path, **d):
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/notes/lint").text).group(1)
    return c.post(path, data={"csrf": csrf, **d}).text


def _card(page, name):
    return next((x for x in re.findall(r'<div class="card li lit">.*?(?=<div class="card li lit">|</details>)', page, re.S) if name in x), "")


def _rewrite(vault, no):
    n = vault.read_for_agent(f"#{no}")
    return n["path"], {"base_hash": n["version"], "sections": {"내용": "설정이 달랐다."}}


def test_fix_with_my_claude(three, tmp_path, claude):
    vault, c = three, _login(three, tmp_path)
    page = c.get("/notes/lint").text  # 연결하기 전에는 붙여 넣을 말
    assert "AI에 줄 말 복사" in page and "내 Claude를 연결하면" in page and "/notes/lint/fix" not in page
    assert "먼저 연결해 주세요" in _post(c, "/notes/lint/fix", i="leftovers:101") and not claude.seen

    Accounts(tmp_path / "auth.sqlite3").set_claude("me", ID, TOKEN)
    page = c.get("/notes/lint").text
    assert "모두 고치기" in page and "AI에 줄 말" not in page
    assert "만료" in c.post("/notes/lint/fix", data={"csrf": "x"}).text and not claude.seen
    page = _post(c, "/notes/lint/fix")
    [r] = Fixes(vault).load()["runs"]
    assert [x[2] for x in claude.seen] == [f"#{r['inbox']}"]  # 번호만 보낸다
    assert "내 Claude가 고치고 있어요" in _card(page, "장애 가") and WATCH in page and "모두 고치기" not in page
    assert "문제 아님</button>" not in _card(page, "장애 가")
    order = vault.read_for_agent(f"#{r['inbox']}")["body"]
    assert "항목 3: #103" in order and "finish_fixes" in order
    _post(c, "/notes/lint/fix", i="leftovers:101")
    assert len(claude.seen) == 1  # 도는 중에는 다시 맡기지 않는다

    # 초안은 바로 고치고, 검증된 노트는 수정 제안, 하나는 그대로 둔다
    p, kw = _rewrite(vault, 101)
    vault.edit_draft(AI, path=p, **kw)
    p, kw = _rewrite(vault, 103)
    vault.propose_edit(AI, note=p, reason="정정한 내용으로 고침", **kw)
    done = [{"item": 1, "result": "fixed", "note": "정정한 원인으로 고쳐 썼어요."}, {"item": 2, "result": "none", "note": "정정이 맞는지 알 수 없어요."},
            {"item": 3, "result": "proposed", "note": "수정 제안을 올렸어요."}]
    fx, box = Fixes(vault), f"#{r['inbox']}"
    for bad in (done[:2], [*done, done[0]], [{**done[0], "result": "ok"}, *done[1:]], [{**done[0], "note": ""}, *done[1:]], [{**done[0], "item": 9}]):
        with pytest.raises(NoteError):
            fx.finish(AI, box, bad)
    assert fx.finish(AI, box, done)["ok"]
    with pytest.raises(NoteError):
        fx.finish(AI, box, done)
    page = c.get("/notes/lint").text
    assert "정정한 원인으로 고쳐 썼어요." in _card(page, "장애 가") and "내 Claude가 고친 것" in page
    assert "내 Claude: 정정이 맞는지 알 수 없어요." in _card(page, "장애 나") and "다시 고치기" in _card(page, "장애 나")
    card = _card(page, "장애 다")
    assert "확인하고 반영하기" in card and "문제 아님" not in card
    link = html.unescape(re.search(r'href="(/review/proposal\?id=[^"]+)"', card).group(1))
    assert "장애 다" in c.get(link).text
    assert vault.index.get_meta(vault.path_of_ref(str(r["inbox"])))["status"] == "done"
    assert "source" in vault.read_for_agent("#101")["properties"] and vault.read_for_agent("#101")["properties"]["source"] == "통화"
    with pytest.raises(NoteError):
        fx.start(ME, [])  # 모두 고치기: 못 고친다고 한 것과 제안을 기다리는 것은 다시 맡기지 않는다


def test_fixed_claim_is_checked(three):
    fx = Fixes(three)
    box = fx.start(ME, ["leftovers:101"])
    out = fx.finish(AI, f"#{box}", [{"item": "1", "result": "fixed", "note": "고쳤어요."}])
    assert out["still_listed"] == [1]
    todo = fx.todo()
    assert not fx.fixed(todo) and fx.state(todo)["leftovers:101"] == {"state": "said", "note": "고쳤어요."}


def test_failure_retry_and_settle(three, tmp_path, claude):
    vault, c = three, _login(three, tmp_path)
    acc = Accounts(tmp_path / "auth.sqlite3")
    acc.set_claude("me", ID, TOKEN)
    claude.fail = 429
    card = _card(_post(c, "/notes/lint/fix", i="leftovers:101"), "장애 가")
    assert "10분쯤 뒤" in card and "다시 고치기" in card and "AI에 줄 말 복사" in card and acc.claude("me")["error"]
    first = Fixes(vault).load()["runs"][0]["inbox"]
    claude.fail = None
    assert "고치고 있어요" in _card(_post(c, "/notes/lint/fix", i="leftovers:101"), "장애 가")
    [r] = Fixes(vault).load()["runs"]
    assert r["inbox"] != first
    with pytest.raises(NoteError):
        vault.path_of_ref(str(first))  # 실패한 수집함 노트는 치운다
    _post(c, "/notes/lint/fix", i="leftovers:102")  # 다른 항목은 따로 맡길 수 있다
    assert len(Fixes(vault).load()["runs"]) == 2 and len(Fixes(vault).runs()) == 2

    # 고치기만 하고 끝을 알리지 않은 채 멈추면, 항목이 사라진 것을 보고 끝난 것으로 한다
    p, kw = _rewrite(vault, 101)
    vault.edit_draft(AI, path=p, **kw)
    f = vault.root / ".note-server/fixes.json"
    d = json.loads(f.read_text())
    for x in d["runs"]:
        x["at"] -= 3600
    f.write_text(json.dumps(d))
    page = c.get("/notes/lint").text
    assert not _card(page, "장애 가") and "아직 끝내지 못했어요" in _card(page, "장애 나")
    assert [x["ids"] for x in Fixes(vault).load()["runs"]] == [["leftovers:102"]]
    assert vault.index.get_meta(vault.path_of_ref(str(r["inbox"])))["status"] == "done"
