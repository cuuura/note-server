"""로컬 AI가 비밀값이라고 한 값을 옆 글자로 확인하고, 모르는 값은 사람이 정한다(2026-12-31)."""

import re

import pytest

from note_server.masking.ground import fit_label, fit_note, judge, proven, trim
from note_server.masking.llm import LocalChecker

from .test_intake import _app
from .test_migrate import FakeOllama
from .test_sweep import _on, _put
from .test_workshop import _client

PORTS = "#### 개발 DB\n```text\n34567\n```\n\n| IP | 10.7.7.7 |\n| --- | --- |\n| Port | 34567 |"


def _ai(app, **kw):
    fake = FakeOllama(**kw)
    app.checker = LocalChecker("http://127.0.0.1:1", "m", opener=fake)
    return fake


@pytest.mark.parametrize("text, value, kind, want", [
    (PORTS, "34567", "id", "drop"),
    ("| 대상 | IP | 포트 |\n| --- | --- | ---: |\n| 개발 DB | [[C대 서버|<IP-1>]] | 34567 |", "34567", "account", "drop"),
    ("접속 <IP-1>:8443 으로", "8443", "password", "drop"),
    ("https://dev.example.com:8443/a", "8443", "id", "drop"),
    ("계정 admin 포트 34567", "34567", "account", "drop"),
    ("전체 34567건 처리", "34567", "id", "drop"),
    ("사번: 2019034", "2019034", "id", "ok:id"),
    ("DB 계정: 21001", "21001", "account", "ok:account"),
    ("암호는 34567 포트는 34567", "34567", "id", "ok:password"),
    ("사번: 1234567 (포트 아님)", "1234567", "account", "ok:id"),
    ("담당 코드 778812", "778812", "id", "ask"),
    ("778812 로 들어간다", "778812", "password", "ask"),
    ("접속은 blue-tiger-77 로", "blue-tiger-77", "password", "ok:password"),
    ("원격은 hakadm 으로", "hakadm", "account", "ok:account"),
])
def test_judge(text, value, kind, want):
    got, why = judge(text, value, kind)
    assert (f"{got}:{why}" if got == "ok" else got) == want


def test_small_checks():
    assert trim("10.7.7.7:443", "ip") == "10.7.7.7"
    text = "## 개발\n\n담당 코드 778812"
    assert proven(text, "778812", "담당 코드") and not proven(text, "778812", "사번") and not proven(text, "778812", "778812")
    assert fit_label("DB 관리자 계정", "other") == "" and fit_label("DB 관리자 계정", "account") == "DB 관리자 계정"
    assert fit_note("C대 DB 관리자 계정", "id") == "C대 DB" and fit_note("C대 vpn 계정정보", "password") == "C대 vpn 계정정보"


