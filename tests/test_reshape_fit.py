"""The outline of a zone drawn again, prettier. Whatever curve is asked for: it stays one closed outline that does not cross itself, it covers no
new ground where it may not, tidying alone stays within the tolerance, and a point goes where the user puts it or stays where it was."""

import math
import random
import sys
import types

import pytest
import shapely
from shapely.affinity import scale
from shapely.geometry import LineString, Point, Polygon, box

from emc_advisor.reshape import curves as cv
from emc_advisor.reshape.fit import CURVES, flatten, reshape
from emc_advisor.reshape.types import Axis, Context, Guide, Options, Outline, Piece

EVERY = list(CURVES)
NOWHERE = Polygon()
SLACK = 0.006  # mm: areas are made of short chords


def straight(*pts) -> Outline:
    return Outline(tuple(Piece(a, b) for a, b in zip(pts, pts[1:] + pts[:1])))


def bow(c, r, a, b, n) -> list:
    """n + 1 points of a circle from angle a to b, in degrees."""
    return [(c[0] + r * math.cos(math.radians(a + (b - a) * k / n)), c[1] + r * math.sin(math.radians(a + (b - a) * k / n))) for k in range(n + 1)]


def closed(o: Outline) -> bool:
    return all(p.end == q.start for p, q in zip(o.pieces, o.pieces[1:] + o.pieces[:1]))


def kinks(o: Outline) -> list[float]:
    """The angles in degrees between one piece and the next."""
    return [abs(math.degrees(cv.turn(cv.ends(p)[1], cv.ends(q)[0]))) for p, q in zip(o.pieces, o.pieces[1:] + o.pieces[:1])]


def star(rnd: random.Random) -> Outline:
    """Some outline without a crossing: points in order around a centre, some of them close together."""
    n = rnd.randrange(3, 30)
    angles = sorted(rnd.uniform(0, 360) for _ in range(n))
    angles = [a for a, b in zip(angles, angles[1:] + [angles[0] + 360]) if b - a > 0.5]
    while max(b - a for a, b in zip(angles, angles[1:] + [angles[0] + 360])) > 170:
        angles = sorted([*angles, rnd.uniform(0, 360)])
    size = 10 ** rnd.uniform(-0.3, 1.5)
    pts = [bow((50, 50), size * rnd.uniform(0.3, 1), a, a, 1)[0] for a in angles]
    o = straight(*pts)
    return o if flatten(o).is_valid else star(rnd)


def limits(rnd: random.Random, o: Outline) -> Context:
    """Somewhere to be and things to keep clear of, some right beside the outline, and neighbours along some of its sides."""
    area = flatten(o)
    size = math.sqrt(area.area)
    inside = area.buffer(size * rnd.choice([0, 0.02, 0.5])).union(box(50, 50, 50 + size, 50 + size))
    ring = area.exterior
    blocks = [ring.interpolate(rnd.random(), normalized=True).buffer(size * rnd.uniform(0.01, 0.2)) for _ in range(5)]
    avoid = shapely.union_all(blocks).difference(area)  # as around.py has it: only what the drawn outline does not cover
    guides = []
    for p in o.pieces:
        if rnd.random() < 0.5:
            u = cv.unit(cv.sub(p.end, p.start))
            gap = rnd.uniform(0.1, 0.6)
            off = gap + rnd.uniform(-0.2, 0.2)
            guides.append(Guide(Piece(cv.add(p.start, (u[1], -u[0]), off), cv.add(p.end, (u[1], -u[0]), off)), gap, "track /A"))
    return Context(inside, avoid, tuple(guides), ())


def new_ground(o: Outline, res: Outline) -> Polygon:
    return flatten(res).difference(flatten(o))


def allowed(o: Outline, res: Outline, ctx: Context) -> bool:
    more = new_ground(o, res)
    return more.difference(ctx.inside).buffer(-SLACK / 2).is_empty and more.intersection(ctx.avoid).buffer(-SLACK / 2).is_empty


