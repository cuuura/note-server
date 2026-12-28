"""회원 공간: 계정마다 자기 공간의 노트만 보고 쓴다."""

import asyncio
import json
import re
from pathlib import Path

import pytest
from mcp.client import Client
from starlette.testclient import TestClient

from note_server.config import Settings, parse_tokens
from note_server.core.errors import NoteError
from note_server.core.spaces import Spaces, check_name
from note_server.core.vault import Agent
from note_server.gateway import mcp_app
from note_server.gateway.accounts import Accounts
from note_server.gateway.mcp_app import build
from note_server.intake.app import IntakeRouter
from note_server.reminder import RemindConfig, space_config

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

PW = "correct horse battery"


def _settings(vault_dir: Path, tmp_path: Path, **kw) -> Settings:
    return Settings(
        vault=vault_dir, index_path=tmp_path / "data" / "index.sqlite3", auth_db=tmp_path / "data" / "auth.sqlite3",
        public_url="http://localhost", spaces_dir=tmp_path / "spaces",
        spaces_private_dir=tmp_path / "private-root", spaces_raw_dir=tmp_path / "raw-root",
        secret_hashes=tmp_path / "data" / "secret-hashes.txt", **kw,
    )


def _payload(result) -> dict:
    if getattr(result, "structured_content", None):
        return result.structured_content
    return json.loads(result.content[0].text)


def test_space_paths_and_create(vault_dir, tmp_path):
    s = _settings(vault_dir, tmp_path)
    sp = Spaces(s)
    assert sp.names() == ["main"]
    main = sp.paths(None)
    assert main.vault == vault_dir and main.index == s.index_path
    p = sp.create("family")
    assert p.vault == tmp_path / "spaces" / "family"
    assert (p.vault / "10-notes").is_dir() and (p.vault / "80-private").is_dir() and (p.vault / ".git").is_dir()
    assert p.index == tmp_path / "data" / "spaces" / "family" / "index.sqlite3"
    assert p.private == tmp_path / "private-root" / "family"
    assert p.secret_hashes == tmp_path / "data" / "spaces" / "family" / "secret-hashes.txt"
    assert sp.names() == ["main", "family"]
    with pytest.raises(ValueError):
        sp.create("family")
    for bad in ("../x", "A", "a/b", "", "x" * 40):
        with pytest.raises(ValueError):
            check_name(bad)
    with pytest.raises(NoteError):
        sp.vault("nobody")


def test_mcp_tools_see_only_own_space(vault_dir, tmp_path, monkeypatch):
    s = _settings(vault_dir, tmp_path, auth_mode="none", local_grade="full")
    Spaces(s).create("family")
    who = {"space": ""}
    monkeypatch.setattr(mcp_app, "current_identity",
                        lambda settings, accounts=None: (Agent("bot", "full"), who["space"]))
    server = build(s)

    async def run():
        async with Client(server) as c:
            return await steps(c)

    async def steps(c):
        who["space"] = "family"
        g = _payload(await c.call_tool("get_guidelines", {}))
        assert g["vault"]["hubs"] == []  # 새 공간에는 기본 공간의 허브가 보이지 않는다
        r = _payload(await c.call_tool("create_note", {
            "type": "concept", "title": "가족 여행 준비", "properties": {"summary": "여행 준비물"},
            "sections": {"정의": "여권 확인", "버전별 주의점": "확인 필요"},
        }))
        assert r.get("ok"), r
        found = _payload(await c.call_tool("search", {"query": "여행"}))
        assert [x["title"] for x in found["results"]] == ["가족 여행 준비"]
        assert _payload(await c.call_tool("read_note", {"note": "A사"}))["ok"] is False

        who["space"] = ""
        assert _payload(await c.call_tool("search", {"query": "여행"}))["count"] == 0
        miss = _payload(await c.call_tool("read_note", {"note": r["path"]}))
        assert miss["ok"] is False
        esc = _payload(await c.call_tool("read_note", {"note": "../spaces/family/" + r["path"]}))
        assert esc["ok"] is False
        assert _payload(await c.call_tool("read_note", {"note": "A사"}))["ok"]

        who["space"] = "ghost"  # 계정에 적힌 공간이 없으면 아무것도 못 한다
        assert _payload(await c.call_tool("search", {"query": "A사"}))["ok"] is False
        return r

    r = asyncio.run(run())
    assert (tmp_path / "spaces" / "family" / r["path"]).exists()
    assert not (vault_dir / r["path"]).exists()


def _web(vault_dir, tmp_path):
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    sp = Spaces(s)
    sp.create("family")
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    acc.add_user("mom", PW, "full", reviewer=True, space="family")
    fam = sp.vault("family")
    made = fam.create(Agent("bot", "full"), type="concept", title="김장 순서", sections={"정의": "배추 절이기", "버전별 주의점": "확인 필요"})
    main = sp.vault(None)
    mine = main.create(Agent("bot", "full"), type="howto", title="DB 이관 절차", properties=HOWTO_PROPS,
                       sections=HOWTO_SECTIONS)
    app = build(s, spaces=sp).streamable_http_app()
    return s, acc, app, made["path"], mine["path"]


