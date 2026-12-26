"""저장 전 검사. 모든 문제를 모아 한 번에 돌려준다."""

from __future__ import annotations

import re
from collections.abc import Callable

from ..masking import detect
from .errors import NoteError
from .note import Note, body_links, link_targets
from .repeat import FORMS as REPEAT_FORMS
from .repeat import parse as parse_repeat
from .schedule import day_of, parse_remind, parse_when
from .schema import (
    ALL_PROPS,
    AREA_KINDS,
    AREA_STATES,
    DATE_PROPS,
    DATED_RECORDS,
    DUE_BASES,
    MAX_TASK_LINKS,
    NO_LINK_PROPS,
    PROJECT_STATES,
    STATUS_VALUES,
    TASK_PRIORITIES,
    TASK_STATES,
    TASK_TEXT_PROPS,
    TYPES,
    WORK_ONLY_PROPS,
)

_DATE_LIKE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ID_PREFIX = re.compile(r"^(?:[A-Z]{2,}-\d+|\d{8,}|\d{12,})[\s_-]")
_BAD_CHARS = re.compile(r'[\\/:*?"<>|#^\[\]]')

# 폴더 이름 -> 그 폴더에 있는 노트 제목(소문자) 집합을 돌려주는 함수
FolderTitles = Callable[[str], set[str]]

# 저장 규칙(오류 code) -> (화면 이름, 무엇을 보는지). 볼트 점검 화면과 무시 설정에 쓴다.
RULES: dict[str, tuple[str, str]] = {
    "unknown_type": ("알 수 없는 종류", "type 속성이 정해진 노트 종류가 아님"),
    "unknown_property": ("정해지지 않은 속성", "프론트매터에 규정에 없는 속성이 있음"),
    "missing_property": ("필수 속성 없음", "종류마다 꼭 있어야 하는 속성(hubs·project 등)이 빠짐"),
    "bad_status": ("상태 값 오류", "status가 draft·verified·outdated 등이 아님"),
    "bad_property": ("속성 값 오류", "state·priority 같은 속성 값이 정해진 형식이 아님"),
    "bad_date": ("날짜 형식 오류", "date·due·end를 날짜로 읽을 수 없음"),
    "bad_link": ("링크 형식 오류", "링크여야 하는 속성이 [[노트 이름]] 형식이 아님"),
    "missing_link_target": ("없는 노트를 가리킴", "hubs·project·customer가 가리키는 노트가 없음"),
    "link_not_allowed": ("링크 금지 자리", "날짜나 일부 속성 값을 [[링크]]로 씀"),
    "missing_section": ("필수 섹션 없음", "종류마다 꼭 있어야 하는 '## 섹션'이 없거나 비어 있음"),
    "duplicate_section": ("섹션 이름 중복", "같은 이름의 '## 섹션'이 여럿"),
    "repeated_link": ("링크 중복", "속성에 넣은 링크를 본문에 다시 씀"),
    "too_long": ("분량 초과", "AI가 새로 쓴 항목이 틀에 정한 글자 수를 넘음"),
    "too_large": ("너무 큰 노트", "본문이 20만 자를 넘거나 속성 값 하나가 3,000자를 넘음"),
    "sensitive_content": ("민감 정보", "IP·계정·비밀번호로 보이는 값이 있음"),
    "known_secret": ("비밀 노트 값", "비밀 노트에 등록된 값이 그대로 들어 있음"),
}
# 공간 설정에서 '무시하고 저장'으로 돌릴 수 있는 규칙. 나머지는 화면·일정이 깨지므로 늘 지킨다.
IGNORABLE_RULES = (
    "unknown_property", "missing_property", "missing_section", "duplicate_section",
    "repeated_link", "link_not_allowed", "missing_link_target", "bad_link", "too_long",
)


# 민감 정보 종류(masking.detect의 kind) -> 화면 이름
SENSITIVE_KO = {
    "ip": "IP 주소", "account": "계정·로그인 ID", "password": "비밀번호", "private_key": "개인 키",
    "connection_string": "접속 문자열", "resident_number": "주민등록번호", "phone": "전화번호", "email": "이메일",
}


def sensitive_summary(kinds: dict[str, int]) -> str:
    """{'ip': 2, 'password': 1} -> 'IP 주소 2곳, 비밀번호 1곳'"""
    return ", ".join(f"{SENSITIVE_KO.get(k, k)} {n}곳" for k, n in sorted(kinds.items(), key=lambda kv: -kv[1]))


def rule_label(code: str) -> str:
    return RULES.get(code, (code, ""))[0]


