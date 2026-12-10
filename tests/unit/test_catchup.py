"""The 12:47 catch-up skips only after a green pipeline job in the last 12 h (D68)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sla_watch import catchup

SRC = Path(__file__).resolve().parents[2] / "src"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


# Shapes copied from `gh api repos/.../actions/runs/<id>/jobs --jq '.jobs[] | {...}'` on
# 2026-12-10. Run 2 is the 2026-12-09 06:17 cron delivered at 20:53 UTC: pipeline green,
# deploy red (Pages off). Run 1 is the 2026-12-09 12:47 catch-up delivered at 03:39 UTC
# on 2026-12-10: completeness failed (issue #4) but it still saved a snapshot, so the
# old snapshot-based gate would have skipped every later catch-up that UTC day.
GREEN_LATE_DAILY = [
    {
        "completed_at": "2026-12-09T20:57:50Z",
        "conclusion": "success",
        "name": "pipeline",
        "run_id": 2,
    },
    {
        "completed_at": "2026-12-09T20:58:20Z",
        "conclusion": "failure",
        "name": "deploy",
        "run_id": 2,
    },
]
RED_CATCH_UP = [
    {"completed_at": "2026-12-10T03:39:53Z", "conclusion": "success", "name": "gate", "run_id": 1},
    {
        "completed_at": "2026-12-10T03:45:24Z",
        "conclusion": "failure",
        "name": "pipeline",
        "run_id": 1,
    },
    {
        "completed_at": "2026-12-10T03:45:32Z",
        "conclusion": "failure",
        "name": "deploy",
        "run_id": 1,
    },
    {
        "completed_at": "2026-12-10T03:45:33Z",
        "conclusion": "success",
        "name": "issues",
        "run_id": 1,
    },
]
HISTORY = GREEN_LATE_DAILY + RED_CATCH_UP


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


def _job(**kw: object) -> dict[str, object]:
    base: dict[str, object] = {
        "name": "pipeline",
        "conclusion": "success",
        "completed_at": "2026-12-10T07:00:00Z",
        "run_id": 9,
    }
    base.update(kw)
    return base


def test_a_late_catch_up_after_a_green_daily_skips() -> None:
    # The real 2026-12-10 03:39 delivery: the daily published 6.7 h earlier.
    hit = catchup.recent_green(GREEN_LATE_DAILY, _at("2026-12-10T03:39:46Z"))
    assert hit is not None and hit["run_id"] == 2


def test_a_red_run_does_not_suppress_the_next_catch_up() -> None:
    # Later the same UTC day: the last green job is > 12 h old, the red one is ignored.
    assert catchup.recent_green(HISTORY, NOW) is None


def test_a_green_pipeline_job_skips_even_if_deploy_failed() -> None:
    jobs = [*HISTORY, _job(run_id=3), _job(run_id=3, name="deploy", conclusion="failure")]
    hit = catchup.recent_green(jobs, NOW)
    assert hit is not None and hit["run_id"] == 3


@pytest.mark.parametrize(
    "job",
    [
        _job(name="gate"),  # a green gate/issues job proves nothing
        _job(conclusion="cancelled"),
        _job(conclusion=None, completed_at=None),  # still running
        _job(completed_at="2026-12-10T00:00:00Z"),  # exactly 12 h ago: outside
        _job(completed_at="2026-12-09T23:59:59Z"),
        _job(completed_at="2026-12-10T12:00:01Z"),  # after `now`: clock skew, ignore
        _job(completed_at="not a time"),
    ],
)
def test_only_a_successful_pipeline_job_in_the_window_counts(job: dict[str, object]) -> None:
    assert catchup.recent_green([job], NOW) is None


def test_window_edges_and_offsets() -> None:
    assert catchup.recent_green([_job(completed_at="2026-12-10T00:00:01Z")], NOW) is not None
    # 19:30 EST on 2026-12-09 = 00:30 UTC on 2026-12-10: inside the window.
    assert catchup.recent_green([_job(completed_at="2026-12-09T19:30:00-05:00")], NOW)
    assert catchup.recent_green([_job(completed_at="2026-12-10T12:00:00Z")], NOW)


def test_the_latest_green_job_is_reported() -> None:
    jobs = [_job(run_id=4, completed_at="2026-12-10T11:00:00Z"), _job(run_id=5)]
    hit = catchup.recent_green(jobs, NOW)
    assert hit is not None and hit["run_id"] == 4


def test_parse_skips_blank_lines_and_rejects_garbage() -> None:
    assert catchup.parse_jobs(["", json.dumps(_job()), "  "]) == [_job()]
    with pytest.raises(catchup.InputError, match="line 1: not JSON"):
        catchup.parse_jobs(["{oops"])
    with pytest.raises(catchup.InputError, match="line 2: not a job object"):
        catchup.parse_jobs([json.dumps(_job()), "[1, 2]"])


def _run(stdin: str, *args: str) -> subprocess.CompletedProcess[str]:
    # -S: no site-packages, which proves the module runs on the gate's bare system Python.
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(SRC)}
    return subprocess.run(
        [sys.executable, "-S", "-m", "sla_watch.catchup", *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


def test_cli_exit_codes_match_the_gate_contract() -> None:
    lines = "\n".join(json.dumps(j) for j in HISTORY) + "\n"

    run = _run(lines, "--now", "2026-12-10T12:47:00Z")
    assert run.returncode == 1, run.stderr
    assert json.loads(run.stdout) == {
        "event": "catchup_decision",
        "now": "2026-12-10T12:47:00+00:00",
        "window_hours": 12,
        "jobs_seen": 6,
        "green_run_id": None,
        "run": True,
    }

    skip = _run(lines, "--now", "2026-12-10T03:39:46Z")
    assert skip.returncode == 0, skip.stderr
    assert json.loads(skip.stdout)["green_run_id"] == 2

    assert _run("", "--now", "2026-12-10T12:47:00Z").returncode == 1  # no recent runs
    assert _run("", "--now", "2026-12-10T12:47:00").returncode == 2  # naive time refused
    bad = _run("<html>rate limited</html>\n")
    assert bad.returncode == 2
    assert json.loads(bad.stdout)["event"] == "catchup_input_error"
