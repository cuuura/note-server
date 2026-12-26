---
number: 1
---

# 로컬 LLM(Ollama) 셋팅 가이드

노트 수집기(note-intake)는 집 안 PC의 Ollama를 "로컬 AI"로 씁니다. 비밀값이 외부 AI로 나가지 않게, 값을 봐야 하는 검사는 모두 이 PC에서만 돕니다.

## 로컬 AI가 하는 일

| 일 | 언제 | 무엇을 보내나 |
|---|---|---|
| 찾기(find) | 수집·이관 때 | 규칙 마스킹을 거친 텍스트. 규칙이 놓친 비밀번호·IP·계정·고유번호를 찾음 |
| 분류(classify) | 새 값이 가려질 때 | 자리표시자(`<IP-1>` 등)가 든 주변 텍스트만. 값은 안 보냄. 맞는 비밀 노트("고객사 + 시스템")를 고름 |
| 재검사(review) | `NOTE_RECHECK_MINUTES`마다(기본 30분), PC가 켜져 있을 때 | 마스킹 사전의 값. 일반 단어·제품 이름 같은 오탐을 '제외 목록'으로 뺌 |

로컬 AI가 꺼져 있을 때:

- 일반 수집: 규칙 마스킹만 하고 새 값은 미분류에 적습니다. PC가 켜지면 재검사가 자동으로 정리합니다.
- 기존 노트 이관(`/collect/import`): 로컬 AI 없이는 받지 않습니다. 응답이 없으면 '보류'가 되고, 켠 뒤 '다시 시도'로 이어 갑니다.

## 권장 사양과 모델

- PC: RTX 3070(VRAM 8GB) 기준.
- 모델: `qwen3:8b` (약 5.2GB). 한국어를 잘 읽고 JSON 형식 출력을 잘 따릅니다. 서버는 생각 모드를 끄고(`think: false`), 온도 0으로 부릅니다.
- 문맥 길이: 8192로 올립니다. Ollama는 VRAM 24GB 미만이면 기본 4096인데, 분류 요청은 최대 6000자 텍스트를 보내므로 한국어에서는 4096을 넘어 앞부분이 잘릴 수 있습니다. 8192여도 모델과 합쳐 8GB 안에 들어갑니다.

## 1. Ollama 설치 (3070 PC)

1. https://ollama.com/download 에서 Windows 버전을 설치합니다. 설치하면 로그인할 때 트레이에서 자동으로 켜집니다.
2. PowerShell에서 모델을 받습니다.

```
ollama pull qwen3:8b
```

## 2. 환경 변수 설정 (3070 PC)

PowerShell에서 아래 세 줄을 실행합니다.

```
setx OLLAMA_HOST 0.0.0.0:11434
```
```
setx OLLAMA_CONTEXT_LENGTH 8192
```
```
setx OLLAMA_KEEP_ALIVE 30m
```

- `OLLAMA_HOST`: NAS에서 접속할 수 있게 모든 네트워크 주소에서 받습니다(기본은 PC 자신만).
- `OLLAMA_CONTEXT_LENGTH`: 위 문맥 길이.
- `OLLAMA_KEEP_ALIVE`: 마지막 요청 뒤 모델을 VRAM에 남겨 두는 시간(기본 5분). 이관처럼 연달아 보낼 때 매번 다시 올리지 않게 합니다. 게임 등으로 VRAM을 바로 비우고 싶으면 이 줄은 빼도 됩니다.

설정 뒤 트레이의 Ollama 아이콘에서 Quit Ollama로 끄고, 시작 메뉴에서 Ollama를 다시 켭니다. 환경 변수는 다시 켜야 반영됩니다.

## 3. 방화벽 (3070 PC)

Ollama API에는 인증이 없습니다. NAS에서 오는 11434만 열고, 공유기 포트포워딩은 절대 하지 않습니다.

관리자 PowerShell에서 실행합니다. `<NAS IP>`를 NAS의 내부 IP로 바꿉니다.

```
New-NetFirewallRule -DisplayName "Ollama from NAS" -Direction Inbound -Protocol TCP -LocalPort 11434 -RemoteAddress <NAS IP> -Action Allow
```

Ollama를 처음 켤 때 Windows가 "액세스 허용" 창을 띄우면 허용하지 말고 닫습니다. 이미 허용했다면 "Windows 방화벽을 통해 앱 허용"에서 ollama 항목의 체크를 풀어야 위 규칙만 적용됩니다.

## 4. PC IP 고정

PC의 내부 IP를 확인합니다(`ipconfig`의 IPv4 주소). IP가 바뀌면 NAS가 PC를 못 찾으므로, 공유기 설정의 DHCP 고정 할당(주소 예약)에 이 PC를 등록해 둡니다.

## 5. PC에서 확인

```
ollama run qwen3:8b "한 줄로 자기소개" --verbose
```
```
ollama ps
```

