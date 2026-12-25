"""Sources that produce ServerSnapshots: a live HTTP poller and the demo feed."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from .types import ServerSnapshot, parse_status

_STATUS_PATH = "/status"
_TIMEOUT = httpx.Timeout(8.0, connect=4.0)


def normalize_url(raw: str) -> tuple[str, str]:
    """'127.0.0.1:8000' / 'http://host:8000/' -> ('http://host:8000', 'host:8000').

    Accepts bare host:port, adds http:// when no scheme is given, and strips
    any path (Splash serves /status at the root only).
    """
    text = raw.strip()
    if text.startswith("unix:"):
        raise ValueError("unix socket URLs are not supported yet (use splashmon --help)")
    if "://" not in text:
        text = "http://" + text
    parts = urlsplit(text)
    if not parts.hostname:
        raise ValueError(f"cannot understand server URL: {raw!r}")
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"unsupported scheme in server URL: {raw!r} (unix sockets are not supported yet)")
    netloc = parts.netloc
    base = f"{parts.scheme}://{netloc}"
    return base, netloc


@dataclass
class FetchOutcome:
    snapshot: ServerSnapshot | None
    error: str | None = None


class HttpSource:
    """Polls ``/status`` on every configured server concurrently."""

    def __init__(self, urls: list[str], api_key: str | None = None):
        self.targets = [normalize_url(u) for u in urls]
        self.server_count = len(self.targets)
        self.api_key = api_key or None
        self._client: httpx.AsyncClient | None = None

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            headers = {}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            self._client = httpx.AsyncClient(
                timeout=_TIMEOUT, headers=headers, follow_redirects=False
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    async def poll(self) -> list[ServerSnapshot]:
        client = await self._ensure_client()

        async def one(url: str, label: str) -> ServerSnapshot:
            try:
                response = await client.get(url + _STATUS_PATH)
            except httpx.HTTPError as exc:
                return _offline(url, label, _describe_connection_error(exc))
            if response.status_code in (401, 403):
                return _offline(url, label, "unauthorized (set --api-key / SPLASH_API_KEY)")
            if response.status_code == 503:
                return _offline(url, label, "starting up")
            if response.status_code != 200:
                return _offline(url, label, f"HTTP {response.status_code}")
            try:
                payload = response.json()
            except ValueError:
                return _offline(url, label, "invalid JSON from /status")
            if not isinstance(payload, dict):
                return _offline(url, label, "unexpected /status payload")
            return parse_status(url, label, payload)

        return list(await asyncio.gather(*(one(u, l) for u, l in self.targets)))


def _describe_connection_error(exc: Exception) -> str:
    if isinstance(exc, httpx.ConnectError):
        text = str(exc).lower()
        if "refused" in text or "connect" in text:
            return "connection refused — is splash serve running?"
        return "unreachable"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    return exc.__class__.__name__.lower().replace("error", "") or "error"


def _offline(url: str, label: str, error: str) -> ServerSnapshot:
    return ServerSnapshot(url=url, label=label, fetched_at=time.time(), online=False, error=error)


class Source:
    """Interface implemented by HttpSource and DemoSource."""

    async def poll(self) -> list[ServerSnapshot]:  # pragma: no cover - interface
        raise NotImplementedError

    async def aclose(self) -> None:  # pragma: no cover - interface
        return None
