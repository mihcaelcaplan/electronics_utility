"""The published limits KiCad cannot test, each on both sides of the limit and on what must not be reported."""

from __future__ import annotations

import pytest

from emc_advisor import drc, fab_geometry as fg, fab_rules as fr, sexpr
from emc_advisor.moves import Move

from .test_fab_rules import B, board, cli, gnd, pour, seg, u, via, write  # noqa: F401  (write is a fixture)

COPPER, NPTH = '"*.Cu" "*.Mask"', "np_thru_hole"


def part(n, x, y, *pads, angle=0, lib="t:p", ref=None):
    return (f'  (footprint "{lib}" (layer "F.Cu") (uuid "{u(n)}") (at {x} {y} {angle}) (property "Reference" "{ref or f"X{n}"}" (at 0 0) (layer "F.SilkS"))\n'
            + "".join(pads) + "  )\n")


def smd(n, w, h, name="1", shape="rect", layers='"F.Cu" "F.Mask"', at="0 0", more=""):
    return f'    (pad "{name}" smd {shape} (at {at}) (size {w} {h}) (layers {layers}) {more} (uuid "{u(n)}"))\n'


def hole(n, drill, size="3 3", kind="thru_hole", at="0 0", name="1", shape="oval", layers=COPPER):
    return f'    (pad "{name}" {kind} {shape} (at {at}) (size {size}) (drill {drill}) (layers {layers}) (uuid "{u(n)}"))\n'


def finish(name):
    return lambda text: text.replace("(setup ", f'(setup (stackup (copper_finish "{name}")) ')


def own(extra, change=lambda t: t):
    out, failed = fr._own_items(fg.Copper(sexpr.parse(change(board(extra)))), fr.get_build(B))
    assert failed == []
    return out


def found(extra, change=lambda t: t):
    return [(v["fab"]["limit"], v["fab"]["actual"]) for v in own(extra, change)]


# ---- pads ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("pad, want", [
    (smd(21, 0.25, 0.25), []),
    (smd(21, 0.24, 0.24), [("smd_pad", 0.24)]),
    (smd(21, 0.2, 0.8), [("smd_pad_narrow", 0.2)]),  # a fine-pitch chip: noted, never a failure
    (smd(21, 0.1, 0.1, layers='"F.Cu"'), []),  # copper under the mask: a net tie
    (smd(21, 0.1, 0.1, layers='"F.Paste"'), []),
    (smd(21, 0.1, 0.1, layers='"F.Cu" "B.Mask"'), []),
    (smd(21, 1, 1) + smd(22, 0.15, 0.2, at="0.5 0"), []),  # a piece of a bigger pad
    (smd(21, 1, 1) + smd(22, 0.15, 0.2, at="0.5 0", name="2"), [("smd_pad", 0.15)]),
    # the anchor of a custom pad is small, its copper is not
    (smd(21, 0.1, 0.1, shape="custom", more="(options (anchor rect)) (primitives (gr_poly (pts (xy -0.5 -0.5) (xy 0.5 -0.5) (xy 0.5 0.5) (xy -0.5 0.5)) (width 0)))"), []),
])
def test_smd_pads(pad, want):
    assert found(part(20, 10, 20, pad, angle=30)) == want


@pytest.mark.parametrize("size, says, want", [
    (0.25, "None", []),
    (0.2, "None", "bga_pad_finish_unknown"),
    (0.22, "Pentagold", "bga_pad_finish_unknown"),
    (0.22, "ENIG", []),
    (0.22, "HAL lead-free", "bga_pad_finish"),
    (0.19, "ENIG", "bga_pad"),
    (0.19, "None", "bga_pad"),
])
def test_bga_pads_depend_on_the_finish(size, says, want):
    p = part(20, 10, 20, smd(21, size, size, "A1", "circle"), lib="Package_BGA:BGA-9")
    assert found(p, finish(says)) == ([(want, size)] if want else [])


