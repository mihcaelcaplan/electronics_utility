"""The marked place for a USB connector without an ESD protection part: when it is shown, where, and what it says."""

from __future__ import annotations

import hashlib
import re

import pytest
import shapely
from shapely.geometry import LineString, Point, Polygon, box

from emc_advisor import stitch_caps, usb_esd
from emc_advisor.analysis import analyse
from emc_advisor.checks import is_clamp
from emc_advisor.project import Setup

from . import test_return_path
from .test_barrier import context, flyback
from .test_return_path import C4, make
from .test_rules import part

GND = [("GND", [(1, 1, 59, 39)])]
PLANES = {"In1.Cu": GND, "In2.Cu": GND}
DP, DM = "/USB_D+", "/USB_D-"


@pytest.fixture(autouse=True)
def no_bulk_capacitors(monkeypatch):
    monkeypatch.setattr(test_return_path, "BULK", [])


def series(ref, y, near, far, value="22", x=20):
    """A resistor in one line of the pair, at ``x``."""
    return part(ref, (x, y), (-0.5, 0, near, ""), (0.5, 0, far, ""), value=value, lib="Resistor_SMD:R_0402")


def through(*more, con=None):
    """The pair goes through two resistors."""
    return [con or usb(), chip(dp="/P", dm="/M"), series("R1", 20.65, DP, "/P"), series("R2", 19.35, DM, "/M"), ("seg", "F.Cu", DM, (5, 19.35), (19.5, 19.35)), ("seg", "F.Cu", DP, (5, 20.65), (19.5, 20.65)),
            ("seg", "F.Cu", "/M", (20.5, 19.35), (40, 19.35)), ("seg", "F.Cu", "/P", (20.5, 20.65), (40, 20.65)), *more]


def usb(ref="J1", at=(5, 20), dp=DP, dm=DM, gnd="GND", names=("D-", "D+", "GND", "SHIELD"), lib="Connector_USB:USB_Micro-B", value="USB_B_Micro", shield=None):
    return part(ref, at, (0, -0.65, dm, names[0]), (0, 0.65, dp, names[1]), (0, 1.95, gnd, names[2]), (-3, 0, shield or gnd, names[3]), value=value, lib=lib)


def chip(at=(40, 20), dp=DP, dm=DM):
    return part("U1", at, (0, -0.65, dm, "USB_DM"), (0, 0.65, dp, "USB_DP"), *[(3, k, "GND" if k else "+3V3", "VSS" if k else "VDD") for k in range(5)], value="STM32F0", lib="Package_QFP:LQFP-48")


def pair(a=5, b=40, layer="F.Cu", y=20):
    return [("seg", layer, DM, (a, y - 0.65), (b, y - 0.65)), ("seg", layer, DP, (a, y + 0.65), (b, y + 0.65))]


def places(path, setup=None):
    r = analyse(path, setup)[1]
    assert not r["errors"], r["errors"]
    return r, [f["esd_place"] for f in r["findings"] if "esd_place" in f]


def only(path, setup=None):
    (p,) = [p for p in places(path, setup)[1] if p["status"] != "see"]
    return p


def board(tmp_path, *more, con=None, u=None, planes=PLANES, tracks=None):
    return make(tmp_path, C4, planes, [con or usb(), u or chip(), *(pair() if tracks is None else tracks), *more])


def square(p):
    return Polygon(p["square"]["corners"])


def words(p):
    return " ".join([p["text"], *p["notes"]])


# ---- one place, and what it says ----------------------------------------------------------------------------------


