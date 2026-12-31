"""Pure-Python local cover-art outline generator using Unicode Braille.

Generates crisp, deterministic line-art emblems for any ``(title, artist)``
pair — zero external packages, zero network downloads, and zero terminal
image-protocol flicker.

Each terminal cell encodes a ``2 × 4`` dot matrix using Unicode Braille
(``U+2800..U+28FF``), giving:
    - ``32 × 32`` dots in the ``16 × 8`` player-bar cover
    - ``96 × 96`` dots in the ``48 × 24`` Now Playing modal
"""
from __future__ import annotations

import hashlib
import math
import random
from functools import lru_cache

from rich.color import Color
from rich.style import Style
from rich.text import Text

# Braille dot bit positions indexed by (dx, dy) where dx in (0, 1), dy in (0..3).
_BRAILLE_BITS = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)

_BG = (11, 17, 24)

# Spotify-compatible accent palettes: (primary, secondary, muted_ring)
_PALETTES: tuple[tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]], ...] = (
    ((30, 215, 96), (130, 255, 178), (38, 92, 62)),   # Spotify green
    ((46, 213, 180), (168, 255, 236), (34, 88, 82)),  # Teal mint
    ((88, 196, 255), (192, 234, 255), (38, 72, 102)), # Ice cyan
    ((180, 138, 255), (232, 212, 255), (68, 52, 98)), # Soft violet
    ((255, 168, 82), (255, 224, 178), (98, 66, 36)),  # Warm amber
    ((255, 118, 152), (255, 200, 216), (96, 46, 62)), # Rose coral
)

MOTIFS = ("vinyl", "radial_wave", "orbit", "prism", "horizon")


def _clamp01(value: float) -> float:
    return 0.0 if value < 0.0 else 1.0 if value > 1.0 else value


def _mix(
    first: tuple[int, int, int],
    second: tuple[int, int, int],
    amount: float,
) -> tuple[int, int, int]:
    t = _clamp01(amount)
    return (
        int(round(first[0] + (second[0] - first[0]) * t)),
        int(round(first[1] + (second[1] - first[1]) * t)),
        int(round(first[2] + (second[2] - first[2]) * t)),
    )


@lru_cache(maxsize=1024)
def _cell_style(fg: tuple[int, int, int], bg: tuple[int, int, int] = _BG) -> Style:
    return Style(color=Color.from_rgb(*fg), bgcolor=Color.from_rgb(*bg))


def track_seed(title: str, artist: str) -> int:
    """Stable integer seed derived from ``(title, artist)``."""
    raw = f"{title.strip().lower()}|{artist.strip().lower()}".encode("utf-8")
    digest = hashlib.blake2b(raw, digest_size=8).digest()
    return int.from_bytes(digest, "big")


def track_motif(title: str, artist: str) -> str:
    """Return the deterministic outline motif name for a track."""
    if not (title.strip() or artist.strip()):
        return "idle_note"
    return MOTIFS[track_seed(title, artist) % len(MOTIFS)]


def _track_palette(
    seed: int,
) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    return _PALETTES[(seed >> 8) % len(_PALETTES)]


