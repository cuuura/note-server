"""그래프 '점검' 칸의 빠진 연결: 짝 목록과 ✕, '내 Claude로 잇기', 맡긴 상태, 이은 결과(core/missing.py)."""

from __future__ import annotations

import html
from pathlib import PurePosixPath
from urllib.parse import urlencode

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.claude_link import ASK, FireFailed, fire
from ..core.errors import NoteError
from ..core.missing import MAX_BATCH
from ..core.vault import Agent
from .links import note_url

CSS = """
.ml{padding:4px 0 10px}.ml h4{margin:4px 0 2px;font-size:15px}.ml .tiny{margin:2px 0 10px}.ml form{margin:0}
.ml .go{width:100%;min-height:42px;margin:2px 0 10px;border:0;border-radius:10px;background:var(--acc);color:var(--acc-fg);font:inherit;font-weight:600;cursor:pointer}
.mp{position:relative;border:1px solid var(--line);border-radius:12px;padding:10px 40px 10px 12px;margin:0 0 8px;font-size:13.5px;line-height:1.5;overflow-wrap:anywhere}
.mp a{display:block;color:inherit;text-decoration:none}.mp a:hover{text-decoration:underline}.mp small{color:var(--mut)}.mp a+a:before{content:'↔ ';color:var(--mut)}
.mp .why{display:block;margin-top:6px;padding-left:9px;border-left:3px solid var(--line);font-size:12.5px;color:var(--mut)}.mp.ok .why{color:var(--fg)}
.mp form{position:absolute;top:2px;right:2px}.mp button{border:0;background:none;color:var(--mut);font:inherit;font-size:13px;min-width:36px;min-height:36px;cursor:pointer}
.mp.ok{padding-right:54px}.mp.ok button,.mp.off button{text-decoration:underline;text-underline-offset:3px;font-size:12.5px;padding:0 9px}
.mp.off{color:var(--mut);padding-right:84px}.mp.off a,.mp.off .why{display:none}.mp .said{display:none}.mp.off .said{display:block}
.ml .sum{background:var(--bg);border-radius:10px;padding:10px 12px;font-size:13.5px;line-height:1.55;margin:2px 0 10px}
.ml .kq{margin:0 0 10px;font-size:13.5px}.ml .quit{border:0;background:none;color:var(--mut);font:inherit;font-size:13px;padding:8px 0;cursor:pointer}
@media(max-width:860px){.gmain .gcheck{flex-basis:78%}.mp{font-size:15px;padding-right:48px}.mp .why{font-size:14px}.mp button{min-width:44px;min-height:44px}.ml .go{min-height:46px}}
"""

# ✕·끊기와 되돌리기: 그래프를 다시 그리지 않고 그 짝만 바꾼다. 스크립트가 없으면 보통 폼으로 간다
JS = """
document.querySelectorAll('.ml .mp form').forEach(f => f.addEventListener('submit', async ev => {
  ev.preventDefault();
  const card = f.closest('.mp'), b = f.querySelector('button'), off = !card.classList.contains('off'), d = new URLSearchParams(new FormData(f));
  d.set(b.name, b.value); b.disabled = true; let ok = false;
  try { ok = (await fetch(f.action, {method: 'POST', body: d, headers: {'X-Quiet': '1'}})).status === 204; } catch (e) { /* 아래에서 알린다 */ }
  b.disabled = false; const said = card.querySelector('.said');
  if (!ok) { said.textContent = '바꾸지 못했어요. 새로고침해 주세요.'; said.style.display = 'block'; return; }
  said.style.display = ''; said.textContent = f.dataset.said; card.classList.toggle('off', off);
  if (off) { f.dataset.on = b.value; f.dataset.label = b.textContent; b.value = 'undo'; b.textContent = '되돌리기'; b.focus(); }
  else { b.value = f.dataset.on; b.textContent = f.dataset.label; }
}));
"""


def _pair(vault, x: dict, csrf: str, act: str) -> str:
    """짝 하나. act: skip(✕)·cut(끊기)·빈 글(버튼 없음)."""
    e = html.escape
    links = "".join(f'<a href="{note_url(vault, p)}"><small>#{n}</small> {e(PurePosixPath(p).stem)}</a>'
                    for n, p in zip((x["a"], x["b"]), x["paths"], strict=True))
    text = x.get("why") or x.get("text") or ""
    if text and act != "cut":
        text = "“" + (text if len(text) <= 80 else text[:80].rstrip() + "…") + "”"
    why = f'<span class="why">{e(text)}</span>' if text else ""
    form = ""
    if act:
        label, aria, said = (("✕", "이 짝 빼기", "목록에서 뺐어요.") if act == "skip" else ("끊기", "이 연결 끊기", "연결을 끊었어요."))
        form = (f'<span class="said" role="status"></span><form method="post" action="/notes/missing" data-said="{said}">'
                f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="a" value="{x["a"]}">'
                f'<input type="hidden" name="b" value="{x["b"]}"><input type="hidden" name="kind" value="{act}">'
                f'<button name="do" value="{act}" aria-label="{aria}">{label}</button></form>')
    return f'<div class="mp{" ok" if act == "cut" else ""}">{links}{why}{form}</div>'


