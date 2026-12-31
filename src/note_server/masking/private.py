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

- 속성 값(ip, account, password, id, key, conn, other)이 마스킹 사전이다. 수집물에 나오면 이 노트로의 링크로 바뀐다.
- 노트 이름에는 값을 넣지 않는다. 링크 제목(노트 이름)은 에이전트에게 보인다.
- 핵심 로직 노트(type: logic)는 본문이 곧 값이다. 수집물에 다시 나오면 그 부분이 이 노트 링크로 바뀐다.
- '미분류'는 로컬 AI가 응답하지 않을 때만 쓰는 임시함이다. AI가 돌아오면 맞는 노트로 옮긴다.
- '제외 목록'은 AI가 비밀이 아니라고 뺀 값이다. 다시 사전에 들어오지 않는다.
- 창구가 저장 때 다시 검사하도록 값의 해시(와 제외 값)만 공유 파일로 내보낸다.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import uuid
from datetime import datetime
from pathlib import Path

import yaml

from ..core.errors import NoteError
from ..core.note import version_hash
from .detect import detect
from .mask import DICT_KINDS, Secret, homes, line_hash, logic_lines, norm, value_hash

UNSORTED = "미분류"
EXCLUDE = "제외 목록"
RESERVED = {UNSORTED, EXCLUDE, "등록 대기", "AI 검출"}
OLD = "old_"  # 바꾸거나 지운 값: old_password 처럼 남겨 계속 가린다(예전 수집물·원본에 남아 있을 수 있어서)
VERSIONS = ".versions"  # 비밀 작업실에서 바꾸기 전 내용(되돌리기용). WebDAV는 점(.) 폴더를 내려보내지 않는다
OLD_LOGIC = ".old-logic.json"  # 핵심 로직의 예전 본문. 수집물에 다시 나오면 지금 노트 링크로 가린다
CHANGES = ".changes.jsonl"  # 비밀 작업실 변경 기록. 값은 적지 않는다
KIND_LABEL = {"ip": "IP", "account": "계정", "password": "비밀번호", "id": "고유식별정보", "key": "키·인증서",
              "conn": "접속 문자열", "other": "기타"}
