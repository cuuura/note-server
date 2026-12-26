"""설정 › 자동 정리: 회원이 자기 Claude의 예약 작업(실행 주소·토큰)을 연결한다. 실행은 수집 컨테이너가 한다(intake/check.py).

연결할 때 시험으로 한 번 실행해 주소와 토큰이 맞는지 확인하고, 되면 저장한다. 저장한 토큰은 다시 보여 주지 않는다.
"""

from __future__ import annotations

import html
import time
from datetime import datetime
from urllib.parse import urlencode

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.claude_link import PROMPT, TASKS_URL, TEST, FireFailed, fire, parse
from .accounts import User
from .review import COOKIE, _csrf

CSS = """<style>
.cl{scroll-margin-top:70px}.cl .st{display:inline-block;font-size:12px;font-weight:400;padding:1px 8px;border-radius:99px;margin-left:6px;vertical-align:1px;background:var(--line);color:var(--mut)}
.cl .st.on{background:var(--acc);color:var(--acc-fg)}
.cl ol{margin:12px 0;padding-left:20px;font-size:14.5px;line-height:1.7}.cl ol li{margin:0 0 10px}
.cl textarea{display:block;width:100%;box-sizing:border-box;margin:8px 0;border:1px solid var(--line);border-radius:8px;padding:8px 10px;
background:var(--bg);color:inherit;font:inherit;font-size:13px;line-height:1.5;resize:vertical}
.cl .clf{display:grid;gap:4px;max-width:520px}.cl .clf label{font-size:14px;margin-top:8px}.cl .clf input{width:100%;height:40px;box-sizing:border-box;
border:1px solid var(--line);border-radius:8px;padding:0 12px;background:var(--bg);color:inherit;font:inherit;font-size:16px}
.cl .clf .pri{justify-self:start;margin-top:12px}.cl .clb{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0 0}.cl .clb form{margin:0}
.cl details{margin-top:12px}.cl summary{cursor:pointer;color:var(--mut);font-size:14px}
</style>"""


def _when(ts: float, tz) -> str:
    d = datetime.fromtimestamp(ts, tz)
    return f"{d.month}월 {d.day}일 {d:%H:%M}"


def claude_box(review, request: Request, user: User, notice: str = "") -> str:
    e = html.escape
    csrf = f'<input type="hidden" name="csrf" value="{_csrf(request.cookies.get(COOKIE, ""))}">'
    link = review.accounts.claude(user.username)
    setup = f"""<ol>
<li><a href="{TASKS_URL}" target="_blank" rel="noopener noreferrer">Claude 예약 작업</a>에서 새 작업을 만들고, 아래 지시문을 붙여 넣어요.
<textarea id="clprompt" readonly rows="4" aria-label="지시문">{e(PROMPT)}</textarea>
<button type="button" class="gh" data-cpfrom="clprompt">지시문 복사</button></li>
<li>트리거는 <b>API</b>를 고르고, 커넥터는 <b>NeuroNote</b>만 남겨요. 이름만 API이고, 돈을 따로 내는 API가 아니라 내 구독 사용량으로 돌아요.</li>
<li>만들면 나오는 실행 주소(Fire URL)와 토큰을 여기에 넣어요. 토큰은 한 번만 보여요.</li></ol>
<form method="post" action="/notes/settings/claude" class="clf">{csrf}<input type="hidden" name="action" value="connect">
<label for="clu">실행 주소</label><input id="clu" name="url" required maxlength="1000" autocomplete="off" spellcheck="false" placeholder="https://api.anthropic.com/…/fire">
<label for="clt">토큰</label><input id="clt" name="token" type="password" required maxlength="1000" autocomplete="off" placeholder="sk-ant-oat01-…">
<button class="pri">연결하고 시험하기</button></form>
<p class="tiny">Claude Pro 이상에서 돼요. 연결할 때 시험으로 한 번 실행해요. 구독 한도를 다 쓴 뒤 추가 요금이 나오지 않게 하려면 <a href="https://claude.ai/settings/usage" target="_blank" rel="noopener noreferrer">Claude 사용량 설정</a>에서 추가 사용량 결제가 꺼져 있는지 확인해 주세요.</p>"""
    if link:
        tz = review.vault_for(user).tz
        last = f' · 마지막 실행 {_when(link["last"], tz)}' if link["last"] else ""
        bad = f'<p class="flash err">마지막 실행이 안 됐어요. {e(link["error"])}</p>' if link["error"] and not notice else ""

        def act(action: str, label: str) -> str:
            return (f'<form method="post" action="/notes/settings/claude">{csrf}<input type="hidden" name="action" value="{action}">'
                    f'<button class="gh">{label}</button></form>')

        body = (f'{bad}<p class="lead">확인 대기에서 정리를 누르면 내 Claude가 바로 정리해요. 사용량은 내 Claude 구독에서 나가요.</p>'
                f'<p class="tiny">연결 {_when(link["created"], tz)}{last}</p>'
                f'<div class="clb">{act("test", "시험 실행")}{act("off", "연결 끊기")}</div>'
                f'<details><summary>주소·토큰 바꾸기, 지시문 다시 보기</summary>{setup}</details>')
    else:
        body = ('<p class="lead">내 Claude를 연결하면 확인 대기에서 정리를 누르는 것만으로 노트와 일정 초안이 만들어져요. '
                f'사용량은 내 Claude 구독에서 나가고, 처음 한 번만 연결하면 돼요.</p>{setup}')
    return (f'<section class="setbox cl" id="claude"><h2>자동 정리 <span class="st{" on" if link else ""}">'
            f'{"✓ 연결됨" if link else "연결 안 됨"}</span></h2>{CSS}{notice}{body}</section>')


