"""Unit tests for blocking service helpers using a fake bridge."""
from __future__ import annotations

from typing import Any

from spot import selectors as S
from spot.service import SpotifyService


class FakeBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.evaluated: list[str] = []

    def start(self) -> dict[str, Any]:
        self.calls.append(("start", None))
        return {"ok": True}

    def call(self, method: str, params: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        self.calls.append(("call", method, params))
        return {}

    def evaluate(self, expression: str, **_: Any) -> Any:
        self.evaluated.append(expression)
        if expression == S.STATE_JS:
            return {
                "href": "https://open.spotify.com/",
                "host": "open.spotify.com",
                "path": "/",
                "hasApp": True,
                "hasBar": True,
                "title": "Track",
                "artist": "Artist",
                "playing": True,
            }
        return {"ok": True}


def test_keepalive_enables_focus_emulation_once_and_probes_page() -> None:
    bridge = FakeBridge()
    service = SpotifyService(bridge)  # type: ignore[arg-type]
    assert service.keepalive() is True
    focus_calls = [c for c in bridge.calls if c[1] == "Emulation.setFocusEmulationEnabled"]
    assert len(focus_calls) == 1
    assert focus_calls[0][2] == {"enabled": True}
    assert S.KEEPALIVE_JS in bridge.evaluated
    assert service.keepalive() is True
    focus_calls = [c for c in bridge.calls if c[1] == "Emulation.setFocusEmulationEnabled"]
    # Re-applied on each tick so silent CDP reconnects never drop focus emulation.
    assert len(focus_calls) == 2
    assert bridge.evaluated.count(S.KEEPALIVE_JS) == 2


def test_reload_player_calls_page_reload_and_waits_for_player() -> None:
    bridge = FakeBridge()
    service = SpotifyService(bridge)  # type: ignore[arg-type]
    service._connected = True
    result = service.reload_player()
    assert result.ok is True
    assert any(c[1] == "Page.reload" for c in bridge.calls)
    assert S.STATE_JS in bridge.evaluated


from spot.models import ActionResult, Track  # noqa: E402


class ScriptedBridge:
    def __init__(self, evaluator: Any) -> None:
        self.evaluator = evaluator
        self.calls: list[tuple[str, Any]] = []
        self.evaluated: list[str] = []

    def start(self) -> dict[str, Any]:
        return {"ok": True}

    def call(self, method: str, params: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        self.calls.append((method, params))
        return {}

    def evaluate(self, expression: str, **_: Any) -> Any:
        self.evaluated.append(expression)
        return self.evaluator(expression)


def _logged_in_state(queue_open: bool = True) -> dict[str, Any]:
    return {
        "href": "https://open.spotify.com/",
        "host": "open.spotify.com",
        "path": "/",
        "hasApp": True,
        "hasBar": True,
        "queueOpen": queue_open,
        "title": "Veridis Quo",
        "artist": "Daft Punk",
        "playing": True,
    }


def test_play_next_uses_row_menu_and_reports() -> None:
    track = Track("Instant Crush", "Daft Punk", "/track/instantcrush", "song")
    menu_expr = S.row_menu_js(track.title, track.href, 1)
    click_expr = S.menu_click_js(r"^Play next$")

    def ev(expr: str) -> Any:
        if expr == menu_expr:
            return {"ok": True, "title": track.title}
        if expr == click_expr:
            return {"ok": True, "label": "Play next"}
        if expr == S.CLOSE_MENU_JS:
            return True
        raise AssertionError(f"unexpected JS: {expr[:80]}")

    service = SpotifyService(ScriptedBridge(ev))  # type: ignore[arg-type]
    result = service.play_next(track, 1, "results")
    assert result == ActionResult(True, "Playing next: Instant Crush")


def test_play_next_reports_menu_failure_without_clicking() -> None:
    track = Track("Instant Crush", "Daft Punk", "/track/instantcrush", "song")
    menu_expr = S.row_menu_js(track.title, track.href, 1)

    def ev(expr: str) -> Any:
        if expr == menu_expr:
            return {"ok": False, "reason": "That row is no longer on the page"}
        raise AssertionError(f"unexpected JS: {expr[:80]}")

    service = SpotifyService(ScriptedBridge(ev))  # type: ignore[arg-type]
    result = service.play_next(track, 1, "results")
    assert result.ok is False
    assert "no longer on the page" in result.message


def test_remove_queue_row_removes_and_validates_queue() -> None:
    track = Track("Instant Crush", "Daft Punk", "/track/instantcrush", "song")
    occurrences = {"queue": 0}
    click_expr = S.menu_click_js(
        r"^(Remove from queue|Remove from this queue|Remove from your queue)$"
    )

    def ev(expr: str) -> Any:
        if expr == S.STATE_JS:
            return _logged_in_state(queue_open=True)
        if expr == S.QUEUE_STATE_JS:
            occurrences["queue"] += 1
            if occurrences["queue"] == 1:
                return {
                    "pressed": True,
                    "rows": [
                        {"title": "Veridis Quo", "artist": "Daft Punk"},
                        {"title": "Instant Crush", "artist": "Daft Punk"},
                    ],
                }
            return {
                "pressed": True,
                "rows": [{"title": "Veridis Quo", "artist": "Daft Punk"}],
            }
        if expr == S.queue_menu_js(track.title, track.artist, 1):
            return {"ok": True, "title": track.title}
        if expr == click_expr:
            return {"ok": True, "label": "Remove from queue"}
        if expr == S.CLOSE_MENU_JS:
            return True
        raise AssertionError(f"unexpected JS: {expr[:80]}")

    service = SpotifyService(ScriptedBridge(ev))  # type: ignore[arg-type]
    result = service.remove_queue_row(track, 1)
    assert result == ActionResult(True, "Removed Instant Crush from the queue")
    assert occurrences["queue"] >= 2


def test_move_queue_row_validates_reorder_and_boundary() -> None:
    track = Track("Instant Crush", "Daft Punk", "/track/instantcrush", "song")
    snapshots = {"queue": 0}
    move_expr = S.queue_move_row_js(track.title, track.artist, 1, -1)

    def ev(expr: str) -> Any:
        if expr == S.STATE_JS:
            return _logged_in_state(queue_open=True)
        if expr == S.QUEUE_STATE_JS:
            snapshots["queue"] += 1
            if snapshots["queue"] == 1:
                return {
                    "pressed": True,
                    "rows": [
                        {"title": "Veridis Quo", "artist": "Daft Punk"},
                        {"title": "Instant Crush", "artist": "Daft Punk"},
                    ],
                }
            return {
                "pressed": True,
                "rows": [
                    {"title": "Instant Crush", "artist": "Daft Punk"},
                    {"title": "Veridis Quo", "artist": "Daft Punk"},
                ],
            }
        if expr == move_expr:
            return {"ok": True, "from": 1, "to": 0}
        raise AssertionError(f"unexpected JS: {expr[:80]}")

    service = SpotifyService(ScriptedBridge(ev))  # type: ignore[arg-type]
    result = service.move_queue_row(track, 1, -1)
    assert result == ActionResult(True, "Moved Instant Crush up in the queue")

    # Boundary errors from the page are surfaced without waiting for reorder.
    boundary = S.queue_move_row_js(track.title, track.artist, 0, -1)

    def ev_boundary(expr: str) -> Any:
        if expr == S.STATE_JS:
            return _logged_in_state(queue_open=True)
        if expr == S.QUEUE_STATE_JS:
            return {
                "pressed": True,
                "rows": [{"title": "Instant Crush", "artist": "Daft Punk"}],
            }
        if expr == boundary:
            return {"ok": False, "reason": "That queue row cannot be moved further"}
        raise AssertionError(f"unexpected JS: {expr[:80]}")

    service2 = SpotifyService(ScriptedBridge(ev_boundary))  # type: ignore[arg-type]
    result2 = service2.move_queue_row(track, 0, -1)
    assert result2.ok is False
    assert "cannot be moved further" in result2.message


def test_menu_click_js_exact_and_prefer_last() -> None:
    js = S.menu_click_js("", exact="Play next", prefer_last=True)
    assert 'const exact = "Play next";' in js
    assert "if (true) visible.reverse();" in js
    assert "exact !== null ? label === exact : re.test(label)" in js


def test_reload_player_returns_early_on_login_page() -> None:
    bridge = ScriptedBridge(
        lambda expr: {"host": "accounts.spotify.com", "path": "/", "hasBar": False}
        if expr == S.STATE_JS
        else {}
    )
    service = SpotifyService(bridge)  # type: ignore[arg-type]
    result = service.reload_player()
    assert result.ok is True
    assert "login" in result.message.lower()
