import json
import re
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

from note_server.push import PushStore, b64u, decrypt, in_quiet, snooze_until, _point
from note_server.reminder import RemindConfig, run_once

from .test_review import PW, _client

TZ = ZoneInfo("Asia/Seoul")


def _device():
    """브라우저 쪽 구독 키(시험용)."""
    key = ec.generate_private_key(ec.SECP256R1())
    auth = b64u(b"0123456789abcdef")
    return key, {"endpoint": "https://push.example/send/abc", "keys": {"p256dh": b64u(_point(key.public_key())),
                                                                        "auth": auth}}


class FakePush:
    def __init__(self, code=201):
        self.code, self.sent = code, []

    def __call__(self, url, body, headers):
        self.sent.append((url, body, headers))
        return self.code


def test_encrypt_roundtrip_and_vapid(tmp_path):
    store = PushStore(tmp_path / "p.db", "https://notes.example")
    key, sub = _device()
    sid = store.subscribe("main", "me", sub, "아이폰 · Safari")
    fake = FakePush()
    r = store.broadcast("main", {"title": "t", "body": "본문", "task": "50-schedule/A.md"}, post=fake)
    assert r.ok == 1 and r.status == "sent" and r.details == [("아이폰 · Safari", 201)]
    url, body, headers = fake.sent[0]
    msg = json.loads(decrypt(body, key, sub["keys"]["auth"]))
    assert msg["body"] == "본문" and store.verify(msg["token"])["p"] == "50-schedule/A.md"
    assert headers["Content-Encoding"] == "aes128gcm"
    t = re.match(r"vapid t=([^,]+), k=(.+)", headers["Authorization"])
    claims = jwt.decode(t.group(1), store.vapid_key().public_key(), algorithms=["ES256"],
                        audience="https://push.example")
    assert claims["sub"] == "https://notes.example" and t.group(2) == store.public_key()
    # 같은 파일을 다시 열어도 키가 같다(창구와 알림 서비스가 공유)
    assert PushStore(tmp_path / "p.db").public_key() == store.public_key()
    # 서명 위조·만료
    assert store.verify(msg["token"][:-2] + "xx") is None
    assert store.verify(store.sign({"p": "x"}, days=-1)) is None
    # 끝난 구독(410)은 지운다
    gone = FakePush(410)
    assert store.broadcast("main", {"title": "t", "body": "b"}, post=gone).gone == 1
    assert store.subs("main") == [] and sid


def test_quiet_and_snooze_helpers():
    p = {"quiet": "on", "quiet_start": "22:00", "quiet_end": "07:00"}
    assert in_quiet(p, datetime(2026, 12, 16, 23, 0, tzinfo=TZ)) and in_quiet(p, datetime(2026, 12, 17, 6, 59, tzinfo=TZ))
    assert not in_quiet(p, datetime(2026, 12, 17, 7, 0, tzinfo=TZ))
    assert not in_quiet({**p, "quiet": "off"}, datetime(2026, 12, 16, 23, 0, tzinfo=TZ))
    now = datetime(2026, 12, 16, 14, 0, tzinfo=TZ)
    assert snooze_until("60", now) == now + timedelta(hours=1)
    assert snooze_until("2h", now) == now + timedelta(hours=2)
    assert snooze_until("tomorrow", now) == datetime(2026, 12, 17, 9, 0, tzinfo=TZ)
    thu = datetime(2026, 12, 31, 18, 0, tzinfo=TZ)  # 다음 날은 신정, 그다음은 주말
    assert snooze_until("tomorrow", thu, rest={date(2027, 1, 1): "신정"}) == datetime(2027, 1, 4, 9, 0, tzinfo=TZ)
    assert snooze_until("tomorrow", thu) == datetime(2027, 1, 1, 9, 0, tzinfo=TZ)


