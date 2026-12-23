"""Copper drawn as graphics and given a net is copper of that net."""

import pytest

from emc_advisor.analysis import analyse, unfilled_zones
from emc_advisor.board import load_board
from emc_advisor.fixes import blocked_words

from .test_fab_rules import cli, u, write  # noqa: F401  (write is a fixture)
from .test_fix_rules import gnd, kicad, legal, placer
from .test_return_path import C4, make
from .test_rules import SOLID, buck, cap, coil, context

STROKE = "(stroke (width {}) (type solid))"


def drawn(tmp_path, *shapes, name="g", planes=SOLID):
    p = make(tmp_path, C4, planes, [buck(), coil("L1", (30, 12), "BUCK_SW", "+3V3"), cap("C1", (18.5, 20), "+12V", "GND")], name=name)
    p.write_text(p.read_text().rstrip()[:-1] + "\n".join(shapes) + "\n)\n")
    return p


def shape(kind, body, width=0.0, fill="", layer="F.Cu", net='(net "+12V")', uid="gfx-1"):
    return f'(gr_{kind} {body} {STROKE.format(width)} {f"(fill {fill})" if fill else ""} (layer "{layer}") {net} (uuid "{uid}"))'


SQUARE = "(pts (xy 10 30) (xy 14 30) (xy 14 34) (xy 10 34))"


@pytest.mark.parametrize("s, area", [
    (shape("poly", SQUARE, fill="yes"), 16), (shape("poly", SQUARE, fill="solid"), 16), (shape("poly", SQUARE, 0.2, "yes"), 16 + 16 * 0.1 + 3.1416 * 0.01),
    (shape("rect", "(start 10 30) (end 14 34)", fill="yes"), 16), (shape("circle", "(center 10 30) (end 12 30)", fill="yes"), 12.566),
])
def test_a_filled_shape_is_a_fill_of_its_net(tmp_path, s, area):
    b = load_board(drawn(tmp_path, s))
    z, = [z for z in b.zones if z.graphic]
    assert (z.net, z.layers, z.outline, z.uuid) == ("+12V", ["F.Cu"], None, "gfx-1")
    assert b.zone_fill("F.Cu", {"+12V"}).area == pytest.approx(area, rel=0.01)


@pytest.mark.parametrize("s, length", [
    (shape("line", "(start 10 30) (end 14 30)", 0.3), 4), (shape("arc", "(start 10 30) (mid 12 28) (end 14 30)", 0.3), 6.283), (shape("rect", "(start 10 30) (end 14 34)", 0.3, "no"), 16),
    (shape("poly", SQUARE, 0.3, "no"), 16), (shape("circle", "(center 10 30) (end 12 30)", 0.3, "no"), 12.566), (shape("curve", "(pts (xy 10 30) (xy 11 30) (xy 13 30) (xy 14 30))", 0.3), 4),
])
def test_a_line_or_an_outline_is_a_track_of_its_net(tmp_path, s, length):
    t, = [t for t in load_board(drawn(tmp_path, s)).tracks if t.graphic]
    assert (t.net, t.layer, t.width) == ("+12V", "F.Cu", 0.3) and t.length == pytest.approx(length, rel=0.01)


def test_a_net_given_by_number_is_found(tmp_path):
    p = drawn(tmp_path)
    number = next(l.split()[1] for l in p.read_text().splitlines() if l.strip().startswith("(net ") and '"+12V"' in l)
    t, = [t for t in load_board(drawn(tmp_path, shape("line", "(start 10 30) (end 14 30)", 0.3, net=f"(net {number})"))).tracks if t.graphic]
    assert t.net == "+12V"


def test_graphics_without_a_net_or_off_the_copper_are_copper_of_no_net(tmp_path):
    a = load_board(drawn(tmp_path, name="a"))
    b = load_board(drawn(tmp_path, shape("poly", SQUARE, fill="yes", net=""), shape("line", "(start 1 1) (end 2 2)", 0.3, net='(net "")', uid="x"), shape("poly", SQUARE, fill="yes", layer="F.SilkS", uid="y"),
                         '(gr_text "GND" (at 5 5) (layer "F.Cu") (uuid "t"))', name="b"))
    assert (len(a.tracks), len(a.zones), a.nets) == (len(b.tracks), len(b.zones), b.nets) and not any(x.graphic for x in [*b.tracks, *b.zones])
    assert not a.loose and sorted(x.uuid for x in b.loose) == ["gfx-1", "t", "x"]


def test_a_drawn_plane_counts_as_reference_copper(tmp_path):
    plane = shape("rect", "(start 1 1) (end 59 39)", fill="yes", layer="In1.Cu", net='(net "GND")')
    ctx = context(drawn(tmp_path, plane, planes={}))
    assert ctx.planes["In1.Cu"].is_plane and ctx.fill("In1.Cu", frozenset({"GND"})).area == pytest.approx(58 * 38)


def test_a_drawn_shape_does_not_hide_that_zones_are_unfilled(tmp_path):
    p = drawn(tmp_path, shape("poly", SQUARE, fill="yes"), planes={"In1.Cu": [("GND", [])], "In2.Cu": [("GND", [])]})
    b, r = analyse(p)
    assert len(unfilled_zones(b)) == 2 and "No copper zone on this board is filled" in next(w for w in r["warnings"] if w["code"] == "zones_unfilled")["message"]
    assert not r["errors"] and r["board"]["counts"]["zones"] == 2


