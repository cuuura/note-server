"""AI가 저장 응답을 받지 못해 같은 요청을 되풀이해도 두 번 저장하지 않는다. 일정 찾기와 수집함 원본의 영역도 함께 본다."""

import asyncio
import re

import pytest

from note_server.core.errors import Problems
from note_server.gateway.mcp_app import build

from .test_gateway import Client, _payload, _settings
from .test_query import _put

TASK = {"due": "2027-01-05", "owner": "나"}
TALK = {"summary": "통화했다", "area": "[[업무]]"}


@pytest.fixture
def v(vault):
    vault.ensure_areas()
    return vault


def _task(v, agent, body="계정 신청서를 정리한다.", **props):
    return v.create(agent, type="task", title="견적 발송", properties={**TASK, **props}, sections={"내용": body})


def test_same_task_is_saved_once(v, drafter):
    a = _task(v, drafter)
    b = _task(v, drafter)
    assert b["already_saved"] and (b["path"], b["number"], b["version"]) == (a["path"], a["number"], a["version"])
    other = _task(v, drafter, body="다른 회사에 보낸다.")
    assert other["path"] != a["path"] and "already_saved" not in other
    assert _task(v, drafter, body="다른 회사에 보낸다.")["path"] == other["path"]  # 날짜를 붙여 만든 것도 알아본다
    assert v.schedule(start="2027-01-01", end="2027-01-31")["count"] == 2


def test_edited_or_older_note_is_not_a_retry(v, drafter):
    a = _task(v, drafter)
    v.update_task(drafter, task=a["path"], state="doing")
    b = _task(v, drafter, state="todo")
    assert b["path"] != a["path"]
    p = v.root / b["path"]
    p.write_text(re.sub(r"(?m)^created: .*$", "created: 2026-01-01", p.read_text(encoding="utf-8")), encoding="utf-8")
    v.index.sync()
    with pytest.raises(Problems):
        _task(v, drafter, state="todo")


def test_person_can_still_make_two(v, full):
    a = _task(v, full)
    assert _task(v, full)["path"] != a["path"]


def test_same_talk_is_saved_once(v, drafter):
    def talk(body):
        return v.create(drafter, type="talk", title="김 부장 통화", properties=dict(TALK), sections={"나눈 이야기": body})

    a = talk("일정 이야기를 했다.")
    assert talk("일정 이야기를 했다.")["path"] == a["path"]
    assert talk("견적 이야기를 했다.")["path"] != a["path"]


def test_same_memo_is_written_once(v, drafter):
    issue = v.create(drafter, type="issue", title="접속 장애", properties={"customer": "[[A사]]"},
                     sections={"요청 내용": "접속이 안 된다."}, strict=True)
    for path in (issue["path"], _task(v, drafter)["path"]):
        v.update_task(drafter, task=path, memo="방화벽 로그를 확인했다.")
        again = v.update_task(drafter, task=path, memo="방화벽 로그를 확인했다.")
        assert again["already_saved"]
        v.update_task(drafter, task=path, memo="로그를 확인했다.")
        v.update_task(drafter, task=path, memo="방화벽 로그를 확인했다.", state="done")
        body = v.read(path)["body"]
        assert body.count("방화벽 로그를 확인했다.") == 1 and body.count("로그를 확인했다.") == 2
        assert v.read(path)["properties"]["state"] == "done"


def test_inbox_follows_the_areas_of_its_results(v, drafter):
    for name, area in (("결과 하나", "업무"), ("결과 둘", "개인")):
        _put(v, "10-notes", name, "본문", type="memo", area=f'"[[{area}]]"')
    _put(v, "00-inbox", "원본 하나", "원본", type="inbox", status="done", notes='["[[결과 둘]]"]')
    _put(v, "00-inbox", "원본 둘", "원본", type="inbox", status="done", notes='["[[결과 하나]]", "[[결과 둘]]"]')
    _put(v, "00-inbox", "원본 셋", "원본", type="inbox", status="new")
    v.index.sync()
    view = v.areas()
    path = "00-inbox/원본 {}.md".format
    assert path("하나") in view.paths_in("개인") and path("하나") not in view.paths_in("업무")
    assert path("둘") in view.paths_in("개인") and path("둘") in view.paths_in("업무")
    assert view.area_of(path("셋")) is None


def test_schedule_query_looks_everywhere_and_tool_version(vault_dir, tmp_path):
    async def run():
        server = build(_settings(vault_dir, tmp_path, local_agent="tester", local_grade="draft"))
        async with Client(server) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
            rules = _payload(await c.call_tool("get_guidelines", {}))
            assert re.fullmatch(r"[0-9a-f]{8}", rules["tools_version"])
            assert f"도구 판: {rules['tools_version']}" in tools["get_guidelines"].description
            made = _payload(await c.call_tool("create_task", {"title": "인증서 교체", "date": "2025-03-04", "state": "done",
                                                              "content": "인증서를 바꾼다."}))
            assert made["ok"]
            out = _payload(await c.call_tool("list_schedule", {"query": "인증서"}))
            assert [i["title"] for i in out["items"]] == ["인증서 교체"] and out["period"] == "all"
            assert _payload(await c.call_tool("list_schedule", {"query": "인증서", "range": "this_week"}))["count"] == 0
            assert _payload(await c.call_tool("list_schedule", {}))["count"] == 0

    asyncio.run(run())
