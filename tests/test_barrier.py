"""Circuits that may be isolated: when a gap is recognised, what is said about it, and that nothing is added in it."""

from __future__ import annotations

import re

import pytest
from shapely.geometry import LineString, Point, box

from emc_advisor import barrier
from emc_advisor.analysis import analyse, build_context
from emc_advisor.board import load_board
from emc_advisor.fixes import Placer, design_rules
from emc_advisor.moves import Mover
from emc_advisor.project import Setup

from . import test_return_path
from .test_return_path import C4
from .test_rules import cap, part


@pytest.fixture(autouse=True)
def no_bulk_capacitors(monkeypatch):
    monkeypatch.setattr(test_return_path, "BULK", [])  # they put GND on the far side


def make(*args, **kw):
    return test_return_path.make(*args, **kw)


def context(path, setup=None):
    return build_context(load_board(path), setup or Setup())[0]


def found(ctx):
    fs = barrier.check_isolation(ctx)
    assert len(fs) <= 1
    return fs[0] if fs else None


def barrier_of(ctx):
    return found(ctx).extra["barrier"]


def flyback(tmp_path, near="GND", far="OUT DC -", gap=0.5, extra=(), name="b"):
    """Mains side on the left with return ``near``, 12 V output on the right with return ``far``; the pours meet at x = 30."""
    a, b = 30 - gap / 2, 30 + gap / 2
    planes = {l: [(near, [(1, 1, a, 39)]), (far, [(b, 1, 59, 39)])] for l in ("In1.Cu", "B.Cu")}
    return make(tmp_path, C4, planes, [
        part("T1", (30, 20), (-8, -2, "DRAIN", "AA"), (-8, 2, "VBULK", "AB"), (8, -2, "WIND", "SA"), (8, 2, far, "SB"), value="EE16", lib="Transformer_THT:EE16"),
        part("U2", (30, 32), (-4, 0, "FB", "C"), (-4, 1, near, "E"), (4, 0, "LEDA", "A"), (4, 1, "LEDK", "K"), value="PC817", lib="Package_DIP:DIP-4"),
        part("U1", (12, 20), (0, 0, "DRAIN", "D"), (0, 1, near, "S"), (0, 2, "FB", "C"), value="TOP227Y"),
        cap("C1", (10, 10), "VBULK", near, "100uF/400V"),
        part("D5", (46, 18), (0, 0, "WIND", "A"), (2, 0, "+12V", "K"), lib="Diode_SMD:D_SMA"),
        cap("C2", (50, 20), "+12V", far), part("R1", (46, 32), (0, 0, "+12V"), (1, 0, "LEDA"), value="1k", lib="R:R_0603"),
        part("U3", (50, 32), (0, 0, "LEDK", "K"), (0, 1, far, "A"), value="TL431"), *extra], name=name)


# ---- recognising -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("near, far", [("GND", "OUT DC -"), ("OUT DC -", "GND"), ("Net-(D1--)", "GND"), ("GND", "Net-(D6-A)"), ("GND", "GND_OUT")])
def test_a_flyback_is_found_whatever_its_returns_are_called(tmp_path, near, far):
    ctx = context(flyback(tmp_path, near, far))
    b = barrier_of(ctx)
    assert ctx.isolation.status == "likely" and set(b["parts"]) == {"T1", "U2"} and b["worth"] and b["sure"]
    assert b["gap_mm"] == pytest.approx(0.5, abs=0.01) and set(b["nets"]) == {near, far} and b["at"][0] == pytest.approx(30, abs=0.3)
    assert ("GND",) in {tuple(s) for s in b["sides"]}


@pytest.mark.parametrize("value, lib", [("0R", "Resistor_SMD:R_0805"), ("600R@100MHz", "Inductor_SMD:FB_0805"), ("NetTie", "NetTie:NetTie-2")])
def test_joined_grounds_are_no_gap(tmp_path, value, lib):
    ref = "FB5" if "FB" in lib else "NT5" if "NetTie" in lib else "R5"
    ctx = context(flyback(tmp_path, far="GND_OUT", extra=[part(ref, (30, 5), (-1, 0, "GND"), (1, 0, "GND_OUT"), value=value, lib=lib)]))
    assert ctx.isolation.status == "none" and found(ctx) is None


