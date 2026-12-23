"""No fix that can do harm, and no finding on a wrongly read pin: each rule with the neighbour that must still report.
The boards are synthetic; every case is told apart by pins, parts and wiring, never by the name of a real board."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from emc_advisor import checks
from emc_advisor.analysis import analyse, build_context
from emc_advisor.board import load_board
from emc_advisor.checks import ALL_CHECKS, _high_side_gate, _plug_in_board, check_return_via
from emc_advisor.fixes import Placer, design_rules, plan_fixes
from emc_advisor.project import Setup
from emc_advisor.roles import connector_candidates, part_kind

from .test_return_path import C4, FAR, GND, P3, SCK, change, make
from .test_roles_inference import board_of, roles_of, two
from .test_rules import SOLID, cap, coil, context, findings, part

THT = "thru_hole"


def checked(path, name, setup=None, **told):
    """The findings of one check, asked directly. ``told``: answers the user can give (loads, joined_grounds)."""
    ctx = context(path, setup)
    for k, v in told.items():
        setattr(ctx, k, v)
    return next(c for c in ALL_CHECKS if c.__name__ == name)(ctx)


def decaps(path) -> list[dict]:
    return [f for f in findings(path, "edge_decap") if f["metric_name"].startswith("pin to")]


# ---- B1. outputs on a connector ---------------------------------------------------------------------------


def motor_board(tmp_path):
    drv = part("U1", (20, 20), (0, 0, "+12V", "VM", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "PH_A", "OUTA"), (2, 1, "PH_B", "OUTB"), (2, 2, "PH_C", "OUTC"),
               (0, 2, "IN_A", "INHA"), (0, 3, "IN_B", "INHB"))
    j = part("J2", (30, 20), (0, 0, "PH_A", "1"), (0, 2, "PH_B", "2"), (0, 4, "PH_C", "3"), lib="TerminalBlock:Screw_1x03")
    return make(tmp_path, C4, SOLID, [drv, j, cap("C1", (18, 20), "+12V", "GND")])


def test_a_motor_phase_takes_no_filter_and_is_a_note(tmp_path):
    fs = [f for f in findings(motor_board(tmp_path), "connector") if f["nets"][0].startswith("PH_")]
    assert fs and all(f["list"] == "notes" and f["fix"].startswith("None: a motor phase takes no ferrite") for f in fs)


def test_a_class_d_output_still_reports_and_leaves_the_filter_to_the_amplifier(tmp_path):
    amp = part("U1", (20, 20), (0, 0, "PVDD", "PVDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "OUT+", "OUTP"), (2, 1, "OUT-", "OUTN"), (0, 2, "BC", "BCLK"))
    j = part("J2", (26, 20), (0, 0, "OUT+", "1"), (0, 2, "OUT-", "2"), lib="TerminalBlock:Screw_1x02")
    fs = [f for f in findings(make(tmp_path, C4, SOLID, [amp, j, cap("C1", (18.5, 20), "PVDD", "GND")]), "connector") if f["nets"][0].startswith("OUT")]
    assert fs and any(f["list"] == "main" for f in fs) and all("belongs to the amplifier's design" in f["fix"] for f in fs)


def test_an_unknown_load_asks_first_and_the_answer_brings_the_text(tmp_path):
    q = part("Q1", (20, 20), (0, 0, "HB", "D"), (0, 1, "G1", "G"), (0, 2, "OUT_X", "S"))
    p = part("Q2", (20, 26), (0, 0, "OUT_X", "D"), (0, 1, "G2", "G"), (0, 2, "GND", "S"))
    j = part("J2", (30, 20), (0, 0, "OUT_X", "1"), (0, 2, "GND", "2"), lib="TerminalBlock:Screw_1x02")
    path = make(tmp_path, C4, SOLID, [q, p, j, cap("C1", (18, 16), "HB", "GND")])
    setup = Setup(roles={"OUT_X": "switch_node"})
    f, = [f for f in checked(path, "check_connector", setup) if f.nets[0] == "OUT_X"]
    assert f.extra["fix_waits_for"]["kind"] == "load" and f.extra["fix_waits_for"]["ref"] == "J2" and "what J2 feeds" in f.fix
    f, = [f for f in checked(path, "check_connector", setup, loads={"J2": "motor"}) if f.nets[0] == "OUT_X"]
    assert "fix_waits_for" not in f.extra and f.fix.startswith("None")


def test_a_filter_on_a_supply_entry_is_still_asked_for(tmp_path):
    chip = part("U1", (30, 20), (0, 0, "+5V", "VIN", "power_in"), (0, 1, "GND", "GND", "power_in"))
    choke = part("L1", (28, 20), (-0.5, 0, "VBUS_RAW"), (0.5, 0, "+5V"), value="4.7uH", lib="x:L_0805")
    j = part("J1", (5, 20), (0, 0, "VBUS_RAW", "1"), (0, 2, "GND", "2"), value="Barrel_Jack", lib="Connector:Barrel_Jack")
    f, = [f for f in findings(make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [("VBUS_RAW", [(1, 1, 27, 39)])]}, [chip, choke, j, cap("C1", (32, 20), "+5V", "GND")]), "connector") if "VBUS_RAW" in f["nets"]]
    assert "L1" in f["title"] and "L1 next to J1" in f["fix"] and not f["extra"].get("fix_waits_for")


def test_a_resistor_in_a_branch_is_no_filter_of_the_line(tmp_path):
    chip = part("U1", (30, 20), (0, 0, "+3V3", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, SCK, "SCK"), (0, 3, "ALT", "PB1"))
    j = part("J1", (5, 20), (0, 0, SCK, "1"), (0, 2, "GND", "2"), lib="Connector:Conn_01x02")
    r = part("R1", (28, 22), (-0.5, 0, SCK), (0.5, 0, "ALT"), value="33", lib="x:R_0402")
    assert not [f for f in findings(make(tmp_path, C4, SOLID, [chip, j, r]), "connector") if "R1" in f["refs"] and "is" in f["title"] and "mm from" in f["title"]]


CON = "TerminalBlock:Screw_1x02"


def test_a_clamp_is_not_moved_away_from_what_it_protects(tmp_path):
    d = part("D1", (12, 20), (0, 0, "AUX", "A"), (0, 1, "GND", "K"), value="ESD5V0", lib="Diode_SMD:TVS")
    j = lambda ref, x: part(ref, (x, 20), (0, 0, "AUX", "1"), (0, 2, "GND", "2"), lib=CON)  # noqa: E731
    u = part("U1", (40, 30), (0, 0, "+3V3", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "AUX", "AIN"))
    f, = [f for f in findings(make(tmp_path, C4, SOLID, [d, j("J1", 9), j("J2", 50), u]), "connector") if "D1" in f["refs"]]
    assert "Leave D1" in f["fix"] and "J1" in f["fix"] and "right at J2" in f["fix"] and "Move" not in f["fix"]
    f, = [f for f in findings(make(tmp_path, C4, SOLID, [d, j("J2", 50), u], name="one"), "connector") if "D1" in f["refs"]]
    assert f["fix"].startswith("Move D1 next to J2")  # the neighbour: a clamp that stands at nothing


def test_a_clamp_array_stays_for_all_its_lines(tmp_path):
    d = part("U5", (12, 20), (0, 0, "AUX", "IO1"), (0, 1, "GND", "GND"), (0, 2, "AUX2", "IO2"), value="ESD array", lib="x:TVS_SOT23")
    near = part("J1", (9, 20), (0, 0, "AUX", "1"), (0, 2, "GND", "2"), lib=CON)
    far = part("J2", (50, 20), (0, 0, "AUX2", "1"), (0, 2, "GND", "2"), lib=CON)
    f, = [f for f in findings(make(tmp_path, C4, SOLID, [d, near, far]), "connector") if "AUX2" in f["nets"]]
    assert "Leave U5" in f["fix"] and "J1" in f["fix"]


def test_a_clamp_stays_at_its_transistors_and_a_filter_coil_at_its_stage(tmp_path):
    d = part("D1", (12, 20), (0, 0, "PACK", "K"), (0, 1, "RET", "A"), value="SMCJ70A", lib="Diode_SMD:D_SMC")
    q = part("Q1", (16, 20), (0, 0, "PACK", "D"), (0, 1, "G1", "G"), (0, 2, "LOAD", "S"))
    j = part("J2", (50, 20), (0, 0, "RET", "1"), (0, 2, "GND", "2"), lib=CON)
    f, = [f for f in findings(make(tmp_path, C4, SOLID, [d, q, j]), "connector") if "D1" in f["refs"]]
    assert "Leave D1" in f["fix"] and "Q1" in f["fix"]
    amp = part("U1", (10, 20), (0, 0, "PVDD", "PVDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "OUT+", "OUTP"), (2, 1, "OUT-", "OUTN"))
    j = part("J2", (50, 20), (0, 0, "SPK", "1"), (0, 2, "GND", "2"), lib=CON)
    f, = [f for f in findings(make(tmp_path, C4, SOLID, [amp, coil("L1", (16, 20), "OUT+", "SPK"), j], name="amp"), "connector") if "L1" in f["refs"]]
    assert "Leave L1" in f["fix"] and "Move" not in f["fix"]
    f, = [f for f in findings(make(tmp_path, C4, SOLID, [amp, coil("L1", (16, 20), "OUT+", "SPK"), j], name="as"), "connector", Setup(roles={"OUT+": "analog"})) if "L1" in f["refs"]]
    assert "Leave L1" in f["fix"]  # and where the output was read as an audio line


@pytest.mark.parametrize("role", ["clock", "fast_digital", "rf"])
def test_no_ferrite_and_no_capacitor_on_a_fast_line(tmp_path, role):
    u = part("U1", (40, 20), (0, 0, "+3V3", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "LINE", "PA1"))
    j = part("J1", (5, 20), (0, 0, "LINE", "1"), (0, 2, "GND", "2"), lib=CON)
    path = make(tmp_path, C4, SOLID, [u, j])
    for f in findings(path, setup=Setup(roles={"LINE": role})):
        if "LINE" in f["nets"]:
            assert "ferrite plus" not in f["fix"]
    f, = [f for f in findings(path, "connector", Setup(roles={"LINE": role}))]
    assert "low-capacitance ESD part" in f["fix"] and "No ferrite or capacitor" in f["fix"]
    f, = [f for f in findings(path, "connector", Setup(roles={"LINE": "analog"}))]
    assert "ferrite plus capacitor" in f["fix"]  # the neighbour: a slow line keeps its filter


# ---- B2. the inductor's distance is measured from what switches ---------------------------------------------


def half_bridge(tmp_path, q_x, l_x, driver_x=10):
    return make(tmp_path, C4, SOLID, [
        part("U1", (driver_x, 20), (0, 0, "+12V", "VCC", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "SWN", "SW"), (0, 3, "HG", "HO"), (0, 4, "LG", "LO"), (0, 5, "BST", "BST")),
        part("Q1", (q_x, 16), (0, 0, "+12V", "D"), (0, 1, "HG", "G"), (0, 2, "SWN", "S")), part("Q2", (q_x, 22), (0, 0, "SWN", "D"), (0, 1, "LG", "G"), (0, 2, "GND", "S")),
        coil("L1", (l_x, 20), "SWN", "+5V"), cap("C1", (q_x, 12), "+12V", "GND"), cap("C2", (l_x + 4, 20), "+5V", "GND"),
        ("seg", "F.Cu", "SWN", (driver_x, 22), (l_x, 22)), *(("seg", "F.Cu", "SWN", (driver_x, y), (l_x, y)) for y in np.arange(17, 28, 0.15).round(2))])


def test_a_drivers_sense_pin_is_not_what_switches(tmp_path):
    f, = checked(half_bridge(tmp_path, 40, 44), "check_switch_node")
    assert f.extra["switched_by"] in ("Q1", "Q2") and f.extra["pin_to_inductor_mm"] < 6 and "inductor" not in f.title


def test_a_transistor_far_from_the_inductor_still_reports(tmp_path):
    f, = checked(half_bridge(tmp_path, 15, 45), "check_switch_node")
    assert "inductor" in f.title and "Q" in f.fix and "closer together" in f.fix


def test_a_converter_with_internal_switches_is_measured_from_its_pin(tmp_path):
    u = part("U1", (10, 20), (0, 0, "+12V", "VIN", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "SWN", "SW"))
    f, = checked(make(tmp_path, C4, SOLID, [u, coil("L1", (45, 20), "SWN", "+5V"), *(("seg", "F.Cu", "SWN", (10, y), (45, y)) for y in np.arange(17, 28, 0.15).round(2))]), "check_switch_node")
    assert f.extra["switched_by"] == "U1" and "inductor" in f.title


# ---- B3. two grounds ----------------------------------------------------------------------------------------

TWO = {"In1.Cu": [("GND", [(1, 1, 30.4, 39)]), ("AGND", [(31, 1, 59, 39)])], "In2.Cu": [P3]}
AG = [part("U9", (50, 10), (0, 0, "+3V3", "VDD", "power_in"), (0, 1, "AGND", "AGND", "power_in"))]


def test_no_fix_where_a_via_stands_between_two_grounds(tmp_path):
    fs = checked(make(tmp_path, C4, TWO, [*change(), *AG]), "check_return_via")
    assert fs
    for f in fs:
        assert f.extra["fix_waits_for"] == {"kind": "grounds", "nets": ["AGND", "GND"]} and "GND" in f.title and " or " in f.title
        assert "Two grounds meet" in f.fix and not [s for s in f.shapes if s.style == "fix"]


def test_the_answer_or_a_single_ground_brings_the_fix_back(tmp_path):
    f, *_ = checked(make(tmp_path, C4, TWO, [*change(), *AG]), "check_return_via", joined_grounds=[frozenset({"GND", "AGND"})])
    assert "fix_waits_for" not in f.extra and "capacitor" in f.fix
    f, = checked(make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [P3]}, change(), name="one"), "check_return_via")
    assert "fix_waits_for" not in f.extra and "Add a stitching capacitor" in f.fix


TWO_SUPPLIES = {"In1.Cu": [("+5V", [(1, 1, 59, 39)])], "In2.Cu": [P3]}
V5 = part("U8", (50, 30), (0, 0, "+5V", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"))


def test_two_supplies_get_one_piece_of_advice(tmp_path):
    f, = checked(make(tmp_path, C4, TWO_SUPPLIES, [*change(), V5]), "check_return_via")
    assert f.fix.startswith("Keep the signal over one plane, or add two capacitors") and "one from +3V3 and one from +5V to GND" in f.fix.replace("one from +5V and one from +3V3", "one from +3V3 and one from +5V")
    assert "only if you choose that" in f.fix and "Add a stitching capacitor" not in f.fix and "from each to GND" in f.explanation
    assert f.extra["planes"] == [["+3V3"], ["+5V"]] and " between the " in f.title and f.extra["to_ground"] == ["GND"]
    # the neighbours: one capacitor joins a ground and a supply, and two grounds of one circuit
    f, = checked(make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [P3]}, change(), name="one"), "check_return_via")
    assert f.fix.startswith("Add a stitching capacitor") and "only if you choose" not in f.fix and f.extra["planes"] == [["+3V3"], ["GND"]]


TIE = part("R9", (50, 20), (-0.5, 0, "GND"), (0.5, 0, "AGND"), value="0R", lib="x:R_0402")


def two_caps(a, b, ga="GND", gb="GND"):
    return [cap("C1", a, "+5V", ga), cap("C2", b, "+3V3", gb)]


@pytest.mark.parametrize("parts, left", [
    (two_caps((30, 21.5), (30, 18)), False),
    (two_caps((30, 21.5), (30, 18))[:1], True),  # only one of the two
    (two_caps((30, 21.5), (30, 18), gb="AGND"), True),  # two different grounds, even if a 0R ties them somewhere
    (two_caps((30, 21.5), (30, 16.5)), True),  # one too far away
])
def test_a_capacitor_from_each_supply_to_one_ground_clears_it(tmp_path, parts, left):
    fs = checked(make(tmp_path, C4, TWO_SUPPLIES, [*change(), V5, *AG, TIE, *parts]), "check_return_via")
    assert bool(fs) == left


def test_the_pair_clears_a_reference_change_along_a_trace_too(tmp_path):
    planes = {"In1.Cu": [("+5V", [(1, 1, 30, 39)]), ("+3V3", [(30.05, 1, 59, 39)])], "In2.Cu": [GND]}
    run = [("seg", "F.Cu", SCK, (10, 20), (50, 20)), FAR, V5]
    for name, extra in ("none", []), ("both", two_caps((30, 21.5), (30, 18))):
        fs = [f for f in checked(make(tmp_path, C4, planes, [*run, *extra], name=name), "check_return_gap") if f.nets == [SCK]]
        assert not any("add two capacitors" in f.fix for f in fs) if extra else "add two capacitors" in fs[0].fix


def test_no_capacitor_where_the_supplies_share_no_ground(tmp_path):
    """+1V8 returns to AGND and +3V3 to GND, tied by 0R and then not tied (a possible isolation); last a supply with a high voltage."""
    planes = {"In1.Cu": [("+1V8", [(1, 1, 59, 39)])], "In2.Cu": [P3]}
    own = [part("U8", (50, 30), (0, 0, "+1V8", "VDD", "power_in"), (0, 1, "AGND", "GND", "power_in")), cap("C5", (45, 30), "+1V8", "AGND"),
           part("U7", (50, 10), (0, 0, "+3V3", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"))]
    f, = checked(make(tmp_path, C4, planes, [*change(), *own, TIE]), "check_return_via")
    assert f.fix == "Keep the signal over one plane." and f.extra["to_ground"] == [] and not [s for s in f.shapes if s.style == "fix"]
    ctx = context(make(tmp_path, C4, planes, [*change(), *own], name="split"))
    assert ctx.isolation.status == "possible" and not check_return_via(ctx) and checks._shared_grounds(ctx, {"+1V8", "+3V3"}) == []
    ctx = context(make(tmp_path, C4, TWO_SUPPLIES, [*change(), V5], name="hv"))
    assert checks._shared_grounds(ctx, {"+5V", "+3V3"}) == ["GND"]
    ctx._high_voltage = {"+5V": "its name"}
    f, = check_return_via(ctx)
    assert f.fix == "Keep the signal over one plane."


def test_two_shared_grounds_are_both_named(tmp_path):
    both = [cap(f"C{i}", (45 + i, 34), n, g) for i, (n, g) in enumerate((n, g) for n in ("+5V", "+3V3") for g in ("GND", "AGND"))]
    f, = checked(make(tmp_path, C4, TWO_SUPPLIES, [*change(), V5, *AG, TIE, *both]), "check_return_via")
    assert "to the same ground (AGND or GND)" in f.fix


def test_a_trace_from_one_supply_plane_to_another_gets_the_same_advice(tmp_path):
    split = lambda n: {"In1.Cu": [(n, [(1, 1, 30, 39)]), ("+3V3", [(30.05, 1, 59, 39)])], "In2.Cu": [GND]}  # noqa: E731
    texts = {}
    for n in ("+5V", "GND"):
        f, = [f for f in checked(make(tmp_path, C4, split(n), [("seg", "F.Cu", SCK, (10, 20), (50, 20)), FAR, V5], name=n.strip("+")), "check_return_gap") if f.nets == [SCK]]
        assert f.extra["reference_change"]["stitch_spot"]
        texts[n] = f.fix, [s.text for s in f.shapes if s.type == "label" and s.style == "fix"]
    fix, labels = texts["+5V"]
    assert "eep the signal over one plane, or add two capacitors" in fix and "dd a stitching capacitor" not in fix and labels == ["a capacitor from each supply to GND"]
    fix, labels = texts["GND"]
    assert "dd a stitching capacitor" in fix and "only if you choose" not in fix and labels[0].startswith("stitching cap ")


# ---- B4. a fix waits for its premise --------------------------------------------------------------------------

SLOTTED = {"In1.Cu": [("GND", [(1, 1, 28, 39), (32, 1, 59, 39)])], "In2.Cu": [GND]}


def test_a_guessed_net_holds_the_fix_and_one_click_brings_it(tmp_path):
    path = make(tmp_path, C4, SLOTTED, [("seg", "F.Cu", "DATA_MOSI", (10, 20), (50, 20)), FAR])
    ctx = context(path)
    role = ctx.roles["DATA_MOSI"]
    assert role.role in ("fast_digital", "clock") and not role.confirmed
    f, = checked(path, "check_return_gap")
    assert f.extra["fix_waits_for"]["nets"] == ["DATA_MOSI"] and "Confirm first that DATA_MOSI is" in f.fix
    f, = checked(path, "check_return_gap", Setup(roles={"DATA_MOSI": role.role}))
    assert "fix_waits_for" not in f.extra and f.fix.startswith("Fill the void")


def test_a_held_finding_gets_no_preview(tmp_path):
    path = make(tmp_path, C4, SOLID, [*change(net="DATA_MOSI"), FAR])
    ctx = context(path)
    fs = check_return_via(ctx)
    assert fs and all(f.extra.get("fix_waits_for") for f in fs) and not plan_fixes(ctx, fs, set())
    ctx = context(path, Setup(roles={"DATA_MOSI": "fast_digital"}))
    fs = check_return_via(ctx)
    assert fs and not fs[0].extra.get("fix_waits_for") and plan_fixes(ctx, fs, set())


# ---- B5. which pins are supplies ------------------------------------------------------------------------------


def chip(*pins, ref="U1", **kw):
    return part(ref, (20, 20), *((0, i, *p) for i, p in enumerate(pins)), **kw)


def bare(tmp_path, *parts, far=("+3V3", "+5V", "+12V")):
    """Parts on a board whose rails go somewhere else too, so that no supply counts as unused."""
    return decaps(make(tmp_path, C4, SOLID, [*parts, *(part(f"R{i}", (50, 5 + 4 * i), (0, 0, n), (1, 0, f"X{i}"), value="1k", lib="x:R_0402") for i, n in enumerate(far))]))


@pytest.mark.parametrize("pin, net, kind", [
    ("VBUS", "+12V", "input"),  # a measuring input beside the chip's own supply
    ("PG", "+5V", "power_in"), ("SYNCOUT", "+5V", "power_in"), ("PG/SYNC", "+5V", "power_in"),
    ("-VIN", "+5V", "power_in"), ("V-", "+5V", "power_in"),
])
def test_pins_that_are_no_supply_need_no_capacitor(tmp_path, pin, net, kind):
    fs = bare(tmp_path, chip(("+3V3", "VDD", "power_in"), ("GND", "GND", "power_in"), (net, pin, kind)), cap("C1", (18.5, 20), "+3V3", "GND"))
    assert not fs, [f["title"] for f in fs]


@pytest.mark.parametrize("pins", [
    [("+3V3", "VDD", "passive"), ("GND", "GND", "passive")],  # a supply pin typed passive
    [("+3V3", "VDD", "input"), ("GND", "GND", "power_in")],  # typed input, and no other supply pin on the chip
    [("+3V3", "VDD/SYNC", "power_in"), ("GND", "GND", "power_in")],
])
def test_real_supplies_still_report_whatever_their_type_says(tmp_path, pins):
    f, = bare(tmp_path, chip(*pins))
    assert "no decoupling cap" in f["title"] and f["refs"] == ["U1"] and f["extra"]["not_measured"]


@pytest.mark.parametrize("pins", [
    [("+5V", "VIN", "input"), ("+3V3", "VOUT", "output"), ("GND", "ADJ/GND", "power_in")],  # a regulator whose ground pin is its only power_in
    [("+5V", "VIN", "input"), ("+3V3", "VOUT", "output"), ("VREG", "VCC", "power_in"), ("GND", "GND", "power_in")],  # and one with a second supply
])
def test_a_regulators_input_typed_as_an_input_still_reports(tmp_path, pins):
    assert any("VIN" in f["title"] for f in bare(tmp_path, chip(*pins)))


def test_a_chip_without_pin_names_still_reports_a_far_capacitor(tmp_path):
    f, = bare(tmp_path, chip(("+3V3", "", ""), ("GND", "", ""), ("GND", "", "")), cap("C1", (45, 30), "+3V3", "GND"))
    assert f["refs"][0] == "U1" and f["metric_value"] > 20 and "100 nF" in f["fix"]


def test_a_far_capacitor_at_a_quiet_part_is_a_note(tmp_path):
    far = cap("C1", (45, 20), "+5V", "GND")
    vdd, gnd = ("+5V", "VDD", "power_in"), ("GND", "GND", "power_in")
    ldo = chip(("+5V", "VI", "power_in"), ("+3V3", "VO", "power_out"), gnd)
    f, = [f for f in bare(tmp_path, ldo, far) if "U1.VI" in f["title"]]
    assert f["list"] == "notes" and "linear regulator" in f["extra"]["quiet"] and "Fast changes" not in f["explanation"]
    f, = bare(tmp_path, chip(vdd, gnd, ("SDA", "SDA", "bidirectional"), ("SCL", "SCL", "input"), ("GND", "WP", "input")), far)
    assert f["list"] == "notes" and "memory" in f["extra"]["quiet"]
    led = part("D1", (30, 30), (0, 0, "LAMP", "A"), (0, 1, "GND", "K"), value="LED", lib="LED_SMD:LED_0603")
    gate = chip(vdd, gnd, ("STATE", "A", "input"), ("LAMP", "Y", "output"))
    f, = bare(tmp_path, gate, led, far)
    assert f["list"] == "notes" and "LED" in f["extra"]["quiet"]
    # the neighbours: a sensor on the same bus, a gate that also drives something else, a regulator without any capacitor
    f, = bare(tmp_path, chip(vdd, gnd, ("SDA", "SDA", "bidirectional"), ("SCL", "SCL", "input"), ("IRQ", "INT", "output")), far)
    assert "quiet" not in f["extra"]
    f, = bare(tmp_path, gate, led, part("J9", (50, 40), (0, 0, "LAMP", "1"), (0, 1, "GND", "2"), lib=CON), far)
    assert "quiet" not in f["extra"]
    f, = bare(tmp_path, chip(vdd, gnd, ("PROG", "PROG", "input"), ("LAMP", "STAT", "output")), led, far)
    assert "quiet" not in f["extra"]  # a charger with a status LED
    f, = [f for f in bare(tmp_path, ldo) if "U1.VI" in f["title"]]
    assert "quiet" not in f["extra"]


def test_a_capacitor_beyond_99_mm_has_one_number(tmp_path):
    f, = bare(tmp_path, chip(("+5V", "VDD", "power_in"), ("GND", "GND", "power_in")), cap("C1", (140, 20), "+5V", "GND"))
    assert f["metric_value"] > 99 and f"{f['metric_value']:.1f} mm" in f["title"]


# ---- round three: exits behind a filter, high-side gates ---------------------------------------------------------


def test_a_pad_ahead_of_the_output_inductor_is_no_cable_exit(tmp_path):
    amp = part("U1", (10, 20), (0, 0, "PVDD", "PVDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "BST", "BSTP", "passive"), (2, 0, "OUTX", "OUTP", "output"))
    pad = lambda ref, x, net: part(ref, (x, 20), (0, 0, net, "1", "passive", THT), lib="TestPoint:TestPoint_THTPad")  # noqa: E731
    guess = lambda path: {c["ref"]: c["guess"] for c in connector_candidates(load_board(path))}  # noqa: E731
    got = guess(make(tmp_path, C4, SOLID, [amp, pad("Pad1", 14, "OUTX"), coil("L1", (20, 20), "OUTX", "SPK"), pad("Pad2", 40, "SPK")]))
    assert got == {"Pad1": "none", "Pad2": "cable"}
    assert guess(make(tmp_path, C4, SOLID, [amp, pad("Pad1", 14, "OUTX")], name="alone"))["Pad1"] == "cable"  # the neighbour: nothing behind it


def test_a_high_side_gate_is_not_judged_against_the_ground(tmp_path):
    roles = {"HGATE": "gate_drive", "LGATE": "gate_drive", "PH": "switch_node"}
    q1 = part("Q1", (40, 15), (0, 0, "VM", "D"), (0, 1, "HGATE", "G"), (0, 2, "PH", "S"))
    q2 = part("Q2", (40, 30), (0, 0, "PH", "D"), (0, 1, "LGATE", "G"), (0, 2, "GND", "S"))
    ctx = SimpleNamespace(role=lambda n: roles.get(n, "other"), gate_ends=None, board=load_board(make(tmp_path, C4, SOLID, [q1, q2])), pads_by_net={})
    assert _high_side_gate(ctx, "HGATE") and not _high_side_gate(ctx, "LGATE")


def test_a_floating_supply_is_decoupled_to_its_own_return(tmp_path):
    drv = chip(("+3V3", "VDDI", "power_in"), ("GND", "GND", "power_in"), ("VISO", "VDDA", "power_in"), ("COM_A", "VSSA", "power_in"))
    near = cap("C1", (18.5, 20), "+3V3", "GND")
    use = part("R9", (40, 30), (0, 0, "VISO"), (1, 0, "X9"), value="1k", lib="x:R_0402")
    assert not bare(tmp_path, drv, near, use, cap("C2", (18.5, 22), "VISO", "COM_A"))
    f, = bare(tmp_path, drv, near, use)  # and never "to ground": the two sides may be isolated
    assert "VDDA" in f["title"] and "short vias to ground" not in f["fix"]


def test_none_names_the_nearest_capacitor_that_leads_elsewhere(tmp_path):
    f, = bare(tmp_path, chip(("+3V3", "VDD", "power_in"), ("GND", "GND", "power_in")), cap("C7", (24, 20), "+3V3", "+5V"))
    assert "C7 (10uF)" in f["explanation"] and "leads to" in f["explanation"] and "5V instead" in f["explanation"]


def test_headers_and_plug_in_boards_are_left_alone_but_power_modules_are_not(tmp_path):
    header = part("SWD1", (20, 20), (0, 0, "+3V3", "VCC", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "A", "SWDIO"), (0, 3, "B", "SWCLK"), (0, 4, "C", "SWO"), (0, 5, "D", "RST"),
                  lib="Connector:Tag-Connect")
    devkit = part("U3", (20, 20), (0, 0, "+3V3", "3V3", "power_in", THT), (0, 3, "+5V", "5V", "power_in", THT), (0, 6, "GND", "GND", "power_in", THT))
    module = part("U5", (20, 20), (0, 0, "+12V", "+Vin", "power_in", THT), (0, 3, "GND", "-Vin", "power_in", THT), (0, 6, "VOUT", "+Vout", "power_out", THT), (0, 9, "GND", "-Vout", "power_out", THT))
    assert not bare(tmp_path, header) and not bare(tmp_path, devkit)
    f, = bare(tmp_path, module)
    assert "+Vin" in f["title"]


def test_a_soldered_module_with_named_voltages_still_needs_its_capacitors(tmp_path):
    ports = [(3, i, f"P{i}", f"PA{i}") for i in range(10)]
    gnss = part("U1", (20, 20), (0, 0, "+3V3", "VDD_3V3", "power_in"), (0, 1, "+1V8", "1V8_OUT", "power_out"), (0, 2, "+2V8", "2V8_OUT", "power_out"), (0, 3, "GND", "GND", "power_in"), *ports)
    radio = part("U1", (20, 20), (0, 0, "+3V3", "3V3", "power_in"), (0, 1, "+3V3", "VBAT", "power_in"), (0, 2, "GND", "GND", "power_in"), (0, 5, "GND", "GND", "power_in", THT), *ports)
    for p in (gnss, radio):
        f, = bare(tmp_path, p)
        assert f["refs"][0] == "U1" and "no decoupling cap" in f["title"]


def test_a_controller_board_with_its_own_regulator_is_a_plug_in_board(tmp_path):
    ports = [(0, 3 * i, f"P{i}", f"PA{i}", "passive", THT) for i in range(10)]
    ctx = context(make(tmp_path, C4, SOLID, [
        part("U1", (20, 5), (3, 0, "+5V", "+VIN", "power_in", THT), (3, 3, "+3V3", "+3.3V", "power_out", THT), (3, 6, "GND", "GND", "passive", THT), *ports),
        part("U2", (40, 20), (0, 0, "+5V", "VIN", "power_in", THT), (0, 3, "+3V3", "3V3", "power_out", THT), (0, 6, "GND", "GND", "power_in", THT))]))
    assert [_plug_in_board(fp) for fp in ctx.board.footprints if fp.ref in ("U1", "U2")] == [True, False]  # U2 is a three-pin regulator


def test_a_radio_module_is_no_plug_in_board(tmp_path):
    b = board_of(tmp_path, [("U1", "RADIO-MODULE", [("3V3", "+3V3"), ("GND", "GND"), ("EN", "/EN")]), ("U2", "X", [("VDD", "+3V3"), ("VDDIO", "+1V8"), ("VSS", "GND")])])
    assert not any(_plug_in_board(fp) for fp in b.footprints)


# ---- B6. sense outputs, timing pins, and nets read wrongly ------------------------------------------------------

DRV = [("VM", "+24V", "power_in"), ("GND", "GND", "power_in"), ("INHA", "/IA"), ("INLA", "/LA"), ("GHA", "/GA"), ("SPA", "/SPA"), ("SNA", "/SNA")]


def test_a_sense_output_is_analog_also_behind_its_resistor(tmp_path):
    r = roles_of(tmp_path, [("U1", "DRV", [*DRV, ("SOA", "/RAW")]), two("R1", "/RAW", "/DRV_SO_A", "100"), ("U2", "MCU", [("VDD", "+3V3"), ("VSS", "GND"), ("PA6/SPI1_MISO", "/DRV_SO_A")])])
    assert r["/DRV_SO_A"].role == "analog"


def test_a_memorys_so_stays_fast(tmp_path):
    r = roles_of(tmp_path, [("U1", "FLASH", [("VCC", "+3V3"), ("GND", "GND"), ("SO", "/FLASH_SO"), ("SI", "/FLASH_SI"), ("SCK", "/FLASH_SCK")]),
                            ("U2", "MCU", [("VDD", "+3V3"), ("VSS", "GND"), ("PA6", "/FLASH_SO"), ("PA7", "/FLASH_SI"), ("PA5", "/FLASH_SCK")])])
    assert r["/FLASH_SO"].role in ("fast_digital", "clock") and r["/FLASH_SCK"].role == "clock"


def test_a_timing_resistor_is_no_clock_but_a_driven_sync_is(tmp_path):
    conv = ("U1", "BUCK", [("VIN", "+12V", "power_in"), ("GND", "GND", "power_in"), ("RT/CLK", "/RT_CLK")])
    assert roles_of(tmp_path, [conv, two("R1", "/RT_CLK", "GND", "100k")])["/RT_CLK"].role == "analog"
    r = roles_of(tmp_path, [conv, two("R1", "/RT_CLK", "GND", "100k"), ("U2", "MCU", [("VDD", "+3V3"), ("VSS", "GND"), ("PA8", "/RT_CLK")])])
    assert r["/RT_CLK"].role != "analog"


def test_a_class_named_after_a_ground_holds_signals_and_supplies(tmp_path):
    classes = {"classes": [{"name": "Default"}, {"name": "DGND"}], "netclass_patterns": [{"netclass": "DGND", "pattern": p} for p in ("DGND", "/PA1", "+3V3D")]}
    r = roles_of(tmp_path, [("U1", "MCU", [("VDD", "+3V3D", "power_in"), ("VSS", "DGND", "power_in"), ("PA1", "/PA1")])], classes)
    assert r["DGND"].role == "ground" and r["+3V3D"].role == "power" and r["/PA1"].role != "ground"


def test_a_switch_pin_strapped_to_the_supply_does_not_switch(tmp_path):
    u = ("U1", "CONV", [("SwC", "+5V"), ("SwE", "/SWN"), ("Vin", "+5V", "power_in"), ("GND", "GND", "power_in"), ("Ipk", "+5V")])
    r = roles_of(tmp_path, [u, two("L1", "/SWN", "+12V", "100uH")])
    assert r["+5V"].role == "power" and r["/SWN"].role == "switch_node"


def test_the_ground_pin_of_an_inverting_converter_is_its_output(tmp_path):
    u = ("U1", "BUCK", [("VIN", "+12V", "power_in"), ("GND", "Net-(U1-GND)", "power_in"), ("SW", "/SW"), ("FB", "/FB")])
    r = roles_of(tmp_path, [u, two("L1", "/SW", "GND", "10uH"), two("C1", "Net-(U1-GND)", "GND", "10uF")])
    assert r["Net-(U1-GND)"].role == "power" and r["GND"].role == "ground"


def bridge(node, driver, *more):
    return [("Q1", "NFET", [("D", "/HV"), ("G", "/GH"), ("S", node)]), ("Q2", "NFET", [("D", node), ("G", "/GL"), ("S", "GND")]), driver, two("C1", "/VISO", node), *more]


ISOLATOR = [("VCC1", "+3V3", "power_in"), ("GND1", "GND", "power_in"), ("INA", "/PWM", "input"), ("VCC2", "/VISO", "power_in"), ("GND2", "/MID", "power_in"), ("OUTA", "/DRIVE", "output")]


def test_a_high_side_drivers_ground_pin_on_a_bridge_node_is_no_ground(tmp_path):
    caps = [two(f"C{i}", "/VISO", "/MID") for i in range(2, 6)]
    r = roles_of(tmp_path, bridge("/MID", ("U1", "ISO", ISOLATOR), two("R1", "/DRIVE", "/GH", "10"), *caps))
    assert r["/MID"].role == "switch_node" and r["GND"].role == "ground"
    # a plain driver whose only ground this is, but which drives the upper gate
    plain = ("U1", "DRV", [("VDD", "/VISO", "power_in"), ("GND", "/MID", "power_in"), ("IN", "/PWM", "input"), ("OUT", "/GH", "output")])
    assert roles_of(tmp_path, bridge("/MID", plain, *caps))["/MID"].role == "switch_node"


def test_a_power_stage_with_the_driver_inside_has_no_gate_pin(tmp_path):
    stage = lambda ref, d, s, i: (ref, "GAN", [("D", d), ("S", s), ("PGND", s), ("SGND", s), ("PWM", i), ("VCC", f"/V{ref}"), ("OUT+", f"/P{ref}")])  # noqa: E731
    r = roles_of(tmp_path, [stage("Q1", "/HV", "/MID", "/DRIVE"), stage("Q2", "/MID", "GND", "/PL"), ("U1", "ISO", ISOLATOR), *(two(f"C{i}", "/VISO", "/MID") for i in range(5))])
    assert r["/MID"].role == "switch_node"


@pytest.mark.parametrize("refs", [("Q1", "Q2"), ("U11", "U12")])
def test_source_pins_named_as_a_power_ground_do_not_make_a_bridge_node_a_ground(tmp_path, refs):
    stage = lambda ref, d, s, i: (ref, "GAN", [("D", d), ("PGND", s), ("PGND", s), ("PWM", i), ("VCC", f"/V{ref}"), ("OUT+", f"/P{ref}")])  # noqa: E731
    pair = [stage(refs[0], "/BUS", "/MID", "/PH"), stage(refs[1], "/MID", "GND", "/PL"), two("C3", f"/V{refs[0]}", "/MID")]
    assert roles_of(tmp_path, [*pair, two("C1", "/BUS", "GND")])["/MID"].role == "switch_node"
    assert roles_of(tmp_path, pair)["/MID"].role == "other"  # no capacitor across the two: not known, and not a ground
    r = roles_of(tmp_path, [stage("U9", "/SWN", "/PRI", "/PL"), two("L1", "/SWN", "+12V", "10uH"), two("C2", "+12V", "/PRI")])
    assert r["/PRI"].role == "ground"  # the neighbour: one low-side stage on its own return


def test_a_ground_behind_a_protection_transistor_stays_a_ground(tmp_path):
    mcu = ("U1", "MCU", [("VDD", "+3V3", "power_in"), ("VSS", "/PACK_N", "power_in"), ("PA0", "/G1"), ("PA1", "/G2")])
    r = roles_of(tmp_path, [("Q1", "NFET", [("D", "/OUT"), ("G", "/G1"), ("S", "/PACK_N")]), ("Q2", "NFET", [("D", "/PACK_N"), ("G", "/G2"), ("S", "/CELL_N")]),
                            mcu, *(two(f"C{i}", "+3V3", "/PACK_N") for i in range(4))])
    assert r["/PACK_N"].role == "ground"
    r = roles_of(tmp_path, bridge("GND2", ("U1", "ISO", [(f, "GND2" if n == "/MID" else n, *t) for f, n, *t in ISOLATOR])))
    assert r["GND2"].role == "ground"  # and a net that is named a ground is one


def test_the_gates_of_a_half_bridge_are_gate_drives_even_if_its_middle_is_not_known(tmp_path):
    fet = lambda ref, d, g, s: (ref, "NFET", [("D", d), ("G", g), ("S", s)])  # noqa: E731
    r = roles_of(tmp_path, [fet("Q1", "+24V", "/A1", "/PH"), fet("Q2", "/PH", "/A2", "/SENSE"),
                            fet("Q3", "+24V", "/B1", "/MID"), fet("Q4", "+5V", "/B2", "/MID")])  # Q3 and Q4 share their sources: load switches
    assert r["/A1"].role == r["/A2"].role == "gate_drive"
    assert r["/B1"].role == r["/B2"].role == "other"


# ---- numbers that were never measured -----------------------------------------------------------------------------


def esd(at, net="GND"):
    return part("D1", at, (0, 0, SCK, "K"), (0, 1, net, "A"), value="ESD5V0", lib="Diode_SMD:TVS")


def test_no_ground_via_is_said_in_words(tmp_path):
    f, = checked(make(tmp_path, C4, {}, [esd((20, 20)), part("J1", (5, 20), (0, 0, SCK, "1"), lib="Connector:Conn_01x01")]), "check_io_ground")
    said = f"{f.title} {f.explanation} {f.fix}"
    assert "no ground via at all" in f.title and f.extra["not_measured"] and "inf" not in said and "99" not in said


def test_a_plated_ground_pad_is_a_way_into_the_plane_only_where_it_meets_it(tmp_path):
    lug = part("H1", (21.5, 21), (0, 0, "GND", "1", "passive", THT), lib="x:Hole")
    con = part("J1", (5, 20), (0, 0, SCK, "1"), lib="Connector:Conn_01x01")
    assert not checked(make(tmp_path, C4, SOLID, [esd((20, 20)), lug, con]), "check_io_ground")
    assert checked(make(tmp_path, C4, {}, [esd((20, 20)), lug, con], name="bare"), "check_io_ground")


def test_nothing_on_the_page_reads_inf_or_99(tmp_path):
    path = make(tmp_path, C4, SOLID, [*change(), esd((40, 30))])
    for f in findings(path):
        text = " ".join([f["title"], f["explanation"], f["fix"]])
        assert " inf" not in text and "99.0" not in text and "99.00" not in text, text


# ---- copper drawn as a graphic -----------------------------------------------------------------------------------


@pytest.mark.parametrize("net, lands", [("+3V3", False), ("GND", True)])
def test_drawn_copper_is_fixed_copper_for_a_new_via(tmp_path, net, lands):
    path = make(tmp_path, C4, {"In1.Cu": [GND]}, [("seg", "F.Cu", "+3V3", (50, 5), (52, 5)), FAR])
    i = 1 if net == "GND" else 2  # the order of the nets in ``make``
    poly = f'  (gr_poly (pts (xy 20 15) (xy 30 15) (xy 30 25) (xy 20 25)) (stroke (width 0) (type solid)) (fill yes) (layer "B.Cu") (net {i}) (uuid "00000000-0000-4000-8000-00000000abcd"))\n)\n'
    path.write_text(path.read_text().rstrip()[:-1] + poly)
    board = load_board(path)
    drawn, = [z for z in board.zones if z.graphic]
    assert drawn.net == net
    ctx = build_context(board, Setup())[0]
    placer = Placer(ctx, design_rules(board))
    assert not placer.isfill["B.Cu"][list(placer.uids["B.Cu"]).index(drawn.uuid)]
    gap = max(placer.rules.clearance, placer.class_clearance("GND"))
    xs = np.array([25.0, 30 + 0.3 + gap - 0.05, 30 + 0.3 + gap + 0.05])
    for give_way in (False, True):  # it does not give way like a pour
        ok = placer.legal_points(xs, np.full(3, 20.0), "GND", 0.6, 0.3, fills_give_way=give_way)
        assert list(ok) == [lands, lands, True]
        reg = placer.region((25, 20), 0.5, "GND", 0.6, 0.3, [], fills_give_way=give_way)
        assert reg.is_empty is not lands


# ---- round four: the kind of a part from its pins and library ----------------------------------------------------


def kind(tmp_path, ref, pins, value="X", lib="x:SOT23"):
    p = part(ref, (20, 20), *((0, i, f"N{i}", n) for i, n in enumerate(pins)), value=value, lib=lib)
    return part_kind(next(f for f in load_board(make(tmp_path, C4, SOLID, [p])).footprints if f.ref == ref))


@pytest.mark.parametrize("ref, pins, value, lib, is_a", [
    ("MOSFET1", "GDS", "X", "x:TO-220", "Q"), ("PASS1", "GDS", "X", "x:SOT23", "Q"), ("AMPLI1", "BCE", "X", "x:SOT23", "Q"),
    ("Q_CHG1", ["", "", ""], "X", "x:SOT23", "Q"), ("FET1", ["", "", ""], "X", "My_Transistors:SOT23", "Q"),
    ("RS1", ["1", "2"], "0.010/1W", "x:R2512", "R"), ("R_CS1", ["", ""], "50m", "x:1206", "R"),
    # near misses: other pins beside G, a colour LED, a connector, letters without a value, a switch, a chip
    ("RGB1", "ABGR", "X", "x:LED4", "RGB"), ("MOD1", ["G", "D", "S", "VIN", "FB"], "X", "x:SOT23", "MOD"), ("J1", "GDS", "X", "x:Conn", "J"),
    ("RS1", ["1", "2"], "MAX485", "x:SOT23", "RS"), ("SW1", ["", "", ""], "X", "x:SW", "SW"), ("U1", "GDS", "X", "x:SOT23", "U")])
def test_a_part_is_read_by_its_pins_where_its_letters_say_nothing(tmp_path, ref, pins, value, lib, is_a):
    assert kind(tmp_path, ref, pins, value, lib) == is_a


def test_a_transistor_with_unusual_letters_is_no_wire_pad(tmp_path):
    fet = part("MOSFET1", (20, 20), (0, 0, "VM", "D", "passive", THT), (0, 2, "GX", "G", "passive", THT), (0, 4, "PH", "S", "passive", THT), lib="x:TO-220")
    pad = part("OUTPUT1", (40, 20), (0, 0, "PH", "1", "passive", THT), lib="x:WirePad")
    assert {c["ref"] for c in connector_candidates(load_board(make(tmp_path, C4, SOLID, [fet, pad])))} == {"OUTPUT1"}


# ---- round four: a supply pin needs evidence --------------------------------------------------------------------


def res(ref, at, a, b, value="100k"):
    return part(ref, at, (-0.5, 0, a), (0.5, 0, b), value=value, lib="x:R_0402")


def decap_on(path, setup, net):
    return [f for f in decaps_of(path, setup) if net in f["nets"]]


def decaps_of(path, setup=None):
    return [f for f in findings(path, "edge_decap", setup) if f["metric_name"].startswith("pin to")]


P = {"AUX": "power"}  # the user, or a net name, says that this net is a supply
VDD, VSS = ("+3V3", "VDD", "power_in"), ("GND", "GND", "power_in")


def test_a_part_without_pin_names_needs_a_ground_pin_to_have_a_supply(tmp_path):
    far = cap("C1", (45, 30), "+3V3", "GND")
    assert not bare(tmp_path, chip(("+3V3", "", ""), ("OUT1", "", ""), ("A1", "", ""), ("A2", "", "")), far)  # an optocoupler's collector
    assert bare(tmp_path, chip(("+3V3", "", ""), ("GND", "", ""), ("A1", "", ""), ("A2", "", "")), far)


def test_a_divider_is_a_measurement_and_a_filter_resistor_is_none(tmp_path):
    near = cap("C1", (18.5, 20), "+3V3", "GND")
    sense = [chip(("+3V3", "", ""), ("GND", "", ""), ("AUX", "", "")), near, res("R7", (45, 20), "+12V", "AUX"), res("R8", (45, 22), "AUX", "GND"), cap("C2", (45, 24), "AUX", "GND")]
    assert not decap_on(make(tmp_path, C4, SOLID, sense), Setup(roles=P), "AUX")
    fed = [sense[0], near, res("R7", (45, 20), "+12V", "AUX", "10"), cap("C2", (45, 24), "AUX", "GND")]
    assert decap_on(make(tmp_path, C4, SOLID, fed), Setup(roles=P), "AUX")  # a supply behind a filter resistor
    named = [chip(VDD, VSS, ("AUX", "VDDA", "power_in")), *sense[1:]]
    assert decap_on(make(tmp_path, C4, SOLID, named), Setup(roles=P), "AUX")  # the pin says that it is a supply


def test_a_charge_pump_pin_needs_no_capacitor_to_ground_but_a_named_supply_does(tmp_path):
    fly = cap("C2", (22, 22), "AUX", "CPH")
    pump = lambda name: [chip(VDD, VSS, ("AUX", name, "power_in"), ("CPH", "CPH", "power_in")), cap("C1", (18.5, 20), "+3V3", "GND"), fly]  # noqa: E731
    assert not decap_on(make(tmp_path, C4, SOLID, pump("CPL")), Setup(roles=P), "AUX")
    for name in ("VS", "VBAT"):  # nothing but capacitors to the chip's own pins: a supply that lacks its own
        f, = decap_on(make(tmp_path, C4, SOLID, pump(name)), Setup(roles=P), "AUX")
        assert "no decoupling cap at all" in f["title"]
    elsewhere = [*pump("CPL")[:2], cap("C2", (22, 22), "AUX", "OTHER"), res("R7", (45, 22), "OTHER", "+12V")]
    assert decap_on(make(tmp_path, C4, SOLID, elsewhere), Setup(roles=P), "AUX")


def test_a_converters_output_pin_is_no_supply_but_its_input_behind_a_choke_is(tmp_path):
    path = lambda name: make(tmp_path, C4, SOLID, [chip(VDD, VSS, ("AUX", name, "power_in")), cap("C1", (18.5, 20), "+3V3", "GND"), coil("L1", (26, 22), "AUX", "CORE"), cap("C3", (30, 22), "CORE", "GND")])  # noqa: E731
    assert not decap_on(path("DCC"), Setup(roles=P), "AUX")
    assert decap_on(path("VDDA"), Setup(roles=P), "AUX")


def test_a_small_chip_without_pin_names_is_judged_at_its_best_served_pin(tmp_path):
    near = cap("C1", (18.5, 20), "+3V3", "GND")
    pins = [("+3V3", "", ""), ("GND", "", ""), *[(f"S{i}", "", "") for i in range(9)], ("+3V3", "", "")]
    assert not bare(tmp_path, chip(*pins), near)
    assert not bare(tmp_path, chip(VDD, VSS, *[(f"S{i}", f"IO{i}") for i in range(9)], VDD), near)  # the same name twice: one supply
    f, = bare(tmp_path, chip(VDD, VSS, *[(f"S{i}", f"IO{i}") for i in range(9)], ("+3V3", "VDDIO", "power_in")), near)
    assert "VDDIO" in f["title"]  # another name: a supply of its own
    f, = bare(tmp_path, chip(VDD, VSS, *[(f"S{i}", f"IO{i}") for i in range(30)], VDD), near)
    assert "U1.VDD" in f["title"]  # a large chip needs a capacitor near each of its supply pins


def test_a_capacitor_to_a_blocks_own_ground_pin_counts(tmp_path):
    pll = chip(VDD, VSS, ("AUX", "VCCPLL", "power_in"), ("PLLG", "GNDPLL", "power_in"))
    near = [cap("C1", (18.5, 20), "+3V3", "GND"), res("R7", (45, 20), "+3V3", "AUX", "100")]
    assert not decap_on(make(tmp_path, C4, SOLID, [pll, *near, cap("C2", (18.5, 22), "AUX", "PLLG")]), Setup(roles=P), "AUX")
    assert decap_on(make(tmp_path, C4, SOLID, [pll, *near, cap("C2", (18.5, 22), "AUX", "X7")]), Setup(roles=P), "AUX")


def test_nothing_is_called_missing_on_a_chip_without_a_ground_pin(tmp_path):
    assert not bare(tmp_path, chip(VDD, ("A1", "A"), ("A2", "B")))
    assert bare(tmp_path, chip(VDD, VSS, ("A2", "B")))


def test_a_power_module_gets_an_input_capacitor_and_a_chip_its_100_nf(tmp_path):
    module = chip(("+12V", "VIN+", "power_in"), ("RTN", "VIN-", "power_in"), ("VOUT", "VOUT+", "power_out"), ("GND", "VOUT-", "power_out"), value="XC-12S05")
    f, = [f for f in bare(tmp_path, module, cap("C1", (44, 20), "+12V", "RTN", "22uF")) if "VIN+" in f["title"]]
    assert f["title"].startswith("Nearest input capacitor for U1.VIN+") and "data sheet" in f["fix"] and "100 nF" not in f["fix"] and "RTN" in f["fix"] and "to ground" not in f["fix"]
    f, = bare(tmp_path, chip(("+12V", "VIN", "power_in"), VSS), cap("C1", (44, 20), "+12V", "GND"))
    assert f["title"].startswith("Nearest decoupling cap") and "100 nF" in f["fix"]


# ---- round four: what a gate, a clamp and a jack refer to ----------------------------------------------------------


def test_a_gate_and_its_bootstrap_stay_with_their_switch_node(tmp_path):
    more = [cap("C5", (12, 26), "BST", "SWN", "100nF"), ("seg", "F.Cu", "HG", (12, 28.2), (38, 28.2)), ("seg", "F.Cu", "BST", (12, 16.6), (38, 16.6))]

    def swn(name, extra=()):
        q = [part("Q1", (15, 12), (0, 0, "+12V", "D"), (0, 1, "HG", "G"), (0, 2, "SWN", "S")), part("Q2", (15, 32), (0, 0, "SWN", "D"), (0, 1, "LG", "G"), (0, 2, "GND", "S"))]
        u = part("U1", (10, 20), (0, 0, "+12V", "VCC", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "SWN", "SW"), (0, 3, "HG", "HO"), (0, 4, "LG", "LO"), (0, 5, "BST", "BST"))
        area = [("seg", "F.Cu", "SWN", (10, y), (45, y)) for y in np.arange(17, 28, 0.15).round(2)]
        path = make(tmp_path, C4, SOLID, [u, *q, coil("L1", (45, 20), "SWN", "+5V"), *area, *more, *extra], name=name)
        return next(f for f in checked(path, "check_switch_node", Setup(roles={"HG": "gate_drive", "CLKX": "clock"})) if f.key == "SWN")
    f = swn("own")
    assert "near" not in f.title and "closer together" in f.fix and "Keep BST and HG close to it" in f.fix and "without ground between" in f.fix
    f = swn("clock", [("seg", "F.Cu", "CLKX", (12, 28.2), (38, 28.2))])
    assert "near CLKX" in f.title and "route sensitive nets away" in f.fix  # the neighbour: a clock is disturbed


def test_a_missing_plane_names_only_nets_that_return_in_it(tmp_path):
    def bridge(name, low):
        q = [part("Q1", (40, 12), (0, 0, "+12V", "D"), (0, 1, "HX", "G"), (0, 2, "MIDX", "S")), part("Q2", (40, 28), (0, 0, "MIDX", "D"), (0, 1, "LX1", "G"), (0, 2, low, "S"))]
        runs = [("seg", "F.Cu", n, (8, y), (39, y)) for n, y in (("HX", 13), ("LX1", 29), ("CLKX", 35))]
        path = make(tmp_path, ["F.Cu", "B.Cu"], {}, [*q, *runs, ("seg", "F.Cu", "DAT", (8, 37), (39, 37))], name=name)
        f, = [f for f in checked(path, "check_return_gap", Setup(roles={"HX": "gate_drive", "LX1": "gate_drive", "CLKX": "clock", "DAT": "fast_digital"})) if f.key == "#plane"]
        return set(f.nets)
    assert bridge("negative", "NEG55") == {"CLKX", "DAT"}
    assert bridge("ground", "GND") == {"CLKX", "DAT", "LX1"}  # the neighbour: a low side on the ground


def test_a_clamp_between_two_supplies_gets_no_ground_via(tmp_path):
    d = part("D3", (20, 20), (0, 0, "+12V", "K"), (0, 2, "PVSS", "A"), value="SMAJ58A", lib="Diode_SMD:D_SMA")
    setup = Setup(roles={"PVSS": "ground"})
    use = [chip(VDD, VSS, ("GND", "GND"), ref="U2")]
    assert not checked(make(tmp_path, C4, SOLID, [d, *use]), "check_io_ground", setup)
    f, = checked(make(tmp_path, C4, {"In1.Cu": [("PVSS", [(1, 1, 59, 39)])]}, [d, *use], name="plane"), "check_io_ground", setup)
    assert "D3" in f.refs  # the neighbour: that net has a plane to reach
    assert checked(make(tmp_path, C4, SOLID, [esd((20, 20)), *use], name="esd"), "check_io_ground")


PAIRS = [(f"MD{i}_{s}", f"D{i}{t}") for i in range(4) for s, t in (("P", "+"), ("N", "-"))]


def jack(*more, names=None):
    pins = [(n, f if names is None else str(i + 1)) for i, (n, f) in enumerate(PAIRS)] + list(more)
    return part("J2", (5, 5), *((0, 1.5 * i, n, f) for i, (n, f) in enumerate(pins)), value="Bus_RJ45_1234", lib="conn:RJ45_1234")


@pytest.mark.parametrize("more, leaves", [
    ([("CT1", "VCC"), ("GND", "GND"), ("L1K", "LED1_K")], False), ([("CT1", "CT"), ("CT2", "VC1"), ("GND", "SHIELD")], False),
    ([("L1K", "LED1_K"), ("L1A", "LED1_A"), ("GND", "SHIELD")], True), ([("L1K", "9"), ("L1A", "10"), ("GND", "SH")], True)])
def test_the_pairs_of_a_jack_with_its_transformer_inside_do_not_leave(tmp_path, more, leaves):
    setup = Setup(roles={n: "fast_digital" for n, _ in PAIRS}, connectors={"J2": "cable"})
    path = make(tmp_path, C4, SOLID, [jack(*more), part("U1", (40, 5), *((0, 1.5 * i, n, f"IO{i}") for i, (n, _) in enumerate(PAIRS)))])
    fs = [f for f in checked(path, "check_connector", setup) if f.nets[0].startswith("MD")]
    assert bool(fs) == leaves


def test_a_gate_drivers_common_pin_is_a_return_and_not_a_supply(tmp_path):
    drv = lambda out: chip(VDD, VSS, ("AUX", "COM", "power_in"), ("LG", out, "output"))  # noqa: E731
    more = [cap("C1", (18.5, 20), "+3V3", "GND"), res("R7", (45, 20), "AUX", "X7")]
    assert not decap_on(make(tmp_path, C4, SOLID, [drv("LO"), *more]), Setup(roles=P), "AUX")
    assert decap_on(make(tmp_path, C4, SOLID, [drv("SEG1"), *more]), Setup(roles=P), "AUX")  # COM of another kind of chip


def test_a_driver_of_several_phases_does_not_say_which_gate_belongs_to_a_phase(tmp_path):
    from emc_advisor.checks import _rides_on
    drv = lambda *gates: part("U1", (10, 20), (0, 0, "+12V", "VCC", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "SWN", "SHA"), *((0, 3 + i, n, f) for i, (n, f) in enumerate(gates)))  # noqa: E731
    got = lambda *g: _rides_on(context(make(tmp_path, C4, SOLID, [drv(*g)]), Setup(roles={"SWN": "switch_node", **{n: "gate_drive" for n, _ in g}})), "SWN")  # noqa: E731
    assert got(("HA", "GHA"), ("LA", "GLA")) == {"HA"} and got(("HA", "GHA"), ("HB1", "GHB")) == set()


def test_a_floating_drivers_far_capacitor_names_the_net_it_goes_to(tmp_path):
    iso = chip(("+3V3", "VCC1", "power_in"), ("GND", "GND1", "power_in"), ("AUX", "VDD", "power_in"), ("COMX", "GND", "power_in"), value="ADUM4120")
    items = [iso, cap("C1", (18.5, 20), "+3V3", "GND"), cap("C2", (45, 24), "AUX", "COMX", "22uF"), part("U7", (50, 10), *((0, i, "GND", "GND") for i in range(4))), part("Q1", (46, 28), (0, 0, "AUX", "D"), (0, 1, "G9", "G"), (0, 2, "COMX", "S"))]
    f, = decap_on(make(tmp_path, C4, SOLID, items), Setup(roles={"AUX": "power", "COMX": "ground"}), "AUX")
    assert "COMX, the return of that supply, not to the board's ground" in f["fix"] and "short vias" not in f["fix"]


def test_the_low_side_supply_of_a_gate_driver_returns_to_its_common_pin(tmp_path):
    drv = lambda gate: chip(("+3V3", "VAA", "power_in"), VSS, ("AUX", "VCC", "power_in"), ("NEG", "COM", "power_in"), ("LG", gate, "output"))  # noqa: E731
    more = [cap("C1", (18.5, 20), "+3V3", "GND"), res("R7", (45, 20), "AUX", "X7"), res("R8", (45, 23), "NEG", "X8")]
    f, = decap_on(make(tmp_path, C4, SOLID, [drv("LO"), *more]), Setup(roles=P), "AUX")
    assert "NEG, the return of that supply" in f["fix"] and "short vias" not in f["fix"]
    assert not decap_on(make(tmp_path, C4, SOLID, [drv("LO"), *more, cap("C2", (18.5, 22), "AUX", "NEG")]), Setup(roles=P), "AUX")


def test_a_ground_tied_to_the_boards_ground_is_simply_ground(tmp_path):
    adc = chip(("+3V3", "VDDA", "power_in"), ("AGND", "AGND", "power_in"))
    far = [cap("C1", (45, 20), "+3V3", "AGND"), part("U7", (50, 10), *((0, i, "GND", "GND") for i in range(4)))]
    f, = bare(tmp_path, adc, *far, part("R1", (30, 30), (-0.5, 0, "AGND"), (0.5, 0, "GND"), value="0R", lib="x:R_0402"))
    assert "short vias to ground" in f["fix"]
    f, = bare(tmp_path, adc, *far)
    assert "AGND, the return of that supply" in f["fix"]


def test_the_return_of_a_bootstrap_supply_gets_no_capacitor_to_ground(tmp_path):
    drv = lambda boot: chip(VDD, VSS, ("AUX", "VS", "passive"), ("BSTX", boot, "power_in"))  # noqa: E731
    more = [cap("C1", (18.5, 20), "+3V3", "GND"), cap("C2", (18.5, 22), "BSTX", "AUX"), coil("L1", (45, 20), "AUX", "OUTX")]
    assert not decap_on(make(tmp_path, C4, SOLID, [drv("VB"), *more]), Setup(roles=P), "AUX")
    assert decap_on(make(tmp_path, C4, SOLID, [drv("FILT"), *more]), Setup(roles=P), "AUX")  # a supply called VS


def test_a_low_side_gate_on_a_negative_rail_is_not_judged_against_the_ground(tmp_path):
    from emc_advisor.checks import _low_side_elsewhere
    got = lambda com: _low_side_elsewhere(context(make(tmp_path, C4, SOLID, [chip(VDD, VSS, (com, "COM", "power_in"), ("LG", "LO", "output"))]), Setup(roles={"LG": "gate_drive"})), "LG")  # noqa: E731
    assert got("NEG55") and not got("GND")


# ---- round four, second pass: the right pin ------------------------------------------------------------------------


def test_an_analog_input_called_vin_is_no_supply(tmp_path):
    adc = chip(("+3V3", "VA", "passive"), VSS, ("AUX", "VIN", "input"), ("DAT", "SDATA", "output"))
    probe = part("U5", (45, 20), (0, 0, "AUX", "TEMP", "output"), (0, 1, "GND", "GND"), (0, 2, "X1", "A"), (0, 3, "X2", "B"))
    near = cap("C1", (18.5, 20), "+3V3", "GND")
    on = lambda *more, u=adc: decap_on(make(tmp_path, C4, SOLID, [u, near, *more]), Setup(roles=P), "AUX")  # noqa: E731
    assert not on(probe)
    assert on(res("R7", (45, 20), "+12V", "AUX", "10"), cap("C5", (55, 30), "AUX", "GND"))  # fed from a supply, with a capacitor
    assert on(part("U5", (45, 20), (0, 0, "AUX", "VOUT", "power_out"), (0, 1, "GND", "GND")))  # a regulator feeds it
    assert on(probe, u=chip(VSS, ("AUX", "VIN", "input"), ("DAT", "SDATA", "output")))  # its only supply


def test_a_switch_in_a_supply_line_is_judged_at_its_better_side(tmp_path):
    def on(a, b, *more, extra=("NC1", "", "")):
        far = [cap("C1", (18.5, 20), a, "GND"), cap("C2", (45, 20), b, "GND"), *more]
        return decaps_of(make(tmp_path, C4, SOLID, [chip((a, "", ""), ("GND", "", ""), extra, (b, "", "")), *far]), Setup(roles={a: "power", b: "power"}))
    assert not on("+5V", "+5V_SW") and not on("V_IN_A", "V_IN_B")
    assert on("+5V", "+3V3") and on("VDD", "VDD_1V8") and on("5V", "5V_3V3")  # regulators: the output needs its capacitor
    assert on("+5V", "+5V_SW", part("U9", (30, 30), (0, 0, "SIG", "A"), (0, 1, "X", "B"), (0, 2, "Y", "C")), extra=("SIG", "", ""))  # it has a signal


def test_the_supply_pin_is_named_where_the_order_of_the_pins_shows_it(tmp_path):
    far = cap("C1", (45, 20), "+3V3", "GND")
    logic = lambda gnd: chip(*[({gnd: "GND", 9: "+3V3", 14: "+3V3"}.get(i, f"S{i}"), "", "") for i in range(1, 15)])  # noqa: E731
    f, = bare(tmp_path, logic(7), far)
    assert "U1.14 " in f["title"] and "U1.14," in f["fix"] and "no pin names" not in f["explanation"]
    f, = bare(tmp_path, logic(3), far)
    assert "U1.9/14 " in f["title"] and "is not known" in f["explanation"]  # another order: both are named


def test_a_step_up_converter_gets_an_input_capacitor(tmp_path):
    u = chip(("SWX", "", ""), ("GND", "", ""), ("FBX", "", ""), ("+5V", "", ""), ("+5V", "", ""))
    diode = lambda a, k: part("D1", (30, 26), (0, 0, k, "K"), (0, 2, a, "A"), value="SS34", lib="x:D_SMA")  # noqa: E731
    far = [cap("C1", (45, 20), "+5V", "GND"), coil("L1", (28, 20), "+5V", "SWX")]
    f, = [f for f in bare(tmp_path, u, *far, diode("SWX", "OUTX")) if "+5V" in f["nets"]]
    assert "input capacitor for U1.4/5" in f["title"] and "data sheet" in f["fix"] and "100 nF" not in f["fix"]
    f, = [f for f in bare(tmp_path, u, *far, diode("GND", "SWX")) if "+5V" in f["nets"]]
    assert "decoupling cap" in f["title"]  # a diode to ground: here +5V is the output of a step-down converter


def test_the_text_claims_no_switching_and_knows_a_via_into_the_plane(tmp_path):
    from emc_advisor.checks import _check_decoupling
    far = [chip(VDD, VSS, ("A1", "IN+"), ("A2", "OUT")), cap("C1", (45, 20), "+3V3", "GND")]
    def said(name, planes, *more):
        f, = [f for f in _check_decoupling(context(make(tmp_path, C4, planes, [*far, *more], name=name))) if f.refs[0] == "U1"]
        assert "switching" not in f.explanation
        return f.explanation
    planes = {"In1.Cu": [GND], "In2.Cu": [P3]}
    assert "through the plane" in said("via", planes, ("via", "+3V3", (19, 20))) and "long supply copper" in said("none", planes)


def test_the_gap_is_mentioned_only_where_an_isolating_part_is_known(tmp_path):
    def fix(value, lib):
        iso = part("U8", (20, 23), (0, 0, "S1", "A"), (0, 1, "GND", "G1"), (0, 2, "RTN", "G2"), (0, 3, "S2", "B"), value=value, lib=lib)
        far = [chip(("+12V", "VIN+", "power_in"), ("RTN", "VIN-", "power_in"), ("VOUT", "VOUT+", "power_out"), ("GND", "VOUT-", "power_out"), value="XC"), cap("C1", (44, 20), "+12V", "RTN")]
        ctx = context(make(tmp_path, C4, SOLID, [iso, *far, res("R1", (50, 30), "+12V", "RTN", "1k")], name=value), Setup(roles={"RTN": "ground"}))
        ctx.isolation.status = "likely" if value == "ISO7721" else "possible"
        return next(f.fix for f in checks._check_decoupling(ctx) if "VIN+" in f.title)
    assert "between +12V and RTN" in fix("ISO7721", "x:SOIC") and "own side of the gap" in fix("ISO7721", "x:SOIC")
    assert "between +12V and RTN" in fix("XYZ1", "x:SOIC") and "own side of the gap" not in fix("XYZ1", "x:SOIC")
