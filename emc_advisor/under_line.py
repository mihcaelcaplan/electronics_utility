"""What lies under a line where the plane next to it is missing: a gap, or copper that is left out on purpose.

The gap check looks at the layer next to a trace. Some things it then takes for a gap are none:

- **An antenna's clearance.** An antenna needs an area with no copper on any layer around it, and its feed has to cross that
  area to reach it. ``antenna_clearing`` is the area without pour on any layer that the antenna part stands in; for the
  nets of that antenna, a stretch inside it is no gap. Pouring copper there would detune the antenna.
- **A cut-out with the plane below as the reference.** Under a wide line, or one of a set impedance, the nearest plane is
  cut out so that the line runs against the next plane down, which is farther away. ``deeper_reference`` finds those
  stretches: the near layer is left open there by a drawn rule area that bans pours, or by an empty opening that follows the
  line, and ground lies under the whole width of the trace on a layer farther down with no other copper in between.
  Filling the cut-out would lower the line's impedance.

- **The other side of an inner layer.** ``other_side``: a trace between two layers has ground on the farther one where the nearer one is open.
- **The cable side of a transformer.** ``line_side``.

None of this says that the antenna is tuned or that the impedance is right: the tool works out no impedance. It only does not
call copper missing that was left out for a reason which can be read from the board.

Where a deeper ground lies under a gap that nothing marks as wanted (a slot cut by a track, the edge of a pour), the
finding stays: there the return current has no stated way down to that plane, and the board does not say it was meant.
"""

from __future__ import annotations

import shapely
from shapely.geometry import Polygon
from shapely.ops import unary_union
from shapely.strtree import STRtree

from .coppers import kept
from .roles import is_antenna, is_connector, is_ic, part_kind
from .stackup import reference_layers

REACH_MM = 15.0  # own choice: an antenna's clearance is looked for no farther than this from the part; bare board beyond it is just bare board
NECK_MM = 1.0  # own choice: an opening narrower than twice this (the slot a track leaves in a pour) is not part of an antenna's clearance
FOLLOW_MM = 1.0  # own choice: an opening follows a line when none of it lies farther than this plus the line's width from the line's own copper
MIN_PIECE_MM = 0.2  # as checks.GAP_MIN_PIECE_MM: shorter is rounding
_SERIES = {"R", "L", "C", "FB"}  # parts of a matching network


def _polys(g) -> list:
    return [p for p in getattr(g, "geoms", [g]) if p.geom_type == "Polygon" and not p.is_empty]


def _lines(g) -> list:
    return [p for p in getattr(g, "geoms", [g]) if p.geom_type == "LineString" and p.length >= MIN_PIECE_MM]


def _less(line, taken: list, reach: float = 0.005) -> list:
    """The stretches of ``line`` outside ``taken``: stretches of the same line, or with ``reach`` 0 areas."""
    if not taken:
        return [line]
    return _lines(line.difference(unary_union(taken).buffer(reach, cap_style="flat") if reach else unary_union(taken)))


# ---- antennas ----------------------------------------------------------------------------------------


def _board_area(board):
    if board.outline is not None:
        return board.outline
    cu = [t.line for t in board.tracks] + [p.poly for p in board.pads] + [g for z in board.zones for gs in z.fills.values() for g in gs]
    return shapely.box(*shapely.total_bounds(cu)) if cu else Polygon()


def no_pour_anywhere(board):
    """The part of the board with no pour on any copper layer, whatever its net."""
    def make():
        fills = [g for z in board.zones if not z.keepout for gs in z.fills.values() for g in gs]
        return _board_area(board).difference(unary_union(fills)) if fills else Polygon()  # a board without pours has no clearance cut into them
    return kept(board, ("no pour anywhere",), make)


