"""Rules with a known right answer, most of them faults found on real boards: advice that would do
harm, advice that would do nothing, and faults that were passed over in silence."""

from __future__ import annotations

import numpy as np
import pytest
from shapely.geometry import box

from emc_advisor.analysis import analyse, build_context
from emc_advisor.board import load_board
from emc_advisor.checks import _loops_of, _stitch_cap, parse_farads
from emc_advisor.fixes import Placer, design_rules
from emc_advisor.project import Setup

from .test_return_path import C4, FAR, FULL, GND, P3, SCK, change, make

SOLID = {"In1.Cu": [GND], "In2.Cu": [GND]}


def findings(path, check=None, setup=None) -> list[dict]:
    _, r = analyse(path, setup)
    assert not r["errors"], r["errors"]
    return [f for f in r["findings"] if check in (None, f["check"])]


def context(path, setup=None):
    return build_context(load_board(path), setup or Setup())[0]


def part(ref, at, *pins, value="", lib="x:part"):
    return ("fp", ref, value or ref, lib, at, list(pins))


def cap(ref, at, a, b, value="10uF"):
    return part(ref, at, (-0.5, 0, a), (0.5, 0, b), value=value, lib="x:C_0805")


def coil(ref, at, a, b):
    return part(ref, at, (-1.5, 0, a), (1.5, 0, b), value="10uH", lib="x:L_4x4")


# ---- values ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text, farads", [("C10uF", 10e-6), ("4u7", 4.7e-6), ("0402_100nF/16V", 1e-7), ("C_0805_4.7uF_25V", 4.7e-6), ("22pF", 22e-12),
                                          ("1n5", 1.5e-9), ("100", None), ("~", None), ("CAP", None)])
def test_capacitor_values(text, farads):
    assert parse_farads(text) == (None if farads is None else pytest.approx(farads))


# ---- 1. isolation: nothing goes towards the barrier ----------------------------------------------------


def isolated(tmp_path, gap=4.0):
    """Secondary GND on the left, a primary side with its own return on the right, a transformer between."""
    left, right = 30 - gap / 2, 30 + gap / 2
    planes = {"In1.Cu": [("GND", [(1, 1, left, 39)]), ("PGND", [(right, 1, 49, 39)])], "B.Cu": [("GND", [(1, 1, left, 39)])]}
    return make(tmp_path, C4, planes, [
        part("T1", (30, 20), (-5, -2, "SEC", "SA"), (-5, 2, "GND", "SB"), (5, -2, "PRI", "AA"), (5, 2, "PGND", "AB"), value="FLYBACK", lib="Transformer:EE16"),
        part("U1", (45, 10), (0, 0, "+12V", "VIN", "power_in"), (0, 1, "PGND", "GND", "power_in"), (0, 2, "PRI", "DRAIN")),
        part("U2", (12, 10), (0, 0, "+3V3", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, SCK, "SCK")),
        part("D1", (20, 30), (0, 0, "SEC", "A"), (2, 0, "+3V3", "K")),
        cap("C1", (13, 10), "+3V3", "GND"), cap("C2", (46, 10), "+12V", "PGND"),
        ("seg", "F.Cu", SCK, (12, 12), (27, 12)), ("via", "GND", (3, 3))])


def test_no_new_copper_comes_closer_to_the_other_side_than_any_is_now(tmp_path):
    path = isolated(tmp_path)
    ctx = context(path)
    assert ctx.isolation.status == "likely" and ctx.barrier_gap() == pytest.approx(4.0, abs=0.01)
    placer = Placer(ctx, design_rules(ctx.board))
    xs = np.arange(20, 31, 0.1)
    ok = placer.legal_points(xs, np.full(len(xs), 36.0), "GND", 0.6, 0.3)
    assert ok.any() and xs[ok].max() + 0.3 <= 28.0 + 1e-6
    reg = placer.region((27, 36), 3, "GND", 0.6, 0.3, [])
    assert not reg.is_empty and reg.bounds[2] + 0.3 <= 28.0 + 1e-6
    assert not placer.region((30, 20), 2, "GND", 0.6, 0.3, []).area  # under the transformer


