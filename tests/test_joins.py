"""Is every pin joined, and does copper of two nets touch? What must come out follows from the copper as it is drawn here; KiCad's design rule
check says the same of the first and the last kind of board."""

import pytest
from boards import Pcb

from emc_advisor.analysis import analyse

R0603, SOT223, QFN = "Resistor_SMD:R_0603_1608Metric", "Package_TO_SOT_SMD:SOT-223-3_TabPin2", "Package_DFN_QFN:QFN-16"


def found(b: Pcb, folder, check):
    res = analyse(b.save(folder))[1]
    assert not res["errors"]
    return [f for f in res["findings"] if f["check"] == check], res


def two(gap: float = 0.0, layer: str = "F.Cu", other: str = "F.Cu") -> Pcb:
    """R1 and R2 share the net SIG. Its trace leaves R1 on ``layer`` and ends ``gap`` before the pad of R2, or on another layer."""
    b = Pcb()
    b.part("R1", "1k", R0603, (10, 10), [("1", (0, 0), (1, 1), "SIG"), ("2", (0, 3), (1, 1), "A")])
    b.part("R2", "1k", R0603, (20, 10), [("1", (0, 0), (1, 1), "SIG"), ("2", (0, 3), (1, 1), "A")])
    return b.track("SIG", layer, (10, 10), (19.5 - 0.1 - gap, 10)).track("A", other, (10, 13), (20, 13))


def test_a_trace_that_reaches_both_pads_joins_them(tmp_path):
    assert not found(two(), tmp_path, "open_net")[0]


@pytest.mark.parametrize("b", [two(0.3), two(layer="B.Cu"), two(other="B.Cu")])
def test_a_pin_without_copper_to_its_net_comes_first_in_the_list(tmp_path, b):
    fs, res = found(b, tmp_path, "open_net")
    assert len(fs) == 1 and fs[0]["list"] == "main" and fs[0]["metric_value"] == 1
    assert [f for f in res["findings"] if f["list"] == "main"][0]["id"] == fs[0]["id"]


def test_what_the_part_joins_itself_or_nobody_fits_is_not_missing(tmp_path):
    """The two pads of number 1 are one contact of the button; a test point and a part that is not fitted may hang on nothing."""
    b = two()
    b.part("SW1", "push", "Button_Switch_SMD:SW_SPST", (10, 20), [("1", (0, 0), (1, 1), "SIG"), ("1", (6, 0), (1, 1), "SIG"), ("2", (0, 4), (1, 1), "A"), ("2", (6, 4), (1, 1), "A")])
    b.track("SIG", "F.Cu", (10, 10), (8, 10), (8, 20), (10, 20)).track("A", "F.Cu", (10, 13), (12, 13), (12, 24), (10, 24))
    b.part("TP1", "", "TestPoint:TestPoint_Pad", (30, 20), [("1", (0, 0), (1, 1), "SIG")])
    b.part("R9", "DNP", R0603, (30, 25), [("1", (0, 0), (1, 1), "SIG"), ("2", (0, 2), (1, 1), "A")])
    assert not found(b, tmp_path, "open_net")[0]


def test_a_pour_joins_the_pads_it_covers(tmp_path):
    b = Pcb().cap("C1", (10, 10), "VCC", "GND").cap("C2", (20, 10), "VCC", "GND").pour("GND", "F.Cu")
    b.track("VCC", "B.Cu", (10, 10), (20, 10))  # on the wrong side of the board
    fs, _ = found(b, tmp_path, "open_net")
    assert [f["nets"] for f in fs] == [["VCC"]]


@pytest.mark.parametrize("net,said", [("", True), ("VOUT", False)])
def test_the_tab_of_a_regulator_without_a_net(tmp_path, net, said):
    b = Pcb().part("IC2", "LD1117-3.3", SOT223, (15, 15), [("1", (-2.3, 3), (1.5, 2), "GND"), ("2", (0, 3), (1.5, 2), "VOUT"), ("3", (2.3, 3), (1.5, 2), "VIN"), ("4", (0, -3), (3.8, 2), net)])
    b.track("VOUT", "F.Cu", (15, 18), (15, 12))
    fs = [f for f in found(b, tmp_path, "open_net")[0] if f["key"] == "#pad"]
    assert bool(fs) == said and all(f["refs"] == ["IC2"] and f["list"] == "main" for f in fs)


def lines(gap: float, *, net="B") -> Pcb:
    """Two traces 0.2 mm wide with ``gap`` between their edges."""
    return two().track("X", "B.Cu", (5, 25), (30, 25)).track(net, "B.Cu", (5, 25.2 + gap), (30, 25.2 + gap))


