"""Durable pipeline state as GitHub release assets (D10, D39-D47).

The SQLite warehouse is the whole state: watermark, batches, DQ results and the last
site this pipeline produced (`published_site`). A run restores the newest verified
snapshot, works on it, and uploads a new uniquely named snapshot. This module holds the
pure logic (naming, choice, pruning, pack/restore with verification); the workflow only
moves bytes with `gh`.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sla_watch import warehouse

ASSET_RE = re.compile(r"^state-(\d{8}T\d{6}Z)-([0-9a-z_-]{1,64})\.db\.gz$")
SHA_SUFFIX = ".sha256"
MAX_GZ_BYTES = 1_500_000_000  # release assets must stay under 2 GiB (C4-4)
DEFAULT_KEEP = 5


class StateError(Exception):
    """A snapshot is missing, tampered with, corrupt or unusable."""


@dataclass(frozen=True)
class PackResult:
    gz_path: Path
    sha_path: Path
    raw_bytes: int
    gz_bytes: int
    checksum: str


def asset_name(now_utc: datetime, run_id: str) -> str:
    stamp = now_utc.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    name = f"state-{stamp}-{run_id}.db.gz"
    if not ASSET_RE.match(name):
        raise ValueError(f"bad run id for asset name: {run_id!r}")
    return name


def _pairs(names: list[str]) -> list[str]:
    """Snapshot names that have their .sha256 companion, oldest first."""
    present = set(names)
    snaps = [n for n in names if ASSET_RE.match(n) and n + SHA_SUFFIX in present]
    return sorted(set(snaps), key=lambda n: (ASSET_RE.match(n).group(1), n))  # type: ignore[union-attr]


def newest(names: list[str]) -> str | None:
    pairs = _pairs(names)
    return pairs[-1] if pairs else None


def stamp_of(name: str) -> datetime:
    m = ASSET_RE.match(name)
    if not m:
        raise ValueError(name)
    return datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def prune(names: list[str], keep: int = DEFAULT_KEEP, protect: str | None = None) -> list[str]:
    """Asset names to delete so that only the newest `keep` complete pairs remain.

    Never returns `protect` (the snapshot this run started from) or its checksum file,
    and never touches names that are not state snapshots. Orphan .sha256 files and
    snapshots without a checksum that are older than the kept pairs are removed too."""
    if keep < 1:
        raise ValueError("keep must be >= 1")
    pairs = _pairs(names)
    kept = set(pairs[-keep:])
    oldest_kept = stamp_of(pairs[-keep]) if len(pairs) >= keep else None
    doomed: list[str] = []
    for n in sorted(set(names)):
        base = n[: -len(SHA_SUFFIX)] if n.endswith(SHA_SUFFIX) else n
        if not ASSET_RE.match(base) or base in kept or base == protect:
            continue
        if base in pairs or (oldest_kept is not None and stamp_of(base) < oldest_kept):
            doomed.append(n)
    return doomed


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_db(path: Path, require_watermark: bool) -> str:
    """Integrity-check a DB file; return its content checksum."""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                raise StateError(f"integrity_check failed: {ok}")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
            if not {"raw_requests", "pipeline_state", "batches"} <= tables:
                raise StateError("snapshot lacks the warehouse tables")
            if require_watermark and warehouse.get_watermark(conn) is None:
                raise StateError("snapshot has no incremental watermark")
            return warehouse.content_checksum(conn)
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise StateError(f"not a usable SQLite database: {exc}") from exc


def pack(db_path: Path, out_dir: Path, name: str) -> PackResult:
    """Snapshot the warehouse into `<name>` (+ `.sha256`) after verifying it.

    Refuses a DB without a watermark (R4-2): such a snapshot would make every later
    run fail at restore. The written file is read back and its checksum compared."""
    if not ASSET_RE.match(name):
        raise ValueError(name)
    out_dir.mkdir(parents=True, exist_ok=True)
    expected = _verify_db(db_path, require_watermark=True)
    raw = out_dir / (name.removesuffix(".gz") + ".tmp")
    raw.unlink(missing_ok=True)
    src = sqlite3.connect(str(db_path))
    try:
        src.execute("VACUUM INTO ?", (str(raw),))  # consistent, compacted, no WAL
    finally:
        src.close()
    gz_path = out_dir / name
    try:
        with raw.open("rb") as fin, gzip.open(gz_path, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
        raw_bytes = raw.stat().st_size
    finally:
        raw.unlink(missing_ok=True)
    gz_bytes = gz_path.stat().st_size
    if gz_bytes > MAX_GZ_BYTES:
        gz_path.unlink()
        raise StateError(f"snapshot is {gz_bytes} bytes, over the {MAX_GZ_BYTES} limit")
    sha_path = out_dir / (name + SHA_SUFFIX)
    sha_path.write_text(f"{_sha256(gz_path)}  {name}\n", encoding="ascii")
    # Read back what we are about to upload (R4-10).
    check_dir = out_dir / (name + ".verify")
    try:
        got = restore(gz_path, sha_path, check_dir / "db", require_watermark=True)
    finally:
        shutil.rmtree(check_dir, ignore_errors=True)
    if got != expected:
        raise StateError("snapshot checksum differs from the source database")
    return PackResult(gz_path, sha_path, raw_bytes, gz_bytes, expected)


def restore(gz_path: Path, sha_path: Path, dest: Path, require_watermark: bool = True) -> str:
    """Verify and unpack a snapshot to `dest`; return its content checksum.

    On any failure `dest` is left untouched."""
    try:
        recorded = sha_path.read_text(encoding="ascii").split()[0]
    except (OSError, IndexError, UnicodeDecodeError) as exc:
        raise StateError(f"cannot read checksum file {sha_path}: {exc}") from exc
    actual = _sha256(gz_path)
    if actual != recorded:
        raise StateError(f"sha256 mismatch for {gz_path.name}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".restore-tmp")
    try:
        with gzip.open(gz_path, "rb") as fin, tmp.open("wb") as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
    except (OSError, EOFError) as exc:
        tmp.unlink(missing_ok=True)
        raise StateError(f"cannot decompress {gz_path.name}: {exc}") from exc
    try:
        checksum = _verify_db(tmp, require_watermark)
    except StateError:
        tmp.unlink(missing_ok=True)
        raise
    for suffix in ("-wal", "-shm"):  # stale sidecars would be applied to the new file
        Path(str(dest) + suffix).unlink(missing_ok=True)
    os.replace(tmp, dest)
    return checksum


# ------------------------------------------------------------- published site


def save_site(conn: sqlite3.Connection, site: Path) -> int:
    """Replace the stored copy of the site this run produced (C4-2). Returns file count."""
    files = sorted(p for p in site.iterdir() if p.is_file())
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM published_site")
        conn.executemany(
            "INSERT INTO published_site(name, content) VALUES (?, ?)",
            [(p.name, p.read_bytes()) for p in files],
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return len(files)


def export_site(conn: sqlite3.Connection, out: Path) -> int:
    """Write the stored site into `out`; returns file count (0 = none stored)."""
    rows = conn.execute("SELECT name, content FROM published_site ORDER BY name").fetchall()
    if not rows:
        return 0
    out.mkdir(parents=True, exist_ok=True)
    for name, content in rows:
        if "/" in name or name.startswith("."):
            raise StateError(f"unsafe stored file name {name!r}")
        (out / name).write_bytes(content)
    return len(rows)
