"""회원 설정 화면의 '영역' 칸: 영역 나무 보기, 영역 추가·고치기(이름·옮기기·합치기·지우기), 기본 소속, 소속 닫기,
고객사 소속 나무(고객사를 소속 아래로 옮기기·고객사 → 소속 바꾸기).

저장은 POST /notes/areas가 받고 설정 화면(#areas)으로 돌려보낸다. 사람이 하는 일이라 검증된 노트도 바로 바뀐다
(2026-12-20 사용자 결정: AI가 바꾼 것만 승인을 거친다).
"""

from __future__ import annotations

import html
from pathlib import PurePosixPath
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

    table = area_tree(vault, view, tree, csrf, opt)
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
                   '\'영역 추가\'(종류: 소속)로 먼저 만들거나, 고객사로 적어 둔 내 회사를 소속으로 바꾸면 여기서 고를 수 있어요. '
                   '그때까지 AI는 영역을 모르는 업무 노트를 \'업무\'(업무 공통)에 넣어요.</p></div>')
    reqs = vault.area_requests.pending()
    req_note = (f'<p class="flash" role="status">AI가 올린 영역 변경 요청 {len(reqs)}건이 <a href="/review">승인 대기</a>에 있어요.</p>'
                if reqs else "")
    return req_note + table + default + customer_tree(vault, view, tree, csrf, opt) + add


def area_tree(vault, view, tree: list[dict], csrf: str, opt) -> str:
    """영역 나무. 손잡이(⠿)를 끌어 다른 영역에 놓으면 그 아래로 옮긴다(마우스·터치).
    줄마다 '고치기'를 열면 이름 바꾸기·옮기기(끌기 대신)·합치기·지우기·지난 소속으로 닫기를 한다."""
    e = html.escape
    rows = []
    for x in tree:
        name = x["name"]
        root = name in AREA_ROOTS
        below = view.descendants(name)
        chips = (("" if root else f'<span class="chip">{e(KIND_KO.get(x["kind"], x["kind"]))}</span>')
                 + ('<span class="chip past">지난 소속</span>' if x["state"] == "past" else "")
                 + ('<span class="chip star" title="기본 소속">★ 기본 소속</span>' if x["default"] else ""))
        cnt = f'노트 {x["notes"]}' + (f' · 하위 포함 {x["notes_with_children"]}' if x["notes_with_children"] != x["notes"] else "")
        about = (f'<form method="post" action="/notes/areas">{csrf}<input type="hidden" name="area" value="{e(name)}">'
                 f'<label class="tiny">들어가는 것·들어가지 않는 것<textarea name="summary" rows="2" maxlength="300">{e(x["summary"] or "")}</textarea></label>'
                 f'<label class="tiny">노트마다 함께 정리할 항목<input name="extras" maxlength="300" value="{e(x["extras"] or "")}" '
                 'placeholder="예: 악보 위치, 연습 속도"></label>'
                 '<div class="row"><button class="pri" name="action" value="describe">설명 저장</button></div>'
                 '<p class="tiny">AI가 노트를 어느 영역에 넣을지, 무엇을 더 적을지 정할 때 봐요.</p></form>')
        edit = f'<details class="aed"><summary>✎ 고치기</summary>{about}</details>'
        if not root:
            targets = "".join(opt(y, x["parent"] or "") for y in tree if y["name"].lower() not in below)
            into = "".join(opt(y) for y in tree if y["name"].lower() not in below)
            state_btn = ('<button class="gh" name="action" value="active">다시 지금 소속으로</button>' if x["state"] == "past"
                         else '<button class="gh" name="action" value="past">지난 소속으로 닫기</button>')
            edit = (f'<details class="aed"><summary>✎ 고치기</summary>{about}'
                    f'<form method="post" action="/notes/areas">{csrf}<input type="hidden" name="area" value="{e(name)}">'
                    f'<div class="row"><input name="to" value="{e(name)}" maxlength="80" aria-label="새 이름">'
                    '<button class="pri" name="action" value="rename">이름 바꾸기</button></div>'
                    f'<div class="row"><select name="target" aria-label="상위 영역">{targets}</select>'
                    '<button class="gh" name="action" value="move">이 아래로 옮기기</button></div>'
                    f'<div class="row"><select name="into" aria-label="합칠 영역">{into}</select>'
                    '<button class="gh" name="action" value="merge">여기에 합치기</button></div>'
                    f'<div class="row">{state_btn}<button class="gh" name="action" value="delete">지우기</button></div>'
                    '<p class="tiny">예전 이름은 별칭으로 남아요. 합치거나 지우면 노트는 옮겨지고(지우기는 바로 위 영역으로) '
                    '영역 노트만 휴지통에 가요(30일 안에 되돌리기).</p></form></details>')
        grip = ('<span class="grip" title="끌어서 다른 영역 위에 놓으면 그 아래로 옮겨요" aria-hidden="true">⠿</span>'
                if not root else '<span class="grip none" aria-hidden="true"></span>')
        rows.append(f'<li class="an{" root" if root else ""}" data-name="{e(name)}" data-parent="{e(x["parent"] or "")}" '
                    f'data-depth="{x["depth"]}" style="--d:{x["depth"]}"><div class="ar">{grip}'
                    f'<b class="anm">{e(name)}</b>{chips}<span class="acnt">{cnt}</span>{edit}</div></li>')
    return ('<div class="card"><h3>영역 나무</h3>'
            '<p class="tiny">⠿ 손잡이를 끌어 다른 영역 위에 놓으면 그 아래로 옮겨요. 이름 바꾸기·합치기·지우기는 줄 끝 ✎에서 해요.</p>'
            f'<ul class="atree">{"".join(rows)}</ul>'
            f'<form method="post" action="/notes/areas" id="amove" class="tmove" data-src="area" data-dst="target" hidden>{csrf}'
            '<input type="hidden" name="action" value="move"><input type="hidden" name="area">'
            '<input type="hidden" name="target"></form>'
            '<p class="tiny">★ 기본 소속: AI가 영역을 정할 단서가 없는 업무 노트를 여기에 넣고 "영역 추정"으로 알려 줘요. '
            '고객사·프로젝트에 단 영역은 거기 딸린 기록·일정이 따라가요.</p></div>')


