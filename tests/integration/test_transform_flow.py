"""Real data flow: fake SODA -> extract/load -> full-rebuild transform -> marts."""

from __future__ import annotations

import random
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fake_soda import FakeSoda, serve

from sla_watch import pipeline, transform, warehouse
from sla_watch.config import Config
from sla_watch.model import SOQL_SELECT
from sla_watch.soda import RetryPolicy, SodaClient

pytestmark = pytest.mark.integration

EXTRACT_NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
AS_OF = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def env(
    tmp_path: Path, initial_batch: list[dict[str, Any]]
) -> Iterator[tuple[FakeSoda, str, Config]]:
    fake = FakeSoda(initial_batch)
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=3)
    with serve(fake) as url:
        yield fake, url, cfg


def _client(url: str, cfg: Config) -> SodaClient:
    return SodaClient(
        base_url=url,
        page_size=cfg.page_size,
        select=SOQL_SELECT,
        sleep=lambda _s: None,
        rng=random.Random(0),
        retry=RetryPolicy(max_attempts=3),
    )


def _fct(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row: sqlite3.Row = conn.execute(
        "SELECT * FROM fct_requests WHERE unique_key=?", (key,)
    ).fetchone()
    return row


def _mart(conn: sqlite3.Connection, week: str, agency: str, ctype: str) -> sqlite3.Row:
    row: sqlite3.Row = conn.execute(
        "SELECT * FROM mart_closure_weekly WHERE created_week=? AND agency=? AND complaint_type=?",
        (week, agency, ctype),
    ).fetchone()
    return row


def test_known_batch_yields_exact_facts_and_marts(env: tuple[FakeSoda, str, Config]) -> None:
    _fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, _client(url, cfg), cfg, "run1", EXTRACT_NOW)

    res = transform.rebuild(conn, AS_OF)

    assert res.fct_rows == 8  # 10 fetched, 2 quarantined at load
    assert res.quality_counts == {"instant_close": 1, "ok": 6, "sentinel_date": 1}
    # Created 23:40:12 EDT; closed 01:05 in the repeated fall-back hour -> first (EDT) reading.
    r2 = _fct(conn, "63000002")
    assert (r2["created_utc"], r2["closed_utc"]) == ("2026-11-01T03:40:12Z", "2026-11-01T05:05:00Z")
    assert (r2["close_seconds"], r2["is_closed"], r2["created_week"]) == (5088, 1, "2026-10-26")
    assert _fct(conn, "63000004")["close_quality"] == "sentinel_date"
    assert _fct(conn, "63000006")["close_quality"] == "instant_close"
    assert _fct(conn, "63000006")["close_seconds"] is None
    assert _fct(conn, "63000005")["community_board"] == "Unspecified"

    m = _mart(conn, "2026-10-26", "NYPD", "Illegal Parking")
    assert (m["requests"], m["open_requests"], m["closed_3d"], m["pct_3d"]) == (1, 0, 1, 1.0)
    hpd = conn.execute(
        "SELECT SUM(requests), SUM(excluded_rows) FROM mart_closure_weekly WHERE agency='HPD'"
    ).fetchone()
    assert tuple(hpd) == (1, 1)  # 63000009 usable, 63000004 excluded (sentinel)
    total = conn.execute(
        "SELECT SUM(requests) + SUM(excluded_rows) FROM mart_closure_weekly"
    ).fetchone()[0]
    assert total == res.fct_rows  # every fact lands in exactly one cohort row


def test_rerun_and_replay_are_idempotent(env: tuple[FakeSoda, str, Config]) -> None:
    _fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, _client(url, cfg), cfg, "run1", EXTRACT_NOW)
    first = transform.rebuild(conn, AS_OF)

    again = transform.rebuild(conn, AS_OF)
    pipeline.run_incremental(conn, _client(url, cfg), cfg, "run2", EXTRACT_NOW)  # replay
    after_replay = transform.rebuild(conn, AS_OF)

    assert first.checksum == again.checksum == after_replay.checksum
    assert after_replay.fct_rows == 8
    dupes = conn.execute(
        "SELECT COUNT(*) FROM (SELECT unique_key FROM fct_requests GROUP BY 1 HAVING COUNT(*)>1)"
    ).fetchone()[0]
    assert dupes == 0


def test_updates_flow_into_facts_and_maturity_gates_pct(
    env: tuple[FakeSoda, str, Config], update_batch: list[dict[str, Any]]
) -> None:
    fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, _client(url, cfg), cfg, "run1", EXTRACT_NOW)
    fake.rows = [
        r for r in fake.rows if r["unique_key"] not in {"63000001", "63000003", "63000009"}
    ] + update_batch
    pipeline.run_incremental(conn, _client(url, cfg), cfg, "run2", EXTRACT_NOW)

    res = transform.rebuild(conn, AS_OF)

    assert res.fct_rows == 9
    r1 = _fct(conn, "63000001")  # 02:15Z Nov 1 -> 10:30Z Nov 2 = 32h15m
    assert (r1["is_closed"], r1["close_seconds"]) == (1, 32 * 3600 + 15 * 60)
    r3 = _fct(conn, "63000003")  # 07:30 EST -> 04:00 EST next day = 20h30m
    assert r3["close_seconds"] == 20 * 3600 + 30 * 60
    # Week of 2026-11-02 is mature for 7d on Nov 20 but not yet for 14d.
    m = _mart(conn, "2026-11-02", "NYPD", "Blocked Driveway")
    assert (m["requests"], m["open_requests"], m["pct_7d"], m["pct_14d"]) == (1, 1, 0.0, None)
    # 63000009's newer version was quarantined (blank agency): the stale stored version
    # stays in facts, flagged, but is excluded from cohort metrics.
    assert _fct(conn, "63000009")["stale_quarantined"] == 1
    hpd = _mart(conn, "2026-10-26", "HPD", "PLUMBING")
    assert (hpd["requests"], hpd["excluded_rows"]) == (0, 1)

    early = transform.rebuild(conn, datetime(2026, 11, 4, 12, 0, tzinfo=UTC))
    assert early.checksum != res.checksum
    nulls = conn.execute(
        "SELECT COUNT(*) FROM mart_closure_weekly WHERE pct_3d IS NOT NULL"
    ).fetchone()[0]
    assert nulls == 0  # nothing is mature 3 days into the first cohort week


def test_failed_rebuild_rolls_back_and_keeps_previous_marts(
    env: tuple[FakeSoda, str, Config], monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, _client(url, cfg), cfg, "run1", EXTRACT_NOW)
    good = transform.rebuild(conn, AS_OF)

    def boom(_conn: sqlite3.Connection, _as_of: datetime) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(transform, "_build_mart", boom)
    with pytest.raises(RuntimeError):
        transform.rebuild(conn, AS_OF)

    assert transform.mart_checksum(conn) == good.checksum
    assert not conn.in_transaction
