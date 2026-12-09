"""Real data flow for the investigator: fake SODA -> load -> transform -> check -> investigate.

Covers criterion 4's last part ("evidence bundle written, investigator produces an issue
body") and the live case it was built for: an agency's bad-close rate jumps because one
complaint type starts closing instantly.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fake_soda import FakeSoda, serve
from test_dq_flow import AS_OF, TODAY, _run, bad_batch, history

from sla_watch import cli, dq, warehouse
from sla_watch import investigate as iv
from sla_watch.config import Config

pytestmark = pytest.mark.integration


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _files(out: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(out.iterdir())}


def test_clean_run_produces_no_issue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=100)
    with serve(FakeSoda(history())) as url:
        _run(warehouse.connect(cfg.db_path), url, cfg, "run1")
    monkeypatch.setenv("SLA_DB_PATH", str(cfg.db_path))

    assert cli.main(["investigate", "--out", str(tmp_path / "inv")]) == 0

    assert sorted(p.name for p in (tmp_path / "inv").iterdir()) == ["investigation.json"]
    bundle = json.loads((tmp_path / "inv" / "investigation.json").read_text())
    assert bundle == {"run_id": "run1", "findings": []}


def test_injected_bad_batch_yields_contract_issue_read_only_and_repeatable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeSoda(history())
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=100)
    with serve(fake) as url:
        conn = warehouse.connect(cfg.db_path)
        _run(conn, url, cfg, "run1")
        fake.rows.extend(bad_batch())
        res = _run(conn, url, cfg, "run2")
    conn.close()
    assert res["contract"].status == "fail" and dq.blocking(list(res.values()))
    monkeypatch.setenv("SLA_DB_PATH", str(cfg.db_path))
    before = _digest(cfg.db_path)

    out1, out2 = tmp_path / "a", tmp_path / "b"
    assert cli.main(["investigate", "--out", str(out1), "--run-id", "run2"]) == 0
    assert cli.main(["investigate", "--out", str(out2)]) == 0  # latest checked = run2

    assert _digest(cfg.db_path) == before  # read-only (D51)
    assert _files(out1) == _files(out2)  # deterministic
    assert sorted(_files(out1)) == ["investigation.json", "issue-contract.md"]
    title, marker, *rest = (out1 / "issue-contract.md").read_text().splitlines()
    assert title == "Data quality: contract fail (first seen run run2)"
    assert marker == "<!-- sla-watch check=contract -->"
    text = "\n".join(rest)
    assert "Schema/format change at the source: 100% of quarantined rows" in text
    assert '"81000201"' in text  # sample key in the stored evidence block
    bundle = json.loads((out1 / "investigation.json").read_text())
    [finding] = bundle["findings"]
    assert finding["check_id"] == "contract" and finding["details"]["rows_quarantined"] == 10


def test_missing_db_fails_without_creating_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SLA_DB_PATH", str(tmp_path / "nope.db"))
    assert cli.main(["investigate", "--out", str(tmp_path / "inv")]) == 1
    assert not (tmp_path / "nope.db").exists()


def test_bad_close_spike_is_traced_to_agency_flag_and_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 7 days x 3 DSNY rows = 21 recent rows; lower both minimums to match the fixture.
    monkeypatch.setattr(dq, "BAD_CLOSE_MIN_ROWS", 20)
    monkeypatch.setattr(iv, "BAD_CLOSE_MIN_ROWS", 20)
    rows = history()
    for r in rows:
        created = datetime.fromisoformat(r["created_date"])
        if r["agency"] == "DSNY" and created.date() >= TODAY - timedelta(days=7):
            r["closed_date"] = (created + timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%S.000")
            r["status"] = "Closed"
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=100)
    with serve(FakeSoda(rows)) as url:
        conn = warehouse.connect(cfg.db_path)
        res = _run(conn, url, cfg, "run1")
    assert res["bad_close_rate"].status == "warn"

    findings = iv.investigate(conn, "run1")
    [f] = findings
    [a] = f.drilldown
    assert (a["agency"], a["rise_pp"], a["mismatch"]) == ("DSNY", 100.0, False)
    assert (a["recent_rows"], a["baseline_rows"]) == (21, 84)
    # open = still-open `ok` rows; instantly closed rows are not open
    assert (a["recent_open_pct"], a["baseline_open_pct"]) == (0.0, 0.0)
    assert a["by_flag"][0] == {"key": "instant_close", "pp": 100.0, "recent": 21, "share": 1.0}
    assert a["by_type"][0]["key"] == "Missed Collection"
    assert f.hypotheses[0].startswith("`instant_close` spike in `DSNY` / `Missed Collection`")
    assert not any(h.startswith("Caveat") for h in f.hypotheses)  # instant closes don't accrue

    out = tmp_path / "inv"
    [path] = iv.write(out, "run1", findings)
    body = path.read_text()
    assert path.name == "issue-bad_close_rate.md"
    assert "| `instant_close` | +100 | 100% | 21 |" in body


def test_check_exports_checked_run_id_for_the_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config(db_path=tmp_path / "wh.db", landing_dir=tmp_path / "landing", page_size=100)
    with serve(FakeSoda(history())) as url:
        _run(warehouse.connect(cfg.db_path), url, cfg, "run1")
    gh_out = tmp_path / "gh_output"
    monkeypatch.setenv("SLA_DB_PATH", str(cfg.db_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    assert cli.main(["check", "--as-of", AS_OF.isoformat()]) == 0
    assert gh_out.read_text() == "checked_run_id=run1\n"