def antenna_clearings(board) -> list[tuple[str, object, frozenset]]:
    """[(antenna part, its clearance, its nets)]: the area with no pour on any layer that the part stands in, as far as it
    is wider than a slot, and the nets that belong to the antenna there: those on its pads, and those joined to them
    through a two-pin part (a matching network) that lies in the clearance too."""
    def make():
        out = []
        ants = [fp for fp in board.footprints if is_antenna(fp) and fp.pads]
        if not ants:
            return out
        free = no_pour_anywhere(board)
        if free.is_empty:
            return out
        cores = _polys(free.buffer(-NECK_MM))
        for fp in ants:
            body = unary_union([p.poly for p in fp.pads]).convex_hull
            mine = [c for c in cores if c.intersects(body)]
            if not mine:
                continue
            area = unary_union(mine).buffer(NECK_MM + 0.01)
            # a rule area that bans pours on every layer and joins it is drawn as part of the clearance, however narrow
            drawn = [g for g in _polys(_no_pour_everywhere(board)) if g.intersects(area)]
            area = unary_union([area, *drawn]).intersection(free).intersection(body.buffer(REACH_MM))
            nets = {p.net for p in fp.pads if p.net}
            grew = True
            while grew:
                grew = False
                for o in board.footprints:
                    if part_kind(o) in _SERIES and len(o.pads) == 2 and all(area.intersects(p.poly) for p in o.pads):
                        ends = {p.net for p in o.pads if p.net}
                        if len(ends) == 2 and len(ends & nets) == 1:
                            nets |= ends
                            grew = True
            out.append((fp.ref, area, frozenset(nets)))
        return out
    return kept(board, ("antenna clearings", NECK_MM, REACH_MM), make)


def _no_pour_everywhere(board):
    """Where drawn rule areas ban pours on every copper layer."""
    out = None
    for layer in board.copper_layers:
        g = _no_pour_zones(board, layer)
        out = g if out is None else out.intersection(g)
        if out.is_empty:
            break
    return out if out is not None else Polygon()


def antenna_clearing(ctx, net: str | None = None):
    """The antenna clearances that ``net`` belongs to: there its line has no plane on purpose. With no net: all of them."""
    areas = [a for _, a, nets in antenna_clearings(ctx.board) if net is None or (net in nets and net not in ctx.ground_nets)]
    return unary_union(areas) if areas else Polygon()


def cleared_for(ctx, net: str):
    """The areas that rule areas keep free of pours on every layer and that hold a pad of ``net``: under a network jack, a
    transformer, a module. The board says there, layer by layer, that no copper is wanted, and the line has to cross to
    reach its pad: that stretch is no gap, and it can be neither filled nor routed elsewhere."""
    if net in ctx.ground_nets:
        return Polygon()
    drawn = _polys(_no_pour_everywhere(ctx.board))
    pads = [p.poly for p in ctx.pads_by_net.get(net, [])]
    mine = [g for g in drawn if any(g.intersects(p) for p in pads)] if drawn else []
    return unary_union(mine).intersection(no_pour_anywhere(ctx.board)) if mine else Polygon()


def transformers_on(ctx, net: str) -> list[str]:
    """The transformers with a winding on ``net``. A plane is often kept away from such a net for its voltage."""
    fps = {fp.ref: fp for fp in ctx.board.footprints}
    return sorted({p.footprint for p in ctx.pads_by_net.get(net, []) if p.footprint in fps and part_kind(fps[p.footprint]) == "T"})


def antenna_at(ctx, here, net: str) -> str | None:
    """The antenna whose clearance ``here`` reaches into, if any and if ``net`` is not one of its own lines."""
    return next((ref for ref, a, nets in antenna_clearings(ctx.board) if net not in nets and a.intersects(here)), None)


# ---- a cut-out with the reference below it -----------------------------------------------------------


def _no_pour_zones(board, layer: str):
    """Where a drawn rule area bans pours on ``layer``."""
    def make():
        zs = [z.outline for z in board.zones if z.keepout and z.outline is not None and layer in z.layers and "copperpour" in z.bans]
        zs += [o for o, on, banned in board.part_keepouts if layer in on and "copperpour" in banned]
        # an outline may cross itself as drawn; KiCad accepts that, a union does not
        return unary_union([z if z.is_valid else shapely.make_valid(z) for z in zs]) if zs else Polygon()
    return kept(board, ("no pour zones", layer), make)


