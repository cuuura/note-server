"""승인 화면 (/review). 사람만 쓴다.

- 세 칸으로 나뉜다: AI 보정(AI가 헷갈려서 묻는 곳), 수정 제안(검증된 노트), 영역 변경.
  노트는 승인 없이 바로 쓰이고, 헷갈린 곳이 있는 노트만 여기 올라온다(2026-12-26 사용자 결정).
- 로그인은 노트 서버 계정(ID/PW) 중 reviewer 표시가 있는 계정만 된다. 에이전트용 계정은 reviewer가 아니라 스스로 답할 수 없다.
- 모두 답하거나 노트 화면에서 '확인했어요'를 누르면 status가 verified가 되고, git 커밋 작성자는 그 사람이다.
- 의견은 노트 본문이 아니라 검토 기록(core/reviews.py)에 남는다. 에이전트가 읽고 고친다.
"""

from __future__ import annotations

import difflib
import hashlib
import hmac
import html
import re
from urllib.parse import quote, urlencode

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from ..core.errors import NoteError
from ..core.risky import risky_commands
from ..core.spaces import Spaces
from ..core.templates import TYPE_LABELS
from ..core.vault import Agent, Vault
from . import ask_view, knowledge_view
from .accounts import DEVICE_COOKIE, Accounts, User, client_ip
from .logins import open_session
from .members import Members
from .links import note_url, ref_q, target
from .obsidian_md import render as md_render

COOKIE = "note_review"
NEXT_PAGES = ("/review", "/schedule", "/notes", "/alerts", "/admin", "/notes/settings", "/collect")  # 로그인 뒤 돌아갈 수 있는 곳
TYPE_KO = {k: v for k, v in TYPE_LABELS.items() if k != "task"}


APP_HEAD = ('<link rel="manifest" href="/notes/manifest.webmanifest"><meta name="theme-color" content="#2f5d50">'
            '<link rel="icon" href="/notes/icon.svg"><link rel="apple-touch-icon" href="/notes/icon-180.png">'
            '<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">'
            '<meta name="apple-mobile-web-app-title" content="NeuroNote"><script src="/notes/app.js" defer></script>')


# NeuroNote 아이콘(둥근 모서리). 브라우저 탭 아이콘과 머리말 로고에 같이 씀
BRAND_ICON = """<svg xmlns="http://www.w3.org/2000/svg" aria-hidden="true" viewBox="0 0 512 512"><defs><clipPath id="nn-tile"><rect width="512" height="512" rx="116"/></clipPath></defs><g clip-path="url(#nn-tile)"><rect width="512" height="512" fill="#2B426E"/><g transform="scale(0.695652174 0.720112518) translate(-257 -118)"><g fill="none" stroke="#789DDA" stroke-width="11" stroke-linecap="round"><path d="M577 281 C583 235 650 170 590 103 Q560 50 550 -60"/><path d="M401 589 C345 603 314 557 257 553 Q160 532 60 490"/><path d="M860 431 Q931 431 1007 356 L1200 200"/><path d="M670 753 Q635 790 590 845 L500 1000"/></g><g fill="none" stroke="#789DDA" stroke-width="9" stroke-linecap="round" stroke-linejoin="round"><path d="M506 232 Q555 250 577 281 Q590 325 676 329"/><path d="M319 472 Q410 429 489 439"/><path d="M653 542 Q792 549 860 431"/><path d="M805 511 Q821 576 889 639"/><path d="M538 674 Q604 722 670 753 Q761 693 889 639"/></g><path fill="#F7FAFF" d="M350 320 C425 353 479 430 519 424 C548 420 573 351 576 309 C588 325 603 325 620 327 C576 354 557 395 559 421 C563 449 598 458 640 442 C707 416 770 351 810 275 L837 281 C809 338 746 394 700 448 C665 488 624 515 656 548 C704 592 796 654 885 630 L889 647 C810 655 747 617 701 593 C664 572 628 562 601 579 C571 597 553 624 547 672 L530 671 C545 621 549 589 525 572 C483 541 430 587 402 624 C378 655 365 691 361 717 L347 717 C350 676 365 639 392 607 C415 579 453 558 475 529 C507 488 492 459 461 430 C435 387 389 345 350 320 Z"/><g fill="#F7FAFF"><circle cx="825" cy="263" r="47"/><circle cx="355" cy="716" r="20"/><circle cx="538" cy="674" r="20"/></g><g fill="#96B9F3"><circle cx="889" cy="639" r="43"/><circle cx="860" cy="431" r="18"/><circle cx="676" cy="329" r="18"/><circle cx="670" cy="753" r="20"/><circle cx="319" cy="472" r="18"/></g><g fill="#C4D7FA"><circle cx="350" cy="320" r="33"/><circle cx="506" cy="232" r="18"/></g><ellipse cx="568" cy="512" rx="45" ry="43" fill="#87A9F3"/></g></g></svg>"""


_EMPTY_ICON = ('<svg viewBox="0 0 24 24" width="40" height="40" fill="none" stroke="currentColor" stroke-width="1.6" '
               'aria-hidden="true"><path d="M5 12l5 5L20 7"/></svg>')


def _plain(text: str) -> str:
    text = re.sub(r"!\[\[[^\]\n]{0,600}\]\]", "", text or "")  # 임베드(표·그림)는 요약에서 뺀다
    text = re.sub(r"!?\[\[([^\]|#\n]{1,300})(?:#[^\]|\n]{0,300})?(?:\|([^\]\n]{1,300}))?\]\]", lambda m: (m.group(2) or m.group(1)).strip(), text)
    text = re.sub(r"(?m)^\s*(?:[-*+]|\d+\.)\s+", "", text)
    return re.sub(r"\s+", " ", re.sub(r"[#>*`]+", "", text)).strip()


def risky_box(text: str) -> str:
    """위험해 보이는 명령이 있으면 승인 전에 보라고 알리는 상자. 없으면 빈 글."""
    hits = risky_commands(text)
    if not hits:
        return ""
    rows = "".join(f'<li><b>{html.escape(" · ".join(h["why"]))}</b><code>{html.escape(h["text"])}</code></li>' for h in hits)
    return (f'<div class="risky" role="alert"><b>⚠ 위험할 수 있는 명령이 {len(hits)}줄 있어요</b>'
            '<p class="tiny">서버가 실행하지는 않아요. 승인하면 믿을 만한 노트가 되니, 그대로 따라 쳐도 되는 명령인지 먼저 확인하세요.</p>'
            f'<ul>{rows}</ul></div>')


