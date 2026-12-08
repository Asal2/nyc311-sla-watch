"""Real data flow across two scheduled runs with state carried as a snapshot.

Day 1 loads the fixture, publishes, stores the site and packs the warehouse. Day 2 starts
on a "fresh runner": it restores the snapshot to a new path, replays the same source
(0 new rows, same checksum), then receives a bad batch and re-renders the stored site as
stale. Tampered, truncated and watermark-less snapshots are refused without touching the
destination.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fake_soda import FakeSoda, serve
from test_dq_flow import AS_OF, _client, _run, bad_batch, history

from sla_watch import cli, pipeline, report, state, warehouse
from sla_watch.config import Config

pytestmark = pytest.mark.integration


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[FakeSoda, str, Config]]:
    fake = FakeSoda(history())
    cfg = Config(db_path=tmp_path / "day1" / "wh.db", landing_dir=tmp_path / "l", page_size=100)
    with serve(fake) as url:
        yield fake, url, cfg


def _day1(url: str, cfg: Config, tmp_path: Path) -> tuple[state.PackResult, str]:
    conn = warehouse.connect(cfg.db_path)
    _run(conn, url, cfg, "run1")
    code, _ = report.build(conn, tmp_path / "site1", AS_OF)
    assert code == report.EXIT_PUBLISHED
    assert state.save_site(conn, tmp_path / "site1") == 5
    checksum = warehouse.content_checksum(conn)
    conn.close()
    name = "state-20261120T170000Z-run1.db.gz"
    return state.pack(cfg.db_path, tmp_path / "assets", name), checksum


def test_snapshot_round_trip_then_replay_adds_nothing(
    env: tuple[FakeSoda, str, Config], tmp_path: Path
) -> None:
    fake, url, cfg = env
    packed, checksum = _day1(url, cfg, tmp_path)
    assert packed.checksum == checksum and packed.gz_bytes < packed.raw_bytes
    assert packed.sha_path.read_text().split()[1] == packed.gz_path.name

    dest = tmp_path / "day2" / "wh.db"
    assert state.restore(packed.gz_path, packed.sha_path, dest) == checksum
    conn = warehouse.connect(dest)
    before = {t: warehouse.count(conn, t) for t in ("raw_requests", "batches", "dq_results")}
    assert before["raw_requests"] == len(fake.rows)
    assert warehouse.get_watermark(conn) is not None

    cfg2 = Config(db_path=dest, landing_dir=tmp_path / "l2", page_size=100)
    res = pipeline.run_incremental(conn, _client(url, cfg2), cfg2, "run2", AS_OF)
    assert res.inserted == 0 and warehouse.count(conn) == before["raw_requests"]
    assert warehouse.content_checksum(conn) == checksum
    keys = conn.execute("SELECT COUNT(DISTINCT unique_key) FROM raw_requests").fetchone()[0]
    assert keys == warehouse.count(conn)


def test_stored_site_feeds_stale_report_on_the_next_runner(
    env: tuple[FakeSoda, str, Config], tmp_path: Path
) -> None:
    fake, url, cfg = env
    packed, _ = _day1(url, cfg, tmp_path)
    dest = tmp_path / "day2" / "wh.db"
    state.restore(packed.gz_path, packed.sha_path, dest)
    conn = warehouse.connect(dest)

    assert state.export_site(conn, tmp_path / "prev") == 5
    fake.rows.extend(bad_batch())
    cfg2 = Config(db_path=dest, landing_dir=tmp_path / "l2", page_size=100)
    _run(conn, url, cfg2, "run2")
    later = AS_OF + timedelta(days=1)
    code, st = report.build(conn, tmp_path / "site2", later, previous=tmp_path / "prev")

    assert code == report.EXIT_STALE and st["published_run_id"] == "run1"
    for name in report.CSV_FILES:
        assert (tmp_path / "site2" / name).read_bytes() == (tmp_path / "site1" / name).read_bytes()
    state.save_site(conn, tmp_path / "site2")
    status = json.loads(
        conn.execute("SELECT content FROM published_site WHERE name='status.json'").fetchone()[0]
    )
    assert status["stale"] is True and status["blocked_by"] == ["contract"]


def test_tampered_corrupt_and_empty_snapshots_are_refused(
    env: tuple[FakeSoda, str, Config], tmp_path: Path
) -> None:
    _, url, cfg = env
    packed, _ = _day1(url, cfg, tmp_path)
    dest = tmp_path / "keep" / "wh.db"
    dest.parent.mkdir()
    dest.write_bytes(b"previous contents")

    bad = tmp_path / "bad.db.gz"
    bad.write_bytes(packed.gz_path.read_bytes()[:-50])
    with pytest.raises(state.StateError, match="sha256"):
        state.restore(bad, packed.sha_path, dest)

    corrupt = tmp_path / "corrupt.db.gz"
    raw = bytearray(gzip.decompress(packed.gz_path.read_bytes()))
    raw[100:4096] = b"\x00" * (4096 - 100)  # wipe the schema page
    corrupt.write_bytes(gzip.compress(bytes(raw)))
    sha = tmp_path / "corrupt.sha256"
    sha.write_text(state._sha256(corrupt) + "  corrupt.db.gz\n")
    with pytest.raises(state.StateError):
        state.restore(corrupt, sha, dest)
    assert dest.read_bytes() == b"previous contents"
    assert not list(dest.parent.glob("*.restore-tmp"))

    empty = tmp_path / "empty" / "wh.db"
    warehouse.connect(empty).close()  # tables exist, no watermark (failed bootstrap)
    with pytest.raises(state.StateError, match="watermark"):
        state.pack(empty, tmp_path / "assets2", "state-20261121T000000Z-x.db.gz")
    assert not list((tmp_path / "assets2").glob("*.gz"))


def test_cli_pack_restore_and_export_site(
    env: tuple[FakeSoda, str, Config],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, url, cfg = env
    conn = warehouse.connect(cfg.db_path)
    _run(conn, url, cfg, "run1")
    conn.close()
    monkeypatch.setenv("SLA_DB_PATH", str(cfg.db_path))
    out = ["--out", str(tmp_path / "site"), "--as-of", AS_OF.isoformat(), "--save-site"]
    assert cli.main(["report", *out]) == 0
    assert cli.main(["state", "pack", "--out", str(tmp_path / "a")]) == 0
    name = capsys.readouterr().out.strip().splitlines()[-1]
    assert state.ASSET_RE.match(name)

    monkeypatch.setenv("SLA_DB_PATH", str(tmp_path / "new" / "wh.db"))
    gz = tmp_path / "a" / name
    sha = tmp_path / "a" / (name + ".sha256")
    assert cli.main(["state", "restore", "--gz", str(gz), "--sha", str(sha)]) == 0
    assert cli.main(["state", "export-site", "--out", str(tmp_path / "prev")]) == 0
    assert sorted(p.name for p in (tmp_path / "prev").iterdir()) == sorted(
        p.name for p in (tmp_path / "site").iterdir()
    )
    sha.write_text("0" * 64 + "  x\n")
    assert cli.main(["state", "restore", "--gz", str(gz), "--sha", str(sha)]) == 1

    monkeypatch.setenv("SLA_DB_PATH", str(tmp_path / "blank" / "wh.db"))
    assert cli.main(["state", "export-site", "--out", str(tmp_path / "none")]) == 4
