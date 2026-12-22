"""Loops of switched current: recognised, corrected by the user, measured, moved. Boards are made up, with known answers."""

import copy
import hashlib
import json
import math
import re
import time

import pytest

from emc_advisor import loops as L
from emc_advisor.analysis import analyse, build_context
from emc_advisor.board import load_board
from emc_advisor.project import Setup

from .test_return_path import C4, FULL, GND, make
from .test_rules import SOLID, boost, buck, cap, coil, context, part

ROLES = Setup(roles={"VM": "power", "PH_SW": "switch_node", "PH2_SW": "switch_node", "PH3_SW": "switch_node"})
BUCK = [buck(), coil("L1", (30, 12), "BUCK_SW", "+3V3"), cap("C5", (33, 12), "+3V3", "GND")]


def board(tmp_path, items, name="b", planes=SOLID, **kw):
    return make(tmp_path, C4, planes, items, name=name, **kw)


def ring(l):
    return [L._label(p) for p in l.ring]


def only(ctx):
    l, = L.find_loops(ctx).loops
    return l


def bridge(n, at, sw="PH_SW", low="GND"):
    """High side Qn, low side Qn+1: supply pad at ``at``, 6 mm down to the low side's source."""
    x, y = at
    return [part(f"Q{n}", at, (0, 0, "VM", "D"), (0, 2, sw, "S"), (1, 1, f"GH{n}", "G"), lib="Package_TO:DPAK"),
            part(f"Q{n + 1}", (x, y + 4), (0, 0, sw, "D"), (0, 2, low, "S"), (1, 1, f"GL{n}", "G"), lib="Package_TO:DPAK")]


# ---- recognition, by topology ---------------------------------------------------------------------------


def test_a_buck_closes_through_supply_and_ground_pins(tmp_path):
    l = only(context(board(tmp_path, [*BUCK, cap("C1", (18.5, 20), "+12V", "GND")])))
    assert (l.owner, l.kind, l.cap.ref, l.certain) == ("U1", "buck", "C1", True)
    assert {"U1.VIN", "U1.GND"} < set(ring(l)) and len(l.ring) == 4
    assert l.m["length"] == pytest.approx(sum(math.dist(a.center, b.center) for a, b in zip(l.ring, [*l.ring[1:], l.ring[0]])), abs=0.01)


def test_a_catch_diode_is_proposed_with_the_other_reading_beside_it(tmp_path):
    ctx = context(board(tmp_path, [*BUCK, cap("C1", (18.5, 20), "+12V", "GND"), part("D1", (22, 21.5), (0, 0, "BUCK_SW", "K"), (2, 0, "GND", "A"))]))
    l = only(ctx)
    assert l.kind == "buck-diode" and "D1.A" in ring(l) and not l.certain  # the pins do not tell whether U1 has its own low side
    items = L.correct(ctx, [], l.id, L.to_dict(ctx, l)["readings"][0]["steps"])
    now = L.refresh(ctx, items)["loops"][0]
    assert (now["id"], now["state"], now["kind"], now["certain"]) == (l.id, "corrected", "buck", True)
    assert "D1.A" in now["tool_reads"] and "D1" not in {s["ref"] for s in now["steps"]}


def test_a_boost_runs_through_its_output_capacitor(tmp_path):
    l = only(context(board(tmp_path, boost(23.5, (25, 21.5)))))
    assert (l.kind, l.cap.ref) == ("boost", "C2") and ring(l)[1:5] == ["D1.K", "D1.A", "U1.SW", "U1.PGND"]


def test_a_buck_boost_has_a_loop_on_each_side(tmp_path):
    u = part("U1", (20, 20), (0, 0, "+5V", "VIN", "power_in"), (0, 1, "GND", "PGND", "power_in"), (2, 0, "LX_A", "L1", "output"), (2, 1, "LX_B", "L2", "output"), (4, 0, "VSYS", "VOUT", "power_out"))
    ctx = context(board(tmp_path, [u, coil("L1", (23, 14), "LX_A", "LX_B"), cap("C1", (18, 20), "+5V", "GND"), cap("C2", (26, 20), "VSYS", "GND")]), Setup(roles={"LX_A": "switch_node", "LX_B": "switch_node"}))
    assert {(l.kind, l.cap.ref) for l in L.find_loops(ctx).loops} == {("buck-boost-in", "C1"), ("buck-boost-out", "C2")}


