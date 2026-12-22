"""The preview's promise: write a planned fix to the board, analyse it again, and the finding's measure
is what the preview said. One case or more per planner; and moves agree with the checks."""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from emc_advisor import fixes
from emc_advisor.analysis import analyse, build_context
from emc_advisor.board import load_board
from emc_advisor.checks import RETURN_VIA_MM, layer_change_needs
from emc_advisor.fixes import Placer, design_rules
from emc_advisor.moves import Mover
from emc_advisor.project import Setup
from emc_advisor.server import _tracks_of, _vias_of, _zones_of
from emc_advisor.writer import apply_zone_edits, insert_vias

from .test_core import BOARD
from .test_more_fixes import ESD, FRONT_GND
from .test_return_path import C4, FAR, GND, P3, SCK, change, make
from .test_rules import buck, cap, coil, isolated

TOL = 0.05  # in the finding's own unit, plus 1 %: previews are rounded


def apply(path: Path, f: dict) -> Path:
    p = f["preview"]
    text = path.read_text()
    if p["vias"]:
        text, _ = insert_vias(text, _vias_of(p), "guard", _tracks_of(p))
    if _zones_of(p):
        text, _ = apply_zone_edits(text, _zones_of(p))
    out = path.with_name(path.stem + "-fixed.kicad_pcb")
    out.write_text(text)
    return out


def write(tmp_path, text):
    p = tmp_path / "t.kicad_pcb"
    p.write_text(text)
    return p


def vias(tmp_path):
    return make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [GND]}, [*change(), FAR])


def vias_through_a_pour(tmp_path):
    return make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [GND], "B.Cu": [P3]}, [*change(), FAR])


def esd(tmp_path):
    return write(tmp_path, BOARD.replace("  (gr_rect", ESD + "  (gr_rect"))


def stitching(tmp_path):
    return write(tmp_path, BOARD.replace("  (zone (net 1)", FRONT_GND.replace("zone-gnd-f", "zone-gnd-g") + "  (zone (net 1)", 1))


def switch(tmp_path):
    """A wide switch pour, a narrow one, and a trace that stays when the wide one is trimmed."""
    planes = {"F.Cu": [("BUCK_SW", [(25, 15, 35, 25)]), ("BUCK_SW", [(22.2, 19.6, 25.2, 20.4)])], "In1.Cu": [GND], "In2.Cu": [GND]}
    return make(tmp_path, C4, planes, [buck(), coil("L1", (35, 20), "BUCK_SW", "+3V3"), cap("C1", (18.5, 20), "+12V", "GND"), cap("C5", (40, 20), "+3V3", "GND"),
                                       ("seg", "F.Cu", "BUCK_SW", (22, 20), (33.5, 20)), ("seg", "F.Cu", "BUCK_SW", (27, 16), (33, 16)), FAR])


CASES = [(vias, "return_via"), (vias_through_a_pour, "return_via"), (esd, "io_ground"), (stitching, "stitching"),
         (switch, "switch_node")]


@pytest.mark.parametrize("board, check", CASES, ids=[b.__name__ for b, _ in CASES])
def test_a_fix_delivers_what_its_preview_says(tmp_path, board, check):
    path = board(tmp_path)
    _, r = analyse(path)
    fs = [f for f in r["findings"] if f["check"] == check and f["preview"] and (f["preview"]["vias"] or f["preview"]["variants"])]
    assert fs, "nothing planned"
    for f in fs:
        _, again = analyse(apply(path, f))
        now = {g["id"]: g for g in again["findings"]}.get(f["id"])
        after = f["preview"]["after"]
        if now is None:
            assert after <= f["threshold"] + TOL  # gone: the preview must have said so
        else:
            assert now["metric_value"] == pytest.approx(after, abs=TOL + 0.01 * after)
        assert f["preview"]["before"] == pytest.approx(f["metric_value"], abs=TOL)
        assert not {g["id"] for g in again["findings"]} - {g["id"] for g in r["findings"]}  # and it starts nothing new


