"""확인 대기: 넣은 자료를 로컬 AI가 1차로 정리해 두고, 사람이 훑어본 뒤 '정리'를 눌러야 외부 AI에게 열린다.

- 수집함 노트는 status가 check(확인 대기)로 들어온다. 그동안 MCP(외부 AI)는 찾지도 읽지도 못한다(core.schema.UNCHECKED).
- 1차 정리(제목·요약·종류·프로젝트·할 일·지시)는 로컬 AI가 가린 사본만 보고 만들어 원본 폴더의 `.check/<열쇠>.json`에 둔다.
  PC가 꺼져 있으면 비워 두고, 켜지면 채운다. 비어 있어도 사람은 정리를 누를 수 있다.
- '정리'를 누르면 노트 맨 앞에 '확인한 내용'을 넣고 status를 new로 바꾼다. 요청문은 화면이 복사해 준다.
- 사람이 고친 글도 노트와 같은 번호로 가린다. '더 가리기'는 노트·1차 정리·파일 이름을 함께 가리고 비밀 노트에 적는다.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
import threading
from datetime import date, datetime
from pathlib import Path, PurePosixPath

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from ..core.errors import NoteError
from ..core.note import link_targets, version_hash
from ..core.schema import CHECK, INBOX
from ..masking.llm import CheckFailed
from ..masking.mask import KIND_KO, TOKEN, _bounded, norm
from ..masking.private import UNSORTED
from .secrets import _atomic_json, _dump, _split

SECTION = "확인한 내용"
SECTION_NOTE = "사용자가 훑어보고 정리를 맡긴 것. 요약은 로컬 AI가 만들어 틀릴 수 있으니 원문과 다르면 원문을 따름"
SHOW = 30  # 한 번에 보이는 카드 수
TRIES = 3
FIELDS = ("title", "kind", "project", "todos", "order")
MASK_KINDS = ("password", "ip", "account", "id", "key")
ASK = ("NeuroNote 수집함의 {n} 노트를 정리해 줘. get_guidelines를 먼저 읽고, 각 노트의 '확인한 내용'에 적힌 "
       "제목·종류·프로젝트·할 일·지시를 따라 노트와 일정 초안을 만들어 줘. 끝나면 만든 것을 번호와 함께 짧게 알려 줘.")
_SECTION_RX = re.compile(rf"\A## {SECTION}\n.*?(?=^## |\Z)", re.S | re.M)
_BAD_NAME = re.compile(r"[\[\]|#^\\/:*?\"<>]")


def _one(v, n: int) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n].strip()


def _hide_rx(value: str) -> re.Pattern:
    """사람이 가리라고 한 값. 낱말 경계가 맞지 않거나 대소문자가 달라도 가린다."""
    return re.compile(_bounded(value).pattern + "|" + re.escape(value), re.I)


def _hide(text: str, value: str, ph: str) -> tuple[str, int]:
    """(가린 글, 가린 곳 수). 이미 가린 자리(비밀 노트 이름)는 건드리지 않는다."""
    rx, out, pos, n = _hide_rx(value), [], 0, 0
    for m in [*TOKEN.finditer(text), None]:
        part, k = rx.subn(f"<{ph}>", text[pos:m.start() if m else len(text)])
        n += k
        out += [part, m.group(0) if m else ""]
        pos = m.end() if m else 0
    return "".join(out), n


def key_of(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


class CheckDesk:
    """IntakeApp에 섞어 쓴다(flow, vault, raw, checker, _submit_lock)."""

    _pc_off = False

    # --- 1차 정리 저장 ---
    def _card_path(self, raw: str) -> Path:
        return self.raw / ".check" / f"{key_of(raw)}.json"

    def _card(self, raw: str) -> dict:
        try:
            d = json.loads(self._card_path(raw).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}
        return {"ai": "", "title": "", "summary": [], "kind": "", "project": "", "projects": [], "todos": [], "order": "",
                "sender": "", "channel": "", "edited": [], "masks": [], "tries": 0, "confirmed": "", "by": "", **d}

    def _save_card(self, raw: str, card: dict) -> None:
        _atomic_json(self._card_path(raw), card)

    @staticmethod
    def _each_text(card: dict, fn) -> None:
        """1차 정리 안의 글마다 fn을 적용한다."""
        for k in ("title", "order", "sender"):
            card[k] = fn(card[k])
        card["summary"] = [fn(x) for x in card["summary"]]
        card["todos"] = [{**t, "text": fn(t["text"])} for t in card["todos"]]

    def _check_notes(self) -> list[tuple[str, str, dict, str]]:
        """확인 대기 노트 (경로, 전체 글, 속성, 본문). 최근에 넣은 것 먼저."""
        self.vault.maybe_sync()
        out = []
        for m in self.vault.index.list(folder=INBOX):
            if m["status"] != CHECK:
                continue
            try:
                text = (self.vault.root / m["path"]).read_text(encoding="utf-8")
            except OSError:
                continue
            _, props, body = _split(text)
            if props.get("status") == CHECK and props.get("raw"):
                out.append((m["path"], text, props, body))
        return sorted(out, key=lambda x: str(x[2].get("created") or ""), reverse=True)

    @staticmethod
    def _plain_name(rel: str) -> str:
        """제목을 아직 짓지 못했을 때 보일 이름: 파일 이름에서 앞의 날짜를 뺀 것."""
        return re.sub(r"^(\d{4}-\d\d-\d\d \d{4}|이관) ", "", PurePosixPath(rel).stem)

    def _find_check(self, key: str) -> tuple[str, str, dict, str] | None:
        return next((x for x in self._check_notes() if key_of(str(x[2]["raw"])) == key), None)

    # --- 처리(process)와 이어지는 곳 ---
    def _mask_again(self, raw: str, masker, text: str) -> str:
        """원본부터 다시 가릴 때, 사람이 '더 가리기'로 가린 값도 빠짐없이 가린다."""
        return self._mask_with(self._card(raw)["masks"], masker, text)

    @staticmethod
    def _mask_with(masks: list, masker, text: str) -> str:
        for kind, value in masks:
            if _hide_rx(value).search(TOKEN.sub(" ", text)):
                text, n = _hide(text, value, masker.placeholder(kind, value))
                masker.counts[kind] = masker.counts.get(kind, 0) + n
        return text

    def _recard(self, raw: str, masker, *, fresh: bool) -> str:
        """원본부터 다시 가리면 자리 번호가 바뀐다. 1차 정리의 번호도 맞추고, 이미 확인한 노트면 다시 넣을 '확인한 내용'을 돌려준다.
        fresh: 받아쓰기가 새로 들어와 내용이 늘었다(사람이 다시 확인한다)."""
        if not self._card_path(raw).exists():
            return ""
        card, old = self._card(raw), self.flow.load_mapping(raw) or {}

        def renumber(text: str) -> str:
            def sub(m: re.Match) -> str:
                kv = old.get(m.group(2) or m.group(3))
                return f"<{masker.placeholder(*kv)}>" if kv else m.group(0)
            return TOKEN.sub(sub, text)

        self._each_text(card, renumber)
        if fresh or not card["confirmed"]:
            card.update(ai="", tries=0, confirmed="", by="")
        self._save_card(raw, card)
        return self._section(card) if card["confirmed"] else ""

    def _section(self, card: dict) -> str:
        lines = [f"- 제목: {card['title']}" if card["title"] else "",
                 f"- 종류: {card['kind']}" if card["kind"] else "",
                 f"- 프로젝트: [[{card['project']}]]" if card["project"] else "",
                 f"- 보낸 사람: {card['sender']}" if card["sender"] else ""]
        if card["summary"]:
            lines += ["- 요약", *(f"  - {x}" for x in card["summary"])]
        if card["todos"]:
            lines += ["- 할 일", *(f"  - {t['text']}" + (f" (기한 {t['due']})" if t.get("due") else "") for t in card["todos"])]
        elif "todos" in card["edited"]:
            lines.append("- 할 일: 없음(사용자가 뺌)")
        if card["order"]:
            lines.append(f"- 지시: {card['order']}")
        return f"## {SECTION}\n\n{SECTION_NOTE}\n\n" + "\n".join(x for x in lines if x)

    # --- 로컬 AI 1차 정리 ---
    def _kinds(self) -> list[tuple[str, str]]:
        """(화면 이름, 쓸 때). 고객사·제품 같은 '대상'은 자료 하나로 만드는 것이 아니라 뺀다."""
        return [(t.label, t.when) for t in self.vault.templates.all().values() if t.kind != "대상"]

    def _projects(self) -> list[str]:
        return [p["title"] for p in self.vault.index.list(type="project")]

    def _fill(self, card: dict, got: dict, text: str, props: dict) -> None:
        """모델의 답에서 믿을 수 있는 것만 담는다. 사람이 고친 칸은 두고, 목록에 없는 이름과 본문에 없는 사람·지시는 버린다."""
        def put(k: str, v) -> None:
            if k not in card["edited"]:
                card[k] = v

        def words(v, n: int) -> str:
            return _one(v if isinstance(v, str) else "", n)

        flat = re.sub(r"\s+", " ", text)
        put("title", _one(re.sub(r"[\[\]|#^]", " ", words(got.get("title"), 80)), 60))
        put("kind", got.get("kind") if got.get("kind") in {k for k, _ in self._kinds()} else "")
        given = "".join(link_targets(props.get("project"))[:1])
        known, names = self._projects(), got.get("projects")
        cand = [p for p in dict.fromkeys(x for x in names if isinstance(x, str)) if p in known][:4] if isinstance(names, list) else []
        card["projects"] = [] if given else cand
        put("project", given or (cand[0] if len(cand) == 1 else ""))
        todos = []
        for t in got.get("todos") if isinstance(got.get("todos"), list) else []:
            if isinstance(t, dict) and (w := words(t.get("text"), 120)):
                due = words(t.get("due"), 10)
                try:
                    date.fromisoformat(due)
                except ValueError:
                    due = ""
                todos.append({"text": w, "due": due})
        put("todos", todos[:8])
        order = words(got.get("instruction"), 500)
        # 짧은 메모는 이미 '지시'로 들어 있다
        put("order", order if order and order in flat and "\n## 지시\n" not in f"\n{text}" else "")
        card["summary"] = [w for x in (got.get("summary") if isinstance(got.get("summary"), list) else [])
                           if (w := words(x, 160))][:3]
        sender = words(got.get("sender"), 30)
        card["sender"] = sender if sender and sender in flat else ""
        card["channel"] = got.get("channel") if got.get("channel") in ("메일", "통화", "메신저", "회의", "문서", "메모") else ""

    def check_run(self) -> int:
        """비어 있는 1차 정리를 채운다. PC가 꺼져 있으면 그대로 두고 다음에 한다. 채운 건수."""
        if not self.checker:
            return 0
        todo = [x for x in self._check_notes() if (c := self._card(str(x[2]["raw"])))["ai"] == "" and c["tries"] < TRIES]
        if not todo:
            self._pc_off = False
            return 0
        self._pc_off = not self.checker.ping()
        if self._pc_off:
            return 0
        n = 0
        for rel, _, props, _ in todo:
            raw = str(props["raw"])
            with self._submit_lock:
                card = self._card(raw)
                card["tries"] += 1  # 되풀이해서 막히지 않게 먼저 적는다
                self._save_card(raw, card)
            try:
                if props.get("ai_check") == "failed" and not raw.startswith("import/"):
                    # PC가 꺼져 있을 때 들어온 것: 가리기부터 다시 한다(통째로 핵심 로직이면 비밀 노트로 옮겨진다)
                    if self.recheck_inbox(str(props.get("author") or "note-server"), rel).get("kind") == "logic":
                        self._card_path(raw).unlink(missing_ok=True)
                        continue
                    with self._submit_lock:  # 다시 가리면 처음부터 세므로 되돌린다
                        self._save_card(raw, {**self._card(raw), "tries": card["tries"]})
                text = (self.vault.root / rel).read_text(encoding="utf-8")
                _, now, body = _split(text)
                if now.get("ai_check") == "failed":
                    raise CheckFailed("가리기 검사가 끝나지 않음")
                plain = self.flow._plain(body)
                got = self.checker.digest(plain, self._kinds(), self._projects(), str(now.get("created") or "")[:10])
                with self._submit_lock:
                    if (self.vault.root / rel).read_text(encoding="utf-8") != text:
                        raise CheckFailed("그사이 노트가 바뀜")  # 번호가 달라졌을 수 있어 다시 한다
                    card = self._card(raw)
                    self._fill(card, got, plain, now)
                    masker = self.flow.masker()  # 모델은 가린 사본만 보지만, 답에 값이 섞여도 남지 않게
                    masker.seed(self.flow.load_mapping(raw) or {})
                    self._each_text(card, lambda s, m=masker: self._mask_with(card["masks"], m, s))
                    card["ai"] = "ok"
                    self._save_card(raw, card)
                n += 1
            except (CheckFailed, NoteError, OSError) as e:
                print(f"1차 정리 실패({raw}): {type(e).__name__}: {e}", flush=True)
                if not self.checker.ping():  # 도중에 꺼졌다: 시도한 것으로 치지 않는다
                    with self._submit_lock:
                        card = self._card(raw)
                        card["tries"] = max(0, card["tries"] - 1)
                        self._save_card(raw, card)
                    self._pc_off = True
                    break
        return n

    def start_check(self, every: float = 60):
        def loop():
            while not self.gone.is_set():
                try:
                    self.check_run()
                except Exception as e:  # noqa: BLE001 일꾼은 죽지 않는다
                    print(f"1차 정리 오류: {type(e).__name__}: {e}", flush=True)
                self._check_kick.wait(every)
                self._check_kick.clear()

        t = threading.Thread(target=loop, name=f"note-check-{self.space}", daemon=True)
        self._workers.append(t)
        t.start()
        return t

    # --- 사람이 하는 일 ---
    def check_approve(self, user: str, keys: list[str]) -> list[str]:
        """고른 것을 정리할 수 있게 연다. 노트 번호("#88") 목록을 돌려준다."""
        out = []
        for key in dict.fromkeys(keys):
            with self._submit_lock:
                found = self._find_check(key)
                if not found:
                    continue
                rel, text, props, body = found
                raw = str(props["raw"])
                card, now = self._card(raw), datetime.now(self.tz).isoformat(timespec="seconds")
                card.update(confirmed=now, by=user)
                props.update(status="new", confirmed=now, confirmed_by=user)
                if card["project"]:
                    props["project"] = f"[[{card['project']}]]"
                props["summary"] = card["title"] or self._plain_name(rel)
                body = f"{self._section(card)}\n\n{_SECTION_RX.sub('', body).lstrip()}"
                new = self.flow.render(f"---\n{_dump(props)}\n---\n\n{body}", self.flow.load_mapping(raw) or {}, inbox=True)
                if not self.vault.system_write(rel, new, user, f"수집함 확인: {rel}", expect=version_hash(text.encode())):
                    continue
                self._save_card(raw, card)
                out.append(f"#{self.vault.ref_of(rel)}")
        return out

    def check_drop(self, user: str, key: str) -> bool:
        from ..core.vault import Agent

        with self._submit_lock:
            found = self._find_check(key)
            if not found:
                return False
            self.vault.delete(Agent(user, "full"), note=found[0], reason="확인 대기에서 버림")
            self._card_path(str(found[2]["raw"])).unlink(missing_ok=True)
        return True

    def check_edit(self, user: str, key: str, form: dict) -> None:
        """form: title, kind, project, order, todos(남긴 할 일 번호), mask(더 가릴 값), mask_kind."""
        with self._submit_lock:
            found = self._find_check(key)
            if not found:
                raise NoteError("not_found", "이미 정리했거나 버린 자료예요.")
            rel, text, props, body = found
            raw = str(props["raw"])
            card, before = self._card(raw), self._card(raw)
            masker = self.flow.masker()
            masker.seed(self.flow.load_mapping(raw) or {})
            value, new_rel = str(form.get("mask") or "").strip(), rel
            card["title"] = _one(re.sub(r"[\[\]|#^]", " ", form.get("title") or ""), 60)
            if not before["title"] and card["title"] == self._plain_name(rel):
                card["title"] = ""  # 화면에 임시로 보인 파일 이름이다. AI가 제목을 지을 수 있게 비워 둔다
            card["order"] = _one(form.get("order"), 500)
            card["kind"] = form.get("kind") if form.get("kind") in {k for k, _ in self._kinds()} else ""
            card["project"] = form.get("project") if form.get("project") in self._projects() else ""
            keep = set(form.get("todos") or [])
            card["todos"] = [t for i, t in enumerate(card["todos"]) if str(i) in keep]
            if value:
                kind = form.get("mask_kind") if form.get("mask_kind") in MASK_KINDS else "password"
                if len(value) < 2 or "\n" in value or TOKEN.search(value):
                    raise NoteError("bad_request", "가릴 값을 두 글자 이상, 한 줄로 적어 주세요.")
                rx = _hide_rx(value)
                stem = PurePosixPath(rel).stem
                if not (rx.search(self.flow._plain(body)) or rx.search(stem)):
                    raise NoteError("bad_request", "이 자료에 그 값이 없어요. 원문에 적힌 글자 그대로 적어 주세요.")
                if norm(value) in self.private.excluded():
                    raise NoteError("bad_request", "전에 비밀이 아니라고 뺀 값이에요. 비밀 작업실의 제외 목록에서 다시 비밀로 바꿔 주세요.")
                ph = masker.placeholder(kind, value)
                body, hits = _hide(body, value, ph)
                props["masked"] = int(props.get("masked") or 0) + hits
                self._each_text(card, lambda s: _hide(s, value, ph)[0])
                card["masks"].append([kind, value])
                if isinstance(props.get("original"), str):
                    props["original"] = _hide(props["original"], value, ph)[0]
                if rx.search(stem):
                    name, _ = self._unique_inbox(re.sub(r"\s+", " ", _BAD_NAME.sub(" ", rx.sub(" ", stem))).strip() or "수집")
                    new_rel = f"{INBOX}/{name}.md"
            self._each_text(card, lambda s: self._mask_with(card["masks"], masker, masker.mask(s)))
            card["edited"] = sorted({*card["edited"], *(k for k in FIELDS if card[k] != before[k])})
            self.flow.resolve(masker.new_values(), body, f"[[{PurePosixPath(new_rel).stem}]]", use_ai=False)
            mapping = {**(self.flow.load_mapping(raw) or {}), **masker.mapping}
            self.flow.save_mapping(raw, mapping)
            new = self.flow.render(f"---\n{_dump(props)}\n---\n\n{body}", mapping, inbox=True)
            if value:
                if new_rel != rel:
                    self.vault.rename_inbox(user, rel, new_rel)
                self.vault.system_write(new_rel, new, user, f"수집함 더 가림: {new_rel}", expect=None)
            self._save_card(raw, card)

    # --- 화면 ---
    def check_html(self, csrf: str, notice: str = "") -> str:
        """알림 화면의 '확인 대기' 구획."""
        esc = html.escape
        notes = self._check_notes()
        if not notes:
            return (f'<div id="ckbox" data-n="0">{notice}<p class="none">확인할 자료가 없어요.</p></div>')
        kinds, projects, live, cards = [k for k, _ in self._kinds()], sorted(self._projects()), False, []
        for rel, _, props, body in notes[:SHOW]:
            raw = str(props["raw"])
            key, c = key_of(raw), self._card(raw)
            title = c["title"] or self._plain_name(rel)
            when = ""
            try:
                d = datetime.fromisoformat(str(props.get("created")))
                when = f"{d.month}월 {d.day}일 {d:%H:%M}"
            except ValueError:
                pass
            why, pills = "", []
            if c["ai"] == "ok":
                if c["kind"]:
                    pills.append((c["kind"], ""))
                if c["project"]:
                    pills.append((c["project"], ""))
                elif c["projects"]:
                    pills.append(("프로젝트 확인 필요", "need"))
                if c["todos"]:
                    pills.append((f"할 일 {len(c['todos'])}건", ""))
            elif not self.checker or self._pc_off or (props.get("ai_check") == "failed" and c["tries"] < TRIES):
                pills.append(("AI 검사 전", "need"))
                why = ("PC가 꺼져 있어 요약하지 못했어요. PC가 켜지면 자동으로 채워요." if self.checker
                       else "로컬 AI가 연결되지 않아 규칙으로만 가렸어요.")
            elif c["tries"] >= TRIES:
                pills.append(("요약 실패", "need"))
                why = "로컬 AI가 요약하지 못했어요. 원문을 보고 정리해 주세요."
            else:
                live = True
                pills.append(("요약하는 중", "need"))
            hid: dict[str, int] = {}
            seen = {m.group(2) or m.group(3) for m in TOKEN.finditer(self.flow._plain(body))}
            for ph, kv in (self.flow.load_mapping(raw) or {}).items():
                if kv and ph in seen:
                    hid[KIND_KO.get(kv[0], kv[0])] = hid.get(KIND_KO.get(kv[0], kv[0]), 0) + 1
            total = sum(hid.values())
            pills.append((f"가린 값 {total}개", "sec") if total else ("가린 값 없음", ""))
            tags = "".join(f'<span class="pill {k}">{esc(t)}</span>' for t, k in pills)
            src = " · ".join(esc(x) for x in (c["channel"], c["sender"], when) if x)
            ls = f'<ul class="pts">{"".join(f"<li>{esc(x)}</li>" for x in c["summary"])}</ul>' if c["summary"] else ""

            def opts(items: list[str], cur: str, none: str) -> str:
                return f'<option value="">{none}</option>' + "".join(
                    f'<option{" selected" if x == cur else ""}>{esc(x)}</option>' for x in items)

            need = c["projects"] and not c["project"]
            todos = "".join(
                f'<div class="todo"><input type="hidden" name="todo" value="{i}"><span>{esc(t["text"])} '
                f'<small>{"기한 " + esc(t["due"]) if t.get("due") else "기한 없음"}</small></span>'
                '<button type="button" class="linkbtn" data-ck="untodo">빼기</button></div>' for i, t in enumerate(c["todos"]))
            hidden = " · ".join(f'<span class="pill sec">{esc(k)}</span> {n}개' for k, n in hid.items()) or "없음"
            edit = f"""<form class="ed" hidden data-id="{key}"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="action" value="edit"><input type="hidden" name="id" value="{key}">
