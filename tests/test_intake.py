import re
import shutil

from starlette.testclient import TestClient

from note_server.config import Settings
from note_server.core.errors import Problems
from note_server.gateway.accounts import Accounts
from note_server.intake.app import IntakeApp
from note_server.masking.mask import Masker, Secret, link

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

PW = "correct horse battery"


def test_mask_dictionary_and_formats():
    secrets = [Secret("10.20.3.15", "ip", "A사 WAS 1 접속정보"), Secret("appadmin", "account", "A사 WAS 1 접속정보")]
    text = ("10.20.3.15 에 appadmin 으로 접속. 10.9.9.9 도 봄. password=Abc123! 메일 a@b.co 다시 10.9.9.9 "
            "호스트 was1.internal 경로 /u01/app")
    m = Masker(secrets)
    t = link(m.mask(text), {**m.notes(), "IP-2": "새 노트", "PASSWORD-1": "새 노트", "ID-1": "새 노트"})
    assert "[[A사 WAS 1 접속정보|<IP-1>]]" in t and "[[A사 WAS 1 접속정보|<ACCOUNT-1>]]" in t
    assert t.count("[[새 노트|<IP-2>]]") == 2  # 같은 값은 같은 번호
    assert "Abc123" not in t and "[[새 노트|<PASSWORD-1>]]" in t and "[[새 노트|<ID-1>]]" in t
    assert "was1.internal" in t and "/u01/app" in t  # 서버명·경로는 가리지 않는다
    assert m.new_values() == {"IP-2": ("ip", "10.9.9.9"), "PASSWORD-1": ("password", "Abc123!"),
                              "ID-1": ("id", "a@b.co")}


def _app(vault, tmp_path):
    s = Settings(vault=vault.root, index_path=tmp_path / "idx.db", public_url="http://localhost",
                 auth_db=tmp_path / "auth.sqlite3", raw_dir=tmp_path / "raw", private_dir=tmp_path / "private",
                 secret_hashes=tmp_path / "hashes.txt")
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "A사 WAS 1 접속정보.md").write_text("---\nip: [10.20.3.15]\naccount: [appadmin]\n---\n메모\n",
                                                            encoding="utf-8")
    acc = Accounts(s.auth_db)
    acc.add_user("me", PW, "full", reviewer=True)
    return IntakeApp(s, vault, acc), s


def test_collect_flow_and_gateway_rejects_secret(vault, full, vault_dir, tmp_path):
    app, s = _app(vault, tmp_path)
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": "me", "password": PW})
    page = c.get("/collect").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/collect", data={"csrf": token, "memo": "A사 이관 중 오류, 장애 노트로", "project": "A사 차세대 시스템 구축"},
               files=[("files", ("app.log", b"connect 10.20.3.15 as appadmin\nnew host 10.1.1.1\npassword: s3cret\n")),
                      ("files", ("shot.png", b"\x89PNG\x00\x00"))])
    assert "넣었습니다" in r.text
    inbox = list((vault_dir / "00-inbox").glob("*.md"))
    assert len(inbox) == 1
    text = inbox[0].read_text(encoding="utf-8")
    assert "10.20.3.15" not in text and "appadmin" not in text and "s3cret" not in text and "10.1.1.1" not in text
    assert "[[A사 WAS 1 접속정보|<IP-1>]]" in text and "shot.png" in text and "project: '[[A사 차세대 시스템 구축]]'" in text
    raws = list((tmp_path / "raw").rglob("app.log"))
    assert raws and b"s3cret" in raws[0].read_bytes()  # 원본은 raw에만
    # AI가 없으면 새 값은 비밀번호까지 값으로 '미분류'에 적고, 수집함에는 링크로 들어간다
    unsorted = (tmp_path / "private" / "미분류.md").read_text(encoding="utf-8")
    assert "10.1.1.1" in unsorted and "s3cret" in unsorted and "[[" + inbox[0].stem + "]]" in unsorted
    assert "[[미분류|<IP-2>]]" in text and "[[미분류|<PASSWORD-1>]]" in text
    assert "## 가린 값" in text and "- [[미분류]]:" in text
    assert not (tmp_path / "private" / "등록 대기.md").exists()
    # 창구: 해시 목록에 있는 값을 쓰면 거부
    vault.secret_hashes_path = s.secret_hashes
    secs = {**HOWTO_SECTIONS, "절차": "appadmin 계정으로 접속"}
    try:
        vault.create(full, type="howto", title="접속 절차", properties=HOWTO_PROPS, sections=secs)
        raise AssertionError("저장되면 안 됨")
    except Problems as p:
        assert "known_secret" in [e.code for e in p.items]


