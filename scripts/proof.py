#!/usr/bin/env python3
"""End-to-end proof for spot.

Connects to the dedicated Brave window from WSL, searches for Daft Punk,
plays Veridis Quo, and prints the player state read back from the page.

Run with:  .venv/bin/python scripts/proof.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from spot.models import PlayerState  # noqa: E402
from spot.service import SpotifyService  # noqa: E402


def main() -> int:
    service = SpotifyService()
    print("Connecting to Brave (launching the dedicated profile if needed)...")
    service.connect()

    print("Searching for 'Daft Punk'...")
    started = time.monotonic()
    view = service.search("Daft Punk")
    print(f"  {len(view.rows)} results in {time.monotonic() - started:.2f}s")

    track = next(
        (row for row in view.rows if row.title == "Veridis Quo" and row.kind == "song"),
        None,
    )
    if track is None:
        print("ERROR: 'Veridis Quo' was not in the search results.")
        for row in view.rows[:10]:
            print(f"  - {row.title} [{row.kind}] {row.artist}")
        return 1

    result = service.play_row(track, view.rows.index(track))
    print(f"Play row: {result.message} (ok={result.ok})")

    state: PlayerState | None = None
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        state = service.get_state()
        if state.title == "Veridis Quo" and state.artist:
            break
        time.sleep(0.5)

    if state is None:
        print("ERROR: could not read player state.")
        return 1

    print("")
    print("Player state read back from Spotify:")
    print(f"  {'Title:':<16}{state.title or '(none)'}")
    print(f"  {'Artist:':<16}{state.artist or '(none)'}")
    print(f"  {'Document title:':<16}{state.doc_title or '(none)'}")
    print(f"  {'Playing:':<16}{state.playing}")
    print(f"  {'Position:':<16}{state.position_text} / {state.duration_text}")
    print(f"  {'URL:':<16}{state.url}")

    if state.title != "Veridis Quo":
        print(f"ERROR: expected 'Veridis Quo' but the player shows {state.title!r}.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
