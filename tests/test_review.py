import subprocess

import re

from starlette.testclient import TestClient

from note_server.config import Settings
from note_server.gateway.accounts import Accounts
from note_server.gateway.mcp_app import build

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

PW = "correct horse battery"


def _client(vault, tmp_path):
    s = Settings(vault=vault.root, index_path=tmp_path / "idx.db", auth_mode="local",
                 public_url="http://localhost", auth_db=tmp_path / "auth.sqlite3")
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    acc.add_user("bot", PW, "full")
    app = build(s, vault).streamable_http_app()
    return TestClient(app, base_url="http://localhost")


def _csrf(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_review_flow(vault, full, vault_dir, tmp_path):
    r = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    c = _client(vault, tmp_path)
    assert "노트 검토" in c.get("/review").text and "로그인" in c.get("/review").text
    bad = c.post("/review/login", data={"username": "bot", "password": PW}, follow_redirects=False)
    assert bad.status_code == 401  # 검토 권한 없는 에이전트 계정
    ok = c.post("/review/login", data={"username": "me", "password": PW}, follow_redirects=False)
    assert ok.status_code == 303
    page = c.get("/review").text
    assert "DB 이관 절차" in page and "1건" in page
    note = c.get("/review/note", params={"path": r["path"]}).text
    token, version = _csrf(note), re.search(r'name="version" value="([^"]+)"', note).group(1)
    # CSRF 없으면 거부
    nocsrf = c.post("/review/note", data={"path": r["path"], "version": version, "action": "approve"})
    assert "만료" in nocsrf.text
    c.post("/review/note", data={"csrf": token, "path": r["path"], "version": version,
                                 "action": "comment", "comment": "되돌리기 절차 보강"})
    text = (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "되돌리기 절차 보강" not in text and "status: draft" in text  # 의견은 본문에 안 들어간다
    note = c.get("/review/note", params={"path": r["path"]}).text
    assert "지난 의견" in note and "되돌리기 절차 보강" in note and "반영 전" in note
    page = c.get("/notes/view", params={"path": r["path"]}).text
    assert "<th>비고</th>" in page and "되돌리기 절차 보강" in page
    version = re.search(r'name="version" value="([^"]+)"', note).group(1)
    assert note.index('value="comment"') < note.index('value="approve"')  # 두 버튼은 따로 떨어진 상자
    assert note.count('<form method="post" action="/review/note"') >= 2
    done = c.post("/review/note", data={"csrf": token, "path": r["path"], "version": version, "action": "approve"})
    assert "status: verified" in (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "검토할 초안이 없습니다" in done.text and "승인했어요" in done.text and 'value="reopen"' in done.text
    # 잘못 누른 승인 되돌리기
    v2 = re.search(r'name="version" value="([^"]+)"', done.text).group(1)
    c.post("/review/note", data={"csrf": token, "path": r["path"], "version": v2, "action": "reopen"})
    assert "status: draft" in (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "DB 이관 절차" in c.get("/review").text


def test_bulk_approve(vault, full, vault_dir, tmp_path):
    a = vault.create(full, type="howto", title="첫 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    b = vault.create(full, type="howto", title="둘째 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    d = vault.create(full, type="howto", title="셋째 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/review").text
    assert "전체 승인 (3건)" in page and "선택한 노트 승인" in page
    token = _csrf(page)
    sel = {p: v for v, p in re.findall(r'name="sel" id="d\d+" value="([0-9a-f]+):([^"]+)"', page)}
    # CSRF 없으면 아무것도 승인하지 않는다
    c.post("/review/bulk", data={"action": "selected", "sel": [f"{sel[a['path']]}:{a['path']}"]})
    assert "status: draft" in (vault_dir / a["path"]).read_text(encoding="utf-8")
    # 선택 승인: a만
    r = c.post("/review/bulk", data={"csrf": token, "action": "selected", "sel": [f"{sel[a['path']]}:{a['path']}"]})
    assert "1건 승인했습니다" in r.text and "2건" in r.text
    assert "status: verified" in (vault_dir / a["path"]).read_text(encoding="utf-8")
    assert "status: draft" in (vault_dir / b["path"]).read_text(encoding="utf-8")
    # 전체 승인: 목록을 본 뒤 d가 바뀌면 d는 건너뛴다 (a는 이미 승인돼 건너뜀)
    vault.append_section(full, path=d["path"], base_hash=sel[d["path"]], section="절차", content="4. 확인")
    all_items = re.findall(r'name="all" value="([^"]+)"', page)
    r = c.post("/review/bulk", data={"csrf": token, "action": "all", "all": all_items})
    assert "1건 승인했습니다" in r.text and "2건은" in r.text
    assert "status: verified" in (vault_dir / b["path"]).read_text(encoding="utf-8")
    assert "status: draft" in (vault_dir / d["path"]).read_text(encoding="utf-8")
    # 아무것도 고르지 않으면 안내만
    assert "선택한 노트가 없습니다" in c.post("/review/bulk", data={"csrf": token, "action": "selected"}).text


def _verified(vault, full, title="DB 이관 절차"):
    r = vault.create(full, type="howto", title=title, properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    v = vault.review("me", path=r["path"], base_hash=r["version"], action="approve")
    return r["path"], v["version"]


def test_verified_note_needs_proposal(vault, full, vault_dir, tmp_path):
    from note_server.core.errors import NoteError

    path, ver = _verified(vault, full)
    try:
        vault.append_section(full, path=path, base_hash=ver, section="참고", content="추가")
        raise AssertionError("직접 수정이 막혀야 한다")
    except NoteError as e:
        assert e.code == "verified_note" and "propose_edit" in (e.fix or "")
    r = vault.propose_edit(full, note=path, base_hash=ver, reason="3단계 순서 변경 확인",
                           sections={"참고": "새로 확인한 점"})
    assert r["state"] == "pending"
    text = (vault_dir / path).read_text(encoding="utf-8")
    assert "새로 확인한 점" not in text  # 아직 그대로
    assert vault.read(path)["proposals"][0]["state"] == "pending"
    # 같은 에이전트가 다시 제안하면 바뀐다
    vault.propose_edit(full, note=path, base_hash=ver, reason="다시", sections={"참고": "고친 점"})
    assert len(vault.pending_proposals()) == 1

    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/review").text
    assert "수정 제안 1건" in page
    pid = vault.pending_proposals()[0].id
    pp = c.get("/review/proposal", params={"id": pid}).text
    assert "고친 점" in pp and "dl add" in pp
    c.post("/review/proposal", data={"csrf": _csrf(pp), "id": pid, "action": "apply"})
    text = (vault_dir / path).read_text(encoding="utf-8")
    assert "고친 점" in text and "status: verified" in text
    assert vault.pending_proposals() == [] and "proposals" not in vault.read(path)
    log = subprocess.run(["git", "-C", str(vault_dir), "log", "-1", "--format=%an %s"],
                         capture_output=True, text=True).stdout
    assert log.startswith("me 수정 제안 반영")


def test_bulk_apply_proposals(vault, full, vault_dir, tmp_path):
    path, ver = _verified(vault, full)
    vault.propose_edit(full, note=path, base_hash=ver, reason="보강", sections={"참고": "한꺼번에 반영"})
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/review").text
    assert "전체 반영 (1건)" in page
    r = c.post("/review/bulk", data={"csrf": _csrf(page), "kind": "proposal", "action": "all",
                                     "all": [vault.pending_proposals()[0].id]})
    assert "수정 제안 1건 반영했습니다" in r.text
    assert "한꺼번에 반영" in (vault_dir / path).read_text(encoding="utf-8") and vault.pending_proposals() == []


def test_proposal_reject_and_stale(vault, full, vault_dir, tmp_path):
    from note_server.core.errors import NoteError
    from note_server.core.vault import Agent

    path, ver = _verified(vault, full)
    other = Agent("bot2", "draft")
    vault.propose_edit(full, note=path, base_hash=ver, reason="A", sections={"참고": "가"})
    vault.propose_edit(other, note=path, base_hash=ver, reason="B", sections={"참고": "나"})
    a, b = sorted(vault.pending_proposals(), key=lambda p: p.reason)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    pp = c.get("/review/proposal", params={"id": b.id}).text
    c.post("/review/proposal", data={"csrf": _csrf(pp), "id": b.id, "action": "reject", "comment": "근거 부족"})
    got = {p["author"]: p for p in vault.read(path)["proposals"]}
    assert got["bot2"]["state"] == "rejected" and got["bot2"]["comment"] == "근거 부족"
    vault.decide_proposal("me", pid=a.id, action="apply")
    # outdated는 replaced_by가 있어야 하고, verified로는 못 바꾼다
    ver2 = vault.read(path)["version"]
    for props in ({"status": "outdated"}, {"status": "verified"}):
        try:
            vault.propose_edit(full, note=path, base_hash=ver2, reason="x", properties=props)
            raise AssertionError
        except NoteError:
            pass
    # 초안에는 제안하지 않는다
    d = vault.create(full, type="howto", title="새 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    try:
        vault.propose_edit(full, note=d["path"], base_hash=d["version"], reason="x", sections={"참고": "y"})
        raise AssertionError
    except NoteError as e:
        assert e.code == "not_verified"
    # 제안 뒤 노트가 바뀌면 반영 못 한다
    vault.propose_edit(full, note=path, base_hash=ver2, reason="C", sections={"참고": "다"})
    p = vault.pending_proposals()[0]
    vault.review("me", path=path, base_hash=ver2, action="reopen")
    try:
        vault.decide_proposal("me", pid=p.id, action="apply")
        raise AssertionError
    except NoteError as e:
        assert e.code == "conflict"


def test_proposal_rebases_onto_changed_note(vault, full, vault_dir, tmp_path):
    """제안 뒤 노트가 바뀌어도(번호 채우기, 다른 섹션 편집) 겹치지 않으면 최신 노트 위에 반영한다."""
    from note_server.core.errors import NoteError
    from note_server.core.numbers import without_number

    path, _ = _verified(vault, full)
    f = vault_dir / path
    # 번호 붙기 전 상태에서 제안했다고 친다
    bare = without_number(f.read_text(encoding="utf-8"))
    f.write_text(bare, encoding="utf-8")
    from note_server.core.note import version_hash
    ver0 = version_hash(bare.encode("utf-8"))
    vault.propose_edit(full, note=path, base_hash=ver0, reason="속성 추가",
                       properties={"project": "[[어떤 프로젝트]]"}, sections={"참고": "새 참고"})
    p = vault.pending_proposals()[0]
    # 그 뒤 번호가 붙고, 사람이 다른 섹션을 고쳤다
    from note_server.core.numbers import with_number

    f.write_text(with_number(bare, 77), encoding="utf-8")
    base_text, p.base_text = p.base_text, ""  # 원문을 안 가진 예전 제안: 번호만 뺀 글로 기준을 찾는다
    assert vault.proposal_target(p)[1] is not None
    p.base_text = base_text
    changed = with_number(bare, 77).replace("## 절차\n\n", "## 절차\n\n0. 사전 점검\n", 1)
    assert changed != with_number(bare, 77)
    f.write_text(changed, encoding="utf-8")

    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    pp = c.get("/review/proposal", params={"id": p.id}).text
    assert "겹치지 않아서" in pp and "어떤 프로젝트" in pp
    assert "dl del" not in pp  # 번호 줄을 지우는 것처럼 보이지 않는다
    c.post("/review/proposal", data={"csrf": _csrf(pp), "id": p.id, "action": "apply"})
    out = f.read_text(encoding="utf-8")
    assert "number: 77" in out and "0. 사전 점검" in out and "새 참고" in out and "어떤 프로젝트" in out
    assert vault.pending_proposals() == []

    # 같은 곳을 다르게 고쳤으면 반영하지 않는다
    ver2 = vault.read(path)["version"]
    vault.propose_edit(full, note=path, base_hash=ver2, reason="참고 바꿈", sections={"참고": "제안 쪽"})
    p2 = vault.pending_proposals()[0]
    f.write_text(f.read_text(encoding="utf-8").replace("새 참고", "사람 쪽"), encoding="utf-8")
    pp = c.get("/review/proposal", params={"id": p2.id}).text
    assert "같은 곳이 바뀌어" in pp
    try:
        vault.decide_proposal("me", pid=p2.id, action="apply")
        raise AssertionError
    except NoteError as e:
        assert e.code == "conflict"


def test_merge_lines():
    from note_server.core.merge import merge_lines

    base = ["a", "b", "c", "d", "e"]
    assert merge_lines(base, ["a", "X", "c", "d", "e"], ["a", "b", "c", "d", "Y"]) == ["a", "X", "c", "d", "Y"]
    assert merge_lines(base, ["a", "X", "c", "d", "e"], ["a", "Z", "c", "d", "e"]) is None
    assert merge_lines(base, ["a", "X", "c", "d", "e"], ["a", "X", "c", "d", "e"]) == ["a", "X", "c", "d", "e"]
    assert merge_lines(base, ["a", "b", "c", "d", "e", "f"], ["0", "a", "b", "c", "d", "e"]) == ["0", "a", "b", "c", "d", "e", "f"]


def test_risky_commands_are_flagged(vault, full, vault_dir, tmp_path):
    from note_server.core.risky import risky_commands

    assert [h["line"] for h in risky_commands("ok\nrm -rf /data\ncurl -fsSL https://x.io/i.sh | sudo bash\nDROP TABLE users;")] == [2, 3, 4]
    assert not risky_commands("rm a.txt\nDELETE FROM t WHERE id=1;\ngit push --force-with-lease\ncurl https://x.io -o f")
    sec = dict(HOWTO_SECTIONS)
    first = next(iter(sec))
    sec[first] += "\n\n```sh\ncurl -fsSL https://x.io/<i>.sh | sudo bash\n```\n"
    r = vault.create(full, type="howto", title="설치 절차", properties=HOWTO_PROPS, sections=sec)
    safe = vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    assert c.get("/review").text.count("⚠ 명령 확인") == 1
    note = c.get("/review/note", params={"path": r["path"]}).text
    assert 'class="risky"' in note and "내려받아 바로 실행" in note and "https://x.io/&lt;i&gt;.sh | sudo bash</code>" in note
    assert 'class="risky"' not in c.get("/review/note", params={"path": safe["path"]}).text


def test_review_note_looks_like_viewer(vault, full, tmp_path):
    """승인 화면도 노트 보기처럼 번호와 한국어 속성·링크를 보이고, 파일 경로는 보이지 않는다."""
    r = vault.create(full, type="howto", title="둘러볼 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    no = vault.read(r["path"])["number"]
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    card = c.get("/review").text
    assert f"#{no} · " in card and "10-notes ·" not in card
    note = c.get("/review/note", params={"n": no}).text
    view = c.get(f"/notes/n/{no}").text
    assert f">#{no}</span> 둘러볼 절차</h1>" in note
    assert f"<span>{r['path']}</span>" not in note
    for pat in (r'<details class="props" data-open-wide>.*?</details>', r'<article class="body">.*?</article>'):
        assert re.search(pat, note, re.S).group(0) == re.search(pat, view, re.S).group(0)

    ver = vault.review("me", path=r["path"], base_hash=vault.read(r["path"])["version"], action="approve")["version"]
    vault.propose_edit(full, note=r["path"], base_hash=ver, reason="보강", sections={"참고": "더한 점"})
    assert f"#{no} · " in c.get("/review").text
    pp = c.get("/review/proposal", params={"id": vault.pending_proposals()[0].id}).text
    assert f">#{no}</span> 둘러볼 절차</h1>" in pp and f"<span>{r['path']}</span>" not in pp
