"""Release 5: human-in-the-loop moves.

You drag a trace or a plane edge. The planner snaps the drop to the nearest legal shape and shows it
as a before/after diff for you to approve. Nothing is written until you write the approved moves,
and that goes through the same KiCad DRC gate, restore point and roll back as the fix batch.

What a move may do, and what it never does:

- **Trace move**: a straight segment shifts sideways. An end shared with exactly one other segment
  drags that segment along (it stretches). An end on a pad, a via or a junction stays put and the
  trace leaves it with a 45° jog. Every end stays attached to exactly what it was attached to, the
  new copper keeps from every other net what the board, both net classes and the zone ask for (a
  trace that is already closer may stay or move away, not come closer), stays off bare holes and
  out of areas that allow no traces, and touches no same-net item it did not touch before: the
  connections (the topology) never change. Another net's pour gives way, as
  KiCad's refill would: its fill is cut back by the pour's clearance around the moved copper, but
  never so that two pads or vias the fill joined come apart or one loses its copper.
- **Plane edge**: one edge of a zone outline is pulled back, inward only. Every pad and via of the
  zone's net keeps all the copper that covered it, and the fill stays in one piece per island and
  joined to every pour of its net that it touched.

What a move leaves of a pour is measured (``with_widths``): where a way through it gets narrower, the
move says so with both numbers. It is your move, so it is not refused for that.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import math
import re
from dataclasses import asdict, dataclass, field

import numpy as np
import shapely
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from . import barrier
from .board import Track, via_layers
from .findings import Context
from .coppers import kept
from .fixes import CUT_APART_MM, REACH_MAX_MM, RETURN_VIA_MM, NewVia, Placer, ZoneEdit, _ring_points, _zone_terminals, keyhole, tracks_key
from .pour_room import AROUND_MM, Room, edge_narrowed, narrowed, parted
from .roles import PLANE_GAP_ROLES
from .way_width import polygons

SNAP_STEP = 0.025  # mm between snap candidates
PUSH_REACH_WIDTHS = 10  # pushing fades out by this many widths of the dragged trace
TOUCH_MM = 0.01  # pours of one net this near each other are one piece of copper
ORPHAN_MAX_MM2 = 1.0  # own choice: a cut may strand a sliver of pour, not a piece that serves as a plane
PUSH_MAX_TRACES = 12
PUSH_PARALLEL_DEG = 30  # only traces within this angle of the dragged one are pushed; others stay obstacles
SNAP_RANGE = 1.0  # mm beyond the requested offset the snap may look
END_TOL = 1e-3


@dataclass
class SegEdit:
    uuid: str
    start: tuple[float, float]
    end: tuple[float, float]


@dataclass
class NewSeg:
    start: tuple[float, float]
    end: tuple[float, float]
    width: float
    layer: str
    net: str
    tag: str  # makes the uuid unique per move

    @property
    def uuid(self) -> str:
        h = hashlib.sha1(f"emc-advisor-move:{self.tag}:{self.start}:{self.end}".encode()).hexdigest()
        return f"{h[:8]}-{h[8:12]}-4{h[13:16]}-a{h[17:20]}-{h[20:32]}"


@dataclass
class FillCut:
    """Another net's pour fill, cut back around a moved trace (KiCad would do the same on refill)."""

    zone_uuid: str
    layer: str
    net: str
    rings: list  # exterior rings of the cut shape (the merge subtracts it)
    area: float  # mm² of fill removed
    removed: list = field(default_factory=list)  # exterior rings of the fill that goes, for the preview

    def geom(self):
        shapes = [Polygon(r) for r in self.rings if len(r) >= 4]  # rounded to the file's grid, a ring may touch or cross itself: then it cannot be joined as it is
        return unary_union([s if s.is_valid else shapely.make_valid(s) for s in shapes]).buffer(0)


@dataclass
class Move:
    id: str
    kind: str  # track | zone | via
    layer: str
    net: str
    requested: float
    offset: float
    note: str
    before: list  # polylines (track) or one ring (zone), for the diff
    after: list
    width: float = 0.0
    seg_edits: list[SegEdit] = field(default_factory=list)
    new_segs: list[NewSeg] = field(default_factory=list)
    zone: ZoneEdit | None = None
    fill_cuts: list[FillCut] = field(default_factory=list)
    steps: int = 1  # drags folded into this proposal
    before_w: list = field(default_factory=list)  # width of each ``before`` line (pushed traces differ)
    after_w: list = field(default_factory=list)
    # return-path effect: [{net, name, layer, role, warned, before, after}] in mm of trace over a gap,
    # and the stretches over a gap afterwards (for the drawing)
    plane: list = field(default_factory=list)
    plane_gaps: list = field(default_factory=list)
    # via moves: the via, where it was and where it goes, and a ground via placed for it
    via_uuid: str = ""
    via_from: tuple | None = None
    via_to: tuple | None = None
    via_size: float = 0.0
    via_drill: float = 0.0
    new_vias: list[NewVia] = field(default_factory=list)
    status: str = "proposed"  # proposed | approved
    drc: str = "pending"  # pending | passed | failed
    drc_notes: list[str] = field(default_factory=list)

    @property
    def edited_uuids(self) -> list[str]:
        return [e.uuid for e in self.seg_edits] + ([self.zone.zone_uuid] if self.zone else [])

    @property
    def touched(self) -> set[str]:
        """Every segment uuid this move edits or adds."""
        return {e.uuid for e in self.seg_edits} | {n.uuid for n in self.new_segs}

    def to_dict(self) -> dict:
        d = asdict(self)
        d["new_segs"] = [{**asdict(s), "uuid": s.uuid} for s in self.new_segs]
        d["new_vias"] = [v.to_dict() for v in self.new_vias]
        if self.zone:
            d["zone"] = {**asdict(self.zone), "key": self.zone.key}
        return d


