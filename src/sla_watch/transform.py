"""Full-rebuild transforms: raw_requests -> fct_requests -> mart_closure_weekly -> degradation.

Design refs: D5 (mature-cohort "% closed within N days"), D6 (close_quality flags),
D16 (degradation needs a minimum cohort size on both sides of the comparison),
D7 (floating NY local time -> UTC durations, NY-local week boundaries), D9 (full rebuild
in one transaction, so a re-run is byte-for-byte identical for the same input + as_of).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
THRESHOLDS_DAYS = (3, 7, 14)
INSTANT_CLOSE_SECONDS = 60
SENTINEL_MAX_YEAR = 1901

# Degradation (D16): compare the latest week that is mature for DEGRADATION_DAYS with the
# pooled rate of the BASELINE_WEEKS mature weeks before it, per community board x agency x
# complaint type. Pooling (sum closed / sum requests) keeps one tiny week from swinging
# the baseline; MIN_COHORT applies to the latest week and to the pooled baseline.
DEGRADATION_DAYS = 7
BASELINE_WEEKS = 4
MIN_COHORT = 30
MIN_DROP_PP = 10.0  # percentage points

TRANSFORM_SCHEMA = """
DROP TABLE IF EXISTS fct_requests;
CREATE TABLE fct_requests (
    unique_key        TEXT PRIMARY KEY,
    agency            TEXT NOT NULL,
    complaint_type    TEXT NOT NULL,
    borough           TEXT NOT NULL,
    community_board   TEXT NOT NULL,
    status            TEXT NOT NULL,
    created_utc       TEXT NOT NULL,
    closed_utc        TEXT,
    created_week      TEXT NOT NULL,   -- Monday (NY local) of the created date
    close_seconds     INTEGER,         -- NULL when open or close_quality != 'ok'
    is_closed         INTEGER NOT NULL,
    close_quality     TEXT NOT NULL,
    stale_quarantined INTEGER NOT NULL
);
CREATE INDEX ix_fct_cohort ON fct_requests(created_week, agency, complaint_type);

DROP TABLE IF EXISTS mart_closure_weekly;
CREATE TABLE mart_closure_weekly (
    created_week    TEXT NOT NULL,
    agency          TEXT NOT NULL,
    complaint_type  TEXT NOT NULL,
    borough         TEXT NOT NULL,
    community_board TEXT NOT NULL,
    requests        INTEGER NOT NULL,  -- usable rows (close_quality ok, not stale)
    open_requests   INTEGER NOT NULL,
    excluded_rows   INTEGER NOT NULL,  -- bad close quality or stale version
    closed_3d       INTEGER NOT NULL,
    closed_7d       INTEGER NOT NULL,
    closed_14d      INTEGER NOT NULL,
    pct_3d          REAL,              -- NULL until the cohort is mature for N
    pct_7d          REAL,
    pct_14d         REAL,
    PRIMARY KEY (created_week, agency, complaint_type, borough, community_board)
);

