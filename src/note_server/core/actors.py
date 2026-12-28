"""누가 노트를 만들고 고쳤는지: 사람(계정 이름)·Claude·ChatGPT 같은 AI 앱 이름.

사람 계정 하나로 여러 AI 앱을 MCP로 연결하면 계정 이름만으로는 어느 AI가 했는지 모른다.
그래서 AI 앱이 연결할 때 등록한 이름(OAuth client_name)을 보고 'Claude'·'ChatGPT'처럼 정리해
노트 속성(created_by·updated_by)과 git 커밋(Note-Actor 줄)에 남긴다. 이 값은 서버만 쓴다.
"""

from __future__ import annotations

import re

import yaml

# 서버 안에서 돌아가는 정리 작업. 이들이 쓴 것은 '고친이'를 바꾸지 않고 이력에도 숨긴다
SYSTEM_ACTORS = frozenset({"note-server", "linter", "note-intake", "secret-workshop"})

# 등록 이름에 이 낱말이 들어 있으면 그 앱으로 본다(앞에 있는 것이 먼저)
_APPS = (
    ("chatgpt", "ChatGPT"), ("openai", "ChatGPT"),
    ("claude", "Claude"), ("anthropic", "Claude"),
    ("gemini", "Gemini"), ("google", "Gemini"), ("bard", "Gemini"),
    ("copilot", "Copilot"), ("perplexity", "Perplexity"), ("cursor", "Cursor"), ("mistral", "Mistral"),
    ("grok", "Grok"),
)
# 예전에 AI마다 따로 만든 계정 이름
_ACCOUNTS = {"chatgpt": "ChatGPT", "claude": "Claude", "gemini": "Gemini"}
_SAFE = re.compile(r"[^0-9A-Za-z가-힣 ._()-]+")
AI_UNKNOWN = "AI"
AI_OLD = "AI(구분 전)"


def ai_app(client_name: str | None) -> str:
    """AI 앱이 등록한 이름을 보기 좋은 이름으로. 모르는 앱이면 등록 이름을 다듬어 그대로, 없으면 'AI'."""
    raw = (client_name or "").strip()
    low = raw.lower()
    for key, label in _APPS:
        if key in low:
            return label
    clean = _SAFE.sub("", raw).strip()[:30]
    return clean or AI_UNKNOWN


def account_ai(name: str) -> str:
    """예전 AI 전용 계정(chatgpt·claude·gemini)이면 그 앱 이름."""
    return _ACCOUNTS.get((name or "").lower(), "")


def actor_of(name: str, via: str = "") -> str | None:
    """에이전트 이름(과 연결한 AI 앱)으로 '누가'. 서버 정리 작업이면 None."""
    if via:
        return via
    if name in SYSTEM_ACTORS:
        return None
    if name.endswith("-ai"):
        return AI_UNKNOWN
    return account_ai(name) or name


def is_ai(label: str, humans: set[str] | None = None) -> bool:
    """'누가' 값이 AI인가. humans(사람 계정 이름들)를 주면 그 밖은 AI로 본다."""
    if label in (AI_UNKNOWN, AI_OLD) or label.endswith("-ai"):
        return True
    if humans is not None:
        return label not in humans
    return any(label == lab for _, lab in _APPS)


_FM = re.compile(r"\A---\r?\n(.*?)(\r?\n)---(\r?\n|\Z)", re.DOTALL)


def _line(key: str, value: str) -> str:
    return yaml.safe_dump({key: value}, allow_unicode=True, default_flow_style=False, width=10_000).strip()


def stamp(text: str, updated_by: str, *, created_by: str | None = None) -> str:
    """프론트매터에 updated_by(와 처음 만들 때 created_by)를 넣는다. 다른 줄과 본문 서식은 그대로 둔다.
    프론트매터가 없으면 손대지 않는다."""
    m = _FM.match(text)
    if not m:
        return text
    fm, nl = m.group(1), m.group(2)
    for key, value in (("created_by", created_by), ("updated_by", updated_by)):
        if not value:
            continue
        line = _line(key, value)
        pat = re.compile(rf"^{key}:.*$", re.MULTILINE)
        if pat.search(fm):
            if key == "created_by":
                continue  # 만든이는 처음 값을 지킨다
            fm = pat.sub(lambda _m, v=line: v, fm, count=1)
            continue
        anchor = None
        for after in (("created_by", "author") if key == "updated_by" else ("author",)) + ("updated", "created"):
            anchor = re.search(rf"^{after}:.*$", fm, re.MULTILINE)
            if anchor:
                break
        if anchor:
            fm = fm[: anchor.end()] + nl + line + fm[anchor.end():]
        else:
            fm = (fm + nl if fm.strip() else "") + line
    return text[: m.start(1)] + fm + text[m.end(1):]


# git 커밋 제목 → 무엇을 했는지
_WHAT = (
    ("create_task", "일정 만듦"), ("create_note", "만듦"), ("create_area", "만듦"), ("영역 만들기", "만듦"),
    ("회의록 할 일 → 일정", "만듦(회의록 할 일)"), ("수집:", "수집"), ("이관:", "옮겨 옴"),
    ("웹 편집", "본문 고침(웹)"), ("append_section", "내용 덧붙임"), ("edit_draft", "초안 다시 씀"), ("set_properties", "속성 바꿈"),
    ("set_categories", "구분 바꿈"), ("update_task 경과", "경과 추가"), ("update_task", "일정 바꿈"), ("수정 제안 반영", "수정 제안 반영"),
    ("승인 취소", "검증 취소"), ("승인:", "검증"), ("검토 의견", "검토 의견"), ("복원", "되살림"), ("되돌리기", "예전 내용으로 되돌림"),
    ("AI 보정 되돌림", "AI 보정 되돌림"), ("AI 보정", "AI 보정"),
    ("지우기", "지움"), ("휴지통", "지움"), ("AI 재검토", "AI 재검토"), ("수집함 다시 정리", "다시 정리 요청"),
    ("수집함 처리됨", "정리됨으로 바꿈"), ("수집함 병합됨", "병합됨으로 바꿈"), ("수집함 승인 대기", "수정 제안 승인 대기"), ("수집함 정리 전", "정리 전으로 되돌림"),
    ("출처 덧붙임", "출처 덧붙임"), ("노트 잇기:", "관련 노트 이음"),
)


def what_of(subject: str) -> str:
    for key, label in _WHAT:
        if subject.startswith(key):
            return label
    head = subject.split(":", 1)[0].strip()
    return head[:30] or "고침"
