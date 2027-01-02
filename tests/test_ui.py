"""Headless Textual UI tests using a fake blocking service."""
from __future__ import annotations

import asyncio
import copy
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

import spot.app as spot_app_module
from spot.app import ChoiceScreen, CommandPaletteScreen, HelpScreen, SpotApp
from spot.awareness import (
    TITLE_RESTORE_SEQ,
    TITLE_SAVE_SEQ,
    NotifyResult,
    TerminalTitle,
)
from spot.config import parse_config_text
from spot.cover import CoverArt, cover_protocol
from spot.models import ActionResult, LibraryItem, PlayerState, QueueState, Track, ViewState
from spot.session import load_session, save_session, session_path

pytestmark = pytest.mark.asyncio


def _base_state() -> PlayerState:
    return PlayerState(
        connected=True,
        logged_in=True,
        url="https://open.spotify.com/collection/tracks",
        doc_title="Veridis Quo • Daft Punk",
        page_kind="collection",
        title="Veridis Quo",
        artist="Daft Punk",
        track_href="/track/2LD2gT7gwAurzdQDQtILds",
        playing=True,
        play_pause_available=True,
        position_ms=1000,
        duration_ms=345_000,
        position_text="0:01",
        duration_text="5:45",
        seekable=True,
        volume=0.4,
        volume_available=True,
        muted=False,
        like_available=True,
        liked=False,
        shuffle_mode="off",
        shuffle_available=True,
        repeat_mode="off",
        repeat_available=True,
        queue_open=False,
    )


