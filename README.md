# note-server

화면 이름은 **NeuroNote** 입니다(한국어 화면에서도 영문 이름, 한글 이름은 뉴로노트). 아이콘·로고 원본(SVG)은 `docs/brand/`에 있습니다.

마크다운 볼트에 AI 에이전트가 노트를 쓰고 읽게 하는 서버입니다. 에이전트는 이 서버의 MCP 도구로만 볼트에 접근하고, 서버가 파일명·폴더·필수 항목·중복·민감 정보 검사를 강제합니다.

## 1단계 범위

| 도구 | 등급 | 하는 일 |
| --- | --- | --- |
| `get_guidelines` | read | 작성 규정, 종류별 필수 속성·섹션, 지금 있는 허브·고객사·프로젝트 이름. 안 읽고 create_note를 부르면 결과에 notice가 붙는다 |
| `search` | read | 키워드 검색 (속성 필터, 한국어 두 글자 단어 포함) |
| `read_note` | read | 경로·제목·별칭으로 읽기, 버전 해시와 백링크 |
| `create_note` | draft | 새 노트를 draft로 생성. 폴더·날짜·작성자는 서버가 정함 |
| `append_section` | draft | 섹션 끝에 덧붙이기 |
| `set_properties` | draft | 속성 변경, outdated 표시 |
| `propose_edit` | draft | 검증된(verified) 노트 수정 제안. 노트는 그대로 두고, 사람이 `/review`에서 바뀐 부분을 보고 반영·반려한다. 제안은 볼트의 `.note-server/proposals/`(git·WebDAV 밖) |
| `delete_note` | draft | 노트·일정을 휴지통으로 옮김(30일 보관). 일정과 검증 전 노트만, 검증된 노트는 웹에서 사람이 지운다 |
| `list_trash` | read | 휴지통 목록(trash_id, 원래 경로·번호, 지운 사람·이유) |
| `restore_note` | draft | 휴지통의 노트를 원래 경로·번호로 되돌림 |

### 일정

| 도구 | 등급 | 하는 일 |
| --- | --- | --- |
| `create_task` | draft | 일정·할 일을 `50-schedule`에 만든다 |
| `update_task` | draft | 상태(todo·doing·done·hold)·날짜·담당 변경, '진행 기록'에 남김 |
| `list_schedule` | read | 기간(오늘·이번 주·다음 주·이번 달·기한 지남, 또는 시작~끝)으로 조회 |