def _login(app, user):
    c = TestClient(app, base_url="http://localhost")
    assert c.post("/review/login", data={"username": user, "password": PW, "next": "/notes"},
                  follow_redirects=False).status_code == 303
    return c


def test_web_pages_are_per_space(vault_dir, tmp_path):
    _, acc, app, fam_path, main_path = _web(vault_dir, tmp_path)
    mom, me = _login(app, "mom"), _login(app, "me")

    home = mom.get("/notes")
    assert home.status_code == 200 and "김장 순서" in home.text and "DB 이관 절차" not in home.text
    assert "manifest.webmanifest" in home.text and home.headers["X-Note-Page"] == "1"
    assert "script-src 'self'" in home.headers["Content-Security-Policy"]
    assert "김장 순서" not in me.get("/notes").text
    assert "김장 순서" in mom.get("/notes", params={"q": "김장"}).text
    assert me.get("/notes", params={"q": "김장"}).text.count("김장 순서") == 0

    view = mom.get("/notes/view", params={"path": fam_path})
    assert "배추 절이기" in view.text
    assert me.get("/notes/view", params={"path": fam_path}).status_code == 404
    assert mom.get("/notes/view", params={"path": main_path}).status_code == 404
    assert mom.get("/notes/view", params={"path": "../../" + main_path}).status_code == 404
    assert mom.get("/notes/open", params={"title": "A사"}).status_code == 404

    # 승인 화면도 자기 공간 것만
    assert mom.get("/review").status_code == 200 and "DB 이관 절차" not in mom.get("/review").text
    assert "배추" in mom.get("/review/note", params={"path": fam_path}).text
    assert "배추" not in me.get("/review/note", params={"path": fam_path}).text

    # 링크 이동과 비밀 노트
    assert "비밀 노트는 웹에서 보이지 않습니다" in me.get(
        "/notes/view", params={"path": "80-private/A사 운영 WAS 1 접속.md"}).text
    folder = me.get("/notes/folder", params={"f": "10-notes"}).text
    assert folder.split("<main>", 1)[1].count("DB 이관 절차") == 1  # 목록에 한 번(왼쪽 폴더 트리는 따로)
    assert me.get("/notes/manifest.webmanifest").json()["start_url"] == "/notes"
    assert "serviceWorker" in me.get("/notes/app.js").text

    # 로그인 안 하면 로그인 화면, 로그아웃은 기기 사본을 지운다
    anon = TestClient(app, base_url="http://localhost")
    assert "로그인" in anon.get("/notes").text and "김장" not in anon.get("/notes").text
    page = me.get("/notes").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    out = me.post("/review/logout", data={"csrf": csrf}, follow_redirects=False)
    assert "storage" in out.headers["Clear-Site-Data"]

    # 공간을 옮기면 로그인이 끊기고, 다시 들어오면 새 공간만 보인다
    acc.set_space("mom", "")
    assert "로그인" in mom.get("/notes").text
    mom = _login(app, "mom")
    assert "DB 이관 절차" in mom.get("/notes").text and "김장 순서" not in mom.get("/notes").text


def test_intake_goes_to_own_space(vault_dir, tmp_path):
    s = _settings(vault_dir, tmp_path, raw_dir=tmp_path / "raw-main", private_dir=tmp_path / "private-main")
    sp = Spaces(s)
    sp.create("family")
    acc = Accounts(s.auth_db)
    acc.add_user("mom", PW, "full", reviewer=True, space="family")
    router = IntakeRouter(s, acc, sp)
    c = TestClient(router.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": "mom", "password": PW})
    page = c.get("/collect").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/collect", data={"csrf": csrf, "memo": "공유기 관리자 비밀번호: Qwer1234!@ 메모해 둠"})
    assert "넣었습니다" in r.text
    fam_inbox = list((tmp_path / "spaces" / "family" / "00-inbox").glob("*.md"))
    assert len(fam_inbox) == 1 and "Qwer1234!@" not in fam_inbox[0].read_text(encoding="utf-8")
    assert not list((vault_dir / "00-inbox").glob("*.md")) if (vault_dir / "00-inbox").exists() else True
    assert list((tmp_path / "raw-root" / "family").rglob("memo.txt"))
    assert not (tmp_path / "raw-main").exists() or not list((tmp_path / "raw-main").rglob("memo.txt"))
    privs = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "private-root" / "family").glob("*.md"))
    assert "Qwer1234!@" in privs


def test_token_and_reminder_spaces(tmp_path):
    t = parse_tokens("bot@family:draft:" + "x" * 30)
    assert t["x" * 30] == ("bot@family", "draft")
    base = RemindConfig(state_path=tmp_path / "reminders.json")
    assert space_config(base, "main", "main") is base
    fam = space_config(base, "family", "main")
    assert fam.state_path == tmp_path / "spaces" / "family" / "reminders.json"


