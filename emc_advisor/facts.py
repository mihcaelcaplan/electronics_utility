"""Where an edit belongs, in facts measured on the board: what a trace joins, whether it reaches its pads, the copper
under it, its neighbours, and the switching loops it is part of. No judgement: that is for the checks."""

from __future__ import annotations

import math
import re
from collections import defaultdict, deque

import numpy as np
import shapely
from shapely.geometry import Point, box
from shapely.ops import unary_union

from .board import Board, via_layers
from .items import Edit, atoms, lines, net_of, points, prop
from .quoting import q, ref
from .roles import is_ic

TOUCH_MM, MAX_NET_ITEMS, NEAR_MM, SURE = 0.02, 400, 3.0, 0.8


def role(ctx, net: str) -> str:
    r = ctx.roles.get(net)
    if r is None:
        return "role unknown"
    name = r.role.replace("_", " ")
    return f"{name}, confirmed by the user" if r.confirmed else f"{name}, guessed" + ("" if r.confidence >= SURE else " weakly")


def _pin(p) -> str:
    return f"{ref(p.footprint)}.{p.number if p.number.isalnum() and len(p.number) < 5 else q(p.number)}"


def _loose(ends: list) -> str:
    return "ENDS ON NOTHING at " + _some([f"({e.x:.2f},{e.y:.2f}) on {ref(l)}" for e, l in ends], 4)


def _some(xs, n: int = 4) -> str:
    xs = list(xs)
    return ", ".join(xs[:n]) + (f" +{len(xs) - n} more" if len(xs) > n else "")


class Copper:
    """The traces, vias and pads of a board by net, and what is joined to what."""

    def __init__(self, board: Board) -> None:
        self.board = board
        self.tracks, self.vias, self.pads = defaultdict(list), defaultdict(list), defaultdict(list)
        for t in self.board.tracks:
            self.tracks[t.net].append(t)
        for v in self.board.vias:
            self.vias[v.net].append(v)
        for fp in self.board.footprints:
            for p in fp.pads:
                self.pads[p.net].append(p)

    def _fills(self, net: str, layer: str) -> list:
        return [f for z in self.board.zones if z.net == net and not z.keepout for f in z.fills.get(layer, ())]

    # -- what a trace joins --

    def joined(self, net: str, start: list) -> tuple[list, list, set] | None:
        """(the pads the copper of ``start`` reaches through traces, vias and pads, nearest first, [(point, layer)] where ``start`` ends on nothing, the items on the way). None for a net too big to follow."""
        items = [(t.line, {t.layer}, t.width / 2, t) for t in self.tracks[net]] + [(Point(v.at), set(via_layers(self.board, v)), v.size / 2, v) for v in self.vias[net]]
        if len(items) > MAX_NET_ITEMS:
            return None
        pads, ids = self.pads[net], {x.uuid for x in start}
        shapes, poly, half = np.array([x[0] for x in items], object), np.array([p.poly for p in pads], object), np.array([x[2] for x in items])
        ends = [[Point(x[3].pts[0]), Point(x[3].pts[-1])] if hasattr(x[3], "pts") else [x[0]] for x in items]
        first, last = np.array([e[0] for e in ends], object), np.array([e[-1] for e in ends], object)
        todo, seen, reached, loose = deque(i for i, x in enumerate(items) if x[3].uuid in ids), set(), {}, []
        while todo:
            i = todo.popleft()
            if i in seen:
                continue
            seen.add(i)
            line, on, r, x = items[i]
            mine = np.minimum(shapely.distance(first, line), shapely.distance(last, line)) <= r + TOUCH_MM  # they end on this one
            here = [pads[j] for j in np.flatnonzero(shapely.distance(poly, line) <= r) if set(pads[j].layers) & on] if pads else []
            for e in ends[i]:
                theirs = shapely.distance(shapes, e) <= half + TOUCH_MM  # this one ends on them
                mine |= theirs
                if hasattr(x, "pts") and x.uuid in ids and not any(p.poly.distance(e) <= r for p in here) and not any(f.distance(e) <= TOUCH_MM for f in self._fills(net, x.layer)):
                    near = theirs | (np.minimum(shapely.distance(first, e), shapely.distance(last, e)) <= r + TOUCH_MM)
                    if not any(j != i and items[j][1] & on for j in np.flatnonzero(near)):
                        loose.append((e, x.layer))
            todo += [int(j) for j in np.flatnonzero(mine) if items[j][1] & on]
            for p in here:  # and on through the pad, to its other side as well
                if id(p) not in reached:
                    reached[id(p)] = p
                    todo += [int(j) for j in np.flatnonzero(shapely.distance(shapes, p.poly) <= half) if items[j][1] & set(p.layers)]
        return list(reached.values()), loose, {items[i][3].uuid for i in seen}

    def groups(self, net: str) -> tuple[set, dict] | None:
        """(the sets of pads that traces and vias join, {(x, y, layer): (point, layer)} of the ends on nothing) for a whole net."""
        todo, sets, loose = {x.uuid: x for x in [*self.tracks[net], *self.vias[net]]}, set(), {}
        while todo:
            if (got := self.joined(net, [next(iter(todo.values()))])) is None:
                return None
            pads, _, seen = got
            ends = self.joined(net, [x for u, x in todo.items() if u in seen])[1]
            loose |= {(round(e.x, 2), round(e.y, 2), l): (e, l) for e, l in ends}
            sets.add(frozenset(map(_pin, pads)))
            todo = {u: x for u, x in todo.items() if u not in seen}
        return {s for s in sets if len(s) > 1}, loose


