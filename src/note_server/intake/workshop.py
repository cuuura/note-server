"""비밀 작업실(/collect/secret). 사람이 비밀 노트(80-private)를 웹에서 고친다.

- 수집 처리기 안에 둔다. 비밀 노트 폴더에 쓰는 컨테이너는 이것 하나이고, 노트 서버(MCP·웹 보기)는 계속 읽기 전용이다.
- 검토자(사람) 계정만, 자기 공간의 비밀 노트만. AI용 계정은 수집 로그인부터 막힌다.
- 값을 지우거나 바꾸면 옛 값(old_<종류>)으로 남겨 계속 가린다. 값이 남은 노트는 지울 수 없다(합치기만).
- 바꾸기 전 내용은 버전으로 남고(.versions), 변경 기록(.changes.jsonl)에는 값을 적지 않는다.
- 이름을 바꾸거나 합치면 볼트의 링크도 새 이름으로 고친다.
- 응답은 모두 no-store(기기·프록시에 사본을 남기지 않음).
"""

from __future__ import annotations

import difflib
import functools
import hmac
import html
import json
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
)

from ..core.errors import NoteError
from ..core.note import version_hash
from ..core.schema import META, PRIVATE
from ..gateway.secret_lock import unlock_url
from ..masking.llm import EDIT_LIMIT, CheckFailed, interactive
from ..masking.mask import DICT_KINDS, Masker, norm
from ..masking.private import EXCLUDE, OLD, RESERVED, UNSORTED, _code, _vals


def _part(request: Request) -> bool:
    """화면을 옮기지 않고 스크립트가 보낸 요청인가. 결과를 JSON으로 돌려준다."""
    return request.headers.get("X-Part") == "1"


def _locked(json_reply: bool = False):
    """비밀 노트 열 때 인증(설정 › 로그인 보안)을 켠 사람은 인증한 뒤에만. 인증 화면은 창구(/review/unlock)가 띄운다."""
    def deco(fn):
        @functools.wraps(fn)
        async def run(self, request: Request) -> Response:
            from .app import _sid
            user = self._ws_user(request)
            if user and user.secret_lock:
                sid = _sid(self.accounts, request)
                if not self.accounts.secret_left(sid, user):
                    if json_reply or _part(request):
                        return JSONResponse({"error": "비밀 노트 인증 시간이 지났어요. 새 탭에서 인증한 뒤 다시 눌러 주세요.",
                                             "unlock": unlock_url("/collect/secret")}, status_code=423)
                    here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
                    return RedirectResponse(unlock_url(here if request.method == "GET" else "/collect/secret"),
                                            status_code=303)
                self.accounts.touch_secret(sid, user.username)
            return await fn(self, request)
        return run
    return deco


KIND_KO = {"ip": "IP", "account": "계정", "password": "비밀번호", "id": "고유식별정보", "key": "키·인증서",
           "conn": "접속 문자열", "other": "기타"}
_ACTIONS = ("rename", "merge", "delete", "restore", "move", "declassify", "unexclude", "ignore", "confirm", "plain")
EXC_SHOWN = 100  # '비밀 아님으로 뺀 값'에서 한 번에 보이는 줄 수
NEW_NOTE = "+new"  # 비밀 노트 고르는 칸에서 '새 비밀 노트'를 고른 값


def _q(title: str) -> str:
    return "/collect/secret/edit?t=" + quote(title, safe="")


def _esc(s: object) -> str:
    return html.escape(str(s), quote=True)


WS_CSS = """<style>
.ws-list{list-style:none;padding:0;margin:0;display:flex;flex-direction:column;gap:8px}
.ws-list a{display:flex;gap:10px;align-items:center;padding:12px 14px;border:1px solid var(--line);border-radius:10px;
background:var(--card);color:inherit;text-decoration:none}.ws-list a:hover{border-color:var(--acc)}
.ws-list .n{flex:1;font-weight:600}.ws-list small{color:var(--mut)}
.ws-sec{margin:22px 0}.ws-sec h2{font-size:16px;margin:0 0 8px}
.ws-vals{width:100%;border-collapse:collapse}.ws-vals td,.ws-vals th{padding:6px 4px;border-bottom:1px solid var(--line);
text-align:left;vertical-align:middle;font-size:14px}.ws-vals input,.ws-vals select,.ws-form input,.ws-form select{
padding:7px 9px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:inherit;font:inherit;
font-size:14px;width:100%;box-sizing:border-box}.ws-vals td.k{width:8.5em}.ws-vals td.b{width:1%;white-space:nowrap}
@media(max-width:600px){.ws-vals thead{display:none}.ws-vals tr{display:flex;flex-wrap:wrap;border-bottom:1px solid var(--line)}
.ws-vals td{border:0}.ws-vals td.k{width:7em}.ws-vals td:nth-child(2){flex:1;min-width:0}.ws-vals td.b{width:100%}}
.ws-vals tr.new td{background:var(--ok-bg)}.ws-vals tr.gone{opacity:.5}.ws-vals tr.gone input{text-decoration:line-through}
.ws-old{color:var(--mut);font-size:13px;margin:8px 0 0}.ws-old code{filter:blur(4px)}.ws-old.show code{filter:none}
.ws-row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.ws-row>*{flex:0 0 auto}.ws-row .grow{flex:1 1 12em}
.ws-form{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:6px 0}.ws-form input,.ws-form select{width:auto;flex:1 1 12em}
.ws-log{list-style:none;padding:0;margin:0;font-size:13px;color:var(--mut)}.ws-log li{padding:4px 0;border-bottom:1px dashed var(--line)}
#ws-form.busy .pri{opacity:.6;pointer-events:none}#ws-form .wsdot{display:none;color:var(--draft-fg);font-size:16px;vertical-align:middle}#ws-form.dirty .wsdot{display:inline}
#sedit{background:var(--card);border-radius:10px;position:relative;z-index:0}#sedit .toastui-editor-defaultUI{border-color:var(--line);border-radius:10px}
.ws-hint{font-size:12px;color:var(--mut);margin:4px 0 10px}
.ws-diff{font:13px/1.5 ui-monospace,monospace;border:1px solid var(--line);border-radius:8px;padding:6px 0;
background:var(--card);overflow-x:auto;white-space:pre}.ws-diff div{padding:0 10px}.ws-diff .add{background:var(--ok-bg)}
.ws-diff .del{background:#fde7e4;color:#9f1f13}.ws-diff .hunk{color:var(--mut)}.ws-ai-warn{color:#9f1f13;font-size:13px;margin:4px 0}
#ws-ai textarea{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid var(--line);border-radius:8px;
background:var(--card);color:inherit;font:inherit;font-size:14px}.ws-ai-sum{font-weight:600;margin:10px 0 4px}
.ws-ask-a{white-space:pre-wrap;padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:var(--card);margin:8px 0}
.ws-ask-a .v{filter:blur(4px);cursor:pointer;background:var(--ok-bg);border-radius:4px;padding:0 3px}.ws-ask-a .v.on{filter:none}
.ws-ask-a .v.bad{background:#fde7e4;color:#9f1f13;text-decoration:underline wavy}.ws-ask-n a{margin-right:10px}
.ws-exc{padding:8px 0;border-bottom:1px solid var(--line)}.ws-exc input[hidden]{display:none}.ws-exc .grow{flex:1 1 100%;overflow-wrap:anywhere}
.ws-exc.done>:not(.grow):not(.ws-res){display:none}.ws-res{flex:1 1 100%;margin:0;font-size:13px;color:var(--ok-fg,var(--mut))}.ws-res.err{color:#9f1f13}
.ws-chk{padding:12px 14px;margin:0 0 8px;border:1px solid var(--line);border-radius:10px;background:var(--card)}
.ws-chk .grow{flex:1 1 100%;overflow-wrap:anywhere}.ws-chk .grow small{display:block;color:var(--mut)}.ws-chk label{flex:1 1 11em;font-size:12px;color:var(--mut)}
.ws-chk label>*{display:block;width:100%!important;margin-top:2px}.ws-chk label[hidden]{display:none}.ws-chk.done>:not(.grow):not(.ws-res){display:none}
#ws-check mark{background:var(--ok-bg);color:inherit;border-radius:4px;padding:0 3px}
.ws-seen{margin-top:12px}.ws-seen[hidden]{display:none}.ws-seen>summary{color:var(--mut);font-size:13px}
.ws-blur{filter:blur(4px)}.ws-blur:hover,.ws-blur:focus{filter:none}#ws-decl{padding:10px;border:1px solid var(--line);border-radius:10px}#ws-decl[hidden],#ws-move[hidden]{display:none}
</style>"""