def test_set_space_revokes_tokens(tmp_path):
    acc = Accounts(tmp_path / "a.sqlite3")
    acc.add_user("bot", PW, "draft")
    acc.save_token("tok", "access", "c", "bot", [], None, None, None)
    assert acc.load_token("tok", "access")
    acc.set_space("bot", "family")
    assert acc.get_user("bot").space == "family"
    assert acc.load_token("tok", "access") is None


def _gdata(page: str) -> list[dict]:
    return [json.loads(x) for x in re.findall(r'class="gdata">(.*?)</script>', page, re.DOTALL)]


def test_secret_note_side_panel(vault_dir, tmp_path):
    """비밀 노트에도 일반 노트처럼 그래프·목차·백링크가 나온다. 비밀 노트가 거는 링크는 그 화면에만 보인다."""
    priv = tmp_path / "private-main"
    (priv / "고객사").mkdir(parents=True)
    (priv / "고객사" / "A사 WAS.md").write_text(
        "---\ntype: secret\nip: [10.9.8.7]\n---\n\n## 접속\n\n[[배포 절차]] 참고, [[A사 DB]]\n", encoding="utf-8")
    (priv / "A사 DB.md").write_text("[[고객사/A사 WAS]]와 같은 망, [[비밀 전용 링크]]\n", encoding="utf-8")
    s = _settings(vault_dir, tmp_path, auth_mode="local", private_dir=priv)
    sp = Spaces(s)
    Accounts(s.auth_db).add_user("me", PW, "full", reviewer=True)
    v = sp.vault(None)
    for title, link in (("WAS 접속", "[[A사 WAS|<IP-1>]]"), ("WAS 점검", "[[고객사/A사 WAS]]"), ("배포 절차", "없음")):
        v.create(Agent("bot", "full"), type="concept", title=title,
                 sections={"정의": f"주소는 {link}", "버전별 주의점": "확인 필요"})
    me = _login(build(s, spaces=sp).streamable_http_app(), "me")
    page = me.get("/notes/secret", params={"title": "A사 WAS"}).text
    one, two = _gdata(page)
    names = {n["t"]: n for n in one["nodes"]}
    # 적는 법이 다른 링크도 한 점으로 모인다
    assert set(names) == {"A사 WAS", "WAS 접속", "WAS 점검", "배포 절차", "A사 DB"} and len(one["nodes"]) == 5
    assert names["A사 WAS"]["c"] and names["A사 DB"]["k"] == "secret" and len(one["edges"]) == 4
    assert set(names) <= {n["t"] for n in two["nodes"]}
    assert "10.9.8.7" not in json.dumps([one, two])
    side = page.split('class="side"')[1]
    assert "이 노트를 가리키는 노트 3" in side and 'href="#h1">접속</a>' in side
    big = re.search(r'class="more" href="(/notes/graph\?k=k[0-9a-f]{12})"', side).group(1)
    r = me.get(big)
    assert {n["t"] for n in _gdata(r.text)[0]["nodes"]} == set(names) and "X-Note-Page" not in r.headers
    assert big + "&amp;" in r.text or big + "&" in r.text  # 단계·표시 설정을 바꿔도 이 노트에 머문다
    # 공용 그래프에는 비밀 노트 안의 링크가 섞이지 않는다
    whole = _gdata(me.get("/notes/graph").text)[0]
    assert "비밀 전용 링크" not in str(whole)
    i = {n["t"]: x for x, n in enumerate(whole["nodes"])}
    assert "배포 절차" in i and not any(i["배포 절차"] in e for e in whole["edges"])


