"""볼트 서비스: 모든 입구(MCP, 이후 REST·CLI)가 공유하는 읽기·쓰기 로직."""

from __future__ import annotations

import fcntl
import os
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date as date_type
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo

from . import progress
from .actors import AI_OLD, SYSTEM_ACTORS, actor_of, stamp, what_of
from .asks import ASK_DIR, AskMixin, AskStore, words_of
from .checks import check_note, check_title, note_too_large
from .errors import NoteError, Problems
from .index import Hit, Index
from .knowledge import FILE as KNOWLEDGE_FILE
from .knowledge import KnowledgeMixin, KnowledgeStore
from .missing import FILE as MISSING_FILE
from .missing import PAIR_MIN, MissingMixin, MissingStore
from .relate import LINK_FILE, LinkStore, RelateMixin, cut_between, items_of
from .semantic import MIN_BESIDE, MIN_SCORE, Meaning
from .linkhints import link_hints
from .notediff import DIFF_MAX, diff, readable
from .note import Note, Section, body_links, link_targets, same_version, version_hash
from .merge import apply_edit, rebase
from .numbers import is_key, number_ref, numbered, read_number, title_key, with_number, without_number
from .reviews import REVIEW_DIR, Entry, ReviewLog, close, cut_section, parse_section, pending, reply_text
from .reviews import SECTION as REVIEW_SECTION
from .sametask import RECENT_DONE_DAYS, OpenTask, cause_hint, same_task_hint
from .proposals import PROPOSAL_DIR, Proposal, ProposalStore
from .area_requests import RequestStore
from .areas import PERSONAL, AreaSettings, AreaView
from .areas import build as build_areas
from .daylist import POSTPONED_MIN, postponed_count, postponed_to
from .schedule_settings import ScheduleSettings, holiday_map, holidays_between
from .space_profile import SpaceProfile
from .templates import Template, TemplateSet, check_new
from .worklock import FILE as LOCK_FILE
from .worklock import LockStore, WorkLockMixin, is_person
from .repeat import FORMS as REPEAT_FORMS
from .repeat import Rule, next_title, retitle, rule_ko, rule_of
from .repeat import parse as parse_repeat
from .schedule import (
    DONE_MARK,
    RANGES,
    day_of,
    parse_action_items,
    parse_when,
    resolve_range,
    task_span,
    deadline,
    inner_deadline,
    task_title,
)
from .schema import (
    AGENT_PROPS,
    AREAS,
    CUSTOMERS,
    DATE_PROPS,
    DATED_RECORDS,
    EMBEDS,
    INBOX,
    META,
    READ_ONLY_FOLDERS,
    RETIRED,
    SEALED_FOLDERS,
    SERVER_PROPS,
    TASK_STATES,
    TYPES,
    UNCHECKED,
)

GRADES = ("read", "draft", "full")
TRASH_DIR = ".note-server/trash"
TRASH_DAYS = 30
ALIKE = 0.6  # 저장할 때 관련 노트 후보로 줄 만큼 뜻이 비슷한 점수
MERGED_FLAG = ".note-server/inbox-merged"  # 예전 정리됨을 병합됨으로 나눴는지


@dataclass(frozen=True)
class Agent:
    name: str
    grade: str = "read"
    via: str = ""  # 사람 계정으로 연결한 AI 앱 이름(Claude·ChatGPT 등). 작성·수정 이력에 남는다

    @property
    def actor(self) -> str | None:
        """이력에 남길 '누가'. 서버 정리 작업이면 None."""
        return actor_of(self.name, self.via)

    def require(self, grade: str) -> None:
        if GRADES.index(self.grade) < GRADES.index(grade):
            raise NoteError(
                "forbidden", f"이 도구는 '{grade}' 등급이 필요합니다. 현재 등급: {self.grade}",
            )


def _secret_tokens(text: str) -> dict[str, str]:
    """[[비밀 노트|<IP-1>]] 링크의 자리표시자 → 비밀 노트 이름."""
    return {m.group(2): m.group(1).rstrip("\\") for m in _SECRET_LINK.finditer(text)}


_SECRET_LINK = re.compile(r"\[\[([^\[\]|\n]+)\|<([A-Z]+-\d+)>\]\]")


def _fmt(v: Any) -> Any:
    return v.isoformat() if hasattr(v, "isoformat") else v


def _plain(v: Any) -> Any:
    """진행 기록에 적을 값: 링크 괄호를 벗긴다(속성 링크를 본문에 다시 쓰면 repeated_link로 저장이 막힌다)."""
    if isinstance(v, list):
        return ", ".join(str(_plain(x)) for x in v) or None
    v = _fmt(v)
    return re.sub(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]", r"\1", v) if isinstance(v, str) else v


