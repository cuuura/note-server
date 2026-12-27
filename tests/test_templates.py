"""노트 틀: 정의 파일, 새 노트 검사, 개인·업무에 따른 규칙과 승인."""

import json

import pytest
from mcp.client import Client

from note_server.core import templates
from note_server.core.errors import NoteError, Problems
from note_server.core.guidelines import guidelines
from note_server.core.schema import TYPES
from note_server.gateway.mcp_app import build

from .test_gateway import _payload, _settings
from .test_schedule import codes


@pytest.fixture
def pv(vault, full):
    """영역(개인 > 사람)까지 갖춘 볼트."""
    vault.ensure_areas()
    vault.create_area_as("me", "사람", "개인", summary="가족·친구와 나눈 대화", extras="상대, 약속")
    return vault


TALK = {"나눈 이야기": "책은 내가 들러 받기로 했다."}


def test_every_builtin_template_is_complete():
    ts = templates.builtin()
    assert len(ts) == 22
    for key, t in ts.items():
        assert t.kind in templates.KINDS and t.when and t.title and t.title_example, key
        assert set(t.modes) <= {"개인", "업무"} and t.modes, key
        # 저장 검사가 보는 필수 섹션은 틀에도 필수로 있어야 한다
        assert set(TYPES[t.type].required_sections) <= set(t.required), key
    assert {t.type for t in ts.values()} == set(TYPES) - {"hub", "area", "log"}


def test_guidelines_give_list_first_then_one_template():
    g = guidelines()
    assert {"type", "label", "kind", "modes", "when", "not_when"} == set(g["templates"][0])
    assert "sections" not in json.dumps(g["templates"])
    one = guidelines("대화")["templates"]
    assert list(one) == ["talk"] and one["talk"]["example"] and one["talk"]["sections"][0]["required"]
    assert set(guidelines("task")["templates"]) == {"event", "todo", "issue"}
    assert guidelines("log")["error"] == "retired_type" and guidelines("없음")["error"] == "unknown_type"


def test_new_note_is_checked_against_template(pv, drafter):
    with pytest.raises(Problems) as e:
        pv.create(drafter, type="talk", title="지민과 통화", properties={"area": "사람"},
                  sections={"나눈 이야기": "가" * 2501}, strict=True)
    assert {"missing_property", "too_long"} <= codes(e.value)
    r = pv.create(drafter, type="대화", title="지민과 통화", properties={"area": "사람", "summary": "책 받기", "people": ["지민"]},
                  sections={"기억할 것": "집들이 날짜는 미정", **TALK}, strict=True)
    assert r["path"] == "40-logs/지민과 통화.md" and r["filled_by_server"]["date"]
    body = pv.read(r["path"])["body"]
    assert body.index("나눈 이야기") < body.index("기억할 것")  # 틀의 순서대로
    # 같은 사람과의 다음 통화는 날짜를 붙여 구분한다
    r = pv.create(drafter, type="talk", title="지민과 통화", properties={"area": "사람", "summary": "약속", "date": "2026-12-30"},
                  sections=TALK, strict=True)
    assert r["title"] == "지민과 통화 (2026-12-30)"
    with pytest.raises(NoteError) as e:
        pv.create(drafter, type="log", title="x", sections={}, strict=True)
    assert e.value.code == "retired_type"


def test_length_rule_can_be_ignored(pv, drafter):
    pv.profile.set_ignore(["too_long"])
    pv.create(drafter, type="talk", title="긴 통화", properties={"area": "사람", "summary": "긴 이야기"},
              sections={"나눈 이야기": "가" * 2501}, strict=True)


def test_hub_is_required_only_for_work(pv, drafter):
    secs = {"배경": "x", "검토한 선택지": "x", "결정": "x", "이유": "x", "영향 범위": "x"}
    with pytest.raises(Problems) as e:
        pv.create(drafter, type="decision", title="업무 결정", properties={"summary": "s"}, sections=secs)
    assert "missing_property" in codes(e.value)
    pv.create(drafter, type="decision", title="개인 결정", properties={"summary": "s", "area": "사람"}, sections=secs)


def test_group_gives_area_to_its_notes(pv, drafter):
    pv.create(drafter, type="group", title="선형대수", properties={"area": "사람", "summary": "2학기 과목", "state": "active"},
              sections={"무엇인지": "2학기 전공 과목"}, strict=True)
    r = pv.create(drafter, type="lesson", title="선형대수 7주차", properties={"project": "[[선형대수]]", "summary": "고윳값"},
                  sections={"핵심 내용": "고윳값은 배수다."}, strict=True)
    assert r["filled_by_server"]["area"] == "개인/사람"