LOCKED = ".locked"  # 사람이 작업실에서 확인한 값의 해시. 로컬 AI 재검사가 '비밀 아님'으로 빼지 못한다
ASKS = ".asks.json"  # 무엇인지 몰라 사람이 정할 값(확인 필요). 값이 들어 있어 비밀 노트 폴더에만 둔다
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
    def __init__(self, root: Path, hash_file: Path | None = None, tz=None):
        self.root = root
        self.hash_file = hash_file
        self.tz = tz  # 작업실 기록·버전 시각(없으면 서버 시각)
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
        """마스킹 사전. 지금 값이 먼저, 옛 값(old_)이 뒤. 같은 값이 옛 값으로도 남아 있으면 지금 값의 노트를 가리킨다."""
        out, old = [], []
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
                old.extend(Secret(v, kind, p.stem) for v in _vals(props, OLD + kind))
        out += old
        for title, bodies in self._old_logic().items():
            if self.exists(title):
                out.extend(Secret(b.strip(), "logic", title) for b in bodies if b.strip())
        return out

    def excluded(self) -> set[str]:
        props, _ = self._read(EXCLUDE)
        return {norm(v) for v in _vals(props, "values")}

    def find(self, value: str) -> str | None:
        n = norm(value)
        return next((s.note for s in self.secrets() if s.kind != "logic" and norm(s.value) == n), None)

    def homes(self) -> dict[str, list[str]]:
        """값(norm) -> 그 값이 적힌 비밀 노트들(지금 값으로 적힌 노트가 먼저)."""
        return homes(self.secrets())

    def twin(self, placer, note: str, owner: str) -> str:
        """비밀 노트 이름을 다른 고객사(owner) 것으로 바꾼 이름. 값을 적을 수 없는 이름이면 빈 글."""
        t = self.safe_title(placer.rename(note, owner)) or ""
        return "" if t == note or (t and self.exists(t) and self.load(t)[0].get("type") == "logic") else t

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
                    lines.append(f"- {label or KIND_LABEL.get(kind, kind)}: {_code(value)} · {when} · {source}")
                if lines:
                    _atomic(p, _join(props, body.rstrip() + "\n" + "\n".join(lines)))
            self.export_hashes()

    def move(self, value: str, to_note: str, label: str, when: str, frm: str = "") -> bool:
        """값을 다른 비밀 노트로 옮긴다(미분류 -> 맞는 노트). frm: 같은 값이 여러 노트에 있을 때 뺄 노트."""
        with self.lock:
            n = norm(value)
            for p in self._files():
                if frm and p.stem != frm:
                    continue
                props, body = _split(p.read_text(encoding="utf-8"))
                for kind in DICT_KINDS:
                    cur = _vals(props, kind)
                    if any(norm(v) == n for v in cur):
                        if p.stem == to_note:
                            return False
                        props[kind] = [v for v in cur if norm(v) != n]
                        if not props[kind]:
                            del props[kind]
                        line = self.record_line(body, value)
                        src = re.search(r"·\s*(\[\[[^\]]+\]\]|\S+)\s*$", line)
                        body = "\n".join(ln for ln in body.splitlines() if not line or ln != line)
                        _atomic(p, _join(props, body))
                        self.add([(to_note, kind, value, label)], src.group(1) if src else f"{p.stem}에서 옮김",
                                 when)
                        return True
            return False

    @staticmethod
    def record_line(body: str, value: str) -> str:
        """본문에서 이 값을 적을 때 남긴 기록 줄("- 설명: `값` · 시각 · 출처"). 없으면 빈 글."""
        return next((ln for ln in body.splitlines()
                     if ln.startswith("- ") and f": {_code(value)} · " in ln and not ln.startswith("- 사전에서 뺌")), "")

    def relocate(self, user: str, title: str, value: str, into: str, expect: str) -> str:
        """사람이 값 하나를 다른 비밀 노트로 옮긴다(없는 이름이면 새로 만든다). 잠가서 AI가 되돌리지 못한다."""
        with self.lock:
            props, body, ver = self.load(title)
            if ver != expect:
                raise NoteError("conflict", "편집을 연 뒤에 이 비밀 노트가 바뀌었어요.")
            n, into = norm(value), (into or "").strip()
            hit = next(((k, v) for k in DICT_KINDS for v in _vals(props, k) if norm(v) == n), None)
            if not hit:
                raise NoteError("not_found", "이 노트에 그 값이 없어요.")
            if not into or into == title or into in RESERVED:
                raise NoteError("bad_move", "옮길 비밀 노트를 골라 주세요.")
            if self.exists(into):
                if self.load(into)[0].get("type") == "logic":
                    raise NoteError("bad_move", "핵심 로직 노트로는 옮길 수 없어요.")
                self._snapshot(into)
            else:
                into = self._check_title(into)
            kind, value = hit
            self._snapshot(title)
            line = self.record_line(body, value)
            label = line[2:].split(f": {_code(value)}", 1)[0] if line else KIND_LABEL.get(kind, kind)
            # 새 노트에 먼저 적고 뺀다(중간에 멈춰도 값이 사전에서 사라지지 않게)
            self.add([(into, kind, value, label)], f"비밀 작업실({user})", self._now("%Y-%m-%d %H:%M"))
            props[kind] = [v for v in _vals(props, kind) if norm(v) != n]
            if not props[kind]:
                del props[kind]
            _atomic(self._path(title), _join(props, "\n".join(ln for ln in body.splitlines() if not line or ln != line)))
            self.lock_values([value])
            self.export_hashes()
            self.log(user, title, "값 옮김", f"→ {into}, {KIND_LABEL.get(kind, kind)}")
            return into

    def recorded(self) -> list[tuple[Secret, str]]:
        """AI가 적은(잠기지 않은) 지금 값과, 기록 줄에 남은 출처 노트 이름."""
        out, locked = [], self.locked()
        for p in self._files():
            if p.stem in RESERVED:
                continue
            props, body = _split(p.read_text(encoding="utf-8"))
            if props.get("type") == "logic":
                continue
            for kind in DICT_KINDS:
                for v in _vals(props, kind):
                    if value_hash(v) in locked:
                        continue
                    m = re.search(r"·\s*\[\[([^\]|]+)\]\]\s*$", self.record_line(body, v))
                    out.append((Secret(v, kind, p.stem), m.group(1) if m else ""))
        return out

    def exclude(self, value: str, reason: str, when: str, *, human: bool = False) -> bool:
        """비밀이 아닌 값: 사전에서 빼고 제외 목록에 남긴다. 비밀번호였다면 노트 본문에 참고로 남긴다.
        사람이 확인한 값(잠금)은 AI가 빼지 못한다(False). 사람이 빼면(human) 옛 값까지 뺀다."""
        with self.lock:
            if not human and value_hash(value) in self.locked():
                return False
            n = norm(value)
            for p in self._files():
                if p.stem == EXCLUDE:
                    continue
                props, body = _split(p.read_text(encoding="utf-8"))
                changed = False
                for kind in [*DICT_KINDS, *((OLD + k for k in DICT_KINDS) if human else ())]:
                    cur = _vals(props, kind)
                    if any(norm(v) == n for v in cur):
                        props[kind] = [v for v in cur if norm(v) != n]
                        if not props[kind]:
                            del props[kind]
                        changed = True
                if changed:
                    line = self.record_line(body, value)  # 남겨 두면 아직 비밀값인 것처럼 보인다
                    body = "\n".join(ln for ln in body.splitlines() if not line or ln != line)
                    _atomic(p, _join(props, body.rstrip() + f"\n- 사전에서 뺌: {_code(value)} · {when} · {reason}"))
            props, body = self._read(EXCLUDE)
            cur = _vals(props, "values")
            if not any(norm(v) == n for v in cur):
                props["type"] = "secret-exclude"
                props["values"] = cur + [value]
                _atomic(self._path(EXCLUDE), _join(props, body.rstrip() + f"\n- {_code(value)} · {when} · {reason}"))
            self.export_hashes()
            return True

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
        done |= self.locked()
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

    # --- 비밀 작업실(사람이 고치기) ---
    def exists(self, title: str) -> bool:
        return any(p.stem == title for p in self._files())

    def version(self, title: str) -> str:
        p = self._path(title)
        return version_hash(p.read_bytes()) if p.exists() else ""

    def load(self, title: str) -> tuple[dict, str, str]:
        """(속성, 본문, 버전). 없으면 NoteError."""
        p = self._path(title)
        if not p.exists():
            raise NoteError("not_found", f"비밀 노트 '{title}'를 찾지 못했습니다.")
        data = p.read_bytes()
        props, body = _split(data.decode("utf-8"))
        return props, body, version_hash(data)

    def listing(self) -> list[dict]:
        """작업실 목록: 이름, 종류, 값 개수(옛 값 제외), 마지막 변경 시각."""
        out = []
        for p in self._files():
            props, body = _split(p.read_text(encoding="utf-8"))
            kind = props.get("type") or "secret"
            n = 1 if kind == "logic" and body.strip() else sum(len(_vals(props, k)) for k in DICT_KINDS)
            out.append({"title": p.stem, "kind": kind, "count": n, "mtime": p.stat().st_mtime,
                        "reserved": p.stem in RESERVED})
        return out

    def _old_logic(self) -> dict[str, list[str]]:
        p = self.root / OLD_LOGIC
        try:
            data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        except ValueError:
            data = {}
        return {str(k): [str(x) for x in v] for k, v in data.items() if isinstance(v, list)}

    def _save_old_logic(self, data: dict[str, list[str]]) -> None:
        _atomic(self.root / OLD_LOGIC, json.dumps(data, ensure_ascii=False, indent=1) + "\n")

    def _now(self, fmt: str) -> str:
        return datetime.now(self.tz).strftime(fmt)

    def _snapshot(self, title: str) -> None:
        p = self._path(title)
        if p.exists():
            d = self.root / VERSIONS / title
            stamp = self._now("%Y%m%d-%H%M%S-%f")
            _atomic(d / f"{stamp}.md", p.read_text(encoding="utf-8"))

    def log(self, user: str, title: str, action: str, detail: str = "") -> None:
        """변경 기록 한 줄. 값은 넣지 않는다(부르는 쪽이 종류·개수만 넘긴다)."""
        rec = {"t": self._now("%Y-%m-%d %H:%M:%S"), "user": user, "note": title, "action": action}
        if detail:
            rec["detail"] = detail[:300]
        with open(self.root / CHANGES, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def changes(self, title: str | None = None, limit: int = 50) -> list[dict]:
        p = self.root / CHANGES
        if not p.exists():
            return []
        out = []
        for ln in p.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if title is None or rec.get("note") == title or rec.get("to") == title:
                out.append(rec)
        return out[-limit:][::-1]

    def moved(self) -> dict[str, str]:
        """없어진 비밀 노트 이름 -> 지금 이름. 이름 바꾸기·합치기 기록을 따라간다.
        값을 모두 한 노트로 옮긴 뒤 지운 빈 노트도 그 노트로 본다. 지금 있는 이름은 넣지 않는다."""
        hops: list[tuple[str, str]] = []
        sent: dict[str, set[str]] = {}
        for r in reversed(self.changes(limit=10**9)):  # 오래된 것부터
            note, act, detail = str(r.get("note")), r.get("action"), str(r.get("detail") or "").removeprefix("→ ")
            if act == "이름 바꿈":
                hops.append((note, detail))
            elif act == "합침":
                hops.append((note, re.sub(r", 값 \d+개 옮김$", "", detail)))
            elif act == "값 옮김":
                sent.setdefault(note, set()).add(detail.rsplit(", ", 1)[0])
            elif act == "지움" and len(to := sent.pop(note, set())) == 1:
                hops.append((note, to.pop()))
        have = {p.stem for p in self._files()}
        low = {t.lower() for t in have}
        out = {}
        for i, (old, _) in enumerate(hops):  # 같은 이름을 여러 번 썼으면 마지막에 없어진 때가 남는다
            cur = old
            for a, b in hops[i:]:
                if a == cur:
                    cur = b
            out.pop(old, None)
            # 대소문자만 다른 노트가 따로 있으면 링크가 그 노트를 열므로 옮겨진 것으로 보지 않는다
            if old not in have and cur in have and (cur.lower() == old.lower() or old.lower() not in low):
                out[old] = cur
        return out

    def moved_to(self, title: str) -> str | None:
        return self.moved().get(title)

    def versions(self, title: str) -> list[str]:
        d = self.root / VERSIONS / title
        return sorted((p.stem for p in d.glob("*.md")), reverse=True) if d.is_dir() else []

    def version_text(self, title: str, stamp: str) -> str | None:
        if not re.fullmatch(r"\d{8}-\d{6}-\d{6}", stamp):
            return None
        p = self.root / VERSIONS / title / f"{stamp}.md"
        return p.read_text(encoding="utf-8") if p.exists() else None

    def _check_title(self, title: str, *, current: str = "") -> str:
        t = (title or "").strip()
        if t and t == current:
            return t
        safe = self.safe_title(t)
        if safe != t:
            raise NoteError("bad_title", "이 이름은 쓸 수 없어요. 비밀 값(IP·계정 등)이나 [ ] | # / : 같은 기호를 빼고, "
                                         "2~40자로 지어 주세요. 이름은 AI에게 보이는 링크 제목이 됩니다.")
        if self.exists(t):
            raise NoteError("exists", f"'{t}' 이름의 비밀 노트가 이미 있어요.")
        return t

    def save(self, user: str, title: str, *, values: list[tuple[str, str]] | None, body: str, expect: str,
             new_lines: list[tuple[str, str, str]] = (), labels: list[tuple[str, str]] = (), action: str = "편집") -> dict:
        """사람이 고친 비밀 노트를 저장한다.

        values: 지금 값 목록 [(종류, 값)]. None이면 속성은 그대로(핵심 로직). 빠진 값은 old_<종류>로 옮겨 계속 가린다.
        new_lines: 새로 넣은 값의 설명 줄(종류, 값, 설명). 본문 끝에 기록으로 붙인다.
        labels: 이름(설명)만 바꾼 값 [(값, 이름)].
        expect: 연 때의 버전. 다르면 conflict.
        """
        with self.lock:
            props, old_body, ver = self.load(title)
            if ver != expect:
                raise NoteError("conflict", "편집을 연 뒤에 이 비밀 노트가 바뀌었어요(수집이나 다른 창).")
            kind = props.get("type") or "secret"
            added = removed = 0
            if values is not None and kind != "logic":
                now: dict[str, list[str]] = {}
                seen: set[str] = set()
                for k, v in values:
                    v = v.strip()
                    if k not in DICT_KINDS or not v or norm(v) in seen:
                        continue
                    seen.add(norm(v))
                    now.setdefault(k, []).append(v)
                before = {norm(v) for k in DICT_KINDS for v in _vals(props, k)}
                for k in DICT_KINDS:
                    gone = [v for v in _vals(props, k) if norm(v) not in seen]
                    olds = [v for v in _vals(props, OLD + k) if norm(v) not in seen]
                    for v in gone:
                        if all(norm(v) != norm(o) for o in olds):
                            olds.append(v)
                    removed += len(gone)
                    props.pop(k, None)
                    props.pop(OLD + k, None)
                    if now.get(k):
                        props[k] = now[k]
                    if olds:
                        props[OLD + k] = olds
                added = len(seen - before)
                # 속성 순서: type, 지금 값, 옛 값, 나머지
                order = ["type", *DICT_KINDS, *(OLD + k for k in DICT_KINDS)]
                props = {**{k: props[k] for k in order if k in props},
                         **{k: v for k, v in props.items() if k not in order}}
            body = body.replace("\r\n", "\n").strip()
            when = self._now("%Y-%m-%d %H:%M")
            if new_lines:
                body += "\n" + "\n".join(f"- {lb or k}: {_code(v)} · {when} · 비밀 작업실({user})"
                                           for k, v, lb in new_lines)
            for v, lb in labels if kind != "logic" else ():
                lb = self.clean_label(lb)
                line = self.record_line(body, v)
                if lb and line:
                    body = "\n".join(f"- {lb}{ln[ln.index(f': {_code(v)}'):]}" if ln == line else ln for ln in body.splitlines())
                elif lb and any(norm(v) == norm(x) for k in DICT_KINDS for x in _vals(props, k)):
                    body += f"\n- {lb}: {_code(v)} · {when} · 비밀 작업실({user})"
            if kind == "logic" and norm(old_body) != norm(body) and old_body.strip():
                data = self._old_logic()
                lst = data.setdefault(title, [])
                if old_body.strip() not in lst:
                    lst.append(old_body.strip())
                self._save_old_logic(data)
            self._snapshot(title)
            _atomic(self._path(title), _join(props, body))
            if kind != "logic":
                self.lock_values([v for k in DICT_KINDS for v in _vals(props, k)])
            self.export_hashes()
            parts = []
            if added:
                parts.append(f"값 {added}개 추가")
            if removed:
                parts.append(f"값 {removed}개를 옛 값으로")
            if norm(old_body) != norm(body):
                parts.append("본문 수정")
            self.log(user, title, action, ", ".join(parts) or "변경 없음")
            return {"title": title, "version": self.version(title), "added": added, "removed": removed}

    def create(self, user: str, title: str, kind: str = "secret") -> str:
        with self.lock:
            t = self._check_title(title)
            props = {"type": "logic" if kind == "logic" else "secret"}
            if kind == "logic":
                props["added"] = self._now("%Y-%m-%d %H:%M")
                props["source"] = f"비밀 작업실({user})"
            _atomic(self.root / f"{t}.md", _join(props, ""))
            self.log(user, t, "새로 만듦", "핵심 로직" if kind == "logic" else "")
            return t

    def rename(self, user: str, title: str, new: str, expect: str) -> str:
        with self.lock:
            if title in RESERVED:
                raise NoteError("reserved", "이 노트는 이름을 바꿀 수 없어요.")
            _, _, ver = self.load(title)
            if ver != expect:
                raise NoteError("conflict", "편집을 연 뒤에 이 비밀 노트가 바뀌었어요.")
            t = self._check_title(new, current=title)
            if t == title:
                return t
            old = self._path(title)
            self._snapshot(title)
            os.replace(old, old.with_name(f"{t}.md"))
            vd = self.root / VERSIONS / title
            if vd.is_dir() and not (self.root / VERSIONS / t).exists():
                os.replace(vd, self.root / VERSIONS / t)
            data = self._old_logic()
            if title in data:
                data[t] = data.pop(title)
                self._save_old_logic(data)
            self.export_hashes()
            self.log(user, title, "이름 바꿈", f"→ {t}")
            return t

    def merge(self, user: str, title: str, into: str, expect: str) -> dict:
        """title의 값(옛 값 포함)과 본문을 into로 옮기고 title은 지운다(버전은 남는다)."""
        with self.lock:
            if title == into or title in RESERVED and title != UNSORTED or into in RESERVED:
                raise NoteError("bad_merge", "이 두 노트는 합칠 수 없어요.")
            a, abody, ver = self.load(title)
            if ver != expect:
                raise NoteError("conflict", "편집을 연 뒤에 이 비밀 노트가 바뀌었어요.")
            b, bbody, _ = self.load(into)
            if (a.get("type") == "logic") != (b.get("type") == "logic"):
                raise NoteError("bad_merge", "핵심 로직 노트와 접속 정보 노트는 합칠 수 없어요.")
            n = 0
            for k in [*DICT_KINDS, *(OLD + x for x in DICT_KINDS)]:
                cur = _vals(b, k)
                for v in _vals(a, k):
                    if all(norm(v) != norm(c) for c in cur):
                        cur.append(v)
                        n += 1
                if cur:
                    b[k] = cur
            if abody.strip():
                bbody = bbody.rstrip() + f"\n\n## {title}에서 합침\n\n" + abody.strip()
            data = self._old_logic()
            if a.get("type") == "logic" and abody.strip():
                data.setdefault(into, []).append(abody.strip())
            if title in data:
                data.setdefault(into, []).extend(data.pop(title))
            self._save_old_logic(data)
            self._snapshot(into)
            self._snapshot(title)
            _atomic(self._path(into), _join(b, bbody))
            self._path(title).unlink()
            self.export_hashes()
            self.log(user, title, "합침", f"→ {into}, 값 {n}개 옮김")
            return {"title": into, "moved": n}

    def delete_empty(self, user: str, title: str, expect: str) -> None:
        """값이 하나도 없는(옛 값도 없는) 노트만 지운다. 값이 있으면 합치기를 쓰게 한다(값이 풀리지 않게)."""
        with self.lock:
            props, body, ver = self.load(title)
            if ver != expect:
                raise NoteError("conflict", "편집을 연 뒤에 이 비밀 노트가 바뀌었어요.")
            if title in RESERVED:
                raise NoteError("reserved", "이 노트는 지울 수 없어요.")
            has = any(_vals(props, k) or _vals(props, OLD + k) for k in DICT_KINDS) or (
                props.get("type") == "logic" and body.strip())
            if has:
                raise NoteError("has_values", "값이 남아 있는 비밀 노트는 지울 수 없어요(지우면 값이 가려지지 않게 돼요). "
                                              "다른 노트로 합치거나 값을 먼저 옮겨 주세요.")
            self._snapshot(title)
            self._path(title).unlink()
            self.export_hashes()
            self.log(user, title, "지움", "빈 노트")

    def restore_version(self, user: str, title: str, stamp: str, expect: str) -> str:
        """예전 버전으로 되돌린다. 그사이 생긴 값은 옛 값으로 남겨 계속 가린다."""
        text = self.version_text(title, stamp)
        if text is None:
            raise NoteError("not_found", "그 버전을 찾지 못했어요.")
        props, body = _split(text)
        values = None if props.get("type") == "logic" else [(k, v) for k in DICT_KINDS for v in _vals(props, k)]
        with self.lock:
            cur, _, ver = self.load(title)
            if ver != expect:
                raise NoteError("conflict", "편집을 연 뒤에 이 비밀 노트가 바뀌었어요.")
            # 되돌릴 버전의 옛 값도 살린다
            for k in DICT_KINDS:
                olds = _vals(cur, OLD + k)
                for v in _vals(props, OLD + k):
                    if all(norm(v) != norm(o) for o in olds):
                        olds.append(v)
                if olds:
                    cur[OLD + k] = olds
            _atomic(self._path(title), _join(cur, _split(self._path(title).read_text(encoding="utf-8"))[1]))
            r = self.save(user, title, values=values, body=body, expect=self.version(title))
            self.log(user, title, "되돌림", stamp)
            return r["version"]

    # --- 잠금·비밀 해제·되살리기 ---
    def locked(self) -> set[str]:
        p = self.root / LOCKED
        return set(p.read_text().split()) if p.exists() else set()

    def lock_values(self, values: list[str], unlock: bool = False) -> None:
        with self.lock:
            cur = self.locked()
            hs = {value_hash(v) for v in values}
            new = (cur - hs) if unlock else (cur | hs)
            if new != cur:
                _atomic(self.root / LOCKED, "\n".join(sorted(new)) + "\n")

    def excluded_values(self) -> list[tuple[str, str]]:
        """제외 목록의 (값, 이유 줄). 작업실에서 다시 비밀로 되돌릴 때 쓴다."""
        props, body = self._read(EXCLUDE)
        out = []
        for v in _vals(props, "values"):
            line = next((ln for ln in body.splitlines() if _code(v) in ln), "")
            out.append((v, line.split(" · ", 2)[-1] if line.count(" · ") >= 2 else ""))
        return out

    def reviewed_values(self) -> set[str]:
        """제외 목록 중 사람이 비밀이 아니라고 확인한 값(norm): '무시'를 눌렀거나 직접 비밀 해제한 것."""
        ignored = {norm(v) for v in _vals(self._read(EXCLUDE)[0], "ignored")}
        return ignored | {norm(v) for v, why in self.excluded_values() if why.startswith("사람이 비밀 해제")}

    def ignore(self, user: str, value: str) -> None:
        """제외 목록의 값을 사람이 확인했다고 적는다. 계속 가리지 않고, 확인할 목록에서만 빠진다."""
        with self.lock:
            props, body = self._read(EXCLUDE)
            n = norm(value)
            hit = next((v for v in _vals(props, "values") if norm(v) == n), None)
            if hit is None:
                raise NoteError("not_found", "제외 목록에 그 값이 없어요.")
            cur = _vals(props, "ignored")
            if all(norm(v) != n for v in cur):
                props["ignored"] = [*cur, hit]
                _atomic(self._path(EXCLUDE), _join(props, body))
                self.log(user, EXCLUDE, "무시")

    def declassify(self, user: str, title: str, value: str, reason: str) -> None:
        """사람이 값을 비밀에서 뺀다(이유 필수). 제외 목록에 남고 다시는 사전에 들어오지 않는다."""
        reason = re.sub(r"\s+", " ", reason or "").strip()[:200]
        if len(reason) < 2:
            raise NoteError("reason", "비밀에서 빼는 이유를 적어 주세요.")
        with self.lock:
            props, _, _ = self.load(title)
            n = norm(value)
            if not any(norm(v) == n for k in DICT_KINDS for v in [*_vals(props, k), *_vals(props, OLD + k)]):
                raise NoteError("not_found", "이 노트에 그 값이 없어요.")
            self._snapshot(title)
            self.exclude(value, f"사람이 비밀 해제({user}): {reason}", self._now("%Y-%m-%d %H:%M"), human=True)
            self.lock_values([value], unlock=True)
            self.log(user, title, "비밀 해제", reason)

    def unexclude(self, user: str, value: str, into: str, kind: str, label: str = "", *, create: bool = False) -> str:
        """제외 목록의 값을 다시 비밀로(고른 비밀 노트에). create면 into 이름으로 새로 만든다. 사람이 확인했으니 잠근다."""
        if kind not in DICT_KINDS:
            raise NoteError("bad_kind", "값 종류를 골라 주세요.")
        with self.lock:
            props, body = self._read(EXCLUDE)
            cur = _vals(props, "values")
            n = norm(value)
            if not any(norm(v) == n for v in cur):
                raise NoteError("not_found", "제외 목록에 그 값이 없어요.")
            if create:
                if n in into.lower():  # 아직 사전에 없는 값이라 이름 검사가 모른다
                    raise NoteError("bad_title", "비밀 노트 이름에 그 값을 넣을 수 없어요. 이름은 AI에게 보이는 링크 제목이 됩니다.")
                into = self.create(user, into)
            elif into in RESERVED or self.load(into)[0].get("type") == "logic":
                raise NoteError("bad_move", "넣을 비밀 노트를 골라 주세요.")
            props["values"] = [v for v in cur if norm(v) != n]
            if left := [v for v in _vals(props, "ignored") if norm(v) != n]:
                props["ignored"] = left
            else:
                props.pop("ignored", None)
            body = "\n".join(ln for ln in body.splitlines() if _code(value) not in ln)
            _atomic(self._path(EXCLUDE), _join(props, body))
            self._snapshot(into)
            self.add([(into, kind, value, label or KIND_LABEL.get(kind, kind))], f"비밀 작업실({user})",
                     self._now("%Y-%m-%d %H:%M"))
            self.lock_values([value])
            self.log(user, into, "다시 비밀로", KIND_LABEL.get(kind, kind))
            return into

    # --- 확인 필요 ---
    @staticmethod
    def clean_label(label: str) -> str:
        return re.sub(r"[`\s]+", " ", label or "").strip(" :·-")[:60]

    def _asks(self) -> list[dict]:
        try:
            data = json.loads((self.root / ASKS).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def _save_asks(self, rows: list[dict]) -> None:
        _atomic(self.root / ASKS, json.dumps(rows, ensure_ascii=False, indent=1) + "\n")

    def asks(self) -> list[dict]:
        """사람이 정할 값. home: 이미 비밀 노트에 적혀 있으면 그 이름(빈 글이면 노트에서 가리기만 한 값).
        그사이 비밀에서 빠졌거나 사람이 확인했거나 다른 글에서 무엇인지 밝혀진 값은 나오지 않는다."""
        rows = self._asks()
        if not rows:
            return []
        excluded, locked, where = self.excluded(), self.locked(), self.homes()
        out = []
        for r in rows:
            n = norm(r["value"])
            at = where.get(n, [])
            if n in excluded or value_hash(r["value"]) in locked or bool(at) != bool(r["home"]):
                continue
            out.append({**r, "home": r["home"] if r["home"] in at else at[0]} if at else r)
        return out

    def ask(self, rows: list[dict]) -> int:
        """확인할 값을 넣는다. 이미 있는 값은 다시 넣지 않는다. 새로 넣은 수."""
        with self.lock:
            cur = self.asks()
            have = {norm(r["value"]) for r in cur}
            n = 0
            for r in rows:
                if norm(r["value"]) not in have:
                    have.add(norm(r["value"]))
                    cur.append({"id": uuid.uuid4().hex[:12], "at": self._now("%Y-%m-%d %H:%M"), "kind": "other", "label": "", "note": "",
                                "line": "", "source": "", "home": "", "tried": True, "told": False, **r})
                    n += 1
            if n:
                self._save_asks(cur)
            return n

    def ask_update(self, rid: str, **kw) -> None:
        with self.lock:
            self._save_asks([{**r, **kw} if r["id"] == rid else r for r in self.asks()])

    def _ask(self, rid: str) -> dict:
        row = next((r for r in self.asks() if r["id"] == rid), None)
        if not row:
            raise NoteError("not_found", "이미 처리된 값이에요.")
        return row

    def settle_ask(self, user: str, rid: str, kind: str, label: str, into: str, *, create: bool = False, human: bool = True) -> str:
        """확인할 값의 종류·이름·비밀 노트를 정해 적는다. 사람이 정했으면(human) 잠가서 AI가 바꾸지 못한다."""
        if kind not in DICT_KINDS:
            raise NoteError("bad_kind", "분류를 골라 주세요.")
        with self.lock:
            r = self._ask(rid)
            value, n, home = r["value"], norm(r["value"]), r["home"]
            label = self.clean_label(label)
            if n in label.lower():
                raise NoteError("bad_label", "이름에 그 값을 넣을 수 없어요.")
            if create:
                if n in into.lower():  # 아직 사전에 없는 값이라 이름 검사가 모른다
                    raise NoteError("bad_title", "비밀 노트 이름에 그 값을 넣을 수 없어요. 이름은 AI에게 보이는 링크 제목이 됩니다.")
                into = self.create(user, into)
            elif into != home and (into in RESERVED or self.load(into)[0].get("type") == "logic"):
                raise NoteError("bad_move", "넣을 비밀 노트를 골라 주세요.")
            src = f"[[{r['source']}]]" if r["source"] else f"비밀 작업실({user})"
            when = self._now("%Y-%m-%d %H:%M")
            if into != home:  # 새 노트에 먼저 적고 뺀다(중간에 멈춰도 값이 사전에서 사라지지 않게)
                if self.exists(into):
                    self._snapshot(into)
                self.add([(into, kind, value, label)], src, when)
            if home:
                self._snapshot(home)
                props, body, _ = self.load(home)
                for k in DICT_KINDS:
                    if left := [v for v in _vals(props, k) if norm(v) != n]:
                        props[k] = left
                    else:
                        props.pop(k, None)
                line = self.record_line(body, value)
                body = "\n".join(ln for ln in body.splitlines() if not line or ln != line)
                if into == home:
                    props[kind] = [*_vals(props, kind), value]
                    body += f"\n- {label or KIND_LABEL[kind]}: {_code(value)} · {when} · {src}"
                _atomic(self._path(home), _join(props, body))
            if human:
                self.lock_values([value])
            self._save_asks([x for x in self._asks() if x["id"] != rid])
            self.export_hashes()
            self.log(user, into, "확인 필요에서 정함", KIND_LABEL[kind])
            return into

    def drop_ask(self, user: str, rid: str) -> None:
        """'비밀 아님'."""
        with self.lock:
            r = self._ask(rid)
            if r["home"]:
                self._snapshot(r["home"])
            self.exclude(r["value"], f"사람이 비밀 해제({user}): 확인 필요에서 비밀 아님", self._now("%Y-%m-%d %H:%M"), human=True)
            self._save_asks([x for x in self._asks() if x["id"] != rid])
            self.log(user, r["home"] or EXCLUDE, "비밀 해제", "확인 필요에서 비밀 아님")

    def tidy_records(self) -> int:
        """예전에 뺀 값의 처음 기록 줄을 지운다(아직 비밀값인 것처럼 보인다). '사전에서 뺌' 줄은 남고, 지우기 전 내용은 이전 버전에 남는다."""
        n = 0
        with self.lock:
            for p in self._files():
                if p.stem == EXCLUDE:
                    continue
                props, body = _split(p.read_text(encoding="utf-8"))
                if props.get("type") == "logic":
                    continue
                live = {norm(v) for k in DICT_KINDS for v in [*_vals(props, k), *_vals(props, OLD + k)]}
                bad = set()
                for m in re.finditer(r"(?m)^- 사전에서 뺌: (?:`` (.+?) ``|`([^`\n]+)`) · ", body):
                    v = m.group(1) or m.group(2)
                    if norm(v) not in live and (line := self.record_line(body, v)):
                        bad.add(line)
                if bad:
                    self._snapshot(p.stem)
                    _atomic(p, _join(props, "\n".join(ln for ln in body.splitlines() if ln not in bad)))
                    n += len(bad)
        return n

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
