"""Command-line entry point for splashmon."""

from __future__ import annotations

import argparse
import os
import sys

from .client import HttpSource, normalize_url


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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.demo is not None:
        from .demo import DemoSource
        from .ui import SplashmonApp

        if args.demo < 1:
            print("--demo needs at least 1 server", file=sys.stderr)
            return 2
        source = DemoSource(count=args.demo)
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

    app = SplashmonApp(source, interval=args.interval)
    app.run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
