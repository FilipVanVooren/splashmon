"""Per-server sample history: sparkline buffers and client-side live rates.

The engine reports windowed average tokens/second in ``/status``; splashmon
additionally derives the *live* rate by differencing the cumulative token
counters between polls, which reacts within one poll interval instead of
waiting for the engine's window to turn over.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from .types import ServerSnapshot

HISTORY = 120  # samples kept per server (~4 minutes at the default 2 s poll)


@dataclass
class LiveRates:
    decode_tps: float | None = None
    prefill_tps: float | None = None


@dataclass
class ServerHistory:
    url: str
    label: str
    decode_spark: deque = field(default_factory=lambda: deque(maxlen=HISTORY))
    prefill_spark: deque = field(default_factory=lambda: deque(maxlen=HISTORY))
    last_snapshot: ServerSnapshot | None = None
    first_seen: float = 0.0
    # Baseline for client-side rate derivation.
    _prev_decode_total: int | None = None
    _prev_prefill_total: int = 0
    _prev_ts: float | None = None
    _prev_online: bool = False

    def observe(self, snapshot: ServerSnapshot) -> LiveRates:
        """Record one snapshot; return the live rates derived from it."""
        if not self.first_seen:
            self.first_seen = snapshot.fetched_at

        rates = LiveRates()
        if snapshot.online:
            dt = None
            if self._prev_ts is not None and self._prev_online:
                dt = snapshot.fetched_at - self._prev_ts
            totals_reset = (
                self._prev_decode_total is not None
                and snapshot.engine.decode_tokens_total < self._prev_decode_total
            )
            if dt is not None and dt > 0 and not totals_reset:
                d_decode = snapshot.engine.decode_tokens_total - (self._prev_decode_total or 0)
                d_prefill = snapshot.engine.prefill_tokens_total - self._prev_prefill_total
                if d_decode >= 0:
                    rates.decode_tps = d_decode / dt
                if d_prefill >= 0:
                    rates.prefill_tps = d_prefill / dt
            # Prefer the delta; fall back to the engine's own average.
            shown_decode = rates.decode_tps if rates.decode_tps is not None else snapshot.engine.decode_tps
            shown_prefill = rates.prefill_tps if rates.prefill_tps is not None else snapshot.engine.prefill_tps
            self.decode_spark.append(shown_decode or 0.0)
            self.prefill_spark.append(shown_prefill or 0.0)
            self._prev_decode_total = snapshot.engine.decode_tokens_total
            self._prev_prefill_total = snapshot.engine.prefill_tokens_total
            self._prev_ts = snapshot.fetched_at

        self._prev_online = snapshot.online
        self.last_snapshot = snapshot
        self.label = snapshot.label
        return rates

    @property
    def latest_decode_tps(self) -> float | None:
        if self.decode_spark:
            return self.decode_spark[-1]
        if self.last_snapshot is not None and self.last_snapshot.online:
            return self.last_snapshot.engine.decode_tps
        return None

    @property
    def latest_prefill_tps(self) -> float | None:
        if self.prefill_spark:
            return self.prefill_spark[-1]
        if self.last_snapshot is not None and self.last_snapshot.online:
            return self.last_snapshot.engine.prefill_tps
        return None

    def uptime_seconds(self, now: float) -> float | None:
        snap = self.last_snapshot
        if snap is None:
            return None
        reported = snap.uptime_seconds(now)
        if reported is not None:
            return reported
        return max(0.0, now - self.first_seen) if self.first_seen else None


class HistoryStore:
    """All servers' histories, keyed by URL."""

    def __init__(self) -> None:
        self._histories: dict[str, ServerHistory] = {}

    def history(self, url: str, label: str = "") -> ServerHistory:
        hist = self._histories.get(url)
        if hist is None:
            hist = ServerHistory(url=url, label=label)
            self._histories[url] = hist
        return hist

    def observe_all(self, snapshots: list[ServerSnapshot]) -> dict[str, LiveRates]:
        out: dict[str, LiveRates] = {}
        for snap in snapshots:
            out[snap.url] = self.history(snap.url, snap.label).observe(snap)
        return out

    def urls(self) -> list[str]:
        return list(self._histories)

    def all_histories(self) -> dict[str, ServerHistory]:
        return dict(self._histories)
