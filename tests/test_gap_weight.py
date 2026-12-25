"""Which true gaps are worth a board change, and what the tool hides behind a question. Every expected value follows from
the description of the board, never from the tool."""

import pytest
from boards import Pcb
from test_gaps_on_purpose import Board, corners, gaps

from emc_advisor.__main__ import main
from emc_advisor.analysis import analyse

SUPPLIES = {"GND": "ground", "AGND": "ground", "+3V3": "power"}  # the line's own role is left to the tool: a guess from its name
SLOT = (19, 5, 24, 25)  # 5 mm of the plane next to the line are missing


def run(b: Pcb, folder, **roles) -> dict:
    res = analyse(b.save(folder, roles={**SUPPLIES, **roles}))[1]
    assert not res["errors"], res["errors"]
    return res


FAST = "QSPI_SD0"  # a data line of a quad SPI bus: such buses run at tens of MHz


def data_line(net="MOSI", length=20.0, chips=2, layers=4, w=40.0) -> Board:
    """``net`` runs on top from U1 at (10, 15) over ``length`` mm, to U2 if ``chips`` is 2. Ground on In1 with ``SLOT`` cut
    out of it, ground on In2. Each chip has its supply, a capacitor and ground vias, so that nothing else is wrong."""
    b = Board(layers=layers, w=w)
    for ref, x in (("U1", 10), ("U2", 10 + length))[:chips]:
        b.part(ref, "MCU", "Package_SO:SOIC-8", (x, 15), [("1", (0, 0), (0.6, 0.6), net, net, "bidirectional"), ("2", (0, 5), (0.6, 0.6), "GND", "GND", "power_in"),
                                                           ("3", (0, 7), (0.6, 0.6), "+3V3", "VDD", "power_in")])
        b.track("GND", "F.Cu", (x, 20), (x, 21)).via("GND", (x, 21)).cap(f"C{ref}", (x + 2, 22), "+3V3", "GND").track("+3V3", "F.Cu", (x, 22), (x + 1.2, 22))
        b.track("GND", "F.Cu", (x + 2.8, 22), (x + 4, 22)).via("GND", (x + 4, 22))
    b.track(net, "F.Cu", (10, 15), (10 + length, 15))
    b.pour("GND", "In1.Cu", holes=[corners(SLOT)])
    for l in b.layers[2:-1]:
        b.pour("GND", l)
    return b


def one(res: dict, net: str) -> dict:
    (f,) = gaps(res, net)
    return f


# ---- what hangs on the line ------------------------------------------------------------------------------


def test_a_data_line_between_two_chips_over_a_slot_is_in_the_main_list(tmp_path):
    """The case to compare the others with: two chips exchange data over a line that crosses 5 mm without a plane.
    Wrong: the tests below would pass on a tool that calls every gap a note."""
    f = one(run(data_line(FAST), tmp_path), FAST)
    assert f["metric_value"] == pytest.approx(SLOT[2] - SLOT[0], abs=0.1) and f["list"] == "main"


def test_a_line_with_a_push_button_and_a_big_capacitor_is_not_fast(tmp_path):
    """2.2 nF to ground against the 10 kΩ of its pull-up is a corner at 7 kHz, and a push button moves by hand: no edge on
    this line can radiate from a gap, whatever the chip's pin is called. The gap is still there and is still said.
    Wrong: the main list fills with buttons and filters, and the user stops reading it."""
    b = data_line(chips=1)
    b.part("SW1", "PTT", "Button_Switch_SMD:SW_SPST_PTS645", (30, 15), [("1", (0, 0), (1, 1), "MOSI"), ("2", (0, 3), (1, 1), "GND")])
    b.cap("C9", (30.8, 12), "MOSI", "GND", value="2.2n").track("MOSI", "F.Cu", (30, 15), (30, 12))
    b.track("GND", "F.Cu", (31.6, 12), (33, 12)).via("GND", (33, 12)).track("GND", "F.Cu", (30, 18), (30, 19)).via("GND", (30, 19))
    f = one(run(b, tmp_path), "MOSI")
    assert f["metric_value"] == pytest.approx(SLOT[2] - SLOT[0], abs=0.1)  # true, and measured as before
    assert f["list"] == "notes" and "SW1" in f["list_reason"] and "C9" in f["list_reason"]
    assert f["severity"] < one(run(data_line(), tmp_path / "fast"), "MOSI")["severity"]


