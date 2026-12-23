"""Hot loops on circuits the engine was not fitted to: made-up boards with other names, pin orders and packages. What is
right by circuit theory has to be proposed; what switches and is not understood has to be listed; the rest stays silent."""

import json

import pytest

from emc_advisor import loops as L

from .test_loops import board, bridge, ring
from .test_rules import cap, coil, context, part


def see(tmp_path, items, power_class=False):
    p = board(tmp_path, items)
    if power_class:  # every net in a wide "Power" class, as many designers do
        p.with_suffix(".kicad_pro").write_text(json.dumps({"net_settings": {"classes": [{"name": "Power"}], "netclass_patterns": [{"netclass": "Power", "pattern": "*"}]}}))
    ctx = context(p)
    v = L.find_loops(ctx)
    for l in v.loops:  # whatever is proposed can be confirmed as it is
        if l.ring and not l.missing:
            assert L.validate(ctx, L._refs(l.ring), l.return_net)["ok"], (ring(l), L.validate(ctx, L._refs(l.ring), l.return_net)["errors"])
    for s in v.skipped:  # and what is listed starts a drawing that holds together
        assert s["reason"] and L.validate(ctx, s["known"], whole=False)["errors"] == [], s
    return v


def one(v):
    assert len(v.loops) == 1 and not v.skipped, ([(l.owner, l.kind, ring(l)) for l in v.loops], v.skipped)
    return v.loops[0]


def quiet(v):
    assert not v.loops and not v.skipped, ([(l.owner, l.kind, ring(l), l.reason) for l in v.loops], v.skipped)


def nfet(ref, at, d, g, s, names=True):
    x = ("D", "G", "S") if names else ("", "", "")
    return part(ref, at, (0, 0, d, x[0]), (1.5, 0, g, x[1]), (0, 1.5, s, x[2]), lib="x:PowerFET")


def diode(ref, at, a, k, value="SS34"):
    return part(ref, at, (0, 0, k, "K"), (2, 0, a, "A"), value=value, lib="Diode_SMD:D_SMB")


def res(ref, at, a, b, value):
    return part(ref, at, (0, 0, a), (1, 0, b), value=value, lib="x:R_1206")


# ---- converters inside bigger chips ---------------------------------------------------------------------------


def radio(sw="VDCDC", names=True, coil_value="2.2uH"):
    pins = [(0, 0, "RAIL_A", "VDDIO", "power_in"), (0, 4, "RAIL_B", "VDDPWR", "power_in"), (0, 5, "N1", sw, "power_out"), (0, 6, "GND", "VSS", "power_in"), (4, 0, "CORE", "VDDCORE", "power_in"),
            (4, 2, "N_RF", "RFIO"), (4, 3, "D0", "P0.01"), (4, 4, "D1", "P0.02"), (4, 5, "D2", "P0.03"), (4, 6, "D3", "P0.04"), (2, 7, "GND", "EP", "passive"), (2, -1, "D4", "P0.05"), (3, -1, "D5", "P0.06")]
    return [part("U7", (20, 20), *(p if names else p[:3] for p in pins), value="RADIO", lib="x:QFN"), part("L3", (17, 30), (0, 0, "N1"), (2, 0, "CORE"), value=coil_value, lib="x:L_0603"),
            cap("C1", (18, 24), "RAIL_B", "GND", "4.7uF"), cap("C2", (18, 20), "RAIL_A", "GND", "1uF"), cap("C3", (22, 30), "CORE", "GND", "1uF"),
            part("L9", (28, 22), (0, 0, "N_RF"), (1, 0, "RAIL_A"), value="33nH", lib="x:L_0402")]


@pytest.mark.parametrize("sw", ["VDCDC", "DCC_OUT", "SMPSLX", "XYZ", "VCOIL"])
@pytest.mark.parametrize("wide", [False, True])
def test_an_odd_pin_that_drives_an_inductor_into_a_filtered_supply_is_a_switch_pin(tmp_path, sw, wide):
    l = one(see(tmp_path, radio(sw), wide))
    assert (l.kind, l.cap.ref, ring(l)[1]) == ("buck", "C1", "U7.VDDPWR")  # the supply beside the switch pin, not the first one


def test_a_chip_without_pin_names_is_read_from_its_nets(tmp_path):
    l = one(see(tmp_path, radio(names=False)))
    assert l.cap.ref == "C1" and not l.certain and any("no pin names" in u for u in l.unsure)


