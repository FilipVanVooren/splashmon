"""MetricsDB: recording, rollup compaction, merged buckets, sparkline seeding."""

import sqlite3
import time
from types import SimpleNamespace

import pytest

from splashmon.db import HOUR, MetricsDB, default_db_path
from splashmon.types import (
    EngineFacts,
    Instance,
    MemoryFacts,
    QueueFacts,
    ServerSnapshot,
    Totals,
)


def snap(
    url="http://a:8000",
    label="a",
    ts=None,
    online=True,
    error=None,
    decode=None,
    prefill=None,
    completed=0,
    tok=0,
    failed=0,
    cancelled=0,
    sessions=0,
    kv_active=0,
    kv_alloc=100,
    metal_peak=None,
):
    return ServerSnapshot(
        url=url,
        label=label,
        fetched_at=ts if ts is not None else time.time(),
        online=online,
        error=error,
        instance=Instance(model="test-model"),
        engine=EngineFacts(
            decode_tps=decode,
            prefill_tps=prefill,
            decode_tokens_total=tok,
            ttft_p50_ms=50.0 if online else None,
        ),
        queue=QueueFacts(queued=1 if sessions else 0),
        memory=MemoryFacts(
            kv_pages_active=kv_active,
            kv_pages_allocated=kv_alloc,
            metal_peak=metal_peak,
        ),
        totals=Totals(completed=completed, failed=failed, cancelled=cancelled),
        sessions=[object()] * sessions,
    )


def hour_start(ts):
    return int(ts) // HOUR * HOUR


# -- recording ------------------------------------------------------------------


def test_record_stores_rows_and_server_meta(tmp_path):
    now = time.time()
    with MetricsDB(tmp_path / "m.db") as db:
        assert db.record([snap(ts=now - 5, decode=10.0, prefill=100.0)]) == 1
        rows = db._conn.execute("SELECT url, online, decode_tps FROM samples").fetchall()
        assert [(r["url"], r["online"], r["decode_tps"]) for r in rows] == [
            ("http://a:8000", 1, 10.0)
        ]
        meta = db.server_meta("http://a:8000")
        assert meta["label"] == "a" and meta["model"] == "test-model"
        assert meta["first_seen"] == meta["last_seen"] == pytest.approx(now - 5)
        # A second, later sample extends the span without duplicating the server.
        db.record([snap(ts=now, decode=20.0)])
        meta = db.server_meta("http://a:8000")
        assert meta["first_seen"] == pytest.approx(now - 5)
        assert meta["last_seen"] == pytest.approx(now)
        assert db.urls() == [("http://a:8000", "a", "test-model")]


def test_live_rates_win_over_engine_averages(tmp_path):
    now = time.time()
    with MetricsDB(tmp_path / "m.db") as db:
        rates = {"http://a:8000": SimpleNamespace(decode_tps=42.0, prefill_tps=None)}
        db.record([snap(ts=now, decode=10.0, prefill=99.0)], rates)
        row = db._conn.execute(
            "SELECT decode_tps, prefill_tps FROM samples"
        ).fetchone()
        assert row["decode_tps"] == 42.0  # live-derived rate stored…
        assert row["prefill_tps"] == 99.0  # …with engine fallback where no delta yet


def test_offline_rows_kept_for_uptime_but_no_rates(tmp_path):
    now = time.time()
    with MetricsDB(tmp_path / "m.db") as db:
        db.record([snap(ts=now - 10, online=False, error="x")])
        db.record([snap(ts=now, decode=5.0)])
        rows = db._conn.execute(
            "SELECT ts, online, decode_tps FROM samples ORDER BY ts"
        ).fetchall()
        assert [r["online"] for r in rows] == [0, 1]
        assert rows[0]["decode_tps"] is None
        recent = db.recent("http://a:8000")
        assert len(recent) == 1  # offline row excluded from sparkline seeding
        bucket = db.buckets("http://a:8000", now - 60, "hour")[0]
        assert bucket["n"] == 2 and bucket["online_n"] == 1
        assert bucket["up"] == 0.5


def test_recent_returns_online_samples_oldest_first(tmp_path):
    now = time.time()
    with MetricsDB(tmp_path / "m.db") as db:
        db.record([snap(ts=now - 30, decode=1.0)])
        db.record([snap(ts=now - 20, online=False)])
        db.record([snap(ts=now - 10, decode=3.0)])
        recent = db.recent("http://a:8000", limit=10)
        assert [(round(ts - (now - 30)), d) for ts, d, _ in recent] == [(0, 1.0), (20, 3.0)]


# -- compaction -------------------------------------------------------------------


def test_compaction_folds_old_hours_and_is_additive(tmp_path):
    now = time.time()
    old_hour = hour_start(now) - 5 * HOUR
    with MetricsDB(tmp_path / "m.db") as db:
        db.record([
            snap(ts=old_hour + 10, decode=10.0, completed=5, tok=100),
            snap(ts=old_hour + 20, decode=20.0, completed=7, tok=250),
            snap(ts=old_hour + 30, online=False),
        ])
        db.record([snap(ts=now - 5, decode=99.0, completed=9, tok=999)])  # stays raw
        assert db.compact() == 3
        rollup = db._conn.execute(
            "SELECT * FROM hourly WHERE hour = ?", (old_hour,)
        ).fetchone()
        assert rollup["n"] == 3 and rollup["online_n"] == 2
        assert rollup["decode_n"] == 2 and rollup["decode_sum"] == 30.0
        assert rollup["decode_max"] == 20.0
        assert rollup["completed_last"] == 7 and rollup["tok_decode_last"] == 250
        # Raw tier keeps only the recent sample; folding again changes nothing.
        assert db._conn.execute("SELECT COUNT(*) AS n FROM samples").fetchone()["n"] == 1
        assert db.compact() == 0
        again = db._conn.execute(
            "SELECT n, decode_sum FROM hourly WHERE hour = ?", (old_hour,)
        ).fetchone()
        assert again["n"] == 3 and again["decode_sum"] == 30.0


