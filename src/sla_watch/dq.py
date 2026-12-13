"""Data-quality suite: decide whether the latest load is fit to publish (write-audit-publish).

Design: docs/plan-m2c-dq.md, decisions D22-D27. Every check reads only SQLite (the source
count is captured at extract time), so `check` works offline and is repeatable for the
same state and `as_of`. Results are stored per (run_id, check_id) with an evidence
`details` dict that the investigator (M4) turns into an issue.

Status per check: pass | warn | fail | skipped (not enough history) | error (the check
could not run). `fail` and `error` block publishing.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sla_watch import log

logger = log.get(__name__)
NY = ZoneInfo("America/New_York")

# completeness (fail): share of source rows in the window that did not land.
MISSING_WARN, MISSING_FAIL = 0.001, 0.01
EXTRA_WARN = 0.005  # landed > source: deletes at source not reconciled yet
# contract (fail): share of fetched rows quarantined in the checked run.
QUARANTINE_FAIL = 0.01
MIN_CONTRACT_ROWS = 200
# freshness (warn only, D24): source lag is reported, never counted against the pipeline.
UPDATE_LAG_WARN_H = 26.0
CREATED_LAG_WARN_H = 48.0
# volume (warn): day D-2 vs the median of the same weekday over 4 prior weeks.
VOLUME_LOW, VOLUME_HIGH = 0.5, 2.0
VOLUME_LAG_DAYS = 2
HISTORY_DAYS = 28
# new_complaint_types (warn): "new" = not seen in the NEW_TYPE_LOOKBACK_DAYS before the
# checked day (D72). Fixed, so the answer doesn't depend on warehouse age or prune
# weekday; 84 + VOLUME_LAG_DAYS (2) = 86 days fits a fresh 90-day bootstrap.
NEW_TYPE_LOOKBACK_DAYS = 84
# bad_close_rate (warn): agency's last-7-day bad-close share vs its own prior 28 days.
BAD_CLOSE_RISE_PP = 10.0
BAD_CLOSE_MIN_ROWS = 30

BLOCKING = {"fail", "error"}


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    level: str
    status: str
    observed: float | None = None
    warn_threshold: float | None = None
    fail_threshold: float | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Context:
    as_of: datetime
    batch: sqlite3.Row  # latest incremental batch
    run_batch_ids: list[str]  # succeeded batches of the same run

    @property
    def run_id(self) -> str:
        return str(self.batch["run_id"])

    @property
    def ny_day(self) -> date:
        return self.as_of.astimezone(NY).date()


# ---------------------------------------------------------------- pure rules (unit-tested)


def completeness_status(source: int, landed: int) -> tuple[str, float]:
    """Return (status, missing_share). Negative share = more landed than at source."""
    if source <= 0:
        return "fail", 1.0
    missing = (source - landed) / source
    if missing > MISSING_FAIL:
        return "fail", missing
    if missing > MISSING_WARN or -missing > EXTRA_WARN:
        return "warn", missing
    return "pass", missing


def contract_status(fetched: int, quarantined: int) -> tuple[str, float | None]:
    if fetched < MIN_CONTRACT_ROWS:
        return "skipped", None
    share = quarantined / fetched
    if share > QUARANTINE_FAIL:
        return "fail", share
    return ("warn" if quarantined else "pass"), share


def volume_status(count: int, baseline: list[int]) -> tuple[str, float | None]:
    usable = [b for b in baseline if b > 0]
    if len(usable) < 2:
        return "skipped", None
    ratio = count / statistics.median(usable)
    return ("warn" if ratio < VOLUME_LOW or ratio > VOLUME_HIGH else "pass"), ratio


def lag_hours(now: datetime, then: datetime) -> float:
    return round((now - then).total_seconds() / 3600, 2)


# ---------------------------------------------------------------- helpers


def _ny_floating_to_utc(local: str) -> datetime:
    return datetime.fromisoformat(local).replace(tzinfo=NY).astimezone(UTC)


def _has_history(conn: sqlite3.Connection, first_needed: date) -> bool:
    row = conn.execute(
        "SELECT MIN(created_date) FROM raw_requests WHERE deleted_at_source = 0"
    ).fetchone()
    return row[0] is not None and str(row[0])[:10] <= first_needed.isoformat()


def _counts_by_day_agency(conn: sqlite3.Connection, days: list[date]) -> dict[str, dict[str, int]]:
    """{day: {agency: n}} for NY-local created days (created_date is floating NY time)."""
    out: dict[str, dict[str, int]] = {d.isoformat(): {} for d in days}
    marks = ",".join("?" * len(days))
    for day, agency, n in conn.execute(
        f"SELECT substr(created_date, 1, 10) AS d, agency, COUNT(*) FROM raw_requests "
        f"WHERE deleted_at_source = 0 AND d IN ({marks}) GROUP BY d, agency",
        [d.isoformat() for d in days],
    ):
        out[str(day)][str(agency)] = int(n)
    return out


# ---------------------------------------------------------------- checks


def check_completeness(conn: sqlite3.Connection, ctx: Context) -> CheckResult:
    b = ctx.batch
    base = {
        "batch_id": b["batch_id"],
        "window_start": b["window_start"],
        "count_cutoff": b["count_cutoff"],
    }
    if b["window_start"] is None or b["source_count"] is None:
        return CheckResult(
            "completeness",
            "fail",
            "error",
            details={**base, "error": "source count missing for this batch (count failed)"},
        )
    ws, cutoff, source = str(b["window_start"]), str(b["count_cutoff"]), int(b["source_count"])
    landed_raw = int(
        conn.execute(
            "SELECT COUNT(*) FROM raw_requests WHERE deleted_at_source = 0 "
            "AND created_date >= ? AND created_date < ?",
            (ws, cutoff),
        ).fetchone()[0]
    )
    # Quarantined rows exist at source too; counting them as missing would make one bad
    # batch trip two checks (D23). Count each key once, and only if not landed already.
    landed_quarantined = int(
        conn.execute(
            "SELECT COUNT(DISTINCT q.unique_key) FROM quarantine q "
            "WHERE q.unique_key IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM raw_requests r WHERE r.unique_key = q.unique_key) "
            "AND substr(json_extract(q.payload, '$.created_date'), 1, 19) >= ? "
            "AND substr(json_extract(q.payload, '$.created_date'), 1, 19) < ?",
            (ws, cutoff),
        ).fetchone()[0]
    )
    landed = landed_raw + landed_quarantined
    status, missing = completeness_status(source, landed)
    return CheckResult(
        "completeness",
        "fail",
        status,
        observed=round(missing, 6),
        warn_threshold=MISSING_WARN,
        fail_threshold=MISSING_FAIL,
        details={
            **base,
            "source_count": source,
            "landed_raw": landed_raw,
            "landed_quarantined": landed_quarantined,
            "missing_rows": source - landed,
        },
    )


def check_contract(conn: sqlite3.Connection, ctx: Context) -> CheckResult:
    ids = ctx.run_batch_ids
    marks = ",".join("?" * len(ids))
    fetched, quarantined = conn.execute(
        f"SELECT COALESCE(SUM(rows_fetched), 0), COALESCE(SUM(rows_quarantined), 0) "
        f"FROM batches WHERE batch_id IN ({marks})",
        ids,
    ).fetchone()
    status, share = contract_status(int(fetched), int(quarantined))
    reasons = [
        {"reason": str(r), "rows": int(n)}
        for r, n in conn.execute(
            f"SELECT reason, COUNT(*) AS n FROM quarantine WHERE last_batch_id IN ({marks}) "
            "GROUP BY reason ORDER BY n DESC, reason LIMIT 5",
            ids,
        )
    ]
    samples = [
        str(k)
        for (k,) in conn.execute(
            f"SELECT unique_key FROM quarantine WHERE last_batch_id IN ({marks}) "
            "ORDER BY unique_key LIMIT 5",
            ids,
        )
    ]
    return CheckResult(
        "contract",
        "fail",
        status,
        observed=None if share is None else round(share, 6),
        warn_threshold=0.0,
        fail_threshold=QUARANTINE_FAIL,
        details={
            "batch_ids": ids,
            "rows_fetched": int(fetched),
            "rows_quarantined": int(quarantined),
            "min_rows": MIN_CONTRACT_ROWS,
            "top_reasons": reasons,
            "sample_unique_keys": samples,
        },
    )


def check_freshness(conn: sqlite3.Connection, ctx: Context) -> CheckResult:
    max_upd, max_created = conn.execute(
        "SELECT MAX(source_updated_at), MAX(created_date) FROM raw_requests "
        "WHERE deleted_at_source = 0"
    ).fetchone()
    if max_upd is None:
        return CheckResult("freshness", "warn", "skipped", details={"reason": "no rows"})
    upd_lag = lag_hours(ctx.as_of, datetime.fromisoformat(str(max_upd).replace("Z", "+00:00")))
    # A bulk republish refreshes :updated_at on old rows, so also watch new requests (D24).
    created_lag = lag_hours(ctx.as_of, _ny_floating_to_utc(str(max_created)))
    stale = upd_lag > UPDATE_LAG_WARN_H or created_lag > CREATED_LAG_WARN_H
    return CheckResult(
        "freshness",
        "warn",
        "warn" if stale else "pass",
        observed=upd_lag,
        warn_threshold=UPDATE_LAG_WARN_H,
        details={
            "max_source_updated_at": max_upd,
            "update_lag_hours": upd_lag,
            "max_created_date": max_created,
            "created_lag_hours": created_lag,
            "created_lag_warn_hours": CREATED_LAG_WARN_H,
        },
    )


def _volume_day(ctx: Context) -> date:
    # D-2: yesterday's rows keep arriving for about a day (D25).
    return ctx.ny_day - timedelta(days=VOLUME_LAG_DAYS)


def check_volume(conn: sqlite3.Connection, ctx: Context) -> CheckResult:
    day = _volume_day(ctx)
    base_days = [day - timedelta(weeks=k) for k in range(1, 5)]
    if not _has_history(conn, base_days[-1]):
        return CheckResult("volume", "warn", "skipped", details={"reason": "history < 28 days"})
    counts = _counts_by_day_agency(conn, [day, *base_days])
    today = sum(counts[day.isoformat()].values())
    baseline = [sum(counts[d.isoformat()].values()) for d in base_days]
    status, ratio = volume_status(today, baseline)
    agencies = sorted({a for per_day in counts.values() for a in per_day})
    stats: list[tuple[float, str, int, float]] = []
    for a in agencies:
        med = float(statistics.median([counts[d.isoformat()].get(a, 0) for d in base_days]))
        n = counts[day.isoformat()].get(a, 0)
        stats.append((-abs(n - med), a, n, med))
    deltas = [{"agency": a, "count": n, "median": med} for _, a, n, med in sorted(stats)]
    return CheckResult(
        "volume",
        "warn",
        status,
        observed=None if ratio is None else round(ratio, 4),
        warn_threshold=VOLUME_LOW,
        details={
            "day": day.isoformat(),
            "count": today,
            "baseline_days": {d.isoformat(): n for d, n in zip(base_days, baseline, strict=True)},
            "allowed_ratio": [VOLUME_LOW, VOLUME_HIGH],
            "top_agency_deltas": deltas[:5],
        },
    )


def check_new_complaint_types(conn: sqlite3.Connection, ctx: Context) -> CheckResult:
    day = _volume_day(ctx)
    first = day - timedelta(days=NEW_TYPE_LOOKBACK_DAYS)
    if not _has_history(conn, first):
        return CheckResult(
            "new_complaint_types",
            "warn",
            "skipped",
            details={"reason": f"history < {NEW_TYPE_LOOKBACK_DAYS} days"},
        )
    # A 28-day lookback warned on every reappearance of rare known types: DEP "Dry
    # Weather Discharge" has ~10 rows since 2025 with ~6-week gaps (D72, issue #7).
    next_day = day + timedelta(days=1)
    rows = conn.execute(
        "SELECT complaint_type, agency, COUNT(*) AS n FROM raw_requests "
        "WHERE deleted_at_source = 0 AND created_date >= ? AND created_date < ? "
        "AND complaint_type NOT IN (SELECT complaint_type FROM raw_requests "
        "  WHERE deleted_at_source = 0 AND created_date >= ? AND created_date < ?) "
        "GROUP BY complaint_type, agency ORDER BY n DESC, complaint_type LIMIT 10",
        (
            f"{day.isoformat()}T00:00:00",
            f"{next_day.isoformat()}T00:00:00",
            f"{first.isoformat()}T00:00:00",
            f"{day.isoformat()}T00:00:00",
        ),
    ).fetchall()
    new = [{"complaint_type": t, "agency": a, "rows": int(n)} for t, a, n in rows]
    return CheckResult(
        "new_complaint_types",
        "warn",
        "warn" if new else "pass",
        observed=float(len(new)),
        warn_threshold=0.0,
        details={
            "day": day.isoformat(),
            "lookback_days": NEW_TYPE_LOOKBACK_DAYS,
            "new_types": new,
        },
    )


def check_bad_close_rate(conn: sqlite3.Connection, ctx: Context) -> CheckResult:
    """Per agency: bad-close share of the last 7 NY days vs that agency's prior 28 (D26)."""
    end = ctx.ny_day
    recent_start = end - timedelta(days=7)
    base_start = recent_start - timedelta(days=HISTORY_DAYS)
    if not _has_history(conn, base_start):
        return CheckResult(
            "bad_close_rate", "warn", "skipped", details={"reason": "history < 35 days"}
        )
    rows = conn.execute(
        "SELECT f.agency, "
        "  SUM(r.created_date >= :rs), SUM(r.created_date >= :rs AND f.close_quality != 'ok'), "
        "  SUM(r.created_date < :rs), SUM(r.created_date < :rs AND f.close_quality != 'ok') "
        "FROM fct_requests f JOIN raw_requests r USING (unique_key) "
        "WHERE r.created_date >= :bs AND r.created_date < :end "
        "GROUP BY f.agency ORDER BY f.agency",
        {
            "rs": f"{recent_start.isoformat()}T00:00:00",
            "bs": f"{base_start.isoformat()}T00:00:00",
            "end": f"{end.isoformat()}T00:00:00",
        },
    ).fetchall()
    flagged = []
    worst = 0.0
    for agency, r_n, r_bad, b_n, b_bad in rows:
        if r_n < BAD_CLOSE_MIN_ROWS or b_n < BAD_CLOSE_MIN_ROWS:
            continue
        r_pct, b_pct = 100.0 * r_bad / r_n, 100.0 * b_bad / b_n
        rise = round(r_pct - b_pct, 2)
        worst = max(worst, rise)
        if rise >= BAD_CLOSE_RISE_PP:
            samples = [
                str(k)
                for (k,) in conn.execute(
                    "SELECT f.unique_key FROM fct_requests f JOIN raw_requests r "
                    "USING (unique_key) WHERE f.agency = ? AND f.close_quality != 'ok' "
                    "AND r.created_date >= ? ORDER BY f.unique_key LIMIT 5",
                    (agency, f"{recent_start.isoformat()}T00:00:00"),
                )
            ]
            flagged.append(
                {
                    "agency": agency,
                    "recent_pct": round(r_pct, 2),
                    "baseline_pct": round(b_pct, 2),
                    "rise_pp": rise,
                    "recent_rows": int(r_n),
                    "sample_unique_keys": samples,
                }
            )
    return CheckResult(
        "bad_close_rate",
        "warn",
        "warn" if flagged else "pass",
        observed=worst,
        warn_threshold=BAD_CLOSE_RISE_PP,
        details={
            "recent": [recent_start.isoformat(), end.isoformat()],
            "baseline": [base_start.isoformat(), recent_start.isoformat()],
            "flagged_agencies": flagged,
        },
    )


