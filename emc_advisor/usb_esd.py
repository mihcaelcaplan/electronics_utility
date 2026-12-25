"""A marked place for the ESD protection part that a USB connector lacks. It is only shown: nothing is written to the board or the schematic.

checks.check_connector says that the part is missing. Here is only where one could stand; what is in the way of a part, clearances and
isolation gaps are those of the capacitors (stitch_caps.Spots, isolation.py, fixes.Placer)."""

from __future__ import annotations

import math
import re
from contextlib import contextmanager

import numpy as np
import shapely
import shapely.affinity
from shapely.geometry import LineString, Point, box
from shapely.ops import unary_union

from . import isolation
from .board import via_layers
from .checks import _USB_NAME, _goes_on, _guessed, _in_line, _on_line, _settled_grounds, is_usb, line_nets, usb_sign
from .findings import Shape
from .fixes import PLACE_GAP_MM, NewVia, Placer, _meets, design_rules
from .loop_caps import LoopSpots
from .roles import part_kind, pin_name
from .stitch_caps import _copies

# All distances here are own project defaults.
FAR_MM = 10.0  # from the connector's data pads to the part; farther away it is no longer "at the connector"
CROSS = 0.4  # a line crosses the square if its track runs inside it for this share of its width or more; the same for its middle, a square of half the width
DETOUR_MM = 3.0  # farther than this from a line's copper no place is offered
OTHER_SIDE, REROUTE, SHIFT, FAN_OUT, NO_VIA = 3.0, 4.0, 1.5, 1.0, 3.0  # what each counts, in mm of distance
VIA_MM = 1.5  # from the square to its ground via
LARGER_MM = 1.0  # a larger square is shown if it costs no more than this
PITCH = 0.25
NEAR_MM = 4.0  # looked at first
BATCH = 10  # places looked at together
EDGE = 0.1  # from the pads of the small part to the edge of the square
SIZES = {2: ((1.6, "DFN1006-3 or SOT-883"), (2.8, "SOT-553 or SOT-563"), (3.8, "SOT-23-6")),  # courtyards of KiCad's own footprints
         4: ((3.0, "a 2.5 x 1.0 mm DFN-10"), (3.8, "SOT-23-6"))}
KIND = "low-capacitance ESD protection for USB data lines"
DEFAULTS = "The distances used here are this tool's own defaults, not limits from a standard."
# The pads of a small part of this kind, a DFN1006-3: two lines and a ground. A place counts only if it could stand there.
PADS = {"a": box(-0.55, -0.35, -0.15, -0.1), "b": box(-0.55, 0.1, -0.15, 0.35), "gnd": box(0.15, -0.35, 0.55, 0.35)}
BESIDE = 0.5  # mm, the usual thermal gap: a pour of the ground pad's own net this near reaches the pad when the zones are refilled
THIN = 1.0  # mm: from here a pour may reach the ground pad after a refill, but only with the thermal spokes on that side
EQUAL = 0.05  # mm of rank: places this close are equally good
NO_GROUND = "no way to ground"
BRANCH = "a branch of the line that leads past it to "
PAD_GAP = 0.2  # between its two line pads
_SHIELD = re.compile(r"SH(?:IE)?LD|^SH?\d*$|CHASSIS|^MP\d*$|SHELL", re.I)


def _steps(most: float) -> list[float]:
    """0 and, on both sides of it, up to ``most`` in quarters of a mm or less."""
    if most < 0.05:
        return [0.0]
    n = max(1, min(4, math.ceil(most / 0.25)))
    return [round(most * k / n, 3) for k in range(-n, n + 1)]


def _ground(ctx, con) -> tuple[str | None, str]:
    """(the net the connector's ground contacts are on, why there is none)."""
    pads = [p for p in con.pads if p.net in ctx.ground_nets]
    nets = {p.net for p in pads if not _SHIELD.search(pin_name(p))}
    if not nets:
        return None, f"it could not be determined which ground {con.ref} uses{': only its shield is on one' if pads else ''}"
    if len(nets) > 1 and not _settled_grounds(ctx, nets):
        return None, f"it could not be determined which ground {con.ref} uses: its contacts are on {' and '.join(sorted(ctx.name(n) for n in nets))}"
    if _guessed(ctx, sorted(nets)):
        return None, f"it could not be determined whether {' and '.join(sorted(ctx.name(n) for n in nets))} is a ground; confirm it in setup"
    return max(sorted(nets), key=lambda n: sum(p.net == n for p in pads)), ""


def _mask(board) -> str:
    """What to say when the board's own solder mask rule does not allow the small part."""
    least, margin = board.mask
    if (strip := PAD_GAP - 2 * margin) >= least - 1e-6 and strip > 0:
        return ""
    return (f"This board's solder mask rule does not allow a DFN1006-3: only {max(strip, 0):.2g} mm of mask stays between its pads"
            + (f", and the board setup asks for at least {least:g} mm." if least else "."))


