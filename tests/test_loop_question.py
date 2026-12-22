"""One question about the longest switching loop, what your answers do to it, and what is no longer taken for a loop."""

import json

import pytest

from emc_advisor import loops as L
from emc_advisor.analysis import analyse
from emc_advisor.board import load_board
from emc_advisor.project import Setup, load_setup, save_setup

from .test_loops import BUCK, board, edited, ring
from .test_loops_general import nfet, one, res, see
from .test_return_path import C4, make
from .test_rules import SOLID, cap, coil, context, part

HIGH = [1.4, 0.05, 0.05]  # the plane is far below: long loops are over the limit


def far_cap(mm):
    """C1, 5 mm wide, below the supply pin of U1, so that the loop is ``mm`` round (to 0.1 mm) and C1 within 10 mm."""
    def length(y):
        return L.ring_length([(17.5, y), (20, 20), (20, 21), (22.5, y)])

    y = min((22 + i / 100 for i in range(900)), key=lambda y: abs(length(y) - mm))
    return part("C1", (20, round(y, 2)), (-2.5, 0, "+12V"), (2.5, 0, "GND"), value="10uF", lib="x:C_1812")


def asked(ctx):
    return [f for f in L.check_hot_loop(ctx) if f.extra["loop"] == "question"]


@pytest.mark.parametrize("mm, n", [(19, 0), (21, 1)])
def test_a_loop_is_asked_about_from_20_mm(tmp_path, mm, n):
    ctx = context(board(tmp_path, [*BUCK, far_cap(mm)]))
    l, = L.find_loops(ctx).loops
    assert l.m["length"] == pytest.approx(mm, abs=0.1) and L.judge(ctx, l)["severity"] == 0  # over no limit
    assert len(asked(ctx)) == n and L.loop_view(ctx)["ask"] == (l.id if n else None)


def test_the_question_states_facts_and_offers_no_change(tmp_path):
    ctx = context(board(tmp_path, [*BUCK, far_cap(24)], gaps=HIGH))
    f, = L.check_hot_loop(ctx)  # the tool's own estimate of the same loop makes room for it
    x = f.extra
    assert f.title == "This is your longest switching loop: U1, C1, 24 mm. Is this the path?"
    assert (x["loop"], x["cap"]["ref"], x["height"], x["length"]) == ("question", "C1", 1.4, pytest.approx(24, abs=0.1))
    assert "move" not in x and f.threshold is None and x["reported"]["limit"] and "1.4 mm from the GND plane" in f.explanation
    assert not any(w in f"{f.title} {f.explanation} {f.fix}".lower() for w in ("too long", "radiat", "limit", "move ", "add ", "closer"))


def test_an_unknown_height_is_said(tmp_path):
    p = board(tmp_path, [*BUCK, far_cap(24)])
    text = p.read_text()
    q = p.with_name("n.kicad_pcb")
    q.write_text(text[:text.index("  (setup (stackup")] + text[text.index('  (net 0 "")'):])
    f, = asked(context(q))
    assert f.extra["height"] is None and "not known until the stackup is confirmed" in f.explanation


def test_only_the_longest_is_asked_about_then_the_next(tmp_path):
    second = [part("U2", (45, 20), (0, 0, "+12V", "VIN", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "B2_SW", "SW", "output")), coil("L2", (50, 12), "B2_SW", "+5V"),
              cap("C6", (54, 12), "+5V", "GND"), part("C2", (45, 28.5), (-2.5, 0, "+12V"), (2.5, 0, "GND"), value="10uF", lib="x:C_1812")]
    ctx = context(board(tmp_path, [*BUCK, far_cap(24), *second]))
    a, b = sorted(L.find_loops(ctx).loops, key=lambda l: -l.m["length"])
    assert min(a.m["length"], b.m["length"]) >= L.ASK_MM
    f, = asked(ctx)
    assert f.extra["loop_id"] == a.id
    L.refresh(ctx, L.fine(ctx, [], a.id))
    f, = asked(ctx)
    assert f.extra["loop_id"] == b.id and "you have not looked at yet" in f.title


