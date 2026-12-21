"""회원 설정 화면의 '영역' 칸: 영역 나무 보기, 영역 추가·고치기(이름·옮기기·합치기·지우기), 기본 소속, 고객사 소속 지정, 고객사 → 소속 바꾸기, 소속 닫기.

저장은 POST /notes/areas가 받고 설정 화면(#areas)으로 돌려보낸다. 사람이 하는 일이라 검증된 노트도 바로 바뀐다
(2026-12-20 사용자 결정: AI가 바꾼 것만 승인을 거친다).
"""

from __future__ import annotations

import html
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..core.errors import NoteError, Problems
from ..core.schema import AREA_ROOTS, CUSTOMERS
from ..core.vault import Agent
from .review import COOKIE, ReviewApp, _csrf

SETTINGS_URL = "/notes/settings"
KIND_KO = {"org": "소속", "topic": "주제"}
STATE_KO = {"active": "지금", "past": "지난 소속"}
EM = "\u2003"  # 들여쓰기용 넓은 공백


def area_forms(vault, sid: str) -> str:
    e = html.escape
    vault.ensure_areas()
    view = vault.areas()
    tree = view.tree()
    csrf = f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
    act = 'method="post" action="/notes/areas" class="card"'

    def opt(x: dict, sel: str = "") -> str:
        label = EM * x["depth"] + x["name"] + (" (지난 소속)" if x["state"] == "past" else "")
        return f'<option value="{e(x["name"])}"{" selected" if x["name"] == sel else ""}>{e(label)}</option>'

    rows = "".join(
        f'<tr><td>{EM * x["depth"]}<b>{e(x["name"])}</b>{" ★" if x["default"] else ""}</td>'
        f'<td>{e(KIND_KO.get(x["kind"], x["kind"]))}</td><td>{e(STATE_KO.get(x["state"], x["state"]))}</td>'
        f'<td class="n">{x["notes"]}</td><td class="n">{x["notes_with_children"]}</td></tr>'
        for x in tree)
    table = ('<div class="card"><h3>영역 나무</h3><table class="ktable"><thead><tr><th>영역</th><th>종류</th><th>상태</th>'
             '<th>노트</th><th>하위 포함</th></tr></thead><tbody>' + rows + '</tbody></table>'
             '<p class="tiny">★는 기본 소속이에요. AI가 영역을 정할 단서가 없는 업무 노트를 여기에 넣고 "영역 추정"으로 알려 줘요. '
             '고객사·프로젝트에 단 영역은 거기 딸린 일지·회의록·일정이 따라가요.</p></div>')
    parents = "".join(opt(x) for x in tree if x["state"] == "active")
    add = (f'<form {act}><h3>영역 추가</h3>{csrf}'
           '<div class="row"><input name="name" maxlength="80" placeholder="이름 (예: 회사 이름, 기타연주)" required>'
           f'<select name="parent" aria-label="상위 영역">{parents}</select>'
           '<select name="kind" aria-label="종류"><option value="org">소속(회사·단체)</option>'
           '<option value="topic" selected>주제</option></select>'
           '<button class="pri" name="action" value="add">추가</button></div></form>')
    # 기본 소속은 회사·단체(kind=org)만 고른다. 아직 없으면 AI는 '업무'(업무 공통)에 넣는다.
    orgs_now = [x for x in tree if view.root_of(x["name"]) == "업무" and x["kind"] == "org" and x["state"] == "active"]
    cur = view.default_org() or ""
    if orgs_now:
        default = (f'<form {act}><h3>기본 소속</h3>{csrf}<div class="row"><select name="area">'
                   + ('<option value="" selected>(정하지 않음: 업무 공통에 넣기)</option>'
                      if cur not in {x["name"] for x in orgs_now} else "")
                   + "".join(opt(x, cur) for x in orgs_now)
                   + '</select><button class="pri" name="action" value="default">저장</button></div>'
                   '<p class="tiny">AI가 어느 소속인지 모를 때 넣는 회사·단체예요. 이직하면 여기만 새 회사로 바꾸면 돼요.</p></form>')
    else:
        default = ('<div class="card"><h3>기본 소속</h3><p class="tiny">아직 소속(회사·단체)이 없어요. 아래 '
                   '\'고객사 노트를 소속으로 바꾸기\'나 \'영역 추가\'(종류: 소속)로 먼저 만들면 여기서 고를 수 있어요. '
                   '그때까지 AI는 영역을 모르는 업무 노트를 \'업무\'(업무 공통)에 넣어요.</p></div>')
    custs = vault.index.list(folder=CUSTOMERS)
    cust_block = ""
    if custs:
        crow = []
        for c in custs:
            a = view.area_of(c["path"]) or ""
            crow.append(f'<div class="row"><input type="hidden" name="cust" value="{e(c["path"])}">'
                        f'<span class="cname">{e(c["title"])}</span><select name="carea" aria-label="{e(c["title"])} 영역">'
                        + "".join(opt(x, a) for x in tree if view.root_of(x["name"]) == "업무") + '</select></div>')
        cust_block = (f'<form {act}><h3>고객사 소속</h3>{csrf}' + "".join(crow)
                      + '<div class="row"><button class="pri" name="action" value="customers">저장</button></div>'
                      '<p class="tiny">고객사를 어느 소속에서 맡는지 정해요. 그 고객사의 프로젝트·서버·일정이 함께 옮겨 가요.</p></form>')
        conv = (f'<form {act}><h3>고객사 노트를 소속으로 바꾸기</h3>{csrf}<div class="row">'
                '<select name="customer" aria-label="고객사">'
                + "".join(f'<option value="{e(c["path"])}">{e(c["title"])}</option>' for c in custs)
                + '</select><span>→ 상위</span><select name="parent" aria-label="상위 영역">'
                + "".join(opt(x, "업무") for x in tree if view.root_of(x["name"]) == "업무" and x["state"] == "active")
                + '</select><button class="gh" name="action" value="convert">바꾸기</button></div>'
                '<p class="tiny">자기 회사·단체를 고객사로 적어 둔 경우에 써요. 노트가 영역으로 옮겨 가고(번호 그대로), '
                '그 고객사를 가리키던 노트는 이 소속으로 들어가요.</p></form>')
        cust_block += conv
    orgs = [x for x in tree if x["name"] not in AREA_ROOTS]
    close = ""
    if orgs:
        close = (f'<form {act}><h3>지난 소속으로 닫기 / 다시 열기</h3>{csrf}<div class="row"><select name="area">'
                 + "".join(opt(x) for x in orgs)
                 + '</select><button class="gh" name="action" value="past">지난 소속으로</button>'
                 '<button class="gh" name="action" value="active">다시 지금 소속으로</button></div>'
                 '<p class="tiny">지난 소속의 노트는 그대로 남고 찾아볼 수 있어요. AI는 지난 소속에 새로 쓰지 못해요.</p></form>')
    edit = ""
    if orgs:
        edit = (f'<form {act}><h3>영역 고치기</h3>{csrf}<div class="row"><select name="area" aria-label="고칠 영역">'
                + "".join(opt(x) for x in orgs) + '</select></div>'
                '<div class="row"><input name="to" maxlength="80" placeholder="새 이름">'
                '<button class="gh" name="action" value="rename">이름 바꾸기</button></div>'
                '<div class="row"><select name="target" aria-label="상위·합칠 영역">'
                + "".join(opt(x) for x in tree) + '</select>'
                '<button class="gh" name="action" value="move">이 영역 아래로 옮기기</button>'
                '<button class="gh" name="action" value="merge">이 영역에 합치기</button></div>'
                '<div class="row"><button class="gh" name="action" value="delete">지우기(노트는 바로 위 영역으로)</button></div>'
                '<p class="tiny">예전 이름은 별칭으로 남아요. 합치거나 지운 영역 노트는 휴지통으로 가고(30일 안에 되돌리기), '
                '그 안의 노트는 지우지 않고 옮겨요.</p></form>')
    reqs = vault.area_requests.pending()
    req_note = (f'<p class="flash" role="status">AI가 올린 영역 변경 요청 {len(reqs)}건이 <a href="/review">승인 대기</a>에 있어요.</p>'
                if reqs else "")
    return req_note + table + default + add + edit + cust_block + close


