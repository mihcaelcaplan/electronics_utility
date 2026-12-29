"""Draw a zone's outline again, prettier: jitter and needless points go, runs of short steps become the arc they stand for, sides may take the
direction of a neighbour, corners get the chosen shape. Cosmetic only.

How: ``_sides`` cuts the outline into straight sides and arcs, as few as stay within the tolerance. ``_model`` puts a corner where two of them
meet. ``_draw`` turns that into straight pieces and arcs. ``reshape`` then looks at what the new outline covers that the old one did not: where
that is not allowed, only the side or corner that did it steps back, in the end to what was drawn."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field, replace

import numpy as np
import shapely
from shapely.geometry import LineString, Polygon

from . import curves as cv
from .types import Axis, Context, Guide, Handle, Options, Outline, Piece, Pt, Result

CURVES = {
    "clean": "Only tidied: straight sides and arcs through curved runs. Corners stay as sharp as they are.",
    "arc": "Every corner a round arc of the set radius. Corners that are rounder already keep their radius.",
    "soft": "Wide corners that begin and end gently, up to ten times the set radius where the sides are long enough.",
    "45": "Straight sides only at the corners: each corner is cut off by the set length, at 45 degrees where it is square.",
    "spline": "One flowing curve. The points pull at it, short sides vanish in it, long ones stay straight in the middle.",
}

# Own choices, all of them about looks.
FIT_SHARE = 0.7  # a side may use this much of the tolerance, the rest is for the corner where two sides meet
CURVE_STEP = math.radians(40)  # points that turn by more than this each are corners, not a curve: a row of 45 degree cuts is meant as one
SMOOTH = math.radians(15)  # an arc that meets its neighbour this straight is meant to go over into it
FOLLOW_MM = 0.25  # a side this near to running alongside a neighbour is meant to (or twice the tolerance, if that is more)
FOLLOW_SHARE = 0.6  # and it does so over this share of its length
SOFT_TIMES = 10
SPLINE_TIMES = 20  # the flowing curve leaves a side at most this many radii from the corner, so long sides stay straight in the middle
SMALL_SHARE = 0.02  # the tolerance is at most this share of the size of the zone
SIDE_SHARE = 0.4  # a corner takes at most this share of a side, unless more was drawn
SPLINE_UNEVEN = 2.5  # the flowing curve reaches at most this much further along one side of a corner than along the other
ALMOST = math.radians(0.3)  # nobody sees a kink smaller than this
SMALLEST_MM = 0.01  # no arc or cut smaller than this
SLACK_MM = 0.002  # areas made of short chords are off by about this much; less than that is not "outside"


class _Bad(ValueError):
    pass


def flatten(outline: Outline, seg: float = 0.25) -> Polygon:
    """The outline as a polygon of straight steps, at most ``seg`` long on an arc and never more than 2 um off it."""
    pts = [q for p in outline.pieces for q in cv.points(p, seg)[:-1]]
    return Polygon(pts) if len(pts) > 2 else Polygon()


# ---- what was drawn ----


@dataclass(frozen=True)
class _Drawn:
    """The outline as given. Step i goes from ``at[i]`` to ``at[i + 1]``, ``arc[i]`` if it is one."""

    at: tuple[Pt, ...]
    arc: tuple[Piece | None, ...]
    area: Polygon

    def turn(self, i: int) -> float:
        n = len(self.at)
        return cv.turn(cv.ends(self.step(i - 1))[1], cv.ends(self.step(i % n))[0])

    def step(self, i: int) -> Piece:
        n = len(self.at)
        return self.arc[i % n] or Piece(self.at[i % n], self.at[(i + 1) % n])


def _read(outline: Outline) -> _Drawn:
    ps = [p for p in outline.pieces if math.dist(p.start, p.end) > 1e-6]
    if len(ps) < 2 or len(ps) < 3 and not any(p.mid for p in ps):
        raise _Bad("it has fewer than three points")
    if not all(math.isfinite(x) for p in ps for q in (p.start, p.end, p.mid or p.end) for x in q):
        raise _Bad("a point of it is not a number")
    if any(math.dist(p.end, q.start) > 1e-3 for p, q in zip(ps, ps[1:] + ps[:1])):
        raise _Bad("it is not closed")
    first = min(range(len(ps)), key=lambda k: ps[k].start)  # KiCad may store it from another point on: the ids must stay the same
    ps = ps[first:] + ps[:first]
    area = flatten(Outline(tuple(ps)))
    if not area.is_valid or area.area <= 0:
        raise _Bad("it touches or crosses itself")
    return _Drawn(tuple(p.start for p in ps), tuple(p if cv.sweep(p) else None for p in ps), area)


# ---- sides ----


@dataclass
class _Side:
    """Steps ``i`` to ``j`` (counted on past the last one) of what was drawn, as one straight line or one arc."""

    i: int
    j: int
    p: Pt  # a point of the line, or the centre
    u: Pt = (0.0, 0.0)  # the direction of the line
    r: float = 0.0  # of an arc
    way: float = 1.0  # of an arc: 1 turns like a positive angle, -1 the other way
    fixed: bool = False


@dataclass
class _Join:
    """Between a side and the one before it. ``k``: the point of the drawing it stands for. ``r``: the radius that was drawn there."""

    k: int
    at: Pt
    r: float = 0.0


def _fits_line(pts: np.ndarray, tol: float) -> tuple[Pt, Pt, float] | None:
    step = np.hypot(*np.diff(pts, axis=0).T)
    w = np.zeros(len(pts))
    w[:-1] += step
    w[1:] += step
    p, u, off = cv.line_through(pts, w)
    along = (pts - p) @ np.array(u)
    return (p, u, off) if off <= tol and (np.diff(along) > -tol).all() and (along <= along[-1] + tol).all() and (along >= along[0] - tol).all() else None


def _fits_arc(pts: np.ndarray, tol: float) -> tuple[Pt, float, float, float] | None:
    if len(pts) < 4:
        return None
    d = np.diff(pts, axis=0)
    turns = np.arctan2(d[:-1, 0] * d[1:, 1] - d[:-1, 1] * d[1:, 0], (d[:-1] * d[1:]).sum(axis=1))
    if not ((turns > 0).all() or (turns < 0).all()) or np.abs(turns).max() > CURVE_STEP or np.abs(turns).sum() > 1.9 * math.pi:
        return None
    got = cv.circle_through(pts)
    if got is None:
        return None
    c, r, off = got
    bulge = r - math.sqrt(max(0.0, r * r - float((d**2).sum(axis=1).max()) / 4))
    return (c, r, 1.0 if turns[0] > 0 else -1.0, max(off, bulge)) if max(off, bulge) <= tol else None


def _sides(d: _Drawn, tols: list[float], hold: set[int], arcs: bool) -> list[_Side]:
    n = len(d.at)
    # A side that goes over into an arc without a kink was made to: it stays, and so does the arc.
    even = [abs(d.turn(i)) < ALMOST and (d.arc[i - 1] is None) != (d.arc[i] is None) for i in range(n)]
    single = [i in hold or d.arc[i] is not None or even[i] or even[(i + 1) % n] for i in range(n)]
    first = next((i for i in range(n) if single[i]), None)
    if first is None:
        ring = np.array([*d.at, d.at[0], d.at[1]])
        if arcs and n >= 6 and (got := _whole_circle(ring, min(tols))):
            c, r, way = got
            return [_Side(0, n // 2 - 1, c, r=r, way=way), _Side(n // 2, n - 1, c, r=r, way=way)]
        size = [math.dist(ring[i], ring[i + 1]) for i in range(n)]

        def ends_something(i: int) -> tuple[float, float, int]:  # the sharpest corner, or without one where long and short steps meet
            t, a, b = round(abs(d.turn(i)), 6), size[i - 1], size[i]
            return t if t > CURVE_STEP else 0.0, round(max(a / b, b / a), 6), -i

        first = max(range(n), key=ends_something)
    out: list[_Side] = []
    i = first
    while i < first + n:
        if single[i % n]:
            out.append(_one(d, i % n, i))
            i += 1
            continue
        j = i
        while j + 1 < first + n and not single[(j + 1) % n]:
            j += 1
        out += _stretch(np.array([d.at[k % n] for k in range(i, j + 2)]), i, [tols[k % n] for k in range(i, j + 1)], arcs)
        i = j + 1
    return out


def _one(d: _Drawn, k: int, i: int) -> _Side:
    p = d.step(k)
    if got := cv.sweep(p):
        return _Side(i, i, got[0], r=got[1], way=math.copysign(1.0, got[3]), fixed=True)
    return _Side(i, i, p.start, cv.unit(cv.sub(p.end, p.start)), fixed=True)


def _whole_circle(ring: np.ndarray, tol: float) -> tuple[Pt, float, float] | None:
    d = np.diff(ring, axis=0)
    turns = np.arctan2(d[:-1, 0] * d[1:, 1] - d[:-1, 1] * d[1:, 0], (d[:-1] * d[1:]).sum(axis=1))
    got = cv.circle_through(ring[:-2])
    if got is None or not ((turns > 0).all() or (turns < 0).all()) or np.abs(turns).max() > CURVE_STEP:
        return None
    c, r, off = got
    half = float(np.hypot(*d.T).max()) / 2
    return (c, r, math.copysign(1.0, turns[0])) if half < r and max(off, r - math.sqrt(r * r - half * half)) <= tol else None


def _stretch(pts: np.ndarray, first: int, tols: list[float], arcs: bool) -> list[_Side]:
    """The fewest sides for an open run of points: each side costs one, and up to 1.5 more the further it is off."""
    n = len(pts) - 1
    best: list[tuple[float, int, _Side | None]] = [(0.0, 0, None)] + [(math.inf, 0, None)] * n
    for i in range(n):
        missed = 0
        for j in range(i + 1, n + 1):
            run, tol = pts[i:j + 1], min(tols[i:j])
            line, arc = _fits_line(run, tol), _fits_arc(run, tol) if arcs else None
            if line and (cost := best[i][0] + 1 + 1.5 * line[2] / tol) < best[j][0]:
                best[j] = cost, i, _Side(first + i, first + j - 1, line[0], line[1])
            if arc and (cost := best[i][0] + 1.2 + 1.5 * arc[3] / tol) < best[j][0]:
                best[j] = cost, i, _Side(first + i, first + j - 1, arc[0], r=arc[1], way=arc[2])
            missed = 0 if line or arc or j < i + 3 else missed + 1
            if missed > 3:
                break
    out, j = [], n
    while j:
        _, i, side = best[j]
        out.append(side)
        j = i
    return out[::-1]


def _corner_arcs(d: _Drawn, sides: list[_Side], tol: float, widest: float) -> tuple[list[_Side], list[_Join]]:
    """An arc that goes over into the straight sides before and after it is a round corner between those two."""
    n, m = len(d.at), len(sides)
    gone: dict[int, float] = {}
    for k, s in enumerate(sides):
        a, b = sides[k - 1], sides[(k + 1) % m]
        if not s.r or a.r or b.r or m < 4:
            continue
        x, t = cv.meet(a.p, a.u, b.p, b.u), cv.turn(a.u, b.u)
        if x is None or t * s.way <= 0 or abs(t) > math.radians(widest):
            continue
        run = [q for i in range(s.i, s.j + 1) for q in cv.points(d.step(i))]
        out = cv.unit(cv.sub(b.u, a.u))
        near = min(cv.dot(cv.sub(q, x), out) for q in run)
        for r in (s.r, near / (1 / math.cos(t / 2) - 1)):
            reach = cv.reach_of(t, r, "round")
            if r <= SMALLEST_MM or cv.dot(cv.sub(x, d.at[a.i % n]), a.u) < reach - tol or cv.dot(cv.sub(d.at[(b.j + 1) % n], x), b.u) < reach - tol:
                continue
            arc = LineString(cv.points(cv.blend(x, a.u, b.u, r, "round")[0]))
            ways = LineString([cv.add(arc.coords[0], a.u, -9 * reach), *arc.coords, cv.add(arc.coords[-1], b.u, 9 * reach)])
            if float(shapely.distance(shapely.points(run), ways).max()) <= tol and float(shapely.hausdorff_distance(arc, LineString(run))) <= tol + reach / 2:
                gone[k] = r
                break
    keep, joins = [], []
    for k, s in enumerate(sides):
        if k in gone:
            continue
        before = sides[k - 1]
        if (k - 1) % m in gone:
            joins.append(_Join((before.i + before.j + 1) // 2 % n, d.at[s.i % n], gone[(k - 1) % m]))
        else:
            joins.append(_Join(s.i % n, d.at[s.i % n]))
        keep.append(s)
    return keep, joins


def _snap(d: _Drawn, sides: list[_Side], tols: list[float]) -> None:
    """A side that is nearly level, upright or at 45 degrees is meant to be."""
    n = len(d.at)
    for s in sides:
        if s.r or s.fixed:
            continue
        a = math.atan2(s.u[1], s.u[0])
        to = round(a / (math.pi / 4)) * math.pi / 4
        tol = min(tols[k % n] for k in range(s.i, s.j + 1))
        half = math.dist(d.at[s.i % n], d.at[(s.j + 1) % n]) / 2
        if half * abs(math.sin(a - to)) <= tol - _off(d, s) and abs(a - to) < math.radians(10):
            s.u = round(math.cos(to), 15), round(math.sin(to), 15)
            if s.i == s.j:
                p, q = d.at[s.i % n], d.at[(s.i + 1) % n]
                s.p = (p[0] + q[0]) / 2, (p[1] + q[1]) / 2


def _off(d: _Drawn, s: _Side) -> float:
    n = len(d.at)
    return max(abs(cv.cross(s.u, cv.sub(d.at[k % n], s.p))) for k in range(s.i, s.j + 2))


# ---- neighbours ----


def _follow(d: _Drawn, sides: list[_Side], guides: Iterable[Guide], near: float, leave: set[int]) -> dict[int, str]:
    """Move sides that nearly run alongside a neighbour exactly there. Which one each follows, by the side's first step."""
    n, out = len(d.at), {}
    straight = [(g, cv.unit(cv.sub(g.piece.end, g.piece.start))) for g in guides if cv.sweep(g.piece) is None and math.dist(g.piece.start, g.piece.end) > 0]
    bent = [(g, got) for g in guides if (got := cv.sweep(g.piece))]
    for s in sides:
        if s.fixed and s.i % n in leave or any(k % n in leave for k in range(s.i, s.j + 1)):
            continue
        a, b = d.at[s.i % n], d.at[(s.j + 1) % n]
        best = None
        if s.r:
            m = d.at[((s.i + s.j + 1) // 2) % n] if s.j > s.i else cv.points(d.step(s.i))[1]
            for g, (c, r, start, total) in bent:
                turned = (math.atan2(m[1] - c[1], m[0] - c[0]) - start) * math.copysign(1, total) % (2 * math.pi)
                for to in (r - g.gap, r + g.gap):
                    off = math.dist(c, s.p) + abs(to - s.r)
                    if to > SMALLEST_MM and turned <= abs(total) and off <= near and (best is None or off < best[0]):
                        best = off, c, to, g.what
            if best:
                s.p, s.r = best[1], best[2]
        else:
            for g, u in straight:
                q = g.piece.start
                if abs(cv.dot(u, s.u)) < 0.9:
                    continue
                side = math.copysign(1.0, cv.cross(u, cv.sub(s.p, q)))
                to = cv.add(q, (-u[1], u[0]), side * g.gap)
                off = max(abs(cv.cross(u, cv.sub(e, to))) for e in (a, b))
                x, y = sorted(cv.dot(cv.sub(e, q), u) for e in (a, b))
                shared = min(y, math.dist(q, g.piece.end)) - max(x, 0.0)
                if off <= near and shared >= FOLLOW_SHARE * (y - x) and (best is None or off < best[0] - 1e-9):
                    best = off, to, u if cv.dot(u, s.u) > 0 else (-u[0], -u[1]), g.what
            if best:
                s.p, s.u = best[1], best[2]
        if best:
            out[s.i % n] = best[3]
            s.fixed = True
    return out


def _same_centre(d: _Drawn, sides: list[_Side], joins: list[_Join], follows: dict[int, str], bent: list[Guide], leave: set[int]) -> tuple[list[_Side], list[_Join]]:
    """Two sides run alongside a neighbour that turns in an arc between them: so does the outline, whatever little sides were drawn there."""
    n = len(d.at)
    k = 0
    while bent and k < len(sides):
        m = len(sides)
        for between in range(min(4, m - 3), 0, -1):
            a, b = sides[k], sides[(k + between + 1) % m]
            mids = [(k + q) % m for q in range(1, between + 1)]
            steps = {i % n for q in mids for i in range(sides[q].i, sides[q].j + 1)}
            if a.r or b.r or a.i % n not in follows or b.i % n not in follows or steps & leave or not (x := cv.meet(a.p, a.u, b.p, b.u)):
                continue
            t = abs(cv.turn(a.u, b.u))
            into = cv.unit(cv.sub(b.u, a.u))
            pts = [d.at[i] for i in steps] + [d.at[(sides[mids[-1]].j + 1) % n]]
            for g in bent:
                c, r = cv.sweep(g.piece)[:2]
                for to in (r - g.gap, r + g.gap):
                    if to <= SMALLEST_MM or math.dist(cv.add(x, into, to / math.cos(t / 2)), c) > 0.01:
                        continue
                    reach = cv.reach_of(t, to, "round")
                    if any(math.dist(p, x) > reach * 1.1 or abs(math.dist(p, c) - to) > max(FOLLOW_MM, 0.3 * to) for p in pts):
                        continue
                    key = joins[mids[len(mids) // 2]].k
                    joins[(k + between + 1) % m] = _Join(key, x, to)
                    for q in mids:
                        follows.pop(sides[q].i % n, None)
                    sides, joins = ([v for q, v in enumerate(row) if q not in mids] for row in (sides, joins))
                    break
                else:
                    continue
                break
            else:
                continue
            break
        k += 1
    return sides, joins


# ---- the corners and what is between them ----


@dataclass
class _Node:
    id: int
    at: Pt
    size: float = 0.0  # radius, length of the cut, or for the flowing curve the share of what it could take
    plain: bool = False  # one arc, also where corners are to begin and end gently: it runs alongside a neighbour's arc
    smooth: Pt | None = None  # an arc goes over into its neighbour here: the direction of both


@dataclass
class _Edge:
    """From a corner to the next. ``mid``: it is an arc through that point."""

    i: int
    j: int
    mid: Pt | None = None
    pulled: bool = False


@dataclass
class _Model:
    kind: str  # of corner: "round", "smooth", "chamfer", "spline"
    nodes: list[_Node]
    edges: list[_Edge]  # edges[k] goes from nodes[k] to nodes[k + 1]
    most: float = math.inf  # how far from the corner the flowing curve may leave a side
    follows: dict[int, str] = field(default_factory=dict)
    small: frozenset[int] = frozenset()  # corners that asked for less because a side is short
    tight: set[int] = field(default_factory=set)  # corners that got less than they asked for

    def shape(self, x: _Node) -> str:
        return "round" if x.plain and self.kind == "smooth" else self.kind

    def copy(self) -> _Model:
        return _Model(self.kind, [replace(x) for x in self.nodes], [replace(x) for x in self.edges], self.most, dict(self.follows), self.small)


@dataclass
class _Back:
    hold: set[int] = field(default_factory=set)
    leave: set[int] = field(default_factory=set)
    shrink: dict[int, float] = field(default_factory=dict)
    why: dict[tuple[str, int], str] = field(default_factory=dict)
    share: dict[int, float] = field(default_factory=dict)  # of the tolerance, for the steps where the usual one went too far

    def finer(self, steps: set[int]) -> None:
        for i in steps:
            now = self.share.get(i, FIT_SHARE) * 0.7
            self.share[i] = now
            if now < 0.15:
                self.hold.add(i)

    def tolerances(self, n: int, tol: float) -> list[float]:
        return [tol * self.share.get(i, FIT_SHARE) for i in range(n)]


def _on_circle(s: _Side, p: Pt) -> Pt:
    return cv.add(s.p, cv.unit(cv.sub(p, s.p)), s.r)


def _crossings(a: _Side, b: _Side) -> list[Pt]:
    """Where two sides, drawn on without end, cross."""
    if not a.r and not b.r:
        x = cv.meet(a.p, a.u, b.p, b.u)
        return [x] if x else []
    if a.r and b.r:
        c = cv.sub(b.p, a.p)
        dist = math.hypot(*c)
        if not abs(a.r - b.r) < dist < a.r + b.r:
            return []
        t = (dist**2 + a.r**2 - b.r**2) / (2 * dist)
        foot, u = cv.add(a.p, cv.unit(c), t), cv.unit((-c[1], c[0]))
        h = math.sqrt(max(0.0, a.r**2 - t * t))
    else:
        line, ring = (b, a) if a.r else (a, b)
        foot, u = cv.add(line.p, line.u, cv.dot(cv.sub(ring.p, line.p), line.u)), line.u
        h = ring.r**2 - math.dist(foot, ring.p) ** 2
        if h < 0:
            return []
        h = math.sqrt(h)
    return [cv.add(foot, u, h), cv.add(foot, u, -h)]


def _way_at(s: _Side, p: Pt) -> Pt:
    return s.u if not s.r else cv.unit(cv.turned(cv.sub(p, s.p), s.way * math.pi / 2))


def _meeting(a: _Side, b: _Side, at: Pt, tol: float) -> tuple[Pt, Pt | None]:
    """(the corner between two sides, the common direction if an arc goes over into its neighbour there)"""
    def put(s: _Side) -> Pt:
        return _on_circle(s, at) if s.r else cv.add(s.p, s.u, cv.dot(cv.sub(at, s.p), s.u))

    p, q = put(a), put(b)
    middle = (p[0] + q[0]) / 2, (p[1] + q[1]) / 2
    if a.r or b.r:
        u, v = _way_at(a, middle), _way_at(b, middle)
        if abs(cv.turn(u, v)) < SMOOTH:
            if a.r and b.r:
                return middle, cv.unit(cv.add(u, v))
            line, ring = (b, a) if a.r else (a, b)
            foot = cv.add(line.p, line.u, cv.dot(cv.sub(ring.p, line.p), line.u))  # where a circle touches the line
            # this far along, line and circle are still hardly apart
            return (foot if math.dist(foot, at) < 3 * tol + 1.5 * math.sqrt(2 * ring.r * tol) else put(line)), line.u
    near = min(_crossings(a, b), key=lambda x: math.dist(x, at), default=None)
    return (near if near and math.dist(near, at) <= 4 * tol + math.dist(p, at) + math.dist(q, at) else middle), None


def _model(d: _Drawn, opt: Options, ctx: Context | None, back: _Back, follow: bool) -> _Model:
    n, tol, hold, leave = len(d.at), opt.tolerance_mm, back.hold, back.leave
    kind = {"clean": "round", "arc": "round", "soft": "smooth", "45": "chamfer", "spline": "spline"}[opt.curve]
    src = d
    if kind == "spline" and _flows(d):  # it is one already
        kind, opt, follow = "round", replace(opt, curve="clean"), False
    if kind == "spline":
        src = _stepped(d)
        n = len(src.at)
    if kind == "chamfer":
        hold = hold | {k for k in range(n) if not d.arc[k] and _is_cut(*(d.at[(k + q) % n] for q in range(-1, 3)), opt.min_radius_mm)}
    tols = back.tolerances(n, tol)
    sides = _sides(src, tols, hold, kind != "spline")
    if len(sides) < 2 or len(sides) < 3 and not any(s.r for s in sides):
        sides = [_one(src, k, k) for k in range(n)]
    sides, joins = _corner_arcs(src, sides, tol, 100 if kind == "chamfer" else 170)  # one cut is no stand-in for a wide bow
    _snap(src, sides, tols)
    near = max(FOLLOW_MM, 2 * tol)
    guides = ctx.guides if ctx and follow else ()
    follows = _follow(src, sides, guides, near, leave | hold)
    sides, joins = _same_centre(src, sides, joins, follows, [g for g in guides if g.piece.mid], hold | leave)
    m = len(sides)
    nodes, edges = [], []
    for k, (s, j) in enumerate(zip(sides, joins)):
        a = sides[k - 1]
        if j.r and (x := cv.meet(a.p, a.u, s.p, s.u)):
            nodes.append(_Node(j.k, x, j.r))
        else:
            nodes.append(_Node(j.k, *(lambda at, way: (at, 0.0, False, way))(*_meeting(a, s, j.at, tol))))
    for k, s in enumerate(sides):
        e = _Edge(s.i % n, s.i % n + s.j - s.i)
        if s.r:
            p, q = nodes[k].at, nodes[(k + 1) % m].at
            a, b = (math.atan2(x[1] - s.p[1], x[0] - s.p[0]) for x in (p, q))
            half = (b - a) * s.way % (2 * math.pi) / 2
            e.mid = s.p[0] + s.r * math.cos(a + s.way * half), s.p[1] + s.r * math.sin(a + s.way * half)
        edges.append(e)
    model = _Model(kind, nodes, edges, SPLINE_TIMES * opt.min_radius_mm, follows)
    _sizes(model, opt, [g for g in guides if g.piece.mid], near)
    for x in nodes:
        x.size *= back.shrink.get(x.id, 1.0)
    return model


def _flows(d: _Drawn) -> bool:
    return any(d.arc) and all(abs(d.turn(i)) < math.radians(2) for i in range(len(d.at)))


def _stepped(d: _Drawn) -> _Drawn:
    """The drawing with its arcs as straight steps of at most 20 degrees: the flowing curve is pulled by points only."""
    at: list[Pt] = []
    for i in range(len(d.at)):
        p = d.step(i)
        got = cv.sweep(p)
        at += cv.points(p, got[1] * math.radians(20), math.inf)[:-1] if got else [p.start]
    return _Drawn(tuple(at), (None,) * len(at), d.area)


def _is_cut(a: Pt, b: Pt, c: Pt, d: Pt, size: float) -> bool:
    """Is the side from ``b`` to ``c`` a corner that was cut off already? It then turns by the same angle at both ends and is no longer than such a cut."""
    u, v, w = cv.sub(b, a), cv.sub(c, b), cv.sub(d, c)
    s, t = cv.turn(u, v), cv.turn(v, w)
    return abs(s - t) < 0.01 and abs(s) > math.radians(24) and math.dist(b, c) <= 2 * size * math.cos(s) + 1e-3


def _sizes(m: _Model, opt: Options, bent: list[Guide], near: float) -> None:
    n = len(m.nodes)
    for k, x in enumerate(m.nodes):
        if m.kind == "spline":
            x.size = 1.0
            continue
        a, b = m.edges[k - 1], m.edges[k]
        if x.smooth:
            continue
        own = x.size
        if a.mid or b.mid:
            x.size = 0.0 if opt.curve == "clean" else opt.min_radius_mm
            continue
        before, after = m.nodes[k - 1].at, m.nodes[(k + 1) % n].at
        u, v = cv.unit(cv.sub(x.at, before)), cv.unit(cv.sub(after, x.at))
        t = abs(cv.turn(u, v))
        if t < math.radians(3) or t > math.radians(179):
            x.size = 0.0
            continue
        if m.kind == "chamfer":
            at = [m.nodes[(k + q) % n].at for q in range(-2, 3)]
            cut = _is_cut(*at[:4], opt.min_radius_mm) or _is_cut(*at[1:], opt.min_radius_mm)
            x.size = max(opt.min_radius_mm, own * (1 / math.cos(t / 2) - 1) / math.sin(t / 2)) if t > math.radians(50) and not cut else 0.0
        elif m.kind == "smooth":
            room = min(math.dist(x.at, before), math.dist(x.at, after)) / 4
            x.size = max(own, opt.min_radius_mm, min(SOFT_TIMES * opt.min_radius_mm, room / cv.reach_of(t, 1.0, "smooth")))
        elif opt.curve == "arc":
            x.size = max(own, opt.min_radius_mm)
        if x.size > own:
            hand = cv.turn(u, v)
            most = math.inf
            for q, there in ((k - 1, before), ((k + 1) % n, after)):
                step = cv.turn(cv.sub(m.nodes[q].at, m.nodes[q - 1].at), cv.sub(m.nodes[(q + 1) % n].at, m.nodes[q].at)) * hand < 0
                share = 0.5 if step and m.kind == "chamfer" else SIDE_SHARE  # the two cuts of a step make one slant
                most = min(most, share * math.dist(x.at, there) / cv.reach_of(t, 1.0, m.kind))
            if own < most < x.size:
                x.size, m.small = most, m.small | {x.id}
            elif most <= own:
                x.size = own
        into, best = cv.unit(cv.sub(v, u)), near  # the same centre as a neighbour's arc: the gap stays the same all the way round
        for g in bent:
            if got := cv.sweep(g.piece):
                for r in (got[1] - g.gap, got[1] + g.gap):
                    off = math.dist(cv.add(x.at, into, r / math.cos(t / 2)), got[0])
                    if r > SMALLEST_MM and off < best and (r >= opt.min_radius_mm or r >= own):
                        best, x.plain, x.size = off, True, r if m.kind != "chamfer" else cv.reach_of(t, r, "round")
                        m.follows[-1 - x.id] = g.what


# ---- drawing it ----

Owned = tuple[Piece, str, int]  # a piece, and whose it is: ("node", its id) or ("edge", its place)


def _draw(m: _Model) -> list[Owned]:
    n = len(m.nodes)
    m.tight = set()
    lens = [math.dist(m.nodes[k].at, m.nodes[(k + 1) % n].at) for k in range(n)]
    ways = [cv.unit(cv.sub(m.nodes[(k + 1) % n].at, m.nodes[k].at)) for k in range(n)]
    ring = [cv.circle(m.nodes[k].at, e.mid, m.nodes[(k + 1) % n].at) if e.mid else None for k, e in enumerate(m.edges)]
    side = [_Side(0, 0, ring[k][0], r=ring[k][1], way=math.copysign(1.0, cv.sweep(Piece(m.nodes[k].at, m.nodes[(k + 1) % n].at, m.edges[k].mid))[3]))
            if ring[k] else _Side(0, 0, m.nodes[k].at, ways[k]) for k in range(n)]
    cut: list[tuple[Pt, Pt, list[Piece]]] = [(x.at, x.at, []) for x in m.nodes]
    if m.kind == "spline":
        for k, x in enumerate(m.nodes):
            a, b = min(lens[k - 1] / 2, m.most), min(lens[k] / 2, m.most)
            a, b = min(a, SPLINE_UNEVEN * b) * x.size, min(b, SPLINE_UNEVEN * a) * x.size
            t = abs(cv.turn(ways[k - 1], ways[k]))
            if min(a, b) > SMALLEST_MM and 1e-3 < t < math.radians(175):
                p, q = cv.add(x.at, ways[k - 1], -a), cv.add(x.at, ways[k], b)
                cut[k] = p, q, cv.biarc(p, ways[k - 1], q, ways[k])
    else:
        want = [0.0] * n
        for k, x in enumerate(m.nodes):
            if x.size > 0 and not ring[k - 1] and not ring[k]:
                want[k] = cv.reach_of(cv.turn(ways[k - 1], ways[k]), x.size, m.shape(x))
        for k, x in enumerate(m.nodes):
            if x.size <= 0 or x.smooth:
                continue
            if ring[k - 1] or ring[k]:
                got = _fillet(side[k - 1], side[k], x, m.nodes[k - 1].at, m.nodes[(k + 1) % n].at)
                if got:
                    cut[k] = got[0].start, got[0].end, [got[0]]
                if not got or got[1] < x.size * 0.999:
                    m.tight.add(x.id)
                continue
            room = min(1.0, *(lens[e] * (1.0 if not ring[e] else 0.6) / (want[k] + want[o]) for e, o in ((k - 1, k - 1), (k, (k + 1) % n)) if want[k] + want[o] > 0))
            r = x.size * room
            if room < 0.999:
                m.tight.add(x.id)
            if want[k] * room > SMALLEST_MM:
                made = cv.blend(x.at, ways[k - 1], ways[k], r, m.shape(x))
                cut[k] = made[0].start, made[-1].end, made
    out: list[Owned] = []
    for k, x in enumerate(m.nodes):
        out += [(p, "node", x.id) for p in cut[k][2]]
        a, b = cut[k][1], cut[(k + 1) % n][0]
        if math.dist(a, b) < 1e-5:
            continue
        s = side[k]
        if not s.r:
            out.append((Piece(a, b), "edge", k))
            continue
        after = m.nodes[(k + 1) % n]
        if x.smooth and abs(cv.turn(x.smooth, _way_at(s, a))) > ALMOST or after.smooth and abs(cv.turn(after.smooth, _way_at(s, b))) > ALMOST:
            bend = not m.edges[k].pulled
        else:
            bend = False
        if not bend:
            p, q = (math.atan2(e[1] - s.p[1], e[0] - s.p[0]) for e in (a, b))
            half = (q - p) * s.way % (2 * math.pi) / 2
            out.append((Piece(a, b, (s.p[0] + s.r * math.cos(p + s.way * half), s.p[1] + s.r * math.sin(p + s.way * half))), "edge", k))
        else:
            out += [(p, "edge", k) for p in cv.biarc(a, x.smooth or _way_at(s, a), b, after.smooth or _way_at(s, b))]
    return _closed(out)


def _closed(ps: list[Owned]) -> list[Owned]:
    """To whole nanometres, as the board file has it, each piece starting exactly where the last one ended."""
    at = [(round(p.start[0], 6), round(p.start[1], 6)) for p, _, _ in ps]
    out = []
    for k, (p, who, i) in enumerate(ps):
        a, b = at[k], at[(k + 1) % len(ps)]
        if a == b:
            continue
        mid = (round(p.mid[0], 6), round(p.mid[1], 6)) if p.mid else None
        if mid and abs(cv.cross(cv.sub(b, a), cv.sub(mid, a))) < 1e-5 * math.dist(a, b) and math.dist(a, mid) < math.dist(a, b):
            mid = None
        out.append((Piece(a, b, mid), who, i))
    return out


def _fillet(a: _Side, b: _Side, x: _Node, start: Pt, end: Pt) -> tuple[Piece, float] | None:
    """(the arc that rounds the corner between two sides of which one is an arc, its radius), taking at most 0.4 of either side."""
    t = cv.turn(_way_at(a, x.at), _way_at(b, x.at))
    if abs(t) < math.radians(3):
        return None
    hand = math.copysign(1.0, t)
    r = x.size
    for _ in range(5):
        def inward(s: _Side) -> _Side | None:
            if s.r:
                rr = s.r - hand * s.way * r
                return replace(s, r=rr) if rr > 1e-6 else None
            return replace(s, p=cv.add(s.p, (-s.u[1], s.u[0]), hand * r))

        p, q = inward(a), inward(b)
        for c in sorted(_crossings(p, q), key=lambda c: math.dist(c, x.at)) if p and q else ():
            f, g = (_on_circle(s, c) if s.r else cv.add(s.p, s.u, cv.dot(cv.sub(c, s.p), s.u)) for s in (a, b))
            if math.dist(f, x.at) <= 0.4 * math.dist(start, x.at) and math.dist(g, x.at) <= 0.4 * math.dist(end, x.at):
                arc = cv.arc_from(f, _way_at(a, f), g)
                if arc.mid and math.dist(f, g) > SMALLEST_MM and abs(cv.turn(cv.ends(arc)[1], _way_at(b, g))) < 0.02:
                    return arc, r
        r /= 2
    return None


# ---- may it be there? ----


_Wrong = tuple[Polygon, str, Polygon]


def _ground(drawn: Polygon, new: Polygon, ctx: Context | None) -> list[_Wrong]:
    """(what the new outline covers and must not, why, the whole patch of new ground it is part of). What was covered before is not judged."""
    if ctx is None:
        return []
    more = new.difference(drawn)
    if more.is_empty:
        return []
    x0, y0, x1, y1 = more.bounds
    out = []
    patches = shapely.get_parts(more)
    near = shapely.make_valid(shapely.clip_by_rect(shapely.make_valid(ctx.avoid), x0 - 1, y0 - 1, x1 + 1, y1 + 1))
    room = shapely.make_valid(shapely.clip_by_rect(shapely.make_valid(ctx.inside), x0 - 1, y0 - 1, x1 + 1, y1 + 1))
    for area, why in ((more.difference(room), "past the area it may fill"), (more.intersection(near), "over something it must keep clear of")):
        for part in shapely.get_parts(area):
            if part.area > 0 and not part.buffer(-SLACK_MM / 2).is_empty:
                out.append((part, why, min(patches, key=part.distance)))
    return out


def _outline(ps: list[Owned]) -> Outline:
    return Outline(tuple(p for p, _, _ in ps))


def _sound(drawn: Polygon, outline: Outline) -> bool:
    if len(outline.pieces) < 2:
        return False
    new = flatten(outline)
    return new.is_valid and new.area > 0 and new.exterior.is_ccw == drawn.exterior.is_ccw


def _far(a: Polygon, b: Polygon) -> float:
    """The largest distance of a point of either outline from the other one."""
    out = 0.0
    for p, q in ((a.exterior, b.exterior), (b.exterior, a.exterior)):
        pts = shapely.points(shapely.get_coordinates(shapely.segmentize(p, max(0.05, p.length / 4000))))
        shapely.prepare(q)
        out = max(out, float(shapely.distance(pts, q).max()))
    return out


# ---- the whole ----


def reshape(outline: Outline, options: Options, context: Context | None = None, nudges: dict[str, Pt] | None = None) -> Result:
    if options.curve not in CURVES:
        raise ValueError(f"No such curve: {options.curve}. There are: {', '.join(CURVES)}.")
    if not all(math.isfinite(x) and x >= 0 for x in (options.tolerance_mm, options.min_radius_mm)):
        raise ValueError("The tolerance and the radius must be numbers of zero or more.")
    try:
        d = _read(outline)
    except _Bad as e:
        return Result(outline, (), (f"The outline was left as it is: {e}.",), 0.0)
    drawn, notes = d.area, []
    fine = SMALL_SHARE * math.sqrt(drawn.area)
    if options.tolerance_mm > fine:
        notes.append(f"The zone is small, so the tolerance is {fine:.3f} mm here.")
    options = replace(options, tolerance_mm=max(min(options.tolerance_mm, fine), 1e-4))
    mirrored = _Mirror(options, context, notes)
    if mirrored.on and (first := mirrored.of(outline)):
        if _sound(drawn, first) and not (bad := _ground(drawn, flatten(first), context)):
            mirrored.kept(drawn, flatten(first))
            d = _read(first)
        else:
            mirrored.on = False
            notes.append("Not mirrored: the mirrored outline would lie " + (bad[0][1] if _sound(drawn, first) else "across itself") + ".")
    model, back = _fit(d, drawn, options, context, mirrored)
    if model is None:
        notes.append("The outline was left as it is: no change was possible without crossing itself or covering what it must not.")
        return Result(outline, (), tuple(notes), 0.0)
    if nudges:
        model = _nudged(model, nudges, drawn, context, mirrored, notes)
    ps = _draw(model)
    new = mirrored.of(_outline(ps)) if mirrored.on else _outline(ps)
    new = new or _outline(ps)
    _tell(notes, d, model, back, options, outline, new, drawn, context)
    handles = tuple(h for h in _handles(model) if not mirrored.on or mirrored.has(h.at))
    return Result(new, handles, tuple(notes), round(_far(drawn, flatten(new)), 4))


class _Mirror:
    """Calls part of around.py. An outline that cannot be mirrored stays as it is, and the reason is noted once."""

    def __init__(self, options: Options, ctx: Context | None, notes: list[str]):
        self.axis: Axis | None = None
        self.keep, self.notes, self.on, self.sign = options.mirror_keep, notes, False, 1.0
        if options.mirror is None:
            return
        if ctx is None or not 0 <= options.mirror < len(ctx.axes):
            notes.append("Not mirrored: there is no such axis.")
            return
        self.axis, self.on = ctx.axes[options.mirror], True

    def of(self, outline: Outline) -> Outline | None:
        from .around import mirror

        try:
            out = mirror(outline, self.axis, self.keep)
            if flatten(out).exterior.is_ccw != flatten(outline).exterior.is_ccw:  # the same way round as it was
                out = Outline(tuple(Piece(p.end, p.start, p.mid) for p in reversed(out.pieces)))
            return out
        except ValueError as e:
            self.on = False
            if str(e) not in self.notes:
                self.notes.append(str(e))
            return None

    def side(self, p: Pt) -> float:
        return cv.cross(cv.unit(self.axis.direction), cv.sub(p, self.axis.point))

    def kept(self, drawn: Polygon, first: Polygon) -> None:
        """Which side was kept: the one where nothing changed."""
        u, big = cv.unit(self.axis.direction), 1e4
        a, b = cv.add(self.axis.point, u, -big), cv.add(self.axis.point, u, big)
        half = Polygon([a, b, cv.add(b, (-u[1], u[0]), big), cv.add(a, (-u[1], u[0]), big)])
        changed = drawn.symmetric_difference(first)
        inside = changed.intersection(half).area
        self.sign = 1.0 if inside <= changed.area - inside else -1.0
        self.keep = "right" if self.sign > 0 else "left"  # y grows down: a positive cross product is the right-hand side on the screen

    def has(self, p: Pt) -> bool:
        return self.side(p) * self.sign >= -1e-4


def _fit(d: _Drawn, drawn: Polygon, opt: Options, ctx: Context | None, mir: _Mirror) -> tuple[_Model | None, _Back]:
    n = len(_stepped(d).at) if opt.curve == "spline" else len(d.at)
    back = _Back()
    tidy = replace(opt, curve="spline" if opt.curve == "spline" else "clean")
    for _ in range(10):  # tidying alone stays within the tolerance: where it does not, finer, and in the end as drawn
        plain = _model(d, tidy, None, back, False)
        if opt.curve == "spline":
            for x in plain.nodes:
                x.size = 0.0
        far = _strays(d, flatten(_outline(_draw(plain))), opt)
        if not far:
            break
        back.finer(far)
    for _ in range(60):
        model = _model(d, opt, ctx, back, opt.follow)
        ps = _draw(model)
        out = _outline(ps)
        if mir.on:
            out = mir.of(out) or out
        if _sound(drawn, out):
            bad = _ground(drawn, flatten(out), ctx)
            if not bad:
                return model, back
        else:
            bad = _crossing(flatten(out))
        if not _step_back(model, ps, bad, back, n, mir):
            break
    back = _Back(hold=set(range(n)), why={("edge", 0): "somewhere it could not be"})
    for shrink in (1.0, 0.0):
        back.shrink = dict.fromkeys(range(n), shrink)
        model = _model(d, opt, None, back, False)
        out = _outline(_draw(model))
        out = (mir.of(out) or out) if mir.on else out
        if _sound(drawn, out) and not _ground(drawn, flatten(out), ctx):
            return model, back
    return None, back


def _strays(d: _Drawn, new: Polygon, opt: Options) -> set[int]:
    """The steps of the drawing that the tidied outline is further from than the tolerance, or next to where it is."""
    if opt.curve == "spline":
        d = _stepped(d)
    n, tol = len(d.at), opt.tolerance_mm * 1.001 + 2 * cv.FINE_MM
    lines = [LineString(cv.points(d.step(i))) for i in range(n)]
    if not new.is_valid or new.is_empty:
        return set(range(n))
    ring = new.exterior
    out = {i for i, s in enumerate(lines) if float(shapely.distance(shapely.points(shapely.get_coordinates(shapely.segmentize(s, 0.1))), ring).max()) > tol}
    pts = shapely.points(shapely.get_coordinates(shapely.segmentize(ring, 0.1)))
    off = shapely.distance(pts, shapely.union_all(lines))
    tree = shapely.STRtree(lines)
    for p in pts[off > tol]:
        k = int(tree.nearest(p))
        out |= {k, (k + 1) % n, (k - 1) % n}
    return {i for i in out if d.arc[i] is None}


def _crossing(new: Polygon) -> list[_Wrong]:
    if len(new.exterior.coords) < 4:
        return []
    ring = shapely.union_all([new.exterior])
    seen: dict[tuple, int] = {}
    for part in shapely.get_parts(ring):
        for e in (part.coords[0], part.coords[-1]):
            seen[e] = seen.get(e, 0) + 1
    spots = [shapely.Point(p).buffer(0.01) for p, c in seen.items() if c > 2]
    return [(spot, "across itself", spot) for spot in spots]


def _inward(m: _Model, k: int) -> bool:
    n = len(m.nodes)
    a, b, c = (m.nodes[(k + q) % n].at for q in (-1, 0, 1))
    around = sum(cv.cross(m.nodes[q - 1].at, m.nodes[q].at) for q in range(n))
    return cv.cross(cv.sub(b, a), cv.sub(c, b)) * around < 0


def _step_back(m: _Model, ps: list[Owned], bad: list[_Wrong], back: _Back, n: int, mir: _Mirror) -> bool:
    """Make whatever draws the forbidden ground do less. False if nothing is left to undo."""
    changed = False
    lines = [LineString(cv.points(p)) for p, _, _ in ps]
    for area, why, patch in bad:
        spots = [(area, patch)]
        if mir.on:
            u, o = cv.unit(mir.axis.direction), mir.axis.point
            spots.append(tuple(shapely.transform(a, lambda c: _reflected(c, o, u)) for a in (area, patch)))
        near = set()
        for a, whole in spots:  # the pieces that bound the patch, and of those the ones nearest to what is wrong
            off = [(s.distance(a), (who, i)) for (_, who, i), s in zip(ps, lines) if s.distance(whole) < 0.002]
            near |= {who for far, who in off if far < min(off)[0] + 0.002}
        at = {x.id: k for k, x in enumerate(m.nodes)}
        nodes = {i for who, i in near if who == "node" and back.shrink.get(i, 1.0) > 0}
        # Rounding off a corner that points outward takes ground away. If there is too much of it all the same, it is the sides that went too far.
        inward = {i for i in nodes if why == "across itself" or _inward(m, at[i])}
        edges = {i for who, i in near if who == "edge"} | {k % len(m.edges) for i in nodes - inward for k in (at[i] - 1, at[i])}

        def shrink(which: set[int]) -> bool:
            for i in which:
                k = back.shrink.get(i, 1.0) * 0.6
                back.shrink[i] = k if k > 0.015 else 0.0
                back.why[("node", i)] = why
            return bool(which)

        def undo(which: set[int]) -> bool:
            done = False
            for k in which:
                e = m.edges[k]
                steps = {i % n for i in range(e.i, e.j + 1)}
                if e.i in m.follows and not steps <= back.leave:
                    back.leave |= steps
                elif not steps <= back.hold:
                    back.hold |= steps
                else:
                    continue
                back.why[("edge", e.i)] = why
                done = True
            return done

        changed |= shrink(inward) or undo(edges) or shrink(nodes)
    return changed


def _reflected(c: np.ndarray, o: Pt, u: Pt) -> np.ndarray:
    v = c - np.array(o)
    along = v @ np.array(u)
    return np.array(o) + 2 * along[:, None] * np.array(u) - v


# ---- points to pull at ----


def _middle(ps: list[Piece]) -> Pt:
    """The middle of a corner: it has one piece or three."""
    p = ps[len(ps) // 2]
    return p.mid or ((p.start[0] + p.end[0]) / 2, (p.start[1] + p.end[1]) / 2)


def _round(p: Pt) -> Pt:
    return round(p[0], 6), round(p[1], 6)


def _handles(m: _Model) -> list[Handle]:
    out = []
    drawn: dict[int, list[Piece]] = {}
    for p, who, i in _draw(m):
        if who == "node":
            drawn.setdefault(i, []).append(p)
    for k, x in enumerate(m.nodes):
        out.append(Handle(f"corner-{x.id}", _round(x.at), "point" if m.kind == "spline" else "corner"))
        if x.id in drawn and m.kind != "spline" and not m.edges[k - 1].mid and not m.edges[k].mid:
            out.append(Handle(f"radius-{x.id}", _round(_middle(drawn[x.id])), "radius"))
        if m.edges[k].mid:
            out.append(Handle(f"arc-{m.edges[k].i}", _round(m.edges[k].mid), "arc"))
    return out


def _pull(m: _Model, name: str, to: Pt) -> str | None:
    """Move one handle of the model. Why not, if it cannot be."""
    what, _, i = name.partition("-")
    n = len(m.nodes)
    if what == "arc":
        k = next((k for k, e in enumerate(m.edges) if e.mid and str(e.i) == i))
        if cv.circle(m.nodes[k].at, to, m.nodes[(k + 1) % n].at) is None:
            return "the three points of the arc would lie on a line"
        m.edges[k].mid, m.edges[k].pulled = to, True
        return None
    k = next(k for k, x in enumerate(m.nodes) if str(x.id) == i)
    x = m.nodes[k]
    if what == "corner":
        x.at, x.smooth = to, None
        for gone in (m.edges[k - 1].i, m.edges[k].i, -1 - x.id):  # they no longer run where the neighbour put them
            m.follows.pop(gone, None)
        return None
    u, v = cv.unit(cv.sub(x.at, m.nodes[k - 1].at)), cv.unit(cv.sub(m.nodes[(k + 1) % n].at, x.at))
    one = math.dist(_middle(cv.blend((0.0, 0.0), u, v, 1.0, m.shape(x))), (0.0, 0.0))
    x.size = max(0.0, cv.dot(cv.sub(to, x.at), cv.unit(cv.sub(v, u))) / one)
    before = x.size
    m.follows.pop(-1 - x.id, None)
    _draw(m)
    return f"there is no room for a corner of {before:.2f} mm" if x.id in m.tight else None


def _nudged(m: _Model, nudges: dict[str, Pt], drawn: Polygon, ctx: Context | None, mir: _Mirror, notes: list[str]) -> _Model:
    known = {h.id for h in _handles(m) if not mir.on or mir.has(h.at)}
    order = sorted((k for k in nudges if k in known), key=lambda k: (k.startswith("radius"), k))  # corners first: a radius is measured from its corner
    if lost := sorted(set(nudges) - known):
        notes.append(f"No such point, so nothing was moved for: {', '.join(lost)}.")

    def tried(base: _Model, names: list[str]) -> tuple[_Model, str | None]:
        new = base.copy()
        for name in names:
            to = nudges[name]
            if len(to) != 2 or not all(math.isfinite(c) and abs(c) < 1e4 for c in to):
                return base, "that is not a place on the board"
            if why := _pull(new, name, (float(to[0]), float(to[1]))):
                return base, why
        out = _outline(_draw(new))
        if mir.on:
            was, said = mir.on, len(mir.notes)
            got = mir.of(out)
            if got is None:
                mir.on = was
                del mir.notes[said:]
                return base, "the outline could not be mirrored then"
            out = got
        if not _sound(drawn, out):
            return base, "the outline would cross itself"
        if bad := _ground(drawn, flatten(out), ctx):
            return base, f"the outline would lie {bad[0][1]}"
        return new, None

    new, why = tried(m, order)
    if why is None:
        return new
    for name in order:  # not all together: then each that can be
        m, why = tried(m, [name])
        if why:
            notes.append(f"{name} was not moved: {why}.")
    return m


# ---- what to tell ----


def _count(k: int, one: str, many: str) -> str:
    return f"{k} {one if k == 1 else many}"


def _tell(notes: list[str], d: _Drawn, m: _Model, back: _Back, opt: Options, old: Outline, new: Outline, drawn: Polygon, ctx: Context | None) -> None:
    was, now = len(old.pieces), len(new.pieces)
    arcs = sum(p.mid is not None for p in new.pieces)
    notes.insert(0, f"{_count(was, 'piece', 'pieces')} before, {now} now" + (f", {arcs} of them arcs." if arcs else "."))
    beside: dict[str, int] = {}
    for what in m.follows.values():
        beside[what] = beside.get(what, 0) + 1
    for what, k in sorted(beside.items()):
        notes.append(f"{_count(k, 'side or corner runs', 'sides and corners run')} alongside {what} at its gap.")
    ids = {x.id for x in m.nodes}
    left = [v for (who, i), v in back.why.items() if who == "edge" or i in ids]
    for why in sorted(set(left)):
        notes.append(f"{_count(left.count(why), 'place', 'places')} changed less than asked: the outline would have come to lie {why}.")
    _draw(m)
    if tight := len((m.tight | m.small) & ids):
        notes.append(f"{_count(tight, 'corner is', 'corners are')} smaller than asked: the sides beside {'it' if tight == 1 else 'them'} are too short.")
    if ctx and not (past := drawn.difference(ctx.inside.buffer(SLACK_MM))).is_empty and past.area > 1e-3:
        notes.append("Part of the outline was already drawn past the area it may fill. That was left as drawn.")
