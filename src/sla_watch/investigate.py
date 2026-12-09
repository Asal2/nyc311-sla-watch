"""Investigator: turn a warning/failing DQ check into an engineer-ready issue body.

Design: docs/plan-m4-investigator.md, decisions D51-D57. Reads SQLite read-only and
writes `investigation.json` (all evidence bundles) plus one `issue-<check_id>.md` per
check that is not passing. The issue file's first line is the title; the body starts
on line 2 with a marker comment that `.github/scripts/issues.sh` matches.

Everything from the source (agency, complaint type, quarantine reason, ...) is untrusted
text in a public repo, so it passes through `safe()` before it reaches Markdown (D55).
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sla_watch.dq import BAD_CLOSE_MIN_ROWS

INVESTIGATE = {"warn", "fail", "error"}
FLAG_SHARE = 0.70  # one close-quality flag explains >= 70 % of an agency's rise
TYPE_SHARE = 0.60  # one complaint type explains >= 60 % of it
REASON_SHARE = 0.80  # one quarantine reason covers >= 80 % of quarantined rows
OUTAGE_RATIO = 0.10  # volume below 10 % of the usual weekday
RISE_TOLERANCE_PP = 0.01
MAX_BODY = 60_000  # GitHub caps issue bodies at 65,536 characters
_UNSAFE = re.compile(r"[\x00-\x1f\x7f<>|`]")


def safe(value: object, limit: int = 80) -> str:
    """Neutralise untrusted text for Markdown: no breakout, mentions, HTML or newlines."""
    text = _UNSAFE.sub(" ", str(value)).replace("@", "@​").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def code(value: object) -> str:
    return f"`{safe(value)}`"


def _scrub(obj: Any, limit: int = 200) -> Any:
    """Apply `safe` to every string in a details dict (keys and values)."""
    if isinstance(obj, dict):
        return {safe(k, 60): _scrub(v, limit) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v, limit) for v in obj]
    if isinstance(obj, str):
        return safe(obj, limit)
    return obj


def marker(check_id: str) -> str:
    return f"<!-- sla-watch check={check_id} -->"


@dataclass
class Finding:
    check_id: str
    level: str
    status: str
    observed: float | None
    warn_threshold: float | None
    fail_threshold: float | None
    as_of: str
    details: dict[str, Any]
    drilldown: list[dict[str, Any]] = field(default_factory=list)
    hypotheses: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- pure rules (unit-tested)


def contributions(
    recent: dict[str, int], base: dict[str, int], recent_n: int, base_n: int
) -> list[dict[str, Any]]:
    """Rise in percentage points per key: 100 * (recent_x / recent_n - base_x / base_n).

    Shares divide by the sum of positive contributions, so a mixed-sign breakdown can't
    make one key look like more than all of the rise (D53).
    """
    rows: list[dict[str, Any]] = []
    for key in sorted(set(recent) | set(base)):
        pp = 100.0 * (recent.get(key, 0) / recent_n - base.get(key, 0) / base_n)
        rows.append({"key": key, "pp": round(pp, 2), "recent": recent.get(key, 0)})
    positive = sum(r["pp"] for r in rows if r["pp"] > 0)
    for r in rows:
        r["share"] = round(r["pp"] / positive, 3) if positive > 0 and r["pp"] > 0 else 0.0
    rows.sort(key=lambda r: (-r["pp"], r["key"]))
    return rows


def bad_close_hypotheses(agency_evidence: dict[str, Any]) -> list[str]:
    a = agency_evidence
    name = code(a["agency"])
    if a["mismatch"]:
        return [
            f"Evidence mismatch for {name}: recomputed rise {a['rise_pp']} pp vs stored "
            f"{a['stored_rise_pp']} pp. The data changed after `check`, or the drill-down "
            "and the check disagree; investigate the check before the data."
        ]
    flags, types = a["by_flag"], a["by_type"]
    top_flag = flags[0] if flags and flags[0]["share"] >= FLAG_SHARE else None
    top_type = next(
        (
            t
            for t in types[:1]
            if t["share"] >= TYPE_SHARE and t["recent_rows"] >= BAD_CLOSE_MIN_ROWS
        ),
        None,
    )
    out = []
    if top_flag and top_type:
        out.append(
            f"{code(top_flag['key'])} spike in {name} / {code(top_type['key'])}: the flag "
            f"explains {top_flag['share']:.0%} and the type {top_type['share']:.0%} of the "
            f"+{a['rise_pp']} pp rise. Likely a process change (e.g. bulk administrative "
            "closes) rather than a pipeline defect."
        )
    elif top_flag:
        out.append(
            f"{code(top_flag['key'])} spike in {name} across complaint types "
            f"({top_flag['share']:.0%} of the +{a['rise_pp']} pp rise)."
        )
    elif top_type:
        out.append(
            f"Rise concentrated in {name} / {code(top_type['key'])} "
            f"({top_type['share']:.0%} of +{a['rise_pp']} pp) with mixed close-quality flags."
        )
    if top_flag and top_flag["key"] != "instant_close":
        out.append(
            f"Caveat: {code(top_flag['key'])} can accrue over a request's life, so a 7-day "
            "window is compared with a mature 28-day baseline; re-check once the week matures."
        )
    return out


def contract_hypotheses(details: dict[str, Any]) -> list[str]:
    reasons = details.get("top_reasons") or []
    total = int(details.get("rows_quarantined") or 0)
    if reasons and total and reasons[0]["rows"] / total >= REASON_SHARE:
        share = reasons[0]["rows"] / total
        return [
            f"Schema/format change at the source: {share:.0%} of quarantined rows fail "
            f"with {code(reasons[0]['reason'])}. Compare sample keys with the source and "
            "update the contract or the parser."
        ]
    return []


def volume_hypotheses(observed: float | None) -> list[str]:
    if observed is not None and observed < OUTAGE_RATIO:
        return [
            f"Source outage or partial publish: the day has {observed:.0%} of its usual "
            "weekday volume. Check the dataset's update history before trusting new data."
        ]
    return []


# ---------------------------------------------------------------- drill-down (SQLite)


def bad_close_drilldown(conn: sqlite3.Connection, details: dict[str, Any]) -> list[dict[str, Any]]:
    """Per flagged agency: where the bad-close rise comes from (same windows as the check)."""
    (rs, end), (bs, _) = details["recent"], details["baseline"]
    params = {"rs": f"{rs}T00:00:00", "bs": f"{bs}T00:00:00", "end": f"{end}T00:00:00"}
    out = []
    for flagged in details.get("flagged_agencies", []):
        agency = flagged["agency"]
        rows = conn.execute(
            "SELECT r.created_date >= :rs AS recent, f.close_quality, f.complaint_type, "
            "  COUNT(*), SUM(f.close_quality = 'ok' AND f.closed_utc IS NULL) "
            "FROM fct_requests f JOIN raw_requests r USING (unique_key) "
            "WHERE f.agency = :agency AND r.created_date >= :bs AND r.created_date < :end "
            "GROUP BY 1, 2, 3",
            {**params, "agency": agency},
        ).fetchall()
        n = {0: 0, 1: 0}
        open_n = {0: 0, 1: 0}
        flag: dict[int, dict[str, int]] = {0: {}, 1: {}}
        ctype: dict[int, dict[str, int]] = {0: {}, 1: {}}
        pair: dict[int, dict[str, int]] = {0: {}, 1: {}}
        type_rows: dict[str, int] = {}
        for recent, quality, complaint, count, opened in rows:
            side = int(recent)
            n[side] += count
            open_n[side] += int(opened or 0)
            if side:
                type_rows[complaint] = type_rows.get(complaint, 0) + count
            if quality == "ok":
                continue
            flag[side][quality] = flag[side].get(quality, 0) + count
            ctype[side][complaint] = ctype[side].get(complaint, 0) + count
            key = f"{quality} / {complaint}"
            pair[side][key] = pair[side].get(key, 0) + count
        if not n[0] or not n[1]:
            continue
        rise = round(100.0 * (sum(flag[1].values()) / n[1] - sum(flag[0].values()) / n[0]), 2)
        by_type = contributions(ctype[1], ctype[0], n[1], n[0])[:5]
        for t in by_type:
            t["recent_rows"] = type_rows.get(t["key"], 0)
        evidence = {
            "agency": agency,
            "rise_pp": rise,
            "stored_rise_pp": flagged["rise_pp"],
            "mismatch": abs(rise - float(flagged["rise_pp"])) > RISE_TOLERANCE_PP,
            "recent_rows": n[1],
            "baseline_rows": n[0],
            "recent_open_pct": round(100.0 * open_n[1] / n[1], 2),
            "baseline_open_pct": round(100.0 * open_n[0] / n[0], 2),
            "by_flag": contributions(flag[1], flag[0], n[1], n[0])[:5],
            "by_type": by_type,
            "by_flag_and_type": contributions(pair[1], pair[0], n[1], n[0])[:5],
            "sample_unique_keys": flagged.get("sample_unique_keys", []),
        }
        evidence["hypotheses"] = bad_close_hypotheses(evidence)
        out.append(evidence)
    return out


# ---------------------------------------------------------------- run


def open_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError(db_path)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def latest_checked_run(conn: sqlite3.Connection) -> str | None:
    # Batch order, as in dq._preconditions; checked_at has one-second resolution (R6-1).
    row = conn.execute(
        "SELECT b.run_id FROM batches b WHERE b.kind = 'incremental' "
        "AND EXISTS (SELECT 1 FROM dq_results d WHERE d.run_id = b.run_id) "
        "ORDER BY b.started_at DESC, b.rowid DESC LIMIT 1"
    ).fetchone()
    return None if row is None else str(row[0])


def investigate(conn: sqlite3.Connection, run_id: str) -> list[Finding]:
    findings = []
    for row in conn.execute(
        "SELECT * FROM dq_results WHERE run_id = ? ORDER BY check_id", (run_id,)
    ):
        if row["status"] not in INVESTIGATE:
            continue
        f = Finding(
            check_id=row["check_id"],
            level=row["level"],
            status=row["status"],
            observed=row["observed"],
            warn_threshold=row["warn_threshold"],
            fail_threshold=row["fail_threshold"],
            as_of=row["as_of"],
            details=json.loads(row["details_json"]),
        )
        if f.status == "error":
            f.hypotheses.append(
                "The check could not run (pipeline defect, not a data problem): read the "
                "`error` in the evidence and the job log."
            )
        elif f.check_id == "bad_close_rate":
            f.drilldown = bad_close_drilldown(conn, f.details)
            f.hypotheses = [h for a in f.drilldown for h in a["hypotheses"]]
        elif f.check_id == "contract":
            f.hypotheses = contract_hypotheses(f.details)
        elif f.check_id == "volume":
            f.hypotheses = volume_hypotheses(f.observed)
        if not f.hypotheses:
            f.hypotheses.append("No rule matched; read the evidence below.")
        findings.append(f)
    return findings


# ---------------------------------------------------------------- output


def _num(v: object) -> str:
    return "" if v is None else f"{v:g}" if isinstance(v, float) else str(v)


def _contrib_table(title: str, rows: list[dict[str, Any]], with_rows: bool = False) -> list[str]:
    if not rows:
        return []
    head = "| key | contribution (pp) | share of rise | recent bad rows |"
    sep = "|---|---|---|---|"
    if with_rows:
        head, sep = head + " recent rows |", sep + "---|"
    lines = [f"**{title}**", "", head, sep]
    for r in rows:
        line = f"| {code(r['key'])} | {r['pp']:+g} | {r['share']:.0%} | {r['recent']} |"
        lines.append(line + (f" {r['recent_rows']} |" if with_rows else ""))
    return [*lines, ""]


def issue_markdown(f: Finding, run_id: str) -> tuple[str, str]:
    """Return (title, body). The body's first line is the marker issues.sh matches."""
    title = f"Data quality: {f.check_id} {f.status} (first seen run {run_id})"
    body = [
        marker(f.check_id),
        f"### `{f.check_id}` is **{f.status}** on run `{run_id}`",
        "",
        "| severity | status | observed | warn | fail | as of |",
        "|---|---|---|---|---|---|",
        f"| {f.level} | {f.status} | {_num(f.observed)} | {_num(f.warn_threshold)} | "
        f"{_num(f.fail_threshold)} | {f.as_of} |",
        "",
        "#### Hypotheses (rule-based)",
        "",
        *[f"- {h}" for h in f.hypotheses],
        "",
    ]
    for a in f.drilldown:
        body += [
            f"#### {code(a['agency'])}: +{a['rise_pp']} pp",
            "",
            f"Recent rows {a['recent_rows']} ({a['recent_open_pct']} % open), baseline rows "
            f"{a['baseline_rows']} ({a['baseline_open_pct']} % open). "
            f"Sample keys: {', '.join(code(k) for k in a['sample_unique_keys'])}",
            "",
            *_contrib_table("By close-quality flag", a["by_flag"]),
            *_contrib_table("By complaint type", a["by_type"], with_rows=True),
            *_contrib_table("By flag and type", a["by_flag_and_type"]),
        ]
    evidence = json.dumps(_scrub(f.details), indent=2, sort_keys=True)
    body += [
        "<details><summary>Stored evidence (dq_results.details_json)</summary>",
        "",
        "```json",
        evidence[: MAX_BODY // 2],
        "```",
        "",
        "</details>",
        "",
        "_Opened by the sla-watch investigator (docs/plan-m4-investigator.md). "
        "Close it once the cause is understood; a new run comments while it is open._",
    ]
    return title, "\n".join(body)[:MAX_BODY]


def write(out: Path, run_id: str | None, findings: list[Finding]) -> list[Path]:
    """Write investigation.json and one issue file per finding; return the issue files."""
    out.mkdir(parents=True, exist_ok=True)
    bundle = {
        "run_id": run_id,
        "findings": [_scrub(f.__dict__, limit=1000) for f in findings],
    }
    (out / "investigation.json").write_text(
        json.dumps(bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    files = []
    for f in findings:
        title, body = issue_markdown(f, str(run_id))
        path = out / f"issue-{f.check_id}.md"
        path.write_text(f"{title}\n{body}\n", encoding="utf-8")
        files.append(path)
    return files
