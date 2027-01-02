"""Small, credential-free UI session state persisted between launches.

Only UI preferences are stored here (last query/search history, last opened
view, focused panel, queue visibility, cover protocol and lyrics preference).
Passwords, cookies, tokens and playback/login state are never written.  All
file operations are best-effort: a missing, unreadable or corrupt file yields
defaults instead of raising, and writes are atomic (temp file + ``os.replace``).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .config import COVER_PROTOCOLS

MAX_HISTORY = 50
_ALLOWED_FOCUS = ("search", "results", "library", "queue")
_VIEW_STRING_FIELDS = {
    "search": ("query",),
    "library": ("title", "meta", "item_kind", "subtitle", "count"),
    "href": ("href", "title", "track_kind"),
}


def session_dir(
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    """Return the directory used for spot's session state file."""
    environ = os.environ if env is None else env
    home_path = Path(home).expanduser() if home is not None else Path.home()
    plat = platform if platform is not None else sys.platform
    if plat == "darwin":
        return home_path / "Library" / "Application Support" / "spot"
    xdg = environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else home_path / ".local" / "state"
    return base / "spot"


def session_path(
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    """Return the session JSON path (``SPOT_SESSION_FILE`` overrides it)."""
    environ = os.environ if env is None else env
    override = environ.get("SPOT_SESSION_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return session_dir(env=environ, platform=platform, home=home) / "session.json"


_ALLOWED_SEARCH_TYPES = ("all", "songs", "albums", "artists", "playlists", "episodes")


@dataclass
class SessionState:
    last_query: str = ""
    search_history: list[str] = field(default_factory=list)
    last_view: dict[str, str] = field(default_factory=dict)
    focus: str = ""
    queue_visible: bool | None = None
    cover_protocol: str = ""
    lyrics_auto_scroll: bool = True
    search_type: str = "all"

    def is_empty(self) -> bool:
        return not (
            self.last_query.strip()
            or self.search_history
            or self.last_view
            or self.focus
            or self.queue_visible is not None
            or self.cover_protocol
            or self.lyrics_auto_scroll is False
            or self.search_type != "all"
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "version": 1,
            "last_query": self.last_query,
            "search_history": list(self.search_history),
            "last_view": dict(self.last_view),
            "focus": self.focus,
            "queue_visible": self.queue_visible,
            "cover_protocol": self.cover_protocol,
            "lyrics_auto_scroll": self.lyrics_auto_scroll,
            "search_type": self.search_type,
        }
        return data


def _short_text(value: Any, limit: int = 500) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _parse_history(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        text = item.strip()[:500]
        if not text:
            continue
        low = text.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(text)
    return out[-MAX_HISTORY:]


def _parse_view(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    kind = value.get("kind")
    if kind not in _VIEW_STRING_FIELDS:
        return {}
    cleaned: dict[str, str] = {"kind": kind}
    for field_name in _VIEW_STRING_FIELDS[kind]:
        text = _short_text(value.get(field_name))
        if text:
            cleaned[field_name] = text
    if kind == "search" and not cleaned.get("query"):
        return {}
    if kind == "library" and not cleaned.get("title"):
        return {}
    if kind == "href" and not cleaned.get("href"):
        return {}
    return cleaned


def session_from_dict(raw: Any) -> SessionState:
    """Validate untrusted JSON data into a safe :class:`SessionState`."""
    if not isinstance(raw, dict):
        return SessionState()
    focus = raw.get("focus")
    if focus not in _ALLOWED_FOCUS:
        focus = ""
    queue_raw = raw.get("queue_visible")
    queue_visible = queue_raw if isinstance(queue_raw, bool) else None
    protocol_raw = raw.get("cover_protocol")
    cover_protocol = (
        protocol_raw.strip().lower()
        if isinstance(protocol_raw, str) and protocol_raw.strip().lower() in COVER_PROTOCOLS
        else ""
    )
    auto_raw = raw.get("lyrics_auto_scroll")
    lyrics_auto_scroll = auto_raw if isinstance(auto_raw, bool) else True
    type_raw = raw.get("search_type")
    search_type = (
        type_raw.strip().lower()
        if isinstance(type_raw, str) and type_raw.strip().lower() in _ALLOWED_SEARCH_TYPES
        else "all"
    )
    return SessionState(
        last_query=_short_text(raw.get("last_query")),
        search_history=_parse_history(raw.get("search_history")),
        last_view=_parse_view(raw.get("last_view")),
        focus=focus,
        queue_visible=queue_visible,
        cover_protocol=cover_protocol,
        lyrics_auto_scroll=lyrics_auto_scroll,
        search_type=search_type,
    )


def load_session(
    path: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: str | os.PathLike[str] | None = None,
) -> SessionState:
    """Load session state; missing, unreadable or corrupt files give defaults."""
    file_path = (
        Path(path).expanduser()
        if path is not None
        else session_path(env=env, platform=platform, home=home)
    )
    try:
        if not file_path.is_file():
            return SessionState()
        text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return SessionState()
    try:
        raw = json.loads(text)
    except (ValueError, TypeError):
        return SessionState()
    return session_from_dict(raw)


def _remove_file(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def save_session(
    state: SessionState,
    path: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: str | os.PathLike[str] | None = None,
) -> bool:
    """Atomically persist session state; empty state removes the file.

    Returns ``True`` when a file was written or removed successfully and
    ``False`` on any filesystem error (never raises).
    """
    file_path = (
        Path(path).expanduser()
        if path is not None
        else session_path(env=env, platform=platform, home=home)
    )
    if state.is_empty():
        _remove_file(file_path)
        return True
    tmp_path: str | None = None
    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n"
        fd, tmp_path = tempfile.mkstemp(
            prefix=".session-", suffix=".tmp", dir=str(file_path.parent)
        )
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, file_path)
        tmp_path = None
        return True
    except OSError:
        return False
    finally:
        if tmp_path is not None:
            _remove_file(Path(tmp_path))


def push_history(
    history: list[str], query: str, *, limit: int = MAX_HISTORY
) -> list[str]:
    """Return a new history list with ``query`` as the most recent entry."""
    text = query.strip()
    if not text:
        return list(history)
    low = text.lower()
    out = [item for item in history if item.strip().lower() != low]
    out.append(text)
    if len(out) > limit:
        out = out[-limit:]
    return out


def clear_history(state: SessionState) -> SessionState:
    """Return ``state`` with search history and last view/query cleared."""
    return SessionState(
        last_query="",
        search_history=[],
        last_view={},
        focus=state.focus,
        queue_visible=state.queue_visible,
        cover_protocol=state.cover_protocol,
        lyrics_auto_scroll=state.lyrics_auto_scroll,
    )
