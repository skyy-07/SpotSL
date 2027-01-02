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
    assert len(focus_calls) == 1
    assert bridge.evaluated.count(S.KEEPALIVE_JS) == 2


def test_reload_player_calls_page_reload_and_waits_for_player() -> None:
    bridge = FakeBridge()
    service = SpotifyService(bridge)  # type: ignore[arg-type]
    service._connected = True
    result = service.reload_player()
    assert result.ok is True
    assert any(c[1] == "Page.reload" for c in bridge.calls)
    assert S.STATE_JS in bridge.evaluated
