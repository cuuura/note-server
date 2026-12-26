"""요청·장애: 같은 일 알림, 경과(작성자·자료·기한 변경), 노트 화면."""

import re
from datetime import date

import pytest

from note_server.core import progress
from note_server.core.errors import NoteError
from note_server.core.vault import Agent
from note_server.gateway import issue_view

from .test_inbox_merge import _put
from .test_reminder import PW, _client

AI = Agent("me-ai", "draft", via="Claude")
ME = Agent("me", "full")
TS = {"증상": "로그인하면 화면이 비어 있다.", "환경": "운영", "원인": "조사 중", "해결": "확인 안 됨", "재발 방지": "없음"}


def _issue(vault, title="A사 로그인 후 빈 화면", text="일부 사용자가 로그인하면 빈 화면이 나온다.", **props):
    return vault.create(AI, type="issue", title=title, properties={"customer": "[[A사]]", **props},
                        sections={"요청 내용": text}, strict=True)


def _hints(r):
    return {h["code"]: h for h in r.get("link_hints", [])}


def test_same_task_is_found_even_when_titled_differently(vault):
    a = _issue(vault)
    _issue(vault, "A사 인증서 교체 요청", "운영 서버의 SSL 인증서가 1월에 만료되니 교체해 달라고 했다.")
    r = vault.create(AI, type="todo", title="A사 로그인하면 화면이 비어 있음", properties={"customer": "[[A사]]"},
                     sections={"내용": "로그인하면 화면이 비어 있다고 다시 연락이 왔다."}, strict=True)
    h = _hints(r)["same_task"]
    assert r["ok"] and [c["number"] for c in h["candidates"]] == [a["number"]]
    # 지식 노트로 쓴 것도 알리고, 원인이 확인되지 않은 문제 해결 노트는 따로 짚는다
    k = vault.create(AI, type="troubleshooting", title="로그인 후 빈 화면",
                     properties={"hubs": ["[[데이터베이스]]"], "customer": "[[A사]]", "applies_to": ["로그인"], "summary": "빈 화면"},
                     sections=TS, strict=True)
    assert {"same_task", "cause_not_confirmed"} <= set(_hints(k))


def test_same_task_skips_other_work(vault):
    a = _issue(vault)
    r = _issue(vault, "A사 월말 보고서 출력 깨짐", "월말 보고서를 인쇄하면 표의 오른쪽이 잘린다.")
    assert "same_task" not in _hints(r)
    # 서로 이은 후속 작업은 다시 알리지 않는다
    r = _issue(vault, "A사 로그인 후 빈 화면 운영 반영", related=[f"[[{a['title']}]]"])
    assert "same_task" not in _hints(r)
    vault.update_task(AI, task=a["path"], state="done", memo="조건을 고쳐 해결했다.")
    vault.update_task(AI, task=r["path"], state="done")
    assert "same_task" not in _hints(_issue(vault, "A사 로그인하면 빈 화면"))


def test_merging_a_duplicate_moves_the_inbox_note(vault):
    a = _issue(vault)
    inbox = _put(vault, "12월 23일 통화")
    number = vault.index.get_meta(inbox)["number"]
    r = vault.create(AI, type="todo", title="A사 로그인하면 빈 화면 재현", properties={"customer": "[[A사]]", "source": "[[12월 23일 통화]]"},
                     sections={"내용": "로그인하면 빈 화면이 나오는 것을 재현했다."}, strict=True)
    assert "same_task" in _hints(r)
    vault.update_task(AI, task=a["path"], memo="재현했다.", inbox=["12월 23일 통화"])
    vault.delete(AI, note=r["path"], base_hash=r["version"], reason="같은 일이라 옮김")
    n = vault.read(a["path"])
    e = issue_view.split(n["body"])[1][0]
    assert (e.text, e.who, e.sources) == ("재현했다.", "Claude", (number,))
    assert vault.read(inbox)["properties"]["status"] == "merged" and vault.merged_into(inbox) == [a["path"]]


