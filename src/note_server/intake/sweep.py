"""이미 노트에 들어간 비밀값 찾아 가리기. AI가 MCP로 쓴 노트, 웹에서 고친 노트, 규칙이 늘기 전에 들어온 수집함이 대상이다.

- 찾은 값은 비밀 노트에 먼저 적고, 노트의 그 자리를 `[[비밀 노트|🔒계정 1]]` 링크로 바꾼다.
  번호는 노트 안에서 값마다 하나라서, 되돌릴 때 이 이름표로 자리를 찾는다. 수집물의 `<IP-1>` 자리표시자와 섞이지 않는다.
- 규칙은 바뀐 노트마다 바로, 로컬 AI는 PC가 켜져 있을 때 이어서 본다.
- 사람이 확인하지 않고 바로 고치므로 자리가 분명한 것만 가린다. 애매한 것은 로컬 AI에게 맡긴다.
- 무엇을 가렸는지는 비밀 노트 폴더의 `.swept.json`에 남는다(값이 들어 있어 볼트에 두지 않는다). '비밀 아님'을 누르면 글자가 돌아온다.
- 로컬 AI 재검사가 비밀이 아니라고 뺀 값도 스스로 되돌아온다.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from ..core.errors import NoteError
from ..core.note import link_targets, version_hash
from ..core.schema import INBOX, META, PRIVATE, UNCHECKED
from ..masking.detect import _RRN, is_contact
from ..masking import ground
from ..masking.llm import UNSURE, CheckFailed
from ..masking.mask import KIND_KO, PLACEHOLDER, TOKEN, _bounded, norm
from ..masking.private import KIND_LABEL, UNSORTED
from ..masking.shapes import code_like, shape_spans
from .secrets import AUTHOR, SecretFlow, _atomic_json, _dump, _split

RULES = 1  # 규칙이 늘면 올린다. 모든 노트를 다시 훑는다
ASK_KO = "확인 필요"  # 무엇인지 몰라 사람이 정할 값의 이름표
AI_PER_RUN = 10  # 한 번에 로컬 AI로 보는 노트 수(다른 일이 오래 밀리지 않게)
BACK_DAYS = 14  # 원래 글자로 되돌린 값을 알림 화면에 보이는 날 수
KEEP = 1000  # 되돌리거나 자리가 없어진 기록까지 합쳐 남기는 수
_LINK = re.compile(r"!?\[\[[^\]\n]{0,900}\]\]")
_KEYWORD = re.compile(r"(?i)계정|아이디|사용자|비밀번호|비번|패스워드|암호|(?<![a-z])(?:id|user|username|login|account|pw|pwd|passwd|password)(?![a-z])")
_ID_HEAD = re.compile(r"(?i)[\W_]*(?:접속\s*|로그인\s*)?(?:id|아이디|계정\s*(?:명|id)?|사용자\s*(?:명|id)?|user\s*(?:name|id)?|account)\s*[:：=]\s*$")
_ID_PW_HEAD = re.compile(r"(?i)(?:id|계정|아이디)\s*/\s*(?:pw|pwd|passwd|password|비번|비밀번호|패스워드|암호)\s*[:：=]?\s*$")
_PW_HEAD = re.compile(r"(?i)[\W_]*(?:접속\s*|로그인\s*)?(?:pw|pwd|passwd|password|비번|비밀번호|패스워드|암호)\s*[:：=]")
_VERSION = re.compile(r"(?i)(?:버전|version|ver\.?|jdk|jre|java|build|빌드|(?<![a-z])v)[\s:=-]*$")


def _birth_ok(value: str) -> bool:
    """주민등록번호 앞자리가 날짜인가. 13자리 시각 값·주문 번호를 거른다."""
    return 1 <= int(value[2:4]) <= 12 and 1 <= int(value[4:6]) <= 31


class SecretSweep:
    def __init__(self, flow: SecretFlow, notify=None):
        self.flow = flow
        self.store = flow.store
        self.vault = flow.vault
        flow.swept = self
        self.notify = notify  # 새로 가린 기록을 받아 알림함에 남기는 함수
        self._running = threading.Lock()  # 훑기는 한 번에 하나
        self._lock = threading.RLock()  # 기록을 고칠 때만 잠깐(로컬 AI를 기다리는 동안 화면이 멈추지 않게)
        self._path = self.store.root / ".swept.json"
        self._state_path = flow.raw / ".sweep-state.json"
        self._again_path = flow.raw / ".sweep-again"

    # --- 기록 ---
    def records(self) -> list[dict]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        return data if isinstance(data, list) else []

    def _save(self, recs: list[dict]) -> None:
        live = [r for r in recs if r["state"] == "on"]
        rest = [r for r in recs if r["state"] != "on"]
        keep = {r["id"] for r in live} | {r["id"] for r in rest[-max(0, KEEP - len(live)):]}
        _atomic_json(self._path, [r for r in recs if r["id"] in keep])

    def _state(self) -> dict[str, list[str]]:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data.get("notes", {}) if data.get("rules") == self._mark() else {}

    def _mark(self) -> str:
        """규칙이나 필터 설정이 바뀌면 달라지는 표시."""
        pol = self.flow.policy()
        raw = json.dumps([RULES, sorted(pol.off_kinds), sorted(pol.allow), pol.ai_extra, pol.ai_find], ensure_ascii=False)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def again(self) -> None:
        """다음 훑기에서 모든 노트를 규칙으로 다시 본다(사람이 값을 다시 비밀로 돌렸을 때)."""
        self._again_path.parent.mkdir(parents=True, exist_ok=True)
        self._again_path.touch()

    # --- 노트 ---
    def _notes(self) -> list[str]:
        out = []
        root = self.vault.root
        for dirpath, dirs, files in os.walk(root):
            top = Path(dirpath).relative_to(root).parts
            dirs[:] = [] if top and top[0] in (PRIVATE, META) else sorted(d for d in dirs if not d.startswith("."))
            if not (top and top[0] in (PRIVATE, META)):
                out += [(Path(dirpath) / f).relative_to(root).as_posix() for f in sorted(files)
                        if f.endswith(".md") and not f.startswith(".")]
        return out

    def _read(self, rel: str) -> str | None:
        try:
            return (self.vault.root / rel).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    def origin(self, value: str) -> str:
        """이 값을 가린 노트의 글(그 값만 되살린 것). 없으면 빈 글."""
        for r in self.records():
            if r["state"] == "on" and norm(r["value"]) == norm(value) and (rel := self._where(r)):
                body = _split(self._read(rel) or "")[2]
                return self._label_rx(r["label"]).sub(lambda _m, r=r: r["value"], body)
        return ""

    def _by_number(self) -> dict[int, str]:
        """겹치지 않는 노트 번호 -> 경로."""
        out: dict[int, str] = {}
        twice = set()
        for p, n, *_ in self.vault.index.numbers():
            if n:
                twice |= {n} & out.keys()
                out[n] = p
        return {n: p for n, p in out.items() if n not in twice}

    def _where(self, rec: dict, numbers: dict[int, str] | None = None) -> str | None:
        """기록한 노트가 지금 있는 곳. 이름이 바뀌었으면 번호로 찾는다."""
        if rec["no"] and (hit := (numbers if numbers is not None else self._by_number()).get(rec["no"])):
            return hit
        return rec["path"] if (self.vault.root / rec["path"]).exists() else None

    # --- 찾기 ---
    def _strong(self, body: str, sp: tuple[int, int, str, str, bool], shapes: set[tuple[int, int]]) -> bool:
        """사람 확인 없이 바로 가려도 될 만큼 자리가 분명한가."""
        start, stop, kind, value, known = sp
        a = body.rfind("\n", 0, start) + 1
        b = body.find("\n", stop)
        line = body[a:b if b >= 0 else len(body)]
        if known:
            # admin·oracle 같은 흔한 낱말은 계정 이야기를 하는 줄에서만
            return not (kind == "account" and re.fullmatch(r"[A-Za-z]{1,10}", value)) or bool(_KEYWORD.search(line))
        if kind in ("id", "key", "conn"):
            if kind == "id":
                return bool(_RRN.fullmatch(value)) and _birth_ok(value)
            return not code_like(value.split("://", 1)[-1]) and "${" not in value
        if kind == "ip":
            return not _VERSION.search(body[a:start])
        if (start, stop) in shapes:
            return True
        if code_like(value):
            return False
        if kind == "password":
            return len(value) >= 4 and bool(re.search(r"[\d!@#$%^&*]", value)) and not re.search(r"[가-힣]", value)
        # 그 밖의 계정은 "ID/PW: a / b"이거나, 줄 앞의 "ID: a" 가까이에 "PW:" 줄이 있을 때만
        head = body[a:start]
        if _ID_PW_HEAD.search(head):
            return True
        near = body[:a].splitlines()[-2:] + [line[stop - a:]] + (body[b:].splitlines()[1:3] if b >= 0 else [])
        return bool(_ID_HEAD.match(head)) and any(_PW_HEAD.match(x) for x in near)

    def _find(self, body: str, ai: bool) -> tuple[list[tuple[int, int, str, str]], dict[str, dict]]:
        """가릴 자리 (시작, 끝, 종류, 값)와, 무엇인지 몰라 사람이 정할 값(norm -> flow.vet의 답). ai면 로컬 AI가 찾은 것까지(CheckFailed는 부른 쪽이 처리)."""
        masker = self.flow.masker()
        busy = [m.span() for rx in (_LINK, PLACEHOLDER) for m in rx.finditer(body)]
        shapes = {(a, b) for a, b, _ in shape_spans(body)}
        out = [(a, b, k, v) for a, b, k, v, known in masker.spans(body)
               if (known or not (is_contact(v) or masker._skip(v))) and self._strong(body, (a, b, k, v, known), shapes)]
        pol, asks = self.flow.policy(), {}
        if ai and self.flow.checker and pol.ai_find:
            allow = frozenset(self.flow.base_allow) | pol.allow
            titles = self.vault.index.titles()
            text = _LINK.sub(lambda m: " " if TOKEN.fullmatch(m.group(0)) or "🔒" in m.group(0) else m.group(0), body)
            for v, k in self.flow.checker.find(text, allow, off=pol.off_kinds, extra=pol.ai_extra).items():
                if (masker._skip(v) or masker._off(k, v) or is_contact(v) or code_like(v) or v.lower() in titles
                        or re.fullmatch(r"[가-힣\s]+", v) or (k == "id" and len(v) < 5)):
                    continue
                if norm(v) not in {norm(x) for _, _, _, x in out}:  # 규칙이 자리를 보고 찾은 값은 다시 따지지 않는다
                    got = self.flow.vet(text, v, k)
                    if not got or masker._off(got["kind"], v):
                        continue
                    v, k = got["value"], got["kind"]
                    if not got["sure"]:
                        asks[norm(v)], k = got, UNSURE
                out += [(m.start(), m.end(), k, m.group(0)) for m in _bounded(v).finditer(body)]
        # 같은 값이 글의 다른 곳에 또 나오면 거기도. 흔한 영어 낱말(admin 등)은 찾은 자리만
        for k, v in {(k, v) for _, _, k, v in out if k != "logic" and "\n" not in v and not re.fullmatch(r"[A-Za-z]{1,10}|.{1,2}", v)}:
            out += [(m.start(), m.end(), k, m.group(0)) for m in _bounded(v).finditer(body)]
        out.sort(key=lambda x: (x[0], -(x[1] - x[0])))
        picked, pos = [], 0
        for a, b, k, v in out:
            if a >= pos and not any(x < b and a < y for x, y in busy):
                picked.append((a, b, k, v))
                pos = b
        return picked, asks

    # --- 가리기 ---
    def _hide(self, rel: str, text: str, ai: bool) -> tuple[str, list[dict]]:
        """노트 하나를 가린다. (지금 글, 새 기록)."""
        fm, props, body = _split(text)
        found, asks = self._find(body, ai)
        if not found:
            return text, []
        title = Path(rel).stem
        masker = self.flow.masker()
        masker.seed({m.group(2) or m.group(3): None for m in TOKEN.finditer(body)})
        # 어느 비밀 노트에 적을지: 값 자리를 자리표시자로 바꾼 글로 정한다
        marks, ctx, pos = {}, [], 0
        for a, b, k, v in found:
            ph = v if k == "logic" else masker.placeholder(k, v)
            marks[ph] = (k, v)
            ctx += [body[pos:a], f"<{ph}>" if k != "logic" else ""]
            pos = b
        ctx.append(body[pos:])
        masked = "".join(ctx)
        source, hint = f"[[{title}]]", self.flow.hint_of(props, title)
        values = {ph: kv for ph, kv in marks.items() if kv[0] != "logic" and norm(kv[1]) not in asks}
        owner = "".join((link_targets(props.get("customer")) or link_targets(props.get("project")))[:1])
        notes, _ = self.flow.resolve(values, masked, source, use_ai=ai, project=owner,
                                     clear={body[a:b] for a, b, _ in shape_spans(body)})
        self.flow.file_asks([(ph, asks[norm(v)]) for ph, (k, v) in marks.items() if k != "logic" and norm(v) in asks], masked, title, owner)
        # 고객사마다 같은 값을 쓰면 자리마다 비밀 노트가 다르다
        self.flow.share(masked, values, source, hint)
        where = self.store.homes()
        placer = self.flow.placer(body, hint, where) if any(len(where.get(norm(v), ())) > 1 for _, v in values.values()) else None
        labels: dict[str, str] = {}
        recs: dict[str, dict] = {}
        now = datetime.now(self.flow.tz).isoformat(timespec="seconds")
        no = props.get("number") if isinstance(props.get("number"), int) else 0
        out, pos = [], 0
        for a, b, k, v in found:
            ask = k != "logic" and norm(v) in asks
            note = v if k == "logic" else "" if ask else notes[masker.placeholder(k, v)]
            if k != "logic" and len(mine := where.get(norm(v), [])) > 1:
                note = placer.place(mine, a)[0]
            key = (v if k == "logic" else norm(v), note)
            if key not in labels:
                ko, n = ASK_KO if ask else KIND_KO.get(k, k), 1
                while f"🔒{ko} {n}" in text or f"🔒{ko} {n}" in labels.values():
                    n += 1
                labels[key] = f"🔒{ko} {n}"
                recs[key] = {"id": uuid.uuid4().hex[:12], "at": now, "path": rel, "no": no, "note": note, "kind": k,
                             "value": body[a:b], "label": labels[key], "count": 0, "since": "", "state": "on"}
            recs[key]["count"] += 1
            out += [body[pos:a], f"[[{note}|{labels[key]}]]" if note else labels[key]]
            pos = b
        out.append(body[pos:])
        new_body = "".join(out)
        # 목록·검색에 보이는 한 줄 요약에도 같은 값이 들어 있으면 이름표로 바꾼다
        summary = props.get("summary")
        if isinstance(summary, str):
            for r in recs.values():
                if "\n" not in r["value"]:
                    summary = _bounded(r["value"]).sub(lambda _m, r=r: r["label"], summary)
            if summary != props["summary"]:
                props["summary"] = summary
                fm = _dump(props)
        new = (f"---\n{fm}\n---\n\n" if fm else "") + new_body
        if fm and _split(text)[0] == fm:  # 속성은 그대로: 원래 줄 간격까지 지킨다
            new = text[:len(text) - len(body)] + new_body
        for r in recs.values():
            r["since"] = self._since(rel, r["value"])
        if not self.vault.system_write(rel, new, AUTHOR, f"비밀값 가림: {rel}", expect=version_hash(text.encode("utf-8"))):
            return text, []  # 그사이 노트가 바뀌었다. 다음에 다시 본다
        return new, list(recs.values())

    def _since(self, rel: str, value: str) -> str:
        """값이 이 노트에 처음 들어온 날짜. 이력이 없으면 빈 글."""
        if not self.vault.git or "\n" in value:
            return ""
        try:
            r = subprocess.run(["git", "-C", str(self.vault.root), "log", "--reverse", "--format=%cs", f"-S{value}", "--", rel],
                               capture_output=True, text=True, timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return r.stdout.split("\n", 1)[0].strip()

    def run(self, ai: bool = True) -> int:
        """바뀐 노트를 훑는다. 새로 가린 값의 수."""
        with self._running:
            self.vault.maybe_sync()
            self.flow.take_shares()
            if self.settle():
                self.flow.reconcile()  # 되살아난 글자가 자리표시자면 제 비밀 노트로 다시 잇는다
            state, notes = self._state(), self._notes()
            if self._again_path.exists():
                self._again_path.unlink()
                state = {k: ["", v[1]] for k, v in state.items()}
                self._save_state(state)
            use_ai = bool(ai and self.flow.checker and self.flow.policy().ai_find and self.flow.checker.ping())
            fresh: list[dict] = []
            left = AI_PER_RUN
            for with_ai in ((False, True) if use_ai else (False,)):
                for rel in notes:
                    text = self._read(rel)
                    if text is None:
                        continue
                    h = version_hash(text.encode("utf-8"))
                    done = state.get(rel, ["", ""])
                    if done[1 if with_ai else 0] == h or (with_ai and left <= 0):
                        continue
                    if rel.startswith(INBOX + "/") and _split(text)[1].get("status") in UNCHECKED:
                        continue  # 외부 AI가 아직 못 본다. 확인하고 열면 그때 본다
                    left -= with_ai
                    try:
                        new, recs = self._hide(rel, text, with_ai)
                    except CheckFailed:
                        left = 0
                        continue
                    except Exception as e:  # noqa: BLE001 한 노트에서 실패해도 나머지는 이어 간다
                        print(f"비밀값 찾기 실패({self.vault.ref_of(rel)}): {type(e).__name__}", flush=True)
                        continue
                    if recs:
                        fresh += recs
                        with self._lock:
                            self._save([*self.records(), *recs])
                    if new == text and recs == [] and self._read(rel) != text:
                        continue
                    h = version_hash((self._read(rel) or "").encode("utf-8"))
                    state[rel] = [h, h if with_ai else done[1]]
                    if recs or with_ai:
                        self._save_state(state)
            self._save_state({k: v for k, v in state.items() if k in set(notes)})
            if use_ai:
                self._sort_out()
            if fresh and self.notify:
                self.notify(fresh)
            return len(fresh)

    def _save_state(self, state: dict) -> None:
        _atomic_json(self._state_path, {"rules": self._mark(), "notes": state})

    # --- 비밀 노트가 바뀐 뒤 맞추기 ---
    @staticmethod
    def _label_rx(label: str) -> re.Pattern:
        """이름표 자리. 링크면 group(1)이 비밀 노트, 어느 노트인지 몰라 잇지 않은 자리면 이름표만."""
        name = re.escape(label)
        return re.compile(r"\[\[([^\[\]|\n\\]+)(\\?\|)" + name + r"\]\]|(?<!\|)" + name + r"(?!\d)")

    def _rewrite(self, rec: dict, fn, numbers: dict[int, str]) -> str:
        """기록한 노트의 글을 fn으로 고친다. 'ok' | 'gone'(자리가 없음) | 'busy'(다른 저장과 겹침)."""
        for _ in range(3):
            rel = self._where(rec, numbers)
            text = self._read(rel) if rel else None
            if text is None or rec["label"] not in text:
                return "gone"
            new = fn(text)
            if new == text or self.vault.system_write(rel, new, AUTHOR, f"비밀값 링크 갱신: {rel}",
                                                      expect=version_hash(text.encode("utf-8"))):
                return "ok"
        return "busy"

    def _restore(self, rec: dict, numbers: dict[int, str]) -> bool:
        def back(text: str) -> str:
            _, props, body = _split(text)
            head = text[:len(text) - len(body)]
            s = props.get("summary")
            if isinstance(s, str) and rec["label"] in s:
                props["summary"] = re.sub(re.escape(rec["label"]) + r"(?!\d)", lambda _m: rec["value"], s)
                head = f"---\n{_dump(props)}\n---\n\n"
            return head + self._label_rx(rec["label"]).sub(lambda _m: rec["value"], body)

        got = self._rewrite(rec, back, numbers)
        if got != "busy":
            rec["state"] = "off" if got == "ok" else "gone"
        return got == "ok"

    def settle(self) -> int:
        """비밀에서 빠진 값은 글자를 되살리고, 다른 비밀 노트로 옮긴 값은 링크를 고친다."""
        with self._lock:
            recs = self.records()
            live = [r for r in recs if r["state"] == "on"]
            if not live:
                return 0
            home = self.store.homes()
            kinds = {norm(s.value): s.kind for s in reversed(self.store.secrets()) if s.kind != "logic"}
            excluded = self.store.excluded()
            before, n, numbers = json.dumps(recs), 0, self._by_number()
            for r in live:
                key = norm(r["value"])
                if r["kind"] != "logic" and key in excluded:
                    n += self._restore(r, numbers)
                    continue
                mine = home.get(key, []) if r["kind"] != "logic" else []
                stay = r["note"] if not mine or r["note"] in mine else mine[0] if len(mine) == 1 else None
                got_note, got_label = [stay], [r["label"]]

                def move(text: str, r=r, mine=mine, stay=stay, got_note=got_note, got_label=got_label, ko=KIND_KO.get(kinds.get(key, ""), "")) -> str:
                    head = text[:len(text) - len(_split(text)[2])]
                    body, rx, note = text[len(head):], self._label_rx(r["label"]), stay
                    if note is None:  # 적힌 노트가 여럿으로 나뉘었다: 이 글의 고객사 노트로
                        at = rx.search(body)
                        hint = self.flow.hint_of(_split(text)[1], Path(r["path"]).stem)
                        note = self.flow.placer(body, hint, home).place(mine, at.start())[0] if at else ""
                    got_note[0] = note
                    label = r["label"]
                    if mine and ko and label.startswith(f"🔒{ASK_KO}"):  # 무엇인지 정해졌다
                        i = 1
                        while f"🔒{ko} {i}" in text:
                            i += 1
                        label = f"🔒{ko} {i}"
                        head = re.sub(re.escape(r["label"]) + r"(?!\d)", label, head)
                    got_label[0] = label
                    return head + rx.sub(lambda m: f"[[{note}{m.group(2) or '|'}{label}]]" if note else label, body)

                got = self._rewrite(r, move, numbers)
                if got == "gone":
                    r["state"] = "gone"
                elif got == "ok":
                    r["note"], r["label"] = got_note[0], got_label[0]
                    r["kind"] = kinds.get(key, r["kind"])
            if json.dumps(recs) != before:
                self._save(recs)
            return n

    def _sort_out(self) -> int:
        """PC가 꺼져 있을 때 '미분류'에 적은 값을 맞는 비밀 노트로 옮긴다."""
        groups: dict[str, list[dict]] = {}
        for r in self.records():
            if r["state"] == "on" and r["note"] == UNSORTED:
                groups.setdefault(r["path"], []).append(r)
        n = 0
        for rs in groups.values():
            rel = self._where(rs[0])
            text = self._read(rel) if rel else None
            if text is None:
                continue
            _, props, body = _split(text)
            masker = self.flow.masker()
            masker.seed({m.group(2) or m.group(3): None for m in TOKEN.finditer(body)})
            items = {masker.placeholder(r["kind"], r["value"]): r for r in rs}
            for ph, r in items.items():
                body = self._label_rx(r["label"]).sub(f"<{ph}>", body)
            owner = "".join((link_targets(props.get("customer")) or link_targets(props.get("project")))[:1])
            try:
                got = self.flow.classify(body, [(ph, r["kind"]) for ph, r in items.items()], owner)
            except CheckFailed:
                break
            for ph, (note, label) in got.items():
                note = self.store.safe_title(note)
                r = items[ph]
                label = "" if norm(r["value"]) in label.lower() else label
                if not note:
                    continue
                if self.store.move(r["value"], note, label, self.flow._when(), frm=UNSORTED):
                    n += 1
                elif note not in self.store.homes().get(norm(r["value"]), []):  # 앞의 글이 먼저 다른 고객사로 옮겼다
                    self.store.add([(note, r["kind"], r["value"], label or KIND_LABEL[r["kind"]])], f"[[{Path(rel).stem}]]",
                                   self.flow._when())
                    n += 1
        if n:
            self.settle()
        return n

    # --- 사람이 되돌리기 ---
    def not_secret(self, user: str, rid: str) -> dict:
        """'비밀 아님': 사전에서 빼고(다시 가리지 않는다) 이 값을 가린 모든 노트의 글자를 되살린다."""
        with self._lock:
            rec = next((r for r in self.records() if r["id"] == rid and r["state"] == "on"), None)
            if not rec or rec["kind"] == "logic":
                raise NoteError("not_found", "이미 되돌렸거나 없는 항목이에요.")
            note = self.store.find(rec["value"])
            if note:
                self.store.declassify(user, note, rec["value"], "가린 목록에서 비밀 아님")
            elif norm(rec["value"]) not in self.store.excluded():
                self.store.exclude(rec["value"], f"사람이 비밀 해제({user}): 가린 목록에서 비밀 아님", self.flow._when(), human=True)
            n = self.settle()
            self.flow.reconcile()
            return {"path": rec["path"], "notes": n}

    def _line(self, text: str, label: str) -> tuple[str, str]:
        """가린 자리가 있는 줄(가까운 소제목까지)을 이름표 앞뒤로 나눈 것. 다른 비밀값도 가려진 그대로다."""
        spot = "\ue000"
        body = self._label_rx(label).sub(spot, _split(text)[2].replace(spot, ""))
        body = re.sub(r"!?\[\[(?:[^\[\]|\n\\]+\\?\|)?([^\[\]\n]+)\]\]", r"\1", body)
        line = ground.snippet(body, spot)
        if spot not in line:
            return "", ""
        a, b = line.split(spot, 1)
        return a, b.replace(spot, label.removeprefix("🔒"))

    def value_of(self, rid: str) -> str:
        """가린 값 하나(사람이 '값 보기'를 눌렀을 때만)."""
        rec = next((r for r in self.records() if r["id"] == rid and r["state"] == "on"), None)
        if not rec or rec["kind"] == "logic":
            raise NoteError("not_found", "이미 되돌렸거나 없는 항목이에요.")
        return rec["value"]

    def view(self) -> list[dict]:
        """화면용 목록. 최근 것 먼저. 지금 가려 둔 값(state on)은 값을 빼고 이름과 나온 줄만,
        비밀이 아니라서 최근에 되돌린 값(off)은 노트에 그대로 보이는 글자이므로 값과 이유를 준다."""
        out, numbers, texts = [], self._by_number(), {}
        since = (datetime.now(self.flow.tz) - timedelta(days=BACK_DAYS)).isoformat(timespec="seconds")
        why = {norm(v): w for v, w in self.store.excluded_values()}
        seen = set()
        for r in reversed(self.records()):
            key = norm(r["value"])
            back = r["state"] == "off"
            if r["state"] == "gone" or (back and (r["at"] < since or key not in why)) or not (rel := self._where(r, numbers)):
                continue
            if back:
                if (rel, key) in seen:
                    continue
                seen.add((rel, key))
            row = {**{k: v for k, v in r.items() if k != "value"}, "path": rel, "title": Path(rel).stem,
                   "ref": self.vault.ref_of(rel)}
            if back:
                row |= {"value": r["value"], "why": why[key]}
            else:
                if rel not in texts:
                    texts[rel] = self._read(rel) or ""
                name = self.store.label_of(r["value"]) if r["kind"] != "logic" else ""
                row |= {"name": "" if key in norm(name) else name, "line": self._line(texts[rel], r["label"])}
            out.append(row)
        return out
