"""Textual terminal UI for spot.

The UI never blocks: every call into :class:`SpotifyService` runs in a worker
thread via ``asyncio.to_thread`` and the player state is polled in the
background.  Every action result (including unavailable controls) is reported
in the status line above the player bar.
"""
from __future__ import annotations

import asyncio
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from .awareness import TerminalTitle, send_notification, terminal_title_text
from .clipboard import copy_text
from .config import COVER_PROTOCOLS, Config, ThemeConfig, load_config
from .cover_cache import set_default_cover_cache
from .cover import (
    COVER_COLS,
    COVER_ROWS,
    CoverArt,
    cover_protocol,
    fetch_cover_bytes,
    load_cover_braille,
    load_cover_pixels,
    mix_hex,
)
from .lyrics import LyricsResult, active_line_index, fetch_lyrics
from .selectors import page_url
from .sixel import (
    detect_sixel_support,
    encode_sixel,
    is_sixel_enabled,
    set_default_cover_protocol,
    set_sixel_enabled,
)
from .models import ActionResult, LibraryItem, PlayerState, QueueState, Track, ViewState
from .palette import (
    COMMANDS,
    PaletteCommand,
    filter_commands,
    parse_duration_seconds,
    parse_seek_seconds,
    split_query,
)
from .parse import clamp
from .service import SpotifyError, SpotifyService
from .session import (
    SessionState,
    clear_history as clear_session_history,
    load_session,
    push_history,
    save_session,
)

# Palette --------------------------------------------------------------------
BG = "#0a0f14"
PANEL = "#10161d"
BORDER = "#22303c"
TEXT = "#e6edf3"
MUTED = "#8b98a5"
DIM = "#5f6b76"
GREEN = "#1db954"
GREEN_BRIGHT = "#1ed760"
WARN = "#f5c451"
ERROR = "#ff6b6b"
BAR_BG = "#24313d"

STATUS_STYLES = {
    "info": "#9aa7b4",
    "ok": GREEN_BRIGHT,
    "warn": WARN,
    "error": ERROR,
}

_DEFAULT_THEME = ThemeConfig()


def _apply_theme_globals(theme: ThemeConfig) -> None:
    """Update the palette globals used by Rich Text styles in the UI."""
    global BG, PANEL, BORDER, TEXT, MUTED, DIM, GREEN, GREEN_BRIGHT, BAR_BG
    global STATUS_STYLES, WARN, ERROR
    BG = theme.background
    PANEL = theme.panel
    BORDER = theme.border
    TEXT = theme.text
    MUTED = theme.muted
    DIM = mix_hex(theme.muted, theme.background, 0.55)
    GREEN = theme.green
    GREEN_BRIGHT = theme.green_bright
    BAR_BG = mix_hex(theme.border, theme.panel, 0.25)
    # Semantic warning/error colours stay legible on light or dark themes.
    WARN = "#f5c451"
    ERROR = "#ff6b6b"
    STATUS_STYLES = {
        "info": mix_hex(theme.text, theme.muted, 0.55),
        "ok": theme.green_bright,
        "warn": WARN,
        "error": ERROR,
    }


def _theme_css(base_css: str, theme: ThemeConfig) -> str:
    """Rewrite the default CSS palette with user theme colours."""
    bg = theme.background
    panel = theme.panel
    border = theme.border
    text = theme.text
    muted = theme.muted
    green = theme.green
    green_bright = theme.green_bright
    replacements = {
        # backgrounds
        "#0a0f14": bg,
        "#05090d": mix_hex(bg, "#000000", 0.35),
        "#0f151c": mix_hex(panel, bg, 0.25),
        "#10161d": panel,
        "#111920": panel,
        "#121a22": mix_hex(panel, bg, 0.35),
        "#141f25": mix_hex(panel, bg, 0.12),
        "#141b22": mix_hex(panel, bg, 0.18),
        "#0d1319": mix_hex(panel, bg, 0.45),
        "#17212a": mix_hex(panel, text, 0.07),
        "#18222c": mix_hex(panel, text, 0.10),
        "#1c2732": mix_hex(panel, text, 0.13),
        "#1b3a2b": mix_hex(panel, green, 0.24),
        "#143324": mix_hex(panel, green, 0.30),
        "#24303a": mix_hex(border, panel, 0.55),
        # borders / separators
        "#1e2833": border,
        "#22303c": border,
        "#24303c": border,
        "#2b3947": mix_hex(border, text, 0.18),
        "#2c3945": border,
        # text
        "#e6edf3": text,
        "#f2f5f7": text,
        "#ffffff": text,
        "#cfd8e3": mix_hex(text, muted, 0.35),
        "#8b98a5": muted,
        "#7f8c99": muted,
        "#9aa7b4": mix_hex(text, muted, 0.55),
        "#46525e": mix_hex(muted, panel, 0.40),
        "#5a6672": mix_hex(muted, panel, 0.50),
        # accents
        "#1db954": green,
        "#1ed760": green_bright,
        "#149c47": mix_hex(green, bg, 0.15),
    }
    # Single pass so a colour produced by one replacement can never be
    # re-replaced by another token (relevant for light/inverted themes).
    return re.sub(
        r"#[0-9a-fA-F]{6}",
        lambda m: replacements.get(m.group(0).lower(), m.group(0)),
        base_css,
    )

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
EQ_BARS = "▁▂▃▄▅▆▇█"
EQ_WIDTH = 6
ANIM_INTERVAL = 1.0 / 12.0

SEARCH_TYPES = [
    ("all", "All"),
    ("songs", "Songs"),
    ("albums", "Albums"),
    ("artists", "Artists"),
    ("playlists", "Playlists"),
    ("episodes", "Episodes"),
]
SEARCH_TYPE_KINDS = {
    "songs": "song",
    "albums": "album",
    "artists": "artist",
    "playlists": "playlist",
    "episodes": "episode",
}


def _panel_label(text: str) -> Text:
    """Small section label with a Spotify-green accent bar."""
    label = Text()
    label.append("▍ ", style=GREEN_BRIGHT)
    label.append(text, style=f"bold {MUTED}")
    return label

HELP_ITEMS = [
    ("space", "Play / pause"),
    ("n / b", "Next / previous track"),
    ("/", "Focus the search box (↑/↓ browses recent searches)"),
    ("Enter", "Play the highlighted track, or open a playlist / artist"),
    ("c", "Open / close the large Now Playing cover view (or click the cover)"),
    ("y", "Open / close synced lyrics for the current track"),
    ("↑ / ↓", "Move through the highlighted list"),
    ("j / k", "Vim-style down / up in the focused list"),
    ("g / G", "Jump to first / last row (Home / End also work)"),
    ("Ctrl+D / Ctrl+U", "Half-page down / up (PgDn / PgUp also work)"),
    ("f", "Quick-filter the focused list (Esc clears)"),
    ("1-6 / t", "Search result type tabs: All/Songs/Albums/Artists/Playlists/Episodes"),
    ("p", "Jump to the now-playing row in the open list"),
    (":", "Open the command palette (volume, seek, sleep, search, ...)"),
    ("", "Search box ↑/↓ navigates search history; palette `clear history` clears it"),
    ("F5", "Refresh Your Library from Spotify"),
    ("← / →", "Seek back / forward 5 seconds"),
    ("l", "Like / unlike the current track"),
    ("a", "Open context actions for the highlighted row"),
    ("Ctrl+↑/↓ or Shift+↑/↓", "Reorder the highlighted queue row"),
    ("d / Del", "Remove the highlighted queue row (queue focused)"),
    ("", "During a Free-tier ad break skip/seek/like are disabled"),
    ("s", "Toggle shuffle (normal / smart)"),
    ("r", "Cycle repeat (off → all → one)"),
    ("u", "Show / hide the queue panel"),
    ("+ / -", "Volume up / down"),
    ("m", "Mute / unmute"),
    ("Tab", "Cycle focus between search, results, library and queue"),
    ("Ctrl+R", "Refresh the Spotify Web Player (recover from DOM desync)"),
    ("Esc", "Leave the search box, close the queue, or close this help"),
    ("q", "Quit spot"),
]


class SearchInput(Input):
    """Search box with Up/Down history navigation (when history exists)."""

    BINDINGS = [
        Binding("up", "history_previous", show=False, priority=True),
        Binding("down", "history_next", show=False, priority=True),
    ]

    def action_history_previous(self) -> None:
        handler = getattr(self.app, "_history_navigate", None)
        if callable(handler):
            handler(-1)

    def action_history_next(self) -> None:
        handler = getattr(self.app, "_history_navigate", None)
        if callable(handler):
            handler(1)


