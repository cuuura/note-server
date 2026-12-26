#!/usr/bin/env bash
# Komodo에 배포를 요청하고, 새 버전이 실제로 떴는지 확인한다. 안 뜨면 실패로 끝나 GitHub이 메일을 보낸다.
# 쓰는 곳: image.yml(새 버전), rollback.yml(되돌리기). 이 저장소는 공개라 서버 주소를 기록에 남기지 않는다.
#   deploy.sh <커밋 앞 7자리> [rollback]
# 환경 변수: URL·SECRET(Komodo 웹훅), HEALTH(노트 서버 공개 주소, 비우면 확인하지 않음), GH_TOKEN, REPO, WAIT(초, 기본 300), STEP(초, 기본 10)
set -euo pipefail
WANT="$1"; MODE="${2:-deploy}"; WAIT="${WAIT:-300}"; STEP="${STEP:-10}"
SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/stdout}"
HEAD="$(mktemp)"; trap 'rm -f "$HEAD"' EXIT

if [ -z "${URL:-}" ] || [ -z "${SECRET:-}" ]; then echo "Komodo 비밀값 없음: 배포 건너뜀"; exit 0; fi

CODE=000; BUILD=""
probe() {  # 서버가 답한 코드(CODE)와 지금 떠 있는 버전(BUILD)
  : > "$HEAD"
  CODE=$(curl -s -o /dev/null -D "$HEAD" -w '%{http_code}' --max-time 10 "${HEALTH%/}/health" 2>/dev/null) || CODE=000
  BUILD=$(sed -n 's/^x-note-build: *\([0-9a-f]*\).*$/\1/ip' "$HEAD" | tail -n 1)
}
api() { curl -fsS --max-time 20 -H "Authorization: Bearer ${GH_TOKEN:-}" "${GITHUB_API_URL:-https://api.github.com}/repos/${REPO:-}/$1" 2>/dev/null || true; }
newer() {  # 떠 있는 것이 올린 것보다 새 버전인지(잇달아 올렸을 때)
  [ -n "$BUILD" ] && [ "$(api "compare/$WANT...$BUILD" | jq -r '.status // empty' 2>/dev/null)" = ahead ]
}

BEFORE=""
blocked() { case "$CODE" in 401|403|429) return 0;; *) return 1;; esac; }
if [ -n "${HEALTH:-}" ]; then
  for _ in 1 2 3; do probe; blocked || break; sleep "$STEP"; done  # 방화벽이 가끔만 막기도 한다
  BEFORE="$BUILD"
fi

BODY=$(printf '{"ref":"refs/heads/main","after":"%s"}' "${GITHUB_SHA:-$WANT}")
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/^.* //')
curl -fsS --retry 3 --retry-delay 10 -X POST "$URL" \
  -H "Content-Type: application/json" -H "X-GitHub-Event: push" -H "X-Hub-Signature-256: sha256=$SIG" \
  --data "$BODY" >/dev/null
echo "Komodo 배포 요청 보냄"

if [ -z "${HEALTH:-}" ]; then
  echo "::notice::저장소 Secrets에 NOTE_HEALTH_URL이 없어 새 버전이 떴는지는 확인하지 않았어요."; exit 0
fi
skip() { echo "::warning::서버 앞의 방화벽이 GitHub의 확인을 막아요($CODE). 새 버전이 떴는지는 확인하지 못했어요."; exit 0; }
if blocked; then skip; fi

good=0; end=$((SECONDS + WAIT))
while [ "$SECONDS" -lt "$end" ]; do
  sleep "$STEP"; probe
  ok=""
  if [ "$CODE" = 200 ]; then
    if [ "$BUILD" = "$WANT" ]; then ok=1
    elif [ "$MODE" = rollback ]; then [ -n "$BUILD" ] || ok=1  # 버전을 알려 주지 않던 옛 버전
    elif [ "$BUILD" != "$BEFORE" ] && newer; then ok=1; fi
  fi
  if [ -n "$ok" ]; then good=$((good + 1)); elif ! blocked; then good=0; fi
  if [ "$good" -ge 2 ]; then  # 떴다가 바로 죽는 것을 거르려고 두 번 본다
    echo "### ✅ 새 버전이 떴어요 (\`sha-${BUILD:-$WANT}\`)" >> "$SUMMARY"; echo "확인함: ${BUILD:-$WANT}"; exit 0
  fi
done
if [ "$MODE" = deploy ] && [ "$CODE" = 200 ] && newer; then
  echo "### ✅ 더 새로운 버전이 떠 있어요 (\`sha-$BUILD\`)" >> "$SUMMARY"; exit 0
fi

if blocked; then skip; fi

# 되돌릴 버전: 배포 전에 떠 있던 것. 그때도 응답이 없었으면 마지막으로 확인까지 끝난 배포
PREV=""; [ "$MODE" = rollback ] || PREV="$BEFORE"  # 되돌리는 중이면 배포 전 것은 고장 난 버전이다
if [ -z "$PREV" ] || [ "$PREV" = "$WANT" ]; then
  PREV=$(api "actions/workflows/image.yml/runs?branch=main&status=success&per_page=5" \
    | jq -r --arg w "$WANT" '[.workflow_runs[]?.head_sha[0:7] | select(. != $w)][0] // empty' 2>/dev/null || true)
fi
if [ "$CODE" = 200 ]; then NOW="예전 버전이 그대로 떠 있음${BUILD:+ (\`sha-$BUILD\`)}"
elif [ "$CODE" = 000 ]; then NOW="응답 없음"; else NOW="응답 없음 ($CODE)"; fi
{
  echo "## ❌ 새 버전이 뜨지 않았어요"
  echo
  echo "배포를 요청하고 $((WAIT / 60))분 동안 확인했지만 새 버전이 응답하지 않았어요."
  echo
  echo "| | |"; echo "|---|---|"
  echo "| 올린 버전 | \`sha-$WANT\` |"
  if [ -n "$PREV" ]; then echo "| 직전 버전 | \`sha-$PREV\` |"; else echo "| 직전 버전 | 모름 |"; fi
  echo "| 지금 서버 | $NOW |"
  echo
  echo "### 직전 버전으로 되돌리기"
  echo "1. [되돌리기 화면](${GITHUB_SERVER_URL:-https://github.com}/${REPO:-}/actions/workflows/rollback.yml)을 열고 **Run workflow**를 눌러요."
  if [ -n "$PREV" ]; then echo "2. 버전 칸에 \`sha-$PREV\`을 넣고 실행해요."; else echo "2. 버전 칸에 되돌릴 버전(\`sha-\`로 시작)을 넣고 실행해요."; fi
  echo "3. 1~2분 뒤 떴는지 다시 확인해 줘요."
  echo
  echo "### 까닭 보기"
  echo "Komodo의 note-server 스택 로그에서 note-gateway의 마지막 줄을 보세요."
} >> "$SUMMARY"
echo "::error::새 버전이 뜨지 않았어요. 실행 요약에 되돌리는 방법이 있어요."
exit 1
