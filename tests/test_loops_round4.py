"""Rules found on the fourth set of boards, each on made-up circuits with other names, and beside each one a circuit that
looks like it and is not."""

from dataclasses import replace

import pytest

from emc_advisor import loops as L

from .test_loop_question import dio, secondary, through
from .test_loops import board, ring
from .test_loops_general import nfet, one, quiet, res, see
from .test_rules import cap, coil, context, part


def kinds(v):
    return {l.owner: l.kind for l in v.loops}


def chip(ref, at, *pins, value="CHIP"):
    return part(ref, at, *[(0 if i % 2 else 3, i // 2, *p) for i, p in enumerate(pins)], value=value, lib="x:QFN")


# ---- b: the way back to a winding ------------------------------------------------------------------------------


def iso(*more, out_return="OUT_MINUS", c_from="VOUT"):
    """Primary on GND with a bias winding on GND, and a second winding from W2 to a net that no rule calls a ground."""
    t = part("T1", (30, 15), (0, 0, "+12V", "AA"), (0, 4, "DR", "AB"), (0, 8, "GND", "SA"), (8, 0, "W2", "SD"), (8, 4, out_return, "SC"), value="TRAFO", lib="Transformer:EE16")
    return [t, nfet("Q1", (24, 19), "DR", "G", "GND"), cap("C1", (24, 13), "+12V", "GND"), dio("D5", (42, 14), "W2", "VOUT"), *more]


@pytest.mark.parametrize("name", ["OUT_MINUS", "RTN2", "Net-(C2-Pad2)"])
def test_a_rectifier_returns_to_the_winding_pin_its_capacitor_leads_to(tmp_path, name):
    v = see(tmp_path, iso(cap("C2", (47, 15), "VOUT", name), out_return=name))
    l = next(l for l in v.loops if l.owner == "D5")
    assert through(l) == ["C2", "D5", "T1"] and l.return_net == name and {p.pinfunction for p in l.ring if p.footprint == "T1"} == {"SD", "SC"}


def test_a_small_capacitor_across_the_barrier_is_not_the_way_back(tmp_path):
    v = see(tmp_path, iso(cap("C2", (47, 15), "VOUT", "OUT_MINUS"), cap("C9", (45, 12), "VOUT", "GND", "2.2nF")))
    assert next(l for l in v.loops if l.owner == "D5").cap.ref == "C2"


def test_a_rectifier_whose_return_is_not_on_the_winding_is_listed(tmp_path):
    items = iso(cap("C2", (47, 15), "VOUT", "ELSEWHERE"))
    items[0] = part("T1", (30, 15), (0, 0, "+12V", "AA"), (0, 4, "DR", "AB"), (8, 0, "W2", "SD"), (8, 4, "W3", "SC"), value="TRAFO", lib="Transformer:EE16")
    v = see(tmp_path, items)
    assert "D5" not in kinds(v) and "D5" in {s["ref"] for s in v.skipped}


# ---- c: a driven transistor on a winding ------------------------------------------------------------------------


def driven_winding(net="TX_PL", feed="TX_PH", r="10", gate="DRV", chip_on_gate=True):
    t = part("T1", (30, 15), (0, 0, feed, "AA"), (0, 4, net, "AB"), (8, 0, "S1"), (8, 4, "S2"), value="TRAFO", lib="Transformer:EE16")
    items = [t, nfet("Q1", (24, 19), net, "G", "SRC"), res("R1", (24, 23), "SRC", "GND", r), cap("C1", (24, 13), feed, "GND", "2.2uF"), res("R3", (20, 19), gate, "G", "470")]
    if chip_on_gate:
        items.append(chip("U1", (12, 19), (gate, "OUT"), ("GND", "GND", "power_in"), ("+3V3", "VDD", "power_in"), ("A", "IN")))
    return items


@pytest.mark.parametrize("net", ["TX_PL", "SCK_2", "HV_LOW"])
@pytest.mark.parametrize("r", ["0.1", "1", "10"])
def test_a_driven_transistor_on_a_winding_is_a_flyback_whatever_the_net_is_called(tmp_path, net, r):
    l = next(l for l in see(tmp_path, driven_winding(net, r=r)).loops)
    assert (l.owner, l.kind, l.cap.ref) == ("Q1", "flyback-primary", "C1") and "R1" in through(l)


@pytest.mark.parametrize("change", [{"r": "47"}, {"chip_on_gate": False}])
def test_an_audio_stage_on_a_transformer_is_no_flyback(tmp_path, change):
    # a source resistor that sets a working point, or a gate that nothing on the board drives
    v = see(tmp_path, driven_winding(**change))
    assert not v.loops


def test_ten_ohm_is_no_shunt_without_a_winding(tmp_path):
    items = [nfet("Q1", (20, 15), "RAIL", "GH", "MID"), nfet("Q2", (20, 19), "MID", "GL", "SRC"), res("R1", (20, 23), "SRC", "GND", "10"), coil("L1", (28, 17), "MID", "LOAD"),
             cap("C5", (33, 17), "LOAD", "GND"), cap("C1", (17, 17), "RAIL", "GND")]
    assert "bridge" not in kinds(see(tmp_path, items)).values()


@pytest.mark.parametrize("sensed", [True, False])
def test_a_transistor_that_rectifies_is_told_from_the_one_that_switches_by_the_shunt(tmp_path, sensed):
    t = part("T1", (30, 15), (0, 0, "VP", "1"), (0, 4, "DP", "2"), (8, 0, "VOUT", "3"), (8, 4, "DS", "4"), value="TRAFO", lib="Transformer:EE16")
    u = [chip(f"U{i}", (x, 28), (f"G{i}", "GATE"), (g, "GND", "power_in"), (v, "VDD", "power_in"), ("N", "IN")) for i, x, g, v in ((1, 12, "GND", "VP"), (2, 50, "PGND2", "VOUT"))]
    items = [t, *u, nfet("Q1", (24, 19), "DP", "G1", "S1" if sensed else "GND"), *([res("R1", (24, 23), "S1", "GND", "25m")] if sensed else []), nfet("Q2", (44, 19), "DS", "G2", "PGND2"),
             cap("C1", (24, 13), "VP", "GND"), cap("C2", (44, 13), "VOUT", "PGND2")]
    k = kinds(L.find_loops(context(board(tmp_path, items))))
    assert k.get("Q1") == "flyback-primary" and (k.get("Q2") == "flyback-secondary") == sensed


# ---- d: numbered copies of one pin ------------------------------------------------------------------------------


@pytest.mark.parametrize("sw, vout", [(["SW_4", "SW_5", "SW_7"], ["VOUT_14", "VOUT_15"]), (["SW1", "SW2"], ["VOUT", "VOUT"]), (["LX3", "LX4"], ["VOUT7", "VOUT8"])])
def test_numbers_that_tell_pins_of_one_net_apart_are_no_channels(tmp_path, sw, vout):
    u = chip("U1", (20, 20), ("VBAT", "VIN", "power_in"), ("GND", "PGND", "power_in"), *[("LXN", s) for s in sw], *[("+5V", o, "power_out") for o in vout], ("FBN", "FB"))
    l = one(see(tmp_path, [u, coil("L1", (20, 12), "VBAT", "LXN"), cap("C1", (15, 20), "VBAT", "GND"), cap("C2", (27, 21), "+5V", "GND")]))
    assert (l.kind, l.cap.ref) == ("boost-sync", "C2")


def test_numbers_on_different_nets_stay_channels(tmp_path):
    u = part("U1", (20, 20), (0, 0, "+12V", "VIN1", "power_in"), (0, 1, "GND", "PGND1", "power_in"), (0, 2, "SWA1", "SW1"), (6, 0, "+5V", "VIN2", "power_in"), (6, 1, "GND", "PGND2", "power_in"), (6, 2, "SWB2", "SW2"),
             value="DUAL", lib="x:QFN")
    v = see(tmp_path, [u, coil("L1", (18, 28), "SWA1", "+3V3"), coil("L2", (28, 28), "SWB2", "CORE"), cap("C3", (14, 28), "+3V3", "GND"), cap("C4", (32, 28), "CORE", "GND"),
                       cap("C1", (17, 20), "+12V", "GND"), cap("C2", (29, 20), "+5V", "GND")])
    assert sorted((l.pin.pinfunction, l.cap.ref) for l in v.loops) == [("VIN1", "C1"), ("VIN2", "C2")]


# ---- e: an inductor across a chip -------------------------------------------------------------------------------


def across(a="L1", b="L2", vin="VIN", vout="VOUT", value="1.5uH", more=()):
    u = chip("U1", (20, 20), ("VSYS", vin, "power_in"), ("+3V3", vout, "power_out"), ("NA", a), ("NB", b), ("GND", "PGND", "power_in"), ("FBN", "FB"), ("EN", "EN"))
    return [u, part("L5", (21, 12), (0, 0, "NA"), (2, 0, "NB"), value=value, lib="x:L_4020"), cap("C1", (26, 20), "VSYS", "GND"), cap("C2", (17, 20), "+3V3", "GND"), *more]


@pytest.mark.parametrize("a, b", [("L1", "L2"), ("LX1", "LX2"), ("SWA", "SWB"), ("X7", "X9")])
def test_an_inductor_between_two_pins_of_a_chip_is_a_buck_boost(tmp_path, a, b):
    v = see(tmp_path, across(a, b))
    assert {l.kind: l.cap.ref for l in v.loops} == {"buck-boost-in": "C1", "buck-boost-out": "C2"} and not v.skipped
    assert all(l.certain for l in v.loops) == (a != "X7")  # names that say nothing leave a doubt


@pytest.mark.parametrize("change", [
    {"a": "LA", "b": "LB", "vin": "VCC", "vout": "VOUT", "value": "2.7uH"},  # a tag reader's antenna
    {"value": "22nH"},  # a radio's matching part
    {"a": "OUTA", "b": "OUTB"},  # a bridge that drives a coil
    {"more": [cap("C9", (24, 12), "NB", "GND")]},  # the far end holds its voltage: a filter
    {"a": "X7", "b": "X9", "more": [part("J1", (30, 12), (0, 0, "NB"), (0, 2, "GND"), lib="Connector:Screw")]},  # it leaves the board
])
def test_other_inductors_between_two_pins_are_no_buck_boost(tmp_path, change):
    assert not [k for k in kinds(L.find_loops(context(board(tmp_path, across(**change))))).values() if k.startswith("buck-boost")]


# ---- f: a bridge between a positive and a negative supply ------------------------------------------------------


def rails(pos="+30V", neg="-30V", upper=None, lower=None, load="coil", caps="direct", gates=("GH", "GL"), driver=("HO", "LO")):
    items = [upper or nfet("Q1", (20, 14), pos, "GH", "SWN"), lower or nfet("Q2", (20, 18), "SWN", "GL", neg),
             chip("U1", (10, 16), (gates[0], driver[0]), (gates[1], driver[1]), ("GND", "GND", "power_in"), ("+5V", "VDD", "power_in"), ("P", "PWM")), cap("C8", (10, 24), pos, "GND"), cap("C9", (10, 28), neg, "GND")]
    items += {"coil": [coil("L1", (28, 16), "SWN", "SPK"), cap("C5", (33, 16), "SPK", "GND", "470nF")], "plug": [part("J1", (40, 16), (0, 0, "SWN"), (0, 5, "GND"), lib="Connector:Screw")]}[load]
    items += {"direct": [cap("C1", (15, 16), pos, neg, "1uF")], "split": [cap("C1", (16, 14), pos, "GND", "1uF"), cap("C2", (16, 18), "GND", neg, "1uF")], "none": []}[caps]
    return items


@pytest.mark.parametrize("pos, neg", [("+30V", "-30V"), ("VPP", "VNN")])
def test_a_bridge_between_two_supplies(tmp_path, pos, neg):
    l = next(l for l in see(tmp_path, rails(pos, neg)).loops)
    assert (l.kind, l.owner, l.cap.ref) == ("bridge", "Q1", "C1") and through(l) == ["C1", "Q1", "Q2"] and l.return_net == neg


def test_two_capacitors_by_way_of_ground_close_it_too(tmp_path):
    l = next(l for l in see(tmp_path, rails(caps="split")).loops)
    assert set(through(l)) == {"C1", "Q1", "Q2", "C2"} and not l.missing


def test_without_a_capacitor_that_is_said(tmp_path):
    ctx = context(board(tmp_path, rails(caps="none")))
    l, = L.find_loops(ctx).loops
    f, = L.check_hot_loop(ctx)
    assert l.missing == "input" and f.extra["loop"] == "capacitor" and "Q1" in f.title and "the low side's ground" not in f.fix


def test_a_complementary_pair_is_read_by_its_p_channel_part(tmp_path):
    p = part("Q1", (20, 14), (0, 0, "SWN", "D"), (1.5, 0, "GH", "G"), (0, 1.5, "+30V", "S"), value="PMOS_60V", lib="x:PowerFET")
    l = next(l for l in see(tmp_path, rails(upper=p)).loops)
    assert (l.kind, l.owner) == ("bridge", "Q1")


@pytest.mark.parametrize("change, listed", [
    ({"load": "plug", "driver": ("OUTA", "OUTB"), "pos": "+5VA", "neg": "-5VA"}, True),  # an analogue switch or a linear stage between ±5 V
    ({"pos": "VBUS", "neg": "VBAT", "lower": nfet("Q2", (20, 18), "VBAT", "GL", "SWN")}, False),  # two transistors that choose one of two supplies: both sources on the node
])
def test_other_transistor_pairs_between_two_supplies_are_no_bridge(tmp_path, change, listed):
    v = see(tmp_path, rails(**change))
    assert "bridge" not in kinds(v).values() and (not listed or "Q1" in {s["ref"] for s in v.skipped})


# ---- g: a second switch pin on the same supply -------------------------------------------------------------------


@pytest.mark.parametrize("near", [True, False])
def test_two_switch_pins_on_one_supply_pin_share_an_entry(tmp_path, near):
    u = part("U1", (20, 20), (0, 0, "N1", "SW1"), (0, 1, "VSYS", "PVDD", "power_in"), (0, 2, "N2", "SW2"), (0, -1, "GND", "PVSS1", "power_in"), (0, 3, "GND", "PVSS2", "power_in"), value="PMIC", lib="x:QFN")
    items = [u, coil("L1", (26, 14), "N1", "+2V"), coil("L2", (26, 28), "N2", "+3V3"), cap("C3", (31, 14), "+2V", "GND"), cap("C4", (31, 28), "+3V3", "GND"), cap("C1", (17 if near else 3, 21), "VSYS", "GND")]
    ctx = context(board(tmp_path, items))
    v = L.find_loops(ctx)
    nets = {n for l in v.loops for n in (l.nets | {l.switch})}
    assert {"N1", "N2"} <= nets and not v.skipped and (near or len(v.loops) == 1 and [x["pins"] for x in v.loops[0].legs] == [["SW1"], ["SW2"]])
    if not near:
        f, = L.check_hot_loop(ctx)
        assert "SW1 and SW2 both draw on this pin" in f.explanation


# ---- a boost output with too little on it -----------------------------------------------------------------------


def booster(*out, feeds="plug", l="1.2uH"):
    u = chip("U1", (20, 20), ("VBAT", "VIN", "power_in"), ("+12V", "VOUT", "power_out"), ("LXN", "SW"), ("FBN", "FB"), ("GND", "PGND", "power_in"))
    load = {"plug": part("J1", (52, 30), (0, 0, "+12V"), (0, 5, "GND"), lib="Connector:Screw"),
            "display": part("J1", (52, 20), *[(0, i, "+12V" if i == 3 else "GND" if i == 0 else f"D{i}") for i in range(12)], lib="Connector:FPC_12"),
            "chip": part("U5", (52, 30), (0, 0, "+12V", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "SIG", "IN"), value="SENSOR", lib="x:QFN")}[feeds]
    return [u, part("L1", (22, 12), (0, 0, "VBAT"), (2, 0, "LXN"), value=l, lib="x:L_4020"), cap("C1", (26, 20), "VBAT", "GND"), cap("C2", (17, 20.5), "+12V", "GND", "100nF"), load, *out]


FAR = cap("C3", (48, 30), "+12V", "GND", "220uF")


def test_a_power_boost_with_its_next_capacitor_far_away_is_reported(tmp_path):
    ctx = context(board(tmp_path, booster(FAR)))
    f, = L.check_hot_loop(ctx)
    l, = L.find_loops(ctx).loops
    assert (l.cap.ref, l.reserve["ref"], l.reserve["power"]) == ("C2", "C3", True) and f.title == "U1 has less than 1 µF at its output" and f.extra["loop"] == "capacitor"
    assert "C3 (220uF), is " in f.explanation and "1 µF or more right at U1.VOUT" in f.fix and "move" not in f.extra


def test_without_any_larger_capacitor_it_says_so(tmp_path):
    f, = L.check_hot_loop(context(board(tmp_path, booster())))
    assert "No capacitor of 1 µF or more leads from +12V to GND" in f.explanation


@pytest.mark.parametrize("feeds", ["display", "chip"])
def test_a_quiet_bias_boost_gets_a_note_only(tmp_path, feeds):
    ctx = context(board(tmp_path, booster(FAR, feeds=feeds, l="22uH")))
    l, = L.find_loops(ctx).loops
    assert not L.check_hot_loop(ctx) and l.reserve["ref"] == "C3" and any("less than 1 µF" in n for n in l.notes)


@pytest.mark.parametrize("near", [
    [cap("C4", (17, 24), "+12V", "GND", "10uF")], [cap("C4", (17, 24), "+12V", "GND", "470nF"), cap("C5", (17, 26), "+12V", "GND", "470nF")],  # one, or several that add up
    [part("C4", (17, 24), (-0.5, 0, "+12V"), (0.5, 0, "GND"), value="CAP", lib="x:C_1210")],  # a value nobody can read
    [part("FB1", (15, 24), (0, 0, "+12V"), (1, 0, "V12F"), value="600R@100MHz", lib="x:L_0805"), cap("C4", (16, 26), "V12F", "GND", "22uF")],  # behind a bead
])
def test_enough_capacitance_nearby_is_silent(tmp_path, near):
    ctx = context(board(tmp_path, booster(FAR, *near)))
    assert not L.check_hot_loop(ctx) and all(l.reserve is None for l in L.find_loops(ctx).loops)


# ---- a bridge that rectifies ---------------------------------------------------------------------------------------


def h_bridge(*feed):
    """Four transistors between RAIL and ground, both nodes on a connector."""
    items = [chip("U1", (30, 34), ("GA", "TG1"), ("GB", "BG1"), ("GC", "TG2"), ("GD", "BG2"), ("GND", "GND", "power_in"), ("RAIL", "VDD", "power_in"))]
    for i, (x, node) in enumerate([(14, "N1"), (30, "N2")]):
        items += [nfet(f"Q{2 * i + 1}", (x, 12), "RAIL", "GA" if i == 0 else "GC", node), nfet(f"Q{2 * i + 2}", (x, 16), node, "GB" if i == 0 else "GD", "GND")]
    return [*items, part("J1", (22, 30), (0, 0, "N1"), (0, 5, "N2"), lib="Connector:Screw"), cap("C1", (10, 14), "RAIL", "GND"), *feed]


LOAD = [nfet("Q9", (44, 12), "RAIL", "GE", "VSW"), cap("C2", (48, 12), "VSW", "GND"), chip("U3", (52, 12), ("VSW", "VIN", "power_in"), ("GND", "GND", "power_in"), ("S1", "IO"))]


def test_a_bridge_that_brings_the_supply_in_is_listed_and_no_loop(tmp_path):
    v = see(tmp_path, h_bridge(*LOAD))
    assert not v.loops and {"Q1", "Q3"} == {s["ref"] for s in v.skipped} and all("rectifies the input" in s["reason"] for s in v.skipped)


@pytest.mark.parametrize("feed", [
    [part("J2", (50, 30), (0, 0, "RAIL"), (0, 5, "GND"), lib="Connector:Barrel")],
    [part("F1", (50, 20), (0, 0, "RAIL"), (2, 0, "VIN"), value="5A", lib="x:Fuse"), part("J2", (50, 30), (0, 0, "VIN"), (0, 5, "GND"), lib="Connector:Barrel")],  # behind a fuse
    [dio("D1", (50, 20), "VIN", "RAIL"), part("J2", (50, 30), (0, 0, "VIN"), (0, 5, "GND"), lib="Connector:Barrel")],  # behind a diode
    [nfet("Q9", (44, 12), "RAIL", "GE", "VBAT"), part("BT1", (52, 30), (0, 0, "VBAT"), (0, 5, "GND"), lib="Battery:Holder")],  # behind a protection transistor
    [part("TP1", (50, 20), (0, 0, "RAIL"), lib="TestPoint:Pad")],  # a wire pad
])
def test_a_motor_bridge_with_a_supply_of_its_own_stays_a_bridge(tmp_path, feed):
    assert kinds(see(tmp_path, h_bridge(*feed, *(LOAD[2:] if feed[0][1] == "Q9" else LOAD)))) == {"Q1": "bridge", "Q3": "bridge"}


@pytest.mark.parametrize("status", ["likely", "possible"])
def test_advice_on_a_board_with_two_circuits_stays_on_one_side(tmp_path, monkeypatch, status):
    from emc_advisor import isolation

    path = board(tmp_path, booster(FAR))
    for ok in (True, False):
        ctx = context(path)
        ctx.isolation = replace(ctx.isolation, status=status)
        monkeypatch.setattr(isolation, "may_join", lambda c, a, b, ok=ok: None if ok and (a, b) == ("+12V", "GND") else {"code": "gap", "text": "x"})
        monkeypatch.setattr(isolation, "_others", lambda c, a, b: ([], []))
        f, = L.check_hot_loop(ctx)
        assert ok or "Possible isolation" in f.fix
        assert f.fix.endswith("Keep it on its own side of the gap.") == (ok and status == "likely") and "gap" not in f.fix.replace("side of the gap", "") and f.fix.startswith("Add a ceramic") == ok and "move" not in f.extra


def test_a_missing_capacitor_across_two_circuits_is_not_advised(tmp_path, monkeypatch):
    from emc_advisor import isolation

    ctx = context(board(tmp_path, rails(caps="none")))
    ctx.isolation = replace(ctx.isolation, status="possible")
    monkeypatch.setattr(isolation, "may_join", lambda c, a, b: {"code": "gap", "text": "x"})
    f, = L.check_hot_loop(ctx)
    assert L.find_loops(ctx).loops[0].missing and f.fix.startswith("Possible isolation") and "Add" not in f.fix


# ---- what the texts say ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("pos, neg, volts", [("+30V", "-30V", "(60 V by their names)"), ("+3V3", "-5V", "(8.3 V by their names)"), ("VPP", "VNN", ""), ("+48V", "VNN", "")])
def test_a_capacitor_across_two_supplies_is_rated_for_both(tmp_path, pos, neg, volts):
    f, = L.check_hot_loop(context(board(tmp_path, rails(pos, neg, caps="none"))))
    assert f"across {pos} and {neg}, so rate it for the full voltage between them" in f.fix and (volts in f.fix if volts else "by their names" not in f.fix)
    assert f"leads from there to {neg}: there is none farther away either" in f.explanation


def shunted(*caps):
    return [nfet("Q1", (30, 14), "VM", "GH", "PH_A"), nfet("Q2", (30, 18), "PH_A", "GL", "LOW"), res("R1", (30, 23), "LOW", "GND", "1mR"), coil("L1", (38, 16), "PH_A", "OUT"), *caps]


def test_a_bridge_closed_only_above_the_shunt_is_drawn_that_way(tmp_path):
    bulk = [electro(r, (12, y), "VM", "LOW", "220uF") for r, y in (("C1", 14), ("C2", 26))]
    ctx = context(board(tmp_path, shunted(*bulk, cap("C3", (2, 38), "VM", "GND"))))
    l, = L.find_loops(ctx).loops
    f, = L.check_hot_loop(ctx)
    assert l.missing and through(l) == ["C1", "Q1", "Q2"] and l.return_net == "LOW"
    assert "the nearest one, C1 (220uF)" in f.explanation and "electrolytic" in f.explanation and "full voltage between" not in f.fix


def test_capacitors_above_the_shunt_are_named(tmp_path):
    items = [x for x in driven_winding(r="0.1") if x[1] != "C1"]
    f, = L.check_hot_loop(context(board(tmp_path, [*items, electro("C5", (14, 13), "TX_PH", "SRC", "220uF"), cap("C3", (2, 38), "TX_PH", "GND")])))
    assert "C3 (10uF)" in f.explanation and "is C5 (220uF), but it returns above the current shunt R1 and not at GND; it is an electrolytic capacitor" in f.explanation


def test_without_such_capacitors_nothing_is_said_of_the_shunt(tmp_path):
    f, = L.check_hot_loop(context(board(tmp_path, shunted(cap("C3", (2, 38), "VM", "GND")))))
    assert "shunt" not in f.explanation and "mm round, measured straight" in f.explanation


@pytest.mark.parametrize("lib, value, words", [
    ("X:WE_CP_Rect_L18.0mm_W10.0mm", "2.2u", ""), ("Capacitor_THT:C_Radial_D5.0mm", "1uF", ""), ("Capacitor_SMD:C_0805", "10uF", ""), ("Capacitor_SMD:CP_Elec_8x10", "22uF X7R", ""),
    ("Capacitor_SMD:C_Elec_10x10.2", "220uF", "an electrolytic capacitor"), ("Capacitor_THT:C_Radial_D10.0mm", "1000uF", "an electrolytic capacitor"),
    ("Capacitor_Tantalum_SMD:CP_EIA-3216-18", "10uF", "a tantalum capacitor"), ("x:CP_7343", "47uF", "an electrolytic or tantalum capacitor")])
def test_a_capacitor_type_is_named_only_where_it_shows(tmp_path, lib, value, words):
    ctx = context(board(tmp_path, [part("C1", (10, 10), (0, 0, "A"), (5, 0, "GND"), value=value, lib=lib)]))
    c = next(f for f in ctx.board.footprints if f.ref == "C1")
    assert L._type_words(c) == words


def test_the_closest_plane_is_named_with_its_share_of_the_path(tmp_path):
    items = [nfet("Q1", (10, 10), "VM", "GH", "PH_A"), nfet("Q2", (10, 26), "PH_A", "GL", "GND"), coil("L1", (18, 18), "PH_A", "OUT"), cap("C1", (4, 10), "VM", "GND")]
    both = {"In1.Cu": [("GND", [(1, 1, 59, 17)])], "In2.Cu": [("GND", [(1, 1, 59, 39)])]}
    texts = []
    for name, planes in (("part", both), ("one", {"In2.Cu": both["In2.Cu"]})):
        ctx = context(board(tmp_path, items, name=name, planes=planes))
        l, = L.find_loops(ctx).loops
        texts.append((l.m["near"], L._question(ctx, l, [l], None).explanation))
    (near, text), (alone, plain) = texts
    assert near["plane"] == "In1.Cu" and 0.2 < near["path_share"] < 0.8 and "on In1.Cu" in text and "of the path" in text and "In2.Cu" in text
    assert alone["plane"] == "In2.Cu" and "In1.Cu" not in plain


def electro(ref, at, a, b, value="47uF"):
    return part(ref, at, (-1, 0, a), (1, 0, b), value=value, lib="Capacitor_SMD:CP_Elec_6.3x7.7")


def test_the_only_one_names_a_nearer_capacitor_that_returns_elsewhere(tmp_path):
    items = [nfet("Q1", (30, 14), "VM", "GH", "PH_A"), nfet("Q2", (30, 18), "PH_A", "GL", "GND"), coil("L1", (38, 16), "PH_A", "OUT"), electro("C1", (24, 14), "VM", "GND")]
    texts = {}
    for name, more in (("plain", []), ("elsewhere", [cap("C2", (28, 11), "VM", "RAW_MINUS", "100nF")]), ("small", [cap("C2", (28, 11), "VM", "RAW_MINUS", "1nF")]), ("two", [electro("C3", (24, 19), "VM", "GND")])):
        f, = L.check_hot_loop(context(board(tmp_path, items + more, name=name)))
        assert "only an electrolytic" in f.title
        texts[name] = f.explanation
    assert "is the only one of 100 nF or more within 10 mm that leads from there to GND" in texts["plain"] and "C2" not in texts["plain"]
    assert "is C2 (100nF), but it returns to RAW_MINUS and not to GND" in texts["elsewhere"]
    assert "C2" not in texts["small"]  # it is no capacitor of 100 nF or more, so the sentence holds without it
    assert "are the only ones" in texts["two"] and "C1" in texts["two"] and "C3" in texts["two"]


def test_the_nearest_one_names_a_nearer_capacitor_of_another_net(tmp_path):
    items = [nfet("Q1", (30, 14), "VM", "GH", "PH_A"), nfet("Q2", (30, 18), "PH_A", "GL", "GND"), coil("L1", (38, 16), "PH_A", "OUT"), cap("C3", (2, 38), "VM", "GND"), cap("C2", (27, 12), "VM", "RAW_MINUS", "100nF")]
    f, = L.check_hot_loop(context(board(tmp_path, items)))
    assert "within 10 mm that leads from there to GND: the nearest one, C3 (10uF)" in f.explanation and "is C2 (100nF), but it returns to RAW_MINUS and not to GND" in f.explanation


def test_a_boost_output_names_a_larger_capacitor_that_returns_elsewhere(tmp_path):
    f, = L.check_hot_loop(context(board(tmp_path, booster(FAR, cap("C7", (28, 10), "+12V", "RAW_MINUS", "22uF")))))
    assert "less than 1 µF" in f.title and "is C7 (22uF), but it returns to RAW_MINUS and not to GND" in f.explanation


def test_a_nearer_capacitor_of_another_chip_is_said_to_be_one(tmp_path):
    t = part("T1", (30, 15), (0, 0, "VM", "AA"), (0, 4, "DR", "AB"), (8, 0, "S1"), (8, 4, "S2"), value="TRAFO", lib="Transformer:EE16")
    items = [t, nfet("Q1", (24, 19), "DR", "G", "GND"), cap("C1", (22, 13), "VM", "GND"), chip("U2", (20, 13), ("VM", "VDD", "power_in"), ("GND", "GND", "power_in"), ("A", "IN"), ("B", "OUT"))]
    texts = [L.check_hot_loop(context(board(tmp_path, items + more, name=name)))[0].explanation for name, more in (("far", [cap("C4", (46, 10), "VM", "GND")]), ("alone", []))]
    assert all("that leads from there to GND and serves no other chip: " in t for t in texts)
    assert all("the nearest one, C1 (10uF), is 8 mm away and serves U2" in t for t in texts)  # a farther free one does not replace it
    assert "the nearest one, C1 (10uF), is 8 mm away and serves U2" in texts[1]
