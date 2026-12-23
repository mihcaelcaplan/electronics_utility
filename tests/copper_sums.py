"""Sums about copper that the tests make themselves: clearances, what is joined, how wide a way is, its resistance.
All on plain shapes or a grid, so that they share neither code nor method with the tool."""

from __future__ import annotations

import numpy as np
import shapely
from boards import Copper, copper


def clashes(items: list[Copper], new: set[str], clearance: float) -> list[str]:
    """Where an item in ``new`` (ids) comes closer than allowed to copper of another net or to another hole."""
    out = []
    for a in items:
        for b in items if a.uid in new else ():
            if a is b or not set(a.layers) & set(b.layers):
                continue
            if a.net != b.net and a.shape.distance(b.shape) < clearance - 0.002:
                out.append(f"{a.what} {a.net} {a.at} is {a.shape.distance(b.shape):.3f} mm from {b.what} {b.net}")
            if a.hole and b.hole and a.hole.distance(b.hole) < 0.25 - 0.002:
                out.append(f"hole at {a.at} is {a.hole.distance(b.hole):.3f} mm from the one at {b.at}")
    return out


def joined(items: list[Copper]) -> dict[str, int]:
    """Pad and via ids -> a number for the piece of joined copper they are in, whatever the nets say."""
    group = list(range(len(items)))

    def find(i):
        while group[i] != i:
            group[i] = i = group[group[i]]
        return i

    tree = shapely.STRtree([c.shape for c in items])
    for i, j in zip(*tree.query([c.shape for c in items], predicate="intersects")):
        if set(items[i].layers) & set(items[j].layers):
            group[find(i)] = find(j)
    return {c.uid: find(i) for i, c in enumerate(items) if c.what in ("pad", "via")}


def broken_or_shorted(before: str, after: str) -> list[str]:
    """Pads and vias that were joined and are not any more, and copper that joins two nets."""
    old, new = joined(copper(before)), joined(copper(after))
    pairs: dict[int, set] = {}
    for u, g in old.items():
        pairs.setdefault(g, set()).add(new.get(u))
    nets: dict[int, set] = {}
    for c in copper(after):
        if c.uid in new:
            nets.setdefault(new[c.uid], set()).add(c.net)
    return [f"a joined piece fell apart into {len(p)}" for p in pairs.values() if len(p) > 1] + [f"{n} are joined" for n in nets.values() if len(n) > 1]


class Grid:
    """One layer of one net as squares. ``ends``: shapes; the squares under each are one contact."""

    def __init__(self, shape, step: float = 0.1):
        x0, y0, x1, y1 = shape.bounds
        self.step = step
        self.x, self.y = np.meshgrid(np.arange(x0 - step, x1 + 2 * step, step), np.arange(y0 - step, y1 + 2 * step, step))
        self.on = shapely.contains_xy(shape, self.x, self.y)
        self.room = np.where(self.on, shapely.distance(shapely.points(self.x, self.y), shape.boundary), 0)

    def under(self, end) -> np.ndarray:
        return shapely.contains_xy(end, self.x, self.y) & self.on

    def width(self, a, b) -> float:
        """The width of the widest way from ``a`` to ``b``: the largest w for which squares at least w/2 from every edge still
        lead from one to the other."""
        lo, hi = 0.0, 2 * float(self.room.max())
        a, b = a.buffer(1e-6), b.buffer(1e-6)
        while hi - lo > 0.04:
            w = (lo + hi) / 2
            free = self.room >= w / 2
            reach = free & shapely.contains_xy(a.buffer(w / 2), self.x, self.y)
            while True:  # flood
                more = reach.copy()
                more[1:] |= reach[:-1]
                more[:-1] |= reach[1:]
                more[:, 1:] |= reach[:, :-1]
                more[:, :-1] |= reach[:, 1:]
                more &= free
                if (more == reach).all():
                    break
                reach = more
            lo, hi = (w, hi) if (reach & shapely.contains_xy(b.buffer(w / 2), self.x, self.y)).any() else (lo, w)
        return lo

    def squares(self, a, b) -> float:
        """The resistance from ``a`` to ``b`` in squares of this copper: 1 V between them, the current out of ``a``."""
        A, B = self.under(a), self.under(b)
        free = self.on & ~A & ~B
        across, down = self.on[:, 1:] & self.on[:, :-1], self.on[1:] & self.on[:-1]

        def flow(v):  # what leaves each square
            dx, dy, out = (v[:, 1:] - v[:, :-1]) * across, (v[1:] - v[:-1]) * down, np.zeros_like(v)
            out[:, :-1] -= dx
            out[:, 1:] += dx
            out[:-1] -= dy
            out[1:] += dy
            return out

        v = A.astype(float)
        r = -flow(v) * free
        p, rr = r.copy(), (r * r).sum()
        for _ in range(5000):  # conjugate gradients
            if rr < 1e-12:
                break
            q = flow(p) * free
            k = rr / (p * q).sum()
            v, r = v + k * p, r - k * q
            rr, old = (r * r).sum(), rr
            p = r + rr / old * p
        return 1 / float(flow(v)[A].sum())