def _ago(v: str) -> str:
    """'2026-12-16T10:20:00+09:00' → '12월 16일 10:20'."""
    if len(v) < 10:
        return v
    try:
        mo, d = int(v[5:7]), int(v[8:10])
    except ValueError:
        return v[:16]
    return f"{mo}월 {d}일" + (f" {v[11:16]}" if len(v) >= 16 else "")


def _parse_body(text: str) -> str:
    from ..core.note import Note

    try:
        return Note.parse(text).body
    except ValueError:
        return text


def _diff_html(before: str, after: str) -> str:
    """줄 단위 비교. 바뀐 곳 앞뒤 3줄만 보여 준다."""
    lines = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=3))[2:]
    if not lines:
        return '<p class="empty">바뀐 곳이 없어요.</p>'
    out = []
    for ln in lines:
        if ln.startswith("@@"):
            out.append('<div class="dl gap">⋯</div>')
            continue
        cls = {"+": "add", "-": "del"}.get(ln[:1], "ctx")
        mark = {"add": "+", "del": "−", "ctx": " "}[cls]
        out.append(f'<div class="dl {cls}"><span class="dm">{mark}</span>{html.escape(ln[1:]) or "&nbsp;"}</div>')
    return f'<div class="diff">{"".join(out)}</div>'


def _csrf(sid: str) -> str:
    return hashlib.sha256(("csrf:" + sid).encode()).hexdigest()[:32]


def _auth_card(title: str, sub: str, error: str, form: str, foot: str, status: int, *, script: bool = False) -> HTMLResponse:
    """로그인·첫 관리자 만들기 화면 공통 틀."""
    err = f'<p class="err" role="alert">{html.escape(error)}</p>' if error else ""
    page = f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} · NeuroNote</title>
<meta name="theme-color" content="#2f5d50"><link rel="icon" href="/notes/icon.svg"><style>
:root{{color-scheme:light dark;--bg:#f6f6f4;--card:#fff;--fg:#1f2421;--mut:#5b625e;--line:#d7dad4;--acc:#2f5d50;--acc-fg:#fff;--err:#b42318}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161716;--card:#212321;--fg:#e9ece9;--mut:#a3aaa6;--line:#3a3d3a;--acc:#7fb8a6;--acc-fg:#10201a;--err:#f08a7a}}}}
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;
background:var(--bg);color:var(--fg);font:16px/1.6 "Pretendard","Noto Sans KR",system-ui,sans-serif}}
.box{{width:100%;max-width:380px;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:36px 32px;
box-shadow:0 8px 30px rgba(0,0,0,.06)}}
.brand{{display:flex;align-items:center;gap:12px;margin-bottom:6px}}.brand svg{{width:40px;height:40px}}
h1{{font-size:22px;margin:0}}.sub{{color:var(--mut);font-size:14px;margin:0 0 24px}}
label{{display:block;font-size:13px;font-weight:500;margin:0 0 6px}}
input{{width:100%;height:46px;padding:0 14px;border:1px solid var(--line);border-radius:10px;background:transparent;color:inherit;
font:inherit;margin:0 0 16px}}input:focus{{outline:2px solid var(--acc);outline-offset:1px;border-color:transparent}}
button{{width:100%;height:48px;border:0;border-radius:10px;background:var(--acc);color:var(--acc-fg);font:inherit;font-weight:600;
cursor:pointer;margin-top:4px}}.err{{color:var(--err);font-size:14px;margin:0 0 16px}}
.hint{{color:var(--mut);font-size:12px;margin:-10px 0 16px}}
.foot{{color:var(--mut);font-size:12px;text-align:center;margin:20px 0 0}}
.or{{display:flex;align-items:center;gap:10px;color:var(--mut);font-size:12px;margin:18px 0}}
.or::before,.or::after{{content:"";flex:1;border-top:1px solid var(--line)}}
button.pk{{background:transparent;color:var(--fg);border:1px solid var(--line);display:flex;align-items:center;justify-content:center;gap:8px}}
button.pk svg{{width:20px;height:20px}}button:disabled{{opacity:.6;cursor:wait}}
.foot a{{color:var(--acc)}}
.code{{font-size:22px;letter-spacing:.3em;text-align:center}}
</style></head><body><main class="box"><div class="brand">{BRAND_ICON}<h1>NeuroNote</h1></div>
<p class="sub">{sub}</p>{err}{form}<p class="foot">{foot}</p></main></body></html>"""
    return HTMLResponse(page, status_code=status, headers={
        "X-Frame-Options": "DENY", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; img-src 'self'"
                                   + ("; script-src 'self'; connect-src 'self'" if script else ""),
    })


I_KEY = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
         'stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="15" r="4"/><path d="M10.8 12.2 20 3m-3 3 2 2m-4 0 2 2"/></svg>')


def passkey_button(origin: str, next_: str) -> str:
    """패스키 로그인 버튼. 브라우저가 패스키를 못 쓰거나 공개 주소가 아니면 스크립트가 숨긴 채로 둔다."""
    if not origin:
        return ""
    return (f'<div data-passkey-box hidden><div class="or">또는</div>'
            f'<button type="button" class="pk" data-passkey-login data-origin="{html.escape(origin)}" '
            f'data-next="{html.escape(next_)}">{I_KEY}패스키로 로그인</button>'
            '<p class="err" data-passkey-msg role="alert" hidden></p></div>'
            '<script src="/review/passkey.js" defer></script>')


def totp_page(where: str, action: str, mfa: str, *, error: str = "", status: int = 200, next_: str = "") -> HTMLResponse:
    """비밀번호 다음 단계: 인증 앱의 6자리(또는 복구 코드)."""
    hidden = f'<input type="hidden" name="next" value="{html.escape(next_)}">' if next_ else ""
    form = f"""<form method="post" action="{action}">{hidden}<input type="hidden" name="mfa" value="{html.escape(mfa)}">
<label for="c">인증 앱의 6자리 코드</label><input id="c" name="code" class="code" inputmode="numeric" autocomplete="one-time-code"
 maxlength="12" required autofocus>
<p class="hint">휴대폰을 잃어버렸으면 복구 코드(xxxxx-xxxxx)를 넣어도 돼요.</p>
<button>확인</button></form>"""
    return _auth_card("2단계 인증", f"{where} · 2단계 인증", error, form,
                      "5분 안에 넣어 주세요. 지나면 처음부터 다시 로그인해요", status)


def login_page(where: str, action: str, *, error: str = "", status: int = 200, next_: str = "",
               passkey: str = "", apply: bool = False) -> HTMLResponse:
    """사람 화면 공통 로그인 화면(노트 보기·승인·일정은 창구, 수집은 수집 컨테이너가 띄운다).
    passkey는 패스키를 쓸 수 있는 공개 주소(origin). 비면 패스키 버튼을 그리지 않는다.
    apply는 가입 신청을 받는 중인지."""
    hidden = f'<input type="hidden" name="next" value="{html.escape(next_)}">' if next_ else ""
    form = f"""<form method="post" action="{action}">{hidden}