class FakeService:
    """In-memory stand-in for SpotifyService with the same blocking API."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.state = _base_state()
        self.library = [
            LibraryItem(title="Liked Songs", meta="Playlist • 34 songs", kind="Playlist"),
            LibraryItem(title="Chill Mix", meta="Playlist • 7 tracks", kind="Playlist"),
        ]
        self.search_views: dict[str, ViewState] = {}
        self.default_search_view = ViewState(
            title="Search results",
            subtitle="“daft punk” · 2 results",
            rows=[
                Track("Veridis Quo", "Daft Punk", "/track/2LD2gT7gwAurzdQDQtILds", "song"),
                Track("Daft Punk", "Artist", "/artist/abc", "artist"),
            ],
            source="search",
        )
        self.playlist_rows = [
            Track("Meri Saansein", "Artist A", "/track/a", "song"),
            Track("Atlantis", "Artist B", "/track/b", "song"),
        ]
        self.queue_rows = [
            Track("Veridis Quo", "Daft Punk", "/track/2LD2gT7gwAurzdQDQtILds", "song"),
            Track(
                "Instant Crush",
                "Daft Punk, Julian Casablancas",
                "/track/instantcrush",
                "song",
            ),
        ]
        self.failures: dict[str, ActionResult] = {}
        self.search_gates: dict[str, threading.Event] = {}
        self.connect_error: Exception | None = None
        self.connect_attempts = 0
        self._lock = threading.Lock()
        self._config_defaults()

    def _config_defaults(self) -> None:
        pass

    def _record(self, *call: Any) -> None:
        with self._lock:
            self.calls.append(call)

    def _fail(self, name: str) -> ActionResult | None:
        return self.failures.get(name)

    def methods(self) -> list[str]:
        with self._lock:
            return [str(c[0]) for c in self.calls]

    # -- transport / state --------------------------------------------------
    def connect(self) -> dict[str, Any]:
        self._record("connect")
        self.connect_attempts += 1
        if self.connect_error is not None:
            raise self.connect_error
        return {"ok": True}

    def get_state(self) -> PlayerState:
        return copy.deepcopy(self.state)

    def get_library(self) -> list[LibraryItem]:
        self._record("get_library")
        return list(self.library)

    def get_queue(self) -> QueueState:
        self._record("get_queue")
        return QueueState(
            open=self.state.queue_open,
            rows=list(self.queue_rows) if self.state.queue_open else [],
        )

    def set_queue_open(self, wanted: bool) -> bool:
        self._record("set_queue_open", wanted)
        self.state.queue_open = wanted
        return True

    def keepalive(self) -> bool:
        self._record("keepalive")
        return True

    def reload_player(self) -> ActionResult:
        self._record("reload_player")
        failure = self._fail("reload_player")
        if failure is not None:
            return failure
        return ActionResult(True, "Web Player refreshed")

    # -- row context actions / queue row actions ------------------------------
    def play_next(
        self, track: Track, index: int | None = None, source: str = "results"
    ) -> ActionResult:
        self._record("play_next", track.title, index, source)
        failure = self._fail("play_next")
        if failure is not None:
            return failure
        return ActionResult(True, f"Playing next: {track.title}")

    def add_to_queue(
        self, track: Track, index: int | None = None, source: str = "results"
    ) -> ActionResult:
        self._record("add_to_queue", track.title, index, source)
        failure = self._fail("add_to_queue")
        if failure is not None:
            return failure
        return ActionResult(True, f"Added to queue: {track.title}")

    def toggle_row_like(
        self, track: Track, index: int | None = None, source: str = "results"
    ) -> ActionResult:
        self._record("toggle_row_like", track.title, index, source)
        failure = self._fail("toggle_row_like")
        if failure is not None:
            return failure
        return ActionResult(True, f"Added {track.title} to Liked Songs")

    def add_to_playlist(
        self,
        track: Track,
        playlist_title: str,
        index: int | None = None,
        source: str = "results",
    ) -> ActionResult:
        self._record("add_to_playlist", track.title, playlist_title, index, source)
        failure = self._fail("add_to_playlist")
        if failure is not None:
            return failure
        return ActionResult(True, f"Added {track.title} to {playlist_title}")

    def open_related(
        self,
        track: Track,
        target: str,
        index: int | None = None,
        source: str = "results",
    ) -> ViewState:
        self._record("open_related", track.title, target, index, source)
        failure = self._fail("open_related")
        if failure is not None:
            raise RuntimeError(failure.message)
        return ViewState(
            title=f"{track.title} — {target.title()}",
            subtitle=target.title(),
            rows=list(self.playlist_rows),
            source="playlist",
        )

    def remove_queue_row(
        self, track: Track, index: int | None = None
    ) -> ActionResult:
        self._record("remove_queue_row", track.title, index)
        failure = self._fail("remove_queue_row")
        if failure is not None:
            return failure
        removed = False
        if (
            index is not None
            and 0 <= index < len(self.queue_rows)
            and self.queue_rows[index].title == track.title
        ):
            self.queue_rows.pop(index)
            removed = True
        else:
            for pos, row in enumerate(self.queue_rows):
                if row.title == track.title and (
                    not track.artist or row.artist == track.artist
                ):
                    self.queue_rows.pop(pos)
                    removed = True
                    break
        if not removed:
            return ActionResult(False, "Spotify did not remove that queue row")
        return ActionResult(True, f"Removed {track.title} from the queue")

    def move_queue_row(
        self, track: Track, index: int | None, delta: int
    ) -> ActionResult:
        self._record("move_queue_row", track.title, index, delta)
        failure = self._fail("move_queue_row")
        if failure is not None:
            return failure
        pos = None
        if (
            index is not None
            and 0 <= index < len(self.queue_rows)
            and self.queue_rows[index].title == track.title
        ):
            pos = index
        else:
            for i, row in enumerate(self.queue_rows):
                if row.title == track.title:
                    pos = i
                    break
        if pos is None:
            return ActionResult(False, "That queue row is no longer on the page")
        target = pos + delta
        if not (0 <= target < len(self.queue_rows)):
            return ActionResult(False, "That queue row cannot be moved further")
        row = self.queue_rows.pop(pos)
        self.queue_rows.insert(target, row)
        direction = "up" if delta < 0 else "down"
        return ActionResult(True, f"Moved {track.title} {direction} in the queue")

    # -- views ----------------------------------------------------------------
    def search(self, query: str) -> ViewState:
        self._record("search", query)
        gate = self.search_gates.get(query)
        if gate is not None:
            gate.wait(timeout=3.0)
        if query in self.search_views:
            return self.search_views[query]
        return self.default_search_view

    def open_library_item(self, item: LibraryItem) -> ViewState:
        self._record("open_library_item", item.title)
        rows = self.playlist_rows if "Chill" in item.title else []
        subtitle = f"{item.meta} · {len(rows)} tracks" if rows else item.meta
        return ViewState(title=item.title, subtitle=subtitle, rows=list(rows), source="playlist")

    def open_href(self, href: str, fallback_title: str = "", fallback_subtitle: str = "") -> ViewState:
        self._record("open_href", href)
        return ViewState(
            title=fallback_title or "Spotify",
            subtitle=fallback_subtitle,
            rows=list(self.playlist_rows),
            source="playlist",
            href=href,
        )

    def play_row(self, track: Track, index: int | None = None) -> ActionResult:
        self._record("play_row", track.title, index)
        failure = self._fail("play_row")
        if failure is not None:
            return failure
        self.state.title = track.title
        self.state.artist = track.artist
        self.state.playing = True
        self.state.play_pause_available = True
        self.state.has_track  # noqa: B018 - property exists
        return ActionResult(True, f"Playing {track.title} — {track.artist}".strip(" —"))

    # -- controls -------------------------------------------------------------
    def play_pause(self) -> ActionResult:
        self._record("play_pause")
        failure = self._fail("play_pause")
        if failure is not None:
            return failure
        self.state.playing = not self.state.playing
        return ActionResult(True, "Playing" if self.state.playing else "Paused")

    def next_track(self) -> ActionResult:
        self._record("next_track")
        failure = self._fail("next_track")
        if failure is not None:
            return failure
        self.state.title = "Instant Crush"
        self.state.artist = "Daft Punk, Julian Casablancas"
        return ActionResult(True, "Next track")

    def previous_track(self) -> ActionResult:
        self._record("previous_track")
        failure = self._fail("previous_track")
        if failure is not None:
            return failure
        self.state.title = "Veridis Quo"
        self.state.artist = "Daft Punk"
        return ActionResult(True, "Previous track")

    def seek_ratio(self, ratio: float) -> ActionResult:
        self._record("seek_ratio", ratio)
        failure = self._fail("seek_ratio")
        if failure is not None:
            return failure
        ratio = max(0.0, min(1.0, ratio))
        self.state.position_ms = int(ratio * self.state.duration_ms)
        self.state.position_text = f"{self.state.position_ms // 60000}:{(self.state.position_ms // 1000) % 60:02d}"
        return ActionResult(True, f"Seeked to {self.state.position_text}")

    def seek_by(self, seconds: float) -> ActionResult:
        self._record("seek_by", seconds)
        failure = self._fail("seek_by")
        if failure is not None:
            return failure
        ms = max(0, min(self.state.duration_ms, self.state.position_ms + int(seconds * 1000)))
        self.state.position_ms = ms
        self.state.position_text = f"{ms // 60000}:{(ms // 1000) % 60:02d}"
        return ActionResult(True, f"Seeked to {self.state.position_text}")

    def set_volume(self, ratio: float) -> ActionResult:
        self._record("set_volume", ratio)
        failure = self._fail("set_volume")
        if failure is not None:
            return failure
        self.state.volume = max(0.0, min(1.0, ratio))
        self.state.muted = False
        return ActionResult(True, f"Volume {int(round(self.state.volume * 100))}%")

    def adjust_volume(self, delta: float) -> ActionResult:
        self._record("adjust_volume", delta)
        failure = self._fail("adjust_volume")
        if failure is not None:
            return failure
        base = 0.0 if self.state.muted else (self.state.volume or 0.0)
        target = round(max(0.0, min(1.0, base + delta)) * 10) / 10.0
        return self.set_volume(target)

    def toggle_mute(self) -> ActionResult:
        self._record("toggle_mute")
        failure = self._fail("toggle_mute")
        if failure is not None:
            return failure
        self.state.muted = not self.state.muted
        return ActionResult(True, "Muted" if self.state.muted else "Unmuted")

    def cycle_repeat(self) -> ActionResult:
        self._record("cycle_repeat")
        failure = self._fail("cycle_repeat")
        if failure is not None:
            return failure
        order = {"off": "all", "all": "one", "one": "off"}
        self.state.repeat_mode = order[self.state.repeat_mode]
        labels = {"off": "Repeat off", "all": "Repeat all", "one": "Repeat one"}
        return ActionResult(True, labels[self.state.repeat_mode])

    def toggle_shuffle(self) -> ActionResult:
        self._record("toggle_shuffle")
        failure = self._fail("toggle_shuffle")
        if failure is not None:
            return failure
        self.state.shuffle_mode = "off" if self.state.shuffle_on else "on"
        return ActionResult(True, "Shuffle on" if self.state.shuffle_on else "Shuffle off")

    def toggle_like(self) -> ActionResult:
        self._record("toggle_like")
        failure = self._fail("toggle_like")
        if failure is not None:
            return failure
        self.state.liked = not self.state.liked
        return ActionResult(True, "Added to Liked Songs" if self.state.liked else "Removed from Liked Songs")


def widget_text(widget: Static) -> str:
    rendered = widget.render()
    return getattr(rendered, "plain", None) if hasattr(rendered, "plain") else str(rendered)


def option_text(option: Option) -> str:
    prompt = option.prompt
    return getattr(prompt, "plain", None) if hasattr(prompt, "plain") else str(prompt)


async def wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(0.01)


async def make_app(service: FakeService, size: tuple[int, int] = (120, 40)) -> SpotApp:
    return SpotApp(service, poll_interval=3600.0, connect_retry=0.01)


# ---------------------------------------------------------------------------
# Startup / layout / rendering
# ---------------------------------------------------------------------------


async def test_startup_connects_loads_state_and_library() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert "connect" in service.methods()
        assert "get_library" in service.methods()
        assert app.state.logged_in is True
        assert widget_text(app.query_one("#np-title", Static)) == "Veridis Quo"
        assert widget_text(app.query_one("#np-artist", Static)) == "Daft Punk"
        assert widget_text(app.query_one("#pos", Static)) == "0:01"
        assert widget_text(app.query_one("#dur", Static)) == "5:45"
        assert widget_text(app.query_one("#conn", Static)) == "● Connected"
        assert widget_text(app.query_one("#btn-play", Static)) == "⏸"
        assert widget_text(app.query_one("#vol-label", Static)) == "40%"
        # Library populated from the service.
        library = app.query_one("#library", OptionList)
        assert library.option_count == 2
        assert "Liked Songs" in option_text(library.get_option_at_index(0))
        assert "Chill Mix" in option_text(library.get_option_at_index(1))
        # Results empty-state text is visible, OptionList hidden.
        assert app.query_one("#results", OptionList).display is False
        assert app.query_one("#results-empty", Static).display is True
        # Initial focus is on results so shortcuts work immediately.
        assert app.focused is app.query_one("#results", OptionList)
        # Queue panel starts hidden.
        assert app.query_one("#queue-panel").display is False


async def test_waiting_for_login_message() -> None:
    service = FakeService()
    service.state = PlayerState(
        connected=True,
        logged_in=False,
        error="Waiting for Spotify login in the Brave window…",
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert app.state.logged_in is False
        assert widget_text(app.query_one("#conn", Static)) == "● Waiting for login"
        assert "login" in widget_text(app.query_one("#status", Static)).lower()
        # Controls must report unavailable and not call the service.
        before = len(service.methods())
        await pilot.press("space")
        await pilot.pause()
        assert "play_pause" not in service.methods()[before:]
        assert "Not connected" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"


async def test_connect_failure_is_reported_and_ui_stays_responsive() -> None:
    service = FakeService()
    service.connect_error = RuntimeError("boom")
    app = SpotApp(service, poll_interval=3600.0, connect_retry=0.05)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(lambda: service.connect_attempts >= 2, timeout=2.0)
        await pilot.pause()
        assert "Offline" in widget_text(app.query_one("#conn", Static))
        assert "boom" in widget_text(app.query_one("#status", Static))
        # UI still handles help key while connection keeps failing.
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, HelpScreen)


# ---------------------------------------------------------------------------
# Search / library / results
# ---------------------------------------------------------------------------


async def test_search_submit_populates_results_and_enter_plays() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("slash")
        await pilot.pause()
        search = app.query_one("#search", Input)
        assert app.focused is search
        await pilot.press(*"daft")
        await pilot.pause()
        assert search.value == "daft"
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert ("search", "daft") in service.calls
        assert widget_text(app.query_one("#view-title", Static)) == "Search results"
        results = app.query_one("#results", OptionList)
        assert results.display is True
        assert results.option_count == 2
        assert "Veridis Quo" in option_text(results.get_option_at_index(0))
        assert "Artist" in option_text(results.get_option_at_index(1))
        # Focus moved from the search box to the results list.
        assert app.focused is results
        assert results.highlighted == 0
        assert "Found 2 results" in widget_text(app.query_one("#status", Static))
        # Enter plays the highlighted song.
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert ("play_row", "Veridis Quo", 0) in service.calls
        assert widget_text(app.query_one("#status", Static)).startswith("Playing Veridis Quo")
        assert app._status_kind == "ok"


async def test_search_empty_query_and_no_results_messages() -> None:
    service = FakeService()
    service.search_views["nothing"] = ViewState(
        title="Search results", subtitle="“nothing” · no results found", rows=[], source="search"
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        # Empty search via direct event path.
        app._submit_search("   ")
        await pilot.pause()
        assert "Type something" in widget_text(app.query_one("#status", Static))
        assert "search" not in service.methods()
        # No-results search.
        search = app.query_one("#search", Input)
        app.query_one("#results", OptionList).focus()
        await pilot.press("slash")
        await pilot.press(*"nothing")
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        results = app.query_one("#results", OptionList)
        assert results.display is False
        empty = app.query_one("#results-empty", Static)
        assert empty.display is True
        assert "No results" in widget_text(empty)
        assert "No results" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"


async def test_stale_search_result_does_not_overwrite_newer_one() -> None:
    service = FakeService()
    gate = threading.Event()
    service.search_gates["slow"] = gate
    service.search_views["slow"] = ViewState(
        title="Search results",
        subtitle="slow",
        rows=[Track("Slow Track", "Old", "/track/slow", "song")],
        source="search",
    )
    service.search_views["fast"] = ViewState(
        title="Search results",
        subtitle="fast",
        rows=[Track("Fast Track", "New", "/track/fast", "song")],
        source="search",
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        search = app.query_one("#search", Input)
        await pilot.press("slash")
        await pilot.press(*"slow")
        await pilot.press("enter")
        await wait_until(lambda: ("search", "slow") in service.calls)
        # Second search while the first one is still in flight.
        app.query_one("#results", OptionList).focus()
        await pilot.press("slash")
        search.value = ""
        await pilot.press(*"fast")
        await pilot.press("enter")
        await wait_until(lambda: ("search", "fast") in service.calls)
        await wait_until(lambda: "Fast Track" in option_text(
            app.query_one("#results", OptionList).get_option_at_index(0)
        ))
        # Release the slow search; it must not replace the newer view.
        gate.set()
        await app.await_actions()
        await pilot.pause()
        results = app.query_one("#results", OptionList)
        assert results.option_count == 1
        assert "Fast Track" in option_text(results.get_option_at_index(0))


async def test_library_selection_opens_playlist_and_plays_row() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        library = app.query_one("#library", OptionList)
        library.focus()
        await pilot.pause()
        library.highlighted = 1  # Chill Mix
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert ("open_library_item", "Chill Mix") in service.calls
        assert widget_text(app.query_one("#view-title", Static)) == "Chill Mix"
        results = app.query_one("#results", OptionList)
        assert results.option_count == 2
        assert app.focused is results
        results.highlighted = 1
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert ("play_row", "Atlantis", 1) in service.calls
        assert widget_text(app.query_one("#np-title", Static)) == "Atlantis"
        assert widget_text(app.query_one("#np-artist", Static)) == "Artist B"


async def test_non_playable_search_result_opens_href() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("slash")
        await pilot.press(*"daft")
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        results = app.query_one("#results", OptionList)
        results.highlighted = 1  # artist row
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert ("open_href", "/artist/abc") in service.calls
        assert results.option_count == 2  # playlist rows loaded from open_href
        assert widget_text(app.query_one("#view-title", Static)) == "Daft Punk"


async def test_play_row_failure_is_reported_as_warning() -> None:
    service = FakeService()
    service.failures["play_row"] = ActionResult(False, "That track is not available in the current view")
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("slash")
        await pilot.press(*"daft")
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert widget_text(app.query_one("#status", Static)) == "That track is not available in the current view"
        assert app._status_kind == "warn"


# ---------------------------------------------------------------------------
# Keyboard shortcuts and controls
# ---------------------------------------------------------------------------


async def test_transport_and_toggle_shortcuts() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()

        await pilot.press("space")
        await app.await_actions()
        await pilot.pause()
        assert "play_pause" in service.methods()
        assert widget_text(app.query_one("#btn-play", Static)) == "▶"
        assert widget_text(app.query_one("#status", Static)) == "Paused"

        await pilot.press("n")
        await app.await_actions()
        await pilot.pause()
        assert "next_track" in service.methods()
        assert widget_text(app.query_one("#np-title", Static)) == "Instant Crush"

        await pilot.press("b")
        await app.await_actions()
        await pilot.pause()
        assert "previous_track" in service.methods()
        assert widget_text(app.query_one("#np-title", Static)) == "Veridis Quo"

        await pilot.press("l")
        await app.await_actions()
        await pilot.pause()
        assert "toggle_like" in service.methods()
        assert app.state.liked is True
        assert widget_text(app.query_one("#like-badge", Static)) == "♥ Liked"
        assert "Liked" in widget_text(app.query_one("#np-flags", Static))

        await pilot.press("s")
        await app.await_actions()
        await pilot.pause()
        assert "toggle_shuffle" in service.methods()
        assert app.state.shuffle_mode == "on"
        assert app.query_one("#btn-shuffle", Static).has_class("-active")
        assert "Shuffle on" in widget_text(app.query_one("#np-flags", Static))

        await pilot.press("r")
        await app.await_actions()
        await pilot.pause()
        assert "cycle_repeat" in service.methods()
        assert app.state.repeat_mode == "all"
        assert app.query_one("#btn-repeat", Static).has_class("-active")
        assert "Repeat all" in widget_text(app.query_one("#np-flags", Static))

        await pilot.press("m")
        await app.await_actions()
        await pilot.pause()
        assert "toggle_mute" in service.methods()
        assert app.state.muted is True
        assert widget_text(app.query_one("#vol-label", Static)) == "Muted"
        assert widget_text(app.query_one("#btn-mute", Static)) == "🔇"


async def test_volume_seek_and_arrow_keys() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()

        await pilot.press("plus")
        await app.await_actions()
        await pilot.pause()
        assert ("adjust_volume", 0.1) in service.calls
        assert app.state.volume == 0.5
        assert widget_text(app.query_one("#vol-label", Static)) == "50%"

        await pilot.press("minus")
        await app.await_actions()
        await pilot.pause()
        assert ("adjust_volume", -0.1) in service.calls
        assert app.state.volume == 0.4

        await pilot.press("right")
        await app.await_actions()
        await pilot.pause()
        assert ("seek_by", 5.0) in service.calls
        assert app.state.position_ms == 6000
        assert widget_text(app.query_one("#pos", Static)) == "0:06"

        await pilot.press("left")
        await app.await_actions()
        await pilot.pause()
        assert ("seek_by", -5.0) in service.calls
        assert app.state.position_ms == 1000


async def test_mouse_clicks_on_player_buttons_and_bars() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()

        await pilot.click("#btn-play")
        await app.await_actions()
        await pilot.pause()
        assert "play_pause" in service.methods()
        assert app.state.playing is False

        await pilot.click("#btn-next")
        await app.await_actions()
        await pilot.pause()
        assert "next_track" in service.methods()

        await pilot.click("#btn-vol-up")
        await app.await_actions()
        await pilot.pause()
        assert ("adjust_volume", 0.1) in service.calls

        await pilot.click("#btn-mute")
        await app.await_actions()
        await pilot.pause()
        assert "toggle_mute" in service.methods()

        # Click near the middle of the seek bar -> seek_ratio around 0.5.
        seekbar = app.query_one("#seekbar", Static)
        width = seekbar.size.width
        await pilot.click("#seekbar", offset=(width // 2, 0))
        await app.await_actions()
        await pilot.pause()
        seek_calls = [c for c in service.calls if c[0] == "seek_ratio"]
        assert seek_calls
        assert 0.4 <= seek_calls[-1][1] <= 0.6

        # Click at 25% of the volume bar.
        volbar = app.query_one("#volbar", Static)
        await pilot.click("#volbar", offset=(max(1, volbar.size.width // 4), 0))
        await app.await_actions()
        await pilot.pause()
        vol_calls = [c for c in service.calls if c[0] == "set_volume"]
        assert vol_calls
        assert 0.15 <= vol_calls[-1][1] <= 0.35


async def test_unavailable_controls_report_in_ui_without_calling_service() -> None:
    service = FakeService()
    service.state.repeat_available = False
    service.state.shuffle_available = False
    service.state.volume_available = False
    service.state.seekable = False
    service.state.like_available = False
    service.state.play_pause_available = False
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        for key, expected in [
            ("space", "Play/pause is not available right now."),
            ("r", "Repeat is not available right now."),
            ("s", "Shuffle is not available right now."),
            ("l", "Like is not available right now."),
            ("m", "Mute is not available right now."),
            ("plus", "Volume control is not available right now."),
            ("right", "Seeking is not available right now."),
        ]:
            await pilot.press(key)
            await pilot.pause()
            assert widget_text(app.query_one("#status", Static)) == expected
            assert app._status_kind == "warn", key
        methods = service.methods()
        for forbidden in (
            "play_pause",
            "cycle_repeat",
            "toggle_shuffle",
            "toggle_like",
            "toggle_mute",
            "adjust_volume",
            "seek_by",
        ):
            assert forbidden not in methods
        # Buttons show the disabled style.
        assert app.query_one("#btn-play", Static).has_class("-disabled")
        assert app.query_one("#btn-repeat", Static).has_class("-disabled")
        assert app.query_one("#btn-like", Static).has_class("-disabled")


async def test_failed_action_result_is_reported_as_warning() -> None:
    service = FakeService()
    service.failures["cycle_repeat"] = ActionResult(False, "Spotify did not change repeat")
    service.failures["play_pause"] = ActionResult(False, "Spotify did not respond to play/pause")
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("r")
        await app.await_actions()
        await pilot.pause()
        assert widget_text(app.query_one("#status", Static)) == "Spotify did not change repeat"
        assert app._status_kind == "warn"
        await pilot.press("space")
        await app.await_actions()
        await pilot.pause()
        assert "did not respond" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"


async def test_action_exception_is_reported_as_error() -> None:
    service = FakeService()

    def boom() -> ActionResult:
        raise RuntimeError("BRAVE went away")

    service.next_track = boom  # type: ignore[method-assign]
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("n")
        await app.await_actions()
        await pilot.pause()
        assert "Next track failed" in widget_text(app.query_one("#status", Static))
        assert "BRAVE went away" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "error"


# ---------------------------------------------------------------------------
# Queue panel
# ---------------------------------------------------------------------------


async def test_queue_toggle_opens_spotify_queue_and_closes_only_if_we_opened_it() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        panel = app.query_one("#queue-panel")
        assert panel.display is False
        await pilot.press("u")
        await app.await_actions()
        await pilot.pause()
        assert panel.display is True
        assert app.queue_visible is True
        assert ("set_queue_open", True) in service.calls
        queue = app.query_one("#queue", OptionList)
        assert queue.option_count == 2
        assert "Veridis Quo" in option_text(queue.get_option_at_index(0))
        assert "Instant Crush" in option_text(queue.get_option_at_index(1))
        assert app._spotify_queue_opened_by_us is True
        # Closing our panel closes Spotify's queue because we opened it.
        await pilot.press("u")
        await app.await_actions()
        await pilot.pause()
        assert panel.display is False
        assert ("set_queue_open", False) in service.calls
        assert app._spotify_queue_opened_by_us is False

        # Now pretend the user already had Spotify's queue open.  Opening and
        # closing our mirror panel must leave it alone.
        service.calls.clear()
        service.state.queue_open = True
        await pilot.press("u")
        await app.await_actions()
        await pilot.pause()
        assert app.queue_visible is True
        assert ("set_queue_open", True) not in service.calls
        assert app.query_one("#queue", OptionList).option_count == 2
        await pilot.press("u")
        await app.await_actions()
        await pilot.pause()
        assert app.queue_visible is False
        assert ("set_queue_open", False) not in service.calls


async def test_queue_hidden_on_narrow_resize_unless_toggled() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("u")
        await app.await_actions()
        await pilot.pause()
        assert app.queue_visible is True
        # Shrinking below ~104 columns auto-hides the queue panel.
        await pilot.resize_terminal(96, 30)
        await app.await_actions()
        await pilot.pause()
        assert app.queue_visible is False
        assert app.query_one("#queue-panel").display is False
        assert ("set_queue_open", False) in service.calls
        # Sidebar compacts below 90 columns.
        await pilot.resize_terminal(84, 30)
        await pilot.pause()
        assert app.query_one("#sidebar").has_class("compact")
        # The user can still explicitly toggle the queue open at 84 columns...
        await pilot.press("u")
        await app.await_actions()
        await pilot.pause()
        assert app.queue_visible is True
        # ...and it stays open across further narrow resizes.
        await pilot.resize_terminal(80, 30)
        await pilot.pause()
        assert app.queue_visible is True
        # Escape closes the queue when it is showing.
        await pilot.press("escape")
        await app.await_actions()
        await pilot.pause()
        assert app.queue_visible is False
        # Widening restores the full sidebar.
        await pilot.resize_terminal(120, 40)
        await pilot.pause()
        assert not app.query_one("#sidebar").has_class("compact")


# ---------------------------------------------------------------------------
# Help / escape / quit
# ---------------------------------------------------------------------------


async def test_help_panel_opens_and_closes() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        help_body = widget_text(app.screen.query_one("#help-body", Static))
        assert "Play / pause" in help_body
        assert "Show / hide the queue panel" in help_body
        # q inside help closes help, it does not quit the app.
        await pilot.press("q")
        await pilot.pause()
        assert not isinstance(app.screen, HelpScreen)
        assert app._stopping is False
        # ? also toggles closed via its binding.
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("question_mark")
        await pilot.pause()
        assert not isinstance(app.screen, HelpScreen)


async def test_escape_leaves_search_box_but_keeps_typed_text() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("slash")
        await pilot.press(*"daft")
        await pilot.pause()
        assert app.focused is app.query_one("#search", Input)
        await pilot.press("escape")
        await pilot.pause()
        assert app.focused is app.query_one("#results", OptionList)
        assert app.query_one("#search", Input).value == "daft"
        # Pressing / selects the existing query so typing replaces it, and
        # typing q in the search box edits the query instead of quitting.
        await pilot.press("slash")
        await pilot.press("q")
        await pilot.pause()
        assert app._stopping is False
        assert app.query_one("#search", Input).value == "q"


async def test_quit_closes_queue_we_opened() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("u")
        await app.await_actions()
        await pilot.pause()
        assert app._spotify_queue_opened_by_us is True
        await pilot.press("q")
        await wait_until(lambda: app._stopping is True)
        assert ("set_queue_open", False) in service.calls
        assert app._spotify_queue_opened_by_us is False


async def test_poll_loop_updates_state_from_background() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=0.05)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert widget_text(app.query_one("#np-title", Static)) == "Veridis Quo"
        service.state.title = "Aerodynamic"
        service.state.artist = "Daft Punk"
        service.state.playing = False
        await wait_until(lambda: widget_text(app.query_one("#np-title", Static)) == "Aerodynamic")
        await pilot.pause()
        assert widget_text(app.query_one("#np-artist", Static)) == "Daft Punk"
        assert widget_text(app.query_one("#btn-play", Static)) == "▶"


# ---------------------------------------------------------------------------
# Cover art, animations and visual polish
# ---------------------------------------------------------------------------


async def test_cover_widget_renders_placeholder_and_loads_cover_art(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import spot.app as app_module
    from spot.cover import COVER_COLS, COVER_ROWS, CoverArt

    grid = [[(255, 0, 0) for _ in range(COVER_COLS)] for _ in range(COVER_ROWS * 2)]
    calls: list[tuple[str, int, int]] = []

    def fake_loader(url: str, cols: int, rows: int) -> list[list[tuple[int, int, int]]]:
        calls.append((url, cols, rows))
        return grid

    monkeypatch.setenv("SPOT_COVER_PROTOCOL", "halfblock")
    monkeypatch.setattr(app_module, "load_cover_pixels", fake_loader)
    service = FakeService()
    app = SpotApp(service, poll_interval=0.05)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        cover = app.query_one("#cover", CoverArt)
        placeholder = widget_text(cover)
        lines = placeholder.splitlines()
        assert len(lines) == COVER_ROWS + 2
        assert all(len(line) == COVER_COLS + 2 for line in lines)
        assert lines[0].startswith("╭") and lines[-1].startswith("╰")
        assert cover.pixels is None
        assert calls == []

        def interior_styles(widget: Static) -> list[str]:
            rendered = widget.render()
            return [str(span.style) for span in rendered.spans if " on " in str(span.style)]

        before_styles = interior_styles(cover)

        # A new cover URL triggers a background load and updates the widget.
        service.state.cover = "https://i.scdn.co/image/test-cover"
        await wait_until(lambda: cover.pixels is not None)
        await pilot.pause()
        assert calls == [("https://i.scdn.co/image/test-cover", COVER_COLS, COVER_ROWS)]
        assert cover.pixels == grid
        after = widget_text(cover)
        assert len(after.splitlines()) == COVER_ROWS + 2
        assert all(len(line) == COVER_COLS + 2 for line in after.splitlines())
        # Placeholder artwork and the decoded red grid produce different colours.
        assert interior_styles(cover) != before_styles

        # Clearing the cover returns to the placeholder without a new fetch.
        service.state.cover = ""
        await wait_until(lambda: cover.pixels is None)
        assert len(calls) == 1


async def test_stale_cover_load_does_not_overwrite_newer_cover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import spot.app as app_module
    from spot.cover import COVER_COLS, COVER_ROWS, CoverArt

    old_grid = [[(255, 0, 0) for _ in range(COVER_COLS)] for _ in range(COVER_ROWS * 2)]
    new_grid = [[(0, 255, 0) for _ in range(COVER_COLS)] for _ in range(COVER_ROWS * 2)]
    gate = threading.Event()

    def fake_loader(url: str, cols: int, rows: int) -> list[list[tuple[int, int, int]]]:
        if url.endswith("/old.jpg"):
            gate.wait(timeout=3.0)
            return old_grid
        return new_grid

    monkeypatch.setenv("SPOT_COVER_PROTOCOL", "halfblock")
    monkeypatch.setattr(app_module, "load_cover_pixels", fake_loader)
    service = FakeService()
    service.state.cover = ""
    app = SpotApp(service, poll_interval=0.05)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        cover = app.query_one("#cover", CoverArt)
        service.state.cover = "https://example.test/old.jpg"
        await wait_until(lambda: app._cover_url.endswith("/old.jpg"))
        await asyncio.sleep(0.08)  # let the old fetch start and block on the gate
        service.state.cover = "https://example.test/new.jpg"
        await wait_until(lambda: cover.pixels == new_grid)
        gate.set()
        await app.await_actions()
        await asyncio.sleep(0.15)
        assert cover.pixels == new_grid


async def test_cover_hides_on_narrow_terminal_and_returns_when_widened() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        cover = app.query_one("#cover")
        assert cover.display is True
        await pilot.resize_terminal(90, 28)
        await pilot.pause()
        assert cover.display is False
        await pilot.resize_terminal(70, 24)
        await pilot.pause()
        assert cover.display is False
        assert app.query_one("#player").has_class("-tight")
        await pilot.resize_terminal(120, 40)
        await pilot.pause()
        assert cover.display is True
        assert not app.query_one("#player").has_class("-tight")


async def test_now_playing_marker_updates_in_place_without_resetting_highlight() -> None:
    service = FakeService()
    service.search_views["mix"] = ViewState(
        title="Search results",
        subtitle="mix",
        rows=[
            Track("Track A", "Artist A", "/track/a", "song"),
            Track("Track B", "Artist B", "/track/b", "song"),
            Track("Track C", "Artist C", "/track/c", "song"),
        ],
        source="search",
    )
    app = SpotApp(service, poll_interval=0.05)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("slash")
        await pilot.press(*"mix")
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        results = app.query_one("#results", OptionList)
        assert results.highlighted == 0
        results.highlighted = 2
        await pilot.pause()
        # Nothing is marked while the state still points at another track.
        assert "▶" not in option_text(results.get_option_at_index(0))
        service.state.title = "Track A"
        service.state.artist = "Artist A"
        await wait_until(lambda: "▶" in option_text(results.get_option_at_index(0)))
        await pilot.pause()
        # The marker appeared without rebuilding the list or losing highlight.
        assert results.highlighted == 2
        assert "▶" not in option_text(results.get_option_at_index(1))
        assert "Track A" in option_text(results.get_option_at_index(0))
        # Moving the now-playing marker follows the track.
        service.state.title = "Track B"
        service.state.artist = "Artist B"
        await wait_until(lambda: "▶" in option_text(results.get_option_at_index(1)))
        await pilot.pause()
        assert "▶" not in option_text(results.get_option_at_index(0))
        assert results.highlighted == 2


async def test_equalizer_and_knob_animate_and_react_to_play_pause() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await wait_until(lambda: widget_text(app.query_one("#eq", Static)).strip("▁") != "")
        playing_eq = widget_text(app.query_one("#eq", Static))
        assert len(playing_eq) == 6
        assert any(ch in "▂▃▄▅▆▇█" for ch in playing_eq)
        await wait_until(lambda: widget_text(app.query_one("#eq", Static)) != playing_eq)
        # Bars are drawn with glyphs and a knob.
        seek_text = widget_text(app.query_one("#seekbar", Static))
        assert "●" in seek_text and "─" in seek_text
        vol_text = widget_text(app.query_one("#volbar", Static))
        assert "━" in vol_text and "●" in vol_text
        before_knob = seek_text.index("●")
        await pilot.press("right")
        await app.await_actions()
        await pilot.pause()
        await wait_until(
            lambda: widget_text(app.query_one("#seekbar", Static)).index("●") > before_knob
        )
        seek_text = widget_text(app.query_one("#seekbar", Static))
        assert "━" in seek_text and "●" in seek_text and "─" in seek_text
        # Pausing flattens the equalizer.
        await pilot.press("space")
        await app.await_actions()
        await pilot.pause()
        await wait_until(
            lambda: widget_text(app.query_one("#eq", Static)) == "▁" * 6
        )


async def test_search_loading_spinner_animates() -> None:
    service = FakeService()
    gate = threading.Event()
    service.search_gates["spinning"] = gate
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("slash")
        await pilot.press(*"spinning")
        await pilot.press("enter")
        await wait_until(lambda: ("search", "spinning") in service.calls)
        await pilot.pause()
        hint = app.query_one("#results-empty", Static)
        base = widget_text(hint)
        assert base.endswith("Searching Spotify...")
        assert base[0] in "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        start = app._spin_index
        await wait_until(lambda: app._spin_index != start)
        await pilot.pause()
        assert widget_text(app.query_one("#results-empty", Static)) != base
        gate.set()
        await app.await_actions()
        await pilot.pause()
        results = app.query_one("#results", OptionList)
        assert results.display is True
        assert app._view_loading is False


# ---------------------------------------------------------------------------
# Reliability: startup progress, keepalive, playback-error recovery, refresh
# ---------------------------------------------------------------------------


async def test_startup_progress_banner_hides_when_ready_and_keepalive_starts() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert app.startup_stage == "ready"
        assert app.query_one("#startup-banner", Static).display is False
        assert "keepalive" in service.methods()


async def test_startup_banner_shows_waiting_for_login() -> None:
    service = FakeService()
    service.state = PlayerState(
        connected=True,
        logged_in=False,
        error="Waiting for Spotify login in the Brave window…",
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        banner = app.query_one("#startup-banner", Static)
        assert app.startup_stage == "login"
        assert banner.display is True
        assert "Waiting for Spotify login" in widget_text(banner)


async def test_keepalive_can_be_disabled_with_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPOT_KEEPALIVE", "0")
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert "keepalive" not in service.methods()


async def test_playback_error_banner_and_auto_skip_next_track() -> None:
    service = FakeService()
    service.state.playback_error = "Can't play this right now"
    app = SpotApp(service, poll_interval=0.05)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        banner = app.query_one("#playback-banner", Static)
        assert banner.display is True
        assert banner.content_region.height >= 1
        assert "Can't play this right now" in widget_text(banner)
        await wait_until(lambda: service.methods().count("next_track") >= 1)
        await pilot.pause()
        # Cooldown prevents a lingering toast from skipping the next healthy track.
        await asyncio.sleep(0.25)
        await pilot.pause()
        assert service.methods().count("next_track") == 1
        # Once the page stops reporting the error the banner disappears.
        service.state.playback_error = ""
        await wait_until(lambda: app.query_one("#playback-banner", Static).display is False)
        assert app._playback_error_retries == 0


async def test_refresh_player_command_reloads_and_refreshes_library() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("ctrl+r")
        await app.await_actions()
        await pilot.pause()
        assert "reload_player" in service.methods()
        assert widget_text(app.query_one("#status", Static)) == "Web Player refreshed"
        assert app._status_kind == "ok"
        assert service.methods().count("get_library") >= 2


async def test_refresh_player_failure_is_reported() -> None:
    service = FakeService()
    service.failures["reload_player"] = ActionResult(False, "Web Player did not finish reloading")
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("ctrl+r")
        await app.await_actions()
        await pilot.pause()
        assert "did not finish reloading" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"


# ---------------------------------------------------------------------------
# Ad-break awareness
# ---------------------------------------------------------------------------


async def test_ad_break_shows_indicator_and_suppresses_skip_seek_like() -> None:
    service = FakeService()
    service.state.ad_playing = True
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert "Ad playing" in widget_text(app.query_one("#np-flags", Static))
        assert app.query_one("#btn-next", Static).has_class("-disabled")
        assert app.query_one("#btn-prev", Static).has_class("-disabled")
        assert app.query_one("#btn-like", Static).has_class("-disabled")
        for key in ("n", "b", "l", "left", "right"):
            await pilot.press(key)
            await pilot.pause()
            status = widget_text(app.query_one("#status", Static))
            assert "Ad is playing" in status
            assert app._status_kind == "warn"
        methods = service.methods()
        for forbidden in ("next_track", "previous_track", "toggle_like", "seek_by", "seek_ratio"):
            assert forbidden not in methods
        # The now-playing modal also labels the ad break.
        await pilot.press("c")
        await pilot.pause()
        assert "Ad playing" in widget_text(app.screen.query_one("#np-status-large", Static))
        await pilot.press("escape")
        await pilot.pause()


async def test_ad_indicator_clears_when_playback_resumes() -> None:
    service = FakeService()
    service.state.ad_playing = False
    app = SpotApp(service, poll_interval=0.05)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert "Ad playing" not in widget_text(app.query_one("#np-flags", Static))
        service.state.ad_playing = True
        await wait_until(lambda: "Ad playing" in widget_text(app.query_one("#np-flags", Static)))
        service.state.ad_playing = False
        await wait_until(lambda: "Ad playing" not in widget_text(app.query_one("#np-flags", Static)))
        await pilot.pause()
        assert not app.query_one("#btn-next", Static).has_class("-disabled")


async def test_like_badge_gets_pill_style_when_liked() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        badge = app.query_one("#like-badge", Static)
        assert not badge.has_class("-visible")
        await pilot.press("l")
        await app.await_actions()
        await pilot.pause()
        assert badge.has_class("-visible")
        assert widget_text(badge) == "♥ Liked"


# ---------------------------------------------------------------------------
# Vim-style list navigation (issue #4)
# ---------------------------------------------------------------------------


def _long_search_view(count: int = 30) -> ViewState:
    rows = [
        Track(f"Track {i:02d}", f"Artist {i % 4}", f"/track/t{i}", "song")
        for i in range(count)
    ]
    return ViewState(
        title="Search results",
        subtitle=f"“long” · {count} results",
        rows=rows,
        source="search",
    )


async def _ui_search(app: SpotApp, pilot: Any, query: str) -> None:
    await pilot.press("slash")
    await pilot.press(*query)
    await pilot.press("enter")
    await app.await_actions()
    await pilot.pause()


async def _open_queue_panel(app: SpotApp, pilot: Any) -> OptionList:
    queue = app.query_one("#queue", OptionList)
    if not app.queue_visible:
        await pilot.press("u")
        await app.await_actions()
        await pilot.pause()
    await wait_until(lambda: app.queue_visible and queue.option_count > 0)
    return queue


async def test_vim_navigation_keys_in_results_list() -> None:
    service = FakeService()
    service.search_views["long"] = _long_search_view()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await _ui_search(app, pilot, "long")
        results = app.query_one("#results", OptionList)
        assert results.option_count == 30
        assert results.highlighted == 0
        await pilot.press("j")
        await pilot.pause()
        assert results.highlighted == 1
        await pilot.press("j")
        await pilot.pause()
        assert results.highlighted == 2
        await pilot.press("k")
        await pilot.pause()
        assert results.highlighted == 1
        await pilot.press("G")
        await pilot.pause()
        assert results.highlighted == 29
        assert results.scroll_y > 0
        await pilot.press("g")
        await pilot.pause()
        assert results.highlighted == 0
        assert results.scroll_y == 0
        await pilot.press("ctrl+d")
        await pilot.pause()
        assert results.highlighted > 0
        after_half = results.highlighted
        await pilot.press("ctrl+u")
        await pilot.pause()
        assert results.highlighted < after_half
        await pilot.press("pagedown")
        await pilot.pause()
        assert results.highlighted > 0
        await pilot.press("pageup")
        await pilot.pause()
        assert results.highlighted == 0
        await pilot.press("end")
        await pilot.pause()
        assert results.highlighted == 29
        await pilot.press("home")
        await pilot.pause()
        assert results.highlighted == 0


async def test_vim_navigation_in_library_and_queue_lists() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        library = app.query_one("#library", OptionList)
        library.focus()
        await pilot.pause()
        await pilot.press("j")
        await pilot.pause()
        assert library.highlighted == 1
        await pilot.press("k")
        await pilot.pause()
        assert library.highlighted == 0
        await pilot.press("G")
        await pilot.pause()
        assert library.highlighted == 1
        await pilot.press("g")
        await pilot.pause()
        assert library.highlighted == 0

        queue = await _open_queue_panel(app, pilot)
        queue.focus()
        await pilot.pause()
        await pilot.press("j")
        await pilot.pause()
        assert queue.highlighted == 1
        await pilot.press("k")
        await pilot.pause()
        assert queue.highlighted == 0
        await pilot.press("G")
        await pilot.pause()
        assert queue.highlighted == 1
        await pilot.press("g")
        await pilot.pause()
        assert queue.highlighted == 0


async def test_vim_keys_and_shortcuts_do_not_fire_while_typing_in_search() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        search = app.query_one("#search", Input)
        await pilot.press("slash")
        await pilot.press(*"jkg1fapd")
        await pilot.pause()
        assert app.focused is search
        assert search.value == "jkg1fapd"
        assert "search" not in service.methods()
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.query_one("#filter", Input).display is False
        assert service.methods().count("play_pause") == 0
        # 'a' in the query must not have opened the context modal either.
        assert app.query_one("#results", OptionList).highlighted in (None, 0)


# ---------------------------------------------------------------------------
# Search type tabs, quick filter, jump to now playing (issue #3, features 5/6)
# ---------------------------------------------------------------------------


def _mixed_search_view() -> ViewState:
    return ViewState(
        title="Search results",
        subtitle="“mix” · 6 results",
        rows=[
            Track("Veridis Quo", "Daft Punk", "/track/2LD2gT7gwAurzdQDQtILds", "song"),
            Track("Discovery", "Daft Punk", "/album/discovery", "album"),
            Track("Daft Punk", "Artist", "/artist/daftpunk", "artist"),
            Track("Daft Punk Mix", "Spotify", "/playlist/mix", "playlist"),
            Track("Episode One", "Podcast", "/episode/one", "episode"),
            Track("Instant Crush", "Daft Punk", "/track/instantcrush", "song"),
        ],
        source="search",
    )


async def test_search_type_tabs_filter_results_and_show_active_tab() -> None:
    service = FakeService()
    service.search_views["mix"] = _mixed_search_view()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await _ui_search(app, pilot, "mix")
        results = app.query_one("#results", OptionList)
        filter_label = app.query_one("#view-filter", Static)
        assert results.option_count == 6
        assert "Type: All (6/6)" in widget_text(filter_label)

        await pilot.press("2")
        await pilot.pause()
        assert results.option_count == 2
        assert "Type: Songs (2/6)" in widget_text(filter_label)
        assert "Veridis Quo" in option_text(results.get_option_at_index(0))
        assert option_text(results.get_option_at_index(0)).startswith("▶")
        assert "Instant Crush" in option_text(results.get_option_at_index(1))

        await pilot.press("3")
        await pilot.pause()
        assert results.option_count == 1
        assert "Discovery" in option_text(results.get_option_at_index(0))
        assert "Type: Albums (1/6)" in widget_text(filter_label)

        await pilot.press("4")
        await pilot.pause()
        assert results.option_count == 1
        assert "Daft Punk" in option_text(results.get_option_at_index(0))
        assert "Type: Artists (1/6)" in widget_text(filter_label)

        await pilot.press("5")
        await pilot.pause()
        assert results.option_count == 1
        assert "Daft Punk Mix" in option_text(results.get_option_at_index(0))
        assert "Type: Playlists (1/6)" in widget_text(filter_label)

        await pilot.press("6")
        await pilot.pause()
        assert results.option_count == 1
        assert "Episode One" in option_text(results.get_option_at_index(0))
        assert "Type: Episodes (1/6)" in widget_text(filter_label)

        await pilot.press("1")
        await pilot.pause()
        assert results.option_count == 6
        assert "Type: All (6/6)" in widget_text(filter_label)

        await pilot.press("t")
        await pilot.pause()
        assert results.option_count == 2
        assert "Type: Songs (2/6)" in widget_text(filter_label)
        # Selecting a row still plays its original row index, not the filtered index.
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert ("play_row", "Veridis Quo", 0) in service.calls


async def test_search_type_tab_requires_search_view() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        assert "Search first" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"


async def test_quick_filter_results_live_and_esc_restores_full_list() -> None:
    service = FakeService()
    service.search_views["filter"] = ViewState(
        title="Search results",
        subtitle="“filter” · 3 results",
        rows=[
            Track("Veridis Quo", "Daft Punk", "/track/a", "song"),
            Track("Instant Crush", "Daft Punk", "/track/b", "song"),
            Track("Meri Saansein", "Artist A", "/track/c", "song"),
        ],
        source="search",
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await _ui_search(app, pilot, "filter")
        results = app.query_one("#results", OptionList)
        results.highlighted = 1
        await pilot.pause()
        filter_input = app.query_one("#filter", Input)

        await pilot.press("f")
        await pilot.pause()
        assert filter_input.display is True
        assert app.focused is filter_input
        await pilot.press(*"inst")
        await pilot.pause()
        assert results.option_count == 1
        assert "Instant Crush" in option_text(results.get_option_at_index(0))
        assert "Filter" in widget_text(app.query_one("#status", Static))
        # The underlying view is preserved while filtering.
        assert len(app.view.rows) == 3

        await pilot.press("escape")
        await pilot.pause()
        assert filter_input.display is False
        assert results.option_count == 3
        assert results.highlighted == 1
        assert app.focused is results
        assert widget_text(app.query_one("#status", Static)) == "Filter cleared."


async def test_quick_filter_library_and_queue_lists() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        library = app.query_one("#library", OptionList)
        library.focus()
        library.highlighted = 1
        await pilot.pause()
        await pilot.press("f")
        await pilot.pause()
        await pilot.press(*"liked")
        await pilot.pause()
        assert library.option_count == 1
        assert "Liked Songs" in option_text(library.get_option_at_index(0))
        await pilot.press("escape")
        await pilot.pause()
        assert library.option_count == 2
        assert library.highlighted == 1
        assert app.focused is library

        queue = await _open_queue_panel(app, pilot)
        queue.focus()
        await pilot.pause()
        await pilot.press("f")
        await pilot.pause()
        await pilot.press(*"instant")
        await pilot.pause()
        assert queue.option_count == 1
        assert "Instant Crush" in option_text(queue.get_option_at_index(0))
        await pilot.press("escape")
        await pilot.pause()
        assert queue.option_count == 2
        assert app.focused is queue


async def test_jump_to_now_playing_hit_miss_and_nothing_playing() -> None:
    service = FakeService()
    service.search_views["other"] = ViewState(
        title="Search results",
        subtitle="“other” · 1 result",
        rows=[Track("Other Track", "Someone", "/track/other", "song")],
        source="search",
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await _ui_search(app, pilot, "daft")
        results = app.query_one("#results", OptionList)
        results.highlighted = 1
        await pilot.pause()
        await pilot.press("p")
        await pilot.pause()
        assert results.highlighted == 0
        assert "Jumped to now playing" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "ok"

        # Miss: search results that do not contain the current track.
        await _ui_search(app, pilot, "other")
        results = app.query_one("#results", OptionList)
        await pilot.press("p")
        await pilot.pause()
        assert "is not in this list" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"

        # Hit in the queue panel.
        queue = await _open_queue_panel(app, pilot)
        queue.focus()
        queue.highlighted = 1
        await pilot.pause()
        await pilot.press("p")
        await pilot.pause()
        assert queue.highlighted == 0
        assert "Jumped to now playing" in widget_text(app.query_one("#status", Static))

        # Nothing playing.
        service.state.title = ""
        service.state.artist = ""
        await app._refresh_state_once()
        await pilot.pause()
        await pilot.press("p")
        await pilot.pause()
        assert "Nothing is playing" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"


async def test_refresh_library_command_updates_sidebar_and_status() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert app.query_one("#library", OptionList).option_count == 2
        service.library.append(
            LibraryItem(title="Fresh Mix", meta="Playlist • 3 tracks", kind="Playlist")
        )
        await pilot.press("f5")
        await app.await_actions()
        await pilot.pause()
        assert app.query_one("#library", OptionList).option_count == 3
        assert widget_text(app.query_one("#status", Static)) == (
            "Your Library refreshed (3 items)."
        )
        assert app._status_kind == "ok"


# ---------------------------------------------------------------------------
# Queue row reorder/remove (feature 4)
# ---------------------------------------------------------------------------


async def test_queue_row_reorder_and_remove_with_keys() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        queue = await _open_queue_panel(app, pilot)
        queue.focus()
        await pilot.pause()
        await pilot.press("j")
        await pilot.pause()
        assert queue.highlighted == 1

        # Bottom row cannot move further down.
        await pilot.press("shift+down")
        await pilot.pause()
        assert "cannot be moved further" in widget_text(app.query_one("#status", Static))
        assert "move_queue_row" not in service.methods()

        await pilot.press("shift+up")
        await app.await_actions()
        await pilot.pause()
        assert ("move_queue_row", "Instant Crush", 1, -1) in service.calls
        assert [t.title for t in app.queue_tracks] == ["Instant Crush", "Veridis Quo"]
        assert queue.highlighted == 0
        assert "Moved Instant Crush up in the queue" in widget_text(
            app.query_one("#status", Static)
        )
        assert app._status_kind == "ok"

        await pilot.press("ctrl+down")
        await app.await_actions()
        await pilot.pause()
        assert ("move_queue_row", "Instant Crush", 0, 1) in service.calls
        assert [t.title for t in app.queue_tracks] == ["Veridis Quo", "Instant Crush"]
        assert queue.highlighted == 1

        await pilot.press("d")
        await app.await_actions()
        await pilot.pause()
        assert ("remove_queue_row", "Instant Crush", 1) in service.calls
        assert [t.title for t in app.queue_tracks] == ["Veridis Quo"]
        assert queue.option_count == 1
        assert "Removed Instant Crush from the queue" in widget_text(
            app.query_one("#status", Static)
        )
        assert app.focused is queue

        await pilot.press("delete")
        await app.await_actions()
        await pilot.pause()
        assert ("remove_queue_row", "Veridis Quo", 0) in service.calls
        assert app.queue_tracks == []


async def test_queue_row_actions_require_queue_focus_and_report_failures() -> None:
    service = FakeService()
    service.failures["remove_queue_row"] = ActionResult(
        False, "Spotify did not offer to remove that queue row"
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        queue = await _open_queue_panel(app, pilot)
        library = app.query_one("#library", OptionList)
        library.focus()
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()
        assert "Focus the queue panel" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"
        assert "remove_queue_row" not in service.methods()

        queue.focus()
        await pilot.pause()
        await pilot.press("d")
        await app.await_actions()
        await pilot.pause()
        assert "did not offer to remove" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"
        assert len(app.queue_tracks) == 2


async def test_queue_reorder_failure_is_reported() -> None:
    service = FakeService()
    service.failures["move_queue_row"] = ActionResult(
        False, "Spotify did not reorder the queue (the Web Player did not accept the drag)"
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        queue = await _open_queue_panel(app, pilot)
        queue.focus()
        await pilot.pause()
        await pilot.press("j")
        await pilot.pause()
        await pilot.press("ctrl+up")
        await app.await_actions()
        await pilot.pause()
        assert "did not reorder" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"
        assert [t.title for t in app.queue_tracks] == ["Veridis Quo", "Instant Crush"]


# ---------------------------------------------------------------------------
# Track context actions modal (issue #2)
# ---------------------------------------------------------------------------


def _choice_labels(app: SpotApp) -> list[str]:
    screen = app.screen
    assert isinstance(screen, ChoiceScreen)
    ol = screen.query_one("#choice-options", OptionList)
    return [
        option_text(ol.get_option_at_index(i)) for i in range(ol.option_count)
    ]


async def _pick_choice(app: SpotApp, pilot: Any, option_id: str) -> None:
    screen = app.screen
    assert isinstance(screen, ChoiceScreen)
    ol = screen.query_one("#choice-options", OptionList)
    for idx in range(ol.option_count):
        opt = ol.get_option_at_index(idx)
        if opt.id == option_id:
            ol.highlighted = idx
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await app.await_actions()
            await pilot.pause()
            return
    raise AssertionError(f"choice {option_id!r} not found")


async def _open_context_action(
    app: SpotApp, pilot: Any, action_id: str
) -> None:
    await pilot.press("a")
    await pilot.pause()
    assert isinstance(app.screen, ChoiceScreen)
    await _pick_choice(app, pilot, action_id)


async def test_context_menu_song_actions_dispatch_and_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    copied: list[str] = []

    def fake_copy(url: str) -> tuple[bool, str]:
        copied.append(url)
        return True, f"Copied to clipboard: {url}"

    monkeypatch.setattr("spot.app.copy_text", fake_copy)
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await _ui_search(app, pilot, "daft")
        results = app.query_one("#results", OptionList)
        assert results.highlighted == 0

        await pilot.press("a")
        await pilot.pause()
        labels = _choice_labels(app)
        assert labels == [
            "Play next",
            "Add to queue",
            "Add to playlist…",
            "Go to album",
            "Go to artist",
            "Copy Spotify link",
            "Copy Artist — Title",
            "Add to / remove from Liked Songs",
        ]
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.focused is results
        assert results.highlighted == 0
        assert "play_next" not in service.methods()

        await _open_context_action(app, pilot, "play_next")
        assert ("play_next", "Veridis Quo", 0, "results") in service.calls
        assert "Playing next: Veridis Quo" in widget_text(
            app.query_one("#status", Static)
        )
        assert app._status_kind == "ok"

        await _open_context_action(app, pilot, "queue_add")
        assert ("add_to_queue", "Veridis Quo", 0, "results") in service.calls
        assert "Added to queue: Veridis Quo" in widget_text(
            app.query_one("#status", Static)
        )

        await _open_context_action(app, pilot, "like_row")
        assert ("toggle_row_like", "Veridis Quo", 0, "results") in service.calls
        assert "Added Veridis Quo to Liked Songs" in widget_text(
            app.query_one("#status", Static)
        )

        await _open_context_action(app, pilot, "copy_link")
        assert copied == ["https://open.spotify.com/track/2LD2gT7gwAurzdQDQtILds"]
        assert "Copied to clipboard" in widget_text(app.query_one("#status", Static))

        # Add to playlist opens a nested playlist picker; cancel has no side effects.
        await pilot.press("a")
        await pilot.pause()
        await _pick_choice(app, pilot, "playlist_add")
        assert isinstance(app.screen, ChoiceScreen)
        assert "Chill Mix" in _choice_labels(app)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.focused is results
        assert "add_to_playlist" not in service.methods()

        await pilot.press("a")
        await pilot.pause()
        await _pick_choice(app, pilot, "playlist_add")
        assert isinstance(app.screen, ChoiceScreen)
        picker = app.screen
        picker_ol = picker.query_one("#choice-options", OptionList)
        chill_idx = next(
            i
            for i in range(picker_ol.option_count)
            if option_text(picker_ol.get_option_at_index(i)) == "Chill Mix"
        )
        picker_ol.highlighted = chill_idx
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await app.await_actions()
        await pilot.pause()
        assert (
            "add_to_playlist",
            "Veridis Quo",
            "Chill Mix",
            0,
            "results",
        ) in service.calls
        assert "Added Veridis Quo to Chill Mix" in widget_text(
            app.query_one("#status", Static)
        )

        # Go to album / artist load a related view.
        for action_id, target in (("go_album", "album"), ("go_artist", "artist")):
            await _ui_search(app, pilot, "daft")
            await _open_context_action(app, pilot, action_id)
            assert ("open_related", "Veridis Quo", target, 0, "results") in service.calls
            assert widget_text(app.query_one("#view-title", Static)) == (
                f"Veridis Quo — {target.title()}"
            )
            assert "Opened" in widget_text(app.query_one("#status", Static))


async def test_context_menu_unavailable_action_and_non_song_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    service.failures["play_next"] = ActionResult(
        False, "Spotify did not offer Play next for that row"
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await _ui_search(app, pilot, "daft")
        results = app.query_one("#results", OptionList)

        await _open_context_action(app, pilot, "play_next")
        assert "did not offer Play next" in widget_text(
            app.query_one("#status", Static)
        )
        assert app._status_kind == "warn"

        # Artist row: Open, Copy Spotify link, and Copy Artist — Title.
        results.highlighted = 1
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        assert _choice_labels(app) == ["Open", "Copy Spotify link", "Copy Artist — Title"]
        await pilot.press("escape")
        await pilot.pause()
        assert app.focused is results
        assert results.highlighted == 1

        copied: list[str] = []

        def fake_copy(url: str) -> tuple[bool, str]:
            copied.append(url)
            return False, "Could not copy: no clipboard tool found"

        monkeypatch.setattr("spot.app.copy_text", fake_copy)
        await _open_context_action(app, pilot, "copy_link")
        assert copied == ["https://open.spotify.com/artist/abc"]
        assert "no clipboard tool found" in widget_text(
            app.query_one("#status", Static)
        )
        assert app._status_kind == "warn"

        await _open_context_action(app, pilot, "open")
        assert ("open_href", "/artist/abc") in service.calls
        assert "Opened Daft Punk" in widget_text(app.query_one("#status", Static))


async def test_context_menu_missing_link_and_empty_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    service.search_views["nolink"] = ViewState(
        title="Search results",
        subtitle="“nolink” · 1 result",
        rows=[Track("No Link Song", "Nobody", "", "song")],
        source="search",
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        # Empty results view has no highlighted row.
        await pilot.press("a")
        await pilot.pause()
        assert "Highlight a row first" in widget_text(
            app.query_one("#status", Static)
        )
        assert app._status_kind == "warn"

        await _ui_search(app, pilot, "nolink")
        copied: list[str] = []
        monkeypatch.setattr(
            "spot.app.copy_text",
            lambda url: copied.append(url) or (True, "copied"),
        )
        await _open_context_action(app, pilot, "copy_link")
        assert copied == []
        assert "no Spotify link available" in widget_text(
            app.query_one("#status", Static)
        )
        assert app._status_kind == "warn"


async def test_context_menu_library_rows_open_refresh_and_cancel() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        library = app.query_one("#library", OptionList)
        library.focus()
        library.highlighted = 1
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        assert _choice_labels(app) == ["Open", "Refresh Your Library"]
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.focused is library
        assert library.highlighted == 1

        await _open_context_action(app, pilot, "open")
        assert ("open_library_item", "Chill Mix") in service.calls
        assert widget_text(app.query_one("#view-title", Static)) == "Chill Mix"

        library.focus()
        await pilot.pause()
        await _open_context_action(app, pilot, "refresh_library")
        assert service.methods().count("get_library") >= 2
        assert "Your Library refreshed" in widget_text(
            app.query_one("#status", Static)
        )


async def test_context_menu_queue_rows_include_queue_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    copied: list[str] = []
    monkeypatch.setattr(
        "spot.app.copy_text",
        lambda url: copied.append(url) or (True, f"Copied to clipboard: {url}"),
    )
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        queue = await _open_queue_panel(app, pilot)
        queue.focus()
        queue.highlighted = 1
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        labels = _choice_labels(app)
        for expected in (
            "Play next",
            "Add to queue",
            "Add to playlist…",
            "Go to album",
            "Go to artist",
            "Copy Spotify link",
            "Move up in queue",
            "Move down in queue",
            "Remove from queue",
            "Add to / remove from Liked Songs",
        ):
            assert expected in labels
        await pilot.press("escape")
        await pilot.pause()
        assert app.focused is queue
        assert queue.highlighted == 1

        await _open_context_action(app, pilot, "copy_link")
        assert copied == ["https://open.spotify.com/track/instantcrush"]

        await _open_context_action(app, pilot, "go_album")
        assert ("open_related", "Instant Crush", "album", 1, "queue") in service.calls
        assert widget_text(app.query_one("#view-title", Static)) == (
            "Instant Crush — Album"
        )

        # Re-open the queue and remove the highlighted row from its context menu.
        queue = await _open_queue_panel(app, pilot)
        queue.focus()
        await pilot.pause()
        if queue.highlighted != 1:
            await pilot.press("j")
            await pilot.pause()
        await _open_context_action(app, pilot, "queue_remove")
        assert ("remove_queue_row", "Instant Crush", 1) in service.calls
        assert [t.title for t in app.queue_tracks] == ["Veridis Quo"]

# ---------------------------------------------------------------------------
# Config file, command palette, animations and cover cache integration
# ---------------------------------------------------------------------------


async def _type_palette(pilot: Any, text: str) -> None:
    for ch in text:
        await pilot.press(ch)
    await pilot.pause()


async def test_palette_opens_filters_executes_and_restores_focus() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        results = app.query_one("#results", OptionList)
        results.focus()
        await pilot.pause()

        await pilot.press(":")
        await pilot.pause()
        assert isinstance(app.screen, CommandPaletteScreen)
        palette_input = app.screen.query_one("#palette-input", Input)
        assert app.focused is palette_input
        options = app.screen.query_one("#palette-options", OptionList)
        assert options.option_count == len(app.screen._matches)

        # Fuzzy filter and arrow-key selection with per-command hints.
        await _type_palette(pilot, "open")
        ids = [cmd.id for cmd in app.screen._matches]
        assert "open_queue" in ids and "open_cover" in ids and "open_lyrics" in ids
        before = app.screen._current_command()
        await pilot.press("down")
        await pilot.pause()
        after = app.screen._current_command()
        assert after is not None and before is not None and after.id != before.id
        hint = widget_text(app.screen.query_one("#palette-hint", Static))
        assert "Enter run" in hint and "Esc cancel" in hint

        # Replace the query with "volume 40" and execute it.
        palette_input.value = ""
        await pilot.pause()
        await _type_palette(pilot, "volume 40")
        assert app.screen._matches[0].id == "volume"
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert not isinstance(app.screen, CommandPaletteScreen)
        assert app.focused is results
        assert ("set_volume", 0.4) in service.calls
        assert app._status_kind == "ok"

        # Esc cancels and returns focus without running anything.
        calls_before = list(service.calls)
        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "quit")
        assert app.screen._matches[0].id == "quit"
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, CommandPaletteScreen)
        assert app.focused is results
        assert service.calls == calls_before

        # Unknown query reports a warning via the status line.
        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "zzzzzz")
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, CommandPaletteScreen)
        assert "No matching command" in widget_text(app.query_one("#status", Static))
        assert app._status_kind == "warn"


async def test_palette_executes_search_seek_sleep_repeat_and_quit() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()

        # search <query>
        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "search daft punk")
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert ("search", "daft punk") in service.calls
        assert widget_text(app.query_one("#view-title", Static)) == "Search results"
        assert app.query_one("#search", Input).value == "daft punk"

        # seek 1:30 -> ratio 90 / 345 seconds.
        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "seek 1:30")
        assert app.screen._matches[0].id == "seek"
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        seek_calls = [c for c in service.calls if c[0] == "seek_ratio"]
        assert seek_calls and seek_calls[-1][1] == pytest.approx(90 / 345)
        assert service.state.position_text == "1:30"

        # repeat one (cycles off -> all -> one)
        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "repeat one")
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert service.state.repeat_mode == "one"
        assert "Repeat one" in widget_text(app.query_one("#status", Static))

        # sleep 30m shows the remaining badge; sleep off cancels it.
        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "sleep 30m")
        await pilot.press("enter")
        await pilot.pause()
        assert app._sleep_mode == "timer"
        badge = app.query_one("#sleep-badge", Static)
        assert badge.display is True
        assert "Sleep" in widget_text(badge)
        assert ":" in widget_text(badge)
        assert "Sleep timer set for 30:00" in widget_text(
            app.query_one("#status", Static)
        )

        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "sleep off")
        await pilot.press("enter")
        await pilot.pause()
        assert app._sleep_mode is None
        assert badge.display is False
        assert "Sleep timer cancelled" in widget_text(app.query_one("#status", Static))

        # play liked songs opens the Liked Songs playlist.
        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "play liked songs")
        assert app.screen._matches[0].id == "play_liked"
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert ("open_library_item", "Liked Songs") in service.calls
        assert widget_text(app.query_one("#view-title", Static)) == "Liked Songs"

        # quit dispatches the quit action.
        quit_called: list[bool] = []

        async def fake_quit() -> None:
            quit_called.append(True)

        app.action_quit_app = fake_quit  # type: ignore[method-assign]
        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "quit")
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert quit_called == [True]


async def test_palette_shuffle_smart_with_cycling_service() -> None:
    class SmartShuffleService(FakeService):
        def toggle_shuffle(self) -> ActionResult:
            self._record("toggle_shuffle")
            order = {"off": "on", "on": "smart", "smart": "off"}
            self.state.shuffle_mode = order.get(self.state.shuffle_mode, "off")
            return ActionResult(True, f"Shuffle {self.state.shuffle_mode}")

    service = SmartShuffleService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "shuffle smart")
        await pilot.press("enter")
        await app.await_actions()
        await pilot.pause()
        assert service.state.shuffle_mode == "smart"
        assert widget_text(app.query_one("#status", Static)) == "Shuffle smart."
        assert app._status_kind == "ok"


async def test_colon_inside_search_input_does_not_open_palette() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await pilot.press("slash")
        await pilot.pause()
        assert app.focused is app.query_one("#search", Input)
        await pilot.press(":") 
        await pilot.pause()
        assert not isinstance(app.screen, CommandPaletteScreen)
        assert app.query_one("#search", Input).value == ":"
        await pilot.press(*"volume")
        await pilot.pause()
        assert app.query_one("#search", Input).value == ":volume"
        assert not isinstance(app.screen, CommandPaletteScreen)
        # Esc leaves search; then ":" opens the palette and focus returns.
        await pilot.press("escape")
        await pilot.pause()
        results = app.query_one("#results", OptionList)
        assert app.focused is results
        await pilot.press(":")
        await pilot.pause()
        assert isinstance(app.screen, CommandPaletteScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert app.focused is results


async def test_config_theme_keys_behavior_and_animations_applied() -> None:
    cfg = parse_config_text(
        """
        [theme]
        background = "#101820"
        green = "#00aa55"
        [keys]
        toggle_queue = "w"
        command_palette = "x"
        [behavior]
        poll_interval = 5.0
        cover_protocol = "halfblock"
        queue_visible = true
        sidebar_visible = false
        animations = false
        cover_cache = false
        """,
        source="config.toml",
    )
    assert cfg.warnings == ()
    service = FakeService()
    app = SpotApp(service, config=cfg)
    assert app.poll_interval == 5.0
    assert app.animations_enabled is False
    assert app.config.behavior.queue_visible is True
    assert "#101820" in app.CSS
    from spot.sixel import cover_protocol

    assert cover_protocol() == "halfblock"
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await wait_until(
            lambda: app.queue_visible and app.query_one("#queue", OptionList).option_count > 0
        )
        assert app.query_one("#queue-panel").display is True
        assert app.query_one("#sidebar").display is False
        assert app._anim_timer is None
        cover = app.query_one("#cover", CoverArt)
        assert cover.animations is False
        assert cover._timer is None
        assert "#101820" in app.CSS

        # Remapped key opens/toggles the queue; the default "u" no longer does.
        results = app.query_one("#results", OptionList)
        results.focus()
        await pilot.pause()
        await pilot.press("u")
        await pilot.pause()
        assert app.queue_visible is True
        await pilot.press("w")
        await app.await_actions()
        await pilot.pause()
        assert app.queue_visible is False
        # Remapped palette key "x".
        await pilot.press("x")
        await pilot.pause()
        assert isinstance(app.screen, CommandPaletteScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert app.focused is results


async def test_invalid_config_shows_visible_status_warning() -> None:
    cfg = parse_config_text(
        """
        [behavior]
        cover_protocol = "hologram"
        unknown_setting = true
        """,
        source="myconfig.toml",
    )
    assert cfg.warnings
    service = FakeService()
    app = SpotApp(service, config=cfg, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        status = widget_text(app.query_one("#status", Static))
        assert "Config warning" in status
        assert "cover_protocol" in status
        assert app._status_kind == "warn"
        # App still works with defaults.
        assert widget_text(app.query_one("#np-title", Static)) == "Veridis Quo"


async def test_sleep_timer_fires_pause_once_and_avoids_double_toggle() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert service.state.playing is True
        app._apply_sleep_spec("0.12s")
        await wait_until(lambda: ("play_pause",) in service.calls)
        await app.await_actions()
        await pilot.pause()
        assert service.methods().count("play_pause") == 1
        assert service.state.playing is False
        assert app._sleep_mode is None
        # Wait a bit longer: no second pause/toggle is sent.
        await asyncio.sleep(0.2)
        assert service.methods().count("play_pause") == 1

        # Timer firing while playback is already paused does not toggle it.
        service.state.playing = False
        app._apply_sleep_spec("0.1s")
        await wait_until(lambda: app._sleep_mode is None)
        await app.await_actions()
        focused_after = service.methods().count("play_pause")
        await asyncio.sleep(0.1)
        assert service.methods().count("play_pause") == focused_after == 1


async def test_sleep_timer_end_of_track_and_end_of_queue() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        # End of track fires on the next track change.
        app._apply_sleep_spec("track")
        assert "end of the current track" in widget_text(app.query_one("#status", Static))
        service.state.title = "Instant Crush"
        service.state.artist = "Daft Punk, Julian Casablancas"
        await app._refresh_state_once()
        await app.await_actions()
        await pilot.pause()
        assert service.methods().count("play_pause") == 1
        assert service.state.playing is False
        assert app._sleep_mode is None

        # End of queue: wait until the last known queue row finishes.
        service.state.playing = True
        await _open_queue_panel(app, pilot)
        assert [t.title for t in app.queue_tracks] == ["Veridis Quo", "Instant Crush"]
        # Start the sleep timer while the first (non-final) queue row plays.
        service.state.title = "Veridis Quo"
        service.state.artist = "Daft Punk"
        await app._refresh_state_once()
        app._apply_sleep_spec("queue")
        service.state.title = "Instant Crush"
        service.state.artist = "Daft Punk, Julian Casablancas"
        await app._refresh_state_once()
        # Still on the non-final queue row -> timer stays armed.
        assert app._sleep_mode == "queue"
        service.state.title = "Next Track"
        service.state.artist = "Some Artist"
        await app._refresh_state_once()
        await app.await_actions()
        await pilot.pause()
        assert service.methods().count("play_pause") == 2
        assert service.state.playing is False
        assert app._sleep_mode is None

# ---------------------------------------------------------------------------
# Terminal title, notifications, and session restore (issues #5 and #6)
# ---------------------------------------------------------------------------


async def test_terminal_title_tracks_playback_and_restores_on_quit() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    writes: list[str] = []
    app._terminal_title = TerminalTitle(writes.append, min_interval=0.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert writes[0] == TITLE_SAVE_SEQ
        assert app._terminal_title.current == "▶ Veridis Quo — Daft Punk"

        service.state.playing = False
        await app._refresh_state_once()
        await pilot.pause()
        assert app._terminal_title.current == "⏸ Veridis Quo — Daft Punk"

        service.state.playing = True
        service.state.title = "Instant Crush"
        service.state.artist = "Daft Punk, Julian Casablancas"
        await app._refresh_state_once()
        await pilot.pause()
        assert (
            app._terminal_title.current
            == "▶ Instant Crush — Daft Punk, Julian Casablancas"
        )

        await pilot.press("q")
        await wait_until(lambda: app._stopping is True)
        await pilot.pause()
        assert app._terminal_title.restored is True
        assert writes[-1] == TITLE_RESTORE_SEQ


async def test_terminal_title_progress_setting_and_nothing_playing() -> None:
    cfg = parse_config_text("[behavior]\ntitle_progress = true\n")
    assert cfg.behavior.title_progress is True
    service = FakeService()
    app = SpotApp(service, config=cfg, poll_interval=3600.0)
    writes: list[str] = []
    app._terminal_title = TerminalTitle(writes.append, min_interval=0.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert (
            app._terminal_title.current
            == "▶ Veridis Quo — Daft Punk · 0:01 / 5:45"
        )
        service.state = PlayerState(connected=True, logged_in=True)
        await app._refresh_state_once()
        await pilot.pause()
        assert app._terminal_title.current == "spot"


async def test_terminal_title_disabled_and_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = parse_config_text("[behavior]\nterminal_title = false\n")
    app = SpotApp(FakeService(), config=cfg, poll_interval=3600.0)
    writes: list[str] = []
    app._terminal_title = TerminalTitle(writes.append, min_interval=0.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert writes == []
        assert app._terminal_title.active is False

    # The env var overrides the config file.
    monkeypatch.setenv("SPOT_TERMINAL_TITLE", "1")
    app2 = SpotApp(FakeService(), config=cfg, poll_interval=3600.0)
    writes2: list[str] = []
    app2._terminal_title = TerminalTitle(writes2.append, min_interval=0.0)
    async with app2.run_test(size=(120, 40)) as pilot:
        await app2.await_actions()
        await pilot.pause()
        assert app2._terminal_title.current == "▶ Veridis Quo — Daft Punk"
        await pilot.press("q")
        await wait_until(lambda: app2._stopping is True)
        assert writes2[-1] == TITLE_RESTORE_SEQ


async def test_notifications_are_opt_in_and_only_on_genuine_track_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[tuple[str, str]] = []

    def fake_send(title: str, artist: str) -> NotifyResult:
        recorded.append((title, artist))
        return NotifyResult(True, "notify-send")

    monkeypatch.setattr(spot_app_module, "send_notification", fake_send)

    # Default is off: a track change must not notify.
    off_service = FakeService()
    off_app = SpotApp(off_service, poll_interval=3600.0)
    async with off_app.run_test(size=(120, 40)) as pilot:
        await off_app.await_actions()
        await pilot.pause()
        off_service.state.title = "Aerodynamic"
        off_service.state.cover = "cover-2"
        await off_app._refresh_state_once()
        await pilot.pause()
        assert recorded == []

    cfg = parse_config_text("[behavior]\nnotifications = true\n")
    service = FakeService()
    app = SpotApp(service, config=cfg, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        # Startup with a playing track is not a track change.
        assert recorded == []
        # Repeated identical polls never duplicate a notification.
        for _ in range(3):
            await app._refresh_state_once()
        await pilot.pause()
        assert recorded == []
        # Pause/resume is not a track change.
        service.state.playing = False
        await app._refresh_state_once()
        service.state.playing = True
        await app._refresh_state_once()
        await pilot.pause()
        assert recorded == []
        # A genuine identity change notifies exactly once.
        service.state.title = "Instant Crush"
        service.state.artist = "Daft Punk, Julian Casablancas"
        service.state.cover = "cover-2"
        await app._refresh_state_once()
        await pilot.pause()
        assert recorded == [("Instant Crush", "Daft Punk, Julian Casablancas")]
        await app._refresh_state_once()
        awaits = [app._refresh_state_once()]
        await asyncio.gather(*awaits)
        await pilot.pause()
        assert recorded == [("Instant Crush", "Daft Punk, Julian Casablancas")]


async def test_missing_notifier_is_silent_noop_with_one_time_status_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def missing(title: str, artist: str) -> NotifyResult:
        calls.append((title, artist))
        return NotifyResult(False, "", "no notifier found")

    monkeypatch.setattr(spot_app_module, "send_notification", missing)
    cfg = parse_config_text("[behavior]\nnotifications = true\n")
    service = FakeService()
    app = SpotApp(service, config=cfg, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        service.state.title = "Aerodynamic"
        service.state.cover = "cover-2"
        await app._refresh_state_once()
        await pilot.pause()
        status = widget_text(app.query_one("#status", Static))
        assert "notifications unavailable" in status.lower()
        assert app._notifier_unavailable_noted is True
        # A second missing-notifier change does not keep nagging.
        app._set_status("Still working.", "info")
        service.state.title = "Something Else"
        service.state.cover = "cover-3"
        await app._refresh_state_once()
        await pilot.pause()
        assert widget_text(app.query_one("#status", Static)) == "Still working."
        assert len(calls) == 2


async def test_search_history_up_down_and_session_round_trip() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    state_file = Path(os.environ["SPOT_SESSION_FILE"])
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        search = app.query_one("#search", Input)
        for query in ("daft punk", "chill"):
            await pilot.press("slash")
            await pilot.pause()
            search.value = ""
            await pilot.pause()
            for ch in query:
                await pilot.press(ch)
            await pilot.press("enter")
            await app.await_actions()
            await pilot.pause()
        assert search.value == "chill"
        assert app.search_history == ["daft punk", "chill"]
        assert state_file.exists()

        search.value = ""
        await pilot.pause()
        await pilot.press("slash")
        await pilot.pause()
        await pilot.press("up")
        await pilot.pause()
        assert search.value == "chill"
        await pilot.press("up")
        await pilot.pause()
        assert search.value == "daft punk"
        await pilot.press("down")
        await pilot.pause()
        assert search.value == "chill"
        await pilot.press("down")
        await pilot.pause()
        assert search.value == ""
        await pilot.press("up")
        await pilot.pause()
        assert search.value == "chill"
        assert app.focused is search
        await app.action_quit_app()

    saved = load_session(state_file)
    assert saved.search_history == ["daft punk", "chill"]
    assert saved.last_query == "chill"
    assert saved.last_view == {"kind": "search", "query": "chill"}
    assert saved.focus == "search"

    # New process: restores query/view/focus without playing anything.
    service2 = FakeService()
    app2 = SpotApp(service2, poll_interval=3600.0)
    async with app2.run_test(size=(120, 40)) as pilot:
        await app2.await_actions()
        await wait_until(
            lambda: ("search", "chill") in service2.calls
        )
        await pilot.pause()
        search2 = app2.query_one("#search", Input)
        assert search2.value == "chill"
        assert widget_text(app2.query_one("#view-title", Static)) == "Search results"
        assert app2.focused is search2
        assert "play_row" not in service2.methods()
        assert "play_pause" not in service2.methods()
        await pilot.press("up")
        await pilot.pause()
        assert search2.value == "daft punk"


async def test_session_restores_queue_cover_protocol_and_lyrics_preference() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    state_file = Path(os.environ["SPOT_SESSION_FILE"])
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        await _open_queue_panel(app, pilot)
        app._palette_cover_protocol("halfblock")
        assert cover_protocol() == "halfblock"
        app._set_lyrics_auto_scroll(False)
        app.query_one("#queue", OptionList).focus()
        await pilot.pause()
        await app.action_quit_app()
    saved = load_session(state_file)
    assert saved.queue_visible is True
    assert saved.cover_protocol == "halfblock"
    assert saved.lyrics_auto_scroll is False
    assert saved.focus == "queue"

    service2 = FakeService()
    app2 = SpotApp(service2, poll_interval=3600.0)
    async with app2.run_test(size=(120, 40)) as pilot:
        await app2.await_actions()
        await pilot.pause()
        assert app2.queue_visible is True
        assert app2.query_one("#queue-panel").display is True
        assert cover_protocol() == "halfblock"
        assert app2._lyrics_auto_scroll is False
        assert app2.focused is app2.query_one("#queue", OptionList)
        assert "play_row" not in service2.methods()
        assert "play_pause" not in service2.methods()


async def test_session_restores_last_library_item_view_and_focus() -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await wait_until(
            lambda: app.query_one("#library", OptionList).option_count == 2
        )
        app._open_library_item(service.library[1])
        await app.await_actions()
        await pilot.pause()
        assert widget_text(app.query_one("#view-title", Static)) == "Chill Mix"
        app.query_one("#library", OptionList).focus()
        await pilot.pause()
        await app.action_quit_app()

    service2 = FakeService()
    app2 = SpotApp(service2, poll_interval=3600.0)
    async with app2.run_test(size=(120, 40)) as pilot:
        await app2.await_actions()
        await wait_until(lambda: ("open_library_item", "Chill Mix") in service2.calls)
        await pilot.pause()
        assert widget_text(app2.query_one("#view-title", Static)) == "Chill Mix"
        assert app2.focused is app2.query_one("#library", OptionList)
        assert "play_row" not in service2.methods()
        assert "play_pause" not in service2.methods()


async def test_session_corrupt_file_ignored_and_clear_history_command() -> None:
    state_file = Path(os.environ["SPOT_SESSION_FILE"])
    state_file.write_text("{broken json", encoding="utf-8")
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        assert app.state.logged_in is True
        assert app.search_history == []
        await _ui_search(app, pilot, "daft punk")
        assert app.search_history == ["daft punk"]
        assert state_file.exists()
        await pilot.press(":")
        await pilot.pause()
        await _type_palette(pilot, "clear history")
        assert app.screen._matches[0].id == "clear_history"
        await pilot.press("enter")
        await pilot.pause()
        assert app.search_history == []
        assert app.query_one("#search", Input).value == ""
        assert app._last_view_meta == {}
        assert "cleared" in widget_text(app.query_one("#status", Static)).lower()
        assert not state_file.exists()


async def test_cover_protocol_palette_rejects_invalid_and_respects_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        app._execute_palette_command("cover_protocol", "hologram")
        assert "Usage: cover protocol" in widget_text(app.query_one("#status", Static))
        app._execute_palette_command("cover_protocol", "outline")
        assert cover_protocol() == "outline"
        assert "halfblock" not in load_session(session_path()).cover_protocol
        monkeypatch.setenv("SPOT_COVER_PROTOCOL", "sixel")
        app._execute_palette_command("cover_protocol", "halfblock")
        assert cover_protocol() == "sixel"
        assert "overrides" in widget_text(app.query_one("#status", Static))


async def test_sleep_track_refuses_to_arm_when_idle() -> None:
    service = FakeService()
    service.state.title = ""
    service.state.artist = ""
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()
        app._start_sleep_timer("track", label="end of track")
        assert app._sleep_mode is None
        assert "Nothing is playing" in widget_text(app.query_one("#status", Static))


async def test_section11_banner_dismiss_sidebar_toggle_lyrics_override_and_copy_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import spot.app as app_module

    copied: list[str] = []
    monkeypatch.setattr(app_module, "copy_text", lambda text: (copied.append(text) or True, "ok"))

    service = FakeService()
    service.state.playback_error = "Can't play this right now"
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()

        # Actionable playback banner shows dismiss hint and clears on x.
        banner = app.query_one("#playback-banner", Static)
        assert banner.display is True
        assert "x dismiss" in widget_text(banner)
        await pilot.press("x")
        await pilot.pause()
        assert banner.display is False

        # Ctrl+B collapses and restores the library sidebar.
        sidebar = app.query_one("#sidebar")
        assert sidebar.display is True
        await pilot.press("ctrl+b")
        await pilot.pause()
        assert sidebar.display is False
        await pilot.press("ctrl+b")
        await pilot.pause()
        assert sidebar.display is True

        # Copy Artist — Title row action uses clipboard helper.
        track = Track(title="Veridis Quo", artist="Daft Punk", kind="song")
        app._on_track_action("copy_title", track, 0, "results")
        await app.await_actions()
        assert copied == [f"{track.artist} — {track.title}"]

        # Lyrics manual scroll pauses auto-scroll; pressing 'a' resumes it.
        lyrics = app_module.LyricsScreen(service.state, auto_scroll=True)
        await app.push_screen(lyrics)
        await pilot.pause()
        assert lyrics._manual_scroll is False
        lyrics.action_scroll_down()
        assert lyrics._manual_scroll is True
        assert "autoscroll: paused" in lyrics._hint_text()
        lyrics.action_toggle_autoscroll()
        assert lyrics._manual_scroll is False
        assert lyrics.auto_scroll is True