@pytest.mark.parametrize("old,new,text", [
    ("2026-12-22", "2026-12-29", "기한을 12월 22일에서 12월 29일로 미뤘다."),
    ("2026-12-29", "2026-12-22", "기한을 12월 29일에서 12월 22일로 당겼다."),
    ("2026-12-29", "2027-01-05", "기한을 2026년 12월 29일에서 2027년 1월 5일로 미뤘다."),
    ("2026-12-22T09:00", "2026-12-22T14:30", "기한을 12월 22일 9시에서 12월 22일 14시 30분으로 미뤘다."),
    (None, "2026-12-29", "기한을 12월 29일로 정했다."),
    ("2026-12-29", None, "기한(12월 29일)을 없앴다."),
    (date(2026, 12, 29), "2026-12-29", ""),
])
def test_due_sentence(old, new, text):
    assert progress.due_sentence(old, new) == text
    if text:
        e = progress.parse(progress.line(date(2026, 12, 25), text, "me"))[0]
        assert e.is_due and (e.when, e.who) == ("12월 25일", "me")


def test_progress_lines(vault):
    r = _issue(vault, due="2026-12-22")
    vault.update_task(AI, task=r["path"], memo="개발 서버에서 재현했다.\n- 권한이 두 개인 계정만 그렇다.")
    vault.postpone_task(ME, task=r["path"], days=7, via="일정 페이지에서 7일 미룸")
    vault.update_task(ME, task=r["path"], state="doing", via="일정 페이지에서")
    note = vault.read(r["path"])["body"]
    md, entries, log = issue_view.split(note)
    assert len(entries) == 2 and entries[0].is_due and entries[0].who == "me"
    assert entries[1].who == "Claude" and entries[1].text.endswith("그렇다.") and "\n- 권한" in entries[1].text
    assert progress.last(entries) == entries[1]
    assert "일정 페이지에서" not in " ".join(e.text for e in entries)
    assert any("state: todo → doing; 일정 페이지에서" in v for v in log.values()) and "진행 기록" not in md
    # 편집 화면에서 아무것도 바꾸지 않으면 저장하지 않는다
    assert vault.update_task(ME, task=r["path"], state="doing", via="일정 화면에서 편집").get("unchanged")


def test_converted_task_keeps_a_readable_summary(vault):
    r = vault.create(AI, type="todo", title="A사 느림", properties={"customer": "[[A사]]"}, sections={"내용": "느리다."}, strict=True)
    vault.update_task(ME, task=r["path"], state="doing", via="일정 페이지에서")
    vault.update_task(AI, task=r["path"], extra={"form": "issue"},
                      sections={"내용": None, "다음 할 일": "- 로그 보기", "요청 내용": "조회 화면이 느리다고 했다."})
    assert vault.read(r["path"])["sections"] == ["다음 할 일", "요청 내용", "진행 기록"]
    assert vault.index.get_meta(r["path"])["summary"] == "조회 화면이 느리다고 했다."


def test_created_progress_is_signed_and_free_text_is_kept(vault):
    r = vault.create(AI, type="issue", title="A사 느림", properties={"customer": "[[A사]]"},
                     sections={"요청 내용": "느리다.", "경과": "- 12월 23일: 로그를 봤다.\n- 12월 22일: 접수했다. (전화)"}, strict=True)
    entries = issue_view.split(vault.read(r["path"])["body"])[1]
    assert [(e.when, e.text, e.who) for e in entries] == [
        ("12월 23일", "로그를 봤다.", "Claude"), ("12월 22일", "접수했다. (전화)", "Claude")]
    assert progress.parse("그냥 쓴 글\n- 12월 1일: 뒤") is None
    md, entries, _ = issue_view.split("## 경과\n\n그냥 쓴 글\n\n## 요청 내용\n\n느리다.")
    assert entries is None and "그냥 쓴 글" in md


def test_issue_page(vault, tmp_path):
    r = _issue(vault, due="2026-12-22")
    vault.update_task(AI, task=r["path"], memo="첫 화면 조건을 <b>고쳤다</b>.")
    vault.update_task(AI, task=r["path"], due="2026-12-29", sections={"원인": "권한이 두 개다."})
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/notes"})
    url = f"/notes/n/{vault.ref_of(r['path'])}"
    page = c.get(url).text
    card = page[page.index('class="wcard"'):page.index('<article class="body">')]
    assert "첫 화면 조건을" in card and "미뤘다" not in card and "12월 29일(화)" in card
    body = page[page.index('<article class="body">'):page.index("</article>")]
    assert issue_view.SLOT not in page and "<b>고쳤다" not in body and "(작성:" not in body and "Claude" in body
    assert body.index("미뤘다") < body.index("첫 화면 조건을") < body.index("요청 내용") < body.index("원인")
    assert "진행 기록" not in body and "기한: 2026-12-22 → 2026-12-29" in page
    token = re.search(r'name="csrf" value="([^"]+)"', card).group(1)
    n = str(vault.ref_of(r["path"]))
    page = c.post("/notes/progress", data={"csrf": token, "n": n, "state": "done"}).text
    assert vault.read(r["path"])["properties"]["state"] == "done" and "상태: 할 일 → 끝남" in page
    page = c.post("/notes/progress", data={"csrf": token, "n": n, "memo": "A사가 확인했다."}).text
    assert "A사가 확인했다." in page[page.index('class="wcard"'):page.index('<article class="body">')]
    assert "만료" in c.post("/notes/progress", data={"csrf": "x", "n": n, "state": "todo"}).text
    assert vault.read(r["path"])["properties"]["state"] == "done"


