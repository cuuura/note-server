"""지식 후보 화면: 승인의 '지식 후보' 탭과, 끝난 요청·장애 노트의 '지식 노트로 정리' 버튼(core/knowledge.py).

정리를 누르면 그 회원의 Claude 예약 작업을 실행하고, 연결하지 않았거나 실행하지 못하면 붙여 넣을 요청문을 보여 준다.
"""

from __future__ import annotations

import html
from pathlib import PurePosixPath
from urllib.parse import urlencode

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.claude_link import ASK, FireFailed, fire
from ..core.errors import NoteError
from ..core.vault import Agent
from .issue_view import done_day
from .links import note_url

CSS = """
.kc{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin:0 0 12px}
.kc .ktop{display:flex;gap:12px;justify-content:space-between;align-items:baseline;font-size:13.5px;color:var(--mut)}
.kc h3{margin:4px 0 10px;font-size:17px;line-height:1.45}.kc dl{display:grid;grid-template-columns:44px minmax(0,1fr);gap:6px 12px;margin:0;font-size:15px;line-height:1.6}
.kc dt{color:var(--mut)}.kc dd{margin:0;overflow-wrap:anywhere}
.ka{display:flex;align-items:center;gap:16px;margin:14px 0 0;flex-wrap:wrap}.ka .go{border:0;border-radius:9px;background:var(--acc);color:var(--acc-fg);
font:inherit;font-size:15px;font-weight:600;padding:9px 16px;cursor:pointer}.ka .no{border:0;background:none;font:inherit;font-size:14.5px;color:var(--mut);padding:9px 0;cursor:pointer}
.ks{margin:12px 0 0;font-size:14.5px;line-height:1.6;color:var(--mut)}.ks b{color:var(--fg);font-weight:600}.kq{margin:12px 0 0}
.kq textarea{display:block;width:100%;box-sizing:border-box;margin:8px 0;border:1px solid var(--line);border-radius:8px;padding:8px 10px;background:var(--bg);color:inherit;font:inherit;font-size:13px;line-height:1.5}
.kn{border-top:1px solid var(--line);margin:16px 0 0;padding:14px 0 0;font-size:15px}.kn>p:first-child{margin:0}
@media(max-width:600px){.cats{gap:0}.cats a{padding:10px 7px;font-size:14px}}
"""
SHOW = 20


def _acts(c: dict, csrf: str, back: str) -> str:
    """정리 상태와 버튼."""
    e = html.escape
    run = c["run"]
    state = run["state"] if run else ""
    watch = f' · <a href="{e(run["url"])}" target="_blank" rel="noopener noreferrer">Claude에서 보기</a>' if run and run.get("url") else ""
    if state == "running":
        where = "이 목록에서 빠져요" if not back else "여기에 지식 노트가 나와요"
        return f'<p class="ks" role="status"><b>내 Claude가 정리하고 있어요.</b> 끝나면 {where}{watch}</p>'
    top = ""
    if state in ("ask", "failed"):
        qid = f"kq{c['number']}"
        why = (f'<p class="ks">{e(run["error"] or "Claude가 아직 끝내지 못했어요.")}{watch}</p>' if state == "failed" else "")
        tip = ('' if state == "failed" else '<p class="tiny"><a href="/notes/settings?at=claude#claude">내 Claude를 연결하면</a> '
               '붙여 넣지 않아도 바로 정리해요.</p>')
        top = (f'{why}<div class="kq"><b>요청문을 AI에 붙여 넣어 주세요.</b><textarea id="{qid}" readonly rows="3" aria-label="요청문">'
               f'{e(ASK.format(n="#" + str(run["inbox"])))}</textarea><button type="button" class="gh" data-cpfrom="{qid}">요청문 복사</button>{tip}</div>')
    label = {"": "지식 노트로 정리", "failed": "다시 정리", "ask": "내 Claude로 정리"}[state]
    go = f'<button class="go" name="do" value="tidy">{label}</button>' if state != "ask" or c.get("linked") else ""
    return (f'{top}<form class="ka" method="post" action="/review/knowledge"><input type="hidden" name="csrf" value="{csrf}">'
            f'<input type="hidden" name="n" value="{c["number"]}">' + (f'<input type="hidden" name="back" value="{e(back)}">' if back else "")
            + f'{go}<button class="no" name="do" value="skip">남기지 않음</button></form>')


