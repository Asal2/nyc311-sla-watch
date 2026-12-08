# Decision record

Reviews of design v1 (2026-11-11): **R** = reliability/correctness reviewer,
**C** = complexity/cost reviewer.

| # | Decision | Source | Reasoning |
|---|---|---|---|
| D1 | Keyset pagination on `(:updated_at, :id)`, never `$offset` | R1 | Offsets over a mutating filter skip/duplicate rows. |
| D2 | Watermark only in `pipeline_state`, same transaction as upsert, set to max loaded value | R2 | One source of truth; crash can't advance it past unloaded data; runner disk is ephemeral. |
| D3 | Upsert: update only if incoming `updated_at` is newer, or equal with a different row hash | R8, C12 | Replays and out-of-order batches become no-ops. |
| D4 | Quarantining a newer version marks the stored key `stale_quarantined` | R8 | Otherwise an outdated version silently feeds metrics. |
| D5 | Headline metric = % closed within N days per created-week cohort, only for mature cohorts | R4 | Median time-to-close on recent requests is biased toward fast closes. |
| D6 | `close_quality` flags, excluded from metrics; alert on per-agency rates | R5 | Sentinel 1900 dates, future/negative closes and instant duplicate closes are real in 311. |
| D7 | zoneinfo NY conversion with `fold`; UTC durations; NY-local window boundaries | R6 | Floating local timestamps + DST give negative/ambiguous durations otherwise. |
| D8 | Weekly delete reconciliation (soft delete) | R7 | `:updated_at` filters never return removed rows. |
| D9 | Full rebuild of facts/marts each run (cut partition-aware rebuilds) | R10, C4 | Seconds at ~1M rows; removes a class of bugs; makes checksums trivial. |
| D10 | State = uniquely named release assets + sha256 + integrity check; keep 7; fail loudly without `--bootstrap`; shared concurrency group | R3, C2 | C proposed a single clobbered asset; R showed clobber = delete-then-upload window and silent empty-DB risk. Took R's version; same cost. |
| D11 | Rejected: commit DB / data branch / Actions cache as durable state | C2 | History bloat or 7-day eviction. Cache is not used. |
| D12 | Landing batches kept as 14-day Actions artifacts; manifests mirrored into a `batches` table | C5, R12 | No pruning code; evidence bundle reads manifests from the DB. |
| D13 | SQLite (stdlib); no DuckDB, no storage abstraction; no pandas | C6, C7 | Dev box can't install packages; abstraction was YAGNI. |
| D14 | CI pinned to Python 3.13 (matches dev box) | C7 | Reproducibility between local pre-push tests and CI. |
| D15 | LLM: GitHub Models retired 2026-07-30, so investigator is deterministic + optional OpenAI-compatible endpoint with fallback; Claude runner comments on issues | C1 | $0 constraint; nothing in the completion criteria may depend on a third-party free tier. |
| D16 | DQ: same-weekday volume baseline (warn), completeness and schema drift (fail), min cohort size 30, source lag vs pipeline lag | R11 | Reduce noise from storms/holidays/bulk republishes; catch silent truncation. |
| D17 | Free SODA app token in CI | C3 | Shared Actions IPs get throttled without it. |
| D18 | Cron at 06:17 UTC; keepalive for the 60-day inactivity rule | C9, R12 | Top-of-hour cron is delayed most; scheduled workflows auto-disable. |
| D19 | `docs/STATUS.md` with milestone → criteria → tests and a "next action" line | C11 | Short autonomous sessions must resume without context. |
| D20 | Kept ruff in `make lint` locally | C10 | Reviewer assumed ruff was missing; it is installed on the dev box. |
| D21 | `mart_degradation` grain is community board × agency × complaint type (borough folded in); latest 7d-mature week vs **pooled** prior 4 weeks; `degraded` when drop ≥ 10 pp and both sides ≥ 30 requests; values in percent | R11, users §1 | District managers act per board; pooling stops one small week from swinging the baseline; percent keeps the report readable. Built in the same transaction as the other marts so a failed run changes nothing. |

### M2c review (2026-12-07): **R2** = reliability reviewer, **C2** = complexity/cost reviewer

