"""요청·장애 노트의 '경과': 한 줄의 모양, 읽기, 기한 변경 문장.

한 줄은 '- 12월 23일: 무엇을 했다. (작성: Claude, 자료: #88)' 꼴이고 최근 것이 위로 온다. 끝의 괄호는 서버가 붙인다.
자료는 링크가 아니라 번호로 적는다. 출처(source)에 이미 링크가 있고, 번호는 이름을 바꾸거나 옮겨도 그대로다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from .schedule import parse_when

SECTION = "경과"

_ITEM = re.compile(r"^[-*] +(.*)$")
_DATE = re.compile(r"^(\d{4}-\d\d-\d\d|(?:\d{4}년 )?\d{1,2}월 \d{1,2}일)\s*[:：]\s*")
_SIGN = re.compile(r"\s*\(작성: ([^(),\n]{1,60})(?:, 자료: (#\d+(?:, #\d+)*))?\)\s*$")
_DUE = re.compile(r"^(?:기한|날짜)(?:을|를|\().*(?:미뤘다|당겼다|정했다|바꿨다|없앴다)\.$")


@dataclass(frozen=True)
class Entry:
    when: str  # 적힌 그대로의 날짜. 없으면 빈 글
    text: str
    who: str = ""
    sources: tuple[int, ...] = ()

    @property
    def is_due(self) -> bool:
        """서버가 적은 기한 변경 문장인지. '마지막 경과'로는 보여 주지 않는다."""
        return bool(_DUE.match(self.text))


def sign(text: str, who: str | None, sources: list[int]) -> str:
    who = re.sub(r"[(),\n]", " ", who or "").strip()
    if not who or _SIGN.search(text):
        return text
    refs = f", 자료: {', '.join(f'#{n}' for n in sources)}" if sources else ""
    return f"{text} (작성: {who}{refs})"


def line(day: date, text: str, who: str | None, sources: list[int] = ()) -> str:
    body = "\n".join("  " + x if i and x.strip() else x for i, x in enumerate(text.strip().splitlines()))
    return f"- {day.month}월 {day.day}일: {sign(body, who, list(sources))}"


def _blocks(content: str) -> list[str] | None:
    """맨 앞 단계의 목록 항목마다 한 덩어리. 목록으로 시작하지 않으면 None."""
    out: list[str] = []
    for x in content.strip().splitlines():
        if _ITEM.match(x):
            out.append(x)
        elif out:
            out[-1] += "\n" + x
        else:
            return None
    return out


def parse(content: str) -> list[Entry] | None:
    """경과 섹션 내용을 항목으로. 사람이 목록이 아닌 글로 쓴 것이면 None(그대로 보여 준다)."""
    blocks = _blocks(content)
    if blocks is None:
        return None
    out = []
    for b in blocks:
        first, *rest = b.splitlines()
        text = "\n".join([_ITEM.match(first).group(1), *(x.removeprefix("  ") for x in rest)]).strip()
        s = _SIGN.search(text)
        if s:
            text = text[: s.start()]
        d = _DATE.match(text)
        out.append(Entry(d.group(1) if d else "", text[d.end():].strip() if d else text, s.group(1).strip() if s else "",
                         tuple(int(n) for n in re.findall(r"#(\d+)", s.group(2) or "")) if s else ()))
    return out


def sign_all(content: str, who: str | None, sources: list[int]) -> str:
    """새 노트에 함께 적어 온 경과에도 작성자와 자료를 붙인다."""
    blocks = _blocks(content)
    return content if blocks is None else "\n".join(sign(b.rstrip(), who, sources) for b in blocks)


def last(entries: list[Entry] | None) -> Entry | None:
    return next((e for e in entries or [] if not e.is_due), None)


def _day_time(v: Any) -> tuple[date, str] | None:
    if v in (None, ""):
        return None
    try:
        w = parse_when(v)
    except ValueError:
        return None
    if isinstance(w, str):
        return date.fromisoformat(w[:10]), w[11:16]
    return w, ""


def _say(v: tuple[date, str], year: bool) -> str:
    d, t = v
    out = (f"{d.year}년 " if year else "") + f"{d.month}월 {d.day}일"
    if t:
        h, m = t.split(":")
        out += f" {int(h)}시" + (f" {int(m)}분" if int(m) else "")
    return out


def _to(text: str) -> str:
    return text + ("으로" if text.endswith("분") else "로")


def due_sentence(old: Any, new: Any, name: str = "기한") -> str:
    """기한(없으면 날짜)이 바뀐 것을 한 문장으로. 바뀌지 않았으면 빈 글."""
    a, b = _day_time(old), _day_time(new)
    if a == b:
        return ""
    josa = "를" if name == "날짜" else "을"
    if a is None:
        return f"{name}{josa} {_to(_say(b, False))} 정했다."
    if b is None:
        return f"{name}({_say(a, False)}){josa} 없앴다."
    year = a[0].year != b[0].year
    return f"{name}{josa} {_say(a, year)}에서 {_to(_say(b, year))} {'미뤘다' if b > a else '당겼다'}."