def test_a_jack_with_a_transformer_inside_is_no_gap(tmp_path):
    ctx = context(make(tmp_path, C4, {"In1.Cu": [("GND", [(1, 1, 40, 39)]), ("CHASSIS", [(40.3, 1, 59, 39)])]}, [
        part("J1", (45, 20), (-3, 0, "TXP", "TD+"), (-3, 2, "TXN", "TD-"), (-3, 4, "GND", "CT"), (3, 0, "CHASSIS", "SHIELD"), (3, 2, "VC1", "VC1"), value="RJ45 Magjack", lib="Connector_RJ:RJ45_Transformer"),
        part("U1", (20, 20), (0, 0, "+3V3", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "TXP", "TXP"), (0, 3, "TXN", "TXN")), cap("C1", (18, 20), "+3V3", "GND")]))
    assert found(ctx) is None


def isolator(tmp_path, gap, earth=False, name="b"):
    a, b = 30 - gap / 2, 30 + gap / 2
    planes = {l: [("GND", [(1, 1, a, 39)]), ("GND_ISO", [(b, 1, 59, 39)])] for l in ("In1.Cu", "B.Cu")}
    side = lambda ref, x, v, g: [part(ref, (x, 20), (0, 0, v, "VDD", "power_in"), (0, 1, g, "GND", "power_in"), (0, 2, f"IO_{ref}", "IO")), cap(f"C{ref[1:]}", (x, 25), v, g)]  # noqa: E731
    items = [*side("U1", 10, "+3V3", "GND"), *side("U2", 50, "+5V_ISO", "GND_ISO"),
             part("U3", (30, 20), (-4.3, 0, "+3V3", "VCC1"), (-4.3, 1, "GND", "GND1"), (-4.3, 2, "IO_U1", "INA"), (4.3, 0, "+5V_ISO", "VCC2"), (4.3, 1, "GND_ISO", "GND2"), (4.3, 2, "IO_U2", "OUTA"), value="ISO7721", lib="SO:SOIC-8W")]
    if earth:
        items += [("seg", "F.Cu", "PE", (50, 5), (50, 12)), ("seg", "F.Cu", "+3V3", (49.6, 5), (49.6, 12)), cap("C9", (50, 14), "PE", "GND_ISO", "1nF")]
    return make(tmp_path, C4, planes, items, name=name)


def test_a_gap_as_wide_as_the_isolator_is_only_a_note(tmp_path):
    b = barrier_of(context(isolator(tmp_path, 8.0)))
    assert not b["worth"] and b["gap_mm"] == pytest.approx(b["pad_gap_mm"], abs=0.1) == pytest.approx(8.0, abs=0.1)
    assert barrier_of(context(isolator(tmp_path, 1.0, name="n")))["worth"]


def test_two_grounds_without_a_part_between_them_are_only_asked_about(tmp_path):
    path = make(tmp_path, C4, {"In1.Cu": [("GND", [(1, 1, 29, 39)]), ("PGND", [(30, 1, 59, 39)])]}, [
        part("U4", (30, 20), (0, 0, "+3V3", ""), (0, 1, "GND", ""), (1, 0, "+12V", ""), (1, 1, "PGND", ""), value="XYZ"), cap("C1", (10, 10), "+3V3", "GND"), cap("C2", (50, 10), "+12V", "PGND"),
        part("U1", (10, 20), (0, 0, "+3V3", "VDD"), (0, 1, "GND", "GND")), part("U2", (50, 20), (0, 0, "+12V", "VDD"), (0, 1, "PGND", "GND"))])
    ctx = context(path)
    assert ctx.isolation.status == "possible" and found(ctx) is None
    assert not barrier.wall(ctx, "GND").is_empty  # but nothing is added there


def test_circuits_on_one_side_of_the_part_are_not_compared(tmp_path):
    """A PoE input: VSS and the switched return GNDD sit side by side on the input of the converter."""
    planes = {"In1.Cu": [("VSS", [(1, 1, 10, 39)]), ("GNDD", [(10.2, 1, 25, 39)]), ("GND", [(35, 1, 59, 39)])]}
    chip = lambda ref, x, v, g: part(ref, (x, 20), (0, 0, v, "VDD", "power_in"), (0, 1, g, "GND", "power_in"))  # noqa: E731
    ctx = context(make(tmp_path, C4, planes, [
        part("U4", (30, 10), (-8, 0, "VDD", "VIN+"), (-8, 3, "GNDD", "VIN-"), (8, 0, "+5V", "VOUT+"), (8, 3, "GND", "VOUT-"), value="DCDC", lib="x:Brick"),
        part("U1", (10, 30), (0, 0, "VDD", "VDD"), (0, 1, "VSS", "VSS"), (1, 1, "GNDD", "RTN")), chip("U5", 20, "VDD", "GNDD"), chip("U6", 50, "+5V", "GND"),
        cap("C1", (6, 5), "VDD", "VSS"), cap("C2", (20, 5), "VDD", "GNDD"), cap("C3", (50, 5), "+5V", "GND")]))
    b = barrier_of(ctx)
    assert "GND" in b["nets"] and b["gap_mm"] > 5 and len([k for k in ctx.isolation.known]) == 1


