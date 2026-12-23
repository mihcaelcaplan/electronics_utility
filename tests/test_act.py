"""Save and reload in KiCad for an agent: nothing unsaved is ever lost without being named first. KiCad is a stand-in."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from emc_advisor import act, fab_export, kicad_bridge

from .test_facts import BOARD


class Kicad:
    """What 9.0.1 does: the board is handed out also while a tool is active; saving and reloading are refused then."""

    def __init__(self, path):
        self.path, self.live, self.busy, self.reloads, self.mute = path, path.read_text(), False, 0, False

    def _refuse(self):
        if self.busy:
            raise RuntimeError("KiCad is busy and cannot respond to API requests right now")

    def get_item_bounding_box(self, x):
        self._refuse()
        return []

    def get_as_string(self):
        if self.mute:
            raise RuntimeError("no handler")
        return self.live

    def save(self):
        self._refuse()
        self.path.write_text(self.live)

    def revert(self):
        self._refuse()
        self.reloads += 1
        self.live = self.path.read_text()


@pytest.fixture()
def site(tmp_path, monkeypatch):
    p = tmp_path / "b.kicad_pcb"
    p.write_text(BOARD)
    k = Kicad(p)
    monkeypatch.setattr(kicad_bridge, "_board_for", lambda path: k)
    monkeypatch.setattr(fab_export, "_written_again", lambda data, project: data)  # KiCad's own Python cannot read this small board
    monkeypatch.setattr(fab_export, "_told", {})
    app = FastAPI()
    act.add_act_routes(app, lambda: (p, {}))
    web = TestClient(app)
    return k, lambda what, **kw: web.post(f"/api/kicad/{what}", json=kw)


MOVED = BOARD.replace("(at 15 5)", "(at 15 6)")


def test_a_reload_names_what_is_lost_and_waits_for_the_yes(site):
    k, ask = site
    k.live = MOVED
    r = ask("reload").json()
    assert r["needs"] == "confirm" and r["unsaved"] == 1 and "footprint R1" in r["lines"][0] and "(15,5) -> (15,6)" in r["lines"][0] and k.reloads == 0
    assert ask("reload", confirmed=True).json() == {"done": True, "lost": 1} and k.reloads == 1 and k.live == BOARD


def test_a_yes_without_the_question_does_nothing(site):
    k, ask = site
    k.live = MOVED
    assert ask("reload", confirmed=True).json()["needs"] == "confirm" and k.reloads == 0


def test_a_yes_does_not_cover_what_was_edited_after_it_was_asked(site):
    k, ask = site
    ask("reload")
    k.live = MOVED
    r = ask("reload", confirmed=True).json()
    assert r["changed_since"] and r["unsaved"] == 1 and k.reloads == 0


def test_what_cannot_be_told_is_said(site):
    k, ask = site
    k.mute = True
    assert ask("reload").json()["unsaved"] is None and k.reloads == 0


@pytest.mark.parametrize("what", ["save", "reload"])
def test_nothing_happens_while_a_tool_is_active(site, what):
    k, ask = site
    ask("reload")
    k.busy = True
    r = ask(what, confirmed=True)
    assert r.status_code == 409 and "press Esc" in r.json()["detail"] and k.reloads == 0


def test_a_tool_started_between_the_look_and_the_reload(site):
    k, ask = site
    ask("reload")
    k.get_item_bounding_box = lambda x: setattr(k, "busy", True)
    assert ask("reload", confirmed=True).status_code == 409 and k.reloads == 0


def test_saving_says_whether_the_file_changed(site):
    k, ask = site
    assert ask("save").json() == {"changed": False}
    k.live = MOVED
    assert ask("save").json() == {"changed": True}


def test_what_the_api_adds_to_a_footprint_is_no_edit(tmp_path, monkeypatch):
    """KiCad 9.0.1 hands some footprints out with the head of a library file. Right after a save that counted as 124 unsaved changes."""
    monkeypatch.setattr(fab_export, "_written_again", lambda data, project: data)
    p = tmp_path / "b.kicad_pcb"
    p.write_text(BOARD)
    i = BOARD.index("(at ", BOARD.index("(footprint "))
    head = '(version 20241229) (generator "pcbnew") (generator_version "9.0") '
    assert act.unsaved(p, BOARD[:i] + head + BOARD[i:]) == []
    (one,) = act.unsaved(p, (BOARD[:i] + head + BOARD[i:]).replace("(at 15 5)", "(at 15 6)"))
    assert "footprint R1" in one and "version" not in one
