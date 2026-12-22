"""연결 규칙 알림: 저장은 되고, 빠진 연결만 알려 준다."""

import pytest

from note_server.core.errors import Problems
from note_server.core.note import Note

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS

TS = {"증상": "번호가 다름", "환경": "개발", "원인": "확인 필요", "해결": "확인 필요", "재발 방지": "확인 필요"}
CONCEPT = {"정의": "DBMS", "버전별 주의점": "확인 필요"}


def _codes(r):
    return {h["code"]: h for h in r.get("link_hints", [])}


def _ts(vault, agent, title, **props):
    return vault.create(agent, type="troubleshooting", title=title,
                        properties={"hubs": ["[[데이터베이스]]"], "applies_to": ["로그인"], **props}, sections=TS)


def test_no_related_suggests_similar_note(vault, full):
    a = _ts(vault, full, "복수 계정 비밀번호 초기화 실패")
    for t in ("인덱스 재구성 지연", "차트 항목 누락", "배포본 기동 중단", "보고서 출력 깨짐", "메일 발송 중복"):
        _ts(vault, full, t)
    r = _ts(vault, full, "복수 계정 비밀번호 찾기 누락")
    h = _codes(r)["no_related"]
    assert r["ok"] and [c["title"] for c in h["candidates"]] == [a["title"]]
    r2 = vault.set_properties(full, path=r["path"], base_hash=r["version"], properties={"related": [f"[[{a['title']}]]"]})
    assert "no_related" not in _codes(r2)
    r3 = vault.append_section(full, path=a["path"], base_hash=a["version"], section="비고", content="메모")
    assert "no_related" not in _codes(r3)  # 저쪽에서 이미 이었다


def test_source_and_class_links_do_not_count(vault, full):
    a = _ts(vault, full, "복수 계정 비밀번호 초기화 실패")
    r = _ts(vault, full, "적재 지연", project="[[A사 차세대 시스템 구축]]", source=f"[[{a['title']}]]")
    assert "no_related" in _codes(r)


def test_product_link(vault, full):
    vault.create(full, type="concept", title="Oracle", properties={"aliases": ["오라클"]}, sections=CONCEPT)
    r = vault.create(full, type="howto", title="덤프 적재", sections=HOWTO_SECTIONS,
                     properties={**HOWTO_PROPS, "applies_to": ["오라클 19c"]})
    assert _codes(r)["product_link"]["candidates"][0]["title"] == "Oracle"
    r = vault.set_properties(full, path=r["path"], base_hash=r["version"], properties={"applies_to": ["[[Oracle]] 19c"]})
    assert "product_link" not in _codes(r)


def test_person_link_and_code_ignored(vault, full):
    vault.create(full, type="person", title="홍길동", sections={"역할": "담당"})
    r = _ts(vault, full, "접속 지연")
    assert "person_link" not in _codes(r)
    r = vault.append_section(full, path=r["path"], base_hash=r["version"], section="비고", content="```\n홍길동\n```")
    assert "person_link" not in _codes(r)
    r = vault.append_section(full, path=r["path"], base_hash=r["version"], section="요청", content="홍길동은 확인했다")
    assert _codes(r)["person_link"]["candidates"][0]["title"] == "홍길동"
    r = vault.append_section(full, path=r["path"], base_hash=r["version"], section="요청", content="[[홍길동]]")
    assert "person_link" not in _codes(r)


def test_many_related_and_sealed_never_suggested(vault, full):
    names = [_ts(vault, full, f"사례 {w} 지연")["title"] for w in ("가나", "다라", "마바", "사아")]
    r = _ts(vault, full, "A사 운영 WAS 접속 지연", related=[f"[[{n}]]" for n in names])
    assert "many_related" in _codes(r)
    r = _ts(vault, full, "A사 운영 WAS 접속 실패")
    assert all("80-private" not in str(h) and "A사 운영 WAS 1 접속" not in str(h) for h in r["link_hints"])


def test_proposal_and_hub(vault, full, drafter):
    rel = "30-hubs/데이터베이스.md"
    n = vault.read(rel)
    assert vault.create(full, type="concept", title="Tibero", sections=CONCEPT).get("link_hints") is None
    r = vault.propose_edit(drafter, note=rel, base_hash=n["version"], reason="메모 추가", sections={"메모": "y"})
    assert "hub_summary" in _codes(r)
    r = vault.propose_edit(drafter, note=rel, base_hash=n["version"], reason="설명", properties={"summary": "DB 운영"})
    assert "link_hints" not in r and Note.parse(vault.proposals.get(r["proposal"]).text).properties["summary"] == "DB 운영"


def test_dated_note_title_can_be_linked_in_body(vault, full):
    r = _ts(vault, full, "접속 지연")
    r = vault.append_section(full, path=r["path"], base_hash=r["version"], section="관련 노트",
                             content="- [[2026-12-10 인증 협의]]: 이 연동을 정한 회의")
    with pytest.raises(Problems):
        vault.append_section(full, path=r["path"], base_hash=r["version"], section="비고", content="[[2026-12-10]]")
