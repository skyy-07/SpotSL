"""Unit tests for album cover fetching, decoding and outline animation."""
from __future__ import annotations

import io
import urllib.request

import pytest

import spot.cover as cover
from spot.cover import (
    COVER_COLS,
    COVER_ROWS,
    CoverArtError,
    OutlineAnimator,
    blend_rgb,
    border_rgb,
    clamp,
    decode_cover,
    fetch_cover_bytes,
    load_cover_pixels,
    mix_hex,
    perimeter_positions,
    placeholder_pixels,
    render_cover_text,
    rgb_hex,
)


def _png_bytes(width: int = 48, height: int = 48, color: tuple[int, int, int] = (20, 200, 60)) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_colour_helpers() -> None:
    assert clamp(-1) == 0.0
    assert clamp(0.4) == 0.4
    assert clamp(2) == 1.0
    assert blend_rgb((0, 0, 0), (255, 255, 255), 0.5) == (128, 128, 128)
    assert rgb_hex((10, 20, 30)) == "#0a141e"
    assert mix_hex("#000000", "#ffffff", 0.0) == "#000000"
    assert mix_hex("#000000", "#ffffff", 1.0) == "#ffffff"
    assert mix_hex("#000000", "#ffffff", 0.5) == "#808080"


def test_perimeter_positions_form_closed_loop() -> None:
    cols, rows = 12, 5
    cells = perimeter_positions(cols, rows)
    width, height = cols + 2, rows + 2
    assert len(cells) == 2 * width + 2 * height - 4
    assert len(set(cells)) == len(cells)
    assert cells[0] == (0, 0)
    for x, y in cells:
        assert 0 <= x < width and 0 <= y < height
        assert x in (0, width - 1) or y in (0, height - 1)
    # Consecutive cells are orthogonally adjacent, including wrap-around.
    for (x1, y1), (x2, y2) in zip(cells, cells[1:] + cells[:1]):
        assert abs(x1 - x2) + abs(y1 - y2) == 1


def test_decode_cover_returns_rgb_grid_with_requested_shape() -> None:
    grid = decode_cover(_png_bytes(color=(12, 34, 56)), COVER_COLS, COVER_ROWS)
    assert len(grid) == COVER_ROWS * 2
    assert all(len(row) == COVER_COLS for row in grid)
    assert grid[0][0] == (12, 34, 56)
    assert grid[-1][-1] == (12, 34, 56)


def test_decode_cover_centre_crops_non_square_images() -> None:
    from PIL import Image

    image = Image.new("RGB", (90, 30), (0, 0, 0))
    for x in range(30, 60):
        for y in range(30):
            image.putpixel((x, y), (255, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    grid = decode_cover(buffer.getvalue(), 8, 4)
    # The centre 30x30 crop is entirely red.
    for row in grid:
        for pixel in row:
            assert pixel[0] > 180 and pixel[1] < 40 and pixel[2] < 40


def test_decode_cover_rejects_garbage_and_requires_pixels() -> None:
    with pytest.raises(CoverArtError):
        decode_cover(b"not an image", 12, 5)
    with pytest.raises(CoverArtError):
        decode_cover(_png_bytes(), 0, 5)
    with pytest.raises(CoverArtError):
        decode_cover(_png_bytes(), 12, 0)


def test_fetch_cover_bytes_uses_cache_and_validates_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    payload = _png_bytes()

    class FakeResponse:
        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, limit: int = -1) -> bytes:
            return payload if limit < 0 else payload[:limit]

    def fake_urlopen(request: object, timeout: float = 0) -> FakeResponse:
        calls.append(getattr(request, "full_url", str(request)))
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    url = "https://i.scdn.co/image/cover-test-cache"
    cover._BYTES_CACHE.pop(url, None)
    first = fetch_cover_bytes(url)
    second = fetch_cover_bytes(url)
    assert first == second == payload
    assert calls == [url]
    with pytest.raises(CoverArtError):
        fetch_cover_bytes("")
    with pytest.raises(CoverArtError):
        fetch_cover_bytes("file:///etc/passwd")


def test_load_cover_pixels_uses_fetch_and_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cover, "fetch_cover_bytes", lambda url, timeout=6.0: _png_bytes(color=(1, 2, 3)))
    grid = load_cover_pixels("https://example.test/cover.png", 6, 3)
    assert len(grid) == 6
    assert all(len(row) == 6 for row in grid)
    assert grid[0][0] == (1, 2, 3)