def test_source_link_marks_inbox_done(vault, full, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    res = app.process("me", "오류 정리, 장애 노트로", "", [])
    title = res["title"]
    props = {**HOWTO_PROPS, "source": f"[[{title}]]"}
    r = vault.create(full, type="howto", title="오류 정리 절차", properties=props, sections=HOWTO_SECTIONS)
    assert r["filled_by_server"]["inbox_done"] == [res["path"]]
    t = (vault_dir / res["path"]).read_text(encoding="utf-8")
    assert "status: done" in t and "[[오류 정리 절차]]" in t
    found = vault.search("", type="inbox", status="new")
    assert found["count"] == 0


def test_collect_shares_login_and_layout(vault, full, vault_dir, tmp_path):
    """수집 로그인은 노트 보기와 같은 세션 쿠키를 쓰고, 화면 틀(위 메뉴·아래 탭)도 같다."""
    app, s = _app(vault, tmp_path)
    c = TestClient(app.app(), base_url="http://localhost")
    assert "새로 넣기(수집) · 로그인이 필요해요" in c.get("/collect").text
    r = c.post("/collect/login", data={"username": "me", "password": PW}, follow_redirects=False)
    assert "note_review=" in r.headers["set-cookie"] and "Path=/" in r.headers["set-cookie"]
    page = c.get("/collect").text
    assert 'class="newbtn on"' in page and 'class="tabs"' in page and 'href="/review"' in page
    # 창구에서 로그인한 세션 쿠키만 있어도 열린다
    sid = app.accounts.new_session("me")
    c2 = TestClient(app.app(), base_url="http://localhost", cookies={"note_review": sid})
    assert 'name="memo"' in c2.get("/collect").text


def test_unclosed_code_block_does_not_swallow_legend(vault, full, vault_dir, tmp_path):
    """메모 끝의 코드 블록이 안 닫혀 있어도 '가린 값' 목록은 코드 밖에 붙는다."""
    from markdown_it import MarkdownIt

    app, _ = _app(vault, tmp_path)
    memo = "점검 명령어 정리\n\n## 6. 월간점검 명령어\n\n- \n```\nssh admin@10.20.3.15\nls -al /was_src\n"
    res = app.process("me", memo, "", [])
    text = (vault_dir / res["path"]).read_text(encoding="utf-8")
    assert "10.20.3.15" not in text and "## 가린 값" in text
    heads = [t for t in MarkdownIt("commonmark").parse(text.split("\n---\n", 1)[1]) if t.type == "inline"]
    assert any(t.content == "가린 값" for t in heads)


def test_logic_split_keeps_text_and_cuts_code(vault, full, vault_dir, tmp_path):
    """자동 판단으로 핵심 로직이 나오면 코드만 비밀 노트로 떼고 설명 글은 수집함 노트로 남긴다."""
    app, _ = _app(vault, tmp_path)
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": "me", "password": PW})
    token = re.search(r'name="csrf" value="([^"]+)"', c.get("/collect/form").text).group(1)
    app.checker = _Judge()
    memo = ("A사 정산 오류 해결 과정\n원인은 반올림 순서였고 아래처럼 고쳤다.\n\n"
            "select round(amt * qty, 0) as total\n  from 정산_내역 s\n where s.cust_id = :id\n   and s.st = 'Y';\n\n"
            "```java\nif (calc.verify(total)) {\n  return settle(total);\n}\n```\n재기동 후 정상 확인")
    r = c.post("/collect", headers={"Accept": "application/json"}, data={"csrf": token, "memo": memo})
    j = r.json()
    assert j["ok"] and j["kind"] == "note" and j["logic"] == "A사 정산 로직"
    t = next((vault_dir / "00-inbox").glob("*.md")).read_text(encoding="utf-8")
    assert "반올림 순서" in t and "재기동 후 정상 확인" in t
    assert "round(amt" not in t and "calc.verify" not in t and "[[A사 정산 로직" in t
    logic = next((tmp_path / "private").rglob("A사 정산 로직.md")).read_text(encoding="utf-8")
    assert "round(amt * qty, 0)" in logic and "calc.verify(total)" in logic and "반올림 순서" not in logic


def test_split_old_logic_notes(vault, full, vault_dir, tmp_path):
    """예전에 통째로 핵심 로직이 된 수집물: 코드만 남기고 글은 수집함으로, 코드 없는 건 통째로 수집함으로(한 번만)."""
    app, _ = _app(vault, tmp_path)
    mixed = "A사 정산 오류 해결 과정\n반올림 순서가 원인\n\nselect round(amt * qty, 0)\n  from 정산_내역\n where id = :id;"
    app.private.add_logic("A사 정산 로직", mixed, "me 수집 20261216-1", "2026-12-16 10:00")
    app.private.add_logic("핵심 로직 2026-12-16 1100", "WAS 재기동 순서 메모, 특이사항 없음", "me 수집 20261216-2",
                          "2026-12-16 11:00")
    app.private.add_logic("B사 인증", "select a from b where c = :c;", "me 수집 20261216-3", "2026-12-16 12:00")
    app.private.add_logic("직접 적은 로직", "핵심 로직: 직접 적은 로직\n단계 1 다음 단계 2", "me 수집 20261216-4",
                          "2026-12-16 13:00")
    assert app.split_old_logic() == {"split": 1, "moved": 1}
    notes = [p.read_text(encoding="utf-8") for p in (vault_dir / "00-inbox").glob("*.md")]
    assert len(notes) == 2
    a = next(t for t in notes if "반올림" in t)
    assert "round(amt" not in a and "[[A사 정산 로직" in a
    assert any("WAS 재기동 순서" in t for t in notes)
    priv = tmp_path / "private"
    left = next(priv.rglob("A사 정산 로직.md")).read_text(encoding="utf-8")
    assert "round(amt * qty, 0)" in left and "반올림" not in left
    assert not list(priv.rglob("핵심 로직 2026-12-16 1100.md"))
    assert list(priv.rglob("B사 인증.md")) and list(priv.rglob("직접 적은 로직.md"))
    assert app.split_old_logic() == {}


def test_code_segments():
    from note_server.masking.mask import code_segments

    assert code_segments("정산 금액 = 단가 * 수량 (10.20.3.15 기준)") == []
    assert code_segments("```\nssh admin@10.20.3.15\nls -al /was_src\n```") == []
    assert code_segments("- 목록\n# 제목\n그냥 글입니다.") == []
    segs = code_segments("설명\nSELECT a\n  FROM b\n WHERE c = 1\n끝")
    assert segs == ["SELECT a\n  FROM b\n WHERE c = 1"]


def test_close_fences():
    from note_server.core.note import close_fences

    assert close_fences("a\n```\nls\n") == "a\n```\nls\n```\n"
    assert close_fences("a\n```\nls\n```\n") == "a\n```\nls\n```\n"
    assert close_fences("- ```bash\n  ls") == "- ```bash\n  ls\n  ```"
    assert close_fences("> ```\n> ls\n") == "> ```\n> ls\n> ```\n"
    assert close_fences("a\n````\nls\n```\n") == "a\n````\nls\n```\n````\n"
    assert close_fences("x `y` z") == "x `y` z"


class _Judge:
    """로컬 AI 흉내: '정산'이 있으면 핵심 로직."""

    def __init__(self):
        self.seen = []

    def judge_logic(self, text):
        self.seen.append(text)
        return ("정산" in text, "A사 정산 로직")

    def find(self, text, allow, **kw):
        return {}

    def classify(self, text, items, notes, owners=()):
        return {}


def test_collect_popup_form_auto_kind_and_json(vault, full, vault_dir, tmp_path):
    """팝업용 입력 칸, 종류 자동 판단(지시의 '핵심 로직' → 로컬 AI 판단 → 일반 자료), 팝업 응답(JSON)."""
    app, _ = _app(vault, tmp_path)
    c = TestClient(app.app(), base_url="http://localhost")
    assert TestClient(app.app(), base_url="http://localhost").get("/collect/form").status_code == 401
    c.post("/collect/login", data={"username": "me", "password": PW})
    part = c.get("/collect/form").text
    assert part.startswith("<form") and "data-popup" in part and 'value="auto" checked' in part
    assert '<details class="adv">' in part and 'name="logic_title"' in part.split('<details class="adv">')[1]
    token = re.search(r'name="csrf" value="([^"]+)"', part).group(1)
    js = {"Accept": "application/json"}
    # 지시에 '핵심 로직'이 있으면 AI 없이도 핵심 로직으로, 이름은 '핵심 로직: 이름'에서
    r = c.post("/collect", headers=js, data={"csrf": token, "memo": "핵심 로직: B사 인증 순서\nstep1 -> step2"})
    assert r.json()["ok"] and r.json()["kind"] == "logic" and r.json()["title"] == "B사 인증 순서"
    assert not list((vault_dir / "00-inbox").glob("*.md"))
    # AI가 없으면 일반 자료(수집함)
    r = c.post("/collect", headers=js, data={"csrf": token, "memo": "WAS 재기동 기록"})
    assert r.json()["kind"] == "note" and r.json()["href"].startswith("/notes/n/")
    # AI가 핵심 로직이라고 해도 코드가 없으면 일반 자료로. 가린 사본만 AI에게
    judge = _Judge()
    app.checker = judge
    r = c.post("/collect", headers=js, data={"csrf": token, "memo": "정산 금액 = 단가 * 수량 (10.20.3.15 기준)"})
    assert r.json()["kind"] == "note" and "logic" not in r.json()
    assert judge.seen and "10.20.3.15" not in judge.seen[-1]
    # 코드만 있으면 통째로 핵심 로직
    r = c.post("/collect", headers=js, data={"csrf": token, "memo": "```sql\nselect amt * qty from 정산 where id = :id;\n```"})
    assert r.json()["kind"] == "logic" and r.json()["title"] == "A사 정산 로직"
    assert (tmp_path / "private" / "A사 정산 로직.md").exists() or any((tmp_path / "private").rglob("A사 정산 로직.md"))
    # 고급에서 고르면 AI에 묻지 않는다
    n = len(judge.seen)
    r = c.post("/collect", headers=js, data={"csrf": token, "kind": "note", "memo": "정산 회의 메모"})
    assert r.json()["kind"] == "note" and len(judge.seen) == n
    # 오류도 JSON
    r = c.post("/collect", headers=js, data={"csrf": token, "memo": " "})
    assert r.status_code == 400 and not r.json()["ok"]
    r = c.post("/collect", headers=js, data={"csrf": "x", "memo": "a"})
    assert r.status_code == 400


class _Recheck(_Judge):
    """켜진 로컬 AI 흉내: 규칙이 못 찾는 사내 계정명을 찾는다."""

    def ping(self):
        return True

    def find(self, text, allow, **kw):
        return {"Kestrel": "key"} if "Kestrel" in text else {}


def test_recheck_inbox_with_local_ai(vault, full, vault_dir, tmp_path):
    """AI가 꺼진 채 들어간 수집물을 원본부터 다시 검사: 같은 경로·번호, 놓친 값을 가리고, 처리 상태는 그대로."""
    app, _ = _app(vault, tmp_path)
    memo = "배치 점검 메모\n배치 작업 코드명은 Kestrel 이고 매일 02시에 돈다."
    res = app.process("me", memo, "", [])
    rel = res["path"]
    before = vault.read(rel)
    assert "Kestrel" in before["body"] and before["properties"]["ai_check"] == "off"
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": "me", "password": PW})
    page = c.get("/collect/recheck", params={"path": rel}).text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    off = c.post("/collect/recheck", data={"csrf": token, "path": rel})
    assert "로컬 AI가 설정되어 있지 않습니다" in off.text
    app.checker = _Recheck()
    r = c.post("/collect/recheck", data={"csrf": token, "path": rel}, follow_redirects=False)
    assert r.status_code == 303
    after = vault.read(rel)
    assert after["path"] == rel and after["number"] == before["number"]
    assert "Kestrel" not in after["body"] and "<KEY-" in after["body"]
    p = after["properties"]
    assert p["ai_check"] == "ok" and p["status"] == "check" and p["created"] == before["properties"]["created"]
    assert p.get("ai_rechecked")
    assert len(list((vault_dir / "00-inbox").glob("*.md"))) == 1


def test_recheck_moves_whole_logic_to_private(vault, full, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    res = app.process("me", "핵심 로직: B사 정산 규칙\n금액에 수량을 곱하고 마지막에 반올림한다", "", [])
    app.checker = _Recheck()
    out = app.recheck_inbox("me", res["path"])
    assert out["kind"] == "logic" and out["title"] == "B사 정산 규칙"
    assert not (vault_dir / res["path"]).exists() and vault.trash()[0]["path"] == res["path"]
    assert "반올림" in next((tmp_path / "private").rglob("B사 정산 규칙.md")).read_text(encoding="utf-8")


def test_recheck_failed_runs_when_ai_is_back(vault, full, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    res = app.process("me", "배치 작업 코드명은 Kestrel 이다", "", [])
    t = (vault_dir / res["path"]).read_text(encoding="utf-8").replace("ai_check: 'off'", "ai_check: failed")
    t = t.replace("ai_check: off", "ai_check: failed").replace("status: check", "status: new")  # 확인을 마친 것
    (vault_dir / res["path"]).write_text(t, encoding="utf-8")
    assert app.recheck_failed() == 0  # AI 없음
    app.checker = _Recheck()
    assert app.recheck_failed() == 1
    after = vault.read(res["path"])
    assert after["properties"]["ai_check"] == "ok" and "Kestrel" not in after["body"]
    assert app.recheck_failed() == 0


def test_read_text_encodings_and_binary():
    from note_server.core.textfile import read_text

    t = "화자 1 (00:01)\n다음 주 화요일에 점검 갈게요.\n"
    for enc in ("utf-8", "utf-8-sig", "cp949", "utf-16", "utf-16-le", "utf-16-be"):
        assert read_text(t.encode(enc)) == t, enc
    assert read_text(b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00") is None
    assert read_text(b"\x89PNG\x00\x00") is None


def test_collect_recording_with_utf16_script(vault, full, vault_dir, tmp_path, monkeypatch):
    """갤럭시 녹음 앱: 녹음(m4a)과 UTF-16 스크립트. 스크립트는 가려서 읽고, 녹음은 원본만 둔다."""
    from note_server.intake import app as intake

    app, _ = _app(vault, tmp_path)
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": "me", "password": PW})
    token = re.search(r'name="csrf" value="([^"]+)"', c.get("/collect").text).group(1)
    audio = b"\x00\x00\x00\x1cftypM4A " + b"\x00" * (6 * 1024 * 1024)  # 5MB를 넘는 녹음
    script = "화자 1\n서버는 10.20.3.15 이고 다음 주에 점검 갈게요.\n".encode("utf-16")
    r = c.post("/collect", data={"csrf": token, "memo": ""},
               files=[("files", ("통화.m4a", audio)), ("files", ("통화.txt", script))])
    assert "넣었습니다" in r.text
    text = next((vault_dir / "00-inbox").glob("*.md")).read_text(encoding="utf-8")
    assert "점검 갈게요" in text and "10.20.3.15" not in text and "녹음 받아쓰기가 꺼져" in text
    assert next((tmp_path / "raw").rglob("통화.m4a")).stat().st_size == len(audio)
    r = c.post("/collect", data={"csrf": token, "memo": ""}, files=[("files", ("큰.log", b"a" * (6 * 1024 * 1024)))])
    assert "5MB를 넘습니다" in r.text
    monkeypatch.setattr(intake, "MAX_AUDIO", 1024 * 1024)
    r = c.post("/collect", data={"csrf": token, "memo": ""}, files=[("files", ("통화.m4a", audio))])
    assert "1MB를 넘습니다" in r.text


def test_share_received_by_server(vault, full, vault_dir, tmp_path):
    """삼성 인터넷: 서버가 바로 받아 담아 두고, '넣기'를 눌러야 들어간다."""
    app, _ = _app(vault, tmp_path)
    c = TestClient(app.app(), base_url="http://localhost", follow_redirects=False)
    two = [("files", ("통화 녹음", b"\x00" * 6_000_000, "audio/mp4")), ("files", ("통화.txt", "안녕하세요".encode("utf-16"), "text/plain"))]
    r = c.post("/collect/share", files=two)  # 모르는 기기
    assert r.headers["location"] == "/collect?share=login" and not (app.raw / ".share").exists()
    c.post("/collect/login", data={"username": "me", "password": "correct horse battery"})
    assert c.post("/collect/share", files=two, headers={"Sec-Fetch-Site": "cross-site"}).headers["location"].endswith("login")
    assert not (app.raw / ".share").exists()
    c.cookies.delete("note_review")  # 로그인은 풀렸지만 전에 로그인한 기기
    assert c.post("/collect/share", files=two, data={"title": "김부장 통화"}).headers["location"] == "/collect"
    assert "통화 녹음" not in c.get("/collect").text
    c.post("/collect/login", data={"username": "me", "password": "correct horse battery"})
    page = c.get("/collect").text
    assert "통화 녹음.m4a" in page and "통화.txt" in page and ">김부장 통화</textarea>" in page
    ids = re.findall(r'name="held" value="([0-9a-f]+)"', page)
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert len(ids) == 2 and not list((vault_dir / "00-inbox").glob("*통화*"))
    assert c.post("/collect/share/drop", data={"csrf": "x", "id": ids[0]}).status_code == 403
    assert c.post("/collect", data={"csrf": csrf, "held": ["0" * 16]}).text.count("1시간이 지나") == 1
    assert "넣었습니다" in c.post("/collect", data={"csrf": csrf, "held": ids}).text
    assert not list((app.raw / ".share").glob("*/*"))
    note = next(p for p in (vault_dir / "00-inbox").glob("*.md") if "통화" in p.name).read_text(encoding="utf-8")
    assert "안녕하세요" in note
    c.post("/collect/share", files=[("files", ("a.txt", b"x"))])
    hid = re.search(r'name="held" value="([0-9a-f]+)"', c.get("/collect").text).group(1)
    assert c.post("/collect/share/drop", data={"csrf": csrf, "id": hid}).status_code == 200
    assert 'name="held"' not in c.get("/collect").text
    assert c.post("/collect/share", files=[("files", ("큰.bin", b"x" * 6_000_000))]).headers["location"].endswith("big")
    assert c.post("/collect/share", files=[("files", ("빈.txt", b""))]).headers["location"].endswith("zero")


def test_submit_queue(vault, full, vault_dir, tmp_path, monkeypatch):
    """일꾼이 돌면 '넣기'는 받기만 하고 바로 끝난다. 처리는 넣은 차례대로, 실패하면 다시 시도할 수 있다."""
    app, _ = _app(vault, tmp_path)
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": "me", "password": PW})
    token = re.search(r'name="csrf" value="([^"]+)"', c.get("/collect").text).group(1)
    app._queue_on = True  # 일꾼 대신 시험에서 직접 돌린다

    def send(memo, **kw):
        r = c.post("/collect", data={"csrf": token, "memo": memo, **kw}, files=[("files", ("a.log", b"x 10.9.9.8"))],
                   headers={"Accept": "application/json"}).json()
        assert r["ok"] and "okbox" in r["html"]
        return r

    inbox = vault_dir / "00-inbox"
    assert send("같은 메모 10.9.9.7")["kind"] == "queued" and send("같은 메모 10.9.9.7")["kind"] == "queued"
    assert not list(inbox.glob("*.md"))
    page = c.get("/collect/status").text
    assert page.count("<b>대기</b>") == 2 and "data-live" in page and "10.9.9.7" not in page
    assert app.queue_run() == 2 and len(list(inbox.glob("*.md"))) == 2  # 같은 이름이어도 덮어쓰지 않는다
    st = c.get("/collect/status").text
    assert "끝남" not in st and "data-live" not in st  # 아직 확인 대기라 끝난 것이 아니다
    assert c.get("/collect/check").text.count('class="ckc"') == 2
    assert not app.queue_jobs()

    real = app.handle
    monkeypatch.setattr(app, "handle", lambda *a: 1 / 0)
    send("막히는 것")
    for _ in range(4):
        assert app.queue_run() == 0
    st = c.get("/collect/status").text
    assert "실패 1건" in st and "다시 시도" in st
    monkeypatch.setattr(app, "handle", real)
    jid = re.search(r'name="id" value="([^"]+)"', st).group(1)
    c.post("/collect/queue", data={"csrf": "x", "action": "retry", "id": jid})
    assert app.queue_run() == 0
    c.post("/collect/queue", data={"csrf": token, "action": "retry", "id": jid})
    assert app.queue_run() == 1 and len(list(inbox.glob("*.md"))) == 3
    assert send("SELECT 1", kind="logic", logic_title="A사 로직")["kind"] == "logic"  # 직접 고른 핵심 로직은 바로
    assert TestClient(app.app(), base_url="http://localhost").get("/collect/status").status_code == 401
    # 취소: 기다리는 것만 빠진다. 완료 목록 지우기: 노트는 그대로
    send("남길 것")
    send("취소할 것")
    st = c.get("/collect/status").text
    jid = re.findall(r'name="id" value="([^"]+)"', st)[1]
    r = c.post("/collect/queue", data={"csrf": token, "action": "cancel", "id": jid}, headers={"X-Part": "1"})
    assert "남길 것" in r.text and "취소할 것" not in r.text and "<html" not in r.text
    app._queue_now = app.queue_jobs()[0][0].name  # 처리 중인 것은 취소하지 않는다
    c.post("/collect/queue", data={"csrf": token, "action": "cancel", "id": app._queue_now})
    app._queue_now = ""
    assert app.queue_run() == 1
    n = len(list(inbox.glob("*.md")))
    app._recent = lambda: [{"at": "2026-12-28T10:00:00+09:00", "title": t, "kind": "logic"} for t in ("가", "나")]  # 한 건만 빼기
    app._forget("2026-12-28T10:00:00+09:00|가")
    del app._recent
    assert [x["title"] for x in app._recent()] == ["나"]
    r = c.post("/collect/queue", data={"csrf": token, "action": "clear"}, headers={"X-Part": "1"})
    assert "끝남" not in r.text and len(list(inbox.glob("*.md"))) == n


def test_shared_files_missing_reason():
    """공유로 열렸는데 파일이 안 온 까닭을 화면에 보인다(Chrome 153은 파일을 빼고 넘긴다)."""
    from note_server.intake.app import SHARE_NOTE
    from note_server.gateway.viewer import SW_JS

    assert {"open", "big", "empty", "zero", "error", "full"} == set(SHARE_NOTE)
    assert "share=empty" in SW_JS and "share=zero" in SW_JS and "share=error" in SW_JS and "SamsungBrowser" in SW_JS
    assert r"/Chrome\/153\./" in SW_JS and r"/\.[a-z0-9]{2,5}$/i" in SW_JS


def test_post_only_address_opened_directly(vault, full, vault_dir, tmp_path):
    """휴대폰이 앱을 다시 띄우며 POST 전용 주소를 GET으로 열어도 Method Not Allowed 대신 화면이 나온다."""
    from note_server.core.pages import back_to_page
    from note_server.gateway.mcp_app import build

    app, s = _app(vault, tmp_path)
    c = TestClient(app.app(), base_url="http://localhost", follow_redirects=False)
    h = {"Accept": "text/html,*/*"}
    for path, to in {"/collect/login": "/collect", "/collect/share/drop": "/collect", "/collect/queue": "/collect",
                     "/collect/import/retry": "/collect/import", "/collect/secret/save": "/collect/secret"}.items():
        r = c.get(path, headers=h)
        assert (r.status_code, r.headers.get("location")) == (303, to), path
    assert c.get("/collect/login").status_code == 405  # 브라우저가 아닌 요청은 그대로
    c.post("/collect/login", data={"username": "me", "password": PW})
    assert c.get("/collect/share", headers=h).headers["location"] == "/collect?share=open"
    page = c.get("/collect?share=open").text
    assert "파일 없이 화면만" in page and "서버에 온 파일 없음" in page
    c.post("/collect/share", files=[("files", ("a.txt", b"x"))])
    assert c.get("/collect/share", headers=h).headers["location"] == "/collect"
    assert "파일 1개 받음" in c.get("/collect?share=error").text

    import dataclasses

    gw = build(dataclasses.replace(s, auth_mode="local"), vault).streamable_http_app()
    gw.add_exception_handler(405, back_to_page)
    g = TestClient(gw, base_url="http://localhost", follow_redirects=False)
    assert g.get("/review/login", headers=h).headers["location"] == "/review"
    assert g.get("/notes/settings/avatar", headers=h).headers["location"] == "/notes/settings"
    assert g.get("/push/act", headers=h).status_code == 405


def test_share_from_samsung_internet_extra_nul(vault, full, vault_dir, tmp_path):
    """삼성 인터넷은 구분선 앞에 0바이트를 하나 더 넣는다. 그대로 읽으면 파일이 하나도 없는 것으로 보인다."""
    app, _ = _app(vault, tmp_path)
    c = TestClient(app.app(), base_url="http://localhost", follow_redirects=False)
    c.post("/collect/login", data={"username": "me", "password": PW})
    audio, script = bytes(range(256)) * 900, "화자 1\r\n안녕하세요".encode("utf-16")
    b = "----MultipartBoundary--abc123----"
    ct = {"Content-Type": f"multipart/form-data; boundary={b}"}

    def body(nul: bytes, last: bytes) -> bytes:
        out = b""
        for name, typ, data in (("통화.m4a", "audio/mp4", audio), ("통화.txt", "text/plain", script)):
            out += (f'--{b}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n'
                    f"Content-Type: {typ}\r\n\r\n").encode() + data + b"\r\n" + (nul if name.endswith("m4a") else last)
        return out + f"--{b}--\r\n".encode()

    for nul, last in ((b"\0", b"\0"), (b"", b"\0"), (b"", b"")):
        r = c.post("/collect/share", content=body(nul, last), headers=ct)
        assert r.headers["location"] == "/collect", (nul, last)
        got = {m["name"]: (d / "data").read_bytes() for d, m in app._held("me")}
        assert got == {"통화.m4a": audio, "통화.txt": script}
        for d, _ in app._held("me"):
            shutil.rmtree(d)
    r = c.post("/collect/share", content=f"--{b}--\r\n".encode(), headers=ct)
    assert r.headers["location"] == "/collect?share=empty"
    page = c.get("/collect?share=empty", headers={"User-Agent": "Chrome/148.0 SamsungBrowser/31.0"}).text
    assert "삼성 인터넷 31" in page and "Chrome 153" not in page and "파일 0개" in page
    page = c.get("/collect?share=empty", headers={"User-Agent": "Chrome/153.0"}).text
    assert "Chrome 153" in page


def test_drop_stray_nul_across_chunks():
    import asyncio

    from note_server.intake.app import _drop_nul

    raw = b"--B\r\n\r\nda\0ta\r\n\0--B\r\n\r\nx\r\n\0--B--\r\n"
    for size in range(1, len(raw) + 1):
        async def src(size=size):
            for i in range(0, len(raw), size):
                yield raw[i:i + size]

        async def run(it):
            return b"".join([x async for x in it])

        assert asyncio.run(run(_drop_nul(src(), b"B"))) == b"--B\r\n\r\nda\0ta\r\n--B\r\n\r\nx\r\n--B--\r\n"
