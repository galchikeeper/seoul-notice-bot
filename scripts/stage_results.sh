#!/bin/bash
# 결과 파일 스테이징(2026-12-19). 있는 경로만 git add 한다.
# 이전에는 'git add -A state.json cards/ failures.jsonl docs/ || true' 였는데, 한 페이지 기능을 끈 뒤 docs/ 가 없어지자
# git add 가 'pathspec did not match' 로 통째로 실패 → '|| true' 가 숨김 → state.json 이 저장되지 않아
# 매 실행마다 같은 공고를 '신규'로 다시 보냈다(12/19 새벽~오전 중복 발송). 이제 없는 경로는 건너뛰고, 그래도 실패하면 단계를 실패로 끝낸다.
set -eu
paths=()
for p in state.json cards failures.jsonl docs; do
  # 작업본에 있거나, 지금은 없어도 저장소가 추적 중이면(삭제 반영) 넣는다
  if [ -e "$p" ] || [ -n "$(git ls-files -- "$p" | head -n 1)" ]; then paths+=("$p"); fi
done
[ ${#paths[@]} -eq 0 ] && { echo "스테이징할 결과 파일 없음"; exit 0; }
git add -A -- "${paths[@]}"
echo "스테이징: ${paths[*]}"
