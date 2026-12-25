"""Which part plays which role in a switching loop, and when the tool has to stay silent. Each board is the smallest that shows one rule;
what must come out follows from the circuit as it is described here, never from the tool. Most of them are wrong findings that graders met on
real boards, reduced to the connection that misled the tool."""

import pytest
from boards import Pcb, half_bridge

from emc_advisor.analysis import analyse, build_context
from emc_advisor.board import load_board
from emc_advisor.loops import find_loops, parse_farads
from emc_advisor.project import load_setup

R0603, SOT, SOIC = "Resistor_SMD:R_0603_1608Metric", "Package_TO_SOT_SMD:SOT-23", "Package_SO:SOIC-16"


def loops(b: Pcb, folder):
    path = b.save(folder)
    return find_loops(build_context(load_board(path), load_setup(path))[0])


def ground(b: Pcb) -> Pcb:
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    return b


def part(b: Pcb, ref, value, lib, at, pins, pitch=1.27) -> Pcb:
    """A chip whose pins (net, name, type) stand in two rows of ``pitch``, half of them in each."""
    half = (len(pins) + 1) // 2
    return b.part(ref, value, lib, at, [(str(i + 1), (i % half * pitch, 0 if i < half else 5), (.6, .6), *p) for i, p in enumerate(pins)])


def coil(b: Pcb, ref, at, a, z) -> Pcb:
    return b.part(ref, "10uH", "Inductor_SMD:L_1210", at, [("1", (-1.5, 0), (1, 2), a), ("2", (1.5, 0), (1, 2), z)])


def resistor(b: Pcb, ref, at, a, z, value) -> Pcb:
    return b.part(ref, value, R0603, at, [("1", (-.8, 0), (.8, .9), a), ("2", (.8, 0), (.8, .9), z)])


def bare(b: Pcb, ref, value, at, *nets, lib="Package_TO_SOT_THT:TO-220-3") -> Pcb:
    """A transistor in a file without pin names."""
    return b.part(ref, value, lib, at, [(str(i + 1), (2 * (i - 1), 0), (1, 1), n) for i, n in enumerate(nets)])


# ---- transistors -----------------------------------------------------------------------------------


@pytest.mark.parametrize("names", ["Q", "M"])
def test_the_driver_of_a_bridge_is_not_the_bridge(tmp_path, names):
    """A bipolar transistor of the gate driver returns to the switch node, not to a supply. A capacitor from there to ground would be
    charged and emptied in every cycle. The switches are the two MOSFETs between supply and ground, also if they are called M1 and M2.
    Wrong: the hidden fix hangs 100 nF on the switch node."""
    b = ground(Pcb())
    bare(b, f"{names}1", "IPP086N10N3", (10, 8), "HG", "VIN", "SW")
    bare(b, f"{names}2", "IPP086N10N3", (10, 16), "LG", "SW", "GND")
    coil(b, "L1", (20, 12), "SW", "VOUT").cap("C1", (4, 4), "VIN", "GND", "10u").cap("C2", (26, 12), "VOUT", "GND", "10u")
    bare(b, "Q7", "2N5401", (30, 20), "HB", "DRV", "SW", lib="Package_TO_SOT_THT:TO-92")
    bare(b, "Q8", "2N5551", (30, 25), "PWM", "GND", "DRV", lib="Package_TO_SOT_THT:TO-92")
    resistor(b, "R1", (36, 20), "HB", "HG", "10")
    found = loops(b, tmp_path)
    assert {(l.owner, l.pin.net, l.switch) for l in found.loops} == {(f"{names}1", "VIN", "SW")}
    res = analyse(tmp_path / "board.kicad_pcb")[1]
    assert not [f for f in res["findings"] if f["check"] == "hot_loop" and f["metric_name"].startswith("pin to") and "SW" in f["nets"]]


def test_two_transistors_in_one_package_are_two(tmp_path):
    """The N-channel half pulls the gate of the P-channel half, which passes 5 V on to a plug: a load switch. Pins S1 and D2 belong to
    different transistors, so nothing joins the output to ground. Wrong: "switches with no input capacitor"."""
    b = ground(Pcb())
    part(b, "Q1", "NTZD3155C", "Package_TO_SOT_SMD:SOT-563", (15, 12), [("GND", "S1"), ("KEY_EN", "G1", "input"), ("KEY", "D2"), ("+5V", "S2"), ("GATE", "G2", "input"), ("GATE", "D1")])
    resistor(b, "R1", (24, 12), "+5V", "GATE", "5k1")
    b.cap("C1", (5, 25), "+5V", "GND").part("J1", "Conn", "Connector:Conn_01x02", (34, 12), [("1", (0, 0), (1, 1), "KEY"), ("2", (0, 2), (1, 1), "GND")])
    assert not loops(b, tmp_path).loops


