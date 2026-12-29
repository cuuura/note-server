"""회원 관리 콘솔 (/admin). 관리자 계정만 쓴다.

- 회원(계정) 목록: 공간·등급·검토자·관리자·WebDAV·꺼짐·연결된 앱 수.
- 새 회원: 사람(노트 화면 로그인, 승인) 또는 AI 에이전트(MCP로 쓰기). 공간을 고르거나 아이디 이름으로 새로 만든다.
  비밀번호를 비우면 서버가 만들어 한 번만 보여 준다. WebDAV 비밀번호도 같이 만들 수 있다.
- 회원 한 명: 등급·에이전트 이름·검토자·관리자, 공간 옮기기, 비밀번호 재설정, WebDAV 발급·끄기,
  연결 끊기(발급한 토큰 모두), 끄기·켜기, 내보내기(에이전트 계정은 바로 삭제).
- 사용량: 공간(회원 노트 폴더)마다 노트·첨부·비밀 노트·수집 원본·변경 이력·휴지통 크기와 용량 한도(quota.py).
- 여기서 바꾼 일은 관리 기록(/admin/log)에 남는다(audit.py).
- 새 회원 들이기: 초대 링크, 가입 신청 받기(켜고 끄기, 승인·거절), 직접 만들기(접어 둠).
- 나간 회원: 30일 동안 보관하고 되살리거나 바로 지운다(members.py).
- 화면은 카테고리로 나눈다(CATS, 틀은 settings_page.frame): 회원, 새 회원, 나간 회원, 공간, 서버 상태, 사용량, 관리 기록.
  회원 한 명의 화면도 계정, 로그인·보안, AI·동기화, 끄기·내보내기로 나눈다. 저장한 뒤에는 at으로 그 카테고리에 돌아온다.
- 공간 만들기. 공간 지우기는 노트가 사라지므로 화면에 두지 않는다.

관리자는 note-server user admin 아이디 on 으로 정한다. 처음 버전을 올리면 기본 공간의 검토자가 관리자가 된다.
자기 계정은 끄거나 지울 수 없고, 마지막 관리자는 해제·끄기·삭제가 안 된다.
"""

from __future__ import annotations

import html
import secrets
import shutil
from datetime import datetime
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.space_profile import KIND_KO, OPTIONAL_KINDS, PRESETS, parse_allow
from ..core.spaces import check_name
from ..core.usage import human, measure
from ..core.vault import GRADES
from .accounts import User
from .audit import GRADE_KO, perm_changes
from .join_page import day_ko, erase_note
from .members import ERASING, INVITE_DAYS, KEEP_DAYS, clean, erase_at
from .quota import BAR_CSS, CHOICES, FULL, WARN, Room, size_ko
from .review import COOKIE, ReviewApp, _csrf
from .settings_page import Cat, frame

PRESET_DESC = {"work": "고객사·프로젝트·장애·절차 중심(지금까지의 규정)",
               "personal": "생활 주제·레시피·여행·가족 일정 중심. 형식 검사는 같아요"}
# 회원 한 명의 화면: 하는 일 → 그 일이 있는 카테고리
USER_AT = {"perms": "account", "space": "account", "password": "login", "totp_reset": "login", "passkey_clear": "login", "logout": "login",
           "mcp_grade": "sync", "mcp_logout": "sync", "webdav": "sync", "webdav_off": "sync",
           "disable": "end", "enable": "end", "delete": "end"}
GRADE_DESC = {"read": "검색·읽기만", "draft": "검증 전 노트까지", "full": "검증된 노트도 바로 고침"}

CSS = """<style>
.adm .phead{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}.adm .cnt{color:var(--mut);font-size:14px}
.adm h2.sub{margin:28px 0 10px}.adm .setph+h2.sub{margin-top:0}.adm .setw{margin-top:14px}.adm .ulist{display:grid;gap:8px}
.adm .urow{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.adm .urow b{font-size:16px}
.adm .pills{display:flex;gap:6px;flex-wrap:wrap}.adm .pill{font-size:12px}
.adm .pill.on{background:var(--ok-bg);color:var(--ok-fg)}.adm .pill.off{background:#fde7e4;color:#9f1f13}
.adm .card.off{opacity:.6}.adm .grid2{display:grid;grid-template-columns:1fr 1fr;gap:0 14px}
.adm .box{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:6px 18px 18px;margin:0 0 14px}
.adm .box h3{margin:14px 0 4px;font-size:15px}.adm .box p.tiny{margin:4px 0 0}
.adm .row2{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:14px}.adm .row2 form{margin:0}
.adm .ck{display:flex!important;gap:8px;align-items:flex-start;font-weight:400!important}.adm .ck input{margin-top:4px;accent-color:var(--acc)}
.adm .ck span{font-size:12px;color:var(--mut);display:block}
.adm .secret{font:600 18px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--soft);padding:10px 14px;border-radius:8px;
user-select:all;word-break:break-all;margin:6px 0 12px}
.adm dl.kv{display:grid;grid-template-columns:max-content 1fr;gap:6px 16px;margin:12px 0 16px;font-size:14px}.adm dl.kv dt{color:var(--mut)}
.adm dl.kv dd{margin:0}.adm .danger{border-color:#e9b4ad}.adm .danger .gh{color:#9f1f13}
.adm .spaces{display:flex;gap:8px;flex-wrap:wrap}.adm .form .go{width:auto;padding:10px 20px}
.adm .use .urow>div{flex:1;display:flex;gap:8px;align-items:center}.adm .use .sum{font-size:16px;font-weight:600;font-variant-numeric:tabular-nums}
.adm .use .sum small{font-weight:400;color:var(--mut);font-size:14px}
""" + BAR_CSS + """
.adm .lim{display:flex;gap:8px;align-items:center;margin:14px 0 0;font-size:14px;flex-wrap:wrap}.adm .lim label{display:flex;gap:8px;align-items:center}
.adm .lim select{height:38px;border:1px solid var(--line);border-radius:8px;padding:0 10px;background:var(--bg);color:inherit;font:inherit;font-size:14px}
.adm .tag{font-size:12px;border-radius:99px;padding:2px 9px;background:#fff1dc;color:#8a5200;font-weight:600}
.adm .tag.full{background:#fde7e4;color:#9f1f13}
.adm .use table{width:100%;border-collapse:collapse;font-size:14px;margin:10px 0 0}
.adm .use td{padding:5px 0;border-top:1px solid var(--line)}.adm .use td+td{text-align:right;font-variant-numeric:tabular-nums}
.adm .use td:nth-child(2){color:var(--mut)}.adm .use td:last-child{width:96px}
.adm .use summary{cursor:pointer;font-size:14px;color:var(--mut);margin-top:12px}
.adm .ls{list-style:none;padding:0;margin:14px 0 0}.adm .ls li{display:flex;justify-content:space-between;align-items:center;gap:8px 12px;
border-top:1px solid var(--line);padding:12px 0}.adm .ls li:first-child{border-top:0}.adm .ls li:last-child{padding-bottom:0}
.adm .ls li>span{min-width:0;overflow-wrap:anywhere}.adm .ls small{display:block;color:var(--mut);font-size:13px}
.adm .ls .due{color:#9f1f13;font-weight:600}.adm .bt2{display:flex;gap:8px;flex:none;align-items:flex-start;flex-wrap:wrap}.adm .bt2 form{margin:0}
.adm .red{color:#9f1f13}.adm .bt2 details{font-size:14px}.adm .bt2 summary{list-style:none;cursor:pointer}.adm .bt2 summary::-webkit-details-marker{display:none}
.adm .ls li:has(details[open]){flex-wrap:wrap}.adm .bt2:has(details[open]){flex-basis:100%}.adm .bt2 details[open] summary{display:none}
.adm .inv{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.adm .inv input[name=memo]{flex:1 1 200px;max-width:300px;height:40px;
box-sizing:border-box;border:1px solid var(--line);border-radius:8px;padding:0 12px;background:var(--bg);color:inherit;font:inherit}
.adm .made{background:var(--ok-bg);border-radius:10px;padding:12px 14px;margin-top:14px}.adm .made .secret{background:var(--card);font-size:14px;margin:8px 0}
.adm .hd{display:flex;justify-content:space-between;align-items:center;gap:12px;padding-top:12px}.adm .hd h3{margin:0}.adm .hd form{margin:0}
.adm .swb{display:flex;gap:8px;align-items:center;font-size:14px;background:none;border:0;color:inherit;cursor:pointer;padding:4px 0}
.adm .swb i{width:38px;height:22px;border-radius:99px;background:var(--line);position:relative;flex:none}
.adm .swb i::after{content:"";position:absolute;left:3px;top:3px;width:16px;height:16px;border-radius:50%;background:#fff}
.adm .swb[aria-checked=true] i{background:var(--acc)}.adm .swb[aria-checked=true] i::after{left:19px}
.adm details.box>summary{cursor:pointer;font-weight:600;font-size:15px;padding-top:12px}
@media (max-width:640px){.adm .grid2{grid-template-columns:1fr}.adm .ls li{flex-wrap:wrap}}
@media (prefers-color-scheme:dark){.adm .pill.off{background:#3a1d19;color:#f4a596}.adm .danger{border-color:#6b2d25}
.adm .red,.adm .ls .due{color:#f4a596}.adm .tag{background:#3a2a10;color:#f0bd70}.adm .tag.full{background:#3a1d19;color:#f4a596}}
</style>"""


