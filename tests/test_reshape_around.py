"""What surrounds a zone, and mirroring its outline. Each board is written from plain numbers, and what must come out is worked out from those."""

import math
import re

import pytest
from boards import CLEARANCE, Pcb
from shapely.affinity import rotate, scale, translate
from shapely.geometry import Point, Polygon, box

from emc_advisor.board import load_board
from emc_advisor.reshape.around import MirrorError, context, mirror, mirrored
from emc_advisor.reshape.types import Axis, Outline, Piece

EDGE = 0.3  # what boards.Pcb writes into the project
R0603 = "Resistor_SMD:R_0603_1608Metric"


# ---- describing, with no help from the tool --------------------------------------------------------------


def circle(p: Piece):
    """(centre, radius) through the three points of an arc."""
    (ax, ay), (bx, by), (cx, cy) = p.start, p.mid, p.end
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    a, b, c = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    m = ((a * (by - cy) + b * (cy - ay) + c * (ay - by)) / d, (a * (cx - bx) + b * (ax - cx) + c * (bx - ax)) / d)
    return m, math.dist(m, p.start)


def points(p: Piece, n=200):
    if p.mid is None:
        return [p.start, p.end]
    m, r = circle(p)
    a, b, c = (math.atan2(q[1] - m[1], q[0] - m[0]) for q in (p.start, p.mid, p.end))
    turn = (c - a) % math.tau
    if (b - a) % math.tau > turn:
        turn -= math.tau
    return [(m[0] + r * math.cos(a + turn * k / n), m[1] + r * math.sin(a + turn * k / n)) for k in range(n + 1)]


def area(o: Outline) -> Polygon:
    for p, q in zip(o.pieces, o.pieces[1:] + o.pieces[:1]):
        assert math.dist(p.end, q.start) < 1e-9, "not closed"
    return Polygon([q for p in o.pieces for q in points(p)[:-1]])


def straight(*pts) -> Outline:
    return Outline(tuple(Piece(a, b) for a, b in zip(pts, pts[1:] + pts[:1])))


def rounded(x0, y0, x1, y1, r) -> list:
    """A rectangle with round corners, as (start, end, mid or None), clockwise on the screen from the upper left."""
    k = r * (1 - math.sqrt(0.5))
    return [((x0 + r, y0), (x1 - r, y0), None), ((x1 - r, y0), (x1, y0 + r), (x1 - k, y0 + k)), ((x1, y0 + r), (x1, y1 - r), None), ((x1, y1 - r), (x1 - r, y1), (x1 - k, y1 - k)),
            ((x1 - r, y1), (x0 + r, y1), None), ((x0 + r, y1), (x0, y1 - r), (x0 + k, y1 - k)), ((x0, y1 - r), (x0, y0 + r), None), ((x0, y0 + r), (x0 + r, y0), (x0 + k, y0 + k))]


def edges(shapes: list, circles=()) -> str:
    xy = lambda p: f"{p[0]:.6f} {p[1]:.6f}"  # noqa: E731
    out = [f'\t(gr_{"arc" if m else "line"} (start {xy(a)}) {f"(mid {xy(m)}) " if m else ""}(end {xy(b)}) (stroke (width 0.05) (type default)) (layer "Edge.Cuts"))\n' for a, b, m in shapes]
    return "".join(out) + "".join(f'\t(gr_circle (center {xy(c)}) (end {xy((c[0] + r, c[1]))}) (stroke (width 0.05) (type default)) (fill no) (layer "Edge.Cuts"))\n' for c, r in circles)


def saved(b: Pcb, folder, shapes=None, circles=(), change=lambda s: s):
    """The board, with another drawing on Edge.Cuts if given."""
    path = b.save(folder)
    text = path.read_text()
    if shapes:
        text = re.sub(r"\t\(gr_line\n.*?\n\t\)\n", "", text, flags=re.S)
        text = text.replace("\t(embedded_fonts no)", edges(shapes, circles) + "\t(embedded_fonts no)")
    path.write_text(change(text))
    return load_board(path)


def around(board, net="GND", nth=0, layer="F.Cu"):
    z = [z for z in board.zones if z.net == net and not z.keepout][nth]
    return context(board, z.uuid, layer), z