class EsdSpots(LoopSpots):
    """Places for a square beside the data pads of one connector."""

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self._first_legs: dict[tuple, list] = {}  # {(connector, line): its tracks before the first branch}

    def seek(self, con, lines: list[str], pads: list, ground: str | None, size: float) -> dict | None:
        """The best place for a square of ``size`` mm; None if there is none."""
        for most in (NEAR_MM, FAR_MM):  # each mm of distance counts at least one, so a good place nearby cannot be beaten from farther away
            got = self._seek(con, lines, pads, ground, size, most)
            if got and got["rank"] <= most:
                break
        # nothing beside the connector: then on the other side also where only one of the lines runs, and the others are led there
        return got or self._seek(con, lines, pads, ground, size, FAR_MM, True)

    def _seek(self, con, lines, pads, ground, size: float, most: float, one_line: bool = False) -> dict | None:
        ctx, h, own = self.ctx, size / 2, {*lines, ground}
        at = unary_union([p.poly for p in pads])
        x0, y0, x1, y1 = at.bounds
        reach = most + h
        X, Y = (np.round(g.ravel(), 3) for g in np.meshgrid(np.arange(x0 - reach, x1 + reach, PITCH), np.arange(y0 - reach, y1 + reach, PITCH)))
        square = shapely.box(X - h, Y - h, X + h, Y + h)
        far = shapely.distance(square, at)
        near = far <= most
        X, Y, square, far = X[near], Y[near], square[near], far[near]
        window = box(x0 - reach - size, y0 - reach - size, x1 + reach + size, y1 + reach + size)
        ways = {n: _way(ctx, con, n) for n in lines}
        trunks = {n: self._trunk(con, n, ways[n]) for n in lines}
        if not all(ways.values()):
            self.why["lines that are not routed yet"] += 1
            return None
        if not all(trunks.values()):
            self.why.update(f"{BRANCH}{self._leads_past(con, n, shapely.Polygon(), '')}" for n in lines if not trunks[n])
            return None
        next_part = [p.poly for n in lines for p in _beyond(ctx, con, n)]
        off = isolation.forbidden(ctx, lines[0], ground or lines[0])
        foreign = [g for v in ctx.board.vias if v.net not in own and (g := Point(v.at).buffer(v.size / 2 + self.rules.clearance)).intersects(window)]
        foreign += [g.buffer(PLACE_GAP_MM) for g, _, _ in self.new if g.intersects(window)]  # copper that is planned, of any net and on any layer
        via_tree = shapely.STRtree(foreign)
        self.near = self.new
        found = []
        for side in "FB":
            bad = np.zeros(len(square), bool)
            bad[via_tree.query(square, predicate="intersects")[0]] = True
            self._body(side, square, bad, off, square, own)
            self._copper(side, square, bad, lines, ground if size == SIZES[2][0][0] else None)
            left = np.flatnonzero(~bad)
            left = left[far[left] <= np.min([shapely.distance(square[left], g) for g in next_part], axis=0)]  # nearer to the connector than to what it protects
            if not len(left):
                continue
            away = np.max([np.min([self._to_track(square[left], trunks[n], l) for l in ctx.board.copper_layers], axis=0) for n in lines], axis=0)
            passes = np.all([self._crosses(square[left], ways[n], f"{side}.Cu") >= CROSS * size for n in lines], axis=0)
            some_pass = np.any([self._crosses(square[left], ways[n], f"{side}.Cu") >= CROSS * size for n in lines], axis=0) if one_line else passes
            q = h / 2
            middle = np.all([self._crosses(shapely.box(X[left] - q, Y[left] - q, X[left] + q, Y[left] + q), ways[n], f"{side}.Cu") >= CROSS * h for n in lines], axis=0)
            rank = far[left] + OTHER_SIDE * (side != con.side) + np.where(middle, 0.0, np.where(passes, SHIFT, REROUTE + away))
            found += [(float(r), side, int(i), bool(p)) for r, i, p, s, d in zip(rank, left, passes, some_pass, away)
                      if d <= DETOUR_MM and (s or side == con.side)]  # on the far side only where the lines cross it: else the detour gains nothing
        found.sort()
        best = None
        fills = {s: bool(ground) and any(not self.placer.ground_fill(l, ground).is_empty for l in self.placer.cu if l != f"{s}.Cu") for s in "FB"}
        no_fill = f"there is no filled {ctx.name(ground)} area on another layer it could lead to" if ground else ""
        for k in range(0, len(found), BATCH):
            some = found[k:k + BATCH]
            if best and some[0][0] >= best["rank"] + EQUAL * best["thin"]:
                break
            fits = self._small_part(lines, pads, ground, X, Y, some, h, ways)
            fans = [fit is None and at[3] for fit, at in zip(fits, some)]
            if any(fans):  # what crosses the square is led over the part's pads anyway: only there the lines' own tracks are not in its way
                with self._without_tracks(lines):
                    again = iter(self._small_part(lines, pads, ground, X, Y, [at for at, f in zip(some, fans) if f], h, ways))
                fits = [next(again) if f else fit for fit, f in zip(fits, fans)]
            for (rank, side, i, passes), fit, fan in zip(some, fits, fans):
                if best and rank >= best["rank"] + EQUAL * best["thin"]:
                    break
                if fit is None:
                    continue
                rank += FAN_OUT * fan
                fan = fan or self._crossed(square[i], ways, f"{side}.Cu", fit)  # what the part would need; the place is no worse for it
                if passes and (past := next(filter(None, (self._leads_past(con, n, square[i], f"{side}.Cu") for n in lines)), "")):
                    self.why[f"{BRANCH}{past}"] += 1
                    continue
                centre = float(X[i]), float(Y[i])
                via, why = self._via(centre, square[i], side, fit, ground, [ways[n] for n in lines]) if fills[side] else (None, no_fill)
                turned = {k: shapely.affinity.translate(shapely.affinity.rotate(g, -fit[0], origin=(0, 0)), *fit[3]) for k, g in PADS.items()}
                new = [NewVia(tuple(via["at"]), via["size"], via["drill"], ground, (self.placer.cu[0], self.placer.cu[-1]))] if via and via["new"] else []
                cuts = self._cuts(f"{side}.Cu", {fit[1]: turned["a"], fit[2]: turned["b"], **({ground: turned["gnd"]} if ground else {})}, new, [])
                if cuts is None:
                    continue  # a pour would be cut in two
                rank += 0.0 if via or not any(fills.values()) else NO_VIA
                solid = bool(ground) and self.placer.ground_fill(f"{side}.Cu", ground).intersects(shapely.buffer(turned["gnd"], BESIDE))
                if ground and not via and not solid:
                    self.why[NO_GROUND] += 1
                    continue
                thin = bool(ground) and not solid and self._thin(f"{side}.Cu", ground, fit)
                if best is None or rank < best["rank"] + EQUAL * (best["thin"] - thin):  # of two equal places the one with a firm ground
                    best = {"rank": rank, "side": side, "at": centre, "mm": float(far[i]), "passes": passes, "fan": fan, "fit": fit, "via": via, "why": why, "size": size, "solid": solid, "thin": thin,
                            "cuts": sorted({(c.net, c.layer) for c in cuts if c.net != ground})}
        return best

    def _copper(self, side: str, square, bad: np.ndarray, lines, ground: str | None) -> None:
        """Mark in ``bad`` the squares with any copper in them but the lines' own tracks and pours: pads, vias, other traces, drawn copper. With
        ``ground``, for the smallest square: its vias and pads and those of the lines may be there too, for the part that is tried in it keeps off them."""
        l = f"{side}.Cu"
        ii = self.firm[l]
        nets = np.asarray(self.placer.nets[l], str)[ii]
        block = ~np.isin(nets, [*lines, ground]) if ground else ~np.isin(nets, lines) | self.placer.ispad[l][ii] | self.is_via[l][ii]
        gi, hit = self.firm_tree[l].query(shapely.buffer(square, -1e-3, join_style="mitre"), predicate="intersects")
        for g, i in zip(gi[block[hit]], ii[hit[block[hit]]]):
            if not bad[g]:
                bad[g], n = True, str(self.placer.nets[l][i])
                self.why[self.pad_names.get(id(self.placer.geoms[l][i])) or f"{'a via' if self.is_via[l][i] else 'the trace'} of {self.ctx.name(n) if n else 'no net'}"] += 1

    def _trunk(self, con, net: str, way: list) -> list:
        """The tracks of a line that all its current runs through, before it branches to a part. All of them if it is not routed yet."""
        key = con.ref, net
        if key not in self._first_legs:
            whole = self._leads_past(con, net, shapely.Polygon(), "")
            self._first_legs[key] = [t for t in way if not self._leads_past(con, net, t.line.buffer(t.width / 2 + 1e-3), t.layer, t)] if whole else way
        return self._first_legs[key]

    def _leads_past(self, con, net: str, square, layer: str, track=None) -> str:
        """With the line cut at the square, or without this track, its connector contacts still reach another part: that part, it would stay unprotected."""
        ctx = self.ctx
        nodes = [(g.buffer(t.width / 2 + 1e-3), {t.layer}, 0) for t in ctx.tracks_by_net.get(net, []) if t is not track
                 for g in shapely.get_parts(t.line.difference(square) if t.layer == layer and track is None else t.line) if not g.is_empty]
        nodes += [(Point(v.at).buffer(v.size / 2), None, 0) for v in ctx.board.vias if v.net == net]
        parts = {f.ref: f for f in ctx.board.footprints}
        nodes += [(p.poly, set(p.layers), 1 if p.footprint == con.ref else p.footprint if (f := parts.get(p.footprint)) and (k := part_kind(f)) != "C" and len(f.pads) > 1 and (k != "R" or _goes_on(ctx, f, net)) else 0)
                  for p in ctx.pads_by_net[net]]  # a test point, a small capacitor and a resistor beside the line need no protection
        tree = shapely.STRtree([g for g, *_ in nodes])
        todo = [i for i, n in enumerate(nodes) if n[2] == 1]
        seen = set(todo)
        while todo:
            i = todo.pop()
            for j in map(int, tree.query(nodes[i][0], predicate="intersects")):
                a, b = nodes[i][1], nodes[j][1]
                if j not in seen and (a is None or b is None or a & b):
                    if isinstance(nodes[j][2], str):
                        return nodes[j][2]
                    seen.add(j)
                    todo.append(j)
        return ""

    def _crossed(self, square, ways: dict, layer: str, fit) -> bool:
        """A line cannot get to its pad in the square while the other one, its tracks and its vias, lies where it does now."""
        area = square.buffer(EDGE)
        on = {n: [(t.line, t.width) for t in w if t.layer == layer and t.line.intersects(area)] for n, w in ways.items()}
        for n, k in ((fit[1], "a"), (fit[2], "b")):
            if not on[n]:
                continue
            pad = shapely.affinity.translate(shapely.affinity.rotate(PADS[k], -fit[0], origin=(0, 0)), *fit[3])
            keep = 0.95 * (self.rules.clearance + min(w for _, w in on[n]) / 2)  # a little less: the lines of a pair may lie at the limit
            taken = [l.buffer(w / 2 + keep) for m, o in on.items() if m != n for l, w in o]
            taken += [Point(v.at).buffer(v.size / 2 + keep) for v in self.ctx.board.vias if v.net in ways and v.net != n]
            own = unary_union([l.buffer(w / 2) for l, w in on[n]])
            if not any(g.intersects(pad) and g.intersects(own) for g in shapely.get_parts(area.difference(unary_union(taken)))):
                return True
        return False

    def _thin(self, layer: str, ground: str, fit) -> bool:
        """The pour of the ground pad's net can reach the pad with one thermal spoke only."""
        x0, y0, x1, y1 = PADS["gnd"].bounds
        x, y = (x0 + x1) / 2, (y0 + y1) / 2
        spokes = [LineString(p) for p in (((x1, y), (x1 + THIN, y)), ((x0, y), (x0 - THIN, y)), ((x, y1), (x, y1 + THIN)), ((x, y0), (x, y0 - THIN)))]
        fill = self.placer.ground_fill(layer, ground)
        return sum(fill.intersects(shapely.affinity.translate(shapely.affinity.rotate(l, -fit[0], origin=(0, 0)), *fit[3])) for l in spokes) == 1

    @contextmanager
    def _without_tracks(self, lines: list[str]):
        """As if the tracks of these lines were not there; their pads and vias are."""
        firm, tree = self.firm, self.firm_tree
        self.firm = {l: i[~(np.isin(np.asarray(self.placer.nets[l], str)[i], lines) & ~self.placer.ispad[l][i] & ~self.is_via[l][i])] for l, i in firm.items()}
        self.firm_tree = {l: shapely.STRtree(self.placer.geoms[l][i]) for l, i in self.firm.items()}
        try:
            yield
        finally:
            self.firm, self.firm_tree = firm, tree

    @staticmethod
    def _to_track(squares, way: list, layer: str) -> np.ndarray:
        """From each square to these tracks on this layer; far away where there are none."""
        got, area = np.full(len(squares), np.inf), box(*shapely.total_bounds(squares))
        for t in way:
            if t.layer == layer and t.line.distance(area) <= DETOUR_MM + t.width:
                got = np.minimum(got, np.maximum(shapely.distance(squares, t.line) - t.width / 2, 0.0))
        return got

    @staticmethod
    def _crosses(squares, way: list, layer: str) -> np.ndarray:
        """How much of these tracks lies in each square, in mm."""
        on = [t.line for t in way if t.layer == layer]
        return shapely.length(shapely.intersection(squares, unary_union(on))) if on else np.zeros(len(squares))

    def _small_part(self, lines, pads, ground, X, Y, some: list, h: float, ways: dict) -> list[tuple | None]:
        """For each place how a DFN1006-3 can stand in the square, clear of all copper but its own lines': (degrees, the lines on its pads 1 and 2,
        its middle). In the middle of the square if it can, else as near to it as it can. None if it cannot."""
        out: list[list] = [[] for _ in some]  # per place its best ways to stand: (off the middle, degrees, ...)
        for middle in (True, False):
            waiting = {k for k, o in enumerate(out) if not o}
            for side in {some[k][1] for k in waiting}:
                todo = [k for k in sorted(waiting) if some[k][1] == side]
                for turn in (0, 90, 180, 270):
                    rx, ry = (h - 0.55 - EDGE, h - 0.35 - EDGE) if turn % 180 == 0 else (h - 0.35 - EDGE, h - 0.55 - EDGE)
                    steps = np.array([(dx, dy) for dx in _steps(rx) for dy in _steps(ry) if dx or dy] if not middle else [(0.0, 0.0)])
                    if not len(steps):
                        continue
                    of = np.repeat(todo, len(steps))
                    at = np.array([(X[some[k][2]], Y[some[k][2]]) for k in of]) + np.tile(steps, (len(todo), 1))
                    off = np.hypot(*np.tile(steps, (len(todo), 1)).T)
                    shapes = {k: shapely.affinity.rotate(g, -turn, origin=(0, 0)) for k, g in PADS.items()}
                    free = self._clear(shapes["gnd"], at, np.arange(len(at)), side, ground, None, ground)
                    for a, b in ((lines[0], lines[1]), (lines[1], lines[0])):
                        left = self._clear(shapes["a"], at, free, side, a, pads, ground)
                        left = self._clear(shapes["b"], at, left, side, b, pads, ground)
                        for i in left:
                            k, d = int(of[i]), float(off[i])
                            if out[k] and d > out[k][0][0] + 1e-6:
                                continue
                            if out[k] and d < out[k][0][0] - 1e-6:
                                out[k].clear()
                            out[k].append((d, turn, a, b, (round(float(at[i][0]), 3), round(float(at[i][1]), 3))))
        best = []
        for (_, side, i, _), stands in zip(some, out):  # of those as near to the middle, one whose pads the lines reach as they run now
            square = box(X[i] - h, Y[i] - h, X[i] + h, Y[i] + h)
            stands = [o[1:] for o in stands]
            best.append(next((o for o in stands if not self._crossed(square, ways, f"{side}.Cu", o)), stands[0]) if stands else None)
        return best

    def _clear(self, pad, at, left, side: str, net: str | None, pads: list | None, ground: str | None) -> np.ndarray:
        """Those of the places ``left`` where this pad keeps off all other copper and, for a line, has a way to its contact that crosses no isolation."""
        if not len(left):
            return left
        x, y = at[left].T
        hit, who = self._hits(_copies(pad, x, y), f"{side}.Cu", net or "\0no net")  # which ground is not known: it keeps off all copper
        self.why.update(who.values())
        ok = ~hit
        if pads:
            pin, c = next(p for p in pads if p.net == net), pad.centroid
            ok &= isolation.way_clear(self.ctx, net, ground or net, pin.poly, x + c.x, y + c.y)
        return left[ok]

    def _via(self, centre, square, side: str, fit: tuple, ground: str, ways: list = ()) -> tuple[dict | None, str]:
        """The ground via beside the square: a new one, or one that is there already. It has to lead to ground on another layer. Between the two
        lines if there is room: the ground pad of a small part lies there."""
        ctx, r = self.ctx, self.rules
        c = shapely.affinity.rotate(PADS["gnd"], -fit[0], origin=(0, 0)).centroid
        pin = Point(fit[3][0] + c.x, fit[3][1] + c.y)
        reach = square.bounds[2] - centre[0]
        window = square.buffer(VIA_MM + r.via_size)
        poured = unary_union([g for l in self.placer.cu if l != f"{side}.Cu" and not (g := self.placer.ground_fill(l, ground).intersection(window)).is_empty])
        for size, drill in [(r.via_size, r.via_drill), *r.alternates]:
            legal = self.placer.region(centre, reach * math.sqrt(2) + VIA_MM, ground, size, drill, [], fills_give_way=True)
            legal = legal.difference(unary_union([g.buffer(size / 2 + PLACE_GAP_MM) for g, _, _ in self.new if g.intersects(window)]))
            legal = legal.intersection(poured).intersection(square.buffer(VIA_MM)).difference(square.buffer(size / 2 + r.clearance))
            if not legal.is_empty and (spot := self._inside(legal.intersection(self._between(window, ways, f"{side}.Cu")), pin) or self._inside(legal, pin)):
                return {"at": spot, "size": size, "drill": drill, "net": ground, "new": True}, ""
        old = [v for v in ctx.board.vias if v.net == ground and len(v.layers) >= 2 and Point(v.at).within(window) and square.distance(Point(v.at)) <= VIA_MM]
        if old:
            v = min(old, key=lambda v: pin.distance(Point(v.at)))
            return {"at": [round(c, 3) for c in v.at], "size": v.size, "drill": v.drill, "net": ground, "new": False}, ""
        return None, f"there is no room for a via to {ctx.name(ground)} within {VIA_MM:g} mm of it"

    @staticmethod
    def _between(window, ways: list, layer: str):
        """What lies between the two lines in this window; empty if they do not divide it."""
        on = [unary_union([t.line for t in w if t.layer == layer]).intersection(window) for w in ways]
        if len(on) != 2 or any(g.is_empty for g in on):
            return shapely.Polygon()
        both = [g for g in shapely.get_parts(window.difference(unary_union(on).buffer(1e-4))) if all(g.distance(l) < 1e-3 for l in on)]
        return both[0] if len(both) == 1 else shapely.Polygon()

    @staticmethod
    def _inside(area, pin) -> list | None:
        """The point of ``area`` nearest to the pin, on a 0.01 mm grid and still inside."""
        area = area.buffer(-0.01)
        if area.is_empty:
            return None
        q = shapely.shortest_line(area, pin).coords[0]
        around = [(round(q[0] + dx / 100, 2), round(q[1] + dy / 100, 2)) for dx in range(-2, 3) for dy in range(-2, 3)]
        inside = [p for p in around if area.covers(Point(p))]
        return list(min(inside, key=lambda p: pin.distance(Point(p)))) if inside else None


