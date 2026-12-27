"""비밀 작업실: 사람이 비밀 노트를 고치기(값 표·본문·옛 값 유지·버전·이름 바꾸기·합치기·지우기)."""

import json
import re

from starlette.testclient import TestClient

from .test_intake import PW, _app

NOTE = "A사 WAS 1 접속정보"


def _client(app, user="me"):
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": user, "password": PW})
    return c


def _edit(c, title=NOTE):
    page = c.get("/collect/secret/edit", params={"t": title})
    assert page.status_code == 200, page.text
    ver = re.search(r'data-version="([^"]+)"', page.text).group(1)
    csrf = re.search(r'data-csrf="([^"]+)"', page.text).group(1)
    return page, ver, csrf


def _save(c, csrf, **payload):
    return c.post("/collect/secret/save", content=json.dumps(payload), headers={"X-CSRF": csrf,
                                                                             "Content-Type": "application/json"})


def test_only_reviewer_can_open(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    app.accounts.add_user("chatgpt", PW, "draft")
    c = _client(app, "chatgpt")
    assert "비밀 노트 이름" not in c.get("/collect/secret").text  # 로그인 화면
    assert c.post("/collect/secret/save", content="{}").status_code == 401
    anon = TestClient(app.app(), base_url="http://localhost")
    assert NOTE not in anon.get("/collect/secret").text


def test_edit_values_keeps_old_and_masks(vault, vault_dir, tmp_path):
    app, s = _app(vault, tmp_path)
    c = _client(app)
    lst = c.get("/collect/secret")
    assert NOTE in lst.text and lst.headers["cache-control"] == "no-store"
    assert "<b>비밀 작업실</b>" in lst.text and "<b>새로 넣기</b>" not in lst.text  # 휴대폰 위쪽 제목
    assert "<b>새로 넣기</b>" in c.get("/collect").text
    page, ver, csrf = _edit(c)
    assert 'type="password" value="10.20.3.15"' in page.text  # 값은 기본으로 가림
    # 비밀번호 추가, 계정 바꿈(appadmin -> appadmin2)
    r = _save(c, csrf, title=NOTE, version=ver, body=None,
              values=[["ip", "10.20.3.15"], ["account", "appadmin2"], ["password", "N3w!pass"]],
              new=[["password", "N3w!pass", "관리자 비밀번호"], ["account", "appadmin2", "관리 계정"]])
    assert r.status_code == 200 and r.json()["ok"], r.text
    text = (tmp_path / "private" / f"{NOTE}.md").read_text(encoding="utf-8")
    assert "old_account:\n- appadmin" in text and "password:\n- N3w!pass" in text
    assert "- 관리자 비밀번호: `N3w!pass`" in text and "비밀 작업실(me)" in text and "메모" in text
    # 옛 값도 새 값도 수집하면 가려진다
    res = app.process("me", "appadmin 이랑 appadmin2, 비번 N3w!pass 로 접속", "", [])
    inbox = (vault_dir / res["path"]).read_text(encoding="utf-8")
    assert f"[[{NOTE}|<ACCOUNT-1>]]" in inbox and f"[[{NOTE}|<ACCOUNT-2>]]" in inbox and "N3w!pass" not in inbox
    # 창구용 해시에도 옛 값이 있다
    from note_server.masking.mask import value_hash
    hashes = s.secret_hashes.read_text().split()
    assert value_hash("appadmin") in hashes and value_hash("N3w!pass") in hashes
    # 변경 기록에는 값이 없다
    log = (tmp_path / "private" / ".changes.jsonl").read_text(encoding="utf-8")
    assert "편집" in log and "N3w!pass" not in log and "appadmin" not in log
    # 같은 버전으로 다시 저장하면 충돌
    r2 = _save(c, csrf, title=NOTE, version=ver, body="x", values=[["ip", "10.20.3.15"]])
    assert r2.status_code == 409


def test_body_edit_version_restore(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    _, ver, csrf = _edit(c)
    assert _save(c, csrf, title=NOTE, version=ver, body="새 본문", values=None).json()["ok"]
    p = tmp_path / "private" / f"{NOTE}.md"
    assert "새 본문" in p.read_text(encoding="utf-8") and "appadmin" in p.read_text(encoding="utf-8")
    page, ver2, csrf = _edit(c)
    stamp = re.search(r'name="stamp" value="([^"]+)"', page.text).group(1)
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "restore", "t": NOTE, "version": ver2,
                                               "stamp": stamp}, follow_redirects=False)
    assert r.status_code == 303 and "ok=restored" in r.headers["location"]
    assert "메모" in p.read_text(encoding="utf-8")


