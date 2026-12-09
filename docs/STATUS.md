# Status

**Next action:** live-verify M4 on the next pipeline run: the investigator should explain
the live `bad_close_rate` warn (+31.15 pp on 2026-12-09 UTC) in an issue labelled
`dq-investigator`; then the runner adds a diagnosis comment. Pages deploy still waits on
Asal (Gmail 1a25706f36d3da9b). After that: M5.

| Milestone | State | Proves criteria | Tests |
|---|---|---|---|
| M0 design, decisions, skeleton, CI | done | 7 (partial) | `ci.yml` |
| M1 extract + idempotent load + state | done; live-verified 2026-11-11 | 1, 2, 3, 5 | `tests/unit/test_soda_retry.py`, `tests/integration/test_extract_load_flow.py` |
| M2a facts + weekly cohort mart, close quality, DST-safe durations | done; pushed 2026-12-07, CI green | 2 (transform part) | `tests/unit/test_transform_rules.py`, `tests/integration/test_transform_flow.py` |
| M2b degradation mart | done; pushed 2026-12-07, CI green | 4 (partial) | `tests/unit/test_transform_rules.py`, `tests/integration/test_degradation_flow.py` |
| M2c DQ suite (`check`), source count at extract | done 2026-12-07 | 4 (check fails on injected bad batch) | `tests/unit/test_dq_rules.py`, `tests/integration/test_dq_flow.py` |
| M3a `report`: HTML + CSVs + status.json, DQ gate, stale mode | done 2026-12-08 | 4 (report not republished, stale banner), 6 (lag fields) | `tests/unit/test_report_helpers.py`, `tests/integration/test_report_flow.py` |
| M3b Pages, scheduled pipeline, release-asset state, backfill workflow | pipeline live 2026-12-09 UTC (bootstrap + incremental green); deploy waits on Pages | 3, 6 | `tests/unit/test_state_names.py`, `tests/integration/test_state_flow.py`, `pipeline.yml` |
| M3c sliced extract (7-day slices, watermark after all slices) | done; live-verified 2026-12-09 UTC | 1, 3 (live window) | `tests/unit/test_model_and_helpers.py`, `tests/integration/test_extract_load_flow.py` |
| M4 investigator: evidence bundle, 3 rules, issues job | built 2026-12-09; live run pending | 4 (bundle + issue body) | `tests/unit/test_investigate_rules.py`, `tests/integration/test_investigate_flow.py` |
| M5 delete reconciliation, README, fresh-checkout verification | todo | 7 | — |

## Live verification log
- 2026-11-11 run 43066933475: FAILED, HTTP 400 "Star selection" → fixed in 93a61ba
  (explicit column projection + regression test).
- 2026-11-11 run 43067207185: 2-day window, 10,809 rows loaded, 0 quarantined; rerun
  inserted 0 / unchanged 10,809, identical content checksum. `:updated_at` literals with
  `Z` accepted. Source refreshes in bulk (all rows share a narrow `:updated_at` band), so
  the 2h overlap re-reads the latest daily batch: correct, costs ~10s.

- 2026-12-07 run 47956928577 (334b7ad): 2-day window, 10,959 rows, 0 quarantined; rerun
  unchanged 10,959. Transform: 10,765 ok, 192 instant_close, 2 close_before_create.
  `check` exit 0: completeness pass (SODA `count(*) AS n` accepted, 0 missing), contract
  pass, freshness pass (update lag 22.3h), volume/new types/bad close skipped (history
  < 28 days, as designed).

- 2026-12-08 run 48134314955 (pipeline, bootstrap, fc5e77a): 90-day first page timed
  out 6x → extract failed; pack refused the watermark-less DB (D42, nothing uploaded);
  report exit 3 placeholder; deploy 404 (Pages not enabled). Safety rails behaved.
- 2026-12-08 run 48135810713 (live-smoke, 14 days): 141,976 rows after 503/timeout
  retries; rerun re-read 90,444, unchanged, same checksum; check not blocked.
- 2026-12-08 run 48136776735 (live-smoke, 45 days): first page failed (timeouts, 503).
- 2026-12-09 UTC run 48198729934 (pipeline, bootstrap, a13f56b): 13 slices of 55k–84k
  rows, 10–85 s each, 0 retries; 987,750 rows inserted, 0 quarantined; watermark
  2026-12-08T02:35:51.449Z. Checks: completeness pass (0 missing), contract, freshness
  (22.3h), volume pass; bad_close_rate warn (31.15). Report exit 0; state snapshot
  684 MB raw / 159 MB gz uploaded; deploy 404 (Pages not enabled).
