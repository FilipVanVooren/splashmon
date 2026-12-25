"""Shared UI building blocks: stat tiles, phase styling, small helpers."""

from __future__ import annotations

from textual.containers import Vertical
from textual.widgets import Sparkline, Static

# Engine phase -> markup color (active_requests[].phase).
PHASE_COLORS = {
    "decode": "green",
    "prefill": "cyan",
    "queued": "yellow",
    "waiting_resources": "magenta",
    "waiting_prefix": "magenta",
    "waiting_mask": "magenta",
}


def phase_markup(phase: str) -> str:
    color = PHASE_COLORS.get(phase, "white")
    return f"[{color}]{phase}[/]"


def priority_markup(priority: str) -> str:
    if priority == "foreground":
        return "[bold]fg[/]"
    if priority == "background":
        return "[dim]bg[/]"
    return "[dim]nm[/]"


def state_dot(ready: bool | None, online: bool) -> str:
    """Colored readiness dot: green ready, yellow starting, red unreachable."""
    if not online:
        return "[red]✗[/]"
    if ready:
        return "[green]●[/]"
    return "[yellow]○[/]"


class StatTile(Vertical):
    """A named metric: big value, optional sub line, optional sparkline."""

    DEFAULT_CSS = """
    StatTile {
        width: 1fr;
        height: auto;
        padding: 0 1;
    }
    StatTile .tile-name {
        color: $text-muted;
        text-style: bold;
        height: 1;
    }
    StatTile .tile-value {
        text-style: bold;
        color: $accent;
        height: 1;
    }
    StatTile .tile-sub {
        color: $text-muted;
        height: 1;
    }
    StatTile .tile-spark {
        height: 3;
        color: $success;
    }
    """

    def __init__(
        self,
        title: str,
        *,
        spark: bool = False,
        name=None,
        id=None,
        classes=None,
        **kwargs,
    ):
        super().__init__(name=name, id=id, classes=classes, **kwargs)
        self.tile_name = title
        self._spark = spark

    def compose(self):
        yield Static(self.tile_name, classes="tile-name")
        yield Static("-", classes="tile-value")
        yield Static("", classes="tile-sub")
        if self._spark:
            yield Sparkline(classes="tile-spark")

    def set(self, value: str, sub: str = "", spark: list[float] | None = None) -> None:
        self.query_one(".tile-value", Static).update(value)
        self.query_one(".tile-sub", Static).update(sub)
        if spark is not None:
            try:
                self.query_one(".tile-spark", Sparkline).data = list(spark)
            except Exception:  # tile built without a sparkline
                pass


class Section(Vertical):
    """A bordered box with a title on the border (replaces the old Panel)."""

    DEFAULT_CSS = """
    Section {
        border: round $panel;
        border-title-color: $text-muted;
        border-title-style: bold;
        padding: 0 1;
        height: auto;
        margin: 0 1 1 1;
    }
    Section .section-line {
        height: 1;
    }
    """

    def __init__(self, title: str, *, id=None, classes=None, **kwargs):
        super().__init__(id=id, classes=classes, **kwargs)
        self.section_title = title
        self.lines: list[Static] = []

    def compose(self):
        self.border_title = self.section_title
        for index in range(6):
            line = Static("", classes="section-line")
            self.lines.append(line)
            yield line

    def set_lines(self, *lines: str) -> None:
        for widget, text in zip(self.lines, lines):
            widget.update(text)
            widget.styles.display = "block" if text else "none"
