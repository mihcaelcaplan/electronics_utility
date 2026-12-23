"""One next step for every loop over its limit, and what is handed over for a new capacitor."""

from dataclasses import replace
from math import dist

import pytest
import shapely
from shapely.geometry import LineString, Point

from emc_advisor import isolation
from emc_advisor import loops as L
from emc_advisor.barrier import KEEP_MM

from .test_loop_question import through
from .test_loops import BUCK, board
from .test_loops_general import nfet
from .test_loops_round4 import FAR, booster, electro, rails
from .test_rules import cap, coil, context, part


def yes(path, ctx=None):
    """The board with its first loop confirmed."""
    first = ctx or context(path)
    l = L.find_loops(first).loops[0]
    again = context(path)
    again.user_loops = L.confirm(first, [], l.id)
    return again, L.find_loops(again).loops[0]


def bridge(*more, at=30):
    return [nfet("Q1", (at, 14), "+24V", "GH", "PH_A"), nfet("Q2", (at, 18), "PH_A", "GL", "GND"), coil("L1", (at + 8, 16), "PH_A", "OUT"), *more]


def block(ref, x0, y0, x1, y1):
    """A part that covers a field: a pad without a net in each corner."""
    return part(ref, (x0, y0), (0, 0, ""), (x1 - x0, 0, ""), (0, y1 - y0, ""), (x1 - x0, y1 - y0, ""), lib="x:Module")


def walls(left=28.8, start=14):
    """Parts all round the two transistors; the wall on the capacitor's side goes from ``start`` to ``left``."""
    return [block("U21", 14, 2, 46, 13), block("U22", 14, 21, 46, 32), block("U23", start, 13.5, left, 20.5), block("U24", 32.6, 13.5, 35.6, 20.5), block("U25", 40.4, 13.5, 46, 20.5),
            block("U26", 36.2, 13.5, 39.8, 15.2), block("U27", 36.2, 16.8, 39.8, 20.5)]


FAR_CAP = cap("C3", (5, 34), "+24V", "GND")


def test_a_missing_capacitor_is_offered_only_after_a_yes(tmp_path):
    path = board(tmp_path, bridge(FAR_CAP))
    ctx = context(path)
    l, = L.find_loops(ctx).loops
    step, need = L.next_step(ctx, l), L.capacitor_need(ctx, l)
    assert step["kind"] == "add_capacitor" and step["confirm_first"] and "confirm this loop first" in step["notes"]
    assert not need["possible"] and need["reason"]["code"] == "not_confirmed"
    ctx, l = yes(path)
    step, need = L.next_step(ctx, l), L.capacitor_need(ctx, l.id)
    assert step["kind"] == "add_capacitor" and not step["confirm_first"] and step["need"] is need and need["possible"] and need["reason"] is None
    assert (need["supply"], need["return"], need["near"]["supply"]["ref"], need["near"]["return"]["ref"]) == ("+24V", "GND", "Q1", "Q2")
    assert need["volts"]["value"] == 24 and need["min_farads"] == L.SMALL_CAP_F and need["estimate"] is None and need["best"]["length"] <= need["target"]["length"] < need["today"]["length"] and need["today"]["cap"] == "C3"


def test_the_step_promises_no_room_and_no_less_than_the_ideal_spot(tmp_path):
    """Parts all round the transistors change nothing: whether there is room only the search for a place says."""
    lengths = []
    for name, more in (("free", []), ("full", walls())):
        ctx, l = yes(board(tmp_path, bridge(FAR_CAP, *more), name=name))
        step = L.next_step(ctx, l)
        best, today = step["need"]["best"]["length"], step["need"]["today"]["length"]
        assert step["kind"] == "add_capacitor" and f"Loop today {today:.0f} mm through C3" in step["text"] and f"at best about {best:.0f} mm" in step["text"]
        assert "room" not in step["text"] and "no free place" not in step["text"] and step["text"].count(". ") == 1
        lengths.append(best)
    assert lengths[0] == lengths[1]
    for x, y in ((27, 16), (30, 16), (27.5, 15)):  # no real place does better
        l, = L.find_loops(context(board(tmp_path, bridge(FAR_CAP, cap("C9", (x, y), "+24V", "GND")), name="real"))).loops
        assert l.cap.ref == "C9" and l.m["length"] >= lengths[0] - 0.3