def test_placeholder_pixels_are_dimmed_when_idle() -> None:
    bright = placeholder_pixels(COVER_COLS, COVER_ROWS, dim=False)
    dim = placeholder_pixels(COVER_COLS, COVER_ROWS, dim=True)
    assert len(bright) == COVER_ROWS * 2
    assert all(len(row) == COVER_COLS for row in bright)
    assert sum(sum(p) for row in bright for p in row) > sum(sum(p) for row in dim for p in row)


def test_outline_animator_moves_and_brightens_while_playing() -> None:
    perim = len(perimeter_positions(COVER_COLS, COVER_ROWS))
    animator = OutlineAnimator(perim)
    assert len(animator.intensities(playing=True)) == perim
    animator.kick_off(1.0)
    animator.update(0.1, playing=True, active=True)
    values = animator.intensities(playing=True)
    assert len(values) == perim
    assert all(0.0 <= value <= 1.0 for value in values)
    assert max(values) > 0.8
    phase_before = animator.phase
    animator.update(0.1, playing=True, active=True)
    assert animator.phase != phase_before

    # Let the kick flash decay, then compare playing vs paused brightness.
    paused_anim = OutlineAnimator(perim)
    paused_anim.kick = 0.0
    paused_anim.phase = 0.0
    playing_anim = OutlineAnimator(perim)
    playing_anim.kick = 0.0
    playing_anim.phase = 0.0
    paused_mean = sum(paused_anim.intensities(playing=False)) / perim
    playing_mean = sum(playing_anim.intensities(playing=True)) / perim
    assert playing_mean > paused_mean


def test_border_rgb_stays_in_palette_range() -> None:
    dim = border_rgb(0.0)
    bright = border_rgb(1.0)
    assert all(0 <= channel <= 255 for channel in dim + bright)
    assert sum(bright) > sum(dim)
    assert border_rgb(-5) == dim
    assert border_rgb(5) == bright


def test_render_cover_text_draws_border_and_half_blocks() -> None:
    perim = len(perimeter_positions(COVER_COLS, COVER_ROWS))
    animator = OutlineAnimator(perim)
    text = render_cover_text(None, animator, playing=True, has_track=True)
    lines = text.plain.splitlines()
    assert len(lines) == COVER_ROWS + 2
    assert all(len(line) == COVER_COLS + 2 for line in lines)
    assert lines[0].startswith("╭") and lines[0].endswith("╮")
    assert lines[-1].startswith("╰") and lines[-1].endswith("╯")
    for line in lines[1:-1]:
        assert line.startswith("│") and line.endswith("│")
        assert "▀" in line
    assert text.spans  # styled cells for truecolour output


def test_render_cover_text_accepts_decoded_pixels() -> None:
    pixels = [[(255, 0, 0) for _ in range(COVER_COLS)] for _ in range(COVER_ROWS * 2)]
    animator = OutlineAnimator(len(perimeter_positions(COVER_COLS, COVER_ROWS)))
    text = render_cover_text(
        pixels, animator, playing=False, has_track=True, cols=COVER_COLS, rows=COVER_ROWS
    )
    lines = text.plain.splitlines()
    assert len(lines) == COVER_ROWS + 2
    assert all(len(line) == COVER_COLS + 2 for line in lines)
    # Invalid-sized pixel grids fall back to the placeholder instead of crashing.
    broken = render_cover_text(
        [[(0, 0, 0)]], animator, playing=False, has_track=False, cols=COVER_COLS, rows=COVER_ROWS
    )
    assert len(broken.plain.splitlines()) == COVER_ROWS + 2


