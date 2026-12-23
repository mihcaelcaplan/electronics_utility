"""Did a change tear a connection? Asked for a net that had open connections before.

KiCad lists one open connection per gap between the joined parts of a net, and picks anew which items it names. So after a via was
added elsewhere, the gap a board always had may be listed with that via as its end. That is no fault of the via. But the number of
gaps alone does not say so: one part torn off and two others joined leave it as it was. So what was joined is compared here, on the
copper itself: ``whole`` is True only if every pad, via and track that was joined still is, and everything new hangs on a pad.

Two things count as joined where they touch, and also, asked separately, only where the end or middle of one lies on the other, as
KiCad has it. A change must pass both."""

from __future__ import annotations

from collections import Counter

import shapely
from shapely.geometry import Point

from .board import Board, via_layers

TOUCH_MM = 1e-3  # coordinates in a file are rounded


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
        tree = shapely.STRtree([c[2] for c in copper])
        if by_ends:
            probes = [(i, e) for i, c in enumerate(copper) for e in c[3]]
            pairs = ((probes[k][0], j) for k, j in zip(*tree.query([e for _, e in probes], predicate="dwithin", distance=TOUCH_MM))) if probes else ()
        else:
            pairs = zip(*tree.query([c[2] for c in copper], predicate="dwithin", distance=TOUCH_MM))
        for i, j in pairs:
            if copper[i][1] & copper[j][1]:
                part[find(i)] = find(j)
    return {c[0]: find(i) for i, c in enumerate(copper) if c[0]}


def whole(was: Board, now: Board, net: str) -> bool:
    before, after = _copper(was, net), _copper(now, net)
    for by_ends in (False, True):
        old, new = _joined(before, by_ends), _joined(after, by_ends)
        to: dict[int, int] = {}
        for key, k in old.items():
            if key not in new or to.setdefault(k, new[key]) != new[key]:
                return False
        held = {k for key, k in new.items() if key[0] == "pad"}
        if any(k not in held for key, k in new.items() if key not in old):
            return False
    return True