def test_no_capacitor_or_fill_is_proposed_across_the_barrier(tmp_path):
    path = isolated(tmp_path)
    ctx = context(path)
    assert ctx.split({"GND"}, {"PGND"})
    assert _stitch_cap(ctx, SCK, {"GND"}, {"PGND"}, (30, 12))["withheld"]
    for f in findings(path):
        assert "between GND and PGND" not in f["fix"] and "fill the void" not in f["fix"].lower()


def test_where_the_ground_is_not_recognised_nothing_is_added(tmp_path):
    ctx = context(isolated(tmp_path))
    ctx.ground_nets = {"GND"}  # as if no rule had recognised PGND
    ctx._barriers = {}
    assert ctx.barrier("PGND").contains(box(0, 0, 60, 40)) and ctx.barrier("NO_SUCH_NET").contains(box(0, 0, 60, 40))
    assert not ctx.barrier("GND").intersects(box(1, 1, 20, 9))


# ---- 2. an antenna is not a gap ------------------------------------------------------------------------


def test_a_printed_antenna_gets_no_plane_advice(tmp_path):
    feed = (1, 1, 40, 39)
    planes = {"In1.Cu": [("GND", [feed])], "In2.Cu": [("GND", [feed])]}
    path = make(tmp_path, C4, planes, [part("AE1", (55, 20), (0, 0, "ANT_2G4"), lib="RF_Antenna:Printed"), part("U1", (20, 20), (0, 0, "ANT_2G4", "RF")),
                                       ("seg", "F.Cu", "ANT_2G4", (20, 20), (40, 20)), ("seg", "F.Cu", "ANT_2G4", (40.0, 20), (55, 20)), FAR])
    assert not [f for f in findings(path) if "ANT_2G4" in f["nets"] and f["check"] in ("return_gap", "return_via", "edge_decap")]


# ---- 3. hot loops, by topology --------------------------------------------------------------------------


def buck(at=(20, 20)):
    return part("U1", at, (0, 0, "+12V", "VIN", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "BUCK_SW", "SW", "output"), (2, 1, "FB", "FB"))


def test_a_converter_with_no_input_cap_is_told_to_add_one(tmp_path):
    # the only +12V capacitor sits at the amplifier U2, 25 mm away: it is U2's, and stays there
    path = make(tmp_path, C4, SOLID, [buck(), coil("L1", (25, 20), "BUCK_SW", "+3V3"), part("D1", (22, 22), (0, 0, "BUCK_SW", "K"), (2, 0, "GND", "A")),
                                      part("U2", (46, 20), (0, 0, "+12V", "PVDD", "power_in"), (0, 1, "GND", "GND", "power_in")), cap("C2", (45, 20), "+12V", "GND"),
                                      cap("C5", (28, 20), "+3V3", "GND")])
    f, = findings(path, "hot_loop")
    assert "no input capacitor" in f["title"] and f["fix"].startswith("Add an input capacitor")
    assert "Move" not in f["fix"] and "C2" not in f["fix"]
    assert not [x for x in findings(path, "edge_decap") if "U1" in x["refs"]]  # the same fault, said once


def test_a_buck_loop_runs_through_its_catch_diode(tmp_path):
    near = [buck(), coil("L1", (30, 12), "BUCK_SW", "+3V3"), cap("C1", (18.5, 20), "+12V", "GND"), cap("C5", (33, 12), "+3V3", "GND")]
    tight = context(make(tmp_path, C4, SOLID, [*near, part("D1", (22, 21.5), (0, 0, "BUCK_SW", "K"), (0, 1, "GND", "A"))]))
    wide = context(make(tmp_path, C4, SOLID, [*near, part("D1", (34, 20), (0, 0, "BUCK_SW", "K"), (0, 6, "GND", "A"))], name="w"))
    a, b = (_loops_of(c)["U1"][0] for c in (tight, wide))
    assert a["topology"] == b["topology"] == "buck"
    assert "D1" in {p.footprint for p in b["ring"]} and a["area"] < 25 < b["area"]


