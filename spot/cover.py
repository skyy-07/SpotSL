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
import time
import urllib.request
from collections import OrderedDict

from rich.text import Text

try:  # Textual is a hard dependency of spot, guarded so pure helpers stay importable.
    from textual.widgets import Static
except Exception:  # pragma: no cover - only when Textual is missing
    Static = object  # type: ignore[assignment,misc]

# Geometry of the cover inside the player bar (cells, not pixels).
COVER_COLS = 12
COVER_ROWS = 5

_FRAMES_PER_SECOND = 12.0
_TIMEOUT = 6.0
_MAX_IMAGE_BYTES = 2_500_000
_CACHE_LIMIT = 24
_BYTES_CACHE: OrderedDict[str, bytes] = OrderedDict()

# Palette for the outline (kept in sync with spot/app.py).
_BORDER_DIM = (34, 48, 60)
_GREEN = (29, 185, 84)
_GLOW = (226, 255, 238)
_SPILL = (150, 255, 196)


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
def fetch_cover_bytes(url: str, timeout: float = _TIMEOUT) -> bytes:
    """Download (or return cached) image bytes for a cover URL."""
    if not url:
        raise CoverArtError("empty cover URL")
    if not (url.startswith("https://") or url.startswith("http://")):
        raise CoverArtError(f"unsupported cover URL: {url[:40]}")
    cached = _BYTES_CACHE.get(url)
    if cached is not None:
        _BYTES_CACHE.move_to_end(url)
        return cached
    request = urllib.request.Request(url, headers={"User-Agent": "spot-terminal/0.1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(_MAX_IMAGE_BYTES + 1)
    except Exception as exc:  # urllib raises many exception types
        raise CoverArtError(f"download failed: {exc}") from exc
    if len(data) > _MAX_IMAGE_BYTES:
        raise CoverArtError("cover image is too large")
    if not data:
        raise CoverArtError("empty cover image")
    _BYTES_CACHE[url] = data
    while len(_BYTES_CACHE) > _CACHE_LIMIT:
        _BYTES_CACHE.popitem(last=False)
    return data


def decode_cover(data: bytes, cols: int, rows: int) -> list[list[tuple[int, int, int]]]:
    """Centre-crop + downsample image bytes to ``cols`` × ``rows*2`` RGB pixels."""
    if cols <= 0 or rows <= 0:
        raise CoverArtError("cover size must be positive")
    try:
        from PIL import Image
    except Exception as exc:  # pragma: no cover - Pillow is a dependency
        raise CoverArtError("Pillow is not installed") from exc
    try:
        image = Image.open(io.BytesIO(data))
        image = image.convert("RGB")
    except Exception as exc:
        raise CoverArtError(f"could not decode cover image: {exc}") from exc
    width, height = image.size
    if width <= 0 or height <= 0:
        raise CoverArtError("cover image has no pixels")
    side = min(width, height)
    left = (width - side) // 2
    top = (height - side) // 2
    try:
        resample = Image.Resampling.LANCZOS
    except AttributeError:  # pragma: no cover - very old Pillow
        resample = Image.LANCZOS
    image = image.crop((left, top, left + side, top + side)).resize(
        (cols, rows * 2), resample
    )
    raw = image.tobytes()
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


def placeholder_pixels(
    cols: int = COVER_COLS, rows: int = COVER_ROWS, *, dim: bool = False
) -> list[list[tuple[int, int, int]]]:
    """A small gradient tile with a music note, used while nothing is playing."""
    top_bg = (17, 38, 32)
    bottom_bg = (10, 19, 27)
    grid: list[list[tuple[int, int, int]]] = []
    height = rows * 2
    for y in range(height):
        row: list[tuple[int, int, int]] = []
        for x in range(cols):
            bg = blend_rgb(top_bg, bottom_bg, y / max(1, height - 1))
            glyph = (
                y < len(_NOTE_MASK)
                and x < len(_NOTE_MASK[y])
                and _NOTE_MASK[y][x] == "#"
            )
            if glyph:
                glow = 0.55 + 0.45 * (1.0 - y / max(1, height - 1))
                if dim:
                    glow *= 0.45
                row.append(blend_rgb((18, 96, 54), (52, 246, 124), glow))
            else:
                row.append(bg)
        grid.append(row)
    return grid


# -- animated outline ------------------------------------------------------------
def perimeter_positions(cols: int, rows: int) -> list[tuple[int, int]]:
    """Clockwise list of border cell coordinates for a ``cols``×``rows`` interior."""
    width = cols + 2
    height = rows + 2
    cells: list[tuple[int, int]] = []
    cells.extend((x, 0) for x in range(width))
    cells.extend((width - 1, y) for y in range(1, height))
    cells.extend((x, height - 1) for x in range(width - 2, -1, -1))
    cells.extend((0, y) for y in range(height - 2, 0, -1))
    return cells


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
        base_speed = 7.5 if playing else 1.7
        boost = 78.0 * self.kick * (1.0 if playing else 0.45)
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


def render_cover_text(
    pixels: list[list[tuple[int, int, int]]] | None,
    animator: OutlineAnimator,
    *,
    cols: int = COVER_COLS,
    rows: int = COVER_ROWS,
    playing: bool = False,
    has_track: bool = False,
) -> Text:
    """Build the Rich Text (border + half-block picture) for the cover widget."""
    from rich.color import Color
    from rich.style import Style

    width = cols + 2
    height = rows + 2
    if pixels is None or len(pixels) != rows * 2 or any(len(r) != cols for r in pixels):
        pixels = placeholder_pixels(cols, rows, dim=not has_track)
    positions = perimeter_positions(cols, rows)
    intensities = animator.intensities(playing=playing, active=has_track)
    pos_index = {pos: idx for idx, pos in enumerate(positions)}

    def glow_at(x: int, y: int) -> float:
        idx = pos_index.get((x, y))
        return intensities[idx] if idx is not None else 0.0

    border_styles = [
        Style(color=Color.from_rgb(*border_rgb(value))) for value in intensities
    ]
    text = Text(no_wrap=True, overflow="crop")
    for y in range(height):
        if y:
            text.append("\n")
        for x in range(width):
            if x == 0 or y == 0 or x == width - 1 or y == height - 1:
                text.append(
                    _border_glyph(x, y, width, height),
                    style=border_styles[pos_index[(x, y)]],
                )
                continue
            top_pixel = pixels[(y - 1) * 2][x - 1]
            bottom_pixel = pixels[(y - 1) * 2 + 1][x - 1]
            glow = max(
                glow_at(x, 0),
                glow_at(x, height - 1),
                glow_at(0, y),
                glow_at(width - 1, y),
            )
            if glow > 0.06 and has_track:
                spill = min(0.5, glow * 0.5)
                top_pixel = blend_rgb(top_pixel, _SPILL, spill)
                bottom_pixel = blend_rgb(bottom_pixel, _SPILL, spill)
            text.append(
                "▀",
                style=Style(
                    color=Color.from_rgb(*top_pixel),
                    bgcolor=Color.from_rgb(*bottom_pixel),
                ),
            )
    return text


class CoverArt(Static):
    """Player-bar cover art with an animated outlined frame."""

    DEFAULT_CSS = """
    CoverArt {
        width: 14;
        height: 7;
    }
    """

    def __init__(self, cols: int = COVER_COLS, rows: int = COVER_ROWS, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.cols = cols
        self.rows = rows
        self._pixels: list[list[tuple[int, int, int]]] | None = None
        self._has_track = False
        self._playing = False
        self._animator = OutlineAnimator(len(perimeter_positions(cols, rows)))
        self._last_tick = time.monotonic()
        self._timer: object | None = None

    @property
    def pixels(self) -> list[list[tuple[int, int, int]]] | None:
        return self._pixels

    def on_mount(self) -> None:
        self._last_tick = time.monotonic()
        self._refresh()
        self._timer = self.set_interval(1.0 / _FRAMES_PER_SECOND, self._tick)

    def set_playing(self, playing: bool, has_track: bool) -> None:
        self._playing = playing
        self._has_track = has_track

    def set_pixels(self, pixels: list[list[tuple[int, int, int]]] | None) -> None:
        self._pixels = pixels
        self._refresh()

    def kick(self, strength: float = 1.0) -> None:
        self._animator.kick_off(strength)
        self._refresh()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = now - self._last_tick
        self._last_tick = now
        self._animator.update(dt, playing=self._playing, active=self._has_track)
        if self.display:
            self._refresh()

    def _refresh(self) -> None:
        self.update(
            render_cover_text(
                self._pixels,
                self._animator,
                cols=self.cols,
                rows=self.rows,
                playing=self._playing,
                has_track=self._has_track,
            )
        )
