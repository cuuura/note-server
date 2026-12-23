"""연결 규칙 알림: 저장은 막지 않고, 노트가 소속(허브·고객사·프로젝트)으로만 이어졌거나
제품·사람·관련 노트 링크가 빠졌을 때 저장 결과의 link_hints로 알려 준다.

판단(정말 관련이 있는가)은 규정대로 에이전트가 한다. 서버는 빠진 것과 후보만 찾는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .graph_check import suggest
from .note import Note, body_links, code_spans, link_targets
from .schema import CONCEPTS, LOGS, NOTES

MAX_RELATED = 3
# 다른 내용 노트와 이어 볼 종류
LINKED_TYPES = {"howto", "troubleshooting", "decision", "reference", "meeting", "log"}
PEOPLE_TYPES = LINKED_TYPES | {"task", "project", "talk", "interview", "diary", "lesson"}
# 여기로 가는 링크만 '관련 노트'로 친다(허브·고객사·프로젝트 같은 소속, 제품, 사람은 아니다)
CANDIDATE_FOLDERS = {NOTES, LOGS}
_WIKI = re.compile(r"\[\[[^\]]*\]\]")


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


def _related(title: str, note: Note, rows: list[NoteRow], texts: dict[str, dict], skip: set[str]) -> list[tuple[NoteRow, str]]:
    """이어 볼 만한 노트와 이유. 그래프 점검(core.graph_check)의 제안과 같은 기준이다."""
    pool = {r.path: r for r in rows
            if r.folder in CANDIDATE_FOLDERS and r.status != "outdated" and r.path in texts}
    me = "(이 노트)"  # 저장 전 제안이면 색인의 옛 본문이 아니라 고친 본문으로 견준다
    bag = {p: texts[p] for p in pool if texts[p]["title"].lower() != title.lower()}
    bag[me] = {"title": title, "aliases": [str(a) for a in note.properties.get("aliases") or []], "body": note.body}
    return [(pool[x["path"]], x["why"]) for x in suggest(bag, [me], {me: skip}).get(me, [])]


def link_hints(title: str, note: Note, rows: list[NoteRow], texts: dict[str, dict],
               incoming: list[str] = ()) -> list[dict]:
    """texts: Index.texts(). 제목·본문을 견줘 관련 노트 후보를 찾는 데만 쓴다.
    incoming: 이 노트를 가리키는 노트 경로. 저쪽에서 이미 이었으면 이어진 것으로 친다."""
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
        content = [r for r in rows if (r.path in linked or r.path in incoming) and r.folder in CANDIDATE_FOLDERS]
        if not content:
            cand = _related(title, note, rows, texts, skip)
            hints.append({
                "code": "no_related", "message": "소속(허브·고객사·프로젝트) 말고 이어진 지식 노트나 기록이 없습니다.",
                "fix": f"후보와 search 결과를 읽어 보고, 정말 관련 있으면 related에 최대 {MAX_RELATED}개 넣고 본문에 이유를 "
                       "한 줄 쓰세요. 없으면 억지로 잇지 말고 보고에 '관련 노트 없음'이라고 적으세요.",
                "candidates": [{**ref(r), "why": why} for r, why in cand],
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
