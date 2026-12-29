"""녹음 듣기: 시간대별 글, 어림한 시각, 권한·인증, 형식 바꾸기, 노트 화면의 재생 칸."""

import pytest

from note_server.gateway.secret_lock import HOME, safe_next
from note_server.intake import listen, stt

from .test_secret_lock import _set, _unlock, web  # noqa: F401
from .test_stt import HEARD, SCRIPT, SttOllama, _setup, _wav

PHONE = "\n나  (00:01)\n네 지금. \n\n#김과장 & 나  (00:10)\n회의는\n10:30\n에 봐요 \n\n나 (01:07)\n네.\n"


def test_timed_lines_reads_both_phone_formats():
    got = listen.timed_lines(PHONE, 74)
    assert [(x["t"], x["who"]) for x in got] == [(1, "나"), (10, "김과장 & 나"), (67, "나")]
    assert "10:30" in got[1]["text"] and got[1]["text"].endswith("에 봐요")  # 말 속의 시각은 줄을 나누지 않는다
    got = listen.timed_lines("00:00\n예 선생님\n\n00:09\n외부링크 메뉴\n", 60)
    assert [(x["t"], x["text"]) for x in got] == [(0, "예 선생님"), (9, "외부링크 메뉴")]
    got = listen.timed_lines("화자 1 (00:01)\n가\n화자 2 1:00:09\n나", 4000)
    assert [(x["t"], x["who"]) for x in got] == [(1, "화자 1"), (3609, "화자 2")]
    assert listen.timed_lines("[00:00] 하나\n[00:46] 둘", 60)[1] == {"t": 46, "who": "", "text": "둘"}
    assert listen.timed_lines("시각이 없는 글\n그냥 메모", 60) == []


def test_guessed_lines_snap_to_pauses():
    one, two = "가나다라마바사아자차카타파하 가나다라마바사아자차카타파하 가나다.", "하나둘셋넷다섯여섯일곱여덟아홉열 하나둘셋넷다섯여섯일곱여덟아홉."
    levels = [500.0] * 50 + [0.0] * 10 + [500.0] * 50  # 10초 말하고 2초 쉬고 10초 말함
    got = listen.guess_lines(f"[00:00] {one} {two}", levels, 22)
    assert [x["text"] for x in got] == [one, two]
    assert got[0]["t"] == 0 and got[1]["t"] == 12
    assert listen.guess_lines("[00:00] " + one, [], 0)[0]["t"] == 0


def test_differences_shown_in_the_line():
    lines = [{"t": 0, "who": "나", "text": "외부링크 메뉴에서 로그인"}, {"t": 5, "who": "", "text": "네 견적은 삼백만 원으로 하시죠"}]
    got = listen.with_diffs(lines, "웹브링크 메뉴에서 로그인 네 견적은 이백만 원으로 하시죠")
    assert got[0]["parts"][0] == {"a": "외부링크", "b": "웹브링크"}
    assert any(isinstance(p, dict) and "삼백만" in p["a"] and "이백만" in p["b"] for p in got[1]["parts"])
    for x, y in zip(lines, got):  # 스크립트의 글은 빠지거나 겹치지 않는다
        assert "".join(p if isinstance(p, str) else p["a"] for p in y["parts"]) == x["text"]


@pytest.fixture
def call(vault, full, vault_dir, tmp_path):
    app, c, send = _setup(vault, tmp_path, SttOllama([HEARD]))
    audio = _wav((20, 1000))
    send(("통화.wav", audio), ("통화.txt", SCRIPT.encode("utf-16")))
    assert app.stt_run() == 1
    p, = (vault_dir / "00-inbox").glob("*.md")
    return app, c, vault.ref_of("00-inbox/" + p.name), audio, p


def test_audio_with_script_masked(call):
    _, c, n, audio, _ = call
    r = c.get("/collect/audio", params={"n": n})
    assert r.headers["cache-control"] == "no-store"
    it, = r.json()["items"]
    assert it["length"] == 20 and not it["guess"] and [x["t"] for x in it["lines"]] == [1, 9, 15]
    assert it["lines"][0]["who"] == "화자 1"
    assert "골뱅이" not in r.text and "ABC123" not in r.text and "<PASSWORD-1>" in r.text and "[[" not in r.text  # 글은 노트의 가린 글이다
    assert {"a": "이영희", "b": "이영이"} in [{k: v.replace(" 과장이고", "") for k, v in p.items()} for p in it["lines"][2]["parts"] if isinstance(p, dict)]
    f = c.get("/collect/audio/file", params={"n": n, "i": 0}, headers={"Range": "bytes=100-199"})
    assert f.status_code == 206 and f.content == audio[100:200] and f.headers["content-type"] == "audio/wav"
    assert "no-store" in f.headers["cache-control"]
    for q in ({"n": n, "i": 1}, {"n": n, "i": "-1"}, {"n": n}, {"n": "99999", "i": 0}):
        assert c.get("/collect/audio/file", params=q).status_code == 404