class Mover:
    def __init__(self, ctx: Context, placer: Placer):
        self.ctx = ctx
        self.board = ctx.board
        self.placer = placer
        self.tracks = {t.uuid: t for t in self.board.tracks}
        self.zones = {z.uuid: z for z in self.board.zones if z.uuid}  # by id, for edits; some files hold pours without one
        self.all_zones = list(self.board.zones)
        self.by_net = dict(ctx.tracks_by_net)
        self.vias = {v.uuid: v for v in self.board.vias}
        self._saved: dict | None = None  # uuid -> track as saved
        self._bare: list | None = None  # non-plated holes: (centre, how far copper must stay from it)

    def overlay(self, moves: list["Move"]) -> "Mover":
        """This mover, seeing the board as these track moves leave it: moved segments where the
        green line is, jog segments added. Later drags start from there."""
        m = copy.copy(self)
        tracks = dict(self.tracks)
        vias = dict(self.vias)
        for mv in moves:
            if mv.kind == "via" and mv.via_uuid in vias:
                vias[mv.via_uuid] = dataclasses.replace(vias[mv.via_uuid], at=tuple(mv.via_to))
            if mv.kind not in ("track", "via"):
                continue
            for e in mv.seg_edits:
                if e.uuid in tracks:
                    tracks[e.uuid] = dataclasses.replace(tracks[e.uuid], pts=[tuple(e.start), tuple(e.end)])
            for n in mv.new_segs:
                tracks[n.uuid] = Track(n.uuid, n.layer, n.net, n.width, [tuple(n.start), tuple(n.end)])
        m.tracks = tracks
        m.vias = vias
        by_net: dict[str, list] = {}
        for t in tracks.values():
            by_net.setdefault(t.net, []).append(t)
        m.by_net = by_net
        return m

    # ---- picking ----------------------------------------------------------------------------------

    def pick(self, at, layers: list[str], tol: float = 0.4) -> dict | None:
        """The trace or zone edge under the cursor on the visible layers (traces first)."""
        p = Point(at)
        best = None
        # a via first: grabbing one moves it, its trace ends following
        for v in self.vias.values():
            if not set(via_layers(self.board, v)) & set(layers):
                continue
            d = math.dist(v.at, at) - v.size / 2
            if d <= tol / 2 and (best is None or d < best[0]):
                best = (d, {"kind": "via", "uuid": v.uuid, "layer": layers[0] if layers else "", "net": v.net,
                            "width": v.size, "pts": [list(v.at), list(v.at)], "at": list(v.at), "size": v.size})
        if best:
            return best[1]
        for t in self.tracks.values():
            if t.layer not in layers or t.is_arc or len(t.pts) != 2:
                continue
            d = t.line.distance(p) - t.width / 2
            if d <= tol and (best is None or d < best[0]):
                best = (d, {"kind": "track", "uuid": t.uuid, "layer": t.layer, "net": t.net, "width": t.width,
                            "pts": [list(t.pts[0]), list(t.pts[1])]})
        if best:
            return best[1]
        for z in self.board.zones:
            if z.keepout or z.outline is None or not set(z.layers) & set(layers):
                continue
            ring = list(z.outline.exterior.coords)
            for i in range(len(ring) - 1):
                d = LineString([ring[i], ring[i + 1]]).distance(p)
                if d <= tol and (best is None or d < best[0]):
                    best = (d, {"kind": "zone", "uuid": z.uuid, "edge": i, "layer": z.layers[0], "net": z.net,
                                "pts": [list(ring[i]), list(ring[i + 1])]})
        return best[1] if best else None

    # ---- trace moves ------------------------------------------------------------------------------

    def _attached(self, t, end):
        """What sits at one end of a segment: same-net segments (other than t), and anchors."""
        segs, anchored = [], False
        for o in self.by_net.get(t.net, []):
            if o.uuid == t.uuid or o.layer != t.layer:
                continue
            joined = False
            for k, q in enumerate((o.pts[0], o.pts[-1])):
                if math.dist(q, end) < END_TOL:
                    segs.append((o, k))
                    joined = True
            # joined only by overlapping copper (not end to end): moving this end would break it
            if not joined and o.line.distance(Point(end)) < (o.width + t.width) / 2 - 1e-3:
                anchored = True
        for v in self.ctx.vias_by_net.get(t.net, []):
            if math.dist(v.at, end) < v.size / 2:
                anchored = True
        for pd in self.ctx.pads_by_net.get(t.net, []):
            if t.layer in pd.layers and pd.poly.distance(Point(end)) <= 1e-3:
                anchored = True
        return segs, anchored

    def _track_shape(self, t, s: float):
        """New geometry for offset ``s`` (mm, along the segment's left normal), or None."""
        a, b = np.array(t.pts[0]), np.array(t.pts[1])
        L = float(np.linalg.norm(b - a))
        if L < 1e-6:
            return None
        u = (b - a) / L
        n = np.array([-u[1], u[0]])
        sh = n * s
        pts = [tuple(a)]
        edits: list[SegEdit] = []
        jogs = 0
        ends = []
        for end, sign in ((a, 1), (b, -1)):
            segs, anchored = self._attached(t, tuple(end))
            if anchored or len(segs) > 1:
                ends.append(("jog", np.round(end + sh + sign * u * abs(s), 6)))
                jogs += 1
            elif len(segs) == 1:
                o, k = segs[0]
                # slide the shared corner along the neighbour's own line, so it keeps its angle
                # and only changes length; a neighbour in line with this segment just shifts
                q0 = np.array(o.pts[0] if k == 1 else o.pts[-1])  # the neighbour's far end
                w = end - q0
                wl = float(np.linalg.norm(w))
                cross = (u[0] * w[1] - u[1] * w[0]) / wl if wl > 1e-9 else 0.0
                if abs(cross) > 0.05:
                    # intersect the neighbour's line q0 + t*w with the shifted segment line
                    p0 = a + sh
                    A = np.array([[w[0], -u[0]], [w[1], -u[1]]])
                    t_, _ = np.linalg.solve(A, p0 - q0)
                    new_end = q0 + t_ * w
                    if t_ <= 0.05:
                        return None  # the neighbour would shrink to nothing or flip
                else:
                    new_end = end + sh
                new_end = np.round(new_end, 6)  # the same rounding as the moved segment: ends must meet exactly
                o_pts = [o.pts[0], o.pts[-1]]
                o_pts[k] = tuple(new_end)
                if o.is_arc or math.dist(*o_pts) < 0.05:
                    return None
                edits.append(SegEdit(o.uuid, tuple(map(float, o_pts[0])), tuple(map(float, o_pts[1]))))
                ends.append(("move", new_end))
            else:
                ends.append(("move", np.round(end + sh, 6)))
        if jogs and L < jogs * abs(s) + 0.05:
            return None  # too short for the 45° jog(s)
        (ka, pa), (kb, pb) = ends
        poly = ([tuple(a)] if ka == "jog" else []) + [tuple(pa), tuple(pb)] + ([tuple(b)] if kb == "jog" else [])
        poly = [(round(float(x), 6), round(float(y), 6)) for x, y in poly]
        return poly, edits

    def _gap(self, a: str, b: str) -> float:
        """What copper of these two nets must keep: the strictest of the board and both net classes."""
        pl = self.placer
        return max(pl.rules.clearance, pl.class_clearance(a), pl.class_clearance(b))

    def _was(self, uuids) -> list:
        """The copper of these segments as saved and as it is now, one shape per segment."""
        if self._saved is None:
            self._saved = {t.uuid: t for t in self.board.tracks}
        return [unary_union([t.line.buffer(t.width / 2, quad_segs=6) for t in {id(t): t for t in (self.tracks[u], self._saved.get(u, self.tracks[u]))}.values()])
                for u in uuids]

    @staticmethod
    def _pieces(lines, width, was) -> list[tuple]:
        """(copper, what it was before) per segment. Only the first segment of a line is one that exists
        already; a jog is new copper, for KiCad too, and has no earlier distance to fall back on."""
        out = []
        for k, l in enumerate(lines):
            for j in range(len(l) - 1):
                out.append((LineString(l[j:j + 2]).buffer(width / 2, quad_segs=6), was[k] if was and j == 0 else None))
        return out

    @staticmethod
    def _too_close(pieces, other, need: float) -> bool:
        """Is any piece nearer to ``other`` than ``need``? One that already was may stay or move away, on its side."""
        for g, old in pieces:
            d = g.distance(other)
            if d >= need - 1e-4:
                continue
            if old is None or d <= 0 or d < old.distance(other) - 1e-4 or unary_union([g, old]).convex_hull.intersects(other):
                return True
        return False

    def _legal_copper(self, layer, net, lines, width, own: set[str], old_copper, ignore: set[str] = frozenset(), was=None, via: bool = False) -> str:
        """'' if these new lines are legal copper, else why not. ``was``: the copper each line replaces."""
        pieces = self._pieces(lines, width, was)
        g = unary_union([q for q, _ in pieces])
        pl = self.placer
        base = pl.rules.clearance
        for i in pl.trees[layer].query(g, predicate="dwithin", distance=pl.most(layer, net)):
            i = int(i)
            if pl.nets[layer][i] == net or pl.isfill[layer][i]:
                continue  # other nets' pour fills give way: see _fill_cuts
            if ignore and pl.uids[layer][i] in ignore:
                continue  # a trace that moves too (pushed): checked where it goes
            if id(pl.geoms[layer][i]) in pl.drawn and pl.geoms[layer][i].intersects(old_copper):
                continue  # drawn copper without a net that the trace already joins, such as an aerial or a net tie
            need = float(pl.gaps(layer, i, net))
            if g.distance(pl.geoms[layer][i]) < need - 1e-4 and self._too_close(pieces, pl.geoms[layer][i], need):
                return "too close to another net" if need <= base else f"closer to another net than the {need:.2f} mm its net class asks for"
        if self._bare is None:
            self._bare = [(Point(c), rad + pl.rules.hole_clearance) for c, rad in pl.bare_holes]
        if any(g.distance(c) < need - 1e-4 and self._too_close(pieces, c, need) for c, need in self._bare):
            return "too close to a hole"
        if not via and pl.no_tracks[layer].intersects(g) and pl.no_tracks[layer].intersects(g.difference(old_copper.buffer(1e-3))):
            return "it would enter an area where the board allows no traces"
        if pl.outline is not None and pl.outline.boundary.distance(g) < pl.rules.edge:  # g is bare copper
            return "too close to the board edge"
        if barrier.into_gap(self.ctx, net, g.difference(old_copper.buffer(1e-3)), old_copper):
            return "would come closer to a circuit that may be isolated"
        # no new connection: the new copper may only touch the same-net items it touched before
        for pd in self.ctx.pads_by_net.get(net, []):
            if layer in pd.layers and pd.poly.intersects(g) and not pd.poly.intersects(old_copper):
                return f"would touch {pd.footprint}.{pd.number}"
        for v in self.ctx.vias_by_net.get(net, []):
            c = Point(v.at).buffer(v.size / 2)
            if c.intersects(g) and not c.intersects(old_copper):
                return "would touch another via of the net"
        for o in self.by_net.get(net, []):
            if o.layer == layer and o.uuid not in own:
                og = o.line.buffer(o.width / 2)
                if og.intersects(g) and not og.intersects(old_copper):
                    return "would touch another trace of the net"
        return ""

    def plan_track(self, uuid: str, grab, drop, taken: list["Move"], mid: str, push: bool = True) -> Move:
        """The drag as a move. With ``push``, other nets' traces in front of it are pushed aside
        (fading out by PUSH_REACH_WIDTHS widths); if no push fits, the drop snaps to the nearest
        spot where the trace fits on its own."""
        t = self.tracks.get(uuid)
        if t is None or t.is_arc or len(t.pts) != 2:
            raise ValueError("only straight trace segments can be moved")
        a, b = np.array(t.pts[0]), np.array(t.pts[1])
        u = (b - a) / max(np.linalg.norm(b - a), 1e-9)
        n = np.array([-u[1], u[0]])
        req = float(np.dot(np.array(drop) - np.array(grab), n))
        why: dict = {}
        if push and abs(req) >= 0.02:
            for f in (1.0, 0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2):
                s = round(req * f, 4)
                if abs(s) < 0.02:
                    break
                r = self._try_track(t, s, req, taken, mid, push=True)
                if isinstance(r, Move):
                    return r
                why[("push", s)] = r
        cands = sorted({round(req + k * SNAP_STEP, 4) for k in range(-int(SNAP_RANGE / SNAP_STEP), int(SNAP_RANGE / SNAP_STEP) + 1)}
                       | {round(req * f, 4) for f in np.linspace(0, 1, 41)}, key=lambda s: (abs(s - req), abs(s)))
        for s in cands:
            if abs(s) < 0.02 or (abs(req) >= 0.02 and s * req < 0):
                continue  # never the other way from where it was dragged
            r = self._try_track(t, s, req, taken, mid, push=False)
            if isinstance(r, Move):
                return r
            why[s] = r
        common = max(dict.fromkeys(why.values()), key=list(why.values()).count) if why else "no room"
        raise ValueError(f"no legal spot for this trace near where you dropped it ({common})")

    def _try_track(self, t, s: float, req: float, taken, mid: str, push: bool):
        """A Move for offset ``s``, or the reason it does not fit."""
        busy = {m.zone.zone_uuid for m in taken if m.zone is not None}
        shape = self._track_shape(t, s)
        if shape is None:
            return "too short for the jog"
        poly, edits = shape
        if any(e.uuid in busy for e in edits):
            return "a neighbouring segment is part of another move"
        lines = [poly] + [[e.start, e.end] for e in edits]
        own = {t.uuid} | {e.uuid for e in edits}
        pushes = []
        if push:
            pushes, reason = self._push_set(t, s, lines, own)
            if reason:
                return reason
        involved = set(own)
        for o, _, ppoly, ped in pushes:
            involved |= {o.uuid} | {e.uuid for e in ped}
        # the dragged trace, then each pushed one: legal where it goes, pours cut back around it
        groups = [(t, poly, edits)] + [(o, ppoly, ped) for o, _, ppoly, ped in pushes]
        cuts: list[FillCut] = []
        for g_t, g_poly, g_edits in groups:
            g_lines = [g_poly] + [[e.start, e.end] for e in g_edits]
            g_own = {g_t.uuid} | {e.uuid for e in g_edits}
            was = self._was([g_t.uuid] + [e.uuid for e in g_edits])
            old_cu = unary_union([self.tracks[x].line.buffer(self.tracks[x].width / 2) for x in g_own])
            reason = self._keeps_contacts(g_t, g_lines, g_own | involved, old_cu)
            if not reason:
                reason = self._legal_copper(t.layer, g_t.net, g_lines, g_t.width, g_own, old_cu, ignore=involved, was=was)
            if not reason:
                reason = self._clear_of_moves(t.layer, g_t.net, g_lines, g_t.width, taken, was)
            if not reason:
                c, reason = self._fill_cuts(t.layer, g_t.net, g_lines, g_t.width, taken, cuts)
                cuts += c
            if reason:
                return ("pushing " + reason) if g_t is not t else reason
        seg_edits, new_segs, before, after, bw, aw = [], [], [], [], [], []
        for k, (g_t, g_poly, g_edits) in enumerate(groups):
            seg_edits += [SegEdit(g_t.uuid, g_poly[0], g_poly[1])] + list(g_edits)
            rest = g_poly[1:]
            new_segs += [NewSeg(rest[i], rest[i + 1], g_t.width, g_t.layer, g_t.net, f"{mid}:{i}" if k == 0 else f"{mid}:p{k}:{i}")
                         for i in range(len(rest) - 1)]
            for x in [g_t.uuid] + [e.uuid for e in g_edits]:
                before.append([list(self.tracks[x].pts[0]), list(self.tracks[x].pts[1])])
                bw.append(self.tracks[x].width)
            after.append([list(p) for p in g_poly])
            aw.append(g_t.width)
            for e in g_edits:
                after.append([list(e.start), list(e.end)])
                aw.append(self.tracks[e.uuid].width)
        note = f"moved {abs(s):.2f} mm" + ("" if abs(abs(s) - abs(req)) < 0.005 else f" (asked {abs(req):.2f} mm; snapped to the nearest legal spot)")
        if len(poly) > 2:
            note += "; 45° jog where it meets a pad, via or junction"
        if pushes:
            note += f"; pushed {len(pushes)} trace{'s' if len(pushes) != 1 else ''} aside, up to {max(abs(k) for _, k, _, _ in pushes):.2f} mm"
        if cuts:
            nets = sorted({c.net for c in cuts})
            note += f"; {', '.join(nets)} pour cut back {sum(c.area for c in cuts):.2f} mm²"
        plane, gaps = self._plane_impact(t.layer, groups, cuts)
        worse = [p for p in plane if p["after"] > p["before"] + 0.05]
        better = [p for p in plane if p["after"] < p["before"] - 0.05]
        if worse:
            note += "; more over a plane gap: " + ", ".join(f"{p['name']} {p['before']:.2f}→{p['after']:.2f} mm" for p in worse)
        if better:
            note += "; less over a plane gap: " + ", ".join(f"{p['name']} {p['before']:.2f}→{p['after']:.2f} mm" for p in better)
        return Move(mid, "track", t.layer, t.net, round(req, 3), round(s, 3), note, before, after, t.width,
                    seg_edits, new_segs, fill_cuts=cuts, before_w=bw, after_w=aw, plane=plane, plane_gaps=gaps)

    def _plane_impact(self, layer, groups, cuts):
        """Trace length over a gap in its reference plane, before and after, for the moved and
        pushed nets, and for fast nets on layers whose reference pour this move cuts back.
        The same measure as the return-gap check, on the copper that changes."""
        ctx = self.ctx
        try:
            ref = ctx.reference_copper(layer)
        except Exception:
            return [], []
        ret = getattr(ctx, "return_nets", set())

        def over(lines, r, ignore, widths, lay):
            """The return-gap check's measure (trace outline vs reference copper) on these lines."""
            g = 0.0
            pcs = []
            for l, w in zip(lines, widths):
                for q in ctx.gap_pieces(LineString(l), lay, w, net_of[0], ref=r, ignore=ignore):
                    g += q.length
                    pcs.append([list(c) for c in q.coords])
            return g, pcs

        net_of = [None]
        rows, gaps = {}, []
        for g_t, g_poly, g_edits in groups:
            net = g_t.net
            uu = [g_t.uuid] + [e.uuid for e in g_edits]
            old = [[self.tracks[x].pts[0], self.tracks[x].pts[1]] for x in uu]
            new = [g_poly] + [[e.start, e.end] for e in g_edits]
            ign = ctx.own_clearance_zone(net)
            net_of[0] = net
            ws = [self.tracks[x].width for x in uu]
            b0, _ = over(old, None, ign, ws, layer)
            a0, pc = over(new, None, ign, [g_t.width] + ws[1:], layer)
            r = rows.setdefault((net, layer), [0.0, 0.0])
            r[0] += b0
            r[1] += a0
            gaps += [(net, layer, q) for q in pc]
        # a cut in a ground/power pour can open a gap under traces on the layers it references,
        # unless another reference plane of that layer still has copper there
        plane_cuts: dict[str, list] = {}
        for c in cuts:
            if c.net in ret:
                plane_cuts.setdefault(c.layer, []).append(c.geom())
        if plane_cuts:
            for sl in ctx.board.copper_layers if hasattr(ctx.board, "copper_layers") else []:
                mine = {l: unary_union(plane_cuts[l]) for l in ctx.reference_planes(sl) if l in plane_cuts}
                if not mine:
                    continue
                cg = unary_union(list(mine.values()))
                left = [ctx.fill(l, frozenset(ret)).intersection(cg).difference(mine.get(l, Polygon())) for l in ctx.reference_planes(sl)]
                r_before = ctx.reference_copper(sl)
                r_after = unary_union([r_before.difference(cg), *left])
                for net, tracks in ctx.tracks_by_net.items():
                    if ctx.role(net) not in PLANE_GAP_ROLES:
                        continue
                    near = [t for t in tracks if t.layer == sl and not t.is_arc and t.line.distance(cg) < 0.05]
                    if not near:
                        continue
                    lines = [[t.pts[0], t.pts[-1]] for t in near]
                    ws = [t.width for t in near]
                    ign = ctx.own_clearance_zone(net)
                    net_of[0] = net
                    b0, _ = over(lines, None, ign, ws, sl)
                    a0, pc = over(lines, r_after, ign, ws, sl)
                    if a0 > b0 + 1e-3:
                        r = rows.setdefault((net, sl), [0.0, 0.0])
                        r[0] += b0
                        r[1] += a0
                        gaps += [(net, sl, q) for q in pc]
        out = []
        for (net, l), (b0, a0) in rows.items():
            if b0 < 0.05 and a0 < 0.05:
                continue
            role = ctx.role(net)
            out.append({"net": net, "name": ctx.name(net), "layer": l, "role": role, "warned": role in PLANE_GAP_ROLES,
                        "before": round(b0, 2), "after": round(a0, 2)})
        out.sort(key=lambda p: -(abs(p["after"] - p["before"])))
        # draw only the stretches of nets this makes worse: those are what to look at
        worse = {(p["net"], p["layer"]) for p in out if p["after"] > p["before"] + 0.05}
        return out, [q for net, l, q in gaps if (net, l) in worse]

    def _keeps_contacts(self, t, lines, moving: set[str], old_cu) -> str:
        """Every same-net pad, via or trace the old copper touched (a pad in mid-segment, a T
        junction) must still be touched, overlapping by at least the minimum connection width."""
        mw = 0.15
        new_cu = unary_union([LineString(l).buffer(t.width / 2, quad_segs=8) for l in lines])
        core = new_cu.buffer(-mw / 2)
        old_core = old_cu.buffer(-mw / 2)
        items = [p.poly for p in self.ctx.pads_by_net.get(t.net, []) if t.layer in p.layers]
        items += [Point(v.at).buffer(v.size / 2, quad_segs=8) for v in self.ctx.vias_by_net.get(t.net, [])]
        items += [o.line.buffer(o.width / 2, quad_segs=8) for o in self.by_net.get(t.net, [])
                  if o.layer == t.layer and o.uuid not in moving]
        for g in items:
            if g.intersects(old_core) and not g.intersects(core):
                return "it would lose its connection to a pad, via or trace it runs through"
        return ""

    def _push_set(self, t, s: float, lines, own: set[str]):
        """Other nets' traces in front of the drag, each pushed by the larger of a falloff field
        (|s|·(1 − d/R)³, R = PUSH_REACH_WIDTHS widths) and what it needs to clear the copper moved
        so far. Returns ([(track, offset, poly, neighbour edits)], reason)."""
        layer = t.layer
        R = PUSH_REACH_WIDTHS * t.width
        a, b = np.array(t.pts[0]), np.array(t.pts[1])
        u = (b - a) / max(np.linalg.norm(b - a), 1e-9)
        dirv = np.array([-u[1], u[0]]) * (1 if s > 0 else -1)
        moved = unary_union([LineString(l).buffer(t.width / 2, quad_segs=6) for l in lines])
        cos_min = math.cos(math.radians(PUSH_PARALLEL_DEG))
        cands = []
        for o in self.tracks.values():
            if o.layer != layer or o.net == t.net or o.is_arc or len(o.pts) != 2 or o.uuid in own:
                continue
            if o.line.distance(moved) > R + abs(s):
                continue
            p0, p1 = np.array(o.pts[0]), np.array(o.pts[1])
            L = float(np.linalg.norm(p1 - p0))
            if L < 1e-6 or float(np.dot((p0 + p1) / 2 - a, dirv)) <= 0:
                continue  # behind the drag: it is not in the way
            if abs(float(np.dot((p1 - p0) / L, u))) < cos_min:
                continue  # crossing, not alongside: left as an obstacle
            d0 = max(0.0, t.line.distance(o.line) - t.width / 2 - o.width / 2)
            cands.append((d0, o))
        cands.sort(key=lambda x: x[0])
        placed = [(t.net, moved)]
        used = set(own)
        out = []
        for d0, o in cands:
            if len(out) >= PUSH_MAX_TRACES:
                break
            p0, p1 = np.array(o.pts[0]), np.array(o.pts[1])
            ou = (p1 - p0) / np.linalg.norm(p1 - p0)
            sgn = 1.0 if float(np.dot(np.array([-ou[1], ou[0]]), dirv)) > 0 else -1.0
            others = [(g, self._gap(nt, o.net)) for nt, g in placed if nt != o.net]
            field_k = abs(s) * max(0.0, 1.0 - d0 / R) ** 3
            short = max(need - (g.distance(o.line) - o.width / 2) for g, need in others)
            k = max(field_k, short + 0.01 if short > 0 else 0.0)
            if k < 0.01:
                continue
            for _ in range(5):
                shape = self._track_shape(o, round(sgn * k, 6))
                if shape is None:
                    return [], "a trace in the way is too short to push"
                ppoly, ped = shape
                if any(e.uuid in used for e in ped) or o.uuid in used:
                    return [], "traces in the way share a joint; push them one at a time"
                g = unary_union([LineString(l).buffer(o.width / 2, quad_segs=6) for l in [ppoly] + [[e.start, e.end] for e in ped]])
                short = max(need - og.distance(g) for og, need in others)
                if short <= 1e-4:
                    break
                k += short + 0.01
            else:
                return [], "could not push a trace in the way clear"
            used |= {o.uuid} | {e.uuid for e in ped}
            placed.append((o.net, g))
            out.append((o, sgn * k, ppoly, ped))
        return out, ""

    def _copper(self, z, layer):
        """A zone's fill on a layer, as one shape; worked out once per board."""
        def make():
            fill = unary_union([p for p in z.fills[layer] if p is not None and not p.is_empty])
            shapely.prepare(fill)
            return fill

        return kept(self.board, ("copper", id(z), layer), make)

    def _zone_fill(self, z, layer):
        """A zone's fill on a layer and what it connects there (pads, vias, track ends), worked out
        once per board: neither depends on where a trace is dragged."""
        fill = self._copper(z, layer)

        def make():
            terms = _zone_terminals(self.ctx, z.net, layer, fill) if not fill.is_empty else []
            for t in terms:
                shapely.prepare(t)
            return terms

        return fill, kept(self.board, ("ends", id(z), layer, tracks_key(self.ctx, z.net)), make)

    TILE_MM, TILE_MARGIN_MM = 6.0, 4.0

    def _links(self, z, layer) -> list:
        """Where this zone's fill touches other pours of its net on the layer: they carry on its current."""
        def make():
            fill = self._copper(z, layer)
            others = [self._copper(o, layer) for o in self.all_zones if o is not z and o.net == z.net and not o.keepout and layer in o.fills]
            return [g for o in others if not o.is_empty and fill.dwithin(o, TOUCH_MM)
                    for g in polygons(fill.intersection(o.buffer(2 * TOUCH_MM, quad_segs=2)))]

        return kept(self.board, ("links", id(z), layer), make)

    def _parts_from(self, z, layer, ours, cut) -> bool:
        """Does ``cut`` take away the last touch between this zone (``ours``: its fill near the cut) and another pour of its net?"""
        for o in self.all_zones:
            if o is z or o.net != z.net or o.keepout or layer not in o.fills:
                continue
            other = self._copper(o, layer)
            if other.is_empty or not ours.dwithin(other, TOUCH_MM) or not cut.dwithin(other, TOUCH_MM):
                continue
            here = other.intersection(cut.buffer(1.0))
            if here.is_empty or not ours.dwithin(here, TOUCH_MM) or ours.difference(cut).dwithin(here.difference(cut), TOUCH_MM):
                continue
            if not self._copper(z, layer).difference(cut).dwithin(other.difference(cut), TOUCH_MM):
                return True
        return False

    def _fill_near(self, z, layer, win):
        """The zone's fill inside ``win``. Pours have tens of thousands of points and a plan tries
        many spots close together, so the pour is clipped once per tile of the board."""
        fill = self._copper(z, layer)
        x0, y0, x1, y1 = win.bounds
        i, j = math.floor((x0 + x1) / 2 / self.TILE_MM), math.floor((y0 + y1) / 2 / self.TILE_MM)
        m = self.TILE_MARGIN_MM
        box = (i * self.TILE_MM - m, j * self.TILE_MM - m, (i + 1) * self.TILE_MM + m, (j + 1) * self.TILE_MM + m)
        if not (box[0] <= x0 and box[1] <= y0 and x1 <= box[2] and y1 <= box[3]):
            return fill.intersection(win)
        return kept(self.board, ("tile", id(z), layer, i, j), lambda: fill.intersection(shapely.box(*box))).intersection(win)

    def _fill_cuts(self, layer, net, lines, width, taken, extra: list[FillCut] = ()) -> tuple[list[FillCut], str]:
        """Cut other nets' pour fills back around the new copper, as a refill would.

        Refused if a cut would separate pads or vias that the fill joined, or leave one of them
        without fill copper: that would change the pour net's connections."""
        g = unary_union([LineString(l).buffer(width / 2, quad_segs=6) for l in lines])
        cuts = []
        for z in self.all_zones:
            if z.keepout or z.net == net or layer not in z.fills or not z.net:
                continue
            gap = max(self._gap(net, z.net), z.clearance)
            fill = self._copper(z, layer)
            if fill.is_empty or not fill.dwithin(g, gap - 1e-4):
                continue
            if z.graphic:
                return [], f"copper of {z.net} drawn as a graphic is in the way, and a refill does not move it"
            if not z.uuid:
                return [], f"a {z.net} pour in the way has no id in the board file, so it cannot be cut back"
            prior = [c.geom() for m in taken for c in m.fill_cuts if c.zone_uuid == z.uuid and c.layer == layer]
            prior += [c.geom() for c in extra if c.zone_uuid == z.uuid and c.layer == layer]
            # drawn straight from the centre lines with fine arcs: a polygon arc sits inside the true
            # one, and KiCad measures to the true arc
            cut = unary_union([LineString(l).buffer(width / 2 + gap + 0.01, quad_segs=16) for l in lines])
            # as a refill would: copper left narrower than the zone's minimum width near the cut goes too
            mw = max(z.min_thickness, getattr(self.placer.rules, "min_connection", 0.0), 0.15) + 0.01
            near = cut.buffer(mw * 2)
            win = cut.buffer(mw * 5)  # a window: the far pour can't change
            ours = self._fill_near(z, layer, win)
            close = [p for p in prior if p.intersects(win)]
            if close:
                ours = ours.difference(unary_union(close))
            if ours.intersection(cut).area < 1e-5:
                continue
            # KiCad measures width over all of the net's copper on the layer: other pours of the net count
            mates = [o for o in self.all_zones
                     if o is not z and o.net == z.net and not o.keepout and layer in o.fills]
            mates = [self._fill_near(o, layer, win) for o in mates if self._copper(o, layer).intersects(win)]
            left = unary_union([ours] + mates).difference(cut)
            opened = left.buffer(-mw / 2, quad_segs=8).buffer(mw / 2, quad_segs=8)
            thin = left.difference(opened)
            thin = [q for q in getattr(thin, "geoms", [thin]) if q.geom_type == "Polygon" and q.intersects(near)]
            if thin:
                th = unary_union(thin)
                if th.difference(ours.buffer(1e-3)).area > 1e-4:
                    return [], f"would leave a {z.net} pour neck narrower than {mw - 0.01:.2f} mm in another {z.net} pour"
                cut = unary_union([cut] + [q.buffer(1e-4) for q in thin])
            removed = ours.intersection(cut)
            terms = self._zone_fill(z, layer)[1]
            if self._parts_from(z, layer, ours, cut):
                return [], f"would cut the {z.net} pour off from the {z.net} pour beside it"
            # A pour can only come apart if its copper around the cut does. If every local piece stays in
            # one piece, only a pad or via under the cut can still lose its copper.
            whole = True
            for piece in getattr(ours, "geoms", [ours]):
                if piece.geom_type == "Polygon" and piece.intersects(cut):
                    left = piece.difference(cut)
                    whole &= sum(1 for q in getattr(left, "geoms", [left]) if q.geom_type == "Polygon" and not q.is_empty) == 1
            if whole:
                left = ours.difference(cut)
                for term in terms:
                    if term.intersects(cut) and term.intersects(ours) and left.intersection(term).area <= 1e-4:
                        return [], f"would leave a {z.net} pad or via without pour copper"
                fill = Polygon()  # nothing more to test
            elif prior:
                fill = fill.difference(unary_union(prior))
            # only the fill pieces the cut reaches can change; check the pads and vias on those
            for old_piece in getattr(fill, "geoms", [fill]):
                if old_piece.geom_type != "Polygon" or not old_piece.intersects(cut):
                    continue
                new = old_piece.difference(cut)
                pieces = [q for q in getattr(new, "geoms", [new]) if q.geom_type == "Polygon" and q.area > 1e-3]
                homes, fed = set(), set()
                links = self._links(z, layer) if len(pieces) > 1 else []
                ends = np.array([*terms, *links], dtype=object)
                shapely.prepare(old_piece)
                here = np.flatnonzero(shapely.intersects(old_piece, ends))
                ends = ends[here]
                shapely.prepare(pieces)
                on = [shapely.intersects(q, ends) for q in pieces]
                for i, term in enumerate(ends):
                    hit = [k for k, q in enumerate(pieces) if on[k][i] and (shapely.contains_properly(q, term) or q.intersection(term).area > 1e-4)]
                    if not hit and here[i] >= len(terms):
                        continue  # one of several touches with the pour beside it; the last one is looked at above
                    if not hit:
                        return [], f"would leave a {z.net} pad or via without pour copper"
                    homes.add(hit[0])
                    fed.update(hit)
                if len(homes) > 1:
                    return [], f"would cut the {z.net} pour in two"
                # KiCad drops copper that nothing feeds, and with it other nets' reference plane
                if fed and sum(q.area for k, q in enumerate(pieces) if k not in fed) > ORPHAN_MAX_MM2:
                    return [], f"would cut part of the {z.net} pour off from its pads and vias"
            rings = [[(round(x, 6), round(y, 6)) for x, y in q.exterior.coords]
                     for q in getattr(cut, "geoms", [cut]) if q.geom_type == "Polygon"]
            gone = [[(round(x, 4), round(y, 4)) for x, y in q.exterior.coords]
                    for q in getattr(removed, "geoms", [removed]) if q.geom_type == "Polygon" and q.area > 1e-4]
            cuts.append(FillCut(z.uuid, layer, z.net, rings, round(removed.area, 3), gone))
        return cuts, ""

    def _clear_of_moves(self, layer, net, lines, width, taken, was=None) -> str:
        pieces = self._pieces(lines, width, was)
        for m in taken:
            cu = []
            if m.kind == "via":
                cu = [(m.net, Point(m.via_to).buffer(m.via_size / 2))] + [(v.net, Point(v.at).buffer(v.size / 2)) for v in m.new_vias]
                cu += [(m.net, LineString(l).buffer(m.width / 2)) for l in m.after if len(l) > 1]
            elif m.kind == "track" and m.layer == layer:
                cu = [(m.net, LineString(l).buffer(w / 2, quad_segs=4)) for l, w in zip(m.after, m.after_w or [m.width] * len(m.after))]
            if any(n != net and self._too_close(pieces, c, self._gap(net, n)) for n, c in cu):
                return "too close to another approved move"
        return ""

    # ---- via moves --------------------------------------------------------------------------------

    def _via_segments(self, v):
        """Straight segments of the via's net with an end on the via: (segment, which end)."""
        out = []
        for t in self.by_net.get(v.net, []):
            for k, q in enumerate((t.pts[0], t.pts[-1])):
                if math.dist(q, v.at) <= v.size / 2 + 1e-6:
                    if t.is_arc or len(t.pts) != 2:
                        return None
                    out.append((t, 0 if k == 0 else 1))
        return out

    def _try_via(self, v, attached, c, taken, busy_cuts) -> tuple[list, list, list[FillCut], str]:
        """Segment edits, new lines and pour cuts for the via at centre ``c``, or the reason it does not fit."""
        own = {t.uuid for t, _ in attached}
        eps = (c[0] + 1e-6, c[1])
        edits, lines_by_layer = [], {}
        for t, k in attached:
            pts = [tuple(t.pts[0]), tuple(t.pts[1])]
            pts[k] = (round(c[0], 6), round(c[1], 6))
            if math.dist(*pts) < 0.05:
                return [], [], [], "a trace end would shrink to nothing"
            edits.append(SegEdit(t.uuid, pts[0], pts[1]))
            lines_by_layer.setdefault(t.layer, []).append((t, pts))
        old_cu = unary_union([Point(v.at).buffer(v.size / 2)] + [t.line.buffer(t.width / 2) for t, _ in attached])
        cuts: list[FillCut] = []
        for layer in via_layers(self.board, v):
            # the via's copper on this layer, then the stretched segments: legal, pours cut back around them
            reason = self._legal_copper(layer, v.net, [[c, eps]], v.size, own, old_cu, ignore={v.uuid}, via=True)
            for t, pts in lines_by_layer.get(layer, []):
                if reason:
                    break
                reason = self._legal_copper(layer, v.net, [pts], t.width, own, old_cu, ignore={v.uuid}, was=self._was([t.uuid]))
                if not reason:
                    reason = self._clear_of_moves(layer, v.net, [pts], t.width, taken, self._was([t.uuid]))
            if not reason:
                reason = self._clear_of_moves(layer, v.net, [[c, eps]], v.size, taken)
            if not reason:
                cc, reason = self._fill_cuts(layer, v.net, [[c, eps]], v.size, taken, busy_cuts + cuts)
                cuts += cc
            for t, pts in lines_by_layer.get(layer, []):
                if reason:
                    break
                cc, reason = self._fill_cuts(layer, v.net, [pts], t.width, taken, busy_cuts + cuts)
                cuts += cc
            if reason:
                return [], [], [], reason
        return edits, [[e.start, e.end] for e in edits], cuts, ""  # lines in the order of ``attached``

    def _ground_via_for(self, v, c, seg_lines, attached, taken, cuts) -> tuple[NewVia | None, list[FillCut], str]:
        """A ground via within RETURN_VIA_MM (else REACH_MAX_MM) of the moved via, planned the same
        way as the return-via fix, with other nets' pours giving way. None if one is already there."""
        ctx, pl = self.ctx, self.placer
        if v.net in ctx.return_nets:
            return None, [], ""
        from .checks import layer_change_needs, return_via_nets

        sig_layers = sorted({t.layer for t, _ in attached}, key=pl.cu.index)
        if len(sig_layers) < 2:
            return None, [], ""  # it changes no layer
        need, sa, sb = layer_change_needs(ctx, c, sig_layers, v.net)
        if need == "none":
            return None, [], ""
        if need == "cap":
            names = " and ".join(" + ".join(ctx.name(x) for x in sorted(s_)) for s_ in (sa, sb))
            return None, [], f"the planes here are {names}: that needs a stitching cap, not a ground via"
        nets, sides = return_via_nets(ctx, v.net, c, sig_layers)
        join = [sorted({l for l, _ in planes}, key=pl.cu.index) for planes, _ in sides]
        refs = sorted({l for side in join for l in side}, key=pl.cu.index)
        net = max(sorted(nets), key=lambda n: sum(pl.ground_fill(l, n).intersects(Point(c).buffer(3)) for l in refs))
        moved_away = {m.via_uuid for m in taken if m.kind == "via"} | {v.uuid}
        if ctx.joining_via(c, nets, sides, skip=moved_away)[1] <= RETURN_VIA_MM:
            return None, [], ""
        planned = [x for m in taken for x in m.new_vias] + [NewVia(tuple(m.via_to), m.via_size, m.via_drill, m.net, pl.span)
                                                           for m in taken if m.kind == "via"]
        if any(x.net in nets and math.dist(x.at, c) <= RETURN_VIA_MM
               and all(any(pl.ground_fill(l, x.net).contains(Point(x.at)) for l in side) for side in join) for x in planned):
            return None, [], ""
        rules, room, narrow = pl.rules, Room(ctx, self, careful=False, by_hand=True), []
        sizes = [(rules.via_size, rules.via_drill)] + [tuple(a) for a in rules.alternates]
        moved = NewVia(tuple(c), v.size, v.drill, v.net, tuple(v.layers))
        others = [moved] + [x for m in taken for x in m.new_vias]
        sig_cu = unary_union([LineString(l).buffer(t.width / 2) for (t, _), l in zip(attached, seg_lines)]) if seg_lines else None
        for reach in (RETURN_VIA_MM, REACH_MAX_MM):
            for size, drill in sizes:
                R = size / 2
                r0 = v.size / 2 + R + self._gap(v.net, net) + 0.002  # spot coords are rounded to 1 µm
                reg = pl.region(c, reach, net, size, drill, others, fills_give_way=True, ignore=frozenset({v.uuid}) | {t.uuid for t, _ in attached})
                if reg.is_empty:
                    continue
                xs, ys, rs = _ring_points(c, r0, reach)
                ok = shapely.contains_xy(reg, xs, ys)
                for side in join:  # it must reach a plane on each side of the layer change
                    land = np.zeros(len(xs), bool)
                    for l in side:
                        land |= shapely.contains_xy(pl.ground_fill(l, net), xs, ys)
                    ok &= land
                if sig_cu is not None:
                    ok &= ~shapely.contains_xy(sig_cu.buffer(R + self._gap(v.net, net) + 0.002), xs, ys)
                for i in np.flatnonzero(ok)[np.argsort(rs[ok], kind="stable")][:60]:
                    q = (float(xs[i]), float(ys[i]))
                    gcuts, why = [], ""
                    for l in pl.cu:
                        cc, why = self._fill_cuts(l, net, [[q, (q[0] + 1e-6, q[1])]], size, taken, cuts + gcuts)
                        if why:
                            break
                        gcuts += cc
                    if why or gcuts and any(math.dist(q, p) < CUT_APART_MM for p in narrow):
                        continue
                    if gcuts and room(gcuts, [*taken_from_pours(taken), *cuts]):
                        narrow.append(q)
                        continue
                    conn = [l for l in refs if pl.ground_fill(l, net).contains(Point(q))]
                    gv = NewVia(q, size, drill, net, pl.span, [v.uuid], conn, float(rs[i]))
                    if reach > RETURN_VIA_MM:
                        gv.note = f"{rs[i]:.2f} mm away, beyond {RETURN_VIA_MM} mm"
                    return gv, gcuts, ""
        return None, [], f"no legal spot for a {net} via within {REACH_MAX_MM} mm"

    def plan_via(self, uuid: str, grab, drop, taken: list["Move"], mid: str, ground: bool = True, tries: int = 80) -> Move:
        """Drag a via: its trace ends follow (stretch). Collisions on, nothing pushed: an illegal
        drop snaps to the nearest legal spot within SNAP_RANGE. Other nets' pours give way. A
        signal via with no ground via within RETURN_VIA_MM gets one placed next to it."""
        v = self.vias.get(uuid)
        if v is None:
            raise ValueError("no such via")
        attached = self._via_segments(v)
        if attached is None:
            raise ValueError("an arc ends on this via: move it in KiCad")
        busy = {e.uuid for m in taken for e in m.seg_edits} | {m.via_uuid for m in taken if m.kind == "via"}
        if uuid in busy or any(t.uuid in busy for t, _ in attached):
            raise ValueError("this via or one of its traces is part of another move; undo that one first")
        want = (v.at[0] + drop[0] - grab[0], v.at[1] + drop[1] - grab[1])
        pl = self.placer
        ign = frozenset({v.uuid}) | {t.uuid for t, _ in attached}
        reg = pl.region(want, SNAP_RANGE, v.net, v.size, v.drill, [x for m in taken for x in m.new_vias],
                        fills_give_way=True, ignore=ign)
        xs, ys, rs = _ring_points(want, 0.0, SNAP_RANGE, step=0.05)
        xs, ys, rs = np.r_[want[0], xs], np.r_[want[1], ys], np.r_[0.0, rs]
        ok = shapely.contains_xy(reg, xs, ys)
        order = np.flatnonzero(ok)[np.argsort(rs[ok], kind="stable")]
        why: dict = {}
        busy_cuts = [c for m in taken for c in m.fill_cuts]
        for i in order[:tries]:
            c = (round(float(xs[i]), 4), round(float(ys[i]), 4))
            if math.dist(c, v.at) < 0.01:
                continue
            edits, seg_lines, cuts, reason = self._try_via(v, attached, c, taken, busy_cuts)
            if reason:
                why[reason] = why.get(reason, 0) + 1
                continue
            gv, gcuts, gwhy = self._ground_via_for(v, c, seg_lines, attached, taken, busy_cuts + cuts) if ground else (None, [], "")
            d = math.dist(c, v.at)
            note = f"via moved {d:.2f} mm" + ("" if rs[i] < 0.005 else f" (snapped {rs[i]:.2f} mm from where you dropped it)")
            if gv is not None:
                note += f"; {gv.net} via {gv.reach:.2f} mm from it" + (f" ({gv.note})" if gv.note else "")
            elif gwhy:
                note += f"; {gwhy}"
            if cuts or gcuts:
                note += f"; {', '.join(sorted({x.net for x in cuts + gcuts}))} pour cut back around it"
            before = [[list(t.pts[0]), list(t.pts[1])] for t, _ in attached]
            after = [[list(e.start), list(e.end)] for e in edits]
            width = max([t.width for t, _ in attached], default=v.size / 2)
            return Move(mid, "via", attached[0][0].layer if attached else via_layers(self.board, v)[0], v.net,
                        round(math.dist(want, v.at), 3), round(d, 3), note, before, after, width, edits, [],
                        fill_cuts=cuts + gcuts, before_w=[t.width for t, _ in attached], after_w=[t.width for t, _ in attached],
                        via_uuid=v.uuid, via_from=tuple(v.at), via_to=c, via_size=v.size, via_drill=v.drill,
                        new_vias=[gv] if gv else [])
        common = max(why, key=why.get) if why else "other copper, pads or holes all around"
        raise ValueError(f"no legal spot for this via within {SNAP_RANGE:g} mm of where you dropped it ({common})")

    # ---- plane edge pull-back ------------------------------------------------------------------------

    def plan_zone(self, uuid: str, edge: int, grab, drop, taken: list["Move"], mid: str) -> Move:
        z = self.zones.get(uuid)
        if z is None or z.outline is None or z.keepout:
            raise ValueError("no such zone")
        if any(uuid in m.edited_uuids for m in taken):
            raise ValueError("this zone is already part of another move; reject that one first")
        if len(z.layers) != 1:
            raise ValueError("only single-layer zones can be reshaped")
        layer = z.layers[0]
        ring = list(z.outline.exterior.coords)[:-1]
        i, j = edge % len(ring), (edge + 1) % len(ring)
        p, q = np.array(ring[i]), np.array(ring[j])
        u = (q - p) / max(np.linalg.norm(q - p), 1e-9)
        n = np.array([-u[1], u[0]])
        mid_pt = Point((p + q) / 2 + n * 0.05)
        if not z.outline.contains(mid_pt):
            n = -n  # point the normal inward
        req = float(np.dot(np.array(drop) - np.array(grab), n))
        if req <= 0.02:
            raise ValueError("plane edges can only be pulled back (dragged inward); pushing out could reach new copper")
        fills = z.fills.get(layer, [])
        fill = unary_union(fills) if fills else Polygon()
        terms = _zone_terminals(self.ctx, z.net, layer, fill) if not fill.is_empty else []
        n_pieces = len(getattr(fill, "geoms", [fill])) if not fill.is_empty else 0
        beside = [g for o in self.all_zones if o is not z and o.net == z.net and not o.keepout and layer in o.fills
                  and not (g := self._zone_fill(o, layer)[0]).is_empty and not fill.is_empty and g.dwithin(fill, TOUCH_MM)]
        joint = [t for o in self.all_zones if beside and o.net == z.net and not o.keepout and layer in o.fills for t in self._zone_fill(o, layer)[1]]
        why = {}
        for s in sorted({round(req * f, 3) for f in np.linspace(0, 1, 81)}, reverse=True):
            if s < 0.02:
                break
            nr = list(ring)
            nr[i] = tuple(p + n * s)
            nr[j] = tuple(q + n * s)
            out = Polygon(nr)
            if not out.is_valid or out.difference(z.outline).area > 1e-3:
                why[s] = "the outline would fold over"
                continue
            new_fill = fill.intersection(out)
            if not fill.is_empty:
                new_fill = shapely.make_valid(new_fill)
                pieces = [g for g in getattr(new_fill, "geoms", [new_fill]) if g.geom_type == "Polygon" and g.area > 1e-3]
                if len(pieces) > n_pieces:
                    why[s] = "the fill would split in two"
                    continue
                if any(tm.difference(new_fill).area > 1e-3 for tm in terms):
                    why[s] = "a pad or via of the net would lose copper"
                    continue
                if beside and (any(not g.dwithin(new_fill, TOUCH_MM) for g in beside)
                               or parted(unary_union([fill, *beside]), unary_union([new_fill, *beside]), joint)):
                    why[s] = f"it would come off the {z.net} pour beside it"
                    continue
            removed = fill.difference(new_fill) if not fill.is_empty else z.outline.difference(out)
            rings = [[(round(x, 3), round(y, 3)) for x, y in g.exterior.coords] for g in getattr(removed, "geoms", [removed])
                     if g.geom_type == "Polygon" and g.area > 1e-3]
            fills_out = [g for g in getattr(new_fill, "geoms", [new_fill]) if g.geom_type == "Polygon" and g.area > 1e-3]
            ze = ZoneEdit(z.uuid, layer, z.net, [(round(x, 6), round(y, 6)) for x, y in out.exterior.coords], rings,
                          round(fill.area, 2), round(new_fill.area, 2) if not fill.is_empty else 0.0, round(s, 3),
                          keyhole(fills_out[0]) if fills_out else [], [keyhole(g) for g in fills_out[1:]])
            note = f"edge pulled back {s:.2f} mm" + ("" if abs(s - req) < 0.03 else f" (you dragged {req:.2f} mm; snapped)")
            note += f"; copper {fill.area:.1f} → {new_fill.area:.1f} mm²" if not fill.is_empty else ""
            return Move(mid, "zone", layer, z.net, round(req, 3), s, note, [[list(c) for c in z.outline.exterior.coords]],
                        [[list(c) for c in out.exterior.coords]], zone=ze)
        common = max(dict.fromkeys(why.values()), key=list(why.values()).count) if why else "no room"
        raise ValueError(f"cannot pull this edge back ({common})")


