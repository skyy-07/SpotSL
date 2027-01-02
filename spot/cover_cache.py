"""Small on-disk LRU cache for Spotify cover images.

The cover bytes are immutable per CDN URL, so caching them locally avoids a
network round-trip when replaying tracks or restarting spot.  The default
outline/Braille cover rendering still works offline from the track metadata,
but the cache hardens the opt-in ``halfblock`` and ``sixel`` paths too.

Environment overrides:
    ``SPOT_COVER_CACHE=0``          disable the disk cache
    ``SPOT_COVER_CACHE_DIR=/path``  use a custom cache directory
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import time
from pathlib import Path
from typing import Mapping

from .config import cache_dir

MAX_CACHE_FILES = 200
MAX_CACHE_BYTES = 40 * 1024 * 1024
_DEFAULT_COVER_CACHE: bool = True


def set_default_cover_cache(enabled: bool) -> None:
    """Set the config-file default; ``SPOT_COVER_CACHE`` still wins."""
    global _DEFAULT_COVER_CACHE
    _DEFAULT_COVER_CACHE = bool(enabled)


def cover_cache_enabled(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    raw = environ.get("SPOT_COVER_CACHE", "").strip().lower()
    if raw:
        return raw not in ("0", "false", "no", "off")
    return _DEFAULT_COVER_CACHE


def cover_cache_dir(
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    environ = os.environ if env is None else env
    override = environ.get("SPOT_COVER_CACHE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return cache_dir(env=environ, platform=platform, home=home) / "covers"


def _cache_file(url: str, directory: Path) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return directory / f"{digest}.img"


def _is_cache_entry(entry: Path) -> bool:
    return entry.name.endswith(".img") and not entry.is_symlink() and entry.is_file()


def _prune(directory: Path, *, max_files: int, max_bytes: int) -> None:
    try:
        candidates = list(directory.iterdir())
    except OSError:
        return
    entries: list[tuple[Path, os.stat_result]] = []
    for entry in candidates:
        if not _is_cache_entry(entry):
            continue
        try:
            entries.append((entry, entry.stat()))
        except OSError:
            continue
    total = sum(stat.st_size for _, stat in entries)
    entries.sort(key=lambda item: getattr(item[1], "st_mtime", 0.0))
    while entries and (len(entries) > max_files or total > max_bytes):
        entry, stat = entries.pop(0)
        try:
            entry.unlink()
            total -= stat.st_size
        except OSError:
            pass


def read_cover_cache(
    url: str,
    *,
    directory: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> bytes | None:
    if not url or not cover_cache_enabled(env):
        return None
    root = directory if directory is not None else cover_cache_dir(env=env)
    path = _cache_file(url, root)
    if path.is_symlink():
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not data:
        try:
            path.unlink()
        except OSError:
            pass
        return None
    try:
        os.utime(path, None)
    except OSError:
        pass
    return data


def write_cover_cache(
    url: str,
    data: bytes,
    *,
    directory: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_files: int = MAX_CACHE_FILES,
    max_bytes: int = MAX_CACHE_BYTES,
) -> bool:
    if not url or not data or not cover_cache_enabled(env):
        return False
    root = directory if directory is not None else cover_cache_dir(env=env)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    path = _cache_file(url, root)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=root, prefix="cover-", suffix=".tmp", delete=False
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
        os.replace(tmp_path, path)
        tmp_path = None
        os.utime(path, None)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return False
    _prune(root, max_files=max_files, max_bytes=max_bytes)
    return True


def clear_cover_cache(
    *, directory: Path | None = None, env: Mapping[str, str] | None = None
) -> int:
    """Remove cached cover files and return how many were deleted."""
    root = directory if directory is not None else cover_cache_dir(env=env)
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if _is_cache_entry(entry):
            try:
                entry.unlink()
                removed += 1
            except OSError:
                pass
    return removed
