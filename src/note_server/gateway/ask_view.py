"""승인 화면의 'AI 보정': AI가 헷갈린 곳을 질문으로 보여 주고 답을 받는 부분(core/asks.py).

목록(/review?tab=fix)은 종류별로 접는 묶음이고, 여러 노트의 같은 질문은 하나로 합쳐 한 번만 답한다.
자바스크립트 없이 폼으로만 움직인다."""

from __future__ import annotations

import html
import re

from ..core.asks import KINDS, RISKY, Ask, spot
from ..core.errors import NoteError
from .links import note_url, ref_q

SHOW = 5  # 묶음마다 처음에 보이는 질문 수

ASK_CSS = """
.cats{display:flex;gap:4px;border-bottom:1px solid var(--line);margin:14px 0 16px;overflow-x:auto}
.cats a{padding:10px 14px;color:var(--mut);white-space:nowrap;border-bottom:3px solid transparent;font-size:15px;min-height:44px}
.cats a:hover{text-decoration:none;color:var(--fg)}.cats a.on{color:var(--fg);font-weight:600;border-color:var(--acc)}
.cats i{font-style:normal;font-size:13px;margin-left:5px}
.askg{border:1px solid var(--line);border-radius:14px;background:var(--card);margin:0 0 14px;overflow:hidden}
.askg>summary,.askg .rest>summary{cursor:pointer;list-style:none}.askg>summary::-webkit-details-marker,.askg .rest>summary::-webkit-details-marker{display:none}
.askg>summary{display:flex;justify-content:space-between;align-items:center;padding:14px 18px;font-size:15px;font-weight:600;min-height:48px}
.askg>summary span{color:var(--mut);font-size:14px;font-weight:400}
.askg>summary span::after{content:'';display:inline-block;width:8px;height:8px;border:solid var(--mut);border-width:0 2px 2px 0;margin:0 3px 3px 10px;transform:rotate(45deg)}
.askg:not([open])>summary span::after{transform:rotate(-45deg);margin-bottom:0}
.askg .rest>summary{border-top:1px solid var(--line);padding:13px 18px;text-align:center;color:var(--mut);font-size:14px}.askg .rest[open]>summary{display:none}
.ask{margin:0;word-break:keep-all;overflow-wrap:anywhere}.askg .ask{border-top:1px solid var(--line);padding:14px 18px 16px}
.askb{border:1px solid var(--line);border-radius:14px;background:var(--card);padding:16px}
.ask .qh{display:flex;justify-content:space-between;gap:10px;align-items:baseline;font-size:13px;color:var(--mut)}
.ask .qh a,.ask .nl a{color:var(--mut);text-decoration:underline;text-underline-offset:3px}.ask .qh>a{white-space:nowrap}
.ask .nl summary{cursor:pointer;color:var(--mut);text-decoration:underline;text-underline-offset:3px;list-style:none;white-space:nowrap}
.ask .nl summary::-webkit-details-marker{display:none}.ask .nl ul{margin:6px 0 0;padding:0;list-style:none;text-align:right;line-height:1.9}
.ask .qt{font-size:18px;font-weight:600;line-height:1.45;margin:8px 0 4px}.askb .qt{font-size:16px;margin-top:0}
.ask .why{font-size:14px;color:var(--mut);line-height:1.6;margin:0 0 12px}
.ask mark,.body mark.spot{background:#fdeeb8;color:#4a3800;border-radius:4px;padding:1px 4px}.ask mark{white-space:nowrap}
.ask code{display:block;white-space:pre-wrap;word-break:break-all;background:var(--soft);padding:8px 10px;border-radius:8px;font-size:13px;margin:0 0 8px}
.ask .ans{display:flex;gap:8px;flex-wrap:wrap}.askb .ans{flex-direction:column}
.ask .ans button,.ask .own>summary{font:inherit;font-size:15px;min-height:44px;padding:9px 18px;border-radius:10px;border:1px solid var(--acc);background:var(--card);color:var(--fg);font-weight:500;cursor:pointer;text-align:center}
.ask .ans button:hover{background:var(--ok-bg)}
.ask .own>summary{border-color:var(--line);color:var(--mut);font-weight:400;list-style:none}.ask .own>summary::-webkit-details-marker{display:none}
.ask .own[open]{flex-basis:100%}.ask .own[open]>summary{display:none}
.ask .own textarea{width:100%;padding:10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:inherit;font:inherit;font-size:16px;resize:vertical;margin:0 0 8px}
.ask .own div{display:flex;gap:8px;flex-wrap:wrap}.ask .own p{font-size:13px;color:var(--mut);margin:8px 0 0}
.flash.undo button.link{border:0;background:none;color:inherit;font:inherit;font-size:14px;text-decoration:underline;text-underline-offset:3px;min-height:32px;cursor:pointer;white-space:nowrap}
.askside{display:flex;flex-direction:column;gap:12px}.askside .tiny{font-size:13px;color:var(--mut);margin:0;word-break:keep-all}
.askm{display:none}@media(max-width:860px){.askm{display:flex;margin:14px 0}.rvside.asks{display:none}}
@media(prefers-color-scheme:dark){.ask mark,.body mark.spot{background:#5a4a12;color:#fdeeb8}}
"""


