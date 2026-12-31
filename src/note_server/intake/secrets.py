"""비밀값 흐름: 새 값 분류·기록, 링크 다시 맞추기, 로컬 AI 재검사, 예전 노트 되살리기.

- 수집할 때: 가린 자리 중 사전에 없던 값은 로컬 AI가 고른 비밀 노트에 바로 적는다(없으면 만든다).
  AI가 응답하지 않으면 '미분류'에 적는다. 자리표시자와 원래 값의 대응은 원본 폴더에만 남긴다.
- 재검사(PC가 켜져 있을 때 주기적으로): 사전 값 중 비밀이 아닌 것을 빼고(제외 목록), 미분류를 맞는 노트로 옮긴 뒤
  볼트의 링크를 다시 맞춘다. 뺀 값은 노트에서 원래 글자로 되살아난다.
- 한 번만: 예전 규칙으로 가린 서버명·경로(<HOST-n>, <PATH-n>)를 원본과 맞대어 되살리고,
  예전 자리표시자도 비밀 노트 링크로 바꾼다.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

import yaml

from ..core.note import close_fences, link_targets, version_hash
from ..core.schema import CUSTOMERS, INBOX, META, PRIVATE
from ..core.space_profile import FilterPolicy, SpaceProfile
from ..core.textfile import read_text
from ..core.vault import SHARES, Vault
from ..masking import ground
from ..masking.detect import detect, prose_value
from ..masking.llm import UNSURE, CheckFailed, LocalChecker
from ..masking.mask import DICT_KINDS, KIND_KO, LABEL_KIND, RESTORE_KINDS, TOKEN, Masker, align, legend, nested, norm, unnest, value_hash
from ..masking.owner import Owners, Placer
from ..masking.private import KIND_LABEL, UNSORTED, PrivateStore

AUTHOR = "note-intake"
LEGEND = "가린 값"
MIGRATION_MARK = ".secret-migration-v2"
_FENCE = re.compile(r"^(~{3,}|`{3,})[^\n]*\n(.*?)\n\1[ \t]*$", re.DOTALL | re.MULTILINE)
_ORDER = re.compile(r"^## 지시\n\n(.*?)(?=\n## |\Z)", re.DOTALL | re.MULTILINE)
_LEGEND_SECTION = re.compile(r"\n*## " + LEGEND + r"\n.*?(?=\n## |\Z)", re.DOTALL)

Mapping = dict[str, "tuple[str, str] | None"]


def _split(text: str) -> tuple[str, dict, str]:
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end > 0:
            fm = text[4:end]
            try:
                props = yaml.safe_load(fm) or {}
            except yaml.YAMLError:
                props = {}
            return fm, props if isinstance(props, dict) else {}, text[end + 4:].lstrip("\n")
    return "", {}, text


_LINK_NAME = re.compile(r"\[\[([^\[\]|#^\n\\]+)(?=[\]|#^\\])")
_CREDENTIALS = re.compile(r"^(credentials:[ \t]*)(['\"]?)([^'\"\[\]\n]+?)\2[ \t]*$", re.MULTILINE)


def relink_names(text: str, moved: dict[str, str]) -> str:
    """[[옛 이름]] 링크의 이름만 바꾼다(moved: 소문자 옛 이름 -> 새 이름).
    화면이 여는 꼴은 모두 본다: 별칭·제목 붙은 링크, 표 안의 `\\|`, 80-private/ 경로, .md, 대소문자 차이.
    credentials 속성은 대괄호 없이 이름만 적혀 있기도 하다."""
    def key(name: str) -> str:
        return name.strip().rsplit("/", 1)[-1].removesuffix(".md").strip().lower()

    def link(m: re.Match) -> str:
        new = moved.get(key(m.group(1)))
        return f"[[{new}" if new else m.group(0)

    def cred(m: re.Match) -> str:
        new = moved.get(key(m.group(3)))
        return m.group(1) + "'" + new.replace("'", "''") + "'" if new else m.group(0)

    text = _LINK_NAME.sub(link, text)
    if text.startswith("---\n") and (end := text.find("\n---", 4)) > 0:
        text = _CREDENTIALS.sub(cred, text[:end]) + text[end:]
    return text


def _dump(props: dict) -> str:
    return yaml.safe_dump(props, allow_unicode=True, sort_keys=False, width=1000).strip()


def _atomic_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class SecretFlow:
    def __init__(self, store: PrivateStore, vault: Vault, raw_root: Path, checker: LocalChecker | None,
                 allow: frozenset[str], tz, profile: SpaceProfile | None = None):
        self.store = store
        self.vault = vault
        self.raw = raw_root
        self.checker = checker
        self.base_allow = allow
        self.tz = tz
        self.profile = profile
        self.swept = None  # SecretSweep이 채운다
        self._graded: set[tuple[str, str]] = set()  # regrade가 본 (비밀 노트, 값)

    def policy(self) -> FilterPolicy:
        """공간 설정의 필터 정책(매번 파일에서 읽어 관리 화면의 변경이 바로 반영된다)."""
        return self.profile.load().filter if self.profile else FilterPolicy()

    def _when(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d %H:%M")

    def masker(self) -> Masker:
        pol = self.policy()
        return Masker(self.store.secrets(), frozenset(self.base_allow) | pol.allow, frozenset(self.store.excluded()),
                      off_kinds=pol.off_kinds)

    def find(self, masker: Masker, text: str) -> str:
        """로컬 AI가 규칙이 놓친 값을 더 가린다(공간 설정이 AI 검사를 끄면 그대로). CheckFailed는 부른 쪽이 처리."""
        pol = self.policy()
        if not self.checker or not pol.ai_find:
            return text
        found = self.checker.find(text, frozenset(self.base_allow) | pol.allow, off=pol.off_kinds, extra=pol.ai_extra)
        keep: dict[str, str] = {}
        for v, k in found.items():
            got = None if masker._skip(v) or masker._off(k, v) else self.vet(text, v, k)
            if not got:
                continue
            keep[got["value"]] = got["kind"] if got["sure"] else UNSURE
            if got["sure"]:
                masker.asks.pop(norm(got["value"]), None)
            elif norm(v) not in {norm(x) for _, x in masker.mapping.values()}:
                masker.asks[norm(v)] = got
        return masker.add(text, keep)

    # --- 로컬 AI의 답 확인 ---
    def vet(self, text: str, value: str, kind: str) -> dict | None:
        """로컬 AI가 찾은 값을 옆 글자로 확인한다. 근거가 없으면 그 값만 한 번 더 묻는다. None이면 비밀값이 아니다.
        {value, kind, sure, label, line}. sure가 아니면 사람이 정한다."""
        value = ground.trim(value, kind)
        out = {"value": value, "kind": kind, "sure": True, "label": "", "line": ground.snippet(text, value)}
        got, why = ground.judge(text, value, kind)
        if got == "drop":
            return None
        if got == "ok":
            return {**out, "kind": why}
        return self.ask_again(text, out)

    def ask_again(self, text: str, out: dict) -> dict | None:
        value = out["value"]
        ans = self.checker.identify(ground.around(text, value), value)
        kind = ans["kind"] if ans["kind"] in (*DICT_KINDS, "none") else UNSURE
        label = ans["label"]
        if norm(value) in label.lower() or detect(label):
            label = ""
        if kind != UNSURE and ground.proven(text, value, ans["evidence"]):
            if kind != "none":
                return {**out, "kind": kind, "sure": True, "label": ground.fit_label(label, kind)}
            if ground.numeric(value):  # 글자가 섞인 값은 비밀번호일 수 있어 AI 말만으로 풀지 않는다
                return None
        guess = kind if kind != "none" else UNSURE
        return {**out, "kind": guess, "sure": False, "label": ground.fit_label(label, guess)}

    def file_asks(self, asks: list[tuple[str, dict]], context: str, source: str, project: str = "") -> int:
        """사람이 정할 값을 '확인 필요'에 넣는다. asks: (자리표시자, vet의 답). 비밀 노트와 이름은 로컬 AI의 짐작을 채워 둔다."""
        have = {norm(r["value"]) for r in self.store.asks()}
        asks = [(ph, a) for ph, a in asks if norm(a["value"]) not in have]
        if not asks:
            return 0
        guess: dict[str, tuple[str, str]] = {}
        if self.checker:
            try:
                guess = self.classify(context, [(ph, a["kind"]) for ph, a in asks], project)
            except CheckFailed:
                pass
        rows = []
        for ph, a in asks:
            note, label = guess.get(ph, ("", ""))
            note = self.store.safe_title(note) if note else ""
            if not note or norm(a["value"]) in note.lower():
                note = ""
            if norm(a["value"]) in label.lower() or detect(label):
                label = ""
            rows.append({"value": a["value"], "kind": a["kind"], "label": a["label"] or label, "note": note, "line": a["line"],
                         "source": source})
        return self.store.ask(rows)

    def origin(self, value: str, src: str, inbox: dict[str, str] | None = None) -> str:
        """이 값이 처음 나온 글(가리기 전). 수집물은 원본에서, 그 밖의 노트는 가린 기록에서 찾는다. 없으면 빈 글."""
        if inbox is None:
            inbox = {Path(rel).stem: str(props["raw"]) for rel, _, props in self._inbox_notes()}
        n = norm(value)
        for t in self.raw_texts(inbox[src]) if src in inbox else ():
            if n in norm(t):
                return t
        return self.swept.origin(value) if self.swept else ""

    def regrade(self) -> int:
        """이미 비밀 노트에 적힌 값도 지금 기준으로 한 번 본다. 포트 번호 등은 빼고, 근거가 없으면 '확인 필요'에 올린다.
        사람이 확인한(잠긴) 값과 원래 글을 찾지 못한 값은 건드리지 않는다. 뺀 수."""
        locked, when, n = self.store.locked(), self._when(), 0
        todo = [*self.store.recorded(), *((s, self.store.source_of(s.value) or "") for s in self.store.unsorted())]
        todo = [(s, src) for s, src in todo if s.kind in ("account", "id", "password", UNSURE)
                and value_hash(s.value) not in locked and (s.note, norm(s.value)) not in self._graded
                and (ground.numeric(s.value) or s.kind in ("id", UNSURE))]
        if not todo:
            return 0
        inbox = {Path(rel).stem: str(props["raw"]) for rel, _, props in self._inbox_notes()}
        rows = []
        for s, src in todo:
            text = self.origin(s.value, src, inbox)
            if not text:
                continue
            self._graded.add((s.note, norm(s.value)))
            rules = Masker([], self.base_allow)
            rules.mask(text)
            if any(norm(v) == norm(s.value) for _, v in rules.mapping.values()):
                continue  # 규칙이 자리를 보고 찾은 값
            got, why = ground.judge(text, s.value, s.kind)
            if got == "drop":
                n += self.store.exclude(s.value, why, when)
            elif got == "ask":
                rows.append({"value": s.value, "kind": s.kind, "home": s.note, "note": s.note, "source": src, "tried": False,
                             "label": ground.fit_label(self.store.label_of(s.value), s.kind), "line": ground.snippet(text, s.value)})
        self.store.ask(rows)
        return n

    def retry_asks(self) -> int:
        """regrade가 올린 값을 로컬 AI에게 한 번 다시 묻는다. 근거가 맞으면 사람에게 묻지 않고 정한다. 뺀 수."""
        n = 0
        for r in self.store.asks():
            if r["tried"]:
                continue
            text = self.origin(r["value"], r["source"])
            got = self.ask_again(text, {"value": r["value"], "kind": r["kind"], "sure": False, "label": "", "line": r["line"]}) if text else r
            if got is None:
                n += self.store.exclude(r["value"], "로컬 AI: 비밀이 아닌 숫자", self._when())
            elif got.get("sure"):
                self.store.settle_ask(AUTHOR, r["id"], got["kind"], got["label"], r["home"], human=False)
            else:
                self.store.ask_update(r["id"], tried=True, kind=got["kind"], label=got["label"] or r["label"])
        return n

    # --- 어느 고객사 값인가 ---
    def owners(self) -> Owners:
        """고객사 노트의 제목과 별칭."""
        d = self.vault.root / CUSTOMERS
        known = []
        for p in sorted(d.rglob("*.md")) if d.exists() else []:
            if p.name.startswith("."):
                continue
            al = _split(p.read_text(encoding="utf-8"))[1].get("aliases") or []
            known.append((p.stem, [str(a) for a in (al if isinstance(al, list) else [al]) if a]))
        return Owners(known)

    @staticmethod
    def _plain(body: str) -> str:
        """이미 붙은 비밀 노트 링크의 이름이 고객사 판단에 섞이지 않게 맨 자리표시자로 되돌린다."""
        return TOKEN.sub(lambda m: f"<{m.group(2) or m.group(3)}>", _LEGEND_SECTION.sub("", body))

    def classify(self, context: str, items: list[tuple[str, str]], project: str = "") -> dict[str, tuple[str, str]]:
        """로컬 AI 분류 + 고객사 확인. 글에 나오지 않는 고객사의 비밀 노트는 쓰지 않는다."""
        text = self._plain(context)
        owners = self.owners()
        if project and not owners.names(text):  # 글에 고객사가 없으면 고른 프로젝트 이름으로 안다
            text = f"프로젝트: {project}\n{text}"
        out, kinds = {}, dict(items)
        for ph, (note, label) in self.checker.classify(text, items, self.store.notes(), owners.names(text)).items():
            fixed = owners.check(note, text, ph)
            if fixed and not self.store.exists(fixed):
                fixed = ground.fit_note(fixed, kinds.get(ph, ""))
            label = ground.fit_label(label, kinds.get(ph, ""))
            if fixed:
                out[ph] = (fixed, owners.check(label, text, ph) or "")
        return out

    def placer(self, text: str, hint: str, where: dict[str, list[str]]) -> Placer:
        return Placer(self.owners(), text, hint, list(dict.fromkeys(n for ns in where.values() for n in ns)))

    def share(self, text: str, mapping: Mapping, source: str, hint: str = "",
              skip: set[str] | None = None) -> int:
        """이미 다른 고객사 비밀 노트에 있는 값이 이 글에서는 또 다른 고객사의 값이면, 그 고객사 비밀 노트에도 적는다.
        text는 자리표시자로 가린 글. 새로 적은 수."""
        where = self.store.homes()
        placer, entries = None, {}
        for m in TOKEN.finditer(text):
            kind, value = mapping.get(m.group(2) or m.group(3)) or ("", "")
            mine = where.get(norm(value)) if kind and kind != "logic" else None
            if not mine:
                continue
            placer = placer or self.placer(text, hint, where)
            _, other = placer.place(mine, m.start())
            note = self.store.twin(placer, mine[0], other) if other else ""
            if note and note not in mine and not (skip and value_hash(value) in skip):
                entries[(note, norm(value))] = (note, kind, value, KIND_LABEL[kind])
        self.store.add(list(entries.values()), source, self._when())
        return len(entries)

    def share_inbox(self) -> int:
        """수집함 전체에서 share. 사람이 옮기거나 확인한 값은 건드리지 않는다."""
        locked, n = self.store.locked(), 0
        for rel, text, props in self._inbox_notes():
            mp = self.load_mapping(str(props["raw"]))
            if mp:
                # 두 번 가렸던 글은 처음 넣을 때 이 확인을 거치지 못했다. 다른 고객사 노트에서 잠근 값이라도 본다
                skip = None if nested(mp) else locked
                n += self.share(_LEGEND_SECTION.sub("", _split(text)[2]), mp, f"[[{Path(rel).stem}]]", self.hint_of(props), skip)
        return n

    def take_shares(self) -> int:
        """창구가 노트를 저장하며 남긴 부탁(SHARES)대로 값을 그 고객사 비밀 노트에도 적는다."""
        p = self.vault.root / META / SHARES
        if not p.exists() or not p.stat().st_size:
            return 0
        with open(p, "r+", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            asked = [json.loads(ln) for ln in fh if ln.strip()]
            known = {(value_hash(s.value), s.note): s for s in reversed(self.store.secrets()) if s.kind != "logic"}
            for r in asked:
                s = known.get((r["hash"], r["from"]))
                note = self.store.safe_title(r["to"])
                if s and note and (r["hash"], note) not in known:
                    self.store.add([(note, s.kind, s.value, KIND_LABEL[s.kind])], f"[[{r['by']}]]", self._when())
            fh.truncate(0)
        return len(asked)

    @staticmethod
    def hint_of(props: dict, title: str = "") -> str:
        return " ".join([*link_targets(props.get("customer")), *link_targets(props.get("project")), title])

    # --- 새 값 기록 ---
    def resolve(self, new: dict[str, tuple[str, str]], context: str, source: str, use_ai: bool,
                project: str = "", clear: set[str] | frozenset[str] = frozenset()) -> tuple[dict[str, str], bool]:
        """사전에 없던 값(자리표시자 -> (종류, 값))을 비밀 노트에 적고 자리표시자 -> 노트 이름을 돌려준다.
        clear: 표의 ID·PW 칸이나 접속 명령처럼 자리가 분명한 값. 재검사는 값만 보고 판단하므로 이런 값은 묻지 않는다.
        두 번째 값은 AI가 응답하지 않았는지."""
        if sure := [v for _, v in new.values() if v in clear]:
            self.store.mark_reviewed(sure)  # 사전에 적기 전에 표시해야 그사이 재검사가 끼지 않는다
        notes: dict[str, str] = {}
        todo: dict[str, tuple[str, str]] = {}
        for ph, (kind, value) in new.items():
            found = self.store.find(value)
            if found:
                notes[ph] = found
            else:
                todo[ph] = (kind, value)
        if not todo:
            return notes, False
        picked: dict[str, tuple[str, str]] = {}
        failed = False
        if use_ai and self.checker:
            try:
                picked = self.classify(context, [(ph, k) for ph, (k, _) in todo.items()], project)
            except CheckFailed:
                failed = True
        entries = []
        for ph, (kind, value) in todo.items():
            note, label = picked.get(ph, ("", ""))
            note = self.store.safe_title(note) if note else None
            if label and (detect(label) or norm(value) in label.lower()):
                label = ""
            notes[ph] = note or UNSORTED
            entries.append((notes[ph], kind, value, label))
        self.store.add(entries, source, self._when())
        return notes, failed

    # --- 대응표 ---
    def mapping_path(self, raw: str) -> Path | None:
        if raw.startswith("import/"):
            parts = raw.split("/", 2)
            if len(parts) < 3 or ".." in raw:
                return None
            return self.raw / "import" / parts[1] / "mask" / (parts[2] + ".json")
        if re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]+", raw):
            return self.raw / raw[:4] / raw[4:6] / raw / ".mask.json"
        return None

    def save_mapping(self, raw: str, mapping: Mapping) -> None:
        p = self.mapping_path(raw)
        if p:
            _atomic_json(p, {ph: list(kv) if kv else None for ph, kv in mapping.items()})

    def load_mapping(self, raw: str) -> Mapping | None:
        p = self.mapping_path(raw)
        if not p or not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return {ph: tuple(kv) if kv else None for ph, kv in data.items()}

    def raw_texts(self, raw: str) -> list[str]:
        if raw.startswith("import/"):
            parts = raw.split("/", 2)
            files = [self.raw / "import" / parts[1] / "files" / parts[2]] if len(parts) == 3 else []
        else:
            d = self.raw / raw[:4] / raw[4:6] / raw
            files = [p for p in sorted(d.iterdir()) if not p.name.startswith(".")] if d.is_dir() else []
        out = []
        for p in files:
            if p.is_file() and p.stat().st_size <= 5 * 1024 * 1024:
                t = read_text(p.read_bytes())
                if t is not None:
                    out.append(t)
        return out

    # --- 링크 다시 맞추기 ---
    def relink(self, text: str, mapping: Mapping, link: bool = True, hint: str = "") -> str:
        excluded = self.store.excluded()
        where = self.store.homes()
        placer: Placer | None = None

        def sub(m: re.Match) -> str:
            nonlocal placer
            ph = m.group(2) or m.group(3)
            kv = mapping.get(ph)
            if not kv:
                return m.group(0)
            kind, value = kv
            if "\n" not in value and (
                    (kind in RESTORE_KINDS and not detect(value)) or (kind != "logic" and norm(value) in excluded)):
                return value
            if kind == "logic":
                note = value
            else:
                mine = where.get(norm(value), [])
                note = mine[0] if len(mine) == 1 else ""
                if len(mine) > 1 and link:  # 고객사마다 같은 값을 쓴다: 이 자리의 고객사 노트로
                    placer = placer or self.placer(text, hint, where)
                    note = placer.place(mine, m.start())[0]
                    if not note and m.group(1) and m.group(1) not in mine:
                        return f"<{ph}>"  # 어느 쪽인지 모르면 잇지 않고 가리기만 한다
            if not note or not link:
                return m.group(0)
            return f"[[{note}|<{ph}>]]"

        return TOKEN.sub(sub, text)

    def render(self, text: str, mapping: Mapping, inbox: bool, title: str = "") -> str:
        text = unnest(text, mapping)
        fm, props, body = _split(text)
        new_body = self.relink(body, mapping, hint=self.hint_of(props, title))
        new_fm = self.relink(fm, mapping, link=False) if fm else ""
        if new_fm != fm:
            try:
                p2 = yaml.safe_load(new_fm)
            except yaml.YAMLError:
                p2 = None
            if isinstance(p2, dict):
                props = p2
            else:
                new_fm = fm
        if inbox:
            new_body = close_fences(_LEGEND_SECTION.sub("", new_body).rstrip())
            leg = legend(new_body, {})
            if leg:
                new_body += f"\n\n## {LEGEND}\n\n{leg}"
            new_body += "\n"
            linked = sorted({m.group(1) for m in TOKEN.finditer(new_body) if m.group(1)})
            if linked:
                props["secrets"] = [f"[[{t}]]" for t in linked]
            else:
                props.pop("secrets", None)
            return f"---\n{_dump(props)}\n---\n\n{new_body}"
        return (f"---\n{new_fm}\n---\n\n" if fm else "") + new_body

    def _write(self, rel: str, old: str, new: str, msg: str) -> bool:
        if new == old:
            return False
        return self.vault.system_write(rel, new, AUTHOR, f"{msg}: {rel}", expect=version_hash(old.encode("utf-8")))

    def _inbox_notes(self) -> list[tuple[str, str, dict]]:
        d = self.vault.root / INBOX
        out = []
        for p in sorted(d.glob("*.md")) if d.exists() else []:
            text = p.read_text(encoding="utf-8")
            _, props, _ = _split(text)
            if props.get("raw"):
                out.append((f"{INBOX}/{p.name}", text, props))
        return out

    # --- 예전 노트 되살리기 ---
    def migrate_note(self, rel: str, text: str, props: dict, use_ai: bool = True) -> Mapping:
        """대응표가 없는 예전 수집함 노트: 원본과 맞대어 값을 찾고, 서버명·경로는 되살리고 나머지는 링크로."""
        raw = str(props["raw"])
        texts = self.raw_texts(raw)
        fm, _, body = _split(text)
        blocks = [m.span(1) for m in _ORDER.finditer(body)] + [m.span(2) for m in _FENCE.finditer(body)]
        union: Mapping = {}
        per_block: list[tuple[int, int, Mapping]] = []
        for start, stop in sorted(blocks):
            chunk = body[start:stop]
            if not TOKEN.search(chunk):
                continue
            best: dict[str, str] = {}
            for t in texts:
                got = align(chunk, t)
                if len(got) > len(best):
                    best = got
            mp: Mapping = {}
            for ph, value in best.items():
                kind = LABEL_KIND.get(ph.split("-")[0])
                if kind:
                    mp[ph] = (kind, value)
            per_block.append((start, stop, mp))
            for ph, kv in mp.items():
                if ph in union and union[ph] and kv and norm(union[ph][1]) != norm(kv[1]):
                    union[ph] = None
                else:
                    union.setdefault(ph, kv)
        if raw.startswith("import/") and "original" in props:
            got = align(str(props["original"]), raw.split("/", 2)[2])
            fm_map: Mapping = {ph: (LABEL_KIND[ph.split("-")[0]], v) for ph, v in got.items()
                               if LABEL_KIND.get(ph.split("-")[0]) in RESTORE_KINDS}
        else:
            fm_map = {}

        # 사전에 없던 값은 비밀 노트에 적는다(덩어리마다 번호가 따로라서 덩어리별로)
        excluded = self.store.excluded()
        title = Path(rel).stem
        for start, stop, mp in per_block:
            new = {ph: kv for ph, kv in mp.items() if kv[0] not in RESTORE_KINDS
                   and norm(kv[1]) not in excluded and not self.store.find(kv[1])}
            if new:
                _, failed = self.resolve(new, body[start:stop], f"[[{title}]]", use_ai=use_ai)
                use_ai = use_ai and not failed
            self.share(body[start:stop], mp, f"[[{title}]]", self.hint_of(props))

        out, pos = [], 0
        for start, stop, mp in per_block:
            out.append(body[pos:start])
            out.append(self.relink(body[start:stop], mp, hint=self.hint_of(props)))
            pos = stop
        out.append(body[pos:])
        new_text = (f"---\n{self.relink(fm, fm_map, link=False)}\n---\n\n" if fm else "") + "".join(out)
        new_text = self.render(new_text, union, inbox=True)
        self._write(rel, text, new_text, "비밀값 정리")
        self.save_mapping(raw, union)
        return union

    def migrate(self) -> int:
        """한 번만 돈다. 끝나면 원본 폴더에 표시를 남긴다."""
        mark = self.raw / MIGRATION_MARK
        if mark.exists():
            return 0
        n = 0
        use_ai = bool(self.checker and self.checker.ping())
        for rel, text, props in self._inbox_notes():
            if self.load_mapping(str(props["raw"])) is None:
                self.migrate_note(rel, text, props, use_ai)
                n += 1
        self.reconcile()
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(self._when() + "\n", encoding="utf-8")
        return n

    # --- 볼트 전체 ---
    def relink_moved(self) -> int:
        """이름이 바뀌거나 합쳐져 없어진 비밀 노트를 가리키는 링크를 지금 노트로 고친다. 고친 노트 수.

        변경 기록 전체를 보므로 예전에 못 고치고 끊어진 링크와, 그 뒤에 옛 이름으로 저장된 글도 되살린다.
        승인 대기 중인 수정 제안과 원본 대응표의 핵심 로직 이름도 고친다. 한 노트에서 실패해도 나머지는 이어 간다."""
        titles = self.vault.index.titles()
        moved = {old.lower(): new for old, new in self.store.moved().items()
                 if titles.get(old.lower(), PRIVATE).split("/", 1)[0] in (PRIVATE, META)}  # 같은 이름의 일반 노트가 있으면 그 노트 링크다
        if not moved:
            return 0
        changed = 0
        root = self.vault.root
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            top = Path(dirpath).relative_to(root).parts
            if top and top[0] in (PRIVATE, META):
                dirs[:] = []
                continue
            for f in files:
                if f.endswith(".md") and not f.startswith("."):
                    p = Path(dirpath) / f
                    try:
                        changed += self._relink_file(p, moved)
                    except Exception as e:  # noqa: BLE001
                        print(f"비밀 노트 링크 고치기 실패: {p.relative_to(root)}: {type(e).__name__}: {e}", flush=True)
        self.vault.rewrite_proposals(lambda t: relink_names(t, moved))
        # 핵심 로직은 대응표에 노트 이름이 값으로 들어 있다
        for mp in [*self.raw.rglob(".mask.json"), *self.raw.glob("import/*/mask/**/*.json")]:
            try:
                data = json.loads(mp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            hit = False
            for ph, kv in data.items():
                if isinstance(kv, list) and len(kv) == 2 and kv[0] == "logic" and str(kv[1]).lower() in moved:
                    data[ph] = ["logic", moved[str(kv[1]).lower()]]
                    hit = True
            if hit:
                _atomic_json(mp, data)
        return changed

    def _relink_file(self, p: Path, moved: dict[str, str]) -> bool:
        rel = p.relative_to(self.vault.root).as_posix()
        for _ in range(3):  # 읽고 쓰는 사이 다른 저장이 끼면 다시 읽는다
            text = p.read_text(encoding="utf-8")
            new = relink_names(text, moved)
            if new == text:
                return False
            if self.vault.system_write(rel, new, "secret-workshop", f"비밀 노트 이름 변경 반영: {rel}",
                                       expect=version_hash(text.encode("utf-8"))):
                return True
        raise RuntimeError("다른 저장과 계속 겹침")

    def reconcile(self) -> int:
        """비밀 노트가 바뀐 뒤 볼트의 자리표시자를 다시 맞춘다. 고친 노트 수."""
        inbox_maps: dict[str, Mapping] = {}
        changed = 0
        for rel, text, props in self._inbox_notes():
            mp = self.load_mapping(str(props["raw"]))
            if mp is None:
                continue
            inbox_maps[Path(rel).stem] = mp
            if TOKEN.search(text) and self._write(rel, text, self.render(text, mp, inbox=True), "비밀값 링크 갱신"):
                changed += 1
        if not inbox_maps:
            return changed
        for root, dirs, files in os.walk(self.vault.root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            top = Path(root).relative_to(self.vault.root).parts
            if top and top[0] in (INBOX, PRIVATE, META):
                dirs[:] = []
                continue
            for f in files:
                if not f.endswith(".md") or f.startswith("."):
                    continue
                p = Path(root) / f
                text = p.read_text(encoding="utf-8")
                if not TOKEN.search(text):
                    continue
                _, props, _ = _split(text)
                srcs = [t for t in link_targets(props.get("source")) if t in inbox_maps]
                if not srcs:
                    continue
                mp: Mapping = {}
                for s in srcs:
                    for ph, kv in inbox_maps[s].items():
                        if ph in mp and (mp[ph] is None or kv is None or norm(mp[ph][1]) != norm(kv[1])):
                            mp[ph] = None
                        else:
                            mp.setdefault(ph, kv)
                rel = p.relative_to(self.vault.root).as_posix()
                if self._write(rel, text, self.render(text, mp, inbox=False, title=p.stem), "비밀값 링크 갱신"):
                    changed += 1
        return changed

    def _value_index(self) -> dict[str, tuple[str, str]]:
        """값(norm) -> (수집함 노트 경로, 자리표시자)."""
        out: dict[str, tuple[str, str]] = {}
        for rel, _, props in self._inbox_notes():
            for ph, kv in (self.load_mapping(str(props["raw"])) or {}).items():
                if kv:
                    out.setdefault(norm(kv[1]), (rel, ph))
        return out

    def unwrap(self) -> int:
        """로컬 AI가 자리표시자 이름(ACCOUNT-1)을 새 비밀값으로 잘못 알아 비밀 노트에 적은 것을 바로잡는다(2026-12-31).
        진짜 값은 대응표에 있다. 이름을 사전에서 빼고 진짜 값을 그 비밀 노트에 적는다. 노트의 글은 render가 되돌린다."""
        when, fixed = self._when(), 0
        spread: dict[tuple[str, str], set[str]] = {}  # (비밀 노트, 종류) -> 거기 적힌 이름들
        for rel, _, props in self._inbox_notes():
            mp = self.load_mapping(str(props["raw"])) or {}
            stem = Path(rel).stem
            for outer, inner in nested(mp).items():
                fake, (kind, real) = mp[outer][1], mp[inner]
                rec = [*self.store.recorded(), *((s, self.store.source_of(s.value)) for s in self.store.unsorted())]
                at = {norm(s.value): s.note for s, src in rec if src == stem}
                to, now = at.get(norm(fake), ""), self.store.find(real)
                if to and norm(real) not in self.store.excluded():
                    if not now:
                        self.store.add([(to, kind, real, KIND_LABEL[kind])], f"[[{stem}]]", when)
                    elif to != UNSORTED and to != at.get(norm(real), to):  # 이 글에서 처음 나온 값일 때만 옮긴다
                        self.store.move(real, to, KIND_LABEL[kind], when, frm=at[norm(real)])
                for s in self.store.secrets():
                    if norm(s.value) == norm(fake):
                        for note in (s.note, ""):  # ""는 어느 노트인지 몰라 잇지 않은 자리
                            spread.setdefault((note, KIND_KO[s.kind]), set()).add(fake)
                while note := self.store.find(fake):
                    self.store.declassify(AUTHOR, note, fake, "비밀값이 아니라 가린 자리의 이름")
                    self.store.ignore(AUTHOR, fake)
                    fixed += 1
        if spread:
            self._unspread(spread)
        return fixed

    def _unspread(self, spread: dict[tuple[str, str], set[str]]) -> None:
        """이름이 사전에 있는 동안 저장된 다른 노트의 `<ACCOUNT-1>`도 `<[[그 비밀 노트|🔒계정]]>`으로 바뀌었을 수 있다.
        어느 이름이었는지 하나로 정해질 때만 되돌린다(다음 reconcile이 제 비밀 노트로 잇는다)."""
        rx = re.compile(r"<(?:\[\[([^\[\]|\n\\]+)\\?\|🔒([^\[\]|\n>]+)\]\]|🔒([^\[\]|\n>]+))>")

        def back(m: re.Match) -> str:
            names = spread.get((m.group(1) or "", m.group(2) or m.group(3)), ())
            return f"<{next(iter(names))}>" if len(names) == 1 else m.group(0)

        root = self.vault.root
        for p in sorted(root.rglob("*.md")):
            parts = p.relative_to(root).parts
            if parts[0] in (PRIVATE, META) or any(x.startswith(".") for x in parts):
                continue
            text = p.read_text(encoding="utf-8")
            self._write(p.relative_to(root).as_posix(), text, rx.sub(back, text), "비밀값 링크 되돌림")

    def tidy(self) -> dict:
        """예전에 잘못 적힌 것을 규칙만으로 바로잡는다(로컬 AI 없이). 사람이 확인한(잠긴) 값은 건드리지 않는다.
        - 비밀번호로 적힌 설명 문장("동일합니다")은 사전에서 뺀다.
        - 출처 수집함 노트에 나오지 않는 고객사의 비밀 노트에 적힌 값은 출처의 고객사 노트로 옮긴다."""
        when = self._when()
        dropped = moved = 0
        fixed = self.unwrap()
        dropped += self.regrade()
        self.store.tidy_records()
        inbox = {Path(rel).stem: (text, props) for rel, text, props in self._inbox_notes()}
        owners = self.owners()
        for s, src in self.store.recorded():
            if s.kind == "password" and prose_value(s.value):
                dropped += self.store.exclude(s.value, "비밀번호가 아니라 설명 문장", when)
                continue
            if src not in inbox:
                continue
            text, props = inbox[src]
            mp = self.load_mapping(str(props["raw"])) or {}
            ph = next((ph for ph, kv in mp.items() if kv and norm(kv[1]) == norm(s.value)), "")
            if not ph:
                continue
            note = owners.check(s.note, self._plain(_split(text)[2]))  # 글 전체에 없을 때만
            if not note or note == s.note:
                continue
            note = self.store.safe_title(note)
            if note and self.store.move(s.value, note, "", when, frm=s.note):
                moved += 1
        if fixed:
            self.reconcile()  # 자리를 먼저 되돌려야 다른 고객사와 같은 값인지 아래에서 볼 수 있다
        shared = self.share_inbox()
        return {"dropped": dropped + fixed, "moved": moved,
                "relinked": self.reconcile() if fixed or dropped or moved or shared else 0}

    def recheck(self) -> dict:
        """로컬 AI 재검사. PC가 꺼져 있으면 아무것도 하지 않는다."""
        if not self.checker or not self.checker.ping():
            return {"ai": "off"}
        when = self._when()
        excluded = moved = 0
        try:
            excluded += self.retry_asks()
            entries = self.store.unreviewed()
            if entries:
                src = {(s.note, s.value): x for s, x in self.store.recorded()}
                res = self.checker.review([(s.kind, s.value, self.store.label_of(s.value),
                                            ground.snippet(self.origin(s.value, src.get((s.note, s.value), "")), s.value))
                                           for s in entries])
                for i, reason in res.items():
                    if self.store.exclude(entries[i].value, reason or "AI 재검사", when) is not False:
                        excluded += 1
                self.store.mark_reviewed([s.value for s in entries])
            uns = self.store.unsorted()
            if uns:
                idx = self._value_index()
                groups: dict[str, list[tuple[str, str, str]]] = {}
                for s in uns:
                    hit = idx.get(norm(s.value))
                    if hit:
                        groups.setdefault(hit[0], []).append((hit[1], s.kind, s.value))
                for rel, items in groups.items():
                    full = self.vault.root / rel
                    _, props, context = _split(full.read_text(encoding="utf-8")) if full.exists() else ("", {}, "")
                    picked = self.classify(context, [(ph, k) for ph, k, _ in items],
                                           "".join(link_targets(props.get("project"))[:1]))
                    for ph, _, value in items:
                        note, label = picked.get(ph, ("", ""))
                        note = self.store.safe_title(note) if note else None
                        if note and self.store.move(value, note, "" if detect(label) else label, when, frm=UNSORTED):
                            moved += 1
        except CheckFailed:
            return {"ai": "failed", "excluded": excluded, "moved": moved}
        if moved:
            self.share_inbox()  # 옮긴 값이 다른 고객사 글에도 있었을 수 있다
        relinked = self.reconcile() if excluded or moved else 0
        return {"ai": "ok", "excluded": excluded, "moved": moved, "relinked": relinked}
