"""그래프 고도화: 영역·번호 데이터, 점검(고립·약한 연결·허브 후보)과 이어 볼 노트 제안."""

import json
import re

from note_server.core import graph_check
from note_server.gateway.accounts import Accounts
from tests.test_spaces import PW, Spaces, _login, _settings, build


def _write(root, rel, fm, body=""):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\n{fm}\n---\n\n{body}\n", encoding="utf-8")


def _texts(**bodies):
    return {f"10-notes/{t}.md": {"title": t, "aliases": [], "body": b} for t, b in bodies.items()}


def test_check_buckets():
    rows = {p: {"m": ""} for p in (
        "10-notes/고립.md", "10-notes/분류만.md", "10-notes/중심.md", "10-notes/가.md", "10-notes/나.md", "10-notes/다.md",
        "30-hubs/허브.md", "05-areas/업무.md", "00-inbox/수집.md", "10-notes/출처만.md", "10-notes/숨김.md")}
    adj = {p: set() for p in rows}

    def link(a, b):
        adj[a].add(b)
        adj[b].add(a)

    for t in ("분류만", "중심", "가"):
        link(f"10-notes/{t}.md", "30-hubs/허브.md")
    for t in ("가", "나", "다"):
        link("10-notes/중심.md", f"10-notes/{t}.md")
    src = {"10-notes/출처만.md": {"00-inbox/수집.md"}, "00-inbox/수집.md": {"10-notes/출처만.md"}}
    got = graph_check.check(rows, adj, src, {}, {"10-notes/숨김.md"})
    # 영역·수집함·숨긴 노트는 고립에 넣지 않고, 출처 링크만 있는 노트는 고립이 아니라 약한 연결이다
    assert [x["path"] for x in got["isolated"]] == ["10-notes/고립.md"]
    assert {x["path"] for x in got["weak"]} == {"10-notes/분류만.md", "10-notes/출처만.md"}
    # 이미 허브인 노트는 연결이 많아도 후보가 아니다
    assert got["hubs"] == [{"path": "10-notes/중심.md", "n": 3}]
    assert [x["path"] for x in got["nohub"]] == ["30-hubs/허브.md"]


def test_suggest_mentions_and_overlap():
    texts = _texts(**{
        "야간 작업": "아카이브 로그 정리를 끝내고 mysql을 본다", "아카이브 로그 정리": "보관 주기", "sql": "질의",
        "리스너 점검": "리스너 포트 충돌과 재기동 순서", "접속 장애": "리스너 포트 충돌이 원인, 재기동으로 해결", "기타 연습": "스케일"})
    p = "10-notes/{}.md".format
    got = graph_check.suggest(texts, [p("야간 작업"), p("접속 장애"), p("기타 연습")], {})
    assert [x["path"] for x in got[p("야간 작업")]] == [p("아카이브 로그 정리")]  # mysql 안의 sql은 치지 않는다
    assert got[p("접속 장애")][0]["path"] == p("리스너 점검") and "겹치는 말" in got[p("접속 장애")][0]["why"]
    assert p("기타 연습") not in got  # 억지 제안은 하지 않는다
    # 이미 이어진 노트는 제안하지 않는다
    assert graph_check.suggest(texts, [p("야간 작업")], {p("야간 작업"): {p("아카이브 로그 정리")}}) == {}


