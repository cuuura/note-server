"""녹음 받아쓰기: 조각내기, 대기·이어 하기, 가리기, 휴대폰 스크립트와 대조."""

import dataclasses
import io
import json
import random
import re
import urllib.error
import wave
from array import array

from starlette.testclient import TestClient

from note_server.intake import stt
from note_server.masking.llm import LocalChecker

from .test_intake import PW, _app
from .test_migrate import FakeOllama, _Resp

MODEL = "stt-model"


def _wav(*parts):
    """(초, 크기) 조각을 이은 WAV."""
    rnd = random.Random(1)
    noise = [rnd.randint(-1000, 1000) for _ in range(16000)]
    pcm = array("h")
    for sec, amp in parts:
        one = array("h", [n * amp // 1000 for n in noise])
        for _ in range(sec):
            pcm.extend(one)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


class SttOllama(FakeOllama):
    def __init__(self, texts, has_model=True, **kw):
        super().__init__(**kw)
        self.texts, self.has_model, self.pulled, self.calls = list(texts), has_model, [], 0
        self.fail_at = None

    def __call__(self, req, timeout=None):
        if self.down:
            raise OSError("connection refused")
        body = json.loads(req.data) if req.data else {}
        if req.full_url.endswith("/api/show"):
            if not self.has_model:
                raise urllib.error.HTTPError(req.full_url, 404, "x", {}, io.BytesIO(b'{"error":"not found"}'))
            return _Resp({"details": {}})
        if req.full_url.endswith("/api/pull"):
            self.pulled.append(body["model"])
            self.has_model = True
            return _Resp({"status": "success"})
        if body.get("model") == MODEL:
            assert body["messages"][0]["images"]
            self.calls += 1
            if self.calls == self.fail_at:
                raise OSError("PC off")
            return _Resp({"message": {"content": "language Korean<asr_text>" + self.texts.pop(0)}})
        return super().__call__(req, timeout)


def _setup(vault, tmp_path, fake):
    app, _ = _app(vault, tmp_path)
    app.settings = dataclasses.replace(app.settings, stt_model=MODEL)
    app.checker = LocalChecker("http://127.0.0.1:11434", "m", opener=fake)
    c = TestClient(app.app(), base_url="http://localhost")
    c.post("/collect/login", data={"username": "me", "password": PW})
    token = re.search(r'name="csrf" value="([^"]+)"', c.get("/collect").text).group(1)

    def send(*files, memo=""):
        r = c.post("/collect", data={"csrf": token, "memo": memo}, files=[("files", f) for f in files])
        assert "넣었습니다" in r.text
        return r.text

    return app, c, send


def _note(vault_dir):
    p, = (vault_dir / "00-inbox").glob("*.md")
    return p.read_text(encoding="utf-8")


def test_chunks_cut_at_quiet_and_skip_silence(tmp_path):
    p = tmp_path / "a.wav"
    p.write_bytes(_wav((45, 1000), (2, 0), (40, 1000), (60, 0)))
    got = list(stt.chunks(p))
    assert got[0][0] == 0 and 45 <= got[1][0] <= 47  # 조용한 곳에서 잘렸다
    assert got[0][1] and got[1][1] and got[-1][1] is None  # 끝의 침묵은 보내지 않는다
    for _, w in got:
        if w:
            with wave.open(io.BytesIO(w)) as f:
                assert f.getframerate() == 16000 and f.getnframes() <= 55 * 16000
    p.write_bytes(b"not audio")
    try:
        list(stt.chunks(p))
        raise AssertionError
    except stt.BadAudio:
        pass
    assert stt.clean("language Korean<asr_text>네 " + "감사합니다 " * 40 + "<|im_end|>") == "네 감사합니다 …"


def test_recording_only_waits_then_fills_masked(vault, full, vault_dir, tmp_path):
    fake = SttOllama(["다음 주에 점검 갈게요. 비밀번호는 에이비씨 일이삼 골뱅이예요.", "서버는 10.9.9.9에서 돌아요."], has_model=False)
    app, c, send = _setup(vault, tmp_path, fake)
    assert "PC에서 받아써서" in send(("통화.wav", _wav((45, 1000), (2, 0), (30, 1000))))
    t = _note(vault_dir)
    assert "status: waiting" in t and "stt: waiting" in t and "받아쓰는 중" in t
    fake.down = True  # PC가 꺼져 있으면 기다린다
    assert app.stt_run() == 0 and "꺼져 있어요" in c.get("/collect/status").text
    fake.down, fake.fail_at = False, 2  # 둘째 조각에서 PC가 꺼졌다가
    assert app.stt_run() == 0 and fake.pulled == [MODEL]
    assert app.stt_run() == 1 and fake.calls == 3  # 첫 조각은 다시 하지 않는다
    t = _note(vault_dir)
    assert "status: check" in t and "stt: done" in t and "## 녹음 받아쓰기: 통화.wav" in t and "[00:00] 다음 주에 점검" in t
    assert "골뱅이" not in t and "10.9.9.9" not in t and "받아쓰는 중" not in t
    assert app.stt_run() == 0 and "받아쓰는 중" not in c.get("/collect/status").text


SCRIPT = ("화자 1 (00:01)\n안녕하세요 김부장님 다음 주 화요일에 A사 점검 갈게요\n화자 2 (00:09)\n네 서버 비밀번호는 에이비씨 일이삼 골뱅이예요\n"
          "화자 1 (00:15)\n담당자는 이영희 과장이고 견적은 삼백만 원으로 하시죠 그럼 자료 정리해서 메일로 보내 드리겠습니다\n")
HEARD = ("안녕하세요 김부장님, 다음 주 화요일에 A사 점검 갈게요. 네 서버 비번호는 ABC123@예요. "
         "담당자는 이영이 과장이고 견적은 삼백만원으로 하시죠. 그럼 자료 정리해서 메일로 보내 드리겠습니다.")


def test_script_and_recording_compared(vault, full, vault_dir, tmp_path):
    app, _, send = _setup(vault, tmp_path, SttOllama([HEARD]))
    send(("통화.wav", _wav((20, 1000))), ("통화.txt", SCRIPT.encode("utf-16")))
    assert app.stt_run() == 1
    t = _note(vault_dir)
    diff = t.split("## 스크립트와 녹음이 다르게 적힌 곳")[1].split("\n## ")[0]
    assert "이영희" in diff and "이영이" in diff and "[00:00]" in diff
    assert "삼백만" not in diff and "화요일" not in diff  # 띄어쓰기만 다르거나 같은 곳은 빼고
    assert "ABC123" not in t and "골뱅이" not in t  # 한쪽에서만 가린 값도 양쪽 다 가린다
    secret = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "private").glob("*.md"))
    assert "ABC123@" in secret


