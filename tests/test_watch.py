"""서비스가 멈추고 돌아온 것을 알리기, 서버 상태 화면, 배포 뒤 확인(.github/deploy.sh)."""

import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from note_server.intake.app import IntakeRouter
from note_server.push import PushStore
from note_server.watch import LINT_BEAT, Watch, _answers, span, start_beat, write_lint_beat

from .test_members import srv  # noqa: F401
from .test_spaces import _settings

T0 = datetime(2026, 12, 26, 14, 0, tzinfo=ZoneInfo("Asia/Seoul")).timestamp()


@pytest.fixture
def w(vault_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(PushStore, "broadcast", lambda self, space, msg, **k: None)
    s = _settings(vault_dir, tmp_path)
    watch = Watch(s)
    watch.set_admins([("boss", "main")])
    watch.push = PushStore(s.push_path)
    return watch


def _run(w, start, end, alive=()):
    """start부터 end까지(분) 1분마다 살아 있는 서비스는 적고, 지켜본다."""
    for m in range(start, end):
        for name in alive:
            w.beat(name, at=T0 + m * 60)
        w.tick(w.push, T0 + m * 60)


def _titles(w):
    return [a["title"] for a in reversed(w.push.alerts("main", username="boss"))]


def test_down_and_up_once(w):
    _run(w, 0, 10, ["gateway", "reminder"])
    assert _titles(w) == []
    _run(w, 10, 15, ["gateway"])
    assert _titles(w) == []  # 아직 5분을 넘지 않음
    _run(w, 15, 40, ["gateway"])
    assert _titles(w) == ["일정 알림이 멈췄어요"]
    a = w.push.alerts("main", username="boss")[0]
    assert a["body"].startswith("14:09부터") and a["url"] == "/admin/status"
    assert w.push.alerts("main", username="other") == []
    _run(w, 40, 50, ["gateway", "reminder"])
    assert _titles(w) == ["일정 알림이 멈췄어요", "일정 알림이 다시 돼요"]
    assert "31분 멈췄어요" in w.push.alerts("main", username="boss")[0]["body"]


def test_two_watchers_send_once(w):
    other = Watch(w.settings)
    _run(w, 0, 3, ["gateway", "intake"])
    for m in range(3, 20):
        w.beat("gateway", at=T0 + m * 60)
        for x in (w, other):
            x.tick(w.push, T0 + m * 60)
    assert _titles(w) == ["새로 넣기가 멈췄어요"]


def test_server_was_off(w):
    """서버를 껐다 켠 동안은 멈춤이 아니다. 켠 뒤에도 5분 넘게 안 돌아오는 것만 알린다."""
    _run(w, 0, 3, ["gateway", "intake", "webdav"])
    again = Watch(w.settings)
    again.push = w.push
    _run(again, 120, 122, ["gateway"])
    assert _titles(w) == []
    _run(again, 122, 140, ["gateway", "intake"])
    assert _titles(w) == ["WebDAV가 멈췄어요"]


def test_no_flap_near_limit(w):
    """기록이 5분을 조금 넘긴 채 멈춤과 복구를 오가지 않는다."""
    w.beat("reminder", every=60, at=T0)
    for sec in range(0, 420, 20):
        w.tick(w.push, T0 + sec)
    assert _titles(w) == ["일정 알림이 멈췄어요"] and w.history()[0]["end"] is None


def test_quiet_hours_wait(w):
    w.push.set_prefs("main", {"quiet": "on", "quiet_start": "13:00", "quiet_end": "15:00"})
    _run(w, 0, 3, ["gateway", "intake", "webdav"])
    _run(w, 3, 30, ["gateway"])
    _run(w, 30, 59, ["gateway", "intake"])
    assert _titles(w) == []
    _run(w, 60, 63, ["gateway", "intake"])
    assert _titles(w) == ["WebDAV가 멈췄어요"]  # 그사이 돌아온 '새로 넣기'는 알리지 않는다
    assert {o["name"] for o in w.history()} == {"intake", "webdav"}


def test_linter_beat_in_vault(w):
    write_lint_beat(w.settings.vault, 600)
    f = w.settings.vault / LINT_BEAT
    f.write_text(json.dumps({"at": T0, "every": 600}))
    _run(w, 0, 15)
    assert _titles(w) == []  # 10분마다 도니 15분까지는 기다린다
    _run(w, 15, 18)
    assert _titles(w) == ["노트 점검이 멈췄어요"]


def test_local_ai_only_when_waiting(w):
    def step(a, b, ok, n):
        for m in range(a, b):
            w.llm(ok, n, T0 + m * 60)
            w.tick(w.push, T0 + m * 60)

    step(0, 5, True, 0)
    step(5, 60, False, 0)
    assert _titles(w) == [] and not w.states(T0 + 3600)[0].down  # 기다리는 것이 없으면 PC가 꺼져 있어도 조용하다
    step(60, 65, False, 3)
    assert _titles(w) == []
    step(65, 80, False, 3)
    assert _titles(w) == ["로컬 AI가 응답하지 않아요"]
    assert "3건" in w.push.alerts("main", username="boss")[0]["body"]
    step(80, 82, True, 2)
    assert _titles(w)[-1] == "로컬 AI가 다시 돼요"
    step(82, 100, False, 1)
    n = len(_titles(w))
    step(100, 105, False, 0)  # 기다리던 것을 취소함: 돌아온 것은 아니라 알리지 않는다
    assert len(_titles(w)) == n and w.history()[0]["end"]


def test_intake_counts_waiting(vault_dir, tmp_path, monkeypatch):
    r = IntakeRouter(_settings(vault_dir, tmp_path, private_dir=tmp_path / "priv", raw_dir=tmp_path / "raw"))
    app = r.space_app(None)
    assert r.llm_waiting() == 0
    app.checker = object()
    monkeypatch.setattr(app, "_check_notes", lambda: [("a", "", {"raw": "20261226-1"}, ""), ("b", "", {"raw": "20261226-2"}, "")])
    monkeypatch.setattr(app, "_card", lambda raw: {"ai": "ok" if raw.endswith("2") else "", "tries": 0})
    assert r.llm_waiting() == 1


def test_beat_needs_answer(w):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/health" else 500)
            self.end_headers()

        def log_message(self, *a):
            pass

    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    assert not _answers(f"http://127.0.0.1:{s.server_port}/x")
    start_beat(w, "gateway", s.server_port, "/health")
    for _ in range(50):
        if w.states():
            break
        time.sleep(0.05)
    assert [x.name for x in w.states()] == ["gateway"]
    s.shutdown()


def test_status_page(srv, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NOTE_BUILD", "bbbbbbb")
    w, now = Watch(srv.settings), time.time()
    w.started("aaaaaaa", now - 900)
    w.started("bbbbbbb", now - 60)
    w.started("bbbbbbb", now)
    srv.accounts.add_user("mom", "correct horse battery", "full", reviewer=True)
    c, _, _ = srv.login("boss")
    assert "확인하는 중" in c.get("/admin/status").text and 'href="/admin/status"' in c.get("/admin").text
    w.beat("gateway")
    w.llm(False, 0)
    t = c.get("/admin/status").text
    assert "모두 정상이에요" in t and "PC 꺼짐" in t and "bbbbbbb · " in t and "<dd>aaaaaaa</dd>" in t
    w.beat("reminder", 60, at=now - 1200)
    t = c.get("/admin/status").text
    assert "일정 알림이 멈췄어요" in t and "note-reminder" in t and "모두 정상" not in t
    mom, _, _ = srv.login("mom")
    assert mom.get("/admin/status").status_code == 403
    r = srv.client().get("/health")
    assert r.text == "ok" and r.headers["x-note-build"] == "bbbbbbb"


def test_span():
    assert [span(x) for x in (10, 360, 3600, 5400, 90000)] == ["1분", "6분", "1시간", "1시간 30분", "1일 1시간"]


# --- 배포 뒤 확인 ---
@pytest.mark.skipif(not (shutil.which("jq") and shutil.which("curl") and shutil.which("openssl")), reason="jq·curl·openssl 필요")
@pytest.mark.parametrize("mode,before,after,code,want_ok,text", [
    ("deploy", "aaaaaaa", "bbbbbbb", 200, True, "새 버전이 떴어요"),
    ("deploy", "aaaaaaa", "", 502, False, "sha-aaaaaaa`을 넣고"),
    ("deploy", "aaaaaaa", "aaaaaaa", 200, False, "예전 버전이 그대로"),
    ("deploy", "", "", 502, False, "sha-ddddddd`을 넣고"),  # 배포 전에도 죽어 있었으면 마지막 성공한 배포
    ("deploy", "aaaaaaa", "ccccccc", 200, True, "ccccccc"),  # 그사이 더 새 버전이 올라옴
    ("rollback", "aaaaaaa", "", 200, True, "bbbbbbb"),  # 버전을 알려 주지 않던 옛 버전
    ("deploy", "", "", 403, True, ""),  # 방화벽이 막으면 실패로 치지 않는다
    ("deploy", "aaaaaaa", "", 403, True, ""),
])
def test_deploy_check(tmp_path, mode, before, after, code, want_ok, text):
    st = {"hook": 0}

    class H(BaseHTTPRequestHandler):
        def _send(self, code, body=b"", **h):
            self.send_response(code)
            for k, v in h.items():
                self.send_header(k.replace("_", "-"), v)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            assert self.headers["x-hub-signature-256"].startswith("sha256=")
            st["hook"] += 1
            self._send(200)

        def do_GET(self):
            if "/compare/" in self.path:
                self._send(200, json.dumps({"status": "ahead" if self.path.endswith("ccccccc") else "behind"}).encode())
            elif "/runs" in self.path:
                self._send(200, json.dumps({"workflow_runs": [{"head_sha": "b" * 64}, {"head_sha": "d" * 64}]}).encode())
            elif not st["hook"]:
                self._send(200 if before else code, X_Note_Build=before)
            else:
                self._send(code, X_Note_Build=after)

        def log_message(self, *a):
            pass

    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base, out = f"http://127.0.0.1:{s.server_port}", tmp_path / "summary.md"
    out.touch()
    env = {**os.environ, "URL": base + "/hook", "SECRET": "x", "HEALTH": base, "REPO": "o/r", "GITHUB_API_URL": base,
           "GITHUB_STEP_SUMMARY": str(out), "WAIT": "3", "STEP": "0.2", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
    r = subprocess.run(["bash", str(Path(__file__).parents[1] / ".github" / "deploy.sh"), "bbbbbbb", mode],
                       env=env, capture_output=True, text=True)
    s.shutdown()
    assert (r.returncode == 0) == want_ok, r.stdout + r.stderr
    assert st["hook"] == 1 and text in out.read_text()
    assert base not in r.stdout + r.stderr + out.read_text()  # 공개 저장소라 서버 주소를 남기지 않는다
