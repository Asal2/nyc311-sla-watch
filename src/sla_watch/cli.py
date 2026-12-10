"""Command-line entry point: `sla-watch <command>`."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sla_watch import (
    dq,
    investigate,
    log,
    pipeline,
    reconcile,
    report,
    state,
    transform,
    warehouse,
)
from sla_watch.config import Config
from sla_watch.model import SOQL_SELECT
from sla_watch.soda import SodaClient, SodaError


def _client(cfg: Config) -> SodaClient:
    return SodaClient(
        base_url=cfg.soda_base_url,
        dataset=cfg.soda_dataset,
        app_token=cfg.soda_app_token,
        page_size=cfg.page_size,
        select=SOQL_SELECT,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sla-watch")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("extract-load", help="incremental extract + idempotent load")
    bf = sub.add_parser("backfill", help="re-extract a created_date range in 7-day slices")
    bf.add_argument("--start", type=date.fromisoformat, required=True)
    bf.add_argument("--end", type=date.fromisoformat, required=True, help="exclusive")
    bf.add_argument("--force", action="store_true", help="redo slices already completed")
    rc = sub.add_parser("reconcile", help="prune old rows; flag rows deleted at source")
    rc.add_argument(
        "--max-deletes",
        type=int,
        default=reconcile.MAX_DELETES,
        help="refuse (change nothing) above this many confirmed deletes",
    )
    tf = sub.add_parser("transform", help="full rebuild of fct_requests and marts")
    tf.add_argument("--as-of", type=datetime.fromisoformat, default=None, help="UTC; default now")
    ck = sub.add_parser("check", help="data-quality suite; exit 1 if publishing is blocked")
    ck.add_argument("--as-of", type=datetime.fromisoformat, default=None, help="UTC; default now")
    rp = sub.add_parser("report", help="write the static site; stale copy if DQ blocked it")
    rp.add_argument("--out", type=Path, required=True)
    rp.add_argument("--previous", type=Path, default=None, help="currently published site")
    rp.add_argument("--bootstrap", action="store_true", help="allow a placeholder first deploy")
    rp.add_argument("--as-of", type=datetime.fromisoformat, default=None, help="UTC; default now")
    rp.add_argument(
        "--save-site", action="store_true", help="store the written site in the DB (D40)"
    )
    iv = sub.add_parser("investigate", help="evidence + hypotheses + issue bodies (read-only)")
    iv.add_argument("--out", type=Path, required=True)
    iv.add_argument("--run-id", default=None, help="checked run; default the latest checked")
    sub.add_parser("status", help="print warehouse counts and watermark as JSON")
    pb = sub.add_parser("probe", help="read-only SoQL probes against the source (D66)")
    pb.add_argument(
        "queries", help='JSON list of {"$select","$where","$order","$group","$limit"} objects'
    )
    st = sub.add_parser("state", help="snapshot handling for release-asset state")
    ss = st.add_subparsers(dest="state_cmd", required=True)
    sp = ss.add_parser("pack", help="verify + snapshot SLA_DB_PATH into DIR")
    sp.add_argument("--out", type=Path, required=True)
    sr = ss.add_parser("restore", help="verify a snapshot and install it at SLA_DB_PATH")
    sr.add_argument("--gz", type=Path, required=True)
    sr.add_argument("--sha", type=Path, required=True)
    sk = ss.add_parser("pick", help="asset names on stdin -> JSON {newest, delete}")
    sk.add_argument("--keep", type=int, default=state.DEFAULT_KEEP)
    sk.add_argument("--protect", default=None, help="never delete this snapshot")
    se = ss.add_parser("export-site", help="write the stored site to DIR; exit 4 if none")
    se.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    log.configure()
    cfg = Config.from_env()
    run_id = uuid.uuid4().hex[:12]
    log.bind(run_id=run_id, step=args.cmd)
    if args.cmd in ("extract-load", "backfill", "reconcile", "probe"):
        # Without a token SODA throttles harder; log presence only, never the value (C7-8).
        log.event(log.get("sla_watch.cli"), "soda_token", present=cfg.soda_app_token is not None)
    if args.cmd == "state" and args.state_cmd in ("pick", "restore"):
        return _state_offline(args, cfg)  # must not create/open the DB first
    if args.cmd == "probe":
        return _probe(cfg, args.queries)  # no DB at all
    if args.cmd == "investigate":
        return _investigate(cfg, args.out, args.run_id)  # read-only, no connect() (D51)
    if args.cmd == "backfill":
        err = _backfill_range_error(args.start, args.end, cfg.window_days)
        if err:
            parser.error(err)
    conn = warehouse.connect(cfg.db_path)

    as_of = getattr(args, "as_of", None) or datetime.now(UTC)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)

    if args.cmd == "extract-load":
        pipeline.run_incremental(conn, _client(cfg), cfg, run_id)
    elif args.cmd == "backfill":
        pipeline.run_backfill(conn, _client(cfg), cfg, run_id, args.start, args.end, args.force)
    elif args.cmd == "reconcile":
        return _reconcile(conn, cfg, args.max_deletes)
    elif args.cmd == "transform":
        res = transform.rebuild(conn, as_of)
        log.event(
            log.get("sla_watch.transform"),
            "transform done",
            fct_rows=res.fct_rows,
            mart_rows=res.mart_rows,
            close_quality=res.quality_counts,
            degradation=res.degradation_counts,
            checksum=res.checksum,
        )
    elif args.cmd == "check":
        return _check(conn, as_of)
    elif args.cmd == "report":
        return _report(conn, args.out, as_of, args.previous, args.bootstrap, args.save_site)
    elif args.cmd == "state":
        return _state_db(args, cfg, conn, run_id)
    elif args.cmd == "status":
        wm = warehouse.get_watermark(conn)
        out = {
            "rows": warehouse.count(conn),
            "quarantined": warehouse.count(conn, "quarantine"),
            "batches": warehouse.count(conn, "batches"),
            "watermark": wm[0] if wm else None,
            "checksum": warehouse.content_checksum(conn),
        }
        json.dump(out, sys.stdout, indent=2)
        sys.stdout.write("\n")
    return 0


def _backfill_range_error(
    start: date, end: date, window_days: int, today: date | None = None
) -> str | None:
    """Backfill only re-reads the window: older rows would be pruned again (D62)."""
    if end <= start:
        return "--end must be after --start"
    today = today or datetime.now(pipeline.NY).date()
    first = today - timedelta(days=window_days)
    if start < first:
        return f"--start must be on or after {first} (the {window_days}-day window)"
    if end > today + timedelta(days=1):
        return f"--end must be on or before {today + timedelta(days=1)}"
    return None


PROBE_MAX_QUERIES = 10


def _probe(cfg: Config, raw: str) -> int:
    """Run up to PROBE_MAX_QUERIES small SoQL queries and log each result as one JSON line.

    The runner's workspace cannot reach SODA, so live API semantics are checked through
    the `probe` workflow (D66). Exit 2 for bad input, 1 if a query fails."""
    logger = log.get("sla_watch.probe")
    try:
        queries = json.loads(raw)
    except json.JSONDecodeError as exc:
        log.event(logger, "probe_bad_input", error=str(exc)[:200])
        return 2
    if (
        not isinstance(queries, list)
        or not 1 <= len(queries) <= PROBE_MAX_QUERIES
        or not all(
            isinstance(q, dict) and all(isinstance(v, str) for v in q.values()) for q in queries
        )
    ):
        log.event(logger, "probe_bad_input", error=f"need 1..{PROBE_MAX_QUERIES} string maps")
        return 2
    client = _client(cfg)
    failed = False
    for i, q in enumerate(queries):
        try:
            rows = client.probe(q)
        except SodaError as exc:
            log.event(logger, "probe_failed", query=i, params=q, error=str(exc)[:300])
            failed = True
            continue
        log.event(logger, "probe_result", query=i, params=q, n=len(rows), rows=rows)
    return 1 if failed else 0


def _reconcile(conn: sqlite3.Connection, cfg: Config, max_deletes: int) -> int:
    logger = log.get("sla_watch.reconcile")
    try:
        res = reconcile.run(conn, _client(cfg), cfg, max_deletes=max_deletes)
    except (reconcile.ReconcileRefused, SodaError) as exc:
        log.event(logger, "reconcile_refused", error=str(exc)[:300])
        return 1
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(
                f"\nReconcile: pruned {res.pruned_rows} rows; {len(res.days_with_surplus)} of "
                f"{res.days_checked} days had surplus rows; {res.deleted} flagged deleted, "
                f"{res.restored} restored.\n"
            )
    return 0


def _state_offline(args: argparse.Namespace, cfg: Config) -> int:
    logger = log.get("sla_watch.state")
    if args.state_cmd == "pick":
        names = [line.strip() for line in sys.stdin if line.strip()]
        out = {
            "newest": state.newest(names),
            "delete": state.prune(names, keep=args.keep, protect=args.protect),
        }
        json.dump(out, sys.stdout)
        sys.stdout.write("\n")
        return 0
    try:
        checksum = state.restore(args.gz, args.sha, cfg.db_path)
    except state.StateError as exc:
        log.event(logger, "state_restore_failed", error=str(exc), asset=args.gz.name)
        return 1
    log.event(logger, "state_restored", asset=args.gz.name, checksum=checksum)
    return 0


def _state_db(args: argparse.Namespace, cfg: Config, conn: sqlite3.Connection, run_id: str) -> int:
    logger = log.get("sla_watch.state")
    if args.state_cmd == "export-site":
        n = state.export_site(conn, args.out)
        log.event(logger, "site_exported", files=n)
        return 0 if n else 4
    conn.close()  # pack reads the file through its own connections
    name = state.asset_name(datetime.now(UTC), run_id)
    try:
        res = state.pack(cfg.db_path, args.out, name)
    except state.StateError as exc:
        log.event(logger, "state_pack_failed", error=str(exc))
        return 1
    log.event(
        logger,
        "state_packed",
        asset=name,
        raw_bytes=res.raw_bytes,
        gz_bytes=res.gz_bytes,
        checksum=res.checksum,
    )
    print(name)
    return 0


def _check(conn: sqlite3.Connection, as_of: datetime) -> int:
    run_id, results = dq.run_checks(conn, as_of)
    logger = log.get("sla_watch.dq")
    for r in results:
        log.event(
            logger,
            "dq_check",
            check_id=r.check_id,
            severity=r.level,
            status=r.status,
            observed=r.observed,
            checked_run_id=run_id,
        )
    if run_id is not None:
        dq.save(conn, run_id, as_of, results)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(dq.markdown_summary(run_id, results))
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path and run_id is not None:
        with open(output_path, "a", encoding="utf-8") as fh:
            fh.write(f"checked_run_id={run_id}\n")
    blocked = dq.blocking(results)
    log.event(logger, "dq_done", blocked=blocked, checked_run_id=run_id)
    return 1 if blocked else 0


def _investigate(cfg: Config, out: Path, run_id: str | None) -> int:
    """Never changes the pipeline verdict: 0 unless the DB cannot be read (D51)."""
    logger = log.get("sla_watch.investigate")
    try:
        conn = investigate.open_readonly(cfg.db_path)
        run_id = run_id or investigate.latest_checked_run(conn)
        findings = investigate.investigate(conn, run_id) if run_id else []
    except (OSError, sqlite3.Error) as exc:
        log.event(logger, "investigate_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        return 1
    files = investigate.write(out, run_id, findings)
    # Only our own ids and counts go to stdout/logs; source text stays in the files (D55).
    log.event(
        logger,
        "investigate_done",
        checked_run_id=run_id,
        findings={f.check_id: f.status for f in findings},
        hypotheses=sum(len(f.hypotheses) for f in findings),
        issue_files=[p.name for p in files],
    )
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(
                f"\nInvestigator: {len(files)} issue bodies for run `{run_id}` "
                "(artifact `investigation`).\n"
            )
    return 0


def _report(
    conn: sqlite3.Connection,
    out: Path,
    as_of: datetime,
    previous: Path | None,
    bootstrap: bool,
    save_site: bool = False,
) -> int:
    logger = log.get("sla_watch.report")
    try:
        code, status = report.build(conn, out, as_of, previous, bootstrap)
    except report.PreviousSiteError as exc:
        log.event(logger, "report_refused", error=str(exc))
        return report.EXIT_NO_PREVIOUS
    sizes = {p.name: p.stat().st_size for p in sorted(out.iterdir()) if p.is_file()}
    log.event(
        logger,
        "report_written",
        stale=status["stale"],
        blocked_by=status["blocked_by"],
        degraded=status["degraded_count"],
        pipeline_lag_hours=status["pipeline_lag_hours"],
        bytes=sizes,
    )
    if save_site:
        state.save_site(conn, out)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