def test_an_honest_no_gives_the_measured_reason(tmp_path):
    """The two transistors are far apart: no capacitor makes that way short."""
    items = [nfet("Q1", (8, 14), "+24V", "GH", "PH_A"), nfet("Q2", (50, 14), "PH_A", "GL", "GND"), coil("L1", (29, 24), "PH_A", "OUT"), cap("C1", (20, 10), "+24V", "GND")]
    ctx, l = yes(board(tmp_path, items))
    step = L.next_step(ctx, l)
    assert step["kind"] == "none" and step["why"]["code"] == "too_little" and " from +24V to GND " in step["text"]
    n = step["why"]["numbers"]
    assert n["with_capacitor"] > 0.8 * n["length"] and {n["from"], n["to"]} == {"Q1.S", "Q2.D"} and f"{n['longest_leg']:.0f} mm" in " ".join(step["notes"]) and step["text"].count(". ") == 0


def test_nothing_is_offered_across_a_possible_gap(tmp_path, monkeypatch):
    path = board(tmp_path, bridge(FAR_CAP))
    for ok, kind in ((True, "add_capacitor"), (False, "none")):
        monkeypatch.setattr(isolation, "may_join", lambda c, a, b, ok=ok: None if ok else {"code": "gap", "text": "x"})
        monkeypatch.setattr(isolation, "_others", lambda c, a, b: ([], []))
        ctx, l = yes(path)
        ctx.isolation = replace(ctx.isolation, status="possible")
        step, need = L.next_step(ctx, l), L.capacitor_need(ctx, l)
        assert step["kind"] == kind and need["possible"] == ok and need["gap"] and (ok or need["reason"]["code"] == "isolation" and need["best"] is None)


def test_an_unsure_loop_shows_no_place_and_no_move(tmp_path):
    items = [part("T1", (30, 15), (0, 0, "VM", "AA"), (0, 4, "DR", "AB"), (8, 0, "S1"), (8, 4, "S2"), value="TRAFO", lib="Transformer:EE16"), nfet("Q1", (24, 19), "DR", "G", "GND"), cap("C1", (2, 36), "VM", "GND")]
    ctx = context(board(tmp_path, items))
    l, = L.find_loops(ctx).loops
    step = L.next_step(ctx, l)
    assert not l.certain and step["confirm_first"] and step["move"] is None and step["need"] is None and step["text"].startswith("Confirm or correct this loop first.")


def lone(*more, x=20):
    """A capacitor too far to one side, and room for it next to the pins."""
    return bridge(cap("C1", (x, 16), "+24V", "GND"), *more)


def test_a_place_with_something_in_the_way_is_no_step(tmp_path):
    """The only gap next to the transistors is free, or holds small resistors of another circuit: then the next best kind of step comes."""
    def look(name, *more):
        ctx = context(board(tmp_path, bridge(cap("C1", (20.4, 16), "+24V", "GND"), *walls(26.4, 22.4), block("U28", 29.4, 16.1, 31.8, 17.4), *more), name=name))
        l, = L.find_loops(ctx).loops
        step = L.next_step(ctx, l)
        return L.better_place(ctx, l, [l], True)[0], step

    free, _ = look("free")
    held, step = look("held", *[part(f"R{i}", (26.8, y), (0, 0, "A1"), (1.8, 1.8, "A2"), value="10k", lib="x:R_0805") for i, y in ((7, 13.8), (8, 16.1), (9, 18.4))])
    assert free and free["dx"] > 5 and held is None and (step is None or step["kind"] in ("add_capacitor", "none") and step["blockers"] == [])


def test_a_moved_pad_has_to_reach_its_own_net(tmp_path):
    """The better place lies inside a pour of the supply, and a trace of a signal cuts it off from ground on this layer. With a ground
    plane below a via leads out; without one the part may only go where its ground pad still gets to ground."""
    out = {}
    for name, inner in (("plane", {"In1.Cu": [("GND", [(1, 1, 59, 39)])]}), ("none", {})):
        ctx = context(board(tmp_path, lone(("seg", "F.Cu", "SDA", (2, 17.4), (58, 17.4)), ("via", "GND", (29, 19.5)), x=21), name=name, planes={"F.Cu": [("+24V", [(22, 4, 34, 17)])]} | inner))
        l, = L.find_loops(ctx).loops
        mv, _ = L.better_place(ctx, l, [l], True)
        out[name] = mv and next(p for p in L.moved(L.Finder(ctx).part("C1"), mv["dx"], mv["dy"], mv["turn"]).pads if p.net == "GND").center[1]
    assert out["plane"] < 17.4 and (out["none"] is None or out["none"] > 17.4)


def test_too_little_charge_is_not_cured_by_a_move_and_stays_after_a_yes(tmp_path):
    path = board(tmp_path, booster(FAR))
    ctx = context(path)
    l, = L.find_loops(ctx).loops
    assert L.better_place(ctx, l, [l])[0] is None
    ctx, l = yes(path)
    step = L.next_step(ctx, l)
    assert l.reserve and step["kind"] == "add_capacitor" and step["need"]["min_farads"] == L.SMALL_CAP_F and step["need"]["target"]["length"] is None


