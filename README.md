# note-server

마크다운 볼트에 AI 에이전트가 노트를 쓰고 읽게 하는 서버입니다. 에이전트는 이 서버의 MCP 도구로만 볼트에 접근하고, 서버가 파일명·폴더·필수 항목·중복·민감 정보 검사를 강제합니다.

## 1단계 범위

| 도구 | 등급 | 하는 일 |
| --- | --- | --- |
| `get_guidelines` | read | 작성 규정, 종류별 필수 속성·섹션 |
| `search` | read | 키워드 검색 (속성 필터, 한국어 두 글자 단어 포함) |
| `read_note` | read | 경로·제목·별칭으로 읽기, 버전 해시와 백링크 |
| `create_note` | draft | 새 노트를 draft로 생성. 폴더·날짜·작성자는 서버가 정함 |
| `append_section` | draft | 섹션 끝에 덧붙이기 |
| `set_properties` | draft | 속성 변경, outdated 표시 |

쓰기는 모두 같은 잠금 안에서 검사 → 원자적 저장 → git 커밋(작성자 = 에이전트) → 색인 갱신 순으로 처리합니다. `80-private`는 이름만 알고 본문은 돌려주지 않으며, 컨테이너에 마운트하지 않는 것이 전제입니다.

## 실행

```sh
uv sync
cp .env.example .env && cp agents.example.yaml agents.yaml   # 값 채우기
uv run note-server serve        # HTTP, /mcp
NOTE_AUTH=none NOTE_LOCAL_GRADE=read uv run note-server stdio   # 로컬 에이전트용
uv run note-server reindex
uv run pytest
```

리버스 프록시는 `/mcp`와 `/.well-known/oauth-protected-resource`를 이 서버로 보내고, 이 두 경로에는 프록시의 로그인(사전 인증)을 걸지 않습니다.

## 이미지

main에 머지될 때마다 GitHub Actions가 테스트 후 `ghcr.io/cuuura/note-server`에 `latest`와 커밋 태그로 올립니다. 비공개 패키지라 홈서버에서 받으려면 `read:packages` 권한의 토큰으로 `docker login ghcr.io` 해야 합니다.

## 저장소 규칙

실제 고객사 이름, 도메인, 토큰, 내부 주소는 저장소에 넣지 않습니다. 예시와 테스트는 "A사" 같은 가명만 씁니다.
