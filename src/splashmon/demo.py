"""A fake Splash feed for development, demos and tests.

DemoSource simulates one or more servers and emits raw ``/status``-shaped
payloads that go through the very same parser as live data, so the demo
exercises the real code path end to end.
"""

from __future__ import annotations

import math
import random
import time
import uuid

from .types import ServerSnapshot, parse_status

_MODELS = [
    ("Qwen4-35B-A3B-UD-Q4_K_XL", 396.0, 7_400.0),
    ("Gemma3-27B-it-Q4_K_M", 148.0, 5_200.0),
    ("Splendor-30B-A3B-Q4", 285.0, 6_800.0),
]


class _DemoSession:
    __slots__ = (
        "id", "phase", "priority", "prompt_tokens", "prompt_processed",
        "generated_tokens", "max_new_tokens", "born", "lane_speed",
    )

    def __init__(self, now: float, rng: random.Random):
        self.id = uuid.UUID(int=rng.getrandbits(128)).hex
        self.phase = "queued"
        self.priority = rng.choices(("foreground", "normal", "background"), weights=(2, 6, 2))[0]
        self.prompt_tokens = rng.choice((768, 1_536, 3_072, 8_192, 16_384, 32_768))
        self.prompt_processed = 0
        self.generated_tokens = 0
        self.max_new_tokens = rng.choice((256, 512, 1_024, 2_048, 4_096))
        self.born = now
        self.lane_speed = rng.uniform(0.7, 1.3)

    def to_json(self, now: float) -> dict:
        return {
            "id": self.id,
            "phase": self.phase,
            "priority": self.priority,
            "prompt_tokens": self.prompt_tokens,
            "prompt_processed": self.prompt_processed,
            "generated_tokens": self.generated_tokens,
            "max_new_tokens": self.max_new_tokens,
            "age_ms": (now - self.born) * 1000.0,
            "kv_mode": "resident",
        }


