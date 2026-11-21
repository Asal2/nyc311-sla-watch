# Status

**Next action:** finish M2 with the DQ suite (`sla-watch check`, warn/fail levels:
completeness and schema drift fail; same-weekday volume, new complaint types and bad-close
rate per agency warn). `fct_requests`, `mart_closure_weekly` (M2a) and `mart_degradation`
(M2b) are done. Also: write run summaries to `$GITHUB_STEP_SUMMARY` (artifact downloads are
blocked from the runner workspace) and bump actions to Node 24 versions.

| Milestone | State | Proves criteria | Tests |
|---|---|---|---|
| M0 design, decisions, skeleton, CI | done | 7 (partial) | `ci.yml` |
| M1 extract + idempotent load + state | done; live-verified 2026-11-11 | 1, 2, 3, 5 | `tests/unit/test_soda_retry.py`, `tests/integration/test_extract_load_flow.py` |
| M2a facts + weekly cohort mart, close quality, DST-safe durations | done (local, 2026-11-20) | 2 (transform part) | `tests/unit/test_transform_rules.py`, `tests/integration/test_transform_flow.py` |
| M2b degradation mart | done (local, 2026-11-20) | 4 (partial) | `tests/unit/test_transform_rules.py`, `tests/integration/test_degradation_flow.py` |
| M2c DQ suite (`check`) | todo | 4 (partial) | — |
| M3 report, Pages, scheduled pipeline, release-asset state, backfill workflow | todo | 6 | — |
| M4 investigator | todo | 4 | — |
| M5 delete reconciliation, README, fresh-checkout verification | todo | 7 | — |

## Live verification log
- 2026-11-11 run 43066933475: FAILED, HTTP 400 "Star selection" → fixed in 93a61ba
  (explicit column projection + regression test).
- 2026-11-11 run 43067207185: 2-day window, 10,809 rows loaded, 0 quarantined; rerun
  inserted 0 / unchanged 10,809, identical content checksum. `:updated_at` literals with
  `Z` accepted. Source refreshes in bulk (all rows share a narrow `:updated_at` band), so
  the 2h overlap re-reads the latest daily batch: correct, costs ~10s.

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

## Known risks / open questions
- `SODA_APP_TOKEN` repository secret not yet set (optional; needed before daily schedule).
