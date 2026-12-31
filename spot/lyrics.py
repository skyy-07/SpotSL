"""Public lyrics fetching and LRC timestamp parsing via LRCLIB.

Uses stdlib ``urllib.request`` only — no API keys, no Spotify private API, and
no extra dependencies.  Results (including misses) are cached in memory so
background polling never spams the network.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass

_LRCLIB_GET = "https://lrclib.net/api/get"
_LRCLIB_SEARCH = "https://lrclib.net/api/search"
_USER_AGENT = "spot-terminal/0.1 (https://github.com/skyy-07/SpotSL)"
_CACHE_LIMIT = 64
_TIMEOUT = 6.0

_LRC_TIME_RE = re.compile(r"\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]")
_CACHE: OrderedDict[tuple[str, str], LyricsResult | None] = OrderedDict()


class LyricsError(Exception):
    """Raised when lyrics fetching fails due to a network or decode error."""


@dataclass(frozen=True)
class LyricLine:
    """A single lyric line; ``time_ms`` is ``None`` for plain unsynced lyrics."""

    time_ms: int | None
    text: str


@dataclass(frozen=True)
class LyricsResult:
    """Fetched lyrics for a track."""

    title: str
    artist: str
    lines: tuple[LyricLine, ...]
    synced: bool = False
    source: str = "lrclib"


def parse_lrc(lrc_text: str) -> tuple[LyricLine, ...]:
    """Parse LRC-formatted synced lyrics into chronologically ordered lines."""
    entries: list[LyricLine] = []
    for raw_line in lrc_text.splitlines():
        matches = list(_LRC_TIME_RE.finditer(raw_line))
        if not matches:
            continue
        text = _LRC_TIME_RE.sub("", raw_line).strip()
        for match in matches:
            minutes = int(match.group(1))
            seconds = int(match.group(2))
            frac = match.group(3) or "0"
            if len(frac) == 1:
                millis = int(frac) * 100
            elif len(frac) == 2:
                millis = int(frac) * 10
            else:
                millis = int(frac[:3])
            time_ms = (minutes * 60 + seconds) * 1000 + millis
            entries.append(LyricLine(time_ms=time_ms, text=text or "♪"))
    entries.sort(key=lambda line: line.time_ms if line.time_ms is not None else 0)
    return tuple(entries)


def parse_plain_lyrics(plain_text: str) -> tuple[LyricLine, ...]:
    """Split plain unsynced lyrics into ``LyricLine`` entries."""
    lines = [line.rstrip() for line in plain_text.splitlines()]
    # Trim leading/trailing blank lines while preserving stanza breaks inside.
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return tuple(LyricLine(time_ms=None, text=line) for line in lines)


def active_line_index(lines: tuple[LyricLine, ...], position_ms: int) -> int:
    """Return index of the active synced lyric line at ``position_ms`` (or ``-1``)."""
    active = -1
    for idx, line in enumerate(lines):
        if line.time_ms is None:
            continue
        if line.time_ms <= position_ms:
            active = idx
        else:
            break
    return active


def _cache_key(title: str, artist: str) -> tuple[str, str]:
    return (title.strip().lower(), artist.strip().lower())


def _request_json(url: str, timeout: float = _TIMEOUT) -> object:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read(512_000)
    return json.loads(payload.decode("utf-8", errors="replace"))


def _build_result(
    data: dict[str, object],
    title: str,
    artist: str,
) -> LyricsResult | None:
    synced_raw = data.get("syncedLyrics")
    if isinstance(synced_raw, str) and synced_raw.strip():
        lines = parse_lrc(synced_raw)
        if lines:
            return LyricsResult(
                title=str(data.get("trackName") or title),
                artist=str(data.get("artistName") or artist),
                lines=lines,
                synced=True,
                source="lrclib",
            )
    plain_raw = data.get("plainLyrics")
    if isinstance(plain_raw, str) and plain_raw.strip():
        lines = parse_plain_lyrics(plain_raw)
        if lines:
            return LyricsResult(
                title=str(data.get("trackName") or title),
                artist=str(data.get("artistName") or artist),
                lines=lines,
                synced=False,
                source="lrclib",
            )
    return None


def _store_cache(key: tuple[str, str], result: LyricsResult | None) -> None:
    _CACHE[key] = result
    _CACHE.move_to_end(key)
    while len(_CACHE) > _CACHE_LIMIT:
        _CACHE.popitem(last=False)


def _clean_artist(artist: str) -> str:
    """Take the primary artist name from comma-separated Spotify bylines."""
    return artist.split(",")[0].strip()


def fetch_lyrics(
    title: str,
    artist: str,
    *,
    duration_ms: int = 0,
    timeout: float = _TIMEOUT,
) -> LyricsResult | None:
    """Fetch synced or plain lyrics for ``(title, artist)`` from LRCLIB."""
    title = title.strip()
    artist = artist.strip()
    if not title:
        return None
    key = _cache_key(title, artist)
    if key in _CACHE:
        _CACHE.move_to_end(key)
        return _CACHE[key]

    primary_artist = _clean_artist(artist)
    params: dict[str, str] = {"track_name": title}
    if primary_artist:
        params["artist_name"] = primary_artist
    if duration_ms > 0:
        params["duration"] = str(round(duration_ms / 1000))

    get_url = f"{_LRCLIB_GET}?{urllib.parse.urlencode(params)}"
    try:
        data = _request_json(get_url, timeout=timeout)
        if isinstance(data, dict):
            result = _build_result(data, title, artist)
            if result is not None:
                _store_cache(key, result)
                return result
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise LyricsError(f"lyrics lookup failed: HTTP {exc.code}") from exc
    except Exception as exc:
        raise LyricsError(f"lyrics lookup failed: {exc}") from exc

    # Fallback: fuzzy search on title + primary artist.
    query = f"{title} {primary_artist}".strip()
    search_url = f"{_LRCLIB_SEARCH}?{urllib.parse.urlencode({'q': query})}"
    try:
        items = _request_json(search_url, timeout=timeout)
    except Exception as exc:
        raise LyricsError(f"lyrics search failed: {exc}") from exc

    if isinstance(items, list):
        # Prefer synced lyrics when available.
        for prefer_synced in (True, False):
            for item in items:
                if not isinstance(item, dict):
                    continue
                result = _build_result(item, title, artist)
                if result is not None and (not prefer_synced or result.synced):
                    _store_cache(key, result)
                    return result

    _store_cache(key, None)
    return None