def boost(diode_x, cap_at, inductor=True):
    pins = [(0, 0, "VIN", "VIN", "power_in"), (0, 1, "GND", "PGND", "power_in"), (2, 0, "BST_SW", "SW", "output"), (2, 1, "FB", "FB")]
    return [part("U1", (20, 20), *pins, value="TPS61088"), cap("C1", (18.5, 20), "VIN", "GND"), *([coil("L1", (20, 14), "VIN", "BST_SW")] if inductor else []),
            part("D1", (diode_x, 20), (0, 0, "BST_SW", "A"), (2, 0, "VOUT", "K"), value="SS34", lib="Diode_SMD:D_SMA"), cap("C2", cap_at, "VOUT", "GND", "22uF")]


@pytest.mark.parametrize("inductor", [True, False])
def test_a_boost_is_judged_on_its_output_loop(tmp_path, inductor):
    # the input capacitor is tight; the pulsed current runs switch, diode, output cap, ground
    high = [1.4, 0.05, 0.05]  # the plane is far below; at 0.1 mm even this loop would pass
    f, = findings(make(tmp_path, C4, SOLID, boost(43, (45, 27), inductor), gaps=high), "hot_loop")
    assert {"U1", "D1", "C2"} <= set(f["refs"]) and "C1" not in f["refs"]
    assert not findings(make(tmp_path, C4, SOLID, boost(23.5, (25, 21.5), inductor), gaps=high, name="t"), "hot_loop")


def test_an_inverting_converter_may_close_its_loop_straight_to_the_negative_output(tmp_path):
    pins = [(0, 0, "+12V", "VIN", "power_in"), (0, 1, "-5V", "GND", "power_in"), (2, 0, "INV_SW", "SW", "output")]
    base = [part("U1", (20, 20), *pins), coil("L1", (28, 20), "INV_SW", "GND"), cap("C1", (18.5, 26), "+12V", "GND"), cap("C2", (24, 29), "-5V", "GND")]
    long, = _loops_of(context(make(tmp_path, C4, SOLID, base)))["U1"]
    short, = _loops_of(context(make(tmp_path, C4, SOLID, [*base, cap("C3", (18.5, 20.5), "+12V", "-5V")], name="s")))["U1"]
    assert long["topology"] == short["topology"] == "inverting"
    assert short["cap"].ref == "C3" and short["area"] < long["area"]


def test_a_bridge_of_separate_transistors_is_not_blamed_on_its_driver(tmp_path):
    drv = part("U1", (20, 20), (0, 0, "+10V", "VCC", "power_in"), (0, 1, "GND", "COM", "power_in"), (2, 0, "PH_SW", "VS", "output"))
    fets = [part("Q1", (28, 18), (0, 0, "VBUS", "D"), (2, 0, "PH_SW", "S"), (0, 1, "GH", "G")), part("Q2", (28, 24), (0, 0, "PH_SW", "D"), (2, 0, "GND", "S"), (0, 1, "GL", "G"))]
    ctx = context(make(tmp_path, C4, SOLID, [drv, *fets, cap("C1", (50, 35), "+10V", "GND"), cap("C2", (26, 18), "VBUS", "GND"), coil("L1", (36, 20), "PH_SW", "+3V3"), cap("C3", (40, 20), "+3V3", "GND")]),
                  Setup(roles={"PH_SW": "switch_node", "VBUS": "power"}))
    loops = _loops_of(ctx)
    assert "U1" not in loops and {"Q1", "Q2", "C2"} == {p.footprint for p in loops["Q1"][0]["ring"]}
    assert not ctx.not_checked


# ---- one problem, one place in the list ------------------------------------------------------------------


