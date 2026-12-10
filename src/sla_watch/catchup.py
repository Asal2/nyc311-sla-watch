"""Should the 12:47 UTC catch-up run do anything? (D68)

The gate job feeds this the jobs of recent completed `pipeline.yml` runs as JSON lines
(`{"run_id", "name", "conclusion", "completed_at"}`, as `gh api .../jobs --jq` prints
them). A green `pipeline` job means its Verdict saw a fresh published report and saved
state. The catch-up is skipped only when such a job finished within the last
`WINDOW_HOURS` (12 h). A red run that still saved a snapshot no longer suppresses it (issue #4).

Why a rolling window and not "today (UTC)": GitHub delivers these crons 14-15 h late
(the 2026-12-09 12:47 cron ran at 03:39 UTC on 2026-12-10), so the catch-up lands on the
next UTC day and a calendar test would never skip. The two crons are ~6.5 h apart both on
time and at the observed lag, so 12 h covers "the daily already published" either way.

Standard library only, so the gate can run it with the runner's system Python without
installing the project:

    ... | PYTHONPATH=src python3 -m sla_watch.catchup [--now ISO-8601]

Exit 0: a green pipeline job finished within the window, skip. Exit 1: none, run.
Exit 2: unreadable input; the gate runs the catch-up anyway (fail open: an extra run is
idempotent and costs only free minutes, a skipped one can cost a day of criterion 6).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

PIPELINE_JOB = "pipeline"
WINDOW_HOURS = 12


class InputError(ValueError):
    """A line is not a job object this module understands."""


def parse_jobs(lines: Iterable[str]) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise InputError(f"line {n}: not JSON ({exc.msg})") from None
        if not isinstance(obj, dict) or not isinstance(obj.get("name"), str):
            raise InputError(f"line {n}: not a job object")
        jobs.append(obj)
    return jobs


def recent_green(
    jobs: Iterable[Mapping[str, Any]], now: datetime, hours: int = WINDOW_HOURS
) -> Mapping[str, Any] | None:
    """The latest `pipeline` job that concluded `success` in `(now - hours, now]`, if any."""
    since = now - timedelta(hours=hours)
    best: tuple[datetime, Mapping[str, Any]] | None = None
    for job in jobs:
        if job.get("name") != PIPELINE_JOB or job.get("conclusion") != "success":
            continue
        raw = job.get("completed_at")
        if not isinstance(raw, str):
            continue
        try:
            done = datetime.fromisoformat(raw).astimezone(UTC)
        except ValueError:
            continue
        if since < done <= now and (best is None or done > best[0]):
            best = (done, job)
    return best[1] if best else None


def _aware(text: str) -> datetime:
    t = datetime.fromisoformat(text)
    if t.tzinfo is None:
        raise ValueError("needs a UTC offset")
    return t.astimezone(UTC)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sla_watch.catchup", description=__doc__)
    ap.add_argument("--now", type=_aware, default=None, help="ISO-8601 with offset; default now")
    args = ap.parse_args(argv)
    now = args.now or datetime.now(UTC)
    try:
        jobs = parse_jobs(sys.stdin)
    except InputError as exc:
        print(json.dumps({"event": "catchup_input_error", "error": str(exc)}))
        return 2
    hit = recent_green(jobs, now)
    print(
        json.dumps(
            {
                "event": "catchup_decision",
                "now": now.isoformat(),
                "window_hours": WINDOW_HOURS,
                "jobs_seen": len(jobs),
                "green_run_id": hit.get("run_id") if hit else None,
                "run": hit is None,
            }
        )
    )
    return 0 if hit else 1


if __name__ == "__main__":
    sys.exit(main())