@pytest.mark.parametrize("curve", EVERY)
def test_any_outline_stays_one_that_kicad_can_take_and_leaves_forbidden_ground_alone(curve):
    """Random outlines, limits, neighbours, numbers and pulled points. Wrong: a zone that crosses itself, or copper where there may be none."""
    rnd = random.Random(7)
    for _ in range(60):
        o = star(rnd)
        ctx = rnd.choice([None, limits(rnd, o)])
        opt = Options(curve, rnd.choice([0, 0.02, 0.1, 1]), rnd.choice([0, 0.2, 1, 30]))
        res = reshape(o, opt, ctx)
        pulled = {h.id: (h.at[0] + rnd.gauss(0, 1), h.at[1] + rnd.gauss(0, 1)) for h in res.handles if rnd.random() < 0.3}
        for r in (res, reshape(o, opt, ctx, pulled)):
            assert closed(r.outline) and flatten(r.outline).is_valid and flatten(r.outline).area > 0
            assert all(p.start != p.end for p in r.outline.pieces)
            assert ctx is None or allowed(o, r.outline, ctx)


def test_tidying_moves_nothing_further_than_the_tolerance():
    """That is what the number means. Both ways: no point of the new outline is further from the old one, and none of the old from the new."""
    rnd = random.Random(3)
    for _ in range(80):
        o, tol = star(rnd), rnd.choice([0.02, 0.1, 0.5])
        res = reshape(o, Options("clean", tol))
        a, b = flatten(o).exterior, flatten(res.outline).exterior
        far = max(shapely.hausdorff_distance(a, b, densify=0.02), shapely.hausdorff_distance(b, a, densify=0.02))
        assert far <= tol + 0.005 and res.moved_mm <= tol + 0.005
        assert res.moved_mm == pytest.approx(far, abs=0.05 * far + 0.005)


def test_what_is_tidy_already_is_left_alone():
    """A plain shape with its corners and its arc has nothing to tidy: the same points come back, to the nanometre."""
    o = Outline((Piece((0, 0), (20, 0)), Piece((20, 0), (20, 8)), Piece((20, 8), (18, 10), (18 + math.sqrt(2), 8 + math.sqrt(2))),
                 Piece((18, 10), (0, 10)), Piece((0, 10), (0, 0))))
    res = reshape(o, Options("clean"))
    assert res.moved_mm < 1e-3 and len(res.outline.pieces) == 5
    assert {p.start for p in res.outline.pieces} == {p.start for p in o.pieces}


def test_jitter_goes_and_corners_stay():
    """A rectangle drawn by a shaky hand is a rectangle: four sides, level and upright, corners at most the tolerance from where they were."""
    rnd = random.Random(1)
    shaky = lambda x, y: (x + rnd.uniform(-0.03, 0.03), y + rnd.uniform(-0.03, 0.03))  # noqa: E731
    pts = [shaky(x, 0) for x in range(0, 20)] + [shaky(20, y) for y in range(0, 10)] + [shaky(x, 10) for x in range(20, 0, -1)] + [shaky(0, y) for y in range(10, 0, -1)]
    res = reshape(straight(*pts), Options("clean"))
    assert len(res.outline.pieces) == 4
    for p, want in zip(sorted((p.start for p in res.outline.pieces), key=lambda q: (round(q[0]), round(q[1]))), [(0, 0), (0, 10), (20, 0), (20, 10)]):
        assert math.dist(p, want) < 0.1
    assert all(k == pytest.approx(90, abs=0.01) for k in kinks(res.outline))


def test_short_steps_along_a_curve_become_the_arc_they_stand_for():
    """A slot with round ends, drawn with 16 steps per end: two sides and two half circles of the radius it was made from, without a kink."""
    o = straight(*bow((20, 5), 5, -90, 90, 16), *bow((5, 5), 5, 90, 270, 16))
    res = reshape(o, Options("clean"))
    arcs = [cv.sweep(p) for p in res.outline.pieces if p.mid]
    assert len(res.outline.pieces) == 4 and len(arcs) == 2
    assert all(r == pytest.approx(5, abs=0.1) for _, r, _, _ in arcs)
    assert max(kinks(res.outline)) < 0.5


def test_a_shape_with_few_corners_is_not_taken_for_a_circle():
    """The corners of a hexagon all lie on one circle. They are corners all the same."""
    o = straight(*bow((10, 10), 5, 0, 360, 6)[:-1])
    assert not any(p.mid for p in reshape(o, Options("clean")).outline.pieces)


