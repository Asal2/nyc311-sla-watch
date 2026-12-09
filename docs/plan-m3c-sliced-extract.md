# Plan M3c — created_date-sliced extract

> **Review outcome (D48–D50):** step 1's env knob was cut (constant `SLICE_DAYS = 7`);
> step 4's min-of-slice-maxima rule was replaced by `max(old, min(max key read, run
> start))` because an empty or quiet slice could skip a row or stall the watermark (R5-1,
> R5-2); the watermark and batch success commit together; extract timeout 60 min.

## Problem (measured live, 2026-12-08)
`iter_pages` asks SODA for `created_date >= <window start> AND :updated_at >= <start>`
ordered by `(:updated_at, :id)`. The server must sort the whole matching set before it can
return page 1. 14 days (~142k rows) works, after a few 503/timeout retries; 45 and 90 days
fail on page 1 (60s read timeouts ×6, 503s). A bulk refresh re-touches ~64% of rows, so the
daily incremental over the 90-day window hits the same wall as the bootstrap.
Month-sized backfill slices (~300k rows) would hit it too.

## Change
1. `Config.slice_days` (env `SLA_SLICE_DAYS`, default **7**, must be 1–14): half the
   measured working size, so a slice is ~70k rows (2 pages of 50k).
2. `day_slices(start, end, days)` → half-open `[a, b)` NY-local date slices.
3. `run_incremental` (also the bootstrap path, D41): same start key
   `watermark − overlap` (EPOCH when none) for every slice; slices cover
   `[window_start, today_NY + 1 day)` and the **last slice is open-ended**
   (`created_date >= a` only), so rows with odd/future created dates stay in, exactly as
   before. One batch row for the whole run (DQ, report and lag logic read "latest
   incremental batch" — unchanged). Each page still upserts in its own transaction.
4. Watermark: no longer moved per page. Track the max `(:updated_at, :id)` per non-empty
   slice. After **all** slices succeed, in one transaction:
   `new = max(old, min over non-empty slices of slice_max)`; unchanged if every slice was
   empty. Then the batch is marked succeeded.
   *Why safe (D2 invariant "every row with key ≤ watermark is loaded"):* slice `i` loaded
   every row in its created range with key in `[start, max_i]` at scan time. A row that
   changes later gets a fresh `:updated_at` (≥ the time it changed > old watermark), so it
   is re-read next run. Taking the min across slices means no slice can have an unread
   row at or below the new watermark. `max(old, …)` prevents moving backwards (rows ≤ old
   were loaded in an earlier run). The 2h overlap stays as margin.
5. Failure: any slice failing fails the run; watermark unchanged; rows already upserted
   stay (idempotent), the rerun re-reads every slice from the same start. No per-slice
   resume for the incremental (a rerun of 13 slices costs minutes, the catch-up cron
   exists); log one `slice_done` event per slice with rows and seconds.
6. Backfill: replace month slices with `day_slices(…, cfg.slice_days)`; resume keys keep
   the same `backfill_done:<a>:<b>` shape. `month_slices` removed.
7. Source count (D22) unchanged: one `count(*)` over the whole window (aggregate, no sort;
   a failure is already non-fatal and reported by the completeness check).

## Tests
- unit: `day_slices` half-open, last partial slice, DST boundary (dates, not instants),
  `slice_days` validation.
- integration (real HTTP client → fake SODA):
  - bootstrap over a window spanning ≥ 3 slices: exact records, one batch, one query
    series per slice, every non-final slice has both bounds, final slice open-ended,
    watermark = min of per-slice maxima (constructed so min ≠ global max).
  - rerun → 0 inserted, same checksum (no duplicates).
  - a slice fails after earlier slices loaded → run raises, batch `failed`, watermark
    unchanged; rerun loads everything, counts match, no duplicates.
  - all slices empty on rerun with a newer window → watermark unchanged.
  - existing tests that asserted the per-page watermark crash semantics updated: the
    watermark now only moves at the end of a successful run.
- live: dispatch `pipeline.yml` with `bootstrap=true`; expect 13 slices, success.

## Cost
$0: same SODA requests count ±13 small first-page queries per run; public-repo Actions.