class _BrailleCanvas:
    """Compact ``cols × rows`` terminal canvas with ``(2*cols) × (4*rows)`` dot pixels."""

    def __init__(self, cols: int, rows: int) -> None:
        self.cols = cols
        self.rows = rows
        self.w = cols * 2
        self.h = rows * 4
        self._bits = [0] * (cols * rows)
        # 0 = empty, 1 = muted/layer 0, 2 = primary/layer 1, 3 = highlight/layer 2
        self._layers = [0] * (cols * rows)

    def dot(self, x: float, y: float, layer: int = 2) -> None:
        ix = int(round(x))
        iy = int(round(y))
        if not (0 <= ix < self.w and 0 <= iy < self.h):
            return
        cx = ix >> 1
        cy = iy >> 2
        idx = cy * self.cols + cx
        self._bits[idx] |= _BRAILLE_BITS[iy & 3][ix & 1]
        if layer > self._layers[idx]:
            self._layers[idx] = layer

    def line(self, x0: float, y0: float, x1: float, y1: float, layer: int = 2) -> None:
        steps = max(1, int(max(abs(x1 - x0), abs(y1 - y0)) * 1.25))
        for i in range(steps + 1):
            t = i / steps
            self.dot(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, layer=layer)

    def ellipse(
        self,
        cx: float,
        cy: float,
        rx: float,
        ry: float,
        *,
        tilt: float = 0.0,
        start: float = 0.0,
        end: float = math.tau,
        layer: int = 2,
    ) -> None:
        if rx <= 0.2 or ry <= 0.2:
            return
        arc = abs(end - start)
        steps = max(16, int(max(rx, ry) * arc * 1.8))
        ct = math.cos(tilt)
        st = math.sin(tilt)
        for i in range(steps + 1):
            a = start + (end - start) * (i / steps)
            lx = math.cos(a) * rx
            ly = math.sin(a) * ry
            self.dot(cx + lx * ct - ly * st, cy + lx * st + ly * ct, layer=layer)

    def polygon(
        self,
        cx: float,
        cy: float,
        radius: float,
        sides: int,
        *,
        angle: float = 0.0,
        layer: int = 2,
    ) -> None:
        pts = [
            (
                cx + math.cos(angle + math.tau * i / sides) * radius,
                cy + math.sin(angle + math.tau * i / sides) * radius,
            )
            for i in range(sides)
        ]
        for i in range(sides):
            x0, y0 = pts[i]
            x1, y1 = pts[(i + 1) % sides]
            self.line(x0, y0, x1, y1, layer=layer)

    def cell_rows(
        self,
        muted: tuple[int, int, int],
        primary: tuple[int, int, int],
        highlight: tuple[int, int, int],
        *,
        bg: tuple[int, int, int] = _BG,
    ) -> list[Text]:
        styles = (
            _cell_style(muted, bg),
            _cell_style(muted, bg),
            _cell_style(primary, bg),
            _cell_style(highlight, bg),
        )
        rows: list[Text] = []
        for cy in range(self.rows):
            row_text = Text(no_wrap=True, overflow="crop")
            base = cy * self.cols
            for cx in range(self.cols):
                idx = base + cx
                bits = self._bits[idx]
                ch = chr(0x2800 + bits) if bits else " "
                row_text.append(ch, style=styles[self._layers[idx]])
            rows.append(row_text)
        return rows


def _draw_vinyl(
    canvas: _BrailleCanvas,
    rng: random.Random,
    phase: float,
    playing: bool,
) -> None:
    cx = (canvas.w - 1) / 2.0
    cy = (canvas.h - 1) / 2.0
    r = min(canvas.w, canvas.h) * 0.44
    # Outer rim
    canvas.ellipse(cx, cy, r, r, layer=2)
    # Grooves
    groove_count = 3 if canvas.rows >= 12 else 2
    for i in range(groove_count):
        gr = r * (0.82 - i * 0.16)
        arc_start = phase * (0.8 + i * 0.35) + rng.random() * math.tau
        arc_len = math.pi * (0.55 + 0.35 * (i % 2))
        canvas.ellipse(cx, cy, gr, gr, start=arc_start, end=arc_start + arc_len, layer=1)
        canvas.ellipse(
            cx,
            cy,
            gr,
            gr,
            start=arc_start + math.pi,
            end=arc_start + math.pi + arc_len * 0.85,
            layer=1,
        )
    # Inner label ring + spindle hole
    pulse = 1.0 + (0.05 * math.sin(phase * 2.2) if playing else 0.0)
    canvas.ellipse(cx, cy, r * 0.34 * pulse, r * 0.34 * pulse, layer=3)
    canvas.ellipse(cx, cy, max(1.4, r * 0.09), max(1.4, r * 0.09), layer=3)
    # Subtle play mark / spinning needle tick
    angle = phase * 1.4 if playing else 0.65
    canvas.line(
        cx + math.cos(angle) * r * 0.42,
        cy + math.sin(angle) * r * 0.42,
        cx + math.cos(angle) * r * 0.62,
        cy + math.sin(angle) * r * 0.62,
        layer=3,
    )


def _draw_radial_wave(
    canvas: _BrailleCanvas,
    rng: random.Random,
    phase: float,
    playing: bool,
) -> None:
    cx = (canvas.w - 1) / 2.0
    cy = (canvas.h - 1) / 2.0
    base_r = min(canvas.w, canvas.h) * 0.28
    max_amp = min(canvas.w, canvas.h) * 0.16
    spikes = 28 if canvas.rows >= 12 else 18
    weights = [0.35 + rng.random() * 0.65 for _ in range(spikes)]
    breath = 0.22 * math.sin(phase * 2.0) if playing else 0.0
    canvas.ellipse(cx, cy, base_r * 0.82, base_r * 0.82, layer=1)
    canvas.ellipse(cx, cy, base_r * 0.32, base_r * 0.32, layer=3)
    for i in range(spikes):
        a = math.tau * i / spikes + phase * 0.22
        mod = 1.0 + breath + (0.28 * math.sin(phase * 3.1 + i * 0.7) if playing else 0.0)
        amp = max_amp * weights[i] * max(0.25, mod)
        x0 = cx + math.cos(a) * base_r
        y0 = cy + math.sin(a) * base_r
        x1 = cx + math.cos(a) * (base_r + amp)
        y1 = cy + math.sin(a) * (base_r + amp)
        layer = 3 if weights[i] > 0.78 else 2
        canvas.line(x0, y0, x1, y1, layer=layer)


