"""Tests for lyrics fetching, LRC parsing, and the LyricsScreen modal."""
from __future__ import annotations

import json
import urllib.error

import pytest
from textual.widgets import Static

import spot.app as app_module
import spot.lyrics as lyrics_module
from spot.app import LyricsScreen, SpotApp
from spot.lyrics import (
    LyricLine,
    LyricsResult,
    active_line_index,
    fetch_lyrics,
    parse_lrc,
    parse_plain_lyrics,
)
from tests.test_ui import FakeService, wait_until


def test_parse_lrc_handles_timestamps_multi_tags_and_sorting() -> None:
    raw = """
[ar:Daft Punk]
[00:12.50]Second line
[00:05.2]First line
[00:20.00][00:40.123]Chorus
[00:25.00]
"""
    lines = parse_lrc(raw)
    assert [(line.time_ms, line.text) for line in lines] == [
        (5200, "First line"),
        (12500, "Second line"),
        (20000, "Chorus"),
        (25000, "♪"),
        (40123, "Chorus"),
    ]


def test_parse_plain_lyrics_trims_edges_and_keeps_stanzas() -> None:
    lines = parse_plain_lyrics("\n\nLine one\n\nLine two\n\n")
    assert lines == (
        LyricLine(None, "Line one"),
        LyricLine(None, ""),
        LyricLine(None, "Line two"),
    )


def test_active_line_index_tracks_position() -> None:
    lines = (
        LyricLine(5000, "One"),
        LyricLine(12000, "Two"),
        LyricLine(20000, "Three"),
    )
    assert active_line_index(lines, 0) == -1
    assert active_line_index(lines, 4999) == -1
    assert active_line_index(lines, 5000) == 0
    assert active_line_index(lines, 11999) == 0
    assert active_line_index(lines, 12000) == 1
    assert active_line_index(lines, 99999) == 2


def test_fetch_lyrics_uses_lrclib_get_and_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    lyrics_module._CACHE.clear()

    def fake_request(url: str, timeout: float = 6.0) -> object:
        calls.append(url)
        return {
            "trackName": "Test Song",
            "artistName": "Test Artist",
            "syncedLyrics": "[00:01.00]Hello\n[00:05.00]World\n",
        }

    monkeypatch.setattr(lyrics_module, "_request_json", fake_request)
    first = fetch_lyrics("Test Song", "Test Artist, Featured", duration_ms=180_000)
    second = fetch_lyrics("Test Song", "Test Artist, Featured", duration_ms=180_000)
    assert first is not None and first == second
    assert first.synced is True
    assert [line.text for line in first.lines] == ["Hello", "World"]
    assert len(calls) == 1
    assert "artist_name=Test+Artist" in calls[0]


def test_fetch_lyrics_falls_back_to_search_on_404(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    lyrics_module._CACHE.clear()

    def fake_request(url: str, timeout: float = 6.0) -> object:
        calls.append(url)
        if "/api/get?" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        return [
            {"trackName": "Song", "artistName": "Artist", "plainLyrics": "Plain line"},
            {
                "trackName": "Song",
                "artistName": "Artist",
                "syncedLyrics": "[00:02.00]Synced line",
            },
        ]

    monkeypatch.setattr(lyrics_module, "_request_json", fake_request)
    result = fetch_lyrics("Song", "Artist")
    assert result is not None
    assert result.synced is True
    assert result.lines[0].text == "Synced line"
    assert len(calls) == 2


async def test_lyrics_screen_opens_highlights_synced_line_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = LyricsResult(
        title="Veridis Quo",
        artist="Daft Punk",
        synced=True,
        lines=(
            LyricLine(0, "Intro line"),
            LyricLine(5000, "Active line"),
            LyricLine(15000, "Next line"),
        ),
    )
    monkeypatch.setattr(app_module, "fetch_lyrics", lambda title, artist, duration_ms=0: sample)

    service = FakeService()
    service.state.position_ms = 6000
    service.state.duration_ms = 60000
    app = SpotApp(service, poll_interval=3600.0)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.await_actions()
        await pilot.pause()

        await pilot.press("y")
        await pilot.pause()
        assert isinstance(app.screen, LyricsScreen)
        await wait_until(lambda: len(app.screen._line_widgets) == 3)  # type: ignore[attr-defined]
        await pilot.pause()

        badge = app.screen.query_one("#lyrics-badge", Static).render().plain
        assert "SYNCED" in badge
        rendered = [w.render().plain for w in app.screen._line_widgets]  # type: ignore[attr-defined]
        assert rendered[1].startswith("▸ Active line")

        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, LyricsScreen)
