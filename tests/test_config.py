"""Unit tests for pure config loading and command-palette helpers."""
from __future__ import annotations

from pathlib import Path

import pytest

import spot.cover_cache as cover_cache
import spot.sixel as sixel
from spot.config import (
    DEFAULT_KEYS,
    DEFAULT_THEME,
    BehaviorConfig,
    Config,
    ThemeConfig,
    cache_dir,
    config_dir,
    config_path,
    load_config,
    parse_config_text,
    parse_toml,
)
from spot.palette import (
    COMMANDS,
    filter_commands,
    parse_duration_seconds,
    parse_seek_seconds,
    resolve_command,
    split_query,
)

SAMPLE_CONFIG = """
# spot config
[theme]
background = "#101820"
green = "#00aa55"
green_bright = "#33cc77"

[keys]
play = "p"
next = "ctrl+n"
queue = "w"

[behavior]
poll_interval = 2.5
cover_protocol = "halfblock"
queue_visible = true
sidebar_visible = false
animations = false
cover_cache = false
terminal_title = false
notifications = true
"""


def test_defaults() -> None:
    cfg = Config()
    assert cfg.theme.background == DEFAULT_THEME["background"]
    assert cfg.theme.green == DEFAULT_THEME["green"]
    assert cfg.keys["play_pause"] == "space"
    assert cfg.keys["toggle_queue"] == "u"
    assert cfg.behavior == BehaviorConfig()
    assert cfg.behavior.poll_interval == 1.0
    assert cfg.behavior.cover_protocol == "outline"
    assert cfg.behavior.queue_visible is False
    assert cfg.behavior.sidebar_visible is True
    assert cfg.behavior.animations is True
    assert cfg.behavior.cover_cache is True
    assert cfg.behavior.terminal_title is True
    assert cfg.behavior.notifications is False
    assert cfg.warnings == ()


def test_parse_valid_overrides() -> None:
    cfg = parse_config_text(SAMPLE_CONFIG, source="test.toml")
    assert cfg.warnings == ()
    assert cfg.path == "test.toml"
    assert cfg.theme.background == "#101820"
    assert cfg.theme.green == "#00aa55"
    assert cfg.theme.green_bright == "#33cc77"
    # Unspecified colours keep their defaults.
    assert cfg.theme.panel == DEFAULT_THEME["panel"]
    assert cfg.keys["play_pause"] == "p"
    assert cfg.keys["next_track"] == "ctrl+n"
    assert cfg.keys["toggle_queue"] == "w"
    assert cfg.keys["like"] == DEFAULT_KEYS["like"]
    assert cfg.behavior.poll_interval == 2.5
    assert cfg.behavior.cover_protocol == "halfblock"
    assert cfg.behavior.queue_visible is True
    assert cfg.behavior.sidebar_visible is False
    assert cfg.behavior.animations is False
    assert cfg.behavior.cover_cache is False
    assert cfg.behavior.terminal_title is False
    assert cfg.behavior.notifications is True


def test_partial_config_keeps_defaults() -> None:
    cfg = parse_config_text('[behavior]\npoll_interval = 4\n')
    assert cfg.warnings == ()
    assert cfg.behavior.poll_interval == 4.0
    assert cfg.behavior.animations is True
    assert cfg.keys == DEFAULT_KEYS
    assert cfg.theme == ThemeConfig()