`ollama ps`에서 PROCESSOR가 `100% GPU`, CONTEXT가 `8192`면 됩니다. `CPU/GPU`로 나뉘어 있으면 VRAM이 모자란 것이니 다른 GPU 프로그램을 끄거나 문맥 길이를 낮춥니다.

## 6. NAS에서 연결 확인 (TrueNAS 셸)

`<PC IP>`를 4단계에서 확인한 IP로 바꿉니다.

```
curl -s http://<PC IP>:11434/api/tags
```

`qwen3:8b`가 목록에 나오면 연결된 것입니다. 응답이 없으면 2단계 재시작과 3단계 방화벽을 다시 봅니다.

## 7. note-server 설정

스택 env에서 두 줄을 채웁니다(`NOTE_LLM_URL`의 `<PC IP>`는 실제 IP로).

```
NOTE_LLM_URL=http://<PC IP>:11434
NOTE_LLM_MODEL=qwen3:8b
```

필요할 때만 바꾸는 값:

- `NOTE_LLM_TIMEOUT`(기본 180초): 요청 하나를 기다리는 시간. 느린 PC에서 이관이 자주 보류되면 늘립니다.
- `NOTE_RECHECK_MINUTES`(기본 30분): 재검사 주기.

Portainer에서 Update the stack으로 다시 띄웁니다.

## 8. 동작 확인

1. https://note.cura-dev.cc/collect/import 에 들어가서 "로컬 AI 연결됨: qwen3:8b"가 보이면 끝입니다.
2. "지금 로컬 AI에 연결되지 않습니다"가 보이면 PC와 Ollama가 켜져 있는지, 6단계 확인이 되는지 봅니다.
3. 수집한 노트의 `ai_check` 값으로도 볼 수 있습니다. `off`는 설정 안 됨, `failed`는 응답 없음입니다.

## 9. 실제 동작 테스트

연결 확인(8단계) 뒤, 가짜 비밀값으로 찾기·분류가 실제로 도는지 봅니다. 값은 모두 지어낸 것을 씁니다.

1. 3070 PC에서 PowerShell을 열어 둡니다. 테스트 중에 `ollama ps`를 치면 qwen3:8b가 올라와 있어야 합니다.
2. https://note.cura-dev.cc/collect 에서 종류는 "일반 자료"로 두고 메모에 아래를 넣어 제출합니다.

```
테스트고객사 운영 DB 점검 메모
관리자 계정은 tadmin77 이고 암호는 [[미분류|🔒비밀번호 1]] 로 들어간다.
WAS 1번 서버 주소는 [[미분류|🔒IP 1]] 이다.
```

3. 확인할 것:
   - 제출 뒤 화면에 "가린 값 N개"가 나오고, "로컬 AI가 응답하지 않아" 문구가 없어야 합니다.
   - 수집함(`00-inbox`)의 새 노트 속성이 `ai_check: ok`이고, 본문에서 계정·암호·IP 자리가 비밀 노트 링크로 바뀌어 있어야 합니다.
   - 80-private에 "테스트고객사 운영 DB" 비슷한 이름의 비밀 노트가 새로 생기고 세 값이 적혀 있어야 합니다. 이름을 AI가 문맥으로 정한 것이라 분류도 된 것입니다. 미분류에 들어갔다면 찾기는 됐지만 분류가 안 된 것입니다.
4. 끝나면 테스트 수집 노트와 테스트 비밀 노트를 지웁니다(비밀 노트는 NAS의 spaces-private 폴더에서).

`ai_check: failed`가 나오면 문제 해결 표를 봅니다. `off`면 스택 env의 `NOTE_LLM_URL`·`NOTE_LLM_MODEL`이 비어 있는 것입니다.

## 문제 해결

| 증상 | 확인할 것 |
|---|---|
| NAS에서 curl 응답 없음 | PC가 절전 중인지, `OLLAMA_HOST` 반영(Ollama 재시작), 방화벽 규칙의 NAS IP, PC IP 변경 |
| 이관이 자주 보류됨 | `ollama ps`가 100% GPU인지, `NOTE_LLM_TIMEOUT` 늘리기 |
| 엉뚱한 값을 가림 | 재검사가 오탐을 '제외 목록'으로 뺍니다. 급하면 80-private의 '제외 목록' 노트를 봅니다 |
| Ollama 로그 | `%LOCALAPPDATA%\Ollama\server.log` |

PC가 꺼져 있는 동안의 일은 쌓였다가 켜지면 재검사가 처리하므로, PC를 항상 켜 둘 필요는 없습니다. 다만 이관은 PC가 켜져 있을 때 올립니다.

## 다른 모델로 바꾸려면

Ollama에 있는 모델이면 `ollama pull <모델>` 뒤 `NOTE_LLM_MODEL`만 바꾸면 됩니다. 조건은 한국어를 읽을 것, 구조화 출력(`format`에 JSON 스키마)을 지원할 것, 문맥 8192에서 VRAM 8GB에 다 들어갈 것입니다. 바꾼 뒤에는 작은 이관 몇 건으로 결과를 먼저 봅니다.
