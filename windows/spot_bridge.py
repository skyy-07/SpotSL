#!/usr/bin/env python3
"""Tiny Windows-side CDP bridge for spot.

Runs under the Windows Python interpreter and talks to Brave on
127.0.0.1:9222.  The WSL side sends newline-delimited JSON requests on stdin
and receives newline-delimited JSON responses on stdout.  This keeps the
DevTools port bound to Windows localhost: WSL never needs to reach it over
the network.

Only the Python standard library is used.  No cookies, passwords or browser
profile files are ever read or forwarded by this helper.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

def _default_profile_dir() -> Path:
    if os.name == "nt":
        local_appdata = Path(
            os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        )
        return local_appdata / "spot" / "brave-profile"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "spot" / "brave-profile"
    xdg = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return xdg / "spot" / "brave-profile"


DEBUG_HOST = "127.0.0.1"
DEBUG_PORT = int(os.environ.get("SPOT_CDP_PORT", "9222"))
SPOTIFY_URL = os.environ.get("SPOT_URL", "https://open.spotify.com/")
PROFILE_DIR = Path(os.environ.get("SPOT_PROFILE_DIR", str(_default_profile_dir())))
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 64 * 1024 * 1024

# Never use a system proxy for localhost calls.
_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class BridgeError(Exception):
    pass


def log(message: str) -> None:
    """Diagnostics go to stderr only; stdout is reserved for JSON."""
    try:
        sys.stderr.write(f"[spot-bridge] {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


def find_brave() -> Path:
    candidates: list[Path] = []
    if os.environ.get("SPOT_BRAVE_EXE"):
        candidates.append(Path(os.environ["SPOT_BRAVE_EXE"]))
    if sys.platform == "darwin":
        candidates.extend(
            [
                Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
                Path.home() / "Applications" / "Brave Browser.app" / "Contents" / "MacOS" / "Brave Browser",
            ]
        )
    elif os.name == "nt":
        for root in (
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            r"C:\Program Files",
            r"C:\Program Files (x86)",
        ):
            if root:
                candidates.append(
                    Path(root) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"
                )
        candidates.append(
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "BraveSoftware"
            / "Brave-Browser"
            / "Application"
            / "brave.exe"
        )
    else:
        for name in ("brave-browser", "brave"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    if sys.platform == "darwin":
        raise BridgeError(
            "Brave was not found. Install Brave Browser in /Applications or set "
            "SPOT_BRAVE_EXE to the Brave Browser executable."
        )
    if os.name != "nt":
        raise BridgeError(
            "Brave was not found. Install Brave ('brave-browser' or 'brave') or set "
            "SPOT_BRAVE_EXE to the Brave executable."
        )
    raise BridgeError(
        "Brave was not found. Install Brave for Windows or set SPOT_BRAVE_EXE to brave.exe."
    )


def http_json(method: str, path: str, timeout: float = 2.0):
    url = f"http://{DEBUG_HOST}:{DEBUG_PORT}{path}"
    req = urllib.request.Request(url, method=method)
    with _HTTP.open(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")
    return json.loads(body)


def debug_version():
    try:
        data = http_json("GET", "/json/version", timeout=1.5)
    except Exception:
        return None
    if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
        return data
    return None


def list_targets():
    return http_json("GET", "/json/list", timeout=2.0)


def spotify_targets():
    """Spotify tabs, preferring the Web Player over the accounts login page."""
    pages = [t for t in list_targets() if t.get("type") == "page"]
    player = [t for t in pages if "open.spotify.com" in (t.get("url") or "")]
    accounts = [t for t in pages if "accounts.spotify.com" in (t.get("url") or "")]
    return player + accounts


class WebSocket:
    """Minimal RFC 6455 client for ws://127.0.0.1 CDP endpoints."""

    def __init__(self, url: str, timeout: float = 30.0):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "ws":
            raise BridgeError(f"Unsupported DevTools URL scheme: {parsed.scheme}")
        host = DEBUG_HOST
        port = parsed.port or DEBUG_PORT
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self.sock = socket.create_connection((host, port), timeout=5.0)
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self.sock.sendall(request.encode("ascii"))

        while b"\r\n\r\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("DevTools closed the connection during handshake")
            self.buf += chunk
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        lines = head.decode("iso-8859-1").split("\r\n")
        if not lines or " 101 " not in f" {lines[0]} ":
            raise ConnectionError(f"DevTools refused WebSocket handshake: {lines[0] if lines else '?'}")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise ConnectionError("DevTools WebSocket handshake checksum mismatch")
        self.settimeout(timeout)

    def settimeout(self, timeout: float) -> None:
        self.sock.settimeout(max(0.05, timeout))

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

    def _read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, min(n - len(self.buf), 262144)))
            if not chunk:
                raise ConnectionError("DevTools connection closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        if n:
            masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            self.sock.sendall(bytes(header) + masked)
        else:
            self.sock.sendall(bytes(header))

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def _read_frame(self):
        b1, b2 = self._read_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._read_exact(8))[0]
        if length > MAX_FRAME:
            raise ConnectionError("DevTools frame is too large")
        mask = self._read_exact(4) if masked else None
        payload = self._read_exact(length)
        if mask:
            payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        return fin, opcode, payload

    def recv_text(self) -> str:
        fragments = bytearray()
        started = False
        while True:
            fin, opcode, payload = self._read_frame()
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise ConnectionError("DevTools closed the WebSocket")
            if opcode in (0x1, 0x2):
                fragments = bytearray(payload)
                started = True
            elif opcode == 0x0 and started:
                fragments += payload
            else:
                continue
            if fin:
                return fragments.decode("utf-8")


