"""A local HTTP server that mimics the SODA endpoint closely enough to exercise the
real client end to end: SoQL where-filters used by the pipeline, ordering by
(:updated_at, :id), $limit, and injectable transient failures."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

_CREATED_GE = re.compile(r"created_date >= '([^']+)'")
_CREATED_LT = re.compile(r"created_date < '([^']+)'")
_UPD_GE = re.compile(r":updated_at >= '([^']+)'")
_KEYS_IN = re.compile(r"unique_key in \(([^)]*)\)")
_KEYSET = re.compile(r":updated_at > '([^']+)' OR \(:updated_at = '([^']+)' AND :id > '([^']+)'\)")


def _matches_created(row: dict[str, Any], where: str) -> bool:
    created = _norm_created(str(row.get("created_date", "")))
    if (m := _CREATED_GE.search(where)) and created < m.group(1)[:19]:
        return False
    return not ((m := _CREATED_LT.search(where)) and created >= m.group(1)[:19])


class MalformedQuery(ValueError):
    pass


def _norm_created(value: str) -> str:
    return value[:19]


class FakeSoda:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = list(rows)
        self.fail_queue: list[tuple[int, dict[str, str]]] = []
        self.requests: list[dict[str, str]] = []
        self.count_bias = 0  # added to count(*) answers, to simulate rows lost in transit
        self.count_error: int | None = None  # HTTP status to answer count(*) with
        # Answer this many keyset (page 2+) queries with [] although rows exist: a replica
        # that lags behind the one the previous page came from (2026-12-10, D67).
        self.stale_keyset_pages = 0

    def count(self, params: dict[str, str]) -> list[dict[str, Any]]:
        """`$select=count(*) AS n` -> [{"n": "<str>"}], like SODA (numbers as strings)."""
        where = params.get("$where", "")
        if ":updated_at" in where:  # the pager confirming an empty page (D67)
            return [{"n": str(len(self._filter(where)))}]
        rows = [r for r in self.rows if _matches_created(r, where)]
        return [{"n": str(len(rows) + self.count_bias)}]

    def day_counts(self, params: dict[str, str]) -> list[dict[str, Any]]:
        """`$select=date_trunc_ymd(created_date) AS d, count(*) AS n ... $group=d`."""
        where = params.get("$where", "")
        days: dict[str, int] = {}
        for r in self.rows:
            if _matches_created(r, where):
                d = _norm_created(str(r.get("created_date", "")))[:10]
                days[d] = days.get(d, 0) + 1
        return [{"d": f"{d}T00:00:00.000", "n": str(n)} for d, n in sorted(days.items())]

    def _filter(self, where: str) -> list[dict[str, Any]]:
        """Rows matching the created_date and :updated_at keyset parts, in page order."""
        rows = self.rows
        if m := _CREATED_GE.search(where):
            rows = [
                r for r in rows if _norm_created(str(r.get("created_date", ""))) >= m.group(1)[:19]
            ]
        if m := _CREATED_LT.search(where):
            rows = [
                r for r in rows if _norm_created(str(r.get("created_date", ""))) < m.group(1)[:19]
            ]
        if m := _KEYSET.search(where):
            ts, _, last_id = m.groups()
            rows = [
                r
                for r in rows
                if r[":updated_at"] > ts or (r[":updated_at"] == ts and r[":id"] > last_id)
            ]
        elif m := _UPD_GE.search(where):
            rows = [r for r in rows if r[":updated_at"] >= m.group(1)]
        return sorted(rows, key=lambda r: (r[":updated_at"], r[":id"]))

    def query(self, params: dict[str, str]) -> list[dict[str, Any]]:
        if params.get("$group"):
            return self.day_counts(params)
        if m := _KEYS_IN.search(params.get("$where", "")):
            wanted = {k.strip().strip("'") for k in m.group(1).split(",")}
            return [{"unique_key": r["unique_key"]} for r in self.rows if r["unique_key"] in wanted]
        fields = [f.strip() for f in params.get("$select", "").split(",") if f.strip()]
        if "*" in fields or ":*" in fields:
            # Mirrors real SODA: "Star selection" after named fields is a malformed query.
            raise MalformedQuery("Star selection")
        where = params.get("$where", "")
        if self.stale_keyset_pages and _KEYSET.search(where):
            self.stale_keyset_pages -= 1
            return []
        rows = self._filter(where)[: int(params.get("$limit", "1000"))]
        if fields:
            rows = [{k: v for k, v in r.items() if k in fields} for r in rows]
        return rows


@contextmanager
def serve(fake: FakeSoda) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            params = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            fake.requests.append(params)
            if fake.fail_queue:
                status, headers = fake.fail_queue.pop(0)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(b'{"error": "injected"}')
                return
            is_count = params.get("$select", "").lower().startswith("count(*)")
            if is_count and fake.count_error is not None:
                self.send_response(fake.count_error)
                self.end_headers()
                self.wfile.write(b'{"error": "count failed"}')
                return
            try:
                result = fake.count(params) if is_count else fake.query(params)
                body = json.dumps(result).encode()
            except MalformedQuery as exc:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(
                    json.dumps({"code": "query.compiler.malformed", "message": str(exc)}).encode()
                )
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
