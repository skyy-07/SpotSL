"""Best-effort clipboard helper (stdlib-only).

Spotify links are copied by piping text to the platform clipboard tool.  The
helper never raises: when no supported tool is installed it returns a friendly
failure message so the UI can report it in the status line.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from typing import Callable, Sequence


def _is_wsl() -> bool:
    if sys.platform != "linux":
        return False
    try:
        with open("/proc/version", encoding="utf-8", errors="ignore") as fh:
            release = fh.read()
    except OSError:
        release = platform.release()
    return "microsoft" in release.lower()


_PS_CLIPBOARD = (
    "[Console]::InputEncoding=[Text.Encoding]::UTF8; "
    "Set-Clipboard -Value ([Console]::In.ReadToEnd())"
)


def _candidates() -> list[tuple[str, list[str], str]]:
    """Return (binary, argv, encoding) candidates for this platform.

    ``encoding`` is passed to ``subprocess.run(..., input=text.encode(encoding))``.
    Windows' ``clip``/``clip.exe`` expect UTF-16 with BOM for non-ASCII text.
    """
    if sys.platform == "darwin":
        return [("pbcopy", ["pbcopy"], "utf-8")]
    if os.name == "nt":
        return [
            ("powershell", ["powershell", "-NoProfile", "-Command", _PS_CLIPBOARD], "utf-8"),
            ("clip", ["clip"], "utf-16"),
        ]
    tools: list[tuple[str, list[str], str]] = []
    if _is_wsl():
        # clip.exe is on PATH in most WSL distros; PowerShell is a fallback.
        tools.extend(
            [
                ("clip.exe", ["clip.exe"], "utf-16"),
                (
                    "powershell.exe",
                    ["powershell.exe", "-NoProfile", "-Command", _PS_CLIPBOARD],
                    "utf-8",
                ),
            ]
        )
    tools.extend(
        [
            ("wl-copy", ["wl-copy"], "utf-8"),
            ("xclip", ["xclip", "-selection", "clipboard"], "utf-8"),
            ("xsel", ["xsel", "--clipboard", "--input"], "utf-8"),
        ]
    )
    return tools


def copy_text(
    text: str,
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., object] = subprocess.run,
) -> tuple[bool, str]:
    """Copy ``text`` to the system clipboard.

    Returns ``(ok, message)``.  ``which`` and ``runner`` are injectable for
    tests.  No exception escapes this function.
    """
    if not text:
        return False, "Nothing to copy"
    for binary, argv, encoding in _candidates():
        resolved = which(binary)
        if not resolved:
            continue
        cmd = [resolved, *argv[1:]]
        try:
            runner(
                cmd,
                input=text.encode(encoding),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=True,
            )
        except Exception:
            continue
        return True, f"Copied to clipboard: {text}"
    return (
        False,
        "Could not copy: no clipboard tool found (install wl-clipboard, xclip or xsel)",
    )