def _day(value: str) -> str:
    """날짜 후보는 '1월 6일'처럼 보여 준다."""
    m = re.fullmatch(r"(\d{4})-(\d\d)-(\d\d)(?:T(\d\d:\d\d))?", value)
    return f"{int(m[2])}월 {int(m[3])}일" + (f" {m[4]}" if m[4] else "") if m else value


def _together(text: str) -> str:
    """'1월 6일'이 줄 끝에서 나뉘지 않게."""
    return re.sub(r"(\d월) (\d)", "\\1\u00a0\\2", text)


def _marked(why: str, ask: Ask) -> str:
    """이유 글에서 후보로 나온 말에 노란 표시."""
    words = sorted({w for w in [ask.text, *ask.options] if w}, key=len, reverse=True)
    if not words:
        return html.escape(why)
    out, pos = [], 0
    for m in re.finditer("|".join(spot(w).pattern for w in words), why):
        out += [html.escape(why[pos:m.start()]), f"<mark>{html.escape(m[0])}</mark>"]
        pos = m.end()
    return "".join(out) + html.escape(why[pos:])


def ask_form(ask: Ask, refs: list[str], csrf: str, *, head: str = "", many: int = 1, note: str = "") -> str:
    """질문 하나와 답 단추. note를 주면(노트 화면) 그 노트에 남은 질문이 있을 때 돌아온다."""
    e = html.escape
    why = f'<p class="why">{_marked(ask.why, ask)}{" " if ask.why and many > 1 else ""}' if ask.why or many > 1 else ""
    if why:
        why += (f"한 번 답하면 노트 {many}개에 모두 들어가요." if many > 1 else "") + "</p>"
    code = "".join(f"<code>{e(x)}</code>" for x in ask.lines)
    place = bool(ask.text or ask.property)
    if ask.options:
        picks = "".join(f'<button name="pick" value="{e(o)}">{e(_day(o))}</button>' for o in ask.options)
    else:
        picks = '<button name="keep" value="1">' + ("괜찮아요" if ask.kind == RISKY else "지금 적힌 게 맞아요") + "</button>"
    own = ('<details class="own"><summary>직접 적기</summary>'
           f'<textarea name="text" rows="2" aria-label="직접 적기" placeholder="{"맞는 말이나 고칠 점" if place else "고칠 점"}"></textarea><div>'
           + ('<button name="act" value="pick">이 말로 바꾸기</button>' if place else "")
           + '<button name="act" value="ai">AI에게 맡기기</button></div>'
           + ('<p>\'이 말로 바꾸기\'는 적은 말을 그 자리에 바로 넣고, \'AI에게 맡기기\'는 의견으로 남겨 AI가 고쳐요.</p>' if place
              else "<p>의견으로 남기면 AI가 읽고 고쳐요.</p>") + "</details>")
    return (f'<form method="post" action="/review/ask" class="ask{" askb" if note else ""}">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            + "".join(f'<input type="hidden" name="ref" value="{e(r)}">' for r in refs)
            + (f'<input type="hidden" name="n" value="{e(note)}">' if note else "")
            + f'{head}<div class="qt">{_together(e(ask.question))}</div>{why}{code}<div class="ans">{picks}{own}</div></form>')


def _no(n: dict) -> str:
    return f"#{n['number']} " if n.get("number") else ""


def _item(vault, g: dict, csrf: str) -> str:
    e = html.escape
    notes = g["notes"]
    first = notes[0]
    uniq = {n["path"]: n for n in notes}
    label = f'{_no(first)}{e(first["title"])}' + (f" 외 {len(uniq) - 1}개" if len(uniq) > 1 else "")
    if len(uniq) > 1:
        items = "".join(f'<li><a href="/review/note?{ref_q(vault, p)}">{_no(n)}{e(n["title"])}</a></li>' for p, n in uniq.items())
        link = f'<details class="nl"><summary>노트 {len(uniq)}개 보기</summary><ul>{items}</ul></details>'
    else:
        link = f'<a href="/review/note?{ref_q(vault, first["path"])}">노트 보기</a>'
    return ask_form(g["ask"], [n["ref"] for n in notes], csrf, many=len(uniq), head=f'<div class="qh"><span>{label}</span>{link}</div>')


