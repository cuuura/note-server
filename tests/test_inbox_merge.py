"""수집함 내용을 기존 노트에 병합했을 때 수집함 노트가 정리됨으로 바뀌는지."""
import re

import pytest

from note_server.core.errors import NoteError
from note_server.core.note import Note
from note_server.core.vault import Agent, Vault
from tests.test_review import PW, _client, _csrf, _verified
from tests.test_vault import HOWTO_PROPS, HOWTO_SECTIONS

AI = Agent("claude", "draft")


def _put(vault, name, body="VPN 주소가 바뀜", status="new"):
    rel = f"00-inbox/{name}.md"
    vault.system_write(rel, f"---\ntype: inbox\nstatus: {status}\nsource: 수집 페이지\n---\n\n## 지시\n\n{body}\n", "me",
                       "수집", expect=None)
    return rel


def _props(vault, rel):
    return Note.parse((vault.root / rel).read_text(encoding="utf-8")).properties


def _draft(vault, title="접속 절차", **props):
    return vault.create(AI, type="howto", title=title, properties={**HOWTO_PROPS, **props}, sections=HOWTO_SECTIONS)


def _propose(vault, path, inbox, text="추가 확인", agent=AI, section="참고"):
    return vault.propose_edit(agent, note=path, base_hash=vault.read(path)["version"], reason="수집함 반영",
                              sections={section: text}, inbox=inbox)


def test_append_and_edit_draft_keep_old_source(vault):
    a, b = _put(vault, "자료 하나"), _put(vault, "자료 둘")
    n = _draft(vault, source="회의 메모")
    r = vault.append_section(AI, path=n["path"], base_hash=n["version"], section="참고", content="추가", inbox=["자료 하나"])
    assert r["inbox_done"] == [a]
    r = vault.edit_draft(AI, path=n["path"], base_hash=r["version"], inbox=[f"#{_props(vault, b)['number']}"])
    assert r["inbox_done"] == [b]
    assert _props(vault, n["path"])["source"] == ["회의 메모", "[[자료 하나]]", "[[자료 둘]]"]
    assert _props(vault, a)["status"] == "merged" and _props(vault, a)["notes"] == ["[[접속 절차]]"]


def test_inbox_must_be_a_ready_inbox_note(vault):
    n = _draft(vault)
    _put(vault, "녹음", status="waiting")
    for ref, code in (("접속 절차", "bad_request"), ("녹음", "inbox_waiting")):
        with pytest.raises(NoteError) as e:
            vault.append_section(AI, path=n["path"], base_hash=n["version"], section="참고", content="x", inbox=[ref])
        assert e.value.code == code
    assert vault.read(n["path"])["version"] == n["version"]


def test_update_task_marks_done(vault):
    rel = _put(vault, "일정 메일")
    t = vault.create(AI, type="task", title="점검", properties={"state": "todo", "due": "2026-12-30"}, sections={"내용": "점검"})
    r = vault.update_task(AI, task=t["path"], due="2026-12-31", inbox=["일정 메일"])
    assert r["inbox_done"] == [rel] and _props(vault, t["path"])["source"] == ["[[일정 메일]]"]
    other = _put(vault, "같은 내용 메일")
    r = vault.update_task(AI, task=t["path"], due="2026-12-31", inbox=["같은 내용 메일"])  # 바뀐 값이 없어도 정리됨
    assert r["inbox_done"] == [other]


def test_proposal_waits_then_done(vault, full):
    path, _ = _verified(vault, full)
    rel = _put(vault, "vpn 정보")
    p = _propose(vault, path, ["vpn 정보"])
    assert p["inbox_waiting"] == ["vpn 정보"] and _props(vault, rel)["status"] == "proposed"
    assert vault.search("", type="inbox", status="new")["count"] == 0
    vault.decide_proposal("me", pid=p["proposal"], action="apply")
    assert _props(vault, rel)["status"] == "merged" and _props(vault, path)["source"] == ["[[vpn 정보]]"]


def test_reject_replace_and_delete_give_it_back(vault, full):
    path, _ = _verified(vault, full)
    a, b = _put(vault, "자료 하나"), _put(vault, "자료 둘")
    p = _propose(vault, path, ["자료 하나"])
    vault.decide_proposal("me", pid=p["proposal"], action="reject")
    assert _props(vault, a)["status"] == "new"
    _propose(vault, path, ["자료 하나"])
    _propose(vault, path, ["자료 둘"])  # 같은 에이전트의 새 제안이 앞의 것을 바꾼다
    assert (_props(vault, a)["status"], _props(vault, b)["status"]) == ("new", "proposed")
    vault.delete(full, note=path)
    assert _props(vault, b)["status"] == "new"