def test_what_counts_as_a_bga_pad():
    grid = [smd(30 + k, 0.22, 0.22, f"{'AB'[k // 2]}{k % 2 + 1}", "circle", at=f"{k % 2} {k // 2}") for k in range(4)]
    assert {x for x, _ in found(part(20, 10, 20, *grid))} == {"bga_pad_finish_unknown"}  # balls by their numbering
    assert found(part(20, 10, 20, smd(21, 0.22, 0.22, "7", "circle", more="(property pad_prop_bga)"))) == [("bga_pad_finish_unknown", 0.22)]
    assert found(part(20, 10, 20, smd(21, 0.22, 0.22, "7", "circle"))) == [("smd_pad", 0.22)]


# ---- slots -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("drill, kind, want", [
    ("oval 0.6 1.2", "thru_hole", []),
    ("oval 1.2 0.6", "thru_hole", []),
    ("oval 0.6 1.1", "thru_hole", [("plated_slot_length", 1.8333)]),
    ("oval 1.1 0.6", "thru_hole", [("plated_slot_length", 1.8333)]),
    ("oval 0.6 0.6", "thru_hole", []),  # a round hole written as a slot
    ("0.6", "thru_hole", []),
    ("oval 1 1.1", NPTH, []),  # the page asks it of plated slots only
])
def test_slot_length(drill, kind, want):
    extra = part(20, 10, 20, hole(21, drill, "3 3" if kind != NPTH else drill.replace("oval ", ""), kind))
    assert found(extra) == want
    assert all(v["severity"] == "warning" for v in own(extra))


SLOT = hole(21, "oval 1 3", "2 4")  # 1 x 3 mm, upright: 0.5 mm to its sides, 1.5 mm to its ends


@pytest.mark.parametrize("extra, want", [
    (part(20, 10, 20, SLOT) + part(30, 11.46, 20, hole(31, "1", "1.5 1.5", shape="circle")), []),
    (part(20, 10, 20, SLOT) + part(30, 11.44, 20, hole(31, "1", "1.5 1.5", shape="circle")), [("slot_to_pad_hole", 0.44)]),
    # reading only the first drill number would see a 1 mm round hole and 1.3 mm of space at its end
    (part(20, 10, 20, SLOT) + part(30, 10, 22.3, hole(31, "1", "1.5 1.5", shape="circle")), [("slot_to_pad_hole", 0.3)]),
    (part(20, 10, 20, SLOT, angle=0) + part(30, 12.3, 20, hole(31, "1", "1.5 1.5", shape="circle")), []),
    # turned with its pad: the end now points along x
    (part(20, 10, 20, hole(21, "oval 1 3", "2 4", at="0 0 90"), angle=90) + part(30, 12.3, 20, hole(31, "1", "1.5 1.5", shape="circle")), [("slot_to_pad_hole", 0.3)]),
    (part(20, 10, 20, SLOT) + part(30, 11.4, 21, hole(31, "oval 1 3", "2 4")), [("slot_to_pad_hole", 0.4)]),
    # a via: only the smallest published spacing is a limit
    (part(20, 10, 20, SLOT) + via(30, 11.1, 20), []),
    (part(20, 10, 20, SLOT) + via(30, 10.95, 20), [("slot_to_hole_unclear", 0.3)]),
    (part(20, 10, 20, SLOT) + via(30, 10.8, 20), [("slot_to_hole", 0.15)]),
    # a milled slot
    (part(20, 10, 20, hole(21, "oval 1 3", "1 3", NPTH)) + part(30, 11.3, 20, hole(31, "1", "1.5 1.5", shape="circle")), [("slot_to_hole_unclear", 0.3)]),
    (part(20, 10, 20, hole(21, "oval 1 3", "1 3", NPTH)) + part(30, 11.1, 20, hole(31, "1", "1.5 1.5", shape="circle")), [("slot_to_hole", 0.1)]),
    # overlapping holes: one pad's are one opening, two pads' are not
    (part(20, 10, 20, SLOT, hole(22, "1.2", "2 2", shape="circle")), [("slot_to_hole_unclear", 0.0)]),
    (part(20, 10, 20, SLOT, hole(22, "1.2", "2 2", shape="circle", name="2")), [("slot_to_pad_hole", 0.0)]),
    # round holes are KiCad's to compare
    (part(20, 10, 20, hole(21, "1", "1.5 1.5", shape="circle")) + part(30, 11.1, 20, hole(31, "1", "1.5 1.5", shape="circle")), []),
])
def test_slot_spacing(extra, want):
    assert found(extra) == want