class Bridge:
    def __init__(self) -> None:
        self.ws: WebSocket | None = None
        self.target: dict | None = None
        self.next_id = 0

    # -- connection management -------------------------------------------------
    def disconnect(self) -> None:
        if self.ws is not None:
            self.ws.close()
        self.ws = None
        self.target = None

    def ensure_brave(self) -> dict:
        version = debug_version()
        if version:
            return {"version": version, "launched": False}

        brave = find_brave()
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        args = [
            str(brave),
            f"--remote-debugging-port={DEBUG_PORT}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={PROFILE_DIR}",
            "--no-first-run",
            "--no-default-browser-check",
            "--autoplay-policy=no-user-gesture-required",
            SPOTIFY_URL,
        ]
        creationflags = 0
        popen_kwargs: dict = {}
        if os.name == "nt":
            creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        log(f"launching Brave ({brave}) with profile {PROFILE_DIR}")
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creationflags,
            **popen_kwargs,
        )
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            version = debug_version()
            if version:
                return {"version": version, "launched": True}
            time.sleep(0.25)
        raise BridgeError(
            f"Brave did not open remote debugging on 127.0.0.1:{DEBUG_PORT} within 25 seconds. "
            "Check that no other program is using that port."
        )

    def open_spotify_tab(self) -> dict:
        path = "/json/new?" + urllib.parse.quote(SPOTIFY_URL, safe="")
        return http_json("PUT", path, timeout=5.0)

    def find_target(self, create_tab: bool = True, wait: float = 8.0) -> dict:
        deadline = time.monotonic() + wait
        created = False
        while True:
            found = spotify_targets()
            if found:
                # Prefer a real web player page over any blank about:blank tab.
                return found[0]
            if create_tab and not created:
                try:
                    self.open_spotify_tab()
                except Exception as exc:
                    log(f"could not open a Spotify tab yet: {exc}")
                created = True
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        raise BridgeError("No open.spotify.com tab was found in the spot Brave window.")

    def ensure_connected(self, create_tab: bool = True) -> None:
        if self.ws is not None and self.target is not None:
            return
        if debug_version() is None:
            self.ensure_brave()
        target = self.find_target(create_tab=create_tab)
        ws_url = target.get("webSocketDebuggerUrl")
        if not ws_url:
            raise BridgeError("Spotify tab has no webSocketDebuggerUrl; is Brave still running?")
        self.ws = WebSocket(ws_url, timeout=30.0)
        self.target = target

    # -- CDP -------------------------------------------------------------------
    def call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        self.ensure_connected()
        assert self.ws is not None
        self.next_id += 1
        request_id = self.next_id
        message = {"id": request_id, "method": method, "params": params or {}}
        try:
            self.ws.send_text(json.dumps(message, ensure_ascii=False))
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{method} timed out after {timeout:.0f}s")
                self.ws.settimeout(remaining)
                raw = self.ws.recv_text()
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if data.get("id") == request_id:
                    return data
                # Events and responses to older/timed-out requests are ignored.
        except (OSError, ConnectionError, TimeoutError) as exc:
            self.disconnect()
            if isinstance(exc, TimeoutError):
                raise BridgeError(str(exc)) from exc
            raise BridgeError(f"Lost connection to the Spotify tab: {exc}") from exc

    def evaluate(self, expression: str, timeout: float = 30.0) -> dict:
        response = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": True,
                "returnByValue": True,
                "userGesture": True,
            },
            timeout=timeout,
        )
        if "error" in response:
            err = response["error"]
            raise BridgeError(f"CDP error: {err.get('message', err)}")
        result = response.get("result", {})
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            exc = details.get("exception") or {}
            text = exc.get("description") or details.get("text") or "JavaScript error"
            return {"exception": str(text), "value": None}
        remote = result.get("result", {})
        if remote.get("type") == "undefined":
            value = None
        elif "value" in remote:
            value = remote["value"]
        elif "unserializableValue" in remote:
            value = remote["unserializableValue"]
        else:
            value = None
        return {"value": value, "type": remote.get("type")}

    # -- command dispatch ------------------------------------------------------
    def handle(self, request: dict) -> dict:
        command = request.get("cmd")
        if command == "ping":
            return {"pong": True}
        if command == "start":
            info = self.ensure_brave()
            target = self.find_target(create_tab=True)
            self.disconnect()
            self.ensure_connected(create_tab=True)
            return {
                **info,
                "port": DEBUG_PORT,
                "profile": str(PROFILE_DIR),
                "target": {
                    "id": (self.target or {}).get("id"),
                    "title": (self.target or {}).get("title"),
                    "url": (self.target or {}).get("url"),
                },
            }
        if command == "targets":
            return {"targets": [{"id": t.get("id"), "title": t.get("title"), "url": t.get("url"), "type": t.get("type")} for t in list_targets()]}
        if command == "eval":
            expression = request.get("expression")
            if not isinstance(expression, str):
                raise BridgeError("eval needs an 'expression' string")
            timeout = float(request.get("timeout", 30.0))
            return self.evaluate(expression, timeout=timeout)
        if command == "cdp":
            method = request.get("method")
            if not isinstance(method, str):
                raise BridgeError("cdp needs a 'method' string")
            return self.call(method, request.get("params") or {}, timeout=float(request.get("timeout", 30.0)))
        if command == "reconnect":
            self.disconnect()
            self.ensure_connected(create_tab=True)
            return {"target": {"id": self.target.get("id"), "url": self.target.get("url")}}
        raise BridgeError(f"Unknown bridge command: {command!r}")


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.write("")
    except Exception:
        pass
    bridge = Bridge()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        request_id = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise BridgeError("Request must be a JSON object")
            request_id = request.get("id")
            response = {"id": request_id, "ok": True, "result": bridge.handle(request)}
        except Exception as exc:  # keep serving after bad requests
            response = {"id": request_id, "ok": False, "error": str(exc)}
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    bridge.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
