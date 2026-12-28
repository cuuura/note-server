"""점검 목록의 항목 하나하나: 형식은 서버가 고치고(tidy), 내용 문제는 찾아서 보인다.

- tidy: 뜻이 바뀌지 않는 것만 고친다. 속성과 겹친 본문 링크 풀기, 링크 금지 자리의 괄호 벗기기, 이름만 적은 속성을
  링크로, 2026.12.18 같은 날짜를 2026-12-18로. 공간 설정에서 무시한 규칙은 건드리지 않는다.
- leftovers: 틀린 내용을 고쳐 쓰지 않고 '정정'을 덧붙여 둔 곳.
- items: 화면에 보일 항목. 항목마다 열쇠(key)가 있고, '문제 아님'(dismissed)은 이 열쇠로 기억한다.
  내용이 바뀌어 다른 문제가 되면 열쇠가 달라져 다시 나온다.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from typing import Any

from ..core.checks import rule_label, sensitive_summary
from ..core.note import WIKILINK_RE, Note, Section, as_link, body_links, code_spans, link_targets
from ..core.schema import INBOX, META, NO_LINK_PROPS, PRIVATE, TYPES
from ..core.vault import Vault
from .dismissed import Dismissed

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_LOOSE = re.compile(r"^(\d{4})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{1,2})\.?$")

# 경과·진행 기록은 있었던 일을 차례로 쌓는 곳이라 정정이 덧붙는 것이 맞다
_LOG_SECTIONS = {"경과", "진행 기록", "검토 의견"}
_LABEL = re.compile(r"^[\s>*+-]*\**\s*정정(?:\s*\([^)\n]{0,40}\))?\s*\**\s*:")
# '기존 장비를 새 장비로 대체한다' 같은 본문은 잡지 않게, 앞의 글을 가리킬 때만
_REPLACES = re.compile(r"(?:앞의|앞에|앞서|위의|위에)[^\n]{0,120}?(?:정정한다|정정합니다|정정함)"
                       r"|(?:앞의|앞에|앞서|위의|위에)[^\n]{0,60}?(?:내용|설명|추정|기록|상황|상태)[을를]?\s*(?:대체한다|대체합니다|대체함)")


# --- 형식 고치기 ---

def _plain(m: re.Match) -> str:
    whole = m.group(0)
    return whole[2:-2].split("|", 1)[1] if "|" in whole else m.group(1).strip()


def _unlink(text: str, hit) -> str:
    """hit(대상 이름)인 위키링크를 글자로 푼다. 코드 블록과 임베드(![[ ]])는 그대로."""
    spans = code_spans(text)

    def sub(m: re.Match) -> str:
        if any(a <= m.start() < b for a, b in spans) or text[max(0, m.start() - 1):m.start()] == "!":
            return m.group(0)
        return _plain(m) if hit(m.group(1).strip()) else m.group(0)

    return WIKILINK_RE.sub(sub, text)


def _strip_links(v: Any) -> Any:
    if isinstance(v, list):
        return [_strip_links(x) for x in v]
    return WIKILINK_RE.sub(_plain, v) if isinstance(v, str) else v


def tidy(vault: Vault, note: Note) -> Note:
    """뜻이 바뀌지 않는 형식 위반만 고친 새 노트. 고칠 것이 없으면 받은 노트를 그대로 돌려준다."""
    errs = vault.problems(note)
    codes = {e.code for e in errs}
    if not codes & {"repeated_link", "link_not_allowed", "bad_link", "bad_date"}:
        return note
    props = dict(note.properties)
    lead, sections = note.lead, [Section(s.name, s.content) for s in note.sections]

    def body(hit) -> None:
        nonlocal lead
        lead = _unlink(lead, hit)
        for s in sections:
            s.content = _unlink(s.content, hit)

    for e in errs:
        prop = e.details.get("property")
        if e.code == "repeated_link":
            again = {x.lower() for x in e.details.get("links", ())}
            body(lambda t, again=again: t.lower() in again)
        elif e.code == "link_not_allowed":
            if prop in NO_LINK_PROPS:
                props[prop] = _strip_links(props[prop])
            else:
                body(lambda t: bool(_DATE_ONLY.match(t)))
        elif e.code == "bad_date" and isinstance(props.get(prop), str):
            m = _DATE_LOOSE.match(props[prop].strip())
            if m:
                props[prop] = f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}"
        elif e.code == "bad_link":
            spec = TYPES.get(props.get("type"))
            known = vault._folder_titles(spec.link_props[prop]) if spec and prop in spec.link_props else set()
            v = props[prop]
            names = v if isinstance(v, list) else [v]
            if names and all(isinstance(n, str) and n.strip().lower() in known for n in names):
                linked = [as_link(n.strip()) for n in names]
                props[prop] = linked if isinstance(v, list) else linked[0]
    out = Note(props, lead, sections)
    # 고친 결과가 더 나빠지면(예: 읽을 수 없는 날짜) 손대지 않는다
    return out if len(vault.problems(out)) < len(errs) else note


# --- 내용 문제 찾기 ---

def violations(vault: Vault, note: Note) -> list[dict[str, str]]:
    """저장 때와 같은 검사. 항목마다 규칙(code·rule)과 고치는 법(fix)."""
    seen, items = set(), []
    for e in vault.problems(note):
        if (e.code, e.message) in seen:
            continue
        seen.add((e.code, e.message))
        items.append({"code": e.code, "rule": rule_label(e.code), "message": e.message,
                      **({"fix": e.fix} if e.fix else {})})
    return items


def leftovers(note: Note) -> list[dict[str, str]]:
    """틀린 내용을 고치지 않고 정정을 덧붙인 줄: [{section, text}]."""
    if note.properties.get("status") == "outdated":
        return []
    out = []
    for name, text in [("", note.lead)] + [(s.name, s.content) for s in note.sections]:
        if name in _LOG_SECTIONS:
            continue
        spans, pos = code_spans(text), 0
        for line in text.splitlines(keepends=True):
            at, pos = pos, pos + len(line)
            if any(a <= at < b for a, b in spans):
                continue
            if _LABEL.match(line) or _REPLACES.search(line):
                out.append({"section": name, "text": re.sub(r"[*`]", "", line).strip(" -\n")[:300]})
    return out


# --- 화면에 보일 항목 ---

@dataclass(frozen=True)
class Item:
    kind: str
    keys: tuple[str, ...]  # '문제 아님'으로 기억할 열쇠
    paths: tuple[str, ...]  # 관련 노트
    lines: tuple[dict[str, str], ...] = field(default=())  # {tag, text, fix}
    id: str = ""  # 종류와 노트 번호. 고치기를 맡긴 기록이 이것으로 항목을 가리킨다
    ask: str = ""  # AI에게 붙여 넣을 말. 비어 있으면 고치기 버튼이 없다


KINDS = {  # 화면에 놓는 순서
    "broken": "속성을 읽을 수 없는 노트",
    "violations": "규칙에 맞지 않는 노트",
    "leftovers": "정정이 덧붙은 노트",
    "duplicates": "이름이 겹치는 노트",
    "orphans": "연결이 없는 노트",
    "sensitive": "민감 정보가 보이는 노트",
}


def _hash(*parts: str) -> str:
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:12]


def sensitive_key(ref: str, kinds: dict[str, int]) -> str:
    return f"sensitive:{ref}:" + ",".join(f"{k}={n}" for k, n in sorted(kinds.items()))


def _fresh(vault: Vault, rep: dict, checked: float) -> dict:
    """점검한 뒤에 고치거나 지운 노트는 지금 내용으로 다시 본다(다음 점검까지 기다리지 않게)."""
    out = {k: dict(rep.get(k) or {}) for k in ("broken_frontmatter", "violations", "leftovers", "sensitive")}
    state: dict[str, bool] = {}  # 경로 -> 점검 뒤에 바뀌었나. 없는 노트는 넣지 않는다

    def look(rel: str) -> bool:
        if rel not in state:
            try:
                state[rel] = (vault.root / rel).stat().st_mtime > checked
            except OSError:
                return False
        return True

    for sec in out.values():
        for rel in [r for r in sec if not look(r)]:
            del sec[rel]
    orphans = [r for r in rep.get("orphans") or [] if look(r)]
    for rel in [r for r, changed in state.items() if changed]:
        for sec in out.values():
            sec.pop(rel, None)
        try:
            text = (vault.root / rel).read_text(encoding="utf-8")
            note = Note.parse(text)
        except OSError:
            continue
        except Exception as e:  # noqa: BLE001  아직 깨져 있다
            out["broken_frontmatter"][rel] = str(e).splitlines()[0][:120]
            continue
        if note.properties.get("type") and rel.split("/", 1)[0] not in (INBOX, META, PRIVATE):
            if v := violations(vault, tidy(vault, note)):
                out["violations"][rel] = v
            if x := leftovers(note):
                out["leftovers"][rel] = x
        if not vault.reject_sensitive and (k := vault.sensitive_kinds(text)):
            out["sensitive"][rel] = k
        if rel in orphans and (body_links(note.body) or any(
                link_targets(v) for k, v in note.properties.items() if k not in ("area", "parent"))):
            orphans.remove(rel)
    out["orphans"] = orphans
    out["duplicates"] = [g for g in rep.get("duplicates") or [] if all(look(r) for r in g)]
    return out


def items(vault: Vault, data: dict) -> list[Item]:
    """린터 보고에서 고칠 것만 모은 목록. '문제 아님'을 누른 것은 뺀다."""
    rep = _fresh(vault, data["report"], data.get("checked_at", 0))
    ignored = vault.profile.ignored_rules()
    ref = vault.ref_of

    def name(rel: str) -> str:
        r = ref(rel)
        return f"#{r}" if r.isdigit() else f"'{rel.rsplit('/', 1)[-1].removesuffix('.md')}'"

    out = []
    for rel, err in rep["broken_frontmatter"].items():
        out.append(Item("broken", (f"broken:{ref(rel)}:{_hash(err)}",), (rel,), ({"text": err},)))
    for rel, found in rep["violations"].items():
        found = [v if isinstance(v, dict) else {"code": "", "message": v} for v in found]  # 예전 보고는 글만 있다
        found = [v for v in found if v.get("code") not in ignored]
        if found:
            todo = "\n".join(f"- {v['message']}" + (f" ({v['fix']})" if v.get("fix") else "") for v in found)
            out.append(Item(
                "violations", tuple(f"rule:{ref(rel)}:{v.get('code')}:{_hash(v['message'])}" for v in found), (rel,),
                tuple({"tag": v.get("rule") or rule_label(v.get("code", "")), "text": v["message"], "fix": v.get("fix", "")}
                      for v in found),
                ask=f"{name(rel)} 노트가 저장 규칙에 맞지 않아. 노트에 있는 내용만으로 아래를 고쳐 줘.\n{todo}"))
    for rel, found in rep["leftovers"].items():
        where = ", ".join(dict.fromkeys(f"'{x['section']}'" for x in found if x["section"]))
        out.append(Item(
            "leftovers", tuple(f"left:{ref(rel)}:{_hash(x['section'], x['text'])}" for x in found), (rel,),
            tuple({"tag": x["section"], "text": x["text"]} for x in found),
            ask=f"{name(rel)} 노트{f'의 {where} 항목' if where else ''}에 틀린 설명과 정정이 함께 남아 있어. 정정한 내용으로 "
            "본문을 고쳐 쓰고, 틀린 설명과 '정정' 표시는 지워 줘. 정정과 상관없는 내용은 바꾸지 마."))
    for g in rep["duplicates"]:
        both = "와 ".join(name(r) for r in g)
        out.append(Item(
            "duplicates", ("dup:" + ",".join(sorted(ref(r) for r in g)),), tuple(g), (),
            ask=f"{both} 노트의 제목이나 별칭이 겹쳐. 둘 다 읽고, 같은 내용이면 한 노트로 합치고 나머지는 지난 내용으로 돌려 줘. "
            "다른 내용이면 구분되게 별칭을 고치고, 제목을 바꿔야 하면 나에게 알려 줘."))
    for rel in rep["orphans"]:
        out.append(Item(
            "orphans", (f"orphan:{ref(rel)}",), (rel,), (),
            ask=f"{name(rel)} 노트가 어디에도 이어져 있지 않아. 관련 있는 노트를 찾아 맞는 것만 이어 줘. 없으면 그대로 두고 알려 줘."))
    for rel, kinds in rep["sensitive"].items():
        out.append(Item("sensitive", (sensitive_key(ref(rel), kinds),), (rel,), ({"text": sensitive_summary(kinds)},)))

    out = [replace(it, id=f"{it.kind}:" + ",".join(sorted(ref(p) for p in it.paths))) for it in out]
    hidden = Dismissed(vault.root).load()
    kept = []
    for it in out:
        left = [i for i, k in enumerate(it.keys) if k not in hidden]
        if len(left) == len(it.keys):
            kept.append(it)
        elif left:  # 한 노트의 여러 줄 중 일부만 '문제 아님'이면 나머지 줄만 보인다
            kept.append(replace(it, keys=tuple(it.keys[i] for i in left), lines=tuple(it.lines[i] for i in left)))
    order = list(KINDS)
    return sorted(kept, key=lambda it: order.index(it.kind))