def test_new_rename_relinks_vault_and_merge_delete(vault, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    res = app.process("me", "10.20.3.15 접속 확인", "", [])
    inbox = vault_dir / res["path"]
    assert f"[[{NOTE}|<IP-1>]]" in inbox.read_text(encoding="utf-8")
    _, ver, csrf = _edit(c)
    # 값이 든 이름은 거부
    bad = c.post("/collect/secret/action", data={"csrf": csrf, "op": "rename", "t": NOTE, "version": ver,
                                                 "new": "WAS 10.20.3.15"})
    assert "쓸 수 없어요" in bad.text
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "rename", "t": NOTE, "version": ver,
                                               "new": "A사 운영 WAS"}, follow_redirects=False)
    assert r.status_code == 303
    t = inbox.read_text(encoding="utf-8")
    assert "[[A사 운영 WAS|<IP-1>]]" in t and NOTE not in t
    # 새 노트 만들고 합치기
    r = c.post("/collect/secret/new", data={"csrf": csrf, "title": "A사 WAS 2", "kind": "secret"},
               follow_redirects=False)
    assert r.status_code == 303
    _, v2, _ = _edit(c, "A사 WAS 2")
    assert _save(c, csrf, title="A사 WAS 2", version=v2, body=None, values=[["ip", "10.20.3.16"]],
                 new=[["ip", "10.20.3.16", "WAS 2 IP"]]).json()["ok"]
    _, v2, _ = _edit(c, "A사 WAS 2")
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "merge", "t": "A사 WAS 2", "version": v2,
                                               "into": "A사 운영 WAS"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    merged = (tmp_path / "private" / "A사 운영 WAS.md").read_text(encoding="utf-8")
    assert "10.20.3.16" in merged and "10.20.3.15" in merged
    assert not (tmp_path / "private" / "A사 WAS 2.md").exists()
    # 값이 있는 노트는 못 지우고, 빈 노트는 지운다
    _, v, _ = _edit(c, "A사 운영 WAS")
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "delete", "t": "A사 운영 WAS", "version": v})
    assert "지울 수 없어요" in r.text
    c.post("/collect/secret/new", data={"csrf": csrf, "title": "빈 노트", "kind": "secret"})
    _, v, _ = _edit(c, "빈 노트")
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "delete", "t": "빈 노트", "version": v},
               follow_redirects=False)
    assert r.status_code == 303 and not (tmp_path / "private" / "빈 노트.md").exists()