def test_fine_survives_a_save_and_is_asked_again_when_the_loop_grows(tmp_path):
    p = board(tmp_path, [*BUCK, far_cap(22)], gaps=HIGH)
    ctx = context(p)
    f, = asked(ctx)
    s = Setup()
    s.loops = L.dump_loops(L.fine(ctx, [], f.extra["loop_id"]))
    save_setup(p, s)
    s = load_setup(p)
    again = context(p, s)
    note, = L.check_hot_loop(again)  # still over the limit: said in the notes, with nothing to do
    assert note.extra["loop"] == "note" and "move" not in note.extra and "you said this loop is fine" in note.fix
    l, = L.find_loops(again).loops
    assert (l.state, l.fine) == ("proposed", pytest.approx(22, abs=0.1))  # the path was not confirmed
    at = f"(at 20 {far_cap(22)[4][1]})"
    assert at in p.read_text()

    def grown(by):
        return edited(p, lambda t: t.replace(at, f"(at 20 {far_cap(22)[4][1] + by:.2f})"))

    assert not asked(context(grown(0.1), s))
    f, = asked(context(grown(1), s))
    assert f.extra["fine_at"] == pytest.approx(22, abs=0.1) and "it has grown since" in f.explanation
    assert not asked(context(edited(p, lambda t: t.replace(at, f"(at 20 {far_cap(22)[4][1] - 2:.2f})")), s))  # shorter


def test_confirming_brings_the_best_move_even_under_the_limit(tmp_path):
    ctx = context(board(tmp_path, [*BUCK, far_cap(24)]))
    f, = asked(ctx)
    items = L.confirm(ctx, [], f.extra["loop_id"])
    L.refresh(ctx, items)
    f, = L.check_hot_loop(ctx)
    mv = f.extra["move"]
    assert f.extra["loop"] == "confirmed" and mv["ref"] == "C1" and mv["after"] < 0.8 * mv["before"] and "can be" in f.title and f.threshold is None
    r = L.recompute(ctx, f.extra["loop_id"], [mv])
    assert r["measured"]["length"] == pytest.approx(mv["after"], abs=0.06)
    # and "that's fine" can follow it: the path stays confirmed
    items = L.fine(ctx, items, f.extra["loop_id"])
    L.refresh(ctx, L.load_loops(json.loads(json.dumps(L.dump_loops(items)))))
    assert not L.check_hot_loop(ctx) and L.find_loops(ctx).loops[0].state == "confirmed"
    L.refresh(ctx, L.not_fine(items, f.extra["loop_id"]))
    assert L.check_hot_loop(ctx)[0].extra["loop"] == "confirmed"


def test_taking_fine_back(tmp_path):
    ctx = context(board(tmp_path, [*BUCK, far_cap(24)]))
    lid = asked(ctx)[0].extra["loop_id"]
    items = L.fine(ctx, [], lid)
    assert L.not_fine(items, lid) == [] == L.forget(items, lid)


def test_a_missing_capacitor_is_reported_and_not_asked_about(tmp_path):
    ctx = context(board(tmp_path, [*BUCK, cap("C1", (45, 30), "+12V", "GND")]))
    f, = L.check_hot_loop(ctx)
    assert f.extra["loop"] == "capacitor"
    with pytest.raises(ValueError, match="no length"):
        L.fine(ctx, [], f.extra["loop_id"])


def test_a_malformed_fine_is_left_out():
    it = {"id": "a", "state": "fine", "owner": {"ref": "U1"}, "steps": [{"ref": "C1", "pin": "1", "net": "GND"}]}
    for bad in (None, "24", True, -1, float("nan")):
        assert L.load_loops({"schema": 1, "items": [{**it, "fine": bad}]}) == []
    assert L.load_loops({"schema": 1, "items": [it]}) == [] and len(L.load_loops({"schema": 1, "items": [{**it, "fine": 24.0}]})) == 1