- 일정 노트(`type: task`) 속성: `date`(시작), `end`(끝), `due`(기한), `state`, `owner`(담당), `project`, `customer`, `source`. `date`와 `due` 중 하나는 꼭 있다. 날짜는 `YYYY-MM-DD`, 시각이 있으면 `YYYY-MM-DDTHH:MM`.
- 같은 이름의 일정이 또 생기면(정기 점검 등) 서버가 이름 뒤에 ` (날짜)`를 붙인다.
- 일정은 진행 상황이라 승인 대기 목록에 넣지 않고, `update_task`는 작성자·verified 여부와 상관없이 draft 등급이면 바꿀 수 있다.
- **웹에서 본문 고치기**: 노트 보기의 '편집'(Ctrl+E) → WYSIWYG 편집기(Toast UI Editor, `static/`에 번들로 넣어 바깥 CDN 없이 동작, 사용 통계 끔) → 저장(Ctrl+S). 본문만 고치고 속성은 그대로 두며 `updated`만 새로 적는다. 사람 화면 전용이라 검증된 노트도 바로 고친다(git에 `웹 편집` 커밋). `[[링크]]`·`![[끼워 넣기]]`·`==강조==`·`%%주석%%`·`<IP-1>` 같은 가린 자리는 편집기 안에서 한 덩어리로 두고 그대로 저장한다. 편집기가 노트를 불러오며 바꿔 쓴 표기(글머리 `*`, 표 구분선, 역슬래시)는 서버가 '불러온 직후 → 저장할 글'의 차이만 원래 본문에 얹어(`merge.apply_edit`) 손대지 않은 줄에 남지 않는다. 편집을 연 뒤 노트가 바뀌었으면 저장을 거부하고, 원래 없던 형식 문제(필수 섹션 삭제 등)가 생기면 막는다. 수집함·90-meta는 고칠 수 없고, 비밀 노트는 비밀 작업실(`/collect/secret`)에서 고친다.
- **지우기·휴지통**: 노트 보기·일정 편집 화면의 '삭제' → 확인 화면 → 볼트의 `.note-server/trash/<id>/`(git·WebDAV·색인 밖)로 옮긴다. git에는 삭제 커밋이 남는다. `/notes/trash`(설정 → 휴지통)에서 되돌리면 원래 경로·번호 그대로 돌아오고, 30일 지난 항목은 자동으로 비운다. 기기(Remotely Save 받기 전용)의 사본은 지워지지 않을 수 있다.
- 회의록 `## 할 일`의 `- [ ] 내용 (담당: 이름, 기한: YYYY-MM-DD)` 줄은 회의록을 만들거나 그 섹션에 덧붙일 때 서버가 일정 노트로 만들고, 줄 끝에 `→ [[일정 이름]]`을 단다. 기한은 `12/15`, `12월 15일`, `12/15까지`, 담당은 `@이름`도 알아본다. 일정을 done으로 바꾸면 회의록의 체크박스도 맞춘다.
- 린터가 `90-meta/일정.base`를 만든다: 오늘, 이번 주, 기한 지남, 칸반(state별), 달력, 전체. 달력 보기는 [Calendar Bases](https://github.com/edrickleong/obsidian-calendar-bases) 플러그인이 있는 기기에서만 보인다.
- **알림**(`note-reminder`, `note-server remind --every 60`): 웹 푸시로 알림을 보내고 알림함(`/alerts`)에 남긴다. 휴대폰은 웹 화면을 홈 화면에 추가(설치)한 뒤 '알림 → 이 기기에서 알림 받기'로 등록한다(아이폰은 iOS 16.4 이상, 홈 화면 웹앱에서만). PC 브라우저도 같다. 매일 `NOTE_REMIND_DAILY`(08:30)에 오늘 일정·오늘 기한·기한 지남 요약(기한 지남은 done·hold가 될 때까지 매일), 시각이 있는 일정은 시작 `NOTE_REMIND_START_BEFORE`(30m) 전, 기한은 기한 당일 `NOTE_REMIND_DUE_AT`(18:00)보다 `NOTE_REMIND_DUE_BEFORE`(1d) 전. 일정의 `remind` 속성(`30m`, `2h`, `1d`, 쉼표로 여럿, `none`)이 기본 간격을 바꾼다. 보낸 기록은 `/data/reminders.json`(볼트 밖)에 남겨 다시 보내지 않고, 꺼져 있던 사이의 알림은 기준 시각 전까지만 늦게 보낸다. 기기 구독·알림함·미룬 알림·조용한 시간 설정은 `NOTE_PUSH_DB`(SQLite) 한 파일에 있고 창구와 같이 쓴다. 서버 키(VAPID)는 처음 쓸 때 그 파일에 만든다. 내용은 RFC 8291로 암호화해 푸시 서버(구글·애플)는 암호문만 본다. 알림함에서 완료·1시간 뒤·내일 아침(09:00)·확인, 안드로이드는 알림의 버튼(완료·1시간 뒤)으로도 한다(버튼은 알림마다 넣은 7일짜리 서명으로 동작). 조용한 시간(기본 꺼짐)에는 알림함에만 쌓고 끝나면 묶어 한 번 보낸다. 에이전트는 `update_task(snooze='1h'|'tomorrow')`로 알림만 미룬다. 시험: `note-server remind test [공간]`.
- **일정 페이지**(`/schedule`): 승인 화면과 같은 검토자 로그인. 기한 지남·오늘·이번 주·다음 주 일정과 완료·진행 중·하루/일주일 미루기 버튼. 지난 기한을 미루면 오늘부터 센다. 바꾼 내용은 '진행 기록'에 남고 커밋 작성자는 로그인한 사람이다. 로그인 쿠키는 경로 `/`, SameSite=Lax(알림 링크로 열 때도 로그인이 유지되게)이고 POST는 CSRF 토큰으로 막는다.
- **일정 값**: 시작·끝·기한·상태·담당·고객사·프로젝트·알림에 더해 `priority`(low·normal·high·urgent), `category`(업무 구분), `related`(관련 노트), `links`(웹 주소, 10개), `internal_due`(내부 취합 마감), `condition`(마감 조건), `done_check`(완료 확인 문구), `due_basis`(user·source·rule·unknown), `estimated`(추정 기한). `number`(업무 번호, 재사용 안 함)와 `completed`(완료 시각)는 서버가 넣는다.
- **일정 추가·편집**(`/schedule/edit`): 웹에서 새 일정과 모든 값을 고친다. 그사이 에이전트가 바꿨으면 저장을 거부한다(버전 확인). 위 필터로 구분·제목 검색.
- **일정 설정**(`/schedule/settings`): 회원(공간)마다 거주 국가와 업무 구분(이름·색, 30개). 국가의 공휴일·대체공휴일·선거일(`holidays` 라이브러리)이 달력에 보이고 `list_schedule` 결과의 `holidays`로 에이전트도 본다. 구분 이름을 바꾸면 그 구분을 쓰던 일정도 바뀌고, 끝나지 않은 일정이 쓰는 구분은 뺄 수 없다. 설정은 볼트의 `.note-server/schedule.json`. MCP: `list_categories`, `set_categories`.
- 기기는 받아 오기만 하므로(읽기 전용 WebDAV) 기기에서 체크하거나 달력에서 끌어 옮긴 것은 서버에 반영되지 않는다. 변경은 에이전트에게 말해서 한다.

쓰기는 모두 같은 잠금 안에서 검사 → 원자적 저장 → git 커밋(작성자 = 에이전트) → 색인 갱신 순으로 처리합니다. `80-private`는 이름만 알고 본문은 돌려주지 않습니다. 비밀 노트 폴더는 볼트 밖이라 MCP 도구·색인·검색에는 들어오지 않고, 창구 컨테이너에는 웹 보기(`/notes/secret`)용으로만 읽기 전용 마운트합니다.

## 린터

`note-server lint --every 600`으로 10분마다 돕니다. 창구와 같은 파일 잠금을 쓰고, 커밋 작성자는 `linter`입니다.

- **형식 정리**: 마지막 수정 후 `NOTE_LINT_QUIET_MINUTES`(기본 10분)가 지난 노트만, 바뀌는 게 있을 때만 씁니다. 속성 순서, 목록 형식, 줄 끝 공백, 빈 줄.
- **자동 링크**: 15-concepts 노트의 제목·별칭이 본문에 처음 나올 때 링크합니다. 기본은 보고 전용(`NOTE_LINT_AUTOLINK=report`)이고 `apply`일 때만 고칩니다. verified 노트는 고치지 않습니다. 제외어는 `90-meta/자동 링크 제외어.md`에 `- 단어` 목록으로 둡니다.
- **점검 보고**: 웹 화면 `/notes/lint`(위 메뉴 '점검', 휴대폰은 노트 첫 화면의 '볼트 점검' 줄)에서 봅니다. 깨진 프론트매터, 규칙 위반(내용까지), 만들 후보(3곳 이상에서 가리키는 없는 노트), 고아, 중복 의심, 분할 후보 허브(40개 초과), 너무 흔한 개념, 자동 링크 후보를 보여 주고 노트로 바로 갑니다. 보고는 볼트의 `.note-server/lint.json`에 남으며 git·WebDAV·검색에는 들어가지 않습니다. 예전 `90-meta/린터 보고.md` 노트는 린터가 한 번 지웁니다.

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

## Portainer로 배포

저장소가 SHA-256 형식이라 Portainer의 Git 스택 연동은 `pkt-line 3: no space after hash` 오류로 실패한다. Web editor에 `deploy/portainer-stack.yaml`을 붙여 넣고, 값은 `deploy/portainer.env.example`을 참고해 스택의 Environment variables에 넣는다. 에이전트 목록은 파일 대신 `NOTE_AGENTS`(한 줄 YAML)로 줄 수 있다.

배포 전에 호스트에서 `sudo sh deploy/init-vault.sh <볼트 경로> <uid> <gid>`로 볼트를 한 번 준비한다. 폴더 생성, `.gitignore`, `git init`, 소유자 변경을 한다. 허브 노트(`30-hubs`)는 사람이 먼저 만든다.

## OAuth 없이 띄우기 (임시)

`NOTE_AUTH=token`, `NOTE_TOKENS=이름:등급:토큰`(쉼표로 여러 개)으로 고정 토큰 인증을 쓴다. 토큰은 `Authorization: Bearer <토큰>` 헤더로 보내고, 헤더를 못 넣는 클라이언트는 `/mcp?key=<토큰>` 주소를 쓴다. 주소에 든 토큰은 프록시 접근 로그에 남을 수 있으니 OAuth를 붙이면 바꾼다. `NOTE_AUTH=none`은 누구나 접속되므로 외부에 노출하지 않는다.

## ID/PW 로그인 (NOTE_AUTH=local, 기본)

서버가 직접 OAuth 인가 서버가 된다. Claude 앱 같은 클라이언트는 `NOTE_PUBLIC_URL/mcp`를 등록하면 동적 등록과 PKCE로 붙고, 인가 단계에서 서버의 로그인 화면이 뜬다. 계정은 컨테이너 안에서 관리한다.

**새로 설치한 서버**: 계정이 하나도 없으면 어느 화면(`/notes`, `/admin`, `/collect` 등)으로 들어가든 `/setup`으로 넘어가고, 처음 접속한 사람이 아이디·비밀번호를 정해 관리자 계정(기본 공간, full, 검토자, 관리자)을 만든 뒤 바로 로그인된다. 계정이 생기면 `/setup`은 닫힌다. 그 사이엔 누구나 먼저 만들 수 있으니, 공개 주소를 열기 전에(또는 내부망 주소로) 먼저 만들어 두자. 서버 로그에도 안내가 찍힌다. 다른 회원은 회원 관리 화면에서 추가한다.

```
note-server user add <아이디> <read|draft|full> [--agent <커밋에 남을 이름>]
note-server user passwd <아이디>      # 바꾸면 발급된 토큰이 모두 끊긴다
note-server user grade <아이디> <등급>
note-server user del <아이디>
note-server user list
```

- 계정·토큰은 `NOTE_AUTH_DB`(기본: 색인 폴더의 `auth.sqlite3`)에 저장한다. 비밀번호는 scrypt, 토큰과 코드는 sha256 해시로만 남는다.
- 5번 연속 틀리면 그 아이디는 10분 잠긴다. access 토큰 1시간, refresh 토큰 30일(쓸 때마다 교체).
- 리버스 프록시에서 `/authorize`, `/token`, `/register`, `/revoke`, `/login`, `/.well-known/`, `/mcp`는 authentik 사전 인증을 거치지 않게 둔다.
- 나중에 authentik을 붙일 자리: 계정 저장소의 `identities` 표가 외부 계정(공급자, subject)을 내 계정에 연결한다. 로그인 화면에 외부 로그인 버튼을 더하고, 돌아온 계정을 이 표로 찾아 같은 계정으로 로그인시킨다.

## 회원 공간 (여러 회원)

회원마다 공간 하나를 쓴다. 공간마다 볼트, 비밀 노트(80-private), 수집 원본, 색인, 비밀값 해시 목록이 따로 있고, 계정(사람 계정과 그 회원의 에이전트 계정)은 자기 공간만 본다. MCP 도구, 승인 화면, 일정 페이지, 노트 보기, 수집 페이지 모두 로그인한 계정의 공간으로만 간다.

- 기본 공간(`NOTE_DEFAULT_SPACE`, 기본값 `main`)은 컨테이너 안에서 `NOTE_VAULT`, `NOTE_PRIVATE_DIR`, `NOTE_RAW_DIR` 경로를 쓴다. 기존 계정은 모두 기본 공간이다. 배포 compose는 이 세 경로를 다른 회원과 같은 루트의 `<SPACES_PATH>/<NOTE_DEFAULT_SPACE>` 등에서 마운트하므로 env에 따로 적지 않는다(폴더 이름 = 기본 공간 이름이어야 같은 볼트가 두 번 잡히지 않는다).
- 다른 공간은 `NOTE_SPACES_DIR/<이름>`(볼트), `NOTE_SPACES_PRIVATE_DIR/<이름>`, `NOTE_SPACES_RAW_DIR/<이름>`. 색인과 해시 목록은 `NOTE_INDEX`·`NOTE_SECRET_HASHES` 폴더의 `spaces/<이름>/` 아래.
- 창구 컨테이너에는 원본 루트를 마운트하지 않는다. 비밀 노트 루트는 웹 보기용으로 읽기 전용 마운트한다(기본 공간과 같다).

회원 관리 화면 `/admin` (관리자 계정만, 위 메뉴 '관리'): 회원 목록, 새 회원(기본은 아이디 이름의 새 공간 = 회원마다 자기 노트 폴더. 사람 계정은 AI 앱(ChatGPT·Claude·Gemini)도 같은 아이디·비밀번호로 MCP에 연결한다. AI 연결은 따로 정한 등급(기본 초안 쓰기)과 작성자 이름 `<에이전트 이름>-ai`로 쓴다. 공간 고르기나 아이디 이름으로 새 공간 만들기, 비밀번호 자동 생성, WebDAV 비밀번호 같이 만들기), 회원별 등급·에이전트 이름·검토자·관리자, 공간 옮기기, 비밀번호 재설정, WebDAV 켜기·끄기, 연결 끊기, 계정 끄기·켜기·삭제, 공간 만들기. 서버가 만든 비밀번호는 한 번만 보인다. 이 버전을 처음 올리면 기본 공간의 검토자 계정이 관리자가 된다. 다른 계정은 `note-server user admin <아이디> on|off`. 자기 계정은 끄거나 지울 수 없고, 마지막 관리자는 해제·끄기·삭제가 안 된다.

같은 일을 콘솔로 할 때 (note-gateway 콘솔):

```
note-server space add <공간 이름>                                  # 볼트 뼈대와 git
note-server user add <아이디> full --reviewer                     # 사람 계정. --space를 안 주면 아이디 이름의 새 공간(자기 노트 폴더)을 만든다. 기본 공간에 두려면 --space <기본 공간 이름>
note-server user add <아이디> draft --space <공간 이름>              # 그 회원의 에이전트 계정 (ChatGPT 등)
note-server user space <아이디> <공간 이름>                          # 공간 옮기기 (발급된 토큰은 끊는다)
note-server user webdav <아이디>                                    # 옵시디언 동기화용 WebDAV 비밀번호
note-server user disable|enable <아이디>                            # 계정 끄기(토큰도 끊음)·다시 켜기
note-server user admin <아이디> on|off                              # 회원 관리 화면(/admin) 권한
```

그다음 note-intake를 다시 시작하면(또는 회원이 처음 수집 페이지에 들어오면) 그 공간의 비밀 노트·원본 폴더가 생긴다. 옵시디언 동기화가 필요하면 `note-server user webdav <아이디>`(아래 WebDAV). 알림은 그 회원이 자기 계정으로 웹 화면 '알림'에서 기기를 등록하면 된다.

작성 규정(노트 종류, 허브·고객사 폴더)은 아직 모든 공간이 같다.

## 노트 보기 (웹 앱)

`/notes`에서 사람 계정으로 로그인하면 자기 공간의 노트를 읽기 전용으로 본다: 검색, 최근 노트, 폴더별 목록, 노트 본문(링크 이동, 백링크). 비밀 노트 링크(`[[A사 WAS|<IP-1>]]`)를 누르면 `/notes/secret`에서 그 비밀 노트가 열린다. 로그인한 사람 계정의 자기 공간 것만 열리고, 이 화면은 기기 사본을 남기지 않는다(`Cache-Control: no-store`). 창구에 `NOTE_PRIVATE_DIR`(다른 회원은 `NOTE_SPACES_PRIVATE_DIR`)이 없으면 예전처럼 "옵시디언에서 보라"는 안내만 나온다. MCP 도구는 같은 창구 안에서도 비밀 노트 폴더를 보지 않는다(볼트 밖 폴더이고 색인하지 않는다). 휴대폰 브라우저의 "홈 화면에 추가"로 앱처럼 설치할 수 있고, 한 번 연 노트는 기기에 사본이 남아 오프라인에서도 열린다. 로그아웃하면 기기 사본을 지운다. `/notes`는 창구(노트 서버)가 연다. 프록시의 기본 경로가 창구로 가면 따로 할 일은 없다.

## WebDAV (옵시디언 동기화)

스택의 `note-webdav`(`note-server webdav`)가 볼트를 읽기 전용 WebDAV로 연다. 기기는 받아 가기만 하고 쓰기는 노트 서버 창구로만 한다(PUT·DELETE 등은 403).

- 계정은 노트 서버 계정이고, 비밀번호는 로그인 비밀번호와 따로 둔 WebDAV 전용 비밀번호다. 동기화 앱이 기기에 저장하기 때문이다. note-gateway 콘솔에서 `note-server user webdav <아이디>`로 만들고(한 번만 보여 준다, 다시 실행하면 새로 만들고 예전 것은 바로 무효), `... <아이디> off`로 끈다. 계정을 끄거나 지워도 바로 막힌다. 연속 5번 틀리면 10분 잠긴다(화면 로그인 잠금과 따로).
- 계정마다 자기 공간 폴더 하나만 보인다: 기본 공간은 `/dav/<WEBDAV_FOLDER>/`(기본 `work`), 다른 회원은 `/dav/<공간 이름>/`. 볼트의 80-private 자리에는 그 공간의 비밀 노트 폴더가 겹쳐 보인다.
- 점으로 시작하는 파일(.git, 잠금 파일)은 `.obsidian` 말고는 보이지도 열리지도 않는다.

Remotely Save: 서버 주소 `https://<도메인>/dav`, 아이디·WebDAV 비밀번호, 원격 기본 폴더는 위 폴더 이름, 동기화 방향은 Incremental Pull Only. 연결 확인 버튼은 시험 파일을 쓰려다 403을 받는다(정상). 프록시에서 `/dav`를 이 컨테이너로 보내고, 업로드 크기 제한을 풀고, 이 경로에는 authentik 사전 인증을 걸지 않는다.

## 승인 화면과 수집 페이지 (2단계)

- `/review`: 초안 승인. 검토자 계정만 들어간다 (`note-server user add <아이디> full --reviewer --space <공간>` 또는 `note-server user reviewer <아이디> on`). 승인하면 verified, 의견을 남기면 노트의 '검토 의견' 섹션에 쌓이고 에이전트가 읽고 고친다.
- `/collect`: 수집 페이지(`note-intake` 컨테이너, `note-server intake`). 메모·로그·설정 파일·사진을 넣으면
  - 원본은 `NOTE_RAW_DIR`에만 남는다.
  - IP, 계정 ID, 비밀번호(접속 문자열·개인키 포함), 고유식별정보(주민번호·사번·전화·이메일), 핵심 로직만 가린다. 서버명·경로·DB 이름(SID)은 가리지 않는다.
  - 가린 자리는 그 값이 적힌 비밀 노트 링크 `[[A사 운영 WAS|<IP-1>]]`가 된다. 첨부 본문은 코드 블록이라 링크가 눌리지 않으므로 노트 끝 '가린 값' 섹션에 링크를 모아 둔다.
  - 처음 보는 값(비밀번호 포함)은 로컬 AI가 문맥을 보고 고른 비밀 노트("고객사 + 시스템")에 값으로 바로 적힌다. 노트가 없으면 새로 만들고, 그때부터 마스킹 사전이 된다. 분류 요청에는 값을 보내지 않고 자리표시자가 든 텍스트만 보낸다. AI 이름에 값이 섞이면 버린다.
  - AI가 없거나 응답하지 않으면 새 값은 '미분류'에 적는다. PC가 켜지면 재검사가 맞는 노트로 옮긴다.
  - 가린 사본이 `00-inbox`에 생긴다. 에이전트가 노트를 만들며 source에 수집함 노트를 링크하면 처리됨(done)이 된다.
  - 수집함 노트의 'AI 재검토'(`/collect/recheck`): 서버에 남은 원본을 로컬 AI로 처음부터 다시 검사한다(종류 판단·핵심 로직 떼기·규칙이 놓친 값 찾기·비밀 노트 분류). 같은 경로·번호로 다시 쓰고 처리 상태·만든 노트는 둔다. 통째로 핵심 로직이면 비밀 노트로 옮기고 수집함 노트는 휴지통으로. PC가 꺼져 있으면 아무것도 바꾸지 않는다. AI가 응답하지 않아 `ai_check: failed`로 들어간 정리 전 수집물은 재검사 주기마다 PC가 켜져 있으면 자동으로 다시 검사한다.
  - '다시 정리 요청'(`/notes/again`): 의견을 '검토 의견' 섹션에 붙이고 status를 new로 돌려 에이전트가 다시 정리하게 한다. 수집함 노트는 웹에서만 지울 수 있다(에이전트는 불가).
  - 자리표시자와 원래 값의 대응은 원본 폴더에만 남는다(`.mask.json`). 비밀 노트가 바뀌면 이것으로 볼트의 링크를 다시 맞춘다.
  - 비밀 값의 해시(핵심 로직은 줄 해시)가 공유 볼륨(`secret-hashes.txt`)으로 나가고, 창구는 저장 때 이 값이 섞였는지 다시 검사한다.
  - 종류를 '핵심 로직'으로 고르면 볼트에 넣지 않고 80-private에 핵심 로직 노트(`type: logic`)로 둔다. 이후 수집물에 그 로직 줄이 3줄 이상 이어서 나오면 그 부분이 `[[A사 로그인 로직|<LOGIC-1>]]`로 바뀐다.
  - **비밀 작업실**(`/collect/secret`): 사람(검토자) 계정이 자기 공간의 비밀 노트를 웹에서 고친다. 값 표(값은 기본으로 가림)와 본문(노트 편집과 같은 Toast UI), 새로 만들기, 이름 바꾸기(볼트 링크·원본 대응표도 새 이름으로), 다른 노트로 합치기, 빈 노트 지우기, 이전 버전 되돌리기. 지우거나 바꾼 값은 `old_<종류>` 속성으로 남아 계속 가려지고(핵심 로직의 예전 본문은 `.old-logic.json`), 값이 남은 노트는 지울 수 없다. 바꾸기 전 내용은 `.versions/`, 변경 기록은 `.changes.jsonl`(값은 적지 않음). 점(.) 파일·폴더라 WebDAV로 기기에 내려가지 않는다. 쓰기는 수집 처리기만 하고 창구(MCP·웹 보기)는 계속 읽기 전용이다. 웹 보기의 비밀 노트 화면에 '비밀 작업실에서 고치기' 버튼이 있다.
- 비밀 노트 형식: 프론트매터에 `ip`, `account`, `password`, `id`, `key`, `conn` 목록(마스킹 사전), 본문에 값마다 설명·날짜·출처 한 줄. 예전 `host`, `path` 속성은 더 이상 사전으로 쓰지 않는다. NAS 안에서는 평문이다.
- 재검사(`NOTE_RECHECK_MINUTES`, 기본 30분): 로컬 AI가 켜져 있으면 아직 안 본 사전 값(IP·계정·고유번호) 중 일반 단어·제품 이름 같은 오탐을 빼서 '제외 목록'에 남기고(다시 가리지 않음), 미분류를 맞는 노트로 옮긴 뒤 볼트의 링크를 다시 맞춘다. 뺀 값은 노트에서 원래 글자로 되살아나고 창구도 허용한다.
- 처음 한 번: 예전 규칙으로 가린 서버명·경로(`<HOST-n>`, `<PATH-n>`)를 원본과 맞대어 되살리고, 예전 자리표시자는 비밀 노트 링크로 바꾼다. 그 수집함 노트를 source로 둔 노트도 같이 고친다. 끝나면 원본 폴더에 `.secret-migration-v2` 표시를 남긴다.
- 80-private는 WebDAV가 볼트 안 `80-private` 폴더로 겹쳐 보여 준다(읽기 전용). 그래서 기기의 옵시디언에서 링크가 열린다. 창구(MCP 도구·색인)와 린터는 볼트 안 빈 폴더만 본다. 창구의 웹 보기만 따로 마운트한 비밀 노트 폴더를 읽는다. 볼트에 `80-private` 빈 폴더가 있어야 한다(입력 처리기가 만들고, `init-vault.sh`도 만든다).
- 프록시에서 `/collect`를 `note-intake`(기본 12097)로 보낸다. 창구 컨테이너는 원본 폴더를 마운트하지 않고, 비밀 노트 폴더는 웹 보기용으로 읽기 전용 마운트한다. 경로별 위치 규칙 메뉴가 없는 프록시는 호스트의 고급 nginx 설정에 location 블록을 넣는다(`<NAS_IP>`는 실제 값으로 바꾼다):

```nginx
location /collect {
    proxy_pass http://<NAS_IP>:12097;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    client_max_body_size 210m;
}
```
- Bases 뷰(`90-meta/대시보드.base`, `허브 노트.base`, `관련 노트.base`)는 린터가 없을 때만 만든다. 허브·고객사·프로젝트·개념·서버 노트에는 서버가 뷰 임베드를 넣는다.

## 기존 노트 이관과 로컬 AI 검사

로컬 AI(Ollama) PC 준비는 [docs/local-llm.md](docs/local-llm.md)를 본다.

수집 페이지의 `/collect/import`에서 옛 노트(.md 여러 개나 폴더째 묶은 zip, 합계 200MB)를 올린다. 한 건씩 규칙 마스킹(비밀 노트 사전, 형식 감지) 뒤 로컬 AI 보강 검사를 거쳐 가린 사본만 `00-inbox`에 `이관 <제목>`으로 들어간다. 원본은 `raw/import/<묶음>/files/`에만 남는다.

- 로컬 AI는 Ollama 호환 API다. `NOTE_LLM_URL`(예: `http://<PC_IP>:11434`), `NOTE_LLM_MODEL`을 `note-intake`에 준다. 없으면 이관을 받지 않는다. 일반 수집은 AI가 없거나 응답이 없으면 규칙 마스킹만 하고 `ai_check: off|failed`를 남긴다.
- 로컬 AI 호출은 서버 전체에서 한 줄로 선다(같은 `NOTE_LLM_URL`이면 공간이 여럿이어도 한 번에 한 건). 수집 제출이 이관·재검사보다 먼저 들어가고, `NOTE_LLM_TIMEOUT`은 차례가 온 뒤부터 잰다. 줄에서 그 시간만큼 기다려도 차례가 안 오면 응답 없음과 똑같이 처리한다(수집은 `ai_check: failed`, 이관은 보류). AI를 기다리는 동안에도 수집 서버의 다른 요청은 막히지 않는다.
- 찾기 검사에는 규칙으로 이미 가린 텍스트만 보낸다. 모델이 찾은 값은 텍스트에 글자 그대로 있을 때만 가린다. 재검사는 사전 값을 직접 봐야 하므로 값을 보낸다(모델은 집 안에서만 돈다).
- AI가 응답하지 않으면 그 노트와 같은 묶음의 남은 노트는 '보류'가 되고 볼트에 들어가지 않는다. 화면의 '다시 시도'로 이어서 처리한다.
- AI가 찾은 값도 비밀 노트에 바로 적힌다. 오탐은 재검사가 뺀다.
- Ollama를 다른 PC에서 돌리면 그 PC에서 `OLLAMA_HOST=0.0.0.0`으로 열고 방화벽은 NAS에서 오는 11434만 허용한다. Ollama API에는 인증이 없으므로 인터넷에 열지 않는다.