<label for="u">아이디</label><input id="u" name="username" autocomplete="username" required autofocus>
<label for="p">비밀번호</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<button>로그인</button></form>{passkey_button(passkey, next_ or '/review')}{
    '<p class="foot">계정이 없으면 <a href="/join">가입 신청</a></p>' if apply else ""}"""
    return _auth_card("로그인", f"{where} · 로그인이 필요해요", error, form,
                      "노트 보기 · 승인 · 일정 · 수집이 같은 계정을 써요", status, script=bool(passkey))


def new_password_page(token: str, *, error: str = "", status: int = 200, next_: str = "") -> HTMLResponse:
    """관리자가 정해 준 비밀번호로 처음 들어온 회원: 새 비밀번호를 정해야 로그인된다(수집 컨테이너도 창구로 보낸다)."""
    form = f"""<form method="post" action="/review/login"><input type="hidden" name="next" value="{html.escape(next_)}">
<input type="hidden" name="newpw" value="{html.escape(token)}">
<label for="p">새 비밀번호</label><input id="p" name="password" type="password" autocomplete="new-password" minlength="12" required autofocus>
<p class="hint">12자 이상</p>
<label for="p2">새 비밀번호 확인</label><input id="p2" name="password2" type="password" autocomplete="new-password" minlength="12" required>
<button>정하고 시작하기</button></form>"""
    return _auth_card("새 비밀번호", "받은 비밀번호 대신 쓸 새 비밀번호를 정해 주세요", error, form,
                      "앞으로 노트 화면과 AI 앱 연결에 이 비밀번호를 써요. 10분 안에 정해 주세요", status)


def setup_page(*, error: str = "", username: str = "", status: int = 200) -> HTMLResponse:
    """새로 설치한 서버에 계정이 하나도 없을 때: 처음 들어온 사람이 관리자 계정을 만든다."""
    form = f"""<form method="post" action="/setup">
<label for="u">아이디</label><input id="u" name="username" value="{html.escape(username)}" autocomplete="username"
 autocapitalize="none" required autofocus>
