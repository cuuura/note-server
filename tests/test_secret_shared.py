"""두 고객사가 같은 값을 쓸 때 각자의 비밀 노트로 잇기, 비밀 노트의 복사 버튼(2026-12-28)."""

import re

import pytest

from note_server.core.vault import SHARES, Agent
from note_server.masking.mask import homes
from note_server.masking.owner import Owners, Placer
from note_server.masking.private import PrivateStore

from .test_intake import _app
from .test_secret_lock import NOTE, _url, web  # noqa: F401
from .test_sweep import _on, _put

IP = "10.66.1.5"
BJ, GT = "배재대학교 서버 IP", "한국교통대학교 서버 IP"


@pytest.fixture
def app(vault, vault_dir, tmp_path):
    a, _ = _app(vault, tmp_path)
    vault.private_root = tmp_path / "private"
    for name, al in (("한국교통대학교", "교통대"), ("배재대학교", "배재대")):
        (vault_dir / "25-customers" / f"{name}.md").write_text(f"---\ntype: customer\naliases: [{al}]\n---\n", encoding="utf-8")
    _secret(tmp_path, BJ, f"ip: ['{IP}']")
    return a


def _secret(tmp_path, name, props):
    (tmp_path / "private" / f"{name}.md").write_text(f"---\ntype: secret\n{props}\n---\n", encoding="utf-8")


def _text(app, r):
    return (app.vault.root / r["path"]).read_text(encoding="utf-8")


def _body(p):
    return p.read_text(encoding="utf-8").split("---\n", 2)[2]


def _homes(app):
    return sorted(app.private.homes().get(IP, []))


def test_collect_links_each_customer(app):
    one = app.process("me", f"배재대 개발 서버 {IP}", "", [])
    two = app.process("me", f"교통대 개발 서버 {IP}", "", [])
    assert f"[[{BJ}|<IP-1>]]" in _text(app, one) and f"[[{GT}|<IP-1>]]" in _text(app, two)
    assert _homes(app) == [BJ, GT]
    # 다시 맞춰도, 잘못 적힌 값을 찾는 검사가 돌아도 그대로다
    app.flow.tidy()
    app.flow.reconcile()
    assert _homes(app) == [BJ, GT]
    assert f"[[{BJ}|<IP-1>]]" in _text(app, one) and f"[[{GT}|<IP-1>]]" in _text(app, two)


def test_one_text_two_customers_and_unknown(app):
    both = _text(app, app.process("me", f"- 배재대: {IP}\n- 교통대: {IP}", "", []))
    assert f"배재대: [[{BJ}|<IP-1>]]" in both and f"교통대: [[{GT}|<IP-1>]]" in both
    unknown = _text(app, app.process("me", f"개발 서버 {IP}", "", []))
    assert IP not in unknown and "<IP-1>" in unknown and "|<IP-1>" not in unknown  # 모르면 가리기만
    project = _text(app, app.process("me", f"개발 서버 {IP}", "한국교통대학교 학사 유지보수", []))
    assert f"[[{GT}|<IP-1>]]" in project


def test_old_misfiled_link_is_repaired(app, monkeypatch):
    with monkeypatch.context() as mp:
        mp.setattr(type(app.flow), "share", lambda self, *a, **k: 0)
        r = app.process("me", f"교통대 개발 서버 {IP}", "", [])
    assert f"[[{BJ}|<IP-1>]]" in _text(app, r)
    app.flow.tidy()
    assert f"[[{GT}|<IP-1>]]" in _text(app, r) and _homes(app) == [BJ, GT]


def _save(app, rel, body, head="type: reference\nstatus: draft\n"):
    v = app.vault
    with v._write_lock():
        v._write(rel, v.root / rel, f"---\n{head}---\n\n{body}\n", Agent("me", "full"), "시험")
    return (v.root / rel).read_text(encoding="utf-8")


def test_saved_note_asks_for_other_customer(app, tmp_path):
    text = _save(app, "10-notes/교통대 점검.md", f"교통대 서버 {IP} 재기동")
    assert f"[[{GT}|🔒IP]]" in text and IP not in text
    asked = app.vault.root / "90-meta" / SHARES
    assert IP not in asked.read_text(encoding="utf-8") and _homes(app) == [BJ]
    app.sweep.run(ai=False)  # 수집 처리기가 비밀 노트에 적는다
    assert _homes(app) == [BJ, GT] and asked.read_text(encoding="utf-8") == ""
    text = _save(app, "10-notes/공통.md", f"개발 서버 {IP}")
    assert IP not in text and "🔒IP" in text and "|🔒IP" not in text
    text = _save(app, "10-notes/배재 점검.md", f"개발 서버 {IP}", "type: reference\ncustomer: '[[배재대학교]]'\n")
    assert f"[[{BJ}|🔒IP]]" in text