def test_one_place_per_connector_on_the_pair_with_a_ground_via(tmp_path):
    path = board(tmp_path)
    before = hashlib.sha1(path.read_bytes()).hexdigest()
    r, ps = places(path)
    assert sorted(p["status"] for p in ps) == ["found", "see"]
    p = next(p for p in ps if p["status"] == "found")
    lead = next(f for f in r["findings"] if f.get("esd_place") is p or f.get("esd_place") == p)
    assert next(q for q in ps if q["status"] == "see")["finding"] == lead["id"]
    assert set(p["lines"]) == {DP, DM} and p["square"]["layer"] == "F.Cu" and not p["other_side"] and not p["reroute"]
    pads = [Point(5, 19.35), Point(5, 20.65)]
    assert p["distance_mm"] < 3 and min(square(p).distance(q) for q in pads) < 3.5 < square(p).distance(Point(40, 20))
    v = p["ground_via"]
    assert v["net"] == "GND" and v["new"] and not square(p).intersects(Point(v["at"]).buffer(v["size"] / 2))
    assert square(p).distance(Point(v["at"])) <= usb_esd.VIA_MM
    assert {s["style"] for s in lead["shapes"]} >= {"fix"}
    assert hashlib.sha1(path.read_bytes()).hexdigest() == before and not list(tmp_path.glob("*.kicad_sch"))


def test_the_text_is_short_and_claims_nothing(tmp_path):
    p = only(board(tmp_path))
    assert len(re.findall(r"[.!?](?:\s|$)", p["text"])) <= 2
    assert "low-capacitance ESD protection" in p["text"] and usb_esd.DEFAULTS in p["notes"] and p["defaults"]["from"] == "own project default"
    assert not re.search(r"\bpass(?:es)? (?:the|a) test|complian|certif|guarantee|USBLC|TPD\d|PESD", words(p), re.I)
    assert [n for n in [p["text"], *p["notes"]] if re.search("ferrite|capacitor", n)] == ["No ferrite and no capacitor on these lines."]


def test_the_two_rows_of_a_usb_c_socket_are_one_pair(tmp_path):
    con = ("fp", "J1", "USB_C_Receptacle", "Connector_USB:USB_C", (5, 20), [(0, -0.75, DM, "D-"), (0, -0.25, DP, "D+"), (0, 0.25, DM, "D-"), (0, 0.75, DP, "D+"), (0, 2.5, "GND", "GND")])
    ps = places(board(tmp_path, con=con))[1]
    assert sorted(p["status"] for p in ps) == ["found", "see"]


# ---- never where there is protection, and never a guess -------------------------------------------------------------


@pytest.mark.parametrize("value,lib", [("USBLC6-2SC6", "x:SOT-23-6"), ("SRV05-4", "Package_TO_SOT_SMD:SOT-23-6"), ("RCLAMP0524P", "x:UDFN-10"), ("ECMF02-2AMX6", "x:QFN"),
                                       ("EMIF06-MSD02N16", "x:QFN16"), ("D3V3XA4B10LP", "x:UDFN-10"), ("PUSB3FR6", "x:XSON7"), ("", "x:ESD_array_6pin")])
def test_a_clamp_known_by_value_or_footprint_counts(tmp_path, value, lib):
    clamp = part("U7", (8, 20), (0, -0.65, DM, "1"), (0, 0.65, DP, "3"), (1, 0, "GND", "2"), value=value, lib=lib)
    r, ps = places(board(tmp_path, clamp))
    assert not ps and not [f for f in r["findings"] if "no filter or protection" in f["title"] and "J1" in f["refs"]]


@pytest.mark.parametrize("value", ["AZ1117-3.3", "SP3485EN", "TS3USB221A", "CH340C", "ESP32-S3"])
def test_other_chips_are_no_clamps(value):
    fp = type("F", (), {"value": value, "lib_id": "Package_SO:SOIC-8", "prefix": "U"})()
    assert not is_clamp(fp)


