"""볼트 점검 화면 (/notes/lint). 린터가 마지막으로 남긴 보고(.note-server/lint.json)에서 고칠 것만 모아 보인다.

형식 문제는 린터가 스스로 고치므로 여기 나오지 않는다. 내용 문제마다 'AI에 줄 말 복사'와 '문제 아님' 버튼이 있고,
'문제 아님'을 누른 항목은 같은 내용으로는 다시 나오지 않는다(linter.dismissed). 허브 나누기 같은 참고는 아래에 접어 둔다.
"""

from __future__ import annotations

import hashlib
import html
import re
import time
from datetime import datetime
from pathlib import PurePosixPath
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.checks import IGNORABLE_RULES, RULES, rule_label
from ..core.errors import NoteError
from ..linter import Item, items, load_report
from ..linter.dismissed import Dismissed
from ..linter.findings import KINDS
from .links import note_url
from .review import COOKIE, ReviewApp, _csrf

# 고칠 것(linter.findings.KINDS)마다 한 줄 설명
DESC = {
    "broken": "속성(---) 부분이 깨져 있어요. 노트를 열어 고쳐 주세요.",
    "violations": "내용을 채우거나 고쳐야 해요.",
    "leftovers": "틀린 설명과 정정이 함께 남아 있어요.",
    "duplicates": "제목이나 별칭이 같아요.",
    "orphans": "어디에도 이어져 있지 않아요.",
    "sensitive": "비밀번호나 IP처럼 보이는 값이 있어요. AI 앱도 읽을 수 있어요.",
}
# 참고로만 보이는 것: (키, 제목, 설명)
HINTS = [
    ("ghost_candidates", "만들 후보", "아직 없는 노트인데 3곳 이상에서 가리키고 있어요."),
    ("big_hubs", "분할 후보 허브", "딸린 노트가 너무 많은 허브예요."),
    ("too_common", "너무 흔한 개념", "너무 많은 곳에서 쓰여 자동 링크에서 빠졌어요."),
    ("autolink", "자동 링크 후보", ""),
]


def _title(rel: str) -> str:
    return PurePosixPath(rel).stem


def _note(rel: str, vault) -> str:
    return f'<a href="{note_url(vault, rel)}">{html.escape(_title(rel))}</a>'


def _named(title: str, vault) -> str:
    path = vault.index.path_of(title)
    href = note_url(vault, path) if path else f"/notes/open?title={quote(title)}"
    return f'<a href="{href}">{html.escape(title)}</a>'


