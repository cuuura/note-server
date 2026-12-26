"""린터 한 번 실행.

1. 정규화: 마지막 수정 후 조용한 시간이 지난 노트만, 바뀌는 게 있을 때만 쓴다.
2. 자동 링크: 기본은 보고 전용(report). apply일 때만 본문을 고친다. verified 노트는 보고만 한다.
3. 점검 보고: 볼트의 .note-server/lint.json 에 쓴다(git·WebDAV·색인 밖). 웹 화면 /notes/lint 가 읽는다.
   예전 보고 노트(90-meta/린터 보고.md)가 남아 있으면 지운다.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.checks import rule_label
from ..core.index import SKIP_DIRS
from ..core.note import Note, body_links, close_tables, link_targets, version_hash
from ..core.schema import AREAS, CONCEPTS, HUBS, INBOX, META, PRIVATE
from ..core.vault import Vault
from .autolink import Term, link_first
from .bases import ensure_bases

AUTHOR = "linter"
OLD_REPORT_PATH = f"{META}/린터 보고.md"
REPORT_FILE = ".note-server/lint.json"
EXCLUDE_PATH = f"{META}/자동 링크 제외어.md"

PROP_ORDER = (
    "type", "aliases", "tags", "hubs", "applies_to", "related", "follows", "project", "customer",
    "state", "period", "date", "end", "due", "owner", "remind", "source", "credentials", "replaced_by",
    "status", "author", "created", "updated", "created_by", "updated_by",
)
LIST_PROPS = ("aliases", "tags", "hubs", "applies_to", "related", "follows")
SKIP_FOLDERS = {INBOX, PRIVATE, META}
CONCEPT_TYPES = {"concept", "entity", "person"}


@dataclass
class LintOptions:
    quiet_minutes: float = 10
    autolink: str = "report"  # report | apply
    hub_max: int = 40
    common_min: int = 30
    common_hubs: int = 3
    ghost_min: int = 3


@dataclass
class Doc:
    rel: str
    title: str
    text: str
    note: Note | None
    mtime: float
    error: str | None = None

    @property
    def folder(self) -> str:
        return self.rel.split("/", 1)[0]

    @property
    def props(self) -> dict[str, Any]:
        return self.note.properties if self.note else {}

    def prop_links(self) -> list[str]:
        out = []
        for k, v in self.props.items():
            if k in ("area", "parent"):
                continue  # 영역은 분류라 연결(외딴 노트 판단)로 치지 않는다
            out.extend(link_targets(v))
        return out

    def links(self) -> list[str]:
        return self.prop_links() + (body_links(self.note.body) if self.note else [])


@dataclass
class LintResult:
    normalized: list[str] = field(default_factory=list)
    linked: dict[str, list[str]] = field(default_factory=dict)  # 경로 -> 링크한(또는 할) 개념
    report: dict[str, Any] = field(default_factory=dict)
    report_written: bool = False


def normalize(note: Note) -> Note:
    props = dict(note.properties)
    for k in LIST_PROPS:
        if k in props and props[k] is not None and not isinstance(props[k], list):
            props[k] = [props[k]]
    ordered = {k: props.pop(k) for k in PROP_ORDER if k in props}
    ordered.update(props)
    lead = "\n".join(line.rstrip() for line in note.lead.splitlines())
    lead = close_tables(re.sub(r"\n{3,}", "\n\n", lead))
    for s in note.sections:
        s.content = close_tables(re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in s.content.splitlines())))
    return Note(ordered, lead, note.sections)


def _load(vault: Vault) -> list[Doc]:
    docs = []
    for root, dirs, files in os.walk(vault.root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if not f.endswith(".md") or f.startswith(".tmp-"):
                continue
            p = Path(root) / f
            rel = p.relative_to(vault.root).as_posix()
            if rel.split("/", 1)[0] == PRIVATE:
                docs.append(Doc(rel, p.stem, "", None, p.stat().st_mtime))
                continue
            text = p.read_text(encoding="utf-8")
            try:
                note, err = Note.parse(text), None
            except Exception as e:  # noqa: BLE001  프론트매터가 깨진 파일은 보고만 한다
                note, err = None, str(e).splitlines()[0][:120]
            docs.append(Doc(rel, p.stem, text, note, p.stat().st_mtime, err))
    return sorted(docs, key=lambda d: d.rel)


def _terms(docs: list[Doc], exclude: set[str], too_common: set[str]) -> list[Term]:
    terms = []
    for d in docs:
        if d.folder != CONCEPTS or not d.note or d.props.get("type") not in CONCEPT_TYPES:
            continue
        if d.title.lower() in too_common:
            continue
        names = [d.title] + [str(a) for a in d.props.get("aliases") or []]
        for n in names:
            if len(n) >= 2 and n.lower() not in exclude:
                terms.append(Term(n, d.title))
    return terms


def _read_exclude(vault: Vault) -> set[str]:
    p = vault.root / EXCLUDE_PATH
    if not p.exists():
        return set()
    out = set()
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(("- ", "* ")):
            out.add(line[2:].strip().lower())
    return out


def _split(text: str) -> tuple[str, str]:
    """렌더된 노트를 (프론트매터 부분, 본문)으로."""
    end = text.find("\n---\n", 4)
    return text[: end + 5], text[end + 5:]


def run(vault: Vault, opts: LintOptions | None = None, *, now: float | None = None) -> LintResult:
    opts = opts or LintOptions()
    now = now if now is not None else time.time()
    res = LintResult()
    ensure_bases(vault, AUTHOR)
    vault.ensure_areas()  # 영역을 처음 쓰는 볼트를 한 번 정리한다(이미 했으면 아무것도 안 함)
    docs = _load(vault)

    # --- 그래프 계산 (정규화 전 상태 기준) ---
    names: dict[str, Doc] = {}
    for d in docs:
        names.setdefault(d.title.lower(), d)
        for a in d.props.get("aliases") or []:
            names.setdefault(str(a).lower(), d)
    incoming: dict[str, set[str]] = defaultdict(set)  # 대상 경로 -> 가리키는 경로
    ghosts: dict[str, set[str]] = defaultdict(set)  # 없는 이름 -> 가리키는 경로
    for d in docs:
        for t in d.links():
            tgt = names.get(t.lower())
            if tgt is None:
                ghosts[t].add(d.rel)
            elif tgt.rel != d.rel:
                incoming[tgt.rel].add(d.rel)

    hub_count: dict[str, int] = defaultdict(int)
    for d in docs:
        for h in link_targets(d.props.get("hubs")):
            hub_count[h] += 1

    too_common: dict[str, dict] = {}
    by_rel = {d.rel: d for d in docs}
    for d in docs:
        if d.folder != CONCEPTS:
            continue
        refs = incoming.get(d.rel, set())
        if len(refs) < opts.common_min:
            continue
        hubs = {h for r in refs for h in link_targets(by_rel[r].props.get("hubs"))}
        if len(hubs) >= opts.common_hubs:
            too_common[d.title] = {"backlinks": len(refs), "hubs": len(hubs)}

    exclude = _read_exclude(vault)
    terms = _terms(docs, exclude, {t.lower() for t in too_common})

    # --- 정규화와 자동 링크 ---
    quiet = opts.quiet_minutes * 60
    for d in docs:
        if not d.note or d.folder in SKIP_FOLDERS or not d.props.get("type"):
            continue
        new = normalize(d.note)
        text = new.render()
        skip = {t.lower() for t in d.links()} | {d.title.lower()}
        fm, body = _split(text)
        linked_body, changes = link_first(body, terms, skip)
        if changes:
            res.linked[d.rel] = [c.target for c in changes]
        settled = now - d.mtime >= quiet
        if not settled:
            continue
        apply_links = opts.autolink == "apply" and d.props.get("status") != "verified" and changes
        final = fm + linked_body if apply_links else text
        if final != d.text:
            msg = "lint: 링크 추가" if apply_links and fm + body == d.text else "lint: 형식 정리"
            if vault.system_write(d.rel, final, AUTHOR, f"{msg}: {d.rel}", expect=version_hash(d.text.encode())):
                res.normalized.append(d.rel)

    # --- 점검 ---
    # 저장 때와 같은 검사(vault.problems): 공간 설정에서 무시한 규칙, 받기로 한 민감 정보는 빠진다.
    # 항목마다 어떤 규칙인지(code·rule)와 고치는 법(fix)을 남겨 화면에 보인다.
    vault.index.sync()  # 가리키는 노트가 있는지는 색인으로 본다
    violations = {}
    for d in docs:
        if d.folder in SKIP_FOLDERS or not d.note or not d.props.get("type"):
            continue
        errs = vault.problems(d.note)
        if errs:
            seen, items = set(), []
            for e in errs:
                if (e.code, e.message) in seen:
                    continue
                seen.add((e.code, e.message))
                items.append({"code": e.code, "rule": rule_label(e.code), "message": e.message,
                              **({"fix": e.fix} if e.fix else {})})
            violations[d.rel] = items

    # 민감 정보: 저장 때 막지 않는 설정(기본)이면 위반 대신 경고로 따로 보인다. 값은 남기지 않고 종류·개수만.
    sensitive = {}
    if not vault.reject_sensitive:
        for d in docs:
            if d.folder in {PRIVATE, META} or not d.note:
                continue
            kinds = vault.sensitive_kinds(d.text)
            if kinds:
                sensitive[d.rel] = kinds

    orphans = [
        d.rel for d in docs
        if d.note and d.folder not in SKIP_FOLDERS | {HUBS, AREAS}
        and not d.links() and not incoming.get(d.rel)
    ]
    dup_groups: dict[str, list[str]] = defaultdict(list)
    for d in docs:
        if d.folder in {PRIVATE}:
            continue
        dup_groups[re.sub(r"[\W_]+", "", d.title.lower())].append(d.rel)
    duplicates = [sorted(v) for v in dup_groups.values() if len(v) > 1]
    for d in docs:
        for a in d.props.get("aliases") or []:
            other = next((x for x in docs if x.title.lower() == str(a).lower() and x.rel != d.rel), None)
            if other:
                duplicates.append(sorted([d.rel, other.rel]))

    seen_pairs, uniq = set(), []
    for g in duplicates:
        if tuple(g) not in seen_pairs:
            seen_pairs.add(tuple(g))
            uniq.append(g)
    duplicates = uniq

    res.report = {
        "broken_frontmatter": {d.rel: d.error for d in docs if d.error},
        "violations": violations,
        "sensitive": sensitive,
        "ghost_candidates": {k: sorted(v) for k, v in ghosts.items() if len(v) >= opts.ghost_min},
        "ghosts": {k: len(v) for k, v in ghosts.items()},
        "orphans": orphans,
        "duplicates": duplicates,
        "big_hubs": {h: n for h, n in hub_count.items() if n > opts.hub_max},
        "too_common": too_common,
        "autolink": {"mode": opts.autolink, "candidates": res.linked},
    }
    res.report_written = _write_report(vault, res.report, now)
    vault.system_remove(OLD_REPORT_PATH, AUTHOR, "lint: 보고 노트 지움(웹 화면으로 옮김)")
    return res


def _write_report(vault: Vault, report: dict, now: float) -> bool:
    """보고를 JSON으로 쓴다. 점검 시각은 매번 바뀌고, 내용이 바뀌었으면 True."""
    p = vault.root / REPORT_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    gi = p.parent / ".gitignore"
    if not gi.exists():
        gi.write_text("*\n", encoding="utf-8")
    old = load_report(vault)
    changed = old is None or old.get("report") != report
    changed_at = now if changed or not old else old.get("changed_at", now)
    data = {"checked_at": now, "changed_at": changed_at, "report": report}
    tmp = p.with_name(f".tmp-{os.getpid()}-{p.name}")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
    return changed


def load_report(vault: Vault) -> dict | None:
    """린터가 마지막으로 쓴 보고. 아직 없거나 읽을 수 없으면 None."""
    try:
        data = json.loads((vault.root / REPORT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("report"), dict) else None