_NARROWER = re.compile(r"; narrower: [^;·]*")


def taken_from_pours(moves: list["Move"]) -> list[FillCut]:
    """All that these moves take from pours, a plane edge pulled back included."""
    pulled = [FillCut(m.zone.zone_uuid, m.zone.layer, m.zone.net, m.zone.removed, 0.0) for m in moves if m.zone is not None and m.zone.removed]
    return [c for m in moves for c in m.fill_cuts] + pulled


def with_widths(mover: "Mover", m: "Move", taken: list["Move"] = ()) -> "Move":
    """The move, with a sentence in its note for every pour that it leaves a narrower way than the saved board has. ``taken``: the other moves made with it."""
    own = taken_from_pours([m])
    near = [c for c in taken_from_pours(taken) if any((c.net, c.layer) == (o.net, o.layer) and c.geom().dwithin(o.geom(), AROUND_MM + 0.1) for o in own)]
    # only what is this near counts, and nothing else about it changes: planned again, undone or not, most moves need no new look
    key = tuple((m.kind, *[(c.zone_uuid, c.net, c.layer, c.geom().wkb) for c in own])), tuple(sorted((c.net, c.layer, c.geom().wkb) for c in near))
    known = mover.__dict__.setdefault("_told", {})
    if key not in known:
        said = []
        if m.zone is not None and (z := mover.zones.get(m.zone.zone_uuid)) is not None and m.zone.fill:
            said.append(edge_narrowed(mover, z, m.zone, near))
        if m.fill_cuts:
            said.append(narrowed(mover, m.fill_cuts, near))
        known[key] = ", ".join(s for s in said if s)
    note = _NARROWER.sub("", m.note)
    return dataclasses.replace(m, note=f"{note}; narrower: {known[key]}" if known[key] else note)


