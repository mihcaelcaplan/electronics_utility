"""A new capacitor that shortens a hot loop. The part is the one the user picks, never one of the tool's choosing.

loops.py says whether a loop needs one and what it has to do (``loops.capacitor_need``), and measures the loop before and after.
Here is only what sets it apart from a stitching capacitor: where to look (``LoopSpots``) and what counts (``LoopCap``). Clearances,
KiCad's check, the findings before and after, the symbol, waiting and undo are those of stitch_caps.py."""

from __future__ import annotations

import math
from collections import Counter
from copy import copy
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import shapely
import shapely.affinity
from shapely.geometry import LineString, Point

from . import isolation, loops, stitch_caps
from .checks import check_return_gap
from .fixes import NewTrack, Placer, design_rules
from .project import save_loops
from .stitch_caps import Crossing, Fix, Plan, Refused, Spots, Stitching, _copies, _step

RINGS = 2.0, 4.0, 7.0, 12.0  # mm round the two pads; the next one is only looked at if it could be better
OTHER_POUR = 3.0  # own choice: standing in a pour that carries another net's current counts like so many mm of length
JOIN_MM = 3.0  # own choice: a pour counts as joined to a pad if it touches it, or has a via of its net this near to it
TRACE_MM = 1.0  # own choice: the widest trace that is drawn from the capacitor straight to a pad
NEAR_MM = 5.0  # own choice: farther along its trace the way back to the pin is no longer short
TOO_LITTLE = loops.MOVE_GAIN  # less than this is no offer


@dataclass
class Want(Crossing):
    """The place asked for: between the ends of the loop's path."""

    loop_id: str = ""
    ends: tuple = ()  # the pad on the supply, the pad on the return
    path_mm: float = 0.0  # the loop without a capacitor, with the board's thickness for each change of side
    most: float = math.inf  # the longest loop that is worth it
    pin_mm: float = math.inf  # the farthest the supply pad may be from its pin
    volts: float | None = None
    own: tuple = ()  # the nets of the loop


def sides(pads) -> int:
    """How often a closed path through these pads changes the side of the board. A pad that goes through is on both."""
    on = [p.layers[0] for p in pads if len(p.layers) == 1]
    return sum(a != b for a, b in zip(on, [*on[1:], *on[:1]]))


def measured(ctx, loop) -> dict:
    """A loop's numbers as loops.py measures them. ``via_mm``: the way through the board, which is not in ``length``."""
    m = loop.m or loops.measure(ctx, loop)
    if not loop.ring:
        return {"length": None, "area": None, "via_mm": 0.0, "whole": None, "ref": None}
    via = round(sides(loop.ring) * ctx.board.thickness, 2)
    return {"length": m["length"], "area": m["area"], "via_mm": via, "whole": round(m["length"] + via, 2), "ref": loop.cap.ref if loop.cap else None}


def _wide(poly) -> float:
    x0, y0, x1, y1 = poly.bounds
    return min(x1 - x0, y1 - y0)