def test_secret_notes_open_on_web_but_not_over_mcp(vault_dir, tmp_path, monkeypatch):
    """비밀 노트: 웹 보기에서는 링크를 따라 열리고, MCP 도구로는 본문을 못 읽는다."""
    priv = tmp_path / "private-main"
    (priv / "고객사").mkdir(parents=True)
    (priv / "고객사" / "A사 WAS.md").write_text(
        "---\ntype: secret\nip: [10.9.8.7]\n---\n\n- WAS 1 IP: `10.9.8.7`\n", encoding="utf-8")
    (priv / ".hidden.md").write_text("숨김 10.1.1.1", encoding="utf-8")
    (tmp_path / "outside.md").write_text("밖 10.2.2.2", encoding="utf-8")
    s = _settings(vault_dir, tmp_path, auth_mode="local", private_dir=priv)
    sp = Spaces(s)
    sp.create("family")
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    acc.add_user("mom", PW, "full", reviewer=True, space="family")
    (vault_dir / "80-private").mkdir(exist_ok=True)
    main = sp.vault(None)
    made = main.create(Agent("bot", "full"), type="concept", title="WAS 접속",
                       sections={"정의": "주소는 [[A사 WAS|<IP-1>]]", "버전별 주의점": "확인 필요"})
    app = build(s, spaces=sp).streamable_http_app()
    me, mom = _login(app, "me"), _login(app, "mom")

    view = me.get("/notes/view", params={"path": made["path"]})
    assert "/notes/open?title=A%EC%82%AC%20WAS" not in view.text  # 주소에 비밀 노트 제목을 남기지 않는다
    assert re.search(r'class="lk-secret" href="/notes/secret\?k=k[0-9a-f]{12}"', view.text)
    hop = me.get("/notes/open", params={"title": "A사 WAS"}, follow_redirects=False)
    assert hop.status_code == 303 and hop.headers["location"].startswith("/notes/secret?")
    page = me.get(hop.headers["location"])
    assert page.status_code == 200 and "10.9.8.7" in page.text
    assert "80-private" not in page.text  # 폴더 이름은 보여 주지 않는다
    assert page.text.count('href="/collect/secret"') == 3  # 왼쪽 목록, 제목 위, 계정 메뉴(PC)
    assert page.headers["Cache-Control"] == "no-store" and "X-Note-Page" not in page.headers
    assert 'class="pill wrap"' not in page.text  # .wrap은 화면 틀(flex·전체 높이) 이름이라 알약이 세로로 늘어난다
    sealed = me.get("/notes/view", params={"path": "80-private/A사 WAS.md"}, follow_redirects=False)
    assert sealed.status_code == 303 and "/notes/secret" in sealed.headers["location"]

    # 다른 회원, 로그인 안 한 사람, 숨김·폴더 밖 파일은 안 된다
    assert mom.get("/notes/secret", params={"title": "A사 WAS"}).status_code == 404
    anon = TestClient(app, base_url="http://localhost")
    assert anon.get("/notes/secret", params={"title": "A사 WAS"}, follow_redirects=False).status_code == 303
    for bad in (".hidden", "../outside", "../../outside", "고객사/../../outside", ""):
        r = me.get("/notes/secret", params={"title": bad})
        assert r.status_code == 404 and "10.1.1.1" not in r.text and "10.2.2.2" not in r.text

    # 사람 화면 검색: 비밀 노트도 이름·값으로 찾되 값은 가린다. 다른 회원은 못 찾는다
    found = me.get("/notes", params={"q": "10.9.8.7"})
    sec = found.text.split('class="sec-search"')[1].split("</section>")[0]
    assert "A사 WAS" in sec and "10.9.8.7" not in sec
    assert "/notes/secret?k=" in sec and "WAS 1 IP: ●●●" in sec
    assert "A사 WAS" in me.get("/notes", params={"q": "was"}).text
    assert "비밀 노트 <small" not in mom.get("/notes", params={"q": "10.9.8.7"}).text
    assert "10.1.1.1" not in me.get("/notes", params={"q": "숨김"}).text

    # MCP: 같은 서버라도 비밀 노트 본문·값은 보이지 않는다
    monkeypatch.setattr(mcp_app, "current_identity", lambda settings, accounts=None: (Agent("bot", "full"), ""))
    server = build(s, spaces=sp)

    async def run():
        async with Client(server) as c:
            out = []
            for note in ("A사 WAS", "80-private/A사 WAS.md", "80-private/고객사/A사 WAS.md", "../private-main/고객사/A사 WAS.md"):
                out.append(_payload(await c.call_tool("read_note", {"note": note})))
            out.append(_payload(await c.call_tool("search", {"query": "10.9.8.7"})))
            return out

    for r in asyncio.run(run()):
        assert "10.9.8.7" not in json.dumps(r, ensure_ascii=False)
        assert r.get("count", 0) == 0