def test_run_once_quiet_hold_then_summary_and_snooze(vault, full, tmp_path):
    now = vault._now()
    soon = (now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M")
    vault.create(full, type="task", title="A사 점검", properties={"date": soon}, sections={"내용": "x"})
    store = PushStore(tmp_path / "p.db")
    _, sub = _device()
    store.subscribe("main", "me", sub)
    c = RemindConfig(state_path=tmp_path / "s.json", daily=(now + timedelta(hours=5)).time())
    a, b = (now - timedelta(minutes=5)).strftime("%H:%M"), (now + timedelta(minutes=5)).strftime("%H:%M")
    store.set_prefs("main", {"quiet": "on", "quiet_start": a, "quiet_end": b})
    fake = FakePush()
    assert len(run_once(vault, c, store, "main", now, post=fake)) == 1
    assert fake.sent == [] and store.alerts("main")[0]["status"] == "held"
    # 조용한 시간이 끝나면 한 번에 묶어 보낸다
    later = now + timedelta(minutes=6)
    keys = run_once(vault, c, store, "main", later, post=fake)
    assert len(fake.sent) == 1 and keys[0].startswith("quiet|")
    assert store.held("main") == [] and "1건" in store.alerts("main")[0]["title"]
    # 미룬 알림: 시각이 되면 다시 보내고, 한 번만
    store.snooze("main", "50-schedule/A사 점검.md", "A사 점검", later + timedelta(minutes=1))
    assert store.unread("main") == 1  # 미루면 그 일정 알림은 읽음(요약 알림만 남음)
    assert run_once(vault, c, store, "main", later, post=fake) == []
    k = run_once(vault, c, store, "main", later + timedelta(minutes=2), post=fake)
    assert len(k) == 1 and k[0].startswith("snooze|") and len(fake.sent) == 2
    assert run_once(vault, c, store, "main", later + timedelta(minutes=3), post=fake) == []
    # 끝난 일정의 미룬 알림은 보내지 않는다
    store.snooze("main", "50-schedule/A사 점검.md", "A사 점검", later)
    vault.update_task(full, task="A사 점검", state="done")
    assert run_once(vault, c, store, "main", later + timedelta(minutes=4), post=fake) == []


def test_alerts_page_and_push_endpoints(vault, full, tmp_path):
    today = vault._now().date()
    vault.create(full, type="task", title="B사 견적", properties={"due": today.isoformat()}, sections={"내용": "x"})
    c = _client(vault, tmp_path)
    assert 'value="/alerts"' in c.get("/alerts").text  # 로그인 화면
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/alerts"})
    store = PushStore(tmp_path / "push.sqlite3")  # 창구와 같은 파일(색인 옆)
    store.record("main", key="due|x", kind="due", title="⏳ 기한 오늘까지", body="B사 견적",
                 url="/schedule?view=day", task="50-schedule/B사 견적.md", status="none")
    store.record("main", key="due|y", kind="due", title="⏳ 기한 오늘까지", body="B사 견적",
                 url="/schedule?view=day", task="50-schedule/B사 견적.md", status="none")
    page = c.get("/alerts").text
    assert "안 읽은 알림 2건" in page and "2회" in page and "이 기기에서 알림 받기" in page
    assert 'class="badge">2<' in page  # 알림 배지
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    aid = re.search(r'name="id" value="(\d+)"', page).group(1)
    # 구독: CSRF 필요
    _, sub = _device()
    assert c.post("/push/subscribe", json={"subscription": sub}).status_code == 403
    r = c.post("/push/subscribe", json={"subscription": sub}, headers={"X-CSRF": csrf,
                                                                       "User-Agent": "Mozilla (iPhone) Safari"})
    assert r.status_code == 200 and store.subs("main", "me")[0].label == "아이폰 · Safari"
    assert c.get("/push/key").json()["key"] == store.public_key()
    # 내일 아침으로 미루기 → 같은 일정 알림 모두 읽음
    r = c.post("/alerts", data={"csrf": csrf, "id": aid, "action": "snooze_tomorrow"})
    assert "다시 알림" in r.text and store.unread("main") == 0 and store.pending_snoozes("main")
    # 알림 버튼(서명) 으로 완료
    tok = store.sign({"s": "main", "u": "me", "p": "50-schedule/B사 견적.md"})
    assert c.post("/push/act", json={"token": "bad", "action": "done"}).status_code == 403
    assert c.post("/push/act", json={"token": store.sign({"s": "main", "u": "bot", "p": "x"}),
                                     "action": "done"}).status_code == 403  # 검토자 아님
    r = c.post("/push/act", json={"token": tok, "action": "done"})
    assert r.json()["ok"] and vault.read("B사 견적")["properties"]["state"] == "done"
    # 조용한 시간 저장, 기기 해제
    c.post("/alerts", data={"csrf": csrf, "action": "quiet", "quiet": "on", "quiet_start": "22:00",
                            "quiet_end": "07:00"})
    assert store.prefs("main")["quiet"] == "on"
    sid = store.subs("main", "me")[0].id
    c.post("/alerts", data={"csrf": csrf, "action": "unsub", "sub": str(sid)})
    assert store.subs("main") == []


def test_alerts_one_list_newest_first(vault, tmp_path):
    """구분을 나누지 않고 최근 것부터. 구분은 필터로 고르고, 버튼을 눌러 돌아와도 남는다."""
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/alerts"})
    store, now = PushStore(tmp_path / "push.sqlite3"), time.time()
    def add(title, kind, age, key="k"):
        return store.record("main", key=key, kind=kind, title=title, body="x", status="sent", now=now - age)
    add("오래된 안 읽은 일정", "due", 5 * 86400)
    store.mark_read("main", alert_id=add("읽은 일정", "start", 3600))
    add("새 기기", "login", 7200, "me|dev|d")
    add("비밀값 가림", "swept", 60)
    page = c.get("/alerts").text
    feed = page[page.index('id="feed"'):]
    at = [feed.index(t) for t in ("비밀값 가림", "읽은 일정", "새 기기", "오래된 안 읽은 일정")]
    assert at == sorted(at) and 'data-f="all"' in feed[:60]
    orders = [int(x) for x in re.findall(r'style="order:(-\d+)"', feed)]
    assert len(orders) == 4 and orders == sorted(orders)
    assert re.findall(r'class="card alert[^"]*" data-c="(\w+)"', feed) == ["secret", "schedule", "account", "schedule"]
    assert 'id="feed" data-f="account"' in c.get("/alerts?f=account").text
    assert 'id="feed" data-f="all"' in c.get('/alerts?f="><b>').text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/alerts?f=schedule", data={"csrf": csrf, "action": "read_all"}, follow_redirects=False)
    assert r.headers["location"].startswith("/alerts?f=schedule&ok=")


def test_delete_seen_alerts(vault, full, tmp_path):
    """읽은 것만 지운다. 한꺼번에 지울 때 할 일이 남은 알림은 남기고, 일정은 그대로다."""
    for t in ("B사 견적", "C사 회신", "D사 점검"):
        vault.create(full, type="task", title=t, properties={"due": vault._now().date().isoformat()}, sections={"내용": "x"})
    vault.update_task(full, task="C사 회신", state="done")
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/alerts"})
    store = PushStore(tmp_path / "push.sqlite3")
    def add(title, kind="due", key="k", task="", read=True):
        i = store.record("main", key=key, kind=kind, title=title, body="x", task=task and f"50-schedule/{task}.md", status="sent")
        if read:
            store.mark_read("main", alert_id=i)
        return i
    titles = lambda: {a["title"] for a in store.alerts("main", username="me")} | {a["title"] for a in store.alerts("main", username="kim")}  # noqa: E731
    new, todo = add("안 읽음", read=False), add("남은 일", task="B사 견적")
    add("끝난 일", task="C사 회신")
    add("미룬 일", task="D사 점검")
    store.snooze("main", "50-schedule/D사 점검.md", "D사 점검", vault._now() + timedelta(days=1))
    add("요약", kind="daily")
    add("내 로그인", kind="login", key="me|dev|d")
    add("남의 로그인", kind="login", key="kim|dev|d")
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/alerts").text).group(1)
    r = c.post("/alerts?f=account", data={"csrf": csrf, "action": "del_read"})
    assert "본 알림 1건을 지웠어요." in r.text and titles() == {"안 읽음", "남은 일", "끝난 일", "미룬 일", "요약", "남의 로그인"}
    r = c.post("/alerts", data={"csrf": csrf, "action": "del_read", "put": "2"})
    assert "본 알림 5건을 지웠어요. 할 일이 남은 알림 1건은 남겨 뒀어요." in r.text
    assert titles() == {"안 읽음", "남은 일", "남의 로그인"} and store.pending_snoozes("main")
    # 한 건씩은 할 일이 남아도 지운다. 안 읽은 것은 지우지 않는다
    assert "먼저 확인" in c.post("/alerts", data={"csrf": csrf, "action": "del", "id": new}).text
    c.post("/alerts", data={"csrf": csrf, "action": "del", "id": todo})
    assert titles() == {"안 읽음", "남의 로그인"} and vault.read("B사 견적")["properties"].get("state", "todo") == "todo"


def test_manifest_and_sw(vault, tmp_path):
    c = _client(vault, tmp_path)
    m = c.get("/notes/manifest.webmanifest").json()
    assert m["scope"] == "/" and any(i["sizes"] == "512x512" for i in m["icons"])
    st = m["share_target"]  # 휴대폰 공유하기
    assert st["action"] == "/collect/share" and st["method"] == "POST"
    # 녹음과 스크립트를 함께 공유해도 목록에 나오게 넓게 받는다. 확장자는 섞지 않는다
    assert st["params"]["files"][0]["accept"] == ["*/*"]
    sw = c.get("/notes/sw.js")
    assert "/collect/share" in sw.text and r".join('\n')" in sw.text  # 줄바꿈이 풀리면 서비스 워커 전체가 깨진다
    assert sw.headers["service-worker-allowed"] == "/" and "showNotification" in sw.text
    assert c.get("/notes/icon-192.png").headers["content-type"] == "image/png"
    assert c.get("/notes/push.js").status_code == 200
    assert "renotify" in sw.text  # 같은 tag(시험 알림 등)가 떠 있어도 다시 울린다


def test_mcp_snooze(vault, full, tmp_path):
    import asyncio

    from note_server.config import Settings
    from note_server.gateway.mcp_app import build

    vault.create(full, type="task", title="C사 점검", properties={"due": "2099-01-05"}, sections={"내용": "x"})
    s = Settings(vault=vault.root, index_path=tmp_path / "idx.db", auth_mode="none", local_grade="draft")
    server = build(s, vault)
    res = asyncio.run(server.call_tool("update_task", {"task": "C사 점검", "snooze": "2h"}))
    text = json.dumps(res, ensure_ascii=False, default=str)
    assert "snoozed_until" in text
    assert PushStore(tmp_path / "push.sqlite3").pending_snoozes("main")[0]["task"] == "50-schedule/C사 점검.md"