def _copper(board, layer: str) -> tuple[list[str], STRtree]:
    """Tracks, pads, via rings and pours on a layer: (their nets, a tree of their shapes)."""
    def make():
        from .board import via_layers

        items = [(t.net, t.line.buffer(t.width / 2, quad_segs=2)) for t in board.tracks if t.layer == layer]
        items += [(p.net, p.poly) for p in board.pads if layer in p.layers]
        items += [(v.net, shapely.Point(v.at).buffer(v.size / 2, quad_segs=4)) for v in board.vias if layer in via_layers(board, v)]
        items += [(z.net, g) for z in board.zones if not z.keepout for g in z.fills.get(layer, [])]
        return [n for n, _ in items], STRtree([g for _, g in items])
    return kept(board, ("copper on", layer), make)


def _others_under(ctx, layer: str, area, net: str, ground: bool = True) -> list:
    """The copper of other nets on ``layer`` under ``area``. Ground does not count unless ``ground`` is false: it carries the
    return too."""
    nets, tree = _copper(ctx.board, layer)
    return [tree.geometries[i] for i in tree.query(area, predicate="intersects").tolist() if nets[i] != net and not (ground and nets[i] in ctx.ground_nets)]


def _follows(ctx, net: str, layer: str, ref: str, piece) -> bool:
    """Does the opening in ``ref`` under ``piece`` follow the line: an opening in all the pours there that keeps within
    ``FOLLOW_MM`` plus the line's width of the line's own copper and has nothing in it but that line's vias and pads?
    An opening around a track of the same net on ``ref`` is not one: that is the net's own copper, not a cut-out."""
    def make():
        fills = [g for z in ctx.board.zones if not z.keepout for g in z.fills.get(ref, [])]
        if not fills:
            return []
        cu = unary_union(fills)
        return _polys(shapely.box(*cu.bounds).buffer(1.0, join_style="mitre").difference(cu))
    hole = next((h for h in kept(ctx.board, ("openings", ref), make) if h.intersects(piece)), None)
    if hole is None or not hole.covers(piece) or any(t.layer == ref and t.line.intersects(hole) for t in ctx.tracks_by_net.get(net, [])):
        return False
    tracks = [t for t in ctx.tracks_by_net.get(net, []) if t.layer == layer]
    own = [t.line.buffer(t.width / 2) for t in tracks] + [p.poly for p in ctx.pads_by_net.get(net, []) if layer in p.layers]
    reach = FOLLOW_MM + max((t.width for t in tracks), default=0.0)
    return unary_union(own).buffer(reach).covers(hole) and not _others_under(ctx, ref, hole.buffer(-0.01), net, ground=False)


def deeper_reference(ctx, net: str, layer: str, width: float, pieces: list) -> tuple[list, dict[str, list]]:
    """(the stretches that stay gaps, {deeper layer: stretches that have their reference there}).

    ``pieces`` are stretches of a trace of ``width`` on ``layer`` with no reference copper next to them. A stretch has its
    reference farther down when the layer next to it is left open on purpose (see the module text) and, going on from
    there, the first copper under the trace is ground under its whole width. Copper of another net on the way (a track
    in the cut-out, a pad) carries or disturbs the return: then the stretch stays a gap."""
    cu = ctx.board.copper_layers
    at = cu.index(layer)
    grounds = frozenset(ctx.ground_nets)
    still, deeper = [], {}
    for piece in pieces:
        found = []
        for ref in ctx.reference_planes(layer):
            step = 1 if cu.index(ref) > at else -1
            banned = _no_pour_zones(ctx.board, ref)
            rest = _lines(piece.intersection(banned)) if not banned.is_empty else []
            if not rest and _follows(ctx, net, layer, ref, piece):
                rest = [piece]
            i = cu.index(ref)
            while rest and 0 <= i < len(cu):
                if cu[i] != ref:
                    ground, open_ = ctx.closed(cu[i], grounds), []
                    for p in rest:
                        gaps = [p] if ground.is_empty else ctx.gap_pieces(p, layer, width, net, ref=ground, ignore=Polygon())
                        over = _less(p, gaps)
                        deeper.setdefault(cu[i], []).extend(over)
                        found += over
                        open_ += gaps
                    rest = open_
                # copper of another net on this layer lies between the line and whatever is below: there it stays a gap
                rest = [q for p in rest for q in _less(p, [g.buffer(width / 2) for g in _others_under(ctx, cu[i], p.buffer(width / 2, cap_style="flat"), net)], 0.0)]
                i += step
        still += _less(piece, found)
    return still, {l: ps for l, ps in deeper.items() if ps}


