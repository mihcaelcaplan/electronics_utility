"""The reshape helper with all its real parts: the server as it is started, the fit, the surroundings, the file and KiCad."""

import pytest
from boards import CLEARANCE, Pcb
from conftest import KICAD_PYTHON, refill
from shapely import affinity
from shapely.geometry import LineString
from shapely.ops import unary_union

from emc_advisor.board import load_board
from emc_advisor.reshape import check
from emc_advisor.reshape.types import Outline, Piece

pytestmark = [pytest.mark.kicad, pytest.mark.skipif(not KICAD_PYTHON, reason="KiCad's Python is not installed")]


def crooked(folder):
    """Ground across the middle of a board of 40 x 30 mm on both layers, its left side a staircase, its right side straight. A clock runs past it on
    the top, 1 mm from its lower edge, and a chip sits in the middle."""
    b = Pcb(layers=2).part("J1", "X", "Connector:P", (20, 15), [("1", (0, 0), (1.6, 1.6), "GND", "GND", "passive", 0.8)]).track("CLK", "F.Cu", (6, 24), (34, 24))
    outline = [(8, 6), (32, 6), (32, 23), (10, 23), (10, 18), (8, 18)]
    p = b.pour("GND", "F.Cu", outline).save(folder, roles={"GND": "ground", "CLK": "clock"})
    head, zone = p.read_text().split("\t(zone\n")
    p.write_text(head + "\t(zone\n" + zone.replace('(layer "F.Cu")', '(layers "F.Cu" "B.Cu")', 1))
    refill(p)
    return p


def ask(app, p, **options) -> dict:
    app.open(p)
    got = app.ok("GET", "/api/reshape/zones")
    (z,) = got["zones"]
    return {"zone": z["uuid"], "options": options, "sha1": got["sha1"]}


def shape(pieces):
    return check.area(Outline(tuple(Piece(tuple(q["start"]), tuple(q["end"]), tuple(q["mid"]) if "mid" in q else None) for q in pieces)))


@pytest.mark.parametrize("curve", ["clean", "arc", "soft", "45", "spline"])
def test_every_curve_that_is_offered_can_be_shown_written_and_taken_back(kicad, tmp_path, curve):
    """What was shown is what the file then holds. The copper stays inside it and clear of the clock, nothing new is wrong, and the way back is exact.
    Wrong: the page shows one outline and the board gets another."""
    p = crooked(tmp_path)
    q, before = ask(kicad, p, curve=curve, tolerance_mm=0.2, min_radius_mm=1.5), p.read_bytes()
    assert curve in {c["name"] for c in kicad.ok("GET", "/api/reshape/zones")["curves"]}
    shown = kicad.ok("POST", "/api/reshape/preview", q)
    assert shown["problems"] == [] and p.read_bytes() == before
    got = kicad.ok("POST", "/api/reshape/apply", q)
    if curve == "clean":  # every corner is one already
        assert got["written"] is False and "already" in got["why"]
        return
    assert got["written"] and got["check"]["errors"] == [] and got["outline"] == shown["outline"] == kicad.ok("GET", "/api/reshape/zones")["zones"][0]["outlines"][0]
    for layer in ("F.Cu", "B.Cu"):
        copper = unary_union([g for z in load_board(p).zones for g in z.fills.get(layer, ())])
        assert copper.area > 300 and copper.difference(shape(got["outline"]).buffer(0.01)).is_empty
        assert layer == "B.Cu" or copper.distance(LineString([(6, 24), (34, 24)]).buffer(0.1)) >= CLEARANCE - 1e-3
    kicad.ok("POST", "/api/batch/rollback", {"batch_id": got["batch_id"]})
    assert p.read_bytes() == before


@pytest.mark.parametrize("keep, steps", [("left", True), ("right", False)])
def test_mirrored_about_the_board(kicad, tmp_path, keep, steps):
    """The board's upright axis is x = 20. Afterwards the copper's outline is its own mirror image: with the left half kept, the staircase is on both sides
    (it takes away 2 x 5 mm at each lower corner), with the right half on none. Wrong: the other half is kept, or the halves do not match."""
    p = crooked(tmp_path)
    q = ask(kicad, p, curve="clean", tolerance_mm=0.05)
    axes = kicad.ok("POST", "/api/reshape/preview", q)["axes"]
    n = next(i for i, a in enumerate(axes) if abs(a["direction"][0]) < 1e-6 and a["point"][0] == pytest.approx(20))
    q["options"] |= {"mirror": n, "mirror_keep": keep}
    got = kicad.ok("POST", "/api/reshape/apply", q)
    g = shape(got["outline"])
    assert got["written"], got
    assert g.symmetric_difference(affinity.scale(g, -1, 1, origin=(20, 0))).area < 0.05 and g.area == pytest.approx(24 * 17 - 2 * 2 * 5 * steps, abs=0.2)


def test_a_zone_on_two_layers_keeps_off_what_is_on_either(kicad, tmp_path):
    """The clock is on the top only. The page asks about the bottom, where nothing is in the way, and pulls the lower right corner over the clock.
    The outline belongs to both layers, so it may not go there. Wrong: the bottom's view lets the pour onto a trace of the top."""
    p = crooked(tmp_path)
    q = ask(kicad, p, curve="clean") | {"layer": "B.Cu"}
    corner = next(h for h in kicad.ok("POST", "/api/reshape/preview", q)["handles"] if h["at"] == pytest.approx([32, 23], abs=0.01))
    got = kicad.ok("POST", "/api/reshape/preview", q | {"nudges": {corner["id"]: [32, 27]}})
    assert got["problems"] == [] and got["notes"] and shape(got["outline"]).distance(LineString([(6, 24), (34, 24)]).buffer(0.1)) >= CLEARANCE - 0.005
