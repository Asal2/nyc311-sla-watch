"""Pure rules of delete reconciliation and retention (M5a)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sla_watch import reconcile


def test_only_days_with_more_local_rows_are_suspect() -> None:
    source = {"2026-11-01": 10, "2026-11-02": 5}
    local = {"2026-11-01": 10, "2026-11-02": 6, "2026-11-03": 1}
    # 11-03 is missing at source entirely; 11-01 matches; a source surplus is not ours to act on.
    assert reconcile.surplus_days(source, local) == ["2026-11-02", "2026-11-03"]
    assert reconcile.surplus_days({"2026-11-01": 12}, {"2026-11-01": 10}) == []


@pytest.mark.parametrize(
    ("now", "cutoff"),
    [
        # 2026-12-09 NY minus 120 days = 2026-08-11 (Tue) -> Monday 2026-08-10
        (datetime(2026, 12, 9, 18, 0, tzinfo=UTC), "2026-08-10T00:00:00"),
        # 03:00 UTC is still the previous day in New York
        (datetime(2026, 12, 10, 3, 0, tzinfo=UTC), "2026-08-10T00:00:00"),
        # a Monday cutoff stays on that Monday: 2026-12-14 - 120 = 2026-08-16 (Sun) -> 08-10
        (datetime(2026, 12, 14, 18, 0, tzinfo=UTC), "2026-08-10T00:00:00"),
        (datetime(2026, 12, 15, 18, 0, tzinfo=UTC), "2026-08-17T00:00:00"),
    ],
)
def test_retention_cutoff_is_a_monday_beyond_the_window(now: datetime, cutoff: str) -> None:
    got = reconcile.retention_cutoff(now, 90)
    assert got == cutoff
    assert datetime.fromisoformat(got).weekday() == 0


def test_keys_present_rejects_non_digit_keys() -> None:
    from sla_watch.soda import SodaClient

    with pytest.raises(ValueError, match="digits"):
        SodaClient(base_url="http://127.0.0.1:9").keys_present(["1) OR (1=1"])
