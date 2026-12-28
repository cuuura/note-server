"""공간마다 쓸 수 있는 용량(한도).

한도는 관리자가 사용량 화면(/admin/usage)에서 정하고, 정하지 않은 공간은 무제한이다. 새로 만드는 공간에는 기본 한도가 붙는다.
사용량은 사용량 화면과 같은 합계(노트·첨부·비밀 노트·수집 원본·변경 이력·휴지통)로 본다.
다 차면 수집 컨테이너가 파일만 받지 않는다. 글(메모·노트·일정)은 한도와 상관없이 저장한다.
80%를 넘거나 다 차면 그 공간의 회원에게 한 번씩 알린다. 충분히 내려갔다가 다시 넘으면 다시 알린다.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from ..core.spaces import Spaces
from ..core.usage import SpaceUsage, dir_size, human, measure
from .accounts import Accounts, User

GB = 1024 ** 3
CHOICES = (0, *(n * GB for n in (1, 2, 5, 10, 20, 50, 100, 200, 500)))  # 0은 무제한
WARN, FULL = 80, 100
SLACK = 5  # 이만큼(%) 내려가야 다음에 다시 알린다. 경계에서 오르내릴 때 되풀이하지 않게
KEEP = 30  # 화면에 보일 때 잰 값을 다시 쓰는 시간(초). 파일을 받을 때는 새로 잰다


def size_ko(limit: int) -> str:
    """한도: 무제한, 5GB."""
    return human(limit).replace(".0", "") if limit else "무제한"


@dataclass(frozen=True)
class Room:
    limit: int  # 0이면 무제한
    used: int

    @property
    def percent(self) -> int:
        return self.used * 100 // self.limit if self.limit else 0

    @property
    def level(self) -> int:
        """0, WARN(80% 이상), FULL(다 참)."""
        return 0 if self.percent < WARN else WARN if self.percent < FULL else FULL

    @property
    def left(self) -> int:
        return max(0, self.limit - self.used)

    def fits(self, size: int) -> bool:
        """파일을 size만큼 더 받아도 되나. 다 찼으면 0바이트도 안 된다."""
        return not self.limit or (self.used < self.limit and self.used + size <= self.limit)

    def bar(self) -> str:
        """한도가 있을 때만 보이는 막대."""
        if not self.limit:
            return ""
        cls = {0: "", WARN: ' class="warn"', FULL: ' class="full"'}[self.level]
        return f'<div class="qbar"><i{cls} style="width:{min(100, self.percent)}%"></i></div>'


BAR_CSS = (".qbar{height:8px;border-radius:4px;background:var(--soft);margin:10px 0 0;overflow:hidden}"
           ".qbar i{display:block;height:100%;border-radius:4px;background:var(--acc)}"
           ".qbar i.warn{background:#c77700}.qbar i.full{background:#c5301f}")


class Quotas:
    def __init__(self, accounts: Accounts, spaces: Spaces):
        self.acc, self.spaces = accounts, spaces
        self._x = accounts._x
        self._seen: dict[str, tuple[float, int]] = {}  # 공간 -> (잰 때, 쓴 양)

    # --- 한도 ---
    @property
    def default(self) -> int:
        r = self._x("select v from settings where k='quota'")
        return int(r[0][0]) if r else 0

    def set_default(self, limit: int) -> None:
        self._x("insert into settings values ('quota', ?) on conflict(k) do update set v=excluded.v", (str(limit),))

    def limit(self, space: str | None) -> int:
        r = self._x("select bytes from quotas where space=?", (self.spaces.key(space),))
        return r[0][0] if r else 0

    def set(self, space: str | None, limit: int) -> None:
        """한도가 바뀌면 알림도 새 한도로 다시 본다."""
        self._x("insert into quotas (space, bytes) values (?,?) on conflict(space) do update set bytes=excluded.bytes, told=0",
                (self.spaces.key(space), limit))

    def fresh(self, space: str) -> None:
        """방금 만든 공간에 기본 한도를 붙인다."""
        self.set(space, self.default)

    def drop(self, space: str) -> None:
        self._x("delete from quotas where space=?", (self.spaces.key(space),))

    # --- 쓴 양 ---
    def measure(self, space: str | None) -> SpaceUsage:
        """수집 컨테이너에서는 원본 폴더를 바로 재고, 창구에서는 수집 컨테이너가 적어 둔 값을 쓴다."""
        paths = self.spaces.paths(space)
        u = measure(paths, self.spaces.settings.auth_db.parent)
        if paths.raw is not None and paths.raw.is_dir():
            u.raw, u.raw_at = dir_size(paths.raw), time.time()
        return u

    def room(self, space: str | None, *, exact: bool = True) -> Room:
        """무제한이면 재지 않는다(used는 0)."""
        space, limit, now = self.spaces.key(space), self.limit(space), time.monotonic()
        if not limit:
            return Room(0, 0)
        at, used = self._seen.get(space, (0.0, 0))
        if exact or not at or now - at > KEEP:
            used = self.measure(space).total
            self._seen[space] = (now, used)
        return Room(limit, used)

    # --- 알림 ---
    def people(self, space: str) -> list[User]:
        return [u for u in self.acc.list_users() if u.reviewer and not u.disabled and self.spaces.key(u.space) == space]

    def check(self, tell) -> int:
        """한도가 있는 공간을 재서 80%·가득 참을 넘은 회원에게 tell(회원, 단계, 제목, 내용)을 부른다."""
        n = 0
        for space, told in self._x("select space, told from quotas where bytes > 0"):
            if not self.spaces.exists(space):
                continue
            r = self.room(space)
            if r.level > told:
                title, body = (("저장 공간이 가득 찼어요", "파일은 넣을 수 없어요. 글은 계속 저장돼요.") if r.level == FULL else
                               ("저장 공간을 80% 넘게 썼어요",
                                f"{size_ko(r.limit)} 중 {human(r.used)}를 썼어요. 다 차면 파일을 넣을 수 없어요."))
                for u in self.people(space):
                    tell(u, r.level, title, body)
                    n += 1
            elif r.level == told or r.percent > told - SLACK:
                continue
            self._x("update quotas set told=? where space=? and bytes=?", (r.level, space, r.limit))
        return n
