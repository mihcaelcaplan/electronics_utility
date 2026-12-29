"""The advisor's server with a simple ``reshape`` and ``context`` in place of the real ones, so that tests of reading, writing and the API
know every outline beforehand.

    python tests/reshape_stand_in.py PORT [real]

``real``: with the real ``reshape``; then only the surroundings are the simple ones.

Handles are the corners, "c0", "c1", ...; a nudge puts a corner somewhere else. The curve "arc" rounds every corner with the smallest radius,
"straight" rounds none. An outline may be anywhere on the board (40 x 30 mm) and must keep off the outlines of the other zones of its layer."""

import math
import sys
import types

from shapely.geometry import Point, box
from shapely.ops import unary_union

from emc_advisor.reshape.types import Axis, Context, Handle, Outline, Piece, Result


def straight(corners) -> Outline:
    return Outline(tuple(Piece(tuple(a), tuple(b)) for a, b in zip(corners, [*corners[1:], corners[0]])))


def rounded(corners, r: float) -> Outline:
    """Every corner of a convex outline replaced by an arc of radius ``r`` that touches both sides."""
    ends, n = [], len(corners)
    for i, p in enumerate(corners):
        (ax, ay), (bx, by) = [((q[0] - p[0]) / math.dist(p, q), (q[1] - p[1]) / math.dist(p, q)) for q in (corners[i - 1], corners[(i + 1) % n])]
        half = math.acos(ax * bx + ay * by) / 2
        mx, my = (ax + bx) / math.hypot(ax + bx, ay + by), (ay + by) / math.hypot(ax + bx, ay + by)
        t, m = r / math.tan(half), r / math.sin(half) - r
        ends.append(((p[0] + ax * t, p[1] + ay * t), (p[0] + mx * m, p[1] + my * m), (p[0] + bx * t, p[1] + by * t)))
    pieces = []
    for i, (a, m, b) in enumerate(ends):
        pieces += [Piece(a, b, m), Piece(b, ends[(i + 1) % n][0])]
    return Outline(tuple(pieces))


def reshape(outline, options, context=None, nudges=None) -> Result:
    was = [p.start for p in outline.pieces]
    now = [(nudges or {}).get(f"c{i}", p) for i, p in enumerate(was)]
    new = rounded(now, options.min_radius_mm) if options.curve == "arc" else straight(now)
    return Result(new, tuple(Handle(f"c{i}", p, "corner") for i, p in enumerate(now)), (), max(math.dist(a, b) for a, b in zip(was, now)))


def context(board, uuid, layer) -> Context:
    own = unary_union([z.outline for z in board.zones if z.uuid == uuid])
    others = unary_union([z.outline for z in board.zones if z.uuid != uuid and layer in z.layers and z.outline] or [Point(-9, -9).buffer(.1)])
    return Context(box(0, 0, 40, 30), others.difference(own), (), (Axis((20.0, 15.0), (0.0, -1.0), "board"),))


if __name__ == "__main__":
    fit, around = types.ModuleType("emc_advisor.reshape.fit"), types.ModuleType("emc_advisor.reshape.around")
    fit.reshape, fit.CURVES, around.context = reshape, {"arc": "round corners", "straight": "corners as they are"}, context
    sys.modules |= {around.__name__: around} if sys.argv[2:] == ["real"] else {fit.__name__: fit, around.__name__: around}
    from emc_advisor.server import run

    run(None, port=int(sys.argv[1]))
