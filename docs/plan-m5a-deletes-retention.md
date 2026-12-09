# Plan M5a — delete reconciliation and row retention

Status: reviewed and built 2026-12-09. **As built differs from the draft below: see D58–D63**
(daily count-diff instead of a weekly full key scan, suspects re-checked by key, per-day
exact-count guard, retention inside `reconcile`, backfill limited to the window).
The draft is kept for the record. Implements DESIGN §Failure "Deletes" (D8) and the
retention deferred by D47.

## Problem

1. `:updated_at` filters never return rows removed at source. A deleted request stays in
   `raw_requests` forever and keeps counting in the marts (D8).
2. The incremental reads only the 90-day `created_date` window, but rows that age out of
   the window are never removed. The state DB grows by ~11k rows/day (1.0M rows = 684 MB
   raw / 159 MB gz today). In a year it would be ~4.5M rows, ~700 MB gz: slow restores and
   close to the 1.5 GB pack limit (D42).

## Design

### `sla-watch reconcile-deletes`

1. Capture `started` (UTC) and the window `[window_start, cutoff)` (NY local, as in D22)
   before reading anything.
2. Read the source keys of the window slice by slice (`incremental_wheres`, 7-day slices,
   D48), reusing `SodaClient.iter_pages` with `select=":id, :updated_at, unique_key"`
   (same keyset paging that is live-verified; only 3 columns, so pages are small). Build a
   Python set of `unique_key` (~1M short strings, ~80 MB).
3. Local candidates = rows with `created_date` in `[window_start, cutoff)`.
   - missing = candidates with `deleted_at_source = 0` whose key is not in the set
   - restored = candidates with `deleted_at_source = 1` whose key is in the set
4. Guards, all evaluated before any write:
   - any slice fails (retries exhausted) → no change, exit 1
   - `missing / candidates > MAX_DELETE_SHARE` (2 %) → refuse, no change, exit 1
     (a partial/broken source response must not soft-delete the warehouse)
   - `> WARN_DELETE_SHARE` (0.5 %) → applied, logged as warning
5. One transaction: set the flags, write `pipeline_state['last_reconcile']` =
   JSON {at, window_start, cutoff, source_keys, candidates, missing, restored, refused}.
6. `upsert` resets `deleted_at_source = 0` when it inserts/updates a row (a row that comes
   back with a newer version is live again).

Transform, DQ and report already filter `deleted_at_source = 0`, so nothing else changes.

### Retention

`sla-watch prune --retain-days N` (default `RETAIN_DAYS = 120`: 90-day window + 30 days so
the oldest window weeks never lose rows to an off-by-a-day cutoff) deletes `raw_requests`
rows with `created_date` older than the cutoff (NY local midnight), plus their
`quarantine` rows by `unique_key`. Logs rows deleted. `state pack` already VACUUMs.
Backfill: `--start` older than the retention cutoff is refused (the rows would be pruned
the next week), so `MAX_BACKFILL_DAYS` effectively becomes 120 for the start date.

### Pipeline

New step after Extract-load, before Transform:
`Reconcile deletes + prune (weekly)` runs when `date -u +%u` = 1 (Monday) or the dispatch
input `reconcile=true`. `continue-on-error: true` so a refusal does not block the daily
report; its outcome is added to the Verdict table and turns the verdict red.

## Tests

- unit: missing/restored set logic and the share guards (pure function on two key sets).
- integration (fake SODA): load the fixture batch → remove 1 row at source → reconcile →
  row flagged, `fct_requests` excludes it, checksum changes; rerun reconcile → 0 changes
  (idempotent); put the row back → restored; source returns an empty slice for most of the
  window → refused, nothing changed; prune removes only rows older than the cutoff and a
  second prune removes 0.

## Cost

$0: one extra ~1–2 min SODA read once a week in the existing public-repo Actions job.
