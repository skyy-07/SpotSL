"""Track-change awareness helpers: terminal title and desktop notifications.

Pure, Textual-free helpers keep platform/escape/argument construction easy to
unit-test.  Both features are best-effort: a missing notifier or terminal
that ignores title escapes must never raise or block the UI.
"""
from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

# xterm title stack: CSI 22;0t pushes icon+window title, CSI 23;0t pops it.
TITLE_SAVE_SEQ = "\x1b[22;0t"
TITLE_RESTORE_SEQ = "\x1b[23;0t"
TITLE_MIN_INTERVAL = 1.0


def sanitize_title(text: str) -> str:
    """Remove control characters (including ESC/BEL and C1 controls) from a title fragment."""
    cleaned = "".join(
        " " if ch in "\r\n\t" else ch
        for ch in (text or "")
        if ch >= " " and not ("\x7f" <= ch <= "\x9f")
    )
    return " ".join(cleaned.split())


def terminal_title_text(
    state: Any, *, include_progress: bool = False
) -> str:
    """Format the terminal title for a :class:`spot.models.PlayerState`."""
    if state is None or not getattr(state, "has_track", False):
        return "spot"
    title = sanitize_title(getattr(state, "title", ""))
    artist = sanitize_title(getattr(state, "artist", ""))
    if not title:
        return "spot"
    symbol = "▶" if getattr(state, "playing", False) else "⏸"
    text = f"{symbol} {title}"
    if artist:
        text += f" — {artist}"
    if include_progress:
        pos = sanitize_title(getattr(state, "position_text", "") or "")
        dur = sanitize_title(getattr(state, "duration_text", "") or "")
        if pos and dur and dur != "0:00":
            text += f" · {pos} / {dur}"
    return text


def title_escape(title: str) -> str:
    """OSC 2 sequence that sets the terminal window title."""
    return f"\x1b]2;{sanitize_title(title)}\x07"