def height_to(ctx, layer: str, to: str) -> float | None:
    """The dielectric between two layers, when the stackup is known. Copper in between is not counted."""
    cu = ctx.board.copper_layers
    a, b = sorted((cu.index(layer), cu.index(to)))
    hs = [ctx.stackup.gaps.get(cu[i], {}).get(cu[i + 1]) for i in range(a, b)]
    return None if ctx.stackup.assumed or not all(hs) else sum(hs)


# ---- what else is at the opening ----------------------------------------------------------------------

BESIDE_REACH_MM = 0.35  # own choice: ground on the trace's own layer this close to its edge runs beside it (a pour's usual clearance is 0.2 to 0.3 mm)
ALONG_MM = 1.0  # own choice: ground on the trace's layer this close to one edge is closer than any plane of a two-layer board
MOSTLY = 0.8  # own choice: "most of it" for what lies beside or under a gap
FAR_PLANE_MM = 0.8  # own choice: from here the plane is about a board away (two-layer boards of 1 to 1.6 mm); no trace is close to it


def other_side(ctx, net: str, layer: str, width: float, pieces: list) -> tuple[list, dict[str, float]]:
    """(the stretches that stay gaps, {layer: mm of the rest}) for a trace on an inner layer. Such a trace lies between two layers.
    Where the nearer one has no copper over it and the other one has ground under its whole width, that ground is its
    reference: the return current is in the plane next to it, not round the opening. The nearer layer is often the pour between the
    parts on an outer layer, which no one can fill there."""
    near = ctx.reference_planes(layer)
    out: dict[str, float] = {}
    for l in reference_layers(ctx.board, layer):
        if l in near or (g := ctx.closed(l, frozenset(ctx.ground_nets))).is_empty:
            continue
        still = []
        for p in pieces:
            open_ = ctx.gap_pieces(p, layer, width, net, ref=g, ignore=Polygon())
            if (mm := p.length - sum(q.length for q in open_)) > 0:
                out[l] = out.get(l, 0.0) + mm
            still += open_
        pieces = still
    return pieces, out


def other_side_whole(ctx, net: str, layer: str) -> bool:
    """Does ground on the farther side lie under (nearly) all of ``net`` on this inner layer? Then a change of copper on the
    nearer side changes nothing: the line keeps one reference all along."""
    near = ctx.reference_planes(layer)
    lines = [t.line for t in ctx.tracks_by_net.get(net, []) if t.layer == layer]
    total = sum(l.length for l in lines)
    for l in reference_layers(ctx.board, layer):
        g = Polygon() if l in near else ctx.closed(l, frozenset(ctx.ground_nets))
        if total and not g.is_empty and sum(x.intersection(g).length for x in lines) >= MOSTLY * total:
            return True
    return False


def in_opening(ctx, net: str, gap_pieces: dict[str, list]) -> dict[str, float]:
    """{net: mm} of the tracks of other nets that lie in the opening right under the trace, for the length of the gap they
    lie under. An opening with a track in it cannot be filled; and a supply track in it carries part of the return itself."""
    out: dict[str, float] = {}
    for layer, ps in gap_pieces.items():
        for ref in ctx.reference_planes(layer):
            whole = unary_union(ps)
            reach = whole.buffer(0.5)
            per: dict[str, list] = {}
            for t in ctx.board.tracks:
                if t.layer == ref and t.net and t.net != net and t.line.intersects(reach):
                    per.setdefault(t.net, []).append(t.line.buffer(t.width / 2 + 0.05, quad_segs=2))
            for n, gs in per.items():
                if (mm := whole.intersection(unary_union(gs)).length) > 0.05:
                    out[n] = out.get(n, 0.0) + mm
    return out