def test_protective_earth_is_not_compared(tmp_path):
    b = barrier_of(context(isolator(tmp_path, 8.0, earth=True)))
    assert "PE" not in b["nets"]


# ---- saying ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("layer", ["F.Cu", "In2.Cu", "B.Cu"])
def test_a_single_trace_or_via_counts_on_every_layer(tmp_path, layer):
    b = barrier_of(context(flyback(tmp_path, gap=9.0, extra=[("seg", layer, "GND", (20, 6), (30, 6)), ("seg", layer, "OUT DC -", (31, 6), (50, 6))])))
    assert b["worth"] and b["layer"] == layer and b["gap_mm"] == pytest.approx(1.0 - 0.15, abs=0.01) and b["by_layer"]["In1.Cu"] == pytest.approx(9.0, abs=0.01)
    via = barrier_of(context(flyback(tmp_path, gap=9.0, extra=[("via", "GND", (33.5, 6))], name="v")))
    assert via["gap_mm"] == pytest.approx(34.5 - 33.5 - 0.3, abs=0.02) and "In1.Cu" in via["by_layer"]


def test_circuits_that_lie_over_each_other_are_mentioned(tmp_path):
    f = found(context(flyback(tmp_path, gap=9.0, extra=[("seg", "In2.Cu", "GND", (20, 6), (50, 6))])))
    assert f.extra["barrier"]["overlap_mm2"] and "overlap on neighbouring layers" in f.explanation
    assert not found(context(flyback(tmp_path, gap=9.0, name="n"))).extra["barrier"]["overlap_mm2"]


def test_the_text_asks_and_never_judges(tmp_path):
    for p in (flyback(tmp_path), isolator(tmp_path, 8.0, name="i")):
        f = found(context(p))
        said = " ".join([f.title, f.explanation, f.fix, *f.assumptions]).lower()
        assert "must these circuits stay isolated?" in said and "your standard asks for" in said
        assert not re.search(r"\b(safe|unsafe|safely|compliant|compliance|required|creepage|violat\w*|danger\w*)\b", said)
        assert f.threshold is None and f.metric_unit == "mm" and f.layers


# ---- withholding ---------------------------------------------------------------------------------------------


def _added(ctx, findings):
    for f in findings:
        for v in (f["preview"] or {}).get("vias", []):
            yield v["net"], Point(v["at"]).buffer(v["size"] / 2)
        for t in (f["preview"] or {}).get("tracks", []):
            yield t["net"], LineString([t["start"], t["end"]])


@pytest.mark.parametrize("build", [lambda t: flyback(t), lambda t: flyback(t, "OUT DC -", "GND"), lambda t: isolator(t, 1.0), lambda t: isolator(t, 8.0)])
def test_no_fix_puts_copper_near_the_gap(tmp_path, build):
    path = build(tmp_path)
    ctx, r = context(path), analyse(path)[1]
    assert not r["errors"]
    for net, g in _added(ctx, r["findings"]):
        mine = ctx.isolation.domain_of(net)
        assert all(c.distance(g) >= barrier.KEEP_MM - 0.01 for i, d in enumerate(barrier._by_domain(ctx)) if i != mine for c in d.values())
    pl = Placer(ctx, design_rules(ctx.board))
    assert not pl.check((28, 6), "GND", 0.6, 0.3, [])
    for f in r["findings"]:
        assert not re.search(r"\bjoin the grounds?\b|stitching capacitor \(", f["fix"], re.I)


def test_saying_joined_does_not_open_the_gap_while_a_part_speaks_against_it(tmp_path):
    path = flyback(tmp_path, far="GND_OUT")
    ctx = context(path)
    said = Setup(asked={"q": {"kind": "isolation", "nets": {}, "set": {"isolation": {"joined": True, "returns": ctx.isolation.returns}}}})
    after = context(path, said)
    assert after.isolation.status == "likely" and after.isolation.overruled and barrier.check_isolation(after) == []
    assert barrier.keep_out(after, "GND").equals(barrier.keep_out(ctx, "GND"))