MAX_BODY = 200_000  # 노트 한 건의 본문 글자 수
MAX_PROP = 3_000  # 속성 값 하나의 글자 수


def note_too_large(note: Note) -> NoteError | None:
    """노트 한 건의 크기 상한. 넘으면 다른 검사 없이 이 문제만 돌려준다."""
    size = len(note.lead) + sum(len(s.name) + len(s.content) for s in note.sections)
    if size > MAX_BODY:
        return NoteError(
            "too_large", f"노트가 너무 큽니다(본문 {size:,}자, 상한 {MAX_BODY:,}자).",
            fix="원본을 통째로 넣지 말고 필요한 내용만 정리하거나, 주제별로 여러 노트로 나눠 저장하세요.",
        )

    def longest(v) -> int:
        if isinstance(v, str):
            return len(v)
        if isinstance(v, (list, tuple)):
            return max((longest(x) for x in v), default=0)
        if isinstance(v, dict):
            return max((max(len(str(k)), longest(x)) for k, x in v.items()), default=0)
        return 0

    for k, v in note.properties.items():
        if longest(v) > MAX_PROP or (isinstance(v, (list, tuple)) and len(v) > 200):
            return NoteError(
                "too_large", f"'{k}' 속성 값이 너무 깁니다(상한 {MAX_PROP:,}자, 목록 200개).",
                fix="긴 내용은 본문 섹션으로 옮기세요.", details={"property": k},
            )
    return None


