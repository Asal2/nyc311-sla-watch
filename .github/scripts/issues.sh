#!/usr/bin/env bash
# Posts the investigator's issue bodies (D52). Runs in the `issues` job, which holds only
# `issues: write` + `contents: read`.
#
#   issues.sh DIR    for each DIR/issue-<check>.md (line 1 title, rest body):
#                    comment on the open bot issue whose body starts with the same marker,
#                    otherwise create one labelled dq-investigator.
#
# Any error while listing open issues aborts before anything is posted, so a partial
# listing can never create duplicates (R6-3). A re-run of this job may add one duplicate
# comment; that is accepted (C6-1).
set -euo pipefail

REPO="${GITHUB_REPOSITORY:?}"
DIR="${1:?usage: issues.sh DIR}"
LABEL=dq-investigator
BOT=github-actions%5Bbot%5D
MAX_POSTS=7

fail() { echo "::error::$*"; exit 1; }

shopt -s nullglob
files=("$DIR"/issue-*.md)
if [ "${#files[@]}" -eq 0 ]; then
  echo "No warning or failing checks; nothing to post."
  exit 0
fi
[ "${#files[@]}" -le "$MAX_POSTS" ] || fail "${#files[@]} issue bodies > $MAX_POSTS; refusing to post"

for f in "${files[@]}"; do  # validate everything before posting anything
  marker=$(sed -n 2p "$f")
  [[ "$marker" =~ ^\<!--\ sla-watch\ check=[a-z_]+\ --\>$ ]] || fail "bad marker in $(basename "$f")"
done

if ! gh api "repos/$REPO/labels/$LABEL" --silent 2>/dev/null; then
  gh api -X POST "repos/$REPO/labels" -f name="$LABEL" -f color=d93f0b \
    -f description="Opened by the sla-watch DQ investigator" --silent
fi

open=$(mktemp)
page=1
while :; do
  out=$(gh api "repos/$REPO/issues?state=open&creator=$BOT&per_page=100&page=$page")
  n=$(jq length <<<"$out")
  jq -c '.[] | select(.pull_request == null)
         | {number, first: ((.body // "") | split("\n") | .[0])}' <<<"$out" >>"$open"
  [ "$n" -eq 100 ] || break
  page=$((page + 1))
done

for f in "${files[@]}"; do
  title=$(head -n 1 "$f")
  body=$(tail -n +2 "$f")
  marker=$(head -n 1 <<<"$body")
  num=$(jq -r --arg m "$marker" 'select(.first == $m) | .number' "$open" | sort -n | head -n 1)
  if [ -n "$num" ]; then
    gh api -X POST "repos/$REPO/issues/$num/comments" -f body="$body" --silent
    echo "$(basename "$f"): commented on #$num"
  else
    num=$(gh api -X POST "repos/$REPO/issues" -f title="$title" -f body="$body" \
      -f "labels[]=$LABEL" --jq .number)
    echo "$(basename "$f"): opened #$num"
  fi
done
