"""내 Claude로 자동 정리: 연결 설정, 정리를 누르면 실행, 실패·미완료 표시와 요청문."""

import io
import json
import re
import urllib.error

import pytest
from starlette.testclient import TestClient

from note_server.config import Settings
from note_server.core import claude_link
from note_server.gateway.accounts import Accounts
from note_server.gateway.mcp_app import build

from .test_check import LONG, _csrf, _key, _start
from .test_delete import HOWTO_PROPS, HOWTO_SECTIONS
from .test_intake import PW

ID, TOKEN = "trig_01ABCDEFGHJKLMNOPQRSTUVW", "sk-ant-oat01-" + "x" * 40
URL = f"https://api.anthropic.com/v1/claude_code/routines/{ID}/fire"
WATCH = "https://claude.ai/code/session_01ABC"


class Claude:
    """가짜 api.anthropic.com."""

    def __init__(self):
        self.seen, self.fail, self.url = [], None, WATCH

    def __call__(self, req, timeout=None):
        self.seen.append((req.full_url, req.get_header("Authorization"), json.loads(req.data)["text"]))
        if isinstance(self.fail, int):
            raise urllib.error.HTTPError(req.full_url, self.fail, "", {"Retry-After": "600"}, io.BytesIO(b"{}"))
        if self.fail:
            raise self.fail
        return io.BytesIO(json.dumps({"type": "routine_fire", "claude_code_session_url": self.url}).encode())


@pytest.fixture
def claude(monkeypatch):
    c = Claude()
    monkeypatch.setattr(claude_link, "_open", c)
    return c


def test_parse():
    assert claude_link.parse(f" {URL}\n", f"Bearer {TOKEN}") == (ID, TOKEN)
    assert claude_link.parse(f"curl -X POST {URL} -H 'Authorization: Bearer {TOKEN}'", "") == (ID, TOKEN)
    for bad in (URL.replace("api.anthropic.com", "api.anthropic.com.evil.test"), URL.replace("https", "http"),
                f"https://evil.test/?u={ID}/fire", URL + "/../x", ""):
        with pytest.raises(ValueError, match="주소"):
            claude_link.parse(bad, TOKEN)
    with pytest.raises(ValueError, match="토큰"):
        claude_link.parse(URL, "abc")


def test_fire_errors(claude):
    assert claude_link.fire(ID, TOKEN, "#1") == WATCH
    claude.url = "javascript:alert(1)"
    assert claude_link.fire(ID, TOKEN, "#1") == ""
    for fail, words in ((401, "토큰"), (403, "요금제"), (404, "찾지 못"), (400, "멈춰"), (429, "10분"), (503, "503"),
                        (TimeoutError(), "답이 없어요")):
        claude.fail = fail
        with pytest.raises(claude_link.FireFailed, match=words) as e:
            claude_link.fire(ID, TOKEN, "#1")
        assert TOKEN not in str(e.value)


def test_no_redirect():
    assert claude_link._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.test") is None


def test_settings(vault_dir, tmp_path, claude):
    s = Settings(vault=vault_dir, index_path=tmp_path / "i.sqlite3", auth_mode="local", public_url="http://localhost",
                 auth_db=tmp_path / "auth.sqlite3")
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    c = TestClient(build(s).streamable_http_app(), base_url="http://localhost")
    assert c.post("/notes/settings/claude", data={"action": "off"}).status_code == 200  # 로그인 화면
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/settings").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert "연결 안 됨" in page and "routine-fire-payload" in page

    def post(**d):
        return c.post("/notes/settings/claude", data={"csrf": csrf, **d}).text

    assert "만료" in post(action="connect", url=URL, token=TOKEN, csrf="x") and not claude.seen
    claude.fail = 401
    assert "토큰이 맞지 않아요" in post(action="connect", url=URL, token=TOKEN) and acc.claude("me") is None
    claude.fail = None
    page = post(action="connect", url=URL, token=TOKEN)
    assert "연결했어요" in page and "✓ 연결됨" in page and TOKEN not in page and ID not in page
    assert claude.seen[-1] == (URL, f"Bearer {TOKEN}", claude_link.TEST)
    n = len(claude.seen)
    assert "방금 시험했어요" in post(action="test") and len(claude.seen) == n
    assert "연결을 끊었어요" in post(action="off") and acc.claude("me") is None
    acc.set_claude("me", ID, TOKEN)
    acc.add_user("you", PW, "full", reviewer=True, admin=True)
    acc.delete_user("me")
    assert acc.claude("me") is None