def test_script_released_when_pc_stays_off(vault, full, vault_dir, tmp_path):
    fake = SttOllama([HEARD])
    app, _, send = _setup(vault, tmp_path, fake)
    send(("통화.wav", _wav((20, 1000))), ("통화.txt", (SCRIPT * 2).encode()))
    fake.down = True
    app.stt_run()
    assert "status: waiting" in _note(vault_dir)
    app._stt_release(after=0)
    assert "status: check" in _note(vault_dir) and "stt: later" in _note(vault_dir)
    fake.down = False
    assert app.stt_run() == 1 and "stt: done" in _note(vault_dir)


def test_broken_recording_and_off(vault, full, vault_dir, tmp_path):
    app, _, send = _setup(vault, tmp_path, SttOllama([]))
    send(("통화.m4a", b"\x00" * 5000))
    assert app.stt_run() == 1
    assert "stt: failed" in _note(vault_dir) and "받아쓰지 못함" in _note(vault_dir) and "status: check" in _note(vault_dir)
    assert not list((tmp_path / "raw" / ".stt").glob("*.json"))


def test_cancel_transcription(vault, full, vault_dir, tmp_path):
    fake = SttOllama(["하나", "둘", "셋"])
    app, c, send = _setup(vault, tmp_path, fake)
    send(("통화.wav", _wav((45, 1000), (2, 0), (30, 1000))))
    page = c.get("/collect/status").text
    assert "받아쓰기 취소" in page
    rid = re.search(r'value="stop"><input type="hidden" name="id" value="([^"]+)"', page).group(1)
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    real = app.checker.transcribe

    def stop_midway(wav, model):  # 첫 조각을 받아쓰는 동안 취소를 누른다
        c.post("/collect/queue", data={"csrf": token, "action": "stop", "id": rid})
        return real(wav, model)

    app.checker.transcribe = stop_midway
    assert app.stt_run() == 0 and fake.calls == 1
    t = _note(vault_dir)
    assert "status: check" in t and "stt: canceled" in t and "받아쓰기를 취소함" in t and "하나" not in t
    assert list((tmp_path / "raw").rglob("통화.wav")) and not list((tmp_path / "raw" / ".stt").glob("*.json"))