def test_a_transformers_loop_is_asked_about_though_it_is_not_scored(tmp_path):
    t = part("T1", (30, 20), (0, 0, "VBUS"), (0, 5, "DRN"), (8, 0, "SEC"), (8, 5, "GND"), value="flyback", lib="x:Transformer_EE16")
    u = part("U2", (20, 32), (0, 0, "GP", "GATE"), (0, 2, "GND", "GND", "power_in"), (2, 0, "+3V3", "VCC", "power_in"), (2, 2, "FBK", "FB"))
    ctx = context(board(tmp_path, [t, u, nfet("Q1", (20, 25), "DRN", "GP", "GND"), cap("C1", (18, 20), "VBUS", "GND"),
                                   part("D1", (44, 20), (0, 0, "OUT5", "K"), (2, 0, "SEC", "A"), lib="Diode_SMD:D_SMB"), cap("C2", (48, 24), "OUT5", "GND")]))
    f, = asked(ctx)
    l = next(l for l in L.find_loops(ctx).loops if l.id == f.extra["loop_id"])
    assert not l.scored and l.kind.startswith("flyback")


def test_the_phases_of_one_bridge_take_one_place(tmp_path):
    items = [part("U1", (30, 4), *[(i, 0, n) for i, n in enumerate(["HA", "LA", "HB", "LB"])], (5, 0, "GND", "GND"), value="DRIVER")]
    for i, (x, sw) in enumerate([(12, "PH_A"), (36, "PH_B")]):
        items += [nfet(f"Q{2 * i + 1}", (x, 12), "VM", "HAB"[0] + "AB"[i], sw), nfet(f"Q{2 * i + 2}", (x, 20 + i), sw, "L" + "AB"[i], "GND"), cap(f"C{i + 1}", (x - 5, 14), "VM", "GND"),
                  part(f"J{i + 1}", (x + 8, 30), (0, 0, sw), lib="Connector:Screw")]
    roles = Setup(roles={"PH_A": "switch_node", "PH_B": "switch_node", "VM": "power"})
    _, r = analyse(board(tmp_path, items, gaps=HIGH), roles)
    fs = [f for f in r["findings"] if f["check"] == "hot_loop"]
    assert [f["extra"]["loop"] for f in fs if not f["merged_into"]] == ["question"] and len(fs) == 2


# ---- shunts, legs, and what does not switch -------------------------------------------------------------------


def half_bridge(*shunts):
    """A half-bridge whose node goes to a test pad only; its driver watches the node by a pin called OUT1."""
    drv = part("U1", (30, 15), (0, 0, "GH", "GHS1"), (0, 1, "GL", "GLS1"), (0, 2, "PH_A", "OUT1"), (0, 3, "GND", "PGND"), (3, 0, "+3V3", "VDD", "power_in"), value="DRIVER")
    return [drv, nfet("Q1", (20, 12), "VM", "GH", "PH_A"), nfet("Q2", (20, 16), "PH_A", "GL", "SRC"), *shunts, cap("C1", (16, 15), "VM", "GND"), part("TP1", (25, 18), (0, 0, "PH_A"), lib="TestPoint:TP")]


@pytest.mark.parametrize("shunts, through", [
    ([res("R1", (20, 20), "SRC", "GND", "10m")], "R1"),
    ([res("R1", (28, 24), "SRC", "GND", "20m"), res("R2", (20, 20), "SRC", "GND", "20m")], "R2"),  # side by side: the nearer one
])
def test_the_loop_follows_a_shunt_in_the_source(tmp_path, shunts, through):
    l = one(see(tmp_path, half_bridge(*shunts)))
    assert (l.kind, l.cap.ref) == ("bridge", "C1") and [r for r in dict.fromkeys(p.footprint for p in l.ring)] == ["C1", "Q1", "Q2", through]


