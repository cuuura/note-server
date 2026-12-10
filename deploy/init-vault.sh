#!/bin/sh
# 업무 볼트를 처음 한 번 준비한다. 사용법: sudo sh init-vault.sh <볼트 경로> <uid> <gid>
set -eu
VAULT=${1:?볼트 경로}
UID_=${2:-1000}
GID_=${3:-1000}

mkdir -p "$VAULT"
cd "$VAULT"
for d in 00-inbox 10-notes 15-concepts 20-projects 25-customers 30-hubs 40-logs 50-schedule 80-private 90-meta; do
  mkdir -p "$d"
done
[ -f .gitignore ] || printf '.note-server.lock\n.tmp-*\n.obsidian/workspace*.json\n' > .gitignore
[ -d .git ] || git init -q -b main
git -c user.name=note-server -c user.email=note-server@vault.local add -A
git -c user.name=note-server -c user.email=note-server@vault.local commit -q -m "볼트 초기화" || true
chown -R "$UID_:$GID_" "$VAULT"
echo "준비 완료: $VAULT (소유자 $UID_:$GID_)"
