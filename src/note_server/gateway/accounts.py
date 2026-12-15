"""계정 저장소: ID/PW 계정, OAuth 클라이언트, 발급한 코드와 토큰.

- 비밀번호는 scrypt 해시로만 저장한다.
- 토큰과 코드는 sha256 해시로만 저장한다. 파일이 새어도 그대로 쓸 수 없다.
- identities 표는 나중에 authentik 같은 외부 계정을 내 계정에 연결하는 자리다.
  (provider, subject) -> username. 지금은 비어 있다.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from ..core.vault import GRADES

SCHEMA = """
create table if not exists users (
  username text primary key,
  pw_hash text not null,
  grade text not null,
  agent text not null,
  created real not null,
  disabled integer not null default 0
);
create table if not exists identities (
  provider text not null,
  subject text not null,
  username text not null references users(username) on delete cascade,
  linked real not null,
  primary key (provider, subject)
);
create table if not exists login_failures (
  username text primary key,
  count integer not null,
  last real not null
);
create table if not exists clients (
  client_id text primary key,
  info text not null,
  created real not null
);
create table if not exists pending (
  id text primary key,
  client_id text not null,
  params text not null,
  expires real not null
);
create table if not exists codes (
  code_hash text primary key,
  data text not null,
  expires real not null
);
create table if not exists tokens (
  token_hash text primary key,
  kind text not null,
  client_id text not null,
  username text not null,
  scopes text not null,
  resource text,
  expires real,
  pair text
);
"""

MAX_FAILURES = 5
LOCK_SECONDS = 600


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, salt, dk = stored.split("$")
    except ValueError:
        return False
    got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(got.hex(), dk)


_DUMMY = hash_password(secrets.token_hex(8))


@dataclass(frozen=True)
class User:
    username: str
    grade: str
    agent: str
    disabled: bool
    reviewer: bool = False  # 사람 계정: 승인 화면·일정·수집·노트 보기에 들어갈 수 있다
    space: str = ""  # 회원 공간. 비면 기본 공간. 이 계정(과 에이전트)은 이 공간만 본다


class Accounts:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("pragma foreign_keys = on")
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("pragma table_info(users)")}
        if "reviewer" not in cols:  # 이전 버전 파일 이전
            self.db.execute("alter table users add column reviewer integer not null default 0")
        if "space" not in cols:  # 회원 공간 이전: 기존 계정은 모두 기본 공간
            self.db.execute("alter table users add column space text not null default ''")
        if "dav_hash" not in cols:  # WebDAV 전용 비밀번호. 비면 WebDAV를 못 쓴다
            self.db.execute("alter table users add column dav_hash text")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _x(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self.db.execute(sql, args).fetchall()

    # --- 계정 ---
    def add_user(self, username: str, password: str, grade: str, agent: str | None = None,
                 reviewer: bool = False, space: str = "") -> None:
        if grade not in GRADES:
            raise ValueError(f"등급은 {', '.join(GRADES)} 중 하나입니다.")
        if len(password) < 12:
            raise ValueError("비밀번호는 12자 이상이어야 합니다.")
        if self.get_user(username):
            raise ValueError(f"이미 있는 계정입니다: {username}")
        self._x("insert into users (username, pw_hash, grade, agent, created, disabled, reviewer, space) "
                "values (?,?,?,?,?,0,?,?)",
                (username, hash_password(password), grade, agent or username, time.time(), int(reviewer), space))

    def set_space(self, username: str, space: str) -> None:
        """공간을 옮기면 발급된 토큰을 모두 끊는다(옛 공간에 붙어 있던 연결이 남지 않게)."""
        self._require(username)
        self._x("update users set space=? where username=?", (space, username))
        self.revoke_user_tokens(username)

    def set_reviewer(self, username: str, on: bool) -> None:
        self._require(username)
        self._x("update users set reviewer=? where username=?", (int(on), username))
        if not on:
            self._x("delete from tokens where username=? and kind='session'", (username,))

    # --- WebDAV 전용 비밀번호 ---
    def set_dav(self, username: str) -> str:
        """새 WebDAV 비밀번호를 만들어 돌려준다(한 번만 보인다). 예전 비밀번호는 바로 무효."""
        self._require(username)
        pw = secrets.token_urlsafe(18)
        self._x("update users set dav_hash=? where username=?", (hash_password(pw), username))
        return pw

    def clear_dav(self, username: str) -> None:
        self._require(username)
        self._x("update users set dav_hash=null where username=?", (username,))

    def dav_stamp(self, username: str) -> str | None:
        """지금 WebDAV 비밀번호의 해시(켜진 계정만). 비밀번호를 바꾸면 값이 바뀐다."""
        r = self._x("select dav_hash from users where username=? and disabled=0", (username,))
        return r[0][0] if r and r[0][0] else None

    def has_dav(self, username: str) -> bool:
        return self.dav_stamp(username) is not None

    def check_dav(self, username: str, password: str) -> bool:
        """WebDAV 로그인. 연속 실패가 쌓이면 잠시 잠근다(화면 로그인 잠금과 따로)."""
        key, now = "dav:" + username, time.time()
        f = self._x("select count, last from login_failures where username=?", (key,))
        if f and f[0][0] >= MAX_FAILURES and now - f[0][1] < LOCK_SECONDS:
            return False
        r = self._x("select dav_hash from users where username=? and disabled=0", (username,))
        stored = r[0][0] if r and r[0][0] else _DUMMY
        ok = check_password(password, stored) and bool(r and r[0][0])
        if not ok:
            cnt = (f[0][0] if f and now - f[0][1] < LOCK_SECONDS else 0) + 1
            self._x("insert or replace into login_failures values (?,?,?)", (key, cnt, now))
            return False
        if f:
            self._x("delete from login_failures where username=?", (key,))
        return True

    def set_password(self, username: str, password: str) -> None:
        if len(password) < 12:
            raise ValueError("비밀번호는 12자 이상이어야 합니다.")
        self._require(username)
        self._x("update users set pw_hash=? where username=?", (hash_password(password), username))
        self.revoke_user_tokens(username)

    def set_grade(self, username: str, grade: str) -> None:
        if grade not in GRADES:
            raise ValueError(f"등급은 {', '.join(GRADES)} 중 하나입니다.")
        self._require(username)
        self._x("update users set grade=? where username=?", (grade, username))

    def delete_user(self, username: str) -> None:
        self._require(username)
        self.revoke_user_tokens(username)
        self._x("delete from users where username=?", (username,))

    def get_user(self, username: str) -> User | None:
        r = self._x("select username, grade, agent, disabled, reviewer, space from users where username=?",
                    (username,))
        return User(r[0][0], r[0][1], r[0][2], bool(r[0][3]), bool(r[0][4]), r[0][5] or "") if r else None

    def list_users(self) -> list[User]:
        return [User(a, b, c, bool(d), bool(e), f or "") for a, b, c, d, e, f in
                self._x("select username, grade, agent, disabled, reviewer, space from users order by username")]

    def _require(self, username: str) -> None:
        if not self.get_user(username):
            raise ValueError(f"없는 계정입니다: {username}")

    def authenticate(self, username: str, password: str) -> tuple[User | None, str]:
        """(계정, 실패 사유). 연속 실패가 쌓이면 잠시 잠근다."""
        now = time.time()
        f = self._x("select count, last from login_failures where username=?", (username,))
        if f and f[0][0] >= MAX_FAILURES and now - f[0][1] < LOCK_SECONDS:
            return None, "locked"
        r = self._x("select pw_hash, disabled from users where username=?", (username,))
        ok = check_password(password, r[0][0] if r else _DUMMY) and bool(r) and not r[0][1]
        if not ok:
            cnt = (f[0][0] if f and now - f[0][1] < LOCK_SECONDS else 0) + 1
            self._x("insert or replace into login_failures values (?,?,?)", (username, cnt, now))
            return None, "invalid"
        self._x("delete from login_failures where username=?", (username,))
        return self.get_user(username), ""

    # --- 승인 화면 세션 ---
    def new_session(self, username: str, ttl: int = 12 * 3600) -> str:
        sid = secrets.token_urlsafe(32)
        self.save_token(sid, "session", "review", username, [], None, time.time() + ttl, None)
        return sid

    def session_user(self, sid: str) -> User | None:
        d = self.load_token(sid, "session") if sid else None
        u = self.get_user(d["username"]) if d else None
        return u if u and u.reviewer and not u.disabled else None

    # --- 외부 계정 연결 (authentik 등, 추후) ---
    def link_identity(self, provider: str, subject: str, username: str) -> None:
        self._require(username)
        self._x("insert or replace into identities values (?,?,?,?)", (provider, subject, username, time.time()))

    def user_for_identity(self, provider: str, subject: str) -> User | None:
        r = self._x("select username from identities where provider=? and subject=?", (provider, subject))
        return self.get_user(r[0][0]) if r else None

    # --- OAuth 저장 ---
    def save_client(self, client_id: str, info: dict) -> None:
        self._x("insert or replace into clients values (?,?,?)", (client_id, json.dumps(info), time.time()))

    def load_client(self, client_id: str) -> dict | None:
        r = self._x("select info from clients where client_id=?", (client_id,))
        return json.loads(r[0][0]) if r else None

    def save_pending(self, client_id: str, params: dict, ttl: int = 600) -> str:
        pid = secrets.token_urlsafe(24)
        self._x("delete from pending where expires < ?", (time.time(),))
        self._x("insert into pending values (?,?,?,?)", (pid, client_id, json.dumps(params), time.time() + ttl))
        return pid

    def load_pending(self, pid: str) -> tuple[str, dict] | None:
        r = self._x("select client_id, params, expires from pending where id=?", (pid,))
        if not r or r[0][2] < time.time():
            return None
        return r[0][0], json.loads(r[0][1])

    def drop_pending(self, pid: str) -> None:
        self._x("delete from pending where id=?", (pid,))

    def save_code(self, code: str, data: dict, ttl: int = 300) -> None:
        self._x("delete from codes where expires < ?", (time.time(),))
        self._x("insert into codes values (?,?,?)", (_h(code), json.dumps(data), time.time() + ttl))

    def load_code(self, code: str) -> dict | None:
        r = self._x("select data from codes where code_hash=?", (_h(code),))
        return json.loads(r[0][0]) if r else None

    def drop_code(self, code: str) -> None:
        self._x("delete from codes where code_hash=?", (_h(code),))

    def save_token(self, token: str, kind: str, client_id: str, username: str, scopes: list[str],
                   resource: str | None, expires: float | None, pair: str | None) -> None:
        self._x("delete from tokens where expires is not null and expires < ?", (time.time(),))
        self._x("insert into tokens values (?,?,?,?,?,?,?,?)",
                (_h(token), kind, client_id, username, " ".join(scopes), resource, expires,
                 _h(pair) if pair else None))

    def load_token(self, token: str, kind: str) -> dict | None:
        r = self._x("select client_id, username, scopes, resource, expires, pair from tokens "
                    "where token_hash=? and kind=?", (_h(token), kind))
        if not r:
            return None
        c, u, s, res, exp, pair = r[0]
        if exp is not None and exp < time.time():
            return None
        return {"client_id": c, "username": u, "scopes": s.split(), "resource": res, "expires": exp, "pair": pair}

    def drop_token(self, token: str) -> None:
        h = _h(token)
        r = self._x("select pair from tokens where token_hash=?", (h,))
        self._x("delete from tokens where token_hash=?", (h,))
        if r and r[0][0]:
            self._x("delete from tokens where token_hash=?", (r[0][0],))

    def revoke_user_tokens(self, username: str) -> None:
        self._x("delete from tokens where username=?", (username,))
