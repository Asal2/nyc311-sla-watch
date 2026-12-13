# M2c plan — data-quality suite (`sla-watch check`)

> **Status: v1 below was reviewed on 2026-12-07 and revised; the as-built design is
> D22–D30 in [DECISIONS.md](DECISIONS.md) and `src/sla_watch/dq.py`.** Main changes:
> source count captured at extract time, quarantined keys count as landed, freshness is
> warn-only, volume uses D-2 + median, per-agency bad-close baselines, an `error` status
> that blocks publishing, `null_location` cut.

Goal: after `extract-load` + `transform`, decide whether today's data is fit to publish
(write-audit-publish). `check` exits 1 on any `fail`; M3 will skip publishing on exit 1
and M4's investigator reads the stored results as its evidence.

## Checks (v1 of the plan)

| id | level | rule | why |
|---|---|---|---|
| completeness | fail | SODA `count(*)` for `created_date >= window_start` vs non-deleted landed rows in the same window. fail if landed < source by > 1 %; warn > 0.1 %. Landed > source (deletes at source) → warn. | silent truncation (D16) |
| contract | fail | quarantine share of the latest batch > 1 % (fail) / > 0 (warn) | schema/format drift shows up as validation failures; the explicit `$select` already turns a dropped column into HTTP 400 |
| freshness | fail | source lag = now − max(`source_updated_at`): warn > 26 h, fail > 72 h | stalled upstream |
| volume | warn | requests created on the latest complete NY-local day vs mean of the same weekday over the 4 prior weeks: warn outside 50 %–200 %. `skipped` if < 2 baseline days. | storms/holidays are real, so warn only (D16) |
| new_complaint_types | warn | complaint types created on the latest complete day that never appear in the prior 28 days (D72, 2026-12-12: prior 84 days) | taxonomy changes break marts |
| bad_close_rate | warn | per agency with ≥ 30 closed rows in window, share of non-`ok` close_quality > 20 % | agency data-entry problems (D6) |
| null_location | warn | share of `Unspecified` community board > 10 % | report grain depends on it |

## Storage / outputs
- Table `dq_results(run_id, checked_at, check_id, level, status, observed, threshold, details_json)`,
  PK (run_id, check_id). Append-only history: lets the investigator compare with earlier runs.
- CLI `sla-watch check [--as-of]`: JSON log per check, exit 1 when any `fail`.
- If `$GITHUB_STEP_SUMMARY` is set, append a Markdown table (artifact downloads are blocked
  from the runner workspace, so job summaries are how results are read).
- Checks are pure functions over the SQLite connection (plus one injected
  `source_count` callable for completeness) → unit-testable without HTTP.

## Tests
- Unit: each rule's thresholds (pass/warn/fail/skipped boundaries).
- Integration (real flow through fake SODA): known good batch → all pass, exit 0; injected bad
  batch (rows with invalid `created_date` → quarantine 5 %) → `contract` fails, exit 1;
  fake source reports more rows than landed → `completeness` fails; rerunning `check`
  with the same run id is idempotent (one row per check).
