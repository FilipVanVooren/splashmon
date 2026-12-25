"""HTTP source: URL normalization and real polling against a stub server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from splashmon.client import HttpSource, normalize_url

from .test_types import FULL_PAYLOAD


class _StubHandler(BaseHTTPRequestHandler):
    status_code = 200
    payload = None
    require_key = None

    def do_GET(self):  # noqa: N802
        if self.path != "/status":
            self.send_error(404)
            return
        if self.require_key and self.headers.get("Authorization") != f"Bearer {self.require_key}":
            self.send_response(401)
            self.end_headers()
            return
        body = json.dumps(self.payload).encode()
        self.send_response(self.status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence
        pass


@pytest.fixture
def stub_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def test_normalize_url():
    assert normalize_url("127.0.0.1:8000") == ("http://127.0.0.1:8000", "127.0.0.1:8000")
    assert normalize_url("http://host:9000/") == ("http://host:9000", "host:9000")
    assert normalize_url("https://host") == ("https://host", "host")
    with pytest.raises(ValueError):
        normalize_url("ftp://host")
    with pytest.raises(ValueError):
        normalize_url("unix:/tmp/splash.sock")


async def test_poll_parses_status(stub_server):
    port = stub_server.server_address[1]
    _StubHandler.status_code = 200
    _StubHandler.payload = FULL_PAYLOAD
    _StubHandler.require_key = None
    source = HttpSource([f"127.0.0.1:{port}"])
    try:
        snapshots = await source.poll()
    finally:
        await source.aclose()
    assert len(snapshots) == 1
    snap = snapshots[0]
    assert snap.online and snap.engine.ready
    assert snap.instance.model == "TestModel-Q4"
    assert len(snap.sessions) == 2


async def test_poll_requires_api_key(stub_server):
    port = stub_server.server_address[1]
    _StubHandler.payload = FULL_PAYLOAD
    _StubHandler.require_key = "secret"
    source = HttpSource([f"127.0.0.1:{port}"])  # no key
    try:
        (snap,) = await source.poll()
    finally:
        await source.aclose()
    assert not snap.online
    assert "unauthorized" in snap.error

    source = HttpSource([f"127.0.0.1:{port}"], api_key="secret")
    try:
        (snap,) = await source.poll()
    finally:
        await source.aclose()
    assert snap.online


async def test_poll_connection_refused_is_offline():
    # Port 1 on loopback: nothing listens there.
    source = HttpSource(["127.0.0.1:1"])
    try:
        (snap,) = await source.poll()
    finally:
        await source.aclose()
    assert not snap.online
    assert "refused" in snap.error or "unreachable" in snap.error


async def test_multi_server_poll(stub_server):
    port = stub_server.server_address[1]
    _StubHandler.payload = FULL_PAYLOAD
    _StubHandler.require_key = None
    source = HttpSource([f"127.0.0.1:{port}", f"127.0.0.1:{port}"])
    try:
        snapshots = await source.poll()
    finally:
        await source.aclose()
    assert len(snapshots) == 2
    assert source.server_count == 2