def test_only_meaning_differences_are_kept():
    same = [("2차 인증을 하는데", "이차 인증을 하는데"), ("이쪽에도 2차 인증", "이쪽에도 이 차 인증"), ("한 25만원 들었어요", "한 이십오만 원 들었어요"),
            ("50,000원 보냄", "오만 원 보냄"), ("10시 30분에 봐요", "열 시 삼십 분에 봐요"), ("100개 샀어", "백 개 샀어"), ("1년 2개월", "일 년 이 개월"),
            ("3만5천원", "삼만 오천 원"), ("외부로 나가는 거는 돼야 합니다", "외부 나가는 건 되어야 합니다"), ("그래 가지고 왔네", "그래가지고 왔네요"),
            ("네 네 알겠습니다", "네네 알겠습니다"), ("맞아 맞아 그래서", "맞아요. 그래서"), ("보니까. 2. 일단은 확인", "보니까 일단 확인"),
            ("비용이 이야기한 거보다", "비용이 얘기한 것보다")]
    for a, b in same:
        assert stt.differences(a, b) == [], (a, b)
    for a, b in [("한 15만원 정도", "한 오만 원 정도"), ("12월 24일까지", "십이월 이십육일까지"), ("그건 안 됩니다", "그건 됩니다"),
                 ("2차 인증", "일차 인증"), ("외부링크 메뉴", "웹브링크 메뉴"), ("오전 10시에 회의", "오전 회의"), ("두 번 했어", "세 번 했어")]:
        assert len(stt.differences(a, b)) == 1, (a, b)
    d = stt.differences("외부링크 메뉴에서 로그인하게 되면 외부링크에서 막기", "웹브링크 메뉴에서 로그인 하게 되면 웹브링크에서 막기")
    assert d == ["-  스크립트 “외부링크” / 녹음 “웹브링크” (같은 차이 2번)"]


def test_long_difference_list_keeps_numbers():
    words = [f"낱말{chr(0xac00 + i * 28)}" for i in range(80)]
    a = " ".join(f"{w} 하나{i % 7}가{chr(0xac00 + i)}" for i, w in enumerate(words)) + " 끝 5만원"
    b = " ".join(f"{w} 다른{chr(0xb000 + i)}" for i, w in enumerate(words)) + " 끝 6만원"
    d = stt.differences(a, b)
    assert len(d) == 61 and d[-1].startswith("- 그 밖에") and "5만원" in d[-2]


def test_pairs_by_name_then_content():
    one, two = "안녕하세요 내일 점검 일정을 말씀드리려고 합니다", "집에 언제 와 저녁은 먹었어 오늘은 늦어"
    heard = [("통화 가람_261222_122609.m4a" + stt.SUFFIX, one), ("통화 가람_261222_184951.m4a" + stt.SUFFIX, two)]
    scripts = [("통화 가람_261222_184951_original.txt", two), ("메모.txt", "관계없는 글입니다 정말로 다른 이야기"),
               ("통화 가람_261222_122609_original.txt", one)]
    assert stt.pairs(scripts, heard) == [(2, 0), (0, 1)]
    assert stt.pairs([("a.txt", two), ("b.txt", one)], heard) == [(1, 0), (0, 1)]  # 이름이 다르면 내용으로
    assert stt.pairs([("통화 가람_261222_122609.txt", "전혀 상관없는 글만 들어 있음")], heard) == []


def test_two_recordings_compared_separately(vault, full, vault_dir, tmp_path):
    two = "내일 견적서 이십오만 원으로 보내 드릴게요 담당자는 김가람 대리입니다 확인 부탁드립니다"
    app, _, send = _setup(vault, tmp_path, SttOllama([HEARD, two]))
    send(("통화_1.wav", _wav((20, 1000))), ("통화_2.wav", _wav((20, 1000))), ("통화_2_original.txt",
         "내일 견적서 25만원으로 보내 드릴게요 담당자는 김다람 대리입니다 확인 부탁드립니다".encode()), ("통화_1_original.txt", SCRIPT.encode()))
    assert app.stt_run() == 1
    t = _note(vault_dir)
    diff = t.split("## 스크립트와 녹음이 다르게 적힌 곳")[1].split("\n## ")[0]
    first, second = diff.split("**통화_2.wav**")
    assert "**통화_1.wav**" in first and "이영이" in first and "김다람" in second and "25만원" not in second
    assert "ABC123" not in t and "골뱅이" not in t
