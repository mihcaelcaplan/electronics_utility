"""Zone outlines in the board file: read with their arcs, written without touching anything else, understood by KiCad, and filled."""

import math
import random
import re

import pytest
from boards import CLEARANCE, Pcb
from conftest import KICAD_PYTHON, refill
from reshape_stand_in import rounded, straight
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

from emc_advisor.board import load_board
from emc_advisor.reshape import check, kicad_io
from emc_advisor.reshape.kicad_io import as_written, read_zones, write_outline
from emc_advisor.reshape.types import Context, Outline, Piece
from emc_advisor.writer import WriteRefused

PLACE = [(5, 5), (30, 5), (30, 25), (5, 25)]
needs_kicad = pytest.mark.skipif(not KICAD_PYTHON, reason="KiCad's Python is not installed")


def only(text: str):
    (z,) = read_zones(text)
    return z


def wavy(seed: int) -> Outline:
    """A ring of straight pieces and arcs in any order, round (20, 15), with coordinates no file can hold exactly."""
    rng = random.Random(seed)
    n = rng.randint(3, 12)
    at = lambda k, r: (20 + r * math.cos(2 * math.pi * k / n), 15 + r * math.sin(2 * math.pi * k / n))  # noqa: E731
    pts = [at(k, rng.uniform(6, 9)) for k in range(n)]
    return Outline(tuple(Piece(a, pts[(k + 1) % n], at(k + .5, rng.uniform(9.5, 11)) if rng.random() < .5 else None) for k, a in enumerate(pts)))


# ---- reading and writing --------------------------------------------------------------------------------


def test_an_arc_in_the_file_is_read_as_an_arc():
    """Two straight lines, an arc between them, and the way back to the start, which the file never states. Wrong: the arc comes as a
    row of short pieces, and what was round once can never be edited as round again."""
    t = Pcb(layers=2).pour("GND", "B.Cu").text()
    a = t.index("(pts", t.index("(polygon"))
    b = t.index("\t\t)\n", a)
    t = t[:a] + "(pts (xy 5 5) (xy 20 5) (arc (start 25 10) (mid 28.535534 18.535534) (end 20 25)) (xy 5 25))\n" + t[b:]
    assert only(t).outlines[0].pieces == (Piece((5, 5), (20, 5)), Piece((20, 5), (25, 10)), Piece((25, 10), (20, 25), (28.535534, 18.535534)), Piece((20, 25), (5, 25)), Piece((5, 25), (5, 5)))


@pytest.mark.parametrize("seed", range(40))
def test_what_was_written_is_read_back_and_nothing_else_has_changed(seed):
    """Two pours, one of them on a net whose name looks like the file's own syntax. The new outline comes back within the nanometre a file can
    hold, and the text before and after its points is the same. Wrong: another zone's outline, or a bracket, is lost."""
    t = Pcb(layers=4).pour('N(zone (polygon (pts', "In1.Cu").pour("GND", "B.Cu", PLACE).text()
    new = wavy(seed)
    for k in (0, 1):
        z = read_zones(t)[k]
        got = write_outline(t, z.uuid, 0, new)
        there = read_zones(got)
        assert there[k].outlines == (as_written(new),) and there[1 - k] == read_zones(t)[1 - k]
        a = t.index("(pts", t.index("(polygon", t.index(z.uuid)))
        b = a + len(t[a:]) - len(t[a:].split("\n\t\t)\n", 1)[1])
        assert got[:a] == t[:a] and got.endswith(t[b:])
        near = [(p.start, p.mid, p.end) for p in as_written(new).pieces]
        far = {(p.start, p.mid, p.end) for p in new.pieces}
        assert all(any(all(math.dist(u, v) < 1e-6 if u and v else u is v for u, v in zip(p, q)) for q in far) for p in near) and len(near) == len(far)
        assert write_outline(got, z.uuid, 0, there[k].outlines[0]) == got  # the same once more: not a byte


def test_the_same_curve_drawn_another_way_is_no_change():
    """From another corner, or the other way round. Wrong: an outline nobody changed is written, with a restore point and an entry in the history."""
    t = Pcb(layers=2).pour("GND", "B.Cu", PLACE).text()
    u = only(t).uuid
    t = write_outline(t, u, 0, wavy(3))
    ps = only(t).outlines[0].pieces
    for other in (ps[2:] + ps[:2], tuple(Piece(p.end, p.start, p.mid) for p in reversed(ps))):
        assert write_outline(t, u, 0, Outline(other)) == t
    assert write_outline(t, u, 0, wavy(4)) != t


