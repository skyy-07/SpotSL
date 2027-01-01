"""Transport for the Brave CDP bridge (WSL→Windows or direct macOS).

On WSL, Windows Brave listens on 127.0.0.1:9222 inside Windows, so the Linux
process runs the stdlib-only helper under Windows Python and exchanges JSON
lines over stdin/stdout (deployed to %LOCALAPPDATA%\\spot\\spot_bridge.py).

On macOS (or when ``SPOT_DIRECT_BRIDGE=1`` is set), there is no WSL boundary,
so the exact same helper runs directly under the local Python interpreter.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_SOURCE = REPO_ROOT / "windows" / "spot_bridge.py"


def _is_wsl() -> bool:
    """Return True when running inside WSL (Linux with Windows interop)."""
    if sys.platform != "linux":
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    return "microsoft" in platform.release().lower()


def _is_direct_mode() -> bool:
    """Return True when the bridge should run directly under local Python.

    Defaults to direct mode on macOS, native Linux, and native Windows.
    Uses WSL→Windows interop only when running inside WSL.
    """
    override = os.environ.get("SPOT_DIRECT_BRIDGE", "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    return not _is_wsl()


class BridgeError(RuntimeError):
    """Raised when the Windows-side bridge cannot complete a request."""


def _run_checked(args: list[str], **kwargs: Any) -> str:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=15, **kwargs)
    except FileNotFoundError as exc:
        raise BridgeError(f"Required Windows interop command not found: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BridgeError(f"Command timed out: {' '.join(args)}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise BridgeError(detail or f"Command failed: {' '.join(args)}")
    return proc.stdout


def _windows_local_appdata_wsl() -> Path:
    """Return the WSL path for the Windows user's Local AppData folder."""
    raw = _run_checked(["cmd.exe", "/c", "echo", "%LOCALAPPDATA%"]).strip().splitlines()
    win_path = raw[0].strip() if raw else ""
    if not win_path or "%LOCALAPPDATA%" in win_path:
        raise BridgeError("Could not resolve the Windows LocalAppData folder.")
    wsl_path = _run_checked(["wslpath", "-u", win_path]).strip()
    return Path(wsl_path)


def _windows_local_appdata() -> str:
    raw = _run_checked(["cmd.exe", "/c", "echo", "%LOCALAPPDATA%"]).strip().splitlines()
    win_path = raw[0].strip() if raw else ""
    if not win_path or "%LOCALAPPDATA%" in win_path:
        raise BridgeError("Could not resolve the Windows LocalAppData folder.")
    return win_path


def _windows_python() -> str:
    override = os.environ.get("SPOT_WIN_PYTHON")
    if override:
        return override
    candidates = [shutil.which("python.exe"), "/mnt/c/Program Files/Python313/python.exe"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            try:
                probe = subprocess.run(
                    [candidate, "--version"], capture_output=True, text=True, timeout=10
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if probe.returncode == 0 and "Python 3" in (probe.stdout + probe.stderr):
                return candidate
    raise BridgeError(
        "Windows Python 3 was not found. Install Python for Windows from python.org "
        "(with the 'Add python.exe to PATH' option), then try again."
    )


class WindowsBridge:
    """Thread-safe JSON-line client for windows/spot_bridge.py."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 0
        self._win_dir: str | None = None
        self._wsl_dir: Path | None = None

    # -- process lifecycle -----------------------------------------------------
    def deploy(self) -> None:
        """Copy the helper to Windows LocalAppData if changed (no-op on macOS)."""
        if not BRIDGE_SOURCE.is_file():
            raise BridgeError(f"Bridge helper is missing: {BRIDGE_SOURCE}")
        if _is_direct_mode():
            return
        win_dir = _windows_local_appdata()
        wsl_dir = _windows_local_appdata_wsl() / "spot"
        wsl_dir.mkdir(parents=True, exist_ok=True)
        target = wsl_dir / "spot_bridge.py"
        source_bytes = BRIDGE_SOURCE.read_bytes()
        if not target.exists() or target.read_bytes() != source_bytes:
            tmp = target.with_suffix(".py.tmp")
            tmp.write_bytes(source_bytes)
            os.replace(tmp, target)
        self._win_dir = win_dir
        self._wsl_dir = wsl_dir

    def _ensure_process(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._proc = None
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        if _is_direct_mode():
            if not BRIDGE_SOURCE.is_file():
                raise BridgeError(f"Bridge helper is missing: {BRIDGE_SOURCE}")
            try:
                self._proc = subprocess.Popen(
                    [sys.executable, str(BRIDGE_SOURCE)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                )
            except OSError as exc:
                raise BridgeError(f"Could not start the local Brave bridge: {exc}") from exc
            return self._proc
        if self._win_dir is None or self._wsl_dir is None:
            self.deploy()
        assert self._win_dir is not None and self._wsl_dir is not None
        win_python = _windows_python()
        bridge_win_path = self._win_dir.rstrip("\\") + "\\spot\\spot_bridge.py"
        try:
            self._proc = subprocess.Popen(
                [win_python, bridge_win_path],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(self._wsl_dir),
                env=env,
            )
        except OSError as exc:
            raise BridgeError(f"Could not start the Windows bridge: {exc}") from exc
        return self._proc

    def _dead_process_message(self) -> str:
        detail = ""
        if self._proc is not None:
            try:
                detail = (self._proc.stderr.read() if self._proc.stderr else "").strip()
            except Exception:
                detail = ""
        return f"Windows bridge exited unexpectedly. {detail}".strip()

    def request(self, cmd: str, *, timeout: float = 45.0, **payload: Any) -> Any:
        """Send one command and wait for its result."""
        with self._lock:
            proc = self._ensure_process()
            self._next_id += 1
            request_id = self._next_id
            message = {"id": request_id, "cmd": cmd, **payload}
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                self._proc = None
                raise BridgeError(self._dead_process_message()) from exc

            line = proc.stdout.readline() if proc.stdout is not None else ""
            if not line:
                self._proc = None
                raise BridgeError(self._dead_process_message())
            try:
                response = json.loads(line)
            except json.JSONDecodeError as exc:
                raise BridgeError(f"Invalid response from Windows bridge: {line[:200]!r}") from exc
            if not response.get("ok"):
                raise BridgeError(response.get("error") or "Unknown bridge error")
            return response.get("result")

    # -- high-level commands ---------------------------------------------------
    def start(self) -> dict[str, Any]:
        """Launch Brave if needed and focus the Spotify Web Player tab."""
        return self.request("start", timeout=45.0)

    def evaluate(self, expression: str, *, timeout: float = 35.0) -> Any:
        """Run JavaScript in the Spotify tab and return its value."""
        result = self.request("eval", expression=expression, timeout=timeout)
        if result.get("exception"):
            raise BridgeError(f"Page script error: {result['exception']}")
        return result.get("value")

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 35.0) -> dict[str, Any]:
        """Call any CDP method on the Spotify page target."""
        return self.request("cdp", method=method, params=params or {}, timeout=timeout)

    def targets(self) -> list[dict[str, Any]]:
        return self.request("targets").get("targets", [])

    def close(self) -> None:
        """Terminate the helper process (Brave itself keeps running)."""
        with self._lock:
            proc, self._proc = self._proc, None
            if proc is None:
                return
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
