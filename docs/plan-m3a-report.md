# M3a plan — static report (`sla-watch report`)

> **Status: reviewed 2026-12-08 and revised; as-built decisions are D31–D38 in
> [DECISIONS.md](DECISIONS.md).** Main changes: gate requires every check and a check
> newer than the marts; stale mode re-renders from `report.json` instead of splicing
> HTML; no placeholder without `--bootstrap`; lags measured to the published batch;
> exit 3 when stale; agency overview cut; board-grouped tables.

M3 is split: **M3a** (this) builds the report generator offline and tested; **M3b** adds
the daily scheduled workflow, Pages deploy, release-asset state and backfill workflow.

## Goal
Turn the marts into a static site a district manager or reporter can read, and that a
machine can poll: `index.html`, `degradation.csv`, `closure_weekly.csv`, `status.json`.
Write-audit-publish: a fresh report is produced only when the DQ suite let the latest
incremental run through; otherwise the previously published site is kept and marked stale.

## CLI
`sla-watch report --out DIR [--previous DIR] [--as-of UTC]`

1. Gate (read from SQLite, single source of truth — no flag a workflow could forget):
   the latest incremental batch must be `succeeded`, marts built after it, and
   `dq_results` for that run must exist with no `fail`/`error`. Reuses `dq._preconditions`.
2. **publish mode** (gate open): render all four files into `--out` from the marts.
3. **stale mode** (gate closed): copy `--previous` (the currently deployed site) into
   `--out`, insert a staleness banner between `<!--banner:start-->`/`<!--banner:end-->`
   markers in `index.html` (replace, so repeated failures don't stack banners) and rewrite
   `status.json` with `stale: true`, the blocked run id and failing check ids, keeping
   the previous `last_updated`. Without `--previous`, write a placeholder page + status.
   Exit code is 0 in both modes; `check` already failed the job.

## Content
- Header: last updated (NY local), source lag, pipeline lag, DQ summary row.
- "Falling behind" table: `mart_degradation` rows with status `degraded`, sorted by
  `drop_pp` desc, then key; count of `ok` / `insufficient_data`.
- Agency overview: per agency, pooled `pct_7d` for the latest 6 mature weeks (weighted by
  requests; plain numbers, no JS, no chart library).
- Method note (cohort metric, exclusions, thresholds) + links to the CSVs.

## status.json
`schema_version, stale, last_updated (UTC of the last fresh publish), generated_at,
checked_run_id, source_lag_hours, pipeline_lag_hours, rows {fct, degraded, ...},
dq {check_id: status}, blocked_by []`.
- source lag = as_of − max(`source_updated_at`); pipeline lag = as_of − `finished_at`
  of the checked incremental batch. A consumer computes staleness as now − last_updated.

## Safety / determinism
- Every value HTML-escaped (data is public user input, site is public).
- CSV formula injection: cells starting with `= + - @` (or tab/CR) prefixed with `'`.
- Output is a pure function of (DB, as_of): sorted rows, fixed float formatting, so a
  rerun is byte-identical and Pages only changes when data changes.
- Files written to a temp dir then moved into `--out` (no half-written site).

## Tests
- Unit: CSV escaping, banner replace idempotence, number formatting, lag maths.
- Integration (real flow via fake SODA): history → extract-load → transform → check →
  report: exact degraded rows in CSV, status.json fields, malicious complaint type is
  escaped; rerun → identical bytes; injected bad batch → stale mode keeps previous CSV
  bytes, banner present once after two failed runs, status stale with `contract` listed;
  no `dq_results` for the run → stale (check skipped = blocked).