def with_all_widths(mover: "Mover", moves: list["Move"]) -> list["Move"]:
    """The same for all planned moves: each told with all the others made, since they are written together. ``mover``: of the saved board."""
    return [with_widths(mover, m, [x for x in moves if x is not m]) for m in moves]


def merged_zone_edits(board, moves) -> list[ZoneEdit]:
    """One ZoneEdit per (zone, layer) for these moves together: a plane pull-back's new outline and
    fill, minus every fill cut on that zone and layer. Cuts never change a zone's outline."""
    zones = {z.uuid: z for z in board.zones}
    base: dict = {}
    cuts: dict = {}
    for m in moves:
        if m.kind == "zone" and m.zone is not None:
            base[(m.zone.zone_uuid, m.zone.layer)] = m.zone
        for c in m.fill_cuts:
            cuts.setdefault((c.zone_uuid, c.layer), []).append(c.geom())
    out = []
    for key in list(base) + [k for k in cuts if k not in base]:
        zid, layer = key
        z = zones.get(zid)
        if z is None:
            continue
        pull = base.get(key)
        if pull is not None:
            rings = [r for r in [pull.fill, *pull.more_fills] if r]
            geom = unary_union([Polygon(r).buffer(0) for r in rings]) if rings else Polygon()
            outline = pull.outline
        else:
            geom = unary_union([p for p in z.fills.get(layer, []) if p is not None and not p.is_empty])
            outline = []  # keep the outline: only the fill changes
        before_pieces = [q for q in getattr(geom, "geoms", [geom]) if q.geom_type == "Polygon"]
        if key in cuts:
            geom = geom.difference(unary_union(cuts[key]))
        pieces = [q for q in getattr(geom, "geoms", [geom]) if q.geom_type == "Polygon" and q.area > 1e-3]
        if key in cuts:
            # a cut can leave a sliver that touches no pad or via of the net; KiCad would remove it
            # on refill (and flags it as isolated copper), so it goes now. Islands that were there
            # before stay as they were.
            fed = kept(board, ("feeders", z.net, layer), lambda: _feeders(board, z.net, layer))  # noqa: B023
            had = [bool(fed) and any(q.intersects(f) for f in fed) for q in before_pieces]
            keep = []
            for q in pieces:
                if fed and any(q.intersects(f) for f in fed):
                    keep.append(q)
                elif not any(h and q.intersects(o) for h, o in zip(had, before_pieces)):
                    keep.append(q)  # came from an island that was already unfed
            pieces = keep
        old_area = sum(p.area for p in z.fills.get(layer, []) if p is not None)
        out.append(ZoneEdit(zid, layer, z.net, outline, [], round(old_area, 3), round(sum(q.area for q in pieces), 3), 0.0,
                            keyhole(pieces[0]) if pieces else [], [keyhole(q) for q in pieces[1:]]))
    return out


