import io
import json
import zipfile

from note_server.masking.llm import CheckFailed, LocalChecker

from .test_intake import _app


class FakeOllama:
    """/api/chat에 정해진 답을 주는 가짜 로컬 모델.
    answers: 찾을 값 -> 종류, notes: 종류 -> 비밀 노트 이름(분류), drop: 재검사에서 뺄 값."""

    def __init__(self, answers=None, down=False, notes=None, drop=(), tell=None):
        self.tell = tell or {}  # 다시 물었을 때: 값 -> (종류, 근거, 이름)
        self.answers = answers or {}
        self.notes = notes or {}
        self.drop = set(drop)
        self.down = down
        self.seen = []

    def __call__(self, req, timeout=None):
        if self.down:
            raise OSError("connection refused")
        if req.full_url.endswith("/api/tags"):
            return _Resp({"models": []})
        body = json.loads(req.data)
        text = body["messages"][0]["content"]
        self.seen.append(text)
        fields = body["format"]["properties"]["items"]["items"]["properties"]
        if "placeholder" in fields:  # 분류
            import re

            part = text.split("분류할 자리:")[1].split("텍스트:")[0]
            items = [{"placeholder": ph, "note": self.notes.get(kind, ""), "label": f"{kind} 값"}
                     for ph, kind in re.findall(r"<([A-Z]+-\d+)> \((\w+)\)", part)]
        elif "evidence" in fields:  # 헷갈린 값 하나 다시 묻기
            k, ev, lb = self.tell.get(text.split("값: ")[1].split("\n")[0], ("other", "", ""))
            items = [{"kind": k, "evidence": ev, "label": lb}]
        elif "id" in fields:  # 재검사
            items = []
            for line in text.split("목록:")[1].splitlines():
                if "|" in line:
                    n, rest = line.split(".", 1)
                    if rest.split("|")[1].strip() in self.drop:
                        items.append({"id": int(n), "reason": "제품 이름"})
        else:
            items = [{"value": v, "kind": k} for v, k in self.answers.items() if v in text]
            items.append({"value": "지어낸값1234", "kind": "password"})  # 텍스트에 없는 값은 버려야 함
        return _Resp({"message": {"content": json.dumps({"items": items})}})


class _Resp:
    status = 200

    def __init__(self, data):
        self.data = json.dumps(data).encode()

    def read(self):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_checker_ignores_invented_values():
    fake = FakeOllama({"Tiger#2024": "password"})
    r = LocalChecker("http://pc:11434", "m", opener=fake).find("암호는 Tiger#2024 입니다")
    assert r == {"Tiger#2024": "password"}


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, t in files.items():
            z.writestr(n, t)
    return buf.getvalue()


def test_import_masks_with_ai_and_holds_when_down(vault, vault_dir, tmp_path):
    app, s = _app(vault, tmp_path)
    fake = FakeOllama({"Tiger#2024": "password"}, notes={"password": "A사 학사 DB"})
    app.checker = LocalChecker("http://pc:11434", "m", opener=fake)
    data = _zip({
        "A사/DB 접속.md": "---\ntags: [db]\n---\n# DB\n10.20.3.15 에 appadmin 으로. SID orcl19, 암호 Tiger#2024\n",
        "A사/그림.png": b"\x89PNG",
        "../밖.md": "나가면 안 됨",
    })
    from note_server.intake.migrate import unpack

    entries, _ = unpack([("old.zip", data)])
    assert {e[0] for e in entries} == {"A사/DB 접속.md", "A사/그림.png"}
    state = app.queue.add("me", "", entries)
    assert app.queue.run_pending(app.handle_import) == 1
    done = [it for it in app.queue.batches()[0]["items"] if it["status"] == "done"]
    assert len(done) == 1
    text = (vault_dir / done[0]["inbox"]).read_text(encoding="utf-8")
    for leak in ("10.20.3.15", "appadmin", "Tiger#2024"):
        assert leak not in text
    assert "SID orcl19" in text  # DB 이름은 가리지 않는다
    assert "[[A사 WAS 1 접속정보|<IP-1>]]" in text and "ai_check: ok" in text and "원래 위치는 `A사/DB 접속.md`" in text
    assert "[[A사 학사 DB|<PASSWORD-1>]]" in text
    assert all("10.20.3.15" not in t and "Tiger#2024" not in t for t in fake.seen[1:])  # 분류에는 값을 안 보낸다
    db = (tmp_path / "private" / "A사 학사 DB.md").read_text(encoding="utf-8")
    assert "Tiger#2024" in db and "type: secret" in db
    raw = tmp_path / "raw" / "import" / state["id"] / "files" / "A사" / "DB 접속.md"
    assert b"Tiger#2024" in raw.read_bytes()

    # AI가 꺼져 있으면 보류, 볼트에 안 들어감. 다시 시도하면 처리
    before = len(list((vault_dir / "00-inbox").glob("*.md")))
    app.checker = LocalChecker("http://pc:11434", "m", opener=FakeOllama(down=True))
    st2 = app.queue.add("me", "", [("x.md", "암호 Tiger#2024".encode()), ("y.md", b"hello")])
    app.queue.run_pending(app.handle_import)
    items = next(b for b in app.queue.batches() if b["id"] == st2["id"])["items"]
    assert [it["status"] for it in items] == ["held", "held"]
    assert len(list((vault_dir / "00-inbox").glob("*.md"))) == before
    app.checker = LocalChecker("http://pc:11434", "m", opener=fake)
    assert app.queue.retry(st2["id"]) == 2
    app.queue.run_pending(app.handle_import)
    items = next(b for b in app.queue.batches() if b["id"] == st2["id"])["items"]
    assert [it["status"] for it in items] == ["done", "done"]


def test_checker_down_raises():
    try:
        LocalChecker("http://pc:11434", "m", opener=FakeOllama(down=True)).find("abc")
        raise AssertionError
    except CheckFailed:
        pass


def test_import_page_upload(vault, tmp_path):
    import re

    from starlette.testclient import TestClient

    from .test_intake import PW

    app, _ = _app(vault, tmp_path)
    app.checker = LocalChecker("http://pc:11434", "m", opener=FakeOllama())
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": "me", "password": PW})
    page = c.get("/collect/import").text
    assert "로컬 AI 연결됨" in page
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/collect/import", data={"csrf": token, "project": ""},
               files=[("files", ("a.md", "내용".encode())), ("files", ("b.md", "내용2".encode()))])
    assert "노트 2건을 받았습니다" in r.text and "대기 2" in r.text
