#!/usr/bin/env bash
# Writes `enabled=true|false` to $GITHUB_OUTPUT: should the deploy job publish to Pages (D70)?
# HTTP 404 from the Pages API means Pages is not enabled for the repo: skip deploy with a
# notice, so the run reflects the data, not a setting only the owner can change.
# Any other error fails open (enabled=true): the deploy step then runs and reports the real
# problem. Needs GH_TOKEN with `pages: read` (the deploy job has `pages: write`).
set -uo pipefail
repo=${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is not set}
out=${GITHUB_OUTPUT:?GITHUB_OUTPUT is not set}

# gh prints the error JSON body on stdout (see D69); keep only stderr.
if err=$(gh api "repos/$repo/pages" --silent 2>&1 >/dev/null); then
  enabled=true
elif [[ $err == *"HTTP 404"* ]]; then
  enabled=false
  echo "::notice title=Pages not enabled::GitHub Pages is off for $repo; the report was built but not published. Enable it under Settings > Pages > Source: GitHub Actions."
else
  enabled=true
  err=${err//$'\n'/ }  # an annotation ends at the first newline
  echo "::warning title=Pages check failed::could not read the Pages settings ($err); trying to deploy anyway"
fi
echo "enabled=$enabled" >>"$out"
echo "pages enabled: $enabled"
