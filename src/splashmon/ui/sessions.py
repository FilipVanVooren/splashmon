"""Sessions: every in-flight request across all monitored servers."""

from __future__ import annotations

from textual.containers import Vertical
from textual.widgets import DataTable, Static

from ..fmt import human_int
from ..types import ServerSnapshot
from .widgets import phase_markup, priority_markup


def _age(ms: float) -> str:
    if ms < 1_000:
        return f"{ms:.0f}ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f}s"
    seconds = ms / 1000
    minutes, secs = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h{mins:02d}m"


class SessionsView(Vertical):
    """Table of active requests; refreshed wholesale each poll."""

    DEFAULT_CSS = """
    SessionsView { height: 100%; }
    SessionsView #sess-summary {
        height: 1;
        padding: 0 1;
        background: $panel;
    }
    SessionsView DataTable {
        height: 1fr;
        margin: 0 1;
    }
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._table: DataTable | None = None
        self._row_keys: list[str] = []

    def compose(self):
        yield Static("", id="sess-summary")
        yield DataTable(id="sess-table", cursor_type="row", zebra_stripes=False)

    def on_mount(self) -> None:
        self._table = self.query_one("#sess-table", DataTable)
        self._table.add_columns("SERVER", "ID", "PHASE", "PRI", "PROMPT", "GEN", "MAX", "AGE")

    def update_view(self, snapshots: list[ServerSnapshot], selected_url: str | None) -> None:
        table = self._table
        if table is None:
            return
        rows: list[tuple[float, ServerSnapshot, object]] = []
        for snap in snapshots:
            if not snap.online:
                continue
            for session in snap.sessions:
                rows.append((session.age_ms, snap, session))
        rows.sort(key=lambda item: -item[0])

        total = len(rows)
        queued = sum(1 for _, _, s in rows if s.phase == "queued")
        prefilling = sum(1 for _, _, s in rows if s.phase == "prefill")
        decoding = sum(1 for _, _, s in rows if s.phase == "decode")
        oldest = max((age for age, _, _ in rows), default=0.0)
        servers_online = sum(1 for snap in snapshots if snap.online)
        self.query_one("#sess-summary", Static).update(
            f"[bold]{total}[/] active across [bold]{servers_online}[/] server(s)"
            f" · [yellow]{queued}[/] queued · [cyan]{prefilling}[/] prefilling"
            f" · [green]{decoding}[/] decoding · oldest {_age(oldest)}"
        )

        # Remember where the cursor was so a rebuild doesn't lose it.
        previous_key: str | None = None
        try:
            cursor_row = table.cursor_coordinate.row
            if 0 <= cursor_row < len(self._row_keys):
                previous_key = self._row_keys[cursor_row]
        except Exception:
            previous_key = None

        table.clear()
        self._row_keys = []
        used_keys: set[str] = set()
        for index, (_, snap, session) in enumerate(rows):
            label = snap.label if snap.url == selected_url else f"[dim]{snap.label}[/]"
            prompt = (
                f"[green]{human_int(session.prompt_processed)}[/green]"
                if session.prefill_done
                else f"[yellow]{human_int(session.prompt_processed)}[/yellow]"
            ) + f"/{human_int(session.prompt_tokens)}"
            # Defensive: row keys must be unique even if a server ever repeated ids.
            key = session.id or f"{snap.url}:{index}"
            while key in used_keys:
                key += "#"
            used_keys.add(key)
            self._row_keys.append(key)
            table.add_row(
                label,
                session.short_id,
                phase_markup(session.phase),
                priority_markup(session.priority),
                prompt,
                human_int(session.generated_tokens),
                human_int(session.max_new_tokens) if session.max_new_tokens is not None else "-",
                _age(session.age_ms),
                key=key,
            )
        if previous_key is not None and previous_key in self._row_keys:
            table.move_cursor(row=self._row_keys.index(previous_key))
