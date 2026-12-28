"""웹 푸시(설치한 웹앱·브라우저 알림)와 알림함 저장소.

- 기기 구독, 보낸 알림(알림함), 알림 미루기, 공간별 알림 설정(조용한 시간)을 SQLite 한 파일에 둔다.
  창구(구독·알림함 화면)와 알림 서비스(발송)가 같은 파일을 쓴다.
- 서버 키(VAPID)와 알림 버튼용 서명 키는 처음 쓸 때 만들어 이 파일에 둔다. env로 줄 필요가 없다.
- 내용 암호화는 RFC 8291(aes128gcm). 푸시 서버(구글·애플)는 암호문만 본다.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEEP_DAYS = 30  # 읽은 알림 보존
KEEP_OPEN_DAYS = 90  # 안 읽은 알림 보존
MAX_ROWS = 500  # 공간마다


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _hkdf(salt: bytes, ikm: bytes, info: bytes, n: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=n, salt=salt, info=info).derive(ikm)


def _point(pub: ec.EllipticCurvePublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def encrypt(payload: bytes, p256dh: str, auth: str, *, salt: bytes | None = None,
            server_key: ec.EllipticCurvePrivateKey | None = None) -> bytes:
    """RFC 8291 웹 푸시 암호화(aes128gcm, 레코드 하나)."""
    ua_pub_raw = unb64u(p256dh)
    ua_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_raw)
    secret = unb64u(auth)
    key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_pub = _point(key.public_key())
    shared = key.exchange(ec.ECDH(), ua_pub)
    ikm = _hkdf(secret, shared, b"WebPush: info\x00" + ua_pub_raw + as_pub, 32)
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + (4096).to_bytes(4, "big") + bytes([len(as_pub)]) + as_pub + body


def decrypt(data: bytes, ua_key: ec.EllipticCurvePrivateKey, auth: str) -> bytes:
    """받는 쪽 복호화(시험용)."""
    salt, idlen = data[:16], data[20]
    as_pub = data[21:21 + idlen]
    body = data[21 + idlen:]
    ua_pub = _point(ua_key.public_key())
    shared = ua_key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub))
    ikm = _hkdf(unb64u(auth), shared, b"WebPush: info\x00" + ua_pub + as_pub, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    out = AESGCM(cek).decrypt(nonce, body, None)
    return out.rstrip(b"\x00")[:-1]


@dataclass
class Sub:
    id: int
    space: str
    username: str
    endpoint: str
    p256dh: str
    auth: str
    label: str
    created: float
    last_ok: float | None


@dataclass
class SendResult:
    ok: int = 0
    failed: int = 0
    gone: int = 0
    details: list[tuple[str, int]] = field(default_factory=list)  # (기기 이름, 상태 코드). 0은 연결 실패

    @property
    def status(self) -> str:
        if self.ok:
            return "sent"
        return "failed" if self.failed else "none"


def http_post(url: str, body: bytes, headers: dict[str, str]) -> int:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


class PushStore:
    def __init__(self, path: Path, subject: str = ""):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 연락처(sub): 푸시 서버가 문제 때 연락하는 곳. 공개 주소면 충분하다.
        self.subject = subject if subject.startswith(("https://", "mailto:")) else "mailto:note-server@example.invalid"
        self._lock = threading.Lock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        create table if not exists meta (k text primary key, v text not null);
        create table if not exists subs (
            id integer primary key, space text not null, username text not null, endpoint text not null unique,
            p256dh text not null, auth text not null, label text not null default '', created real not null,
            last_ok real, fails integer not null default 0);
        create table if not exists alerts (
            id integer primary key, space text not null, key text not null, kind text not null,
            title text not null, body text not null, url text not null default '', task text not null default '',
            created real not null, read_at real, status text not null);
        create index if not exists alerts_space on alerts(space, created);
        create table if not exists snoozes (
            id integer primary key, space text not null, task text not null, title text not null,
            until real not null, fired integer not null default 0);
        create table if not exists prefs (space text not null, k text not null, v text not null,
            primary key (space, k));
        """)
        try:  # 구독한 기기(로그인 기기의 열쇠). 기기를 끊을 때 푸시도 같이 끊는다
            self.db.execute("alter table subs add column device text not null default ''")
        except sqlite3.OperationalError as e:  # 이미 있거나 다른 컨테이너가 먼저 넣었다
            if "duplicate column" not in str(e):
                raise
        self.db.commit()

    def _x(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    # --- 키 ---
    def _meta(self, k: str, make) -> str:
        r = self._x("select v from meta where k=?", (k,)).fetchone()
        if r:
            return r["v"]
        v = make()
        self._x("insert or ignore into meta (k, v) values (?, ?)", (k, v))
        return self._x("select v from meta where k=?", (k,)).fetchone()["v"]

    def vapid_key(self) -> ec.EllipticCurvePrivateKey:
        pem = self._meta("vapid", lambda: ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())
        return serialization.load_pem_private_key(pem.encode(), None)

    def public_key(self) -> str:
        """브라우저 구독에 넣는 서버 공개 키(applicationServerKey)."""
        return b64u(_point(self.vapid_key().public_key()))

    def _secret(self) -> bytes:
        return unb64u(self._meta("action", lambda: b64u(os.urandom(32))))

    # --- 알림 버튼 서명 ---
    def sign(self, data: dict[str, Any], days: int = 7) -> str:
        body = b64u(json.dumps({**data, "x": int(time.time()) + days * 86400}, ensure_ascii=False).encode())
        mac = b64u(hmac.new(self._secret(), body.encode(), hashlib.sha256).digest())
        return f"{body}.{mac}"

    def verify(self, token: str) -> dict[str, Any] | None:
        body, _, mac = (token or "").partition(".")
        want = b64u(hmac.new(self._secret(), body.encode(), hashlib.sha256).digest())
        if not body or not hmac.compare_digest(mac, want):
            return None
        try:
            data = json.loads(unb64u(body))
        except ValueError:
            return None
        return data if data.get("x", 0) >= time.time() else None

    # --- 구독 ---
    def subscribe(self, space: str, username: str, sub: dict[str, Any], label: str = "",
                  device: str = "") -> int:
        endpoint = str(sub.get("endpoint") or "")
        keys = sub.get("keys") or {}
        p256dh, auth = str(keys.get("p256dh") or ""), str(keys.get("auth") or "")
        if not endpoint.startswith("https://") or not p256dh or not auth:
            raise ValueError("구독 정보가 올바르지 않습니다.")
        unb64u(p256dh), unb64u(auth)  # 형식 확인
        self._x("insert into subs (space, username, endpoint, p256dh, auth, label, created, device) values (?,?,?,?,?,?,?,?) "
                "on conflict(endpoint) do update set space=excluded.space, username=excluded.username, "
                "p256dh=excluded.p256dh, auth=excluded.auth, label=excluded.label, device=excluded.device, fails=0",
                (space, username, endpoint, p256dh, auth, label[:80], time.time(), device))
        return self._x("select id from subs where endpoint=?", (endpoint,)).fetchone()["id"]

    def subs(self, space: str | None = None, username: str | None = None) -> list[Sub]:
        sql, args = "select * from subs where 1=1", []
        if space is not None:
            sql += " and space=?"
            args.append(space)
        if username is not None:
            sql += " and username=?"
            args.append(username)
        return [Sub(r["id"], r["space"], r["username"], r["endpoint"], r["p256dh"], r["auth"], r["label"],
                    r["created"], r["last_ok"]) for r in self._x(sql + " order by created", tuple(args))]

    def unsubscribe(self, sub_id: int | None = None, *, endpoint: str | None = None, username: str | None = None) -> int:
        if endpoint:
            return self._x("delete from subs where endpoint=?", (endpoint,)).rowcount
        return self._x("delete from subs where id=? and username=?", (sub_id, username)).rowcount

    def drop_device(self, username: str, device: str) -> int:
        """끊은 기기로 알림이 계속 가지 않게 한다."""
        return self._x("delete from subs where username=? and device=? and device!=''", (username, device)).rowcount

    def keep_device(self, username: str, device: str) -> int:
        """이 기기 말고 끊은 기기들의 구독을 지운다. 어느 기기인지 모르는 옛 구독은 둔다."""
        return self._x("delete from subs where username=? and device!=? and device!=''", (username, device)).rowcount

    def drop_user(self, username: str) -> None:
        """나간 회원의 기기로는 더 보내지 않는다."""
        self._x("delete from subs where username=?", (username,))

    def erase(self, username: str, space: str = "") -> None:
        """지우는 회원의 기록. space를 주면 그 공간의 알림·미루기·설정까지."""
        self.drop_user(username)
        self._x("delete from alerts where kind='login' and substr(key, 1, length(?)+1)=?||'|'", (username, username))
        if space:
            for table in ("subs", "alerts", "snoozes", "prefs"):
                self._x(f"delete from {table} where space=?", (space,))

    # --- 보내기 ---
    def _vapid_header(self, endpoint: str) -> str:
        p = urlsplit(endpoint)
        token = jwt.encode({"aud": f"{p.scheme}://{p.netloc}", "exp": int(time.time()) + 12 * 3600,
                            "sub": self.subject}, self.vapid_key(), algorithm="ES256", headers={"typ": "JWT"})
        return f"vapid t={token}, k={self.public_key()}"

    def send(self, sub: Sub, message: dict[str, Any], *, ttl: int = 86400, urgency: str = "normal",
             post=http_post) -> int:
        """구독 하나에 보낸다. 상태 코드를 돌려주고, 404·410(구독 끝남)이면 구독을 지운다."""
        body = encrypt(json.dumps(message, ensure_ascii=False).encode(), sub.p256dh, sub.auth)
        try:
            code = post(sub.endpoint, body, {
                "Authorization": self._vapid_header(sub.endpoint), "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream", "TTL": str(ttl), "Urgency": urgency,
            })
        except (urllib.error.URLError, TimeoutError, OSError):
            code = 0
        if code in (404, 410):
            self._x("delete from subs where id=?", (sub.id,))
        elif 200 <= code < 300:
            self._x("update subs set last_ok=?, fails=0 where id=?", (time.time(), sub.id))
        else:
            self._x("update subs set fails=fails+1 where id=?", (sub.id,))
        return code

    def broadcast(self, space: str, message: dict[str, Any], *, urgency: str = "normal", post=http_post,
                  only: list[Sub] | None = None) -> SendResult:
        """공간의 모든 기기에 보낸다. 기기마다 알림 버튼 서명(그 계정 이름)을 따로 넣는다."""
        res = SendResult()
        for s in (only if only is not None else self.subs(space)):
            msg = dict(message)
            if message.get("task"):
                msg["token"] = self.sign({"s": space, "u": s.username, "p": message["task"]})
            code = self.send(s, msg, urgency=urgency, post=post)
            res.details.append((s.label or "기기", code))
            if 200 <= code < 300:
                res.ok += 1
            elif code in (404, 410):
                res.gone += 1
            else:
                res.failed += 1
        return res

    # --- 알림함 ---
    def record(self, space: str, *, key: str, kind: str, title: str, body: str, url: str = "", task: str = "",
               status: str, now: float | None = None) -> int:
        now = now or time.time()
        cur = self._x("insert into alerts (space, key, kind, title, body, url, task, created, status) "
                      "values (?,?,?,?,?,?,?,?,?)", (space, key, kind, title, body, url, task, now, status))
        self._prune(space, now)
        return cur.lastrowid

    def _prune(self, space: str, now: float) -> None:
        self._x("delete from alerts where space=? and ((read_at is not null and created<?) or created<?)",
                (space, now - KEEP_DAYS * 86400, now - KEEP_OPEN_DAYS * 86400))
        self._x("delete from alerts where space=? and id not in "
                "(select id from alerts where space=? order by created desc limit ?)", (space, space, MAX_ROWS))

    # 로그인 알림(kind='login')은 공간이 아니라 본인 것이다. key가 '아이디|'로 시작하는 사람에게만 보인다.
    _MINE = "(kind!='login' or substr(key, 1, length(?)+1)=?||'|')"

    def alerts(self, space: str, limit: int = 200, username: str = "") -> list[dict[str, Any]]:
        return [dict(r) for r in self._x(f"select * from alerts where space=? and {self._MINE} "
                                         "order by created desc limit ?", (space, username, username, limit))]

    def unread(self, space: str, username: str = "") -> int:
        return self._x(f"select count(*) n from alerts where space=? and read_at is null and {self._MINE}",
                       (space, username, username)).fetchone()["n"]

    def mark_read(self, space: str, *, alert_id: int | None = None, task: str | None = None,
                  username: str = "") -> int:
        now = time.time()
        if alert_id is not None:
            return self._x("update alerts set read_at=? where space=? and id=? and read_at is null",
                           (now, space, alert_id)).rowcount
        if task is not None:
            return self._x("update alerts set read_at=? where space=? and task=? and read_at is null",
                           (now, space, task)).rowcount
        return self._x(f"update alerts set read_at=? where space=? and read_at is null and {self._MINE}",
                       (now, space, username, username)).rowcount

    def delete_read(self, space: str, ids: list[int], username: str = "") -> int:
        """알림함에서 지운다. 읽은 것만, 로그인 알림은 본인 것만. 일정과 미루기는 그대로다."""
        n = 0
        for i in ids:
            n += self._x(f"delete from alerts where space=? and id=? and read_at is not null and {self._MINE}",
                         (space, i, username, username)).rowcount
        return n

    def held(self, space: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._x("select * from alerts where space=? and status='held' order by created",
                                         (space,))]

    def release_held(self, space: str) -> None:
        self._x("update alerts set status='held_sent' where space=? and status='held'", (space,))

    # --- 미루기 ---
    def snooze(self, space: str, task: str, title: str, until: datetime) -> None:
        """그 일정의 알림을 until에 다시 보낸다. 같은 일정의 남은 미루기는 바꾼다. 그 일정 알림은 읽음 처리."""
        self._x("delete from snoozes where space=? and task=? and fired=0", (space, task))
        self._x("insert into snoozes (space, task, title, until) values (?,?,?,?)",
                (space, task, title, until.timestamp()))
        self.mark_read(space, task=task)

    def due_snoozes(self, space: str, now: datetime) -> list[dict[str, Any]]:
        return [dict(r) for r in self._x("select * from snoozes where space=? and fired=0 and until<=?",
                                         (space, now.timestamp()))]

    def pending_snoozes(self, space: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._x("select * from snoozes where space=? and fired=0 order by until", (space,))]

    def fire_snooze(self, snooze_id: int) -> None:
        self._x("update snoozes set fired=1 where id=?", (snooze_id,))
        self._x("delete from snoozes where fired=1 and until<?", (time.time() - 30 * 86400,))

    # --- 설정 ---
    def prefs(self, space: str) -> dict[str, str]:
        return {r["k"]: r["v"] for r in self._x("select k, v from prefs where space=?", (space,))}

    def set_prefs(self, space: str, values: dict[str, str]) -> None:
        for k, v in values.items():
            self._x("insert into prefs (space, k, v) values (?,?,?) on conflict(space, k) do update set v=excluded.v",
                    (space, k, v))


# --- 조용한 시간 ---
def quiet_window(prefs: dict[str, str]) -> tuple[dtime, dtime] | None:
    if prefs.get("quiet") != "on":
        return None
    try:
        a = dtime.fromisoformat(prefs.get("quiet_start") or "22:00")
        b = dtime.fromisoformat(prefs.get("quiet_end") or "07:00")
    except ValueError:
        return None
    return (a, b) if a != b else None


def in_quiet(prefs: dict[str, str], now: datetime) -> bool:
    w = quiet_window(prefs)
    if not w:
        return False
    a, b, t = w[0], w[1], now.time().replace(tzinfo=None)
    return a <= t < b if a < b else (t >= a or t < b)  # 자정을 넘기는 구간


def snooze_until(choice: str, now: datetime, morning: dtime = dtime(9, 0),
                 rest: dict | None = None) -> datetime:
    """'10m'·'1h'·'60'(분)·'tomorrow'(내일 아침 9시) → 다시 알릴 시각.
    rest(공휴일)를 주면 '내일 아침'이 쉬는 날일 때 다음 근무일 아침으로 간다."""
    c = (choice or "").strip().lower()
    if c in ("tomorrow", "내일", "내일 아침"):
        from .core.daylist import next_workday

        day = now.date() + timedelta(days=1) if rest is None else next_workday(now.date(), rest)
        return datetime.combine(day, morning, now.tzinfo)
    if c.isdigit():
        return now + timedelta(minutes=int(c))
    from .core.schedule import parse_offset

    return now + parse_offset(c)


def send_test_message(store: PushStore, space: str, username: str | None = None, post=http_post) -> SendResult:
    only = store.subs(space, username) if username else None
    return store.broadcast(space, {"title": "✅ 알림 시험", "body": "이 기기로 일정 알림이 옵니다.", "url": "/alerts",
                                   "tag": "test", "renotify": True}, urgency="high", post=post, only=only)
