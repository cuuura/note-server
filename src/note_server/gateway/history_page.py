"""이력의 수정 하나를 보는 화면 (/notes/history). 무엇이 바뀌었는지 비교하고, 사람이 그 수정 전 내용으로 되돌린다."""

from __future__ import annotations

import html

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.errors import NoteError
from ..core.note import Note, version_hash
from ..core.vault import Agent
from .links import note_url, ref_q, target
from .review import COOKIE, _ago, _csrf, _diff_html
from .viewer import PROP_KO

# 저장할 때마다 서버가 새로 적는 속성: 비교에서 뺀다
_NOISE = {"updated", "updated_by", "number", "created_by"}


def _readable(text: str) -> str:
    """비교에 쓸 글: 속성은 '이름: 값' 줄로, 그 아래 본문."""
    try:
        note = Note.parse(text)
    except ValueError:
        return text
    rows = []
    for k, v in note.properties.items():
        if k in _NOISE or v in (None, "", []):
            continue
        rows.append(f"{PROP_KO.get(k, k)}: {', '.join(map(str, v)) if isinstance(v, list) else v}")
    return "\n".join([*rows, "", note.body.strip()])


class HistoryPage:
    def __init__(self, viewer):
        self.v = viewer
        self.r = viewer.r

    async def page(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        sid = request.cookies.get(COOKIE, "")
        vault = self.r.vault_for(user)
        error = ""
        params = request.query_params
        if request.method == "POST":
            params = await request.form()
        try:
            path = target(vault, params)
            commit = str(params.get("c", ""))
            if request.method == "POST":
                try:
                    if not self.r._check_csrf(sid, params):
                        raise NoteError("bad_request", "요청이 만료됐습니다. 다시 시도해 주세요.")
                    done = vault.restore_revision(Agent(user.username, "full"), ref=path, commit=commit,
                                                  base_hash=str(params.get("version", "")))
                    return RedirectResponse(note_url(vault, done["path"]), status_code=303)
                except NoteError as e:
                    error = e.message
            rev = vault.revision(path, commit)
        except NoteError as e:
            return self.r.ui(request, user, "이력", f'<div class="inner"><p class="empty">{html.escape(e.message)}</p>'
                             '<a href="/notes">노트로 가기</a></div>', tab="notes", status=404)
        row, before, now = rev["row"], rev["before"], _readable(rev["current"])
        who = row["who"]
        err = f'<p class="flash err">{html.escape(error)}</p>' if error else ""
        main = (f'<div class="inner"><a class="crumb" href="{note_url(vault, path)}">← 노트</a>{err}'
                f'<h1 class="title">{self.v.no_html(rev["number"])}{html.escape(rev["title"])}</h1>'
                f'<div class="meta"><span class="pill">{html.escape(row["what"])}</span><span>{html.escape(self.v._display(who))}</span>'
                f'<span>{html.escape(_ago(row["when"]))}</span></div>')
        if before is None:
            main += ('<p class="lead">노트를 처음 만든 때예요. 그 전 내용이 없어 되돌릴 수 없어요.</p>'
                     f'<h2 class="sub">처음 내용</h2>{_diff_html("", _readable(rev["after"]))}</div>')
            return self.r.ui(request, user, rev["title"], main, tab="notes")
        main += f'<h2 class="sub">이 수정에서 바뀐 부분</h2>{_diff_html(_readable(before), _readable(rev["after"]))}'
        try:
            back = vault.restored_text(rev["current"], before) if self.v._editable(path) else None
        except ValueError:
            back = None
        side = ""
        if back is not None:
            later = rev["later"]
            if later:
                main += (f'<h2 class="sub">되돌리면 지금 노트에서 바뀌는 부분</h2>'
                         f'<p class="tiny">이 뒤에 있었던 수정 {later}번도 함께 없어져요.</p>{_diff_html(now, _readable(back))}')
            side = (f'<aside class="side rvside"><form method="post" action="/notes/history" class="rvbox rv-a">'
                    f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                    f'<input type="hidden" name="n" value="{html.escape(ref_q(vault, path)[2:])}">'
                    f'<input type="hidden" name="c" value="{html.escape(commit)}">'
                    f'<input type="hidden" name="version" value="{version_hash(rev["current"].encode("utf-8"))}">'
                    '<h3>되돌리기</h3><p class="tiny">노트를 이 수정 전 내용으로 되돌려요. 되돌린 것도 이력에 남아서 다시 되돌릴 수 있어요.</p>'
                    '<button class="pri approve">이 수정 전으로 되돌리기</button></form></aside>')
        else:
            main += '<p class="tiny">지금 노트의 내용은 이 수정 전과 같거나, 여기서 되돌릴 수 없는 노트예요.</p>'
        return self.r.ui(request, user, rev["title"], main + "</div>", tab="notes", right=side)

    def mount(self, server) -> None:
        server.custom_route("/notes/history", methods=["GET", "POST"], include_in_schema=False)(self.page)