def test_rename_sent_twice_opens_renamed_note(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    _, ver, csrf = _edit(c)
    act = lambda **d: c.post("/collect/secret/action", data={"csrf": csrf, "t": NOTE, "version": ver, **d},  # noqa: E731
                             follow_redirects=False)
    first = act(op="rename", new="A사 운영 WAS")
    again = act(op="rename", new="A사 운영 WAS")
    assert first.status_code == again.status_code == 303
    assert first.headers["location"] == again.headers["location"]
    assert "이름을 바꿨어요" in c.get(again.headers["location"]).text
    # 옛 화면에서 다른 작업을 누르면 하지 않고 지금 노트로 보낸다
    r = act(op="rename", new="다른 이름")
    assert r.headers["location"].endswith("ok=stale") and app.private.exists("A사 운영 WAS")
    # 옛 주소는 여러 번 바뀐 뒤에도 지금 노트를 연다
    _, v2, _ = _edit(c, "A사 운영 WAS")
    c.post("/collect/secret/action", data={"csrf": csrf, "op": "rename", "t": "A사 운영 WAS", "version": v2,
                                           "new": "A사 새 WAS"}, follow_redirects=False)
    page = c.get("/collect/secret/edit", params={"t": NOTE})
    assert page.status_code == 200 and 'data-title="A사 새 WAS"' in page.text
    # 이름을 처음으로 되돌려도 돈다
    _, v3, _ = _edit(c, "A사 새 WAS")
    c.post("/collect/secret/action", data={"csrf": csrf, "op": "rename", "t": "A사 새 WAS", "version": v3,
                                           "new": NOTE}, follow_redirects=False)
    assert app.private.moved_to("A사 운영 WAS") == NOTE and _edit(c)[0].status_code == 200
    # 처음부터 없던 이름은 목록으로 가는 링크만
    assert c.get("/collect/secret/edit", params={"t": "없는 노트"}).status_code == 404
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "rename", "t": "없는 노트", "version": "x", "new": "새것"})
    assert r.status_code == 400 and 'href="/collect/secret">← 비밀 작업실' in r.text


def test_merge_and_rename_fix_every_link_form(vault, full, vault_dir, tmp_path):
    from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

    app, _ = _app(vault, tmp_path)
    c = _client(app)
    app.private.create("me", "A사 새 접속")
    forms = [f"[[{NOTE}|🔒IP]]", f"[[{NOTE}\\|🔒IP]]", f"[[80-private/{NOTE}|x]]", f"[[{NOTE.lower()}]]", f"[[{NOTE}.md]]"]
    secs = {**HOWTO_SECTIONS, "절차": "| 대상 | IP |\n| --- | --- |\n| WAS | " + forms[1] + " |\n\n" + "\n".join(forms)}
    path = vault.create(full, type="howto", title="접속 절차", properties=HOWTO_PROPS, sections=secs)["path"]
    note = vault_dir / path
    bare = vault_dir / "10-notes" / "서버.md"
    bare.write_text(f"---\ntype: entity\ncredentials: {NOTE}\n---\n\n본문\n", encoding="utf-8")
    _, ver, csrf = _edit(c)
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "merge", "t": NOTE, "version": ver,
                                               "into": "A사 새 접속"}, follow_redirects=False)
    assert r.status_code == 303 and "ok=merged" in r.headers["location"]
    t = note.read_text(encoding="utf-8")
    assert NOTE.lower() not in t.lower() and t.count("[[A사 새 접속") == 6 and "[[A사 새 접속\\|🔒IP]]" in t
    assert "credentials: 'A사 새 접속'" in bare.read_text(encoding="utf-8")
    # 이미 끊어진 링크: 합친 뒤에 옛 이름으로 저장된 글도 정기 정리가 되살린다
    note.write_text(t.replace("[[A사 새 접속|x]]", f"[[{NOTE}|x]]") + "\n덧붙임\n", encoding="utf-8")
    assert app.flow.relink_moved() == 1 and NOTE not in note.read_text(encoding="utf-8")
    assert app.flow.relink_moved() == 0