def test_render_cover_text_does_not_tint_interior_pixels_with_border_glow() -> None:
    color = (10, 20, 80)
    pixels = [[color for _ in range(COVER_COLS)] for _ in range(COVER_ROWS * 2)]
    animator = OutlineAnimator(len(perimeter_positions(COVER_COLS, COVER_ROWS)))
    animator.kick_off(1.0)
    animator.phase = 8.0
    text = render_cover_text(
        pixels, animator, playing=True, has_track=True, cols=COVER_COLS, rows=COVER_ROWS
    )
    interior_spans = [
        span for span in text.spans if text.plain[span.start : span.end] == "▀"
    ]
    assert len(interior_spans) == COVER_COLS * COVER_ROWS
    for span in interior_spans:
        assert span.style is not None
        assert span.style.color is not None and span.style.color.triplet == color
        assert span.style.bgcolor is not None and span.style.bgcolor.triplet == color


def test_render_cover_text_blank_interior_for_sixel() -> None:
    animator = OutlineAnimator(len(perimeter_positions(COVER_COLS, COVER_ROWS)))
    text = render_cover_text(
        None,
        animator,
        playing=True,
        has_track=True,
        cols=COVER_COLS,
        rows=COVER_ROWS,
        blank_interior=True,
    )
    lines = text.plain.splitlines()
    assert len(lines) == COVER_ROWS + 2
    assert lines[0].startswith("╭") and lines[0].endswith("╮")
    assert lines[-1].startswith("╰") and lines[-1].endswith("╯")
    for line in lines[1:-1]:
        assert line == "│" + (" " * COVER_COLS) + "│"


def test_sixel_detection_and_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    from spot.sixel import (
        clear_sixel_cells,
        cover_protocol,
        detect_sixel_support,
        encode_sixel,
        frame_sixel,
        query_cell_pixel_size,
        target_pixel_size,
    )

    # cover_protocol() and detect_sixel_support() share one source of truth.
    monkeypatch.setenv("SPOT_COVER_PROTOCOL", "sixel")
    assert cover_protocol() == "sixel"
    assert detect_sixel_support(probe=False) is True
    monkeypatch.setenv("SPOT_COVER_PROTOCOL", "halfblock")
    assert cover_protocol() == "halfblock"
    assert detect_sixel_support(probe=False) is False
    monkeypatch.setenv("SPOT_COVER_PROTOCOL", "auto")
    assert cover_protocol() == "outline"
    assert detect_sixel_support(probe=True) is False
    monkeypatch.delenv("SPOT_COVER_PROTOCOL", raising=False)
    assert cover_protocol() == "outline"
    assert detect_sixel_support(probe=False) is False

    # query_cell_pixel_size skips POSIX ioctl cleanly on win32.
    import spot.sixel as sixel_mod

    monkeypatch.setattr(sixel_mod.sys, "platform", "win32")
    monkeypatch.setattr(sixel_mod, "_CELL_SIZE_CACHE", None)
    assert query_cell_pixel_size() == (sixel_mod.DEFAULT_CELL_WIDTH, sixel_mod.DEFAULT_CELL_HEIGHT)

    assert target_pixel_size(16, 8, cell_size=(10, 20)) == (156, 156)
    assert target_pixel_size(12, 8, cell_size=(10, 20)) == (120, 120)

    payload = encode_sixel(_png_bytes(64, 64, color=(20, 200, 60)), 16, 8, cell_size=(10, 20))
    assert payload.startswith('\x1bP0;1q"1;1;156;156')
    assert payload.endswith("\x1b\\")
    assert ";2;" in payload  # RGB palette definition
    # Solid image must emit actual filled sixel bands ('~' = 6 vertical bits set), not empty dashes.
    assert "~" in payload
    assert "!156~" in payload

    framed = frame_sixel(payload, col=4, row=3)
    assert framed.startswith("\x1b[?2026h\x1b7\x1b[3;4H")
    assert framed.endswith("\x1b8\x1b[?2026l")

    cleared = clear_sixel_cells(4, 3, 16, 8, "#10161d")
    assert "\x1b[3;4H" in cleared
    assert "48;2;16;22;29m" in cleared


