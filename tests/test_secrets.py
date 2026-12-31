"""비밀값 자동 분리: AI 분류, 재검사(오탐 제거·미분류 정리), 예전 노트 되살리기, 핵심 로직."""

import json

from note_server.core.errors import Problems
from note_server.masking.llm import LocalChecker

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS
from .test_intake import _app
from .test_migrate import FakeOllama

LOGIC = """SELECT u.user_id, u.pw_hash FROM login_user u
 WHERE u.user_id = :id AND u.fail_cnt < 5
   AND u.pw_hash = custom_hash(:pw, u.salt_val)
"""


def _inbox(vault_dir):
    return sorted((vault_dir / "00-inbox").glob("*.md"))


def test_ai_classifies_new_values_into_notes(vault, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    fake = FakeOllama({"dbadmin01": "account"}, notes={"ip": "A사 학사 DB", "account": "A사 학사 DB"})
    app.checker = LocalChecker("http://pc:11434", "m", opener=fake)
    r = app.process("me", "A사 학사 DB 서버 10.30.1.7 계정 dbadmin01 로 접속, 호스트 hakdb01", "", [])
    assert r["ai"] == "ok"
    text = (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "[[A사 학사 DB|<IP-1>]]" in text and "[[A사 학사 DB|<ACCOUNT-1>]]" in text and "hakdb01" in text
    assert "secrets:\n- '[[A사 학사 DB]]'" in text
    note = (tmp_path / "private" / "A사 학사 DB.md").read_text(encoding="utf-8")
    assert "10.30.1.7" in note and "dbadmin01" in note and "ip 값" in note
    # 분류 요청에는 값이 없다
    assert not any("10.30.1.7" in t for t in fake.seen if "분류할 자리" in t)
    # 바로 사전이 된다: 다음 수집은 AI 분류 없이 링크
    n_before = len(fake.seen)
    r2 = app.process("me", "다시 10.30.1.7 확인", "", [])
    t2 = (vault_dir / r2["path"]).read_text(encoding="utf-8")
    assert "[[A사 학사 DB|<IP-1>]]" in t2
    assert not any("분류할 자리" in t for t in fake.seen[n_before:])


def test_recheck_removes_false_positive_and_sorts_unsorted(vault, vault_dir, tmp_path):
    app, s = _app(vault, tmp_path)
    # AI 없이 수집: 새 값은 미분류로
    r = app.process("me", "B사 VPN 172.16.5.9 붙어서 계정 vpnuser 확인. user: Tomcat9", "", [])
    text = (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "[[미분류|<IP-1>]]" in text
    # 사람이 넣은 오탐 하나(제품 이름을 계정으로 적음)
    p = tmp_path / "private" / "A사 WAS 1 접속정보.md"
    p.write_text(p.read_text(encoding="utf-8").replace("account: [appadmin]", "account: [appadmin, Tomcat9]"),
                 encoding="utf-8")
    r2 = app.process("me", "Tomcat9 재기동", "", [])
    assert "[[A사 WAS 1 접속정보|<ACCOUNT-1>]]" in (vault_dir / r2["path"]).read_text(encoding="utf-8")

    # PC가 켜지면: 미분류는 맞는 노트로, 오탐은 제외 목록으로
    app.checker = LocalChecker("http://pc:11434", "m", opener=FakeOllama(notes={"ip": "B사 VPN"}, drop={"Tomcat9"}))
    res = app.flow.recheck()
    # Tomcat9는 규칙("user: ")으로 미분류에도 들어가므로 두 노트에서 빠진다
    assert res["ai"] == "ok" and res["excluded"] == 2 and res["moved"] == 1, res
    text = (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "[[B사 VPN|<IP-1>]]" in text and "- [[B사 VPN]]: <IP-1>" in text
    assert "Tomcat9 재기동" in (vault_dir / r2["path"]).read_text(encoding="utf-8")
    assert "172.16.5.9" in (tmp_path / "private" / "B사 VPN.md").read_text(encoding="utf-8")
    assert "172.16.5.9" not in (tmp_path / "private" / "미분류.md").read_text(encoding="utf-8")
    excl = (tmp_path / "private" / "제외 목록.md").read_text(encoding="utf-8")
    assert "Tomcat9" in excl
    assert "allow:Tomcat9" in s.secret_hashes.read_text(encoding="utf-8")
    # 다시 들어와도 가리지 않는다
    r3 = app.process("me", "Tomcat9 로그 확인", "", [])
    assert "Tomcat9 로그" in (vault_dir / r3["path"]).read_text(encoding="utf-8")
    # 이미 본 값은 다시 묻지 않는다
    assert app.flow.recheck()["excluded"] == 0


def test_migrate_restores_hosts_and_links_old_placeholders(vault, full, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    rid = "20261204-101500-abc123"
    raw = tmp_path / "raw" / "2026" / "12" / rid
    raw.mkdir(parents=True)
    (raw / "memo.txt").write_text("was1.internal 의 /u01/app 정리, 장애 노트로", encoding="utf-8")
    (raw / "app.log").write_text("connect 10.20.3.15 host was1.internal\npassword: s3cret!\n", encoding="utf-8")
    old = (
        "---\ntype: inbox\nstatus: done\nsource: 수집 페이지\nraw: " + rid + "\nauthor: me\n"
        "secrets:\n- '[[A사 WAS 1 접속정보]]'\nmasked: 4\nai_check: ok\n---\n\n"
        "## 지시\n\n<HOST-1> 의 <PATH-1> 정리, 장애 노트로\n\n"
        "## 첨부: app.log\n\n~~~text\nconnect [[A사 WAS 1 접속정보|<IP-1>]] host <HOST-1>\npassword: <PASSWORD-1>\n~~~\n"
    )
    inbox = vault_dir / "00-inbox" / "2026-12-04 1015 정리.md"
    inbox.parent.mkdir(exist_ok=True)
    inbox.write_text(old, encoding="utf-8")
    vault.index.sync()
    props = {**HOWTO_PROPS, "source": "[[2026-12-04 1015 정리]]"}
    secs = {**HOWTO_SECTIONS, "절차": "<HOST-1> 에서 <PATH-1> 확인"}
    made = vault.create(full, type="howto", title="정리 절차", properties=props, sections=secs)

    assert app.flow.migrate() == 1
    t = inbox.read_text(encoding="utf-8")
    assert "was1.internal 의 /u01/app 정리" in t and "host was1.internal" in t
    assert "[[A사 WAS 1 접속정보|<IP-1>]]" in t and "[[미분류|<PASSWORD-1>]]" in t
    assert "s3cret" not in t and "10.20.3.15" not in t
    derived = (vault_dir / made["path"]).read_text(encoding="utf-8")
    assert "was1.internal 에서 /u01/app 확인" in derived
    assert "s3cret!" in (tmp_path / "private" / "미분류.md").read_text(encoding="utf-8")
    mp = json.loads((raw / ".mask.json").read_text(encoding="utf-8"))
    assert mp["HOST-1"] == ["host", "was1.internal"]
    # 두 번째는 돌지 않는다
    assert app.flow.migrate() == 0


def test_core_logic_is_private_and_linked(vault, full, vault_dir, tmp_path):
    app, s = _app(vault, tmp_path)
    r = app.add_logic("me", "A사 로그인 로직", LOGIC, [])
    assert r["title"] == "A사 로그인 로직"
    assert not _inbox(vault_dir)  # 볼트에는 안 들어간다
    note = (tmp_path / "private" / "A사 로그인 로직.md").read_text(encoding="utf-8")
    assert "type: logic" in note and "custom_hash" in note
    log = "오류 재현 쿼리\n\nselect u.user_id, u.pw_hash  from login_user u\nWHERE u.user_id = :id AND u.fail_cnt < 5\n" \
          "  AND u.pw_hash = custom_hash(:pw, u.salt_val)\n\n끝"
    res = app.process("me", "로그인 오류 정리", "", [("q.sql", log.encode())])
    t = (vault_dir / res["path"]).read_text(encoding="utf-8")
    assert "custom_hash" not in t and "[[A사 로그인 로직|<LOGIC-1>]]" in t and "오류 재현 쿼리" in t
    # 창구: 로직을 옮겨 쓰면 거부
    vault.secret_hashes_path = s.secret_hashes
    secs = {**HOWTO_SECTIONS, "절차": LOGIC}
    try:
        vault.create(full, type="howto", title="로그인 절차", properties=HOWTO_PROPS, sections=secs)
        raise AssertionError("저장되면 안 됨")
    except Problems as p:
        assert "known_secret" in [e.code for e in p.items]


def test_collect_page_logic_kind(vault, vault_dir, tmp_path):
    import re

    from starlette.testclient import TestClient

    from .test_intake import PW

    app, _ = _app(vault, tmp_path)
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": "me", "password": PW})
    page = c.get("/collect").text
    assert "핵심 로직" in page
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/collect", data={"csrf": token, "kind": "logic", "logic_title": "A사 정산 알고리즘", "memo": LOGIC})
    assert "핵심 로직으로 보관했습니다" in r.text
    assert (tmp_path / "private" / "A사 정산 알고리즘.md").exists() and not _inbox(vault_dir)


def test_ai_note_name_with_value_is_rejected(vault, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    app.checker = LocalChecker("http://pc:11434", "m", opener=FakeOllama(notes={"ip": "A사 10.9.8.7 서버"}))
    r = app.process("me", "새 서버 10.9.8.7", "", [])
    assert "[[미분류|<IP-1>]]" in (vault_dir / r["path"]).read_text(encoding="utf-8")


def test_reconcile_moves_legend_out_of_unclosed_code_block(vault, vault_dir, tmp_path):
    """예전에 '가린 값'이 안 닫힌 코드 블록 안에 붙은 수집함 노트도 다시 맞추면 코드 밖으로 나온다."""
    app, _ = _app(vault, tmp_path)
    r = app.process("me", "명령어\n\n```\nssh 10.20.3.15\n```", "", [])
    p = vault_dir / r["path"]
    good = p.read_text(encoding="utf-8")
    # 예전 모양 흉내: 닫는 ``` 없이 바로 가린 값 목록
    broken = good.replace("\n```\n\n## 가린 값", "\n\n## 가린 값")
    assert broken != good
    from note_server.core.note import version_hash

    vault.system_write(r["path"], broken, "test <t@t>", "예전 모양", expect=version_hash(good.encode("utf-8")))
    assert app.flow.reconcile() >= 1
    fixed = p.read_text(encoding="utf-8")
    assert "ssh [[" in fixed and "\n```\n\n## 가린 값" in fixed


NAMES = {"ACCOUNT-1": "account", "PASSWORD-1": "password"}  # 로컬 AI가 값이라고 잘못 답한 자리표시자 이름
VPN = "C대학교 VPN 접속정보\n\nID : vpnadm7\nPW : Zx9!kkpw\n"


def test_placeholder_names_are_not_values(vault, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    app.checker = LocalChecker("http://pc:11434", "m", opener=FakeOllama(NAMES, notes={"account": "C대 VPN", "password": "C대 VPN"}))
    r = app.process("me", VPN, "", [])
    text = (vault_dir / r["path"]).read_text(encoding="utf-8")
    assert "ID : [[C대 VPN|<ACCOUNT-1>]]\nPW : [[C대 VPN|<PASSWORD-1>]]" in text and r["masked"] == 2
    note = (tmp_path / "private" / "C대 VPN.md").read_text(encoding="utf-8")
    assert "vpnadm7" in note and "Zx9!kkpw" in note and "ACCOUNT-1" not in note and "PASSWORD-1" not in note


def test_names_in_dictionary_do_not_touch_masked_places():
    from note_server.masking.mask import Masker, Secret, link_known

    known = [Secret("ACCOUNT-1", "account", "C대 VPN")]
    text = "ID: <ACCOUNT-1>, [[C대 VPN|<ACCOUNT-1>]]"
    assert Masker(known).mask(text) == text
    assert Masker().add(text, {"ACCOUNT-1": "account"}) == text
    assert link_known(text, known) == (text, 0)


def test_twice_masked_notes_are_repaired(vault, vault_dir, tmp_path):
    """예전에 자리표시자 이름이 비밀 노트에 적힌 것: 진짜 값을 되찾아 잇는다."""
    app, _ = _app(vault, tmp_path)
    r = app.process("me", VPN, "", [])
    rel, stem = vault_dir / r["path"], r["title"]
    # 고치기 전 서버가 남긴 모양
    mp = {"ACCOUNT-1": ("account", "vpnadm7"), "PASSWORD-1": ("password", "Zx9!kkpw"),
          "ACCOUNT-2": ("account", "ACCOUNT-1"), "PASSWORD-2": ("password", "PASSWORD-1")}
    app.flow.save_mapping(r["raw"], mp)
    app.private.add([("C대 VPN 계정", "account", "ACCOUNT-1", "계정"), ("C대 VPN 비번", "password", "PASSWORD-1", "비번")],
                    f"[[{stem}]]", "2026-12-31 13:03")

    def broken(t):
        return (t.replace("[[미분류|<ACCOUNT-1>]]", "<[[C대 VPN 계정|<ACCOUNT-2>]]>")
                .replace("[[미분류|<PASSWORD-1>]]", "<[[C대 VPN 비번|<PASSWORD-2>]]>"))

    bad = broken(rel.read_text(encoding="utf-8"))
    assert bad.count("-2>]]>") == 2
    rel.write_text(bad, encoding="utf-8")
    made = vault_dir / "10-notes" / "C대 VPN 접속 정보.md"
    made.parent.mkdir(exist_ok=True)
    made.write_text(f"---\ntype: memo\nsource: '[[{stem}]]'\n---\n\n- ID: <[[C대 VPN 계정|<ACCOUNT-2>]]>\n", encoding="utf-8")

    app.flow.tidy()
    text = rel.read_text(encoding="utf-8")
    assert "ID : [[C대 VPN 계정|<ACCOUNT-1>]]\nPW : [[C대 VPN 비번|<PASSWORD-1>]]" in text and "-2>" not in text
    assert "- ID: [[C대 VPN 계정|<ACCOUNT-1>]]\n" in made.read_text(encoding="utf-8")
    where = {s.value: s.note for s in app.private.secrets()}
    assert where["vpnadm7"] == "C대 VPN 계정" and where["Zx9!kkpw"] == "C대 VPN 비번"
    assert "ACCOUNT-1" not in where and "PASSWORD-1" not in where
    # 두 번째에는 할 일이 없다
    before = made.read_text(encoding="utf-8")
    assert app.flow.tidy() == {"dropped": 0, "moved": 0, "relinked": 0} and made.read_text(encoding="utf-8") == before


def test_name_in_dictionary_did_not_leak_to_other_notes(vault, vault_dir, tmp_path):
    """이름(ACCOUNT-1)이 사전에 있는 동안 들어온 다른 고객사 자료와 저장된 노트도 자기 비밀 노트로 돌아온다."""
    app, _ = _app(vault, tmp_path)
    a = app.process("me", VPN, "", [])
    b = app.process("me", "D대학교 서버\n\nID : dserv22\nPW : Qq7!plmn\n", "", [])
    store = app.private
    store.move("dserv22", "D대 서버", "계정", "2026-12-31 13:00")
    app.flow.save_mapping(a["raw"], {"ACCOUNT-1": ("account", "vpnadm7"), "PASSWORD-1": ("password", "Zx9!kkpw"),
                                     "ACCOUNT-2": ("account", "ACCOUNT-1")})
    # 두 번째 자료도 두 번 가려졌고, 이름이 이미 사전에 있어 첫 고객사 노트로 이어졌다
    app.flow.save_mapping(b["raw"], {"ACCOUNT-1": ("account", "dserv22"), "PASSWORD-1": ("password", "Qq7!plmn"),
                                     "ACCOUNT-2": ("account", "ACCOUNT-1")})
    store.add([("C대 VPN", "account", "ACCOUNT-1", "계정")], f"[[{a['title']}]]", "2026-12-31 13:03")
    for r in (a, b):
        p = vault_dir / r["path"]
        p.write_text(p.read_text(encoding="utf-8").replace("ID : [[미분류|<ACCOUNT-1>]]", "ID : <[[C대 VPN|<ACCOUNT-2>]]>"),
                     encoding="utf-8")
    # 맨 자리표시자가 있던 노트가 그사이 저장돼 엉뚱한 노트로 이어졌다
    other = vault_dir / "10-notes" / "D대 서버 접속.md"
    other.parent.mkdir(exist_ok=True)
    other.write_text(f"---\ntype: memo\nsource: '[[{b['title']}]]'\n---\n\n- ID: <[[C대 VPN|🔒계정]]>\n", encoding="utf-8")

    app.flow.tidy()
    assert "ID : [[C대 VPN|<ACCOUNT-1>]]" in (vault_dir / a["path"]).read_text(encoding="utf-8")
    assert "ID : [[D대 서버|<ACCOUNT-1>]]" in (vault_dir / b["path"]).read_text(encoding="utf-8")
    assert "- ID: [[D대 서버|<ACCOUNT-1>]]\n" in other.read_text(encoding="utf-8")
    where = {s.value: s.note for s in store.secrets()}
    assert where["vpnadm7"] == "C대 VPN" and where["dserv22"] == "D대 서버" and "ACCOUNT-1" not in where


def test_repaired_value_shared_with_another_customer(vault, vault_dir, tmp_path):
    """되찾은 비밀번호가 다른 고객사와 같은 값이면 그 고객사 노트로 잇지 않고 제 고객사 노트에도 적는다."""
    app, _ = _app(vault, tmp_path)
    app.private.add([("배재대학교 vpn 계정정보", "password", "Zx9!kkpw", "비밀번호")], "[[예전 노트]]", "2026-12-24 17:00")
    app.private.lock_values(["Zx9!kkpw"])  # 사람이 작업실에서 확인한 값
    r = app.process("me", "가톨릭대학교 VPN 접속정보\n\nID : vpnadm7\nPW : Zx9!kkpw\n", "", [])
    note = "가톨릭대학교 vpn 계정정보"
    app.private.remove(note)
    app.private.add([("가톨릭대학교 VPN 비밀번호", "password", "PASSWORD-1", "비번")], f"[[{r['title']}]]", "2026-12-31 13:03")
    app.flow.save_mapping(r["raw"], {**app.flow.load_mapping(r["raw"]), "PASSWORD-2": ("password", "PASSWORD-1")})
    p = vault_dir / r["path"]
    t = p.read_text(encoding="utf-8")
    old = f"[[{note}|<PASSWORD-1>]]"
    assert old in t
    p.write_text(t.replace(old, "<[[가톨릭대학교 VPN 비밀번호|<PASSWORD-2>]]>"), encoding="utf-8")
    app.flow.tidy()
    assert f"PW : {old}" in p.read_text(encoding="utf-8")
    assert app.private.homes()["zx9!kkpw"] == ["가톨릭대학교 vpn 계정정보", "배재대학교 vpn 계정정보"]
    # 한 번 고친 뒤 이름이 이미 사전에서 빠져 있어도(먼저 배포한 판이 고친 노트) 다시 맞춘다
    app.private.remove(note)
    app.flow.reconcile()
    assert "PW : [[배재대학교 vpn 계정정보|<PASSWORD-1>]]" in p.read_text(encoding="utf-8")
    app.flow.tidy()
    assert f"PW : {old}" in p.read_text(encoding="utf-8")