def test_relink_continues_after_one_note_fails(vault, vault_dir, tmp_path, monkeypatch):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    (vault_dir / "10-notes").mkdir(exist_ok=True)
    for n in ("가", "나"):
        (vault_dir / "10-notes" / f"{n}.md").write_text(f"[[{NOTE}|🔒IP]]\n", encoding="utf-8")
    real, failed = vault.system_write, []

    def flaky(rel, *a, **k):
        if not failed and rel.startswith("10-notes/"):
            failed.append(rel)
            raise OSError("git 잠금")
        return real(rel, *a, **k)

    monkeypatch.setattr(vault, "system_write", flaky)
    _, ver, csrf = _edit(c)
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "rename", "t": NOTE, "version": ver,
                                               "new": "A사 운영 WAS"}, follow_redirects=False)
    assert r.status_code == 303 and failed
    assert sorted("[[A사 운영 WAS|" in (vault_dir / "10-notes" / f"{n}.md").read_text(encoding="utf-8")
                  for n in ("가", "나")) == [False, True]
    assert app.flow.relink_moved() == 1  # 실패한 노트는 다음 정리 때


def test_rename_keeps_pending_proposal_applicable(vault, full, vault_dir, tmp_path):
    from note_server.core.vault import Agent

    from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

    app, _ = _app(vault, tmp_path)
    c = _client(app)
    secs = {**HOWTO_SECTIONS, "절차": f"[[{NOTE}|🔒IP]]로 접속"}
    path = vault.create(full, type="howto", title="접속 절차", properties=HOWTO_PROPS, sections=secs)["path"]
    vault.review("me", path=path, base_hash=vault.read(path)["version"], action="approve")
    vault.propose_edit(Agent("ai", "draft"), note=path, base_hash=vault.read(path)["version"], reason="추가",
                       sections={"참고": f"[[{NOTE}|🔒계정]]"})
    _, ver, csrf = _edit(c)
    c.post("/collect/secret/action", data={"csrf": csrf, "op": "rename", "t": NOTE, "version": ver,
                                           "new": "A사 운영 WAS"}, follow_redirects=False)
    p = vault.pending_proposals()[0]
    assert NOTE not in p.text and vault.proposal_target(p)[1] is not None
    vault.decide_proposal("me", pid=p.id, action="apply")
    t = (vault_dir / path).read_text(encoding="utf-8")
    assert NOTE not in t and "[[A사 운영 WAS|🔒계정]]" in t