def beside(ctx, width: float, gap_pieces: dict[str, list]) -> float:
    """The share of the gap along which ground lies on the trace's own layer close to both of its edges: the return current runs there."""
    total = near = 0.0
    for layer, ps in gap_pieces.items():
        own = ctx.fill(layer, frozenset(ctx.ground_nets))
        for p in ps:
            total += p.length
            if own.is_empty:
                continue
            sides = []
            for d in (1, -1):
                q = p.offset_curve(d * (width / 2 + BESIDE_REACH_MM), quad_segs=2, join_style="mitre", mitre_limit=2.0)
                sides.append(q.intersection(own).length / q.length if q.length else 0.0)
            near += min(1.0, *sides) * p.length
    return near / total if total else 0.0


def ground_along(ctx, pieces: list[tuple[str, float, object]]) -> float:
    """The share of ``pieces`` (layer, width, line) with ground on their own layer within ``ALONG_MM`` of an edge."""
    total = near = 0.0
    for layer, width, line in pieces:
        own = ctx.fill(layer, frozenset(ctx.ground_nets))
        total += line.length
        if not own.is_empty:
            near += line.intersection(own.buffer(width / 2 + ALONG_MM, quad_segs=2)).length
    return near / total if total else 0.0


def cable_in_opening(ctx, net: str, tracks_in: dict[str, float]) -> list[str]:
    """The nets among those in the opening that leave on another USB or network connector than ``net`` itself and belong to
    another circuit than the board's main ground: no capacitor ties them to it, as one ties an ordinary supply. The return
    current that crosses there couples straight into a cable."""
    from .checks import _data_connector

    main = max(ctx.ground_nets, key=lambda n: len(ctx.pads_by_net.get(n, [])), default="")
    ports = {fp.ref for fp in ctx.board.footprints if _data_connector(fp)} - {p.footprint for p in ctx.pads_by_net.get(net, [])}
    tied = {n for fp in ctx.board.footprints if part_kind(fp) == "C" and len(fp.pads) == 2 and main in (ns := {p.net for p in fp.pads}) for n in ns}
    return sorted(n for n in tracks_in if n != main and n not in tied and any(p.footprint in ports for p in ctx.pads_by_net.get(n, [])))


def line_side(ctx, net: str) -> bool:
    """Is ``net`` the cable side of a transformer: it joins a winding to a connector, and no chip is on it? Nothing on the board
    drives it, it is kept away from the board's ground on purpose, and its return is the other wire of the pair."""
    fps = {fp.ref: fp for fp in ctx.board.footprints}
    on = [fps[p.footprint] for p in ctx.pads_by_net.get(net, []) if p.footprint in fps]
    return any(part_kind(f) == "T" for f in on) and any(is_connector(f) for f in on) and not any(is_ic(f) and part_kind(f) != "T" for f in on)


# ---- saying what was left out --------------------------------------------------------------------------


def _depth(ctx, layer: str, to: str) -> str:
    h = height_to(ctx, layer, to)
    return f"{to}, {h:.2f} mm of board below {layer}" if h else to


def _below_words(ctx, below: dict) -> str:
    return " and ".join(f"{mm:.1f} mm against {_depth(ctx, layer, to)}" for (layer, to), mm in sorted(below.items()))