<p class="hint">영문 소문자·숫자·.·-·_ 2~32자</p>
<label for="p">비밀번호</label><input id="p" name="password" type="password" autocomplete="new-password" minlength="12" required>
<p class="hint">12자 이상</p>
<label for="p2">비밀번호 확인</label><input id="p2" name="password2" type="password" autocomplete="new-password" minlength="12" required>
<button>관리자 계정 만들기</button></form>"""
    return _auth_card("처음 설정", "처음 설치한 서버예요 · 관리자 계정을 만들어 주세요", error, form,
                      "이 계정이 회원 관리(관리자)·노트 검토 권한을 가져요. 다른 회원은 회원 관리에서 추가해요", status)


class ReviewApp:
    """사람 화면(승인·일정·노트 보기)의 공통 부분. 로그인한 계정의 공간 볼트만 쓴다."""

    def __init__(self, spaces: Spaces, accounts: Accounts, public_url: str):
        self.spaces = spaces
        self.accounts = accounts
        self.members = Members(accounts, spaces)
        self.secure = public_url.startswith("https://")
        from .passkey import rp_of

        self.rp = rp_of(public_url)  # (rp_id, origin) 패스키를 쓸 수 있는 주소일 때만
        self.shell = None  # 노트 보기(Viewer)가 자기를 넣는다. 사람 화면이 모두 같은 틀을 쓴다.
        self.logins = None  # 새 기기·새 AI 앱 알림(LoginAlerts). mcp_app이 넣는다
        self.joins = None  # 초대·가입 신청·나가기(JoinPage). mcp_app이 넣는다
        self.push = None  # 알림함(AlertsPage)이 넣는다. 화면 틀의 알림 배지에 쓴다.

    def ui(self, request: Request, user, title: str, main: str, *, tab: str, status: int = 200,
           right: str = "") -> HTMLResponse:
        """노트 보기와 같은 화면 틀(위 메뉴, 휴대폰 아래 탭)로 그린다. 기기 사본은 남기지 않는다."""
        return self._viewer()._shell(request, user, title, main, tab=tab, status=status, right=right, keep_copy=False)

    def _viewer(self):
        if self.shell is None:
            from .viewer import Viewer

            Viewer(self)
        return self.shell

    def vault_for(self, user: User) -> Vault:
        return self.spaces.vault(user.space)

    # --- 공통 ---
    def _user(self, request: Request):
        return self.accounts.session_user(request.cookies.get(COOKIE, ""))

    def _login_page(self, error: str = "", status: int = 200, next_: str = "/review") -> Response:
        if not self.accounts.has_users():  # 새로 설치한 서버: 첫 관리자부터 만든다
            return RedirectResponse("/setup", status_code=303)
        nxt = next_ if next_ in NEXT_PAGES else "/review"
        return login_page(self._where(nxt), "/review/login", error=error, status=status, next_=nxt,
                          passkey=self.rp[1] if self.rp else "", apply=self.members.apply_on)

    @staticmethod
    def _where(nxt: str) -> str:
        return {"/notes": "노트 보기", "/schedule": "일정", "/review": "노트 검토", "/alerts": "알림", "/admin": "회원 관리",
                "/notes/settings": "설정", "/collect": "새로 넣기"}.get(nxt, "노트 보기")

    def start_session(self, request: Request, user: User, nxt: str) -> Response:
        """로그인 성공: 세션 쿠키(노트 보기·승인·일정·수집 공통)와 아는 기기 쿠키를 주고 nxt로 보낸다."""
        if user.welcome:  # 새 회원의 첫 로그인
            self.accounts.seen_welcome(user.username)
            nxt = "/notes/welcome"
        return self.set_session(RedirectResponse(nxt, status_code=303), request, user)

    def set_session(self, r: Response, request: Request, user: User) -> Response:
        return open_session(r, request, self.accounts, user, cookie=COOKIE, secure=self.secure, alerts=self.logins)

    def _check_csrf(self, sid: str, form) -> bool:
        return hmac.compare_digest(str(form.get("csrf", "")), _csrf(sid))

    # --- 라우트 ---
    async def index(self, request: Request) -> Response:
        user = self._user(request)
        if not user:
            return self._login_page()
        sid = request.cookies.get(COOKIE, "")
        vault = self.vault_for(user)
        csrf, q = _csrf(sid), request.query_params
        groups = vault.ask_groups()
        proposals = vault.pending_proposals()
        area_reqs = vault.area_requests.pending()
        counts = {"fix": len(groups), "edits": len(proposals), "areas": len(area_reqs), "know": len(vault.knowledge_candidates())}
        tab = q.get("tab", "")
        if tab not in counts:  # 할 일이 있는 첫 칸을 연다
            tab = "edits" if "proposal" in q or "pdone" in q else next((k for k, n in counts.items() if n), "fix")
        notice = self._bulk_notice(q) + self._approved_notice(q, sid, vault) + self._proposal_notice(q) + self._area_notice(q)
        if q.get("ans"):
            skip = q.get("skip", "0")
            notice += ask_view.answered_notice(vault, q["ans"], csrf, int(skip) if skip.isdigit() else 0)
        notice += knowledge_view.notice(q, csrf)
        if q.get("undone"):
            notice += '<p class="flash" role="status">✓ 되돌리고 질문을 다시 열었어요.</p>'
        if q.get("err"):
            notice += f'<p class="flash err" role="alert">{html.escape(q["err"][:200])}</p>'
        cats = "".join(f'<a href="/review?tab={k}"{" class=on aria-current=page" if k == tab else ""}>{name}<i>{counts[k]}</i></a>'
                       for k, name in (("fix", "AI 보정"), ("edits", "수정 제안"), ("areas", "영역 변경"), ("know", "지식 후보")))
        if tab == "fix":
            lead = "AI가 제대로 적었는지 자신 없는 곳이에요. 맞는 답을 누르면 노트에 바로 들어가요."
            body, none = ask_view.fix_list(vault, groups, csrf, q.get("k", "")), "답할 것이 없어요."
        elif tab == "edits":
            lead = "검증된 노트를 AI가 고치자고 제안했어요. 바뀐 부분을 보고 반영하거나 반려하세요."
            body, none = self._proposal_cards(proposals, vault, sid), "수정 제안이 없어요."
        elif tab == "know":
            lead = "끝난 일 중 원인이 확인된 것이에요. 다시 쓸 만한 것만 정리하면 AI가 지식 노트로 써요."
            body = knowledge_view.tab(vault, csrf, bool(self.accounts and self.accounts.claude(user.username)))
            none = "지식으로 남길 만한 끝난 일이 없어요."
        else:
            lead = "AI가 영역(개인/업무·소속·주제)을 바꾸자고 요청했어요. 열어서 전부 또는 골라서 반영하거나 반려하세요."
            body, none = self._area_cards(area_reqs), "영역 변경 요청이 없어요."
        if not body:
            body = (f'<div class="emptybox">{_EMPTY_ICON}<p>{none}</p><a class="btn" href="/notes">노트 보러 가기</a></div>')
        main = (f'<div class="inner"><div class="phead"><h1 class="title">승인</h1></div>'
                f'<nav class="cats" aria-label="승인 종류">{cats}</nav><p class="lead">{lead}</p>{notice}{body}</div>')
        return self.ui(request, user, "승인", main, tab="review")

    async def knowledge(self, request: Request) -> Response:
        """지식 후보의 '정리'·'남기지 않음'·되돌리기."""
        return await knowledge_view.act(self, request, request.cookies.get(COOKIE, ""))

    async def ask(self, request: Request) -> Response:
        """AI 보정의 질문에 답한다."""
        user = self._user(request)
        if not user:
            return RedirectResponse("/review", status_code=303)
        vault, form = self.vault_for(user), await request.form()
        n = str(form.get("n", ""))
        back = {"tab": "fix"}
        try:
            if not self._check_csrf(request.cookies.get(COOKIE, ""), form):
                raise NoteError("bad_request", "요청이 만료됐습니다. 다시 시도해 주세요.")
            refs, action, value = ask_view.read_answer(form)
            res = vault.answer_asks(Agent(user.username, "full"), refs, action, value)
            back |= {"ans": res["batch"], "skip": str(res["skipped"])}
            done = vault.answered(res["batch"])
            if done:
                back["k"] = done[0].kind
            if n and vault.open_asks().get(res["path"]):
                return RedirectResponse(f"/review/note?{urlencode({'n': n})}", status_code=303)
        except NoteError as e:
            back["err"] = e.message
        return RedirectResponse(f"/review?{urlencode(back)}", status_code=303)

    async def ask_undo(self, request: Request) -> Response:
        user = self._user(request)
        if not user:
            return RedirectResponse("/review", status_code=303)
        form = await request.form()
        back = {"tab": "fix", "undone": "1"}
        try:
            if not self._check_csrf(request.cookies.get(COOKIE, ""), form):
                raise NoteError("bad_request", "요청이 만료됐습니다. 다시 시도해 주세요.")
            self.vault_for(user).undo_answer(Agent(user.username, "full"), str(form.get("batch", "")))
        except NoteError as e:
            back = {"tab": "fix", "err": e.message}
        return RedirectResponse(f"/review?{urlencode(back)}", status_code=303)

    @staticmethod
    def _no_of(vault, path: str):
        return (vault.index.get_meta(path) or {}).get("number")

    @staticmethod
    def _no_dot(number) -> str:
        """목록 카드의 '#12 · '. 번호가 없으면 빈 글."""
        return f"#{html.escape(str(number))} · " if number else ""

    def _proposal_cards(self, items: list, vault, sid: str = "") -> str:
        if not items:
            return ""
        cards = "".join(
            f'<div class="card pick"><input type="checkbox" name="sel" value="{html.escape(p.id)}" '
            f'aria-label="{html.escape(p.title)} 선택"><input type="hidden" name="all" value="{html.escape(p.id)}">'
            f'<a class="pk" href="/review/proposal?id={quote(p.id)}"><div class="row"><b>{html.escape(p.title)}</b>'
            f'<span class="pill verified">수정 제안</span></div>'
            f'<div class="sm">{html.escape(_plain(p.reason)[:140])}</div>'
            f'<div class="tiny">{self._no_dot(self._no_of(vault, p.path))}{html.escape(p.author + (f" · {p.via}" if p.via else ""))} · '
            f'{html.escape(_ago(p.created))}</div></a></div>'
            for p in items
        )
        bar = ('<div class="bulk"><span class="bl">고른 제안을 한 번에 반영할 수 있어요</span>'
               '<button class="pri" name="action" value="selected">선택한 제안 반영</button>'
               f'<button class="gh" name="action" value="all">전체 반영 ({len(items)}건)</button></div>')
        return (f'<section class="props-sec"><form method="post" action="/review/bulk"><input type="hidden" name="csrf" value="{_csrf(sid)}">'
                f'{bar}{cards}</form></section>')

    @staticmethod
    def _area_cards(items: list) -> str:
        if not items:
            return ""
        cards = "".join(
            f'<a class="card prop" href="/review/areas?id={quote(r["id"])}"><div class="row"><b>영역 변경 {len(r["ops"])}건</b>'
            f'<span class="pill verified">영역</span></div>'
            f'<div class="sm">{html.escape(_plain(r.get("reason", ""))[:140])}</div>'
            f'<div class="tiny">{html.escape(r.get("by", "") + (" · " + r["via"] if r.get("via") else ""))} · '
            f'{html.escape(_ago(r.get("at", "")))}</div></a>'
            for r in items
        )
        return f'<section class="props-sec">{cards}</section>'

    @staticmethod
    def _area_notice(q) -> str:
        done = q.get("areas", "")
        msg = {"applied": "영역 변경을 반영했어요.", "failed": "고른 변경을 반영하지 못했어요. 요청을 열어 이유를 확인하세요.",
               "rejected": "영역 변경 요청을 반려했어요."}
        if done not in msg:
            return ""
        return f'<p class="flash" role="status">✓ {msg[done]}</p>'

    async def area_request(self, request: Request) -> Response:
        """AI의 영역 변경 요청 하나: 변경 목록을 보고 골라서 반영하거나 반려한다."""
        from ..core import area_requests as ar

        user = self._user(request)
        if not user:
            return RedirectResponse("/review", status_code=303)
        sid = request.cookies.get(COOKIE, "")
        vault = self.vault_for(user)
        error = ""
        if request.method == "POST":
            form = await request.form()
            rid = str(form.get("id", ""))
            if not self._check_csrf(sid, form):
                error = "요청이 만료됐습니다. 다시 시도해 주세요."
            else:
                action = str(form.get("action", ""))
                try:
                    picks = None if action == "reject" else [int(x) for x in form.getlist("pick") if str(x).isdigit()]
                    if action != "reject" and not picks:
                        raise NoteError("bad_request", "반영할 변경을 하나 이상 고르세요. 모두 싫으면 반려하세요.")
                    res = ar.decide(vault, user.username, rid, picks, str(form.get("comment", "")))
                    if res["status"] == "failed" or res["failed"]:
                        return RedirectResponse(f"/review/areas?id={quote(rid)}", status_code=303)
                    return RedirectResponse(f"/review?tab=areas&areas={res['status']}", status_code=303)
                except NoteError as e:
                    error = e.message
        else:
            rid = request.query_params.get("id", "")
        req = vault.area_requests.get(rid) if rid else None
        if req is None:
            return self.ui(request, user, "없는 요청", '<div class="inner"><p class="empty">처리할 영역 변경 요청이 없습니다. '
                           '이미 처리됐을 수 있어요.</p><a href="/review">돌아가기</a></div>', tab="review", status=404)
        pending = req.get("status") == "pending"
        state_ko = {"applied": "반영함", "failed": "반영 못 함", "rejected": "반려함"}
        rows = []
        for i, op in enumerate(req["ops"]):
            try:
                head, detail = ar.describe(vault, op)
            except Exception:  # noqa: BLE001 - 설명 하나 때문에 화면이 죽지 않게
                head, detail = op.get("op", "?"), ""
            res = ""
            if not pending:
                st = op.get("state", "")
                res = (f'<div class="tiny"><span class="pill {"verified" if st == "applied" else "late" if st == "failed" else "draft"}">'
                       f'{state_ko.get(st, st)}</span> {html.escape(str(op.get("result", "")))}</div>')
            box = (f'<input type="checkbox" name="pick" value="{i}" id="op{i}" checked aria-label="{html.escape(head)} 고르기">'
                   if pending else "")
            rows.append(f'<div class="card pick">{box}<label class="pk" for="op{i}"><b>{i + 1}. {html.escape(head)}</b>'
                        + (f'<div class="sm">{html.escape(detail)}</div>' if detail else "") + f'{res}</label></div>')
        err = f'<p class="flash err">{html.escape(error)}</p>' if error else ""
        meta = (f'<div class="meta"><span class="pill verified">영역 변경</span>'
                f'<span>{html.escape(req.get("by", "") + (" · " + req["via"] if req.get("via") else ""))}</span>'
                f'<span>{html.escape(_ago(req.get("at", "")))}</span></div>')
        reason = (f'<div class="reason"><b>바꾸는 이유</b><p>{html.escape(req.get("reason", "") or "(없음)")}</p></div>')
        hidden = (f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                  f'<input type="hidden" name="id" value="{html.escape(req["id"])}">')
        if pending:
            main = (f'<div class="inner"><a class="crumb" href="/review">← 승인</a>{err}'
                    f'<h1 class="title">영역 변경 {len(req["ops"])}건</h1>{meta}{reason}'
                    f'<form method="post" action="/review/areas" id="arf">{hidden}'
                    '<h2 class="sub">바꿀 것</h2><p class="tiny">위에서부터 차례로 반영해요. 빼고 싶은 변경은 체크를 끄세요. '
                    '뒤 변경이 앞 변경에 기대면(예: 만든 영역을 기본 소속으로) 앞 변경도 함께 골라야 해요.</p>'
                    f'{"".join(rows)}</form></div>')
            side = f"""<aside class="side rvside"><div class="rvwrap">
