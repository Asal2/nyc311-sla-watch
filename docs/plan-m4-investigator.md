# Plan M4 — DQ investigator

> **Review outcome (D51–D57):** cut the `plan` subcommand and the update/skip/close
> issue state machine (a separate `issues` job only creates or comments); one drill-down
> (`bad_close_rate`, with rate-based contributions and a recompute guard); three rules;
> no run history; investigate is read-only, runs after Save state and only when `check`
> ran; one `safe()` for all untrusted text. Sections below are the plan as reviewed.

## Problem
`check` stores a verdict and a small evidence dict per check in `dq_results`, but nobody
turns a `warn`/`fail`/`error` into something an engineer can act on. The live run on
2026-12-09 UTC warned `bad_close_rate` at +31.15 pp and nothing told us which agency,
which close-quality flag, or which complaint type drove it. Criterion 4 also requires
"evidence bundle written, investigator produces an issue body" for an injected bad batch.

## Scope (M4)
1. `sla-watch investigate --out DIR [--as-of]` (offline, reads only SQLite):
   - Picks the latest checked run (`dq_results` for the latest incremental batch's run).
   - For every check whose status is `warn`, `fail` or `error` builds an **evidence
     bundle**: the stored `details`, thresholds, the last 7 checked runs' status/observed
     for that check (history from `dq_results`), and a per-check **drill-down** query:
     - `bad_close_rate`: for each flagged agency, recent vs baseline rows per
       `close_quality` flag and the top 5 complaint types by contribution to the rise
       (Δ bad rows over recent rows).
     - `volume`: per-agency counts for the day vs median (already in details) + per
       complaint type for the top delta agency.
     - `contract`: top quarantine reasons + 3 sample payloads' *field names* only.
     - `completeness`: source vs landed per created day in the window (landed side only;
       the source side is a single count).
     - `freshness`, `new_complaint_types`, `run_state`, `error`: details only.
   - Applies **rule-based hypotheses** (ordered, each with the evidence that fired it):
     - bad_close_rate: one flag ≥ 70 % of the rise → "<flag> spike"; one complaint type
       ≥ 60 % of the rise → "process change in <type>" (e.g. bulk administrative closes);
       rise driven by `instant_close` in a type that never closed instantly before →
       "new auto-close rule".
     - volume: ratio < 0.1 → "source outage / partial publish"; one agency ≥ 60 % of the
       delta → "agency-specific outage or spike".
     - contract: one reason ≥ 80 % of quarantined rows → "schema/format change: <reason>".
     - completeness: missing > 0 with batch rows_fetched < source → "extract ended
       early"; landed > source → "deletes at source not reconciled (M5)".
     - freshness: update lag high, created lag ok → "bulk refresh late"; both high →
       "source stalled".
     - error / run_state: "pipeline defect, see logs of run <run_id>".
     - Fallback: "no rule matched; see evidence".
   - Writes `DIR/investigation.json` (all bundles) and `DIR/issue-<check_id>.md` (issue
     title on line 1, body after). The body has a hidden marker
     `<!-- sla-watch check=<id> run=<run_id> -->`. Untrusted source text (agency,
     complaint type) is rendered inside code spans with backticks stripped and `@`
     neutralised, so it cannot mention users or inject links. Aggregates + public
     unique_keys only.
   - Exit 0 always unless the DB is unreadable (investigating must never change the
     pipeline verdict).
2. `sla-watch investigate plan --open-issues FILE` (offline, pure): input = JSON list of
   open issues with label `dq-investigator` (number, body); output = JSON actions:
   `create` (no open issue for the check), `update` (open issue for the check but a
   different run marker → PATCH body + short comment *only when status changed*),
   `skip` (same run marker — rerun of the same job), `close` (open issue for a check that
   is now `pass`/`skipped` → comment + close). Unit-tested.
3. `.github/scripts/issues.sh`: lists open issues with the label via REST (all pages),
   calls `plan`, executes the actions with `gh api`. Runs in the pipeline job after
   `check` with `if: !cancelled() && restore succeeded`; step is `continue-on-error` so
   GitHub API trouble never blocks state save or deploy. Pipeline job gains
   `issues: write`. Label `dq-investigator` created if missing.
4. Step summary: investigate appends the hypotheses table to `$GITHUB_STEP_SUMMARY`.
5. Fix: `dq_check` log `level` collides with the JSON log level semantic → rename to
   `severity` (open item from 2026-12-08).
6. Optional LLM rewrite (DESIGN §Agentic AI): **cut**. GitHub Models is retired and no
   free endpoint is reachable from Actions; the Claude runner reads open
   `dq-investigator` issues on its scheduled runs and adds a diagnosis comment instead
   ($0, existing subscription).

## Tests
- Unit: every hypothesis rule boundary; `plan` actions (create / update / skip / close,
  status-change comment only, unrelated issues ignored, malformed body ignored);
  markdown escaping of hostile agency/type strings.
- Integration (real flow, fake SODA, extends the DQ test history): clean run →
  investigate writes no issue files; injected bad batch → `contract` fail → bundle +
  `issue-contract.md` with the "schema/format change" hypothesis; a bad-close spike
  (one agency's one type closes instantly in the last 7 days) → `bad_close_rate` warn →
  hypothesis names that agency, `instant_close` and the type; rerun investigate on the
  same DB → identical files (idempotent, deterministic).

## Not in M4
Delete reconciliation, README, retention (M5).
