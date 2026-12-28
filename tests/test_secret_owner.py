"""비밀값을 다른 고객사의 비밀 노트에 넣지 않기, 설명 문장을 비밀번호로 보지 않기(2026-12-24 신고)."""

import pytest

from note_server.masking import detect
from note_server.masking.llm import LocalChecker
from note_server.masking.mask import Masker
from note_server.masking.owner import Owners

from .test_intake import _app
from .test_migrate import FakeOllama
from .test_workshop import _client, _edit

MAIL = """43번관련 이메일

[국립한국교통대학교] Jeus JDK 1.8 업그레이드 완료 및 서버정보 제공드립니다.
김OO


안녕하세요.



서버정보 제공해드리오니, 참고하여 주시기 바랍니다.

 - 아이피 : 10.77.1.5

 - 제우스 : http://10.77.1.5:10000/webadmin/login (아이디와 패스워드는 동일합니다. 혹시 모르시면 연락 부탁드립니다.)
"""
WRONG = {"ip": "배재대학교 서버 IP", "password": "배재대학교 서버 관리자 비밀번호"}


def _setup(vault, vault_dir, tmp_path, customer=True):
    app, s = _app(vault, tmp_path)
    if customer:
        (vault_dir / "25-customers" / "한국교통대학교.md").write_text(
            "---\ntype: customer\naliases: [교통대]\n---\n", encoding="utf-8")
    (tmp_path / "private" / "배재대학교 서버 IP.md").write_text(
        "---\ntype: secret\nip: [10.66.1.5]\n---\n- 개발 서버 IP: `10.66.1.5` · 2026-12-16 16:09 · [[2026-12-16 접속]]\n",
        encoding="utf-8")
    return app, s


def _private(tmp_path, name):
    p = tmp_path / "private" / f"{name}.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