def lone_transistor(b: Board) -> None:
    """The line ends on the base of a small transistor that switches a load."""
    b.part("Q1", "BC847", "Package_TO_SOT_SMD:SOT-23", (30, 15), [("1", (0, 0), (0.6, 0.6), "MOSI", "B"), ("2", (0, 2), (0.6, 0.6), "GND", "E"), ("3", (2, 1), (0.6, 0.6), "LOAD", "C")])
    b.track("GND", "F.Cu", (30, 17), (30, 18)).via("GND", (30, 18))


def test_a_chip_with_nothing_to_talk_to_carries_no_data(tmp_path):
    """One chip, and at the other end a transistor that switches something on: there is no second chip or connector that
    could receive data, so the line is an enable. Wrong: every port pin that switches a load across a gap is in the main list."""
    b = data_line(chips=1)
    lone_transistor(b)
    f = one(run(b, tmp_path), "MOSI")
    assert f["list"] == "notes" and "U1" in f["list_reason"]


def test_what_the_user_said_is_not_second_guessed(tmp_path):
    """The parts on a line are evidence only while the tool guesses. A user who says that the line is fast knows something
    the parts do not show. Wrong: the tool overrules the one person who knows the circuit."""
    b = data_line(chips=1)
    lone_transistor(b)
    assert one(run(b, tmp_path, MOSI="fast_digital"), "MOSI")["list"] == "main"


# ---- how much of the line, and what lies below -----------------------------------------------------------


def test_a_long_data_line_that_touches_one_gap_is_a_note_and_a_clock_is_not(tmp_path):
    """5 mm of a 100 mm data line lie over the slot: one twentieth. A clock is a different matter: it repeats on every
    edge, so a single opening under it is enough. Wrong: either every long bus line is in the main list for one crossing,
    or a clock over a slot is passed."""
    long = dict(length=100.0, w=120.0)
    f = one(run(data_line(**long), tmp_path, MOSI="fast_digital"), "MOSI")
    assert f["list"] == "notes" and "5%" in f["list_reason"]
    assert one(run(data_line(net="CK", **long), tmp_path / "clock", CK="clock"), "CK")["list"] == "main"


def with_heights(b: Board, heights) -> Board:
    """The same board with a stackup: ``heights`` of dielectric between its copper layers, top to bottom."""
    text = b.text

    def with_stackup() -> str:
        rows = []
        for i, l in enumerate(b.layers):
            rows.append(f'\t\t\t(layer "{l}"\n\t\t\t\t(type "copper")\n\t\t\t\t(thickness 0.035)\n\t\t\t)\n')
            if i < len(heights):
                rows.append(f'\t\t\t(layer "dielectric {i + 1}"\n\t\t\t\t(type "core")\n\t\t\t\t(thickness {heights[i]})\n\t\t\t\t(material "FR4")\n\t\t\t\t(epsilon_r 4.5)\n\t\t\t\t(loss_tangent 0.02)\n\t\t\t)\n')
        return text().replace("\t(setup\n", "\t(setup\n\t\t(stackup\n" + "".join(rows) + "\t\t)\n", 1)

    b.text = with_stackup
    return b


@pytest.mark.parametrize("heights, where", [((0.1, 0.2, 0.1), "notes"), ((0.1, 1.2, 0.1), "main"), (None, "main")])
def test_ground_close_below_keeps_the_loop_low(tmp_path, heights, where):
    """With the next plane open, the return current flows in the ground one layer farther down. At 0.3 mm from the trace
    the loop is three times as high as over the near plane and still flat; at 1.3 mm, the far side of a common four-layer
    board, it is thirteen times as high. Without heights nobody knows. Wrong: a gap over ground a hair farther down
    crowds the main list, or one over ground at the far side of the board is waved through."""
    b = data_line(FAST)
    f = one(run(with_heights(b, heights) if heights else b, tmp_path), FAST)
    assert f["metric_value"] == pytest.approx(SLOT[2] - SLOT[0], abs=0.1) and f["list"] == where
    if where == "notes":
        assert "In2.Cu" in f["list_reason"]


# ---- advice that must not come out, shown or held --------------------------------------------------------


def said(f: dict) -> str:
    """The fix a finding shows, and the one it holds back."""
    return (f["fix"] + " " + ((f["extra"].get("held_fix") or {}).get("fix") or "")).lower()