def test_a_long_pad_is_measured_from_its_edge(tmp_path):
    # D1's ground pad runs x = 1.6 to 9.6 at y = 25: one via is 0.4 mm off its end, edge to edge;
    # another is nearer to its centre but 2.4 mm off its side
    text = ESD.replace("(at -0.7 0 0) (size 0.6 0.5)", "(at -4.4 0 0) (size 8 0.5)")
    extra = "".join(f'  (via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "via-g{x}"))\n' for x, y in ((0.9, 25), (5.6, 28)))
    path = write(tmp_path, BOARD.replace("  (gr_rect", text + extra + "  (gr_rect"))
    assert not [f for f in analyse(path)[1]["findings"] if f["check"] == "io_ground" and f["refs"] == ["D1"]]


@pytest.mark.parametrize("board, check", CASES, ids=[b.__name__ for b, _ in CASES])
@pytest.mark.parametrize("gain", [0.0, 0.04, 0.5])
def test_no_planner_may_offer_a_change_that_does_not_visibly_help(tmp_path, monkeypatch, board, check, gain):
    """Every planner's result passes one gate: under 5 % better, it is not offered and the finding says so."""
    real = fixes.plan_return_vias if check == "return_via" else fixes.PLANNERS[check]

    def weaker(*a, **k):
        plan = real(*a, **k)
        if plan is not None and not plan.empty:
            plan.after = plan.before * (1 - gain)
            for v in plan.variants:
                v["after"] = plan.after
        return plan

    if check == "return_via":
        monkeypatch.setattr(fixes, "plan_return_vias", weaker)
    monkeypatch.setitem(fixes.PLANNERS, check, weaker)
    fs = [f for f in analyse(board(tmp_path))[1]["findings"] if f["check"] == check]
    if gain >= 0.05:
        assert any(f["preview"] for f in fs)
    else:
        assert fs and not any(f["preview"] for f in fs)
        assert any("No automatic fix is offered: the best one found leaves" in f["fix"] for f in fs)


def test_a_net_whose_worst_via_has_no_room_is_not_offered_a_via_elsewhere(tmp_path):
    # two layer changes: the far one (x = 45) is walled in by copper of other nets, the other is free
    wall = [("seg", l, "SPI_MOSI", (45 + r * math.cos(a), 20 + r * math.sin(a)), (45 + r * math.cos(a + 0.4), 20 + r * math.sin(a + 0.4)))
            for l in ("In1.Cu", "In2.Cu") for r in (0.8, 1.1, 1.4, 1.7, 2.0, 2.3, 2.6) for a in [k * math.tau / 16 for k in range(16)]]
    items = [*change(x=20), ("seg", "B.Cu", SCK, (30, 20), (45, 20)), ("via", SCK, (45, 20)), ("seg", "F.Cu", SCK, (45, 20), (50, 20)), *wall, ("via", "GND", (22, 26))]
    f, = [f for f in analyse(make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [GND]}, items))[1]["findings"] if f["check"] == "return_via"]
    assert len(f["extra"]["vias"]) == 2 and f["preview"] is None
    assert "No automatic fix is offered" in f["fix"]


def _walled(tmp_path, planes):
    """Four grounds; a supply pour on In2.Cu keeps vias out of what it covers."""
    return make(tmp_path, C4, {"F.Cu": [GND], "In1.Cu": [GND], "In2.Cu": [("+3V3", planes)], "B.Cu": [GND]}, [FAR, *(("via", "GND", (15.3, y)) for y in (3, 11, 20, 29, 37))])


def _stitch(path):
    f, = [f for f in analyse(path)[1]["findings"] if f["check"] == "stitching"]
    return f


def test_stitching_may_only_shrink_the_area_when_the_worst_spot_is_blocked(tmp_path):
    """A board after its first 80 vias: a supply pour covers the farthest spot, and 1883 mm² beside it stayed as they were."""
    path = _walled(tmp_path, [(16, 1, 59, 39)])  # all but the left side
    f = _stitch(path)
    p = f["preview"]
    far = lambda f: int(re.search(r"with (\d+) mm²", f["title"])[1])  # noqa: E731
    assert (p["metric_name"], p["unit"], p["before"]) == ("ground more than 5 mm from a via", "mm²", far(f))
    assert "The farthest spot is still" in p["summary"] and f"{p['after']} mm²" in p["summary"]
    assert p["before"] - p["after"] >= 5 * len(p["vias"])  # no via for next to nothing
    assert p["also"]["before"] == f["metric_value"] and p["also"]["after"] == pytest.approx(f["metric_value"], abs=0.1) and p["also"]["unit"] == "mm"
    again = _stitch(apply(path, f))
    assert far(again) == pytest.approx(p["after"], abs=2) and again["preview"] is None  # what is left is blocked
    b = again["extra"]["blocked"][0]
    assert b["area_mm2"] > 50 and b["at"][0] > 15 and [(x["kind"], x["layer"], x["net"]) for x in b["blocked_by"]] == [("pour", "In2.Cu", "+3V3")]
    assert b["blocked_by"][0]["missing_mm"] > 0.3 and "none fits here without cutting into the +3V3 pour on In2.Cu" in again["fix"]
    assert b["only_pours"] and "without cutting into another net's pour" in p["summary"] and "No legal spot" not in again["fix"]


