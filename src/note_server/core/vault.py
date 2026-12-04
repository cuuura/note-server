"""볼트 서비스: 모든 입구(MCP, 이후 REST·CLI)가 공유하는 읽기·쓰기 로직."""

from __future__ import annotations

import fcntl
import os
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo

from .checks import check_note, check_title
from .errors import NoteError, Problems
from .index import Index
from .note import Note, Section, link_targets, version_hash
from .schema import (
    AGENT_PROPS, EMBEDS, INBOX, READ_ONLY_FOLDERS, SEALED_FOLDERS, SERVER_PROPS, TYPES,
)

GRADES = ("read", "draft", "full")


@dataclass(frozen=True)
class Agent:
    name: str
    grade: str = "read"

    def require(self, grade: str) -> None:
        if GRADES.index(self.grade) < GRADES.index(grade):
            raise NoteError(
                "forbidden", f"이 도구는 '{grade}' 등급이 필요합니다. 현재 등급: {self.grade}",
            )


def _parse(data: bytes, rel: str) -> Note:
    try:
        return Note.parse(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise NoteError("broken_note", f"노트 형식이 깨져 읽을 수 없습니다: {rel}", details={"reason": str(e)[:200]}) from e


class Vault:
    def __init__(
        self,
        root: Path,
        index_path: Path,
        *,
        git: bool = True,
        tz: str = "Asia/Seoul",
        mask_allow: frozenset[str] = frozenset(),
        sync_interval: float = 30.0,
        secret_hashes: Path | None = None,
    ):
        self.root = root.resolve()
        self.index = Index(self.root, index_path)
        self.secret_hashes_path = secret_hashes
        self._hashes: tuple[float, frozenset[str]] = (-1.0, frozenset())
        self.git = git and (self.root / ".git").exists()
        self.tz = ZoneInfo(tz)
        self.mask_allow = mask_allow
        self.sync_interval = sync_interval
        self._last_sync = 0.0
        self._mutex = threading.Lock()
        self._lock_file = self.root / ".note-server.lock"
        self.index.sync()
        self._last_sync = time.monotonic()

    # --- 공통 ---
    def _now(self) -> datetime:
        return datetime.now(self.tz)

    def maybe_sync(self) -> None:
        if time.monotonic() - self._last_sync >= self.sync_interval:
            self.index.sync()
            self._last_sync = time.monotonic()

    @contextmanager
    def _write_lock(self):
        """프로세스 안(스레드)과 프로세스 사이(린터 등) 모두를 막는 잠금."""
        with self._mutex:
            with open(self._lock_file, "a+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh, fcntl.LOCK_UN)

    def _resolve(self, path: str, *, keep_ext: bool = False) -> tuple[str, Path]:
        p = PurePosixPath(path.strip().lstrip("/"))
        if p.suffix != ".md" and not keep_ext:
            p = p.with_name(p.name + ".md")
        if ".." in p.parts or p.is_absolute() or not p.parts:
            raise NoteError("bad_path", "볼트 안의 상대 경로만 쓸 수 있습니다.")
        if p.parts[0].startswith("."):
            raise NoteError("bad_path", "숨김 폴더는 다룰 수 없습니다.")
        rel = p.as_posix()
        full = (self.root / rel).resolve()
        if self.root not in full.parents:
            raise NoteError("bad_path", "볼트 밖을 가리킵니다.")
        return rel, full

    def locate(self, ref: str) -> str:
        """경로, 제목, 별칭 어느 것으로든 노트를 찾는다."""
        self.maybe_sync()
        ref = ref.strip()
        if "/" in ref or ref.endswith(".md"):
            rel, full = self._resolve(ref)
            if full.exists() or rel.split("/", 1)[0] in SEALED_FOLDERS:
                return rel
        name = ref.removeprefix("[[").removesuffix("]]")
        found = self.index.titles().get(name.lower())
        if not found:
            raise NoteError("not_found", f"노트를 찾지 못했습니다: {ref}", fix="search로 찾아 경로를 쓰세요.")
        return found

    def _folder_titles(self, folder: str) -> set[str]:
        return {r["title"].lower() for r in self.index.list(folder=folder)}

    def _known_hashes(self) -> frozenset[str]:
        p = self.secret_hashes_path
        if not p or not p.exists():
            return frozenset()
        m = p.stat().st_mtime
        if m != self._hashes[0]:
            self._hashes = (m, frozenset(x.strip() for x in p.read_text().splitlines() if x.strip()))
        return self._hashes[1]

    def _validate(self, note: Note) -> None:
        errs = check_note(note, folder_titles=self._folder_titles, mask_allow=self.mask_allow)
        known = self._known_hashes()
        if known:
            from ..masking.mask import tokens, value_hash

            if any(value_hash(t) in known for t in tokens(note.render())):
                errs.append(NoteError(
                    "known_secret",
                    "비밀 노트에 등록된 값(IP·호스트명·계정명·경로)이 들어 있습니다. 값은 알려 주지 않습니다.",
                    fix="사용자가 준 원문을 그대로 옮기지 말고 수집함의 가려진 사본(<IP-1>, [[비밀 노트]] 링크)을 쓰세요.",
                ))
        if errs:
            raise Problems(errs)

    def _write(self, rel: str, full: Path, text: str, agent: Agent, message: str) -> str:
        full.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=full.parent, prefix=".tmp-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, full)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self.index.update(rel)
        if self.git:
            self._commit(rel, agent, message)
        return version_hash(text.encode("utf-8"))

    def _commit(self, rel: str, agent: Agent, message: str) -> None:
        env = {**os.environ, "GIT_COMMITTER_NAME": "note-server", "GIT_COMMITTER_EMAIL": "note-server@vault.local"}
        subprocess.run(["git", "-C", str(self.root), "add", "--", rel], check=True, env=env, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.root), "commit", "-q", "--author",
             f"{agent.name} <{agent.name}@agent.vault.local>", "-m", message, "--", rel],
            check=True, env=env, capture_output=True,
        )

    def system_write(self, rel: str, text: str, author: str, message: str, *, expect: str | None) -> bool:
        """린터 같은 서버 내부 작업용 쓰기. expect(쓰기 전 버전)가 다르면 건너뛴다.
        잠금 안에서 처리하므로 창구의 쓰기와 겹치지 않는다. 썼으면 True.
        .md가 아닌 파일(Bases 뷰 등)은 90-meta에만 쓴다."""
        keep = not rel.endswith(".md") and rel.startswith("90-meta/")
        rel, full = self._resolve(rel, keep_ext=keep)
        with self._write_lock():
            if expect is not None:
                if not full.exists() or version_hash(full.read_bytes()) != expect:
                    return False
            if full.exists() and full.read_text(encoding="utf-8") == text:
                return False
            self._write(rel, full, text, Agent(author, "full"), message)
            return True

    # --- 읽기 ---
    def read(self, ref: str) -> dict[str, Any]:
        rel = self.locate(ref)
        if rel.split("/", 1)[0] in SEALED_FOLDERS:
            return {
                "ok": True, "path": rel, "title": PurePosixPath(rel).stem, "sealed": True,
                "message": "비밀 노트입니다. 본문은 열람할 수 없습니다. 값은 사람이 Vaultwarden이나 PC에서 확인합니다.",
            }
        _, full = self._resolve(rel)
        data = full.read_bytes()
        note = _parse(data, rel)
        backlinks = self._backlinks(PurePosixPath(rel).stem)
        return {
            "ok": True, "path": rel, "title": full.stem, "version": version_hash(data),
            "properties": note.properties, "body": note.body,
            "sections": [s.name for s in note.sections], "backlinks": backlinks,
        }

    def _backlinks(self, title: str) -> list[str]:
        return self.index.backlinks(title)

    def search(self, query: str, **filters: Any) -> dict[str, Any]:
        self.maybe_sync()
        hits = self.index.search(query, **filters)
        out: dict[str, Any] = {"ok": True, "count": len(hits), "results": [h.to_dict() for h in hits]}
        if len(hits) >= 2 and hits[0].score > 0 and hits[1].score >= hits[0].score * 0.8:
            out["ambiguous"] = True
            out["hint"] = "후보가 비슷합니다. 추측하지 말고 사용자에게 어느 것인지 물어보세요."
        if not hits:
            out["hint"] = "결과가 없습니다. 다른 표현이나 필터를 빼고 다시 찾아보세요."
        return out

    # --- 쓰기 ---
    def _writable(self, rel: str) -> None:
        top = rel.split("/", 1)[0]
        if top in SEALED_FOLDERS or top in READ_ONLY_FOLDERS:
            raise NoteError("forbidden", f"{top} 폴더는 이 창구로 쓸 수 없습니다.")

    def _check_editable(self, note: Note, agent: Agent) -> None:
        agent.require("draft")
        status = note.properties.get("status")
        if status == "verified":
            raise NoteError(
                "verified_note",
                "검증된(verified) 노트는 직접 고칠 수 없습니다. 수정 제안 기능이 생기기 전까지는 사용자에게 알리세요.",
            )
        if agent.grade == "draft":
            if not (status == "draft" and note.properties.get("author") == agent.name):
                raise NoteError("forbidden", "초안 등급은 자기가 만든 draft 노트만 고칠 수 있습니다.")

    def create(
        self,
        agent: Agent,
        *,
        type: str,
        title: str,
        properties: dict[str, Any] | None = None,
        sections: dict[str, str] | None = None,
        lead: str = "",
    ) -> dict[str, Any]:
        agent.require("draft")
        spec = TYPES.get(type)
        if spec is None:
            raise NoteError("unknown_type", f"알 수 없는 종류입니다: {type}", details={"types": sorted(TYPES)})
        props = dict(properties or {})
        reserved = sorted(set(props) & SERVER_PROPS)
        if reserved:
            raise NoteError("reserved_property", f"서버가 정하는 속성입니다: {', '.join(reserved)}", fix="빼고 다시 보내세요.")
        now = self._now()
        filled: dict[str, Any] = {}

        title = title.strip()
        if spec.dated_name:
            day = str(props.get("date") or now.date().isoformat())[:10]
            if type == "log":
                proj = link_targets(props.get("project"))
                if not proj:
                    raise Problems([NoteError("missing_property", "log 노트에는 'project' 속성이 필요합니다.")])
                base = proj[0]
            else:
                base = title
            if not title.startswith(day):
                title = f"{day} {base}".strip()
            filled["title"] = title

        with self._write_lock():
            self.index.sync()
            errs = check_title(title, dated=spec.dated_name)
            existing = self.index.titles()
            clash = existing.get(title.lower())
            if clash:
                errs.append(NoteError(
                    "duplicate", f"같은 이름의 노트가 있습니다: {clash}",
                    fix="새로 만들지 말고 기존 노트를 갱신하세요 (append_section, set_properties).",
                    details={"path": clash},
                ))
            for a in props.get("aliases") or []:
                if str(a).lower() in existing:
                    errs.append(NoteError(
                        "duplicate_alias", f"별칭 '{a}'이 다른 노트에 이미 있습니다.",
                        details={"path": existing[str(a).lower()]},
                    ))
            # 프로젝트에 딸린 기록은 고객사를 프로젝트에서 복사한다
            proj = link_targets(props.get("project"))
            if proj and "customer" not in props and type in ("log", "meeting", "decision", "troubleshooting"):
                ppath = self.index.path_of(proj[0])
                if ppath:
                    pnote = Note.parse((self.root / ppath).read_text(encoding="utf-8"))
                    cust = pnote.properties.get("customer")
                    if cust:
                        props["customer"] = cust
                        filled["customer"] = cust

            ordered: dict[str, Any] = {"type": type}
            ordered.update(props)
            ordered.update({
                "status": "draft", "author": agent.name,
                "created": now.date().isoformat(), "updated": now.isoformat(timespec="seconds"),
            })
            secs = dict(sections or {})
            sec_list = [Section(n, secs.pop(n)) for n in spec.required_sections if n in secs]
            sec_list += [Section(n, c) for n, c in secs.items()]
            lead = lead.strip()
            embed = EMBEDS.get(type)
            if embed and embed not in lead:
                lead = (embed + "\n\n" + lead).strip()
                filled["lead"] = embed
            note = Note(ordered, lead, sec_list)
            try:
                self._validate(note)
            except Problems as p:
                errs.extend(p.items)
            if errs:
                raise Problems(errs)

            rel = f"{spec.folder}/{title}.md"
            rel, full = self._resolve(rel)
            self._writable(rel)
            if full.exists():
                raise NoteError("duplicate", f"파일이 이미 있습니다: {rel}")
            version = self._write(rel, full, note.render(), agent, f"create_note: {rel}")
            done = self._mark_inbox_done(props.get("source"), title)
            if done:
                filled["inbox_done"] = done
        return {"ok": True, "path": rel, "version": version, "filled_by_server": filled, "status": "draft"}

    def _mark_inbox_done(self, source: Any, made: str) -> list[str]:
        """source가 수집함 노트를 가리키면 그 수집함 노트를 처리됨(done)으로 바꾼다. 잠금 안에서 부른다."""
        out = []
        for t in link_targets(source):
            rel = self.index.path_of(t)
            if not rel or not rel.startswith(INBOX + "/"):
                continue
            _, full = self._resolve(rel)
            try:
                n = Note.parse(full.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            made_link = f"[[{made}]]"
            outs = n.properties.get("notes") or []
            if made_link not in outs:
                outs = [*outs, made_link]
            n.properties["notes"] = outs
            n.properties["status"] = "done"
            self._write(rel, full, n.render(), Agent("note-server", "full"), f"수집함 처리됨: {rel}")
            out.append(rel)
        return out

    def _load_for_edit(self, ref: str, base_hash: str, agent: Agent) -> tuple[str, Path, Note]:
        rel = self.locate(ref)
        self._writable(rel)
        _, full = self._resolve(rel)
        if not full.exists():
            raise NoteError("not_found", f"노트가 없습니다: {rel}")
        data = full.read_bytes()
        current = version_hash(data)
        if current != base_hash:
            raise NoteError(
                "conflict", "읽은 뒤에 노트가 바뀌었습니다.",
                fix="read_note로 다시 읽고 새 version으로 시도하세요.", details={"current_version": current},
            )
        note = _parse(data, rel)
        self._check_editable(note, agent)
        return rel, full, note

    def _save_edit(self, rel: str, full: Path, note: Note, agent: Agent, tool: str) -> dict[str, Any]:
        note.properties["updated"] = self._now().isoformat(timespec="seconds")
        self._validate(note)
        version = self._write(rel, full, note.render(), agent, f"{tool}: {rel}")
        return {"ok": True, "path": rel, "version": version}

    def append_section(self, agent: Agent, *, path: str, base_hash: str, section: str, content: str) -> dict[str, Any]:
        agent.require("draft")
        section = section.strip().removeprefix("##").strip()
        if not section or not content.strip():
            raise NoteError("bad_request", "섹션 이름과 내용이 필요합니다.")
        with self._write_lock():
            rel, full, note = self._load_for_edit(path, base_hash, agent)
            sec = note.section(section)
            if sec:
                sec.content = (sec.content.rstrip("\n") + "\n\n" + content.strip("\n")).strip("\n")
            else:
                note.sections.append(Section(section, content.strip("\n")))
            return self._save_edit(rel, full, note, agent, "append_section")

    def set_properties(self, agent: Agent, *, path: str, base_hash: str, properties: dict[str, Any]) -> dict[str, Any]:
        agent.require("draft")
        allowed = AGENT_PROPS | {"status"}
        bad = sorted(k for k in properties if k not in allowed)
        if bad:
            raise NoteError("reserved_property", f"바꿀 수 없는 속성입니다: {', '.join(bad)}")
        if "status" in properties and properties["status"] != "outdated":
            raise NoteError(
                "forbidden", "status는 'outdated'로만 바꿀 수 있습니다. verified 확정은 사람이 합니다.",
            )
        with self._write_lock():
            rel, full, note = self._load_for_edit(path, base_hash, agent)
            if properties.get("status") == "outdated" and not (
                properties.get("replaced_by") or note.properties.get("replaced_by")
            ):
                raise NoteError("missing_property", "outdated로 바꿀 때는 replaced_by에 대체 노트 링크를 넣으세요.")
            for k, v in properties.items():
                if v is None:
                    note.properties.pop(k, None)
                else:
                    note.properties[k] = v
            return self._save_edit(rel, full, note, agent, "set_properties")

    # --- 사람의 검토 (승인 화면) ---
    def drafts(self) -> list[dict]:
        """승인 대기 목록: status가 draft인 노트, 최근 수정순."""
        self.maybe_sync()
        out = []
        for m in self.index.list():
            if m["status"] != "draft":
                continue
            meta = self.index.get_meta(m["path"]) or {}
            out.append({**m, "updated": meta.get("updated") or "", "summary": meta.get("summary") or ""})
        return sorted(out, key=lambda x: x["updated"], reverse=True)

    def review(self, reviewer: str, *, path: str, base_hash: str, action: str, comment: str = "") -> dict[str, Any]:
        """사람이 초안을 승인(verified)하거나 의견을 남긴다. 에이전트 도구에는 열지 않는다."""
        who = Agent(reviewer, "full")
        with self._write_lock():
            rel = self.locate(path)
            self._writable(rel)
            _, full = self._resolve(rel)
            data = full.read_bytes()
            if version_hash(data) != base_hash:
                raise NoteError("conflict", "검토하는 사이 노트가 바뀌었습니다. 다시 열어 주세요.")
            note = _parse(data, rel)
            if note.properties.get("status") != "draft":
                raise NoteError("not_draft", "초안(draft)만 검토할 수 있습니다.")
            now = self._now().isoformat(timespec="seconds")
            if action == "approve":
                note.properties["status"] = "verified"
                msg = f"승인: {rel}"
            elif action == "comment":
                text = comment.strip()
                if not text:
                    raise NoteError("empty_comment", "의견을 적어 주세요.")
                line = f"- {now[:16].replace('T', ' ')} {reviewer}: {text}"
                sec = next((x for x in note.sections if x.name == "검토 의견"), None)
                if sec:
                    sec.content = (sec.content.rstrip() + "\n" + line).strip()
                else:
                    note.sections.append(Section("검토 의견", line))
                msg = f"검토 의견: {rel}"
            else:
                raise NoteError("bad_action", "approve 또는 comment만 됩니다.")
            note.properties["updated"] = now
            version = self._write(rel, full, note.render(), who, msg)
        return {"ok": True, "path": rel, "version": version, "status": note.properties["status"]}

