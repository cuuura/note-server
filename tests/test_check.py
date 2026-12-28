"""확인 대기: 로컬 AI 1차 정리, 사람이 정리를 누르기 전에는 외부 AI에게 닫힘, 고치기·더 가리기·버리기."""

import asyncio
import json
import re

import pytest
from mcp.client import Client
from starlette.testclient import TestClient

from note_server.core.errors import NoteError
from note_server.gateway.mcp_app import build
from note_server.intake.check import key_of
from note_server.masking.llm import LocalChecker

from .test_gateway import _payload, _settings
from .test_intake import PW, _app
from .test_migrate import FakeOllama, _Resp

PROJECT = "A사 차세대 시스템 구축"
LONG = "장애 노트로 정리해줘\n" + "\n".join(f"{i}번째 줄: A사 김가람 부장이 로그인 오류 확인을 요청함" for i in range(8))


class Digest(FakeOllama):
    def __init__(self, item, **kw):
        super().__init__(**kw)
        self.item = item

    def __call__(self, req, timeout=None):
        if req.data and not self.down:
            body = json.loads(req.data)
            fields = body["format"]["properties"]["items"]["items"]["properties"]
            if "summary" in fields or "point" in fields:
                self.seen.append(body["messages"][0]["content"])
                item = {"point": "요점"} if "point" in fields else self.item
                return _Resp({"message": {"content": json.dumps({"items": [item] if item else []})}})
        return super().__call__(req, timeout)


ITEM = {"title": "A사 로그인 오류 확인 요청", "summary": ["하나", "둘", "셋", "넷"], "kind": "요청·장애",
        "projects": [PROJECT, "지어낸 프로젝트"], "todos": [{"text": "오류 확인", "due": "2026-12-28"}, {"text": "회신", "due": "곧"}],
        "sender": "김가람 부장", "channel": "메일", "instruction": "장애 노트로 정리해줘"}


def _start(vault, tmp_path, item=ITEM, **kw):
    app, _ = _app(vault, tmp_path)
    fake = Digest(item, **kw)
    app.checker = LocalChecker("http://127.0.0.1:11434", "m", opener=fake)
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": "me", "password": PW})
    return app, fake, c


def _key(vault, rel):
    return key_of(vault.read(rel)["properties"]["raw"])


def _csrf(c):
    return re.search(r'data-csrf="([^"]+)"', c.get("/collect/check").text).group(1)


def test_digest_then_approve(vault, full, tmp_path):
    app, _, c = _start(vault, tmp_path)
    rel = app.process("me", LONG, "", [])["path"]
    assert "요약하는 중" in c.get("/collect/check").text
    assert app.check_run() == 1 and app.check_run() == 0
    card = app._card(vault.read(rel)["properties"]["raw"])
    assert card["project"] == PROJECT and card["summary"] == ["하나", "둘", "셋"]  # 목록에 없는 이름은 버린다
    assert [t["due"] for t in card["todos"]] == ["2026-12-28", ""] and card["order"] == "장애 노트로 정리해줘"
    page = c.get("/collect/check").text
    assert "A사 로그인 오류 확인 요청" in page and "할 일 2건" in page and "메일 · 김가람 부장" in page
    n = vault.read(rel)
    assert n["properties"]["status"] == "check" and "넣은 글" in n["sections"] and "지시" not in n["sections"]
    assert c.post("/collect/check", data={"csrf": "x", "action": "approve", "id": _key(vault, rel)}).status_code == 403
    r = c.post("/collect/check", data={"csrf": _csrf(c), "action": "approve", "id": _key(vault, rel)})
    assert f"#{n['number']} 노트를" in r.text and 'class="ckc"' not in r.text
    n = vault.read(rel)
    p, body = n["properties"], n["body"]
    assert p["status"] == "new" and p["confirmed_by"] == "me" and p["project"] == f"[[{PROJECT}]]"
    assert body.lstrip().startswith("## 확인한 내용") and "오류 확인 (기한 2026-12-28)" in body and "지시: 장애 노트로" in body
    st = c.get("/collect/status").text
    assert "정리할 차례 1건" in st and "요청문 복사" in st
    # 확인한 뒤 AI 재검토로 원본부터 다시 써도 확인한 내용은 남는다
    app.recheck_inbox("me", rel)
    n = vault.read(rel)
    assert n["properties"]["status"] == "new" and n["body"].count("## 확인한 내용") == 1


