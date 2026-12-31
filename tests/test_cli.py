"""CLI entry-point tests for the ``spot`` command."""
from __future__ import annotations

import pytest

from spot.app import main


def test_cli_help_exits_without_starting_tui(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    output = capsys.readouterr().out
    assert "usage: spot" in output
    assert "Terminal Spotify controller for WSL" in output


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == "spot 0.1.0"