def test_a_matching_inductor_or_a_filter_is_no_converter(tmp_path):
    quiet(see(tmp_path, [x for x in radio(coil_value="47nH")]))
    u = part("U1", (20, 20), (0, 0, "VA", "AVDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "S1", "OUT"), (4, 0, "S2", "SDA"), (4, 1, "S3", "SCL"), (4, 2, "S4", "INT"))
    quiet(see(tmp_path, [u, coil("L1", (14, 20), "+3V3", "VA"), cap("C1", (18, 20), "VA", "GND"), cap("C2", (10, 20), "+3V3", "GND")]))


# ---- transistors ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("names", [True, False])
@pytest.mark.parametrize("wide", [False, True])
def test_a_half_bridge_is_known_by_its_connections(tmp_path, names, wide):
    items = [nfet("Q3", (20, 15), "RAIL", "G_H", "MID", names), nfet("Q8", (20, 19), "MID", "G_L", "GND", names), coil("L1", (28, 17), "MID", "LOAD"), cap("C5", (33, 17), "LOAD", "GND"), cap("C1", (17, 17), "RAIL", "GND")]
    l = one(see(tmp_path, items, wide))
    assert (l.kind, l.owner, l.cap.ref) == ("bridge", "Q3", "C1") and {p.footprint for p in l.ring} == {"C1", "Q3", "Q8"}


@pytest.mark.parametrize("ref", ["Q1", "U5"])
def test_two_transistors_in_one_package(tmp_path, ref):
    q = part(ref, (20, 15), (0, 0, "RAIL", "D1"), (0, 1, "GH", "G1"), (0, 2, "GND", "S2"), (0, 3, "GL", "G2"), (3, 0, "MID", "S1/D2"), (3, 1, "MID", "S1/D2"))
    l = one(see(tmp_path, [q, coil("L1", (28, 17), "MID", "LOAD"), cap("C5", (33, 17), "LOAD", "GND"), cap("C1", (17, 16), "RAIL", "GND")]))
    assert (l.kind, l.owner, l.cap.ref) == ("bridge", ref, "C1") and {p.net for p in l.ring} == {"RAIL", "MID", "GND"}
    q = part(ref, (20, 15), (0, 0, "MID", "S1"), (0, 1, "GH", "G1"), (0, 2, "GND", "S2"), (0, 3, "GL", "G2"), (3, 0, "RAIL", "D1"), (3, 1, "RAIL", "D1"), (3, 2, "MID", "D2"), (3, 3, "MID", "D2"))
    l = one(see(tmp_path, [q, coil("L1", (28, 17), "MID", "LOAD"), cap("C5", (33, 17), "LOAD", "GND"), cap("C1", (17, 16), "RAIL", "GND")]))
    assert [p.pinfunction for p in l.ring[1:-1]] == ["D1", "S1", "D2", "S2"]


def test_a_shunt_in_the_supply_is_in_the_loop(tmp_path):
    items = [nfet("Q1", (20, 15), "SNS_HI", "G_H", "MID"), nfet("Q2", (20, 19), "MID", "G_L", "GND"), coil("L1", (28, 17), "MID", "LOAD"), cap("C5", (33, 17), "LOAD", "GND"),
             res("R9", (17, 14), "RAIL", "SNS_HI", "5mR"), cap("C1", (15, 17), "RAIL", "GND")]
    l = one(see(tmp_path, items))
    assert "R9" in {p.footprint for p in l.ring} and l.cap.ref == "C1" and not l.missing


def test_phases_that_share_one_capacitor_each_have_a_loop(tmp_path):
    items = [x for i in range(2) for x in (nfet(f"Q{2 * i + 1}", (18 + 8 * i, 15), "RAIL", f"GH{i}", f"N{i}", False), nfet(f"Q{2 * i + 2}", (18 + 8 * i, 19), f"N{i}", f"GL{i}", "GND", False),
                                           coil(f"L{i + 1}", (18 + 8 * i, 26), f"N{i}", "LOAD"))]
    v = see(tmp_path, [*items, cap("C1", (23, 14), "RAIL", "GND"), cap("C5", (40, 26), "LOAD", "GND")])
    assert [(l.kind, l.cap.ref) for l in v.loops] == [("bridge", "C1")] * 2 and not v.skipped


def test_a_push_pull_gate_driver_and_a_load_switch_are_no_power_stage(tmp_path):
    items = [part("Q1", (20, 15), (0, 0, "VDRV", "C"), (1, 0, "PWM", "B"), (0, 1, "G", "E")), part("Q2", (20, 18), (0, 0, "GND", "C"), (1, 0, "PWM", "B"), (0, 1, "G", "E")), cap("C1", (17, 15), "VDRV", "GND"),
             nfet("Q3", (30, 15), "OUT_X", "G", "GND"), part("J1", (40, 15), (0, 0, "OUT_X"), (0, 2, "RAIL"))]
    quiet(see(tmp_path, items))
    items = [nfet("Q1", (20, 15), "+5V", "EN1", "SWITCHED"), nfet("Q2", (20, 19), "SWITCHED", "DIS", "GND"), cap("C1", (17, 15), "+5V", "GND"), cap("C2", (24, 15), "SWITCHED", "GND"), part("J1", (40, 15), (0, 0, "SWITCHED"), (0, 2, "GND"))]
    quiet(see(tmp_path, items))


def test_a_p_channel_inverter_closes_through_its_diode(tmp_path):
    items = [nfet("Q1", (20, 15), "NODE", "G1", "+5V"), diode("D1", (24, 15), "NEG", "NODE"), coil("L1", (22, 24), "NODE", "GND"), cap("C1", (17, 16), "+5V", "GND"), cap("C2", (28, 18), "NEG", "GND")]
    l = one(see(tmp_path, items))
    assert l.kind == "inverting" and {"C1", "Q1", "D1", "C2"} == {p.footprint for p in l.ring}


def test_a_coil_driver_with_its_freewheeling_diode(tmp_path):
    items = [nfet("Q1", (20, 15), "NODE", "G1", "GND"), diode("D1", (24, 15), "NODE", "+12V"), coil("L1", (22, 24), "NODE", "+12V"), cap("C1", (17, 16), "+12V", "GND")]
    l = one(see(tmp_path, items))
    assert {p.footprint for p in l.ring} == {"C1", "D1", "Q1"}


# ---- transformers, series capacitors ---------------------------------------------------------------------------


def resonant(shunt=True):
    tap = "TAP" if shunt else "VO"
    t = part("T1", (34, 15), (0, 0, "RES", "A"), (0, 6, "GND", "B"), (8, 0, "SA", "S1"), (8, 3, tap, "CT"), (8, 6, "SB", "S2"), value="LLC", lib="Transformer:ETD")
    return [nfet("Q1", (15, 15), "HV", "GH", "HB"), nfet("Q2", (15, 19), "HB", "GL", "GND"), cap("C1", (12, 17), "HV", "GND", "1uF"), cap("C7", (22, 15), "HB", "RES", "33nF"), t,
            nfet("Q3", (46, 14), "SA", "G3", "GND"), nfet("Q4", (46, 24), "SB", "G4", "GND"), cap("C2", (50, 19), "VO", "GND", "22uF"), *([res("R1", (44, 18), tap, "VO", "2mR")] if shunt else [])]


@pytest.mark.parametrize("shunt", [False, True])
def test_a_resonant_half_bridge_with_synchronous_rectifiers(tmp_path, shunt):
    v = see(tmp_path, resonant(shunt))
    kinds = {l.owner: l for l in v.loops}
    assert {o: l.kind for o, l in kinds.items()} == {"Q1": "bridge", "Q3": "flyback-secondary", "Q4": "flyback-secondary"} and not v.skipped
    assert kinds["Q3"].cap.ref == kinds["Q4"].cap.ref == "C2" and not kinds["Q3"].missing and ("R1" in {p.footprint for p in kinds["Q3"].ring}) == shunt


def test_a_rectifier_the_tool_cannot_follow_is_listed(tmp_path):
    t = part("T1", (30, 15), (0, 0, "+12V", "A"), (0, 4, "DR", "B"), (8, 0, "W1", "C"), (8, 4, "W2", "D"), value="TRAFO", lib="Transformer:EE16")
    items = [t, nfet("Q1", (24, 19), "DR", "G", "GND"), cap("C1", (24, 13), "+12V", "GND"), diode("D1", (42, 14), "W1", "VHV"), diode("D2", (42, 20), "W2", "VHV"), diode("D3", (46, 14), "SGND", "W1"),
             diode("D4", (46, 20), "SGND", "W2"), cap("C2", (50, 17), "VHV", "GND")]
    v = see(tmp_path, items)
    assert "Q1" in {l.owner for l in v.loops} and {"D1", "D2"} <= {l.owner for l in v.loops} | {s["ref"] for s in v.skipped}


@pytest.mark.parametrize("chip", [True, False])
def test_a_sepic_runs_through_its_series_capacitor(tmp_path, chip):
    sw = (part("U1", (20, 20), (0, 0, "VBATT", "VIN", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "N1", "SW", "output"), (2, 1, "FB", "FB")) if chip else nfet("Q1", (20, 20), "N1", "G", "GND"))
    items = [sw, coil("L1", (20, 12), "VBATT", "N1"), cap("C3", (25, 19), "N1", "N2", "1uF"), coil("L2", (25, 27), "N2", "GND"), diode("D1", (28, 19), "N2", "VO"), cap("C1", (17, 20), "VBATT", "GND"), cap("C2", (33, 20), "VO", "GND")]
    l = one(see(tmp_path, items))
    assert l.kind == "boost" and l.cap.ref == "C2" and {"C3", "D1"} <= {p.footprint for p in l.ring}


# ---- chips with a power ground of their own, old converters, modules ----------------------------------------------


def test_two_converters_with_power_grounds_on_links(tmp_path):
    pins = [(0, 0, "VSYS", "VPWR", "power_in"), (0, 1, "PG1", "PVSS1"), (0, 2, "N1", "LX_1"), (0, 5, "VSYS", "VPWR", "power_in"), (0, 6, "PG2", "PVSS2"), (0, 7, "N2", "LX_2"), (4, 0, "V1", "VOUT1"), (4, 5, "V2", "VOUT2"), (2, 9, "GND", "EP")]
    items = [part("U1", (20, 12), *pins), coil("L1", (12, 10), "N1", "V1"), coil("L2", (12, 24), "N2", "V2"), cap("C1", (17, 13), "VSYS", "PG1"), cap("C2", (17, 18), "VSYS", "PG2"), cap("C3", (30, 10), "V1", "GND"), cap("C4", (30, 20), "V2", "GND"),
             res("R1", (30, 30), "PG1", "GND", "0R"), res("R2", (35, 30), "PG2", "GND", "0R")]
    v = see(tmp_path, items)
    assert sorted((l.kind, l.cap.ref, l.return_net) for l in v.loops) == [("buck", "C1", "PG1"), ("buck", "C2", "PG2")] and not v.skipped


def test_a_converter_whose_switch_pin_is_called_out(tmp_path):
    u = part("U1", (20, 20), (0, 0, "VRAW", "VIN", "power_in"), (0, 1, "N1", "OUT", "output"), (0, 2, "GND", "GND", "power_in"), (0, 3, "V5", "FB"), (0, 4, "GND", "ON/OFF"), lib="x:TO-263-5")
    l = one(see(tmp_path, [u, diode("D1", (24, 22), "GND", "N1"), coil("L1", (28, 18), "N1", "V5"), cap("C1", (17, 20), "VRAW", "GND"), cap("C2", (34, 18), "V5", "GND")]))
    assert l.kind == "buck-diode" and "D1" in {p.footprint for p in l.ring} and l.cap.ref == "C1"


def test_a_module_with_its_inductor_inside_keeps_its_input_loop(tmp_path):
    u = part("U1", (20, 20), (0, 0, "RAIL", "VIN_1", "power_in"), (0, 1, "GND", "PGND_1", "power_in"), (0, 2, "GND", "AGND"), (4, 0, "+1V8", "VOUT_1"), (4, 1, "+1V8", "VOUT_2"), (4, 2, "FB", "FB"), (4, 3, "E", "EN"))
    l = one(see(tmp_path, [u, cap("C1", (17, 20), "RAIL", "GND"), cap("C2", (28, 20), "+1V8", "GND")]))
    assert (l.kind, l.cap.ref) == ("buck", "C1") and "inside" in l.reason and not l.certain


@pytest.mark.parametrize("pins", [
    [(0, 0, "+5V", "IN", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "+3V3", "OUT", "power_out"), (2, 1, "+5V", "EN")],
    [(0, 0, "+5V", "VIN", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "+3V3", "VOUT", "power_out"), (2, 1, "X1", "NR"), (2, 2, "GND", "EPAD")],
])
def test_a_linear_regulator_stays_silent(tmp_path, pins):
    quiet(see(tmp_path, [part("U1", (20, 20), *pins), cap("C1", (17, 20), "+5V", "GND"), cap("C2", (24, 20), "+3V3", "GND")]))


def test_a_chip_that_switches_the_far_end_of_a_bridges_inductor(tmp_path):
    u = part("U1", (30, 20), (0, 0, "N2", "SW2"), (0, 1, "GND", "PGND"), (4, 0, "VO", "VOUT"), (4, 2, "RAIL", "VIN", "power_in"), (4, 3, "GH", "HO"), (4, 4, "GL", "LO"), (0, 3, "N1", "SW1"), (0, 4, "B1", "BST1"))
    items = [u, nfet("Q1", (15, 15), "RAIL", "GH", "N1"), nfet("Q2", (15, 19), "N1", "GL", "GND"), coil("L1", (23, 12), "N1", "N2"), cap("C1", (12, 17), "RAIL", "GND"), cap("C2", (37, 20), "VO", "GND")]
    v = see(tmp_path, items)
    assert {(l.kind, l.owner, l.cap.ref) for l in v.loops} == {("bridge", "Q1", "C1"), ("buck-boost-out", "U1", "C2")} and not v.skipped


# ---- outputs that leave the board --------------------------------------------------------------------------------


def driver(*more, supply="VCC", outs=("OUTA", "OUTB"), ins=("IN1", "IN2"), on=("A", "B")):
    return part("U1", (20, 20), (0, 0, on[0], outs[0], "output"), (0, 1, "GND", "GND", "power_in"), (0, 2, "RAIL", supply, "power_in"), (0, 3, on[1], outs[1], "output"), (4, 0, "I1", ins[0], "input"), (4, 1, "I2", ins[1], "input"), *more)


PADS = [part("J1", (10, 20), (0, 0, "A"), lib="TestPoint:Pad_2mm"), part("J2", (10, 26), (0, 0, "B"), lib="TestPoint:Pad_2mm"), cap("C1", (18, 22), "RAIL", "GND")]


@pytest.mark.parametrize("chip", [driver(), driver(supply="VBB", outs=("OUT1", "OUT2"), ins=("PWM", "DIR")), driver(supply="VDD", outs=("OUT1", "OUT2"), ins=("INA", "INB")), driver(supply="VSB", outs=("OUT1B", "OUT2B"), ins=("IN1B", "IN2B"))])
def test_a_small_motor_driver_is_known_by_logic_in_and_wires_out(tmp_path, chip):
    l = one(see(tmp_path, [chip, *PADS]))
    assert (l.kind, l.cap.ref) == ("motor", "C1") and {"U1"} == {p.footprint for p in l.ring[1:-1]} and not l.certain


def test_outputs_to_a_connector_without_other_evidence_are_listed(tmp_path):
    v = see(tmp_path, [driver(ins=("CFG", "TRIM")), *PADS])
    assert not v.loops and [s["ref"] for s in v.skipped] == ["U1"] and "go straight to a connector" in v.skipped[0]["reason"] and v.skipped[0]["known"]


def test_a_filterless_class_d_amplifier(tmp_path):
    sound = part("U1", (20, 20), (0, 0, "A", "OUTP"), (0, 1, "GND", "GND"), (0, 2, "RAIL", "VDD", "power_in"), (0, 3, "B", "OUTN"), (4, 0, "S1", "BCLK"), (4, 1, "S2", "LRCLK"), (4, 2, "S3", "DIN"))
    l = one(see(tmp_path, [sound, *PADS]))
    assert (l.kind, l.cap.ref) == ("class-d", "C1")


@pytest.mark.parametrize("name, items", [
    ("a dual gate driver", [driver(ins=("INA", "INB")), nfet("Q1", (12, 20), "X", "A", "GND"), nfet("Q2", (12, 26), "Y", "B", "GND"), cap("C1", (18, 22), "RAIL", "GND")]),
    ("an op-amp", [driver((4, 2, "F1", "INA-"), (4, 3, "F2", "INB-"), ins=("INA+", "INB+")), res("R1", (25, 25), "A", "F1", "10k"), res("R2", (25, 28), "B", "F2", "10k"), *PADS]),
    ("an isolator", [driver(ins=("INA", "INB")), part("U2", (12, 20), (0, 0, "A", "RX"), (0, 1, "B", "TX"), (0, 2, "GND", "GND")), cap("C1", (18, 22), "RAIL", "GND")]),
    ("a dual load switch", [driver(ins=("EN1", "EN2"), outs=("OUT1", "OUT2")), *PADS, cap("C5", (14, 20), "A", "GND"), cap("C6", (14, 26), "B", "GND")]),
])
def test_other_chips_with_two_outputs_stay_silent(tmp_path, name, items):
    quiet(see(tmp_path, items))


def test_a_stepper_driver_with_its_sense_pins_on_ground(tmp_path):
    u = part("U1", (20, 20), (0, 0, "RAIL", "VSA", "power_in"), (0, 1, "GND", "SENSEA"), (0, 2, "A1", "OUT1A"), (0, 3, "A2", "OUT2A"), (8, 0, "RAIL", "VSB", "power_in"), (8, 1, "GND", "SENSEB"), (8, 2, "B1", "OUT1B"), (8, 3, "B2", "OUT2B"),
             (4, 0, "GND", "GND"), (4, 1, "S", "STEP"), (4, 2, "D", "DIR"))
    v = see(tmp_path, [u, cap("C1", (17, 20), "RAIL", "GND"), cap("C2", (31, 20), "RAIL", "GND"), part("J1", (50, 20), *((0, i, n) for i, n in enumerate(("A1", "A2", "B1", "B2"))))])
    assert sorted((l.kind, l.cap.ref, ring(l)[2]) for l in v.loops) == [("motor", "C1", "U1.SENSEA"), ("motor", "C2", "U1.SENSEB")] and not v.skipped


# ---- never silent ------------------------------------------------------------------------------------------------


def test_a_second_stage_that_is_not_understood_is_listed_beside_the_first(tmp_path):
    u = part("U1", (20, 20), (0, 0, "+12V", "VIN1", "power_in"), (0, 1, "GND", "PGND"), (0, 2, "N1", "SW1"), (4, 2, "N2", "SW2"), (4, 3, "V1", "FB1"))
    items = [u, coil("L1", (14, 26), "N1", "V1"), coil("L2", (30, 26), "N2", "+12V"), cap("C1", (17, 20), "+12V", "GND"), cap("C2", (10, 26), "V1", "GND")]
    v = see(tmp_path, items)
    assert [l.switch for l in v.loops] == ["N1"] and [(s["ref"], s["switch_nets"]) for s in v.skipped] == [("U1", ["N2"])]


def test_a_transistor_that_switches_an_inductor_without_a_diode_is_listed(tmp_path):
    v = see(tmp_path, [nfet("Q1", (20, 15), "N1", "G", "GND"), coil("L1", (26, 15), "N1", "+12V"), cap("C1", (30, 15), "+12V", "GND")])
    assert not v.loops and [s["ref"] for s in v.skipped] == ["Q1"]


def test_drawing_a_loop_takes_the_part_off_the_list(tmp_path):
    p = board(tmp_path, [driver(ins=("CFG", "TRIM")), *PADS])
    ctx = context(p)
    assert L.loop_view(ctx)["not_known"]
    items, _ = L.draw(ctx, [], [{"ref": "C1", "pin": "1"}, {"ref": "U1", "pin": "3"}, {"ref": "U1", "pin": "2"}, {"ref": "C1", "pin": "2"}])
    assert not L.refresh(ctx, items)["not_known"]


def test_a_nearer_but_small_capacitor_is_offered_with_a_warning(tmp_path):
    items = [part("U1", (20, 20), (0, 0, "+12V", "VIN"), (0, 1, "GND", "GND"), (2, 0, "N1", "SW")), coil("L1", (30, 12), "N1", "+3V3"), cap("C5", (33, 12), "+3V3", "GND"), cap("C9", (18.7, 20.5), "+12V", "GND", "2.2nF"),
             *(cap(f"C{i}", (17 - i, 20.5 + i), "+12V", "GND") for i in (1, 2, 3, 4))]
    ctx = context(board(tmp_path, items))
    l, = L.find_loops(ctx).loops
    opts = next(a for a in L.alternatives(ctx, l) if a["ref"] == "C1")["options"]
    assert l.cap.ref == "C1" and [o["ref"] for o in opts] == ["C2", "C3", "C9"] and "too small" in opts[-1]["warning"]


# ---- signals that look like power, and power that looks like a signal -------------------------------------------


def test_network_magnetics_with_protection_are_signals(tmp_path):
    t = part("T1", (30, 20), *((0, i, n, f) for i, (n, f) in enumerate((("ETH_TX_P", "TD+"), ("VCT", "CT"), ("ETH_TX_N", "TD-"), ("CHGND", "SH")))), value="749010012A", lib="Transformer:RJ45")
    esd = part("U4", (24, 20), (0, 0, "ETH_TX_P"), (0, 1, "GND"), (0, 2, "ETH_TX_N"), (2, 0, "ETH_TX_P"), (2, 2, "ETH_TX_N"))
    phy = part("U1", (12, 20), (0, 0, "ETH_TX_P", "TXP"), (0, 1, "ETH_TX_N", "TXN"), (0, 2, "GND", "GND"), (0, 3, "+3V3", "VDD"))
    quiet(see(tmp_path, [t, esd, phy, cap("C1", (34, 24), "VCT", "GND"), cap("C2", (10, 24), "+3V3", "GND")]))


def test_a_balanced_output_fed_through_chokes_is_no_converter(tmp_path):
    u = part("U1", (20, 20), (0, 0, "OP", "MIXOUT_P", "output"), (0, 1, "ON", "MIXOUT_N", "output"), (0, 2, "GND", "GND"), (0, 3, "VA", "VCC"), (0, 4, "I", "IN"))
    t = part("T1", (30, 20), (0, 0, "OP", "P1"), (0, 2, "ON", "P2"), (0, 1, "VA", "CT"), (3, 0, "O1", "S1"), (3, 2, "GND", "S2"), value="BALUN", lib="x:BALUN")
    quiet(see(tmp_path, [u, t, coil("L1", (24, 16), "OP", "VA"), coil("L2", (24, 26), "ON", "VA"), cap("C1", (17, 22), "VA", "GND")]))


def fet4(ref, at, d, g, s, sense):
    return part(ref, at, (0, 0, d, "D"), (1, 0, s, "S"), (2, 0, sense, "DS"), (3, 0, g, "G"), lib="Package_TO_SOT_THT:TO-247-4")


def test_a_gate_drivers_return_is_not_the_other_side_of_the_transistor(tmp_path):
    drv = part("U1", (10, 17), (0, 0, "GH", "OUTA"), (0, 1, "VSSA", "VSSA"), (0, 2, "GL", "OUTB"), (0, 3, "VSSB", "VSSB"), (0, 4, "PWM", "INA"), (0, 5, "GND", "GND"))
    items = [fet4("Q1", (20, 15), "HV", "GH", "MID", "VSSA"), fet4("Q2", (20, 19), "MID", "GL", "PG", "VSSB"), drv, cap("C8", (14, 14), "VDDA", "VSSA"), cap("C9", (14, 24), "VDDB", "VSSB")]
    v = see(tmp_path, items)
    assert not v.loops and [(s["ref"], s["switch_nets"]) for s in v.skipped] == [("Q1", ["MID"])] and "Q2" in v.skipped[0]["reason"]


def test_a_motor_driver_with_shunts_and_a_motor_as_the_load(tmp_path):
    u = driver()
    items = [u, res("R1", (14, 18), "A", "A2", "20m"), part("U9", (14, 14), (0, 0, "A", "IN+"), (0, 1, "A2", "IN-"), (0, 2, "GND", "GND"), (0, 3, "+3V3", "VCC"), (0, 4, "O", "SO")),
             part("M1", (8, 20), (0, 0, "A2"), (0, 2, "B"), (0, 4, "B"), (0, 6, "A2")), cap("C1", (18, 22), "RAIL", "GND")]
    l = one(see(tmp_path, items))
    assert (l.kind, l.owner, l.cap.ref) == ("motor", "U1", "C1")


def test_isolated_grounds_joined_by_a_small_capacitor(tmp_path):
    t = part("T1", (34, 15), (0, 0, "RES", "A"), (0, 6, "GND", "B"), (8, 0, "SA", "S1"), (8, 3, "TAP", "CT"), value="LLC", lib="Transformer:ETD")
    items = [nfet("Q1", (15, 15), "HV", "GH", "HB"), nfet("Q2", (15, 19), "HB", "GL", "GND"), cap("C1", (12, 17), "HV", "GND", "1uF"), cap("C7", (22, 15), "HB", "RES", "33nF"), t, nfet("Q3", (46, 14), "SA", "G3", "GNDISO"),
             cap("C9", (38, 21), "GND", "GNDISO", "1nF"), res("R1", (44, 18), "TAP", "+12V", "1mR"), cap("C2", (50, 17), "+12V", "GNDISO", "22uF"), part("J1", (56, 17), (0, 0, "+12V"), (0, 2, "GNDISO"))]
    sr, = [l for l in see(tmp_path, items).loops if l.owner == "Q3"]
    assert sr.cap.ref == "C2" and not sr.missing


def test_the_reservoir_of_a_rectified_winding_may_sit_at_its_regulator(tmp_path):
    t = part("T1", (30, 15), (0, 0, "+12V", "A"), (0, 4, "DR", "B"), (8, 0, "W1", "C"), (8, 4, "GND", "D"), value="TRAFO", lib="Transformer:EE16")
    items = [t, nfet("Q1", (24, 19), "DR", "G", "GND"), cap("C1", (24, 13), "+12V", "GND"), diode("D1", (42, 14), "W1", "VAUX"), cap("C2", (50, 15), "VAUX", "GND", "10uF"),
             part("U3", (53, 15), (0, 0, "VAUX", "VIN"), (0, 2, "GND", "GND"), (0, 4, "+5V", "VOUT")), cap("C3", (57, 20), "+5V", "GND")]
    l, = [l for l in see(tmp_path, items).loops if l.owner == "D1"]
    assert l.cap.ref == "C2" and not l.missing


@pytest.mark.parametrize("coiled", [False, True])
def test_a_power_ground_alone_is_no_power_stage(tmp_path, coiled):
    """PVDD and PGND also feed a PLL or a headphone output. The chip is listed only if a pin leads to something a power stage could feed."""
    u = part("U1", (20, 20), (0, 0, "+3V3", "PVDD", "power_in"), (0, 1, "GND", "PGND", "power_in"), (0, 2, "+3V3", "IOVDD", "power_in"), (4, 0, "PLL", "PLLFILT"), (4, 1, "N7", "LD7"), (4, 2, "S2", "BCLK"), (4, 3, "S3", "SDATA"))
    more = [part("J1", (30, 20), (0, 0, "N7"), (0, 2, "GND"))] if coiled else [res("R7", (30, 20), "N7", "S9", "1k")]
    v = see(tmp_path, [u, cap("C1", (17, 20), "+3V3", "GND"), res("R1", (28, 16), "PLL", "P2", "4k3"), *more])
    assert not v.loops and [s["ref"] for s in v.skipped] == (["U1"] if coiled else [])


def test_a_clearly_nearer_capacitor_of_another_chip_closes_the_loop(tmp_path):
    items = [driver(), *PADS[:2], *(cap(f"C{i}", (28, 21 + 1.5 * i), "RAIL", "GND") for i in (1, 2, 3, 4)), cap("C9", (18, 26), "RAIL", "GND"), part("U5", (18, 27.5), (0, 0, "RAIL", "VIN"), (0, 2, "GND", "GND"), (2, 0, "+5V", "VOUT"))]
    ctx = context(board(tmp_path, items))
    l, = [l for l in L.find_loops(ctx).loops if l.owner == "U1"]
    assert l.cap.ref == "C9" and not l.missing
    near = [*items[:-2], cap("C9", (20, 29), "RAIL", "GND"), part("U5", (20, 30.5), (0, 0, "RAIL", "VIN"), (0, 2, "GND", "GND"), (2, 0, "+5V", "VOUT"))]
    ctx = context(board(tmp_path, near, name="near"))  # hardly shorter than the free ones: then those that serve no other chip count
    l, = [l for l in L.find_loops(ctx).loops if l.owner == "U1"]
    assert l.cap.ref != "C9"


def test_an_uncertain_bridge_without_a_capacitor_is_held_down(tmp_path):
    items = [nfet("Q1", (20, 15), "+24V", "G1", "OUT_X"), nfet("Q2", (20, 19), "OUT_X", "G2", "GND"), part("J1", (40, 15), (0, 0, "OUT_X"), (0, 2, "+24V"), (0, 4, "GND")), cap("C1", (60, 60), "+24V", "GND")]
    ctx = context(board(tmp_path, items))
    for l in L.find_loops(ctx).loops:
        assert l.certain or L.judge(ctx, l)["severity"] <= 0.5


@pytest.mark.parametrize("load, n", [("J1", 1), ("K1", 0)])
def test_a_coil_outside_the_board_is_listed_and_a_relay_is_not(tmp_path, load, n):
    items = [nfet("Q1", (20, 15), "NODE", "G", "GND"), diode("D1", (24, 15), "NODE", "+24V"), part(load, (40, 15), (0, 0, "NODE"), (0, 2, "+24V")), cap("C1", (17, 16), "+24V", "GND")]
    v = see(tmp_path, items)
    assert not v.loops and [s["ref"] for s in v.skipped] == ["Q1"] * n
    quiet(see(tmp_path, [x for x in items if "D1" not in str(x)]))