<div class="rvbox rv-c"><h3>반려</h3><label for="cm">반려 이유</label>
<textarea id="cm" name="comment" form="arf" rows="4" placeholder="이유를 적으면 AI가 보고 다시 요청해요"></textarea>
<button class="gh" name="action" value="reject" form="arf" formnovalidate>전부 반려</button>
<p class="tiny">영역은 그대로 남아요.</p></div>
<div class="rvbox rv-a"><h3>반영</h3><p class="tiny">고른 변경을 반영해요. 노트는 지우지 않고, 없앤 영역 노트는 휴지통에서 30일 안에 되돌릴 수 있어요.</p>
<button class="pri approve" name="action" value="apply" form="arf">✓ 고른 것 반영</button></div></div></aside>"""
        else:
            main = (f'<div class="inner"><a class="crumb" href="/review">← 승인</a>{err}'
                    f'<h1 class="title">영역 변경 {len(req["ops"])}건</h1>{meta}{reason}'
                    f'<h2 class="sub">결과</h2>{"".join(rows)}</div>')
            why = f'<p class="tiny">{html.escape(req["comment"])}</p>' if req.get("comment") else ""
            side = (f'<aside class="side rvside"><div class="rvbox"><h3>처리됨</h3>'
                    f'<p class="tiny">{html.escape(state_ko.get(req.get("status", ""), ""))} · '
                    f'{html.escape(req.get("decided_by", ""))}</p>{why}</div></aside>')
        return self.ui(request, user, "영역 변경 요청", main, tab="review", right=side)

    @staticmethod
    def _proposal_notice(q) -> str:
        done = q.get("proposal", "")
        msg = {"applied": "수정 제안을 반영했어요.", "rejected": "수정 제안을 반려했어요. 에이전트가 이유를 보고 다시 제안할 수 있어요."}
        if done not in msg:
            return ""
        return f'<p class="flash" role="status">✓ {msg[done]}</p>'

    async def proposal(self, request: Request) -> Response:
        """검증된 노트 수정 제안 하나: 바뀐 부분 비교, 반영·반려."""
        user = self._user(request)
        if not user:
            return RedirectResponse("/review", status_code=303)
        sid = request.cookies.get(COOKIE, "")
        vault = self.vault_for(user)
        error = ""
        if request.method == "POST":
            form = await request.form()
            pid = str(form.get("id", ""))
            if not self._check_csrf(sid, form):
                error = "요청이 만료됐습니다. 다시 시도해 주세요."
            else:
                try:
                    res = vault.decide_proposal(user.username, pid=pid, action=str(form.get("action", "")),
                                                comment=str(form.get("comment", "")))
                    return RedirectResponse(f"/review?proposal={res['state']}", status_code=303)
                except NoteError as e:
                    error = e.message
        else:
            pid = request.query_params.get("id", "")
        p = vault.proposals.get(pid) if pid else None
        if p is None:
            return self.ui(request, user, "없는 제안", '<div class="inner"><p class="empty">처리할 수정 제안이 없습니다. '
                           '이미 처리됐을 수 있어요.</p><a href="/review">돌아가기</a></div>', tab="review", status=404)
        try:
            current, target = vault.proposal_target(p)
        except (OSError, NoteError):
            current, target = "", None
        from ..core.note import version_hash

        changed = bool(current) and version_hash(current.encode("utf-8")) != p.base_version
        err = f'<p class="flash err">{html.escape(error)}</p>' if error else ""
        warn = ""
        if changed and p.state == "pending":
            warn = ('<p class="flash ok">제안한 뒤에 노트가 바뀌었지만 겹치지 않아서, 제안이 고친 부분만 최신 노트에 얹어 보여 드려요.</p>'
                    if target is not None else
                    '<p class="flash err">제안한 뒤에 노트의 같은 곳이 바뀌어 반영할 수 없어요. 반려하면 에이전트가 다시 제안해요.</p>')
        after = target if target is not None else p.text
        view = self._viewer()
        main = (f'<div class="inner"><a class="crumb" href="/review">← 승인</a>{err}{warn}'
                f'<h1 class="title">{view.no_html(self._no_of(vault, p.path))}{html.escape(p.title)}</h1>'
                f'<div class="meta"><span class="pill verified">수정 제안</span><span>{html.escape(p.author + (f" · {p.via}" if p.via else ""))}</span>'
                f'<span>{html.escape(_ago(p.created))}</span></div>'
                f'<div class="reason"><b>고치는 이유</b><p>{html.escape(p.reason)}</p></div>'
                f'{risky_box(_parse_body(after)) if p.state == "pending" else ""}'
                f'<h2 class="sub">바뀌는 부분</h2>{_diff_html(current, after)}'
                f'<details class="props"><summary>반영 뒤 전체 보기</summary><article class="body">'
                f'{view.body_html(user, vault, _parse_body(after), view._link_kind(user, vault))[0]}</article></details></div>')
        if p.state == "pending":
            hidden = (f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                      f'<input type="hidden" name="id" value="{html.escape(p.id)}">')
            side = f"""<aside class="side rvside"><div class="rvwrap">