@pytest.mark.parametrize("curve", ["arc", "soft", "spline"])
def test_round_curves_leave_no_corner(curve):
    """Where the sides are long enough, one piece goes over into the next, and no arc is tighter than the radius asked for."""
    o = straight((0, 0), (30, 0), (30, 12), (18, 12), (18, 25), (0, 25))
    res = reshape(o, Options(curve, min_radius_mm=1))
    assert max(kinks(res.outline)) < 0.5
    assert min(cv.sweep(p)[1] for p in res.outline.pieces if p.mid) >= 0.999


def test_forty_five_has_straight_pieces_only_and_no_square_corner():
    res = reshape(straight((0, 0), (30, 0), (30, 12), (18, 12), (18, 25), (0, 25)), Options("45", min_radius_mm=1))
    assert not any(p.mid for p in res.outline.pieces)
    assert all(k == pytest.approx(45, abs=0.01) for k in kinks(res.outline))


# ---- neighbours ----

BOARD = Outline((Piece((3, 0), (27, 0)), Piece((27, 0), (30, 3), (27 + 3 * math.sqrt(0.5), 3 - 3 * math.sqrt(0.5))), Piece((30, 3), (30, 20)),
                 Piece((30, 20), (0, 20)), Piece((0, 20), (0, 3)), Piece((0, 3), (3, 0), (3 - 3 * math.sqrt(0.5), 3 - 3 * math.sqrt(0.5)))))


def beside_the_edge(gap=0.5) -> Context:
    return Context(flatten(BOARD).buffer(-gap, quad_segs=64), NOWHERE, tuple(Guide(p, gap, "board edge") for p in BOARD.pieces), ())


@pytest.mark.parametrize("curve", ["clean", "arc", "soft"])
def test_a_side_that_nearly_keeps_a_gap_keeps_it_and_so_does_the_round_corner(curve):
    """Drawn by hand 0.6 to 0.7 mm from the board edge where 0.5 mm is the gap. Then along the edge the gap is 0.5 mm, also round the board's corner:
    that takes an arc with the same centre. The side across the middle has no neighbour and stays."""
    o = straight((0.6, 1.5), (1.5, 0.62), (28.6, 0.7), (29.4, 1.5), (29.35, 12), (0.65, 12))
    res = reshape(o, Options(curve), beside_the_edge())
    edge, got = flatten(BOARD).exterior, flatten(res.outline).exterior
    upper = [Point(p) for p in shapely.get_coordinates(shapely.segmentize(got, 0.2)) if p[1] < 9]
    assert all(edge.distance(p) == pytest.approx(0.5, abs=0.01) for p in upper)
    assert max(y for _, y in got.coords) == pytest.approx(12, abs=0.001)
    assert any("board edge" in n for n in res.notes)


def test_without_follow_the_neighbour_changes_nothing():
    o = straight((0.7, 4), (29.3, 4), (29.3, 12), (0.7, 12))
    assert reshape(o, Options("clean", follow=False), beside_the_edge()).outline == reshape(o, Options("clean")).outline


def test_a_far_neighbour_is_not_followed():
    """2 mm away with a gap of 0.5 mm was never meant to run alongside."""
    o = straight((2, 4), (28, 4), (28, 12), (2, 12))
    assert reshape(o, Options("clean"), beside_the_edge()).moved_mm == 0


def test_one_thing_in_the_way_does_not_stop_the_rest():
    """A pad stands where one inner corner would be filled by its round. That corner gives way, the other corners are round all the same."""
    o = straight((0, 0), (30, 0), (30, 12), (18, 12), (18, 25), (0, 25))
    pad = Point(18.15, 12.15).buffer(0.1)
    free = reshape(o, Options("arc", min_radius_mm=2), Context(box(-1, -1, 40, 40), NOWHERE, (), ()))
    res = reshape(o, Options("arc", min_radius_mm=2), Context(box(-1, -1, 40, 40), pad, (), ()))
    assert flatten(free.outline).intersects(pad) and flatten(res.outline).intersection(pad).area < 1e-3
    assert sum(cv.sweep(p)[1] == pytest.approx(2, abs=0.001) for p in res.outline.pieces if p.mid) == 5
    assert any("keep clear" in n for n in res.notes)


def test_a_zone_drawn_past_the_board_can_still_be_reshaped():
    """Many zones reach over the edge, and KiCad cuts the fill. That part stays where it was drawn, and it is said."""
    o = straight((-2, -2), (32, -2), (32, 12), (-2, 12))
    res = reshape(o, Options("arc", min_radius_mm=1), beside_the_edge())
    assert sum(p.mid is not None for p in res.outline.pieces) == 4 and flatten(res.outline).bounds == pytest.approx((-2, -2, 32, 12), abs=0.001)
    assert any("already drawn past" in n for n in res.notes)


