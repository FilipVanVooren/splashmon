"""The splashmon Textual application: tabs, polling loop, status bar."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from textual import on
from textual.app import App, ComposeResult
from textual.widgets import DataTable, Footer, Static, TabbedContent, TabPane

from .. import __version__
from ..client import Source
from ..fmt import clock, human_rate
from ..history import HISTORY, HistoryStore
from ..types import ServerSnapshot
from .fleet import FleetView
from .memory import MemoryPage
from .overview import OverviewPage
from .sessions import SessionsView

if TYPE_CHECKING:  # pragma: no cover
    from ..db import MetricsDB


class StatusBar(Static):
    """One-line global header: servers, aggregate TPS, clock, pause state."""

    DEFAULT_CSS = """
    StatusBar {
        height: 1;
        background: $boost;
        color: $text;
        padding: 0 1;
    }
    """


class SplashmonApp(App):
    """Monitor Splash inference servers: TPS, sessions, memory."""

    TITLE = "splashmon"
    SUB_TITLE = "Splash server monitor"

    CSS = """
    Screen { layout: vertical; }
    /* Textual 8 defaults TabbedContent/ContentSwitcher to height:auto, which
       collapses the pane area; stretch both explicitly. */
    TabbedContent { height: 1fr; }
    TabbedContent > ContentSwitcher { height: 1fr; }
    TabPane { padding: 0; height: 1fr; }
    """

    BINDINGS = [
        ("q", "quit", "Quit"),
        ("r", "refresh", "Refresh now"),
        ("o", "tab_overview", "Overview"),
        ("s", "tab_sessions", "Sessions"),
        ("m", "tab_memory", "Memory"),
        ("f", "tab_fleet", "Fleet"),
        ("p", "toggle_pause", "Pause/resume polling"),
    ]

    def __init__(self, source: Source, interval: float = 2.0, db: "MetricsDB | None" = None):
        super().__init__()
        self.sub_title = f"Splash server monitor v{__version__}"
        self.source = source
        self.interval = max(0.25, interval)
        self.store = HistoryStore()
        # Optional MetricsDB: records every poll and refills sparklines
        # after a restart so history continues instead of starting fresh.
        self.db = db
        self._db_seeded: set[str] = set()
        self._db_error_logged = False
        self.selected_url: str | None = None
        self.paused = False
        self._latest_rates: dict = {}
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._closing = False
        # Page references, filled in on_mount.
        self.overview: OverviewPage | None = None
        self.sessions: SessionsView | None = None
        self.memory: MemoryPage | None = None
        self.fleet: FleetView | None = None

    @property
    def multi(self) -> bool:
        return getattr(self.source, "server_count", 1) > 1

    def compose(self) -> ComposeResult:
        yield StatusBar(id="statusbar")
        with TabbedContent(id="tabs"):
            if self.multi:
                with TabPane("Fleet", id="pane-fleet"):
                    yield FleetView(on_select=self._select_server, id="page-fleet")
            with TabPane("Overview", id="pane-overview"):
                yield OverviewPage(id="page-overview")
            with TabPane("Sessions", id="pane-sessions"):
                yield SessionsView(id="page-sessions")
            with TabPane("Memory", id="pane-memory"):
                yield MemoryPage(id="page-memory")
        yield Footer(show_command_palette=False)

    async def on_mount(self) -> None:
        self.overview = self.query_one("#page-overview", OverviewPage)
        self.sessions = self.query_one("#page-sessions", SessionsView)
        self.memory = self.query_one("#page-memory", MemoryPage)
        try:
            self.fleet = self.query_one("#page-fleet", FleetView)
        except Exception:
            self.fleet = None
        tabs = self.query_one("#tabs", TabbedContent)
        if self.fleet is not None:
            tabs.active = "pane-fleet"
        self.call_after_refresh(lambda: self._focus_active_pane())
        self._task = asyncio.create_task(self._poll_loop())
        self.set_interval(1.0, self._tick_clock)

    async def on_unmount(self) -> None:
        self._closing = True
        if self._task is not None:
            self._task.cancel()
        await self.source.aclose()
        if self.db is not None:
            try:
                self.db.close()
            except Exception:
                pass

    # -- persistent metrics ------------------------------------------------------

    def _seed_from_db(self, snapshots: list[ServerSnapshot]) -> None:
        """Refill each server's sparklines from the database, once per URL.

        Makes a restart continue the picture instead of starting from
        scratch; the newest live sample is appended by ``observe`` right
        after the seeded tail.
        """
        assert self.db is not None
        for snap in snapshots:
            if snap.url in self._db_seeded:
                continue
            self._db_seeded.add(snap.url)
            try:
                rows = self.db.recent(snap.url, HISTORY)
            except Exception as exc:
                self._log_db_error(exc)
                continue
            hist = self.store.history(snap.url, snap.label)
            if hist.decode_spark or hist.prefill_spark:
                continue
            for _, decode, prefill in rows:
                if decode is not None:
                    hist.decode_spark.append(decode)
                if prefill is not None:
                    hist.prefill_spark.append(prefill)

    def _record(self, snapshots: list[ServerSnapshot]) -> None:
        assert self.db is not None
        try:
            self.db.record(snapshots, self._latest_rates)
        except Exception as exc:
            # A broken database must never take the monitor down.
            self._log_db_error(exc)

    def _log_db_error(self, exc: Exception) -> None:
        if not self._db_error_logged:
            self._db_error_logged = True
            self.log.warning("metrics database unavailable: %s", exc)

    # -- polling ---------------------------------------------------------------

    async def _poll_loop(self) -> None:
        while not self._closing:
            started = time.monotonic()
            if not self.paused:
                try:
                    snapshots = await self.source.poll()
                except Exception as exc:  # defensive: sources handle their own errors
                    self.log.warning("poll failed: %s", exc)
                    snapshots = []
                if snapshots:
                    if self.db is not None:
                        self._seed_from_db(snapshots)
                    self._latest_rates = self.store.observe_all(snapshots)
                    if self.db is not None:
                        self._record(snapshots)
                    if self.selected_url is None or not any(
                        s.url == self.selected_url for s in snapshots
                    ):
                        online = [s for s in snapshots if s.online]
                        self.selected_url = (online or snapshots)[0].url
                    self._render_all(snapshots)
            elapsed = time.monotonic() - started
            delay = max(0.05, self.interval - elapsed)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    def _render_all(self, snapshots: list[ServerSnapshot] | None = None) -> None:
        snaps = snapshots if snapshots is not None else [
            h.last_snapshot for h in self.store.all_histories().values() if h.last_snapshot
        ]
        now = time.time()
        selected = self._selected_snapshot(snaps)
        hist = self.store.history(selected.url) if selected else None
        rates = self._latest_rates.get(selected.url) if (selected and hist) else None

        if self.overview:
            self.overview.update_view(selected, hist, rates, now)
        if self.sessions:
            self.sessions.update_view(snaps, self.selected_url)
        if self.memory:
            self.memory.update_view(selected)
        if self.fleet:
            self.fleet.update_view(snaps, self.store.all_histories(), self.selected_url, now)
        self._tick_clock()

    def _selected_snapshot(self, snaps: list[ServerSnapshot]) -> ServerSnapshot | None:
        if not snaps:
            return None
        for snap in snaps:
            if snap.url == self.selected_url:
                return snap
        online = [s for s in snaps if s.online]
        return (online or snaps)[0]

    def _tick_clock(self) -> None:
        bar = self.query_one("#statusbar", StatusBar)
        parts = [f"[bold]splashmon[/] [dim]v{__version__} · {clock()}[/]"]
        snaps = [h.last_snapshot for h in self.store.all_histories().values() if h.last_snapshot]
        online = [s for s in snaps if s.online]
        if snaps:
            total = 0.0
            for snap in online:
                hist = self.store.history(snap.url)
                rate = hist.latest_decode_tps
                total += rate if rate is not None else (snap.engine.decode_tps or 0.0)
            dots = "".join(
                "[green]●[/]" if s.engine.ready else "[yellow]○[/]" for s in online
            )
            downs = sum(1 for s in snaps if not s.online)
            suffix = f" [red]{downs} down[/]" if downs else ""
            parts.append(
                f"{len(snaps)} server(s) · Σ [bold]{human_rate(total)}[/] decode {dots}{suffix}"
            )
        else:
            parts.append("[dim]connecting…[/]")
        if self.paused:
            parts.append("[bold yellow]⏸ paused[/]")
        selected = self._selected_snapshot(snaps)
        if selected is not None and getattr(selected, "model", None):
            parts.append(f"[dim]viewing {selected.model}[/]")
        bar.update("  ·  ".join(parts))

    # -- interaction -------------------------------------------------------------

    @on(TabbedContent.TabActivated)
    def _on_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        # Manual tab switches (Tab key / click) also drop focus into the pane.
        self.call_after_refresh(self._focus_active_pane)

    def _select_server(self, url: str) -> None:
        self.selected_url = url
        snaps = [h.last_snapshot for h in self.store.all_histories().values() if h.last_snapshot]
        self._render_all(snaps)
        self._activate("pane-overview")

    def action_refresh(self) -> None:
        self._wake.set()

    def action_toggle_pause(self) -> None:
        self.paused = not self.paused
        self._tick_clock()

    def _focus_active_pane(self) -> None:
        tabs = self.query_one("#tabs", TabbedContent)
        self._focus_pane(tabs.active)

    def _focus_pane(self, pane_id: str) -> None:
        """Move focus into the pane's main widget so arrows work at once."""
        selector = {"pane-fleet": "#fleet-table", "pane-sessions": "#sess-table"}.get(pane_id)
        if selector is None:
            return
        try:
            self.query_one(selector, DataTable).focus()
        except Exception:
            pass

    def _activate(self, pane: str) -> None:
        tabs = self.query_one("#tabs", TabbedContent)
        try:
            if tabs.get_tab(pane) is None:
                return
        except Exception:
            return  # pane not composed (e.g. fleet with a single server)
        tabs.active = pane
        self._focus_pane(pane)

    def action_tab_overview(self) -> None:
        self._activate("pane-overview")

    def action_tab_sessions(self) -> None:
        self._activate("pane-sessions")

    def action_tab_memory(self) -> None:
        self._activate("pane-memory")

    def action_tab_fleet(self) -> None:
        self._activate("pane-fleet")
