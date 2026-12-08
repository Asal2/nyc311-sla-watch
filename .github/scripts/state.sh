#!/usr/bin/env bash
# Moves warehouse snapshots between the runner and the "state" release (D10, D39-D47).
# All decisions (which snapshot is newest, what to prune, is it intact) live in
# `sla-watch state ...` and are unit-tested; this script only lists, downloads and uploads.
#
#   state.sh has-today   exit 0 if a complete snapshot from today (UTC) exists
#   state.sh restore     install the newest verified snapshot at $SLA_DB_PATH
#                        (BOOTSTRAP=true: start empty; refused if any snapshot exists)
#   state.sh save        pack, upload (.gz first, .sha256 last), prune to $KEEP_SNAPSHOTS
set -euo pipefail

REPO="${GITHUB_REPOSITORY:?}"
TAG="${STATE_TAG:-state}"
KEEP="${KEEP_SNAPSHOTS:-5}"
WORK="${RUNNER_TEMP:-/tmp}/state-assets"
mkdir -p "$WORK"

cli() { python -m sla_watch.cli "$@"; }
fail() { echo "::error::$*"; exit 1; }

release_id() {  # prints the id, nothing if the release does not exist; dies on other errors
  local out
  if out=$(gh api "repos/$REPO/releases/tags/$TAG" --jq .id 2>&1); then
    echo "$out"
  elif grep -q "HTTP 404" <<<"$out"; then
    return 0
  else
    fail "cannot read release '$TAG': $out"
  fi
}

list_assets() {  # names of completely uploaded assets, every page (R4-4)
  local id page=1 out
  id=$(release_id)
  [ -n "$id" ] || return 0
  while :; do
    out=$(gh api "repos/$REPO/releases/$id/assets?per_page=100&page=$page" \
      --jq '.[] | select(.state == "uploaded") | .name')
    [ -n "$out" ] || break
    printf '%s\n' "$out"
    page=$((page + 1))
  done
}

newest() { cli state pick | jq -r '.newest // empty'; }

has_today() {
  local names
  names=$(list_assets)  # captured first: grep -q closing a pipe early trips pipefail
  grep -q "^state-$(date -u +%Y%m%d)T[0-9]*Z-.*\.db\.gz\.sha256$" <<<"$names"
}

restore() {
  local names snap
  names=$(list_assets)
  if [ "${BOOTSTRAP:-false}" = "true" ]; then
    if grep -q '^state-' <<<"$names"; then
      fail "bootstrap refused: snapshots already exist in release '$TAG' (R4-1)"
    fi
    if [ -z "$(release_id)" ]; then
      gh release create "$TAG" --prerelease --latest=false --title "Pipeline state" \
        --notes "SQLite snapshots of the pipeline warehouse. Managed by pipeline.yml; do not edit."
    fi
    echo "none" >"$WORK/started_from"
    echo "Bootstrap: starting from an empty warehouse."
    return 0
  fi
  snap=$(newest <<<"$names")
  [ -n "$snap" ] || fail "no snapshot in release '$TAG'. For the very first run dispatch with bootstrap=true."
  gh release download "$TAG" --dir "$WORK" --pattern "$snap" --pattern "$snap.sha256" --clobber
  cli state restore --gz "$WORK/$snap" --sha "$WORK/$snap.sha256" || fail "snapshot $snap is not usable"
  rm -f "$WORK/$snap"
  echo "$snap" >"$WORK/started_from"
  echo "Restored $snap"
}

save() {
  local started out name current
  started=$(cat "$WORK/started_from")
  out="$WORK/new"
  rm -rf "$out"
  mkdir -p "$out"
  name=$(cli state pack --out "$out" | tail -n 1) || fail "pack refused (see log above); nothing uploaded"
  current=$(list_assets | newest)
  if [ "${current:-none}" != "$started" ]; then
    fail "newest snapshot changed during this run ($started -> ${current:-none}); not uploading"
  fi
  gh release upload "$TAG" "$out/$name"
  gh release upload "$TAG" "$out/$name.sha256"  # last: the pair is visible only when complete
  current=$(list_assets)
  grep -qx "$name.sha256" <<<"$current" || fail "uploaded snapshot $name is not listed as complete"
  cli state pick --keep "$KEEP" --protect "$started" <<<"$current" | jq -r '.delete[]' |
    while read -r old; do
      gh release delete-asset "$TAG" "$old" --yes
    done
  {
    echo "### State"
    echo "Saved \`$name\` ($(stat -c %s "$out/$name") bytes gz); started from \`$started\`."
  } >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
}

case "${1:-}" in
  has-today) has_today ;;
  restore) restore ;;
  save) save ;;
  *) fail "usage: state.sh has-today|restore|save" ;;
esac