def ranks(*order):
    """Gives the zones of a file these priorities, in the order they stand there."""
    def change(text):
        parts = text.split("\t\t(hatch edge 0.5)\n")
        return parts[0] + "".join(f"\t\t(hatch edge 0.5)\n\t\t(priority {k})\n{p}" for k, p in zip(order, parts[1:]))
    return change


# ---- where the outline may be ----------------------------------------------------------------------------


def test_inside_keeps_the_edge_clearance_from_edges_and_cut_outs(tmp_path):
    """Copper has to keep 0.3 mm from every edge of the board, also from a hole milled into it. Measured to the true arcs. Wrong: an
    outline allowed too near to a round edge because that was taken for a run of chords."""
    b = Pcb(40, 30).pour("GND", "F.Cu", [(1, 1), (39, 1), (39, 29), (1, 29)])
    c, _ = around(saved(b, tmp_path, rounded(0, 0, 40, 30, 5), [((20, 15), 3)]))
    want = box(5, 5, 35, 25).buffer(5 - EDGE, quad_segs=500).difference(Point(20, 15).buffer(3 + EDGE, quad_segs=500))
    assert c.inside.difference(want).area < 5e-3  # over 130 mm of edge that is less than 0.1 µm
    assert want.difference(c.inside).area < 0.3
    assert c.inside.distance(Point(20, 15)) >= 3 + EDGE - 5e-4  # what KiCad forgives


def test_the_drawn_outline_is_always_allowed(tmp_path):
    """A pour lies over other nets' pads and tracks, and the fill goes round them. Those are no news. Wrong: ``avoid`` holds what the outline
    covers already, and every ground pour of the world is refused."""
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (25, 5), (25, 25), (5, 25)]).track("SIG", "F.Cu", (10, 15), (35, 15)).via("SIG", (10, 15))
    c, z = around(saved(b, tmp_path))
    assert c.avoid.intersection(z.outline).area < 1e-9
    assert c.avoid.intersects(Point(30, 15)) and not c.avoid.intersects(Point(12, 15))


@pytest.mark.parametrize("where, taken", [((30, 15 + 0.1 + CLEARANCE - 0.01), True), ((30, 15 + 0.1 + CLEARANCE + 0.01), False)])
def test_new_ground_keeps_the_clearance(tmp_path, where, taken):
    """A track 0.2 mm wide needs 0.1 + 0.2 mm from its middle."""
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (25, 5), (25, 25), (5, 25)]).track("SIG", "F.Cu", (27, 15), (35, 15))
    c, _ = around(saved(b, tmp_path))
    assert c.avoid.intersects(Point(where)) == taken


def test_the_strictest_clearance_counts(tmp_path):
    """The zone asks for 0.7 mm to everything, one pad for 1.2 mm. KiCad takes the larger."""
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (20, 5), (20, 25), (5, 25)])
    b.part("R1", "1k", R0603, (28, 10), [("1", (0, 0), (1, 1), "A")]).part("R2", "1k", R0603, (28, 20), [("1", (0, 0), (1, 1), "B", "", "passive", 0.0, 1.2)])
    c, _ = around(saved(b, tmp_path, change=lambda s: s.replace(f"(clearance {CLEARANCE})\n\t\t)\n\t\t(min_thickness", "(clearance 0.7)\n\t\t)\n\t\t(min_thickness")))
    for y, gap in ((10, 0.7), (20, 1.2)):
        assert c.avoid.intersects(Point(27.5 - gap + 0.01, y)) and not c.avoid.intersects(Point(27.5 - gap - 0.01, y))


@pytest.mark.parametrize("net, layer, taken", [("GND", "F.Cu", False), ("SIG", "B.Cu", False), ("SIG", "F.Cu", True)])
def test_only_other_nets_on_this_layer_count(tmp_path, net, layer, taken):
    c, _ = around(saved(Pcb().pour("GND", "F.Cu", [(5, 5), (25, 5), (25, 25), (5, 25)]).track(net, layer, (27, 15), (35, 15)), tmp_path))
    assert c.avoid.intersects(Point(30, 15)) == taken


