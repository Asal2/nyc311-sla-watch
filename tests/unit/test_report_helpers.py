from __future__ import annotations

from datetime import UTC, datetime

from sla_watch import report


def test_csv_escapes_formula_text_but_never_numbers() -> None:
    assert report.csv_cell("=HYPERLINK(1)") == "'=HYPERLINK(1)"
    assert report.csv_cell("@SUM") == "'@SUM"
    assert report.csv_cell("-cmd") == "'-cmd"
    assert report.csv_cell("\tx") == "'\tx"
    assert report.csv_cell("Water Leak") == "Water Leak"
    assert report.csv_cell(-12.5) == "-12.5"
    assert report.csv_cell(-3) == "-3"
    assert report.csv_cell(0.123456) == "0.1235"
    assert report.csv_cell(None) == ""


def test_to_csv_quotes_commas_and_keeps_header() -> None:
    text = report.to_csv(["a", "b"], [("x, y", -1.0), ("=1+1", None)])
    assert text == 'a,b\n"x, y",-1.0\n\'=1+1,\n'


def test_lag_hours_accepts_z_and_offsets() -> None:
    as_of = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    assert report.lag_hours(as_of, "2026-12-07T12:00:00.000Z") == 24.0
    assert report.lag_hours(as_of, "2026-12-08T06:00:00+00:00") == 6.0
    assert report.lag_hours(as_of, None) is None


def test_week_label_spans_months_and_years() -> None:
    assert report.week_label("2026-11-02") == "Nov 2–8, 2026"
    assert report.week_label("2026-11-30") == "Nov 30 – Dec 6, 2026"
    assert report.week_label("2026-12-28") == "Dec 28, 2026 – Jan 3, 2027"


def test_board_anchor_and_sort() -> None:
    assert report.board_anchor("05 BROOKLYN") == "cb-05-brooklyn"
    assert report.board_anchor("<>") == "cb-unknown"
    boards = ["Unspecified", "05 QUEENS", "12 BROOKLYN", "01 BROOKLYN"]
    assert sorted(boards, key=report._board_sort_key) == [
        "01 BROOKLYN",
        "12 BROOKLYN",
        "05 QUEENS",
        "Unspecified",
    ]


def test_stale_status_measures_lag_to_published_batch() -> None:
    payload = {
        "last_updated": "2026-12-05T06:30:00+00:00",
        "published_run_id": "r1",
        "published_batch_finished_at": "2026-12-05T06:20:00+00:00",
        "data_through": "2026-12-04T12:00:00.000Z",
        "degraded": [{}, {}],
        "dq": {"contract": "pass"},
    }
    gate = report.Gate(False, "r9", "2026-12-08T06:20:00+00:00", ["contract"], "x")
    as_of = datetime(2026, 12, 8, 6, 20, tzinfo=UTC)
    st = report.status_doc(
        payload, as_of, stale=True, stale_since="2026-12-06T06:30:00+00:00", blocked=gate
    )
    assert st["pipeline_lag_hours"] == 72.0  # grows while stale (criterion 6)
    assert st["source_lag_hours"] == 90.3
    assert (st["stale"], st["blocked_by"], st["blocked_run_id"]) == (True, ["contract"], "r9")
    assert st["degraded_count"] == 2
