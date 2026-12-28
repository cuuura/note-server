"""회원이 들어오고 나가는 일.

들어오기: 초대 링크(한 번, 7일), 가입 신청 뒤 승인(관리 화면에서 켤 때만), 관리자가 직접 만들기(admin_page).
어느 방법이든 아이디 이름의 새 공간이 생기고 관리자 권한은 주지 않는다. 이미 노트가 있는 공간 이름은 아이디로 쓸 수 없다
(지운 계정이 남긴 노트를 새 회원이 이어받지 않게).

나가기: 계정을 멈추고 30일 보관한다. 그동안은 관리자가 되살릴 수 있다. 그 뒤 노트·비밀 노트·원본까지 지운다.
창구는 비밀 노트를 읽기만 하고 원본은 볼 수 없어서, 지우는 일은 수집 컨테이너가 1분마다 sweep()으로 한다.
같은 공간을 쓰는 다른 회원이 있거나 기본 공간이면 계정만 지우고 노트는 둔다.
"""

from __future__ import annotations

import secrets
import time

from ..core.errors import NoteError
from ..core.shares import Shares
from ..core.spaces import Spaces, check_name
from .accounts import Accounts, User, _h, hash_password
from .audit import AUTO, AdminLog
from .quota import Quotas

DAY = 86400
INVITE_DAYS = 7
APPLY_DAYS = 30  # 승인하지 않은 신청을 지우기까지
APPLY_MAX = 20  # 기다리는 신청 수. 넘으면 더 받지 않는다
APPLY_TRIES = 10  # 한 IP가 한 시간에 보낼 수 있는 신청(틀린 것 포함)
KEEP_DAYS = 30  # 나간 회원의 노트를 보관하는 날
WARN_DAYS = 3  # 지우기 며칠 전에 관리자에게 알리나
HELD, WARNED, ERASING = 0, 1, 2


def clean(text: str, most: int) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())[:most].strip()


def erase_at(u: User) -> float:
    return u.left_at + KEEP_DAYS * DAY