# ---- points to pull ----

ROOM = straight((0, 0), (30, 0), (30, 20), (0, 20))
SHAPE = straight((0, 0), (30, 0), (30, 12), (18, 12), (18, 25), (0, 25))


@pytest.mark.parametrize("curve", EVERY)
def test_a_corner_goes_where_it_is_put(curve):
    was = reshape(ROOM, Options(curve, min_radius_mm=1))
    h = next(h for h in was.handles if h.at == (30, 20))
    now = reshape(ROOM, Options(curve, min_radius_mm=1), None, {h.id: (33, 24)})
    assert {x.id: x.at for x in now.handles}[h.id] == (33, 24)
    assert flatten(now.outline).area > flatten(was.outline).area
    assert {x.id for x in now.handles} == {x.id for x in was.handles}


def test_a_pulled_round_goes_through_the_point_and_stays_round():
    was = reshape(ROOM, Options("arc", min_radius_mm=1))
    h = next(h for h in was.handles if h.kind == "radius" and h.at[0] > 20 and h.at[1] > 10)
    now = reshape(ROOM, Options("arc", min_radius_mm=1), None, {h.id: (28, 18)})
    assert flatten(now.outline).exterior.distance(Point(28, 18)) < 0.003
    assert max(kinks(now.outline)) < 0.5


def test_a_pulled_arc_goes_through_the_point():
    o = straight((0, 0), (8, 0), *bow((8, 4), 4, -90, 90, 18)[1:-1], (8, 8), (0, 8))
    was = reshape(o, Options("clean"))
    (h,) = (h for h in was.handles if h.kind == "arc")
    now = reshape(o, Options("clean"), None, {h.id: (14, 4)})
    assert flatten(now.outline).exterior.distance(Point(14, 4)) < 0.003


def test_a_pull_that_may_not_be_is_refused_and_said_and_the_others_are_done():
    """One corner is pulled over a keepout, one across the opposite side, one to a free place."""
    ctx = Context(box(-10, -10, 50, 50), box(32, -5, 40, 5), (), ())
    was = reshape(ROOM, Options("clean"), ctx)
    at = {h.at: h.id for h in was.handles}
    pulls = {at[30, 0]: (35, 0), at[0, 20]: (40, -8), at[30, 20]: (34, 24), "corner-99": (1, 1)}
    now = reshape(ROOM, Options("clean"), ctx, pulls)
    assert [{h.id: h.at for h in now.handles}[at[c]] for c in ((30, 0), (0, 20), (30, 20))] == [(30, 0), (0, 20), (34, 24)]
    for name in (at[30, 0], at[0, 20], "corner-99"):
        assert any(name in n for n in now.notes)


@pytest.mark.parametrize("curve", EVERY)
def test_a_second_time_changes_next_to_nothing(curve):
    """After writing, the page asks about the new outline. What was made by the same rules needs no more making."""
    for o in (ROOM, SHAPE, LOPSIDED, straight(*bow((20, 5), 5, -90, 90, 16), *bow((5, 5), 5, 90, 270, 16))):
        for ctx in (None, Context(box(-1, -1, 40, 40), Point(18.15, 12.15).buffer(0.1).difference(flatten(o)), (), ())):
            opt = Options(curve, min_radius_mm=1)
            assert reshape(reshape(o, opt, ctx).outline, opt, ctx).moved_mm < 0.005


def test_beside_a_neighbour_a_second_time_changes_nothing_either():
    o = straight((0.6, 1.5), (1.5, 0.62), (28.6, 0.7), (29.4, 1.5), (29.35, 12), (0.65, 12))
    for curve in EVERY:
        once = reshape(o, Options(curve), beside_the_edge()).outline
        assert reshape(once, Options(curve), beside_the_edge()).moved_mm < 0.005


@pytest.mark.parametrize("curve", EVERY)
def test_it_does_not_matter_which_piece_comes_first(curve):
    """KiCad may store the outline from another point on. The names of the points to pull stay with their places."""
    rnd = random.Random(11)
    for o in (star(rnd), star(rnd), BOARD):
        want = reshape(o, Options(curve))
        for k in range(1, len(o.pieces)):
            assert reshape(Outline(o.pieces[k:] + o.pieces[:k]), Options(curve)) == want


