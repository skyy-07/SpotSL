"""Album cover art for the player bar.

The cover is downloaded from Spotify's public image CDN, centre-cropped to a
square, downsampled to a tiny pixel grid and drawn with half-block characters
(``▀``: foreground = top pixel, background = bottom pixel).  A rounded box border
is drawn around it by :class:`CoverArt`; the border carries a comet that runs
around the cover while the track is playing and a one-shot sweep whenever the
track changes.

Nothing here touches Spotify's private web API; the cover URL comes from the
now-playing DOM via :mod:`spot.selectors`.
"""
from __future__ import annotations

import io
import math
import threading
import time
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from functools import lru_cache

from rich.color import Color
from rich.style import Style
from rich.text import Text

from .cover_cache import read_cover_cache, write_cover_cache
from .outline_art import (
    cover_bytes_to_braille_grid,
    render_braille_grid_rows,
    render_outline_rows,
)
from .sixel import (
    clear_sixel_cells,
    cover_protocol,
    encode_sixel,
    frame_sixel,
    is_sixel_enabled,
    write_raw,
)

try:  # Textual is a hard dependency of spot, guarded so pure helpers stay importable.
    from textual.widgets import Static
except Exception:  # pragma: no cover - only when Textual is missing
    Static = object  # type: ignore[assignment,misc]

# Default geometry of the player-bar cover (terminal cells, not pixels).
# Half-block rendering gives 2 vertical pixels per cell, so 16×8 cells = 16×16
# pixels.  The Now Playing screen renders a much larger grid.
COVER_COLS = 16
COVER_ROWS = 8

# Spotify image URLs encode the rendition size in the first 16 hex characters
# of the image id.  Prefer the 640×640 version when a smaller one is supplied.
_HI_RES_PREFIX = "ab67616d0000b273"
_LO_RES_PREFIXES = (
    "ab67616d000011eb",  # 64×64 (older covers)
    "ab67616d00004851",  # 64×64
    "ab67616d00001e02",  # 300×300
)
_CDN_IMAGE_MARKER = "i.scdn.co/image/"

_FRAMES_PER_SECOND = 12.0
_TIMEOUT = 6.0
_MAX_IMAGE_BYTES = 2_500_000
_CACHE_LIMIT = 16
_CACHE_MAX_BYTES = 12 * 1024 * 1024
_BYTES_CACHE: OrderedDict[str, bytes] = OrderedDict()
_BYTES_CACHE_TOTAL = 0
_BYTES_CACHE_LOCK = threading.Lock()

# Palette for the outline (kept in sync with spot/app.py).
_BORDER_DIM = (34, 48, 60)
_GREEN = (29, 185, 84)
_GLOW = (226, 255, 238)
_SIXEL_BG = "#10161d"


@dataclass(frozen=True)
class CoverPayload:
    """Decoded cover image: half-block pixel grid plus optional Sixel payload."""

    pixels: list[list[tuple[int, int, int]]]
    sixel: str | None = None


class CoverArtError(Exception):
    """Raised when cover art cannot be downloaded or decoded."""


# -- colour helpers --------------------------------------------------------------
def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return low if value < low else high if value > high else value


def blend_rgb(
    first: tuple[int, int, int], second: tuple[int, int, int], amount: float
) -> tuple[int, int, int]:
    """Linearly blend two RGB colours (``amount`` 0 → first, 1 → second)."""
    t = clamp(amount)
    return (
        int(round(first[0] + (second[0] - first[0]) * t)),
        int(round(first[1] + (second[1] - first[1]) * t)),
        int(round(first[2] + (second[2] - first[2]) * t)),
    )


