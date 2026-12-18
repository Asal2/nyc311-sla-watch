# Status

**Project complete (2026-12-12):** all 7 completion criteria are met. Criterion 6's day 3
was the 12-12 06:17 cron (run 49032351970, fired 22:07 UTC, all 5 jobs green, lag 0 h).
The fresh clone of c48f99c passed `make setup lint typecheck test-unit test-integration demo`
with 138 unit and 75 integration tests. **Next action (maintenance only):** check that
the daily cron keeps firing and `keepalive` stays green. D72 is live-verified (run
49047684258) and #7 is closed. The bad_close_rate warning is now tracked in #8
(#1 was closed by accident on 12-16, see the runner check below). #8 stays open until the
28-day baseline has absorbed the DOB change (~2027-01-06): it is flat (24–29 pp), but the
check still warns, so closing it now would only make the next run open a new issue
(`issues.sh` comments on open issues only). #9 (DOT "Leaning Bar", a rare known type
outside the 84-day lookback, diagnosed 2026-12-18) closes after the next passing
new_complaint_types run. Pages waits on Asal (Gmail 1a25706f36d3da9b).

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
| M4 investigator: evidence bundle, 3 rules, issues job | done; live-verified 2026-12-09 (issues #1–#3) | 4 (bundle + issue body) | `tests/unit/test_investigate_rules.py`, `tests/integration/test_investigate_flow.py` |
| M5a daily delete reconciliation (count diff + key re-check), Monday-aligned retention, backfill limited to the window | done; live-verified 2026-12-09 (run 48377982058) | D8, 2 (deletes), 3 | `tests/unit/test_reconcile_rules.py`, `tests/integration/test_reconcile_flow.py` |
| M5b README + diagram + example output, `docs/OPERATIONS.md`, offline `make demo` (real CLI vs fake API), fresh-checkout verification | done 2026-12-09 | 1, 7 | `tests/integration/test_demo.py` |
| M5c incident hardening: `probe` command + workflow (D66), slice-end confirmation in the pager (D67) | done 2026-12-10 | 1, 6 | `tests/unit/test_probe.py`, `tests/unit/test_soda_retry.py`, `tests/integration/test_extract_load_flow.py` |
| M5d catch-up gate: skip only after a green pipeline job in the last 12 h (D68) | done 2026-12-10 | 6 | `tests/unit/test_catchup.py`, CI step on `/usr/bin/python3 -S` |
| M5e `issues.sh` survives transient GitHub API errors; never re-sends a create blindly (D69) | done 2026-12-11 | 4, 6 | `tests/integration/test_issues_script.py` (real script vs `tests/fake_gh.py`) |
| M5f deploy needs a report and skips with a notice while Pages is off (D70) | done 2026-12-11 | 6 (run status reflects data) | `tests/integration/test_pages_script.py` (real script vs stub `gh`) |
| M5g cron keepalive: every run re-enables `pipeline.yml` via the API (D71) | done 2026-12-11 | 6 (schedule survives after commits stop) | `tests/integration/test_keepalive_script.py` (real script vs stub `gh`) |
| M5h `new_complaint_types` fixed 84-day lookback (D72, issue #7) | done 2026-12-12 | 4 (warnings carry news) | `tests/integration/test_dq_flow.py` |

## Completion criteria (DESIGN §6), verified from a fresh clone of the M5b commit on 2026-12-09

| # | Criterion | State | Evidence |
|---|---|---|---|
| 1 | fresh clone: `make setup && make test`, no network for tests | met | setup + 104 unit / 50 integration pass in a fresh clone |
| 2 | exact rows, replay adds 0, updates without duplicate keys, older batch ignored | met | `test_extract_load_flow.py`; demo re-run keeps rows + checksum |
| 3 | backfill twice → identical checksum, watermark unmoved | met | `test_extract_load_flow.py`, `test_state_flow.py` |
| 4 | bad batch → check fails, stale banner, evidence, issue body | met | `test_dq_flow.py`, `test_report_flow.py`, `test_investigate_flow.py` |
| 5 | retries: 429 + Retry-After, 5xx, timeouts, 4xx | met | `test_soda_retry.py` |
| 6 | 3 consecutive green scheduled days, pipeline lag < 26 h | **met 2026-12-12** (days 12-10, 12-11, 12-12) | 2026-12-09 scheduled: pipeline green (lag 0 h); 2026-12-10 03:39 UTC scheduled: completeness fail (#4), count restarts; **day 1:** 2026-12-10 06:17 cron (run 48664293316, 22:37 UTC) pipeline green, lag 0 h; 12-10 catch-up (run 48726161463) skipped correctly; from D70 deploy skips (green) while Pages is off; **day 2:** 2026-12-11 dispatch run 48850354409 green, lag 0 h; 12-11 06:17 cron run 48897824903 (23:26 UTC) green, lag 0 h; 12-11 12:47 catch-up (run 48940024755, 06:09 UTC 12-12) skipped correctly (green run 48897824903 < 12 h old), keepalive green; **day 3:** 2026-12-12 06:17 cron run 49032351970 (22:07 UTC) all 5 jobs green, lag 0 h |
| 7 | CI green on main; README verified from a fresh checkout | met (CI on push) | `make setup`, `make check`, `make demo`, README links and mermaid render checked in a fresh clone |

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

- 2026-12-09 UTC run 48255129544 (pipeline, dispatch, 1f2efa4): incremental 117,472
  re-read, all unchanged, watermark unchanged (2026-12-08T02:35:51Z: no source refresh
  since). Checks: freshness warn (29.28 h), volume warn (0.033: 2026-12-07 has 415 rows vs
  a ~12k weekday median), bad_close_rate warn (32.38), rest pass; report exit 0; state
  saved; investigator wrote 3 bodies and job `issues` opened #1 bad_close_rate, #2
  freshness, #3 volume; deploy 404 (Pages not enabled). `dq_check` logs now carry
  `severity` and `level: INFO`.

- 2026-12-09 UTC run 48376212301 (pipeline, dispatch by the runner, ad02dab): the source
  refreshed: 131,459 read, 12,931 inserted, 117,611 updated, 0 quarantined; watermark
  2026-12-08T02:35:51Z → 2026-12-09T02:32:44Z. Freshness pass (16.1 h), volume pass
  (0.963), bad_close_rate warn (28.98, down from 32.38); report exit 0; state 693 MB raw /
  161 MB gz; issues job commented on #1; deploy 404 (Pages not enabled).

- 2026-12-09 UTC run 48377982058 (pipeline, dispatch, 3cf1dd3): first live `reconcile`.
  Prune 0 rows (cutoff 2026-08-10; the DB holds only the 90-day window so far). Grouped
  day-count query accepted, 90 days compared in 12 s, 0 days with a local surplus → 0
  suspects, 0 deleted. The `unique_key in (...)` re-check was not needed, so it is still
  unproven live (fake-tested). Extract re-read 130,542, all unchanged; checks as the run
  before; report exit 0; deploy 404. `soda_token present: false` (secret not set).

- 2026-12-09 UTC run 48402836327 (pipeline, **first `schedule` event**, cron `17 6 * * *`
  delivered at 20:53 UTC, 5678f1f): gate ran, pipeline job success in 4 min 17 s: 13
  slices, 130,542 re-read all unchanged (no new source refresh); reconcile 90 days, 1 read
  timeout retried, 0 surplus days, 0 pruned; checks as before (bad_close_rate warn 28.98,
  rest pass); report exit 0, 45 degraded groups; state 161 MB gz saved; investigator
  commented on #1; deploy 404 (Pages). Scheduling works; the earlier misses were GitHub
  not yet having registered or delivering the cron.

- 2026-12-10 UTC run 48466059642 (pipeline, `schedule`, delivered 03:39 UTC, 1c9e53a):
  slices 0–11 normal; the open-ended slice 12 returned exactly one full 50,000-row page,
  then an empty keyset page, so the run read 125,404 (0 inserted, 53,773 updated) and moved
  the watermark to 2026-12-10T02:32:41.463Z. Reconcile: 2 surplus days, 0 suspects.
  Check: **completeness fail** (12,040 of 1,001,566 missing, 1.2 %), bad_close_rate warn
  24.02, rest pass; report exit 3 (stale); investigator opened #4; deploy 404.
- 2026-12-10 UTC probe runs 48497743781, 48498160689, 48498489323 (D66, read-only): today's
  refresh stamped 55,386 rows at 02:31:06.516Z and 12,021 rows at 02:32:43–49Z; **no** row
  has the run's last key time 02:32:41.463Z; `:id` tiebreak on a real row id is exact
  (2 / 55,385 rows after the 3rd-last / first id); a literal that is not a real row id
  (`'row-zzzz~…'`) compares as "everything", and `'row-'` is a 400 type mismatch.

- 2026-12-10 UTC run 48664293316 (pipeline, `schedule` `17 6 * * *` delivered 22:37 UTC,
  85f91cf): pipeline job green in 3 min 55 s: 112,185 read, 12,040 inserted (exactly the
  rows #4 counted as missing), 46,372 updated, 0 quarantined; watermark 02:32:41.463Z →
  02:32:49.240Z; no `soda_page_gap` lines. Reconcile 90 days, 0 surplus, 0 deleted.
  Checks: completeness **pass** (0 missing), freshness pass (20.13 h), volume pass
  (0.966), bad_close_rate warn (28.92), rest pass; report exit 0, 44 degraded groups,
  lag 0 h. Job `issues` failed: one `gh: HTTP 500`, nothing posted (fixed by D69).
  Deploy 404 (Pages).

### Runner check 2026-12-18 18:45 UTC (diagnosis of #9)
- Scheduled runs 50297329313 (12:40 UTC; all five jobs green) and 50354450035 (17:54 UTC,
  catch-up; gate + keepalive green, rest skipped as designed by D68).
- #8 bad_close_rate 23.24 pp, 100 % DOB `instant_close`: flat (23–29 pp). Keep open
  until ~2027-01-06.
- Run 50297329313 opened **#9**: new_complaint_types warn, DOT "Leaning Bar", 1 row on
  12-16. Probe run 50362959083 (D66, read-only): 12 source rows since 2024-08, all DOT
  (2024-08: 6, then 1 each in 2025-05, 2025-06, 2025-11, 2026-04, 2026-05, 2026-06,
  2026-12); descriptor "Damaged/Bent/Loose/Leaning" (also "Graffiti", "Missing"). The
  previous row was 2026-06-15, 184 days before, so it sits outside D72's 84-day lookback.
  This is D72's documented known limit (a type rarer than once per 12 weeks still warns),
  not a taxonomy change. No code change: widening the lookback brings back the
  warehouse-age dependence D72 rejected, and the check is warn-only. The runner closes #9
  once a run passes new_complaint_types (as with #7).

### Runner check 2026-12-16 18:40 UTC
- Scheduled run 49855963896 (17:12 UTC) green: gate, keepalive, pipeline, issues, deploy.
- #1 was closed at 07:48 UTC by the push of 54fadf3: its commit body said "The plan was to
  close #1 …", and GitHub reads "close #N" in a commit on `main` as a closing keyword. The
  next run then opened #8 for the same check (25.95 pp, 100 % DOB `instant_close`), which
  is exactly what keeping #1 open was meant to avoid. No data impact: #8 now carries the
  warning and is the issue to watch; #1 stays closed. Lesson (in the de-lead-ops runbook):
  never write `close/fix/resolve #N` in commit messages unless the commit should close it.

### Runner check 2026-12-16 07:40 UTC
- Scheduled runs 49700308317 (02:18 UTC) and 49732079786 (06:07 UTC) green; the cron
  keeps firing. #1 bad_close_rate: 27.21 → 24.18 → 24.74 → 28.58 pp (12-13 to 12-16),
  still 100 % DOB `instant_close`. Decision: keep #1 open until the baseline catches up
  (see Next action); no code change.

### Runner check 2026-12-11 00:40 UTC
- #4 closed by the runner: the next run passed completeness and inserted the 12,040
  missing rows, as the diagnosis predicted. Criterion 6 day 1 of 3.
- #1 bad_close_rate 28.92 pp (24.02 on 12-10 03:39, 28.98 on 12-09): flat around 29 pp,
  consistent with the DOB process-change diagnosis. Keep open until ~2026-12-16.

### Runner check 2026-12-10 18:40 UTC
- No scheduled run since 03:39 UTC. That run was the **2026-12-09 12:47 catch-up**
  (gate log: `SCHEDULE: 47 12 * * *`), delivered 15 h late; today's 06:17 and 12:47
  crons had not arrived by 18:40 UTC. Under the old gate today's catch-up would have
  skipped because the red 03:39 run saved a snapshot; D68 fixes that (live check of the
  new decision on today's jobs: `run: true`).
- #4 stays open until the next run passes completeness. #1 unchanged (24.02 pp).

### Runner diagnosis 2026-12-10 (issue #4 completeness)
- Not a pipeline-logic defect: the keyset predicate is exact on the live API. The run
  started ~70 min after the source refresh, while the dataset was still changing between
  page requests (the boundary row's timestamp no longer exists; page 2 saw nothing after
  it). The completeness gate did its job: publishing was blocked and the old site kept.
- Self-heals: the unread rows are later than the new watermark, and the next run starts
  2 h before it, so it re-reads all 67,407 rows of the refresh (verified by count probe).
- Hardening shipped as D67 (confirm every slice end with `count(*)`, wait and re-read,
  fail loudly instead of ending short). Close #4 after the next run passes completeness.
- Open follow-ups: ~~the 12:47 catch-up skips when a failed run already saved today's
  snapshot~~ (fixed by D68); late cron delivery can put a run inside the ~02:30 UTC
  refresh window (D67 makes that fail loudly; the catch-up now retries).
- #1 bad_close_rate: 24.02 pp (down from 28.98). Keep open until ~2026-12-16.

### Runner diagnosis 2026-12-09 night
- #1 bad_close_rate: unchanged at 28.98 pp (no source refresh since the evening run).
  Keep open; same plan as below.

### Runner diagnosis 2026-12-09 evening
- #2 freshness / #3 volume: closed by the runner. The source refresh resumed (run
  48376212301: both checks pass), confirming the upstream stall diagnosis below.
- #1 bad_close_rate: still warn after the source caught up (28.98 pp vs 32.38). The rise
  is not an artefact of partial publishing; it supports a DOB process change. Keep open;
  re-check for a week, then close as the new normal if the share stays flat.

### Runner diagnosis 2026-12-09 (issues #1–#3)
- #2/#3: the source stopped refreshing after 2026-12-08 02:35 UTC and the latest days are
  only partly published. This is upstream (no rows fail to land: completeness passes).
  The pipeline behaves as designed: it warns, keeps publishing, and the watermark stays.
- #1: DOB only. `instant_close` explains 100 % of the +32.38 pp rise (recent 1,252 of
  1,508 rows vs ~51 % in the 28-day baseline). It is spread over types: General
  Construction/Plumbing 40 %, Building/Use 22 %, ERT 8 %, so no single-type rule fired.
  This looks like a DOB process change (complaints closed on intake/referral), not a
  pipeline defect. Partial publishing may exaggerate it, because the rows that arrive
  first skew to instant closes. Re-assess after the source catches up; close the issue
  if the share stays high and stable (then it is the new normal and the baseline adapts
  in 4 weeks).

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
- `pipeline.yml`: gate (main only; 12:47 catch-up is a no-op if a pipeline job went green < 12 h ago, D68)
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

## M5a notes
- `sla-watch reconcile [--max-deletes N]`: prune (window + 30 days, Monday-aligned), then
  per-day count diff → key read for surplus days → re-check missing keys by `unique_key`
  → soft-delete confirmed ones; restores flagged rows that reappear. Exit 1 = refused,
  nothing changed (prune may already have run). Plan:
  [plan-m5a-deletes-retention.md](plan-m5a-deletes-retention.md); D58–D63.
- If it refuses for > 1,000 deletes: check a few keys on the source; if real, run it once
  by hand with `--max-deletes`.
- After the first live deletes, completeness counts fewer landed rows (R7-7): expected.

## M5b notes
- `make demo` = `python3 tests/integration/test_demo.py demo-site` (D64): 1,320 synthetic
  rows over 88 days (63 before D72), real CLI in subprocesses against `fake_soda`, asserts one degraded
  group, all checks pass and an unchanged checksum on re-run. ~2 s; also runs in
  `make test-integration`.
- README is the short view; config, CLI exit codes, workflow and refusal runbook are in
  [OPERATIONS.md](OPERATIONS.md) (D65). `docs/demo-report.png` is a screenshot of the
  demo site (regenerate by hand if the report layout changes).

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
- Cron keepalive: job `keepalive` (D71) since 2026-12-11. It relies on an undocumented
  GitHub behaviour (enable resets the 60-day timer); if a schedule is ever disabled anyway,
  re-enable it under Actions > pipeline and record it here.
- `SODA_APP_TOKEN` repository secret not yet set (optional; needed before daily schedule).

- 2026-12-11 06:10 UTC run 48726161463 (schedule, 12:47 catch-up cron of 12-10, fc7f0f4):
  gate skipped (green job 48664293316 7 h earlier, D68); deploy ran on no artifact and
  failed → D70.
- 2026-12-11 07:44 UTC run 48738779415 (dispatch by the runner, c5da231): all four jobs
  green, run conclusion **success** (first since deploy was added); deploy: `pages
  enabled: false` + notice. Incremental 112,148 re-read, 0 inserted/updated, 0
  quarantined; watermark unchanged at 2026-12-10T02:32:49Z (source has not published the
  12-11 refresh). Checks: completeness/contract pass, freshness warn (29.26 h), volume
  warn (0.045), bad_close_rate warn (31.19); lag 0 h. Issues #5 freshness and #6 volume
  opened: stalled source refresh as #2/#3 on 12-09; close when the refresh lands.
- 2026-12-11 19:00 UTC run 48850354409 (dispatch by the runner, 16723ea, M5g): all five
  jobs green, run **success**. `keepalive`: "re-enabled pipeline.yml" (live-verified D71,
  job token has `actions: write`). The source refresh landed: 11,661 inserted, 98,671
  updated, 14,932 unchanged, 0 quarantined; watermark 2026-12-10T02:32:49Z →
  2026-12-11T02:32:47Z. Checks: all pass except bad_close_rate warn (28.31, #1 commented);
  freshness and volume pass again → #5/#6 closed by the runner. Lag 0 h. Deploy skipped
  with the Pages-off notice (D70).
- 2026-12-11 23:26 UTC run 48897824903 (**schedule**, `SCHEDULE: 17 6 * * *`, 7922543):
  the 12-11 06:17 cron, 17 h late. All five jobs green. `keepalive`: "re-enabled
  pipeline.yml". Incremental 110,332 re-read, all unchanged, 0 quarantined; watermark
  unchanged at 2026-12-11T02:32:47Z (no new refresh yet, expected ~02:30 UTC 12-12).
  Checks: completeness, contract, freshness (20.95 h), volume (1.009) pass;
  bad_close_rate warn 28.31 (#1 commented, flat). Report written, lag 0 h. Deploy
  skipped with the Pages-off notice (D70).
- 2026-12-12 22:07 UTC run 49032351970 (**schedule**, `SCHEDULE: 17 6 * * *`, c48f99c):
  the 12-12 06:17 cron, 16 h late, **criterion 6 day 3**. All five jobs green;
  `keepalive` re-enabled pipeline.yml. The source refresh landed: 124,026 fetched,
  11,507 inserted, 99,382 updated, 13,137 unchanged, 0 quarantined; watermark
  2026-12-11T02:32:47Z → 2026-12-12T02:32:43Z. Checks: completeness, contract, freshness
  (19.61 h) and volume (0.971) pass. bad_close_rate warn 27.21 (#1 commented; DOB
  instant_close is 100 % of the rise, flat). new_complaint_types warn 1 → **#7** (DEP "Dry
  Weather Discharge", 1 row on 12-10). Lag 0 h. Deploy skipped with the Pages-off notice.
- 2026-12-13 00:39 UTC probe run 49046759729 (diagnosis of #7): "Dry Weather Discharge"
  has 10 source rows since 2025 (2025: 2, 2026: 8), all DEP "From Outfall". Recent ones:
  09-14, 10-29 (closed the same day) and 12-10 (In Progress). It is a rare known type
  with ~6-week gaps, not a taxonomy change → D72 (84-day lookback).
- 2026-12-13 00:49 UTC run 49047684258 (dispatch by the runner, a2acd66, D72 live check):
  all five jobs green. Incremental 110,889 re-read, all unchanged, 0 quarantined;
  watermark unchanged at 2026-12-12T02:32:43Z. Same checked day (12-10):
  new_complaint_types **pass** (0 new; "Dry Weather Discharge" was seen 10-29, inside 84
  days), so the runner closed #7. Other checks as in run 49032351970: bad_close_rate warn
  27.21 (#1). Lag 0 h. CI for a2acd66 (run 49047492345): 138 unit + 77 integration passed.