def test_a_new_capacitor_goes_into_a_confirmed_loop(tmp_path):
    path = board(tmp_path, bridge(FAR_CAP))
    first = context(path)
    items = L.confirm(first, [], L.find_loops(first).loops[0].id, "seen")
    after = context(board(tmp_path, bridge(FAR_CAP, cap("C9", (26, 16), "+24V", "GND"), cap("C8", (26, 20), "+5V", "GND")), name="after"))
    after.user_loops = items
    l = L.find_loops(after).loops[0]
    new = L.with_capacitor(after, items, l.id, "C9")
    assert new[0]["id"] == items[0]["id"] and new[0]["note"] == "seen" and new[0]["state"] == "corrected" and {s["ref"] for s in new[0]["steps"]} == {"C9", "Q1", "Q2"}
    for ref, why in (("C8", "does not join"), ("Q1", "no capacitor"), ("C77", "no capacitor")):
        with pytest.raises(ValueError, match=why):
            L.with_capacitor(after, items, l.id, ref)
    fresh = context(path)
    with pytest.raises(ValueError, match="not confirmed"):
        L.with_capacitor(fresh, [], L.find_loops(fresh).loops[0].id, "C3")


def test_no_capacitor_anywhere_still_has_a_way(tmp_path):
    ctx, l = yes(board(tmp_path, rails(caps="none")))
    need = L.capacitor_need(ctx, l)
    assert l.missing and not l.ring and [p.footprint for p in L.way_of(l)] == ["Q1", "Q1", "Q2", "Q2"] and need["possible"] and need["today"] is None
    assert (need["supply"], need["return"], need["volts"]["value"]) == ("+30V", "-30V", 60)


def test_the_finding_carries_the_same_single_step(tmp_path):
    ctx = context(board(tmp_path, bridge(FAR_CAP)))
    f, = L.check_hot_loop(ctx)
    l, = L.find_loops(ctx).loops
    assert f.extra["step"] is L.next_step(ctx, l) and f.extra["step_loops"] == [l.id] and "Add an input capacitor" in f.fix
    near = context(board(tmp_path, bridge(cap("C1", (27, 16), "+24V", "GND")), name="near"))
    assert L.next_step(near, L.find_loops(near).loops[0]) is None


# ---- the path itself ---------------------------------------------------------------------------------------------


def test_of_parallel_transistors_the_pair_with_the_shortest_way_round_is_drawn(tmp_path):
    def b(*more):
        return [nfet("Q1", (30, 14), "VM", "GH", "PH_A"), nfet("Q2", (30, 18), "PH_A", "GL", "GND"), nfet("Q3", (20, 12), "VM", "GH", "PH_A"), coil("L1", (38, 16), "PH_A", "OUT"), *more]

    far, = L.find_loops(context(board(tmp_path, b(electro("C1", (6, 14), "VM", "GND")), name="far"))).loops
    alone, = L.find_loops(context(board(tmp_path, [x for x in b(electro("C1", (6, 14), "VM", "GND")) if x[1] != "Q3"], name="alone"))).loops
    near, = L.find_loops(context(board(tmp_path, b(cap("C1", (27, 16), "VM", "GND")), name="near"))).loops
    assert far.missing and through(far) in (["C1", "Q3", "Q2"], ["C1", "Q1", "Q2"]) and far.m["length"] <= alone.m["length"] + 1e-6
    assert far.id == near.id == alone.id and through(near) == ["C1", "Q1", "Q2"]


