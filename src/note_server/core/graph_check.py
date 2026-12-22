"""그래프 점검: 고립 노트·약한 연결·허브 후보와, 이어 볼 만한 노트 제안.

- 고립: 어디로도 이어지지 않은 노트(없는 노트·출처 링크도 연결로 친다. 볼트 점검의 '고아 노트'와 같은 기준).
- 약한 연결: 허브·고객사·프로젝트 같은 분류 노트에만 이어지고 다른 내용 노트와는 이어지지 않은 노트.
  분류는 필수 속성이라 고립 노트는 드물고, 실제로 손볼 것은 대부분 여기에 있다.
- 허브 후보: 분류 노트가 아닌데 여러 내용 노트와 이어진 노트.
- 제안: 본문에 상대 이름이 나오거나, 드문 말이 많이 겹치는 노트. 링크는 걸지 않고 보여 주기만 한다.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from .schema import AREAS, CONCEPTS, CUSTOMERS, HUBS, INBOX, LOGS, META, NOTES, PRIVATE, PROJECTS, SCHEDULE

CLASSIFY = frozenset({HUBS, CUSTOMERS, PROJECTS})  # 분류 노트(영역은 그래프에서 잇지 않으므로 아예 뺀다)
SUBJECT = frozenset({NOTES, CONCEPTS})  # 약한 연결·허브 후보를 따질 내용 노트
CONTENT = SUBJECT | {LOGS, SCHEDULE}  # 이어져 있으면 '내용끼리 연결'로 치는 노트
SKIP = frozenset({INBOX, META, PRIVATE, AREAS})

HUB_MIN = 3  # 허브 후보: 내용 노트 이만큼과 이어짐
MAX_ITEMS = 50
MAX_SUGGEST = 3
MIN_SCORE = 0.12
_MAX_BODY = 20000

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_+#.-]*[A-Za-z0-9+#]|[가-힣]{2,}")
_NOISE = re.compile(r"```.*?```|https?://\S+|<[A-Z가-힣][^<>\n]{0,30}-\d+>", re.S)
_WIKI = re.compile(r"!?\[\[[^\]\n]*\]\]")  # 이미 링크된 이름은 말뭉치에서 뺀다
_JOSA = re.compile(r"(?:으로|에서|에게|까지|부터|하고|이나|은|는|이|가|을|를|의|에|로|와|과|도|만)$")


def _folder(path: str) -> str:
    return path.split("/", 1)[0]


def _words(text: str) -> list[str]:
    out = []
    for w in _WORD.findall(_WIKI.sub(" ", _NOISE.sub(" ", text[:_MAX_BODY]))):
        w = w.lower()
        if "가" <= w[0] <= "힣" and len(w) > 2:
            w = _JOSA.sub("", w)
        if len(w) >= 2:
            out.append(w)
    return out


def _mentions(name: str, text: str) -> bool:
    """text에 name이 나오는가. 영문은 다른 단어의 일부면 치지 않는다(sql ⊂ mysql)."""
    if len(name) < 2 or name not in text:
        return False
    pat = re.escape(name)
    if name[0].isascii() and name[0].isalnum():
        pat = r"(?<![A-Za-z0-9])" + pat
    if name[-1].isascii() and name[-1].isalnum():
        pat += r"(?![A-Za-z0-9])"
    return re.search(pat, text) is not None


def suggest(texts: dict[str, dict[str, Any]], subjects: list[str], linked: dict[str, set[str]]) -> dict[str, list[dict]]:
    """subjects마다 이어 볼 만한 노트 {path, why}를 많아야 MAX_SUGGEST개. texts는 내용 노트만 준다."""
    if not subjects:
        return {}
    bags = {p: Counter(_words(f"{t['title']} {t['title']} {t['body']}")) for p, t in texts.items()}
    df = Counter(w for b in bags.values() for w in b)
    n = len(bags)
    vecs: dict[str, dict[str, float]] = {}
    for p, b in bags.items():
        # 한 노트에만 있거나 절반 넘게 나오는 말은 겹침을 따지는 데 쓸모없다
        v = {w: (1 + math.log(c)) * math.log(n / df[w]) for w, c in b.items() if 1 < df[w] <= max(2, n / 2) and df[w] < n}
        # 길이는 전체 말로 잰다. 그러지 않으면 겹치는 말이 하나뿐인 노트가 1.0이 된다
        full = math.sqrt(sum(((1 + math.log(c)) * math.log((n + 1) / df[w])) ** 2 for w, c in b.items())) or 1.0
        vecs[p] = {w: x / full for w, x in v.items()}
    low = {p: _WIKI.sub(" ", t["body"][:_MAX_BODY]).lower() for p, t in texts.items()}
    names = {p: [x.lower() for x in (t["title"], *t["aliases"]) if x] for p, t in texts.items()}
    out: dict[str, list[dict]] = {}
    for s in subjects:
        if s not in texts:
            continue
        cand = []
        for p in texts:
            if p == s or p in linked.get(s, ()):
                continue
            a, b = vecs[s], vecs[p]
            common = [(w, a[w] * b[w]) for w in a if w in b]
            score = sum(x for _, x in common)
            if any(_mentions(x, low[s]) for x in names[p]):
                cand.append((score + 1, p, "이 노트 본문에 이름이 나와요"))
            elif any(_mentions(x, low[p]) for x in names[s]):
                cand.append((score + 1, p, "저쪽 본문에 이 노트 이름이 나와요"))
            elif score >= MIN_SCORE and len(common) >= 2:
                top = [w for w, _ in sorted(common, key=lambda c: (-c[1], c[0]))[:3]]
                cand.append((score, p, "겹치는 말: " + ", ".join(top)))
        cand.sort(key=lambda c: (-c[0], c[1]))
        if cand:
            out[s] = [{"path": p, "why": why} for _, p, why in cand[:MAX_SUGGEST]]
    return out


def check(rows: dict[str, dict], adj: dict[str, set[str]], src: dict[str, set[str]],
          texts: dict[str, dict[str, Any]], hidden: set[str] = frozenset()) -> dict[str, list[dict]]:
    """rows: 노트 경로 -> 정보(없는 노트·비밀 노트는 넣지 않는다). adj·src: 본문·속성 링크와 출처 링크(양방향)."""
    live = [p for p in sorted(rows) if _folder(p) not in SKIP and p not in hidden]

    def content(p: str) -> int:
        return sum(1 for q in adj.get(p, ()) if q in rows and _folder(q) in CONTENT and q not in hidden)

    isolated = [p for p in live if _folder(p) != HUBS and not adj.get(p) and not src.get(p)]
    alone = set(isolated)
    weak = [p for p in live if _folder(p) in SUBJECT and p not in alone and not content(p)]
    ranked = sorted(((content(p), p) for p in live if _folder(p) in SUBJECT), key=lambda x: (-x[0], x[1]))
    subjects = (isolated + weak)[:MAX_ITEMS]
    sug = suggest({p: t for p, t in texts.items() if p in rows and p not in hidden and (_folder(p) in SUBJECT or p in alone)},
                  subjects, adj)
    empty = [(content(p), p) for p in live if _folder(p) == HUBS]
    return {
        "isolated": [{"path": p, "sug": sug.get(p, [])} for p in isolated],
        "weak": [{"path": p, "sug": sug.get(p, [])} for p in weak],
        "hubs": [{"path": p, "n": c} for c, p in ranked if c >= HUB_MIN][:10],
        "nohub": [{"path": p, "n": c} for c, p in sorted(empty, key=lambda x: (-x[0], x[1])) if not rows[p].get("m")],
    }
