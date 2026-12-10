from __future__ import annotations

import random
from typing import Any

import pytest
import requests

from sla_watch.soda import RetryPolicy, SodaClient, SodaError, _retry_after_seconds


class FakeResp:
    def __init__(self, status: int, body: Any = None, headers: dict[str, str] | None = None):
        self.status_code = status
        self._body = body if body is not None else []
        self.headers = headers or {}
        self.text = str(body)

    def json(self) -> Any:
        return self._body


class ScriptedSession:
    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResp:
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make(script: list[Any], **kw: Any) -> tuple[SodaClient, list[float], ScriptedSession]:
    sleeps: list[float] = []
    session = ScriptedSession(script)
    client = SodaClient(
        session=session,  # type: ignore[arg-type]
        sleep=sleeps.append,
        rng=random.Random(0),
        retry=RetryPolicy(max_attempts=4, base_delay_s=1, max_delay_s=30),
        **kw,
    )
    return client, sleeps, session


def test_retries_429_and_honours_retry_after() -> None:
    client, sleeps, _ = make(
        [FakeResp(429, headers={"Retry-After": "7"}), FakeResp(200, [{"a": 1}])]
    )
    assert client._get({}) == [{"a": 1}]
    assert sleeps == [7.0]


def test_retry_after_is_capped() -> None:
    client, sleeps, _ = make([FakeResp(503, headers={"Retry-After": "9999"}), FakeResp(200, [])])
    client._get({})
    assert sleeps == [30]


def test_retries_5xx_and_timeouts_with_backoff_then_succeeds() -> None:
    client, sleeps, session = make(
        [
            FakeResp(500),
            requests.Timeout("slow"),
            requests.ConnectionError("reset"),
            FakeResp(200, []),
        ]
    )
    assert client._get({}) == []
    assert len(sleeps) == 3
    assert all(0 <= s <= 30 for s in sleeps)
    assert len(session.calls) == 4


def test_non_retryable_4xx_fails_fast() -> None:
    client, sleeps, session = make([FakeResp(400, {"message": "bad soql"})])
    with pytest.raises(SodaError, match="HTTP 400"):
        client._get({})
    assert sleeps == []
    assert len(session.calls) == 1


def test_exhausted_retries_raise() -> None:
    client, sleeps, _ = make([FakeResp(503)] * 4)
    with pytest.raises(SodaError, match="retries exhausted after 4"):
        client._get({})
    assert len(sleeps) == 3  # no sleep after the final attempt


def test_timeouts_are_passed_and_token_sent_as_header() -> None:
    client, _, session = make([FakeResp(200, [])], app_token="secret")
    client._get({})
    call = session.calls[0]
    assert call["timeout"] == (10.0, 60.0)
    assert call["headers"]["X-App-Token"] == "secret"


def test_non_list_payload_rejected() -> None:
    client, _, _ = make([FakeResp(200, {"error": True})])
    with pytest.raises(SodaError, match="unexpected payload"):
        client._get({})


def test_backoff_is_bounded_and_grows() -> None:
    policy = RetryPolicy(base_delay_s=1, max_delay_s=8)
    rng = random.Random(1)
    caps = [min(8, 2 ** (a - 1)) for a in range(1, 7)]
    for attempt, cap in enumerate(caps, start=1):
        assert 0 <= policy.backoff(attempt, rng) <= cap


@pytest.mark.parametrize(("value", "expected"), [("5", 5.0), ("", None), (None, None), ("x", None)])
def test_retry_after_parsing(value: str | None, expected: float | None) -> None:
    assert _retry_after_seconds(value) == expected


def test_keyset_pagination_params() -> None:
    page1 = [{":updated_at": "2026-11-01T00:00:00.000Z", ":id": f"row-{i}"} for i in range(2)]
    page2 = [{":updated_at": "2026-11-01T00:00:01.000Z", ":id": "row-9"}]
    client, _, session = make(
        [FakeResp(200, page1), FakeResp(200, page2), FakeResp(200, [{"n": "0"}])], page_size=2
    )
    pages = list(
        client.iter_pages("created_date >= '2026-08-01T00:00:00'", "2026-10-31T00:00:00.000Z")
    )
    assert [len(p) for p in pages] == [2, 1]
    first, second, end = (c["params"] for c in session.calls)
    assert end["$select"] == "count(*) AS n"  # slice end confirmed (D67)
    assert ":id > 'row-9'" in end["$where"]
    assert first["$where"].endswith(":updated_at >= '2026-10-31T00:00:00.000Z'")
    assert first["$order"] == ":updated_at, :id"
    assert "$offset" not in first
    assert (
        ":updated_at > '2026-11-01T00:00:00.000Z' OR "
        "(:updated_at = '2026-11-01T00:00:00.000Z' AND :id > 'row-1')"
    ) in second["$where"]


