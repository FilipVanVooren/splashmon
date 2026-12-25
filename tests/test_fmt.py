"""Formatting helpers."""

from splashmon.fmt import duration, human_bytes, human_int, human_rate, millis, pct


def test_human_int():
    assert human_int(None) == "-"
    assert human_int(0) == "0"
    assert human_int(999) == "999"
    assert human_int(1_234) == "1.2K"
    assert human_int(12_345) == "12.3K"
    assert human_int(12_345_678) == "12.3M"


def test_human_bytes():
    assert human_bytes(None) == "-"
    assert human_bytes(512) == "512B"
    assert human_bytes(2048) == "2.0KB"
    assert human_bytes(31.2 * 1024**3) == "31.2GB"
    assert human_bytes(-1024) == "-1.0KB"


def test_human_rate():
    assert human_rate(None) == "-"
    assert human_rate(42.5) == "42.5 t/s"
    assert human_rate(412) == "412 t/s"
    assert human_rate(7_400) == "7.4K t/s"


def test_pct_and_millis():
    assert pct(None) == "-"
    assert pct(0.623) == "62%"
    assert pct(0.623, 1) == "62.3%"
    assert millis(None) == "-"
    assert millis(2.4) == "2.4ms"
    assert millis(118) == "118ms"
    assert millis(1_500) == "1.50s"


def test_duration():
    assert duration(None) == "-"
    assert duration(45) == "45s"
    assert duration(125) == "2m05s"
    assert duration(3 * 3600 + 4 * 60) == "3h04m"
    assert duration(2 * 86_400) == "2d00h"