def _beyond(ctx, con, net: str) -> list:
    """The pads this line leads to: those of the parts behind the small series parts, if there are any."""
    pads = [p for p in ctx.pads_by_net[net] if p.footprint != con.ref]
    series = {ref for ref, fp in _on_line(ctx, net, con).items() if _in_line(ctx, fp, net)}
    far = [p for n in line_nets(ctx, net, con)[1:] for p in ctx.pads_by_net[n] if p.footprint not in series | {con.ref}]
    return [p for p in pads if p.footprint not in series] + far or pads


def _way(ctx, con, net: str) -> list:
    """The tracks of a line between the connector and the other parts on it. Not those that only join two contacts of the connector, nor loose ends."""
    tracks, pads = ctx.tracks_by_net.get(net, []), ctx.pads_by_net[net]
    vias = [v for v in ctx.board.vias if v.net == net]
    nodes = [(t.line.buffer(t.width / 2 + 1e-3), {t.layer}) for t in tracks] + [(Point(v.at).buffer(v.size / 2), None) for v in vias] + [(p.poly, set(p.layers)) for p in pads if p.footprint != con.ref]
    if not nodes:
        return []
    geoms = [g for g, _ in nodes]
    joined: dict[int, set[int]] = {i: set() for i in range(len(nodes))}
    for i, j in zip(*shapely.STRtree(geoms).query(geoms, predicate="intersects")):
        a, b = nodes[i][1], nodes[j][1]
        if i != j and (a is None or b is None or a & b):
            joined[int(i)].add(int(j))
    others = set(range(len(tracks) + len(vias), len(nodes)))
    at_con = {i for i, (g, on) in enumerate(nodes) for p in pads if p.footprint == con.ref and (on is None or on & set(p.layers)) and p.poly.intersects(g)}
    keep = set(joined)
    while loose := {i for i in keep if i not in others | at_con and len(joined[i] & keep) < 2}:
        keep -= loose
    out, seen = [], set()
    for i in sorted(keep):
        if i in seen:
            continue
        some, todo = {i}, [i]
        while todo:
            new = joined[todo.pop()] & keep - some
            some |= new
            todo += new
        seen |= some
        if some & others and some & at_con:
            out += [tracks[k] for k in sorted(some) if k < len(tracks)]
    return out or tracks  # not routed yet, or through a pour