@pytest.mark.parametrize("order, over, taken", [((0, 1), False, True), ((1, 0), False, True), ((0, 1), True, False), ((1, 0), True, False), ((0, 0), True, True)])
def test_priority_settles_an_overlap_and_nothing_else(tmp_path, order, over, taken):
    """Two pours of different nets. Side by side, neither may take the other's ground, whoever comes first. Where the outlines overlap already, the
    priority says who gives way and goes on doing so. With equal priorities nothing says it, and KiCad reports the overlap. Wrong: an island
    in a ground pour that may not move at all because it is surrounded; or a pour that eats its neighbour."""
    other = [(19 if over else 22, 5), (35, 5), (35, 25), (19 if over else 22, 25)]
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (20, 5), (20, 25), (5, 25)], filled=False).pour("+5V", "F.Cu", other, filled=False)
    c, _ = around(saved(b, tmp_path, change=ranks(*order)))
    assert c.avoid.intersects(Point(28, 15)) == taken


@pytest.mark.parametrize("ban, taken", [("copperpour", True), ("tracks", False)])
def test_a_rule_area_against_pours(tmp_path, ban, taken):
    area = f'\t(zone (net 0) (net_name "") (layer "F.Cu") (uuid "aa") (hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.25) (keepout ({ban} not_allowed)) (polygon (pts (xy 27 5) (xy 35 5) (xy 35 25) (xy 27 25))))\n'
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (25, 5), (25, 25), (5, 25)])
    c, _ = around(saved(b, tmp_path, change=lambda s: s.replace("\t(embedded_fonts no)", area + "\t(embedded_fonts no)")))
    assert c.avoid.intersects(Point(28, 15)) == taken


# ---- what to run alongside -------------------------------------------------------------------------------


def test_a_square_pour_is_shown_the_round_corners_of_its_board(tmp_path):
    """The picture this helper is for: the pour's corner goes round the same centre as the board's. The outline is square, so nothing of it runs
    in the direction of the arc. Wrong: arcs handed over as chords, or left out."""
    b = Pcb(40, 30).pour("GND", "F.Cu", [(.5, .5), (39.5, .5), (39.5, 29.5), (.5, 29.5)])
    c, _ = around(saved(b, tmp_path, rounded(0, 0, 40, 30, 5)))
    got = [g for g in c.guides if g.what == "board edge"]
    arcs = [circle(g.piece) for g in got if g.piece.mid]
    assert len(got) == 8 and sorted((round(x, 2), round(y, 2)) for (x, y), _ in arcs) == [(5, 5), (5, 25), (35, 5), (35, 25)]
    assert all(r == pytest.approx(5, abs=0.005) for _, r in arcs)


def test_running_at_the_gap_is_allowed(tmp_path):
    """Whoever keeps the gap of a guide stays inside and off ``avoid``, and the zone lies on the right of every guide as seen on the screen."""
    b = Pcb(40, 30).pour("GND", "F.Cu", [(.5, .5), (20, .5), (20, 29.5), (.5, 29.5)]).track("SIG", "F.Cu", (20.6, 4), (20.6, 26))
    c, z = around(saved(b, tmp_path, rounded(0, 0, 40, 30, 5)))
    assert {g.what for g in c.guides} == {"board edge", "track SIG"}
    for g in c.guides:
        pts = points(g.piece, 2)
        p, a, e = pts[len(pts) // 2] if g.piece.mid else tuple((u + v) / 2 for u, v in zip(*pts)), g.piece.start, g.piece.end
        n = math.dist(a, e)
        right = (-(e[1] - a[1]) / n, (e[0] - a[0]) / n)
        at = Point(p[0] + right[0] * g.gap, p[1] + right[1] * g.gap)
        assert at.within(c.inside) and not at.intersects(c.avoid) and at.distance(z.outline) < 1


def test_a_track_stands_for_its_edge_and_its_whole_length(tmp_path):
    """Three pieces of track in one line are one edge. What the pour runs along is the copper's edge, half a width from the middle."""
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (20, 5), (20, 25), (5, 25)]).track("SIG", "F.Cu", (20.8, 6), (20.8, 12), (20.8, 13), (20.8, 24), width=0.4)
    c, _ = around(saved(b, tmp_path))
    (g,) = [g for g in c.guides if g.what == "track SIG"]
    assert sorted((g.piece.start, g.piece.end)) == [pytest.approx((20.6, 6)), pytest.approx((20.6, 24))]
    assert CLEARANCE < g.gap < CLEARANCE + 0.05


