#!/usr/bin/env bash
# Keeps the daily cron alive (D18, D71). GitHub disables `schedule` triggers in a public
# repo after 60 days without repository activity; once the project is finished, commits
# stop. Every run re-enables pipeline.yml through the REST API, which is what the common
# keepalive actions rely on to reset the timer (undocumented by GitHub: see D71).
#
# Needs GH_TOKEN with `actions: write`. Exit codes:
#   0  enabled, or a transient error (5xx, 429, network) outlasted the retries: a
#      `::warning`, because the next run tries again and one flaky call must not turn the
#      day red (criterion 6).
#   1  permanent error (other 4xx: missing permission, wrong path): `::error`; it will not
#      fix itself and the cron dies unattended within 60 days.
set -uo pipefail
repo=${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is not set}
workflow=${KEEPALIVE_WORKFLOW:-pipeline.yml}
attempts=${GH_ATTEMPTS:-4}
backoff_s=${GH_BACKOFF_S:-5}
path="repos/$repo/actions/workflows/$workflow/enable"

for ((i = 1; ; i++)); do
  # gh prints the error JSON body on stdout (D69); keep only stderr.
  if err=$(gh api -X PUT "$path" --silent 2>&1 >/dev/null); then
    echo "keepalive: re-enabled $workflow (resets the 60-day inactivity timer)"
    exit 0
  fi
  err=${err//$'\n'/ }  # an annotation ends at the first newline
  if [[ $err =~ HTTP\ 4[0-9][0-9] && $err != *"HTTP 429"* ]]; then
    echo "::error title=Cron keepalive failed::could not re-enable $workflow ($err). Without it GitHub disables the daily schedule after 60 days without commits. Check the job's actions: write permission."
    exit 1
  fi
  if [ "$i" -ge "$attempts" ]; then
    echo "::warning title=Cron keepalive skipped::transient GitHub API error after $i attempts ($err); the next run tries again"
    exit 0
  fi
  echo "transient GitHub API error (attempt $i/$attempts), retrying in $((backoff_s * i)) s" >&2
  sleep "$((backoff_s * i))"
done
