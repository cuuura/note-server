"""상황 모으기(get_context): 일 하나·고객사·오늘, 도구 표시."""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from mcp.client import Client

from note_server.core import situation
from note_server.core.errors import NoteError
from note_server.core.vault import Agent
from note_server.gateway.mcp_app import build

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS
from .test_gateway import _payload, _settings
from .test_inbox_merge import _put
from .test_query import _put as _file
from .test_semantic import Fake

AI = Agent("me-ai", "draft", via="Claude")
ME = Agent("me", "full")


def _at(vault, day):
    vault._now = lambda: datetime.fromisoformat(f"{day}T10:00").replace(tzinfo=ZoneInfo("Asia/Seoul"))


def _task(vault, title, *, form=None, body="내용이다.", customer="A사", **props):
    p = {"state": "todo", "owner": "나", **({"customer": f"[[{customer}]]"} if customer else {"area": "[[개인]]"}), **props}
    return vault.create(AI, type=form or "task", title=title, properties=p,
                        sections={"요청 내용" if form else "내용": body}, strict=True)


def _titles(out, key):
    return [x["title"] for x in out.get(key, [])]


@pytest.fixture
def busy(vault):
    vault.ensure_areas()
    _at(vault, "2026-12-01")
    vault.create(ME, type="howto", title="A사 인증 설정 절차", properties={**HOWTO_PROPS, "customer": "[[A사]]"}, sections=HOWTO_SECTIONS)
    old = vault.create(ME, type="howto", title="A사 옛 인증 절차", properties={**HOWTO_PROPS, "customer": "[[A사]]"}, sections=HOWTO_SECTIONS)
    vault.set_properties(ME, path=old["path"], base_hash=old["version"], properties={"status": "outdated", "replaced_by": "[[A사 인증 설정 절차]]"})
    _task(vault, "A사 점검 결과 받기", owner="김철수", due="2026-12-10")
    _task(vault, "치과 예약", customer=None, date="2026-12-26T15:00")
    _task(vault, "A사 계정 정리")
    _task(vault, "A사 보류한 일", state="hold", due="2026-12-05")
    _at(vault, "2026-12-26")
    a = _task(vault, "A사 로그인 후 빈 화면", form="issue", due="2026-12-29", related=["[[A사 인증 설정 절차]]"])
    vault.update_task(AI, task=a["path"], memo="권한이 두 개인 계정에서만 난다.")
    vault.update_task(AI, task=a["path"], due="2026-12-30")
    b = _task(vault, "A사 인증서 교체", related=["[[A사 로그인 후 빈 화면]]"])
    vault.update_task(AI, task=b["path"], state="done")
    return vault


def test_one_piece_of_work(busy):
    n = busy.index.get_meta(busy.locate("A사 로그인 후 빈 화면"))["number"]
    out = situation.gather(busy, f"#{n}")
    assert out["kind"] == "note" and "권한이 두 개인" in out["note"]["body"] and out["note"]["version"]
    # 내가 이은 것과 저쪽에서 이은 것이 함께, 폐기된 노트는 없다
    assert set(_titles(out, "linked")) == {"A사 인증 설정 절차", "A사 인증서 교체"}
    assert set(_titles(out, "same_open_tasks")) | set(_titles(out, "similar")) >= {"A사 점검 결과 받기", "A사 계정 정리"}
    every = [t for k in ("linked", "similar", "same_open_tasks", "same_knowledge") for t in _titles(out, k)]
    assert "A사 옛 인증 절차" not in every and len(every) == len(set(every))


def test_customer_by_part_of_the_name(busy):
    out = situation.gather(busy, "A사")
    assert out["kind"] == "customer" and out["about"]["body"]
    assert _titles(out, "projects") == ["A사 차세대 시스템 구축"]
    assert _titles(out, "open_tasks") == ["A사 보류한 일", "A사 점검 결과 받기", "A사 로그인 후 빈 화면", "A사 계정 정리"]
    # 마지막 경과는 기한 변경 문장이 아니라 무엇을 알았는지
    assert out["open_tasks"][2]["last_progress"] == "12월 26일: 권한이 두 개인 계정에서만 난다."
    assert _titles(out, "recently_done") == ["A사 인증서 교체"]
    assert _titles(out, "knowledge") == ["A사 인증 설정 절차"]
    assert situation.gather(busy, "차세대")["kind"] == "project"
    with pytest.raises(NoteError) as e:
        situation.gather(busy, "없는회사")
    assert e.value.code == "not_found"


def test_today_covers_personal_and_work(busy):
    out = situation.gather(busy, "")
    assert out["today"] == "2026-12-26" and out["weekday"] == "토"
    assert _titles(out, "overdue") == ["A사 점검 결과 받기"] and out["overdue"][0]["waiting"] is True
    assert _titles(out, "today_tasks") == ["치과 예약"]
    assert _titles(out, "upcoming") == ["A사 로그인 후 빈 화면"]
    assert _titles(out, "stale") == ["A사 계정 정리"] and out["stale"][0]["days_unchanged"] == 25
    assert out["waiting_for_user"]["tasks_on_hold"] == 1 and "unsure" not in out["waiting_for_user"]


def test_long_lists_say_how_much_was_cut(busy):
    for i in range(12):
        _task(busy, f"A사 이번 주 일 {i:02}", due="2026-12-28")
    out = situation.gather(busy)
    assert len(out["upcoming"]) == 10 and out["more"]["upcoming"] == 3