@pytest.mark.parametrize("chs", [("CH1", "CH2", "CH3"), ("Bridge A", "Bridge B", "Bridge C")])
def test_copies_of_a_block_take_one_place_and_say_which_they_are(tmp_path, chs):
    slot = {"In1.Cu": [("GND", [(1, 1, 28, 39), (32, 1, 59, 39)])], "In2.Cu": [GND]}
    segs = [("seg", "F.Cu", f"/{ch}/SPI_SCK", (10, 6 + 6 * i), (50, 6 + 6 * i)) for i, ch in enumerate(chs, 1)] + [("seg", "F.Cu", f"/{chs[0]}/SPI_MOSI", (10, 30), (50, 30))]
    fs = findings(make(tmp_path, C4, slot, [*segs, FAR]), "return_gap")
    shown, = [f for f in fs if not f["folded"]]
    # SPI_MOSI crosses the same opening 6 mm from the last copy: one hole, one place, and it is named inside
    assert len(fs) == 4 and {m["id"] for m in shown["group"]["members"]} == {f["id"] for f in fs}
    assert "SPI_MOSI: 4 mm" in shown["group"]["title"] and "SPI_MOSI: 4 mm" in shown["group"]["note"]  # one of its name, so without its sheet
    sck = [f for f in fs if "SPI_SCK" in f["title"]]
    assert {f["title"].split(" crosses")[0] for f in sck} == {f"{ch}/SPI_SCK" for ch in chs}
    assert {f["merged_into"] for f in sck if f["folded"]} == {next(f["id"] for f in sck if not f["folded"])}


def test_a_gap_and_a_layer_change_on_one_net_take_one_place(tmp_path):
    slot = {"In1.Cu": [("GND", [(1, 1, 22, 39), (26, 1, 59, 39)])], "In2.Cu": [GND]}
    fs = findings(make(tmp_path, C4, slot, [*change(), FAR]))
    assert {f["check"] for f in fs} >= {"return_gap", "return_via"}
    assert len([f for f in fs if f["check"] in ("return_gap", "return_via") and not f["folded"]]) == 1


# ---- roles that matter to one check only -------------------------------------------------------------------


def test_a_gate_trace_is_checked_for_gaps_and_for_switching_copper_above_it(tmp_path):
    slot = {"In1.Cu": [("GND", [(1, 1, 28, 39), (32, 1, 59, 39)])]}
    roles = Setup(roles={"GH": "gate_drive", "PH_SW": "switch_node"})
    path = make(tmp_path, C4, slot, [("seg", "F.Cu", "GH", (10, 20), (50, 20)), FAR])
    assert [f["nets"] for f in findings(path, "return_gap", roles)] == [["GH"]]
    beside = make(tmp_path, C4, {"F.Cu": [("PH_SW", [(20, 21, 24, 24)])]}, [("seg", "F.Cu", "GH", (10, 20.6), (30, 20.6)), FAR], name="b2")
    above = make(tmp_path, C4, {"F.Cu": [("PH_SW", [(20, 19, 24, 22)])]}, [("seg", "In1.Cu", "GH", (10, 20.6), (30, 20.6)), FAR], name="a2")
    assert not findings(beside, "switch_node", roles)
    f, = findings(above, "switch_node", roles)
    assert "GH" in f["nets"]


# ---- 4. decoupling: nothing silent, nothing imagined --------------------------------------------------------