def tab(vault, csrf: str, linked: bool) -> str:
    """승인 화면의 '지식 후보' 목록."""
    e, out = html.escape, []
    items = vault.knowledge_candidates(similar=True)
    for c in items[:SHOW]:
        near = c["similar"]
        same = (f'<p class="ks">비슷한 지식 노트: <a href="{note_url(vault, near["path"])}">#{near["number"]} {e(near["title"])}</a></p>' if near else "")
        fix = f'<dt>해결</dt><dd>{e(c["fix"])}</dd>' if c["fix"] else ""
        out.append(f'<section class="kc"><div class="ktop"><span>#{c["number"]} · {e(done_day(c["completed"]))}</span>'
                   f'<a href="{note_url(vault, c["path"])}">노트 보기</a></div><h3>{e(c["title"])}</h3>'
                   f'<dl><dt>원인</dt><dd>{e(c["cause"])}</dd>{fix}</dl>{same}{_acts({**c, "linked": linked}, csrf, "")}</section>')
    if len(items) > SHOW:
        out.append(f'<p class="tiny">나머지 {len(items) - SHOW}건은 위의 것을 처리하면 이어서 나와요.</p>')
    return "".join(out)


def _name(vault, path: str) -> str:
    no = (vault.index.get_meta(path) or {}).get("number")
    return (f"#{no} " if no else "") + PurePosixPath(path).stem


def strip(vault, path: str, csrf: str, linked: bool) -> str:
    """끝난 요청·장애 노트의 맨 위 카드 아래쪽."""
    k = vault.knowledge_of(path)
    if not k:
        return ""
    if "made" in k:
        links = ", ".join(f'<a href="{note_url(vault, p)}">{html.escape(_name(vault, p))}</a>' for p in k["made"])
        return f'<div class="kn"><p>지식 노트: {links}</p></div>'
    lead = "" if k["run"] else "<p>다음에 또 쓸 내용이면 지식 노트로 남겨 두세요.</p>"
    return f'<div class="kn">{lead}{_acts({**k, "linked": linked}, csrf, vault.ref_of(path))}</div>'


def notice(q, csrf: str) -> str:
    """'남기지 않음' 뒤의 되돌리기."""
    n = q.get("kskip", "")
    if not n.isdigit():
        return ""
    return (f'<div class="flash undo" role="status"><span>#{n}은 지식으로 남기지 않아요.</span><form method="post" action="/review/knowledge">'
            f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="n" value="{n}">'
            '<button class="link" name="do" value="undo">되돌리기</button></form></div>')


def tidy(accounts, vault, username: str, number: str) -> None:
    """수집함 노트를 만들고 누른 회원의 Claude를 실행한다."""
    acc = accounts.claude(username)
    inbox = vault.knowledge_start(Agent(username, "full"), number, auto=bool(acc))
    if not acc or not inbox:
        return
    url = error = ""
    vault.work_start(username, inbox, [number])
    try:
        url = fire(acc["routine"], acc["token"], f"#{inbox}")
    except FireFailed as e:
        error = str(e)
    vault.knowledge_ran(number, url, error)
    vault.work_end(inbox) if error else vault.work_url(inbox, url)
    accounts.claude_ran(username, error)


async def act(review, request: Request, sid: str) -> Response:
    user = review._user(request)
    if not user:
        return RedirectResponse("/review", status_code=303)
    vault, form = review.vault_for(user), await request.form()
    n, do, q = str(form.get("n", "")), str(form.get("do", "")), {}
    back = str(form.get("back", ""))
    try:
        if not review._check_csrf(sid, form) or not n.isdigit():
            raise NoteError("bad_request", "요청이 만료됐습니다. 다시 시도해 주세요.")
        if do == "tidy":
            await run_in_threadpool(tidy, review.accounts, vault, user.username, n)
        elif do in ("skip", "undo"):
            await run_in_threadpool(vault.knowledge_skip, Agent(user.username, "full"), n, do == "skip")
            q = {"kskip": n} if do == "skip" else {}
    except NoteError as e:
        q = {"err": e.message}
    if back and "kskip" not in q:
        try:
            url = note_url(vault, vault.path_of_ref(back))
            return RedirectResponse(url + (f"?{urlencode(q)}" if q else ""), status_code=303)
        except NoteError:
            pass
    return RedirectResponse(f"/review?{urlencode({'tab': 'know', **q})}", status_code=303)