def test_sweep_links_each_place_and_restores(app, vault):
    a = _put(vault, "10-notes/교통대.md", f"교통대 개발 서버 {IP}")
    b = _put(vault, "10-notes/둘 다.md", f"배재대 {IP}\n\n교통대 {IP}")
    c = _put(vault, "10-notes/모름.md", f"개발 서버 {IP}")
    was = [_body(p) for p in (a, b, c)]
    app.sweep.run(ai=False)
    assert f"[[{GT}|🔒IP 1]]" in a.read_text(encoding="utf-8")
    assert f"배재대 [[{BJ}|🔒IP 1]]\n\n교통대 [[{GT}|🔒IP 2]]" in b.read_text(encoding="utf-8")
    now = c.read_text(encoding="utf-8")
    assert IP not in now
    app.sweep.settle()
    assert c.read_text(encoding="utf-8") == now and f"[[{BJ}|🔒IP 1]]" in b.read_text(encoding="utf-8")
    assert IP not in app.swept_html("x")
    app.sweep.not_secret("me", _on(app)[0]["id"])  # 비밀 아님: 모든 자리의 글자가 돌아온다
    assert [_body(p) for p in (a, b, c)] == was


def test_sweep_unknown_place_only_hides(app, vault, tmp_path):
    _secret(tmp_path, GT, f"ip: ['{IP}']")
    c = _put(vault, "10-notes/모름.md", f"개발 서버 {IP} 끝")
    before = _body(c)
    app.sweep.run(ai=False)
    assert "개발 서버 🔒IP 1 끝" in c.read_text(encoding="utf-8")
    assert "가리기만 했어요" in app.swept_html("x")
    app.sweep.settle()
    assert "개발 서버 🔒IP 1 끝" in c.read_text(encoding="utf-8")
    app.sweep.not_secret("me", _on(app)[0]["id"])
    assert _body(c) == before


def test_old_value_keeps_its_customer(app, tmp_path):
    """교통대가 지금 쓰는 값이어도, 배재대가 예전에 쓰던 값은 배재대 노트로 잇는다."""
    _secret(tmp_path, BJ, f"old_ip: ['{IP}']")
    _secret(tmp_path, GT, f"ip: ['{IP}']")
    assert f"[[{BJ}|<IP-1>]]" in _text(app, app.process("me", f"배재대 예전 서버 {IP}", "", []))
    assert f"[[{GT}|<IP-1>]]" in _text(app, app.process("me", f"교통대 서버 {IP}", "", []))


def test_placer_scopes(app):
    where = homes(PrivateStore(app.private.root).secrets())
    text = f"## 교통대\n\n### 서버\n\n값 {IP}\n\n## 기타\n\n값2 {IP}"
    p = Placer(Owners([("한국교통대학교", ["교통대"])]), text, "", [BJ, GT])
    assert p.place([BJ, GT], text.index(IP)) == (GT, "")  # 감싼 제목
    p = Placer(Owners([]), "배재대와 A사 공용 " + IP, "", [BJ, GT])
    assert p.place([BJ, GT], 12)[0] == BJ
    assert where[IP] == [BJ]
    assert re.fullmatch(r"한국교통대학교 서버 IP", p.rename(BJ, "한국교통대학교"))


def test_secret_page_copy_buttons(web, tmp_path):  # noqa: F811
    c, _, _ = web
    _secret(tmp_path, NOTE, "ip: ['10.20.3.15', '10.20.3.16']\npassword: ['a\"b<c']\nold_password: [zz11]\nadded: 2026-12-28")
    page = c.get(_url(c)).text
    assert page.count('class="sv') == 4 and 'data-shcopy="10.20.3.16"' in page and 'data-shcopy="a&quot;b&lt;c"' in page
    for name in ("<dt>IP</dt>", "<dt>비밀번호</dt>", "<dt>옛 비밀번호</dt>", "<dt>넣은 때</dt>"):
        assert name in page
    assert "<dt>password</dt>" not in page and "<dt>type</dt>" not in page
