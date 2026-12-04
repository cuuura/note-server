"""80-private 비밀 노트 저장소. 입력 처리기만 마운트한다(노트 서버 창구는 이 폴더를 보지 못한다).

비밀 노트 형식 (사람이 옵시디언이나 서버에서 직접 쓴다):

    ---
    ip: [10.0.0.1, 10.0.0.2]
    host: [was1.internal]
    account: [appadmin]
    path: [/u01/app]
    ---
    자유 메모

- 이 값들이 마스킹 사전이 된다. 수집물에 나오면 이 노트로의 링크로 바뀐다.
- 사전에 없던 IP가 수집물에서 나오면 '미분류' 노트에 자동으로 쌓인다. 나중에 맞는 노트로 옮긴다.
- 비밀번호는 값을 어디에도 적지 않는다. '등록 대기' 노트에 원본 위치만 남기고, 사람이 Vaultwarden에 넣는다.
- 창구가 저장 때 다시 검사하도록 값의 해시만 공유 파일로 내보낸다.
"""

from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

import yaml

from .mask import SECRET_KINDS, Secret, value_hash

UNSORTED = "미분류"
PENDING = "등록 대기"
AI_FOUND = "AI 검출"


def _split(text: str) -> tuple[dict, str]:
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end > 0:
            try:
                props = yaml.safe_load(text[4:end]) or {}
            except yaml.YAMLError:
                props = {}
            return (props if isinstance(props, dict) else {}), text[end + 4:].lstrip("\n")
    return {}, text


def _atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


class PrivateStore:
    def __init__(self, root: Path, hash_file: Path | None = None):
        self.root = root
        self.hash_file = hash_file
        self._lock = threading.Lock()

    def secrets(self) -> list[Secret]:
        out = []
        if not self.root.exists():
            return out
        for p in sorted(self.root.rglob("*.md")):
            if any(part.startswith(".") for part in p.relative_to(self.root).parts):
                continue
            props, _ = _split(p.read_text(encoding="utf-8"))
            for kind in SECRET_KINDS:
                vals = props.get(kind) or []
                for v in vals if isinstance(vals, list) else [vals]:
                    if v not in (None, ""):
                        out.append(Secret(str(v), kind, p.stem))
        return out

    def _append(self, title: str, kind: str | None, values: list[str], log: list[str]) -> None:
        p = self.root / f"{title}.md"
        props, body = _split(p.read_text(encoding="utf-8")) if p.exists() else ({}, "")
        if kind:
            cur = props.get(kind) or []
            cur = cur if isinstance(cur, list) else [cur]
            for v in values:
                if v not in cur:
                    cur.append(v)
            props[kind] = cur
        body = (body.rstrip() + "\n" + "\n".join(log)).strip() + "\n"
        fm = yaml.safe_dump(props, allow_unicode=True, sort_keys=False).strip() if props else ""
        _atomic(p, (f"---\n{fm}\n---\n\n" if fm else "") + body)

    def record(self, new_values: list[tuple[str, str]], password_lines: list[int], source: str, when: str) -> None:
        with self._lock:
            by_kind: dict[str, list[str]] = {}
            for kind, v in new_values:
                by_kind.setdefault(kind, []).append(v)
            for kind, vals in by_kind.items():
                self._append(UNSORTED, kind, vals,
                             [f"- {when} {kind} {len(vals)}개 추가 (출처: {source}). 맞는 비밀 노트로 옮겨 주세요."])
            if password_lines:
                lines = ", ".join(map(str, password_lines))
                self._append(PENDING, None, [],
                             [f"- {when} 비밀번호로 보이는 값 {len(password_lines)}건: 원본 {source}, {lines}번째 줄. "
                              "Vaultwarden에 등록한 뒤 이 줄을 지우세요."])
            self.export_hashes()

    def record_ai(self, found: list[tuple[str, str]], source: str, when: str) -> None:
        """로컬 AI가 찾은 값은 오탐이 섞일 수 있어 사전(속성)에 바로 넣지 않고 본문 목록으로 둔다.
        사람이 맞는 비밀 노트의 속성으로 옮기면 그때부터 사전이 된다."""
        if not found:
            return
        with self._lock:
            lines = [f"- {when} 출처 {source}: " + ", ".join(f"{k} `{v}`" for k, v in found)]
            self._append(AI_FOUND, None, [], lines)

    def export_hashes(self) -> int:
        if not self.hash_file:
            return 0
        hashes = sorted({value_hash(s.value) for s in self.secrets()})
        _atomic(self.hash_file, "\n".join(hashes) + ("\n" if hashes else ""))
        return len(hashes)
