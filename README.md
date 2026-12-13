# NYC 311 SLA Watch

A daily, tested data pipeline that answers one question about NYC 311 service requests:
**which complaint types, in which community board, are closing more slowly than usual?**

> **Status:** feature-complete and running daily on GitHub Actions against the live
> 90-day window (~1M requests). Publishing to GitHub Pages and three consecutive
> scheduled days are the last open criteria. See [docs/STATUS.md](docs/STATUS.md).

## What it produces

A static report, ranked by community board, of every agency × complaint type whose
share of requests closed within 7 days dropped by ≥ 10 points against the 4 weeks before,
plus CSVs and a `status.json` for monitoring. Below is the report from `make demo`
(synthetic data, offline):

![Report from make demo: one degraded complaint type](docs/demo-report.png)

On live data (first scheduled run, 2026-12-09, [run 48402836327](https://github.com/Asal2/nyc311-sla-watch/actions/runs/48402836327)):
130,542 recently changed rows re-read (all unchanged, 0 duplicates), deletes reconciled across
90 days in 12 s, 7 data-quality checks (6 pass, 1 warn: DOB's bad-close rate rose
29 points), **45 board × agency × type groups flagged as degraded**, a 161 MB state
snapshot saved, and the warning added by the investigator to
[issue #1](https://github.com/Asal2/nyc311-sla-watch/issues/1). These numbers are a dated example; they are not updated.

## How it works

```mermaid
flowchart LR
  S[SODA API<br/>erm2-nwe9] -->|7-day slices, keyset paging,<br/>retries| E[extract-load<br/>upsert newer-wins]
  E --> R[reconcile<br/>deletes + retention]
  R --> T[transform<br/>facts + weekly marts]
  T --> C{check<br/>7 DQ rules}
  C -->|pass/warn| P[report → Pages]
  C -->|fail| X[stale banner on<br/>previous report]
  C -->|warn/fail| I[investigator → GitHub issue]
  ST[(state: SQLite snapshot<br/>in a release, keep 5)] <--> E
```

- **Idempotent:** every load is an upsert on `unique_key` (newer `:updated_at` wins, row
  hash skips no-ops); replaying any batch leaves the content checksum unchanged.
- **Crash-safe:** the watermark moves only after every slice succeeded, in the same
  transaction; a failed run is simply re-run.
- **Honest about quality:** bad close dates (before creation, in the future, 1900
  placeholders, closed within a minute) are excluded and counted; a failing check keeps
  the old report up with a staleness banner instead of publishing bad numbers.
- **$0:** public repo, GitHub Actions, SQLite, release assets for state. No cloud account.

Full design and trade-offs: [docs/DESIGN.md](docs/DESIGN.md) ·
65 review decisions: [docs/DECISIONS.md](docs/DECISIONS.md) ·
running it in production: [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Quick start (offline, ~1 minute)

```bash
git clone https://github.com/Asal2/nyc311-sla-watch && cd nyc311-sla-watch
make setup   # Python 3.13; installs the pinned requirements-dev.lock
make check   # ruff + mypy --strict + unit + integration tests (what CI runs); no network
make demo    # the real CLI end to end against a local fake API; report in demo-site/
```

`make demo` loads 1,320 synthetic requests, reconciles, transforms, checks, publishes,
then loads the same data again and proves nothing changed. It prints one line per step
and exits non-zero if any step misbehaves.

## Run against the live API

```bash
SLA_WINDOW_DAYS=7 make run                        # incremental extract-load (7-day window)
python -m sla_watch.cli reconcile                 # flag deleted rows, prune old ones
python -m sla_watch.cli transform && python -m sla_watch.cli check
python -m sla_watch.cli report --out site         # site/index.html
make status                                       # rows, watermark, content checksum
```

These need `make setup` first; it also installs the `sla-watch <command>` entry point.
All settings are environment variables; the main ones:

| Env var | Default | Meaning |
|---|---|---|
| `SLA_DB_PATH` | `data/warehouse.db` | SQLite warehouse |
| `SLA_WINDOW_DAYS` | `90` | Rolling window on `created_date` (New York time) |
| `SODA_APP_TOKEN` | — | Optional free Socrata app token (never logged) |

The full list, the daily workflow, backfills and what to do when a run refuses are in
[docs/OPERATIONS.md](docs/OPERATIONS.md).

## Repository map

| Path | What |
|---|---|
| `src/sla_watch/` | CLI, SODA client, warehouse, transform, DQ, report, reconcile, investigator |
| `tests/unit`, `tests/integration` | Unit tests; integration tests run the real flow on SQLite + a fake API |
| `.github/workflows/` | `ci` (lint, types, tests, actionlint), `pipeline` (daily), `live-smoke` |
| `docs/` | design, decisions, per-milestone plans, status, operations |