def test_a_dual_transistor_is_still_a_bridge(tmp_path):
    """The same package with its halves in series, "D2/S1" on the node between them, is a half bridge and its loop is found."""
    b = ground(Pcb())
    part(b, "Q1", "FDMD8240", "Package_DFN_QFN:DFN-8", (15, 12), [("VIN", "D1"), ("HG", "G1", "input"), ("SW", "D2/S1"), ("SW", "G1R"), ("LG", "G2", "input"), ("GND", "S2")])
    b.cap("C1", (10, 12), "VIN", "GND", "10u").cap("C2", (32, 12), "VOUT", "GND", "10u")
    coil(b, "L1", (26, 12), "SW", "VOUT")
    assert {(l.owner, l.cap.ref, l.switch) for l in loops(b, tmp_path).loops} == {("Q1", "C1", "SW")}


# ---- chips that switch nothing outside -------------------------------------------------------------


def test_an_isolator_is_no_motor_driver(tmp_path):
    """INA to OUTA over a barrier, with a supply and a ground for each side: logic in, logic out, on to a plug. Wrong: the user is
    asked for a capacitor to a ground of the other side."""
    b = ground(Pcb())
    part(b, "U1", "ADUM1402", SOIC, (12, 12), [("+3V3", "VCC1", "power_in"), ("GND", "GND1", "power_in"), ("TXA", "INA", "input"), ("TXB", "INB", "input"),
                                            ("OUTA", "OUTA", "output"), ("OUTB", "OUTB", "output"), ("VISO", "VCC2", "power_in"), ("GISO", "GND2", "power_in")])
    b.part("J1", "Conn", "Connector:Conn_01x04", (30, 10), [(str(i + 1), (0, 2 * i), (1, 1), n) for i, n in enumerate(("OUTA", "OUTB", "VISO", "GISO"))])
    b.cap("C1", (8, 12), "+3V3", "GND")
    assert not loops(b, tmp_path).loops


@pytest.mark.parametrize("lib, pins", [
    ("Converter_DCDC:Converter_DCDC_Murata_NMAxxxxDC_THT", [("+5V", "VIN+", "power_in"), ("GND", "VIN-", "power_in"), ("VP", "VOUT+", "power_out"), ("GISO", "0V", "power_out"), ("VN", "VOUT-", "power_out")]),
    ("Home:MP1584 Module", [("+5V", "VIN", "power_in"), ("GND", "GND", "power_in"), ("+3V3", "VOUT", "power_out"), ("GND", "GND", "power_out")])])
def test_a_finished_converter_module_is_said_to_be_one(tmp_path, lib, pins):
    """A module carries its switches, its coil and its capacitors. No loop of it runs on this board, and the list of parts that were not judged says why.
    Wrong: a missing capacitor "across" the isolation of the module."""
    b = ground(Pcb())
    part(b, "U1", "NMA0505", lib, (12, 12), pins, 2.54)
    if any(p[0] == "VP" for p in pins):
        coil(b, "L1", (28, 8), "VP", "+5VA").cap("C3", (34, 8), "+5VA", "GISO", "10u")
        coil(b, "L2", (28, 20), "VN", "-5VA").cap("C4", (34, 20), "GISO", "-5VA", "10u")
    found = loops(b, tmp_path)
    assert not found.loops and any(s["ref"] == "U1" and "finished" in s["reason"] for s in found.skipped)


# ---- the way of the current ------------------------------------------------------------------------


@pytest.mark.parametrize("value, led, shunt", [("R", False, True), ("0R1", False, True), ("0R1", True, False)])
def test_an_inner_switch_that_returns_through_its_sense_pins(tmp_path, value, led, shunt):
    """A boost chip whose switch comes out at two CS pins: the current returns through the resistor there and not at the GND pin. If the
    lamp's current also arrives at that net, the pin only measures it, and the loop closes at GND."""
    b = ground(Pcb())
    part(b, "U1", "OC5028", SOIC, (10, 12), [("SW", "SW", "output"), ("GND", "GND", "power_in"), ("CS", "CS", "input"), ("CS", "CS", "input"), ("+5V", "VDD", "power_in"), ("DIM", "DIM", "input")])
    coil(b, "L1", (6, 24), "+12V", "SW").cap("C1", (4, 4), "+12V", "GND", "10u").cap("C2", (24, 8), "VOUT", "GND", "10u").cap("C3", (16, 24), "+5V", "GND")
    b.part("D1", "SS34", "Diode_SMD:D_SMA", (18, 8), [("1", (2, 0), (1.5, 1.5), "VOUT", "K"), ("2", (-2, 0), (1.5, 1.5), "SW", "A")])
    resistor(b, "R1", (18, 14), "CS", "GND", value)
    if led:
        b.part("D2", "LED", "LED_SMD:LED_0805", (30, 14), [("1", (-1, 0), (1, 1), "CS", "K"), ("2", (1, 0), (1, 1), "VOUT", "A")])
    (l,) = [l for l in loops(b, tmp_path).loops if l.owner == "U1"]
    assert l.cap.ref == "C2" and ("R1" in {p.footprint for p in l.ring}) == shunt


