"""The place that is marked for a missing protection part at a USB socket. The user will put a part exactly there."""

import math
import random

import pytest
from boards import CLEARANCE, Copper, Pcb, copper
from copper_sums import clashes
from shapely import affinity
from shapely.geometry import Point, Polygon, box

from emc_advisor.analysis import analyse

# the pads of a DFN1006-3 as in KiCad's library: name -> (x, y, width, height)
DFN = {"1": (-.35, -.225, .4, .25), "2": (-.35, .225, .4, .25), "3": (.35, 0, .4, .7)}


def socket(seed: int) -> Pcb:
    """A USB socket whose data lines go to a controller with nothing in between, among other parts, tracks and vias placed at random."""
    rng = random.Random(seed)
    b = Pcb()
    b.part("J1", "USB_C_Receptacle", "Connector_USB:USB_C_Receptacle", (3, 15), [("A6", (0, 0), (.4, 1), "USB_DP", "D+", "bidirectional"), ("A7", (0, 2), (.4, 1), "USB_DM", "D-", "bidirectional"),
                                                                                ("A1", (0, -3), (.6, 1), "GND", "GND", "power_in"), ("A4", (0, -6), (.6, 1), "VBUS", "VBUS", "power_in")])
    pins = [("1", "USB_DP", "USB_DP", "bidirectional"), ("2", "USB_DM", "USB_DM", "bidirectional"), ("3", "GND", "GND", "power_in"), ("4", "+3V3", "VDD", "power_in"),
            *((str(k), f"IO{k}", f"PA{k}", "bidirectional") for k in range(5, 17))]
    b.part("U1", "STM32F103C8T6", "Package_QFP:LQFP-48", (30, 15), [(n, (0 if k < 4 else 4, 2 * k if k < 4 else k - 5), (.4, .6), net, pin, kind) for k, (n, net, pin, kind) in enumerate(pins)])
    b.track("USB_DP", "F.Cu", (3, 15), (30, 15)).track("USB_DM", "F.Cu", (3, 17), (30, 17)).via("GND", (5, 12)).track("GND", "F.Cu", (3, 12), (5, 12))
    b.pour("GND", "In1.Cu").pour("GND", "In2.Cu")
    have = {l: b.items(l) for l in b.layers}
    for k in range(rng.randint(8, 40)):
        for _ in range(40):
            x, y, n = rng.uniform(5, 16), rng.uniform(9, 23), Pcb()
            what = rng.choice(("via", "cap", "track"))
            if what == "via":
                n.via(f"S{k}", (x, y))
            elif what == "cap":
                n.cap(f"C{k}", (x, y), f"S{k}", "GND", turn=rng.choice((0, 90)))
            else:
                n.track(f"S{k}", rng.choice(("F.Cu", "B.Cu")), (x, y), (x + rng.uniform(-6, 6), y + rng.uniform(-3, 3)))
            if all(o == net or g.distance(s) > .25 for l in b.layers for net, g in n.items(l) for o, s in have[l]):
                b.parts, b.tracks, b.vias = b.parts + n.parts, b.tracks + n.tracks, b.vias + n.vias
                have = {l: have[l] + n.items(l) for l in b.layers}
                break
    return b


def place(tmp_path, seed):
    board = socket(seed).save(tmp_path / str(seed), roles={"GND": "ground", "+3V3": "power"})
    res = analyse(board)[1]
    assert not res["errors"], res["errors"]
    got = [p for f in res["findings"] if (p := f.get("esd_place")) and p["status"] != "see"]
    assert len(got) == 1
    return got[0], copper(board.read_text())


@pytest.mark.parametrize("seeds", [range(k, k + 3) for k in (0, 3, 6, 9)], ids=str)
def test_there_is_room_where_the_square_is(tmp_path, seeds):
    """Nothing else has a pad inside the square, a part of the size it names keeps the clearance to every other net there, joins the two data
    lines and ground, and the new ground via keeps clear of everything on all layers. Wrong: the user buys the part, and it does not
    fit or shorts a line."""
    found = 0
    for seed in seeds:
        p, items = place(tmp_path, seed)
        if p["status"] != "found":
            assert p["text"] and not p["square"], seed  # and it says why
            continue
        found += 1
        square, layer = Polygon(p["square"]["corners"]), p["square"]["layer"]
        assert box(0, 0, 40, 30).buffer(-.3).covers(square)
        assert not [c for c in items if c.what == "pad" and layer in c.layers and c.shape.intersects(square)], seed
        fit, new = p["fit"], []
        back = -1 if p["square"]["side"] == "B" else 1  # seen from the front a part on the back is mirrored
        for name, (x, y, w, h) in DFN.items():
            g = affinity.rotate(box(x - w / 2, back * y - h / 2, x + w / 2, back * y + h / 2), -fit["angle"], origin=(0, 0))
            new.append(Copper(fit["nets"][name], (layer,), affinity.translate(g, *fit["at"]), "pad", f"new{name}"))
        assert {fit["nets"]["1"], fit["nets"]["2"]} == {"USB_DP", "USB_DM"} and fit["nets"]["3"] == "GND"
        if v := p["ground_via"]:
            new.append(Copper("GND", ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"), Point(v["at"]).buffer(v["size"] / 2), "via", "newvia" if v["new"] else "old", Point(v["at"]).buffer(v["drill"] / 2), tuple(v["at"])))
        assert all(square.buffer(1e-6).covers(c.shape) for c in new if c.what == "pad"), seed
        # the tracks of the two lines are led over the pads by the user, and pours give way at the next refill
        rest = [c for c in items if c.what != "pour" and not (c.what == "track" and c.net in ("USB_DP", "USB_DM"))]
        ids = {c.uid for c in new if c.uid != "old"}
        assert not clashes(rest + [c for c in new if c.uid != "old"], ids, CLEARANCE), seed
        assert math.dist(p["square"]["at"], (3, 16)) < 12
    assert found  # else there is nothing to see here


def test_a_socket_that_is_walled_in_gets_a_no(tmp_path):
    """No square is drawn where nothing fits: vias of other nets stand every mm around the socket."""
    b = socket(0)
    b.parts, b.vias, b.tracks = b.parts[:2], b.vias[:1], b.tracks[:3]
    have = [g for l in b.layers for net, g in b.items(l) if net != "GND"]
    line = b.items("F.Cu")[2][1]
    for x in range(16):
        for y in range(22):
            at = (1.5 + x, 5 + y)
            if all(Point(at).distance(g) > .55 for g in have) and math.dist(at, (5, 12)) > .9 and Point(at).distance(line) > .55:
                b.via(f"W{x}_{y}", at)
    res = analyse(b.save(tmp_path, roles={"GND": "ground", "+3V3": "power"}))[1]
    assert not any(f.get("esd_place") for f in res["findings"])
    assert any("No place for it is marked" in f["fix"] for f in res["findings"] if f["check"] == "connector")  # an entry without a place helps nobody, but that it was looked for is said