class Facts(Copper):
    """For one version of the board, compared with ``was``; what several blocks need is worked out once."""

    def __init__(self, ctx, loops: dict, stale: bool = False, was: Board | None = None) -> None:
        super().__init__(ctx.board)
        self.by = " (by the outdated fills)" if stale else ""
        self.ctx, self.loops, self.was, self._other = ctx, loops, Copper(was) if was else None, {}

    # -- what is under and beside it --

    def under(self, tracks: list) -> list[str]:
        layers, out = self.board.copper_layers, []
        for l in dict.fromkeys(t.layer for t in tracks):
            line = unary_union([t.line for t in tracks if t.layer == l])
            if not line.length:
                continue
            i = layers.index(l)
            for m in [layers[k] for k in (i - 1, i + 1) if 0 <= k < len(layers)]:
                share = defaultdict(float)
                for z in self.board.zones:
                    if not z.keepout:
                        for f in z.fills.get(m, ()):
                            if f.intersects(line):
                                share[z.net] += f.intersection(line).length / line.length
                over = [f"{q(n)} {s:.0%}" for n, s in sorted(share.items(), key=lambda x: -x[1])[:3] if s >= 0.005]
                bare = 1 - sum(share.values())
                out.append(f"{ref(l)} runs over {', '.join(over) or 'no pour'} on {ref(m)}" + (f", {bare:.0%} over no copper there" if over and bare >= 0.005 else "") + self.by)
        return out

    def beside(self, tracks: list, nets: set) -> str:
        """The nearest traces and pads of other nets that are not ground, on the same layer."""
        best: dict = {}
        for l in dict.fromkeys(t.layer for t in tracks):
            if l not in self._other:
                xs = [(t.net, t.line, t.width / 2, "trace") for n, ts in self.tracks.items() for t in ts if t.layer == l and t.net]
                xs += [(p.net, p.poly, 0.0, f"pad {_pin(p)}") for ps in self.pads.values() for p in ps if l in p.layers and p.net]
                self._other[l] = (xs, np.array([x[1] for x in xs], object), np.array([x[2] for x in xs]))
            xs, shapes, half = self._other[l]
            if not len(xs):
                continue
            for w in {t.width for t in tracks if t.layer == l}:
                line = unary_union([t.line for t in tracks if t.layer == l and t.width == w])
                d = shapely.distance(shapes, line) - half - w / 2
                for j in np.argsort(np.round(d, 6), kind="stable")[:60]:
                    n = xs[j][0]
                    if d[j] > NEAR_MM:
                        break
                    if n not in nets and (r := self.ctx.roles.get(n)) is not None and r.role != "ground" and (n not in best or d[j] < best[n][0]):
                        best[n] = (float(d[j]), xs[j][3], l, self._over(tracks, n, l, line, xs[j]) if d[j] <= 0 else "")
        near = sorted(best.items(), key=lambda x: x[1][0])
        near = near[:max(2, min(4, sum(d <= 0 for _, (d, *_) in near)))]
        return "; ".join(f"{f'{d:.2f} mm from' if d > 0 else 'OVERLAPS the copper of'} {q(n)} ({role(self.ctx, n)}), {what} on {ref(l)}{over}" for n, (d, what, l, over) in near)

    def _over(self, tracks: list, n: str, l: str, line, other: tuple) -> str:
        """Where two nets touch, and whether they did so before."""
        p = shapely.ops.nearest_points(line, other[1])[0]
        out = f", at ({p.x:.1f}, {p.y:.1f})"
        if not self.was:
            return out
        old = lambda net: [t.line.buffer(t.width / 2) for t in self.was.tracks.get(net, ()) if t.layer == l]  # noqa: E731
        ours, theirs = unary_union([x for net in {t.net for t in tracks} for x in old(net)]), unary_union(old(n)) if other[3] == "trace" else other[1]
        return out + (", as before" if ours.intersects(theirs) else ", NEW with this edit")

    def loops_of(self, refs: set, nets: set) -> list[str]:
        out = []
        for l in self.loops["loops"]:
            steps = {s["ref"] for s in l.get("steps") or []}
            if refs & (steps | {l["owner"]}) or l.get("switch_net") in nets:
                out.append(f"l:{l['id']} of {ref(l['owner'])} ({l['kind']}, {l['state'].replace('_', ' ')})")
        return out

    def broken(self, net: str) -> list[str]:
        """What traces and vias joined before the edit and do not join now."""
        if not self.was or (old := self.was.groups(net)) is None or (now := self.groups(net)) is None:
            return []
        out = []
        for s in sorted(old[0], key=sorted):
            left = [sorted(s & n) for n in now[0] if s & n]
            alone = sorted(s - {p for x in left for p in x})
            if len(left) + len(alone) > 1:
                out.append(f"NO LONGER JOINED by traces and vias: {' | '.join(_some(x) for x in [*sorted(left), *([p] for p in alone)][:4])}{f' (its zone fill may still join them){self.by}' if any(self._fills(net, l) for l in self.board.copper_layers) else ''}")
        if new := [x for k, x in now[1].items() if k not in old[1]]:
            out.append(_loose(new))
        return out

    # -- by net and by part --

    def of_net(self, net: str, tracks: list, vias: list = ()) -> str:
        """One line for a net; ``tracks``: the pieces it is about."""
        pads, out = self.pads[net], [f"{q(net)} ({role(self.ctx, net)})"]
        got = self.joined(net, [*tracks, *vias]) if tracks or vias else None
        if got:
            here, loose, _ = got
            out.append(f"joins {_some(map(_pin, here), 5)}" if here else "reaches no pad")
            if len(here) < len(pads):
                out[-1] += f", not by traces the other {len(pads) - len(here)} of its {len(pads)} pads"
            if loose:
                out.append(_loose(loose))
        else:
            out.append(f"has {len(pads)} pads: {_some(map(_pin, pads), 5)}")
        out += self.under(tracks)
        if tracks and (near := self.beside(tracks, {net})):
            out.append(near)
        if ls := self.loops_of(set(), {net}):
            out.append("in switching loop " + _some(ls, 2))
        return "; ".join(out)

    def of_part(self, fp) -> str:
        nets = [n for n in dict.fromkeys(p.net for p in fp.pads if p.net) if len(self.pads[n]) > 1]
        out = [f"{ref(fp.ref)} has {len(fp.pads)} pads on {_some([f'{q(n)} ({role(self.ctx, n)})' for n in sorted(nets, key=lambda n: len(self.pads[n]))], 3)}"]
        if len(fp.pads) <= 4:  # the chip it works for: the nearest pin on its smallest net
            for n in sorted(nets, key=lambda n: len(self.pads[n])):
                pins = [(math.dist(a.at, b.at), b) for a in fp.pads if a.net == n for b in self.pads[n] if b.footprint != fp.ref and (o := self._part(b.footprint)) and is_ic(o)]
                if pins and self.ctx.roles.get(n) and self.ctx.roles[n].role != "ground":
                    d, p = min(pins, key=lambda x: x[0])
                    out.append(f"nearest chip pin on {q(n)}: {_pin(p)}, {d:.1f} mm from pad to pad (centres)")
                    break
        bare = [p for p in fp.pads if p.net and len(self.pads[p.net]) > 1 and not self._touched(p)]
        if bare:
            out.append(f"NO copper of their net reaches {_some(map(_pin, bare), 6)}")
        if ls := self.loops_of({fp.ref}, set()):
            out.append("in switching loop " + _some(ls, 2))
        return "; ".join(out)

    def _part(self, name: str):
        if "parts" not in self.__dict__:
            self.parts = {fp.ref: fp for fp in self.board.footprints}
        return self.parts.get(name)

    def _touched(self, p) -> bool:
        on, b = set(p.layers), box(*p.poly.bounds).buffer(TOUCH_MM)
        return (any(t.layer in on and t.line.distance(p.poly) <= t.width / 2 for t in self.tracks[p.net]) or any(Point(v.at).distance(p.poly) <= v.size / 2 for v in self.vias[p.net])
                or any(f.intersects(b) and f.distance(p.poly) <= TOUCH_MM for l in on for f in self._fills(p.net, l))
                or any(o is not p and set(o.layers) & on and o.poly.distance(p.poly) <= TOUCH_MM for o in self.pads[p.net]))


