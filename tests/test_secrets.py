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