def test_two_agents_can_add_sources_to_one_note(vault, full):
    path, _ = _verified(vault, full)
    a, b = _put(vault, "자료 하나"), _put(vault, "자료 둘")
    p1 = _propose(vault, path, ["자료 하나"], section="주의")
    p2 = _propose(vault, path, ["자료 둘"], agent=Agent("chatgpt", "draft"), section="절차", text="1. 새로 쓴 절차")
    vault.decide_proposal("me", pid=p1["proposal"], action="apply")
    vault.decide_proposal("me", pid=p2["proposal"], action="apply")
    assert _props(vault, path)["source"] == ["[[자료 하나]]", "[[자료 둘]]"]
    assert _props(vault, a)["status"] == _props(vault, b)["status"] == "merged"


def test_sent_back_after_proposal_stays_new(vault, full):
    path, _ = _verified(vault, full)
    rel = _put(vault, "자료 하나")
    p = _propose(vault, path, ["자료 하나"])
    vault.reopen_inbox("me", path=rel, base_hash=vault.read(rel)["version"], comment="일정으로도 넣어 줘")
    vault.settle_merged_inbox()
    vault.decide_proposal("me", pid=p["proposal"], action="apply")
    assert _props(vault, rel)["status"] == "new" and vault.read(rel)["review_comments"]


def test_startup_settles_already_merged(vault, full, vault_dir, tmp_path):
    a, b, c = _put(vault, "예전 자료"), _put(vault, "돌려보낸 자료"), _put(vault, "안 옮긴 자료")
    n = _draft(vault, source=["[[돌려보낸 자료]]"])
    vault.reopen_inbox("me", path=b, base_hash=vault.read(b)["version"], comment="")
    full_path = vault_dir / n["path"]
    full_path.write_text(full_path.read_text(encoding="utf-8").replace("[[돌려보낸 자료]]", "[[예전 자료]]"), encoding="utf-8")
    again = Vault(vault_dir, tmp_path / "again.db", git=False)
    assert _props(again, a)["status"] == "done" and _props(again, a)["notes"] == ["[[접속 절차]]"]
    assert _props(again, b)["status"] == _props(again, c)["status"] == "new"
    assert again.settle_merged_inbox() == []


def test_clashing_secret_number_links_as_related(vault):
    """노트의 <IP-1>과 수집함의 <IP-1>이 다른 비밀 노트면 출처로 넣지 않는다(링크 맞추기가 엉뚱하게 고친다)."""
    rel = _put(vault, "B 자료", "주소 [[B사 WAS|<IP-1>]]")
    n = _draft(vault)
    r = vault.append_section(AI, path=n["path"], base_hash=n["version"], section="참고", content="[[A사 WAS|<IP-1>]] 서버")
    vault.append_section(AI, path=n["path"], base_hash=r["version"], section="참고", content="추가", inbox=["B 자료"])
    props = _props(vault, n["path"])
    assert "source" not in props and "[[B 자료]]" in props["related"]
    assert _props(vault, rel)["status"] == "merged"


def test_web_tidy(vault, full, tmp_path):
    path, _ = _verified(vault, full)
    a, b = _put(vault, "자료 하나"), _put(vault, "자료 둘")
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    from note_server.gateway.links import note_url
    assert "정리됨으로 표시" in c.get(note_url(vault, a)).text
    no = _props(vault, path)["number"]

    def send(rel, into):
        page = c.get("/notes/tidy", params={"path": rel}).text
        ver = re.search(r'name="version" value="([^"]+)"', page).group(1)
        return page, c.post("/notes/tidy", data={"csrf": _csrf(page), "path": rel, "version": ver, "into": into})

    page, r = send(a, "없는 노트")
    assert f"#{no} DB 이관 절차" in page and "노트를 찾지 못했습니다" in r.text and _props(vault, a)["status"] == "new"
    send(a, f"#{no} DB 이관 절차")
    send(b, "")
    assert (_props(vault, a)["status"], _props(vault, b)["status"]) == ("merged", "done")
    assert _props(vault, path)["source"] == ["[[자료 하나]]"] and _props(vault, path)["status"] == "verified"
    assert "notes" not in _props(vault, b)
    assert 'href="/notes/tidy' not in c.get(note_url(vault, a) + "?orig=1").text