def test_a_few_square_millimetres_are_not_worth_a_stitching_fix(tmp_path, monkeypatch):
    path = _walled(tmp_path, [(16, 1, 59, 39)])
    gain = _stitch(path)["preview"]
    monkeypatch.setattr(fixes, "STITCH_FIX_MM2", gain["before"] - gain["after"] + 1)
    f = _stitch(path)
    assert f["preview"] is None and "too little to be worth them" in f["fix"] and "No fix is offered automatically" not in f["fix"]
    monkeypatch.setattr(fixes, "STITCH_FIX_MM2", 25)
    monkeypatch.setattr(fixes, "STITCH_VIA_MM2", 82)  # more than any via can mend
    assert _stitch(path)["preview"] is None


def test_what_is_in_the_way_is_named(tmp_path):
    from emc_advisor.analysis import build_context
    from emc_advisor.fixes import Placer, design_rules
    from emc_advisor.project import Setup

    b = load_board(make(tmp_path, C4, {"In1.Cu": [GND]}, [("seg", "F.Cu", SCK, (10, 20), (20, 20)), ("via", "SPI_MOSI", (30, 20)), cap("C1", (40, 20), "+3V3", "GND"), FAR]))
    pl = Placer(build_context(b, Setup())[0], design_rules(b))
    near = lambda x, y: [(q["kind"], q["layer"], q["net"], q["part"]) for q in pl.blockers((x, y), "GND", 0.6, 0.3)]  # noqa: E731
    assert near(15, 20.2) == [("trace", "F.Cu", SCK, "")] and near(15, 25) == []
    assert {k[0] for k in near(30.3, 20)} == {"via"} and near(0.1, 30)[0][0] == "edge"
    pads = {q for x in (39.5, 40.5) for q in near(x, 20)}
    assert {q[3] for q in pads} == {"C1.1", "C1.2"} and {q[0] for q in pads} == {"pad"}
    for x, y in ((15, 20.2), (15, 25), (30.3, 20), (30.7, 20.5), (31, 20), (0.1, 30), (39.5, 20)):  # it agrees with what may be placed
        assert (not near(x, y)) == pl.check((x, y), "GND", 0.6, 0.3, [])
    q, = pl.blockers((15, 20.2), "GND", 0.6, 0.3)
    assert pl.check((15, 20.2 + q["missing_mm"] + 0.01), "GND", 0.6, 0.3, [])  # that much farther away it fits


def test_an_io_ground_without_room_says_what_is_in_the_way(tmp_path):
    wall = "".join(f'  (segment (start {x} {y}) (end {x + 14} {y}) (width 0.3) (layer "B.Cu") (net 2) (uuid "wall-{x}-{y}"))\n' for x in (0,) for y in [21 + 0.5 * k for k in range(18)])
    path = write(tmp_path, BOARD.replace("  (gr_rect", ESD + wall + "  (gr_rect"))
    fs = [f for f in analyse(path)[1]["findings"] if f["check"] == "io_ground" and f["refs"] == ["D1"]]
    f, = fs
    u = ((f["preview"] or {}).get("unplaced") or f["extra"]["blocked"])[0]
    assert not u["only_pours"] and u["blocked_by"][0]["kind"] == "trace" and u["blocked_by"][0]["layer"] == "B.Cu"
    assert "no legal spot within 1 mm of D1." in u["reason"] and "on B.Cu" in u["reason"]


# ---- files in older formats, and pours without an id ------------------------------------------------