class _DemoServer:
    def __init__(self, index: int, seed: int | None = None):
        base = seed if seed is not None else 12345
        rng = self.rng = random.Random(base * 1000 + index)
        self.index = index
        model, self.decode_capacity, self.prefill_capacity = _MODELS[index % len(_MODELS)]
        self.model = model
        self.url = f"demo://{model.split('-')[0].lower()}-{index}"
        self.label = f"demo-{chr(ord('a') + index)}"
        self.pid = 40_000 + index * 137
        self.started_at = time.time() - rng.uniform(20 * 60, 5 * 3600)
        self.sessions: list[_DemoSession] = []
        self.completed = rng.randint(20, 400)
        self.submitted = self.completed + rng.randint(0, 6)
        self.cancelled = rng.randint(0, 3)
        self.timed_out = 0
        self.failed = rng.choice((0, 0, 0, 1))
        self.decode_tokens_total = int(self.completed * rng.uniform(400, 1_400))
        self.prefill_tokens_total = int(self.decode_tokens_total * rng.uniform(2, 6))
        self.kv_pages_allocated = rng.choice((10_240, 20_480, 40_960))
        self.kv_cache_fraction = rng.uniform(0.15, 0.35)
        self.metal_base = rng.uniform(18e9, 26e9)
        self.metal_peak = self.metal_base
        self.disk_used = rng.uniform(2e9, 30e9)
        self.disk_limit = 64e9
        self.last_poll = time.monotonic()
        self._wave_phase = rng.uniform(0, math.tau)
        # Seed a little activity so the first paint is not empty.
        for _ in range(rng.randint(1, 3)):
            session = _DemoSession(time.time(), rng)
            session.phase = rng.choice(("prefill", "decode", "decode"))
            if session.phase == "prefill":
                session.prompt_processed = int(session.prompt_tokens * rng.uniform(0.1, 0.8))
            else:
                session.prompt_processed = session.prompt_tokens
                session.generated_tokens = int(rng.uniform(16, session.max_new_tokens * 0.6))
            self.sessions.append(session)

    # -- simulation ---------------------------------------------------------

    def _spawn(self, rng: random.Random, now: float) -> None:
        if len(self.sessions) < 8 and rng.random() < 0.45:
            self.sessions.append(_DemoSession(now, rng))
            self.submitted += 1

    def _step(self, dt: float) -> None:
        """Advance the simulation by dt seconds of wall-clock serving."""
        rng = self.rng
        now = time.time()
        self._spawn(rng, now)

        prefilling = [s for s in self.sessions if s.phase == "prefill"]
        decoding = [s for s in self.sessions if s.phase == "decode"]
        queued = [s for s in self.sessions if s.phase == "queued"]

        prefilled_now = 0
        if prefilling:
            per = self.prefill_capacity * rng.uniform(0.9, 1.1) / len(prefilling)
            for session in prefilling:
                target = min(session.prompt_tokens, session.prompt_processed + per * dt * session.lane_speed)
                prefilled_now += int(target) - session.prompt_processed
                session.prompt_processed = int(target)
                if session.prompt_processed >= session.prompt_tokens:
                    session.phase = "decode"

        produced = 0
        if decoding:
            lanes = min(len(decoding), 4)
            per = self.decode_capacity * rng.uniform(0.92, 1.08) / lanes
            for session in decoding:
                gain = per * dt * session.lane_speed
                whole = int(gain)
                if rng.random() < gain - whole:
                    whole += 1
                session.generated_tokens += whole
                produced += whole
                if session.generated_tokens >= session.max_new_tokens:
                    session.phase = "completed"
                    self.completed += 1

        # Queued requests get admitted as lanes free up (max 4 concurrent).
        while queued and len(prefilling) + len(decoding) < 4:
            session = queued.pop(0)
            session.phase = "prefill"
            prefilling.append(session)

        self.sessions = [s for s in self.sessions if s.phase != "completed"]
        self.decode_tokens_total += produced
        self.prefill_tokens_total += int(prefilled_now)

        # KV pages and Metal memory follow the workload.
        block = 128
        active_tokens = sum(s.prompt_processed + s.generated_tokens for s in self.sessions)
        active_pages = math.ceil(active_tokens / block) if active_tokens else 0
        self.kv_active_pages = min(active_pages, self.kv_pages_allocated)
        wave = 0.5 + 0.5 * math.sin(now / 45.0 + self._wave_phase)
        self.kv_cache_pages = int(self.kv_pages_allocated * self.kv_cache_fraction * (0.7 + 0.3 * wave))
        load = min(1.0, (active_pages + 512) / self.kv_pages_allocated)
        metal = self.metal_base + load * rng.uniform(6e9, 12e9)
        self.metal_current = metal
        self.metal_peak = max(self.metal_peak, metal)
        self.disk_used += produced * 0.02

        self.live_decode_tps = produced / dt if dt > 0 else self.decode_capacity
        self.live_prefill_tps = prefilled_now / dt if dt > 0 else 0.0

    def payload(self) -> dict:
        """One raw /status body, advancing the simulation since the last call."""
        dt = max(0.05, min(10.0, time.monotonic() - self.last_poll))
        self.last_poll = time.monotonic()
        self._step(dt)

        rng = self.rng
        now = time.time()
        sessions = self.sessions
        queued = sum(1 for s in sessions if s.phase == "queued")
        prefilling = sum(1 for s in sessions if s.phase == "prefill")
        decoding = sum(1 for s in sessions if s.phase == "decode")
        ttft = rng.uniform(70, 160) + queued * 45 + prefilling * 30
        itl = rng.uniform(1.8, 3.6) + (0.6 if decoding > 2 else 0.0)
        page = 128
        allocated = self.kv_pages_allocated
        active = getattr(self, "kv_active_pages", 0)
        cached = getattr(self, "kv_cache_pages", 0)
        free = max(0, allocated - active - cached)
        metal_current = getattr(self, "metal_current", self.metal_base)
        metal_peak = getattr(self, "metal_peak", metal_current)
        gov_charged = int(metal_current * 1.15)
        gov_limit = int(metal_current * 1.6)

        return {
            "schema_version": 7,
            "ready": True,
            "maximum_context_tokens": 131_072,
            "memory_pressure": "nominal",
            "thermal_state": "nominal",
            "admission": {"waiting": 0, "waiting_memory": 0, "waiting_concurrency": queued},
            "gpu_share": {"percent": 90, "paused_ms": 0},
            "memory_actual": {
                "allocated_bytes": int(metal_current),
                "current_bytes": int(metal_current),
                "peak_bytes": int(metal_peak),
            },
            "memory_governor": {
                "limit_bytes": gov_limit,
                "charged_bytes": gov_charged,
                "headroom_bytes": gov_limit - gov_charged,
                "system_pressure": "normal",
            },
            "weights": {
                "idle_release_seconds": 300,
                "released": False,
                "restoring": False,
                "restores": 1,
                "restore_failures": 0,
            },
            "kv": {
                "block_tokens": page,
                "pages_allocated": allocated,
                "pages_active": active,
                "extents_active": max(1, active // 64),
                "active_bytes": active * page * 2048,
                "pages_cache": cached,
                "pages_free": free,
                "allocated_bytes": allocated * page * 2048,
                "reclaimable_bytes": cached * page * 2048,
            },
            "state": {
                "entries": len({s.id[:4] for s in sessions}) + 12,
                "pinned": 2,
                "in_use": decoding,
                "bytes": decoding * 48 * 1024 * 1024,
                "active_lanes": decoding,
            },
            "disk": {
                "used_bytes": int(self.disk_used),
                "limit_bytes": int(self.disk_limit),
                "capacity_bytes": int(self.disk_limit * 4),
                "written_last_hour_bytes": int(self.disk_used * 0.01),
                "written_last_day_bytes": int(self.disk_used * 0.2),
            },
            "cache": {
                "hit_rate": rng.uniform(0.55, 0.92),
                "token_hit_rate": rng.uniform(0.4, 0.85),
                "reused_tokens": int(self.prefill_tokens_total * 0.6),
                "prompt_tokens": self.prefill_tokens_total,
            },
            "scheduler": {
                "queued": queued,
                "waiting_resources": 0,
                "waiting_prefix": 0,
                "prefilling": prefilling,
                "decoding": decoding,
                "waiting_mask": 0,
                "prefill_batches": 100 + prefilling,
                "decode_batches": 500 + decoding,
            },
            "active_requests": [s.to_json(now) for s in sessions],
            "requests": {
                "submitted": self.submitted,
                "completed": self.completed,
                "cancelled": self.cancelled,
                "timed_out": self.timed_out,
                "failed": self.failed,
            },
            "metrics": {
                "ttft_ms": {"p50": ttft, "p95": ttft * 2.1, "samples": self.completed},
                "itl_ms": {"p50": itl, "p95": itl * 2.4, "samples": self.decode_tokens_total},
                "prefill_input_tokens": self.prefill_tokens_total,
                "prefill_wall_ms": self.prefill_tokens_total / self.prefill_capacity * 1000,
                "prefill_tokens_per_second": self.live_prefill_tps,
                "decode_output_tokens": self.decode_tokens_total,
                "decode_wall_ms": (now - self.started_at) * 1000,
                "decode_cycle_ms": 1000.0 / max(1.0, self.live_decode_tps),
                "decode_tokens_per_second": self.live_decode_tps,
                "drafted_tokens": int(self.decode_tokens_total * 2.4),
                "accepted_draft_tokens": int(self.decode_tokens_total * 2.1),
                "draft_acceptance_rate": rng.uniform(0.78, 0.93),
                "capacity_failures": 0,
                "metal_failures": 0,
            },
            "metal": {"healthy": True, "failure_reason": "", "pipelines_created_while_serving": 0},
            "frontend": {"preparation_capacity": 8, "active": min(2, len(sessions)), "waiting": 0},
            "instance": {
                "id": f"demo-{self.index}",
                "pid": self.pid,
                "model": self.model,
                "host": "127.0.0.1",
                "port": 8000 + self.index,
                "started_at": self.started_at,
            },
        }


class DemoSource:
    """Poll-free source producing N simulated servers."""

    def __init__(self, count: int = 2, seed: int | None = None):
        self.servers = [_DemoServer(i, seed) for i in range(count)]
        self.server_count = count

    async def poll(self) -> list[ServerSnapshot]:
        return [parse_status(server.url, server.label, server.payload()) for server in self.servers]

    async def aclose(self) -> None:
        return None