def apply_edits(body: str, values: list[tuple[str, str]], items: list[dict]) -> dict:
    """로컬 AI의 편집 목록을 본문·값에 얹는다. 잘못된 항목(없는 줄·종류)은 버리고 알린다.

    돌려줌: body, values, new(새 값의 (종류, 값, 설명)), summary, skipped, gone(사라지는 값 수).
    """
    lines = body.splitlines()
    n = len(lines)
    repl: dict[int, str] = {}
    dels: set[int] = set()
    ins: dict[int, list[str]] = {}
    vals = list(values)
    new: list[tuple[str, str, str]] = []
    summary, skipped = "", 0
    for it in items:
        op = it.get("op")
        line = it.get("line")
        text = str(it.get("text", ""))
        if op == "note":
            summary = summary or text.strip()[:300]
        elif op in ("replace", "delete") and isinstance(line, int) and 1 <= line <= n:
            if op == "delete":
                dels.add(line)
            else:
                repl[line] = text.rstrip("\n")
        elif op == "insert_after" and isinstance(line, int) and 0 <= line <= n:
            ins.setdefault(line, []).extend(text.rstrip("\n").split("\n"))
        elif op == "add_value" and it.get("kind") in DICT_KINDS and str(it.get("value", "")).strip():
            v = str(it["value"]).strip()
            if all(norm(v) != norm(x) for _, x in vals):
                vals.append((it["kind"], v))
                new.append((it["kind"], v, str(it.get("label", "")).strip()[:60]))
        elif op == "remove_value" and str(it.get("value", "")).strip():
            v = norm(str(it["value"]))
            before = len(vals)
            vals = [(k, x) for k, x in vals if norm(x) != v]
            skipped += before == len(vals)
        else:
            skipped += 1
    out = list(ins.get(0, []))
    for i, ln in enumerate(lines, 1):
        if i not in dels:
            out.append(repl.get(i, ln))
        out.extend(ins.get(i, []))
    new_body = "\n".join(out)
    kept = {norm(x) for _, x in vals}
    gone = [x for _, x in values if norm(x) not in kept]
    return {"body": new_body, "values": vals, "new": new, "summary": summary, "skipped": skipped, "gone": len(gone)}


def diff_html(old: str, new: str) -> str:
    rows = []
    for ln in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=1):
        if ln.startswith(("---", "+++")):
            continue
        cls = "add" if ln.startswith("+") else "del" if ln.startswith("-") else "hunk" if ln.startswith("@@") else ""
        if cls == "hunk":
            rows.append('<div class="hunk">…</div>')
        else:
            rows.append(f'<div class="{cls}"><b>{"+" if cls == "add" else "−" if cls == "del" else " "}</b> {_esc(ln[1:])}</div>')
    return "".join(rows) or '<div class="hunk">본문은 그대로예요.</div>'


_WORD = re.compile(r"[\w.@:-]{2,}")
_JOSA = re.compile(r"(은|는|이|가|을|를|의|에|에서|로|으로|와|과|도|만|이랑|랑|하고|좀)$")
_CODE = re.compile(r"`+([^`\n]+?)`+")
_COMMON = {"비밀번호", "계정", "접속", "정보", "노트", "주소", "뭐였지", "뭐야", "알려줘", "알려", "어디", "무엇"}


def question_words(q: str) -> list[str]:
    """질문에서 찾을 낱말(조사 떼기). 너무 흔한 말은 뺀다."""
    out = []
    for w in _WORD.findall(q.lower()):
        w = _JOSA.sub("", w)
        if len(w) >= 2 and w not in _COMMON and w not in out:
            out.append(w)
    return out


def answer_values(answer: str, known: list[str]) -> list[str]:
    """답에 든 값(형식으로 보이는 값, `코드` 속 값, 사전 값). 화면에서 가리고, 노트에 있는지 대조한다."""
    m = Masker([])
    m.mask(answer)
    vals = {v for _, v in m.mapping.values()}
    vals |= {x.strip() for x in _CODE.findall(answer) if x.strip()}
    low = answer.lower()
    vals = {v for v in vals if re.search(r"[A-Za-z0-9]", v)}  # '지금' 같은 우리말 낱말은 값이 아니다
    vals |= {k for k in known if len(k) >= 3 and k.lower() in low}
    return sorted(vals, key=len, reverse=True)