def test_a_clamp_behind_a_choke_counts(tmp_path):
    choke = ("fp", "FL1", "Filter_EMI_CommonMode", "x:Choke", (10, 20), [(0, -0.65, DM, "1"), (2, -0.65, "PHY_D-", "2"), (0, 0.65, DP, "4"), (2, 0.65, "PHY_D+", "3")])
    clamp = part("U7", (15, 20), (0, -0.65, "PHY_D-", "1"), (0, 0.65, "PHY_D+", "3"), (1, 0, "GND", "2"), value="USBLC6-2", lib="x:SOT-23-6")
    far = chip(dp="PHY_D+", dm="PHY_D-")
    assert not places(board(tmp_path, choke, clamp, u=far, tracks=pair(5, 10)))[1]
    assert only(board(tmp_path, choke, u=far, tracks=pair(5, 10)))["status"] == "found"


def test_an_unknown_part_on_the_line_is_said_to_be_unknown(tmp_path):
    odd = part("U7", (8, 20), (0, -0.65, DM, "IO1"), (0, 0.65, DP, "IO2"), (1, 0, "GND", "GND"), value="XY1234", lib="x:SOT-23")
    r, ps = places(board(tmp_path, odd))
    assert next(p for p in ps if p["status"] != "see")["status"] == "unsure"
    mine = [f for f in r["findings"] if f["check"] == "connector" and f["refs"] == ["J1"]]
    assert mine and all("not clear whether it is protected" in f["title"] and "U7" in f["fix"] and not f["fix"].startswith("Add") for f in mine)


def test_nothing_to_protect_where_the_lines_go_nowhere(tmp_path):
    other = part("U1", (40, 20), (0, 0, "GND", "GND"), (1, 0, "+3V3", "VDD"), value="X", lib="x:y")
    path = board(tmp_path, u=other, tracks=pair(5, 8))
    assert [p["status"] for p in places(path)[1] if p["status"] != "see"] == ["not_connected"]


def test_a_plain_header_gets_no_place(tmp_path):
    con = usb(dp="SPI_SCK", dm="SPI_MOSI", names=("Pin_1", "Pin_2", "Pin_3", "Pin_4"), lib="Connector:Conn_01x04", value="Conn_01x04")
    assert not places(board(tmp_path, con=con, u=chip(dp="SPI_SCK", dm="SPI_MOSI"), tracks=[]))[1]


# ---- the ground -------------------------------------------------------------------------------------------------------


def test_no_via_without_a_proven_ground(tmp_path):
    p = only(board(tmp_path, con=usb(gnd="NC1", shield="NC1")))
    assert p["status"] == "found" and p["ground_via"] is None and "could not be determined" in p["ground_via_reason"] and "No ground via" in words(p)


def test_no_via_where_the_connector_is_on_two_grounds(tmp_path):
    con = part("J1", (5, 20), (0, -0.65, DM, "D-"), (0, 0.65, DP, "D+"), (0, 1.95, "GND", "GND"), (0, 3.2, "AGND", "GND"), value="USB_B_Micro", lib="Connector_USB:USB_Micro-B")
    more = part("U2", (50, 30), (0, 0, "AGND", "AGND"), (1, 0, "GND", "GND"), (2, 0, "+3V3", "VDD"), value="ADC", lib="x:y")
    path = board(tmp_path, more, con=con, planes={"In1.Cu": GND, "In2.Cu": [("AGND", [(1, 1, 59, 39)])]})
    ctx = context(path)
    net, why = usb_esd._ground(ctx, next(f for f in ctx.board.footprints if f.ref == "J1"))
    assert net is None and "could not be determined which ground J1 uses" in why
    p = only(path)  # two grounds that nothing joins may be isolated from each other
    assert p["status"] == "unsure" and p["ground_via"] is None and "isolation gap" in p["text"]