def test_local_outline_art_is_deterministic_and_covers_all_motifs() -> None:
    from spot.cover import cover_protocol, render_outline_cover_text
    from spot.outline_art import MOTIFS, render_outline_rows, track_motif

    assert cover_protocol() == "outline"
    # Same track always produces the exact same motif and Braille frame.
    a = render_outline_rows("Veridis Quo", "Daft Punk", COVER_COLS, COVER_ROWS, time=0.0, playing=True, has_track=True)
    b = render_outline_rows("Veridis Quo", "Daft Punk", COVER_COLS, COVER_ROWS, time=0.0, playing=True, has_track=True)
    assert [r.plain for r in a] == [r.plain for r in b]
    assert len(a) == COVER_ROWS
    assert all(len(r.plain) == COVER_COLS for r in a)

    # Idle state renders the note outline without crashing.
    idle = render_outline_rows("", "", COVER_COLS, COVER_ROWS, playing=False, has_track=False)
    assert len(idle) == COVER_ROWS
    assert any(ch for r in idle for ch in r.plain if "\u2800" <= ch <= "\u28ff")

    # Different track titles exercise every motif cleanly.
    seen_motifs = {track_motif(f"Song {i}", f"Artist {i}") for i in range(40)}
    assert set(MOTIFS).issubset(seen_motifs)

    animator = OutlineAnimator(len(perimeter_positions(COVER_COLS, COVER_ROWS)))
    framed = render_outline_cover_text(
        "Midnight City", "M83", animator, cols=COVER_COLS, rows=COVER_ROWS, playing=True, has_track=True
    )
    lines = framed.plain.splitlines()
    assert len(lines) == COVER_ROWS + 2
    assert all(len(line) == COVER_COLS + 2 for line in lines)
    assert lines[0].startswith("╭") and lines[-1].endswith("╯")
    assert any("\u2800" <= ch <= "\u28ff" for line in lines[1:-1] for ch in line)


def test_cover_bytes_to_braille_grid_produces_clean_coloured_outline() -> None:
    from PIL import Image, ImageDraw
    from spot.cover import render_outline_cover_text
    from spot.outline_art import cover_bytes_to_braille_grid

    img = Image.new("RGB", (200, 200), (10, 10, 14))
    draw = ImageDraw.Draw(img)
    draw.ellipse((40, 40, 160, 160), outline=(255, 80, 120), width=12)
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    grid = cover_bytes_to_braille_grid(buf.getvalue(), COVER_COLS, COVER_ROWS)
    assert len(grid) == COVER_ROWS
    assert all(len(row) == COVER_COLS for row in grid)
    # Dark corner stays blank (no stray Bayer dust).
    assert grid[0][0][0] == " "
    # Bright ring cells contain Braille characters with warm/reddish colour.
    braille_chars = [ch for row in grid for ch, _ in row if "\u2800" <= ch <= "\u28ff"]
    assert len(braille_chars) > 10

    animator = OutlineAnimator(len(perimeter_positions(COVER_COLS, COVER_ROWS)))
    framed = render_outline_cover_text(
        "Test",
        "Artist",
        animator,
        cols=COVER_COLS,
        rows=COVER_ROWS,
        playing=True,
        has_track=True,
        braille_grid=grid,
    )
    lines = framed.plain.splitlines()
    assert len(lines) == COVER_ROWS + 2
    assert all(len(line) == COVER_COLS + 2 for line in lines)