<label for="t{key}">제목</label><input id="t{key}" name="title" maxlength="60" value="{esc(title)}">
<label for="k{key}">종류</label><select id="k{key}" name="kind">{opts(kinds, c["kind"], "AI가 판단")}</select>
<label for="p{key}">프로젝트</label><select id="p{key}" name="project"{' class="need"' if need else ""}>{opts([*c["projects"], *(p for p in projects if p not in c["projects"])], c["project"], "골라 주세요(비우면 AI가 판단)" if need else "정하지 않음")}</select>
{f'<span class="l">할 일</span><div>{todos}</div>' if todos else ""}
<label for="o{key}">덧붙일 지시</label><input id="o{key}" name="order" maxlength="500" value="{esc(c["order"])}" placeholder="예: 기존 #84 노트에 합쳐 줘">
<span class="l">가린 값</span><div>{hidden}</div>
<label for="m{key}">더 가리기</label><div class="mk"><input id="m{key}" name="mask" autocomplete="off" placeholder="원문에 적힌 값 그대로"><select name="mask_kind" aria-label="가릴 값의 종류">{"".join(f'<option value="{k}">{KIND_KO[k]}</option>' for k in MASK_KINDS)}</select></div>
<p class="cerr" role="alert" hidden></p><div class="do"><button class="linkbtn"><b>고친 내용 저장</b></button><button type="button" class="linkbtn mut" data-ck="edit">접기</button></div></form>"""
            cards.append(
                f'<div class="ckc" data-id="{key}"><input type="checkbox" value="{key}" data-no="#{esc(str(self.vault.ref_of(rel)))}" aria-label="{esc(title)} 고르기">'
                f'<div><h3>{esc(title)}</h3><div class="src">{src}</div>{ls}<div class="tags">{tags}</div>'
                + (f'<p class="why">{why}</p>' if why else "")
                + '<div class="do"><button type="button" class="linkbtn" data-ck="edit">고치기</button>'
                '<button type="button" class="linkbtn" data-ck="orig">원문 보기</button>'
                f'<button type="button" class="linkbtn mut" data-ck="drop">버리기</button></div><pre class="orig" hidden></pre>{edit}</div></div>')
        more = f'<p class="none">나머지 {len(notes) - SHOW}건은 위의 것을 처리하면 이어서 나와요.</p>' if len(notes) > SHOW else ""
        return (f'<div id="ckbox" data-n="{len(notes)}" data-csrf="{csrf}" data-ask="{esc(ASK)}"{" data-live" if live else ""}>'
                f'<div class="ckh"><span>훑어보고 맞으면 정리를 눌러 주세요. 누르기 전에는 외부 AI가 볼 수 없어요.</span>'
                f'<button type="button" class="linkbtn" data-ck="all">모두 고르기</button></div>{notice}{"".join(cards)}{more}'
                '<div class="ckbar"><span><b>0건</b> 고름</span><button type="button" class="ckgo" data-ck="go" disabled>정리</button></div></div>')

    @staticmethod
    def _asked(nums: list[str]) -> str:
        """정리를 누른 뒤: 요청문을 붙여 넣으라는 안내."""
        ask = html.escape(ASK.format(n=", ".join(nums)))
        return (f'<div class="okbox asked"><b>요청문을 AI에 붙여 넣어 주세요.</b> <span class="cpmsg">Claude나 ChatGPT의 새 대화면 돼요.</span>'
                f'<textarea readonly rows="3" aria-label="요청문">{ask}</textarea>'
                f'<button type="button" class="linkbtn" data-copy="{ask}">요청문 복사</button></div>')

    def ready_rows(self) -> tuple[list[str], list[tuple[str, str]]]:
        """확인을 마치고 AI를 기다리는 수집함 노트: 번호 목록, (제목, 주소)."""
        nums, rows = [], []
        for m in self.vault.index.list(folder=INBOX):
            if m["status"] == "new":
                ref = self.vault.ref_of(m["path"])
                name = (self.vault.index.get_meta(m["path"]) or {}).get("summary") or m["title"]
                nums.append(f"#{ref}")
                rows.append((name, f"/notes/n/{ref}"))
        return nums, rows

    async def check(self, request: Request) -> Response:
        user = self._user(request)
        if not user:
            return PlainTextResponse("login required", status_code=401)
        csrf = self._desk_csrf(request)
        head = {"Cache-Control": "no-store"}
        if request.method == "GET":
            if key := request.query_params.get("orig"):
                found = await run_in_threadpool(self._find_check, key)
                if not found:
                    return PlainTextResponse("이미 정리했거나 버린 자료예요.", status_code=404, headers=head)
                return PlainTextResponse(self.flow._plain(found[3]).strip(), headers=head)
            return HTMLResponse(await run_in_threadpool(self.check_html, csrf), headers=head)
        form = await request.form()
        if not hmac.compare_digest(str(form.get("csrf", "")), csrf):
            return JSONResponse({"error": "요청이 만료됐어요. 새로고침해 주세요."}, status_code=403)
        action, ids, notice = str(form.get("action", "")), [str(x) for x in form.getlist("id")], ""
        try:
            if action == "approve":
                nums = await run_in_threadpool(self.check_approve, user.username, ids)
                notice = self._asked(nums) if nums else '<p class="flash err">이미 정리했거나 버린 자료예요.</p>'
            elif action == "drop" and ids:
                if await run_in_threadpool(self.check_drop, user.username, ids[0]):
                    notice = '<p class="flash">버렸어요. 30일 안에 <a href="/notes/trash">휴지통</a>에서 되돌릴 수 있어요.</p>'
            elif action == "edit" and ids:
                data = {k: str(form.get(k) or "") for k in ("title", "kind", "project", "order", "mask", "mask_kind")}
                await run_in_threadpool(self.check_edit, user.username, ids[0], {**data, "todos": [str(x) for x in form.getlist("todo")]})
        except NoteError as e:
            return JSONResponse({"error": e.message}, status_code=400)
        return HTMLResponse(await run_in_threadpool(self.check_html, csrf, notice), headers=head)