def _parse(data: bytes, rel: str) -> Note:
    try:
        return Note.parse(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise NoteError("broken_note", f"노트 형식이 깨져 읽을 수 없습니다: {rel}", details={"reason": str(e)[:200]}) from e


MAX_CHAIN = 10  # 한 화면에 이어 보일 앞뒤 일의 수
_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
TASK_EXTRA = ("area", "priority", "category", "related", "follows", "links", "internal_due", "condition", "done_check", "due_basis",
              "estimated", "project", "customer", "form", "repeat")
REPEAT_KEEP = ("project", "customer", "area", "owner", "priority", "category", "remind", "links", "condition", "done_check",
               "hubs", "tags", "people", "form", "summary")  # 다음 회차가 물려받는 속성
REPEAT_SECTIONS = ("내용", "요청 내용", "완료 조건")  # 다음 회차가 물려받는 본문 항목


def _same(old: Any, new: Any) -> bool:
    """편집 화면이 보낸 값이 지금 값과 같은지(날짜는 저장 형식으로 비교)."""
    if new in ("", None, []) and old in ("", None, []):
        return True
    try:
        if isinstance(new, str) and old is not None and not isinstance(old, (list, bool)):
            return str(_fmt(parse_when(new))) == str(_fmt(parse_when(old)))
    except ValueError:
        pass
    return _fmt(old) == _fmt(new)


def _normalize_dates(props: dict[str, Any]) -> None:
    """일정 날짜 속성을 저장 형식으로 바꾼다. 못 읽는 값은 그대로 두어 검사에서 걸리게 한다."""
    for k in DATE_PROPS:
        v = props.get(k)
        if v in (None, ""):
            props.pop(k, None)
            continue
        try:
            props[k] = parse_when(v)
        except ValueError:
            pass


SHARES = ".secret-shares.jsonl"  # 창구가 남기는 부탁: 이 값을 다른 고객사 비밀 노트에도 적어 주세요


class Vault(AskMixin, RelateMixin, KnowledgeMixin, MissingMixin, WorkLockMixin):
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
        reject_sensitive: bool = False,
        private_root: Path | None = None,
        readonly: bool = False,  # 볼트에 아무것도 쓰지 않고 연다(알림 컨테이너)
    ):
        self.root = root.resolve()
        self.index = Index(self.root, index_path)
        self.meaning = Meaning(self.index, index_path.with_suffix(".meaning.sqlite3"))
        self.secret_hashes_path = secret_hashes
        self._hashes: tuple[float, frozenset[str]] = (-1.0, frozenset())
        self.git = git and (self.root / ".git").exists()
        self.tz = ZoneInfo(tz)
        self.mask_allow = mask_allow
        # 에이전트가 쓴 IP·계정·비밀번호를 거부할지. 기본은 받는다(2026-12-16 사용자 결정: 에이전트가 이미 본 값이라
        # 거부해도 막는 것이 없다). 수집(입력 처리기)의 마스킹은 그대로다.
        self.reject_sensitive = reject_sensitive
        # 비밀 노트 폴더(읽기만). 저장할 때 이미 비밀로 분류된 값을 그 비밀 노트 링크로 바꾼다(2026-12-19 사용자 결정).
        # MCP 도구는 이 폴더의 내용을 돌려주지 않는다.
        self.private_root = private_root
        self._secret_cache: tuple[tuple, list, frozenset] = ((), [], frozenset())
        self.sync_interval = sync_interval
        self._last_sync = 0.0
        self._inbox_sig: list[tuple[str, int]] | None = None
        self._mutex = threading.Lock()
        self._lock_file = self.root / ".note-server.lock"
        self.locks = LockStore(self.root / LOCK_FILE)  # AI가 작업하는 동안 사람의 조작을 막는 잠금
        self._seen: dict[tuple[str, str, str], str] = {}  # (AI, 앱, 노트) → 마지막으로 읽거나 쓴 버전
        self.proposals = ProposalStore(self.root / PROPOSAL_DIR)
        self.reviews = ReviewLog(self.root / REVIEW_DIR)  # 검토 의견과 반영 내용(본문 밖)
        self.knowledge = KnowledgeStore(self.root / KNOWLEDGE_FILE)  # 지식 후보에서 정리를 맡긴 기록과 '남기지 않음'
        self.missing = MissingStore(self.root / MISSING_FILE)  # 빠진 연결: 맡긴 기록·결과·뺀 짝
        self.links = LinkStore(self.root / LINK_FILE)  # 누가 이었는지, 사람이 끊은 연결
        self.asks = AskStore(self.root / ASK_DIR)  # AI 보정: AI가 헷갈려서 묻는 곳(본문 밖)
        self._asks_cache: tuple[Any, dict[str, list]] = (None, {})
        self.profile = SpaceProfile(self.root)  # 공간 설정: 필터 정책·작성 요령
        self.templates = TemplateSet(self.root)  # 노트 틀: 기본 틀 + 이 볼트에서 고친 틀
        self.sched = ScheduleSettings(self.root)  # 일정 설정: 거주 국가(공휴일), 업무 구분, 노트 번호
        self.area_settings = AreaSettings(self.root)  # 영역 설정: 기본 소속
        self.area_requests = RequestStore(self.root)  # AI의 영역 변경 요청(사람이 승인)
        self._areas: tuple[Any, AreaView | None] = (None, None)
        self._refs: tuple[Any, dict[str, str], dict[str, str]] = (None, {}, {})
        self._refs_lock = threading.Lock()
        self.index.sync()
        self._last_sync = time.monotonic()
        if readonly:
            return  # 볼트를 읽기 전용으로 붙인 곳(알림)에서는 아래 정리를 할 수 없다. 창구와 점검이 한다
        self.fill_numbers()
        self.move_old_reviews()
        self.settle_merged_inbox()
        self.label_merged_inbox()

    # --- 영역 ---
    def areas(self) -> AreaView:
        """영역 나무와 노트별 영역. 색인·설정이 바뀌었을 때만 다시 계산한다."""
        key = (self.index.version(), self.area_settings.mtime())
        cached = self._areas
        if cached[0] == key and cached[1] is not None:
            return cached[1]
        view = build_areas(self.index, self.root, self.area_settings.default)
        self._areas = (key, view)
        return view

    def _resolve_area(self, value: Any) -> str:
        """area 값(링크 또는 이름)을 영역 노트 이름으로. 없는 영역이면 오류."""
        view = self.areas()
        name = (link_targets(value) or [str(value or "").strip()])[0]
        node = view.node(name)
        if node is None:
            raise NoteError("unknown_area", f"없는 영역입니다: {name}",
                            fix="get_guidelines의 vault.areas나 list_areas에 있는 이름을 쓰세요. "
                                "새 영역은 request_area_changes로 만들자고 요청합니다(사용자가 승인).")
        return node.name

    def _inherited_area(self, view, props: dict[str, Any]) -> tuple[str | None, str]:
        """프로젝트·고객사에서 물려받는 영역과 어디서 왔는지."""
        for key in ("project", "customer"):
            for t in link_targets(props.get(key)):
                p = self.index.path_of(t)
                a = view.area_of(p) if p else None
                if a:
                    return a, key
        return None, ""

    def is_personal(self, props: dict[str, Any]) -> bool:
        """이 속성의 노트가 '개인' 영역(하위 포함)에 드는가."""
        view = self.areas()
        name = (link_targets(props.get("area")) or [None])[0] or self._inherited_area(view, props)[0]
        return bool(name) and view.root_of(name) == PERSONAL

    def needs_approval(self, path: str) -> bool:
        """사람이 봐야 하는 노트인가: AI가 헷갈린 곳을 묻고 있는 노트만(2026-12-26 사용자 결정).
        나머지는 승인 없이 바로 쓰고, '검증됨'은 사람이 직접 확인한 노트에만 붙인다."""
        return path in self.open_asks()

    def _area_for_new(self, type: str, props: dict[str, Any], agent: Agent, filled: dict[str, Any]) -> None:
        """새 노트의 영역을 정한다. 직접 준 값 > 프로젝트·고객사(물려받음, 파일에 안 씀) > 기본값(파일에 씀).
        AI(full 아닌 등급)는 지난(past) 영역에 새로 쓸 수 없다."""
        view = self.areas()
        if not view.nodes:
            return  # 영역을 아직 안 쓰는 볼트(첫 정리 전)
        if type == "area":
            return
        if props.get("area") not in (None, "", []):
            name = self._resolve_area(props["area"])
            props["area"] = f"[[{name}]]"
            how = "area"
        else:
            name, how = self._inherited_area(view, props)
            if not name:
                work = view.node("업무")
                if type == "hub" and work is not None:
                    name = work.name
                else:
                    name = view.default_org()
                if not name:
                    return
                props["area"] = f"[[{name}]]"
                how = "default"
        if agent.grade != "full" and view.is_past(name):
            raise NoteError("past_area", f"'{view.path_of(name)}'은 지난 소속이라 새 노트를 쓸 수 없습니다.",
                            fix="지금 소속이나 다른 영역을 area로 주세요(get_guidelines의 vault.areas).")
        filled["area"] = view.path_of(name)
        if how == "default":
            filled["area_guessed"] = True
            filled["area_note"] = ("영역을 정할 단서가 없어 기본값을 넣었습니다. 사용자에게 '영역 추정'으로 알리고, "
                                   "틀렸다면 set_properties(area=...)로 고치세요.")
        elif how in ("project", "customer"):
            filled["area_from"] = how

    def _check_new_area(self, title: str, props: dict[str, Any], agent: Agent, filled: dict[str, Any]) -> None:
        if agent.grade != "full":
            raise NoteError("forbidden", "영역은 AI가 직접 만들 수 없습니다.",
                            fix="request_area_changes로 {\"op\": \"create\", ...}를 요청하세요(사용자가 승인 화면에서 반영).")
        view = self.areas()
        from .schema import AREA_ROOTS

        if title in AREA_ROOTS:
            if props.get("parent") not in (None, "", []):
                raise NoteError("bad_property", f"'{title}'은 최상위 영역이라 parent가 없습니다.")
        else:
            if props.get("parent") in (None, "", []):
                raise NoteError("missing_property", "영역에는 parent(상위 영역)가 필요합니다.",
                                fix=f"최상위는 {', '.join(AREA_ROOTS)}뿐입니다. 예: 회사는 parent '업무', 취미는 '개인'.")
            parent = self._resolve_area(props["parent"])
            props["parent"] = f"[[{parent}]]"
            filled["area"] = view.path_of(parent) + "/" + title
        props.setdefault("kind", "topic")
        props.setdefault("state", "active")

    AREAS_VERSION = 1

    def _system_props(self, rel: str, set_: dict[str, Any], drop: tuple[str, ...], message: str) -> bool:
        """서버 규칙에 따른 속성 변경(검증된 노트도). 잠금 안에서 부른다. 바뀌었으면 True."""
        _, full = self._resolve(rel)
        try:
            note = _parse(full.read_bytes(), rel)
        except (NoteError, OSError):
            return False
        before = note.render()
        for k in drop:
            note.properties.pop(k, None)
        note.properties.update(set_)
        text = note.render()
        if text == before:
            return False
        self._write(rel, full, text, Agent("note-server", "full"), message)
        return True

    def ensure_areas(self) -> dict[str, Any]:
        """영역을 처음 쓰는 볼트를 한 번 정리한다(설정 파일에 표시해 두고 다시 하지 않는다).
        - 최상위 영역 '업무'·'개인' 노트를 만든다.
        - 영역이 없는(직접 달지도, 물려받지도 않은) 노트에 영역을 적는다: 일정 구분이 '개인'이면 개인, 나머지는 업무.
        - 일정 구분 '업무'·'개인'은 영역으로 옮겼으니 일정에서 빼고 구분 목록에서도 지운다."""
        from .schema import AREA_ROOTS, AREAS

        if int(self.area_settings.load().get("version") or 0) >= self.AREAS_VERSION:
            return {"ok": True, "done": False}
        me = Agent("note-server", "full")
        made, tagged, untagged = [], 0, 0
        with self._write_lock():
            self.index.sync()
            titles = self.index.titles()
            for root in AREA_ROOTS:
                if root.lower() in titles:
                    continue
                summary = "회사·단체 일과 업무 지식" if root == "업무" else "개인 생활·취미·공부"
                self._create_locked(me, "area", root, {"kind": "topic", "state": "active", "summary": summary},
                                    {}, "", message="영역 만들기")
                made.append(root)
            view = self.areas()
            work = view.node("업무")
            personal = view.node("개인")
            # 물려주는 쪽(고객사·허브 등)을 먼저 정하고, 프로젝트, 그다음 나머지. 무리마다 영역을 다시 계산한다.
            order = {"customer": 0, "hub": 0, "project": 1}
            todo = sorted(self.index.list(), key=lambda m: (order.get(m["type"] or "", 2), m["path"]))
            group = -1
            for m in todo:
                rel, ty = m["path"], m["type"]
                g = order.get(ty or "", 2)
                if g != group:
                    group, view = g, self.areas()
                if not ty or ty in ("area", "inbox") or rel.startswith((INBOX + "/", AREAS + "/")):
                    continue
                _, full = self._resolve(rel)
                try:
                    pr = _parse(full.read_bytes(), rel).properties
                except (NoteError, OSError):
                    continue
                cat = str(pr.get("category") or "") if ty == "task" else ""
                set_: dict[str, Any] = {}
                if cat == "개인" and personal is not None:
                    set_["area"] = f"[[{personal.name}]]"
                elif view.area_of(rel) is None and work is not None:
                    set_["area"] = f"[[{work.name}]]"
                drop = ("category",) if cat in ("업무", "개인") else ()
                if set_ or drop:
                    if self._system_props(rel, set_, drop, f"영역 정리: {rel}"):
                        tagged += bool(set_)
                        untagged += bool(drop)
            cats = self.sched.categories()
            keep = [c for c in cats if c["name"] not in ("업무", "개인")]
            if len(keep) != len(cats):
                self.sched.set_categories(keep)
        self.area_settings.set(version=self.AREAS_VERSION)
        return {"ok": True, "done": True, "made": made, "area_set": tagged, "category_removed": untagged}

    # --- 영역 관리(사람 화면) ---
    def set_default_area(self, name: str) -> str:
        """AI가 영역을 못 정한 업무 노트를 넣을 기본 소속. '업무'나 그 아래 지금 영역만."""
        view = self.areas()
        n = self._resolve_area(name)
        if view.root_of(n) != "업무" or view.node(n).kind != "org" or view.is_past(n):
            raise NoteError("bad_request", "기본 소속은 '업무' 아래의 지금(active) 회사·단체(kind=org) 영역이어야 합니다.")
        self.area_settings.set(default=n)
        return view.path_of(n)

    def set_note_area(self, who: str, ref: str, area: str | None) -> dict[str, Any]:
        """사람이 노트의 영역을 직접 정한다(검증된 노트도 바로). area가 비면 직접 단 값을 지운다(물려받거나 비게 된다)."""
        with self._write_lock():
            self.index.sync()
            rel = self.locate(ref)
            self._writable(rel)
            self.guard_work(rel)
            if area:
                name = self._resolve_area(area)
                if rel.startswith("05-areas/"):
                    raise NoteError("bad_request", "영역 노트는 상위 영역(parent)을 바꿉니다.")
                changed = self._system_props_as(rel, {"area": f"[[{name}]]"}, (), who, f"영역 지정: {rel} → {name}")
            else:
                changed = self._system_props_as(rel, {}, ("area",), who, f"영역 지움: {rel}")
        view = self.areas()
        return {"ok": True, "path": rel, "changed": changed, "area": view.path_of(view.area_of(rel))}

    def set_area_state(self, who: str, name: str, state: str) -> dict[str, Any]:
        """소속을 지난(past) 소속으로 닫거나 다시 지금(active)으로. 노트는 그대로 둔다(2026-12-20 사용자 결정)."""
        from .schema import AREA_ROOTS, AREA_STATES

        if state not in AREA_STATES:
            raise NoteError("bad_request", f"state는 {', '.join(AREA_STATES)} 중 하나입니다.")
        n = self._resolve_area(name)
        if n in AREA_ROOTS:
            raise NoteError("bad_request", "최상위 영역은 닫을 수 없습니다.")
        view = self.areas()
        with self._write_lock():
            changed = self._system_props_as(view.node(n).path, {"state": state}, (), who, f"영역 상태: {n} → {state}")
        if state == "past" and self.area_settings.default.lower() == n.lower():
            self.area_settings.set(default="")
        return {"ok": True, "area": view.path_of(n), "state": state, "changed": changed}

    def convert_to_area(self, who: str, ref: str, parent: str, kind: str = "org") -> dict[str, Any]:
        """고객사 노트를 영역(소속) 노트로 바꾼다. 예: 자기 회사를 고객사로 적어 둔 경우.
        그 고객사를 가리키던 노트는 customer에서 빼고, 직접 단 영역이 없으면 이 영역을 단다. 번호는 그대로."""
        from .schema import AREA_KINDS, AREAS, CUSTOMERS

        if kind not in AREA_KINDS:
            raise NoteError("bad_request", f"kind는 {', '.join(AREA_KINDS)} 중 하나입니다.")
        me = Agent(who, "full")
        with self._write_lock():
            self.index.sync()
            rel = self.locate(ref)
            if not rel.startswith(CUSTOMERS + "/"):
                raise NoteError("bad_request", "고객사 노트만 영역으로 바꿀 수 있습니다.")
            title = PurePosixPath(rel).stem
            par = self._resolve_area(parent)
            if par.lower() == title.lower():
                raise NoteError("bad_request", "자기 자신 아래로 둘 수 없습니다.")
            new_rel, new_full = self._resolve(f"{AREAS}/{title}.md")
            if new_full.exists():
                raise NoteError("duplicate", f"같은 이름의 영역이 있습니다: {new_rel}")
            _, full = self._resolve(rel)
            note = _parse(full.read_bytes(), rel)
            pr = note.properties
            pr["type"] = "area"
            pr.pop("area", None)
            pr.pop("customer", None)
            pr["parent"] = f"[[{par}]]"
            pr["kind"] = kind
            pr["state"] = "active"
            note.lead = "\n".join(ln for ln in note.lead.splitlines() if ln.strip() != EMBEDS.get("customer")).strip()
            self._write(new_rel, new_full, note.render(), me, f"고객사 → 영역: {rel} → {new_rel}")
            full.unlink()
            self.index.update(rel)
            self._git_untrack(rel, who, f"고객사 → 영역: {rel} 옮김")
            moved = 0
            for m in self.index.list():
                if m["path"] == new_rel:
                    continue
                _, f2 = self._resolve(m["path"])
                try:
                    p2 = _parse(f2.read_bytes(), m["path"]).properties
                except (NoteError, OSError):
                    continue
                custs = link_targets(p2.get("customer"))
                if not any(c.lower() == title.lower() for c in custs):
                    continue
                rest = [f"[[{c}]]" for c in custs if c.lower() != title.lower()]
                set_: dict[str, Any] = {}
                drop: tuple[str, ...] = ()
                if rest:
                    set_["customer"] = rest[0] if len(rest) == 1 else rest
                else:
                    drop = ("customer",)
                # 프로젝트에 딸린 노트는 프로젝트에서 물려받으니 그대로 둔다
                if p2.get("area") in (None, "", []) and (p2.get("type") == "project"
                                                        or not link_targets(p2.get("project"))):
                    set_["area"] = f"[[{title}]]"
                if self._system_props_as(m["path"], set_, drop, who, f"고객사 → 영역 반영: {m['path']}"):
                    moved += 1
        return {"ok": True, "path": new_rel, "area": self.areas().path_of(title), "notes_updated": moved}

    def _system_props_as(self, rel: str, set_: dict[str, Any], drop: tuple[str, ...], who: str, message: str) -> bool:
        _, full = self._resolve(rel)
        note = _parse(full.read_bytes(), rel)
        before = note.render()
        for k in drop:
            note.properties.pop(k, None)
        note.properties.update(set_)
        text = note.render()
        if text == before:
            return False
        self._write(rel, full, text, Agent(who, "full"), message)
        return True

    # --- 영역 고치기(사람 화면·승인한 AI 요청) ---
    def _relink_area(self, old: str, new: str, who: str, message: str) -> int:
        """area·parent 속성에서 old 영역을 가리키던 값을 new로 바꾼다. 잠금 안에서 부른다. 바꾼 노트 수."""
        n = 0
        for m in self.index.list():
            rel = m["path"]
            _, full = self._resolve(rel)
            try:
                pr = _parse(full.read_bytes(), rel).properties
            except (NoteError, OSError):
                continue
            set_: dict[str, Any] = {}
            for key in ("area", "parent"):
                ts = link_targets(pr.get(key))
                if ts and ts[0].lower() == old.lower():
                    set_[key] = f"[[{new}]]"
            if set_ and self._system_props_as(rel, set_, (), who, f"{message}: {rel}"):
                n += 1
        return n

    def _add_aliases(self, rel: str, names: list[str], who: str, message: str) -> None:
        _, full = self._resolve(rel)
        title = PurePosixPath(rel).stem.lower()
        cur = [str(a) for a in (_parse(full.read_bytes(), rel).properties.get("aliases") or []) if str(a).strip()]
        out = cur + [x for x in names if x and x.lower() != title and x.lower() not in {c.lower() for c in cur}]
        if out != cur:
            self._system_props_as(rel, {"aliases": out}, (), who, message)

    def _area_not_root(self, name: str, what: str) -> str:
        from .schema import AREA_ROOTS

        n = self._resolve_area(name)
        if n in AREA_ROOTS:
            raise NoteError("bad_request", f"최상위 영역({', '.join(AREA_ROOTS)})은 {what} 수 없습니다.")
        return n

    def create_area_as(self, who: str, name: str, parent: str, kind: str = "topic", summary: str = "",
                       aliases: list[str] | None = None, extras: str = "") -> dict[str, Any]:
        """영역을 만든다(사람이 만들거나 AI 요청을 승인했을 때)."""
        from .schema import AREA_KINDS

        if kind not in AREA_KINDS:
            raise NoteError("bad_request", f"kind는 {', '.join(AREA_KINDS)} 중 하나입니다.")
        props: dict[str, Any] = {"parent": f"[[{self._resolve_area(parent)}]]", "kind": kind, "state": "active"}
        if summary.strip():
            props["summary"] = summary.strip()
        if extras.strip():
            props["extras"] = extras.strip()
        al = [str(x).strip() for x in (aliases or []) if str(x).strip()]
        if al:
            props["aliases"] = al
        try:
            r = self.create(Agent(who, "full"), type="area", title=name.strip(), properties=props, sections={})
        except Problems as p:
            raise NoteError("bad_request", " / ".join(e.message for e in p.items)) from None
        return {"ok": True, "path": r.get("path"), "area": self.areas().path_of(name.strip())}

    def describe_area(self, who: str, name: str, summary: str | None = None, extras: str | None = None) -> dict[str, Any]:
        """영역 설명(들어가는 것·들어가지 않는 것)과 덧붙이는 항목을 고친다. None이면 그대로, 빈 값이면 지운다."""
        n = self._resolve_area(name)
        view = self.areas()
        vals = {k: " ".join(v.split())[:300] for k, v in (("summary", summary), ("extras", extras)) if v is not None}
        with self._write_lock():
            changed = self._system_props_as(view.node(n).path, {k: v for k, v in vals.items() if v},
                                            tuple(k for k, v in vals.items() if not v), who, f"영역 설명: {n}")
        return {"ok": True, "area": view.path_of(n), "changed": changed}

    def rename_area(self, who: str, name: str, to: str) -> dict[str, Any]:
        """영역 이름을 바꾼다. 영역 노트 파일 이름·이 영역을 가리키는 area·parent 값·기본 소속을 함께 바꾸고,
        예전 이름은 별칭으로 남긴다(본문의 예전 링크도 계속 열린다). 번호는 그대로."""
        from .schema import AREAS

        to = (to or "").strip()
        errs = check_title(to, dated=False)
        if errs:
            raise errs[0]
        with self._write_lock():
            self.index.sync()
            n = self._area_not_root(name, "이름을 바꿀")
            node = self.areas().node(n)
            if to == n:
                raise NoteError("bad_request", "지금 이름과 같습니다.")
            other = self.index.titles().get(to.lower())
            if other and other != node.path:
                raise NoteError("duplicate", f"같은 이름(또는 별칭)의 노트가 있습니다: {other}")
            old_rel, full = self._resolve(node.path)
            new_rel, new_full = self._resolve(f"{AREAS}/{to}.md")
            note = _parse(full.read_bytes(), old_rel)
            al = [str(a) for a in (note.properties.get("aliases") or []) if str(a).strip() and str(a).lower() != to.lower()]
            if n.lower() not in {a.lower() for a in al}:
                al.append(n)
            note.properties["aliases"] = al
            msg = f"영역 이름 바꾸기: {n} → {to}"
            if new_rel.lower() == old_rel.lower():  # 대소문자만 바뀜
                tmp = full.with_name(f".tmp-{os.urandom(3).hex()}.md")
                os.replace(full, tmp)
                full = tmp
            self._write(new_rel, new_full, note.render(), Agent(who, "full"), msg)
            if full.exists():
                full.unlink()
            if old_rel != new_rel:
                self.index.update(old_rel)
                self._git_untrack(old_rel, who, msg)
            moved = self._relink_area(n, to, who, msg)
        if self.area_settings.default.lower() == n.lower():
            self.area_settings.set(default=to)
        return {"ok": True, "area": self.areas().path_of(to), "path": new_rel, "notes_updated": moved}

    def move_area(self, who: str, name: str, parent: str) -> dict[str, Any]:
        """영역을 다른 상위 영역 아래로 옮긴다. 자기 아래로는 못 옮긴다."""
        with self._write_lock():
            self.index.sync()
            n = self._area_not_root(name, "옮길")
            p = self._resolve_area(parent)
            view = self.areas()
            if p.lower() in view.descendants(n):
                raise NoteError("bad_request", f"'{p}'은 '{n}'의 하위(또는 자신)라 그 아래로 옮길 수 없습니다.")
            changed = self._system_props_as(view.node(n).path, {"parent": f"[[{p}]]"}, (), who,
                                            f"영역 옮기기: {n} → {p} 아래")
        view = self.areas()
        if (self.area_settings.default.lower() == n.lower()
                and (view.root_of(n) != "업무" or view.node(n).kind != "org")):
            self.area_settings.set(default="")
        return {"ok": True, "area": view.path_of(n), "changed": changed}

    def merge_area(self, who: str, name: str, into: str, *, how: str = "합치기") -> dict[str, Any]:
        """영역 name을 into에 합친다: name에 직접 단 노트와 하위 영역을 into로 옮기고, name의 이름·별칭을 into의
        별칭으로 남긴 뒤 name 영역 노트는 휴지통으로(30일 안에 되돌릴 수 있음)."""
        with self._write_lock():
            self.index.sync()
            n = self._area_not_root(name, "합치거나 지울")
            t = self._resolve_area(into)
            view = self.areas()
            if t.lower() in view.descendants(n):
                raise NoteError("bad_request", f"'{t}'은 '{n}'의 하위(또는 자신)라 거기로 합칠 수 없습니다.")
            src = view.node(n)
            msg = f"영역 {how}: {n} → {t}"
            moved = self._relink_area(n, t, who, msg)
            self._add_aliases(view.node(t).path, [n, *src.aliases], who, msg)
            src_path = src.path
        r = self.delete(Agent(who, "full"), note=src_path, reason=msg)
        if self.area_settings.default.lower() == n.lower():
            v2 = self.areas()
            ok = v2.root_of(t) == "업무" and v2.node(t).kind == "org" and not v2.is_past(t)
            self.area_settings.set(default=t if ok else "")
        return {"ok": True, "into": self.areas().path_of(t), "notes_updated": moved, "trash_id": r["trash_id"]}

    def delete_area(self, who: str, name: str) -> dict[str, Any]:
        """영역을 지운다. 노트와 하위 영역은 바로 위 영역으로 옮긴다(노트는 하나도 지우지 않는다)."""
        n = self._area_not_root(name, "지울")
        parent = self.areas().node(n).parent
        if not parent or self.areas().node(parent) is None:
            raise NoteError("bad_request", f"'{n}'의 상위 영역을 찾지 못했습니다.")
        return self.merge_area(who, n, self.areas().node(parent).name, how="지우기")

    # --- 공통 ---
    def _check_category(self, value: Any) -> list[NoteError]:
        if value in (None, ""):
            return []
        names = [c["name"] for c in self.sched.categories()]
        if str(value) in names:
            return []
        return [NoteError(
            "unknown_category", f"없는 업무 구분입니다: {value}",
            fix=f"list_categories의 이름 중 하나를 쓰세요({', '.join(names) or '없음'}). 새 구분은 사용자에게 확인한 뒤 "
                "set_categories로 추가합니다.", details={"property": "category", "categories": names},
        )]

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
        if found:
            return found
        no = number_ref(name)
        if no is not None:
            paths = self.index.by_number(no)
            if len(paths) == 1:
                return paths[0]
            if len(paths) > 1:
                raise NoteError("ambiguous", f"번호 #{no}인 노트가 여럿입니다.", fix="경로로 고르세요.",
                                details={"paths": paths})
            raise NoteError("not_found", f"번호 #{no}인 노트가 없습니다.", fix="search로 찾아 경로나 번호를 쓰세요.")
        raise NoteError("not_found", f"노트를 찾지 못했습니다: {ref}", fix="search로 찾아 경로를 쓰세요.")

    # --- 웹 주소용 노트 열쇠 ---
    def _ref_maps(self) -> tuple[dict[str, str], dict[str, str]]:
        """(경로 -> 열쇠, 열쇠 -> 경로). 색인이 바뀔 때만 다시 만든다."""
        ver = self.index.version()
        with self._refs_lock:
            if self._refs[0] == ver:
                return self._refs[1], self._refs[2]
        rows = self.index.numbers()
        count: dict[int, int] = {}
        for _, n, _, _ in rows:
            if n:
                count[n] = count.get(n, 0) + 1
        fwd: dict[str, str] = {}
        for rel, n, _, _ in rows:
            if rel.split("/", 1)[0] in SEALED_FOLDERS:
                continue
            fwd[rel] = str(n) if n and count[n] == 1 else title_key(rel)
        back = {v: k for k, v in fwd.items()}
        with self._refs_lock:
            self._refs = (ver, fwd, back)
        return fwd, back

    def ref_of(self, rel: str) -> str:
        """노트를 주소에 담을 열쇠: 번호(겹치지 않을 때) 또는 경로에서 만든 짧은 열쇠. 제목은 담지 않는다."""
        return self._ref_maps()[0].get(rel) or title_key(rel)

    def path_of_ref(self, ref: str) -> str:
        """ref_of로 만든 열쇠를 경로로. 없으면 not_found."""
        ref = (ref or "").strip()
        if ref.isdigit() or is_key(ref):
            self.maybe_sync()
            hit = self._ref_maps()[1].get(ref)
            if hit:
                return hit
        raise NoteError("not_found", "노트를 찾지 못했습니다.", fix="지워졌거나 번호가 바뀌었을 수 있어요.")

    # --- 노트 번호 ---
    def _take_number(self) -> int:
        """새 노트 번호. 쓰기 잠금 안에서 부른다."""
        return self.sched.take_number(floor=self.index.max_number() + 1)

    def _numbered_text(self, rel: str, full: Path, text: str) -> str:
        """번호를 붙이는 폴더의 노트인데 번호가 없으면 붙인다. 다시 쓰는 파일이면 원래 번호를 지킨다."""
        if not numbered(rel) or read_number(text) is not None:
            return text
        old = None
        if full.exists():
            try:
                old = read_number(full.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                old = None
        return with_number(text, old or self._take_number())

    def fill_numbers(self) -> list[str]:
        """번호가 없는 노트에 번호를 붙이고, 같은 번호가 둘 이상이면(파일 복사 등) 나중 것에 새 번호를 준다.
        만든 날짜 순으로 매겨 오래된 노트가 작은 번호를 받는다. 고친 경로를 돌려준다."""
        rows = [r for r in self.index.numbers() if numbered(r[0])]
        if all(r[1] is not None for r in rows) and len({r[1] for r in rows}) == len(rows):
            return []  # 잠그기 전에 빠르게 확인
        changed: list[str] = []
        with self._write_lock():
            self.index.sync()
            # 같은 번호면 먼저 만든(같은 날이면 먼저 고친) 파일이 번호를 지킨다. 복사본은 수정 시각이 새것이다
            rows = sorted((r for r in self.index.numbers() if numbered(r[0])), key=lambda r: (r[2], r[3], r[0]))
            seen: set[int] = set()
            todo = []
            for rel, n, _, _ in rows:
                if n is None or n in seen:
                    todo.append(rel)
                else:
                    seen.add(n)
            for rel in todo:
                _, full = self._resolve(rel)
                try:
                    text = full.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                new = with_number(text, self._take_number())
                fd, tmp = tempfile.mkstemp(dir=full.parent, prefix=".tmp-", suffix=".md")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(new)
                    os.replace(tmp, full)
                except BaseException:
                    Path(tmp).unlink(missing_ok=True)
                    raise
                self.index.update(rel)
                changed.append(rel)
            if changed and self.git:
                env = {**os.environ, "GIT_COMMITTER_NAME": "note-server", "GIT_COMMITTER_EMAIL": "note-server@vault.local"}
                subprocess.run(["git", "-C", str(self.root), "add", "--pathspec-from-file=-", "--"],
                               input="\n".join(changed).encode("utf-8"), check=True, env=env, capture_output=True)
                subprocess.run(["git", "-C", str(self.root), "commit", "-q", "--author",
                                "note-server <note-server@agent.vault.local>", "-m", f"노트 번호 채우기: {len(changed)}개"],
                               check=True, env=env, capture_output=True)
        return changed

    def _folder_titles(self, folder: str) -> set[str]:
        return {r["title"].lower() for r in self.index.list(folder=folder)}

    def _known_hashes(self) -> frozenset[str]:
        p = self.secret_hashes_path
        if not p or not p.exists():
            return frozenset()
        m = p.stat().st_mtime
        if m != self._hashes[0]:
            self._hashes = (m, frozenset(x.strip() for x in p.read_text(encoding="utf-8").splitlines() if x.strip()))
        return self._hashes[1]

    def _check_allow(self) -> frozenset[str]:
        known = self._known_hashes()
        return frozenset(self.mask_allow | {x[6:] for x in known if x.startswith("allow:")})

    def _sensitive_skip(self) -> frozenset[str]:
        """이 공간에서 민감 정보로 보지 않는 종류(기본: 전화번호·이메일)."""
        from ..masking.detect import CONTACT_KINDS

        return CONTACT_KINDS if self.profile.contact_allowed() else frozenset()

    def sensitive_kinds(self, text: str, *, contacts: bool = False) -> dict[str, int]:
        """민감 정보로 보이는 값의 종류별 개수(값은 돌려주지 않는다). 저장은 막지 않을 때 경고로 보인다.
        contacts: 허용한 연락처도 센다(노트를 밖에 공개할 때)."""
        from ..masking import detect

        skip = frozenset() if contacts else self._sensitive_skip()
        out: dict[str, int] = {}
        for f in detect(text, allow=self._check_allow()):
            if f.kind in skip:
                continue
            out[f.kind] = out.get(f.kind, 0) + 1
        return out

    def problems(self, note: Note) -> list[NoteError]:
        """저장할 때 막히는 문제. 공간 설정에서 무시한 규칙과 받기로 한 민감 정보는 뺀다.
        린터의 '규칙 위반'도 이것을 쓴다(저장 때와 점검 결과가 같게)."""
        big = note_too_large(note)
        if big:  # 아주 큰 글은 나머지 검사를 돌리지 않는다(검사 시간으로 서버를 붙잡지 않게)
            return [big]
        known = self._known_hashes()
        # 입력 처리기가 비밀이 아니라고 뺀 값(제외 목록)은 형식 검사에서도 통과시킨다
        errs = check_note(note, folder_titles=self._folder_titles, mask_allow=self._check_allow(),
                          sensitive_skip=self._sensitive_skip(), personal=self.is_personal(note.properties))
        ignored = self.profile.ignored_rules()
        if ignored:
            errs = [e for e in errs if e.code not in ignored]
        if not self.reject_sensitive:
            errs = [e for e in errs if e.code != "sensitive_content"]
        if known and self.reject_sensitive:
            from ..masking.mask import line_hash, tokens, value_hash

            text = note.render()
            logic_hits = sum(1 for ln in text.splitlines() if len(ln.strip()) >= 8 and line_hash(ln) in known)
            if any(value_hash(t) in known for t in tokens(text)) or logic_hits >= 2:
                errs.append(NoteError(
                    "known_secret",
                    "비밀 노트에 등록된 값(IP·계정·비밀번호·고유식별정보·핵심 로직)이 들어 있습니다. 값은 알려 주지 않습니다.",
                    fix="사용자가 준 원문을 그대로 옮기지 말고 수집함의 가려진 사본([[비밀 노트|<IP-1>]] 링크)을 쓰세요.",
                ))
        return errs

    def _validate(self, note: Note) -> None:
        errs = self.problems(note)
        if errs:
            raise Problems(errs)

    def _known_secrets(self) -> tuple[list, frozenset[str]]:
        """비밀 노트의 값 목록(옛 값·예전 핵심 로직 포함)과 제외 값. 폴더가 바뀔 때만 다시 읽는다."""
        root = self.private_root
        if not root or not root.is_dir():
            return [], frozenset()
        from ..masking.private import PrivateStore

        try:
            sig = tuple(sorted((p.name, p.stat().st_mtime_ns) for p in root.rglob("*")
                               if p.is_file() and (p.suffix == ".md" or p.name == ".old-logic.json")
                               and ".versions" not in p.parts))
        except OSError:
            return [], frozenset()
        if sig != self._secret_cache[0]:
            store = PrivateStore(root)
            try:
                self._secret_cache = (sig, store.secrets(), frozenset(store.excluded()))
            except (OSError, ValueError):
                return [], frozenset()
        return self._secret_cache[1], self._secret_cache[2]

    def _customer_names(self) -> list[tuple[str, list[str]]]:
        """고객사 노트의 (제목, 별칭)."""
        d = self.root / CUSTOMERS
        out = []
        for p in sorted(d.rglob("*.md")) if d.is_dir() else []:
            if not p.name.startswith("."):
                al = Note.parse(p.read_text(encoding="utf-8")).properties.get("aliases") or []
                out.append((p.stem, [str(a) for a in (al if isinstance(al, list) else [al]) if a]))
        return out

    def link_secrets(self, text: str, title: str = "") -> tuple[str, int]:
        """본문(속성 아래)에 든 '이미 비밀로 분류된 값'을 비밀 노트 링크로 바꾼다. 새 값은 그대로 둔다.

        같은 값이 여러 고객사 비밀 노트에 있으면 글에 맞는 쪽으로 잇고, 모르면 잇지 않고 가리기만 한다.
        title(노트를 저장할 때): 아직 적히지 않은 다른 고객사의 값이면 그 고객사 비밀 노트로 잇고, 거기에 적어 달라고
        SHARES에 남긴다. 창구는 비밀 노트에 쓸 수 없어 수집 처리기가 다음 훑기에서 적는다."""
        secrets, excluded = self._known_secrets()
        if not secrets:
            return text, 0
        from ..masking.mask import homes, link_known, norm, value_hash
        from ..masking.owner import Owners, Placer
        from ..masking.private import PrivateStore

        head, body = "", text
        if text.startswith("---\n"):
            end = text.find("\n---", 4)
            if end > 0:
                cut = text.find("\n", end + 4)
                cut = len(text) if cut < 0 else cut + 1
                head, body = text[:cut], text[cut:]
        where, placer, shares = homes(secrets), None, {}

        def choose(kind: str, value: str, pos: int) -> str:
            nonlocal placer
            if placer is None:
                props = Note.parse(head).properties if head else {}
                hint = " ".join([*link_targets(props.get("customer")), *link_targets(props.get("project")), title])
                placer = Placer(Owners(self._customer_names()), body, hint, list(dict.fromkeys(n for ns in where.values() for n in ns)))
            mine = where[norm(value)]
            note, other = placer.place(mine, pos)
            if other and title:
                note = PrivateStore(self.private_root).twin(placer, mine[0], other)
                # admin 같은 흔한 낱말은 계정이 아닐 수도 있어 새로 적지 않는다
                if note and note not in mine:
                    if kind == "account" and re.fullmatch(r"[A-Za-z]{1,10}", value):
                        return ""
                    shares[(note, value_hash(value))] = mine[0]
            return note

        linked, n = link_known(body, secrets, excluded, choose)
        if shares:
            p = self.root / META / SHARES  # 값은 적지 않는다
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX)
                fh.writelines(json.dumps({"to": t, "from": f, "hash": h, "by": title}, ensure_ascii=False) + "\n"
                              for (t, h), f in shares.items())
        return head + linked, n

    def _write(self, rel: str, full: Path, text: str, agent: Agent, message: str, *, actor: str | None = None,
               trail: str | None = None, stamp_by: bool = True) -> str:
        """actor: 속성(만든이·고친이)에 남길 '누가'(기본: 에이전트). trail: 커밋 이력에 남길 말(기본: actor).
        stamp_by=False면 속성은 그대로 둔다(검증처럼 내용을 바꾸지 않는 일)."""
        text = self._numbered_text(rel, full, text)
        actor = actor or agent.actor
        if actor and stamp_by and rel.endswith(".md") and not rel.startswith(("80-private/", "90-meta/")):
            text = stamp(text, actor, created_by=None if full.exists() else actor)
        if not rel.startswith(("80-private/", "90-meta/")):
            text, n = self.link_secrets(text, full.stem)
            if n:
                message += f" (비밀 값 {n}곳을 비밀 노트 링크로)"
        relate = None
        if "\nrelated:" in text and rel.endswith(".md"):
            relate = (read_number(text), self._related_in(full.read_text(encoding="utf-8")) if full.exists() else None,
                      self._related_in(text))
            self.check_cuts(*relate, agent)
        seen = self.seen(agent, rel)
        fresh = not full.exists() or (seen is not None and same_version(full.read_bytes(), seen))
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
        if relate:
            self._note_links(*relate, agent)
        if self.git:
            self._commit(rel, agent, message, actor=trail or actor)
        version = version_hash(text.encode("utf-8"))
        if fresh:  # 이 AI가 아는 내용에 제 변경만 더한 것이다. 그사이 남이 고친 글은 다시 읽어야 안다
            self.saw(agent, rel, version)
        if rel.startswith(INBOX + "/") and "\nstatus: new\n" not in text.split("\n---", 1)[0] + "\n":  # 맡긴 일이 끝났다
            self._work_done(str(read_number(text) or ""))
        return version

    @staticmethod
    def _related_in(text: str) -> Any:
        try:
            return Note.parse(text).properties.get("related")
        except ValueError:
            return None

    @staticmethod
    def _trailer(message: str, actor: str | None) -> str:
        """커밋 메시지 끝에 'Note-Actor: <누가>' 줄. 이력 화면이 이것으로 AI 앱을 가른다."""
        actor = (actor or "").replace("\n", " ").strip()
        return f"{message}\n\nNote-Actor: {actor}" if actor else message

    def history(self, rel: str, limit: int = 30) -> list[dict[str, str]]:
        """노트의 작성·수정 이력(최근 것부터). 서버 정리 작업(번호·린터 등)은 뺀다.
        who: 누가(Claude·ChatGPT·사람 계정 이름·'AI(구분 전)'), what: 무엇을, when: ISO 시각,
        note: 비고(검토 의견·반영 내용), open: 아직 반영하지 않은 의견이면 '1'."""
        try:
            rel, full = self._resolve(self.locate(rel))
        except NoteError:
            return []
        rows = self._git_rows(rel, limit)
        by_commit = {r["commit"]: r for r in rows}
        own: list[dict[str, str]] = []
        for e in self.reviews.load(self._number_of(full), rel):
            note = self.link_secrets(e.text)[0]  # 나중에 비밀로 분류된 값도 가린다
            row = by_commit.get(e.commit) if e.commit else None
            if row is None:
                row = {"when": e.at, "who": e.who, "what": "검토 의견" if e.kind == "comment" else "의견 답변",
                       "account": e.who, "commit": "", "note": "", "open": ""}
                own.append(row)
            row["note"] = (row["note"] + "\n\n" + note).strip()
            if e.kind == "comment" and not e.done:
                row["open"] = "1"
        # 같은 시각이면 나중에 적은 것이 위로 오게 뒤집어 앞에 둔다(정렬은 원래 순서를 지킨다)
        return sorted(own[::-1] + rows, key=lambda r: self._local(r["when"]), reverse=True)[:limit]

    def _local(self, when: str) -> datetime:
        try:
            d = datetime.fromisoformat(when)
        except ValueError:
            return datetime.min.replace(tzinfo=self.tz)
        return d.astimezone(self.tz) if d.tzinfo else d.replace(tzinfo=self.tz)

    def _git_rows(self, rel: str, limit: int) -> list[dict[str, str]]:
        if not self.git:
            return []
        try:
            out = subprocess.run(
                ["git", "-C", str(self.root), "log", "--follow", f"-n{max(1, limit) * 3}",
                 "--format=%aI%x1f%an%x1f%s%x1f%(trailers:key=Note-Actor,valueonly,separator=%x20)%x1f%H%x1e", "--", rel],
                capture_output=True, text=True, check=True,
            ).stdout
        except (subprocess.CalledProcessError, OSError):
            return []
        rows: list[dict[str, str]] = []
        for rec in out.split("\x1e"):
            parts = rec.strip("\n").split("\x1f")
            if len(parts) < 5:
                continue
            when, author, subject, trailer, commit = (x.strip() for x in parts[:5])
            if author in SYSTEM_ACTORS and not trailer:
                continue
            who = trailer or actor_of(author) or author
            if not trailer and author.endswith("-ai"):
                who = AI_OLD  # 사람 계정으로 연결했지만 어느 AI인지 남기기 전 기록
            rows.append({"when": self._local(when).isoformat(timespec="seconds"), "who": who, "what": what_of(subject),
                         "account": author, "commit": commit, "note": "", "open": ""})
            if len(rows) >= limit:
                break
        return rows

    # --- 이력에서 비교·되돌리기 ---
    def _show(self, commit: str, rel: str) -> str | None:
        """그 커밋에서의 파일 글. 없거나 읽을 수 없으면 None."""
        try:
            return subprocess.run(["git", "-C", str(self.root), "show", f"{commit}:{rel}"],
                                  capture_output=True, check=True).stdout.decode("utf-8")
        except (subprocess.CalledProcessError, OSError, UnicodeDecodeError):
            return None

    def revision(self, ref: str, commit: str) -> dict[str, Any]:
        """이력의 수정 하나: before(그 수정 전 글, 처음 만든 것이면 None), after(그 수정 뒤 글), current(지금 글),
        later(그 뒤에 있었던 수정 수). 옮기거나 이름을 바꾼 노트는 그때의 경로에서 읽는다.
        옛 글에 남아 있는 비밀 값은 비밀 노트 링크로 바꿔 돌려준다."""
        rel, full = self._resolve(self.locate(ref))
        gone = NoteError("not_found", "이 노트의 이력에 없는 수정입니다.")
        if rel.split("/", 1)[0] in SEALED_FOLDERS or not self.git or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            raise gone
        try:
            out = subprocess.run(["git", "-C", str(self.root), "-c", "core.quotePath=false", "log", "--follow",
                                  "--name-status", "--format=%x1e%H", "--", rel],
                                 capture_output=True, text=True, check=True).stdout
        except (subprocess.CalledProcessError, OSError) as e:
            raise gone from e
        for rec in out.split("\x1e"):
            lines = [x for x in rec.splitlines() if x]
            if len(lines) < 2 or lines[0] != commit:
                continue
            state, *paths = lines[1].split("\t")
            if any(p.split("/", 1)[0] in SEALED_FOLDERS for p in paths):
                raise gone
            after = self._show(commit, paths[-1])
            before = None if state.startswith("A") else self._show(f"{commit}^", paths[0])
            if after is None:
                raise gone
            rows = self._git_rows(rel, 500)
            at = next((i for i, r in enumerate(rows) if r["commit"] == commit), None)
            if at is None:  # 서버 정리 작업은 이력에 보이지 않으므로 되돌릴 수도 없다
                raise gone
            return {"path": rel, "title": full.stem, "number": self._number_of(full), "row": rows[at], "later": at,
                    "before": self.link_secrets(before)[0] if before is not None else None,
                    "after": self.link_secrets(after)[0], "current": full.read_text(encoding="utf-8")}
        raise gone

    def history_for_agent(self, ref: str, change: str = "", limit: int = 20) -> dict[str, Any]:
        """AI에게 주는 이력. change를 비우면 목록, 주면 그 수정에서 바뀐 곳. 지금 노트를 못 읽는 것은 이력도 못 본다."""
        self.maybe_sync()
        self.fresh_inbox()
        rel, full = self._resolve(self.locate(ref))
        self.guard_unchecked(rel)
        if rel.split("/", 1)[0] in SEALED_FOLDERS:
            raise NoteError("forbidden", "비밀 노트의 이력은 볼 수 없습니다.")
        out: dict[str, Any] = {"ok": True, "path": rel, "title": full.stem, "number": self._number_of(full)}
        if not change.strip():
            limit = max(1, min(limit, 100))
            rows = self.history(rel, limit + 1)
            if len(rows) > limit:
                out["has_more"] = True
            out["changes"] = [{**({"change": r["commit"][:10]} if r["commit"] else {}),
                               **{k: r[k] for k in ("when", "who", "what", "note") if r[k]},
                               **({"open": True} if r["open"] else {})} for r in rows[:limit]]
            return out
        key = change.strip().lower()
        hit = [r["commit"] for r in self._git_rows(rel, 500) if len(key) >= 7 and r["commit"].startswith(key)]
        if len(hit) != 1:
            raise NoteError("not_found", "이 노트의 이력에 없는 수정입니다.", fix="change 없이 불러 목록의 change 값을 넣으세요.")
        rev = self.revision(rel, hit[0])
        row, now = rev["row"], {x.strip() for x in readable(rev["current"]).splitlines()}
        text = diff(*(self._hide_gone(readable(rev[k] or ""), now) for k in ("before", "after")))
        out |= {"change": hit[0][:10], **{k: row[k] for k in ("when", "who", "what") if row[k]},
                "created": rev["before"] is None, "later_changes": rev["later"], "diff": text[:DIFF_MAX]}
        if len(text) > DIFF_MAX:
            out["diff_cut"] = f"바뀐 곳이 길어 앞 {DIFF_MAX:,}자만 있습니다."
        return out

    def _hide_gone(self, text: str, now: set[str]) -> str:
        """옛 글에만 있고 지금 노트에는 없는 줄에 민감한 값이 있으면 그 줄을 가린다. 지운 값이 이력으로 AI에게 다시 나가지 않게."""
        from ..masking import detect

        skip = self._sensitive_skip()
        lines = _PEM.sub("(지운 개인 키)", text).splitlines()
        for n in {f.line - 1 for f in detect("\n".join(lines), allow=self._check_allow()) if f.kind not in skip}:
            if lines[n].strip() not in now:
                lines[n] = "(민감 정보가 있던 줄이라 가림)"
        return "\n".join(lines)

    def restored_text(self, current: str, old: str) -> str | None:
        """옛 글(old)로 되돌린 노트 글. 본문과 사람·AI가 쓰는 속성만 옛것으로 하고 번호·만든이 같은 서버 속성은 지금 것을 지킨다.
        이미 같으면 None."""
        now, was = Note.parse(current), Note.parse(old)
        keep = set(SERVER_PROPS) - {"completed"}  # 끝낸 시각은 상태(state)와 함께 움직인다
        if "outdated" in (now.properties.get("status"), was.properties.get("status")):
            keep.discard("status")  # '지난 내용'으로 바꾼 것도 되돌린다. 검증 여부는 되돌리지 않는다
        props = {k: v for k, v in now.properties.items() if k in keep or k in was.properties}
        props.update({k: v for k, v in was.properties.items() if k not in keep})
        if (props, was.body.strip()) == (now.properties, now.body.strip()):
            return None
        was.properties = props
        return was.render()

    def restore_revision(self, agent: Agent, *, ref: str, commit: str, base_hash: str) -> dict[str, Any]:
        """사람이 노트를 그 수정 전 내용으로 되돌린다. 되돌린 것도 이력에 한 줄로 남아 다시 되돌릴 수 있다."""
        agent.require("full")
        with self._write_lock():
            rev = self.revision(ref, commit)
            rel, full = self._resolve(rev["path"])
            self._writable(rel)
            self.guard_work(rel, agent)
            if not same_version(full.read_bytes(), base_hash):
                raise NoteError("conflict", "그사이 노트가 바뀌었습니다. 바뀐 내용을 다시 확인해 주세요.")
            if rev["before"] is None:
                raise NoteError("bad_request", "처음 만든 때라 그 전 내용이 없습니다.")
            try:
                text = self.restored_text(rev["current"], rev["before"])
            except ValueError as e:
                raise NoteError("broken_note", "옛 내용의 형식이 깨져 있어 되돌릴 수 없습니다.") from e
            if text is None:
                raise NoteError("no_change", "지금 노트가 이미 그때 내용과 같습니다.")
            note = Note.parse(text)
            note.properties["updated"] = self._now().isoformat(timespec="seconds")
            when = rev["row"]["when"][:16].replace("T", " ")
            version = self._write(rel, full, note.render(), agent, f"되돌리기: {rel} ({when} 수정 전으로)")
        return {"ok": True, "path": rel, "version": version}

    # --- 검토 기록(의견·반영 내용) ---
    @staticmethod
    def _number_of(full: Path) -> int | None:
        try:
            return read_number(full.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return None

    def _head(self) -> str:
        if not self.git:
            return ""
        return subprocess.run(["git", "-C", str(self.root), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=False).stdout.strip()

    def _open_reviews(self, rel: str, full: Path) -> list[dict[str, str]]:
        return [{"at": e.at, "who": e.who, "comment": self.link_secrets(e.text)[0]}
                for e in pending(self.reviews.load(self._number_of(full), rel))]

    def _check_reply(self, note: Note, text: str) -> str:
        """에이전트가 보낸 반영 내용. 본문과 같은 민감 정보 검사를 거친다."""
        text = (text or "").strip()
        if len(text) > 2000:
            raise NoteError("too_large", "review_note가 너무 깁니다.", fix="무엇을 고쳤는지 한두 줄로 줄이세요.")
        if text:
            errs = [e for e in self.problems(Note(dict(note.properties), text)) if e.code in ("sensitive_content", "known_secret")]
            if errs:
                raise Problems(errs)
        return text

    def _add_reply(self, out: dict[str, Any], rel: str, full: Path, agent: Agent, text: str, *, commit: str) -> None:
        """반영 내용을 검토 기록에 적고 남은 의견을 처리됨으로 한다. 적지 않았는데 의견이 남아 있으면 결과로 알린다."""
        number = self._number_of(full)
        log = self.reviews.load(number, rel)
        if text:
            now = self._now().isoformat(timespec="seconds")
            close(log, now)
            log.append(Entry(now, agent.actor or agent.name, "reply", self.link_secrets(text)[0], commit=commit))
            self.reviews.save(number, rel, log)
        elif pending(log):
            out["open_review_comments"] = len(pending(log))
            out["review_hint"] = ("반영하지 않은 검토 의견이 있습니다. 의견대로 고쳤으면 edit_draft에 "
                                  "review_note(무엇을 고쳤는지 한 줄)만 보내 알리세요.")

    def move_old_reviews(self, only: str | None = None) -> int:
        """본문의 '검토 의견' 섹션을 검토 기록으로 옮긴다. 볼트마다 한 번 하고 표시를 남긴다.
        only를 주면 그 노트만(휴지통에서 되돌린 예전 노트). 옮긴 노트 수."""
        mark = self.root / REVIEW_DIR / ".moved"
        if only is None and mark.exists():
            return 0
        n = 0
        with self._write_lock():
            if only is None and mark.exists():
                return 0
            for rel in [only] if only else [r[0] for r in self.index.numbers()]:
                if numbered(rel) and rel.split("/", 1)[0] not in SEALED_FOLDERS:
                    n += self._move_old_review(rel)
            if only is None:
                mark.parent.mkdir(parents=True, exist_ok=True)
                mark.write_text(self._now().isoformat(timespec="seconds"), encoding="utf-8")
        return n

    def _move_old_review(self, rel: str) -> bool:
        _, full = self._resolve(rel)
        try:
            text = full.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        if REVIEW_SECTION not in text:
            return False
        rest, content = cut_section(text)
        entries = parse_section(content)
        if not entries:
            return False
        try:
            props = _parse(text.encode("utf-8"), rel).properties
        except NoteError:
            return False
        rows = self._git_rows(rel, 200)[::-1]  # 오래된 것부터
        minute = {id(r): r["when"][:16].replace("T", " ") for r in rows}
        used: set[str] = set()
        for e in entries:
            if e.kind != "comment":
                continue
            for r in rows:
                if (r["what"] in ("검토 의견", "다시 정리 요청") and r["who"] == e.who and minute[id(r)] == e.at
                        and r["commit"] not in used):
                    e.at, e.commit = r["when"], r["commit"]
                    used.add(r["commit"])
                    break
            else:
                e.at = self._local(e.at).isoformat(timespec="seconds")
        for i, e in enumerate(entries):
            prev = next((x for x in entries[i::-1] if x.kind == "comment"), entries[0])
            if e.kind == "reply":  # 시각이 없던 '반영함' 줄: 그 의견과 다음 의견 사이의 마지막 수정에 붙인다
                until = next((x.at for x in entries[i + 1:] if x.kind == "comment"), None)
                near = [r for r in rows if r["what"] in ("내용 덧붙임", "초안 다시 씀")
                        and r["when"] >= prev.at and (until is None or r["when"] < until)]
                if near:
                    e.at, e.who, e.commit = near[-1]["when"], near[-1]["who"], near[-1]["commit"]
                else:
                    e.at, e.who = prev.at if not e.at else self._local(e.at).isoformat(timespec="seconds"), e.who or "AI"
                for x in entries[:i]:
                    if x.kind == "comment" and not x.done:
                        x.done = e.at
        if props.get("status") not in ("draft", "new", *UNCHECKED):
            close(entries, self._now().isoformat(timespec="seconds"))
        number = read_number(text)
        log = self.reviews.load(number, rel)
        have = {(e.at, e.who, e.text) for e in log}  # 옮기다 멈췄다가 다시 할 때 겹치지 않게
        self.reviews.save(number, rel, [e for e in entries if (e.at, e.who, e.text) not in have] + log)
        try:
            self._write(rel, full, rest, Agent("note-server", "full"), f"검토 의견을 이력으로 옮김: {rel}", stamp_by=False)
        except (OSError, subprocess.CalledProcessError):
            pass  # 커밋할 것이 없는 경우 등. 노트 하나 때문에 서버가 못 뜨면 안 된다(기록은 이미 옮겼다)
        return True

    def _commit(self, rel: str, agent: Agent, message: str, *, actor: str | None = None) -> None:
        env = {**os.environ, "GIT_COMMITTER_NAME": "note-server", "GIT_COMMITTER_EMAIL": "note-server@vault.local"}
        subprocess.run(["git", "-C", str(self.root), "add", "--", rel], check=True, env=env, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.root), "commit", "-q", "--author",
             f"{agent.name} <{agent.name}@agent.vault.local>", "-m", self._trailer(message, actor or agent.actor),
             "--", rel],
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
                if not full.exists() or not same_version(full.read_bytes(), expect):
                    return False
            if full.exists() and full.read_text(encoding="utf-8") == text:
                return False
            self._write(rel, full, text, Agent(author, "full"), message)
            return True

    def system_remove(self, rel: str, author: str, message: str) -> bool:
        """서버 내부 작업용 지우기(90-meta만). 지웠으면 True."""
        if not rel.startswith("90-meta/"):
            raise NoteError("forbidden", "서버 내부 지우기는 90-meta에서만 합니다.")
        rel, full = self._resolve(rel, keep_ext=not rel.endswith(".md"))
        with self._write_lock():
            if not full.exists():
                return False
            full.unlink()
            self.index.update(rel)
            if self.git:
                env = {**os.environ, "GIT_COMMITTER_NAME": "note-server",
                       "GIT_COMMITTER_EMAIL": "note-server@vault.local"}
                tracked = subprocess.run(["git", "-C", str(self.root), "ls-files", "--error-unmatch", "--", rel],
                                         env=env, capture_output=True, check=False).returncode == 0
                if tracked:
                    subprocess.run(["git", "-C", str(self.root), "rm", "-q", "--cached", "--", rel],
                                   check=True, env=env, capture_output=True)
                    subprocess.run(["git", "-C", str(self.root), "commit", "-q", "--author",
                                    f"{author} <{author}@agent.vault.local>", "-m", message, "--", rel],
                                   check=True, env=env, capture_output=True)
            return True

    def rename_inbox(self, author: str, rel: str, new_rel: str) -> None:
        """수집함 노트의 파일 이름을 바꾼다(이름에 비밀값이 든 것을 뒤늦게 알았을 때). 번호는 노트 속성에 있어 그대로다."""
        if not (rel.startswith(INBOX + "/") and new_rel.startswith(INBOX + "/")):
            raise NoteError("bad_request", "수집함 노트만 이름을 바꿀 수 있습니다.")
        _, full = self._resolve(rel)
        _, dest = self._resolve(new_rel)
        with self._write_lock():
            if dest.exists():
                raise NoteError("exists", "같은 이름의 노트가 있습니다.")
            os.replace(full, dest)
            self.index.update(rel)
            self.index.update(new_rel)
            self._git_untrack(rel, author, f"수집함 이름 바꿈: {new_rel}")

    # --- 지우기(휴지통) ---
    # 지운 노트는 볼트의 .note-server/trash/<id>/ 로 옮긴다(git·WebDAV·색인 밖). TRASH_DAYS가 지나면 비운다.
    # 되돌리면 원래 경로·번호 그대로 돌아온다. git 기록에도 지운 커밋·되돌린 커밋이 남는다.
    def _git_untrack(self, rel: str, author: str, message: str, actor: str | None = None) -> None:
        if not self.git:
            return
        env = {**os.environ, "GIT_COMMITTER_NAME": "note-server", "GIT_COMMITTER_EMAIL": "note-server@vault.local"}
        tracked = subprocess.run(["git", "-C", str(self.root), "ls-files", "--error-unmatch", "--", rel],
                                 env=env, capture_output=True, check=False).returncode == 0
        if tracked:
            subprocess.run(["git", "-C", str(self.root), "rm", "-q", "--cached", "--", rel],
                           check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(self.root), "commit", "-q", "--author",
                            f"{author} <{author}@agent.vault.local>", "-m",
                            self._trailer(message, actor or actor_of(author)), "--", rel],
                           check=True, env=env, capture_output=True)

    def _check_deletable(self, rel: str, note: Note, agent: Agent) -> None:
        agent.require("draft")
        if rel.startswith(INBOX + "/"):  # 수집함: 사람(웹 화면, full)만 지운다. 에이전트는 고치지도 지우지도 않는다
            if agent.grade != "full":
                raise NoteError("forbidden", "수집함 노트는 AI가 지울 수 없습니다.",
                                fix="사용자에게 웹 노트 화면의 '삭제' 버튼으로 지우라고 안내하세요.")
            return
        self._writable(rel)
        if rel.startswith("90-meta/"):
            raise NoteError("forbidden", "90-meta는 서버가 관리하는 폴더라 지울 수 없습니다.")
        if agent.grade == "full":
            return
        if note.properties.get("type") == "task":
            return  # 일정은 진행 상황이라 update_task처럼 draft 등급이면 지울 수 있다
        if note.properties.get("type") == "area" or rel.startswith(AREAS + "/"):
            raise NoteError("forbidden", "영역 노트는 AI가 지울 수 없습니다.",
                            fix="영역 정리는 사용자에게 웹 설정 화면의 '영역'에서 하도록 안내하세요.")
        if note.properties.get("status") == "verified":
            raise NoteError(
                "verified_note", "검증된(verified) 노트는 AI가 지울 수 없습니다.",
                fix="사용자에게 웹 노트 화면의 '삭제' 버튼으로 지우라고 안내하세요. 내용이 틀린 노트면 "
                    "propose_edit로 status='outdated'를 제안할 수 있습니다.",
            )
        if note.properties.get("author") != agent.name:
            raise NoteError(
                "forbidden", "AI는 자기가 만든 노트(와 일정)만 지울 수 있습니다.",
                fix="사용자에게 웹 노트 화면의 '삭제' 버튼으로 지우라고 안내하세요. 내용이 틀린 노트면 "
                    "status='outdated'로 바꾸도록 알리세요.",
            )

    def delete(self, agent: Agent, *, note: str, base_hash: str | None = None, reason: str = "",
               working: bool = False) -> dict[str, Any]:
        """노트(일정 포함)를 휴지통으로 옮긴다. base_hash를 주면 그사이 바뀌었을 때 거부한다.
        working: 잠근 작업이 스스로 지우는 것이라 작업 잠금을 보지 않는다."""
        with self._write_lock():
            rel = self.locate(note)
            _, full = self._resolve(rel)
            if not full.exists():
                raise NoteError("not_found", f"노트를 찾지 못했습니다: {note}")
            data = full.read_bytes()
            parsed = _parse(data, rel)
            self._check_deletable(rel, parsed, agent)
            if not working:
                self.guard_work(rel, agent)
            if base_hash and version_hash(data) != base_hash:
                raise NoteError("conflict", "그사이 노트가 바뀌었습니다. 다시 읽고 확인한 뒤 지우세요.")
            now = self._now()
            tid = now.strftime("%Y%m%d%H%M%S") + "-" + os.urandom(3).hex()
            box = self.root / TRASH_DIR / tid
            (box / rel).parent.mkdir(parents=True, exist_ok=True)
            os.replace(full, box / rel)
            meta = {"id": tid, "path": rel, "title": full.stem, "number": parsed.properties.get("number"),
                    "type": parsed.properties.get("type"), "by": agent.name, "at": now.isoformat(timespec="seconds"),
                    "reason": reason.strip()[:300]}
            (box / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
            self.index.update(rel)
            gone = self.proposals.for_note(rel)
            for p in gone:
                self.proposals.remove(p.id)
            self._settle_inbox([x for p in gone for x in self._proposal_inbox(p)])
            self._git_untrack(rel, agent.name, f"삭제: {rel}" + (f" ({meta['reason']})" if meta["reason"] else ""),
                              agent.actor)
        self.purge_trash()
        return {"ok": True, "deleted": rel, "trash_id": tid, "number": meta["number"],
                "message": f"휴지통으로 옮겼습니다. {TRASH_DAYS}일 안에 restore_note('{tid}')로 되돌릴 수 있습니다."}

    def trash(self) -> list[dict[str, Any]]:
        """휴지통 목록(최근 지운 것 먼저)."""
        root = self.root / TRASH_DIR
        if not root.is_dir():
            return []
        out = []
        for box in root.iterdir():
            try:
                meta = json.loads((box / "meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (box / meta.get("path", "")).is_file():
                out.append(meta)
        return sorted(out, key=lambda m: m.get("at", ""), reverse=True)

    def _trash_box(self, tid: str) -> Path:
        if not re.fullmatch(r"\d{14}-[0-9a-f]{6}", tid or ""):
            raise NoteError("not_found", "휴지통에 그런 항목이 없습니다.", fix="list_trash로 id를 확인하세요.")
        box = self.root / TRASH_DIR / tid
        if not (box / "meta.json").is_file():
            raise NoteError("not_found", "휴지통에 그런 항목이 없습니다.", fix="list_trash로 id를 확인하세요.")
        return box

    def restore(self, agent: Agent, trash_id: str) -> dict[str, Any]:
        """휴지통의 노트를 원래 자리로 되돌린다. 같은 경로에 새 노트가 생겼으면 거부한다."""
        agent.require("draft")
        with self._write_lock():
            box = self._trash_box(trash_id)
            meta = json.loads((box / "meta.json").read_text(encoding="utf-8"))
            rel, full = self._resolve(meta["path"])
            src = box / rel
            if not src.is_file():
                raise NoteError("not_found", "휴지통 항목의 파일이 없습니다.")
            if full.exists():
                raise NoteError("exists", f"같은 자리에 이미 노트가 있습니다: {rel}",
                                fix="그 노트의 이름을 바꾸거나 지운 뒤 다시 되돌리세요.")
            full.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, full)
            shutil.rmtree(box, ignore_errors=True)
            self.index.update(rel)
            if self.git:
                self._commit(rel, agent, f"복원: {rel}")
        self.move_old_reviews(rel)
        return {"ok": True, "path": rel, "number": meta.get("number"), "version": version_hash(full.read_bytes())}

    def erase(self, agent: Agent, trash_ids: list[str] | None = None) -> int:
        """휴지통 항목을 아주 지운다(되돌릴 수 없음). trash_ids가 None이면 휴지통 전체. 사람 화면 전용(full).
        git 기록의 예전 판은 남는다. 지운 개수."""
        agent.require("full")
        root = self.root / TRASH_DIR
        with self._write_lock():
            if trash_ids is None:
                boxes = [b for b in root.iterdir() if b.is_dir()] if root.is_dir() else []
            else:
                boxes = [self._trash_box(t) for t in dict.fromkeys(trash_ids)]
            for box in boxes:
                self._drop_box(box)
        return len(boxes)

    def _drop_box(self, box: Path) -> None:
        """휴지통 항목과 그 노트의 검토 기록을 아주 지운다."""
        try:
            n = json.loads((box / "meta.json").read_text(encoding="utf-8")).get("number")
        except (OSError, ValueError, AttributeError):
            n = None
        shutil.rmtree(box, ignore_errors=True)
        if isinstance(n, int) and n not in {r[1] for r in self.index.numbers()}:
            self.reviews.remove(n)
            self.asks.remove(n)

    def purge_trash(self, days: int | None = None) -> int:
        """TRASH_DAYS(기본 30일)가 지난 휴지통 항목을 아주 지운다. 지운 개수."""
        root = self.root / TRASH_DIR
        if not root.is_dir():
            return 0
        limit = (self._now() - timedelta(days=TRASH_DAYS if days is None else days)).strftime("%Y%m%d%H%M%S")
        n = 0
        for box in root.iterdir():
            if box.is_dir() and box.name[:14] < limit:
                self._drop_box(box)
                n += 1
        return n

    # --- 읽기 ---
    def read(self, ref: str) -> dict[str, Any]:
        rel = self.locate(ref)
        if rel.split("/", 1)[0] in SEALED_FOLDERS:
            return {
                "ok": True, "path": rel, "title": PurePosixPath(rel).stem, "sealed": True,
                "message": "비밀 노트입니다. 본문은 열람할 수 없습니다. 값은 사람이 옵시디언에서 확인합니다.",
            }
        _, full = self._resolve(rel)
        data = full.read_bytes()
        note = _parse(data, rel)
        backlinks = self._backlinks(PurePosixPath(rel).stem)
        out = {
            "ok": True, "path": rel, "title": full.stem, "number": note.properties.get("number"),
            "version": version_hash(data),
            "properties": note.properties, "body": note.body,
            "sections": [s.name for s in note.sections], "backlinks": backlinks,
        }
        view = self.areas()
        a = view.area_of(rel)
        if a:
            out["area"] = view.path_of(a)
            if view.source_of(rel) in ("project", "customer"):
                out["area_from"] = view.source_of(rel)
        if note.properties.get("type") == "task":
            links = []
            for key, label in (("prev", "앞선 일"), ("next", "다음 일")):
                for x in self.chain(rel)[key]:
                    sec = Note.parse(x["body"]).section(progress.SECTION)
                    e = progress.last(progress.parse(sec.content)) if sec else None
                    links.append({"relation": label, "number": x["number"], "title": x["title"], "state": x["state"],
                                  "due": x["due"], **({"last": f"{e.when}: {e.text}".removeprefix(": ")} if e else {})})
            if links:
                out["chain"] = links
        props = self.proposals.for_note(rel)
        if props:
            out["proposals"] = [p.summary() for p in props]
        comments = self._open_reviews(rel, full)
        if comments:
            out["review_comments"] = comments
        asks = self.open_asks().get(rel)
        if asks:
            out["unsure"] = [{k: v for k, v in (("kind", a.kind), ("question", a.question), ("why", a.why), ("text", a.text),
                                                ("property", a.property), ("options", a.options), ("lines", a.lines)) if v}
                             for a in asks]
        return out

    def fresh_inbox(self) -> None:
        """수집함은 다른 컨테이너가 쓴다. '정리'를 누르자마자 AI가 찾아도 보이게, 바뀌었으면 바로 색인을 맞춘다."""
        sig = []
        for p in sorted((self.root / INBOX).glob("*.md")):
            try:
                sig.append((p.name, p.stat().st_mtime_ns))
            except OSError:
                continue
        if sig != self._inbox_sig:
            self.index.sync()
            self._inbox_sig = sig

    def _unchecked(self, rel: str) -> bool:
        return rel.startswith(INBOX + "/") and (self.index.get_meta(rel) or {}).get("status") in UNCHECKED

    def guard_unchecked(self, rel: str) -> None:
        """사람이 아직 확인하지 않은 수집함 노트는 외부 AI에게 열지 않는다."""
        if not self._unchecked(rel):
            return
        if (self.index.get_meta(rel) or {}).get("status") == "waiting":
            raise NoteError("inbox_waiting", "아직 받아쓰는 중인 수집함 노트입니다.",
                            fix="받아쓰기가 끝나고 사용자가 확인한 뒤에 정리하세요.")
        raise NoteError("inbox_unchecked", "사용자가 아직 확인하지 않은 수집함 노트라 열 수 없습니다.",
                        fix="사용자에게 웹의 알림 화면 '확인 대기'에서 훑어보고 '정리'를 눌러 달라고 안내하세요.")

    def read_for_agent(self, ref: str) -> dict[str, Any]:
        self.maybe_sync()
        self.fresh_inbox()
        self.guard_unchecked(self.locate(ref))
        out = self.read(ref)
        if out.get("backlinks"):
            out["backlinks"] = [p for p in out["backlinks"] if not self._unchecked(p)]
        return out

    def _backlinks(self, title: str) -> list[str]:
        return self.index.backlinks(title)

    def search(self, query: str, area: str | None = None, commented: bool = False, **filters: Any) -> dict[str, Any]:
        """area를 주면 그 영역과 하위 영역의 노트만. commented면 반영하지 않은 검토 의견이 있는 노트만."""
        self.maybe_sync()
        if filters.get("hide"):  # 외부 AI가 찾는 것
            self.fresh_inbox()
        view = self.areas()
        if area:
            filters["paths"] = view.paths_in(self._resolve_area(area))
        counts = self.reviews.open_counts()
        waiting = {r[0]: counts[r[1]] for r in self.index.numbers() if r[1] in counts} if counts else {}
        if commented:
            filters["paths"] = set(waiting) & filters.get("paths", set(waiting))
        limit, offset = max(1, min(filters.pop("limit", 10), 200)), max(0, filters.pop("offset", 0))
        if filters.get("type"):
            self._type_filter(filters)
        found = self.index.found(query, **filters)
        hits = [h for h, _ in found]
        near = self.near(query, hits, **filters)
        if near and hits and hits[0].partial:
            hits = []  # 일부 낱말만 맞은 노트보다 뜻이 비슷한 노트가 낫다
        every = hits + near
        hits = every[offset: offset + limit]
        self.index.mark(query, [x for x in found if any(x[0] is h for h in hits)])
        results = []
        for h in hits:
            d = h.to_dict()
            a = view.area_of(h.path)
            if a:
                d["area"] = view.path_of(a)
            if h.path in waiting:
                d["review_comments"] = waiting[h.path]
            results.append(d)
        out: dict[str, Any] = {"ok": True, "count": len(hits), "total": len(every), "results": results}
        if offset + limit < len(every):
            out["has_more"], out["next_offset"] = True, offset + limit
        live = [h for h in hits if not h.old and not h.meaning]  # 지난 내용은 뒤에 있고, 고를 후보로 치지 않는다
        if hits and hits[0].meaning:
            out["hint"] = "글자가 맞는 노트는 없고 뜻이 비슷한 노트입니다. read_note로 읽어 찾던 노트가 맞는지 확인하세요."
        elif hits and hits[0].partial:
            out["partial"] = True
            out["hint"] = "모든 낱말이 맞는 노트가 없어 일부만 맞는 노트입니다. 찾던 노트가 맞는지 확인하고, 아니면 다른 표현으로 다시 찾아보세요."
        elif query.strip() and not offset and len(live) >= 2 and live[0].score > 0 and live[1].score >= live[0].score * 0.8:
            out["ambiguous"] = True
            out["hint"] = "후보가 비슷합니다. 추측하지 말고 사용자에게 어느 것인지 물어보세요."
        if not hits:
            out["hint"] = "이 뒤로는 결과가 없습니다." if every else "결과가 없습니다. 다른 표현이나 필터를 빼고 다시 찾아보세요."
        return out

    def _type_filter(self, filters: dict[str, Any]) -> None:
        """type에 틀 이름이나 화면 이름을 줘도 찾게 한다. 요청·장애와 할 일·일정은 저장할 때 모두 task라 속성으로 가른다:
        요청·장애(issue)는 form으로, 일정(event)은 날짜(date)가 있는 일, 할 일(todo)은 없는 일."""
        name = str(filters["type"]).strip()
        tpl = self.templates.find(name)
        kind = tpl.type if tpl else name
        if not tpl and kind not in TYPES and kind != "inbox" and not self.index.list(type=kind):
            raise NoteError("unknown_type", f"알 수 없는 종류: {name}",
                            fix=f"type은 {', '.join(sorted({'inbox', 'task', *TYPES, *self.templates.all()}))} 중 하나입니다.")
        filters["type"] = kind
        if not tpl or kind != "task" or tpl.key == "task":
            return
        got = set()
        for r in self.index.context_rows():
            form, dated = r["props"].get("form") or "", bool(r["props"].get("date"))
            if r["type"] == "task" and (form == tpl.form if tpl.form else not form and dated == (tpl.key == "event")):
                got.add(r["path"])
        filters["paths"] = got & filters.get("paths", got)

    def near(self, query: str, hits: list[Hit], **filters: Any) -> list[Hit]:
        """뜻이 비슷한 노트. 같은 필터를 거치고, 글자로 이미 나온 노트와 지난 내용은 뺀다."""
        if not query.strip() or self.meaning.embed is None:
            return []
        filters.pop("limit", None)
        pool = {h.path: h for h in self.index.pool(**filters)}
        have = {h.path for h in hits if not h.partial}
        out = []
        # 글자가 모두 맞는 노트가 있으면 뜻만 비슷한 노트는 더 가까운 것만 붙인다. 필터에 걸려 빠진 것도 있는 것으로 친다
        exact = have or any(not h.partial for h, _ in self.index.found(query, hide=filters.get("hide", frozenset())))
        for n in self.meaning.near(query, pool, MIN_BESIDE if exact else MIN_SCORE):
            if n.path not in have:
                h = pool[n.path]
                h.meaning, h.score, h.matched, h.section, h.passage = True, n.score, ["meaning"], n.piece.section, n.piece.text
                out.append(h)
        return out

    def alike(self, rel: str, paths: Iterable[str]) -> list[tuple[str, str]]:
        """노트 rel과 뜻이 비슷한 노트와 그 대목. 사람이 끊은 짝은 뺀다."""
        d = self.links.load()

        def number(p: str) -> int | None:
            return (self.index.get_meta(p) or {}).get("number")

        me = number(rel)
        pool = {p for p in paths if not cut_between(d, me, number(p))}
        return [(n.path, n.piece.text) for n in self.meaning.like(rel, pool, PAIR_MIN)]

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
                "검증된(verified) 노트는 직접 고칠 수 없습니다.",
                fix="propose_edit로 수정 제안을 보내세요. 사람이 승인 화면에서 반영하면 바뀝니다.",
            )
        # 검증 전 노트는 누가 만들었든 고친다. 잘못 고친 것은 이력에서 되돌린다(2026-12-26 사용자 결정)
        if agent.grade == "draft" and (status not in ("draft", "outdated") or note.properties.get("type") == "area"):
            raise NoteError("forbidden", "초안 등급으로는 고칠 수 없는 노트입니다(영역·수집함 등).")

    def create(
        self,
        agent: Agent,
        *,
        type: str,
        title: str,
        properties: dict[str, Any] | None = None,
        sections: dict[str, str] | None = None,
        lead: str = "",
        strict: bool = False,
        unsure: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """type은 틀 이름(예: talk, issue)이나 화면 이름(예: 대화). strict면 틀의 요약·항목·분량까지 검사한다(AI가 쓸 때).
        unsure는 AI가 헷갈린 곳(asks.py)."""
        agent.require("draft")
        tpl = self.templates.find(type)
        if tpl is not None:
            type = tpl.type
            if tpl.form:
                properties = {**(properties or {}), "form": tpl.form}
            elif type == "task" and (properties or {}).get("form"):
                tpl = self.templates.find(str(properties["form"])) or tpl
        if strict and type in RETIRED:
            raise NoteError("retired_type", f"'{type}' 노트는 더 만들지 않습니다.",
                            fix=f"작업 경과는 {RETIRED[type]}(요청·장애)의 '경과'에 적으세요. create_task(form=\"issue\")나 update_task를 쓰세요.")
        with self._write_lock():
            self.index.sync()
            if type == "task" and (properties or {}).get("follows"):
                properties = {**properties, "follows": self._follow_links(properties["follows"])}
            asks = self.check_asks(unsure, "\n".join([str((properties or {}).get("summary") or ""), lead,
                                                     *(str(x) for x in (sections or {}).values())]), agent)
            out = self._create_locked(agent, type, title, properties, sections, lead,
                                      template=tpl if strict else None)
            if out.get("already_saved"):
                return out
            if type == "meeting":
                rel = out["path"]
                _, full = self._resolve(rel)
                tasks = self._extract_tasks(rel, full, agent)
                if tasks:
                    out["tasks"] = tasks
                    out["version"] = version_hash(full.read_bytes())
            made = _parse(self._resolve(out["path"])[1].read_bytes(), out["path"])
            if agent.via or strict or asks:  # AI가 쓴 노트만. 사람이 웹에서 만든 것은 묻지 않는다
                self.add_asks(out, out["path"], asks)
                self.unsure_hint(out, link_targets(made.properties.get("source")), bool(asks))
            self._add_link_hints(out, out["title"], made, new=strict)
            if strict:  # AI가 쓸 때만: 같은 일을 두 노트로 나누지 않게 알린다
                tasks = self._near_tasks(skip=out["path"])
                same = same_task_hint(out["title"], made, tasks) + cause_hint(made)
                if same:
                    out["link_hints"] = same + out.get("link_hints", [])
        return out

    def _near_tasks(self, skip: str = "") -> list[OpenTask]:
        """끝나지 않은 일정과 최근에 끝난 일정(같은 일·앞선 일 알림의 후보)."""
        out = []
        since = (self._now().date() - timedelta(days=RECENT_DONE_DAYS)).isoformat()
        for m in self.index.list(type="task"):
            if m["path"] == skip:
                continue
            try:
                note = _parse(self._resolve(m["path"])[1].read_bytes(), m["path"])
            except (NoteError, OSError):
                continue
            pr = note.properties
            if pr.get("state") == "done" and str(pr.get("completed") or "")[:10] <= since:
                continue
            out.append(OpenTask(m["path"], m["title"], m["number"], str(pr.get("state") or "todo"), str(_fmt(pr.get("due")) or ""),
                                link_targets(pr.get("customer")), link_targets(pr.get("project")), note))
        return out

    def _follow_links(self, value: Any, rel: str = "") -> list[str]:
        """앞선 일로 준 이름·번호를 일정 노트 링크로. rel은 이 일정의 경로(자기 자신이나 뒤따르는 일은 앞선 일이 될 수 없다)."""
        after = {rel, *(x["path"] for x in self.chain(rel)["next"])} if rel else set()
        out: list[str] = []
        for x in value if isinstance(value, list) else [value]:
            x = str(x).strip()
            if not x:
                continue
            p = self.locate((link_targets(x) or [x])[0])
            if (self.index.get_meta(p) or {}).get("type") != "task":
                raise NoteError("not_task", f"앞선 일은 일정 노트만 됩니다: {x}", fix="지식 노트나 기록은 related로 이으세요.")
            if p in after:
                raise NoteError("bad_property", f"이 일이나 이 일에 이어진 일은 앞선 일이 될 수 없습니다: {x}",
                                fix="먼저 한 일을 나중 일의 follows에 넣으세요.", details={"property": "follows"})
            link = f"[[{PurePosixPath(p).stem}]]"
            if link not in out:
                out.append(link)
        return out

    def _task_at(self, rel: str) -> Note | None:
        try:
            note = _parse(self._resolve(rel)[1].read_bytes(), rel)
        except (NoteError, OSError):
            return None
        return note if note.properties.get("type") == "task" else None

    def chain(self, rel: str) -> dict[str, list[dict[str, Any]]]:
        """이어진 일. prev: 앞선 일(가까운 것부터), next: 다음 일(가까운 것부터). 다음 일은 저쪽의 follows에서 찾는다."""
        def before(p: str, note: Note) -> list[str]:
            return [q for t in link_targets(note.properties.get("follows")) if (q := self.index.path_of(t))]

        def after(p: str, note: Note) -> list[str]:
            name = PurePosixPath(p).stem.lower()
            return [q for q in self._backlinks(PurePosixPath(p).stem) if q != p and (n := self._task_at(q))
                    and name in (t.lower() for t in link_targets(n.properties.get("follows")))]

        out: dict[str, list[dict[str, Any]]] = {"prev": [], "next": []}
        for key, step in (("prev", before), ("next", after)):
            seen, queue = {rel}, [rel]
            while queue and len(out[key]) < MAX_CHAIN:
                p = queue.pop(0)
                note = self._task_at(p)
                if note is None:
                    continue
                if p != rel:
                    pr = note.properties
                    out[key].append({"path": p, "title": PurePosixPath(p).stem, "number": pr.get("number"),
                                     "state": str(pr.get("state") or "todo"), "due": _fmt(pr.get("due")),
                                     "completed": _fmt(pr.get("completed")), "body": note.body})
                for q in step(p, note):
                    if q not in seen:
                        seen.add(q)
                        queue.append(q)
        return out

    def _inbox_numbers(self, names: list[str]) -> list[int]:
        """수집함 노트 이름 → 번호(경과에 적는 '자료')."""
        out = []
        for name in names:
            rel = self.index.path_of(name)
            n = (self.index.get_meta(rel) or {}).get("number") if rel and rel.startswith(INBOX + "/") else None
            if n:
                out.append(n)
        return out

    def _add_link_hints(self, out: dict[str, Any], title: str, note: Note, new: bool = False) -> None:
        """연결 규칙에서 빠진 것을 결과에 붙인다. 저장은 막지 않는다. new면 AI가 방금 만든 노트."""
        def alike(paths: set[str]) -> list[tuple[str, str]]:
            """뜻이 비슷한 노트와 그 대목. 사람이 끊은 짝은 빼고."""
            d, number = self.links.load(), note.properties.get("number")
            pool = {p for p in paths if not cut_between(d, number, (self.index.get_meta(p) or {}).get("number"))}
            text = f"{title}. {note.properties.get('summary') or note.lead or note.body}"
            return [(n.path, n.piece.text) for n in self.meaning.near(text, pool) if n.score >= ALIKE]

        hints = link_hints(title, note, self.index.note_rows(), self.index.texts(), self._backlinks(title),
                           alike=alike, new=new)
        if hints:
            out["link_hints"] = hints

    def _create_locked(
        self,
        agent: Agent,
        type: str,
        title: str,
        properties: dict[str, Any] | None,
        sections: dict[str, str] | None,
        lead: str,
        *,
        message: str = "create_note",
        template: Template | None = None,
        repeat_day: date_type | None = None,
    ) -> dict[str, Any]:
        """잠금 안에서 부른다. repeat_day는 반복 일정에서 규칙이 정한 날(서버가 다음 회차를 만들 때)."""
        spec = TYPES.get(type)
        if spec is None:
            raise NoteError("unknown_type", f"알 수 없는 종류입니다: {type}", details={"types": sorted(TYPES)})
        props = dict(properties or {})
        reserved = sorted(set(props) & SERVER_PROPS)
        if reserved:
            raise NoteError("reserved_property", f"서버가 정하는 속성입니다: {', '.join(reserved)}", fix="빼고 다시 보내세요.")
        if props.get("source"):
            props["source"] = self._source_links(props["source"])
        if props.get("source") and not is_person(agent):
            self._guard_sources(props["source"])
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
        if type == "task":
            _normalize_dates(props)
            if not props.get("state"):
                props["state"] = "todo"
                filled["state"] = "todo"
            if props.get("repeat"):
                props["repeat"] = self._repeat_rule(props["repeat"], props.get("estimated"))
                self._set_repeat_day(props, repeat_day)

        if type in DATED_RECORDS and props.get("date") in (None, ""):
            props["date"] = filled["date"] = now.date().isoformat()

        errs = check_title(title, dated=spec.dated_name)
        if template is not None:
            ignored = self.profile.ignored_rules()
            errs.extend(e for e in check_new(template, props, sections or {}) if e.code not in ignored)
        if type == "task":
            errs.extend(self._check_category(props.get("category")))
        existing = self.index.titles()
        clash = existing.get(title.lower())
        def made() -> dict[str, Any] | None:
            return self._already_made(clash, sent_props, sections or {}, lead, agent) if clash and not is_person(agent) else None

        sent_props = dict(props)
        if out := made():
            return out
        if clash and (type == "task" or type in DATED_RECORDS):
            # 같은 이름의 일정·기록이 또 있을 수 있다 (정기 점검, 같은 사람과의 통화 등): 날짜를 붙여 구분한다
            day = day_of(props.get("date")) or day_of(props.get("due"))
            if day:
                title = f"{title} ({day.isoformat()})"
                filled["title"] = title
                clash = existing.get(title.lower())
                if out := made():
                    return out
        if clash:
            errs.append(NoteError(
                "duplicate", f"같은 이름의 노트가 있습니다: {clash}",
                fix="새로 만들지 말고 기존 노트를 갱신하세요 (append_section, set_properties, update_task).",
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
        if proj and "customer" not in props and type in ("log", "meeting", "talk", "interview", "decision", "troubleshooting", "task"):
            ppath = self.index.path_of(proj[0])
            if ppath:
                pnote = Note.parse((self.root / ppath).read_text(encoding="utf-8"))
                cust = pnote.properties.get("customer")
                if cust:
                    props["customer"] = cust
                    filled["customer"] = cust

        try:
            if type == "area":
                self._check_new_area(title, props, agent, filled)
            else:
                self._area_for_new(type, props, agent, filled)
        except NoteError as e:
            errs.append(e)

        ordered: dict[str, Any] = {"type": type}
        ordered.update(props)
        ordered["number"] = 0  # 검사를 통과하면 아래에서 진짜 번호를 넣는다
        if type == "task":
            if ordered.get("state") == "done":
                ordered["completed"] = now.isoformat(timespec="minutes")
        ordered.update({
            "status": "draft", "author": agent.name,
            "created": now.date().isoformat(), "updated": now.isoformat(timespec="seconds"),
        })
        secs = dict(sections or {})
        if props.get("form") == "issue" and str(secs.get(progress.SECTION) or "").strip():
            secs[progress.SECTION] = progress.sign_all(secs[progress.SECTION], agent.actor,
                                                       self._inbox_numbers(link_targets(props.get("source"))))
        order = [x.name for x in template.sections] if template else spec.required_sections
        sec_list = [Section(n, secs.pop(n)) for n in order if n in secs]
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
        note.properties["number"] = filled["number"] = self._take_number()
        version = self._write(rel, full, note.render(), agent, f"{message}: {rel}")
        done = self._mark_inbox_done(props.get("source"), title, agent)
        if done:
            filled["inbox_done"] = done
        return {"ok": True, "path": rel, "title": title, "number": filled["number"], "version": version,
                "filled_by_server": filled, "status": "draft"}

    def _already_made(self, rel: str, props: dict[str, Any], sections: dict[str, str], lead: str, agent: Agent) -> dict[str, Any] | None:
        """AI가 똑같은 노트를 다시 보냈으면(저장 뒤 답을 받지 못해 되풀이한 요청) 이미 있는 노트를 돌려준다.
        오늘 만든 노트이고 보낸 속성과 본문이 모두 그대로일 때만. 그사이 고친 노트면 None."""
        try:
            data = self._resolve(rel)[1].read_bytes()
            note = _parse(data, rel)
        except (NoteError, OSError):
            return None

        def same(a: str, b: str | None) -> bool:
            return b is not None and (a.strip() == b.strip() or self.link_secrets(a.strip())[0] == b.strip())

        if note.properties.get("type") == "inbox" or note.properties.get("status") != "draft":
            return None
        if day_of(note.properties.get("created")) != self._now().date():
            return None
        if any(not _same(note.properties.get(k), v) for k, v in props.items()):
            return None
        sent = {k: str(v) for k, v in sections.items() if str(v).strip()}
        if progress.SECTION in sent and props.get("form") == "issue":
            sent[progress.SECTION] = progress.sign_all(sent[progress.SECTION], agent.actor,
                                                       self._inbox_numbers(link_targets(props.get("source"))))
        have = {s.name: s.content for s in note.sections if s.content.strip()}
        if set(sent) != set(have) or not all(same(v, have[k]) for k, v in sent.items()) or (lead.strip() and not same(lead, note.lead)):
            return None
        return {"ok": True, "path": rel, "title": PurePosixPath(rel).stem, "number": note.properties.get("number"),
                "version": version_hash(data), "status": "draft", "already_saved": True,
                "message": "똑같은 노트가 이미 저장돼 있어 새로 만들지 않았습니다."}

    def reopen_inbox(self, reviewer: str, *, path: str, base_hash: str, comment: str = "") -> dict[str, Any]:
        """사람이 수집함 노트를 AI에게 다시 정리하라고 돌려보낸다: status를 new로, 의견은 검토 기록에.
        사람 화면 전용. 처리된(done) 노트도, 아직 새(new) 노트에 의견만 붙이는 것도 된다."""
        who = Agent(reviewer, "full")
        with self._write_lock():
            rel = self.locate(path)
            if not rel.startswith(INBOX + "/"):
                raise NoteError("bad_request", "수집함 노트만 다시 정리 요청을 보낼 수 있습니다.")
            self.guard_work(rel, who)
            _, full = self._resolve(rel)
            data = full.read_bytes()
            if version_hash(data) != base_hash:
                raise NoteError("conflict", "그사이 노트가 바뀌었습니다. 다시 열어 주세요.")
            note = _parse(data, rel)
            text = comment.strip()
            if note.properties.get("status") == "new" and not text:
                raise NoteError("empty_comment", "아직 정리 전인 노트예요. 다시 보내려면 의견을 적어 주세요.")
            now = self._now().isoformat(timespec="seconds")
            note.properties["status"] = "new"
            note.properties.pop("tidied_by", None)
            note.properties["updated"] = now
            version = self._write(rel, full, note.render(), who, f"수집함 다시 정리 요청: {rel}")
            if text:
                self._add_comment(rel, full, reviewer, text, now, commit=self._head())
        return {"ok": True, "path": rel, "version": version, "status": "new"}

    def _add_comment(self, rel: str, full: Path, reviewer: str, text: str, now: str, *, commit: str = "") -> None:
        number = self._number_of(full)
        log = self.reviews.load(number, rel)
        log.append(Entry(now, reviewer, "comment", self.link_secrets(text)[0], commit=commit))
        self.reviews.save(number, rel, log)

    # --- 수집함 노트를 기존 노트에 병합 ---
    def _inbox_refs(self, inbox: list[str] | str | None) -> list[str]:
        """에이전트가 준 수집함 노트 이름·번호를 노트 이름으로. 수집함 노트가 아니면 거부한다."""
        out: list[str] = []
        if inbox:
            self.fresh_inbox()
        for ref in [inbox] if isinstance(inbox, str) else inbox or []:
            if not str(ref).strip():
                continue
            rel = self.locate(str(ref))
            if not rel.startswith(INBOX + "/"):
                raise NoteError("bad_request", f"수집함 노트가 아닙니다: {ref}",
                                fix="inbox에는 내용을 가져온 수집함(00-inbox) 노트의 이름이나 번호를 넣으세요.")
            _, full = self._resolve(rel)
            self.guard_unchecked(rel)
            if _parse(full.read_bytes(), rel).properties.get("status") == "waiting":
                raise NoteError("inbox_waiting", f"아직 받아쓰는 중인 수집함 노트입니다: {ref}",
                                fix="받아쓰기가 끝나 status가 new가 된 뒤에 정리하세요.")
            self._guard_tidied(rel)
            name = PurePosixPath(rel).stem.strip()
            if name not in out:
                out.append(name)
        return out

    def _guard_tidied(self, rel: str) -> None:
        """AI가 정리하면 안 되는 수집함 노트: 사람이 이미 정리한 것, 로컬 AI가 다시 쓰고 있는 것."""
        if self._inbox_props(rel).get("tidied_by"):
            raise NoteError("inbox_tidied", f"사용자가 이미 정리한 수집함 노트입니다: {PurePosixPath(rel).stem}",
                            fix="이 자료로 노트를 만들거나 고치지 말고, 사용자가 이미 정리했다고 알리세요.")
        if (w := self.work_of(rel)) and w["local"]:
            raise NoteError("inbox_working", "로컬 AI가 다시 검사하고 있는 수집함 노트입니다.",
                            fix="1~2분 뒤 read_note로 다시 읽고 정리하세요.")

    def _guard_sources(self, source: Any) -> None:
        """AI가 새 노트의 출처로 준 수집함 노트를 아직 정리해도 되는지."""
        for t in link_targets(source):
            rel = self.index.path_of(t)
            if rel and rel.startswith(INBOX + "/"):
                self._guard_tidied(rel)
            elif not rel and any(x["path"] == f"{INBOX}/{t}.md" for x in self.trash()):
                raise NoteError("inbox_deleted", f"사용자가 지운 수집함 노트입니다: {t}",
                                fix="이 자료로 노트를 만들지 말고, 사용자가 자료를 지웠다고 알리세요.")

    def _source_links(self, value: Any) -> Any:
        """출처로 준 노트 번호("#97")와 대괄호 없는 수집함 노트 이름·경로를 노트 링크로 바꾼다. 링크가 아니면 수집함 노트가
        정리됨으로 바뀌지 않는다. 노트를 가리키지 않는 글("회의 메모")과 아직 열리지 않은 수집함 노트는 그대로 둔다."""
        def one(x: Any) -> list[Any]:
            if not isinstance(x, str):
                return [x]
            if re.fullmatch(r"\s*(?:\[\[)?#\d+(?:\]\])?(?:[\s,]+(?:\[\[)?#\d+(?:\]\])?)+\s*", x):  # "#97, #98"
                return [y for n in re.findall(r"#\d+", x) for y in one(n)]
            ref = x.strip()
            if ref.startswith("[[") and ref.endswith("]]"):
                ref = ref[2:-2].strip()
            if "[[" in ref or self.index.path_of(ref) and x.strip().startswith("[["):
                return [x]
            no = number_ref(ref)
            if no is not None:
                found = self.index.by_number(no)
                rel = found[0] if len(found) == 1 else None
            else:
                rel = self.index.path_of(ref.removeprefix(INBOX + "/").removesuffix(".md"))
                if rel and not rel.startswith(INBOX + "/"):
                    rel = None
            return [f"[[{PurePosixPath(rel).stem.strip()}]]"] if rel and not self._unchecked(rel) else [x]

        out = [y for x in (value if isinstance(value, list) else [value]) for y in one(x)]
        return out if isinstance(value, list) or len(out) > 1 else out[0]

    def _tokens(self, name: str) -> dict[str, str]:
        """수집함 노트의 가린 자리(<IP-1> 등) → 그 자리가 가리키는 비밀 노트."""
        rel = self.index.path_of(name)
        if not rel or not rel.startswith(INBOX + "/"):
            return {}
        try:
            return _secret_tokens(self._resolve(rel)[1].read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return {}

    def _add_sources(self, note: Note, names: list[str], before: str) -> None:
        """병합한 수집함 노트를 출처에 덧붙인다(원래 출처는 둔다). before는 병합하기 전의 노트 원문.

        비밀값 링크 맞추기는 출처의 가린 자리 번호로 본문 링크를 고친다. 노트에 이미 같은 번호로 다른 비밀 노트를
        가리키는 링크가 있으면 그 링크가 엉뚱한 비밀 노트로 바뀔 수 있어, 그때는 출처 대신 관련 노트에 잇는다."""
        for name in names:
            linked = {x.lower() for v in note.properties.values() for x in link_targets(v)}
            if name.lower() in linked | {x.lower() for x in body_links(note.body)}:
                continue
            known: set[str] = set()
            for s in link_targets(note.properties.get("source")):
                known |= set(self._tokens(s))
            mine, theirs = _secret_tokens(before), self._tokens(name)
            clash = any(ph in theirs and theirs[ph] != to and ph not in known for ph, to in mine.items())
            key = "related" if clash else "source"
            old = note.properties.get(key)
            items = list(old) if isinstance(old, list) else [old] if old not in (None, "") else []
            note.properties[key] = [*items, f"[[{name}]]"]

    @staticmethod
    def _links(names: list[str]) -> list[str]:
        return [f"[[{n}]]" for n in names]

    def _proposal_inbox(self, p: Proposal) -> list[str]:
        """제안이 옮긴 수집함 노트 이름: 제안할 때 적어 둔 것과 제안이 새로 넣은 출처."""
        out = list(p.inbox)
        try:
            old = link_targets(Note.parse(p.base_text).properties.get("source")) if p.base_text else None
            new = link_targets(Note.parse(p.text).properties.get("source"))
        except ValueError:
            return out
        for name in new if old is not None else []:
            if name not in old and name not in out and (self.index.path_of(name) or "").startswith(INBOX + "/"):
                out.append(name)
        return out

    def _sent_back(self, name: str) -> bool:
        """제안한 뒤 사람이 '다시 정리 요청'으로 돌려보낸 수집함 노트인지(그 제안을 승인해도 정리 전으로 둔다)."""
        rel = self.index.path_of(name)
        if not rel:
            return False
        _, full = self._resolve(rel)
        try:
            props = Note.parse(full.read_text(encoding="utf-8")).properties
        except (OSError, ValueError):
            return False
        return props.get("status") == "new" and bool(props.get("notes") or self._open_reviews(rel, full))

    def _settle_inbox(self, names: list[str]) -> None:
        """수집함 노트의 '승인 대기'를 대기 중인 수정 제안에 맞춘다. 제안이 있으면 새 수집 → 승인 대기,
        반려되거나 없어지면 승인 대기 → 새 수집. 잠금 안에서 부른다."""
        if not names:
            return
        held = {x.lower() for p in self.pending_proposals() for x in self._proposal_inbox(p)}
        for name in dict.fromkeys(names):
            rel = self.index.path_of(name)
            if not rel or not rel.startswith(INBOX + "/"):
                continue
            _, full = self._resolve(rel)
            try:
                n = Note.parse(full.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            want = {("new", True): "proposed", ("proposed", False): "new"}.get(
                (n.properties.get("status"), name.lower() in held))
            if want:
                n.properties["status"] = want
                what = "승인 대기" if want == "proposed" else "정리 전"
                self._write(rel, full, n.render(), Agent("note-server", "full"), f"수집함 {what}: {rel}", stamp_by=False)

    def settle_merged_inbox(self) -> list[str]:
        """시작할 때: 이미 다른 노트의 출처에 들어 있는데 새 수집으로 남은 수집함 노트를 정리됨으로 바꾼다.
        사람이 다시 정리하라고 돌려보낸 노트(만든 노트나 의견이 있음)는 두고, 대기 중인 제안에 든 것은 승인 대기로."""
        def left() -> list[dict]:
            return [m for m in self.index.list(folder=INBOX) if m["status"] in ("new", "proposed")]

        if not left():
            return []
        out: list[str] = []
        with self._write_lock():
            self.index.sync()
            for m in left():
                rel, name = m["path"], m["title"].strip()
                _, full = self._resolve(rel)
                try:
                    props = Note.parse(full.read_text(encoding="utf-8")).properties
                except (OSError, ValueError):
                    continue
                if props.get("notes") or self._open_reviews(rel, full):
                    continue
                for other in self._backlinks(name):
                    if other.split("/", 1)[0] in {INBOX, META, *SEALED_FOLDERS}:
                        continue
                    try:
                        src = Note.parse(self._resolve(other)[1].read_text(encoding="utf-8")).properties.get("source")
                    except (OSError, ValueError):
                        continue
                    if name.lower() in {x.lower() for x in link_targets(src)}:
                        out += self._mark_inbox_done(f"[[{name}]]", PurePosixPath(other).stem, Agent("note-server", "full"),
                                                     merged=self._older(other, rel))
            self._settle_inbox([m["title"].strip() for m in left() if not self._sent_back(m["title"].strip())])
        return out

    def _born(self, rel: str) -> str:
        """노트 파일이 처음 저장된 시각(git 기록). 모르면 빈 글."""
        if not self.git:
            return ""
        try:
            out = subprocess.run(["git", "-C", str(self.root), "log", "--diff-filter=A", "--format=%ct", "--", rel],
                                 capture_output=True, text=True, check=True).stdout.split()
        except (subprocess.CalledProcessError, OSError):
            return ""
        return out[-1] if out else ""

    def _older(self, rel: str, inbox: str) -> bool:
        """노트가 수집함 노트보다 먼저 있었는지: 그렇다면 새로 만든 것이 아니라 기존 노트에 합친 것이다."""
        a, b = self._born(rel), self._born(inbox)
        return bool(a and b) and int(a) < int(b)

    def label_merged_inbox(self) -> list[str]:
        """'병합됨'이 생기기 전에 기존 노트에 합쳐 정리됨이 된 수집함 노트를 병합됨으로 바꾼다. 볼트마다 한 번만."""
        flag = self.root / MERGED_FLAG
        if flag.exists():
            return []
        out: list[str] = []
        with self._write_lock():
            for m in self.index.list(folder=INBOX):
                if m["status"] != "done":
                    continue
                _, full = self._resolve(m["path"])
                try:
                    n = Note.parse(full.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                made = [self.index.path_of(t) for t in link_targets(n.properties.get("notes"))]
                if made and all(p and self._older(p, m["path"]) for p in made):
                    n.properties["status"] = "merged"
                    self._write(m["path"], full, n.render(), Agent("note-server", "full"),
                                f"수집함 병합됨: {m['path']}", stamp_by=False)
                    out.append(m["path"])
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text("", encoding="utf-8")
        return out

    def merged_into(self, rel: str) -> list[str]:
        """병합된 수집함 노트나, 다른 노트로 합쳐진 옛 노트(지난 내용 + 대신 볼 노트)의 내용이 들어간 노트 경로들.
        합쳐진 것이 아니면 빈 목록."""
        if not rel.startswith(INBOX + "/"):
            to = self._replacement(rel)
            return [to] if to else []
        if not rel.startswith(INBOX + "/") or (self.index.get_meta(rel) or {}).get("status") != "merged":
            return []
        try:
            props = Note.parse(self._resolve(rel)[1].read_text(encoding="utf-8")).properties
        except (OSError, ValueError):
            return []
        found = [self.index.path_of(t) for t in link_targets(props.get("notes"))]
        return [p for p in found if p and p.split("/", 1)[0] not in {INBOX, *SEALED_FOLDERS}]

    def _replacement(self, rel: str) -> str | None:
        """지난 내용(outdated) 노트를 대신하는 노트. 거듭 대신했으면 마지막 것, 서로 가리키면 없음."""
        seen, at = {rel}, rel
        while (self.index.get_meta(at) or {}).get("status") == "outdated":
            try:
                pr = Note.parse(self._resolve(at)[1].read_text(encoding="utf-8")).properties
            except (OSError, ValueError, NoteError):
                break
            to = self.index.path_of((link_targets(pr.get("replaced_by")) or [""])[0])
            if not to or to.split("/", 1)[0] in {INBOX, *SEALED_FOLDERS}:
                break
            if to in seen:
                return None
            seen.add(to)
            at = to
        return at if at != rel else None

    def tidy_inbox(self, reviewer: str, *, path: str, base_hash: str, into: str = "") -> dict[str, Any]:
        """사람이 수집함 노트를 정리됨으로 바꾼다(웹에서 직접 옮겨 적은 경우). into는 합친 노트(선택): 서로 잇는다.
        사람 화면 전용이라 합친 노트가 검증됐어도 출처를 덧붙인다."""
        who = Agent(reviewer, "full")
        with self._write_lock():
            rel = self.locate(path)
            if not rel.startswith(INBOX + "/"):
                raise NoteError("bad_request", "수집함 노트만 정리됨으로 바꿀 수 있습니다.")
            self.guard_work(rel, who)
            _, full = self._resolve(rel)
            data = full.read_bytes()
            if version_hash(data) != base_hash:
                raise NoteError("conflict", "그사이 노트가 바뀌었습니다. 다시 열어 주세요.")
            if _parse(data, rel).properties.get("status") == "waiting":
                raise NoteError("inbox_waiting", "아직 받아쓰는 중인 노트예요. 끝난 뒤에 정리해 주세요.")
            name, made = PurePosixPath(rel).stem.strip(), ""
            if into.strip():
                m = re.match(r"#\d+(?=\s|$)", into.strip())  # 고르기 목록은 '#13 제목' 꼴
                dest = self.locate(m.group(0) if m else into)
                if dest.split("/", 1)[0] in {INBOX, META, *SEALED_FOLDERS}:
                    raise NoteError("bad_request", "합친 노트로는 일반 노트나 일정을 골라 주세요.")
                self.guard_work(dest, who)
                _, dfull = self._resolve(dest)
                raw = dfull.read_bytes()
                note = _parse(raw, dest)
                was = note.render()
                self._add_sources(note, [name], raw.decode("utf-8"))
                if note.render() != was:
                    note.properties["updated"] = self._now().isoformat(timespec="seconds")
                    self._write(dest, dfull, note.render(), who, f"출처 덧붙임: {dest}")
                made = PurePosixPath(dest).stem
            self._mark_inbox_done(f"[[{name}]]", made, who, merged=bool(made), tidied_by=reviewer)
        return {"ok": True, "path": rel, "status": "merged" if made else "done"}

    def _mark_inbox_done(self, source: Any, made: str, agent: Agent, *, merged: bool = False, tidied_by: str = "") -> list[str]:
        """source가 수집함 노트를 가리키면 그 수집함 노트를 처리됨(done)으로 바꾼다. 잠금 안에서 부른다.
        merged면 새 노트를 만든 것이 아니라 기존 노트(made)에 합친 것이라 병합됨(merged)으로 한다."""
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
            if made and made_link not in outs:
                outs = [*outs, made_link]
            if outs:
                n.properties["notes"] = outs
            n.properties["status"] = "merged" if merged else "done"
            if tidied_by:  # 사람이 끝낸 자료다. AI가 뒤늦게 또 정리하지 않는다
                n.properties["tidied_by"] = tidied_by
            text = n.render()
            if full.read_bytes() != text.encode("utf-8"):  # 이미 정리된 출처를 다시 보내면 바뀐 것이 없어 커밋이 실패한다
                self._write(rel, full, text, Agent("note-server", "full"),
                            f"수집함 {'병합됨' if merged else '처리됨'}: {rel}")
            number = self._number_of(full)
            log = self.reviews.load(number, rel)
            if pending(log):
                now = self._now().isoformat(timespec="seconds")
                close(log, now)
                log.append(Entry(now, agent.actor or agent.name, "reply", f"[[{made}]]에 {'병합함' if merged else '정리함'}" if made else "정리됨으로 표시함"))
                self.reviews.save(number, rel, log)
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
        out = {"ok": True, "path": rel, "version": version}
        self._add_link_hints(out, PurePosixPath(rel).stem, note)
        return out

    def append_section(self, agent: Agent, *, path: str, base_hash: str, section: str, content: str,
                       inbox: list[str] | None = None, unsure: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        agent.require("draft")
        section = section.strip().removeprefix("##").strip()
        if not section or not content.strip():
            raise NoteError("bad_request", "섹션 이름과 내용이 필요합니다.")
        if section == REVIEW_SECTION:  # 예전 방식으로 적은 '반영함': 본문이 아니라 검토 기록에
            return self.edit_draft(agent, path=path, base_hash=base_hash, review_note=reply_text(content), inbox=inbox)
        with self._write_lock():
            names = self._inbox_refs(inbox)
            rel, full, note = self._load_for_edit(path, base_hash, agent)
            before = note.render()
            sec = note.section(section)
            if sec:
                sec.content = (sec.content.rstrip("\n") + "\n\n" + content.strip("\n")).strip("\n")
            else:
                note.sections.append(Section(section, content.strip("\n")))
            self._add_sources(note, names, before)
            asks = self.check_asks(unsure, words_of(note), agent)
            out = self._save_edit(rel, full, note, agent, "append_section")
            self.add_asks(out, rel, asks)
            self.unsure_hint(out, names, bool(asks))
            self._merged(out, names, rel, agent)
            self._add_reply(out, rel, full, agent, "", commit="")
            if note.properties.get("type") == "meeting" and section == "할 일":
                tasks = self._extract_tasks(rel, full, agent)
                if tasks:
                    out["tasks"] = tasks
                    out["version"] = version_hash(full.read_bytes())
            return out

    def _merged(self, out: dict[str, Any], names: list[str], rel: str, agent: Agent) -> None:
        """저장한 뒤 병합한 수집함 노트를 정리됨으로 바꾸고 결과에 알린다."""
        done = self._mark_inbox_done(self._links(names), PurePosixPath(rel).stem, agent, merged=True)
        if done:
            out["inbox_done"] = done

    def edit_draft(self, agent: Agent, *, path: str, base_hash: str, sections: dict[str, str | None] | None = None,
                   lead: str | None = None, review_note: str = "", inbox: list[str] | None = None,
                   unsure: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """검증 전 노트의 섹션 내용을 통째로 바꾼다(검토 의견대로 다시 쓰기). review_note는 의견을 어떻게 반영했는지로,
        본문이 아니라 검토 기록(이력의 비고)에 남는다. 이것만 보내도 된다. sections는 {섹션 이름: 바꾼 뒤 내용 전체},
        null이면 그 섹션을 지우고 없는 이름이면 새 섹션. lead는 첫 섹션 앞 본문. 검증된 노트는 propose_edit로.
        unsure(헷갈린 곳)를 주면 AI가 남긴 예전 질문을 통째로 바꾸고, []면 모두 거둔다."""
        agent.require("draft")
        sections = {k.strip().removeprefix("##").strip(): v for k, v in (sections or {}).items()}
        old_way = reply_text(str(sections.pop(REVIEW_SECTION, None) or ""))  # 예전 방식으로 본문에 적은 '반영함'
        review_note = (review_note or "").strip() or old_way
        if not sections and lead is None and not review_note and not inbox and unsure is None:
            raise NoteError("bad_request", "바꿀 내용이 없습니다. sections나 lead를 주세요.")
        with self._write_lock():
            names = self._inbox_refs(inbox)
            rel, full, note = self._load_for_edit(path, base_hash, agent)
            review_note = self._check_reply(note, review_note)
            if not sections and lead is None and not names:
                out = {"ok": True, "path": rel, "version": base_hash}
                self.add_asks(out, rel, self.check_asks(unsure, words_of(note), agent), replace=unsure is not None)
                self._add_reply(out, rel, full, agent, review_note, commit="")
                return out
            before = note.render()
            touched = set()
            for name, content in sections.items():
                if not name:
                    continue
                sec = note.section(name)
                if content is None or not str(content).strip():
                    note.sections = [x for x in note.sections if x.name != name]
                elif sec is not None:
                    sec.content = str(content).strip("\n")
                else:
                    note.sections.append(Section(name, str(content).strip("\n")))
                touched.add(name)
            if lead is not None:
                note.lead = lead.strip()
            self._add_sources(note, names, before)
            asks = self.check_asks(unsure, words_of(note), agent)
            if note.render() == before:
                if not names and unsure is None:
                    raise NoteError("no_change", "바꾼 내용이 지금 노트와 같습니다.")
                out = {"ok": True, "path": rel, "version": base_hash}  # 이미 옮긴 수집함 노트를 정리됨으로만
            else:
                out = self._save_edit(rel, full, note, agent, "edit_draft")
            self.add_asks(out, rel, asks, replace=unsure is not None)
            self.unsure_hint(out, names, unsure is not None)
            self._merged(out, names, rel, agent)
            self._add_reply(out, rel, full, agent, review_note, commit=self._head())
            if note.properties.get("type") == "meeting" and "할 일" in touched:
                tasks = self._extract_tasks(rel, full, agent)
                if tasks:
                    out["tasks"] = tasks
                    out["version"] = version_hash(full.read_bytes())
            return out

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
            if agent.grade != "full" and (note.properties.get("type") == "area" or "parent" in properties):
                raise NoteError("forbidden", "영역 노트는 AI가 직접 고칠 수 없습니다.",
                                fix="request_area_changes로 바꿀 것을 요청하세요(사용자가 승인 화면에서 반영).")
            properties = dict(properties)
            if properties.get("source"):
                properties["source"] = self._source_links(properties["source"])
            for key in ("area", "parent"):
                if properties.get(key) not in (None, "", []):
                    name = self._resolve_area(properties[key])
                    if key == "area" and agent.grade != "full" and self.areas().is_past(name):
                        raise NoteError("past_area", f"'{name}'은 지난 소속이라 노트를 옮겨 넣을 수 없습니다.")
                    if key == "parent" and PurePosixPath(rel).stem.lower() in {
                            n.name.lower() for n in self.areas().chain(name)}:
                        raise NoteError("bad_property", "영역을 자기 자신이나 자기 하위 영역 아래로 옮길 수 없습니다.")
                    properties[key] = f"[[{name}]]"
            for k, v in properties.items():
                if v is None:
                    note.properties.pop(k, None)
                else:
                    note.properties[k] = v
            out = self._save_edit(rel, full, note, agent, "set_properties")
            if properties.get("source"):
                done = []
                for name in link_targets(properties["source"]):
                    src = self.index.path_of(name)
                    done += self._mark_inbox_done(f"[[{name}]]", PurePosixPath(rel).stem, agent,
                                                  merged=bool(src) and self._older(rel, src))
                if done:
                    out["inbox_done"] = done
            return out

    def edit_body(self, agent: Agent, *, path: str, base_hash: str, base: str, body: str,
                  force: bool = False) -> dict[str, Any]:
        """사람이 웹 편집기로 본문을 고친다. 속성은 그대로 두고 updated만 새로 적는다.

        base는 편집기가 노트를 불러온 직후 낸 본문, body는 저장할 본문이다. 둘의 차이만 원래 본문에 얹으므로
        편집기가 제 방식으로 바꿔 쓴 표기(글머리 기호, 표 구분선, 역슬래시)는 손대지 않은 줄에서 그대로 남는다.
        사람 화면 전용(full 등급): 검증된 노트도 고칠 수 있다. 원래 있던 형식 문제는 막지 않고 새로 생긴 것만 막는다.
        force면 새로 생긴 문제도 막지 않는다(사람이 '무시하고 저장'을 누른 경우). 속성은 못 고치므로 깨질 일은 없다."""
        agent.require("full")
        if len(body) > 2_000_000 or len(base) > 2_000_000:
            raise NoteError("too_large", "노트가 너무 큽니다.")
        with self._write_lock():
            rel = self.locate(path)
            self._writable(rel)
            if rel.startswith("90-meta/"):
                raise NoteError("forbidden", "90-meta는 서버가 관리하는 폴더라 고칠 수 없습니다.")
            self.guard_work(rel, agent)
            _, full = self._resolve(rel)
            if not full.exists():
                raise NoteError("not_found", f"노트가 없습니다: {rel}")
            data = full.read_bytes()
            current = version_hash(data)
            if current != base_hash:
                raise NoteError("conflict", "편집을 연 뒤에 노트가 바뀌었습니다.", details={"current_version": current})
            old = _parse(data, rel)
            nl = lambda t: t.replace("\r\n", "\n").replace("\r", "\n").rstrip().split("\n")  # noqa: E731
            merged = "\n".join(apply_edit(nl(base), nl(old.body), nl(body))).strip("\n")
            if merged == old.body.strip("\n"):
                raise NoteError("no_change", "바뀐 내용이 없습니다.")
            note = Note.parse("\n" + merged)
            note.properties = dict(old.properties)
            note.properties["updated"] = self._now().isoformat(timespec="seconds")

            def problems(n: Note) -> list[NoteError]:
                try:
                    self._validate(n)
                except Problems as p:
                    return list(p.items)
                return []

            before = {(e.code, e.message) for e in problems(old)}
            new = [] if force else [e for e in problems(note) if (e.code, e.message) not in before]
            if new:
                raise Problems(new)
            version = self._write(rel, full, note.render(), agent, f"웹 편집: {rel}")
        return {"ok": True, "path": rel, "version": version}

    # --- 일정 ---
    def _extract_tasks(self, rel: str, full: Path, agent: Agent) -> dict[str, Any]:
        """회의록 '할 일'에서 담당·기한이 있는 줄마다 일정 노트를 만들고 그 줄 끝에 링크를 단다.
        잠금 안에서 부른다. 만든 것과 건너뛴 것을 돌려준다."""
        note = _parse(full.read_bytes(), rel)
        sec = note.section("할 일")
        if sec is None:
            return {}
        pr = note.properties
        base = day_of(pr.get("date")) or self._now().date()
        meeting = PurePosixPath(rel).stem
        lines = sec.content.splitlines()
        made, skipped = [], []
        for item in parse_action_items(sec.content, base):
            title = task_title(item.text)
            props: dict[str, Any] = {"due": item.due, "owner": item.owner, "source": f"[[{meeting}]]"}
            for k in ("project", "customer"):
                if pr.get(k):
                    props[k] = pr[k]
            try:
                r = self._create_locked(
                    agent, "task", title, props, {"내용": f"회의록 할 일: {item.text}"}, "",
                    message="회의록 할 일 → 일정",
                )
            except Problems as p:
                skipped.append({"line": item.text, "problems": [e.code for e in p.items]})
                continue
            except NoteError as e:
                skipped.append({"line": item.text, "problems": [e.code]})
                continue
            lines[item.line_no] = f"{lines[item.line_no].rstrip()} {DONE_MARK}{r['title']}]]"
            made.append(r["path"])
        if made:
            sec.content = "\n".join(lines)
            note.properties["updated"] = self._now().isoformat(timespec="seconds")
            self._write(rel, full, note.render(), agent, f"회의록 할 일에 일정 링크: {rel}")
        out: dict[str, Any] = {}
        if made:
            out["created"] = made
        if skipped:
            out["skipped"] = skipped
        return out

    def update_task(
        self,
        agent: Agent,
        *,
        task: str,
        state: str | None = None,
        date: str | None = None,
        end: str | None = None,
        due: str | None = None,
        owner: str | None = None,
        remind: str | None = None,
        memo: str = "",
        via: str = "",
        extra: dict[str, Any] | None = None,
        base_hash: str | None = None,
        sections: dict[str, str | None] | None = None,
        inbox: list[str] | None = None,
        unsure: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """일정의 상태·날짜·담당·알림을 바꾼다. 일정은 진행 상황이라 작성자·검증 여부와 상관없이
        draft 등급이면 바꿀 수 있다. 값을 ""로 주면 지운다(end, due, owner, date).
        extra: 그 밖의 일정 값(priority, category, related, links, internal_due, condition, done_check,
        due_basis, estimated, project, customer, follows=앞선 일, repeat=반복 규칙). project·customer·related는 링크 괄호 없이 줘도 된다.
        반복 일정을 끝내면 다음 회차를 만들어 결과의 next에 넣고, 끝낸 것을 되돌리면 손대지 않은 다음 회차를 거둔다.
        sections: 고쳐 쓸 본문 항목 {이름: 고친 뒤 내용 전체}(null이면 지움). '진행 기록'은 서버가 쓴다.
        요청·장애(form=issue)의 memo는 '경과' 맨 위에 날짜·작성자·자료(inbox)와 함께 들어가고, 기한이 바뀌면 그 문장도 들어간다.
        via: 어디서 바꿨는지(예: "일정 페이지에서"). '진행 기록'에만 남긴다.
        base_hash를 주면 그사이 다른 곳에서 바뀌었을 때 거부한다(웹 편집 화면)."""
        agent.require("draft")
        changes = {k: v for k, v in (("state", state), ("date", date), ("end", end), ("due", due), ("owner", owner),
                                           ("remind", remind))
                   if v is not None}
        for k, v in (extra or {}).items():
            if k not in TASK_EXTRA:
                raise NoteError("bad_request", f"일정에서 바꿀 수 없는 값입니다: {k}")
            if v is None:
                continue
            if k in ("project", "customer", "area") and v != "":
                v = v if str(v).startswith("[[") else f"[[{v}]]"
            if k == "area" and v != "":
                v = f"[[{self._resolve_area(v)}]]"
            if k == "related" and v not in ("", []):
                items = v if isinstance(v, list) else [x for x in str(v).splitlines() if x.strip()]
                v = [x if str(x).startswith("[[") else f"[[{str(x).strip()}]]" for x in items]
            if k == "links" and isinstance(v, str) and v != "":
                v = [x.strip() for x in v.splitlines() if x.strip()]
            if v == []:
                v = ""
            changes[k] = v
        if not changes and not memo.strip() and not sections and not inbox and unsure is None:
            raise NoteError("bad_request", "바꿀 값이 없습니다.")
        if "진행 기록" in (sections or {}):
            raise NoteError("bad_request", "'진행 기록'은 서버가 씁니다.", fix="남길 말은 memo로 주세요.")
        if state is not None and state not in TASK_STATES:
            raise NoteError("bad_property", f"state는 {', '.join(TASK_STATES)} 중 하나입니다.")
        if changes.get("repeat"):
            changes["repeat"] = self._repeat_rule(changes["repeat"], changes.get("estimated"))
        undo: tuple[str, str] | None = None  # 완료를 되돌려 거둘 다음 회차
        with self._write_lock():
            names = self._inbox_refs(inbox)
            rel = self.locate(task)
            self._writable(rel)
            self.guard_work(rel, agent)
            _, full = self._resolve(rel)
            note = _parse(full.read_bytes(), rel)
            if note.properties.get("type") != "task":
                raise NoteError("not_task", "일정(task) 노트가 아닙니다.", fix="search(type='task')나 list_schedule로 찾으세요.")
            if base_hash and base_hash != version_hash(full.read_bytes()):
                raise NoteError("conflict", "그사이 다른 곳(에이전트 등)에서 이 일정이 바뀌었습니다.",
                                fix="다시 읽어(read_note) 바뀐 내용을 확인한 뒤 고치세요.")
            original = note.render()
            again = memo.strip() and not is_person(agent) and self._memo_there(note, memo.strip(), names, agent)
            if again:  # 저장 뒤 답을 받지 못해 되풀이한 요청
                memo = ""
            if changes.get("follows"):
                changes["follows"] = self._follow_links(changes["follows"], rel)
            # 일정은 진행 상황이라 검증된 일정의 영역도 AI가 승인 없이 바꾼다(2026-12-21 사용자 결정)
            if "category" in changes:
                cat_errs = self._check_category(changes["category"])
                if cat_errs:
                    raise Problems(cat_errs)
            # 실제로 바뀌는 값만 남긴다(편집 화면은 모든 칸을 보낸다)
            changes = {k: v for k, v in changes.items() if _same(note.properties.get(k), v) is False}
            main = "due" if note.properties.get("due") else "date"
            if (main in changes and note.properties.get("repeat") and note.properties.get("estimated") is True
                    and "estimated" not in changes and not (agent.via and (extra or {}).get("estimated"))):
                changes["estimated"] = ""  # 추정한 날짜를 고쳤으면 확인한 것이다
            self._add_sources(note, names, original)
            if not changes and not memo.strip() and not sections and note.render() == original:
                out = {"ok": True, "path": rel, "version": version_hash(full.read_bytes()), "unchanged": True,
                        **({"already_saved": True} if again else {}),
                        "properties": {k: _fmt(note.properties.get(k)) for k in ("state", "date", "end", "due")}}
                self._merged(out, names, rel, agent)
                if unsure is not None:
                    self.add_asks(out, rel, self.check_asks(unsure, words_of(note), agent), replace=not unsure)
                return out
            before = {k: note.properties.get(k) for k in changes}
            before_done = str(_fmt(note.properties.get("completed")) or "")
            for k, v in changes.items():
                if v == "":
                    note.properties.pop(k, None)
                else:
                    note.properties[k] = v
            _normalize_dates(note.properties)
            if "repeat" in changes:
                self._set_repeat_day(note.properties)
            now = self._now()
            if "state" in changes:
                if note.properties.get("state") == "done":
                    note.properties["completed"] = now.isoformat(timespec="minutes")
                else:
                    note.properties.pop("completed", None)  # 완료 취소: 이전 완료는 진행 기록에 남는다
            say = lambda k, v: rule_ko(v) if k == "repeat" and v else _plain(v)  # noqa: E731
            desc = ", ".join(f"{k}: {say(k, before[k])} → {say(k, note.properties.get(k))}" for k in changes)
            for name, text in (sections or {}).items():
                old = note.section(name)
                if text is None or not str(text).strip():
                    note.sections = [x for x in note.sections if x.name != name]
                elif old:
                    old.content = str(text).strip()
                else:  # 새 항목은 '진행 기록' 앞에
                    at = next((i for i, x in enumerate(note.sections) if x.name == "진행 기록"), len(note.sections))
                    note.sections.insert(at, Section(name, str(text).strip()))
            note_ = memo.strip()
            issue = note.properties.get("form") == "issue"
            logged = ""
            if issue:
                # 요청·장애의 경과는 최근 것이 위로 온다
                key = "due" if "due" in changes else "date"
                moved = progress.due_sentence(before.get(key), note.properties.get(key),
                                              "기한" if key == "due" else "날짜") if key in changes else ""
                entries = [progress.line(now.date(), note_, agent.actor, self._inbox_numbers(names))] if note_ else []
                if moved:
                    entries.append(progress.line(now.date(), moved, agent.actor))
                if entries:
                    entry = "\n".join(entries)
                    sec = note.section(progress.SECTION)
                    if sec:
                        sec.content = (entry + "\n" + sec.content.strip()).strip()
                    else:
                        at = next((i for i, x in enumerate(note.sections) if x.name in ("완료 조건", "진행 기록")), len(note.sections))
                        note.sections.insert(at, Section(progress.SECTION, entry))
                logged, note_ = (" 경과" if note_ else ""), ""
            what = "; ".join(x for x in (desc, "고쳐 씀: " + ", ".join(sections) if sections else "", note_) if x)
            if via.strip() and not memo.strip():
                what = "; ".join(x for x in (what, via.strip()) if x)
            if what:
                line = f"- {now.strftime('%Y-%m-%d %H:%M')} {agent.name}: {what}"
                sec = note.section("진행 기록")
                if sec:
                    sec.content = (sec.content.rstrip() + "\n" + line).strip()
                else:
                    note.sections.append(Section("진행 기록", line))
            note.properties["updated"] = now.isoformat(timespec="seconds")
            self._validate(note)
            asks = self.check_asks(unsure, words_of(note), agent)
            following: dict[str, Any] = {}
            if "state" in changes and note.properties.get("state") == "done":
                following = self._make_next(rel, note, agent)
            elif "state" in changes and before["state"] == "done" and note.properties.get("repeat_next"):
                undo = self._untouched_next(note, before_done)
                if undo:
                    note.properties.pop("repeat_next")
            version = self._write(rel, full, note.render(), agent, f"update_task{logged}: {rel}")
            out = {"ok": True, "path": rel, "version": version, **following,
                   "properties": {k: _fmt(note.properties.get(k))
                                  for k in ("state", "date", "end", "due", "owner", "remind", *changes)
                                  if note.properties.get(k) not in (None, "")}}
            self._merged(out, names, rel, agent)
            if "related" in changes:
                self._add_link_hints(out, PurePosixPath(rel).stem, note)
            if agent.via or unsure is not None:
                self.add_asks(out, rel, asks, replace=unsure == [])
                self.unsure_hint(out, names, unsure is not None)
            if "state" in changes:
                checked = self._sync_meeting_checkbox(note, PurePosixPath(rel).stem, note.properties.get("state") == "done")
                if checked:
                    out["meeting_updated"] = checked
        if undo:
            try:
                self.delete(replace(agent, grade="full"), note=undo[0], base_hash=undo[1], reason="완료를 되돌려 다음 회차를 거둠")
                out["next_removed"] = undo[0]
            except NoteError:
                pass  # 그사이 바뀌었으면 남겨 둔다
        return out

    # --- 반복 일정 ---
    @staticmethod
    def _repeat_rule(value: Any, estimated: Any = None) -> str:
        """반복 규칙을 저장 형식으로. 날짜를 추정했다고 하면 회차마다 확인받는 규칙(?)으로 적는다."""
        try:
            rule = parse_repeat(value)
        except ValueError as e:
            raise NoteError("bad_property", str(e), fix=f"이렇게 씁니다: {REPEAT_FORMS}", details={"property": "repeat"}) from None
        return str(replace(rule, check=True) if estimated is True else rule)

    @staticmethod
    def _set_repeat_day(props: dict[str, Any], slot: date_type | None = None) -> None:
        """규칙이 정한 날을 적는다. slot을 안 주면 지금 날짜에 가장 가까운 번으로 본다."""
        rule = rule_of(props)
        if rule is None:
            props.pop("repeat_day", None)
            return
        day = day_of(props.get("due")) or day_of(props.get("date"))
        if not day:
            raise NoteError("bad_date", "반복 일정에는 날짜가 있어야 합니다.", fix="첫 회차의 due나 date를 함께 주세요.")
        props["repeat_day"] = slot or rule.nearest(day)

    def _make_next(self, rel: str, note: Note, agent: Agent) -> dict[str, Any]:
        """끝낸 반복 일정의 다음 회차를 만들고, 그 번호를 끝낸 일정에 적는다(파일은 부른 쪽이 쓴다). 잠금 안에서 부른다.
        이미 만들어 둔 회차가 있으면 또 만들지 않는다. 만들지 못해도 완료는 막지 않는다."""
        pr = note.properties
        rule = rule_of(pr)
        main = "due" if pr.get("due") else "date"
        day = day_of(pr.get(main))
        if rule is None or not day:
            return {}
        if pr.get("repeat_next"):
            try:
                self.locate(f"#{pr['repeat_next']}")
                return {}
            except NoteError:
                pass  # 만들었던 회차를 지웠다
        today = self._now().date()
        slot = day_of(pr.get("repeat_day"))
        if not slot or rule.nearest(slot) != slot:
            slot = rule.nearest(day)
        view = self.areas()
        area = view.area_of(rel)
        personal = bool(area) and view.root_of(area) == PERSONAL
        far = max(slot, today) + timedelta(days=366 * rule.every + rule.after)
        slot2, day2 = rule.following(slot, today, holiday_map(self.sched.country, min(slot, today), far), personal)
        old, new = (slot, day), (slot2, day2)
        title = PurePosixPath(rel).stem
        props: dict[str, Any] = {"state": "todo"}
        for k in DATE_PROPS:
            v = pr.get(k)
            if v in (None, ""):
                continue
            w = parse_when(v)
            props[k] = ((datetime.fromisoformat(w) + (day2 - day)).strftime("%Y-%m-%dT%H:%M") if isinstance(w, str)
                        else w + (day2 - day))
        props.update({k: pr[k] for k in REPEAT_KEEP if pr.get(k) not in (None, "", [])})
        if props.get("summary"):
            props["summary"] = retitle(str(props["summary"]), rule, old, new, same_month=True)
        props["repeat"], props["due_basis"] = str(rule), "rule"
        if rule.check:
            props["estimated"] = True
        # 지난 회차들은 잇지 않고 바로 앞 회차만 잇는다
        rest = [x for x in items_of(pr.get("related")) for t in link_targets(x)[:1]
                if (p := self.index.path_of(t)) and (self.index.get_meta(p) or {}).get("type") != "task"]
        props["related"] = [f"[[{title}]] 바로 앞 회차", *rest]
        sections = {s.name: retitle(s.content, rule, old, new, same_month=True) for s in note.sections
                    if s.name in REPEAT_SECTIONS and s.content.strip()}
        name = next_title(title, rule, old, new)
        try:
            made = self._adopt_next(name, rel, rule, slot2, day2, agent)
            if made is None:
                made = self._create_locked(agent, "task", name, props, sections, "", message="반복 일정의 다음 회차",
                                           repeat_day=slot2)
        except (NoteError, Problems) as e:
            why = e.items[0].message if isinstance(e, Problems) else e.message
            return {"next_failed": f"다음 회차를 만들지 못했습니다: {why}"}
        pr["repeat_next"] = made["number"]
        return {"next": {"path": made["path"], "title": made["title"], "number": made["number"], main: day2.isoformat(),
                         **({"estimated": True} if rule.check else {}), **({"existing": True} if made.get("existing") else {})}}

    def _adopt_next(self, name: str, rel: str, rule: Rule, slot: date_type, day: date_type, agent: Agent) -> dict[str, Any] | None:
        """다음 회차로 이미 만들어 둔 일정(AI나 사람이 미리 등록)이 있으면 그것에 반복을 이어 준다. 날짜는 그대로 둔다."""
        path = self.index.path_of(name)
        if not path or path == rel or not (note := self._task_at(path)):
            return None
        pr = note.properties
        at = day_of(pr.get("due")) or day_of(pr.get("date"))
        if pr.get("state") == "done" or not at or abs((at - day).days) > 15 or not pr.get("number"):
            return None
        if not pr.get("repeat"):
            pr["repeat"], pr["repeat_day"] = str(rule), slot
            pr["updated"] = self._now().isoformat(timespec="seconds")
            self._validate(note)
            self._write(path, self._resolve(path)[1], note.render(), agent, f"반복 이어 적음: {path}")
        return {"path": path, "title": PurePosixPath(path).stem, "number": pr["number"], "existing": True}

    def _memo_there(self, note: Note, memo: str, inbox: list[str], agent: Agent) -> bool:
        """같은 날 같은 AI가 같은 말을 이미 적었는지."""
        today = self._now().date()
        if note.properties.get("form") == "issue":
            sec = note.section(progress.SECTION)
            entry = progress.line(today, memo, agent.actor, self._inbox_numbers(inbox))
            return bool(sec) and any(f"\n{sec.content}\n".find(f"\n{x}\n") >= 0 for x in (entry, self.link_secrets(entry)[0]))
        sec = note.section("진행 기록")
        head = re.compile(rf"^- {today.isoformat()} \d\d:\d\d {re.escape(agent.name)}: ")
        return bool(sec) and "\n" not in memo and any(
            head.match(x) and head.sub("", x).split("; ")[-1] == memo.split("; ")[-1] and x.endswith(memo)
            for x in sec.content.splitlines())

    def _untouched_next(self, note: Note, completed: str) -> tuple[str, str] | None:
        """이 일정을 끝낼 때 만들고 그 뒤로 아무도 손대지 않은 다음 회차의 (경로, 버전)."""
        try:
            path = self.locate(f"#{note.properties['repeat_next']}")
        except NoteError:
            return None
        nxt = self._task_at(path)
        if (nxt is None or nxt.properties.get("state") != "todo" or nxt.section("진행 기록") or self._backlinks(PurePosixPath(path).stem)
                or not completed or str(_fmt(nxt.properties.get("updated")))[:16] != completed[:16]):
            return None
        return path, version_hash(self._resolve(path)[1].read_bytes())

    def set_categories(self, agent: Agent, categories: list[dict[str, str]], rename: dict[str, str]) -> dict[str, Any]:
        """업무 구분 목록을 바꾼다. rename(옛→새)은 그 구분을 쓰던 일정도 바꾼다. 끝나지 않은 일정이 쓰는 구분은
        목록에서 뺄 수 없다."""
        agent.require("draft")
        names = {str(c.get("name") or "").strip() for c in categories}
        for old, new in rename.items():
            if new not in names:
                raise NoteError("bad_request", f"새 이름 '{new}'이 categories에 없습니다.")
        self.maybe_sync()
        moved, in_use = [], {}
        for m in self.index.list(type="task"):
            try:
                pr = _parse(self._resolve(m["path"])[1].read_bytes(), m["path"]).properties
            except (NoteError, OSError):
                continue
            cat = str(pr.get("category") or "")
            if not cat:
                continue
            if cat in rename and rename[cat] != cat:
                moved.append((m["path"], rename[cat]))
            elif cat not in names and pr.get("state") != "done":
                in_use.setdefault(cat, []).append(m["title"])
        if in_use:
            raise NoteError("category_in_use", "끝나지 않은 일정이 쓰는 구분은 뺄 수 없습니다: " + ", ".join(in_use),
                            fix="rename으로 다른 구분에 옮기거나, 목록에 남겨 두세요.",
                            details={"in_use": {k: v[:5] for k, v in in_use.items()}})
        try:
            saved = self.sched.set_categories(categories)
        except ValueError as e:
            raise NoteError("bad_request", str(e)) from None
        for path, new in moved:
            self.update_task(agent, task=path, extra={"category": new}, via="구분 이름 변경")
        return {"ok": True, "categories": saved, "renamed_tasks": len(moved)}

    def rest_days(self, path: str, start: date_type) -> dict[date_type, str] | None:
        """그 일정의 날짜를 정할 때 피할 공휴일(start부터 석 달). 쉬는 날을 피하지 않는 개인 일정이면 None."""
        view = self.areas()
        area = view.area_of(path)
        if area and view.root_of(area) == PERSONAL:
            return None
        return holiday_map(self.sched.country, start, start + timedelta(days=92))

    def postpone_day(self, path: str, *, due: date_type | None, start: date_type | None, days: int) -> date_type:
        """그만큼 미루면 옮겨 갈 날(기한, 없으면 시작 날짜)."""
        today = self._now().date()
        since = max(due or start, today)  # 옮겨 갈 날은 늘 이날 뒤다
        rest = self.rest_days(path, since)
        if rest is not None and days > 31:
            rest = {**rest, **self.rest_days(path, since + timedelta(days=days - 7))}
        return postponed_to(due=due, start=start, today=today, days=days, holidays=rest)

    def postpone_task(self, agent: Agent, *, task: str, days: int, memo: str = "", via: str = "") -> dict[str, Any]:
        """일정을 미룬다. 누른 날이 아니라 원래 기한(없으면 시작)에서 센다. 업무는 쉬는 날을 피해 다음 근무일로.
        시작·끝·기한을 같은 만큼 옮기고 시각은 그대로 둔다."""
        if not 1 <= days <= 366:
            raise NoteError("bad_request", "미룰 날 수는 1~366입니다.")
        rel = self.locate(task)
        _, full = self._resolve(rel)
        pr = _parse(full.read_bytes(), rel).properties
        if pr.get("type") != "task":
            raise NoteError("not_task", "일정(task) 노트가 아닙니다.")
        due, start = deadline(pr), day_of(pr.get("date"))
        if not due and not start:
            raise NoteError("bad_date", "미룰 날짜가 없습니다.")
        shift = self.postpone_day(rel, due=due, start=start, days=days) - (due or start)
        moved: dict[str, str] = {}
        for k in DATE_PROPS:
            v = pr.get(k)
            if v in (None, ""):
                continue
            w = parse_when(v)
            if isinstance(w, str):
                moved[k] = (datetime.fromisoformat(w) + shift).strftime("%Y-%m-%dT%H:%M")
            else:
                moved[k] = (w + shift).isoformat()
        extra = {k: moved.pop(k) for k in ("internal_due",) if k in moved}
        return self.update_task(agent, task=rel, memo=memo, via=via.strip() or f"{days}일 미룸", extra=extra or None, **moved)

    def _sync_meeting_checkbox(self, task: Note, title: str, done: bool) -> str | None:
        """일정을 뽑아낸 회의록 줄이 체크박스면 완료 여부를 맞춘다. 잠금 안에서 부른다."""
        for m in link_targets(task.properties.get("source")):
            mrel = self.index.path_of(m)
            if not mrel:
                continue
            _, mfull = self._resolve(mrel)
            try:
                mnote = _parse(mfull.read_bytes(), mrel)
            except NoteError:
                continue
            sec = mnote.section("할 일")
            if mnote.properties.get("type") != "meeting" or sec is None:
                continue
            mark = f"{DONE_MARK}{title}]]"
            lines = sec.content.splitlines()
            changed = False
            for i, ln in enumerate(lines):
                if mark not in ln:
                    continue
                new = re.sub(r"^(\s*[-*+]\s+)\[[ xX]\]", lambda x: x.group(1) + ("[x]" if done else "[ ]"), ln, count=1)
                if new != ln:
                    lines[i], changed = new, True
            if changed:
                sec.content = "\n".join(lines)
                self._write(mrel, mfull, mnote.render(), Agent("note-server", "full"), f"일정 완료 표시: {mrel}")
                return mrel
        return None

    def schedule(
        self,
        *,
        range: str | None = None,
        start: str | None = None,
        end: str | None = None,
        state: str | None = None,
        customer: str | None = None,
        project: str | None = None,
        owner: str | None = None,
        query: str | None = None,
        include_done: bool = False,
        category: str | None = None,
        priority: str | None = None,
        area: str | None = None,
    ) -> dict[str, Any]:
        """기간에 걸친 일정. 기간을 안 주면 이번 주. range='overdue'면 기한이 지났는데 안 끝난 일.
        결과의 holidays는 기간 안 공휴일(공간의 거주 국가 기준)."""
        self.maybe_sync()
        today = self._now().date()
        overdue_only = range == "overdue"
        if overdue_only:
            lo, hi = date_type.min, today - timedelta(days=1)
        elif start or end:
            try:
                lo = day_of(parse_when(start)) if start else today
                hi = day_of(parse_when(end)) if end else lo
            except ValueError as e:
                raise NoteError("bad_date", str(e), fix="YYYY-MM-DD로 주세요.") from e
        else:
            name = range or "this_week"
            if name not in RANGES:
                raise NoteError("bad_range", f"range는 {', '.join((*RANGES, 'overdue'))} 중 하나입니다.")
            lo, hi = resolve_range(name, today)
        if hi < lo:
            raise NoteError("bad_date", "끝이 시작보다 앞섭니다.")
        items, overdue, undated = [], [], []
        view = self.areas()
        in_area = view.paths_in(self._resolve_area(area)) if area else None
        for m in self.index.list(type="task"):
            if in_area is not None and m["path"] not in in_area:
                continue
            _, full = self._resolve(m["path"])
            try:
                note = _parse(full.read_bytes(), m["path"])
            except (NoteError, OSError):
                continue
            pr = note.properties
            st = pr.get("state") or "todo"
            if state and st != state:
                continue
            if customer and customer.lower() not in [x.lower() for x in link_targets(pr.get("customer"))]:
                continue
            if project and project.lower() not in [x.lower() for x in link_targets(pr.get("project"))]:
                continue
            if owner and owner not in str(pr.get("owner") or ""):
                continue
            if query and not all(q.lower() in m["title"].lower() for q in query.split()):
                continue
            if category and str(pr.get("category") or "") != category:
                continue
            if priority and str(pr.get("priority") or "normal") != priority:
                continue
            span = task_span(pr)
            row = {
                "title": m["title"], "path": m["path"], "state": st,
                **{k: _fmt(pr.get(k)) for k in ("date", "end", "due", "owner", "number", "priority", "category",
                                                 "internal_due", "estimated", "completed", "repeat")
                   if pr.get(k) not in (None, "", False)},
                **{k: link_targets(pr.get(k))[0] for k in ("customer", "project") if link_targets(pr.get(k))},
                "status": pr.get("status"),
            }
            if pr.get("form"):
                row["form"] = str(pr["form"])
            log = note.section("진행 기록") if st != "done" else None
            if log and (moved := postponed_count(log.content)) >= POSTPONED_MIN:
                row["postponed"] = moved
            if view.area_of(m["path"]):
                row["area"] = view.path_of(view.area_of(m["path"]))
            if not span:  # 날짜를 정하지 않은 할 일
                if not overdue_only and (st != "done" or include_done or state == "done"):
                    undated.append(row)
                continue
            due, inner = deadline(pr), inner_deadline(pr)
            late = st != "done" and due is not None and due < today
            if late:
                row["overdue"] = True
            if overdue_only:
                if late:
                    overdue.append(row)
                continue
            if st == "done" and not (include_done or state == "done"):
                continue
            if (span[0] <= hi and span[1] >= lo) or (inner and lo <= inner <= hi):  # 내부 마감만 이 기간인 일도
                items.append((span[0], row))
            elif late and lo <= today <= hi:
                overdue.append(row)
        items.sort(key=lambda x: (x[0], x[1]["title"]))
        out: dict[str, Any] = {
            "ok": True, "today": today.isoformat(), "weekday": "월화수목금토일"[today.weekday()],
            "from": None if overdue_only else lo.isoformat(), "to": hi.isoformat(),
            "count": len(overdue) if overdue_only else len(items),
            "items": overdue if overdue_only else [r for _, r in items],
        }
        if not overdue_only and overdue:
            out["overdue"] = overdue
        if undated:
            out["undated"] = sorted(undated, key=lambda r: r["title"])
        if not overdue_only and (hi - lo).days <= 400:
            country = self.sched.country
            out["country"] = country
            out["holidays"] = holidays_between(country, lo, hi)
        return out

    # --- 사람의 검토 (승인 화면) ---
    def review(self, reviewer: str, *, path: str, base_hash: str, action: str, comment: str = "") -> dict[str, Any]:
        """사람이 초안을 승인(verified)하거나 의견을 남긴다. 에이전트 도구에는 열지 않는다."""
        who = Agent(reviewer, "full")
        with self._write_lock():
            rel = self.locate(path)
            self._writable(rel)
            self.guard_work(rel, who)
            _, full = self._resolve(rel)
            data = full.read_bytes()
            if version_hash(data) != base_hash:
                raise NoteError("conflict", "검토하는 사이 노트가 바뀌었습니다. 다시 열어 주세요.")
            note = _parse(data, rel)
            now = self._now().isoformat(timespec="seconds")
            if action == "reopen":  # 잘못 누른 승인 되돌리기: 다시 초안으로
                if note.properties.get("status") != "verified":
                    raise NoteError("not_verified", "검증됨(verified) 노트만 되돌릴 수 있습니다.")
                note.properties["status"] = "draft"
                note.properties["updated"] = now
                version = self._write(rel, full, note.render(), who, f"승인 취소: {rel}", stamp_by=False)
                return {"ok": True, "path": rel, "version": version, "status": "draft"}
            if note.properties.get("status") != "draft":
                raise NoteError("not_draft", "초안(draft)만 검토할 수 있습니다.")
            if action == "approve":
                note.properties["status"] = "verified"
            elif action == "comment":
                text = comment.strip()
                if not text:
                    raise NoteError("empty_comment", "의견을 적어 주세요.")
                self._add_comment(rel, full, reviewer, text, now)  # 노트 파일은 그대로 둔다
                return {"ok": True, "path": rel, "version": base_hash, "status": "draft"}
            else:
                raise NoteError("bad_action", "approve, comment, reopen만 됩니다.")
            note.properties["updated"] = now
            version = self._write(rel, full, note.render(), who, f"승인: {rel}", stamp_by=False)
            number = self._number_of(full)
            log = self.reviews.load(number, rel)
            if close(log, now):
                self.reviews.save(number, rel, log)
            self.close_asks(number, reviewer)
        return {"ok": True, "path": rel, "version": version, "status": note.properties["status"]}


    # --- 검증된 노트의 수정 제안 ---
    def propose_edit(
        self,
        agent: Agent,
        *,
        note: str,
        base_hash: str,
        reason: str,
        sections: dict[str, str | None] | None = None,
        properties: dict[str, Any] | None = None,
        lead: str | None = None,
        inbox: list[str] | None = None,
    ) -> dict[str, Any]:
        """검증된(verified) 노트를 바꾸자는 제안을 남긴다. 노트는 그대로 두고, 사람이 승인 화면에서 반영한다.
        sections는 {섹션: 새 내용 전체}(None이면 섹션 삭제, 없는 이름이면 새 섹션), properties는 set_properties와 같은 규칙."""
        agent.require("draft")
        reason = reason.strip()
        if not reason:
            raise NoteError("bad_request", "왜 고치는지(reason)를 한두 줄로 적어 주세요. 승인 화면에 보입니다.")
        if not sections and not properties and lead is None and not inbox:
            raise NoteError("bad_request", "바꿀 내용이 없습니다. sections·properties·lead 중 하나는 주세요.")
        properties = dict(properties or {})
        allowed = AGENT_PROPS | {"status"}
        bad = sorted(k for k in properties if k not in allowed)
        if bad:
            raise NoteError("reserved_property", f"바꿀 수 없는 속성입니다: {', '.join(bad)}")
        if "status" in properties and properties["status"] != "outdated":
            raise NoteError("forbidden", "status는 'outdated'로만 제안할 수 있습니다.")
        with self._write_lock():
            names = self._inbox_refs(inbox)
            rel = self.locate(note)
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
            n = _parse(data, rel)
            if n.properties.get("status") != "verified":
                raise NoteError(
                    "not_verified", "검증된 노트만 수정 제안을 받습니다.",
                    fix="초안·지난 내용 노트는 append_section·set_properties로 직접 고치세요.",
                )
            before = n.render()
            for name, content in (sections or {}).items():
                name = name.strip().removeprefix("##").strip()
                if not name:
                    continue
                sec = n.section(name)
                if content is None or (isinstance(content, str) and not content.strip() and sec is not None):
                    n.sections = [x for x in n.sections if x.name != name]
                elif sec is not None:
                    sec.content = str(content).strip("\n")
                else:
                    n.sections.append(Section(name, str(content).strip("\n")))
            if lead is not None:
                n.lead = lead.strip()
            if properties.get("status") == "outdated" and not (
                properties.get("replaced_by") or n.properties.get("replaced_by")
            ):
                raise NoteError("missing_property", "outdated로 바꿀 때는 replaced_by에 대체 노트 링크를 넣으세요.")
            if properties.get("source"):
                properties["source"] = self._source_links(properties["source"])
            for k, v in properties.items():
                if v is None:
                    n.properties.pop(k, None)
                else:
                    n.properties[k] = v
            self.check_cuts(n.properties.get("number"), _parse(data, rel).properties.get("related"),
                            n.properties.get("related"), agent)
            self._add_sources(n, names, before)
            self._validate(n)
            after = n.render()
            if after == before:
                raise NoteError("no_change", "제안한 내용이 지금 노트와 같습니다.")
            replaced = [x for o in self.proposals.for_note(rel) if o.author == agent.name for x in self._proposal_inbox(o)]
            p = self.proposals.add(Proposal.new(
                path=rel, author=agent.name, via=agent.via, reason=reason, base_version=current, text=after,
                created=self._now().isoformat(timespec="seconds"), base_text=data.decode("utf-8"), inbox=names,
            ))
            held = self._proposal_inbox(p)
            self._settle_inbox([*replaced, *held])
            out = {"ok": True, "proposal": p.id, "path": rel, "state": "pending",
                   "message": "수정 제안을 남겼습니다. 사람이 승인 화면에서 반영하거나 반려합니다. 노트는 아직 그대로입니다."}
            if held:
                out["inbox_waiting"] = held  # 승인되면 정리됨, 반려되면 새 수집으로
            self._add_link_hints(out, PurePosixPath(rel).stem, n)
        return out

    def rewrite_proposals(self, fn) -> int:
        """대기 중인 수정 제안의 글을 fn으로 고친다(비밀 노트 이름 변경 반영). 기준 원문도 같이 고쳐 제안이 계속 얹힌다."""
        n = 0
        with self._write_lock():
            for p in self.pending_proposals():
                text, base = fn(p.text), fn(p.base_text)
                if (text, base) == (p.text, p.base_text):
                    continue
                if base != p.base_text and version_hash(p.base_text.encode("utf-8")) == p.base_version:
                    p.base_version = version_hash(base.encode("utf-8"))
                p.text, p.base_text = text, base
                self.proposals.save(p)
                n += 1
        return n

    def pending_proposals(self) -> list[Proposal]:
        return [p for p in self.proposals.all() if p.state == "pending"]

    def proposal_target(self, p: Proposal) -> tuple[str, str | None]:
        """(지금 노트 원문, 반영할 글). 제안 뒤 노트가 바뀌었으면 제안이 바꾼 부분만 지금 노트 위에 다시 얹는다.
        같은 곳이 바뀌어 얹을 수 없거나 노트가 더는 검증됨이 아니면 반영할 글은 None."""
        rel, full = self._resolve(p.path)
        if not full.exists():
            return "", None
        data = full.read_bytes()
        current = data.decode("utf-8", errors="replace")
        if version_hash(data) == p.base_version:
            return current, p.text
        try:
            if _parse(data, rel).properties.get("status") != "verified":
                return current, None
        except NoteError:
            return current, None
        base = self._proposal_base(p, rel, current)
        if base is None:
            return current, None
        merged = rebase(base, current, p.text)
        if merged is None or merged == current:
            return current, None
        return current, merged

    def _proposal_base(self, p: Proposal, rel: str, current: str) -> str | None:
        """제안할 때의 노트 원문. 예전 제안은 원문을 안 갖고 있어 번호만 빼 보거나 git 기록에서 찾는다."""
        if p.base_text and version_hash(p.base_text.encode("utf-8")) == p.base_version:
            return p.base_text
        bare = without_number(current)
        if version_hash(bare.encode("utf-8")) == p.base_version:
            return bare
        if not self.git:
            return None
        try:
            revs = subprocess.run(["git", "-C", str(self.root), "log", "-n", "100", "--format=%H", "--", rel],
                                  capture_output=True, text=True, check=True).stdout.split()
            for rev in revs:
                old = subprocess.run(["git", "-C", str(self.root), "show", f"{rev}:{rel}"],
                                     capture_output=True, check=True).stdout
                if version_hash(old) == p.base_version:
                    return old.decode("utf-8")
        except (subprocess.CalledProcessError, OSError, UnicodeDecodeError):
            return None
        return None

    def decide_proposal(self, reviewer: str, *, pid: str, action: str, comment: str = "") -> dict[str, Any]:
        """사람이 수정 제안을 반영(apply)하거나 반려(reject)한다. 에이전트 도구에는 열지 않는다."""
        who = Agent(reviewer, "full")
        with self._write_lock():
            p = self.proposals.get(pid)
            if p is None or p.state != "pending":
                raise NoteError("not_found", "처리할 수정 제안이 없습니다. 이미 처리됐을 수 있어요.")
            now = self._now().isoformat(timespec="seconds")
            if action == "reject":
                p.state, p.decided_by, p.decided, p.comment = "rejected", reviewer, now, comment.strip()
                self.proposals.save(p)
                self._settle_inbox(self._proposal_inbox(p))
                return {"ok": True, "path": p.path, "state": "rejected"}
            if action != "apply":
                raise NoteError("bad_action", "apply 또는 reject만 됩니다.")
            rel, full = self._resolve(p.path)
            if not full.exists():
                raise NoteError("not_found", f"노트가 없습니다: {rel}")
            self.guard_work(rel, who)
            _, text = self.proposal_target(p)
            if text is None:
                raise NoteError(
                    "conflict", "제안한 뒤에 노트가 바뀌었고 제안과 같은 곳이 바뀌어 반영할 수 없습니다. "
                                "반려하고 에이전트에게 다시 제안받으세요.",
                )
            n = _parse(text.encode("utf-8"), rel)
            n.properties["updated"] = now
            self._validate(n)
            reason = p.reason.splitlines()[0][:80]
            proposer = actor_of(p.author, p.via) or p.author
            version = self._write(rel, full, n.render(), who, f"수정 제안 반영: {rel} ({proposer}: {reason})",
                                  actor=proposer, trail=f"{proposer} 제안 → {reviewer} 승인")
            self.proposals.remove(p.id)
            moved = self._proposal_inbox(p)
            self._mark_inbox_done(self._links([x for x in moved if not self._sent_back(x)]), PurePosixPath(rel).stem,
                                  Agent(p.author, "draft", via=p.via), merged=True)
            for other in self.proposals.for_note(rel):  # 같은 노트의 다른 대기 제안: 겹치지 않으면 그대로 둔다
                if other.state == "pending" and self.proposal_target(other)[1] is None:
                    other.state, other.decided_by, other.decided = "stale", reviewer, now
                    other.comment = "다른 제안이 먼저 반영돼 같은 곳이 바뀌었습니다. 다시 읽고 제안하세요."
                    self.proposals.save(other)
                    moved += self._proposal_inbox(other)
            self._settle_inbox(moved)
        return {"ok": True, "path": rel, "state": "applied", "version": version,
                "status": n.properties.get("status")}