class HelpScreen(ModalScreen[None]):
    """Keyboard shortcut reference."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("question_mark", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
    ]

    def compose(self) -> ComposeResult:
        body = Text()
        for key, description in HELP_ITEMS:
            body.append(f"  {key:<10}", style=f"bold {GREEN_BRIGHT}")
            body.append(f"{description}\n", style=TEXT)
        with Vertical(id="help-panel"):
            yield Static("spot - keyboard shortcuts", id="help-title")
            yield Static(body, id="help-body")
            yield Static("Press Esc, ? or q to close", id="help-foot")

    def action_close(self) -> None:
        self.dismiss()


class ChoiceScreen(ModalScreen[str | None]):
    """Small modal list used for context actions and playlist picking."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("q", "cancel", "Cancel", show=False),
    ]

    def __init__(
        self,
        heading: str,
        item_title: str,
        item_subtitle: str,
        options: list[tuple[str, str]],
        *,
        hint: str = "Enter select · Esc cancel",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.heading = heading
        self.item_title = item_title
        self.item_subtitle = item_subtitle
        self.options_list = options
        self.hint = hint

    def compose(self) -> ComposeResult:
        with Vertical(id="choice-panel"):
            yield Static(_panel_label(self.heading), id="choice-label")
            yield Static(Text(self.item_title, style=f"bold {TEXT}"), id="choice-title")
            if self.item_subtitle:
                yield Static(
                    Text(self.item_subtitle, style=MUTED), id="choice-subtitle"
                )
            yield OptionList(
                *[
                    Option(label, id=action_id)
                    for action_id, label in self.options_list
                ],
                id="choice-options",
            )
            yield Static(Text(self.hint, style=DIM), id="choice-hint")

    def on_mount(self) -> None:
        try:
            self.query_one("#choice-options", OptionList).focus()
        except Exception:
            pass

    @on(OptionList.OptionSelected, "#choice-options")
    def _selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class CommandPaletteScreen(ModalScreen[tuple[str, str] | None]):
    """Fuzzy command palette opened with ``:``."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._matches: list[PaletteCommand] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="palette-panel"):
            yield Static(_panel_label("COMMANDS"), id="palette-label")
            yield Input(
                placeholder="Type a command (e.g. volume 40, sleep 30m, search daft punk)...",
                id="palette-input",
            )
            yield OptionList(id="palette-options")
            yield Static("", id="palette-hint")

    def on_mount(self) -> None:
        self._refresh_matches("")
        try:
            self.query_one("#palette-input", Input).focus()
        except Exception:
            pass

    def _refresh_matches(self, query: str) -> None:
        self._matches = filter_commands(query)
        try:
            ol = self.query_one("#palette-options", OptionList)
            ol.clear_options()
            if self._matches:
                ol.add_options(
                    [
                        Option(
                            Text.assemble(
                                (cmd.title, f"bold {TEXT}"),
                                ("  ", MUTED),
                                (cmd.usage, MUTED),
                            ),
                            id=cmd.id,
                        )
                        for cmd in self._matches
                    ]
                )
                ol.display = True
                ol.highlighted = 0
            else:
                ol.display = False
                hint = self.query_one("#palette-hint", Static)
                hint.update(Text("No matching commands. Esc cancels.", style=MUTED))
        except Exception:
            pass
        self._update_hint()

    def _current_command(self) -> PaletteCommand | None:
        if not self._matches:
            return None
        try:
            ol = self.query_one("#palette-options", OptionList)
            idx = ol.highlighted
        except Exception:
            idx = 0
        if idx is None or not (0 <= idx < len(self._matches)):
            return self._matches[0]
        return self._matches[idx]

    def _update_hint(self) -> None:
        cmd = self._current_command()
        try:
            hint = self.query_one("#palette-hint", Static)
        except Exception:
            return
        if cmd is None:
            hint.update(Text("Esc cancel", style=MUTED))
            return
        hint.update(
            Text(
                f"{cmd.usage} — {cmd.description}   (Enter run · Esc cancel)",
                style=MUTED,
            )
        )

    @on(Input.Changed, "#palette-input")
    def _on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._refresh_matches(event.value)

    @on(OptionList.OptionHighlighted, "#palette-options")
    def _on_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        self._update_hint()

    @on(OptionList.OptionSelected, "#palette-options")
    def _on_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        try:
            raw = self.query_one("#palette-input", Input).value
        except Exception:
            raw = ""
        self._submit(raw, event.option.id)

    @on(Input.Submitted, "#palette-input")
    def _on_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        cmd = self._current_command()
        self._submit(event.value, cmd.id if cmd is not None else None)

    def _submit(self, raw: str, forced_id: str | None) -> None:
        query = raw.strip()
        if forced_id is None:
            if query:
                self.dismiss(("", query))
            return
        command = next((c for c in COMMANDS if c.id == forced_id), None)
        if command is None:
            return
        args = self._args_for(command, query)
        self.dismiss((command.id, args))

    @staticmethod
    def _args_for(command: PaletteCommand, query: str) -> str:
        if not command.takes_args or not query:
            return ""
        lower = query.lower()
        for name in (command.title, *command.aliases):
            prefix = name.lower()
            if lower == prefix:
                return ""
            if lower.startswith(prefix + " "):
                return query[len(prefix) :].strip()
        return split_query(query)[1]

    def on_key(self, event: events.Key) -> None:
        if event.key not in ("down", "up"):
            return
        try:
            ol = self.query_one("#palette-options", OptionList)
        except Exception:
            return
        if not self._matches:
            return
        event.stop()
        event.prevent_default()
        current = ol.highlighted if ol.highlighted is not None else 0
        step = 1 if event.key == "down" else -1
        ol.highlighted = (current + step) % len(self._matches)
        self._update_hint()

    def action_cancel(self) -> None:
        self.dismiss(None)


def _load_cover_result(
    url: str, cols: int, rows: int
) -> tuple[list[list[tuple[int, int, int]]], str | None]:
    """Fetch cover pixels and, when Sixel is enabled, encode the Sixel overlay."""
    pixels = load_cover_pixels(url, cols, rows)
    sixel: str | None = None
    if is_sixel_enabled():
        try:
            sixel = encode_sixel(fetch_cover_bytes(url), cols, rows)
        except Exception:
            sixel = None
    return pixels, sixel


def now_playing_geometry(width: int, height: int) -> tuple[int, int]:
    """Cover grid (columns, rows) for the full Now Playing screen.

    Half-block cells are about twice as tall as wide, so ``cols = 2 * rows``
    keeps the artwork square.  The grid shrinks to leave room for the frame,
    title, artist, progress bar and hint.
    """
    max_cols = max(16, width - 14)
    max_rows = max(6, height - 15)
    rows = max(6, min(24, max_rows, max_cols // 2))
    return rows * 2, rows


class NowPlayingScreen(ModalScreen[None]):
    """Large cover-art view with the animated outline and track details."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("c", "close", "Close", show=False),
        Binding("y", "lyrics", "Lyrics", show=False),
        Binding("q", "close", "Close", show=False),
        Binding("question_mark", "close", "Close", show=False),
        Binding("space", "play_pause", "Play/Pause", show=False),
        Binding("n", "next_track", "Next", show=False),
        Binding("b", "previous_track", "Prev", show=False),
        Binding("l", "like", "Like", show=False),
        Binding("s", "shuffle", "Shuffle", show=False),
        Binding("r", "repeat", "Repeat", show=False),
        Binding("m", "mute", "Mute", show=False),
        Binding("left", "seek_back", "Seek -5s", show=False),
        Binding("right", "seek_forward", "Seek +5s", show=False),
    ]

    def __init__(self, state: PlayerState, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.state = state
        self._cover_url = ""
        self._cover_task: asyncio.Task[Any] | None = None
        self._cover_seq = 0
        self._geometry: tuple[int, int] = (0, 0)
        self._stopping = False
        self._last_track_key: tuple[str, str, str] = ("", "", "")
        self._last_playing = False

    def compose(self) -> ComposeResult:
        with Vertical(id="np-panel"):
            yield Static(_panel_label("NOW PLAYING"), id="np-label")
            with Horizontal(id="np-cover-row"):
                yield CoverArt(
                    COVER_COLS,
                    COVER_ROWS,
                    id="np-cover",
                    animations=getattr(self.app, "animations_enabled", True),
                )
            yield Static("", id="np-title-large")
            yield Static("", id="np-artist-large")
            yield Static("", id="np-progress")
            yield Static("", id="np-status-large")
            yield Static(
                "space play/pause · n/b skip · ←/→ seek · y lyrics · c or Esc close",
                id="np-hint",
            )

    def on_mount(self) -> None:
        self._apply_geometry()
        self.apply_state(self.state)

    def on_resize(self, event: events.Resize) -> None:
        if self.is_mounted:
            self._apply_geometry(event.size.width, event.size.height)
            try:
                self.query_one("#np-cover", CoverArt).schedule_overlay_redraw()
            except Exception:
                pass

    async def on_unmount(self) -> None:
        self._stopping = True
        if self._cover_task is not None and not self._cover_task.done():
            self._cover_task.cancel()

    def _apply_geometry(
        self, width: int | None = None, height: int | None = None
    ) -> None:
        if width is None or height is None:
            size = self.app.size
            width, height = size.width, size.height
        geometry = now_playing_geometry(width, height)
        panel_width = max(44, min(width - 2, geometry[0] + 10))
        try:
            self.query_one("#np-panel").styles.width = panel_width
        except Exception:
            pass
        if geometry == self._geometry:
            self._paint_progress()
            return
        self._geometry = geometry
        try:
            cover = self.query_one("#np-cover", CoverArt)
            cover.set_geometry(*geometry)
        except Exception:
            pass
        if self._cover_url:
            self._load_cover(self._cover_url)

    # -- close / delegated playback keys --------------------------------------
    def action_close(self) -> None:
        self.dismiss()

    def _delegate(self, name: str) -> None:
        handler = getattr(self.app, f"action_{name}", None)
        if callable(handler):
            handler()

    def action_play_pause(self) -> None:
        self._delegate("play_pause")

    def action_next_track(self) -> None:
        self._delegate("next_track")

    def action_previous_track(self) -> None:
        self._delegate("previous_track")

    def action_like(self) -> None:
        self._delegate("like")

    def action_shuffle(self) -> None:
        self._delegate("shuffle")

    def action_repeat(self) -> None:
        self._delegate("repeat")

    def action_mute(self) -> None:
        self._delegate("mute")

    def action_seek_back(self) -> None:
        self._delegate("seek_back")

    def action_seek_forward(self) -> None:
        self._delegate("seek_forward")

    def action_lyrics(self) -> None:
        self.dismiss()
        self._delegate("lyrics")

    # -- live state ------------------------------------------------------------
    def apply_state(self, state: PlayerState) -> None:
        self.state = state
        try:
            self.query_one("#np-title-large", Static).update(
                Text(
                    state.title or "Nothing playing",
                    style=f"bold {TEXT if state.title else MUTED}",
                )
            )
            self.query_one("#np-artist-large", Static).update(
                Text(
                    state.artist or (state.error if not state.logged_in else ""),
                    style=MUTED,
                )
            )
            if not state.logged_in:
                status = state.error or "Waiting for Spotify login in the Brave window…"
                status_style = WARN
            elif state.ad_playing:
                status = "Ad playing  ·  skip, seek and like are paused during the break"
                status_style = WARN
            elif not state.has_track:
                status = "Nothing playing yet - press / to search in the main view."
                status_style = MUTED
            else:
                play_state = "▶ Playing" if state.playing else "⏸ Paused"
                status = f"{play_state}  ·  {state.position_text} / {state.duration_text}"
                flags: list[str] = []
                if state.liked:
                    flags.append("♥ Liked")
                if state.shuffle_on:
                    flags.append(
                        {
                            "off": "Shuffle off",
                            "on": "Shuffle on",
                            "smart": "Smart shuffle",
                        }.get(state.shuffle_mode, "Shuffle off")
                    )
                if state.repeat_mode != "off":
                    flags.append(
                        {
                            "off": "Repeat off",
                            "all": "Repeat all",
                            "one": "Repeat one",
                        }.get(state.repeat_mode, "Repeat off")
                    )
                if state.muted:
                    flags.append("Muted")
                if flags:
                    status += "  ·  " + "  ·  ".join(flags)
                status_style = GREEN_BRIGHT if state.playing else MUTED
            self.query_one("#np-status-large", Static).update(
                Text(status, style=status_style)
            )
            self._paint_progress()
            cover = self.query_one("#np-cover", CoverArt)
            cover.set_track(state.title, state.artist)
            cover.set_playing(state.playing, state.has_track)
            key = (state.title, state.artist, state.cover)
            if state.has_track and key != self._last_track_key:
                cover.kick(1.0)
            elif state.has_track and state.playing != self._last_playing:
                cover.kick(0.55)
            self._last_track_key = key
            self._last_playing = state.playing
        except Exception:
            pass
        if state.cover != self._cover_url:
            self._cover_url = state.cover
            self._load_cover(state.cover)

    def _paint_progress(self) -> None:
        try:
            bar = self.query_one("#np-progress", Static)
        except Exception:
            return
        state = self.state
        width = bar.size.width or 40
        if width <= 1:
            width = 40
        ratio = 0.0
        if state.has_track and state.duration_ms > 0:
            ratio = clamp(state.position_ms / state.duration_ms)
        knob = int(round(ratio * (width - 1)))
        text = Text(no_wrap=True, overflow="crop")
        for i in range(width):
            if i < knob:
                t = i / max(1, knob - 1) if knob > 1 else 0.0
                text.append("━", style=mix_hex("#149c47", GREEN_BRIGHT, t))
            elif i == knob:
                if state.has_track and state.playing:
                    text.append(
                        "●",
                        style=f"bold {mix_hex(GREEN_BRIGHT, '#ffffff', 0.35)}",
                    )
                else:
                    text.append("●", style=MUTED)
            else:
                text.append("─", style=BAR_BG)
        bar.update(text)

    def _load_cover(self, url: str) -> None:
        self._cover_seq += 1
        token = self._cover_seq
        old = self._cover_task
        if old is not None and not old.done():
            old.cancel()
        try:
            cover = self.query_one("#np-cover", CoverArt)
        except Exception:
            return
        if cover_protocol() == "outline":
            if not url:
                cover.set_braille_grid(None)
                return
            cols, rows = cover.cols, cover.rows

            async def braille_worker() -> None:
                try:
                    grid = await asyncio.to_thread(load_cover_braille, url, cols, rows)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.log.debug(f"cover braille unavailable: {exc!r}")
                    if token == self._cover_seq and not self._stopping:
                        try:
                            cover.set_braille_grid(None)
                        except Exception:
                            pass
                    return
                if token != self._cover_seq or self._stopping:
                    return
                try:
                    cover.set_braille_grid(grid)
                except Exception:
                    pass

            self._cover_task = asyncio.create_task(braille_worker())
            return
        if not url:
            cover.set_pixels(None)
            return
        cols, rows = cover.cols, cover.rows

        async def worker() -> None:
            try:
                pixels, sixel = await asyncio.to_thread(
                    _load_cover_result, url, cols, rows
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.debug(f"cover art unavailable: {exc!r}")
                if token == self._cover_seq and not self._stopping:
                    try:
                        cover.set_pixels(None)
                    except Exception:
                        pass
                return
            if token != self._cover_seq or self._stopping:
                return
            try:
                cover.set_pixels(pixels, sixel=sixel)
            except Exception:
                pass

        self._cover_task = asyncio.create_task(worker())


class LyricsScreen(ModalScreen[None]):
    """Scrollable synced / plain lyrics modal powered by LRCLIB."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("y", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
        Binding("question_mark", "close", "Close", show=False),
        Binding("space", "play_pause", "Play/Pause", show=False),
        Binding("n", "next_track", "Next", show=False),
        Binding("b", "previous_track", "Prev", show=False),
        Binding("left", "seek_back", "Seek -5s", show=False),
        Binding("right", "seek_forward", "Seek +5s", show=False),
        Binding("up,k", "scroll_up", "Scroll up", show=False),
        Binding("down,j", "scroll_down", "Scroll down", show=False),
        Binding("a", "toggle_autoscroll", "Auto-scroll", show=False),
    ]

    def __init__(
        self, state: PlayerState, *, auto_scroll: bool = True, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self.auto_scroll = auto_scroll
        self._manual_scroll = False
        self.state = state
        self._track_key: tuple[str, str] = ("", "")
        self._lyrics: LyricsResult | None = None
        self._active_index = -1
        self._fetch_task: asyncio.Task[Any] | None = None
        self._fetch_seq = 0
        self._stopping = False
        self._line_widgets: list[Static] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="lyrics-panel"):
            with Horizontal(id="lyrics-head"):
                yield Static(_panel_label("LYRICS"), id="lyrics-label")
                yield Static("", id="lyrics-badge")
            yield Static("", id="lyrics-title")
            yield Static("", id="lyrics-artist")
            with VerticalScroll(id="lyrics-scroll"):
                yield Static("", id="lyrics-message")
            yield Static(self._hint_text(), id="lyrics-hint")

    def _hint_text(self) -> str:
        if self._manual_scroll:
            state = "paused"
        else:
            state = "on" if self.auto_scroll else "off"
        return (
            f"↑/↓ scroll · a autoscroll: {state} · space play/pause · "
            "n/b skip · ←/→ seek · y or Esc close"
        )

    def _update_hint(self) -> None:
        try:
            self.query_one("#lyrics-hint", Static).update(self._hint_text())
        except Exception:
            pass

    def on_mount(self) -> None:
        self.apply_state(self.state)

    def action_toggle_autoscroll(self) -> None:
        if self._manual_scroll:
            self._manual_scroll = False
            self.auto_scroll = True
        else:
            self.auto_scroll = not self.auto_scroll
        self._update_hint()
        handler = getattr(self.app, "_set_lyrics_auto_scroll", None)
        if callable(handler):
            handler(self.auto_scroll)

    async def on_unmount(self) -> None:
        self._stopping = True
        if self._fetch_task is not None and not self._fetch_task.done():
            self._fetch_task.cancel()
        self._lyrics = None
        self._line_widgets = []

    def action_close(self) -> None:
        self.dismiss()

    def _delegate(self, name: str) -> None:
        handler = getattr(self.app, f"action_{name}", None)
        if callable(handler):
            handler()

    def action_play_pause(self) -> None:
        self._delegate("play_pause")

    def action_next_track(self) -> None:
        self._delegate("next_track")

    def action_previous_track(self) -> None:
        self._delegate("previous_track")

    def action_seek_back(self) -> None:
        self._delegate("seek_back")

    def action_seek_forward(self) -> None:
        self._delegate("seek_forward")

    def _pause_autoscroll(self) -> None:
        if self.auto_scroll and not self._manual_scroll:
            self._manual_scroll = True
            self._update_hint()

    def action_scroll_up(self) -> None:
        self._pause_autoscroll()
        try:
            self.query_one("#lyrics-scroll", VerticalScroll).scroll_relative(y=-3, animate=False)
        except Exception:
            pass

    def action_scroll_down(self) -> None:
        self._pause_autoscroll()
        try:
            self.query_one("#lyrics-scroll", VerticalScroll).scroll_relative(y=3, animate=False)
        except Exception:
            pass

    def apply_state(self, state: PlayerState) -> None:
        self.state = state
        try:
            self.query_one("#lyrics-title", Static).update(
                Text(
                    state.title or "Nothing playing",
                    style=f"bold {TEXT if state.title else MUTED}",
                )
            )
            self.query_one("#lyrics-artist", Static).update(
                Text(state.artist or "", style=MUTED)
            )
        except Exception:
            pass
        key = (state.title, state.artist) if state.has_track else ("", "")
        if key != self._track_key:
            self._track_key = key
            self._lyrics = None
            self._active_index = -1
            self._load_lyrics(state.title, state.artist, state.duration_ms)
        else:
            self.update_position(state.position_ms)

    def update_position(self, position_ms: int) -> None:
        if self._lyrics is None or not self._lyrics.synced:
            return
        idx = active_line_index(self._lyrics.lines, position_ms)
        if idx == self._active_index:
            return
        prev = self._active_index
        self._active_index = idx
        self._style_line(prev)
        self._style_line(idx)
        if self.auto_scroll and not self._manual_scroll and 0 <= idx < len(self._line_widgets):
            try:
                self._line_widgets[idx].scroll_visible(animate=False, top=False)
            except Exception:
                pass

    def _style_line(self, idx: int) -> None:
        if self._lyrics is None or not (0 <= idx < len(self._line_widgets)):
            return
        line = self._lyrics.lines[idx]
        widget = self._line_widgets[idx]
        if not self._lyrics.synced:
            widget.update(Text(line.text or " ", style=TEXT))
            return
        if idx == self._active_index:
            widget.update(Text(f"▸ {line.text}", style=f"bold {GREEN_BRIGHT}"))
        elif self._active_index >= 0 and idx < self._active_index:
            widget.update(Text(f"  {line.text}", style="#5e6b78"))
        else:
            widget.update(Text(f"  {line.text}", style="#cfd8e3"))

    def _set_badge(self, label: str, style: str) -> None:
        try:
            self.query_one("#lyrics-badge", Static).update(Text(label, style=style))
        except Exception:
            pass

    def _show_message(self, message: str, style: str = MUTED) -> None:
        try:
            scroll = self.query_one("#lyrics-scroll", VerticalScroll)
            for widget in self._line_widgets:
                widget.remove()
            self._line_widgets = []
            msg = self.query_one("#lyrics-message", Static)
            msg.display = True
            msg.update(Text(message, style=style))
            scroll.scroll_home(animate=False)
        except Exception:
            pass

    def _render_lyrics(self, result: LyricsResult) -> None:
        try:
            scroll = self.query_one("#lyrics-scroll", VerticalScroll)
            msg = self.query_one("#lyrics-message", Static)
            msg.display = False
            for widget in self._line_widgets:
                widget.remove()
            self._line_widgets = []
            self._active_index = -1
            if result.synced:
                self._set_badge("● SYNCED", f"bold {GREEN_BRIGHT}")
            else:
                self._set_badge("PLAIN", MUTED)
            new_widgets = [Static("", classes="lyric-line") for _ in result.lines]
            scroll.mount(*new_widgets)
            self._line_widgets = new_widgets
            for idx in range(len(result.lines)):
                self._style_line(idx)
            scroll.scroll_home(animate=False)
            self.update_position(self.state.position_ms)
        except Exception:
            pass

    def _load_lyrics(self, title: str, artist: str, duration_ms: int) -> None:
        self._fetch_seq += 1
        token = self._fetch_seq
        old = self._fetch_task
        if old is not None and not old.done():
            old.cancel()
        if not title:
            self._set_badge("", MUTED)
            self._show_message("No track is currently playing.")
            return
        self._set_badge("LOADING", WARN)
        self._show_message(f'Fetching lyrics for "{title}"…')

        async def worker() -> None:
            try:
                result = await asyncio.to_thread(
                    fetch_lyrics, title, artist, duration_ms=duration_ms
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if token != self._fetch_seq or self._stopping:
                    return
                self._set_badge("UNAVAILABLE", WARN)
                self._show_message(f"Could not fetch lyrics: {exc}", WARN)
                return
            if token != self._fetch_seq or self._stopping:
                return
            if result is None:
                self._set_badge("NOT FOUND", MUTED)
                by = f" by {artist}" if artist else ""
                self._show_message(f'No lyrics found for "{title}"{by}.')
                return
            self._lyrics = result
            self._render_lyrics(result)

        self._fetch_task = asyncio.create_task(worker())


class SpotApp(App[None]):
    """Terminal Spotify controller."""

    CSS_PATH = "app.tcss"
    TITLE = "spot"

    BINDINGS = [
        Binding("space", "play_pause", "Play/Pause", show=True, id="play_pause"),
        Binding("n", "next_track", "Next", show=True, id="next_track"),
        Binding("b", "previous_track", "Prev", show=True, id="previous_track"),
        Binding("slash", "focus_search", "Search", show=True, id="focus_search"),
        Binding("l", "like", "Like", show=True, id="like"),
        Binding("s", "shuffle", "Shuffle", show=True, id="shuffle"),
        Binding("r", "repeat", "Repeat", show=True, id="repeat"),
        Binding("u", "toggle_queue", "Queue", show=True, id="toggle_queue"),
        Binding("m", "mute", "Mute", show=True, id="mute"),
        Binding("plus,equals_sign", "volume_up", "Vol+", show=False, id="volume_up"),
        Binding("minus", "volume_down", "Vol-", show=False, id="volume_down"),
        Binding("left", "seek_back", "Seek -5s", show=False),
        Binding("right", "seek_forward", "Seek +5s", show=False),
        Binding("c", "cover", "Cover", show=True, id="cover"),
        Binding("y", "lyrics", "Lyrics", show=True, id="lyrics"),
        Binding("question_mark", "help", "Help", show=True, id="help"),
        Binding("colon", "command_palette", "Commands", show=False, id="command_palette"),
        Binding("ctrl+r", "refresh_player", "Refresh", show=False, id="refresh_player"),
        Binding("ctrl+b", "toggle_sidebar", "Sidebar", show=False),
        Binding("x", "dismiss_playback_banner", "Dismiss error", show=False),
        Binding("f5", "refresh_library", "Refresh library", show=False),
        Binding("f", "quick_filter", "Filter", show=False, id="quick_filter"),
        Binding("p", "jump_now_playing", "Now playing", show=False),
        Binding("a", "context_menu", "Actions", show=False, id="context_menu"),
        Binding("d", "queue_remove_row", "Remove from queue", show=False),
        Binding("delete", "queue_remove_row", "Remove from queue", show=False),
        Binding("shift+up,ctrl+up", "queue_move_up", "Move queue row up", show=False),
        Binding("shift+down,ctrl+down", "queue_move_down", "Move queue row down", show=False),
        Binding("1", "search_type_all", "All", show=False),
        Binding("2", "search_type_songs", "Songs", show=False),
        Binding("3", "search_type_albums", "Albums", show=False),
        Binding("4", "search_type_artists", "Artists", show=False),
        Binding("5", "search_type_playlists", "Playlists", show=False),
        Binding("6", "search_type_episodes", "Episodes", show=False),
        Binding("t", "cycle_search_type", "Type", show=False),
        Binding("j", "list_down", "Down", show=False),
        Binding("k", "list_up", "Up", show=False),
        Binding("g", "list_home", "First", show=False),
        Binding("G", "list_end", "Last", show=False),
        Binding("ctrl+d", "list_half_down", "Half page down", show=False),
        Binding("ctrl+u", "list_half_up", "Half page up", show=False),
        Binding("pageup", "list_page_up", "Page up", show=False),
        Binding("pagedown", "list_page_down", "Page down", show=False),
        Binding("home", "list_home", "First", show=False),
        Binding("end", "list_end", "Last", show=False),
        Binding("q", "quit_app", "Quit", show=True, id="quit_app"),
        Binding("escape", "escape", "Back", show=False),
    ]

    def __init__(
        self,
        service: Any | None = None,
        *,
        poll_interval: float | None = None,
        connect_retry: float = 2.0,
        keepalive_interval: float = 15.0,
        config: Config | None = None,
    ) -> None:
        cfg = config if config is not None else load_config()
        self.config = cfg
        self.config_warnings = list(cfg.warnings)
        self._session = load_session()
        _apply_theme_globals(cfg.theme)
        env_protocol = "SPOT_COVER_PROTOCOL" in os.environ
        protocol_explicit = "behavior.cover_protocol" in cfg.explicit
        if env_protocol or protocol_explicit:
            active_protocol = cfg.behavior.cover_protocol
            self._cover_protocol_pref = ""
        elif self._session.cover_protocol:
            active_protocol = self._session.cover_protocol
            self._cover_protocol_pref = self._session.cover_protocol
        else:
            active_protocol = cfg.behavior.cover_protocol
            self._cover_protocol_pref = ""
        set_default_cover_protocol(active_protocol)
        set_default_cover_cache(cfg.behavior.cover_cache)
        try:
            set_sixel_enabled(detect_sixel_support())
        except Exception:
            pass
        try:
            base_css = Path(__file__).with_name("app.tcss").read_text(encoding="utf-8")
        except OSError:
            base_css = ""
        if base_css:
            self.CSS_PATH = None
            self.CSS = _theme_css(base_css, cfg.theme)
        super().__init__()
        if poll_interval is None:
            poll_interval = cfg.behavior.poll_interval
        self.service = service if service is not None else SpotifyService()
        self.poll_interval = poll_interval
        self.connect_retry = connect_retry
        self.keepalive_interval = keepalive_interval
        self.animations_enabled = cfg.behavior.animations
        animations_env = os.environ.get("SPOT_ANIMATIONS", "").strip().lower()
        if animations_env:
            self.animations_enabled = animations_env not in ("0", "false", "no", "off")
        self.terminal_title_enabled = self._env_flag(
            "SPOT_TERMINAL_TITLE", cfg.behavior.terminal_title
        )
        self.title_progress_enabled = self._env_flag(
            "SPOT_TITLE_PROGRESS", cfg.behavior.title_progress
        )
        self.notifications_enabled = self._env_flag(
            "SPOT_NOTIFICATIONS", cfg.behavior.notifications
        )
        self._terminal_title = TerminalTitle(self._write_terminal)
        self._notifier_unavailable_noted = False
        self._session_restored = False
        self._restoring_session = False
        self._pending_focus = ""
        self._pending_library_restore: LibraryItem | None = None
        self._last_view_meta: dict[str, str] = {}
        self.search_history: list[str] = list(self._session.search_history)
        self._history_index: int | None = None
        self._history_draft = ""
        self._history_setting = False
        self._lyrics_auto_scroll = self._session.lyrics_auto_scroll
        self._lyrics_pref_touched = False
        self._queue_choice_touched = self._session.queue_visible is not None
        self._config_queue_pending = cfg.behavior.queue_visible
        self._sidebar_default_visible = cfg.behavior.sidebar_visible
        self._palette_return_focus: Any | None = None
        self._sleep_mode: str | None = None
        self._sleep_deadline: float | None = None
        self._sleep_task: asyncio.Task[Any] | None = None
        self._sleep_label = ""
        self._sleep_track_key: tuple[str, str] = ("", "")
        self._sleep_had_track: bool = False
        self.state = PlayerState()
        self.library_items: list[LibraryItem] = []
        self.view = ViewState(
            title="Welcome",
            subtitle="Search for something, or open a playlist from Your Library.",
            rows=[],
        )
        self.view_tracks: list[Track] = []
        self._view_row_indices: list[int] = []
        self._library_view_indices: list[int] = []
        self._queue_view_indices: list[int] = []
        self._queue_visible_tracks: list[Track] = []
        self.search_type = "all"
        self._filter_text = ""
        self._filter_target = ""
        self._filter_return_focus = "results"
        self._pre_filter_highlight: int | None = None
        self._pre_filter_scroll = 0
        self._context_return_focus = "results"
        self._results_empty_text = ""
        self._results_empty_kind = "hint"
        self.queue_tracks: list[Track] = []
        self.queue_visible = False
        self._queue_pinned_narrow = False
        self._spotify_queue_opened_by_us = False
        self._connected = False
        self._stopping = False
        self._view_seq = 0
        self._refreshing_player = False
        self.startup_stage = "idle"
        self._playback_error_key: tuple[str, str, str] = ("", "", "")
        self._playback_error_retries = 0
        self._keepalive_task: asyncio.Task[Any] | None = None
        self._last_logged_in_at = 0.0
        self._library_loaded = False
        self._library_loading = False
        self._next_library_try = 0.0
        self._status_kind = "idle"
        self._status_text = "Connecting to Brave..."
        self._tasks: set[asyncio.Task[Any]] = set()
        self._poll_task: asyncio.Task[Any] | None = None
        # Cover art / animation state --------------------------------------
        self._cover_url = ""
        self._cover_task: asyncio.Task[Any] | None = None
        self._cover_seq = 0
        self._cover_geom: tuple[int, int] = (0, 0)
        self._np_screen: NowPlayingScreen | None = None
        self._lyrics_screen: LyricsScreen | None = None
        self._anim_timer: Any | None = None
        self._view_loading = False
        self._empty_base_text = ""
        self._spin_time = 0.0
        self._spin_index = 0
        self._title_flash = 0.0
        self._np_title_text = "Nothing playing"
        self._np_title_shown = ""
        self._bars_ready = False
        self._seek_shown = 0.0
        self._vol_shown = 0.0
        self._anim_clock = 0.0
        self._now_marker: tuple[str, str] = ("", "")
        self._last_playing: bool = False
        try:
            self.set_keymap(dict(cfg.keys))
        except Exception as exc:
            try:
                self.log.warning(f"could not apply keymap: {exc}")
            except Exception:
                pass

    # -- layout ----------------------------------------------------------------
    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Static(Text("● spot", style=f"bold {GREEN_BRIGHT}"), id="brand")
            yield SearchInput(
                placeholder="Search songs, artists, playlists...  (press /)",
                id="search",
            )
            yield Static("● Starting...", id="conn")
        yield Static("", id="startup-banner")
        yield Static("", id="playback-banner")
        with Horizontal(id="body"):
            with Vertical(id="sidebar", classes="panel"):
                yield Static(_panel_label("YOUR LIBRARY"), classes="panel-title")
                yield OptionList(id="library")
                yield Static("Loading Your Library...", id="library-empty", classes="hint")
            with Vertical(id="results-panel", classes="panel"):
                with Horizontal(id="view-head"):
                    with Vertical(id="view-titles"):
                        yield Static(Text("Welcome", style="bold"), id="view-title")
                        yield Static(
                            "Search for something, or open a playlist from Your Library.",
                            id="view-subtitle",
                        )
                        yield Static("", id="view-filter")
                    yield Static("", id="like-badge")
                yield Input(placeholder="Filter this list...  (Esc clears)", id="filter")
                yield OptionList(id="results")
                yield Static("", id="results-empty", classes="hint")
            with Vertical(id="queue-panel", classes="panel"):
                yield Static(_panel_label("QUEUE"), classes="panel-title")
                yield OptionList(id="queue")
                yield Static("Queue is empty.", id="queue-empty", classes="hint")
        yield Static("Connecting to Brave...", id="status")
        with Vertical(id="player"):
            with Horizontal(id="player-main"):
                yield CoverArt(
                    COVER_COLS,
                    COVER_ROWS,
                    id="cover",
                    animations=self.animations_enabled,
                )
                with Vertical(id="player-right"):
                    with Horizontal(id="player-top"):
                        with Vertical(id="np-info"):
                            with Horizontal(id="np-title-row"):
                                yield Static("", id="eq")
                                yield Static("Nothing playing", id="np-title")
                            yield Static("", id="np-artist")
                        yield Static("", id="sleep-badge")
                        yield Static("", id="np-flags")
                    with Horizontal(id="seek-row"):
                        yield Static("0:00", id="pos", classes="time")
                        yield Static("", id="seekbar")
                        yield Static("0:00", id="dur", classes="time")
                    with Horizontal(id="controls-row"):
                        yield Static("⏮", id="btn-prev", classes="ctl")
                        yield Static("▶", id="btn-play", classes="ctl primary")
                        yield Static("⏭", id="btn-next", classes="ctl")
                        yield Static("│", classes="sep")
                        yield Static("🔀", id="btn-shuffle", classes="ctl")
                        yield Static("🔁", id="btn-repeat", classes="ctl")
                        yield Static("♥", id="btn-like", classes="ctl")
                        yield Static("│", classes="sep")
                        yield Static("🔉", id="btn-mute", classes="ctl")
                        yield Static("−", id="btn-vol-down", classes="ctl small")
                        yield Static("", id="volbar")
                        yield Static("+", id="btn-vol-up", classes="ctl small")
                        yield Static("100%", id="vol-label", classes="time")

    async def on_mount(self) -> None:
        self.query_one("#queue-panel").display = False
        self.query_one("#playback-banner").display = False
        self.query_one("#sleep-badge").display = False
        if not self._sidebar_default_visible:
            self.query_one("#sidebar").display = False
        if self.terminal_title_enabled:
            self._terminal_title.start()
        if self._session.last_query:
            try:
                self.query_one("#search", Input).value = self._session.last_query
            except Exception:
                pass
        self._set_conn("warn", "● Starting...")
        self._set_status("Connecting to Brave...", "info")
        for warning in self.config_warnings:
            try:
                self.log.warning(f"config: {warning}")
            except Exception:
                pass
        if self.config_warnings:
            self._set_status(f"Config warning: {self.config_warnings[0]}", "warn")
        self.startup_stage = "starting"
        self._set_startup("⏳ 1/3 Starting Brave...")
        self._show_view(self.view)
        self.query_one("#results", OptionList).focus()
        self._apply_responsive(self.size.width, self.size.height)
        self._render_bars(snap=True)
        if self.animations_enabled:
            self._anim_timer = self.set_interval(ANIM_INTERVAL, self._anim_tick)
        else:
            try:
                self.query_one("#eq", Static).update(self._eq_text(0.0))
            except Exception:
                pass
        self._spawn(self._bootstrap())

    # -- task helpers ----------------------------------------------------------
    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                self.log.error(f"background task failed: {exc!r}")

        task.add_done_callback(_done)
        return task

    async def await_actions(self, timeout: float = 3.0) -> None:
        """Wait until all UI action tasks (not the poll loop) have finished."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            pending = [t for t in list(self._tasks) if not t.done()]
            if not pending:
                return
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            await asyncio.wait(pending, timeout=min(remaining, 0.05))

    @staticmethod
    def _friendly_error(exc: BaseException) -> str:
        message = str(exc).strip()
        if isinstance(exc, (SpotifyError,)):
            return message or "Spotify rejected that action"
        if isinstance(exc, TimeoutError) or "timed out" in message.lower():
            return "Brave did not respond in time"
        if isinstance(exc, ConnectionError) or "bridge" in message.lower():
            return message or "Lost connection to Brave"
        return message or exc.__class__.__name__

    @staticmethod
    def _env_flag(name: str, default: bool) -> bool:
        raw = os.environ.get(name, "").strip().lower()
        if not raw:
            return default
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        return default

    # -- connection / polling --------------------------------------------------
    @staticmethod
    def _keepalive_enabled() -> bool:
        raw = os.environ.get("SPOT_KEEPALIVE", "").strip().lower()
        return raw not in ("0", "false", "no", "off")

    def _set_startup(self, text: str | None) -> None:
        try:
            widget = self.query_one("#startup-banner", Static)
            if text is None:
                widget.display = False
                widget.update("")
            else:
                widget.update(Text(text, style=WARN))
                widget.display = True
        except Exception:
            pass

    async def _keepalive_once(self) -> None:
        try:
            await asyncio.to_thread(self.service.keepalive)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _keepalive_loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.sleep(self.keepalive_interval)
            except asyncio.CancelledError:
                return
            if self._stopping:
                return
            await self._keepalive_once()

    async def _bootstrap(self) -> None:
        self.startup_stage = "starting"
        self._set_startup("⏳ 1/3 Starting Brave...")
        self._set_status("Starting Brave and connecting to Spotify...", "info")
        while not self._stopping:
            try:
                await asyncio.to_thread(self.service.connect)
            except Exception as exc:
                self._connected = False
                self._set_conn("error", "● Offline - retrying")
                self.startup_stage = "offline"
                self._set_startup("⏳ Waiting for Brave to start...")
                self._set_status(
                    f"Could not start Brave bridge: {self._friendly_error(exc)}. Retrying...",
                    "error",
                )
                await asyncio.sleep(self.connect_retry)
                continue
            break
        if self._stopping:
            return
        self._connected = True
        self.startup_stage = "bridge"
        self._set_startup("⏳ 2/3 Connected to Brave — loading Spotify Web Player...")
        self._set_status("Connected to Brave. Loading the Spotify Web Player...", "info")
        await self._refresh_state_once()
        if self._stopping:
            return
        if self.state.logged_in:
            self.startup_stage = "ready"
            self._set_startup(None)
        elif not self._connected:
            self.startup_stage = "offline"
            self._set_startup("⚠ Offline — retrying connection to Brave...")
        else:
            self.startup_stage = "login"
            self._set_startup("⏳ 3/3 Waiting for Spotify login in the Brave window...")
        if self._keepalive_enabled():
            await self._keepalive_once()
            self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        if self.state.logged_in:
            self._spawn(self._refresh_library())
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def _refresh_state_once(self) -> PlayerState | None:
        try:
            state = await asyncio.to_thread(self.service.get_state)
        except Exception as exc:
            self._connected = False
            self._set_conn("error", "● Offline - retrying")
            return None
        if isinstance(state, PlayerState):
            self._connected = True
            self._apply_state(state)
            return state
        return None

    async def _poll_loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                return
            if self._stopping:
                return
            try:
                state = await asyncio.to_thread(self.service.get_state)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self._connected = False
                self._set_conn("error", "● Offline - retrying")
                if self._status_kind in ("idle", "conn", "login", "info"):
                    self._set_status(
                        f"Connection problem: {self._friendly_error(exc)}. Retrying...",
                        "error",
                    )
                continue
            if self._stopping:
                return
            if isinstance(state, PlayerState):
                self._connected = True
                self._apply_state(state)
                if state.logged_in:
                    self._maybe_load_library()
                    if self.queue_visible:
                        await self._refresh_queue_once()
            await asyncio.sleep(0)

    def _maybe_load_library(self) -> None:
        if self._library_loaded or self._library_loading:
            return
        now = time.monotonic()
        if now < self._next_library_try:
            return
        self._next_library_try = now + 3.0
        self._spawn(self._refresh_library())

    async def _refresh_library(self, announce: bool = False) -> None:
        if self._library_loading:
            return
        self._library_loading = True
        try:
            items = await asyncio.to_thread(self.service.get_library)
        except asyncio.CancelledError:
            self._library_loading = False
            raise
        except Exception as exc:
            self._library_loading = False
            self._set_status(
                f"Could not load Your Library: {self._friendly_error(exc)}", "warn"
            )
            return
        self._library_loading = False
        if self._stopping:
            return
        if not isinstance(items, list):
            items = []
        self.library_items = items
        self._render_library()
        if items:
            self._library_loaded = True
        self._try_restore_library_view()
        if announce:
            self._set_status(
                f"Your Library refreshed ({len(items)} item{'s' if len(items) != 1 else ''}).",
                "ok",
            )

    def _invalidate_library(self) -> None:
        self._library_loaded = False
        self._next_library_try = 0.0

    # -- rendering -------------------------------------------------------------
    def _set_conn(self, kind: str, text: str) -> None:
        chip = self.query_one("#conn", Static)
        style = {"ok": GREEN_BRIGHT, "warn": WARN, "error": ERROR}.get(kind, MUTED)
        chip.update(Text(text, style=style))

    def _set_status(self, message: str, kind: str = "info") -> None:
        self._status_kind = kind
        self._status_text = message
        style = STATUS_STYLES.get(kind, STATUS_STYLES["info"])
        self.query_one("#status", Static).update(Text(message, style=style))

    def _apply_state(self, state: PlayerState) -> None:
        now = time.monotonic()
        # Page navigation briefly removes <main>.  Do not flash the login
        # prompt while a search / playlist load is in flight.
        if (
            not state.logged_in
            and self.state.logged_in
            and now - self._last_logged_in_at < 5.0
            and (not state.url or "Wait" in (state.error or "") or "login" in (state.error or "").lower())
        ):
            return

        previous = self.state
        self.state = state
        self._handle_playback_error(state)
        if state.logged_in:
            self._last_logged_in_at = now
            self._set_conn("ok", "● Connected")
            self.startup_stage = "ready"
            if self.query_one("#startup-banner", Static).display:
                self._set_startup(None)
            if not previous.logged_in:
                if self._status_kind in ("idle", "conn", "login", "info"):
                    self._set_status(
                        "Connected. Press / to search, or ? for shortcuts.", "ok"
                    )
                self._invalidate_library()
                if self.config_warnings and self._status_kind in (
                    "idle",
                    "conn",
                    "login",
                    "info",
                    "ok",
                ):
                    self._set_status(
                        f"Config warning: {self.config_warnings[0]}", "warn"
                    )
                self._apply_session_restore()
                if (
                    self._config_queue_pending
                    and not self.queue_visible
                    and self._session.queue_visible is None
                ):
                    self._config_queue_pending = False
                    self._toggle_queue_visible(True)
        else:
            self._set_conn("warn", "● Waiting for login")
            if self.startup_stage in ("idle", "starting", "bridge"):
                self.startup_stage = "login"
                self._set_startup("⏳ 3/3 Waiting for Spotify login in the Brave window...")
            if self._status_kind in ("idle", "conn", "login", "info"):
                self._set_status(
                    state.error or "Waiting for Spotify login in the Brave window...",
                    "warn",
                )
                self._status_kind = "login"

        # Track info -----------------------------------------------------------
        title_text = state.title or "Nothing playing"
        if state.logged_in and not state.title:
            artist_text = "Start something in Spotify or press / to search"
        else:
            artist_text = state.artist or (
                state.error if not state.logged_in else ""
            )
        self._np_title_text = title_text
        track_changed = bool(state.title) and (
            (state.title, state.artist, state.cover)
            != (previous.title, previous.artist, previous.cover)
        )
        playing_changed = state.has_track and state.playing != previous.playing
        if track_changed:
            self._title_flash = 1.0
        self._maybe_sleep_on_state(state, track_changed)
        self._maybe_notify_track_change(previous, state)
        self._apply_terminal_title(state)
        self._paint_title()
        self.query_one("#np-artist", Static).update(Text(artist_text, style=MUTED))

        play_btn = self.query_one("#btn-play", Static)
        play_btn.update("⏸" if state.playing else "▶")
        play_btn.set_class(not state.play_pause_available, "-disabled")
        self.query_one("#btn-like", Static).set_class(state.liked, "-active")
        self.query_one("#btn-like", Static).set_class(
            not state.like_available or not state.has_track or state.ad_playing,
            "-disabled",
        )
        shuffle_btn = self.query_one("#btn-shuffle", Static)
        shuffle_btn.set_class(state.shuffle_on, "-active")
        shuffle_btn.set_class(not state.shuffle_available, "-disabled")
        repeat_btn = self.query_one("#btn-repeat", Static)
        repeat_btn.set_class(state.repeat_mode != "off", "-active")
        repeat_btn.set_class(not state.repeat_available, "-disabled")
        mute_btn = self.query_one("#btn-mute", Static)
        mute_btn.update("🔇" if state.muted else "🔉")
        mute_btn.set_class(state.muted, "-active")
        mute_btn.set_class(not state.volume_available, "-disabled")
        for wid, disabled in (
            ("#btn-prev", not state.has_track or state.ad_playing),
            ("#btn-next", not state.has_track or state.ad_playing),
            ("#btn-vol-down", not state.volume_available),
            ("#btn-vol-up", not state.volume_available),
        ):
            self.query_one(wid, Static).set_class(disabled, "-disabled")

        badge = self.query_one("#like-badge", Static)
        if state.has_track:
            badge.update(Text("♥ Liked" if state.liked else "", style=f"bold {GREEN_BRIGHT}"))
        else:
            badge.update("")
        badge.set_class(state.has_track and state.liked, "-visible")

        # Flags chips ------------------------------------------------------------
        flags = Text()
        if state.ad_playing:
            flags.append("Ad playing", style=f"bold {WARN}")
        if state.has_track:
            if state.liked:
                if flags.plain:
                    flags.append("  ·  ", style=DIM)
                flags.append("Liked", style=GREEN_BRIGHT)
            shuffle_label = {
                "off": "Shuffle off",
                "on": "Shuffle on",
                "smart": "Smart shuffle",
            }.get(state.shuffle_mode, "Shuffle off")
            repeat_label = {
                "off": "Repeat off",
                "all": "Repeat all",
                "one": "Repeat one",
            }.get(state.repeat_mode, "Repeat off")
            parts = [
                (shuffle_label, GREEN_BRIGHT if state.shuffle_on else MUTED),
                (repeat_label, GREEN_BRIGHT if state.repeat_mode != "off" else MUTED),
            ]
            if state.muted:
                parts.append(("Muted", WARN))
            for idx, (label, color) in enumerate(parts):
                if idx or flags.plain:
                    flags.append("  ·  ", style=DIM)
                flags.append(label, style=color)
        self.query_one("#np-flags", Static).update(flags)

        self.query_one("#pos", Static).update(
            Text(state.position_text if state.has_track else "0:00", style=MUTED)
        )
        self.query_one("#dur", Static).update(
            Text(state.duration_text if state.has_track else "0:00", style=MUTED)
        )
        if state.volume is None:
            vol_label = "--"
        elif state.muted:
            vol_label = "Muted"
        else:
            vol_label = f"{int(round(state.volume * 100))}%"
        self.query_one("#vol-label", Static).update(Text(vol_label, style=MUTED))
        self._render_bars(snap=not self.animations_enabled)
        if not self.animations_enabled:
            try:
                self.query_one("#eq", Static).update(self._eq_text(0.0))
            except Exception:
                pass

        # Cover art + outline animation ------------------------------------------
        try:
            cover = self.query_one("#cover", CoverArt)
            cover.set_track(state.title, state.artist)
            cover.set_playing(state.playing, state.has_track)
            if track_changed:
                cover.kick(1.0)
            elif playing_changed:
                cover.kick(0.55)
        except Exception:
            pass
        if state.cover != self._cover_url:
            self._start_cover_load(state.cover)
        now_marker = (state.title, state.artist) if state.has_track else ("", "")
        if now_marker != self._now_marker:
            self._now_marker = now_marker
            self._refresh_track_markers()
        if self._np_screen is not None:
            try:
                self._np_screen.apply_state(state)
            except Exception:
                pass
        if self._lyrics_screen is not None:
            try:
                self._lyrics_screen.apply_state(state)
            except Exception:
                pass

    # -- Web Player error recovery -----------------------------------------------
    def _set_playback_banner(self, message: str | None) -> None:
        try:
            banner = self.query_one("#playback-banner", Static)
            if not message:
                banner.display = False
                banner.update("")
            else:
                banner.update(Text(message, style=f"bold {ERROR}"))
                banner.display = True
        except Exception:
            pass

    def action_dismiss_playback_banner(self) -> None:
        if isinstance(self.focused, Input):
            return
        error = self.state.playback_error.strip()
        if error:
            self._playback_error_dismissed = error
        self._set_playback_banner(None)

    def action_toggle_sidebar(self) -> None:
        try:
            panel = self.query_one("#sidebar")
        except Exception:
            return
        panel.display = not panel.display
        self.sidebar_visible = panel.display
        self._set_status(
            "Library sidebar shown." if panel.display else "Library sidebar hidden.",
            "info",
        )

    def _handle_playback_error(self, state: PlayerState) -> None:
        error = state.playback_error.strip()
        if not error:
            self._set_playback_banner(None)
            self._playback_error_dismissed = ""
            self._playback_error_key = ("", "", "")
            self._playback_error_retries = 0
            return
        if error != getattr(self, "_playback_error_dismissed", ""):
            self._set_playback_banner(
                f"⚠ Spotify playback error: {error}  ·  x dismiss · Ctrl+R refresh"
            )
        if not state.logged_in or state.ad_playing:
            return
        # Cooldown prevents a lingering toast from skipping the next healthy track.
        now = time.monotonic()
        if (
            self._playback_error_key[2] == error
            and now - getattr(self, "_playback_error_skip_at", 0.0) < 5.0
        ):
            return
        key = (state.title, state.artist, error)
        if key == self._playback_error_key:
            return
        self._playback_error_key = key
        if self._playback_error_retries >= 2:
            self._set_status(
                f"Spotify playback error: {error}. Press Ctrl+R to refresh the Web Player.",
                "warn",
            )
            return
        self._playback_error_retries += 1
        self._playback_error_skip_at = now
        self._set_status(
            f"Spotify said “{error}”. Trying the next track...", "warn"
        )
        self._spawn(self._recover_playback_error())

    async def _recover_playback_error(self) -> None:
        try:
            result = await asyncio.to_thread(self.service.next_track)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._set_status(
                f"Could not skip past the playback error: {self._friendly_error(exc)}",
                "error",
            )
            return
        if isinstance(result, ActionResult):
            if result.ok:
                self._set_status("Skipped to the next track after a playback error.", "ok")
            else:
                self._set_status(result.message, "warn")

    # -- title / cover / animation ------------------------------------------------
    def _paint_title(self) -> None:
        try:
            widget = self.query_one("#np-title", Static)
        except Exception:
            return
        has_title = bool(self.state.title)
        flash = clamp(self._title_flash) if has_title else 0.0
        base = TEXT if has_title else MUTED
        color = mix_hex(GREEN_BRIGHT, base, 1.0 - flash) if flash > 0 else base
        text = self._np_title_text
        shown = f"{text}|{color}"
        if shown == self._np_title_shown:
            return
        self._np_title_shown = shown
        widget.update(Text(text, style=f"bold {color}"))

    def _start_cover_load(self, url: str) -> None:
        """Fetch + decode cover art off the UI thread; stale results are dropped."""
        self._cover_seq += 1
        token = self._cover_seq
        old = self._cover_task
        if old is not None and not old.done():
            old.cancel()
        self._cover_url = url
        try:
            cover = self.query_one("#cover", CoverArt)
        except Exception:
            return
        cols, rows = self._cover_geom
        if cover_protocol() == "outline":
            if not url or cols <= 0:
                cover.set_braille_grid(None)
                return

            async def braille_worker() -> None:
                try:
                    grid = await asyncio.to_thread(load_cover_braille, url, cols, rows)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.log.debug(f"cover braille unavailable: {exc!r}")
                    if token == self._cover_seq and not self._stopping:
                        try:
                            cover.set_braille_grid(None)
                        except Exception:
                            pass
                    return
                if token != self._cover_seq or self._stopping:
                    return
                try:
                    cover.set_braille_grid(grid)
                except Exception:
                    pass

            self._cover_task = asyncio.create_task(braille_worker())
            return
        if not url or cols <= 0:
            cover.set_pixels(None)
            return

        async def worker() -> None:
            try:
                pixels, sixel = await asyncio.to_thread(
                    _load_cover_result, url, cols, rows
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.debug(f"cover art unavailable: {exc!r}")
                if token == self._cover_seq and not self._stopping:
                    try:
                        cover.set_pixels(None)
                    except Exception:
                        pass
                return
            if token != self._cover_seq or self._stopping:
                return
            try:
                cover.set_pixels(pixels, sixel=sixel)
            except Exception:
                pass

        self._cover_task = asyncio.create_task(worker())

    def _target_ratios(self) -> tuple[float, float]:
        state = self.state
        seek = 0.0
        if state.has_track and state.duration_ms > 0:
            seek = clamp(state.position_ms / state.duration_ms)
        volume = 0.0
        if state.volume is not None and not state.muted:
            volume = clamp(state.volume)
        return seek, volume

    def _knob_pulse(self) -> float:
        if not self.state.playing:
            return 0.0
        return 0.5 + 0.5 * math.sin(self._anim_clock * 5.0)

    def _paint_bar(
        self,
        widget: Static,
        ratio: float,
        *,
        pulse: float = 0.0,
        active: bool = True,
    ) -> None:
        width = widget.size.width or 0
        if width <= 1:
            width = 20
        ratio = clamp(ratio)
        knob = int(round(ratio * (width - 1)))
        text = Text(no_wrap=True, overflow="crop")
        for i in range(width):
            if i < knob:
                t = i / max(1, knob - 1) if knob > 1 else 0.0
                color = mix_hex("#149c47", GREEN_BRIGHT, t)
                if not active:
                    color = mix_hex(color, MUTED, 0.45)
                text.append("━", style=color)
            elif i == knob:
                if not active:
                    text.append("●", style=MUTED)
                else:
                    color = mix_hex(GREEN_BRIGHT, "#ffffff", 0.3 + 0.5 * pulse)
                    text.append("●", style=f"bold {color}")
            else:
                text.append("─", style=BAR_BG)
        widget.update(text)

    def _render_bars(self, *, snap: bool = False) -> None:
        try:
            seek_bar = self.query_one("#seekbar", Static)
            vol_bar = self.query_one("#volbar", Static)
        except Exception:
            return
        target_seek, target_vol = self._target_ratios()
        if snap or not self._bars_ready or not self.animations_enabled:
            self._seek_shown = target_seek
            self._vol_shown = target_vol
            self._bars_ready = True
        pulse = self._knob_pulse()
        self._paint_bar(
            seek_bar,
            self._seek_shown,
            pulse=pulse,
            active=self.state.has_track,
        )
        self._paint_bar(
            vol_bar,
            self._vol_shown,
            pulse=0.0,
            active=bool(self.state.volume_available) and not self.state.muted,
        )

    def _eq_text(self, clock: float) -> Text:
        state = self.state
        if not state.has_track:
            return Text("")
        if not state.playing:
            return Text(EQ_BARS[0] * EQ_WIDTH, style=DIM)
        text = Text(no_wrap=True, overflow="crop")
        for i in range(EQ_WIDTH):
            wave_a = 0.5 + 0.5 * math.sin(clock * (5.2 + i * 0.9) + i * 1.7)
            wave_b = 0.5 + 0.5 * math.sin(clock * (7.3 - i * 0.35) + i * 0.6)
            level = clamp(0.22 + 0.78 * (0.6 * wave_a + 0.4 * wave_b))
            glyph = EQ_BARS[min(len(EQ_BARS) - 1, int(round(level * (len(EQ_BARS) - 1))))]
            text.append(glyph, style=f"bold {mix_hex(GREEN, GREEN_BRIGHT, level)}")
        return text

    def _refresh_track_markers(self) -> None:
        """Update the ▶ indicator in place without resetting highlight/scroll."""
        try:
            results = self.query_one("#results", OptionList)
            if results.display and self.view_tracks:
                count = results.option_count
                for idx, track in enumerate(self.view_tracks[:count]):
                    orig = (
                        self._view_row_indices[idx]
                        if idx < len(self._view_row_indices)
                        else idx
                    )
                    results.replace_option_prompt_at_index(idx, self._track_prompt(track, orig))
                results.refresh()
        except Exception:
            pass
        try:
            if self.queue_visible and self._queue_visible_tracks:
                queue = self.query_one("#queue", OptionList)
                if queue.display:
                    count = queue.option_count
                    for idx, track in enumerate(self._queue_visible_tracks[:count]):
                        orig = (
                            self._queue_view_indices[idx]
                            if idx < len(self._queue_view_indices)
                            else idx
                        )
                        queue.replace_option_prompt_at_index(idx, self._track_prompt(track, orig))
                    queue.refresh()
        except Exception:
            pass

    def _anim_tick(self) -> None:
        if self._stopping or not self.animations_enabled:
            return
        dt = ANIM_INTERVAL
        self._anim_clock += dt
        # Title flash on track change ------------------------------------------
        if self._title_flash > 0:
            self._title_flash = max(0.0, self._title_flash - dt * 2.4)
            self._paint_title()
        # Smooth seek / volume bars ---------------------------------------------
        try:
            target_seek, target_vol = self._target_ratios()
            if not self._bars_ready:
                self._seek_shown, self._vol_shown = target_seek, target_vol
                self._bars_ready = True
            else:
                seek_factor = 1.0 - math.exp(-dt * 9.0)
                vol_factor = 1.0 - math.exp(-dt * 16.0)
                self._seek_shown += (target_seek - self._seek_shown) * seek_factor
                self._vol_shown += (target_vol - self._vol_shown) * vol_factor
                if abs(target_seek - self._seek_shown) < 0.0004:
                    self._seek_shown = target_seek
                if abs(target_vol - self._vol_shown) < 0.0004:
                    self._vol_shown = target_vol
            seek_bar = self.query_one("#seekbar", Static)
            vol_bar = self.query_one("#volbar", Static)
            self._paint_bar(
                seek_bar,
                self._seek_shown,
                pulse=self._knob_pulse(),
                active=self.state.has_track,
            )
            self._paint_bar(
                vol_bar,
                self._vol_shown,
                pulse=0.0,
                active=bool(self.state.volume_available) and not self.state.muted,
            )
        except Exception:
            pass
        # Equalizer bars ----------------------------------------------------------
        try:
            self.query_one("#eq", Static).update(self._eq_text(self._anim_clock))
        except Exception:
            pass
        # Keep synced lyrics advancing smoothly between polls -------------------
        if self._lyrics_screen is not None and self.state.duration_ms > 0:
            try:
                self._lyrics_screen.update_position(
                    int(round(self._seek_shown * self.state.duration_ms))
                )
            except Exception:
                pass
        # Braille spinner while a search / playlist load is in flight ------------
        if self._view_loading:
            self._spin_time += dt
            if self._spin_time >= 0.085:
                self._spin_time = 0.0
                self._spin_index = (self._spin_index + 1) % len(SPINNER_FRAMES)
            try:
                hint = self.query_one("#results-empty", Static)
                if hint.display and self._empty_base_text:
                    hint.update(
                        Text(
                            f"{SPINNER_FRAMES[self._spin_index]} {self._empty_base_text}",
                            style=MUTED,
                        )
                    )
            except Exception:
                pass

    def _render_library(self) -> None:
        ol = self.query_one("#library", OptionList)
        hint = self.query_one("#library-empty", Static)
        ol.clear_options()
        pairs = list(enumerate(self.library_items))
        if self._filter_target == "library" and self._filter_text:
            needle = self._filter_text.lower()
            pairs = [
                (idx, item)
                for idx, item in pairs
                if needle in item.title.lower() or needle in item.meta.lower()
            ]
        self._library_view_indices = [idx for idx, _ in pairs]
        if pairs:
            options = [
                Option(self._library_prompt(item), id=f"lib{orig_idx}")
                for orig_idx, item in pairs
            ]
            ol.add_options(options)
            ol.display = True
            hint.display = False
            try:
                ol.highlighted = 0
            except Exception:
                pass
        else:
            ol.display = False
            hint.display = True
            message = (
                "No library items match this filter."
                if self.library_items and self._filter_text
                else "Your Library is empty."
            )
            hint.update(Text(message, style=MUTED))

    @staticmethod
    def _library_prompt(item: LibraryItem) -> Text:
        text = Text()
        text.append(item.title, style=f"bold {TEXT}")
        if item.meta:
            text.append("  ·  ", style=DIM)
            text.append(item.meta, style=MUTED)
        return text

    def _is_now_playing(self, track: Track) -> bool:
        state = self.state
        if not state.has_track or track.title != state.title:
            return False
        if track.artist and state.artist:
            return track.artist.strip().lower() == state.artist.strip().lower()
        return True

    def _track_prompt(self, track: Track, index: int | None = None) -> Text:
        current = self._is_now_playing(track)
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("▶ " if current else "  ", style=f"bold {GREEN_BRIGHT}")
        if index is not None:
            text.append(f"{index + 1:>3}  ", style=GREEN if current else DIM)
        text.append(track.title, style=f"bold {GREEN_BRIGHT if current else TEXT}")
        if track.artist:
            text.append("  ·  ", style=DIM)
            text.append(track.artist, style=GREEN if current else MUTED)
        if track.kind not in ("song", ""):
            text.append(f"  [{track.kind_label}]", style=DIM)
        return text

    def _compute_view_tracks(self) -> None:
        pairs = list(enumerate(self.view.rows))
        if self.view.source == "search" and self.search_type != "all":
            wanted = SEARCH_TYPE_KINDS.get(self.search_type)
            pairs = [(idx, track) for idx, track in pairs if track.kind == wanted]
        if self._filter_target == "results" and self._filter_text:
            needle = self._filter_text.lower()
            pairs = [
                (idx, track)
                for idx, track in pairs
                if needle in track.title.lower() or needle in track.artist.lower()
            ]
        self.view_tracks = [track for _, track in pairs]
        self._view_row_indices = [idx for idx, _ in pairs]

    def _update_view_filter_label(self) -> None:
        parts: list[str] = []
        if self.view.source == "search":
            label = dict(SEARCH_TYPES).get(self.search_type, "All")
            parts.append(f"Type: {label} ({len(self.view_tracks)}/{len(self.view.rows)})")
        if self._filter_target == "results" and self._filter_text:
            parts.append(f'Filter: "{self._filter_text}"')
        try:
            self.query_one("#view-filter", Static).update(
                Text("  ·  ".join(parts), style=f"bold {GREEN_BRIGHT}")
            )
        except Exception:
            pass

    def _render_results(
        self, empty_text: str | None = None, empty_kind: str | None = None
    ) -> None:
        if empty_text is not None:
            self._results_empty_text = empty_text
            self._results_empty_kind = empty_kind or "hint"
        empty_text = self._results_empty_text
        empty_kind = self._results_empty_kind
        ol = self.query_one("#results", OptionList)
        hint = self.query_one("#results-empty", Static)
        ol.clear_options()
        self._compute_view_tracks()
        self._update_view_filter_label()
        filtered = bool(
            (self._filter_target == "results" and self._filter_text)
            or (self.view.source == "search" and self.search_type != "all")
        )
        if self.view_tracks:
            options = [
                Option(
                    self._track_prompt(track, self._view_row_indices[idx]),
                    id=f"trk{idx}",
                )
                for idx, track in enumerate(self.view_tracks)
            ]
            self._empty_base_text = empty_text
            ol.add_options(options)
            ol.display = True
            hint.display = False
            try:
                ol.highlighted = 0
                ol.scroll_home(animate=False)
            except Exception:
                pass
        else:
            message = empty_text
            if self.view.rows and filtered:
                message = "No rows match the current filter."
            self._empty_base_text = message
            ol.display = False
            hint.display = bool(message)
            hint.update(Text(message, style=ERROR if empty_kind == "error" else MUTED))

    def _render_queue(self) -> None:
        if not self.queue_visible:
            return
        ol = self.query_one("#queue", OptionList)
        hint = self.query_one("#queue-empty", Static)
        ol.clear_options()
        pairs = list(enumerate(self.queue_tracks))
        if self._filter_target == "queue" and self._filter_text:
            needle = self._filter_text.lower()
            pairs = [
                (idx, track)
                for idx, track in pairs
                if needle in track.title.lower() or needle in track.artist.lower()
            ]
        self._queue_visible_tracks = [track for _, track in pairs]
        self._queue_view_indices = [idx for idx, _ in pairs]
        if self._queue_visible_tracks:
            options = [
                Option(
                    self._track_prompt(track, self._queue_view_indices[idx]),
                    id=f"q{idx}",
                )
                for idx, track in enumerate(self._queue_visible_tracks)
            ]
            ol.add_options(options)
            ol.display = True
            hint.display = False
            try:
                ol.highlighted = 0
            except Exception:
                pass
        else:
            ol.display = False
            hint.display = True
            message = (
                "No queue rows match this filter."
                if self.queue_tracks and self._filter_text
                else "Queue is empty."
            )
            hint.update(Text(message, style=MUTED))

    def _reset_filter_state(self) -> None:
        self._filter_text = ""
        self._filter_target = ""
        self._pre_filter_highlight = None
        self._pre_filter_scroll = 0
        try:
            filter_input = self.query_one("#filter", Input)
            filter_input.value = ""
            filter_input.display = False
        except Exception:
            pass

    def _show_view(
        self,
        view: ViewState,
        empty_text: str | None = None,
        *,
        loading: bool = False,
    ) -> None:
        self.view = view
        self.search_type = "all"
        if self._filter_target == "results":
            self._reset_filter_state()
        self.query_one("#view-title", Static).update(
            Text(view.title or "Spotify", style=f"bold {TEXT}")
        )
        self.query_one("#view-subtitle", Static).update(
            Text(view.subtitle or "", style=MUTED)
        )
        if empty_text is None:
            if view.source == "search":
                empty_text = "No results found. Try a different search."
            elif view.source == "playlist":
                empty_text = "No playable tracks were found in this view."
            else:
                empty_text = (
                    "Search for songs, artists or playlists, or open something "
                    "from Your Library."
                )
        self._view_loading = loading and not view.rows
        self._render_results(empty_text)

    def _show_view_error(self, title: str, message: str) -> None:
        self.view = ViewState(title=title, subtitle="", rows=[], source="")
        self.search_type = "all"
        if self._filter_target == "results":
            self._reset_filter_state()
        self._view_loading = False
        self.query_one("#view-title", Static).update(Text(title, style=f"bold {TEXT}"))
        self.query_one("#view-subtitle", Static).update(Text("", style=MUTED))
        self._render_results(f"Could not load this view: {message}", empty_kind="error")

    # -- view / action workers --------------------------------------------------
    def _submit_search(self, query: str, *, record: bool = True) -> None:
        q = query.strip()
        if not q:
            self._set_status("Type something to search for.", "warn")
            return
        if record:
            self._record_search(q)
        if not self._restoring_session:
            self._pending_library_restore = None
            self._pending_focus = ""
        self._last_view_meta = {"kind": "search", "query": q}
        if not self._restoring_session:
            self._save_session()
        self._view_seq += 1
        token = self._view_seq
        self._show_view(
            ViewState(title="Search results", subtitle=f"Searching for “{q}”...", rows=[], source="search"),
            empty_text="Searching Spotify...",
            loading=True,
        )
        self._set_status(f"Searching for “{q}”...", "info")
        self.query_one("#results", OptionList).focus()

        async def worker() -> None:
            try:
                view = await asyncio.to_thread(self.service.search, q)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if token == self._view_seq:
                    reason = self._friendly_error(exc)
                    self._show_view_error("Search results", reason)
                    self._set_status(f"Search failed: {reason}", "error")
                return
            if token != self._view_seq:
                return
            if not isinstance(view, ViewState):
                view = ViewState(title="Search results", subtitle="", rows=[], source="search")
            self._show_view(view)
            pending_type = getattr(self, "_pending_search_type", "")
            self._pending_search_type = ""
            if pending_type and pending_type != "all" and view.rows:
                self._set_search_type(pending_type)
            if view.rows:
                try:
                    self.query_one("#results", OptionList).focus()
                except Exception:
                    pass
                plural = "s" if len(view.rows) != 1 else ""
                self._set_status(
                    f"Found {len(view.rows)} result{plural} for “{q}”. "
                    "Enter plays or opens the highlighted item.",
                    "ok",
                )
            else:
                self._set_status(f"No results for “{q}”.", "warn")
            self._apply_pending_focus()

        self._spawn(worker())

    def _open_library_item(self, item: LibraryItem) -> None:
        if not self._restoring_session:
            self._pending_library_restore = None
            if not getattr(self, "_in_library_restore", False):
                self._pending_focus = ""
            self._last_view_meta = {
                "kind": "library",
                "title": item.title,
                "meta": item.meta,
                "item_kind": item.kind,
                "subtitle": item.subtitle,
                "count": item.count,
            }
            self._save_session()
        self._view_seq += 1
        token = self._view_seq
        self._show_view(
            ViewState(title=item.title, subtitle="Opening...", rows=[], source="playlist"),
            empty_text="Loading tracks...",
            loading=True,
        )
        self._set_status(f"Opening {item.title}...", "info")
        self.query_one("#results", OptionList).focus()

        async def worker() -> None:
            try:
                view = await asyncio.to_thread(self.service.open_library_item, item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if token == self._view_seq:
                    reason = self._friendly_error(exc)
                    self._show_view_error(item.title, reason)
                    self._set_status(f"Could not open {item.title}: {reason}", "error")
                return
            if token != self._view_seq:
                return
            if not isinstance(view, ViewState):
                view = ViewState(title=item.title, subtitle=item.meta, rows=[], source="playlist")
            self._show_view(view)
            if view.rows:
                try:
                    self.query_one("#results", OptionList).focus()
                except Exception:
                    pass
                self._set_status(
                    f"Opened {view.title} - {len(view.rows)} tracks. Press Enter to play.",
                    "ok",
                )
            else:
                self._set_status(f"Opened {view.title} - no playable tracks found.", "warn")
            self._apply_pending_focus()

        self._spawn(worker())

    def _open_href(self, track: Track) -> None:
        if not self._restoring_session:
            self._last_view_meta = {
                "kind": "href",
                "href": track.href,
                "title": track.title,
                "track_kind": track.kind,
            }
            self._save_session()
        self._view_seq += 1
        token = self._view_seq
        self._show_view(
            ViewState(title=track.title, subtitle="Opening...", rows=[], source="playlist"),
            empty_text="Loading tracks...",
            loading=True,
        )
        self._set_status(f"Opening {track.title}...", "info")
        self.query_one("#results", OptionList).focus()

        async def worker() -> None:
            try:
                view = await asyncio.to_thread(
                    self.service.open_href, track.href, track.title, track.kind_label
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if token == self._view_seq:
                    reason = self._friendly_error(exc)
                    self._show_view_error(track.title, reason)
                    self._set_status(f"Could not open {track.title}: {reason}", "error")
                return
            if token != self._view_seq:
                return
            if not isinstance(view, ViewState):
                view = ViewState(title=track.title, subtitle=track.kind_label, rows=[], source="playlist")
            self._show_view(view)
            if view.rows:
                try:
                    self.query_one("#results", OptionList).focus()
                except Exception:
                    pass
                self._set_status(
                    f"Opened {view.title} - {len(view.rows)} tracks. Press Enter to play.",
                    "ok",
                )
            else:
                self._set_status(
                    f"Opened {view.title} - nothing to play here.", "warn"
                )
            self._apply_pending_focus()

        self._spawn(worker())

    def _open_selected_result(self, index: int) -> None:
        if not (0 <= index < len(self.view_tracks)):
            return
        track = self.view_tracks[index]
        base_index = (
            self._view_row_indices[index]
            if index < len(self._view_row_indices)
            else index
        )
        if track.playable:
            self._play_track(track, base_index)
        elif track.href:
            self._open_href(track)
        else:
            self._set_status(
                f"{track.title} cannot be played from here.", "warn"
            )

    def _play_track(self, track: Track, index: int | None) -> None:
        self._set_status(f"Playing {track.title}...", "info")

        async def worker() -> None:
            try:
                result = await asyncio.to_thread(self.service.play_row, track, index)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._set_status(
                    f"Could not play {track.title}: {self._friendly_error(exc)}", "error"
                )
                return
            if isinstance(result, ActionResult):
                self._set_status(
                    result.message, "ok" if result.ok else "warn"
                )
                if result.ok:
                    await self._refresh_state_once()
            else:
                self._set_status(f"Could not play {track.title}.", "warn")

        self._spawn(worker())

    def _run_action(
        self,
        label: str,
        fn: Callable[[], Any],
        *,
        after_ok: Callable[[], None] | None = None,
    ) -> None:
        self._set_status(f"{label}...", "info")

        async def worker() -> None:
            try:
                result = await asyncio.to_thread(fn)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._set_status(
                    f"{label} failed: {self._friendly_error(exc)}", "error"
                )
                return
            if isinstance(result, ActionResult):
                self._set_status(result.message, "ok" if result.ok else "warn")
                if result.ok:
                    if after_ok is not None:
                        after_ok()
                    await self._refresh_state_once()
                return
            if result is False or result is None:
                self._set_status(f"{label} is not available right now.", "warn")
                return
            await self._refresh_state_once()

        self._spawn(worker())

    # -- availability helpers ---------------------------------------------------
    def _logged_in(self) -> bool:
        if not self.state.logged_in:
            self._set_status(
                "Not connected yet. Log in to Spotify in the Brave window.", "warn"
            )
            return False
        return True

    # -- queue ------------------------------------------------------------------
    def _toggle_queue_visible(
        self, visible: bool | None = None, *, persist: bool = True
    ) -> None:
        want = (not self.queue_visible) if visible is None else bool(visible)
        if want == self.queue_visible:
            return
        self.queue_visible = want
        if persist:
            self._queue_choice_touched = True
            if not self._restoring_session:
                self._save_session()
        panel = self.query_one("#queue-panel")
        panel.display = want
        if want:
            # If the user explicitly opens the queue on a narrow terminal we
            # keep it open until they close it.
            self._queue_pinned_narrow = self.size.width < 104
            self.queue_tracks = []
            self._render_queue()
            self._set_status("Opening queue...", "info")
            self._spawn(self._sync_spotify_queue(True))
        else:
            if self._filter_target == "queue":
                self._clear_active_filter()
            self._queue_pinned_narrow = False
            self.queue_tracks = []
            self._spawn(self._sync_spotify_queue(False))
            self._set_status("Queue hidden.", "info")

    async def _sync_spotify_queue(self, want_open: bool) -> None:
        try:
            if want_open:
                st = await asyncio.to_thread(self.service.get_state)
                if not st.queue_open:
                    self._spotify_queue_opened_by_us = True
                    ok = await asyncio.to_thread(self.service.set_queue_open, True)
                    if not ok:
                        if self.queue_visible:
                            self._set_status(
                                "Could not open Spotify's queue panel.", "warn"
                            )
                        return
                if self.queue_visible:
                    await self._refresh_queue_once()
                    if self.queue_visible:
                        count = len(self.queue_tracks)
                        detail = f" ({count} rows)" if count else ""
                        self._set_status(f"Queue shown{detail}.", "ok")
            else:
                if self._spotify_queue_opened_by_us:
                    await asyncio.to_thread(self.service.set_queue_open, False)
                    self._spotify_queue_opened_by_us = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if want_open and self.queue_visible:
                self._set_status(
                    f"Could not open Spotify's queue: {self._friendly_error(exc)}",
                    "warn",
                )

    async def _refresh_queue_once(self) -> None:
        if not self.queue_visible:
            return
        try:
            queue = await asyncio.to_thread(self.service.get_queue)
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        if not self.queue_visible or not isinstance(queue, QueueState):
            return
        if not queue.open:
            try:
                ok = await asyncio.to_thread(self.service.set_queue_open, True)
            except Exception:
                ok = False
            if ok:
                self._spotify_queue_opened_by_us = True
                try:
                    queue = await asyncio.to_thread(self.service.get_queue)
                except Exception:
                    return
                if not isinstance(queue, QueueState):
                    return
        rows = list(queue.rows)
        if rows != self.queue_tracks:
            self.queue_tracks = rows
            self._render_queue()

    # -- option list events -------------------------------------------------------
    @on(OptionList.OptionSelected)
    def _on_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        list_id = event.option_list.id
        idx = event.option_index
        if list_id == "results":
            self._open_selected_result(idx)
        elif list_id == "library":
            base_idx = (
                self._library_view_indices[idx]
                if idx < len(self._library_view_indices)
                else idx
            )
            if 0 <= base_idx < len(self.library_items):
                self._open_library_item(self.library_items[base_idx])

    @on(Input.Submitted, "#search")
    def _on_search_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._submit_search(event.value)
        self.query_one("#results", OptionList).focus()

    @on(Input.Changed, "#search")
    def _on_search_changed(self, event: Input.Changed) -> None:
        # Typing manually leaves history browsing mode; programmatic history
        # navigation is wrapped in search.prevent(Input.Changed).
        self._history_index = None
        self._history_draft = event.value

    @on(Input.Changed, "#filter")
    def _on_filter_changed(self, event: Input.Changed) -> None:
        if not self._filter_target:
            return
        self._filter_text = event.value.strip()
        if self._filter_target == "library":
            self._render_library()
            shown, total = len(self._library_view_indices), len(self.library_items)
        elif self._filter_target == "queue":
            self._render_queue()
            shown, total = len(self._queue_visible_tracks), len(self.queue_tracks)
        else:
            self._render_results()
            shown, total = len(self.view_tracks), len(self.view.rows)
        if self._filter_text:
            self._set_status(
                f'Filter "{self._filter_text}" — {shown} of {total} rows shown.', "info"
            )
        else:
            self._set_status("Filter cleared.", "info")

    @on(Input.Submitted, "#filter")
    def _on_filter_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        target = self._filter_target or "results"
        self._focus_list(target)
        if self._filter_text:
            self._set_status(
                f'Filter "{self._filter_text}" active — press Esc to clear.', "info"
            )

    # -- key actions ------------------------------------------------------------
    def action_focus_search(self) -> None:
        search = self.query_one("#search", Input)
        search.focus()

    def _focus_list(self, target: str) -> None:
        try:
            self.query_one(f"#{target}", OptionList).focus()
        except Exception:
            pass

    def _clear_active_filter(self, *, focus_list: bool = False) -> None:
        target = self._filter_target or "results"
        saved_highlight = self._pre_filter_highlight
        saved_scroll = self._pre_filter_scroll
        self._pre_filter_highlight = None
        self._pre_filter_scroll = 0
        self._filter_text = ""
        self._filter_target = ""
        try:
            filter_input = self.query_one("#filter", Input)
            filter_input.value = ""
            filter_input.display = False
        except Exception:
            pass
        if target == "library":
            self._render_library()
        elif target == "queue":
            self._render_queue()
        else:
            self._render_results()
        if focus_list:
            self._focus_list(target)
        try:
            ol = self.query_one(f"#{target}", OptionList)
            if saved_highlight is not None and ol.display and ol.option_count:
                ol.highlighted = max(0, min(ol.option_count - 1, saved_highlight))
                if saved_scroll:
                    try:
                        ol.scroll_to(y=saved_scroll, animate=False)
                    except Exception:
                        ol.scroll_to_highlight()
                else:
                    ol.scroll_to_highlight()
        except Exception:
            pass

    def action_quick_filter(self) -> None:
        if isinstance(self.focused, Input):
            return
        if len(self.screen_stack) > 1:
            return
        focused = self.focused
        target = "results"
        if isinstance(focused, OptionList) and focused.id in ("results", "library", "queue"):
            target = focused.id
        if self._filter_target or self._filter_text:
            self._clear_active_filter()
        self._pre_filter_highlight = None
        self._pre_filter_scroll = 0
        try:
            target_ol = self.query_one(f"#{target}", OptionList)
            if target_ol.display and target_ol.option_count:
                self._pre_filter_highlight = target_ol.highlighted
                try:
                    self._pre_filter_scroll = int(target_ol.scroll_y or 0)
                except Exception:
                    self._pre_filter_scroll = 0
        except Exception:
            pass
        self._filter_target = target
        self._filter_return_focus = target
        try:
            filter_input = self.query_one("#filter", Input)
            filter_input.placeholder = f"Filter {target}...  (Esc clears)"
            filter_input.value = ""
            filter_input.display = True
            filter_input.focus()
        except Exception:
            return
        self._set_status(
            "Type to filter this list (Esc clears, Enter keeps it).", "info"
        )

    def _set_search_type(self, kind: str) -> None:
        if isinstance(self.focused, Input):
            return
        if self.view.source != "search":
            self._set_status("Search first to filter results by type.", "warn")
            return
        labels = dict(SEARCH_TYPES)
        if kind not in labels:
            return
        self.search_type = kind
        self._render_results()
        if not self._restoring_session:
            self._save_session()
        self._set_status(
            f"Search type: {labels[kind]} — showing {len(self.view_tracks)} of {len(self.view.rows)} results.",
            "info",
        )

    def action_search_type_all(self) -> None:
        self._set_search_type("all")

    def action_search_type_songs(self) -> None:
        self._set_search_type("songs")

    def action_search_type_albums(self) -> None:
        self._set_search_type("albums")

    def action_search_type_artists(self) -> None:
        self._set_search_type("artists")

    def action_search_type_playlists(self) -> None:
        self._set_search_type("playlists")

    def action_search_type_episodes(self) -> None:
        self._set_search_type("episodes")

    def action_cycle_search_type(self) -> None:
        keys = [key for key, _ in SEARCH_TYPES]
        if self.search_type not in keys:
            idx = 0
        else:
            idx = (keys.index(self.search_type) + 1) % len(keys)
        self._set_search_type(keys[idx])

    def action_refresh_library(self) -> None:
        self._set_status("Refreshing Your Library...", "info")
        self._spawn(self._refresh_library(announce=True))

    # -- row context actions -----------------------------------------------------
    def _current_row_context(
        self,
    ) -> tuple[str, Track | LibraryItem | None, int | None]:
        focused = self.focused
        target = "results"
        if isinstance(focused, OptionList) and focused.id in (
            "results",
            "library",
            "queue",
        ):
            target = focused.id
        if target == "library":
            try:
                ol = self.query_one("#library", OptionList)
            except Exception:
                return target, None, None
            idx = ol.highlighted
            if idx is None or not (0 <= idx < len(self._library_view_indices)):
                return target, None, None
            base = self._library_view_indices[idx]
            if not (0 <= base < len(self.library_items)):
                return target, None, None
            return target, self.library_items[base], base
        if target == "queue":
            if not self.queue_visible:
                return target, None, None
            try:
                ol = self.query_one("#queue", OptionList)
            except Exception:
                return target, None, None
            idx = ol.highlighted
            if idx is None or not (0 <= idx < len(self._queue_visible_tracks)):
                return target, None, None
            base = (
                self._queue_view_indices[idx]
                if idx < len(self._queue_view_indices)
                else idx
            )
            return target, self._queue_visible_tracks[idx], base
        try:
            ol = self.query_one("#results", OptionList)
        except Exception:
            return target, None, None
        idx = ol.highlighted
        if idx is None or not (0 <= idx < len(self.view_tracks)):
            return target, None, None
        base = (
            self._view_row_indices[idx]
            if idx < len(self._view_row_indices)
            else idx
        )
        return target, self.view_tracks[idx], base

    def _track_context_actions(
        self, track: Track, source: str
    ) -> list[tuple[str, str]]:
        actions: list[tuple[str, str]] = []
        if track.kind in ("song", "episode"):
            actions.append(("play_next", "Play next"))
            actions.append(("queue_add", "Add to queue"))
            if track.kind == "song":
                actions.append(("playlist_add", "Add to playlist…"))
                actions.append(("go_album", "Go to album"))
                actions.append(("go_artist", "Go to artist"))
            actions.append(("copy_link", "Copy Spotify link"))
            actions.append(("copy_title", "Copy Artist — Title"))
            if source == "queue":
                actions.append(("queue_move_up", "Move up in queue"))
                actions.append(("queue_move_down", "Move down in queue"))
                actions.append(("queue_remove", "Remove from queue"))
            if track.kind == "song":
                actions.append(("like_row", "Add to / remove from Liked Songs"))
        else:
            actions.append(("open", "Open"))
            actions.append(("copy_link", "Copy Spotify link"))
            actions.append(("copy_title", "Copy Artist — Title"))
        return actions

    def action_context_menu(self) -> None:
        if isinstance(self.focused, Input):
            return
        if len(self.screen_stack) > 1:
            return
        if not self._logged_in():
            return
        target, item, index = self._current_row_context()
        if item is None:
            self._set_status(
                "Highlight a row first, then press a for context actions.", "warn"
            )
            return
        self._context_return_focus = target
        if isinstance(item, LibraryItem):
            screen = ChoiceScreen(
                "LIBRARY ACTIONS",
                item.title,
                item.meta,
                [("open", "Open"), ("refresh_library", "Refresh Your Library")],
            )
            self._clear_main_cover_overlay()
            self.push_screen(
                screen,
                callback=lambda action: (
                    self._redraw_main_cover_overlay(),
                    self._on_library_action(action, item),
                ),
            )
            return
        actions = self._track_context_actions(item, target)
        if not actions:
            self._set_status(
                f"No actions are available for {item.title}.", "warn"
            )
            return
        screen = ChoiceScreen(
            "TRACK ACTIONS",
            item.title,
            item.artist or item.kind_label,
            actions,
        )
        def on_track_choice(action: str | None) -> None:
            self._on_track_action(action, item, index, target)
            if len(self.screen_stack) == 1:
                self._redraw_main_cover_overlay()

        self._clear_main_cover_overlay()
        self.push_screen(screen, callback=on_track_choice)

    def _on_library_action(
        self, action: str | None, item: LibraryItem
    ) -> None:
        self._focus_list(self._context_return_focus)
        if action is None:
            return
        if action == "open":
            self._open_library_item(item)
        elif action == "refresh_library":
            self.action_refresh_library()

    def _on_track_action(
        self,
        action: str | None,
        track: Track,
        index: int | None,
        source: str,
    ) -> None:
        self._focus_list(self._context_return_focus)
        if action is None:
            return
        if action == "copy_link":
            self._copy_track_link(track)
            return
        if action == "copy_title":
            label = f"{track.artist} — {track.title}" if track.artist else track.title
            self._copy_plain_text(label, "Copied track title.")
            return
        if action == "open":
            if track.href:
                self._open_href(track)
            else:
                self._set_status(
                    "This row has no Spotify link to open.", "warn"
                )
            return
        if action == "playlist_add":
            self._open_playlist_picker(track, index, source)
            return
        if action == "go_album":
            self._open_related(track, "album", index, source)
            return
        if action == "go_artist":
            self._open_related(track, "artist", index, source)
            return
        if action == "play_next":
            self._run_action(
                "Play next",
                lambda: self.service.play_next(track, index, source),
            )
            return
        if action == "queue_add":
            self._run_action(
                "Add to queue",
                lambda: self.service.add_to_queue(track, index, source),
            )
            return
        if action == "like_row":
            if self._ad_blocked():
                return
            self._run_action(
                "Like",
                lambda: self.service.toggle_row_like(track, index, source),
                after_ok=self._invalidate_library,
            )
            return
        if action == "queue_remove":
            if self._logged_in():
                self._queue_remove_track(track, index)
            return
        if action in ("queue_move_up", "queue_move_down"):
            if self._logged_in():
                delta = -1 if action == "queue_move_up" else 1
                base = index if index is not None else 0
                self._queue_move_track(track, base, delta)
            return

    def _playlist_choices(self) -> list[str]:
        names: list[str] = []
        for item in self.library_items:
            is_playlist = (
                item.kind.lower() == "playlist"
                or item.meta.lower().startswith("playlist")
            )
            if is_playlist and item.title and item.title not in names:
                names.append(item.title)
        return names

    def _open_playlist_picker(
        self, track: Track, index: int | None, source: str
    ) -> None:
        names = self._playlist_choices()
        if not names:
            self._set_status(
                "No playlists found in Your Library to add this track to.",
                "warn",
            )
            return
        self._context_return_focus = source
        options = [(f"pl{i}", name) for i, name in enumerate(names)]
        screen = ChoiceScreen(
            "ADD TO PLAYLIST",
            track.title,
            track.artist or "Choose a playlist from Your Library",
            options,
        )

        def on_choice(choice: str | None) -> None:
            self._redraw_main_cover_overlay()
            self._focus_list(source)
            if choice is None:
                return
            try:
                chosen = names[int(choice[2:])]
            except (ValueError, IndexError):
                return
            self._run_action(
                f"Add to {chosen}",
                lambda: self.service.add_to_playlist(
                    track, chosen, index, source
                ),
            )

        self.push_screen(screen, callback=on_choice)

    def _copy_plain_text(self, value: str, ok_message: str) -> None:
        async def worker() -> None:
            try:
                ok, detail = await asyncio.to_thread(copy_text, value)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._set_status(f"Could not copy: {exc}", "error")
                return
            self._set_status(ok_message if ok else detail, "ok" if ok else "warn")

        self._spawn(worker())

    def _copy_track_link(self, track: Track) -> None:
        href = track.href
        if not href and self._is_now_playing(track):
            href = self.state.track_href
        if not href:
            self._set_status(
                "This row has no Spotify link available.", "warn"
            )
            return
        url = page_url(href)
        self._set_status("Copying Spotify link...", "info")

        async def worker() -> None:
            try:
                ok, message = await asyncio.to_thread(copy_text, url)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._set_status(
                    f"Could not copy link: {self._friendly_error(exc)}",
                    "warn",
                )
                return
            self._set_status(message, "ok" if ok else "warn")

        self._spawn(worker())

    def _open_related(
        self,
        track: Track,
        target: str,
        index: int | None,
        source: str,
    ) -> None:
        self._view_seq += 1
        token = self._view_seq
        label = target.title()
        title = f"{track.title} — {label}" if track.title else label
        self._show_view(
            ViewState(
                title=title,
                subtitle=f"Opening {label.lower()}...",
                rows=[],
                source="playlist",
            ),
            empty_text=f"Loading {label.lower()}...",
            loading=True,
        )
        self._set_status(
            f"Opening {label.lower()} for {track.title}...", "info"
        )
        self.query_one("#results", OptionList).focus()

        async def worker() -> None:
            try:
                view = await asyncio.to_thread(
                    self.service.open_related,
                    track,
                    target,
                    index,
                    source,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if token == self._view_seq:
                    reason = self._friendly_error(exc)
                    self._show_view_error(label, reason)
                    self._set_status(
                        f"Could not open {label.lower()}: {reason}", "error"
                    )
                return
            if token != self._view_seq:
                return
            if not isinstance(view, ViewState):
                view = ViewState(
                    title=title, subtitle=label, rows=[], source="playlist"
                )
            self._show_view(view)
            if view.rows:
                try:
                    self.query_one("#results", OptionList).focus()
                except Exception:
                    pass
                self._set_status(
                    f"Opened {view.title} - {len(view.rows)} tracks. Press Enter to play.",
                    "ok",
                )
            else:
                self._set_status(
                    f"Opened {view.title} - nothing to play here.", "warn"
                )

        self._spawn(worker())

    # -- queue row actions -------------------------------------------------------
    def _queue_selected(self) -> tuple[Track, int, int] | None:
        if not self.queue_visible or isinstance(self.focused, Input):
            return None
        if not isinstance(self.focused, OptionList) or self.focused.id != "queue":
            return None
        idx = self.focused.highlighted
        if idx is None or not (0 <= idx < len(self._queue_visible_tracks)):
            return None
        base = (
            self._queue_view_indices[idx]
            if idx < len(self._queue_view_indices)
            else idx
        )
        return self._queue_visible_tracks[idx], base, idx

    def _focus_queue_row(self, vis_index: int | None) -> None:
        if not self.queue_visible:
            return
        try:
            ol = self.query_one("#queue", OptionList)
            if not ol.display or ol.option_count <= 0:
                return
            idx = 0 if vis_index is None else vis_index
            ol.highlighted = max(0, min(ol.option_count - 1, idx))
            ol.scroll_to_highlight()
            ol.focus()
        except Exception:
            pass

    def action_queue_remove_row(self) -> None:
        if isinstance(self.focused, Input):
            return
        if len(self.screen_stack) > 1:
            return
        selected = self._queue_selected()
        if selected is None:
            if self.queue_visible:
                self._set_status(
                    "Focus the queue panel (Tab) and highlight a row to remove it.",
                    "warn",
                )
            return
        if not self._logged_in():
            return
        track, base, vis = selected
        self._queue_remove_track(track, base, vis)

    def action_queue_move_up(self) -> None:
        self._queue_move_action(-1)

    def action_queue_move_down(self) -> None:
        self._queue_move_action(1)

    def _queue_move_action(self, delta: int) -> None:
        if isinstance(self.focused, Input):
            return
        if len(self.screen_stack) > 1:
            return
        selected = self._queue_selected()
        if selected is None:
            if self.queue_visible:
                self._set_status(
                    "Focus the queue panel (Tab) and highlight a row to reorder it.",
                    "warn",
                )
            return
        if not self._logged_in():
            return
        track, base, vis = selected
        self._queue_move_track(track, base, delta, vis)

    def _queue_remove_track(
        self, track: Track, base_index: int, vis_index: int | None = None
    ) -> None:
        if getattr(self, "_queue_editing", False):
            self._set_status("Wait for the current queue edit to finish.", "info")
            return
        if vis_index is None:
            try:
                vis_index = self._queue_view_indices.index(base_index)
            except ValueError:
                vis_index = 0
        self._queue_editing = True
        self._set_status(
            f"Removing {track.title} from the queue...", "info"
        )

        async def worker() -> None:
            try:
                try:
                    result = await asyncio.to_thread(
                        self.service.remove_queue_row, track, base_index
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._set_status(
                        f"Could not remove {track.title}: {self._friendly_error(exc)}",
                        "error",
                    )
                    return
                if isinstance(result, ActionResult):
                    self._set_status(result.message, "ok" if result.ok else "warn")
                    if result.ok:
                        await self._refresh_queue_once()
                        self._focus_queue_row(vis_index)
                else:
                    self._set_status(
                        f"Could not remove {track.title} from the queue.", "warn"
                    )
            finally:
                self._queue_editing = False

        self._spawn(worker())

    def _queue_move_track(
        self,
        track: Track,
        base_index: int,
        delta: int,
        vis_index: int | None = None,
    ) -> None:
        if not delta:
            return
        if getattr(self, "_queue_editing", False):
            self._set_status("Wait for the current queue edit to finish.", "info")
            return
        if vis_index is None:
            try:
                vis_index = self._queue_view_indices.index(base_index)
            except ValueError:
                vis_index = base_index
        if self._filter_target == "queue" and self._filter_text:
            target_vis = vis_index + delta
            if not (0 <= target_vis < len(self._queue_view_indices)):
                self._set_status(
                    "That queue row cannot be moved further.", "warn"
                )
                return
            target_base = self._queue_view_indices[target_vis]
            delta_base = target_base - base_index
            new_vis = target_vis
        else:
            target_base = base_index + delta
            if not (0 <= target_base < len(self.queue_tracks)):
                self._set_status(
                    "That queue row cannot be moved further.", "warn"
                )
                return
            delta_base = delta
            new_vis = vis_index + delta
        if not delta_base:
            return
        direction = "up" if delta < 0 else "down"
        self._queue_editing = True
        self._set_status(
            f"Moving {track.title} {direction} in the queue...", "info"
        )

        async def worker() -> None:
            try:
                try:
                    result = await asyncio.to_thread(
                        self.service.move_queue_row,
                        track,
                        base_index,
                        delta_base,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._set_status(
                        f"Could not move {track.title}: {self._friendly_error(exc)}",
                        "error",
                    )
                    return
                if isinstance(result, ActionResult):
                    self._set_status(result.message, "ok" if result.ok else "warn")
                    if result.ok:
                        await self._refresh_queue_once()
                        new_base = base_index + delta_base
                        try:
                            highlight = self._queue_view_indices.index(new_base)
                        except ValueError:
                            highlight = new_vis
                        self._focus_queue_row(highlight)
                else:
                    self._set_status(
                        f"Could not move {track.title} in the queue.", "warn"
                    )
            finally:
                self._queue_editing = False

        self._spawn(worker())

    # -- list navigation ---------------------------------------------------------
    def _nav_list(self) -> OptionList | None:
        if isinstance(self.focused, Input):
            return None
        if isinstance(self.focused, OptionList):
            return self.focused
        return None

    def _move_nav(self, mode: str) -> None:
        ol = self._nav_list()
        if ol is None or ol.option_count <= 0:
            return
        count = ol.option_count
        current = ol.highlighted if ol.highlighted is not None else 0
        if mode == "up":
            ol.action_cursor_up()
            return
        if mode == "down":
            ol.action_cursor_down()
            return
        if mode == "home":
            ol.highlighted = 0
            try:
                ol.scroll_home(animate=False)
            except Exception:
                pass
            return
        if mode == "end":
            ol.highlighted = count - 1
            try:
                ol.scroll_end(animate=False)
            except Exception:
                pass
            return
        visible_rows = max(1, (ol.size.height or 10) - 1)
        if mode in ("half_down", "half_up"):
            step = max(1, visible_rows // 2)
        else:
            step = max(1, visible_rows - 1)
        delta = step if mode.endswith("down") else -step
        target = max(0, min(count - 1, current + delta))
        ol.highlighted = target
        try:
            ol.scroll_to_highlight()
        except Exception:
            pass

    def action_list_down(self) -> None:
        self._move_nav("down")

    def action_list_up(self) -> None:
        self._move_nav("up")

    def action_list_home(self) -> None:
        self._move_nav("home")

    def action_list_end(self) -> None:
        self._move_nav("end")

    def action_list_half_down(self) -> None:
        self._move_nav("half_down")

    def action_list_half_up(self) -> None:
        self._move_nav("half_up")

    def action_list_page_down(self) -> None:
        self._move_nav("page_down")

    def action_list_page_up(self) -> None:
        self._move_nav("page_up")

    def action_jump_now_playing(self) -> None:
        if isinstance(self.focused, Input):
            return
        if not self.state.has_track:
            self._set_status("Nothing is playing right now.", "warn")
            return
        focused = self.focused
        target = focused.id if isinstance(focused, OptionList) and focused.id else "results"
        if target == "library":
            self._set_status(
                "Your Library lists collections, not tracks — press p from results or the queue.",
                "warn",
            )
            return
        try:
            if target == "queue" and self.queue_visible:
                ol = self.query_one("#queue", OptionList)
                tracks = self._queue_visible_tracks
            else:
                ol = self.query_one("#results", OptionList)
                tracks = self.view_tracks
        except Exception:
            return
        for idx, track in enumerate(tracks):
            if self._is_now_playing(track):
                try:
                    ol.highlighted = idx
                    ol.scroll_to_highlight()
                except Exception:
                    pass
                self._set_status(f"Jumped to now playing: {track.title}.", "ok")
                return
        self._set_status(
            f"Now playing “{self.state.title}” is not in this list.", "warn"
        )

    # -- terminal title, notifications and session state -------------------------
    def _write_terminal(self, data: str) -> None:
        try:
            driver = getattr(self, "_driver", None)
            if driver is not None:
                driver.write(data)
        except Exception:
            pass

    def _apply_terminal_title(
        self, state: PlayerState | None = None, *, force: bool = False
    ) -> None:
        if not self.terminal_title_enabled:
            return
        text = terminal_title_text(
            state if state is not None else self.state,
            include_progress=self.title_progress_enabled,
        )
        self._terminal_title.update(text, force=force)

    def _restore_terminal_title(self) -> None:
        if self.terminal_title_enabled:
            self._terminal_title.restore()

    def _maybe_notify_track_change(
        self, previous: PlayerState, state: PlayerState
    ) -> None:
        if not self.notifications_enabled:
            return
        # Only genuine track changes while logged in: never on startup/login,
        # pause/resume, or poll errors.
        if not previous.logged_in or not state.logged_in:
            return
        if not previous.has_track or not state.has_track:
            return
        old_id = (previous.title, previous.artist, previous.cover)
        new_id = (state.title, state.artist, state.cover)
        if old_id == new_id:
            return
        title, artist = state.title, state.artist

        async def notify_worker() -> None:
            try:
                result = await asyncio.to_thread(send_notification, title, artist)
            except asyncio.CancelledError:
                raise
            except Exception:
                return
            if self._stopping or result.delivered:
                return
            if result.error == "no notifier found":
                if not self._notifier_unavailable_noted:
                    self._notifier_unavailable_noted = True
                    try:
                        self.log.warning(
                            "desktop notifications enabled but no notifier was found"
                        )
                    except Exception:
                        pass
                    self._set_status(
                        "Desktop notifications unavailable: no notifier found "
                        "(install notify-send or osascript).",
                        "warn",
                    )
            else:
                try:
                    self.log.warning(
                        f"desktop notification failed ({result.notifier}): {result.error}"
                    )
                except Exception:
                    pass

        self._spawn(notify_worker())

    def _set_lyrics_auto_scroll(self, value: bool) -> None:
        self._lyrics_auto_scroll = bool(value)
        self._lyrics_pref_touched = True
        self._save_session()

    def _record_search(self, query: str) -> None:
        q = query.strip()
        if not q:
            return
        self.search_history = push_history(self.search_history, q)
        self._history_index = None
        self._history_draft = ""
        if not self._restoring_session:
            self._save_session()

    def _history_navigate(self, step: int) -> None:
        if not self.search_history:
            return
        try:
            search = self.query_one("#search", Input)
        except Exception:
            return
        if self._history_index is None:
            if step > 0:
                return
            self._history_draft = search.value
            idx = len(self.search_history) - 1
            # If the box already shows the newest entry, Up jumps to the
            # previous one instead of appearing to do nothing.
            if (
                len(self.search_history) > 1
                and search.value.strip() == self.search_history[-1]
            ):
                idx -= 1
        else:
            idx = self._history_index + step
            if idx >= len(self.search_history):
                self._history_index = None
                with search.prevent(Input.Changed):
                    search.value = self._history_draft
                    search.cursor_position = len(search.value)
                return
            idx = max(0, idx)
        self._history_index = idx
        with search.prevent(Input.Changed):
            search.value = self.search_history[idx]
            search.cursor_position = len(search.value)

    def _current_panel_id(self) -> str:
        focused = self.focused
        widget_id = getattr(focused, "id", None)
        if widget_id in ("search", "results", "library", "queue"):
            return widget_id
        return "results"

    def _build_session_state(self) -> SessionState:
        last_query = ""
        try:
            last_query = self.query_one("#search", Input).value.strip()
        except Exception:
            pass
        focus = self._current_panel_id()
        if focus == "results":
            focus = ""
        queue_visible = (
            self.queue_visible
            if (self._queue_choice_touched or self.queue_visible)
            else None
        )
        return SessionState(
            last_query=last_query,
            search_history=list(self.search_history),
            last_view=dict(self._last_view_meta),
            focus=focus,
            queue_visible=queue_visible,
            cover_protocol=self._cover_protocol_pref,
            lyrics_auto_scroll=self._lyrics_auto_scroll,
            search_type=self.search_type,
        )

    def _save_session(self) -> None:
        if self._restoring_session:
            return
        try:
            state = self._build_session_state()
            if state == self._session:
                return
            if save_session(state):
                self._session = state
        except Exception:
            pass

    def _apply_pending_focus(self) -> None:
        target = self._pending_focus
        if not target:
            return
        if self._pending_library_restore is not None:
            return
        self._pending_focus = ""
        try:
            if target == "search":
                self.query_one("#search", Input).focus()
            elif target == "library":
                sidebar = self.query_one("#sidebar")
                if sidebar.display:
                    self.query_one("#library", OptionList).focus()
                else:
                    self.query_one("#results", OptionList).focus()
            elif target == "queue":
                if self.queue_visible and self.query_one("#queue-panel").display:
                    self.query_one("#queue", OptionList).focus()
                else:
                    self.query_one("#results", OptionList).focus()
            else:
                self.query_one("#results", OptionList).focus()
        except Exception:
            pass

    def _try_restore_library_view(self) -> bool:
        wanted = self._pending_library_restore
        if wanted is None:
            return False
        found: LibraryItem | None = None
        title_low = wanted.title.strip().lower()
        for item in self.library_items:
            if item.title.strip().lower() != title_low:
                continue
            if wanted.kind and item.kind and item.kind != wanted.kind:
                continue
            found = item
            break
        if found is not None:
            self._pending_library_restore = None
            self._last_view_meta = {
                "kind": "library",
                "title": found.title,
                "meta": found.meta,
                "item_kind": found.kind,
                "subtitle": found.subtitle,
                "count": found.count,
            }
            self._in_library_restore = True
            try:
                self._open_library_item(found)
            finally:
                self._in_library_restore = False
            return True
        if self._library_loaded:
            self._pending_library_restore = None
            self._apply_pending_focus()
        return False

    def _apply_session_restore(self) -> None:
        if self._session_restored:
            return
        self._session_restored = True
        session = self._session
        self._restoring_session = True
        try:
            if session.last_query:
                try:
                    self.query_one("#search", Input).value = session.last_query
                except Exception:
                    pass
            if session.queue_visible is not None:
                self._config_queue_pending = False
                self._queue_choice_touched = True
                if session.queue_visible != self.queue_visible:
                    self._toggle_queue_visible(session.queue_visible)
            view = dict(session.last_view)
            view_inflight = False
            if view:
                self._last_view_meta = view
                kind = view.get("kind")
                if kind == "search":
                    query = view.get("query") or session.last_query
                    if query:
                        try:
                            self.query_one("#search", Input).value = query
                        except Exception:
                            pass
                        self._pending_search_type = session.search_type
                        self._submit_search(query, record=False)
                        view_inflight = True
                elif kind == "library" and view.get("title"):
                    self._pending_library_restore = LibraryItem(
                        title=view.get("title", ""),
                        meta=view.get("meta", ""),
                        kind=view.get("item_kind", ""),
                        subtitle=view.get("subtitle", ""),
                        count=view.get("count", ""),
                    )
                    if self._try_restore_library_view():
                        view_inflight = True
                    elif self._pending_library_restore is not None:
                        # Wait for Your Library to finish loading.
                        view_inflight = True
                elif kind == "href" and view.get("href"):
                    self._open_href(
                        Track(
                            title=view.get("title", "") or "Spotify",
                            href=view.get("href", ""),
                            kind=view.get("track_kind", "") or "playlist",
                        )
                    )
                    view_inflight = True
            self._pending_focus = session.focus
            if self._pending_focus and not view_inflight:
                self._apply_pending_focus()
        finally:
            self._restoring_session = False

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        if (
            self._session_restored
            and not self._restoring_session
            and not getattr(self, "_stopping", False)
        ):
            self._save_session()

    # -- command palette ---------------------------------------------------------
    def action_command_palette(self) -> None:
        if isinstance(self.focused, Input):
            return
        if len(self.screen_stack) > 1:
            return
        self._palette_return_focus = self.focused
        self.push_screen(CommandPaletteScreen(), callback=self._on_palette_closed)

    def _on_palette_closed(self, result: tuple[str, str] | None) -> None:
        target = self._palette_return_focus
        self._palette_return_focus = None
        if target is not None:
            try:
                if getattr(target, "is_mounted", False) and getattr(target, "display", True):
                    target.focus()
                else:
                    self._focus_list("results")
            except Exception:
                pass
        if result is None:
            return
        cmd_id, args = result
        if not cmd_id:
            self._set_status(f'No matching command for “{args}”.', "warn")
            return
        self._execute_palette_command(cmd_id, args)

    def _execute_palette_command(self, cmd_id: str, args: str) -> None:
        arg = args.strip()
        if cmd_id == "play_pause":
            self.action_play_pause()
        elif cmd_id == "next_track":
            self.action_next_track()
        elif cmd_id == "previous_track":
            self.action_previous_track()
        elif cmd_id == "like":
            self.action_like()
        elif cmd_id == "shuffle":
            mode = arg.lower()
            if not mode:
                self.action_shuffle()
            elif mode in ("off", "on", "smart"):
                self._set_shuffle_mode(mode)
            else:
                self._set_status("Usage: shuffle [off|on|smart]", "warn")
        elif cmd_id == "repeat":
            mode = arg.lower()
            if not mode:
                self.action_repeat()
            elif mode in ("off", "all", "one"):
                self._set_repeat_mode(mode)
            else:
                self._set_status("Usage: repeat [off|all|one]", "warn")
        elif cmd_id == "volume":
            self._palette_volume(arg)
        elif cmd_id == "seek":
            self._palette_seek(arg)
        elif cmd_id == "sleep":
            self._apply_sleep_spec(arg)
        elif cmd_id == "search":
            if not arg:
                self._set_status("Usage: search <query>", "warn")
                return
            try:
                self.query_one("#search", Input).value = arg
            except Exception:
                pass
            self._submit_search(arg)
        elif cmd_id == "play_liked":
            self._palette_play_liked()
        elif cmd_id == "open_queue":
            self.action_toggle_queue()
        elif cmd_id == "open_cover":
            self.action_cover()
        elif cmd_id == "open_lyrics":
            self.action_lyrics()
        elif cmd_id == "cover_protocol":
            self._palette_cover_protocol(arg)
        elif cmd_id == "quick_filter":
            self.action_quick_filter()
        elif cmd_id == "context_menu":
            self.action_context_menu()
        elif cmd_id == "refresh_player":
            self.action_refresh_player()
        elif cmd_id == "refresh_library":
            self.action_refresh_library()
        elif cmd_id == "mute":
            self.action_mute()
        elif cmd_id == "help":
            self.action_help()
        elif cmd_id == "clear_history":
            self._palette_clear_history()
        elif cmd_id == "quit":
            self._spawn(self.action_quit_app())
        else:
            self._set_status(f"Unknown command: {cmd_id}", "warn")

    def _palette_volume(self, arg: str) -> None:
        value = arg.strip().lower()
        if value in ("up", "+", "raise"):
            self.action_volume_up()
            return
        if value in ("down", "-", "lower"):
            self.action_volume_down()
            return
        if not value:
            self._set_status("Usage: volume <0-100|up|down>", "warn")
            return
        if value.endswith("%"):
            value = value[:-1].strip()
        try:
            percent = float(value)
        except ValueError:
            self._set_status("Usage: volume <0-100|up|down>", "warn")
            return
        if not (0.0 <= percent <= 100.0):
            self._set_status("Volume must be between 0 and 100.", "warn")
            return
        if not self._logged_in():
            return
        if not self.state.volume_available:
            self._set_status("Volume control is not available right now.", "warn")
            return
        ratio = percent / 100.0
        self._run_action("Volume", lambda: self.service.set_volume(ratio))

    def _palette_seek(self, arg: str) -> None:
        if not arg.strip():
            self._set_status("Usage: seek <mm:ss|seconds>", "warn")
            return
        seconds = parse_seek_seconds(arg)
        if seconds is None:
            self._set_status("Usage: seek <mm:ss|seconds> (e.g. seek 1:30)", "warn")
            return
        if not self._logged_in():
            return
        if self._ad_blocked():
            return
        if not self.state.seekable or self.state.duration_ms <= 0:
            self._set_status("Seeking is not available right now.", "warn")
            return
        target_seconds = min(seconds, self.state.duration_ms / 1000.0)
        ratio = target_seconds * 1000.0 / self.state.duration_ms
        self._run_action("Seeking", lambda: self.service.seek_ratio(ratio))

    def _palette_play_liked(self) -> None:
        wanted = None
        for item in self.library_items:
            if item.title.strip().lower() == "liked songs":
                wanted = item
                break
        if wanted is None:
            for item in self.library_items:
                if "liked songs" in item.title.strip().lower():
                    wanted = item
                    break
        if wanted is None:
            self._set_status(
                "Liked Songs was not found in Your Library (press F5 to refresh).",
                "warn",
            )
            return
        self._open_library_item(wanted)

    def _palette_cover_protocol(self, arg: str) -> None:
        proto = arg.strip().lower()
        aliases = {"halfblocks": "halfblock", "braille": "outline"}
        proto = aliases.get(proto, proto)
        if not proto:
            self._set_status(
                f"Cover protocol: {cover_protocol()} "
                "(usage: cover protocol <outline|halfblock|sixel>).",
                "info",
            )
            return
        if proto not in COVER_PROTOCOLS:
            self._set_status(
                "Usage: cover protocol <outline|halfblock|sixel>", "warn"
            )
            return
        if "SPOT_COVER_PROTOCOL" in os.environ:
            self._set_status(
                "SPOT_COVER_PROTOCOL is set in the environment and overrides the "
                "cover protocol.",
                "warn",
            )
            return
        set_default_cover_protocol(proto)
        set_sixel_enabled(detect_sixel_support())
        self._cover_protocol_pref = proto
        self._save_session()
        # Refresh the currently playing cover in the new mode.
        if self._cover_url:
            url = self._cover_url
            self._cover_url = ""
            self._start_cover_load(url)
        self._set_status(f"Cover protocol set to {proto}.", "ok")

    def _palette_clear_history(self) -> None:
        self.search_history = []
        self._history_index = None
        self._history_draft = ""
        self._last_view_meta = {}
        try:
            self.query_one("#search", Input).value = ""
        except Exception:
            pass
        try:
            cleared = clear_session_history(self._build_session_state())
            if save_session(cleared):
                self._session = cleared
        except Exception:
            pass
        self._set_status("Search history and last view cleared.", "ok")

    def _set_shuffle_mode(self, target: str) -> None:
        if not self._logged_in():
            return
        if not self.state.shuffle_available:
            self._set_status("Shuffle is not available right now.", "warn")
            return
        if self.state.shuffle_mode == target:
            self._set_status(f"Shuffle is already {target}.", "info")
            return

        async def worker() -> None:
            attempts = 3 if target == "smart" else 2
            for _ in range(attempts):
                if self.state.shuffle_mode == target:
                    break
                try:
                    result = await asyncio.to_thread(self.service.toggle_shuffle)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._set_status(
                        f"Could not set shuffle: {self._friendly_error(exc)}", "error"
                    )
                    return
                if isinstance(result, ActionResult) and not result.ok:
                    self._set_status(result.message, "warn")
                    return
                await self._refresh_state_once()
            if self.state.shuffle_mode == target:
                label = "smart" if target == "smart" else target
                self._set_status(f"Shuffle {label}.", "ok")
            else:
                self._set_status(
                    f"Could not set shuffle to {target} "
                    f"(Spotify reports {self.state.shuffle_mode or 'unknown'}).",
                    "warn",
                )

        self._spawn(worker())

    def _set_repeat_mode(self, target: str) -> None:
        if not self._logged_in():
            return
        if not self.state.repeat_available:
            self._set_status("Repeat is not available right now.", "warn")
            return
        if self.state.repeat_mode == target:
            self._set_status(f"Repeat is already {target}.", "info")
            return

        async def worker() -> None:
            for _ in range(3):
                if self.state.repeat_mode == target:
                    break
                try:
                    result = await asyncio.to_thread(self.service.cycle_repeat)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._set_status(
                        f"Could not set repeat: {self._friendly_error(exc)}", "error"
                    )
                    return
                if isinstance(result, ActionResult) and not result.ok:
                    self._set_status(result.message, "warn")
                    return
                await self._refresh_state_once()
            if self.state.repeat_mode == target:
                self._set_status(f"Repeat {target}.", "ok")
            else:
                self._set_status(
                    f"Could not set repeat to {target} "
                    f"(Spotify reports {self.state.repeat_mode or 'unknown'}).",
                    "warn",
                )

        self._spawn(worker())

    # -- sleep timer -------------------------------------------------------------
    @staticmethod
    def _format_sleep_remaining(seconds: float) -> str:
        total = max(0, int(round(seconds)))
        hours, rem = divmod(total, 3600)
        minutes, secs = divmod(rem, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"

    def _render_sleep_badge(self, remaining: float | None = None) -> None:
        try:
            badge = self.query_one("#sleep-badge", Static)
        except Exception:
            return
        if not self._sleep_mode:
            badge.display = False
            badge.update("")
            return
        if self._sleep_mode == "timer":
            if remaining is None:
                remaining = max(
                    0.0, (self._sleep_deadline or time.monotonic()) - time.monotonic()
                )
            text = f"⏱ Sleep {self._format_sleep_remaining(remaining)}"
        elif self._sleep_mode == "queue":
            text = "⏱ Sleep: end of queue"
        else:
            text = "⏱ Sleep: end of track"
        badge.update(Text(text, style=f"bold {WARN}"))
        badge.display = True

    def _stop_sleep_task(self) -> None:
        task = self._sleep_task
        self._sleep_task = None
        if (
            task is not None
            and task is not asyncio.current_task()
            and not task.done()
        ):
            task.cancel()

    def _cancel_sleep_timer(self, *, announce: bool = True) -> bool:
        active = self._sleep_mode is not None
        self._stop_sleep_task()
        self._sleep_mode = None
        self._sleep_deadline = None
        self._sleep_label = ""
        self._sleep_track_key = ("", "")
        self._sleep_had_track = False
        self._render_sleep_badge()
        if announce:
            if active:
                self._set_status("Sleep timer cancelled.", "ok")
            else:
                self._set_status("No sleep timer is running.", "info")
        return active

    def _start_sleep_timer(
        self, mode: str, *, seconds: float | None = None, label: str = ""
    ) -> None:
        if mode == "track" and not self.state.has_track:
            self._set_status(
                "Nothing is playing right now — start a track before arming end-of-track sleep.",
                "warn",
            )
            return
        if mode == "queue" and not self.queue_tracks:
            self._set_status(
                "Open the queue panel (u) so spot can see the end of the queue first.",
                "warn",
            )
            return
        self._stop_sleep_task()
        self._sleep_mode = mode
        self._sleep_deadline = (
            time.monotonic() + seconds if seconds is not None else None
        )
        self._sleep_label = label or mode
        self._sleep_track_key = (self.state.title, self.state.artist)
        self._sleep_had_track = self.state.has_track
        self._render_sleep_badge(seconds)
        if mode == "timer" and seconds is not None:
            self._set_status(
                f"Sleep timer set for {self._format_sleep_remaining(seconds)}.", "ok"
            )
            self._sleep_task = self._spawn(self._sleep_loop(seconds, label))
        elif mode == "queue":
            self._set_status(
                "Sleep timer set: pauses at the end of the queue.", "ok"
            )
        else:
            self._set_status(
                "Sleep timer set: pauses at the end of the current track.", "ok"
            )

    def _apply_sleep_spec(self, spec: str) -> None:
        text = spec.strip().lower()
        if not text:
            self._open_sleep_menu()
            return
        if text in ("off", "cancel", "none", "clear"):
            self._cancel_sleep_timer(announce=True)
            return
        if text in ("track", "end of track", "track end", "end of song", "song"):
            self._start_sleep_timer("track", label="end of track")
            return
        if text in ("queue", "end of queue", "queue end"):
            self._start_sleep_timer("queue", label="end of queue")
            return
        seconds = parse_duration_seconds(text)
        if seconds is None:
            self._set_status(
                "Usage: sleep <duration|off> (e.g. sleep 30m, sleep 1h, sleep track).",
                "warn",
            )
            return
        self._start_sleep_timer("timer", seconds=seconds, label="timer")

    def _open_sleep_menu(self) -> None:
        previous = self.focused
        options = [
            ("15m", "15 minutes"),
            ("30m", "30 minutes"),
            ("1h", "1 hour"),
            ("track", "End of current track"),
            ("queue", "End of queue"),
            ("off", "Cancel sleep timer"),
        ]
        screen = ChoiceScreen(
            "SLEEP TIMER",
            "Stop playback automatically",
            "Choose a delay or end condition",
            options,
        )

        def on_choice(choice: str | None) -> None:
            try:
                if previous is not None and getattr(previous, "is_mounted", False):
                    previous.focus()
            except Exception:
                pass
            if choice is not None:
                self._apply_sleep_spec(choice)

        self.push_screen(screen, callback=on_choice)

    async def _sleep_loop(self, seconds: float, label: str) -> None:
        try:
            while self._sleep_mode == "timer":
                deadline = self._sleep_deadline
                remaining = (deadline - time.monotonic()) if deadline is not None else 0.0
                if remaining <= 0:
                    break
                self._render_sleep_badge(remaining)
                await asyncio.sleep(min(0.25, max(0.01, remaining)))
        except asyncio.CancelledError:
            return
        if self._sleep_mode == "timer":
            self._fire_sleep(label)

    def _maybe_sleep_on_state(self, state: PlayerState, track_changed: bool) -> None:
        if self._sleep_mode not in ("track", "queue"):
            return
        if not state.has_track:
            if self._sleep_mode == "queue" and self._sleep_had_track:
                self._fire_sleep("end of queue")
            return
        self._sleep_had_track = True
        key = (state.title, state.artist)
        if key == self._sleep_track_key:
            return
        if self._sleep_mode == "queue":
            # Compare the track that just ended against the last entry we
            # know about in Spotify's queue.  If it was the last row (or the
            # queue is unknown) the queue has finished.
            last_key: tuple[str, str] | None = None
            if self.queue_tracks:
                last = self.queue_tracks[-1]
                last_key = (last.title, last.artist)
            if last_key is None or self._sleep_track_key == last_key:
                self._fire_sleep("end of queue")
            else:
                self._sleep_track_key = key
        else:
            self._fire_sleep("end of track")

    def _fire_sleep(self, label: str) -> None:
        if self._sleep_mode is None:
            return
        self._sleep_mode = None
        self._sleep_deadline = None
        self._sleep_label = ""
        self._sleep_had_track = False
        self._stop_sleep_task()
        self._render_sleep_badge()
        self._spawn(self._pause_after_sleep(label))

    async def _pause_after_sleep(self, label: str) -> None:
        self._set_status(f"Sleep timer ({label}) ended — pausing playback...", "info")
        try:
            state = await asyncio.to_thread(self.service.get_state)
        except asyncio.CancelledError:
            raise
        except Exception:
            state = self.state
        playing = state.playing if isinstance(state, PlayerState) else self.state.playing
        if not playing:
            self._set_status(
                f"Sleep timer ended ({label}) — playback was already paused.", "info"
            )
            return
        available = (
            state.play_pause_available
            if isinstance(state, PlayerState)
            else self.state.play_pause_available
        )
        if not available:
            self._set_status(
                "Sleep timer ended, but play/pause is not available right now.",
                "warn",
            )
            return
        try:
            result = await asyncio.to_thread(self.service.play_pause)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._set_status(
                f"Sleep timer could not pause playback: {self._friendly_error(exc)}",
                "error",
            )
            return
        if isinstance(result, ActionResult) and not result.ok:
            self._set_status(result.message, "warn")
            return
        self._set_status(f"Sleep timer ended — playback paused ({label}).", "ok")
        await self._refresh_state_once()

    def action_escape(self) -> None:
        if isinstance(self.focused, Input):
            if self.focused.id == "filter":
                self._clear_active_filter(focus_list=True)
                self._set_status("Filter cleared.", "info")
            elif self.focused.id == "search":
                self.query_one("#results", OptionList).focus()
            else:
                self.query_one("#results", OptionList).focus()
        elif self._filter_text:
            self._clear_active_filter()
            self._set_status("Filter cleared.", "info")
        elif self.queue_visible:
            self._toggle_queue_visible(False)
        else:
            self.screen.set_focus(None)

    def _clear_main_cover_overlay(self) -> None:
        try:
            self.query_one("#cover", CoverArt).clear_overlay()
        except Exception:
            pass

    def _redraw_main_cover_overlay(self) -> None:
        try:
            self.query_one("#cover", CoverArt).schedule_overlay_redraw()
        except Exception:
            pass

    def action_help(self) -> None:
        if isinstance(self.screen, HelpScreen):
            return
        self._clear_main_cover_overlay()
        self.push_screen(HelpScreen(), callback=lambda _r=None: self._redraw_main_cover_overlay())

    def action_refresh_player(self) -> None:
        if self._refreshing_player:
            return
        self._refreshing_player = True
        self._set_status("Refreshing the Spotify Web Player...", "info")

        async def worker() -> None:
            try:
                result = await asyncio.to_thread(self.service.reload_player)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._set_status(
                    f"Refresh failed: {self._friendly_error(exc)}", "error"
                )
                return
            finally:
                self._refreshing_player = False
            if isinstance(result, ActionResult):
                self._set_status(result.message, "ok" if result.ok else "warn")
                if result.ok:
                    self._invalidate_library()
                    await self._refresh_state_once()
                    if self.state.logged_in:
                        self._spawn(self._refresh_library())
            elif result:
                self._invalidate_library()
                await self._refresh_state_once()
                self._set_status("Web Player refreshed.", "ok")
            else:
                self._set_status("Could not refresh the Web Player.", "warn")

        self._spawn(worker())

    def action_cover(self) -> None:
        if isinstance(self.screen, NowPlayingScreen):
            return
        self._clear_main_cover_overlay()
        screen = NowPlayingScreen(self.state)
        self._np_screen = screen
        self.push_screen(screen, callback=self._on_np_closed)

    def _on_np_closed(self, _result: Any = None) -> None:
        self._np_screen = None
        self._redraw_main_cover_overlay()

    def action_lyrics(self) -> None:
        if isinstance(self.screen, LyricsScreen):
            return
        self._clear_main_cover_overlay()
        screen = LyricsScreen(self.state, auto_scroll=self._lyrics_auto_scroll)
        self._lyrics_screen = screen
        self.push_screen(screen, callback=self._on_lyrics_closed)

    def _on_lyrics_closed(self, _result: Any = None) -> None:
        self._lyrics_screen = None
        self._redraw_main_cover_overlay()

    def action_play_pause(self) -> None:
        if not self._logged_in():
            return
        if not self.state.play_pause_available:
            self._set_status("Play/pause is not available right now.", "warn")
            return
        self._run_action("Play/pause", self.service.play_pause)

    def _ad_blocked(self) -> bool:
        if self.state.ad_playing:
            self._set_status(
                "Ad is playing — skipping, seeking and liking are disabled during the ad break.",
                "warn",
            )
            return True
        return False

    def action_next_track(self) -> None:
        if not self._logged_in():
            return
        if self._ad_blocked():
            return
        if not self.state.has_track:
            self._set_status("Next track is not available right now.", "warn")
            return
        self._run_action("Next track", self.service.next_track)

    def action_previous_track(self) -> None:
        if not self._logged_in():
            return
        if self._ad_blocked():
            return
        if not self.state.has_track:
            self._set_status("Previous track is not available right now.", "warn")
            return
        self._run_action("Previous track", self.service.previous_track)

    def action_seek_back(self) -> None:
        self._seek_by(-5.0)

    def action_seek_forward(self) -> None:
        self._seek_by(5.0)

    def _seek_by(self, seconds: float) -> None:
        if not self._logged_in():
            return
        if self._ad_blocked():
            return
        if not self.state.seekable or self.state.duration_ms <= 0:
            self._set_status("Seeking is not available right now.", "warn")
            return
        self._run_action("Seeking", lambda: self.service.seek_by(seconds))

    def _seek_ratio(self, ratio: float) -> None:
        if not self._logged_in():
            return
        if self._ad_blocked():
            return
        if not self.state.seekable or self.state.duration_ms <= 0:
            self._set_status("Seeking is not available right now.", "warn")
            return
        self._run_action("Seeking", lambda: self.service.seek_ratio(ratio))

    def action_like(self) -> None:
        if not self._logged_in():
            return
        if self._ad_blocked():
            return
        if not self.state.has_track:
            self._set_status("Like is not available: nothing is playing.", "warn")
            return
        if not self.state.like_available:
            self._set_status("Like is not available right now.", "warn")
            return
        self._run_action(
            "Like",
            self.service.toggle_like,
            after_ok=self._invalidate_library,
        )

    def action_shuffle(self) -> None:
        if not self._logged_in():
            return
        if not self.state.shuffle_available:
            self._set_status("Shuffle is not available right now.", "warn")
            return
        self._run_action("Shuffle", self.service.toggle_shuffle)

    def action_repeat(self) -> None:
        if not self._logged_in():
            return
        if not self.state.repeat_available:
            self._set_status("Repeat is not available right now.", "warn")
            return
        self._run_action("Repeat", self.service.cycle_repeat)

    def action_toggle_queue(self) -> None:
        if not self._logged_in():
            return
        self._toggle_queue_visible(None)

    def action_volume_up(self) -> None:
        self._adjust_volume(0.1)

    def action_volume_down(self) -> None:
        self._adjust_volume(-0.1)

    def _adjust_volume(self, delta: float) -> None:
        if not self._logged_in():
            return
        if not self.state.volume_available:
            self._set_status("Volume control is not available right now.", "warn")
            return
        self._run_action("Volume", lambda: self.service.adjust_volume(delta))

    def action_mute(self) -> None:
        if not self._logged_in():
            return
        if not self.state.volume_available:
            self._set_status("Mute is not available right now.", "warn")
            return
        self._run_action("Mute", self.service.toggle_mute)

    async def action_quit_app(self) -> None:
        self._save_session()
        self._restore_terminal_title()
        self._stopping = True
        if self._poll_task is not None:
            self._poll_task.cancel()
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        if self._cover_task is not None and not self._cover_task.done():
            self._cover_task.cancel()
        self._stop_sleep_task()
        if self._anim_timer is not None:
            self._anim_timer.stop()
        if self._spotify_queue_opened_by_us:
            try:
                await asyncio.to_thread(self.service.set_queue_open, False)
            except Exception:
                pass
            self._spotify_queue_opened_by_us = False
        for task in list(self._tasks):
            if task is not asyncio.current_task() and not task.done():
                task.cancel()
        self.exit()

    async def on_unmount(self) -> None:
        self._save_session()
        self._restore_terminal_title()
        self._stopping = True
        if self._poll_task is not None:
            self._poll_task.cancel()
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        if self._cover_task is not None and not self._cover_task.done():
            self._cover_task.cancel()
        self._stop_sleep_task()
        if self._anim_timer is not None:
            self._anim_timer.stop()
        for task in list(self._tasks):
            if not task.done():
                task.cancel()

    # -- mouse events -----------------------------------------------------------
    def _handle_click(self, widget_id: str, x: int) -> None:
        if widget_id == "seekbar":
            bar = self.query_one("#seekbar", Static)
            width = max(1, bar.size.width)
            self._seek_ratio(clamp(x / width))
        elif widget_id == "volbar":
            bar = self.query_one("#volbar", Static)
            width = max(1, bar.size.width)
            self._set_volume_ratio(clamp(x / width))
        else:
            mapping: dict[str, Callable[[], Any]] = {
                "btn-play": self.action_play_pause,
                "btn-next": self.action_next_track,
                "btn-prev": self.action_previous_track,
                "btn-shuffle": self.action_shuffle,
                "btn-repeat": self.action_repeat,
                "btn-like": self.action_like,
                "btn-mute": self.action_mute,
                "btn-vol-down": self.action_volume_down,
                "btn-vol-up": self.action_volume_up,
            }
            handler = mapping.get(widget_id)
            if handler is not None:
                handler()

    def _set_volume_ratio(self, ratio: float) -> None:
        if not self._logged_in():
            return
        if not self.state.volume_available:
            self._set_status("Volume control is not available right now.", "warn")
            return
        self._run_action("Volume", lambda: self.service.set_volume(ratio))

    def on_click(self, event: events.Click) -> None:
        widget = event.widget
        widget_id = getattr(widget, "id", None)
        if not widget_id:
            return
        if widget_id == "cover":
            event.stop()
            self.action_cover()
            return
        if widget_id in {
            "seekbar",
            "volbar",
            "btn-play",
            "btn-next",
            "btn-prev",
            "btn-shuffle",
            "btn-repeat",
            "btn-like",
            "btn-mute",
            "btn-vol-down",
            "btn-vol-up",
        }:
            event.stop()
            self._handle_click(widget_id, event.x)

    # -- resize -----------------------------------------------------------------
    @staticmethod
    def _cover_geometry_for(width: int, height: int) -> tuple[int, int]:
        """Player-bar cover grid: 16×16 px when it fits, hidden otherwise."""
        if width >= 96 and height >= 26:
            return (COVER_COLS, COVER_ROWS)
        return (0, 0)

    def _apply_responsive(self, width: int, height: int | None = None) -> None:
        if height is None:
            height = self.size.height
        try:
            self.query_one("#sidebar").set_class(width < 90, "compact")
        except Exception:
            pass
        geometry = self._cover_geometry_for(width, height)
        if geometry != self._cover_geom:
            self._cover_geom = geometry
            cols, rows = geometry
            try:
                cover = self.query_one("#cover", CoverArt)
                cover.display = cols > 0
                if cols > 0:
                    cover.set_geometry(cols, rows)
                else:
                    cover.clear_overlay()
            except Exception:
                pass
            if cols > 0 and self._cover_url:
                self._start_cover_load(self._cover_url)
        try:
            self.query_one("#player").set_class(width < 78, "-tight")
        except Exception:
            pass

    def on_resize(self, event: events.Resize) -> None:
        if not self.is_mounted:
            return
        width = event.size.width
        self._apply_responsive(width, event.size.height)
        if width < 104:
            if self.queue_visible and not self._queue_pinned_narrow:
                self._toggle_queue_visible(False, persist=False)
        else:
            self._queue_pinned_narrow = False
        self._render_bars()
        self._redraw_main_cover_overlay()


def main(argv: list[str] | None = None) -> None:
    """Entry point for the ``spot`` command (runs the TUI with no arguments)."""
    import argparse

    from . import __version__

    parser = argparse.ArgumentParser(
        prog="spot",
        description=(
            "Terminal Spotify controller for WSL. Drives the real Spotify Web "
            "Player in Windows Brave over CDP. Run without arguments to open "
            "the TUI."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"spot {__version__}",
    )
    parser.parse_args(argv)
    config = load_config()
    SpotApp(config=config).run()


if __name__ == "__main__":
    main()