def test_never_across_an_isolation_gap(tmp_path, monkeypatch):
    """A USB socket on the output side of a mains supply, near the gap."""
    con, u = usb(at=(36, 8), gnd="OUT DC -"), chip(at=(54, 8))
    path = flyback(tmp_path, extra=[con, u, *[("seg", "F.Cu", n, (36, y), (54, y)) for n, y in ((DM, 7.35), (DP, 8.65))]])
    p = only(path)
    assert p["status"] == "unsure" and "isolation gap" in p["text"]  # a chip with pins on both grounds: the side is not clear
    u = part("U1", (54, 8), (0, -0.65, DM, "USB_DM"), (0, 0.65, DP, "USB_DP"), (3, 0, "+12V", "VDD"), (3, 1, "OUT DC -", "VSS"), value="STM32F0", lib="Package_QFP:LQFP-48")
    path = flyback(tmp_path, extra=[con, u, *[("seg", "F.Cu", n, (36, y), (54, y)) for n, y in ((DM, 7.35), (DP, 8.65))]], name="c")
    monkeypatch.setattr(usb_esd.isolation, "side_of", lambda ctx, net, real=usb_esd.isolation.side_of: real(ctx, "OUT DC -" if "USB" in net else net))
    p = only(path, Setup(roles={"OUT DC -": "ground"}))  # which ground it is on was only a guess
    assert p["status"] == "found" and square(p).distance(box(0, 0, 29.75, 40)) >= usb_esd.isolation.KEEP_MM - 1e-3
    assert not p["ground_via"] or p["ground_via"]["net"] == "OUT DC -" and Point(p["ground_via"]["at"]).distance(box(0, 0, 29.75, 40)) > 1


# ---- what is in the way -------------------------------------------------------------------------------------------------


def wall(ref, x0, y0, x1, y1):
    """A part whose body covers this area."""
    return part(ref, (x0, y0), (0, 0, "+3V3", "1"), (x1 - x0, y1 - y0, "+3V3", "2"), value="module", lib="x:y")


def test_it_keeps_off_parts_and_the_edge(tmp_path):
    free = only(board(tmp_path))
    x, y = free["square"]["at"]
    taken = part("X1", (x, y), (0, 0, "+3V3", "1"), value="part", lib="x:y")
    p = only(board(tmp_path, taken))
    assert p["status"] == "found" and not square(p).intersects(Point(x, y).buffer(0.15))
    assert box(0, 0, 60, 40).contains(square(p))


def test_no_room_is_said_plainly(tmp_path, monkeypatch):
    monkeypatch.setattr(usb_esd.EsdSpots, "_body", lambda self, side, boxes, bad, *a: bad.fill(True))
    p = only(board(tmp_path))
    assert p["status"] == "no_room" and p["square"] is None and p["ground_via"] is None
    assert p["text"].startswith("There is no good place") and "J1" in p["text"]


def test_a_screw_head_keeps_it_away(tmp_path):
    x, y = only(board(tmp_path))["square"]["at"]
    screw = ("fp", "H1", "MountingHole", "MountingHole:MountingHole_3.2mm", (x, y + 4), [(0, 0, "GND", "1", "passive", "thru_hole")])
    p = only(board(tmp_path, screw))
    assert square(p).distance(Point(x, y + 4)) >= 0.8 - 1e-6  # the hole in this test is 0.8 mm, or a screw's head


def on_the_back(a=5.8, b=35):
    """The pair changes to the back right behind the connector and comes up again before the chip."""
    return pair(5, a) + pair(a, b, "B.Cu") + pair(b, 40) + [("via", n, (x, y)) for n, y in ((DM, 19.35), (DP, 20.65)) for x in (a, b)]


def only_side(monkeypatch, side):
    real = usb_esd.EsdSpots._body
    monkeypatch.setattr(usb_esd.EsdSpots, "_body", lambda self, s, boxes, bad, *a: bad.fill(True) if s != side else real(self, s, boxes, bad, *a))


