"""Memory & KV: Metal usage, KV pool, state cache, SSD tier, weights."""

from __future__ import annotations

from textual.containers import VerticalScroll
from textual.widgets import ProgressBar, Static

from ..fmt import human_bytes, human_int, pct
from ..types import ServerSnapshot
from .widgets import Section


class MemoryPage(VerticalScroll):
    DEFAULT_CSS = """
    MemoryPage { height: 100%; }
    MemoryPage #mem-head {
        height: 1;
        padding: 0 1;
        background: $panel;
    }
    MemoryPage ProgressBar {
        margin: 0 1;
        height: 1;
    }
    MemoryPage .bar-label {
        margin: 0 1;
        color: $text-muted;
        height: 1;
    }
    """

    def compose(self):
        yield Static("", id="mem-head")
        yield Section("Metal / GPU", id="sec-metal")
        yield Section("KV pool", id="sec-kv")
        yield Static("", id="kv-active-label", classes="bar-label")
        yield ProgressBar(total=100, show_eta=False, id="kv-active-bar")
        yield Static("", id="kv-cache-label", classes="bar-label")
        yield ProgressBar(total=100, show_eta=False, id="kv-cache-bar")
        yield Section("State cache", id="sec-state")
        yield Section("SSD cache tier", id="sec-disk")
        yield Section("Weights & governor", id="sec-weights")

    def update_view(self, snapshot: ServerSnapshot | None) -> None:
        head = self.query_one("#mem-head", Static)
        if snapshot is None or not snapshot.online:
            head.update("[dim]no data[/]")
            return
        mem = snapshot.memory
        engine = snapshot.engine

        head.update(
            f"[bold]{snapshot.model or '?'}[/] [dim]@ {snapshot.label} · "
            f"pressure {engine.pressure} · thermal {engine.thermal}[/]"
        )

        metal_line = (
            f"current [bold]{human_bytes(mem.metal_current)}[/] · "
            f"peak {human_bytes(mem.metal_peak)} · allocated {human_bytes(mem.metal_allocated)}"
        )
        healthy = mem.metal_healthy
        health = "[green]healthy[/]" if healthy else (f"[red]unhealthy:[/] {mem.metal_failure or '?'}" if healthy is False else "")
        gpu = f" · gpu share {engine.gpu_share}%" if engine.gpu_share is not None else ""
        self.query_one("#sec-metal", Section).set_lines(metal_line, health + gpu)

        block = mem.kv_block_tokens or 128
        allocated = mem.kv_pages_allocated
        active_frac = (mem.kv_pages_active / allocated * 100) if allocated else 0.0
        cache_frac = (mem.kv_pages_cache / allocated * 100) if allocated else 0.0
        self.query_one("#sec-kv", Section).set_lines(
            f"{human_int(allocated)} pages × {block} tok · "
            f"[green]{pct(mem.kv_used_fraction)}[/] active · cache {pct(mem.kv_cached_fraction)} · "
            f"free {human_int(mem.kv_pages_free)}",
            f"active {human_bytes(mem.kv_active_bytes)} · allocated {human_bytes(mem.kv_allocated_bytes)}"
            f" · reclaimable {human_bytes(mem.kv_reclaimable_bytes)}",
        )
        self.query_one("#kv-active-label", Static).update(
            f"KV active — {human_int(mem.kv_pages_active)}/{human_int(allocated)} pages ({pct(mem.kv_used_fraction)})"
        )
        self.query_one("#kv-active-bar", ProgressBar).update(progress=min(100.0, active_frac))
        self.query_one("#kv-cache-label", Static).update(
            f"KV prefix cache — {human_int(mem.kv_pages_cache)} pages ({pct(mem.kv_cached_fraction)})"
        )
        self.query_one("#kv-cache-bar", ProgressBar).update(progress=min(100.0, cache_frac))

        self.query_one("#sec-state", Section).set_lines(
            f"entries [bold]{human_int(mem.state_entries)}[/] · in use {human_int(mem.state_in_use)}"
            f" · {human_bytes(mem.state_bytes)} · lanes {human_int(mem.state_active_lanes)}",
        )

        disk_frac = (mem.disk_used / mem.disk_limit) if (mem.disk_used and mem.disk_limit) else None
        self.query_one("#sec-disk", Section).set_lines(
            f"used [bold]{human_bytes(mem.disk_used)}[/]"
            + (f" / {human_bytes(mem.disk_limit)} ({pct(disk_frac)})" if mem.disk_limit else "")
            + f" · wrote {human_bytes(mem.disk_written_hour)}/h · {human_bytes(mem.disk_written_day)}/day",
        )

        weights_state = "released (idle)" if mem.weights_released else (
            "restoring…" if mem.weights_restoring else "resident"
        )
        idle = (
            f" · auto-release after {mem.weights_idle_release_seconds:.0f}s idle"
            if mem.weights_idle_release_seconds
            else ""
        )
        gov = ""
        if mem.gov_charged is not None and mem.gov_limit:
            frac = mem.gov_charged / mem.gov_limit
            gov = (
                f"governor charged {human_bytes(mem.gov_charged)} / {human_bytes(mem.gov_limit)}"
                f" ({pct(frac)}) · headroom {human_bytes(mem.gov_headroom)}"
                f" · system {mem.gov_system_pressure or '?'}"
            )
        self.query_one("#sec-weights", Section).set_lines(
            f"weights [bold]{weights_state}[/]{idle}",
            gov,
        )