def test_a_circle_in_one_arc_is_read_whole_and_left_alone():
    """KiCad writes a round pour as a single arc that ends where it begins. Radius 5: an area of 25 pi. Wrong: a circle is read as a point."""
    t = Pcb(layers=2).pour("GND", "B.Cu").text()
    a, b = t.index("(pts", t.index("(polygon")), t.index("\t\t)\n", t.index("(polygon"))
    t = t[:a] + "(pts (arc (start 10 15) (mid 20 15) (end 10 15)))\n" + t[b:]
    o = only(t).outlines[0]
    assert len(o.pieces) == 2 and check.area(o).area == pytest.approx(25 * math.pi, rel=0.01)
    assert write_outline(t, only(t).uuid, 0, o) == t
    whole = Outline((Piece((10, 15), (10, 15), (20, 15)),))
    assert as_written(whole) == o


def test_a_cut_out_of_the_zone_stays():
    """The second polygon of a zone is a hole in it. Wrong: a new outer edge fills the hole, or replaces it."""
    t = Pcb(layers=2).pour("GND", "B.Cu", PLACE).text()
    i = t.index("\t\t(filled_polygon")
    t = t[:i] + "\t\t(polygon\n\t\t\t(pts\n\t\t\t\t(xy 12 12) (xy 18 12) (xy 18 18) (xy 12 18)\n\t\t\t)\n\t\t)\n" + t[i:]
    z = only(t)
    assert only(write_outline(t, z.uuid, 0, rounded(PLACE, 2))).outlines == (as_written(rounded(PLACE, 2)), z.outlines[1])


@pytest.mark.parametrize("bad", [Outline(()), Outline((Piece((0, 0), (5, 0)), Piece((5, 0), (0, 0)))), Outline((Piece((0, 0), (5, 0)), Piece((5, 1), (0, 5)), Piece((0, 5), (0, 0)))),
                                 Outline((Piece((0, 0), (math.nan, 0)), Piece((math.nan, 0), (0, 5)), Piece((0, 5), (0, 0))))], ids=["empty", "a line", "open", "no number"])
def test_what_is_no_outline_is_refused(bad):
    """Wrong: a board KiCad cannot open, or a zone without an inside."""
    t = Pcb(layers=2).pour("GND", "B.Cu").text()
    with pytest.raises(WriteRefused):
        write_outline(t, only(t).uuid, 0, bad)


def test_a_zone_on_the_solder_mask_is_no_pour():
    """Wrong: it is offered, and there is no copper layer to judge it on."""
    t = Pcb(layers=2).pour("GND", "B.Cu").text()
    i = t.index("(zone")
    assert "F.Mask" in only(t[:i] + t[i:].replace('(layer "B.Cu")', '(layer "F.Mask")', 1)).why_not


@pytest.mark.parametrize("add, word", [("(keepout (tracks allowed) (copperpour not_allowed))", "rule area"), ("(attr (teardrop (type padvia)))", "teardrop"), ("(locked yes)", "locked"), ("", "")])
def test_zones_that_are_not_to_be_reshaped_say_why(add, word):
    """Wrong: the user bends a rule area for looks and vias are allowed where they were not."""
    t = Pcb(layers=2).pour("GND", "B.Cu").text()
    i = t.index("\t\t(polygon")
    why = only(t[:i] + f"\t\t{add}\n" + t[i:]).why_not
    assert word in why and bool(why) == bool(word)


# ---- what stands against an outline ---------------------------------------------------------------------


def test_an_outline_crosses_itself_or_only_touches():
    """KiCad joins a hole to the edge by a slit there and back, and that is no fault. A bow tie is, and so is a ring that goes round twice.
    Wrong: every zone with a cut-out is refused, or KiCad gets a zone with an undefined inside."""
    slit = straight([(0, 0), (20, 0), (20, 20), (0, 20), (0, 10), (5, 10), (5, 15), (10, 15), (10, 5), (5, 5), (5, 10), (0, 10)])
    bow = straight([(0, 0), (20, 20), (20, 0), (0, 20)])
    twice = straight([(0, 0), (20, 0), (20, 20), (0, 20), (0, 5), (15, 5), (15, 15), (-5, 15), (-5, 0)])
    free = {"B.Cu": Context(box(-50, -50, 50, 50), Polygon(), (), ())}
    assert check.problems(slit, slit, free) == [] and "crosses itself" in check.problems(slit, bow, free)[0] and "crosses itself" in check.problems(slit, twice, free)[0]
    assert check.problems(slit, Outline(tuple(Piece(p.end, p.start) for p in reversed(slit.pieces))), free) == []  # the same, drawn the other way round
    assert check.problems(bow, bow, free) == []  # it is so on the board already