def test_unchecked_inbox_and_secrets_stay_closed(busy):
    rel = _put(busy, "확인 전 메모")
    _, full = busy._resolve(rel)
    full.write_text(full.read_text(encoding="utf-8").replace("status: new", "status: check"), encoding="utf-8")
    with pytest.raises(NoteError):
        situation.gather(busy, "확인 전 메모")
    assert situation.gather(busy)["waiting_for_user"]["inbox_to_check"] == 1
    out = situation.gather(busy, "A사 운영 WAS 1 접속")
    assert out["note"]["sealed"] is True and "10.1.2.3" not in str(out)


def test_work_task_turns_into_an_issue_and_a_line_can_be_removed(busy):
    r = busy.update_task(AI, task="A사 계정 정리", memo="쓰지 않는 계정이 세 개였다.", extra={"form": "issue"})
    n = busy.read(r["path"])
    assert "- 12월 26일: 쓰지 않는 계정이 세 개였다. (작성: Claude)" in n["body"]
    busy.update_task(AI, task=r["path"], sections={"경과": None})
    assert "쓰지 않는 계정이 세 개였다" not in busy.read(r["path"])["body"]


def test_tools_say_whether_they_only_read(vault_dir, tmp_path):
    server = build(_settings(vault_dir, tmp_path, local_agent="tester", local_grade="full"))

    async def run():
        async with Client(server) as c:
            tools = {t.name: t.annotations for t in (await c.list_tools()).tools}
            assert {n for n, a in tools.items() if a.read_only_hint} == {
                "get_guidelines", "get_context", "search", "read_note", "list_schedule", "list_trash", "list_areas",
                "list_area_requests", "list_categories", "note_history"}
            assert tools["delete_note"].destructive_hint is True and tools["create_task"].destructive_hint is False
            out = _payload(await c.call_tool("get_context", {"about": "A사"}))
            assert list(out)[0] == "content_notice" and "update_task" in out["record_notice"]
            assert "검증하지 않은" not in out["content_notice"]
            assert _payload(await c.call_tool("get_context", {}))["kind"] == "day"

    asyncio.run(run())


# --- 뜻이 비슷한 노트(core.semantic) ---
@pytest.fixture
def alike(vault):
    vault.ensure_areas()
    _at(vault, "2026-12-26")
    _task(vault, "A사 하수구 막힘")
    _file(vault, "10-notes", "배관 청소 요령", "뚫는 차례를 적는다.", type="howto", number=901)
    _file(vault, "10-notes", "옛 배관 청소 요령", "뚫는 차례를 적는다.", type="howto", status="outdated", number=902)
    _file(vault, "80-private", "배관 업체 계좌", "배관", type="secret")
    vault.index.sync()
    vault.meaning.embed = Fake()
    vault.meaning.refresh()
    return vault


def test_similar_by_meaning(alike):
    calls = alike.meaning.embed.calls
    [hit] = situation.gather(alike, "A사 하수구 막힘")["similar"]
    assert hit["title"] == "배관 청소 요령" and hit["passage"]
    out = situation.gather(alike, "A사")
    [case] = out["similar_cases"]
    assert case["title"] == "배관 청소 요령" and case["for"] == [out["open_tasks"][0]["number"]]
    assert alike.meaning.embed.calls == calls  # 계산해 둔 값만 쓴다


def test_cut_pair_is_not_similar(alike):
    n = alike.index.get_meta(alike.locate("A사 하수구 막힘"))["number"]
    alike.links.load = lambda: {"cuts": [{"a": n, "b": 901}]}
    assert "similar" not in situation.gather(alike, f"#{n}") and "similar_cases" not in situation.gather(alike, "A사")


def test_unknown_name_gives_candidates(alike):
    with pytest.raises(NoteError) as e:
        situation.gather(alike, "배관이 샌다는 전화")
    assert e.value.code == "not_found"
    assert {c["title"] for c in e.value.details["candidates"]} == {"A사 하수구 막힘", "배관 청소 요령"}


def test_works_without_model(vault):
    vault.ensure_areas()
    _task(vault, "A사 하수구 막힘")
    assert situation.gather(vault, "A사")["open_tasks"] and situation.gather(vault, "A사 하수구 막힘")["ok"]


def test_same_name_alone_is_not_similar(alike):
    """본문 한 대목만 닮고 제목·요약은 다른 노트는 비슷한 노트가 아니다."""
    _file(alike, "10-notes", "배포 차례", "빌드한다.\n\n## 참고\n\n하수구 공사 때문에 잠시 멈춘 적이 있어서 여기에 함께 적어 둔다.", type="howto", number=903)
    alike.index.sync()
    alike.meaning.refresh()
    assert [x["title"] for x in situation.gather(alike, "A사 하수구 막힘")["similar"]] == ["배관 청소 요령"]


def test_internal_deadline_counts(vault):
    vault.ensure_areas()
    _at(vault, "2026-12-29")
    a, b = _task(vault, "실적 취합", internal_due="2026-12-29"), _task(vault, "보고서 제출", due="2027-02-10", internal_due="2026-12-29")
    day = situation.gather(vault)
    assert {t["title"] for t in day["today_tasks"]} == {"실적 취합", "보고서 제출"} and "undated" not in day
    assert all(str(t["internal_due"]) == "2026-12-29" for t in day["today_tasks"])
    got = vault.schedule(range="today")
    assert {i["path"] for i in got["items"]} == {a["path"], b["path"]} and "undated" not in got
    _at(vault, "2026-12-30")
    assert [i["title"] for i in vault.schedule(range="overdue")["items"]] == ["실적 취합"]
    r = vault.postpone_task(AI, task=a["path"], days=1)
    assert str(r["properties"]["internal_due"]) == "2026-12-31"
