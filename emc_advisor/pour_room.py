"""May another net's pour give way to a ground via beside a connector, a clamp or a filter capacitor, and how wide a way does it keep?

The cut itself, and whether KiCad's refill would strand a pad, is ``moves.Mover._fill_cuts``; the isolation gaps are kept clear by
``fixes.Placer``. Here is only what such a cut must not touch. When unsure, the pour stays. All limits are own choices."""

from __future__ import annotations

import shapely
from shapely.geometry import Point
from shapely.ops import unary_union

from .roles import FAST_ROLES

FAST_KEEP_MM = 1.0  # from the edge of a fast trace to a cut in a pour beside it, or in the pour that carries its return
AROUND_MM = 8.0  # as far around the cut as a way past it counts: a longer way round is no replacement
LEAST_LEFT_MM = 1.0  # a supply pour keeps at least this
KEEP_SHARE = 0.5  # and at least this share of the way it had there
WIDE_MM = 3.0  # a way this wide counts as wide, whatever it was before
WIDTHS = (5.0, 4.0, 3.0, 2.5, 2.0, 1.5, 1.25, 1.0, 0.75, 0.5, 0.35, 0.25)  # the widths tried, widest first


def _polys(g) -> list:
    return [q for q in getattr(g, "geoms", [g]) if q.geom_type == "Polygon" and not q.is_empty]


def _joined(g, ends: list, width: float) -> list[int | None]:
    """For each of ``ends`` the part of ``g`` it lies on when only copper at least ``width`` wide counts; None where that does not reach it."""
    parts = _polys(g.buffer(-width / 2 + 1e-4, quad_segs=4))
    return [min((k for k, q in enumerate(parts) if q.distance(e) <= width / 2 + 0.01), default=None) for e in ends]


def way_left(before, after, cut, ends: list) -> tuple[float, float]:
    """(how wide the pour is where it is cut, how wide a way it keeps past the cut), up to 5 mm, in steps. ``before`` and ``after`` are its
    copper around the cut; ``ends`` are the places there that it has to join: pads, vias, and where the copper goes on."""
    there = next((w for w in WIDTHS if before.buffer(-w / 2 + 1e-4, quad_segs=4).distance(cut) <= w / 2), 0.0)
    lost, left = 0.0, 0.0
    for w in WIDTHS:
        old, new = _joined(before, ends, w), _joined(after, ends, w)
        # each pair that a way this wide joined must still be joined by one
        if all(b is None or new[j] is not None and new[j] == new[old.index(b)] for j, b in enumerate(old)):
            left = left or w
        else:
            lost, left = lost or w, 0.0
    if lost:
        return lost, left
    beside = next((w for w in WIDTHS if (g := after.buffer(-w / 2 + 1e-4, quad_segs=4)).distance(cut) <= w / 2 + 0.05 and not g.is_empty), 0.0)
    return max(there, beside), beside


class Room:
    """The rule for ``fixes.PourCuts``: why these cuts may not be made ("" if they may), and the widths left by those that may."""

    def __init__(self, ctx, mover):
        self.ctx, self.mover = ctx, mover
        # (zone, layer, rings of the cut) -> (net, before, left); kept for the plans that share a via
        self.left: dict[tuple, tuple] = mover.__dict__.setdefault("_ways_left", {})
        if (known := ctx.__dict__.get("_fast_lines")) is None:
            by_layer: dict[str, list] = {}
            for t in ctx.board.tracks:
                if not t.graphic and ctx.role(t.net) in FAST_ROLES and not ctx.is_quiet(t):
                    for l in {t.layer, *ctx.reference_planes(t.layer)}:
                        by_layer.setdefault(l, []).append(t)
            known = ctx.__dict__["_fast_lines"] = {l: (ts, shapely.STRtree([t.line for t in ts])) for l, ts in by_layer.items()}
        self.fast = known

    def pour(self, net: str) -> str:
        """Why a pour of this net never gives way, or ""."""
        from .fixes import _looks_ground

        name, role = self.ctx.name(net), self.ctx.role(net)
        if net in self.ctx.ground_nets or _looks_ground(name):
            return f"{name} is a ground of its own"
        if role == "switch_node":
            return f"{name} is a switching node"
        if net not in self.ctx.power_nets:
            return f"it is not sure that {name} is a quiet supply"
        return ""

    def __call__(self, cuts: list, have: list) -> str:
        for c in cuts:
            if why := self.pour(c.net) or self._fast_near(c) or self._too_narrow(c, have):
                return why
        return ""

    def _fast_near(self, c) -> str:
        ts, tree = self.fast.get(c.layer, ([], None))
        if not ts:
            return ""
        g = c.geom()
        for i in sorted(tree.query(g, predicate="dwithin", distance=FAST_KEEP_MM + 3.0).tolist()):
            if ts[i].line.distance(g) < ts[i].width / 2 + FAST_KEEP_MM:
                return f"the fast line {self.ctx.name(ts[i].net)} runs beside or over the place"
        return ""

    def _too_narrow(self, c, have: list) -> str:
        m, g = self.mover, c.geom()
        win = Point(g.centroid).buffer(AROUND_MM, quad_segs=8)
        zones = [z for z in m.all_zones if z.net == c.net and not z.keepout and c.layer in z.fills]
        fills = [(m._zone_fill(z, c.layer), z) for z in zones]
        old = unary_union([f.intersection(win) for (f, _), _ in fills if f.intersects(win)])
        if prior := [p.geom() for p in have if p.net == c.net and p.layer == c.layer and p.geom().intersects(win)]:
            old = old.difference(unary_union(prior))
        new = old.difference(g)
        if len([q for q in _polys(new) if q.area > 1e-3]) > len([q for q in _polys(old) if q.area > 1e-3]):
            return f"the cut would split the {self.ctx.name(c.net)} pour"
        rim = old.difference(Point(g.centroid).buffer(AROUND_MM - 0.5, quad_segs=8))
        terms = [t for (_, ts), _ in fills for t in ts if t.intersects(win) and t.intersects(old)]
        before, left = way_left(old, new, g, [*terms, *_polys(rim)])
        if left < min(before, LEAST_LEFT_MM) or left < WIDE_MM and left < KEEP_SHARE * before:
            return f"the {self.ctx.name(c.net)} pour would keep a way only {left:g} mm wide there, of {before:g} mm"
        self.left[c.zone_uuid, c.layer, repr(c.rings)] = (c.net, before, left)
        return ""

    def words(self, cuts: list) -> str:
        """"+3V3 on In2.Cu keeps a way 3 mm wide past it (5 mm before)", for the narrowest of each pour."""
        worst: dict[tuple, tuple] = {}
        for c in cuts:
            if (known := self.left.get((c.zone_uuid, c.layer, repr(c.rings)))) is None:
                continue  # a via shared with a plan of another kind, which does not measure this
            net, before, left = known
            worst[net, c.layer] = min(worst.get((net, c.layer), (99.0, 99.0)), (left, before))
        most = lambda w: f"{w:g} mm" + (" or more" if w >= WIDTHS[0] else "")  # noqa: E731
        return "; ".join(f"{self.ctx.name(n)} on {l} keeps a way {most(left)} wide past it ({most(before)} before)" for (n, l), (left, before) in sorted(worst.items()))
