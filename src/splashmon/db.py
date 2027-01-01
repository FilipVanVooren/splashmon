"""Local metrics persistence: a stdlib-SQLite time-series store.

Every poll splashmon takes can be recorded here so history survives
restarts. Two tiers keep the file small enough to keep for years:

* ``samples`` — raw per-poll rows, kept for the last few hours
  (``--raw-hours``, default 2);
* ``hourly`` — per-server hourly rollups (averages, maxima and the last
  value of every cumulative counter), folded from ``samples``
  automatically and kept indefinitely (``--rollup-days`` to prune).

The database is a single file (default ``~/.local/share/splashmon/splashmon.db``,
override with ``--db`` or ``$SPLASHMON_DB``), opened in WAL mode so
``splashmon history`` can read while the monitor writes. Stdlib only —
no new dependencies.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, Any, Iterable, Mapping

if TYPE_CHECKING:  # pragma: no cover
    from .types import ServerSnapshot

HOUR = 3600
DAY = 86400

# How often (in recorded snapshots) the raw tier is folded into rollups.
COMPACT_EVERY = 512

_SCHEMA = """
CREATE TABLE IF NOT EXISTS servers (
    url        TEXT PRIMARY KEY,
    label      TEXT,
    model      TEXT,
    first_seen REAL NOT NULL,
    last_seen  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS samples (
    ts                REAL NOT NULL,
    url               TEXT NOT NULL,
    online            INTEGER NOT NULL,
    decode_tps        REAL,
    prefill_tps       REAL,
    ttft_p50_ms       REAL,
    ttft_p95_ms       REAL,
    itl_p50_ms        REAL,
    itl_p95_ms        REAL,
    queued            INTEGER,
    prefilling        INTEGER,
    decoding          INTEGER,
    sessions          INTEGER,
    kv_pages_active   INTEGER,
    kv_pages_cache    INTEGER,
    kv_pages_allocated INTEGER,
    kv_used           REAL,
    metal_current     INTEGER,
    metal_peak        INTEGER,
    metal_allocated   INTEGER,
    disk_used         INTEGER,
    submitted         INTEGER,
    completed         INTEGER,
    cancelled         INTEGER,
    timed_out         INTEGER,
    failed            INTEGER,
    tok_decode_total  INTEGER,
    tok_prefill_total INTEGER,
    pressure          TEXT,
    thermal           TEXT
);
CREATE INDEX IF NOT EXISTS ix_samples_url_ts ON samples (url, ts);
CREATE INDEX IF NOT EXISTS ix_samples_ts ON samples (ts);
CREATE TABLE IF NOT EXISTS hourly (
    url              TEXT NOT NULL,
    hour             INTEGER NOT NULL,  -- bucket start, epoch seconds (UTC-aligned)
    n                INTEGER NOT NULL,
    online_n         INTEGER NOT NULL,
    decode_n         INTEGER NOT NULL,
    decode_sum       REAL NOT NULL,
    decode_max       REAL,
    prefill_n        INTEGER NOT NULL,
    prefill_sum      REAL NOT NULL,
    prefill_max      REAL,
    ttft50_n         INTEGER NOT NULL,
    ttft50_sum       REAL NOT NULL,
    sessions_max     INTEGER,
    queued_max       INTEGER,
    kv_n             INTEGER NOT NULL,
    kv_sum           REAL NOT NULL,
    metal_peak_max   INTEGER,
    submitted_last   INTEGER,
    completed_last   INTEGER,
    cancelled_last   INTEGER,
    timedout_last    INTEGER,
    failed_last      INTEGER,
    tok_decode_last  INTEGER,
    tok_prefill_last INTEGER,
    PRIMARY KEY (url, hour)
);
CREATE INDEX IF NOT EXISTS ix_hourly_hour ON hourly (hour);
"""

_SAMPLE_COLS = (
    "ts", "url", "online",
    "decode_tps", "prefill_tps",
    "ttft_p50_ms", "ttft_p95_ms", "itl_p50_ms", "itl_p95_ms",
    "queued", "prefilling", "decoding", "sessions",
    "kv_pages_active", "kv_pages_cache", "kv_pages_allocated", "kv_used",
    "metal_current", "metal_peak", "metal_allocated", "disk_used",
    "submitted", "completed", "cancelled", "timed_out", "failed",
    "tok_decode_total", "tok_prefill_total",
    "pressure", "thermal",
)

# Rollup fields by merge rule: additive fields sum across buckets, the
# others take the extreme. Keeping sums (not averages) in the rollup lets
# any grouping re-aggregate exactly.
_ADDITIVE = (
    "n", "online_n",
    "decode_n", "decode_sum",
    "prefill_n", "prefill_sum",
    "ttft50_n", "ttft50_sum",
    "kv_n", "kv_sum",
)
_MAXED = ("decode_max", "prefill_max", "sessions_max", "queued_max", "metal_peak_max")
_LASTED = (
    "submitted_last", "completed_last", "cancelled_last", "timedout_last",
    "failed_last", "tok_decode_last", "tok_prefill_last",
)
_FOLD_FIELDS = _ADDITIVE + _MAXED + _LASTED

# How each rollup field is aggregated from a raw samples tier. One spec
# drives the fold query and the bucket queries, so the three SQL shapes
# can never drift apart.
_RAW_AGG = {
    "n": "COUNT(*)",
    "online_n": "COALESCE(SUM(online), 0)",
    "decode_n": "COUNT(decode_tps)",
    "decode_sum": "COALESCE(SUM(decode_tps), 0)",
    "prefill_n": "COUNT(prefill_tps)",
    "prefill_sum": "COALESCE(SUM(prefill_tps), 0)",
    "ttft50_n": "COUNT(ttft_p50_ms)",
    "ttft50_sum": "COALESCE(SUM(ttft_p50_ms), 0)",
    "kv_n": "COUNT(kv_used)",
    "kv_sum": "COALESCE(SUM(kv_used), 0)",
    "decode_max": "MAX(decode_tps)",
    "prefill_max": "MAX(prefill_tps)",
    "sessions_max": "MAX(sessions)",
    "queued_max": "MAX(queued)",
    "metal_peak_max": "MAX(metal_peak)",
    "submitted_last": "MAX(submitted)",
    "completed_last": "MAX(completed)",
    "cancelled_last": "MAX(cancelled)",
    "timedout_last": "MAX(timed_out)",
    "failed_last": "MAX(failed)",
    "tok_decode_last": "MAX(tok_decode_total)",
    "tok_prefill_last": "MAX(tok_prefill_total)",
}

_UPSERT_SETS = ",\n            ".join(
    [f"{f} = {f} + excluded.{f}" for f in _ADDITIVE]
    + [f"{f} = MAX({f}, excluded.{f})" for f in _MAXED + _LASTED]
)

_FOLD_SQL = (
    "INSERT INTO hourly (url, hour, " + ", ".join(_FOLD_FIELDS) + ")\n"
    f"SELECT url, CAST(ts / {HOUR} AS INTEGER) * {HOUR},\n"
    + ", ".join(_RAW_AGG[f] for f in _FOLD_FIELDS)
    + "\nFROM samples\nWHERE ts < ?\nGROUP BY url, 2\n"
    "ON CONFLICT (url, hour) DO UPDATE SET\n    " + _UPSERT_SETS
)

# Aggregation shapes shared by both tiers so results merge field-by-field.
_RAW_AGG_SQL = ", ".join(f"{_RAW_AGG[f]} AS {f}" for f in _FOLD_FIELDS)
_HOURLY_AGG_SQL = ", ".join(
    f"{'SUM' if f in _ADDITIVE else 'MAX'}({f}) AS {f}" for f in _FOLD_FIELDS
)

_BUCKET_EXPRS = {
    "hour": lambda col: f"strftime('%Y-%m-%d %H:00', {col}, 'unixepoch', 'localtime')",
    "day": lambda col: f"strftime('%Y-%m-%d', {col}, 'unixepoch', 'localtime')",
}


def default_db_path() -> str:
    """Where metrics land when nothing else is configured.

    ``$SPLASHMON_DB`` wins; otherwise the XDG data directory
    (``~/.local/share/splashmon/splashmon.db`` by default).
    """
    env = os.environ.get("SPLASHMON_DB")
    if env:
        return os.path.expanduser(env)
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share"
    )
    return os.path.join(base, "splashmon", "splashmon.db")


def _sample_row(snap: "ServerSnapshot", rates: Mapping[str, Any] | None) -> tuple:
    """One samples-table row; TPS values are the ones the UI shows."""
    rl = rates.get(snap.url) if rates else None
    decode = getattr(rl, "decode_tps", None)
    prefill = getattr(rl, "prefill_tps", None)
    if snap.online:
        if decode is None:
            decode = snap.engine.decode_tps
        if prefill is None:
            prefill = snap.engine.prefill_tps
    else:
        decode = prefill = None
    e, q, m, t = snap.engine, snap.queue, snap.memory, snap.totals
    return (
        snap.fetched_at, snap.url, 1 if snap.online else 0,
        decode, prefill,
        e.ttft_p50_ms, e.ttft_p95_ms, e.itl_p50_ms, e.itl_p95_ms,
        q.queued, q.prefilling, q.decoding,
        len(snap.sessions) if snap.online else None,
        m.kv_pages_active, m.kv_pages_cache, m.kv_pages_allocated, m.kv_used_fraction,
        m.metal_current, m.metal_peak, m.metal_allocated, m.disk_used,
        t.submitted, t.completed, t.cancelled, t.timed_out, t.failed,
        e.decode_tokens_total, e.prefill_tokens_total,
        e.pressure if snap.online else None,
        e.thermal if snap.online else None,
    )


class MetricsDB:
    """Append-only-ish time series over one SQLite file.

    The recorder side (:meth:`record`, called from the TUI poll loop) and
    the reader side (:meth:`buckets`, used by ``splashmon history``) can
    share the file thanks to WAL mode. Instances are safe to use from
    more than one thread; a lock serialises writes.
    """

    def __init__(
        self,
        path: str | os.PathLike,
        raw_hours: int = 2,
        rollup_days: int = 0,
        readonly: bool = False,
    ):
        self.path = os.fspath(path)
        self.readonly = readonly
        self._raw_hours = max(1, int(raw_hours))
        self._rollup_days = max(0, int(rollup_days))
        self._lock = threading.RLock()
        self._since_compact = 0
        self._closed = False

        if not readonly and self.path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        if readonly:
            from urllib.parse import quote

            uri = "file:" + quote(os.path.abspath(self.path)) + "?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        else:
            self._conn = sqlite3.connect(self.path, timeout=5.0)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)
            if self._rollup_days:
                self.prune_rollups(self._rollup_days)
            self.compact()
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.row_factory = sqlite3.Row

    def __enter__(self) -> "MetricsDB":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    # -- writing ----------------------------------------------------------------

    def record(
        self,
        snapshots: Iterable["ServerSnapshot"],
        rates: Mapping[str, Any] | None = None,
    ) -> int:
        """Persist one row per snapshot; returns the number of rows written.

        ``rates`` maps url -> LiveRates (the client-side derived rates the
        UI displays); when absent the engine-reported averages are stored.
        """
        if self.readonly:
            raise RuntimeError("database opened read-only")
        rows = [_sample_row(s, rates) for s in snapshots]
        if not rows:
            return 0
        servers = [
            (s.url, s.label, s.model, s.fetched_at, s.fetched_at) for s in snapshots
        ]
        cols = ", ".join(_SAMPLE_COLS)
        placeholders = ",".join("?" * len(_SAMPLE_COLS))
        with self._lock:
            self._conn.executemany(
                f"INSERT INTO samples ({cols}) VALUES ({placeholders})", rows
            )
            self._conn.executemany(
                """
                INSERT INTO servers (url, label, model, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (url) DO UPDATE SET
                    label = excluded.label,
                    model = COALESCE(excluded.model, servers.model),
                    first_seen = MIN(servers.first_seen, excluded.first_seen),
                    last_seen = MAX(servers.last_seen, excluded.last_seen)
                """,
                servers,
            )
            self._conn.commit()
            self._since_compact += len(rows)
        if self._since_compact >= COMPACT_EVERY:
            self.compact()
        return len(rows)

    def compact(self) -> int:
        """Fold raw samples older than the raw window into hourly rollups.

        Hours at or beyond the cutoff stay raw so the tail of the series
        keeps full resolution (and so sparkline seeding has recent data).
        Returns the number of raw rows folded away.
        """
        if self.readonly:
            return 0
        cutoff_hour = (
            int(time.time()) // HOUR - (self._raw_hours - 1)
        ) * HOUR
        with self._lock:
            self._conn.execute(_FOLD_SQL, (cutoff_hour,))
            cur = self._conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff_hour,))
            folded = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            self._conn.commit()
            self._since_compact = 0
            try:  # keep the WAL from growing while idle; best-effort
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        return folded

    def prune_rollups(self, days: float) -> int:
        """Delete hourly rollups older than ``days`` days (0 disables)."""
        if self.readonly or days <= 0:
            return 0
        cutoff = time.time() - days * DAY
        with self._lock:
            cur = self._conn.execute("DELETE FROM hourly WHERE hour < ?", (cutoff,))
            self._conn.commit()
            return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    # -- reading ------------------------------------------------------------------

    def recent(self, url: str, limit: int = 120) -> list[tuple[float, float | None, float | None]]:
        """Latest online samples for a server, oldest first: (ts, decode, prefill).

        Used to refill sparklines after a restart so the chart continues
        instead of starting from scratch.
        """
        rows = self._conn.execute(
            """
            SELECT ts, decode_tps, prefill_tps FROM samples
            WHERE url = ? AND online = 1
            ORDER BY ts DESC LIMIT ?
            """,
            (url, int(limit)),
        ).fetchall()
        return [(r["ts"], r["decode_tps"], r["prefill_tps"]) for r in reversed(rows)]

    def urls(self) -> list[tuple[str, str | None, str | None]]:
        """All recorded servers as (url, label, model), alphabetically by url."""
        rows = self._conn.execute(
            "SELECT url, label, model FROM servers ORDER BY url"
        ).fetchall()
        return [(r["url"], r["label"], r["model"]) for r in rows]

    def server_meta(self, url: str) -> dict | None:
        row = self._conn.execute(
            "SELECT url, label, model, first_seen, last_seen FROM servers WHERE url = ?",
            (url,),
        ).fetchone()
        return dict(row) if row is not None else None

    def info(self) -> dict:
        """Rough storage overview for humans (counts + observed span)."""
        samples = self._conn.execute("SELECT COUNT(*) AS n FROM samples").fetchone()["n"]
        hourly = self._conn.execute("SELECT COUNT(*) AS n FROM hourly").fetchone()["n"]
        first = self._conn.execute("SELECT MIN(first_seen) AS t FROM servers").fetchone()["t"]
        last = self._conn.execute("SELECT MAX(last_seen) AS t FROM servers").fetchone()["t"]
        return {"samples": samples, "hourly": hourly, "first_seen": first, "last_seen": last}

    def buckets(
        self, url: str, since: float, group: str = "hour"
    ) -> list[dict]:
        """Aggregates for one server since an epoch timestamp, oldest first.

        Merges the hourly rollup tier and the raw tier (they never overlap:
        compaction folds and deletes in one transaction), groups by local
        ``group`` ("hour" or "day") and enriches each bucket with derived
        values: ``decode_avg``, ``prefill_avg``, ``ttft50_avg``, ``up``
        (online fraction), ``kv_avg``, and period-over-period deltas of the
        cumulative counters (``completed_delta``, ``tok_decode_delta``,
        ``failed_delta``, ``cancelled_delta``; the first bucket has None
        deltas, and counter resets clamp to 0).
        """
        if group not in _BUCKET_EXPRS:
            raise ValueError(f"unknown group {group!r} (use 'hour' or 'day')")
        # Widen the rollup side by one bucket so a boundary-straddling hour
        # is shown whole instead of silently dropped from the range.
        floor = since - (HOUR if group == "hour" else DAY)
        raw_expr = _BUCKET_EXPRS[group]("ts")
        hourly_expr = _BUCKET_EXPRS[group]("hour")
        raw_rows = self._conn.execute(
            f"SELECT {raw_expr} AS b, {_RAW_AGG_SQL} FROM samples"
            " WHERE url = ? AND ts >= ? GROUP BY b ORDER BY b",
            (url, floor),
        ).fetchall()
        hourly_rows = self._conn.execute(
            f"SELECT {hourly_expr} AS b, {_HOURLY_AGG_SQL} FROM hourly"
            " WHERE url = ? AND hour >= ? GROUP BY b ORDER BY b",
            (url, floor),
        ).fetchall()

        merged: dict[str, dict] = {}
        for rows in (hourly_rows, raw_rows):
            for row in rows:
                key = row["b"]
                agg = merged.get(key)
                if agg is None:
                    agg = merged[key] = {f: 0 for f in _ADDITIVE}
                    agg.update({f: None for f in _MAXED + _LASTED})
                for f in _ADDITIVE:
                    agg[f] += row[f] or 0
                for f in _MAXED + _LASTED:
                    value = row[f]
                    if value is not None:
                        agg[f] = value if agg[f] is None else max(agg[f], value)

        out = []
        for key in sorted(merged):
            agg = merged[key]
            agg["b"] = key
            out.append(agg)
        prev: dict[str, int | None] = {
            "completed_last": None,
            "tok_decode_last": None,
            "failed_last": None,
            "cancelled_last": None,
        }
        for agg in out:
            agg["url"] = url
            agg["decode_avg"] = (
                agg["decode_sum"] / agg["decode_n"] if agg["decode_n"] else None
            )
            agg["prefill_avg"] = (
                agg["prefill_sum"] / agg["prefill_n"] if agg["prefill_n"] else None
            )
            agg["ttft50_avg"] = (
                agg["ttft50_sum"] / agg["ttft50_n"] if agg["ttft50_n"] else None
            )
            agg["kv_avg"] = agg["kv_sum"] / agg["kv_n"] if agg["kv_n"] else None
            agg["up"] = agg["online_n"] / agg["n"] if agg["n"] else None
            for field_name, delta_key in (
                ("completed_last", "completed_delta"),
                ("tok_decode_last", "tok_decode_delta"),
                ("failed_last", "failed_delta"),
                ("cancelled_last", "cancelled_delta"),
            ):
                value = agg[field_name]
                base = prev[field_name]
                agg[delta_key] = (
                    None
                    if value is None or base is None
                    else max(0, value - base)
                )
                if value is not None:
                    prev[field_name] = value
        return out