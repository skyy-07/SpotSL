"""Unit tests for the platform clipboard helper."""
from __future__ import annotations

import pytest

from spot import clipboard


def test_copy_text_pipes_to_first_available_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clipboard.sys, "platform", "linux")
    monkeypatch.setattr(clipboard.os, "name", "posix")
    monkeypatch.setattr(clipboard, "_is_wsl", lambda: False)
    calls: list[tuple[list[str], bytes]] = []

    def which(name: str) -> str | None:
        return "/usr/bin/wl-copy" if name == "wl-copy" else None

    def runner(cmd: list[str], *, input: bytes, **kwargs: object) -> object:
        calls.append((cmd, input))
        return object()

    ok, message = clipboard.copy_text(
        "https://open.spotify.com/track/abc", which=which, runner=runner
    )
    assert ok is True
    assert "Copied to clipboard" in message
    assert calls == [(["/usr/bin/wl-copy"], b"https://open.spotify.com/track/abc")]


def test_copy_text_falls_back_to_next_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clipboard.sys, "platform", "linux")
    monkeypatch.setattr(clipboard.os, "name", "posix")
    monkeypatch.setattr(clipboard, "_is_wsl", lambda: False)
    calls: list[list[str]] = []

    def which(name: str) -> str | None:
        if name == "wl-copy":
            return "/usr/bin/wl-copy"
        if name == "xclip":
            return "/usr/bin/xclip"
        return None

    def runner(cmd: list[str], *, input: bytes, **kwargs: object) -> object:
        calls.append(cmd)
        if cmd[0].endswith("wl-copy"):
            raise OSError("no Wayland display")
        return object()

    ok, _ = clipboard.copy_text("text", which=which, runner=runner)
    assert ok is True
    assert calls[0] == ["/usr/bin/wl-copy"]
    assert calls[1] == [
        "/usr/bin/xclip",
        "-selection",
        "clipboard",
    ]


def test_copy_text_reports_missing_tools_without_raising() -> None:
    def runner(*args: object, **kwargs: object) -> object:
        raise AssertionError("runner must not be called without a tool")

    ok, message = clipboard.copy_text(
        "text", which=lambda _name: None, runner=runner
    )
    assert ok is False
    assert "no clipboard tool found" in message


def test_copy_text_empty_input() -> None:
    ok, message = clipboard.copy_text("")
    assert ok is False
    assert "Nothing to copy" in message


def test_copy_text_macos_uses_pbcopy(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    monkeypatch.setattr(clipboard.sys, "platform", "darwin")

    def which(name: str) -> str | None:
        return "/usr/bin/pbcopy" if name == "pbcopy" else None

    def runner(cmd: list[str], *, input: bytes, **kwargs: object) -> object:
        calls.append(cmd)
        return object()

    ok, _ = clipboard.copy_text("link", which=which, runner=runner)
    assert ok is True
    assert calls == [["/usr/bin/pbcopy"]]


def test_wsl_clipboard_candidates_use_utf16_and_ps_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clipboard.sys, "platform", "linux")
    monkeypatch.setattr(clipboard.os, "name", "posix")
    monkeypatch.setattr(clipboard, "_is_wsl", lambda: True)
    candidates = {name: (argv, enc) for name, argv, enc in clipboard._candidates()}
    assert candidates["clip.exe"][1] == "utf-16"
    assert "ReadToEnd()" in candidates["powershell.exe"][0][-1]
