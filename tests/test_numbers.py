import shutil
import subprocess

import pytest

from note_server.core.errors import NoteError
from note_server.core.numbers import number_ref, read_number, with_number
from note_server.core.vault import Vault

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS


def test_number_helpers():
    assert [number_ref(x) for x in ("#12", "12", "12번", "No.12", "노트 7번", " #3 ")] == [12, 12, 12, 12, 7, 3]
    assert [number_ref(x) for x in ("A사", "#0", "12a", "", "2026-12-01")] == [None] * 5
    t = "---\ntype: hub\nstatus: verified\n---\n\n본문\n"
    assert with_number(t, 5) == "---\ntype: hub\nnumber: 5\nstatus: verified\n---\n\n본문\n"
    assert with_number(with_number(t, 5), 9) == "---\ntype: hub\nnumber: 9\nstatus: verified\n---\n\n본문\n"
    assert read_number(with_number(t, 5)) == 5 and read_number(t) is None
    assert with_number("그냥 글\n", 2) == "---\nnumber: 2\n---\n\n그냥 글\n"
    assert with_number("---\nstatus: x\n---\n", 3).startswith("---\nnumber: 3\nstatus: x\n---")


def test_existing_notes_get_numbers_on_start(vault):
    nums = {r["path"]: r["number"] for r in vault.index.list()}
    assert sorted(nums.values()) == [1, 2, 3, 4]  # 비밀 노트는 번호가 없다
    secret = (vault.root / "80-private" / "A사 운영 WAS 1 접속.md").read_text(encoding="utf-8")
    assert "number" not in secret
    hub = (vault.root / "30-hubs" / "데이터베이스.md").read_text(encoding="utf-8")
    assert hub.startswith("---\ntype: hub\nnumber: ") and hub.endswith("데이터베이스 허브\n")  # 서식 그대로
    log = subprocess.run(["git", "-C", str(vault.root), "log", "--oneline"], capture_output=True, text=True).stdout
    assert "노트 번호 채우기: 4개" in log
    status = subprocess.run(["git", "-C", str(vault.root), "status", "--porcelain"],
                            capture_output=True, text=True).stdout
    assert ".md" not in status  # 번호를 넣은 노트는 모두 커밋됨


def test_new_notes_and_lookup_by_number(vault, full, tmp_path):
    r = vault.create(full, type="howto", title="Oracle 덤프 이관", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    assert r["number"] == 5
    t = vault.create(full, type="task", title="A사 점검", properties={"due": "2026-12-20"}, sections={"내용": "x"})
    assert t["number"] == 6  # 일정도 같은 번호 체계
    assert vault.read("#5")["title"] == "Oracle 덤프 이관"
    assert vault.read("5번")["number"] == 5
    v = vault.read("#5")["version"]
    vault.append_section(full, path="#5", base_hash=v, section="참고", content="추가")
    assert "추가" in vault.read("#5")["body"]
    assert vault.read("#5")["number"] == 5  # 고쳐도 번호는 그대로
    vault.update_task(full, task="#6", state="done")
    assert vault.read("A사 점검")["properties"]["state"] == "done"
    with pytest.raises(NoteError) as e:
        vault.read("#99")
    assert e.value.code == "not_found"
    res = vault.search("#5")
    assert res["count"] == 1 and res["results"][0]["number"] == 5
    # 다시 열어도 번호가 바뀌지 않고, 지운 번호는 다시 쓰지 않는다
    (vault.root / r["path"]).unlink()
    v2 = Vault(vault.root, tmp_path / "index2.sqlite3", sync_interval=0)
    assert v2.create(full, type="howto", title="다른 절차", properties=HOWTO_PROPS,
                     sections=HOWTO_SECTIONS)["number"] == 7


def test_copied_file_gets_new_number(vault, tmp_path):
    src = vault.root / "30-hubs" / "데이터베이스.md"
    import time

    time.sleep(0.01)
    shutil.copy(src, vault.root / "30-hubs" / "데이터베이스 사본.md")
    no = read_number(src.read_text(encoding="utf-8"))
    Vault(vault.root, tmp_path / "index3.sqlite3", sync_interval=0)
    copy_no = read_number((vault.root / "30-hubs" / "데이터베이스 사본.md").read_text(encoding="utf-8"))
    assert read_number(src.read_text(encoding="utf-8")) == no and copy_no == 5


def test_system_write_keeps_number(vault):
    rel = "00-inbox/2026-12-17 0900 메모.md"
    vault.system_write(rel, "---\ntype: inbox\nstatus: new\n---\n\n메모\n", "me", "수집", expect=None)
    text = (vault.root / rel).read_text(encoding="utf-8")
    no = read_number(text)
    assert no == 5
    vault.system_write(rel, "---\ntype: inbox\nstatus: done\n---\n\n메모\n", "me", "처리", expect=None)
    assert read_number((vault.root / rel).read_text(encoding="utf-8")) == no
