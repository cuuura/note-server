"""노트 번호: 공간(볼트)마다 하나뿐인 일련번호.

AI에게 "#12 노트에 덧붙여 줘"처럼 제목 대신 번호로 말할 수 있게 한다. 번호는 프론트매터의 `number`에 두고,
일정(task)의 업무 번호와 같은 카운터를 쓴다(지운 번호는 다시 쓰지 않는다).

번호를 넣을 때는 노트를 다시 직렬화하지 않고 프론트매터에 한 줄만 끼운다. 사람이 쓴 노트의 서식을 지키기 위해서다.
"""

from __future__ import annotations

import hashlib
import re

from .schema import META, PRIVATE

# 번호를 붙이지 않는 폴더: 서버가 만드는 관리 노트, 본문을 열지 않는 비밀 노트
UNNUMBERED = {META, PRIVATE}

_FM = re.compile(r"\A---\r?\n(.*?)(\r?\n)---(\r?\n|\Z)", re.DOTALL)
_NUM_LINE = re.compile(r"^number:[ \t]*['\"]?(\d+)['\"]?[ \t]*$", re.MULTILINE)
_TYPE_LINE = re.compile(r"^type:.*$", re.MULTILINE)
# "#12", "12", "12번", "No.12", "노트 12번" 같은 말을 번호로 읽는다
_REF = re.compile(r"^\s*(?:노트\s*)?(?:#|no\.?\s*|번호\s*)?(\d{1,7})\s*(?:번)?\s*(?:노트)?\s*$", re.IGNORECASE)


def numbered(rel: str) -> bool:
    """이 경로의 파일에 번호를 붙이는가."""
    return rel.endswith(".md") and rel.split("/", 1)[0] not in UNNUMBERED and not rel.startswith(".")


def number_ref(ref: str) -> int | None:
    """번호를 가리키는 말이면 그 번호."""
    m = _REF.match(ref or "")
    return int(m.group(1)) if m and int(m.group(1)) > 0 else None


def read_number(text: str) -> int | None:
    m = _FM.match(text)
    if not m:
        return None
    n = _NUM_LINE.search(m.group(1))
    return int(n.group(1)) if n else None


def with_number(text: str, n: int) -> str:
    """프론트매터의 number를 n으로 한다. 이미 있으면 값만 바꾸고, 없으면 type 줄 뒤(없으면 맨 앞)에 끼운다.
    프론트매터가 없으면 새로 만든다."""
    m = _FM.match(text)
    if not m:
        return f"---\nnumber: {n}\n---\n\n{text.lstrip(chr(10))}"
    fm, nl = m.group(1), m.group(2)
    if _NUM_LINE.search(fm):
        new_fm = _NUM_LINE.sub(f"number: {n}", fm, count=1)
    else:
        t = _TYPE_LINE.search(fm)
        if t:
            new_fm = fm[: t.end()] + f"{nl}number: {n}" + fm[t.end():]
        elif fm.strip():
            new_fm = f"number: {n}{nl}{fm}"
        else:
            new_fm = f"number: {n}"
    return text[: m.start(1)] + new_fm + text[m.end(1):]


def without_number(text: str) -> str:
    """with_number의 반대: 프론트매터의 number 줄만 뺀다(나머지 서식은 그대로)."""
    m = _FM.match(text)
    if not m:
        return text
    fm, nl = m.group(1), m.group(2)
    kept = [ln for ln in fm.split(nl) if not _NUM_LINE.fullmatch(ln.rstrip("\r"))]
    return text[: m.start(1)] + nl.join(kept) + text[m.end(1):]


# --- 웹 주소용 노트 열쇠 ---
# 주소에 제목(파일 이름)이 드러나지 않게 노트를 번호로 가리킨다(/notes/n/12). 번호가 없는 노트(관리 노트, 번호가
# 겹친 사본)와 비밀 노트는 경로(제목)에서 만든 짧은 열쇠를 쓴다. 열쇠는 제목을 이미 아는 사람만 맞혀 볼 수 있다.
_KEY = re.compile(r"^k[0-9a-f]{12}$")


def title_key(name: str) -> str:
    """경로·제목에서 만든 짧은 열쇠(k + 12자리 16진수)."""
    return "k" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]


def is_key(ref: str) -> bool:
    return bool(_KEY.match(ref or ""))
