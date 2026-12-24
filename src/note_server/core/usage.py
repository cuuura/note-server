"""공간(회원 노트 폴더)별 디스크 사용량. 파일 크기만 더하고 이름이나 내용은 돌려주지 않는다.

수집 원본은 창구 컨테이너에 마운트하지 않는다. 그래서 수집 컨테이너가 합계만 적어 두고(save_raw),
창구는 그 값을 읽는다(load_raw). 자리는 두 컨테이너가 같이 쓰는 계정 DB 옆 raw-usage/<공간>.json.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from .schema import SEALED_FOLDERS
from .spaces import SpacePaths
from .vault import TRASH_DIR


@dataclass
class Size:
    bytes: int = 0
    files: int = 0

    def add(self, n: int) -> None:
        self.bytes += n
        self.files += 1


@dataclass
class SpaceUsage:
    notes: Size = field(default_factory=Size)  # .md
    attach: Size = field(default_factory=Size)  # 볼트 안 그 밖의 파일
    secret: Size = field(default_factory=Size)
    raw: Size | None = None  # None: 수집 컨테이너가 아직 재지 않음
    raw_at: float = 0
    history: Size = field(default_factory=Size)  # .git
    trash: Size = field(default_factory=Size)
    system: Size = field(default_factory=Size)  # 그 밖의 숨김 파일
    folders: dict[str, Size] = field(default_factory=dict)  # 노트·첨부를 맨 위 폴더별로. ""는 폴더 밖

    @property
    def total(self) -> int:
        parts = (self.notes, self.attach, self.secret, self.raw, self.history, self.trash, self.system)
        return sum(p.bytes for p in parts if p)


def _files(root: Path):
    """root 아래 (상대 경로, 크기). 심볼릭 링크는 따라가지 않고, 재는 사이 사라진 파일은 넘어간다."""
    for d, _, names in os.walk(root):
        for n in names:
            p = Path(d, n)
            try:
                st = p.lstat()
            except OSError:
                continue
            yield p.relative_to(root), st.st_size


def dir_size(root: Path) -> Size:
    s = Size()
    for _, n in _files(root):
        s.add(n)
    return s


def _raw_file(shared: Path, space: str) -> Path:
    return shared / "raw-usage" / f"{space}.json"


def save_raw(shared: Path, space: str, raw: Path) -> None:
    s = dir_size(raw)
    f = _raw_file(shared, space)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f".{f.name}.tmp")
    tmp.write_text(json.dumps({"bytes": s.bytes, "files": s.files, "at": time.time()}), encoding="utf-8")
    tmp.replace(f)


def load_raw(shared: Path, space: str) -> tuple[Size | None, float]:
    try:
        d = json.loads(_raw_file(shared, space).read_text(encoding="utf-8"))
        return Size(int(d["bytes"]), int(d["files"])), float(d["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, 0


def measure(paths: SpacePaths, shared: Path) -> SpaceUsage:
    u = SpaceUsage()
    trash = Path(TRASH_DIR).parts
    for rel, n in _files(paths.vault):
        top = rel.parts[0]
        if top == ".git":
            u.history.add(n)
        elif rel.parts[:len(trash)] == trash:
            u.trash.add(n)
        elif top.startswith("."):
            u.system.add(n)
        elif top in SEALED_FOLDERS:
            u.secret.add(n)
        else:
            (u.notes if rel.suffix.lower() == ".md" else u.attach).add(n)
            u.folders.setdefault(top if len(rel.parts) > 1 else "", Size()).add(n)
    if paths.private and not paths.private.is_relative_to(paths.vault):
        for _, n in _files(paths.private):
            u.secret.add(n)
    u.raw, u.raw_at = load_raw(shared, paths.name)
    return u


def human(n: int) -> str:
    if n < 1024:
        return f"{n}B"
    v = float(n)
    for unit in ("KB", "MB", "GB", "TB"):
        v /= 1024
        if v < 1023.95 or unit == "TB":
            return f"{v:.1f}{unit}"
    raise AssertionError
