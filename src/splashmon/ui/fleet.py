"""Fleet: one row per server, for multi-server setups."""

from __future__ import annotations

from typing import Callable

from textual.containers import Vertical
from textual.widgets import DataTable, Static

from ..fmt import duration, human_bytes, human_rate, pct
from ..history import ServerHistory
from ..types import ServerSnapshot
from .widgets import state_dot


class FleetView(Vertical):
    """Table of all servers; selecting a row drives the other tabs."""

    DEFAULT_CSS = """
    FleetView { height: 100%; }
    FleetView #fleet-summary {
        height: 1;
        padding: 0 1;
        background: $panel;
    }
    FleetView DataTable {
        height: 1fr;
        margin: 0 1;
    }
    """

    def __init__(self, on_select: Callable[[str], None] | None = None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.on_select = on_select
        self._table: DataTable | None = None
        self._col_keys: list = []
        self._built_urls: list[str] = []

    def compose(self):
        yield Static("", id="fleet-summary")
        yield DataTable(id="fleet-table", cursor_type="row", zebra_stripes=False)

    def on_mount(self) -> None:
        self._table = self.query_one("#fleet-table", DataTable)
        self._col_keys = list(
            self._table.add_columns(
                ("SERVER", "srv"),
                ("MODEL", "model"),
                ("STATE", "state"),
                ("DECODE", "decode"),
                ("PREFILL", "prefill"),
                ("SESS", "sess"),
                ("QUEUE", "queue"),
                ("KV", "kv"),
                ("MEM", "mem"),
                ("UP", "up"),
            )
        )
        self._built_urls: list[str] = []

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        row_key = getattr(event, "row_key", None)
        url = getattr(row_key, "value", None) if row_key is not None else None
        if self.on_select and url:
            self.on_select(str(url))

    def update_view(
        self,
        snapshots: list[ServerSnapshot],
        histories: dict[str, ServerHistory],
        selected_url: str | None,
        now: float,
    ) -> None:
        table = self._table
        if table is None:
            return
        online = [s for s in snapshots if s.online]
        ready = sum(1 for s in online if s.engine.ready)
        total_decode = 0.0
        for snap in online:
            hist = histories.get(snap.url)
            rate = hist.latest_decode_tps if hist else None
            total_decode += rate if rate is not None else (snap.engine.decode_tps or 0.0)
        errors = [s for s in snapshots if not s.online]
        summary = (
            f"[bold]{len(snapshots)}[/] server(s) · [green]{ready}[/] ready"
            + (f" · [red]{len(errors)}[/] down" if errors else "")
            + f" · Σ decode [bold]{human_rate(total_decode)}[/]"
        )
        self.query_one("#fleet-summary", Static).update(summary)

        cells_by_url: dict[str, list[str]] = {}
        for snap in snapshots:
            hist = histories.get(snap.url)
            if snap.online:
                engine = snap.engine
                mem = snap.memory
                decode = human_rate(hist.latest_decode_tps if hist else engine.decode_tps)
                prefill = human_rate(hist.latest_prefill_tps if hist else engine.prefill_tps)
                sess = str(len(snap.sessions))
                queue = str(snap.queue.queued + snap.queue.admission_waiting)
                kv = pct(mem.kv_used_fraction)
                metal = human_bytes(mem.metal_current)
                uptime = duration(hist.uptime_seconds(now) if hist else None)
                state = f"{state_dot(engine.ready, True)} ready" if engine.ready else f"{state_dot(False, True)} loading"
            else:
                decode = prefill = sess = queue = kv = metal = uptime = "[dim]-[/]"
                state = f"{state_dot(False, False)} {snap.error or 'down'}"
            label = f"[bold]{snap.label}[/]" if snap.url == selected_url else snap.label
            cells_by_url[snap.url] = [
                label,
                snap.model or "[dim]-[/]",
                state,
                decode,
                prefill,
                sess,
                queue,
                kv,
                metal,
                uptime,
            ]

        # First paint adds rows; later polls update cells in place so the
        # user's cursor never jumps while they are reading or selecting.
        if set(cells_by_url) != set(self._built_urls):
            table.clear()
            self._built_urls = list(cells_by_url)
            for url, cells in cells_by_url.items():
                table.add_row(*cells, key=url)
            return
        for url, cells in cells_by_url.items():
            for column_key, value in zip(self._col_keys, cells):
                table.update_cell(url, column_key, value)