def test_issue_keeps_progress_in_one_note(vault, drafter):
    with pytest.raises(Problems) as e:
        vault.create(drafter, type="issue", title="A사 빈 화면", sections={"지금 상황": "조사 중이다."}, strict=True)
    assert {x.details["section"] for x in e.value.items} == {"요청 내용"}
    r = vault.create(drafter, type="issue", title="A사 빈 화면", properties={"customer": "[[A사]]"},
                     sections={"완료 조건": "정상 화면", "요청 내용": "빈 화면", "지금 상황": "조사 중이다."}, strict=True)
    n = vault.read(r["path"])
    assert n["properties"]["type"] == "task" and n["properties"]["form"] == "issue"
    vault.update_task(drafter, task="A사 빈 화면", memo="재현했다.")
    vault.update_task(drafter, task="A사 빈 화면", memo="고쳐 반영했다.", state="doing", sections={"지금 상황": "확인을 기다린다."})
    body = vault.read(r["path"])["body"]
    assert "조사 중이다" not in body and "확인을 기다린다" in body
    assert body.index("고쳐 반영했다.") < body.index("재현했다.") < body.index("## 완료 조건") < body.index("## 진행 기록")
    assert vault.schedule()["undated"][0]["form"] == "issue"
    with pytest.raises(NoteError):
        vault.update_task(drafter, task="A사 빈 화면", sections={"진행 기록": "지움"})
    # 보통 일정도 요청·장애로 바꿀 수 있다
    vault.create(drafter, type="task", title="신고 확인", properties={"due": "2026-12-30"}, sections={"내용": "x"})
    vault.update_task(drafter, task="신고 확인", extra={"form": "issue"})
    with pytest.raises(Problems):
        vault.update_task(drafter, task="신고 확인", extra={"form": "other"})


def test_vault_can_override_a_template(vault, drafter):
    d = vault.root / templates.VAULT_DIR
    d.mkdir(parents=True)
    (d / "memo.yaml").write_text(
        "label: 메모\nkind: 지식\ntype: howto\nwhen: 짧은 글\nsections:\n  - {name: 내용, required: true, guide: 한 줄, max: 5}\n",
        encoding="utf-8")
    (d / "talk.yaml").write_text("kind: [깨진", encoding="utf-8")
    ts = vault.templates.all()
    assert ts["memo"].when == "짧은 글" and ts["memo"].type == "memo" and ts["memo"].kind == "메모"
    assert ts["talk"] == templates.builtin()["talk"]  # 잘못 고친 파일은 기본 틀로
    with pytest.raises(Problems) as e:
        vault.create(drafter, type="memo", title="긴 메모", properties={"summary": "s"}, sections={"내용": "여섯 글자다"}, strict=True)
    assert codes(e.value) == {"too_long"}


def test_area_description_and_extras(pv):
    from note_server.core import area_requests as ar

    assert next(x for x in pv.areas().tree() if x["name"] == "사람")["extras"] == "상대, 약속"
    req = ar.new_request(pv, "ai", "Claude", [
        {"op": "create", "name": "건강", "parent": "개인", "summary": "진료, 약", "extras": "병원, 다음 예약"},
        {"op": "describe", "area": "사람", "extras": "상대"},
    ], "설명 보강")
    ar.decide(pv, "me", req["id"], [0, 1])
    got = {x["name"]: x for x in pv.areas().tree()}
    assert got["건강"]["extras"] == "병원, 다음 예약" and got["사람"]["extras"] == "상대"
    assert got["사람"]["summary"] == "가족·친구와 나눈 대화"  # 안 준 것은 그대로
    with pytest.raises(NoteError):
        ar.new_request(pv, "ai", "", [{"op": "describe", "area": "사람"}], "")


def test_mcp_returns_template_when_rejected(vault_dir, tmp_path):
    server = build(_settings(vault_dir, tmp_path, local_agent="tester", local_grade="draft"))

    async def run():
        async with Client(server) as c:
            bad = _payload(await c.call_tool("create_note", {"type": "memo", "title": "책 목록", "sections": {"내용": "x"}}))
            assert not bad["ok"] and bad["template"]["label"] == "메모"
            r = _payload(await c.call_tool("create_task", {"title": "A사 느림", "form": "issue", "details": "화면이 느리다.",
                                                          "sections": {"지금 상황": "조사 중이다."}}))
            assert r["ok"], r
            assert "## 요청 내용" in _payload(await c.call_tool("read_note", {"note": "A사 느림"}))["body"]
            r = _payload(await c.call_tool("update_task", {"task": "A사 느림", "sections": {"원인": "조사 중"}, "memo": "로그를 봤다."}))
            assert r["ok"], r

    import asyncio

    asyncio.run(run())


def test_rules_are_split_by_work():
    core = guidelines()["rules"]
    assert len(core) < 9000 and "### 날짜 정하기" not in core
    for name, word in (("schedule", "### 날짜 정하기"), ("inbox", "수집함 정리해줘"), ("edit", "review_note"),
                       ("area", "request_area_changes"), ("finish", "프로젝트 끝")):
        assert f"- {name}:" in core  # 언제 읽는지 늘 읽는 규정에 있어야 한다
        assert word in guidelines(name)["rules"], name
    # 일정이 생기는 틀에는 일정 규정이 함께 간다
    for t in ("todo", "issue", "event", "meeting", "task", "일정"):
        assert "### 날짜 정하기" in guidelines(t)["rules"], t
    assert "rules" not in guidelines("howto")
    assert "schedule" in guidelines("없음")["topics"]
