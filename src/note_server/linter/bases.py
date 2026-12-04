"""90-meta의 Bases 뷰 파일. 없으면 린터가 만든다. 있으면 건드리지 않는다(사람이 고쳤을 수 있음).

- 대시보드.base: 승인 대기, 최근 바뀐 노트, 프로젝트, 서버·시스템, 낡은 노트
- 허브 노트.base: 허브 노트에 임베드. 그 허브를 hubs에 가진 노트
- 관련 노트.base: 고객사·프로젝트·개념·서버 노트에 임베드. 그 노트를 링크하는 노트를 종류별로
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
}


def ensure_bases(vault, author: str) -> list[str]:
    made = []
    for name, text in BASES.items():
        rel = f"{META}/{name}"
        if not (vault.root / rel).exists():
            if vault.system_write(rel, text, author, f"lint: Bases 뷰 생성: {rel}", expect=None):
                made.append(rel)
    return made