class ClaudePage:
    def __init__(self, review):
        self.r = review
        self.acc = review.accounts
        self._tested: dict[str, float] = {}  # 회원마다 마지막 시험 시각(연달아 눌러 사용량을 쓰지 않게)

    @staticmethod
    def _back(ok: str = "", err: str = "") -> RedirectResponse:
        q = {"at": "claude", **({"ok": ok} if ok else {}), **({"err": err} if err else {})}
        return RedirectResponse(f"/notes/settings?{urlencode(q)}#claude", status_code=303)

    async def _try(self, name: str, routine: str, token: str) -> None:
        if time.monotonic() - self._tested.get(name, -60) < 20:
            raise ValueError("방금 시험했어요. 잠시 뒤에 다시 해 주세요.")
        self._tested[name] = time.monotonic()
        try:
            await run_in_threadpool(fire, routine, token, TEST)
        except FireFailed:
            self._tested.pop(name, None)  # 잘못 넣은 것을 고쳐 바로 다시 할 수 있게
            raise

    async def save(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes/settings")
        form = await request.form(max_files=0, max_fields=6, max_part_size=4096)
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return self._back(err="요청이 만료됐어요. 다시 해 주세요.")
        action, name = str(form.get("action", "")), user.username
        done = "시험 실행을 시작했어요. 이제 정리를 누르면 내 Claude가 바로 정리해요."
        try:
            if action == "off":
                self.acc.drop_claude(name)
                return self._back(ok="연결을 끊었어요. Claude에 만든 예약 작업은 Claude에서 지워 주세요.")
            if action == "connect":
                routine, token = parse(str(form.get("url", "")), str(form.get("token", "")))
                await self._try(name, routine, token)
                self.acc.set_claude(name, routine, token)
                return self._back(ok=f"연결했어요. {done}")
            link = self.acc.claude(name)
            if action == "test" and link:
                try:
                    await self._try(name, link["routine"], link["token"])
                except FireFailed as ex:
                    self.acc.claude_ran(name, str(ex))
                    raise
                self.acc.claude_ran(name)
                return self._back(ok=done)
        except (ValueError, FireFailed) as ex:
            return self._back(err=str(ex))
        return self._back(err="알 수 없는 요청이에요.")

    def mount(self, server) -> None:
        server.custom_route("/notes/settings/claude", methods=["POST"], include_in_schema=False)(self.save)
