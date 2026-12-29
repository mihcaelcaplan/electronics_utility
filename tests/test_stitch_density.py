"""How dense is the ground stitched? The rule of thumb is the check's; how much denser it gets is the user's choice, and the page tells
what a choice gives before anything is planned. So what it tells must be what is planned, and what is written."""

import json
import math

import pytest
from boards import CLOCK_ROLES, Pcb, clock_board
from conftest import finding
from test_files import sidecar, write

from emc_advisor.analysis import analyse
from emc_advisor.project import load_setup, save_setup

HOLE_TO_HOLE = 0.25  # KiCad's default, which these boards do not change


OWN = [(10, 18), (30, 18)]


def two_pours(w=40, h=30) -> Pcb:
    """Ground on both inner layers and two vias, nothing else: every other place is free, and no other fix adds a via."""
    b = Pcb(w=w, h=h).pour("GND", "In1.Cu").pour("GND", "In2.Cu")
    for at in OWN:
        b.via("GND", at)
    return b


def fix(board, mm=None) -> dict:
    s = load_setup(board)
    f = next(f for f in analyse(board)[1]["findings"] if f["check"] == "stitching")
    if mm is not None:
        s.densities = {f["id"]: {"mm": mm, "vias": 0}}
        save_setup(board, s)
        f = next(f for f in analyse(board)[1]["findings"] if f["check"] == "stitching")
    return f["preview"]


def farthest(vias, w, h, ground) -> float:
    """The spot of the pours (0.5 mm inside the outline) farthest from any ground via, on a grid of 0.5 mm."""
    at = [*ground, *(v["at"] for v in vias)]
    return max(min(math.dist((x / 2, y / 2), a) for a in at) for x in range(1, 2 * w) for y in range(1, 2 * h))


def test_no_ground_is_given_up_for_a_number_of_vias(tmp_path):
    """A large board gets as many vias as its ground needs. A cell of a 5 mm circle covers at most 78.5 mm², so 109 × 79 mm² need more
    than a hundred. Wrong: half of the board stays unstitched because a counter ran out."""
    w, h = 110, 80
    p = fix(two_pours(w, h).save(tmp_path, roles=CLOCK_ROLES))
    assert len(p["vias"]) > (w - 1) * (h - 1) / (math.pi * 25)
    assert farthest(p["vias"], w, h, OWN) <= 5 + 0.75  # the tool looks on a 1 mm grid


@pytest.mark.parametrize("mm", [5, 4, 3.25, 2])
def test_a_density_takes_the_vias_it_needs_and_no_more(tmp_path, mm):
    """At each density no ground is farther from a via than asked, one via fewer would leave some, and the vias are the ones the page
    showed for it: the first of the list sent with the 5 mm plan. No two holes come nearer than the hole-to-hole rule. Wrong: the user picks
    152 vias and gets others, or holes that break into each other."""
    board = two_pours().save(tmp_path, roles=CLOCK_ROLES)
    steps, p = fix(board)["density"]["steps"], fix(board, mm)
    ats = [list(v["at"]) for v in p["vias"]]
    assert ats == [s[:2] for s in steps if s[2] > mm]
    assert farthest(p["vias"], 40, 30, OWN) <= mm + 0.75
    assert p["after"] <= mm <= (steps[len(ats) - 2][4] if len(ats) > 1 else math.inf)  # the last was still needed; told to 0.01 mm
    every = [*OWN, *ats]
    least = min(math.dist(a, b) for i, a in enumerate(every) for b in every[:i])
    assert least >= p["vias"][0]["drill"] + HOLE_TO_HOLE


def test_denser_is_not_called_needed(tmp_path):
    """The finding, its threshold and its numbers are the same whatever density was picked. Wrong: the user's own taste comes back as
    something the board lacks."""
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    a = finding(analyse(board)[1], "stitching")
    fix(board, 2)
    b = finding(analyse(board)[1], "stitching")
    assert {k: v for k, v in a.items() if k != "preview"} == {k: v for k, v in b.items() if k != "preview"}


def test_the_choice_is_kept_with_the_finding_and_can_be_taken_back(app, tmp_path):
    """The density picked for one finding is planned, survives a restart, and goes away with the rule of thumb. What makes no sense is
    refused and changes nothing. Wrong: another density is written than the one on screen."""
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    f = finding(app.open(board), "stitching")
    d, n = f["preview"]["density"], len(f["preview"]["vias"])
    shown = sum(s[2] > 3 for s in d["steps"])
    assert shown > n
    for bad in (d["floor"] - 0.25, d["rule"] + 1, -1):
        assert app.call("POST", "/api/decide", {"id": f["id"], "action": "choose", "density": bad})[0] == 422
    p = finding(app.ok("POST", "/api/decide", {"id": f["id"], "action": "choose", "density": 3}), "stitching")["preview"]
    assert len(p["vias"]) == shown == p["density"]["shown"] and p["density"]["mm"] == 3
    assert json.loads(sidecar(board).read_text())["densities"] == {f["id"]: {"mm": 3, "vias": shown}}
    assert len(finding(app.open(board), "stitching")["preview"]["vias"]) == shown
    p = finding(app.ok("POST", "/api/decide", {"id": f["id"], "action": "choose", "density": d["rule"]}), "stitching")["preview"]
    assert len(p["vias"]) == n and json.loads(sidecar(board).read_text())["densities"] == {}


@pytest.mark.kicad
def test_the_density_on_screen_is_the_one_written(kicad, tmp_path):
    """KiCad checks the denser plan, and the board then holds just those vias. Wrong: the user accepts 60 vias and finds 8."""
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    f = finding(kicad.open(board), "stitching")
    kicad.ok("POST", "/api/decide", {"id": f["id"], "action": "choose", "density": 2.5})
    p = finding(kicad.checked(), "stitching")["preview"]
    assert p["drc"] == "passed" and p["density"]["mm"] == 2.5
    before = board.read_text().count("(via")
    kicad.ok("POST", "/api/decide", {"id": f["id"], "action": "accept"})
    write(kicad)
    assert board.read_text().count("(via") - before == len(p["vias"]) > len(f["preview"]["vias"])