def test_a_sense_resistor_is_in_the_loop(tmp_path):
    u = part("U1", (20, 20), (0, 0, "+12V", "VIN", "power_in"), (0, 1, "SENSE", "ILIM"), (0, 2, "GND", "GND", "power_in"), (4, 0, "BUCK_SW", "SW", "output"))
    items = [u, part("R1", (17, 20.5), (0, 0, "+12V"), (0, 1, "SENSE"), value="20mR", lib="x:R_1206"), cap("C1", (15, 20), "+12V", "GND"),
             part("D1", (24, 22), (0, 0, "BUCK_SW", "K"), (0, 2, "GND", "A")), coil("L1", (28, 18), "BUCK_SW", "+3V3"), cap("C5", (33, 18), "+3V3", "GND")]
    l = only(context(board(tmp_path, items)))
    assert ring(l) == ["C1.1", "R1.1", "R1.2", "U1.ILIM", "U1.SW", "D1.K", "D1.A", "C1.2"]


def test_each_side_of_a_motor_driver_returns_through_its_sense_resistor(tmp_path):
    u = part("U1", (20, 20), (0, 0, "VM", "VS", "power_in"), (0, 1, "SA", "BRA"), (0, 2, "OA1", "OA1", "output"), (0, 3, "OA2", "OA2", "output"),
             (8, 0, "VM", "VS", "power_in"), (8, 1, "SB", "BRB"), (8, 2, "OB1", "OB1", "output"), (8, 3, "OB2", "OB2", "output"), (4, 0, "GND", "GND", "power_in"), value="TMC2209")
    items = [u, *(part(r, at, (0, 0, n), (0, 1, "GND"), value="0.11R", lib="x:R_1206") for r, at, n in (("R1", (17, 21), "SA"), ("R2", (31, 21), "SB"))),
             cap("C1", (18, 19), "GND", "VM", "100nF"), cap("C2", (30, 19), "VM", "GND"), part("J1", (50, 20), *((0, i, n) for i, n in enumerate(("OA1", "OA2", "OB1", "OB2"))))]
    a, b = L.find_loops(context(board(tmp_path, items), ROLES)).loops
    assert (a.kind, a.cap.ref, b.cap.ref) == ("motor", "C1", "C2")
    assert "R1" in {p.footprint for p in a.ring} and "R2" in {p.footprint for p in b.ring} and "U1.GND" not in ring(a)


def test_a_class_d_stage_has_one_loop_per_supply_and_ground_group(tmp_path):
    u = part("U1", (20, 20), (0, 0, "VM", "PVDD", "power_in"), (0, 1, "O1", "OUT1_P", "output"), (0, 2, "GND", "PGND", "power_in"), (0, 6, "GND", "PGND", "power_in"),
             (0, 7, "O2", "OUT1_M", "output"), (0, 8, "VM", "PVDD", "power_in"), (4, 0, "B1", "BST1_P"), value="TAS5805")
    items = [u, coil("L1", (30, 20), "O1", "SPK1"), coil("L2", (30, 28), "O2", "SPK2"), cap("C1", (18, 21), "VM", "GND"), cap("C2", (18, 27), "VM", "GND"), cap("C3", (24, 18), "B1", "O1", "470nF")]
    v = L.find_loops(context(board(tmp_path, items), ROLES)).loops
    assert [(l.kind, l.cap.ref) for l in v] == [("class-d", "C1"), ("class-d", "C2")] and all(len(l.ring) == 4 for l in v)


def test_a_phase_with_a_shunt_has_two_loops(tmp_path):
    items = [*bridge(1, (20, 15), low="SHUNT"), part("R1", (20, 23), (0, 0, "SHUNT"), (0, 1, "GND"), value="5mR", lib="x:R_2512"),
             cap("C1", (18, 17), "VM", "GND"), cap("C2", (22.5, 17), "VM", "SHUNT", "100nF"), part("J1", (50, 20), (0, 0, "PH_SW"))]
    a, b = sorted(L.find_loops(context(board(tmp_path, items), ROLES)).loops, key=lambda l: l.cap.ref)
    assert (a.cap.ref, b.cap.ref, a.owner, b.return_net) == ("C1", "C2", "Q1", "SHUNT")
    assert "R1.1" in ring(a) and "R1.1" not in ring(b)


