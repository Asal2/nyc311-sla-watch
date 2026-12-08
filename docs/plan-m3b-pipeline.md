# M3b plan — scheduled pipeline, release-asset state, Pages deploy, backfill

> **Status: reviewed 2026-12-08 and revised; as-built decisions are D39–D47 in
> [DECISIONS.md](DECISIONS.md).** Main changes: previous site stored in the warehouse
> instead of fetched from Pages (D40); bootstrap refused when snapshots exist (D41); pack
> refuses watermark-less DBs and reads back (D42); keep 5; paginated listing of complete
> uploads only; catch-up cron; one Verdict step; backfill range capped.

## Goal
Run the whole pipeline daily on GitHub Actions with durable state and publish the report
to GitHub Pages; make backfills a manual run of the same workflow. Proves criteria 3
(backfill in the real workflow) and 6 (3 consecutive green days, pipeline lag < 26h).

## Python additions (`sla_watch/state.py`, tested offline)
- `asset_name(now_utc, run_id)` → `state-YYYYMMDDTHHMMSSZ-<run_id>.db.gz`; names sort by time.
- `newest(names)` → newest `state-*.db.gz` that has a matching `.sha256`, else None.
- `prune(names, keep=7)` → names to delete (oldest first, both files of a pair).
- `pack(db_path, out_dir, name)`: `PRAGMA integrity_check` → `VACUUM INTO` temp file
  (consistent snapshot, compacted) → gzip → write `<name>` and `<name>.sha256`.
- `restore(gz, sha, dest)`: verify sha256 → gunzip to `dest.tmp` → integrity check +
  schema has `pipeline_state` with a watermark → `os.replace` to `dest`. Any failure raises
  and leaves `dest` untouched.
- CLI: `sla-watch state pack --out DIR`, `sla-watch state restore --gz F --sha F`,
  `sla-watch state pick` (reads asset names on stdin, prints JSON
  `{"newest": ..., "delete": [...]}`).

## Workflow `.github/workflows/pipeline.yml`
Triggers: `schedule: 17 6 * * *`; `workflow_dispatch` inputs `bootstrap` (bool),
`backfill_start`/`backfill_end` (optional dates). Concurrency group `pipeline-state`,
`cancel-in-progress: false` (shared with live-smoke). Node 24 action versions.

Job `pipeline` (`contents: write` for release assets; `pages: read`):
1. checkout, setup-python 3.13, `make setup`.
2. **restore** — ensure release `state` exists (create as prerelease on first run);
   list assets via REST; `state pick` → download newest pair → `state restore`.
   No asset or invalid → fail, unless `bootstrap` input (start from an empty DB).
   Record the asset name we started from.
3. **backfill** (only if inputs given) → `sla-watch backfill --start --end`.
4. **extract-load** → **transform** → **check** (each `id`'d; check exit 1 is a red step).
5. **previous site** (`if: always()` and restore succeeded, not bootstrap): fetch
   `index.html status.json report.json degradation.csv closure_weekly.csv` from the
   Pages URL with curl `--fail`; on any failure leave `prev/` absent (report exits 2, D33).
6. **report** (`if: always()` and restore succeeded) → exit code to step output; the
   step itself exits 0. `upload-pages-artifact` when code ∈ {0,3}.
7. **save state** (`if: always()` and restore succeeded, D30): `state pack`; re-list
   assets and abort if the newest is no longer the one we started from; upload the pair;
   delete assets beyond the newest 7.
8. **verdict**: fail the job unless extract/transform/check succeeded and report code = 0
   (stale = red, D36).

Job `deploy` (`needs: pipeline`, `if: always()` and report code ∈ {0,3}):
`environment: github-pages`, `pages: write`, `id-token: write`, `actions/deploy-pages`.

## One-time setup (Asal)
Settings → Pages → Source: **GitHub Actions** (API path is blocked for the runner).
Optional: `SODA_APP_TOKEN` secret. Then the runner dispatches with `bootstrap=true` once.

## Tests
- unit: `asset_name` ordering, `newest` ignores unpaired/foreign names, `prune` keeps 7.
- integration: load fixture → pack → restore to a new path → same checksum, watermark,
  batches; replay of the same batch on the restored DB adds 0 rows. Tampered gz → sha
  error; truncated/corrupt DB → integrity error; dest untouched on failure.
- workflow YAML parsed in a unit test (jobs, concurrency group, cron, `if:` on deploy).

## Cost
Public repo: Actions minutes and Pages free. State asset ~tens of MB gz × 7 → well under
release limits. SODA: one incremental pull/day (+2h overlap).