def test_port_is_left_alone(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    _ai(app, answers={"34567": "id", "10.7.7.7:34567": "ip"}, notes={"id": "C대 DB 관리자 계정"})
    p = _put(vault, "10-notes/포트.md", PORTS + "\n\n접속 10.7.7.7:34567")
    app.sweep.run()
    text = p.read_text(encoding="utf-8")
    assert "| Port | 34567 |" in text and "]]:34567" in text and "10.7.7.7" not in text
    r = app.process("me", PORTS, "", [])
    assert "| Port | 34567 |" in (vault.root / r["path"]).read_text(encoding="utf-8")
    assert app.private.find("34567") is None and app.private.asks() == []


def test_second_question_decides(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    _ai(app, answers={"778812": "id", "990011": "id", "445566": "id"}, notes={"id": "D사 출입"},
        tell={"778812": ("id", "담당 코드", "담당자 번호"), "990011": ("none", "접수", ""), "445566": ("id", "사번", "")})
    p = _put(vault, "10-notes/코드.md", "D사 담당 코드 778812\n\n접수 990011\n\n기타 445566")
    app.sweep.run()
    text = p.read_text(encoding="utf-8")
    assert "[[D사 출입|🔒고유식별정보 1]]" in text and "접수 990011" in text
    assert "기타 🔒확인 필요 1" in text  # 근거라고 댄 글자가 글에 없다
    assert [r["value"] for r in app.private.asks()] == ["445566"] and app.private.find("445566") is None


def test_ask_then_save_from_screen(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    fake = _ai(app, answers={"445566": "id"}, notes={"other": "D사 출입"})
    p = _put(vault, "10-notes/하나.md", "D사 기타 445566", summary="기타 445566 확인")
    other = _put(vault, "10-notes/둘.md", "여기는 445566 을 AI가 못 봤다")
    fake.answers = {}
    app.sweep.run()
    fake.answers = {"445566": "id"}
    p.write_text(p.read_text(encoding="utf-8") + "\n끝\n", encoding="utf-8")
    app.sweep.run()
    assert "445566" in other.read_text(encoding="utf-8") and "445566" not in p.read_text(encoding="utf-8")
    r = app.process("me", "D사 기타 445566 이다", "", [])
    inbox = vault.root / r["path"]
    assert "기타 <OTHER-1> 이다" in inbox.read_text(encoding="utf-8")
    assert len(app.private.asks()) == 1 and app._tell_asks() == 1 and app._tell_asks() == 0
    seen = len(fake.seen)
    app.flow.tidy()
    app.flow.recheck()
    app.sweep.run()
    assert not [x for x in fake.seen[seen:] if "값: 445566" in x]  # 같은 값을 다시 묻지 않는다
    c = _client(app)
    page = c.get("/collect/secret").text
    assert 'id="ws-check"' in page and 'value="D사 출입"' in page and "기타 <mark>445566</mark>" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    rid = app.private.asks()[0]["id"]
    base = {"csrf": csrf, "op": "confirm", "id": rid, "kind": "other", "into": "+new", "new": "D사 출입"}
    r = c.post("/collect/secret/action", data={**base, "label": "번호 445566"}, headers={"X-Part": "1"})
    assert r.status_code == 400 and "값을 넣을 수 없어요" in r.json()["error"]
    r = c.post("/collect/secret/action", data={**base, "label": "출입 코드"}, headers={"X-Part": "1"})
    assert r.json() == {"ok": True, "left": 0, "note": "D사 출입", "url": r.json()["url"]}
    assert "- 출입 코드: `445566` · " in (app.private.root / "D사 출입.md").read_text(encoding="utf-8")
    text = p.read_text(encoding="utf-8")
    assert "기타 [[D사 출입|🔒기타 1]]" in text and "summary: 기타 🔒기타 1 확인" in text and "확인 필요" not in text
    assert "[[D사 출입|<OTHER-1>]]" in inbox.read_text(encoding="utf-8")
    app.sweep.run()
    assert "445566" not in other.read_text(encoding="utf-8")
    assert app.private.exclude("445566", "AI", "t") is False  # 잠겼다
    # 이름만 바꾸기
    ver = app.private.version("D사 출입")
    r = c.post("/collect/secret/save", headers={"X-CSRF": csrf}, json={"title": "D사 출입", "version": ver, "body": None,
               "values": [["other", "445566"]], "new": [], "labels": [["445566", "정문 코드"]]})
    assert r.status_code == 200
    body = (app.private.root / "D사 출입.md").read_text(encoding="utf-8")
    assert "- 정문 코드: `445566` · " in body and "출입 코드:" not in body


def test_ask_not_secret(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    _ai(app, answers={"445566": "id"})
    p = _put(vault, "10-notes/하나.md", "기타 445566")
    r = app.process("me", "기타 445566 이다", "", [])
    app.sweep.run()
    c = _client(app)
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/collect/secret").text).group(1)
    got = c.post("/collect/secret/action", data={"csrf": csrf, "op": "plain", "id": app.private.asks()[0]["id"]}, headers={"X-Part": "1"})
    assert got.json()["left"] == 0
    assert "기타 445566" in p.read_text(encoding="utf-8")
    assert "기타 445566 이다" in (vault.root / r["path"]).read_text(encoding="utf-8")
    app.sweep.run()
    assert not _on(app) and app.private.asks() == []


def test_old_mistakes_are_cleaned(vault, tmp_path):
    """전에 잘못 등록된 포트는 빠지고, 근거 없는 값은 확인 목록에 오르고, 뺀 값의 옛 기록 줄은 없어진다."""
    app, _ = _app(vault, tmp_path)
    memo = PORTS + "\n\n담당 코드 778812\n\n사번: 2019034"
    r = app.process("me", memo, "", [])
    src, rel = f"[[{r['title']}]]", vault.root / r["path"]
    app.private.add([("C대 DB 관리자 계정", "id", v, "DB 관리자 계정") for v in ("34567", "778812", "2019034")], src, "2026-12-31 13:13")
    rel.write_text(re.sub(r"(?m)^status: .*$", "status: done", rel.read_text(encoding="utf-8")), encoding="utf-8")
    app.sweep.run(ai=False)
    assert "34567" not in rel.read_text(encoding="utf-8")
    note = app.private.root / "C대 DB 관리자 계정.md"
    note.write_text(note.read_text(encoding="utf-8") + "- DB 비번: `동일합니다.` · 2026-12-24 13:19 · [[x]]\n"
                    "- 사전에서 뺌: `동일합니다.` · 2026-12-24 13:48 · 비밀번호가 아니라 설명 문장\n", encoding="utf-8")
    app.flow.tidy()
    app.sweep.run(ai=False)
    text, body = rel.read_text(encoding="utf-8"), note.read_text(encoding="utf-8")
    assert "| Port | 34567 |" in text and "```text\n34567\n```" in text and "778812" not in text and "2019034" not in text
    assert "사전에서 뺌: `34567`" in body and "계정: `34567`" not in body and "DB 비번" not in body and "뺌: `동일합니다.`" in body
    assert [(a["value"], a["home"]) for a in app.private.asks()] == [("778812", "C대 DB 관리자 계정")]
    assert app._tell_asks() == 1  # 로컬 AI가 없으면 바로 사람에게
    # PC가 켜지면 한 번 다시 묻고, 근거가 맞으면 사람에게 묻지 않는다
    _ai(app, tell={"778812": ("id", "담당 코드", "담당자 번호")})
    app.flow.recheck()
    assert app.private.asks() == [] and "- 담당자 번호: `778812`" in note.read_text(encoding="utf-8")
    assert app.private.find("778812") and not app.private.locked()


def test_locked_value_is_not_regraded(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    r = app.process("me", PORTS, "", [])
    app.private.add([("C대 DB", "id", "34567", "포트")], f"[[{r['title']}]]", "2026-12-31 13:13")
    app.private.lock_values(["34567"])
    app.flow.tidy()
    assert app.private.find("34567") == "C대 DB" and app.private.asks() == []