def about(f: Facts, changes: list) -> list[str]:
    """The lines for one block: its parts, then its nets."""
    ids = {u for c in changes for u in c.uuids}
    parts = [fp for c in changes if c.kind == "part" for fp in [f._part(c.refs[0])] if fp]
    out = [f.of_part(fp) for fp in parts]
    for c in changes:
        if c.kind == "route":
            n = next(iter(c.nets))
            if f.pads[n] or f.tracks[n]:
                text = f.of_net(n, [t for t in f.tracks[n] if t.uuid in ids], [v for v in f.vias[n] if v.uuid in ids])
                out.append("; ".join([text, *(x for x in f.broken(n) if x not in text)]))
            else:
                out.append(f"{q(n)} has no copper and no pad any more")
    return out


# ---- looking things up ------------------------------------------------------------------------------


def _net(board: Board, asked: str) -> str:
    """The net an agent means: it knows names as ``quoting`` writes them, cut and cleaned."""
    asked = asked.strip().strip('"')
    if asked in board.nets:
        return asked
    same = [n for n in board.nets if q(n).strip('"') == asked]
    near = same or [n for n in board.nets if asked and asked.lower() in q(n).lower()]
    if len(near) != 1:
        raise ValueError(f"{q(asked)} is not one net of this board" + (f"; there are {_some(map(q, sorted(near)), 12)}" if near else ""))
    return near[0]