def test_only_new_ground_is_judged_and_on_every_layer():
    """The pour was drawn 5 mm over the board's left edge, as many are. Rounding its corners is fine; moving its right side over the other
    edge is not, nor onto copper that is on one layer only. Wrong: an old overlap blocks the zone for ever, or a fault on the other layer is missed."""
    board, part = box(0, 0, 40, 30), box(32, 10, 35, 20)
    near = {"F.Cu": Context(board, Polygon(), (), ()), "B.Cu": Context(board, part, (), ())}
    old = straight([(-5, 5), (30, 5), (30, 25), (-5, 25)])
    assert check.problems(old, rounded([(-5, 5), (30, 5), (30, 25), (-5, 25)], 3), near) == []
    (said,) = check.problems(old, straight([(-5, 5), (36, 5), (36, 25), (-5, 25)]), near)
    assert "keep off" in said and "B.Cu" in said and "F.Cu" not in said
    (said,) = check.problems(old, straight([(-5, 5), (30, 5), (45, 7), (30, 9), (30, 25), (-5, 25)]), near)
    assert "leaves" in said and "F.Cu, B.Cu" in said


# ---- in the real KiCad ----------------------------------------------------------------------------------


def copper(path, net):
    return unary_union([g for z in load_board(path).zones if z.net == net for gs in z.fills.values() for g in gs])


@needs_kicad
@pytest.mark.kicad
def test_kicad_fills_an_outline_with_arcs_to_the_arc(tmp_path):
    """25 x 20 mm with corners of radius 4: 500 mm² less 4² (4 - pi). KiCad fills that and gives the same outline back when it saves. Wrong: it reads the
    arcs as corners, or moves them."""
    t = Pcb(layers=2).pour("GND", "B.Cu", PLACE).text()
    p = tmp_path / "b.kicad_pcb"
    p.write_text(write_outline(t, only(t).uuid, 0, rounded(PLACE, 4)))
    refill(p)
    assert copper(p, "GND").area == pytest.approx(500 - 16 * (4 - math.pi), abs=0.05)
    assert only(p.read_text()).outlines == (as_written(rounded(PLACE, 4)),)


@needs_kicad
@pytest.mark.kicad
def test_kicad_gives_any_outline_back_as_it_was_written(tmp_path):
    """The roll back tells by the points, in their order, whether a zone was edited since. Wrong: KiCad saving once is taken for an edit, and
    the user cannot undo."""
    b = Pcb(layers=2)
    outlines = [wavy(s) for s in range(12)]
    for _ in outlines:
        b.pour("GND", "B.Cu")
    t = b.text()
    ids = [z.uuid for z in read_zones(t)]
    for u, o in zip(ids, outlines):
        t = write_outline(t, u, 0, o)
    p = tmp_path / "b.kicad_pcb"
    p.write_text(t)
    refill(p)
    got = {z.uuid: z.outlines[0] for z in read_zones(p.read_text())}
    assert all(got[u] == as_written(o) for u, o in zip(ids, outlines))


def grown() -> tuple[Pcb, Outline]:
    """Ground on the left half of the bottom, a clock 5 mm beyond its edge, and an outline that takes the clock in."""
    b = Pcb(layers=2).pour("GND", "B.Cu", [(2, 2), (20, 2), (20, 28), (2, 28)]).pour("+5V", "F.Cu", PLACE)
    b.track("CLK", "B.Cu", (25, 8), (25, 22))
    return b, rounded([(2, 2), (30, 2), (30, 28), (2, 28)], 2)


@needs_kicad
@pytest.mark.kicad
def test_a_pour_that_grows_is_filled_and_keeps_clear(tmp_path):
    """28 x 26 mm less the corners and less the clock with its clearance. The pour on the other side of the board does not change by a byte.
    Wrong: no copper where the outline grew, copper on the clock, or half the file rewritten."""
    b, new = grown()
    p = b.save(tmp_path)
    ground, supply = (next(z for z in read_zones(p.read_text()) if z.net == n) for n in ("GND", "+5V"))
    c = check.candidate(p, ground.uuid, 0, new)
    q = tmp_path / "after.kicad_pcb"
    q.write_text(c.text)
    got, clock = copper(q, "GND"), LineString([(25, 8), (25, 22)]).buffer(0.1)
    want = 28 * 26 - 4 * (4 - math.pi) - clock.buffer(CLEARANCE).area
    assert c.filled == "kicad" and got.area == pytest.approx(want, abs=0.3) and got.distance(clock) >= CLEARANCE - 1e-3
    assert set(c.zones) == {ground.uuid} and supply.uuid in c.text
    lost = {l for l in p.read_text().splitlines() if "xy" not in l} - set(c.text.splitlines())
    assert not lost