CHECKS: list[Callable[[sqlite3.Connection, Context], CheckResult]] = [
    check_completeness,
    check_contract,
    check_freshness,
    check_volume,
    check_new_complaint_types,
    check_bad_close_rate,
]
_CHECK_LEVELS = {
    "completeness": "fail",
    "contract": "fail",
    "freshness": "warn",
    "volume": "warn",
    "new_complaint_types": "warn",
    "bad_close_rate": "warn",
}


# ---------------------------------------------------------------- runner


def _preconditions(conn: sqlite3.Connection) -> tuple[sqlite3.Row | None, CheckResult]:
    batch = conn.execute(
        "SELECT * FROM batches WHERE kind = 'incremental' ORDER BY started_at DESC, rowid DESC "
        "LIMIT 1"
    ).fetchone()
    if batch is None:
        return None, CheckResult(
            "run_state", "fail", "error", details={"error": "no incremental batch loaded yet"}
        )
    details: dict[str, Any] = {
        "batch_id": batch["batch_id"],
        "batch_status": batch["status"],
        "batch_finished_at": batch["finished_at"],
    }
    if batch["status"] != "succeeded":
        return batch, CheckResult(
            "run_state", "fail", "fail", details={**details, "error": "latest batch not succeeded"}
        )
    built = conn.execute(
        "SELECT value FROM pipeline_state WHERE key = 'transform_built_at'"
    ).fetchone()
    details["transform_built_at"] = None if built is None else built[0]
    if built is None or str(built[0]) < str(batch["finished_at"]):
        return batch, CheckResult(
            "run_state",
            "fail",
            "error",
            details={**details, "error": "marts were built before the latest load; run transform"},
        )
    return batch, CheckResult("run_state", "fail", "pass", details=details)


