# Operations

How the daily pipeline runs on GitHub Actions, how to start it, and what to do when it
refuses. Design reasons are in [DESIGN.md](DESIGN.md) and [DECISIONS.md](DECISIONS.md).

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `SLA_DB_PATH` | `data/warehouse.db` | SQLite warehouse |
| `SLA_LANDING_DIR` | `data/landing` | Raw batch JSONL + sha256 manifests |
| `SLA_WINDOW_DAYS` | `90` | Rolling window on `created_date` (New York time) |
| `SLA_OVERLAP_HOURS` | `2` | Re-read overlap behind the watermark |
| `SLA_PAGE_SIZE` | `50000` | Rows per SODA page |
| `SODA_BASE_URL` | `https://data.cityofnewyork.us` | API host (the demo points it at a local fake) |
| `SODA_DATASET` | `erm2-nwe9` | 311 Service Requests dataset id |
| `SODA_APP_TOKEN` | — | Optional free Socrata app token; only its presence is logged |

Logs are JSON lines on stderr with `run_id`, `step`, counts and durations.

## CLI

| Command | Does | Exit codes |
|---|---|---|
| `extract-load` | incremental read from the watermark (7-day slices) + upsert | 0, or error |
| `backfill --start D --end D [--force]` | re-read a `created_date` range inside the window; never moves the watermark | 0 |
| `reconcile [--max-deletes N]` | prune rows older than window + 30 days; flag rows deleted at source | 0; 1 refused, nothing flagged |
| `transform [--as-of]` | rebuild `fct_requests`, `mart_closure_weekly`, `mart_degradation` | 0 |
| `check [--as-of]` | 7 data-quality checks on the latest run | 0; 1 publishing blocked |
| `report --out DIR [--previous DIR] [--bootstrap]` | static site | 0 published; 3 stale copy of previous; 2 refused |
| `investigate --out DIR [--run-id]` | read-only evidence + issue bodies for warn/fail checks | 0; 1 DB unreadable |
| `probe '<json list>'` | up to 10 read-only SoQL queries (≤ 50 rows each), one `probe_result` log line each; run it via the `probe` workflow, since only Actions reaches SODA (D66) | 0; 1 a query failed; 2 bad input |
| `status` | rows, quarantine, batches, watermark, content checksum (JSON) | 0 |
| `state pack/restore/pick/export-site` | snapshot handling used by the workflow | see `--help` |

## Daily workflow (`pipeline.yml`)

- Runs at 06:17 UTC; a 12:47 UTC catch-up does nothing if a `pipeline` job finished green
  in the last 12 h (D68). GitHub has delivered both crons 14–15 h late.
  GitHub may start scheduled runs late (the first one started 14 h late).
- Job `pipeline`: restore newest state snapshot → [backfill] → extract-load → reconcile →
  transform → check → report → save state → investigate. Job `deploy` publishes to Pages
  when the report exit is 0 or 3. Job `issues` opens or comments on one
  `dq-investigator` issue per warning/failing check. Job `keepalive` re-enables
  `pipeline.yml` on every run so GitHub keeps the cron after 60 days without commits (D71).
- The **Verdict** step (in the step summary) is red when a required step failed, reconcile
  refused, or the report is stale. A warn never makes it red.
- State lives as `state-<stamp>-<run>.db.gz` + `.sha256` assets on the release `state`;
  the newest 5 are kept.

### First run

Actions → pipeline → Run workflow with `bootstrap = true` (refused once a snapshot
exists). The 90-day bootstrap takes ~10 min; later runs ~3–5 min.

### Backfill

Run workflow with `backfill_start` / `backfill_end` (YYYY-MM-DD, end exclusive, inside the
window). Each 7-day slice is its own resumable batch; rerun to resume.

## When a run refuses

| Symptom | Meaning | Do |
|---|---|---|
| Report exit 3, banner "stale" on the site | a `fail` check blocked publishing; the old report stays up | read the check table in the step summary and the `dq-investigator` issue; fix the cause or wait for the source; the next good run clears the banner |
| Report exit 2 | gate closed and no previous site to keep | same as above; first deploy only: `--bootstrap` publishes a placeholder |
| Reconcile refused (Verdict red, report still published) | a key read came back short or > 1,000 deletes | read the `reconcile_refused` log line (which guard fired); check that day's count on the source; if the deletes are real, run `reconcile --max-deletes N` once by hand |
| Extract fails "inconsistent read", or `soda_page_gap` lines in the log | the source was publishing during the run: a slice looked finished but `count(*)` still saw rows after the last key (D67) | nothing to fix; the watermark did not move, the next run re-reads. If it repeats daily, the run starts too close to the source refresh (~02:30 UTC) |
| Completeness fail right after the source refresh | a page was served by a replica that lacked the newest rows (2026-12-10, issue #4) | the 2 h overlap re-reads them next run; close the issue when completeness passes again |
| Restore fails "corrupt" / checksum | newest snapshot is damaged | delete that `.db.gz` + `.sha256` pair from release `state`, rerun |
| Freshness / volume warn | the source stopped refreshing or published a partial day | nothing to fix here; it clears when the source catches up; close the issue |
| Job `issues` red, `gave up after 4 attempts` or `could not list open issues; nothing posted` | the GitHub API failed for ~30 s (transient errors are retried, D69) | re-run the failed job; at most one duplicate comment results (C6-1). A 4xx (e.g. 403) is not retried: check the job's `issues: write` permission |
| Deploy job 404 | GitHub Pages is not enabled | Settings → Pages → Source: GitHub Actions |
| Job `keepalive` red, `Cron keepalive failed` (HTTP 4xx) | the token cannot enable the workflow (permission or path) | check the job's `actions: write` permission and the workflow file name; a `::warning` (transient error) needs nothing |
| No `schedule` runs for days, banner "This scheduled workflow is disabled" | GitHub disabled the cron despite D71 (its rule is undocumented) | Actions → pipeline → Enable workflow; record it in STATUS.md |
| Many 429/503 retries in logs | SODA throttling | add the free `SODA_APP_TOKEN` repository secret |

## Upkeep

- GitHub disables schedules on repos with no activity for 60 days; any commit resets it.
- Landing batches are kept as 14-day artifacts; the warehouse prunes rows older than the
  window + 30 days, so the snapshot stays around 160 MB gz.
