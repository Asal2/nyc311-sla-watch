"""Static report: index.html + CSVs + status.json + report.json (write-audit-publish).

`build()` publishes fresh files only when the DQ gate is open for the latest incremental
run. Otherwise it re-renders the previously published site (`report.json` is the render
input) with a staleness banner, keeping the previous CSVs byte for byte (D31-D36).
"""

from __future__ import annotations

import csv
import html
import io
import json
import re
import shutil
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sla_watch import dq, transform

NY = ZoneInfo("America/New_York")
SCHEMA_VERSION = 1
CSV_FILES = ("degradation.csv", "closure_weekly.csv")
EXIT_PUBLISHED = 0
EXIT_NO_PREVIOUS = 2
EXIT_STALE = 3
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


class PreviousSiteError(RuntimeError):
    """`--previous` is missing or not a site this tool produced."""


@dataclass(frozen=True)
class Gate:
    open: bool
    run_id: str | None
    batch_finished_at: str | None
    blocked_by: list[str] = field(default_factory=list)
    reason: str = ""


# ------------------------------------------------------------------ gate


def gate(conn: sqlite3.Connection) -> Gate:
    """Open only if every check ran for the latest run, after the marts were built,
    and none of them is fail/error (D31)."""
    batch, state = dq._preconditions(conn)
    if batch is None:
        return Gate(False, None, None, ["run_state"], "no incremental batch loaded yet")
    run_id, finished = str(batch["run_id"]), batch["finished_at"]
    if state.status != "pass":
        return Gate(False, run_id, finished, ["run_state"], str(state.details.get("error", "")))
    rows = {
        str(r["check_id"]): r
        for r in conn.execute(
            "SELECT check_id, status, checked_at FROM dq_results WHERE run_id = ?", (run_id,)
        )
    }
    required = ["run_state", *dq._CHECK_LEVELS]
    missing = [c for c in required if c not in rows]
    if missing:
        return Gate(False, run_id, finished, missing, "checks not run for the latest load")
    blocked = sorted(c for c, r in rows.items() if r["status"] in dq.BLOCKING)
    if blocked:
        return Gate(False, run_id, finished, blocked, "data-quality checks failed")
    built = state.details.get("transform_built_at")
    oldest_check = min(str(r["checked_at"]) for r in rows.values())
    if built is None or oldest_check < str(built):
        return Gate(False, run_id, finished, ["run_state"], "marts rebuilt after the last check")
    return Gate(True, run_id, finished)


# ------------------------------------------------------------------ helpers