@pytest.mark.parametrize("what", ["behind", "under", "across", "own"])
def test_what_is_no_edge_to_follow(tmp_path, what):
    """A track behind another one, one that the pour lies over, one across its edge, one of its own net."""
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (20, 5), (20, 25), (5, 25)])
    if what == "behind":
        b.track("NEAR", "F.Cu", (20.6, 5), (20.6, 25))
    line = {"behind": ((21.2, 5), (21.2, 25)), "under": ((19, 7), (19, 23)), "across": ((15, 15), (30, 15)), "own": ((20.6, 5), (20.6, 25))}[what]
    b.track("GND" if what == "own" else "SIG", "F.Cu", *line)
    c, _ = around(saved(b, tmp_path))
    assert not [g for g in c.guides if g.what in ("track SIG", "track GND")]


def test_a_row_of_pads_and_a_neighbouring_zone(tmp_path):
    """Pads side by side make an edge, along the side that faces the pour. So does the outline of the pour next door, but not its far side."""
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (20, 5), (20, 25), (5, 25)]).pour("+5V", "F.Cu", [(4, 25.4), (21, 25.4), (21, 27), (4, 27)])
    b.part("U1", "CHIP", "Package_SO:SOIC-8", (21, 10), [(str(i), (0, 1.27 * i), (1, .6), f"N{i}") for i in range(6)])
    c, _ = around(saved(b, tmp_path, change=ranks(0, 1)))
    row, zone = ([g.piece for g in c.guides if g.what == w] for w in ("pads U1", "zone +5V"))
    assert len(row) == len(zone) == 1
    assert [row[0].start[0], row[0].end[0], zone[0].start[1], zone[0].end[1]] == pytest.approx([20.5, 20.5, 25.4, 25.4])


def test_there_are_few_guides(tmp_path):
    """A list for a person and for a fit, not a catalogue. The longest and nearest are in it."""
    b = Pcb(200, 60).pour("GND", "F.Cu", [(.5, .5), (199.5, .5), (199.5, 30), (.5, 30)])
    for i in range(48):
        b.track(f"S{i}", "F.Cu", (2 + 4 * i, 30.5), (5.5 + 4 * i, 30.5))
    c, _ = around(saved(b, tmp_path))
    assert len(c.guides) <= 24 and sum(g.what == "board edge" for g in c.guides) == 3


# ---- the board's symmetry --------------------------------------------------------------------------------


def lines_of(c):
    return [round(math.degrees(math.atan2(-a.direction[1], a.direction[0])) % 180) for a in c.axes]


@pytest.mark.parametrize("shape, want", [
    ([(0, 0), (40, 0), (40, 30), (0, 30)], [90, 0]),
    ([(0, 0), (30, 0), (30, 30), (0, 30)], [90, 0, 45, 135]),
    ([(0, 0), (40, 0), (40, 12), (28, 12), (28, 30), (12, 30), (12, 12), (0, 12)], [90]),  # a T
    ([(0, 0), (40, 0), (40, 30), (10, 30), (10, 12), (0, 12)], []),  # an L
    ([(0, 0), (30, 0), (40, 30), (10, 30)], []),  # its bounding box is symmetric and it is not
])
def test_the_symmetry_of_a_board_comes_from_its_shape(tmp_path, shape, want):
    b = Pcb(40, 30).pour("GND", "F.Cu", [(12, 2), (26, 2), (26, 10), (12, 10)])
    b.outline = shape
    c, _ = around(saved(b, tmp_path))
    assert lines_of(c)[:2] == want[:2] and sorted(lines_of(c)) == sorted(want)
    for a in c.axes:
        turned = rotate(scale(rotate(p := Polygon(shape), -math.degrees(math.atan2(a.direction[1], a.direction[0])), origin=a.point), 1, -1, origin=a.point),
                        math.degrees(math.atan2(a.direction[1], a.direction[0])), origin=a.point)
        assert turned.symmetric_difference(p).area < 0.5


def test_a_board_that_stands_askew_and_one_that_is_round(tmp_path):
    """A turned rectangle keeps its two lines, turned with it. A disc has any number, and two are enough to offer."""
    askew = list(rotate(box(5, 5, 35, 20), 17).exterior.coords)[:-1]
    b = Pcb().pour("GND", "F.Cu", [(18, 10), (22, 10), (22, 14), (18, 14)])
    b.outline = askew
    assert sorted(lines_of(around(saved(b, tmp_path / "a"))[0])) == [73, 163]
    c, _ = around(saved(b, tmp_path / "b", [((40, 15), (0, 15), (20, 35)), ((0, 15), (40, 15), (20, -5))]))
    assert lines_of(c) == [90, 0]


