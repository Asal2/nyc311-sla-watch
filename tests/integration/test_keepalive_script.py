"""`.github/scripts/keepalive.sh` against a stub `gh` (D71).

Every pipeline run re-enables pipeline.yml so GitHub does not disable the cron after 60
days without commits. Success → exit 0; transient errors are retried and end in a warning
(exit 0); other 4xx are permanent → `::error`, exit 1.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash"),
]

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github" / "scripts" / "keepalive.sh"

# Like real gh: on error, a JSON body on stdout and `gh: <msg> (HTTP <code>)` on stderr.
# STUB_STATUSES is a space-separated list consumed one per call; the last one repeats.
STUB = """#!/bin/bash
echo "$@" >>"$STUB_CALLS"
n=$(wc -l <"$STUB_CALLS")
read -ra s <<<"$STUB_STATUSES"
idx=$(( n - 1 < ${#s[@]} ? n - 1 : ${#s[@]} - 1 ))
st=${s[$idx]}
if [ "$st" = 0 ]; then exit 0; fi
echo '{"message":"stub","status":"'"$st"'"}'
if [ "$st" = net ]; then echo "error connecting to api.github.com" >&2; exit 1; fi
echo "gh: stub error (HTTP $st)" >&2
exit 1
"""


def _run(tmp: Path, statuses: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir = tmp / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(STUB)
    gh.chmod(0o755)
    calls = tmp / "calls"
    calls.touch()
    env = {
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "o/r",
        "GH_ATTEMPTS": "3",
        "GH_BACKOFF_S": "0",
        "STUB_STATUSES": statuses,
        "STUB_CALLS": str(calls),
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30, check=False
    )
    return proc, calls.read_text().splitlines()


ENABLE = "api -X PUT repos/o/r/actions/workflows/pipeline.yml/enable --silent"


def test_enable_once_on_success(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, "0")
    assert proc.returncode == 0, proc.stderr
    assert calls == [ENABLE]
    assert "re-enabled pipeline.yml" in proc.stdout
    assert "::" not in proc.stdout


@pytest.mark.parametrize("first", ["500", "429", "net"])
def test_transient_error_is_retried(tmp_path: Path, first: str) -> None:
    proc, calls = _run(tmp_path, f"{first} 0")
    assert proc.returncode == 0, proc.stderr
    assert calls == [ENABLE, ENABLE]
    assert "::warning" not in proc.stdout


def test_transient_errors_outlasting_retries_warn_and_pass(tmp_path: Path) -> None:
    proc, calls = _run(tmp_path, "502")
    assert proc.returncode == 0
    assert len(calls) == 3
    assert "::warning title=Cron keepalive skipped::" in proc.stdout
    assert "HTTP 502" in proc.stdout
    assert '{"message"' not in proc.stdout  # gh's error body never reaches the log


@pytest.mark.parametrize("status", ["403", "404"])
def test_permanent_error_fails_at_once(tmp_path: Path, status: str) -> None:
    proc, calls = _run(tmp_path, status)
    assert proc.returncode == 1
    assert calls == [ENABLE]
    assert "::error title=Cron keepalive failed::" in proc.stdout
    assert f"HTTP {status}" in proc.stdout


def test_missing_environment_fails(tmp_path: Path) -> None:
    proc = subprocess.run(
        ["bash", str(SCRIPT)],
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode != 0
    assert "GITHUB_REPOSITORY is not set" in proc.stderr
