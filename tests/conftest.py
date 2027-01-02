"""Shared pytest fixtures: keep tests away from the user's real spot config/cache."""
from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_user_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Never read a developer's real ~/.config/spot/config.toml during tests.
    monkeypatch.setenv("SPOT_CONFIG", str(tmp_path / "missing-config.toml"))
    # Never write cover-cache files into the real user cache directory.
    monkeypatch.setenv("SPOT_COVER_CACHE_DIR", str(tmp_path / "cover-cache"))
    monkeypatch.delenv("SPOT_ANIMATIONS", raising=False)
    monkeypatch.delenv("SPOT_COVER_CACHE", raising=False)
