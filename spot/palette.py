"""Command palette definitions, fuzzy matching and argument parsing.

Pure helpers with no Textual imports so they can be unit-tested directly.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class PaletteCommand:
    id: str
    title: str
    usage: str
    description: str
    aliases: tuple[str, ...] = ()
    takes_args: bool = False


COMMANDS: tuple[PaletteCommand, ...] = (
    PaletteCommand("play_pause", "play/pause", "play/pause", "Toggle playback", ("play", "pause", "resume")),
    PaletteCommand("next_track", "next", "next", "Skip to the next track", ("skip",)),
    PaletteCommand("previous_track", "previous", "previous", "Go to the previous track", ("prev", "back")),
    PaletteCommand("like", "like", "like", "Like / unlike the current track", ("heart", "unlike")),
    PaletteCommand("shuffle", "shuffle", "shuffle [off|on|smart]", "Toggle or set shuffle mode", takes_args=True),
    PaletteCommand("repeat", "repeat", "repeat [off|all|one]", "Cycle repeat or set repeat mode", takes_args=True),
    PaletteCommand("volume", "volume", "volume <0-100|up|down>", "Set volume or nudge it up/down", ("vol",), takes_args=True),
    PaletteCommand("seek", "seek", "seek <mm:ss|seconds>", "Seek to a position in the current track", takes_args=True),
    PaletteCommand("sleep", "sleep", "sleep <duration|off>", "Set or cancel a sleep timer (empty opens choices)", ("timer",), takes_args=True),
    PaletteCommand("search", "search", "search <query>", "Search Spotify for a song, artist or playlist", ("find",), takes_args=True),
    PaletteCommand("play_liked", "play liked songs", "play liked songs", "Open your Liked Songs playlist", ("liked",)),
    PaletteCommand("open_queue", "open queue", "open queue", "Show or hide the queue panel", ("queue",)),
    PaletteCommand("open_cover", "open cover", "open cover", "Open the large Now Playing cover view", ("cover", "now playing")),
    PaletteCommand("open_lyrics", "open lyrics", "open lyrics", "Open synced lyrics for the current track", ("lyrics",)),
    PaletteCommand("cover_protocol", "cover protocol", "cover protocol <outline|halfblock|sixel>", "Choose how cover art is rendered", ("protocol", "cover mode"), takes_args=True),
    PaletteCommand("quick_filter", "filter", "filter", "Quick-filter the focused list", ("quick filter",)),
    PaletteCommand("context_menu", "context actions", "context actions", "Open actions for the highlighted row", ("actions",)),
    PaletteCommand("refresh_player", "refresh player", "refresh player", "Reload the Spotify Web Player", ("refresh web player",)),
    PaletteCommand("refresh_library", "refresh library", "refresh library", "Refresh Your Library from Spotify"),
    PaletteCommand("mute", "mute", "mute", "Toggle mute"),
    PaletteCommand("help", "help", "help", "Show keyboard shortcuts"),
    PaletteCommand("clear_history", "clear history", "clear history", "Clear saved search history and last view"),
    PaletteCommand("quit", "quit", "quit", "Quit spot and restore the terminal", ("exit",)),
)


def _subsequence_score(query: str, candidate: str) -> int | None:
    """Fuzzy subsequence score; higher is better, ``None`` if no match."""
    if not query:
        return 0
    q = query.lower()
    c = candidate.lower()
    pos = 0
    score = 0
    last = -2
    for ch in q:
        found = c.find(ch, pos)
        if found < 0:
            return None
        if found == 0:
            score += 12
        elif found == last + 1:
            score += 8
        else:
            score += max(1, 4 - min(3, found - pos))
        if found == 0 or (c[found - 1] in " /-"):
            score += 4
        last = found
        pos = found + 1
    # Prefer shorter candidates and prefix matches.
    score -= max(0, len(c) - len(q)) // 2
    if c.startswith(q):
        score += 20
    return score


def split_query(query: str) -> tuple[str, str]:
    """Split a palette query into ``(command_part, argument_string)``."""
    text = query.strip()
    if not text:
        return "", ""
    parts = text.split(None, 1)
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], parts[1].strip()


def filter_commands(
    query: str, commands: tuple[PaletteCommand, ...] = COMMANDS
) -> list[PaletteCommand]:
    """Return commands matching a fuzzy palette query, best matches first."""
    text = query.strip()
    if not text:
        return list(commands)
    head, args = split_query(text)
    scored: list[tuple[int, int, PaletteCommand]] = []
    for idx, cmd in enumerate(commands):
        names = (cmd.title, *cmd.aliases)
        best: int | None = None
        # Match the whole query against the command title/aliases.  This is
        # what lets multi-word commands such as "play liked songs" and
        # "open queue" fuzzy-match without treating their tail as arguments.
        for name in names:
            s = _subsequence_score(text, name)
            if s is not None and (best is None or s > best):
                best = s
        if cmd.takes_args and args:
            # Parameterised commands also match on the command word so the
            # user can keep typing arguments (e.g. "vol 40" or "sleep 30m").
            for name in names:
                s = _subsequence_score(head, name)
                if s is not None and (best is None or s > best):
                    best = s
        if best is not None:
            scored.append((-best, idx, cmd))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [cmd for _, _, cmd in scored]


def resolve_command(
    query: str, commands: tuple[PaletteCommand, ...] = COMMANDS
) -> tuple[PaletteCommand | None, str]:
    """Resolve a typed palette query to ``(command, argument_string)``."""
    head, args = split_query(query)
    if not head:
        return None, ""
    matches = filter_commands(query, commands)
    if not matches:
        return None, args
    chosen = matches[0]
    # If the user typed a full known command title (including spaces), keep
    # its argument portion; otherwise use the remainder after the command word.
    lower = query.strip().lower()
    for name in (chosen.title, *chosen.aliases):
        prefix = name.lower()
        if lower == prefix:
            return chosen, ""
        if lower.startswith(prefix + " "):
            return chosen, query.strip()[len(prefix) :].strip()
    return chosen, args


_DURATION_TOKEN = re.compile(r"(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|second|seconds)", re.IGNORECASE)
_CLOCK_RE = re.compile(r"^(\d+):(\d{1,2})(?::(\d{1,2}))?$")


_MAX_DURATION_SECONDS = 30 * 24 * 3600


def parse_duration_seconds(spec: str) -> float | None:
    """Parse ``30m``, ``1h30m``, ``90s`` or ``1:30:00``; ``None`` if invalid."""
    text = spec.strip().lower()
    if not text:
        return None
    clock = _CLOCK_RE.match(text)
    if clock:
        first = int(clock.group(1))
        second = int(clock.group(2))
        third = clock.group(3)
        if third is not None:
            if second >= 60 or int(third) >= 60:
                return None
            return first * 3600 + second * 60 + int(third)
        if second >= 60:
            return None
        return first * 60 + second
    total = 0.0
    pos = 0
    matched = False
    for m in _DURATION_TOKEN.finditer(text):
        if m.start() != pos:
            # Allow spaces between tokens.
            gap = text[pos : m.start()]
            if gap.strip():
                return None
        amount = float(m.group(1))
        unit = m.group(2)
        if unit.startswith("h"):
            total += amount * 3600
        elif unit.startswith("m"):
            total += amount * 60
        else:
            total += amount
        pos = m.end()
        matched = True
    if not matched or text[pos:].strip():
        return None
    if not math.isfinite(total) or total <= 0 or total > _MAX_DURATION_SECONDS:
        return None
    return total


def parse_seek_seconds(spec: str) -> float | None:
    """Parse ``1:30``, ``0:45``, ``90s`` or plain seconds for ``seek``."""
    text = spec.strip().lower()
    if not text:
        return None
    clock = _CLOCK_RE.match(text)
    if clock:
        first = int(clock.group(1))
        second = int(clock.group(2))
        third = clock.group(3)
        if third is not None:
            if second >= 60 or int(third) >= 60:
                return None
            return float(first * 3600 + second * 60 + int(third))
        if second >= 60:
            return None
        return float(first * 60 + second)
    if text.endswith("s"):
        text = text[:-1].strip()
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None