def test_the_other_side_counts_only_where_the_lines_run(tmp_path, monkeypatch):
    only_side(monkeypatch, "B")
    p = only(board(tmp_path))
    assert p["status"] == "no_room" and "no good place" in p["text"]  # the lines are on the front only: a detour to the back gains nothing
    p = only(board(tmp_path, tracks=on_the_back()))
    assert p["status"] == "taken" and p["square"] is None  # there it would push the pair's return via beyond 1.5 mm
    monkeypatch.setattr("emc_advisor.analysis.clear_places", lambda plans, *a: plans)  # the choice by itself
    p = only(board(tmp_path, tracks=on_the_back()))
    assert p["square"]["layer"] == "B.Cu" and p["other_side"] and not p["reroute"]
    assert "other side of the board" in words(p) and "already run on B.Cu" in words(p)


def test_rerouting_is_said(tmp_path, monkeypatch):
    real = usb_esd.EsdSpots._body

    def off_the_lines(self, side, boxes, bad, *a):
        real(self, side, boxes, bad, *a)
        bad |= shapely.intersects(boxes, box(0, 19, 60, 21))
    monkeypatch.setattr(usb_esd.EsdSpots, "_body", off_the_lines)
    p = only(board(tmp_path))
    assert p["square"]["layer"] == "F.Cu" and p["reroute"] and "must be rerouted" in words(p)


def test_a_part_on_the_back_is_mirrored(tmp_path, monkeypatch):
    """The same place on the front and on the back: pads 1 and 2 of the same part change places."""
    real, out = usb_esd.EsdSpots._body, {}
    for side in "FB":
        monkeypatch.setattr(usb_esd.EsdSpots, "_body", lambda self, s, boxes, bad, *a: bad.fill(True) if s != side else real(self, s, boxes, bad, *a))
        monkeypatch.setattr(usb_esd.EsdSpots, "_small_part", lambda self, lines, *a: [(0, lines[0], lines[1], (10.0, 15.0))] * len(a[4]))
        out[side] = only(board(tmp_path, tracks=pair() if side == "F" else on_the_back()))["fit"]["nets"]
    assert out["F"]["1"] == out["B"]["2"] and out["F"]["2"] == out["B"]["1"]


def test_findings_only_runs_do_not_look_for_a_place(tmp_path):
    r = analyse(board(tmp_path), fixes=False)[1]
    assert not [f for f in r["findings"] if "esd_place" in f]


@pytest.mark.parametrize("rule,said", [("", False), ("(solder_mask_min_width 0.1)", False), ("(solder_mask_min_width 0.25)", True), ("(solder_mask_min_width 0.1) (pad_to_mask_clearance 0.06)", True),
                                       ("(pad_to_mask_clearance 0.1)", True)])
def test_a_mask_rule_that_forbids_the_small_part_is_said(tmp_path, rule, said):
    path = board(tmp_path)
    path.write_text(path.read_text().replace("(setup ", f"(setup {rule} ", 1))
    p = only(path)
    assert p["fit"]["mask_ok"] is not said and ("solder mask rule does not allow a DFN1006-3" in words(p)) is said


# ---- found by the first grading ------------------------------------------------------------------------------------


def _missing(r):
    return [f for f in r["findings"] if f["check"] == "connector" and f["metric_name"] == "filter parts on net"]


def test_a_series_resistor_is_no_protection(tmp_path):
    r, some = places(make(tmp_path, C4, PLANES, through()))
    assert sorted(f["nets"][0] for f in _missing(r)) == [DP, DM] and all("no protection part" in f["title"] and "series part does not stop" in f["explanation"] for f in _missing(r))
    assert {f["extra"]["series_parts"][0] for f in _missing(r)} == {"R1", "R2"}
    p = next(x for x in some if x["status"] != "see")
    assert p["status"] == "found" and "R1 and R2 belong behind it" in words(p) and square(p).bounds[2] < 19.6


