"""로컬 AI 호출 줄: 한 번에 한 건, 수집 제출이 먼저, 기다리는 동안 서버는 멈추지 않는다."""

import re
import threading
import time

import pytest
from starlette.testclient import TestClient

from note_server.masking.llm import CheckFailed, Gate, LocalChecker, interactive

from .test_intake import PW, _app
from .test_migrate import FakeOllama


class SlowOllama(FakeOllama):
    """/api/chat 호출을 release가 켜질 때까지 붙잡는다. 동시에 몇 건이 들어왔는지 센다."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.release = threading.Event()
        self.entered = threading.Event()
        self.active = 0
        self.peak = 0
        self.order = []
        self._m = threading.Lock()

    def __call__(self, req, timeout=None):
        if req.full_url.endswith("/api/chat"):
            with self._m:
                self.active += 1
                self.peak = max(self.peak, self.active)
                self.order.append(threading.current_thread().name)
            self.entered.set()
            self.release.wait(5)
            try:
                return super().__call__(req, timeout)
            finally:
                with self._m:
                    self.active -= 1
        return super().__call__(req, timeout)


def _run(name, fn):
    t = threading.Thread(target=fn, name=name, daemon=True)
    t.start()
    return t


def test_one_call_at_a_time_and_front_goes_first():
    fake = SlowOllama()
    gate = Gate()
    ck = LocalChecker("http://pc:11434", "m", opener=fake, gate=gate)
    first = _run("bg-1", lambda: ck.find("가나다라"))
    assert fake.entered.wait(2)
    bg = _run("bg-2", lambda: ck.find("가나다라"))
    time.sleep(0.1)

    def front():
        with interactive():
            ck.find("가나다라")

    fr = _run("front", front)
    end = time.monotonic() + 5
    while not gate._front and time.monotonic() < end:  # 느린 서버에서도 앞줄에 선 뒤에 풀어 준다
        time.sleep(0.01)
    assert gate._front == 1
    assert fake.active == 1  # 첫 호출이 끝나기 전에는 아무도 들어가지 못한다
    fake.release.set()
    for t in (first, bg, fr):
        t.join(5)
    assert fake.peak == 1
    assert fake.order == ["bg-1", "front", "bg-2"]  # 먼저 기다리던 뒷줄보다 수집 제출이 먼저


def test_queue_wait_limit_raises_and_frees_nothing():
    fake = SlowOllama()
    gate = Gate()
    busy = LocalChecker("http://pc:11434", "m", opener=fake, gate=gate)
    t = _run("bg", lambda: busy.find("가나다라"))
    assert fake.entered.wait(2)
    waiter = LocalChecker("http://pc:11434", "m", opener=fake, gate=gate, queue_wait=0.2)
    with pytest.raises(CheckFailed):
        waiter.find("가나다라")
    fake.release.set()
    t.join(5)
    # 줄이 비면 다시 들어갈 수 있다
    assert LocalChecker("http://pc:11434", "m", opener=fake, gate=gate, queue_wait=0.2).find("가나다라") == {}


def test_same_url_shares_one_line():
    a = LocalChecker("http://pc:11434/", "m")
    b = LocalChecker("http://pc:11434", "other")
    assert a.gate is b.gate
    assert LocalChecker("http://other:11434", "m").gate is not a.gate


def test_server_answers_while_submit_waits_for_ai(vault, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    fake = SlowOllama()
    app.checker = LocalChecker("http://pc:11434", "m", opener=fake, gate=Gate())
    with TestClient(app.app(), base_url="http://localhost") as c:  # 요청이 한 이벤트 루프를 같이 쓴다
        _submit_and_ping(c, fake)


def _submit_and_ping(c, fake):
    c.post("/collect/login", data={"username": "me", "password": PW})
    token = re.search(r'name="csrf" value="([^"]+)"', c.get("/collect").text).group(1)
    result = {}
    sub = _run("submit", lambda: result.setdefault(
        "r", c.post("/collect", data={"csrf": token, "memo": "장애 메모 10.1.1.1"})))
    assert fake.entered.wait(5)
    answered = threading.Event()
    _run("health", lambda: (c.get("/collect/health"), answered.set()))
    assert answered.wait(3), "AI를 기다리는 동안 다른 요청이 막혔다"
    assert not result  # 제출은 아직 AI를 기다리는 중
    fake.release.set()
    sub.join(10)
    assert "넣었습니다" in result["r"].text