def _spots(ctx) -> EsdSpots:
    if (s := ctx.__dict__.get("_esd_spots")) is None:
        s = ctx._esd_spots = EsdSpots(ctx, ctx.__dict__.get("_placer") or Placer(ctx, design_rules(ctx.board)), {}, ("a", "b"))
    return s


def _missing(findings: list) -> dict[str, list]:
    """{connector: its findings of a fast line without a protection part}, the most important first."""
    out: dict[str, list] = {}
    for f in findings:
        if f.check == "connector" and f.metric_name == "filter parts on net" and f.extra.get("role") == "fast_digital":
            out.setdefault(f.refs[0], []).append(f)
    return out


def settle(ctx, findings: list, places_: dict, plans: dict) -> dict[str, dict]:
    """What is shown in the end: only entries that mark a place, or say what the user has to settle first. A place that a more important fix
    takes (``status`` "taken") is looked for again around that fix. Where there is none, there is no entry, and the finding's fix says so."""
    out = dict(places_)
    lost = {}
    if any(p["status"] == "taken" for p in out.values()):
        spots = _spots(ctx)
        had, spots.new = spots.new, [*spots.new, *((Point(v.at).buffer(v.size / 2), v.net, set(ctx.board.copper_layers)) for p in plans.values() for v in p.vias),
                                     *((LineString([t.start, t.end]).buffer(t.width / 2), t.net, {t.layer}) for p in plans.values() for t in p.tracks)]
        try:
            for k, p in places_.items():
                if p["status"] == "taken":
                    new = places(ctx, [f for f in findings if f.refs and f.refs[0] == p["connector"]]).get(k)
                    if new and new["status"] == "found" and any(_meets(plan, new) for plan in plans.values()):
                        new = {**new, "status": "no_room", "text": f"No good place for a protection part was found at {p['connector']} beside the vias and traces of the other fixes offered here."}
                    if new:
                        out[k] = new
        finally:
            spots.new = had
    for k, p in list(out.items()):
        if p["status"] in ("no_room", "taken"):
            lost[k] = out.pop(k)["text"]
    for f in findings:
        if f.id in lost:
            f.fix += f" No place for it is marked: {lost[f.id][0].lower()}{lost[f.id][1:]}"
    return {k: p for k, p in out.items() if p["status"] != "see" or p["finding"] in out}