def test_a_capacitor_that_serves_another_chip_still_shows_todays_way(tmp_path):
    t = part("T1", (30, 15), (0, 0, "VM", "AA"), (0, 4, "DR", "AB"), (8, 0, "S1"), (8, 4, "S2"), value="TRAFO", lib="Transformer:EE16")
    u = part("U2", (4, 33), (0, 0, "VM", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (3, 0, "A", "IN"), (3, 1, "B", "OUT"), lib="x:QFN")
    l, = L.find_loops(context(board(tmp_path, [t, nfet("Q1", (24, 19), "DR", "G", "GND"), u, cap("C4", (4, 35), "VM", "GND")]))).loops
    assert l.missing and l.nearest[3] == "U2" and through(l) == ["C4", "T1", "Q1"] and l.m["length"] > 50


# ---- what a new capacitor has to be, and where it may not go ----------------------------------------------------------


def step_of(tmp_path, items, name="b", **kw):
    """(the step of a confirmed loop, the loop, its board)."""
    ctx, l = yes(board(tmp_path, items, name=name, **kw))
    return L.next_step(ctx, l), l, ctx


def powered(net, *more):
    return [nfet("Q1", (30, 14), net, "GH", "PH_A"), nfet("Q2", (30, 18), "PH_A", "GL", "GND"), coil("L1", (38, 16), "PH_A", "OUT"), cap("C3", (5, 34), net, "GND"), *more]


@pytest.mark.parametrize("net, kind, says", [("+24V", "add_capacitor", "24 V here: rated 30 V or more"), ("+155V", "add_capacitor", "155 V here: rated 194 V or more"), ("VM", "add_capacitor", "voltage not known: check it"),
                                             ("+400V", "none", "There are 400 V"), ("+HV", "none", "high voltage by its name")])
def test_whoever_adds_a_capacitor_is_told_its_voltage_and_above_a_limit_gets_no_place(tmp_path, net, kind, says):
    step, l, ctx = step_of(tmp_path, powered(net))
    need = L.capacitor_need(ctx, l)
    assert step["kind"] == kind and says in step["text"] + " ".join(step["notes"])
    if kind == "none":
        assert step["why"]["code"] == "high" and "has to be rated for that" in step["text"] and step["need"] is None and not need["possible"] and "Q1.D" in step["text"]
    else:
        assert need["possible"] and "value from the data sheet of the part that drives the transistors" in step["notes"]


def test_a_small_value_is_enough_only_beside_a_larger_ceramic(tmp_path):
    texts = {}
    for name, value, at in (("near", "4.7uF", (21, 16)), ("little", "220nF", (21, 16)), ("far", "4.7uF", (5, 34))):
        ctx, l = yes(board(tmp_path, bridge(cap("C1", at, "+24V", "GND", value)), name=name))
        l.__dict__["_need"] = None
        if not L._over(ctx, l):
            l.m, l.missing = dict(l.m, cap_mm=12.0), l.missing or "input"
        n = L.capacitor_need(ctx, l)
        texts[name] = (n["size"], n["min_farads"], "data sheet" in n["rating"])
    assert texts == {"near": ("100 nF or more", L.MIN_CAP_F, False), "little": ("several µF", L.SMALL_CAP_F, True), "far": ("several µF", L.SMALL_CAP_F, True)}


def test_a_moved_part_does_not_land_on_vias_of_its_own_net(tmp_path):
    ctx = context(board(tmp_path, lone(x=21)))
    l, = L.find_loops(ctx).loops
    mv, _ = L.better_place(ctx, l, [l], True)
    fp = L.Finder(ctx).part("C1")
    to = L._box(L.moved(fp, mv["dx"], mv["dy"], mv["turn"]))
    mid = ((to[0] + to[2]) / 2, (to[1] + to[3]) / 2)
    ctx = context(board(tmp_path, lone(("via", "GND", mid), x=21), name="via"))
    l, = L.find_loops(ctx).loops
    new, _ = L.better_place(ctx, l, [l], True)
    to = L._box(L.moved(L.Finder(ctx).part("C1"), new["dx"], new["dy"], new["turn"]))
    assert shapely.box(*to).distance(Point(mid)) > 0.1


# ---- two circuits ------------------------------------------------------------------------------------------------


def two_sides(right=36, *more):
    """The bridge on GND, the other circuit's copper from ``right`` on, and a transformer between them farther down."""
    planes = {"In1.Cu": [("GND", [(1, 1, 33, 39)]), ("SGND", [(right, 1, 49, 39)])]}
    t = part("T1", (34, 34), (-5, -2, "PH_A", "AA"), (-5, 2, "MID", "AB"), (5, -2, "SEC", "SA"), (5, 2, "SGND", "SB"), value="TRAFO", lib="Transformer:EE16")
    items = [nfet("Q1", (16, 14), "+24V", "GH", "PH_A"), nfet("Q2", (16, 18), "PH_A", "GL", "GND"), cap("C3", (4, 36), "+24V", "GND"), cap("C7", (26, 37), "MID", "GND"), t,
             part("D1", (43, 30), (0, 0, "SEC", "A"), (2, 0, "+5V", "K")), cap("C8", (46, 34), "+5V", "SGND"), part("U9", (45, 10), (0, 0, "+5V", "VDD", "power_in"), (0, 1, "SGND", "GND", "power_in"), (0, 2, "A", "IN")), *more]
    return dict(items=items, planes=planes)


@pytest.mark.parametrize("right", [36, 24])
def test_a_loop_beside_the_other_circuit_still_gets_its_capacitor(tmp_path, right):
    """The nets are right in both cases; the other side's copper is far enough away."""
    d = two_sides(right)
    ctx = context(board(tmp_path, d["items"], planes=d["planes"]))
    l = next(l for l in L.find_loops(ctx).loops if l.owner == "Q1")
    assert ctx.isolation.status == "likely" and isolation.may_join(ctx, "+24V", "GND") is None
    assert L._best_spot(ctx, L.way_of(l)) is not None and "8 mm from a circuit" not in L.next_step(ctx, l)["text"]


def test_a_place_among_the_other_circuits_copper_is_never_offered(tmp_path):
    d = two_sides(18)
    ctx = context(board(tmp_path, d["items"], planes=d["planes"] | {"B.Cu": [("SGND", [(1, 1, 31, 39)])]}))
    l = next(l for l in L.find_loops(ctx).loops if l.owner == "Q1")
    assert ctx.isolation.status == "likely" and L._best_spot(ctx, L.way_of(l)) is None
    step = L.next_step(ctx, l)
    assert step["kind"] == "none" and step["text"].endswith("possible isolation gap. One that stays wholly on one side may be possible; check it yourself.")


def test_a_move_stays_on_its_own_side(tmp_path):
    """The loop's nets lie on one side, so its capacitor may move, but never close to the other side's copper."""
    items = two_sides(36)["items"]
    items = [cap("C3", (16, 32), "+24V", "GND") if x[1] == "C3" else x for x in items]
    out = {}
    for name, d in (("far", two_sides(36)), ("near", two_sides(18))):
        ctx = context(board(tmp_path, items, planes=d["planes"], name=name))
        l = next(l for l in L.find_loops(ctx).loops if l.owner == "Q1")
        l.missing = ""
        out[name], _ = L.better_place(ctx, l, [l], True)
        if out[name]:
            box = shapely.box(*L._box(L.moved(L.Finder(ctx).part("C3"), *(out[name][k] for k in ("dx", "dy", "turn")))))
            assert isolation.other_side(ctx, "+24V", "GND").distance(box) > KEEP_MM - 0.01
    assert out["far"] and out["far"]["after"] < out["far"]["before"]


# ---- one number before and after your word --------------------------------------------------------------------------------


def test_the_same_step_and_number_before_and_after_a_yes(tmp_path):
    """Transistors with several pads on one net: anew, the tool would pick the pads nearest to the new place."""
    def wide(ref, at, d, g, s):
        return part(ref, at, (0, 0, d, "D"), (0, 1.3, d, "D"), (0, 2.6, d, "D"), (5, 0, s, "S"), (5, 1.3, s, "S"), (5, 2.6, s, "S"), (5, 3.9, g, "G"), lib="Package_TO:DFN")

    path = board(tmp_path, [wide("Q1", (24, 12), "+24V", "GH", "PH_A"), wide("Q2", (24, 20), "PH_A", "GL", "GND"), coil("L1", (38, 16), "PH_A", "OUT"), cap("C1", (16, 16), "+24V", "GND")])
    ctx = context(path)
    assert not L.find_loops(ctx).loops[0].missing
    before, _ = L.better_place(ctx, l0 := L.find_loops(ctx).loops[0], [l0], True)
    ctx, l = yes(path)
    after, _ = L.better_place(ctx, l, [l], True)
    assert before and before == after


def test_a_small_gain_is_no_step_beside_a_capacitor_that_closes_the_loop_as_short(tmp_path):
    """The transistors are far apart: a move flattens the loop, but hardly shortens it. Beside a second capacitor that is worth nothing."""
    items = [nfet("Q1", (20, 14), "+24V", "GH", "PH_A"), nfet("Q2", (34, 12), "PH_A", "GL", "GND"), coil("L1", (40, 30), "PH_A", "OUT"), cap("C1", (27, 21), "+24V", "GND")]
    first = context(board(tmp_path, items, planes={}))
    l, = L.find_loops(first).loops
    saved, out = L.confirm(first, [], l.id), {}
    for name, more in (("alone", []), ("beside", [cap("C2", (27, 12), "+24V", "GND", "22uF")])):
        ctx = context(board(tmp_path, [*items, *more], name=name, planes={}))
        ctx.user_loops = saved
        l, = L.find_loops(ctx).loops
        assert l.cap.ref == "C1" and L.judge(ctx, l)["metric"] == "hot-loop area"
        out[name] = L.better_place(ctx, l, [l])
    mv, _ = out["alone"]
    assert mv and mv["after"] < 0.8 * mv["before"] and out["beside"][0] is None and "C2 (22uF) already closes this loop" in out["beside"][1]


# ---- a winding is not in a bridge's fast loop ----------------------------------------------------------------------------------


def on_winding(*more):
    """A split supply: the winding goes from the bridge's node to the middle of two capacitors; VTOP has no name that says supply."""
    t = part("T1", (30, 10), (0, 0, "MID", "AA"), (0, 4, "PH_A", "AB"), (8, 0, "S1"), (8, 4, "S2"), value="TRAFO", lib="Transformer:EE16")
    return [t, nfet("Q1", (22, 18), "PH_A", "GL", "GND"), cap("C1", (18, 10), "MID", "GND", "4.7uF"), *more]


def test_two_transistors_that_take_turns_on_a_winding_have_no_loop_through_it(tmp_path):
    upper = [nfet("Q2", (22, 14), "VTOP", "GH", "PH_A"), cap("C2", (18, 14), "VTOP", "MID", "4.7uF")]
    l = next(l for l in L.find_loops(context(board(tmp_path, on_winding(*upper)))).loops)
    assert l.kind == "bridge" and set(through(l)) == {"C1", "C2", "Q1", "Q2"}


def test_one_transistor_with_a_clamp_diode_keeps_its_loop_through_the_winding(tmp_path):
    clamp = [part("D3", (22, 14), (0, 0, "PH_A", "A"), (2, 0, "VTOP", "K"), value="US1M"), cap("C2", (18, 14), "VTOP", "MID", "4.7uF")]
    l = next(l for l in L.find_loops(context(board(tmp_path, on_winding(*clamp)))).loops if l.owner == "Q1")
    assert l.kind == "flyback-primary" and "T1" in through(l)


# ---- which capacitor, which converter, and where a part can really stand ------------------------------------------------


def test_the_capacitor_that_closes_the_loop_counts_even_beside_another_chip(tmp_path):
    """A big electrolytic far away serves no other chip; the ceramic one that is nearer does. The current takes the ceramic one."""
    u = part("U2", (36, 34), (0, 0, "+12V", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (3, 0, "A", "IN"), (3, 1, "B", "OUT"), lib="x:QFN")
    step, l, _ = step_of(tmp_path, [*BUCK, electro("C1", (47, 3), "+12V", "GND"), cap("C2", (36, 32), "+12V", "GND"), u])
    assert l.missing and l.cap.ref == "C2" and "C2 stands beside U2" in step["notes"] and "through C2" in step["text"]


@pytest.mark.parametrize("value, loops", [("TSR 1-2450", 0), ("R-78E5.0-1.0", 0), ("TPS82130", 1)])
def test_a_finished_converter_module_has_no_loop_outside(tmp_path, value, loops):
    u = part("U7", (20, 20), (0, 0, "+12V", "Vin", "power_in"), (0, 2.5, "GND", "GND", "power_in"), (0, 5, "+5V", "Vout", "power_out"), value=value, lib="Converter_DCDC:Converter_DCDC_Module")
    found = L.find_loops(context(board(tmp_path, [u, cap("C1", (5, 36), "+12V", "GND"), cap("C2", (30, 25), "+5V", "GND")])))
    assert len(found.loops) == loops and (loops or any("finished converter module" in s["reason"] for s in found.skipped))


def test_a_move_goes_only_where_the_part_can_stand(tmp_path, monkeypatch):
    path = board(tmp_path, lone(x=21))
    free = lambda ctx: L.better_place(ctx, *(lambda l: (l, [l]))(L.find_loops(ctx).loops[0]), True)  # noqa: E731
    first, _ = free(context(path))
    assert first
    at = lambda dx, dy: abs(dx - first["dx"]) < 0.05 and abs(dy - first["dy"]) < 0.05  # noqa: E731
    for code in ("hole", "pour", "cut_off", "trace", "via", "part"):
        monkeypatch.setattr(L, "_stands", lambda c, l, f, dx, dy, t, code=code: {"code": code, "text": f"the {code}", "at": [1, 2]})
        mv, why = free(context(path))
        assert mv is None and f"cannot stand: the {code}" in why
    monkeypatch.setattr(L, "_stands", lambda c, l, f, dx, dy, t: {"code": "hole", "text": "x", "at": [1, 2]} if at(dx, dy) else None)
    other, _ = free(context(path))
    assert other and not at(other["dx"], other["dy"])


def test_a_ceramic_you_chose_yourself_is_not_followed_by_another(tmp_path):
    items = [nfet("Q1", (24, 14), "+24V", "GH", "PH_A"), nfet("Q2", (48, 38), "PH_A", "GL", "GND"), coil("L1", (38, 36), "PH_A", "OUT"), cap("C3", (5, 34), "+24V", "GND")]
    first, l = yes(board(tmp_path, items))
    ctx = context(board(tmp_path, [*items, cap("C9", (17, 14), "+24V", "GND", "4.7uF")], name="with"))
    ctx.user_loops = first.user_loops
    ctx.user_loops, ctx.hot_loops = L.with_capacitor(ctx, ctx.user_loops, l.id, "C9"), None
    l, = L.find_loops(ctx).loops
    assert l.state == "corrected" and l.cap.ref == "C9" and L.capacitor_need(ctx, l)["reason"]["code"] == "has_one" and L.next_step(ctx, l)["kind"] == "none"


def test_under_a_part_that_goes_through_the_board_only_its_pins_are_in_the_way(tmp_path):
    """The pin lies in the middle of a big transformer: from the back a capacitor still reaches it. On one circuit no text speaks of another one."""
    tht = ("passive", "thru_hole")
    t = part("T1", (16, 6), (0, 0, "VM", "AA", *tht), (0, 28, "DR", "AB", *tht), (14, 0, "S1", "SA", *tht), (14, 28, "S2", "SB", *tht), (-14, 0, "", "", *tht), (-14, 28, "", "", *tht), (0, -5, "", "", *tht), value="TRAFO", lib="Transformer:EE16")
    ctx, l = yes(board(tmp_path, [t, nfet("Q1", (36, 30), "DR", "G", "GND"), cap("C1", (46, 4), "VM", "GND")]))
    need = L.capacitor_need(ctx, l)
    assert ctx.isolation.status == "none" and (need["reason"] is None or need["reason"]["code"] != "isolation") and need["best"]["length"] < need["today"]["length"]


def test_of_two_capacitors_in_series_the_same_one_counts_before_and_after_a_yes(tmp_path):
    path = board(tmp_path, on_winding(nfet("Q2", (22, 14), "VTOP", "GH", "PH_A"), cap("C2", (8, 14), "VTOP", "MID", "4.7uF")))
    l0, = L.find_loops(context(path)).loops
    _, l = yes(path)
    assert (l.cap.ref, l.pin.number, l.m["cap_mm"]) == (l0.cap.ref, l0.pin.number, l0.m["cap_mm"])


def test_the_outline_of_a_motor_under_the_board_blocks_no_move(tmp_path, monkeypatch):
    from emc_advisor import stitch_caps

    path = board(tmp_path, lone(x=21))
    l, = L.find_loops(ctx := context(path)).loops
    plain, _ = L.better_place(ctx, l, [l], True)
    for drawn in (True, False):
        ctx = context(path)
        far = next(f for f in ctx.board.footprints if f.ref == "L1")
        ctx.board.footprints.append(replace(far, ref="H1", uuid="h1", lib_id="x:NEMA17", value="NEMA17", pads=[], holes=[((1.0, 1.0), 1.6)], bbox=ctx.board.outline.bounds))
        assert stitch_caps.outlines(ctx.board, "F") == {"H1"}
        if not drawn:
            monkeypatch.setattr(stitch_caps, "outlines", lambda b, side: set())
        l, = L.find_loops(ctx).loops
        assert plain and L.better_place(ctx, l, [l], True)[0] == (plain if drawn else None)


def test_no_step_clears_another_place_for_a_capacitor_the_search_placed(tmp_path, monkeypatch):
    """A place with something in the way is no step for it; a free one still is. Moved, corrected or called by another name: only the name changes nothing."""
    path = board(tmp_path, lone(x=21))
    ctx, l = yes(path)
    for stop in ({"code": "via", "text": "a via of GND", "at": [1, 2]}, None):
        monkeypatch.setattr(L, "_stands", lambda *a, stop=stop: stop)
        out = {}
        for placed in (False, True):
            c = context(path)
            c.user_loops = ctx.user_loops
            c.user_loops, c.hot_loops = L.load_loops(L.dump_loops(L.with_capacitor(c, c.user_loops, l.id, "C1", placed))), None
            now, = L.find_loops(c).loops
            assert bool(now.placed) == placed
            out[placed] = L.better_place(c, now, [now], True)[0]
        assert out[True] == out[False] and bool(out[True]) == (stop is None)
    items = c.user_loops
    assert L.confirm(c, items, l.id)[0]["placed"] and "placed" not in L.correct(c, items, l.id, L._refs(now.ring), now.return_net)[0]
    for change, stays in ((dict(ref="C77"), True), (dict(at=(22.0, 16.0)), False)):
        c = context(path)
        c.board.footprints = [replace(f, **change, pads=[replace(p, footprint=change.get("ref", "C1")) for p in f.pads]) if f.ref == "C1" else f for f in c.board.footprints]
        c.user_loops = items
        assert bool(L.find_loops(c).loops[0].placed) == stays


def test_after_the_search_placed_one_the_honest_no_says_so(tmp_path):
    items = [nfet("Q1", (24, 14), "+24V", "GH", "PH_A"), nfet("Q2", (48, 38), "PH_A", "GL", "GND"), coil("L1", (38, 36), "PH_A", "OUT"), cap("C3", (5, 34), "+24V", "GND")]
    first, l = yes(board(tmp_path, items))
    ctx = context(board(tmp_path, [*items, cap("C9", (17, 14), "+24V", "GND", "100nF"), cap("C10", (17, 10), "+24V", "GND", "4.7uF")], name="with"))
    ctx.user_loops = first.user_loops
    ctx.user_loops, ctx.hot_loops = L.with_capacitor(ctx, ctx.user_loops, l.id, "C9", placed=True), None
    l, = L.find_loops(ctx).loops
    assert "C9 (100nF) stands at the best free place the search found" in L.capacitor_need(ctx, l)["reason"]["text"]
    assert L.capacitor_need(ctx, l)["reason"]["code"] == "has_one"


# ---- what is in the way of a moved part ------------------------------------------------------------------------------------


def test_no_pad_lands_in_a_supplys_pour(tmp_path, monkeypatch):
    """C1 goes to (27, 16). A pour of another supply there rules it out; one of a signal, of ground or of its own supply does not."""
    monkeypatch.setattr(L, "_stands", lambda *a: None)
    for net, lands in (("+5V", "+5V"), ("PH_A", "PH_A"), ("SDA", ""), ("GND", ""), ("+24V", "")):
        ctx = context(board(tmp_path, lone(x=21), planes={"In1.Cu": [("GND", [(1, 1, 59, 39)])], "F.Cu": [(net, [(25, 14, 28.5, 18)])]}, name=net.strip("+")))
        l, = L.find_loops(ctx).loops
        f = L.Finder(ctx)
        assert L._lands_on(ctx, f, L.moved(f.part("C1"), 6.0, 0.0, 0)) == lands


def test_a_diode_is_not_turned_away_from_its_pin(tmp_path, monkeypatch):
    """One place is left, in line with the pin and the capacitor's ground pad, so the way is as long either way round. A via of another net
    at its near end is out of the way only if the diode is turned round, and then the switched pad lies at the far end from its pin."""
    monkeypatch.setattr(L, "_stands", lambda *a: None)
    ctx = context(board(tmp_path, [*BUCK, cap("C1", (21.5, 24), "+12V", "GND"), part("D1", (20, 36), (0, 2, "GND"), (0, -2, "BUCK_SW"))]))
    l, = L.find_loops(ctx).loops
    pin = next(p for p in l.ring if p.net == "BUCK_SW" and p.footprint == "U1").center
    d1 = L.Finder(ctx).part("D1")
    mv, _ = L.better_place(ctx, l, [l], True)
    here, other = (dist(next(p for p in L.moved(d1, mv["dx"], mv["dy"], t).pads if p.net == "BUCK_SW").center, pin) for t in (mv["turn"], (mv["turn"] + 180) % 360))
    assert mv["ref"] == "D1" and here < other


@pytest.mark.parametrize("length, best, says", [(28.6, 23.1, "28.6 mm today, at best 23.1 mm"), (44.2, 43.8, "44 mm today, at best 44 mm")])
def test_the_numbers_bear_out_less_than_a_fifth(tmp_path, monkeypatch, length, best, says):
    ctx, l = yes(board(tmp_path, bridge(FAR_CAP)))
    monkeypatch.setattr(L, "_best_spot", lambda *a, **k: best)
    l.m = {**l.m, "length": length}
    monkeypatch.setattr(L, "_over", lambda *a: True)
    assert says in L.capacitor_need(ctx, l)["reason"]["text"]


def test_across_two_capacitors_in_series_a_new_one_goes_straight(tmp_path, monkeypatch):
    """The split supply's two capacitors make a long way: one new capacitor from the upper supply to ground bypasses both."""
    path = board(tmp_path, on_winding(nfet("Q2", (22, 14), "VTOP", "GH", "PH_A"), cap("C2", (13.5, 16), "VTOP", "MID", "4.7uF")))
    ctx, l = yes(path)
    monkeypatch.setattr(L, "_over", lambda *a: True)
    need = L.capacitor_need(ctx, l)
    assert {"C1", "C2"} <= set(through(l)) and [p.footprint for p in L.way_of(l)] == ["Q2", "Q2", "Q1", "Q1"]
    assert (need["supply"], need["return"]) == ("VTOP", "GND") and need["possible"] and need["best"]["length"] < 0.8 * need["today"]["length"]


def test_a_bridge_closes_through_the_capacitor_with_the_shortest_way(tmp_path):
    """A small one beside the upper transistor and a larger one between both, which a chip on the same supply also uses."""
    u = part("U5", (26, 22), (0, 0, "+24V", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "A", "IN"), (2, 1, "B", "OUT"), lib="x:QFN")
    l = next(l for l in L.find_loops(context(board(tmp_path, bridge(cap("C14", (29, 9), "+24V", "GND", "100nF"), cap("C2", (27, 17), "+24V", "GND", "22uF"), u)))).loops if l.owner == "Q1")
    assert l.cap.ref == "C2" and not l.missing
