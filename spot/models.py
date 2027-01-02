"""Small data models shared by the service, parser and UI."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Track:
    title: str
    artist: str = ""
    href: str = ""
    kind: str = "song"

    @property
    def kind_label(self) -> str:
        return {
            "song": "Song",
            "episode": "Episode",
            "artist": "Artist",
            "playlist": "Playlist",
            "album": "Album",
            "show": "Show",
        }.get(self.kind, self.kind.title() or "Item")

    @property
    def playable(self) -> bool:
        return self.kind in ("song", "episode")


@dataclass(frozen=True)
class LibraryItem:
    title: str
    meta: str = ""
    kind: str = ""
    subtitle: str = ""
    count: str = ""


@dataclass
class PlayerState:
    connected: bool = False
    logged_in: bool = False
    url: str = ""
    doc_title: str = ""
    page_kind: str = "other"
    title: str = ""
    artist: str = ""
    track_href: str = ""
    cover: str = ""
    playing: bool = False
    play_pause_available: bool = False
    position_ms: int = 0
    duration_ms: int = 0
    position_text: str = "0:00"
    duration_text: str = "0:00"
    seekable: bool = False
    volume: float | None = None
    volume_available: bool = False
    muted: bool = False
    like_available: bool = False
    liked: bool = False
    shuffle_mode: str = "off"
    shuffle_label: str = ""
    shuffle_available: bool = False
    repeat_mode: str = "off"
    repeat_label: str = ""
    repeat_available: bool = False
    queue_open: bool = False
    ad_playing: bool = False
    error: str = ""
    playback_error: str = ""

    @property
    def shuffle_on(self) -> bool:
        return self.shuffle_mode != "off"

    @property
    def has_track(self) -> bool:
        return bool(self.title)


@dataclass
class ViewState:
    title: str
    subtitle: str = ""
    rows: list[Track] = field(default_factory=list)
    source: str = ""  # "search" | "playlist" | "start"
    href: str = ""


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    message: str


@dataclass
class QueueState:
    open: bool = False
    rows: list[Track] = field(default_factory=list)