def test_approve_runs_my_claude(vault, full, tmp_path, claude):
    app, _, c = _start(vault, tmp_path)
    rel = app.process("me", LONG, "", [])["path"]
    no = f"#{vault.read(rel)['number']}"
    assert "data-auto" not in c.get("/collect/check").text
    app.accounts.set_claude("me", ID, TOKEN)
    assert "data-auto" in c.get("/collect/check").text
    r = c.post("/collect/check", data={"csrf": _csrf(c), "action": "approve", "id": _key(vault, rel)}).text
    assert "내 Claude가 정리하고 있어요" in r and WATCH in r and "<textarea readonly" not in r
    assert [x[2] for x in claude.seen] == [no]  # 번호만 보낸다
    st = c.get("/collect/status").text
    assert "정리 중" in st and "data-live" in st and "정리할 차례" not in st
    app.tidy_again("me")
    assert len(claude.seen) == 1  # 도는 중에는 다시 맡기지 않는다

    # 오래 끝나지 않으면 다시 맡길 수 있다
    p = app.raw / ".tidy.json"
    d = json.loads(p.read_text())
    d[no]["at"] -= 3600
    p.write_text(json.dumps(d))
    st = c.get("/collect/status").text
    assert "아직 끝내지 못했어요" in st and "내 Claude로 정리" in st and "요청문 복사" in st
    csrf = re.search(r'name="csrf" value="([^"]+)"', st).group(1)
    claude.fail = 429
    st = c.post("/collect/queue", data={"csrf": csrf, "action": "tidy"}, headers={"X-Part": "1"}).text
    assert "10분쯤 뒤" in st and len(claude.seen) == 2 and "10분쯤" in app.accounts.claude("me")["error"]
    claude.fail = None
    c.post("/collect/queue", data={"csrf": "x", "action": "tidy"})
    assert len(claude.seen) == 2
    assert "정리 중" in c.post("/collect/queue", data={"csrf": csrf, "action": "tidy"}, headers={"X-Part": "1"}).text
    assert app.accounts.claude("me")["error"] == ""

    # 끝난 뒤 '다시 정리 요청'으로 돌아온 노트는 정리 중으로 보이지 않는다
    vault.create(full, type="howto", title="파일 업로드 절차", properties={**HOWTO_PROPS, "source": f"[[{rel[9:-3]}]]"},
                 sections=HOWTO_SECTIONS)
    assert "정리 중" not in c.get("/collect/status").text
    n = vault.read(rel)
    vault.reopen_inbox("me", path=rel, base_hash=n["version"], comment="다시")
    st = c.get("/collect/status").text
    assert "정리할 차례" in st and "정리 중" not in st


def test_failed_run_falls_back_to_request(vault, full, tmp_path, claude):
    app, _, c = _start(vault, tmp_path)
    rel = app.process("me", LONG, "", [])["path"]
    app.accounts.set_claude("me", ID, TOKEN)
    claude.fail = 401
    r = c.post("/collect/check", data={"csrf": _csrf(c), "action": "approve", "id": _key(vault, rel)}).text
    assert "토큰이 맞지 않아요" in r and "요청문 복사" in r and "내 Claude를 연결하면" not in r
    assert vault.read(rel)["properties"]["status"] == "new"
    assert "토큰이 맞지 않아요" in c.get("/collect/status").text
