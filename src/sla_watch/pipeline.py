"""Extract-load orchestration: created_date-sliced incremental runs and backfills.

SODA sorts the whole matching set by (:updated_at, :id) before it returns page 1, and
times out when a created_date window holds more than ~14 days (live, 2026-12-08). Every
extract is therefore split into SLICE_DAYS-day created_date slices (D48).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sla_watch import log, warehouse
from sla_watch.config import Config
from sla_watch.model import validate
from sla_watch.soda import Row, SodaClient, SodaError

logger = log.get(__name__)
NY = ZoneInfo("America/New_York")
EPOCH = "1970-01-01T00:00:00.000Z"
# ~70k rows per slice at current volumes: half the 14-day size that worked live (D48).
SLICE_DAYS = 7


@dataclass
class BatchResult:
    batch_id: str
    kind: str
    fetched: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    quarantined: int = 0
    watermark_before: str | None = None
    watermark_after: str | None = None
    landing_sha256: str | None = None


def window_start(now_utc: datetime, window_days: int) -> str:
    """Start of the rolling window as a NY-local floating timestamp (midnight)."""
    local_day = now_utc.astimezone(NY).date() - timedelta(days=window_days)
    return f"{local_day.isoformat()}T00:00:00"


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _begin_batch(conn: sqlite3.Connection, run_id: str, kind: str, wm_before: str | None) -> str:
    batch_id = f"{kind}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    conn.execute(
        "INSERT INTO batches(batch_id, run_id, kind, started_at, watermark_before) "
        "VALUES (?, ?, ?, ?, ?)",
        (batch_id, run_id, kind, datetime.now(UTC).isoformat(timespec="seconds"), wm_before),
    )
    return batch_id


def _process_page(conn: sqlite3.Connection, page: list[Row], result: BatchResult) -> None:
    """Validate + upsert one page in one transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        valid = []
        for raw in page:
            rec, reason = validate(raw)
            if rec is None:
                warehouse.quarantine(conn, result.batch_id, raw, reason or "invalid")
                result.quarantined += 1
            else:
                valid.append(rec)
        counts = warehouse.upsert(conn, valid, result.batch_id)
        result.fetched += len(page)
        result.inserted += counts["inserted"]
        result.updated += counts["updated"]
        result.unchanged += counts["unchanged"]
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _finish_batch(conn: sqlite3.Connection, r: BatchResult, status: str) -> None:
    conn.execute(
        "UPDATE batches SET finished_at=?, rows_fetched=?, rows_inserted=?, rows_updated=?, "
        "rows_unchanged=?, rows_quarantined=?, watermark_after=?, status=? WHERE batch_id=?",
        (
            datetime.now(UTC).isoformat(timespec="seconds"),
            r.fetched,
            r.inserted,
            r.updated,
            r.unchanged,
            r.quarantined,
            r.watermark_after,
            status,
            r.batch_id,
        ),
    )


def _run_batch(
    conn: sqlite3.Connection,
    pages: Callable[[], Iterable[list[Row]]],
    result: BatchResult,
    landing_dir: Path | None,
    new_watermark: Callable[[], tuple[str, str] | None] | None = None,
) -> BatchResult:
    """Load every page; on success, set the watermark (if any) and mark the batch
    succeeded in ONE transaction (D2, R5-4)."""
    sink = None
    digest = hashlib.sha256()
    if landing_dir is not None:
        landing_dir.mkdir(parents=True, exist_ok=True)
        sink = (landing_dir / f"{result.batch_id}.jsonl").open("w", encoding="utf-8")
    try:
        for page in pages():
            if sink is not None:
                for raw in page:
                    line = json.dumps(raw, sort_keys=True) + "\n"
                    sink.write(line)
                    digest.update(line.encode())
            _process_page(conn, page, result)
    except BaseException:
        _finish_batch(conn, result, "failed")
        raise
    finally:
        if sink is not None:
            sink.close()
    result.landing_sha256 = digest.hexdigest() if sink is not None else None
    conn.execute("BEGIN IMMEDIATE")
    try:
        wm = new_watermark() if new_watermark is not None else None
        if wm is not None:
            warehouse.set_watermark(conn, wm[0], wm[1])
            result.watermark_after = wm[0]
        _finish_batch(conn, result, "succeeded")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if landing_dir is not None:
        manifest = {**result.__dict__}
        (landing_dir / f"{result.batch_id}.manifest.json").write_text(
            json.dumps(manifest, indent=2)
        )
    log.event(logger, "batch_done", **result.__dict__)
    return result


def day_slices(start: date, end: date, days: int = SLICE_DAYS) -> list[tuple[date, date]]:
    """Half-open [a, b) slices of at most `days` days covering [start, end)."""
    if days < 1:
        raise ValueError("days must be >= 1")
    slices: list[tuple[date, date]] = []
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=days), end)
        slices.append((cur, nxt))
        cur = nxt
    return slices


def _key(updated_at: str, socrata_id: str) -> tuple[datetime, str]:
    """Watermark keys compare as instants, never as raw strings (R5-3)."""
    return _parse_utc(updated_at), socrata_id