@pytest.mark.parametrize("gap,key", [(-0.05, "#touch"), (0.05, "#tight"), (0.1, None), (0.2, None)])
def test_two_nets_that_touch_or_nearly_do(tmp_path, gap, key):
    fs, _ = found(lines(gap), tmp_path, "spacing")
    assert [f["key"] for f in fs] == ([key] if key else [])
    if key:
        assert fs[0]["list"] == "main" and set(fs[0]["nets"]) == {"X", "B"}


def test_one_net_may_touch_itself_and_layers_do_not_touch(tmp_path):
    assert not found(lines(-0.05, net="X"), tmp_path, "spacing")[0]
    assert not found(two().track("X", "B.Cu", (5, 25), (30, 25)).track("B", "F.Cu", (5, 25), (30, 25)), tmp_path, "spacing")[0]


def test_a_net_tie_joins_two_nets_on_purpose(tmp_path):
    b = two().part("NT1", "NetTie_2", "NetTie:NetTie-2_SMD_Pad0.5mm", (20, 22), [("1", (0, 0), (.5, .5), "X"), ("2", (.5, 0), (.5, .5), "B")])
    b.track("X", "F.Cu", (10, 22), (20.1, 22)).track("B", "F.Cu", (20.4, 22), (30, 22))
    assert not found(b, tmp_path, "spacing")[0]


def test_a_pour_older_than_the_copper_is_no_short(tmp_path):
    """The fill in the file covers the via of another net: KiCad would have kept clear of it, so the fill is old."""
    b = two().pour("GND", "B.Cu", filled=True)
    text = b.save(tmp_path).read_text()
    b.via("SIG", (15, 10))
    path = b.save(tmp_path)
    late = path.read_text()
    old_zone, new_zone = (t[t.index("(zone"):] for t in (text, late))
    path.write_text(late.replace(new_zone, old_zone))
    res = analyse(path)[1]
    assert not [f for f in res["findings"] if f["check"] == "spacing"]
    assert "pours_outdated" in [w["code"] for w in res["warnings"]]


def test_two_regulators_on_one_name_are_two_supplies(tmp_path):
    """+3V3 comes from U1 on the left and from U2 on the right, and no copper joins the two. Every pin is fed, and closing the gap would tie the outputs
    together. A resistor that neither of them reaches is open all the same."""
    b = Pcb()
    for ref, x in (("U1", 8), ("U2", 28)):
        b.part(ref, "AMS1117", SOT223, (x, 15), [("1", (-2.3, 3), (1.5, 2), "GND", "GND", "power_in"), ("2", (0, 3), (1.5, 2), "+3V3", "VO", "power_out"), ("3", (2.3, 3), (1.5, 2), "VIN", "VI", "power_in")])
        b.cap(f"C{ref[1]}", (x, 22), "+3V3", "GND").track("+3V3", "F.Cu", (x, 18), (x - .8, 22))
    b.track("VIN", "B.Cu", (10.3, 18), (30.3, 18)).via("VIN", (10.3, 18)).via("VIN", (30.3, 18)).pour("GND", "F.Cu")
    fs = found(b, tmp_path, "open_net")[0]
    assert [(f["key"], f["list"]) for f in fs] == [("#rails:+3V3", "notes")] and fs[0]["refs"] == ["U1", "U2"]
    b.part("R5", "1k", R0603, (18, 5), [("1", (0, 0), (1, 1), "+3V3"), ("2", (3, 0), (1, 1), "GND")])
    main = [f for f in found(b, tmp_path, "open_net")[0] if f["list"] == "main"]
    assert len(main) == 1 and main[0]["refs"] == ["R5"]


@pytest.mark.parametrize("nets,key", [(["SIG"], "#nameless"), (["SIG", "A"], "#touch")])
def test_a_trace_to_a_pin_without_a_net(tmp_path, nets, key):
    """One net on a pin the schematic leaves open joins nothing that should be apart; two nets on it are shorted by it."""
    b = two().part("U7", "MCU", QFN, (20, 24), [("22", (0, 0), (1, 1), "unconnected-(U7-Pad22)"), ("1", (0, -4), (1, 1), "SIG"), ("2", (4, 0), (1, 1), "A")])
    b.track("SIG", "F.Cu", (20, 10), (23, 10), (23, 20), (20, 20), (20, 24))
    if "A" in nets:
        b.track("A", "F.Cu", (20, 24), (24, 24))
    assert key in [f["key"] for f in found(b, tmp_path, "spacing")[0]]
