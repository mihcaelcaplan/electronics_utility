"""Ground vias at connectors, clamps and filter capacitors, where a supply pour may give way. Each "never" has the neighbour that may."""

from __future__ import annotations

import math

import pytest
import shapely
from shapely.geometry import Point, box

from emc_advisor.analysis import analyse
from emc_advisor.board import load_board
from emc_advisor.checks import copper_ways, ground_holes
from emc_advisor.drc import kicad_cli, verify
from emc_advisor.fixes import CUT_GAIN_MM, IO_GND_VIA_MM, plan_fixes
from emc_advisor.pour_room import way_left
from emc_advisor.project import Setup
from emc_advisor.server import _tracks_of, _vias_of, _zones_of
from emc_advisor.writer import apply_zone_edits, insert_vias, remove_items, restore_zones

from .test_premises import CON, checked
from .test_return_path import C4, GND, SCK, make
from .test_rules import context, findings, part

GND_IN = {"In1.Cu": [GND]}
FAR_VIA = ("via", "GND", (55, 35))
AUX = "AUX"


def clamp(at=(20, 20), ref="D1", net=AUX, ground="GND"):
    return part(ref, at, (0, 0, net, "K"), (0, 1, ground, "A"), value="ESD5V0", lib="Diode_SMD:TVS")


def jack(at=(14, 20), net=AUX, ref="J1"):
    return part(ref, at, (0, 0, net, "1"), (0, 2, net, "2"), lib=CON)


def io(path, ref="D1", setup=None):
    r = analyse(path, setup)[1]
    assert not r["errors"]
    return next(f for f in r["findings"] if f["check"] == "io_ground" and f["key"] == ref)


def planes(rail="+3V3", rects=((1, 1, 59, 39),)):
    return {**GND_IN, "In2.Cu": [(rail, list(rects))]}


def reason(f) -> str:
    return " ".join(u["reason"] for u in ((f["preview"] or {}).get("unplaced") or f["extra"].get("blocked") or []))


def test_a_supply_pour_gives_way_and_says_how_wide_it_stays(tmp_path):
    f = io(make(tmp_path, C4, planes(), [clamp(), jack(), FAR_VIA]))
    p = f["preview"]
    (v,), (var,) = p["vias"], p["variants"]
    e, = var["edits"]
    assert p["after"] <= IO_GND_VIA_MM and (e["net"], e["layer"]) == ("+3V3", "In2.Cu") and e["new_area"] < e["old_area"]
    assert not any(shapely.Polygon(r).contains(Point(v["at"])) for r in [e["fill"], *e["more_fills"]] if len(e["fill"]) < 10)
    assert "keeps a way 5 mm or more wide" in var["note"] and "refill" in p["summary"]


def test_no_pour_is_cut_where_a_via_fits_without_it(tmp_path):
    p = io(make(tmp_path, C4, planes(rects=[(1, 1, 59, 20.5)]), [clamp(), jack(), FAR_VIA]))["preview"]
    assert p["vias"] and not p["variants"]


@pytest.mark.parametrize("net, setup, why", [("AGND", {"AGND": "ground"}, "ground"), ("BUCK_SW", {"BUCK_SW": "switch_node"}, "switching node"),
                                             ("SENSE", {"SENSE": "analog"}, "not sure")])
def test_only_a_quiet_supply_gives_way(tmp_path, net, setup, why):
    f = io(make(tmp_path, C4, planes(net), [clamp(), jack(), FAR_VIA]), setup=Setup(roles=setup))
    assert not (f["preview"] or {}).get("vias") and why in reason(f)
    assert io(make(tmp_path, C4, planes("+5V"), [clamp(), jack(), FAR_VIA], name="supply"))["preview"]["vias"]