def test_a_wrong_role_does_not_open_the_gap(tmp_path):
    path = flyback(tmp_path, far="GND_OUT")
    for wrong in ({"GND_OUT": "analog"}, {"GND": "switch_node"}, {"GND": "analog", "GND_OUT": "analog"}):
        assert context(path, Setup(roles=wrong)).isolation.status == "likely"


def test_a_capacitor_on_one_side_is_allowed(tmp_path):
    ctx = context(flyback(tmp_path))
    assert barrier.one_side(ctx, "+12V", {"OUT DC -"}) and barrier.one_side(ctx, "VBULK", ["GND"])
    assert not barrier.one_side(ctx, "+12V", {"GND"}) and not barrier.one_side(ctx, "+12V", {"GND", "OUT DC -"}) and not barrier.one_side(ctx, "+12V", set())


def test_moved_copper_may_not_go_into_the_gap(tmp_path):
    ctx = context(flyback(tmp_path, gap=4.0, extra=[("seg", "F.Cu", "FB", (8, 28), (20, 28))]))
    old = LineString([(8, 28), (20, 28)]).buffer(0.1)
    assert barrier.into_gap(ctx, "FB", LineString([(8, 28), (28, 28)]).buffer(0.1).difference(old), old)
    assert not barrier.into_gap(ctx, "FB", LineString([(8, 27), (18, 27)]).buffer(0.1), old)
    near = LineString([(20, 6), (27, 6)]).buffer(0.1)  # already close: it may move along the gap, but not nearer
    assert not barrier.into_gap(ctx, "FB", LineString([(20, 7), (26.9, 7)]).buffer(0.1), near)
    assert barrier.into_gap(ctx, "FB", LineString([(20, 7), (27.5, 7)]).buffer(0.1), near)
    assert Mover(ctx, Placer(ctx, design_rules(ctx.board)))  # moves.py asks the same function


def test_the_clearance_of_a_high_voltage_net_stays_open(tmp_path):
    """No isolation at all: a 400 V bus with 3 mm around it, in the middle of a ground plane."""
    ring = [(1, 1, 20, 39), (20, 1, 59, 14), (20, 26, 59, 39)]
    path = make(tmp_path, C4, {"In1.Cu": [("GND", ring), ("HV_BUS", [(23, 17, 59, 23)])], "B.Cu": [("GND", [(1, 1, 59, 39)])]}, [
        cap("C1", (25, 20), "HV_BUS", "GND", "47uF 450V"), part("U1", (10, 20), (0, 0, "+3V3", "VDD"), (0, 1, "GND", "GND")), cap("C2", (10, 25), "+3V3", "GND")])
    ctx = context(path)
    assert ctx.isolation.status == "none" and set(barrier.high_voltage(ctx)) == {"HV_BUS"}
    over = {"F.Cu": [LineString([(21, 10), (21, 30)])]}
    assert "high voltage" in barrier.keeps_void(ctx, "SPI_SCK", {"F.Cu": [LineString([(22.5, 15), (22.5, 25)])]})
    assert "high voltage" in barrier.keeps_void(ctx, "HV_BUS", over) and barrier.keeps_void(ctx, "SPI_SCK", {"F.Cu": [LineString([(5, 5), (8, 5)])]}) == ""
    pl = Placer(ctx, design_rules(ctx.board))
    assert not pl.check((50, 15.5), "GND", 0.6, 0.3, []) and pl.check((50, 8), "GND", 0.6, 0.3, [])
    assert box(40, 14.5, 45, 16).within(barrier.keep_out(ctx, "GND")) and not barrier.keep_out(ctx, "HV_BUS").intersects(box(40, 14.5, 45, 16))


# ---- what lies across the gap -------------------------------------------------------------------------------


def across(ctx):
    return {x["ref"]: (x["kind"], x["joins"]) for x in barrier_of(ctx)["across"]}


