"""노트 종류별 규칙: 폴더, 필수 속성, 필수 본문 항목, 이름 규칙.

볼트마다 다른 값(허브 이름, 고객사 이름)은 여기에 두지 않는다. 그런 값은 볼트의 파일이 정한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

# 폴더
INBOX = "00-inbox"
AREAS = "05-areas"
NOTES = "10-notes"
CONCEPTS = "15-concepts"
PROJECTS = "20-projects"
CUSTOMERS = "25-customers"
HUBS = "30-hubs"
LOGS = "40-logs"
SCHEDULE = "50-schedule"
PRIVATE = "80-private"
META = "90-meta"

# 수집함 노트의 확인 대기 상태. 사람이 훑어보고 '정리'를 눌러야 new가 된다
CHECK = "check"
# 외부 AI(MCP)가 찾지도 읽지도 못하는 수집함 상태: 확인 대기, 받아쓰는 중
UNCHECKED = frozenset({CHECK, "waiting"})

# 에이전트가 이 창구로 쓸 수 없는 폴더
READ_ONLY_FOLDERS = {INBOX, META}
# 창구가 본문을 절대 돌려주지 않는 폴더
SEALED_FOLDERS = {PRIVATE}


def tucked(path: str, status: str | None) -> bool:
    """정리가 끝난(done·merged) 수집함 노트와 지난 내용(outdated). 목록에서는 숨기고 검색에서는 맨 뒤에 둔다."""
    return status == "outdated" or status in ("done", "merged") and path.startswith(INBOX + "/")


@dataclass(frozen=True)
class TypeSpec:
    folder: str
    required_props: tuple[str, ...] = ()
    required_sections: tuple[str, ...] = ()
    dated_name: bool = False  # 파일명이 "날짜 + 이름" 인가
    description: str = ""
    link_props: dict[str, str] = field(default_factory=dict)  # 속성 -> 대상이 있어야 하는 폴더


_COMMON_LINKS = {"hubs": HUBS}

TYPES: dict[str, TypeSpec] = {
    "howto": TypeSpec(
        NOTES, ("hubs", "applies_to"), ("사전 조건", "절차", "확인 방법", "되돌리기"),
        description="두 번 이상 쓸 절차. 이름: 대상 + 작업 (예: DB 이관 절차). applies_to는 제품 노트가 있으면 링크로(예: \"[[Oracle]] 19c\")",
        link_props=_COMMON_LINKS,
    ),
    "troubleshooting": TypeSpec(
        NOTES, ("hubs", "applies_to"), ("증상", "환경", "원인", "해결", "재발 방지"),
        description="원인이 뻔하지 않았던 장애와 해결. 이름: 상황 + 증상 (예: 이관 후 한글 깨짐). 증상에는 오류 메시지 원문을 쓴다. applies_to는 제품 노트가 있으면 링크로.",
        link_props=_COMMON_LINKS,
    ),
    "decision": TypeSpec(
        NOTES, ("hubs",), ("배경", "검토한 선택지", "결정", "이유", "영향 범위"),
        description="이유가 있는 결정. 이름: 대상 + 결정 내용 (예: 개발서버 접근 포트 제한)",
        link_props=_COMMON_LINKS,
    ),
    "reference": TypeSpec(
        NOTES, ("hubs", "source"), ("내용",),
        description="참고 자료. 공식 문서에 그대로 있는 내용은 링크만 남긴다.",
        link_props=_COMMON_LINKS,
    ),
    "project": TypeSpec(
        PROJECTS, ("state", "period"), ("범위", "대상 서버"),
        description="프로젝트. 이름: 고객사 + 사업 (예: A사 차세대 시스템 구축). 고객사 일이면 customer, "
        "자사·개인 일이면 customer 없이 area(영역)를 단다. 둘 중 하나는 꼭 있어야 한다.",
        link_props={"customer": CUSTOMERS},
    ),
    "log": TypeSpec(
        LOGS, ("project",), ("한 일", "변경 사항", "다음 할 일"), dated_name=True,
        description="작업 일지. 이름은 서버가 '날짜 + 프로젝트'로 만든다.",
        link_props={"project": PROJECTS},
    ),
    "meeting": TypeSpec(
        LOGS, ("date", "source"), ("참석자", "논의 요약", "결정 사항", "할 일"), dated_name=True,
        description=(
            "회의록. 이름은 서버가 '날짜 + 제목'으로 만든다. 할 일은 한 줄에 하나씩 "
            "'- [ ] 내용 (담당: 이름, 기한: YYYY-MM-DD)'로 쓴다. 담당과 기한이 다 있는 줄은 서버가 "
            "일정 노트(50-schedule)로 만들고 줄 끝에 링크를 단다."
        ),
        link_props={"project": PROJECTS},
    ),
    "task": TypeSpec(
        SCHEDULE, ("state",), (),
        description=(
            "일정·할 일. 약속처럼 때가 정해진 일정은 date(시작)와 end(끝), 기한이 있는 할 일은 due. "
            "둘 다 모르면 비운다(할 일 목록에 '날짜 없음'으로 보인다). 날짜는 YYYY-MM-DD, 시각이 있으면 YYYY-MM-DDTHH:MM. "
            "state는 todo·doing·done·hold. 담당은 owner(본인은 \"나\"). 이름: 고객사 + 대상 + 할 일 명사형 (예: A사 정기 점검). "
            "선택 값: priority(low·normal·high·urgent), category(일의 구분: 회의·작업 등, list_categories의 이름), "
            "area(영역: 개인/업무·소속. project·customer가 있으면 물려받으니 비운다), "
            "related(관련 노트 링크 목록), follows(앞선 일: 이 일이 이어받은 일정), links(웹 주소 목록, 10개까지), internal_due(내부 취합 마감), "
            "condition(마감 조건), done_check(완료 확인 문구), due_basis(user·source·rule·unknown), estimated(추정 기한이면 true). "
            "repeat(반복 규칙. 끝내면 서버가 다음 회차를 만든다). "
            "number(업무 번호)와 completed(완료 시각)는 서버가 넣는다. "
            "자료에서 일정을 뽑는 규칙은 get_guidelines의 일정 항목. "
            "만들기·상태 변경·기간 조회는 create_task·update_task·list_schedule 도구를 쓴다."
        ),
        link_props={"project": PROJECTS, "customer": CUSTOMERS},
    ),
    "entity": TypeSpec(
        CONCEPTS, ("customer", "credentials"), ("역할", "OS·버전", "주요 서비스", "접속 정보 출처"),
        description="서버·시스템 대상 노트. 이름: 고객사 + 역할 (예: A사 운영 WAS 1). "
        "'접속 정보 출처'에는 접속 정보를 받은 날짜·경로·부서를 쓴다(값은 쓰지 않는다). credentials에는 수집함 사본에 있던 비밀 노트 링크(예: [[A사 운영 WAS]])만 쓴다. 서버명·경로·DB 이름은 본문에 써도 된다.",
        link_props={"customer": CUSTOMERS},
    ),
    "customer": TypeSpec(
        CUSTOMERS, (), ("개요", "요청·접근 절차"),
        description="고객사.",
    ),
    "concept": TypeSpec(
        CONCEPTS, (), ("정의", "버전별 주의점"),
        description="개념·제품·도구 노트. 정의는 한 줄로.",
    ),
    "hub": TypeSpec(
        HUBS, (), (),
        description="기술 영역 허브. 사용자가 정한 영역만 만든다. summary에 무엇을 넣고 넣지 않는지 두세 줄로 쓴다. 목록은 서버가 붙이는 Bases 뷰가 보여 준다.",
    ),
    "area": TypeSpec(
        AREAS, (), (),
        description=(
            "영역(개인/업무와 그 아래 소속·주제). 최상위는 '업무'와 '개인' 둘뿐이고, 나머지는 parent(상위 영역 링크)가 꼭 있다. "
            "kind는 org(회사·단체 같은 소속)·topic(주제), state는 active(지금)·past(지난 소속). "
            "영역 나무는 AI가 직접 만들거나 고치지 않고 request_area_changes로 요청한다(사용자가 승인)."
        ),
        link_props={"parent": AREAS},
    ),
    # --- 개인·범용 틀 (정의는 templates/*.yaml) ---
    "memo": TypeSpec(NOTES, ("summary",), ("내용",), description="형식이 없는 메모."),
    "lesson": TypeSpec(LOGS, ("summary", "date"), ("핵심 내용",), description="수업·강의 기록.", link_props={"project": PROJECTS}),
    "talk": TypeSpec(LOGS, ("summary", "date"), ("나눈 이야기",), description="통화나 만나서 나눈 대화 기록.",
                     link_props={"project": PROJECTS, "customer": CUSTOMERS}),
    "interview": TypeSpec(LOGS, ("summary", "date"), ("질문과 답",), description="묻고 답한 기록.",
                          link_props={"project": PROJECTS, "customer": CUSTOMERS}),
    "diary": TypeSpec(LOGS, ("summary", "date"), ("한 일",), description="그날 한 활동 기록.", link_props={"project": PROJECTS}),
    "term": TypeSpec(CONCEPTS, ("summary",), ("뜻",), description="다시 찾아볼 용어의 뜻."),
    "method": TypeSpec(NOTES, ("summary",), ("순서",), description="따라 할 생활 속 순서."),
    "group": TypeSpec(PROJECTS, ("summary",), ("무엇인지",), description="과목·여행처럼 여러 노트가 속하는 묶음."),
    "thing": TypeSpec(CONCEPTS, ("summary",), ("무엇인지",), description="두고두고 볼 물건."),
    "person": TypeSpec(
        CONCEPTS, (), (),
        description="업무 관계자. 이름은 실명. 업무 연락처(전화번호·이메일)를 적을지는 규정의 '민감 정보' 항목을 따른다. 회의록 참석자와 요청자는 이 노트로 잇는다.",
        link_props={"customer": CUSTOMERS},
    ),
}

# 더는 새로 만들지 않는 종류 → 대신 쓸 틀. 이미 있는 노트는 그대로 읽고 고친다.
RETIRED = {"log": "issue"}
# 업무 노트에서만 요구하는 속성. 개인 영역의 노트에는 없어도 된다.
WORK_ONLY_PROPS = {"hubs", "customer"}
# 날짜가 있어야 하는 기록. 비우면 서버가 오늘로 채운다.
DATED_RECORDS = {"lesson", "talk", "interview", "diary"}

# 모든 노트는 영역(area)을 가리킬 수 있다(영역 노트 자신은 parent).
for _n, _s in list(TYPES.items()):
    if _n != "area":
        TYPES[_n] = replace(_s, link_props={**_s.link_props, "area": AREAS})

STATUS_VALUES = ("draft", "verified", "outdated")
PROJECT_STATES = ("active", "done", "hold")
TASK_STATES = ("todo", "doing", "done", "hold")
AREA_ROOTS = ("업무", "개인")  # 최상위 영역. 지우거나 옮길 수 없다
AREA_KINDS = ("org", "topic")  # 소속(회사·단체)·주제
AREA_STATES = ("active", "past")
# 날짜 값을 담는 속성 (task). internal_due는 내부 취합 마감
DATE_PROPS = ("date", "end", "due", "internal_due")
TASK_PRIORITIES = ("low", "normal", "high", "urgent")  # 낮음·일반·중요·매우 중요
PRIORITY_KO = {"low": "낮음", "normal": "일반", "high": "중요", "urgent": "매우 중요"}
DUE_BASES = ("user", "source", "rule", "unknown")  # 사용자 지정·원문 명시·반복 규칙·출처 미확인
DUE_BASIS_KO = {"user": "사용자 지정", "source": "원문 명시", "rule": "반복 규칙", "unknown": "출처 미확인"}
# 일정의 글 값 (링크로 만들지 않는다)
TASK_TEXT_PROPS = {"priority": 0, "category": 30, "condition": 500, "done_check": 500, "due_basis": 0}
MAX_TASK_LINKS = 10

# 서버만 쓰는 속성
SERVER_PROPS = {"type", "status", "created", "updated", "author", "completed", "number", "created_by", "updated_by",
                "repeat_day", "repeat_next"}  # 반복 일정: 규칙이 정한 날, 만들어 둔 다음 회차의 번호
# 에이전트가 쓸 수 있는 속성 (종류와 무관)
AGENT_PROPS = {
    "summary", "aliases", "tags", "hubs", "applies_to", "related", "source",
    "follows",  # 일정: 앞선 일(이 일이 이어받은 일정)
    "project", "customer", "area", "parent", "kind", "state", "period", "date", "end", "due", "owner", "remind", "credentials", "replaced_by",
    "people",  # 함께한 사람(이름이나 사람 노트 링크)
    "extras",  # 영역 노트: 그 영역의 노트에 함께 정리할 항목
    "form",  # 종류 위에 얹는 틀(요청·장애)
    # 일정(task)
    "priority", "category", "links", "internal_due", "condition", "done_check", "due_basis", "estimated", "repeat",
}
ALL_PROPS = SERVER_PROPS | AGENT_PROPS
# 날짜·작성자·상태는 링크로 만들지 않는다
NO_LINK_PROPS = {"kind", "form", "extras", "summary", "date", "end", "due", "remind", "period", "state", "credentials", "tags", "aliases",
                 "priority", "category", "links", "internal_due", "condition", "done_check", "due_basis", "estimated",
                 "completed", "number", "created_by", "updated_by", "repeat", "repeat_day", "repeat_next"}


# 서버가 노트 맨 앞에 넣는 Bases 뷰 (90-meta/*.base). 목록은 손으로 쓰지 않는다.
EMBEDS = {
    "hub": "![[허브 노트.base]]",
    "customer": "![[관련 노트.base]]",
    "project": "![[관련 노트.base]]",
    "concept": "![[관련 노트.base]]",
    "entity": "![[관련 노트.base]]",
}