def test_logic_old_body_still_masked(vault, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    old = "SELECT secret_col FROM login_user WHERE pw = custom_hash(:pw)"
    app.private.add_logic("A사 로그인 로직", old, "test", "2026-12-20")
    _, ver, csrf = _edit(c, "A사 로그인 로직")
    assert _save(c, csrf, title="A사 로그인 로직", version=ver,
                 body="SELECT new_col FROM login_user2 WHERE pw = custom_hash2(:pw)").json()["ok"]
    res = app.process("me", "예전 쿼리:\n" + old + "\n끝", "", [])
    text = (vault_dir / res["path"]).read_text(encoding="utf-8")
    assert "secret_col" not in text and "A사 로그인 로직" in text


def test_saved_note_links_known_values_only(vault, full, vault_dir, tmp_path):
    from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

    _app(vault, tmp_path)
    vault.private_root = tmp_path / "private"
    vault.reject_sensitive = False  # 운영 기본값(받기)
    secs = {**HOWTO_SECTIONS, "절차": "appadmin 계정으로 10.20.3.15 에 접속, 새 서버 10.9.9.9 도 확인"}
    r = vault.create(full, type="howto", title="접속 절차", properties=HOWTO_PROPS, sections=secs)
    text = (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert f"[[{NOTE}|🔒계정]]" in text and f"[[{NOTE}|🔒IP]]" in text
    assert "appadmin" not in text and "10.20.3.15" not in text
    assert "10.9.9.9" in text  # 사전에 없는 새 값은 그대로
    assert vault.read(r["path"])["version"] == r["version"]  # 돌려준 버전이 실제 파일과 같다


def test_lock_declassify_unexclude(vault, tmp_path):
    from note_server.masking.llm import LocalChecker

    from .test_migrate import FakeOllama

    app, _ = _app(vault, tmp_path)
    c = _client(app)
    _, ver, csrf = _edit(c)
    # 사람이 작업실에서 저장 -> 잠금. AI가 appadmin을 비밀 아님이라 해도 빠지지 않는다
    assert _save(c, csrf, title=NOTE, version=ver, body=None,
                 values=[["ip", "10.20.3.15"], ["account", "appadmin"]]).json()["ok"]
    app.checker = LocalChecker("http://pc:11434", "m", opener=FakeOllama(drop={"appadmin"}))
    app.flow.recheck()
    assert "appadmin" in (tmp_path / "private" / f"{NOTE}.md").read_text(encoding="utf-8").split("---")[1]
    # 사람이 비밀 해제: 이유 없으면 거부, 있으면 제외 목록으로
    _, ver, csrf = _edit(c)
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "declassify", "t": NOTE, "version": ver,
                                               "value": "appadmin", "reason": ""})
    assert "이유" in r.text
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "declassify", "t": NOTE, "version": ver,
                                               "value": "appadmin", "reason": "제품 기본 계정명이라 가릴 필요 없음"},
               follow_redirects=False)
    assert r.status_code == 303
    assert "appadmin" in app.private.excluded()
    assert "account" not in (tmp_path / "private" / f"{NOTE}.md").read_text(encoding="utf-8").split("---")[1]
    log = (tmp_path / "private" / ".changes.jsonl").read_text(encoding="utf-8")
    assert "비밀 해제" in log and "appadmin" not in log
    # 목록에서 다시 비밀로
    lst = c.get("/collect/secret").text
    assert "비밀 아님으로 뺀 값" in lst
    r = c.post("/collect/secret/action", data={"csrf": csrf, "op": "unexclude", "t": "제외 목록", "value": "appadmin",
                                               "kind": "account", "into": NOTE}, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert "appadmin" not in app.private.excluded()
    assert "appadmin" in (tmp_path / "private" / f"{NOTE}.md").read_text(encoding="utf-8").split("---")[1]


def test_llm_url_must_be_private():
    import pytest

    from note_server.masking.llm import LocalChecker, check_local_url

    check_local_url("http://192.168.0.20:11434")
    check_local_url("http://127.0.0.1:11434")
    for bad in ("http://8.8.8.8:11434", "https://1.1.1.1/v1", "ftp://192.168.0.2"):
        with pytest.raises(ValueError):
            check_local_url(bad)
    with pytest.raises(ValueError):
        LocalChecker("http://8.8.8.8:11434", "m")


class _EditAI:
    """편집 지시에 정해진 편집 목록을 주는 가짜 로컬 모델."""

    def __init__(self, items, down=False):
        self.items, self.down, self.seen = items, down, []

    def __call__(self, req, timeout=None):
        from .test_migrate import _Resp

        if self.down:
            raise OSError("connection refused")
        body = json.loads(req.data)
        self.seen.append(body["messages"][0]["content"])
        return _Resp({"message": {"content": json.dumps({"items": self.items})}})


def test_apply_edits_unit():
    from note_server.intake.workshop import apply_edits

    r = apply_edits("a\nb\nc", [("password", "old1"), ("ip", "10.0.0.1")], [
        {"op": "replace", "line": 2, "text": "B"}, {"op": "delete", "line": 3}, {"op": "insert_after", "line": 0,
                                                                              "text": "top"},
        {"op": "add_value", "kind": "password", "value": "new1", "label": "새 비번"},
        {"op": "remove_value", "value": "old1"}, {"op": "replace", "line": 99, "text": "x"},
        {"op": "note", "text": "비번 교체"}])
    assert r["body"] == "top\na\nB" and r["summary"] == "비번 교체" and r["skipped"] == 1 and r["gone"] == 1
    assert ("password", "new1") in r["values"] and ("password", "old1") not in r["values"]
    assert r["new"] == [("password", "new1", "새 비번")]


def test_ai_edit_proposal_then_apply(vault, tmp_path):
    from note_server.masking.llm import LocalChecker

    app, _ = _app(vault, tmp_path)
    fake = _EditAI([{"op": "add_value", "kind": "password", "value": "Zz9!new", "label": "WAS 관리자 비밀번호"},
                    {"op": "insert_after", "line": 1, "text": "- 비밀번호 교체 2026-12-20"},
                    {"op": "note", "text": "비밀번호를 추가했어요"}])
    app.checker = LocalChecker("http://pc:11434", "m", opener=fake)
    c = _client(app)
    page, ver, csrf = _edit(c)
    assert "로컬 AI에게 시키기" in page.text
    p = tmp_path / "private" / f"{NOTE}.md"
    before = p.read_text(encoding="utf-8")
    r = c.post("/collect/secret/ai", content=json.dumps({"title": NOTE, "version": ver,
                                                        "instruction": "관리자 비밀번호 Zz9!new 추가해 줘"}),
               headers={"X-CSRF": csrf, "Content-Type": "application/json"})
    d = r.json()
    assert r.status_code == 200 and d["changed"] and d["summary"] == "비밀번호를 추가했어요", d
    assert "비밀번호 교체" in d["diff"] and ["password", "Zz9!new"] in d["values"]
    assert p.read_text(encoding="utf-8") == before  # 제안만, 아직 저장 안 함
    assert "10.20.3.15" in fake.seen[0]  # 값은 로컬 AI에만 간다
    # 반영 = 제안 그대로 저장
    r = _save(c, csrf, title=NOTE, version=ver, body=d["body"], values=d["values"], new=d["added"], via="ai")
    assert r.json()["ok"] and "ok=ai" in r.json()["url"]
    text = p.read_text(encoding="utf-8")
    assert "Zz9!new" in text and "- 비밀번호 교체 2026-12-20" in text
    log = (tmp_path / "private" / ".changes.jsonl").read_text(encoding="utf-8")
    assert "로컬 AI 제안 반영" in log and "Zz9!new" not in log


def test_ai_edit_down_or_missing(vault, tmp_path):
    from note_server.masking.llm import LocalChecker

    app, _ = _app(vault, tmp_path)
    c = _client(app)
    page, ver, csrf = _edit(c)
    assert "로컬 AI에게 시키기" not in page.text  # 로컬 AI가 없으면 칸도 없다

    def ask():
        return c.post("/collect/secret/ai", content=json.dumps({"title": NOTE, "version": ver, "instruction": "정리"}),
                      headers={"X-CSRF": csrf, "Content-Type": "application/json"})

    assert ask().status_code == 503
    app.checker = LocalChecker("http://pc:11434", "m", opener=_EditAI([], down=True))
    r = ask()
    assert r.status_code == 503 and "바깥 AI로는 보내지 않았어요" in r.json()["error"]


class _AskAI:
    """노트 고르기·답하기에 정해진 답을 주는 가짜 로컬 모델."""

    def __init__(self, answer, notes=(), pick=()):
        self.answer, self.notes, self.pick, self.seen = answer, list(notes), list(pick), []

    def __call__(self, req, timeout=None):
        from .test_migrate import _Resp

        body = json.loads(req.data)
        text = body["messages"][0]["content"]
        self.seen.append(text)
        if "note" in body["format"]["properties"]["items"]["items"]["properties"]:
            items = [{"note": n} for n in self.pick]
        else:
            items = [{"answer": self.answer, "notes": self.notes}]
        return _Resp({"message": {"content": json.dumps({"items": items})}})


def _ask(c, csrf, q):
    return c.post("/collect/secret/ask", content=json.dumps({"question": q}),
                  headers={"X-CSRF": csrf, "Content-Type": "application/json"})


def test_ask_answers_from_notes_and_flags_made_up(vault, tmp_path):
    from note_server.masking.llm import LocalChecker

    app, _ = _app(vault, tmp_path)
    app.private.create("me", "B사 VPN")
    p = tmp_path / "private" / "B사 VPN.md"
    p.write_text("---\ntype: secret\naccount: [vpnuser7]\n---\n- VPN 계정: `vpnuser7`\n", encoding="utf-8")
    fake = _AskAI("B사 VPN 계정은 vpnuser7 이고 비밀번호는 `Made!Up9` 이에요.", notes=["B사 VPN"])
    app.checker = LocalChecker("http://pc:11434", "m", opener=fake)
    c = _client(app)
    page = c.get("/collect/secret").text
    assert "로컬 AI에게 묻기" in page
    csrf = re.search(r'id="ws-ask" data-csrf="([^"]+)"', page).group(1)
    r = _ask(c, csrf, "B사 VPN 계정 뭐였지?")
    d = r.json()
    assert r.status_code == 200 and d["ok"], d
    assert "vpnuser7" in d["values"] and "Made!Up9" in d["bad"] and "vpnuser7" not in d["bad"] and d["warn"]
    assert d["notes"] == [{"title": "B사 VPN", "url": "/collect/secret/edit?t=B%EC%82%AC%20VPN"}]
    # 낱말로 노트를 바로 골랐다: 이름 고르기 없이 답하기 한 번, 다른 노트 값은 안 보냄
    assert len(fake.seen) == 1 and "vpnuser7" in fake.seen[0] and "10.20.3.15" not in fake.seen[0]
    # 질문·답은 기록하지 않는다
    log = tmp_path / "private" / ".changes.jsonl"
    assert "vpnuser7" not in (log.read_text(encoding="utf-8") if log.exists() else "")


def test_ask_picks_by_name_when_no_word_match(vault, tmp_path):
    from note_server.masking.llm import LocalChecker

    app, _ = _app(vault, tmp_path)
    fake = _AskAI("10.20.3.15 이에요", notes=[NOTE], pick=[NOTE, "없는 노트"])
    app.checker = LocalChecker("http://pc:11434", "m", opener=fake)
    c = _client(app)
    csrf = re.search(r'id="ws-ask" data-csrf="([^"]+)"', c.get("/collect/secret").text).group(1)
    d = _ask(c, csrf, "운영 서버 주소?").json()
    assert d["ok"] and d["bad"] == [] and "10.20.3.15" in d["values"]
    # 첫 호출(노트 고르기)에는 값이 없고 이름만 간다
    assert "고르는" in fake.seen[0] and "10.20.3.15" not in fake.seen[0] and NOTE in fake.seen[0]
    assert "10.20.3.15" in fake.seen[1]


def test_ask_without_local_ai(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    page = c.get("/collect/secret").text
    assert "로컬 AI에게 묻기" not in page
    _, _, csrf = _edit(c)
    assert _ask(c, csrf, "계정?").status_code == 503


def test_links_follow_values_moved_before_empty_note_is_deleted(vault, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    (vault_dir / "10-notes").mkdir(exist_ok=True)
    note = vault_dir / "10-notes" / "가.md"
    note.write_text(f"[[{NOTE}|🔒IP]]\n", encoding="utf-8")
    act = lambda **d: c.post("/collect/secret/action", data={"t": NOTE, **d}, follow_redirects=False)  # noqa: E731
    for v in ("10.20.3.15", "appadmin"):
        _, ver, csrf = _edit(c)
        assert act(csrf=csrf, version=ver, op="move", value=v, into="A사 새 접속").status_code == 303
    _, ver, csrf = _edit(c)
    assert act(csrf=csrf, version=ver, op="delete").status_code == 303
    assert "[[A사 새 접속|🔒IP]]" in note.read_text(encoding="utf-8")


def _excluded(app, *values):
    for v in values:
        app.private.exclude(v, "일반 단어", "2026-12-26 14:00")


def _act(c, csrf, op, value, **kw):
    return c.post("/collect/secret/action", data={"csrf": csrf, "op": op, "t": "제외 목록", "value": value, **kw},
                  follow_redirects=False)


def test_ignore_excluded_value(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    _, _, csrf = _edit(c)
    _excluded(app, "portal1", "행정실7")
    assert 'id="ws-left">2<' in c.get("/collect/secret").text
    r = _act(c, csrf, "ignore", "portal1")
    assert r.status_code == 303 and "ignored=1" in r.headers["location"]
    page = c.get("/collect/secret").text
    assert 'id="ws-left">1<' in page and 'id="ws-seen-n">1<' in page
    assert "portal1" in app.private.excluded()  # 계속 가리지 않는다
    assert "portal1" not in (tmp_path / "private" / ".changes.jsonl").read_text(encoding="utf-8")
    # AI가 다른 값을 더 빼도 무시한 표시는 남고, 다시 비밀로 돌리면 사라진다
    _excluded(app, "another9")
    assert "portal1" in app.private.reviewed_values()
    assert _act(c, csrf, "unexclude", "portal1", kind="account", into=NOTE).status_code == 303
    assert app.private.reviewed_values() == set()
    assert _act(c, csrf, "ignore", "없는 값").status_code == 400


def test_unexclude_into_new_note(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    _, _, csrf = _edit(c)
    _excluded(app, "행정실7")
    # 이름이 비었거나 값이 들었거나 이미 있으면 거부하고, 값은 제외 목록에 그대로 둔다
    for bad in ("", "행정실7 PC", NOTE):
        assert _act(c, csrf, "unexclude", "행정실7", kind="account", into="+new", new=bad).status_code == 400
        assert "행정실7" in app.private.excluded()
    assert _act(c, csrf, "unexclude", "행정실7", kind="account", into="미분류").status_code == 400
    r = _act(c, csrf, "unexclude", "행정실7", kind="account", into="+new", new="A사 원격 PC")
    assert r.status_code == 303, r.text
    assert app.private.find("행정실7") == "A사 원격 PC" and "행정실7" not in app.private.excluded()


def test_unexclude_hides_value_already_in_notes(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    _, _, csrf = _edit(c)
    p = vault.root / "00-inbox" / "a.md"
    p.parent.mkdir(exist_ok=True)
    p.write_text("---\ntype: inbox\nstatus: done\n---\n\n| ID | 행정실7 |\n| --- | --- |\n| PW | x |\n", encoding="utf-8")
    _excluded(app, "행정실7")
    assert app.sweep.run(ai=False) == 0 and "행정실7" in p.read_text(encoding="utf-8")
    assert _act(c, csrf, "unexclude", "행정실7", kind="account", into=NOTE).status_code == 303
    assert app.sweep.run(ai=False) == 1 and f"[[{NOTE}|🔒계정 1]]" in p.read_text(encoding="utf-8")


def test_excluded_buttons_answer_in_place(vault, tmp_path):
    """스크립트가 보내면(X-Part) 화면을 옮기지 않고 남은 수를 돌려준다."""
    app, _ = _app(vault, tmp_path)
    c = _client(app)
    _, _, csrf = _edit(c)
    _excluded(app, "portal1", "행정실7", "another9")

    def act(op, value, token=csrf, **kw):
        return c.post("/collect/secret/action", headers={"X-Part": "1"},
                      data={"csrf": token, "op": op, "t": "제외 목록", "value": value, **kw})

    assert act("ignore", "portal1").json() == {"ok": True, "left": 2, "seen": 1, "note": "", "url": ""}
    d = act("unexclude", "행정실7", kind="account", into="+new", new="A사 원격 PC").json()
    assert (d["left"], d["seen"], d["note"]) == (1, 1, "A사 원격 PC") and d["url"]
    r = act("ignore", "행정실7")  # 두 번 눌렀을 때
    assert r.status_code == 400 and r.json()["gone"]
    assert act("ignore", "another9", token="x").status_code == 403