@pytest.mark.parametrize("customer,name", [(True, "한국교통대학교 서버 IP"), (False, "국립한국교통대학교 서버 IP")])
def test_other_customer_ip_gets_its_own_note(vault, vault_dir, tmp_path, customer, name):
    app, _ = _setup(vault, vault_dir, tmp_path, customer)
    fake = FakeOllama(notes=WRONG)  # 로컬 AI가 배재대 노트를 고른다
    app.checker = LocalChecker("http://pc:11434", "m", opener=fake)
    r = app.process("me", MAIL, "", [])
    text = (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert f"[[{name}|<IP-1>]]" in text and "배재" not in text
    assert "10.77.1.5" in _private(tmp_path, name) and "10.77.1.5" not in _private(tmp_path, "배재대학교 서버 IP")
    assert "패스워드는 동일합니다" in text  # 설명 문장은 그대로
    # 로컬 AI도 머리글의 고객사를 본다(빈 줄이 많아도)
    asked = next(t for t in fake.seen if "분류할 자리" in t)
    assert "국립한국교통대학교" in asked.split("텍스트:")[1] and "10.77.1.5" not in asked


def test_unknown_customer_goes_unsorted_and_project_helps(vault, vault_dir, tmp_path):
    app, _ = _setup(vault, vault_dir, tmp_path)
    app.checker = LocalChecker("http://pc:11434", "m", opener=FakeOllama(notes=WRONG))
    r = app.process("me", "개발 서버 10.77.1.6", "", [])
    assert "[[미분류|<IP-1>]]" in (vault_dir / r["path"]).read_text(encoding="utf-8")
    app.flow.recheck()  # 다시 골라도 같은 확인을 거친다
    assert "10.77.1.6" in _private(tmp_path, "미분류")
    r = app.process("me", "개발 서버 10.77.1.7", "한국교통대학교 학사 유지보수", [])
    assert "[[한국교통대학교 서버 IP|<IP-1>]]" in (vault_dir / r["path"]).read_text(encoding="utf-8")
    r = app.process("me", "배재대 개발 서버 10.66.1.9", "", [])  # 맞는 고객사면 그 노트에
    assert "[[배재대학교 서버 IP|<IP-1>]]" in (vault_dir / r["path"]).read_text(encoding="utf-8")


def _misfile(app, vault_dir, tmp_path, monkeypatch):
    """고치기 전 동작으로 잘못 저장된 상태를 만든다."""
    from note_server.intake import secrets as flow
    from note_server.masking import mask

    with monkeypatch.context() as mp:
        mp.setattr(Owners, "check", lambda self, note, text, ph="": note)
        mp.setattr(mask, "prose_value", lambda *a: False)
        mp.setattr(flow.SecretFlow, "share", lambda self, *a, **k: 0)
        app.checker = LocalChecker("http://pc:11434", "m", opener=FakeOllama(notes=WRONG))
        r = app.process("me", MAIL, "", [])
    assert flow.prose_value("동일합니다")
    p = vault_dir / r["path"]
    text = p.read_text(encoding="utf-8")
    assert "[[배재대학교 서버 IP|<IP-1>]]" in text and "[[배재대학교 서버 관리자 비밀번호|<PASSWORD-1>]]" in text
    return p


def test_tidy_fixes_already_misfiled(vault, vault_dir, tmp_path, monkeypatch):
    app, _ = _setup(vault, vault_dir, tmp_path)
    p = _misfile(app, vault_dir, tmp_path, monkeypatch)
    app.checker = None  # 로컬 AI 없이 규칙만으로
    r = app.flow.tidy()
    assert (r["dropped"], r["moved"]) == (1, 1)
    text = p.read_text(encoding="utf-8")
    assert "[[한국교통대학교 서버 IP|<IP-1>]]" in text and "패스워드는 동일합니다" in text and "배재" not in text
    assert "10.66.1.5" in _private(tmp_path, "배재대학교 서버 IP")  # 원래 값은 그대로
    assert "10.77.1.5" not in _private(tmp_path, "배재대학교 서버 IP")
    assert app.flow.tidy() == {"dropped": 0, "moved": 0, "relinked": 0}


def test_workshop_move_value(vault, vault_dir, tmp_path, monkeypatch):
    app, _ = _setup(vault, vault_dir, tmp_path)
    p = _misfile(app, vault_dir, tmp_path, monkeypatch)
    c = _client(app)
    page, ver, csrf = _edit(c, "배재대학교 서버 IP")
    assert "ws-mv" in page.text and 'id="ws-notes"' in page.text
    data = {"csrf": csrf, "op": "move", "t": "배재대학교 서버 IP", "version": ver, "value": "10.77.1.5"}
    assert c.post("/collect/secret/action", data={**data, "into": "미분류"}).status_code == 400
    r = c.post("/collect/secret/action", data={**data, "into": "교통대 개발"}, follow_redirects=False)
    assert r.status_code == 303 and "ok=moved" in r.headers["location"]
    assert "[[교통대 개발|<IP-1>]]" in p.read_text(encoding="utf-8")
    old = _private(tmp_path, "배재대학교 서버 IP")
    assert "10.77.1.5" not in old and "10.66.1.5" in old
    assert app.flow.tidy()["moved"] == 0  # 사람이 옮긴 값은 다시 옮기지 않는다
    log = (tmp_path / "private" / ".changes.jsonl").read_text(encoding="utf-8")
    assert "값 옮김" in log and "10.77.1.5" not in log


def test_current_value_wins_over_old_value_elsewhere(vault, vault_dir, tmp_path):
    app, _ = _setup(vault, vault_dir, tmp_path)
    d = tmp_path / "private"
    (d / "배재대학교 서버 IP.md").write_text("---\nold_ip: [10.77.1.5]\n---\n", encoding="utf-8")
    (d / "가 노트.md").write_text("---\nold_ip: [10.77.1.5]\n---\n", encoding="utf-8")
    (d / "교통대 서버.md").write_text("---\nip: [10.77.1.5]\n---\n", encoding="utf-8")
    assert app.private.find("10.77.1.5") == "교통대 서버"
    assert Masker(app.private.secrets()).note_of("10.77.1.5") == "교통대 서버"


def test_move_keeps_similar_values(vault, tmp_path):
    """10.0.0.1을 옮길 때 10.0.0.10의 기록 줄이 지워지지 않는다."""
    app, _ = _app(vault, tmp_path)
    app.private.add([("가 서버", "ip", "10.0.0.10", "둘째"), ("가 서버", "ip", "10.0.0.1", "첫째")], "[[x]]", "t")
    assert app.private.move("10.0.0.1", "나 서버", "", "t")
    left = _private(tmp_path, "가 서버")
    assert "둘째: `10.0.0.10`" in left and "첫째" not in left


def test_owner_names():
    o = Owners([("한국교통대학교", ["교통대"]), ("서울대학교", []), ("Acme", [])])
    assert o.names("국립한국교통대학교 전산원, 교통대에서 연락") == ["한국교통대학교"]
    assert o.names("남서울대학교 서버") == ["남서울대학교"]
    assert o.names("우리대학교 서버, 최대 용량, Acme2 서버") == []
    assert o.check("배재대 VPN", "배재대학교 접속") == "배재대 VPN"
    assert o.check("집 NAS", "교통대 접속") == "집 NAS"
    assert o.check("배재대 VPN", "교통대와 Acme") is None
    assert o.check("배재대 VPN", "교통대 <IP-1>\n배재대 <IP-2>", "IP-1") == "한국교통대학교 VPN"
    assert o.check("B사 VPN", "A사에서 접속, B사이트") == "A사 VPN"


@pytest.mark.parametrize("text", [
    "아이디와 패스워드는 동일합니다 혹시", "패스워드는 동일합니다.", "비밀번호: 동일합니다", "비밀번호는 기존과 같습니다",
    "비밀번호는 만료됩니다", "비밀번호는 문의하세요.", "ID/PW: admin01 / 동일합니다", "비번은 없습니다)"])
def test_prose_is_not_a_password(text):
    assert "password" not in [f.kind for f in detect(text)]
    m = Masker()
    m.mask(text)
    assert not [v for k, v in m.mapping.values() if k == "password"]
    assert m.add("동일합니다", {"동일합니다": "password"}) == "동일합니다"


@pytest.mark.parametrize("text", [
    "비밀번호: 사랑합니다", "비밀번호는 홍길동입니다", "비밀번호는 변경!23", "비밀번호: 동일1234", "비밀번호는 qwer합니다"])
def test_real_passwords_still_masked(text):
    assert "password" in [f.kind for f in detect(text)]
    m = Masker()
    m.mask(text)
    assert [v for k, v in m.mapping.values() if k == "password"]


def test_short_name_without_customer_note():
    o = Owners()
    assert o.check("배재대 VPN", "교통대학교 접속") == "교통대학교 VPN"
    assert o.check("교통대 개발 서버", "교통대에서 받은 접속 정보") == "교통대 개발 서버"