# ---- rings of non-plated holes -------------------------------------------------------------------------


@pytest.mark.parametrize("pad, want", [
    (hole(21, "2", "2 2", NPTH, shape="circle"), []),  # no copper: the normal case
    (hole(21, "2.2", "2 2", NPTH, shape="circle"), []),
    (hole(21, "2", "4 4", NPTH, shape="circle", layers='"*.Mask"'), []),
    (hole(21, "oval 2 3", "2 3", NPTH), []),
    (hole(21, "2", "2.9 2.9", NPTH, shape="circle"), []),
    (hole(21, "2", "2.8 2.8", NPTH, shape="circle"), [("npth_ring", 0.4)]),
    (hole(21, "2", "2.8 4", NPTH, shape="rect"), [("npth_ring", 0.4)]),
    (hole(21, "2 (offset 0.3 0)", "3 3", NPTH, shape="rect"), [("npth_ring", 0.2)]),
    (hole(21, "oval 2 3", "3 4", NPTH, shape="rect"), []),
    (hole(21, "2", "2.4 2.4", shape="circle"), []),  # plated: KiCad measures those
])
def test_npth_ring(pad, want):
    got = own(part(20, 10, 20, pad, angle=30))
    assert [(v["fab"]["limit"], pytest.approx(v["fab"]["actual"], abs=0.002)) for v in got] == want and all(v["severity"] == "warning" for v in got)


# ---- how a result reads, and when a check cannot run ------------------------------------------------------


def test_a_result_names_part_values_and_place():
    v, = own(part(20, 10, 20, SLOT, ref="J7") + part(30, 11.4, 20, hole(31, "1", "1.5 1.5", shape="circle"), ref="J8"))
    assert v["severity"] == "error" and "J7 pad 1" in v["description"] and "J8 pad 1 are 0.4 mm apart" in v["description"] and "JLCPCB's published limit is 0.45 mm" in v["description"]
    assert all(i["uuid"] and 9 < i["pos"]["x"] < 12 and 18 < i["pos"]["y"] < 22 for i in v["items"])
    v, = own(part(20, 10, 20, SLOT) + via(30, 10.95, 20))
    assert "via on GND" in v["description"]


@cli
def test_a_check_that_cannot_run_is_never_a_pass(write, monkeypatch):
    def broken(*_):
        raise ValueError("odd pad")
        yield
    p = write()
    monkeypatch.setattr(fg, "CHECKS", [(t, i, broken if t.startswith("Spacing") else f) for t, i, f in fg.CHECKS])
    with pytest.raises(fr.FabCheckUnavailable, match="spacing between slots.*could not be checked"):
        fr.check(p.read_text(), B)
    s = fr.board_summary(p, B)
    assert s["ran"] and s["meets"] is None and "odd pad" in s["incomplete"][0]["why"] and "could not be checked" in s["message"]
    # a recommendation that cannot be checked blocks nothing, and is said to be missing
    monkeypatch.setattr(fg, "CHECKS", [("Copper ring of non-plated holes", ("npth_ring",), broken)])
    assert fr.check(p.read_text(), B)["notes_ran"] is False


