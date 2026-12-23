"""Tests never talk to a running KiCad: the API is stubbed out unless a test patches it itself."""

import pytest


@pytest.fixture(autouse=True)
def _no_kicad(monkeypatch):
    from emc_advisor import kicad_bridge

    monkeypatch.setattr(kicad_bridge, "reload_hook", lambda board_path: None)
    monkeypatch.setattr(kicad_bridge, "sockets", lambda: [])
    monkeypatch.setattr(kicad_bridge, "_activate", lambda pid, every=False: False)
    monkeypatch.setattr(kicad_bridge, "bring_to_front", lambda: False)


@pytest.fixture(autouse=True)
def _no_search_for_questions(request, monkeypatch):
    """The background search for open questions costs a few analyses per board: only its own tests run it."""
    if request.module.__name__.rpartition(".")[2] != "test_asking":
        from emc_advisor.asking import Asking

        monkeypatch.setattr(Asking, "start", lambda self, *a: None)


@pytest.fixture(autouse=True)
def _as_localhost(monkeypatch):
    """The server refuses the test client's own host name, "testserver", like any other foreign name."""
    from fastapi.testclient import TestClient

    init = TestClient.__init__
    monkeypatch.setattr(TestClient, "__init__", lambda self, app, base_url="http://127.0.0.1", **kw: init(self, app, base_url=base_url, **kw))
