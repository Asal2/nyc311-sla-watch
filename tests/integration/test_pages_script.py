"""`.github/scripts/pages-enabled.sh` against a stub `gh` (D70).

On 2026-12-11 the gate skipped the catch-up (run 48726161463) and deploy still ran and
failed, because Pages is not enabled. The script decides whether deploy publishes:
HTTP 404 → skip with a notice; success → publish; any other error → try anyway.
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
SCRIPT = ROOT / ".github" / "scripts" / "pages-enabled.sh"

# Like real gh: on error, a JSON body on stdout and `gh: <msg> (HTTP <code>)` on stderr.
STUB = """#!/bin/sh
echo "$@" >>"$STUB_CALLS"
if [ "$STUB_STATUS" = 0 ]; then exit 0; fi
echo '{"message":"stub","status":"'"$STUB_STATUS"'"}'
echo "gh: stub error (HTTP $STUB_STATUS)" >&2
exit 1
"""


def _run(tmp: Path, status: int) -> tuple[subprocess.CompletedProcess[str], str, str]:
    bindir = tmp / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(STUB)
    gh.chmod(0o755)
    out, calls = tmp / "output", tmp / "calls"
    out.touch()
    env = {
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_OUTPUT": str(out),
        "STUB_STATUS": str(status),
        "STUB_CALLS": str(calls),
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30, check=False
    )
    return proc, out.read_text(), calls.read_text()


def test_enabled_pages_publish(tmp_path: Path) -> None:
    proc, output, calls = _run(tmp_path, 0)
    assert proc.returncode == 0, proc.stderr
    assert output == "enabled=true\n"
    assert calls.split() == ["api", "repos/o/r/pages", "--silent"]


def test_pages_off_skips_with_notice_and_passes(tmp_path: Path) -> None:
    proc, output, _ = _run(tmp_path, 404)
    assert proc.returncode == 0, proc.stderr
    assert output == "enabled=false\n"
    assert "::notice title=Pages not enabled::" in proc.stdout
    assert '{"message"' not in proc.stdout  # gh's error body never reaches the log as data


@pytest.mark.parametrize("status", [403, 500])
def test_other_errors_fail_open(tmp_path: Path, status: int) -> None:
    proc, output, _ = _run(tmp_path, status)
    assert proc.returncode == 0, proc.stderr
    assert output == "enabled=true\n"
    assert "::warning title=Pages check failed::" in proc.stdout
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
