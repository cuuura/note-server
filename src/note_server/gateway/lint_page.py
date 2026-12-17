"""볼트 점검 화면 (/notes/lint). 린터가 마지막으로 남긴 보고(.note-server/lint.json)를 보여 준다.

예전에는 볼트의 90-meta/린터 보고.md 노트로 썼다. 웹 앱이 생겨서 화면으로 옮겼다.
읽기만 한다. 고치는 일은 노트를 열어 하거나 에이전트에게 말한다.
"""

from __future__ import annotations

import html
import time
from datetime import datetime
from pathlib import PurePosixPath
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import Response

from ..linter import load_report
from .links import note_url
from .review import ReviewApp

# (키, 제목, 설명) — 화면에 놓는 순서
SECTIONS = [
    ("broken_frontmatter", "깨진 프론트매터", "속성(---) 부분을 읽을 수 없는 노트예요. 검사·정리에서 빠져 있어요."),
    ("violations", "규칙 위반", "저장 규칙에 맞지 않는 노트예요. 직접 고친 노트에서 주로 생겨요."),
    ("ghost_candidates", "만들 후보", "아직 없는 노트인데 3곳 이상에서 가리키고 있어요."),
    ("duplicates", "중복 의심", "제목이나 별칭이 겹치는 노트예요. 합치거나 이름을 나눠 주세요."),
    ("orphans", "고아 노트", "어디로도 연결되지 않고, 가리키는 노트도 없어요."),
    ("big_hubs", "분할 후보 허브", "딸린 노트가 너무 많은 허브예요. 하위 허브로 나눠 볼 만해요."),
    ("too_common", "너무 흔한 개념", "너무 많은 곳에서 쓰여 자동 링크에서 빠졌어요. 버전별 노트로 나누기를 검토하세요."),
    ("autolink", "자동 링크 후보", ""),
]
WARN = {"broken_frontmatter", "violations"}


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


def _folder(rel: str) -> str:
    return rel.split("/", 1)[0] if "/" in rel else ""


def _rows(key: str, sec, vault) -> list[str]:
    """항목 하나씩 카드 한 줄."""
    def row(main: str, sub: str = "", extra: str = "") -> str:
        return (f'<div class="card li"><div class="row"><b>{main}</b>{extra}</div>'
                + (f'<div class="tiny">{sub}</div>' if sub else "") + "</div>")

    if key == "broken_frontmatter":
        return [row(_note(r, vault), html.escape(f"{r} · {e}")) for r, e in sec.items()]
    if key == "violations":
        return [row(_note(r, vault), "<br>".join(html.escape(m) for m in msgs), f'<span class="pill">{len(msgs)}</span>')
                for r, msgs in sec.items()]
    if key == "ghost_candidates":
        items = sorted(sec.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        return [row(html.escape(name), "가리키는 노트: " + ", ".join(_note(r, vault) for r in refs[:12])
                    + (f" 외 {len(refs) - 12}곳" if len(refs) > 12 else ""),
                    f'<span class="pill">{len(refs)}곳</span>') for name, refs in items]
    if key == "duplicates":
        return [row(" / ".join(_note(r, vault) for r in g), html.escape(" · ".join(g))) for g in sec]
    if key == "orphans":
        return [row(_note(r, vault), html.escape(_folder(r))) for r in sec]
    if key == "big_hubs":
        return [row(_named(h, vault), extra=f'<span class="pill">{n}개</span>')
                for h, n in sorted(sec.items(), key=lambda kv: -kv[1])]
    if key == "too_common":
        return [row(_named(t, vault), f"백링크 {v['backlinks']} · 허브 {v['hubs']}") for t, v in sec.items()]
    if key == "autolink":
        return [row(_note(r, vault), "링크할 개념: " + ", ".join(_named(t, vault) for t in ts))
                for r, ts in sec.get("candidates", {}).items()]
    return []


MAX_ROWS = 200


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
        al = rep.get("autolink") or {"mode": "report", "candidates": {}}
        sections = []
        for key, label, desc in SECTIONS:
            sec = al if key == "autolink" else rep.get(key) or {}
            if key == "autolink":
                desc = ("본문에 처음 나오는 개념 이름에 링크를 걸었어요." if al.get("mode") == "apply" else
                        "보고 전용이에요. 링크를 실제로 걸려면 NOTE_LINT_AUTOLINK=apply로 바꿔요.")
            sections.append((key, label, desc, sec, _count(key, sec)))

        issues = sum(n for k, _, _, _, n in sections if k != "autolink")
        warn = sum(n for k, _, _, _, n in sections if k in WARN)
        chips = '<div class="chips">' + "".join(
            f'<a href="#{k}">{html.escape(label)} {n}</a>' for k, label, _, _, n in sections if n) + "</div>"
        stats = (f'<div class="stats"><div><b>{issues}</b><span>점검 항목</span></div>'
                 f'<div{" class=bad" if warn else ""}><b>{warn}</b><span>고칠 노트</span></div>'
                 f'<div><b>{len(rep.get("ghost_candidates") or {})}</b><span>만들 후보</span></div>'
                 f'<div><b>{_count("autolink", al)}</b><span>링크 후보</span></div></div>')
        blocks = []
        for key, label, desc, sec, n in sections:
            rows = _rows(key, sec, vault)
            more = f'<p class="none">외 {len(rows) - MAX_ROWS}건</p>' if len(rows) > MAX_ROWS else ""
            body = "".join(rows[:MAX_ROWS]) + more if rows else '<p class="none">없어요 ✓</p>'
            cls = "lsec" + (" warn" if key in WARN and n else "") + ("" if n else " clean")
            blocks.append(f'<details class="{cls}" id="{key}"{" open" if n and key != "autolink" else ""}>'
                          f'<summary><span>{html.escape(label)}</span><span class="n">{n}</span></summary>'
                          + (f'<p class="desc">{html.escape(desc)}</p>' if desc else "") + f"{body}</details>")
        checked = data.get("checked_at", now)
        changed = data.get("changed_at", checked)
        when = datetime.fromtimestamp(checked, vault.tz).strftime("%m/%d %H:%M")
        head = (f'<div class="phead"><h1 class="title">볼트 점검</h1><a class="gh" href="/notes/settings">설정으로</a></div>'
                f'<p class="note">마지막 점검 {when} ({_ago(checked, now)})'
                + (f' · 결과가 바뀐 지 {_ago(changed, now)}' if changed != checked else "")
                + ' · 린터가 10분마다 다시 봐요.</p>')
        main = (f'<div class="inner lint">{head}{stats}{chips}{"".join(blocks)}'
                '<p class="foot">고칠 노트를 눌러 열거나, 에이전트에게 "점검 결과의 규칙 위반을 고쳐 줘"처럼 말해 주세요.</p></div>')
        return self.r.ui(request, user, "볼트 점검", main, tab="lint")

    def mount(self, server) -> None:
        server.custom_route("/notes/lint", methods=["GET"], include_in_schema=False)(self.index)