def driver(supplies):
    """Three half-bridges in one chip: with one supply pin, or one each."""
    pins = [(6, 5 * i, n, f, "output") for i, (n, f) in enumerate([("W1", "OUTA"), ("W2", "OUTB"), ("W3", "OUTC")])]
    pins += [(6, 5 * i + 1.2, "GND", "PGND", "power_in") for i in range(3 if supplies == 3 else 1)] + [(6, 5 * i + 2.4, "VM", "VM", "power_in") for i in range(supplies)]
    pins += [(0, i, f"L{i}", n, "input") for i, n in enumerate(["INHA", "INLA", "INHB", "INLB", "INHC", "INLC", "SCLK"])]
    return [part("U1", (20, 10), *pins, value="DRV"), part("J1", (45, 15), (0, 0, "W1"), (0, 3, "W2"), (0, 6, "W3"), lib="Connector:Screw"),
            *[cap(f"C{i + 1}", (30, 10 + 5 * i + 2), "VM", "GND") for i in range(supplies)]]


def test_legs_on_one_supply_pin_share_a_loop_and_say_so(tmp_path):
    l = one(see(tmp_path, driver(1)))
    assert [x["pins"] for x in l.legs] == [["OUTA"], ["OUTB"], ["OUTC"]] and any("OUTA, OUTB, OUTC share this loop" in n for n in l.notes)


def test_legs_with_a_supply_pin_each_stay_apart(tmp_path):
    v = see(tmp_path, driver(3))
    assert sorted(l.cap.ref for l in v.loops) == ["C1", "C2", "C3"] and not any(l.legs for l in v.loops)


def test_a_clamp_transistor_is_listed_and_not_called_a_bridge(tmp_path):
    q = part("Q1", (20, 20), (0, 0, "VREFN", "B", "input"), (0, 2, "AUDIO", "E"), (2, 1, "GND", "C"), value="NPN", lib="x:SOT-23")
    amp = part("U1", (30, 20), (0, 0, "AUDIO", "IN+"), (0, 1, "GND", "GND"), (2, 0, "+5V", "VDD", "power_in"), value="AMP")
    ctx = context(board(tmp_path, [q, amp, cap("C1", (16, 20), "VREFN", "GND"), part("J1", (5, 20), (0, 0, "AUDIO"), (0, 2, "GND"), lib="Connector:Jack")]))
    v = L.find_loops(ctx)
    assert not v.loops and not L.check_hot_loop(ctx) and [s["ref"] for s in v.skipped] == ["Q1"] and "holds its voltage" in v.skipped[0]["reason"]


@pytest.mark.parametrize("shared", [True, False])
def test_a_library_named_after_a_project_does_not_make_a_converter(tmp_path, shared):
    reg = part("U1", (20, 20), (0, 0, "+12V", "VI", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "+5V", "VO", "power_out"), value="REG90", lib="DCDC-Project:SOT-23")
    r = part("R1", (40, 30), (0, 0, "+5V"), (1, 0, "GND"), value="1k", lib="DCDC-Project:R_0603" if shared else "x:R_0603")
    v = L.find_loops(context(board(tmp_path, [reg, r, cap("C1", (18, 20), "+12V", "GND"), cap("C2", (24, 20), "+5V", "GND")])))
    if shared:
        assert not v.loops and "linear regulator" in v.skipped[0]["reason"]
    else:
        assert [l.owner for l in v.loops] == ["U1"] and not v.skipped


@pytest.mark.parametrize("lib, value, kind", [
    ("Murata_Electronics_GRM:C0805", "10uF 50V X5R", "ceramic"), ("Murata_Electronics_GRM:C0805", "10uF", "ceramic"), ("Samsung_Electro_Mechanics_CL05:C0402", "1uF", "ceramic"),
    ("Capacitor_SMD:CP_Elec_6.3x7.7", "100u", "bulk"), ("Capacitor_SMD:C_Elec_10x10.2", "47uF", "bulk"), ("Honor_Elec_RVT:CAP-SMD_BD6.3", "", "bulk"), ("x:PCAP_10x20-THRU-ELECT", "22u", "bulk"),
    ("x:TantalC_SizeC", "47uF", "bulk"), ("x:CAP ALUM 33UF RADIAL", "33uF", "bulk"), ("x:CPOL-RM2.5mm", "15uF", "bulk"), ("x:C_1210", "10uF X7R radial", "ceramic"), ("x:thing", "1uF", "unknown")])
