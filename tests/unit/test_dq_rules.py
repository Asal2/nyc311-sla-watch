from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sla_watch import dq, warehouse
from sla_watch.dq import CheckResult


@pytest.mark.parametrize(
    ("source", "landed", "status"),
    [
        (1000, 1000, "pass"),
        (1000, 999, "pass"),  # 0.1 % missing is at the warn boundary, not over it
        (1000, 998, "warn"),
        (1000, 990, "warn"),  # exactly 1 %
        (1000, 989, "fail"),
        (1000, 1005, "pass"),  # 0.5 % extra (deletes at source) still ok
        (1000, 1006, "warn"),
        (0, 0, "fail"),  # empty source window = outage
    ],
)
def test_completeness_status(source: int, landed: int, status: str) -> None:
    assert dq.completeness_status(source, landed)[0] == status


@pytest.mark.parametrize(
    ("fetched", "quarantined", "status"),
    [
        (199, 50, "skipped"),  # too few rows to judge a rate
        (200, 0, "pass"),
        (200, 1, "warn"),
        (1000, 10, "warn"),  # exactly 1 %
        (1000, 11, "fail"),
    ],
)
def test_contract_status(fetched: int, quarantined: int, status: str) -> None:
    assert dq.contract_status(fetched, quarantined)[0] == status


@pytest.mark.parametrize(
    ("count", "baseline", "status"),
    [
        (100, [100, 90, 110, 100], "pass"),
        (49, [100, 100, 100, 100], "warn"),
        (50, [100, 100, 100, 100], "pass"),
        (201, [100, 100, 100, 100], "warn"),
        (100, [100, 0, 0, 0], "skipped"),  # fewer than 2 usable baseline days
        (5, [100, 100, 1000, 100], "warn"),  # median resists one outlier week
    ],
)
def test_volume_status(count: int, baseline: list[int], status: str) -> None:
    assert dq.volume_status(count, baseline)[0] == status


def test_blocking_and_summary() -> None:
    ok = [CheckResult("a", "fail", "pass"), CheckResult("b", "warn", "warn")]
    assert not dq.blocking(ok)
    assert dq.blocking([*ok, CheckResult("c", "fail", "error")])
    text = dq.markdown_summary("r1", [*ok, CheckResult("c", "fail", "fail", 0.02, 0.0, 0.01)])
    assert "BLOCKED" in text and "| c | fail | **fail** | 0.02 | 0 | 0.01 |" in text


def test_run_checks_without_any_batch_is_an_error(tmp_path: Path) -> None:
    conn = warehouse.connect(tmp_path / "wh.db")
    run_id, results = dq.run_checks(conn, datetime(2026, 12, 1, tzinfo=UTC))
    assert run_id is None
    assert [(r.check_id, r.status) for r in results] == [("run_state", "error")]


def test_connect_migrates_old_batches_table(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE batches (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, kind TEXT "
        "NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, rows_fetched INTEGER NOT NULL "
        "DEFAULT 0, rows_inserted INTEGER NOT NULL DEFAULT 0, rows_updated INTEGER NOT NULL "
        "DEFAULT 0, rows_unchanged INTEGER NOT NULL DEFAULT 0, rows_quarantined INTEGER NOT "
        "NULL DEFAULT 0, watermark_before TEXT, watermark_after TEXT, status TEXT NOT NULL "
        "DEFAULT 'running')"
    )
    old.execute("INSERT INTO batches(batch_id, run_id, kind, started_at) VALUES ('b','r','x','t')")
    old.commit()
    old.close()

    conn = warehouse.connect(path)
    warehouse.connect(path)  # second open is a no-op
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(batches)")}
    assert {"window_start", "count_cutoff", "source_count"} <= cols
    assert conn.execute("SELECT batch_id, source_count FROM batches").fetchone()[:] == ("b", None)