def _feeders(board, net: str, layer: str) -> list:
    """Pads, vias and track ends of this net on this layer: what keeps a fill island alive."""
    from .board import via_layers

    out = [p.poly for p in board.pads if p.net == net and layer in p.layers]
    out += [Point(v.at).buffer(v.size / 2, quad_segs=8) for v in board.vias if v.net == net and layer in via_layers(board, v)]
    for t in board.tracks:
        if t.net == net and t.layer == layer:
            out += [Point(t.pts[0]).buffer(t.width / 2), Point(t.pts[-1]).buffer(t.width / 2)]
    return out


def touches(move: "Move", hit_uuid: str, mover: "Mover") -> bool:
    """Is this segment (as the mover sees the board) part of the move, or joined to its copper?"""
    if move.kind != "track":
        return False
    if hit_uuid in move.touched:
        return True
    t = mover.tracks.get(hit_uuid)
    if t is None or t.net != move.net or t.layer != move.layer:
        return False
    ends = [tuple(p) for line in move.after for p in (line[0], line[-1])]
    return any(math.dist(e, q) < END_TOL for e in ends for q in (t.pts[0], t.pts[-1]))


def _fold_plane(first: list, then: list) -> list:
    """Plane effect of two drags in a row: the first one's before, the second one's after."""
    rows = {(p["net"], p["layer"]): dict(p) for p in first}
    for p in then:
        k = (p["net"], p["layer"])
        if k in rows:
            rows[k]["after"] = round(rows[k]["after"] + p["after"] - p["before"], 2)
        else:
            rows[k] = dict(p)
    return [r for r in rows.values() if r["before"] >= 0.05 or r["after"] >= 0.05]