def test_a_flyback_is_measured_but_not_scored(tmp_path):
    items = [part("T1", (30, 15), (0, 0, "VM", "AA"), (0, 4, "PH_SW", "AB"), (10, 0, "SEC", "SA"), (10, 4, "GND", "SB"), value="FLYBACK", lib="Transformer:EE16"),
             part("Q1", (26, 19), (0, 0, "PH_SW", "D"), (0, 2, "ISNS", "S"), (-1, 1, "GATE", "G")), part("R1", (24, 22), (0, 0, "ISNS"), (0, 1, "GND"), value="0.5R", lib="x:R_1206"),
             part("D1", (43, 14), (0, 0, "SEC", "A"), (2, 0, "+3V3", "K")), cap("C1", (25, 15), "VM", "GND"), cap("C2", (46, 16), "+3V3", "GND")]
    v = {l.kind: l for l in L.find_loops(context(board(tmp_path, items), ROLES)).loops}
    p, s = v["flyback-primary"], v["flyback-secondary"]
    assert (p.cap.ref, s.cap.ref) == ("C1", "C2") and "R1.1" in ring(p) and p.m["length"] > 0 and not p.scored and not p.certain


@pytest.mark.parametrize("chip", [
    part("U1", (20, 20), (0, 0, "+5V", "VIN", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "+3V3", "VOUT", "power_out"), value="AMS1117"),  # a linear regulator
    part("U1", (20, 20), (0, 0, "+5V", "VIN", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "VLOAD", "VOUT", "power_out"), (2, 1, "EN", "ON"), value="TPS22918"),  # a load switch
    part("U1", (20, 20), (0, 0, "+5V", "VCC", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "GH", "HO", "output"), (2, 1, "GL", "LO", "output"), value="IR2104"),  # a gate driver
])
def test_what_is_no_converter_gets_no_loop(tmp_path, chip):
    v = L.find_loops(context(board(tmp_path, [chip, cap("C1", (18, 20), "+5V", "GND"), cap("C2", (24, 20), "+3V3", "GND")])))
    assert not v.loops


# ---- the right capacitor --------------------------------------------------------------------------------


def test_a_small_capacitor_closes_the_loop_and_the_larger_one_is_named(tmp_path):
    items = [*BUCK, cap("C1", (18.5, 20), "+12V", "GND", "100nF"), cap("C2", (14, 20), "+12V", "GND", "22uF"), cap("C3", (18.5, 21), "+12V", "GND", "1nF")]
    l = only(context(board(tmp_path, items)))
    assert (l.cap.ref, l.larger["ref"]) == ("C1", "C2")  # 1 nF is nearer to nothing useful: it cannot carry the edge
    far = only(context(board(tmp_path, [*BUCK, cap("C1", (18.5, 20), "+12V", "GND", "100nF"), cap("C2", (5, 20), "+12V", "GND", "22uF")], "f")))
    assert any("only capacitor within 10 mm" in n and "C2" in n for n in far.notes)


