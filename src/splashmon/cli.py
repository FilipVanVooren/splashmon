"""Command-line entry point for splashmon."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys

from . import __version__
from .client import HttpSource, normalize_url
from .web import DEFAULT_PORT


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="splashmon",
        description="Terminal monitor for Splash inference servers: TPS, live "
        "sessions, KV and Metal memory.",
        epilog=(
            "Examples:\n"
            "  splashmon                          # watch http://127.0.0.1:8000\n"
            "  splashmon mac.local:8000           # another machine on your LAN\n"
            "  splashmon --url a:8000 --url b:8000   # fleet view over two servers\n"
            "  splashmon --demo                   # simulated servers, no splash needed\n"
            "  splashmon history --since 7d       # long-lived metrics from the local db\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "urls",
        nargs="*",
        metavar="URL",
        help="server(s) to monitor, e.g. 127.0.0.1:8000 or http://host:8000 "
        "(default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"splashmon {__version__}",
        help="show the version and exit",
    )
    parser.add_argument(
        "--url",
        dest="url_flags",
        action="append",
        default=[],
        metavar="URL",
        help="server URL (repeatable; same as positional URLs)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("SPLASH_API_KEY"),
        help="API key for authenticated servers (default: $SPLASH_API_KEY)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        metavar="SEC",
        help="poll interval in seconds (default: 2.0)",
    )
    parser.add_argument(
        "--demo",
        nargs="?",
        const=2,
        default=None,
        type=int,
        metavar="N",
        help="run against N simulated servers instead of real ones (default N=2)",
    )
    parser.add_argument(
        "--web",
        nargs="?",
        const=DEFAULT_PORT,
        default=None,
        type=int,
        metavar="PORT",
        help=f"also serve a single-page web dashboard (default port {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--web-host",
        default="127.0.0.1",
        metavar="HOST",
        help="address the web dashboard binds to (default: 127.0.0.1; use 0.0.0.0 for LAN)",
    )
    parser.add_argument(
        "--db",
        metavar="PATH",
        default=None,
        help="metrics database file (default: $SPLASHMON_DB or "
        "~/.local/share/splashmon/splashmon.db)",
    )
    parser.add_argument(
        "--no-db",
        action="store_true",
        help="do not record metrics history locally",
    )
    parser.add_argument(
        "--raw-hours",
        type=int,
        default=2,
        metavar="N",
        help="hours of per-poll samples kept raw before folding into hourly "
        "rollups (default: 2)",
    )
    parser.add_argument(
        "--rollup-days",
        type=int,
        default=0,
        metavar="N",
        help="drop hourly rollups older than N days (default: 0 = keep forever)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["history"]:
        from .report import run_history

        return run_history(argv[1:])

    args = build_parser().parse_args(argv)

    if args.demo is not None:
        from .demo import DemoSource
        from .ui import SplashmonApp

        if args.demo < 1:
            print("--demo needs at least 1 server", file=sys.stderr)
            return 2
        source = DemoSource(count=args.demo)
        make_web_source = lambda: DemoSource(count=args.demo)  # noqa: E731
    else:
        from .ui import SplashmonApp

        raw_urls = [*args.urls, *args.url_flags] or ["http://127.0.0.1:8000"]
        try:
            for raw in raw_urls:
                normalize_url(raw)  # validate early with a friendly error
        except ValueError as exc:
            print(f"splashmon: {exc}", file=sys.stderr)
            return 2
        source = HttpSource(raw_urls, api_key=args.api_key)
        make_web_source = lambda: HttpSource(raw_urls, api_key=args.api_key)  # noqa: E731

    dashboard = None
    if args.web is not None:
        from .web import WebDashboard

        dashboard = WebDashboard(
            make_web_source, interval=args.interval, host=args.web_host, port=args.web
        )
        try:
            url = dashboard.start()
            print(f"splashmon: web dashboard at {url}")
        except OSError as exc:
            print(f"splashmon: web dashboard failed to start: {exc}", file=sys.stderr)
            dashboard = None

    # Persistent metrics: record every poll so history survives restarts.
    # Demo mode never touches the real database (simulated data would
    # pollute it); --no-db opts out entirely.
    db = None
    db_path = None
    if args.demo is None and not args.no_db:
        from .db import MetricsDB, default_db_path

        db_path = args.db or default_db_path()
        try:
            db = MetricsDB(
                db_path,
                raw_hours=max(1, args.raw_hours),
                rollup_days=max(0, args.rollup_days),
            )
        except (OSError, sqlite3.Error) as exc:
            print(f"splashmon: metrics history disabled ({exc})", file=sys.stderr)
            db = None
        else:
            print(f"splashmon: recording metrics to {db_path}")

    app = SplashmonApp(source, interval=args.interval, db=db)
    try:
        app.run()
    finally:
        if dashboard is not None:
            dashboard.stop()
        if db is not None:
            db.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
