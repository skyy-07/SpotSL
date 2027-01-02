"""User configuration for spot (``config.toml``).

Parsing lives here as pure, Textual-free code so it can be unit-tested
without starting the TUI.  Python 3.11+ uses the standard library ``tomllib``;
on Python 3.10 a small fallback parser handles the flat/table TOML subset
spot's config file uses (comments, ``[section]`` headers and scalar values).

Invalid or unknown entries never crash startup: each bad value is reported in
``Config.warnings`` and falls back to its default.
"""
from __future__ import annotations

import ast
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

try:  # Python 3.11+
    import tomllib  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - exercised on Python 3.10
    tomllib = None  # type: ignore[assignment]


DEFAULT_THEME = {
    "background": "#0a0f14",
    "panel": "#10161d",
    "border": "#22303c",
    "text": "#e6edf3",
    "muted": "#8b98a5",
    "green": "#1db954",
    "green_bright": "#1ed760",
}

# Canonical action id -> default key spec.  Action ids match Binding ids in
# spot/app.py so ``App.set_keymap`` can remap them.
DEFAULT_KEYS: dict[str, str] = {
    "play_pause": "space",
    "next_track": "n",
    "previous_track": "b",
    "focus_search": "slash",
    "toggle_queue": "u",
    "cover": "c",
    "lyrics": "y",
    "like": "l",
    "shuffle": "s",
    "repeat": "r",
    "volume_up": "plus,equals_sign",
    "volume_down": "minus",
    "mute": "m",
    "quit_app": "q",
    "help": "question_mark",
    "command_palette": "colon",
    "quick_filter": "f",
    "context_menu": "a",
    "refresh_player": "ctrl+r",
}

KEY_ALIASES = {
    "play": "play_pause",
    "pause": "play_pause",
    "playpause": "play_pause",
    "next": "next_track",
    "prev": "previous_track",
    "previous": "previous_track",
    "search": "focus_search",
    "queue": "toggle_queue",
    "like": "like",
    "heart": "like",
    "volumeup": "volume_up",
    "vol_up": "volume_up",
    "volumedown": "volume_down",
    "vol_down": "volume_down",
    "quit": "quit_app",
    "palette": "command_palette",
    "actions": "context_menu",
}

_KEY_TOKEN_RE = re.compile(r"^[A-Za-z0-9_+:/?.,=<>-]+$")
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

COVER_PROTOCOLS = ("outline", "halfblock", "sixel")


@dataclass(frozen=True)
class ThemeConfig:
    background: str = DEFAULT_THEME["background"]
    panel: str = DEFAULT_THEME["panel"]
    border: str = DEFAULT_THEME["border"]
    text: str = DEFAULT_THEME["text"]
    muted: str = DEFAULT_THEME["muted"]
    green: str = DEFAULT_THEME["green"]
    green_bright: str = DEFAULT_THEME["green_bright"]

    def as_dict(self) -> dict[str, str]:
        return {
            "background": self.background,
            "panel": self.panel,
            "border": self.border,
            "text": self.text,
            "muted": self.muted,
            "green": self.green,
            "green_bright": self.green_bright,
        }


@dataclass(frozen=True)
class BehaviorConfig:
    poll_interval: float = 1.0
    cover_protocol: str = "outline"
    queue_visible: bool = False
    sidebar_visible: bool = True
    animations: bool = True
    cover_cache: bool = True
    terminal_title: bool = True
    title_progress: bool = False
    notifications: bool = False


@dataclass(frozen=True)
class Config:
    theme: ThemeConfig = field(default_factory=ThemeConfig)
    keys: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_KEYS))
    behavior: BehaviorConfig = field(default_factory=BehaviorConfig)
    warnings: tuple[str, ...] = ()
    path: str = ""
    # Dot-separated keys explicitly present (and valid) in the config file.
    explicit: frozenset[str] = frozenset()