def _shape(c: tuple):
    """Where an item is; None for one without a place."""
    xy = lambda a: (float(a[0]), float(a[1]))  # noqa: E731
    try:
        if c[0] in ("segment", "arc", "gr_line", "gr_arc"):
            return shapely.LineString([xy(atoms(c, e)) for e in ("start", "mid", "end") if atoms(c, e)])
        if c[0] == "gr_rect":
            return box(*xy(atoms(c, "start")), *xy(atoms(c, "end")))
        if c[0] == "gr_circle":
            m, e = xy(atoms(c, "center")), xy(atoms(c, "end"))
            return Point(m).buffer(math.dist(m, e))
        if atoms(c, "at"):
            return Point(xy(atoms(c, "at")))
        pts = [tuple(map(float, p[1:-1].split(","))) for p in points(c) if re.fullmatch(r"\([-\d.]+,[-\d.]+\)", p)]
        return shapely.Polygon(pts).buffer(0) if len(pts) > 2 else shapely.LineString(pts) if len(pts) == 2 else None
    except (ValueError, IndexError):
        return None


def look(items, f: Facts, what: str) -> list[str]:
    """The items of a net or part, or those near a point or in a rectangle, as the file has them; ValueError says what is wrong with the question.
    net:NAME, part:REF, at:X,Y,RADIUS[,LAYER] or area:LAYER,X0,Y0,X1,Y1 (LAYER may be *)."""
    kind, _, arg = what.partition(":")
    canons = [x.canon(items.nets) for x in items.items]
    board = f.board
    if kind == "net":
        n = _net(board, arg)
        mine = [c for c in canons if c[0] not in ("footprint", "net") and net_of(c) == n]
        head = [f"NET {f.of_net(n, f.tracks[n], f.vias[n])}", f"Pads: {_some([f'{_pin(p)} ({p.at[0]:.2f},{p.at[1]:.2f}) {ref(p.layers[0]) if len(p.layers) == 1 else 'through'}' for p in f.pads[n]], 60) or 'none'}"]
        fills = [f"{ref(l)} {sum(p.area for p in f._fills(n, l)):.0f} mm²" for l in board.copper_layers if f._fills(n, l)]
        head += [f"Filled zones of it: {', '.join(fills)}{f.by}"] * bool(fills)
    elif kind == "part":
        r = arg.strip().strip('"')
        fp = f._part(r) or next((x for x in board.footprints if ref(x.ref).strip('"') == r), None)
        if fp is None:
            raise ValueError(f"{q(r)} is not a part of this board")
        mine = [c for c in canons if c[0] == "footprint" and prop(c, "Reference") == fp.ref]
        head = [f"PART {f.of_part(fp)}"] + [f"{_pin(p)}{f' {q(p.pinfunction)}' if p.pinfunction else ''}: {q(p.net) if p.net else 'no net'} at ({p.at[0]:.3f},{p.at[1]:.3f}) {'through' if len(p.layers) > 1 else ref(p.layers[0])}" for p in fp.pads]
        return [*head, *(f"= {name_line}" for name_line, _ in _plain(mine))]
    elif kind == "zone":
        return zones(board, arg, f.by)
    elif kind in ("at", "area"):
        xs = [x.strip() for x in arg.split(",")]
        try:
            if kind == "at":
                x, y, r = map(float, xs[:3])
                layer, zone = (xs[3] if len(xs) > 3 else "*"), Point(x, y).buffer(min(r, 50))
                if not 0 < r <= 50:
                    raise ValueError
            else:
                layer, zone = xs[0] or "*", box(*sorted_box(*map(float, xs[1:5])))
        except (ValueError, TypeError, IndexError):
            raise ValueError("write at:X,Y,RADIUS (mm, at most 50) or area:LAYER,X0,Y0,X1,Y1; * means every layer") from None
        if layer != "*" and layer not in board.copper_layers:
            raise ValueError(f"{q(layer)} is not a copper layer of this board; there are {', '.join(map(ref, board.copper_layers))}")
        parts = [fp for fp in board.footprints if any(p.poly.intersects(zone) and (layer == "*" or layer in p.layers) for p in fp.pads)]
        ids = {fp.ref for fp in parts}
        on = lambda c: layer == "*" or layer in (atoms(c, "layer") or atoms(c, "layers")) or c[0] == "via" and layer not in atoms(c, "layers")  # noqa: E731
        mine = [c for c in canons if c[0] not in ("footprint", "zone") and c[0] != "net" and on(c) and (s := _shape(c)) is not None and s.intersects(zone)]
        head = ["Parts with pads there: " + (_some([f"{ref(p.ref)} {q(p.value)} ({p.at[0]:.1f},{p.at[1]:.1f})" for p in parts], 60) if ids else "none")]
        fills = {}
        for z in board.zones:
            for l, ps in z.fills.items():
                if not z.keepout and (layer == "*" or l == layer) and (a := sum(p.intersection(zone).area for p in ps if p.intersects(zone))) > 0:
                    fills[l, z.net] = fills.get((l, z.net), 0) + a / zone.area
        head.append("Filled zones there: " + (", ".join(f"{ref(l)} {q(n)} {a:.0%}" for (l, n), a in sorted(fills.items(), key=lambda x: (board.copper_layers.index(x[0][0]), -x[1]))) or "none") + f.by)
    else:
        raise ValueError("ask for f:, l:, b:, net:NAME, zone:NET,LAYER, part:REF, at:X,Y,RADIUS or area:LAYER,X0,Y0,X1,Y1")
    rows = _plain(mine)
    return [*head, f"{len(mine)} items:" if mine else "No items.", *(f"= {t}" for t, _ in rows)]