def test_a_hole_on_one_side_is_said(tmp_path):
    b = Pcb(40, 30).pour("GND", "F.Cu", [(12, 2), (26, 2), (26, 10), (12, 10)])
    c, _ = around(saved(b, tmp_path, rounded(0, 0, 40, 30, 2), [((5, 15), 1.5)]))
    assert ["differ" in a.what for a in c.axes] == [False, True] and lines_of(c) == [0, 90]


# ---- mirroring -------------------------------------------------------------------------------------------

UP = Axis((20, 15), (0, -1), "upright")
# a rounded corner on the left and a notch with an arc in it; the right side is anybody's
DRAWN = Outline((Piece((10, 5), (32, 5)), Piece((32, 5), (32, 22)), Piece((32, 22), (12, 25)), Piece((12, 25), (6, 19), (7.757359, 23.242641)),
                 Piece((6, 19), (6, 14)), Piece((6, 14), (6, 10), (8, 12)), Piece((6, 10), (10, 5))))


@pytest.mark.parametrize("axis", [UP, Axis((20, 15), (1, 0), "level"), Axis((19, 14), (math.sqrt(.5), math.sqrt(.5)), "askew")])
@pytest.mark.parametrize("keep", ["left", "right"])
def test_a_mirrored_outline_is_symmetric_and_keeps_its_side(axis, keep):
    """Half of it is as drawn, the other half is its image: worked out here on areas. Every arc is an arc of the drawing or its image, with its radius."""
    got, was = area(mirror(DRAWN, axis, keep)), area(DRAWN)
    turn = math.degrees(math.atan2(axis.direction[1], axis.direction[0]))
    flat = lambda g: rotate(translate(g, -axis.point[0], -axis.point[1]), -turn, origin=(0, 0))  # noqa: E731  # the axis along x; y down: left of it is above
    half = flat(was).intersection(box(-99, -99, 99, 0) if keep == "left" else box(-99, 0, 99, 99))
    want = half.union(scale(half, 1, -1, origin=(0, 0)))
    assert got.is_valid and flat(got).symmetric_difference(want).area < 1e-2
    radii = {round(circle(p)[1], 2) for p in DRAWN.pieces if p.mid}
    assert {round(circle(p)[1], 2) for p in mirror(DRAWN, axis, keep).pieces if p.mid} <= radii


def test_the_larger_side_is_kept_unless_told():
    """14 mm of it lie left of the axis and 12 mm right."""
    assert area(mirror(DRAWN, UP)).equals_exact(area(mirror(DRAWN, UP, "left")), 1e-9)
    wide = straight((10, 5), (35, 5), (35, 20), (10, 20))
    assert area(mirror(wide, UP)).bounds == (5, 5, 35, 20)


def test_mirroring_twice_changes_nothing():
    once = mirror(DRAWN, UP)
    assert area(mirror(once, UP)).symmetric_difference(area(once)).area < 1e-9 and len(mirror(once, UP).pieces) == len(once.pieces)
    assert area(mirrored(mirrored(DRAWN, UP), UP)).symmetric_difference(area(DRAWN)).area < 1e-9


def test_an_edge_that_crosses_squarely_stays_one_piece():
    """The axis leaves no corner behind where there is none, in straight pieces and in an arc about a point on it."""
    dome = Outline((Piece((12, 15), (28, 15), (20, 7)), Piece((28, 15), (28, 25)), Piece((28, 25), (12, 25)), Piece((12, 25), (12, 15))))
    got = mirror(dome, UP, "left")
    assert len(got.pieces) == 4 and area(got).symmetric_difference(area(dome)).area < 1e-3


def test_an_edge_on_the_axis_is_where_the_halves_join():
    got = mirror(straight((10, 5), (20, 5), (20, 25), (10, 25)), UP)
    assert area(got).equals(box(10, 5, 30, 25)) and len(got.pieces) == 4