def incremental_wheres(now_utc: datetime, window_days: int) -> list[str]:
    """created_date filters for one incremental run: SLICE_DAYS-day slices from the
    window start; the last slice is open-ended so rows with future or odd created dates
    are still read, exactly as with the old single `created_date >= start` filter."""
    first = now_utc.astimezone(NY).date() - timedelta(days=window_days)
    end = now_utc.astimezone(NY).date() + timedelta(days=1)
    slices = day_slices(first, end)
    wheres = [
        f"created_date >= '{a.isoformat()}T00:00:00' AND created_date < '{b.isoformat()}T00:00:00'"
        for a, b in slices[:-1]
    ]
    wheres.append(f"created_date >= '{slices[-1][0].isoformat()}T00:00:00'")
    return wheres


def run_incremental(
    conn: sqlite3.Connection,
    client: SodaClient,
    cfg: Config,
    run_id: str,
    now_utc: datetime | None = None,
) -> BatchResult:
    """Read every row with key >= watermark - overlap, slice by slice (D48).

    The watermark only moves after every slice succeeded, to
    max(old, min(max key read, run start)) (D49). Capping at the run start covers rows
    that change mid-run in a slice that was already read (or was empty): their new
    :updated_at is later than the run start, so the next run reads them.
    """
    now_utc = now_utc or datetime.now(UTC)
    wm = warehouse.get_watermark(conn)
    if wm is None:
        start_ts = EPOCH
    else:
        start_ts = _fmt_utc(_parse_utc(wm[0]) - timedelta(hours=cfg.overlap_hours))
    ws = window_start(now_utc, cfg.window_days)
    batch_id = _begin_batch(conn, run_id, "incremental", wm[0] if wm else None)
    _record_source_count(conn, client, batch_id, ws, now_utc)
    result = BatchResult(
        batch_id=batch_id, kind="incremental", watermark_before=wm[0] if wm else None
    )
    result.watermark_after = result.watermark_before
    seen: dict[str, tuple[str, str] | None] = {"max": None}

    def pages() -> Iterable[list[Row]]:
        for i, where in enumerate(incremental_wheres(now_utc, cfg.window_days)):
            t0, rows = time.monotonic(), 0
            for page in client.iter_pages(where, start_ts):
                rows += len(page)
                last = (str(page[-1][":updated_at"]), str(page[-1][":id"]))
                if seen["max"] is None or _key(*last) > _key(*seen["max"]):
                    seen["max"] = last
                yield page
            log.event(
                logger,
                "slice_done",
                slice=i,
                where=where,
                rows=rows,
                seconds=round(time.monotonic() - t0, 1),
            )

    def new_watermark() -> tuple[str, str] | None:
        if seen["max"] is None:
            return None  # nothing read at all: keep the old watermark
        cand = seen["max"]
        cap = (_fmt_utc(now_utc), "")
        if _key(*cap) < _key(*cand):
            cand = cap
        if wm is not None and _key(*cand) <= _key(*wm):
            return None  # never move backwards
        return cand

    return _run_batch(conn, pages, result, cfg.landing_dir, new_watermark)


def _record_source_count(
    conn: sqlite3.Connection, client: SodaClient, batch_id: str, ws: str, now_utc: datetime
) -> None:
    """Count the window at source BEFORE extracting (D22).

    Rows only get added to the window over time, so everything counted here is
    present at source when the extract runs: landed >= counted unless rows are lost.
    The cutoff is the extract start in NY local time; both sides of the completeness
    check use the same [window_start, cutoff) range. A failed count must not stop the
    load, so it is recorded as NULL and the completeness check reports `error`.
    """
    cutoff = now_utc.astimezone(NY).strftime("%Y-%m-%dT%H:%M:%S")
    source_count: int | None
    try:
        source_count = client.count(f"created_date >= '{ws}' AND created_date < '{cutoff}'")
    except SodaError as exc:
        log.event(logger, "source_count_failed", error=str(exc)[:300])
        source_count = None
    conn.execute(
        "UPDATE batches SET window_start=?, count_cutoff=?, source_count=? WHERE batch_id=?",
        (ws, cutoff, source_count, batch_id),
    )


def run_backfill(
    conn: sqlite3.Connection,
    client: SodaClient,
    cfg: Config,
    run_id: str,
    start: date,
    end: date,
    force: bool = False,
) -> list[BatchResult]:
    """Re-extract by created_date range in SLICE_DAYS-day slices. Never moves the
    watermark. Completed slices are recorded so a failed backfill resumes where it
    stopped."""
    results = []
    for a, b in day_slices(start, end):
        key = f"backfill_done:{a.isoformat()}:{b.isoformat()}"
        if not force and warehouse.get_state(conn, key):
            log.event(logger, "backfill_slice_skip", slice_start=str(a), slice_end=str(b))
            continue
        where = (
            f"created_date >= '{a.isoformat()}T00:00:00' "
            f"AND created_date < '{b.isoformat()}T00:00:00'"
        )
        batch_id = _begin_batch(conn, run_id, "backfill", None)
        res = _run_batch(
            conn,
            lambda w=where: client.iter_pages(w, EPOCH),  # type: ignore[misc]
            BatchResult(batch_id=batch_id, kind="backfill"),
            landing_dir=cfg.landing_dir,
        )
        warehouse.set_state(conn, key, res.batch_id)
        results.append(res)
    return results
