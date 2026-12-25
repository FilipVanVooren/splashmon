"""Display formatting helpers: human numbers, bytes, rates and durations."""

from __future__ import annotations

_UNITS = ("", "K", "M", "G", "T", "P")


def human_int(value: float | int | None) -> str:
    """1234 -> 1.2K; 12_345_678 -> 12.3M. None -> '-'."""
    if value is None:
        return "-"
    value = float(value)
    for unit in ("", "K", "M", "B"):
        if abs(value) < 1000 or unit == "B":
            if unit and value >= 100:
                return f"{value:.0f}{unit}"
            if unit:
                return f"{value:.1f}{unit}"
            return f"{value:.0f}"
        value /= 1000
    return f"{value:.0f}B"  # pragma: no cover - unreachable


def human_bytes(num: float | int | None, suffix: str = "B") -> str:
    """Binary (1024-based) byte humanisation, htop style: 31.2GB, 512MB."""
    if num is None:
        return "-"
    num = float(num)
    negative = num < 0
    num = abs(num)
    for unit in _UNITS:
        if num < 1024 or unit == _UNITS[-1]:
            if unit == "":
                text = f"{num:.0f}{suffix}"
            elif num >= 100:
                text = f"{num:.0f}{unit}{suffix}"
            else:
                text = f"{num:.1f}{unit}{suffix}"
            return ("-" if negative else "") + text
        num /= 1024
    return f"{num:.1f}P{suffix}"  # pragma: no cover


def human_rate(value: float | None, per: str = "t/s") -> str:
    """Tokens-per-second style rate: 412 t/s, 7.4K t/s. None -> '-'."""
    if value is None:
        return "-"
    if value >= 1000:
        return f"{value / 1000:.1f}K {per}"
    if value >= 100:
        return f"{value:.0f} {per}"
    return f"{value:.1f} {per}"


def pct(fraction: float | None, digits: int = 0) -> str:
    """0.623 -> '62%'; None -> '-'."""
    if fraction is None:
        return "-"
    return f"{fraction * 100:.{digits}f}%"


def millis(value: float | None) -> str:
    """Latency in ms with adaptive precision: 2.4ms, 118ms, 1.23s."""
    if value is None:
        return "-"
    if value >= 1000:
        return f"{value / 1000:.2f}s"
    if value >= 100:
        return f"{value:.0f}ms"
    return f"{value:.1f}ms"


def duration(seconds: float | None) -> str:
    """Epoch-seconds length as a compact duration: 3h04m, 12m30s, 45s."""
    if seconds is None or seconds < 0:
        return "-"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, mins = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h{mins:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d{hours:02d}h"


def clock(ts: float | None = None) -> str:
    """Local HH:MM:SS for a timestamp (default now)."""
    import time

    return time.strftime("%H:%M:%S", time.localtime(ts if ts is not None else time.time()))