@pytest.mark.parametrize("drawn, keep, word", [
    (straight((5, 5), (15, 5), (15, 25), (5, 25)), "larger", "one side"),
    (straight((10, 5), (20, 5), (20, 25), (10, 25)), "right", "other side"),
    (straight((5, 5), (30, 5), (30, 10), (10, 10), (10, 20), (30, 20), (30, 25), (5, 25)), "left", "hole"),
    (straight((5, 5), (30, 5), (30, 25), (5, 25), (5, 20), (25, 20), (25, 10), (5, 10)), "left", "pieces"),
    (straight((5, 10), (20, 15), (5, 20)), "larger", "point"),
])
def test_what_has_no_symmetric_form_is_an_error_in_words(drawn, keep, word):
    """Nothing is made up: no second zone, no hole filled, no piece dropped in silence."""
    with pytest.raises(MirrorError, match=word):
        mirror(drawn, UP, keep)


def test_a_zone_of_its_own_arcs_and_a_file_that_moved_on(tmp_path):
    """The zone next door has a round corner in the file: the guide is that arc. If the file no longer says what the board was read from, the board counts."""
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (20, 5), (20, 25), (5, 25)]).pour("+5V", "F.Cu", [(20.4, 5), (35, 5), (35, 25), (20.4, 25)])
    b.pours[1].outline = [(20.4, 5), (35, 5), (35, 25), (28.4, 25), (20.4, 17)]
    round_ = lambda s: re.sub(r"\(xy 28\.4 25\)\s*\(xy 20\.4 17\)", "(arc (start 28.4 25) (mid 22.743146 22.656854) (end 20.4 17))", s, count=1)  # noqa: E731
    board = saved(b, tmp_path, change=lambda s: round_(ranks(0, 1)(s)))
    ring = next(z for z in board.zones if z.net == "+5V").outline
    assert len(ring.exterior.coords) > 20  # the board has chords
    c, z = around(board, "+5V")
    assert c.inside.is_valid and c.avoid.intersection(Polygon([*points(Piece((28.4, 25), (20.4, 17), (22.743146, 22.656854))), (20.4, 5), (35, 5), (35, 25)])).area < 1e-6
    board.path.write_text("(kicad_pcb")
    assert around(load_board(board.path, data=b.text().encode()))[0].guides


def test_a_pour_drawn_as_one_circle(tmp_path):
    """KiCad may write a full circle as one arc that ends where it starts. The pour next to it is shown the circle, and the circle has surroundings too."""
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (20, 5), (20, 25), (5, 25)]).pour("+5V", "F.Cu", [(24.4, 5), (35, 5), (35, 25)], filled=False)
    ring = lambda s: re.sub(r"\(xy 24\.4 5\)\s*\(xy 35 5\)\s*\(xy 35 25\)", "(arc (start 20.4 15) (mid 32.4 15) (end 20.4 15))", s, count=1)  # noqa: E731
    board = saved(b, tmp_path, change=lambda s: ring(ranks(0, 1)(s)))
    c, _ = around(board)
    assert c.avoid.intersects(Point(26.4, 15)) and not c.avoid.intersects(Point(26.4, 15 - 6 - CLEARANCE - 0.02))
    c, _ = around(board, "+5V")
    assert c.avoid.intersects(Point(19, 15)) and not c.avoid.intersects(Point(21, 15))


def test_a_zone_without_area_is_refused_and_stops_nobody(tmp_path):
    """Files hold outlines that enclose nothing. They have no surroundings to ask for, and the zones beside them do."""
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (20, 5), (20, 25), (5, 25)]).pour("+5V", "F.Cu", [(22, 5), (30, 5), (26, 5)], filled=False)
    board = saved(b, tmp_path)
    assert around(board)[0].guides is not None
    with pytest.raises(ValueError):
        around(board, "+5V")


def test_teardrops_are_never_followed(tmp_path):
    """KiCad draws them again by itself. They are copper all the same: new ground keeps clear of them."""
    b = Pcb().pour("GND", "F.Cu", [(5, 5), (20, 5), (20, 25), (5, 25)]).pour("SIG", "F.Cu", [(20.4, 5), (23, 5), (23, 25), (20.4, 25)])
    c, _ = around(saved(b, tmp_path, change=lambda s: ranks(0, 1)(s).replace("(priority 1)", "(priority 1) (attr (teardrop (type padvia)))")))
    assert not [g for g in c.guides if g.what == "zone SIG"] and c.avoid.intersects(Point(22, 15))
