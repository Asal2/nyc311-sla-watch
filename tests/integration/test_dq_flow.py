"""Real data flow for the DQ suite: fake SODA -> extract-load -> transform -> check.

Six weeks of generated daily history (so every baseline check has enough data), then:
a clean run passes; an injected bad batch fails `contract` (and only `contract`);
a source that reports more rows than landed fails `completeness`; stale marts and a
failed count block publishing; re-checking a run keeps one row per check.
"""

from __future__ import annotations

import json
import random
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fake_soda import FakeSoda, serve

from sla_watch import cli, dq, pipeline, transform, warehouse
from sla_watch.config import Config
from sla_watch.model import SOQL_SELECT
from sla_watch.soda import RetryPolicy, SodaClient

pytestmark = pytest.mark.integration

AS_OF = datetime(2026, 11, 20, 17, 0, tzinfo=UTC)  # 12:00 in New York
TODAY = date(2026, 11, 20)
AGENCIES = [("DSNY", "Missed Collection"), ("DEP", "Water Leak"), ("NYPD", "Noise")]


def _row(key: int, agency: str, ctype: str, created: datetime, updated: str) -> dict[str, Any]:
    closed = created + timedelta(hours=20)
    row: dict[str, Any] = {
        ":id": f"row-{key}",
        ":updated_at": updated,
        "unique_key": str(key),
        "created_date": created.strftime("%Y-%m-%dT%H:%M:%S.000"),
        "agency": agency,
        "agency_name": agency,
        "complaint_type": ctype,
        "descriptor": "General",
        "status": "Open",
        "borough": "BROOKLYN",
        "community_board": "05 BROOKLYN",
        "incident_zip": "11207",
        "open_data_channel_type": "PHONE",
        "latitude": "40.67",
        "longitude": "-73.89",
    }
    if closed < datetime(2026, 11, 20, 6, 0):
        row["closed_date"] = closed.strftime("%Y-%m-%dT%H:%M:%S.000")
        row["status"] = "Closed"
    return row


def history(days: int = 42) -> list[dict[str, Any]]:
    """3 agencies x 3 requests per NY-local day for `days` days before TODAY."""
    rows, key = [], 80000000
    for back in range(days, 0, -1):
        day = datetime.combine(TODAY - timedelta(days=back), datetime.min.time())
        for agency, ctype in AGENCIES:
            for i in range(3):
                key += 1
                created = day + timedelta(hours=9 + i)
                rows.append(_row(key, agency, ctype, created, "2026-11-20T11:00:00.000Z"))
    return rows


def bad_batch() -> list[dict[str, Any]]:
    """200 good new rows plus 10 rows with an empty agency (contract violation)."""
    rows, key = [], 81000000
    created = datetime(2026, 11, 19, 15, 0)
    for i in range(210):
        key += 1
        agency, ctype = AGENCIES[i % 3]
        r = _row(key, agency, ctype, created, "2026-11-20T16:00:00.000Z")
        if i >= 200:
            r["agency"] = ""
        rows.append(r)
    return rows


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[FakeSoda, str, Config]]:
    fake = FakeSoda(history())
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=100)
    with serve(fake) as url:
        yield fake, url, cfg


def _client(url: str, cfg: Config) -> SodaClient:
    return SodaClient(
        base_url=url,
        page_size=cfg.page_size,
        select=SOQL_SELECT,
        sleep=lambda _s: None,
        rng=random.Random(0),
        retry=RetryPolicy(max_attempts=2),
    )


def _run(conn: Any, url: str, cfg: Config, run_id: str) -> dict[str, dq.CheckResult]:
    pipeline.run_incremental(conn, _client(url, cfg), cfg, run_id, AS_OF)
    transform.rebuild(conn, AS_OF)
    checked, results = dq.run_checks(conn, AS_OF)
    assert checked == run_id
    dq.save(conn, run_id, AS_OF, results)
    return {r.check_id: r for r in results}


