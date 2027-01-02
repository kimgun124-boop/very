#!/usr/bin/env bash
# /tmp/out에 만든 카드를 wavecard 브랜치에 올려요(기록 한 줄만, 최근 30일). 그사이 카톡봇이 남긴 '보냄' 표시를 지우지 않게, 받은 판 그대로일 때만 덮어써요.
set -euo pipefail
ls /tmp/out/*.json >/dev/null 2>&1 || { echo "만든 것이 없어요(휴장일)"; exit 0; }
URL="https://x-access-token:${TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
for k in 1 2 3 4 5; do
  rm -rf /tmp/p && mkdir /tmp/p && cd /tmp/p && git init -q && git remote add origin "$URL"
  OLD=""
  if git fetch -q --depth 1 origin wavecard; then OLD=$(git rev-parse FETCH_HEAD); git checkout -q FETCH_HEAD -- .; fi
  git checkout -q --orphan wavecard
  cp /tmp/out/* .
  ls 20??-??-??.png 2>/dev/null | sort | tail -1 | cut -c1-10 > latest.txt || true
  CUT=$(TZ=Asia/Seoul date -d '30 days ago' +%Y-%m-%d)
  for f in 20??-??-??* sent/20??-??-??*; do b=$(basename "$f"); if [ -f "$f" ] && [[ "${b:0:10}" < "$CUT" ]]; then rm -f "$f"; fi; done
  git config user.name "github-actions[bot]"
  git config user.email "41898283+github-actions[bot]@users.noreply.github.com"
  git add -A && git commit -qm "📊 카톡 카드 $(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M')"
  if git push -q --force-with-lease="wavecard:${OLD}" origin wavecard; then echo "올렸어요: $(ls /tmp/out | tr '\n' ' ')"; exit 0; fi
  sleep $((k * 2))
done
echo "올리지 못했어요"; exit 1