def chip(ref="U3", at=(20, 20), vdd="VDD"):
    return part(ref, at, (0, 0, "+3V3", vdd, "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, SCK, "SCK"))


def decap(path):
    return [f for f in findings(path, "edge_decap") if f["metric_name"].startswith("pin to")]


def test_a_supply_pin_with_no_capacitor_at_all_is_reported(tmp_path):
    f, = decap(make(tmp_path, C4, SOLID, [chip(), part("J1", (50, 20), (0, 0, "+3V3", "1"))]))
    assert f["title"] == "U3.VDD has no decoupling cap at all"
    assert not decap(make(tmp_path, C4, SOLID, [chip()], name="u"))  # the only pad of its net, and no trace: not in use


def test_a_larger_capacitor_next_to_the_pin_counts(tmp_path):
    assert not decap(make(tmp_path, C4, SOLID, [chip(), cap("C1", (18.5, 20), "+3V3", "GND", "4.7uF"), cap("C2", (45, 20), "+3V3", "GND", "100nF")]))


def test_a_tiny_rf_bypass_does_not_serve_a_supply_pin_but_an_unreadable_value_may(tmp_path):
    assert decap(make(tmp_path, C4, SOLID, [chip(), cap("C1", (18.5, 20), "+3V3", "GND", "47pF")]))
    assert not decap(make(tmp_path, C4, SOLID, [chip(), cap("C1", (18.5, 20), "+3V3", "GND", "CAP")], name="u"))


def test_a_far_capacitor_that_serves_another_chip_is_left_there(tmp_path):
    path = make(tmp_path, C4, SOLID, [chip(), chip("U4", (40, 20)), cap("C1", (38.5, 20), "+3V3", "GND")])
    f, = [f for f in decap(path) if "U3" in f["refs"]]
    assert "C1 sits closer to U4: leave it there" in f["explanation"]


def test_an_unfitted_capacitor_does_not_count_and_a_control_pin_is_no_supply(tmp_path):
    assert decap(make(tmp_path, C4, SOLID, [chip(), cap("C1", (18.5, 20), "+3V3", "GND", "100nF DNP")]))
    assert not decap(make(tmp_path, C4, SOLID, [chip(vdd="EN")], name="en"))


# ---- 5. fast nets between connectors -------------------------------------------------------------------------


def usb(ref, at, net="VBUS"):
    return part(ref, at, *[(dx, 0, n) for dx, n in enumerate(["GND", net])], value="USB_C", lib="Connector_USB:USB_C")


def test_running_between_connectors_is_a_sentence_on_a_gap_and_only_for_confirmed_cables(tmp_path):
    slot = {"In1.Cu": [("GND", [(1, 1, 28, 39), (32, 1, 59, 39)])]}
    items = [usb("J1", (5, 20)), usb("J2", (50, 20)), ("seg", "F.Cu", SCK, (10, 20), (45, 20)), FAR]
    path = make(tmp_path, C4, slot, items)
    cables = Setup(connectors={"J1": "cable", "J2": "cable"})
    one_only = Setup(connectors={"J1": "cable"})

    def gap(setup, p=path):
        f, = [f for f in findings(p, "return_gap", setup) if SCK in f["nets"]]
        return f

    assert "runs between cable connectors J1 and J2" in gap(cables)["explanation"]
    assert "between cable connectors" not in gap(None)["explanation"] + gap(one_only)["explanation"]
    assert gap(cables)["id"] == gap(None)["id"] and gap(cables)["severity"] == gap(None)["severity"]
    # a solid plane: nothing to say, confirmed or not
    solid = make(tmp_path, C4, SOLID, items, name="s")
    assert not [f for f in findings(solid, setup=cables) if "between" in f["title"] or "between cable" in f["explanation"]]
    # the net behind a series resistor on J1 is J1's own bus
    own = make(tmp_path, C4, slot, [usb("J1", (5, 20), "USB_X"), usb("J2", (50, 20)), part("R1", (8, 25), (0, 0, "USB_X"), (1, 0, SCK), value="22R", lib="x:R_0402"),
                                    ("seg", "F.Cu", SCK, (10, 20), (45, 20)), FAR], name="o")
    assert "between cable connectors" not in gap(cables, own)["explanation"]


# ---- 6. no plane at all is one fault of the board ----------------------------------------------------------------


def test_a_board_without_a_pour_gets_one_finding(tmp_path):
    nets = [SCK, "SPI_MOSI", "SPI_MISO", "I2S_BCLK"]
    items = [x for i, n in enumerate(nets) for x in change(net=n, y=8 + 6 * i)] + [FAR]
    f, = [f for f in findings(make(tmp_path, C4, {}, items)) if f["check"] in ("return_gap", "return_via")]
    assert f["title"] == "No ground or power pour on this board" and "fill the void" not in f["fix"].lower()
    assert set(f["nets"]) == set(nets)


def test_a_layer_with_no_plane_next_to_it_is_reported_once_and_asks_for_no_via(tmp_path):
    # SIG / GND / (nothing) / SIG: from B.Cu the return is on In1 as well, the plane F.Cu uses
    items = [x for i, n in enumerate([SCK, "SPI_MOSI", "SPI_MISO"]) for x in change(net=n, y=8 + 6 * i)] + [FAR]
    f, = [f for f in findings(make(tmp_path, C4, {"In1.Cu": [GND]}, items)) if f["check"] in ("return_gap", "return_via")]
    assert f["title"].startswith("B.Cu has almost no ground or power plane") and f["layers"] == ["B.Cu"]


def test_a_plane_with_many_slots_keeps_its_findings_per_net(tmp_path):
    # most of the fast track is over slots, but there is a plane: say which nets cross them
    slots = {"In1.Cu": [("GND", [(1, 1, 20, 39), (40, 1, 59, 39)])], "In2.Cu": [GND]}
    items = [x for i, n in enumerate([SCK, "SPI_MOSI"]) for x in [("seg", "F.Cu", n, (18, 8 + 6 * i), (42, 8 + 6 * i))]] + [FAR]
    fs = findings(make(tmp_path, C4, slots, items), "return_gap")
    assert sorted(f["nets"] for f in fs) == [["SPI_MOSI"], [SCK]]


def test_a_slotted_plane_is_recognised_without_a_board_outline(tmp_path):
    slots = {"In1.Cu": [("GND", [(1, 1, 20, 39), (40, 1, 59, 39)])]}
    items = [("seg", "F.Cu", n, (18, y), (42, y)) for n, y in ((SCK, 8), ("SPI_MOSI", 14))] + [FAR]
    p = make(tmp_path, C4, slots, items)
    p.write_text("\n".join(l for l in p.read_text().splitlines() if "gr_rect" not in l))
    assert load_board(p).outline is None
    assert sorted(f["nets"] for f in findings(p, "return_gap")) == [["SPI_MOSI"], [SCK]]


# ---- 7. a pour of an unknown net is not "no copper" -----------------------------------------------------------------


def test_an_unidentified_pour_is_named_not_called_a_gap(tmp_path):
    planes = {"In1.Cu": [("GND", [(1, 1, 25, 39)]), ("Net-(R28-Pad1)", [(25, 1, 59, 39)])]}
    path = make(tmp_path, C4, planes, [("seg", "F.Cu", SCK, (10, 20), (50, 20)), FAR])
    f, = findings(path, "return_gap")
    assert "R28" in f["title"] and "no ground or power copper" not in f["explanation"] and f["severity"] <= 0.15
    assert not [f for f in findings(path, "return_gap", Setup(roles={"Net-(R28-Pad1)": "ground"})) if "may not be a return" in f["title"]]


# ---- 8. a net's own pads -----------------------------------------------------------------------------------------------


def test_the_antipad_of_the_nets_own_connector_pin_is_no_gap(tmp_path):
    planes = {"In1.Cu": [("GND", [(1, 1, 38.7, 39), (38.7, 1, 59, 18.7), (38.7, 21.3, 59, 39)])]}
    pin = part("J1", (40, 20), (0, 0, SCK, "1", "passive", "thru_hole"), lib="Connector_PinHeader:1x01")
    assert not findings(make(tmp_path, C4, planes, [("seg", "F.Cu", SCK, (10, 20), (40, 20)), pin, FAR]), "return_gap")


# ---- 10. ties and capacitors between two supplies ---------------------------------------------------------------------------


def test_a_capacitor_between_two_supplies_is_seen(tmp_path):
    planes = {"In1.Cu": [P3], "In2.Cu": [("+5V", FULL)]}
    far = findings(make(tmp_path, C4, planes, [*change(), cap("C1", (38, 20), "+3V3", "+5V")]), "return_via")
    assert "C1, the nearest capacitor between them, is 8.00 mm away" in far[0]["explanation"]
    assert not findings(make(tmp_path, C4, planes, [*change(), cap("C1", (31, 21), "+3V3", "+5V")], name="n"), "return_via")


def test_a_zero_ohm_link_between_two_grounds_is_named(tmp_path):
    planes = {"In1.Cu": [GND], "In2.Cu": [("AGND", FULL)]}

    def link(x):
        return part("R9", (x, 20), (-0.5, 0, "GND"), (0.5, 0, "AGND"), value="0R", lib="Resistor_SMD:R_0805")

    f, = findings(make(tmp_path, C4, planes, [*change(), link(40)]), "return_via")
    assert "R9, a direct tie between them, is 10.00 mm away" in f["explanation"] and "only a capacitor" not in f["explanation"]
    assert not findings(make(tmp_path, C4, planes, [*change(), link(32)], name="n"), "return_via")