DROP TABLE IF EXISTS mart_degradation;
CREATE TABLE mart_degradation (
    community_board   TEXT NOT NULL,
    agency            TEXT NOT NULL,
    complaint_type    TEXT NOT NULL,
    latest_week       TEXT NOT NULL,   -- latest cohort mature for DEGRADATION_DAYS
    latest_requests   INTEGER NOT NULL,
    latest_pct        REAL,
    baseline_weeks    INTEGER NOT NULL, -- weeks with data in the baseline window
    baseline_requests INTEGER NOT NULL,
    baseline_pct      REAL,
    drop_pp           REAL,            -- baseline_pct - latest_pct, in percentage points
    status            TEXT NOT NULL,   -- degraded | ok | insufficient_data
    PRIMARY KEY (community_board, agency, complaint_type)
);
"""


@dataclass(frozen=True)
class TransformResult:
    fct_rows: int
    mart_rows: int
    quality_counts: dict[str, int]
    degradation_counts: dict[str, int]
    checksum: str


def to_utc(local: str, *, fold: int = 0) -> datetime:
    """Floating NY local 'YYYY-MM-DDTHH:MM:SS' -> aware UTC datetime.

    Ambiguous fall-back times use `fold` (0 = first occurrence, EDT). Non-existent
    spring-forward times are shifted forward by zoneinfo, which is the 311 behaviour.
    """
    naive = datetime.fromisoformat(local)
    return naive.replace(tzinfo=NY, fold=fold).astimezone(UTC)


def _is_ambiguous(local: str) -> bool:
    naive = datetime.fromisoformat(local)
    return (
        naive.replace(tzinfo=NY, fold=0).utcoffset() != naive.replace(tzinfo=NY, fold=1).utcoffset()
    )


def week_start(local: str) -> date:
    d = datetime.fromisoformat(local).date()
    return d - timedelta(days=d.weekday())


def normalise_community_board(value: str | None) -> str:
    if value is None or not value.strip() or value.strip().lower().startswith("0 unspecified"):
        return "Unspecified"
    return value.strip()


def classify(
    created: str, closed: str | None, status: str, as_of: datetime
) -> tuple[str, datetime, datetime | None]:
    """Return (close_quality, created_utc, closed_utc)."""
    created_utc = to_utc(created)
    if datetime.fromisoformat(created).year <= SENTINEL_MAX_YEAR:
        return "sentinel_date", created_utc, None
    if closed is None:
        quality = "closed_no_date" if status.strip().lower() == "closed" else "ok"
        return quality, created_utc, None
    if datetime.fromisoformat(closed).year <= SENTINEL_MAX_YEAR:
        return "sentinel_date", created_utc, None
    closed_utc = to_utc(closed)
    if closed_utc < created_utc and _is_ambiguous(closed):
        # Fall-back hour: the second occurrence (EST) is the only consistent reading.
        closed_utc = to_utc(closed, fold=1)
    if closed_utc > as_of:
        return "future_close", created_utc, closed_utc
    if closed_utc < created_utc:
        return "close_before_create", created_utc, closed_utc
    if (closed_utc - created_utc).total_seconds() < INSTANT_CLOSE_SECONDS:
        return "instant_close", created_utc, closed_utc
    return "ok", created_utc, closed_utc


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def rebuild(conn: sqlite3.Connection, as_of: datetime) -> TransformResult:
    """Rebuild fct_requests and mart_closure_weekly from raw_requests in one transaction."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    as_of = as_of.astimezone(UTC)
    quality_counts: dict[str, int] = {}
    conn.execute("BEGIN IMMEDIATE")
    try:
        # executescript would COMMIT the open transaction, so run statements one by one.
        for stmt in filter(None, (s.strip() for s in TRANSFORM_SCHEMA.split(";"))):
            conn.execute(stmt)
        raw = conn.execute(
            "SELECT unique_key, agency, complaint_type, borough, community_board, status, "
            "created_date, closed_date, stale_quarantined FROM raw_requests "
            "WHERE deleted_at_source = 0 ORDER BY unique_key"
        ).fetchall()
        for r in raw:
            quality, created_utc, closed_utc = classify(
                r["created_date"], r["closed_date"], r["status"], as_of
            )
            quality_counts[quality] = quality_counts.get(quality, 0) + 1
            close_seconds = (
                int((closed_utc - created_utc).total_seconds())
                if quality == "ok" and closed_utc is not None
                else None
            )
            conn.execute(
                "INSERT INTO fct_requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r["unique_key"],
                    r["agency"],
                    r["complaint_type"],
                    (r["borough"] or "Unspecified").strip() or "Unspecified",
                    normalise_community_board(r["community_board"]),
                    r["status"],
                    _iso(created_utc),
                    _iso(closed_utc),
                    week_start(r["created_date"]).isoformat(),
                    close_seconds,
                    int(closed_utc is not None and quality == "ok"),
                    quality,
                    r["stale_quarantined"],
                ),
            )
        _build_mart(conn, as_of)
        _build_degradation(conn, as_of)
        degradation_counts = {
            str(status): int(n)
            for status, n in conn.execute(
                "SELECT status, COUNT(*) FROM mart_degradation GROUP BY status ORDER BY status"
            )
        }
        fct_rows = int(conn.execute("SELECT COUNT(*) FROM fct_requests").fetchone()[0])
        mart_rows = int(conn.execute("SELECT COUNT(*) FROM mart_closure_weekly").fetchone()[0])
        checksum = mart_checksum(conn)
        # Wall clock, not as_of: `check` compares it with the latest batch's finished_at
        # to refuse checking marts built before the newest load.
        conn.execute(
            "INSERT INTO pipeline_state(key, value) VALUES ('transform_built_at', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (datetime.now(UTC).isoformat(timespec="seconds"),),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return TransformResult(
        fct_rows, mart_rows, dict(sorted(quality_counts.items())), degradation_counts, checksum
    )