def _draw_orbit(
    canvas: _BrailleCanvas,
    rng: random.Random,
    phase: float,
    playing: bool,
) -> None:
    cx = (canvas.w - 1) / 2.0
    cy = (canvas.h - 1) / 2.0
    r = min(canvas.w, canvas.h) * 0.43
    tilts = [rng.uniform(0.2, 0.9), -rng.uniform(0.35, 1.0), rng.uniform(1.1, 1.7)]
    for i, tilt in enumerate(tilts):
        ry = r * (0.36 + 0.14 * i)
        canvas.ellipse(cx, cy, r * (0.95 - 0.1 * i), ry, tilt=tilt, layer=2 if i == 0 else 1)
        # Orbiting node
        orb_a = phase * (0.9 + i * 0.45) + i * 2.1
        lx = math.cos(orb_a) * r * (0.95 - 0.1 * i)
        ly = math.sin(orb_a) * ry
        px = cx + lx * math.cos(tilt) - ly * math.sin(tilt)
        py = cy + lx * math.sin(tilt) + ly * math.cos(tilt)
        canvas.ellipse(px, py, 1.8 if canvas.rows >= 12 else 1.1, 1.8 if canvas.rows >= 12 else 1.1, layer=3)
    # Central core
    core = max(1.8, r * (0.14 + (0.03 * math.sin(phase * 2.4) if playing else 0.0)))
    canvas.ellipse(cx, cy, core, core, layer=3)


def _draw_prism(
    canvas: _BrailleCanvas,
    rng: random.Random,
    phase: float,
    playing: bool,
) -> None:
    cx = (canvas.w - 1) / 2.0
    cy = (canvas.h - 1) / 2.0
    r = min(canvas.w, canvas.h) * 0.44
    sides = rng.choice((3, 4, 5, 6))
    rot = phase * 0.35 if playing else 0.25
    canvas.polygon(cx, cy, r, sides, angle=rot, layer=2)
    canvas.polygon(cx, cy, r * 0.68, sides, angle=-rot * 0.8 + math.pi / sides, layer=1)
    canvas.polygon(cx, cy, r * 0.38, sides, angle=rot * 1.4, layer=3)
    # Subtle corner connectors
    for i in range(sides):
        a = rot + math.tau * i / sides
        canvas.line(
            cx + math.cos(a) * r * 0.38,
            cy + math.sin(a) * r * 0.38,
            cx + math.cos(a) * r,
            cy + math.sin(a) * r,
            layer=1,
        )


def _draw_horizon(
    canvas: _BrailleCanvas,
    rng: random.Random,
    phase: float,
    playing: bool,
) -> None:
    cx = (canvas.w - 1) / 2.0
    cy = (canvas.h - 1) / 2.0
    pad_x = max(2.0, canvas.w * 0.1)
    span = max(4.0, canvas.w - pad_x * 2)
    max_h = canvas.h * 0.34
    freqs = [rng.uniform(1.4, 3.2), rng.uniform(3.5, 6.5)]
    offsets = [rng.random() * math.tau, rng.random() * math.tau]
    # Center baseline
    canvas.line(pad_x, cy, pad_x + span, cy, layer=1)
    # Mirrored smooth waveform outline
    steps = int(span * 1.4)
    prev_top: tuple[float, float] | None = None
    prev_bot: tuple[float, float] | None = None
    for i in range(steps + 1):
        t = i / max(1, steps)
        env = math.sin(t * math.pi) ** 0.85
        wave = (
            0.58 * math.sin(t * math.tau * freqs[0] + offsets[0] + phase * 1.8)
            + 0.42 * math.sin(t * math.tau * freqs[1] + offsets[1] - phase * 1.3)
        )
        amp = max_h * env * (0.35 + 0.65 * abs(wave))
        if not playing:
            amp *= 0.68
        x = pad_x + t * span
        yt = cy - amp
        yb = cy + amp
        if prev_top is not None and prev_bot is not None:
            canvas.line(prev_top[0], prev_top[1], x, yt, layer=3 if abs(wave) > 0.65 else 2)
            canvas.line(prev_bot[0], prev_bot[1], x, yb, layer=2)
        prev_top = (x, yt)
        prev_bot = (x, yb)
    # Outer framing corners
    canvas.ellipse(cx, cy, min(canvas.w, canvas.h) * 0.45, min(canvas.w, canvas.h) * 0.45, layer=1)


