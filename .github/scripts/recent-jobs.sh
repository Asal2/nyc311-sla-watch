#!/usr/bin/env bash
# Prints the jobs of completed pipeline.yml runs on main created since yesterday (UTC),
# one JSON object per line: {"run_id","name","conclusion","completed_at"}.
# The gate pipes this into `python3 -m sla_watch.catchup` (D68). Any API error exits
# non-zero, and the gate then runs the catch-up anyway.
set -euo pipefail

REPO="${GITHUB_REPOSITORY:?}"
since=$(date -u -d yesterday +%Y-%m-%d)
ids=$(gh api "repos/$REPO/actions/workflows/pipeline.yml/runs?branch=main&status=completed&created=%3E%3D$since&per_page=50" \
  --jq '.workflow_runs[].id')
for id in $ids; do
  gh api "repos/$REPO/actions/runs/$id/jobs?filter=latest&per_page=100" \
    --jq '.jobs[] | {run_id, name, conclusion, completed_at}'
done