def test_invalid_entries_warn_and_fall_back() -> None:
    cfg = parse_config_text(
        """
        [theme]
        green = "not-a-colour"
        mystery = "#ffffff"
        [keys]
        play = 123
        not_an_action = "x"
        next = "ctrl+"
        [behavior]
        poll_interval = 0
        poll_something = true
        cover_protocol = "hologram"
        animations = "yes"
        [extra]
        foo = 1
        """,
        source="bad.toml",
    )
    blob = "\n".join(cfg.warnings)
    assert "theme.green" in blob
    assert "theme.mystery" in blob
    assert "keys.play" in blob
    assert "keys.not_an_action" in blob
    assert "keys.next" in blob
    assert "behavior.poll_interval" in blob
    assert "behavior.poll_something" in blob
    assert "behavior.cover_protocol" in blob
    assert "behavior.animations" in blob
    assert "extra" in blob
    # Everything invalid falls back to defaults.
    assert cfg.theme.green == DEFAULT_THEME["green"]
    assert cfg.keys["play_pause"] == "space"
    assert cfg.keys["next_track"] == "n"
    assert cfg.behavior.poll_interval == 1.0
    assert cfg.behavior.cover_protocol == "outline"
    assert cfg.behavior.animations is True
    assert cfg.warnings and all(isinstance(w, str) and w for w in cfg.warnings)


def test_invalid_toml_never_raises() -> None:
    cfg = parse_config_text("this is [not toml", source="broken.toml")
    assert cfg.warnings
    assert "broken.toml" in cfg.warnings[0]
    assert cfg.behavior == BehaviorConfig()
    assert cfg.keys == DEFAULT_KEYS


def test_cover_protocol_aliases() -> None:
    assert parse_config_text('[behavior]\ncover_protocol = "halfblocks"').behavior.cover_protocol == "halfblock"
    assert parse_config_text('[behavior]\ncover_protocol = "braille"').behavior.cover_protocol == "outline"
    assert parse_config_text('[behavior]\ncover_protocol = "1"').behavior.cover_protocol == "sixel"


def test_python310_fallback_parser_matches_sample() -> None:
    fast = parse_toml(SAMPLE_CONFIG, force_fallback=True)
    assert fast["theme"]["background"] == "#101820"
    assert fast["keys"]["play"] == "p"
    assert fast["behavior"]["poll_interval"] == 2.5
    assert fast["behavior"]["animations"] is False
    assert fast["behavior"]["notifications"] is True
    cfg = parse_config_text(SAMPLE_CONFIG, force_fallback=True)
    assert cfg.warnings == ()
    assert cfg.behavior.poll_interval == 2.5
    assert cfg.keys["toggle_queue"] == "w"
    # Comments and quoted values with hashes survive the fallback parser.
    parsed = parse_toml('green = "#00ff00" # accent\n', force_fallback=True)
    assert parsed["green"] == "#00ff00"
    # Unsupported syntax reports an error which load turns into a warning.
    bad = parse_config_text("[behavior\nanimations = false", force_fallback=True)
    assert bad.warnings
    assert bad.behavior.animations is True


def test_platform_paths(tmp_path: Path) -> None:
    home = tmp_path / "home"
    linux = config_path(env={}, platform="linux", home=home)
    assert linux == home / ".config" / "spot" / "config.toml"
    xdg = config_path(
        env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
        platform="linux",
        home=home,
    )
    assert xdg == tmp_path / "xdg" / "spot" / "config.toml"
    mac = config_path(env={}, platform="darwin", home=home)
    assert mac == home / "Library" / "Application Support" / "spot" / "config.toml"
    override = config_path(
        env={"SPOT_CONFIG": str(tmp_path / "custom.toml")},
        platform="linux",
        home=home,
    )
    assert override == tmp_path / "custom.toml"
    assert config_dir(platform="linux", home=home, env={}) == home / ".config" / "spot"
    assert cache_dir(env={}, platform="linux", home=home) == home / ".cache" / "spot"
    assert cache_dir(
        env={"XDG_CACHE_HOME": str(tmp_path / "cache")},
        platform="linux",
        home=home,
    ) == tmp_path / "cache" / "spot"
    assert cache_dir(env={}, platform="darwin", home=home) == (
        home / "Library" / "Caches" / "spot"
    )