def test_a_pour_beside_a_fast_line_stays(tmp_path):
    run = lambda y: ("seg", "B.Cu", SCK, (5, y), (55, y))  # noqa: E731
    near = [run(y) for y in (18.9, 20.9, 22.9)]
    f = io(make(tmp_path, C4, planes(), [clamp(), jack(), FAR_VIA, *near]))
    assert not (f["preview"] or {}).get("vias") and "fast line" in reason(f)
    assert io(make(tmp_path, C4, planes(), [clamp(), jack(), FAR_VIA, run(30)], name="far"))["preview"]["vias"]


def test_a_narrow_supply_keeps_its_way(tmp_path):
    use = [part("U1", (4, 21), (0, 0, "+3V3", "VDD", "power_in", "thru_hole")), part("U2", (50, 21), (0, 0, "+3V3", "VDD", "power_in", "thru_hole"))]
    f = io(make(tmp_path, C4, {**GND_IN, "In2.Cu": [("+5V", [(1, 1, 59, 20.2)]), ("+3V3", [(1, 20.5, 59, 21.5)]), ("+5V", [(1, 21.8, 59, 39)])]},
                [clamp(), jack(), FAR_VIA, *use], name="thin"))
    assert "+3V3" not in {e["net"] for v in (f["preview"] or {}).get("variants") or [] for e in v["edits"]}
    assert "only" in reason(f) or f["preview"]["vias"]


def test_the_way_past_a_cut():
    strip, ends = box(0, 0, 16, 4), [box(0, 0, 0.5, 4), box(15.5, 0, 16, 4)]
    hole = Point(8, 2).buffer(0.5)
    assert way_left(strip, strip.difference(hole), hole, ends) == (4.0, 1.5)  # 1.5 mm on each side
    edge = Point(8, 0.3).buffer(0.5)
    assert way_left(strip, strip.difference(edge), edge, ends) == (4.0, 3.0)
    wide = box(-20, -20, 40, 40)
    assert way_left(wide, wide.difference(hole), hole, [box(0, 0, 1, 1), box(15, 0, 16, 1)]) == (5.0, 5.0)
    whole = box(7, 0, 9, 4)  # nothing left at all
    assert way_left(strip, strip.difference(whole), whole, ends) == (4.0, 0.0)


def test_pads_close_together_share_a_via(tmp_path):
    two = part("J1", (20, 20), (0, 0, AUX, "1"), (0, 2, "GND", "2"), (0.8, 2, "GND", "3"), (0, 12, "GND", "4"), lib=CON)
    p = io(make(tmp_path, C4, {**GND_IN, "F.Cu": [("GND", [(17, 21, 23, 24), (17, 31, 23, 34)])]}, [two, FAR_VIA]), "J1")["preview"]
    assert len(p["vias"]) == 2 and sorted(len(v["serves"]) for v in p["vias"]) == [1, 2] and p["after"] <= IO_GND_VIA_MM


def test_two_parts_at_one_spot_share_a_via_and_its_cut(tmp_path):
    board = {**GND_IN, "F.Cu": [("GND", [(17, 20.5, 25, 23)])], "In2.Cu": [("+3V3", [(1, 1, 59, 39)])]}
    path = make(tmp_path, C4, board, [clamp(), clamp((18.5, 20), "D2", "AUX2"), jack(), FAR_VIA])
    a, b = (io(path, r)["preview"] for r in ("D1", "D2"))
    assert [v["key"] for v in a["vias"]] == [v["key"] for v in b["vias"]] and a["variants"] and b["variants"]
    # each stands alone: with its own cut of the pour
    assert {e["key"] for e in a["variants"][0]["edits"]} == {e["key"] for e in b["variants"][0]["edits"]}


