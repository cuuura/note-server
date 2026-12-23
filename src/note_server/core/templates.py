"""노트 틀(템플릿): 무엇을 언제 쓰고, 제목과 항목을 어떻게 채우는지.

틀 하나가 YAML 파일 하나다. 기본 틀은 패키지의 `templates/`에 있고, 볼트의 `.note-server/templates/<이름>.yaml`에
같은 이름이 있으면 그것을 먼저 쓴다. AI에게는 틀 목록(이름·쓸 때·쓰지 않을 때)만 먼저 주고, 고른 틀의 정의와
본보기는 get_guidelines(type)으로 따로 준다.

- kind(종류)는 다섯 가지(메모·기록·할 일·일정·지식·대상)이고 틀이 정한다. AI는 틀만 고른다.
- type은 노트 파일에 적는 종류 값. 요청·장애처럼 일정(task) 위에 얹는 틀은 form 속성에 이름을 남긴다.
- 분량(max)은 새 노트를 AI가 만들 때만 검사한다. 이미 있는 노트에는 적용하지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import Any

import yaml

from .errors import NoteError
from .schema import TYPES

KINDS = ("메모", "기록", "할 일·일정", "지식", "대상")
KNOWLEDGE = "지식"
RECORD = "기록"
BUILTIN_DIR = Path(__file__).resolve().parent.parent / "templates"
VAULT_DIR = ".note-server/templates"
# 틀이 따로 없는 종류(분류·예전 종류)
OTHER_LABELS = {"hub": "허브", "area": "영역", "log": "작업 일지"}


@dataclass(frozen=True)
class TemplateSection:
    name: str
    required: bool = False
    guide: str = ""
    max: int = 0  # 글자 수 상한. 0이면 없음


@dataclass(frozen=True)
class Template:
    key: str
    label: str
    kind: str
    type: str
    form: str = ""
    modes: tuple[str, ...] = ()
    when: str = ""
    not_when: str = ""
    title: str = ""
    title_example: str = ""
    sections: tuple[TemplateSection, ...] = ()
    split: str = ""
    rules: tuple[str, ...] = field(default=())
    example: str = ""

    @property
    def required(self) -> tuple[str, ...]:
        return tuple(s.name for s in self.sections if s.required)

    def brief(self) -> dict[str, Any]:
        return {"type": self.key, "label": self.label, "kind": self.kind, "modes": list(self.modes),
                "when": self.when, "not_when": self.not_when}

    def full(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            **self.brief(), "title": f"{self.title} (예: {self.title_example})" if self.title_example else self.title,
            "sections": [{"name": s.name, "required": s.required, "guide": s.guide, **({"max_chars": s.max} if s.max else {})}
                         for s in self.sections],
        }
        for k in ("split", "example"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        if self.rules:
            out["rules"] = list(self.rules)
        return out


def _text(v: Any) -> str:
    return str(v if v is not None else "").strip()


def parse(key: str, data: Any) -> Template:
    """YAML에서 읽은 값을 틀로. 모양이 틀리면 ValueError."""
    if not isinstance(data, dict):
        raise ValueError("틀 정의가 '이름: 값' 꼴이 아닙니다.")
    typ, kind = _text(data.get("type")), _text(data.get("kind"))
    if kind not in KINDS:
        raise ValueError(f"kind는 {', '.join(KINDS)} 중 하나입니다.")
    if typ not in TYPES:
        raise ValueError(f"알 수 없는 type입니다: {typ}")
    raw = data.get("sections") or []
    if not isinstance(raw, list) or not raw:
        raise ValueError("sections가 하나 이상 있어야 합니다.")
    secs = []
    for s in raw:
        if not isinstance(s, dict) or not _text(s.get("name")):
            raise ValueError("sections의 항목마다 name이 있어야 합니다.")
        n = s.get("max") or 0
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            raise ValueError("max는 0 이상의 정수입니다.")
        secs.append(TemplateSection(_text(s["name"]), s.get("required") is True, _text(s.get("guide")), n))
    if len({s.name for s in secs}) != len(secs):
        raise ValueError("같은 이름의 항목이 여럿입니다.")
    return Template(
        key=key, label=_text(data.get("label")) or key, kind=kind, type=typ, form=_text(data.get("form")),
        modes=tuple(_text(m) for m in data.get("modes") or []), when=_text(data.get("when")),
        not_when=_text(data.get("not_when")), title=_text(data.get("title")), title_example=_text(data.get("title_example")),
        sections=tuple(secs), split=_text(data.get("split")), rules=tuple(_text(r) for r in data.get("rules") or []),
        example=str(data.get("example") or "").strip(),
    )


@cache
def builtin() -> dict[str, Template]:
    out = {p.stem: parse(p.stem, yaml.safe_load(p.read_text(encoding="utf-8"))) for p in BUILTIN_DIR.glob("*.yaml")}
    order = {k: i for i, k in enumerate(KINDS)}
    return dict(sorted(out.items(), key=lambda kv: (order[kv[1].kind], kv[0])))


# 종류 값 → 화면 이름, 다섯 종류
TYPE_LABELS: dict[str, str] = {**{t.type: t.label for t in builtin().values() if not t.form and t.type != "task"},
                               "task": "일정", **OTHER_LABELS}
FORM_LABELS: dict[str, str] = {t.form: t.label for t in builtin().values() if t.form}
TYPE_KIND: dict[str, str] = {**{t.type: t.kind for t in builtin().values()}, "log": RECORD}


def label_of(ntype: str | None, form: str | None = None) -> str:
    return FORM_LABELS.get(form or "") or TYPE_LABELS.get(ntype or "", "")


class TemplateSet:
    """한 볼트가 쓰는 틀: 기본 틀 + 볼트에서 고친 틀."""

    def __init__(self, root: Path):
        self.dir = Path(root) / VAULT_DIR
        self._cached: tuple[tuple, dict[str, Template]] | None = None

    def all(self) -> dict[str, Template]:
        base = builtin()
        files = sorted(p for p in self.dir.glob("*.yaml") if p.stem in base) if self.dir.is_dir() else []
        try:
            sig = tuple((p.name, p.stat().st_mtime_ns) for p in files)
        except OSError:
            return base
        if self._cached and self._cached[0] == sig:
            return self._cached[1]
        out = dict(base)
        for p in files:
            try:
                t = parse(p.stem, yaml.safe_load(p.read_text(encoding="utf-8")))
            except (OSError, ValueError, yaml.YAMLError):
                continue  # 잘못 고친 파일은 기본 틀로
            # 종류와 저장 자리는 기본 틀 그대로. 설명·항목만 바꿀 수 있다
            b = base[p.stem]
            out[p.stem] = replace(t, kind=b.kind, type=b.type, form=b.form)
        self._cached = (sig, out)
        return out

    def find(self, name: str | None) -> Template | None:
        """틀 이름(영문 key)이나 화면 이름(예: 대화)으로 찾는다."""
        n = _text(name)
        ts = self.all()
        return ts.get(n) or next((t for t in ts.values() if t.label == n), None)


def check_new(t: Template, props: dict[str, Any], sections: dict[str, str]) -> list[NoteError]:
    """AI가 새로 만드는 노트를 틀에 맞춰 본다: 한 줄 요약, 필수 항목, 분량."""
    errs = []
    if t.type != "task" and not _text(props.get("summary")):
        errs.append(NoteError("missing_property", "summary(한 줄 요약)가 필요합니다.",
                              fix="목록과 검색 결과에 보일 한 문장을 쓰세요.", details={"property": "summary"}))
    for s in t.sections:
        body = _text(sections.get(s.name))
        # 종류의 필수 섹션은 저장 검사(check_note)가 본다. 여기서는 틀에서만 필수인 것을 본다
        if s.required and not body and s.name not in TYPES[t.type].required_sections:
            errs.append(NoteError("missing_section", f"'## {s.name}' 섹션이 없거나 비어 있습니다.",
                                  fix=f"{s.guide}. 원본에 없으면 지어내지 말고 '확인 안 됨'으로 적으세요.",
                                  details={"section": s.name}))
        if s.max and len(body) > s.max:
            errs.append(NoteError("too_long", f"'## {s.name}'이 {len(body):,}자입니다(상한 {s.max:,}자).",
                                  fix=f"줄이세요. 쓰는 법: {s.guide}", details={"section": s.name, "max": s.max}))
    return errs
