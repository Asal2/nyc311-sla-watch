"""Offline end-to-end demo: the real `sla-watch` CLI against a local fake SODA server.

`make demo` runs this file as a script and leaves the published site in `demo-site/`;
pytest runs the same flow into a temp dir so the README command can't rot (D64).

Data: 88 NY-local days before today, 3 agencies x 5 requests/day in one community
board, closed 20 h after creation. In the latest week that is mature for 7 days, DEP
"Water Leak" requests take 10 days to close, so the degradation mart flags it.
Every step's exit code is checked; a second extract-load must leave the warehouse
row count and content checksum unchanged (idempotency).
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tests/ (fake_soda)
from fake_soda import FakeSoda, serve  # noqa: E402

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
NY = ZoneInfo("America/New_York")
DAYS = 88  # latest mature week + 4 baseline weeks (R8-2); 86-day new-type lookback (D72)
PER_DAY = 5  # 35 per weekly cohort >= MIN_COHORT (30) without patching (R8-1)
AGENCIES = [("DSNY", "Missed Collection"), ("DEP", "Water Leak"), ("NYPD", "Noise - Street")]
DEGRADED = ("DEP", "Water Leak")
STEP_TIMEOUT_S = 90  # a hung step fails the demo instead of blocking CI (R8-7)


def build_rows(now: datetime) -> list[dict[str, Any]]:
    """Synthetic history relative to `now`; nothing is created or updated after it."""
    from sla_watch.transform import latest_mature_week

    today = now.astimezone(NY).date()
    slow_week = latest_mature_week(now)
    updated = (now - timedelta(hours=1)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    rows: list[dict[str, Any]] = []
    key = 90_000_000
    for back in range(DAYS, 0, -1):
        day = today - timedelta(days=back)
        for agency, ctype in AGENCIES:
            for i in range(PER_DAY):
                key += 1
                created = datetime.combine(day, datetime.min.time()) + timedelta(hours=8 + 2 * i)
                slow = (agency, ctype) == DEGRADED and slow_week <= day < slow_week + timedelta(7)
                closed = created + (timedelta(days=10) if slow else timedelta(hours=20))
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
                if back > 2:  # the last two days stay open: no close time near `now` (R8-3)
                    row["closed_date"] = closed.strftime("%Y-%m-%dT%H:%M:%S.000")
                    row["status"] = "Closed"
                rows.append(row)
    return rows


def _env(url: str, work: Path) -> dict[str, str]:
    """Allowlisted env: no real token, no SLA_*/GITHUB_* leakage, no proxy (R8-5)."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "SYSTEMROOT") if k in os.environ}
    env.update(
        PYTHONPATH=str(ROOT / "src"),
        SODA_BASE_URL=url,
        SLA_DB_PATH=str(work / "warehouse.db"),
        SLA_LANDING_DIR=str(work / "landing"),
        SLA_PAGE_SIZE="100",
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
    )
    return env


def _cli(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "sla_watch.cli", *args],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=STEP_TIMEOUT_S,
        check=False,
    )


def run_demo(site: Path, work: Path, echo: bool = False) -> dict[str, Any]:
    """Run the daily flow; raise AssertionError on any unexpected exit code or result."""
    work.mkdir(parents=True, exist_ok=True)
    rows = build_rows(datetime.now(UTC))
    with serve(FakeSoda(rows)) as url:
        env = _env(url, work)

        def step(expected: int, *args: str) -> str:
            res = _cli(env, *args)
            if echo:
                print(f"$ sla-watch {' '.join(args)}  -> exit {res.returncode}")
            if res.returncode != expected:
                raise AssertionError(
                    f"`sla-watch {' '.join(args)}` exited {res.returncode}, expected "
                    f"{expected}\n--- stderr (tail) ---\n{res.stderr[-3000:]}"
                )
            return res.stdout

        step(0, "extract-load")
        step(0, "reconcile")
        as_of = datetime.now(UTC).isoformat(timespec="seconds")  # one shared as-of (R8-3)
        step(0, "transform", "--as-of", as_of)
        step(0, "check", "--as-of", as_of)
        step(0, "report", "--out", str(site), "--as-of", as_of)
        before = json.loads(step(0, "status"))
        step(0, "extract-load")  # same source again: must change nothing
        after = json.loads(step(0, "status"))

    status = json.loads((site / "status.json").read_text(encoding="utf-8"))
    with (site / "degradation.csv").open(encoding="utf-8", newline="") as fh:
        degraded = [r for r in csv.DictReader(fh) if r["status"] == "degraded"]
    assert before["rows"] == len(rows), before
    assert (after["rows"], after["checksum"]) == (before["rows"], before["checksum"]), (
        before,
        after,
    )
    assert after["batches"] == before["batches"] + 1
    assert status["stale"] is False and status["blocked_by"] == []
    assert status["degraded_count"] == 1, status
    assert [(r["agency"], r["complaint_type"]) for r in degraded] == [DEGRADED]
    assert set(status["dq"].values()) == {"pass"}, status["dq"]
    return {"rows": len(rows), "warehouse": after, "status": status, "degraded": degraded}


def test_demo_runs_the_daily_flow_offline(tmp_path: Path) -> None:
    out = run_demo(tmp_path / "site", tmp_path / "work")
    assert (tmp_path / "site" / "index.html").stat().st_size > 0
    assert out["degraded"][0]["community_board"] == "05 BROOKLYN"


def main() -> int:
    import tempfile

    site = Path(sys.argv[1] if len(sys.argv) > 1 else "demo-site").resolve()
    if site.exists() and any(site.iterdir()):
        print(f"{site} is not empty; remove it or pass another directory", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="sla-demo-") as tmp:
        out = run_demo(site, Path(tmp), echo=True)
    st, wh = out["status"], out["warehouse"]
    print(f"\nLoaded {out['rows']} synthetic requests; re-run changed nothing")
    print(f"  rows={wh['rows']} batches={wh['batches']} checksum={wh['checksum'][:16]}…")
    print(f"DQ checks: {', '.join(f'{k}={v}' for k, v in st['dq'].items())}")
    for r in out["degraded"]:
        print(
            f"Degraded: {r['community_board']} / {r['agency']} / {r['complaint_type']}: "
            f"closed within 7 days {r['latest_pct']} % in week {r['latest_week']} "
            f"vs {r['baseline_pct']} % baseline"
        )
    print(f"Site: {site}/index.html  (status.json, degradation.csv, closure_weekly.csv)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