def test_a_shield_is_never_joined_to_the_signal_ground(tmp_path):
    shell = part("J1", (20, 20), (0, 0, AUX, "1"), (0, 2, "CHASSIS_GND", "SHIELD"), lib=CON)
    setup = Setup(roles={"CHASSIS_GND": "ground"})
    f = io(make(tmp_path, C4, GND_IN, [shell, FAR_VIA]), "J1", setup)
    assert not (f["preview"] or {}).get("vias") and "no other layer has a CHASSIS_GND pour" in reason(f) and "A via alone does not help" in f["fix"]
    own = {**GND_IN, "B.Cu": [("CHASSIS_GND", [(1, 1, 59, 39)])]}
    f = io(make(tmp_path, C4, own, [shell, FAR_VIA], name="own"), "J1", setup)
    assert not (f["preview"] or {}).get("vias")  # it would have to cut the signal ground
    own["In1.Cu"] = [("GND", [(30, 1, 59, 39)])]
    f = io(make(tmp_path, C4, own, [shell, FAR_VIA], name="room"), "J1", setup)
    assert {v["net"] for v in f["preview"]["vias"]} == {"CHASSIS_GND"}


def test_a_signal_pin_on_ground_and_a_board_without_a_plane_get_no_via(tmp_path):
    array = lambda pin: part("U5", (20, 20), (0, 0, AUX, "IO1"), (0, 1, "GND", pin), value="ESD array", lib="x:TVS_SOT23")  # noqa: E731
    assert not checked(make(tmp_path, C4, GND_IN, [array("IO2"), jack(), FAR_VIA]), "check_io_ground")
    assert checked(make(tmp_path, C4, GND_IN, [array("GND"), jack(), FAR_VIA], name="gnd"), "check_io_ground")
    f = io(make(tmp_path, C4, {"F.Cu": [GND]}, [clamp(), jack()], name="none"))
    assert not (f["preview"] or {}).get("vias") and "Put a ground via" not in f["fix"]


def test_a_filter_capacitor_counts_only_at_its_connector(tmp_path):
    c = lambda x: part("C1", (x, 20), (0, 0, AUX, "1"), (0, 1, "GND", "2"), value="1n", lib="x:C")  # noqa: E731
    f, = checked(make(tmp_path, C4, GND_IN, [c(17), jack(), FAR_VIA]), "check_io_ground")
    assert f.refs == ["C1"] and f.extra["connector"] == "J1" and not f.extra["clamp"]
    assert not checked(make(tmp_path, C4, GND_IN, [c(17), jack(), ("via", "GND", (18.8, 21))], name="near"), "check_io_ground")
    assert not checked(make(tmp_path, C4, GND_IN, [c(30), jack(), FAR_VIA], name="far"), "check_io_ground")
    assert not checked(make(tmp_path, C4, {}, [c(17), jack(), FAR_VIA], name="bare"), "check_io_ground")


def test_a_track_that_a_switching_pour_blocks_is_named(tmp_path):
    near = [("BUCK_SW", [(15, 20.0, 25, 20.6)]), ("BUCK_SW", [(15, 21.5, 25, 24)]), ("BUCK_SW", [(15, 20.7, 19.4, 21.4)]), ("BUCK_SW", [(20.6, 20.7, 25, 21.4)])]
    f = io(make(tmp_path, C4, {**GND_IN, "F.Cu": near}, [clamp(), jack(), FAR_VIA]), setup=Setup(roles={"BUCK_SW": "switch_node"}))
    assert not (f["preview"] or {}).get("vias") and "BUCK_SW is a switching node" in reason(f)


def test_only_a_clamp_that_guards_nothing_nearer_is_called_far(tmp_path):
    u = part("U1", (45, 30), (0, 0, "+3V3", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, AUX, "AIN"))
    j = part("J2", (50, 20), (0, 0, AUX, "1"), (0, 2, "GND", "2"), lib=CON)
    far = lambda *items, name: [f for f in findings(make(tmp_path, C4, GND_IN, [u, j, *items], name=name), "connector") if "mm from" in f["title"]]  # noqa: E731
    f, = far(clamp((12, 20)), name="clamp")
    assert f["fix"].startswith("Move D1 next to J2")
    assert not far(clamp((12, 20)), jack((9, 20)), name="guards")
    assert not far(part("C1", (12, 20), (0, 0, AUX, "1"), (0, 1, "GND", "2"), value="1n", lib="x:C"), name="cap")
    assert not far(part("D1", (12, 20), (0, 0, AUX, "K"), (0, 1, "GND", "A"), value="1N4148", lib="x:D"), name="diode")


