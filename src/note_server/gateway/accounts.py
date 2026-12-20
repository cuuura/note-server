"""계정 저장소: ID/PW 계정, OAuth 클라이언트, 발급한 코드와 토큰.

- 비밀번호는 scrypt 해시로만 저장한다.
- 토큰과 코드는 sha256 해시로만 저장한다. 파일이 새어도 그대로 쓸 수 없다.
- identities 표는 나중에 authentik 같은 외부 계정을 내 계정에 연결하는 자리다.
  (provider, subject) -> username. 지금은 비어 있다.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from ..core.upload_guard import sniff_image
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

USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
MAX_FAILURES = 5  # (아이디, IP) 짝 또는 아는 기기 하나의 연속 실패
LOCK_SECONDS = 600
IP_MAX_FAILURES = 20  # IP 하나가 10분 동안 (아이디를 바꿔 가며) 틀린 횟수
USER_MAX_FAILURES = 50  # 한 아이디가 1시간 동안 (여러 IP에서) 틀린 횟수
USER_LOCK_SECONDS = 3600
DEVICE_COOKIE = "note_dev"
DEVICE_TTL = 90 * 24 * 3600


def _public_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def client_ip(request) -> str:
    return request.client.host if getattr(request, "client", None) else ""


def set_device_cookie(response, accounts: "Accounts", request, username: str, secure: bool) -> None:
    """로그인에 성공한 기기를 기억한다. 남이 이 아이디를 잠가도 이 기기는 로그인할 수 있다."""
    tok = accounts.device_token(username, request.cookies.get(DEVICE_COOKIE, ""))
    response.set_cookie(DEVICE_COOKIE, tok, max_age=DEVICE_TTL, path="/", httponly=True, secure=secure, samesite="lax")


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


AVATAR_MAX = 300_000  # 브라우저가 256px로 줄여 올리므로 보통 30KB 안팎


def avatar_type(data: bytes) -> str | None:
    """프로필 사진 형식. PNG·JPEG·WebP만, 구조·크기(4096px 이하)를 확인하고 HTML·스크립트가 섞이면 거부."""
    return sniff_image(data, allow=("image/jpeg", "image/png", "image/webp"), max_side=4096)


@dataclass(frozen=True)
class User:
    username: str
    grade: str
    agent: str
    disabled: bool
    reviewer: bool = False  # 사람 계정: 승인 화면·일정·수집·노트 보기에 들어갈 수 있다
    space: str = ""  # 회원 공간. 비면 기본 공간. 이 계정(과 에이전트)은 이 공간만 본다
    admin: bool = False  # 회원 관리 콘솔(/admin)에 들어갈 수 있다. 검토자(사람 계정)만 될 수 있다
    created: float = 0.0
    mcp_grade: str = "draft"  # 사람 계정을 AI 앱(MCP)으로 연결할 때의 등급
    avatar: int = 0  # 프로필 사진 버전(바꿀 때마다 오름). 0이면 사진 없음(첫 글자 동그라미)
    nickname: str = ""  # 화면에 보이는 이름(비면 아이디). 로그인·작성자 기록에는 쓰지 않는다

    @property
    def display(self) -> str:
        return self.nickname or self.username

    @property
    def ai_name(self) -> str:
        """사람 계정으로 연결한 AI가 남기는 이름(작성자·커밋). 사람이 한 일과 섞이지 않게."""
        return f"{self.agent}-ai"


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
        if "admin" not in cols:  # 회원 관리 콘솔. 처음엔 기본 공간의 검토자(운영자)를 관리자로 둔다
            self.db.execute("alter table users add column admin integer not null default 0")
            self.db.execute("update users set admin=1 where reviewer=1 and space='' and disabled=0")
        if "mcp_grade" not in cols:  # 사람 계정으로 연결한 AI 앱(MCP)의 등급
            self.db.execute("alter table users add column mcp_grade text not null default 'draft'")
        if "avatar" not in cols:  # 프로필 사진(작게 줄인 이미지 바이트)과 버전
            self.db.execute("alter table users add column avatar blob")
            self.db.execute("alter table users add column avatar_ver integer not null default 0")
        if "nickname" not in cols:
            self.db.execute("alter table users add column nickname text not null default ''")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _x(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self.db.execute(sql, args).fetchall()

    # --- 계정 ---
    def add_user(self, username: str, password: str, grade: str, agent: str | None = None,
                 reviewer: bool = False, space: str = "", admin: bool = False) -> None:
        if not USERNAME.match(username or ""):
            raise ValueError("아이디는 영문 소문자·숫자·.·-·_ 로 2~32자, 첫 글자는 영문 소문자나 숫자입니다.")
        if grade not in GRADES:
            raise ValueError(f"등급은 {', '.join(GRADES)} 중 하나입니다.")
        if len(password) < 12:
            raise ValueError("비밀번호는 12자 이상이어야 합니다.")
        if self.get_user(username):
            raise ValueError(f"이미 있는 계정입니다: {username}")
        self._x("insert into users (username, pw_hash, grade, agent, created, disabled, reviewer, space) "
                "values (?,?,?,?,?,0,?,?)",
                (username, hash_password(password), grade, agent or username, time.time(), int(reviewer or admin),
                 space))
        if admin:
            self._x("update users set admin=1 where username=?", (username,))

    def has_users(self) -> bool:
        return bool(self._x("select 1 from users limit 1"))

    def create_first_admin(self, username: str, password: str) -> bool:
        """새로 설치한 서버의 첫 계정을 관리자로 만든다(기본 공간, full, 검토자).
        계정이 하나라도 있으면 아무것도 하지 않고 False. 동시에 두 명이 보내도 한 명만 된다."""
        if not USERNAME.match(username or ""):
            raise ValueError("아이디는 영문 소문자·숫자·.·-·_ 로 2~32자, 첫 글자는 영문 소문자나 숫자입니다.")
        if len(password) < 12:
            raise ValueError("비밀번호는 12자 이상이어야 합니다.")
        pw = hash_password(password)
        with self._lock:
            cur = self.db.execute(
                "insert into users (username, pw_hash, grade, agent, created, disabled, reviewer, space, admin) "
                "select ?,?,'full',?,?,0,1,'',1 where not exists (select 1 from users)",
                (username, pw, username, time.time()))
            return cur.rowcount == 1

    def set_space(self, username: str, space: str) -> None:
        """공간을 옮기면 발급된 토큰을 모두 끊는다(옛 공간에 붙어 있던 연결이 남지 않게)."""
        self._require(username)
        self._x("update users set space=? where username=?", (space, username))
        self.revoke_user_tokens(username)

    def set_reviewer(self, username: str, on: bool) -> None:
        u = self._require(username)
        if not on and u.admin:
            raise ValueError("관리자 계정은 검토 권한을 끌 수 없습니다. 먼저 관리자를 해제하세요.")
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

    def check_dav(self, username: str, password: str, ip: str = "") -> bool:
        """WebDAV 로그인. 실패가 쌓이면 잠시 잠근다(화면 로그인 잠금과 따로)."""
        keys = self._limit_keys("dav", username, ip)
        if self._limited(keys):
            return False
        r = self._x("select dav_hash from users where username=? and disabled=0", (username,))
        stored = r[0][0] if r and r[0][0] else _DUMMY
        ok = check_password(password, stored) and bool(r and r[0][0])
        if not ok:
            self._count_failure(keys)
            return False
        self._clear_failures(keys)
        return True

    # --- 사람 계정의 AI 앱(MCP) 연결: 같은 아이디·비밀번호, 등급만 따로 ---
    def set_mcp_grade(self, username: str, grade: str) -> None:
        if grade not in GRADES:
            raise ValueError(f"등급은 {', '.join(GRADES)} 중 하나입니다.")
        self._require(username)
        self._x("update users set mcp_grade=? where username=?", (grade, username))

    def revoke_app_tokens(self, username: str) -> None:
        """MCP로 연결한 앱의 토큰만 끊는다(화면 로그인은 그대로)."""
        self._x("delete from tokens where username=? and kind in ('access','refresh')", (username,))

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
        self._keep_last_admin(self._require(username))
        self.revoke_user_tokens(username)
        self._x("delete from users where username=?", (username,))

    _COLS = "username, grade, agent, disabled, reviewer, space, admin, created, mcp_grade, avatar_ver, nickname"

    @staticmethod
    def _row(r: tuple) -> User:
        return User(r[0], r[1], r[2], bool(r[3]), bool(r[4]), r[5] or "", bool(r[6]), r[7] or 0.0, r[8] or "draft",
                    r[9] or 0, r[10] or "")

    def get_user(self, username: str) -> User | None:
        r = self._x(f"select {self._COLS} from users where username=?", (username,))
        return self._row(r[0]) if r else None

    def list_users(self) -> list[User]:
        return [self._row(r) for r in self._x(f"select {self._COLS} from users order by username")]

    # --- 프로필 사진 ---
    def set_avatar(self, username: str, data: bytes | None) -> None:
        """사진을 바꾸거나(data) 지운다(None). 형식·크기 검사는 avatar_type()으로 미리 한다."""
        self._require(username)
        if data is not None and (len(data) > AVATAR_MAX or not avatar_type(data)):
            raise ValueError("사진은 PNG·JPEG·WebP, 300KB 이하만 됩니다.")
        self._x("update users set avatar=?, avatar_ver=? where username=?",
                (data, (int(time.time() * 1000) % 2_000_000_000) if data else 0, username))

    def set_nickname(self, username: str, nickname: str) -> str:
        """화면 이름을 바꾼다. 앞뒤 공백·제어 문자는 빼고 20자까지. 빈 값이면 아이디로 돌아간다."""
        self._require(username)
        nick = " ".join("".join(c for c in nickname if c.isprintable()).split())
        if len(nick) > 20:
            raise ValueError("닉네임은 20자까지입니다.")
        self._x("update users set nickname=? where username=?", (nick, username))
        return nick

    def get_avatar(self, username: str) -> bytes | None:
        r = self._x("select avatar from users where username=?", (username,))
        return bytes(r[0][0]) if r and r[0][0] else None

    def _require(self, username: str) -> User:
        u = self.get_user(username)
        if not u:
            raise ValueError(f"없는 계정입니다: {username}")
        return u

    def _admins(self) -> int:
        return self._x("select count(*) from users where admin=1 and disabled=0")[0][0]

    def _keep_last_admin(self, u: User) -> None:
        if u.admin and not u.disabled and self._admins() <= 1:
            raise ValueError("마지막 관리자입니다. 다른 관리자를 먼저 만드세요.")

    # --- 관리 콘솔 ---
    def set_admin(self, username: str, on: bool) -> None:
        """관리자는 화면에 로그인해야 하므로 검토 권한도 같이 켠다."""
        u = self._require(username)
        if not on:
            self._keep_last_admin(u)
            self._x("update users set admin=0 where username=?", (username,))
        else:
            self._x("update users set admin=1, reviewer=1 where username=?", (username,))

    def set_disabled(self, username: str, off: bool) -> None:
        """끄면 로그인·MCP·WebDAV 모두 막고 발급된 토큰을 끊는다. 다시 켜면 예전 비밀번호 그대로."""
        u = self._require(username)
        if off:
            self._keep_last_admin(u)
        self._x("update users set disabled=? where username=?", (int(off), username))
        if off:
            self.revoke_user_tokens(username)

    def set_agent(self, username: str, agent: str) -> None:
        self._require(username)
        agent = agent.strip()
        if not agent:
            raise ValueError("에이전트 이름이 비었습니다.")
        self._x("update users set agent=? where username=?", (agent, username))

    def token_counts(self) -> dict[str, dict[str, int]]:
        """계정별 살아 있는 토큰 수: {'아이디': {'session': n, 'access': n, ...}}."""
        self._x("delete from tokens where expires is not null and expires < ?", (time.time(),))
        out: dict[str, dict[str, int]] = {}
        for u, k, n in self._x("select username, kind, count(*) from tokens group by username, kind"):
            out.setdefault(u, {})[k] = n
        return out

    # --- 로그인 실패 제한 ---
    # 잠금을 아이디 하나로만 걸면 남이 틀린 비밀번호를 몇 번 보내 주인을 못 들어오게 할 수 있다.
    # 그래서 (아이디, 보낸 곳 IP) 짝으로 잠그고, IP 하나가 여러 아이디를 찔러 보는 것과
    # 여러 IP가 한 아이디를 찔러 보는 것은 더 높은 횟수에서 따로 잠근다.
    # 전에 로그인에 성공한 기기(기기 쿠키)는 그 기기만의 횟수를 써서, 남이 만든 잠금에 걸리지 않는다.
    def _limit_keys(self, scope: str, username: str, ip: str, device: str = "") -> list[tuple[str, int, int]]:
        """(열쇠, 최대 실패 수, 기간 초) 목록. 하나라도 차면 잠긴 것이다."""
        user, ip = username[:64], (ip or "")[:64]
        if device:
            d = self.load_token(device, "device")
            if d and d["username"] == username:
                return [(f"{scope}-dev:{_h(device)[:32]}", MAX_FAILURES, LOCK_SECONDS)]
        keys = [(f"{scope}-pair:{user}|{ip}", MAX_FAILURES, LOCK_SECONDS)]
        if ip:
            if _public_ip(ip):  # 사설망 주소는 프록시나 집 안 기기라 여러 사람이 함께 쓴다: IP 전체를 잠그지 않는다
                keys.append((f"{scope}-ip:{ip}", IP_MAX_FAILURES, LOCK_SECONDS))
            keys.append((f"{scope}-user:{user}", USER_MAX_FAILURES, USER_LOCK_SECONDS))
        return keys

    def _limited(self, keys: list[tuple[str, int, int]]) -> bool:
        now = time.time()
        for key, most, window in keys:
            f = self._x("select count, last from login_failures where username=?", (key,))
            if f and f[0][0] >= most and now - f[0][1] < window:
                return True
        return False

    def _count_failure(self, keys: list[tuple[str, int, int]]) -> None:
        now = time.time()
        self._x("delete from login_failures where last < ?", (now - 2 * USER_LOCK_SECONDS,))
        for key, _, window in keys:
            f = self._x("select count, last from login_failures where username=?", (key,))
            cnt = (f[0][0] if f and now - f[0][1] < window else 0) + 1
            self._x("insert or replace into login_failures values (?,?,?)", (key, cnt, now))

    def _clear_failures(self, keys: list[tuple[str, int, int]]) -> None:
        for key, _, _ in keys:
            if "-ip:" not in key:  # IP 횟수는 한 계정 성공으로 지우지 않는다(여러 아이디 찔러 보기)
                self._x("delete from login_failures where username=?", (key,))

    def authenticate(self, username: str, password: str, ip: str = "", device: str = "") -> tuple[User | None, str]:
        """(계정, 실패 사유). ip는 보낸 곳 주소, device는 전에 로그인한 기기의 쿠키 값(없으면 빈 값)."""
        keys = self._limit_keys("web", username, ip, device)
        if self._limited(keys):
            return None, "locked"
        r = self._x("select pw_hash, disabled from users where username=?", (username,))
        ok = check_password(password, r[0][0] if r else _DUMMY) and bool(r) and not r[0][1]
        if not ok:
            self._count_failure(keys)
            return None, "invalid"
        self._clear_failures(keys)
        return self.get_user(username), ""

    def device_token(self, username: str, current: str = "") -> str:
        """로그인에 성공한 기기에 줄 쿠키 값. 이미 이 계정의 것이면 그대로 쓴다. 비밀번호를 바꾸면 모두 무효."""
        d = self.load_token(current, "device") if current else None
        if d and d["username"] == username:
            return current
        tok = secrets.token_urlsafe(32)
        self.save_token(tok, "device", "device", username, [], None, time.time() + DEVICE_TTL, None)
        return tok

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
