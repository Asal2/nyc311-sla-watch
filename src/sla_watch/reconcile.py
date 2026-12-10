"""Delete reconciliation and row retention (M5a, D58-D63).

`:updated_at` filters never return rows that were removed at source (D8), and rows that
age out of the 90-day window are never read again. `run` therefore does two things:

1. prune: delete rows created before the retention cutoff (window + 30 days, floored to
   a Monday so no weekly cohort is cut in half). Local and idempotent.
2. reconcile: compare per-day row counts at source with the live local rows. Only days
   where we hold MORE rows than the source can contain deletions; for those days the
   keys are read and every key missing from that read is re-checked by `unique_key`
   with no date filter before it is flagged (a row whose created_date moved is not a
   delete). Nothing is written unless every read succeeded and the guards pass.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sla_watch import log
from sla_watch.config import Config
from sla_watch.pipeline import EPOCH, NY, window_start
from sla_watch.soda import SodaClient

logger = log.get(__name__)

RETAIN_MARGIN_DAYS = 30  # retention = window_days + this, floored to Monday (D61)
MAX_DELETES = 1_000  # more confirmed deletes than this in one run -> refuse (D60)
KEY_SELECT = ":id, :updated_at, unique_key"  # keyset paging needs :updated_at and :id
IN_CHUNK = 200


class ReconcileRefused(RuntimeError):
    """A guard refused to apply the result; nothing was changed."""


@dataclass
class ReconcileResult:
    window_start: str
    cutoff: str
    pruned_rows: int = 0
    pruned_quarantine: int = 0
    days_checked: int = 0
    days_with_surplus: list[str] = field(default_factory=list)
    suspects: int = 0
    deleted: int = 0
    restored: int = 0


def retention_cutoff(now_utc: datetime, window_days: int) -> str:
    """NY-local floating midnight of the Monday on or before (today - window - margin)."""
    day = now_utc.astimezone(NY).date() - timedelta(days=window_days + RETAIN_MARGIN_DAYS)
    monday = day - timedelta(days=day.weekday())
    return f"{monday.isoformat()}T00:00:00"


def prune(conn: sqlite3.Connection, cutoff: str) -> tuple[int, int]:
    """Delete raw rows and quarantined payloads created before `cutoff` (one txn)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        raw = conn.execute("DELETE FROM raw_requests WHERE created_date < ?", (cutoff,)).rowcount
        # Quarantined payloads may have no raw row at all, so age them by their own
        # created_date (same expression as the completeness check). Unparseable ones stay.
        q = conn.execute(
            "DELETE FROM quarantine WHERE json_valid(payload) "
            "AND substr(json_extract(payload, '$.created_date'), 1, 19) < ?",
            (cutoff,),
        ).rowcount
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return int(raw), int(q)


def surplus_days(source: dict[str, int], local: dict[str, int]) -> list[str]:
    """Days where we hold more live rows than the source has: only these can hide deletes."""
    return sorted(d for d, n in local.items() if n > source.get(d, 0))


def _local_day_counts(conn: sqlite3.Connection, ws: str, cutoff: str) -> dict[str, int]:
    """Live raw rows plus quarantine-only keys per day: quarantined rows exist at source
    too, and leaving them out would let them mask the same number of deletes (as D23)."""
    rows = conn.execute(
        "SELECT d, COUNT(*) FROM ("
        "  SELECT substr(created_date, 1, 10) AS d FROM raw_requests "
        "  WHERE deleted_at_source = 0 AND created_date >= ? AND created_date < ? "
        "  UNION ALL "
        "  SELECT substr(json_extract(q.payload, '$.created_date'), 1, 10) AS d "
        "  FROM (SELECT unique_key, MIN(payload) AS payload FROM quarantine "
        "        WHERE unique_key IS NOT NULL GROUP BY unique_key) q "
        "  WHERE NOT EXISTS (SELECT 1 FROM raw_requests r WHERE r.unique_key = q.unique_key) "
        "  AND substr(json_extract(q.payload, '$.created_date'), 1, 19) >= ? "
        "  AND substr(json_extract(q.payload, '$.created_date'), 1, 19) < ?"
        ") GROUP BY d",
        (ws, cutoff, ws, cutoff),
    )
    return {str(d): int(n) for d, n in rows}


