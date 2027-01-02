"""Unit tests for the pure parsing helpers."""
from __future__ import annotations

from spot.parse import (
    clamp,
    format_ms,
    parse_clock,
    parse_library,
    parse_queue,
    parse_rows,
    parse_state,
)


def test_format_ms() -> None:
    assert format_ms(None) == "0:00"
    assert format_ms(-50) == "0:00"
    assert format_ms(0) == "0:00"
    assert format_ms(999) == "0:00"
    assert format_ms(61_000) == "1:01"
    assert format_ms(345_235) == "5:45"
    assert format_ms(3_661_000) == "1:01:01"


def test_parse_clock() -> None:
    assert parse_clock("") == 0
    assert parse_clock(None) == 0
    assert parse_clock("1:07") == 67_000
    assert parse_clock("0:05") == 5_000
    assert parse_clock("1:02:03") == 3_723_000
    assert parse_clock("Playing 2:30 / 5:00") == 150_000
    assert parse_clock("no clock") == 0


def test_clamp() -> None:
    assert clamp(-1) == 0.0
    assert clamp(0.5) == 0.5
    assert clamp(2) == 1.0
    assert clamp(15, 10, 20) == 15


def test_parse_rows_filters_and_defaults() -> None:
    raw = [
        {"title": " Veridis Quo ", "artist": "Daft Punk", "href": "/track/1", "kind": "song"},
        {"title": "", "artist": "Nobody"},
        {"title": "Some Artist", "href": "/artist/2"},
        "not a dict",
        {"title": "Episode 1", "artist": "", "href": "/episode/3", "kind": "episode"},
    ]
    rows = parse_rows(raw)
    assert [r.title for r in rows] == ["Veridis Quo", "Some Artist", "Episode 1"]
    assert rows[0].artist == "Daft Punk"
    assert rows[0].kind == "song"
    assert rows[1].kind == "song"
    assert rows[2].kind_label == "Episode"
    assert parse_rows("nope") == []


def test_parse_library_dedupes_and_filters() -> None:
    raw = [
        {"title": "Liked Songs", "meta": "Playlist • 34 songs", "kind": "Playlist"},
        {"title": "Liked Songs", "meta": "Playlist • 34 songs", "kind": "Playlist"},
        {"title": "Chill Mix", "meta": "Playlist • Made for Nilavra • 7 tracks", "kind": "Playlist"},
        {"title": "   "},
        {"meta": "no title"},
        "bad",
    ]
    items = parse_library(raw)
    assert [i.title for i in items] == ["Liked Songs", "Chill Mix"]
    assert items[0].meta == "Playlist • 34 songs"
    assert items[1].kind == "Playlist"
    assert parse_library(None) == []


def test_parse_queue() -> None:
    opened, rows = parse_queue(
        {
            "pressed": True,
            "rows": [
                {"title": "Veridis Quo", "artist": "Daft Punk"},
                {"title": "", "artist": "skip"},
                {"title": "Instant Crush", "artist": "Daft Punk, Julian Casablancas"},
            ],
        }
    )
    assert opened is True
    assert [r.title for r in rows] == ["Veridis Quo", "Instant Crush"]
    assert rows[1].artist == "Daft Punk, Julian Casablancas"
    assert parse_queue(None) == (False, [])
    assert parse_queue({"pressed": False, "rows": []}) == (False, [])


def _raw_state(**overrides):
    raw = {
        "href": "https://open.spotify.com/collection/tracks",
        "host": "open.spotify.com",
        "path": "/collection/tracks",
        "docTitle": "Veridis Quo • Daft Punk",
        "hasBar": True,
        "hasApp": True,
        "title": "Veridis Quo",
        "artist": "Daft Punk",
        "trackHref": "/track/2LD2gT7gwAurzdQDQtILds",
        "cover": "https://i.scdn.co/image/abc",
        "playing": True,
        "playPauseAvailable": True,
        "positionMs": 1500,
        "durationMs": 345_235,
        "positionText": "0:01",
        "durationText": "5:45",
        "seekable": True,
        "volume": 0.4,
        "volumeAvailable": True,
        "muted": False,
        "likeAvailable": True,
        "liked": True,
        "shuffleLabel": "Disable Smart Shuffle for Veridis Quo",
        "shuffleMode": "smart",
        "shuffleAvailable": True,
        "repeatLabel": "Enable repeat one",
        "repeatMode": "one",
        "repeatAvailable": True,
        "queueOpen": True,
        "adPlaying": True,
        "playbackError": "Can't play this right now",
        "pageKind": "collection",
    }
    raw.update(overrides)
    return raw


