"""Copper that is left out on purpose is not a gap to repair: an antenna's clearance, and a cut-out that moves a line's
reference to the plane below. Every expected length is worked out from the description of the board, never by the tool."""

import pytest
from boards import Pcb, _n
from shapely.geometry import LineString, Point, box

from emc_advisor.analysis import analyse

ROLES = {"RF": "rf", "CLK": "clock", "GND": "ground", "+3V3": "power", "S0": "slow_digital"}
CLEARING = (28, 5, 39.5, 25)  # the antenna's corner of the board
CUT = (14, 13, 26, 17)  # the cut-out under the middle of the clock line


class Board(Pcb):
    """A board with rule areas: ``area(layers, box)`` bans pours there. The pours get the same hole, as KiCad would fill them."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.areas: list[tuple] = []

    def area(self, layers, rect) -> "Board":
        self.areas.append((list(layers), rect))
        return self

    def text(self) -> str:
        zones = []
        for i, (layers, (x0, y0, x1, y1)) in enumerate(self.areas):
            pts = "".join(f"(xy {_n(x)} {_n(y)}) " for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)))
            zones.append(f'\t(zone\n\t\t(net 0)\n\t\t(net_name "")\n\t\t(layers {" ".join(f'"{l}"' for l in layers)})\n\t\t(uuid "00000000-0000-4000-8000-{i:012d}")\n\t\t(hatch edge 0.5)\n'
                         "\t\t(connect_pads\n\t\t\t(clearance 0)\n\t\t)\n\t\t(min_thickness 0.2)\n"
                         "\t\t(keepout\n\t\t\t(tracks allowed)\n\t\t\t(vias allowed)\n\t\t\t(pads allowed)\n\t\t\t(copperpour not_allowed)\n\t\t\t(footprints allowed)\n\t\t)\n"
                         f"\t\t(fill\n\t\t\t(thermal_gap 0.3)\n\t\t\t(thermal_bridge_width 0.3)\n\t\t)\n\t\t(polygon\n\t\t\t(pts {pts})\n\t\t)\n\t)\n")
        end = "\t(embedded_fonts no)\n)\n"
        return super().text().removesuffix(end) + "".join(zones) + end


def corners(rect) -> list:
    x0, y0, x1, y1 = rect
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def run(b: Pcb, folder, roles=ROLES) -> dict:
    res = analyse(b.save(folder, roles=roles))[1]
    assert not res["errors"], res["errors"]
    return res


def gaps(res: dict, net: str) -> list[dict]:
    return [f for f in res["findings"] if f["check"] == "return_gap" and net in f["nets"]]


def advice(res: dict) -> str:
    """All that the result tells the user to do or to think of a line: titles, reasons, fixes and notes."""
    return " ".join(f"{f['title']} {f['explanation']} {f['fix']}" for f in res["findings"]) + " " + " ".join(f"{w['message']} {w['action']}" for w in res["warnings"])


def planned_in(res: dict, rect) -> list:
    """Every via, track end, pour edit or capacitor place that a fix would put inside ``rect``."""
    area, out = box(*rect), []

    def walk(x, path):
        if isinstance(x, dict):
            at = x.get("at")
            if isinstance(at, (list, tuple)) and len(at) >= 2 and all(isinstance(c, (int, float)) for c in at[:2]) and area.contains(Point(at[:2])):
                out.append((path, x))
            for k, v in x.items():
                walk(v, f"{path}.{k}")
        elif isinstance(x, list):
            for v in x:
                walk(v, path)

    for f in res["findings"]:
        for k in ("preview", "stitch_cap", "esd_place"):
            walk(f.get(k), f"{f['title']}:{k}")
    return out


# ---- an antenna's clearance ------------------------------------------------------------------------------


def radio(clear=("In1.Cu", "In2.Cu"), slot=None) -> Pcb:
    """A radio chip at (10, 15) feeds a chip antenna at (34, 15) on top. Ground on both inner layers, cleared of ``CLEARING`` on
    the layers in ``clear``; ``slot`` is one more opening in both. A clock runs across the board at y = 22."""
    b = Pcb()
    b.part("U1", "RADIO", "Package_SO:SOIC-8", (10, 15), [("1", (0, 0), (0.6, 0.6), "RF", "RFOUT", "output"), ("2", (0, 2), (0.6, 0.6), "GND", "GND", "power_in"),
                                                           ("3", (0, 7), (0.6, 0.6), "CLK", "CLKOUT", "output")])
    b.part("AE1", "2450AT18", "RF_Antenna:Johanson_2450AT18A100", (34, 15), [("1", (-1, 0), (0.6, 1.2), "RF", "FEED"), ("2", (1, 0), (0.6, 1.2), "")])
    b.part("U2", "MCU", "Package_SO:SOIC-8", (36, 22), [("1", (0, 0), (0.6, 0.6), "CLK", "CLKIN", "input"), ("2", (0, -18), (0.6, 0.6), "GND", "GND", "power_in")])
    b.track("RF", "F.Cu", (10, 15), (33, 15), width=0.3).track("CLK", "F.Cu", (10, 22), (36, 22))
    b.track("GND", "F.Cu", (10, 17), (10, 18)).via("GND", (10, 18)).track("GND", "F.Cu", (36, 4), (35, 4), (26, 4)).via("GND", (26, 4))
    for l in b.layers[1:-1]:
        b.pour("GND", l, holes=[corners(CLEARING)] * (l in clear) + ([slot] if slot else []))
    return b


def inside(a, b, rect) -> float:
    return LineString([a, b]).intersection(box(*rect)).length


def test_a_feed_in_its_antennas_clearance_crosses_no_gap(tmp_path):
    """An antenna radiates only with no copper near it on any layer, and its feed has to cross that area to reach it. That
    stretch has no plane on purpose. Wrong: the user pours ground under the antenna or routes the feed around, and detunes it."""
    res = run(radio(), tmp_path)
    assert not gaps(res, "RF")
    assert "fill" not in advice(res).lower() and not planned_in(res, CLEARING)
    # what was left out is said, with its length: the feed from the clearing's edge to the pad it ends on
    (note,) = [w for w in res["warnings"] if w["code"] == "antenna_clearance"]
    assert f"{inside((10, 15), (33, 15), CLEARING):.1f} mm of RF" in note["message"] and "AE1" in note["message"]


def test_a_matching_part_in_the_clearance_belongs_to_the_antenna(tmp_path):
    """The feed often ends on a series part next to the antenna, and a short line goes on from there. Both lines lie in the
    clearance for the antenna's sake. Wrong: the last millimetres before the antenna are reported and filled."""
    b = radio()
    b.tracks = [t for t in b.tracks if t[0] != "RF"]
    b.parts[1].pads[0].net = "RFA"
    b.cap("C9", (30, 15), "RF", "RFA", value="1p").track("RF", "F.Cu", (10, 15), (29.2, 15), width=0.3).track("RFA", "F.Cu", (30.8, 15), (33, 15), width=0.3)
    res = run(b, tmp_path, roles={**ROLES, "RFA": "rf"})
    assert not gaps(res, "RF") and not gaps(res, "RFA")


