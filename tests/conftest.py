"""Tests never talk to a running KiCad: the API is stubbed out unless a test patches it itself."""

import pytest


@pytest.fixture(autouse=True)
def _no_kicad(monkeypatch):
    from emc_advisor import kicad_bridge

    monkeypatch.setattr(kicad_bridge, "reload_hook", lambda board_path: None)
