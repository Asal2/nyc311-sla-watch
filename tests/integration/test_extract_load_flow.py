"""End-to-end data flow: real HTTP client -> local fake SODA -> validate -> SQLite."""

from __future__ import annotations

import json
import random
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from fake_soda import FakeSoda, serve

from sla_watch import pipeline, warehouse
from sla_watch.config import Config
from sla_watch.model import SOQL_SELECT
from sla_watch.soda import RetryPolicy, SodaClient, SodaError

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


@pytest.fixture
def env(
    tmp_path: Path, initial_batch: list[dict[str, Any]]
) -> Iterator[tuple[FakeSoda, str, Config]]:
    fake = FakeSoda(initial_batch)
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=3)
    with serve(fake) as url:
        yield fake, url, cfg


def client(url: str, cfg: Config) -> SodaClient:
    return SodaClient(
        base_url=url,
        page_size=cfg.page_size,
        select=SOQL_SELECT,
        sleep=lambda _s: None,
        rng=random.Random(0),
        retry=RetryPolicy(max_attempts=3),
    )


def test_initial_load_exact_records(env: tuple[FakeSoda, str, Config]) -> None:
    fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    res = pipeline.run_incremental(conn, client(url, cfg), cfg, "run1", NOW)

    assert (res.fetched, res.inserted, res.quarantined) == (10, 8, 2)
    assert warehouse.count(conn) == 8
    assert warehouse.count(conn, "quarantine") == 2
    row = conn.execute("SELECT * FROM raw_requests WHERE unique_key='63000002'").fetchone()
    assert row["agency"] == "NYPD"
    assert row["closed_date"] == "2026-11-01T01:05:00"
    assert row["borough"] == "QUEENS"
    assert row["channel"] == "ONLINE"
    reasons = {r["unique_key"]: r["reason"] for r in conn.execute("SELECT * FROM quarantine")}
    assert "agency" in reasons["63000007"]
    assert "created_date" in reasons["63000008"]
    # watermark = max loaded (:updated_at, :id), set once the whole run succeeded
    assert warehouse.get_watermark(conn) == ("2026-11-01T10:00:05.000Z", "row-aab0")
    # one count(*) for the completeness check, then one query series per 7-day slice:
    # 12 empty slices (1 request each) + the open-ended last slice holding all 10 rows
    # (page_size=3 -> 4 keyset pages). The odd created_date "not-a-date" is still read.
    pages = [p for p in fake.requests if not p["$select"].startswith("count(*)")]
    assert len(pages) == 12 + 4
    assert fake.requests[0]["$select"] == "count(*) AS n"
    tail = [p for p in pages if "created_date <" not in p["$where"]]
    assert len(tail) == 4 and all(
        "created_date >= '2026-10-28T00:00:00'" in p["$where"] for p in tail
    )
    assert all("$offset" not in p for p in fake.requests)
    # landing batch + manifest written with checksum
    manifest = json.loads((cfg.landing_dir / f"{res.batch_id}.manifest.json").read_text())
    assert manifest["fetched"] == 10 and len(manifest["landing_sha256"]) == 64


def test_replaying_same_batch_creates_no_duplicates(env: tuple[FakeSoda, str, Config]) -> None:
    _, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, client(url, cfg), cfg, "run1", NOW)
    before = warehouse.content_checksum(conn)

    # Rerun: overlap window re-reads everything -> all unchanged.
    res = pipeline.run_incremental(conn, client(url, cfg), cfg, "run2", NOW)
    assert res.inserted == 0 and res.updated == 0
    assert res.unchanged == 8
    assert warehouse.count(conn) == 8
    assert warehouse.count(conn, "quarantine") == 2  # quarantine is idempotent too
    assert warehouse.content_checksum(conn) == before