@pytest.mark.parametrize("where", ["at the connector", "behind the resistors"])
def test_a_clamp_on_either_side_of_the_resistor_counts(tmp_path, where):
    a, b = (DP, DM) if where == "at the connector" else ("/P", "/M")
    d = part("D1", (12 if a == DP else 26, 25), (0, -0.95, a, "IO1"), (0, 0, "GND", "GND"), (0, 0.95, b, "IO2"), value="USBLC6-2SC6", lib="Package_TO_SOT_SMD:SOT-23-6")
    assert not _missing(places(make(tmp_path, C4, PLANES, through(d)))[0])


def test_a_connector_without_usb_data_gets_nothing_new(tmp_path):
    con = usb(lib="Connector_PinHeader:PinHeader_1x04", value="Conn_01x04", names=("1", "2", "3", "4"))
    assert not _missing(places(make(tmp_path, C4, PLANES, through(con=con)))[0])


def test_an_unplated_hole_is_in_the_way_on_both_sides(tmp_path):
    from emc_advisor.board import load_board
    from emc_advisor.stitch_caps import _solid

    hole = '(footprint "x:Peg" (layer "F.Cu") (at 14 20) (property "Reference" "J9" (at 0 0) (layer "F.SilkS")) (pad "" np_thru_hole circle (at 0 0) (size 0.65 0.65) (drill 0.65) (layers "*.Cu" "*.Mask")))'
    path = board(tmp_path)
    path.write_text(path.read_text().rstrip()[:-1] + hole + ")")
    for side in "FB":
        (g, _), = [x for x in _solid(load_board(path), side) if x[1] == "a hole of J9"]
        assert abs(g.bounds[2] - 14.325) < 1e-6
    assert square(only(path)).distance(Point(14, 20)) >= 0.32


def test_it_stands_where_both_lines_run_already(tmp_path):
    p = only(board(tmp_path))
    x0, y0, x1, y1 = square(p).bounds
    assert not p["reroute"] and x0 > 5 and y0 < 19.35 and y1 > 20.65 and "must be rerouted" not in words(p)


def test_no_vias_are_asked_for_where_the_lines_run_on_that_side(tmp_path, monkeypatch):
    real = usb_esd.EsdSpots._body
    monkeypatch.setattr(usb_esd.EsdSpots, "_body", lambda self, side, boxes, bad, *a: bad.fill(True) if side == "F" else real(self, side, boxes, bad, *a))
    con = usb()
    tracks = [("via", n, (x, y)) for x in (7, 35) for n, y in ((DM, 19.35), (DP, 20.65))] + [*pair(5, 7), *pair(7, 35, "B.Cu"), *pair(35, 40)]
    p = only(board(tmp_path, con=con, tracks=tracks))
    assert p["other_side"] and not p["reroute"] and "need vias" not in words(p) and "already run on B.Cu there" in words(p)


def test_one_spoke_is_said_and_only_loses_against_an_equal_place(tmp_path, monkeypatch):
    path = board(tmp_path)
    monkeypatch.setattr(usb_esd, "BESIDE", -9)  # no place has a firm ground
    first = only(path)
    monkeypatch.setattr(usb_esd.EsdSpots, "_thin", lambda self, *a: True)
    p = only(path)
    assert p["thin_ground"] and "single narrow spoke" in words(p) and p["square"] == first["square"]  # none is better: the same place
    monkeypatch.setattr(usb_esd.EsdSpots, "_thin", lambda self, layer, ground, fit: list(fit[3]) == first["fit"]["at"])
    p = only(path)
    assert p["square"] == first["square"] or not p["thin_ground"] and abs(p["distance_mm"] - first["distance_mm"]) <= usb_esd.EQUAL + 0.01
    monkeypatch.setattr(usb_esd, "EQUAL", 1.0)
    p = only(path)
    assert not p["thin_ground"] and p["square"] != first["square"]