def test_pc_off_then_back(vault, full, tmp_path):
    app, fake, c = _start(vault, tmp_path, down=True)
    rel = app.process("me", LONG, "", [])["path"]
    assert app.check_run() == 0
    page = c.get("/collect/check").text
    assert "AI 검사 전" in page and "PC가 꺼져 있어" in page and "data-live" not in page
    fake.down = False
    assert app.check_run() == 1
    assert vault.read(rel)["properties"]["ai_check"] == "ok" and "요청·장애" in c.get("/collect/check").text


def test_digest_gives_up(vault, full, tmp_path):
    app, _, c = _start(vault, tmp_path, item=None)
    rel = app.process("me", LONG, "", [])["path"]
    for _ in range(5):
        assert app.check_run() == 0
    page = c.get("/collect/check").text
    assert "요약 실패" in page and "data-live" not in page
    assert app.check_approve("me", [_key(vault, rel)]) and vault.read(rel)["properties"]["status"] == "new"  # 그래도 맡길 수 있다


def test_long_material_goes_in_parts(vault, full, tmp_path):
    app, fake, _ = _start(vault, tmp_path)
    app.process("me", "\n".join(f"{i} 긴 회의 내용입니다" for i in range(900)), "", [])
    fake.seen.clear()
    assert app.check_run() == 1
    assert len(fake.seen) > 2 and "요점" in fake.seen[-1] and all(len(s) < 9000 for s in fake.seen)


def test_edit_mask_more_and_recheck(vault, full, vault_dir, tmp_path):
    app, _, c = _start(vault, tmp_path, item={**ITEM, "title": "Kestrel 점검", "summary": ["10.9.9.9 옆의 Kestrel 확인"]})
    rel = app.process("me", "Kestrel 배치 점검\n서버 10.9.9.9 에서 kestrel을 돌린다\n" + LONG, "", [])["path"]
    assert "Kestrel" in rel and app.check_run() == 1
    key, csrf = _key(vault, rel), _csrf(c)
    base = {"csrf": csrf, "action": "edit", "id": key, "title": "Kestrel 점검", "kind": "메모", "project": "", "todo": ["1"],
            "order": "서버 10.8.8.8 도 적어 줘", "mask_kind": "password"}
    r = c.post("/collect/check", data={**base, "mask": "없는값"})
    assert r.status_code == 400 and "그 값이 없어요" in r.json()["error"]
    assert c.post("/collect/check", data={**base, "mask": "Kestrel"}).status_code == 200
    assert not (vault_dir / rel).exists()
    new = next((vault_dir / "00-inbox").glob("*.md"))
    raw = str(vault.read(new.stem)["properties"]["raw"])
    card = app._card(raw)
    assert card["kind"] == "메모" and [t["text"] for t in card["todos"]] == ["회신"] and "todos" in card["edited"]
    everything = new.name + new.read_text(encoding="utf-8") + json.dumps({**card, "masks": []}, ensure_ascii=False)
    assert "kestrel" not in everything.lower() and "10.8.8.8" not in everything and "10.9.9.9" not in everything
    assert "<IP-2>" in card["order"] and "<PASSWORD-1>" in card["title"]  # 노트와 이어지는 번호
    secret = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "private").glob("*.md"))
    assert "Kestrel" in secret and "10.8.8.8" in secret
    # 원본부터 다시 가려도 새지 않고, 1차 정리의 번호가 같은 값을 가리킨다
    app.recheck_inbox("me", new.stem)
    card, mp = app._card(raw), app.flow.load_mapping(raw)
    ph = re.search(r"<(IP-\d+)>", card["order"]).group(1)
    assert mp[ph][1] == "10.8.8.8" and "kestrel" not in new.read_text(encoding="utf-8").lower()
    assert app.check_run() == 1 and app._card(raw)["kind"] == "메모"  # 사람이 고친 칸은 다시 요약해도 그대로
    app.check_approve("me", [key])
    text = new.read_text(encoding="utf-8")
    assert "kestrel" not in text.lower() and "|<PASSWORD-1>]]" in text.split("## 넣은 글")[0]