class TerminalTitle:
    """Throttled terminal-title writer with save/restore support."""

    def __init__(
        self,
        write: Callable[[str], None],
        *,
        min_interval: float = TITLE_MIN_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._write = write
        self._min_interval = min_interval
        self._clock = clock
        self.active = False
        self.saved = False
        self.restored = False
        self.current = ""
        self.last_write_at: float | None = None
        self.write_count = 0

    def _emit(self, data: str) -> bool:
        try:
            self._write(data)
        except Exception:
            return False
        return True

    def start(self) -> None:
        """Push the previous title and show ``spot`` until a track is known."""
        if self.active:
            return
        self.active = True
        self.restored = False
        if self._emit(TITLE_SAVE_SEQ):
            self.saved = True
        # The placeholder title should not throttle the first real track.
        if self._emit(title_escape("spot")):
            self.current = "spot"
            self.write_count += 1
        self.last_write_at = None

    def update(
        self, title: str, *, now: float | None = None, force: bool = False
    ) -> bool:
        """Set ``title``, at most once per interval unless ``force``."""
        if not self.active or self.restored:
            return False
        text = sanitize_title(title) or "spot"
        current_time = self._clock() if now is None else now
        if text == self.current and not force:
            return False
        if (
            not force
            and self.last_write_at is not None
            and current_time - self.last_write_at < self._min_interval
        ):
            return False
        if not self._emit(title_escape(text)):
            return False
        self.current = text
        self.last_write_at = current_time
        self.write_count += 1
        return True

    def restore(self) -> None:
        """Pop the saved title (or fall back to ``spot``) exactly once."""
        if not self.active or self.restored:
            return
        self.restored = True
        self.active = False
        if self.saved:
            if self._emit(TITLE_RESTORE_SEQ):
                self.current = ""
                return
        if self._emit(title_escape("spot")):
            self.current = "spot"


def is_wsl(env: Mapping[str, str] | None = None) -> bool:
    if sys.platform != "linux":
        return False
    environ = os.environ if env is None else env
    if environ.get("WSL_DISTRO_NAME") or environ.get("WSL_INTEROP"):
        return True
    try:
        release = Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8")
    except OSError:
        return False
    return "microsoft" in release.lower() or "wsl" in release.lower()


def _applescript_string(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def notification_message(title: str, artist: str) -> tuple[str, str]:
    """Return sanitized ``(title, artist/body)`` notification strings."""
    clean_title = sanitize_title(title) or "Now playing"
    clean_artist = sanitize_title(artist) or "Spotify"
    return clean_title, clean_artist


@dataclass(frozen=True)
class Notifier:
    name: str
    argv: tuple[str, ...]


def notification_command(
    title: str,
    artist: str,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> Notifier | None:
    """Pick the first available platform notifier and build its argv."""
    lookup = shutil.which if which is None else which
    plat = platform if platform is not None else sys.platform
    clean_title, clean_artist = notification_message(title, artist)
    message = f"{clean_title} — {clean_artist}"

    def first_available(candidates: Sequence[str]) -> str | None:
        for candidate in candidates:
            try:
                found = lookup(candidate)
            except Exception:
                found = None
            if found:
                return found
        return None

    if plat == "darwin":
        exe = first_available(("terminal-notifier", "osascript"))
        if exe:
            name = Path(exe).name.lower()
            if name == "osascript":
                script = (
                    f'display notification "{_applescript_string(message)}" '
                    'with title "spot"'
                )
                return Notifier("osascript", (exe, "-e", script))
            return Notifier("terminal-notifier", (exe, "-title", "spot", "-message", message))
        return None

    environ = os.environ if env is None else env
    if plat == "linux":
        use_wsl = (
            bool(environ.get("WSL_DISTRO_NAME") or environ.get("WSL_INTEROP"))
            if platform is not None
            else is_wsl(environ)
        )
    else:
        use_wsl = False
    if use_wsl:
        exe = first_available(("wsl-notify-send.exe", "notify-send", "powershell.exe"))
    else:
        exe = first_available(("notify-send",))
    if not exe:
        return None
    name = Path(exe).name.lower()
    if name == "notify-send":
        return Notifier("notify-send", (exe, "-a", "spot", "--", clean_title, clean_artist))
    if name == "powershell.exe":
        # Pass UTF-8 base64 so track metadata can never break out of PowerShell quoting.
        b64_title = base64.b64encode(clean_title.encode("utf-8")).decode("ascii")
        b64_artist = base64.b64encode(clean_artist.encode("utf-8")).decode("ascii")
        script = (
            "[Windows.UI.Notifications.ToastNotificationManager, "
            "Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
            "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
            "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
            "$nodes = $xml.GetElementsByTagName('text'); "
            f"$t = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64_title}')); "
            f"$a = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64_artist}')); "
            "$nodes.Item(0).AppendChild($xml.CreateTextNode($t)) | Out-Null; "
            "$nodes.Item(1).AppendChild($xml.CreateTextNode($a)) | Out-Null; "
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('spot').Show($toast)"
        )
        return Notifier("powershell.exe", (exe, "-NoProfile", "-Command", script))
    return Notifier("wsl-notify-send", (exe, "--appID", "spot", message))


@dataclass(frozen=True)
class NotifyResult:
    delivered: bool
    notifier: str = ""
    error: str = ""


def send_notification(
    title: str,
    artist: str,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
    popen: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> NotifyResult:
    """Launch the desktop notifier without blocking or raising.

    ``delivered`` means the notifier process was started successfully; a
    missing binary reports ``error="no notifier found"``.
    """
    notifier = notification_command(title, artist, platform=platform, which=which, env=env)
    if notifier is None:
        return NotifyResult(False, "", "no notifier found")
    runner = subprocess.Popen if popen is None else popen
    try:
        proc = runner(
            list(notifier.argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except Exception as exc:
        return NotifyResult(False, notifier.name, str(exc) or exc.__class__.__name__)

    def reap() -> None:
        try:
            wait = getattr(proc, "wait", None)
            if callable(wait):
                wait()
        except Exception:
            pass

    try:
        threading.Thread(target=reap, daemon=True).start()
    except Exception:
        pass
    return NotifyResult(True, notifier.name)