def panel(vault, csrf: str, linked: bool, err: str = "") -> str:
    st, e = vault.missing_state(), html.escape
    csrf = e(csrf)
    items, run, last = st["items"], st["run"], st["last"]

    def button(do: str, label: str, cls: str = "go") -> str:
        return (f'<form method="post" action="/notes/missing"><input type="hidden" name="csrf" value="{csrf}">'
                f'<button class="{cls}" name="do" value="{do}">{label}</button></form>')

    out = f'<p class="flash err" role="alert">{e(err)}</p>' if err else ""
    if run:
        out += f'<h4>빠진 연결 {len(run["items"])}</h4>'
        watch = f' · <a href="{e(run["url"])}" target="_blank" rel="noopener noreferrer">Claude에서 보기</a>' if run["url"] else ""
        if run["state"] == "running":
            out += f'<div class="sum" role="status"><b>내 Claude가 잇고 있어요.</b> 끝나면 여기에 결과가 나와요{watch}</div>'
        else:
            if run["state"] == "failed":
                out += f'<div class="sum">{e(run["error"] or "Claude가 아직 끝내지 못했어요.")}{watch}</div>'
            out += (f'<div class="kq"><b>요청문을 AI에 붙여 넣어 주세요.</b><textarea id="mlq" readonly rows="3" aria-label="요청문">'
                    f'{e(ASK.format(n="#" + str(run["inbox"])))}</textarea><button type="button" class="gh" data-cpfrom="mlq">요청문 복사</button>'
                    + ("" if linked else '<p class="tiny"><a href="/notes/settings?at=claude#claude">내 Claude를 연결하면</a> 붙여 넣지 않아도 바로 이어요.</p>')
                    + "</div>" + (button("start", "다시 잇기" if run["state"] == "failed" else "내 Claude로 잇기") if linked else "")
                    + button("cancel", "그만두기", "quit"))
        return f'<div class="ml">{out}{"".join(_pair(vault, x, csrf, "") for x in run["items"])}</div>'
    if last:
        none = f'<br>{last["none"]}개는 읽어 보니 관련이 없어 잇지 않았어요.' if last["none"] else ""
        head = f'{last["made"]}개를 이었어요.' if last["made"] else "이은 것이 없어요."
        out += (f'<h4>이은 결과</h4><div class="sum"><b>{head}</b>{none}</div>' + "".join(_pair(vault, x, csrf, "cut") for x in last["links"]))
    if items:
        more = f" 한 번에 {MAX_BATCH}개씩 이어요." if len(items) > MAX_BATCH else ""
        out += (f'<h4>빠진 연결 {len(items)}</h4><p class="tiny">아닌 것은 ✕로 빼세요.{more}</p>' + button("start", "내 Claude로 잇기")
                + "".join(_pair(vault, x, csrf, "skip") for x in items[:MAX_BATCH]))
    elif not last:
        out += '<h4>빠진 연결 0</h4>'
    return f'<div class="ml">{out}</div>'


def _start(accounts, vault, username: str) -> None:
    acc = accounts.claude(username)
    inbox = vault.missing_start(Agent(username, "full"), auto=bool(acc))
    if not acc or not inbox:
        return
    url = error = ""
    vault.work_start(username, inbox, [n for p in vault.missing.load()["run"]["pairs"] for n in p])
    try:
        url = fire(acc["routine"], acc["token"], f"#{inbox}")
    except FireFailed as e:
        error = str(e)
    vault.missing_ran(url, error)
    vault.work_end(inbox) if error else vault.work_url(inbox, url)
    accounts.claude_ran(username, error)


def _do(accounts, vault, username: str, do: str, form: dict[str, str]) -> None:
    if do == "start":
        return _start(accounts, vault, username)
    if do == "cancel":
        return vault.missing_cancel(Agent(username, "full"))
    a, b = form.get("a", ""), form.get("b", "")
    if not a.isdigit() or not b.isdigit() or do not in ("skip", "cut", "undo"):
        raise NoteError("bad_request", "요청이 올바르지 않아요.")
    if form.get("kind") == "cut":
        (vault.uncut_link if do == "undo" else vault.cut_link)(username, f"#{a}", f"#{b}")
    else:
        vault.missing_skip(username, int(a), int(b), do != "undo")
    return None


async def act(review, request: Request, sid: str) -> Response:
    """POST /notes/missing. 스크립트가 보낸 것(X-Quiet)이면 화면을 옮기지 않고 204나 400만 준다."""
    user = review._user(request)
    if not user:
        return RedirectResponse("/notes", status_code=303)
    form, q = await request.form(), {}
    try:
        if not review._check_csrf(sid, form):
            raise NoteError("expired", "요청이 만료됐습니다. 다시 시도해 주세요.")
        await run_in_threadpool(_do, review.accounts, review.vault_for(user), user.username, str(form.get("do", "")),
                                {k: str(form.get(k, "")) for k in ("a", "b", "kind")})
    except NoteError as e:
        q = {"mlerr": e.message}
    if request.headers.get("x-quiet"):
        return Response(status_code=400 if q else 204)
    return RedirectResponse(f"/notes/graph?{urlencode({'mode': 'all', 'check': '1', **q})}", status_code=303)
