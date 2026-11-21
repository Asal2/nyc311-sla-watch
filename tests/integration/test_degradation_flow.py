"""Real data flow for mart_degradation: fake SODA -> load -> transform -> degradation.

A generated 5-week history for one community board, with one complaint type that
degrades, one that holds steady and one too small to judge.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fake_soda import FakeSoda, serve

from sla_watch import pipeline, transform, warehouse
from sla_watch.config import Config
from sla_watch.model import SOQL_SELECT
from sla_watch.soda import RetryPolicy, SodaClient

pytestmark = pytest.mark.integration

AS_OF = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)  # latest 7d-mature week: 2026-11-02
LATEST = date(2026, 11, 2)
BASELINE = [LATEST - timedelta(weeks=w) for w in range(4, 0, -1)]
CB = "05 BROOKLYN"


def _row(
    key: int, agency: str, ctype: str, week: date, i: int, close_after: timedelta | None
) -> dict[str, Any]:
    created = datetime.combine(week, datetime.min.time()) + timedelta(hours=10, minutes=i)
    closed = None if close_after is None else created + close_after
    row: dict[str, Any] = {
        ":id": f"row-{key}",
        ":updated_at": "2026-11-19T10:00:00.000Z",
        "unique_key": str(key),
        "created_date": created.strftime("%Y-%m-%dT%H:%M:%S.000"),
        "agency": agency,
        "agency_name": agency,
        "complaint_type": ctype,
        "descriptor": "General",
        "status": "Closed" if closed else "Open",
        "borough": "BROOKLYN",
        "community_board": CB,
        "incident_zip": "11207",
        "open_data_channel_type": "PHONE",
        "latitude": "40.67",
        "longitude": "-73.89",
    }
    if closed is not None:
        row["closed_date"] = closed.strftime("%Y-%m-%dT%H:%M:%S.000")
    return row


def _history() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    key = 70000000
    day, two_days = timedelta(days=1), timedelta(days=2)

    def add(agency: str, ctype: str, week: date, n: int, closed: int, after: timedelta) -> None:
        nonlocal key
        for i in range(n):
            key += 1
            rows.append(_row(key, agency, ctype, week, i, after if i < closed else None))

    for wk in BASELINE:
        add("DSNY", "Missed Collection", wk, 10, 9, day)  # 90% baseline
        add("DEP", "Water Leak", wk, 10, 8, two_days)  # 80% baseline
    add("DSNY", "Missed Collection", LATEST, 40, 20, day)  # 50% -> degraded
    add("DEP", "Water Leak", LATEST, 35, 28, two_days)  # 80% -> ok
    add("DOT", "Pothole", LATEST, 5, 1, day)  # too small
    # An instant close (duplicate) must not count towards the latest DSNY cohort.
    add("DSNY", "Missed Collection", LATEST, 1, 1, timedelta(seconds=5))
    return rows


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[str, Config]]:
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=50)
    with serve(FakeSoda(_history())) as url:
        yield url, cfg


def _client(url: str, cfg: Config) -> SodaClient:
    return SodaClient(
        base_url=url,
        page_size=cfg.page_size,
        select=SOQL_SELECT,
        sleep=lambda _s: None,
        rng=random.Random(0),
        retry=RetryPolicy(max_attempts=3),
    )


def _deg(conn: Any, agency: str) -> Any:
    return conn.execute(
        "SELECT * FROM mart_degradation WHERE community_board=? AND agency=?", (CB, agency)
    ).fetchone()


def test_degradation_flags_drop_against_pooled_baseline(env: tuple[str, Config]) -> None:
    url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    load = pipeline.run_incremental(conn, _client(url, cfg), cfg, "run1", AS_OF)
    assert (load.inserted, load.quarantined) == (161, 0)

    res = transform.rebuild(conn, AS_OF)

    assert res.degradation_counts == {"degraded": 1, "insufficient_data": 1, "ok": 1}
    dsny = _deg(conn, "DSNY")
    assert dsny["latest_week"] == LATEST.isoformat()
    assert (dsny["latest_requests"], dsny["latest_pct"]) == (40, 50.0)  # instant close excluded
    assert (dsny["baseline_weeks"], dsny["baseline_requests"], dsny["baseline_pct"]) == (
        4,
        40,
        90.0,
    )
    assert (dsny["drop_pp"], dsny["status"]) == (40.0, "degraded")
    dep = _deg(conn, "DEP")
    assert (dep["latest_pct"], dep["baseline_pct"], dep["drop_pp"], dep["status"]) == (
        80.0,
        80.0,
        0.0,
        "ok",
    )
    dot = _deg(conn, "DOT")
    assert (dot["latest_requests"], dot["baseline_requests"], dot["status"]) == (
        5,
        0,
        "insufficient_data",
    )


def test_degradation_replay_is_idempotent(env: tuple[str, Config]) -> None:
    url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, _client(url, cfg), cfg, "run1", AS_OF)
    first = transform.rebuild(conn, AS_OF)
    replay = pipeline.run_incremental(conn, _client(url, cfg), cfg, "run2", AS_OF)
    second = transform.rebuild(conn, AS_OF)

    assert replay.inserted == 0
    assert first.checksum == second.checksum
    assert conn.execute("SELECT COUNT(*) FROM mart_degradation").fetchone()[0] == 3
    dupes = conn.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM mart_degradation "
        "GROUP BY community_board, agency, complaint_type HAVING COUNT(*) > 1)"
    ).fetchone()[0]
    assert dupes == 0


def test_one_week_later_the_latest_cohort_moves_and_becomes_baseline(
    env: tuple[str, Config],
) -> None:
    url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, _client(url, cfg), cfg, "run1", AS_OF)

    transform.rebuild(conn, AS_OF + timedelta(days=7))

    weeks = {r[0] for r in conn.execute("SELECT latest_week FROM mart_degradation")}
    assert weeks == {(LATEST + timedelta(weeks=1)).isoformat()}
    statuses = {r[0] for r in conn.execute("SELECT status FROM mart_degradation")}
    assert statuses == {"insufficient_data"}  # no requests in the new latest week