def run_checks(conn: sqlite3.Connection, as_of: datetime) -> tuple[str | None, list[CheckResult]]:
    """Run all checks; never raises for a single failing check (it becomes `error`)."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    batch, state = _preconditions(conn)
    if batch is None:
        return None, [state]
    if state.status != "pass":
        return str(batch["run_id"]), [state]
    run_ids = [
        str(r[0])
        for r in conn.execute(
            "SELECT batch_id FROM batches WHERE run_id = ? AND status = 'succeeded' "
            "ORDER BY started_at, batch_id",
            (batch["run_id"],),
        )
    ]
    ctx = Context(as_of.astimezone(UTC), batch, run_ids)
    results = [state]
    for check in CHECKS:
        check_id = check.__name__.removeprefix("check_")
        try:
            results.append(check(conn, ctx))
        except Exception as exc:  # a broken check must block publish, not pass silently
            results.append(
                CheckResult(
                    check_id,
                    _CHECK_LEVELS[check_id],
                    "error",
                    details={"error": f"{type(exc).__name__}: {exc}"[:500]},
                )
            )
    return ctx.run_id, results


def save(
    conn: sqlite3.Connection, run_id: str, as_of: datetime, results: list[CheckResult]
) -> None:
    """Store results; re-checking the same run replaces its rows (one row per check)."""
    now = datetime.now(UTC).isoformat(timespec="seconds")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for r in results:
            conn.execute(
                "INSERT OR REPLACE INTO dq_results VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    r.check_id,
                    now,
                    as_of.astimezone(UTC).isoformat(timespec="seconds"),
                    r.level,
                    r.status,
                    r.observed,
                    r.warn_threshold,
                    r.fail_threshold,
                    json.dumps(r.details, sort_keys=True, default=str),
                ),
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def blocking(results: list[CheckResult]) -> bool:
    return any(r.status in BLOCKING for r in results)


def markdown_summary(run_id: str | None, results: list[CheckResult]) -> str:
    verdict = "BLOCKED — do not publish" if blocking(results) else "OK to publish"
    lines = [
        f"### Data quality: {verdict}",
        "",
        f"run `{run_id}`",
        "",
        "| check | level | status | observed | warn | fail |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        lines.append(
            f"| {r.check_id} | {r.level} | **{r.status}** | {_fmt(r.observed)} | "
            f"{_fmt(r.warn_threshold)} | {_fmt(r.fail_threshold)} |"
        )
    return "\n".join(lines) + "\n"


def _fmt(v: float | None) -> str:
    return "" if v is None else f"{v:g}"