def _write(path, p):
    vias, tracks, zones = _vias_of(p), _tracks_of(p), _zones_of(p)
    text, gid = insert_vias(path.read_text(), vias, "t", tracks)
    text, rec = apply_zone_edits(text, zones)
    return text, gid, rec, [x.uuid for x in [*vias, *tracks]]


def test_the_cut_splits_nothing_and_is_taken_back_exactly(tmp_path):
    path = make(tmp_path, C4, planes(), [clamp(), jack(), FAR_VIA])
    old = path.read_text()
    text, gid, rec, ids = _write(path, io(path)["preview"])
    path.write_text(text)
    assert [len(z.fills["In2.Cu"]) for z in load_board(path).zones if z.net == "+3V3"] == [1]
    assert not [f for f in analyse(path)[1]["findings"] if f["check"] == "io_ground" and f["key"] == "D1"]
    back, skipped = restore_zones(remove_items(text, ids, gid)[0], rec)
    assert back == old and not skipped


@pytest.mark.skipif(kicad_cli() is None, reason="kicad-cli not installed")
def test_kicad_passes_the_via_with_its_cut_and_not_without(tmp_path):
    path = make(tmp_path, C4, planes(), [clamp(), jack(), FAR_VIA])
    p = io(path)["preview"]
    assert all(r["ok"] for r in verify(path, _vias_of(p), _tracks_of(p), _zones_of(p)).values())
    assert not all(r["ok"] for r in verify(path, _vias_of(p), _tracks_of(p)).values())


def test_a_rejected_cut_is_planned_elsewhere(tmp_path):
    path = make(tmp_path, C4, planes(), [clamp(), jack(), FAR_VIA])
    ctx = context(path)
    fs = checked(path, "check_io_ground")
    first = plan_fixes(ctx, fs, set())[fs[0].id]
    again = plan_fixes(ctx, fs, {e.key for e in first.zone_edits})[fs[0].id]
    assert again.vias and math.dist(again.vias[0].at, first.vias[0].at) > 0


# ---- where a via is worth it ------------------------------------------------------------------------------


def far_pads(path) -> set[str]:
    """The pin names of J1's ground pads that are told to be far from a via."""
    names = {p.uuid: p.pinfunction for p in load_board(path).pads}
    return {names[u] for f in checked(path, "check_io_ground", Setup(connectors={"J1": "cable"})) if f.key == "J1" for u in f.item_uuids}


@pytest.mark.parametrize("lib, tab, wanted", [("Connector_JST:JST_PH_4", "MountPin", False), ("Connector_JST:JST_PH_4", "MP", False), ("Connector_JST:JST_SH_4", "MP2", False),
                                              ("Connector_USB:USB_Micro-B", "MP", True), ("Connector_RJ:RJ45_X", "MP", True), ("Connector_HDMI:HDMI_A", "MP", True),
                                              ("Connector_JST:JST_PH_4", "SHIELD", True), ("Connector_JST:JST_PH_4", "GND", True)])
def test_a_tab_that_only_holds_the_housing_needs_no_via(tmp_path, lib, tab, wanted):
    con = part("J1", (20, 20), (0, 0, AUX, "1"), (0, 2, "GND", "2"), (4, 5, "GND", tab), lib=lib)
    names = far_pads(make(tmp_path, C4, GND_IN, [con, FAR_VIA]))
    assert "2" in names and (tab in names) == wanted  # the ground contact stays either way


