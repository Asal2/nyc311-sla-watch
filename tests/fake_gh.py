#!/usr/bin/env python3
"""A tiny stand-in for `gh api` used by tests of `.github/scripts/issues.sh` (D69).

State is one JSON file (env FAKE_GH_STATE): {"labels": [...], "issues": [...],
"comments": [...], "calls": [...], "faults": [...]}. A fault is
{"method", "path", "status", "times", "applied"}: the next `times` matching calls fail with
`gh: ... (HTTP <status>)` on stderr and exit 1, like the real gh. With "applied": true
the request takes effect before the error is returned (a POST that landed but answered
500). Like real gh, an error also prints a JSON body on stdout. `path` matches the start
of the request path, without the query string.
Supports only the calls issues.sh makes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

BOT = "github-actions[bot]"


def _parse(argv: list[str]) -> tuple[str, str, dict[str, Any], str | None, bool]:
    assert argv[0] == "api", argv
    method, path, jq, silent = "GET", "", None, False
    fields: dict[str, Any] = {}
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "-X":
            method, i = argv[i + 1], i + 2
        elif a == "-f":
            key, _, value = argv[i + 1].partition("=")
            if key.endswith("[]"):
                fields.setdefault(key[:-2], []).append(value)
            else:
                fields[key] = value
            i += 2
        elif a == "--jq":
            jq, i = argv[i + 1], i + 2
        elif a == "--silent":
            silent, i = True, i + 1
        else:
            path, i = a, i + 1
    return method, path, fields, jq, silent


def _handle(state: dict[str, Any], method: str, path: str, fields: dict[str, Any]) -> Any:
    url = urlsplit(path)
    parts = url.path.split("/")  # repos/OWNER/REPO/...
    rest = parts[3:]
    if rest[0] == "labels" and method == "GET":
        if rest[1] not in state["labels"]:
            raise LookupError(404)
        return {"name": rest[1]}
    if rest == ["labels"] and method == "POST":
        state["labels"].append(fields["name"])
        return {"name": fields["name"]}
    if rest == ["issues"] and method == "GET":
        q = parse_qs(url.query)
        assert q["state"] == ["open"] and q["creator"] == [BOT], q
        per, page = int(q["per_page"][0]), int(q["page"][0])
        rows = [i for i in state["issues"] if i["state"] == "open" and i["user"] == BOT]
        return rows[(page - 1) * per : page * per]
    if rest == ["issues"] and method == "POST":
        num = 1 + max((i["number"] for i in state["issues"]), default=0)
        issue = {
            "number": num,
            "title": fields["title"],
            "body": fields["body"],
            "labels": fields.get("labels", []),
            "state": "open",
            "user": BOT,
        }
        state["issues"].append(issue)
        return issue
    if len(rest) == 3 and rest[0] == "issues" and rest[2] == "comments" and method == "POST":
        num = int(rest[1])
        if not any(i["number"] == num for i in state["issues"]):
            raise LookupError(404)
        state["comments"].append({"issue": num, "body": fields["body"]})
        return {"id": len(state["comments"])}
    raise AssertionError(f"unsupported call {method} {path}")


def main(argv: list[str]) -> int:
    state_path = Path(os.environ["FAKE_GH_STATE"])
    state = json.loads(state_path.read_text())
    method, path, fields, jq, silent = _parse(argv)
    state["calls"].append({"method": method, "path": path})
    bare = urlsplit(path).path
    fault = next(
        (
            f
            for f in state["faults"]
            if f["times"] > 0 and f["method"] == method and bare.startswith(f["path"])
        ),
        None,
    )
    result: Any = None
    status = 0
    try:
        if fault is None or fault.get("applied"):
            result = _handle(state, method, path, fields)
    except LookupError as e:
        status = int(e.args[0])
    if fault is not None:
        fault["times"] -= 1
        status = fault["status"]
    state_path.write_text(json.dumps(state))
    if status:
        # like real gh: the error body goes to stdout, the summary to stderr
        print(json.dumps({"message": "Server Error", "status": str(status)}))
        print(f"gh: Error (HTTP {status})", file=sys.stderr)
        return 1
    if silent:
        return 0
    text = json.dumps(result)
    if jq is not None:
        text = subprocess.run(
            ["jq", "-r", jq], input=text, capture_output=True, text=True, check=True
        ).stdout.rstrip("\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