def csv_cell(value: Any) -> str:
    """Text cells that a spreadsheet would run as a formula get a leading quote.
    Numbers are never touched, so a negative drop stays numeric (D33)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(round(value, 4))
    text = str(value)
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


def to_csv(header: list[str], rows: Iterable[Sequence[Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow([csv_cell(v) for v in row])
    return buf.getvalue()


def _parse_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def lag_hours(as_of: datetime, then: str | None) -> float | None:
    if not then:
        return None
    return round((as_of - _parse_utc(then)).total_seconds() / 3600, 1)


def week_label(monday: str) -> str:
    start = date.fromisoformat(monday)
    end = start + timedelta(days=6)
    if start.month == end.month:
        return f"{start:%b} {start.day}–{end.day}, {end.year}"
    if start.year == end.year:
        return f"{start:%b} {start.day} – {end:%b} {end.day}, {end.year}"
    return f"{start:%b} {start.day}, {start.year} – {end:%b} {end.day}, {end.year}"


def ny_label(utc_iso: str | None) -> str:
    if not utc_iso:
        return "never"
    return _parse_utc(utc_iso).astimezone(NY).strftime("%Y-%m-%d %H:%M %Z")


def board_anchor(board: str) -> str:
    return "cb-" + (re.sub(r"[^a-z0-9]+", "-", board.lower()).strip("-") or "unknown")


def _board_sort_key(board: str) -> tuple[str, str]:
    parts = board.split(" ", 1)
    borough = parts[1] if len(parts) == 2 and parts[0].isdigit() else "~"
    return borough, board


def _pct(v: Any) -> str:
    return "–" if v is None else f"{float(v):.1f}%"


# ------------------------------------------------------------------ payload


def _payload(conn: sqlite3.Connection, g: Gate, as_of: datetime) -> dict[str, Any]:
    deg = [
        dict(r)
        for r in conn.execute(
            "SELECT community_board, agency, complaint_type, latest_week, latest_requests, "
            "latest_pct, baseline_weeks, baseline_requests, baseline_pct, drop_pp "
            "FROM mart_degradation WHERE status = 'degraded' "
            "ORDER BY community_board, drop_pp DESC, agency, complaint_type"
        )
    ]
    counts = {
        str(s): int(n)
        for s, n in conn.execute(
            "SELECT status, COUNT(*) FROM mart_degradation GROUP BY status ORDER BY status"
        )
    }
    data_through = conn.execute("SELECT MAX(source_updated_at) FROM raw_requests").fetchone()[0]
    dq_status = {
        str(r[0]): str(r[1])
        for r in conn.execute(
            "SELECT check_id, status FROM dq_results WHERE run_id = ? ORDER BY check_id",
            (g.run_id,),
        )
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "last_updated": as_of.isoformat(timespec="seconds"),
        "published_run_id": g.run_id,
        "published_batch_finished_at": g.batch_finished_at,
        "data_through": data_through,
        "latest_week": transform.latest_mature_week(as_of).isoformat(),
        "thresholds": {
            "days": transform.DEGRADATION_DAYS,
            "baseline_weeks": transform.BASELINE_WEEKS,
            "min_drop_pp": transform.MIN_DROP_PP,
            "min_requests": transform.MIN_COHORT,
        },
        "counts": {
            "fct_requests": int(conn.execute("SELECT COUNT(*) FROM fct_requests").fetchone()[0]),
            "degradation": counts,
        },
        "dq": dq_status,
        "degraded": deg,
    }


def status_doc(
    payload: dict[str, Any] | None,
    as_of: datetime,
    *,
    stale: bool,
    stale_since: str | None,
    blocked: Gate | None,
) -> dict[str, Any]:
    p = payload or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": as_of.isoformat(timespec="seconds"),
        "stale": stale,
        "stale_since": stale_since,
        "blocked_run_id": blocked.run_id if blocked else None,
        "blocked_by": blocked.blocked_by if blocked else [],
        "last_updated": p.get("last_updated"),
        "published_run_id": p.get("published_run_id"),
        "published_batch_finished_at": p.get("published_batch_finished_at"),
        "data_through": p.get("data_through"),
        # Pipeline lag is measured to the batch behind the *published* data, so a stale
        # site shows a growing lag (criterion 6); source lag is reported separately.
        "pipeline_lag_hours": lag_hours(as_of, p.get("published_batch_finished_at")),
        "source_lag_hours": lag_hours(as_of, p.get("data_through")),
        "degraded_count": len(p.get("degraded", [])),
        "dq": p.get("dq", {}),
    }


# ------------------------------------------------------------------ HTML

_STYLE = """
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0 auto;
max-width:1000px;padding:16px;color:#1b1f24;background:#fff;line-height:1.45}
h1{font-size:1.6rem;margin:.2em 0}h2{font-size:1.2rem;margin-top:1.8em}
h3{font-size:1rem;margin:1.4em 0 .4em}
.meta{color:#57606a;font-size:.9rem}
.banner{background:#fff4ce;border:1px solid #d4a72c;padding:10px 14px;border-radius:6px}
.table-wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.9rem}
th,td{text-align:left;padding:4px 8px;border-bottom:1px solid #d0d7de;vertical-align:top}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.boards a{display:inline-block;margin:0 10px 4px 0}
@media (prefers-color-scheme:dark){body{background:#0d1117;color:#e6edf3}
.meta{color:#8d96a0}th,td{border-color:#30363d}a{color:#4493f8}
.banner{background:#3b2e00;border-color:#9e6a03}}
"""


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def render_html(payload: dict[str, Any] | None, status: dict[str, Any]) -> str:
    out: list[str] = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f'<meta http-equiv="Content-Security-Policy" content="{_e(CSP)}">',
        "<title>NYC 311 SLA Watch</title>",
        f"<style>{_STYLE}</style></head><body>",
        "<h1>NYC 311 SLA Watch</h1>",
    ]
    if status["stale"]:
        since = ny_label(status["stale_since"])
        out.append(
            '<p class="banner" role="alert"><strong>This report is out of date.</strong> '
            f"Data-quality checks have blocked new data since {_e(since)} "
            f"(failing: {_e(', '.join(status['blocked_by']))}). "
            "The figures below are from the last run that passed.</p>"
        )
    out.append(
        f'<p class="meta">Last updated {_e(ny_label(status["last_updated"]))} · '
        f"source data through {_e(ny_label(status['data_through']))} · "
        f"pipeline lag {_e(status['pipeline_lag_hours'])} h · "
        f"source lag {_e(status['source_lag_hours'])} h</p>"
    )
    if payload is None:
        out.append("<p>No report has been published yet.</p></body></html>")
        return "\n".join(out) + "\n"

    th = payload["thresholds"]
    week = week_label(payload["latest_week"])
    deg = payload["degraded"]
    counts = payload["counts"]["degradation"]
    out += [
        "<h2>Falling behind</h2>",
        f"<p>Requests created in the week of <strong>{_e(week)}</strong>: the share closed "
        f"within {th['days']} days, compared with the {th['baseline_weeks']} weeks before. "
        f"A row is listed when that share dropped by at least {_e(th['min_drop_pp'])} "
        f"percentage points and both periods have at least {th['min_requests']} requests.</p>",
        f'<p class="meta">{len(deg)} degraded · {counts.get("ok", 0)} on pace · '
        f"{counts.get('insufficient_data', 0)} with too few requests to judge.</p>",
    ]
    boards = sorted({str(r["community_board"]) for r in deg}, key=_board_sort_key)
    if boards:
        out.append('<p class="boards">Jump to board: ')
        out += [f'<a href="#{_e(board_anchor(b))}">{_e(b)}</a>' for b in boards]
        out.append("</p>")
    else:
        out.append("<p>No complaint type is falling behind this week.</p>")
    for b in boards:
        out += [
            f'<h3 id="{_e(board_anchor(b))}">{_e(b)}</h3>',
            '<div class="table-wrap"><table><thead><tr><th>Agency</th><th>Complaint type</th>'
            f'<th class="n">Closed ≤{th["days"]}d, this week</th>'
            f'<th class="n">Closed ≤{th["days"]}d, before</th><th class="n">Drop (pts)</th>'
            '<th class="n">Requests this week</th><th class="n">Requests before</th>'
            "</tr></thead><tbody>",
        ]
        for r in (r for r in deg if r["community_board"] == b):
            out.append(
                f"<tr><td>{_e(r['agency'])}</td><td>{_e(r['complaint_type'])}</td>"
                f'<td class="n">{_e(_pct(r["latest_pct"]))}</td>'
                f'<td class="n">{_e(_pct(r["baseline_pct"]))}</td>'
                f'<td class="n">{_e(r["drop_pp"])}</td>'
                f'<td class="n">{_e(r["latest_requests"])}</td>'
                f'<td class="n">{_e(r["baseline_requests"])}</td></tr>'
            )
        out.append("</tbody></table></div>")
    dq_rows = "".join(
        f"<tr><td>{_e(k)}</td><td>{_e(v)}</td></tr>" for k, v in sorted(payload["dq"].items())
    )
    out += [
        "<h2>Download</h2>",
        '<ul><li><a href="degradation.csv">degradation.csv</a> — every board × agency × '
        "complaint type, including on-pace and too-small groups</li>"
        '<li><a href="closure_weekly.csv">closure_weekly.csv</a> — weekly cohorts: requests, '
        "open, excluded, closed within 3/7/14 days (fractions 0–1)</li>"
        '<li><a href="status.json">status.json</a> — freshness for monitoring</li></ul>',
        "<h2>Method</h2>",
        "<p>Source: NYC Open Data, 311 Service Requests (erm2-nwe9). Requests are grouped by "
        "the week they were created (New York time). A week's share is shown only once every "
        "request in it is old enough, so slow cases are not missed. Requests with unusable "
        "close dates (before creation, in the future, 1900 placeholders, closed within a "
        "minute) are left out of the shares and counted separately in the CSV.</p>",
        f"<details><summary>Data-quality checks for run {_e(payload['published_run_id'])}"
        f"</summary><table><tbody>{dq_rows}</tbody></table></details>",
        "</body></html>",
    ]
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------ build


def _write(out: Path, name: str, text: str) -> None:
    (out / name).write_text(text, encoding="utf-8")


def _json(doc: dict[str, Any]) -> str:
    return json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def load_previous(previous: Path) -> tuple[dict[str, Any], str | None]:
    """Return (payload, stale_since) of a previously published site; raise if unusable."""
    try:
        payload = json.loads((previous / "report.json").read_text(encoding="utf-8"))
        status = json.loads((previous / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PreviousSiteError(f"cannot read previous site at {previous}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        raise PreviousSiteError("previous report.json has an unknown schema_version")
    missing = [n for n in CSV_FILES if not (previous / n).is_file()]
    if missing:
        raise PreviousSiteError(f"previous site lacks {missing}")
    since = status.get("stale_since") if isinstance(status, dict) else None
    return payload, since if isinstance(since, str) else None


def build(
    conn: sqlite3.Connection,
    out: Path,
    as_of: datetime,
    previous: Path | None = None,
    bootstrap: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Write the site into `out`. Returns (exit code, status doc)."""
    as_of = as_of.astimezone(UTC)
    if previous is not None:
        o, p = out.resolve(), previous.resolve()
        if o == p or o.is_relative_to(p) or p.is_relative_to(o):
            raise ValueError("--out and --previous must be separate directories")
    out.mkdir(parents=True, exist_ok=True)
    g = gate(conn)

    if g.open:
        payload = _payload(conn, g, as_of)
        _write(
            out,
            "degradation.csv",
            to_csv(
                [
                    "community_board",
                    "agency",
                    "complaint_type",
                    "latest_week",
                    "latest_requests",
                    "latest_pct",
                    "baseline_weeks",
                    "baseline_requests",
                    "baseline_pct",
                    "drop_pp",
                    "status",
                ],
                conn.execute("SELECT * FROM mart_degradation ORDER BY 1, 2, 3").fetchall(),
            ),
        )
        cols = [r[1] for r in conn.execute("PRAGMA table_info(mart_closure_weekly)")]
        _write(
            out,
            "closure_weekly.csv",
            to_csv(cols, conn.execute("SELECT * FROM mart_closure_weekly ORDER BY 1,2,3,4,5")),
        )
        status = status_doc(payload, as_of, stale=False, stale_since=None, blocked=None)
        code = EXIT_PUBLISHED
    else:
        if previous is not None and (previous / "report.json").exists():
            prev_payload, since = load_previous(previous)
            payload_opt: dict[str, Any] | None = prev_payload
            for name in CSV_FILES:
                shutil.copyfile(previous / name, out / name)
        elif bootstrap:
            payload_opt, since = None, None
        else:
            raise PreviousSiteError(
                "gate closed and no previous site given; refusing to publish a placeholder "
                "over the live report (pass --bootstrap for the very first deploy)"
            )
        status = status_doc(
            payload_opt,
            as_of,
            stale=True,
            stale_since=since or as_of.isoformat(timespec="seconds"),
            blocked=g,
        )
        code = EXIT_STALE
        if payload_opt is not None:
            _write(out, "report.json", _json(payload_opt))
        _write(out, "index.html", render_html(payload_opt, status))
        _write(out, "status.json", _json(status))
        return code, status

    _write(out, "report.json", _json(payload))
    _write(out, "index.html", render_html(payload, status))
    _write(out, "status.json", _json(status))
    return code, status