def test_where_tracks_must_move_only_the_fit_of_the_part_is_claimed(tmp_path, monkeypatch):
    from contextlib import contextmanager

    real, lift, gone = usb_esd.EsdSpots._small_part, usb_esd.EsdSpots._without_tracks, []

    @contextmanager
    def without(self, lines):
        gone.append(1)
        with lift(self, lines):
            yield
        gone.pop()

    monkeypatch.setattr(usb_esd.EsdSpots, "_without_tracks", without)
    monkeypatch.setattr(usb_esd.EsdSpots, "_small_part", lambda self, *a: real(self, *a) if gone else [None] * len(a[5]))
    p = only(board(tmp_path))
    assert p["fit"]["tracks_move"] and "only that the part fits once they are gone, not that there is room to lay them again" in words(p)


def inside(path, p):
    """The nets and names of all copper and holes in the square but the pair's own tracks, straight from the board."""
    from emc_advisor.board import load_board
    b, q, l = load_board(path), square(p).buffer(-1e-3), p["square"]["layer"]
    got = [f.ref for f in b.footprints for x in f.pads if (l in x.layers or x.drill) and x.poly.intersects(q)]
    got += [v.net for v in b.vias if Point(v.at).buffer(v.size / 2).intersects(q)]
    return got + [t.net for t in b.tracks if t.layer == l and t.net not in p["lines"] and t.line.buffer(t.width / 2).intersects(q)]


def test_a_plated_pad_larger_than_its_courtyard_is_not_in_the_square(tmp_path, monkeypatch):
    """A test point whose courtyard is only a line: its pad counts all the same."""
    x, y = only(board(tmp_path))["square"]["at"]
    path = board(tmp_path, part("TP6", (x, y + 0.9), (0, 0, "+3V3", "1"), value="TestPoint", lib="TestPoint:TestPoint_THTPad_D1.0mm_Drill0.5mm"))
    real = stitch_caps._bodies
    monkeypatch.setattr(stitch_caps, "_bodies", lambda b, side: real(_flat(b), side))
    p = only(path)
    assert p["status"] == "found" and not inside(path, p)


def _flat(b):
    for f in b.footprints:
        if f.ref == "TP6":
            x0, y0, x1, _ = f.bbox
            f.bbox = ((x0 + x1) / 2, y0, x1, y0)
    return b


@pytest.mark.parametrize("what", ["track", "via"])
def test_no_foreign_track_or_via_in_the_square(tmp_path, what):
    x, y = only(board(tmp_path))["square"]["at"]
    path = board(tmp_path, ("seg", "F.Cu", "+3V3", (x + 0.6, y - 3), (x + 0.6, y - 0.7 - 0.55)) if what == "track" else ("via", "+3V3", (x, y + 1.3)))
    p = only(path)
    assert p["status"] == "found" and not inside(path, p)


def test_without_a_way_to_ground_there_is_no_place(tmp_path):
    p = only(make(tmp_path, ["F.Cu", "B.Cu"], {}, [usb(), chip(), *pair()]))
    assert p["status"] == "no_room" and "no short way to a filled GND area" in p["text"] and p["square"] is None


def test_no_place_behind_a_branch(tmp_path, monkeypatch):
    """The lines branch to a second chip at x = 6: a place before that is good, one behind it is not, though it is nearer to the connector than to both chips."""
    second = part("U2", (6, 33), (0, 0, DM, "USB_DM"), (0.8, 0, DP, "USB_DP"), *[(3, k, "GND" if k else "+3V3", "VSS" if k else "VDD") for k in range(5)], value="STM32F0", lib="Package_QFP:LQFP-48")
    path = board(tmp_path, second, ("seg", "F.Cu", DP, (6.8, 20.65), (6.8, 33)), ("via", DM, (6, 19.35)), ("via", DM, (6, 32)), ("seg", "B.Cu", DM, (6, 19.35), (6, 32)), ("seg", "F.Cu", DM, (6, 32), (6, 33)))
    assert only(path)["square"]["corners"][0][0] < 6.8
    real = usb_esd.EsdSpots._body

    def behind(self, side, boxes, bad, *a):
        real(self, side, boxes, bad, *a)
        bad |= shapely.bounds(boxes)[:, 0] < 7.2  # nothing is free before it
    monkeypatch.setattr(usb_esd.EsdSpots, "_body", behind)
    p = only(path)
    assert p["status"] == "no_room" or p["reroute"], words(p)
    monkeypatch.setattr(usb_esd, "DETOUR_MM", 0.0)  # and none beside the lines
    p = only(path)
    assert p["status"] == "no_room" and p["square"] is None


