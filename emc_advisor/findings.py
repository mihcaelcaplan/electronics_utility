"""Finding model, shared analysis context and ranking."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import asdict, dataclass, field

import numpy as np
import shapely
from shapely.geometry import LineString, MultiLineString, MultiPolygon, Point, Polygon
from shapely.ops import unary_union

from . import at_connector
from .coppers import kept
from .board import Board, quiet_branches, via_layers
from .roles import AGGRESSOR_WEIGHT, Isolation, NetRole, aggressor_weight, short_name
from .stackup import PRIMARY_SHARE, PlaneInfo, StackupReport, reference_layers, reference_shares

CHECKS = {
    "isolation": {"rank": 0, "weight": 1.0, "title": "Copper of two separated circuits close together"},
    "return_gap": {"rank": 1, "weight": 1.0, "title": "Fast trace over a gap in its reference plane"},
    "hot_loop": {"rank": 2, "weight": 0.92, "title": "Switching loop larger than it needs to be"},
    "return_via": {"rank": 3, "weight": 0.85, "title": "Layer change with no ground via nearby"},
    "connector": {"rank": 4, "weight": 0.75, "title": "Connector and I/O placement"},
    "switch_node": {"rank": 5, "weight": 0.65, "title": "Switch-node copper"},
    "edge_decap": {"rank": 6, "weight": 0.55, "title": "Edge proximity and decoupling"},
    "io_ground": {"rank": 7, "weight": 0.5, "title": "I/O ground pad far from a ground via"},
    "stitching": {"rank": 8, "weight": 0.4, "title": "Ground pours stitched too sparsely"},
    "via_current": {"rank": 9, "weight": 0.7, "title": "Switching current through too few vias"},
    "open_net": {"rank": 10, "weight": 1.0, "title": "Pins that no copper joins to their net"},
    "spacing": {"rank": 11, "weight": 1.0, "title": "Copper of two nets that touches or nearly does"},
    "labels": {"rank": 12, "weight": 1.0, "title": "Supply labels at the wrong pins"},
}
MAIN_MAX = 5  # own choice: the owner wants a handful; the list is never filled up to it


@dataclass
class Shape:
    """A piece of geometry to draw on the board view."""

    type: str  # "line" | "polygon" | "circle" | "label"
    layer: str | None
    coords: list  # line: [[x,y]...]; polygon: [exterior, *holes]; circle: [x,y]
    style: str = "problem"  # "problem" | "context" | "fix" | "measure"
    width: float = 0.0  # line width or circle radius, mm
    text: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Finding:
    check: str
    key: str  # stable identity within the check (net, ref, ...)
    title: str
    explanation: str
    metric_name: str
    metric_value: float
    metric_unit: str
    threshold: float | None
    severity: float  # 0..1 magnitude of the problem
    confidence: float  # 0..1 how sure we are about inputs (roles, stackup)
    nets: list[str] = field(default_factory=list)
    refs: list[str] = field(default_factory=list)
    layers: list[str] = field(default_factory=list)
    item_uuids: list[str] = field(default_factory=list)
    shapes: list[Shape] = field(default_factory=list)
    fix: str = ""
    fix_kind: str = "flag"  # "flag" | "suggest" | later: "preview"
    aggressor: float = 0.5
    score: float = 0.0
    rank_note: str = ""
    folded: bool = False  # not a row of the main list: a note, or a member of another finding's group
    assumptions: list[str] = field(default_factory=list)
    extra: dict = field(default_factory=dict)
    subject: str = ""  # readable name of what it is about (net, pin, part)
    # set by ``rank``
    list_reason: str = ""  # why it is in its list, for the user
    group: dict = field(default_factory=dict)  # one fault, one place: see ``_merge``
    merged_into: str | None = None  # id of the finding that stands for this one
    entry: dict = field(default_factory=dict)  # several rows about one connector, shown as one: see ``at_connector``
    turn: int = 0  # its place without entries: in this order the fixes are planned, so that an entry changes none
    place: int = 0  # position in the result: main list, its merged members, notes, theirs
    list: str = "notes"  # "main" | "notes". Last: the name hides the builtin in what follows

    @property
    def id(self) -> str:
        return hashlib.sha1(f"{self.check}:{self.key}".encode()).hexdigest()[:12]

    @property
    def bbox(self) -> list[float] | None:
        xs, ys = [], []
        for s in self.shapes:
            pts = []
            if s.type == "line":
                pts = s.coords
            elif s.type == "polygon":
                pts = s.coords[0] if s.coords else []
            elif s.type in ("circle", "label"):
                pts = [s.coords]
            for x, y in pts:
                xs.append(x)
                ys.append(y)
        if not xs:
            return None
        return [min(xs), min(ys), max(xs), max(ys)]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["id"] = self.id
        d["bbox"] = self.bbox
        d["check_rank"] = CHECKS[self.check]["rank"]
        d["check_title"] = CHECKS[self.check]["title"]
        return d


# ---- shape helpers -----------------------------------------------------------


def r3(v: float) -> float:
    return round(v, 3)


def line_shapes(geom, layer: str | None, style: str, width: float) -> list[Shape]:
    out = []
    if geom is None or geom.is_empty:
        return out
    geoms = getattr(geom, "geoms", [geom])
    for g in geoms:
        if isinstance(g, LineString) and g.length > 0:
            out.append(Shape("line", layer, [[r3(x), r3(y)] for x, y in g.coords], style, width))
        elif hasattr(g, "geoms"):
            out.extend(line_shapes(g, layer, style, width))
    return out


def poly_shapes(geom, layer: str | None, style: str) -> list[Shape]:
    out = []
    if geom is None or geom.is_empty:
        return out
    geoms = getattr(geom, "geoms", [geom])
    for g in geoms:
        if isinstance(g, Polygon):
            rings = [g.exterior] + list(g.interiors)
            out.append(Shape("polygon", layer, [[[r3(x), r3(y)] for x, y in r.coords] for r in rings], style))
        elif hasattr(g, "geoms"):
            out.extend(poly_shapes(g, layer, style))
    return out


SMALL_VOID_MM2 = 4.0
SMALL_VOID_SPAN_MM = 1.5  # a hole is "small" only if it is also compact: an antipad, not a slot
GAP_MIN_PIECE_MM = 0.2  # ignore gap pieces shorter than this (fill rounding)
COVER_TOL_MM = 0.02  # fill outlines are approximated to about this; overhangs within it are rounding
REF_CHANGE_MIN_MM = 1.0  # a net must run this far over each of two reference nets to "change" reference


OTHER_POUR_MIN_MM2 = 20.0  # own choice: a smaller patch is no plane


def _small_hole(ring) -> bool:
    """A via antipad or a thermal cut-out: under SMALL_VOID_MM2 and no longer than
    SMALL_VOID_SPAN_MM. A thin slot or a row of merged antipads is long, so it stays a gap."""
    h = ring if isinstance(ring, Polygon) else Polygon(ring)
    if h.area >= SMALL_VOID_MM2:
        return False
    x0, y0, x1, y1 = h.bounds
    if math.hypot(x1 - x0, y1 - y0) <= SMALL_VOID_SPAN_MM - 1e-6:
        return True  # no side of the box round it, however turned, is longer than this
    r = h.minimum_rotated_rectangle
    xs, ys = r.exterior.coords.xy if r.geom_type == "Polygon" else ([0], [0])
    pts = list(zip(xs, ys))
    span = max((math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1)), default=0.0)
    return span <= SMALL_VOID_SPAN_MM


def fill_small_holes(geom, min_hole_mm2: float = SMALL_VOID_MM2):
    """Fill antipad-sized holes (small and compact) so only real voids, slots and plane edges remain."""
    polys, filled, of = [], [], []
    for g in getattr(geom, "geoms", [geom]):
        if isinstance(g, Polygon) and not g.is_empty:
            holes = shapely.polygons(shapely.get_rings(g)[1:])
            small = [a < min_hole_mm2 and _small_hole(h) for h, a in zip(holes, shapely.area(holes))]
            filled += [h for h, s in zip(holes, small) if s]
            of += [len(polys)] * sum(small)
            polys.append(Polygon(g.exterior, [r for r, s in zip(g.interiors, small) if not s]) if any(small) else g)
    if len(polys) < 2:
        return polys[0] if polys else Polygon()
    i, j = shapely.STRtree(filled).query(polys, predicate="intersects")
    if (np.array(of, dtype=int)[j] == i).all():  # no island lay in a hole that is filled now: they are as separate as before
        return MultiPolygon(polys)
    return unary_union(polys)


def _line_pieces(g) -> list:
    if g is None or g.is_empty:
        return []
    if g.geom_type == "LineString":
        return [g]
    return [p for x in getattr(g, "geoms", []) for p in _line_pieces(x)]


# ---- analysis context ------------------------------------------------------------




class Context:
    """Precomputed, shared geometry for all checks on one board."""

    def __init__(
        self,
        board: Board,
        roles: dict[str, NetRole],
        stackup: StackupReport,
        planes: dict[str, PlaneInfo],
        connectors: list[dict] | None = None,
        enclosure: str = "unknown",
    ):
        self.board = board
        # connectors: candidates with "kind" (user mark or guess) and "confirmed"
        self.connectors = connectors or []
        self.cable_refs = {c["ref"] for c in self.connectors if c.get("kind") == "cable"}
        self.confirmed_refs = {c["ref"] for c in self.connectors if c.get("confirmed")}
        self.enclosure = enclosure
        self.roles = roles
        self.stackup = stackup
        self.planes = planes
        self.ground_nets = {n for n, r in roles.items() if r.role == "ground"}
        self.power_nets = {n for n, r in roles.items() if r.role == "power"}
        self.return_nets = self.ground_nets | self.power_nets
        self._ref_cache: dict[str, object] = {}
        self._edge_cache: dict[str, object] = {}
        self._refnet_cache: dict[str, list] = {}
        self._fill_cache: dict[tuple, object] = {}
        self._names: dict[str, str] = {}
        self._same_name: set[str] | None = None

        self.tracks_by_net: dict[str, list] = {}
        for t in board.tracks:
            self.tracks_by_net.setdefault(t.net, []).append(t)
        self._all_tracks = dict(self.tracks_by_net)  # printed antennas are taken out of the other one later
        self.vias_by_net: dict[str, list] = {}
        for v in board.vias:
            self.vias_by_net.setdefault(v.net, []).append(v)
        self.pads_by_net: dict[str, list] = {}
        for p in board.pads:
            self.pads_by_net.setdefault(p.net, []).append(p)

        # return vias: ground vias plus plated through-hole ground pads
        pts = [v.at for v in board.vias if v.net in self.ground_nets]
        pts += [p.at for p in board.pads if p.net in self.ground_nets and p.kind == "thru_hole"]
        self.return_via_pts = pts
        self.return_via_tree = shapely.STRtree([Point(p) for p in pts]) if pts else None
        self._joiners: list | None = None  # see joining_via
        self._region_cache: dict[str, list] = {}
        self._closed_cache: dict[tuple, object] = {}
        # filled in by analysis.build_context, which knows the setup
        self.unknown_pours: dict[str, str] = {}  # {poured net: why it does not count as a return plane}
        self.bridges: list = []
        self.isolation = Isolation()
        self.antennas: dict[str, list] = {}
        self._antennas: dict | None = None
        self._iso_copper: list | None = None
        self._iso_gap: float | None = None
        self._barriers: dict = {}
        self._other_cache: dict[str, list] = {}
        self.hot_loops: dict | None = None  # worked out once by the hot-loop check
        self.cable_nets: set[str] | None = None  # see checks._cable_nets
        self.known_cable_nets: set[str] | None = None  # see checks._known_cable_nets
        self.gate_ends: dict | None = None  # gate net -> [(drain net, source net)]
        self._quiet: dict[str, tuple] = {}  # net -> (ids of tracks, ids of pads) that carry no signal
        self.not_checked: list[dict] = []  # {"check", "ref", "reason"}: what a check had to leave out

    def role(self, net: str) -> str:
        r = self.roles.get(net)
        return r.role if r else "other"

    def aggressor(self, net: str) -> float:
        r = self.roles.get(net)
        return aggressor_weight(r.role, r.edge_ns) if r else AGGRESSOR_WEIGHT["other"]

    def net_conf(self, net: str) -> float:
        r = self.roles.get(net)
        return r.confidence if r else 0.3

    def fill(self, layer: str, nets: frozenset | None = None):
        key = (layer, nets)
        if key not in self._fill_cache:
            nets = self._poured(layer) if nets is None else self._poured(layer) & nets
            self._fill_cache[key] = kept(self.board, ("fill", layer, nets), lambda: self.board.zone_fill(layer, set(nets)))
        return self._fill_cache[key]

    def _poured(self, layer: str) -> frozenset:
        """The nets with a pour on ``layer``."""
        return kept(self.board, ("poured", layer), lambda: frozenset(z.net for z in self.board.zones if not z.keepout and z.fills.get(layer)))

    def closed(self, layer: str, nets: frozenset):
        """The same with its small holes filled in, as far as they barely disturb a return current."""
        key = ("closed", layer, self._poured(layer) & nets, SMALL_VOID_MM2, SMALL_VOID_SPAN_MM)
        return kept(self.board, key, lambda: fill_small_holes(self.fill(layer, nets)))

    def near_reference(self, layer: str) -> str | None:
        """The adjacent layer that carries most of the return current (PRIMARY_SHARE or more), when
        ``layer`` lies between two and the heights are known. None when neither one dominates."""
        shares = reference_shares(self.board, self.stackup, layer)
        if len(shares) < 2:
            return None
        l = max(shares, key=shares.get)
        return l if shares[l] >= PRIMARY_SHARE else None

    def reference_planes(self, layer: str) -> list[str]:
        """The layers whose copper counts as ``layer``'s reference: the near one alone if it is a
        plane and dominates, else every adjacent layer (a few pours on the near layer do not
        replace the plane behind them)."""
        near = self.near_reference(layer)
        if near and self.planes.get(near) and self.planes[near].is_plane:
            return [near]
        return reference_layers(self.board, layer)

    def reference_copper(self, layer: str):
        """Return-path copper for a signal on ``layer``: ground/power fills on its reference planes.

        Holes smaller than ``SMALL_VOID_MM2`` (antipads of other nets' vias, thermal
        reliefs) are filled in: they barely disturb the return current and would
        otherwise drown the real gaps.
        """
        if layer not in self._ref_cache:
            nets = frozenset(self.return_nets)

            def make():
                parts = [g for l in self.reference_planes(layer) if not (g := self.fill(l, nets)).is_empty]
                g = fill_small_holes(unary_union(parts)) if parts else Polygon()
                shapely.prepare(g)
                return g
            self._ref_cache[layer] = kept(self.board, ("reference", *self.reference_key(layer)), make)
        return self._ref_cache[layer]

    def reference_key(self, layer: str) -> tuple:
        """What ``reference_copper`` consists of: equal means the same copper."""
        nets = frozenset(self.return_nets)
        return (tuple((l, self._poured(l) & nets) for l in self.reference_planes(layer)), SMALL_VOID_MM2, SMALL_VOID_SPAN_MM)

    def reference_edge(self, layer: str):
        """The edges of ``reference_copper``, those of its voids too."""
        def make():
            g = self.reference_copper(layer).boundary
            shapely.prepare(g)
            return g
        if layer not in self._edge_cache:
            self._edge_cache[layer] = kept(self.board, ("reference edge", *self.reference_key(layer)), make)
        return self._edge_cache[layer]

    def gap_pieces(self, line, layer: str, width: float, net: str, ref=None, ignore=None) -> list:
        """The stretches of ``line`` (a trace of ``width`` on ``layer``) not wholly over reference
        copper: the return-gap measure, shared by the check, live moves and the hand-off.

        The trace's centreline and both its edges are tested; an uncovered stretch of any of them
        counts, projected onto the centreline. A trace crossing a slot counts the slot's width; one
        whose edge hangs over a plane edge or a slot counts the overhanging length. Stretches inside
        the net's own antipads are not gaps; pieces under GAP_MIN_PIECE_MM are rounding."""
        from shapely.ops import substring

        if own := ref is None:
            ref = self.reference_copper(layer)
        if ignore is None:
            ignore = self.own_clearance_zone(net)
        if ref.is_empty:
            unc = line if ignore.is_empty else line.difference(ignore)
            return [p for p in _line_pieces(unc) if p.length >= GAP_MIN_PIECE_MM]
        lines = [line]
        off = width / 2 - COVER_TOL_MM
        if own and ref.covers(line) and (off <= 0 or not self.reference_edge(layer).dwithin(line, 2.0 * off + 0.01)):
            return []  # by far the most common case: well inside, its edges too, even at a mitred corner
        if off > 0:
            for d in (off, -off):
                try:
                    e = line.offset_curve(d, quad_segs=2, join_style="mitre", mitre_limit=2.0)
                except Exception:
                    continue
                if not e.is_empty:
                    lines.append(e)
        spans = []
        for ln in lines:
            if ref.covers(ln):  # prepared: by far the most common case
                continue
            unc = ln.difference(ref)
            if not ignore.is_empty and not unc.is_empty:
                unc = unc.difference(ignore)
            for q in _line_pieces(unc):
                a0, b0 = line.project(Point(q.coords[0])), line.project(Point(q.coords[-1]))
                spans.append((min(a0, b0), max(a0, b0)))
        if not spans:
            return []
        spans.sort()
        merged = [list(spans[0])]
        for a0, b0 in spans[1:]:
            if a0 <= merged[-1][1] + 1e-6:
                merged[-1][1] = max(merged[-1][1], b0)
            else:
                merged.append([a0, b0])
        out = []
        for a0, b0 in merged:
            if b0 - a0 >= GAP_MIN_PIECE_MM:
                g = substring(line, a0, b0)
                if g.geom_type == "LineString":
                    out.append(g)
        return out

    def reference_nets_under(self, layer: str) -> list:
        """[(net, prepared area)]: where each ground and power net is the reference of ``layer``."""
        if layer not in self._refnet_cache:
            self._refnet_cache[layer] = [(n, g) for _, n, g in self.reference_regions(layer)]
        return self._refnet_cache[layer]

    def reference_regions(self, layer: str) -> list:
        """[(plane layer, net, prepared area)]: where that net on that plane carries the return of a
        trace on ``layer``. Where a dominant near plane has copper, the far one does not count."""
        if layer not in self._region_cache:
            out = []
            near = self.near_reference(layer)
            cover = None
            for rl in sorted(reference_layers(self.board, layer), key=lambda l: l != near):
                mine = []
                for n in sorted(self.return_nets):
                    g = self.fill(rl, frozenset({n}))
                    if g.is_empty:
                        continue
                    g = self.closed(rl, frozenset({n}))
                    mine.append(g)
                    if cover is not None:
                        g = g.difference(cover)
                        if g.is_empty:
                            continue
                    shapely.prepare(g)
                    out.append((rl, n, g))
                if rl == near and mine:
                    cover = unary_union(mine)
            self._region_cache[layer] = out
        return self._region_cache[layer]

    def return_planes(self, net: str | None, at, layer: str, reach: float = 3.0) -> set:
        """{(plane layer, net)} carrying the return of ``net``'s trace on ``layer`` at the point
        ``at``; if there is no plane right there, the first one under the trace within ``reach``."""
        pt = Point(at)
        regions = self.reference_regions(layer)
        here = {(rl, n) for rl, n, g in regions if g.contains(pt)}
        if here or net is None:
            return here
        win = pt.buffer(reach, quad_segs=8)
        lines = [t.line.intersection(win) for t in self.tracks_by_net.get(net, []) if t.layer == layer and t.line.distance(pt) < reach]
        best: dict = {}
        for rl, n, g in regions:
            for ln in lines:
                if not g.intersects(ln):
                    continue
                hit = ln if g.covers(ln) else ln.intersection(g)
                if not hit.is_empty:
                    best[(rl, n)] = min(best.get((rl, n), math.inf), hit.distance(pt))
        if not best:
            return self._planes_beyond(pt, layer)
        first = min(best.values(), default=0.0)
        return {k for k, d in best.items() if d <= first + 0.05}

    def _planes_beyond(self, pt, layer: str) -> set:
        """With no copper on the neighbouring layers at ``pt``, the return is on the next plane in
        the stack (inference: the field reaches the first conductor it meets)."""
        cu = self.board.copper_layers
        i = cu.index(layer)
        for k in range(2, len(cu)):
            found = set()
            for j in (i - k, i + k):
                if 0 <= j < len(cu):
                    for n in self.return_nets:
                        key = (cu[j], n)
                        if key not in self._closed_cache:
                            g = self.closed(cu[j], frozenset({n}))
                            shapely.prepare(g)
                            self._closed_cache[key] = g
                        if self._closed_cache[key].contains(pt):
                            found.add(key)
            if found:
                return found
        return set()

    def antenna_conductor(self, net: str):
        """The part of ``net`` that is a printed antenna (``roles.antenna_tracks``). A radiator needs the
        area without copper around it, so that is not a gap; the feed line stays checked."""
        if self._antennas is None:
            self._antennas = {n: unary_union([t.line.buffer(t.width / 2 + 0.05) for t in ts])
                              for n, ts in self.antennas.items()}
        return self._antennas.get(net, Polygon())

    def _quiet_of(self, net: str) -> tuple:
        if net not in self._quiet:
            self._quiet[net] = quiet_branches(self.board, net, self._all_tracks.get(net, []), self.vias_by_net.get(net, []),
                                              self.pads_by_net.get(net, []), self.power_nets | self.ground_nets)
        return self._quiet[net]

    def is_quiet(self, track) -> bool:
        """Does this track only lead to a test point, a strap resistor or a part that is not fitted? Then it carries
        no signal, and neither a gap under it nor a layer change on it matters."""
        return id(track) in self._quiet_of(track.net)[0]

    def is_quiet_pad(self, pad) -> bool:
        return id(pad) in self._quiet_of(pad.net)[1]

    def ties(self, a_nets: set[str], b_nets: set[str]) -> list:
        """Parts that join a net of ``a_nets`` to one of ``b_nets`` at DC on purpose: 0R, net ties, closed jumpers."""
        return [b for b in self.bridges if set(b.nets) & a_nets and set(b.nets) & b_nets]

    # ---- isolation: nothing is added across a barrier, or towards it ----------------------------

    def split(self, *net_sets) -> bool:
        """Do these nets lie in circuits with no conductive path between them?"""
        return self.isolation.crosses([n for s in net_sets for n in s])

    def barrier_gap(self) -> float:
        """The smallest distance between copper of two domains on one layer, as the board is now."""
        from .barrier import smallest_gap

        return smallest_gap(self)

    def barrier(self, net: str):
        """Where no copper of ``net`` may be added, see ``barrier.wall``. Empty without isolation."""
        from .barrier import wall

        return wall(self, net)

    def barrier_note(self) -> str:
        names = [" / ".join(self.name(n) for n in r) or "an unnamed circuit" for r in self.isolation.returns]
        return (f"Possible isolation between {' and '.join(names[:3])}. Fixes that would add copper, vias or capacitors towards it are withheld: "
                "please check whether these circuits are meant to be isolated")

    def other_pours(self, layer: str) -> list:
        """[(net, area)]: pours on ``layer``'s reference planes that may or may not carry return current
        (``unknown_pours`` says why). They are neither a plane nor a gap."""
        if layer not in self._other_cache:
            out = []
            for l in self.reference_planes(layer):
                for n in sorted({z.net for z in self.board.zones if z.net and not z.keepout and z.fills.get(l)}):
                    if n in self.unknown_pours:
                        g = self.closed(l, frozenset({n}))
                        if g.area >= OTHER_POUR_MIN_MM2:
                            out.append((n, g))
            self._other_cache[layer] = out
        return self._other_cache[layer]

    def reference_change(self, net: str, step: float = 0.25, reported=None):
        """Does ``net`` run over two different reference nets (e.g. GND then 5V) with no net
        common to both? Returns {pair: (nets a, nets b), lengths: {ref net: mm}, at: [x, y]} or None.
        Its return current must then jump between planes, which it can only do through a
        capacitor: a reference change, even where no gap is crossed. Changes along one layer come
        first; one between two layers has ``layer`` None. ``reported(a, b, at, layer)`` says a change
        is already covered by the layer-change check; the next one is then returned."""
        tracks = self.tracks_by_net.get(net, [])
        if len({rn for l in {t.layer for t in tracks} for rn, _ in self.reference_nets_under(l)}) < 2:
            return None  # nothing it could change to
        common = None  # the reference nets that lie under all of it
        for t in tracks:
            here = {rn for rn, g in self.reference_nets_under(t.layer) if (common is None or rn in common) and g.contains_properly(t.line)}
            common = here
            if not here:
                break
        if common:
            return None
        samples = []  # (frozenset of ref nets under the sample, length it stands for, xy, layer)
        for t in tracks:
            ln = t.line
            n = max(2, int(ln.length / step) + 1)
            pts = shapely.line_interpolate_point(ln, np.arange(n) / (n - 1), normalized=True)
            xs, ys = shapely.get_x(pts), shapely.get_y(pts)
            under = [set() for _ in range(n)]
            for rn, g in self.reference_nets_under(t.layer):
                hit = shapely.contains_xy(g, xs, ys)
                for i in np.nonzero(hit)[0]:
                    under[i].add(rn)
            seg = ln.length / n
            at = list(zip(xs.tolist(), ys.tolist()))
            samples += [(frozenset(u), seg, at[i], t.layer) for i, u in enumerate(under) if u]
        pairs = []  # (layer or None, length over the shorter one, a, b), a the longer one
        for lay in [*sorted({s[3] for s in samples}), None]:
            lengths: dict[frozenset, float] = {}
            for u, l, _, sl in samples:
                if lay is None or sl == lay:
                    lengths[u] = lengths.get(u, 0.0) + l
            big = sorted((u for u, l in lengths.items() if l >= REF_CHANGE_MIN_MM), key=lambda u: -lengths[u])
            known = {frozenset((a, b)) for _, _, a, b in pairs}
            pairs += [(lay, lengths[b], a, b) for i, a in enumerate(big) for b in big[i + 1:]
                      if not a & b and (lay or frozenset((a, b)) not in known)]
        for lay, _, a, b in sorted(pairs, key=lambda p: (p[0] is None, -p[1])):
            # where it changes: the first b-sample nearest any a-sample
            a_pts = [xy for u, _, xy, sl in samples if u == a and lay in (None, sl)]
            b_pts = [xy for u, _, xy, sl in samples if u == b and lay in (None, sl)]
            at = min(b_pts, key=lambda q: min(math.dist(q, p) for p in a_pts[:: max(1, len(a_pts) // 200)]))
            if reported is None or not reported(a, b, at, lay):
                break
        else:
            return None
        per_net: dict[str, float] = {}  # exact length over each reference net
        for t in self.tracks_by_net.get(net, []):
            if lay not in (None, t.layer):
                continue
            for rn, g in self.reference_nets_under(t.layer):
                lg = 0.0 if not g.intersects(t.line) else t.line.length if g.covers(t.line) else t.line.intersection(g).length
                if lg > 0:
                    per_net[rn] = per_net.get(rn, 0.0) + lg
        return {"pair": (sorted(a), sorted(b)), "lengths": per_net, "at": [at[0], at[1]], "layer": lay}

    def name(self, net: str) -> str:
        """Readable net name; auto names like Net-(C62-Pad2) become the IC pin they reach."""
        if net in self._names:
            return self._names[net]
        n = short_name(net)
        m = re.match(r"^Net-\(([A-Za-z]+\d+)-([^)]+)\)$", net.replace("{slash}", "/"))
        if n and m and m.group(1)[:1] != "U":
            # Net-(D3-K) names a diode pin; "K" alone says nothing. Prefer the IC pin it reaches, else D3.K.
            ic = [p for p in self.pads_by_net.get(net, []) if p.pinfunction and p.footprint[:1] == "U"]
            n = f"{ic[0].footprint}.{ic[0].pinfunction}" if ic else f"{m.group(1)}.{m.group(2)}"
        if not n or n.startswith("Pad"):
            ic = [p for p in self.pads_by_net.get(net, []) if p.pinfunction and p.footprint[:1] == "U"]
            if ic:
                n = f"{ic[0].footprint}.{ic[0].pinfunction}"
            else:
                m = re.match(r"^Net-\((\w+)-Pad(\w+)\)$", net)
                n = f"{m.group(1)} pad {m.group(2)}" if m else net
        if self._same_name is None:
            leaf = [short_name(x) for x in {t.net for t in self.board.tracks} | {p.net for p in self.board.pads} if x.count("/") > 1]
            self._same_name = {x for x in leaf if leaf.count(x) > 1}
        if n in self._same_name and net.count("/") > 1:
            n = f"{net.rsplit('/', 2)[-2]}/{n}"  # the same name on several sheets: say which
        self._names[net] = n
        return n

    def height_to_ref(self, layer: str) -> float | None:
        gaps = self.stackup.gaps.get(layer, {})
        refs = [l for l in reference_layers(self.board, layer) if self.planes.get(l) and self.planes[l].is_plane]
        hs = [gaps[l] for l in refs if l in gaps]
        return min(hs) if hs else (min(gaps.values()) if gaps else None)

    def own_clearance_zone(self, net: str, extra: float = 0.5):
        """Antipad areas around a net's own vias and through-hole pads (ignored as gaps)."""
        parts = [Point(v.at).buffer(v.size / 2 + extra, quad_segs=6) for v in self.vias_by_net.get(net, [])]
        parts += [p.poly.buffer(extra, quad_segs=4) for p in self.pads_by_net.get(net, []) if p.kind == "thru_hole"]
        return unary_union(parts) if parts else Polygon()

    def nearest_return_via(self, at: tuple[float, float]):
        if self.return_via_tree is None:
            return None, math.inf
        idx = self.return_via_tree.nearest(Point(at))
        p = self.return_via_pts[int(idx)]
        return p, math.dist(p, at)

    def joining_via(self, at: tuple[float, float], nets: set[str], sides: list[tuple[set, set]], skip: set[str] = frozenset()):
        """The nearest via or plated pad of ``nets`` that joins the planes on both sides of a layer
        change: (point, straight-line distance), or (None, inf). Each side is (planes, layers):
        ``planes`` is {(layer, net)} carrying the return there, and the via must touch its own net's
        copper on one of them. With no plane on a side, reaching one of ``layers`` is enough. Vias whose
        uuid is in ``skip`` (moved elsewhere) do not count."""
        if self._joiners is None:
            self._joiners = [(v.at, v.net, frozenset(via_layers(self.board, v)), Point(v.at).buffer(v.size / 2 + 0.01), v.uuid)
                             for v in self.board.vias if v.net in self.return_nets]
            self._joiners += [(p.at, p.net, frozenset(self.board.copper_layers), p.poly.buffer(0.01), p.uuid)
                              for p in self.board.pads if p.net in self.return_nets and p.kind == "thru_hole"]
            self._touch: dict[tuple, bool] = {}

        def touches(i, layer):
            if (i, layer) not in self._touch:
                self._touch[(i, layer)] = self.fill(layer, frozenset({self._joiners[i][1]})).intersects(self._joiners[i][3])
            return self._touch[(i, layer)]

        near = sorted((math.dist(j[0], at), i) for i, j in enumerate(self._joiners) if j[1] in nets)
        for d, i in near:
            p, net, span, _, uid = self._joiners[i]
            if uid in skip:
                continue
            if all(any(l in span and n == net and touches(i, l) for l, n in planes) if planes else span & layers
                   for planes, layers in sides):
                return p, d
        return None, math.inf


# ---- ranking ---------------------------------------------------------------------


ENCLOSURE_WEIGHT = {
    # in a metal box the board itself is shielded and cables are the escape route
    "metal": {"connector": 1.2, "default": 0.85},
}


RETURN_PATH = {"return_gap": "return path", "return_via": "return path"}  # two signs of one fault: the net's return path

# Limits for a place in the main list. Evidence: grades of 240 findings on 54 boards (runs 1 and 2).
GAP_OPENING_MM = 3.0  # own choice, measured on the grades: longest opening below it, 0 of 13 worth acting on
PIN_TO_INDUCTOR_MM = 10.0  # own choice, two graded cases (both about 35 mm)
CLAMP_VIA_MM = 5.0  # own choice, two graded cases (5.5 and 8.6 mm); all at 4.1 mm or less were minor

# Order of the main list (own choice, from the owner's priority: switching loops matter most)
BROKEN, ISOLATION, SUPPLY_LOOP, RETURN_PATH_GROUP, DECOUPLING, REST = -2, -1, 0, 1, 2, 3


def _main_group(f: Finding) -> tuple[int | None, str]:
    """(group in the main list, why), or (None, why it is only a note). Which types may enter is measured on
    the grades; the finding itself is true either way."""
    x = f.extra
    if f.check == "open_net" and x.get("two_rails"):
        return None, "every part is fed: only the name is wrong"
    if f.check == "open_net":  # joins.py: the board does not work, whatever else is good about it
        return BROKEN, "a pad that has to carry heat and maybe ground hangs on nothing" if x.get("bare_pad") else "a connection of the schematic is missing on the board"
    if f.check == "labels":  # printed.py
        return BROKEN, "wired up by its legend, the board gets its supplies the wrong way round"
    if f.check == "spacing" and x.get("nameless"):
        return None, "a trace drawn to a pin without a net is mostly meant so; only the schematic does not know it"
    if f.check == "spacing":
        if x.get("own_rule"):
            return None, "the whole board is drawn to this gap: a question to your fab, not a slip"
        return BROKEN, "two nets touch" if f.key == "#touch" else "two nets are closer than most fabs can make"
    if f.check == "isolation":  # barrier.py; it comes first, as the other fixes are held back near the gap
        close = x.get("barrier", {})
        if close.get("worth") and close.get("sure"):
            return ISOLATION, "two circuits come much closer than the part that separates them; a question, not a fault"
        if close.get("may_join"):
            return None, "a relay or switch may join these circuits, so whether they are separate at all is a question"
        return None, "the copper keeps about the distance of the part that separates the circuits" if close.get("sure") else "only the wiring suggests that these circuits are isolated"
    if f.check == "hot_loop":
        kind = x.get("loop") or ("capacitor" if f.metric_name.startswith("pin to") else "estimate")
        return {"capacitor": (SUPPLY_LOOP, "a switching stage without a capacitor close by"),
                "confirmed": (SUPPLY_LOOP, "a switching loop you confirmed"),
                "question": (SUPPLY_LOOP, "a question about your longest switching loop, not a fault"),
                "note": (None, "a loop that is not worth a change by itself")}.get(kind, (REST, "a switching loop the tool guessed; confirm it"))
    if f.check == "return_gap":
        if f.key == "#plane":
            if x.get("minor"):
                return None, x["minor"]
            return RETURN_PATH_GROUP, "a missing plane under fast traces"
        if f.key.startswith("#slot:"):  # slots.py
            kinds = {"clock": "clock", "switching": "switching net", "cable": "line that leads to a cable"}
            over = " and a ".join(kinds[k] for k in x.get("serious", []))
            if not over:
                return None, "no clock, switching or cable net crosses this slot"
            # it takes the place of gap entries and adds none: under GAP_OPENING_MM a crossing was not worth a change so far
            return (RETURN_PATH_GROUP, f"a track that cuts the ground under a {over}") if x.get("replaces") else (None, f"every opening it makes is under {GAP_OPENING_MM:g} mm")
        if f.key.startswith("#split:"):  # split_planes.py
            return RETURN_PATH_GROUP, "fast lines laid across a split supply layer"
        if f.key.startswith("#"):
            return None, "a question about a pour, not a fault"
        if x.get("returns_in"):
            return None, x["returns_in"]
        if x.get("minor"):  # line_weight.py: a true gap that is not worth a change, and why
            return None, x["minor"]
        change = x.get("reference_change") or {}
        opening = x.get("longest_mm", f.metric_value)
        # a supply plane usually has capacitors to ground somewhere; two separate grounds may have no joint at all
        # (background). Measured on the grades: a small opening between a supply and another plane, 0 of 5 worth acting on
        apart = change and not change.get("bridged_by") and (change.get("grounds") or x.get("known_cable"))
        if opening < GAP_OPENING_MM and not apart:
            return None, f"its longest opening is {opening:.1f} mm; under {GAP_OPENING_MM:g} mm none was worth a change so far"
        line = x.get("line")
        return (RETURN_PATH_GROUP, f"a gap under a {line}") if line else (REST, "a gap in the return path")
    if f.check == "edge_decap" and f.key.startswith("decap:"):
        if x.get("quiet"):  # checks.py: the part draws too little fast current for this to matter
            return None, x["quiet"]
        return DECOUPLING, "a supply pin without a capacitor close by"
    if f.check == "connector" and x.get("exposed"):
        return REST, x["exposed"]
    if f.check == "switch_node" and x.get("pin_to_inductor_mm", 0.0) > PIN_TO_INDUCTOR_MM:
        return REST, f"the inductor is more than {PIN_TO_INDUCTOR_MM:g} mm from the switch pin"
    if f.check == "via_current":
        return REST, "switching current that has to pass " + ("one via" if f.metric_value == 1 else "fewer vias than its own track asks for")
    if f.check == "io_ground" and x.get("clamp") and f.metric_value > CLAMP_VIA_MM:
        return REST, f"a clamp more than {CLAMP_VIA_MM:g} mm from a ground via"
    return None, {
        "return_via": "layer changes are rarely worth a board change by themselves",
        "switch_node": "the area alone is rarely worth a change; it also carries heat away",
        "edge_decap": "runs near an edge are rarely worth a change by themselves",
        "io_ground": "the ground via is close enough that moving it is rarely worth it",
        "stitching": "more stitching is good practice, but was never worth a change by itself so far",
        "connector": "not a line known to need protection or a filter on a cable",
    }.get(f.check, "minor")


_POLARITY = re.compile(r"[PNM+-](?=(?:_?\d+)?$)", re.I)
_PHASE = re.compile(r"(?:(?<![A-Z])|(?<=[a-z])|(?<=OUT)|(?<=SW)|(?<=SH)|(?<=O[AB])|(?<=PHASE))(?:[A-CU-Z]|\d+)$")


def fault_key(f: Finding) -> tuple[str, ...]:
    """What a finding is about, the same for: the halves of a pair, the phases of one bridge, copies of a
    block (sheets /ESC1/, /ESC2/ or /Bridge A/, /Bridge B/), a gap and a layer change of one net, and chips on one supply net
    without any capacitor. It does not depend on which of them are present."""
    if f.extra.get("same_fault"):  # loops.py: the phases of one bridge on one supply, over the same limit
        return f.check, f.extra["same_fault"]
    if f.key.startswith("decap:"):
        _, ref, net = f.key.split(":", 2)
        return ("decap", net) if f.metric_value >= 99.0 else ("decap", ref, net)
    part, key = "", f.key.removeprefix("edge:")
    if f.check == "connector":
        part, _, key = key.partition(":")
    net = next((n for n in f.nets if key == n or key.startswith(n + "#")), None)
    if net is None:
        return f.check, f.key
    sheet, _, leaf = net.rpartition("/")
    leaf = re.sub(r"-Pad\w+(?=\)$)", "", leaf)
    auto = leaf.startswith("Net-(")
    leaf = _POLARITY.sub("±", leaf.rstrip(")") if auto else leaf)
    if f.aggressor >= 1.0:  # a switching net
        leaf = _PHASE.sub("#", leaf)
    return RETURN_PATH.get(f.check, f.check), part, re.sub(r"\d+|\b[A-Za-z]\b", "#", sheet), leaf


SAME_PLACE_MM = 5.0  # own choice: gaps of lines that differ only in a number are one fault this close to the worst of them


def _bundles(findings: list[Finding]) -> dict[int, tuple]:
    """{id(finding): key} for gap findings: lines that differ only in a number (ENET_TRD0 to TRD3) and have their gaps
    at one place are one fault. Every gap gets a key, so that it stays the same when others disappear."""
    rows: dict[tuple, list[Finding]] = {}
    for f in findings:
        if f.check == "return_gap" and f.nets and f.key == f.nets[0]:
            name = re.sub(r"\d+", "#", re.sub(r"[PNM+-](?=(?:_?\d+)?(?:-Pad\w+)?\)?$)", "±", f.key, flags=re.I))
            c = f.extra.get("reference_change")
            rows.setdefault((name, tuple(sorted((c["from"], c["to"]))) if c else (), f.aggressor), []).append(f)

    def spots(f: Finding) -> dict:
        out: dict = {}
        for s in f.shapes:
            if s.style == "problem" and s.type in ("line", "circle"):
                out.setdefault(s.layer, []).append(LineString(s.coords) if s.type == "line" else Point(s.coords))
        return {l: unary_union(g) for l, g in out.items()}

    out = {}
    for key, fs in rows.items():
        left = sorted(fs, key=lambda f: (-f.metric_value, f.key))
        at = {id(f): spots(f) for f in left} if len(left) > 1 else {}
        groups = []
        while left:
            worst, *left = left
            near = [f for f in left if any(at[id(worst)][l].distance(g) <= SAME_PLACE_MM for l, g in at[id(f)].items() if l in at[id(worst)])]
            left = [f for f in left if all(f is not n for n in near)]
            groups.append([worst, *near])
        for i, g in enumerate(sorted(groups, key=lambda g: min(f.key for f in g))):
            out |= {id(f): ("gaps", key[0], *key[1], str(i)) for f in g}
    return out


# Own choice, set on 15 graded questions: with less of its length outside the parts, a loop is about as short as its parts allow
ASK_OUTSIDE_MM = 16.0
WORST_OUTSIDE_MM = 32.0  # own choice, twice the above, see ``_worst_loop``
HOLE_REACH_MM = 10.0  # own choice: one opening can span the board; nets that cross it this close to the worst one share the fix


def _holes(findings: list[Finding], bundles: dict[int, tuple]) -> dict[int, tuple]:
    """{id(finding): key} for gaps that would each take a place and lie in the same opening of the same plane
    (``extra["hole"]``, slots.py), close together."""
    rows: dict[str, list[Finding]] = {}
    for f in findings:
        if (h := f.extra.get("hole")) and _main_group(f)[0] is not None:
            rows.setdefault(h["id"], []).append(f)
    out = {}
    for hole, fs in rows.items():
        left = sorted(fs, key=lambda f: (-f.score, -f.metric_value, f.key))
        lines = {id(f): LineString(f.extra["hole"]["line"]) for f in left}
        while left:
            worst, *left = left
            near = [f for f in left if lines[id(f)].distance(lines[id(worst)]) <= HOLE_REACH_MM]
            left = [f for f in left if all(f is not n for n in near)]
            if min(len({fault_key(f) for f in [worst, *near]}), len({bundles.get(id(f)) for f in [worst, *near]})) > 1:  # a pair or a bundle is one fault already, under its own id
                out |= {id(f): ("hole", hole, min(g.key for g in [worst, *near])) for f in [worst, *near]}
    return out


def _port(f: Finding) -> tuple[str, ...] | None:
    """The connector an unprotected line leaves on, and the kind of line: one bare connector is one fault and one part or
    row of parts cures it. USB data, speaker outputs and analog lines need different parts, so they stay apart. The
    check may name the role in ``extra["role"]``; without it the kind is read off how the check weighs the line."""
    if f.check != "connector" or f.metric_name != "filter parts on net":
        return None
    role = f.extra.get("role") or ("switch_node" if f.aggressor >= 1.0 else "analog" if f.severity < 0.5 else "fast_digital")
    kind = {"clock": "data", "fast_digital": "data"}.get(role, role)
    return "port", f.key.partition(":")[0], kind


def _links(findings: list[Finding], idle: set[str] = frozenset()) -> dict[int, list[tuple]]:
    """{id(finding): keys of the larger faults it is part of}: gaps of one bundle at one place, the lines of one bare
    connector, and the gaps one track makes by cutting the ground."""
    bundles = _bundles(findings)
    out = {i: [k] for i, k in bundles.items()}
    for i, k in _holes(findings, bundles).items():
        out.setdefault(i, []).append(k)
    for f in findings:
        if port := _port(f):
            out.setdefault(id(f), []).append(port)
    for cut in (f for f in findings if f.key.startswith(("#slot:", "#split:"))):
        key, covers, serious = ("cut", cut.key), set(cut.extra.get("covers", [])), _main_group(cut)[0] is not None and cut.id not in idle
        out[id(cut)] = [key]
        for f in findings:
            # a slot that is only a note does not take a gap out of the main list
            if f.check == "return_gap" and f.key in covers and (serious or _main_group(f)[0] is None):
                out.setdefault(id(f), []).append(key)
    return out


_LARGER = ("cut", "port", "hole", "gaps")  # which key names a fault that several of these make up


def _about(f: Finding) -> str:
    if f.check == "hot_loop":
        return f.key
    return f.subject or (short_name(f.nets[0]) if f.nets else "") or (f.refs[0] if f.refs else f.key)


def _merge(key: tuple, fs: list[Finding], groups: dict[int, int | None]) -> Finding:
    """One fault takes one place. The finding with the worst number stands for the others and names them; all
    keep their own ids, numbers and fixes. ``group["id"]`` stays the same whichever members remain."""
    order = lambda f: (REST + 1 if groups[id(f)] is None else groups[id(f)], -f.score, f.id)  # noqa: E731
    best = min(fs, key=order)
    alike = [f for f in fs if f.check == best.check and groups[id(f)] == groups[id(best)] and f.metric_name.split(" (")[0] == best.metric_name.split(" (")[0]]
    lead = next((f for f in fs if f.key.startswith(("#slot:", "#split:")) and groups[id(f)] == groups[id(best)]), None) or max(alike, key=lambda f: (f.score, f.metric_value, f.id) if key[0] == "hole" else (f.metric_value, f.score, f.id))
    rest = sorted((f for f in fs if f is not lead), key=order)

    def number(f: Finding) -> str:
        if not f.metric_unit:
            return ""
        return "none" if f.metric_value >= 99.0 and f.metric_unit == "mm" else f"{f.metric_value:.4g} {f.metric_unit}"

    also = ", ".join(_about(f) + (f": {n}" if (n := number(f)) else "") + (f" ({f.metric_name})" if f.check != lead.check else "") for f in rest)
    others = dict.fromkeys(_about(f) + (f": {number(f)}" if f.check == lead.check and number(f) else "") for f in rest if _about(f) != _about(lead))
    others = [n for n in others if ":" in n or not any(m.startswith(n + ":") for m in others)]  # with its number, if it has one
    more = f" and {len(others) - 4} more" if key[0] == "hole" and len(others) > 5 else ""
    title = lead.title + (f" (also {', '.join(others[:4] if more else others)}{more})" if others else "")
    if lead.key.startswith(("#slot:", "#split:")):
        near = [o for f, o in ((f, _about(f)) for f in rest) if f.nets and f.nets[0] not in lead.nets]
        near = list(dict.fromkeys(near))  # over the same opening, beside the slot; the others are named already
        title = lead.title + (f" (also {', '.join(near[:4])}{f' and {len(near) - 4} more' if len(near) > 4 else ''})" if near else "")
    elif key[0] == "port" and len(names := sorted({_about(f) for f in fs if _port(f)})) > 2:
        title = f"{len(names)} lines leave the board on {key[1]} with no filter or protection part: {', '.join(names[:4])}" + (f" and {len(names) - 4} more" if len(names) > 4 else "")
    lead.group = {
        "id": hashlib.sha1("|".join(["group", *key]).encode()).hexdigest()[:12],
        "title": title,
        "note": f"The same fault: {also}. One look at the layout covers all {len(fs)}." if rest else "",
        "members": [{"id": f.id, "name": _about(f), "title": f.title, "metric_name": f.metric_name, "metric_value": f.metric_value,
                     "metric_unit": f.metric_unit} for f in [lead, *rest]],
    }
    for f in rest:
        f.merged_into, f.folded = lead.id, True
        f.group = {"id": lead.group["id"]}
        f.rank_note += f"; folded: the same problem as \"{lead.title}\""
    return lead


def rank(findings: list[Finding], enclosure: str = "unknown") -> list[Finding]:
    """Score the findings, merge those about one fault, and split them into a main list of at most
    MAIN_MAX, by group and then score, and notes. Sorts ``findings`` into that order; removes nothing.
    A slot (slots.py) gets a place only by taking over one that a gap it explains would have had, so it never adds one."""
    cuts = {f.id for f in findings if f.key.startswith("#slot:")}
    if not cuts:
        return _rank(findings, enclosure)
    _rank([f for f in findings if f.id not in cuts], enclosure)
    had = [f for f in findings if f.id not in cuts and f.list == "main" and not f.merged_into]
    _rank(findings, enclosure)
    idle = cuts - {f.merged_into for f in had}
    return _rank(findings, enclosure, idle) if idle else findings


def _worst_loop(f: Finding) -> bool:
    """May the question about this loop take the place of a finding with a clear fix? Only if the loop is bad in itself: the
    area it encloses is over the limit, or a very long way of it lies outside the parts."""
    return (f.extra.get("reported") or {}).get("unit") == "mm²" or (f.extra.get("outside") or 0.0) >= WORST_OUTSIDE_MM


def _rank(findings: list[Finding], enclosure: str, idle: set[str] = frozenset()) -> list[Finding]:
    """``idle``: ids of slots that stay notes, because they take no place over."""
    adj = ENCLOSURE_WEIGHT.get(enclosure, {})
    groups: dict[int, int | None] = {}
    faults: dict[tuple, list[Finding]] = {}
    for f in findings:
        meta = CHECKS[f.check]
        enc = adj.get(f.check, adj.get("default", 1.0))
        agg = 0.4 + 0.6 * AGGRESSOR_WEIGHT.get("other", 0.3) if f.aggressor is None else 0.4 + 0.6 * f.aggressor
        conf = 0.5 + 0.5 * f.confidence
        f.score = round(meta["weight"] * f.severity * agg * conf * enc, 4)
        f.rank_note = (
            f"check #{meta['rank']} (weight {meta['weight']:.2f}) x severity {f.severity:.2f} "
            f"x aggressor {agg:.2f} x confidence {conf:.2f}" + (f" x {enclosure} enclosure {enc:.2f}" if enc != 1.0 else "")
        )
        f.folded, f.merged_into, f.group, f.entry = False, None, {}, {}
        groups[id(f)], f.list_reason = _main_group(f)
        if f.id in idle and groups[id(f)] is not None:
            groups[id(f)], f.list_reason = None, "the nets that cross it keep their own entries, or rank too low for the main list"
        faults.setdefault(fault_key(f), []).append(f)
    asked = sorted((f for f in findings if f.check == "hot_loop" and f.extra.get("loop") == "question"), key=lambda f: (-f.score, f.id))
    for i, f in enumerate(asked):
        out = f.extra.get("outside")
        if i:
            groups[id(f)], f.list_reason = None, "one loop is asked about at a time"
        elif out is not None and out < ASK_OUTSIDE_MM and not f.extra.get("reported"):  # "reported": it stands for a loop over a limit
            groups[id(f)], f.list_reason = None, f"only {out:.0f} mm of its {f.extra['length']:.0f} mm lie outside the parts, so it is short for its parts; you can still check it on the loop screen"
    links = _links(findings, idle)
    joined: dict[tuple, tuple] = {}  # key of a fault -> key of the one it is part of

    def top(k: tuple) -> tuple:
        while joined.get(k, k) != k:
            k = joined[k]
        return k

    order = lambda k: (_LARGER.index(k[0]) if k[0] in _LARGER else len(_LARGER), k)  # noqa: E731
    for key, fs in faults.items():
        for b in sorted({k for f in fs for k in links.get(id(f), [])}, key=order):
            if top(key) != top(b):
                joined[max(top(key), top(b), key=order)] = min(top(key), top(b), key=order)
    whole: dict[tuple, list[Finding]] = {}
    for key, fs in faults.items():
        whole.setdefault(top(key), []).extend(fs)
    leads = [_merge(key, fs, groups) for key, fs in whole.items()]
    leads.sort(key=lambda f: (groups[id(f)] is None, groups[id(f)] or 0, -f.score, f.id))
    entries = at_connector.group(leads)
    head = lambda f: entries.get(id(f), [f])[0]  # noqa: E731
    main = [f for f in leads if groups[id(f)] is not None and head(f) is f]
    if ask := next((f for f in main[:MAIN_MAX] if f.check == "hot_loop" and f.extra.get("loop") == "question"), None):
        out = main[MAIN_MAX:MAIN_MAX + 1]
        if out and not out[0].extra.get("fix_waits_for") and not _worst_loop(ask):
            groups[id(ask)], ask.list_reason = None, "a question about a loop takes no place that a finding with a clear fix needs; you can still check it on the loop screen"
            main.remove(ask)
            leads.sort(key=lambda f: (groups[id(f)] is None, groups[id(f)] or 0, -f.score, f.id))
    first = {id(f) for f in main[:MAIN_MAX]}
    for f in leads:
        f.list = "main" if id(head(f)) in first else "notes"
        f.folded = f.list != "main" or head(f) is not f
        if f.list != "main" and groups[id(f)] is not None:
            f.list_reason = f"{f.list_reason}; {MAIN_MAX} others rank higher"
        elif f.list == "main" and groups[id(f)] is None:
            f.list_reason = f"it stands with a more important one at {at_connector.connector_of(f)}; alone it would be a note: {f.list_reason}"
    by_id = {f.id: f for f in leads}
    for f in findings:
        if f.merged_into:
            f.list, f.list_reason = by_id[f.merged_into].list, f"the same fault as \"{by_id[f.merged_into].title}\""
    for fs in {id(fs): fs for fs in entries.values()}.values():
        at_connector.mark(fs, lambda f: [f, *(m for m in findings if m.merged_into == f.id)])
    at = {f.id: i for i, f in enumerate(leads)}
    five = {id(f) for f in [f for f in leads if groups[id(f)] is not None][:MAIN_MAX]}  # without entries
    alone = lambda f: (id(by_id[f.merged_into or f.id]) not in five, f.merged_into is not None, at[f.merged_into or f.id], -f.score, f.id)  # noqa: E731
    for i, f in enumerate(sorted(findings, key=alone)):
        f.turn = i
    findings.sort(key=lambda f: (f.list != "main", f.merged_into is not None, at[head(by_id[f.merged_into or f.id]).id], at[f.merged_into or f.id], -f.score, f.id))
    for i, f in enumerate(findings):
        f.place = i
    return findings


EMPTY_MAIN = "Nothing worth changing found by these checks"


def list_summary(findings: list[dict], checks: list[dict]) -> dict:
    """What the view needs around the two lists. ``findings``: dicts as ``analyse`` returns them;
    ``checks``: the rows of ``coverage``. With an empty main list ``empty`` holds the sentence to show and what
    was not checked, always together: an empty list approves nothing."""
    rows = at_connector.heads(findings)
    main, notes = ([f for f in rows if f["list"] == k] for k in ("main", "notes"))
    by_type: dict[str, dict] = {}
    for f in notes:
        t = at_connector.TYPE if len(at_connector.parts(findings, f)) > 1 else "decap" if f["key"].startswith("decap:") else "edge" if f["check"] == "edge_decap" else f["check"]
        title = {"decap": "Decoupling", "edge": "Runs near an edge", at_connector.TYPE: at_connector.TYPE_TITLE}.get(t, f["check_title"])
        by_type.setdefault(t, {"type": t, "title": title, "count": 0, "ids": []})
        by_type[t]["count"] += 1
        by_type[t]["ids"].append(f["id"])
    skipped = [{"check": c["check"], "name": c["name"], "status": c["status"], "why": c["why"]} for c in checks if c["status"] != "ran"]
    waived = sum(f["decision"] == "waived" for f in findings)
    empty = None
    if not main:
        empty = {"text": EMPTY_MAIN, "not_checked": skipped, "waived": waived,
                 "caveat": "This is not an approval. The checks see the layout only: not the schematic's choices, the cables, the enclosure or the firmware."}
    return {"main": [f["id"] for f in main], "main_max": MAIN_MAX,
            "notes": {"count": len(notes), "by_type": sorted(by_type.values(), key=lambda t: -t["count"])},
            "not_checked": skipped, "empty": empty}


def saturate(x: float, scale: float) -> float:
    """0 at 0, 0.63 at ``scale``, approaching 1."""
    return 1 - math.exp(-max(0.0, x) / scale) if scale > 0 else 1.0


def multiline(lines: list[LineString]):
    return MultiLineString([list(l.coords) for l in lines if l.length > 0]) if lines else MultiLineString()