def fix_list(vault, groups: list[dict], csrf: str, opened: str = "") -> str:
    """종류별로 접는 묶음. opened(방금 답한 종류)나 맨 앞 묶음만 펼쳐 둔다."""
    kinds = [k for k in KINDS if any(g["ask"].kind == k for g in groups)]
    opened = opened if opened in kinds else (kinds[0] if kinds else "")
    out = []
    for k in kinds:
        items = [_item(vault, g, csrf) for g in groups if g["ask"].kind == k]
        rest = ""
        if len(items) > SHOW:
            rest = f'<details class="rest"><summary>{len(items) - SHOW}건 더 보기</summary>{"".join(items[SHOW:])}</details>'
        out.append(f'<details class="askg"{" open" if k == opened else ""}><summary>{KINDS[k]}<span>{len(items)}</span></summary>'
                   f'{"".join(items[:SHOW])}{rest}</details>')
    left = vault.waiting_ai()
    if left:
        rows = "".join(f'<a class="card" style="margin:0 14px 10px;display:block" href="{note_url(vault, n["path"])}">{_no(n)}{html.escape(n["title"])}</a>'
                       for n in left)
        out.append(f'<details class="askg"><summary>AI가 고칠 차례<span>{len(left)}</span></summary>'
                   '<p class="lead" style="padding:0 18px;margin:0 0 10px">의견을 남긴 노트예요. AI 앱에 "검토 의견 반영해줘"라고 하면 고쳐요.</p>'
                   f'{rows}</details>')
    return "".join(out)


def answered_notice(vault, batch: str, csrf: str, skipped: int = 0) -> str:
    found = vault.answered(batch)
    if not found:
        return ""
    ask, paths = found
    title = paths[0].rsplit("/", 1)[-1].removesuffix(".md")
    no = (vault.index.get_meta(paths[0]) or {}).get("number")
    more = f" 외 {len(paths) - 1}개" if len(paths) > 1 else ""
    said = html.escape(_day(ask.answer)[:80])
    tail = f' <small>{skipped}개는 노트가 바뀌어 넣지 못했어요.</small>' if skipped else ""
    return (f'<div class="flash undo" role="status"><span>✓ #{no} {html.escape(title)}{more}: <b>{said}</b>{tail}</span>'
            f'<form method="post" action="/review/ask/undo"><input type="hidden" name="csrf" value="{csrf}">'
            f'<input type="hidden" name="batch" value="{html.escape(batch)}"><button class="link">되돌리기</button></form></div>')


def note_side(vault, path: str, asks: list[Ask], csrf: str) -> str:
    """노트 화면의 질문들. PC는 오른쪽 칸, 좁은 화면은 본문 위에 같은 것을 보여 준다."""
    no = (vault.index.get_meta(path) or {}).get("number")
    boxes = "".join(ask_form(a, [f"{no}:{a.id}"], csrf, note=vault.ref_of(path)) for a in asks)
    task = (vault.index.get_meta(path) or {}).get("type") == "task"
    tip = ("답하면 노트에 바로 들어가요." if task else "답하면 노트에 들어가고, 모두 답하면 '검증됨'이 돼요.")
    return f'<h3 style="margin:0">AI 보정 {len(asks)}건</h3>{boxes}<p class="tiny">{tip} 다른 곳도 틀렸으면 \'직접 적기\'에 적어 주세요.</p>'


def mark_spots(rendered: str, asks: list[Ask]) -> str:
    """그려진 본문에서 질문이 가리키는 말에 노란 표시. 태그 안(주소·속성)은 건드리지 않는다."""
    parts = re.split(r"(<[^>]*>)", rendered)
    for a in asks:
        if not a.text:
            continue
        pat, ctx = spot(html.escape(a.text)), html.escape(a.context)
        narrow = bool(ctx) and any(ctx in p for p in parts[::2])
        for i in range(0, len(parts), 2):
            if parts[i] and (not narrow or ctx in parts[i]):
                parts[i] = pat.sub(lambda m: f'\x00{m[0]}\x01', parts[i])
    return "".join(parts).replace("\x00", '<mark class="spot">').replace("\x01", "</mark>")


def read_answer(form) -> tuple[list[str], str, str]:
    """폼 → (질문 표시들, 답 종류, 값)."""
    refs = [str(r) for r in form.getlist("ref")][:200]
    if form.get("pick"):
        return refs, "pick", str(form["pick"])
    if form.get("keep"):
        return refs, "keep", ""
    act = str(form.get("act", ""))
    if act not in ("pick", "ai"):
        raise NoteError("bad_request", "답을 골라 주세요.")
    return refs, act, str(form.get("text", ""))[:2000]
