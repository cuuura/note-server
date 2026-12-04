import re

from starlette.testclient import TestClient

from note_server.config import Settings
from note_server.core.errors import Problems
from note_server.gateway.accounts import Accounts
from note_server.intake.app import IntakeApp
from note_server.masking.mask import Secret, mask

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

PW = "correct horse battery"


def test_mask_dictionary_and_formats():
    secrets = [Secret("10.20.3.15", "ip", "A사 WAS 1 접속정보"), Secret("appadmin", "account", "A사 WAS 1 접속정보")]
    text = "10.20.3.15 에 appadmin 으로 접속. 10.9.9.9 도 봄. password=Abc123! 메일 a@b.co 다시 10.9.9.9"
    m = mask(text, secrets)
    assert "[[A사 WAS 1 접속정보|<IP-1>]]" in m.text and "[[A사 WAS 1 접속정보|<ACCOUNT-1>]]" in m.text
    assert m.text.count("<IP-2>") == 2  # 같은 값은 같은 번호
    assert "Abc123" not in m.text and "<PASSWORD-1>" in m.text and "<EMAIL-1>" in m.text
    assert m.new_values == [("ip", "10.9.9.9")] and m.passwords == [1]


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
    unsorted = (tmp_path / "private" / "미분류.md").read_text(encoding="utf-8")
    assert "10.1.1.1" in unsorted
    pending = (tmp_path / "private" / "등록 대기.md").read_text(encoding="utf-8")
    assert "s3cret" not in pending and "3번째 줄" in pending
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
