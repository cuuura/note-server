"""검색어 풀기: 조사를 떼고, 같은 뜻의 말을 묶고, 찾는 데 쓸모없는 말을 뺀다.

검색어 한 낱말이 Term 하나가 되고, Term에는 대신 맞아도 되는 말(Alt)이 들어 있다.
친 글자 그대로 맞은 노트가 앞에 오도록 Alt마다 무게를 달리한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 같은 뜻으로 쓰는 말. 특정 고객·제품의 별명은 여기 넣지 않는다(그 노트의 aliases가 같은 일을 한다).
SYNONYMS: tuple[tuple[str, ...], ...] = (
    ("비밀번호", "패스워드", "비번", "password"),
    ("인증번호", "otp", "totp"),
    ("2차 인증", "2단계 인증", "이중 인증", "다중 인증", "2fa", "mfa"),
    ("로그인", "로그온", "login"),
    ("오류", "에러", "error"),
    ("재시작", "재기동", "재부팅", "리부팅", "restart"),
    ("배포", "디플로이", "deploy"),
    ("설정", "세팅"),
    ("백업", "backup"),
    ("이관", "마이그레이션", "migration"),
    ("데이터베이스", "db", "database"),
    ("방화벽", "firewall"),
    ("이메일", "메일", "email"),
    ("회의", "미팅"),
    ("통화", "전화"),
    ("일정", "스케줄"),
    ("차트", "그래프"),
    ("권한", "퍼미션"),
    ("시노님", "synonym"),
    ("도커", "docker"),
    ("컴포즈", "compose"),
    ("깃허브", "github"),
    ("오라클", "oracle"),
    ("젠킨스", "jenkins"),
    ("엑셀", "excel"),
)
# 이것만 치지 않은 한 찾는 데 쓰지 않는 말
FILLER = frozenset(
    "안 못 때 것 거 게 수 좀 왜 어떻게 관련 관련된 대한 그 이 저 및 "
    "할 한 하는 된 될 됨 됐던 되는 되나요 돼 돼요 안됨 안돼 안돼요 안되는 안될 않는 않음 않아요 있는 없는".split())

STEM, SAME = 0.9, 0.8  # 친 그대로 맞은 것을 1로 볼 때 조사를 뗀 말, 같은 뜻의 말의 무게

_EDGE = "\"'“”‘’()?!.,:;…"
_JOSA = ("으로는", "에서는", "에게서", "이라는", "으로", "에서", "에게", "까지", "부터", "하고", "이나", "이랑", "라는",
         "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과", "도", "만")
_VERB = ("했던", "하는", "하기", "되는", "됐던", "하다", "한", "할", "된", "될")
_TAIL = re.compile(rf"^(.+?[가-힣A-Za-z0-9])(?:{'|'.join(sorted(_JOSA + _VERB, key=len, reverse=True))})$")
_ASCII = re.compile(r"[A-Za-z0-9]")


@dataclass(frozen=True)
class Alt:
    text: str  # 소문자
    weight: float = 1.0
    whole: bool = False  # 영문 낱말 전체로만 맞는다(db가 jdbc에 맞지 않게)

    def count(self, low: str) -> int:
        if not self.whole:
            return low.count(self.text)
        return len(re.findall(rf"(?<![a-z0-9]){re.escape(self.text)}(?![a-z0-9])", low))


@dataclass(frozen=True)
class Term:
    alts: tuple[Alt, ...]

    def score(self, low: str, cap: int = 1) -> float:
        """low(소문자 글)에 맞은 정도. 안 맞으면 0. cap번까지 나온 횟수를 친다."""
        return max((a.weight * min(a.count(low), cap) for a in self.alts), default=0.0)


def _stem(word: str) -> str | None:
    m = _TAIL.match(word)
    return m.group(1) if m and len(m.group(1)) >= 2 else None


def _term(word: str, names: dict[str, set[str]]) -> Term:
    """names: 소문자 이름 -> 같은 것을 가리키는 다른 이름들(제품·사람·고객사 노트의 제목과 별칭)."""
    forms = [word]
    known = word in names or any(word in g for g in SYNONYMS)
    if not known and (s := _stem(word)):  # 이름의 끝 글자(김하은)는 조사가 아니다
        forms.append(s)
    alts = {word: Alt(word)}
    for f in forms[1:]:
        alts[f] = Alt(f, STEM)
    for f in forms:
        for same in (*(x for g in SYNONYMS if f in g for x in g), *sorted(names.get(f, ()))):
            if same not in alts:
                alts[same] = Alt(same, SAME, whole=bool(_ASCII.match(same[0]) and _ASCII.match(same[-1]) and same.isascii()))
    return Term(tuple(alts.values()))


def parse(query: str, names: dict[str, set[str]] | None = None) -> list[Term]:
    names = names or {}
    low = " ".join(query.lower().split())
    words: list[str] = []
    for phrase in (w for g in SYNONYMS for w in g if " " in w):  # 띄어 쓴 말('2차 인증')은 한 낱말로 본다
        if re.search(rf"(?<!\S){re.escape(phrase)}", low):
            low = low.replace(phrase, " ", 1)
            words.append(phrase)
    words += [w.strip(_EDGE) or w for w in low.split()]
    # 띄어 쓴 말 뒤에 남은 조사('2차 인증이')는 버린다
    rest = [w for w in dict.fromkeys(words) if w not in FILLER and not (len(words) > 1 and w in _JOSA)]
    return [_term(w, names) for w in rest or dict.fromkeys(words)]


def hit_words(terms: list[Term]) -> list[str]:
    """화면에서 칠할 말."""
    return list(dict.fromkeys(a.text for t in terms for a in t.alts))
