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
#
# Transient GitHub API errors (HTTP 5xx, 429, network) are retried up to GH_ATTEMPTS
# times with a linear back-off; other 4xx fail at once (D69). A failed "create issue" is
# never blindly re-sent: the open issues are listed again first, and if the marker is
# there now (the POST landed despite the error), that issue is used.
set -euo pipefail

REPO="${GITHUB_REPOSITORY:?}"
DIR="${1:?usage: issues.sh DIR}"
LABEL=dq-investigator
BOT=github-actions%5Bbot%5D
MAX_POSTS=7
ATTEMPTS="${GH_ATTEMPTS:-4}"
BACKOFF_S="${GH_BACKOFF_S:-5}"

fail() { echo "::error::$*"; exit 1; }

# gh_try ARGS...: one `gh api ARGS`; stdout as usual. Returns 0 ok, 2 permanent (4xx other
# than 429), 1 transient. The error text goes to stderr.
# gh prints the error response body to stdout too, so stdout is passed on only on success
# (else a retried listing would mix error bodies into the issue list).
gh_try() {
  local out err rc=0
  out=$(mktemp)
  err=$(mktemp)
  gh api "$@" >"$out" 2>"$err" || rc=$?
  if [ "$rc" -eq 0 ]; then
    cat "$out"
  else
    cat "$err" >&2
    if grep -qE 'HTTP 4[0-9][0-9]' "$err" && ! grep -q 'HTTP 429' "$err"; then rc=2; else rc=1; fi
  fi
  rm -f "$out" "$err"
  return "$rc"
}

# gh_retry ARGS...: gh_try, retrying transient failures. Returns like gh_try.
gh_retry() {
  local i rc
  for ((i = 1; ; i++)); do
    rc=0
    gh_try "$@" || rc=$?
    [ "$rc" -eq 1 ] || return "$rc"
    [ "$i" -lt "$ATTEMPTS" ] || { echo "gave up after $i attempts: gh api $1" >&2; return 1; }
    echo "transient GitHub API error (attempt $i/$ATTEMPTS), retrying in $((BACKOFF_S * i)) s" >&2
    sleep "$((BACKOFF_S * i))"
  done
}

# list_open FILE: write {number, first} for every open bot issue (not PR) to FILE.
list_open() {
  local out n page=1
  : >"$1"
  while :; do
    out=$(gh_retry "repos/$REPO/issues?state=open&creator=$BOT&per_page=100&page=$page") || return 1
    # set -e is off in functions called from `||`, so every step checks itself.
    # Exactly one JSON array, else abort (jq's exit code can hide an error in an earlier
    # value of a multi-value stream, so slurp and check the whole input).
    out=$(jq -c -s 'if length == 1 and (.[0] | type) == "array" then .[0]
                    else error("listing is not one JSON array") end' <<<"$out") || return 1
    n=$(jq length <<<"$out") || return 1
    [[ "$n" =~ ^[0-9]+$ ]] || return 1
    jq -c '.[] | select(.pull_request == null)
           | {number, first: ((.body // "") | split("\n") | .[0])}' <<<"$out" >>"$1" || return 1
    [ "$n" -eq 100 ] || break
    page=$((page + 1))
  done
}

# find_open FILE MARKER: lowest open issue number whose body starts with MARKER, or "".
find_open() { jq -r --arg m "$2" 'select(.first == $m) | .number' "$1" | sort -n | head -n 1; }

# create_issue TITLE BODY MARKER: prints the issue number. Re-lists before every re-send.
create_issue() {
  local i rc num seen
  for ((i = 1; ; i++)); do
    rc=0
    num=$(gh_try -X POST "repos/$REPO/issues" -f title="$1" -f body="$2" \
      -f "labels[]=$LABEL" --jq .number) || rc=$?
    [ "$rc" -ne 0 ] || { echo "$num"; return 0; }
    [ "$rc" -eq 1 ] && [ "$i" -lt "$ATTEMPTS" ] || return 1
    sleep "$((BACKOFF_S * i))"
    seen=$(mktemp)
    list_open "$seen" || { rm -f "$seen"; return 1; }
    num=$(find_open "$seen" "$3")
    rm -f "$seen"
    if [ -n "$num" ]; then
      echo "create returned an error but #$num now carries the marker; using it" >&2
      echo "$num"
      return 0
    fi
  done
}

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

rc=0
gh_retry "repos/$REPO/labels/$LABEL" --silent || rc=$?  # 404 -> create
if [ "$rc" -eq 2 ]; then
  gh_retry -X POST "repos/$REPO/labels" -f name="$LABEL" -f color=d93f0b \
    -f description="Opened by the sla-watch DQ investigator" --silent ||
    fail "could not create label $LABEL"
elif [ "$rc" -ne 0 ]; then
  fail "could not read label $LABEL"
fi

open=$(mktemp)
list_open "$open" || fail "could not list open issues; nothing posted"

for f in "${files[@]}"; do
  title=$(head -n 1 "$f")
  body=$(tail -n +2 "$f")
  marker=$(head -n 1 <<<"$body")
  num=$(find_open "$open" "$marker")
  if [ -n "$num" ]; then
    gh_retry -X POST "repos/$REPO/issues/$num/comments" -f body="$body" --silent ||
      fail "could not comment on #$num"
    echo "$(basename "$f"): commented on #$num"
  else
    num=$(create_issue "$title" "$body" "$marker") || fail "could not open an issue for $(basename "$f")"
    echo "$(basename "$f"): opened #$num"
  fi
done