def test_copper_below_the_antenna_is_no_clearance(tmp_path):
    """Where one layer still has ground under the part, the area is not free of copper: nothing shows it was cleared for an
    antenna, and the opening in the plane next to the feed is a gap like any other. Wrong: a real gap is passed over."""
    (f,) = gaps(run(radio(clear=("In1.Cu",)), tmp_path), "RF")
    assert f["metric_value"] == pytest.approx(inside((10, 15), (33, 15), CLEARING), abs=0.35)


def test_another_line_through_an_antennas_clearance_is_told_but_never_filled(tmp_path):
    """A clock that crosses the clearance has no return path there, and it runs under the antenna: that is a fault of the
    clock's route. The copper stays out all the same. Wrong: the tool says to pour ground into the antenna's clearance."""
    res = run(radio(), tmp_path)
    (f,) = gaps(res, "CLK")
    assert f["metric_value"] == pytest.approx(inside((10, 22), (36, 22), CLEARING), abs=0.35)
    assert "fill" not in f["fix"].lower() and "AE1" in f["fix"] and "reroute" in f["fix"].lower()
    assert not planned_in(res, CLEARING)


def test_a_slot_that_leads_into_the_clearance_is_still_a_gap(tmp_path):
    """A narrow slot in both planes that happens to open into the antenna's clearance is not part of it: the feed crosses it
    20 mm from the antenna, and its return has to go round. Wrong: any slot joined to the clearance hides the feed's gaps."""
    slot = [(19.5, 8), (28.5, 8), (28.5, 9), (20.5, 9), (20.5, 20), (19.5, 20)]  # 1 mm wide, from the clearing down across the feed
    (f,) = gaps(run(radio(slot=slot), tmp_path), "RF")
    assert f["metric_value"] == pytest.approx(1.0, abs=0.1)