def _draw_idle_note(canvas: _BrailleCanvas) -> None:
    cx = (canvas.w - 1) / 2.0
    cy = (canvas.h - 1) / 2.0
    s = min(canvas.w, canvas.h)
    # Soft outer frame circle
    canvas.ellipse(cx, cy, s * 0.42, s * 0.42, layer=1)
    # Crisp outlined musical note
    hx, hy = cx - s * 0.1, cy + s * 0.16
    canvas.ellipse(hx, hy, max(2.2, s * 0.11), max(1.8, s * 0.08), tilt=-0.35, layer=2)
    stem_x = hx + max(2.2, s * 0.1)
    top_y = cy - s * 0.22
    canvas.line(stem_x, hy, stem_x, top_y, layer=2)
    canvas.line(stem_x, top_y, stem_x + s * 0.16, top_y + s * 0.08, layer=3)
    canvas.line(stem_x, top_y + s * 0.08, stem_x + s * 0.14, top_y + s * 0.15, layer=2)


def render_outline_rows(
    title: str,
    artist: str,
    cols: int,
    rows: int,
    *,
    time: float = 0.0,
    playing: bool = False,
    has_track: bool = False,
) -> list[Text]:
    """Build ``rows`` Rich ``Text`` lines (each ``cols`` wide) of local Braille outline art."""
    canvas = _BrailleCanvas(cols, rows)
    if not has_track and not (title.strip() or artist.strip()):
        _draw_idle_note(canvas)
        return canvas.cell_rows(
            muted=(36, 52, 64),
            primary=(44, 118, 76),
            highlight=(64, 152, 98),
        )

    seed = track_seed(title, artist)
    primary, highlight, muted = _track_palette(seed)
    if not playing:
        primary = _mix(primary, _BG, 0.28)
        highlight = _mix(highlight, _BG, 0.35)
        muted = _mix(muted, _BG, 0.22)
    phase = time * (0.95 if playing else 0.0)
    rng = random.Random(seed)
    motif = MOTIFS[seed % len(MOTIFS)]

    if motif == "vinyl":
        _draw_vinyl(canvas, rng, phase, playing)
    elif motif == "radial_wave":
        _draw_radial_wave(canvas, rng, phase, playing)
    elif motif == "orbit":
        _draw_orbit(canvas, rng, phase, playing)
    elif motif == "prism":
        _draw_prism(canvas, rng, phase, playing)
    else:
        _draw_horizon(canvas, rng, phase, playing)

    return canvas.cell_rows(muted=muted, primary=primary, highlight=highlight)


# -- real album cover → Braille art --------------------------------------------
# 4×4 Bayer ordered-dither matrix (0..15) for clean, noise-free tonal shading.
_BAYER_4X4 = (
    (0, 8, 2, 10),
    (12, 4, 14, 6),
    (3, 11, 1, 9),
    (15, 7, 13, 5),
)


