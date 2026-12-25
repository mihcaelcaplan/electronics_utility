"""Is this a finished layout? Two things a file can hold that are not on the board yet: nets nobody has routed, and parts that were put down
beside the outline until there is a place for them. A distance to such a part, or a loop through a net without copper, is not a measurement
of the board. So the tool says it once, at the top, and the checks give no opinion on what is not there."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np
import shapely

from .board import Board
from .coppers import kept
from .open_ends import TOUCH_MM, _copper, _joined
from .roles import part_kind

MOST_OPEN = 0.5  # own choice: with more than this share of its nets open a board is called not routed
SOME_OPEN = 0.1  # own choice: from this share on the open nets are mentioned
FEWEST_NETS = 10  # own choice: on a board with fewer nets a share says little
FEW_PARTS = 3  # own choice: fewer parts than this outside are leftovers and not a layout in progress
AWAITS = {"hot_loop", "io_ground", "switch_node"}  # checks that judge a connection as a whole: they have to wait until it is made. The others look at the copper that is there


@dataclass
class Unfinished:
    open: list[str] = field(default_factory=list)  # nets that join parts and whose pads do not all hang together
    nets: int = 0  # nets that join parts
    outside: list[str] = field(default_factory=list)  # parts outside the outline that nothing on the board is connected to
    parts: int = 0
    where: object = None  # the board's area, all pieces of a panel

    @property
    def not_routed(self) -> bool:
        return self.nets >= FEWEST_NETS and len(self.open) > MOST_OPEN * self.nets


def _loose_pads(board: Board, nets: set[str]) -> set[int]:
    """id() of the pads of these nets that touch no other copper of their net: no track, via, pour or other pad."""
    items = defaultdict(list)
    for t in board.tracks:
        items[t.net].append(({t.layer}, t.line.buffer(t.width / 2)))
    for v in board.vias:
        items[v.net].append((None, shapely.Point(v.at).buffer(v.size / 2)))
    for z in board.zones:
        if not z.keepout:
            for layer, polys in z.fills.items():
                items[z.net] += [({layer}, g) for g in polys if g is not None and not g.is_empty]
    pads, out = defaultdict(list), set()
    for p in board.pads:
        if p.net in nets and not p.poly.is_empty:
            pads[p.net].append(p)
    for net, ps in pads.items():
        copper = items.get(net, []) + [(set(p.layers), p.poly) for p in ps]
        touched, own = np.zeros(len(ps), bool), len(copper) - len(ps)
        for i, j in shapely.STRtree([g for _, g in copper]).query([p.poly for p in ps], predicate="dwithin", distance=TOUCH_MM).T.tolist():
            if j != own + i and (copper[j][0] is None or copper[j][0] & set(ps[i].layers)):
                touched[i] = True
        out |= {id(p) for p, t in zip(ps, touched) if not t}
    return out


def _look(board: Board) -> Unfinished:
    parts = defaultdict(set)
    for p in board.pads:
        if p.net and not p.net.startswith("unconnected-"):
            parts[p.net].add(p.footprint)
    joins = {n for n, refs in parts.items() if len(refs) > 1}
    unfilled = {z.net for z in board.zones if not z.keepout and not z.graphic and not any(z.fills.values())}  # a warning of its own says so
    out = Unfinished(nets=len(joins), parts=sum(bool(f.pads) for f in board.footprints), where=board.area)
    loose = _loose_pads(board, joins)
    open_ = {p.net for p in board.pads if id(p) in loose} - unfilled
    if joins and len(open_) >= SOME_OPEN / 2 * len(joins):  # worth the closer look: a net can be in pieces though each pad has its track
        for n in sorted(joins - open_ - unfilled):
            if len({k for key, k in _joined(_copper(board, n), False).items() if key[0] == "pad"}) > 1:
                open_.add(n)
    out.open = sorted(open_)
    if out.where is not None:
        for f in board.footprints:
            wired = [p for p in f.pads if p.net in joins]
            if wired and all(id(p) in loose for p in wired) and all(p.poly.disjoint(out.where) for p in f.pads):
                out.outside.append(f.ref)
    return out


def look(board: Board) -> Unfinished:
    """Worked out once per state of the board. Only read."""
    return kept(board, ("unfinished",), lambda: _look(board))


def judged(ctx, findings: list) -> list:
    """The findings about what is on the board: none that measures to a part outside it, none that misses a capacitor which waits there, and
    on a board that is not routed none that judges a connection."""
    u = look(ctx.board)
    if not u.outside and not u.not_routed:
        return findings
    away = set(u.outside)
    waiting = {p.net for f in ctx.board.footprints if f.ref in away and part_kind(f) == "C" for p in f.pads} - ctx.ground_nets if len(away) >= FEW_PARTS else set()

    def stands(f) -> bool:
        if away & set(f.refs) or u.not_routed and f.check in AWAITS:
            return False
        return not (waiting & set(f.nets) and (f.check == "hot_loop" or f.check == "edge_decap" and f.key.startswith("decap:")))

    return [f for f in findings if stands(f)]


def notes(board: Board) -> list[tuple[str, str, str, str, str]]:
    """[(code, severity, statement, what to do, the short reason for a check's coverage)], for the top of the result."""
    u, out = look(board), []
    if u.not_routed:
        out.append(("not_routed", "warning", f"This board is not routed: {len(u.open)} of its {u.nets} nets are not connected. Switching loops, switch nodes and ground pads at connectors were not judged.",
                    "Route the board, then check it again. What is listed is about the parts and the copper that are there.", "the board is not routed"))
    elif u.nets >= FEWEST_NETS and len(u.open) >= SOME_OPEN * u.nets:
        out.append(("partly_routed", "warning", f"This board is not fully routed: {len(u.open)} of its {u.nets} nets are not connected.",
                    "Finish the routing, then check it again: a loop or a way to ground can still change.", "part of the nets are not connected"))
    if n := len(u.outside):
        some = ", ".join(u.outside[:5]) + (f" and {n - 5} more" if n > 5 else "")
        out.append(("parts_outside", "warning", f"{n} of {u.parts} parts {'stands' if n == 1 else 'stand'} outside the board outline and {'is' if n == 1 else 'are'} not connected: {some}. Nothing was measured to {'it' if n == 1 else 'them'}.",
                    f"Place {'it' if n == 1 else 'them'} on the board, or take {'it' if n == 1 else 'them'} out.", f"{n} {'part stands' if n == 1 else 'parts stand'} outside the outline"))
    return out