def test_a_pad_in_a_pour_with_a_via_close_by_is_grounded_well(tmp_path):
    con = part("J1", (20, 20), (0, 0, AUX, "1"), (0, 2, "GND", "2"), lib=CON)
    pour = {**GND_IN, "F.Cu": [("GND", [(15, 21.6, 25, 26)])]}
    via = ("via", "GND", (21.6, 22))  # its edge is 1.0 mm from the pad's edge, 1.3 with the via's radius
    assert "2" in far_pads(make(tmp_path, C4, pour, [con, FAR_VIA]))
    assert "2" not in far_pads(make(tmp_path, C4, pour, [con, via, FAR_VIA], name="near"))
    beside = ("via", "GND", (21.8, 22))
    assert "2" not in far_pads(make(tmp_path, C4, pour, [con, beside, FAR_VIA], name="poured"))
    assert "2" in far_pads(make(tmp_path, C4, GND_IN, [con, beside, FAR_VIA], name="bare"))  # as near, but no copper leads there


def test_the_way_is_measured_along_the_copper(tmp_path):
    con = part("J1", (20, 20), (0, 0, AUX, "1"), (0, 2, "GND", "2"), lib=CON)
    via = ("via", "GND", (21.8, 22))
    split = {**GND_IN, "F.Cu": [("GND", [(15, 21.6, 20.9, 26)]), ("GND", [(21.1, 21.6, 25, 26)])]}  # a gap between the pad and the via
    assert "2" in far_pads(make(tmp_path, C4, split, [con, via, FAR_VIA]))
    ctx = context(make(tmp_path, C4, {**GND_IN, "F.Cu": [("GND", [(15, 21.6, 25, 26)])]}, [con, via, FAR_VIA], name="open"))
    pad = next(p for p in ctx.board.pads if p.net == "GND" and p.footprint == "J1")
    assert copper_ways(ctx, pad, ground_holes(ctx, "GND", "F.Cu"), 3.0) == [pytest.approx(1.2, abs=0.11)]


def test_several_vias_count_together(tmp_path):
    con = part("J1", (20, 20), (0, 0, AUX, "1"), (0, 2, "GND", "2"), lib=CON)
    pour = {**GND_IN, "F.Cu": [("GND", [(10, 21.6, 30, 30)])]}
    ring = [("via", "GND", at) for at in ((22.4, 22), (17.6, 22), (20, 24.4))]  # each about 1.8 mm away
    assert "2" in far_pads(make(tmp_path, C4, pour, [con, ring[0], FAR_VIA]))
    assert "2" not in far_pads(make(tmp_path, C4, pour, [con, *ring, FAR_VIA], name="ring"))


def test_several_vias_farther_off_do_for_a_clamp_on_a_supply_and_not_on_a_signal_line(tmp_path):
    pour = {**GND_IN, "F.Cu": [("GND", [(10, 20.6, 30, 30)])]}
    ring = [("via", "GND", at) for at in ((22.4, 21), (17.6, 21), (20, 23.4))]
    assert checked(make(tmp_path, C4, pour, [clamp(), jack(), *ring, FAR_VIA]), "check_io_ground")
    assert not checked(make(tmp_path, C4, pour, [clamp(net="+5V"), jack(net="+5V"), *ring, FAR_VIA], name="supply"), "check_io_ground")
    near = ("via", "GND", (21.8, 21))
    assert not checked(make(tmp_path, C4, pour, [clamp(), jack(), near, FAR_VIA], name="near"), "check_io_ground")


def test_a_track_to_a_via_is_a_way_as_well(tmp_path):
    con = part("J1", (20, 20), (0, 0, AUX, "1"), (0, 2, "GND", "2"), lib=CON)
    via, track = ("via", "GND", (21.8, 22)), ("seg", "F.Cu", "GND", (20, 22), (21.8, 22))
    assert "2" in far_pads(make(tmp_path, C4, GND_IN, [con, via, FAR_VIA]))
    assert "2" not in far_pads(make(tmp_path, C4, GND_IN, [con, via, track, FAR_VIA], name="track"))