def test_prune_rollups_drops_only_old_buckets(tmp_path):
    now = time.time()
    ancient = hour_start(now) - 30 * 86400
    recent_old = hour_start(now) - 5 * HOUR
    with MetricsDB(tmp_path / "m.db") as db:
        db.record([snap(ts=ancient + 10), snap(ts=recent_old + 10)])
        db.compact()
        assert db.prune_rollups(days=1) == 1
        hours = {
            r["hour"]
            for r in db._conn.execute("SELECT hour FROM hourly").fetchall()
        }
        assert hours == {recent_old}


# -- buckets ----------------------------------------------------------------------


def test_buckets_merge_rollup_and_raw_tiers_with_deltas(tmp_path):
    now = time.time()
    old_hour = hour_start(now) - 5 * HOUR
    with MetricsDB(tmp_path / "m.db") as db:
        db.record([
            snap(ts=old_hour + 10, decode=10.0, completed=10, tok=100),
            snap(ts=old_hour + 20, decode=30.0, completed=10, tok=100),
        ])
        db.compact()  # old hour -> rollup tier
        db.record([
            snap(ts=now - 5, decode=100.0, completed=25, tok=400),
            snap(ts=now - 1, decode=200.0, completed=25, tok=400),
        ])  # current hour stays raw
        rows = db.buckets("http://a:8000", since=old_hour - 10, group="hour")
    assert len(rows) == 2
    first, second = rows
    assert first["n"] == 2 and first["decode_avg"] == 20.0
    assert first["completed_delta"] is None  # no previous bucket to diff against
    assert first["tok_decode_last"] == 100
    assert second["n"] == 2 and second["decode_avg"] == 150.0
    assert second["completed_delta"] == 15  # 25 - 10 across the boundary
    assert second["tok_decode_delta"] == 300
    assert all(r["b"] for r in rows) and rows[0]["b"] < rows[1]["b"]


def test_day_grouping_reaggregates_exactly(tmp_path):
    now = time.time()
    base = hour_start(now) - 50 * HOUR  # spans day boundaries regardless of clock
    with MetricsDB(tmp_path / "m.db") as db:
        for i in range(6):
            db.record([snap(ts=base + i * HOUR + 60, decode=float(i + 1), completed=i)])
        db.compact()
        rows = db.buckets("http://a:8000", since=base - 10, group="day")
    total_n = sum(r["n"] for r in rows)
    assert total_n == 6
    weighted = sum(r["decode_sum"] for r in rows) / sum(r["decode_n"] for r in rows)
    assert weighted == pytest.approx(3.5)  # mean of 1..6
    assert [r["b"] for r in rows] == sorted(r["b"] for r in rows)


def test_counter_reset_clamps_delta_to_zero(tmp_path):
    now = time.time()
    old_hour = hour_start(now) - 5 * HOUR
    with MetricsDB(tmp_path / "m.db") as db:
        db.record([snap(ts=old_hour + 10, completed=500, tok=5000)])
        db.compact()
        db.record([snap(ts=now - 5, completed=3, tok=30)])  # engine restarted
        rows = db.buckets("http://a:8000", since=old_hour - 10, group="hour")
    assert rows[-1]["completed_delta"] == 0
    assert rows[-1]["tok_decode_delta"] == 0


# -- plumbing ---------------------------------------------------------------------


def test_readonly_open_cannot_write_and_missing_file_raises(tmp_path):
    path = tmp_path / "m.db"
    with MetricsDB(path) as db:
        db.record([snap()])
    ro = MetricsDB(path, readonly=True)
    try:
        assert ro.buckets("http://a:8000", time.time() - 60, "hour")
        with pytest.raises(RuntimeError):
            ro.record([snap()])
    finally:
        ro.close()
    with pytest.raises(sqlite3.Error):
        MetricsDB(tmp_path / "nope.db", readonly=True)


def test_default_db_path_resolution(monkeypatch, tmp_path):
    monkeypatch.delenv("SPLASHMON_DB", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert default_db_path() == str(tmp_path / "xdg" / "splashmon" / "splashmon.db")
    monkeypatch.setenv("SPLASHMON_DB", "~/metrics.sqlite")
    assert default_db_path().endswith("metrics.sqlite")
    monkeypatch.delenv("SPLASHMON_DB")
    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_db_path() == str(tmp_path / ".local" / "share" / "splashmon" / "splashmon.db")


# -- end-to-end with the Textual app ----------------------------------------------


async def test_app_records_polls_and_seeds_sparklines(tmp_path):
    from splashmon.demo import DemoSource
    from splashmon.ui import SplashmonApp

    db_path = tmp_path / "metrics.db"
    url = "demo://qwen4-0"  # DemoSource(count=1, seed=1) -> first model, index 0
    with MetricsDB(db_path) as seed_db:
        seed_db.record([snap(url=url, ts=time.time() - 60, decode=111.0, prefill=2222.0)])

    app = SplashmonApp(DemoSource(count=1, seed=1), interval=0.2, db=MetricsDB(db_path))
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause(0.8)
        hist = app.store.history(url)
        # The seeded tail comes first, live samples are appended after it.
        assert hist.decode_spark[0] == 111.0
        assert len(hist.decode_spark) >= 2
        info = app.db.info()
        assert info["samples"] >= 2  # seed row + at least one live poll
        await pilot.press("q")