def test_updates_change_state_without_duplicating_keys(
    env: tuple[FakeSoda, str, Config], update_batch: list[dict[str, Any]]
) -> None:
    fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, client(url, cfg), cfg, "run1", NOW)

    fake.rows = [
        r for r in fake.rows if r["unique_key"] not in {"63000001", "63000003", "63000009"}
    ]
    fake.rows += update_batch
    res = pipeline.run_incremental(conn, client(url, cfg), cfg, "run2", NOW)

    assert res.inserted == 1 and res.updated == 2
    assert warehouse.count(conn) == 9
    dupes = conn.execute(
        "SELECT unique_key FROM raw_requests GROUP BY unique_key HAVING COUNT(*) > 1"
    ).fetchall()
    assert dupes == []
    r1 = conn.execute(
        "SELECT status, closed_date FROM raw_requests WHERE unique_key='63000001'"
    ).fetchone()
    assert tuple(r1) == ("Closed", "2026-11-02T05:30:00")
    # Newer version of 63000009 was invalid -> quarantined, stored copy flagged stale.
    stale = conn.execute(
        "SELECT stale_quarantined FROM raw_requests WHERE unique_key='63000009'"
    ).fetchone()
    assert stale[0] == 1
    assert warehouse.get_watermark(conn) == ("2026-11-02T06:00:03.000Z", "row-aaa9")


def test_out_of_order_older_batch_changes_nothing(
    env: tuple[FakeSoda, str, Config],
    initial_batch: list[dict[str, Any]],
    update_batch: list[dict[str, Any]],
) -> None:
    fake, url, cfg = env
    fake.rows = [r for r in initial_batch if r["unique_key"] != "63000009"] + update_batch[:3]
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, client(url, cfg), cfg, "run1", NOW)
    after_new = warehouse.content_checksum(conn)

    # A stale replica serves the OLD versions; a backfill reads them all.
    fake.rows = initial_batch
    pipeline.run_backfill(conn, client(url, cfg), cfg, "run2", date(2026, 10, 1), date(2026, 12, 1))
    assert warehouse.content_checksum(conn) != ""
    r1 = conn.execute("SELECT status FROM raw_requests WHERE unique_key='63000001'").fetchone()
    assert r1[0] == "Closed"  # older version did not overwrite the newer one
    # Only the previously-missing key 63000009 was added.
    assert warehouse.count(conn) == 9
    assert after_new != warehouse.content_checksum(conn)


def test_crash_mid_run_then_rerun_recovers_exactly(
    env: tuple[FakeSoda, str, Config],
) -> None:
    fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    # page 1 succeeds, then the source fails non-retryably
    original_query = fake.query
    calls = {"n": 0}

    def flaky(params: dict[str, str]) -> list[dict[str, Any]]:
        # earlier (empty) slices succeed; the last slice serves 1 page, then fails
        if "created_date <" not in params["$where"]:
            calls["n"] += 1
            if calls["n"] == 1:
                fake.fail_queue.append((400, {}))
        return original_query(params)

    fake.query = flaky  # type: ignore[method-assign]
    with pytest.raises(SodaError):
        pipeline.run_incremental(conn, client(url, cfg), cfg, "run1", NOW)
    # the loaded page stays (idempotent), but the watermark only moves after a whole
    # successful run (D49), so the rerun re-reads every slice
    assert warehouse.count(conn) == 3
    assert warehouse.get_watermark(conn) is None
    failed = conn.execute("SELECT status FROM batches").fetchone()[0]
    assert failed == "failed"

    fake.query = original_query  # type: ignore[method-assign]
    res = pipeline.run_incremental(conn, client(url, cfg), cfg, "run2", NOW)
    assert (res.inserted, res.unchanged) == (5, 3)
    assert warehouse.count(conn) == 8
    assert warehouse.count(conn, "quarantine") == 2
    assert warehouse.get_watermark(conn) == ("2026-11-01T10:00:05.000Z", "row-aab0")
    statuses = [r[0] for r in conn.execute("SELECT status FROM batches ORDER BY rowid")]
    assert statuses == ["failed", "succeeded"]


def _row(base: dict[str, Any], key: str, created: str, updated: str) -> dict[str, Any]:
    return dict(
        base, unique_key=key, created_date=created, **{":updated_at": updated, ":id": f"row-{key}"}
    )


