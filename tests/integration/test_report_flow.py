"""Real data flow for the report: fake SODA -> extract-load -> transform -> check -> report.

A degraded complaint type (with a hostile name) is published, escaped in HTML and CSV;
a rerun is byte-identical; an injected bad batch keeps the previous site and marks it
stale (once, however many runs fail); the gate refuses unchecked or re-built marts.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fake_soda import FakeSoda, serve
from test_dq_flow import AS_OF, _client, _run, bad_batch, history

from sla_watch import cli, pipeline, report, transform, warehouse
from sla_watch.config import Config

pytestmark = pytest.mark.integration

HOSTILE = '=HYPERLINK("x")<script>alert(1)</script>'
LATEST_WEEK = date(2026, 11, 2)  # latest week mature for 7 days at AS_OF


def degraded_history() -> list[dict[str, Any]]:
    """DEP requests in the latest mature week take 10 days to close (baseline: 20h)."""
    rows = history()
    for r in rows:
        if r["agency"] != "DEP":
            continue
        r["complaint_type"] = HOSTILE
        created = datetime.fromisoformat(r["created_date"])
        if LATEST_WEEK <= created.date() < LATEST_WEEK + timedelta(days=7):
            r["closed_date"] = (created + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%S.000")
    return rows


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FakeSoda, str, Config]]:
    monkeypatch.setattr(transform, "MIN_COHORT", 20)  # 3 rows/day x 7 days = 21 per week
    fake = FakeSoda(degraded_history())
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=100)
    with serve(fake) as url:
        yield fake, url, cfg


def _files(d: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(d.iterdir())}


def test_publish_contains_exact_degraded_row_and_is_escaped(
    env: tuple[FakeSoda, str, Config], tmp_path: Path
) -> None:
    _, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    _run(conn, url, cfg, "run1")

    code, status = report.build(conn, tmp_path / "site", AS_OF)

    assert code == report.EXIT_PUBLISHED
    site = tmp_path / "site"
    assert sorted(p.name for p in site.iterdir()) == [
        "closure_weekly.csv",
        "degradation.csv",
        "index.html",
        "report.json",
        "status.json",
    ]
    deg = (site / "degradation.csv").read_text().splitlines()
    assert deg[0].startswith("community_board,agency,complaint_type,latest_week")
    degraded = [line for line in deg if line.endswith(",degraded")]
    assert degraded == [
        '05 BROOKLYN,DEP,"\'=HYPERLINK(""x"")<script>alert(1)</script>",'
        "2026-11-02,21,0.0,4,72,100.0,100.0,degraded"  # history starts Oct 9
    ]
    page = (site / "index.html").read_text()
    assert "<script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "Content-Security-Policy" in page and 'id="cb-05-brooklyn"' in page
    assert "Nov 2–8, 2026" in page
    st = json.loads((site / "status.json").read_text())
    assert st == status
    assert (st["stale"], st["published_run_id"], st["degraded_count"]) == (False, "run1", 1)
    assert st["data_through"] == "2026-11-20T11:00:00.000Z"
    assert st["source_lag_hours"] == 6.0 and st["blocked_by"] == []
    assert set(st["dq"]) >= {"run_state", "completeness", "contract"}


def test_rerun_is_byte_identical(env: tuple[FakeSoda, str, Config], tmp_path: Path) -> None:
    _, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    _run(conn, url, cfg, "run1")
    report.build(conn, tmp_path / "a", AS_OF)
    report.build(conn, tmp_path / "b", AS_OF)
    first = _files(tmp_path / "a")
    second = _files(tmp_path / "b")
    assert first == second


def test_bad_batch_keeps_previous_site_and_marks_it_stale_once(
    env: tuple[FakeSoda, str, Config], tmp_path: Path
) -> None:
    fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    _run(conn, url, cfg, "run1")
    report.build(conn, tmp_path / "v1", AS_OF)
    fake.rows.extend(bad_batch())
    _run(conn, url, cfg, "run2")

    later = AS_OF + timedelta(days=1)
    code, st = report.build(conn, tmp_path / "v2", later, previous=tmp_path / "v1")
    assert code == report.EXIT_STALE
    v1, v2 = _files(tmp_path / "v1"), _files(tmp_path / "v2")
    for name in report.CSV_FILES + ("report.json",):
        assert v2[name] == v1[name]
    assert (st["stale"], st["blocked_run_id"], st["blocked_by"]) == (True, "run2", ["contract"])
    assert st["published_run_id"] == "run1"
    assert st["stale_since"] == later.isoformat(timespec="seconds")
    # lag is measured to the batch behind the published data (run1), not the blocked run2
    run1_finished = conn.execute(
        "SELECT MAX(finished_at) FROM batches WHERE run_id='run1'"
    ).fetchone()[0]
    assert st["published_batch_finished_at"] == run1_finished
    assert st["pipeline_lag_hours"] == report.lag_hours(later, run1_finished)

    # a second failing day: banner not stacked, stale_since kept
    code, st3 = report.build(conn, tmp_path / "v3", later + timedelta(days=1), tmp_path / "v2")
    assert code == report.EXIT_STALE
    page = (tmp_path / "v3" / "index.html").read_text()
    assert page.count("This report is out of date") == 1
    assert st3["stale_since"] == st["stale_since"] and st3["published_run_id"] == "run1"
    assert "contract" in page


def test_gate_closed_without_previous_refuses_unless_bootstrap(
    env: tuple[FakeSoda, str, Config], tmp_path: Path
) -> None:
    fake, url, cfg = env
    fake.rows.extend(bad_batch())
    conn = warehouse.connect(cfg.db_path)
    _run(conn, url, cfg, "run1")

    with pytest.raises(report.PreviousSiteError):
        report.build(conn, tmp_path / "x", AS_OF, previous=tmp_path / "missing")
    code, st = report.build(conn, tmp_path / "y", AS_OF, bootstrap=True)
    assert code == report.EXIT_STALE and st["last_updated"] is None
    assert sorted(p.name for p in (tmp_path / "y").iterdir()) == ["index.html", "status.json"]


def test_gate_refuses_unchecked_and_rebuilt_marts(
    env: tuple[FakeSoda, str, Config], tmp_path: Path
) -> None:
    _, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    pipeline.run_incremental(conn, _client(url, cfg), cfg, "run1", AS_OF)
    transform.rebuild(conn, AS_OF)
    g = report.gate(conn)
    assert not g.open and "completeness" in g.blocked_by  # check never ran

    _run(conn, url, cfg, "run2")
    assert report.gate(conn).open
    conn.execute(
        "UPDATE pipeline_state SET value='2999-01-01T00:00:00+00:00' WHERE key='transform_built_at'"
    )
    g = report.gate(conn)
    assert not g.open and g.reason == "marts rebuilt after the last check"


def test_cli_report_exit_codes(
    env: tuple[FakeSoda, str, Config], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    _run(conn, url, cfg, "run1")
    monkeypatch.setenv("SLA_DB_PATH", str(cfg.db_path))
    as_of = ["--as-of", AS_OF.isoformat()]
    assert cli.main(["report", "--out", str(tmp_path / "s1"), *as_of]) == 0
    fake.rows.extend(bad_batch())
    _run(conn, url, cfg, "run2")
    assert cli.main(["report", "--out", str(tmp_path / "s2"), *as_of]) == 2
    args = ["report", "--out", str(tmp_path / "s3"), "--previous", str(tmp_path / "s1")]
    assert cli.main([*args, *as_of]) == 3