def _build_mart(conn: sqlite3.Connection, as_of: datetime) -> None:
    usable = "(close_quality = 'ok' AND stale_quarantined = 0)"
    within = ", ".join(
        f"SUM(CASE WHEN {usable} AND close_seconds <= {n * 86400} THEN 1 ELSE 0 END)"
        for n in THRESHOLDS_DAYS
    )
    conn.execute(
        "INSERT INTO mart_closure_weekly (created_week, agency, complaint_type, borough, "
        "community_board, requests, open_requests, excluded_rows, closed_3d, closed_7d, "
        "closed_14d) "
        "SELECT created_week, agency, complaint_type, borough, community_board, "
        f"SUM(CASE WHEN {usable} THEN 1 ELSE 0 END), "
        f"SUM(CASE WHEN {usable} AND is_closed = 0 THEN 1 ELSE 0 END), "
        f"SUM(CASE WHEN {usable} THEN 0 ELSE 1 END), {within} "
        "FROM fct_requests GROUP BY created_week, agency, complaint_type, borough, "
        "community_board"
    )
    # A cohort is mature for N once its last possible request (week start + 7d) is N days old.
    for n in THRESHOLDS_DAYS:
        cutoff = (as_of.astimezone(NY).date() - timedelta(days=7 + n)).isoformat()
        conn.execute(
            f"UPDATE mart_closure_weekly SET pct_{n}d = "
            f"CASE WHEN requests > 0 THEN ROUND(1.0 * closed_{n}d / requests, 4) END "
            "WHERE created_week <= ?",
            (cutoff,),
        )


def latest_mature_week(as_of: datetime, days: int = DEGRADATION_DAYS) -> date:
    """Monday of the newest NY-local created week whose every request is `days` old."""
    cutoff = as_of.astimezone(NY).date() - timedelta(days=7 + days)
    return cutoff - timedelta(days=cutoff.weekday())


def degradation_status(
    latest_requests: int, latest_pct: float | None, baseline_requests: int, drop_pp: float | None
) -> str:
    if latest_requests < MIN_COHORT or baseline_requests < MIN_COHORT or latest_pct is None:
        return "insufficient_data"
    if drop_pp is not None and drop_pp >= MIN_DROP_PP:
        return "degraded"
    return "ok"


def _build_degradation(conn: sqlite3.Connection, as_of: datetime) -> None:
    latest = latest_mature_week(as_of)
    first_base = latest - timedelta(weeks=BASELINE_WEEKS)
    n = DEGRADATION_DAYS
    rows = conn.execute(
        "SELECT community_board, agency, complaint_type, "
        f"SUM(CASE WHEN created_week = :latest THEN requests ELSE 0 END), "
        f"SUM(CASE WHEN created_week = :latest THEN closed_{n}d ELSE 0 END), "
        "COUNT(DISTINCT CASE WHEN created_week < :latest AND requests > 0 "
        "THEN created_week END), "
        f"SUM(CASE WHEN created_week < :latest THEN requests ELSE 0 END), "
        f"SUM(CASE WHEN created_week < :latest THEN closed_{n}d ELSE 0 END) "
        "FROM mart_closure_weekly WHERE created_week BETWEEN :first AND :latest "
        "GROUP BY community_board, agency, complaint_type "
        "ORDER BY community_board, agency, complaint_type",
        {"latest": latest.isoformat(), "first": first_base.isoformat()},
    ).fetchall()
    for cb, agency, ctype, l_req, l_closed, b_weeks, b_req, b_closed in rows:
        l_pct = round(100.0 * l_closed / l_req, 2) if l_req else None
        b_pct = round(100.0 * b_closed / b_req, 2) if b_req else None
        drop = round(b_pct - l_pct, 2) if l_pct is not None and b_pct is not None else None
        conn.execute(
            "INSERT INTO mart_degradation VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                cb,
                agency,
                ctype,
                latest.isoformat(),
                l_req,
                l_pct,
                b_weeks,
                b_req,
                b_pct,
                drop,
                degradation_status(l_req, l_pct, b_req, drop),
            ),
        )


def mart_checksum(conn: sqlite3.Connection) -> str:
    digest = hashlib.sha256()
    for table, key in (
        ("fct_requests", "unique_key"),
        ("mart_closure_weekly", "1,2,3,4,5"),
        ("mart_degradation", "1,2,3"),
    ):
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY {key}"):
            digest.update(json.dumps([table, *row], default=str).encode())
    return digest.hexdigest()