def test_no_capacitor_between_two_grounds_that_meet_at_one_tie(tmp_path):
    """Two grounds joined by a single resistor are two nets on purpose: their currents are to meet at that point only. A
    capacitor where a line crosses from one to the other is a second joint. Wrong: the tool undoes a star ground."""
    b = data_line()
    b.pours = [p for p in b.pours if p.layer != "In1.Cu"]
    b.pour("GND", "In1.Cu", outline=[(0.5, 0.5), (19.5, 0.5), (19.5, 29.5), (0.5, 29.5)]).pour("AGND", "In1.Cu", outline=[(20.5, 0.5), (39.5, 0.5), (39.5, 29.5), (20.5, 29.5)])
    b.part("R9", "0R", "Resistor_SMD:R_0603_1608Metric", (20, 8), [("1", (-0.8, 0), (0.8, 0.9), "GND"), ("2", (0.8, 0), (0.8, 0.9), "AGND")])
    b.track("GND", "F.Cu", (19.2, 8), (18, 8)).via("GND", (18, 8)).track("AGND", "F.Cu", (20.8, 8), (22, 8)).via("AGND", (22, 8))
    f = one(run(b, tmp_path, MOSI="fast_digital"), "MOSI")
    assert "changes reference" in f["title"]
    assert "capacitor" not in said(f).split("never cut")[0] and "keep it over one plane" in said(f)


def test_a_line_into_an_area_cleared_on_every_layer_around_its_pad(tmp_path):
    """Rule areas keep every layer free under a jack, and the line ends on a pad of the jack inside that area. It cannot
    be routed anywhere else, and the board says layer by layer that no copper is wanted. A line that only passes through
    has no such excuse. Wrong: the user is told to reroute a line that has one possible route, or to fill a wanted void."""
    area = (30, 5, 39.5, 25)
    b = Board()
    for ref, y, net in (("U1", 15, "MOSI"), ("U3", 10, "SCK")):
        b.part(ref, "PHY", "Package_SO:SOIC-8", (10, y), [("1", (0, 0), (0.6, 0.6), net, net, "bidirectional"), ("2", (-2, 0), (0.6, 0.6), "GND", "GND", "power_in")])
        b.track("GND", "F.Cu", (8, y), (7, y)).via("GND", (7, y))
    b.part("J1", "RJ45", "Connector_RJ:RJ45_Amphenol", (36, 15), [("1", (0, 0), (1, 1), "MOSI", "TD+"), ("2", (0, 6), (1, 1), "GND", "SHIELD")])
    b.part("U2", "MCU", "Package_SO:SOIC-8", (36, 27), [("1", (0, 0), (0.6, 0.6), "SCK", "SCK", "input"), ("2", (-2, 0), (0.6, 0.6), "GND", "GND", "power_in")])
    b.track("GND", "F.Cu", (34, 27), (33, 27)).via("GND", (33, 27)).track("GND", "F.Cu", (36, 21), (36, 22), (28, 22)).via("GND", (28, 22))
    b.track("MOSI", "F.Cu", (10, 15), (36, 15)).track("SCK", "F.Cu", (10, 10), (36, 10), (36, 27))
    for l in b.layers[1:-1]:
        b.pour("GND", l, holes=[corners(area)])
    b.area(b.layers, area)
    res = run(b, tmp_path, MOSI="fast_digital", SCK="clock")
    assert not gaps(res, "MOSI")
    (note,) = [w for w in res["warnings"] if w["code"] == "cleared_area"]
    assert f"{36 - area[0]:.1f} mm of MOSI" in note["message"]
    f = one(res, "SCK")  # it crosses the same area and ends elsewhere
    assert f["metric_value"] == pytest.approx((36 - area[0]) + (area[3] - 10), abs=0.5)


def test_no_copper_is_advised_under_a_transformers_net(tmp_path):
    """A net on a transformer winding may carry the mains or a flyback's primary. A plane is kept away from it for the
    voltage, and the board does not say which voltage. Wrong: the tool has ground poured under a 300 V node."""
    b = data_line(chips=1)
    b.part("T1", "Flyback", "Transformer_THT:Transformer_EE16", (30, 15), [("1", (0, 0), (1.2, 1.2), "MOSI", "AA"), ("2", (0, 4), (1.2, 1.2), "+3V3", "AB"),
                                                                           ("3", (4, 0), (1.2, 1.2), "", "SA"), ("4", (4, 4), (1.2, 1.2), "", "SB")])
    f = one(run(b, tmp_path), "MOSI")
    assert "fill the void" not in said(f) and "clearance" in said(f) and "t1" in said(f)