def said(ctx, net: str, left: dict) -> list[str]:
    """What a gap finding of ``net`` says about the stretches that were not counted."""
    out = []
    if (mm := left["antenna"].get(net, 0.0)) >= 0.05:
        out.append(f"{mm:.1f} mm inside the antenna's clearance are not counted: no layer has a pour there, as an antenna needs")
    if (mm := left["cleared"].get(net, 0.0)) >= 0.05:
        out.append(f"{mm:.1f} mm are not counted, inside an area that rule areas keep free of copper on every layer and that holds a pad of this line")
    if other := left["other"].get(net):
        out.append("not counted: " + " and ".join(f"{mm:.1f} mm with ground on {l}" for l, mm in sorted(other.items())) + ", the other layer next to this one, under the whole trace: there that ground is the reference")
    if below := left["below"].get(net):
        out.append(f"not counted: {_below_words(ctx, below)}, over a cut-out made for that. The tool does not work out the line's impedance")
    return out


def notes(ctx) -> list[tuple[str, str, str, str]]:
    """[(key, why the gap check is partial, message, what to do)] for what ``check_return_gap`` left out on purpose."""
    left = {"antenna": {}, "cleared": {}, "below": {}, "other": {}, "line_side": {}, **(getattr(ctx, "left_on_purpose", None) or {})}
    out = []
    if ant := {n: mm for n, mm in left["antenna"].items() if mm >= 0.05}:
        refs = sorted({ref for ref, _, nets in antenna_clearings(ctx.board) if nets & set(ant)})
        text = ", ".join(f"{mm:.1f} mm of {ctx.name(n)}" for n, mm in sorted(ant.items(), key=lambda kv: -kv[1])[:4]) + (f" and {len(ant) - 4} more" if len(ant) > 4 else "")
        out.append(("antenna_clearance", "lines inside an antenna's clearance are left out",
                    f"Not checked for plane gaps: {text}, inside the clearance of {' and '.join(refs)}. No layer has a pour there, as an antenna needs, and its "
                    "line has to cross that area to reach it.",
                    "Pour no copper in an antenna's clearance. If the part is not an antenna, the missing copper is a fault: look at these lines by eye."))
    if free := {n: mm for n, mm in left["cleared"].items() if mm >= 0.05}:
        text = ", ".join(f"{mm:.1f} mm of {ctx.name(n)}" for n, mm in sorted(free.items(), key=lambda kv: -kv[1])[:4]) + (f" and {len(free) - 4} more" if len(free) > 4 else "")
        out.append(("cleared_area", "lines inside an area cleared on every layer are left out",
                    f"Not checked for plane gaps: {text}, inside an area that rule areas keep free of copper on every layer and that holds the pad each line ends on. "
                    "Such an area is drawn under a network jack, a transformer or a module, and the line has to cross it.",
                    "Leave the area free unless you know why it was drawn. Keep these lines short inside it, and each pair close together."))
    if side := sorted(left["line_side"], key=lambda n: -left["line_side"][n]):
        out.append(("line_side", "the cable side of a transformer is left out",
                    f"Not checked for plane gaps: {', '.join(ctx.name(n) for n in side[:4])}{f' and {len(side) - 4} more' if len(side) > 4 else ''}, between a transformer and its connector. "
                    "The planes are kept away from these lines on purpose, for their isolation, and each pair carries its own return.",
                    "Pour no copper under them. The clearance they need to the rest of the board depends on the voltage, which the tool does not know."))
    if below := left["below"]:
        text = "; ".join(f"{ctx.name(n)}, {_below_words(ctx, b)}" for n, b in sorted(below.items(), key=lambda kv: -sum(kv[1].values()))[:4]) + (f"; and {len(below) - 4} more" if len(below) > 4 else "")
        out.append(("reference_below", "lines over a cut-out with ground on the next plane down are left out",
                    f"Not reported as plane gaps: {text}. The plane next to these lines is cut out under them, by a rule area that bans pours or by an opening that "
                    "follows the line, and ground lies under their whole width farther down: that ground is taken as their reference. "
                    "The tool has not worked out the impedance of these lines, and has not checked that ground vias join the planes at the ends of each cut-out, "
                    "where the return current changes plane.",
                    "If a cut-out is there to set the line's impedance, leave it: filling it would lower the impedance. If it is not, that stretch is a gap after all."))
    return out