def test_parse_state_logged_in() -> None:
    state = parse_state(_raw_state())
    assert state.connected is True
    assert state.logged_in is True
    assert state.title == "Veridis Quo"
    assert state.artist == "Daft Punk"
    assert state.track_href == "/track/2LD2gT7gwAurzdQDQtILds"
    assert state.playing is True
    assert state.position_ms == 1500
    assert state.duration_ms == 345_235
    assert state.position_text == "0:01"
    assert state.duration_text == "5:45"
    assert state.seekable is True
    assert state.volume == 0.4
    assert state.muted is False
    assert state.liked is True
    assert state.like_available is True
    assert state.shuffle_mode == "smart"
    assert state.shuffle_on is True
    assert state.shuffle_available is True
    assert state.repeat_mode == "one"
    assert state.repeat_available is True
    assert state.queue_open is True
    assert state.ad_playing is True
    assert state.playback_error == "Can't play this right now"
    assert state.page_kind == "collection"
    assert state.has_track is True


def test_parse_state_logged_out_and_other_hosts() -> None:
    for raw in (
        None,
        "garbage",
        {},
        {"host": "accounts.spotify.com", "href": "https://accounts.spotify.com/login"},
        {"host": "open.spotify.com", "path": "/login", "href": "https://open.spotify.com/login"},
        {"host": "open.spotify.com", "path": "/", "hasApp": False},
    ):
        state = parse_state(raw)
        assert state.connected is True
        assert state.logged_in is False
        assert state.title == ""
        assert state.has_track is False
        assert state.seekable is False
        assert state.error


def test_parse_state_clock_fallback_and_clamping() -> None:
    state = parse_state(
        _raw_state(
            positionMs=None,
            durationMs=0,
            positionText="1:07",
            durationText="5:45",
            volume=1.7,
            seekable=True,
        )
    )
    assert state.position_ms == 67_000
    assert state.duration_ms == 345_000
    assert state.position_text == "1:07"
    assert state.duration_text == "5:45"
    assert state.volume == 1.0
    assert state.seekable is True
    assert state.has_track is True


def test_parse_state_defaults_for_unknown_modes_and_missing_texts() -> None:
    state = parse_state(
        _raw_state(
            positionMs=0,
            durationMs=0,
            positionText="",
            durationText="",
            seekable=True,
            volume=None,
            shuffleMode="weird",
            repeatMode="weird",
            liked=False,
            adPlaying=False,
            playbackError="",
        )
    )
    assert state.position_ms == 0
    assert state.duration_ms == 0
    assert state.position_text == "0:00"
    assert state.duration_text == "0:00"
    assert state.seekable is False  # duration unknown
    assert state.volume is None
    assert state.shuffle_mode == "off"
    assert state.repeat_mode == "off"
    assert state.liked is False
    assert state.ad_playing is False
    assert state.playback_error == ""


def test_parse_queue_preserves_href_and_infers_kind() -> None:
    opened, rows = parse_queue(
        {
            "pressed": True,
            "rows": [
                {"title": "Veridis Quo", "artist": "Daft Punk", "href": "/track/abc"},
                {"title": "Episode One", "artist": "Podcast", "href": "/episode/xyz"},
            ],
        }
    )
    assert opened is True
    assert rows[0].href == "/track/abc"
    assert rows[0].kind == "song"
    assert rows[1].href == "/episode/xyz"
    assert rows[1].kind == "episode"
    assert rows[1].kind_label == "Episode"
