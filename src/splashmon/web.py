"""Optional single-page web dashboard for splashmon.

Stdlib-only: a tiny threaded HTTP server serves one self-contained HTML page
and a ``/api/snapshot`` JSON endpoint. The dashboard polls its own Source on a
background thread (with its own event loop), so it never touches the TUI's
httpx client or history.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

from .history import HistoryStore
from .types import ServerSnapshot

DEFAULT_PORT = 8765


# --------------------------------------------------------------------------
# Payload shaping
# --------------------------------------------------------------------------


def _session_row(session) -> dict:
    return {
        "id": session.short_id,
        "phase": session.phase,
        "priority": session.priority,
        "prompt_tokens": session.prompt_tokens,
        "prompt_processed": session.prompt_processed,
        "generated_tokens": session.generated_tokens,
        "max_new_tokens": session.max_new_tokens,
        "age_ms": round(session.age_ms, 1),
    }


def snapshot_payload(snap: ServerSnapshot, store: HistoryStore, now: float) -> dict:
    """One server, flattened into JSON-friendly primitives."""
    hist = store.history(snap.url, snap.label)
    engine = snap.engine
    memory = snap.memory
    data: dict = {
        "url": snap.url,
        "label": snap.label,
        "online": snap.online,
        "error": snap.error,
        "model": snap.model,
        "uptime_s": hist.uptime_seconds(now),
        "decode_tps": hist.latest_decode_tps,
        "prefill_tps": hist.latest_prefill_tps,
        "spark_decode": list(hist.decode_spark),
        "spark_prefill": list(hist.prefill_spark),
        "engine": {
            "ready": engine.ready,
            "pressure": engine.pressure,
            "thermal": engine.thermal,
            "decode_tps": engine.decode_tps,
            "prefill_tps": engine.prefill_tps,
            "ttft_p50_ms": engine.ttft_p50_ms,
            "ttft_p95_ms": engine.ttft_p95_ms,
            "itl_p50_ms": engine.itl_p50_ms,
            "itl_p95_ms": engine.itl_p95_ms,
            "draft_acceptance": engine.draft_acceptance,
            "cycle_ms": engine.cycle_ms,
            "gpu_share": engine.gpu_share,
            "max_context": engine.max_context,
        },
        "queue": asdict(snap.queue) | {"busy_lanes": snap.queue.busy_lanes},
        "memory": asdict(memory)
        | {
            "kv_used_fraction": memory.kv_used_fraction,
            "kv_cached_fraction": memory.kv_cached_fraction,
        },
        "totals": asdict(snap.totals),
        "cache": asdict(snap.cache),
        "sessions": [_session_row(s) for s in snap.sessions],
    }
    return data


def build_payload(
    snapshots: list[ServerSnapshot], store: HistoryStore, interval: float
) -> dict:
    now = time.time()
    return {
        "ts": now,
        "interval": interval,
        "servers": [snapshot_payload(s, store, now) for s in snapshots],
    }


# --------------------------------------------------------------------------
# HTTP layer
# --------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802 - stdlib naming
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", PAGE_HTML.encode())
        elif path == "/api/snapshot":
            body = self.server.dashboard.snapshot_json()  # type: ignore[attr-defined]
            self._send(200, "application/json", body)
        else:
            self._send(404, "text/plain", b"not found")

    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # silence access log
        return


class WebDashboard:
    """Embedded single-page dashboard. Run alongside the TUI via --web.

    Usage::

        dash = WebDashboard(lambda: HttpSource(urls), interval=2.0)
        url = dash.start()   # raises OSError if the port is taken
        ...
        dash.stop()
    """

    def __init__(
        self,
        make_source: Callable[[], object],
        interval: float = 2.0,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
    ):
        self._make_source = make_source
        self._interval = max(0.25, interval)
        self._host = host
        self._port = port
        self._store = HistoryStore()
        self._lock = threading.Lock()
        self._payload: dict = {"ts": 0.0, "interval": self._interval, "servers": []}
        self._stop = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._http_thread: threading.Thread | None = None
        self._poll_thread: threading.Thread | None = None
        self._source = None

    @property
    def bound_port(self) -> int:
        return self._port if self._server is None else self._server.server_address[1]

    @property
    def url(self) -> str:
        host = self._host
        shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
        return f"http://{shown}:{self.bound_port}/"

    def start(self) -> str:
        """Bind and launch; returns the dashboard URL. Raises OSError on failure."""
        self._server = ThreadingHTTPServer((self._host, self._port), _Handler)
        self._server.daemon_threads = True
        self._server.dashboard = self  # type: ignore[attr-defined]
        self._http_thread = threading.Thread(
            target=self._server.serve_forever, name="splashmon-web-http", daemon=True
        )
        self._poll_thread = threading.Thread(
            target=self._poll_main, name="splashmon-web-poll", daemon=True
        )
        self._http_thread.start()
        self._poll_thread.start()
        return self.url

    def stop(self) -> None:
        self._stop.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        for thread in (self._http_thread, self._poll_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=3.0)

    def snapshot_json(self) -> bytes:
        with self._lock:
            return json.dumps(self._payload).encode()

    # -- background polling ----------------------------------------------------

    def _poll_main(self) -> None:
        async def main() -> None:
            self._source = self._make_source()
            try:
                while not self._stop.is_set():
                    started = time.monotonic()
                    try:
                        snapshots = await self._source.poll()
                    except Exception:
                        snapshots = []
                    if snapshots:
                        self._store.observe_all(snapshots)
                        payload = build_payload(snapshots, self._store, self._interval)
                        with self._lock:
                            self._payload = payload
                    delay = max(0.05, self._interval - (time.monotonic() - started))
                    # Sleep in slices so stop() stays responsive.
                    deadline = time.monotonic() + delay
                    while not self._stop.is_set() and time.monotonic() < deadline:
                        await asyncio.sleep(0.1)
            finally:
                if self._source is not None:
                    try:
                        await self._source.aclose()
                    except Exception:
                        pass

        try:
            asyncio.run(main())
        except Exception:  # pragma: no cover - defensive, thread must not crash process
            pass


# --------------------------------------------------------------------------
# The single page
# --------------------------------------------------------------------------

PAGE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>splashmon</title>
<style>
  :root {
    --bg: #121212; --panel: #1d1f24; --panel2: #262930; --line: #33363e;
    --text: #e6e6e6; --dim: #8b909c; --green: #4caf7d; --yellow: #e0b34d;
    --red: #e05c5c; --blue: #5c9ae0; --purple: #a78bfa;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 14px/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  header {
    display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap;
    padding: 10px 16px; background: var(--panel); border-bottom: 1px solid var(--line);
    position: sticky; top: 0; z-index: 5;
  }
  header h1 { font-size: 16px; margin: 0; letter-spacing: .5px; }
  header .agg { color: var(--dim); }
  header .agg b { color: var(--text); }
  #clock { margin-left: auto; color: var(--dim); }
  #conn { font-size: 12px; }
  #conn.bad { color: var(--red); }
  main { padding: 16px; display: grid; gap: 16px;
         grid-template-columns: repeat(auto-fill, minmax(430px, 1fr)); }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 8px;
          padding: 14px 16px; }
  .card.offline { border-color: var(--red); }
  .card h2 { display: flex; align-items: center; gap: 8px; font-size: 14px; margin: 0 0 2px; }
  .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--green); flex: none; }
  .dot.warn { background: var(--yellow); } .dot.down { background: var(--red); }
  .sub { color: var(--dim); font-size: 12px; margin-bottom: 10px; word-break: break-all; }
  .err { color: var(--red); }
  .rates { display: flex; gap: 18px; align-items: flex-end; margin-bottom: 10px; }
  .rate .n { font-size: 26px; font-weight: 700; }
  .rate .u { color: var(--dim); font-size: 11px; }
  canvas.spark { width: 130px; height: 34px; display: block; }
  .stats { display: grid; grid-template-columns: repeat(auto-fill, minmax(120px, 1fr));
           gap: 6px 14px; font-size: 12px; margin: 10px 0; }
  .stats .k { color: var(--dim); }
  .bar { height: 8px; background: var(--panel2); border-radius: 4px; overflow: hidden;
         margin: 3px 0 8px; display: flex; }
  .bar > div { height: 100%; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; margin-top: 6px; }
  th { text-align: left; color: var(--dim); font-weight: 400; padding: 3px 8px 3px 0;
       border-bottom: 1px solid var(--line); }
  td { padding: 3px 8px 3px 0; border-bottom: 1px solid var(--panel2); white-space: nowrap; }
  .phase { color: var(--purple); }
  .muted { color: var(--dim); }
  .ok { color: var(--green); } .bad { color: var(--red); }
  .sect { color: var(--dim); font-size: 11px; text-transform: uppercase;
          letter-spacing: 1px; margin: 12px 0 2px; }
</style>
</head>
<body>
<header>
  <h1>splashmon</h1>
  <span class="agg" id="agg"></span>
  <span id="conn" class="bad">connecting…</span>
  <span id="clock"></span>
</header>
<main id="grid"><div class="card muted">waiting for first sample…</div></main>
<script>
"use strict";
const $ = (id) => document.getElementById(id);

function fmtNum(x, d = 1) {
  if (x === null || x === undefined) return "–";
  if (Math.abs(x) >= 1e6) return (x / 1e6).toFixed(1) + "M";
  if (Math.abs(x) >= 1e3) return (x / 1e3).toFixed(1) + "k";
  return Number(x).toFixed(d);
}
function fmtBytes(x) {
  if (x === null || x === undefined) return "–";
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0; x = Number(x);
  while (Math.abs(x) >= 1024 && i < u.length - 1) { x /= 1024; i++; }
  return x.toFixed(i ? 1 : 0) + u[i];
}
function fmtDur(s) {
  if (s === null || s === undefined) return "–";
  s = Math.floor(s);
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  if (d) return d + "d " + h + "h";
  if (h) return h + "h " + m + "m";
  return m + "m " + (s % 60) + "s";
}
function esc(s) { return String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

function spark(canvas, values, color) {
  const dpr = window.devicePixelRatio || 1;
  const w = 130, h = 34;
  canvas.width = w * dpr; canvas.height = h * dpr;
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr); ctx.clearRect(0, 0, w, h);
  if (!values || values.length < 2) return;
  const max = Math.max(...values, 1);
  ctx.beginPath();
  values.forEach((v, i) => {
    const x = i / (values.length - 1) * w;
    const y = h - 2 - (v / max) * (h - 6);
    i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
  });
  ctx.strokeStyle = color; ctx.lineWidth = 1.5; ctx.stroke();
  ctx.lineTo(w, h); ctx.lineTo(0, h); ctx.closePath();
  ctx.globalAlpha = 0.15; ctx.fillStyle = color; ctx.fill(); ctx.globalAlpha = 1;
}

function stat(k, v, cls) { return `<div><span class="k">${esc(k)}</span><br><span class="${cls || ""}">${v}</span></div>`; }

function card(srv, idx) {
  const e = srv.engine, q = srv.queue, m = srv.memory, t = srv.totals, c = srv.cache;
  let html = "";
  const dotCls = !srv.online ? "down" : (e.ready ? "" : "warn");
  html += `<h2><span class="dot ${dotCls}"></span>${esc(srv.label)}${
    srv.online && !e.ready ? ' <span class="muted">(warming up)</span>' : ""}</h2>`;
  html += `<div class="sub">${esc(srv.model || "no model")} · ${esc(srv.url)} · up ${fmtDur(srv.uptime_s)}</div>`;
  if (!srv.online) {
    html += `<div class="err">offline: ${esc(srv.error || "?")}</div>`;
    return `<div class="card offline" data-idx="${idx}">${html}</div>`;
  }
  html += `<div class="rates">
    <div class="rate"><span class="n">${fmtNum(srv.decode_tps)}</span> <span class="u">decode tok/s</span>
      <canvas class="spark" data-spark="decode"></canvas></div>
    <div class="rate"><span class="n">${fmtNum(srv.prefill_tps)}</span> <span class="u">prefill tok/s</span>
      <canvas class="spark" data-spark="prefill"></canvas></div>
    <div class="muted" style="font-size:12px">
      ttft p50 ${fmtNum(e.ttft_p50_ms, 0)} ms · p95 ${fmtNum(e.ttft_p95_ms, 0)} ms<br>
      itl p50 ${fmtNum(e.itl_p50_ms, 1)} ms · pressure ${esc(e.pressure)} · thermal ${esc(e.thermal)}
    </div></div>`;

  // KV cache bar: active (blue) + cached (yellow) share of allocated pages.
  const kvUsed = m.kv_used_fraction, kvCache = m.kv_cached_fraction;
  html += `<div class="sect">KV cache — ${fmtNum(kvUsed !== null ? kvUsed * 100 : null)}% active` +
    `${kvCache ? " · " + fmtNum(kvCache * 100) + "% cached" : ""}</div>`;
  html += `<div class="bar"><div style="width:${((kvUsed || 0) * 100).toFixed(1)}%;background:var(--blue)"></div>` +
    (kvCache ? `<div style="width:${(kvCache * 100).toFixed(1)}%;background:var(--yellow)"></div>` : "") + `</div>`;

  html += `<div class="stats">`;
  html += stat("queued", q.queued, q.queued ? "bad" : "");
  html += stat("prefilling / decoding", `${q.prefilling} / ${q.decoding}`);
  html += stat("waiting prefix/res", `${q.waiting_prefix} / ${q.waiting_resources}`);
  html += stat("metal current", fmtBytes(m.metal_current));
  html += stat("metal peak", fmtBytes(m.metal_peak));
  html += stat("kv pages act/alloc", `${fmtNum(m.kv_pages_active, 0)} / ${fmtNum(m.kv_pages_allocated, 0)}`);
  html += stat("kv bytes alloc", fmtBytes(m.kv_allocated_bytes));
  html += stat("disk used", m.disk_limit ? `${fmtBytes(m.disk_used)} / ${fmtBytes(m.disk_limit)}` : fmtBytes(m.disk_used));
  html += stat("cache hit", c.hit_rate !== null ? fmtNum(c.hit_rate * 100) + "%" : "–");
  html += stat("completed", fmtNum(t.completed, 0));
  html += stat("failed / cancelled", `${t.failed} / ${t.cancelled}`);
  html += stat("gpu share", e.gpu_share !== null && e.gpu_share !== undefined ? e.gpu_share + "%" : "–");
  html += `</div>`;

  if (srv.sessions.length) {
    html += `<div class="sect">active sessions (${srv.sessions.length})</div><table>
      <tr><th>id</th><th>phase</th><th>prompt</th><th>gen</th><th>age</th></tr>`;
    for (const s of srv.sessions) {
      const prog = s.prompt_tokens ? Math.min(100, s.prompt_processed / s.prompt_tokens * 100) : 0;
      html += `<tr><td>${esc(s.id)}</td><td class="phase">${esc(s.phase)}</td>
        <td>${fmtNum(s.prompt_tokens, 0)} <span class="muted">(${prog.toFixed(0)}%)</span></td>
        <td>${fmtNum(s.generated_tokens, 0)}${s.max_new_tokens ? " / " + s.max_new_tokens : ""}</td>
        <td>${(s.age_ms / 1000).toFixed(1)}s</td></tr>`;
    }
    html += `</table>`;
  }
  return `<div class="card" data-idx="${idx}">${html}</div>`;
}

let pollMs = 2000;
async function tick() {
  try {
    const res = await fetch("/api/snapshot", { cache: "no-store" });
    const data = await res.json();
    $("conn").textContent = "live"; $("conn").className = "";
    render(data);
  } catch (err) {
    $("conn").textContent = "connection lost"; $("conn").className = "bad";
  }
  setTimeout(tick, pollMs);
}

function render(data) {
  pollMs = Math.max(1000, (data.interval || 2) * 1000);
  const srvs = data.servers || [];
  let total = 0;
  for (const s of srvs) if (s.online) total += s.decode_tps || 0;
  const downs = srvs.filter(s => !s.online).length;
  $("agg").innerHTML = srvs.length
    ? `${srvs.length} server(s) · Σ <b>${fmtNum(total)}</b> decode tok/s` +
      (downs ? ` · <span class="bad">${downs} down</span>` : "")
    : "no samples yet";
  $("clock").textContent = new Date(data.ts * 1000).toLocaleTimeString();
  $("grid").innerHTML = srvs.length
    ? srvs.map((s, i) => card(s, i)).join("")
    : `<div class="card muted">waiting for first sample…</div>`;
  document.querySelectorAll("#grid .card[data-idx]").forEach(el => {
    const srv = srvs[+el.dataset.idx];
    if (!srv || !srv.online) return;
    const dc = el.querySelector('[data-spark="decode"]');
    const pc = el.querySelector('[data-spark="prefill"]');
    if (dc) spark(dc, srv.spark_decode, "#4caf7d");
    if (pc) spark(pc, srv.spark_prefill, "#5c9ae0");
  });
}

tick();
</script>
</body>
</html>
"""
