"""Unit tests for cross-platform (WSL + macOS) bridge selection and paths."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

import spot.bridge as bridge_module
from spot.bridge import WindowsBridge, _is_direct_mode


def _load_helper():
    path = Path(__file__).resolve().parent.parent / "windows" / "spot_bridge.py"
    spec = importlib.util.spec_from_file_location("spot_bridge_helper", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_is_direct_mode_platform_and_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPOT_DIRECT_BRIDGE", raising=False)
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)

    monkeypatch.setattr(bridge_module.sys, "platform", "darwin")
    assert _is_direct_mode() is True

    monkeypatch.setattr(bridge_module.sys, "platform", "win32")
    assert _is_direct_mode() is True

    monkeypatch.setattr(bridge_module.sys, "platform", "linux")
    monkeypatch.setattr(bridge_module, "_is_wsl", lambda: False)
    assert _is_direct_mode() is True

    monkeypatch.setattr(bridge_module, "_is_wsl", lambda: True)
    assert _is_direct_mode() is False

    monkeypatch.setenv("SPOT_DIRECT_BRIDGE", "1")
    assert _is_direct_mode() is True
    monkeypatch.setenv("SPOT_DIRECT_BRIDGE", "0")
    monkeypatch.setattr(bridge_module.sys, "platform", "darwin")
    assert _is_direct_mode() is False


def test_deploy_is_noop_in_direct_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPOT_DIRECT_BRIDGE", "1")
    client = WindowsBridge()
    # Would fail on Linux/macOS if it tried to call cmd.exe or wslpath.
    client.deploy()
    assert client._win_dir is None
    assert client._wsl_dir is None


@pytest.mark.skipif(os.name == "nt", reason="Path cannot instantiate PosixPath on Windows")
def test_helper_profile_dir_and_find_brave_macos(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    helper = _load_helper()
    monkeypatch.setattr(helper.os, "name", "posix")
    monkeypatch.setattr(helper.sys, "platform", "darwin")
    monkeypatch.setattr(helper.Path, "home", classmethod(lambda cls: tmp_path))
    assert helper._default_profile_dir() == (
        tmp_path / "Library" / "Application Support" / "spot" / "brave-profile"
    )

    fake_brave = tmp_path / "Applications" / "Brave Browser.app" / "Contents" / "MacOS" / "Brave Browser"
    fake_brave.parent.mkdir(parents=True)
    fake_brave.write_text("#!/bin/sh\n")
    monkeypatch.delenv("SPOT_BRAVE_EXE", raising=False)
    assert helper.find_brave() == fake_brave

    custom = tmp_path / "custom-brave"
    custom.write_text("#!/bin/sh\n")
    monkeypatch.setenv("SPOT_BRAVE_EXE", str(custom))
    assert helper.find_brave() == custom


@pytest.mark.skipif(os.name == "nt", reason="Path cannot instantiate PosixPath on Windows")
def test_helper_find_brave_macos_missing_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    helper = _load_helper()
    monkeypatch.setattr(helper.os, "name", "posix")
    monkeypatch.setattr(helper.sys, "platform", "darwin")
    monkeypatch.setattr(helper.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("SPOT_BRAVE_EXE", raising=False)
    orig_is_file = Path.is_file

    def fake_is_file(self: Path) -> bool:
        if str(self).startswith("/Applications/Brave Browser.app"):
            return False
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", fake_is_file)
    with pytest.raises(helper.BridgeError, match="Brave Browser in /Applications"):
        helper.find_brave()


@pytest.mark.skipif(os.name == "nt", reason="Path cannot instantiate PosixPath on Windows")
def test_helper_linux_profile_dir_and_missing_brave_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    helper = _load_helper()
    monkeypatch.setattr(helper.os, "name", "posix")
    monkeypatch.setattr(helper.sys, "platform", "linux")
    monkeypatch.setattr(helper.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", "")
    assert helper._default_profile_dir() == (
        tmp_path / ".local" / "share" / "spot" / "brave-profile"
    )
    monkeypatch.delenv("SPOT_BRAVE_EXE", raising=False)
    monkeypatch.setattr(helper.shutil, "which", lambda _name: None)
    with pytest.raises(helper.BridgeError, match="brave-browser"):
        helper.find_brave()
