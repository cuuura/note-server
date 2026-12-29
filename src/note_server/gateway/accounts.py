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
create table if not exists passkeys (
  cred_id text primary key,
  username text not null references users(username) on delete cascade,
  public_key blob not null,
  sign_count integer not null default 0,
  name text not null default '',
  created real not null,
  last_used real
);
create table if not exists sessions (
  token_hash text primary key,
  device text not null,
  label text not null,
  created real not null,
  last real not null
);
create table if not exists app_links (
  username text not null references users(username) on delete cascade,
  client_id text not null,
  created real not null,
  last real not null,
  primary key (username, client_id)
);
create table if not exists invites (
  token_hash text primary key,
  memo text not null,
  by text not null,
  created real not null,
  expires real not null
);
create table if not exists applications (
  username text primary key,
  pw_hash text not null,
  note text not null,
  created real not null
);
create table if not exists settings (
  k text primary key,
  v text not null
);
create table if not exists quotas (
  space text primary key,
  bytes integer not null,
  told integer not null default 0
);
create table if not exists admin_log (
  id integer primary key autoincrement,
  at real not null,
  actor text not null,
  kind text not null,
  target text not null default '',
  text text not null,
  detail text not null default ''
);
create table if not exists claude_links (
  username text primary key references users(username) on delete cascade,
  routine text not null,
  token text not null,
  created real not null,
  last real,
  error text not null default ''
);
"""

USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
MAX_FAILURES = 5  # (아이디, IP) 짝 또는 아는 기기 하나의 연속 실패
LOCK_SECONDS = 600
IP_MAX_FAILURES = 20  # IP 하나가 10분 동안 (아이디를 바꿔 가며) 틀린 횟수
USER_MAX_FAILURES = 50  # 한 아이디가 1시간 동안 (여러 IP에서) 틀린 횟수
USER_LOCK_SECONDS = 3600
SECRET_METHODS = ("password", "totp", "passkey")  # 비밀 노트를 열 때 물을 수 있는 것
SESSION_TTL = 30 * 86400  # 웹 로그인이 유지되는 시간. 쓸 때마다 다시 이만큼 늘어난다(2026-12-29 사용자 결정)
COOKIE_TTL = 400 * 86400  # 로그인 쿠키를 브라우저에 두는 시간(브라우저가 허용하는 최대). 끝나는 때는 서버의 SESSION_TTL이 정한다
# 한 번 인증하면 비밀 노트를 열어 두는 시간(분). 로그인마다 따로다. 로그인이 길어져도 이것은 12시간을 넘기지 않는다
SECRET_MINUTES = {1: "1분", 5: "5분", 15: "15분", 30: "30분", 60: "1시간", 240: "4시간",
                  720: "12시간"}
SECRET_DEFAULT = 15
DEVICE_COOKIE = "note_dev"
DEVICE_TTL = 90 * 24 * 3600
NEW_PW_TTL = 600  # 임시 비밀번호로 들어온 회원이 새 비밀번호를 정하는 시간
TOUCH_EVERY = 60  # 마지막으로 쓴 시각을 이 간격(초)보다 자주 적지 않는다


def _public_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def client_ip(request) -> str:
    return request.client.host if getattr(request, "client", None) else ""


def device_label(ua: str) -> str:
    """브라우저가 밝힌 이름으로 만든 기기 이름. 예: Windows · Chrome."""
    ua = ua or ""
    os_ = next((n for k, n in (("iPhone", "아이폰"), ("iPad", "아이패드"), ("Android", "안드로이드"),
                                ("Windows", "Windows"), ("Mac OS", "Mac"), ("Linux", "Linux")) if k in ua), "기기")
    br = next((n for k, n in (("Edg/", "Edge"), ("SamsungBrowser", "삼성 인터넷"), ("Firefox", "Firefox"),
                               ("Chrome", "Chrome"), ("Safari", "Safari")) if k in ua), "브라우저")
    return f"{os_} · {br}"


def set_device_cookie(response, accounts: "Accounts", request, username: str, secure: bool) -> str:
    """로그인에 성공한 기기를 기억한다. 남이 이 아이디를 잠가도 이 기기는 로그인할 수 있다."""
    tok = accounts.device_token(username, request.cookies.get(DEVICE_COOKIE, ""))
    response.set_cookie(DEVICE_COOKIE, tok, max_age=DEVICE_TTL, path="/", httponly=True, secure=secure, samesite="lax")
    return tok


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
    totp: bool = False  # TOTP(인증 앱 6자리)를 등록했다. MCP(AI 앱) 연결 때는 항상 묻는다
    totp_web: bool = True  # 웹 화면에 비밀번호로 로그인할 때도 TOTP를 묻는다(본인이 끌 수 있다)
    secret_lock: str = ""  # 비밀 노트를 열 때 다시 물을 방법(SECRET_METHODS를 쉼표로, 하나만 통과하면 된다). 비면 묻지 않는다
    secret_minutes: int = SECRET_DEFAULT  # 비밀 노트 인증을 유지하는 시간(SECRET_MINUTES 중 하나)
    must_change: bool = False  # 관리자가 정해 준 임시 비밀번호: 웹에 처음 로그인할 때 본인이 새로 정한다
    pw_changed: float = 0.0  # 비밀번호를 마지막으로 바꾼 때(모르면 0)
    welcome: bool = False  # 새 회원: 처음 로그인하면 AI 앱 연결 안내를 한 번 보여 준다
    left_at: float = 0.0  # 나간 때. 0이면 나가지 않음(나가 있는 동안 disabled도 켜져 있다). members.py가 다룬다
    left_state: int = 0  # 0 보관 중, 1 삭제가 가깝다고 알림, 2 지우는 중(되살릴 수 없음)
    left_with: str = ""  # 이 회원이 나갈 때 같이 멈춘 에이전트 계정

    @property
    def gone(self) -> bool:
        """나갔거나, 나간 회원과 함께 멈춘 계정."""
        return bool(self.left_at or self.left_with)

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
        self._touched: dict[str, float] = {}  # 마지막 사용 시각을 적은 때(메모리에만)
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
        if "totp_secret" not in cols:  # 2단계 인증(TOTP)·패스키
            self.db.execute("alter table users add column totp_secret text")
            self.db.execute("alter table users add column totp_web integer not null default 1")
            self.db.execute("alter table users add column totp_last integer not null default 0")
            self.db.execute("alter table users add column totp_recovery text not null default '[]'")
            self.db.execute("alter table users add column webauthn_id text")
        for col, decl in (("secret_lock", "text not null default ''"),  # 비밀 노트 열 때 인증(기본 꺼짐)
                          ("secret_minutes", f"integer not null default {SECRET_DEFAULT}"),
                          ("must_change", "integer not null default 0"), ("pw_changed", "real"),
                          ("welcome", "integer not null default 0"), ("left_at", "real not null default 0"),
                          ("left_state", "integer not null default 0"), ("left_with", "text not null default ''")):
            if col in cols:
                continue
            try:
                self.db.execute(f"alter table users add column {col} {decl}")
            except sqlite3.OperationalError as e:  # 창구와 수집 컨테이너가 동시에 뜨면 다른 쪽이 먼저 넣었을 수 있다
                if "duplicate column" not in str(e):
                    raise
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _x(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self.db.execute(sql, args).fetchall()

    # --- 계정 ---
    def add_user(self, username: str, password: str, grade: str, agent: str | None = None,
                 reviewer: bool = False, space: str = "", admin: bool = False, temporary: bool = False,
                 pw_hash: str = "", welcome: bool = False) -> None:
        """temporary면 웹에 처음 로그인할 때 본인이 새 비밀번호를 정해야 한다. pw_hash는 가입 신청 때 이미 받아 둔 해시."""
        if not USERNAME.match(username or ""):
            raise ValueError("아이디는 영문 소문자·숫자·.·-·_ 로 2~32자, 첫 글자는 영문 소문자나 숫자입니다.")
        if grade not in GRADES:
            raise ValueError(f"등급은 {', '.join(GRADES)} 중 하나입니다.")
        if not pw_hash and len(password) < 12:
            raise ValueError("비밀번호는 12자 이상이어야 합니다.")
        if self.get_user(username):
            raise ValueError(f"이미 있는 계정입니다: {username}")
        self._x("insert into users (username, pw_hash, grade, agent, created, disabled, reviewer, space, must_change, welcome) "
                "values (?,?,?,?,?,0,?,?,?,?)",
                (username, pw_hash or hash_password(password), grade, agent or username, time.time(), int(reviewer or admin),
                 space, int(temporary), int(welcome or temporary)))
        if admin:
            self._x("update users set admin=1 where username=?", (username,))

    def seen_welcome(self, username: str) -> None:
        self._x("update users set welcome=0 where username=?", (username,))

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
        self._x("delete from tokens where username=? and kind in ('access','refresh','retired')", (username,))
        self._x("delete from codes where json_extract(data, '$.subject')=?", (username,))
        self._x("delete from app_links where username=?", (username,))

    def set_password(self, username: str, password: str, temporary: bool = False) -> None:
        """비밀번호를 정하고 모든 연결을 끊는다. temporary면 다음 웹 로그인 때 본인이 새로 정해야 한다."""
        self._store_password(username, password, temporary)
        self.revoke_user_tokens(username)

    def _store_password(self, username: str, password: str, temporary: bool) -> None:
        if len(password) < 12:
            raise ValueError("비밀번호는 12자 이상이어야 합니다.")
        self._require(username)
        self._x("update users set pw_hash=?, must_change=?, pw_changed=? where username=?",
                (hash_password(password), int(temporary), time.time(), username))

    def change_password(self, username: str, password: str, sid: str = "", device: str = "") -> None:
        """본인이 바꾼다. 지금 쓰는 로그인(sid)과 기기만 남기고 다른 기기와 AI 앱은 끊는다."""
        r = self._x("select pw_hash from users where username=?", (username,))
        if r and check_password(password, r[0][0]):
            raise ValueError("지금 비밀번호와 다른 비밀번호를 넣어 주세요.")
        self._store_password(username, password, False)
        self.revoke_user_tokens(username, keep=(sid, "secret:" + sid, device) if sid else ())

    # 임시 비밀번호로 들어온 회원: 새 비밀번호를 정하기 전에는 로그인(세션)을 주지 않는다
    def begin_new_password(self, username: str) -> str:
        tok = secrets.token_urlsafe(32)
        self.save_token(tok, "newpw", "web", username, [], None, time.time() + NEW_PW_TTL, None)
        return tok

    def finish_new_password(self, token: str, password: str) -> User | None:
        """새 비밀번호를 정한 계정. 표가 만료됐으면 None."""
        d = self.load_token(token, "newpw") if token else None
        u = self.get_user(d["username"]) if d else None
        if not u or u.disabled:
            return None
        self.change_password(u.username, password)  # 표도 같이 지워진다
        return self.get_user(u.username)

    def set_grade(self, username: str, grade: str) -> None:
        if grade not in GRADES:
            raise ValueError(f"등급은 {', '.join(GRADES)} 중 하나입니다.")
        self._require(username)
        self._x("update users set grade=? where username=?", (grade, username))

    def delete_user(self, username: str) -> None:
        self._keep_last_admin(self._require(username))
        self.revoke_user_tokens(username)
        self._x("delete from users where username=?", (username,))

    _COLS = ("username, grade, agent, disabled, reviewer, space, admin, created, mcp_grade, avatar_ver, nickname, "
             "totp_secret is not null, totp_web, secret_lock, secret_minutes, must_change, pw_changed, "
             "welcome, left_at, left_state, left_with")

    @staticmethod
    def _row(r: tuple) -> User:
        return User(r[0], r[1], r[2], bool(r[3]), bool(r[4]), r[5] or "", bool(r[6]), r[7] or 0.0, r[8] or "draft",
                    r[9] or 0, r[10] or "", bool(r[11]), bool(r[12]), r[13] or "",
                    r[14] or SECRET_DEFAULT, bool(r[15]), r[16] or 0.0,
                    bool(r[17]), r[18] or 0.0, r[19] or 0, r[20] or "")

    def get_user(self, username: str) -> User | None:
        r = self._x(f"select {self._COLS} from users where username=?", (username,))
        return self._row(r[0]) if r else None

    def list_users(self) -> list[User]:
        return [self._row(r) for r in self._x(f"select {self._COLS} from users order by username")]

    # --- 회원의 Claude 연결(정리 자동 실행) ---
    def set_claude(self, username: str, routine: str, token: str) -> None:
        """토큰은 실행할 때 그대로 보내야 해서 해시로 바꾸지 못한다. 이 파일 밖으로 내보이지 않는다."""
        self._require(username)
        self._x("insert or replace into claude_links (username, routine, token, created) values (?,?,?,?)",
                (username, routine, token, time.time()))

    def drop_claude(self, username: str) -> None:
        self._x("delete from claude_links where username=?", (username,))

    def claude(self, username: str) -> dict | None:
        """{routine, token, created, last(마지막 실행), error(마지막 실행이 안 된 까닭)}."""
        r = self._x("select routine, token, created, last, error from claude_links where username=?", (username,))
        return dict(zip(("routine", "token", "created", "last", "error"), r[0])) if r else None

    def claude_ran(self, username: str, error: str = "") -> None:
        self._x("update claude_links set last=?, error=? where username=?", (time.time(), error, username))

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
        if u.gone and not off:
            raise ValueError("나간 회원이에요. 회원 관리의 '나간 회원'에서 되살려 주세요.")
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

    def device_user(self, token: str) -> User | None:
        """전에 로그인한 기기의 쿠키가 가리키는 계정. 로그인을 대신하지 않는다(공유 파일을 담아 둘 곳을 정할 때만)."""
        d = self.load_token(token, "device") if token else None
        return self.get_user(d["username"]) if d else None

    def device_token(self, username: str, current: str = "") -> str:
        """로그인에 성공한 기기에 줄 쿠키 값. 이미 이 계정의 것이면 그대로 쓴다. 비밀번호를 바꾸면 모두 무효."""
        d = self.load_token(current, "device") if current else None
        if d and d["username"] == username:
            return current
        tok = secrets.token_urlsafe(32)
        self.save_token(tok, "device", "device", username, [], None, time.time() + DEVICE_TTL, None)
        return tok

    # --- 승인 화면 세션 ---
    def new_session(self, username: str, ttl: int = SESSION_TTL, label: str = "", device: str = "") -> str:
        """device는 기기 쿠키 값. 같은 기기의 로그인을 한 줄로 묶고 함께 끊는 데 쓴다."""
        sid, now = secrets.token_urlsafe(32), time.time()
        self.save_token(sid, "session", "review", username, [], None, now + ttl, None)
        self._x("delete from sessions where token_hash not in (select token_hash from tokens where kind='session')")
        self._x("insert into sessions values (?,?,?,?,?)", (_h(sid), _h(device) if device else _h(sid), label, now, now))
        return sid

    def session_user(self, sid: str) -> User | None:
        d = self.load_token(sid, "session") if sid else None
        u = self.get_user(d["username"]) if d else None
        if not u or not u.reviewer or u.disabled:
            return None
        if self._due("s:" + _h(sid)):
            now = time.time()
            self._x("update sessions set last=? where token_hash=?", (now, _h(sid)))
            self._x("update tokens set expires=? where token_hash=? and kind='session'", (now + SESSION_TTL, _h(sid)))
        return u

    def _due(self, key: str) -> bool:
        """마지막 사용 시각을 다시 적을 때가 됐나. 요청마다 쓰지 않게 한다."""
        now = time.time()
        if now - self._touched.get(key, 0) < TOUCH_EVERY:
            return False
        if len(self._touched) > 1000:
            self._touched.clear()
        self._touched[key] = now
        return True

    # --- 로그인한 기기와 AI 앱 목록 ---
    def knows_device(self, username: str, device: str) -> bool:
        d = self.load_token(device, "device") if device else None
        return bool(d and d["username"] == username)

    def has_devices(self, username: str) -> bool:
        return bool(self._x("select 1 from tokens where username=? and kind='device' and expires > ? limit 1",
                            (username, time.time())))

    def device_key(self, sid: str) -> str:
        """이 로그인이 속한 기기의 열쇠(목록에서 '지금 이 기기'를 고를 때)."""
        r = self._x("select device from sessions where token_hash=?", (_h(sid),))
        return r[0][0] if r else _h(sid)

    def devices(self, username: str) -> list[dict]:
        """로그인이 살아 있는 기기. 같은 기기의 로그인은 하나로 묶고, 최근에 쓴 것부터."""
        out: dict[str, dict] = {}
        for h, dev, label, created, last in self._x(
                "select t.token_hash, s.device, s.label, s.created, s.last from tokens t "
                "left join sessions s on s.token_hash=t.token_hash "
                "where t.username=? and t.kind='session' and (t.expires is null or t.expires > ?) "
                "order by s.last desc", (username, time.time())):
            d = out.setdefault(dev or h, {"key": dev or h, "label": label or "", "created": created or 0.0,
                                          "last": last or 0.0})
            d["created"] = max(d["created"], created or 0.0)
        return list(out.values())

    def drop_device(self, username: str, key: str) -> bool:
        """기기 하나의 로그인을 모두 끊고, 아는 기기에서도 뺀다. key는 devices()의 key."""
        hit = any(d["key"] == key for d in self.devices(username))
        self._x("delete from tokens where username=? and kind='session' and (token_hash=? or token_hash in "
                "(select token_hash from sessions where device=?))", (username, key, key))
        self._x("delete from tokens where username=? and kind='device' and token_hash=?", (username, key))
        return hit

    def apps(self, username: str) -> list[dict]:
        """이 계정으로 연결된 AI 앱(MCP). 최근에 쓴 것부터. created·last는 모르면 0."""
        rows = self._x("select t.client_id, max(l.created), max(l.last), c.info from tokens t "
                       "left join app_links l on l.username=t.username and l.client_id=t.client_id "
                       "left join clients c on c.client_id=t.client_id "
                       "where t.username=? and t.kind in ('access','refresh') and (t.expires is null or t.expires > ?) "
                       "group by t.client_id", (username, time.time()))
        out = [{"id": cid, "name": self._app_name(info), "created": created or 0.0, "last": last or 0.0}
               for cid, created, last, info in rows]
        return sorted(out, key=lambda a: -a["last"])

    @staticmethod
    def _app_name(info: str | None) -> str:
        name = (json.loads(info).get("client_name") if info else "") or ""
        return " ".join(str(name).split())[:40] or "이름 없는 앱"

    def app_name(self, client_id: str) -> str:
        r = self._x("select info from clients where client_id=?", (client_id,))
        return self._app_name(r[0][0] if r else None)

    def link_app(self, username: str, client_id: str) -> bool:
        """AI 앱이 로그인해 연결됐다. 처음 보는 연결이면 True."""
        known = bool(self._x("select 1 from app_links where username=? and client_id=?", (username, client_id))
                     or self._x("select 1 from tokens where username=? and client_id=? and kind in ('access','refresh')",
                                (username, client_id)))
        now = time.time()
        self._x("insert into app_links values (?,?,?,?) on conflict(username, client_id) do update set last=excluded.last",
                (username, client_id, now, now))
        return not known

    def touch_app(self, username: str, client_id: str) -> None:
        if self._due(f"a:{username}|{client_id}"):  # 이 기능 전에 연결한 앱은 연결한 날을 모른다(0)
            self._x("insert into app_links values (?,?,0,?) on conflict(username, client_id) do update set last=excluded.last",
                    (username, client_id, time.time()))

    def drop_app(self, username: str, client_id: str) -> bool:
        hit = any(a["id"] == client_id for a in self.apps(username))
        self._x("delete from tokens where username=? and client_id=? and kind in ('access','refresh','retired')", (username, client_id))
        self._x("delete from codes where json_extract(data, '$.subject')=? and json_extract(data, '$.client_id')=?",
                (username, client_id))
        self._x("delete from app_links where username=? and client_id=?", (username, client_id))
        return hit

    # --- 2단계 인증: TOTP(인증 앱 6자리) ---
    MFA_TTL = 300  # 비밀번호 단계를 지나고 코드를 넣기까지

    def totp_setup(self, username: str) -> tuple[str, str]:
        """켜기 전 준비: 새 비밀 키를 만들어 (준비 번호, 키). 코드를 한 번 맞혀야(totp_enable) 켜진다."""
        from .mfa import new_secret

        self._require(username)
        secret = new_secret()
        return self.save_pending(f"totp-setup:{username}", {"secret": secret}, ttl=900), secret

    def totp_setup_secret(self, username: str, pid: str) -> str | None:
        p = self.load_pending(pid) if pid else None
        return p[1].get("secret") if p and p[0] == f"totp-setup:{username}" else None

    def totp_enable(self, username: str, pid: str, code: str) -> list[str]:
        """준비한 키로 만든 코드가 맞으면 켜고, 복구 코드(한 번만 보여 줌)를 돌려준다."""
        from .mfa import hash_recovery, match_step, new_recovery_codes

        secret = self.totp_setup_secret(username, pid)
        if not secret:
            raise ValueError("설정 시간이 지났어요. 처음부터 다시 해 주세요.")
        step = match_step(secret, code)
        if step is None:
            raise ValueError("코드가 맞지 않아요. 인증 앱에 지금 보이는 6자리를 넣어 주세요(휴대폰 시계가 맞는지도 확인).")
        codes = new_recovery_codes()
        self._x("update users set totp_secret=?, totp_last=?, totp_recovery=?, totp_web=1 where username=?",
                (secret, step, json.dumps([hash_recovery(c) for c in codes]), username))
        self.drop_pending(pid)
        return codes

    def totp_disable(self, username: str) -> None:
        self._require(username)
        self._x("update users set totp_secret=null, totp_last=0, totp_recovery='[]' where username=?", (username,))

    def set_totp_web(self, username: str, on: bool) -> None:
        self._require(username)
        self._x("update users set totp_web=? where username=?", (int(on), username))

    def new_recovery_codes(self, username: str) -> list[str]:
        from .mfa import hash_recovery, new_recovery_codes

        if not self._require(username).totp:
            raise ValueError("TOTP가 꺼져 있어요.")
        codes = new_recovery_codes()
        self._x("update users set totp_recovery=? where username=?",
                (json.dumps([hash_recovery(c) for c in codes]), username))
        return codes

    def recovery_left(self, username: str) -> int:
        r = self._x("select totp_recovery from users where username=?", (username,))
        return len(json.loads(r[0][0] or "[]")) if r else 0

    def check_totp(self, username: str, code: str) -> bool:
        """6자리(재사용 막음) 또는 복구 코드(쓰면 사라짐). 잠금 횟수는 세지 않는다(finish_mfa가 센다)."""
        from .mfa import hash_recovery, match_step, norm_recovery

        with self._lock:
            r = self.db.execute("select totp_secret, totp_last, totp_recovery from users where username=?",
                                (username,)).fetchall()
            if not r or not r[0][0]:
                return False
            secret, last, rec = r[0]
            step = match_step(secret, code, last or 0)
            if step is not None:
                self.db.execute("update users set totp_last=? where username=?", (step, username))
                return True
            if len(norm_recovery(code)) == 10:
                hashes = json.loads(rec or "[]")
                h = hash_recovery(code)
                if h in hashes:
                    hashes.remove(h)
                    self.db.execute("update users set totp_recovery=? where username=?", (json.dumps(hashes), username))
                    return True
            return False

    @staticmethod
    def needs_totp(user: User, mcp: bool) -> bool:
        """AI 앱(MCP) 연결은 TOTP를 등록했으면 항상, 웹 비밀번호 로그인은 본인이 켰을 때만."""
        return user.totp and (mcp or user.totp_web)

    def begin_mfa(self, username: str, where: str) -> str:
        """비밀번호 단계를 지난 표시. where('web' 또는 'mcp:<요청>')가 같은 곳에서만 쓸 수 있다."""
        tok = secrets.token_urlsafe(32)
        self.save_token(tok, "mfa", where, username, [], None, time.time() + self.MFA_TTL, None)
        return tok

    def finish_mfa(self, token: str, where: str, code: str, ip: str = "", device: str = "") -> tuple[User | None, str]:
        """(계정, 실패 사유: expired·locked·invalid). 틀린 횟수는 로그인 잠금 규칙으로 센다."""
        d = self.load_token(token, "mfa") if token else None
        if not d or d["client_id"] != where:
            return None, "expired"
        username = d["username"]
        keys = self._limit_keys("totp", username, ip, device)
        if self._limited(keys):
            return None, "locked"
        u = self.get_user(username)
        if not u or u.disabled or not self.check_totp(username, code):
            self._count_failure(keys)
            return None, "invalid"
        self._clear_failures(keys)
        self.drop_token(token)
        return u, ""

    def confirm_password(self, username: str, password: str, ip: str = "") -> bool:
        """보안 설정을 바꾸기 전 본인 확인. 틀리면 로그인 실패로 센다."""
        u, _ = self.authenticate(username, password, ip)
        return u is not None

    # --- 비밀 노트 열 때 인증(본인이 켠 경우만) ---
    def set_secret_lock(self, username: str, methods: list[str], minutes: int | None = None) -> None:
        """물을 방법과 인증을 유지할 시간(분, 없으면 그대로)을 정한다. 빈 목록이면 끈다. 바꾸면 지금 열려 있는 화면도 다시 인증해야 한다."""
        u = self._require(username)
        picked = [m for m in SECRET_METHODS if m in methods]
        if "totp" in picked and not u.totp:
            raise ValueError("인증 앱(TOTP)을 먼저 켜 주세요.")
        if "passkey" in picked and not self.passkeys(username):
            raise ValueError("패스키를 먼저 추가해 주세요.")
        minutes = u.secret_minutes if minutes is None else minutes
        if minutes not in SECRET_MINUTES:
            raise ValueError("인증 유지 시간을 목록에서 골라 주세요.")
        self._x("update users set secret_lock=?, secret_minutes=? where username=?",
                (",".join(picked), minutes, username))
        self._x("delete from tokens where username=? and kind='secret'", (username,))

    def secret_methods(self, user: User, passkey_ok: bool = True) -> list[str]:
        """지금 쓸 수 있는 방법. 고른 방법이 모두 없어졌으면(TOTP를 끄거나 패스키를 지움) 열어 주지 않고 비밀번호를 묻는다."""
        have = {"password": True, "totp": user.totp, "passkey": passkey_ok and bool(self.passkeys(user.username))}
        picked = user.secret_lock.split(",") if user.secret_lock else []
        return [m for m in SECRET_METHODS if m in picked and have[m]] or (["password"] if picked else [])

    def secret_left(self, sid: str, user: User) -> float:
        """이 로그인에서 비밀 노트를 더 볼 수 있는 초. 0이면 인증이 필요하다. 인증을 켜지 않았으면 무한대."""
        if not user.secret_lock:
            return float("inf")
        d = self.load_token("secret:" + sid, "secret") if sid else None
        return max(0.0, d["expires"] - time.time()) if d and d["username"] == user.username else 0.0

    def open_secret(self, sid: str, username: str) -> None:
        """인증을 통과했다: 이 로그인만 본인이 정한 시간 동안 연다."""
        self.drop_token("secret:" + sid)
        self.save_token("secret:" + sid, "secret", "review", username, [], None,
                        time.time() + self._require(username).secret_minutes * 60, None)

    def touch_secret(self, sid: str, username: str) -> None:
        """비밀 작업실을 쓰는 동안 시간을 늘린다(이미 열린 것만)."""
        self._x("update tokens set expires=? where token_hash=? and kind='secret' and username=? and expires > ?",
                (time.time() + self._require(username).secret_minutes * 60, _h("secret:" + sid), username, time.time()))

    def verify_totp(self, username: str, code: str, ip: str = "", device: str = "") -> str:
        """로그인한 사람의 TOTP 재확인. 실패 사유(locked·invalid), 맞으면 빈 글. 로그인 때와 같은 잠금을 쓴다."""
        keys = self._limit_keys("totp", username, ip, device)
        if self._limited(keys):
            return "locked"
        if not self.check_totp(username, code):
            self._count_failure(keys)
            return "invalid"
        self._clear_failures(keys)
        return ""

    # --- 패스키(WebAuthn) ---
    def webauthn_user_id(self, username: str) -> bytes:
        """패스키에 넣는 사용자 번호(아이디와 무관한 무작위 값, 계정마다 고정)."""
        self._require(username)
        r = self._x("select webauthn_id from users where username=?", (username,))
        if r and r[0][0]:
            return bytes.fromhex(r[0][0])
        uid = os.urandom(32)
        self._x("update users set webauthn_id=? where username=? and webauthn_id is null", (uid.hex(), username))
        return bytes.fromhex(self._x("select webauthn_id from users where username=?", (username,))[0][0])

    def passkey_add(self, username: str, cred_id: str, public_key: bytes, sign_count: int, name: str) -> None:
        self._require(username)
        name = " ".join("".join(c for c in name if c.isprintable()).split())[:40] or "패스키"
        self._x("insert into passkeys (cred_id, username, public_key, sign_count, name, created) values (?,?,?,?,?,?)",
                (cred_id, username, public_key, sign_count, name, time.time()))

    def passkeys(self, username: str) -> list[dict]:
        return [{"id": r[0], "name": r[1], "created": r[2], "last_used": r[3]}
                for r in self._x("select cred_id, name, created, last_used from passkeys where username=? "
                                 "order by created", (username,))]

    def passkey(self, cred_id: str) -> dict | None:
        r = self._x("select username, public_key, sign_count from passkeys where cred_id=?", (cred_id,))
        return {"username": r[0][0], "public_key": bytes(r[0][1]), "sign_count": r[0][2]} if r else None

    def passkey_used(self, cred_id: str, sign_count: int) -> None:
        self._x("update passkeys set sign_count=?, last_used=? where cred_id=?", (sign_count, time.time(), cred_id))

    def passkey_delete(self, username: str, cred_id: str) -> bool:
        with self._lock:
            return self.db.execute("delete from passkeys where username=? and cred_id=?",
                                   (username, cred_id)).rowcount == 1

    def passkey_clear(self, username: str) -> int:
        with self._lock:
            return self.db.execute("delete from passkeys where username=?", (username,)).rowcount

    def passkey_counts(self) -> dict[str, int]:
        return dict(self._x("select username, count(*) from passkeys group by username"))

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
        self._x("delete from tokens where kind='retired' and pair=?", (h,))
        if r and r[0][0]:
            self._x("delete from tokens where token_hash=?", (r[0][0],))
            self._x("delete from tokens where kind='retired' and pair=?", (r[0][0],))

    # 갱신에 쓴 refresh 토큰(kind='retired', pair는 그것으로 새로 준 access 토큰). 앱이 새 토큰을 받지 못했거나
    # 두 요청이 함께 갱신하면 옛 토큰으로 다시 온다. 바로 버리면 앱은 다시 로그인해야 한다(2026-12-29).
    def retire_token(self, refresh: str, new_access: str, until: float, access_until: float) -> None:
        """새 토큰이 쓰일 때까지(늦어도 until까지) 옛 refresh를 한 번 더 받을 수 있게 둔다. 짝 access는 access_until까지."""
        h = _h(refresh)
        r = self._x("select pair, kind from tokens where token_hash=?", (h,))
        if r and r[0][1] == "refresh" and r[0][0]:
            self._x("update tokens set expires=min(coalesce(expires, ?), ?) where token_hash=?",
                    (access_until, access_until, r[0][0]))
        self._x("update tokens set kind='retired', pair=?, expires=min(coalesce(expires, ?), ?) where token_hash=?",
                (_h(new_access), until, until, h))

    def settle_token(self, access: str, until: float) -> None:
        """새 access 토큰을 앱이 받아 썼다: 그 앞의 옛 refresh는 until까지만 받는다."""
        h = _h(access)
        if self._x("select 1 from tokens where kind='retired' and pair=? and expires > ?", (h, until)):
            self._x("update tokens set expires=? where kind='retired' and pair=? and expires > ?", (until, h, until))

    def revoke_user_tokens(self, username: str, keep: tuple[str, ...] = ()) -> None:
        """이 계정의 로그인·기기·AI 앱을 모두 끊는다. keep에 든 토큰만 남긴다."""
        hashes = [_h(k) for k in keep if k]
        self._x(f"delete from tokens where username=? and token_hash not in ({','.join('?' * len(hashes))})",
                (username, *hashes))
        self._x("delete from codes where json_extract(data, '$.subject')=?", (username,))
        self._x("delete from app_links where username=?", (username,))