def test_a_pour_is_cut_in_a_file_that_calls_ids_tstamp(tmp_path):
    path = vias_through_a_pour(tmp_path)
    path.write_text(re.sub(r'\(uuid "([0-9a-f-]+)"\)', r"(tstamp \1)", path.read_text()))
    f, = [f for f in analyse(path)[1]["findings"] if f["check"] == "return_via"]
    assert f["preview"]["variants"]  # it needs the cut
    assert not [g for g in analyse(apply(path, f))[1]["findings"] if g["check"] == "return_via"]


def test_no_via_is_planned_through_a_pour_without_an_id(tmp_path):
    path = vias_through_a_pour(tmp_path)
    text = path.read_text()
    a = text.index('(net_name "+3V3")')
    path.write_text(text[:a] + re.sub(r'    \(uuid "[^"]*"\)\n', "", text[a:], count=1))
    assert [z.net for z in load_board(path).zones if not z.uuid] == ["+3V3"]
    f, = [f for f in analyse(path)[1]["findings"] if f["check"] == "return_via"]
    assert not f["preview"] or not f["preview"]["vias"]
    m = mover(path)
    assert "no id in the board file" in m._fill_cuts("B.Cu", "GND", [[(31, 21), (31.000001, 21)]], 0.6, [])[1]


def mover(path) -> Mover:
    ctx = build_context(load_board(path), Setup())[0]
    return Mover(ctx, Placer(ctx, design_rules(ctx.board)))


def test_a_cut_that_strands_a_piece_of_plane_is_refused(tmp_path):
    # +3V3 on In2: a wide area with a 0.8 mm neck to a 90 mm2 piece that no pad or via feeds
    path = make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [("+3V3", [(1, 1, 40, 39)])]}, [("via", "+3V3", (5, 5)), FAR])
    neck = "(xy 40 1) (xy 40 19.6) (xy 44 19.6) (xy 44 15) (xy 53 15) (xy 53 25) (xy 44 25) (xy 44 20.4) (xy 40 20.4) (xy 40 39)"
    path.write_text(path.read_text().replace("(xy 40 1) (xy 40 39)", neck))
    m = mover(path)

    def cut(at):
        return m._fill_cuts("In2.Cu", "GND", [[at, (at[0] + 1e-6, at[1])]], 0.6, [])

    assert "cut part of the +3V3 pour off" in cut((42, 20))[1]
    assert cut((20, 20))[0] and not cut((20, 20))[1]


# ---- moves ask for what the checks ask for ---------------------------------------------------------------

C6 = ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"]


@pytest.mark.parametrize("cu, planes, layers, need, net", [
    (C4, {"In1.Cu": [GND], "In2.Cu": [GND]}, ("F.Cu", "B.Cu"), "via", "GND"),
    (C4, {"In1.Cu": [P3], "In2.Cu": [P3]}, ("F.Cu", "B.Cu"), "via", "+3V3"),
    (C4, {"In1.Cu": [GND], "In2.Cu": [P3]}, ("F.Cu", "B.Cu"), "cap", None),
    (C6, {"In1.Cu": [GND], "In4.Cu": [GND]}, ("F.Cu", "In2.Cu"), "none", None),
], ids=["ground", "supply", "two nets", "one plane"])
def test_a_moved_via_gets_what_the_check_asks_for(tmp_path, cu, planes, layers, need, net):
    m = mover(make(tmp_path, cu, planes, [*change(*layers), FAR]))
    v, = [v for v in m.board.vias if v.net == SCK]
    mv = m.plan_via(v.uuid, v.at, (30, 21), [], "m1")
    assert layer_change_needs(m.ctx, mv.via_to, list(layers), SCK)[0] == need
    assert [x.net for x in mv.new_vias] == ([net] if net else [])
    assert all(math.dist(x.at, mv.via_to) <= RETURN_VIA_MM for x in mv.new_vias)
    assert ("stitching cap" in mv.note) == (need == "cap")


def test_a_moved_trace_keeps_the_present_distance_to_an_isolated_circuit(tmp_path):
    m = mover(isolated(tmp_path))
    old = m.by_net[SCK][0].line.buffer(0.075)
    assert "isolated" in m._legal_copper("F.Cu", SCK, [[(12, 13), (29, 13)]], 0.15, set(), old)
    assert "isolated" not in m._legal_copper("F.Cu", SCK, [[(12, 13), (26, 13)]], 0.15, set(), old)
