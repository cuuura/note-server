"""이미 노트에 들어간 비밀값을 찾아 가리고, '비밀 아님'으로 되돌리기(2026-12-26)."""

import re

from note_server.masking.llm import LocalChecker

from .test_intake import _app
from .test_migrate import FakeOllama
from .test_workshop import NOTE, _client

TABLE = "| ID  | 총무과9 |\n| --- | --- |\n| PW  | Abcd!234 |"


def _put(vault, rel, body, **props):
    p = vault.root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    head = "".join(f"{k}: {v}\n" for k, v in {"type": "reference", "status": "verified", **props}.items())
    p.write_text(f"---\n{head}---\n\n{body}\n", encoding="utf-8")
    vault.index.update(rel)
    return p


def _on(app):
    return [r for r in app.sweep.records() if r["state"] == "on"]


def test_hides_and_undo(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    p = _put(vault, "10-notes/원격 PC.md", f"접속은 아래 표.\n\n{TABLE}\n\n다시 총무과9 로 들어간다.", number=901,
             summary="총무과9 계정으로 접속")
    before = p.read_text(encoding="utf-8")
    assert app.sweep.run(ai=False) == 2
    text = p.read_text(encoding="utf-8")
    assert "총무과9" not in text and "Abcd!234" not in text
    assert "[[미분류|🔒계정 1]]" in text and "[[미분류|🔒비밀번호 1]]" in text and "summary: 🔒계정 1 계정으로 접속" in text
    assert app.private.find("총무과9") == "미분류"
    # 다시 돌려도 그대로다
    assert app.sweep.run(ai=False) == 0 and p.read_text(encoding="utf-8") == text
    # 화면에는 값이 없고, 되돌리면 글자가 돌아온다
    c = _client(app)
    page = c.get("/collect/swept").text
    assert "원격 PC" in page and "총무과9" not in page and "Abcd!234" not in page
    csrf = re.search(r'data-csrf="([^"]+)"', page).group(1)
    rid = next(r["id"] for r in _on(app) if r["kind"] == "account")
    assert c.post("/collect/swept", data={"csrf": "x", "id": rid}).status_code == 403
    r = c.post("/collect/swept", data={"csrf": csrf, "id": rid})
    assert r.status_code == 200 and "되돌렸어요" in r.text and "계정 1" not in r.text
    text = p.read_text(encoding="utf-8")
    assert "총무과9 계정으로 접속" in text and "| ID  | 총무과9 |" in text and "Abcd!234" not in text
    assert app.private.find("총무과9") is None and "총무과9" not in str([r for r in app.sweep.view() if r["state"] == "on"])
    assert app.sweep.run(ai=False) == 0  # 다시 가리지 않는다
    rid = _on(app)[0]["id"]
    assert c.post("/collect/swept", data={"csrf": csrf, "id": rid}).status_code == 200
    assert p.read_text(encoding="utf-8").split("---\n", 2)[2] == before.split("---\n", 2)[2]


def test_leaves_ordinary_text(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    body = ("담당 홍길동 010-1234-5678, hong@example.com\n\nJDK 1.8.0.202 설치, 계정 OTP 연동, 사용자 ID 컬럼\n\n"
            "```js\nconst password = getPassword();\nlogin(user=name, token=req.body.token)\n```\n\n"
            "시각 1766726659000 기록, [[A사 WAS 1 접속정보|<IP-1>]] 참고\n\n경로 /webadmin/login")
    p = _put(vault, "10-notes/보통 글.md", body)
    before = p.read_bytes()
    assert app.sweep.run(ai=False) == 0 and p.read_bytes() == before


def test_id_and_pw_lines(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    p = _put(vault, "10-notes/줄.md", "- ID: svnuser\n- PW: Abcd!234\n\nID/PW: ftpuser / Efgh!567")
    assert app.sweep.run(ai=False) == 4
    assert not any(v in p.read_text(encoding="utf-8") for v in ("svnuser", "ftpuser", "Abcd!234", "Efgh!567"))


def test_known_value_goes_to_its_note(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    p = _put(vault, "10-notes/WAS.md", "서버는 10.20.3.15 이고 http://10.20.3.15:8080 로 연다.")
    assert app.sweep.run(ai=False) == 1
    assert p.read_text(encoding="utf-8").count(f"[[{NOTE}|🔒IP 1]]") == 2


def test_skips_unchecked_inbox_then_catches(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    p = _put(vault, "00-inbox/자료.md", TABLE, type="inbox", status="check")
    assert app.sweep.run(ai=False) == 0
    p.write_text(p.read_text(encoding="utf-8").replace("status: check", "status: new"), encoding="utf-8")
    assert app.sweep.run(ai=False) == 2


def test_ai_finds_sorts_and_gives_back(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    p = _put(vault, "10-notes/메모.md", f"{TABLE}\n\n접속은 blue-tiger-77 로 하고 제품은 Toad99 를 쓴다.")
    assert app.sweep.run(ai=False) == 2
    fake = FakeOllama({"blue-tiger-77": "password", "Toad99": "password"}, notes={"password": "원격 PC", "account": "원격 PC"},
                      drop={"Toad99"})
    app.checker = LocalChecker("http://127.0.0.1:1", "m", opener=fake)
    assert app.sweep.run() == 2
    text = p.read_text(encoding="utf-8")
    # 미분류에 있던 값도 PC가 켜지면 맞는 노트로 간다
    assert "미분류" not in text and "blue-tiger-77" not in text and "[[원격 PC|🔒계정 1]]" in text
    # 재검사가 비밀이 아니라고 뺀 값은 스스로 돌아온다
    app.flow.recheck()
    app.sweep.run()
    text = p.read_text(encoding="utf-8")
    assert "제품은 Toad99 를 쓴다" in text and "blue-tiger-77" not in text
    seen = len(fake.seen)
    app.sweep.run()
    assert len(fake.seen) == seen  # 바뀌지 않은 노트는 AI에게 다시 묻지 않는다


def test_recheck_cannot_drop_clear_position(vault, tmp_path):
    """표의 ID·PW 칸처럼 자리가 분명한 값은 AI 재검사가 빼지 못한다. 사람은 '비밀 아님'으로 뺄 수 있다."""
    app, _ = _app(vault, tmp_path)
    user = "행정실7"
    table = f"| ID | {user} |\n| --- | --- |\n| PW | Zx9!kfield |"
    p = _put(vault, "10-notes/표.md", table)
    app.checker = LocalChecker("http://127.0.0.1:1", "m", opener=FakeOllama(drop={user, "행정실8"}))
    assert app.sweep.run(ai=False) == 2
    app.flow.recheck()
    app.sweep.run(ai=False)
    assert user not in p.read_text(encoding="utf-8") and user not in app.private.excluded()
    # 수집으로 들어온 값도 같다
    app.process("me", table.replace(user, "행정실8"), "", [])
    app.flow.recheck()
    assert app.private.find("행정실8") and "행정실8" not in app.private.excluded()
    rid = next(r["id"] for r in app.sweep.records() if r["value"] == user)
    app.sweep.not_secret("me", rid)
    assert user in p.read_text(encoding="utf-8")


def test_follows_renames_and_alert(vault, tmp_path):
    from note_server.push import PushStore

    app, s = _app(vault, tmp_path)
    p = _put(vault, "10-notes/옛 이름.md", TABLE, number=902)
    app.sweep.run(ai=False)
    a = PushStore(s.push_path).alerts(app.space)
    assert len(a) == 1 and "2개" in a[0]["title"] and a[0]["url"] == "/alerts#masked"
    q = p.with_name("새 이름.md")
    p.rename(q)
    vault.index.update("10-notes/옛 이름.md")
    vault.index.update("10-notes/새 이름.md")
    for r in _on(app):
        app.sweep.not_secret("me", r["id"])
    assert TABLE in q.read_text(encoding="utf-8")


def test_undo_needs_secret_auth(vault, tmp_path):
    app, _ = _app(vault, tmp_path)
    _put(vault, "10-notes/표.md", TABLE)
    app.sweep.run(ai=False)
    c = _client(app)
    csrf = re.search(r'data-csrf="([^"]+)"', c.get("/collect/swept").text).group(1)
    app.accounts.set_secret_lock("me", {"password"})
    r = c.post("/collect/swept", data={"csrf": csrf, "id": _on(app)[0]["id"]})
    assert r.status_code == 423 and r.json()["unlock"]


def test_page_tells_what_was_hidden(vault, tmp_path):
    """알림 화면: 나온 줄과 이름은 보이고 값은 '값 보기'를 눌러야 온다. 되돌린 값은 접어서 보인다."""
    from note_server.push import PushStore

    app, s = _app(vault, tmp_path)
    _put(vault, "10-notes/원격 PC.md", f"## 원격 PC1\n\n{TABLE}\n\n총무과9 로 접속", number=903)
    assert app.sweep.run(ai=False) == 2
    assert PushStore(s.push_path).alerts(app.space)[0]["body"] == "원격 PC: 계정 1개, 비밀번호 1개"
    c = _client(app)
    page = c.get("/collect/swept").text
    assert "원격 PC1 › ID | <mark>계정 1</mark>" in page and "PW | <mark>비밀번호 1</mark>" in page and "이 노트에 2곳" in page
    assert "총무과9" not in page and "Abcd!234" not in page
    csrf = re.search(r'data-csrf="([^"]+)"', page).group(1)
    ids = {r["kind"]: r["id"] for r in _on(app)}
    show = {"csrf": csrf, "id": ids["password"], "op": "show"}
    assert c.post("/collect/swept", data={**show, "csrf": "x"}).status_code == 403
    r = c.post("/collect/swept", data=show)
    assert r.json() == {"value": "Abcd!234"} and r.headers["cache-control"] == "no-store"
    page = c.post("/collect/swept", data={"csrf": csrf, "id": ids["account"]}).text
    assert "되돌린 값 1개" in page and "<code>총무과9</code>" in page and "Abcd!234" not in page
    assert c.post("/collect/swept", data={**show, "id": ids["account"]}).status_code == 400
    # 비밀 노트 인증을 켠 사람은 인증해야 값을 본다
    app.accounts.set_secret_lock("me", {"password"})
    r = c.post("/collect/swept", data=show)
    assert r.status_code == 423 and "Abcd!234" not in r.text
