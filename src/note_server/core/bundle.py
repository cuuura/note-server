"""한 공간의 노트를 ZIP 하나로 내려받기. 크기가 커도 메모리·디스크에 쌓지 않고 만들면서 보낸다."""

from __future__ import annotations

import io
import os
import zipfile
from collections.abc import Iterator
from pathlib import Path

from .schema import PRIVATE, SEALED_FOLDERS
from .spaces import SpacePaths


def _walk(root: Path) -> Iterator[Path]:
    """숨김 파일·폴더(변경 이력, 휴지통, 서버 기록)와 심볼릭 링크는 뺀다."""
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(x for x in dirs if not x.startswith("."))
        for n in sorted(names):
            p = Path(d, n)
            if not n.startswith(".") and p.is_file() and not p.is_symlink():
                yield p


def files(paths: SpacePaths, secret: bool = False) -> list[tuple[Path, str]]:
    """(파일, ZIP 안의 이름). 비밀 노트는 secret일 때만."""
    out = [(p, p.relative_to(paths.vault).as_posix()) for p in _walk(paths.vault)
           if p.relative_to(paths.vault).parts[0] not in SEALED_FOLDERS]
    if secret and paths.private is not None and paths.private.is_dir():
        out += [(p, f"{PRIVATE}/{p.relative_to(paths.private).as_posix()}") for p in _walk(paths.private)]
    return out


def summary(items: list[tuple[Path, str]]) -> tuple[int, int]:
    """(노트 수, 전체 바이트)"""
    size = 0
    for p, _ in items:
        try:
            size += p.stat().st_size
        except OSError:
            continue
    return sum(name.endswith(".md") for _, name in items), size


class _Pipe(io.RawIOBase):
    """zipfile이 쓴 것을 조금씩 꺼내 보내는 자리."""

    def __init__(self):
        self.buf = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        self.buf += b
        return len(b)

    def take(self) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        return out


def stream(items: list[tuple[Path, str]], chunk: int = 1 << 20) -> Iterator[bytes]:
    pipe = _Pipe()
    with zipfile.ZipFile(pipe, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
        for p, name in items:
            try:
                src = p.open("rb")
            except OSError:  # 만드는 사이 옮기거나 지운 노트
                continue
            with src:
                info = zipfile.ZipInfo.from_file(p, name, strict_timestamps=False)
                info.compress_type = zipfile.ZIP_DEFLATED
                with z.open(info, "w") as dst:
                    while data := src.read(chunk):
                        dst.write(data)
                        if pipe.buf:
                            yield pipe.take()
            yield pipe.take()
    yield pipe.take()
