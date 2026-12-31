"""Textual terminal UI for spot.

The UI never blocks: every call into :class:`SpotifyService` runs in a worker
thread via ``asyncio.to_thread`` and the player state is polled in the
background.  Every action result (including unavailable controls) is reported
in the status line above the player bar.
"""
from __future__ import annotations

import asyncio
import math
import time
from typing import Any, Awaitable, Callable

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from .cover import (
    COVER_COLS,
    COVER_ROWS,
    CoverArt,
    load_cover_pixels,
    mix_hex,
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
    ("↑ / ↓", "Move through the highlighted list"),
    ("← / →", "Seek back / forward 5 seconds"),
    ("l", "Like / unlike the current track"),
    ("s", "Toggle shuffle (normal / smart)"),
    ("r", "Cycle repeat (off → all → one)"),
    ("u", "Show / hide the queue panel"),
    ("+ / -", "Volume up / down"),
    ("m", "Mute / unmute"),
    ("Tab", "Cycle focus between search, results, library and queue"),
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
        Binding("question_mark", "help", "Help", show=True),
        Binding("q", "quit_app", "Quit", show=True),
        Binding("escape", "escape", "Back", show=False),
    ]

    def __init__(
        self,
        service: Any | None = None,
        *,
        poll_interval: float = 1.0,
        connect_retry: float = 2.0,
    ) -> None:
        super().__init__()
        self.service = service if service is not None else SpotifyService()
        self.poll_interval = poll_interval
        self.connect_retry = connect_retry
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
        self._set_conn("warn", "● Starting...")
        self._set_status("Connecting to Brave...", "info")
        self._show_view(self.view)
        self.query_one("#results", OptionList).focus()
        self._apply_responsive(self.size.width)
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
    async def _bootstrap(self) -> None:
        while not self._stopping:
            try:
                await asyncio.to_thread(self.service.connect)
            except Exception as exc:
                self._connected = False
                self._set_conn("error", "● Offline - retrying")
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
        await self._refresh_state_once()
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
        if state.logged_in:
            self._last_logged_in_at = now
            self._set_conn("ok", "● Connected")
            if not previous.logged_in:
                if self._status_kind in ("idle", "conn", "login", "info"):
                    self._set_status(
                        "Connected. Press / to search, or ? for shortcuts.", "ok"
                    )
                self._invalidate_library()
        else:
            self._set_conn("warn", "● Waiting for login")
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
            not state.like_available or not state.has_track, "-disabled"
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
            ("#btn-prev", not state.has_track),
            ("#btn-next", not state.has_track),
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
        if state.has_track:
            if state.liked:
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
        if not url:
            cover.set_pixels(None)
            return

        async def worker() -> None:
            try:
                pixels = await asyncio.to_thread(
                    load_cover_pixels, url, COVER_COLS, COVER_ROWS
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
                cover.set_pixels(pixels)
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

    def action_help(self) -> None:
        if isinstance(self.screen, HelpScreen):
            return
        self.push_screen(HelpScreen())

    def action_play_pause(self) -> None:
        if not self._logged_in():
            return
        if not self.state.play_pause_available:
            self._set_status("Play/pause is not available right now.", "warn")
            return
        self._run_action("Play/pause", self.service.play_pause)

    def action_next_track(self) -> None:
        if not self._logged_in():
            return
        if not self.state.has_track:
            self._set_status("Next track is not available right now.", "warn")
            return
        self._run_action("Next track", self.service.next_track)

    def action_previous_track(self) -> None:
        if not self._logged_in():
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
        if not self.state.seekable or self.state.duration_ms <= 0:
            self._set_status("Seeking is not available right now.", "warn")
            return
        self._run_action("Seeking", lambda: self.service.seek_by(seconds))

    def _seek_ratio(self, ratio: float) -> None:
        if not self._logged_in():
            return
        if not self.state.seekable or self.state.duration_ms <= 0:
            self._set_status("Seeking is not available right now.", "warn")
            return
        self._run_action("Seeking", lambda: self.service.seek_ratio(ratio))

    def action_like(self) -> None:
        if not self._logged_in():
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
    def _apply_responsive(self, width: int) -> None:
        try:
            self.query_one("#sidebar").set_class(width < 90, "compact")
        except Exception:
            pass
        try:
            self.query_one("#cover", CoverArt).display = width >= 96
        except Exception:
            pass
        try:
            self.query_one("#player").set_class(width < 78, "-tight")
        except Exception:
            pass

    def on_resize(self, event: events.Resize) -> None:
        if not self.is_mounted:
            return
        width = event.size.width
        self._apply_responsive(width)
        if width < 104:
            if self.queue_visible and not self._queue_pinned_narrow:
                self._toggle_queue_visible(False)
        else:
            self._queue_pinned_narrow = False
        self._render_bars()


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
    SpotApp().run()


if __name__ == "__main__":
    main()