# ---- a cut-out with the reference on the plane below -----------------------------------------------------


def line(layers=4, hole=CUT, area=True, below="GND", below_holes=()) -> Board:
    """A clock on top from U1 at (10, 15) to U2 at (30, 15), 20 mm. Ground on In1 with ``hole`` cut out under the line, drawn
    as a rule area if ``area``; ``below`` is poured on every inner layer under In1, the first of them with ``below_holes``."""
    b = Board(layers=layers)
    for ref, value, x, pin, kind in (("U1", "OSC", 10, "CLKOUT", "output"), ("U2", "MCU", 30, "CLKIN", "input")):
        b.part(ref, value, "Package_SO:SOIC-8", (x, 15), [("1", (0, 0), (0.6, 0.6), "CLK", pin, kind), ("2", (0, 5), (0.6, 0.6), "GND", "GND", "power_in"),
                                                           ("3", (0, 7), (0.6, 0.6), "+3V3", "VDD", "power_in")])
        b.track("GND", "F.Cu", (x, 20), (x, 21)).via("GND", (x, 21)).cap(f"C{x}", (x + 2, 22), "+3V3", "GND").track("+3V3", "F.Cu", (x, 22), (x + 1.2, 22))
        b.track("GND", "F.Cu", (x + 2.8, 22), (x + 4, 22)).via("GND", (x + 4, 22))
    b.track("CLK", "F.Cu", (10, 15), (30, 15))
    b.pour("GND", "In1.Cu", holes=[corners(hole) if len(hole) == 4 and not isinstance(hole[0], tuple) else hole])
    for i, l in enumerate(b.layers[2:-1]):
        b.pour(below, l, holes=list(below_holes) if i == 0 else [])
    if area:
        b.area(["In1.Cu"], hole)
    return b


def test_a_line_over_a_drawn_cut_out_has_its_reference_on_the_ground_below(tmp_path):
    """A rule area keeps the plane next to the line open under it, and unbroken ground lies one layer farther down: the line
    was given a more distant reference there, as one does to raise its impedance, and its return current has a whole plane
    under it. Wrong: the user fills the cut-out and the line's impedance drops."""
    res = run(line(), tmp_path)
    assert not gaps(res, "CLK")
    assert "fill the void" not in advice(res).lower() and "reroute" not in advice(res).lower() and not planned_in(res, CUT)
    (note,) = [w for w in res["warnings"] if w["code"] == "reference_below"]
    assert f"CLK, {inside((10, 15), (30, 15), CUT):.1f} mm against In2.Cu" in note["message"]


def test_the_tool_never_says_the_impedance_is_right(tmp_path):
    """Which impedance the line needs, and whether width and height give it, is not on the board. The tool may leave the
    cut-out alone; it may not vouch for it. Wrong: the user takes an unchecked line as checked."""
    said = advice(run(line(), tmp_path)).lower()
    assert "has not worked out the impedance" in said
    assert not any(w in said for w in ("impedance is right", "impedance is correct", "impedance matches", "correct impedance", "ohm"))