| # | Decision | Source | Reasoning |
|---|---|---|---|
| D22 | Source `count(*)` taken at extract time, **before** paging, over `[window_start, extract start NY-local)`; stored on the batch. `check` reads SQLite only. A failed count is stored as NULL (load continues) and completeness reports `error` | C2-1, R2-1 | Counting at check time compared two moments and failed after every bulk publish; counting first means landed ⊇ counted unless rows are really lost. Keeps `check` offline (criterion 1). |
| D23 | Completeness counts distinct quarantined keys (not already landed) as landed | R2-2 | They exist at source; otherwise one bad batch trips both `contract` and `completeness`. |
| D24 | Freshness is **warn** only and also watches `max(created_date)` lag; lags use `as_of` | C2-3, R2-6 | Criterion 6: source lag is reported, not counted against the pipeline. Bulk republishes refresh `:updated_at` on old rows and hide a stall. |
| D25 | Volume uses day D-2, median of the same weekday over 4 weeks, NY-local `created_date`; every baseline check returns `skipped` without 28+ days of history | R2-4, R2-7 | Yesterday is still filling in at 01:17 ET; median resists one holiday/storm week; first runs and dev windows must not warn on everything. |
| D26 | `bad_close_rate` compares each agency's last 7 days with its own prior 28 days (warn on +10 pp, ≥ 30 rows each side) | R2-8 | Some agencies always close instantly/as duplicates; a fixed 20 % would warn forever and get ignored. |
| D27 | Status set pass/warn/fail/skipped/**error**; `fail` and `error` exit 1. A `run_state` precondition fails/errors when the latest incremental batch did not succeed or marts were built before it. `contract` reads only succeeded batches of that run and is `skipped` under 200 fetched rows | C2-4, R2-3, R2 extra | A crashing or missing check must never let data publish. Small batches made the rate meaningless. |
| D28 | `dq_results` PK (run_id of the checked batch, check_id), replaced on re-check; `details_json` carries evidence (batch ids, baselines, top reasons/agencies, 5 sample keys) and both thresholds | R2-5, C2-5 | Re-checking is idempotent; M4's investigator gets its evidence from SQLite. |
| D29 | Cut `null_location`; job summary is one Markdown table | C2-2, C2-6 | Not needed by any criterion or user; JSON logs hold the rest. |
| D30 | Deferred: uploading state when a run fails (R2-5) → M3, where state upload is built | R2-5 | Nothing uploads state yet. |

### M3a review (2026-12-08): **R3** = reliability reviewer, **C3** = complexity/cost reviewer

| # | Decision | Source | Reasoning |
|---|---|---|---|
| D31 | `report` gates itself from SQLite: latest incremental batch succeeded, **every** check has a `dq_results` row for that run, none `fail`/`error`, and the oldest `checked_at` ≥ `transform_built_at` | R3-1 | "No fail rows" would publish when a check never ran, or when marts were rebuilt after the check. No workflow flag to forget. |
| D32 | Stale mode re-renders from the previous site's `report.json` (render input) and copies its CSVs byte for byte; no HTML splicing | C3-4 | Banner can't stack; no marker surgery. `stale_since` is carried over so readers see how long it has been stale (R3-9). |
| D33 | A missing/unreadable `--previous` exits 2 and writes nothing deployable; placeholder page only with `--bootstrap` | R3-2 | A failed fetch of the live site must never replace a good report with an empty one. |
| D34 | CSV formula escaping only on text cells; numbers never escaped | R3-3, C3-1 | Prefixing `-` would turn a negative drop into text. |
| D35 | `status.json` lags are measured to the batch behind the **published** data (`published_batch_finished_at`, `data_through`); a stale site shows a growing pipeline lag | R3-4 | Measured at report time, lag would always read ~0 h and criterion 6 could never fail. |
| D36 | Exit codes: 0 published, 3 stale, 2 refused. Workflow (M3b) deploys on 0 or 3, with `if: always()` after `check` | R3-5, C3-9 | A gate that closes while `check` passed must not look green. |
| D37 | Board-grouped "Falling behind" tables with anchors, evidence columns (both shares, drop, both request counts) and a readable week range; agency overview cut; CSP meta tag, everything HTML-escaped, aggregates only | C3-2, C3-3, C3-6, R3-7 | Users act per board and quote numbers; the overview had no user story; the public site shows untrusted source text. |
| D38 | Rejected: atomic temp-dir swap (R3-8) — Actions writes into a fresh dir that is uploaded whole; kept the guard that `--out` and `--previous` must not overlap. `generated_at` = `as_of`, so output is a pure function of (DB, as_of) | C3-7, C3-5, R3-6 | Less code, same safety on the runner. Default `as_of` stays "now" because stale lags need the wall clock. |