def customer_tree(vault, view, tree: list[dict], csrf: str, opt) -> str:
    """고객사 소속 나무: '업무' 아래 영역마다 거기서 맡는 고객사를 매달아 보여 준다. 고객사를 끌어 다른 소속에 놓으면 옮긴다.
    영역 줄은 놓을 자리일 뿐이고, 영역 자체는 위 영역 나무에서 고친다."""
    e = html.escape
    custs = vault.index.list(folder=CUSTOMERS)
    if not custs:
        return ""
    work = [x for x in tree if view.root_of(x["name"]) == "업무"]
    names = {x["name"] for x in work}
    linked = view.customer_counts()
    at: dict[str, list[dict]] = {}
    for c in sorted(custs, key=lambda c: c["title"]):
        a = view.area_of(c["path"]) or ""
        at.setdefault(a if a in names else "", []).append(c)

    def customer(c: dict, area: str, depth: int) -> str:
        title, path = e(c["title"]), e(c["path"])
        now = view.area_of(c["path"]) or ""
        head = f'<form method="post" action="/notes/areas">{csrf}'
        # 소속이 없으면 첫 칸이 저절로 골라져 이미 정해진 것처럼 보이지 않게 한다.
        none = "" if area else '<option value="" selected disabled>(소속 고르기)</option>'
        edit = (f'<details class="aed"><summary>✎ 고치기</summary>{head}<input type="hidden" name="cust" value="{path}">'
                f'<div class="row"><select name="carea" aria-label="{title} 소속" required>{none}'
                + "".join(opt(x, area) for x in work)
                + '</select><button class="pri" name="action" value="customers">여기로 옮기기</button></div></form>'
                f'{head}<input type="hidden" name="customer" value="{path}">'
                '<div class="row"><select name="parent" aria-label="상위 영역">'
                + "".join(opt(x, "업무") for x in work if x["state"] == "active")
                + '</select><button class="gh" name="action" value="convert">소속으로 바꾸기</button></div>'
                '<p class="tiny">고객사로 적어 둔 내 회사·단체를 소속으로 바꿔요. 딸린 노트도 그 소속으로 들어가요.</p></form></details>')
        out = f'<span class="chip">{e(now)}</span>' if now and not area else ""
        return (f'<li class="an cust" data-id="{path}" data-name="{title}" data-parent="{e(area)}" data-depth="{depth}" '
                f'style="--d:{depth}"><div class="ar"><span class="grip" title="끌어서 다른 소속 위에 놓으면 옮겨요" '
                f'aria-hidden="true">⠿</span><span class="anm">{title}</span><span class="chip kind">고객사</span>{out}'
                f'<span class="acnt">노트 {linked.get(c["title"].lower(), 0)}</span>{edit}</div></li>')

    rows = []
    for x in work:
        name, mine = x["name"], at.get(x["name"], [])
        chips = (('<span class="chip past">지난 소속</span>' if x["state"] == "past" else "")
                 + ('<span class="chip star" title="기본 소속">★</span>' if x["default"] else ""))
        rows.append(f'<li class="an{" root" if name in AREA_ROOTS else ""}" data-name="{e(name)}" data-depth="{x["depth"]}" '
                    f'style="--d:{x["depth"]}"><div class="ar"><span class="grip none" aria-hidden="true"></span>'
                    f'<b class="anm">{e(name)}</b>{chips}<span class="acnt">고객사 {len(mine)}</span></div></li>')
        rows += [customer(c, name, x["depth"] + 1) for c in mine]
    if at.get(""):
        rows.append('<li class="an root nodrop" data-depth="0" style="--d:0"><div class="ar">'
                    '<span class="grip none" aria-hidden="true"></span><b class="anm">소속 없음</b>'
                    f'<span class="acnt">고객사 {len(at[""])}</span></div></li>')
        rows += [customer(c, "", 1) for c in at[""]]
    return ('<div class="card"><h3>고객사 소속</h3>'
            '<p class="tiny">고객사의 ⠿ 손잡이를 끌어 맡는 소속 위에 놓으세요. 딸린 프로젝트·서버·일정도 따라가요.</p>'
            f'<ul class="atree" id="ctree">{"".join(rows)}</ul>'
            f'<form method="post" action="/notes/areas" class="tmove" data-src="cust" data-dst="carea" hidden>{csrf}'
            '<input type="hidden" name="action" value="customers"><input type="hidden" name="cust">'
            '<input type="hidden" name="carea"></form></div>')


