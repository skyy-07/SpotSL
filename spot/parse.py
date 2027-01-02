"""Pure parsing helpers (unit-testable, no browser or Textual imports)."""
from __future__ import annotations

import re
from typing import Any

from .models import LibraryItem, PlayerState, Track

_CLOCK_RE = re.compile(r"(\d+):(\d{2})(?::(\d{2}))?")


def format_ms(ms: int | float | None) -> str:
    """Format milliseconds as m:ss (or h:mm:ss for long audio)."""
    if ms is None:
        return "0:00"
    total_seconds = max(0, int(ms) // 1000)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def parse_clock(text: str | None) -> int:
    """Parse the first m:ss / h:mm:ss clock in a string into milliseconds."""
    if not text:
        return 0
    match = _CLOCK_RE.search(text)
    if not match:
        return 0
    first, second, third = match.groups()
    if third is None:
        minutes, seconds = int(first), int(second)
        return (minutes * 60 + seconds) * 1000
    return (int(first) * 3600 + int(second) * 60 + int(third)) * 1000


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def parse_rows(raw: Any) -> list[Track]:
    """Convert the JSON value returned by ROWS_JS into Track objects."""
    rows: list[Track] = []
    if not isinstance(raw, list):
        return rows
    for item in raw:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        rows.append(
            Track(
                title=title,
                artist=str(item.get("artist") or "").strip(),
                href=str(item.get("href") or "").strip(),
                kind=str(item.get("kind") or "").strip() or "song",
            )
        )
    return rows


def parse_library(raw: Any) -> list[LibraryItem]:
    items: list[LibraryItem] = []
    if not isinstance(raw, list):
        return items
    seen: set[tuple[str, str]] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()
        if not title:
            continue
        meta = str(entry.get("meta") or "").strip()
        key = (title, meta)
        if key in seen:
            continue
        seen.add(key)
        items.append(
            LibraryItem(
                title=title,
                meta=meta,
                kind=str(entry.get("kind") or "").strip(),
                subtitle=str(entry.get("subtitle") or "").strip(),
                count=str(entry.get("count") or "").strip(),
            )
        )
    return items


def parse_queue(raw: Any) -> tuple[bool, list[Track]]:
    if not isinstance(raw, dict):
        return False, []
    open_ = bool(raw.get("pressed"))
    rows: list[Track] = []
    for entry in raw.get("rows") or []:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()
        if not title:
            continue
        href = str(entry.get("href") or "").strip()
        rows.append(
            Track(
                title=title,
                artist=str(entry.get("artist") or "").strip(),
                href=href,
                kind="episode" if "/episode/" in href else "song",
            )
        )
    return open_, rows


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return bool(value)


def _as_int(value: Any) -> int:
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def parse_state(raw: Any) -> PlayerState:
    """Map the JSON value returned by STATE_JS into PlayerState."""
    if not isinstance(raw, dict):
        return PlayerState(connected=True, logged_in=False, error="Unexpected response from Spotify")

    url = str(raw.get("href") or "")
    doc_title = str(raw.get("docTitle") or "")
    host = str(raw.get("host") or "")
    path = str(raw.get("path") or "")
    if host != "open.spotify.com":
        return PlayerState(
            connected=True,
            logged_in=False,
            url=url,
            doc_title=doc_title,
            error="Waiting for Spotify login in the Brave window…",
        )
    if path.startswith("/login") or not raw.get("hasApp"):
        return PlayerState(
            connected=True,
            logged_in=False,
            url=url,
            doc_title=doc_title,
            error="Waiting for Spotify login in the Brave window…",
        )

    position_ms = _as_int(raw.get("positionMs"))
    duration_ms = _as_int(raw.get("durationMs"))
    pos_text = str(raw.get("positionText") or "").strip()
    dur_text = str(raw.get("durationText") or "").strip()
    if not position_ms and pos_text:
        position_ms = parse_clock(pos_text)
    if not duration_ms and dur_text:
        duration_ms = parse_clock(dur_text)
    if not pos_text:
        pos_text = format_ms(position_ms)
    if not dur_text:
        dur_text = format_ms(duration_ms)

    volume: float | None
    try:
        volume = clamp(float(raw.get("volume"))) if raw.get("volume") is not None else None
    except (TypeError, ValueError):
        volume = None

    shuffle_mode = str(raw.get("shuffleMode") or "off")
    if shuffle_mode not in ("off", "on", "smart"):
        shuffle_mode = "off"
    repeat_mode = str(raw.get("repeatMode") or "off")
    if repeat_mode not in ("off", "all", "one"):
        repeat_mode = "off"

    return PlayerState(
        connected=True,
        logged_in=True,
        url=url,
        doc_title=doc_title,
        page_kind=str(raw.get("pageKind") or "other"),
        title=str(raw.get("title") or "").strip(),
        artist=str(raw.get("artist") or "").strip(),
        track_href=str(raw.get("trackHref") or "").strip(),
        cover=str(raw.get("cover") or "").strip(),
        playing=_as_bool(raw.get("playing")),
        play_pause_available=_as_bool(raw.get("playPauseAvailable")),
        position_ms=position_ms,
        duration_ms=duration_ms,
        position_text=pos_text,
        duration_text=dur_text,
        seekable=_as_bool(raw.get("seekable")) and duration_ms > 0,
        volume=volume,
        volume_available=_as_bool(raw.get("volumeAvailable")),
        muted=_as_bool(raw.get("muted")),
        like_available=_as_bool(raw.get("likeAvailable")),
        liked=_as_bool(raw.get("liked")),
        shuffle_mode=shuffle_mode,
        shuffle_label=str(raw.get("shuffleLabel") or ""),
        shuffle_available=_as_bool(raw.get("shuffleAvailable")),
        repeat_mode=repeat_mode,
        repeat_label=str(raw.get("repeatLabel") or ""),
        repeat_available=_as_bool(raw.get("repeatAvailable")),
        queue_open=_as_bool(raw.get("queueOpen")),
        ad_playing=_as_bool(raw.get("adPlaying")),
        playback_error=str(raw.get("playbackError") or "").strip(),
    )