def compose(prev: "Move", new: "Move", base: "Mover") -> "Move":
    """One proposal for two drags in a row: ``new`` was planned on the board as ``prev`` leaves it.
    ``base`` sees the board without either. Edits to ``prev``'s own jog segments update them."""
    edits = {e.uuid: e for e in prev.seg_edits}
    added = {n.uuid: n for n in prev.new_segs}
    for e in new.seg_edits:
        if e.uuid in added:
            n = added.pop(e.uuid)
            n2 = dataclasses.replace(n, start=tuple(e.start), end=tuple(e.end))
            added[n2.uuid] = n2
        else:
            edits[e.uuid] = e
    for n in new.new_segs:
        added[n.uuid] = n
    seg_edits = list(edits.values())
    new_segs = list(added.values())
    before = [[list(base.tracks[u].pts[0]), list(base.tracks[u].pts[-1])] for u in edits if u in base.tracks]
    before_w = [base.tracks[u].width for u in edits if u in base.tracks]
    after = [[list(e.start), list(e.end)] for e in seg_edits] + [[list(n.start), list(n.end)] for n in new_segs]
    after_w = [base.tracks[e.uuid].width if e.uuid in base.tracks else prev.width for e in seg_edits] + [n.width for n in new_segs]
    m = Move(prev.id, "track", prev.layer, prev.net, new.requested, new.offset,
             f"{prev.note.split(' · then ')[0]} · then {new.note}",
             before, after, prev.width, seg_edits, new_segs,
             fill_cuts=_recut(base, prev, new, seg_edits, new_segs), steps=prev.steps + 1, before_w=before_w, after_w=after_w,
             plane=_fold_plane(prev.plane, new.plane), plane_gaps=new.plane_gaps)
    return m