def test_an_opening_nothing_marks_as_wanted_stays_a_gap(tmp_path):
    """The same hole without a rule area, far wider than the line: the board does not say that it is meant, and the plane
    next to the line simply ends. Wrong: every hole over a second ground plane would pass, wanted or not."""
    (f,) = gaps(run(line(area=False), tmp_path), "CLK")
    assert f["metric_value"] == pytest.approx(inside((10, 15), (30, 15), CUT), abs=0.35)
    assert "fill" in f["fix"].lower()


def test_an_empty_opening_that_follows_the_line_is_a_cut_out_too(tmp_path):
    """Cut out along the line and a little wider than it, with nothing else in it, an opening is drawn for that line even
    without a rule area. Ground below is its reference. Wrong: the user fills a cut-out that was drawn with a zone outline."""
    along = (14, 14.2, 26, 15.8)
    res = run(line(hole=along, area=False), tmp_path)
    assert not gaps(res, "CLK") and "fill the void" not in advice(res).lower()


def test_a_hole_in_the_plane_below_is_a_gap_in_the_cut_out(tmp_path):
    """The plane below is the reference only where it is there. Where it has a slot too, and nothing lies under that, the
    return current has no copper at all under the line. Wrong: a line over two openings is passed as referenced."""
    res = run(line(below_holes=[corners((18, 10, 20, 20))]), tmp_path)
    (f,) = gaps(res, "CLK")
    assert f["metric_value"] == pytest.approx(2.0, abs=0.1)


def test_a_supply_plane_below_is_not_the_reference_of_a_cut_out(tmp_path):
    """The return current leaves ground at the cut-out's edge. Onto a supply plane it can only cross through capacitors,
    which the cut-out does not show. Wrong: a line over a supply is passed as if it ran over its own ground."""
    (f,) = gaps(run(line(below="+3V3"), tmp_path), "CLK")
    assert f["metric_value"] == pytest.approx(inside((10, 15), (30, 15), CUT), abs=0.35)


def test_copper_of_another_net_in_the_cut_out_is_in_the_way(tmp_path):
    """A track of another net inside the cut-out, under the line, lies between the line and the ground below: the line
    couples to that track and not to the plane. Wrong: a line right over a foreign track is passed as referenced."""
    b = line()
    b.part("R1", "10k", "Resistor_SMD:R_0603_1608Metric", (15, 12), [("1", (0, 0), (0.6, 0.6), "S0"), ("2", (1.6, 0), (0.6, 0.6), "+3V3")])
    b.track("S0", "F.Cu", (15, 12), (15, 11)).via("S0", (15, 11)).track("S0", "In1.Cu", (15, 11), (16, 15), (24, 15))
    (f,) = gaps(run(b, tmp_path), "CLK")
    assert f["metric_value"] == pytest.approx(8.0, abs=0.5)  # the 8 mm above the track, and its rounded ends


def test_two_cut_outs_on_top_of_each_other_reach_the_third_plane(tmp_path):
    """Under a pad, the second plane may be cut out as well, so that the third is the reference. Each layer on the way is
    empty there and the first copper is ground. Wrong: the deepest cut-out of a connector's pad is reported and filled."""
    deep = (14, 13, 18, 17)
    b = line(layers=6, below_holes=[corners(deep)]).area(["In2.Cu"], deep)
    res = run(b, tmp_path)
    assert not gaps(res, "CLK")
    (note,) = [w for w in res["warnings"] if w["code"] == "reference_below"]
    assert f"{inside((10, 15), (30, 15), deep):.1f} mm against In3.Cu" in note["message"]
    assert f"{inside((10, 15), (30, 15), CUT) - inside((10, 15), (30, 15), deep):.1f} mm against In2.Cu" in note["message"]
