"""Sixel image encoding and terminal capability detection.

Used by :class:`spot.cover.CoverArt` to render sharp pixel album art in
terminals that support Sixel graphics (such as Windows Terminal 1.22+, foot,
WezTerm, mlterm, Contour, or xterm with VT340).  Everything falls back cleanly
to truecolour half-blocks when Sixel is unavailable or disabled.

Environment override:
    ``SPOT_COVER_PROTOCOL=sixel``     force Sixel rendering on
    ``SPOT_COVER_PROTOCOL=halfblock`` force half-block rendering
    ``SPOT_COVER_PROTOCOL=auto``      (default) probe terminal with DA1
"""
from __future__ import annotations

import fcntl
import io
import os
import re
import select
import struct
import sys
import termios
import tty
from typing import Any

# Default cell pixel dimensions when TIOCGWINSZ does not report pixel size.
# Terminal cells are typically ~1:2 (width:height).
DEFAULT_CELL_WIDTH = 10
DEFAULT_CELL_HEIGHT = 20

_DA1_QUERY = b"\x1b[c"
_DA1_RESPONSE_RE = re.compile(rb"\x1b\[\?([0-9;]+)c")

_SIXEL_ENABLED: bool = False
_CELL_SIZE_CACHE: tuple[float, float] | None = None


def is_sixel_enabled() -> bool:
    """Return whether Sixel cover rendering is currently active."""
    return _SIXEL_ENABLED


def set_sixel_enabled(enabled: bool) -> None:
    """Explicitly enable or disable Sixel cover rendering."""
    global _SIXEL_ENABLED
    _SIXEL_ENABLED = bool(enabled)


def parse_da1_sixel(response: bytes) -> bool:
    """Return True if a DA1 response advertises Sixel support (attribute 4)."""
    match = _DA1_RESPONSE_RE.search(response)
    if not match:
        return False
    params = match.group(1).split(b";")
    return b"4" in params