def places(ctx, findings: list) -> dict[str, dict]:
    """{finding: its ``esd_place``}. One place per connector, on the first of its findings; the others point to that one."""
    out, parts = {}, {f.ref: f for f in ctx.board.footprints}
    for ref, mine in _missing(findings).items():
        con = parts[ref]
        usb = is_usb(con)
        nets = {f.nets[0]: f for f in mine if usb or _USB_NAME.search(ctx.name(f.nets[0]))}
        if not nets:
            continue
        signs = {p.net: s for p in con.pads if p.net in nets and (s := usb_sign(ctx, con, p))}
        lines = sorted(signs, key=lambda n: (min(p.number for p in con.pads if p.net == n)[:1], signs[n], n))
        about = [f for n, f in nets.items() if n in signs] or list(nets.values())
        place = _place(ctx, con, lines, [n for n in nets if n not in signs], about)
        lead = about[0]
        out[lead.id] = place
        out.update({f.id: {"status": "see", "finding": lead.id, "connector": ref} for f in nets.values() if f is not lead})
    return out


def _place(ctx, con, lines: list[str], others: list[str], about: list) -> dict:
    out = {"status": "", "connector": con.ref, "lines": lines, "kind": KIND, "text": "", "notes": [], "square": None, "ground_via": None, "ground_via_reason": ""}

    def no(status, text):
        return {**out, "status": status, "text": text}

    names = " and ".join(ctx.name(n) for n in lines[:2])
    if unsure := sorted({r for f in about for r in f.extra.get("unknown_parts", [])}):
        return no("unsure", f"It is not known whether {' and '.join(unsure)} already protects these lines, so no place is marked. Check that part first.")
    if wait := next((f for f in about if f.extra.get("fix_waits_for")), None):
        return no("wait", wait.fix)
    if len(set(lines)) < 2:
        return no("unsure", f"It could not be determined which contacts of {con.ref} are D+ and D-, so no place is marked.")
    if not any(p.footprint != con.ref for n in lines for p in ctx.pads_by_net[n]):
        return no("not_connected", f"The data contacts of {con.ref} go to no other part on this board. There is nothing here for a protection part to protect.")
    pads = [p for p in con.pads if p.net in lines]
    ground, no_ground = _ground(ctx, con)
    sides = {isolation.side_of(ctx, n) for n in [*lines, *([ground] if ground else [])]}
    if ctx.isolation.status != "none" and (not ground or None in sides or len(sides) > 1):
        return no("unsure", f"This board may have an isolation gap, and it could not be determined on which side of it the data lines and the ground of {con.ref} are. No place is marked.")
    spots = _spots(ctx)
    spots.why.clear()
    best, least, sizes = None, math.inf, SIZES[4 if len(lines) > 2 else 2]
    for size, _ in sizes:
        got = spots.seek(con, lines, pads, ground, size)
        if got is None or best and (got["rank"] > least + LARGER_MM or got["passes"] < best["passes"]):
            break  # what does not fit a small square fits no larger one
        best, least = got, min(got["rank"], least)
    if best is None:
        if spots.why[NO_GROUND]:
            return no("no_room", f"No good place for a protection part at {con.ref}: where one would fit, its ground pad has no short way to a filled {ctx.name(ground)} area, neither beside it "
                      "nor through a via. Without a short ground such a part does little."
                      + (f" But {ctx.name(ground)} zones of this board are not filled: fill them in KiCad (B), save, and check again." if any(z.net == ground and not z.keepout and not z.fills for z in ctx.board.zones) else "")) | {"notes": [DEFAULTS]}
        top = [w for w, n in spots.why.most_common(3) if n]
        return no("no_room", f"There is no good place for a {sizes[0][0]:g} mm square within {FAR_MM:g} mm of the data pads of {con.ref}, on its side of the board or where its lines run on the other."
                  + (f" Mostly in the way: {', '.join(top)}." if top else "")
                  + (" What hangs on such a branch would stay unprotected." if any(w.startswith(BRANCH) for w in top) else "")) | {"notes": [DEFAULTS]}
    h, (x, y), layer = best["size"] / 2, best["at"], f"{best['side']}.Cu"
    package = next(p for s, p in sizes if s == best["size"])
    flip, via, back = best["side"] != con.side, best["via"], int(best["side"] == "B")  # on the back a part is mirrored: its pads 1 and 2 change places
    text = f"Room for a {KIND.replace('protection', 'protection part', 1)} at {con.ref}: a {best['size']:g} mm square on {layer}, {best['mm']:.1f} mm from its data pads."
    text += " A ground via fits beside it." if via and via["new"] else " A ground via is already beside it." if via else " No ground via is marked."
    notes = [f"One part for {'all four contacts' if len(lines) > 2 else 'both lines'}: {', '.join(ctx.name(n) for n in lines)}."]
    ways, square = {n: _way(ctx, con, n) for n in lines}, [box(x - h, y - h, x + h, y + h)]
    off = [ctx.name(n) for n in lines if spots._crosses(square, ways[n], layer)[0] < CROSS * best["size"]]
    if flip:
        there = [ctx.name(n) for n in lines if ctx.name(n) not in off]
        notes.append(f"It is on the other side of the board from {con.ref}; " + (f"the lines already run on {layer} there." if not off else f"of the lines only {' and '.join(there)} runs on {layer} there, so the other needs a via to it."))
    if off:
        notes.append(f"{' and '.join(off)} {'does' if len(off) == 1 else 'do'} not cross this place on {layer}: {'its track' if len(off) == 1 else 'their tracks'} must be rerouted through it.")
    elif any(spots._crosses([box(x - h / 2, y - h / 2, x + h / 2, y + h / 2)], ways[n], layer)[0] < CROSS * h for n in lines):
        notes.append("The lines cross it beside its middle: shift them, or the part, a little.")
    notes.append("Lead the lines over the part's pads, not to it on a branch." + (" Their tracks inside the square have to move for that. Checked is only that the part fits once they are gone, not that there is room to lay them again." if best["fan"] else ""))
    if inside := sorted({ctx.name(v.net) for v in ctx.board.vias if v.net in {*lines, ground} and layer in via_layers(ctx.board, v) and Point(v.at).distance(square[0]) < v.size / 2}):
        notes.append(f"A via of {' and of '.join(inside)} lies in the square or on its edge. A part of the size named here keeps off it; a larger one may not.")
    if series := sorted({r for f in about for r in f.extra.get("series_parts", [])}):
        notes.append(f"{' and '.join(series)} {'belongs' if len(series) == 1 else 'belong'} behind it, on the side of the chip.")
    if best["cuts"]:
        here = sorted({ctx.name(n) for n, l in best["cuts"] if l == layer})
        if here:
            notes.append(f"The filled area of {' and '.join(here)} gives way to it when you refill the zones.")
        if rest := sorted({(ctx.name(n), l) for n, l in best["cuts"] if l != layer}):
            notes.append(f"The ground via makes a small hole in the filled area of {' and '.join(f'{n} on {l}' for n, l in rest)} when you refill the zones.")
    if best["solid"]:
        notes.append(f"Its ground pad lies in or right beside the filled area of {ctx.name(ground)}: join it there without thermal relief.")
    if best["thin"]:
        notes.append(f"The filled area of {ctx.name(ground)} reaches its ground pad from one side only: with thermal relief KiCad may join it there by a single narrow spoke. Join it without thermal relief.")
    if not via:
        notes.append(f"No ground via: {no_ground or best['why']}.")
    notes.append(f"Size of the square: for a part up to about {package}.")
    if mask := _mask(ctx.board):
        notes.append(mask + (" A part with wider gaps may need more room than this square." if best["size"] == sizes[0][0] else " Take a part with wider gaps."))
    if others:
        notes.append(f"{len(others)} faster lines of {con.ref} ({', '.join(ctx.name(n) for n in others[:4])}{', ...' if len(others) > 4 else ''}) are not covered: they need a protection part made for their speed.")
    notes += ["No ferrite and no capacitor on these lines.", DEFAULTS]
    return {**out, "status": "found", "text": text, "notes": notes, "ground_via_reason": "" if via else no_ground or best["why"], "ground_via": via,
            "square": {"at": [x, y], "size_mm": best["size"], "side": best["side"], "layer": layer, "corners": [[round(a, 3), round(b, 3)] for a, b in ((x - h, y - h), (x + h, y - h), (x + h, y + h), (x - h, y + h))]},
            "distance_mm": round(best["mm"], 2), "other_side": flip, "reroute": not best["passes"], "package": package, "solid_ground_pad": best["solid"], "thin_ground": best["thin"],
            "fit": {"footprint": "DFN1006-3", "at": list(best["fit"][3]), "angle": best["fit"][0], "nets": {"1": best["fit"][1 + back], "2": best["fit"][2 - back], "3": ground or ""}, "mask_ok": not mask, "tracks_move": best["fan"]},
            "defaults": {"farthest_mm": FAR_MM, "via_mm": VIA_MM, "from": "own project default"}}


def shapes(place: dict | None) -> list[Shape]:
    """The square and its via, for the board view."""
    if not place or place["status"] != "found":
        return []
    s, via = place["square"], place["ground_via"]
    out = [Shape("polygon", s["layer"], [s["corners"]], "fix"), Shape("label", s["layer"], s["at"], "fix", text="ESD part")]
    return out + ([Shape("circle", s["layer"], via["at"], "fix", via["size"] / 2)] if via else [])
