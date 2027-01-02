"""Pure tests for terminal-title and desktop-notification helpers."""
from __future__ import annotations

from typing import Any

from spot.awareness import (
    TITLE_RESTORE_SEQ,
    TITLE_SAVE_SEQ,
    TerminalTitle,
    notification_command,
    send_notification,
    terminal_title_text,
    title_escape,
)
from spot.models import PlayerState


def _state(**kwargs: Any) -> PlayerState:
    base = dict(
        logged_in=True,
        title="Veridis Quo",
        artist="Daft Punk",
        playing=True,
        position_text="1:23",
        duration_text="5:45",
    )
    base.update(kwargs)
    return PlayerState(**base)


def test_terminal_title_text_variants() -> None:
    assert terminal_title_text(PlayerState()) == "spot"
    assert terminal_title_text(_state()) == "▶ Veridis Quo — Daft Punk"
    assert terminal_title_text(_state(playing=False)) == "⏸ Veridis Quo — Daft Punk"
    assert terminal_title_text(_state(artist="")) == "▶ Veridis Quo"
    assert (
        terminal_title_text(_state(), include_progress=True)
        == "▶ Veridis Quo — Daft Punk · 1:23 / 5:45"
    )
    # Control characters cannot break out of the OSC title sequence.
    evil = _state(title="Bad\x1b]0;pwn\x07\nTitle", artist="A\tB")
    text = terminal_title_text(evil)
    assert "\x1b" not in text and "\x07" not in text and "\n" not in text
    escaped = title_escape(evil.title)
    assert escaped.count("\x1b") == 1
    assert escaped.startswith("\x1b]2;") and escaped.endswith("\x07")
    assert "pwn" in escaped and "\n" not in escaped
    assert title_escape("hello").startswith("\x1b]2;") and title_escape(
        "hello"
    ).endswith("\x07")


def test_terminal_title_writer_throttles_and_restores() -> None:
    writes: list[str] = []
    now = [100.0]
    title = TerminalTitle(
        writes.append, min_interval=1.0, clock=lambda: now[0]
    )
    title.start()
    assert writes[0] == TITLE_SAVE_SEQ
    assert title.current == "spot"
    assert title.saved is True

    assert title.update("▶ One — A", now=100.0) is True
    count = len(writes)
    # Same title is not rewritten.
    assert title.update("▶ One — A", now=101.5) is False
    # Different title inside the 1s window is skipped, then allowed later.
    assert title.update("▶ Two — B", now=100.4) is False
    assert len(writes) == count
    assert title.update("▶ Two — B", now=101.1) is True
    assert any(TWO in w for w in writes for TWO in ["Two"])

    title.restore()
    assert writes[-1] == TITLE_RESTORE_SEQ
    assert title.restored is True
    # Restoring twice is a no-op; further updates are ignored.
    before = list(writes)
    title.restore()
    title.update("▶ Three — C", force=True)
    assert writes == before


def test_terminal_title_writer_handles_write_errors() -> None:
    def broken(data: str) -> None:
        raise RuntimeError("no tty")

    title = TerminalTitle(broken)
    title.start()
    assert title.active is True
    assert title.update("x", force=True) is False
    title.restore()  # must not raise


def test_notification_command_selection() -> None:
    linux = notification_command(
        "Veridis Quo",
        "Daft Punk",
        platform="linux",
        which=lambda name: "/usr/bin/notify-send" if name == "notify-send" else None,
        env={},
    )
    assert linux is not None
    assert linux.name == "notify-send"
    assert "Veridis Quo" in linux.argv and "Daft Punk" in linux.argv
    missing = notification_command(
        "x", "y", platform="linux", which=lambda _name: None, env={}
    )
    assert missing is None

    mac = notification_command(
        "Song",
        'Artist "Q"',
        platform="darwin",
        which=lambda name: "/usr/bin/osascript" if name == "osascript" else None,
        env={},
    )
    assert mac is not None and mac.name == "osascript"
    script = " ".join(mac.argv)
    assert 'display notification' in script and '\\"Q\\"' in script

    mac_alt = notification_command(
        "Song",
        "Artist",
        platform="darwin",
        which=lambda name: "/opt/terminal-notifier"
        if name == "terminal-notifier"
        else None,
        env={},
    )
    assert mac_alt is not None and mac_alt.name == "terminal-notifier"

    wsl = notification_command(
        "Song",
        "Artist",
        platform="linux",
        which=lambda name: "/mnt/c/wsl-notify-send.exe"
        if name == "wsl-notify-send.exe"
        else None,
        env={"WSL_DISTRO_NAME": "Ubuntu"},
    )
    assert wsl is not None and wsl.name == "wsl-notify-send"


def test_send_notification_never_raises_and_launches_once() -> None:
    calls: list[list[str]] = []

    class FakeProc:
        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(argv: list[str], **kwargs: Any) -> FakeProc:
        calls.append(argv)
        return FakeProc()

    result = send_notification(
        "Song",
        "Artist",
        platform="linux",
        which=lambda name: "/usr/bin/notify-send" if name == "notify-send" else None,
        popen=fake_popen,
        env={},
    )
    assert result.delivered is True
    assert result.notifier == "notify-send"
    assert len(calls) == 1
    assert "Song" in calls[0] and "Artist" in calls[0]

    missing = send_notification(
        "Song", "Artist", platform="linux", which=lambda _name: None, env={}
    )
    assert missing.delivered is False
    assert missing.error == "no notifier found"

    def broken_popen(argv: list[str], **kwargs: Any):
        raise OSError("permission denied")

    failed = send_notification(
        "Song",
        "Artist",
        platform="linux",
        which=lambda name: "/usr/bin/notify-send" if name == "notify-send" else None,
        popen=broken_popen,
        env={},
    )
    assert failed.delivered is False
    assert "permission" in failed.error


def test_notification_and_title_injection_guards() -> None:
    from spot.awareness import sanitize_title

    assert sanitize_title("Song\x9c\x9b31mPWN\x9cTitle") == "Song31mPWNTitle"

    ns = notification_command(
        "--urgency=critical",
        "Artist",
        platform="linux",
        which=lambda name: "/usr/bin/notify-send" if name == "notify-send" else None,
        env={},
    )
    assert ns is not None
    assert ns.argv == ("/usr/bin/notify-send", "-a", "spot", "--", "--urgency=critical", "Artist")

    evil = "x')); $(Start-Process calc); #"
    ps = notification_command(
        evil,
        "Don't Stop",
        platform="linux",
        which=lambda name: "/mnt/c/powershell.exe" if name == "powershell.exe" else None,
        env={"WSL_DISTRO_NAME": "Ubuntu"},
    )
    assert ps is not None
    assert ps.name == "powershell.exe"
    script = ps.argv[3]
    assert evil not in script
    assert "FromBase64String" in script
