"""History store: sparkline buffers and live-rate derivation."""

import copy

import pytest

from splashmon.history import HistoryStore
from splashmon.types import parse_status

from .test_types import FULL_PAYLOAD


def _snap(store_payload, url="http://x:8000", at=0.0):
    snap = parse_status(url, "x", copy.deepcopy(store_payload))
    snap.fetched_at = at
    return snap


def test_live_rates_from_counters():
    store = HistoryStore()
    store.observe_all([_snap(FULL_PAYLOAD, at=100.0)])

    bumped = copy.deepcopy(FULL_PAYLOAD)
    bumped["metrics"]["decode_output_tokens"] += 800
    bumped["metrics"]["prefill_input_tokens"] += 4_000
    rates = store.observe_all([_snap(bumped, at=102.0)])["http://x:8000"]
    assert rates.decode_tps == 400.0
    assert rates.prefill_tps == 2_000.0


def test_first_sample_has_no_delta_rate():
    store = HistoryStore()
    rates = store.observe_all([_snap(FULL_PAYLOAD, at=1.0)])["http://x:8000"]
    assert rates.decode_tps is None  # no baseline yet
    hist = store.history("http://x:8000")
    # …but the sparkline still records the engine's own average.
    assert list(hist.decode_spark) == [380.0]


def test_server_restart_resets_baseline():
    store = HistoryStore()
    store.observe_all([_snap(FULL_PAYLOAD, at=100.0)])
    # Totals go backwards => engine restarted; no bogus negative rate.
    restarted = copy.deepcopy(FULL_PAYLOAD)
    restarted["metrics"]["decode_output_tokens"] = 5
    rates = store.observe_all([_snap(restarted, at=102.0)])["http://x:8000"]
    assert rates.decode_tps is None
    # And the next delta works against the new baseline.
    later = copy.deepcopy(restarted)
    later["metrics"]["decode_output_tokens"] = 105
    rates = store.observe_all([_snap(later, at=104.0)])["http://x:8000"]
    assert rates.decode_tps == 50.0


def test_offline_snapshots_do_not_pollute_rates():
    store = HistoryStore()
    store.observe_all([_snap(FULL_PAYLOAD, at=100.0)])
    offline = _snap(FULL_PAYLOAD, at=102.0)
    offline.online = False
    offline.error = "connection refused"
    store.observe_all([offline])

    def bumped(extra: int, at: float):
        payload = copy.deepcopy(FULL_PAYLOAD)
        payload["metrics"]["decode_output_tokens"] += extra
        return _snap(payload, at=at)

    # Recovery tick re-baselines without computing a rate across the outage.
    rates = store.observe_all([bumped(200, 104.0)])["http://x:8000"]
    assert rates.decode_tps is None
    # The tick after that measures against the fresh baseline.
    rates = store.observe_all([bumped(400, 106.0)])["http://x:8000"]
    assert rates.decode_tps == 100.0
    assert store.history("http://x:8000").last_snapshot.online is True


def test_uptime_prefers_reported_started_at():
    store = HistoryStore()
    payload = copy.deepcopy(FULL_PAYLOAD)
    payload["instance"]["started_at"] = 1_750_000_000.0
    snap = _snap(payload, at=1_750_000_000.0)
    snap.fetched_at = 1_750_003_600.0
    store.observe_all([snap])
    hist = store.history("http://x:8000")
    assert hist.uptime_seconds(now=1_750_001_500.0) == pytest.approx(1_500.0)

    # A monotonic-clock value is rejected; uptime falls back to first-seen.
    other = HistoryStore()
    payload["instance"]["started_at"] = 3.0
    snap2 = _snap(payload, at=500.0)
    other.observe_all([snap2])
    hist2 = other.history("http://x:8000")
    assert hist2.uptime_seconds(now=510.0) == pytest.approx(10.0, abs=1.0)
