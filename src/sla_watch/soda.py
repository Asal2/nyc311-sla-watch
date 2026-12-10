"""Socrata SODA client: keyset pagination on (:updated_at, :id) with bounded retries.

Offset pagination over a dataset that is being updated can skip or repeat rows, so
pages are fetched with a strict keyset predicate:
    (:updated_at > last_ts) OR (:updated_at = last_ts AND :id > last_id)
ordered by :updated_at, :id.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any

import requests

from sla_watch import log
from sla_watch.model import SOQL_SELECT

logger = log.get(__name__)

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}

Row = dict[str, Any]


class SodaError(RuntimeError):
    """Non-retryable error, or retries exhausted."""


@dataclass
class RetryPolicy:
    max_attempts: int = 6
    base_delay_s: float = 1.0
    max_delay_s: float = 60.0
    connect_timeout_s: float = 10.0
    read_timeout_s: float = 60.0

    def backoff(self, attempt: int, rng: random.Random) -> float:
        """Full-jitter exponential backoff (attempt is 1-based)."""
        cap = min(self.max_delay_s, self.base_delay_s * 2 ** (attempt - 1))
        return rng.uniform(0, cap)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, dt.timestamp() - time.time())


@dataclass
class SodaClient:
    base_url: str = "https://data.cityofnewyork.us"
    dataset: str = "erm2-nwe9"
    app_token: str | None = None
    page_size: int = 50_000
    select: str = SOQL_SELECT
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    session: requests.Session = field(default_factory=requests.Session)
    sleep: Callable[[float], None] = time.sleep
    rng: random.Random = field(default_factory=random.Random)
    confirm_end: bool = True  # D67; reconcile checks its own counts
    gap_waited_s: float = 0.0

    @property
    def url(self) -> str:
        return f"{self.base_url}/resource/{self.dataset}.json"

    def _get(self, params: dict[str, str]) -> list[Row]:
        headers = {"Accept": "application/json"}
        if self.app_token:
            headers["X-App-Token"] = self.app_token
        last_error = "unknown"
        for attempt in range(1, self.retry.max_attempts + 1):
            try:
                resp = self.session.get(
                    self.url,
                    params=params,
                    headers=headers,
                    timeout=(self.retry.connect_timeout_s, self.retry.read_timeout_s),
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                delay = self.retry.backoff(attempt, self.rng)
            else:
                if resp.status_code == 200:
                    data = resp.json()
                    if not isinstance(data, list):
                        raise SodaError(f"unexpected payload type {type(data).__name__}")
                    return data
                if resp.status_code not in RETRYABLE_STATUS:
                    raise SodaError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                last_error = f"HTTP {resp.status_code}"
                hinted = _retry_after_seconds(resp.headers.get("Retry-After"))
                delay = (
                    min(hinted, self.retry.max_delay_s)
                    if hinted is not None
                    else self.retry.backoff(attempt, self.rng)
                )
            if attempt == self.retry.max_attempts:
                break
            log.event(
                logger, "soda_retry", attempt=attempt, error=last_error, delay_s=round(delay, 2)
            )
            self.sleep(delay)
        raise SodaError(f"retries exhausted after {self.retry.max_attempts} attempts: {last_error}")

    def count(self, where: str) -> int:
        """Server-side `count(*)` of rows matching `where` (used by the completeness check)."""
        rows = self._get({"$select": "count(*) AS n", "$where": where})
        if len(rows) != 1 or "n" not in rows[0]:
            raise SodaError(f"unexpected count payload: {str(rows)[:200]}")
        return int(rows[0]["n"])

    def day_counts(self, where: str) -> dict[str, int]:
        """Rows per created_date day (`YYYY-MM-DD` -> n), one grouped request."""
        rows = self._get(
            {
                "$select": "date_trunc_ymd(created_date) AS d, count(*) AS n",
                "$where": where,
                "$group": "d",
                "$order": "d",
                "$limit": "5000",
            }
        )
        out: dict[str, int] = {}
        for r in rows:
            if "d" not in r or "n" not in r:
                raise SodaError(f"unexpected day-count row: {str(r)[:200]}")
            out[str(r["d"])[:10]] = int(r["n"])
        return out

    def keys_present(self, keys: list[str], chunk: int = 200) -> set[str]:
        """Which of `keys` exist at source (any created_date). Keys must be digits."""
        found: set[str] = set()
        for i in range(0, len(keys), chunk):
            part = keys[i : i + chunk]
            if not all(k.isdigit() for k in part):
                raise ValueError("unique_key values must be digits")
            rows = self._get(
                {
                    "$select": "unique_key",
                    "$where": "unique_key in (" + ", ".join(f"'{k}'" for k in part) + ")",
                    "$limit": str(len(part) + 10),
                }
            )
            found |= {str(r["unique_key"]) for r in rows if "unique_key" in r}
        return found

    GAP_RETRIES = 3
    GAP_DELAY_S = 60.0
    GAP_BUDGET_S = 360.0
    PROBE_KEYS = frozenset({"$select", "$where", "$order", "$group", "$limit"})
    PROBE_MAX_LIMIT = 50

    def probe(self, params: dict[str, str]) -> list[Row]:
        """One small read-only SoQL query for diagnosis (D66). Only select/where/order/
        group/limit are allowed and `$limit` is capped, so a probe can never page the
        dataset or send anything but a GET."""
        bad = sorted(set(params) - self.PROBE_KEYS)
        if bad:
            raise SodaError(f"probe: unsupported parameter(s) {bad}")
        limit = int(params.get("$limit", self.PROBE_MAX_LIMIT))
        if not 1 <= limit <= self.PROBE_MAX_LIMIT:
            raise SodaError(f"probe: $limit must be 1..{self.PROBE_MAX_LIMIT}")
        return self._get({**params, "$limit": str(limit)})

    def iter_pages(
        self,
        base_where: str,
        start_updated_at: str,
        start_id: str = "",
    ) -> Iterator[list[Row]]:
        """Yield pages of rows with :updated_at >= start (keyset-paginated).

        When a slice seems to end (an empty or short page) and `confirm_end` is set, one
        server `count(*)` of the rows past the last key read must be 0 (D67). While the
        source publishes, SODA can answer a page from a replica that lacks rows another
        replica already served; then wait and re-read from the same key. After
        GAP_RETRIES attempts, or GAP_BUDGET_S of waiting per client, raise so the batch
        fails and the watermark stays put. The count can hit a lagging replica too, so
        the completeness check stays the safety net."""
        last_ts, last_id = start_updated_at, start_id
        first = True
        gaps = 0
        while True:
            where = _keyset_where(base_where, last_ts, last_id, inclusive=first and not last_id)
            page = self._get(
                {
                    "$select": self.select,
                    "$where": where,
                    "$order": ":updated_at, :id",
                    "$limit": str(self.page_size),
                }
            )
            if page:
                yield page
                first = False
                last_ts, last_id = str(page[-1][":updated_at"]), str(page[-1][":id"])
                if len(page) >= self.page_size:
                    continue
                where = _keyset_where(base_where, last_ts, last_id, inclusive=False)
            if not self.confirm_end:
                return
            try:
                n = self.count(where)
            except SodaError as exc:  # the check is extra; it must not stop a load (D22)
                log.event(logger, "soda_end_check_failed", error=str(exc)[:200])
                return
            if n == 0:
                return
            gaps += 1
            delay = self.GAP_DELAY_S * gaps
            if gaps > self.GAP_RETRIES or self.gap_waited_s + delay > self.GAP_BUDGET_S:
                raise SodaError(
                    f"inconsistent read: the slice ended at {last_ts}/{last_id} but the "
                    f"source counts {n} rows after it (source publishing?)"
                )
            log.event(
                logger,
                "soda_page_gap",
                attempt=gaps,
                after_updated_at=last_ts,
                after_id=last_id,
                source_rows=n,
                delay_s=delay,
            )
            self.gap_waited_s += delay
            self.sleep(delay)


def _keyset_where(base_where: str, ts: str, row_id: str, *, inclusive: bool) -> str:
    """Rows from (inclusive) or strictly after the key (:updated_at, :id)."""
    if inclusive:
        key = f":updated_at >= '{ts}'"
    else:
        key = f"(:updated_at > '{ts}' OR (:updated_at = '{ts}' AND :id > '{row_id}'))"
    return f"({base_where}) AND {key}" if base_where else key
