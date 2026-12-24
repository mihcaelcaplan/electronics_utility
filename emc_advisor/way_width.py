"""How wide is the copper between two pads, all the way? And a smaller pour that keeps those ways.

The width of a way is that of the widest round piece of copper that can travel along it without leaving the copper: its narrowest
spot counts. A trim (``fixes.plan_switch_trim``) keeps each way as wide as it is today, and what it keeps is measured here again."""

from __future__ import annotations

import math

import numpy as np
import shapely
from shapely.ops import unary_union

LEAST_MM = 0.05  # narrower ways are not told apart
MOST_MM = 25.0
STEP = 1.02  # from one measured width to the next
GRID = int(math.log(MOST_MM / LEAST_MM) / math.log(STEP))
SLACK_MM = 0.004  # round shapes are drawn with corners


def _width(k: int) -> float:
    return LEAST_MM * STEP**k


def polygons(g) -> list:
    return [q for q in getattr(g, "geoms", [g]) if q.geom_type == "Polygon" and not q.is_empty]


class Ways:
    """The ways through ``copper`` between ``ends`` (pads, vias, track ends lying on it)."""

    def __init__(self, copper, ends: list):
        self.copper, self.ends, self._at, self._mid = copper, np.array(ends, dtype=object), {}, None

    def pieces(self, width: float) -> list:
        """The copper that a round piece this wide can reach, each connected part by itself."""
        return [q.buffer(width / 2 + SLACK_MM, quad_segs=16) for q in polygons(self.copper.buffer(-width / 2, quad_segs=16))]

    def joined(self, k: int):
        """Which ends does copper of the k-th width join, each with each? As ``pieces`` says; but only where the distance to an end leaves
        it open are they drawn."""
        if (hit := self._at.get(k)) is None:
            n, w = len(self.ends), _width(k)
            r, hit = w / 2 + SLACK_MM, np.zeros((n, n), dtype=bool)
            for q in polygons(self.copper.buffer(-w / 2, quad_segs=16)):
                shapely.prepare(q)
                on = shapely.dwithin(q, self.ends, r * 0.998)  # drawn arcs lie up to 0.0012 r inside the true ones, and up to about 0.01 r outside
                open_ = np.flatnonzero(~on)
                open_ = open_[shapely.dwithin(q, self.ends[open_], r * 1.03 + 1e-3)]
                if len(open_):
                    on[open_] = shapely.intersects(q.buffer(r, quad_segs=16), self.ends[open_])
                hit |= np.outer(on, on)
            self._at[k] = hit
        return hit

    def widest(self, most):
        """The number of the widest width that joins each two ends, looked for only up to their ``most``; -1 for none."""
        out = np.where(self.joined(0), 0, -1)
        todo = [(0, GRID)]
        while todo:
            a, b = todo.pop()
            out[self.joined(b)] = np.maximum(out[self.joined(b)], b)
            if not ((self.joined(a) != self.joined(b)) & (most > a)).any():
                continue
            if b - a > 1:
                m = (a + b) // 2
                out[self.joined(m)] = np.maximum(out[self.joined(m)], m)
                todo += [(a, m), (m, b)]
        return np.minimum(out, most)

    def keeps(self, need) -> bool:
        """Are all ends still joined by ways of at least the widths numbered ``need``?"""
        return all((self.joined(int(k)) | (need < k)).all() for k in np.unique(need[need >= 0]))


def needed(ways: Ways, group: list, cap: list[float]):
    """The width (its number) that the way between each two ends must keep: the one it has today. Two exceptions, where that is
    far more than any current uses: an end takes no more than its ``cap`` (inf: no limit), and ends of one ``group``, such as the
    pads of one transistor, need among each other no more than the group's widest way to anything else."""
    n = len(group)
    g = np.array(group)
    caps = np.array([GRID if math.isinf(c) else max(0, int(math.log(max(c, LEAST_MM) / LEAST_MM) / math.log(STEP))) for c in cap])
    most = np.minimum(caps[:, None], caps[None, :])
    same = g[:, None] == g[None, :]
    need = ways.widest(np.where(same, -1, most))  # between the groups first: it says how far to look within them
    for x in set(group):
        out = need[(g == x)][:, g != x]
        if out.size:
            i = np.flatnonzero(g == x)
            most[np.ix_(i, i)] = np.minimum(most[np.ix_(i, i)], out.max())
    most[np.arange(n), np.arange(n)] = -1
    need = np.where(same, ways.widest(np.where(same, most, -1)), need)
    return need, same


