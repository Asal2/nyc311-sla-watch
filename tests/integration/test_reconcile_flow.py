"""Delete reconciliation + retention against the fake SODA server (M5a, D58-D63)."""

from __future__ import annotations

import random
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fake_soda import FakeSoda, serve

from sla_watch import pipeline, reconcile, transform, warehouse
from sla_watch.config import Config
from sla_watch.model import SOQL_SELECT
from sla_watch.soda import RetryPolicy, SodaClient

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
GONE = "63000004"


@pytest.fixture
def env(
    tmp_path: Path, initial_batch: list[dict[str, Any]]
) -> Iterator[tuple[FakeSoda, SodaClient, Config]]:
    fake = FakeSoda(initial_batch)
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=None, page_size=3)  # type: ignore[arg-type]
    with serve(fake) as url:
        client = SodaClient(
            base_url=url,
            page_size=cfg.page_size,
            select=SOQL_SELECT,
            sleep=lambda _s: None,
            rng=random.Random(0),
            retry=RetryPolicy(max_attempts=2),
        )
        yield fake, client, cfg


def _loaded(fake: FakeSoda, client: SodaClient, cfg: Config) -> Any:
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, client, cfg, "run1", NOW)
    return conn


def _flag(conn: Any, key: str) -> int:
    return int(
        conn.execute(
            "SELECT deleted_at_source FROM raw_requests WHERE unique_key=?", (key,)
        ).fetchone()[0]
    )


def _remove(fake: FakeSoda, key: str) -> dict[str, Any]:
    row = next(r for r in fake.rows if r["unique_key"] == key)
    fake.rows.remove(row)
    return row


def test_nothing_deleted_means_no_change(env: tuple[FakeSoda, SodaClient, Config]) -> None:
    fake, client, cfg = env
    conn = _loaded(fake, client, cfg)
    before = warehouse.content_checksum(conn)
    res = reconcile.run(conn, client, cfg, NOW)
    assert (res.days_with_surplus, res.deleted, res.restored) == ([], 0, 0)
    assert warehouse.content_checksum(conn) == before


def test_delete_is_flagged_once_and_restored(env: tuple[FakeSoda, SodaClient, Config]) -> None:
    fake, client, cfg = env
    conn = _loaded(fake, client, cfg)
    transform.rebuild(conn, NOW)
    fct_before = conn.execute("SELECT COUNT(*) FROM fct_requests").fetchone()[0]
    checksum_before = warehouse.content_checksum(conn)
    row = _remove(fake, GONE)

    res = reconcile.run(conn, client, cfg, NOW)
    assert (res.days_with_surplus, res.suspects, res.deleted) == (["2026-11-01"], 1, 1)
    assert _flag(conn, GONE) == 1
    assert warehouse.count(conn) == 8  # soft delete: the row stays
    assert warehouse.content_checksum(conn) != checksum_before
    transform.rebuild(conn, NOW)
    assert conn.execute("SELECT COUNT(*) FROM fct_requests").fetchone()[0] == fct_before - 1

    after_first = warehouse.content_checksum(conn)
    again = reconcile.run(conn, client, cfg, NOW)  # idempotent
    assert (again.days_with_surplus, again.deleted, again.restored) == ([], 0, 0)
    assert warehouse.content_checksum(conn) == after_first

    fake.rows.append(row)  # back at source with the same version
    back = reconcile.run(conn, client, cfg, NOW)
    assert (back.deleted, back.restored) == (0, 1)
    assert _flag(conn, GONE) == 0
    assert warehouse.content_checksum(conn) == checksum_before


def test_moved_created_date_is_not_a_delete(env: tuple[FakeSoda, SodaClient, Config]) -> None:
    fake, client, cfg = env
    conn = _loaded(fake, client, cfg)
    row = next(r for r in fake.rows if r["unique_key"] == GONE)
    row["created_date"] = "2025-01-01T00:00:00.000"  # moved out of the window at source
    res = reconcile.run(conn, client, cfg, NOW)
    assert (res.suspects, res.deleted) == (1, 0)
    assert _flag(conn, GONE) == 0


def test_short_key_read_is_refused(env: tuple[FakeSoda, SodaClient, Config]) -> None:
    fake, client, cfg = env
    conn = _loaded(fake, client, cfg)
    _remove(fake, GONE)
    fake.count_bias = 1  # source says one more row than the key read returns
    before = warehouse.content_checksum(conn)
    with pytest.raises(reconcile.ReconcileRefused, match="read"):
        reconcile.run(conn, client, cfg, NOW)
    assert warehouse.content_checksum(conn) == before


def test_too_many_deletes_are_refused(env: tuple[FakeSoda, SodaClient, Config]) -> None:
    fake, client, cfg = env
    conn = _loaded(fake, client, cfg)
    _remove(fake, GONE)
    _remove(fake, "63000005")
    before = warehouse.content_checksum(conn)
    with pytest.raises(reconcile.ReconcileRefused, match="exceed"):
        reconcile.run(conn, client, cfg, NOW, max_deletes=1)
    assert warehouse.content_checksum(conn) == before


def test_upsert_of_a_newer_version_revives_a_deleted_row(
    env: tuple[FakeSoda, SodaClient, Config],
) -> None:
    fake, client, cfg = env
    conn = _loaded(fake, client, cfg)
    row = _remove(fake, GONE)
    reconcile.run(conn, client, cfg, NOW)
    fake.rows.append({**row, ":updated_at": "2026-11-03T09:00:00.000Z", "status": "Closed"})
    pipeline.run_incremental(conn, client, cfg, "run2", NOW)
    assert _flag(conn, GONE) == 0


def test_prune_is_week_aligned_and_idempotent(env: tuple[FakeSoda, SodaClient, Config]) -> None:
    fake, client, cfg = env
    conn = _loaded(fake, client, cfg)
    assert warehouse.count(conn, "quarantine") == 2
    # 2027-03-03 - 120 days = 2026-11-03 (Tue) -> Monday 2026-11-02: every fixture row is older.
    later = datetime(2027, 3, 3, 12, 0, tzinfo=UTC)
    assert reconcile.retention_cutoff(later, cfg.window_days) == "2026-11-02T00:00:00"
    raw, q = reconcile.prune(conn, reconcile.retention_cutoff(later, cfg.window_days))
    assert (raw, q) == (8, 1)  # the payload with created_date "not-a-date" is kept
    assert reconcile.prune(conn, reconcile.retention_cutoff(later, cfg.window_days)) == (0, 0)
    # A cutoff in the middle of the fixture keeps the newer day.
    conn2 = warehouse.connect(cfg.db_path.with_name("wh2.db"))
    pipeline.run_incremental(conn2, client, cfg, "run3", NOW)
    assert reconcile.prune(conn2, "2026-11-01T00:00:00")[0] == 2
    assert warehouse.count(conn2) == 6
