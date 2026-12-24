"""비밀값이 어느 고객사 것인지 글에서 확인하기.

로컬 AI가 고른 비밀 노트를 그대로 믿지 않는다. 노트 이름의 고객사가 글에 나오지 않으면 다른 고객사의 값이므로
그 노트에 적지 않는다(교통대 서버 IP가 배재대 비밀 노트로 들어간 일, 2026-12-24).

고객사 이름은 고객사 노트(제목·별칭)에서 온다. 고객사 노트가 없어도 'OO대학교'와 'A사' 꼴은 알아본다.
'국립한국교통대학교'·'한국교통대학교'·'교통대'는 같은 곳으로 본다.
"""

from __future__ import annotations

import re

_GENERIC = {"우리", "저희", "전국", "해당", "여러", "다른", "각각", "모든"}  # "우리대학교"는 고객사 이름이 아니다
_NOT_LETTER_CO = r"(?!용|업|람|이트|항|례|진|고)"  # "A사용", "B사이트"
_UNIV = re.compile(r"(?<![가-힣])([가-힣]{2,}?)대학교")
_LETTER = re.compile(r"(?<![A-Za-z0-9가-힣])([A-Z])사" + _NOT_LETTER_CO)
_SHORT_UNIV = re.compile(r"([가-힣]{2,})대(?:학교)?")
_LEAD_UNIV = re.compile(r"([가-힣]{2,4})대(?=\s)")  # 비밀 노트 이름 맨 앞의 "배재대 "
_PREFIX = re.compile(r"^(?:국립|시립|도립)?(?:한국)?(?=[가-힣]{2})")
_HEAD = r"(?<![가-힣])(?:국립|시립|도립)?(?:한국)?"


def _univ_key(stem: str) -> str:
    return _PREFIX.sub("", stem)


class Owners:
    """known: 고객사 노트의 (제목, 별칭 목록)."""

    def __init__(self, known: list[tuple[str, list[str]]] = ()):
        self.known = list(known)

    def _patterns(self, *texts: str) -> list[tuple[str, re.Pattern]]:
        """(고객사 이름, 패턴). 긴 이름부터."""
        names: list[tuple[str, str]] = []  # (고객사 이름, 정규식)
        univ: dict[str, str] = {}  # 대학 이름 줄기(교통) -> 고객사 이름
        for title, aliases in self.known:
            for name in (title, *aliases):
                name = name.strip()
                m = _SHORT_UNIV.fullmatch(name)
                if m:
                    univ.setdefault(_univ_key(m.group(1)), title)
                elif len(name) >= 2:
                    # 영문은 낱말 경계까지, 한글은 앞 경계만(뒤에는 조사가 붙는다)
                    tail = r"(?![A-Za-z0-9])" if name[-1].isascii() else ""
                    names.append((title, r"(?<![A-Za-z0-9가-힣])" + re.escape(name) + tail))
        for t in texts:
            for m in _UNIV.finditer(t):
                k = _univ_key(m.group(1))
                if k not in _GENERIC:
                    univ.setdefault(k, m.group(0))
            for m in _LETTER.finditer(t):
                names.append((m.group(0), r"(?<![A-Za-z0-9가-힣])" + m.group(0) + _NOT_LETTER_CO))
        names += [(title, _HEAD + re.escape(k) + r"대(?:학교)?") for k, title in univ.items()]
        return [(key, re.compile(rx, re.IGNORECASE)) for key, rx in sorted(names, key=lambda n: -len(n[1]))]

    def spans(self, text: str, *context: str) -> list[tuple[int, int, str]]:
        """text에 나온 고객사 (시작, 끝, 이름). context는 같은 이름을 맞춰 보려고 함께 보는 글."""
        out: list[tuple[int, int, str]] = []
        for key, rx in self._patterns(text, *context):
            for m in rx.finditer(text):
                if not any(a < m.end() and m.start() < b for a, b, _ in out):
                    out.append((m.start(), m.end(), key))
        return sorted(out)

    def names(self, text: str, *context: str) -> list[str]:
        """text에 나온 고객사 이름(나온 순서, 중복 없이)."""
        return list(dict.fromkeys(k for _, _, k in self.spans(text, *context)))

    def check(self, note: str, text: str, ph: str = "") -> str | None:
        """비밀 노트 이름이 이 글의 값에 맞는지. 맞으면 그대로, 고객사가 다르면 이름 속 고객사를 글의 고객사로 바꾼
        이름, 어느 고객사인지 정할 수 없으면 None. ph(예: IP-1)를 주면 그 자리와 같은 줄의 고객사를 먼저 본다."""
        lead = _LEAD_UNIV.match(note)
        hint = f"{lead.group(1)}대학교" if lead else ""
        mine = self.spans(note, text, hint)
        if not mine:
            return note
        found: list[str] = []
        if ph:
            same = "\n".join(ln for ln in text.splitlines() if f"<{ph}>" in ln)
            found = self.names(same, text, note, hint)
        found = found or self.names(text, note, hint)
        if {k for _, _, k in mine} <= set(found):
            return note
        if len(found) != 1:
            return None
        out = note
        for a, b, _ in reversed(mine):
            out = out[:a] + found[0] + out[b:]
        return out