<form method="post" action="/review/proposal" class="rvbox rv-c">{hidden}
<h3>반려</h3><label for="cm">반려 이유</label>
<textarea id="cm" name="comment" rows="4" required placeholder="이유를 적으면 에이전트가 보고 고쳐서 다시 제안해요"></textarea>
<button class="gh" name="action" value="reject">반려하기</button>
<p class="tiny">노트는 그대로 남아요.</p></form>
<form method="post" action="/review/proposal" class="rvbox rv-a">{hidden}
<h3>반영</h3><p class="tiny">내용이 맞으면 반영하세요. 노트가 바뀌고 '검증됨'은 그대로예요.</p>
<button class="pri approve" name="action" value="apply">✓ 반영하기</button></form></div></aside>"""
        else:
            why = f"<p class=\"tiny\">{html.escape(p.comment)}</p>" if p.comment else ""
            state = {"rejected": "반려한 제안이에요.", "stale": "노트가 바뀌어 낡은 제안이에요."}.get(p.state, "")
            side = f'<aside class="side rvside"><div class="rvbox"><h3>처리됨</h3><p class="tiny">{state}</p>{why}</div></aside>'
        return self.ui(request, user, p.title, main, tab="review", right=side)

    @staticmethod
    def _approved_notice(q, sid: str, vault) -> str:
        ref, ver = q.get("approved", ""), q.get("v", "")
        if not ref or not ver:
            return ""
        try:
            path = vault.path_of_ref(ref)
        except NoteError:
            return ""
        title = path.rsplit("/", 1)[-1].removesuffix(".md")
        return (f'<div class="flash undo" role="status"><span>✓ 확인했어요: <b>{html.escape(title)}</b></span>'
                f'<form method="post" action="/review/note"><input type="hidden" name="csrf" value="{_csrf(sid)}">'
                f'<input type="hidden" name="path" value="{html.escape(path)}">'
                f'<input type="hidden" name="version" value="{html.escape(ver)}">'
                '<button class="gh" name="action" value="reopen">되돌리기</button></form></div>')

    @staticmethod
    def _bulk_notice(q) -> str:
        if "pdone" in q:
            try:
                done, skip = int(q.get("pdone", "0")), int(q.get("pskip", "0"))
            except ValueError:
                return ""
            msg = f"수정 제안 {done}건 반영했습니다." if done or skip else "선택한 제안이 없습니다."
            if skip:
                msg += f" {skip}건은 노트가 바뀌었거나 이미 처리돼 건너뛰었습니다. 열어서 확인해 주세요."
            return f'<p class="flash" role="status">✓ {html.escape(msg)}</p>'
        return ""

    async def bulk(self, request: Request) -> Response:
        """검증된 노트 수정 제안 여러 개를 반영한다. 노트가 바뀌어 못 얹으면 건너뛴다."""
        user = self._user(request)
        if not user:
            return RedirectResponse("/review", status_code=303)
        sid = request.cookies.get(COOKIE, "")
        form = await request.form()
        if not self._check_csrf(sid, form):
            return self.ui(request, user, "승인", '<div class="inner"><p class="flash err">요청이 만료됐습니다. '
                           '다시 시도해 주세요.</p><a href="/review">돌아가기</a></div>', tab="review", status=400)
        picked = form.getlist("all" if form.get("action") == "all" else "sel")
        vault = self.vault_for(user)
        done = skip = 0
        for pid in dict.fromkeys(map(str, picked)):
            try:
                applied = vault.decide_proposal(user.username, pid=pid, action="apply").get("state") == "applied"
            except NoteError:
                applied = False
            done, skip = done + applied, skip + (not applied)
        return RedirectResponse(f"/review?pdone={done}&pskip={skip}", status_code=303)

    async def login(self, request: Request) -> Response:
        form = await request.form()
        nxt = str(form.get("next", "/review"))
        nxt = nxt if nxt in NEXT_PAGES else "/review"
        ip, dev = client_ip(request), request.cookies.get(DEVICE_COOKIE, "")
        mfa, newpw = str(form.get("mfa", "")), str(form.get("newpw", ""))
        if newpw:  # 마지막 단계: 임시 비밀번호를 본인 것으로 바꾼다
            pw = str(form.get("password", ""))
            if pw != str(form.get("password2", "")):
                return new_password_page(newpw, error="두 비밀번호가 달라요.", status=400, next_=nxt)
            try:
                user = self.accounts.finish_new_password(newpw, pw)
            except ValueError as e:
                return new_password_page(newpw, error=str(e), status=400, next_=nxt)
            if not user or not user.reviewer:
                return self._login_page("시간이 지났어요. 받은 비밀번호로 다시 로그인해 주세요.", 401, nxt)
            return self.start_session(request, user, nxt)
        if mfa:  # 2단계: 인증 앱 코드
            user, why = self.accounts.finish_mfa(mfa, "web", str(form.get("code", "")), ip, dev)
            if why == "expired":
                return self._login_page("시간이 지났어요. 처음부터 다시 로그인해 주세요.", 401, nxt)
            if not user:
                msg = ("코드를 너무 많이 틀려 10분 동안 잠겼습니다." if why == "locked"
                       else "코드가 맞지 않아요. 인증 앱에 지금 보이는 6자리를 넣어 주세요.")
                return totp_page(self._where(nxt), "/review/login", mfa, error=msg, status=401, next_=nxt)
        else:
            user, why = self.accounts.authenticate(str(form.get("username", "")).strip(), str(form.get("password", "")),
                                                   ip, dev)
            if user and user.reviewer and self.accounts.needs_totp(user, mcp=False):
                return totp_page(self._where(nxt), "/review/login", self.accounts.begin_mfa(user.username, "web"),
                                 next_=nxt)
        if not user or not user.reviewer:
            msg = ("로그인 실패가 많아 10분 동안 잠겼습니다." if why == "locked"
                   else "아이디나 비밀번호가 맞지 않거나, 검토 권한이 없는 계정입니다.")
            return self._login_page(msg, 401, nxt)
        if user.must_change:
            return new_password_page(self.accounts.begin_new_password(user.username), next_=nxt)
        return self.start_session(request, user, nxt)

    async def setup(self, request: Request) -> Response:
        """계정이 없을 때만 열린다. 처음 들어온 사람이 관리자가 되고 바로 로그인된다."""
        if self.accounts.has_users():
            return RedirectResponse("/notes", status_code=303)
        if request.method == "GET":
            return setup_page()
        form = await request.form()
        name = str(form.get("username", "")).strip().lower()
        pw = str(form.get("password", ""))
        if pw != str(form.get("password2", "")):
            return setup_page(error="두 비밀번호가 다릅니다.", username=name, status=400)
        try:
            made = self.accounts.create_first_admin(name, pw)
        except ValueError as e:
            return setup_page(error=str(e), username=name, status=400)
        if not made:  # 그 사이 다른 사람이 먼저 만들었다
            return RedirectResponse("/notes", status_code=303)
        return self.start_session(request, self.accounts.get_user(name), "/admin")

    async def logout(self, request: Request) -> Response:
        sid = request.cookies.get(COOKIE, "")
        form = await request.form()
        if sid and self._check_csrf(sid, form):
            self.accounts.drop_token(sid)
        r = RedirectResponse("/notes", status_code=303)
        r.headers["Clear-Site-Data"] = '"cache", "storage"'  # 노트 보기 앱이 기기에 둔 사본을 지운다
        r.delete_cookie(COOKIE, path="/")
        r.delete_cookie(COOKIE, path="/review")
        return r

    async def open_title(self, request: Request) -> Response:
        user = self._user(request)
        if not user:
            return RedirectResponse("/review", status_code=303)
        path = self.vault_for(user).index.path_of(request.query_params.get("title", ""))
        if not path:
            return self.ui(request, user, "없는 노트", '<div class="inner"><p class="empty">아직 없는 노트입니다.</p>'
                           '<a href="/review">돌아가기</a></div>', tab="review", status=404)
        return RedirectResponse(f"/review/note?{ref_q(self.vault_for(user), path)}", status_code=303)

    async def note(self, request: Request) -> Response:
        user = self._user(request)
        if not user:
            return RedirectResponse("/review", status_code=303)
        sid = request.cookies.get(COOKIE, "")
        error = ""
        if request.method == "POST":
            form = await request.form()
            path = str(form.get("path", ""))
            if not self._check_csrf(sid, form):
                error = "요청이 만료됐습니다. 다시 시도해 주세요."
            else:
                try:
                    res = self.vault_for(user).review(user.username, path=path, base_hash=str(form.get("version", "")),
                                            action=str(form.get("action", "")), comment=str(form.get("comment", "")))
                    if form.get("back") == "note":
                        return RedirectResponse(note_url(self.vault_for(user), res["path"]), status_code=303)
                    if res["status"] == "verified":  # 목록으로 가되, 잘못 눌렀으면 바로 되돌릴 수 있게
                        return RedirectResponse(f"/review?approved={self.vault_for(user).ref_of(res['path'])}&v={res['version']}",
                                                status_code=303)
                    return RedirectResponse(f"/review/note?{ref_q(self.vault_for(user), res['path'])}", status_code=303)
                except NoteError as e:
                    error = e.message
        try:
            if request.method != "POST":
                path = target(self.vault_for(user), request.query_params)
            data = self.vault_for(user).read(path)
        except NoteError as e:
            return self.ui(request, user, "오류", f'<div class="inner"><p class="flash err">{html.escape(e.message)}</p>'
                           '<a href="/review">돌아가기</a></div>', tab="review", status=404)
        main, side = self._note_body(data, error, sid, self.vault_for(user), user)
        return self.ui(request, user, data["title"], main, tab="review", right=side)

    @staticmethod
    def _past_reviews(vault, path: str) -> str:
        """지난 의견과 AI의 답(최근 것부터)."""
        rows = [r for r in vault.history(path) if r["note"]]
        if not rows:
            return ""
        items = "".join(
            f'<li><div class="tiny">{html.escape(_ago(r["when"]))} · {html.escape(r["who"])} · {html.escape(r["what"])}'
            + (' <span class="pill draft">반영 전</span>' if r["open"] else "")
            + f'</div>{md_render(r["note"])}</li>' for r in rows)
        return f'<section class="rvbox rvlog"><h3>지난 의견</h3><ul>{items}</ul></section>'

    def _note_body(self, data: dict, error: str, sid: str, self_vault, user) -> tuple[str, str]:
        back = '<a class="crumb" href="/review">← 승인</a>'
        if data.get("sealed"):
            return f'<div class="inner">{back}<p class="empty">{html.escape(data["message"])}</p></div>', ""
        props_d = data["properties"]
        view = self._viewer()  # 번호·종류·속성·본문은 노트 보기와 똑같이 그린다
        link_kind = view._link_kind(user, self_vault)
        props = view.props_html(props_d, link_kind)
        rendered, _ = view.body_html(user, self_vault, data["body"], link_kind)
        err = f'<p class="flash err">{html.escape(error)}</p>' if error else ""
        status = props_d.get("status")
        kind = view.kind_name(props_d)
        when = _ago(str(props_d.get("updated") or props_d.get("created") or "")[:10])
        asks = self_vault.open_asks().get(data["path"], [])
        if asks:
            back = '<a class="crumb" href="/review?tab=fix">← AI 보정</a>'
            rendered = ask_view.mark_spots(rendered, asks)
        ask_boxes = ask_view.note_side(self_vault, data["path"], asks, _csrf(sid)) if asks else ""
        pill = ('<span class="pill draft">AI 보정 필요</span>' if asks
                else '<span class="pill">확인 전</span>' if status == "draft"
                else '<span class="pill verified">검증됨</span>' if status == "verified"
                else f'<span class="pill">{html.escape(str(status))}</span>')
        main = (f'<div class="inner">{back}{err}<h1 class="title">{view.no_html(data.get("number"))}{html.escape(data["title"])}</h1>'
                f'<div class="meta">{pill}<span class="pill">{html.escape(kind)}</span>'
                + (f'<span>{html.escape(when)} 수정</span>' if when else "") + '</div>'
                + (f'<section class="askside askm">{ask_boxes}</section>' if asks else risky_box(data["body"]) if status == "draft" else "")
                + f'<details class="props" data-open-wide><summary>속성</summary><dl>{props}</dl></details>'
                f'<article class="body">{rendered}</article></div>'
                '<script src="/notes/viewer.js" defer></script>')
        if asks:
            side = (f'<aside class="side rvside asks"><section class="askside">{ask_boxes}{self._past_reviews(self_vault, data["path"])}'
                    '</section></aside>')
        elif status == "draft":
            hidden = (f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                      f'<input type="hidden" name="path" value="{html.escape(data["path"])}">'
                      f'<input type="hidden" name="version" value="{html.escape(data["version"])}">')
            side = f"""<aside class="side rvside"><div class="rvwrap">