class Members:
    def __init__(self, accounts: Accounts, spaces: Spaces):
        self.acc, self.spaces = accounts, spaces
        self._x = accounts._x
        self.quotas, self.log = Quotas(accounts, spaces), AdminLog(accounts)

    @property
    def can_join(self) -> bool:
        """회원마다 새 공간을 만들 수 있는 서버인가."""
        return self.spaces.settings.spaces_dir is not None

    # --- 새 회원 ---
    def check_name(self, username: str) -> None:
        try:
            check_name(username)
        except ValueError:
            raise ValueError("아이디는 영문 소문자·숫자·-·_ 로 2~32자, 첫 글자는 영문 소문자나 숫자입니다.") from None
        if len(username) < 2:
            raise ValueError("아이디는 두 글자 이상이어야 합니다.")
        private = self.spaces.paths(username).private
        if (self.acc.get_user(username) or self.spaces.exists(username)
                or self._x("select 1 from applications where username=?", (username,))
                or (private is not None and private.is_dir() and any(private.iterdir()))):
            raise ValueError("쓸 수 없는 아이디예요. 다른 아이디를 넣어 주세요.")

    def _create(self, username: str, *, password: str = "", pw_hash: str = "") -> User:
        """계정을 먼저 넣어 아이디를 잡고 공간을 만든다. 공간을 못 만들면 계정도 없던 일로 한다."""
        self.acc.add_user(username, password, "full", reviewer=True, space=username, pw_hash=pw_hash, welcome=True)
        try:
            self.spaces.create(username)
        except Exception:
            self.acc.delete_user(username)
            raise
        self.quotas.fresh(username)
        return self.acc.get_user(username)

    # --- 초대 링크 ---
    def invite(self, memo: str, by: str) -> str:
        """링크에 넣을 값. 해시만 저장해서 다시 볼 수 없다."""
        tok, now = secrets.token_urlsafe(24), time.time()
        self._x("insert into invites values (?,?,?,?,?)", (_h(tok), clean(memo, 40), by, now, now + INVITE_DAYS * DAY))
        return tok

    def invites(self) -> list[dict]:
        self._x("delete from invites where expires < ?", (time.time(),))
        return [{"id": h, "memo": m, "by": b, "expires": e} for h, m, b, e in
                self._x("select token_hash, memo, by, expires from invites order by created desc")]

    def invited(self, token: str) -> dict | None:
        r = self._x("select memo, by from invites where token_hash=? and expires >= ?", (_h(token), time.time()))
        return {"memo": r[0][0], "by": r[0][1]} if r else None

    def cancel_invite(self, id_: str) -> bool:
        return bool(self._x("delete from invites where token_hash=? returning 1", (id_,)))

    def join(self, token: str, username: str, password: str) -> User | None:
        """초대받은 사람이 아이디와 비밀번호를 정했다. 링크가 끝났으면 None."""
        if not self.invited(token):
            return None
        if len(password) < 12:
            raise ValueError("비밀번호는 12자 이상이어야 합니다.")
        self.check_name(username)
        row = self._x("delete from invites where token_hash=? and expires >= ? returning *", (_h(token), time.time()))
        if not row:  # 같은 링크를 거의 동시에 쓴 다른 사람이 먼저 들어왔다
            return None
        try:
            u = self._create(username, password=password)
        except Exception:
            self._x("insert into invites values (?,?,?,?,?)", row[0])
            raise
        self.log.add(username, "join", "{} 님이 초대 링크로 들어옴", username, f"{row[0][2]} 님이 만든 링크")
        return u

    # --- 가입 신청 ---
    @property
    def apply_on(self) -> bool:
        r = self._x("select v from settings where k='apply'")
        return self.can_join and bool(r) and r[0][0] == "1"

    def set_apply(self, on: bool) -> None:
        self._x("insert into settings values ('apply', ?) on conflict(k) do update set v=excluded.v", ("1" if on else "0",))

    def applications(self) -> list[dict]:
        self._x("delete from applications where created < ?", (time.time() - APPLY_DAYS * DAY,))
        return [{"username": u, "note": n, "created": c} for u, n, c in
                self._x("select username, note, created from applications order by created")]

    def apply(self, username: str, password: str, note: str, ip: str) -> None:
        key = [(f"apply-ip:{ip[:64]}", APPLY_TRIES, 3600)]
        if self.acc._limited(key):
            raise ValueError("신청을 너무 많이 보냈어요. 한 시간 뒤에 다시 해 주세요.")
        self.acc._count_failure(key)
        if len(self.applications()) >= APPLY_MAX:
            raise ValueError("지금은 신청이 많아 더 받을 수 없어요. 나중에 다시 해 주세요.")
        if len(password) < 12:
            raise ValueError("비밀번호는 12자 이상이어야 합니다.")
        self.check_name(username)
        if not self._x("insert or ignore into applications values (?,?,?,?) returning 1",
                       (username, hash_password(password), clean(note, 100), time.time())):
            raise ValueError("쓸 수 없는 아이디예요. 다른 아이디를 넣어 주세요.")

    def approve(self, username: str) -> User:
        row = self._x("delete from applications where username=? returning *", (username,))
        if not row:
            raise ValueError("이미 처리했거나 지워진 신청이에요.")
        try:
            self.check_name(username)
            return self._create(username, pw_hash=row[0][1])
        except Exception:
            self._x("insert or ignore into applications values (?,?,?,?)", row[0])
            raise

    def reject(self, username: str) -> bool:
        return bool(self._x("delete from applications where username=? returning 1", (username,)))

    # --- 나가기 ---
    def _mates(self, u: User) -> list[User]:
        """같은 공간의 다른 계정."""
        space = self.spaces.key(u.space)
        return [x for x in self.acc.list_users() if self.spaces.key(x.space) == space and x.username != u.username]

    def notes_go(self, u: User) -> bool:
        """이 회원을 지울 때 노트도 지우나. 기본 공간이나 다른 사람이 쓰는 공간이면 남긴다."""
        if self.spaces.key(u.space) == self.spaces.default:
            return False
        if u.left_at:  # 나갈 때 같이 멈춘 에이전트 계정은 이 회원의 것
            return all(m.left_with == u.username for m in self._mates(u))
        return not any(m.reviewer or m.left_at for m in self._mates(u))

    def leave(self, username: str, push=None) -> User:
        """로그인·AI 연결·WebDAV·공개 링크를 바로 막고 보관을 시작한다."""
        u = self.acc._require(username)
        if u.left_at:
            raise ValueError("이미 나간 회원이에요.")
        self.acc._keep_last_admin(u)
        whole, now = self.notes_go(u), time.time()
        out = [(u, "")] + [(m, username) for m in self._mates(u) if whole and not m.reviewer]
        for m, owner in out:
            # 관리자가 이미 꺼 둔 에이전트 계정은 left_at을 비워 두어, 되살릴 때 켜지지 않게 한다
            self._x("update users set disabled=1, left_at=?, left_state=0, left_with=? where username=?",
                    (0 if owner and m.disabled else now, owner, m.username))
            self.acc.revoke_user_tokens(m.username)
            self.acc.drop_claude(m.username)
            if push:
                push.drop_user(m.username)
        try:
            Shares(self.spaces.vault(u.space).root).clear("" if whole else username)
        except (NoteError, OSError) as e:
            print(f"나간 회원의 공개 링크를 끄지 못함: {type(e).__name__}", flush=True)
        return self.acc.get_user(username)

    def left(self) -> list[User]:
        """나간 회원(같이 멈춘 에이전트 계정은 빼고), 먼저 지워질 것부터."""
        return sorted((u for u in self.acc.list_users() if u.left_at and not u.left_with), key=lambda u: u.left_at)

    def held_spaces(self) -> set[str]:
        """나간 회원만 있는 공간. 다른 회원을 여기에 넣지 않는다."""
        users = self.acc.list_users()
        return ({self.spaces.key(u.space) for u in users if u.gone}
                - {self.spaces.key(u.space) for u in users if not u.gone} - {self.spaces.default})

    def restore(self, username: str) -> None:
        if not self._x("update users set left_at=0, left_state=0, disabled=0 where username=? and left_at>0 and left_with='' "
                       "and left_state<? returning 1", (username, ERASING)):
            raise ValueError("이미 지우고 있거나 되살린 회원이에요.")
        self._x("update users set disabled=case when left_at>0 then 0 else disabled end, left_at=0, left_state=0, "
                "left_with='' where left_with=?", (username,))

    def erase_now(self, username: str) -> None:
        """보관 기간을 기다리지 않는다. 실제로 지우는 일은 수집 컨테이너가 1분 안에 한다."""
        if not self._x("update users set left_state=? where username=? and left_at>0 and left_with='' returning 1",
                       (ERASING, username)):
            raise ValueError("나간 회원이 아니에요.")

    def sweep(self, close, push, warn, now: float | None = None) -> int:
        """기한이 된 회원을 지운다(수집 컨테이너에서만). close(공간)은 그 공간의 일꾼을 멈추고, 다 멈췄으면 True.
        warn(회원)은 지우기 사흘 전에 한 번 부른다. 중간에 실패하면 다음 바퀴에 이어서 한다."""
        now, n = now or time.time(), 0
        for u in self.left():
            if u.left_state < ERASING and now >= erase_at(u):
                self._x("update users set left_state=? where username=? and left_at=?", (ERASING, u.username, u.left_at))
            elif u.left_state == HELD and now >= erase_at(u) - WARN_DAYS * DAY:
                warn(u)
                self._x("update users set left_state=? where username=? and left_state=?", (WARNED, u.username, HELD))
        for u in self.left():
            if u.left_state != ERASING:
                continue
            whole, space = self.notes_go(u), self.spaces.key(u.space)
            try:
                if whole:
                    if not close(space):
                        continue
                    self.spaces.erase(space)
                    self.quotas.drop(space)
                push.erase(u.username, space if whole else "")
            except (OSError, ValueError) as e:
                print(f"나간 회원 지우기 실패, 다시 시도함: {type(e).__name__}: {e}", flush=True)
                continue
            for name in [m.username for m in self.acc.list_users() if m.left_with == u.username] + [u.username]:
                self.acc.delete_user(name)
            self.log.add(AUTO, "join", "{} 님의 계정과 노트를 모두 지움" if whole else "{} 님의 계정을 지움", u.username)
            n += 1
        return n
