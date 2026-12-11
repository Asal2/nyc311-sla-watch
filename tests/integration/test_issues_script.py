"""`.github/scripts/issues.sh` against a fake `gh` (D52, D69).

The live `issues` job of 2026-12-10 22:42 UTC (run 48664293316) failed on one
`gh: HTTP 500` and posted nothing. These tests run the real script: a transient 5xx is
retried, a POST that landed despite a 500 does not create a duplicate issue, a 4xx or a
persistent 5xx fails, and a failed listing posts nothing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from sla_watch.investigate import marker

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        shutil.which("bash") is None or shutil.which("jq") is None, reason="needs bash + jq"
    ),
]

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github" / "scripts" / "issues.sh"
FAKE_GH = ROOT / "tests" / "fake_gh.py"
BOT = "github-actions[bot]"
REPO_PATH = "repos/o/r"


def _issue(number: int, check: str, *, state: str = "open", user: str = BOT) -> dict[str, Any]:
    body = f"{marker(check)}\nold evidence"
    return {"number": number, "title": check, "body": body, "labels": [], "state": state,
            "user": user}  # fmt: skip


def _setup(
    tmp: Path,
    checks: list[str],
    *,
    issues: list[dict[str, Any]] | None = None,
    faults: list[dict[str, Any]] | None = None,
    labels: list[str] | None = None,
) -> tuple[dict[str, str], Path, Path]:
    bindir = tmp / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_GH}" "$@"\n')
    gh.chmod(0o755)
    state = tmp / "gh-state.json"
    state.write_text(
        json.dumps(
            {
                "labels": ["dq-investigator"] if labels is None else labels,
                "issues": issues or [],
                "comments": [],
                "calls": [],
                "faults": faults or [],
            }
        )
    )
    inv = tmp / "investigation"
    inv.mkdir()
    for check in checks:
        (inv / f"issue-{check}.md").write_text(
            f"Data quality: {check} warn\n{marker(check)}\nnew evidence for {check}\n"
        )
    env = {
        **os.environ,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "o/r",
        "FAKE_GH_STATE": str(state),
        "GH_BACKOFF_S": "0",
    }
    return env, state, inv


def _run(env: dict[str, str], inv: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), str(inv)], env=env, capture_output=True, text=True, timeout=60
    )


def _state(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text())
    return data


def _posts(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in state["calls"] if c["method"] == "POST"]


def test_comments_on_matching_issue_and_opens_new_one(tmp_path: Path) -> None:
    env, sp, inv = _setup(
        tmp_path,
        ["bad_close_rate", "volume"],
        issues=[
            _issue(1, "bad_close_rate"),
            _issue(2, "volume", state="closed"),  # closed: a new one is opened
            _issue(3, "volume", user="someone"),  # not the bot: ignored
        ],
        labels=[],
    )
    res = _run(env, inv)
    assert res.returncode == 0, res.stderr
    s = _state(sp)
    assert "issue-bad_close_rate.md: commented on #1" in res.stdout
    assert "issue-volume.md: opened #4" in res.stdout
    assert s["labels"] == ["dq-investigator"]  # created on first use
    assert s["comments"] == [
        {"issue": 1, "body": f"{marker('bad_close_rate')}\nnew evidence for bad_close_rate"}
    ]
    new = s["issues"][-1]
    assert new["body"].splitlines()[0] == marker("volume")
    assert new["labels"] == ["dq-investigator"]


def test_transient_500s_are_retried(tmp_path: Path) -> None:
    env, sp, inv = _setup(
        tmp_path,
        ["bad_close_rate"],
        issues=[_issue(1, "bad_close_rate")],
        faults=[
            {"method": "GET", "path": f"{REPO_PATH}/labels", "status": 502, "times": 1},
            {"method": "GET", "path": f"{REPO_PATH}/issues", "status": 500, "times": 2},
            {"method": "POST", "path": f"{REPO_PATH}/issues/1/comments", "status": 429, "times": 1},
        ],  # fmt: skip
    )
    res = _run(env, inv)
    assert res.returncode == 0, res.stderr
    s = _state(sp)
    assert len(s["comments"]) == 1
    assert res.stderr.count("transient GitHub API error") == 4


def test_create_that_landed_despite_500_is_not_duplicated(tmp_path: Path) -> None:
    env, sp, inv = _setup(
        tmp_path,
        ["volume"],
        faults=[
            {
                "method": "POST",
                "path": f"{REPO_PATH}/issues",
                "status": 500,
                "times": 1,
                "applied": True,
            },
        ],  # fmt: skip
    )
    res = _run(env, inv)
    assert res.returncode == 0, res.stderr
    s = _state(sp)
    assert [i["number"] for i in s["issues"]] == [1]
    assert len(_posts(s)) == 1  # re-listed instead of re-sending
    assert "#1 now carries the marker" in res.stderr


def test_create_that_did_not_land_is_resent(tmp_path: Path) -> None:
    env, sp, inv = _setup(
        tmp_path,
        ["volume"],
        faults=[{"method": "POST", "path": f"{REPO_PATH}/issues", "status": 503, "times": 2}],
    )
    res = _run(env, inv)
    assert res.returncode == 0, res.stderr
    s = _state(sp)
    assert [i["number"] for i in s["issues"]] == [1]
    assert len(_posts(s)) == 3
    assert "issue-volume.md: opened #1" in res.stdout


def test_4xx_fails_at_once(tmp_path: Path) -> None:
    env, sp, inv = _setup(
        tmp_path,
        ["bad_close_rate"],
        issues=[_issue(1, "bad_close_rate")],
        faults=[
            {"method": "POST", "path": f"{REPO_PATH}/issues/1/comments", "status": 403, "times": 9},
        ],  # fmt: skip
    )
    res = _run(env, inv)
    assert res.returncode == 1
    assert "could not comment on #1" in res.stdout
    assert len(_posts(_state(sp))) == 1  # no retry


def test_persistent_listing_error_posts_nothing(tmp_path: Path) -> None:
    env, sp, inv = _setup(
        tmp_path,
        ["bad_close_rate", "volume"],
        faults=[{"method": "GET", "path": f"{REPO_PATH}/issues", "status": 500, "times": 99}],
    )
    res = _run(env, inv)
    assert res.returncode == 1
    assert "could not list open issues; nothing posted" in res.stdout
    s = _state(sp)
    assert _posts(s) == []
    assert sum(c["path"].startswith(f"{REPO_PATH}/issues?") for c in s["calls"]) == 4


def test_bad_marker_posts_nothing(tmp_path: Path) -> None:
    env, sp, inv = _setup(tmp_path, ["volume"])
    (inv / "issue-zz.md").write_text("title\n<!-- not a marker -->\nbody\n")
    res = _run(env, inv)
    assert res.returncode == 1
    assert "bad marker in issue-zz.md" in res.stdout
    assert _state(sp)["calls"] == []


def test_no_bodies_is_a_no_op(tmp_path: Path) -> None:
    env, sp, inv = _setup(tmp_path, [])
    res = _run(env, inv)
    assert res.returncode == 0
    assert "nothing to post" in res.stdout
    assert _state(sp)["calls"] == []


def test_retried_listing_still_pages_past_100(tmp_path: Path) -> None:
    # Real gh prints the error body on stdout too; it must not leak into the listing,
    # or paging stops at page 1 and the marker on page 2 is missed (duplicate issue).
    others = [_issue(n, f"other_{n}") for n in range(1, 121)]
    env, sp, inv = _setup(
        tmp_path,
        ["volume"],
        issues=[*others, _issue(121, "volume")],
        faults=[{"method": "GET", "path": f"{REPO_PATH}/issues", "status": 500, "times": 1}],
    )
    res = _run(env, inv)
    assert res.returncode == 0, res.stderr
    s = _state(sp)
    assert "issue-volume.md: commented on #121" in res.stdout
    assert len(s["issues"]) == 121
    assert s["comments"][0]["issue"] == 121


def test_listing_that_is_not_a_list_posts_nothing(tmp_path: Path) -> None:
    env, sp, inv = _setup(tmp_path, ["volume"])
    gh = tmp_path / "bin" / "gh"
    real = gh.read_text()
    # a 200 whose body is not an array (e.g. a proxy page) must abort, not post
    gh.write_text(
        real.replace("exec ", 'case "$*" in *"issues?state"*) echo "{}"; exit 0;; esac\nexec ', 1)
    )
    res = _run(env, inv)
    assert res.returncode == 1
    assert "could not list open issues; nothing posted" in res.stdout
    assert _posts(_state(sp)) == []
