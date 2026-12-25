"""Overview: throughput, latency and the key facts of one server."""

from __future__ import annotations

from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Static

from ..fmt import duration, human_bytes, human_int, human_rate, millis, pct
from ..history import LiveRates, ServerHistory
from ..types import ServerSnapshot
from .widgets import StatTile, state_dot


class OverviewPage(VerticalScroll):
    """Big TPS tiles with history, plus a row of compact fact tiles."""

    DEFAULT_CSS = """
    OverviewPage { height: 100%; }
    OverviewPage #ov-head {
        height: 1;
        padding: 0 1;
        background: $panel;
    }
    OverviewPage #ov-row1 { height: auto; margin-top: 1; }
    OverviewPage #ov-row2 { height: auto; margin-top: 1; }
    OverviewPage #ov-error {
        height: auto;
        margin: 1 1 0 1;
        color: $error;
        background: $error 20%;
        border: round $error;
        padding: 0 1;
    }
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._head = None

    def compose(self):
        yield Static("", id="ov-head")
        yield Static("", id="ov-error")
        with Horizontal(id="ov-row1"):
            yield StatTile("DECODE", spark=True, id="tile-decode")
            yield StatTile("PREFILL", spark=True, id="tile-prefill")
            yield StatTile("LATENCY", id="tile-latency")
        with Horizontal(id="ov-row2"):
            yield StatTile("SESSIONS", id="tile-sessions")
            yield StatTile("QUEUE", id="tile-queue")
            yield StatTile("KV USED", id="tile-kv")
            yield StatTile("METAL", id="tile-metal")
            yield StatTile("CACHE HIT", id="tile-cache")
            yield StatTile("REQUESTS", id="tile-requests")

    # -- updates -------------------------------------------------------------

    def update_view(
        self,
        snapshot: ServerSnapshot | None,
        history: ServerHistory | None,
        rates: LiveRates | None,
        now: float,
    ) -> None:
        head = self.query_one("#ov-head", Static)
        error = self.query_one("#ov-error", Static)
        if snapshot is None or not snapshot.online:
            error_text = ""
            if snapshot is not None and snapshot.error:
                error_text = f"  {snapshot.label}: {snapshot.error}  "
            head.update(f"[bold]splashmon[/] [dim]— waiting for first sample…[/]{error_text}")
            error.update(error_text.strip())
            error.styles.display = "block" if error_text else "none"
            return
        error.styles.display = "none"

        engine = snapshot.engine
        mem = snapshot.memory
        queue = snapshot.queue
        totals = snapshot.totals
        uptime = history.uptime_seconds(now) if history else None

        model = snapshot.model or "unknown model"
        head.update(
            f"{state_dot(engine.ready, snapshot.online)} [bold]{model}[/] "
            f"[dim]@ {snapshot.label} · up {duration(uptime)} · pid {snapshot.instance.pid or '?'} "
            f"· thermal {engine.thermal} · mem {engine.pressure}[/]"
        )

        live_decode = rates.decode_tps if rates else None
        live_prefill = rates.prefill_tps if rates else None
        decode_spark = list(history.decode_spark) if history else []
        prefill_spark = list(history.prefill_spark) if history else []

        self.query_one("#tile-decode", StatTile).set(
            human_rate(live_decode if live_decode is not None else engine.decode_tps),
            sub=f"avg {human_rate(engine.decode_tps)} · {human_int(engine.decode_tokens_total)} tok out",
            spark=decode_spark,
        )
        self.query_one("#tile-prefill", StatTile).set(
            human_rate(live_prefill if live_prefill is not None else engine.prefill_tps),
            sub=f"avg {human_rate(engine.prefill_tps)} · {human_int(engine.prefill_tokens_total)} tok in",
            spark=prefill_spark,
        )
        draft = engine.draft_acceptance
        self.query_one("#tile-latency", StatTile).set(
            f"TTFT {millis(engine.ttft_p50_ms)}",
            sub=(
                f"p95 {millis(engine.ttft_p95_ms)} · ITL {millis(engine.itl_p50_ms)}"
                f"/{millis(engine.itl_p95_ms)} · draft {pct(draft) if draft is not None else '-'}"
            ),
        )

        active = len(snapshot.sessions)
        queued = queue.queued + queue.admission_waiting
        self.query_one("#tile-sessions", StatTile).set(
            f"{active}",
            sub=f"{queued} queued · {queue.busy_lanes} lanes busy",
        )
        self.query_one("#tile-queue", StatTile).set(
            f"{queue.prefilling}P {queue.decoding}D",
            sub=f"prefill / decode · wait {queue.waiting_prefix + queue.waiting_resources}",
        )
        kv_frac = mem.kv_used_fraction
        self.query_one("#tile-kv", StatTile).set(
            pct(kv_frac) if kv_frac is not None else "-",
            sub=f"{human_bytes(mem.kv_active_bytes)} active · cache {pct(mem.kv_cached_fraction)}",
        )
        gpu = f" · gpu {engine.gpu_share}%" if engine.gpu_share is not None else ""
        self.query_one("#tile-metal", StatTile).set(
            human_bytes(mem.metal_current),
            sub=f"peak {human_bytes(mem.metal_peak)}{gpu}",
        )
        self.query_one("#tile-cache", StatTile).set(
            pct(snapshot.cache.token_hit_rate) if snapshot.cache.token_hit_rate is not None else "-",
            sub=f"req {pct(snapshot.cache.hit_rate)} · {human_int(snapshot.cache.reused_tokens)} tok reused",
        )
        failed = totals.failed + totals.cancelled + totals.timed_out
        self.query_one("#tile-requests", StatTile).set(
            human_int(totals.completed),
            sub=f"done · {human_int(totals.submitted)} sub · {failed} bad",
        )