def test_drop_and_original(vault, full, tmp_path):
    app, _, c = _start(vault, tmp_path)
    rel = app.process("me", LONG, "", [])["path"]
    key = _key(vault, rel)
    assert "3번째 줄" in c.get("/collect/check", params={"orig": key}).text
    r = c.post("/collect/check", data={"csrf": _csrf(c), "action": "drop", "id": key})
    assert "휴지통" in r.text and 'class="ckc"' not in r.text and vault.trash()[0]["path"] == rel
    with pytest.raises(NoteError):
        app.check_edit("me", key, {})
    assert TestClient(app.app(), base_url="http://localhost").get("/collect/check").status_code == 401


def test_closed_to_agents_until_approved(vault, vault_dir, full, tmp_path):
    app, _, _ = _start(vault, tmp_path)
    rel = app.process("me", LONG, PROJECT, [])["path"]
    no = vault.read(rel)["number"]
    server = build(_settings(vault_dir, tmp_path, local_agent="tester", local_grade="full"))

    async def look():
        async with Client(server) as c:
            async def call(tool, **kw):
                return _payload(await c.call_tool(tool, kw))
            return (await call("search", query="", type="inbox"), await call("search", query=f"#{no}"),
                    await call("search", query="김가람", status="check"), await call("read_note", note=f"#{no}"),
                    await call("read_note", note=PROJECT))

    *found, note, project = asyncio.run(look())
    assert [f["count"] for f in found] == [0, 0, 0]
    assert note["ok"] is False and "body" not in note and "확인 대기" in json.dumps(note, ensure_ascii=False)
    assert rel not in project["backlinks"]
    with pytest.raises(NoteError):
        vault._inbox_refs([f"#{no}"])
    app.check_approve("me", [_key(vault, rel)])
    found, by_no, _, note, project = asyncio.run(look())
    assert found["count"] == by_no["count"] == 1 and "김가람" in note["body"] and rel in project["backlinks"]


def test_approve_note_with_crlf(vault, full, tmp_path):
    """웹 입력창에 붙여 넣은 글(CRLF)이 그대로 저장된 예전 노트도 정리되고, 새로 넣는 글은 LF로 저장한다."""
    app, _, c = _start(vault, tmp_path)
    text = LONG.replace("\n", "\r\n")
    old = app.process("me", text, "", [])["path"]  # 예전처럼 줄바꿈을 고치지 않고 저장
    assert b"\r\n" in (vault.root / old).read_bytes()
    app.check_run()
    r = c.post("/collect/check", data={"csrf": _csrf(c), "action": "approve", "id": _key(vault, old)})
    assert "이미 정리" not in r.text and vault.read(old)["properties"]["status"] == "new"
    raw = (vault.root / old).read_bytes()
    assert b"\r" not in raw and "7번째 줄".encode() in raw
    c.post("/collect", data={"csrf": re.search(r'name="csrf" value="([^"]+)"', c.get("/collect").text).group(1),
                                    "memo": text.replace("장애", "회의"), "kind": "note"},
           files=[("files", ("로그.txt", "가\r\n나".encode(), "text/plain"))])
    [(rel, *_)] = app._check_notes()
    assert b"\r" not in (vault.root / rel).read_bytes()


def test_approve_says_when_note_changed(vault, full, tmp_path, monkeypatch):
    app, _, c = _start(vault, tmp_path)
    rel = app.process("me", LONG, "", [])["path"]
    csrf, key = _csrf(c), _key(vault, rel)
    monkeypatch.setattr(vault, "system_write", lambda *a, **k: False)
    r = c.post("/collect/check", data={"csrf": csrf, "action": "approve", "id": key})
    assert "1건은 그사이 자료가 바뀌어" in r.text and "이미 정리" not in r.text
