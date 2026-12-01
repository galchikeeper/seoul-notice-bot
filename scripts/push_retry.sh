#!/bin/bash
# 결과 커밋 푸시 재시도(2026-12-01). 실행 중 main 에 다른 커밋이 올라가 push 가 거부돼도 기록이 유실되지 않게 한다.
#   사용: scripts/push_retry.sh            (현재 가지를 origin 의 같은 이름 가지로 올린다)
#   환경: PUSH_REMOTE(기본 origin) · PUSH_BRANCH(기본 현재 가지) · PUSH_TRIES(기본 3)
# 동작: push → 거부되면 pull --rebase 후 다시 push, 최대 PUSH_TRIES 회.
#   rebase 중 state.json 충돌은 봇 쪽(이번 실행의 결과, rebase 에서는 'theirs' = 올리려는 내 커밋)을 쓴다.
#   failures.jsonl 은 .gitattributes 의 merge=union 이 양쪽 줄을 모두 남긴다. 그 밖의 충돌은 rebase 를 되돌리고 실패한다.
# 모두 실패하면 종료 코드 1 — 단계를 실패로 끝내 숨기지 않는다.
set -u
REMOTE="${PUSH_REMOTE:-origin}"
BR="${PUSH_BRANCH:-$(git rev-parse --abbrev-ref HEAD)}"
TRIES="${PUSH_TRIES:-3}"

in_rebase() { [ -d "$(git rev-parse --git-path rebase-merge)" ] || [ -d "$(git rev-parse --git-path rebase-apply)" ]; }

fail() {
  echo "⚠ 발송 기록 저장 실패 — 다음 실행에서 중복 발송 가능"
  echo "::error::발송 기록(state.json) 푸시 실패 — 다음 실행에서 중복 발송 가능"
  exit 1
}

for i in $(seq 1 "$TRIES"); do
  if git push "$REMOTE" "HEAD:refs/heads/$BR"; then exit 0; fi
  echo "push 거부 — 원격 변경을 받아 다시 올린다 ($i/$TRIES)"
  if ! git pull --rebase "$REMOTE" "$BR"; then
    while in_rebase; do
      bad=0
      for f in $(git diff --name-only --diff-filter=U); do
        if [ "$f" = "state.json" ]; then
          echo "state.json 충돌 — 이번 실행(봇) 쪽 내용을 씀"; git checkout --theirs -- state.json && git add state.json || bad=1
        else
          echo "자동으로 풀 수 없는 충돌: $f"; bad=1
        fi
      done
      if [ "$bad" = 1 ]; then git rebase --abort; continue 2; fi
      GIT_EDITOR=true git rebase --continue || { in_rebase && git rebase --abort; continue 2; }
    done
  fi
done
fail