def _recut(base: "Mover", prev: "Move", new: "Move", seg_edits, new_segs) -> list:
    """The pour cut-backs for where the copper ends up, worked out again on ``base``: a drag
    back toward where it came from gives the pour back, instead of keeping the first drag's cut.
    If the cut cannot be worked out again (it would be refused), keep both drags' cuts."""
    if not prev.fill_cuts and not new.fill_cuts:
        return []
    groups: dict[tuple, list] = {}
    for e in seg_edits:
        t = base.tracks.get(e.uuid)
        if t is None:
            continue
        groups.setdefault((t.net, t.width), []).append([tuple(e.start), tuple(e.end)])
    for n in new_segs:
        groups.setdefault((n.net, n.width), []).append([tuple(n.start), tuple(n.end)])
    cuts: list = []
    try:
        for (net, width), lines in groups.items():
            c, reason = base._fill_cuts(prev.layer, net, lines, width, [], cuts)
            if reason:
                return prev.fill_cuts + new.fill_cuts
            cuts += c
    except Exception:
        return prev.fill_cuts + new.fill_cuts
    return cuts


def dependents(moves: list["Move"], gone: "Move") -> list["Move"]:
    """Moves after ``gone`` that built on its segments (directly or through each other)."""
    out, seen = [], set(gone.touched)
    after = False
    for m in moves:
        if m is gone:
            after = True
            continue
        if after and m.kind in ("track", "via") and ({e.uuid for e in m.seg_edits} & seen):
            out.append(m)
            seen |= m.touched
    return out
