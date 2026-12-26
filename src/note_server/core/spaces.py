"""회원별 공간. 회원 한 명(과 그 회원의 에이전트들)이 공간 하나를 쓴다.

공간마다 볼트, 비밀 노트(80-private), 수집 원본, 색인, 비밀값 해시 목록이 따로 있다.
요청은 로그인한 계정의 공간으로만 간다. 다른 공간의 파일은 열 방법이 없다.

- 기본 공간(이름은 NOTE_DEFAULT_SPACE, 기본 main): 지금까지 쓰던 경로 그대로
  (NOTE_VAULT, NOTE_PRIVATE_DIR, NOTE_RAW_DIR, NOTE_INDEX, NOTE_SECRET_HASHES).
- 다른 공간: 루트 폴더 아래 공간 이름 폴더.
  볼트 NOTE_SPACES_DIR/<이름>, 비밀 노트 NOTE_SPACES_PRIVATE_DIR/<이름>, 원본 NOTE_SPACES_RAW_DIR/<이름>,
  색인·해시는 NOTE_INDEX·NOTE_SECRET_HASHES가 있는 폴더의 spaces/<이름>/ 아래 같은 파일 이름.
  창구 컨테이너에는 원본 루트를 마운트하지 않는다. 비밀 노트 루트는 웹 보기용 읽기 전용(MCP 도구는 안 씀).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .errors import NoteError

if TYPE_CHECKING:
    from ..config import Settings
    from .vault import Vault

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
FOLDERS = ("00-inbox", "05-areas", "10-notes", "15-concepts", "20-projects", "25-customers", "30-hubs", "40-logs",
           "50-schedule", "80-private", "90-meta")
GITIGNORE = ".note-server.lock\n.tmp-*\n.obsidian/workspace*.json\n"


def check_name(name: str) -> str:
    if not NAME.match(name or ""):
        raise ValueError("공간 이름은 영문 소문자·숫자·-·_ 로 32자 이내, 첫 글자는 영문 소문자나 숫자입니다.")
    return name


def _under(base: Path | None, name: str) -> Path | None:
    return None if base is None else base / "spaces" / name


@dataclass(frozen=True)
class SpacePaths:
    name: str
    vault: Path
    index: Path
    private: Path | None = None
    raw: Path | None = None
    secret_hashes: Path | None = None


class Spaces:
    """공간 경로를 정하고, 공간별 Vault를 한 번만 열어 둔다."""

    def __init__(self, settings: Settings, vaults: dict[str, Vault] | None = None):
        self.settings = settings
        self.default = settings.default_space
        self._vaults: dict[str, Vault] = dict(vaults or {})
        self._opened: dict[str, tuple[int, int] | None] = {}  # 볼트를 열 때의 색인 파일. 지운 공간을 다시 만들면 달라진다
        self._lock = threading.Lock()

    @classmethod
    def single(cls, settings: Settings, vault: Vault) -> Spaces:
        """기본 공간만 쓰는 경우(테스트·stdio). 이미 연 Vault를 그대로 쓴다."""
        return cls(settings, {settings.default_space: vault})

    def key(self, name: str | None) -> str:
        """계정에 적힌 공간 이름. 비어 있으면 기본 공간."""
        return name or self.default

    def paths(self, name: str | None) -> SpacePaths:
        s = self.settings
        name = self.key(name)
        if name == self.default:
            return SpacePaths(name, s.vault, s.index_path, s.private_dir, s.raw_dir, s.secret_hashes)
        check_name(name)
        if s.spaces_dir is None:
            raise NoteError("no_space", f"공간 '{name}'을 쓸 수 없습니다. 서버에 NOTE_SPACES_DIR이 없습니다.")
        idx = _under(s.index_path.parent, name)
        hashes = _under(s.secret_hashes.parent, name) if s.secret_hashes else None
        return SpacePaths(
            name,
            s.spaces_dir / name,
            idx / s.index_path.name,
            s.spaces_private_dir / name if s.spaces_private_dir else None,
            s.spaces_raw_dir / name if s.spaces_raw_dir else None,
            hashes / s.secret_hashes.name if hashes and s.secret_hashes else None,
        )

    def names(self) -> list[str]:
        """기본 공간과, NOTE_SPACES_DIR 아래 볼트 폴더가 있는 공간들."""
        out = [self.default]
        d = self.settings.spaces_dir
        if d is not None and d.is_dir():
            out += sorted(p.name for p in d.iterdir()
                          if p.is_dir() and NAME.match(p.name) and p.name != self.default)
        return out

    def exists(self, name: str | None) -> bool:
        name = self.key(name)
        if name == self.default:
            return True
        try:
            return self.paths(name).vault.is_dir()
        except (ValueError, NoteError):
            return False

    def vault(self, name: str | None, **kw) -> Vault:
        from .vault import Vault

        name = self.key(name)
        with self._lock:
            v = self._vaults.get(name)
            if v is not None and (name not in self._opened or self._opened[name] == self._index_id(name)):
                return v
            self._vaults.pop(name, None)  # 회원이 나가 지워진 공간(다른 컨테이너가 지운다)
            if not self.exists(name):
                raise NoteError("no_space", f"공간 '{name}'이 없습니다. 관리자가 만들어야 합니다.")
            p = self.paths(name)
            p.index.parent.mkdir(parents=True, exist_ok=True)
            s = self.settings
            opts = {"git": s.git, "tz": s.tz, "mask_allow": s.mask_allow, "secret_hashes": p.secret_hashes,
                    "reject_sensitive": s.reject_sensitive, "private_root": p.private}
            opts.update(kw)
            v = Vault(p.vault, p.index, **opts)
            self._vaults[name] = v
            self._opened[name] = self._index_id(name)
            return v

    def _index_id(self, name: str) -> tuple[int, int] | None:
        try:
            st = self.paths(name).index.stat()
        except OSError:
            return None
        return st.st_dev, st.st_ino

    def erase(self, name: str) -> None:
        """나간 회원의 공간을 통째로 지운다. 되돌릴 수 없다. 볼트·비밀 노트·원본을 모두 쓸 수 있는 수집 컨테이너에서만 부른다.
        중간에 멈추면 예외가 나고, 다시 부르면 이어서 지운다."""
        check_name(name)
        if name == self.default:
            raise ValueError("기본 공간은 지우지 않습니다.")
        p = self.paths(name)
        if p.private is None or p.raw is None:
            raise ValueError("비밀 노트와 원본 폴더가 있는 수집 서비스에서만 공간을 지웁니다.")
        with self._lock:
            self._vaults.pop(name, None)
            self._opened.pop(name, None)
        gone = p.vault.with_name(f".gone-{name}")  # 이름부터 바꿔 다른 컨테이너의 공간 목록에서 먼저 뺀다
        if p.vault.exists():
            p.vault.rename(gone)
        for d in (p.private, p.raw, p.index.parent, gone):
            if d.exists():
                shutil.rmtree(d)

    def forget_gone(self) -> None:
        """이 컨테이너의 색인·기록 가운데 볼트가 지워진 공간의 것을 지운다(점검·알림 컨테이너가 매 바퀴)."""
        root, spaces_dir = self.settings.index_path.parent / "spaces", self.settings.spaces_dir
        if spaces_dir is None or not spaces_dir.is_dir() or not root.is_dir():
            return
        live = set(self.names())
        for d in root.iterdir():
            if d.is_dir() and d.name not in live:
                with self._lock:
                    self._vaults.pop(d.name, None)
                    self._opened.pop(d.name, None)
                shutil.rmtree(d, ignore_errors=True)

    def create(self, name: str) -> SpacePaths:
        """새 공간: 볼트 폴더 뼈대와 git 저장소를 만든다(deploy/init-vault.sh와 같음)."""
        check_name(name)
        if name == self.default:
            raise ValueError("기본 공간은 따로 만들지 않습니다.")
        p = self.paths(name)
        if p.vault.exists() and any(p.vault.iterdir()):
            raise ValueError(f"이미 있는 공간입니다: {name}")
        for f in FOLDERS:
            (p.vault / f).mkdir(parents=True, exist_ok=True)
        gi = p.vault / ".gitignore"
        if not gi.exists():
            gi.write_text(GITIGNORE, encoding="utf-8")
        if self.settings.git:
            ident = ["-c", "user.name=note-server", "-c", "user.email=note-server@vault.local"]
            subprocess.run(["git", "init", "-q", "-b", "main", str(p.vault)], check=True)
            subprocess.run(["git", *ident, "-C", str(p.vault), "add", "-A"], check=True)
            subprocess.run(["git", *ident, "-C", str(p.vault), "commit", "-q", "--allow-empty", "-m", "볼트 초기화"],
                           check=True)
        for d in (p.private, p.raw):
            if d is not None:
                try:
                    d.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass  # 창구 컨테이너에는 이 루트가 없다. 수집 컨테이너가 처음 쓸 때 만든다.
        return p