def _new_password() -> str:
    return secrets.token_urlsafe(12)  # 16자


def _day(ts: float, tz) -> str:
    return datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%Y-%m-%d") if ts else "-"


class AdminPage:
    def __init__(self, review: ReviewApp, public_url: str = ""):
        self.r = review
        self.acc = review.accounts
        self.spaces = review.spaces
        self.members = review.members
        self.quotas = review.members.quotas
        self.public_url = public_url.rstrip("/")
        import os

        self.dav_folder = os.environ.get("NOTE_DAV_FOLDER", "work").strip() or "work"

    # --- 공통 ---
    def _admin(self, request: Request) -> tuple[User | None, Response | None]:
        user = self.r._user(request)
        if not user:
            return None, self.r._login_page(next_="/admin")
        if not user.admin:
            return None, self.r.ui(request, user, "관리", '<div class="inner"><p class="flash err">관리자만 들어올 수 있어요.</p>'
                                   '<a href="/notes">노트로 돌아가기</a></div>', tab="admin", status=403)
        return user, None

    def _page(self, request: Request, user: User, title: str, body: str, status: int = 200, wide: bool = False) -> Response:
        return self.r.ui(request, user, title, f'{CSS}<div class="inner adm{" wide" if wide else ""}">{body}</div>', tab="admin", status=status)

    def _cats(self) -> list[Cat]:
        """회원 관리의 카테고리. 앞쪽은 /admin 안에, 뒤의 셋은 저마다의 주소에 있다."""
        from .viewer import I_CAL, I_CHECK, I_FOLDER, I_OUT, I_PLUS, I_USERS, _svg

        left = len(self.members.left())
        cats = [Cat("people", "회원", "사람과 에이전트 계정", I_USERS, href="/admin#g-people"),
                Cat("join", "새 회원", "초대 링크, 가입 신청, 직접 만들기", I_PLUS, href="/admin#g-join",
                    count=len(self.members.applications()) if self.members.can_join else 0)]
        if left:
            cats.append(Cat("left", "나간 회원", f"{left}명 · 되살리기, 지금 삭제", I_OUT, href="/admin#g-left"))
        return cats + [
            Cat("space", "공간", "민감정보 필터, 노트 작성 요령, 공간 만들기", I_FOLDER, href="/admin#g-space"),
            Cat("status", "서버 상태", "서비스, 버전, 멈췄던 기록", I_CHECK, href="/admin/status"),
            Cat("usage", "사용량", "공간별 크기와 용량 한도",
                _svg('<path d="M4 20h16M7 16v-5M12 16V6M17 16v-8"/>'), href="/admin/usage"),
            Cat("log", "관리 기록", "회원과 권한을 바꾼 일", I_CAL, href="/admin/log")]

    def section(self, request: Request, user: User, key: str, body: str) -> Response:
        """따로 주소가 있는 카테고리(서버 상태·사용량·관리 기록)의 화면."""
        cats = [c._replace(body=body) if c.key == key else c for c in self._cats()]
        name = next(c.name for c in cats if c.key == key)
        return self._page(request, user, name, '<div class="phead"><h1 class="title">회원 관리</h1></div>'
                          + frame(cats, on=key, back="회원 관리", back_href="/admin"), wide=True)

    def _space(self, u: User) -> str:
        return u.space or self.spaces.default

    def _log(self, me: User, kind: str, text: str, target: str = "", detail: str = "") -> None:
        self.members.log.add(me.username, kind, text, target, detail)

    def _dav_folder(self, u: User) -> str:
        return self.dav_folder if self._space(u) == self.spaces.default else self._space(u)

    @staticmethod
    def _flash(q) -> str:
        msg = q.get("ok", "")
        err = q.get("err", "")
        if err:
            return f'<p class="flash err" role="alert">{html.escape(err)}</p>'
        return f'<p class="flash" role="status">✓ {html.escape(msg)}</p>' if msg else ""

    def _pills(self, u: User, has_dav: bool) -> str:
        p = [f'<span class="pill">{html.escape(self._space(u))}</span>',
             f'<span class="pill">{GRADE_KO.get(u.grade, u.grade)}</span>']
        if u.admin:
            p.append('<span class="pill on">관리자</span>')
        if u.reviewer:
            p.append('<span class="pill">사람·검토자</span>')
        else:
            p.append('<span class="pill">에이전트</span>')
        if has_dav:
            p.append('<span class="pill">WebDAV</span>')
        if u.totp:
            p.append('<span class="pill">TOTP</span>')
        if self.acc.passkey_counts().get(u.username):
            p.append('<span class="pill">패스키</span>')
        if u.disabled:
            p.append('<span class="pill off">꺼짐</span>')
        return '<span class="pills">' + "".join(p) + "</span>"

    def _space_options(self, selected: str = "", new: bool = False) -> str:
        """new: 맨 앞에 '아이디 이름으로 새 공간'을 두고 기본으로 고른다(회원마다 자기 노트 폴더)."""
        new = new and self.spaces.settings.spaces_dir is not None
        opts = ('<option value="__new__" selected>새 공간 (아이디와 같은 이름, 이 회원만의 노트 폴더)</option>'
                if new else "")
        held = self.members.held_spaces()
        opts += "".join(f'<option value="{html.escape(n)}"{" selected" if n == selected else ""}>'
                       f'{html.escape(n)}{" (기본)" if n == self.spaces.default else ""}</option>'
                       for n in self.spaces.names() if n not in held)
        return opts

    # --- 나간 회원 ---
    def _sizes(self) -> dict[str, str]:
        """지울 때 노트도 지우는 회원의 노트 수와 크기."""
        out = {}
        for u in self.members.left():
            if self.members.notes_go(u):
                m = measure(self.spaces.paths(u.space), self.spaces.settings.auth_db.parent)
                out[u.username] = f"노트 {m.notes.files:,}개, {human(m.total)}"
        return out

    def _left_box(self, sid: str, sizes: dict[str, str]) -> str:
        left = self.members.left()
        if not left:
            return ""
        tz, rows = self.spaces.settings.tz, []
        for u in left:
            name = html.escape(u.username)
            hid = f'<input type="hidden" name="csrf" value="{_csrf(sid)}"><input type="hidden" name="u" value="{name}">'
            what = "모두 삭제" if u.username in sizes else "계정만 삭제"
            info = f"{day_ko(u.left_at, tz)} 나감 · {sizes.get(u.username, '노트는 공간에 남아요')} · "
            if u.left_state == ERASING:
                rows.append(f'<li><span><b>{name}</b><small>{info}지우는 중이에요</small></span></li>')
                continue
            rows.append(
                f'<li><span><b>{name}</b><small>{info}<b class="due">{day_ko(erase_at(u), tz)}에 {what}</b></small></span>'
                f'<span class="bt2"><form method="post" action="/admin/left">{hid}<button class="gh" name="action" value="restore">되살리기</button></form>'
                f'<details><summary class="gh red" role="button">지금 삭제</summary><form method="post" action="/admin/left">{hid}'
                f'<p class="tiny">{"노트·비밀 노트·넣은 원본까지 모두 지워요. " if u.username in sizes else ""}되돌릴 수 없어요.</p>'
                f'<button class="gh red" name="action" value="erase">{name} {what}</button></form></details></span></li>')
        return f'<h2 class="sub" id="left">나간 회원 {len(left)}</h2><div class="box"><ul class="ls" style="margin-top:6px">{"".join(rows)}</ul></div>'

    async def left(self, request: Request) -> Response:
        me, deny = self._admin(request)
        if deny:
            return deny
        form = await request.form()
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return self._back(at="left", err="요청이 만료됐습니다. 다시 시도해 주세요.")
        name = str(form.get("u", ""))
        try:
            if form.get("action") == "restore":
                self.members.restore(name)
                self._log(me, "join", "{} 님을 되살림", name)
                return self._back(at="left", ok=f"되살렸어요: {name}. 예전 비밀번호로 로그인하고, AI 앱과 공개 링크는 다시 켜야 해요.")
            if form.get("action") == "erase":
                self.members.erase_now(name)
                self._log(me, "join", "{} 님을 바로 지우게 함", name)
                return self._back(at="left", ok=f"지우기 시작했어요: {name}. 1분쯤 걸려요.")
        except ValueError as e:
            return self._back(at="left", err=str(e))
        return self._back(at="left", err="알 수 없는 요청이에요.")

    # --- 새 회원 들이기 ---
    def _join_box(self, sid: str, made: tuple[str, str] | None) -> str:
        """초대 링크와 가입 신청. made는 방금 만든 (받는 사람, 주소)로, 이때만 보인다."""
        if not self.members.can_join:
            return '<p class="tiny">서버에 NOTE_SPACES_DIR이 없어 초대 링크와 가입 신청을 쓸 수 없어요.</p>'
        tz, csrf, e = self.spaces.settings.tz, f'<input type="hidden" name="csrf" value="{_csrf(sid)}">', html.escape

        def btn(action: str, label: str, key: str, cls: str = "gh") -> str:
            return (f'<form method="post" action="/admin/join">{csrf}<input type="hidden" name="id" value="{e(key)}">'
                    f'<button class="{cls}" name="action" value="{action}">{label}</button></form>')

        new = ""
        if made:
            who, url = made
            new = (f'<div class="made" role="status"><b>{f"{e(who)}에게 보낼 링크예요" if who else "초대 링크를 만들었어요"}</b>'
                   f'<div class="secret">{e(url)}</div><div class="row2" style="margin-top:0">'
                   f'<button type="button" class="gh" data-shcopy="{e(url)}">링크 복사</button>'
                   f'<button type="button" class="gh" data-shsend="{e(url)}" data-title="NeuroNote 초대" hidden>공유하기</button>'
                   '<span class="tiny">이 주소는 지금만 보여요</span></div></div>')
        invites = "".join(f'<li><span><b>{e(i["memo"]) or "이름 없음"}</b><small>{day_ko(i["expires"], tz)}까지 · 아직 안 씀</small></span>'
                          f'{btn("cancel", "취소", i["id"])}</li>' for i in self.members.invites())
        on, apps = self.members.apply_on, self.members.applications()
        rows = "".join(
            f'<li><span><b>{e(a["username"])}</b><small>{day_ko(a["created"], tz)} 신청{f" · “{e(a["note"])}”" if a["note"] else ""}</small></span>'
            f'<span class="bt2">{btn("approve", "승인", a["username"], "pri")}{btn("reject", "거절", a["username"])}</span></li>' for a in apps)
        return (f'<div class="box" id="invite"><h3>초대 링크</h3><p class="tiny">링크를 받은 사람이 아이디와 비밀번호를 직접 정해요. '
                f'한 번 쓰면 끝나고, {INVITE_DAYS}일 뒤 닫혀요.</p>'
                f'<form method="post" action="/admin/join" class="inv">{csrf}<input name="memo" maxlength="40" '
                'placeholder="누구에게 보내나요? (예: 엄마)" aria-label="받는 사람">'
                '<button class="pri" name="action" value="invite">초대 링크 만들기</button></form>'
                f'{new}{f"""<ul class="ls">{invites}</ul>""" if invites else ""}</div>'
                f'<div class="box" id="apply"><div class="hd"><h3>가입 신청 받기</h3><form method="post" action="/admin/join">{csrf}'
                f'<button class="swb" role="switch" aria-checked="{"true" if on else "false"}" aria-label="가입 신청 받기" name="action" '
                f'value="{"apply_off" if on else "apply_on"}"><i></i>{"켜짐" if on else "꺼짐"}</button></form></div>'
                '<p class="tiny">켜 두면 로그인 화면에 ‘가입 신청’이 생겨 누구나 신청할 수 있어요. 승인하기 전에는 들어올 수 없어요.</p>'
                f'{f"""<ul class="ls">{rows}</ul>""" if rows else ""}</div>')

    async def join(self, request: Request) -> Response:
        user, deny = self._admin(request)
        if deny:
            return deny
        form = await request.form()
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return self._back(at="join", err="요청이 만료됐습니다. 다시 시도해 주세요.")
        action, key = str(form.get("action", "")), str(form.get("id", ""))
        if not self.members.can_join:
            return self._back(at="join", err="서버에 NOTE_SPACES_DIR이 없어 새 회원의 공간을 만들 수 없어요.")
        try:
            if action == "invite":
                memo = clean(str(form.get("memo", "")), 40)
                tok = self.members.invite(memo, user.username)
                self._log(user, "join", "초대 링크를 만듦", detail=f"받는 사람: {memo}" if memo else "")
                base = self.public_url or str(request.base_url).rstrip("/")
                return await self.index(request, made=(memo, f"{base}/join/{tok}"), at="join")
            if action == "cancel":
                ok = self.members.cancel_invite(key)
                if ok:
                    self._log(user, "join", "초대 링크를 취소함")
                return self._back(at="join", **({"ok": "초대 링크를 취소했어요."} if ok else {"err": "이미 썼거나 끝난 링크예요."}))
            if action in ("apply_on", "apply_off"):
                self.members.set_apply(action == "apply_on")
                self._log(user, "join", "가입 신청 받기를 켬" if action == "apply_on" else "가입 신청 받기를 끔")
                return self._back(at="join", ok="가입 신청을 받아요." if action == "apply_on" else "가입 신청을 받지 않아요.")
            if action == "approve":
                await run_in_threadpool(self.members.approve, key)
                self._log(user, "join", "{} 님의 가입 신청을 승인함", key)
                return self._back(at="join", ok=f"승인했어요: {key}. 이제 로그인할 수 있다고 알려 주세요.")
            if action == "reject":
                ok = self.members.reject(key)
                if ok:
                    self._log(user, "join", "{} 님의 가입 신청을 거절함", key)
                return self._back(at="join", **({"ok": f"거절했어요: {key}"} if ok else {"err": "이미 처리한 신청이에요."}))
        except (ValueError, OSError) as e:
            return self._back(at="join", err=str(e))
        return self._back(at="join", err="알 수 없는 요청이에요.")

    # --- 목록 ---
    async def index(self, request: Request, made: tuple[str, str] | None = None, at: str = "") -> Response:
        user, deny = self._admin(request)
        if deny:
            return deny
        sid = request.cookies.get(COOKIE, "")
        sizes = await run_in_threadpool(self._sizes)
        users = [u for u in self.acc.list_users() if not u.gone]
        tokens = self.acc.token_counts()
        members: dict[str, int] = {}
        for u in users:
            members[self._space(u)] = members.get(self._space(u), 0) + 1

        def row(u: User) -> str:
            t = tokens.get(u.username, {})
            apps = t.get("access", 0)
            sub = (f"에이전트 이름 {html.escape(u.agent)} · 만든 날 {_day(u.created, self.spaces.settings.tz)}"
                   + (f" · 연결된 앱 {apps}" if apps else ""))
            return (f'<a class="card{" off" if u.disabled else ""}" href="/admin/user?u={quote(u.username)}">'
                    f'<div class="urow"><b>{html.escape(u.username)}</b>'
                    + (f'<span class="tiny">{html.escape(u.nickname)}</span>' if u.nickname else "")
                    + f'{self._pills(u, self.acc.has_dav(u.username))}</div>'
                    f'<div class="tiny">{sub}</div></a>')

        people = [u for u in users if u.reviewer]
        agents = [u for u in users if not u.reviewer]
        grade_opts = "".join(f'<option value="{g}">{GRADE_KO[g]} — {GRADE_DESC[g]}</option>' for g in GRADES)
        add = f"""{self._join_box(sid, made)}
<details class="box"{"" if self.members.can_join else " open"}><summary>직접 만들어 전달하기</summary>
<p class="tiny">아이디를 대신 만들고 임시 비밀번호를 알려 줘요. AI 전용 계정도 여기서 만들어요.</p>
<form method="post" action="/admin/user/add" class="form"><input type="hidden" name="csrf" value="{_csrf(sid)}">
<label>종류</label><div class="kinds">
<label><input type="radio" name="kind" value="person" checked><div><b>사람</b><span>노트 화면에 로그인하고 승인 화면을 써요. AI 앱도 같은 아이디·비밀번호로 연결해요</span></div></label>
<label><input type="radio" name="kind" value="agent"><div><b>에이전트 계정</b><span>사람과 상관없는 AI 전용 계정이 따로 필요할 때</span></div></label></div>
<div class="grid2"><div><label for="nu">아이디 <small>영문 소문자·숫자</small></label>
<input id="nu" name="username" required pattern="[a-z0-9][a-z0-9._\\-]{{1,31}}" autocomplete="off" autocapitalize="off" spellcheck="false"></div>
<div><label for="ns">공간 <small>기본은 이 회원만의 새 노트 폴더</small></label><select id="ns" name="space">{self._space_options(new=True)}</select></div>
<div><label for="ng">등급 <small>비우면 사람 전체, 에이전트 초안 쓰기</small></label>
<select id="ng" name="grade"><option value="">자동</option>{grade_opts}</select></div>
<div><label for="np">비밀번호 <small>비우면 만들어서 한 번 보여 줘요</small></label>
<input id="np" name="password" type="password" minlength="12" autocomplete="new-password"></div></div>
<label class="ck"><input type="checkbox" name="webdav" value="1"><div>WebDAV 비밀번호도 만들기<span>옵시디언 동기화(Remotely Save)용. 사람 계정만</span></div></label>
<label class="ck"><input type="checkbox" name="admin" value="1"><div>관리자<span>이 화면에 들어올 수 있어요. 사람 계정만</span></div></label>
<button class="go">회원 만들기</button></form></details>"""
        held = self.members.held_spaces()
        sp = "".join(f'<a class="pill" href="/admin/space?s={quote(n)}">{html.escape(n)}'
                     f'{" (기본)" if n == self.spaces.default else ""} · {members.get(n, 0)}명 · 설정</a>'
                     for n in self.spaces.names() if n not in held)
        can_space = self.spaces.settings.spaces_dir is not None
        space_form = (f'<form method="post" action="/admin/space/add" class="form row2">'
                      f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                      f'<input name="name" required placeholder="새 공간 이름" aria-label="새 공간 이름" '
                      f'pattern="[a-z0-9][a-z0-9_\\-]{{0,31}}" autocapitalize="off" style="max-width:240px">'
                      f'<button class="gh">공간 만들기</button></form>') if can_space else (
            '<p class="tiny">서버에 NOTE_SPACES_DIR이 없어 새 공간을 만들 수 없어요.</p>')
        bodies = {
            "people": (f'<h2 class="sub">사람 {len(people)}</h2><div class="ulist">{"".join(map(row, people)) or "<p class=none>없어요</p>"}</div>'
                       f'<h2 class="sub">에이전트 계정 {len(agents)}</h2><div class="ulist">{"".join(map(row, agents)) or "<p class=none>없어요</p>"}</div>'),
            "join": add, "left": self._left_box(sid, sizes),
            "space": ('<div class="box"><p class="tiny" style="margin-top:12px">공간마다 볼트·비밀 노트·수집 원본이 따로 있어요. '
                      '회원은 자기 공간만 봐요. 공간을 누르면 민감정보 필터와 노트 작성 요령을 정해요.</p>'
                      f'<div class="spaces" style="margin-top:10px">{sp}</div>{space_form}</div>')}
        cats = [c._replace(body=bodies[c.key], href="") if bodies.get(c.key) else c for c in self._cats()]
        body = (f'<div class="phead"><h1 class="title">회원 관리</h1><span class="cnt">{len(users)}명</span></div>'
                + self._framed(request.query_params, cats, back="회원 관리", at=at)
                + '<script src="/notes/viewer.js" defer></script>')
        return self._page(request, user, "회원 관리", body, wide=True)

    def _framed(self, q, cats: list[Cat], *, back: str, at: str = "") -> str:
        """카테고리 틀에 결과 알림을 넣는다. at(없으면 주소의 at)의 카테고리가 열리고, 알림은 그 안에 보인다."""
        at = at or q.get("at", "")
        if at not in {c.key for c in cats if c.body}:
            at = ""
        flash = self._flash(q)
        if at:
            cats = [c._replace(body=flash + c.body) if c.key == at else c for c in cats]
        return ("" if at else flash) + frame(cats, on=at or cats[0].key, home=not at, back=back)

    def _back(self, err: str = "", ok: str = "", u: str = "", at: str = "") -> RedirectResponse:
        """at: 돌아가서 보일 카테고리."""
        q = {k: v for k, v in (("u", u), ("err", err), ("ok", ok), ("at", at)) if v}
        return RedirectResponse(("/admin/user?" if u else "/admin?") + urlencode(q), status_code=303)

    def _resolve_space(self, choice: str, username: str) -> str:
        """계정에 적을 공간 값(기본 공간은 빈 값). __new__이면 아이디 이름으로 만든다."""
        if choice == "__new__":
            check_name(username)
            if not self.spaces.exists(username):
                self.spaces.create(username)
                self.quotas.fresh(username)
            choice = username
        if not choice or choice == self.spaces.default:
            return ""
        check_name(choice)
        if choice in self.members.held_spaces():
            raise ValueError("나간 회원의 공간이라 쓸 수 없습니다.")
        if not self.spaces.exists(choice):
            raise ValueError(f"없는 공간입니다: {choice}")
        return choice

    # --- 만들기 ---
    async def add_user(self, request: Request) -> Response:
        user, deny = self._admin(request)
        if deny:
            return deny
        sid = request.cookies.get(COOKIE, "")
        form = await request.form()
        if not self.r._check_csrf(sid, form):
            return self._back(at="join", err="요청이 만료됐습니다. 다시 시도해 주세요.")
        name = str(form.get("username", "")).strip()
        person = form.get("kind", "person") != "agent"
        grade = str(form.get("grade", "")) or ("full" if person else "draft")
        pw = str(form.get("password", ""))
        generated = not pw
        pw = pw or _new_password()
        try:
            if self.acc.get_user(name):
                raise ValueError(f"이미 있는 계정입니다: {name}")
            if grade not in GRADES:
                raise ValueError("등급을 골라 주세요.")
            space = self._resolve_space(str(form.get("space", "")), name)
            self.acc.add_user(name, pw, grade, reviewer=person, space=space,
                              admin=person and form.get("admin") == "1", temporary=person)
        except ValueError as e:
            return self._back(at="join", err=str(e))
        dav = self.acc.set_dav(name) if person and form.get("webdav") == "1" else ""
        u = self.acc.get_user(name)
        self._log(user, "join", "{} 계정을 만듦", name, ", ".join(
            [f"공간 {self._space(u)}", f"등급 {GRADE_KO[u.grade]}"] + ["관리자"] * u.admin + ["WebDAV"] * bool(dav)))
        return self._done(request, user, u, f"회원을 만들었어요: {name}", pw if generated else "", dav)

    def _done(self, request: Request, user: User, u: User, title: str, pw: str = "", dav: str = "") -> Response:
        """비밀번호를 한 번만 보여 주는 화면. 이동하면 다시 볼 수 없다."""
        parts = [f'<div class="phead"><h1 class="title">{html.escape(title)}</h1></div>',
                 '<p class="flash err">아래 비밀번호는 지금 한 번만 보여요. 복사해서 전달하세요.</p>'
                 if pw or dav else ""]
        if pw:
            parts.append(f'<div class="box"><h3>로그인 비밀번호</h3><div class="secret">{html.escape(pw)}</div>'
                         + ("<p class=\"tiny\">노트 화면에 처음 로그인할 때 본인이 새 비밀번호를 정해요. AI 앱(MCP)은 그다음 새 비밀번호로 연결해요.</p>"
                            if u.must_change else
                            "<p class=\"tiny\">노트 화면 로그인과 AI 앱(MCP) 연결에 같이 써요.</p>" if u.reviewer else
                            "<p class=\"tiny\">AI 앱에서 MCP를 연결할 때 나오는 로그인 화면에 이 아이디와 비밀번호를 넣어요.</p>")
                         + "</div>")
        if dav:
            parts.append(f'<div class="box"><h3>WebDAV 비밀번호</h3><div class="secret">{html.escape(dav)}</div>'
                         f'<dl class="kv"><dt>서버 주소</dt><dd>{html.escape(self.public_url or "")}/dav</dd>'
                         f'<dt>아이디</dt><dd>{html.escape(u.username)}</dd>'
                         f'<dt>원격 기본 폴더</dt><dd>{html.escape(self._dav_folder(u))}</dd></dl></div>')
        if self.public_url:
            note = (f'<p class="tiny">ChatGPT·Claude·Gemini 등 AI 앱에 이 주소를 추가하고, 연결할 때 나오는 로그인 화면에 '
                    f'이 아이디와 로그인 비밀번호를 넣어요. AI가 쓴 노트는 작성자가 {html.escape(u.ai_name)}로 남아요.</p>'
                    if u.reviewer else "")
            parts.append(f'<div class="box"><h3>AI 앱 연결</h3><dl class="kv"><dt>MCP 주소</dt>'
                         f'<dd>{html.escape(self.public_url)}/mcp</dd><dt>아이디</dt><dd>{html.escape(u.username)}</dd></dl>'
                         f'{note}</div>')
        parts.append(f'<div class="row2"><a class="btn" href="/admin/user?u={quote(u.username)}">회원 정보</a>'
                     '<a class="gh" href="/admin#g-people">목록으로</a></div>')
        return self._page(request, user, title, "".join(parts))

    async def add_space(self, request: Request) -> Response:
        me, deny = self._admin(request)
        if deny:
            return deny
        form = await request.form()
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return self._back(at="space", err="요청이 만료됐습니다. 다시 시도해 주세요.")
        name = str(form.get("name", "")).strip()
        try:
            if self.spaces.exists(name):
                raise ValueError(f"이미 있는 공간입니다: {name}")
            self.spaces.create(name)
            self.quotas.fresh(name)
        except (ValueError, OSError) as e:
            return self._back(at="space", err=str(e))
        self._log(me, "space", "{} 공간을 만듦", name)
        return self._back(at="space", ok=f"공간을 만들었어요: {name}")

    # --- 한 명 ---
    async def user(self, request: Request) -> Response:
        me, deny = self._admin(request)
        if deny:
            return deny
        sid = request.cookies.get(COOKIE, "")
        if request.method == "POST":
            form = await request.form()
            name = str(form.get("u", ""))
            if not self.r._check_csrf(sid, form):
                return self._back(err="요청이 만료됐습니다. 다시 시도해 주세요.", u=name)
            return self._act(request, me, name, form)
        name = request.query_params.get("u", "")
        u = self.acc.get_user(name)
        if not u:
            return self._page(request, me, "없는 회원", '<p class="empty">없는 회원이에요.</p><a href="/admin#g-people">목록으로</a>',
                              status=404)
        if u.gone:
            return self._back(at="left")
        t = self.acc.token_counts().get(u.username, {})
        hid = f'<input type="hidden" name="csrf" value="{_csrf(sid)}"><input type="hidden" name="u" value="{html.escape(u.username)}">'
        me_self = u.username == me.username
        grade_opts = "".join(f'<option value="{g}"{" selected" if g == u.grade else ""}>{GRADE_KO[g]} — {GRADE_DESC[g]}</option>'
                             for g in GRADES)
        has_dav = self.acc.has_dav(u.username)

        def btn(action: str, label: str, cls: str = "gh") -> str:
            return (f'<form method="post" action="/admin/user">{hid}<input type="hidden" name="action" value="{action}">'
                    f'<button class="{cls}">{label}</button></form>')

        info = (f'<dl class="kv"><dt>공간</dt><dd>{html.escape(self._space(u))} '
                f'<a class="tiny" href="/admin/space?s={quote(self._space(u))}">필터·작성 요령 설정 →</a></dd>'
                f'<dt>만든 날</dt><dd>{_day(u.created, self.spaces.settings.tz)}</dd>'
                f'<dt>로그인 중인 기기</dt><dd>{t.get("session", 0)}</dd>'
                f'<dt>연결된 앱</dt><dd>{t.get("access", 0)} <span class="tiny">(MCP로 연결한 AI 앱)</span></dd></dl>')
        perms = f"""<form method="post" action="/admin/user" class="form box">{hid}<input type="hidden" name="action" value="perms">
<h3>권한</h3><div class="grid2"><div><label for="g">등급</label><select id="g" name="grade">{grade_opts}</select></div>
<div><label for="ag">에이전트 이름 <small>git 커밋에 남는 이름</small></label><input id="ag" name="agent" value="{html.escape(u.agent)}" required></div></div>
<label class="ck"><input type="checkbox" name="reviewer" value="1"{" checked" if u.reviewer else ""}><div>사람·검토자<span>노트 화면에 로그인하고 승인 화면을 써요. 끄면 에이전트 계정이 돼요(계정 비밀번호로 MCP 연결)</span></div></label>
<label class="ck"><input type="checkbox" name="admin" value="1"{" checked" if u.admin else ""}><div>관리자<span>이 화면에 들어올 수 있어요(검토자도 같이 켜져요)</span></div></label>
<button class="go">저장</button></form>"""
        space = f"""<form method="post" action="/admin/user" class="form box">{hid}<input type="hidden" name="action" value="space">
<h3>공간 옮기기</h3><p class="tiny">옮기면 이 계정에 연결된 앱과 로그인이 모두 끊겨요. 노트 파일은 옮기지 않아요.</p>
<select name="space" aria-label="공간" style="margin-top:10px">{self._space_options(self._space(u))}</select>
<button class="go">옮기기</button></form>"""
        pw = f"""<form method="post" action="/admin/user" class="form box">{hid}<input type="hidden" name="action" value="password">
<h3>비밀번호 재설정</h3><p class="tiny">바꾸면 연결된 앱과 로그인이 모두 끊겨요.{"" if me_self or not u.reviewer else " 회원은 다음 로그인 때 새 비밀번호를 직접 정해요."}</p>
<label for="pw">새 비밀번호 <small>비우면 만들어서 한 번 보여 줘요</small></label>
<input id="pw" name="password" type="password" minlength="12" autocomplete="new-password">
<button class="go">비밀번호 바꾸기</button></form>"""
        dav = ('<div class="box"><h3>WebDAV (옵시디언 동기화)</h3><p class="tiny">'
               + (f'켜져 있어요. 원격 기본 폴더는 {html.escape(self._dav_folder(u))}. 새로 만들면 예전 비밀번호는 바로 안 돼요.'
                  if has_dav else "꺼져 있어요.")
               + '</p><div class="row2">'
               + btn("webdav", "새 비밀번호 만들기" if has_dav else "WebDAV 켜기", "pri")
               + (btn("webdav_off", "WebDAV 끄기") if has_dav else "") + "</div></div>")
        mcp = ""
        if u.reviewer:
            mg = "".join(f'<option value="{g}"{" selected" if g == u.mcp_grade else ""}>{GRADE_KO[g]} — {GRADE_DESC[g]}</option>'
                         for g in GRADES)
            mcp = ('<div class="box"><h3>AI 앱 연결 (MCP)</h3><p class="tiny">'
                   f'AI 앱이 아이디 {html.escape(u.username)}와 로그인 비밀번호로 연결해요. 권한은 아래 AI 등급을 따르고, '
                   f'작성자는 {html.escape(u.ai_name)}로 남아요.</p><div class="row2">'
                   + btn("mcp_logout", "AI 앱 연결만 끊기") + "</div>"
                   + f'<form method="post" action="/admin/user" class="form">{hid}<input type="hidden" name="action" value="mcp_grade">'
                   f'<label for="mg">AI 등급</label><select id="mg" name="grade">{mg}</select>'
                   '<div class="row2"><button class="gh">AI 등급 저장</button></div></form></div>')
        npk = len(self.acc.passkeys(u.username))
        mfa = ""
        if u.reviewer or u.totp or npk:
            mfa = ('<div class="box"><h3>로그인 보안</h3><p class="tiny">'
                   f'인증 앱(TOTP): {"켜짐" + (" (웹 비밀번호 로그인에도 물음)" if u.totp_web else " (AI 앱 연결 때만 물음)") if u.totp else "꺼짐"}'
                   f' · 패스키 {npk}개. 회원이 휴대폰·기기를 잃어버렸을 때 여기서 풀어 주세요. 본인은 설정 › 로그인 보안에서 다시 등록해요.</p>'
                   '<div class="row2">' + (btn("totp_reset", "TOTP 끄기") if u.totp else "")
                   + (btn("passkey_clear", "패스키 모두 지우기") if npk else "") + "</div></div>")
        conn = ('<div class="box"><h3>연결 끊기</h3><p class="tiny">로그인한 기기와 MCP로 연결한 AI 앱을 모두 끊어요. '
                '비밀번호는 그대로라 다시 로그인하면 돼요.</p><div class="row2">' + btn("logout", "모두 끊기") + "</div></div>")
        if me_self:
            danger = '<div class="box danger"><h3>끄기·삭제</h3><p class="tiny">자기 계정은 여기서 끄거나 지울 수 없어요.</p></div>'
        else:
            toggle = btn("enable", "다시 켜기", "pri") if u.disabled else btn("disable", "계정 끄기")
            what = ("" if not u.reviewer else
                    f"<p class='tiny'>내보내면 바로 막히고, {KEEP_DAYS}일 동안은 되살릴 수 있어요. 그 뒤에는 "
                    + ("비밀 노트와 넣은 원본까지 모두 지워져요.</p>" if self.members.notes_go(u)
                       else "계정이 지워지고, 노트는 공간에 남아요.</p>"))
            end = "내보내" if u.reviewer else "지우"
            danger = (f'<div class="box danger"><h3>끄기·{"내보내기" if u.reviewer else "삭제"}</h3><p class="tiny">끄면 로그인·MCP·WebDAV가 모두 막혀요. '
                      f'다시 켜면 예전 비밀번호 그대로 써요.{"" if u.reviewer else " 지워도 노트는 남아요."}</p><div class="row2">{toggle}</div>{what}'
                      f'<form method="post" action="/admin/user" class="form">{hid}<input type="hidden" name="action" value="delete">'
                      f'<label for="cf">{end}려면 아이디 <b>{html.escape(u.username)}</b>를 똑같이 적어 주세요</label>'
                      f'<input id="cf" name="confirm" autocomplete="off" autocapitalize="off" required>'
                      f'<div class="row2"><button class="gh red">{"내보내기" if u.reviewer else "계정 삭제"}</button></div></form></div>')
        from .viewer import I_LOCK_L, I_OUT, I_TARGET, I_USERS

        cats = [Cat("account", "계정", "권한, 공간 옮기기", I_USERS, info + perms + space),
                Cat("login", "로그인·보안", "비밀번호, 인증 앱, 패스키, 연결 끊기", I_LOCK_L, pw + mfa + conn),
                Cat("sync", "AI·동기화", "AI 앱 연결, WebDAV", I_TARGET, mcp + dav),
                Cat("end", "끄기·내보내기" if u.reviewer else "끄기·삭제", "계정을 잠시 막거나 끝내기", I_OUT, danger)]
        body = (f'<a class="crumb" href="/admin#g-people">← 회원 관리</a>'
                f'<div class="phead"><h1 class="title">{html.escape(u.username)}</h1>{self._pills(u, has_dav)}</div>'
                + self._framed(request.query_params, cats, back=u.username))
        return self._page(request, me, u.username, body, wide=True)

    # --- 사용량 ---
    async def usage(self, request: Request) -> Response:
        me, deny = self._admin(request)
        if deny:
            return deny
        if request.method == "POST":
            return await self._limit(request, me)
        from .viewer import FOLDER_KO

        st = self.spaces.settings
        members: dict[str, list[str]] = {}
        for u in self.acc.list_users():
            members.setdefault(self._space(u), []).append(u.username)

        def scan():
            got = [(n, measure(self.spaces.paths(n), st.auth_db.parent)) for n in self.spaces.names()]
            return sorted(got, key=lambda x: -x[1].total), shutil.disk_usage(st.vault).free

        rows, free = await run_in_threadpool(scan)
        csrf = f'<input type="hidden" name="csrf" value="{_csrf(request.cookies.get(COOKIE, ""))}">'

        def pick(space: str, now: int) -> str:
            """한도 고르기. space가 비면 새 회원의 기본 한도."""
            opts = "".join(f'<option value="{n}"{" selected" if n == now else ""}>{size_ko(n)}</option>'
                           for n in sorted({*CHOICES, now}))
            return (f'<form method="post" action="/admin/usage" class="lim">{csrf}<input type="hidden" name="s" value="{html.escape(space)}">'
                    f'<label>한도 <select name="limit">{opts}</select></label><button class="gh">저장</button></form>')

        def line(label: str, s) -> str:
            size = f"<td>{s.files:,}개</td><td>{human(s.bytes)}</td>" if s else "<td></td><td>확인 전</td>"
            return f"<tr><td>{html.escape(label)}</td>{size}</tr>"

        cards = []
        for name, u in rows:
            kinds = [("노트", u.notes), ("첨부 파일", u.attach), ("비밀 노트", u.secret), ("수집 원본", u.raw),
                     ("변경 이력", u.history), ("휴지통", u.trash)]
            if u.system.files:
                kinds.append(("기타", u.system))
            folders = "".join(line(FOLDER_KO.get(f, f) or "폴더 밖", s)
                              for f, s in sorted(u.folders.items(), key=lambda x: -x[1].bytes))
            room = Room(self.quotas.limit(name), u.total)
            tag = {0: "", WARN: f'<span class="tag">{room.percent}%</span>', FULL: '<span class="tag full">가득 참</span>'}[room.level]
            cards.append(
                f'<div class="box use" style="padding-top:16px"><div class="urow"><div><b>{html.escape(name)}</b>{tag}</div>'
                f'<span class="sum">{human(u.total)} <small>/ {size_ko(room.limit)}</small></span></div>'
                f'<div class="cnt">회원 {html.escape(", ".join(members.get(name, [])) or "없음")}</div>'
                f'{room.bar()}{pick(name, room.limit)}'
                f'<details><summary>종류별로 보기</summary><table>{"".join(line(k, s) for k, s in kinds)}</table>'
                + (f'<p class="tiny" style="margin-top:14px">노트 폴더별</p><table>{folders}</table>' if folders else "")
                + "</details></div>")
        raw_at = min((u.raw_at for _, u in rows if u.raw), default=0)
        at = datetime.fromtimestamp(raw_at, ZoneInfo(st.tz)).strftime("%m-%d %H:%M") if raw_at else ""
        body = (f'<p class="cnt" style="margin-top:0">전체 {human(sum(u.total for _, u in rows))} · 남은 공간 {human(free)}'
                + (f'<br>수집 원본은 {at} 기준' if at else "") + "</p>"
                + self._flash(request.query_params)
                + '<div class="box use"><h3>새 회원의 기본 한도</h3><p class="tiny">새로 들어오는 회원부터 적용돼요. '
                f'지금 회원의 한도는 바뀌지 않아요.</p>{pick("", self.quotas.default)}</div>' + "".join(cards))
        return self.section(request, me, "usage", body)

    async def _limit(self, request: Request, me: User) -> Response:
        """한도 저장. 고를 수 있는 값만 받는다."""
        def back(**q) -> Response:
            return RedirectResponse(f"/admin/usage?{urlencode(q)}", status_code=303)

        form = await request.form()
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return back(err="요청이 만료됐습니다. 다시 시도해 주세요.")
        space, raw = str(form.get("s", "")), str(form.get("limit", ""))
        if raw not in map(str, CHOICES):
            return back(err="한도를 골라 주세요.")
        new = int(raw)
        if not space:
            old = self.quotas.default
            if new != old:
                self.quotas.set_default(new)
                self._log(me, "quota", "새 회원의 기본 한도를 바꿈", detail=f"{size_ko(old)} → {size_ko(new)}")
            return back(ok=f"새 회원의 기본 한도: {size_ko(new)}")
        if space not in self.spaces.names():
            return back(err="없는 공간이에요.")
        old = self.quotas.limit(space)
        if new != old:
            self.quotas.set(space, new)
            self._log(me, "quota", "{}의 용량 한도를 바꿈", space, f"{size_ko(old)} → {size_ko(new)}")
        return back(ok=f"{space}의 한도: {size_ko(new)}")

    # --- 공간 설정: 민감정보 필터·작성 요령 ---
    def _space_back(self, name: str, err: str = "", ok: str = "") -> RedirectResponse:
        q = {k: v for k, v in (("s", name), ("err", err), ("ok", ok)) if v}
        return RedirectResponse("/admin/space?" + urlencode(q), status_code=303)

    async def space(self, request: Request) -> Response:
        me, deny = self._admin(request)
        if deny:
            return deny
        sid = request.cookies.get(COOKIE, "")
        if request.method == "POST":
            form = await request.form()
            name = str(form.get("s", ""))
            if not self.r._check_csrf(sid, form):
                return self._space_back(name, err="요청이 만료됐습니다. 다시 시도해 주세요.")
            return self._space_act(me, name, form)
        name = request.query_params.get("s", "") or self.spaces.default
        if not self.spaces.exists(name):
            return self._page(request, me, "없는 공간", '<p class="empty">없는 공간이에요.</p><a href="/admin#g-space">목록으로</a>',
                              status=404)
        prof = self.spaces.vault(name).profile.load()
        f, g = prof.filter, prof.guide
        hid = (f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
               f'<input type="hidden" name="s" value="{html.escape(name)}">')
        members = [u.username for u in self.acc.list_users() if self._space(u) == name]
        kinds = "".join(
            f'<label class="ck"><input type="checkbox" name="mask" value="{k}"{"" if k in f.off_kinds else " checked"}>'
            f'<div>{html.escape(KIND_KO[k])}</div></label>' for k in OPTIONAL_KINDS)
        flt = f"""<form method="post" action="/admin/space" class="form box">{hid}<input type="hidden" name="action" value="filter">
<h3>민감정보 필터</h3><p class="tiny">수집(새로 넣기)과 기존 노트 이관에 적용돼요. 가린 값만 AI 앱에 안 보여요.
비밀번호·키·접속 문자열·주민등록번호와 비밀 노트에 이미 있는 값은 항상 가려요.</p>
<label>가릴 것</label>{kinds}
<label class="ck"><input type="checkbox" name="ai_find" value="1"{" checked" if f.ai_find else ""}><div>로컬 AI 검사<span>규칙이 놓친 값을 PC의 로컬 AI가 한 번 더 찾아요. 끄면 규칙과 비밀 노트 사전만 써요</span></div></label>
<label class="ck"><input type="checkbox" name="logic_judge" value="1"{" checked" if f.logic_judge else ""}><div>핵심 로직 자동 판단<span>끄면 '핵심 로직'이라고 적거나 고급에서 고를 때만 따로 보관해요</span></div></label>
<label for="al">가리지 않을 값 <small>한 줄에 하나(또는 쉼표). 서버 전체 NOTE_MASK_ALLOW에 더해져요</small></label>
<textarea id="al" name="allow" rows="3">{html.escape(chr(10).join(sorted(f.allow)))}</textarea>
<label for="ax">로컬 AI에 줄 추가 지시 <small>예: 'ABC-'로 시작하는 사내 코드도 계정으로 본다</small></label>
<textarea id="ax" name="ai_extra" rows="3">{html.escape(f.ai_extra)}</textarea>
<button class="go">필터 저장</button></form>"""
        presets = "".join(
            f'<label><input type="radio" name="preset" value="{k}"{" checked" if g.preset == k else ""}>'
            f'<div><b>{v}</b><span>{PRESET_DESC[k]}</span></div></label>' for k, v in PRESETS.items())
        guide = f"""<form method="post" action="/admin/space" class="form box">{hid}<input type="hidden" name="action" value="guide">
<h3>노트 작성 요령</h3><p class="tiny">AI 앱이 노트를 쓰기 전에 읽는 규정(get_guidelines)이에요. 틀을 고르고, 이 공간만의 안내를 덧붙여요.</p>
<label>틀</label><div class="kinds">{presets}</div>
<label for="gx">이 공간만의 안내 <small>규정 끝에 붙고, 부딪히면 이 안내가 우선해요</small></label>
<textarea id="gx" name="extra" rows="6" placeholder="예: 회의록은 항상 참석자를 사람 노트로 잇는다.&#10;예: 레시피는 재료와 순서 섹션을 나눠 쓴다.">{html.escape(g.extra)}</textarea>
<button class="go">작성 요령 저장</button></form>"""
        body = (f'<a class="crumb" href="/admin#g-space">← 공간</a>'
                f'<div class="phead"><h1 class="title">공간 {html.escape(name)}</h1>'
                f'<span class="cnt">{"기본 공간 · " if name == self.spaces.default else ""}회원 '
                f'{html.escape(", ".join(members) or "없음")}</span></div>'
                f'{self._flash(request.query_params)}{flt}{guide}')
        return self._page(request, me, f"공간 {name}", body)

    def _space_act(self, me: User, name: str, form) -> Response:
        if not self.spaces.exists(name):
            return self._back(err=f"없는 공간입니다: {name}")
        prof = self.spaces.vault(name).profile
        action = str(form.get("action", ""))
        try:
            if action == "filter":
                on = set(form.getlist("mask"))
                prof.set_filter(off_kinds=[k for k in OPTIONAL_KINDS if k not in on],
                                allow=parse_allow(str(form.get("allow", ""))),
                                ai_extra=str(form.get("ai_extra", "")),
                                logic_judge=form.get("logic_judge") == "1", ai_find=form.get("ai_find") == "1")
                self._log(me, "space", "{} 공간의 민감정보 필터를 바꿈", name)
                return self._space_back(name, ok="필터를 저장했어요. 다음 수집부터 적용돼요. 연락처 설정은 AI 작성 규정과 민감 정보 경고에도 반영돼요.")
            if action == "guide":
                prof.set_guide(preset=str(form.get("preset", "work")), extra=str(form.get("extra", "")))
                self._log(me, "space", "{} 공간의 노트 작성 요령을 바꿈", name)
                return self._space_back(name, ok="작성 요령을 저장했어요. AI 앱이 get_guidelines를 다시 읽으면 반영돼요.")
        except (ValueError, OSError) as e:
            return self._space_back(name, err=str(e))
        return self._space_back(name, err="알 수 없는 요청이에요.")

    def _act(self, request: Request, me: User, name: str, form) -> Response:
        action = str(form.get("action", ""))
        at = USER_AT.get(action, "")
        u = self.acc.get_user(name)
        if not u:
            return self._back(err=f"없는 계정입니다: {name}")
        if u.gone:
            return self._back(err="나간 회원이에요. 먼저 되살려 주세요.", at="left")
        try:
            if action == "perms":
                grade = str(form.get("grade", u.grade))
                admin, reviewer = form.get("admin") == "1", form.get("reviewer") == "1"
                try:
                    if u.admin and not admin:  # 해제부터(마지막 관리자면 여기서 막힌다)
                        self.acc.set_admin(name, False)
                    if admin and not u.admin:
                        self.acc.set_admin(name, True)
                    if not admin:
                        self.acc.set_reviewer(name, reviewer)
                    if grade != u.grade:
                        self.acc.set_grade(name, grade)
                    agent = str(form.get("agent", u.agent)).strip()
                    if agent != u.agent:
                        self.acc.set_agent(name, agent)
                finally:  # 중간에 막혀도 이미 바뀐 것은 남긴다
                    if what := perm_changes(u, self.acc.get_user(name)):
                        self._log(me, "perm", "{}의 권한을 바꿈", name, what)
                return self._back(ok="권한을 저장했어요.", u=name, at=at)
            if action == "space":
                space = self._resolve_space(str(form.get("space", "")), name)
                if space == u.space:
                    return self._back(ok="같은 공간이에요.", u=name, at=at)
                self.acc.set_space(name, space)
                self._log(me, "perm", "{}의 공간을 옮김", name, f"{self._space(u)} → {space or self.spaces.default}")
                return self._back(ok=f"공간을 옮기고 연결을 모두 끊었어요: {space or self.spaces.default}", u=name, at=at)
            if action == "password":
                pw = str(form.get("password", ""))
                generated = not pw
                pw = pw or _new_password()
                self.acc.set_password(name, pw, temporary=u.reviewer and name != me.username)
                self._log(me, "login", "{}의 비밀번호를 재설정함", name)
                if not generated:
                    return self._back(ok="비밀번호를 바꾸고 연결을 모두 끊었어요.", u=name, at=at)
                return self._done(request, me, self.acc.get_user(name), f"비밀번호를 바꿨어요: {name}", pw)
            if action == "webdav":
                dav = self.acc.set_dav(name)
                self._log(me, "login", "{}의 WebDAV 비밀번호를 만듦", name)
                return self._done(request, me, self.acc.get_user(name), f"WebDAV 비밀번호를 만들었어요: {name}", dav=dav)
            if action == "mcp_logout":
                self.acc.revoke_app_tokens(name)
                self._log(me, "login", "{}의 AI 앱 연결을 끊음", name)
                return self._back(ok="AI 앱 연결을 끊었어요. 화면 로그인은 그대로예요.", u=name, at=at)
            if action == "mcp_grade":
                self.acc.set_mcp_grade(name, str(form.get("grade", "")))
                if what := perm_changes(u, self.acc.get_user(name)):
                    self._log(me, "perm", "{}의 권한을 바꿈", name, what)
                return self._back(ok="AI 등급을 저장했어요.", u=name, at=at)
            if action == "webdav_off":
                self.acc.clear_dav(name)
                self._log(me, "login", "{}의 WebDAV를 끔", name)
                return self._back(ok="WebDAV를 껐어요.", u=name, at=at)
            if action == "totp_reset":
                self.acc.totp_disable(name)
                self._log(me, "login", "{}의 TOTP를 끔", name)
                return self._back(ok="TOTP를 껐어요. 비밀번호만으로 로그인한 뒤 설정에서 다시 켤 수 있어요.", u=name, at=at)
            if action == "passkey_clear":
                n = self.acc.passkey_clear(name)
                self._log(me, "login", "{}의 패스키를 지움", name, f"{n}개")
                return self._back(ok=f"패스키 {n}개를 지웠어요.", u=name, at=at)
            if action == "logout":
                self.acc.revoke_user_tokens(name)
                self._log(me, "login", "{}의 연결을 모두 끊음", name)
                return self._back(ok="연결을 모두 끊었어요.", u=name, at=at)
            if action in ("disable", "enable", "delete") and name == me.username:
                raise ValueError("자기 계정은 끄거나 지울 수 없습니다.")
            if action in ("disable", "enable"):
                self.acc.set_disabled(name, action == "disable")
                self._log(me, "perm", "{} 계정을 끔" if action == "disable" else "{} 계정을 다시 켬", name)
                return self._back(ok="계정을 껐어요." if action == "disable" else "계정을 다시 켰어요.", u=name, at=at)
            if action == "delete":
                if str(form.get("confirm", "")).strip() != name:
                    raise ValueError("확인용 아이디가 맞지 않아요.")
                if u.reviewer:
                    left = self.members.leave(name, self.r.push)
                    self._log(me, "join", "{} 님을 내보냄", name, erase_note(self.members, left, self.spaces.settings.tz))
                    return self._back(ok=f"내보냈어요: {name}. {KEEP_DAYS}일 동안은 되살릴 수 있어요.", at="left")
                self.acc.delete_user(name)
                self._log(me, "join", "{} 계정을 지움", name)
                return self._back(ok=f"계정을 지웠어요: {name}", at="people")
        except ValueError as e:
            return self._back(err=str(e), u=name, at=at)
        return self._back(err="알 수 없는 요청이에요.", u=name, at=at)

    def mount(self, server) -> None:
        server.custom_route("/admin", methods=["GET"], include_in_schema=False)(self.index)
        server.custom_route("/admin/join", methods=["POST"], include_in_schema=False)(self.join)
        server.custom_route("/admin/left", methods=["POST"], include_in_schema=False)(self.left)
        server.custom_route("/admin/user", methods=["GET", "POST"], include_in_schema=False)(self.user)
        server.custom_route("/admin/user/add", methods=["POST"], include_in_schema=False)(self.add_user)
        server.custom_route("/admin/usage", methods=["GET", "POST"], include_in_schema=False)(self.usage)
        server.custom_route("/admin/space", methods=["GET", "POST"], include_in_schema=False)(self.space)
        server.custom_route("/admin/space/add", methods=["POST"], include_in_schema=False)(self.add_space)