def _lift_rgb(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """Slightly lift dark cover colours so Braille dots stay readable on #0b1118."""
    r, g, b = rgb
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    if lum < 55:
        boost = (55.0 - lum) * 0.72
        r = min(255, int(round(r + boost)))
        g = min(255, int(round(g + boost)))
        b = min(255, int(round(b + boost)))
    return (r, g, b)


def cover_bytes_to_braille_grid(
    data: bytes,
    cols: int,
    rows: int,
) -> tuple[tuple[tuple[str, tuple[int, int, int]], ...], ...]:
    """Convert cover image bytes into ``rows × cols`` coloured Braille cells.

    Each terminal cell represents ``2 × 4`` dots (e.g. ``32 × 32`` dots for the
    ``16 × 8`` player bar, ``96 × 96`` dots for the ``48 × 24`` Now Playing modal).
    Combines percentile-stretched luminance (ordered Bayer dither) with Sobel
    edge detection so silhouettes, text, and outlines stay sharp and recognizable.
    """
    import io

    from PIL import Image

    if cols <= 0 or rows <= 0:
        raise ValueError("cover size must be positive")
    width = cols * 2
    height = rows * 4

    with Image.open(io.BytesIO(data)) as opened:
        image = opened.convert("RGB")
    src_w, src_h = image.size
    if src_w <= 0 or src_h <= 0:
        image.close()
        raise ValueError("cover image has no pixels")
    side = min(src_w, src_h)
    left = (src_w - side) // 2
    top = (src_h - side) // 2
    try:
        resample = Image.Resampling.LANCZOS
    except AttributeError:  # pragma: no cover - very old Pillow
        resample = Image.LANCZOS
    cropped = image.crop((left, top, left + side, top + side))
    image.close()
    resized = cropped.resize((width, height), resample)
    cropped.close()
    rgb_raw = resized.tobytes()
    resized.close()
    stride = width * 3

    # Grayscale luminance plane
    lum: list[float] = [0.0] * (width * height)
    for y in range(height):
        row_off = y * stride
        l_off = y * width
        for x in range(width):
            p = row_off + x * 3
            lum[l_off + x] = (
                0.299 * rgb_raw[p] + 0.587 * rgb_raw[p + 1] + 0.114 * rgb_raw[p + 2]
            )

    # Gentle percentile contrast stretch so dark or bright covers stay crisp.
    sorted_lum = sorted(lum)
    lo = sorted_lum[max(0, int(len(sorted_lum) * 0.04))]
    hi = sorted_lum[min(len(sorted_lum) - 1, int(len(sorted_lum) * 0.96))]
    span = hi - lo
    if span > 12.0:
        norm = [_clamp01((v - lo) / span) for v in lum]
    else:
        norm = [_clamp01(v / 255.0) for v in lum]

    # Sobel edge magnitude (normalised 0..1) for crisp outlines.
    edges = [0.0] * (width * height)
    for y in range(1, height - 1):
        for x in range(1, width - 1):
            tl = norm[(y - 1) * width + (x - 1)]
            tc = norm[(y - 1) * width + x]
            tr = norm[(y - 1) * width + (x + 1)]
            ml = norm[y * width + (x - 1)]
            mr = norm[y * width + (x + 1)]
            bl = norm[(y + 1) * width + (x - 1)]
            bc = norm[(y + 1) * width + x]
            br = norm[(y + 1) * width + (x + 1)]
            gx = -tl + tr - 2.0 * ml + 2.0 * mr - bl + br
            gy = -tl - 2.0 * tc - tr + bl + 2.0 * bc + br
            edges[y * width + x] = min(1.0, math.hypot(gx, gy) * 0.45)

    # Build cols × rows Braille characters with average lifted RGB per cell.
    grid: list[tuple[tuple[str, tuple[int, int, int]], ...]] = []
    for cy in range(rows):
        row_cells: list[tuple[str, tuple[int, int, int]]] = []
        for cx in range(cols):
            bits = 0
            sum_r = 0
            sum_g = 0
            sum_b = 0
            lit_r = 0
            lit_g = 0
            lit_b = 0
            lit_count = 0
            for dy in range(4):
                py = cy * 4 + dy
                for dx in range(2):
                    px = cx * 2 + dx
                    idx = py * width + px
                    p = idx * 3
                    r = rgb_raw[p]
                    g = rgb_raw[p + 1]
                    b = rgb_raw[p + 2]
                    sum_r += r
                    sum_g += g
                    sum_b += b
                    edge = edges[idx]
                    tone = norm[idx]
                    threshold = (_BAYER_4X4[py & 3][px & 3] + 0.5) / 16.0
                    # Crisp outlines always light up; dark shadows stay clean (no stray dust).
                    if edge > 0.34 or (tone > 0.14 and tone * 0.92 > threshold):
                        bits |= _BRAILLE_BITS[dy][dx]
                        lit_r += r
                        lit_g += g
                        lit_b += b
                        lit_count += 1
            if lit_count > 0:
                avg = (lit_r // lit_count, lit_g // lit_count, lit_b // lit_count)
            else:
                avg = (sum_r // 8, sum_g // 8, sum_b // 8)
            ch = chr(0x2800 + bits) if bits else " "
            row_cells.append((ch, _lift_rgb(avg)))
        grid.append(tuple(row_cells))
    return tuple(grid)


def render_braille_grid_rows(
    grid: tuple[tuple[tuple[str, tuple[int, int, int]], ...], ...],
    *,
    playing: bool = False,
) -> list[Text]:
    """Convert a precomputed Braille cell grid into Rich ``Text`` lines."""
    rows: list[Text] = []
    for row_cells in grid:
        row_text = Text(no_wrap=True, overflow="crop")
        for ch, fg in row_cells:
            color = fg if playing else _mix(fg, _BG, 0.32)
            row_text.append(ch, style=_cell_style(color, _BG))
        rows.append(row_text)
    return rows