def rgb_hex(rgb: tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def hex_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def mix_hex(first: str, second: str, amount: float) -> str:
    """Blend two ``#rrggbb`` colours and return a ``#rrggbb`` string."""
    return rgb_hex(blend_rgb(hex_rgb(first), hex_rgb(second), amount))


# -- download / decode -----------------------------------------------------------
def hi_res_cover_url(url: str) -> str:
    """Best-effort swap of a small Spotify CDN rendition for the 640px one."""
    marker_at = url.find(_CDN_IMAGE_MARKER)
    if marker_at < 0:
        return url
    start = marker_at + len(_CDN_IMAGE_MARKER)
    if url[start : start + 16] in _LO_RES_PREFIXES:
        return url[:start] + _HI_RES_PREFIX + url[start + 16 :]
    return url


def _remember_memory(url: str, data: bytes) -> None:
    global _BYTES_CACHE_TOTAL
    with _BYTES_CACHE_LOCK:
        old = _BYTES_CACHE.pop(url, None)
        if old is not None:
            _BYTES_CACHE_TOTAL -= len(old)
        _BYTES_CACHE[url] = data
        _BYTES_CACHE_TOTAL += len(data)
        while _BYTES_CACHE and (
            len(_BYTES_CACHE) > _CACHE_LIMIT or _BYTES_CACHE_TOTAL > _CACHE_MAX_BYTES
        ):
            _, evicted = _BYTES_CACHE.popitem(last=False)
            _BYTES_CACHE_TOTAL -= len(evicted)


def fetch_cover_bytes(url: str, timeout: float = _TIMEOUT) -> bytes:
    """Download (or return cached) image bytes for a cover URL."""
    if not url:
        raise CoverArtError("empty cover URL")
    if not (url.startswith("https://") or url.startswith("http://")):
        raise CoverArtError(f"unsupported cover URL: {url[:40]}")
    with _BYTES_CACHE_LOCK:
        cached = _BYTES_CACHE.get(url)
        if cached is not None:
            _BYTES_CACHE.move_to_end(url)
            return cached
    disk_cached = read_cover_cache(url)
    if disk_cached is not None:
        _remember_memory(url, disk_cached)
        return disk_cached
    candidates = [url]
    upgraded = hi_res_cover_url(url)
    if upgraded != url:
        candidates.insert(0, upgraded)
    last_error: Exception | None = None
    for candidate in candidates:
        request = urllib.request.Request(
            candidate, headers={"User-Agent": "spot-terminal/0.1"}
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = response.read(_MAX_IMAGE_BYTES + 1)
        except Exception as exc:  # urllib raises many exception types
            last_error = exc
            continue
        if len(data) > _MAX_IMAGE_BYTES:
            last_error = CoverArtError("cover image is too large")
            continue
        if not data:
            last_error = CoverArtError("empty cover image")
            continue
        _remember_memory(url, data)
        write_cover_cache(url, data)
        return data
    raise CoverArtError(f"download failed: {last_error}") from last_error


def decode_cover(data: bytes, cols: int, rows: int) -> list[list[tuple[int, int, int]]]:
    """Centre-crop + downsample image bytes to ``cols`` × ``rows*2`` RGB pixels."""
    if cols <= 0 or rows <= 0:
        raise CoverArtError("cover size must be positive")
    try:
        from PIL import Image
    except Exception as exc:  # pragma: no cover - Pillow is a dependency
        raise CoverArtError("Pillow is not installed") from exc
    try:
        with Image.open(io.BytesIO(data)) as opened:
            image = opened.convert("RGB")
    except Exception as exc:
        raise CoverArtError(f"could not decode cover image: {exc}") from exc
    width, height = image.size
    if width <= 0 or height <= 0:
        image.close()
        raise CoverArtError("cover image has no pixels")
    side = min(width, height)
    left = (width - side) // 2
    top = (height - side) // 2
    try:
        resample = Image.Resampling.LANCZOS
    except AttributeError:  # pragma: no cover - very old Pillow
        resample = Image.LANCZOS
    cropped = image.crop((left, top, left + side, top + side))
    image.close()
    resized = cropped.resize((cols, rows * 2), resample)
    cropped.close()
    raw = resized.tobytes()
    resized.close()
    stride = cols * 3
    grid: list[list[tuple[int, int, int]]] = []
    for y in range(rows * 2):
        row: list[tuple[int, int, int]] = []
        offset = y * stride
        for x in range(cols):
            pos = offset + x * 3
            row.append((raw[pos], raw[pos + 1], raw[pos + 2]))
        grid.append(row)
    return grid


def load_cover_pixels(url: str, cols: int = COVER_COLS, rows: int = COVER_ROWS) -> list[list[tuple[int, int, int]]]:
    """Blocking helper run in a worker thread: fetch + decode a cover URL."""
    return decode_cover(fetch_cover_bytes(url), cols, rows)


def load_cover_payload(
    url: str,
    cols: int = COVER_COLS,
    rows: int = COVER_ROWS,
    *,
    with_sixel: bool | None = None,
) -> CoverPayload:
    """Blocking helper: fetch cover bytes, decode pixels, and optionally encode Sixel."""
    raw = fetch_cover_bytes(url)
    pixels = decode_cover(raw, cols, rows)
    use_sixel = is_sixel_enabled() if with_sixel is None else with_sixel
    sixel: str | None = None
    if use_sixel:
        try:
            sixel = encode_sixel(raw, cols, rows)
        except Exception:
            sixel = None
    return CoverPayload(pixels=pixels, sixel=sixel)


# -- placeholder artwork ---------------------------------------------------------
_NOTE_MASK = (
    "......##....",
    "......###...",
    "......####..",
    "......#.##..",
    "......#..#..",
    "......#.....",
    "..#####.....",
    ".######.....",
    "..####......",
    "............",
)


@lru_cache(maxsize=48)
def placeholder_pixels(
    cols: int = COVER_COLS, rows: int = COVER_ROWS, *, dim: bool = False
) -> tuple[tuple[tuple[int, int, int], ...], ...]:
    """A gradient tile with a scaled music note, used while nothing is playing."""
    top_bg = (17, 38, 32)
    bottom_bg = (10, 19, 27)
    height = rows * 2
    mask_h = len(_NOTE_MASK)
    mask_w = max(len(line) for line in _NOTE_MASK)
    scale = max(1, int(min(cols * 0.68 / mask_w, height * 0.72 / mask_h)))
    note_w = mask_w * scale
    note_h = mask_h * scale
    offset_x = max(0, (cols - note_w) // 2)
    offset_y = max(0, (height - note_h) // 2)
    grid: list[list[tuple[int, int, int]]] = []
    for y in range(height):
        row: list[tuple[int, int, int]] = []
        for x in range(cols):
            bg = blend_rgb(top_bg, bottom_bg, y / max(1, height - 1))
            glyph = False
            mx = (x - offset_x) // scale if x >= offset_x else -1
            my = (y - offset_y) // scale if y >= offset_y else -1
            if 0 <= my < mask_h and 0 <= mx < len(_NOTE_MASK[my]):
                glyph = _NOTE_MASK[my][mx] == "#"
            if glyph:
                glow = 0.55 + 0.45 * (1.0 - (y - offset_y) / max(1, note_h))
                if dim:
                    glow *= 0.45
                row.append(blend_rgb((18, 96, 54), (52, 246, 124), glow))
            else:
                row.append(bg)
        grid.append(tuple(row))
    return tuple(grid)


# -- animated outline ------------------------------------------------------------
@lru_cache(maxsize=64)
def perimeter_positions(cols: int, rows: int) -> tuple[tuple[int, int], ...]:
    """Clockwise tuple of border cell coordinates for a ``cols``×``rows`` interior."""
    width = cols + 2
    height = rows + 2
    cells: list[tuple[int, int]] = []
    cells.extend((x, 0) for x in range(width))
    cells.extend((width - 1, y) for y in range(1, height))
    cells.extend((x, height - 1) for x in range(width - 2, -1, -1))
    cells.extend((0, y) for y in range(height - 2, 0, -1))
    return tuple(cells)


@lru_cache(maxsize=64)
def _perimeter_index(cols: int, rows: int) -> dict[tuple[int, int], int]:
    return {pos: idx for idx, pos in enumerate(perimeter_positions(cols, rows))}


def _border_glyph(x: int, y: int, width: int, height: int) -> str:
    if x == 0 and y == 0:
        return "╭"
    if x == width - 1 and y == 0:
        return "╮"
    if x == width - 1 and y == height - 1:
        return "╯"
    if x == 0 and y == height - 1:
        return "╰"
    if y == 0 or y == height - 1:
        return "─"
    return "│"


class OutlineAnimator:
    """Pure animation state for the travelling glow around the cover."""

    def __init__(self, perimeter: int, *, tail_ratio: float = 0.17) -> None:
        self.perimeter = max(1, perimeter)
        self.phase = 0.0
        self.time = 0.0
        self.kick = 0.7
        self._tail = max(2.0, self.perimeter * tail_ratio)

    def kick_off(self, strength: float = 1.0) -> None:
        """Start a bright one-shot sweep (track change, resume, startup)."""
        self.kick = max(self.kick, clamp(strength))
        self.phase = 0.0

    def update(self, dt: float, *, playing: bool, active: bool) -> None:
        dt = clamp(dt, 0.0, 0.25)
        self.time += dt
        base_speed = self.perimeter / (5.0 if playing else 14.0)
        boost = self.perimeter * 1.9 * self.kick * (1.0 if playing else 0.45)
        self.phase = (self.phase + (base_speed + boost) * dt) % self.perimeter
        self.kick *= math.exp(-dt * 2.7)
        if self.kick < 0.002:
            self.kick = 0.0

    def intensities(self, *, playing: bool, active: bool = True) -> list[float]:
        if playing:
            breathe = 0.17 + 0.07 * math.sin(self.time * 2.4)
            peak = 1.0
        else:
            breathe = 0.09 + 0.03 * math.sin(self.time * 1.0)
            peak = 0.42
        if not active:
            breathe *= 0.7
            peak *= 0.7
        flash = self.kick * (0.55 + 0.45 * peak)
        tail = self._tail
        cutoff = tail * 4.2
        values: list[float] = []
        for index in range(self.perimeter):
            distance = (self.phase - index) % self.perimeter
            comet = math.exp(-distance / tail) * peak if distance < cutoff else 0.0
            values.append(clamp(max(breathe, comet, flash)))
        return values


def border_rgb(intensity: float) -> tuple[int, int, int]:
    """Map an outline intensity to the green/white glow palette."""
    t = clamp(intensity)
    if t < 0.55:
        return blend_rgb(_BORDER_DIM, _GREEN, t / 0.55)
    return blend_rgb(_GREEN, _GLOW, (t - 0.55) / 0.45)


@lru_cache(maxsize=1024)
def _fg_style(rgb: tuple[int, int, int]) -> Style:
    return Style(color=Color.from_rgb(*rgb))


@lru_cache(maxsize=4096)
def _half_style(
    top: tuple[int, int, int], bottom: tuple[int, int, int]
) -> Style:
    return Style(color=Color.from_rgb(*top), bgcolor=Color.from_rgb(*bottom))


def render_cover_text(
    pixels: list[list[tuple[int, int, int]]] | None,
    animator: OutlineAnimator,
    *,
    cols: int = COVER_COLS,
    rows: int = COVER_ROWS,
    playing: bool = False,
    has_track: bool = False,
    blank_interior: bool = False,
) -> Text:
    """Build the Rich Text (border + half-block picture or Sixel placeholder)."""
    width = cols + 2
    height = rows + 2
    if not blank_interior:
        if pixels is None or len(pixels) != rows * 2 or any(len(r) != cols for r in pixels):
            pixels = placeholder_pixels(cols, rows, dim=not has_track)
    positions = perimeter_positions(cols, rows)
    intensities = animator.intensities(playing=playing, active=has_track)
    pos_index = _perimeter_index(cols, rows)

    border_styles = [_fg_style(border_rgb(value)) for value in intensities]
    blank_style = _fg_style((16, 22, 29))
    blank_row = " " * cols if blank_interior else ""
    text = Text(no_wrap=True, overflow="crop")
    for y in range(height):
        if y:
            text.append("\n")
        if blank_interior and 0 < y < height - 1:
            text.append(_border_glyph(0, y, width, height), style=border_styles[pos_index[(0, y)]])
            text.append(blank_row, style=blank_style)
            text.append(
                _border_glyph(width - 1, y, width, height),
                style=border_styles[pos_index[(width - 1, y)]],
            )
            continue
        for x in range(width):
            if x == 0 or y == 0 or x == width - 1 or y == height - 1:
                text.append(
                    _border_glyph(x, y, width, height),
                    style=border_styles[pos_index[(x, y)]],
                )
                continue
            top_pixel = pixels[(y - 1) * 2][x - 1]
            bottom_pixel = pixels[(y - 1) * 2 + 1][x - 1]
            text.append(
                "▀",
                style=_half_style(
                    (int(top_pixel[0]), int(top_pixel[1]), int(top_pixel[2])),
                    (int(bottom_pixel[0]), int(bottom_pixel[1]), int(bottom_pixel[2])),
                ),
            )
    return text


def load_cover_braille(
    url: str, cols: int = COVER_COLS, rows: int = COVER_ROWS
) -> tuple[tuple[tuple[str, tuple[int, int, int]], ...], ...]:
    """Blocking helper: fetch cover image and convert it to coloured Braille art."""
    return cover_bytes_to_braille_grid(fetch_cover_bytes(url), cols, rows)


def render_outline_cover_text(
    title: str,
    artist: str,
    animator: OutlineAnimator,
    *,
    cols: int = COVER_COLS,
    rows: int = COVER_ROWS,
    playing: bool = False,
    has_track: bool = False,
    braille_grid: tuple[tuple[tuple[str, tuple[int, int, int]], ...], ...] | None = None,
) -> Text:
    """Build the Rich Text (animated border + cover Braille art or procedural motif)."""
    width = cols + 2
    height = rows + 2
    positions = perimeter_positions(cols, rows)
    intensities = animator.intensities(playing=playing, active=has_track)
    pos_index = _perimeter_index(cols, rows)
    border_styles = [_fg_style(border_rgb(value)) for value in intensities]
    if (
        braille_grid is not None
        and len(braille_grid) == rows
        and all(len(row) == cols for row in braille_grid)
    ):
        inner_rows = render_braille_grid_rows(braille_grid, playing=playing)
    else:
        inner_rows = render_outline_rows(
            title,
            artist,
            cols,
            rows,
            time=animator.time,
            playing=playing,
            has_track=has_track,
        )
    text = Text(no_wrap=True, overflow="crop")
    for y in range(height):
        if y:
            text.append("\n")
        if y == 0 or y == height - 1:
            for x in range(width):
                text.append(
                    _border_glyph(x, y, width, height),
                    style=border_styles[pos_index[(x, y)]],
                )
            continue
        text.append(
            _border_glyph(0, y, width, height),
            style=border_styles[pos_index[(0, y)]],
        )
        text.append_text(inner_rows[y - 1])
        text.append(
            _border_glyph(width - 1, y, width, height),
            style=border_styles[pos_index[(width - 1, y)]],
        )
    return text


class CoverArt(Static):
    """Cover art with an animated outlined frame (``cols`` × ``rows`` cells)."""

    DEFAULT_CSS = """
    CoverArt {
        background: transparent;
    }
    """

    def __init__(
        self,
        cols: int = COVER_COLS,
        rows: int = COVER_ROWS,
        *,
        animations: bool = True,
        **kwargs: object,
    ) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.cols = cols
        self.rows = rows
        self.animations = bool(animations)
        self._pixels: list[list[tuple[int, int, int]]] | None = None
        self._braille_grid: tuple[tuple[tuple[str, tuple[int, int, int]], ...], ...] | None = None
        self._braille_rows_cache: tuple[bool, list[Text]] | None = None
        self._sixel: str | None = None
        self._track_title = ""
        self._track_artist = ""
        self._last_overlay_region: tuple[int, int, int, int] | None = None
        self._has_track = False
        self._playing = False
        self._animator = OutlineAnimator(len(perimeter_positions(cols, rows)))
        self._last_tick = time.monotonic()
        self._timer: object | None = None

    @property
    def pixels(self) -> list[list[tuple[int, int, int]]] | None:
        return self._pixels

    @property
    def sixel(self) -> str | None:
        return self._sixel

    @property
    def braille_grid(
        self,
    ) -> tuple[tuple[tuple[str, tuple[int, int, int]], ...], ...] | None:
        return self._braille_grid

    def set_braille_grid(
        self,
        grid: tuple[tuple[tuple[str, tuple[int, int, int]], ...], ...] | None,
    ) -> None:
        """Display a precomputed coloured Braille cover grid inside the frame."""
        self._braille_grid = grid
        self._braille_rows_cache = None
        if self._use_outline_mode():
            self._refresh()

    def _use_outline_mode(self) -> bool:
        """Use local Braille outline art when in default outline mode and no pixels were set."""
        return cover_protocol() == "outline" and self._pixels is None

    def set_track(self, title: str, artist: str) -> None:
        """Update track metadata used to generate deterministic local outline art."""
        if title == self._track_title and artist == self._track_artist:
            return
        self._track_title = title
        self._track_artist = artist
        if self._use_outline_mode() and self.is_mounted:
            self._refresh()

    def _sixel_active(self) -> bool:
        return bool(self._sixel and is_sixel_enabled())

    def set_geometry(self, cols: int, rows: int) -> None:
        """Resize the artwork grid (keeps the current image until reloaded)."""
        if cols == self.cols and rows == self.rows:
            return
        self.clear_overlay()
        self.cols = cols
        self.rows = rows
        self._braille_rows_cache = None
        old = self._animator
        self._animator = OutlineAnimator(len(perimeter_positions(cols, rows)))
        self._animator.kick = old.kick
        self._animator.time = old.time
        if self.is_mounted:
            self.styles.width = cols + 2
            self.styles.height = rows + 2
        self._refresh()

    def _apply_geometry_styles(self) -> None:
        self.styles.width = self.cols + 2
        self.styles.height = self.rows + 2

    def on_mount(self) -> None:
        self._apply_geometry_styles()
        self._last_tick = time.monotonic()
        if not self.animations:
            self._animator.kick = 0.0
        self._refresh()
        if self.animations:
            self._timer = self.set_interval(1.0 / _FRAMES_PER_SECOND, self._tick)
        if self._sixel_active():
            self.schedule_overlay_redraw()

    def set_animations(self, enabled: bool) -> None:
        """Enable/disable the orbiting outline and its redraw timer."""
        self.animations = bool(enabled)
        if not self.animations:
            timer = self._timer
            self._timer = None
            if timer is not None:
                try:
                    timer.stop()  # type: ignore[union-attr]
                except Exception:
                    pass
            self._animator.kick = 0.0
            self._animator.time = 0.0
            self._animator.phase = 0.0
            if self.is_mounted:
                self._refresh()
        elif self.is_mounted and self._timer is None:
            self._last_tick = time.monotonic()
            self._timer = self.set_interval(1.0 / _FRAMES_PER_SECOND, self._tick)

    def on_unmount(self) -> None:
        self.clear_overlay()
        self._sixel = None
        self._braille_rows_cache = None

    def set_playing(self, playing: bool, has_track: bool) -> None:
        changed = (playing != self._playing) or (has_track != self._has_track)
        self._playing = playing
        self._has_track = has_track
        if changed and (self._sixel_active() or not self.animations):
            self._refresh()

    def set_pixels(
        self,
        pixels: list[list[tuple[int, int, int]]] | None,
        *,
        sixel: str | None = None,
    ) -> None:
        had_sixel = self._sixel_active()
        self._pixels = pixels
        self._sixel = sixel if pixels is not None else None
        self._refresh()
        if self._sixel_active():
            self.schedule_overlay_redraw()
        elif had_sixel:
            self.clear_overlay()

    def set_sixel(self, sixel: str | None) -> None:
        """Update only the Sixel payload without changing decoded fallback pixels."""
        had_sixel = self._sixel_active()
        self._sixel = sixel
        self._refresh()
        if self._sixel_active():
            self.schedule_overlay_redraw()
        elif had_sixel:
            self.clear_overlay()

    def kick(self, strength: float = 1.0) -> None:
        if not self.animations:
            return
        self._animator.kick_off(strength)
        if not self._sixel_active():
            self._refresh()

    def _overlay_visible(self) -> bool:
        if not (self._sixel_active() and self.is_mounted and self.display):
            return False
        try:
            return self.screen is self.app.screen
        except Exception:
            return False

    def schedule_overlay_redraw(self) -> None:
        """Queue a Sixel overlay draw after Textual finishes painting this frame."""
        if not self.is_mounted:
            return
        try:
            self.call_after_refresh(self.redraw_overlay)
        except Exception:
            pass

    def redraw_overlay(self) -> None:
        """Write the Sixel image directly into the interior of this widget's frame."""
        if not self._overlay_visible() or not self._sixel:
            return
        try:
            region = self.content_region
        except Exception:
            return
        if region.width < 3 or region.height < 3:
            return
        # Interior sits 1 cell inside the rounded border on all sides.
        col = region.x + 2  # 1-based terminal column
        row = region.y + 2  # 1-based terminal row
        cols = region.width - 2
        rows = region.height - 2
        if write_raw(self.app, frame_sixel(self._sixel, col, row)):
            self._last_overlay_region = (col, row, cols, rows)

    def clear_overlay(self) -> None:
        """Clear any previously drawn Sixel pixels."""
        region = self._last_overlay_region
        self._last_overlay_region = None
        if region is None:
            return
        col, row, cols, rows = region
        try:
            write_raw(self.app, clear_sixel_cells(col, row, cols, rows, _SIXEL_BG))
        except Exception:
            pass

    def _tick(self) -> None:
        if not self.animations:
            return
        now = time.monotonic()
        dt = now - self._last_tick
        self._last_tick = now
        self._animator.update(dt, playing=self._playing, active=self._has_track)
        if not self.display:
            return
        if not self._sixel_active():
            self._refresh()

    def _refresh(self) -> None:
        if self._use_outline_mode():
            if (
                self._braille_grid is not None
                and len(self._braille_grid) == self.rows
                and all(len(r) == self.cols for r in self._braille_grid)
            ):
                if (
                    self._braille_rows_cache is not None
                    and self._braille_rows_cache[0] == self._playing
                ):
                    inner_rows = self._braille_rows_cache[1]
                else:
                    inner_rows = render_braille_grid_rows(
                        self._braille_grid, playing=self._playing
                    )
                    self._braille_rows_cache = (self._playing, inner_rows)
                width = self.cols + 2
                height = self.rows + 2
                intensities = self._animator.intensities(
                    playing=self._playing, active=self._has_track
                )
                pos_index = _perimeter_index(self.cols, self.rows)
                border_styles = [_fg_style(border_rgb(v)) for v in intensities]
                text = Text(no_wrap=True, overflow="crop")
                for y in range(height):
                    if y:
                        text.append("\n")
                    if y == 0 or y == height - 1:
                        for x in range(width):
                            text.append(
                                _border_glyph(x, y, width, height),
                                style=border_styles[pos_index[(x, y)]],
                            )
                        continue
                    text.append(
                        _border_glyph(0, y, width, height),
                        style=border_styles[pos_index[(0, y)]],
                    )
                    text.append_text(inner_rows[y - 1])
                    text.append(
                        _border_glyph(width - 1, y, width, height),
                        style=border_styles[pos_index[(width - 1, y)]],
                    )
                self.update(text)
                return
            self.update(
                render_outline_cover_text(
                    self._track_title,
                    self._track_artist,
                    self._animator,
                    cols=self.cols,
                    rows=self.rows,
                    playing=self._playing,
                    has_track=self._has_track,
                    braille_grid=self._braille_grid,
                )
            )
            return
        self.update(
            render_cover_text(
                self._pixels,
                self._animator,
                cols=self.cols,
                rows=self.rows,
                playing=self._playing,
                has_track=self._has_track,
                blank_interior=self._sixel_active(),
            )
        )

    def render(self) -> Text:
        if self._sixel_active() and self.is_mounted:
            self.schedule_overlay_redraw()
        return super().render()