def test_the_type_of_a_capacitor(tmp_path, lib, value, kind):
    fp = context(make(tmp_path, C4, SOLID, [part("C1", (20, 20), (0, 0, "+5V"), (1, 0, "GND"), value=value, lib=lib)])).board.footprint("C1")
    assert L.cap_type(fp) == kind


# ---- transistors with a gate driver inside --------------------------------------------------------------------


def driven_fet(ref, at, d, s, vcc, pwm, source="S"):
    """A transistor with its driver in the package: supply, input and gate resistor pins beside drain and source."""
    return part(ref, at, (0, 0, d, "D", "input"), (0, 1, s, source, "input"), (4, 0, vcc, "VCC", "input"), (4, 1, s, "SGND" if source == "S" else source, "input"),
                (4, 2, pwm, "PWM", "input"), (4, 3, f"{ref}_ON", "OUT+", "input"), (4, 4, f"{ref}_OFF", "OUT-", "input"), lib="x:DFN-10")


def driven_bridge(source="S", bus=True, upper=True):
    mcu = part("U1", (45, 30), (0, 0, "P1", "PA0"), (0, 1, "P2", "PA1"), (0, 2, "GND", "GND"), (3, 0, "+3V3", "VDD", "power_in"), value="MCU")
    items = [mcu, driven_fet("Q2", (20, 18), "MID", "GND", "+12V", "P2", source), coil("L1", (30, 12), "MID", "LOAD"), cap("C5", (35, 12), "LOAD", "GND"),
             cap("C2", (26, 18), "+12V", "GND"), *[res(f"R{i}", (30, 20 + 2 * i), f"Q{i}_ON", f"Q{i}_OFF", "33") for i in ((1, 2) if upper else (2,))]]
    if upper:
        items += [driven_fet("Q1", (20, 14), "BUS", "MID", "FLOAT", "P1", source), cap("C3", (26, 14), "FLOAT", "MID")]
    return items + ([cap("C1", (15, 16), "BUS", "GND")] if bus else [])


@pytest.mark.parametrize("source", ["S", "PGND"])
def test_a_bridge_of_transistors_with_their_own_drivers_runs_from_the_bus(tmp_path, source):
    l = one(see(tmp_path, driven_bridge(source)))
    assert (l.kind, l.owner, l.cap.ref) == ("bridge", "Q1", "C1") and list(dict.fromkeys(p.footprint for p in l.ring)) == ["C1", "Q1", "Q2"]
    assert {p.net for p in l.ring} == {"BUS", "MID", "GND"}


@pytest.mark.parametrize("source", ["S", "PGND"])
@pytest.mark.parametrize("missing", ["bus", "upper"])
def test_without_the_bus_or_the_partner_it_is_listed_and_not_closed_through_the_drivers_supply(tmp_path, missing, source):
    v = see(tmp_path, driven_bridge(source, **{missing: False}))
    assert not v.loops and "Q2" in {s["ref"] for s in v.skipped}


@pytest.mark.parametrize("source", ["S", "PGND"])
@pytest.mark.parametrize("missing", [None, "bus", "upper"])
def test_the_same_parts_numbered_as_chips_are_listed_and_never_closed_through_the_drivers_supply(tmp_path, missing, source):
    items = driven_bridge(source, **({missing: False} if missing else {}))
    items = [(i[0], {"Q1": "U11", "Q2": "U12"}.get(i[1], i[1]), *i[2:]) for i in items]
    v = see(tmp_path, items)
    assert not v.loops and "U12" in {s["ref"] for s in v.skipped}


# ---- rectifiers: when the winding is in the fast loop, and when it is not ---------------------------------------


