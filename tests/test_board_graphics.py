"""Copper drawn as graphics and given a net is copper of that net."""

import pytest

from emc_advisor.analysis import analyse, unfilled_zones
from emc_advisor.board import load_board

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


def test_graphics_without_a_net_or_off_the_copper_change_nothing(tmp_path):
    a = load_board(drawn(tmp_path, name="a"))
    b = load_board(drawn(tmp_path, shape("poly", SQUARE, fill="yes", net=""), shape("line", "(start 1 1) (end 2 2)", 0.3, net='(net "")', uid="x"), shape("poly", SQUARE, fill="yes", layer="F.SilkS", uid="y"),
                         '(gr_text "GND" (at 5 5) (layer "F.Cu") (uuid "t"))', name="b"))
    assert (len(a.tracks), len(a.zones), a.nets) == (len(b.tracks), len(b.zones), b.nets) and not any(x.graphic for x in [*b.tracks, *b.zones])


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