def test_the_same_question_has_the_same_answer():
    o = star(random.Random(5))
    assert reshape(o, Options("soft")) == reshape(o, Options("soft"))


def test_an_outline_that_crosses_itself_is_left_alone_and_said():
    o = straight((0, 0), (10, 10), (10, 0), (0, 10))
    res = reshape(o, Options("arc"))
    assert res.outline == o and res.moved_mm == 0 and "crosses itself" in res.notes[0]


def test_only_known_curves():
    with pytest.raises(ValueError):
        reshape(ROOM, Options("wavy"))


# ---- mirrored ----


@pytest.fixture
def mirror(monkeypatch):
    """What around.py promises, for an upright axis and straight pieces or arcs shown as short steps."""
    def of(o, axis, keep):
        area, x = flatten(o), axis.point[0]
        left, right = area.intersection(box(-1e3, -1e3, x, 1e3)), area.intersection(box(x, -1e3, 1e3, 1e3))
        if left.is_empty or right.is_empty:
            raise ValueError("The outline lies on one side of the axis.")
        half = left if keep == "left" or keep == "larger" and left.area >= right.area else right
        both = shapely.union_all([half, scale(half, -1, 1, origin=(x, 0))], grid_size=1e-6)
        if both.geom_type != "Polygon":
            raise ValueError("Mirrored, it would be several pieces.")
        return straight(*[(p[0], p[1]) for p in both.exterior.coords[:-1]])

    made = types.ModuleType("around")
    made.mirror = of
    monkeypatch.setitem(sys.modules, "emc_advisor.reshape.around", made)


UPRIGHT = Axis((15, 0), (0, -1), "middle of the board")
LOPSIDED = straight((2, 2), (27, 2), (27, 10), (22, 10), (22, 16), (2, 16))


@pytest.mark.parametrize("curve", EVERY)
@pytest.mark.parametrize("keep", ["larger", "left", "right"])
def test_mirrored_means_the_same_on_both_sides(mirror, curve, keep):
    """Also after a point was pulled: it moves its twin along, and only the points of the side that is kept are offered."""
    ctx = Context(box(0, 0, 30, 20), NOWHERE, (), (UPRIGHT,))
    opt = Options(curve, mirror=0, mirror_keep=keep)
    was = reshape(LOPSIDED, opt, ctx)
    right = keep == "right"
    assert all((h.at[0] >= 15 - 1e-3) if right else (h.at[0] <= 15 + 1e-3) for h in was.handles)
    h = next(h for h in was.handles if h.kind in ("corner", "point") and abs(h.at[0] - 15) > 2)
    for r in (was, reshape(LOPSIDED, opt, ctx, {h.id: (h.at[0], h.at[1] + 0.5)})):
        area = flatten(r.outline)
        assert area.symmetric_difference(scale(area, -1, 1, origin=(15, 0))).area < 1e-3
    assert flatten(r.outline).symmetric_difference(flatten(was.outline)).area > 0.1


def test_what_cannot_be_mirrored_is_reshaped_without_and_the_reason_is_told(mirror):
    away = Axis((100, 0), (0, -1), "somewhere else")
    keepout = Context(box(0, 0, 30, 20), box(4, 11, 7, 15), (), (UPRIGHT,))
    inner = straight((8, 2), (27, 2), (27, 16), (8, 16))  # its right side is larger: the copy would cover the keepout
    for o, ctx, says in ((ROOM, Context(box(-1, -1, 50, 50), NOWHERE, (), (away,)), "one side"), (inner, keepout, "keep clear"), (ROOM, None, "no such axis")):
        res = reshape(o, Options("clean", mirror=0), ctx)
        assert any(says in n for n in res.notes) and flatten(res.outline).symmetric_difference(flatten(o)).area < 1e-3


def test_flatten_follows_the_arc():
    """Half a circle: chords no longer than asked, and the area of the half disc."""
    o = Outline((Piece((0, 0), (10, 0), (5, 5)), Piece((10, 0), (0, 0))))
    area = flatten(o, 0.25)
    steps = [LineString(c).length for c in zip(area.exterior.coords, area.exterior.coords[1:])]
    assert sorted(steps)[-2] <= 0.25 + 1e-9 and area.area == pytest.approx(math.pi * 12.5, rel=0.001)
