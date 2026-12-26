"""같은 일 알림: AI가 새 일정이나 지식 노트를 저장할 때, 끝나지 않은 일정 중 같은 일로 보이는 것을 찾는다.

저장은 막지 않는다. 정말 같은 일인지는 에이전트가 두 노트를 읽고 정한다.
고객사·프로젝트가 같은 것만 후보이고, 제목이 다르게 쓰여도 찾도록 어미를 떼지 않고 앞머리가 같은 낱말을 같게 본다
('로그인하면' ↔ '로그인').
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .graph_check import _words
from .note import Note, link_targets

CHECKED_TYPES = frozenset({"task", "troubleshooting", "reference", "howto"})
MAX_SAME = 3
# 어느 일에나 나와 같은 일인지 가르지 못하는 말
_COMMON = frozenset("""요청 확인 문의 오류 장애 문제 처리 작업 점검 조치 수정 변경 관련 현상 발생 대응 지원 진행 완료 검토 준비
나온다 보낸다 한다 했다 된다 않는다 달라고 정한다 정리한다 내용 사용자 담당자 담당 고객사 시스템 있음 없음 안됨 필요 예정 일정 회의 보고 경우 일부 이후 다시 조사""".split())
_NOT_SURE = re.compile(r"조사 ?중|확인 ?중|파악 ?중|분석 ?중|확인 ?필요|확인 안 ?[됨된]|미확[인정]|추정|불명|모름|모른다|알 수 없")
_HEADS = ("요청 내용", "내용", "증상", "지금 상황", "원인", "핵심 내용", "해결")


@dataclass
class OpenTask:
    path: str
    title: str
    number: int | None
    state: str
    due: str
    customer: list[str]
    project: list[str]
    note: Note


def _clean(words: list[str], drop: set[str]) -> set[str]:
    return {w for w in words if w not in _COMMON and w not in drop and not any(w.startswith(c) and len(w) <= len(c) + 2 for c in _COMMON)}


def _overlap(a: set[str], b: set[str]) -> set[str]:
    """a의 낱말 중 b에 앞머리가 같은 낱말이 있는 것."""
    return {x for x in a if any(x.startswith(y) or y.startswith(x) for y in b)}


def _body(note: Note) -> str:
    return " ".join([str(note.properties.get("summary") or ""), note.lead,
                     *(s.content for s in note.sections if s.name in _HEADS)])


def _names(note: Note, key: str) -> list[str]:
    return [x.lower() for x in link_targets(note.properties.get(key))]


def same_tasks(title: str, note: Note, tasks: list[OpenTask]) -> list[tuple[OpenTask, list[str]]]:
    """같은 일로 보이는 일정과 겹치는 말. 비슷한 것부터 많아야 MAX_SAME개."""
    cust, proj = _names(note, "customer"), _names(note, "project")
    linked = {x.lower() for k in ("related", "source") for x in link_targets(note.properties.get(k))}
    out = []
    for t in tasks:
        tc, tp = [x.lower() for x in t.customer], [x.lower() for x in t.project]
        shared = set(cust) & set(tc) or set(proj) & set(tp)
        if t.title.lower() in linked or title.lower() in _names(t.note, "related"):
            continue  # 이미 서로 이은 후속 작업
        if not shared and ((cust or proj) and (tc or tp)):
            continue  # 서로 다른 고객사·프로젝트
        drop = set(_words(" ".join([*cust, *proj, *tc, *tp])))
        ta, tb = _clean(_words(title), drop), _clean(_words(t.title), drop)
        a, b = ta | _clean(_words(_body(note)), drop), tb | _clean(_words(_body(t.note)), drop)
        if not a or not b:
            continue
        small, big = (a, b) if len(a) <= len(b) else (b, a)
        whole = _overlap(small, big)
        heads = _overlap(ta, tb) if len(ta) <= len(tb) else _overlap(tb, ta)
        # 제목끼리, 또는 한쪽 제목의 말이 저쪽 본문에 얼마나 나오는지
        head = max(len(heads) / min(len(ta), len(tb)) if ta and tb else 0,
                   *(len(_overlap(x, y)) / len(x) if len(x) >= 2 else 0 for x, y in ((ta, b), (tb, a))))
        score = 0.6 * head + 0.4 * len(whole) / len(small)
        if len(whole) >= 2 and score >= (0.45 if shared else 0.7):
            out.append((score, t, sorted(whole, key=lambda w: (w not in heads, w))[:4]))
    out.sort(key=lambda x: (-x[0], x[1].path))
    return [(t, why) for _, t, why in out[:MAX_SAME]]


def same_task_hint(title: str, note: Note, tasks: list[OpenTask]) -> list[dict]:
    if note.properties.get("type") not in CHECKED_TYPES or note.properties.get("state") == "done":
        return []
    found = same_tasks(title, note, tasks)
    if not found:
        return []
    return [{
        "code": "same_task", "message": "끝나지 않은 일정 중 같은 일로 보이는 것이 있습니다. 같은 일은 노트 하나에 모읍니다.",
        "fix": "후보를 read_note로 읽으세요. 같은 일이면 새로 알게 된 내용을 그 일정에 update_task(memo=무엇을 했고 무엇을 알았는지, "
               "inbox=이 노트를 만든 수집함 노트)로 옮긴 뒤 방금 만든 노트를 delete_note로 지우세요. 기한이나 할 일이 다른 후속 작업이면 "
               "그대로 두고 두 노트를 related로 서로 이으세요. 우연히 말만 겹치면 그대로 두세요. 사용자에게 묻지 말고 정한 뒤 "
               "보고에 이유를 한 줄 적으세요.",
        "candidates": [{"number": t.number, "title": t.title, "state": t.state, "due": t.due,
                        "why": "겹치는 말: " + ", ".join(why)} for t, why in found],
    }]


def cause_hint(note: Note) -> list[dict]:
    """원인을 확인하지 못한 문제 해결 노트. 아직 끝나지 않은 일이니 요청·장애에 적어야 한다."""
    if note.properties.get("type") != "troubleshooting":
        return []
    sec = note.section("원인")
    if sec is None or not _NOT_SURE.search(sec.content):
        return []
    return [{"code": "cause_not_confirmed", "message": "원인을 확인하지 못한 문제 해결 노트입니다.",
             "fix": "아직 조사 중이면 요청·장애에 적습니다. 같은 일의 일정이 있으면 update_task(memo=...)로 옮기고, 없으면 "
                    "create_task(form=\"issue\")로 만든 뒤 이 노트를 delete_note로 지우세요. 원인을 확인했으면 원인 항목을 확인한 사실로 고치세요."}]