- 2026-12-09 UTC run 48200412556 (pipeline, incremental on the restored snapshot): 13
  slices in ~63 s, 1 retry; 117,518 re-read, all unchanged; watermark unchanged (no new
  source refresh yet); all checks as above; report exit 0; deploy 404.

## M2a notes
- Ambiguous fall-back hour (01:00-01:59 on the first Sunday of November): read as the
  first occurrence (EDT); a close time is re-read as EST only if EDT would put it before
  creation. Covered by fixture 63000002 and a unit test.
- Rows whose newer version was quarantined stay in `fct_requests` with
  `stale_quarantined=1` and count only in `excluded_rows`.
- `pct_Nd` is NULL until the whole created-week cohort is N days old (D5).

## M2b notes
- `mart_degradation` (D21): latest week mature for 7 days vs the pooled 4 weeks before
  it; `degraded` at a drop of ≥ 10 percentage points with ≥ 30 requests on both sides,
  otherwise `ok` or `insufficient_data`. Percent values (0-100), unlike the 0-1 fractions
  in `mart_closure_weekly`.

## M2c notes
- `sla-watch check [--as-of]` checks the latest incremental batch's run; exit 1 when any
  check is `fail`/`error`; writes a table to `$GITHUB_STEP_SUMMARY` when set.
- Checks: run_state, completeness (fail), contract (fail), freshness, volume,
  new_complaint_types, bad_close_rate (warn). Thresholds are constants at the top of
  `dq.py`.
- Old state DBs are migrated in place on connect (3 new `batches` columns).

## M3a notes
- `sla-watch report --out DIR [--previous DIR] [--bootstrap] [--as-of]`; exit 0 published,
  3 stale (previous site re-rendered with a banner), 2 refused (gate closed, no usable
  previous site, no `--bootstrap`). Plan: [plan-m3a-report.md](plan-m3a-report.md); D31–D38.
- `report.json` in the site is the render input for the next stale run; keep it deployed.

## M3b notes
- `pipeline.yml`: gate (main only; 12:47 catch-up is a no-op if today's snapshot exists)
  → pipeline (restore → [backfill] → extract-load → transform → check → export stored
  site → report `--save-site` → upload Pages artifact → save state → Verdict) → deploy
  (report exit 0/3). Plan: [plan-m3b-pipeline.md](plan-m3b-pipeline.md); D39–D47.
- First run: dispatch with `bootstrap=true` (creates release `state`; refused once any
  snapshot exists). Backfill: dispatch with `backfill_start`/`backfill_end` (≤ 400 days).
- Corrupt newest snapshot → run fails loudly (D44): delete that pair from release `state`
  and rerun.
- State logic is offline-tested; `state.sh` was exercised against a fake `gh` (missing
  release, bootstrap, refused empty pack, 7 save cycles pruned to 5, race guard, tampered
  snapshot).

## M3c notes
- Every extract reads `SLICE_DAYS = 7` created_date slices (13 for the 90-day window); the
  last incremental slice is open-ended. One batch row per run. Plan:
  [plan-m3c-sliced-extract.md](plan-m3c-sliced-extract.md); D48–D50.
- Watermark = `max(old, min(max key read, run start))` after all slices; a failed run
  leaves it unchanged and the rerun re-reads every slice (idempotent).

## M4 notes
- `sla-watch investigate --out DIR [--run-id ID]` (read-only; exit 0, or 1 if the DB is
  unreadable) writes `investigation.json` and `issue-<check>.md` (line 1 title, body
  starts with `<!-- sla-watch check=<id> -->`). Plan:
  [plan-m4-investigator.md](plan-m4-investigator.md); D51–D57.
- Pipeline: runs after Save state only when `check` ran; uploads artifact
  `investigation`; job `issues` (only `issues: write`) runs `.github/scripts/issues.sh`.
  Issues are closed by hand or by the runner after diagnosis; a new run comments on the
  open one.
- `issues.sh` was exercised against a fake `gh`: comment on the lowest matching open bot
  issue, PRs and non-first-line markers ignored, create otherwise, a failed listing or a
  bad marker aborts before any post.

## Known risks / open questions
- Pages not yet enabled (Asal); until then the deploy job fails while state still saves.
- Row retention beyond the window and cron keepalive deferred to M5 (D47).
- `SODA_APP_TOKEN` repository secret not yet set (optional; needed before daily schedule).
