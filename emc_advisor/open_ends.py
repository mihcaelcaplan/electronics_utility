"""Did a change tear a connection? Looked up on the copper itself, for every net whose copper changed.

KiCad does not say so for sure. It lists one open connection per gap between the joined parts of a net, and picks which items it names. On
a net that has gaps already, one part torn off and two others joined leave the number as it was, and the names can stay the same as well; a
project can tell KiCad to ignore open connections, or the user to exclude one. So what was joined is compared here, whatever KiCad lists.

Two tracks, vias or pads count as joined where they touch. On a net with gaps (``strict``) they must also stay joined where the end or middle of
one lies on the other, as KiCad has it. A pour is joined to one of them wherever their copper overlaps, whether it reaches the middle or not:
KiCad 9.0.1 takes 0.1 um for that. Here it has to be ``GRAZE_MM``, because a pour that a cut leaves touching by a rounding is no connection."""

from __future__ import annotations

from collections import Counter

import shapely
from shapely.geometry import Point, Polygon

from .board import Board, via_layers

TOUCH_MM = 1e-3  # coordinates in a file are rounded
GRAZE_MM = 0.01  # own choice


def _copper(board: Board, net: str) -> list[tuple]:
    """(key, layers, shape, its ends or middle) of everything on ``net``. The key of a piece of a pour is None: it changes with every cut."""
    out, seen = [], Counter()

    def add(kind: str, uid: str, layers, shape, ends) -> None:
        seen[kind, uid] += 1  # ids can be missing or repeated; new items come last in the file
        out.append(((kind, uid, seen[kind, uid]), frozenset(layers), shape, ends))

    for t in board.tracks:
        if t.net == net:
            add("track", t.uuid, [t.layer], t.line.buffer(t.width / 2), [Point(t.pts[0]), Point(t.pts[-1])])
    for v in board.vias:
        if v.net == net:
            add("via", v.uuid, via_layers(board, v), Point(v.at).buffer(v.size / 2), [Point(v.at)])
    for p in board.pads:
        if p.net == net and not p.poly.is_empty:
            add("pad", p.uuid, p.layers, p.poly, [Point(p.at), Point(p.center)])
    for z in board.zones:
        for layer, pieces in z.fills.items() if z.net == net and not z.keepout else ():
            out += [(None, frozenset([layer]), g, []) for g in pieces if g is not None and not g.is_empty]
    return out


def _joined(copper: list[tuple], by_ends: bool) -> dict[tuple, int]:
    """key -> the joined part it belongs to."""
    part = list(range(len(copper)))

    def find(i: int) -> int:
        while part[i] != i:
            part[i] = i = part[part[i]]
        return i

    if copper:
        pour = [c[0] is None for c in copper]
        tree = shapely.STRtree([c[2] for c in copper])
        core = [i for i, p in enumerate(pour) if not p]
        for k, j in zip(*tree.query([copper[i][2].buffer(-GRAZE_MM) for i in core], predicate="intersects")):
            if pour[j] and copper[core[k]][1] & copper[j][1]:
                part[find(core[k])] = find(j)
        if by_ends:
            probes = [(i, e) for i, c in enumerate(copper) for e in c[3]]
            pairs = ((probes[k][0], j) for k, j in zip(*tree.query([e for _, e in probes], predicate="dwithin", distance=TOUCH_MM))) if probes else ()
        else:
            pairs = zip(*tree.query([c[2] for c in copper], predicate="dwithin", distance=TOUCH_MM))
        for i, j in pairs:
            if pour[i] == pour[j] and copper[i][1] & copper[j][1]:
                part[find(i)] = find(j)
    return {c[0]: find(i) for i, c in enumerate(copper) if c[0]}


def _apart(old: dict, new: dict) -> list[tuple]:
    """One key from each of the pieces that a joined part fell into. What is gone altogether joined nothing by itself: if it did, its neighbours are apart."""
    pieces: dict[int, dict[int, tuple]] = {}
    for key, k in old.items():
        if key in new:
            pieces.setdefault(k, {}).setdefault(new[key], key)
    return [tuple(p.values()) for p in pieces.values() if len(p) > 1]


def _without(copper: list[tuple], net: str, zones) -> list[tuple]:
    """The copper of ``net`` once these pour cuts are made. A piece of pour that falls apart is several."""
    out = list(copper)
    for z in zones:
        gone = shapely.union_all([shapely.make_valid(Polygon(r)) for r in z.removed if len(r) >= 3]).buffer(TOUCH_MM)
        out = [y for x in out for y in ([(None, x[1], g, []) for g in shapely.get_parts(x[2].difference(gone)) if g.area] if x[0] is None and z.layer in x[1] else [x])]
    return out


class Compared:
    """The board as it was and as it would be."""

    def __init__(self, was: Board, now: Board):
        self.was, self.now = was, now

    def changed(self) -> list[str]:
        """Nets whose copper is not the same."""
        nets = {x.net for b in (self.was, self.now) for xs in (b.tracks, b.vias, b.pads, b.zones) for x in xs if x.net}
        same = lambda c: Counter((k, on, g.wkb) for k, on, g, _ in c)  # noqa: E731
        return sorted(n for n in nets if same(_copper(self.was, n)) != same(_copper(self.now, n)))

    def torn(self, net: str, strict: bool) -> list[tuple]:
        """Pads, vias and tracks that were joined and no longer are: one key per piece, (kind, id, which of that id)."""
        before, after = _copper(self.was, net), _copper(self.now, net)
        return next((t for ends in (False, True)[:1 + strict] if (t := _apart(_joined(before, ends), _joined(after, ends)))), [])

    def tears(self, net: str, zone) -> bool:
        """Would this pour cut alone do it?"""
        before = _copper(self.was, net)
        return bool(_apart(_joined(before, False), _joined(_without(before, net, [zone]), False)))

    def loose(self, net: str) -> set[str]:
        """Ids of new vias and tracks that hang neither on a pad nor on anything that was there."""
        old, out = {c[0] for c in _copper(self.was, net)}, set()
        for ends in (False, True):
            new = _joined(_copper(self.now, net), ends)
            held = {k for key, k in new.items() if key[0] == "pad" or key in old}
            out |= {key[1] for key, k in new.items() if key not in old and k not in held}
        return out
