"""Unit tests for the on-disk cover image cache."""
from __future__ import annotations

import hashlib
import os
import urllib.request
from pathlib import Path

import pytest

import spot.cover as cover
from spot.cover import fetch_cover_bytes
from spot.cover_cache import (
    clear_cover_cache,
    cover_cache_dir,
    cover_cache_enabled,
    read_cover_cache,
    write_cover_cache,
)


def _clear_memory() -> None:
    cover._BYTES_CACHE.clear()
    cover._BYTES_CACHE_TOTAL = 0


def test_cache_round_trip_and_atomic_write(tmp_path: Path) -> None:
    url = "https://i.scdn.co/image/cover-cache-a"
    data = b"\x89PNG\r\n\x1a\n" + b"x" * 100
    assert read_cover_cache(url, directory=tmp_path) is None
    assert write_cover_cache(url, data, directory=tmp_path) is True
    assert read_cover_cache(url, directory=tmp_path) == data
    files = list(tmp_path.iterdir())
    assert len(files) == 1
    assert not any(f.name.endswith(".tmp") for f in files)
    # Rewriting updates the same entry without leaving temp files behind.
    assert write_cover_cache(url, data + b"!", directory=tmp_path) is True
    assert read_cover_cache(url, directory=tmp_path) == data + b"!"
    assert len(list(tmp_path.iterdir())) == 1
    assert clear_cover_cache(directory=tmp_path) == 1
    assert read_cover_cache(url, directory=tmp_path) is None


def test_cache_rejects_empty_and_disabled(tmp_path: Path) -> None:
    url = "https://i.scdn.co/image/empty"
    assert write_cover_cache(url, b"", directory=tmp_path) is False
    assert write_cover_cache("", b"data", directory=tmp_path) is False
    assert write_cover_cache(url, b"data", directory=tmp_path, env={"SPOT_COVER_CACHE": "0"}) is False
    write_cover_cache(url, b"data", directory=tmp_path)
    assert read_cover_cache(url, directory=tmp_path, env={"SPOT_COVER_CACHE": "off"}) is None
    assert cover_cache_enabled({"SPOT_COVER_CACHE": "1"}) is True
    assert cover_cache_enabled({"SPOT_COVER_CACHE": "no"}) is False
    # An empty cache file is treated as a miss and removed.
    path = next(tmp_path.iterdir())
    path.write_bytes(b"")
    assert read_cover_cache(url, directory=tmp_path) is None


def test_cache_prunes_by_count_and_size(tmp_path: Path) -> None:
    for i in range(3):
        url = f"https://i.scdn.co/image/prune-{i}"
        write_cover_cache(url, b"x" * 10, directory=tmp_path, max_files=2, max_bytes=1000)
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        path = tmp_path / f"{digest}.img"
        if path.exists():
            # Give deterministic timestamps so pruning order is predictable.
            os.utime(path, (1000 + i, 1000 + i))
    assert len(list(tmp_path.iterdir())) == 2
    # The newest two should remain.
    assert read_cover_cache("https://i.scdn.co/image/prune-0", directory=tmp_path) is None

    size_dir = tmp_path / "size"
    write_cover_cache("https://i.scdn.co/image/s1", b"a" * 8, directory=size_dir, max_bytes=12)
    p1 = next(size_dir.iterdir())
    os.utime(p1, (1000, 1000))
    write_cover_cache("https://i.scdn.co/image/s2", b"b" * 8, directory=size_dir, max_bytes=12)
    files = list(size_dir.iterdir())
    assert len(files) == 1
    assert read_cover_cache("https://i.scdn.co/image/s2", directory=size_dir) is not None


def test_cover_cache_dir_env_and_defaults(tmp_path: Path) -> None:
    assert cover_cache_dir(env={"SPOT_COVER_CACHE_DIR": str(tmp_path / "custom")}) == tmp_path / "custom"
    home = tmp_path / "home"
    assert cover_cache_dir(env={}, platform="linux", home=home) == home / ".cache" / "spot" / "covers"
    assert cover_cache_dir(env={}, platform="darwin", home=home) == (
        home / "Library" / "Caches" / "spot" / "covers"
    )


def test_fetch_cover_bytes_uses_disk_cache_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://i.scdn.co/image/disk-hit"
    payload = b"cached-image-bytes"
    monkeypatch.setenv("SPOT_COVER_CACHE_DIR", str(tmp_path))
    _clear_memory()
    try:
        write_cover_cache(url, payload, directory=tmp_path)

        def fail_urlopen(*args: object, **kwargs: object) -> object:
            raise AssertionError("network should not be touched on a cache hit")

        monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)
        assert fetch_cover_bytes(url) == payload
        # Second read comes from the in-memory cache.
        assert fetch_cover_bytes(url) == payload
    finally:
        _clear_memory()


def test_fetch_cover_bytes_writes_disk_cache_on_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://i.scdn.co/image/disk-miss"
    payload = b"fresh-image-bytes"
    monkeypatch.setenv("SPOT_COVER_CACHE_DIR", str(tmp_path))
    _clear_memory()
    calls: list[str] = []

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
    try:
        assert fetch_cover_bytes(url) == payload
        assert calls == [url]
        assert read_cover_cache(url, directory=tmp_path) == payload
        # Drop memory cache; the next fetch is served from disk with no network.
        _clear_memory()

        def fail_urlopen(*args: object, **kwargs: object) -> object:
            raise AssertionError("network should not be touched on a cache hit")

        monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)
        assert fetch_cover_bytes(url) == payload
    finally:
        _clear_memory()


def test_fetch_cover_bytes_respects_disable_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://i.scdn.co/image/disabled-cache"
    payload = b"bytes"
    monkeypatch.setenv("SPOT_COVER_CACHE_DIR", str(tmp_path))
    _clear_memory()
    try:
        write_cover_cache(url, payload, directory=tmp_path)
        monkeypatch.setenv("SPOT_COVER_CACHE", "0")

        class Offline:
            def __enter__(self) -> "Offline":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, limit: int = -1) -> bytes:
                return b"fresh"

        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Offline())
        assert fetch_cover_bytes(url) == b"fresh"
    finally:
        _clear_memory()


def test_cover_cache_ignores_non_img_files_and_symlinks(tmp_path: Path) -> None:
    unrelated = tmp_path / "keep.txt"
    unrelated.write_bytes(b"important")
    secret = tmp_path.parent / "secret.bin"
    secret.write_bytes(b"secret")
    link = tmp_path / "bad.img"
    link.symlink_to(secret)

    # Clear leaves non-.img files and symlinks untouched.
    assert clear_cover_cache(directory=tmp_path) == 0
    assert unrelated.exists()
    assert link.is_symlink() and secret.exists()

    # read_cover_cache refuses to read through a symlink at the hash path.
    from spot.cover_cache import _cache_file

    url = "https://i.scdn.co/image/symlink-test"
    cache_path = _cache_file(url, tmp_path)
    cache_path.symlink_to(secret)
    assert read_cover_cache(url, directory=tmp_path) is None
