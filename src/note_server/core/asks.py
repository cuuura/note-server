"""AI 보정: AI가 제대로 적었는지 자신 없는 곳을 사람에게 묻는 질문.

노트는 묻지 않고 바로 저장하되, 잘못 들었을 수 있는 이름·숫자나 기존 노트와 다른 내용처럼 헷갈린 곳은 질문으로 남긴다
(2026-12-26 사용자 결정). 승인 화면의 'AI 보정'에 모이고 알림으로는 보내지 않는다. 사람이 답을 누르면 서버가 그 자리에 넣는다.

질문은 노트 본문이 아니라 볼트의 .note-server/asks/n<번호>.json 에 둔다(검토 기록과 같은 이유: core/reviews.py).
질문이 가리키는 말(text)이 노트에서 없어지면 이미 고쳐진 것으로 보고 더 묻지 않는다.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import NoteError
from .note import Note, link_targets, version_hash
from .reviews import pending
from .risky import risky_commands
from .schedule import parse_when
from .schema import INBOX, READ_ONLY_FOLDERS, SEALED_FOLDERS

if TYPE_CHECKING:
    from .vault import Agent

ASK_DIR = ".note-server/asks"
RISKY = "risky"  # 서버가 스스로 올리는 질문
KINDS = {"value": "이름·숫자·날짜", "differs": "기존 노트와 다른 내용", "owner": "고객사·프로젝트", RISKY: "위험할 수 있는 명령"}
LINK_ASK = ("project", "customer", "area")
DATE_ASK = ("date", "end", "due")
MAX_OPEN = 5
DIFF_SECTION = "스크립트와 녹음이 다르게 적힌 곳"


@dataclass
class Ask:
    id: str
    at: str
    who: str
    kind: str
    question: str
    why: str = ""
    text: str = ""  # 노트에 지금 적힌 말. 답을 고르면 이 자리가 바뀐다
    context: str = ""  # text가 든 문장. 같은 말이 여러 곳에 있을 때 한 곳만 가리킨다
    property: str = ""  # 본문이 아니라 속성을 묻는 질문이면 그 이름
    options: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)  # 위험해 보이는 명령 줄
    done: str = ""
    by: str = ""
    answer: str = ""
    batch: str = ""  # 한 번에 답한 묶음(되돌리기)
    before: str = ""  # 답하기 전 노트 글
    after: str = ""  # 답한 뒤 노트 버전

    def key(self) -> tuple:
        """여러 노트의 같은 질문을 하나로 묶는 열쇠."""
        return (self.kind, " ".join(self.question.split()), self.text, self.property, tuple(sorted(self.options)), tuple(self.lines))


class AskStore:
    def __init__(self, folder: Path):
        self.folder = folder

    def _file(self, number: int) -> Path:
        return self.folder / f"n{int(number)}.json"

    def load(self, number: int | None) -> list[Ask]:
        if number is None:
            return []
        try:
            rows = json.loads(self._file(number).read_text(encoding="utf-8"))
            known = Ask.__dataclass_fields__
            return [Ask(**{k: v for k, v in r.items() if k in known}) for r in rows]
        except (OSError, ValueError, TypeError, AttributeError):
            return []

    def save(self, number: int, asks: list[Ask]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.folder, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump([asdict(a) for a in asks], fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self._file(number))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def remove(self, number: int) -> None:
        self._file(number).unlink(missing_ok=True)

    def numbers(self) -> list[int]:
        if not self.folder.is_dir():
            return []
        return sorted(int(f.stem[1:]) for f in self.folder.glob("n*.json") if f.stem[1:].isdigit())

    def signature(self) -> int:
        try:
            return self.folder.stat().st_mtime_ns
        except OSError:
            return 0


def spot(text: str) -> re.Pattern[str]:
    """노트에서 그 말을 찾는 식. '1월 6일'이 '11월 6일'에 걸리지 않게 영문·숫자는 앞뒤가 이어지면 뺀다."""
    left = r"(?<![0-9A-Za-z])" if re.match(r"[0-9A-Za-z]", text) else ""
    right = r"(?![0-9A-Za-z])" if re.search(r"[0-9A-Za-z]$", text) else ""
    return re.compile(left + re.escape(text) + right)


def put(where: str, ask: Ask, value: str) -> str:
    """where에서 질문이 가리키는 말을 value로. context가 있으면 그 문장 안에서만."""
    pat = spot(ask.text)
    if ask.context and ask.context in where:
        return where.replace(ask.context, pat.sub(lambda _m: value, ask.context))
    return pat.sub(lambda _m: value, where)


def words_of(note: Note) -> str:
    return f"{note.properties.get('summary') or ''}\n{note.body}"


def still_there(ask: Ask, note: Note) -> bool:
    if ask.kind == RISKY:
        have = {h["text"] for h in risky_commands(note.body)}
        return any(x in have for x in ask.lines)
    return not ask.text or bool(spot(ask.text).search(words_of(note)))


class AskMixin:
    """볼트의 AI 보정 부분. Vault가 물려받는다."""

    asks: AskStore

    # --- AI가 묻는다 ---
    def check_asks(self, items: list[dict[str, Any]] | None, words: str, agent: Agent) -> list[Ask]:
        """AI가 보낸 헷갈린 곳을 질문으로. 저장하기 전에 불러 형식이 틀리면 저장도 막는다. words는 저장할 글(요약·본문)."""
        out: list[Ask] = []
        if not items:
            return out

        def bad(message: str, fix: str) -> NoteError:
            return NoteError("bad_unsure", message, fix=fix)

        if not isinstance(items, list) or len(items) > MAX_OPEN:
            raise bad(f"unsure는 목록이고 {MAX_OPEN}개까지입니다.", "답에 따라 노트가 달라지는 것만 남기세요.")
        now = self._now().isoformat(timespec="seconds")
        for i, it in enumerate(items, 1):
            if not isinstance(it, dict):
                raise bad(f"unsure {i}번째가 객체가 아닙니다.", '{"kind":"value","question":"…","text":"…","options":["…","…"]} 꼴로 보내세요.')
            get = lambda k: " ".join(str(it.get(k) or "").split())  # noqa: B023,E731
            kind, question, why, text, prop = (get(k) for k in ("kind", "question", "why", "text", "property"))
            context = str(it.get("context") or "").strip()
            options = it.get("options") or []
            if kind not in KINDS or kind == RISKY:
                raise bad(f"unsure {i}번째의 kind가 없거나 틀렸습니다.",
                          "value(이름·숫자·날짜), differs(기존 노트와 다름), owner(고객사·프로젝트) 중 하나입니다.")
            if not question or len(question) > 200 or len(why) > 300:
                raise bad(f"unsure {i}번째의 question(200자까지)이 없거나 너무 깁니다.", "사용자가 바로 답할 수 있는 한 문장으로 쓰세요. why는 300자까지.")
            if not isinstance(options, list) or len(options) > 4 or any(not str(o).strip() or len(str(o)) > 100 for o in options):
                raise bad(f"unsure {i}번째의 options는 100자 이하 후보 4개까지입니다.", "그 자리에 그대로 들어갈 말만 넣으세요.")
            options = list(dict.fromkeys(" ".join(str(o).split()) for o in options))
            if prop:
                if prop not in LINK_ASK + DATE_ASK:
                    raise bad(f"unsure {i}번째의 property는 {', '.join(LINK_ASK + DATE_ASK)}만 됩니다.", "본문의 말이면 text를 쓰세요.")
                text = context = ""
                for o in options:
                    self._ask_property(prop, o)
            elif text:
                if not spot(text).search(words):
                    raise bad(f"unsure {i}번째의 text '{text}'가 노트에 없습니다.", "노트에 적은 그대로(띄어쓰기까지) 보내세요.")
                if context and (context not in words or not spot(text).search(context)):
                    raise bad(f"unsure {i}번째의 context가 노트에 없거나 그 안에 text가 없습니다.", "노트의 그 문장을 그대로 보내세요.")
            elif options:
                raise bad(f"unsure {i}번째에 options만 있고 넣을 자리가 없습니다.", "노트에 적은 말을 text로, 속성이면 property로 알려 주세요.")
            out.append(Ask(uuid.uuid4().hex[:10], now, agent.actor or agent.name, kind, self.link_secrets(question)[0],
                           self.link_secrets(why)[0], text, context, prop, options))
        return out

    def _ask_property(self, prop: str, value: str) -> Any:
        """속성 질문의 답을 저장할 값으로. 없는 노트나 날짜가 아니면 오류."""
        if prop == "area":
            return f"[[{self._resolve_area(value)}]]"
        if prop in LINK_ASK:
            name = (link_targets(value) or [value])[0]
            path = self.index.path_of(name)
            if not path or not (path.startswith("20-projects/") if prop == "project" else path.startswith("25-customers/")):
                raise NoteError("bad_unsure", f"없는 이름입니다: {name}", fix="get_guidelines의 vault에 있는 고객사·프로젝트 이름을 쓰세요.")
            return f"[[{path.rsplit('/', 1)[-1].removesuffix('.md')}]]"
        try:
            return parse_when(value)
        except ValueError:
            raise NoteError("bad_unsure", f"날짜가 아닙니다: {value}", fix="YYYY-MM-DD 또는 YYYY-MM-DDTHH:MM으로 적으세요.") from None

    def add_asks(self, out: dict[str, Any], rel: str, new: list[Ask], *, replace: bool = False) -> None:
        """저장한 뒤 질문을 남긴다. replace면 AI가 남긴 예전 질문을 새것으로 바꾼다. 고쳐서 없어진 질문은 닫고,
        처음 보는 위험한 명령은 서버가 질문으로 올린다. 잠금 안에서 부른다."""
        _, full = self._resolve(rel)
        note = Note.parse(full.read_text(encoding="utf-8"))
        number = note.properties.get("number")
        if not number or rel.split("/", 1)[0] in READ_ONLY_FOLDERS | SEALED_FOLDERS:
            return
        asks = self.asks.load(number)
        was = [(a.id, a.done) for a in asks]
        now = self._now().isoformat(timespec="seconds")
        for a in asks:
            if not a.done and ((replace and a.kind != RISKY) or not still_there(a, note)):
                a.done, a.by = now, "AI"
        known = {(a.question, a.text) for a in asks if not a.done or a.answer}
        asks += [a for a in new if (a.question, a.text) not in known and still_there(a, note)]
        if note.properties.get("type") != "task" and note.properties.get("status") == "draft":
            asked = {x for a in asks if a.kind == RISKY and (a.answer or not a.done) for x in a.lines}
            hits = [h for h in risky_commands(note.body) if h["text"] not in asked]
            if hits:
                asks.append(Ask(uuid.uuid4().hex[:10], now, "서버", RISKY, "그대로 따라 쳐도 되는 명령인가요?",
                                " · ".join(dict.fromkeys(w for h in hits for w in h["why"])),
                                lines=list(dict.fromkeys(h["text"] for h in hits))))
        if was != [(a.id, a.done) for a in asks]:
            self.asks.save(number, asks)
        n = sum(not a.done for a in asks)
        if n:
            out["unsure"] = n
            out["unsure_message"] = f"헷갈린 곳 {n}개를 승인 화면의 'AI 보정'에 올렸습니다. 사용자에게 알려 주세요."

    def unsure_hint(self, out: dict[str, Any], names: list[str], given: bool) -> None:
        """녹음과 스크립트가 다르게 적힌 자료를 정리하면서 헷갈린 곳을 하나도 적지 않았으면 결과로 알린다."""
        if given:
            return
        for name in names:
            rel = self.index.path_of(name) or ""
            if rel.startswith(INBOX + "/") and f"## {DIFF_SECTION}" in (self.root / rel).read_text(encoding="utf-8"):
                out["unsure_hint"] = (f"원본에 '{DIFF_SECTION}'이 있습니다. 그중 이 노트에 적은 이름·숫자·날짜가 확실하지 않으면 "
                                      "edit_draft나 update_task의 unsure로 알려 주세요.")
                return

    # --- 사람이 답한다 ---
    def open_asks(self) -> dict[str, list[Ask]]:
        """노트 경로 → 아직 답하지 않은 질문. 노트나 질문이 바뀌었을 때만 다시 읽는다."""
        key = (self.index.version(), self.asks.signature())
        if self._asks_cache[0] == key:
            return self._asks_cache[1]
        paths = {r[1]: r[0] for r in self.index.numbers()}
        out: dict[str, list[Ask]] = {}
        for number in self.asks.numbers():
            rel = paths.get(number)
            todo = [a for a in self.asks.load(number) if not a.done] if rel else []
            if not todo:
                continue
            try:
                note = Note.parse((self.root / rel).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            todo = [a for a in todo if still_there(a, note)]
            if todo:
                out[rel] = todo
        self._asks_cache = (key, out)
        return out

    def ask_groups(self) -> list[dict[str, Any]]:
        """승인 화면의 'AI 보정' 목록. 여러 노트의 같은 질문은 하나로 묶는다. 오래 기다린 것부터."""
        groups: dict[tuple, dict[str, Any]] = {}
        for rel, asks in self.open_asks().items():
            meta = self.index.get_meta(rel) or {}
            for a in asks:
                g = groups.setdefault(a.key(), {"ask": a, "notes": []})
                g["notes"].append({"path": rel, "number": meta.get("number"), "ref": f"{meta.get('number')}:{a.id}",
                                   "title": rel.rsplit("/", 1)[-1].removesuffix(".md")})
        return sorted(groups.values(), key=lambda g: g["ask"].at)

    def waiting_ai(self) -> list[dict[str, Any]]:
        """사람이 적은 의견을 AI가 아직 반영하지 않은 노트(수집함 제외)."""
        counts = self.reviews.open_counts()
        return [{"path": r[0], "number": r[1], "title": r[0].rsplit("/", 1)[-1].removesuffix(".md")}
                for r in self.index.numbers()
                if r[1] in counts and r[0].split("/", 1)[0] not in READ_ONLY_FOLDERS | SEALED_FOLDERS]

    def answer_asks(self, agent: Agent, refs: list[str], action: str, value: str = "") -> dict[str, Any]:
        """사람이 질문에 답한다. refs는 '노트 번호:질문 id' 목록.
        action: pick(value를 그 자리에 넣음) · keep(지금 적힌 것이 맞음) · ai(value를 의견으로 남겨 AI가 고치게 함).
        남은 질문이 없으면 노트가 검증됨이 된다(일정 제외)."""
        agent.require("full")
        value = value.strip()
        if action not in ("pick", "keep", "ai"):
            raise NoteError("bad_action", "알 수 없는 답입니다.")
        if action != "keep" and not value:
            raise NoteError("bad_request", "답을 적어 주세요.")
        if action == "pick" and ("\n" in value or len(value) > 200):
            raise NoteError("bad_request", "그 자리에 넣을 말은 한 줄로 적어 주세요. 길게 적으려면 'AI에게 맡기기'를 누르세요.")
        batch, done, first, last = uuid.uuid4().hex[:12], 0, "", None
        with self._write_lock():
            self.index.sync()
            for ref in dict.fromkeys(refs):
                number, _, aid = ref.partition(":")
                try:
                    rel = self._answer_one(agent, int(number), aid, action, value, batch)
                except (NoteError, ValueError) as e:  # 그사이 처리됐거나 넣을 수 없는 노트는 건너뛰고 알린다
                    last = e
                    continue
                done, first = done + 1, first or rel
        if not done:
            raise last if last is not None and not isinstance(last, ValueError) else NoteError("not_found", "이미 답한 질문입니다.")
        return {"ok": True, "batch": batch, "done": done, "skipped": len(set(refs)) - done, "path": first}

    def _answer_one(self, agent: Agent, number: int, aid: str, action: str, value: str, batch: str) -> str:
        asks = self.asks.load(number)
        ask = next((a for a in asks if a.id == aid and not a.done), None)
        if ask is None:
            raise NoteError("not_found", "이미 답한 질문입니다.")
        rel, full = self._resolve(self.path_of_ref(str(number)))
        self._writable(rel)
        self.guard_work(rel, agent)
        text = full.read_text(encoding="utf-8")
        note, old = Note.parse(text), Note.parse(text)
        if action == "pick":
            if ask.property:
                note.properties[ask.property] = self._ask_property(ask.property, value)
            elif ask.text:
                summary = note.properties.get("summary")
                if isinstance(summary, str):
                    note.properties["summary"] = put(summary, ask, value)
                changed = Note.parse("\n" + put(note.body, ask, value))
                note.lead, note.sections = changed.lead, changed.sections
                for a in asks:  # 같은 문장을 가리키는 다른 질문이 자리를 잃지 않게
                    if a is not ask and not a.done and a.context:
                        a.context = put(a.context, ask, value)
            else:
                raise NoteError("bad_request", "넣을 자리가 정해지지 않은 질문입니다. 'AI에게 맡기기'를 누르세요.")
        now = self._now().isoformat(timespec="seconds")
        edited = note.render() != old.render()
        ask.done, ask.by, ask.answer, ask.batch = now, agent.name, value or "맞아요", batch
        if action == "ai":
            self._add_comment(rel, full, agent.name, f"{ask.question} → {value}", now)
        rest = [a for a in asks if not a.done and still_there(a, note)]
        if (not rest and not pending(self.reviews.load(number, rel)) and note.properties.get("status") == "draft"
                and note.properties.get("type") != "task"):
            note.properties["status"] = "verified"
        if note.render() != old.render():
            had = {(e.code, e.message) for e in self.problems(old)}
            new = [e for e in self.problems(note) if (e.code, e.message) not in had]
            if new:
                raise new[0]
            note.properties["updated"] = now
            said = " ".join(ask.answer.split())[:60]
            ask.after = self._write(rel, full, note.render(), agent, f"AI 보정: {rel} ({said})", stamp_by=edited)
        else:
            ask.after = version_hash(text.encode("utf-8"))
        for a in asks:
            a.before = ""  # 되돌리기는 마지막 답 하나만
        ask.before = text
        self.asks.save(number, asks)
        return rel

    def undo_answer(self, agent: Agent, batch: str) -> int:
        """방금 한 답을 되돌리고 질문을 다시 연다. 되돌린 노트 수."""
        agent.require("full")
        n = 0
        with self._write_lock():
            for number in self.asks.numbers() if batch else []:
                asks = self.asks.load(number)
                ask = next((a for a in asks if a.batch == batch and a.before), None)
                if ask is None:
                    continue
                try:
                    rel, full = self._resolve(self.path_of_ref(str(number)))
                    now = full.read_bytes()
                except (NoteError, OSError):
                    continue
                if version_hash(now) != ask.after:
                    continue
                if now.decode("utf-8") != ask.before:
                    self._write(rel, full, ask.before, agent, f"AI 보정 되돌림: {rel}", stamp_by=False)
                log = self.reviews.load(number, rel)
                mine = [e for e in log if not (e.kind == "comment" and e.at == ask.done and e.who == ask.by)]
                if len(mine) != len(log):
                    self.reviews.save(number, rel, mine)
                ask.done = ask.by = ask.answer = ask.batch = ask.before = ask.after = ""
                self.asks.save(number, asks)
                n += 1
        if not n:
            raise NoteError("conflict", "그 뒤에 노트가 바뀌어 여기서 되돌릴 수 없습니다. 노트의 '작성·수정 이력'에서 되돌려 주세요.")
        return n

    def answered(self, batch: str) -> tuple[Ask, list[str]] | None:
        """방금 답한 묶음의 질문과 노트 경로들(답한 뒤 알림 줄)."""
        paths = {r[1]: r[0] for r in self.index.numbers()}
        found: tuple[Ask, list[str]] | None = None
        for number in self.asks.numbers() if batch else []:
            for a in self.asks.load(number):
                if a.batch == batch and a.before and number in paths:
                    found = (found[0] if found else a, [*(found[1] if found else []), paths[number]])
        return found

    def close_asks(self, number: int | None, by: str) -> None:
        """사람이 노트 전체를 확인했으면 남은 질문도 맞다고 본다."""
        asks = self.asks.load(number)
        todo = [a for a in asks if not a.done]
        for a in todo:
            a.done, a.by, a.answer = self._now().isoformat(timespec="seconds"), by, "맞아요"
        if todo:
            self.asks.save(number, asks)
