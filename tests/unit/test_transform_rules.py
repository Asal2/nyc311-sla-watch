from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from sla_watch.transform import classify, normalise_community_board, to_utc, week_start

AS_OF = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def test_to_utc_edt_and_est() -> None:
    assert to_utc("2026-10-31T22:15:00") == datetime(2026, 11, 1, 2, 15, tzinfo=UTC)  # EDT
    assert to_utc("2026-11-02T05:30:00") == datetime(2026, 11, 2, 10, 30, tzinfo=UTC)  # EST


def test_ambiguous_fall_back_hour_defaults_to_first_occurrence() -> None:
    # 01:05 on 2026-11-01 happens twice; fold=0 is EDT (UTC-4).
    assert to_utc("2026-11-01T01:05:00") == datetime(2026, 11, 1, 5, 5, tzinfo=UTC)
    assert to_utc("2026-11-01T01:05:00", fold=1) == datetime(2026, 11, 1, 6, 5, tzinfo=UTC)


def test_ambiguous_close_uses_second_occurrence_when_first_is_before_create() -> None:
    # Created 01:50 EDT, closed "01:10" -> only consistent reading is 01:10 EST (+20 min).
    quality, created, closed = classify(
        "2026-11-01T01:50:00", "2026-11-01T01:10:00", "Closed", AS_OF
    )
    assert quality == "ok"
    assert closed is not None and (closed - created).total_seconds() == 20 * 60


@pytest.mark.parametrize(
    ("created", "closed", "status", "expected"),
    [
        ("2026-11-01T08:00:00", "1900-01-01T00:00:00", "Closed", "sentinel_date"),
        ("1900-01-01T00:00:00", None, "Open", "sentinel_date"),
        ("2026-11-01T08:00:00", "2026-12-25T00:00:00", "Closed", "future_close"),
        ("2026-11-03T08:00:00", "2026-11-02T08:00:00", "Closed", "close_before_create"),
        ("2026-11-01T09:20:00", "2026-11-01T09:20:30", "Closed", "instant_close"),
        ("2026-11-01T09:20:00", None, "Closed", "closed_no_date"),
        ("2026-11-01T09:20:00", None, "Open", "ok"),
        ("2026-11-01T09:20:00", "2026-11-01T09:21:00", "Closed", "ok"),
    ],
)
def test_close_quality(created: str, closed: str | None, status: str, expected: str) -> None:
    assert classify(created, closed, status, AS_OF)[0] == expected


def test_week_start_is_ny_local_monday() -> None:
    assert week_start("2026-11-01T23:59:00") == date(2026, 10, 26)  # Sunday -> prior Monday
    assert week_start("2026-11-02T00:00:00") == date(2026, 11, 2)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "Unspecified"),
        ("", "Unspecified"),
        ("0 Unspecified", "Unspecified"),
        ("0 UNSPECIFIED", "Unspecified"),
        ("01 BROOKLYN", "01 BROOKLYN"),
    ],
)
def test_community_board(raw: str | None, expected: str) -> None:
    assert normalise_community_board(raw) == expected


def test_naive_as_of_rejected() -> None:
    import sqlite3

    from sla_watch.transform import rebuild

    with pytest.raises(ValueError):
        rebuild(sqlite3.connect(":memory:"), datetime(2026, 11, 20))


def test_latest_mature_week_for_7_days() -> None:
    from sla_watch.transform import latest_mature_week

    # Fri Nov 20: week of Nov 2 ends Sun Nov 8, 12 days ago -> not mature; cutoff Nov 6.
    assert latest_mature_week(AS_OF) == date(2026, 11, 2)
    # Sun Nov 22 07:00 NY: cutoff Nov 8 (Sun) -> still week of Nov 2.
    assert latest_mature_week(datetime(2026, 11, 22, 12, 0, tzinfo=UTC)) == date(2026, 11, 2)
    # Mon Nov 23 NY: cutoff Nov 9 (Mon) -> week of Nov 9.
    assert latest_mature_week(datetime(2026, 11, 23, 12, 0, tzinfo=UTC)) == date(2026, 11, 9)
    # 02:00 UTC Mon Nov 23 is still Sunday evening in New York.
    assert latest_mature_week(datetime(2026, 11, 23, 2, 0, tzinfo=UTC)) == date(2026, 11, 2)


@pytest.mark.parametrize(
    ("latest_n", "latest_pct", "base_n", "drop", "expected"),
    [
        (40, 50.0, 40, 40.0, "degraded"),
        (40, 80.0, 40, 10.0, "degraded"),  # threshold is inclusive
        (40, 80.0, 40, 9.99, "ok"),
        (40, 95.0, 40, -5.0, "ok"),  # improvement
        (29, 10.0, 400, 80.0, "insufficient_data"),
        (400, 10.0, 29, 80.0, "insufficient_data"),
        (40, None, 40, None, "insufficient_data"),
    ],
)
def test_degradation_status(
    latest_n: int, latest_pct: float | None, base_n: int, drop: float | None, expected: str
) -> None:
    from sla_watch.transform import degradation_status

    assert degradation_status(latest_n, latest_pct, base_n, drop) == expected