# 나무(영역·고객사 소속) 끌어 옮기기. 나무마다 같은 카드의 .tmove 폼으로 보낸다. 고객사 줄에는 놓을 수 없다. 포인터 이벤트라 마우스·터치 둘 다 된다. 자기 자신·자기 하위·지금 상위에는 놓을 수 없다.
AREAS_JS = r"""
document.querySelectorAll('.atree').forEach((t) => {
  const f = t.parentElement.querySelector('.tmove');
  if (!f) return;
  let src = null, ghost = null, over = null;
  const rows = () => [...t.querySelectorAll('.an')];
  const bad = (li, s = src) => {
    if (!li || li === s || li.matches('.cust,.nodrop') || li.dataset.name === s.dataset.parent) return true;
    const all = rows(), i = all.indexOf(s), d = +s.dataset.depth;
    for (let k = i + 1; k < all.length && +all[k].dataset.depth > d; k++) if (all[k] === li) return true;
    return false;
  };
  const clear = () => { if (over) over.classList.remove('over', 'bad'); over = null; };
  const move = (e) => {
    ghost.style.left = (e.clientX + 14) + 'px'; ghost.style.top = (e.clientY + 10) + 'px';
    const el = document.elementFromPoint(e.clientX, e.clientY), hit = el && el.closest('.atree .an'), li = hit && t.contains(hit) ? hit : null;
    if (li !== over) { clear(); over = li; if (li && li !== src) li.classList.add(bad(li) ? 'bad' : 'over'); }
  };
  const end = (ok) => {
    if (!src) return;
    const s = src, target = over; ghost.remove(); s.classList.remove('drag'); clear(); src = null;
    document.body.classList.remove('adragging');
    if (ok && target && !bad(target, s)) {
      f.elements[f.dataset.src].value = s.dataset.id || s.dataset.name; f.elements[f.dataset.dst].value = target.dataset.name; f.submit();
    }
  };
  t.addEventListener('pointerdown', (e) => {
    const g = e.target.closest('.grip'); if (!g || g.classList.contains('none') || e.button > 0) return;
    e.preventDefault(); src = g.closest('.an'); g.setPointerCapture(e.pointerId);
    src.classList.add('drag'); document.body.classList.add('adragging');
    ghost = document.createElement('div'); ghost.className = 'aghost'; ghost.textContent = src.dataset.name;
    document.body.appendChild(ghost); move(e);
  });
  t.addEventListener('pointermove', (e) => { if (src) move(e); });
  t.addEventListener('pointerup', () => end(true));
  t.addEventListener('pointercancel', () => end(false));
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') end(false); });
});
"""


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
            n, r = 0, None
            pairs = list(zip(form.getlist("cust"), form.getlist("carea")))
            for path, area in pairs:
                if not str(area).strip():
                    raise ValueError("옮길 소속을 골라 주세요.")
                r = vault.set_note_area(who, str(path), str(area))
                n += bool(r["changed"])
            if r and len(pairs) == 1:
                return f"고객사 소속: {PurePosixPath(r['path']).stem} → {r['area']}"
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
        if action == "describe":
            r = vault.describe_area(who, str(form.get("area", "")), str(form.get("summary", "")), str(form.get("extras", "")))
            return f"설명 저장: {r['area']}"
        if action == "merge":
            r = vault.merge_area(who, str(form.get("area", "")), str(form.get("into") or form.get("target", "")))
            return f"합침: → {r['into']} (노트 {r['notes_updated']}개 옮김)"
        if action == "delete":
            r = vault.delete_area(who, str(form.get("area", "")))
            return f"지움: 노트 {r['notes_updated']}개는 {r['into']}로"
        raise ValueError("알 수 없는 동작입니다.")

    def mount(self, server) -> None:
        server.custom_route("/notes/areas", methods=["GET", "POST"], include_in_schema=False)(self.save)
