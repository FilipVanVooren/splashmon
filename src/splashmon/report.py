"""``splashmon history`` — read long-lived metrics back out of the database.

Prints per-server aggregate tables (hourly or daily buckets) over whatever
span the local MetricsDB holds, or CSV for plotting elsewhere. Read-only:
opens the database in ``mode=ro`` so it is safe to run while splashmon is
recording.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sqlite3
import sys
import time

from . import __version__
from .db import DAY, HOUR, MetricsDB, default_db_path
from .fmt import human_int, millis, pct

_SINCE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw]?)$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": HOUR, "d": DAY, "w": 7 * DAY}


def parse_since(text: str) -> float:
    """'90m' / '24h' / '7d' / '2w' / '3600' (seconds) -> seconds ago."""
    match = _SINCE_RE.match(text.strip().lower())
    if not match:
        raise ValueError(f"cannot understand time span {text!r} (try 90m, 24h, 7d, 2w)")
    return float(match.group(1)) * _UNIT_SECONDS.get(match.group(2), 1)


def _num(value: float | None) -> str:
    return "-" if value is None else human_int(value)


def _delta(value: int | None) -> str:
    return "-" if value is None else f"+{human_int(value)}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="splashmon history",
        description="Summarise metrics recorded by splashmon into the local "
        "database (survives monitor restarts).",
        epilog=(
            "Examples:\n"
            "  splashmon history                  # last 24 h, hourly buckets\n"
            "  splashmon history --since 7d       # last week, daily buckets\n"
            "  splashmon history --url mac --csv  # one server, machine-readable\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", metavar="PATH", default=None,
                        help="metrics database file (default: $SPLASHMON_DB or "
                             "~/.local/share/splashmon/splashmon.db)")
    parser.add_argument("--version", action="version", version=f"splashmon {__version__}",
                        help="show the version and exit")
    parser.add_argument("--since", default="24h", metavar="SPAN",
                        help="how far back to look: 90m, 24h, 7d, 2w (default: 24h)")
    parser.add_argument("--group", choices=("auto", "hour", "day"), default="auto",
                        help="bucket size (default: auto — hourly up to 48 h, daily beyond)")
    parser.add_argument("--url", action="append", default=[], metavar="TEXT",
                        help="only show servers whose URL contains TEXT (repeatable)")
    parser.add_argument("--csv", action="store_true",
                        help="emit CSV on stdout instead of a table")
    return parser


def _resolve_urls(db: MetricsDB, filters: list[str]) -> list[tuple[str, str | None, str | None]]:
    servers = db.urls()
    if not filters:
        return servers
    wanted = [f.lower() for f in filters]
    return [s for s in servers if any(w in s[0].lower() for w in wanted)]


def _format_table(url: str, label: str | None, model: str | None, rows: list[dict]) -> list[str]:
    head = f"{label or url}  ({model or 'unknown model'})  {url}"
    lines = ["", head]
    if not rows:
        lines.append("  no samples in this range")
        return lines
    header = (
        f"  {'period':<16} {'samp':>6} {'up':>4} {'decode avg/peak':>19} "
        f"{'prefill avg':>12} {'ttft p50':>9} {'sess↑':>5} {'kv':>4} "
        f"{'done':>7} {'tokens':>8}"
    )
    lines.append(header)
    totals = {"n": 0, "online_n": 0, "decode_sum": 0.0, "decode_n": 0,
              "completed": 0, "tok_decode": 0, "failed": 0}
    for row in rows:
        lines.append(
            f"  {row['b']:<16} {human_int(row['n']):>6} {pct(row['up']):>4} "
            f"{_num(row['decode_avg']) + ' / ' + _num(row['decode_max']):>19} "
            f"{_num(row['prefill_avg']):>12} {millis(row['ttft50_avg']):>9} "
            f"{('-' if row['sessions_max'] is None else str(row['sessions_max'])):>5} "
            f"{pct(row['kv_avg']):>4} {_delta(row['completed_delta']):>7} "
            f"{_delta(row['tok_decode_delta']):>8}"
        )
        totals["n"] += row["n"]
        totals["online_n"] += row["online_n"]
        totals["decode_sum"] += row["decode_sum"]
        totals["decode_n"] += row["decode_n"]
        for key, field in (("completed", "completed_delta"), ("tok_decode", "tok_decode_delta"),
                           ("failed", "failed_delta")):
            if row[field] is not None:
                totals[key] += row[field]
    overall_avg = totals["decode_sum"] / totals["decode_n"] if totals["decode_n"] else None
    lines.append(
        f"  {'total':<16} {human_int(totals['n']):>6} "
        f"{pct(totals['online_n'] / totals['n'] if totals['n'] else None):>4} "
        f"{_num(overall_avg):>19} {'':>12} {'':>9} {'':>5} {'':>4} "
        f"{_delta(totals['completed']):>7} {_delta(totals['tok_decode']):>8}"
    )
    return lines


_CSV_FIELDS = (
    "url", "label", "period", "samples", "up", "decode_avg", "decode_max",
    "prefill_avg", "ttft50_avg", "sessions_max", "queued_max", "kv_avg",
    "completed_delta", "tok_decode_delta", "failed_delta", "cancelled_delta",
)


def _csv_rows(db: MetricsDB, servers, group: str, since: float) -> list[dict]:
    out = []
    for url, label, _model in servers:
        for row in db.buckets(url, since, group):
            out.append({
                "url": url,
                "label": label or "",
                "period": row["b"],
                "samples": row["n"],
                "up": round(row["up"], 4) if row["up"] is not None else "",
                "decode_avg": round(row["decode_avg"], 2) if row["decode_avg"] is not None else "",
                "decode_max": round(row["decode_max"], 2) if row["decode_max"] is not None else "",
                "prefill_avg": round(row["prefill_avg"], 2) if row["prefill_avg"] is not None else "",
                "ttft50_avg": round(row["ttft50_avg"], 1) if row["ttft50_avg"] is not None else "",
                "sessions_max": row["sessions_max"] if row["sessions_max"] is not None else "",
                "queued_max": row["queued_max"] if row["queued_max"] is not None else "",
                "kv_avg": round(row["kv_avg"], 4) if row["kv_avg"] is not None else "",
                "completed_delta": row["completed_delta"] if row["completed_delta"] is not None else "",
                "tok_decode_delta": row["tok_decode_delta"] if row["tok_decode_delta"] is not None else "",
                "failed_delta": row["failed_delta"] if row["failed_delta"] is not None else "",
                "cancelled_delta": row["cancelled_delta"] if row["cancelled_delta"] is not None else "",
            })
    return out


def run_history(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        span = parse_since(args.since)
    except ValueError as exc:
        print(f"splashmon history: {exc}", file=sys.stderr)
        return 2
    path = args.db or default_db_path()
    if not os.path.exists(path):
        print(
            f"splashmon history: no metrics database at {path} yet — "
            "run splashmon first (or pass --db)",
            file=sys.stderr,
        )
        return 1
    try:
        db = MetricsDB(path, readonly=True)
    except sqlite3.Error:
        try:  # WAL recovery fallback: open read-write once to checkpoint
            db = MetricsDB(path)
        except sqlite3.Error as exc:
            print(f"splashmon history: cannot open {path}: {exc}", file=sys.stderr)
            return 1
    with db:
        try:
            servers = _resolve_urls(db, args.url)
            if not servers:
                print(
                    f"splashmon history: no servers recorded in {path}"
                    + (" matching those filters" if args.url else " yet — run splashmon first"),
                    file=sys.stderr,
                )
                return 1
            group = args.group
            if group == "auto":
                group = "hour" if span <= 48 * HOUR else "day"
            since = time.time() - span
            if args.csv:
                writer = csv.DictWriter(sys.stdout, fieldnames=_CSV_FIELDS)
                writer.writeheader()
                writer.writerows(_csv_rows(db, servers, group, since))
                return 0
            info = db.info()
            first = (
                time.strftime("%Y-%m-%d %H:%M", time.localtime(info["first_seen"]))
                if info["first_seen"]
                else "?"
            )
            print(f"splashmon history · last {_fmt_span(span)} · {group}ly buckets · db {path}")
            print(
                f"  {human_int(info['samples'])} raw samples + "
                f"{human_int(info['hourly'])} hourly rollups, first seen {first}"
            )
            for url, label, model in servers:
                for line in _format_table(url, label, model, db.buckets(url, since, group)):
                    print(line)
        except sqlite3.Error as exc:
            print(f"splashmon history: database error: {exc}", file=sys.stderr)
            return 1
    return 0


def _fmt_span(seconds: float) -> str:
    for unit, size in (("w", 7 * DAY), ("d", DAY), ("h", HOUR), ("m", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{int(seconds // size)}{unit}"
    return f"{seconds:g}s"