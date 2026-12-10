"""린터 한 번 실행.

1. 정규화: 마지막 수정 후 조용한 시간이 지난 노트만, 바뀌는 게 있을 때만 쓴다.
2. 자동 링크: 기본은 보고 전용(report). apply일 때만 본문을 고친다. verified 노트는 보고만 한다.
3. 점검 보고: 90-meta/린터 보고.md 에 쓴다. 내용이 같으면 다시 쓰지 않는다.
"""

from __future__ import annotations

import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from ..core.checks import check_note
from ..core.index import SKIP_DIRS
from ..core.note import Note, body_links, link_targets, version_hash
from ..core.schema import CONCEPTS, HUBS, INBOX, META, PRIVATE
from ..core.vault import Vault
from .autolink import Term, link_first
from .bases import ensure_bases

AUTHOR = "linter"
REPORT_PATH = f"{META}/린터 보고.md"
EXCLUDE_PATH = f"{META}/자동 링크 제외어.md"

PROP_ORDER = (
    "type", "aliases", "tags", "hubs", "applies_to", "related", "project", "customer",
    "state", "period", "date", "end", "due", "owner", "remind", "source", "credentials", "replaced_by",
    "status", "author", "created", "updated",
)
LIST_PROPS = ("aliases", "tags", "hubs", "applies_to", "related")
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
        for v in self.props.values():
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
    lead = re.sub(r"\n{3,}", "\n\n", lead)
    for s in note.sections:
        s.content = re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in s.content.splitlines()))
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
    def folder_titles(folder: str) -> set[str]:
        return {x.title.lower() for x in docs if x.folder == folder}

    violations = {}
    for d in docs:
        if d.folder in SKIP_FOLDERS or not d.note or not d.props.get("type"):
            continue
        errs = check_note(d.note, folder_titles=folder_titles, mask_allow=vault.mask_allow)
        if errs:
            violations[d.rel] = sorted({e.code for e in errs})

    orphans = [
        d.rel for d in docs
        if d.note and d.folder not in SKIP_FOLDERS | {HUBS}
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
        "ghost_candidates": {k: sorted(v) for k, v in ghosts.items() if len(v) >= opts.ghost_min},
        "ghosts": {k: len(v) for k, v in ghosts.items()},
        "orphans": orphans,
        "duplicates": duplicates,
        "big_hubs": {h: n for h, n in hub_count.items() if n > opts.hub_max},
        "too_common": too_common,
        "autolink": {"mode": opts.autolink, "candidates": res.linked},
    }
    res.report_written = _write_report(vault, res.report)
    return res


def _md(report: dict) -> str:
    def plain(rel: str) -> str:
        return PurePosixPath(rel).stem

    out = []
    sec = report
    out.append("## 깨진 프론트매터")
    out += [f"- {plain(r)} ({r}): {e}" for r, e in sec["broken_frontmatter"].items()] or ["- 없음"]
    out.append("\n## 규칙 위반")
    out += [f"- [[{plain(r)}]]: {', '.join(c)}" for r, c in sec["violations"].items()] or ["- 없음"]
    out.append("\n## 만들 후보 (3곳 이상에서 가리키는 없는 노트)")
    out += [f"- {k}: {len(v)}곳" for k, v in sec["ghost_candidates"].items()] or ["- 없음"]
    out.append("\n## 고아 노트")
    out += [f"- [[{plain(r)}]]" for r in sec["orphans"]] or ["- 없음"]
    out.append("\n## 중복 의심")
    out += [f"- {' / '.join(plain(r) for r in g)}" for g in sec["duplicates"]] or ["- 없음"]
    out.append("\n## 분할 후보 허브")
    out += [f"- [[{h}]]: {n}개" for h, n in sec["big_hubs"].items()] or ["- 없음"]
    out.append("\n## 너무 흔한 개념 (자동 링크에서 빠짐, 버전별 노트로 나누기 검토)")
    out += [f"- [[{t}]]: 백링크 {v['backlinks']}, 허브 {v['hubs']}" for t, v in sec["too_common"].items()] or ["- 없음"]
    al = sec["autolink"]
    out.append(f"\n## 자동 링크 ({'적용' if al['mode'] == 'apply' else '보고 전용'})")
    out += [f"- {plain(r)}: {', '.join(t)}" for r, t in al["candidates"].items()] or ["- 없음"]
    return "\n".join(out) + "\n"


def _write_report(vault: Vault, report: dict) -> bool:
    body = _md(report)
    p = vault.root / REPORT_PATH
    if p.exists():
        old = p.read_text(encoding="utf-8")
        if old.split("\n", 4)[-1] == body:
            return False
    stamp = time.strftime("%Y-%m-%d %H:%M")
    text = f"# 린터 보고\n\n{stamp} 기준. 린터가 매번 새로 쓴다.\n\n{body}"
    return vault.system_write(REPORT_PATH, text, AUTHOR, "lint: 보고 갱신", expect=None)