class AreasPage:
    def __init__(self, review: ReviewApp):
        self.r = review

    async def save(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_=SETTINGS_URL)
        if request.method != "POST":
            return RedirectResponse(SETTINGS_URL + "#areas", status_code=303)
        sid = request.cookies.get(COOKIE, "")
        form = await request.form()
        if not self.r._check_csrf(sid, form):
            q = {"err": "요청이 만료됐습니다. 다시 시도해 주세요.", "at": "areas"}
        else:
            try:
                q = {"ok": self._apply(user, self.r.vault_for(user), form), "at": "areas"}
            except Problems as p:
                q = {"err": "; ".join(x.message for x in p.items)[:300], "at": "areas"}
            except (NoteError, ValueError) as ex:
                q = {"err": getattr(ex, "message", str(ex)), "at": "areas"}
        return RedirectResponse(f"{SETTINGS_URL}?{urlencode(q)}#areas", status_code=303)

    def _apply(self, user, vault, form) -> str:
        action = str(form.get("action", ""))
        who = user.username
        if action == "add":
            name = str(form.get("name", "")).strip()
            props = {"parent": f"[[{str(form.get('parent', '')).strip()}]]", "kind": str(form.get("kind", "topic")),
                     "state": "active"}
            r = vault.create(Agent(who, "full"), type="area", title=name, properties=props, sections={})
            return f"영역 추가: {r['filled_by_server'].get('area') or name}"
        if action == "default":
            if not str(form.get("area", "")).strip():
                vault.area_settings.set(default="")
                return "기본 소속: 정하지 않음(업무 공통)"
            return "기본 소속: " + vault.set_default_area(str(form.get("area", "")))
        if action == "customers":
            n = 0
            for path, area in zip(form.getlist("cust"), form.getlist("carea")):
                r = vault.set_note_area(who, str(path), str(area))
                n += bool(r["changed"])
            return f"고객사 소속 저장({n}곳 바뀜)"
        if action == "convert":
            r = vault.convert_to_area(who, str(form.get("customer", "")), str(form.get("parent", "")))
            return f"소속으로 바꿈: {r['area']} (딸린 노트 {r['notes_updated']}개 반영)"
        if action in ("past", "active"):
            r = vault.set_area_state(who, str(form.get("area", "")), action)
            return f"{r['area']}: {STATE_KO[action]}"
        if action == "rename":
            r = vault.rename_area(who, str(form.get("area", "")), str(form.get("to", "")))
            return f"이름 바꿈: {r['area']}"
        if action == "move":
            r = vault.move_area(who, str(form.get("area", "")), str(form.get("target", "")))
            return f"옮김: {r['area']}"
        if action == "merge":
            r = vault.merge_area(who, str(form.get("area", "")), str(form.get("target", "")))
            return f"합침: → {r['into']} (노트 {r['notes_updated']}개 옮김)"
        if action == "delete":
            r = vault.delete_area(who, str(form.get("area", "")))
            return f"지움: 노트 {r['notes_updated']}개는 {r['into']}로"
        raise ValueError("알 수 없는 동작입니다.")

    def mount(self, server) -> None:
        server.custom_route("/notes/areas", methods=["GET", "POST"], include_in_schema=False)(self.save)
