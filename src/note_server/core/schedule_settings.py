"""공간(회원)별 일정 설정: 거주 국가(공휴일), 업무 구분 목록(이름·색), 업무 번호 카운터,
프로젝트 칸을 고객사별로 묶어 보일지.

볼트 안 `.note-server/schedule.json`에 둔다(노트가 아니라 색인·동기화 대상이 아니다).
공휴일은 `holidays` 라이브러리(대체공휴일·선거일 포함)로 계산한다.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from .colors import suggest as suggest_color

MAX_CATEGORIES = 30
# 구분은 일의 성격이다. 개인/업무·소속은 영역(core.areas)으로 나눈다.
DEFAULT_CATEGORIES = [
    {"name": "회의", "color": "#6f8fb8"},
    {"name": "작업", "color": "#2f5d50"},
    {"name": "마감", "color": "#c9a56a"},
]
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_BAD_NAME = re.compile(r'[\[\]|#^\\/:*?"<>,]')

# 선택 목록에 한국어 이름으로 보일 나라. 나머지는 코드로 고를 수 있다.
COUNTRIES_KO = {
    "KR": "대한민국", "US": "미국", "JP": "일본", "CN": "중국", "TW": "대만", "HK": "홍콩", "SG": "싱가포르",
    "VN": "베트남", "TH": "태국", "PH": "필리핀", "ID": "인도네시아", "MY": "말레이시아", "IN": "인도",
    "AU": "호주", "NZ": "뉴질랜드", "CA": "캐나다", "MX": "멕시코", "BR": "브라질", "GB": "영국", "IE": "아일랜드",
    "DE": "독일", "FR": "프랑스", "IT": "이탈리아", "ES": "스페인", "NL": "네덜란드", "BE": "벨기에",
    "CH": "스위스", "AT": "오스트리아", "SE": "스웨덴", "NO": "노르웨이", "DK": "덴마크", "FI": "핀란드",
    "PL": "폴란드", "CZ": "체코", "RU": "러시아", "TR": "튀르키예", "AE": "아랍에미리트", "SA": "사우디아라비아",
    "IL": "이스라엘", "EG": "이집트", "ZA": "남아프리카공화국", "KZ": "카자흐스탄", "UZ": "우즈베키스탄",
    "MN": "몽골",
}


def supported_countries() -> list[tuple[str, str]]:
    """(코드, 표시 이름). 한국어 이름이 있는 나라를 앞에, 나머지는 코드 순."""
    import holidays

    codes = sorted(c for c in holidays.list_supported_countries() if len(c) == 2)
    known = [(c, COUNTRIES_KO[c]) for c in COUNTRIES_KO if c in codes]
    rest = [(c, c) for c in codes if c not in COUNTRIES_KO]
    return known + rest


def country_name(code: str) -> str:
    return COUNTRIES_KO.get(code, code)


@lru_cache(maxsize=64)
def _year_holidays(country: str, year: int) -> tuple[tuple[date, str], ...]:
    import holidays

    try:
        probe = holidays.country_holidays(country)
        lang = "ko" if "ko" in (probe.supported_languages or ()) else None
        h = holidays.country_holidays(country, years=year, language=lang)
    except (NotImplementedError, KeyError, AttributeError):
        return ()
    return tuple(sorted((d, str(n)) for d, n in h.items()))


def holidays_between(country: str, lo: date, hi: date) -> list[dict[str, str]]:
    """[{date, name}] (lo~hi, 양 끝 포함). 나라를 모르면 빈 목록."""
    if not country:
        return []
    out = []
    for y in range(lo.year, hi.year + 1):
        for d, n in _year_holidays(country, y):
            if lo <= d <= hi:
                out.append({"date": d.isoformat(), "name": n})
    return out


def holiday_map(country: str, lo: date, hi: date) -> dict[date, str]:
    return {date.fromisoformat(h["date"]): h["name"] for h in holidays_between(country, lo, hi)}


class ScheduleSettings:
    def __init__(self, root: Path):
        self.path = Path(root) / ".note-server" / "schedule.json"

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data.setdefault("country", "KR")
        if not isinstance(data.get("categories"), list):
            data["categories"] = [dict(c) for c in DEFAULT_CATEGORIES]
        data.setdefault("next_no", 1)
        return data

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    # --- 나라 ---
    @property
    def country(self) -> str:
        return str(self.load().get("country") or "")

    def set_country(self, code: str) -> str:
        code = (code or "").strip().upper()
        if code and code not in dict(supported_countries()):
            raise ValueError(f"공휴일을 지원하지 않는 나라 코드입니다: {code}")
        d = self.load()
        d["country"] = code
        self.save(d)
        return code

    # --- 일정 폼: 프로젝트 칸을 고객사별로 묶어 보기(기본 꺼짐) ---
    @property
    def project_by_customer(self) -> bool:
        return bool(self.load().get("project_by_customer"))

    def set_project_by_customer(self, on: bool) -> bool:
        d = self.load()
        d["project_by_customer"] = bool(on)
        self.save(d)
        return bool(on)

    # --- 업무 구분 ---
    def categories(self) -> list[dict[str, str]]:
        return [c for c in self.load()["categories"] if isinstance(c, dict) and c.get("name")]

    def color_of(self, name: str) -> str:
        return next((c.get("color") or "" for c in self.categories() if c["name"] == name), "")

    def set_categories(self, items: list[dict[str, str]]) -> list[dict[str, str]]:
        """구분 목록을 통째로 바꾼다. 이름 중복·형식을 검사한다. 색이 빈 구분은 추천 색을 넣는다."""
        out, seen = [], set()
        for it in items:
            name = str(it.get("name") or "").strip()
            color = str(it.get("color") or "").strip()
            if not name:
                continue
            if len(name) > 30 or _BAD_NAME.search(name):
                raise ValueError(f"구분 이름은 30자 이내, 기호([ ] | # ^ / : , 등) 없이: {name}")
            if color and not _COLOR.match(color):
                raise ValueError(f"색은 #RRGGBB 형식입니다: {color}")
            if name.lower() in seen:
                raise ValueError(f"같은 구분이 두 번 있습니다: {name}")
            seen.add(name.lower())
            out.append({"name": name, "color": color})
        if len(out) > MAX_CATEGORIES:
            raise ValueError(f"구분은 {MAX_CATEGORIES}개까지입니다.")
        # 색을 비운 구분은 이름에 맞춘 추천 색(두 테마 모두에서 보이고, 다른 구분 색과 겹치지 않게).
        # 여러 개가 비었으면 목록 순서대로 앞에서 정한 색도 피한다.
        for c in out:
            if not c["color"]:
                c["color"] = suggest_color(c["name"], [x["color"] for x in out if x["color"]], "both")
        d = self.load()
        d["categories"] = out
        self.save(d)
        return out

    # --- 업무 번호 ---
    def take_number(self, floor: int = 1) -> int:
        """새 노트 번호(일정의 업무 번호와 같은 카운터). 지운 번호는 다시 쓰지 않는다. floor보다 작게 주지 않는다.
        볼트 쓰기 잠금 안에서 부른다."""
        d = self.load()
        n = max(int(d.get("next_no") or 1), floor)
        d["next_no"] = n + 1
        self.save(d)
        return n