def _day_keys(client: SodaClient, day: str, cutoff: str) -> set[str]:
    nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    upper = min(f"{nxt}T00:00:00", cutoff)
    where = f"created_date >= '{day}T00:00:00' AND created_date < '{upper}'"
    expected = client.count(where)
    # _day_keys refuses a short read itself (D60), so no end-of-slice count (D67).
    keyed = dataclasses.replace(client, select=KEY_SELECT, confirm_end=False)
    keys = {str(r["unique_key"]) for page in keyed.iter_pages(where, EPOCH) for r in page}
    if len(keys) < expected:
        # A short read (truncated page, proxy cut) must never look like deletions (R7-2).
        raise ReconcileRefused(f"day {day}: read {len(keys)} keys, source counts {expected}")
    return keys


def run(
    conn: sqlite3.Connection,
    client: SodaClient,
    cfg: Config,
    now_utc: datetime | None = None,
    max_deletes: int = MAX_DELETES,
) -> ReconcileResult:
    now_utc = now_utc or datetime.now(UTC)
    ws = window_start(now_utc, cfg.window_days)
    cutoff = now_utc.astimezone(NY).strftime("%Y-%m-%dT%H:%M:%S")
    res = ReconcileResult(window_start=ws, cutoff=cutoff)

    res.pruned_rows, res.pruned_quarantine = prune(conn, retention_cutoff(now_utc, cfg.window_days))
    log.event(
        logger,
        "prune_done",
        rows=res.pruned_rows,
        quarantine=res.pruned_quarantine,
        retention_cutoff=retention_cutoff(now_utc, cfg.window_days),
    )

    source = client.day_counts(f"created_date >= '{ws}' AND created_date < '{cutoff}'")
    local = _local_day_counts(conn, ws, cutoff)
    res.days_checked = len(local)
    res.days_with_surplus = surplus_days(source, local)

    suspects: set[str] = set()
    for day in res.days_with_surplus:
        keys = _day_keys(client, day, cutoff)
        nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        local_keys = {
            str(k)
            for (k,) in conn.execute(
                "SELECT unique_key FROM raw_requests WHERE deleted_at_source = 0 "
                "AND created_date >= ? AND created_date < ? AND created_date < ?",
                (f"{day}T00:00:00", f"{nxt}T00:00:00", cutoff),
            )
        }
        suspects |= local_keys - keys
    res.suspects = len(suspects)

    # Confirm by key with no date filter: a row whose created_date moved still exists (R7-1).
    to_delete = suspects - client.keys_present(sorted(suspects), IN_CHUNK)
    flagged = [
        str(k)
        for (k,) in conn.execute(
            "SELECT unique_key FROM raw_requests WHERE deleted_at_source = 1 "
            "AND created_date >= ? AND created_date < ?",
            (ws, cutoff),
        )
    ]
    to_restore = client.keys_present(sorted(flagged), IN_CHUNK)

    if len(to_delete) > max_deletes:
        raise ReconcileRefused(
            f"{len(to_delete)} confirmed deletes exceed the limit of {max_deletes}; "
            "nothing changed (rerun with --max-deletes after checking the source)"
        )
    conn.execute("BEGIN IMMEDIATE")
    try:
        for chunk in _chunks(sorted(to_delete), 500):
            conn.execute(
                f"UPDATE raw_requests SET deleted_at_source = 1 "
                f"WHERE unique_key IN ({','.join('?' * len(chunk))})",
                chunk,
            )
        for chunk in _chunks(sorted(to_restore), 500):
            conn.execute(
                f"UPDATE raw_requests SET deleted_at_source = 0 "
                f"WHERE unique_key IN ({','.join('?' * len(chunk))})",
                chunk,
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    res.deleted, res.restored = len(to_delete), len(to_restore)
    log.event(logger, "reconcile_done", **dataclasses.asdict(res))
    return res


def _chunks(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]