@needs_kicad
@pytest.mark.kicad
def test_a_neighbour_gives_way(tmp_path):
    """The supply's pour fills what ground leaves of the same layer; ground comes first. When ground grows into it, both fills must
    change, or they lie on each other. Wrong: a short between ground and the supply until somebody presses B."""
    b = Pcb(layers=2).pour("GND", "B.Cu", [(2, 2), (20, 2), (20, 28), (2, 28)]).pour("+5V", "B.Cu", [(1, 1), (39, 1), (39, 29), (1, 29)])
    t = b.text()
    ground = next(z for z in read_zones(t) if z.net == "GND").uuid
    i = t.index(ground)
    t = t[:i] + t[i:].replace("(hatch edge 0.5)", "(hatch edge 0.5)\n\t\t(priority 1)", 1)
    p = b.save(tmp_path)
    p.write_text(t)
    refill(p)
    c = check.candidate(p, ground, 0, straight([(2, 2), (30, 2), (30, 28), (2, 28)]))
    p.write_text(c.text)
    assert len(c.zones) == 2 and copper(p, "GND").distance(copper(p, "+5V")) >= CLEARANCE - 1e-3 and copper(p, "GND").contains(Point(27, 15))


@needs_kicad
@pytest.mark.kicad
@pytest.mark.parametrize("open_already", [False, True])
@pytest.mark.parametrize("kind", ["pad", "via"])
def test_a_corner_pulled_back_off_what_it_connected_is_an_error(tmp_path, kind, open_already):
    """Ground reaches the pad or via at (3.5, 3.5) by the pour alone. A corner of radius 9 turns about (11, 11) and passes 10.6 - 9 = 1.6 mm inside of
    it: it hangs free. KiCad may only count open connections for each net, and it does not count a via as open at all; where ground
    has a gap elsewhere already, nothing may look new. Rounded by 1 mm the corner still covers it, and nothing is wrong. Wrong: a prettier
    corner takes the ground from a part."""
    b = Pcb(layers=2).part("J1", "X", "Connector:P", (15, 15), [("1", (0, 0), (1.6, 1.6), "GND", "GND", "passive", 0.8)])
    if kind == "pad":
        b.part("J2", "X", "Connector:P", (3.5, 3.5), [("1", (0, 0), (1.2, 1.2), "GND", "GND", "passive", 0.6)])
    else:
        b.via("GND", (3.5, 3.5)).track("GND", "F.Cu", (3.5, 3.5), (3.5, 8)).part("J2", "X", "Connector:P", (3.5, 8.5), [("1", (0, 0), (1.2, 1.2), "GND", "GND")])
    if open_already:
        b.part("J3", "X", "Connector:P", (35, 15), [("1", (0, 0), (1.6, 1.6), "GND", "GND", "passive", 0.8)])
    corners = [(2, 2), (24, 2), (24, 28), (2, 28)]
    p = b.pour("GND", "B.Cu", corners).save(tmp_path, roles={"GND": "ground"})
    refill(p)
    for r, bad in ((1, False), (9, True)):
        c = check.candidate(p, only(p.read_text()).uuid, 0, rounded(corners, r))
        check.check(p, c)
        assert c.filled == "kicad" and bool(c.errors) == bad and not c.by_refill, c.errors
        assert not bad or any("onnect" in e for e in c.errors)


def test_without_kicads_python_the_old_fill_is_only_cut(tmp_path, monkeypatch):
    """Nobody knows then what may be filled, so there is no new copper at all, none outside the new outline, and the answer says "cut".
    Wrong: copper drawn over a clock on a guess."""
    monkeypatch.setattr(check, "_kicad_python", lambda: None)
    b, new = grown()
    p = b.save(tmp_path)
    was = copper(p, "GND")
    c = check.candidate(p, next(z for z in read_zones(p.read_text()) if z.net == "GND").uuid, 0, new)
    p.write_text(c.text)
    now = copper(p, "GND")
    assert c.filled == "cut" and now.difference(was.buffer(1e-4)).is_empty and now.difference(check.area(new).buffer(1e-3)).is_empty
    assert now.area == pytest.approx(18 * 26 - 2 * (4 - math.pi), abs=0.1)  # both corners on the left are round now
