# Plan M5g: cron keepalive (D18, DESIGN §7 "Free-tier upkeep")

## Problem
GitHub disables `schedule` triggers in a public repo after 60 days without repository
activity. Today the runner's daily commits keep the repo active, but once the project is
complete commits stop and, ~60 days later, the daily pipeline silently stops running.
D18 promised a keepalive; D47 deferred it to M5. This is the last open "Known risk" that
can be closed without Asal.

## Design
- `.github/scripts/keepalive.sh` (bash + `gh api`, same style as `pages-enabled.sh`):
  (Original draft, superseded by the review below: read the last commit date, call
  `PUT repos/{repo}/actions/workflows/pipeline.yml/enable` only when it was >= 45 days
  old, fail red on any enable error.)
  - gh's error JSON body on stdout is never captured (D69 lesson).
- New job `keepalive` in `pipeline.yml`, runs whether or not the gate skipped the pipeline, `permissions: actions: write, contents:
  read`, 5-minute timeout, sparse checkout of `.github/scripts`.
- No new third-party action (scope and supply chain), no dummy commits (would pollute
  history and need `contents: write` in a new job).

## Tests
`tests/integration/test_keepalive_script.py`: the real script against a stub `gh`:
see "As built" below. actionlint/shellcheck in CI cover the workflow change.

## Cost
Two API calls per run with the job token; ~10 s of free Actions minutes. $0.

## Review (2026-12-11) and what changed
Reviewer (reliability, complexity, cost) must-fixes, all taken:
- GitHub documents only "no repository activity in 60 days"; that `PUT .../enable` on an
  active workflow resets the timer is what keepalive actions rely on, not a documented
  guarantee → recorded as an assumption in D71, with the fallback (GitHub's warning email
  to the owner, manual re-enable, the runner watching `actions/runs?event=schedule`).
- Age check and `KEEPALIVE_DAYS` dropped: after day 45 it would fire every day anyway, and
  "last commit" is only a guess at GitHub's notion of activity. Enable on every run.
- Transient errors (5xx, 429, network) retried and end in a `::warning`, exit 0, so one
  flaky call cannot turn a day red; only other 4xx (permission/path bugs) fail the job.
- Should-fix taken: no `needs: gate` (a crashed gate must not stop the keepalive);
  `if: github.ref == 'refs/heads/main'` instead. Two calls a day (both crons), harmless.

As built: `.github/scripts/keepalive.sh`, job `keepalive` in `pipeline.yml`,
`tests/integration/test_keepalive_script.py` (8 cases, real script vs stub `gh`).