def test_a_power_bank_chip_switches_at_its_output(tmp_path):
    """The coil leads to the battery, so the pulses run at VOUT. VIN only feeds the charger. Wrong: a capacitor asked for at VIN."""
    b = ground(Pcb())
    part(b, "U1", "IP5306", SOIC, (12, 12), [("VBUS", "VIN", "power_in"), ("KEY", "KEY", "input"), ("GND", "EP", "power_in"), ("VBAT", "BAT", "input"), ("LX", "SW", "output"), ("+5V", "VOUT", "output")])
    coil(b, "L1", (24, 22), "LX", "VBAT").cap("C1", (18, 17), "+5V", "GND", "22u").cap("C2", (34, 22), "VBAT", "GND", "22u").cap("C3", (36, 4), "VBUS", "GND", "10u")
    assert [(l.pin.net, l.cap.ref, l.missing) for l in loops(b, tmp_path).loops] == [("+5V", "C1", "")]


@pytest.mark.parametrize("small, side, taken", [("100n", "B.Cu", "C1"), ("10u", "B.Cu", "C9")])
def test_a_bridge_draws_on_its_own_large_capacitor(tmp_path, small, side, taken):
    """Two capacitors are equally near to the upper transistor. The one on its side holds the charge; a hundred times smaller one on the other side of the
    board gives a shorter line through the pads, but the bridge's current does not come from there. With equal values the shorter way counts."""
    b = half_bridge(cap=(22.9, 9))
    b.cap("C9", (21.8, 11.6), "VIN", "GND", small)
    b.parts[-1].side = side
    (l,) = loops(b, tmp_path).loops
    assert l.cap.ref == taken


# ---- where there is no layout yet ------------------------------------------------------------------


@pytest.mark.parametrize("cap, wired, judged", [((26, 12), False, True), ((60, 12), False, False), ((60, 12), True, True)])
def test_a_parked_part_is_not_measured(tmp_path, cap, wired, judged):
    """A capacitor that waits outside the outline without any copper is not placed: its distance says nothing. On the board it is judged before a
    track is drawn, as that is when a loop is cheapest to shorten; and copper that leads outside belongs to a second board in the file."""
    b = half_bridge(cap=cap)
    if wired:
        b.track("VIN", "F.Cu", (21, 10), (cap[0] - 0.8, 12))
    found = loops(b, tmp_path)
    assert bool(found.loops) == judged
    assert judged or any("not placed yet" in s["reason"] for s in found.skipped)


# ---- the rest --------------------------------------------------------------------------------------


@pytest.mark.parametrize("value, farads", [("CGA9N3X7R1H106K230KB", 10e-6), ("C2012X7R1H104K", 100e-9), ("GRM319R61E105KC36D", 1e-6), ("4u7", 4.7e-6), ("C_0402_100nF/50V", 100e-9), ("10uF X7R", 10e-6), ("100n X7R 0603", 100e-9)])
def test_the_value_of_a_part_number(value, farads):
    """Makers write the capacitance as two digits and a power of ten in pF. Wrong: 10 uF at the switch is read as 9.3 nF and "missing"."""
    assert parse_farads(value) == pytest.approx(farads)


def test_copies_of_a_stage_take_one_place(tmp_path):
    """One converter drawn twice has one fault: one entry in the main list that names the other as well."""
    b = ground(Pcb(w=90))
    for k, x in enumerate((0, 45)):
        n = f"_{'ab'[k]}"
        part(b, f"U{k + 1}", "TPS54360", SOIC, (x + 8, 6), [("VIN", "VIN", "power_in"), ("FB" + n, "FB", "input"), ("GND", "GND", "power_in"), ("SW" + n, "SW", "output")])
        b.cap(f"C{k + 1}", (x + 4, 6), "GND", "VIN", "10u").cap(f"C{k + 5}", (x + 36, 6), "VOUT" + n, "GND", "10u")
        coil(b, f"L{k + 1}", (x + 30, 6), "SW" + n, "VOUT" + n)
        b.part(f"D{k + 1}", "SS510", "Diode_SMD:D_SMA", (x + 20, 20), [("1", (-2, 0), (1.5, 1.5), "SW" + n, "K"), ("2", (2, 0), (1.5, 1.5), "GND", "A")])
    res = analyse(b.save(tmp_path))[1]
    mine = [f for f in res["findings"] if f["check"] == "hot_loop"]
    assert {f["refs"][0] for f in mine} == {"U1", "U2"}
    assert sum(f["list"] == "main" and not f["merged_into"] for f in mine) == 1
