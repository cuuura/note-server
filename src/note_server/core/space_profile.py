"""공간(회원)별 설정: 민감정보 필터 정책과 노트 작성 요령.

볼트 안 `.note-server/profile.json`에 둔다(노트가 아니라 색인·동기화 대상이 아니다).
창구(관리 화면·MCP)와 수집(intake) 컨테이너가 같은 볼트를 보므로 둘 다 이 파일을 읽는다.
파일이 없으면 지금까지와 같은 동작(업무용 작성 요령, 모든 종류 가리기)이다.

필터
- off_kinds: 끌 수 있는 종류(ip, account, contact, id) 중 이 공간에서 가리지 않을 것.
  contact(전화번호·이메일)는 기본이 '가리지 않음'이라 파일에는 mask_contact로 따로 적는다(없으면 false).
  비밀번호·키·접속 문자열·주민등록번호는 끌 수 없다. 비밀 노트 사전에 이미 있는 값은 종류와 상관없이 계속 가린다.
- allow: 가리지 않을 값(서버 전체 NOTE_MASK_ALLOW에 더해진다).
- ai_extra: 로컬 AI 검사기에 덧붙일 지시(예: "회사 사내 코드 ABC-로 시작하는 값도 계정으로 본다").
- ai_find: 로컬 AI 검사를 할지(끄면 규칙 검출과 비밀 노트 사전만 쓴다).
- logic_judge: 수집물이 핵심 로직인지 AI가 자동 판단할지(끄면 사람이 '핵심 로직'이라고 적거나 고를 때만).

저장 규칙
- ignore: 무시할 저장 규칙(core.checks.IGNORABLE_RULES 중). 어긋나도 저장하고 볼트 점검에도 안 띄운다.

작성 요령
- preset: work(업무용, 기본) 또는 personal(개인·일상용). 서버가 가진 틀이다.
- extra: 이 회원만의 안내. get_guidelines 결과의 규정 끝에 붙는다.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

OPTIONAL_KINDS = ("ip", "account", "contact", "id")  # 공간별로 끌 수 있는 종류
DEFAULT_OFF = frozenset({"contact"})  # 따로 켜지 않으면 가리지 않는 종류
KIND_KO = {"ip": "IP 주소", "account": "계정명·로그인 ID", "contact": "연락처(전화번호·이메일)",
           "id": "식별 번호(사번·학번 등, 주민번호는 늘 가림)"}
PRESETS = {"work": "업무용", "personal": "개인·일상용"}
MAX_ALLOW = 200
MAX_TEXT = 4000


@dataclass(frozen=True)
class FilterPolicy:
    off_kinds: frozenset[str] = DEFAULT_OFF
    allow: frozenset[str] = frozenset()
    ai_extra: str = ""
    logic_judge: bool = True
    ai_find: bool = True


@dataclass(frozen=True)
class GuidePolicy:
    preset: str = "work"
    extra: str = ""


@dataclass(frozen=True)
class Profile:
    filter: FilterPolicy = field(default_factory=FilterPolicy)
    guide: GuidePolicy = field(default_factory=GuidePolicy)
    ignore_rules: frozenset[str] = frozenset()


def _clean_text(s: object) -> str:
    s = str(s or "").replace("\r\n", "\n").strip()
    if len(s) > MAX_TEXT:
        raise ValueError(f"안내 문구는 {MAX_TEXT}자까지입니다.")
    return s


def parse_allow(raw: str) -> list[str]:
    """줄바꿈이나 쉼표로 나눈 값 목록."""
    out: list[str] = []
    for part in str(raw or "").replace(",", "\n").splitlines():
        v = part.strip()
        if v and v not in out:
            out.append(v)
    if len(out) > MAX_ALLOW:
        raise ValueError(f"가리지 않을 값은 {MAX_ALLOW}개까지입니다.")
    return out


class SpaceProfile:
    def __init__(self, root: Path):
        self.path = Path(root) / ".note-server" / "profile.json"

    def _raw(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def load(self) -> Profile:
        d = self._raw()
        f = d.get("filter") if isinstance(d.get("filter"), dict) else {}
        g = d.get("guide") if isinstance(d.get("guide"), dict) else {}
        off = frozenset(k for k in (f.get("off_kinds") or []) if k in OPTIONAL_KINDS and k != "contact")
        if f.get("mask_contact") is not True:
            off |= {"contact"}
        allow = frozenset(str(v) for v in (f.get("allow") or []) if str(v).strip())
        preset = g.get("preset") if g.get("preset") in PRESETS else "work"
        from .checks import IGNORABLE_RULES

        r = d.get("rules") if isinstance(d.get("rules"), dict) else {}
        ignore = frozenset(c for c in (r.get("ignore") or []) if c in IGNORABLE_RULES)
        return Profile(
            FilterPolicy(off, allow, str(f.get("ai_extra") or ""),
                         f.get("logic_judge", True) is not False, f.get("ai_find", True) is not False),
            GuidePolicy(preset, str(g.get("extra") or "")),
            ignore,
        )

    def current(self) -> Profile:
        """저장·점검 때마다 부르므로 파일이 바뀐 때만 다시 읽는다."""
        try:
            m = self.path.stat().st_mtime_ns
        except OSError:
            return Profile()
        cached = getattr(self, "_cached", None)
        if cached and cached[0] == m:
            return cached[1]
        v = self.load()
        self._cached = (m, v)
        return v

    def ignored_rules(self) -> frozenset[str]:
        return self.current().ignore_rules

    def contact_allowed(self) -> bool:
        """전화번호·이메일을 일반 노트에 그대로 적어도 되는 공간인가."""
        return "contact" in self.current().filter.off_kinds

    def set_ignore(self, codes: list[str]) -> frozenset[str]:
        from .checks import IGNORABLE_RULES

        bad = [c for c in codes if c not in IGNORABLE_RULES]
        if bad:
            raise ValueError(f"무시할 수 없는 규칙입니다: {', '.join(bad)}")
        d = self._raw()
        d["rules"] = {"ignore": sorted(set(codes))}
        self._save(d)
        return self.load().ignore_rules

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def set_filter(self, *, off_kinds: list[str], allow: list[str], ai_extra: str, logic_judge: bool,
                   ai_find: bool = True) -> FilterPolicy:
        bad = [k for k in off_kinds if k not in OPTIONAL_KINDS]
        if bad:
            raise ValueError(f"끌 수 없는 종류입니다: {', '.join(bad)}")
        if len(allow) > MAX_ALLOW:
            raise ValueError(f"가리지 않을 값은 {MAX_ALLOW}개까지입니다.")
        d = self._raw()
        d["filter"] = {"off_kinds": sorted(set(off_kinds) - {"contact"}), "mask_contact": "contact" not in off_kinds,
                       "allow": list(allow),
                       "ai_extra": _clean_text(ai_extra), "logic_judge": bool(logic_judge), "ai_find": bool(ai_find)}
        self._save(d)
        return self.load().filter

    def set_guide(self, *, preset: str, extra: str) -> GuidePolicy:
        if preset not in PRESETS:
            raise ValueError(f"없는 작성 요령 틀입니다: {preset}")
        d = self._raw()
        d["guide"] = {"preset": preset, "extra": _clean_text(extra)}
        self._save(d)
        return self.load().guide
