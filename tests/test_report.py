"""``splashmon history`` command: span parsing, table output, CSV export."""

import csv
import io
import time

import pytest

from splashmon.cli import main as cli_main
from splashmon.db import HOUR, MetricsDB
from splashmon.report import parse_since, run_history

from .test_db import snap


@pytest.mark.parametrize(
    "text,seconds",
    [
        ("30", 30),
        ("90s", 90),
        ("45m", 45 * 60),
        ("24h", 86_400),
        ("1.5h", 5_400),
        ("7d", 7 * 86_400),
        ("2w", 14 * 86_400),
    ],
)
def test_parse_since(text, seconds):
    assert parse_since(text) == seconds


@pytest.mark.parametrize("bad", ["", "abc", "5x", "-3h", "h"])
def test_parse_since_rejects_garbage(bad):
    with pytest.raises(ValueError):
        parse_since(bad)


def _populate(path):
    """One server with an old folded hour and a fresh raw hour."""
    now = time.time()
    old_hour = int(now) // HOUR * HOUR - 5 * HOUR
    with MetricsDB(path) as db:
        db.record([
            snap(ts=old_hour + 10, decode=10.0, completed=10, tok=100),
            snap(ts=old_hour + 20, decode=30.0, completed=10, tok=100),
        ])
        db.compact()
        db.record([snap(ts=now - 5, decode=100.0, completed=25, tok=400)])


def test_history_table(tmp_path, capsys):
    path = tmp_path / "m.db"
    _populate(path)
    assert run_history(["--db", str(path), "--since", "48h"]) == 0
    out = capsys.readouterr().out
    assert "splashmon history" in out
    assert "http://a:8000" in out and "test-model" in out
    assert "total" in out
    # Both buckets made it into the table (hourly rollup + raw tail).
    assert out.count("\n") >= 5


def test_history_csv_export(tmp_path, capsys):
    path = tmp_path / "m.db"
    _populate(path)
    assert run_history(["--db", str(path), "--since", "48h", "--csv"]) == 0
    rows = list(csv.DictReader(io.StringIO(capsys.readouterr().out)))
    assert len(rows) == 2
    first, second = rows
    assert first["url"] == "http://a:8000" and first["label"] == "a"
    assert float(first["decode_avg"]) == 20.0
    assert first["completed_delta"] == ""  # first bucket has nothing to diff
    assert float(second["decode_avg"]) == 100.0
    assert int(second["completed_delta"]) == 15
    assert int(second["tok_decode_delta"]) == 300
    assert float(second["up"]) == 1.0


def test_history_missing_database_is_friendly(tmp_path, capsys):
    assert run_history(["--db", str(tmp_path / "nope.db")]) == 1
    assert "no metrics database" in capsys.readouterr().err


def test_history_url_filter_and_bad_span(tmp_path, capsys):
    path = tmp_path / "m.db"
    _populate(path)
    assert run_history(["--db", str(path), "--url", "elsewhere"]) == 1
    assert "matching those filters" in capsys.readouterr().err
    assert run_history(["--db", str(path), "--since", "soon"]) == 2
    assert "cannot understand" in capsys.readouterr().err


def test_cli_dispatches_history_subcommand(tmp_path):
    # `splashmon history …` must not fall through to the monitor parser.
    assert cli_main(["history", "--db", str(tmp_path / "missing.db")]) == 1