def test_a_held_fix_can_be_read_by_a_reviewer_and_by_nobody_else(tmp_path, capsys):
    """While a line's role is a guess, the user sees a question and not the fix. Whoever reviews the tool has to be able
    to read what comes after the question, under a label that cannot be taken for today's advice; a plain report shows
    none of it. Wrong: advice is graded that no user gets, or advice that every user gets after one click is graded by
    nobody."""
    path = data_line().save(tmp_path, roles=SUPPLIES)
    f = one(analyse(path)[1], "MOSI")
    assert f["fix"].startswith("Confirm first") and "fill the void" in f["extra"]["held_fix"]["fix"].lower()
    main(["report", str(path), "--all"])
    assert "Fill the void" not in capsys.readouterr().out
    main(["report", str(path), "--all", "--held"])
    out = capsys.readouterr().out
    (line,) = [ln for ln in out.splitlines() if "Fill the void" in ln]
    assert "FIX ONCE CONFIRMED" in line and "hidden from the user" in line and "fill copper" in line


# ---- a pin's name is one witness -------------------------------------------------------------------------


def bus(net: str, pins=("SCL", "SDA"), pulled=True) -> Board:
    """``net`` runs from U1 to LCD1 over the slot, on the pin called ``pins[0]`` at both ends; the parts' ``pins[1]`` share a
    second line beside it. With ``pulled``, each line has 4.7 kΩ to the supply."""
    b = Board()
    for ref, x in (("U1", 10), ("LCD1", 30)):
        b.part(ref, "MCU" if ref == "U1" else "Display", "Package_SO:SOIC-8", (x, 15), [("1", (0, 0), (0.6, 0.6), net, pins[0], "bidirectional"), ("4", (0, -3), (0.6, 0.6), "OTHER", pins[1], "bidirectional"),
                                                                                         ("2", (0, 5), (0.6, 0.6), "GND", "GND", "power_in"), ("3", (0, 7), (0.6, 0.6), "+3V3", "VDD", "power_in")])
        b.track("GND", "F.Cu", (x, 20), (x, 21)).via("GND", (x, 21)).cap(f"C{ref}", (x + 2, 22), "+3V3", "GND").track("+3V3", "F.Cu", (x, 22), (x + 1.2, 22))
        b.track("GND", "F.Cu", (x + 2.8, 22), (x + 4, 22)).via("GND", (x + 4, 22))
    b.track(net, "F.Cu", (10, 15), (30, 15)).track("OTHER", "F.Cu", (10, 12), (30, 12))
    for i, (n, y) in enumerate(((net, 15), ("OTHER", 12))) if pulled else ():
        b.part(f"R{i + 1}", "4k7", "Resistor_SMD:R_0603_1608Metric", (33, y), [("1", (-0.8, 0), (0.8, 0.9), n), ("2", (0.8, 0), (0.8, 0.9), "+3V3")])
        b.track(n, "F.Cu", (30, y), (32.2, y)).track("+3V3", "F.Cu", (33.8, y), (35, y)).via("+3V3", (35, y))
    b.pour("GND", "In1.Cu", holes=[corners(SLOT)]).pour("+3V3", "In2.Cu")
    return b


def test_an_spi_clock_that_reaches_a_pin_called_scl_is_no_i2c_line(tmp_path):
    """Many SPI displays label their clock and data pins SCL and SDA. The net is called SPI_SCK and nothing pulls it up:
    one pin's label on one part is a single witness, and the board contradicts it. The reason the user reads must be the true one: an SPI bus,
    which matters again if it runs fast. Wrong: "this line is not fast" on the word of a label."""
    f = one(run(bus("SPI_SCK", pulled=False), tmp_path), "SPI_SCK")
    assert "SPI bus" in f["list_reason"] and "i2c" not in (f["list_reason"] + f["explanation"]).lower()


def test_a_pull_up_alone_does_not_make_a_named_clock_an_i2c_line(tmp_path):
    """Even with pull-ups on both lines, a net that calls itself a clock is not overruled by the label of a pin.
    Wrong: a pulled-up clock is dropped from the main list on the word of one footprint."""
    assert one(run(bus("QSPI_SCLK"), tmp_path), "QSPI_SCLK")["list"] == "main"


def test_both_halves_of_a_pulled_up_bus_make_an_i2c_line(tmp_path):
    """Clock and data pins of the same two parts, each line with a pull-up to the supply, and no name that says otherwise:
    an open-drain bus that rises through 4.7 kΩ cannot be fast. Without the pull-ups the pins' labels stand alone, and
    they are not given as the reason. Wrong: a label decides alone."""
    f = one(run(bus("IO5"), tmp_path), "IO5")
    assert f["list"] == "notes" and "R1" in f["list_reason"] and "I2C" in f["list_reason"]
    assert "I2C" not in one(run(bus("IO5", pulled=False), tmp_path / "bare"), "IO5")["list_reason"]