def test_clean_run_passes_every_check(
    env: tuple[FakeSoda, str, Config], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dq, "NEW_TYPE_LOOKBACK_DAYS", 28)  # the fixture holds 42 days
    _, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    res = _run(conn, url, cfg, "run1")

    assert {k: r.status for k, r in res.items()} == {
        "run_state": "pass",
        "completeness": "pass",
        "contract": "pass",
        "freshness": "pass",
        "volume": "pass",
        "new_complaint_types": "pass",
        "bad_close_rate": "pass",
    }
    c = res["completeness"].details
    assert (c["source_count"], c["landed_raw"], c["missing_rows"]) == (378, 378, 0)
    assert res["volume"].details["day"] == "2026-11-18" and res["volume"].observed == 1.0
    assert not dq.blocking(list(res.values()))


def test_injected_bad_batch_fails_contract_only_with_evidence(
    env: tuple[FakeSoda, str, Config],
) -> None:
    fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    _run(conn, url, cfg, "run1")
    fake.rows.extend(bad_batch())

    res = _run(conn, url, cfg, "run2")

    assert res["contract"].status == "fail"
    details = res["contract"].details
    assert details["rows_quarantined"] == 10
    assert details["rows_fetched"] == 378 + 210  # 2h overlap re-reads the earlier batch
    assert (
        details["top_reasons"][0]["rows"] == 10 and "agency" in details["top_reasons"][0]["reason"]
    )
    assert details["sample_unique_keys"] == [str(81000201 + i) for i in range(5)]
    # quarantined rows exist at source too, so completeness must not double-report them
    assert res["completeness"].status == "pass"
    assert res["completeness"].details["landed_quarantined"] == 10
    assert dq.blocking(list(res.values()))
    stored = conn.execute(
        "SELECT status, details_json FROM dq_results WHERE run_id='run2' AND check_id='contract'"
    ).fetchone()
    assert stored["status"] == "fail" and json.loads(stored["details_json"]) == details


def test_rows_missing_from_load_fail_completeness(env: tuple[FakeSoda, str, Config]) -> None:
    fake, url, cfg = env
    fake.count_bias = 40  # source says 418 rows exist; only 378 can be extracted
    conn = warehouse.connect(cfg.db_path)
    res = _run(conn, url, cfg, "run1")
    assert res["completeness"].status == "fail"
    assert res["completeness"].details["missing_rows"] == 40
    assert res["contract"].status == "pass"


def test_failed_count_does_not_stop_load_but_blocks_publish(
    env: tuple[FakeSoda, str, Config],
) -> None:
    fake, url, cfg = env
    fake.count_error = 400
    conn = warehouse.connect(cfg.db_path)
    res = _run(conn, url, cfg, "run1")
    assert warehouse.count(conn) == 378
    assert res["completeness"].status == "error"
    assert dq.blocking(list(res.values()))


def test_marts_older_than_latest_load_block_check(env: tuple[FakeSoda, str, Config]) -> None:
    _, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    _run(conn, url, cfg, "run1")
    conn.execute(
        "UPDATE pipeline_state SET value='2000-01-01T00:00:00+00:00' WHERE key='transform_built_at'"
    )
    run_id, results = dq.run_checks(conn, AS_OF)
    assert run_id == "run1"
    assert [(r.check_id, r.status) for r in results] == [("run_state", "error")]


def test_short_history_skips_baseline_checks(tmp_path: Path) -> None:
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=100)
    with serve(FakeSoda(history(days=10))) as url:
        conn = warehouse.connect(cfg.db_path)
        res = _run(conn, url, cfg, "run1")
    assert {k: res[k].status for k in ("volume", "new_complaint_types", "bad_close_rate")} == {
        "volume": "skipped",
        "new_complaint_types": "skipped",
        "bad_close_rate": "skipped",
    }
    assert res["contract"].status == "skipped"  # 90 rows < MIN_CONTRACT_ROWS
    assert not dq.blocking(list(res.values()))