@pytest.mark.parametrize("at,past", [(5.8, ""), (9, "U2")])
def test_what_a_cut_leaves_connected(at, past):
    from types import SimpleNamespace as NS
    pad = lambda ref, x, y: NS(footprint=ref, layers=["F.Cu"], poly=box(x - 0.2, y - 0.2, x + 0.2, y + 0.2))
    track = lambda *p: NS(layer="F.Cu", width=0.2, line=LineString(p))
    chips = [NS(ref=r, prefix="U", value="", lib_id="", pads=[1, 2, 3]) for r in ("U1", "U2")]
    ctx = NS(tracks_by_net={DP: [track((5, 20), (7, 20)), track((7, 20), (20, 20)), track((7, 20), (7, 30))]}, pads_by_net={DP: [pad("J1", 5, 20), pad("U1", 20, 20), pad("U2", 7, 30)]}, board=NS(vias=[], footprints=chips))
    assert usb_esd.EsdSpots._leads_past(NS(ctx=ctx), NS(ref="J1"), DP, box(at - 0.3, 19, at + 0.3, 21), "F.Cu") == past


def test_a_tap_through_a_large_resistor_is_no_branch(tmp_path):
    tap = part("R9", (6.5, 20.65), (0, 0, DP, ""), (0, 1.5, "/TAP", ""), value="1k", lib="Resistor_SMD:R_0402")
    assert only(board(tmp_path, tap))["status"] == "found"


def test_a_pour_on_another_layer_does_not_give_way_to_the_square(tmp_path, monkeypatch):
    real = usb_esd.EsdSpots.seek

    def seek(self, *a):
        got = real(self, *a)
        return got and {**got, "cuts": [("+3V3", "In2.Cu")]}
    monkeypatch.setattr(usb_esd.EsdSpots, "seek", seek)
    p = only(board(tmp_path))
    assert "gives way" not in words(p) and "The ground via makes a small hole in the filled area of +3V3 on In2.Cu" in words(p)


def test_the_flag_follows_the_order_of_the_pads():
    from types import SimpleNamespace as NS
    spots = NS(rules=NS(clearance=0.15), ctx=NS(board=NS(vias=[])))
    line = lambda y: [NS(layer="F.Cu", width=0.2, line=LineString([(-3, y), (3, y)]))]
    crossed = lambda fit, **w: usb_esd.EsdSpots._crossed(spots, box(-1.4, -1.4, 1.4, 1.4), {DM: line(w["dm"]), DP: line(w["dp"])}, "F.Cu", fit)
    assert not crossed((0, DM, DP, (0, 0)), dm=-0.225, dp=0.225)  # each line runs over its own pad
    assert crossed((0, DP, DM, (0, 0)), dm=-0.225, dp=0.225)  # the wrong way round
    assert crossed((0, DM, DP, (0, 0.8)), dm=-0.225, dp=0.225)  # beside both: the far line would have to cross the near one


def test_the_ground_via_is_between_the_lines_if_there_is_room(tmp_path):
    wide = [("seg", "F.Cu", n, a, b) for n, y, o in ((DM, 19.35, 18.6), (DP, 20.65, 21.4)) for a, b in (((5, y), (6, y)), ((6, y), (7, o)), ((7, o), (38, o)), ((38, o), (40, y)))]
    p = only(board(tmp_path, tracks=wide))
    assert p["status"] == "found" and 18.6 < p["ground_via"]["at"][1] < 21.4
