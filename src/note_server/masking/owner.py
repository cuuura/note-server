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


_SECRET_LINK = re.compile(r"\[\[[^\[\]|\n]+\\?\|(?=🔒|<[A-Z]+-\d+>)|^- \[\[[^\[\]\n]+\]\](?=: <)", re.M)
_HEADING = re.compile(r"^(#{1,6})\s+(.+)$", re.M)


class Placer:
    """같은 값이 여러 비밀 노트에 있을 때 글의 그 자리가 어느 노트의 값인지 정한다.

    가까운 말부터 본다: 같은 줄 → 그 자리를 감싼 제목 → 노트의 고객사·프로젝트·제목(hint) → 글 전체.
    이미 붙은 비밀 노트 링크의 이름은 근거로 쓰지 않는다(잘못 이어진 링크가 스스로를 뒷받침하지 않게)."""

    def __init__(self, owners: Owners, text: str, hint: str, notes: list[str]):
        self._text = _SECRET_LINK.sub(lambda m: " " * len(m.group(0)), text)  # 자리는 그대로 둔다
        leads = " ".join(f"{m.group(1)}대학교" for n in notes if (m := _LEAD_UNIV.match(n)))
        self._rx = owners._patterns(self._text, hint, *notes, leads)
        self._mine = {n: set(self._names(n)) for n in notes}
        self._hint = self._names(hint)
        self._all: list[str] | None = None
        self._heads = [(m.start(), len(m.group(1)), self._names(m.group(2))) for m in _HEADING.finditer(self._text)]

    def _spans(self, text: str) -> list[tuple[int, int, str]]:
        out: list[tuple[int, int, str]] = []
        for key, rx in self._rx:
            for m in rx.finditer(text):
                if not any(a < m.end() and m.start() < b for a, b, _ in out):
                    out.append((m.start(), m.end(), key))
        return sorted(out)

    def _names(self, text: str) -> list[str]:
        return list(dict.fromkeys(k for _, _, k in self._spans(text)))

    def _scopes(self, pos: int):
        a = self._text.rfind("\n", 0, pos) + 1
        b = self._text.find("\n", pos)
        yield self._names(self._text[a:b if b >= 0 else len(self._text)])
        level = 7
        for start, depth, names in reversed(self._heads):
            if start < pos and depth < level:
                yield names
                level = depth
        yield self._hint
        if self._all is None:
            self._all = self._names(self._text)
        yield self._all

    def place(self, homes: list[str], pos: int) -> tuple[str, str]:
        """(비밀 노트, 새 고객사). 노트를 정했으면 앞, 어느 노트도 아닌 다른 고객사의 값이면 뒤만. 모르면 둘 다 빈 글."""
        for names in self._scopes(pos):
            if not names:
                continue
            fit = [h for h in homes if self._mine[h] and self._mine[h] <= set(names)]
            if fit:
                return (fit[0], "") if len({frozenset(self._mine[h]) for h in fit}) == 1 else ("", "")
            common = [h for h in homes if not self._mine[h]]
            if common:  # 고객사 이름이 없는 비밀 노트는 어디서나 쓴다
                return common[0], ""
            return "", names[0] if len(names) == 1 else ""
        return (homes[0], "") if len({frozenset(self._mine[h]) for h in homes}) == 1 else ("", "")

    def rename(self, note: str, owner: str) -> str:
        """비밀 노트 이름 속 고객사를 owner로 바꾼 이름."""
        for a, b, _ in reversed(self._spans(note)):
            note = note[:a] + owner + note[b:]
        return note