def test_audio_needs_login_and_own_raw(call, tmp_path):
    from starlette.testclient import TestClient
    app, c, n, _, p = call
    out = TestClient(app.app(), base_url="http://localhost")
    assert out.get("/collect/audio", params={"n": n}).status_code == 401
    assert out.get("/collect/audio/file", params={"n": n, "i": 0}).status_code == 401
    t = p.read_text(encoding="utf-8")
    rid = t.split("raw: ")[1].split("\n")[0].strip("'\"")
    p.write_text(t.replace(rid, "../../private"), encoding="utf-8")  # raw를 바꿔 다른 폴더를 가리켜도
    assert c.get("/collect/audio", params={"n": n}).status_code == 404


def test_recording_only_is_guessed_and_kept(vault, full, vault_dir, tmp_path):
    app, c, send = _setup(vault, tmp_path, SttOllama([HEARD]))
    send(("통화.wav", _wav((8, 1000), (2, 0), (10, 1000))))
    p, = (vault_dir / "00-inbox").glob("*.md")
    n = vault.ref_of("00-inbox/" + p.name)
    it, = c.get("/collect/audio", params={"n": n}).json()["items"]
    assert it["lines"] == [] and it["length"] == 20  # 받아쓰기 전에도 소리는 듣는다
    assert app.stt_run() == 1
    it, = c.get("/collect/audio", params={"n": n}).json()["items"]
    ts = [x["t"] for x in it["lines"]]
    assert it["guess"] and len(ts) > 1 and ts == sorted(ts) and ts[-1] < 20
    d, = (tmp_path / "raw").rglob(".listen")
    assert [x.name for x in d.iterdir()] == ["통화.wav.levels.json"]
    assert app._raw_source(d.parent.name)[1][0][0] == "통화.wav"  # 다시 검사할 때 섞이지 않는다


def test_unplayable_format_is_converted(tmp_path, monkeypatch):
    src = tmp_path / "통화.wav"
    src.write_bytes(_wav((3, 1000)))
    monkeypatch.setattr(listen, "_PLAYS", {"aac"})
    f, length = listen.ListenDesk()._listen_file(tmp_path, src)
    assert f == tmp_path / ".listen" / "통화.wav.m4a" and 2.8 < length < 3.3 and listen._probe(f)[1]
    (tmp_path / "깨짐.m4a").write_bytes(b"\x00" * 5000)
    with pytest.raises(stt.BadAudio):
        listen._probe(tmp_path / "깨짐.m4a")


def test_two_recordings_match_their_scripts(vault, full, vault_dir, tmp_path):
    a, b = "내일 점검 일정을 말씀드리려고 전화했습니다 오전에 갈게요", "저녁은 먹었어 오늘은 조금 늦을 것 같아 먼저 자"
    app, c, send = _setup(vault, tmp_path, SttOllama([a, b]))
    send(("통화 1.wav", _wav((5, 1000))), ("통화 2.wav", _wav((6, 1000))),
         ("통화 2.txt", f"나 (00:02)\n{b}\n".encode()), ("통화 1.txt", f"나 (00:01)\n{a}\n".encode()))
    assert app.stt_run() == 1
    p, = (vault_dir / "00-inbox").glob("*.md")
    one, two = c.get("/collect/audio", params={"n": vault.ref_of("00-inbox/" + p.name)}).json()["items"]
    assert (one["length"], one["lines"][0]["t"], one["lines"][0]["parts"][0][:2]) == (5, 1, "내일")
    assert (two["length"], two["lines"][0]["t"], two["lines"][0]["parts"][0][:2]) == (6, 2, "저녁")


def test_note_page_card_and_lock(web, vault, vault_dir, tmp_path):  # noqa: F811
    c, w, _ = web
    rid = "20261224-103216-cd1945"
    d = tmp_path / "raw" / "2026" / "12" / rid
    d.mkdir(parents=True)
    (d / "통화.wav").write_bytes(_wav((2, 1000)))
    (vault_dir / "00-inbox").mkdir(exist_ok=True)
    made = sorted(p for p in vault_dir.rglob("*.md") if p.relative_to(vault_dir).parts[0][:1] in "2345")[0]
    (vault_dir / "00-inbox" / "통화.md").write_text(
        f"---\ntype: inbox\nstatus: done\nraw: {rid}\nnumber: 901\nnotes:\n- '[[{made.stem}]]'\n---\n\n"
        "## 녹음 받아쓰기: 통화.wav\n\n~~~text\n[00:00] 네 안녕하세요\n~~~\n", encoding="utf-8")
    vault.index.sync()
    page = c.get("/notes/n/901")
    assert 'class="rec" data-n="901"' in page.text and "media-src 'self'" in page.headers["content-security-policy"]
    other = c.get("/notes/open", params={"title": made.stem}).text
    assert 'class="rec" data-n="901"' in other and "<small>통화</small>" in other
    assert w.get("/collect/audio?n=901").json()["items"][0]["length"] == 2
    _set(c, "password")  # 비밀 노트 인증을 켜면 녹음도 인증한 뒤에만
    assert w.get("/collect/audio?n=901").status_code == 423 and w.get("/collect/audio/file?n=901&i=0").status_code == 423
    from .test_mfa import PW
    _unlock(c, "password", password=PW)
    assert w.get("/collect/audio/file?n=901&i=0").status_code == 200


def test_unlock_returns_to_note():
    assert safe_next("/notes/n/12?orig=1") == "/notes/n/12?orig=1"
    assert safe_next("/notes/n/../../review/logout") == HOME