def test_load_config_missing_and_file_errors(tmp_path: Path) -> None:
    missing = load_config(tmp_path / "nope.toml")
    assert missing.warnings == ()
    assert missing.behavior == BehaviorConfig()

    path = tmp_path / "config.toml"
    path.write_text(SAMPLE_CONFIG, encoding="utf-8")
    cfg = load_config(path)
    assert cfg.warnings == ()
    assert cfg.behavior.poll_interval == 2.5
    assert cfg.path == str(path)

    # Reading a directory raises OSError and must degrade gracefully.
    cfg_dir = load_config(tmp_path)
    assert cfg_dir.warnings
    assert "could not read config" in cfg_dir.warnings[0]
    assert cfg_dir.behavior == BehaviorConfig()


def test_env_overrides_config_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        sixel.set_default_cover_protocol("halfblock")
        monkeypatch.delenv("SPOT_COVER_PROTOCOL", raising=False)
        assert sixel.cover_protocol() == "halfblock"
        monkeypatch.setenv("SPOT_COVER_PROTOCOL", "outline")
        assert sixel.cover_protocol() == "outline"

        cover_cache.set_default_cover_cache(False)
        monkeypatch.delenv("SPOT_COVER_CACHE", raising=False)
        assert cover_cache.cover_cache_enabled() is False
        monkeypatch.setenv("SPOT_COVER_CACHE", "1")
        assert cover_cache.cover_cache_enabled() is True
        monkeypatch.setenv("SPOT_COVER_CACHE", "0")
        assert cover_cache.cover_cache_enabled() is False
    finally:
        sixel.set_default_cover_protocol("outline")
        cover_cache.set_default_cover_cache(True)


# -- palette helpers -------------------------------------------------------------
def test_palette_fuzzy_filtering() -> None:
    ids = lambda q: [cmd.id for cmd in filter_commands(q)]
    assert len(filter_commands("")) == len(COMMANDS)
    assert ids("vol")[0] == "volume"
    assert ids("volume 40")[0] == "volume"
    assert ids("sleep 30m")[0] == "sleep"
    assert ids("seek 1:30")[0] == "seek"
    assert ids("play liked songs")[0] == "play_liked"
    assert ids("open queue")[0] == "open_queue"
    assert ids("open cover")[0] == "open_cover"
    assert ids("open lyrics")[0] == "open_lyrics"
    assert ids("search daft punk")[0] == "search"
    assert ids("quit")[0] == "quit"
    assert ids("zzzzzz") == []


def test_palette_resolve_and_split() -> None:
    assert split_query("  volume 40 ") == ("volume", "40")
    assert split_query("play/pause") == ("play/pause", "")
    assert split_query("") == ("", "")
    cmd, args = resolve_command("volume 40")
    assert cmd is not None and cmd.id == "volume" and args == "40"
    cmd, args = resolve_command("play liked songs")
    assert cmd is not None and cmd.id == "play_liked" and args == ""
    cmd, args = resolve_command("search daft punk")
    assert cmd is not None and cmd.id == "search" and args == "daft punk"
    cmd, _ = resolve_command("no such thing")
    assert cmd is None


def test_fallback_single_quoted_literal_string() -> None:
    from spot.config import _fallback_value

    assert _fallback_value(r"'C:\new\path'", 1) == r"C:\new\path"
    with pytest.raises(ValueError):
        _fallback_value("'it's'", 1)


def test_duration_and_seek_parsers() -> None:
    assert parse_duration_seconds("30m") == 1800
    assert parse_duration_seconds("1h") == 3600
    assert parse_duration_seconds("1h30m") == 5400
    assert parse_duration_seconds("90s") == 90
    assert parse_duration_seconds("0.2s") == pytest.approx(0.2)
    assert parse_duration_seconds("1:30") == 90
    assert parse_duration_seconds("1:30:00") == 5400
    for bad in ("", "abc", "0m", "1:99", "-5m", "9" * 308 + "h"):
        assert parse_duration_seconds(bad) is None
    assert parse_seek_seconds("1:30") == 90
    assert parse_seek_seconds("90") == 90
    assert parse_seek_seconds("90s") == 90
    assert parse_seek_seconds("0:45") == 45
    for bad in ("", "abc", "-4", "1:75", "inf", "nan"):
        assert parse_seek_seconds(bad) is None
