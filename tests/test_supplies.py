"""What makes a pin a supply pin, and which capacitor closes a switching loop. Each board here is the smallest that shows one
rule of circuits; what must come out is worked out from the board's description, never by the tool."""

import pytest
from boards import Pcb, half_bridge
from shapely.geometry import Polygon

from emc_advisor.analysis import analyse

SOIC = "Package_SO:SOIC-8"
R0603 = "Resistor_SMD:R_0603_1608Metric"


def run(b: Pcb, folder, **setup) -> dict:
    res = analyse(b.save(folder, **setup))[1]
    assert not res["errors"], res["errors"]
    return res


def caps_asked(res: dict) -> dict[str, dict]:
    """{pin: finding} of the capacitor findings."""
    return {f["subject"]: f for f in res["findings"] if f["check"] == "edge_decap" and "pin to decoupling cap" == f["metric_name"]}


def chip(*more, at=(20, 15), ref="U1", value="CHIP") -> tuple:
    """A chip with its supply on pad 1 (VDD, on +3V3), its ground on pad 2, an output on pad 3 and ``more`` pads to the right: (number,
    net, pin name, type) each, 2 mm apart."""
    pads = [("1", (0, 0), (.6, .6), "+3V3", "VDD", "power_in"), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in"), ("3", (0, 4), (.6, .6), "OUT", "OUT", "output")]
    pads += [(n, (2 * (i + 1), 0), (.6, .6), net, pin, kind) for i, (n, net, pin, kind) in enumerate(more)]
    return ref, value, SOIC, at, pads


def board(*parts) -> Pcb:
    """A four-layer board over ground with a 100 nF capacitor of +3V3 right at (20, 15), where ``chip`` has its supply pin."""
    b = Pcb()
    for p in parts:
        b.part(*p)
    b.cap("C1", (18.6, 15), "GND", "+3V3")
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    return b


def resistor(ref, at, a, b, value) -> tuple:
    return ref, value, R0603, at, [("1", (-.8, 0), (.8, .9), a), ("2", (.8, 0), (.8, .9), b)]


def fet(ref, at, gate, source, drain) -> tuple:
    return ref, "NMOS", "Package_TO_SOT_SMD:SOT-23", at, [("1", (-1, -1), (.6, .6), gate, "G", "input"), ("2", (-1, 1), (.6, .6), source, "S"), ("3", (1, 0), (.6, .6), drain, "D")]


# ---- supply pins ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("d", [3.0, 12.0])
def test_a_supply_pin_is_measured_to_its_capacitor(tmp_path, d):
    """A chip's supply current changes fast and comes from the nearest capacitor: the copper in between is the loop. From pad edge to
    pad edge that is the distance of the middles less half of each pad. 5 mm is the README's limit. Wrong: the check finds nothing at all."""
    b = board(chip())
    b.parts[-1].at = (20 - d, 15)  # C1: its +3V3 pad is 0.8 mm right of its middle, 0.8 mm wide
    edge = d - 0.8 - 0.4 - 0.3
    got = caps_asked(run(b, tmp_path))
    assert {k: f["metric_value"] for k, f in got.items()} == ({"U1.VDD": pytest.approx(edge, abs=0.05)} if edge > 5 else {})


@pytest.mark.parametrize("pin, net, load", [("ACDRV", "GDRV", "gate"), ("IP+", "PHASE", "bridge"), ("HV", "HVS", "divider"), ("PowerPAD", "RTN", "pad")])
def test_a_label_alone_makes_no_supply(tmp_path, pin, net, load):
    """A symbol may type any pin "power input": a gate driver's output, a current sensor's primary, a start-up pin behind megohms, the
    pad under the chip. A supply has a source: with nothing on the net that could feed one and no capacitor that holds it, no supply
    current can run there, so no capacitor can be missing. Wrong: the user is told to hang 100 nF on a gate, or on a switching node."""
    parts = [chip(("4", net, pin, "power_in"))]
    if load == "gate":
        parts += [fet("Q1", (30, 15), net, "GND", "+12V")]
    elif load == "bridge":
        parts += [fet("Q1", (30, 12), "HG", net, "+12V"), fet("Q2", (30, 18), "LG", "GND", net)]
    elif load == "divider":
        parts += [resistor("R1", (26, 12), net, "MID", "1M"), resistor("R2", (30, 12), "MID", "+12V", "1M")]
    else:
        parts += [resistor("R1", (26, 12), net, "SET", "30k")]
    res = run(board(*parts), tmp_path)
    assert not [f["title"] for f in res["findings"] if f["check"] == "edge_decap"]
    assert res["roles"][net]["role"] != "power"


def test_a_label_and_a_feed_make_a_question(tmp_path):
    """A pin typed "power input" under a name that says no supply, fed from a supply through a resistor, without a capacitor: a
    calibration pin is wired so, and so is a supply pin whose capacitor was forgotten. The board does not tell them apart, so the
    tool must not say that a capacitor is missing; it has to ask what the net is. Once the user says it is a supply, a supply pin without
    a capacitor is what there is. Wrong: 100 nF on a calibration resistor; or a forgotten capacitor that nobody hears of."""
    b = board(chip(("4", "CAL", "RREF", "power_in")), resistor("R1", (26, 15), "+3V3", "CAL", "100"))
    (f,) = [f for f in run(b, tmp_path / "a")["findings"] if f["check"] == "edge_decap"]
    assert f["title"].startswith("Is CAL a supply?") and "no decoupling cap" not in f["title"]
    assert f["extra"]["fix_waits_for"] == {"kind": "net", "nets": ["CAL"], "roles": {"CAL": "power"}}
    assert "100 nF" not in f["fix"]
    (f,) = [f for f in run(b, tmp_path / "b", roles={"CAL": "power"})["findings"] if f["check"] == "edge_decap"]
    assert f["title"] == "U1.RREF has no decoupling cap at all"


@pytest.mark.parametrize("wiring", ["series capacitor", "own output"])
def test_an_input_called_vin_is_no_supply(tmp_path, wiring):
    """An amplifier's inputs are called VIN too, and KiCad names an unnamed net after its pin. Behind a series capacitor no direct
    current can run, and a net that the chip's own output drives feeds nothing into the chip: neither is a supply, whatever the
    name. Wrong: a capacitor to ground on an audio input, or on an op-amp's feedback node."""
    net = "Net-(U1-VIN1)"
    b = board(chip(("4", net, "VIN1", "input"), ("5", net if wiring == "own output" else "Net-(U1-VOUT1)", "VOUT1", "output")))
    if wiring == "series capacitor":
        b.cap("C2", (26, 12), net, "LINE_IN", "1u")
    else:
        b.part(*resistor("R1", (26, 12), net, "Net-(R1-Pad2)", "2k"))
    res = run(b, tmp_path)
    assert not caps_asked(res)
    assert res["roles"][net]["role"] != "power"


def test_a_supply_pin_typed_as_input_stays_one(tmp_path):
    """The other side of the same rule: many symbols type a chip's only supply pin "input". With a capacitor to ground on its net the
    net holds a voltage, so the name is believed, and the capacitor's distance counts: 10 mm between the middles, less half a pad
    each (0.3 and 0.4 mm). Wrong: the rule above silences every sloppy symbol."""
    net = "Net-(U1-VIN)"
    b = Pcb().part("U1", "CHIP", SOIC, (20, 15), [("1", (0, 0), (.6, .6), net, "VIN", "input"), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in"), ("3", (0, 4), (.6, .6), "OUT", "OUT", "output")])
    b.cap("C1", (20 + 10 + 0.8, 15), net, "GND", "1u")
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    assert {k: f["metric_value"] for k, f in caps_asked(run(b, tmp_path)).items()} == {"U1.VIN": pytest.approx(10 - 0.7, abs=0.05)}


@pytest.mark.parametrize("names, kind, found", [(False, "passive", False), (True, "passive", True), (False, "", True)])
def test_a_part_drawn_with_plain_pins(tmp_path, names, kind, found):
    """An optocoupler or a clamp array has a pin on a supply and one on ground, and draws no switching current. Its symbol says so: no
    pin has a name, all are typed passive. The same pads with pin names, or from a file without any pin types, are all the tool
    knows of a chip, and a chip 12 mm from its capacitor is worth a line. Wrong: 100 nF at every optocoupler, or silence about a module."""
    pads = [(n, at, (.6, .6), net, pin if names else "", kind) for n, at, net, pin in (("1", (0, 0), "+3V3", "VCC"), ("2", (0, 2), "GND", "GND"), ("3", (2, 0), "A", "IN"), ("4", (2, 2), "B", "OUT"))]
    b = board(("U1", "PART", SOIC, (20, 15), pads))
    b.parts[-1].at = (20 - 12, 15)
    assert bool(caps_asked(run(b, tmp_path))) is found


@pytest.mark.parametrize("ohm, found", [("0.001", "12 mm"), ("10", "none")])
def test_a_capacitor_behind_a_link(tmp_path, ohm, found):
    """A current shunt of a milliohm is a piece of copper: the capacitor behind it serves the pin, at its distance (12 mm between the
    middles, less half a pad each). Ten ohms make a filter with a capacitor on the pin's side; one on the far side does not hold the
    pin's voltage. Wrong: "no capacitor at all" beside a row of them, or a filter without its capacitor called fine."""
    b = Pcb()
    b.part("U1", "CHIP", SOIC, (20, 15), [("1", (0, 0), (.6, .6), "VCC_S", "VCC", "power_in"), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in"), ("3", (0, 4), (.6, .6), "OUT", "OUT", "output")])
    b.part(*resistor("R1", (20, 10), "VCC_S", "+12V", ohm)).cap("C1", (20 - 12 - 0.8, 15), "GND", "+12V")
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    (f,) = caps_asked(run(b, tmp_path)).values()
    if found == "none":
        assert f["title"] == "U1.VCC has no decoupling cap at all"
    else:
        assert f["metric_value"] == pytest.approx(12 - 0.7, abs=0.05)


def test_the_far_side_of_its_own_inductor(tmp_path):
    """A step-down converter without pin names: pads on its input, its switch node, its ground and, for the feedback, on its output.
    The inductor delivers the output's current smoothly; the pad there only watches the voltage. Its input, 12 mm from the next
    capacitor, is where the pulses are drawn. Wrong: the output capacitor is asked to move to the feedback pin."""
    b = Pcb()
    b.part("U1", "BUCK", "Package_TO_SOT_SMD:TSOT-23-6", (20, 15), [(n, at, (.6, .6), net, "", "") for n, at, net in (("1", (0, 0), "+3V3"), ("2", (0, 2), "+12V"), ("3", (0, 4), "GND"), ("4", (2, 0), "BUCK_SW"))])
    b.part("L1", "4.7uH", "Inductor_SMD:L_1210", (26, 15), [("1", (-1.5, 0), (1, 2), "BUCK_SW"), ("2", (1.5, 0), (1, 2), "+3V3")])
    b.cap("C1", (20 - 12 - 0.8, 15), "GND", "+3V3", "22u").cap("C2", (20 - 12 - 0.8, 17), "GND", "+12V", "10u")
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    res = run(b, tmp_path)
    told = {f["nets"][0] for f in res["findings"] if f["check"] in ("edge_decap", "hot_loop") and f["metric_name"].startswith("pin to")}
    assert told == {"+12V"}


# ---- the capacitor of a switching loop ---------------------------------------------------------------------


def loops(app, b: Pcb, folder) -> list[dict]:
    app.open(b.save(folder))
    return app.ok("GET", "/api/loops")["loops"]


def round_trip(*pts) -> float:
    return Polygon(pts).length


def bridge(cap_to: str, low_source: str, cap=(26, 12)) -> Pcb:
    """The half-bridge of boards.py (Q1 at (20, 10), Q2 at (20, 14)) with its input capacitor C1 led to ``cap_to`` and the low side's
    source on ``low_source``."""
    b = half_bridge(cap)
    next(q for p in b.parts if p.ref == "C1" for q in p.pads if q.num == "2").net = cap_to
    next(q for p in b.parts if p.ref == "Q2" for q in p.pads if q.pin == "S").net = low_source
    return b


def test_a_shunt_in_the_ground_line_is_part_of_the_loop(app, tmp_path):
    """The input capacitor returns to VIN_RTN, and VIN_RTN meets ground through a 10 milliohm shunt: the switched current runs
    capacitor, high side, low side, shunt, capacitor. A capacitor is there, and the loop is as long as the way round those eight
    pads. Wrong: "no input capacitor" beside three of them, and a second one soldered on that bypasses the current measurement."""
    b = bridge("VIN_RTN", "GND")
    b.part(*resistor("R1", (24, 18), "GND", "VIN_RTN", "10m"))
    (loop,) = loops(app, b, tmp_path)
    assert loop["cap"] == "C1" and not loop["missing"]
    way = round_trip((26 - .8, 12), (21, 10), (19, 11), (21, 14), (19, 15), (24 - .8, 18), (24 + .8, 18), (26 + .8, 12))
    assert loop["measured"]["length"] == pytest.approx(way, abs=0.02)


def test_capacitors_straight_across_a_bridge_take_the_edge(app, tmp_path):
    """A shunt under the low side, a ceramic capacitor straight from the bus to the low side's source, and an electrolytic from the bus
    to ground beyond the shunt, just as near. The edge takes the way with the least inductance: the six pads of the ceramic and the two
    transistors. The way through the shunt and the electrolytic is longer and no loop of its own. Wrong: the 43 mm of a loop that
    carries the ripple are reported, and the 24 mm that carry the edge are not."""
    b = bridge("SHUNT_P", "SHUNT_P")
    b.part(*resistor("R1", (24, 20), "SHUNT_P", "GND", "5m"))
    b.part("C3", "220u", "Capacitor_THT:CP_Radial_D10.0mm_P5.00mm", (26, 7), [("1", (0, -2.5), (1.6, 1.6), "VIN", "", "passive", 0.8), ("2", (0, 2.5), (1.6, 1.6), "GND", "", "passive", 0.8)])
    (loop,) = loops(app, b, tmp_path)
    assert loop["cap"] == "C1"
    assert loop["measured"]["length"] == pytest.approx(round_trip((26 - .8, 12), (21, 10), (19, 11), (21, 14), (19, 15), (26 + .8, 12)), abs=0.02)


def test_a_small_capacitor_beyond_the_shunt_is_not_the_loop(app, tmp_path):
    """A shunt in the supply line: 100 nF before it, far away, and the bridge's own 22 uF after it, 13 mm from the transistor. The
    current takes the shorter way, which is through the 22 uF. Wrong: a 72 mm loop through a capacitor that carries next to nothing."""
    b = half_bridge((36, 12))  # C1 from VIN to ground, its VIN pad 13.8 mm right of Q1's drain
    b.part(*resistor("R1", (6, 26), "VBAT", "VIN", "0.5m")).cap("C3", (3, 26), "GND", "VBAT", "100n")
    (loop,) = loops(app, b, tmp_path)
    assert loop["cap"] == "C1"
    assert loop["measured"]["length"] == pytest.approx(round_trip((36 - .8, 12), (21, 10), (19, 11), (21, 14), (19, 15), (36 + .8, 12)), abs=0.02)


def test_the_edge_comes_through_the_shunt_not_through_a_filter(app, tmp_path):
    """The bus reaches the bridge through a 20 milliohm sense resistor from the input's 22 uF; a 1 ohm resistor leads off to 470 nF
    for the controller's supply pin. Fifty times the resistance carries a fiftieth of the current: the loop closes through the
    sense resistor. Wrong: the controller's filter capacitor is called the input capacitor, and the loop looks short."""
    b = half_bridge((30, 4))
    c1 = next(p for p in b.parts if p.ref == "C1")
    c1.value = "22u"
    c1.pads[0].net = "VBUS"
    b.part(*resistor("R2", (23, 6), "VIN", "VCC_F", "1")).cap("C3", (26, 6), "VCC_F", "GND", "470n")
    b.part(*resistor("R1", (27, 8), "VIN", "VBUS", "0.02"))
    (loop,) = loops(app, b, tmp_path)
    assert loop["cap"] == "C1"


def test_a_switch_in_the_return_line(app, tmp_path):
    """A step-down converter with its switch in the return line: the chip pulls the inductor down to its own ground, and a diode with
    its anode on the switch pin lets the inductor's current run on into the supply. The loop is the supply's capacitor, the diode,
    the switch and the chip's ground; the output, taken between the supply and the inductor's far end, has a ground of its own.
    The pin ahead of the chip's hot-swap switch, 9 mm from its 68 nF, carries what that switch passes on, and the capacitors behind
    the switch carry the pulses. Wrong: "no input capacitor" at a pin that needs none; on a powered-device input, where the
    capacitance is prescribed, a capacitor too many."""
    b = Pcb()
    b.part("U1", "PD", SOIC, (20, 15), [("1", (0, 0), (.6, .6), "SW", "SW", "passive"), ("2", (0, 2), (.6, .6), "GNDPWR", "PGND", "power_in"), ("3", (0, -2), (.6, .6), "VP", "VDD48O", "power_out"),
                                        ("4", (-3, -2), (.6, .6), "V_IN", "VDD48I", "power_in"), ("5", (-3, 2), (.6, .6), "GNDPWR", "GND", "power_in")])
    b.part("L1", "47uH", "Inductor_SMD:L_1210", (26, 15), [("1", (-1.5, 0), (1, 2), "SW"), ("2", (1.5, 0), (1, 2), "GND")])
    b.part("D1", "SS14", "Diode_SMD:D_SMA", (20, 10), [("1", (-2, 0), (1, 1), "VP", "K"), ("2", (2, 0), (1, 1), "SW", "A")])
    b.cap("C1", (14, 12), "GNDPWR", "VP", "4.7u").cap("C2", (30, 20), "VP", "GND", "47u").cap("C3", (8, 13), "V_IN", "GNDPWR", "68n")
    for l in b.layers[1:-1]:
        b.pour("GNDPWR", l)
    (loop,) = loops(app, b, tmp_path)
    assert loop["cap"] == "C1" and not loop["missing"]
    assert loop["measured"]["length"] == pytest.approx(round_trip((14 + .8, 12), (18, 10), (22, 10), (20, 15), (20, 17), (14 - .8, 12)), abs=0.02)
    res = analyse(tmp_path / "board.kicad_pcb")[1]
    assert not [f["title"] for f in res["findings"] if f["metric_name"].startswith("pin to")]


# ---- what the symbol does not settle --------------------------------------------------------------------


def notes(res: dict) -> str:
    return " ".join(w["message"] for w in res["warnings"] if w["message"].startswith("Left out of the decoupling check"))


@pytest.mark.parametrize("lines_to", ["connector", "parts"])
def test_plain_pins_and_the_board(tmp_path, lines_to):
    """A filter array and a controller can be drawn alike: supply pins typed as such, every other pin passive. The board tells them
    apart. A filter array stands in the lines of a connector; a controller's pins lead to resistors and capacitors, and it draws
    switching current like any chip, here 12 mm from its capacitor. Wrong: a controller is passed over in silence. And where the
    tool does pass a part over on such evidence, it has to say so: the evidence is good, not proof."""
    names = ("A_IN", "A_EXT", "B_IN", "B_EXT") if lines_to == "connector" else ("COMP", "RT", "SS", "CS")
    pads = [("1", (0, 0), (.6, .6), "+3V3", "VCC", "power_in"), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in")]
    pads += [(str(i + 3), (2, 2 * i), (.6, .6), n, n, "passive") for i, n in enumerate(names)]
    b = board(("U1", "PART", SOIC, (20, 15), pads))
    b.parts[-1].at = (20 - 12, 15)
    if lines_to == "connector":
        b.part("J1", "Conn_01x02", "Connector_PinHeader_2.54mm:PinHeader_1x02", (32, 15), [("1", (0, 0), (1.7, 1.7), "A_EXT", "", "passive", 1.0), ("2", (0, 2.54), (1.7, 1.7), "B_EXT", "", "passive", 1.0)])
    else:
        for i, n in enumerate(names):
            b.part(*resistor(f"R{i + 1}", (30, 8 + 3 * i), n, "GND", "10k"))
    res = run(b, tmp_path)
    assert bool(caps_asked(res)) is (lines_to == "parts")
    assert ("U1" in notes(res)) is (lines_to == "connector")


@pytest.mark.parametrize("divider_on, told", [("+3V3", set()), ("+12V", {"+3V3"}), (None, set())])
def test_which_way_a_converter_runs(tmp_path, divider_on, told):
    """A converter without pin names, both switches inside: an inductor from its switch pin to +3V3, a pad on +3V3, 12 mm from the
    next capacitor there, and one on +12V.
    Run one way it steps 12 V down and the pad on +3V3 only watches the output; run the other way it steps 3.3 V up and that pad
    is its input. The power path is the same circuit both ways. The feedback divider is not: it hangs on the output. So with a
    divider on +3V3 that pad needs no capacitor, with one on +12V it is an input 12 mm from its capacitor, and with none the tool
    cannot know and has to say so. Wrong: a step-up's input capacitor is never looked at, and nobody is told."""
    b = Pcb()
    pads = [("1", (0, 0), "+3V3"), ("2", (0, 2), "+12V"), ("3", (0, 4), "GND"), ("4", (2, 0), "CONV_SW"), ("5", (2, 2), "CONV_FB")]
    b.part("U1", "CONV", "Package_TO_SOT_SMD:TSOT-23-6", (20, 15), [(n, at, (.6, .6), net, "", "") for n, at, net in pads])  # a file without pin names or types
    b.part("L1", "4.7uH", "Inductor_SMD:L_1210", (26, 15), [("1", (-1.5, 0), (1, 2), "CONV_SW"), ("2", (1.5, 0), (1, 2), "+3V3")])
    b.cap("C1", (20 - 12 - 0.8, 15), "GND", "+3V3", "22u").cap("C2", (18.6, 17), "GND", "+12V", "10u")  # the +12V pad has its capacitor beside it
    if divider_on:
        b.part(*resistor("R1", (26, 22), divider_on, "CONV_FB", "100k")).part(*resistor("R2", (30, 22), "CONV_FB", "GND", "22k"))
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    res = run(b, tmp_path)
    assert {f["nets"][0] for f in res["findings"] if f["check"] in ("edge_decap", "hot_loop") and f["metric_name"].startswith("pin to")} == told
    assert ("U1.1" in notes(res)) is (divider_on is None)


# ---- names that say fast data and mean something else ----------------------------------------------------


def roles_of(b: Pcb, folder) -> dict[str, str]:
    return {n: r["role"] for n, r in run(b, folder)["roles"].items()}


def controller(*lines) -> tuple:
    """A module with eight port pins IO0 to IO7, on the nets given (the rest unconnected), a supply and a ground."""
    nets = dict(lines)
    pads = [("1", (0, 0), (.6, .6), "+3V3", "VDD", "power_in"), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in")]
    pads += [(str(i + 3), (2 + i % 4 * 2, 2 * (i // 4)), (.6, .6), nets.get(f"IO{i}", ""), f"IO{i}", "bidirectional") for i in range(8)]
    return "U1", "MODULE", SOIC, (20, 15), pads


def test_a_port_pin_says_where_a_line_starts(tmp_path):
    """IO2 is the name of a place on a controller, not of what runs there. A battery's voltage measured on IO2 is no data line,
    and neither is a push-button on a net called IO0 after its pin. A memory's four pins IO0 to IO3 are another matter: they
    are its data lines, and say so. Wrong: a ferrite is advised against on a battery lead, "to spare the fast pair"."""
    b = board(controller(("IO2", "LIPO+"), ("IO0", "IO0"), ("IO4", "QD0")))
    b.part("J1", "Conn_01x02", "Connector_JST:JST_PH_B2B-PH-K_1x02", (32, 8), [("1", (0, 0), (1.2, 1.7), "LIPO+", "", "passive", 0.75), ("2", (2, 0), (1.2, 1.7), "GND", "", "passive", 0.75)])
    b.part("SW1", "SW_Push", "Button_Switch_SMD:SW_SPST", (32, 20), [("1", (-2, 0), (1, 1), "IO0"), ("2", (2, 0), (1, 1), "GND")])
    b.part("U2", "W25Q32", SOIC, (30, 15), [("1", (0, 0), (.6, .6), "QD0", "IO0", "bidirectional"), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in"), ("3", (0, 4), (.6, .6), "+3V3", "VCC", "power_in")])
    got = roles_of(b, tmp_path)
    assert got["LIPO+"] != "fast_digital" and got["IO0"] != "fast_digital"
    assert got["QD0"] == "fast_digital"


def test_no_data_without_a_chip(tmp_path):
    """A data line has somebody who sends or receives. A net with a transformer winding, a transistor's drain and a clamp diode on
    it, and neither a chip nor a connector, is a power stage, whatever it is called. Wrong: ground copper is advised under a
    switching node at 400 V because its name begins with TX."""
    b = board(chip(), fet("Q1", (30, 15), "GATE", "GND", "TX_PL"))
    b.part("T1", "Transformer", "Transformer_SMD:Transformer", (36, 15), [("1", (0, 0), (1, 1), "TX_PL"), ("2", (0, 3), (1, 1), "TX_PH"), ("3", (4, 0), (1, 1), "SEC_A"), ("4", (4, 3), (1, 1), "SEC_B")])
    assert roles_of(b, tmp_path)["TX_PL"] != "fast_digital"


def test_a_bus_reset_is_slow(tmp_path):
    """The reset line of a bus changes when the device is started, not with every bit. Wrong: a return via is asked for a line
    that moves once a day."""
    b = board(controller(("IO5", "SPI_RST_EPD"), ("IO6", "SPI_MOSI")))
    b.part("J1", "Conn_01x02", "Connector_PinHeader_2.54mm:PinHeader_1x02", (32, 15), [("1", (0, 0), (1.7, 1.7), "SPI_RST_EPD", "", "passive", 1.0), ("2", (0, 2.54), (1.7, 1.7), "SPI_MOSI", "", "passive", 1.0)])
    got = roles_of(b, tmp_path)
    assert got["SPI_RST_EPD"] == "slow_digital" and got["SPI_MOSI"] == "fast_digital"


# ---- two witnesses make a supply ---------------------------------------------------------------------------


def regulator(pin: str, kind: str, net: str) -> Pcb:
    """A regulator whose input pad (20, 15) sits on ``net`` behind a diode from +12V; its output has a capacitor beside it."""
    b = Pcb().part("U1", "REG", SOIC, (20, 15), [("1", (0, 0), (.6, .6), net, pin, kind), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in"), ("3", (0, 4), (.6, .6), "+3V3", "OUT", "power_out")])
    b.part("D1", "1N5819", "Diode_SMD:D_SOD-123", (26, 15), [("1", (-1.6, 0), (.9, 1.2), net, "K"), ("2", (1.6, 0), (.9, 1.2), "+12V", "A")])
    b.cap("C1", (18.6, 19), "GND", "+3V3", "1u").cap("C9", (36, 15), "+12V", "GND", "10u")
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    return b


@pytest.mark.parametrize("pin, kind, found", [("VIN", "power_in", True), ("V_{IN}", "power_in", True), ("IN", "power_in", True), ("INH", "power_in", False), ("ACDRV", "power_in", False), ("VIN", "input", False)])
def test_name_and_type_make_a_supply_pin(tmp_path, pin, kind, found):
    """A regulator's input behind a diode: KiCad names the net after the diode's pad, so the net says nothing (Net-(D1-Pad1)). The pin does, twice:
    it is called VIN (or IN, or V_{IN} in KiCad's subscript) and typed "power input". Two witnesses make a supply, and this one has
    no capacitor at all: its nearest is behind the diode. One witness does not: a name that is also a signal's (INH) or says
    something else (ACDRV) under the type, or the name on a pin typed "input". Wrong: the regulator that oscillates for want of
    its input capacitor is the one pin the check never looks at; or every pin typed in haste asks for a capacitor."""
    got = caps_asked(run(regulator(pin, kind, "Net-(D1-Pad1)"), tmp_path))
    assert bool(got) is found
    if found:
        assert next(iter(got.values()))["title"].endswith("has no decoupling cap at all")


def test_a_far_capacitor_on_a_parts_own_supply_ranks_lower(tmp_path):
    """The same distance, 12 mm, to the capacitor of a board's rail and to that of one part's own supply behind a diode. Both are
    found. The rail feeds many parts and its copper runs across the board; the other is one part's corner. The second must not
    rank above the first. Wrong: a new kind of finding pushes the old ones out of the short list."""
    scores = {}
    for net in ("+5V", "Net-(D1-Pad1)"):
        b = regulator("VIN", "power_in", net).cap("C2", (20 - 12 - 0.8, 15), "GND", net, "1u")
        (f,) = caps_asked(run(b, tmp_path / net.strip("+")[:3])).values()
        assert f["metric_value"] == pytest.approx(12 - 0.7, abs=0.05)
        scores[net] = f["score"]
    assert scores["Net-(D1-Pad1)"] < scores["+5V"]


def test_a_pin_fed_through_kilohms_draws_nothing(tmp_path):
    """A pin called AVCC and typed as a supply, fed through 100 kilohms and nothing else: at 1 mA that resistor drops 100 V, so
    no supply current runs there, and a capacitor would decouple nothing. Wrong: "no capacitor at all" where the fault, if there
    is one, is the resistor."""
    b = board(chip(("4", "Net-(R1-Pad2)", "AVCC", "power_in")), resistor("R1", (26, 12), "+3V3", "Net-(R1-Pad2)", "100k"))
    assert not caps_asked(run(b, tmp_path))


# ---- a supply pin that nothing feeds, and a part that only gives ---------------------------------------------


@pytest.mark.parametrize("to, title", [("+3V3", None), ("LED_A", "Nothing feeds U1.VIO")])
def test_a_supply_pin_behind_kilohms(tmp_path, to, title):
    """A supply pin whose net holds only resistors of a kilohm. Where they lead to a supply, the pin is fed too weakly to draw a
    supply current and a capacitor would decouple nothing: no finding. Where none leads to a supply, nothing feeds the pin at all.
    That is the fault to name, or the chip makes this voltage itself; either way a capacitor is not what is missing. Wrong:
    silence about a chip whose supply pin hangs on its own LEDs; or "add 100 nF" as the cure for it."""
    b = board(chip(("4", "VIO", "VIO", "power_in")), resistor("R1", (26, 12), "VIO", to, "1k"), resistor("R2", (26, 18), "VIO", "RST_PULL", "1k"))
    got = [f for f in run(b, tmp_path)["findings"] if f["check"] == "edge_decap"]
    assert [f["title"] for f in got] == ([title] if title else [])
    if title:
        assert "not connected to any supply" in got[0]["explanation"] and "Place a 100 nF" not in got[0]["fix"]


@pytest.mark.parametrize("supply_type, found", [("power_in", True), ("power_out", False)])
def test_a_part_that_only_gives_supplies(tmp_path, supply_type, found):
    """A chip takes power: its symbol has a power input. A symbol that uses the power types and has only power outputs, with every
    other pin passive, is where supplies come onto the board: a connector, the contact field of a module. Its pin on a rail, 12 mm
    from the next capacitor, draws nothing. Wrong: a capacitor is moved to a test contact. Said, not passed over in silence."""
    pads = [("1", (0, 0), (.6, .6), "+3V3", "VCC_TEST", "passive"), ("2", (0, 2), (.6, .6), "GND", "GND", "passive"), ("3", (2, 0), (.6, .6), "+5V", "VCC_IN_5V", supply_type),
            ("4", (2, 2), (.6, .6), "SIG_A", "GPIO_A", "passive"), ("5", (2, 4), (.6, .6), "SIG_B", "GPIO_B", "passive")]
    b = board(("U1", "FIELD", SOIC, (20, 15), pads), resistor("R1", (30, 8), "SIG_A", "GND", "10k"), resistor("R2", (30, 12), "SIG_B", "GND", "10k"))
    next(p for p in b.parts if p.ref == "C1").at = (20 - 12, 15)  # the capacitor of +3V3
    b.cap("C2", (23.4, 15), "+5V", "GND", "1u")
    res = run(b, tmp_path)
    assert bool(caps_asked(res)) is found
    assert ("U1" in notes(res)) is not found


# ---- is it a supply, where is its capacitor, does it matter ----------------------------------------------------


def far_chip(pins, value="CHIP", lib=SOIC, ref="U1", at=(20, 15)) -> tuple:
    """A chip whose first pin is a supply on +3V3, with ``pins``: (net, name, type), 1.5 mm apart in a column."""
    return ref, value, lib, at, [(str(i), (0, 1.5 * i), (.6, .6), *p) for i, p in enumerate(pins, 1)]


def placed(b: Pcb, at) -> Pcb:
    """The board with C1, the capacitor of +3V3, somewhere else."""
    next(p for p in b.parts if p.ref == "C1").at = at
    return b


def in_main(res: dict) -> list[str]:
    return [f["title"] for f in res["findings"] if f["check"] == "edge_decap" and not f["folded"]]


GND = ("GND", "GND", "power_in")
VDD = ("+3V3", "VDD", "power_in")


@pytest.mark.parametrize("pins", [
    [("SHUNT_12V", "IN_N", "power_in"), ("+12V", "IN_P", "input")],
    [("M39_5V", "IN_HS1", "passive"), ("OUT_A", "GATE", "passive")],
    [("SIG_5V", "VIN+", "passive"), ("SIGN_5V", "VIN-", "passive")],
    [("AC_5V", "VIN", "passive"), ("ACP_5V", "VIP", "passive")],
    [("IMEAS_5V", "VIOUT", "passive"), ("LINE", "IP+", "passive")],
    [("DC_IN_40V", "INOUT2", "passive"), ("DIV_IN_40V", "INOUT1", "passive")],
], ids=lambda p: p[0][1])
def test_a_name_that_only_begins_like_a_supply(tmp_path, pins):
    """A chip runs on one supply (VDD here, served). A shunt's sense input, a logic input, either half of a differential pair and an
    analog output have a voltage in the net's name or a V in the pin's, and carry a signal: 100 nF from there to ground shorts it
    at every frequency that matters. Wrong: any capacitor asked for at such a pin."""
    b = board(far_chip([VDD, GND, *pins]), resistor("R9", (32, 20), pins[0][0], "SOURCE", "18"))
    placed(b, (20.8 - 3, 16.5))
    assert not caps_asked(run(b, tmp_path))


@pytest.mark.parametrize("far_side, found", [("supply", False), ("switch", True)])
def test_no_capacitor_where_an_inductor_begins(tmp_path, far_side, found):
    """An inductor holds its current. Between it and a pin is either the pin's own switch, or a choke that keeps a radio signal out of the
    supply; a capacitor there is charged and shorted every cycle, or kills the signal. The supply is the inductor's end with the capacitor.
    The input of a step-up converter looks alike: there the far end switches, this end is the supply, and its missing capacitor counts.
    Wrong: 100 nF on a switching node; or silence about a converter without any input capacitor."""
    if far_side == "supply":
        b = board(far_chip([VDD, GND, ("CORE_LX", "VIN_LDO_OUT", "power_in")]), ("L1", "2.2uH", "Inductor_SMD:L_1210", (26, 20), [("1", (-1, 0), (1, 1), "CORE_LX"), ("2", (1, 0), (1, 1), "VCORE")]))
        b.cap("C2", (30, 20), "VCORE", "GND", "1u")
        placed(b, (20.8 - 3, 16.5))
    else:
        b = board(far_chip([("VBATT", "VIN", "power_in"), GND, ("SWN", "SW", "passive"), ("FB", "FB", "input")]),
                  ("L1", "2.2uH", "Inductor_SMD:L_1210", (26, 20), [("1", (-1, 0), (1, 1), "VBATT"), ("2", (1, 0), (1, 1), "SWN")]),
                  ("D1", "SS14", "Diode_SMD:D_SMA", (32, 20), [("1", (-1, 0), (1, 1), "+3V3", "K"), ("2", (1, 0), (1, 1), "SWN", "A")]))
    res = run(b, tmp_path)
    assert any(set(f["nets"]) & {"CORE_LX", "VBATT"} and f["check"] in ("edge_decap", "hot_loop") for f in res["findings"]) is found


def test_a_capacitor_that_is_there_in_another_form(tmp_path):
    """Three ways a chip has its capacitor without two pads on its supply and ground: through one ohm to ground (damped against ringing), behind
    a ferrite bead, and as a feedthrough capacitor that the supply runs through. All stand 3 mm from the pin, inside the limit. Wrong: "no capacitor at all"."""
    pads = lambda n: far_chip([(n, "VDD", "power_in"), GND, ("OUT", "OUT", "output")])  # noqa: E731
    damped = Pcb().part(*pads("+5V")).cap("C1", (17, 16.5), "DAMP", "+5V", "10u").part(*resistor("R1", (13, 16.5), "GND", "DAMP", "1"))
    bead = Pcb().part(*pads("VDD_F")).part("FB1", "600R@100MHz", "Inductor_SMD:L_0603", (17, 13), [("1", (-.8, 0), (.8, .9), "+5V"), ("2", (.8, 0), (.8, .9), "VDD_F")]).cap("C1", (17, 16.5), "GND", "+5V")
    through = Pcb().part(*pads("VDD_F")).part("C1", "100p", "Capacitor_SMD:C_Feedthrough", (17, 16.5), [("1", (-1, 0), (.6, .6), "+5V"), ("2", (0, 0), (.6, .6), "GND"), ("3", (1, 0), (.6, .6), "VDD_F")])
    for i, b in enumerate((damped, bead, through)):
        for l in b.layers[1:-1]:
            b.pour("GND", l)
        assert not caps_asked(run(b, tmp_path / str(i))), i


@pytest.mark.parametrize("why, value, pins", [
    ("backup", "MCU", [("COIN", "VBAT", "power_in"), GND, VDD, ("A", "PA1", "bidirectional")]),
    ("amplifier", "OPAMP", [("+3V3", "V+", "power_in"), GND, ("A", "+", "input"), ("B", "-", "input"), ("B", "", "output")]),
    ("sensor", "TEMP", [VDD, GND, ("TEMP1", "OUT", "output")]),
    ("gate", "BUFFER", [("+3V3", "VCC", "power_in"), GND, ("HPD_IN", "A", "input"), ("HPD_OUT", "Y", "output"), ("GND", "OE", "input")]),
    ("power switch", "LOADSW", [("+3V3", "IN", "power_in"), GND, ("PORT", "OUT", "power_out"), ("LIM", "ILIM", "passive"), ("ON", "EN", "input")]),
    ("module", "RADIO_MODULE", [VDD, GND, ("A", "TXD", "output"), ("B", "RXD", "input"), ("C", "CTS", "input"), ("D", "RTS", "output")]),
    ("", "MCU", [VDD, GND, ("SCK", "SCK", "output"), ("B", "RXD", "input"), ("C", "CTS", "input"), ("D", "RTS", "output"), ("E", "PB7", "bidirectional")]),
], ids=lambda x: x if isinstance(x, str) else "")
def test_a_true_distance_that_is_worth_no_change(tmp_path, why, value, pins):
    """The voltage a missing capacitor costs is the copper's inductance times how fast the pin's current changes. A backup supply draws
    microamps, an amplifier or a sensor a steady current, a power switch passes on what its load takes, a module has its capacitors
    inside: the finding stays, as a note that says why. A controller in the same place, 8 mm from its capacitor, stays in the main list.
    Wrong: the main list filled with parts that nobody would change; or the note without its reason."""
    b = board(far_chip(pins, value), *[resistor(f"R{i}", (34, 8 + 3 * i), n, f"FAR{i}", "33") for i, n in enumerate(sorted({p[0] for p in pins} - {"+3V3", "GND", "COIN"}), 1)])
    b.part("J1", "Conn_01x02", "Connector_PinHeader_2.54mm:PinHeader_1x02", (34, 4), [("1", (0, 0), (1.5, 1.5), "COIN" if why == "backup" else "X1"), ("2", (2.54, 0), (1.5, 1.5), "GND")])
    placed(b, (20.8 - 3, 19.5) if why == "backup" else (20 - 8.8 - .7, 16.5))
    res = run(b, tmp_path)
    (f,) = [f for f in res["findings"] if f["check"] == "edge_decap"]
    assert f["folded"] is bool(why)
    if why:
        assert f["list_reason"].lower() in f["explanation"].lower() and f["list_reason"] != "a supply pin without a capacitor close by"


def test_a_pin_that_does_not_matter_hides_none_that_does(tmp_path):
    """A chip gets one line. Its backup supply has no capacitor at all, its main supply one 8 mm away: the main one is the fault, though the
    other is "worse". Wrong: only the backup pin is named, and as a note at that."""
    b = board(far_chip([("COIN", "VBAT", "power_in"), GND, VDD, ("SCK", "SCK", "output")], "MCU"))
    b.part("J1", "Conn_01x02", "Connector_PinHeader_2.54mm:PinHeader_1x02", (34, 4), [("1", (0, 0), (1.5, 1.5), "COIN"), ("2", (2.54, 0), (1.5, 1.5), "GND")])
    assert [t for t in in_main(run(placed(b, (20 - 8.8 - .7, 19.5)), tmp_path)) if "U1.VDD" in t]


def test_a_part_beside_the_board_is_not_measured(tmp_path):
    """Parts wait beside the outline until they are placed. A distance to one of them is where somebody dropped it. Wrong: advice to move
    a capacitor that has no place yet. Said, not passed over in silence."""
    b = placed(board(far_chip([VDD, GND, ("SCK", "SCK", "output")])), (-10, 15))
    res = run(b, tmp_path)
    assert not caps_asked(res) and "not placed yet" in notes(res)


def test_no_placeholder_is_shown_as_a_distance(tmp_path, capsys):
    """Where no capacitor exists there is no distance. Wrong: the report says "99.0 mm" on a board 50 mm wide."""
    from emc_advisor.__main__ import main

    b = board(far_chip([("+5V", "VDD", "power_in"), GND, ("SCK", "SCK", "output")]))
    b.part("J1", "Conn_01x02", "Connector_PinHeader_2.54mm:PinHeader_1x02", (34, 4), [("1", (0, 0), (1.5, 1.5), "+5V"), ("2", (2.54, 0), (1.5, 1.5), "GND")])
    assert "U1.VDD has no decoupling cap at all" in in_main(run(b, tmp_path))
    main(["report", str(next(tmp_path.glob("*.kicad_pcb"))), "--all"])
    out = capsys.readouterr().out
    assert "has no decoupling cap at all" in out and "99.0 mm" not in out


@pytest.mark.parametrize("out, main", [("SCK", False), ("SW", True)])
def test_a_little_past_the_limit(tmp_path, out, main):
    """A chip of 30 pins with two of one supply, one 4 mm from the capacitor, the other 6 mm. In a logic chip the pins are joined inside
    and the near one takes the pulses: a note. In a chip that switches a load each supply pin carries its own output's current: main
    list. Wrong: a board change asked for one millimetre; or a power stage waved through."""
    pads = [("1", (0, 0), (.6, .6), "+3V3", "VDD", "power_in"), ("2", (2, 0), (.6, .6), "+3V3", "VDD", "power_in"), ("3", (0, 3), (.6, .6), "GND", "GND", "power_in"), ("4", (3, 3), (.6, .6), out, out, "output")]
    pads += [(str(i), (i % 5, 4 + i // 5), (.6, .6), f"IO{i}", f"PB{i}", "bidirectional") for i in range(5, 31)]
    if main:
        pads.append(("31", (7, 3), (.6, .6), "+12V", "PVIN", "power_in"))  # the switch draws from here, through C3
    b = board(("U1", "DRIVER", "Package_QFP:LQFP-30", (20, 15), pads))
    b.part("L1", "10uH", "Inductor_SMD:L_1210", (32, 18), [("1", (-1, 0), (1, 1), out), ("2", (1, 0), (1, 1), "+1V8")]) if main else b.part(*resistor("R1", (32, 18), out, "SCK_FAR", "33"))
    b.cap("C2", (38, 18), "+1V8", "GND", "10u").cap("C3", (28.6, 15), "+12V", "GND", "10u")
    placed(b, (20 - 4 - 0.3 - 0.4 - 0.8, 15))
    (f,) = [f for f in run(b, tmp_path)["findings"] if f["check"] == "edge_decap" and "U1.VDD" in f["title"]]
    assert f["metric_value"] == pytest.approx(6.0, abs=0.05) and f["folded"] is not main


@pytest.mark.parametrize("name, main", [("VIN", False), ("VCC", True)])
def test_an_input_that_a_switch_inside_hands_on(tmp_path, name, main):
    """A power bank's chip: the coil leads to the battery and the pulses run at VOUT, where a capacitor stands. The charging input goes
    through a switch inside, so its far capacitor is a note. VCC is what a chip runs on: that stays in the main list. Wrong: a charging
    input called a fault, or a real supply waved through with it."""
    pins = [("VBUS", name, "power_in"), ("KEY", "KEY", "input"), GND, ("VBAT", "BAT", "input"), ("LX", "SW", "output"), ("+5V", "VOUT", "output")]
    b = board(("U1", "CHARGER", SOIC, (12, 12), [(str(i + 1), (i % 3 * 1.27, 0 if i < 3 else 5), (.6, .6), *p) for i, p in enumerate(pins)]))
    b.part("L1", "10uH", "Inductor_SMD:L_1210", (24, 22), [("1", (-1.5, 0), (1, 2), "LX"), ("2", (1.5, 0), (1, 2), "VBAT")])
    b.cap("C2", (34, 22), "VBAT", "GND", "22u").cap("C3", (30, 4), "VBUS", "GND", "10u").cap("C4", (18, 17), "+5V", "GND", "22u")
    got = {f["subject"]: f for f in run(b, tmp_path)["findings"] if f["check"] == "edge_decap"}
    assert got[f"U1.{name}"]["folded"] is not main


def test_a_finished_module_is_no_linear_regulator(tmp_path):
    """The same four pins on a regulator and on a converter module. The regulator can oscillate without a capacitor; the module has its
    capacitors and its coil on it. Wrong: the module called a linear regulator, or the regulator's missing capacitor waved through."""
    pins = [("+12V", "VIN", "power_in"), GND, ("+5V", "VOUT", "power_out"), ("GND", "GND", "power_out")]
    for value, main in (("LDO", True), ("MP1584 Module", False)):
        (tmp_path / value).mkdir()
        b = board(far_chip(pins, value), ("J1", "12V in", "Connector_PinHeader_2.54mm:PinHeader_1x02", (30, 8), [("1", (0, 0), (1, 1), "+12V"), ("2", (0, 2.5), (1, 1), "GND")]), resistor("R2", (30, 20), "+5V", "GND", "1k"))
        (f,) = [f for f in run(b, tmp_path / value)["findings"] if f["check"] == "edge_decap" and f["subject"] == "U1.VIN"]
        assert f["folded"] is not main and ("linear" in f["explanation"]) == main


ROW = [("VCC", "+3V3", "power_in"), ("GND", "GND", "power_in"), ("SCL", "SCL", "input"), ("SDA", "SDA", "bidirectional"), ("RES", "RES", "input"), ("CS", "CS", "input"), ("DC", "DC", "input"), ("BLK", "BLK", "input")]


@pytest.mark.parametrize("lib, supply, places, main", [
    ("local:ST7789_2.25inch", "VCC", [(2.54 * i, 0) for i in range(8)], False),  # a display on one row of pins
    ("local:NODE", "VCC", [(2.54 * (i % 4), 25.4 * (i // 4)) for i in range(8)], False),  # a processor board on two rows an inch apart
    ("local:STEPPER", "VMOT", [(2.54 * (i % 4), 12.7 * (i // 4)) for i in range(8)], True),  # its motor supply wants a large capacitor outside
    ("Package_DIP:DIP-8_W7.62mm", "VCC", [(2.54 * (i % 4), 7.62 * (i // 4)) for i in range(8)], True),  # a chip
    ("local:CHIP", "VCC", [(2.54 * (i % 4), 7.62 * (i // 4)) for i in range(8)], True),  # the same chip in a library of its owner's
])
@pytest.mark.parametrize("turn", [0, 90])
def test_a_ready_made_board_on_pin_rows_brings_its_capacitors(tmp_path, lib, supply, places, main, turn):
    """The same eight signals on a plugged-in board and on a chip in a DIP package, far from any capacitor."""
    pads = [(str(i + 1), at, (1.6, 1.6), net, supply if pin == "VCC" else pin, kind, 0.8) for i, (at, (pin, net, kind)) in enumerate(zip(places, ROW))]
    b = Pcb(w=70, h=60).part("U1", "X", lib, (25, 28), pads, turn)
    b.part("U2", "MCU", SOIC, (60, 50), [("1", (0, 0), (.6, .6), "+3V3", "VDD", "power_in"), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in"), ("3", (2, 0), (.6, .6), "SCL", "SCL", "output"), ("4", (2, 2), (.6, .6), "SDA", "SDA", "bidirectional")])
    b.cap("C1", (60, 48.5), "GND", "+3V3")
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    got = [f for f in run(b, tmp_path)["findings"] if f["check"] == "edge_decap" and f["subject"] == f"U1.{supply}"]
    assert bool([f for f in got if not f["folded"]]) == main


@pytest.mark.parametrize("pitch, far, fast, main", [(1.27, 6, False, False), (0.5, 6, False, True), (1.27, 9, False, True), (1.27, 6, True, True)])
def test_a_little_past_the_limit_matters_at_a_fast_part(tmp_path, pitch, far, fast, main):
    """A capacitor 6 mm from the supply pin instead of 5: worth a change at a chip with fine pins or a clock line, not at a slow one with coarse pins."""
    size = (min(.6, pitch / 2), 1)
    pads = [(str(i + 1), (i * pitch, 0), size, *p) for i, p in enumerate([("+5V", "VDD", "power_in"), ("GND", "GND", "power_in"), ("CLK" if fast else "LEVEL", "SCLK" if fast else "REF", "input"), ("OUT1", "OUT", "output"), ("KEY1", "KEY1", "input"), ("KEY2", "KEY2", "input")])]
    b = Pcb(w=50).part("U1", "DAC", "local:DAC", (20, 15), pads)
    b.part("U2", "MCU", "local:MCU", (40, 20), [("1", (0, 0), (.6, .6), "CLK", "SPI_SCK", "output"), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in"), ("3", (0, 4), (.6, .6), "LEVEL", "DAC", "output"), ("4", (2, 0), (.6, .6), "KEY1", "K1", "output"), ("5", (2, 2), (.6, .6), "KEY2", "K2", "output"), ("6", (2, 4), (.6, .6), "OUT1", "BACK", "input")])
    b.cap("C1", (20 - size[0] / 2 - far - .4 - .8, 15), "GND", "+5V")  # its nearer pad ends ``far`` from the pin
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    (f,) = [f for f in run(b, tmp_path)["findings"] if f["check"] == "edge_decap" and f["subject"] == "U1.VDD"]
    assert f["metric_value"] == pytest.approx(far, abs=0.1) and f["folded"] is not main


@pytest.mark.parametrize("more, pin", [([("VSNS", "SENSE_NET")], "VSNS"), ([("VMP", "PACK_MINUS"), ("DOP", "GATE1"), ("COP", "GATE2")], "VMP")])
def test_a_pin_that_measures_a_voltage_wants_no_capacitor(tmp_path, more, pin):
    """A regulator's sense input and the pin by which a battery protector watches the pack: the chip itself runs on VDD, which has its capacitor."""
    b = board(chip(*[(str(i + 4), net, name, "passive") for i, (name, net) in enumerate(more)]), resistor("R1", (30, 20), more[0][1], "+3V3", "5k1"))
    assert not [f for f in run(b, tmp_path)["findings"] if f["check"] == "edge_decap" and f["subject"] == f"U1.{pin}"]


@pytest.mark.parametrize("value, far, counts", [("R", "RESET", False), ("ALS-PT19", "LIGHT", False), ("0R", "RESET", True), ("WSL-SHUNT", "+3V3_B", True)])
def test_a_resistor_without_a_readable_value_is_no_link_to_a_signal(tmp_path, value, far, counts):
    """A capacitor behind a resistor serves the chip only if the resistor is next to nothing. A pull-up whose value nobody typed in, or a light sensor
    called R1, says nothing of the kind, while a shunt between two supplies does."""
    b = Pcb().part(*chip(at=(20, 15)))
    b.part("R1", value, R0603, (24, 10), [("1", (0, 0), (.8, .8), "+3V3"), ("2", (1.6, 0), (.8, .8), far)]).cap("C1", (28, 10), far, "GND", "1u")
    b.part("U2", "MCU", SOIC, (34, 20), [("1", (0, 0), (.6, .6), far, "VDD" if counts else "SENSE", "power_in" if counts else "input"), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in")])
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    said = [f for f in run(b, tmp_path)["findings"] if f["check"] == "edge_decap" and f["subject"] == "U1.VDD"]
    assert any("C1" in f["refs"] for f in said) == counts