def test_every_part_across_the_gap_is_named_and_only_is_never_said(tmp_path):
    far = "GND_OUT"
    ctx = context(flyback(tmp_path, far=far, extra=[
        part("C7", (30, 8), (-4, 0, "GND"), (4, 0, far), value="2.2nF Y2", lib="Capacitor_THT:C_Disc"),
        part("JP1", (30, 5), (-1, 0, "GND"), (1, 0, far), value="SolderJumper_2_Open", lib="Jumper:SolderJumper-2_Open"),
        part("J9", (30, 36), (-4, 0, "GND", "CT"), (4, 0, far, "CT"), value="RJ45", lib="Connector_RJ:RJ45"),
        part("U9", (30, 14), (-3, 0, "GND"), (-3, 1, "FB"), (3, 0, far), (3, 1, "+12V"), value="~", lib="Package_SO:SOP-4")]))
    f = found(ctx)
    assert across(ctx) == {"C7": ("capacitor", ""), "JP1": ("jumper", "if closed"), "J9": ("network jack", ""), "U9": ("chip", "")}
    assert all(r in f.explanation for r in ("T1", "U2", "capacitor C7 across the gap", "open jumper JP1", "network jack J9", "chip U9"))
    assert not re.search(r"\bonly\b", f.title + f.explanation)
    assert "JP1 would join them if closed, so keeping them apart may be optional" in f.fix and barrier_of(ctx)["worth"] and barrier_of(ctx)["sure"]


def test_a_long_list_is_shortened_with_a_count(tmp_path):
    f = found(context(flyback(tmp_path, far="GND_OUT", extra=[
        part(f"C{20 + i}", (30, 3 + 2 * i), (-4, 0, "GND"), (4, 0, "GND_OUT"), value="1nF", lib="Capacitor_THT:C_Disc") for i in range(5)])))
    assert "capacitors C20, C21, C22 and 2 more across the gap" in f.explanation and len(f.extra["barrier"]["across"]) == 5


def test_the_gap_at_a_bridging_capacitor_is_told_apart_from_the_rest(tmp_path):
    f = found(context(flyback(tmp_path, far="GND_OUT", gap=5.0, extra=[
        part("C7", (30, 8), (-1.2, 0, "GND"), (1.2, 0, "GND_OUT"), value="1nF 2kV", lib="Capacitor_SMD:C_1206")])))
    b = f.extra["barrier"]
    assert b["at_part"] == "C7" and b["gap_mm"] < 2.4 < b["elsewhere"]["gap_mm"] <= 5.0 and "the gap between the pads of C7" in f.explanation and b["worth"]
    plain = barrier_of(context(flyback(tmp_path, far="GND_OUT", gap=0.5, name="n", extra=[
        part("C7", (30, 8), (-1.2, 0, "GND"), (1.2, 0, "GND_OUT"), value="1nF 2kV", lib="Capacitor_SMD:C_1206")])))
    assert plain["at_part"] == "" and plain["elsewhere"] is None and plain["gap_mm"] == pytest.approx(0.5, abs=0.01)




def _relay(contacts):
    """Pads (dx, dy, net) of one relay with these contacts: {number: net}."""
    return part("K1", (30, 8), *[(-4 if n in ("GND", "FB", "VBULK", "DRAIN") else 4, i * 1.5, n) for i, n in enumerate(contacts.values())], value="DPDT", lib="Relay_THT:Relay_DPDT")


def _numbered(path, contacts):
    """The same board with K1's pads numbered as in ``contacts``: the helper numbers them 1, 2, 3 ..."""
    head, k1 = path.read_text().split('"Reference" "K1"')
    k1, tail = k1.split("(footprint", 1) if "(footprint" in k1 else (k1, None)
    numbers = iter(contacts)
    k1 = re.sub(r'\(pad "\d+"', lambda _: f'(pad "{next(numbers)}"', k1)
    path.write_text(head + '"Reference" "K1"' + k1 + ("" if tail is None else "(footprint" + tail))
    return path


@pytest.mark.parametrize("contacts, joins", [
    ({"A1": "FB", "A2": "VBULK", "21": "GND", "22": "GND_OUT"}, "may"),  # a contact across both grounds
    ({"A1": "FB", "A2": "VBULK", "11": "WIND", "14": "+12V"}, ""),  # coil on one side, contacts on the other
    ({"A1": "FB", "A2": "VBULK", "11": "DRAIN", "14": "GND", "21": "WIND", "24": "GND_OUT"}, ""),  # near miss: one pole on each side
    ({"1": "GND", "2": "FB", "3": "GND_OUT", "4": "+12V"}, "may"),  # which pins pair up is not known
])
def test_a_relay_may_join_the_circuits_only_through_one_of_its_contacts(tmp_path, contacts, joins):
    ctx = context(_numbered(flyback(tmp_path, far="GND_OUT", extra=[_relay(contacts)]), contacts))
    f = found(ctx)
    b = f.extra["barrier"]
    assert across(ctx) == {"K1": ("relay", joins)} and b["sure"] == (joins != "may") and b["may_join"] == (["K1"] if joins else [])
    assert ("may join" in f.title) == bool(joins) and ("No conducting path was found" in f.explanation) == (not joins)
    assert ("Are they ever joined through relay K1?" in f.fix) == bool(joins)
    assert ctx.isolation.status == "likely" and not barrier.wall(ctx, "GND").is_empty  # nothing is added near the gap either way