def _login(vault, tmp_path):
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/notes"})
    return c


def test_chain_links_both_ways_and_joins_progress(vault, tmp_path):
    a = _issue(vault, "A사 연동 개발", "개발 서버에 연동 모듈을 반영한다.")
    vault.update_task(AI, task=a["path"], state="done", memo="개발 서버에 반영했다.")
    b = _issue(vault, "A사 연동 운영 반영", "운영 서버에 반영한다.", follows=[f"#{a['number']}"], due="2026-12-28")
    assert b["ok"] and vault.read(b["path"])["properties"]["follows"] == ["[[A사 연동 개발]]"]
    assert [(x["relation"], x["number"], x.get("last", "")[-12:]) for x in vault.read(b["path"])["chain"]] == [
        ("앞선 일", a["number"], "개발 서버에 반영했다.")]
    assert [(x["relation"], x["number"]) for x in vault.read(a["path"])["chain"]] == [("다음 일", b["number"])]
    c = _login(vault, tmp_path)
    page = c.get(f"/notes/n/{vault.ref_of(b['path'])}").text
    card = page[page.index('class="wcard"'):page.index('<article class="body">')]
    assert "앞선 일의 마지막 경과" in card and "개발 서버에 반영했다." in card and "끝남</span>" in card
    vault.update_task(AI, task=b["path"], memo="운영 반영을 요청했다.")
    page = c.get(f"/notes/n/{vault.ref_of(a['path'])}").text
    body = page[page.index('<article class="body">'):page.index("</article>")]
    assert body.index("운영 반영을 요청했다.") < body.index("이 일 ·") < body.index("개발 서버에 반영했다.")
    # 거꾸로 이으면 막는다
    for bad in (a, b):
        with pytest.raises(NoteError):
            vault.update_task(AI, task=a["path"], extra={"follows": [f"#{bad['number']}"]})
    # 앞선 일을 지워도 고칠 수 있다
    vault.delete(ME, note=a["path"])
    assert vault.update_task(AI, task=b["path"], memo="회신을 받았다.")["ok"]
    assert "chain" not in vault.read(b["path"])


def test_finished_task_is_offered_as_the_earlier_one(vault):
    a = _issue(vault)
    vault.update_task(AI, task=a["path"], state="done", memo="고쳤다.")
    r = _issue(vault, "A사 로그인하면 빈 화면 재발")
    h = _hints(r)
    assert "same_task" not in h and [c["number"] for c in h["earlier_task"]["candidates"]] == [a["number"]]
    vault.update_task(AI, task=r["path"], extra={"follows": [a["title"]]})
    assert vault.chain(r["path"])["prev"][0]["path"] == a["path"]


def test_replaced_note_opens_the_new_one(vault, full, tmp_path):
    old = vault.create(ME, type="troubleshooting", title="빈 화면 원인 조사",
                       properties={"hubs": ["[[데이터베이스]]"], "applies_to": ["로그인"], "customer": "[[A사]]", "summary": "빈 화면"},
                       sections=TS)
    new = _issue(vault)
    assert vault.merged_into(old["path"]) == []
    vault.set_properties(ME, path=old["path"], base_hash=old["version"],
                         properties={"status": "outdated", "replaced_by": f"[[{new['title']}]]"})
    assert vault.merged_into(old["path"]) == [new["path"]]
    assert [x["path"] for x in vault.search("빈 화면")["results"]][-1] == old["path"]
    c = _login(vault, tmp_path)
    url = f"/notes/n/{vault.ref_of(old['path'])}"
    r = c.get(url, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/notes/n/{vault.ref_of(new['path'])}"
    assert "원본 보기 1" in c.get(url).text and "병합된 노트" in c.get(url + "?orig=1").text
    folder = c.get("/notes/folder?f=10-notes").text
    assert "정리된 노트 1건은 숨겼어요" in folder and 'class="card" href="' + url not in folder
