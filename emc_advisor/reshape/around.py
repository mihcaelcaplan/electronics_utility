"""What surrounds a zone: where its outline may be, what it could run alongside, and the lines it could be mirrored about.

``context`` answers for one zone on one layer, ``mirror`` makes an outline symmetric. Two things to know when using the result:

- A pour's outline normally lies over pads and tracks of other nets, and KiCad cuts the fill round them. So ``avoid`` holds only what the
  drawn outline does not cover yet: a new outline that does not overlap it takes no new ground from anybody, and the drawn one never overlaps it.
- The drawn outline may well leave ``inside``: many are drawn past the board's edge, and the fill stops there. What it covers out there may stay;
  only new ground has to be inside.

Every guide runs so that the zone lies on its right, seen on the screen from its start to its end. Its gap is ``HAIR_MM`` more than the clearance:
an outline that keeps it does not touch the limit.

Arcs come from the board file, because ``Board`` holds them as short straight pieces. All limits are own choices.
Not covered: clearances from custom rules (.kicad_dru), but for the one to the board edge.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np
import shapely
from shapely.geometry import LineString, Point, Polygon, box
from shapely.geometry.polygon import orient
from shapely.ops import unary_union

from .. import sexpr as sx
from ..board import Board, via_layers
from ..coppers import kept
from ..fixes import KICAD_DEFAULTS, class_clearances
from ..project_rules import edge_limits
from ..sexpr import child, children, fvalue, value, xy
from .types import Axis, Context, Guide, Outline, Piece, Pt

HAIR_MM = 0.01  # a guide's gap is so much more than the clearance
FAR_MM = 20.0  # nothing farther from the drawn outline is looked at, and ``inside`` ends there: on a large board that saves seconds
REACH_MM = 1.5  # an edge is worth following if the outline runs this near to where it would run alongside
ALONG_COS = math.cos(math.radians(15))  # and in about its direction
CORNER = math.radians(135)  # between two edges it turns by no more
LONG_MM = 1.0  # for at least so far
UNDER_MM = 0.3  # a neighbour that lies deeper than this under the drawn outline is one the pour flows round, not one it stops at
TRACK_MM = 3.0  # a shorter straight track is no edge to line up with
ROW_PADS = 3  # so many pads side by side make an edge
MOST_GUIDES = 24
STEP_MM = 0.25  # the outline is looked at every so far
SAG_MM = 0.0005  # what a flattened arc may differ from the true one
SETTLED_MM = 0.01  # outlines of two zones that overlap by less only touch
SYMMETRIC_MM = 0.1  # the board outline and its mirror image differ by no more
MOST_AXES = 6
SNAP_MM = 0.005  # a corner this near to the axis lies on it
SPECK_MM2 = 0.01  # a smaller piece beside the axis is left out


# ---- pieces ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Arc:
    c: Pt
    r: float
    a0: float  # the angle it starts at
    turn: float  # and how far it goes from there; positive: clockwise on the screen

    def at(self, share: float) -> Pt:
        a = self.a0 + self.turn * share
        return self.c[0] + self.r * math.cos(a), self.c[1] + self.r * math.sin(a)

    def share(self, a):
        """How far along the arc an angle lies: 0 to 1 on it, more than 1 beside it."""
        return ((np.asarray(a) - self.a0) * math.copysign(1, self.turn)) % (2 * math.pi) / abs(self.turn)


def _arc(p: Piece) -> _Arc | None:
    """The circle of a piece; None if it is straight."""
    if p.mid is None:
        return None
    ax, ay = p.start
    bx, by, cx, cy = p.mid[0] - ax, p.mid[1] - ay, p.end[0] - ax, p.end[1] - ay
    d = 2 * (bx * cy - by * cx)
    if abs(d) < 1e-12:
        return None
    b2, c2 = bx * bx + by * by, cx * cx + cy * cy
    ux, uy = (cy * b2 - by * c2) / d, (bx * c2 - cx * b2) / d
    r = math.hypot(ux, uy)
    if r > 1e5:
        return None  # straight for all that a board can show
    a0, a1, am = math.atan2(-uy, -ux), math.atan2(cy - uy, cx - ux), math.atan2(by - uy, bx - ux)
    turn = (a1 - a0) % (2 * math.pi)
    if (am - a0) % (2 * math.pi) > turn:
        turn -= 2 * math.pi
    return _Arc((ax + ux, ay + uy), r, a0, turn)


def _length(p: Piece) -> float:
    a = _arc(p)
    return abs(a.turn) * a.r if a else math.dist(p.start, p.end)


def _middle(p: Piece) -> Pt:
    a = _arc(p)
    return a.at(0.5) if a else ((p.start[0] + p.end[0]) / 2, (p.start[1] + p.end[1]) / 2)


def _back(p: Piece) -> Piece:
    return Piece(p.end, p.start, p.mid)


def _points(pieces) -> list[Pt]:
    """The corners of a finely flattened run of pieces, without the last end."""
    out = []
    for p in pieces:
        out.append(p.start)
        if a := _arc(p):
            n = max(2, math.ceil(abs(a.turn) / (2 * math.acos(max(0.0, 1 - SAG_MM / a.r)))))
            out += [a.at(k / n) for k in range(1, n)]
    return out


def _area(pieces) -> Polygon:
    pts = _points(pieces)
    return Polygon(pts) if len(pts) > 2 else Polygon()


def _shifted(p: Piece, by: float) -> Piece | None:
    """The piece moved to its right by ``by``, an arc about the same centre; None if nothing is left of the arc."""
    a = _arc(p)
    if a is None:
        dx, dy = p.end[0] - p.start[0], p.end[1] - p.start[1]
        n = math.hypot(dx, dy)
        x, y = -dy / n * by, dx / n * by
        return Piece((p.start[0] + x, p.start[1] + y), (p.end[0] + x, p.end[1] + y))
    r = a.r - by if a.turn > 0 else a.r + by
    if r <= 1e-3:
        return None
    b = _Arc(a.c, r, a.a0, a.turn)
    return Piece(b.at(0), b.at(1), b.at(0.5))


def _joined(p: Piece, q: Piece) -> Piece | None:
    """One piece for two that run on from each other, if there is one."""
    a, b = _arc(p), _arc(q)
    if a is None and b is None:
        dx, dy, ex, ey = p.end[0] - p.start[0], p.end[1] - p.start[1], q.end[0] - q.start[0], q.end[1] - q.start[1]
        long = math.hypot(q.end[0] - p.start[0], q.end[1] - p.start[1])
        if dx * ex + dy * ey > 0 and abs(dx * (q.end[1] - p.start[1]) - dy * (q.end[0] - p.start[0])) <= 1e-4 * long:
            return Piece(p.start, q.end)
    elif a and b and a.turn * b.turn > 0 and abs(a.turn + b.turn) < math.radians(300) and math.dist(a.c, b.c) < 1e-3 and abs(a.r - b.r) < 1e-3:
        return Piece(p.start, q.end, p.end)
    return None


def _tidy(pieces: list[Piece]) -> list[Piece]:
    """A closed run without corners that are none."""
    out: list[Piece] = []
    for p in pieces:
        if out and (one := _joined(out[-1], p)):
            out[-1] = one
        else:
            out.append(p)
    while len(out) > 2 and (one := _joined(out[-1], out[0])):
        out = [one, *out[1:-1]]
    return out


# ---- what the file says and Board does not ---------------------------------------------------------------


@dataclass
class _Drawn:
    arcs: list[_Arc] = field(default_factory=list)  # on Edge.Cuts, a circle as one full turn
    zones: dict[str, list[Piece]] = field(default_factory=dict)  # the outlines that hold an arc
    teardrops: set[str] = field(default_factory=set)


_read: dict[bytes, _Drawn] = {}
_lock = threading.Lock()


def _pieces_of(node) -> list[Piece]:
    """The outline a (pts ...) list describes. Between two arcs that do not meet, and at the end, KiCad draws a straight line."""
    out: list[Piece] = []
    last = first = None

    def to(p):
        nonlocal last, first
        if last is not None and math.dist(last, p) > 1e-6:
            out.append(Piece(last, p))
        elif last is not None:
            p = last
        first, last = first or p, p
        return p

    for c in node or ():
        if type(c) is not list:
            continue
        if c[0] == "xy":
            to(xy(c))
        elif c[0] == "arc" and (s := xy(child(c, "start"))) and (m := xy(child(c, "mid"))) and (e := xy(child(c, "end"))):
            s = to(s)
            if math.dist(s, e) > 1e-6:
                out.append(Piece(s, e, m))
            else:  # a full circle, with ``mid`` on the far side: two halves
                x, y, dx, dy = (s[0] + m[0]) / 2, (s[1] + m[1]) / 2, (m[0] - s[0]) / 2, (m[1] - s[1]) / 2
                out += [Piece(s, m, (x + dy, y - dx)), Piece(m, s, (x - dy, y + dx))]
            last = e
    if out and math.dist(last, first) > 1e-6:
        out.append(Piece(last, first))
    elif out:
        out[-1] = Piece(out[-1].start, first, out[-1].mid)
    return out


def _edge_arcs(node, prefix: str, tf) -> list[_Arc]:
    out = []
    for c in node:
        if type(c) is not list or not c or c[0] not in (prefix + "arc", prefix + "circle") or value(c, "layer") != "Edge.Cuts":
            continue
        if c[0].endswith("circle"):
            if (m := xy(child(c, "center"))) and (e := xy(child(c, "end"))) and (r := math.dist(m, e)) > 0:
                out.append(_Arc(tf(m), r, 0.0, 2 * math.pi))
            continue
        s, m, e = (xy(child(c, k)) for k in ("start", "mid", "end"))
        if s and m and e:
            a = _arc(Piece(tf(s), tf(e), tf(m)))
        elif s and e:  # older files: the centre, where it starts, and the angle
            s, e = tf(s), tf(e)
            a = _Arc(s, math.dist(s, e), math.atan2(e[1] - s[1], e[0] - s[0]), math.radians(fvalue(c, "angle", 0.0) or 1e-9))
        else:
            continue
        if a:
            out.append(a)
    return out


def _drawn(board: Board) -> _Drawn:
    """Read once per state of the file. A file that is gone or cannot be read leaves everything straight."""
    try:
        data = board.path.read_bytes()
    except OSError:
        return _Drawn()
    key = hashlib.sha256(data).digest()
    with _lock:
        if key in _read:
            return _read[key]
    out = _Drawn()
    try:
        root = sx.parse(data.decode("utf-8").replace("\r\n", "\n"))
    except (ValueError, UnicodeDecodeError):
        return out
    out.arcs = _edge_arcs(root, "gr_", lambda p: p)
    for fp in children(root, "footprint"):
        x, y, *turn = (float(v) for v in child(fp, "at")[1:4] if not isinstance(v, list) and v != "unlocked")
        c, s = math.cos(math.radians(turn[0] if turn else 0)), math.sin(math.radians(turn[0] if turn else 0))
        out.arcs += _edge_arcs(fp, "fp_", lambda p, x=x, y=y, c=c, s=s: (x + p[0] * c + p[1] * s, y - p[0] * s + p[1] * c))
    for z in children(root, "zone"):
        uid = str(value(z, "uuid") or value(z, "tstamp", ""))
        if child(child(z, "attr") or [], "teardrop"):
            out.teardrops.add(uid)
        pts = child(child(z, "polygon") or [], "pts")
        if child(pts or [], "arc"):
            out.zones[uid] = _pieces_of(pts)
    with _lock:
        _read[key] = out
        for old in list(_read)[:-3]:
            del _read[old]
    return out


def _with_arcs(ring, arcs: list[_Arc]) -> list[Piece]:
    """A ring of straight pieces with the arcs it was flattened from put back. Which way the ring goes, and where cut-outs meet it, ``Board`` has
    worked out already."""
    pts = shapely.get_coordinates(ring)[:-1]
    if len(pts) < 3:
        return []
    nxt = np.roll(pts, -1, axis=0)
    mid, whose = (pts + nxt) / 2, np.full(len(pts), -1)
    chord = np.hypot(*(nxt - pts).T)
    for k, a in enumerate(arcs):
        on = np.abs(np.hypot(*(pts - a.c).T) - a.r) < 0.003
        on &= np.roll(on, -1) & (chord < 0.3) & (np.abs(np.hypot(*(mid - a.c).T) - a.r) < chord**2 / (4 * a.r) + 0.003)
        if on.any():
            on &= a.share(np.arctan2(mid[:, 1] - a.c[1], mid[:, 0] - a.c[0])) <= 1
            whose[on & (whose < 0)] = k
    n = len(pts)
    first = next((i for i in range(n) if whose[i] != whose[i - 1] or whose[i] < 0), 0)
    P = [tuple(map(float, p)) for p in pts]
    out, i = [], 0
    while i < n:
        a, b = (first + i) % n, i + 1
        k = whose[a]
        while k >= 0 and b < n and whose[(first + b) % n] == k:
            b += 1
        if k < 0:
            out.append(Piece(P[a], P[(first + b) % n]))
        else:
            c, idx = arcs[k], [(first + j) % n for j in range(i, b + 1)]
            ang = np.unwrap(np.arctan2(pts[idx, 1] - c.c[1], pts[idx, 0] - c.c[0]))
            cut = 2 if abs(ang[-1] - ang[0]) > math.radians(300) else 1  # a full circle has no three points that tell it
            at = [ang[0] + (ang[-1] - ang[0]) * j / (2 * cut) for j in range(2 * cut + 1)]
            q = [P[idx[0]], *((c.c[0] + c.r * math.cos(t), c.c[1] + c.r * math.sin(t)) for t in at[1:-1]), P[idx[-1]]]
            out += [Piece(q[2 * j], q[2 * j + 2], q[2 * j + 1]) for j in range(cut)]
        i = b
    return _tidy(out)


def _outline_of(zone, drawn: _Drawn) -> list[Piece]:
    """The outline of a zone, with its arcs if the file still holds the outline this board was read with. Empty for a drawn shape, which has none."""
    if zone.outline is None:  # Board cannot hold a circle that the file writes as one arc
        return drawn.zones.get(zone.uuid, [])
    c = zone.outline.exterior
    if ring := drawn.zones.get(zone.uuid):
        there = {(round(x, 4), round(y, 4)) for x, y in c.coords}
        near = LineString([*(q := _points(ring)), q[0]])
        if all((round(p.start[0], 4), round(p.start[1], 4)) in there for p in ring) and shapely.distance(near, shapely.points(c.coords)).max() < 0.002:
            return ring
    return _with_arcs(c, [])


def _rings(poly: Polygon, arcs: list[_Arc]) -> list[list[Piece]]:
    """The outside and the holes of an area, each running so that the area lies on its right."""
    poly = orient(poly, 1.0)
    return [r for g in (poly.exterior, *poly.interiors) if (r := _with_arcs(g, arcs))]


# ---- where the outline may be ----------------------------------------------------------------------------


def _grown(geoms, by):
    """Each shape grown by its own distance, and never less than a true circle would."""
    return shapely.buffer(np.asarray(geoms, dtype=object), np.asarray(by, dtype=float) / math.cos(math.pi / 32), quad_segs=8)


def _polygons(g):
    """What has an area: a cut also leaves points, lines and specks."""
    return unary_union([q for q in getattr(g, "geoms", [g]) if q.geom_type == "Polygon" and q.area > 1e-9])


def _whole(g):
    return g if g.is_valid else g.buffer(0)


def _board_area(board: Board, drawn: _Drawn, zone: Polygon) -> tuple[Polygon | None, list[list[Piece]]]:
    """The piece of board that the zone is on, with true arcs, and its edges."""
    pieces = [g for g in [board.outline, *getattr(board.area, "geoms", [board.area] if board.area is not None else [])] if g is not None and not g.is_empty]
    here = next((g for g in pieces if g.intersects(zone)), pieces[0] if pieces else None)  # the outline comes first: it knows the cut-outs
    if here is None:
        return None, []
    rings = _rings(here, drawn.arcs)
    return _whole(Polygon(_points(rings[0]), [_points(r) for r in rings[1:]])), rings


class _Clear:
    """How far this zone's copper keeps from other nets': the largest of what the board, both net classes, the zone and the other item ask for."""

    def __init__(self, board: Board, zone):
        try:
            rules = json.loads(board.path.with_suffix(".kicad_pro").read_text())["board"]["design_settings"]["rules"]
        except (OSError, ValueError, KeyError, TypeError):
            rules = {}
        number = lambda k: float(v) if isinstance(v := rules.get(k, KICAD_DEFAULTS.get(k, 0.0)), (int, float)) else 0.0  # noqa: E731
        self.classes, self.hole = class_clearances(board), max(number("min_hole_clearance"), zone.clearance)
        self.least = max(number("min_clearance"), zone.clearance, self.classes.get(zone.net, self.classes[""]))

    def to(self, net: str, own: float = 0.0) -> float:
        return max(self.least, own, self.classes.get(net, self.classes[""]) if net else 0.0)


def _others(board: Board, zone, layer: str, clear: _Clear) -> tuple[list, list[float]]:
    """(shapes, how far to grow each): the copper of other nets on this layer but for their zones, and the holes. A track is its middle line and a
    via its middle: grown once by all of it they have a third of the corners, and to unite them takes a third of the time."""
    shapes, gaps = [], []

    def add(g, gap):
        shapes.append(g)
        gaps.append(gap)

    for t in board.tracks:
        if t.layer == layer and t.net != zone.net:
            add(t.line, t.width / 2 + clear.to(t.net))
    for v in board.vias:
        if v.net != zone.net and layer in via_layers(board, v):
            add(Point(v.at), v.size / 2 + clear.to(v.net))
    for p in [*board.pads, *board.loose]:
        if layer in p.layers and (p.net != zone.net or not p.net):
            add(p.poly, clear.to(p.net, p.clearance))
    for fp in board.footprints:
        for at, r in fp.holes:
            add(Point(at), r + max(clear.hole, fp.clearance))
    return shapes, gaps


def _beside(board: Board, zone, layer: str, clear: _Clear, mine: Polygon, drawn: _Drawn) -> list[tuple]:
    """[(another net's zone, its area, how far to keep)] of those that hold their ground against this one. Where two outlines overlap already, the
    priority settles who gives way, and it stays so. With equal priorities it settles nothing, and KiCad calls the overlap an error."""
    out = []
    for z in board.zones:
        if z is zone or z.keepout or layer not in z.layers or z.net == zone.net and z.net:
            continue
        ring = _outline_of(z, drawn)
        area = _whole(_area(ring)) if ring else unary_union(z.fills.get(layer, []))
        if area.is_empty or z.priority != zone.priority and not area.intersection(mine).buffer(-SETTLED_MM).is_empty:
            continue
        out.append((z, area, clear.to(z.net, z.clearance)))
    return out


def _banned(board: Board, layer: str) -> list:
    """Rule areas that let no pour in. A fill may touch their edge."""
    return [_whole(z.outline) for z in board.zones if z.keepout and layer in z.layers and "copperpour" in z.bans and z.outline is not None] + [
        g for g, on, bans in board.part_keepouts if layer in on and "copperpour" in bans]


# ---- what the outline could run alongside ----------------------------------------------------------------


class _Looks:
    """The drawn outline, as points along it with the direction it has there."""

    def __init__(self, ring: LineString):
        n = max(8, math.ceil(ring.length / STEP_MM))
        self.step = ring.length / n
        self.at = shapely.get_coordinates(shapely.line_interpolate_point(ring, (np.arange(n) + 0.5) * self.step))
        on = shapely.get_coordinates(shapely.line_interpolate_point(ring, np.arange(n + 1) * self.step))
        d = np.diff(on, axis=0)
        self.dir = d / np.maximum(np.hypot(*d.T), 1e-9)[:, None]
        self.line = ring

    def along(self, p: Piece, gap: float) -> tuple[float, float, float, np.ndarray]:
        """(how far the outline runs alongside, how far it is from where it would run at ``gap``, on which side (right is positive), where along the piece)"""
        a = _arc(p)
        if a is None:
            s, e = np.array(p.start), np.array(p.end)
            long = math.dist(p.start, p.end)
            if long < 1e-6:
                return 0.0, 0.0, 0.0, np.zeros(0)
            u, q = (e - s) / long, self.at - s
            where, off = q @ u / long, u[0] * q[:, 1] - u[1] * q[:, 0]
            cos = np.abs(self.dir @ u)
        else:
            q = self.at - a.c
            rho, ang = np.hypot(*q.T), np.arctan2(q[:, 1], q[:, 0])
            where, off = a.share(ang), (a.r - rho) * math.copysign(1, a.turn)
            cos = np.abs(self.dir[:, 0] * -np.sin(ang) + self.dir[:, 1] * np.cos(ang))
        off_by = np.abs(np.abs(off) - gap)
        hit = (where >= 0) & (where <= 1) & (off_by <= REACH_MM) & (cos >= ALONG_COS)
        n = int(hit.sum())
        return (n * self.step, float(off_by[hit].mean()), float(off[hit].mean()), where[hit]) if n else (0.0, 0.0, 0.0, np.zeros(0))


def _turned(pieces: list[Piece]) -> float:
    """By how much the direction changes from the end of the first piece to the start of the last, all turns between them added up."""
    ways = []
    for p in pieces:
        if a := _arc(p):
            s = math.copysign(math.pi / 2, a.turn)
            ways.append((a.a0 + s, a.a0 + a.turn + s, a.turn))
        else:
            w = math.atan2(p.end[1] - p.start[1], p.end[0] - p.start[0])
            ways.append((w, w, 0.0))
    bends = sum((b[0] - a[1] + math.pi) % (2 * math.pi) - math.pi for a, b in zip(ways, ways[1:]))
    return bends + sum(w[2] for w in ways[1:-1])


def _corners(ring: list[Piece], follows: list[float], looks: _Looks, gap: float) -> dict[int, float]:
    """The pieces between two edges that the outline follows, if it goes round that corner with them: {which: its weight}. A square corner of the
    outline has no direction in common with the round corner of the board, and that is just the one to follow."""
    out, n = {}, len(ring)
    for i in range(n):
        if not follows[i] or follows[(i + 1) % n]:
            continue
        run = [(i + 1 + k) % n for k in range(3) if n > k + 1]
        run = run[: next((k for k, j in enumerate(run) if follows[j]), len(run))]
        end = (run[-1] + 1) % n
        if end == i or not follows[end] or abs(_turned([ring[j] for j in (i, *run, end)])) > CORNER:
            continue  # the way round the back of a small neighbour is no corner
        a, b = ring[i], ring[end]
        reach = LineString([*_points([ring[j] for j in run]), ring[run[-1]].end])
        if _arc(a) is None and _arc(b) is None:  # where the two edges would meet
            u, v = (a.end[0] - a.start[0], a.end[1] - a.start[1]), (b.end[0] - b.start[0], b.end[1] - b.start[1])
            d = u[0] * v[1] - u[1] * v[0]
            if abs(d) > 0.05 * math.hypot(*u) * math.hypot(*v):
                t = ((b.start[0] - a.end[0]) * v[1] - (b.start[1] - a.end[1]) * v[0]) / d
                tip = (a.end[0] + u[0] * t, a.end[1] + u[1] * t)
                if t > 0 and math.dist(tip, a.end) < 3 * reach.length + 1:
                    reach = LineString([_middle(ring[run[len(run) // 2]]), tip])
        if looks.line.distance(reach) <= gap + REACH_MM:
            out |= {j: min(follows[i], follows[end]) for j in run}
    return out


def _straights(tracks: list) -> list[tuple[Piece, float]]:
    """[(middle line, width)] of straight tracks of one net, those that run on from each other as one."""
    lines = defaultdict(list)
    for t in tracks:
        if len(t.pts) == 2 and (long := math.dist(*t.pts)) > 1e-6:
            (x0, y0), (x1, y1) = sorted(t.pts)
            u = ((x1 - x0) / long, (y1 - y0) / long)
            u = (0.0, 1.0) if abs(u[0]) < 1e-6 else u
            lines[t.width, round(u[0], 4), round(u[1], 4), round(u[0] * y0 - u[1] * x0, 2)].append(sorted((u[0] * x + u[1] * y, (x, y)) for x, y in t.pts))
    out = []
    for (w, *_), runs in lines.items():
        runs.sort()
        now = runs[0]
        for r in runs[1:]:
            if r[0][0] <= now[1][0] + 1e-3:
                now = [now[0], max(now[1], r[1])]
            else:
                out.append((now, w))
                now = r
        out.append((now, w))
    return [(Piece(a[1], b[1]), w) for (a, b), w in out if b[0] - a[0] >= TRACK_MM]


def _pad_rows(fp, layer: str, net: str, clear: _Clear) -> list[tuple[Piece, float]]:
    """[(edge, how far to keep)]: both long sides of every row of pads of other nets."""
    pads = [p for p in fp.pads if layer in p.layers and (p.net != net or not net)]
    if len(pads) < ROW_PADS:
        return []
    c, s = math.cos(math.radians(fp.angle)), math.sin(math.radians(fp.angle))
    there = lambda p: (p[0] * c - p[1] * s, p[0] * s + p[1] * c)  # noqa: E731  # into the part's own axes
    back = lambda p: (p[0] * c + p[1] * s, -p[0] * s + p[1] * c)  # noqa: E731
    boxes = []
    for p in pads:
        q = np.array([there(v) for v in shapely.get_coordinates(p.poly)])
        boxes.append((*q.min(axis=0), *q.max(axis=0), clear.to(p.net, p.clearance)))
    out = []
    for ax in (0, 1):  # the row runs along this axis
        rows = defaultdict(list)
        for b in boxes:
            rows[round(b[1 - ax], 1), round(b[3 - ax], 1)].append(b)
        for row in rows.values():
            row.sort(key=lambda b: b[ax])
            free = [b[ax] - a[ax + 2] for a, b in zip(row, row[1:])]
            if len(row) < ROW_PADS or max(free) > 3 * min(b[ax + 2] - b[ax] for b in row) + 1:
                continue
            lo, hi, gap = row[0][ax], row[-1][ax + 2], max(b[4] for b in row)
            for edge in (min(b[1 - ax] for b in row), max(b[3 - ax] for b in row)):
                a, b = ((lo, edge), (hi, edge)) if ax == 0 else ((edge, lo), (edge, hi))
                out.append((Piece(back(a), back(b)), gap))
    return out


def _guides(board: Board, zone, layer: str, clear: _Clear, looks: _Looks, rings: list, edge: float, beside: list, drawn: _Drawn, room, free, deep) -> tuple[Guide, ...]:
    """The edges worth running alongside, the best first: those the outline is near to for the longest way. ``room``: where the board lets
    an outline be, ``free``: where other copper does so too, ``deep``: the inner part of the drawn outline."""
    found: list[tuple[float, Guide]] = []
    weigh = lambda far, off: far / (0.25 + off) if far >= LONG_MM else 0.0  # noqa: E731

    def ring_of(ring: list[Piece], gap: float, what: str, end_of_board: bool = False):
        got = [looks.along(p, gap) for p in ring]
        w = [weigh(min(far, _length(p)), off) if end_of_board or side > 0 else 0.0 for p, (far, off, side, _) in zip(ring, got)]
        w = [x if x and fits(p, gap, where, end_of_board) else 0.0 for p, x, (*_, where) in zip(ring, w, got)]
        for k, x in _corners(ring, w, looks, gap).items():
            if (q := _shifted(ring[k], gap)) and shapely.intersects_xy(room, *_middle(q)):  # not in a notch or round a tab too narrow for the gap
                w[k] = x * 0.99  # behind the edges it lies between
        found.extend((x, Guide(p, gap, what)) for p, x in zip(ring, w) if x)

    def share(area, p: Piece | None, where) -> float:
        """How much of these places along the piece lies in the area."""
        if p is None or not len(where):
            return 0.0
        a = _arc(p)
        x, y = (np.array([a.at(t) for t in where]).T if a else (np.array(p.start) + np.outer(where, np.subtract(p.end, p.start))).T)
        return float(shapely.intersects_xy(area, x, y).mean())

    def fits(p: Piece, gap: float, where, end_of_board: bool = False) -> bool:
        """Is the place alongside free for most of the way? Behind another track or beyond a pad row it is not. And does the pour stop here?"""
        return share(free, _shifted(p, gap), where) >= 0.7 and (end_of_board or share(deep, p, where) <= 0.3)

    def line(p: Piece, gap: float, what: str, half: float = 0.0):
        far, off, side, where = looks.along(p, gap + half)
        if not (w := weigh(far, off)):
            return
        if side < 0:
            p, where = _back(p), 1 - where
        p = _shifted(p, half) if half else p
        if p and fits(p, gap, where):
            found.append((w, Guide(p, gap, what)))

    for r in rings:
        ring_of(r, edge + HAIR_MM, "board edge", True)
    for z, area, gap in beside:
        if z.uuid not in drawn.teardrops and (ring := _outline_of(z, drawn)):
            if not area.is_empty and _area(ring).exterior.is_ccw:  # its own area on the right: turned round, this zone lies there
                ring = [_back(p) for p in reversed(ring)]
            ring_of(_tidy(ring), gap + HAIR_MM, f"zone {z.net}".strip())
    near = box(*looks.line.bounds).buffer(REACH_MM + 1)
    tracks = defaultdict(list)
    for t in board.tracks:
        if t.layer == layer and t.net != zone.net and not t.graphic and t.line.intersects(near):
            tracks[t.net].append(t)
    for net, ts in sorted(tracks.items()):
        gap = clear.to(net) + HAIR_MM
        for p, w in _straights(ts):
            line(p, gap, f"track {net}".strip(), w / 2)
        for t in ts:
            if t.is_arc and len(t.pts) > 2:
                line(Piece(t.pts[0], t.pts[-1], t.pts[len(t.pts) // 2]), gap, f"track {net}".strip(), t.width / 2)
    for fp in board.footprints:
        if len(fp.pads) >= ROW_PADS and Point(fp.at).dwithin(near, 60):
            for p, gap in _pad_rows(fp, layer, zone.net, clear):
                line(p, gap + HAIR_MM, f"pads {fp.ref}".strip())
    out, seen = [], set()
    for _, g in sorted(found, key=lambda x: (-round(x[0], 6), x[1].what, x[1].piece.start, x[1].piece.end)):
        key = frozenset((round(x, 2), round(y, 2)) for x, y in (g.piece.start, g.piece.end, _middle(g.piece)))
        if key not in seen:
            seen.add(key)
            out.append(g)
    return tuple(out[:MOST_GUIDES])


# ---- the board's own symmetry ----------------------------------------------------------------------------


def _reflect(xy_, point: Pt, u: Pt):
    """Points mirrored about the line through ``point`` along the unit vector ``u``."""
    q = np.asarray(xy_, dtype=float) - point
    return point + 2 * np.multiply.outer(q @ u, u) - q


def _axis_angles(ring, c: Pt) -> list[float]:
    """Angles at which a symmetry line through ``c`` may run, the likeliest first. With the outline as complex numbers z(k) at equal steps, a mirror
    line at the angle f means z(k) = exp(2if) conj(z(s-k)) for some s, and the sum of z(k) z(s-k) then is as large as it can be, with the angle 2f."""
    n = 1024
    p = shapely.get_coordinates(shapely.line_interpolate_point(ring, np.arange(n) / n, normalized=True)) - c
    z = p[:, 0] + 1j * p[:, 1]
    s = np.fft.ifft(np.fft.fft(z) ** 2)
    size = np.abs(s)
    top = (size >= np.roll(size, 1)) & (size >= np.roll(size, -1)) & (size > 0.95 * (np.abs(z) ** 2).sum())
    best = sorted(np.flatnonzero(top), key=lambda k: -size[k])[:16]
    return [0.0, math.pi / 2, *(float(np.angle(s[k])) / 2 % math.pi for k in best)]


def _axes(area: Polygon) -> tuple[Axis, ...]:
    """The lines about which the outside of the board is symmetric. A line of symmetry runs through the centre of the area. Cut-outs may differ, and
    then the axis says so and comes later: a screw hole on one side does not take the board's shape its middle."""
    c = np.array(Polygon(area.exterior).centroid.coords[0])
    ring = area.exterior.simplify(SYMMETRIC_MM / 10)
    pts = np.concatenate([shapely.get_coordinates(ring)[:-1], shapely.get_coordinates(shapely.line_interpolate_point(ring, np.arange(512) / 512, normalized=True))])
    shapely.prepare(ring)
    unit = lambda a: np.array([math.cos(a), math.sin(a)])  # noqa: E731

    def off(a: float) -> float:
        return float(shapely.distance(ring, shapely.points(_reflect(pts, c, unit(a)))).max())

    found: list[float] = []
    apart = lambda a, b: abs((a - b + math.pi / 2) % math.pi - math.pi / 2)  # noqa: E731
    for a in _axis_angles(ring, c):
        even = round(a / (math.pi / 4)) * math.pi / 4
        if apart(a, even) < 0.01 and off(even) <= SYMMETRIC_MM:
            a = even
        elif off(a) > SYMMETRIC_MM + 0.005 * ring.length / 4:
            continue  # no small turn makes this one fit
        else:
            for step in (4e-4, 4e-5):  # the points along the outline are a step apart: the angle is as coarse
                a = min((a + k * step for k in range(-10, 11)), key=off)
        if all(apart(a, b) > 0.02 for b in found) and off(a) <= SYMMETRIC_MM:
            found.append(a % math.pi)
    if 4 * math.pi * Polygon(ring).area > 0.9995 * ring.length**2:
        found = [a for a in found if apart(a, 0) < 1e-6 or apart(a, math.pi / 2) < 1e-6]  # a round board: every line is one
    holes = unary_union([Polygon(h) for h in area.interiors])

    def same_holes(a: float) -> bool:
        if holes.is_empty:
            return True
        other = shapely.transform(holes, lambda p: _reflect(p, c, unit(a)))
        return shapely.hausdorff_distance(holes, other) <= SYMMETRIC_MM

    out = []
    for a in found:
        x, y = (0.0 if abs(v) < 1e-9 else float(v) for v in unit(a))
        if abs(y) > abs(x) + 1e-9 and y > 0 or abs(y) <= abs(x) + 1e-9 and x < 0:
            x, y = 0.0 - x, 0.0 - y  # upright ones point up, the others to the right
        how, order = ("upright", 0) if x == 0 else ("level", 1) if y == 0 else (f"at {math.degrees(math.atan2(-y, x)) % 180:.0f}°", 2)
        even = same_holes(a)
        out.append(((not even, order, round(math.atan2(y, x), 6)), Axis((float(c[0]), float(c[1])), (x, y), f"board outline, {how}" + ("" if even else ", but its cut-outs differ"))))
    return tuple(a for _, a in sorted(out, key=lambda t: t[0])[:MOST_AXES])


# ---- all of it -------------------------------------------------------------------------------------------


def context(board: Board, zone_uuid: str, layer: str) -> Context:
    """What the outline of this zone has around it on ``layer``. Raises KeyError for a zone that is not there, ValueError for one whose
    outline encloses nothing."""
    zone = next((z for z in board.zones if z.uuid == zone_uuid), None)
    if zone is None:
        raise KeyError(f"no zone {zone_uuid}")
    drawn = kept(board, ("reshape file",), lambda: _drawn(board))
    if layer not in zone.layers or _area(_outline_of(zone, drawn)).area < SPECK_MM2:
        raise ValueError(f"this zone has no outline on {layer}")
    return kept(board, ("reshape", zone_uuid, layer), lambda: _context(board, zone, layer, drawn))


def _context(board: Board, zone, layer: str, drawn: _Drawn) -> Context:
    mine = _whole(_area(_outline_of(zone, drawn)))
    edge = max((mm for mm, _, _ in edge_limits(board.path, layer)), default=0.0)
    area, rings = _board_area(board, drawn, mine)
    if area is None:
        x0, y0, x1, y1 = unary_union([box(*mine.bounds), *(box(*p.poly.bounds) for p in board.pads)]).bounds
        inside = box(x0 - 50, y0 - 50, x1 + 50, y1 + 50)  # no closed outline: nothing is known to end the board
    else:
        inside = area.buffer(-(edge + SAG_MM) / math.cos(math.pi / 64), quad_segs=16)
    around = mine.buffer(FAR_MM, quad_segs=2)
    inside = _polygons(inside.intersection(around))
    clear = _Clear(board, zone)
    shapes, gaps = _others(board, zone, layer, clear)
    beside = _beside(board, zone, layer, clear, mine, drawn)
    grown = _grown([*shapes, *(a for _, a, _ in beside)], [*gaps, *(g for *_, g in beside)])
    limits = np.array([*grown, *_banned(board, layer)], dtype=object)
    shapely.prepare([mine, around])
    limits = limits[shapely.intersects(around, limits)] if len(limits) else limits
    outside = limits[~shapely.covers(mine, limits)] if len(limits) else limits
    avoid = _polygons(unary_union(outside).difference(mine)) if len(outside) else Polygon()
    outer = getattr(mine, "geoms", None)
    looks = _Looks((max(outer, key=lambda g: g.area) if outer else mine).exterior)
    band = looks.line.buffer(2 * REACH_MM + edge + 1)
    free = inside.intersection(band).difference(unary_union(limits[shapely.intersects(band, limits)] if len(limits) else []))
    deep = mine.buffer(-UNDER_MM)
    shapely.prepare([inside, free, deep])
    return Context(inside, avoid, _guides(board, zone, layer, clear, looks, rings, edge, beside, drawn, inside, free, deep), kept(board, ("reshape axes", area.bounds), lambda: _axes(area)) if area is not None else ())


# ---- mirroring -------------------------------------------------------------------------------------------


class MirrorError(ValueError):
    """Why an outline has no symmetric form about this line, in words for the user."""


def _unit(axis: Axis) -> np.ndarray:
    u = np.array(axis.direction, dtype=float)
    return u / np.hypot(*u)


def mirrored(outline: Outline, axis: Axis) -> Outline:
    """The mirror image: a second outline beside the first, for whoever wants a copy."""
    return Outline(tuple(_image(list(outline.pieces), axis)))


def _image(pieces: list[Piece], axis: Axis) -> list[Piece]:
    """A run of pieces mirrored and walked backwards, so that it still goes round the same way."""
    m = lambda p: tuple(map(float, _reflect(p, np.array(axis.point), _unit(axis))))  # noqa: E731
    return [Piece(m(p.end), m(p.start), m(p.mid) if p.mid else None) for p in reversed(pieces)]


def mirror(outline: Outline, axis: Axis, keep: str = "larger") -> Outline:
    """The outline made symmetric: the part on one side of the axis stays, and its mirror image takes the place of the other.

    ``keep``: "left" or "right", seen on the screen along the axis's direction, or "larger", the side with more of the area (left if they are equal).
    Raises MirrorError where one outline cannot hold the result: the drawn one does not reach the axis, or the kept part meets it in several
    stretches, which would give several pieces or a hole."""
    if keep not in ("larger", "left", "right"):
        raise ValueError(f"keep is larger, left or right, not {keep}")
    u, o = _unit(axis), np.array(axis.point, dtype=float)
    left = lambda p: float(u[1] * (p[0] - o[0]) - u[0] * (p[1] - o[1]))  # noqa: E731  # how far a point lies to the left

    def snap(p: Pt) -> Pt:
        s = left(p)
        return (p[0] - u[1] * s, p[1] + u[0] * s) if abs(s) <= SNAP_MM else p

    parts: list[Piece] = []
    for p in outline.pieces:
        a = _arc(p)
        p = Piece(snap(p.start), snap(p.end), p.mid if a else None)
        if math.dist(p.start, p.end) > 1e-6:
            parts += _split(p, o, u, left)
    where = [0 if abs(s := left(_middle(p))) <= SNAP_MM and max(abs(left(p.start)), abs(left(p.end))) <= SNAP_MM else (1 if s > 0 else -1) for p in parts]
    sides = {s for s in where if s}
    on_axis = lambda p: abs(left(p)) <= 1e-6  # noqa: E731
    if not any(on_axis(p.start) for p in parts):
        raise MirrorError("The outline lies wholly on one side of this axis, so it has no symmetric form about it. A mirrored copy would be a second zone.")
    if keep == "larger":
        size = {s: abs(sum(_under(p, o, u, left) for p, w in zip(parts, where) if w == s)) for s in (1, -1)}
        side = 1 if size[1] >= size[-1] - 1e-6 else -1
    else:
        side = 1 if keep == "left" else -1
    if side not in sides:
        raise MirrorError(f"Nothing of the outline lies on the {'left' if side == 1 else 'right'} of this axis. Keep the other side.")
    runs = _runs([(p, w == side) for p, w in zip(parts, where)], on_axis)
    runs = [r for r in runs if abs(sum(_under(p, o, u, left) for p in r)) > SPECK_MM2]
    if not runs:
        raise MirrorError("Next to nothing of the outline lies on the side to keep. Keep the other side.")
    along = [sorted(float((np.array(p) - o) @ u) for p in (r[0].start, r[-1].end)) for r in runs]
    if len(runs) > 1:
        *_, b, a = sorted(along, key=lambda t: t[1] - t[0])
        what = "leave a hole in the middle" if a[0] <= b[0] and b[1] <= a[1] else "fall into several pieces"
        raise MirrorError(f"The side to keep meets the axis in {len(runs)} separate stretches, so the mirrored outline would {what}. A zone's outline is one closed line.")
    out = _tidy([*runs[0], *_image(runs[0], axis)])
    if along[0][1] - along[0][0] <= SNAP_MM or not _area(out).is_valid:
        raise MirrorError("The side to keep only touches the axis, so the two halves would hang together at a point.")
    return Outline(tuple(out))


def _split(p: Piece, o, u, left) -> list[Piece]:
    """The piece cut where it crosses the axis. The cuts lie on the axis, exactly."""
    a = _arc(p)
    if a is None:
        s, e = left(p.start), left(p.end)
        if min(abs(s), abs(e)) <= 1e-6 or s * e > 0:
            return [p]
        t = float((np.array(p.start) + (np.array(p.end) - p.start) * (s / (s - e)) - o) @ u)
        m = (float(o[0] + u[0] * t), float(o[1] + u[1] * t))
        return [Piece(p.start, m), Piece(m, p.end)]
    d = left(a.c)
    if a.r - abs(d) <= SNAP_MM:
        return [p]  # it only touches
    foot, half = float((np.array(a.c) - o) @ u), math.sqrt(a.r**2 - d**2)
    cuts = []
    for t in (foot - half, foot + half):
        q = (float(o[0] + u[0] * t), float(o[1] + u[1] * t))
        s = float(a.share(math.atan2(q[1] - a.c[1], q[0] - a.c[0])))
        if 0 < s < 1 and math.dist(q, p.start) > 2 * SNAP_MM and math.dist(q, p.end) > 2 * SNAP_MM:
            cuts.append((s, q))
    ends = [(0.0, p.start), *sorted(cuts), (1.0, p.end)]
    return [Piece(q, r, a.at((s + t) / 2)) for (s, q), (t, r) in zip(ends, ends[1:])]


def _under(p: Piece, o, u, left) -> float:
    """The area between a piece and the axis, with a sign for the way it runs."""
    q = np.array([*_points([p]), p.end]) - o
    along, far = q @ u, u[1] * q[:, 0] - u[0] * q[:, 1]
    return float((np.diff(along) * (far[1:] + far[:-1])).sum() / 2)


def _runs(parts: list[tuple[Piece, bool]], on_axis) -> list[list[Piece]]:
    """The kept pieces, as runs that each start and end on the axis."""
    first = next(i for i, (p, _) in enumerate(parts) if on_axis(p.start))
    runs, now = [], []
    for p, k in parts[first:] + parts[:first]:
        if k:
            now.append(p)
        if now and (not k or on_axis(p.end)):
            runs.append(now)
            now = []
    return runs + ([now] if now else [])