def test_a_coil_without_names_is_told_by_its_diode(tmp_path):
    d = part("D9", (24, 14), (0, 0, "FB", "A"), (2, 0, "VBULK", "K"), lib="Diode_SMD:D_SMA")
    both = {"1": "FB", "8": "VBULK", "3": "WIND", "4": "GND_OUT"}
    assert across(context(_numbered(flyback(tmp_path, far="GND_OUT", extra=[_relay(both), d]), both)))["K1"] == ("relay", "")
    assert across(context(_numbered(flyback(tmp_path, far="GND_OUT", extra=[_relay(both)], name="n"), both)))["K1"] == ("relay", "may")


def test_a_row_of_slide_switches_joins_only_opposite_pins(tmp_path):
    def dip(*nets):
        return part("SW1", (30, 8), *[(-4 if i < 2 else 4, i % 2, n) for i, n in enumerate(nets)], value="CONFIG", lib="Button_Switch_SMD:SW_DIP_SPSTx02_Slide")

    assert across(context(flyback(tmp_path, far="GND_OUT", extra=[dip("GND", "WIND", "GND_OUT", "FB")])))["SW1"] == ("switch", "")
    assert across(context(flyback(tmp_path, far="GND_OUT", extra=[dip("GND", "FB", "WIND", "GND_OUT")], name="n")))["SW1"] == ("switch", "may")


def test_each_separating_part_is_given_its_own_kind(tmp_path):
    ctx = context(flyback(tmp_path))
    f, (k,) = found(ctx), ctx.isolation.known
    assert dict(zip(k["parts"], k["kinds"])) == {"T1": "transformer", "U2": "optocoupler"}
    assert "T1 (transformer)" in f.explanation and "U2 (optocoupler)" in f.explanation


# ---- when only the wiring or a name tells --------------------------------------------------


def test_a_chip_pin_with_only_a_capacitor_still_raises_the_question(tmp_path):
    """The wiring cannot tell the filtered pin of a level shifter from the far side of an isolated part: when unsure, ask and withhold."""
    items = [part("U1", (20, 20), (0, 0, "+5V", "VCC"), (0, 1, "GND", "GND"), (0, 2, "VSS", "VSS"), (0, 3, "OUT", "OUT")),
             part("U2", (40, 20), (0, 0, "+5V", "VCC"), (0, 1, "GND", "GND"), (0, 2, "OUT", "IN")), cap("C1", (25, 20), "VSS", "GND")]
    assert context(make(tmp_path, C4, {}, items)).isolation.status == "possible"


def test_a_ground_named_for_its_side_keeps_away_from_the_other(tmp_path):
    module = lambda gnd: [part("U4", (30, 20), (-8, 0, "PD_POS", "VIN+"), (-8, 2, "PD_NEG", "VIN-"), (8, 0, "+12V", "OUT"), (8, 2, gnd, "GND"), value="M12"),  # noqa: E731
                          part("D2", (10, 20), (0, 0, "PD_POS", "K"), (0, 2, "PD_NEG", "A"), lib="Diode_SMD:D_SMA"),
                          part("D3", (10, 28), (0, 0, "PD_POS", "K"), (0, 1, "PAIR_12", "A"), (0, 2, "PD_NEG", "A"), lib="Diode_SMD:D_Bridge"),
                          part("U5", (50, 20), (0, 0, "+12V", "VIN"), (0, 2, gnd, "GND"), (0, 4, "OUT", "OUT"))]
    ctx = context(make(tmp_path, C4, {}, module("GND_SEC")))
    assert ctx.isolation.status == "none"  # the wiring alone does not tell
    keep = barrier.keep_out(ctx, "GND_SEC")
    assert keep.contains(Point(22, 21)) and keep.contains(Point(29, 21)) and not keep.intersects(Point(31, 21)) and not keep.intersects(Point(50, 22))
    assert barrier.keep_out(context(make(tmp_path, C4, {}, module("GND"), name="plain")), "GND").is_empty