def test_slices_load_exact_records_and_rerun_adds_nothing(
    env: tuple[FakeSoda, str, Config],
) -> None:
    fake, url, cfg = env
    base = fake.rows[0]
    fake.rows = [
        _row(base, "70000001", "2026-10-15T08:00:00.000", "2026-11-02T01:00:00.000Z"),
        _row(base, "70000002", "2026-10-15T09:00:00.000", "2026-11-02T01:00:01.000Z"),
        _row(base, "70000003", "2026-10-22T08:00:00.000", "2026-11-02T01:00:00.000Z"),
        _row(base, "70000004", "2026-11-01T08:00:00.000", "2026-11-02T00:59:00.000Z"),
        _row(base, "70000005", "2026-11-02T08:00:00.000", "2026-11-02T00:59:30.500Z"),
    ]
    cfg20 = Config(db_path=cfg.db_path, landing_dir=cfg.landing_dir, page_size=1, window_days=20)
    conn = warehouse.connect(cfg.db_path)
    res = pipeline.run_incremental(conn, client(url, cfg20), cfg20, "run1", NOW)
    assert (res.fetched, res.inserted) == (5, 5)
    assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1  # one batch/run
    assert warehouse.get_watermark(conn) == ("2026-11-02T01:00:01.000Z", "row-70000002")
    before = warehouse.content_checksum(conn)

    res2 = pipeline.run_incremental(conn, client(url, cfg20), cfg20, "run2", NOW)
    assert (res2.inserted, res2.updated, res2.unchanged) == (0, 0, 5)
    assert warehouse.count(conn) == 5
    assert warehouse.content_checksum(conn) == before
    assert warehouse.get_watermark(conn) == ("2026-11-02T01:00:01.000Z", "row-70000002")


def test_row_changed_mid_run_in_a_finished_slice_is_read_next_run(
    env: tuple[FakeSoda, str, Config],
) -> None:
    """R5-1: slice 1 is read while empty; a row in it then changes before the later
    slices finish. The watermark is capped at the run start, so the next run reads it."""
    fake, url, cfg = env
    base = fake.rows[0]
    run_start = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    late = _row(base, "71000001", "2026-10-15T08:00:00.000", "2026-11-03T12:00:30.000Z")
    fake.rows = [_row(base, "71000002", "2026-11-02T08:00:00.000", "2026-11-03T12:01:00.000Z")]
    original_query = fake.query

    def inject(params: dict[str, str]) -> list[dict[str, Any]]:
        out = original_query(params)
        if "created_date >= '2026-10-28" in params["$where"] and late not in fake.rows:
            fake.rows.append(late)  # changes after its own slice was already read
        return out

    fake.query = inject  # type: ignore[method-assign]
    cfg20 = Config(db_path=cfg.db_path, landing_dir=cfg.landing_dir, page_size=10, window_days=20)
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, client(url, cfg20), cfg20, "run1", run_start)
    assert warehouse.count(conn) == 1
    # max key read (12:01:00) is later than the run start -> capped at the run start
    assert warehouse.get_watermark(conn) == ("2026-11-03T12:00:00.000Z", "")

    fake.query = original_query  # type: ignore[method-assign]
    pipeline.run_incremental(
        conn, client(url, cfg20), cfg20, "run2", datetime(2026, 11, 3, 13, 0, tzinfo=UTC)
    )
    assert warehouse.count(conn) == 2
    assert warehouse.get_watermark(conn) == ("2026-11-03T12:01:00.000Z", "row-71000002")


def test_watermark_never_moves_backwards(env: tuple[FakeSoda, str, Config]) -> None:
    _, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    warehouse.set_watermark(conn, "2026-11-01T11:00:00.000Z", "zzz")
    # overlap (2h) re-reads rows up to 10:00:05, all older than the stored watermark
    pipeline.run_incremental(conn, client(url, cfg), cfg, "run1", NOW)
    assert warehouse.count(conn) == 8
    assert warehouse.get_watermark(conn) == ("2026-11-01T11:00:00.000Z", "zzz")


