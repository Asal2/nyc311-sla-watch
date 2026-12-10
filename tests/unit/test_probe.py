from __future__ import annotations

import json
from typing import Any

import pytest

from sla_watch import cli
from sla_watch.soda import SodaClient, SodaError


class Resp:
    status_code = 200
    headers: dict[str, str] = {}
    text = ""

    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


class Session:
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def get(self, url: str, **kw: Any) -> Resp:
        self.calls.append(kw["params"])
        return Resp([{"n": "7"}])


def test_probe_passes_allowed_params_and_defaults_limit() -> None:
    s = Session()
    c = SodaClient(session=s)  # type: ignore[arg-type]
    assert c.probe({"$select": "count(*) AS n", "$where": "x > 1"}) == [{"n": "7"}]
    assert s.calls == [{"$select": "count(*) AS n", "$where": "x > 1", "$limit": "50"}]


@pytest.mark.parametrize(
    "params",
    [{"$offset": "10"}, {"$query": "SELECT *"}, {"$limit": "51"}, {"$limit": "0"}],
)
def test_probe_refuses_paging_or_raw_queries(params: dict[str, str]) -> None:
    s = Session()
    c = SodaClient(session=s)  # type: ignore[arg-type]
    with pytest.raises(SodaError):
        c.probe(params)
    assert s.calls == []


@pytest.mark.parametrize(
    "raw",
    ["not json", "{}", "[]", json.dumps([{"$limit": 5}]), json.dumps([{}] * 11)],
)
def test_probe_cli_rejects_bad_input_without_network(
    raw: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setenv("SLA_DB_PATH", str(tmp_path / "w.db"))

    def boom(cfg: Any) -> Any:
        raise AssertionError("no client for bad input")

    monkeypatch.setattr(cli, "_client", boom)
    assert cli.main(["probe", raw]) == 2
    assert not (tmp_path / "w.db").exists()


def test_probe_cli_logs_each_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SLA_DB_PATH", str(tmp_path / "w.db"))
    s = Session()
    monkeypatch.setattr(cli, "_client", lambda cfg: SodaClient(session=s))  # type: ignore[arg-type]
    q = [{"$select": "count(*) AS n"}, {"$where": "a = 'b'", "$limit": "3"}]
    assert cli.main(["probe", json.dumps(q)]) == 0
    assert len(s.calls) == 2 and s.calls[1]["$limit"] == "3"
    assert not (tmp_path / "w.db").exists()