def test_web_viewer_graph_and_layout(vault_dir, tmp_path):
    """새 웹 뷰어: 폴더 트리·목차·백링크·연결 그래프(이 노트 주변/전체), 비밀·없는 노트 표시."""
    priv = tmp_path / "private-main"
    priv.mkdir()
    (priv / "A사 WAS.md").write_text("---\ntype: secret\nip: [10.9.8.7]\n---\n\n- IP\n", encoding="utf-8")
    s = _settings(vault_dir, tmp_path, auth_mode="local", private_dir=priv)
    sp = Spaces(s)
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    main = sp.vault(None)
    a = main.create(Agent("bot", "full"), type="concept", title="접속 구조",
                    sections={"정의": "주소는 [[A사 WAS|<IP-1>]], 절차는 [[없는 절차]]", "버전별 주의점": "확인 필요"})
    b = main.create(Agent("bot", "full"), type="concept", title="장애 대응",
                    sections={"정의": "[[접속 구조]] 참고", "버전별 주의점": "확인 필요"})
    app = build(s, spaces=sp).streamable_http_app()
    me = _login(app, "me")

    view = me.get("/notes/view", params={"path": a["path"]})
    t = view.text
    assert view.status_code == 200 and 'class="tree"' in t and 'aria-current="page"' in t
    assert 'class="lk-secret"' in t and 'class="lk-missing"' in t
    assert '<h2 id="h1">' in t and 'href="#h1"' in t  # 목차
    assert "장애 대응" in t.split('class="side"', 1)[1]  # 백링크
    assert 'class="tabs"' in t and "/notes/viewer.js" in t
    g = json.loads(re.search(r'class="gdata">(.*?)</script>', t).group(1))
    kinds = {n["t"]: n["k"] for n in g["nodes"]}
    assert kinds == {"접속 구조": "note", "장애 대응": "note", "A사 WAS": "secret", "없는 절차": "missing"}
    assert len(g["edges"]) == 3 and [n["t"] for n in g["nodes"] if n["c"]] == ["접속 구조"]
    assert "10.9.8.7" not in t

    page = me.get("/notes/graph", params={"path": b["path"], "depth": "2"})
    g2 = json.loads(re.search(r'class="gdata">(.*?)</script>', page.text).group(1))
    assert {n["t"] for n in g2["nodes"]} >= {"장애 대응", "접속 구조", "A사 WAS"}
    one = me.get("/notes/graph", params={"path": b["path"]}).text
    g1 = json.loads(re.search(r'class="gdata">(.*?)</script>', one).group(1))
    assert {n["t"] for n in g1["nodes"]} == {"장애 대응", "접속 구조"}
    allg = me.get("/notes/graph").text
    assert "전체 노트" in allg and "10.9.8.7" not in allg
    assert "function layout" in me.get("/notes/viewer.js").text


def test_web_viewer_hides_done_inbox_notes(vault_dir, tmp_path):
    """정리된(done) 수집함 노트는 트리·목록·개수·그래프에서 숨고, 수집함의 '보기'로만 나온다."""
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    sp = Spaces(s)
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    main = sp.vault(None)
    made = main.create(Agent("bot", "full"), type="concept", title="정리 결과",
                       sections={"정의": "[[수집 끝남]]에서 정리", "버전별 주의점": "확인 필요"})
    inbox = vault_dir / "00-inbox"
    inbox.mkdir(exist_ok=True)
    (inbox / "수집 끝남.md").write_text(
        "---\ntype: inbox\nstatus: done\nnotes: ['[[정리 결과]]']\n---\n\n메모\n", encoding="utf-8")
    (inbox / "수집 대기.md").write_text("---\ntype: inbox\nstatus: new\n---\n\n메모\n", encoding="utf-8")
    main.index.sync()
    app = build(s, spaces=sp).streamable_http_app()
    me = _login(app, "me")

    home = me.get("/notes").text
    assert "수집 대기" in home and "수집 끝남" not in home and "수집함 1</a>" in home
    box = me.get("/notes/folder", params={"f": "00-inbox"}).text
    assert "수집 대기" in box and "수집 끝남" not in box.split('class="inner"', 1)[1]
    assert "정리된 노트 1건은 숨겼어요" in box
    shown = me.get("/notes/folder", params={"f": "00-inbox", "done": "1"}).text
    assert "수집 끝남" in shown.split('class="inner"', 1)[1] and "정리됨" in shown
    allg = me.get("/notes/graph").text
    g = json.loads(re.search(r'class="gdata">(.*?)</script>', allg).group(1))
    assert "수집 끝남" not in {n["t"] for n in g["nodes"]}
    view = me.get("/notes/view", params={"path": made["path"]}).text
    g1 = json.loads(re.search(r'class="gdata">(.*?)</script>', view).group(1))
    assert {n["t"] for n in g1["nodes"]} == {"정리 결과"}
    own = me.get("/notes/view", params={"path": "00-inbox/수집 끝남.md"})
    assert own.status_code == 200 and "수집 끝남" in own.text


def test_web_graph_filters(vault_dir, tmp_path):
    """그래프는 기본으로 수집함·관리 노트와 출처(원본) 링크를 빼고, 표시 설정으로 켤 수 있다."""
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    sp = Spaces(s)
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    main = sp.vault(None)
    bot = Agent("bot", "full")
    main.create(bot, type="concept", title="중심 개념", sections={"정의": "[[수집 메모]]와 [[운영 규칙]]", "버전별 주의점": "-"})
    for f in ("00-inbox", "10-notes"):
        (vault_dir / f).mkdir(exist_ok=True)
    (vault_dir / "00-inbox" / "수집 메모.md").write_text("---\ntype: inbox\n---\n\n메모\n", encoding="utf-8")
    (vault_dir / "90-meta").mkdir(exist_ok=True)
    (vault_dir / "90-meta" / "운영 규칙.md").write_text("---\ntype: reference\n---\n\n규칙\n", encoding="utf-8")
    (vault_dir / "10-notes" / "참고 자료.md").write_text(
        "---\ntype: reference\nsource: '[[원본 녹음 파일]]'\n---\n\n[[중심 개념]] 참고\n", encoding="utf-8")
    main.index.sync()
    me = _login(build(s, spaces=sp).streamable_http_app(), "me")

    def titles(**params) -> set[str]:
        t = me.get("/notes/graph", params=params).text
        return {n["t"] for n in json.loads(re.search(r'class="gdata">(.*?)</script>', t).group(1))["nodes"]}

    base = titles()
    assert {"중심 개념", "참고 자료"} <= base
    assert not base & {"수집 메모", "운영 규칙", "원본 녹음 파일"}
    page = me.get("/notes/graph").text
    assert "표시 설정" in page and "3개 숨김" in page
    on = titles(show="inbox,meta,source,missing")
    assert {"수집 메모", "운영 규칙", "원본 녹음 파일"} <= on
    assert {"중심 개념", "참고 자료"} <= titles(show="-")
    (vault_dir / "10-notes" / "홀로 노트.md").write_text("---\ntype: reference\n---\n\n혼자\n", encoding="utf-8")
    main.index.sync()
    assert "홀로 노트" in titles() and "홀로 노트" not in titles(show="log,task,missing")