def zones_of(board: Board, asked: str) -> tuple[str, str, list]:
    """(net, layer or "", its zones) for ``NET`` or ``NET,LAYER``; those with the smallest outline first."""
    name, _, layer = asked.strip().rpartition(",") if asked.strip().rpartition(",")[2].strip() in board.copper_layers else (asked, "", "")
    net, layer = _net(board, name), layer.strip()
    found = [z for z in board.zones if z.net == net and not z.keepout and not z.graphic and (not layer or layer in z.layers)]
    if not found:
        raise ValueError(f"{q(net)} has no zone" + (f" on {ref(layer)}" if layer else ""))
    return net, layer, sorted(found, key=lambda z: z.outline.area if z.outline is not None else 0)


def zones(board: Board, asked: str, by: str) -> list[str]:
    """Each zone of a net: how much of it is filled, and whose outlines keep it out."""
    net, only, found = zones_of(board, asked)
    on = board.outline if board.outline is not None else board.area  # the hole in a ring is no room for copper
    out = [f"ZONES of {q(net)}{f' on {ref(only)}' if only else ''}: {len(found)}{by}"]
    for z in found:
        if z.outline is None:
            continue
        b = z.outline.bounds
        out.append(f"= zone priority {z.priority}, outline {z.outline.area:.0f} mm² between ({b[0]:.1f},{b[1]:.1f}) and ({b[2]:.1f},{b[3]:.1f})")
        for l in z.layers if not only else [only]:
            fill = unary_union([p for p in z.fills.get(l, ()) if p is not None])
            pieces = len(shapely.get_parts(fill)) if not fill.is_empty else 0
            out.append(f"  {ref(l)}: " + (f"filled {fill.area:.0f} mm² in {pieces} piece{'s' if pieces > 1 else ''}" if pieces else "EMPTY, nothing is filled"))
            for o in sorted((o for o in board.zones if o is not z and l in o.layers and o.outline is not None and (o.keepout and "copperpour" in o.bans or not o.keepout and o.net != net and o.priority > z.priority)), key=lambda o: -o.priority):
                room = z.outline.buffer(0).intersection(o.outline.buffer(0))
                room = room.intersection(on) if on is not None else room
                if room.area < 0.5:
                    continue
                taken = unary_union([p for x in board.zones for p in x.fills.get(l, ()) if p is not None])
                idle = room.difference(taken.buffer(0.5)).buffer(-0.2)
                what = "a rule area without pours" if o.keepout else f"{q(o.net)} priority {o.priority}"
                out.append(f"    kept out by {what}: {room.area:.0f} mm²" + (f", of which {idle.area:.0f} mm² nobody fills, near ({idle.representative_point().x:.1f},{idle.representative_point().y:.1f}): that room stays empty" if idle.area >= 1 and not o.keepout else ""))
    return out


def sorted_box(x0: float, y0: float, x1: float, y1: float) -> tuple:
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def _plain(canons: list[tuple]) -> list[tuple[str, int]]:
    return [(t[2:], n) for t, n in lines([Edit("+", c[0], None, c) for c in canons])]