# -- platform paths ------------------------------------------------------------
def _platform(platform: str | None) -> str:
    return platform if platform is not None else sys.platform


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def config_dir(
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    """Return spot's config directory for the current platform."""
    environ = _env(env)
    home_path = Path(home).expanduser() if home is not None else Path.home()
    if _platform(platform) == "darwin":
        return home_path / "Library" / "Application Support" / "spot"
    xdg = environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else home_path / ".config"
    return base / "spot"


def cache_dir(
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    """Return spot's cache directory for the current platform."""
    environ = _env(env)
    home_path = Path(home).expanduser() if home is not None else Path.home()
    if _platform(platform) == "darwin":
        return home_path / "Library" / "Caches" / "spot"
    xdg = environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else home_path / ".cache"
    return base / "spot"


def config_path(
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    """Return the config file path (``SPOT_CONFIG`` overrides the default)."""
    environ = _env(env)
    override = environ.get("SPOT_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return config_dir(env=env, platform=platform, home=home) / "config.toml"


# -- TOML loading --------------------------------------------------------------
def _strip_comment(line: str) -> str:
    out: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in line:
        if quote is not None:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out)


def _fallback_value(raw: str, lineno: int) -> Any:
    text = raw.strip()
    if not text:
        raise ValueError(f"line {lineno}: missing value")
    low = text.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if (
        text[0] == "'"
        and len(text) >= 2
        and text[-1] == "'"
        and not text.startswith("'''")
        and "'" not in text[1:-1]
    ):
        return text[1:-1]
    if text[0] in ('"', "'"):
        try:
            value = ast.literal_eval(text)
        except Exception as exc:
            raise ValueError(f"line {lineno}: invalid string") from exc
        if not isinstance(value, str):
            raise ValueError(f"line {lineno}: invalid string")
        return value
    if re.fullmatch(r"[+-]?\d+", text):
        return int(text)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\d*\.\d+|\d+[eE][+-]?\d+)", text):
        return float(text)
    raise ValueError(f"line {lineno}: unsupported value {text!r}")


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal TOML parser for Python 3.10 (tables + scalar values)."""
    data: dict[str, Any] = {}
    current: dict[str, Any] = data
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("["):
            if not line.endswith("]") or line.startswith("[["):
                raise ValueError(f"line {lineno}: invalid table header")
            name = line[1:-1].strip().strip('"').strip("'")
            if not name or "." in name:
                raise ValueError(f"line {lineno}: invalid table header")
            section = data.get(name)
            if section is None:
                section = {}
                data[name] = section
            if not isinstance(section, dict):
                raise ValueError(f"line {lineno}: table {name!r} conflicts")
            current = section
            continue
        if "=" not in line:
            raise ValueError(f"line {lineno}: expected key = value")
        key_raw, value_raw = line.split("=", 1)
        key = key_raw.strip().strip('"').strip("'")
        if not key or any(ch.isspace() for ch in key):
            raise ValueError(f"line {lineno}: invalid key")
        if key in current:
            raise ValueError(f"line {lineno}: duplicate key {key!r}")
        current[key] = _fallback_value(value_raw, lineno)
    return data


def parse_toml(text: str, *, force_fallback: bool = False) -> dict[str, Any]:
    """Parse TOML using tomllib (3.11+) or the small 3.10 fallback parser."""
    if not force_fallback and tomllib is not None:
        parsed = tomllib.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    return _parse_toml_fallback(text)


# -- validation ----------------------------------------------------------------
def _valid_key_spec(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    spec = value.strip()
    if not spec or any(ch.isspace() for ch in spec):
        return False
    parts = [part for part in spec.split(",")]
    if any(not part for part in parts):
        return False
    for part in parts:
        # Modifier combinations like shift+up or ctrl+shift+p are valid; a
        # trailing modifier alone (e.g. "ctrl+") is not.
        tokens = part.split("+")
        if any(not token for token in tokens):
            return False
        if not _KEY_TOKEN_RE.match(part):
            return False
    return True


def _canonical_action(name: str) -> str | None:
    low = name.strip().lower().replace("-", "_")
    if low in DEFAULT_KEYS:
        return low
    if low in KEY_ALIASES:
        return KEY_ALIASES[low]
    return None


def parse_config_text(
    text: str, *, force_fallback: bool = False, source: str = ""
) -> Config:
    """Parse config TOML text, falling back per-field with warnings."""
    warnings: list[str] = []
    try:
        raw = parse_toml(text, force_fallback=force_fallback)
    except Exception as exc:
        label = source or "config"
        return Config(
            warnings=(f"{label}: could not parse TOML ({exc}); using defaults",),
            path=source,
        )

    theme_values = dict(DEFAULT_THEME)
    key_values = dict(DEFAULT_KEYS)
    behavior_values: dict[str, Any] = {
        "poll_interval": BehaviorConfig.poll_interval,
        "cover_protocol": BehaviorConfig.cover_protocol,
        "queue_visible": BehaviorConfig.queue_visible,
        "sidebar_visible": BehaviorConfig.sidebar_visible,
        "animations": BehaviorConfig.animations,
        "cover_cache": BehaviorConfig.cover_cache,
        "terminal_title": BehaviorConfig.terminal_title,
        "title_progress": BehaviorConfig.title_progress,
        "notifications": BehaviorConfig.notifications,
    }
    explicit: set[str] = set()

    known_sections = {"theme", "keys", "behavior"}
    for section, body in raw.items():
        if section not in known_sections:
            warnings.append(
                f"{section}: unknown config section (expected theme, keys or behavior)"
            )
            continue
        if not isinstance(body, dict):
            warnings.append(f"{section}: expected a [section] table")
            continue
        if section == "theme":
            for key, value in body.items():
                if key not in DEFAULT_THEME:
                    warnings.append(f"theme.{key}: unknown theme colour")
                    continue
                if not isinstance(value, str) or not _HEX_RE.match(value.strip()):
                    warnings.append(
                        f"theme.{key}: expected a hex colour like #1db954 "
                        f"(got {value!r}); using default {DEFAULT_THEME[key]}"
                    )
                    continue
                theme_values[key] = value.strip().lower()
                explicit.add(f"theme.{key}")
        elif section == "keys":
            for name, value in body.items():
                canonical = _canonical_action(name)
                if canonical is None:
                    warnings.append(f"keys.{name}: unknown action {name!r}")
                    continue
                if not _valid_key_spec(value):
                    warnings.append(
                        f"keys.{name}: expected a key name like 'space' or "
                        f"'ctrl+p' (got {value!r}); using default "
                        f"{DEFAULT_KEYS[canonical]!r}"
                    )
                    continue
                key_values[canonical] = value.strip()
                explicit.add(f"keys.{canonical}")
        elif section == "behavior":
            for key, value in body.items():
                if key not in behavior_values:
                    warnings.append(f"behavior.{key}: unknown setting")
                    continue
                if key == "poll_interval":
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not (0.05 <= float(value) <= 60.0)
                    ):
                        warnings.append(
                            f"behavior.poll_interval: expected a number between "
                            f"0.05 and 60 seconds (got {value!r}); using "
                            f"{behavior_values[key]}"
                        )
                        continue
                    behavior_values[key] = float(value)
                    explicit.add(f"behavior.{key}")
                elif key == "cover_protocol":
                    if not isinstance(value, str):
                        warnings.append(
                            f"behavior.cover_protocol: expected outline, halfblock "
                            f"or sixel (got {value!r}); using outline"
                        )
                        continue
                    proto = value.strip().lower()
                    aliases = {
                        "halfblocks": "halfblock",
                        "half": "halfblock",
                        "pixel": "halfblock",
                        "image": "halfblock",
                        "1": "sixel",
                        "true": "sixel",
                        "on": "sixel",
                        "braille": "outline",
                    }
                    proto = aliases.get(proto, proto)
                    if proto not in COVER_PROTOCOLS:
                        warnings.append(
                            f"behavior.cover_protocol: expected outline, halfblock "
                            f"or sixel (got {value!r}); using outline"
                        )
                        continue
                    behavior_values[key] = proto
                    explicit.add(f"behavior.{key}")
                else:
                    if not isinstance(value, bool):
                        warnings.append(
                            f"behavior.{key}: expected true or false (got {value!r}); "
                            f"using {behavior_values[key]}"
                        )
                        continue
                    behavior_values[key] = value
                    explicit.add(f"behavior.{key}")

    return Config(
        theme=ThemeConfig(**theme_values),
        keys=key_values,
        behavior=BehaviorConfig(**behavior_values),
        warnings=tuple(warnings),
        path=source,
        explicit=frozenset(explicit),
    )


def load_config(
    path: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Config:
    """Load config from ``path`` (or the platform default); never raises."""
    file_path = (
        Path(path).expanduser()
        if path is not None
        else config_path(env=env, platform=platform, home=home)
    )
    try:
        exists = file_path.exists()
    except OSError:
        exists = False
    if not exists:
        return Config(path=str(file_path))
    try:
        text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        return Config(
            warnings=(f"{file_path}: could not read config ({exc}); using defaults",),
            path=str(file_path),
        )
    return parse_config_text(text, source=str(file_path))