def links(ways: Ways, need) -> list[tuple[int, int, int]]:
    """The pairs of ends (a, b, number of the width) whose ways join all ends as widely as ``need`` says."""
    n = len(ways.ends)
    home = list(range(n))

    def find(a: int) -> int:
        while home[a] != a:
            home[a] = home[home[a]]
            a = home[a]
        return a

    out = []
    a, b = np.triu_indices(n, 1)
    for k in sorted({int(x) for x in need[a, b] if x >= 0}, reverse=True):  # widest first: the way between any two ends then never runs over a narrower one than it needs
        root = np.array([find(x) for x in range(n)])
        m = np.flatnonzero((need[a, b] == k) & (root[a] != root[b]))
        i, j = a[m], b[m]
        d = shapely.distance(ways.ends[i], ways.ends[j])
        for x in np.lexsort((j, i, d)).tolist():
            p, q = int(i[x]), int(j[x])
            if find(p) != find(q):
                home[find(p)] = find(q)
                out.append((p, q, k))
    return out


def _middles(ways: Ways) -> list:
    if ways._mid is None:
        ways._mid = [e.representative_point().coords[0] for e in ways.ends]
    return ways._mid


def at_least(ways: Ways, pairs: list, least: float):
    """What ``corridors`` keeps in any case: the straight strips. A quick look at whether a trim is worth working out."""
    mid = _middles(ways)
    return unary_union([shapely.LineString([mid[i], mid[j]]).buffer(max(_width(k), least) / 2, quad_segs=4) for i, j, k in pairs])


def corridors(ways: Ways, pairs: list, least: float) -> list:
    """Strips of the copper along ``pairs`` (see ``links``), each at least ``least`` wide where there is room."""
    mid = _middles(ways)
    return [_strip(ways, i, j, k, mid, least) for i, j, k in pairs]


def _strip(ways: Ways, i: int, j: int, k: int, mid: list, least: float):
    line, ends = shapely.LineString([mid[i], mid[j]]), [ways.ends[i], ways.ends[j]]
    wide = max(_width(k), least)
    for _ in range(9):  # beside the edge of the pour a strip loses a part of its width: a wider one then has it
        strip = unary_union([line.buffer(wide / 2, quad_segs=8).intersection(ways.copper), *ends])
        if Ways(strip, ends).joined(k)[0, 1]:
            return strip
        wide *= 1.25
    # round a corner: all the copper that a way this wide can use
    return unary_union([q for q in ways.pieces(_width(k)) if q.intersects(ends[0]) and q.intersects(ends[1])][:1] + ends).intersection(ways.copper)


CELLS = 5000  # own choice: squares the copper is divided into for its resistance


def resistances(copper, groups: list, like=None):
    """The resistance, in squares of this copper, between each two of ``groups`` (each a list of pads or vias): inf where nothing joins
    them. ``like``: copper whose grid is used, so that two states of a pour compare."""
    like = copper if like is None else like
    x0, y0, x1, y1 = like.bounds
    h = max(0.05, math.sqrt(like.area / CELLS))
    xs, ys = np.meshgrid(np.arange(x0 + h / 2, x1, h), np.arange(y0 + h / 2, y1, h))
    shapely.prepare(copper)
    there = shapely.contains_xy(copper, xs, ys)
    own = np.full(there.shape, -1)
    for k, g in enumerate(groups):
        spot = unary_union(g).buffer(h * 0.75)
        shapely.prepare(spot)
        own[there & (own < 0) & shapely.contains_xy(spot, xs, ys)] = k
    right, down = there[:, 1:] & there[:, :-1], there[1:] & there[:-1]
    free = there & (own < 0)
    n = len(groups)
    lead = np.zeros((n, n))

    def flow(v):  # into each square from its neighbours
        out = np.zeros_like(v)
        d = np.where(right, v[:, 1:] - v[:, :-1], 0.0)
        out[:, :-1] += d
        out[:, 1:] -= d
        d = np.where(down, v[1:] - v[:-1], 0.0)
        out[:-1] += d
        out[1:] -= d
        return out

    count = np.zeros(there.shape)
    count[:, :-1] += right
    count[:, 1:] += right
    count[:-1] += down
    count[1:] += down
    count[count == 0] = 1.0
    for k in range(n):  # one group at 1 V, all others at 0 V; conjugate gradients
        v = (own == k).astype(float)
        r = np.where(free, flow(v), 0.0)
        z = r / count
        p, rz = z.copy(), float((r * z).sum())
        stop = rz * 1e-7
        for _ in range(3000):
            if rz <= stop or rz == 0.0:
                break
            q = np.where(free, -flow(p), 0.0)
            a = rz / float((p * q).sum())
            v += a * p
            r -= a * q
            z = r / count
            rz, was = float((r * z).sum()), rz
            p = z + rz / was * p
        f = flow(v)
        for j in range(n):
            lead[k, j] = -f[own == j].sum()
    lead = (lead + lead.T) / 2  # its own conductance on the diagonal, minus the others' beside it
    out = np.full((n, n), math.inf)
    linked = np.abs(lead) > 1e-6
    np.fill_diagonal(linked, True)
    for _ in range(n):
        linked = (linked.astype(int) @ linked.astype(int)) > 0
    inv = np.linalg.pinv(lead)
    for i in range(n):
        for j in range(n):
            if i == j:
                out[i, j] = 0.0
            elif linked[i, j]:
                out[i, j] = inv[i, i] + inv[j, j] - 2 * inv[i, j]
    return out
