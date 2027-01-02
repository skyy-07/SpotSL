"""Synchronous Spotify controller built on the Windows CDP bridge.

Every method is blocking (it talks to Windows over a pipe), so the Textual UI
calls these methods from worker threads via ``asyncio.to_thread``.
"""
from __future__ import annotations

import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import unquote, urlsplit

from . import selectors as S
from .bridge import BridgeError, WindowsBridge
from .models import ActionResult, LibraryItem, PlayerState, QueueState, Track, ViewState
from .parse import clamp, format_ms, parse_library, parse_queue, parse_rows, parse_state


class SpotifyError(RuntimeError):
    """User-facing error from a page interaction."""


class SpotifyService:
    def __init__(self, bridge: WindowsBridge | None = None) -> None:
        self.bridge = bridge or WindowsBridge()
        self._connected = False
        self._control_lock = threading.RLock()
        self._log: Callable[[str], None] | None = None

    # -- transport lifecycle ---------------------------------------------------
    def connect(self) -> dict[str, Any]:
        """Launch/focus the dedicated Brave window and connect to the player."""
        info = self.bridge.start()
        self._connected = True
        return info

    def _ensure(self) -> None:
        if not self._connected:
            self.connect()

    def _eval(self, js: str) -> Any:
        self._ensure()
        return self.bridge.evaluate(js)

    def keepalive(self) -> bool:
        """Keep a backgrounded Web Player tab active so auto-advance keeps working.

        Re-enables Chromium focus emulation on each keepalive tick so silent
        CDP reconnects or Brave restarts never permanently drop it.
        """
        try:
            self._ensure()
        except Exception:
            return False
        try:
            self.bridge.call(
                "Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=5.0
            )
        except Exception:
            pass
        try:
            self._eval(S.KEEPALIVE_JS)
            return True
        except Exception:
            return False

    def reload_player(self) -> ActionResult:
        """Reload the Spotify tab to recover from DOM desync / stale state."""
        with self._control_lock:
            try:
                self._ensure()
                self.bridge.call("Page.reload", {"ignoreCache": True}, timeout=20.0)
            except Exception as exc:
                return ActionResult(False, f"Could not refresh the Web Player: {exc}")
            # Page.reload returns before the new document is ready; give the
            # old context a moment, then wait for the logged-in player again.
            time.sleep(0.5)
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    raw = self._eval(S.STATE_JS)
                    state = parse_state(raw)
                except Exception:
                    raw = None
                    state = None
                if isinstance(state, PlayerState) and state.logged_in:
                    return ActionResult(True, "Web Player refreshed")
                if isinstance(raw, dict) and (
                    "accounts.spotify.com" in str(raw.get("host") or "")
                    or "/login" in str(raw.get("path") or "")
                ):
                    return ActionResult(True, "Web Player reloaded — waiting for Spotify login")
                time.sleep(0.3)
            return ActionResult(False, "Web Player did not finish reloading")

    @staticmethod
    def _wait_for(predicate: Callable[[], Any], timeout: float, interval: float = 0.25) -> Any:
        deadline = time.monotonic() + timeout
        last: Any = None
        while True:
            last = predicate()
            if last:
                return last
            if time.monotonic() >= deadline:
                return last
            time.sleep(interval)

    # -- state -----------------------------------------------------------------
    def get_state(self) -> PlayerState:
        raw = self._eval(S.STATE_JS)
        return parse_state(raw)

    def get_library(self) -> list[LibraryItem]:
        raw = self._eval(S.LIBRARY_JS)
        return parse_library(raw)

    def get_queue(self) -> QueueState:
        raw = self._eval(S.QUEUE_STATE_JS)
        is_open, rows = parse_queue(raw)
        # Spotify keeps the hidden queue panel in the DOM; only trust its rows
        # while the panel is actually open.
        return QueueState(open=is_open, rows=rows if is_open else [])

    def get_rows(self) -> list[Track]:
        raw = self._eval(S.ROWS_JS)
        return parse_rows(raw)

    def set_queue_open(self, wanted: bool) -> bool:
        """Show or hide Spotify's own Queue side panel (our queue panel mirrors it)."""
        with self._control_lock:
            state = self.get_state()
            if not state.logged_in:
                return False
            if state.queue_open == wanted:
                return True
            result = self._eval(S.CLICK_QUEUE_BUTTON_JS)
            if not isinstance(result, dict) or not result.get("ok"):
                return False
            changed = self._wait_for(
                lambda: (lambda s: s if s.queue_open == wanted else None)(self.get_state()),
                2.5,
                0.15,
            )
            return isinstance(changed, PlayerState)

    # -- navigation / views ----------------------------------------------------
    def _navigate(self, url: str, timeout: float = 16.0) -> None:
        response = self.bridge.call("Page.navigate", {"url": url})
        if isinstance(response, dict) and response.get("error"):
            message = response["error"].get("message", response["error"])
            raise SpotifyError(f"Could not open page: {message}")
        wanted_path = unquote(urlsplit(url).path)
        deadline = time.monotonic() + timeout
        while True:
            try:
                loc = self._eval(S.LOCATION_JS)
            except BridgeError:
                loc = None
            if (
                isinstance(loc, dict)
                and loc.get("host") == "open.spotify.com"
                and unquote(str(loc.get("path") or "")) == wanted_path
                and loc.get("readyState") in ("interactive", "complete")
            ):
                return
            if time.monotonic() >= deadline:
                raise SpotifyError(f"Timed out loading {url}")
            time.sleep(0.25)

    def _wait_search_rows(self, timeout: float = 11.0) -> list[Track]:
        deadline = time.monotonic() + timeout
        while True:
            try:
                rows = self.get_rows()
            except BridgeError:
                rows = []
            if rows:
                return rows
            try:
                ready = self._eval(S.PAGE_READY_JS)
            except BridgeError:
                ready = None
            if isinstance(ready, dict):
                if ready.get("host") != "open.spotify.com":
                    return []
                text = str(ready.get("mainText") or "")
                if re.search(r"no results|didn't find|nothing found", text, re.I):
                    return []
            if time.monotonic() >= deadline:
                return []
            time.sleep(0.3)

    def search(self, query: str) -> ViewState:
        q = query.strip()
        if not q:
            raise SpotifyError("Type something to search for.")
        url = S.search_url(q)
        self._navigate(url)
        rows = self._wait_search_rows()
        if rows:
            # Let Spotify finish painting the first batch of results.
            time.sleep(0.35)
            try:
                fresh = self.get_rows()
                if fresh:
                    rows = fresh
            except BridgeError:
                pass
        subtitle = f"“{q}” · {len(rows)} result{'s' if len(rows) != 1 else ''}" if rows else f"“{q}” · no results found"
        return ViewState(title="Search results", subtitle=subtitle, rows=rows, source="search", href=url)

    def _wait_main_ready(self, timeout: float = 9.0) -> None:
        deadline = time.monotonic() + timeout
        time.sleep(0.35)
        while True:
            try:
                rows = self.get_rows()
                heading = self._eval(S.PAGE_HEADING_JS)
            except BridgeError:
                rows, heading = [], ""
            if rows or heading:
                time.sleep(0.35)
                return
            if time.monotonic() >= deadline:
                return
            time.sleep(0.3)

    def _force_frame(self) -> None:
        """Make Chromium paint one frame.

        Spotify's long tracklists are windowed lists driven by
        IntersectionObserver.  If Brave is occluded/backgrounded those callbacks
        can stall until a frame is produced; a tiny JPEG screenshot reliably
        forces one.
        """
        try:
            self.bridge.call("Page.captureScreenshot", {"format": "jpeg", "quality": 5}, timeout=20.0)
        except Exception:
            pass

    def _collect_playlist_rows(self) -> list[Track]:
        """Collect every track row, stepping through virtualized list windows."""
        merged: list[Track] = []
        seen: set[str] = set()

        def merge(rows: list[Track]) -> None:
            for row in rows:
                key = (row.href or "").lower() + "|" + row.title
                if key in seen:
                    continue
                seen.add(key)
                merged.append(row)

        merge(self.get_rows())
        info = self._eval(S.SCROLL_STATE_JS)
        if not isinstance(info, dict) or not info.get("found"):
            return merged
        expected = info.get("expected")
        if isinstance(expected, int) and expected > 0 and len(merged) >= expected:
            return merged[:600]
        top = float(info.get("top") or 0)
        sh = float(info.get("sh") or 0)
        ch = float(info.get("ch") or 1)
        if sh - ch <= top + 5:
            return merged[:600]

        # Walk down the scroll container.  Each step is followed by a forced
        # frame so windowed lists render the next slice of rows.
        for _ in range(12):
            info = self._eval(S.SCROLL_STATE_JS)
            if not isinstance(info, dict) or not info.get("found"):
                break
            top = float(info.get("top") or 0)
            sh = float(info.get("sh") or 0)
            ch = float(info.get("ch") or 1)
            expected = info.get("expected")
            if isinstance(expected, int) and expected > 0 and len(merged) >= expected:
                break
            if top + ch >= sh - 6:
                break
            nxt = int(min(sh - ch, top + max(ch * 0.8, 150)))
            if nxt <= top + 4:
                break
            try:
                self._eval(S.scroll_to_js(nxt))
            except BridgeError:
                break
            self._force_frame()
            time.sleep(0.3)
            try:
                merge(self.get_rows())
            except BridgeError:
                pass
            if len(merged) >= 600:
                break

        # Return the Spotify page to the top and leave the top rows rendered.
        try:
            self._eval(S.scroll_to_js(0))
            self._force_frame()
            time.sleep(0.2)
        except BridgeError:
            pass
        return merged[:600]

    def open_library_item(self, item: LibraryItem) -> ViewState:
        loc = self._eval(S.LOCATION_JS)
        before_path = str((loc or {}).get("path") or "")
        result = self._eval(S.library_click_js(item.title, item.meta))
        if not isinstance(result, dict) or not result.get("ok"):
            reason = result.get("reason") if isinstance(result, dict) else None
            raise SpotifyError(reason or "Could not open that library item")

        changed = self._wait_for(
            lambda: str((self._eval(S.LOCATION_JS) or {}).get("path") or "") != before_path,
            4.0,
            0.2,
        )
        if changed:
            self._wait_main_ready()
        else:
            time.sleep(0.5)

        rows = self._collect_playlist_rows()
        heading = ""
        try:
            heading = str(self._eval(S.PAGE_HEADING_JS) or "").strip()
        except BridgeError:
            heading = ""
        title = heading or item.title
        subtitle = item.meta
        if rows and not any(k in subtitle.lower() for k in ("song", "track", "episode")):
            subtitle = f"{subtitle} · {len(rows)} tracks".strip(" ·")
        return ViewState(title=title, subtitle=subtitle, rows=rows, source="playlist", href=str((self._eval(S.LOCATION_JS) or {}).get("href") or ""))

    def open_href(self, href: str, fallback_title: str = "", fallback_subtitle: str = "") -> ViewState:
        url = S.page_url(href)
        self._navigate(url)
        self._wait_main_ready()
        rows = self._collect_playlist_rows()
        try:
            heading = str(self._eval(S.PAGE_HEADING_JS) or "").strip()
        except BridgeError:
            heading = ""
        title = heading or fallback_title or "Spotify"
        subtitle = fallback_subtitle or "Spotify"
        if rows:
            subtitle = f"{subtitle} · {len(rows)} tracks"
        return ViewState(title=title, subtitle=subtitle, rows=rows, source="playlist", href=url)

    # -- playing rows ----------------------------------------------------------
    _ROW_MISSING = "That row is no longer on the page"

    def _click_play_row(self, track: Track, index: int | None) -> dict[str, Any]:
        """Click play on a row, scrolling virtualized tracklists if needed."""
        result = self._eval(S.play_row_js(track.title, track.href, index))
        if not isinstance(result, dict) or result.get("ok") or result.get("reason") != self._ROW_MISSING:
            return result if isinstance(result, dict) else {"ok": False}

        info = self._eval(S.SCROLL_STATE_JS)
        if not isinstance(info, dict) or not info.get("found"):
            return result
        if float(info.get("sh") or 0) <= float(info.get("ch") or 1) + 5:
            return result
        try:
            self._eval(S.scroll_to_js(0))
            self._force_frame()
            time.sleep(0.2)
        except BridgeError:
            return result
        for _ in range(12):
            result = self._eval(S.play_row_js(track.title, track.href, index))
            if not isinstance(result, dict) or result.get("ok") or result.get("reason") != self._ROW_MISSING:
                break
            info = self._eval(S.SCROLL_STATE_JS)
            if not isinstance(info, dict) or not info.get("found"):
                break
            top = float(info.get("top") or 0)
            sh = float(info.get("sh") or 0)
            ch = float(info.get("ch") or 1)
            if top + ch >= sh - 6:
                break
            nxt = int(min(sh - ch, top + max(ch * 0.8, 150)))
            if nxt <= top + 4:
                break
            self._eval(S.scroll_to_js(nxt))
            self._force_frame()
            time.sleep(0.25)
        try:
            self._eval(S.scroll_to_js(0))
            self._force_frame()
            time.sleep(0.15)
        except BridgeError:
            pass
        return result

    def play_row(self, track: Track, index: int | None = None) -> ActionResult:
        result = self._click_play_row(track, index)
        if not isinstance(result, dict) or not result.get("ok"):
            reason = result.get("reason") if isinstance(result, dict) else None
            if reason == self._ROW_MISSING:
                reason = "That track is not available in the current view"
            return ActionResult(False, reason or f"Could not play {track.title}")
        message = f"Playing {track.title}"
        if track.artist:
            message += f" — {track.artist}"
        return ActionResult(True, message)

    # -- transport controls ----------------------------------------------------
    def play_pause(self) -> ActionResult:
        with self._control_lock:
            before = self.get_state()
            result = self._eval(S.click_testid_js("control-button-playpause"))
            if not isinstance(result, dict) or not result.get("ok"):
                reason = result.get("reason") if isinstance(result, dict) else None
                return ActionResult(False, self._friendly_reason(reason, "Play/pause"))

            def changed() -> PlayerState | None:
                try:
                    state = self.get_state()
                except BridgeError:
                    return None
                return state if state.playing != before.playing else None

            after = self._wait_for(changed, 2.2, 0.2)
            if not isinstance(after, PlayerState):
                after = self.get_state()
                if after.playing == before.playing:
                    return ActionResult(False, "Spotify did not respond to play/pause")
            return ActionResult(True, "Playing" if after.playing else "Paused")

    def next_track(self) -> ActionResult:
        result = self._eval(S.click_testid_js("control-button-skip-forward"))
        if not isinstance(result, dict) or not result.get("ok"):
            reason = result.get("reason") if isinstance(result, dict) else None
            return ActionResult(False, self._friendly_reason(reason, "Next track"))
        return ActionResult(True, "Next track")

    def previous_track(self) -> ActionResult:
        result = self._eval(S.click_testid_js("control-button-skip-back"))
        if not isinstance(result, dict) or not result.get("ok"):
            reason = result.get("reason") if isinstance(result, dict) else None
            return ActionResult(False, self._friendly_reason(reason, "Previous track"))
        return ActionResult(True, "Previous track")

    def toggle_mute(self) -> ActionResult:
        with self._control_lock:
            before = self.get_state()
            result = self._eval(S.click_testid_js("volume-bar-toggle-mute-button"))
            if not isinstance(result, dict) or not result.get("ok"):
                reason = result.get("reason") if isinstance(result, dict) else None
                return ActionResult(False, self._friendly_reason(reason, "Mute"))
            after = self._wait_for(
                lambda: (lambda s: s if s.muted != before.muted else None)(self.get_state()),
                1.8,
                0.2,
            )
            if not isinstance(after, PlayerState):
                after = self.get_state()
                if after.muted == before.muted:
                    return ActionResult(False, "Spotify did not respond to mute")
            return ActionResult(True, "Muted" if after.muted else "Unmuted")

    def seek_ratio(self, ratio: float) -> ActionResult:
        with self._control_lock:
            state = self.get_state()
            if not state.seekable or state.duration_ms <= 0:
                return ActionResult(False, "Seeking is not available right now")
            ratio = clamp(ratio)
            result = self._eval(S.progress_click_js(ratio))
            if not isinstance(result, dict) or not result.get("ok"):
                reason = result.get("reason") if isinstance(result, dict) else None
                return ActionResult(False, reason or "Seeking is not available right now")
            target_ms = int(ratio * state.duration_ms)
            time.sleep(0.3)
            after = self.get_state()
            if after.seekable and abs(after.position_ms - target_ms) > max(3500, 0.04 * state.duration_ms):
                return ActionResult(False, f"Spotify did not seek (still at {after.position_text})")
            return ActionResult(True, f"Seeked to {format_ms(target_ms)}")

    def seek_by(self, seconds: float) -> ActionResult:
        with self._control_lock:
            state = self.get_state()
            if not state.seekable or state.duration_ms <= 0:
                return ActionResult(False, "Seeking is not available right now")
            target_ms = clamp(state.position_ms + seconds * 1000.0, 0.0, float(state.duration_ms))
            return self.seek_ratio(target_ms / state.duration_ms)

    def set_volume(self, ratio: float) -> ActionResult:
        with self._control_lock:
            state = self.get_state()
            if not state.volume_available:
                return ActionResult(False, "Volume control is not available right now")
            ratio = clamp(ratio)
            result = self._eval(S.volume_click_js(ratio))
            if not isinstance(result, dict) or not result.get("ok"):
                reason = result.get("reason") if isinstance(result, dict) else None
                return ActionResult(False, reason or "Volume control is not available right now")
            time.sleep(0.3)
            after = self.get_state()
            actual = ratio if after.volume is None else after.volume
            message = f"Volume {int(round(actual * 100))}%"
            if after.muted:
                message += " (muted)"
            return ActionResult(True, message)

    def adjust_volume(self, delta: float) -> ActionResult:
        with self._control_lock:
            state = self.get_state()
            if not state.volume_available or state.volume is None:
                return ActionResult(False, "Volume control is not available right now")
            base = 0.0 if state.muted else state.volume
            # Spotify's volume bar resolves in 10% steps.
            target = round(clamp(base + delta) * 10) / 10.0
            if abs(target - base) < 0.001:
                target = round(clamp(base + delta) * 10) / 10.0
            return self.set_volume(target)

    # -- toggles ---------------------------------------------------------------
    def cycle_repeat(self) -> ActionResult:
        with self._control_lock:
            before = self.get_state()
            if not before.repeat_available:
                return ActionResult(False, "Repeat is not available for the current playback")
            result = self._eval(S.click_testid_js("control-button-repeat"))
            if not isinstance(result, dict) or not result.get("ok"):
                reason = result.get("reason") if isinstance(result, dict) else None
                return ActionResult(False, self._friendly_reason(reason, "Repeat"))
            after: PlayerState | None = None
            for _ in range(8):
                time.sleep(0.25)
                current = self.get_state()
                if current.repeat_mode != before.repeat_mode:
                    after = current
                    break
            if after is None:
                return ActionResult(False, "Spotify did not change repeat")
            labels = {"off": "Repeat off", "all": "Repeat all", "one": "Repeat one"}
            return ActionResult(True, labels.get(after.repeat_mode, "Repeat changed"))

    def toggle_shuffle(self) -> ActionResult:
        with self._control_lock:
            before = self.get_state()
            if not before.shuffle_available:
                return ActionResult(False, "Shuffle is not available for the current playback")
            want_on = not before.shuffle_on
            current = before
            for _ in range(6):
                result = self._eval(S.SHUFFLE_BUTTON_CLICK_JS)
                if not isinstance(result, dict) or not result.get("ok"):
                    reason = result.get("reason") if isinstance(result, dict) else None
                    return ActionResult(False, self._friendly_reason(reason, "Shuffle"))
                time.sleep(0.75)
                current = self.get_state()
                if current.shuffle_on == want_on:
                    break
                if not current.shuffle_available:
                    break
            if current.shuffle_on != want_on:
                return ActionResult(
                    False,
                    f"Spotify did not switch shuffle {'on' if want_on else 'off'} "
                    f"(state: {current.shuffle_label or current.shuffle_mode})",
                )
            if not want_on:
                return ActionResult(True, "Shuffle off")
            return ActionResult(True, "Smart Shuffle on" if current.shuffle_mode == "smart" else "Shuffle on")

    def toggle_like(self) -> ActionResult:
        """Toggle the currently playing track's Liked Songs state.

        Spotify's player-bar heart stops toggling after a like in this build, so
        this uses the first queue row's context menu, which was verified to work
        both ways.  The queue panel is restored to its previous state.
        """
        with self._control_lock:
            state = self.get_state()
            if not state.logged_in:
                return ActionResult(False, "Not logged in")
            if not state.has_track:
                return ActionResult(False, "No track is playing")
            opened_by_us = False
            clicked: dict[str, Any] | None = None
            try:
                if not state.queue_open:
                    open_result = self._eval(S.CLICK_QUEUE_BUTTON_JS)
                    if not isinstance(open_result, dict) or not open_result.get("ok"):
                        return ActionResult(False, "Could not open Spotify's queue panel")
                    opened_by_us = True
                    qstate = self._wait_for(
                        lambda: (lambda q: q if q and q.open and q.rows else None)(self.get_queue()),
                        3.5,
                        0.2,
                    )
                    if not isinstance(qstate, QueueState):
                        return ActionResult(False, "Spotify's queue panel did not open")

                more = self._eval(S.queue_first_more_js())
                if not isinstance(more, dict) or not more.get("ok"):
                    reason = more.get("reason") if isinstance(more, dict) else None
                    return ActionResult(False, reason or "Could not open the now-playing track menu")

                last_reason = "Spotify did not show the track menu"
                deadline = time.monotonic() + 3.5
                while time.monotonic() <= deadline:
                    result = self._eval(S.menu_liked_js())
                    if isinstance(result, dict):
                        if result.get("ok"):
                            clicked = result
                            break
                        if not result.get("pending"):
                            last_reason = str(result.get("reason") or last_reason)
                            break
                    time.sleep(0.2)
                if clicked is None:
                    return ActionResult(False, last_reason)
                time.sleep(0.7)
                if clicked.get("action") == "removed":
                    return ActionResult(True, "Removed from Liked Songs")
                return ActionResult(True, "Added to Liked Songs")
            finally:
                if opened_by_us:
                    try:
                        if clicked is None:
                            self._eval(S.CLOSE_MENU_JS)
                        self._eval(S.CLICK_QUEUE_BUTTON_JS)
                        self._wait_for(
                            lambda: not (lambda q: q.open if q else True)(self.get_queue()),
                            1.8,
                            0.15,
                        )
                    except Exception:
                        pass

    # -- row context actions ---------------------------------------------------
    def _close_menu(self) -> None:
        try:
            self._eval(S.CLOSE_MENU_JS)
        except Exception:
            pass

    @contextmanager
    def _queue_for_source(self, source: str) -> Iterator[bool]:
        """Ensure Spotify's Queue panel is open while operating on a queue row."""
        if source != "queue":
            yield True
            return
        ok, opened_by_us = self._ensure_queue_open()
        try:
            yield ok
        finally:
            if opened_by_us:
                try:
                    self.set_queue_open(False)
                except Exception:
                    pass

    def _open_context_menu(
        self, track: Track, index: int | None, source: str
    ) -> dict[str, Any]:
        try:
            if source == "queue":
                raw = self._eval(S.queue_menu_js(track.title, track.artist, index))
            else:
                raw = self._eval(S.row_menu_js(track.title, track.href, index))
        except BridgeError as exc:
            return {"ok": False, "reason": str(exc)}
        if not isinstance(raw, dict):
            return {"ok": False, "reason": "Could not open the track menu"}
        return raw

    def _pick_menu_item(
        self,
        pattern: str,
        *,
        exact: str | None = None,
        prefer_last: bool = False,
        timeout: float = 3.5,
        missing: str = "Spotify did not offer that action",
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_reason = missing
        while True:
            try:
                raw = self._eval(
                    S.menu_click_js(pattern, exact=exact, prefer_last=prefer_last)
                )
            except BridgeError as exc:
                raw = None
                last_reason = str(exc)
            if isinstance(raw, dict):
                if raw.get("ok"):
                    return raw
                if raw.get("pending") is False:
                    return {"ok": False, "reason": str(raw.get("reason") or missing)}
                if raw.get("reason"):
                    last_reason = str(raw.get("reason"))
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        if last_reason.startswith("Waiting"):
            last_reason = missing
        return {"ok": False, "reason": last_reason}

    def _simple_menu_action(
        self,
        track: Track,
        index: int | None,
        source: str,
        pattern: str,
        success: str,
        missing: str,
    ) -> ActionResult:
        with self._control_lock, self._queue_for_source(source) as q_ok:
            if not q_ok:
                return ActionResult(False, "Could not open Spotify's queue panel")
            opened = self._open_context_menu(track, index, source)
            if not opened.get("ok"):
                return ActionResult(
                    False,
                    str(
                        opened.get("reason")
                        or f"Could not open the menu for {track.title}"
                    ),
                )
            try:
                picked = self._pick_menu_item(pattern, missing=missing)
                if not picked.get("ok"):
                    return ActionResult(False, str(picked.get("reason") or missing))
                return ActionResult(True, success.format(title=track.title))
            finally:
                self._close_menu()

    def play_next(
        self, track: Track, index: int | None = None, source: str = "results"
    ) -> ActionResult:
        return self._simple_menu_action(
            track,
            index,
            source,
            r"^Play next$",
            "Playing next: {title}",
            "Spotify did not offer Play next for that row",
        )

    def add_to_queue(
        self, track: Track, index: int | None = None, source: str = "results"
    ) -> ActionResult:
        return self._simple_menu_action(
            track,
            index,
            source,
            r"^Add to queue$",
            "Added to queue: {title}",
            "Spotify did not offer Add to queue for that row",
        )

    def toggle_row_like(
        self, track: Track, index: int | None = None, source: str = "results"
    ) -> ActionResult:
        with self._control_lock, self._queue_for_source(source) as q_ok:
            if not q_ok:
                return ActionResult(False, "Could not open Spotify's queue panel")
            opened = self._open_context_menu(track, index, source)
            if not opened.get("ok"):
                return ActionResult(
                    False,
                    str(
                        opened.get("reason")
                        or f"Could not open the menu for {track.title}"
                    ),
                )
            try:
                picked = self._pick_menu_item(
                    r"^(Add to|Remove from) Liked Songs$",
                    missing="Spotify did not offer a Liked Songs action for that row",
                )
                if not picked.get("ok"):
                    return ActionResult(
                        False,
                        str(
                            picked.get("reason")
                            or "Spotify did not offer a Liked Songs action for that row"
                        ),
                    )
                label = str(picked.get("label") or "")
                if label.lower().startswith("remove"):
                    return ActionResult(
                        True, f"Removed {track.title} from Liked Songs"
                    )
                return ActionResult(True, f"Added {track.title} to Liked Songs")
            finally:
                self._close_menu()

    def add_to_playlist(
        self,
        track: Track,
        playlist_title: str,
        index: int | None = None,
        source: str = "results",
    ) -> ActionResult:
        name = playlist_title.strip()
        if not name:
            return ActionResult(False, "Choose a playlist first")
        with self._control_lock, self._queue_for_source(source) as q_ok:
            if not q_ok:
                return ActionResult(False, "Could not open Spotify's queue panel")
            opened = self._open_context_menu(track, index, source)
            if not opened.get("ok"):
                return ActionResult(
                    False,
                    str(
                        opened.get("reason")
                        or f"Could not open the menu for {track.title}"
                    ),
                )
            try:
                # Hovering "Add to playlist" normally opens a submenu.  If the
                # hover does not reveal it, click the item once as a fallback.
                try:
                    self._eval(S.menu_hover_js(r"^Add to playlist$"))
                except BridgeError:
                    pass
                picked = self._pick_menu_item(
                    "", exact=name, prefer_last=True, timeout=1.2, missing=""
                )
                if not picked.get("ok"):
                    try:
                        self._eval(S.menu_click_js(r"^Add to playlist\b"))
                    except BridgeError:
                        pass
                    picked = self._pick_menu_item(
                        "",
                        exact=name,
                        prefer_last=True,
                        timeout=2.8,
                        missing=f"Spotify did not offer playlist “{name}” for that row",
                    )
                if not picked.get("ok"):
                    return ActionResult(
                        False,
                        str(
                            picked.get("reason")
                            or f"Spotify did not offer playlist “{name}” for that row"
                        ),
                    )
                return ActionResult(True, f"Added {track.title} to {name}")
            finally:
                self._close_menu()

    def open_related(
        self,
        track: Track,
        target: str,
        index: int | None = None,
        source: str = "results",
    ) -> ViewState:
        """Use a row's context menu to open its album or artist page."""
        label = target.strip().lower()
        if label not in ("album", "artist"):
            raise SpotifyError("Unknown related page")
        pattern = r"^Go to album$" if label == "album" else r"^Go to artist$"
        with self._control_lock, self._queue_for_source(source) as q_ok:
            if not q_ok:
                raise SpotifyError("Could not open Spotify's queue panel")
            try:
                before = str((self._eval(S.LOCATION_JS) or {}).get("path") or "")
            except BridgeError:
                before = ""
            opened = self._open_context_menu(track, index, source)
            if not opened.get("ok"):
                raise SpotifyError(
                    str(
                        opened.get("reason")
                        or f"Could not open the menu for {track.title}"
                    )
                )
            try:
                picked = self._pick_menu_item(
                    pattern,
                    missing=f"Spotify did not offer Go to {label} for that row",
                )
                if not picked.get("ok"):
                    raise SpotifyError(
                        str(
                            picked.get("reason")
                            or f"Spotify did not offer Go to {label} for that row"
                        )
                    )
            finally:
                self._close_menu()
            def path_changed() -> bool:
                try:
                    return str((self._eval(S.LOCATION_JS) or {}).get("path") or "") != before
                except BridgeError:
                    return False

            changed = self._wait_for(path_changed, 5.0, 0.2)
            if not changed:
                raise SpotifyError(f"Spotify did not open the {label} page")
            self._wait_main_ready()
            rows = self._collect_playlist_rows()
            href = ""
            heading = ""
            try:
                loc = self._eval(S.LOCATION_JS) or {}
                href = str(loc.get("href") or "")
                heading = str(self._eval(S.PAGE_HEADING_JS) or "").strip()
            except BridgeError:
                pass
            title = heading or f"{track.title} — {label.title()}"
            subtitle = (
                f"{label.title()} · {len(rows)} tracks" if rows else label.title()
            )
            return ViewState(
                title=title,
                subtitle=subtitle,
                rows=rows,
                source="playlist",
                href=href,
            )

    # -- queue row actions -----------------------------------------------------
    def _ensure_queue_open(self) -> tuple[bool, bool]:
        state = self.get_state()
        if state.queue_open:
            return True, False
        if not self.set_queue_open(True):
            return False, False
        return True, True

    def _queue_snapshot(self) -> list[tuple[str, str]]:
        return [(row.title, row.artist) for row in self.get_queue().rows]

    def remove_queue_row(
        self, track: Track, index: int | None = None
    ) -> ActionResult:
        with self._control_lock:
            state = self.get_state()
            if not state.logged_in:
                return ActionResult(False, "Not logged in")
            ok, opened_by_us = self._ensure_queue_open()
            if not ok:
                return ActionResult(False, "Could not open Spotify's queue panel")
            try:
                try:
                    before = self._queue_snapshot()
                except Exception as exc:
                    return ActionResult(
                        False, f"Could not read Spotify's queue: {exc}"
                    )
                opened = self._open_context_menu(track, index, "queue")
                if not opened.get("ok"):
                    return ActionResult(
                        False,
                        str(
                            opened.get("reason")
                            or "Could not open that queue row's menu"
                        ),
                    )
                try:
                    picked = self._pick_menu_item(
                        r"^(Remove from queue|Remove from this queue|Remove from your queue)$",
                        missing="Spotify did not offer to remove that queue row",
                    )
                    if not picked.get("ok"):
                        return ActionResult(
                            False,
                            str(
                                picked.get("reason")
                                or "Spotify did not offer to remove that queue row"
                            ),
                        )
                finally:
                    self._close_menu()

                def removed() -> bool | None:
                    try:
                        rows = self._queue_snapshot()
                    except Exception:
                        return None
                    if len(rows) < len(before):
                        return True
                    still_there = any(
                        title == track.title
                        and (not track.artist or artist == track.artist)
                        for title, artist in rows
                    )
                    if before and not still_there:
                        return True
                    return None

                if not self._wait_for(removed, 3.0, 0.2):
                    return ActionResult(False, "Spotify did not remove that queue row")
                return ActionResult(True, f"Removed {track.title} from the queue")
            finally:
                if opened_by_us:
                    try:
                        self.set_queue_open(False)
                    except Exception:
                        pass

    def move_queue_row(
        self, track: Track, index: int | None, delta: int
    ) -> ActionResult:
        if not delta:
            return ActionResult(False, "That queue row is already in place")
        with self._control_lock:
            state = self.get_state()
            if not state.logged_in:
                return ActionResult(False, "Not logged in")
            ok, opened_by_us = self._ensure_queue_open()
            if not ok:
                return ActionResult(False, "Could not open Spotify's queue panel")
            try:
                try:
                    before = self._queue_snapshot()
                except Exception as exc:
                    return ActionResult(
                        False, f"Could not read Spotify's queue: {exc}"
                    )
                raw = self._eval(
                    S.queue_move_row_js(track.title, track.artist, index, delta)
                )
                if not isinstance(raw, dict) or not raw.get("ok"):
                    reason = raw.get("reason") if isinstance(raw, dict) else None
                    return ActionResult(
                        False, str(reason or "Could not move that queue row")
                    )

                def moved() -> list[tuple[str, str]] | None:
                    try:
                        after = self._queue_snapshot()
                    except Exception:
                        return None
                    if after == before or len(after) != len(before):
                        return None
                    return after

                after = self._wait_for(moved, 2.5, 0.2)
                if not isinstance(after, list):
                    return ActionResult(
                        False,
                        "Spotify did not reorder the queue (the Web Player did not accept the drag)",
                    )
                direction = "up" if delta < 0 else "down"
                return ActionResult(
                    True, f"Moved {track.title} {direction} in the queue"
                )
            finally:
                if opened_by_us:
                    try:
                        self.set_queue_open(False)
                    except Exception:
                        pass

    @staticmethod
    def _friendly_reason(reason: str | None, action: str) -> str:
        if not reason or reason == "Control is disabled":
            return f"{action} is not available right now"
        if reason == "Control not found on the page":
            return f"{action} is not available right now"
        return reason