def test_cli_check_is_repeatable_and_writes_step_summary(
    env: tuple[FakeSoda, str, Config], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    _run(conn, url, cfg, "run1")
    fake.rows.extend(bad_batch())
    pipeline.run_incremental(conn, _client(url, cfg), cfg, "run2", AS_OF)
    transform.rebuild(conn, AS_OF)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("SLA_DB_PATH", str(cfg.db_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    as_of = ["--as-of", AS_OF.isoformat()]
    assert cli.main(["check", *as_of]) == 1
    assert cli.main(["check", *as_of]) == 1

    rows = conn.execute(
        "SELECT check_id, status FROM dq_results WHERE run_id='run2' ORDER BY check_id"
    ).fetchall()
    assert len(rows) == 7  # one row per check, however often the run is re-checked
    assert dict(rows)["contract"] == "fail"
    text = summary.read_text()
    assert text.count("BLOCKED") == 2 and "| contract | fail | **fail** |" in text


def test_agency_bad_close_rise_and_new_type_warn_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 7 days x 3 DSNY rows = 21 recent rows; the production minimum (30) would skip it.
    monkeypatch.setattr(dq, "BAD_CLOSE_MIN_ROWS", 20)
    rows = history(days=90)
    for r in rows:
        created = datetime.fromisoformat(r["created_date"])
        if r["agency"] == "DSNY" and created.date() >= TODAY - timedelta(days=7):
            # instant duplicate closes: close_quality = instant_close
            r["closed_date"] = (created + timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%S.000")
            r["status"] = "Closed"
    new_type = _row(
        89000001, "DOT", "Scaffold Safety", datetime(2026, 11, 18, 10), "2026-11-20T11:00:00.000Z"
    )
    rows.append(new_type)
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=100)
    with serve(FakeSoda(rows)) as url:
        conn = warehouse.connect(cfg.db_path)
        res = _run(conn, url, cfg, "run1")

    bad = res["bad_close_rate"]
    assert bad.status == "warn"
    [flag] = bad.details["flagged_agencies"]
    assert (flag["agency"], flag["recent_pct"], flag["baseline_pct"]) == ("DSNY", 100.0, 0.0)
    assert len(flag["sample_unique_keys"]) == 5
    new = res["new_complaint_types"]
    assert new.status == "warn"
    assert new.details["new_types"] == [
        {"complaint_type": "Scaffold Safety", "agency": "DOT", "rows": 1}
    ]
    assert not dq.blocking(list(res.values()))  # warnings never block publishing


def test_new_type_uses_a_fixed_84_day_lookback(tmp_path: Path) -> None:
    """D72 / issue #7: a type seen 37 days before the checked day is known; one last seen
    86 days before (past the 84-day lookback) is new again, however much history is kept."""
    day = TODAY - timedelta(days=dq.VOLUME_LAG_DAYS)  # the day the check looks at
    at = datetime.combine(day, datetime.min.time())
    upd = "2026-11-20T11:00:00.000Z"
    rows = history(days=90)
    rows += [
        _row(89000002, "DEP", "Dry Weather Discharge", at - timedelta(days=37), upd),
        _row(89000003, "DEP", "Dry Weather Discharge", at + timedelta(hours=13), upd),
        _row(89000004, "DOT", "Scaffold Safety", at - timedelta(days=86), upd),
        _row(89000005, "DOT", "Scaffold Safety", at + timedelta(hours=14), upd),
        _row(89000006, "DOT", "Scaffold Safety", at + timedelta(hours=23, minutes=59), upd),
        # the next day's row is outside the checked day
        _row(89000007, "HPD", "Lead", at + timedelta(days=1, hours=1), upd),
    ]
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=100)
    with serve(FakeSoda(rows)) as url:
        conn = warehouse.connect(cfg.db_path)
        res = _run(conn, url, cfg, "run1")

    new = res["new_complaint_types"]
    assert (new.status, new.observed) == ("warn", 1.0)
    assert new.details == {
        "day": day.isoformat(),
        "lookback_days": 84,
        "new_types": [{"complaint_type": "Scaffold Safety", "agency": "DOT", "rows": 2}],
    }


def test_new_type_check_skips_until_the_lookback_is_loaded(tmp_path: Path) -> None:
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=100)
    with serve(FakeSoda(history(days=60))) as url:
        conn = warehouse.connect(cfg.db_path)
        res = _run(conn, url, cfg, "run1")
    assert res["new_complaint_types"].status == "skipped"
    assert res["bad_close_rate"].status != "skipped"  # 35 days is enough for that one