class SecretWorkshop:
    """IntakeApp에 섞어 쓴다(self.private, self.accounts, self.vault, self.flow, self.raw, self._page)."""

    # --- 공통 ---
    def _ws_user(self, request: Request):
        user = self._user(request)
        return user if user and user.reviewer else None

    def _ws_page(self, body: str, sid: str, status: int = 200) -> Response:
        head = ('<link rel="stylesheet" href="/notes/static/toastui-editor.css">' if 'id="sedit"' in body else "")
        return self._page(WS_CSS + head + body, status=status, sid=sid, title="비밀 작업실", styles_self=True)

    # --- 목록 ---
    @_locked()
    async def ws_index(self, request: Request) -> Response:
        from .app import _csrf, _sid
        user = self._ws_user(request)
        if not user:
            return self._login()
        sid = _sid(self.accounts, request)
        q = request.query_params.get("q", "").strip().lower()
        rows = sorted(self.private.listing(), key=lambda r: (r["reserved"], r["title"]))
        items = []
        for r in rows:
            if r["title"] == EXCLUDE or (q and q not in r["title"].lower()):
                continue
            kind = "핵심 로직" if r["kind"] == "logic" else ("임시함" if r["title"] == UNSORTED else "접속 정보")
            when = datetime.fromtimestamp(r["mtime"], self.tz).strftime("%Y-%m-%d %H:%M")
            cnt = "" if r["kind"] == "logic" else f" · 값 {r['count']}개"
            items.append(f'<li><a href="{_esc(_q(r["title"]))}"><span class="n">{_esc(r["title"])}</span>'
                         f'<small>{kind}{cnt} · {when}</small></a></li>')
        exc_html = self._ws_excluded(_csrf(sid), [r["title"] for r in rows if r["kind"] != "logic" and not r["reserved"]],
                                     opened=bool(request.query_params.get("ignored")))
        check_html = self._ws_check(_csrf(sid), [r["title"] for r in rows if r["kind"] != "logic" and not r["reserved"]])
        notice = ""
        if request.query_params.get("deleted"):
            notice = '<p class="flash">빈 비밀 노트를 지웠어요.</p>'
        body = (f'<div class="phead"><h1 class="title">비밀 작업실</h1></div>'
                '<p class="lead">비밀 노트를 직접 고치는 곳이에요. 여기서 고친 내용은 AI에게 가지 않아요. '
                '지우거나 바꾼 값은 옛 값으로 남아 계속 가려지고, 바꾸기 전 내용은 버전으로 남아요.</p>'
                f'{notice}{check_html}'
                + (f'<section class="ws-sec" id="ws-ask" data-csrf="{_csrf(sid)}"><h2>로컬 AI에게 묻기</h2>'
                   '<form class="ws-form" id="ws-ask-f"><input id="ws-ask-q" maxlength="1000" '
                   'placeholder="예: B사 VPN 계정 뭐였지? / A사 학사 DB 접속 정보 알려 줘" aria-label="질문">'
                   '<button class="pri">묻기</button></form>'
                   '<p class="ws-hint" id="ws-ask-st">집 안 PC의 로컬 AI에게만 물어요. 질문과 답은 저장하지 않아요.</p>'
                   '<div id="ws-ask-out" hidden><p class="ws-ask-a"></p><ul class="ws-ai-warn"></ul>'
                   '<p class="ws-ask-n"></p></div></section>' if self.checker is not None else "")
                + '<form class="ws-form" method="get" action="/collect/secret">'
                f'<input type="search" name="q" value="{_esc(q)}" placeholder="비밀 노트 이름 검색" aria-label="검색">'
                '<button class="gh">찾기</button></form>'
                + (f'<ul class="ws-list">{"".join(items)}</ul>' if items else '<p class="empty">비밀 노트가 없어요.</p>')
                + exc_html
                + '<section class="ws-sec"><h2>새 비밀 노트</h2>'
                f'<form class="ws-form" method="post" action="/collect/secret/new"><input type="hidden" name="csrf" value="{_csrf(sid)}">'
                '<input name="title" placeholder="예: A사 운영 WAS (값은 넣지 마세요)" required maxlength="40">'
                '<select name="kind"><option value="secret">접속 정보</option><option value="logic">핵심 로직</option></select>'
                '<button class="pri">만들기</button></form>'
                '<p class="ws-hint">이름은 AI에게 보이는 링크 제목이 돼요. IP·계정 같은 값은 넣을 수 없어요.</p></section>'
                '<p class="foot"><a href="/collect">← 새로 넣기</a></p>'
                '<script src="/collect/secret.js" defer></script>')
        return self._ws_page(body, sid)

    def _ws_check(self, csrf: str, notes: list[str]) -> str:
        """'확인 필요': 로컬 AI도 무엇인지 모른 값. 분류·이름·비밀 노트를 정하거나 비밀 아님을 누른다."""
        rows = self.private.asks()
        if not rows:
            return ""

        def card(r: dict) -> str:
            home = r["home"] or r["note"]
            names = [*([home] if home in RESERVED else []), *notes]
            fresh = bool(home) and home not in names
            sel = NEW_NOTE if fresh or not home else home
            opts = ("".join(f'<option{" selected" if n == sel else ""}>{_esc(n)}</option>' for n in names)
                    + f'<option value="{NEW_NOTE}"{" selected" if sel == NEW_NOTE else ""}>+ 새 비밀 노트</option>')
            kinds = "".join(f'<option value="{k}"{" selected" if k == r["kind"] else ""}>{_esc(KIND_KO[k])}</option>' for k in DICT_KINDS)
            line = _esc(r["line"]).replace(_esc(r["value"]), f'<mark>{_esc(r["value"])}</mark>')
            src = f'{_esc(r["source"])} · ' if r["source"] else ""
            guess = " · 채워 둔 것은 로컬 AI의 추측이에요" if r["label"] or r["kind"] != "other" else ""
            return ('<form class="ws-form ws-chk" method="post" action="/collect/secret/action">'
                    f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="id" value="{_esc(r["id"])}">'
                    f'<span class="grow"><b><code>{_esc(r["value"])}</code></b> {line}<small>{src}{_esc(r["at"])}{guess}</small></span>'
                    f'<label>분류<select name="kind">{kinds}</select></label>'
                    f'<label>이름<input name="label" maxlength="60" autocomplete="off" value="{_esc(r["label"])}" placeholder="예: 개발 DB 포트"></label>'
                    f'<label>비밀 노트<select name="into">{opts}</select></label>'
                    f'<label{"" if sel == NEW_NOTE else " hidden"}>새 비밀 노트 이름<input name="new" maxlength="40" autocomplete="off" '
                    f'value="{_esc(home) if fresh else ""}" placeholder="예: A사 운영 WAS"></label>'
                    '<span class="ws-row"><button class="pri" name="op" value="confirm">저장</button>'
                    '<button class="gh" name="op" value="plain" formnovalidate>비밀 아님</button></span></form>')

        return (f'<section class="ws-sec" id="ws-check"><h2>확인 필요 <small style="font-weight:400;color:var(--mut)">'
                f'<span id="ws-chk-n">{len(rows)}</span>개</small></h2>'
                '<p class="ws-hint">무슨 값인지 몰라 가려만 둔 값이에요. 그대로 두면 계속 가려져요. '
                '저장한 값은 AI가 바꾸지 못해요.</p>' + "".join(card(r) for r in rows[::-1]) + "</section>")

    def _ws_exc_reply(self, into: str = "") -> Response:
        """'비밀 아님으로 뺀 값'에서 누른 결과: 남은 수와, 비밀로 돌렸으면 넣은 노트."""
        done = self.private.reviewed_values()
        vals = [norm(v) for v, _ in self.private.excluded_values()]
        seen = sum(v in done for v in vals)
        return JSONResponse({"ok": True, "left": len(vals) - seen, "seen": seen, "note": into, "url": _q(into) if into else ""},
                            headers={"Cache-Control": "no-store"})

    def _ws_excluded(self, csrf: str, notes: list[str], opened: bool = False) -> str:
        """'비밀 아님으로 뺀 값': 아직 확인하지 않은 값(다시 비밀로·무시)과, 사람이 확인한 값(접어 둠)."""
        exc = self.private.excluded_values()
        if not exc:
            return ""
        done = self.private.reviewed_values()
        opts = "".join(f"<option>{_esc(n)}</option>" for n in notes) + f'<option value="{NEW_NOTE}">+ 새 비밀 노트</option>'

        def row(v: str, why: str, seen: bool) -> str:
            guess = "ip" if re.fullmatch(r"[\d.]{7,15}", v) else "account"  # 뺄 때 종류를 남기지 않아 흔한 쪽을 먼저 보인다
            kinds = "".join(f'<option value="{k}"{" selected" if k == guess else ""}>{_esc(KIND_KO[k])}</option>' for k in DICT_KINDS)
            return ('<form class="ws-form ws-exc" method="post" action="/collect/secret/action">'
                    f'<input type="hidden" name="csrf" value="{csrf}">'
                    f'<input type="hidden" name="t" value="{_esc(EXCLUDE)}"><input type="hidden" name="value" value="{_esc(v)}">'
                    f'<span class="grow"><code class="ws-blur" tabindex="0">{_esc(v)}</code> <small style="color:var(--mut)">{_esc(why)}</small></span>'
                    f'<select name="kind" aria-label="종류">{kinds}</select><select name="into" aria-label="넣을 노트">{opts}</select>'
                    f'<input name="new" maxlength="40" autocomplete="off" aria-label="새 비밀 노트 이름" '
                    f'placeholder="새 이름 (예: A사 운영 WAS)"{" hidden" if notes else ""}>'
                    '<span class="ws-row"><button class="gh" name="op" value="unexclude">다시 비밀로</button>'
                    + ("" if seen else '<button class="gh" name="op" value="ignore" formnovalidate>무시</button>') + "</span></form>")

        todo = [(v, w) for v, w in exc if norm(v) not in done]
        seen = [(v, w) for v, w in exc if norm(v) in done]
        return (f'<section class="ws-sec" id="ws-exc"><details{" open" if opened else ""}><summary><b>비밀 아님으로 뺀 값</b> '
                f'<small style="color:var(--mut)">확인할 값 <span id="ws-left">{len(todo)}</span>개</small></summary>'
                '<p class="ws-hint">비밀이면 다시 비밀로 돌리고, 아니면 무시하세요. 돌린 값은 AI가 다시 빼지 못해요.</p>'
                + (f'<p class="ws-hint">최근 {EXC_SHOWN}개만 보여요. 다 처리하면 나머지가 이어서 나와요.</p>' if len(todo) > EXC_SHOWN else "")
                + "".join(row(v, w, False) for v, w in todo[-EXC_SHOWN:][::-1])
                + f'<p class="ws-hint" id="ws-none"{" hidden" if todo else ""}>확인할 값이 없어요.</p>'
                f'<details class="ws-seen"{"" if seen else " hidden"}><summary>무시한 값 <span id="ws-seen-n">{len(seen)}</span>개</summary>'
                + "".join(row(v, w, True) for v, w in seen[-EXC_SHOWN:][::-1]) + "</details>"
                + '</details></section>')

    @_locked()
    async def ws_new(self, request: Request) -> Response:
        from .app import _csrf, _sid
        user = self._ws_user(request)
        if not user:
            return RedirectResponse("/collect/secret", status_code=303)
        sid = _sid(self.accounts, request)
        form = await request.form()
        if not hmac.compare_digest(str(form.get("csrf", "")), _csrf(sid)):
            return self._ws_page('<p class="flash err">요청이 만료됐어요. 다시 해 주세요.</p>'
                                 '<a href="/collect/secret">← 비밀 작업실</a>', sid, 400)
        try:
            t = self.private.create(user.username, str(form.get("title", "")), str(form.get("kind", "secret")))
        except NoteError as e:
            return self._ws_page(f'<p class="flash err">{_esc(e.message)}</p><a href="/collect/secret">← 비밀 작업실</a>',
                                 sid, 400)
        return RedirectResponse(_q(t), status_code=303)

    # --- 편집 화면 ---
    @_locked()
    async def ws_edit(self, request: Request) -> Response:
        from .app import _csrf, _sid
        user = self._ws_user(request)
        if not user:
            return self._login()
        sid = _sid(self.accounts, request)
        title = request.query_params.get("t", "")
        try:
            props, body, ver = self.private.load(title)
        except NoteError as e:
            now = self.private.moved_to(title)
            if now:  # 이름이 바뀌었거나 합쳐진 노트의 옛 주소
                return RedirectResponse(_q(now), status_code=303)
            return self._ws_page(f'<p class="flash err">{_esc(e.message)}</p><a href="/collect/secret">← 비밀 작업실</a>',
                                 sid, 404)
        if title == EXCLUDE:
            return self._ws_page('<p class="flash err">제외 목록은 여기서 고치지 않아요.</p>'
                                 '<a href="/collect/secret">← 비밀 작업실</a>', sid, 403)
        logic = props.get("type") == "logic"
        csrf = _csrf(sid)
        msg = {"renamed": "이름을 바꿨어요. 볼트의 링크도 새 이름으로 고쳤어요.",
               "merged": "합쳤어요. 볼트의 링크도 이 노트로 고쳤어요.",
               "restored": "그 버전으로 되돌렸어요. 그사이 생긴 값은 옛 값으로 남아 계속 가려져요.",
               "saved": "저장했어요.",
               "stale": "그사이 이름이 바뀐 노트예요. 방금 누른 작업은 하지 않았어요.",
               "moved": "값을 이 노트로 옮겼어요.",
               "ai": "로컬 AI 제안을 반영했어요. 잘못됐으면 아래 '이전 버전'에서 되돌릴 수 있어요.",
               "declassified": "비밀에서 뺐어요. 제외 목록에 이유와 함께 남았어요."}.get(request.query_params.get("ok", ""), "")
        rows = []
        if not logic:
            for k in DICT_KINDS:
                for v in _vals(props, k):
                    line = self.private.record_line(body, v)
                    rows.append(self._ws_row(k, v, line[2:].split(f": {_code(v)}", 1)[0] if line else ""))
        olds = [] if logic else [(k, v) for k in DICT_KINDS for v in _vals(props, OLD + k)]
        old_html = ""
        if olds:
            old_html = ('<p class="ws-old" id="ws-old">옛 값(계속 가림): '
                        + ", ".join(f'{_esc(KIND_KO[k])} <code>{_esc(v)}</code>' for k, v in olds)
                        + ' <button type="button" class="gh" id="ws-old-show">보기</button></p>')
        vals = "" if logic else (
            '<section class="ws-sec"><h2>값 <small style="font-weight:400;color:var(--mut)">(마스킹 사전)</small></h2>'
            '<table class="ws-vals"><thead><tr><th>분류</th><th>값과 이름</th><th></th></tr></thead>'
            f'<tbody id="ws-rows">{"".join(rows)}</tbody></table>'
            '<div class="ws-row" style="margin-top:8px"><button type="button" class="gh" id="ws-add">+ 값 추가</button>'
            '<button type="button" class="gh" id="ws-showall">모두 보기</button></div>'
            f'{old_html}<p class="ws-hint">값을 지우거나 바꾸면 옛 값으로 남아 수집물에 나와도 계속 가려져요. '
            '비밀이 아닌 값(일반 단어·제품 이름)이면 \'비밀 해제\'로 아예 뺄 수 있어요(이유를 적어야 하고 기록이 남아요). '
            '여기서 저장한 값은 사람이 확인한 값이라 로컬 AI가 비밀에서 빼지 못해요.</p>'
            # 비밀 해제 칸: 값 표 바로 아래. 바깥 폼(ws-decl-f)으로 보낸다(편집 폼 안에 폼을 둘 수 없어서)
            '<div id="ws-decl" class="ws-form" hidden>'
            + "".join(f'<input type="hidden" form="ws-decl-f" name="{n}" value="{_esc(v)}">'
                      for n, v in (("csrf", csrf), ("t", title), ("version", ver), ("op", "declassify")))
            + '<input type="hidden" form="ws-decl-f" name="value"><b class="ws-decl-what"></b>'
            '<input form="ws-decl-f" name="reason" required minlength="2" maxlength="200" '
            'placeholder="비밀이 아닌 이유 (예: 제품 이름이라 가릴 필요 없음)" aria-label="비밀 해제 이유">'
            '<button form="ws-decl-f" class="pri">비밀 해제</button><button type="button" class="gh ws-decl-no">취소</button>'
            '<span class="ws-hint" style="margin:0;flex-basis:100%">해제하면 이 값은 수집물에서 더는 가려지지 않고, '
            '다른 노트에 들어가도 링크로 바뀌지 않아요. 비밀 작업실 목록의 \'비밀 아님으로 뺀 값\'에서 되돌릴 수 있어요.</span>'
            '</div>'
            '<div id="ws-move" class="ws-form" hidden>'
            + "".join(f'<input type="hidden" form="ws-move-f" name="{n}" value="{_esc(v)}">'
                      for n, v in (("csrf", csrf), ("t", title), ("version", ver), ("op", "move")))
            + '<input type="hidden" form="ws-move-f" name="value"><b class="ws-move-what"></b>'
            '<input form="ws-move-f" name="into" required minlength="2" maxlength="40" list="ws-notes" autocomplete="off" '
            'placeholder="비밀 노트 이름 (예: B대학교 개발 서버)" aria-label="옮길 비밀 노트">'
            '<button form="ws-move-f" class="pri">옮기기</button><button type="button" class="gh ws-move-no">취소</button>'
            '<span class="ws-hint" style="margin:0;flex-basis:100%">없는 이름을 적으면 새로 만들어요.</span>'
            '</div></section>')
        others = [n for n in sorted(r["title"] for r in self.private.listing())
                  if n != title and n not in RESERVED
                  and (self.private.load(n)[0].get("type") == "logic") == logic]
        merge_opts = "".join(f"<option>{_esc(n)}</option>" for n in others)
        if vals:
            vals += f'<datalist id="ws-notes">{merge_opts}</datalist>'
        vers = self.private.versions(title)[:20]
        ver_items = "".join(
            f'<li>{_esc(s[:4])}-{_esc(s[4:6])}-{_esc(s[6:8])} {_esc(s[9:11])}:{_esc(s[11:13])}:{_esc(s[13:15])} '
            f'<form method="post" action="/collect/secret/action" style="display:inline">'
            f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="op" value="restore">'
            f'<input type="hidden" name="t" value="{_esc(title)}"><input type="hidden" name="version" value="{ver}">'
            f'<input type="hidden" name="stamp" value="{_esc(s)}"><button class="gh">이 버전으로 되돌리기</button></form></li>'
            for s in vers)
        log_items = "".join(
            f'<li>{_esc(r.get("t", ""))} · {_esc(r.get("user", ""))} · {_esc(r.get("action", ""))}'
            + (f' · {_esc(r["detail"])}' if r.get("detail") else "") + "</li>"
            for r in self.private.changes(title, 30))
        hidden = (f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="t" value="{_esc(title)}">'
                  f'<input type="hidden" name="version" value="{ver}">')
        manage = ""
        if title not in RESERVED:
            manage = ('<section class="ws-sec"><h2>관리</h2>'
                      f'<form class="ws-form" method="post" action="/collect/secret/action">{hidden}'
                      f'<input type="hidden" name="op" value="rename"><input name="new" value="{_esc(title)}" maxlength="40" '
                      'aria-label="새 이름"><button class="gh">이름 바꾸기</button></form>')
        if others and title != EXCLUDE and (title not in RESERVED or title == UNSORTED):
            manage = manage or '<section class="ws-sec"><h2>관리</h2>'
            manage += (f'<form class="ws-form" method="post" action="/collect/secret/action">{hidden}'
                       f'<input type="hidden" name="op" value="merge"><select name="into" aria-label="합칠 노트">{merge_opts}</select>'
                       '<button class="gh">이 노트로 합치기</button></form>'
                       '<p class="ws-hint">합치면 값(옛 값 포함)과 본문이 고른 노트로 옮겨지고 이 노트는 없어져요.</p>')
        if title not in RESERVED:
            manage += (f'<form class="ws-form" method="post" action="/collect/secret/action">{hidden}'
                       '<input type="hidden" name="op" value="delete"><button class="gh">이 노트 지우기</button>'
                       '<span class="ws-hint" style="margin:0">값이 하나도 없을 때만 지울 수 있어요.</span></form>')
        manage += "</section>" if manage else ""
        flash = f'<p class="flash">{_esc(msg)}</p>' if msg else ""
        main = (f'<form id="ws-form" data-title="{_esc(title)}" data-version="{ver}" data-csrf="{csrf}" '
                f'data-logic="{"1" if logic else ""}">'
                f'<div class="ws-row"><h1 class="title grow" style="margin:0">{_esc(title)} <span class="wsdot" '
                'title="저장하지 않은 변경">●</span></h1><a class="gh" href="/collect/secret">목록</a>'
                '<button class="pri" type="submit" data-key="Ctrl+S">저장</button></div>'
                f'<p class="ws-hint">{"핵심 로직: 본문이 곧 값이에요. 고치기 전 본문도 계속 가려져요." if logic else "접속 정보 노트"}'
                ' · Ctrl+S로 저장 · 이 화면은 기기에 사본을 남기지 않아요.</p>'
                f'{flash}<div id="ws-msg" class="flash" hidden></div>{vals}'
                '<section class="ws-sec"><h2>본문</h2>'
                f'<textarea id="sedit-src" hidden>{_esc(body)}</textarea><div id="sedit"></div></section>'
                + ('<section class="ws-sec" id="ws-ai"><h2>로컬 AI에게 시키기</h2>'
                   '<p class="ws-hint">집 안 PC의 로컬 AI에게만 보내요. 바깥 AI로는 가지 않아요. AI는 고칠 곳만 제안하고, '
                   '\'반영\'을 눌러야 저장돼요.</p>'
                   '<textarea id="ws-ai-q" rows="3" maxlength="2000" placeholder="예: 운영 WAS 관리자 비밀번호가 바뀌었어, 새 값은 … / '
                   '접속 정보를 표로 정리해 줘 / 이 SQL에 단계별 주석 달아 줘"></textarea>'
                   '<div class="ws-row" style="margin-top:6px"><button type="button" class="gh" id="ws-ai-go">제안 받기</button>'
                   '<span class="ws-hint" id="ws-ai-st" style="margin:0"></span></div>'
                   '<div id="ws-ai-out" hidden><p class="ws-ai-sum"></p><ul class="ws-ai-warn"></ul>'
                   '<p class="ws-ai-add"></p><div class="ws-diff"></div>'
                   '<div class="ws-row" style="margin-top:8px"><button type="button" class="pri" id="ws-ai-ok">반영</button>'
                   '<button type="button" class="gh" id="ws-ai-no">버리기</button></div></div></section>'
                   if self.checker is not None else "")
                + '</form>'
                '<form id="ws-decl-f" method="post" action="/collect/secret/action"></form>'
                '<form id="ws-move-f" method="post" action="/collect/secret/action"></form>'
                f'{manage}'
                + (f'<section class="ws-sec"><h2>이전 버전</h2><ul class="ws-log">{ver_items}</ul></section>' if ver_items else "")
                + (f'<section class="ws-sec"><h2>변경 기록</h2><ul class="ws-log">{log_items}</ul>'
                   '<p class="ws-hint">기록에는 값을 적지 않아요.</p></section>' if log_items else "")
                + '<script src="/notes/static/toastui-editor.js" defer></script>'
                  '<script src="/notes/static/note-edit.js" defer></script>'
                  '<script src="/collect/secret.js" defer></script>')
        return self._ws_page(main, sid)

    def _ws_row(self, kind: str, value: str, label: str = "") -> str:
        opts = "".join(f'<option value="{k}"{" selected" if k == kind else ""}>{_esc(KIND_KO[k])}</option>'
                       for k in DICT_KINDS)
        return (f'<tr data-orig="{_esc(value)}"><td class="k"><select aria-label="종류">{opts}</select></td>'
                f'<td><input type="password" value="{_esc(value)}" autocomplete="off" spellcheck="false" aria-label="값">'
                f'<input class="lb" value="{_esc(label)}" data-orig="{_esc(label)}" maxlength="60" autocomplete="off" '
                'placeholder="이름 (예: 운영 WAS 관리자 계정)" aria-label="이름" style="margin-top:4px"></td>'
                '<td class="b"><button type="button" class="gh ws-eye">보기</button> '
                '<button type="button" class="gh ws-del">지우기</button> '
                '<button type="button" class="gh ws-mv" title="다른 고객사·시스템의 값이면 맞는 비밀 노트로 옮깁니다">옮기기</button> '
                '<button type="button" class="gh ws-decl" title="비밀이 아닌 값이면 사전에서 아예 뺍니다">비밀 해제</button></td></tr>')

    async def ws_script(self, request: Request) -> Response:
        return Response(WORKSHOP_JS, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    # --- 저장(JSON) ---
    @_locked(json_reply=True)
    async def ws_save(self, request: Request) -> Response:
        from .app import _csrf, _sid
        user = self._ws_user(request)
        if not user:
            return JSONResponse({"error": "로그인이 풀렸어요. 다른 탭에서 다시 로그인한 뒤 저장해 주세요."}, status_code=401)
        sid = _sid(self.accounts, request)
        if not hmac.compare_digest(request.headers.get("X-CSRF", ""), _csrf(sid)):
            return JSONResponse({"error": "요청이 만료됐어요. 고친 내용을 복사해 두고 새로 고침해 주세요."}, status_code=403)
        try:
            d = json.loads(await request.body())
            title, version = str(d["title"]), str(d["version"])
            body = d.get("body")
            body = None if body is None else str(body)
            values = d.get("values")
            vals = None if values is None else [(str(k), str(v)) for k, v, *_ in values]
            new_lines = [(str(k), str(v), str(lb)) for k, v, lb in d.get("new", [])]
            labels = [(str(v), str(lb)) for v, lb in d.get("labels", [])]
            via_ai = d.get("via") == "ai"
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "잘못된 요청이에요."}, status_code=400)
        if title == EXCLUDE:
            return JSONResponse({"error": "제외 목록은 여기서 고치지 않아요."}, status_code=403)
        try:
            if body is None:
                body = self.private.load(title)[1]
            r = await run_in_threadpool(self.private.save, user.username, title, values=vals, body=body,
                                        expect=version, new_lines=new_lines, labels=labels,
                                        action="로컬 AI 제안 반영" if via_ai else "편집")
        except NoteError as e:
            code = {"conflict": 409, "not_found": 404}.get(e.code, 400)
            if e.code == "conflict":
                return JSONResponse({"error": e.message + " 고친 내용을 복사해 두고 새로 고침해서 다시 고쳐 주세요."},
                                    status_code=409)
            return JSONResponse({"error": e.message}, status_code=code)
        return JSONResponse({"ok": True, "url": _q(title) + ("&ok=ai" if via_ai else "&ok=saved"), "version": r["version"]},
                            headers={"Cache-Control": "no-store"})

    # --- 로컬 AI에게 시키기(제안만 받는다. 반영은 사람이 저장으로) ---
    @_locked(json_reply=True)
    async def ws_ai(self, request: Request) -> Response:
        from .app import _csrf, _sid
        user = self._ws_user(request)
        if not user:
            return JSONResponse({"error": "로그인이 풀렸어요."}, status_code=401)
        sid = _sid(self.accounts, request)
        if not hmac.compare_digest(request.headers.get("X-CSRF", ""), _csrf(sid)):
            return JSONResponse({"error": "요청이 만료됐어요. 새로 고침해 주세요."}, status_code=403)
        try:
            d = json.loads(await request.body())
            title, version, instruction = str(d["title"]), str(d["version"]), str(d["instruction"]).strip()
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "잘못된 요청이에요."}, status_code=400)
        if not instruction:
            return JSONResponse({"error": "무엇을 고칠지 적어 주세요."}, status_code=400)
        if self.checker is None:
            return JSONResponse({"error": "로컬 AI가 설정되지 않았어요(NOTE_LLM_URL). 바깥 AI로는 보내지 않아요."},
                                status_code=503)
        try:
            props, body, ver = self.private.load(title)
        except NoteError as e:
            return JSONResponse({"error": e.message}, status_code=404)
        if ver != version:
            return JSONResponse({"error": "편집을 연 뒤에 이 비밀 노트가 바뀌었어요. 새로 고침해 주세요."}, status_code=409)
        logic = props.get("type") == "logic"
        values = [] if logic else [(k, v) for k in DICT_KINDS for v in _vals(props, k)]
        if len(body) + sum(len(v) for _, v in values) > EDIT_LIMIT:
            return JSONResponse({"error": "노트가 길어서 로컬 AI가 한 번에 볼 수 없어요. 직접 고치거나 노트를 나눠 주세요."},
                                status_code=413)

        def run() -> list[dict]:
            with interactive():
                return self.checker.edit(instruction, body, values)

        try:
            items = await run_in_threadpool(run)
        except CheckFailed:
            return JSONResponse({"error": "로컬 AI가 응답하지 않아요(PC가 꺼져 있을 수 있어요). 바깥 AI로는 보내지 않았어요."},
                                status_code=503)
        r = apply_edits(body, values, items)
        warn = []
        if r["gone"]:
            warn.append(f"값 {r['gone']}개가 사전에서 빠져요(옛 값으로 남아 계속 가려져요).")
        if r["skipped"]:
            warn.append(f"로컬 AI가 낸 편집 {r['skipped']}개는 맞지 않아 버렸어요.")
        changed = r["body"] != body or r["values"] != values
        return JSONResponse({
            "ok": True, "changed": changed, "summary": r["summary"], "warn": warn,
            "diff": diff_html(body, r["body"]),
            "added": [[k, v, lb] for k, v, lb in r["new"]], "gone": r["gone"],
            "body": r["body"], "values": None if logic else [[k, v] for k, v in r["values"]],
        }, headers={"Cache-Control": "no-store"})

    # --- 로컬 AI에게 묻기(답만, 저장·기록 안 함) ---
    def _ws_candidates(self, question: str) -> tuple[list[str], list[str]]:
        """(낱말로 찾은 후보 노트 점수순, 모든 노트 이름)."""
        names, texts = [], {}
        for r in self.private.listing():
            if r["title"] == EXCLUDE:
                continue
            names.append(r["title"])
            texts[r["title"]] = self.private.load(r["title"])[1].lower()
        words = question_words(question)
        scored = []
        for n in names:
            t = n.lower()
            sc = sum(3 for w in words if w in t) + sum(1 for w in words if w in texts[n])
            if sc:
                scored.append((-sc, n))
        return [n for _, n in sorted(scored)], names

    def _ws_doc(self, title: str) -> str:
        props, body, _ = self.private.load(title)
        if props.get("type") == "logic":
            return "(핵심 로직)\n" + body
        vals = "\n".join(f"- {KIND_KO[k]}: {v}" for k in DICT_KINDS for v in _vals(props, k))
        olds = "\n".join(f"- 옛 {KIND_KO[k]}(지금은 안 씀): {v}" for k in DICT_KINDS for v in _vals(props, OLD + k))
        return "\n".join(x for x in ("값:\n" + vals if vals else "", olds, body.strip()) if x)

    @_locked(json_reply=True)
    async def ws_ask(self, request: Request) -> Response:
        from .app import _csrf, _sid
        user = self._ws_user(request)
        if not user:
            return JSONResponse({"error": "로그인이 풀렸어요."}, status_code=401)
        sid = _sid(self.accounts, request)
        if not hmac.compare_digest(request.headers.get("X-CSRF", ""), _csrf(sid)):
            return JSONResponse({"error": "요청이 만료됐어요. 새로 고침해 주세요."}, status_code=403)
        try:
            question = str(json.loads(await request.body())["question"]).strip()[:1000]
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "잘못된 요청이에요."}, status_code=400)
        if not question:
            return JSONResponse({"error": "무엇을 물을지 적어 주세요."}, status_code=400)
        if self.checker is None:
            return JSONResponse({"error": "로컬 AI가 설정되지 않았어요(NOTE_LLM_URL). 바깥 AI로는 보내지 않아요."},
                                status_code=503)

        def run() -> dict:
            cands, names = self._ws_candidates(question)
            if not names:
                return {"answer": "비밀 노트가 없어요.", "notes": [], "docs": []}
            with interactive():
                if len(cands) in (1, 2, 3):
                    picked = cands
                else:  # 낱말로 못 찾았거나 후보가 많으면 로컬 AI가 이름만 보고 고른다(값은 보내지 않는다)
                    pool = cands[:40] if cands else names[:200]
                    picked = self.checker.pick(question, pool) or cands[:3]
                if not picked:
                    return {"answer": "질문에 맞는 비밀 노트를 찾지 못했어요.", "notes": [], "docs": []}
                docs, size = [], 0
                for t in picked:
                    d = self._ws_doc(t)[:max(0, EDIT_LIMIT - size)]
                    if d:
                        docs.append((t, d))
                        size += len(d)
                answer, notes = self.checker.ask(question, docs)
                return {"answer": answer or "노트에서 찾지 못했어요.", "notes": notes, "docs": docs}

        try:
            r = await run_in_threadpool(run)
        except CheckFailed:
            return JSONResponse({"error": "로컬 AI가 응답하지 않아요(PC가 꺼져 있을 수 있어요). 바깥 AI로는 보내지 않았어요."},
                                status_code=503)
        used = [t for t, _ in r["docs"]]
        cited = [n for n in r["notes"] if n in used] or used
        source = "\n".join(f"{t}\n{d}" for t, d in r["docs"]).lower()
        known = []
        for t in used:
            props = self.private.load(t)[0]
            known += [v for k in DICT_KINDS for v in [*_vals(props, k), *_vals(props, OLD + k)]]
        vals = answer_values(r["answer"], known)
        bad = [v for v in vals if v.lower() not in source]
        warn = ["노트에 없는 값이 답에 있어요(로컬 AI가 지어냈을 수 있어요). 빨간 표시 값은 믿지 마세요."] if bad else []
        return JSONResponse({"ok": True, "answer": r["answer"], "values": vals, "bad": bad, "warn": warn,
                             "notes": [{"title": t, "url": _q(t)} for t in cited]},
                            headers={"Cache-Control": "no-store"})

    # --- 이름 바꾸기·합치기·지우기·되돌리기 ---
    @_locked()
    async def ws_action(self, request: Request) -> Response:
        from .app import _csrf, _sid
        user, part = self._ws_user(request), _part(request)
        if not user:
            if part:
                return JSONResponse({"error": "로그인이 풀렸어요. 새로 고침해서 다시 로그인해 주세요."}, status_code=401)
            return RedirectResponse("/collect/secret", status_code=303)
        sid = _sid(self.accounts, request)
        form = await request.form()
        title = str(form.get("t", ""))
        back = f'<a href="{_esc(_q(title))}">← 돌아가기</a>'
        if not hmac.compare_digest(str(form.get("csrf", "")), _csrf(sid)):
            if part:
                return JSONResponse({"error": "요청이 만료됐어요. 새로 고침한 뒤 다시 눌러 주세요."}, status_code=403)
            return self._ws_page(f'<p class="flash err">요청이 만료됐어요. 다시 해 주세요.</p>{back}', sid, 400)
        op, ver = str(form.get("op", "")), str(form.get("version", ""))
        if op not in _ACTIONS or (title == EXCLUDE and op not in ("unexclude", "ignore")):
            return self._ws_page(f'<p class="flash err">잘못된 요청이에요.</p>{back}', sid, 400)
        try:
            if op == "rename":
                new = await run_in_threadpool(self._ws_rename, user.username, title, str(form.get("new", "")), ver)
                return RedirectResponse(_q(new) + "&ok=renamed", status_code=303)
            if op == "merge":
                into = str(form.get("into", ""))
                into = await run_in_threadpool(self._ws_merge, user.username, title, into, ver)
                return RedirectResponse(_q(into) + "&ok=merged", status_code=303)
            if op == "delete":
                await run_in_threadpool(self._ws_delete, user.username, title, ver)
                return RedirectResponse("/collect/secret?deleted=1", status_code=303)
            if op == "move":
                into = await run_in_threadpool(self.private.relocate, user.username, title, str(form.get("value", "")),
                                               str(form.get("into", "")), ver)
                await run_in_threadpool(self._ws_reconcile)
                return RedirectResponse(_q(into) + "&ok=moved", status_code=303)
            if op == "declassify":
                await run_in_threadpool(self.private.declassify, user.username, title, str(form.get("value", "")),
                                        str(form.get("reason", "")))
                await run_in_threadpool(self._ws_reconcile)
                return RedirectResponse(_q(title) + "&ok=declassified", status_code=303)
            if op in ("confirm", "plain"):
                rid, into = str(form.get("id", "")), ""
                if op == "confirm":
                    fresh = str(form.get("into", "")) == NEW_NOTE
                    into = await run_in_threadpool(functools.partial(
                        self.private.settle_ask, user.username, rid, str(form.get("kind", "")), str(form.get("label", "")),
                        str(form.get("new", "")).strip() if fresh else str(form.get("into", "")), create=fresh))
                    self.sweep.again()  # 다른 노트에 있던 이 값도 이제 가린다
                else:
                    await run_in_threadpool(self.private.drop_ask, user.username, rid)
                await run_in_threadpool(self.sweep.settle)
                await run_in_threadpool(self._ws_reconcile)
                if part:
                    return JSONResponse({"ok": True, "left": len(self.private.asks()), "note": into, "url": _q(into) if into else ""},
                                        headers={"Cache-Control": "no-store"})
                return RedirectResponse("/collect/secret#ws-check", status_code=303)
            if op == "ignore":
                await run_in_threadpool(self.private.ignore, user.username, str(form.get("value", "")))
                if part:
                    return await run_in_threadpool(self._ws_exc_reply)
                return RedirectResponse("/collect/secret?ignored=1#ws-exc", status_code=303)
            if op == "unexclude":
                into = str(form.get("into", ""))
                fresh = into == NEW_NOTE
                into = await run_in_threadpool(functools.partial(
                    self.private.unexclude, user.username, str(form.get("value", "")),
                    str(form.get("new", "")).strip() if fresh else into, str(form.get("kind", "")), create=fresh))
                self.sweep.again()  # 이미 노트에 있던 이 값도 다시 가린다
                if part:
                    return await run_in_threadpool(self._ws_exc_reply, into)
                return RedirectResponse(_q(into) + "&ok=saved", status_code=303)
            await run_in_threadpool(self.private.restore_version, user.username, title, str(form.get("stamp", "")), ver)
            return RedirectResponse(_q(title) + "&ok=restored", status_code=303)
        except NoteError as e:
            if part:
                return JSONResponse({"error": e.message, "gone": e.code == "not_found"}, status_code=400)
            if e.code == "not_found" and not self.private.exists(title):
                # 링크를 고치는 동안 버튼을 또 누르면 옛 이름으로 다시 온다. 지금 노트로 보낸다
                now = self.private.moved_to(title)
                if now:
                    done = (op == "rename" and str(form.get("new", "")).strip() == now and "renamed"
                            or op == "merge" and str(form.get("into", "")) == now and "merged" or "stale")
                    return RedirectResponse(_q(now) + "&ok=" + done, status_code=303)
                back = '<a href="/collect/secret">← 비밀 작업실</a>'
            return self._ws_page(f'<p class="flash err">{_esc(e.message)}</p>{back}', sid,
                                 409 if e.code == "conflict" else 400)

    # 노트를 바꾸는 일과 링크 고치기를 한 번에 한다. 화면을 떠나 요청이 끊겨도 링크까지 고친다
    def _ws_rename(self, user: str, title: str, new: str, expect: str) -> str:
        t = self.private.rename(user, title, new, expect)
        if t != title:
            self._ws_relink()
        return t

    def _ws_merge(self, user: str, title: str, into: str, expect: str) -> str:
        t = self.private.merge(user, title, into, expect)["title"]
        self._ws_relink()
        return t

    def _ws_delete(self, user: str, title: str, expect: str) -> None:
        self.private.delete_empty(user, title, expect)
        self._ws_relink()

    def _ws_relink(self) -> int:
        """없어진 비밀 노트를 가리키는 링크를 지금 노트로 고치고, 가린 자리도 다시 맞춘다."""
        return self.flow.relink_moved() + self._ws_reconcile()

    def _ws_reconcile(self) -> int:
        """볼트의 가린 자리를 지금 비밀 노트에 다시 맞춘다. 실패해도 비밀 노트 변경은 끝난 일이라 화면은 이어 간다."""
        try:
            return self.flow.reconcile()
        except Exception as e:  # noqa: BLE001
            print(f"비밀 노트 링크 갱신 실패: {e}", flush=True)
            return 0


