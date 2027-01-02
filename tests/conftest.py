"""Shared pytest fixtures: keep tests away from the user's real spot config/cache."""
from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_user_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Never read a developer's real ~/.config/spot/config.toml during tests.
    monkeypatch.setenv("SPOT_CONFIG", str(tmp_path / "missing-config.toml"))
    # Session restore must not read or write the real user state file.
    monkeypatch.setenv("SPOT_SESSION_FILE", str(tmp_path / "session.json"))
    # Never write cover-cache files into the real user cache directory.
    monkeypatch.setenv("SPOT_COVER_CACHE_DIR", str(tmp_path / "cover-cache"))
    monkeypatch.delenv("SPOT_ANIMATIONS", raising=False)
    monkeypatch.delenv("SPOT_COVER_CACHE", raising=False)
    monkeypatch.delenv("SPOT_COVER_PROTOCOL", raising=False)
    monkeypatch.delenv("SPOT_TERMINAL_TITLE", raising=False)
    monkeypatch.delenv("SPOT_TITLE_PROGRESS", raising=False)
    monkeypatch.delenv("SPOT_NOTIFICATIONS", raising=False)
    # Reset module-level cover/cache defaults mutated by SpotApp.__init__.
    from spot.cover_cache import set_default_cover_cache
    from spot.sixel import set_default_cover_protocol, set_sixel_enabled

    set_default_cover_protocol("outline")
    set_default_cover_cache(True)
    set_sixel_enabled(False)
