# Plan M5b — README, offline demo, fresh-checkout verification

Status: reviewed and built 2026-12-09. **As built differs: see D64–D65** (demo is the integration test file, happy path + idempotency only; operations moved to docs/OPERATIONS.md). Draft kept for the record. Closes criterion 7 ("README verified from a fresh
checkout") and gives the README a reproducible example output.

## Problem

1. README still says "M1 done" and shows only the extract half of the architecture. A
   reader can't see what the project produces, how to run the daily pipeline, or what to
   do when it refuses (stale report, reconcile refusal, corrupt snapshot).
2. A reviewer without network (or without wanting to hit NYC Open Data) has no way to see
   the whole flow end to end; the only end-to-end evidence is buried in tests and in
   Actions logs (artifacts are not downloadable from the runner workspace).

## Design

### `make demo` (offline end-to-end with the real CLI)

`scripts/demo.py` (stdlib + the package; reuses `tests/fake_soda.py` by adding `tests/`
to `sys.path`, no copy):

1. Generates a synthetic 42-day dataset relative to *now* (NY days): 3 agencies × 3
   requests/day, 20 h to close; one complaint type closes in 10 days in the latest mature
   week (so the degradation mart flags it), plus a few instant closes.
2. Serves it on `127.0.0.1:<random>` with `fake_soda.serve`.
3. Runs the **real CLI** as subprocesses against it (`SODA_BASE_URL`, `SLA_DB_PATH` and
   `SLA_LANDING_DIR` under a `mkdtemp` dir, `SLA_PAGE_SIZE=100`):
   `extract-load` → `reconcile` → `transform` → `check` → `report --out site --bootstrap`
   → `extract-load` again (prints "0 inserted": idempotency) → inject a bad batch (empty
   agency on 10 rows) → `extract-load` → `check` (exit 1) → `report --previous site`
   (exit 3, stale banner) → `investigate`.
4. Prints a short summary (each step's exit code, the check table, `status.json`, the
   issue title) and leaves the site at `demo-site/` (git-ignored). Exit 0 only if every
   step returned its expected code.

An integration test runs `scripts/demo.py` (into tmp) and asserts exit 0, so the README
command can't rot. Target runtime < 15 s.

### README rewrite

Sections: what/why (2 paras) · example output (live numbers from run 48402836327 plus
the demo's `status.json`) · architecture (one mermaid diagram of the whole daily
pipeline incl. state, reconcile, DQ gate, investigator, issues) · quick start (offline:
setup, check, demo; live: one-window run) · operating it (bootstrap, daily schedule,
backfill, what each Verdict/exit code means, runbook for refusals: stale report,
reconcile refused, corrupt snapshot, Pages off, token) · configuration table (all env
vars) · repo map · design docs links. No badges that need a service.

### Fresh-checkout verification

Clone the pushed commit into a temp dir and follow README literally (offline commands
only; live commands are verified by the pipeline runs). Record the result per criterion
in STATUS.md.

## Out of scope

Screenshots (no browser to the live site until Pages is on), a hosted demo, a Docker
image.
