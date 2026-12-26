"""Web dashboard: payload shaping and the embedded HTTP endpoints."""

import asyncio
import json
import time
import urllib.error
import urllib.request

import pytest

from splashmon.demo import DemoSource
from splashmon.history import HistoryStore
from splashmon.types import parse_status
from splashmon.web import WebDashboard, build_payload, snapshot_payload


def _snapshot():
    server = DemoSource(count=1, seed=7).servers[0]
    return parse_status(server.url, server.label, server.payload())


def test_snapshot_payload_shape():
    snap = _snapshot()
    store = HistoryStore()
    store.observe_all([snap])
    data = snapshot_payload(snap, store, time.time())
    assert data["online"] is True
    assert data["label"] == snap.label
    assert "engine" in data and "queue" in data and "memory" in data
    assert data["queue"]["busy_lanes"] == snap.queue.busy_lanes
    # The demo feed populates active requests; check the row shape instead.
    assert isinstance(data["sessions"], list)
    for row in data["sessions"]:
        assert {"id", "phase", "priority", "age_ms"} <= set(row)
    # JSON-serializable end to end.
    json.dumps(data)


def test_build_payload_lists_servers():
    source = DemoSource(count=2, seed=1)
    snaps = asyncio.run(source.poll())
    store = HistoryStore()
    payload = build_payload(snaps, store, 2.0)
    assert len(payload["servers"]) == 2
    assert payload["interval"] == 2.0
    json.dumps(payload)


@pytest.fixture
def dashboard():
    dash = WebDashboard(lambda: DemoSource(count=2, seed=3), interval=0.25, port=0)
    url = dash.start()
    try:
        yield dash, url
    finally:
        dash.stop()


def _get(url: str):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read()


def test_dashboard_serves_page_and_api(dashboard):
    dash, url = dashboard
    status, ctype, body = _get(url)
    assert status == 200
    assert ctype.startswith("text/html")
    assert b"splashmon" in body

    status, ctype, body = _get(url + "api/snapshot")
    assert status == 200
    assert ctype == "application/json"
    data = json.loads(body)
    assert len(data["servers"]) == 2
    for srv in data["servers"]:
        assert srv["online"] is True
        json.dumps(srv)


def test_dashboard_unknown_path_404(dashboard):
    _, url = dashboard
    try:
        _get(url + "nope")
        assert False, "expected HTTP error"
    except urllib.error.HTTPError as exc:
        assert exc.code == 404


def test_dashboard_polls_and_stops_cleanly(dashboard):
    dash, url = dashboard
    # Give the poller a couple of cycles so sparks accumulate.
    deadline = time.time() + 5
    while time.time() < deadline:
        data = json.loads(_get(url + "api/snapshot")[2])
        if data["servers"][0]["spark_decode"]:
            break
        time.sleep(0.2)
    else:
        assert False, "dashboard never produced samples"
    dash.stop()  # idempotent-ish second stop must not raise
    dash.stop()
