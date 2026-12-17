"""80-private 비밀 노트 저장소. 입력 처리기만 쓴다(창구의 MCP 도구는 이 폴더를 보지 못한다. 웹 보기만 읽기 전용으로 연다).
기기에는 WebDAV로 볼트 안 80-private 폴더에 읽기 전용으로 내려간다.

비밀 노트 형식 (입력 처리기가 자동으로 만들고 채운다. NAS 안에서는 평문):

    ---
    type: secret
    ip: [10.0.0.1]
    account: [appadmin]
    password: [...]
    ---
    - WAS 1 IP: `10.0.0.1` · 2026-12-10 09:30 · [[수집함 노트]]

- 속성 값(ip, account, password, id, key, conn)이 마스킹 사전이다. 수집물에 나오면 이 노트로의 링크로 바뀐다.
- 노트 이름에는 값을 넣지 않는다. 링크 제목(노트 이름)은 에이전트에게 보인다.
- 핵심 로직 노트(type: logic)는 본문이 곧 값이다. 수집물에 다시 나오면 그 부분이 이 노트 링크로 바뀐다.
- '미분류'는 로컬 AI가 응답하지 않을 때만 쓰는 임시함이다. AI가 돌아오면 맞는 노트로 옮긴다.
- '제외 목록'은 AI가 비밀이 아니라고 뺀 값이다. 다시 사전에 들어오지 않는다.
- 창구가 저장 때 다시 검사하도록 값의 해시(와 제외 값)만 공유 파일로 내보낸다.
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
from pathlib import Path

import yaml

from .detect import detect
from .mask import DICT_KINDS, Secret, line_hash, logic_lines, norm, value_hash

UNSORTED = "미분류"
EXCLUDE = "제외 목록"
RESERVED = {UNSORTED, EXCLUDE, "등록 대기", "AI 검출"}
_BAD_TITLE = re.compile(r"[\[\]|#^\\/:*?\"<>\n\r\t]")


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


def _join(props: dict, body: str) -> str:
    fm = yaml.safe_dump(props, allow_unicode=True, sort_keys=False, width=1000).strip() if props else ""
    return (f"---\n{fm}\n---\n\n" if fm else "") + body.strip() + "\n"


def _atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _vals(props: dict, kind: str) -> list[str]:
    v = props.get(kind) or []
    return [str(x) for x in (v if isinstance(v, list) else [v]) if x not in (None, "")]


def _code(value: str) -> str:
    return "`` " + value + " ``" if "`" in value else f"`{value}`"


class PrivateStore:
    def __init__(self, root: Path, hash_file: Path | None = None):
        self.root = root
        self.hash_file = hash_file
        self.lock = threading.RLock()

    # --- 읽기 ---
    def _files(self) -> list[Path]:
        if not self.root.exists():
            return []
        return [p for p in sorted(self.root.rglob("*.md"))
                if not any(part.startswith(".") for part in p.relative_to(self.root).parts)]

    def _path(self, title: str) -> Path:
        found = next((p for p in self._files() if p.stem == title), None)
        return found or self.root / f"{title}.md"

    def _read(self, title: str) -> tuple[dict, str]:
        p = self._path(title)
        return _split(p.read_text(encoding="utf-8")) if p.exists() else ({}, "")

    def notes(self) -> list[str]:
        """값을 담는 비밀 노트 이름(임시함·핵심 로직 제외). AI 분류의 후보."""
        out = []
        for p in self._files():
            props, _ = _split(p.read_text(encoding="utf-8"))
            if p.stem not in RESERVED and props.get("type") != "logic":
                out.append(p.stem)
        return out

    def secrets(self) -> list[Secret]:
        out = []
        for p in self._files():
            if p.stem == EXCLUDE:
                continue
            props, body = _split(p.read_text(encoding="utf-8"))
            if props.get("type") == "logic":
                if body.strip():
                    out.append(Secret(body.strip(), "logic", p.stem))
                continue
            for kind in DICT_KINDS:
                out.extend(Secret(v, kind, p.stem) for v in _vals(props, kind))
        return out

    def excluded(self) -> set[str]:
        props, _ = self._read(EXCLUDE)
        return {norm(v) for v in _vals(props, "values")}

    def find(self, value: str) -> str | None:
        n = norm(value)
        return next((s.note for s in self.secrets() if s.kind != "logic" and norm(s.value) == n), None)

    # --- 이름 ---
    def safe_title(self, name: str) -> str | None:
        """AI가 지은 비밀 노트 이름을 다듬는다. 값이 들어 있거나 쓸 수 없으면 None."""
        t = re.sub(r"\s+", " ", _BAD_TITLE.sub(" ", name or "")).strip(" .")[:40].strip()
        if len(t) < 2 or t in RESERVED or detect(t):
            return None
        low = t.lower()
        for s in self.secrets():
            if s.kind != "logic" and len(s.value) >= 3 and norm(s.value) in low:
                return None
        return t

    # --- 쓰기 ---
    def add(self, entries: list[tuple[str, str, str, str]], source: str, when: str) -> None:
        """entries: (비밀 노트, 종류, 값, 설명). 노트가 없으면 만든다. 바로 마스킹 사전이 된다."""
        if not entries:
            return
        with self.lock:
            excluded = self.excluded()
            by_note: dict[str, list[tuple[str, str, str]]] = {}
            for note, kind, value, label in entries:
                if norm(value) in excluded:
                    continue
                by_note.setdefault(note, []).append((kind, value, label))
            for note, items in by_note.items():
                p = self._path(note)
                props, body = self._read(note)
                props.setdefault("type", "secret")
                lines = []
                for kind, value, label in items:
                    cur = _vals(props, kind)
                    if any(norm(v) == norm(value) for v in cur):
                        continue
                    props[kind] = cur + [value]
                    lines.append(f"- {label or kind}: {_code(value)} · {when} · {source}")
                if lines:
                    _atomic(p, _join(props, body.rstrip() + "\n" + "\n".join(lines)))
            self.export_hashes()

    def move(self, value: str, to_note: str, label: str, when: str) -> bool:
        """값을 다른 비밀 노트로 옮긴다(미분류 -> 맞는 노트)."""
        with self.lock:
            n = norm(value)
            for p in self._files():
                props, body = _split(p.read_text(encoding="utf-8"))
                for kind in DICT_KINDS:
                    cur = _vals(props, kind)
                    if any(norm(v) == n for v in cur):
                        if p.stem == to_note:
                            return False
                        props[kind] = [v for v in cur if norm(v) != n]
                        if not props[kind]:
                            del props[kind]
                        src = re.search(r"·\s*(\[\[[^\]]+\]\]|\S+)\s*$", next(
                            (ln for ln in body.splitlines() if value in ln), "")) if body else None
                        body = "\n".join(ln for ln in body.splitlines() if value not in ln)
                        _atomic(p, _join(props, body))
                        self.add([(to_note, kind, value, label)], src.group(1) if src else f"{p.stem}에서 옮김",
                                 when)
                        return True
            return False

    def exclude(self, value: str, reason: str, when: str) -> None:
        """비밀이 아닌 값: 사전에서 빼고 제외 목록에 남긴다. 비밀번호였다면 노트 본문에 참고로 남긴다."""
        with self.lock:
            n = norm(value)
            for p in self._files():
                if p.stem == EXCLUDE:
                    continue
                props, body = _split(p.read_text(encoding="utf-8"))
                changed = False
                for kind in DICT_KINDS:
                    cur = _vals(props, kind)
                    if any(norm(v) == n for v in cur):
                        props[kind] = [v for v in cur if norm(v) != n]
                        if not props[kind]:
                            del props[kind]
                        changed = True
                if changed:
                    _atomic(p, _join(props, body.rstrip() + f"\n- 사전에서 뺌: {_code(value)} · {when} · {reason}"))
            props, body = self._read(EXCLUDE)
            cur = _vals(props, "values")
            if not any(norm(v) == n for v in cur):
                props["type"] = "secret-exclude"
                props["values"] = cur + [value]
                _atomic(self._path(EXCLUDE), _join(props, body.rstrip() + f"\n- {_code(value)} · {when} · {reason}"))
            self.export_hashes()

    def add_logic(self, title: str, text: str, source: str, when: str) -> str:
        with self.lock:
            props = {"type": "logic", "added": when, "source": source}
            _atomic(self._path(title), _join(props, text.strip()))
            self.export_hashes()
            return title

    def logic_notes(self) -> list[tuple[str, dict, str]]:
        """(이름, 속성, 본문) 핵심 로직 노트."""
        out = []
        for p in self._files():
            props, body = _split(p.read_text(encoding="utf-8"))
            if props.get("type") == "logic":
                out.append((p.stem, props, body))
        return out

    def set_logic(self, title: str, props: dict, text: str) -> None:
        with self.lock:
            _atomic(self._path(title), _join(props, text.strip()))
            self.export_hashes()

    def remove(self, title: str) -> None:
        with self.lock:
            p = self._path(title)
            if p.exists():
                p.unlink()
            self.export_hashes()

    # --- 재검사 기록 ---
    def _reviewed_path(self) -> Path:
        return self.root / ".reviewed"

    def unreviewed(self) -> list[Secret]:
        p = self._reviewed_path()
        done = set(p.read_text().split()) if p.exists() else set()
        return [s for s in self.secrets() if s.kind in ("ip", "account", "id", "password")
                and value_hash(s.value) not in done]

    def mark_reviewed(self, values: list[str]) -> None:
        with self.lock:
            p = self._reviewed_path()
            done = set(p.read_text().split()) if p.exists() else set()
            done.update(value_hash(v) for v in values)
            _atomic(p, "\n".join(sorted(done)) + "\n")

    def label_of(self, value: str) -> str:
        for p in self._files():
            for ln in p.read_text(encoding="utf-8").splitlines():
                if ln.startswith("- ") and f"`{value}`" in ln:
                    return ln[2:].split(":", 1)[0]
        return ""

    def source_of(self, value: str) -> str | None:
        """미분류 값이 처음 나온 수집함 노트 이름."""
        for ln in self._read(UNSORTED)[1].splitlines():
            if f"`{value}`" in ln:
                m = re.search(r"\[\[([^\]|]+)\]\]", ln)
                return m.group(1) if m else None
        return None

    def unsorted(self) -> list[Secret]:
        props, _ = self._read(UNSORTED)
        return [Secret(v, k, UNSORTED) for k in DICT_KINDS for v in _vals(props, k)]

    def export_hashes(self) -> int:
        """창구용 공유 파일: 값 해시, 핵심 로직 줄 해시(L...), 제외 값(allow:...)."""
        if not self.hash_file:
            return 0
        lines = set()
        for s in self.secrets():
            if s.kind == "logic":
                lines.update(line_hash(x) for x in logic_lines(s.value))
            else:
                lines.add(value_hash(s.value))
        props, _ = self._read(EXCLUDE)
        allow = sorted("allow:" + v for v in _vals(props, "values") if "\n" not in v)
        _atomic(self.hash_file, "\n".join(sorted(lines) + allow) + "\n")
        return len(lines)
