from __future__ import annotations

import io
import json
from datetime import UTC, date, datetime

import pytest

from sla_watch import cli, state


def _pair(stamp: str, run: str = "r") -> list[str]:
    n = f"state-{stamp}-{run}.db.gz"
    return [n, n + ".sha256"]


def test_asset_names_sort_by_time_and_reject_bad_run_ids() -> None:
    a = state.asset_name(datetime(2026, 12, 9, 6, 17, 3, tzinfo=UTC), "abc123")
    assert a == "state-20261209T061703Z-abc123.db.gz"
    assert state.stamp_of(a) == datetime(2026, 12, 9, 6, 17, 3, tzinfo=UTC)
    with pytest.raises(ValueError):
        state.asset_name(datetime(2026, 12, 9, tzinfo=UTC), "../x")


def test_newest_needs_a_checksum_and_ignores_foreign_names() -> None:
    names = [
        *_pair("20261207T061700Z"),
        *_pair("20261208T061700Z", "zz"),
        "state-20261209T061700Z-r.db.gz",  # upload interrupted: no .sha256 yet
        "site.tar.gz",
        "state-latest.db.gz",
    ]
    assert state.newest(names) == "state-20261208T061700Z-zz.db.gz"
    assert state.newest([]) is None
    assert state.newest(["state-20261209T061700Z-r.db.gz"]) is None


def test_prune_keeps_newest_pairs_and_the_protected_snapshot() -> None:
    days = [f"202612{d:02d}T061700Z" for d in range(1, 9)]
    names = [n for d in days for n in _pair(d)]
    names.append("state-20261130T000000Z-r.db.gz.sha256")  # orphan checksum, older
    names.append("README.txt")
    protect = f"state-{days[0]}-r.db.gz"

    doomed = state.prune(names, keep=5, protect=protect)

    expected = [n for d in days[1:3] for n in _pair(d)]
    expected.append("state-20261130T000000Z-r.db.gz.sha256")
    assert sorted(doomed) == sorted(expected)
    assert protect not in doomed and protect + ".sha256" not in doomed
    assert "README.txt" not in doomed


def test_prune_leaves_newer_incomplete_uploads_alone() -> None:
    names = [*_pair("20261201T000000Z"), "state-20261209T000000Z-r.db.gz"]
    assert state.prune(names, keep=1) == []
    with pytest.raises(ValueError):
        state.prune(names, keep=0)


def test_cli_pick_reads_names_from_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    names = [n for d in ("20261201T000000Z", "20261202T000000Z") for n in _pair(d)]
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(names) + "\n"))
    assert cli.main(["state", "pick", "--keep", "1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["newest"] == "state-20261202T000000Z-r.db.gz"
    assert out["delete"] == _pair("20261201T000000Z")


@pytest.mark.parametrize(
    ("start", "end", "ok"),
    [
        (date(2026, 9, 10), date(2026, 12, 1), True),  # first day of the 90-day window
        (date(2026, 9, 9), date(2026, 12, 1), False),  # older rows would be pruned (D62)
        (date(2026, 12, 1), date(2026, 12, 1), False),  # empty range
        (date(2026, 12, 1), date(2026, 12, 10), True),  # end is exclusive: today + 1
        (date(2026, 12, 1), date(2026, 12, 11), False),
    ],
)
def test_backfill_range_stays_in_window(start: date, end: date, ok: bool) -> None:
    err = cli._backfill_range_error(start, end, window_days=90, today=date(2026, 12, 9))
    assert (err is None) is ok