def _ways(a: tuple, b: tuple) -> list[list[tuple]]:
    """Straight from a to b, and the two ways with one bend that KiCad's router would draw: straight and then slanted, or the other way round."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    d = min(abs(dx), abs(dy))
    if d < 0.01 or abs(abs(dx) - abs(dy)) < 0.01:
        return [[a, b]]
    slant = math.copysign(d, dx), math.copysign(d, dy)
    return [[a, b]] + [[a, tuple(round(v, 6) for v in m), b] for m in ((a[0] + slant[0], a[1] + slant[1]), (b[0] - slant[0], b[1] - slant[1]))]


@dataclass
class _Near:
    line: LineString
    width: float


class LoopSpots(Spots):
    """Places that make one loop short."""

    vias_each = 2  # own choice: this current is large and fast
    via_reach = 3.0  # own choice: a loop that is tens of mm long gains even with a longer way to the pour

    def find(self, c: Want, others, banned, many=None) -> Fix | None:
        pitch = max(math.dist(p[self.pad_of[0]].centroid.coords[0], p[self.pad_of[1]].centroid.coords[0]) for p, _ in self.shapes.values())
        self._pours, self._trunks = {}, {}
        narrow = Counter()
        self._ends = dict(zip(c.nets, c.ends))
        c.planes = {n: {l for l in self.placer.cu if not self._fill(l, n).is_empty} for n in c.nets}
        why = Counter()
        least = (math.dist(c.ends[0].center, c.ends[1].center) + pitch) / 2  # in a smaller ring no place can be known to be the best
        for self.reach in [r for r in RINGS if r >= least] or RINGS[-1:]:
            fix = super().find(c, [], banned, many)
            why += self.why
            narrow += self.narrow
            if many:
                return many[0]
            if fix and self._length(c, fix) <= 2 * self.reach - pitch:  # farther out it can only be longer
                break
        self.why, self.narrow, self._most = why, narrow, c.most
        return fix

    def _length(self, c: Want, f: Fix) -> float:
        """From the ends of the path to the capacitor and through it."""
        a, b = self._pads(f.side, int(f.angle))
        return self._way(c, f.side, np.array([f.at[0] + a.x]), np.array([f.at[1] + a.y]), np.array([f.at[0] + b.x]), np.array([f.at[1] + b.y]))[0]

    def _pads(self, side: str, angle: int):
        return [self.shapes[side, angle][0][k].centroid for k in self.pad_of]

    def _way(self, c: Want, side: str, ax, ay, bx, by):
        (px, py), (qx, qy) = (p.center for p in c.ends)
        hops = sum(f"{side}.Cu" not in p.layers for p in c.ends)
        return np.hypot(ax - px, ay - py) + np.hypot(ax - bx, ay - by) + np.hypot(bx - qx, by - qy) + hops * self.ctx.board.thickness

    def _price(self, c: Want, side: str, cuts: list) -> float:
        return OTHER_POUR if any(k.layer == f"{side}.Cu" and k.net not in c.nets and k.net not in self.ctx.ground_nets and self.ctx.role(k.net) != "ground" for k in cuts) else 0.0

    def _off(self, c: Want):
        return isolation.forbidden(self.ctx, *c.nets, c.own)

    def _rank(self, c: Want, side, angle, X, Y):
        a, b = self._pads(side, angle)
        d = self._way(c, side, X + a.x, Y + a.y, X + b.x, Y + b.y)
        pin = shapely.distance(_copies(self.shapes[side, angle][0][self.pad_of[0]], X, Y), c.ends[0].poly)
        ok = (d + c.path_mm <= c.most) & (pin <= c.pin_mm)
        for end, p in zip(c.ends, (a, b)):
            clear = isolation.way_clear(self.ctx, *c.nets, end.poly, X[ok] + p.x, Y[ok] + p.y)
            self.why["a possible isolation gap"] += int((~clear).sum())
            ok[ok] = clear
        return np.where(ok, d, np.inf)

    def _fill(self, layer, net):
        """Only the pieces of a pour that are joined to the pad right there. Elsewhere the current would take a detour that no number shows."""
        if (layer, net) not in self._pours:
            whole, pad = self.placer.ground_fill(layer, net), self._ends[net]
            near = [Point(v.at) for v in self.ctx.board.vias if v.net == net and layer in (v.layers if len(v.layers) > 2 else self.placer.cu) and Point(v.at).distance(pad.poly) <= JOIN_MM]
            out = [g for g in getattr(whole, "geoms", [whole]) if not g.is_empty and (layer in pad.layers and g.intersects(pad.poly) or any(g.intersects(v) for v in near))]
            self._pours[layer, net] = g = shapely.MultiPolygon(out)
            shapely.prepare(g)
        return self._pours[layer, net]

    def _joined(self, c, net, job):
        """It lies in the pour that the pin lies in, or a trace with at most one bend leads to the pin or to its trace."""
        end, pad = self._ends[net], job.pads[net]
        if job.layer in end.layers:
            for g in self._fill(job.layer, net).geoms:
                if g.intersects(end.poly) and g.intersection(pad).area >= 0.9 * pad.area:
                    return True
        middle, trunk = pad.centroid, self._trunk(job.layer, net)
        to = [(end.center, min(_wide(end.poly), TRACE_MM))] if job.layer in end.layers else []
        if trunk:
            near = min(trunk, key=lambda t: t.line.distance(middle))
            to.append((near.line.interpolate(near.line.project(middle)).coords[0], min(near.width, TRACE_MM)))
        gap = max(self.rules.clearance, self.placer.class_clearance(net)) + 0.01
        for point, wide in sorted(to, key=lambda x: middle.distance(Point(x[0]))):
            a, b = (tuple(round(v, 6) for v in p) for p in (middle.coords[0], point))
            if math.dist(a, b) < 0.01:
                return True
            width = max(round(min(wide, _wide(pad)), 3), self.rules.track_width)
            for way in _ways(a, b):
                line = LineString(way).buffer(width / 2)
                if not self._hits(np.array([line]), job.layer, net, same_net_pads=False)[0][0] and not any(n != net and job.layer in on and line.distance(g) < gap for g, n, on in job.copper):
                    job.tracks += [NewTrack(p, q, width, job.layer, net) for p, q in zip(way, way[1:])]
                    job.copper.append((line, net, {job.layer}))
                    return True
        if c.planes[net]:
            return False  # then with vias
        self.why[f"no free way to {self.ctx.name(net)}"] += 1
        return False

    def _trunk(self, layer: str, net: str) -> list:
        """The traces of the net that run on from its pad on this layer, as far as they stay near it."""
        if (layer, net) not in self._trunks:
            end, left = self._ends[net], [t for t in self.ctx.tracks_by_net.get(net, ()) if t.layer == layer]
            got, front = [], [end.poly] if layer in end.layers else []
            while front:
                at = front.pop()
                on = [t for t in left if t.line.distance(at) <= t.width / 2]
                left = [t for t in left if not any(t is o for o in on)]
                got += on
                front += [t.line for t in on if t.line.distance(end.poly) < JOIN_MM]
            self._trunks[layer, net] = [_Near(cut, t.width) for t in got if not (cut := t.line.intersection(end.poly.buffer(NEAR_MM))).is_empty and cut.geom_type == "LineString"]
        return self._trunks[layer, net]

    def reason(self) -> str:
        top = [w for w, n in self.why.most_common(4) if n]
        near = " and ".join(dict.fromkeys(p.footprint for p in self._ends.values()))
        if self.narrow:
            top = [f"cutting a pour too narrow: {self.narrow.most_common(1)[0][0]}", *top[:3]]
        return (f"no free place for this part, up to {self.reach:g} mm round the pins of {near}{', that makes the loop at least a fifth shorter' if self._most < math.inf else ''}. "
                + (f"In the way, the most frequent first: {'; '.join(top)}" if top else "Everything there is too far from the pins")
                + ("" if len(self.models) != 1 else f". Only the {'front' if 'F' in self.models else 'back'} was searched: this footprint is not on the other side yet"))


class LoopCap(Stitching):
    """One capacitor for one loop. ``volts``: what the user says lies between the two nets, where their names do not give it."""

    label = "EMC loop capacitor"
    spots = LoopSpots
    warn_between = False  # the user confirmed what the loop runs between

    def __init__(self, loop_id: str, part: dict, volts: float | None = None):
        self.loop_id, self.chosen, self.volts, self.why = loop_id, part, volts, ""
        self.way: tuple = ()  # the pads of the confirmed way, without its capacitor

    def part(self, setup) -> dict:
        if not (self.chosen or {}).get("footprint"):
            raise Refused("pick a capacitor first; the tool does not choose a part for you")
        return self.chosen

    def findings(self, ctx) -> list:
        return check_return_gap(ctx)

    def wants(self, ctx, findings, only, part):
        try:
            loop, need = loops.get_loop(ctx, self.loop_id), loops.capacitor_need(ctx, self.loop_id)
        except KeyError:  # its parts were changed since it was confirmed
            self.why = "loop"
            return [], [{"finding": f"loop:{self.loop_id}", "title": "This loop", "reason": "the loop is not on the board any more as it was confirmed", "why": "loop"}]
        title = f"The loop of {loop.owner}"

        def no(code, text):
            self.why = code
            return [], [{"finding": f"loop:{self.loop_id}", "title": title, "reason": text, "why": code}]

        code = (need["reason"] or {}).get("code")
        if not loop.yours:
            return no("confirm", "confirm this loop first")
        if code and code not in ("no_room", "isolation", "mains", "high"):  # estimates with an 0805, where here is the real part, and what is asked below
            return no({"too_little": "gain"}.get(code, "loop"), need["reason"]["text"])
        way = loops.way_of(loop)
        nets = need["supply"], need["return"]
        if held := isolation.may_join(ctx, *nets, self.volts):
            return no(held["code"], held["text"])
        self.way = tuple(p.uuid for p in way)
        own = tuple(sorted({p.net for p in way if p.net}))
        for n in nets:  # both are on one side, so the copper keeps off the other side, not off every other circuit
            ctx.__dict__.setdefault("_keep_out", {})[n] = isolation.forbidden(ctx, *nets, own)
        volts = (need["volts"] or {}).get("value") or self.volts
        if not volts:
            return no("volts", f"say first how many volts there are between {ctx.name(nets[0])} and {ctx.name(nets[1])}")
        farads = loops.parse_farads(part.fields["Value"])
        if farads is not None and farads < need["min_farads"]:
            return no("part", f"{part.fields['Value']} is too small for this loop: it needs at least {loops._uf(need['min_farads'])}")
        limit = stitch_caps.rated(self.chosen, part.fields)
        if limit and volts > stitch_caps.RATED_SHARE * limit:
            return no("part", f"the chosen capacitor is rated {limit:g} V, and there are {volts:g} V between {ctx.name(nets[0])} and {ctx.name(nets[1])}")
        a, b = way[0], way[-1]
        today = measured(ctx, loop)["whole"]
        inside = [p.layers[0] for p in way if len(p.layers) == 1]
        path = loops._open_long(way) + sum(x != y for x, y in zip(inside, inside[1:])) * ctx.board.thickness
        most = math.inf if today is None or need["target"]["length"] is None else (1 - TOO_LITTLE) * today
        if today and path + math.dist(a.center, b.center) > most:  # not even a capacitor of no size, right between the two
            return no("gain", f"a capacitor shortens this loop by less than a fifth wherever it goes: {today:.1f} mm today, {path + math.dist(a.center, b.center):.1f} mm at best. The distance between the other parts sets it")
        at = tuple(round((p + q) / 2, 3) for p, q in zip(a.center, b.center))
        if math.dist(a.center, b.center) > 2 * need["target"]["pin_mm"]:  # the pin comes first
            at = tuple(round(v, 3) for v in a.center)
        return [Want(f"loop:{self.loop_id}", title, a.net, nets, at, {}, "", self.loop_id, (a, b), path, most, need["target"]["pin_mm"], volts, own)], []

    def across(self, ctx, c):
        return c.volts

    def show_first(self, ctx, f):
        return True  # the numbers belong to the place

    def finish(self, p: Plan, setup, spots_for) -> None:
        """Measure the loop with the capacitor in it, on the board as it would be, and keep the offer only if it is worth it."""
        was = measured(p.base.ctx, loops.get_loop(p.base.ctx, self.loop_id)) if p.fixes else None
        for f in list(p.fixes):
            _step("Measuring the loop")
            now, ctx, ref = self._after(p, setup, f)
            if not p.held and (spot := self._next_spot(ctx, ref, f)) and (g := self._at(spots_for, f, spot)):
                p.fixes = [g]
                stitch_caps._spare(p, setup, spots_for, {}, set(), self.told)
                g, = p.fixes
                then, _, _ = self._after(p, setup, g)
                better = then["whole"] <= now["whole"] and len(g.worse) <= len(f.worse)
                p.fixes, f, now = ([g], g, then) if better else ([f], f, now)
            f.loop = {"id": self.loop_id, "before": was, "after": now, "volts": f.serves[0].volts, "way": self.way}
            if was["whole"] and now["whole"] > was["whole"]:
                f.notes.append(f"{was['ref']} still closes the short loop of {was['whole']:.0f} mm; this one adds the charge that {was['ref']} lacks, over a loop of {now['whole']:.0f} mm")
            if was["whole"] and now["whole"] > (1 - TOO_LITTLE) * was["whole"] and f.serves[0].most < math.inf:
                self.why = "gain"
                p.fixes.remove(f)
                p.refused.append({"finding": f.serves[0].finding, "title": f.serves[0].title, "why": "gain",
                                  "reason": f"this part shortens the loop by less than a fifth: {was['whole']:.1f} mm today, {now['whole']:.1f} mm with it"})
        if not p.fixes and not self.why:
            self.why = "room"
        for r in p.refused:
            r.setdefault("why", "room" if self.why == "" else self.why)

    def _after(self, p: Plan, setup, f: Fix) -> tuple:
        """(the loop's numbers, the board it is on, the capacitor's name there)."""
        from .analysis import build_context

        fixes, ctx = getattr(p.base, "then", ((), None))
        if len(fixes) == 1 and fixes[0] is f:  # compared a moment ago, with this loop told
            return measured(ctx, loops.get_loop(ctx, self.loop_id)), ctx, ctx.board.footprints[-1].ref
        board = stitch_caps._with(p.base, p.part, [f])
        ref = board.footprints[-1].ref
        ctx = build_context(board, setup)[0]
        loops.refresh(ctx, self._with_capacitor(ctx, list(ctx.user_loops or []), ref))
        return measured(ctx, loops.get_loop(ctx, self.loop_id)), ctx, ref

    def _with_capacitor(self, ctx, items: list, ref: str) -> list:
        """``loops.with_capacitor``. A loop that no capacitor closes is saved as its first pin alone, and its way is found anew each time; with the
        new capacitor on the board that may give another one, so the way is the one the place was searched for."""
        loop, pads = loops.get_loop(ctx, self.loop_id), {p.uuid: p for f in ctx.board.footprints for p in f.pads}
        if len(loops.way_of(loop)) < 2 and all(u in pads for u in self.way):
            loop.way = [pads[u] for u in self.way]
        return loops.with_capacitor(ctx, items, self.loop_id, ref, placed=True)

    def told(self, ctx) -> str:
        """The loop has the new capacitor by then; else the change would seem to break it."""
        loops.refresh(ctx, self._with_capacitor(ctx, list(ctx.user_loops or []), ctx.board.footprints[-1].ref))
        return self.loop_id

    def _next_spot(self, ctx, ref: str, f: Fix) -> tuple | None:
        """Where the next step for this loop would have the new capacitor go: (side, angle, place). Nobody is to be told to move it at once."""
        move = (loops.next_step(ctx, self.loop_id) or {}).get("move")
        if not move or move["ref"] != ref:
            return None
        return f.side, int(f.angle + (move.get("turn") or 0)) % 360, (round(f.at[0] + move["dx"], 3), round(f.at[1] + move["dy"], 3))

    def _at(self, spots_for, f: Fix, spot: tuple) -> Fix | None:
        spots = spots_for([])
        spots.only = spot
        return spots.find(f.serves[0], [], [])

    def written(self, board: Path, batch: dict, caps: list[dict]) -> str:
        """The confirmed loop names its capacitor, so it has to learn of the new one. The old entry is kept for ``undone``."""
        from .analysis import build_context
        from .board import load_board
        from .project import load_setup

        def change(items):
            i = next(k for k, x in enumerate(items) if x["id"] == self.loop_id)
            new = next(x for x in self._with_capacitor(ctx, items, caps[0]["ref"]) if x["id"] == self.loop_id)
            batch["loop"] = {"id": self.loop_id, "was": items[i], "now": new, "ref": caps[0]["ref"]}
            return [*items[:i], new, *items[i + 1:]]
        try:
            ctx = build_context(load_board(board), load_setup(board))[0]
            save_loops(board, change)
        except Exception as e:  # the files are written; this must not look as if they were not
            batch.pop("loop", None)
            return f"the confirmed loop still names its old capacitor ({e}); correct it by hand"
        return ""


CODES = (("a via of", "via"), ("the trace of", "trace"), ("a pour on", "pour"), ("the screw", "hole"), ("a hole", "hole"), ("the board edge", "edge"),
         ("a possible isolation gap", "gap"), ("a keep-out", "edge"), ("an opening in the solder mask", "edge"), ("no free way", "cut_off"), ("no room for a via", "cut_off"))


def can_stand(ctx, loop, ref: str, at, turn: int = 0) -> dict | None:
    """What keeps ``ref``, a part of this loop with two nets in it, from standing with its origin at ``at``, on its side and turned by ``turn``
    degrees counter-clockwise from where it is: {"code", "text", "at"}; None if it may. As for a new capacitor: its pads need a free way, or
    vias, to the pins next to it in the loop. Its old traces are taken to be gone.

    Codes: "part", "via", "trace", "pour" (it would cut one in two), "hole" (a screw's head too), "gap", "cut_off" (no free way to its net),
    "edge" (or a keep-out, or a mask opening that is no pad's)."""
    loop = loops.get_loop(ctx, loop)
    fp, ring = next(f for f in ctx.board.footprints if f.ref == ref), loop.ring
    no = lambda code, text: {"code": code, "text": text, "at": [round(v, 3) for v in at]}  # noqa: E731
    k = next((i for i in range(len(ring)) if ring[i].footprint == ref == ring[(i + 1) % len(ring)].footprint), None)
    if k is None or ring[k].net == ring[(k + 1) % len(ring)].net:
        return no("cut_off", f"{ref} does not join two nets of this loop")
    mine, ends = (ring[k], ring[(k + 1) % len(ring)]), (ring[k - 1], ring[(k + 2) % len(ring)])
    if any(m.net != e.net for m, e in zip(mine, ends)):
        return no("cut_off", f"what {ref} is joined to in this loop is not clear")
    own = tuple(sorted({p.net for p in ring if p.net}))
    base = ctx.__dict__.setdefault("_can_stand", {})
    if (key := (loop.id, ref)) not in base:
        base[key] = _without(ctx, fp, tuple(e.net for e in ends), own)
    spots, (x, y) = base[key], fp.at
    shape = lambda g: shapely.affinity.translate(shapely.affinity.rotate(g, -turn, origin=(x, y)), -x, -y)  # noqa: E731  (y points down)
    pads = {str(i): shape(p.poly) for i, p in enumerate(mine)} | {f"other {i}": shape(p.poly) for i, p in enumerate(p for p in fp.pads if p not in mine)}
    spots.shapes = {(fp.side, turn): (pads, shape(shapely.box(*fp.bbox)))}
    spots.through = any(p.drill for p in fp.pads)
    spots.only = fp.side, turn, tuple(at)
    want = Want("", "", ends[0].net, tuple(e.net for e in ends), tuple(at), {}, "", loop.id, ends, 0.0, math.inf, math.inf, None, own)
    if spots.find(want, [], []):
        return None
    text = next((w for w, n in spots.why.most_common() if n), "the board edge")
    return no(next((c for start, c in CODES if text.startswith(start)), "part"), text)


def _without(ctx, fp, nets: tuple, own: tuple) -> LoopSpots:
    """``LoopSpots`` on the board without this part, the traces at its pads, and the vias that only those lead to."""
    cut = lambda t: t.net in nets and any(t.layer in p.layers and t.line.distance(p.poly) <= t.width / 2 for p in fp.pads)  # noqa: E731
    bare = copy(ctx)
    bare.board = copy(ctx.board)
    bare.board.footprints = [f for f in ctx.board.footprints if f is not fp]
    gone, left = [t for t in ctx.board.tracks if cut(t)], [t for t in ctx.board.tracks if not cut(t)]
    on = lambda v, ts: any(t.net == v.net and t.line.distance(Point(v.at)) <= v.size / 2 for t in ts)  # noqa: E731
    bare.board.tracks = left
    bare.board.vias = [v for v in ctx.board.vias if v.net not in nets or not on(v, gone) or on(v, left)]
    bare.tracks_by_net = {n: [t for t in ts if not cut(t)] for n, ts in ctx.tracks_by_net.items()}
    bare._keep_out = {**getattr(ctx, "_keep_out", {}), **{n: isolation.forbidden(ctx, *nets, own) for n in nets}}
    spots = LoopSpots(bare, Placer(bare, design_rules(bare.board)), {}, ("0", "1"))
    spots.wide_ways = False  # a part moved by hand: what it does to a pour's width is told, not refused
    return spots


def undone(board: Path, batch: dict) -> list[str]:
    """The batch was taken out: the loop is again as the user confirmed it. What he said about it since then stays. Returns what to tell him."""
    kept, notes = batch["loop"], []

    def change(items):
        i = next((k for k, x in enumerate(items) if x["id"] == kept["id"]), None)
        if i is None or items[i] != kept["now"]:
            notes.append("You changed the loop since, so it was left as it is. It may still name this capacitor")
            return items
        return [*items[:i], kept["was"], *items[i + 1:]]
    try:
        save_loops(board, change)
    except OSError as e:  # the capacitor is out already
        notes.append(f"The loop could not be put back as it was ({e}); correct it by hand")
    return notes


def renamed(board: Path, state: dict) -> None:
    """A capacitor can get a new reference when its symbol is pasted. The loop that names it follows."""
    text = board.read_text()
    for b in state["batches"]:
        cap = next((c for c in state["caps"] if c["batch"] == b["id"] and c["status"] != "removed"), None)
        if not b.get("loop") or b.get("undone") or cap is None:
            continue
        ref, now = (stitch_caps._link(text, cap["footprint"]) or {}).get("ref"), b["loop"]["now"]
        if not ref or ref == b["loop"]["ref"]:
            continue
        new = {**now, "steps": [{**s, "ref": ref} if s["ref"] == b["loop"]["ref"] else s for s in now["steps"]]}
        save_loops(board, lambda items: [new if x == now else x for x in items])
        b["loop"].update(now=new, ref=ref)


def plan(board: Path, setup, loop_id: str, part: dict, volts: float | None = None, **kw) -> Plan:
    return stitch_caps.plan(board, setup, between={f"loop:{loop_id}"}, kind=LoopCap(loop_id, part, volts), **kw)


def accept(board: Path, setup, state: dict, loop_id: str, part: dict, volts: float | None = None, **kw) -> dict:
    kind = LoopCap(loop_id, part, volts)
    if (p := kw.get("plan_")) and p.fixes:
        kind.way = p.fixes[0].loop["way"]
    return stitch_caps.accept(board, setup, state, between={f"loop:{loop_id}"}, kind=kind, **kw)