def test_merged_opens_target_and_original_stays_readable(vault, full, tmp_path):
    from note_server.gateway.links import note_url

    path, _ = _verified(vault, full)
    a = _put(vault, "자료 하나", "원문 문장")
    p = _propose(vault, path, ["자료 하나"])
    vault.decide_proposal("me", pid=p["proposal"], action="apply")
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    src, dst = note_url(vault, a), note_url(vault, path)
    r = c.get(src, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == dst
    page = c.get(dst).text
    assert "원본 보기 1" in page and f'href="{src}?orig=1"' in page and f'href="{src}"' not in page
    orig = c.get(src + "?orig=1").text
    assert "원문 문장" in orig and "병합됨" in orig and f'병합된 노트: <a href="{dst}">' in orig
    listed = c.get("/notes/folder", params={"f": "00-inbox", "done": "1"}).text
    assert "→ #" in listed and "병합됨" in listed
    assert "자료 하나" not in c.get("/notes/folder", params={"f": "00-inbox"}).text.split('<h1 class="title">')[1]
    # 다시 정리 요청으로 돌려보내면 원본이 다시 바로 열린다
    vault.reopen_inbox("me", path=a, base_hash=vault.read(a)["version"])
    assert "원문 문장" in c.get(src).text


def test_old_done_split_once_by_age(vault, full, vault_dir, tmp_path, monkeypatch):
    """예전 '정리됨' 가운데 수집함 노트보다 먼저 있던 노트에 합친 것만 병합됨으로."""
    ages = {}
    monkeypatch.setattr(Vault, "_born", lambda self, rel: ages.get(rel, ""))
    old, _ = _verified(vault, full, "먼저 있던 노트")
    a, b = _put(vault, "합친 자료"), _put(vault, "새 노트가 된 자료")
    new, _ = _verified(vault, full, "나중에 만든 노트")
    ages.update({old: "100", a: "200", b: "200", new: "300"})
    for rel, made in ((a, "먼저 있던 노트"), (b, "나중에 만든 노트")):
        vault._mark_inbox_done(f"[[{rel[9:-3]}]]", made, full)
    (vault_dir / ".note-server/inbox-merged").unlink(missing_ok=True)
    assert vault.label_merged_inbox() == [a]
    assert (_props(vault, a)["status"], _props(vault, b)["status"]) == ("merged", "done")
    assert vault.label_merged_inbox() == []


def test_create_is_done_not_merged(vault):
    rel = _put(vault, "새 자료")
    _draft(vault, source="[[새 자료]]")
    assert _props(vault, rel)["status"] == "done"


def test_source_number_or_bare_name_is_linked(vault):
    """AI가 출처를 링크가 아니라 번호나 이름만으로 줘도 정리됨이 된다."""
    for i, form in enumerate(("#{n}", "[[#{n}]]", "{t}", "00-inbox/{t}.md", "[[00-inbox/{t}]]")):
        name = f"자료 {i}"
        rel = _put(vault, name)
        r = _draft(vault, f"절차 {i}", source=form.format(n=_props(vault, rel)["number"], t=name))
        assert (_props(vault, rel)["status"], _props(vault, r["path"])["source"]) == ("done", f"[[{name}]]"), form
    a, b, c = _put(vault, "하나"), _put(vault, "둘"), _put(vault, "셋")
    r = _draft(vault, "여럿", source=f"#{_props(vault, a)['number']}, #{_props(vault, b)['number']}")
    assert _props(vault, r["path"])["source"] == ["[[하나]]", "[[둘]]"]
    assert {_props(vault, x)["status"] for x in (a, b)} == {"done"}
    vault.set_properties(AI, path=r["path"], base_hash=r["version"], properties={"source": ["[[하나]]", f"#{_props(vault, c)['number']}"]})
    assert _props(vault, c)["status"] in ("done", "merged") and _props(vault, r["path"])["source"] == ["[[하나]]", "[[셋]]"]


def test_source_that_is_not_a_ready_inbox_note_is_kept(vault):
    rel = _put(vault, "확인 전", status="check")
    for i, src in enumerate(("회의 메모", "[[없는 노트]]", "#9999", "확인 전", ["회의 메모", "[[없는 노트]]"])):
        r = _draft(vault, f"그대로 {i}", source=src)
        assert _props(vault, r["path"])["source"] == src
    assert _props(vault, rel)["status"] == "check"


def test_proposal_source_number_waits(vault, full):
    path, _ = _verified(vault, full)
    rel = _put(vault, "제안 자료")
    vault.propose_edit(AI, note=path, base_hash=vault.read(path)["version"], reason="출처 추가",
                       properties={"source": f"#{_props(vault, rel)['number']}"})
    assert _props(vault, rel)["status"] == "proposed"


def test_open_tidied_note_is_not_in_tree(vault, tmp_path):
    from note_server.gateway.links import note_url

    rel = _put(vault, "보던 자료")
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    tree = '<summary><span>수집함</span>'
    assert tree in c.get(note_url(vault, rel)).text
    _draft(vault, source="[[보던 자료]]")
    page = c.get(note_url(vault, rel)).text
    assert "VPN 주소가 바뀜" in page and tree not in page