def _rows(ts: str, ids: list[str]) -> list[dict[str, str]]:
    return [{":updated_at": ts, ":id": i} for i in ids]


TS = "2026-12-10T02:31:06.516Z"
ZERO = [{"n": "0"}]


def test_slice_end_is_confirmed_by_one_count_past_the_last_key() -> None:
    client, sleeps, session = make(
        [FakeResp(200, _rows(TS, ["a", "b"])), FakeResp(200, []), FakeResp(200, ZERO)],
        page_size=2,
    )
    assert [len(p) for p in client.iter_pages("x = 1", TS)] == [2]
    assert sleeps == []
    count = session.calls[2]["params"]
    assert count["$select"] == "count(*) AS n"
    assert count["$where"] == session.calls[1]["params"]["$where"]
    assert f"(:updated_at = '{TS}' AND :id > 'b')" in count["$where"]


def test_short_page_end_is_confirmed_too() -> None:
    client, _, session = make([FakeResp(200, _rows(TS, ["a"])), FakeResp(200, ZERO)], page_size=2)
    assert [len(p) for p in client.iter_pages("", TS)] == [1]
    assert ":id > 'a'" in session.calls[1]["params"]["$where"]


def test_confirm_end_off_makes_no_count() -> None:
    client, _, session = make([FakeResp(200, _rows(TS, ["a"]))], page_size=2, confirm_end=False)
    assert [len(p) for p in client.iter_pages("", TS)] == [1]
    assert len(session.calls) == 1


def test_lagging_replica_page_is_reread_after_a_wait() -> None:
    """2026-12-10: a full page, then [] although the source still holds rows."""
    client, sleeps, _ = make(
        [
            FakeResp(200, _rows(TS, ["a", "b"])),
            FakeResp(200, []),
            FakeResp(200, [{"n": "1"}]),
            FakeResp(200, _rows(TS, ["c"])),
            FakeResp(200, ZERO),
        ],
        page_size=2,
    )
    pages = list(client.iter_pages("", TS))
    assert [p[0][":id"] for p in pages] == ["a", "c"]
    assert sleeps == [SodaClient.GAP_DELAY_S]


def test_stale_short_page_is_caught() -> None:
    client, sleeps, _ = make(
        [
            FakeResp(200, _rows(TS, ["a"])),
            FakeResp(200, [{"n": "1"}]),
            FakeResp(200, _rows(TS, ["b"])),
            FakeResp(200, ZERO),
        ],
        page_size=5,
    )
    assert [p[0][":id"] for p in client.iter_pages("", TS)] == ["a", "b"]
    assert len(sleeps) == 1


def test_stale_count_cannot_be_detected() -> None:
    """Known limit (D67): if the count also hits the lagging replica, the slice ends
    short; the 2 h overlap and the completeness check remain the safety net."""
    client, _, _ = make(
        [FakeResp(200, _rows(TS, ["a", "b"])), FakeResp(200, []), FakeResp(200, ZERO)],
        page_size=2,
    )
    assert sum(len(p) for p in client.iter_pages("", TS)) == 2


def test_persistent_gap_raises_instead_of_ending_short() -> None:
    script: list[Any] = [FakeResp(200, _rows(TS, ["a", "b"]))]
    for _ in range(SodaClient.GAP_RETRIES + 1):
        script += [FakeResp(200, []), FakeResp(200, [{"n": "5"}])]
    client, sleeps, _ = make(script, page_size=2)
    with pytest.raises(SodaError, match="inconsistent read"):
        list(client.iter_pages("", TS))
    assert sleeps == [SodaClient.GAP_DELAY_S * a for a in range(1, SodaClient.GAP_RETRIES + 1)]


def test_gap_waits_share_one_budget_per_client() -> None:
    """13 slices must not each wait 6 min inside one 60-min step."""
    script: list[Any] = []
    for _ in range(2):
        script += [FakeResp(200, []), FakeResp(200, [{"n": "5"}])]
    client, sleeps, _ = make(script, page_size=2)
    client.gap_waited_s = SodaClient.GAP_BUDGET_S - SodaClient.GAP_DELAY_S
    with pytest.raises(SodaError, match="inconsistent read"):
        list(client.iter_pages("", TS))
    assert sleeps == [SodaClient.GAP_DELAY_S]


def test_failed_end_check_does_not_stop_the_read() -> None:
    client, _, _ = make([FakeResp(200, _rows(TS, ["a"])), FakeResp(400, {"e": 1})], page_size=2)
    assert sum(len(p) for p in client.iter_pages("", TS)) == 1