def secondary(b, *items):
    """A transformer switched by Q1; its secondary runs from W1 to the net ``b``."""
    t = part("T1", (30, 15), (0, 0, "+12V", "AA"), (0, 4, "DR", "AB"), (8, 0, "W1", "SA"), (8, 4, b, "SB"), value="TRAFO", lib="Transformer:EE16")
    return [t, nfet("Q1", (24, 19), "DR", "G", "GND"), cap("C1", (24, 13), "+12V", "GND"), *items]


def rectifier_loops(tmp_path, items):
    return {l.owner: l for l in see(tmp_path, items).loops if l.kind == "flyback-secondary"}


def through(l):
    return list(dict.fromkeys(p.footprint for p in l.ring))


def dio(ref, at, a, k):
    return part(ref, at, (0, 0, k, "K"), (2, 0, a, "A"), value="SS34", lib="Diode_SMD:D_SMB")


UP, DOWN = dio("D1", (42, 14), "W1", "VOUT"), dio("D2", (42, 18), "GND", "W1")


def test_a_doubler_closes_through_both_diodes_and_both_capacitors(tmp_path):
    l, = rectifier_loops(tmp_path, secondary("MID", UP, DOWN, cap("C2", (47, 14), "VOUT", "MID"), cap("C3", (47, 18), "MID", "GND"))).values()
    assert through(l) == ["C2", "D1", "D2", "C3"] and not l.missing and not l.scored


def test_one_capacitor_across_the_output_closes_it_if_that_is_shorter(tmp_path):
    split = [cap("C2", (47, 9), "VOUT", "MID"), cap("C3", (47, 23), "MID", "GND")]
    l, = rectifier_loops(tmp_path, secondary("MID", UP, DOWN, *split, cap("C4", (46, 16), "VOUT", "GND"))).values()
    assert through(l) == ["C4", "D1", "D2"]


def test_a_negative_output_of_two_diodes(tmp_path):
    l, = rectifier_loops(tmp_path, secondary("MID", dio("D1", (42, 14), "VNEG", "W1"), dio("D2", (42, 18), "W1", "GND"), cap("C2", (47, 14), "VNEG", "MID"), cap("C3", (47, 18), "MID", "GND"))).values()
    assert "T1" not in through(l) and {"D1", "D2"} < set(through(l))


def test_a_full_bridge_rectifier_leaves_the_winding_out(tmp_path):
    v = rectifier_loops(tmp_path, secondary("W2", UP, DOWN, dio("D3", (42, 22), "W2", "VOUT"), dio("D4", (42, 26), "GND", "W2"), cap("C2", (47, 18), "VOUT", "GND")))
    assert {o: set(through(l)) for o, l in v.items()} == {"D1": {"C2", "D1", "D2"}, "D3": {"C2", "D3", "D4"}}


@pytest.mark.parametrize("more", [
    [],  # a flyback
    [part("R5", (38, 10), (0, 0, "W1"), (1, 0, "SN"), value="10", lib="x:R_0805"), cap("C5", (40, 10), "SN", "GND", "1nF")],  # with a snubber
    [part("D2", (42, 18), (0, 0, "W1", "K"), (2, 0, "GND", "A"), value="SMBJ24A", lib="x:SMB")],  # with a clamp
    [dio("D2", (42, 18), "W1", "VOUT")],  # with a second diode side by side
])
def test_in_a_flyback_the_winding_stays_in_the_loop(tmp_path, more):
    v = rectifier_loops(tmp_path, secondary("GND", UP, *more, cap("C2", (47, 15), "VOUT", "GND")))
    assert v and all("T1" in through(l) for l in v.values())


def test_in_a_forward_converter_the_winding_stays_in_the_loop(tmp_path):
    # the second diode sits behind the first, on the inductor's side, not on the winding
    items = secondary("GND", dio("D1", (42, 14), "W1", "SW2"), dio("D2", (46, 18), "GND", "SW2"), coil("L1", (50, 12), "SW2", "VOUT"), cap("C2", (56, 14), "VOUT", "GND"))
    v = L.find_loops(context(board(tmp_path, items)))
    assert not any({"D1", "D2"} <= set(through(l)) and "T1" not in through(l) for l in v.loops)
