"""90-meta의 Bases 뷰 파일. 없으면 린터가 만든다. 있으면 건드리지 않는다(사람이 고쳤을 수 있음).

- 대시보드.base: 승인 대기, 최근 바뀐 노트, 프로젝트, 서버·시스템, 낡은 노트
- 허브 노트.base: 허브 노트에 임베드. 그 허브를 hubs에 가진 노트
- 관련 노트.base: 고객사·프로젝트·개념·서버 노트에 임베드. 그 노트를 링크하는 노트를 종류별로
- 일정.base: 일정(task) 노트의 오늘·이번 주·기한 지남·칸반·달력·전체 보기.
  달력 보기(type: calendar)는 Calendar Bases 플러그인이 있는 기기에서만 보이고, 나머지는 기본 기능이다.
  date·end·due 속성 유형이 날짜여야 날짜 비교와 달력이 된다.
- 수집함.base: 아직 정리 안 된 수집함 노트(기본 보기)와 정리된 노트. 정리된(done) 노트는 첫 보기에서 숨는다.
"""

from __future__ import annotations

from ..core.schema import META

BASES = {
    "대시보드.base": """filters:
  and:
    - '!file.inFolder("90-meta")'
    - '!file.inFolder("00-inbox")'
views:
  - type: table
    name: 승인 대기
    filters:
      and:
        - 'status == "draft"'
        - 'type != "task"'
    order:
      - file.name
      - type
      - author
      - updated
    sort:
      - property: updated
        direction: DESC
  - type: table
    name: 최근 바뀐 노트
    order:
      - file.name
      - type
      - status
      - updated
    sort:
      - property: file.mtime
        direction: DESC
    limit: 50
  - type: table
    name: 프로젝트
    filters:
      and:
        - 'type == "project"'
    order:
      - file.name
      - customer
      - state
      - period
    groupBy:
      property: state
      direction: ASC
  - type: table
    name: 서버·시스템
    filters:
      and:
        - 'type == "entity"'
    order:
      - file.name
      - customer
      - credentials
    groupBy:
      property: customer
      direction: ASC
  - type: table
    name: 낡은 노트
    filters:
      and:
        - 'status == "outdated"'
    order:
      - file.name
      - replaced_by
      - updated
""",
    "허브 노트.base": """filters:
  and:
    - hubs.contains(this)
views:
  - type: table
    name: 이 허브의 노트
    order:
      - file.name
      - type
      - status
      - updated
    groupBy:
      property: type
      direction: ASC
""",
    "관련 노트.base": """filters:
  and:
    - file.hasLink(this.file)
    - '!file.inFolder("90-meta")'
views:
  - type: table
    name: 관련 노트
    order:
      - file.name
      - type
      - status
      - updated
    groupBy:
      property: type
      direction: ASC
""",
    "일정.base": """filters:
  and:
    - 'type == "task"'
    - '!file.inFolder("90-meta")'
formulas:
  일자: if(note.date, note.date, note.due)
  주차: formula.일자.format("GGGG-WW")
properties:
  formula.일자:
    displayName: 일자
  state:
    displayName: 상태
  owner:
    displayName: 담당
  number:
    displayName: 번호
  category:
    displayName: 구분
  priority:
    displayName: 중요도
views:
  - type: table
    name: 오늘
    filters:
      and:
        - 'state != "done"'
        - or:
            - formula.일자.date() == today()
            - note.due == today()
            - note.date.date() <= today() && note.end.date() >= today()
    order:
      - file.name
      - state
      - formula.일자
      - due
      - owner
      - customer
    sort:
      - property: formula.일자
        direction: ASC
  - type: table
    name: 이번 주
    filters:
      and:
        - 'state != "done"'
        - formula.주차 == today().format("GGGG-WW")
    order:
      - file.name
      - state
      - formula.일자
      - due
      - owner
      - customer
    sort:
      - property: formula.일자
        direction: ASC
  - type: table
    name: 기한 지남
    filters:
      and:
        - 'state != "done"'
        - note.due < today()
    order:
      - file.name
      - state
      - due
      - owner
      - customer
      - project
    sort:
      - property: due
        direction: ASC
  - type: kanban
    name: 칸반
    filters:
      or:
        - 'state != "done"'
        - formula.일자 >= today() - "14d"
    order:
      - file.name
      - formula.일자
      - owner
      - customer
    groupBy:
      property: state
      direction: ASC
  - type: calendar
    name: 달력
    startDate: formula.일자
    endDate: note.end
    weekStartDay: monday
    order:
      - file.name
      - state
  - type: table
    name: 전체
    order:
      - number
      - file.name
      - state
      - category
      - priority
      - formula.일자
      - end
      - due
      - owner
      - customer
      - project
    sort:
      - property: formula.일자
        direction: DESC
    groupBy:
      property: state
      direction: ASC
""",
    "수집함.base": """filters:
  and:
    - 'file.inFolder("00-inbox")'
views:
  - type: table
    name: 정리 대기
    filters:
      and:
        - 'status != "done"'
        - 'status != "merged"'
    order:
      - file.name
      - source
      - author
      - file.ctime
    sort:
      - property: file.ctime
        direction: DESC
  - type: table
    name: 정리됨
    filters:
      and:
        - 'status == "done" || status == "merged"'
    order:
      - file.name
      - notes
      - file.mtime
    sort:
      - property: file.mtime
        direction: DESC
""",
}


def ensure_bases(vault, author: str) -> list[str]:
    made = []
    for name, text in BASES.items():
        rel = f"{META}/{name}"
        if not (vault.root / rel).exists():
            if vault.system_write(rel, text, author, f"lint: Bases 뷰 생성: {rel}", expect=None):
                made.append(rel)
    return made
