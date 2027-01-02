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
import time
from typing import Any, Awaitable, Callable

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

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
from .sixel import (
    detect_sixel_support,
    encode_sixel,
    is_sixel_enabled,
    set_sixel_enabled,
)
from .models import ActionResult, LibraryItem, PlayerState, QueueState, Track, ViewState
from .parse import clamp
from .service import SpotifyError, SpotifyService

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

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
EQ_BARS = "▁▂▃▄▅▆▇█"
EQ_WIDTH = 6
ANIM_INTERVAL = 1.0 / 12.0


def _panel_label(text: str) -> Text:
    """Small section label with a Spotify-green accent bar."""
    label = Text()
    label.append("▍ ", style=GREEN_BRIGHT)
    label.append(text, style=f"bold {MUTED}")
    return label

HELP_ITEMS = [
    ("space", "Play / pause"),
    ("n / b", "Next / previous track"),
    ("/", "Focus the search box"),
    ("Enter", "Play the highlighted track, or open a playlist / artist"),
    ("c", "Open / close the large Now Playing cover view (or click the cover)"),
    ("y", "Open / close synced lyrics for the current track"),
    ("↑ / ↓", "Move through the highlighted list"),
    ("← / →", "Seek back / forward 5 seconds"),
    ("l", "Like / unlike the current track"),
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
                yield CoverArt(COVER_COLS, COVER_ROWS, id="np-cover")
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
            elif not state.has_track:
                status = "Nothing playing yet - press / to search in the main view."
                status_style = MUTED
            elif state.ad_playing:
                status = "Ad playing  ·  skip, seek and like are paused during the break"
                status_style = WARN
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
    ]

    def __init__(self, state: PlayerState, **kwargs: Any) -> None:
        super().__init__(**kwargs)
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
            yield Static(
                "↑/↓ scroll · space play/pause · n/b skip · ←/→ seek · y or Esc close",
                id="lyrics-hint",
            )

    def on_mount(self) -> None:
        self.apply_state(self.state)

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

    def action_scroll_up(self) -> None:
        try:
            self.query_one("#lyrics-scroll", VerticalScroll).scroll_relative(y=-3, animate=False)
        except Exception:
            pass

    def action_scroll_down(self) -> None:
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
        if 0 <= idx < len(self._line_widgets):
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
        Binding("space", "play_pause", "Play/Pause", show=True),
        Binding("n", "next_track", "Next", show=True),
        Binding("b", "previous_track", "Prev", show=True),
        Binding("slash", "focus_search", "Search", show=True),
        Binding("l", "like", "Like", show=True),
        Binding("s", "shuffle", "Shuffle", show=True),
        Binding("r", "repeat", "Repeat", show=True),
        Binding("u", "toggle_queue", "Queue", show=True),
        Binding("m", "mute", "Mute", show=True),
        Binding("plus,equals_sign", "volume_up", "Vol+", show=False),
        Binding("minus", "volume_down", "Vol-", show=False),
        Binding("left", "seek_back", "Seek -5s", show=False),
        Binding("right", "seek_forward", "Seek +5s", show=False),
        Binding("c", "cover", "Cover", show=True),
        Binding("y", "lyrics", "Lyrics", show=True),
        Binding("question_mark", "help", "Help", show=True),
        Binding("ctrl+r", "refresh_player", "Refresh", show=False),
        Binding("q", "quit_app", "Quit", show=True),
        Binding("escape", "escape", "Back", show=False),
    ]

    def __init__(
        self,
        service: Any | None = None,
        *,
        poll_interval: float = 1.0,
        connect_retry: float = 2.0,
        keepalive_interval: float = 15.0,
    ) -> None:
        super().__init__()
        self.service = service if service is not None else SpotifyService()
        self.poll_interval = poll_interval
        self.connect_retry = connect_retry
        self.keepalive_interval = keepalive_interval
        self.state = PlayerState()
        self.library_items: list[LibraryItem] = []
        self.view = ViewState(
            title="Welcome",
            subtitle="Search for something, or open a playlist from Your Library.",
            rows=[],
        )
        self.view_tracks: list[Track] = []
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

    # -- layout ----------------------------------------------------------------
    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Static(Text("● spot", style=f"bold {GREEN_BRIGHT}"), id="brand")
            yield Input(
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
                    yield Static("", id="like-badge")
                yield OptionList(id="results")
                yield Static("", id="results-empty", classes="hint")
            with Vertical(id="queue-panel", classes="panel"):
                yield Static(_panel_label("QUEUE"), classes="panel-title")
                yield OptionList(id="queue")
                yield Static("Queue is empty.", id="queue-empty", classes="hint")
        yield Static("Connecting to Brave...", id="status")
        with Vertical(id="player"):
            with Horizontal(id="player-main"):
                yield CoverArt(COVER_COLS, COVER_ROWS, id="cover")
                with Vertical(id="player-right"):
                    with Horizontal(id="player-top"):
                        with Vertical(id="np-info"):
                            with Horizontal(id="np-title-row"):
                                yield Static("", id="eq")
                                yield Static("Nothing playing", id="np-title")
                            yield Static("", id="np-artist")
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
        self._set_conn("warn", "● Starting...")
        self._set_status("Connecting to Brave...", "info")
        self.startup_stage = "starting"
        self._set_startup("⏳ 1/4 Starting Brave...")
        self._show_view(self.view)
        self.query_one("#results", OptionList).focus()
        self._apply_responsive(self.size.width, self.size.height)
        self._render_bars(snap=True)
        self._anim_timer = self.set_interval(ANIM_INTERVAL, self._anim_tick)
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
        self._set_startup("⏳ 1/4 Starting Brave...")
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
        self._set_startup("⏳ 2/4 Connected to Brave — loading Spotify Web Player...")
        self._set_status("Connected to Brave. Loading the Spotify Web Player...", "info")
        await self._refresh_state_once()
        if self._stopping:
            return
        if self.state.logged_in:
            self.startup_stage = "ready"
            self._set_startup(None)
        else:
            self.startup_stage = "login"
            self._set_startup("⏳ 3/4 Waiting for Spotify login in the Brave window...")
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

    async def _refresh_library(self) -> None:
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
        else:
            self._set_conn("warn", "● Waiting for login")
            if self.startup_stage in ("idle", "starting", "bridge"):
                self.startup_stage = "login"
                self._set_startup("⏳ 3/4 Waiting for Spotify login in the Brave window...")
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
        self._render_bars()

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

    def _handle_playback_error(self, state: PlayerState) -> None:
        error = state.playback_error.strip()
        if not error:
            self._set_playback_banner(None)
            self._playback_error_key = ("", "", "")
            self._playback_error_retries = 0
            return
        self._set_playback_banner(f"⚠ Spotify playback error: {error}")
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
                await self._refresh_state_once()
            else:
                self._set_status(result.message, "warn")
        else:
            await self._refresh_state_once()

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
        if snap or not self._bars_ready:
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
                    results.replace_option_prompt_at_index(idx, self._track_prompt(track, idx))
                results.refresh()
        except Exception:
            pass
        try:
            if self.queue_visible and self.queue_tracks:
                queue = self.query_one("#queue", OptionList)
                if queue.display:
                    count = queue.option_count
                    for idx, track in enumerate(self.queue_tracks[:count]):
                        queue.replace_option_prompt_at_index(idx, self._track_prompt(track, idx))
                    queue.refresh()
        except Exception:
            pass

    def _anim_tick(self) -> None:
        if self._stopping:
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
        if self.library_items:
            options = [
                Option(self._library_prompt(item), id=f"lib{idx}")
                for idx, item in enumerate(self.library_items)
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
            hint.update(Text("Your Library is empty.", style=MUTED))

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

    def _render_results(self, empty_text: str = "", empty_kind: str = "hint") -> None:
        ol = self.query_one("#results", OptionList)
        hint = self.query_one("#results-empty", Static)
        ol.clear_options()
        self._empty_base_text = empty_text
        if self.view_tracks:
            options = [
                Option(self._track_prompt(track, idx), id=f"trk{idx}")
                for idx, track in enumerate(self.view_tracks)
            ]
            ol.add_options(options)
            ol.display = True
            hint.display = False
            try:
                ol.highlighted = 0
                ol.scroll_home(animate=False)
            except Exception:
                pass
        else:
            ol.display = False
            hint.display = bool(empty_text)
            hint.update(Text(empty_text, style=ERROR if empty_kind == "error" else MUTED))

    def _render_queue(self) -> None:
        if not self.queue_visible:
            return
        ol = self.query_one("#queue", OptionList)
        hint = self.query_one("#queue-empty", Static)
        ol.clear_options()
        if self.queue_tracks:
            options = [
                Option(self._track_prompt(track, idx), id=f"q{idx}")
                for idx, track in enumerate(self.queue_tracks)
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
            hint.update(Text("Queue is empty.", style=MUTED))

    def _show_view(
        self,
        view: ViewState,
        empty_text: str | None = None,
        *,
        loading: bool = False,
    ) -> None:
        self.view = view
        self.view_tracks = list(view.rows)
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
        self.view_tracks = []
        self._view_loading = False
        self.query_one("#view-title", Static).update(Text(title, style=f"bold {TEXT}"))
        self.query_one("#view-subtitle", Static).update(Text("", style=MUTED))
        self._render_results(f"Could not load this view: {message}", empty_kind="error")

    # -- view / action workers --------------------------------------------------
    def _submit_search(self, query: str) -> None:
        q = query.strip()
        if not q:
            self._set_status("Type something to search for.", "warn")
            return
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
            if view.rows:
                plural = "s" if len(view.rows) != 1 else ""
                self._set_status(
                    f"Found {len(view.rows)} result{plural} for “{q}”. "
                    "Enter plays or opens the highlighted item.",
                    "ok",
                )
            else:
                self._set_status(f"No results for “{q}”.", "warn")

        self._spawn(worker())

    def _open_library_item(self, item: LibraryItem) -> None:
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
                self._set_status(
                    f"Opened {view.title} - {len(view.rows)} tracks. Press Enter to play.",
                    "ok",
                )
            else:
                self._set_status(f"Opened {view.title} - no playable tracks found.", "warn")

        self._spawn(worker())

    def _open_href(self, track: Track) -> None:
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
                self._set_status(
                    f"Opened {view.title} - {len(view.rows)} tracks. Press Enter to play.",
                    "ok",
                )
            else:
                self._set_status(
                    f"Opened {view.title} - nothing to play here.", "warn"
                )

        self._spawn(worker())

    def _open_selected_result(self, index: int) -> None:
        if not (0 <= index < len(self.view_tracks)):
            return
        track = self.view_tracks[index]
        if track.playable:
            self._play_track(track, index)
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
    def _toggle_queue_visible(self, visible: bool | None = None) -> None:
        want = (not self.queue_visible) if visible is None else bool(visible)
        if want == self.queue_visible:
            return
        self.queue_visible = want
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
            if 0 <= idx < len(self.library_items):
                self._open_library_item(self.library_items[idx])

    @on(Input.Submitted, "#search")
    def _on_search_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._submit_search(event.value)
        self.query_one("#results", OptionList).focus()

    @on(Input.Changed, "#search")
    def _on_search_changed(self, event: Input.Changed) -> None:
        # Nothing to do; kept so the search box stays the single source of truth.
        return

    # -- key actions ------------------------------------------------------------
    def action_focus_search(self) -> None:
        search = self.query_one("#search", Input)
        search.focus()

    def action_escape(self) -> None:
        if isinstance(self.focused, Input):
            self.query_one("#results", OptionList).focus()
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
        screen = LyricsScreen(self.state)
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
        self._stopping = True
        if self._poll_task is not None:
            self._poll_task.cancel()
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        if self._cover_task is not None and not self._cover_task.done():
            self._cover_task.cancel()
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
        self._stopping = True
        if self._poll_task is not None:
            self._poll_task.cancel()
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        if self._cover_task is not None and not self._cover_task.done():
            self._cover_task.cancel()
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
                self._toggle_queue_visible(False)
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
    set_sixel_enabled(detect_sixel_support())
    SpotApp().run()


if __name__ == "__main__":
    main()