def _ago(ts: float, now: float) -> str:
    m = int((now - ts) // 60)
    if m < 1:
        return "방금"
    if m < 60:
        return f"{m}분 전"
    if m < 60 * 24:
        return f"{m // 60}시간 전"
    return f"{m // (60 * 24)}일 전"


def _count(key: str, sec) -> int:
    if key == "autolink":
        return len(sec.get("candidates", {}))
    return len(sec)


def _rows(key: str, sec, vault) -> list[str]:
    """항목 하나씩 카드 한 줄."""
    def row(main: str, sub: str = "", extra: str = "") -> str:
        return (f'<div class="card li"><div class="row"><b>{main}</b>{extra}</div>'
                + (f'<div class="tiny">{sub}</div>' if sub else "") + "</div>")

    if key == "ghost_candidates":
        items = sorted(sec.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        return [row(html.escape(name), "가리키는 노트: " + ", ".join(_note(r, vault) for r in refs[:12])
                    + (f" 외 {len(refs) - 12}곳" if len(refs) > 12 else ""),
                    f'<span class="pill">{len(refs)}곳</span>') for name, refs in items]
    if key == "big_hubs":
        return [row(_named(h, vault), extra=f'<span class="pill">{n}개</span>')
                for h, n in sorted(sec.items(), key=lambda kv: -kv[1])]
    if key == "too_common":
        return [row(_named(t, vault), f"백링크 {v['backlinks']} · 허브 {v['hubs']}") for t, v in sec.items()]
    if key == "autolink":
        return [row(_note(r, vault), "링크할 개념: " + ", ".join(_named(t, vault) for t in ts))
                for r, ts in sec.get("candidates", {}).items()]
    return []


def _code(v) -> str:
    return v.get("code", "") if isinstance(v, dict) else ""


def _name(vault, rel: str) -> str:
    ref = vault.ref_of(rel)
    no = f"<small>#{ref}</small> " if ref.isdigit() else ""
    return f'<a href="{note_url(vault, rel)}">{no}{html.escape(_title(rel))}</a>'


_NO_PROP = re.compile(r"^\w+ 노트에는 '(\w+)' 속성이 필요합니다\.$")
_NO_SECTION = re.compile(r"^'## (.+)' 섹션이 없거나 비어 있습니다\.$")


def _shown(lines) -> list[dict[str, str]]:
    """규칙 위반을 사람이 읽을 말로: 빈 속성·빈 항목은 이름만 모아 한 줄로, 속성 이름은 한국어로."""
    from .viewer import PROP_KO

    out: list[dict[str, str]] = []
    empty: dict[str, dict[str, str]] = {}
    for x in lines:
        for rx, tag in ((_NO_PROP, "빈 속성"), (_NO_SECTION, "빈 항목")):
            if m := rx.match(x["text"]):
                name = PROP_KO.get(m[1], m[1])
                if tag in empty:
                    empty[tag]["text"] += f", {name}"
                else:
                    empty[tag] = {"tag": tag, "text": name}
                    out.append(empty[tag])
                break
        else:
            out.append({**x, "text": re.sub(r"'(\w+)'", lambda m: f"'{PROP_KO.get(m[1], m[1])}'", x["text"])}
                       if x.get("fix") is not None else x)
    return out


def _item(it: Item, vault, csrf: str, can_edit: bool) -> str:
    """고칠 것 하나: 노트 이름, 무엇이 문제인지, 버튼."""
    lines = "".join(
        '<div class="rv">' + (f'<span class="rtag">{html.escape(x["tag"])}</span>' if x.get("tag") else "")
        + html.escape(x["text"]) + (f'<span class="rfix">{html.escape(x["fix"])}</span>' if x.get("fix") else "") + "</div>"
        for x in _shown(it.lines))
    btns = ""
    if it.ask:
        btns += f'<button type="button" class="gh" data-copy="{html.escape(it.ask)}">AI에 줄 말 복사</button>'
    if can_edit:
        keys = "".join(f'<input type="hidden" name="k" value="{html.escape(k)}">' for k in it.keys)
        btns += (f'<form method="post" action="/notes/lint/ok"><input type="hidden" name="csrf" value="{csrf}">{keys}'
                 '<button class="gh">문제 아님</button></form>')
    names = " <span class=\"mut\">·</span> ".join(_name(vault, r) for r in it.paths)
    return (f'<div class="card li lit"><b>{names}</b>{f"<div class=tiny>{lines}</div>" if lines else ""}'
            + (f'<div class="lbtn">{btns}</div>' if btns else "") + "</div>")


def _undo(keys: list[str], csrf: str, cls: str = "link") -> str:
    return ('<form method="post" action="/notes/lint/undo"><input type="hidden" name="csrf" value="' + csrf + '">'
            + "".join(f'<input type="hidden" name="k" value="{html.escape(k)}">' for k in keys)
            + f'<button class="{cls}">되돌리기</button></form>')


def _hidden_box(vault, data: dict[str, dict], csrf: str, can_edit: bool) -> str:
    """'문제 아님'으로 둔 항목. 한 번에 누른 것은 한 줄로 묶는다."""
    groups: dict[tuple, list[str]] = {}
    for k, v in data.items():
        groups.setdefault((v.get("at", ""), v.get("kind", ""), tuple(v.get("refs") or ())), []).append(k)
    rows = []
    for (at, kind, refs), keys in sorted(groups.items(), reverse=True):
        names = []
        for ref in refs:
            try:
                names.append(_name(vault, vault.path_of_ref(ref)))
            except NoteError:
                names.append("지운 노트")
        rows.append(f'<div class="card li lit"><div class="row"><b>{" · ".join(names)}</b>{_undo(keys, csrf, "gh") if can_edit else ""}</div>'
                    f'<div class="tiny">{html.escape(KINDS.get(kind, kind))} · {html.escape(at[:10])}</div></div>')
    if not rows:
        return ""
    return (f'<details class="lsec" id="hidden"><summary><span>문제 아님으로 둔 것</span><span class="n">{len(rows)}</span></summary>'
            + "".join(rows[:MAX_ROWS]) + "</details>")


def _rules_box(violations: dict, ignored: frozenset[str], csrf: str, can_edit: bool) -> str:
    """규칙마다 걸린 노트 수와 '무시하고 저장' 설정."""
    counts: dict[str, int] = {}
    for found in violations.values():
        for c in {_code(v) for v in found}:
            counts[c] = counts.get(c, 0) + 1
    rows = []
    for code in IGNORABLE_RULES:
        label, what = RULES[code]
        n = counts.get(code, 0)
        cnt = f' <em class="pill">{n}개 노트</em>' if n else ""
        dis = "" if can_edit else " disabled"
        rows.append(f'<label class="ck"><input type="checkbox" name="ignore" value="{code}"'
                    f'{" checked" if code in ignored else ""}{dis}><div>{html.escape(label)}{cnt}'
                    f'<span>{html.escape(what)}</span></div></label>')
    fixed = ", ".join(RULES[c][0] for c in RULES if c not in IGNORABLE_RULES and c not in ("sensitive_content", "known_secret"))
    btn = ('<button class="go">설정 저장</button>' if can_edit
           else '<p class="tiny">검토자 계정만 바꿀 수 있어요.</p>')
    return (f'<details class="lsec" id="rules"{" open" if ignored else ""}><summary><span>저장 규칙 설정</span>'
            f'<span class="n">무시 {len(ignored)}</span></summary>'
            '<form method="post" action="/notes/lint/rules" class="form rules">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            '<p class="desc">체크한 규칙은 어긋나도 그냥 저장해요(AI 저장·웹 편집 모두). 점검의 규칙 위반에도 안 떠요. '
            '이 공간 전체에 적용돼요.</p>' + "".join(rows)
            + f'<p class="desc">늘 지키는 규칙(화면·일정이 깨져서 끌 수 없어요): {html.escape(fixed)}. '
            '민감 정보는 막지 않고 위 목록에만 보여요(서버 설정 NOTE_REJECT_SENSITIVE=true면 막아요).</p>'
            f'{btn}</form></details>')


MAX_ROWS = 200
MAX_ASKS = 20  # 한 번에 복사하는 요청 수


def _hidden_id(row: dict) -> str:
    """'문제 아님'을 한 번 누른 것의 표시(되돌리기 알림에 쓴다). 제목은 담지 않는다."""
    return hashlib.sha256(f"{row.get('at')}|{row.get('kind')}|{row.get('refs')}".encode()).hexdigest()[:12]


class LintPage:
    def __init__(self, review: ReviewApp):
        self.r = review

    async def index(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        data = load_report(vault)
        if data is None:
            main = ('<div class="inner lint"><h1 class="title">볼트 점검</h1><div class="emptybox">'
                    '<p>아직 점검 결과가 없어요.</p><p class="tiny">린터(note-linter)가 돌면 10분 안에 여기에 나타나요.</p>'
                    '</div></div>')
            return self.r.ui(request, user, "볼트 점검", main, tab="lint")

        rep, now = data["report"], time.time()
        csrf, can = _csrf(request.cookies.get(COOKIE, "")), self._can_edit(user)
        todo = items(vault, data)
        blocks = []
        for kind, label in KINDS.items():
            mine = [it for it in todo if it.kind == kind]
            if not mine:
                continue
            more = f'<p class="none">외 {len(mine) - MAX_ROWS}건</p>' if len(mine) > MAX_ROWS else ""
            blocks.append(f'<details class="lsec" id="{kind}" open><summary><span>{label}</span><span class="n">{len(mine)}</span></summary>'
                          f'<p class="desc">{DESC[kind]}</p>' + "".join(_item(it, vault, csrf, can) for it in mine[:MAX_ROWS])
                          + more + "</details>")
        if not blocks:
            blocks.append('<div class="emptybox"><p>고칠 것이 없어요 ✓</p></div>')
        asks = [it.ask for it in todo if it.ask]
        every = ""
        if len(asks) > 1:
            text = "노트를 차례로 고쳐 줘. 끝나면 고친 것을 번호와 함께 짧게 알려 줘.\n\n" + "\n\n".join(
                f"{i}. {a}" for i, a in enumerate(asks[:MAX_ASKS], 1))
            label = "모두 복사" if len(asks) <= MAX_ASKS else f"앞의 {MAX_ASKS}개 복사"
            every = f'<button type="button" class="gh" data-copy="{html.escape(text)}">AI에 줄 말 {label}</button>'

        hints = []
        al = rep.get("autolink") or {"mode": "report", "candidates": {}}
        for key, label, desc in HINTS:
            sec = al if key == "autolink" else rep.get(key) or {}
            if n := _count(key, sec):
                if key == "autolink":
                    desc = ("본문에 처음 나오는 개념 이름에 링크를 걸었어요." if al.get("mode") == "apply" else
                            "링크를 실제로 걸려면 서버 설정 NOTE_LINT_AUTOLINK=apply로 바꿔요.")
                hints.append(f'<h3 class="sec">{label} {n}</h3><p class="desc">{html.escape(desc)}</p>'
                             + "".join(_rows(key, sec, vault)[:MAX_ROWS]))
        hint = (f'<details class="lsec" id="hints"><summary><span>참고</span><span class="n">{sum(_count(k, al if k == "autolink" else rep.get(k) or {}) for k, *_ in HINTS)}</span>'
                f'</summary>{"".join(hints)}</details>') if hints else ""

        checked = data.get("checked_at", now)
        head = ('<div class="phead"><h1 class="title">볼트 점검</h1><a class="gh" href="/notes/settings">설정으로</a></div>'
                f'<div class="lhead"><p class="note">고칠 것 <b>{len(todo)}</b> · {_ago(checked, now)} 점검</p>{every}</div>')
        q, flash = request.query_params, ""
        hidden = Dismissed(vault.root).load()
        if q.get("done"):
            keys = [k for k in hidden if _hidden_id(hidden[k]) == q["done"]]
            if keys:
                flash = f'<div class="flash undo" role="status"><span>✓ 문제 아님으로 뒀어요.</span>{_undo(keys, csrf)}</div>'
        elif q.get("ok"):
            flash = f'<p class="flash" role="status">{html.escape(q["ok"])}</p>'
        if q.get("err"):
            flash = f'<p class="flash err" role="alert">{html.escape(q["err"])}</p>'
        rules = _rules_box(rep.get("violations") or {}, vault.profile.ignored_rules(), csrf, can)
        main = (f'<div class="inner lint">{head}{flash}{"".join(blocks)}{hint}'
                f'{_hidden_box(vault, hidden, csrf, can)}{rules}</div>')
        return self.r.ui(request, user, "볼트 점검", main, tab="lint")

    async def _form(self, request: Request):
        """누른 사람과 폼. 할 수 없으면 (None, 돌려보낼 곳)."""
        user = self.r._user(request)
        if not user:
            return None, self.r._login_page(next_="/notes/lint")
        form = await request.form()
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return None, RedirectResponse("/notes/lint?err=" + quote("요청이 만료됐어요. 다시 시도해 주세요."), 303)
        if not self._can_edit(user):
            return None, RedirectResponse("/notes/lint?err=" + quote("검토자 계정만 바꿀 수 있어요."), 303)
        return user, form

    async def dismiss(self, request: Request) -> Response:
        """'문제 아님': 지금 목록에 있는 항목만 받는다."""
        user, form = await self._form(request)
        if user is None:
            return form
        vault = self.r.vault_for(user)
        want, data = set(form.getlist("k")), load_report(vault)
        hit = next((it for it in items(vault, data) if want & set(it.keys)), None) if data else None
        if hit is None:
            return RedirectResponse("/notes/lint?ok=" + quote("이미 목록에 없는 항목이에요."), 303)
        keys = [k for k in hit.keys if k in want]
        ok = Dismissed(vault.root)
        ok.add(keys, user.username, hit.kind, [vault.ref_of(p) for p in hit.paths],
               " / ".join(x["text"] for x in hit.lines), datetime.now(vault.tz))
        return RedirectResponse("/notes/lint?done=" + _hidden_id(ok.load()[keys[0]]), 303)

    async def undo(self, request: Request) -> Response:
        user, form = await self._form(request)
        if user is None:
            return form
        Dismissed(self.r.vault_for(user).root).remove([str(k) for k in form.getlist("k")])
        return RedirectResponse("/notes/lint?ok=" + quote("다시 목록에 올렸어요."), 303)

    @staticmethod
    def _can_edit(user) -> bool:
        return bool(user.reviewer or user.admin)

    async def rules(self, request: Request) -> Response:
        """저장 규칙 무시 설정(공간 전체)."""
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        form = await request.form()
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return RedirectResponse("/notes/lint?err=" + quote("요청이 만료됐어요. 다시 시도해 주세요.") + "#rules", 303)
        if not self._can_edit(user):
            return RedirectResponse("/notes/lint?err=" + quote("검토자 계정만 바꿀 수 있어요.") + "#rules", 303)
        try:
            ign = self.r.vault_for(user).profile.set_ignore([c for c in form.getlist("ignore")])
        except (ValueError, OSError) as e:
            return RedirectResponse("/notes/lint?err=" + quote(str(e)) + "#rules", 303)
        msg = (f"저장 규칙 설정을 저장했어요. 무시: {', '.join(rule_label(c) for c in IGNORABLE_RULES if c in ign)}"
               if ign else "저장 규칙 설정을 저장했어요. 모든 규칙을 지켜요.")
        return RedirectResponse("/notes/lint?ok=" + quote(msg) + "#rules", 303)

    def mount(self, server) -> None:
        server.custom_route("/notes/lint", methods=["GET"], include_in_schema=False)(self.index)
        server.custom_route("/notes/lint/rules", methods=["POST"], include_in_schema=False)(self.rules)
        server.custom_route("/notes/lint/ok", methods=["POST"], include_in_schema=False)(self.dismiss)
        server.custom_route("/notes/lint/undo", methods=["POST"], include_in_schema=False)(self.undo)
