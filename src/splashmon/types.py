"""Parse a Splash server's ``/status`` JSON into typed, display-ready snapshots.

The payload shape follows ``runtime/engine/Status.cpp`` (``runtimeStatusJson``)
plus the server-side additions in ``server/server.py`` (``instance``,
``http``, ``frontend``). Every lookup is defensive: a missing key yields
None/0 rather than raising, so an older or newer engine never crashes the
monitor.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

# Phases an active request can be in, in pipeline order (engine Phase enum).
ACTIVE_PHASES = (
    "queued",
    "waiting_resources",
    "waiting_prefix",
    "prefill",
    "decode",
    "waiting_mask",
)


def _dig(payload: Any, *path: str) -> Any:
    """Walk a nested dict; None as soon as a key is missing."""
    node = payload
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _num(payload: Any, *path: str) -> float | None:
    value = _dig(payload, *path)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _int(payload: Any, *path: str) -> int:
    value = _num(payload, *path)
    return int(value) if value is not None else 0


def _bool(payload: Any, *path: str) -> bool | None:
    value = _dig(payload, *path)
    return value if isinstance(value, bool) else None


def _opt_int(payload: Any, *path: str) -> int | None:
    """Optional integer field: None when missing, never int(None)."""
    value = _num(payload, *path)
    return int(value) if value is not None else None


def _str(payload: Any, *path: str) -> str | None:
    value = _dig(payload, *path)
    return value if isinstance(value, str) and value else None


@dataclass
class Session:
    """One entry of ``active_requests``: a request currently in flight."""

    id: str
    phase: str
    priority: str
    prompt_tokens: int
    prompt_processed: int
    generated_tokens: int
    max_new_tokens: int | None
    age_ms: float
    kv_mode: str | None = None

    @property
    def prefill_done(self) -> bool:
        return self.prompt_processed >= self.prompt_tokens > 0

    @property
    def short_id(self) -> str:
        return self.id[:8] if self.id else "?"


@dataclass
class EngineFacts:
    ready: bool = False
    pressure: str = "unknown"
    thermal: str = "unknown"
    # Engine-reported windowed averages (metrics.*_tokens_per_second).
    decode_tps: float | None = None
    prefill_tps: float | None = None
    # Cumulative counters, used to derive the live rate client-side.
    decode_tokens_total: int = 0
    prefill_tokens_total: int = 0
    draft_acceptance: float | None = None
    ttft_p50_ms: float | None = None
    ttft_p95_ms: float | None = None
    itl_p50_ms: float | None = None
    itl_p95_ms: float | None = None
    cycle_ms: float | None = None
    gpu_share: int | None = None
    max_context: int | None = None


@dataclass
class QueueFacts:
    queued: int = 0
    prefilling: int = 0
    decoding: int = 0
    waiting_prefix: int = 0
    waiting_resources: int = 0
    waiting_mask: int = 0
    admission_waiting: int = 0
    frontend_active: int = 0
    frontend_waiting: int = 0

    @property
    def busy_lanes(self) -> int:
        return self.prefilling + self.decoding


@dataclass
class MemoryFacts:
    metal_current: int | None = None
    metal_peak: int | None = None
    metal_allocated: int | None = None
    metal_healthy: bool | None = None
    metal_failure: str | None = None

    kv_block_tokens: int = 0
    kv_pages_allocated: int = 0
    kv_pages_active: int = 0
    kv_pages_cache: int = 0
    kv_pages_free: int = 0
    kv_active_bytes: int = 0
    kv_allocated_bytes: int = 0
    kv_reclaimable_bytes: int = 0

    state_entries: int = 0
    state_in_use: int = 0
    state_bytes: int = 0
    state_active_lanes: int = 0

    disk_used: int | None = None
    disk_limit: int | None = None
    disk_written_hour: int | None = None
    disk_written_day: int | None = None

    weights_released: bool | None = None
    weights_restoring: bool | None = None
    weights_idle_release_seconds: float | None = None

    gov_charged: int | None = None
    gov_limit: int | None = None
    gov_headroom: int | None = None
    gov_system_pressure: str | None = None

    @property
    def kv_used_fraction(self) -> float | None:
        if self.kv_pages_allocated:
            return self.kv_pages_active / self.kv_pages_allocated
        return None

    @property
    def kv_cached_fraction(self) -> float | None:
        if self.kv_pages_allocated:
            return self.kv_pages_cache / self.kv_pages_allocated
        return None


@dataclass
class Totals:
    submitted: int = 0
    completed: int = 0
    cancelled: int = 0
    timed_out: int = 0
    failed: int = 0


@dataclass
class CacheFacts:
    hit_rate: float | None = None
    token_hit_rate: float | None = None
    reused_tokens: int = 0
    prompt_tokens: int = 0


@dataclass
class Instance:
    model: str | None = None
    pid: int | None = None
    host: str | None = None
    port: int | None = None
    started_at: float | None = None  # epoch seconds, when plausible


@dataclass
class ServerSnapshot:
    """Everything splashmon knows about one server at one instant."""

    url: str
    label: str
    fetched_at: float
    online: bool = True
    error: str | None = None
    instance: Instance = field(default_factory=Instance)
    engine: EngineFacts = field(default_factory=EngineFacts)
    queue: QueueFacts = field(default_factory=QueueFacts)
    memory: MemoryFacts = field(default_factory=MemoryFacts)
    totals: Totals = field(default_factory=Totals)
    cache: CacheFacts = field(default_factory=CacheFacts)
    sessions: list[Session] = field(default_factory=list)
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def model(self) -> str | None:
        return self.instance.model

    def uptime_seconds(self, now: float | None = None) -> float | None:
        """Server uptime from ``instance.started_at`` when it looks like an
        epoch timestamp; None otherwise (the store falls back to first-seen)."""
        started = self.instance.started_at
        if started is None:
            return None
        # Reject monotonic-clock values and millisecond epochs heuristically.
        if not (1_000_000_000 < started < 100_000_000_000):
            return None
        now = now if now is not None else time.time()
        return max(0.0, now - started)


def parse_sessions(payload: dict) -> list[Session]:
    sessions: list[Session] = []
    for item in payload.get("active_requests") or []:
        if not isinstance(item, dict):
            continue
        max_new = item.get("max_new_tokens")
        sessions.append(
            Session(
                id=str(item.get("id", "")),
                phase=str(item.get("phase", "unknown")),
                priority=str(item.get("priority", "normal")),
                prompt_tokens=int(item.get("prompt_tokens") or 0),
                prompt_processed=int(item.get("prompt_processed") or 0),
                generated_tokens=int(item.get("generated_tokens") or 0),
                max_new_tokens=int(max_new) if isinstance(max_new, (int, float)) else None,
                age_ms=float(item.get("age_ms") or 0.0),
                kv_mode=item.get("kv_mode"),
            )
        )
    # Oldest first: the longest-running session stays on top of the table.
    sessions.sort(key=lambda s: -s.age_ms)
    return sessions


def parse_status(url: str, label: str, payload: dict) -> ServerSnapshot:
    """Build a ServerSnapshot from a decoded ``/status`` body."""
    metrics = payload.get("metrics") or {}
    kv = payload.get("kv") or {}
    state = payload.get("state") or {}
    disk = payload.get("disk") or {}
    scheduler = payload.get("scheduler") or {}
    governor = payload.get("memory_governor") or {}
    weights = payload.get("weights") or {}
    admission = payload.get("admission") or {}
    frontend = payload.get("frontend") or {}
    cache = payload.get("cache") or {}

    started = _num(payload, "instance", "started_at")
    pid = _num(payload, "instance", "pid")

    snapshot = ServerSnapshot(
        url=url,
        label=label,
        fetched_at=time.time(),
        instance=Instance(
            model=_str(payload, "instance", "model"),
            pid=int(pid) if pid is not None else None,
            host=_str(payload, "instance", "host"),
            port=_opt_int(payload, "instance", "port"),
            started_at=started,
        ),
        engine=EngineFacts(
            ready=bool(payload.get("ready")),
            pressure=str(payload.get("memory_pressure") or "unknown"),
            thermal=str(payload.get("thermal_state") or "unknown"),
            decode_tps=_num(metrics, "decode_tokens_per_second"),
            prefill_tps=_num(metrics, "prefill_tokens_per_second"),
            decode_tokens_total=_int(metrics, "decode_output_tokens"),
            prefill_tokens_total=_int(metrics, "prefill_input_tokens"),
            draft_acceptance=_num(metrics, "draft_acceptance_rate"),
            ttft_p50_ms=_num(metrics, "ttft_ms", "p50"),
            ttft_p95_ms=_num(metrics, "ttft_ms", "p95"),
            itl_p50_ms=_num(metrics, "itl_ms", "p50"),
            itl_p95_ms=_num(metrics, "itl_ms", "p95"),
            cycle_ms=_num(metrics, "decode_cycle_ms"),
            gpu_share=_opt_int(payload, "gpu_share", "percent"),
            max_context=_opt_int(payload, "maximum_context_tokens"),
        ),
        queue=QueueFacts(
            queued=_int(scheduler, "queued"),
            prefilling=_int(scheduler, "prefilling"),
            decoding=_int(scheduler, "decoding"),
            waiting_prefix=_int(scheduler, "waiting_prefix"),
            waiting_resources=_int(scheduler, "waiting_resources"),
            waiting_mask=_int(scheduler, "waiting_mask"),
            admission_waiting=_int(admission, "waiting"),
            frontend_active=_int(frontend, "active"),
            frontend_waiting=_int(frontend, "waiting"),
        ),
        memory=MemoryFacts(
            metal_current=_opt_int(payload, "memory_actual", "current_bytes"),
            metal_peak=_opt_int(payload, "memory_actual", "peak_bytes"),
            metal_allocated=_opt_int(payload, "memory_actual", "allocated_bytes"),
            metal_healthy=_bool(payload, "metal", "healthy"),
            metal_failure=_str(payload, "metal", "failure_reason"),
            kv_block_tokens=_int(kv, "block_tokens"),
            kv_pages_allocated=_int(kv, "pages_allocated"),
            kv_pages_active=_int(kv, "pages_active"),
            kv_pages_cache=_int(kv, "pages_cache"),
            kv_pages_free=_int(kv, "pages_free"),
            kv_active_bytes=_int(kv, "active_bytes"),
            kv_allocated_bytes=_int(kv, "allocated_bytes"),
            kv_reclaimable_bytes=_int(kv, "reclaimable_bytes"),
            state_entries=_int(state, "entries"),
            state_in_use=_int(state, "in_use"),
            state_bytes=_int(state, "bytes"),
            state_active_lanes=_int(state, "active_lanes"),
            disk_used=_opt_int(disk, "used_bytes"),
            disk_limit=_opt_int(disk, "limit_bytes"),
            disk_written_hour=_opt_int(disk, "written_last_hour_bytes"),
            disk_written_day=_opt_int(disk, "written_last_day_bytes"),
            weights_released=_bool(weights, "released"),
            weights_restoring=_bool(weights, "restoring"),
            weights_idle_release_seconds=_num(weights, "idle_release_seconds"),
            gov_charged=_opt_int(governor, "charged_bytes"),
            gov_limit=_opt_int(governor, "limit_bytes"),
            gov_headroom=_opt_int(governor, "headroom_bytes"),
            gov_system_pressure=_str(governor, "system_pressure"),
        ),
        totals=Totals(
            submitted=_int(payload, "requests", "submitted"),
            completed=_int(payload, "requests", "completed"),
            cancelled=_int(payload, "requests", "cancelled"),
            timed_out=_int(payload, "requests", "timed_out"),
            failed=_int(payload, "requests", "failed"),
        ),
        cache=CacheFacts(
            hit_rate=_num(cache, "hit_rate"),
            token_hit_rate=_num(cache, "token_hit_rate"),
            reused_tokens=_int(cache, "reused_tokens"),
            prompt_tokens=_int(cache, "prompt_tokens"),
        ),
        sessions=parse_sessions(payload),
        raw=payload,
    )
    return snapshot