<form method="post" action="/review/note" class="rvbox rv-c">{hidden}
<h3>의견 남기기</h3><label for="cm">고칠 점</label>
<textarea id="cm" name="comment" rows="5" required data-key="Alt+C" placeholder="고칠 점을 적으면 에이전트가 읽고 고쳐요"></textarea>
<button class="gh" name="action" value="comment" data-key="Ctrl+Enter">의견 남기기</button>
<p class="tiny">의견은 본문이 아니라 이력에 남아요.</p></form>{self._past_reviews(self_vault, data["path"])}
<form method="post" action="/review/note" class="rvbox rv-a">{hidden}
<h3>확인</h3><p class="tiny">직접 읽어 보고 내용이 맞으면 누르세요. '검증됨'이 돼요. 누르지 않아도 노트는 그대로 쓰여요.</p>
<button class="pri approve" name="action" value="approve" data-key="Ctrl+Alt+A">✓ 확인했어요</button></form></div></aside>"""
        else:
            side = ('<aside class="side rvside"><div class="rvbox"><h3>검토</h3><p class="tiny">이미 처리된 노트예요.</p>'
                    f'<a class="btn" href="{note_url(self_vault, data["path"])}">노트 보기에서 열기</a></div></aside>')
        return main, side

    def mount(self, server) -> None:
        server.custom_route("/review", methods=["GET"], include_in_schema=False)(self.index)
        server.custom_route("/review/login", methods=["POST"], include_in_schema=False)(self.login)
        server.custom_route("/setup", methods=["GET", "POST"], include_in_schema=False)(self.setup)
        server.custom_route("/review/logout", methods=["POST"], include_in_schema=False)(self.logout)
        server.custom_route("/review/open", methods=["GET"], include_in_schema=False)(self.open_title)
        server.custom_route("/review/ask", methods=["POST"], include_in_schema=False)(self.ask)
        server.custom_route("/review/ask/undo", methods=["POST"], include_in_schema=False)(self.ask_undo)
        server.custom_route("/review/knowledge", methods=["POST"], include_in_schema=False)(self.knowledge)
        server.custom_route("/review/bulk", methods=["POST"], include_in_schema=False)(self.bulk)
        server.custom_route("/review/note", methods=["GET", "POST"], include_in_schema=False)(self.note)
        server.custom_route("/review/proposal", methods=["GET", "POST"], include_in_schema=False)(self.proposal)
        server.custom_route("/review/areas", methods=["GET", "POST"], include_in_schema=False)(self.area_request)