def test_web_viewer_embeds_and_files(vault_dir, tmp_path):
    """![[그림]]은 /notes/file로 보이고, ![[노트#제목]]은 그 부분을 끼워 넣는다. 비밀 노트는 링크만."""
    priv = tmp_path / "private-main"
    priv.mkdir()
    (priv / "A사 WAS.md").write_text("---\ntype: secret\n---\n\n- 10.9.8.7\n", encoding="utf-8")
    s = _settings(vault_dir, tmp_path, auth_mode="local", private_dir=priv)
    sp = Spaces(s)
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    main = sp.vault(None)
    (vault_dir / "90-meta" / "첨부").mkdir(parents=True, exist_ok=True)
    (vault_dir / "90-meta" / "첨부" / "구성도.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (vault_dir / "10-notes").mkdir(exist_ok=True)
    (vault_dir / "10-notes" / "원본 절차.md").write_text(
        "---\ntype: reference\n---\n\n## 순서\n재발급 후 적용\n## 기타\n다른 내용\n", encoding="utf-8")
    (vault_dir / "10-notes" / "모음.md").write_text(
        "---\ntype: reference\n---\n\n![[구성도.png|300]]\n\n![[원본 절차#순서]]\n\n![[A사 WAS]]\n\n- [ ] 할 일\n",
        encoding="utf-8")
    main.index.sync()
    me = _login(build(s, spaces=sp).streamable_http_app(), "me")
    t = me.get("/notes/view", params={"path": "10-notes/모음.md"}).text
    assert '<img class="emb-img" src="/notes/file?name=%EA%B5%AC%EC%84%B1%EB%8F%84.png"' in t and 'width="300"' in t
    assert "재발급 후 적용" in t and "다른 내용" not in t
    assert "10.9.8.7" not in t and 'class="lk-secret"' in t
    assert 'type="checkbox" disabled' in t
    f = me.get("/notes/file", params={"name": "구성도.png"})
    assert f.status_code == 200 and f.headers["content-type"] == "image/png"
    assert me.get("/notes/file", params={"name": "../../etc/passwd"}).status_code == 404
    assert me.get("/notes/file", params={"name": "모음.md"}).status_code == 404


def test_web_tree_groupings(vault_dir, tmp_path):
    """왼쪽 목록은 폴더 말고 종류·고객사·프로젝트로도 묶어 볼 수 있다."""
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    sp = Spaces(s)
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    main = sp.vault(None)
    (vault_dir / "10-notes").mkdir(exist_ok=True)
    (vault_dir / "10-notes" / "A사 접속 장애.md").write_text(
        "---\ntype: troubleshooting\ncustomer: '[[A사]]'\nproject: '[[A사 차세대]]'\n---\n\n본문\n", encoding="utf-8")
    (vault_dir / "10-notes" / "일반 메모.md").write_text("---\ntype: reference\n---\n\n본문\n", encoding="utf-8")
    main.index.sync()
    me = _login(build(s, spaces=sp).streamable_http_app(), "me")
    t = me.get("/notes").text
    tree = t.split('class="tree', 1)[1].split("</nav>", 1)[0]
    for k in ("tv-f", "tv-t", "tv-c", "tv-p"):
        assert f'id="{k}"' in tree
    cust = tree.split('class="tp tp-c"', 1)[1].split('class="tp tp-p"', 1)[0]
    assert "<span>A사</span>" in cust and "A사 접속 장애" in cust
    # 허브·참고 자료처럼 고객사에 소속될 필요가 없는 노트는 '지정 안 됨'에 넣지 않는다
    assert "지정 안 됨" not in cust and "일반 메모" not in cust
    kinds = tree.split('class="tp tp-t"', 1)[1].split('class="tp tp-c"', 1)[0]
    assert "<span>문제 해결</span>" in kinds and "<span>참고</span>" in kinds
    proj = tree.split('class="tp tp-p"', 1)[1]
    assert "<span>A사 차세대</span>" in proj


def test_web_code_highlight_endpoint(vault_dir, tmp_path):
    """코드 블록 언어를 바꾸면 /notes/hl이 그 언어로 색을 입혀 준다. 로그인 필요."""
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    sp = Spaces(s)
    Accounts(s.auth_db).add_user("me", PW, "full", reviewer=True)
    app = build(s, spaces=sp).streamable_http_app()
    with TestClient(app) as anon:
        assert anon.post("/notes/hl", json={"code": "ls", "lang": "bash"}).status_code == 401
    me = _login(app, "me")
    r = me.post("/notes/hl", json={"code": "SELECT 1 FROM dual", "lang": "plsql"})
    assert r.status_code == 200 and 'class="k"' in r.text
    assert me.post("/notes/hl", json={"code": "<i>", "lang": "text"}).text == "&lt;i&gt;"
    assert me.post("/notes/hl", content=b"x").status_code == 400
    assert "/notes/hl" in me.get("/notes/app.js").text


def test_web_shortcut_keys(vault_dir, tmp_path):
    """메뉴·새로 넣기·검색에 단축키 표시(data-key)가 붙고, app.js가 팝업과 단축키를 처리한다."""
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    Accounts(s.auth_db).add_user("me", PW, "full", reviewer=True)
    me = _login(build(s, spaces=Spaces(s)).streamable_http_app(), "me")
    page = me.get("/notes").text
    for k in ('data-key="Ctrl+Space"', 'data-key="Ctrl+K"', 'data-key="Alt+N"', 'data-key="Alt+S"', 'data-key="Ctrl+Alt+F"'):
        assert k in page
    sched = me.get("/schedule?view=month").text
    assert 'data-key="Ctrl+Alt+1"' in sched and 'data-key="Ctrl+Alt+0"' in sched
    js = me.get("/notes/app.js").text
    assert "/collect/form" in js and "dataset.key" in js


def test_web_settings_page_key_hints(vault_dir, tmp_path):
    """설정 화면: 단축키 힌트 켜기·끄기와 단축키 목록. 머리말의 내 계정 동그라미가 설정으로 간다."""
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    Accounts(s.auth_db).add_user("me", PW, "full", reviewer=True)
    me = _login(build(s, spaces=Spaces(s)).streamable_http_app(), "me")
    page = me.get("/notes/settings").text
    assert 'id="opt-khint"' in page and "<kbd>Space</kbd>" in page and "단축키 힌트 보기" in page
    assert 'href="/notes/settings"' in me.get("/notes").text
    assert "key-hints" in me.get("/notes/app.js").text


def test_settings_categories(vault_dir, tmp_path):
    """설정은 카테고리로 나뉘고, 모든 칸이 어느 한 카테고리에 들어 있다. 저장하고 돌아오면 그 칸의 카테고리가 열린다."""
    import re

    from note_server.gateway.settings_page import GROUP_OF, GROUPS

    s = _settings(vault_dir, tmp_path, auth_mode="local")
    Accounts(s.auth_db).add_user("me", PW, "full", reviewer=True)
    me = _login(build(s, spaces=Spaces(s)).streamable_http_app(), "me")
    page = me.get("/notes/settings").text
    assert re.findall(r'<a href="#g-(\w+)"', page) == [g[0] for g in GROUPS]
    parts = re.split(r'<div class="setp[^"]*" id="g-(\w+)"', page)
    where = {box: key for key, body in zip(parts[1::2], parts[2::2])
             for box in re.findall(r'<section class="setbox[^"]*" id="(\w+)"', body)}
    assert where == GROUP_OF and page.count('<section class="setbox') == len(GROUP_OF)
    assert 'class="setw home"' in page and 'id="setq"' in page and '<div class="setp on" id="g-account"' in page
    page = me.get("/notes/settings", params={"at": "shares", "ok": "링크를 껐어요"}).text
    assert '<div class="setp on" id="g-notes"' in page and 'class="setw"' in page
    assert page.count("링크를 껐어요") == 1
    page = me.get("/notes/settings", params={"ok": "공휴일: 표시 안 함"}).text  # 일정 저장은 at 없이 온다
    assert '<div class="setp on" id="g-sched"' in page and page.count("공휴일: 표시 안 함") == 1


def test_account_menu_and_avatar(vault_dir, tmp_path):
    """프로필 동그라미를 누르면 계정 메뉴(설정·볼트 점검·사이트 관리·로그아웃). 사진을 올리고 지울 수 있다."""
    import re

    s = _settings(vault_dir, tmp_path, auth_mode="local")
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True, admin=True)
    acc.add_user("you", PW, "full", reviewer=True)
    app = build(s, spaces=Spaces(s)).streamable_http_app()
    me = _login(app, "me")
    page = me.get("/notes").text
    menu = page[page.index('<details class="umenu">'):]
    assert "/review/logout" in menu and "/notes/lint" in menu and "사이트 관리" in menu
    nav = page[page.index('<nav class="topnav"'):page.index('<details class="umenu">')]
    assert "/notes/lint" not in nav and 'href="/admin"' not in nav and "로그아웃" not in nav
    assert "사이트 관리" not in _login(app, "you").get("/notes").text
    # 일정 설정은 회원 설정 화면 안으로
    st = me.get("/notes/settings").text
    assert "업무 구분" in st and "거주 국가" in st and "볼트 점검" in st
    assert me.get("/schedule/settings", follow_redirects=False).headers["location"].startswith("/notes/settings")
    csrf = re.search(r'name="csrf" value="([^"]+)"', st).group(1)
    import struct
    import zlib

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"\x00" + b"\x00" * 6 + b"\x00" + b"\x00" * 6)) + chunk(b"IEND", b""))
    r = me.post("/notes/settings/avatar", data={"csrf": csrf, "action": "upload"},
                files={"photo": ("a.png", png, "image/png")})
    assert "프로필 사진을 바꿨어요" in r.text and '<img src="/notes/avatar?v=' in r.text
    a = me.get("/notes/avatar")
    assert a.content == png and a.headers["content-type"] == "image/png"
    r = me.post("/notes/settings/avatar", data={"csrf": csrf, "action": "upload"},
                files={"photo": ("a.html", b"<html>", "image/png")})
    assert "300KB 이하만" in r.text and me.get("/notes/avatar").content == png
    # 그림 표지는 맞지만 HTML·스크립트를 섞은 파일(다형 파일), 너무 큰 가로세로는 거부
    evil = png[:-12] + chunk(b"tEXt", b"c\x00<script>alert(1)</script>") + png[-12:]
    r = me.post("/notes/settings/avatar", data={"csrf": csrf, "action": "upload"},
                files={"photo": ("a.png", evil, "image/png")})
    assert "300KB 이하만" in r.text
    huge = png[:16] + struct.pack(">II", 100000, 100000) + png[24:]
    r = me.post("/notes/settings/avatar", data={"csrf": csrf, "action": "upload"},
                files={"photo": ("a.png", huge, "image/png")})
    assert "300KB 이하만" in r.text and me.get("/notes/avatar").content == png
    assert me.get("/notes/avatar").headers["x-content-type-options"] == "nosniff"
    me.post("/notes/settings/avatar", data={"csrf": csrf, "action": "remove"})
    assert me.get("/notes/avatar").status_code == 404
    # 닉네임: 화면 이름만 바뀌고 로그인 아이디는 그대로
    r = me.post("/notes/settings/profile", data={"csrf": csrf, "nickname": "  재성\x07 <b>  "})
    assert "닉네임: 재성 &lt;b&gt;" in r.text and acc.get_user("me").nickname == "재성 <b>"
    page = me.get("/notes").text
    assert "<b>재성 &lt;b&gt;</b><small>@me</small>" in page and ">재</summary>" in page
    r = me.post("/notes/settings/profile", data={"csrf": csrf, "nickname": "가" * 21})
    assert "20자까지" in r.text
    me.post("/notes/settings/profile", data={"csrf": csrf, "nickname": ""})
    assert acc.get_user("me").display == "me"
    # 볼트 안 '그림' 중 이름만 그림인 파일은 내보내지 않는다
    (vault_dir / "10-notes").mkdir(exist_ok=True)
    (vault_dir / "10-notes" / "x.png").write_bytes(b"<html><script>alert(1)</script>")
    (vault_dir / "10-notes" / "ok.png").write_bytes(png)
    assert me.get("/notes/file", params={"name": "x.png"}).status_code == 415
    ok = me.get("/notes/file", params={"name": "ok.png"})
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/png"


def test_upload_guard_zip_and_size():
    """이관 zip: 압축 폭탄·너무 많은 항목·위로 올라가는 경로는 막는다. 요청 크기는 읽기 전에 자른다."""
    import io
    import zipfile

    from note_server.core.upload_guard import request_too_big
    from note_server.intake.migrate import MAX_ITEMS, unpack

    def mk(entries):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
            for n, d in entries:
                z.writestr(n, d)
        return b.getvalue()

    out, _ = unpack([("a.zip", mk([("../../etc/x.md", "a"), ("ok/n.md", "b"), (".git/c", "c")]))])
    assert [r for r, _ in out] == ["ok/n.md"]
    with pytest.raises(ValueError, match="압축 폭탄"):
        unpack([("b.zip", mk([("big.md", b"\0" * (20 * 1024 * 1024))]))])
    with pytest.raises(ValueError, match="너무 많습니다"):
        unpack([("c.zip", mk([(f"{i}.md", "") for i in range(MAX_ITEMS * 2 + 1)]))])
    assert request_too_big({}, 10) and request_too_big({"content-length": "11"}, 10)
    assert not request_too_big({"content-length": "10"}, 10)
