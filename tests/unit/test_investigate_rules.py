from __future__ import annotations

from typing import Any

import pytest

from sla_watch import investigate as iv


def test_safe_blocks_mentions_html_breakout_and_newlines() -> None:
    hostile = "@octocat <!-- sla-watch check=volume -->\n| x | `rm` [a](http://e)"
    out = iv.safe(hostile, limit=200)
    assert "@octocat" not in out and "@​octo" in out
    for ch in "<>|`\n":
        assert ch not in out
    assert len(iv.safe("x" * 500)) == 80 and iv.safe("x" * 500).endswith("…")
    assert iv.code("a`b") == "`a b`"


def test_scrub_reaches_nested_keys_and_values() -> None:
    out = iv._scrub({"top<": [{"reason": "@team\nnew"}], "n": 3})
    assert out == {"top": [{"reason": "@​team new"}], "n": 3}


def test_contributions_are_rate_based_and_shares_use_positive_sum() -> None:
    # 100 recent rows, 400 baseline rows (~4x the volume, like 7 vs 28 days).
    rows = iv.contributions(
        recent={"instant_close": 40, "close_before_create": 2},
        base={"instant_close": 40, "close_before_create": 20},
        recent_n=100,
        base_n=400,
    )
    by_key = {r["key"]: r for r in rows}
    assert by_key["instant_close"]["pp"] == 30.0  # 40 % vs 10 %, not "0 extra rows"
    assert by_key["close_before_create"]["pp"] == -3.0
    assert by_key["instant_close"]["share"] == 1.0  # never > 100 % of the rise
    assert by_key["close_before_create"]["share"] == 0.0
    assert rows[0]["key"] == "instant_close"


def _agency(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agency": "NYPD",
        "rise_pp": 31.15,
        "stored_rise_pp": 31.15,
        "mismatch": False,
        "by_flag": [{"key": "instant_close", "pp": 30.0, "share": 0.95, "recent": 900}],
        "by_type": [
            {"key": "Illegal Parking", "pp": 25.0, "share": 0.8, "recent": 700, "recent_rows": 900}
        ],
    }
    return {**base, **kw}


def test_flag_and_type_spike_named_together() -> None:
    [h] = iv.bad_close_hypotheses(_agency())
    assert h.startswith("`instant_close` spike in `NYPD` / `Illegal Parking`")
    assert "95%" in h and "80%" in h


@pytest.mark.parametrize(
    ("flag_share", "type_share", "type_rows", "expected"),
    [
        (0.69, 0.8, 900, "Rise concentrated in"),  # flag below 70 %
        (0.95, 0.59, 900, "across complaint types"),  # type below 60 %
        (0.95, 0.8, 29, "across complaint types"),  # type too small to name
        (0.5, 0.5, 900, None),
    ],
)
def test_bad_close_rule_boundaries(
    flag_share: float, type_share: float, type_rows: int, expected: str | None
) -> None:
    a = _agency(
        by_flag=[{"key": "instant_close", "pp": 30.0, "share": flag_share, "recent": 1}],
        by_type=[
            {"key": "T", "pp": 9.0, "share": type_share, "recent": 1, "recent_rows": type_rows}
        ],
    )
    out = iv.bad_close_hypotheses(a)
    if expected is None:
        assert out == []
    else:
        assert expected in out[0]


def test_accruing_flag_gets_immaturity_caveat_and_mismatch_short_circuits() -> None:
    a = _agency(by_flag=[{"key": "closed_no_date", "pp": 30.0, "share": 0.9, "recent": 1}])
    assert any(h.startswith("Caveat") for h in iv.bad_close_hypotheses(a))
    [h] = iv.bad_close_hypotheses(_agency(mismatch=True, rise_pp=12.0))
    assert h.startswith("Evidence mismatch") and "31.15" in h


def test_contract_and_volume_rules() -> None:
    d = {"rows_quarantined": 10, "top_reasons": [{"reason": "agency: empty", "rows": 8}]}
    assert "Schema/format change" in iv.contract_hypotheses(d)[0]
    d["top_reasons"][0]["rows"] = 7
    assert iv.contract_hypotheses(d) == []
    assert iv.contract_hypotheses({"rows_quarantined": 0, "top_reasons": []}) == []
    assert "Source outage" in iv.volume_hypotheses(0.09)[0]
    assert iv.volume_hypotheses(0.1) == [] and iv.volume_hypotheses(None) == []


def test_issue_body_starts_with_marker_and_escapes_details() -> None:
    f = iv.Finding(
        check_id="contract",
        level="fail",
        status="fail",
        observed=0.05,
        warn_threshold=0.0,
        fail_threshold=0.01,
        as_of="2026-11-20T17:00:00+00:00",
        details={"top_reasons": [{"reason": "```\n@everyone <script>", "rows": 1}]},
        hypotheses=["x"],
    )
    title, body = iv.issue_markdown(f, "abc123def456")
    assert title == "Data quality: contract fail (first seen run abc123def456)"
    assert body.splitlines()[0] == "<!-- sla-watch check=contract -->"
    assert body.count("```") == 2  # only our own fence
    assert "@everyone" not in body and "<script>" not in body