@cli
def test_a_proposal_answers_only_for_what_it_makes_worse(write, monkeypatch):
    monkeypatch.setattr(drc, "_CACHE", {})
    near = part(20, 10, 20, SLOT) + part(30, 11.4, 20, hole(31, "1", "1.5 1.5", shape="circle")) + part(40, 30, 20, smd(41, 0.1, 0.1))
    p = write(near)
    assert {c["limit"] for c in fr.board_summary(p, B)["categories"] if c["kind"] == "hard"} >= {"slot_to_pad_hole", "smd_pad"}
    far, close = gnd(20, 8), gnd(10, 21.8)  # the second is 0.15 mm from the slot's end
    r = drc.verify(p, [far, close], build=B)
    assert r[far.key]["fab"] == "passed", r[far.key]
    assert any(e.startswith("fab_slot_to_hole") for e in r[close.key]["errors"])


@cli
def test_a_moved_via_is_blamed_only_when_it_gets_closer(write, monkeypatch):
    monkeypatch.setattr(drc, "_CACHE", {})
    p = write(part(20, 10, 20, SLOT) + via(30, 10.8, 20))  # already 0.15 mm from the slot

    def to(x):
        m = Move("m1", "via", "F.Cu", "GND", 0, 0, "", [], [], via_uuid=u(30), via_from=(10.8, 20), via_to=(x, 20))
        return [e.split(":")[0] for e in drc.verify_moves(p, [m], build=B)["m1"]["errors"] if "slot_to" in e]
    assert to(10.82) == [] and to(10.75) == ["fab_slot_to_hole"]


# ---- the closing line -------------------------------------------------------------------------------------


def matter(extra="", change=lambda t: t):
    root = sexpr.parse(change(board(extra)))
    return fr._could_matter(fg.Copper(root), fr.get_build(B), fr._fills(root)[0], fr._edge_shapes(root))


def test_unchecked_limits_that_could_matter():
    assert matter() == []
    assert matter(seg(20, 0.4, 20, 0.4, 25)) == ["V-cut edges, which need 0.4 mm to copper: yours comes within 0.3 mm"]
    assert matter(pour(20, 1, 0.3, 20, 5, 25, "B.Cu"))[0].endswith("within 0.3 mm")
    pads = part(20, 10, 20, smd(21, 1, 1), smd(22, 1, 1, "2", at="1.12 0"))
    assert "black or white board, which needs 0.13 mm: your narrowest is 0.12 mm" in matter(pads)[0]
    def color(c):
        return lambda t: t.replace("(setup ", f'(setup (stackup (layer "F.Mask" (type "Top Solder Mask") (color "{c}"))) ')
    assert matter(pads, color("Green")) == [] and "a black board" in matter(pads, color("Black"))[0]
    assert "1 via sits in an SMD pad" in matter(part(20, 10, 20, smd(21, 1, 1)) + via(30, 10, 20))[0]
    assert "crosses the board edge" in matter(part(20, 0, 20, hole(21, "1", "1.5 1.5", shape="circle")))[1]
    assert "7 mm" in matter(part(20, 10, 20, hole(21, "7", "7 7", NPTH, shape="circle")))[0]
    cut = f'  (gr_circle (center 20 22) (end 21 22) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts") (uuid "{u(50)}"))\n'
    assert any("cut-out" in x for x in matter(cut + via(30, 21.45, 22, 0.32, 0.2)))
    every = seg(20, 0.4, 20, 0.4, 25) + pads.replace(u(20), u(60)) + part(70, 0, 10, hole(71, "1", "1.5 1.5", shape="circle")) + via(30, 10, 20)
    assert len(matter(every)) == 3


def test_the_closing_line_never_approves():
    n = len(fr.get_build(B).not_checked)
    assert n == 10 and all(x["why"] for x in fr.get_build(B).not_checked)
    for m in (None, [], ["V-cut edges"]):
        line = fr.unchecked_line(n, m)
        assert "10 published limits that are not checked" in line and "pass" not in line and "met" not in line
    assert "not an approval" in fr.unchecked_line(n, []) and "could matter for this board: V-cut edges." in fr.unchecked_line(n, ["V-cut edges"])