def test_a_second_via_only_for_a_pad_that_the_first_does_not_reach(tmp_path):
    pour = lambda *rects: {**GND_IN, "F.Cu": [("GND", list(rects))]}  # noqa: E731
    con = lambda dx: part("J1", (20, 20), (0, 0, AUX, "1"), (0, 2, "GND", "2"), (dx, 2, "GND", "3"), lib=CON)  # noqa: E731
    n = lambda path: len(io(path, "J1", Setup(connectors={"J1": "cable"}))["preview"]["vias"])  # noqa: E731
    assert n(make(tmp_path, C4, pour((15, 21.6, 32, 26)), [con(2.4), FAR_VIA])) == 1
    assert n(make(tmp_path, C4, pour((15, 21.6, 32, 26)), [con(8), FAR_VIA], name="apart")) == 2


@pytest.mark.parametrize("ohm, far, wanted", [("560", "SIG", False), ("100", "SIG", False), ("33", "SIG", True), ("10k", "+3V3", True)])
def test_a_clamp_behind_a_large_series_resistor_is_slow(tmp_path, ohm, far, wanted):
    chip = part("U1", (30, 20), (0, 0, AUX, "PA0"), (0, 1, "+3V3", "VDD"), (0, 2, "GND", "VSS"), value="MCU")
    r = part("R1", (16, 26), (0, 0, AUX), (1, 0, far), value=ohm, lib="Resistor_SMD:R_0402")
    fs = checked(make(tmp_path, C4, GND_IN, [clamp(), chip, r, FAR_VIA]), "check_io_ground")
    assert any(f.key == "D1" for f in fs) == wanted
    at_plug = checked(make(tmp_path, C4, GND_IN, [clamp(), chip, r, jack(), FAR_VIA], name="plug"), "check_io_ground")
    assert any(f.key == "D1" for f in at_plug)  # the line leaves the board before the resistor


def test_no_pour_is_cut_for_a_small_gain(tmp_path):
    via = ("via", "GND", (21.8, 21))  # 1.2 mm from the clamp's pad, but no copper leads there
    f = io(make(tmp_path, C4, planes(), [clamp(), jack(), via, FAR_VIA]))
    pads = f["extra"]["pads"]
    assert pads[0]["d"] == pytest.approx(1.2, abs=0.05)
    p = f["preview"] or {}
    assert all(1.2 - v_reach >= CUT_GAIN_MM - 0.01 for v_reach in [p.get("after", 0.0)]) if p.get("vias") else "too little gain" in reason(f)


@pytest.mark.parametrize("value, lib, wanted", [("1n", "x:C", True), ("1u", "x:C", True), ("10u", "x:C", False), ("470n", "x:CP_EIA_Tantalum", False)])
def test_only_a_capacitor_that_filters_fast_noise_counts(tmp_path, value, lib, wanted):
    c = part("C1", (17, 20), (0, 0, AUX, "1"), (0, 1, "GND", "2"), value=value, lib=lib)
    assert bool(checked(make(tmp_path, C4, GND_IN, [c, jack(), FAR_VIA]), "check_io_ground")) == wanted


def test_a_board_without_pours_says_why_nothing_is_found(tmp_path):
    c = part("C1", (17, 20), (0, 0, AUX, "1"), (0, 1, "GND", "2"), value="1n", lib="x:C")
    r = analyse(make(tmp_path, ["F.Cu", "B.Cu"], {}, [c, jack()]))[1]
    assert any(w["code"] == "io_ground_not_checked" and "C1" in w["message"] and "no other layer has a GND pour" in w["message"] for w in r["warnings"])


def test_the_shell_of_a_screened_connector_is_not_served_by_vias_farther_off(tmp_path):
    pour = {**GND_IN, "F.Cu": [("GND", [(10, 21.6, 30, 30)])]}
    ring = [("via", "GND", at) for at in ((22.4, 22), (17.6, 22), (20, 24.4))]
    usb = lambda pin: part("J1", (20, 20), (0, 0, AUX, "1"), (0, 2, "GND", pin), lib="Connector_USB:USB_Micro-B")  # noqa: E731
    assert far_pads(make(tmp_path, C4, pour, [usb("SHIELD"), *ring, FAR_VIA])) == {"SHIELD"}
    assert not far_pads(make(tmp_path, C4, pour, [usb("GND"), *ring, FAR_VIA], name="pin"))