def test_a_drawn_line_cannot_be_dragged(tmp_path):
    from emc_advisor.fixes import Placer, design_rules
    from emc_advisor.moves import Mover

    ctx = context(drawn(tmp_path, shape("line", "(start 10 30) (end 14 30)", 0.3)))
    t = next(t for t in ctx.board.tracks if t.graphic)
    assert Mover(ctx, Placer(ctx, design_rules(ctx.board))).tracks[t.uuid].is_arc  # the mover leaves arcs where they are


def part(body, at="20 8 90", extra=""):
    return f'(footprint "t:logo" (layer "B.Cu") (uuid "fp-logo") (at {at}) (property "Reference" "LOGO1" (at 0 0) (layer "B.Cu") (hide yes) (uuid "ref")) {extra} {body})\n'


@cli
@pytest.mark.parametrize("body, inside, outside", [
    ('(fp_poly (pts (xy -3 -1) (xy 3 -1) (xy 3 1) (xy -3 1)) (stroke (width 0) (type solid)) (fill solid) (layer "B.Cu") (uuid "{}"))', (20, 10.5), (21.6, 8)),
    ('(fp_poly (pts (xy -3 -1) (xy 3 -1) (xy 3 1) (xy -3 1)) (stroke (width 0) (type solid)) (fill yes) (layers "B.Cu" "B.Mask") (uuid "{}"))', (20, 10.5), (21.6, 8)),
    ('(fp_line (start -3 0) (end 3 0) (stroke (width 0.3) (type solid)) (layer "B.Cu") (uuid "{}"))', (20, 10.5), (20.75, 8)),
    ('(fp_rect (start -3 -1) (end 3 1) (stroke (width 0.2) (type solid)) (fill no) (layer "B.Cu") (uuid "{}"))', (21, 10), (21.7, 8)),
    ('(fp_circle (center 0 0) (end 2 0) (stroke (width 0.2) (type solid)) (fill no) (layer "B.Cu") (uuid "{}"))', (22, 8), (20, 8)),
    ('(fp_arc (start -2 0) (mid 0 2) (end 2 0) (stroke (width 0.2) (type solid)) (layer "B.Cu") (uuid "{}"))', (22, 8), (18.5, 8)),
    ('(fp_text user "gHj" (at 0 0 90) (layer "B.Cu") (uuid "{}") (effects (font (size 1 1) (thickness 0.15)) (justify mirror)))', (20, 8), (21.7, 8)),
])
def test_copper_drawn_in_a_part_is_in_the_way(write, body, inside, outside):
    """The logo of spider-stm32h7-eth: four vias once landed on it, and KiCad called each a short."""
    p = write(part(body.format(u(90))))
    q = placer(p)
    assert {x.footprint for x in q.ctx.board.drawn} == {"LOGO1"} and not q.ctx.board.pads
    assert not legal(q, *inside) and kicad(p, gnd(*inside)) != []
    assert legal(q, *outside) and kicad(p, gnd(*outside)) == []
    blocked = q.blockers(inside, "GND", 0.6, 0.3)
    assert [b["kind"] for b in blocked] == ["drawing"] and "copper drawn in LOGO1, with no net on B.Cu" in blocked_words(q.ctx, blocked)


@cli
@pytest.mark.parametrize("body", [
    '(fp_text user "gHj" (at 0 0) (layer "B.Cu") (hide yes) (uuid "{}") (effects (font (size 1 1) (thickness 0.15)) (justify mirror)))',
    '(fp_poly (pts (xy -3 -1) (xy 3 -1) (xy 3 1) (xy -3 1)) (stroke (width 0) (type solid)) (fill solid) (layer "B.SilkS") (uuid "{}"))'])
def test_what_is_no_copper_is_not_in_the_way(write, body):
    p = write(part(body.format(u(90))))
    assert not load_board(p).loose and legal(placer(p), 20, 8) and "shorting_items" not in kicad(p, gnd(20, 8))


def test_drawn_copper_is_no_plane_and_no_conductor(tmp_path):
    plane = '(footprint "t:logo" (layer "F.Cu") (uuid "f") (at 0 0) (fp_poly (pts (xy 1 1) (xy 59 1) (xy 59 39) (xy 1 39)) (stroke (width 0) (type solid)) (fill yes) (layer "In1.Cu") (uuid "l")))'
    ctx = context(drawn(tmp_path, plane, planes={}))
    assert ctx.board.loose and "In1.Cu" not in {l for l, p in ctx.planes.items() if p.is_plane} and ctx.fill("In1.Cu", frozenset({"GND", ""})).is_empty


def test_a_trace_that_joins_drawn_copper_can_still_be_moved(tmp_path):
    """An aerial or a net tie is drawn over the pad its trace ends on."""
    from emc_advisor.fixes import Placer, design_rules
    from emc_advisor.moves import Mover
    from shapely.geometry import LineString

    p = drawn(tmp_path, shape("rect", "(start 10 30) (end 12 34)", fill="yes", net=""))
    m = Mover(c := context(p), Placer(c, design_rules(c.board)))
    line, copper = [[(11, 31), (20, 31)]], lambda y: LineString([(11, y), (20, y)]).buffer(0.1)
    assert m._legal_copper("F.Cu", "+12V", line, 0.2, set(), copper(30.5)) == ""  # it lay on the drawn copper before
    assert m._legal_copper("F.Cu", "+12V", line, 0.2, set(), copper(29)) == "too close to another net"