def test_graph_page_areas_and_check_panel(vault_dir, tmp_path):
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    sp = Spaces(s)
    Accounts(s.auth_db).add_user("me", PW, "full", reviewer=True)
    _write(vault_dir, "05-areas/업무.md", "type: area")
    _write(vault_dir, "05-areas/가온테크.md", "type: area\nkind: org\nparent: '[[업무]]'")
    _write(vault_dir, "25-customers/Z사.md", "type: customer\narea: '[[가온테크]]'")
    _write(vault_dir, "10-notes/물려받음.md", "type: reference\nnumber: 901\ncustomer: '[[Z사]]'", "본문")
    _write(vault_dir, "10-notes/<b>외톨이.md", "type: reference", "물려받음 노트를 참고")
    sp.vault(None).index.sync()
    me = _login(build(s, spaces=sp).streamable_http_app(), "me")

    def page(**params):
        t = me.get("/notes/graph", params=params).text
        return t, json.loads(re.search(r'class="gdata">(.*?)</script>', t).group(1))

    t, g = page()
    by = {n["t"]: n for n in g["nodes"]}
    assert by["물려받음"]["a"] == "업무/가온테크" and by["물려받음"]["no"] == 901
    assert "가온테크" not in by and "업무" not in by  # 영역 노트는 떠 있는 점으로 나오지 않는다
    areas = {a["p"]: a for a in g["areas"]}
    assert {"업무", "업무/가온테크"} <= set(areas) and areas["업무"]["c"] != areas["업무/가온테크"]["c"]
    assert 'data-area="업무/가온테크"' in t and 'class="gq"' in t
    panel = t.split('class="gcheck"', 1)[1].split("</aside>", 1)[0]
    alone = panel.split('data-sec="isolated"', 1)[1].split("</details>", 1)[0]
    assert "&lt;b&gt;외톨이" in alone and "<b>외톨이" not in panel
    assert "이 노트 본문에 이름이 나와요" in alone  # 물려받음 제안
    assert "물려받음" in panel.split('data-sec="weak"', 1)[1].split("</details>", 1)[0]
    assert " hidden>" in panel[:60]
    assert " hidden>" not in page(check="1")[0].split('class="gcheck"', 1)[1][:60]
    # 노트 옆 작은 그래프는 1·2단계를 함께 담는다
    note = me.get("/notes/n/901").text
    small = [json.loads(x) for x in re.findall(r'class="gdata">(.*?)</script>', note)]
    assert len(small) == 2 and len(small[0]["nodes"]) <= len(small[1]["nodes"]) and 'data-md="2"' in note
    # 노트 주변 보기에는 칸 대신 전체 그래프의 점검으로 가는 링크
    near, _ = page(n="901")
    assert 'class="gcheck"' not in near and "check=1" in near


def test_script_urls_change_with_content(vault_dir, tmp_path):
    """새 화면이 옛 스크립트와 섞이지 않게 스크립트 주소에 내용 해시가 붙고, 그 주소로 받아진다."""
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    Accounts(s.auth_db).add_user("me", PW, "full", reviewer=True)
    me = _login(build(s, spaces=Spaces(s)).streamable_http_app(), "me")
    t = me.get("/notes/graph").text
    urls = re.findall(r'<script src="([^"]+)"', t)
    assert {u.split("?")[0] for u in urls} == {"/notes/app.js", "/notes/viewer.js"}
    assert all(re.search(r"\?v=[0-9a-f]{10}$", u) and me.get(u).status_code == 200 for u in urls)


def test_graph_tree_parents(vault_dir, tmp_path):
    """계층 정렬: 노트는 프로젝트(없으면 고객사), 프로젝트는 고객사 아래. 단계별은 노트 주변 보기에서만 고른다."""
    s = _settings(vault_dir, tmp_path, auth_mode="local")
    sp = Spaces(s)
    Accounts(s.auth_db).add_user("me", PW, "full", reviewer=True)
    _write(vault_dir, "25-customers/Z사.md", "type: customer")
    _write(vault_dir, "20-projects/Z사 이관.md", "type: project\ncustomer: '[[Z사]]'")
    _write(vault_dir, "10-notes/이관 순서.md", "type: reference\nnumber: 902\nproject: '[[Z사 이관]]'\ncustomer: '[[Z사]]'")
    _write(vault_dir, "10-notes/담당 연락.md", "type: reference\ncustomer: '[[Z사]]'")
    _write(vault_dir, "10-notes/일반 메모.md", "type: reference", "[[Z사]] 언급만")
    sp.vault(None).index.sync()
    me = _login(build(s, spaces=sp).streamable_http_app(), "me")
    t = me.get("/notes/graph").text
    ns = json.loads(re.search(r'class="gdata">(.*?)</script>', t).group(1))["nodes"]
    up = {n["t"]: ns[n["u"]]["t"] if n["u"] >= 0 else None for n in ns}
    assert up["이관 순서"] == "Z사 이관" and up["Z사 이관"] == "Z사" and up["담당 연락"] == "Z사"
    assert up["Z사"] is None and up["일반 메모"] is None  # 본문에서 말하기만 한 고객사는 소속이 아니다
    assert re.findall(r'data-lay="(\w+)"', t) == ["force", "tree"]
    assert re.findall(r'data-lay="(\w+)"', me.get("/notes/graph", params={"n": "902"}).text) == ["force", "rings", "tree"]