def test_transient_errors_are_retried_in_the_real_flow(env: tuple[FakeSoda, str, Config]) -> None:
    fake, url, cfg = env
    fake.fail_queue = [(503, {}), (429, {"Retry-After": "0"})]
    conn = warehouse.connect(cfg.db_path)
    res = pipeline.run_incremental(conn, client(url, cfg), cfg, "run1", NOW)
    assert res.inserted == 8


def test_backfill_is_idempotent_and_does_not_move_watermark(
    env: tuple[FakeSoda, str, Config],
) -> None:
    _, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, client(url, cfg), cfg, "run0", NOW)
    wm = warehouse.get_watermark(conn)

    first = pipeline.run_backfill(
        conn, client(url, cfg), cfg, "run1", date(2026, 10, 1), date(2026, 12, 1)
    )
    c1 = warehouse.content_checksum(conn)
    assert len(first) == 9  # Oct 1 .. Dec 1 in 7-day slices
    # Completed slices are skipped (resumability) ...
    assert (
        pipeline.run_backfill(
            conn, client(url, cfg), cfg, "run2", date(2026, 10, 1), date(2026, 12, 1)
        )
        == []
    )
    # ... and a forced rerun yields an identical checksum.
    pipeline.run_backfill(
        conn, client(url, cfg), cfg, "run3", date(2026, 10, 1), date(2026, 12, 1), force=True
    )
    assert warehouse.content_checksum(conn) == c1
    assert warehouse.get_watermark(conn) == wm
    assert warehouse.count(conn) == 8


def test_window_filter_excludes_old_requests(env: tuple[FakeSoda, str, Config]) -> None:
    fake, url, cfg = env
    old = dict(fake.rows[1], unique_key="50000000", created_date="2026-01-01T00:00:00.000")
    old[":id"] = "row-old"
    fake.rows.append(old)
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, client(url, cfg), cfg, "run1", NOW)
    assert (
        conn.execute("SELECT COUNT(*) FROM raw_requests WHERE unique_key='50000000'").fetchone()[0]
        == 0
    )


def test_star_selection_is_rejected_like_real_soda(env: tuple[FakeSoda, str, Config]) -> None:
    """Regression: live SODA returned HTTP 400 'Star selection' for ':id, :updated_at, *'."""
    _, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    bad = client(url, cfg)
    bad.select = ":id, :updated_at, *"
    with pytest.raises(SodaError, match="HTTP 400"):
        pipeline.run_incremental(conn, bad, cfg, "run1", NOW)
    assert "*" not in SOQL_SELECT and SOQL_SELECT.startswith(":id, :updated_at, unique_key")


def test_lagging_replica_gap_is_reread_and_loads_every_row(
    env: tuple[FakeSoda, str, Config],
) -> None:
    """D67 / 2026-12-10: page 2 of a slice came back empty from a lagging replica while
    rows existed, so ~12k rows were never read. The pager confirms with count(*) and
    re-reads the page."""
    fake, url, cfg = env
    fake.stale_keyset_pages = 1
    conn = warehouse.connect(cfg.db_path)
    res = pipeline.run_incremental(conn, client(url, cfg), cfg, "run1", NOW)
    assert res.inserted == 8 == warehouse.count(conn)
    assert fake.stale_keyset_pages == 0


def test_persistent_gap_fails_the_batch_and_keeps_the_watermark(
    env: tuple[FakeSoda, str, Config],
) -> None:
    fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    warehouse.set_watermark(conn, "2026-11-01T00:00:00.000Z", "")
    fake.stale_keyset_pages = 99
    with pytest.raises(SodaError, match="inconsistent read"):
        pipeline.run_incremental(conn, client(url, cfg), cfg, "run1", NOW)
    assert warehouse.get_watermark(conn) == ("2026-11-01T00:00:00.000Z", "")
    status = conn.execute("SELECT status FROM batches ORDER BY started_at DESC").fetchone()[0]
    assert status == "failed"

    fake.stale_keyset_pages = 0  # the source settles: the rerun loads everything
    res = pipeline.run_incremental(conn, client(url, cfg), cfg, "run2", NOW)
    assert warehouse.count(conn) == 8 and res.watermark_after != "2026-11-01T00:00:00.000Z"
