"""Parsing of /status payloads into ServerSnapshots."""

import copy

import pytest

from splashmon.types import parse_status

# A trimmed but shape-faithful /status body (fields per runtime/engine/Status.cpp).
FULL_PAYLOAD = {
    "schema_version": 7,
    "ready": True,
    "maximum_context_tokens": 131_072,
    "memory_pressure": "nominal",
    "thermal_state": "fair",
    "admission": {"waiting": 2, "waiting_memory": 1, "waiting_concurrency": 1},
    "gpu_share": {"percent": 90, "paused_ms": 0},
    "memory_actual": {
        "allocated_bytes": 29_000_000_000,
        "current_bytes": 31_000_000_000,
        "peak_bytes": 34_000_000_000,
    },
    "memory_governor": {
        "limit_bytes": 40_000_000_000,
        "charged_bytes": 35_000_000_000,
        "headroom_bytes": 5_000_000_000,
        "system_pressure": "normal",
    },
    "weights": {"idle_release_seconds": 300, "released": False, "restoring": False},
    "kv": {
        "block_tokens": 128,
        "pages_allocated": 1_000,
        "pages_active": 600,
        "extents_active": 10,
        "active_bytes": 600 * 128 * 2048,
        "pages_cache": 200,
        "pages_free": 200,
        "allocated_bytes": 1_000 * 128 * 2048,
        "reclaimable_bytes": 200 * 128 * 2048,
    },
    "state": {"entries": 5, "pinned": 1, "in_use": 2, "bytes": 100, "active_lanes": 2},
    "disk": {
        "used_bytes": 12_000_000_000,
        "limit_bytes": 64_000_000_000,
        "written_last_hour_bytes": 1000,
        "written_last_day_bytes": 20_000,
    },
    "cache": {"hit_rate": 0.7, "token_hit_rate": 0.5, "reused_tokens": 10, "prompt_tokens": 20},
    "scheduler": {
        "queued": 1,
        "waiting_resources": 0,
        "waiting_prefix": 0,
        "prefilling": 1,
        "decoding": 2,
        "waiting_mask": 0,
    },
    "active_requests": [
        {
            "id": "abcd1234ffff0000",
            "phase": "decode",
            "priority": "foreground",
            "prompt_tokens": 100,
            "prompt_processed": 100,
            "generated_tokens": 50,
            "max_new_tokens": 512,
            "age_ms": 1_500.0,
            "kv_mode": "resident",
        },
        {
            "id": "9999abcd0000ffff",
            "phase": "queued",
            "priority": "normal",
            "prompt_tokens": 8_192,
            "prompt_processed": 0,
            "generated_tokens": 0,
            "max_new_tokens": None,
            "age_ms": 200.0,
        },
    ],
    "requests": {"submitted": 10, "completed": 8, "cancelled": 1, "timed_out": 0, "failed": 1},
    "metrics": {
        "ttft_ms": {"p50": 120.0, "p95": 300.0, "samples": 8},
        "itl_ms": {"p50": 2.4, "p95": 6.0, "samples": 1_000},
        "prefill_input_tokens": 5_000,
        "prefill_wall_ms": 700.0,
        "prefill_tokens_per_second": 7_000.0,
        "decode_output_tokens": 1_000,
        "decode_wall_ms": 2_600.0,
        "decode_cycle_ms": 2.5,
        "decode_tokens_per_second": 380.0,
        "draft_acceptance_rate": 0.87,
        "capacity_failures": 0,
        "metal_failures": 0,
    },
    "metal": {"healthy": True, "failure_reason": "", "pipelines_created_while_serving": 0},
    "frontend": {"preparation_capacity": 8, "active": 1, "waiting": 0},
    "instance": {
        "id": "test",
        "pid": 123,
        "model": "TestModel-Q4",
        "host": "127.0.0.1",
        "port": 8000,
        "started_at": 1_750_000_000.0,
    },
}


@pytest.fixture
def snapshot():
    return parse_status("http://test:8000", "test:8000", copy.deepcopy(FULL_PAYLOAD))


def test_engine_facts(snapshot):
    engine = snapshot.engine
    assert engine.ready is True
    assert engine.thermal == "fair"
    assert engine.pressure == "nominal"
    assert engine.decode_tps == 380.0
    assert engine.prefill_tps == 7_000.0
    assert engine.decode_tokens_total == 1_000
    assert engine.draft_acceptance == 0.87
    assert engine.ttft_p50_ms == 120.0
    assert engine.gpu_share == 90
    assert engine.max_context == 131_072


def test_queue_and_totals(snapshot):
    assert snapshot.queue.queued == 1
    assert snapshot.queue.decoding == 2
    assert snapshot.queue.busy_lanes == 3
    assert snapshot.queue.admission_waiting == 2
    assert snapshot.totals.completed == 8
    assert snapshot.totals.failed == 1


def test_sessions(snapshot):
    assert len(snapshot.sessions) == 2
    # Sorted oldest first.
    assert snapshot.sessions[0].phase == "decode"
    assert snapshot.sessions[0].short_id == "abcd1234"
    assert snapshot.sessions[0].prefill_done is True
    queued = snapshot.sessions[1]
    assert queued.phase == "queued"
    assert queued.max_new_tokens is None
    assert queued.prefill_done is False


def test_memory(snapshot):
    mem = snapshot.memory
    assert mem.metal_current == 31_000_000_000
    assert mem.kv_pages_allocated == 1_000
    assert mem.kv_used_fraction == pytest.approx(0.6)
    assert mem.kv_cached_fraction == pytest.approx(0.2)
    assert mem.state_in_use == 2
    assert mem.disk_limit == 64_000_000_000
    assert mem.weights_released is False
    assert mem.gov_charged == 35_000_000_000


def test_instance_and_uptime(snapshot):
    assert snapshot.instance.model == "TestModel-Q4"
    assert snapshot.instance.pid == 123
    uptime = snapshot.uptime_seconds(now=1_750_000_000 + 3_600)
    assert uptime == pytest.approx(3_600)
    # A monotonic-clock started_at must be rejected, not produce nonsense.
    snapshot.instance.started_at = 12.5
    assert snapshot.uptime_seconds() is None


def test_empty_payload_does_not_raise():
    snap = parse_status("http://x", "x", {})
    assert snap.online is True
    assert snap.engine.ready is False
    assert snap.engine.decode_tps is None
    assert snap.sessions == []
    assert snap.totals.submitted == 0


def test_partial_payload(snapshot):
    # Remove whole sections; defaults must fill in.
    for key in ("kv", "state", "disk", "metrics", "scheduler", "memory_governor"):
        snapshot.raw.pop(key, None)
    again = parse_status(snapshot.url, snapshot.label, snapshot.raw)
    assert again.memory.kv_pages_allocated == 0
    assert again.memory.kv_used_fraction is None
    assert again.engine.decode_tps is None
    assert again.queue.queued == 0