# 값 표(보기·지우기·추가)와 본문 편집기. 값은 기본으로 가려 둔다.
WORKSHOP_JS = r"""'use strict';
(function () {
  // 비밀 노트 인증 시간이 지났을 때(423): 고치던 내용을 잃지 않게 새 탭에서 인증한다
  function unlock(el, d) {
    if (!d.unlock) return;
    const a = document.createElement('a');
    a.href = d.unlock; a.target = '_blank'; a.rel = 'noopener'; a.textContent = '인증하기';
    el.append(' ', a);
  }
  // 로컬 AI에게 묻기(목록 화면): 답 속 값은 가려 두고 눌러야 보인다. 노트에 없는 값은 빨갛게.
  const ask = document.getElementById('ws-ask');
  if (ask) {
    const f = document.getElementById('ws-ask-f'), q = document.getElementById('ws-ask-q');
    const st = document.getElementById('ws-ask-st'), out = document.getElementById('ws-ask-out');
    let busyAsk = false;
    f.addEventListener('submit', async e => {
      e.preventDefault();
      if (busyAsk || !q.value.trim()) return;
      busyAsk = true; out.hidden = true; const t0 = Date.now();
      st.textContent = '로컬 AI가 찾는 중…';
      const tick = setInterval(() => { st.textContent = '로컬 AI가 찾는 중… ' + Math.floor((Date.now() - t0) / 1000) + '초'; }, 1000);
      try {
        const r = await fetch('/collect/secret/ask', {method: 'POST', credentials: 'same-origin',
          headers: {'Content-Type': 'application/json', 'X-CSRF': ask.dataset.csrf}, body: JSON.stringify({question: q.value})});
        const d = await r.json().catch(() => ({}));
        clearInterval(tick);
        if (!r.ok || !d.ok) { st.textContent = d.error || ('답을 받지 못했어요 (' + r.status + ')'); unlock(st, d); }
        else {
          st.textContent = '집 안 로컬 AI의 답이에요. 값은 눌러야 보여요. 질문과 답은 저장하지 않았어요.';
          const a = out.querySelector('.ws-ask-a'); a.textContent = '';
          let parts = [d.answer];
          for (const v of d.values) {
            const next = [];
            for (const p of parts) {
              if (typeof p !== 'string') { next.push(p); continue; }
              p.split(v).forEach((x, i) => { if (i) next.push({v}); if (x) next.push(x); });
            }
            parts = next;
          }
          for (const p of parts) {
            if (typeof p === 'string') { a.append(p); continue; }
            const bad = d.bad.includes(p.v);
            const sp = document.createElement('span'); sp.className = 'v' + (bad ? ' bad' : '');
            sp.textContent = p.v; sp.title = bad ? '노트에 없는 값' : '눌러서 보기';
            sp.addEventListener('click', () => sp.classList.toggle('on')); a.append(sp);
          }
          const w = out.querySelector('.ws-ai-warn'); w.textContent = '';
          d.warn.forEach(x => { const li = document.createElement('li'); li.textContent = x; w.append(li); });
          const n = out.querySelector('.ws-ask-n'); n.textContent = d.notes.length ? '근거: ' : '';
          d.notes.forEach(x => { const l = document.createElement('a'); l.href = x.url; l.textContent = x.title; n.append(l); });
          out.hidden = false;
        }
      } catch (err) { clearInterval(tick); st.textContent = '서버에 닿지 못했어요.'; }
      busyAsk = false;
    });
  }
  // 확인 필요: 누른 줄만 바꾼다
  document.querySelectorAll('form.ws-chk').forEach(f => {
    const into = f.querySelector('select[name=into]'), name = f.querySelector('input[name=new]');
    const sync = () => { name.parentElement.hidden = into.value !== '+new'; name.required = into.value === '+new'; };
    into.addEventListener('change', () => { sync(); if (name.required) name.focus(); });
    window.addEventListener('pageshow', sync); sync();
    f.addEventListener('submit', async e => {
      e.preventDefault();
      const btn = e.submitter || f.querySelector('.pri'), btns = [...f.querySelectorAll('button')];
      if (f.dataset.busy) return;
      f.dataset.busy = '1'; const data = new FormData(f), label = btn.textContent; data.set('op', btn.value);
      btns.forEach(b => { b.disabled = true; }); btn.textContent = '처리 중…';
      let d = {}, ok = false;
      try {
        const r = await fetch('/collect/secret/action', {method: 'POST', credentials: 'same-origin', headers: {'X-Part': '1'}, body: data});
        d = await r.json().catch(() => ({error: '처리하지 못했어요 (' + r.status + ').'})); ok = r.ok && d.ok;
      } catch (err) { d = {error: '서버에 닿지 못했어요. 다시 눌러 주세요.'}; }
      btn.textContent = label;
      if (!ok) { btns.forEach(b => { b.disabled = false; }); delete f.dataset.busy;
        const p = excNote(f, 'err'); p.textContent = d.error || '처리하지 못했어요.'; unlock(p, d); return; }
      document.getElementById('ws-chk-n').textContent = d.left;
      f.classList.add('done');
      const p = excNote(f);
      if (!d.note) { p.textContent = '비밀에서 뺐어요. 노트의 글자를 되살렸어요.'; return; }
      document.querySelectorAll('form.ws-chk select[name=into]').forEach(s => {
        if ([...s.options].some(o => o.value === d.note)) return;
        const o = document.createElement('option'); o.textContent = d.note; s.lastElementChild.before(o); });
      const a = document.createElement('a'); a.href = d.url; a.textContent = d.note; p.append('저장했어요: ', a);
    });
  });
  // 뺀 값을 넣을 노트로 '새 비밀 노트'를 고르면 이름 칸을 연다
  document.querySelectorAll('form.ws-exc').forEach(f => {
    const into = f.querySelector('select[name=into]'), name = f.querySelector('input[name=new]');
    const sync = () => { name.hidden = into.value !== '+new'; name.required = !name.hidden; };
    into.addEventListener('change', () => { sync(); if (!name.hidden) name.focus(); });
    window.addEventListener('pageshow', sync); sync();
    f.addEventListener('submit', e => { e.preventDefault(); excSend(f, e.submitter); });
  });
  // 다시 비밀로·무시: 화면을 옮기지 않고 그 줄만 바꾼다
  function excNote(f, cls) {
    let p = f.querySelector('.ws-res');
    if (!p) { p = document.createElement('p'); p.setAttribute('role', 'status'); f.append(p); }
    p.className = 'ws-res' + (cls ? ' ' + cls : ''); p.textContent = ''; return p;
  }
  async function excSend(f, btn) {
    if (!btn || f.dataset.busy) return;
    f.dataset.busy = '1';
    const data = new FormData(f), label = btn.textContent, btns = [...f.querySelectorAll('button')];
    data.set('op', btn.value);
    btns.forEach(b => { b.disabled = true; }); btn.textContent = '처리 중…';
    let d = {}, ok = false;
    try {
      const r = await fetch('/collect/secret/action', {method: 'POST', credentials: 'same-origin', headers: {'X-Part': '1'}, body: data});
      d = await r.json().catch(() => ({error: '처리하지 못했어요 (' + r.status + ').'})); ok = r.ok && d.ok;
    } catch (err) { d = {error: '서버에 닿지 못했어요. 다시 눌러 주세요.'}; }
    btn.textContent = label;
    if (!ok) {
      btns.forEach(b => { b.disabled = false; }); delete f.dataset.busy;
      const p = excNote(f, 'err');
      p.textContent = d.gone ? '이미 처리된 값이에요. 새로 고침하면 목록에서 사라져요.' : d.error || '처리하지 못했어요.';
      unlock(p, d); return;
    }
    const seen = document.querySelector('.ws-seen');
    document.getElementById('ws-left').textContent = d.left;
    document.getElementById('ws-seen-n').textContent = d.seen;
    seen.hidden = !d.seen;
    if (d.note) {
      const known = [...f.querySelector('select[name=into]').options].some(o => o.value === d.note);
      if (!known) document.querySelectorAll('form.ws-exc select[name=into]').forEach(s => {
        const o = document.createElement('option'); o.textContent = d.note; s.lastElementChild.before(o); });
      f.classList.add('done');
      const a = document.createElement('a'); a.href = d.url; a.textContent = d.note;
      excNote(f).append('비밀로 돌렸어요: ', a);
    } else {
      btn.remove(); btns.forEach(b => { b.disabled = false; }); delete f.dataset.busy;
      seen.querySelector('summary').after(f);
    }
    const more = document.querySelector('#ws-exc>details>form.ws-exc:not(.done)');
    document.getElementById('ws-none').hidden = d.left > 0;
    if (!more && d.left > 0) location.href = '/collect/secret?ignored=1&n=' + d.left + '#ws-exc';
  }
  const form = document.getElementById('ws-form');
  if (!form) return;
  const msg = document.getElementById('ws-msg');
  const tbody = document.getElementById('ws-rows');
  const KINDS = [['ip','IP'],['account','계정'],['password','비밀번호'],['id','고유식별정보'],['key','키·인증서'],['conn','접속 문자열'],['other','기타']];
  let dirty = false, busy = false;
  const mark = () => { dirty = true; form.classList.add('dirty'); };
  function say(text, err) { msg.textContent = text; msg.className = 'flash' + (err ? ' err' : ''); msg.hidden = !text; }
  function wire(tr) {
    const inp = tr.querySelector('input[aria-label="값"]');
    tr.querySelector('.ws-eye').addEventListener('click', e => {
      const show = inp.type === 'password'; inp.type = show ? 'text' : 'password'; e.target.textContent = show ? '가리기' : '보기'; });
    tr.querySelector('.ws-del').addEventListener('click', e => {
      if (tr.classList.contains('new')) { tr.remove(); mark(); return; }
      const gone = tr.classList.toggle('gone'); e.target.textContent = gone ? '되살리기' : '지우기'; mark(); });
    tr.querySelectorAll('input,select').forEach(x => x.addEventListener('input', mark));
    const mv = tr.querySelector('.ws-mv');
    if (mv) mv.addEventListener('click', () => {
      const f = document.getElementById('ws-move'); if (!f) return;
      f.querySelector('input[name=value]').value = tr.dataset.orig;
      f.querySelector('.ws-move-what').textContent = tr.querySelector('select').selectedOptions[0].textContent + ' 값을 다른 노트로';
      f.hidden = false; f.scrollIntoView({block: 'nearest'}); f.querySelector('input[name=into]').focus();
    });
    const dc = tr.querySelector('.ws-decl');
    if (dc) dc.addEventListener('click', () => {
      const f = document.getElementById('ws-decl'); if (!f) return;
      f.querySelector('input[name=value]').value = tr.dataset.orig;
      f.scrollIntoView({block: 'nearest'});
      f.querySelector('.ws-decl-what').textContent = tr.querySelector('select').selectedOptions[0].textContent + ' 값을 비밀에서 빼기';
      f.hidden = false; f.querySelector('input[name=reason]').focus();
    });
  }
  const moveBox = document.getElementById('ws-move');
  if (moveBox) moveBox.querySelector('.ws-move-no').addEventListener('click', () => { moveBox.hidden = true; });
  const declNo = document.querySelector('.ws-decl-no');
  if (declNo) declNo.addEventListener('click', () => { document.getElementById('ws-decl').hidden = true; });
  if (tbody) {
    tbody.querySelectorAll('tr').forEach(wire);
    document.getElementById('ws-add').addEventListener('click', () => {
      const tr = document.createElement('tr'); tr.className = 'new';
      const k = document.createElement('td'); k.className = 'k';
      const sel = document.createElement('select'); sel.setAttribute('aria-label', '종류');
      KINDS.forEach(([v, t]) => { const o = document.createElement('option'); o.value = v; o.textContent = t; sel.append(o); });
      sel.value = 'password'; k.append(sel);
      const vtd = document.createElement('td');
      const inp = document.createElement('input'); inp.type = 'text'; inp.setAttribute('aria-label', '값');
      inp.autocomplete = 'off'; inp.spellcheck = false; inp.placeholder = '값';
      const lb = document.createElement('input'); lb.className = 'lb'; lb.placeholder = '설명 (예: 운영 WAS 관리자 비밀번호, 값은 넣지 마세요)';
      lb.setAttribute('aria-label', '설명'); lb.style.marginTop = '4px';
      vtd.append(inp, lb);
      const b = document.createElement('td'); b.className = 'b';
      const eye = document.createElement('button'); eye.type = 'button'; eye.className = 'gh ws-eye'; eye.textContent = '가리기';
      const del = document.createElement('button'); del.type = 'button'; del.className = 'gh ws-del'; del.textContent = '빼기';
      b.append(eye, ' ', del); tr.append(k, vtd, b); tbody.append(tr); wire(tr); inp.focus(); mark();
    });
    document.getElementById('ws-showall').addEventListener('click', e => {
      const show = e.target.textContent === '모두 보기';
      tbody.querySelectorAll('input[aria-label="값"]').forEach(i => { i.type = show ? 'text' : 'password'; });
      tbody.querySelectorAll('.ws-eye').forEach(x => { x.textContent = show ? '가리기' : '보기'; });
      e.target.textContent = show ? '모두 가리기' : '모두 보기';
    });
  }
  const oldBtn = document.getElementById('ws-old-show');
  if (oldBtn) oldBtn.addEventListener('click', () => {
    const box = document.getElementById('ws-old'); const on = box.classList.toggle('show');
    oldBtn.textContent = on ? '가리기' : '보기'; });
  // 본문 편집기(노트 편집과 같은 Toast UI, 외부 통신 없음). 없으면 그냥 글 상자.
  const src = document.getElementById('sedit-src');
  const root = document.getElementById('sedit');
  let getBody = () => src.value, base = src.value;
  if (window.ToastEditor && window.NoteEdit) {
    const NE = window.NoteEdit;
    const chip = text => { const s = document.createElement('span'); s.className = 'ne-chip';
      if (text.startsWith('\u27e6')) text = '<' + text.slice(1, -1) + '>'; s.textContent = text; return s; };
    const ed = new window.ToastEditor({
      el: root, initialEditType: form.dataset.logic ? 'markdown' : 'wysiwyg', previewStyle: 'tab', height: 'auto',
      minHeight: '320px', initialValue: NE.pre(src.value), language: 'ko-KR', usageStatistics: false, autofocus: false,
      theme: window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light',
      widgetRules: [{rule: NE.WIDGET, toDOM: chip}],
      toolbarItems: [['heading', 'bold', 'strike'], ['ul', 'ol', 'task'], ['table', 'link'], ['code', 'codeblock']],
    });
    base = NE.post(ed.getMarkdown());
    getBody = () => NE.post(ed.getMarkdown());
    ed.on('change', () => { if (getBody() !== base) mark(); });
  } else {
    src.hidden = false; src.rows = 14; src.style.width = '100%'; src.addEventListener('input', mark);
  }
  window.addEventListener('beforeunload', e => { if (dirty && !busy) { e.preventDefault(); e.returnValue = ''; } });
  // 이름 바꾸기·합치기 등은 링크를 고치느라 몇 초 걸릴 수 있다. 그동안 또 눌러 두 번 보내지 않게 한다
  const acts = [...document.querySelectorAll('form[action="/collect/secret/action"]')];
  let sent = null;
  acts.forEach(f => f.addEventListener('submit', e => {
    if (sent) { e.preventDefault(); return; }
    if (dirty) return;  // 떠나기 확인에서 취소할 수 있으므로 잠그지 않는다
    const b = e.submitter; sent = {b, text: b ? b.textContent : ''};
    if (b) { b.textContent = '처리 중…'; b.style.opacity = '.6'; }
  }));
  window.addEventListener('pageshow', () => {  // 뒤로 가기로 돌아오면 다시 누를 수 있게
    if (sent && sent.b) { sent.b.textContent = sent.text; sent.b.style.opacity = ''; }
    sent = null; });
  async function save() {
    if (busy) return;
    const body = getBody();
    const payload = {title: form.dataset.title, version: form.dataset.version, body: body === base ? null : body};
    if (tbody) {
      payload.values = []; payload.new = []; payload.labels = [];
      for (const tr of tbody.querySelectorAll('tr')) {
        if (tr.classList.contains('gone')) continue;
        const k = tr.querySelector('select').value, v = tr.querySelector('input[aria-label="값"]').value.trim();
        if (!v) continue;
        payload.values.push([k, v]);
        const lb = tr.querySelector('input.lb'), name = lb ? lb.value.trim() : '';
        if (tr.classList.contains('new') || v !== tr.dataset.orig) payload.new.push([k, v, name]);
        else if (lb && name && name !== lb.dataset.orig) payload.labels.push([v, name]);
      }
    }
    busy = true; form.classList.add('busy'); say('');
    try {
      const r = await fetch('/collect/secret/save', {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', 'X-CSRF': form.dataset.csrf}, body: JSON.stringify(payload)});
      const d = await r.json().catch(() => ({}));
      if (r.ok && d.ok) { dirty = false; location.href = d.url; return; }
      say(d.error || ('저장하지 못했어요 (' + r.status + ')'), true); unlock(msg, d);
    } catch (e) { say('서버에 닿지 못했어요. 연결을 확인하고 다시 눌러 주세요.', true); }
    busy = false; form.classList.remove('busy');
  }
  form.addEventListener('submit', e => { e.preventDefault(); save(); });
  // 로컬 AI에게 시키기: 제안(본문·값)을 받아 차이를 보이고, '반영'을 누르면 그대로 저장한다
  const aiGo = document.getElementById('ws-ai-go');
  if (aiGo) {
    const q = document.getElementById('ws-ai-q'), st = document.getElementById('ws-ai-st');
    const out = document.getElementById('ws-ai-out');
    let prop = null, t0 = 0, tick = null;
    aiGo.addEventListener('click', async () => {
      if (busy) return;
      if (dirty) { st.textContent = '직접 고친 내용을 먼저 저장하거나 새로 고침해서 버려 주세요.'; return; }
      if (!q.value.trim()) { st.textContent = '무엇을 고칠지 적어 주세요.'; q.focus(); return; }
      busy = true; aiGo.disabled = true; out.hidden = true; prop = null; t0 = Date.now();
      st.textContent = '로컬 AI가 생각하는 중…';
      tick = setInterval(() => { st.textContent = '로컬 AI가 생각하는 중… ' + Math.floor((Date.now() - t0) / 1000) + '초'; }, 1000);
      try {
        const r = await fetch('/collect/secret/ai', {method: 'POST', credentials: 'same-origin',
          headers: {'Content-Type': 'application/json', 'X-CSRF': form.dataset.csrf},
          body: JSON.stringify({title: form.dataset.title, version: form.dataset.version, instruction: q.value})});
        const d = await r.json().catch(() => ({}));
        if (!r.ok || !d.ok) { st.textContent = d.error || ('제안을 받지 못했어요 (' + r.status + ')'); unlock(st, d); }
        else if (!d.changed) { st.textContent = (d.summary ? d.summary + ' · ' : '') + '바꿀 곳이 없다고 해요.'; }
        else {
          st.textContent = ''; prop = d;
          out.querySelector('.ws-ai-sum').textContent = d.summary || '로컬 AI 제안';
          const w = out.querySelector('.ws-ai-warn'); w.textContent = '';
          d.warn.forEach(x => { const li = document.createElement('li'); li.textContent = x; w.append(li); });
          const add = out.querySelector('.ws-ai-add');
          add.textContent = d.added.length ? '새 값: ' + d.added.map(a => (a[2] || a[0]) + ' ' + '●'.repeat(Math.min(a[1].length, 8))).join(', ') : '';
          out.querySelector('.ws-diff').innerHTML = d.diff;  // 서버가 이스케이프한 차이
          out.hidden = false;
        }
      } catch (e) { st.textContent = '서버에 닿지 못했어요.'; }
      clearInterval(tick); busy = false; aiGo.disabled = false;
    });
    document.getElementById('ws-ai-no').addEventListener('click', () => { out.hidden = true; prop = null; });
    document.getElementById('ws-ai-ok').addEventListener('click', async () => {
      if (!prop || busy) return;
      busy = true; form.classList.add('busy');
      try {
        const r = await fetch('/collect/secret/save', {method: 'POST', credentials: 'same-origin',
          headers: {'Content-Type': 'application/json', 'X-CSRF': form.dataset.csrf},
          body: JSON.stringify({title: form.dataset.title, version: form.dataset.version, body: prop.body,
                                values: prop.values, new: prop.added, via: 'ai'})});
        const d = await r.json().catch(() => ({}));
        if (r.ok && d.ok) { dirty = false; location.href = d.url; return; }
        st.textContent = d.error || ('반영하지 못했어요 (' + r.status + ')'); unlock(st, d);
      } catch (e) { st.textContent = '서버에 닿지 못했어요.'; }
      busy = false; form.classList.remove('busy');
    });
  }
  document.addEventListener('keydown', e => {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === 's') { e.preventDefault(); save(); }
  });
})();
"""
