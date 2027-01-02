"""Pure tests for credential-free session persistence and history helpers."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from spot.session import (
    SessionState,
    clear_history,
    load_session,
    push_history,
    save_session,
    session_from_dict,
    session_path,
    session_dir,
)


def test_session_paths(tmp_path: Path) -> None:
    home = tmp_path / "home"
    linux = session_path(env={}, platform="linux", home=home)
    assert linux == home / ".local" / "state" / "spot" / "session.json"
    xdg = session_path(
        env={"XDG_STATE_HOME": str(tmp_path / "state")},
        platform="linux",
        home=home,
    )
    assert xdg == tmp_path / "state" / "spot" / "session.json"
    mac = session_path(env={}, platform="darwin", home=home)
    assert mac == (
        home / "Library" / "Application Support" / "spot" / "session.json"
    )
    override = session_path(
        env={"SPOT_SESSION_FILE": str(tmp_path / "custom.json")},
        platform="linux",
        home=home,
    )
    assert override == tmp_path / "custom.json"
    assert session_dir(env={}, platform="linux", home=home) == (
        home / ".local" / "state" / "spot"
    )


def test_round_trip_and_atomic_file(tmp_path: Path) -> None:
    path = tmp_path / "state" / "session.json"
    state = SessionState(
        last_query="daft punk",
        search_history=["veridis quo", "daft punk"],
        last_view={"kind": "search", "query": "daft punk"},
        focus="search",
        queue_visible=True,
        cover_protocol="halfblock",
        lyrics_auto_scroll=False,
    )
    assert save_session(state, path) is True
    assert path.is_file()
    loaded = load_session(path)
    assert loaded == state
    # Only the target file remains (no temp files).
    assert [p.name for p in path.parent.iterdir()] == ["session.json"]
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["search_history"] == ["veridis quo", "daft punk"]
    assert not any(
        key in raw for key in ("password", "cookies", "token", "credentials")
    )
    if os.name != "nt":
        assert (path.stat().st_mode & 0o777) == 0o600


def test_empty_state_does_not_create_file_and_clears(tmp_path: Path) -> None:
    path = tmp_path / "session.json"
    assert save_session(SessionState(), path) is True
    assert not path.exists()
    save_session(SessionState(search_history=["x"]), path)
    assert path.exists()
    assert save_session(SessionState(), path) is True
    assert not path.exists()


def test_corrupt_and_wrong_shape_files_are_tolerated(tmp_path: Path) -> None:
    path = tmp_path / "session.json"
    path.write_text("{not valid json", encoding="utf-8")
    assert load_session(path) == SessionState()
    path.write_text("[]", encoding="utf-8")
    assert load_session(path) == SessionState()
    path.write_text(
        json.dumps(
            {
                "last_query": 42,
                "search_history": ["ok", 3, "", "ok", "second"],
                "last_view": {"kind": "search", "query": "x", "password": "nope"},
                "focus": "bogus",
                "queue_visible": "yes",
                "cover_protocol": "hologram",
                "lyrics_auto_scroll": "no",
                "cookies": "SECRET",
            }
        ),
        encoding="utf-8",
    )
    loaded = load_session(path)
    assert loaded.last_query == ""
    assert loaded.search_history == ["ok", "second"]
    assert loaded.last_view == {"kind": "search", "query": "x"}
    assert loaded.focus == ""
    assert loaded.queue_visible is None
    assert loaded.cover_protocol == ""
    assert loaded.lyrics_auto_scroll is True
    assert loaded.search_type == "all"

    # search_type round-trips valid tabs and rejects invalid values.
    state = SessionState(search_type="songs")
    assert session_from_dict(state.to_dict()).search_type == "songs"
    assert session_from_dict({"search_type": "invalid"}).search_type == "all"
    # Missing file and directory paths never raise.
    assert load_session(tmp_path / "missing.json") == SessionState()
    assert load_session(tmp_path) == SessionState()


def test_view_validation_whitelists_only_safe_fields() -> None:
    state = session_from_dict(
        {
            "last_view": {
                "kind": "library",
                "title": "Liked Songs",
                "item_kind": "playlist",
                "href": "spotify:secret",
                "token": "abc",
            }
        }
    )
    assert state.last_view == {
        "kind": "library",
        "title": "Liked Songs",
        "item_kind": "playlist",
    }
    assert session_from_dict({"last_view": {"kind": "href"}}).last_view == {}
    assert session_from_dict({"last_view": {"kind": "unknown", "x": "y"}}).last_view == {}


def test_history_helpers_and_clear_history() -> None:
    history: list[str] = []
    history = push_history(history, "a")
    history = push_history(history, "b")
    history = push_history(history, "A")  # dedupe case-insensitively, move to end
    assert history == ["b", "A"]
    history = push_history(history, "   ")
    assert history == ["b", "A"]
    limited = push_history(["1", "2", "3"], "4", limit=2)
    assert limited == ["3", "4"]

    state = SessionState(
        last_query="hello",
        search_history=["hello"],
        last_view={"kind": "search", "query": "hello"},
        focus="search",
        queue_visible=True,
        cover_protocol="sixel",
        lyrics_auto_scroll=False,
    )
    cleared = clear_history(state)
    assert cleared.last_query == ""
    assert cleared.search_history == []
    assert cleared.last_view == {}
    assert cleared.focus == "search"
    assert cleared.queue_visible is True
    assert cleared.cover_protocol == "sixel"
    assert cleared.lyrics_auto_scroll is False


def test_save_failure_is_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "session.json"

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    assert (
        save_session(SessionState(search_history=["x"]), path) is False
    )
    # Temporary file cleaned up.
    assert not list(tmp_path.glob(".session-*"))
