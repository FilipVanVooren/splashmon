"""End-to-end UI smoke tests driven with Textual's Pilot."""

import pytest
from textual.widgets import DataTable

from splashmon import __version__
from splashmon.demo import DemoSource
from splashmon.ui import SplashmonApp


def static_text(widget) -> str:
    """Raw (markup-included) content of a Static-ish widget, for assertions."""
    content = getattr(widget, "_Static__content", None)
    if content is None:
        content = getattr(widget, "renderable", "")
    return str(content)


@pytest.fixture
def app():
    return SplashmonApp(DemoSource(count=2, seed=42), interval=0.2)


async def test_boots_renders_and_quits(app):
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause(1.0)
        # Status bar shows the fleet aggregate once data has landed.
        bar = static_text(app.query_one("#statusbar"))
        assert "splashmon" in bar
        assert "server(s)" in bar
        await pilot.press("q")


async def test_status_bar_shows_version(app):
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause(0.4)
        bar = static_text(app.query_one("#statusbar"))
        assert f"v{__version__}" in bar
        await pilot.press("q")


async def test_tab_keys_switch_panes(app):
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause(0.8)
        tabs = app.query_one("#tabs")
        assert tabs.active == "pane-fleet"  # multi-server opens on the fleet
        for key, pane in (("o", "pane-overview"), ("s", "pane-sessions"), ("m", "pane-memory"), ("f", "pane-fleet")):
            await pilot.press(key)
            await pilot.pause(0.3)
            assert tabs.active == pane


async def test_fleet_selection_drives_other_views(app):
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause(0.8)
        await pilot.press("f")
        await pilot.pause(0.4)
        fleet = app.query_one("#fleet-table", DataTable)
        assert fleet.row_count == 2
        fleet.move_cursor(row=1)
        await pilot.press("enter")
        await pilot.pause(0.4)
        # Histories are keyed in poll order: row 1 is the second server.
        ordered = list(app.store.all_histories())
        assert app.selected_url == ordered[1]
        assert app.query_one("#tabs").active == "pane-overview"
        # Overview header now names the selected server's model.
        head = static_text(app.query_one("#page-overview").query_one("#ov-head"))
        snapshot = app.store.all_histories()[app.selected_url].last_snapshot
        assert snapshot.model in head


async def test_sessions_table_fills(app):
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause(1.0)
        await pilot.press("s")
        await pilot.pause(0.5)
        table = app.query_one("#sess-table", DataTable)
        total_sessions = sum(
            len(h.last_snapshot.sessions) for h in app.store.all_histories().values()
        )
        assert table.row_count == total_sessions
        summary = static_text(app.query_one("#page-sessions").query_one("#sess-summary"))
        assert "active across" in summary


async def test_memory_page_renders(app):
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause(0.8)
        await pilot.press("m")
        await pilot.pause(0.5)
        head = static_text(app.query_one("#page-memory").query_one("#mem-head"))
        assert "@" in head
        # KV bars exist and are positioned.
        bar = app.query_one("#kv-active-bar")
        assert bar.total == 100


async def test_pause_toggle(app):
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause(0.6)
        await pilot.press("p")
        assert app.paused
        await pilot.press("p")
        assert not app.paused


async def test_single_server_hides_fleet_tab():
    app = SplashmonApp(DemoSource(count=1, seed=1), interval=0.2)
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause(0.6)
        tabs = app.query_one("#tabs")
        try:
            tabs.get_tab("pane-fleet")
            has_fleet = True
        except Exception:
            has_fleet = False
        assert not has_fleet
        assert tabs.active == "pane-overview"
        await pilot.press("f")  # no-op, must not raise
        await pilot.pause(0.2)
        assert tabs.active == "pane-overview"