def test_another_chips_capacitor_and_the_bootstrap_are_not_taken(tmp_path):
    items = [*BUCK, part("U2", (28, 20), (0, 0, "+12V", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in")), cap("C2", (27, 20), "+12V", "GND"), cap("C7", (20, 18.5), "BST", "BUCK_SW", "100nF")]
    l = only(context(board(tmp_path, items)))
    assert l.missing == "input" and l.nearest[1].ref == "C2" and l.nearest[3] == "U2"


def test_a_standby_pin_on_a_supply_is_no_supply_pin(tmp_path):
    u = part("U1", (20, 20), (0, 0, "+12V", "VS", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "+3V3", "STDBY", "power_in"), value="TMC2209")
    ctx = context(board(tmp_path, [u, cap("C1", (18.5, 20), "+12V", "GND")]))
    assert [p.pinfunction for p in L._supply_pads(ctx, L.Finder(ctx).part("U1"))] == ["VS"]


def test_only_an_electrolytic_nearby_is_a_finding(tmp_path):
    bulk = part("C1", (18, 20), (-0.5, 0, "+12V"), (0.5, 0, "GND"), value="100uF", lib="Capacitor_SMD:CP_Elec_6.3x7.7")
    ctx = context(board(tmp_path, [*BUCK, bulk]))
    f, = L.check_hot_loop(ctx)
    assert "only an electrolytic" in f.title and f.metric_name.startswith("pin to") and "keep C1" in f.fix
    L.refresh(ctx, L.confirm(ctx, [], f.extra["loop_id"]))
    assert L.check_hot_loop(ctx)[0].title == f.title  # and your yes to the loop does not hide it


# ---- bridges: the capacitor's distance needs no confirmation -----------------------------------------------


def bridge_finding(tmp_path, *caps, phases=1, name="b"):
    items = [x for i in range(phases) for x in bridge(2 * i + 1, (15 + 8 * i, 15), f"PH{i + 1 if i else ''}_SW")]
    items += [part("J1", (55, 30), *((0, i, f"PH{i + 1 if i else ''}_SW") for i in range(phases)))]
    ctx = context(board(tmp_path, [*items, *caps], name), ROLES)
    return L.check_hot_loop(ctx)


def test_a_bridge_with_a_ceramic_beside_it_is_silent(tmp_path):
    assert not bridge_finding(tmp_path, cap("C1", (11.5, 15), "GND", "VM", "100nF"))


def test_a_bridge_whose_ceramic_is_12_mm_away_is_reported(tmp_path):
    f, = bridge_finding(tmp_path, cap("C1", (15, 3), "VM", "GND", "100nF"))
    assert f.metric_name == "pin to input capacitor" and 11 < f.metric_value < 13 and f.severity >= L.FAR_SEVERITY
    assert f.extra["loop"] == "capacitor" and "confirm" not in f.explanation.lower()


def test_a_bridge_with_only_a_distant_electrolytic_says_so(tmp_path):
    f, = bridge_finding(tmp_path, part("C1", (50.6, 15), (0, 0, "VM"), (5, 0, "GND"), value="470uF", lib="Capacitor_THT:CP_Radial_D10.0mm"))
    assert f.metric_value == pytest.approx(35, abs=1) and "electrolytic" in f.explanation


def test_three_phases_without_a_capacitor_are_one_finding(tmp_path):
    f, = bridge_finding(tmp_path, phases=3)
    assert {"Q1", "Q3", "Q5"} <= set(f.refs) and f.title.startswith("Q1, Q3, Q5 switch with no input capacitor")


def test_long_loops_of_three_phases_take_one_place_and_stay_separate_loops(tmp_path):
    items = [x for i in range(3) for x in bridge(2 * i + 1, (15 + 12 * i, 15), f"PH{i + 1 if i else ''}_SW")]
    items += [cap(f"C{i + 1}", (15 + 12 * i, 8 - i), "VM", "GND", "1uF") for i in range(3)] + [part("J1", (55, 30), *((0, i, f"PH{i + 1 if i else ''}_SW") for i in range(3)))]
    ctx, r = analyse(board(tmp_path, items, gaps=[1.4, 0.05, 0.05]), ROLES)
    fs = [f for f in r["findings"] if f["check"] == "hot_loop"]
    row, = [f for f in fs if not f["merged_into"]]
    assert len(fs) == 3 and row["metric_name"] == "hot-loop length" and row["metric_value"] == max(f["metric_value"] for f in fs)
    assert all(q in row["group"]["title"] for q in ("Q1", "Q3", "Q5")) and len({f["extra"]["loop_id"] for f in fs}) == 3
    # a buck of separate transistors on the same supply is another circuit
    more = [*bridge(7, (50, 12), "BUCK_SW"), coil("L1", (50, 25), "BUCK_SW", "+3V3"), cap("C9", (50, 5), "VM", "GND", "1uF"), cap("C10", (54, 25), "+3V3", "GND")]
    _, r = analyse(board(tmp_path, [*items, *more], "more", gaps=[1.4, 0.05, 0.05]), ROLES)
    assert len([f for f in r["findings"] if f["check"] == "hot_loop" and not f["merged_into"]]) == 2


# ---- measuring and judging -----------------------------------------------------------------------------------


def test_the_ranking_formulas_match_the_rule_card():
    for h, per in ((0.12, 0.06), (0.2, 0.10), (0.5, 0.19), (1.5, 0.37)):
        assert L.per_mm(h) == pytest.approx(per, abs=0.006)
    assert L.without_plane(20, 25) == pytest.approx(7.0, abs=0.2) and L.without_plane(40, 100) == pytest.approx(19.6, abs=0.8)


def wide(tmp_path, name, **kw):
    return only(ctx := context(board(tmp_path, [*BUCK, cap("C1", (14, 28), "+12V", "GND")], name, **kw))), ctx


def test_the_same_loop_is_worse_higher_above_its_plane(tmp_path):
    (a, ca), (b, cb) = wide(tmp_path, "a"), wide(tmp_path, "b", gaps=[1.4, 0.05, 0.05])
    assert a.m["length"] == b.m["length"] and (a.m["height"], b.m["height"]) == (0.1, 1.4)
    assert L.judge(ca, a)["severity"] == 0 < L.judge(cb, b)["severity"] and L.judge(cb, b)["metric"] == "hot-loop length"


def test_with_a_gap_under_the_loop_only_its_area_counts_and_severity_is_held(tmp_path):
    slot = {"In1.Cu": [("GND", [(1, 1, 12, 39), (40, 1, 59, 39)])]}
    items = [*BUCK, part("C1", (21, 25.5), (0, 0, "+12V"), (14, 0, "GND"), value="10uF", lib="x:C_1210")]
    ctx = context(board(tmp_path, items, planes=slot))
    l = only(ctx)
    j = L.judge(ctx, l)
    assert l.m["basis"] == "area" and "covers" in l.m["why"] and l.m["area"] > L.LOOP_AREA_WARN_MM2
    assert j["metric"] == "hot-loop area" and 0.35 <= j["severity"] <= L.UNSURE_CAP and j["caps"]


def test_a_missing_input_capacitor_ranks_above_a_large_switch_node(tmp_path):
    planes = {**SOLID, "F.Cu": [("BUCK_SW", [(22, 19.5, 40, 38)])]}
    _, r = analyse(board(tmp_path, [*BUCK, ("seg", "F.Cu", "BUCK_SW", (22, 20), (28.5, 12))], planes=planes))
    checks = [f["check"] for f in r["findings"] if f["check"] in ("hot_loop", "switch_node")]
    assert "switch_node" in checks and checks[0] == "hot_loop"


def test_no_inductance_is_ever_printed(tmp_path):
    ctx = context(board(tmp_path, [*BUCK, cap("C1", (18.5, 26), "+12V", "GND")], gaps=[1.4, 0.05, 0.05]))
    text = json.dumps([L.loop_view(ctx), [f.to_dict() if hasattr(f, "to_dict") else str(vars(f)) for f in L.check_hot_loop(ctx)]], default=str)
    assert not re.search(r"\bnH\b|inductance of", text) and '"score"' not in text


# ---- your word on it -------------------------------------------------------------------------------------------


TWO = [*BUCK, cap("C1", (18.5, 20), "+12V", "GND"), cap("C2", (18.5, 23), "+12V", "GND")]


def saved(items):
    return L.load_loops(json.loads(json.dumps(L.dump_loops(items))))


def again(path, items):
    ctx = build_context(load_board(path), Setup())[0]
    ctx.user_loops = saved(items)
    return ctx


def test_swapping_the_capacitor_is_one_step(tmp_path):
    p = board(tmp_path, TWO)
    ctx = context(p)
    l = only(ctx)
    opts = next(a for a in L.alternatives(ctx, l.id) if a["ref"] == "C1")["options"]
    assert opts[0]["ref"] == "C2" and opts[0]["mm"] == pytest.approx(3.0, abs=0.1)
    items = L.correct(ctx, [], l.id, L.swapped(ctx, l.id, "C1", "C2"))
    now = only(again(p, items))
    assert (now.state, now.cap.ref, now.certain, now.look) == ("corrected", "C2", True, []) and "C1.1" in now.tool_reads
    with pytest.raises(ValueError, match="C5 has no pad on"):
        L.swapped(ctx, l.id, "C1", "C5")


def test_a_broken_step_is_named_with_the_reason(tmp_path):
    ctx = context(board(tmp_path, TWO))
    good = L._refs(only(ctx).ring)
    assert L.validate(ctx, good, "GND")["ok"]
    v = L.validate(ctx, [good[0], good[1], {"ref": "L1", "pin": "2"}, good[3]])
    assert v["errors"][0]["step"] == 2 and "share no net" in v["errors"][0]["why"] and not v["ok"]
    assert "no part X9" in L.validate(ctx, [{"ref": "X9", "pin": "1"}])["errors"][0]["why"]
    assert L.validate(ctx, good[:2], whole=False)["ok"] and not L.validate(ctx, good[:2])["ok"]
    assert not L.validate(ctx, [])["ok"]
    with pytest.raises(ValueError, match="step 3"):
        L.correct(ctx, [], only(ctx).id, [good[0], good[1], {"ref": "L1", "pin": "2"}, good[3]])


def test_a_loop_can_be_drawn_where_none_was_found(tmp_path):
    u = part("U1", (20, 20), (0, 0, "+12V", "A"), (0, 1, "GND", "B"), value="MYSTERY")
    p = board(tmp_path, [u, cap("C1", (18.5, 20), "+12V", "GND")])
    ctx = context(p)
    assert not L.find_loops(ctx).loops
    items, lid = L.draw(ctx, [], [{"ref": "C1", "pin": "1"}, {"ref": "U1", "pin": "1"}, {"ref": "U1", "pin": "2"}, {"ref": "C1", "pin": "2"}])
    l = only(again(p, items))
    assert (l.id, l.state, l.owner, l.cap.ref, l.return_net) == (lid, "drawn", "U1", "C1", "GND") and l.m["length"] > 0


def test_a_rejected_loop_is_not_proposed_again_until_you_forget_it(tmp_path):
    p = board(tmp_path, BUCK)
    ctx = context(p)
    l = only(ctx)
    items = L.reject(ctx, [], l.id)
    later = again(p, items)
    view = L.loop_view(later)
    assert not view["loops"] and view["rejected"][0]["id"] == l.id and not L.check_hot_loop(later)
    assert L.refresh(later, L.forget(items, l.id))["loops"][0]["state"] == "proposed"


def confirmed(tmp_path, name="b"):
    p = board(tmp_path, TWO, name)
    ctx = context(p)
    return p, L.confirm(ctx, [], only(ctx).id)


def edited(p, change):
    q = p.with_name("e.kicad_pcb")
    text = change(p.read_text())
    assert text != p.read_text()
    q.write_text(text)
    return q


@pytest.mark.parametrize("change", [
    lambda t: t.replace('"C1"', '"C41"').replace('"U1"', '"U7"'),  # renumbered
    lambda t: t.replace('"+12V"', '"VSUPPLY"').replace('"GND"', '"0V_GND"'),  # nets renamed
    lambda t: t.replace("(at 18.5 20)", "(at 17 20)"),  # a part moved
    lambda t: re.sub(r'(\(property "Value" "10uF")', r'(descr "saved again")\n    \1', t),  # another writer
])
def test_a_confirmed_loop_survives(tmp_path, change):
    p, items = confirmed(tmp_path)
    l, = [x for x in L.find_loops(again(edited(p, change), items)).loops]
    assert (l.id, l.state, l.look, l.certain) == (items[0]["id"], "confirmed", [], True)


@pytest.mark.parametrize("change, says", [
    (lambda t: re.sub(r'  \(footprint "x:C_0805"[^\n]*\(at 18.5 20\)\n.*?(?=\n  \()', "", t, count=1, flags=re.S), "C1 is no longer on the board"),
    (lambda t: re.sub(r'(\(at 18.5 20\).*?)\(net \d+ "\+12V"\)', r'\1(net 3 "+5V")', t, count=1, flags=re.S), "C1.1 moved from +12V to +5V"),
])
def test_a_changed_loop_needs_another_look_and_says_why(tmp_path, change, says):
    p, items = confirmed(tmp_path)
    ctx = again(edited(p, change), items)
    l = only(ctx)
    d = L.to_dict(ctx, l)
    assert d["state"] == "needs_look" and d["user_state"] == "confirmed" and says in d["look"] and not l.certain
    L.check_hot_loop(ctx)  # nothing to measure is no crash
    if not l.ring:
        with pytest.raises(ValueError, match="Correct it instead"):
            L.confirm(ctx, items, l.id)
        assert d["reported"] is None


def test_a_confirmed_missing_capacitor_that_was_added_needs_another_look(tmp_path):
    ctx = context(board(tmp_path, BUCK))
    items = L.confirm(ctx, [], only(ctx).id)
    l = only(again(board(tmp_path, [*BUCK, cap("C1", (18.5, 20), "+12V", "GND")], "n"), items))
    assert l.look == ["C1 now closes this loop"] and not l.missing


def unfit(text, ref="C1"):
    i = text.index(f'(property "Reference" "{ref}"')
    return text[:i] + "(attr smd dnp)\n    " + text[i:]


def test_a_part_that_was_not_fitted_when_you_answered_is_no_change(tmp_path):
    p = board(tmp_path, TWO)
    q = edited(p, unfit)
    ctx = context(q)
    assert only(ctx).cap.ref == "C2"  # the tool does not count on it
    good = [{"ref": "C1", "pin": "1"}, {"ref": "U1", "pin": "1"}, {"ref": "U1", "pin": "2"}, {"ref": "C1", "pin": "2"}]
    items, lid = L.draw(ctx, [], good)
    l = next(l for l in L.find_loops(again(q, items)).loops if l.id == lid)
    assert (l.state, l.look, l.certain) == ("drawn", [], True)
    back = next(l for l in L.find_loops(again(p, items)).loops if l.id == lid)
    assert back.look == ["C1 is now marked as fitted"]


def test_a_part_taken_off_since_is_a_change_until_you_confirm(tmp_path):
    p, items = confirmed(tmp_path)
    q = edited(p, unfit)
    ctx = again(q, items)
    l, = [l for l in L.find_loops(ctx).loops if l.state == "confirmed"]
    assert l.look == ["C1 is now marked as not fitted"] and not l.certain
    items = L.confirm(ctx, ctx.user_loops, l.id)
    l, = [l for l in L.find_loops(again(q, items)).loops if l.state == "confirmed"]
    assert l.look == [] and l.certain


def test_an_answer_from_before_the_fitted_state_was_stored_still_loads(tmp_path):
    p, items = confirmed(tmp_path)
    old = [{**i, "steps": [{k: v for k, v in s.items() if k != "fitted"} for s in i["steps"]]} for i in items]
    for path in (p, edited(p, unfit)):
        l, = [l for l in L.find_loops(again(path, old)).loops if l.state == "confirmed"]
        assert l.look == []


def test_answers_in_the_setup_reach_the_check(tmp_path):
    p = board(tmp_path, BUCK)
    ctx = context(p)
    s = Setup()
    s.loops = L.dump_loops(L.confirm(ctx, [], only(ctx).id))
    f, = [f for f in analyse(p, s)[1]["findings"] if f["check"] == "hot_loop"]
    assert f["extra"]["loop_state"] == "confirmed" and "Please confirm" not in f["explanation"]


def test_bad_setup_data_is_left_out():
    ok = {"id": "a", "state": "confirmed", "owner": {"ref": "U1"}, "steps": [{"ref": "C1", "pin": "1", "net": "GND"}]}
    for bad in (None, [], {"schema": 2, "items": [ok]}, {"schema": 1, "items": "x"}, {"schema": 1, "items": [None, {**ok, "state": "maybe"}, {**ok, "steps": []}, {**ok, "owner": 3}, {**ok, "steps": [{"ref": 1}]}]}):
        assert L.load_loops(bad) == []
    assert L.load_loops(L.dump_loops([ok])) == [ok]


# ---- moving a part ------------------------------------------------------------------------------------------------


def moved_file(p, uuid, dx, dy, turn, name="m"):
    """The board file with one footprint moved, as KiCad writes it: pad angles are absolute."""
    text = p.read_text()
    i = text.index(f'(uuid "{uuid}")')
    a = text.rindex("(footprint ", 0, i)
    b = next((m.start() for m in re.finditer(r"\n  \(", text) if m.start() > i), len(text))
    block = text[a:b]

    def at(m, move):
        x, y, r = float(m[1]), float(m[2]), float(m[3] or 0)
        return f"(at {x + dx * move:.4f} {y + dy * move:.4f} {(r + turn) % 360:g})"

    pat = r"\(at (-?[\d.]+) (-?[\d.]+)(?: (-?[\d.]+))?\)"
    head, *pads = re.split(r"(?=\(pad )", block)
    block = re.sub(pat, lambda m: at(m, 1), head, count=1) + "".join(re.sub(pat, lambda m: at(m, 0), s, count=1) for s in pads)
    q = p.with_name(f"{name}.kicad_pcb")
    q.write_text(text[:a] + block + text[b:])
    return q


@pytest.mark.parametrize("turn", [0, 90, 180, 270])
def test_a_recomputed_move_equals_the_saved_board(tmp_path, turn):
    p = board(tmp_path, TWO)
    before = hashlib.sha1(p.read_bytes()).hexdigest()
    ctx = context(p)
    l = only(ctx)
    shown = copy.deepcopy(L.to_dict(ctx, l))
    r = L.recompute(ctx, l.id, [{"ref": "C1", "dx": -1.5, "dy": 0.5, "turn": turn}])
    real = L.to_dict(c2 := context(moved_file(p, l.cap.uuid, -1.5, 0.5, turn)), only(c2))
    assert r["cap"] == real["cap"] and r["measured"]["length"] == pytest.approx(real["measured"]["length"], abs=0.02) and r["measured"]["area"] == pytest.approx(real["measured"]["area"], abs=0.02)
    assert [s["at"] for s in r["steps"]] == [pytest.approx(s["at"], abs=0.01) for s in real["steps"]]
    assert L.to_dict(ctx, l) == shown and hashlib.sha1(p.read_bytes()).hexdigest() == before


def test_a_path_that_crosses_itself_takes_the_area_of_its_hull():
    square, bow_tie = [(0, 0), (4, 0), (4, 4), (0, 4)], [(0, 0), (4, 4), (4, 0), (0, 4)]
    assert L.ring_area(square) == L.ring_area(bow_tie) == 16 and L.crosses(bow_tie) and not L.crosses(square)
    assert L.ring_area([(0, 0), (4, 0), (2, 0)]) == 0


@pytest.mark.parametrize("gaps", [None, [1.4, 0.05, 0.05]])
@pytest.mark.parametrize("slot", [False, True])
def test_a_longer_crossing_path_is_never_an_improvement(tmp_path, gaps, slot):
    planes = {"In1.Cu": [("GND", [(1, 1, 12, 39), (40, 1, 59, 39)])]} if slot else SOLID  # judged by area, or by height
    p = board(tmp_path, [*BUCK, cap("C1", (18, 20.5), "GND", "+12V")], gaps=gaps, planes=planes)
    ctx = context(p)
    l = only(ctx)
    L.refresh(ctx, L.confirm(ctx, [], l.id))
    l, seen, grid = only(ctx), 0, [i / 2 for i in range(-12, 13)]
    for turn in (0, 90, 180, 270):
        for dx in grid:
            for dy in grid:
                r = L.recompute(ctx, l.id, [{"ref": "C1", "dx": dx, "dy": dy, "turn": turn}])
                if r["measured"]["area_of"] == "hull" and r["measured"]["length"] > l.m["length"] + 0.05:
                    seen += 1
                    assert r["change"]["verdict"] in ("worse", "mixed")
    assert seen > 50
    a, b = (L.recompute(ctx, l.id, [{"ref": "C1", "turn": t}])["measured"] for t in (90, 270))  # one spot, both ways round
    (plain, _), (crossed, turn) = sorted(((a, 90), (b, 270)), key=lambda m: m[0]["area_of"] == "hull")
    assert (plain["area_of"], crossed["area_of"]) == ("path", "hull")
    assert crossed["length"] > plain["length"] and crossed["area"] >= plain["area"]
    saved = only(context(moved_file(p, l.cap.uuid, 0, 0, turn)))
    assert (saved.m["area"], saved.m["area_of"]) == (crossed["area"], "hull")  # one definition for both


def test_overlaps_are_named_and_unknown_parts_refused(tmp_path):
    ctx = context(board(tmp_path, TWO))
    l = only(ctx)
    assert L.recompute(ctx, l.id, [{"ref": "C1", "dy": 3}])["overlaps"] == ["C2"]
    with pytest.raises(ValueError, match="X9"):
        L.recompute(ctx, l.id, [{"ref": "X9"}])
    with pytest.raises(KeyError):
        L.recompute(ctx, "nope", [])


def test_recompute_is_quick_and_needs_no_routing(tmp_path):
    many = [cap(f"C{100 + i}", (5 + i % 25 * 2, 30 + i // 25 * 2), "+3V3", "GND") for i in range(100)]
    ctx = context(board(tmp_path, [*TWO, *many]))
    l = only(ctx)
    took = []
    for i in range(5):
        t = time.process_time()
        L.recompute(ctx, l.id, [{"ref": "C1", "dx": -0.1 * i}])
        took.append(time.process_time() - t)
    assert not ctx.board.tracks and min(took) < 0.05


def test_an_offered_move_delivers_its_number(tmp_path):
    p = board(tmp_path, [*BUCK, cap("C1", (14, 28), "+12V", "GND")], gaps=[1.4, 0.05, 0.05])
    ctx = context(p)
    L.refresh(ctx, L.confirm(ctx, [], only(ctx).id))  # a loop this long is asked about first, and gets its move once confirmed
    f, = L.check_hot_loop(ctx)
    mv = f.extra["move"]
    q = moved_file(p, only(ctx).cap.uuid, mv["dx"], mv["dy"], mv["turn"])
    after = only(c2 := context(q))
    key = {"hot-loop length": "length", "hot-loop area": "area"}.get(mv["metric"], "cap_mm")
    assert after.m[key] == pytest.approx(mv["after"], abs=0.06) and mv["after"] < mv["before"] == f.metric_value
    assert mv["clears"] == (L.judge(c2, after)["severity"] == 0) and not L._overlaps(L.Finder(c2), after.cap)


def test_a_capacitor_that_serves_another_chip_is_not_moved(tmp_path):
    u2 = part("U2", (14, 25.5), (0, 0, "+12V", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"))
    f, = L.check_hot_loop(context(board(tmp_path, [*BUCK, u2, cap("C1", (16, 24), "+12V", "GND")], gaps=[1.4, 0.05, 0.05])))
    assert "move" not in f.extra and "Move C1" not in f.fix


def test_nothing_is_offered_for_a_loop_the_tool_is_unsure_of(tmp_path):
    items = [*BUCK, cap("C1", (14, 28), "+12V", "GND"), part("D1", (34, 20), (0, 0, "BUCK_SW", "K"), (0, 6, "GND", "A"))]
    ctx = context(board(tmp_path, items, gaps=[1.4, 0.05, 0.05]))
    f, = L.check_hot_loop(ctx)
    assert "move" not in f.extra and f.severity <= L.UNSURE_CAP and f.fix.startswith("Confirm the path, correct it") and f.extra["loop"] == "question"
    items = L.confirm(ctx, [], f.extra["loop_id"])
    L.refresh(ctx, items)
    f, = L.check_hot_loop(ctx)
    assert f.extra["loop"] == "confirmed" and f.severity > L.UNSURE_CAP and "Confirm" not in f.fix