def probe_terminal_sixel(timeout: float = 0.15) -> bool:
    """Send a DA1 query to the controlling terminal and check for Sixel.

    Must be called *before* Textual takes over stdin/stdout.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    try:
        fd_in = sys.stdin.fileno()
        fd_out = sys.stdout.fileno()
        old_attrs = termios.tcgetattr(fd_in)
    except Exception:
        return False
    response = bytearray()
    try:
        tty.setraw(fd_in)
        os.write(fd_out, _DA1_QUERY)
        deadline = select.select([fd_in], [], [], timeout)
        if deadline[0]:
            while True:
                chunk = os.read(fd_in, 1024)
                if not chunk:
                    break
                response.extend(chunk)
                if b"c" in chunk:
                    break
                ready, _, _ = select.select([fd_in], [], [], 0.03)
                if not ready:
                    break
    except Exception:
        return False
    finally:
        try:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, old_attrs)
        except Exception:
            pass
    return parse_da1_sixel(bytes(response))


def detect_sixel_support(*, probe: bool = True) -> bool:
    """Determine whether to use Sixel based on env override and terminal probe.

    Sixel is opt-in (``SPOT_COVER_PROTOCOL=sixel``) because the default cover
    renderer uses crisp, zero-flicker local Braille outline art.
    """
    override = os.environ.get("SPOT_COVER_PROTOCOL", "outline").strip().lower()
    if override in ("sixel", "1", "true", "on"):
        return True
    if override in ("outline", "halfblock", "halfblocks", "half", "text", "0", "false", "off"):
        return False
    if not probe:
        return False
    return probe_terminal_sixel()


def query_cell_pixel_size(
    default: tuple[float, float] = (DEFAULT_CELL_WIDTH, DEFAULT_CELL_HEIGHT),
) -> tuple[float, float]:
    """Query terminal cell pixel size via ``TIOCGWINSZ`` when available."""
    global _CELL_SIZE_CACHE
    try:
        if not sys.stdout.isatty():
            return _CELL_SIZE_CACHE or default
        packed = fcntl.ioctl(
            sys.stdout.fileno(),
            termios.TIOCGWINSZ,
            struct.pack("HHHH", 0, 0, 0, 0),
        )
        rows, cols, xpixel, ypixel = struct.unpack("HHHH", packed)
        if cols > 0 and rows > 0 and xpixel > 0 and ypixel > 0:
            size = (xpixel / cols, ypixel / rows)
            _CELL_SIZE_CACHE = size
            return size
    except Exception:
        pass
    return _CELL_SIZE_CACHE or default


def target_pixel_size(
    cols: int,
    rows: int,
    cell_size: tuple[float, float] | None = None,
) -> tuple[int, int]:
    """Return square pixel dimensions ``(w, h)`` fitting cleanly inside ``cols × rows`` cells.

    Height is floored to a multiple of 6 pixels (one Sixel band) so the final
    band never overflows into the border row beneath the cover.
    """
    cell_w, cell_h = cell_size if cell_size is not None else query_cell_pixel_size()
    max_w = max(6, int(cols * cell_w))
    max_h = max(6, int(rows * cell_h))
    side = max(6, min(max_w, max_h))
    # Floor to a multiple of 6 so the final Sixel band never touches the next row.
    side = max(6, (side // 6) * 6)
    # Cap at 640px (Spotify's max CDN image size) so encoding stays snappy.
    side = min(side, 640)
    return side, side


def _rle_encode_band(vals: list[int]) -> str:
    """Run-length encode a list of 6-bit Sixel values (0..63 → ASCII 63..126)."""
    if not vals:
        return ""
    out: list[str] = []
    n = len(vals)
    i = 0
    while i < n:
        v = vals[i]
        j = i + 1
        while j < n and vals[j] == v:
            j += 1
        run = j - i
        ch = chr(63 + v)
        if run > 3:
            out.append(f"!{run}{ch}")
        else:
            out.append(ch * run)
        i = j
    return "".join(out)


def encode_sixel(
    data: bytes,
    cols: int,
    rows: int,
    *,
    cell_size: tuple[float, float] | None = None,
    max_colors: int = 256,
) -> str:
    """Encode image bytes as a Sixel DCS escape sequence fitting ``cols × rows`` cells."""
    from PIL import Image

    width, height = target_pixel_size(cols, rows, cell_size=cell_size)
    with Image.open(io.BytesIO(data)) as opened:
        image = opened.convert("RGB")
    src_w, src_h = image.size
    if src_w <= 0 or src_h <= 0:
        image.close()
        raise ValueError("image has no pixels")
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

    colors = max(2, min(256, max_colors))
    try:
        quantize_method = Image.Quantize.MEDIANCUT
    except AttributeError:  # pragma: no cover - very old Pillow
        quantize_method = Image.MEDIANCUT
    paletted = resized.quantize(colors=colors, method=quantize_method, dither=Image.Dither.FLOYDSTEINBERG)
    resized.close()
    palette_raw = paletted.getpalette() or []
    pixels = paletted.tobytes()
    paletted.close()

    parts: list[str] = [f'\x1bP0;1q"1;1;{width};{height}']
    used_colors: set[int] = set(pixels)
    for idx in sorted(used_colors):
        base = idx * 3
        if base + 2 < len(palette_raw):
            r = round(palette_raw[base] * 100 / 255)
            g = round(palette_raw[base + 1] * 100 / 255)
            b = round(palette_raw[base + 2] * 100 / 255)
            parts.append(f"#{idx};2;{r};{g};{b}")

    # Emit 6-row Sixel bands.
    for band_y in range(0, height, 6):
        band_h = min(6, height - band_y)
        # Map color_idx -> list of 6-bit bitmasks (0..63) for this band.
        band_colors: dict[int, list[int]] = {}
        for dy in range(band_h):
            bit = 1 << dy
            row_start = (band_y + dy) * width
            for x in range(width):
                color_idx = pixels[row_start + x]
                row_buf = band_colors.get(color_idx)
                if row_buf is None:
                    row_buf = [0] * width
                    band_colors[color_idx] = row_buf
                row_buf[x] |= bit

        first_in_band = True
        for color_idx, row_buf in band_colors.items():
            # Trim trailing empty sixels (bitmask 0 → '?') to shorten output.
            end = width
            while end > 0 and row_buf[end - 1] == 0:
                end -= 1
            if end == 0:
                continue
            if not first_in_band:
                parts.append("$")
            first_in_band = False
            parts.append(f"#{color_idx}{_rle_encode_band(row_buf[:end])}")
        if band_y + 6 < height:
            parts.append("-")

    parts.append("\x1b\\")
    return "".join(parts)


def frame_sixel(sixel_data: str, col: int, row: int) -> str:
    """Wrap a Sixel payload to draw at 1-based terminal cell ``(col, row)``."""
    col = max(1, col)
    row = max(1, row)
    return f"\x1b[?2026h\x1b7\x1b[{row};{col}H{sixel_data}\x1b8\x1b[?2026l"


def frame_border_cells(
    cells: list[tuple[int, int, str, tuple[int, int, int]]],
) -> str:
    """Emit cursor-positioned truecolour border characters without touching interior cells.

    Each item is ``(col, row, glyph, (r, g, b))`` using 1-based terminal coordinates.
    """
    if not cells:
        return ""
    parts: list[str] = ["\x1b[?2026h\x1b7"]
    last_rgb: tuple[int, int, int] | None = None
    for col, row, glyph, rgb in cells:
        r, g, b = rgb
        if rgb != last_rgb:
            parts.append(f"\x1b[{row};{col}H\x1b[38;2;{r};{g};{b}m{glyph}")
            last_rgb = rgb
        else:
            parts.append(f"\x1b[{row};{col}H{glyph}")
    parts.append("\x1b[0m\x1b8\x1b[?2026l")
    return "".join(parts)


def clear_sixel_cells(col: int, row: int, cols: int, rows: int, bg: str = "#0a0f14") -> str:
    """Return escape sequence to clear a rectangular cell region with spaces."""
    if cols <= 0 or rows <= 0:
        return ""
    col = max(1, col)
    row = max(1, row)
    bg_hex = bg.lstrip("#")
    r, g, b = int(bg_hex[0:2], 16), int(bg_hex[2:4], 16), int(bg_hex[4:6], 16)
    blank = " " * cols
    lines = [f"\x1b[{row + dy};{col}H{blank}" for dy in range(rows)]
    return f"\x1b[?2026h\x1b7\x1b[48;2;{r};{g};{b}m{''.join(lines)}\x1b[0m\x1b8\x1b[?2026l"


def write_raw(app: Any, data: str) -> bool:
    """Safely write raw terminal escape data if running on a live driver."""
    if not data:
        return False
    driver = getattr(app, "_driver", None)
    if driver is None or getattr(driver, "is_headless", False):
        return False
    writer_thread = getattr(driver, "_writer_thread", None)
    if writer_thread is None:
        return False
    try:
        driver.write(data)
        return True
    except Exception:
        return False