# 제목에 쓸 수 없는 보이지 않는 문자: 제어 문자, 글자 방향을 바꾸는 문자, 폭 없는 공백
_HIDDEN_CHARS = re.compile("[\\x00-\\x1f\\x7f-\\x9f\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def check_title(title: str, *, dated: bool) -> list[NoteError]:
    errs = []
    t = title.strip()
    if not t:
        errs.append(NoteError("bad_title", "제목이 비어 있습니다."))
        return errs
    if _HIDDEN_CHARS.search(title):
        errs.append(NoteError(
            "bad_title", "제목에 줄바꿈·탭 같은 제어 문자나 보이지 않는 문자가 있습니다.",
            fix="한 줄짜리 보이는 글자만 쓰세요.",
        ))
        return errs
    if t[0] in ".-" or t[-1] == ".":
        errs.append(NoteError(
            "bad_title", "제목은 '.'이나 '-'로 시작하거나 '.'으로 끝날 수 없습니다.",
            fix="앞뒤의 점·빼기 기호를 빼세요.",
        ))
    if len(t) > 80:
        errs.append(NoteError("bad_title", "제목이 80자를 넘습니다.", fix="짧은 제목으로 줄이세요."))
    if _BAD_CHARS.search(t):
        errs.append(NoteError(
            "bad_title", "제목에 파일명으로 쓸 수 없는 문자가 있습니다.",
            fix='\\ / : * ? " < > | # ^ [ ] 를 빼세요.',
        ))
    if not dated and (_DATE_LIKE.match(t) or _ID_PREFIX.match(t)):
        errs.append(NoteError(
            "bad_title", "제목에 날짜나 ID 접두어를 붙이지 않습니다. 그래프의 노드 이름이 제목입니다.",
            fix="사람이 읽는 짧은 제목만 쓰세요. 날짜는 created 속성에 서버가 넣습니다.",
        ))
    return errs


_MDLINK = re.compile(r"^\[([^\]]{1,100})\]\((https?://[^\s)]{1,2000})\)$")


def task_link_ok(v: str) -> bool:
    v = v.strip()
    m = _MDLINK.match(v)
    url = m.group(2) if m else v
    return bool(re.match(r"^https?://[^\s]{1,2000}$", url))


def _check_task(pr: dict) -> list[NoteError]:
    errs = []
    if pr.get("state") not in (None, *TASK_STATES):
        errs.append(NoteError(
            "bad_property", f"일정의 state는 {', '.join(TASK_STATES)} 중 하나입니다.", details={"property": "state"},
        ))
    for k in DATE_PROPS:
        v = pr.get(k)
        if v in (None, ""):
            continue
        try:
            parse_when(v)
        except ValueError:
            errs.append(NoteError(
                "bad_date", f"'{k}' 값을 날짜로 읽을 수 없습니다.",
                fix="YYYY-MM-DD, 시각이 있으면 YYYY-MM-DDTHH:MM으로 쓰세요.", details={"property": k},
            ))
    if pr.get("end") not in (None, ""):
        start, end = day_of(pr.get("date")), day_of(pr.get("end"))
        if not start:
            errs.append(NoteError("bad_date", "end는 date(시작)가 있을 때만 씁니다.", details={"property": "end"}))
        elif end and end < start:
            errs.append(NoteError("bad_date", "end가 date보다 앞섭니다.", details={"property": "end"}))
    for k, limit in TASK_TEXT_PROPS.items():
        v = pr.get(k)
        if v in (None, ""):
            continue
        if not isinstance(v, str):
            errs.append(NoteError("bad_property", f"'{k}'는 글 한 줄입니다.", details={"property": k}))
        elif limit and len(v) > limit:
            errs.append(NoteError("bad_property", f"'{k}'는 {limit}자까지입니다.", details={"property": k}))
    if pr.get("priority") not in (None, "", *TASK_PRIORITIES):
        errs.append(NoteError("bad_property", f"priority는 {', '.join(TASK_PRIORITIES)} 중 하나입니다.",
                              details={"property": "priority"}))
    if pr.get("due_basis") not in (None, "", *DUE_BASES):
        errs.append(NoteError("bad_property", f"due_basis는 {', '.join(DUE_BASES)} 중 하나입니다.",
                              details={"property": "due_basis"}))
    if pr.get("estimated") not in (None, True, False):
        errs.append(NoteError("bad_property", "estimated는 true 또는 false입니다.", details={"property": "estimated"}))
    if pr.get("repeat") not in (None, ""):
        try:
            parse_repeat(pr["repeat"])
        except ValueError as e:
            errs.append(NoteError("bad_property", str(e), fix=f"이렇게 씁니다: {REPEAT_FORMS}", details={"property": "repeat"}))
    links = pr.get("links")
    if links not in (None, "", []):
        items = links if isinstance(links, list) else [links]
        bad = [x for x in items if not isinstance(x, str) or not task_link_ok(x)]
        if bad or len(items) > MAX_TASK_LINKS:
            errs.append(NoteError(
                "bad_property", f"links는 http(s) 주소 목록입니다(최대 {MAX_TASK_LINKS}개, 주소 2000자, 이름 100자).",
                fix="'https://…' 또는 '[이름](https://…)'로 쓰세요.", details={"property": "links"},
            ))
    if pr.get("remind") not in (None, ""):
        try:
            parse_remind(pr.get("remind"))
        except ValueError:
            errs.append(NoteError(
                "bad_property", "remind는 none, 또는 30m·2h·1d처럼 '숫자+m/h/d'(쉼표로 여럿)입니다.",
                details={"property": "remind"},
            ))
    return errs


def check_note(
    note: Note,
    *,
    folder_titles: FolderTitles,
    mask_allow: frozenset[str] = frozenset(),
    sensitive_skip: frozenset[str] = frozenset(),
    personal: bool = False,
) -> list[NoteError]:
    """personal: 개인 영역의 노트. 기술 분야(허브)와 고객사를 요구하지 않는다."""
    errs: list[NoteError] = []
    pr = note.properties
    ntype = pr.get("type")
    spec = TYPES.get(ntype) if isinstance(ntype, str) else None
    if spec is None:
        errs.append(NoteError(
            "unknown_type", f"알 수 없는 종류입니다: {ntype!r}",
            fix="get_guidelines로 종류 목록을 확인하세요.", details={"types": sorted(TYPES)},
        ))
        return errs

    # 속성
    unknown = sorted(k for k in pr if k not in ALL_PROPS)
    if unknown:
        errs.append(NoteError(
            "unknown_property", f"정해지지 않은 속성입니다: {', '.join(unknown)}",
            fix="본문 섹션으로 옮기거나 빼세요.", details={"allowed": sorted(ALL_PROPS)},
        ))
    for p in spec.required_props:
        if personal and p in WORK_ONLY_PROPS:
            continue
        v = pr.get(p)
        if v in (None, "", []):
            errs.append(NoteError(
                "missing_property", f"{ntype} 노트에는 '{p}' 속성이 필요합니다.",
                details={"property": p},
            ))
    if pr.get("status") not in STATUS_VALUES:
        errs.append(NoteError("bad_status", f"status는 {', '.join(STATUS_VALUES)} 중 하나여야 합니다."))
    if ntype == "project" and pr.get("state") not in (None, *PROJECT_STATES):
        errs.append(NoteError("bad_property", f"state는 {', '.join(PROJECT_STATES)} 중 하나입니다."))
    if ntype == "task":
        errs.extend(_check_task(pr))
    if pr.get("form") not in (None, "") and (ntype != "task" or pr["form"] != "issue"):
        errs.append(NoteError("bad_property", "form은 일정 노트의 issue(요청·장애)만 씁니다.", details={"property": "form"}))
    if ntype in DATED_RECORDS and pr.get("date") not in (None, ""):
        try:
            parse_when(pr["date"])
        except ValueError:
            errs.append(NoteError("bad_date", "'date' 값을 날짜로 읽을 수 없습니다.",
                                  fix="YYYY-MM-DD, 시각이 있으면 YYYY-MM-DDTHH:MM으로 쓰세요.", details={"property": "date"}))
    if ntype == "group" and pr.get("state") not in (None, "", *PROJECT_STATES):
        errs.append(NoteError("bad_property", f"state는 {', '.join(PROJECT_STATES)} 중 하나입니다.",
                              details={"property": "state"}))
    if ntype == "project" and pr.get("customer") in (None, "", []) and pr.get("area") in (None, "", []):
        errs.append(NoteError(
            "missing_property", "project 노트에는 customer(고객사 일) 또는 area(자사·개인 일) 중 하나가 필요합니다.",
            fix="고객사 사업이면 customer, 회사 자체 사업이나 개인 프로젝트면 area에 영역 이름을 넣으세요.",
            details={"property": "customer"},
        ))
    if ntype == "area":
        if pr.get("kind") not in (None, "", *AREA_KINDS):
            errs.append(NoteError("bad_property", f"영역의 kind는 {', '.join(AREA_KINDS)} 중 하나입니다.",
                                  details={"property": "kind"}))
        if pr.get("state") not in (None, "", *AREA_STATES):
            errs.append(NoteError("bad_property", f"영역의 state는 {', '.join(AREA_STATES)} 중 하나입니다.",
                                  details={"property": "state"}))

    # 링크 속성
    for prop, folder in spec.link_props.items():
        v = pr.get(prop)
        if v in (None, "", []):
            continue
        targets = link_targets(v)
        if not targets:
            errs.append(NoteError(
                "bad_link", f"'{prop}'는 [[노트 이름]] 형식의 링크여야 합니다.", details={"property": prop},
            ))
            continue
        existing = folder_titles(folder)
        missing = [t for t in targets if t.lower() not in existing]
        if missing:
            errs.append(NoteError(
                "missing_link_target",
                f"'{prop}'가 가리키는 노트가 {folder}에 없습니다: {', '.join(missing)}",
                fix="search로 정확한 이름을 찾으세요. 허브·고객사·프로젝트는 먼저 있어야 합니다.",
                details={"property": prop, "missing": missing},
            ))
    for prop in NO_LINK_PROPS:
        if prop in pr and link_targets(pr[prop]):
            errs.append(NoteError(
                "link_not_allowed", f"'{prop}' 값은 링크로 만들지 않습니다.", details={"property": prop},
            ))

    # 본문 섹션
    names = [s.name for s in note.sections]
    for req in spec.required_sections:
        sec = note.section(req)
        if sec is None or not sec.content.strip():
            errs.append(NoteError(
                "missing_section", f"'## {req}' 섹션이 없거나 비어 있습니다.",
                fix="내용을 모르면 '확인 필요'라고 적으세요. 추정은 추정이라고 적습니다.",
                details={"section": req},
            ))
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        errs.append(NoteError("duplicate_section", f"같은 이름의 섹션이 여럿입니다: {', '.join(dup)}"))

    # 속성에 넣은 링크는 본문에 다시 쓰지 않는다
    prop_links = set()
    for k, v in pr.items():
        if k in ("related", "follows"):
            continue
        prop_links.update(t.lower() for t in link_targets(v))
    linked = {t.lower() for t in body_links(note.body)}
    repeated = sorted(prop_links & linked)
    if repeated:
        errs.append(NoteError(
            "repeated_link", "속성에 넣은 링크를 본문에 다시 썼습니다.",
            fix="본문에서는 링크 없이 이름만 쓰세요.", details={"links": repeated},
        ))
    date_links = sorted(t for t in linked if _DATE_ONLY.match(t))  # '2026-12-10 회의' 같은 회의록·일지 제목은 된다
    if date_links:
        errs.append(NoteError("link_not_allowed", "날짜는 링크로 만들지 않습니다.", details={"links": date_links}))

    # 민감 정보
    found = [f for f in detect(note.render(), allow=mask_allow) if f.kind not in sensitive_skip]
    if found:
        errs.append(NoteError(
            "sensitive_content",
            "민감 정보로 보이는 값이 있어 저장하지 않았습니다. 값은 돌려주지 않습니다.",
            fix="IP·계정·비밀번호는 쓰지 말고 서버나 비밀 노트의 이름으로 가리키세요. "
                "가려진 자리표시자(<IP-1> 등)는 그대로 둬도 됩니다.",
            details={"findings": [f.to_dict() for f in found]},
        ))
    return errs
