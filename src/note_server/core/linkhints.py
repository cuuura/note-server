"""연결 규칙 알림: 저장은 막지 않고, 노트가 소속(허브·고객사·프로젝트)으로만 이어졌거나
제품·사람·관련 노트 링크가 빠졌을 때 저장 결과의 link_hints로 알려 준다.

판단(정말 관련이 있는가)은 규정대로 에이전트가 한다. 서버는 빠진 것과 후보만 찾는다.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from .note import Note, body_links, code_spans, link_targets
from .schema import AREAS, CONCEPTS, CUSTOMERS, HUBS, INBOX, LOGS, META, NOTES, PROJECTS

MAX_RELATED = 3
# 다른 내용 노트와 이어 볼 종류
LINKED_TYPES = {"howto", "troubleshooting", "decision", "reference", "meeting", "log"}
PEOPLE_TYPES = LINKED_TYPES | {"task", "project"}
# 소속·분류를 나타내는 폴더. 여기로 가는 링크는 '관련 노트'로 치지 않는다
CLASS_FOLDERS = {AREAS, HUBS, CUSTOMERS, PROJECTS, INBOX, META}
CANDIDATE_FOLDERS = {NOTES, LOGS}
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9.+#-]+|[가-힣]{2,}")
_WIKI = re.compile(r"\[\[[^\]]*\]\]")
# 어느 노트에나 나올 수 있어 관련 근거가 못 되는 말
_STOP = {"확인", "오류", "조치", "점검", "적용", "검토", "설정", "작업", "절차", "방법", "문제", "관련", "실패", "완료",
         "내용", "정보", "처리", "기록", "사용", "위한", "대상", "경우", "환경", "노트", "회의", "협의", "결과"}


@dataclass
class NoteRow:
    """색인에서 읽은 노트 한 건(비밀 노트 제외)."""

    path: str
    title: str
    type: str | None
    status: str | None
    summary: str = ""
    aliases: list[str] = field(default_factory=list)
    number: int | None = None

    @property
    def folder(self) -> str:
        return self.path.split("/", 1)[0]


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)} - _STOP


def _prose(note: Note) -> str:
    """링크와 코드 블록을 뺀 본문."""
    out, pos = [], 0
    for a, b in code_spans(note.body):
        out.append(note.body[pos:a])
        pos = max(pos, b)
    out.append(note.body[pos:])
    return _WIKI.sub(" ", " ".join(out))


def _named(text: str, name: str) -> bool:
    """text에 name이 낱말로 나오는가. 한글 이름 뒤의 조사는 허용한다."""
    pat = rf"(?<![A-Za-z0-9가-힣]){re.escape(name)}" + (r"(?![A-Za-z0-9])" if name[-1].isascii() else "")
    return re.search(pat, text, re.IGNORECASE) is not None


def _related(title: str, note: Note, rows: list[NoteRow], skip: set[str]) -> list[NoteRow]:
    """제목·별칭·요약·적용 대상의 말이 겹치는 노트. 드문 말이 겹칠수록 앞에 온다."""
    pr = note.properties
    own = [title, str(pr.get("summary") or ""), *map(str, pr.get("aliases") or [])]
    applies = pr.get("applies_to") or []
    own += [str(x) for x in (applies if isinstance(applies, list) else [applies])]
    mine = _words(" ".join(own))
    # 소속 이름(고객사·프로젝트·허브·영역)은 이미 속성이 잇고 있다
    for r in rows:
        if r.folder in CLASS_FOLDERS - {INBOX, META}:
            mine -= _words(" ".join([r.title, *r.aliases]))
    pool = [(r, _words(" ".join([r.title, r.summary, *r.aliases]))) for r in rows
            if r.folder in CANDIDATE_FOLDERS and r.status != "outdated"]
    freq = Counter(w for _, ws in pool for w in ws)
    found = []
    for r, ws in pool:
        both = mine & ws
        if r.path in skip or len(both) < 2:
            continue
        found.append((sum(1 / freq[w] for w in both), r))
    found.sort(key=lambda x: (-x[0], x[1].path))
    return [r for _, r in found[:MAX_RELATED]]


def link_hints(title: str, note: Note, rows: list[NoteRow]) -> list[dict]:
    pr = note.properties
    ntype = pr.get("type")
    if ntype == "hub":
        if str(pr.get("summary") or "").strip():
            return []
        return [{"code": "hub_summary", "message": "허브에 설명(summary)이 없습니다.",
                 "fix": "무엇을 넣고 무엇을 넣지 않는 허브인지 두세 줄로 summary에 쓰세요."}]
    if ntype not in PEOPLE_TYPES:
        return []

    by_name: dict[str, NoteRow] = {}
    for r in rows:
        by_name.setdefault(r.title.lower(), r)
    for r in rows:
        for a in r.aliases:
            by_name.setdefault(a.lower(), r)
    me = by_name.get(title.lower())
    targets = body_links(note.body)
    for k, v in pr.items():
        if k != "source":  # 출처(원본)는 관련 노트가 아니다
            targets += link_targets(v)
    linked = {r.path for t in targets if (r := by_name.get(t.lower()))}
    skip = linked | ({me.path} if me else set())
    prose = _prose(note)
    hints: list[dict] = []

    def ref(r: NoteRow) -> dict:
        return {"number": r.number, "title": r.title, "summary": r.summary[:120]}

    if ntype in LINKED_TYPES:
        content = [r for r in rows if r.path in linked and r.folder in CANDIDATE_FOLDERS]
        if not content:
            cand = _related(title, note, rows, skip)
            hints.append({
                "code": "no_related", "message": "소속(허브·고객사·프로젝트) 말고 이어진 지식 노트나 기록이 없습니다.",
                "fix": f"후보와 search 결과를 읽어 보고, 정말 관련 있으면 related에 최대 {MAX_RELATED}개 넣고 본문에 이유를 "
                       "한 줄 쓰세요. 없으면 억지로 잇지 말고 보고에 '관련 노트 없음'이라고 적으세요.",
                "candidates": [ref(r) for r in cand],
            })
        if len(link_targets(pr.get("related"))) > MAX_RELATED:
            hints.append({"code": "many_related", "message": f"related가 {MAX_RELATED}개를 넘습니다.",
                          "fix": "가장 관련 있는 것만 남기세요."})

    products = [r for r in rows if r.folder == CONCEPTS and r.type == "concept"]
    if ntype in ("howto", "troubleshooting"):
        applies = pr.get("applies_to") or []
        text = " ".join([title, *map(str, applies if isinstance(applies, list) else [applies])])
        miss = [r for r in products if r.path not in skip
                and any(_named(_WIKI.sub(" ", text), n) for n in [r.title, *r.aliases] if len(n) >= 2)]
        if miss:
            hints.append({"code": "product_link", "message": "제품·기술 노트가 있는데 applies_to가 글자로만 적혀 있습니다.",
                          "fix": "applies_to에 링크로 쓰세요. 버전은 링크 뒤에 붙입니다. 예: \"[[제품]] v2.4\"",
                          "candidates": [ref(r) for r in miss]})

    people = [r for r in rows if r.type == "person" and r.path not in skip
              and any(_named(prose, n) for n in [r.title, *r.aliases] if len(n) >= 2)]
    if people:
        hints.append({"code": "person_link", "message": "사람 노트가 있는 이름이 링크 없이 적혀 있습니다.",
                      "fix": "본문에서 처음 나오는 이름을 [[이름]]으로 쓰세요. 이름만 같은 다른 사람이면 그대로 두세요.",
                      "candidates": [ref(r) for r in people]})
    return hints
