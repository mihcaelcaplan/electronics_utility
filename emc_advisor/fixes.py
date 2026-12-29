"""Fix previews.

Three additive fixes and one reshape:

- **return vias** beside signal vias that change layer (check 3);
- **I/O ground vias** at the ground pads of cable connectors and TVS/ESD parts (check 4);
- **stitching vias** where ground pours on two layers overlap far from any ground via;
- a **switch-node trim**: a smaller outline for the switch node's own zones (check 5). It never
  adds copper, never changes which items connect, and keeps every pad and via of the net fully
  covered by the copper that covered it before.

A proposed via is only offered when, on the board's own geometry:

- it lies inside the board, keeps the copper-to-edge clearance, and avoids keepout zones;
- on every copper layer it keeps clearance from copper of any other net, and from every pad
  (no via-in-pad, which changes the fab process);
- its hole keeps the hole-to-hole distance from every other hole;
- its centre sits inside ground copper on at least one of the planes the signal references.

KiCad's own DRC then runs on a copy of the board with every proposal added (see ``drc.py``);
a proposal that adds a DRC error is rejected and the planner picks the next spot.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from functools import cached_property, lru_cache
from dataclasses import asdict, dataclass, field

import shapely
import shapely.affinity
import numpy as np
from shapely.geometry import Point
from shapely.ops import unary_union

from . import barrier
from .board import Board, parse_ohms, via_layers
from .coppers import kept
from .findings import Context, Finding
from .roles import is_ic, part_kind
from .stackup import reference_layers
from .way_width import Ways, _width, at_least, corridors, links, needed, polygons, resistances

RETURN_VIA_MM = 1.5  # same limit as check 3 (Altium, kistitch)
REACH_MAX_MM = 2.5  # beyond 1.5 mm a via still helps, but the fix says it falls short
CLEARANCE_FLOOR = 0.2  # mm, never place closer than this even if the board allows less
HOLE_TO_HOLE_FLOOR = 0.25
# what KiCad 9 applies when the project does not say (seen in its DRC, with no project file and with an empty one)
KICAD_DEFAULTS = {"min_copper_edge_clearance": 0.5, "min_hole_clearance": 0.25, "min_hole_to_hole": 0.25, "min_through_hole_diameter": 0.3,
                  "min_via_diameter": 0.5, "min_via_annular_width": 0.1}
KICAD_CLASS_CLEARANCE = 0.2  # mm: its Default net class, likewise
EDGE_MARGIN = 0.05


@dataclass
class Rules:
    clearance: float
    hole_to_hole: float
    edge: float
    via_size: float
    via_drill: float
    source: str
    alternates: list = field(default_factory=list)  # smaller (size, drill) the board already uses
    hole_clearance: float = 0.25  # copper to another item's hole
    track_width: float = 0.0  # least width of a new track

    def hole_gap(self, size: float, drill: float, r: float) -> float:
        """Least centre distance from a new via to a hole of radius ``r``."""
        return max(r + drill / 2 + self.hole_to_hole, r + size / 2 + self.hole_clearance)

    def to_dict(self) -> dict:
        return asdict(self)


def design_rules(board: Board, use_pick: bool = True) -> Rules:
    """Placement rules: the board's own constraints (``.kicad_pro``), never below a safe floor.

    The via size copies the most common ground via already on the board, so new vias look
    like the designer's own; it is raised if it breaks the board's minimum via rules.

    With a fab build picked in Setup, each limit is the stricter of the project's and the fab's.
    """
    r: dict = {}
    pro = board.path.with_suffix(".kicad_pro")
    try:
        r = json.loads(pro.read_text())["board"]["design_settings"]["rules"]
    except Exception:
        pass
    own, fab = bool(r), ""
    r = {**KICAD_DEFAULTS, **r}
    from .project import load_setup

    if build := load_setup(board.path).fab_build:
        from .fab_rules import get_build, placement_rules

        r = placement_rules(r, build)  # the fab only ever raises a limit
        fab = f" · {get_build(build).name} limits"
    # sizes keep KiCad's nm: 0.4572 mm (18 mil) cut to 0.457 is under a minimum of 0.4572
    sizes = Counter((round(v.size, 6), round(v.drill, 6)) for v in board.vias if v.net and _looks_ground(v.net))
    size, drill = sizes.most_common(1)[0][0] if sizes else (0.6, 0.3)

    def legal(sz: float, dr: float) -> bool:
        return (
            dr >= float(r["min_through_hole_diameter"]) - 1e-6
            and sz >= float(r["min_via_diameter"]) - 1e-6
            and sz - dr >= 2 * float(r["min_via_annular_width"]) - 1e-6
        )

    drill = max(drill, float(r["min_through_hole_diameter"]))
    size = max(size, float(r["min_via_diameter"]), drill + 2 * float(r["min_via_annular_width"]))
    used = set(sizes)
    try:
        dims = json.loads(pro.read_text())["board"]["design_settings"].get("via_dimensions", [])
        used |= {(round(d["diameter"], 6), round(d["drill"], 6)) for d in dims if d.get("diameter")}
    except Exception:
        pass
    picked = ""
    try:
        from .project import chosen_parts

        want = (chosen_parts(board.path).get("gnd_via") or {}) if use_pick else {}
        if want and legal(float(want["size"]), float(want["drill"])):
            size, drill, picked = float(want["size"]), float(want["drill"]), " · via size you picked"
    except Exception:
        pass
    alternates = sorted({(a, b) for a, b in used if a < size and legal(a, b)}, reverse=True)
    return Rules(
        clearance=max(CLEARANCE_FLOOR, float(r.get("min_clearance", 0.0))),
        hole_to_hole=max(HOLE_TO_HOLE_FLOOR, float(r["min_hole_to_hole"])),
        edge=max(0.3, float(r["min_copper_edge_clearance"])) + EDGE_MARGIN,
        via_size=round(size, 6),
        via_drill=round(drill, 6),
        source=(f"{pro.name} design rules" if own else "defaults (no design rules found)") + fab + picked,
        alternates=[list(x) for x in alternates],
        hole_clearance=max(HOLE_TO_HOLE_FLOOR, float(r["min_hole_clearance"])),
        track_width=float(r.get("min_track_width") or 0.0),
    )


# shapely draws round corners as polygons inside the true arc: grown by this, one drawn with 8 steps a
# quarter never cuts into it. KiCad measures to the true arc and forgives 0.5 µm
ARC = 1 / math.cos(math.pi / 32)


def class_clearances(board: Board) -> dict[str, float]:
    """Net -> the clearance its net class asks for. "" holds the Default class's, for every net not named."""
    try:
        classes = json.loads(board.path.with_suffix(".kicad_pro").read_text())["net_settings"]["classes"]
        by_name = {c["name"]: float(c["clearance"]) for c in classes if c.get("clearance") is not None}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        by_name = {}
    default = by_name.get("Default", KICAD_CLASS_CLEARANCE)
    return {"": default, **{n: by_name.get(c, default) for n, c in board.netclasses.items()}}


def _looks_ground(net: str) -> bool:
    n = net.upper().lstrip("/")
    return n.startswith(("GND", "AGND", "DGND", "PGND", "VSS")) or n.endswith("GND")


@dataclass
class NewVia:  # noqa: D101
    at: tuple[float, float]
    size: float
    drill: float
    net: str
    layers: tuple[str, str]
    serves: list[str] = field(default_factory=list)  # uuids of the signal vias it gives a return path
    connects: list[str] = field(default_factory=list)  # layers where it lands in ground copper
    reach: float = 0.0  # centre distance to the farthest signal via it serves
    note: str = ""

    @property
    def key(self) -> str:
        return f"{self.net}@{self.at[0]:.3f},{self.at[1]:.3f}/{self.size:.3f}"

    @property
    def uuid(self) -> str:
        """Deterministic, so a DRC result and a later write refer to the same item."""
        h = hashlib.sha1(("emc-advisor:" + self.key).encode()).hexdigest()
        return f"{h[:8]}-{h[8:12]}-4{h[13:16]}-a{h[17:20]}-{h[20:32]}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["key"], d["uuid"] = self.key, self.uuid
        return d


@dataclass
class NewTrack:
    """A short ground track from a pad to a new via (only where no ground pour links them)."""

    start: tuple[float, float]
    end: tuple[float, float]
    width: float
    layer: str
    net: str

    @property
    def key(self) -> str:
        return f"{self.net}:{self.layer}:{self.start[0]:.3f},{self.start[1]:.3f}-{self.end[0]:.3f},{self.end[1]:.3f}/{self.width:.3f}"

    @property
    def uuid(self) -> str:
        h = hashlib.sha1(("emc-advisor:" + self.key).encode()).hexdigest()
        return f"{h[:8]}-{h[8:12]}-4{h[13:16]}-b{h[17:20]}-{h[20:32]}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["key"], d["uuid"] = self.key, self.uuid
        return d


def keyhole(poly) -> list:
    """One ring for a polygon with holes, the way KiCad writes and fractures zone fills: holes are taken left to right, and each is
    joined by a horizontal cut from its leftmost vertex to the nearest edge on its left, split at
    that point. A cut never crosses copper edges or other cuts, and never meets an earlier cut's end."""
    a = shapely.get_coordinates(poly.exterior)[:-1]
    if not poly.exterior.is_ccw:
        a = a[::-1]
    holes = []
    for hole in poly.interiors:
        h = shapely.get_coordinates(hole)[:-1]
        if hole.is_ccw:
            h = h[::-1]  # holes run the other way round
        j = int(np.lexsort((h[:, 1], h[:, 0]))[0])
        holes.append((h[j, 0], h[j, 1], np.concatenate([h[j:], h[: j + 1]])))
    holes.sort(key=lambda t: (t[0], t[1]))
    for x0, y0, h in holes:
        ax, ay = a[:, 0], a[:, 1]
        low = ay <= y0
        k = np.flatnonzero(low[1:] != low[:-1])  # the edges that cross this height
        if low[-1] != low[0]:
            k = np.append(k, len(a) - 1)
        to = (k + 1) % len(a)
        xi = ax[k] + (y0 - ay[k]) * (ax[to] - ax[k]) / (ay[to] - ay[k])
        ok = xi <= x0 + 1e-12
        if not ok.any():  # cannot happen for a hole inside the outline; fall back to the nearest vertex
            i = int(np.argmin(_apart(ax, ay, (x0, y0))))
            a = np.concatenate([a[: i + 1], h, a[i:]])
            continue
        m = int(np.argmax(np.where(ok, xi, -np.inf)))
        i, X = int(k[m]), np.array([[xi[m], y0]])
        nxt = (i + 1) % len(a)
        if math.dist(X[0], a[i]) < 1e-9:
            a = np.concatenate([a[: i + 1], h, a[i:]])
        elif math.dist(X[0], a[nxt]) < 1e-9:
            a = np.concatenate([a[: nxt + 1], h, a[nxt:]])
        else:
            a = np.concatenate([a[: i + 1], X, h, X, a[i + 1 :]])
    ring = [(x, y) for x, y in np.round(a, 6).tolist()]  # KiCad stores nm: keep it, or fills nudge into clearances
    return ring + [ring[0]]


@dataclass
class ZoneEdit:
    """A new outline for one existing zone. ``removed`` is the copper that goes."""

    zone_uuid: str
    layer: str
    net: str
    outline: list  # [(x, y), ...] exterior ring of the new outline
    removed: list  # [[(x, y), ...], ...] rings of the copper removed (for the preview)
    old_area: float
    new_area: float
    width: float
    fill: list = field(default_factory=list)  # exterior ring of the copper that stays
    more_fills: list = field(default_factory=list)  # further fill islands (plane pull-backs), rings

    @cached_property
    def key(self) -> str:
        if not self.outline:  # a fill-only cut: the layer and the copper left tell two of them apart
            h = hashlib.sha1(repr([[*map(tuple, _to(np.array(r, dtype=float).reshape(-1, 2), 4).tolist())] for r in [self.fill, *self.more_fills]]).encode()).hexdigest()
            return f"zone:{self.zone_uuid}:{self.layer}:{h[:12]}"
        return f"zone:{self.zone_uuid}:{self.width:.2f}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["key"] = self.key
        return d


@dataclass
class FixPlan:
    finding_id: str
    kind: str
    summary: str
    vias: list[NewVia]
    unplaced: list[dict]  # targets with no legal spot: {uuid, at, reason, blocked_by (see Placer.blockers)}, for stitching also area_mm2
    metric_name: str
    before: float
    after: float
    unit: str
    tracks: list[NewTrack] = field(default_factory=list)
    variants: list[dict] = field(default_factory=list)  # zone trims: {label, width, note, edits, after}
    chosen: int = 0
    drc: str = "pending"  # pending | passed
    drc_notes: list[str] = field(default_factory=list)
    also: dict | None = None  # stitching: the other of its two numbers, {metric_name, before, after, unit}
    density: dict | None = None  # stitching: what the slider needs, see ``plan_stitching``

    @property
    def zone_edits(self) -> list[ZoneEdit]:
        return self.variants[self.chosen]["edits"] if self.variants else []

    def keys(self, variant: int | None = None) -> list[str]:
        v = self.chosen if variant is None else variant
        zone = [e.key for e in self.variants[v]["edits"]] if self.variants else []
        return [x.key for x in self.vias] + [t.key for t in self.tracks] + zone

    @property
    def empty(self) -> bool:
        return not (self.vias or self.tracks or self.variants)

    def to_dict(self) -> dict:
        return {
            "finding_id": self.finding_id,
            "kind": self.kind,
            "summary": self.summary,
            "vias": [v.to_dict() for v in self.vias],
            "tracks": [t.to_dict() for t in self.tracks],
            "variants": [
                {**{k: v for k, v in var.items() if k != "edits"}, "edits": [e.to_dict() for e in var["edits"]]} for var in self.variants
            ],
            "chosen": self.chosen,
            "unplaced": self.unplaced,
            "metric_name": self.metric_name,
            "before": round(self.before, 2),
            "after": round(self.after, 2),
            "unit": self.unit,
            "also": self.also,
            "density": self.density,
            "drc": self.drc,
            "drc_notes": self.drc_notes,
        }


class _Items:
    """Copper items with an index: ``rows`` of (shape, net, is it a pad, clearance its net class or zone asks for, core).

    ``core`` is a stadium that lies inside the shape, (x0, y0, x1, y1, radius) or None: a point too close to that is too close
    to the item, which numpy can tell for many items and points at once."""

    def __init__(self, rows: list):
        self.geoms = np.array([r[0] for r in rows] + [None], dtype=object)[:-1]
        self.nets = np.array([r[1] for r in rows] + [None], dtype=object)[:-1]
        self.ispad = np.array([r[2] for r in rows], dtype=bool)
        self.clear = np.array([r[3] for r in rows], dtype=float)
        self.most = float(self.clear.max(initial=0.0))
        self.tree = shapely.STRtree(self.geoms)
        cores = np.array([r[4] or (0, 0, 0, 0, -1) for r in rows], dtype=float).reshape(-1, 5)
        self.a, self.b, self.r = cores[:, :2], cores[:, 2:4], cores[:, 4]


OPEN_MM = 0.1  # the squares of ``Placer.open_near``
MASK_OPEN_MM = 0.05  # own choice: a new via's ring stays this far from a mask opening that is no pad's, beyond the board's own mask expansion


def _uncovered(x, y, a, b, keep) -> np.ndarray:
    """The indices of the points that are at least ``keep`` from each stretch a-b."""
    left, d = np.arange(len(x)), b - a
    dd, mid = np.maximum((d**2).sum(axis=1), 1e-12), np.array([(x.min() + x.max()) / 2, (y.min() + y.max()) / 2])
    u = np.clip(((mid - a) * d).sum(axis=1) / dd, 0.0, 1.0)
    order = np.argsort(np.hypot(*(mid - a - u[:, None] * d).T) - keep)  # those that cover most of this place first
    a, d, dd, keep = a[order], d[order], dd[order], keep[order] ** 2
    for k in range(0, len(a), 12):
        s = slice(k, k + 12)
        px, py = x[left][:, None] - a[s, 0], y[left][:, None] - a[s, 1]
        u = np.clip((px * d[s, 0] + py * d[s, 1]) / dd[s], 0.0, 1.0)
        left = left[~(((px - u * d[s, 0]) ** 2 + (py - u * d[s, 1]) ** 2) < keep[s]).any(axis=1)]
        if not len(left):
            break
    return left


class _Grown:
    """Pours grown outwards: ``rows`` of (polygon, by how much). A pour has thousands of holes, round every pad, via and trace of another net, and
    growing it as one shape takes longer than linear. But a centre lies in one hole only: so each is made smaller by itself, once a centre in it is asked about."""

    def __init__(self, rows: list):
        self.outer = [shapely.Polygon(q.exterior).buffer(by, quad_segs=8) for q, by in rows]
        for q in self.outer:
            shapely.prepare(q)
        self.holes = np.array([shapely.Polygon(h) for q, _ in rows for h in q.interiors] + [None], dtype=object)[:-1]
        self.of = np.array([i for i, (q, _) in enumerate(rows) for _ in q.interiors], dtype=int)
        self.by = np.array([by for _, by in rows], dtype=float)
        self.tree, self.left = shapely.STRtree(self.holes), np.full(len(self.holes), None, dtype=object)

    def over(self, xs, ys) -> np.ndarray:
        """Which of these points lie in one of the grown pours?"""
        inside = np.array([shapely.contains_xy(q, xs, ys) for q in self.outer])  # but for the holes
        at = np.flatnonzero(inside.any(axis=0))
        p, h = self.tree.query(shapely.points(xs[at], ys[at]))
        p = at[p]
        new = np.unique(h[shapely.is_missing(self.left[h])])
        self.left[new] = shapely.buffer(self.holes[new], -self.by[self.of[new]], quad_segs=8)
        shapely.prepare(self.left[new])
        free = shapely.contains_xy(self.left[h], xs[p], ys[p])
        inside[self.of[h[free]], p[free]] = False
        return inside.any(axis=0)


def _tiles(xs, ys, ok, side: float = 6.0):
    """The indices of the centres in ``ok``, a few mm of board at a time, so that each lot is compared with what is near it only."""
    idx = np.flatnonzero(ok)
    if len(idx) < 3000:
        return [idx] if len(idx) else []
    tile = np.floor(xs[idx] / side).astype(np.int64) * 1_000_003 + np.floor(ys[idx] / side).astype(np.int64)
    order = np.argsort(tile, kind="stable")
    return np.split(idx[order], np.flatnonzero(np.diff(tile[order])) + 1)


def _to(x, digits: int) -> np.ndarray:
    """Python's ``round`` for many numbers at once: numpy rounds a number that lies all but halfway differently."""
    out, y = np.round(x, digits), np.abs(x) * 10**digits
    half = np.abs(y - np.floor(y) - 0.5) < 1e-4
    out[half] = [round(v, digits) for v in np.asarray(x)[half].tolist()]
    return out


def _cores(shapes: list) -> list:
    """A stadium inside each of these pads, along the box around it; None where the shape does not hold it."""
    out: list = [None] * len(shapes)
    boxes = shapely.oriented_envelope(np.array(shapes + [None], dtype=object)[:-1])
    k = np.flatnonzero((shapely.get_type_id(boxes) == 3) & (shapely.get_num_coordinates(boxes) == 5))
    if not len(k):
        return out
    c = shapely.get_coordinates(boxes[k]).reshape(-1, 5, 2)[:, :4]
    u, v = np.linalg.norm(c[:, 1] - c[:, 0], axis=1), np.linalg.norm(c[:, 2] - c[:, 1], axis=1)
    turn = v > u + 1e-9
    c[turn] = np.roll(c[turn], -1, axis=1)  # c0-c1 is now a long side
    r = np.minimum(u, v) / 2
    p, q = (c[:, 0] + c[:, 3]) / 2, (c[:, 1] + c[:, 2]) / 2
    way = (q - p) / np.maximum(np.maximum(u, v), 1e-9)[:, None] * r[:, None]
    a, b, r = p + way, q - way, r * 0.97  # drawn round ends lie a little inside the true arc
    drawn = shapely.buffer(shapely.linestrings(np.stack([a, b], axis=1)), r / math.cos(math.pi / 32), quad_segs=8)
    for i, held in enumerate(shapely.contains([shapes[i] for i in k], drawn)):
        if held and r[i] > 0:
            out[k[i]] = (*a[i], *b[i], r[i])
    return out


class Placer:
    """Where a new through via may legally go, built once per board.

    Every obstacle is kept per copper layer with its net. For one signal via the planner asks
    for the *legal region* of via centres in a small window, then tests all candidate points
    against it at once, which keeps planning to a few milliseconds per via.
    """

    def __init__(self, ctx: Context, rules: Rules):
        self.ctx, self.rules = ctx, rules
        self.classes = class_clearances(ctx.board)
        # the obstacles are the same for every plan, role and setting: they stay with the board
        self._asked = ("obstacles", tuple(sorted(self.classes.items())))
        self.__dict__.update(kept(ctx.board, self._asked, lambda: self._obstacles(ctx.board)))
        self._ground: dict[tuple[str, str], object] = {}

    def _obstacles(self, b: Board) -> dict:
        """The attributes of a placer that depend on nothing but the board and its net classes; read only but for the memory in ``_told``."""
        before = set(self.__dict__)
        self.cu = b.copper_layers
        self.span = (self.cu[0], self.cu[-1])
        geoms: dict[str, list] = {l: [] for l in self.cu}
        nets: dict[str, list] = {l: [] for l in self.cu}
        ispad: dict[str, list] = {l: [] for l in self.cu}
        uids: dict[str, list] = {l: [] for l in self.cu}

        def add(layer, g, net, pad=False, uid=""):
            if layer in geoms and g is not None and not g.is_empty:
                geoms[layer].append(g)
                nets[layer].append(net)
                ispad[layer].append(pad)
                uids[layer].append(uid)

        round_cores = {}
        straight = [t for t in b.tracks if len(t.pts) == 2]
        lines = shapely.linestrings(np.array([t.pts for t in straight], dtype=float).reshape(-1, 2, 2))
        drawn = dict(zip(map(id, straight), shapely.buffer(lines, np.array([t.width / 2 for t in straight]), quad_segs=4)))
        for t in b.tracks:
            g = drawn[id(t)] if id(t) in drawn else t.line.buffer(t.width / 2, quad_segs=4)
            add(t.layer, g, t.net, uid=t.uuid)
            if len(t.pts) == 2 and t.layer in geoms:
                round_cores[id(g)] = (*t.pts[0], *t.pts[1], t.width / 2 * math.cos(math.pi / 16) - 1e-6)
        for p in [*b.pads, *b.loose]:
            for l in p.layers:
                add(l, p.poly, p.net, pad=True)  # any pad is an obstacle for a via (no via-in-pad)
        rounds = shapely.buffer(shapely.points(np.array([v.at for v in b.vias], dtype=float).reshape(-1, 2)), np.array([v.size / 2 for v in b.vias]), quad_segs=6)
        for v, g in zip(b.vias, rounds):
            if any(l in geoms for l in via_layers(b, v)):  # only a shape that is kept has an id of its own
                round_cores[id(g)] = (*v.at, *v.at, v.size / 2 * math.cos(math.pi / 24) - 1e-6)
            for l in via_layers(b, v):
                add(l, g, v.net, uid=v.uuid)
        for z in b.zones:
            if z.graphic:  # copper drawn as a shape: KiCad never refills it, so it stands like a track and gives way to nothing
                for l, polys in z.fills.items():
                    for poly in polys:
                        add(l, poly, z.net, uid=z.uuid)
        self.drawn = {id(p.poly) for p in b.drawn}
        # a clearance set on a pad or its footprint is KiCad's for that pad whatever the net classes say. It is kept where it asks for more
        own = {id(p.poly): p.clearance for p in b.pads if p.clearance > 0}
        clear: dict[str, list] = {l: [max(self.class_clearance(n), own.get(id(g), 0.0)) for g, n in zip(geoms[l], nets[l])] for l in self.cu}
        n_items = {l: len(geoms[l]) for l in self.cu}  # everything after these is pour fill
        for z in b.zones:
            if z.keepout or z.graphic:
                continue
            for l, polys in z.fills.items():
                for poly in polys:
                    if l in geoms and poly is not None and not poly.is_empty:
                        add(l, poly, z.net)
                        clear[l].append(max(z.clearance, self.class_clearance(z.net)))
        self.trees = {l: shapely.STRtree(geoms[l]) for l in self.cu}
        self.geoms = {l: np.array(geoms[l], dtype=object) for l in self.cu}
        self.nets = {l: np.array(nets[l], dtype=object) for l in self.cu}
        self.ispad = {l: np.array(ispad[l], dtype=bool) for l in self.cu}
        self.uids = {l: np.array(uids[l], dtype=object) for l in self.cu}  # track or via uuid of each item ("" for others)
        self.clear = {l: np.array(clear[l], dtype=float) for l in self.cu}  # per item: what its net class or its zone asks for
        self.isfill = {l: np.arange(len(geoms[l])) >= n_items[l] for l in self.cu}
        self.big = {l: self.isfill[l] & (shapely.area(self.geoms[l]) >= 20) if len(geoms[l]) else self.isfill[l] for l in self.cu}
        # small items (tracks, pads, vias) in their own index; big pours are tested as shapes
        # (a big pad is no pour: it never gives way)
        # small items: all layers in one index, since a through via must clear them all. What stays (tracks, pads, vias, drawn
        # copper; a pad or via counts once, not once per layer) apart from the small fills, which may give way
        core = {}  # id of a shape -> its core (see _Items)
        for i, g in enumerate(pads := [p.poly for p in [*b.pads, *b.loose] if not p.poly.is_empty]):
            core[id(g)] = i
        core = {k: found[i] for k, i in core.items()} if (found := _cores(pads)) else {}
        core |= round_cores
        firm, soft = {}, []
        for l in self.cu:
            for i, g in enumerate(geoms[l]):
                if i < n_items[l]:
                    firm.setdefault((id(g), nets[l][i], ispad[l][i]), (g, nets[l][i], ispad[l][i], clear[l][i], core.get(id(g))))
                elif g.area < 20:
                    soft.append((g, nets[l][i], False, clear[l][i], None))
        self.firm, self.soft = _Items(list(firm.values())), _Items(soft)

        holes = [(v.at, v.drill / 2) for v in b.vias]
        asks = [0.0] * len(holes)  # per hole: the clearance set on its pad or footprint
        self.hole_owner = [v.uuid for v in b.vias]  # the via each hole belongs to ("" for pads and footprint holes)
        for p in b.pads:
            if p.kind in ("thru_hole", "np_thru_hole"):
                if p.drill:
                    r = p.drill / 2
                else:
                    x0, y0, x1, y1 = p.poly.bounds
                    r = min(x1 - x0, y1 - y0) / 2
                holes.append((p.at, r))
                asks.append(p.clearance)
        for fp in b.footprints:
            holes.extend(fp.holes)
            asks += [fp.clearance] * len(fp.holes)
        self._hole_asks = np.array(asks, dtype=float)
        self.hole_owner += [""] * (len(holes) - len(self.hole_owner))
        self.holes = holes
        self.hole_tree = shapely.STRtree([Point(h[0]) for h in holes]) if holes else None
        self._hole_at, self._hole_r = np.array([h[0] for h in holes], dtype=float).reshape(-1, 2), np.array([h[1] for h in holes], dtype=float)
        areas = [(z.outline, z.layers, z.bans) for z in b.zones if z.keepout and z.outline is not None] + b.part_keepouts
        self.keepouts = unary_union([g for g, _, no in areas if "vias" in no])
        # a via's ring is copper on both outer layers, and each side's mask is open where ``Board.mask_open`` says so: a text, a shape drawn
        # there. A ring under one would lie bare in an opening meant for something else, and bridge it to whatever else it bares
        reach = max(b.mask[1], 0.0) + MASK_OPEN_MM
        self.mask_open = unary_union([g.buffer(reach, quad_segs=4) for _, g, _ in b.mask_open])
        # per copper layer, for copper that lies on one side only (a track, the pad of a new part): the openings of that side's mask
        self.mask_on = {l: unary_union([g.buffer(reach, quad_segs=4) for m, g, _ in b.mask_open if m == l.replace(".Cu", ".Mask")]) for l in self.cu}
        self.no_tracks = {l: unary_union([g for g, on, no in areas if l in on and "tracks" in no]) for l in self.cu}
        self.bare_holes = [h for fp in b.footprints for h in fp.holes]  # non-plated: no copper around them to keep a track away
        self.outline = b.outline
        yards = [shapely.box(*fp.bbox) for fp in b.footprints if fp.bbox]
        self.courtyards = unary_union(yards) if yards else None
        # what is told of an item that is in the way: (kind, layer, net, part) -> its number, each item's number (-1: not asked yet) and uuid
        self._told: dict[tuple, int] = {}
        self._codes = {l: np.full(len(geoms[l]), -1) for l in self.cu}
        self._ids = {l: np.full(len(geoms[l]), "", dtype=object) for l in self.cu}
        self._pad_of = {id(p.poly): p for p in [*b.pads, *b.loose]}
        self._via_ids = {v.uuid for v in b.vias if v.uuid}
        return {k: v for k, v in self.__dict__.items() if k not in before}

    def class_clearance(self, net: str) -> float:
        return self.classes.get(net, self.classes[""])

    def hole_gap(self, i: int, size: float, drill: float) -> float:
        """Least centre distance from a new via to hole ``i``: the board's rules, and the clearance set on the hole's own pad or footprint."""
        r = self.holes[i][1]
        return max(self.rules.hole_gap(size, drill, r), r + size / 2 + float(self._hole_asks[i]))

    def gaps(self, layer: str, idx, net: str):
        """How far ``net`` copper must stay from each of these items: the strictest of the board, both net classes and the zone."""
        return np.maximum(self.clear[layer][idx], max(self.rules.clearance, self.class_clearance(net)))

    def most(self, layer: str, net: str) -> float:
        return max(self.rules.clearance, self.class_clearance(net), float(self.clear[layer].max(initial=0.0)))

    def ground_fill(self, layer: str, net: str):
        k = (layer, net)
        if k not in self._ground:
            g = self.ctx.fill(layer, frozenset([net]))
            shapely.prepare(g)
            self._ground[k] = g
        return self._ground[k]

    def inner(self, R: float):
        """Board area where a via of radius ``R`` keeps the copper-to-edge clearance."""
        less = R + self.rules.edge
        return kept(self.ctx.board, ("inside", less), lambda: self.outline.buffer(-less, quad_segs=8) if self.outline is not None else None)

    def region(self, center, reach: float, net: str, size: float, drill: float, extra: list[NewVia],
               fills_give_way: bool = False, ignore: frozenset = frozenset()):
        """Legal centres for a ``net`` via of ``size``/``drill`` within ``reach`` of ``center``.

        With ``fills_give_way``, other nets' pour fills are not obstacles: the caller cuts them back
        around the via (as KiCad's refill would). Items whose uuid is in ``ignore`` (a via being
        moved, and its segments) are not obstacles either, nor is that via's own hole."""
        R, hd = size / 2, drill / 2
        win = Point(center).buffer(reach + 0.05, quad_segs=16)
        allowed = win
        inner = self.inner(R)
        if inner is not None:
            allowed = allowed.intersection(inner)
        far = R + max(self.most(l, net) for l in self.cu)
        probe = win.buffer(far)
        blocks, grow = [], []
        for l in self.cu:
            idx = self.trees[l].query(probe)
            if len(idx):
                keep = (self.nets[l][idx] != net) | self.ispad[l][idx]
                if fills_give_way:
                    keep &= ~self.isfill[l][idx]
                if ignore:
                    keep &= ~np.isin(self.uids[l][idx], list(ignore))
                blocks.extend(self.geoms[l][idx][keep])
                # a pad keeps the board's clearance from a via of its own net too: no via in pad
                grow.extend(R + np.where(self.nets[l][idx] != net, self.gaps(l, idx, net), self.rules.clearance)[keep])
        # clip big pours to the window first: buffering a whole plane is what costs time
        clip = probe.buffer(0.1)
        blocks = [b if b.area < 20 else b.intersection(clip) for b in blocks]
        forbidden = [shapely.union_all(shapely.buffer(np.array(blocks, dtype=object), np.array(grow) * ARC, quad_segs=8))] if blocks else []
        if self.hole_tree is not None:
            for i in self.hole_tree.query(win.buffer(2.0)):
                if ignore and self.hole_owner[int(i)] in ignore:
                    continue
                c, r = self.holes[int(i)]
                forbidden.append(Point(c).buffer(self.hole_gap(int(i), 2 * R, 2 * hd) * ARC, quad_segs=8))
        for v in extra:
            forbidden.append(Point(v.at).buffer((v.drill / 2 + hd + self.rules.hole_to_hole) * ARC, quad_segs=8))
            # never overlap another new via; another net's keeps the copper clearance too
            forbidden.append(Point(v.at).buffer(v.size / 2 + R + (self.rules.clearance if v.net != net else 0.0), quad_segs=8))
        if not self.keepouts.is_empty:
            forbidden.append(self.keepouts.buffer(R))
        if not self.mask_open.is_empty:
            forbidden.append(self.mask_open.buffer(R))
        wall = barrier.keep_out(self.ctx, net)
        if not wall.is_empty:
            forbidden.append(wall.buffer(R))
        if forbidden:
            allowed = allowed.difference(unary_union(forbidden))
        return allowed

    def _pours(self, layer: str, net: str, R: float) -> _Grown | None:
        """The big pours of other nets, each grown by what a via of radius ``R`` must keep from it."""
        key = (layer, net, round(R, 4))
        cache = self.__dict__.setdefault("_pour_cache", {})
        if key not in cache:
            cache[key] = kept(self.ctx.board, ("grown pours", *self._asked, layer, net, R, self.rules.clearance), lambda: self._grow(layer, net, R))
        return cache[key]

    def _grow(self, layer: str, net: str, R: float) -> _Grown | None:
        by_gap: dict[float, list] = {}
        idx = np.flatnonzero(self.big[layer])
        for i, gap in zip(idx, self.gaps(layer, idx, net)):
            if self.nets[layer][i] != net:
                by_gap.setdefault(round(float(gap), 6), []).append(self.geoms[layer][i])
        return _Grown([(q, (R + gap) * ARC) for gap, g in by_gap.items() for q in polygons(shapely.union_all(g))]) if by_gap else None

    def _grown(self, what: str, net: str, R: float):
        """The keep-out areas, the mask openings that are no pad's, or the wall and rings of ``barrier``, grown by a via's radius."""
        key = (what, net, R)
        cache = self.__dict__.setdefault("_grown_cache", {})
        if key not in cache:
            g = self.keepouts if what == "keepouts" else self.mask_open if what == "mask" else barrier.keep_out(self.ctx, net)
            cache[key] = None if g.is_empty else g.buffer(R)
            if cache[key] is not None:
                shapely.prepare(cache[key])
        return cache[key]

    def legal_points(self, xs, ys, net: str, size: float, drill: float, extra: list[NewVia] = (), fills_give_way: bool = False):
        """Vectorised: which of these centres can take a ``net`` via, next to the new vias in ``extra``.
        ``fills_give_way`` as in ``region``."""
        ok = self.firm_points(xs, ys, net, size, drill, extra)
        return ok if fills_give_way else self.fill_points(xs, ys, net, size, ok)

    def firm_points(self, xs, ys, net: str, size: float, drill: float, extra: list[NewVia] = (), ok=None):
        """``legal_points`` with every pour giving way: what stays in the way whatever a refill does. Only centres in ``ok``."""
        R, hd = size / 2, drill / 2
        ok = np.ones(len(xs), bool) if ok is None else ok.copy()
        inner = self.inner(R)
        if inner is not None:
            ok &= shapely.contains_xy(inner, xs, ys)
        for area in (self._grown("keepouts", "", R), self._grown("mask", "", R), self._grown("barrier", net, R)):
            if area is not None:
                ok &= ~shapely.contains_xy(area, xs, ys)
        x0, y0, x1, y1 = (xs.min(), ys.min(), xs.max(), ys.max()) if len(xs) else (0, 0, 0, 0)
        for v in extra:
            keep = max(v.drill / 2 + hd + self.rules.hole_to_hole, v.size / 2 + R + (self.rules.clearance if v.net != net else 0.0))
            if x0 - keep - 1e-3 < v.at[0] < x1 + keep + 1e-3 and y0 - keep - 1e-3 < v.at[1] < y1 + keep + 1e-3:
                ok &= _apart(xs, ys, v.at) >= keep
        ok = self._clear_of(self.firm, ok, xs, ys, net, R)  # before the holes: most of them lie in copper that is in the way as well
        if self.hole_tree is not None:
            most = self.rules.hole_gap(size, drill, float(self._hole_r.max())) + float(self._hole_asks.max(initial=0.0))
            for idx in _tiles(xs, ys, ok):
                x, y = xs[idx], ys[idx]
                h = self.hole_tree.query(shapely.box(x.min() - most, y.min() - most, x.max() + most, y.max() + most))
                if not len(h):
                    continue
                gap = np.array([self.hole_gap(i, size, drill) for i in h.tolist()])
                d = np.hypot(x[:, None] - self._hole_at[h, 0], y[:, None] - self._hole_at[h, 1])
                bad = d < gap
                for a, b in np.argwhere(np.abs(d - gap) < 1e-9):  # too close to call for hypot
                    bad[a, b] = math.dist(self._hole_at[h[b]], (x[a], y[a])) < gap[b]
                ok[idx[bad.any(axis=1)]] = False
        return ok

    def open_near(self, at, reach: float, net: str, size: float):
        """Within ``reach`` of ``at``, cut into small squares: a function that says of centres whether a ``net`` via this large or larger may stand
        there at best. It is no in every square that lies wholly over the cores of what stays. One look for all sizes tried around one place."""
        R, it, n = size / 2, self.firm, math.ceil(2 * reach / OPEN_MM)
        least, x0, y0 = max(self.rules.clearance, self.class_clearance(net)), at[0] - n * OPEN_MM / 2, at[1] - n * OPEN_MM / 2
        far = reach + OPEN_MM + R + max(least, it.most)
        i = it.tree.query(shapely.box(at[0] - far, at[1] - far, at[0] + far, at[1] + far))
        i = i[((it.nets[i] != net) | it.ispad[i]) & (it.r[i] > 0)]
        keep = it.r[i] + R + np.where(it.nets[i] != net, np.maximum(it.clear[i], least), self.rules.clearance) - 1e-3 - OPEN_MM * 0.7072
        a, b, free, side = it.a[i], it.b[i], np.zeros((n, n), bool), 18
        gx, gy = x0 + (np.arange(n) + 0.5) * OPEN_MM, y0 + (np.arange(n) + 0.5) * OPEN_MM
        lo, hi = np.minimum(a, b) - keep[:, None], np.maximum(a, b) + keep[:, None]
        for p, q in ((p, q) for p in range(0, n, side) for q in range(0, n, side)):  # block by block, each with what reaches it
            cx, cy = gx[p : p + side], gy[q : q + side]
            k = (keep > 0) & (lo[:, 0] < cx[-1]) & (hi[:, 0] > cx[0]) & (lo[:, 1] < cy[-1]) & (hi[:, 1] > cy[0])
            left = np.zeros(len(cx) * len(cy), bool)
            left[_uncovered(np.repeat(cx, len(cy)), np.tile(cy, len(cx)), a[k], b[k], keep[k])] = True
            free[p : p + side, q : q + side] = left.reshape(len(cx), len(cy))
        cell = lambda v, v0: np.clip(np.floor((v - v0) / OPEN_MM).astype(int), 0, n - 1)  # noqa: E731
        return lambda xs, ys: free[cell(xs, x0), cell(ys, y0)]

    def fill_points(self, xs, ys, net: str, size: float, ok=None):
        """Which of these centres keep clear of the other nets' pours as they are now. Only centres in ``ok``."""
        R, ok = size / 2, np.ones(len(xs), bool) if ok is None else ok.copy()
        for l in self.cu:  # each layer only looks at what the ones before it left
            idx = np.flatnonzero(ok)
            if not len(idx):
                return ok
            if (pours := self._pours(l, net, R)) is not None:
                ok[idx] &= ~pours.over(xs[idx], ys[idx])
        return self._clear_of(self.soft, ok, xs, ys, net, R)

    def _clear_of(self, items: _Items, ok, xs, ys, net: str, R: float):
        """``ok`` without the centres too close to one of ``items``. Most fall to the quick test against the items' cores; only
        those left are measured against the shapes themselves."""
        if not len(items.geoms):
            return ok
        least = max(self.rules.clearance, self.class_clearance(net))
        far = R + max(least, items.most)
        # how close each of these items lets a via centre come
        reach = lambda i: R + np.where(items.nets[i] != net, np.maximum(items.clear[i], least), self.rules.clearance) - 1e-4  # noqa: E731
        for idx in _tiles(xs, ys, ok):
            x, y = xs[idx], ys[idx]
            near = items.tree.query(shapely.box(x.min() - far, y.min() - far, x.max() + far, y.max() + far))
            near = near[(items.nets[near] != net) | items.ispad[near]]
            if not len(near):
                continue
            quick, hit = near[items.r[near] > 0], np.ones(len(x), bool)
            hit[_uncovered(x, y, items.a[quick], items.b[quick], items.r[quick] + reach(quick) - 1e-6)] = False
            ok[idx[hit]] = False
        idx = np.flatnonzero(ok)
        if len(idx):
            x, y = xs[idx], ys[idx]
            pi, gi = items.tree.query(shapely.box(x - far, y - far, x + far, y + far))
            other = items.nets[gi] != net
            pi, gi = pi[k := other | items.ispad[gi]], gi[k]
            shapely.prepare(items.geoms[np.unique(gi)])
            ok[idx[pi[shapely.dwithin(items.geoms[gi], shapely.points(x[pi], y[pi]), reach(gi))]]] = False
        return ok

    def track_ok(self, a, b, width: float, layer: str, net: str) -> bool:
        """A ground track from a to b on ``layer`` keeps clearance from other nets' copper."""
        line = shapely.LineString([a, b])
        idx = self.trees[layer].query(line, predicate="dwithin", distance=width / 2 + self.most(layer, net))
        idx = idx[self.nets[layer][idx] != net]
        if np.any(shapely.distance(line, self.geoms[layer][idx]) < width / 2 + self.gaps(layer, idx, net) - 1e-4):
            return False
        if any(line.distance(Point(c)) < width / 2 + r + self.rules.hole_clearance for c, r in self.bare_holes):
            return False
        if not self.no_tracks[layer].is_empty and self.no_tracks[layer].distance(line) < width / 2:
            return False
        if not self.mask_on[layer].is_empty and self.mask_on[layer].distance(line) < width / 2:
            return False
        if barrier.keep_out(self.ctx, net).distance(line) < width / 2:
            return False
        g = line.buffer(width / 2 + self.rules.clearance - 1e-4, quad_segs=4)
        if self.outline is not None and self.outline.boundary.distance(g) < self.rules.edge - self.rules.clearance:
            return False
        return True

    def tracks_ok(self, a, ends: list, width: float, layer: str, net: str) -> np.ndarray:
        """``track_ok`` from a to each of ``ends``, with one query for all of them."""
        if not ends:
            return np.zeros(0, dtype=bool)
        lines = shapely.linestrings([[a, b] for b in ends])
        ok = np.ones(len(ends), dtype=bool)
        x0, y0, x1, y1 = shapely.total_bounds(lines)
        m = width / 2 + self.most(layer, net) + 0.1
        near = shapely.box(x0 - m, y0 - m, x1 + m, y1 + m)
        idx = self.trees[layer].query(near)
        idx = idx[self.nets[layer][idx] != net]
        if len(idx):  # of a large pour only what lies here is measured
            here = np.array([g if shapely.get_num_coordinates(g) < 60 else g.intersection(near) for g in self.geoms[layer][idx]], dtype=object)
            ok &= ~(shapely.distance(lines[:, None], here[None, :]) < width / 2 + self.gaps(layer, idx, net) - 1e-4).any(axis=1)
        for c, r in self.bare_holes:
            ok &= shapely.distance(lines, Point(c)) >= width / 2 + r + self.rules.hole_clearance
        if not self.no_tracks[layer].is_empty:
            ok &= shapely.distance(lines, self.no_tracks[layer]) >= width / 2
        if not self.mask_on[layer].is_empty:
            ok &= shapely.distance(lines, self.mask_on[layer]) >= width / 2
        ok &= ~(shapely.distance(lines, barrier.keep_out(self.ctx, net)) < width / 2)  # nan where there is none
        if self.outline is not None:
            wide = shapely.buffer(lines, width / 2 + self.rules.clearance - 1e-4, quad_segs=4)
            ok &= shapely.distance(wide, self.outline.boundary) >= self.rules.edge - self.rules.clearance
        return ok

    def on_the_way(self, a, b, layer: str, net: str) -> list[dict]:
        """What keeps a narrow track of ``net`` from running from a to b, as ``blockers`` says it. Pads count as well as pours."""
        line = shapely.LineString([a, b])
        idx = self.trees[layer].query(line, predicate="dwithin", distance=self.most(layer, net))
        idx = idx[self.nets[layer][idx] != net]
        short = self.gaps(layer, idx, net) - shapely.distance(line, self.geoms[layer][idx])
        out: dict[tuple, dict] = {}
        pads = {id(p.poly): p for p in [*self.ctx.board.pads, *self.ctx.board.loose]}
        for i, miss in sorted(zip(idx.tolist(), short.tolist()), key=lambda x: -x[1]):
            pad = pads.get(id(self.geoms[layer][i])) if self.ispad[layer][i] else None
            kind = ("drawing" if pad and pad.kind == "drawn" else "pad") if self.ispad[layer][i] else "pour" if self.isfill[layer][i] else "trace"
            b_ = {"kind": kind, "layer": layer, "net": str(self.nets[layer][i]), "part": f"{pad.footprint}.{pad.number}" if pad else "",
                  "uuid": pad.uuid if pad else str(self.uids[layer][i]), "missing_mm": round(float(miss), 2)}
            if miss > 1e-3:
                out.setdefault((kind, b_["net"], b_["part"]), b_)
        return list(out.values())

    def blockers(self, at, net: str, size: float, drill: float) -> list[dict]:
        """What keeps a ``net`` via from this centre, worst first: ``{"kind", "layer", "net", "part", "uuid", "missing_mm"}``.
        ``missing_mm`` is how much farther away it would have to be. The same rules as ``region``."""
        return self.blockers_at([at], net, size, drill)[0]

    def _in_the_way(self, ats: list, net: str, size: float, drill: float) -> tuple:
        """What keeps a ``net`` via from each of these centres, as rows: (which centre, how much is missing, what: a number in ``_told``, its uuid)."""
        R, rows = size / 2, []
        px, py = np.array(ats, dtype=float).reshape(-1, 2).T
        heres = shapely.points(px, py)
        told, codes = self._told, self._codes

        def add(who, missing, what, uid):
            k = np.flatnonzero(missing > 1e-3)
            rows.append((who[k], missing[k], np.broadcast_to(what, missing.shape)[k], np.broadcast_to(np.asarray(uid, dtype=object), missing.shape)[k]))

        every, single = np.arange(len(ats)), lambda kind: told.setdefault((kind, "", "", ""), len(told))
        for l in self.cu:
            far = R + self.most(l, net)
            who, idx = self.trees[l].query(shapely.box(px - far - 1e-3, py - far - 1e-3, px + far + 1e-3, py + far + 1e-3))
            keep = (self.nets[l][idx] != net) | self.ispad[l][idx]
            who, idx = who[keep], idx[keep]
            keep = np.ones(len(idx), bool)
            for i in np.unique(idx[self.big[l][idx]]).tolist():  # a pour has far too many corners to measure each centre to it
                shapely.prepare(self.geoms[l][i])
                k = np.flatnonzero(idx == i)
                keep[k] = shapely.dwithin(self.geoms[l][i], heres[who[k]], far + 1e-6)
            who, idx = who[keep], idx[keep]
            need = R + np.where(self.nets[l][idx] != net, self.gaps(l, idx, net), self.rules.clearance)
            for i in np.unique(idx[codes[l][idx] < 0]).tolist():
                self._tell(l, i)
            add(who, need - shapely.distance(heres[who], self.geoms[l][idx]), codes[l][idx], self._ids[l][idx])
        if self.hole_tree is not None:
            left = np.setdiff1d(every, np.concatenate([x[0] for x in rows]))  # else a through pad or via would be named twice
            q, i = self.hole_tree.query(shapely.buffer(heres[left], 2.0))
            short = [self.hole_gap(h, size, drill) - math.dist(self.holes[h][0], ats[k]) for k, h in zip(left[q].tolist(), i.tolist())]
            add(left[q], np.array(short, dtype=float), single("hole"), np.array([self.hole_owner[h] for h in i.tolist()] + [None], dtype=object)[:-1])
        if not self.keepouts.is_empty:
            add(every, R - shapely.distance(self.keepouts, heres), single("keepout"), "")
        if not self.mask_open.is_empty:
            add(every, R - shapely.distance(self.mask_open, heres), single("mask"), "")
        if self.outline is not None:
            edges, inside = shapely.distance(self.outline.boundary, heres), shapely.contains(self.outline, heres)
            add(every, R + self.rules.edge - np.where(inside, edges, -edges), single("edge"), "")
        if not (wall := barrier.keep_out(self.ctx, net)).is_empty:
            add(every, R - shapely.distance(wall, heres), single("isolation"), "")
        return tuple(np.concatenate(x) for x in zip(*rows))

    def _tell(self, l: str, i: int) -> None:
        """Give item ``i`` of a layer its number in ``_told``, by (kind, layer, net, part): one line per trace, not per segment."""
        pad = self._pad_of.get(id(self.geoms[l][i])) if self.ispad[l][i] else None
        uid = pad.uuid if pad else str(self.uids[l][i])
        kind = "drawing" if pad and pad.kind == "drawn" else "pad" if self.ispad[l][i] else "pour" if self.isfill[l][i] else "via" if uid in self._via_ids else "trace"
        part = (pad.footprint if pad.kind in ("np_thru_hole", "drawn") else f"{pad.footprint}.{pad.number}") if pad else ""
        self._codes[l][i], self._ids[l][i] = self._told.setdefault((kind, l, str(self.nets[l][i]), part), len(self._told)), uid

    def blockers_at(self, ats: list, net: str, size: float, drill: float) -> list[list[dict]]:
        """``blockers`` for many centres, with one query per layer for all of them."""
        outs: list[list[dict]] = [[] for _ in ats]
        rows = self._in_the_way(ats, net, size, drill) if len(ats) else ()
        names = list(self._told)
        for k, miss, what, uid in zip(*(x.tolist() for x in rows)):
            kind, layer, other, part = names[what]
            outs[k].append({"kind": kind, "layer": layer, "net": other, "part": part, "uuid": uid, "missing_mm": round(miss, 2)})
        final = []
        for out in outs:
            seen: dict[tuple, dict] = {}
            for b in sorted(out, key=lambda b: (-b["missing_mm"], b["kind"], b["layer"], b["net"], b["part"], b["uuid"])):
                seen.setdefault((b["kind"], b["layer"], b["net"], b["part"]), b)  # one line per trace, not per segment
            final.append(list(seen.values()))
        return final

    def best_try(self, xs, ys, net: str, size: float, drill: float, beside: str = "") -> tuple[list[float], list[dict]]:
        """Of these centres the one with the least in its way, and what that is. First one that only pours block:
        those a person may let give way. Then the one with the least on the layer ``beside`` that is no pour."""
        ats, n = list(zip(xs, ys)), len(xs)
        who, miss, what, _ = self._in_the_way(ats, net, size, drill)
        miss, order = _to(miss, 2), np.lexsort((-miss, what, who))
        who, miss, what = who[order], miss[order], what[order]
        most = np.ones(len(who), bool)  # of each thing in the way of a centre, the row that misses most
        most[1:] = (who[1:] != who[:-1]) | (what[1:] != what[:-1])
        who, miss, what = who[most], miss[most], what[most]
        names = list(self._told)
        firm = np.array([k[0] != "pour" for k in names] + [False])[what]
        near = firm & np.array([k[1] == beside and beside != "" for k in names] + [False])[what]
        count = lambda k: np.bincount(who[k], minlength=n)  # noqa: E731
        i = int(np.lexsort((np.round(np.bincount(who, miss, minlength=n), 2), count(slice(None)), count(near), count(firm) > 0))[0])
        return [round(float(xs[i]), 3), round(float(ys[i]), 3)], self.blockers_at([ats[i]], net, size, drill)[0]

    def check(self, at, net: str, size: float, drill: float, extra: list[NewVia]) -> bool:
        reg = self.region(at, 0.01, net, size, drill, extra)
        return bool(shapely.contains_xy(reg, at[0], at[1]))


def _best_first(score) -> np.ndarray:
    """The indices from the lowest score up. Scores that differ only by rounding count as equal, and then the order of the
    centres decides: numpy's own order of equals, and the last digit of a cosine, depend on the processor."""
    return np.argsort(np.round(score, 6), kind="stable")


def _apart(xs, ys, at) -> np.ndarray:
    """The distances to ``at``, to the nm: a limit that one meets exactly is met on every processor."""
    return np.round(np.hypot(xs - at[0], ys - at[1]), 6)


def _within(xs, ys, at, r: float) -> np.ndarray:
    """The indices of the points no farther than ``r`` from ``at``."""
    k = np.flatnonzero(np.abs(xs - at[0]) <= r + 1e-5)
    k = k[np.abs(ys[k] - at[1]) <= r + 1e-5]
    return k[_apart(xs[k], ys[k], at) <= r]


def _um(x) -> np.ndarray:
    """Rounded to 1 µm, the same on every processor when ``x`` lies halfway but for its last digit."""
    return np.round(np.round(x, 9), 3)


def _ring_points(center, r0: float, r1: float, step: float = 0.08):
    """Candidate centres on rings around ``center``, about ``step`` apart, nearest ring first."""
    dx, dy, rs = _rings(r0, r1, step)
    return _um(center[0] + dx), _um(center[1] + dy), rs


@lru_cache(maxsize=256)
def _rings(r0: float, r1: float, step: float) -> tuple:
    """``_ring_points`` about 0, 0; read only."""
    xs, ys, rs = [], [], []
    r = r0
    while r <= r1 + 1e-9:
        k = max(12, int(2 * math.pi * r / step))
        a = np.linspace(0, 2 * math.pi, k, endpoint=False)
        xs.append(r * np.cos(a))
        ys.append(r * np.sin(a))
        rs.append(np.full(k, r))
        r += step
    return np.concatenate(xs), np.concatenate(ys), np.concatenate(rs)


def _joins(v: NewVia, s: dict) -> bool:
    """Does ``v`` land on a plane of each side of signal via ``s``'s layer change?"""
    return all(not side or set(side) & set(v.connects) for side in s.get("join") or [])


def _more(known: dict, what: str, ask, test):
    """``ask`` and the answer of ``test`` for each of its centres. Answers kept in ``known`` from a shorter list of the same
    centres are not asked again."""
    old = known.get(what, np.zeros(0, bool))
    out = np.zeros(len(ask), bool)
    out[: len(old)] = old
    k = np.flatnonzero(ask)
    k = k[k >= len(old)]
    if len(k):
        out[k] = test(k)
    if len(out) > len(old):
        known[what] = out
    return out & ask


def _place_one(ctx, placer: Placer, s: dict, net: str, refs: list[str], size, drill, placed, rejected, reach, cutter=None, seen=None):
    """Best legal spot for one ground via of this size near signal via ``s``, or None. With a
    ``cutter`` (see PourCuts) other nets' pours give way, and only spots it can cut are taken.
    ``seen`` keeps what is known about this signal via's centres for the next call with the same ``net``, ``refs`` and ``placed``:
    a longer reach only adds rings, and what is firmly in the way is the same whether pours give way or not."""
    at = tuple(s["at"])
    r0 = s["size"] / 2 + size / 2 + placer.rules.clearance + 0.002  # spot coords are rounded to 1 µm
    if r0 > reach:
        return None
    known = seen.setdefault((size, drill), {}) if seen is not None else {}
    here = [l for l in refs if shapely.dwithin(placer.ground_fill(l, net), Point(at), reach + 0.01)]
    if not here or any(side and not set(side) & set(here) for side in s.get("join") or []):
        return None
    xs, ys, rs = _ring_points(at, r0, reach)
    # what is firmly in the way leaves few centres, and only those are looked up in the pours
    if seen is not None and "open" not in seen:
        seen["open"] = placer.open_near(at, REACH_MAX_MM + 0.01, net, min([placer.rules.via_size, *(a[0] for a in placer.rules.alternates)]))
    maybe = _more(known, "open", np.ones(len(xs), bool), lambda k: seen["open"](xs[k], ys[k])) if seen is not None else np.ones(len(xs), bool)
    firm = _more(known, "firm", maybe, lambda k: placer.firm_points(xs[k], ys[k], net, size, drill, placed))
    conn = np.zeros((len(refs), len(xs)), dtype=bool)
    if firm.any():
        for i, l in enumerate(refs):
            if l in here:
                conn[i] = _more(known, l, firm, lambda k: shapely.contains_xy(placer.ground_fill(l, net), xs[k], ys[k]))
    nconn = conn.sum(axis=0)
    good = nconn > 0
    for side in s.get("join") or []:  # it must reach a plane on each side of the layer change
        if side:
            good &= conn[[i for i, l in enumerate(refs) if l in side]].any(axis=0)
    if cutter is None and good.any():
        good = _more(known, "fill", good, lambda k: placer.fill_points(xs[k], ys[k], net, size))
    if not good.any():
        return None
    good = np.flatnonzero(good)
    yard = shapely.contains_xy(placer.courtyards, xs[good], ys[good]) if placer.courtyards is not None else np.zeros(len(good), bool)
    score = rs[good] + 0.4 * (len(refs) - nconn[good]) + 0.3 * yard
    for i in good[_best_first(score)[: None if cutter is None else 60]]:
        v = NewVia((float(xs[i]), float(ys[i])), size, drill, net, placer.span, [s["uuid"]],
                   [l for j, l in enumerate(refs) if conn[j, i]], float(rs[i]))
        if cutter is not None and any(z == size and math.dist(p, v.at) < CUT_APART_MM for p, z in cutter.narrow):
            continue  # a cut right beside one that left the pour too narrow
        if v.key not in rejected and (cutter is None or cutter.cut(v)):
            return v
    return None


class Rejected(set):
    """Keys that KiCad rejected, and places to keep clear: a via there broke a rule, and so did its replacement."""

    def __init__(self, keys=(), areas=(), last=()):
        super().__init__(keys)
        by: dict[tuple, list] = {}  # many vias are sent away for one reason: one shape for each
        for shape, why, *net in areas:
            by.setdefault((why, *net), []).append(shape)
        self.areas = [(g[0] if len(g) == 1 else shapely.union_all(g), *k) for k, g in by.items()]  # [(shape, why)], or with a net: for the vias of that net only
        for a in self.areas:
            shapely.prepare(a[0])
        self.last = list(last)  # stitching fixes that get no new spots any more: [{"finding", "keep": keys, "drop": [(at, why)]}]

    def __contains__(self, key) -> bool:
        return super().__contains__(key) or bool(self.why(key))

    def why(self, key: str) -> str:
        """Why a via with this key is not placed there, if it is in a place to keep clear."""
        m = _VIA_KEY.search(key) if self.areas else None
        return next((why for shape, why, *net in self.areas if (not net or key[:m.start()] == net[0]) and shapely.contains_xy(shape, float(m[1]), float(m[2]))), "") if m else ""

    def __or__(self, other):
        return Rejected(set.union(self, other), self.areas, self.last)


_VIA_KEY = re.compile(r"@(-?[\d.]+),(-?[\d.]+)/[\d.]+$")  # NewVia.key


class PourCuts:
    """Other nets' pours giving way to one plan's new vias, by the rules of a via move: the same
    cut (``Mover._fill_cuts``) and the same new fill (``merged_zone_edits``).

    ``prior`` holds the cuts of other plans: a cut must also be sound together with those, since
    any of them may be accepted too. Zones in ``busy`` (a trim gives them a new outline) are not cut.
    A pour gives way only where it keeps a wide enough way, and with ``careful`` only a quiet supply does (``pour_room.Room``)."""

    def __init__(self, ctx: Context, placer: Placer, busy: set[str], prior: list, careful: bool = False):
        from .moves import Mover

        if getattr(placer, "_mover", None) is None:
            placer._mover = Mover(ctx, placer)
        self.mover, self.busy, self.prior = placer._mover, busy, prior
        self.cuts: dict[str, list] = {}  # via key -> its FillCuts
        self.blocked = False  # a spot was lost only because a trim reshapes the zone
        from .pour_room import Room

        self.room = Room(ctx, placer._mover, careful)
        self.narrow: list = []  # (spot, size) where ``room`` refused
        self.why: Counter = Counter()  # why ``room`` or the pour itself refused, since it was last cleared

    def cut(self, v: NewVia) -> bool:
        have = self.prior + [c for cs in self.cuts.values() for c in cs]
        new: list = []
        for l in self.mover.placer.cu:
            cs, why = self.mover._fill_cuts(l, v.net, [[v.at, (v.at[0] + 1e-6, v.at[1])]], v.size, [], have + new)
            if why:
                self.why[f"it {why}"] += 1
                return False
            new += cs
        if new and (why := self.room(new, have)):
            self.why[why] += 1
            self.narrow.append((v.at, v.size))
            return False
        if any(c.zone_uuid in self.busy for c in new):
            self.blocked = True
            return False
        self.cuts[v.key] = new
        return True

    def share(self, v: NewVia) -> None:
        """``v`` is a via of another plan that serves this one too: its cuts belong to both."""
        if made := self.placer_cuts.get(v.key):
            self.cuts[v.key] = made

    @property
    def placer_cuts(self) -> dict:
        """{via key: its cuts}, of all plans made so far."""
        return self.mover.placer.__dict__.setdefault("_plan_cuts", {})

    def edits(self) -> list[ZoneEdit]:
        from types import SimpleNamespace

        from .moves import merged_zone_edits

        cuts = [c for cs in self.cuts.values() for c in cs]
        out = merged_zone_edits(self.mover.board, [SimpleNamespace(kind="via", zone=None, fill_cuts=cuts)]) if cuts else []
        for e in out:
            e.removed = [r for c in cuts if (c.zone_uuid, c.layer) == (e.zone_uuid, e.layer) for r in c.removed]
        return out


def place_at(placer: Placer, at, net: str, refs: list[str], sizes, others: list[NewVia], rejected: set[str] = frozenset(),
             snap: float = 0.0) -> NewVia | None:
    """A ground via exactly where you put it, or (with ``snap``) at the nearest legal spot within
    ``snap`` mm: it stops at other copper, pads and holes, and pushes nothing. It must land in
    ``net`` copper on one of ``refs``. Usual size first, then the board's smaller ones."""
    want = Point(at)
    for size, drill in sizes:
        reg = placer.region(at, max(snap, 0.01), net, size, drill, others)
        land = unary_union([placer.ground_fill(l, net) for l in refs])
        ok = reg.intersection(land) if not land.is_empty else reg
        if ok.is_empty:
            continue
        if ok.contains(want):
            spot = (round(at[0], 3), round(at[1], 3))
        elif snap:
            from shapely.ops import nearest_points

            q = nearest_points(ok.buffer(-0.002) if not ok.buffer(-0.002).is_empty else ok, want)[0]
            spot = (round(q.x, 3), round(q.y, 3))
        else:
            continue
        conn = [l for l in refs if placer.ground_fill(l, net).contains(Point(spot))]
        v = NewVia(spot, size, drill, net, placer.span, connects=conn)
        if conn and v.key not in rejected and placer.check(spot, net, size, drill, others):
            return v
    return None


def drag_return_via(ctx: Context, placer: Placer, sig: list[dict], plan_vias: list[dict], index: int, at,
                    others: list[NewVia]) -> dict:
    """Where the ``index``-th proposed ground via of a return-via fix lands if you drag it to ``at``:
    it stops at the nearest legal spot (collisions on, nothing pushed). Returns the via, the
    finding's measure with it there, and how far it ended up from where you pointed."""
    old = plan_vias[index]
    serves = [s for s in sig if s["uuid"] in (old.get("serves") or [])] or sig[:1]
    refs = sorted({r for s in serves for l in s["layers"] for r in reference_layers(ctx.board, l)}
                  | {l for s in serves for l in s["layers"]}, key=placer.cu.index)
    rules = placer.rules
    sizes = [(old["size"], old["drill"])] + [x for x in [(rules.via_size, rules.via_drill)] + [tuple(a) for a in rules.alternates]
                                             if x != (old["size"], old["drill"])]
    rest = [NewVia(tuple(v["at"]), v["size"], v["drill"], v["net"], tuple(v["layers"])) for i, v in enumerate(plan_vias) if i != index]
    v = place_at(placer, tuple(at), old["net"], refs, sizes, rest + others, snap=1.0)
    if v is None:
        return {"ok": False, "reason": f"no legal spot for a {old['net']} via within 1 mm of there"}
    v.serves = [s["uuid"] for s in serves]
    v.reach = max(math.dist(v.at, s["at"]) for s in serves)
    spots = [tuple(x.at) for x in rest] + [v.at]
    after = max(min([s["d"]] + [math.dist(q, s["at"]) for q in spots]) for s in sig)
    return {"ok": True, "via": v.to_dict(), "after": round(after, 2), "snapped": round(math.dist(v.at, at), 3),
            "reach": round(v.reach, 2), "limit": RETURN_VIA_MM}


NEARER = "for a nearer one "


def _too_narrow(cutter: PourCuts) -> str:
    """What ``cutter.room`` said most often."""
    return next(w for w, _ in cutter.why.most_common() if not w.startswith("it "))


def plan_return_vias(ctx: Context, f: Finding, placer: Placer, rejected: set[str], taken: list[NewVia],
                     spots: dict | None = None, busy: set[str] = frozenset(), prior: list | None = None) -> FixPlan | None:
    return _with_cuts(ctx, placer, rejected, busy, prior, lambda no, cutter: _plan_return_vias(ctx, f, placer, no, taken, spots, cutter))


def _with_cuts(ctx: Context, placer: Placer, rejected: set[str], busy: set[str], prior: list | None, make, careful: bool = False) -> FixPlan | None:
    """The plan of ``make(rejected, cutter)``. If KiCad rejected the pour cut it needs, the vias behind that cut
    are planned again elsewhere."""
    lost: set[str] = set()
    prior = prior if prior is not None else []  # every plan's pour cuts; this one adds its own
    for _ in range(12):
        cutter = PourCuts(ctx, placer, busy, prior, careful)
        plan = make(rejected | lost, cutter)
        bad = {e.zone_uuid for e in plan.zone_edits if e.key in rejected} if plan else set()
        if not bad:
            prior += [c for cs in cutter.cuts.values() for c in cs if not any(c is p for p in prior)]
            cutter.placer_cuts.update(cutter.cuts)
            return plan
        lost |= {k for k, cs in cutter.cuts.items() if any(c.zone_uuid in bad for c in cs)}
    return make(rejected | lost, None)


def _cut_variant(ctx: Context, cutter: PourCuts | None, placed: list[NewVia], after: float) -> tuple[list[dict], str]:
    """(the pour cuts these vias need, as the one variant of their plan, what the summary says about them)."""
    edits = cutter.edits() if cutter else []
    if not edits:
        return [], ""
    nets = " and ".join(sorted({ctx.name(e.net) for e in edits}))
    width = max(v.size for v in placed if cutter.cuts.get(v.key)) + 2 * cutter.mover.placer.rules.clearance
    left = cutter.room.words([c for cs in cutter.cuts.values() for c in cs])
    placer = cutter.mover.placer
    out = [{"label": "Pour cut back", "width": round(width, 2), "edits": edits, "after": after,
             "saved": round(sum(e.old_area - e.new_area for e in edits), 2),
             "note": f"The {nets} pour gives way around the new via(s), as KiCad's own zone refill would. " + (f"{left}. " if left else "") + "KiCad's DRC checks "
                     "this cut fill, not a refilled board: refill zones (B) after applying, then run DRC"}]
    placer.__dict__.setdefault("_told_widths", []).append((out[0], cutter, left))
    return out, (
        f". The {nets} pour is cut back around it" + (f" ({left})" if left else "") + ": refill zones in KiCad (B) after applying")


def blocked_words(ctx: Context, blocked: list[dict], most: int = 3) -> str:
    """"the /5v pour on In2.Cu; the trace /SCK on F.Cu, 0.21 mm too close"."""
    said = []
    for b in blocked[:most]:
        name = ctx.name(b["net"]) if b["net"] else ""
        what = {"pour": f"the {name} pour", "trace": f"the trace {name}", "via": f"a via of {name}", "pad": f"pad {b['part']}", "drawing": f"copper drawn {'in ' + b['part'] if b['part'] else 'on the board'}, with no net", "hole": "a hole", "keepout": "a keep-out area",
                "mask": "an opening in the solder mask that is no pad's (a text or a shape drawn there)",
                "edge": "the board edge", "isolation": "a gap that may be there for isolation"}[b["kind"]]
        said.append(what + (f" on {b['layer']}" if b["layer"] else "") + ("" if b["kind"] == "pour" else f", {b['missing_mm']:.2f} mm too close"))
    return "; ".join(said) + (f"; and {len(blocked) - most} more" if len(blocked) > most else "")


def only_pours(blocked: list[dict]) -> bool:
    """Only other nets' pours are in the way: a via is possible there if they give way, which this fix does not do."""
    return bool(blocked) and all(b["kind"] == "pour" for b in blocked)


def without_cutting(ctx: Context, blocked: list[dict]) -> str:
    return "without cutting into " + " and ".join(dict.fromkeys(f"the {ctx.name(b['net'])} pour on {b['layer']}" for b in blocked))


def _barred_near(rejected: set[str], at, reach: float, net: str) -> str:
    """Why KiCad's verdict keeps a place within ``reach`` clear, if it does."""
    return next((why for shape, why, *only in getattr(rejected, "areas", []) if (not only or only[0] == net) and shape.distance(Point(at)) <= reach), "")


def _plan_return_vias(ctx: Context, f: Finding, placer: Placer, rejected: set[str], taken: list[NewVia],
                      spots: dict | None, cutter: PourCuts | None) -> FixPlan | None:
    if f.extra.get("need") == "cap":
        return None  # a stitching capacitor, not a via: no via fix to plan
    sig = f.extra.get("vias") or []
    gnd_nets = f.extra.get("nets") or sorted(ctx.ground_nets)
    if not sig or not gnd_nets:
        return None
    rules = placer.rules
    sizes = [(rules.via_size, rules.via_drill)] + [tuple(a) for a in rules.alternates]
    placed: list[NewVia] = []
    unplaced: list[dict] = []
    for s in sorted(sig, key=lambda s: -s["d"]):
        at = tuple(s["at"])
        near = [v for v in placed if math.dist(v.at, at) <= RETURN_VIA_MM and _joins(v, s)]
        if near:  # an earlier new via already serves this one
            v = min(near, key=lambda v: math.dist(v.at, at))
            v.serves.append(s["uuid"])
            v.reach = max(v.reach, math.dist(v.at, at))
            continue
        refs = sorted({r for l in s["layers"] for r in reference_layers(ctx.board, l)} | set(s["layers"]), key=placer.cu.index)
        net = max(s.get("nets") or gnd_nets, key=lambda n: sum(placer.ground_fill(l, n).intersects(Point(at).buffer(3)) for l in refs))
        best = None
        mine = (spots or {}).get(s["uuid"])
        if mine:
            # you dragged this one: keep your spot while it stays legal
            best = place_at(placer, tuple(mine), net, refs, sizes, placed + taken, rejected)
            if best is not None:
                best.serves, best.reach, best.note = [s["uuid"]], math.dist(best.at, at), "placed by you"
        seen: dict = {}
        if cutter:
            cutter.why.clear()
            cutter.narrow.clear()
        for reach in (RETURN_VIA_MM, REACH_MAX_MM) if best is None else ():
            # other nets' pours give way only if they must, and not for a via beyond the limit if one within it left them too narrow
            for give in (None, cutter) if cutter and not (cutter.narrow and reach > RETURN_VIA_MM) else (None,):
                for size, drill in sizes:  # the board's usual ground via first, then its smaller ones
                    v = _place_one(ctx, placer, s, net, refs, size, drill, placed + taken, rejected, reach, give, seen)
                    if v is not None:
                        best = v
                        break
                if best is not None:
                    break
            if best is not None:
                break
        if best is None:
            barred = _barred_near(rejected, at, REACH_MAX_MM, net)
            blocked = placer.best_try(*_around(at, s["size"] / 2 + sizes[-1][0] / 2 + rules.clearance + 0.002, REACH_MAX_MM), net, *sizes[-1])[1]
            unplaced.append({"uuid": s["uuid"], "at": list(at), "reason": f"left out: {barred}" if barred else
                             "no via is proposed this close to a circuit that may be isolated or carry a high voltage"
                             if any(b["kind"] == "isolation" for b in blocked) else
                             f"no via is proposed: {_too_narrow(cutter)}"
                             if cutter and cutter.narrow else
                             f"no via fits within {REACH_MAX_MM} mm {without_cutting(ctx, blocked)}, and no cut was found that keeps the pour's "
                             f"connections and lets the via reach {ctx.name(net)} copper" if only_pours(blocked) and not (cutter and cutter.blocked) else "no legal spot for a via within "
                             f"{REACH_MAX_MM} mm (other nets' copper, pads or holes in the way, or no {net} copper there)"
                             + ("; one fits if a pour gives way, but another proposed fix trims that pour: "
                                "apply that fix first" if cutter and cutter.blocked else ""),
                             "blocked_by": blocked, "only_pours": only_pours(blocked)})
            continue
        if mine and best.note != "placed by you":
            best.note = "your spot is no longer legal (the board changed or KiCad's DRC rejected it), so it went back to the nearest legal one"
        elif best.reach > RETURN_VIA_MM:
            best.note = (best.note + "; " if best.note else "") + f"{best.reach:.2f} mm away, beyond {RETURN_VIA_MM} mm" + (f": {NEARER}{_too_narrow(cutter)}" if cutter and cutter.narrow else "")
        if (best.size, best.drill) != sizes[0]:
            best.note = (best.note + "; " if best.note else "") + f"smaller {best.size}/{best.drill} mm via, the usual one does not fit"
        placed.append(best)
    after = max(min([s["d"]] + [math.dist(v.at, s["at"]) for v in placed if _joins(v, s)]) for s in sig)
    if not placed:
        return FixPlan(f.id, "return_vias", "No legal spot for a ground via near these signal vias.", [], unplaced,
                       f.metric_name, f.metric_value, f.metric_value, f.metric_unit)
    n = len(placed)
    summary = f"Add {n} {placed[0].net} via{'s' if n > 1 else ''}"
    if unplaced:
        summary += f"; {len(unplaced)} signal via(s) get none"
    variants, said = _cut_variant(ctx, cutter, placed, after)
    summary += said
    return FixPlan(f.id, "return_vias", summary, placed, unplaced, f.metric_name, f.metric_value, after, f.metric_unit, variants=variants)



# ---- edge fence (check 6) --------------------------------------------------------------------

FENCE_PITCH_MM = 3.0  # rule of thumb for via fences on boards like this; not from a cited source


def _around(at, r0: float, r1: float) -> tuple:
    """A coarse look around ``at``: some 40 centres between two distances."""
    rs = np.linspace(min(r0, r1), r1, 3)
    a = np.linspace(0, 2 * math.pi, 14, endpoint=False)
    return _um(np.concatenate([at[0] + r * np.cos(a) for r in rs])), _um(np.concatenate([at[1] + r * np.sin(a) for r in rs]))


def _pick(placer: Placer, xs, ys, score, net, size, drill, rejected, conn_layers, need: int = 1):
    """Lowest-score candidate that lands in ``net`` copper on at least ``need`` of ``conn_layers``."""
    conn = np.zeros((len(conn_layers), len(xs)), dtype=bool)
    for i, l in enumerate(conn_layers):
        conn[i] = shapely.contains_xy(placer.ground_fill(l, net), xs, ys)
    n = conn.sum(axis=0)
    score = np.where(n >= need, score, np.inf)
    for i in _best_first(score):
        if not np.isfinite(score[i]):
            return None
        v = NewVia((float(xs[i]), float(ys[i])), size, drill, net, placer.span, connects=[l for j, l in enumerate(conn_layers) if conn[j, i]])
        if v.key not in rejected:
            return v
    return None


def _is_fenced(edge, s, pts, reach: float) -> bool:
    """Is there a ground via close to the trace point ``s`` that is nearer the board edge than it?"""
    if not len(pts):
        return False
    pts = np.asarray(pts)
    d = _apart(pts[:, 0], pts[:, 1], (s.x, s.y))
    return bool(np.any((d <= reach) & (shapely.distance(edge, shapely.points(pts)) < edge.distance(s) + 0.2)))


def _fence_samples(runs: list[dict]):
    """(run, trace point, length it stands for) about every FENCE_PITCH_MM along the runs."""
    for run in runs:
        line = shapely.LineString(run["coords"])
        if line.length < 0.2:
            continue
        n = max(1, int(round(line.length / FENCE_PITCH_MM)))
        for k in range(n):
            yield run, line.interpolate((k + 0.5) * line.length / n), line.length / n


def fence_cover(ctx: Context, runs: list[dict]) -> tuple[float, float]:
    """(length near the board edge, how much of it has a ground via between it and the edge). The
    edge check states it and does not count it as a cure."""
    if ctx.board.outline is None:
        return 0.0, 0.0
    edge = ctx.board.outline.boundary
    parts = [(seg, _is_fenced(edge, s, ctx.return_via_pts, FENCE_PITCH_MM * 0.6)) for _, s, seg in _fence_samples(runs)]
    return sum(p[0] for p in parts), sum(p[0] for p in parts if p[1])


# ---- I/O ground vias (check 4) -----------------------------------------------------------------

IO_GND_VIA_MM = 1.0  # via edge to pad edge; rule of thumb for a short path to the plane


def _io_tries(placer: Placer, pad, size: float) -> list[tuple[float, float]]:
    """Centres around a ground pad, close enough to serve it, that its pour or a short track could reach."""
    layer, R = pad.layers[0], size / 2
    x0, y0, x1, y1 = pad.poly.bounds
    xs, ys, _ = _ring_points(pad.center, 0.2, math.hypot(x1 - x0, y1 - y0) / 2 + IO_GND_VIA_MM + R, 0.15)
    d = shapely.distance(pad.poly, shapely.points(np.c_[xs, ys])) - R
    near = (d > 0) & (d <= IO_GND_VIA_MM)
    ats = [(float(x), float(y)) for x, y in zip(xs[near], ys[near])]
    pours = _poured(placer, pad, layer)
    fits = placer.tracks_ok(pad.center, ats, _io_track_width(placer, pad), layer, pad.net)
    return [a for a, fit in zip(ats, fits) if fit or any(shapely.contains_xy(g, *a) for g in pours)] or ats


def _too_close_to_own(ctx: Context, placer: Placer, pad, size: float, drill: float, cutter: PourCuts) -> str:
    """The pads of the same net that alone keep a via from the spots where the other nets' pours could give way, or ""."""
    ats = _io_tries(placer, pad, size)
    tries = []
    for at, bs in zip(ats, placer.blockers_at(ats, pad.net, size, drill)):
        firm = [b for b in bs if b["kind"] != "pour"]
        if firm and all(b["kind"] == "pad" and b["net"] == pad.net for b in firm):
            tries.append((sum(b["missing_mm"] for b in firm), at, firm))
    why, tries = Counter(cutter.why), sorted(tries, key=lambda t: (round(t[0], 3), t[1]))
    found = ""
    for _, at, firm in tries[:CUT_TRIES]:
        v = NewVia((round(at[0], 3), round(at[1], 3)), size, drill, pad.net, placer.span)
        if v.key not in cutter.cuts and cutter.cut(v):
            del cutter.cuts[v.key]
            found = " and ".join(sorted({b["part"] for b in firm}))
            break
    cutter.why.clear()
    cutter.why.update(why)
    return found


def _no_io_via(ctx: Context, placer: Placer, pad, rejected: set[str], no: dict, cutter: PourCuts | None = None) -> dict:
    """Why this ground pad gets no via of its own."""
    name, near = f"{pad.footprint}.{pad.number}", f"within {IO_GND_VIA_MM:g} mm of"
    size, drill = min([(placer.rules.via_size, placer.rules.via_drill)] + [tuple(a) for a in placer.rules.alternates])
    x0, y0, x1, y1 = pad.poly.bounds
    out = {"uuid": pad.uuid, "at": [round(q, 3) for q in pad.center], "blocked_by": []}
    if all(placer.ground_fill(l, pad.net).is_empty for l in placer.cu if l not in pad.layers):
        return out | {"reason": f"no other layer has a {ctx.name(pad.net)} pour that a via at {name} could lead to"}
    if barred := _barred_near(rejected, pad.center, math.hypot(x1 - x0, y1 - y0) / 2 + IO_GND_VIA_MM + size / 2, pad.net):
        return out | {"reason": f"{name} is left out: {barred}"}
    if cutter and cutter.why:  # there is room, but only in a pour that has to stay as it is
        stays = "; ".join(w for w, _ in cutter.why.most_common(2))
        own = _too_close_to_own(ctx, placer, pad, size, drill, cutter)
        also = f". Where that pour could give way, the via would stand less than {placer.rules.clearance:g} mm from {own}, and its hole could draw the solder away" if own else ""
        return out | {"only_pours": False, "reason": f"a via {near} {name} would have to cut another net's pour, and that is not done here: {stays}{also}"}
    if "gain" in no:
        return out | {"only_pours": False, "reason": f"a via {near} {name} would have to cut another net's pour, and {name} already has a ground via {no['gain']:.1f} mm away: too little gain for a cut"}
    if "track" in no:
        inway = placer.on_the_way(pad.center, no["track"], pad.layers[0], pad.net)
        pour = next((b for b in inway if b["kind"] == "pour" and cutter and cutter.room.pour(b["net"])), None)
        why = (f" would have to cut the {ctx.name(pour['net'])} pour on {pour['layer']}, and that pour stays as it is: {cutter.room.pour(pour['net'])}" if pour else
               " does not" + (f": in its way {'are' if len(inway) > 1 else 'is'} {blocked_words(ctx, inway)}" if inway else ""))
        return out | {"at": list(no["track"]), "blocked_by": inway, "only_pours": False, "reason": f"a via fits {near} {name}, but the short track to it{why}"}
    if "detour" in no:
        return out | {"at": list(no["detour"]), "only_pours": False, "reason": f"a via fits {near} {name}, but the copper of that pad leads to it only by a detour, no shorter than the way it has now"}
    if "copper" in no:
        return out | {"reason": f"a via fits {near} {name}, but there is no {ctx.name(pad.net)} copper under it on another layer"}
    ats = _io_tries(placer, pad, size)
    # a spot that is free on the pad's own layer first: there the room beside the part is not the trouble, but what lies below
    at, blocked = placer.best_try([a[0] for a in ats], [a[1] for a in ats], pad.net, size, drill, pad.layers[0])
    if not blocked:
        return out | {"reason": f"the spots tried {near} {name} were rejected by KiCad's check, or another proposed via takes the room"}
    if only_pours(blocked):
        return out | {"at": at, "blocked_by": blocked, "only_pours": True, "reason": f"no via fits {near} {name} {without_cutting(ctx, blocked)}"}
    return out | {"at": at, "blocked_by": blocked, "only_pours": False, "reason": f"no legal spot {near} {name}: in the way {'are' if len(blocked) > 1 else 'is'} {blocked_words(ctx, blocked)}"}


CUT_TRIES = 24  # own choice: spots tried for a pour cut at one pad, each well apart from the last
CUT_APART_MM = 0.25
CUT_GAIN_MM = 1.0  # own choice: another net's pour is only cut for a via that shortens the pad's way to ground by this much
VIA_GAIN_MM = 0.5  # own choice: a via beside a ground pad shortens the way along its copper by at least this, or it is not worth its hole
DETOUR_APART_MM = 0.25
SHARE_MM = 0.3  # own choice: how much farther from its pad a via may stand for each other pad it serves too


def _io_track_width(placer: Placer, pad) -> float:
    x0, y0, x1, y1 = pad.poly.bounds
    return max(round(min(0.4, (min(x1 - x0, y1 - y0))), 3), placer.rules.track_width)


def _io_track(placer: Placer, pad, at, layer: str) -> NewTrack | None:
    """The short track from a ground pad to a via, where no pour joins them; None if it does not fit."""
    w = _io_track_width(placer, pad)
    if not placer.track_ok(pad.center, at, w, layer, pad.net):
        return None
    return NewTrack((round(pad.center[0], 3), round(pad.center[1], 3)), at, w, layer, pad.net)


def _poured(placer: Placer, pad, layer: str) -> list:
    """The pieces of the pad's own pour that touch it on its layer."""
    fill = placer.ground_fill(layer, pad.net)
    return [g for g in getattr(fill, "geoms", [fill]) if not g.is_empty and g.intersects(pad.poly)]


def _shared_via(placer: Placer, pad, layer: str, others: list[str], vias: list[NewVia], rejected: set[str]) -> tuple[NewVia, NewTrack | None] | None:
    """A ground via that is planned already and serves this pad as well: near enough, on its net, and joined to it."""
    here = [(d, v) for v in vias if v.net == pad.net and v.key not in rejected and (d := pad.poly.distance(Point(v.at)) - v.size / 2) <= IO_GND_VIA_MM]
    for d, v in sorted(here, key=lambda x: x[0]):
        on = [l for l in others if placer.ground_fill(l, pad.net).contains(Point(v.at))]
        if not on:
            continue
        tr = None
        if not any(g.contains(Point(v.at)) for g in _poured(placer, pad, layer)):
            tr = _io_track(placer, pad, v.at, layer)
            if tr is None or tr.key in rejected:
                continue
        return NewVia(v.at, v.size, v.drill, v.net, v.layers, [pad.uuid], on, float(max(0.0, d))), tr
    return None


def _io_via(placer: Placer, pad, layer: str, others: list[str], taken: list[NewVia], rejected: set[str], cutter: PourCuts | None,
            no: dict, way_now=None) -> tuple[NewVia, NewTrack | None] | None:
    """The nearest legal ground via for this pad, and the track to it if no pour joins them. With a ``cutter`` other nets' pours give way,
    but only for a clear gain over ``way_now()``, the way this pad has to a via now.
    A via that the pad's own copper reaches only by a detour is none: the way to it has to be clearly shorter than the one there is.
    ``no`` keeps the first legal spot that was not taken for want of "copper" to lead to, or of a "track" to it."""
    from .checks import SHARED_WAY_MM, copper_ways, ground_holes

    net, rules, way = pad.net, placer.rules, None
    ctx, most = placer.ctx, None
    x0, y0, x1, y1 = pad.poly.bounds
    for size, drill in [(rules.via_size, rules.via_drill)] + [tuple(a) for a in rules.alternates]:
        R = size / 2
        reach = math.hypot(x1 - x0, y1 - y0) / 2 + IO_GND_VIA_MM + R
        reg = placer.region(pad.center, reach, net, size, drill, taken, fills_give_way=cutter is not None)
        if reg.is_empty:
            continue
        xs, ys, _ = _ring_points(pad.center, 0.2, reach, 0.06)
        ok = shapely.contains_xy(reg, xs, ys)
        if not ok.any():
            continue
        xs, ys = xs[ok], ys[ok]
        dpad = shapely.distance(pad.poly, shapely.points(np.c_[xs, ys])) - R
        near = dpad <= IO_GND_VIA_MM
        if cutter is not None and near.any():
            way = way_now() if way is None else way
            if not (near := near & (dpad <= way - CUT_GAIN_MM + 1e-6)).any():
                no["gain"] = way
        if not near.any():
            continue
        xs, ys, dpad = xs[near], ys[near], dpad[near]
        # linked to the pad through ground copper on the pad's layer, or needs a short track
        linked = np.zeros(len(xs), bool)
        for g in _poured(placer, pad, layer):
            linked |= shapely.contains_xy(g, xs, ys)
        score = dpad + np.where(linked, 0.0, 0.3)
        for q in placer.__dict__.get("_io_pads", ()):  # a spot that serves the pad next to it as well saves a via
            if q is not pad and q.net == net and layer in q.layers and q.poly.distance(pad.poly) < 2 * (IO_GND_VIA_MM + R):
                score = score - np.where(shapely.distance(q.poly, shapely.points(np.c_[xs, ys])) - R <= IO_GND_VIA_MM, SHARE_MM, 0.0)
        order = _best_first(score)
        if cutter is None:
            order = order[:60]
        else:  # a cut is costly to judge: only spots that lead somewhere, and none beside one that was refused
            lands = np.zeros(len(xs), bool)
            for l in others:
                lands |= shapely.contains_xy(placer.ground_fill(l, net), xs, ys)
            order = order[lands[order]]
        refused: list = []
        detours: list = []
        for i in order:
            if refused and min(math.hypot(xs[i] - x, ys[i] - y) for x, y in refused) < CUT_APART_MM:
                continue
            if detours and min(math.hypot(xs[i] - x, ys[i] - y) for x, y in detours) < DETOUR_APART_MM:
                continue
            v = _pick(placer, xs[i : i + 1], ys[i : i + 1], np.array([0.0]), net, size, drill, rejected, others)
            if v is None:
                if _pick(placer, xs[i : i + 1], ys[i : i + 1], np.array([0.0]), net, size, drill, set(), others) is None:
                    no.setdefault("copper", (float(xs[i]), float(ys[i])))
                continue
            tr = None
            if not linked[i]:
                tr = _io_track(placer, pad, v.at, layer)
                if tr is None:
                    no.setdefault("track", v.at)
                    continue
                if tr.key in rejected:
                    continue
            else:
                if most is None:
                    most = min([SHARED_WAY_MM, *(w - VIA_GAIN_MM for w in copper_ways(ctx, pad, ground_holes(ctx, net, layer), SHARED_WAY_MM + VIA_GAIN_MM)[:1])])
                if not copper_ways(ctx, pad, np.array([Point(v.at).buffer(R)], dtype=object), most):
                    no.setdefault("detour", v.at)
                    detours.append((xs[i], ys[i]))
                    if len(detours) >= CUT_TRIES:
                        break
                    continue
            if cutter is not None and not cutter.cut(v):
                refused.append((xs[i], ys[i]))
                if len(refused) >= CUT_TRIES:
                    break
                continue
            v.serves, v.reach = [pad.uuid], float(dpad[i])
            return v, tr
    return None


def _way_now(ctx: Context, pad, straight: float) -> float:
    """How far this pad has to a ground via along the copper; ``straight``, the straight line to it, where no way is found."""
    from .checks import SHARED_WAY_MM, copper_ways, ground_holes

    return max([straight, *copper_ways(ctx, pad, ground_holes(ctx, pad.net, pad.layers[0]), SHARED_WAY_MM)[:1]])


def _without_spare(ctx: Context, targets: list, placed: list[NewVia], tracks: list[NewTrack], cutter: PourCuts | None) -> tuple[list[NewVia], list[NewTrack]]:
    """Without the vias whose pads the other vias of this part reach within GOOD_WAY_MM of copper anyway. Those that serve the fewest
    pads, and are farthest from them, go first."""
    from .checks import GOOD_WAY_MM, copper_ways

    pads = {p.uuid: p for p, _ in targets}
    for v in sorted(placed, key=lambda v: (len(v.serves), -v.reach, v.at)):
        rest = [w for w in placed if w is not v]
        mine = [t for t in tracks if t.end == v.at]
        new = [shapely.LineString([t.start, t.end]).buffer(t.width / 2) for t in tracks if t not in mine]
        near = lambda p: copper_ways(ctx, p, np.array([Point(w.at).buffer(w.size / 2) for w in rest if w.net == p.net], dtype=object), GOOD_WAY_MM, new)  # noqa: E731,B023
        if not rest or not all(near(pads[u]) for u in v.serves if u in pads):
            continue
        for u in v.serves:  # they now belong to the nearest of the others
            w = min((w for w in rest if w.net == v.net), key=lambda w: pads[u].poly.distance(Point(w.at)))
            w.serves.append(u)
        placed, tracks = rest, [t for t in tracks if t not in mine]
        if cutter:
            cutter.cuts.pop(v.key, None)
    return placed, tracks


def plan_io_ground(ctx: Context, f: Finding, placer: Placer, rejected: set[str], taken: list[NewVia],
                   busy: set[str] = frozenset(), prior: list | None = None) -> FixPlan | None:
    """Ground vias beside the ground pads of one connector, clamp or filter capacitor. A supply pour gives way only where no via fits
    otherwise, and pads close together share a via, also with another finding's plan."""
    return _with_cuts(ctx, placer, rejected, busy, prior, lambda no, cutter: _plan_io_ground(ctx, f, placer, no, taken, cutter), careful=True)


def _plan_io_ground(ctx: Context, f: Finding, placer: Placer, rejected: set[str], taken: list[NewVia], cutter: PourCuts | None) -> FixPlan | None:
    pads = {p.uuid: p for p in ctx.board.pads}
    targets = [(pads[t["uuid"]], t) for t in f.extra.get("pads") or [] if t["uuid"] in pads]
    placed: list[NewVia] = []
    tracks: list[NewTrack] = []
    unplaced = []
    for pad, t in targets:
        layer = t["layer"]
        others = [l for l in placer.cu if l != layer]
        near = [*placed, *(v for v in taken if cutter or not placer.__dict__.get("_plan_cuts", {}).get(v.key))]
        best, no = _shared_via(placer, pad, layer, others, near, rejected), {}
        if cutter:
            cutter.why.clear()
        if best and (same := next((v for v in placed if v.key == best[0].key), None)):
            same.serves += best[0].serves
            same.reach = max(same.reach, best[0].reach)
        elif best:
            if cutter:
                cutter.share(best[0])
            placed.append(best[0])
        else:
            for give in (None, cutter) if cutter else (None,):  # other nets' pours give way only if they must
                best = _io_via(placer, pad, layer, others, placed + taken, rejected, give, no, (lambda: _way_now(ctx, pad, t["d"])) if give else None)
                if best:
                    break
            if best is None:
                unplaced.append(_no_io_via(ctx, placer, pad, rejected, no, cutter))
                continue
            placed.append(best[0])
        if best[1] is not None:
            tracks.append(best[1])
    if not placed and not unplaced:
        return None
    if len(placed) > 1:
        placed, tracks = _without_spare(ctx, targets, placed, tracks, cutter)
    # a via placed for one pad may serve its neighbour too, also one with no room of its own
    after = [min([t["d"]] + [max(0.0, pad.poly.distance(Point(v.at)) - v.size / 2) for v in placed if v.net == pad.net]) for pad, t in targets]
    n = len(placed)
    summary = f"Add {n} ground via(s) next to the ground pad(s)" + (f", {len(tracks)} with a short track" if tracks else "")
    if not placed:
        summary = "No legal spot for a ground via next to these pads."
    elif unplaced:
        summary += f"; {len(unplaced)} pad(s) have no room"
    variants, said = _cut_variant(ctx, cutter, placed, max(after, default=0.0))
    return FixPlan(f.id, "io_ground", summary + said, placed, unplaced, f.metric_name, f.metric_value, max(after, default=0.0), "mm", tracks=tracks, variants=variants)


# ---- ground stitching -------------------------------------------------------------------------

STITCH_MAX_MM = 5.0  # rule of thumb: no point of overlapping ground farther than this from a via
STITCH_FLOOR_MM = 2.0  # own choice: the densest that can be asked for. The overlap is seen on a 1 mm grid, so finer steps would mean nothing
STITCH_GUARD = 20_000  # no limit of the advice, only against a run that does not end: ten times what the densest plan on the largest board tried needs
# own choices for a fix that leaves the worst spot and only makes the badly stitched area smaller. A via in the open mends up
# to 78 mm² (5 mm around it), so one that mends less than 5 mm² is not worth its hole
STITCH_VIA_MM2 = 5
STITCH_FIX_MM2 = 25  # and all of them together at least this, and the share VISIBLE_SHARE asks for
STITCH_TELL = 6  # places that stay blocked and are named, the largest first


def stitch_overlap(ctx: Context, net: str):
    """Area where ``net`` has fill on at least two copper layers, and the layers involved."""
    fills = {l: ctx.fill(l, frozenset([net])) for l in ctx.board.copper_layers}
    fills = {l: g for l, g in fills.items() if not g.is_empty and g.area > 20}
    ls = list(fills)
    parts = [fills[a].intersection(fills[b]) for i, a in enumerate(ls) for b in ls[i + 1 :]]
    parts = [p for p in parts if not p.is_empty]
    return (unary_union(parts) if parts else Point(0, 0).buffer(0)), ls


def stitch_grid(ctx: Context, net: str, step: float = 1.0):
    """The overlap, its layers, the points of a grid over it and how far each is from a hole of ``net``. The check and its
    planner both ask; read only."""
    made = ctx.__dict__.setdefault("_stitch_grids", {})
    if (net, step) not in made:
        made[net, step] = _stitch_grid(ctx, net, step)
    return made[net, step]


def _stitch_grid(ctx: Context, net: str, step: float):
    ov, layers = stitch_overlap(ctx, net)
    if ov.is_empty or ov.area < 20:
        return ov, layers, np.zeros((0, 2)), np.zeros(0)
    x0, y0, x1, y1 = ov.bounds
    X, Y = np.meshgrid(np.arange(x0 + step / 2, x1, step), np.arange(y0 + step / 2, y1, step))
    xs, ys = X.ravel(), Y.ravel()
    inside = shapely.contains_xy(ov, xs, ys)
    pts = np.c_[xs[inside], ys[inside]]
    holes = [v.at for v in ctx.board.vias if v.net == net and set(via_layers(ctx.board, v)) >= set(layers[:2])]
    holes += [p.at for p in ctx.board.pads if p.net == net and p.kind == "thru_hole"]
    if not holes or not len(pts):
        return ov, layers, pts, np.full(len(pts), np.inf)
    tree = shapely.STRtree(shapely.points(np.array(holes)))
    _, d = tree.query_nearest(shapely.points(pts), return_distance=True, all_matches=False)
    return ov, layers, pts, np.round(d, 6)


def _mends(far, xs, ys) -> np.ndarray:
    """Which of these centres may lie within STITCH_MAX_MM of one of the ``far`` points, told by squares of 1 mm: a via at any other mends nothing."""
    if not len(far) or not len(xs):
        return np.zeros(len(xs), bool)
    n = math.ceil(STITCH_MAX_MM) + 1
    x0, y0 = far.min(axis=0) - 2 * n
    w, h = (int(v) + 2 for v in far.max(axis=0) - (x0, y0) + 2 * n)
    cell = lambda x, y: (np.floor(x - x0).astype(int), np.floor(y - y0).astype(int))  # noqa: E731
    there, near = np.zeros((w, h), bool), np.zeros((w, h), bool)
    there[cell(far[:, 0], far[:, 1])] = True
    for i in range(-n, n + 1):
        for j in range(-n, n + 1):
            if math.hypot(max(abs(i) - 1, 0), max(abs(j) - 1, 0)) <= STITCH_MAX_MM + 1e-3:  # the least that two points of such squares are apart
                near[n:-n, n:-n] |= there[n + i : w - n + i, n + j : h - n + j]
    i, j = cell(xs, ys)
    inside = (i >= 0) & (j >= 0) & (i < w) & (j < h)
    out = np.zeros(len(xs), bool)
    out[inside] = near[i[inside], j[inside]]
    return out


def _stitch_by_area(placer: Placer, net: str, layers: list[str], pts, d, alone, cx, cy, size: float, drill: float, rejected: set[str]):
    """Vias, each where it mends the most ground that is still far from one. Returns
    (vias, distances, distances with this fix only, which centres are still free)."""
    placed: list[NewVia] = []
    d, alone = d.copy(), alone.copy()
    far = d > STITCH_MAX_MM
    if not len(cx) or not far.any():
        return placed, d, alone, np.ones(len(cx), bool)
    tree = shapely.STRtree(shapely.points(pts[far]))
    near, which = tree.query(shapely.points(np.c_[cx, cy]), predicate="dwithin", distance=STITCH_MAX_MM)
    todo, free = np.ones(int(far.sum()), bool), np.ones(len(cx), bool)
    order = np.argsort(which, kind="stable")  # the pairs by point, and where each point's begin
    by_pt, start = near[order], np.searchsorted(which[order], np.arange(len(todo) + 1))
    left = np.bincount(near, minlength=len(cx))
    while len(placed) < STITCH_GUARD:
        gain = left * free
        j = int(np.argmax(gain))
        if gain[j] < STITCH_VIA_MM2:
            break
        v = NewVia((float(cx[j]), float(cy[j])), size, drill, net, placer.span, connects=[l for l in layers if shapely.contains_xy(placer.ground_fill(l, net), cx[j], cy[j])])
        if v.key in rejected:
            free[j] = False
            continue
        placed.append(v)
        done = which[near == j]
        for q in done[todo[done]].tolist():
            left[by_pt[start[q]:start[q + 1]]] -= 1  # a centre stands once with each point
        todo[done] = False
        dd = _apart(pts[:, 0], pts[:, 1], v.at)
        d, alone = np.minimum(d, dd), np.minimum(alone, dd)
        free &= _apart(cx, cy, v.at) >= size + placer.rules.hole_to_hole
    return placed, d, alone, free


def _stitch_try(placer: Placer, net: str, layers: list[str], p, size: float, drill: float) -> tuple[list[float], list[dict]]:
    """The best place for a stitching via within 1.5 mm of ``p``, and what is in its way."""
    step = np.arange(-1.5, 1.51, 0.5)
    dx, dy = (g.ravel() for g in np.meshgrid(step, step))
    xs, ys = p[0] + dx, p[1] + dy
    ok = sum(shapely.contains_xy(placer.ground_fill(l, net), xs, ys).astype(int) for l in layers) >= 2
    return placer.best_try(xs[ok], ys[ok], net, size, drill) if ok.any() else ([round(float(q), 3) for q in p], [])


def _stitch_blocked(ctx: Context, placer: Placer, net: str, layers: list[str], pts, d, size: float, drill: float) -> list[dict]:
    """The places where one more via would mend the most ground, and what is in its way there."""
    far = pts[d > STITCH_MAX_MM]
    out: list[dict] = []
    if not len(far):
        return out
    tree = shapely.STRtree(shapely.points(far))
    at, which = tree.query(shapely.points(far), predicate="dwithin", distance=STITCH_MAX_MM)
    todo = np.ones(len(far), bool)
    for _ in range(STITCH_TELL):
        gain = np.bincount(at[todo[which]], minlength=len(far))
        j = int(np.argmax(gain))
        if gain[j] < STITCH_VIA_MM2:
            break
        todo[which[at == j]] = False
        spot, blocked = _stitch_try(placer, net, layers, far[j], size, drill)
        if blocked:
            out.append({"uuid": "", "at": spot, "area_mm2": int(gain[j]), "blocked_by": blocked, "only_pours": only_pours(blocked),
                        "reason": f"a via at ({spot[0]:.1f}, {spot[1]:.1f}) would mend {int(gain[j])} mm², but " + (
                            f"none fits here {without_cutting(ctx, blocked)}" if only_pours(blocked) else f"in its way {'are' if len(blocked) > 1 else 'is'} {blocked_words(ctx, blocked)}")})
    return out


def stitch_floor(rules) -> float:
    """The densest stitching that can be asked for on this board, in mm: two vias never come near the hole-to-hole rule."""
    least = max(STITCH_FLOOR_MM, 2 * (rules.via_size + rules.hole_to_hole))
    return min(math.ceil(least * 4 - 1e-6) / 4, STITCH_MAX_MM)


@dataclass
class _Stitched:
    placed: list[NewVia]
    steps: list[list]  # per via, also those beyond ``placed``: [x, y, need, farthest with this fix alone, farthest, mm² beyond STITCH_MAX_MM]
    d: np.ndarray  # distances to the nearest via, with ``placed`` and the other fixes
    alone: np.ndarray  # and with ``placed`` only
    left_out: dict[str, list]  # why -> the first place given up for it
    by_area: bool
    before: int
    after: int


def _stitch_run(ctx: Context, f: Finding, placer: Placer, net: str, rejected, taken: list[NewVia], last: list[dict], density: float, floor: float) -> _Stitched:
    """Vias until no overlapping ground is farther than ``density`` from one, and on to ``floor`` for the slider.

    Each via goes to the spot that is farthest from any, so a looser density takes the first vias of a tighter one: those whose ``need``,
    the distance of that spot, is above it. Where the worst spot cannot be mended, the vias that mend the most area come first instead; they
    are what STITCH_MAX_MM asks for, and the farthest spots follow only for a tighter density."""
    ov, layers, pts, d = stitch_grid(ctx, net)
    rules = placer.rules
    size, drill = rules.via_size, rules.via_drill
    # every legal via centre in the overlap, on a 0.3 mm grid, landing in ground on 2+ layers
    x0, y0, x1, y1 = ov.bounds
    X, Y = np.meshgrid(np.arange(x0, x1, 0.3), np.arange(y0, y1, 0.3))
    cx, cy = np.round(X.ravel(), 3), np.round(Y.ravel(), 3)
    keep = _mends(pts[d > floor], cx, cy)
    cx, cy = cx[keep], cy[keep]
    keep = shapely.contains_xy(ov, cx, cy)
    cx, cy = cx[keep], cy[keep]
    keep = placer.legal_points(cx, cy, net, size, drill)
    cx, cy = cx[keep], cy[keep]
    nconn = np.zeros(len(cx), int)
    for l in layers:
        nconn += shapely.contains_xy(placer.ground_fill(l, net), cx, cy)
    keep = nconn >= 2
    cx, cy = cx[keep], cy[keep]
    if last:  # the check has used up its rounds: only vias that passed, and what failed is left out
        stay = set.intersection(*(set(x["keep"]) for x in last))
        keep = np.array([NewVia((float(x), float(y)), size, drill, net, placer.span).key in stay for x, y in zip(cx, cy)], bool)
        cx, cy = cx[keep], cy[keep]
    alone = d.copy()  # with this fix only: that is what its preview states
    for v in taken:  # other findings' fixes: no second via where one of them already puts one
        if v.net == net and sum(placer.ground_fill(l, net).contains(Point(v.at)) for l in layers) >= 2:
            d = np.minimum(d, _apart(pts[:, 0], pts[:, 1], v.at))
    if len(cx) and taken:
        tv = np.array([v.at for v in taken])
        clear = np.min(_apart(cx[:, None], cy[:, None], tv.T), axis=1) >= size + rules.hole_to_hole
        cx, cy = cx[clear], cy[clear]
    first, spots = (d.copy(), alone.copy()), (cx, cy)
    pick_d = d.copy()
    placed: list[NewVia] = []
    steps: list[list] = []
    left_out: dict[str, list] = {}

    def put(v: NewVia, need: float) -> np.ndarray:
        nonlocal d, alone
        placed.append(v)
        dd = _apart(pts[:, 0], pts[:, 1], v.at)
        d, alone = np.minimum(d, dd), np.minimum(alone, dd)
        steps.append([*v.at, min(need, 99.0), round(float(alone.max()), 2), round(float(d.max()), 2), int((alone > STITCH_MAX_MM).sum())])
        return dd

    def pick(goal: float) -> None:
        """Mend the farthest spot, until none that can be mended is farther than ``goal``."""
        nonlocal pick_d, cx, cy
        while len(placed) < STITCH_GUARD and pick_d.max() > goal:
            i = int(np.argmax(pick_d))
            p, need = pts[i], float(pick_d[i])
            best, near = None, _within(cx, cy, p, 1.5)
            for j in near[_best_first(_apart(cx[near], cy[near], p))[:50]]:
                conn = [l for l in layers if shapely.contains_xy(placer.ground_fill(l, net), cx[j], cy[j])]
                v = NewVia((float(cx[j]), float(cy[j])), size, drill, net, placer.span, connects=conn)
                if v.key not in rejected:
                    best = v
                    break
            if best is None:
                if barred := _barred_near(rejected, p, 1.5, net):
                    left_out.setdefault(barred, [round(float(p[0]), 3), round(float(p[1]), 3)])
                pick_d[_within(pts[:, 0], pts[:, 1], p, 1.5)] = -1
                continue
            dd = put(best, min(need, STITCH_MAX_MM) if by_area else need)
            pick_d = np.where(pick_d < 0, pick_d, np.minimum(pick_d, dd))
            far_enough = _apart(cx, cy, best.at) >= size + rules.hole_to_hole
            cx, cy = cx[far_enough], cy[far_enough]

    by_area = False
    before = after = 0
    pick(STITCH_MAX_MM)
    # where the worst spot cannot be mended, vias that mend the most area
    if not _helps(f.metric_value, float(min(alone.max(), 99.0))):
        by_area = True
        before = int((first[1] > STITCH_MAX_MM).sum())
        vias, _, mended, free = _stitch_by_area(placer, net, layers, pts, *first, *spots, size, drill, rejected)
        after = int((mended > STITCH_MAX_MM).sum())
        (d, alone), placed, steps = first, [], []
        if before - after < max(STITCH_FIX_MM2, VISIBLE_SHARE * before):
            if vias:
                f.extra["too_little"] = f"the vias that fit would mend only {before - after} of the {before} mm² more than {STITCH_MAX_MM:g} mm from one, too little to be worth them"
            return _Stitched([], [], d, alone, left_out, True, before, after)
        for v in vias:
            put(v, 99.0)
        pick_d, cx, cy = d.copy(), spots[0][free], spots[1][free]
    if density < STITCH_MAX_MM:
        pick(density)
    out = _Stitched(placed[:], steps, d, alone, dict(left_out), by_area, before, after)
    if floor < density:
        pick(floor)
    return out


def plan_stitching(ctx: Context, f: Finding, placer: Placer, rejected: set[str], taken: list[NewVia], wish: dict | None = None) -> FixPlan | None:
    """``wish``: {"mm": no overlapping ground farther than this from a via, "vias": how many the page showed when that was chosen}. Without
    one it is STITCH_MAX_MM, the check's own threshold; anything denser is the user's taste.

    The plan's ``density``: {"mm", "rule", "floor", "shown", "steps"}. ``steps`` lists the vias down to the floor in their order, so the page
    can tell what any density gives without asking: it takes those with need > mm (see ``_stitch_run``)."""
    net = f.extra.get("net")
    if not net:
        return None
    _, layers, pts, _ = stitch_grid(ctx, net)
    if not len(pts):
        return None
    size, drill = placer.rules.via_size, placer.rules.via_drill
    floor = stitch_floor(placer.rules)
    density = min(max(float((wish or {}).get("mm", STITCH_MAX_MM)), floor), STITCH_MAX_MM)
    last = [x for x in getattr(rejected, "last", []) if x["finding"] == f.id]
    run = _stitch_run(ctx, f, placer, net, rejected, taken, last, density, density if last else floor)
    placed, d, alone, by_area, before, after = run.placed, run.d, run.alone, run.by_area, run.before, run.after
    unplaced = [{"uuid": "", "at": at, "reason": f"left out: {why}", "blocked_by": []} for why, at in run.left_out.items()]
    unplaced += [{"uuid": "", "at": list(at), "reason": f"left out: {why}", "blocked_by": []} for x in last for at, why in x["drop"]]
    n_barred = len(unplaced)
    unplaced += _stitch_blocked(ctx, placer, net, layers, pts, d, size, drill)
    if not placed:
        return FixPlan(f.id, "stitching", "No legal spot for stitching vias in the far areas.", [], unplaced,
                       f.metric_name, f.metric_value, f.metric_value, f.metric_unit)
    # what another density would give is not held to the spots that passed at this one
    steps = _stitch_run(ctx, f, placer, net, rejected, taken, [], density, floor).steps if last else run.steps
    more = {"mm": density, "rule": STITCH_MAX_MM, "floor": floor, "shown": (wish or {}).get("vias"), "steps": steps}
    left, own = float(d.max()), float(alone.max())
    summary = f"Add {len(placed)} {net} stitching via(s)"
    none_fits = "no via fits near it"
    if left > density and only_pours(_stitch_try(placer, net, layers, pts[int(np.argmax(d))], size, drill)[1]):
        none_fits += " without cutting into another net's pour"
    if by_area:
        summary += (f": ground more than {STITCH_MAX_MM:g} mm from a via shrinks from {before} to {after} mm². The farthest spot is still {own:.1f} mm from one: "
                    + none_fits)
    elif left > density:
        summary += (f"; some overlap stays up to {left:.1f} mm from a via"
                    + (f": this fix stopped at {STITCH_GUARD} vias, which no real board should need" if len(placed) >= STITCH_GUARD else f": {none_fits}"))
    else:
        summary += f" so no overlapping ground is more than {density:g} mm from one"
    if n_barred:
        summary += f"; {n_barred} spot{'s' if n_barred > 1 else ''} left out"
        if whys := Counter(re.sub(r"; actual:? -?[\d.]+ ?mm", "", why) for x in last for _, why in x["drop"]):
            # the user asked for these vias and does not get them: how many, and what KiCad said, in its words
            (why, n), k = whys.most_common(1)[0], sum(whys.values())
            summary += f". At {k} of them KiCad rejected every via tried, {'the last one' if n == k else f'at {n} the last one'} with {why.split('the last one with ', 1)[-1]}"
    area = {"metric_name": f"ground more than {STITCH_MAX_MM:g} mm from a via", "before": f.extra["far_mm2"], "after": int((alone > STITCH_MAX_MM).sum()), "unit": "mm²"}
    worst = {"metric_name": f.metric_name, "before": f.metric_value, "after": round(own, 2), "unit": f.metric_unit}
    if by_area:
        return FixPlan(f.id, "stitching", summary, placed, unplaced, **area, also=worst, density=more)
    if own > left + 0.05:
        summary += f". That counts the ground vias of the other proposed fixes; without them up to {own:.1f} mm remains"
    return FixPlan(f.id, "stitching", summary, placed, unplaced, f.metric_name, f.metric_value, own, f.metric_unit, also=area, density=more)


# ---- switch-node trim (check 5) -------------------------------------------------------------------


def _inscribed_width(poly) -> float:
    try:
        return 2 * shapely.maximum_inscribed_circle(poly, 0.02).length
    except Exception:
        return 0.0


def _ends_on(board: Board, net: str, layer: str, tracks: list) -> tuple:
    """What copper of a net on a layer may join there: (pads and vias, the centres of track ends, their shapes)."""
    near = [p.poly for p in board.pads if p.net == net and layer in p.layers]
    vias = [v for v in board.vias if v.net == net and layer in via_layers(board, v)]
    ends = [(p, t.width / 2) for t in tracks if t.layer == layer for p in (t.pts[0], t.pts[-1])]
    dots = lambda ats, rs, k: shapely.buffer(shapely.points(np.array(ats, dtype=float).reshape(-1, 2)), np.array(rs, dtype=float), quad_segs=k)  # noqa: E731
    shapes = np.concatenate([np.array([*near, None], dtype=object)[:-1], dots([v.at for v in vias], [v.size / 2 for v in vias], 8)])
    return shapes, np.array([p for p, _ in ends], dtype=float).reshape(-1, 2), dots([p for p, _ in ends], [r for _, r in ends], 6)


def tracks_key(ctx: Context, net: str) -> tuple:
    """Which tracks of a net count, for a key of ``kept``: () for all the board has. Printed antennas do not, and that the board alone does not tell."""
    tracks = ctx.tracks_by_net.get(net, [])
    return () if len(tracks) == len(ctx._all_tracks.get(net, [])) else tuple(map(id, tracks))


def _zone_terminals(ctx: Context, net: str, layer: str, fill):
    """What the fill connects on its layer: pads, vias and track ends of the same net."""
    shapes, ats, dots = kept(ctx.board, ("ends on", net, layer, tracks_key(ctx, net)), lambda: _ends_on(ctx.board, net, layer, ctx.tracks_by_net.get(net, [])))
    if not shapely.is_prepared(fill):
        shapely.prepare(fill)
    on = np.concatenate([shapes[shapely.intersects(fill, shapes)], dots[shapely.contains_xy(fill, ats)]])
    part = ~shapely.contains_properly(fill, on)  # most lie wholly in it
    on[part] = shapely.intersection(on[part], fill)
    return list(on[~shapely.is_empty(on) & (shapely.area(on) > 1e-4)])


MORE_RESISTANCE = 1.10  # own choice: a trim may raise the resistance between two parts that carry the current by this factor: a long strip heats, even where a short spot was as narrow before
THERMAL_RING_MM = 1.5  # own choice: round a pad on thermal spokes this much stays, so that every spoke is still fed


def _small_part(ctx: Context, fp, net: str) -> bool:
    """Does this part surely take only a small share of a switch node's current: a snubber or bootstrap part, a test point, a
    controller that only senses the node its transistors switch?"""
    from .loops import parse_farads

    kind = part_kind(fp)
    if kind == "R":
        return (parse_ohms(fp.value) or 0.0) >= 1.0
    if kind == "C":
        return 0.0 < (parse_farads(fp.value) or 0.0) <= 1.01e-6
    if fp.prefix == "TP":
        return True
    return is_ic(fp) and any(part_kind(q) == "Q" for p in ctx.pads_by_net.get(net, []) if (q := ctx.board.footprint(p.footprint)) is not None)


def _thermal_gap(pad, pour, touch: float) -> float:
    """How far from a pad on thermal spokes the pour goes round it; 0 if it has none. A pad at the edge of the pour has it on some sides only."""
    share = {r: (e := pad.buffer(r).exterior).intersection(pour).length / e.length for r in (0.3, 0.6, 0.9, 1.2)}
    if found := next((r for r, s in share.items() if s > 0.9), 0.0):
        return found
    best = max(share, key=share.get)
    return best if touch < 0.3 and share[best] > 2.5 * touch else 0.0


def _trim_ends(ctx: Context, net: str, layer: str, pour) -> tuple[list, list, list[float], list, list]:
    """What a pour joins on its layer: (their copper, the group each belongs to, the most width each one needs, the copper round them that stays,
    the rings of their thermal reliefs)."""
    ends, group, cap, stay, ring = [], [], [], [], []

    def add(g, who, most):
        ends.append(g)
        group.append(who)
        cap.append(most)

    for p in ctx.pads_by_net.get(net, []):
        if layer in p.layers and p.poly.intersects(pour):
            fp = ctx.board.footprint(p.footprint)
            box = p.poly.minimum_rotated_rectangle
            c = shapely.get_coordinates(box)
            add(p.poly, p.footprint, min(math.dist(c[0], c[1]), math.dist(c[1], c[2])) if fp is not None and _small_part(ctx, fp, net) else math.inf)
            rim = p.poly.buffer(0.05).exterior
            spokes = rim.intersection(pour).length <= 0.9 * rim.length
            stay.append(p.poly.buffer(THERMAL_RING_MM if spokes else 0.25, quad_segs=8))
            if spokes and (gap := _thermal_gap(p.poly, pour, rim.intersection(pour).length / rim.length)):
                ring.append(p.poly.buffer(gap, quad_segs=8))
    vias = [Point(v.at).buffer(v.size / 2, quad_segs=8) for v in ctx.vias_by_net.get(net, []) if layer in via_layers(ctx.board, v)]
    vias = [v for v in vias if v.intersects(pour)]
    if vias:
        near = polygons(unary_union([v.buffer(1.0, quad_segs=4) for v in vias]))  # vias this close together are one way to another layer
        for v in vias:
            add(v, f"vias {next(k for k, q in enumerate(near) if q.intersects(v))}", math.inf)
            stay.append(v.buffer(0.25, quad_segs=8))
    for t in ctx.tracks_by_net.get(net, []):
        for end in (t.pts[0], t.pts[-1]) if t.layer == layer else ():
            dot = Point(end).buffer(t.width / 2, quad_segs=8)
            if pour.contains(Point(end)) and not any(dot.intersects(e) for e in ends):
                add(dot, f"trace {t.uuid}", t.width)
                stay.append(dot.buffer(0.25, quad_segs=8))
    return ends, group, cap, stay, ring


TRIM_LITTLE = "nearly all of the pour is needed to keep the ways between its pads and vias as wide as they are today"
TRIM_SMALL = "it would take away less than 1 mm² of copper"
TRIM_RESISTS = f"cut down to the ways it needs, the pour would have more than {MORE_RESISTANCE - 1:.0%} more resistance between the parts that carry the current"


def _why_no_trim(ctx: Context, net: str, layers: dict[str, list], known: dict) -> str:
    """Why the pour of a switch node is not trimmed; "" where it has none, only traces and pads."""
    area = {l: sum(q.area for z in ctx.board.zones if z.net == net and not z.keepout and z.outline is not None for q in z.fills.get(l, []) if q is not None)
            for l in ctx.board.copper_layers}
    area = {l: a for l, a in area.items() if a >= 1.0}
    said: dict[str, list[str]] = {}
    for l in sorted(area, key=lambda l: -area[l]):
        if l not in layers:
            zs = [z for z in ctx.board.zones if z.net == net and not z.keepout and z.outline is not None and any(q is not None for q in z.fills.get(l, []))]
            why = "one zone fills several layers, and only a zone on one layer is trimmed" if any(len(z.layers) > 1 for z in zs) else \
                  "the copper of the zone is in several separate pieces, and only one in one piece is trimmed"
        else:
            why = known.get(("why", l, False), "")
            if why == TRIM_RESISTS and known.get(("why", l, True)) in (TRIM_LITTLE, TRIM_SMALL):
                why += ", and a wider one would gain too little"
        if why:
            said.setdefault(why, []).append(l)
    if len(said) < 2:
        return "".join(said)
    named = [sorted(ls, key=ctx.board.copper_layers.index) for ls in said.values()]
    return "; ".join(f"on {', '.join(ls[:-1])}{' and ' if ls[1:] else ''}{ls[-1]}, {w}" for w, ls in zip(said, named))


SQUARE_CUTS = 5  # own choice: a trim is at most this many rectangles cut off, each of 1 mm² or more: the way a person draws it
SQUARE_SHARE = 0.6  # own choice: with less than this share of what could go, straight edges cost too much, and the closer shape is offered


def _pad_angle(pads: list) -> float:
    """The direction most pad edges have, in degrees from 0 to 90; 0 where no pad has one."""
    turned: dict[float, float] = {}
    for p in pads:
        box = shapely.get_coordinates(p.minimum_rotated_rectangle)
        if len(box) < 5 or p.area < 0.9 * abs(shapely.Polygon(box).area):  # a round one has no direction
            continue
        a = round(math.degrees(math.atan2(*(box[1] - box[0])[::-1])) % 90, 1) % 90
        turned[a] = turned.get(a, 0.0) + p.area
    return max(turned, key=turned.get, default=0.0)


def _squared(fill, must, angle: float):
    """``fill`` with rectangles cut off, along ``angle``, none of which touches ``must``: more copper than ``must`` and straight edges. None if
    that takes away too little of what could go."""
    turn = lambda g, a: shapely.affinity.rotate(g, a, origin=(0, 0))  # noqa: E731
    f, m = turn(fill, -angle), turn(must, -angle)
    x0, y0, x1, y1 = f.bounds
    step = max(0.1, (x1 - x0) / 90, (y1 - y0) / 90)
    nx, ny = math.ceil((x1 - x0) / step), math.ceil((y1 - y0) / step)
    X, Y = np.meshgrid(x0 + step * np.arange(nx), y0 + step * np.arange(ny))
    cells = shapely.box(X, Y, X + step, Y + step)
    shapely.prepare(m)
    free = ~shapely.intersects(m, cells)
    there = shapely.contains_xy(f, X + step / 2, Y + step / 2).astype(int)
    cuts = []
    while len(cuts) < SQUARE_CUTS:
        total = np.zeros((ny + 1, nx + 1), int)
        total[1:, 1:] = there.cumsum(0).cumsum(1)
        best, high = (0, None), np.zeros(nx, int)
        for j in range(ny):
            high = np.where(free[j], high + 1, 0)
            open_: list[tuple[int, int]] = []  # (where it begins, how high): every largest free rectangle that ends in this row
            for i, h in enumerate([*high.tolist(), 0]):
                begin = i
                while open_ and open_[-1][1] >= h:
                    begin, k = open_.pop()
                    if k:
                        top = j + 1 - k
                        got = int(total[j + 1, i] - total[top, i] - total[j + 1, begin] + total[top, begin])
                        if got > best[0]:
                            best = got, (begin, top, i, j + 1)
                open_.append((begin, h))
        if best[1] is None or best[0] * step * step < 1.0:
            break
        a, b, c, d = best[1]
        there[b:d, a:c] = 0
        # beyond the pour's own edge nothing is to be left standing
        cuts.append(shapely.box(x0 + a * step - (a == 0), y0 + b * step - (b == 0), x0 + c * step + (c == nx), y0 + d * step + (d == ny)))
    if not cuts:
        return None
    left = f.difference(shapely.union_all(cuts))
    left = shapely.union_all([left.buffer(-0.1, join_style="mitre").buffer(0.1, join_style="mitre").intersection(left), m])  # no thin fins
    left = [q for q in polygons(left) if q.intersects(m)]
    if len(left) != 1:
        return None
    out = turn(left[0], angle).intersection(fill).union(must)  # turning rounds: what is needed stays, to the last digit
    out = [q for q in polygons(shapely.make_valid(out)) if q.area > 1e-3]
    return out[0] if len(out) == 1 and fill.area - out[0].area >= SQUARE_SHARE * (fill.area - must.area) else None


def _trim_layer(ctx: Context, net: str, layer: str, zones: list, half: bool, known: dict | None = None) -> tuple[list, float, bool] | None:
    """([(zone, its copper today, the copper that stays)], the promised width, whether thermal spokes are narrower than that), or None. Every way between the net's pads, vias and
    traces on the layer stays as wide as it is today (``way_width.needed``), over all zones of the net together: neighbours carry on each other's current.
    ``known`` keeps what both widths of a trim start from, and under ("why", layer, half) the reason for a None."""
    known = {} if known is None else known

    def no(why: str) -> None:
        known["why", layer, half] = why

    if layer not in known:
        pour = unary_union([q for z in ctx.board.zones if z.net == net and not z.keepout for q in z.fills.get(layer, []) if q is not None])
        ends, group, cap, stay, ring = _trim_ends(ctx, net, layer, pour)
        fixed = [t.line.buffer(t.width / 2) for t in ctx.tracks_by_net.get(net, []) if t.layer == layer] + ends
        # the short spokes of a thermal relief say nothing about the width of the pour behind them: the way counts from its ring on
        ways = Ways(unary_union([pour, *fixed, *ring]), ends)
        known[layer] = (pour, ends, group, cap, stay, ring, fixed, ways, *(needed(ways, group, cap) if len(ends) > 1 else (None, None)))
    pour, ends, group, cap, stay, ring, fixed, ways, need, same = known[layer]
    if len(ends) < 2:
        return no("the pour joins fewer than two pads, vias or traces")
    main = np.array([math.isinf(c) for c in cap])
    real = need[np.outer(main, main) & ~same & (need >= 0)]
    if not real.size:  # no promise can be made
        sure = sorted({re.sub(r"^vias \d+$", "a group of vias", g) for g, m in zip(group, main) if m})
        return no("the parts that carry the current are not joined through the pour" if len({g for g, m in zip(group, main) if m}) > 1 else
                  "it cannot be told between which parts the current flows" + (f" (only {sure[0]} surely carries it)" if sure else ""))
    width = _width(int(real.min()))
    least = (width + max(_inscribed_width(z.fills[layer][0]) for z in zones)) / 2 if half else 0.0
    if half and least < width * 1.05:
        return None
    if (made := known.get(("links", layer))) is None:
        made = known["links", layer] = links(ways, need), unary_union(stay)
    pairs, stay = made
    worth = lambda fill, gone: gone >= max(1.0, 0.1 * fill.area)  # noqa: E731
    sure = unary_union([at_least(ways, pairs, least), stay])
    little = lambda pairs: TRIM_SMALL if any(gone >= 0.1 * fill.area for fill, gone in pairs) else TRIM_LITTLE  # noqa: E731
    could = [(f, f.difference(sure).area) for z in zones for f in z.fills[layer]]
    if not any(worth(*c) for c in could):
        return no(little(could))  # spare the long way
    if (firm := known.get(("firm", layer))) is None:
        # the same on the copper as it is, spokes and gaps of a thermal relief included: with the gaps filled, a way seems to lead through them
        bare = Ways(unary_union([pour, *fixed]), ends)
        must, _ = needed(bare, group, cap)
        firm = known["firm", layer] = bare, must, links(bare, must)
    bare, must, more = firm
    strips = corridors(ways, pairs, least)
    if not Ways(unary_union([*strips, stay, *fixed]).intersection(bare.copper), ends).keeps(must):
        strips += corridors(bare, more, least)
    keep = unary_union([*strips, stay])
    out, rest = [], [q for z in ctx.board.zones if z.net == net and not z.keepout and z not in zones for q in z.fills.get(layer, []) if q is not None]
    apart, could = False, []
    angle = _pad_angle([p.poly for p in ctx.pads_by_net.get(net, []) if layer in p.layers])
    for z in zones:
        fill = z.fills[layer][0]
        new = [q for q in polygons(shapely.make_valid(keep.intersection(fill))) if q.area > 1e-3]
        if len(new) != 1 or not worth(fill, fill.area - new[0].area):
            rest.append(fill)  # it stays as it is
            could.append((fill, fill.area - sum(q.area for q in new)))
            apart |= len(new) > 1 and worth(fill, fill.area - sum(q.area for q in new))
        else:
            square = _squared(fill, new[0], angle)
            out.append((z, fill, square if square is not None and worth(fill, fill.area - square.area) else new[0]))
    left = unary_union([*rest, *[n for _, _, n in out], *fixed])
    if not out:
        return no("the smaller pour would come apart" if apart else little(could))
    if not Ways(unary_union([left, *ring]), ends).keeps(need) or not Ways(left, ends).keeps(must):
        return no("no smaller shape was found that keeps every way as wide as it is today")
    carry = sorted({x for x, m in zip(group, main) if m})
    carry = [[e for e, x in zip(ends, group) if x == who] for who in carry]
    whole = unary_union([pour, *fixed])
    if (before := known.get(("resistance", layer))) is None:
        before = known["resistance", layer] = resistances(whole, carry)
    after = resistances(left, carry, like=whole)
    if (after[np.isfinite(before)] > before[np.isfinite(before)] * MORE_RESISTANCE + 1e-6).any():
        return no(TRIM_RESISTS)
    plain = Ways(whole, ends).joined(int(real.min()))
    return out, max(width, least), bool((~plain & np.outer(main, main) & ~same & (need >= 0)).any())


def plan_switch_trim(ctx: Context, f: Finding, placer: Placer, rejected: set[str], taken: list[NewVia]) -> FixPlan | None:
    from .checks import net_copper

    net = f.extra.get("net")
    layers: dict[str, list] = {}
    for z in ctx.board.zones:
        if z.net == net and not z.keepout and z.outline is not None and len(z.layers) == 1:
            for layer, polys in z.fills.items():
                if len(polys) == 1:
                    layers.setdefault(layer, []).append(z)
    known = kept(ctx.board, ("trims", net, tracks_key(ctx, net), MORE_RESISTANCE, THERMAL_RING_MM), dict)  # the board alone decides how far a pour may be trimmed
    variants, refused = [], ""
    for half in (False, True):
        edits, trimmed, widths, spokes = [], {}, [], False
        for layer, zones in layers.items():
            if ("done", layer, half) not in known:
                known["done", layer, half] = _trim_layer(ctx, net, layer, zones, half, known)
            done = known["done", layer, half]
            if done is None:
                continue
            widths.append(done[1])
            spokes |= done[2]
            for z, fill, new in done[0]:
                outline = shapely.make_valid(new.buffer(0.15, quad_segs=4, join_style="mitre").intersection(z.outline))
                outline = max(polygons(outline), key=lambda g: g.area, default=None)
                outline = outline and outline.simplify(0.01, preserve_topology=True)
                if outline is None or new.difference(outline.buffer(0.02)).area > 1e-3:
                    known["why", layer, half] = "a smaller outline of the zone would not keep all the copper that is needed" + (
                        ", because a part of the pour lies outside the outline it has today" if new.difference(z.outline).area > 1e-3 else "")
                    continue
                removed = fill.difference(new)
                rings = [[(round(x, 3), round(y, 3)) for x, y in g.exterior.coords] for g in polygons(removed) if g.area > 0.01]
                edits.append(ZoneEdit(z.uuid, layer, net, [(round(x, 6), round(y, 6)) for x, y in outline.exterior.coords],
                                      rings, round(fill.area, 2), round(new.area, 2), round(done[1], 2), keyhole(new)))
                trimmed[z.uuid, layer] = new
        if any(e.key in rejected for e in edits):
            refused = "KiCad's check rejected the smaller pour"
        if not edits or any(e.key in rejected for e in edits):
            continue
        # the check's own measure: a trace or pad under the trimmed copper still counts
        after = sum(g.area for g in net_copper(ctx, net, trimmed).values())
        w = min(widths)
        if variants and after < variants[0]["after"] * 1.02:
            continue
        variants.append({"label": "Halfway" if half else "Narrowest", "width": round(w, 2), "edits": edits, "after": round(after, 1), "saved": round(f.metric_value - after, 1),
                         "note": f"about {w:.2f} mm wide where the pour has room; no way between its pads and vias gets narrower than it is today" if half else
                                 f"no way between its pads and vias gets narrower than it is today: {w:.2f} mm or more between the parts that carry the current"
                                 + (", not counting the short thermal spokes at their pads, which stay as they are" if spokes else "")})
    if not variants:
        if why := (refused or _why_no_trim(ctx, net, layers, known)):
            sentence = f" No automatic fix is offered: {why}."
            f.fix += sentence if sentence not in f.fix else ""
        return None
    n = len({e.zone_uuid for v in variants for e in v["edits"]})
    summary = (f"Trim {n} {ctx.name(net)} zone(s) to the ways between its pads and vias. "
               "Nothing is added, every pad and via keeps its copper, no way gets narrower than its narrowest spot today, and the resistance between the parts "
               f"that carry the current rises by at most {MORE_RESISTANCE - 1:.0%}")
    best = variants[0]
    return FixPlan(f.id, "switch_trim", summary, [], [], f.metric_name, f.metric_value, best["after"], f.metric_unit, variants=variants)


# ---- all fixes ---------------------------------------------------------------------------------

PLANNERS = {
    "return_via": plan_return_vias,
    "io_ground": plan_io_ground,
    "stitching": plan_stitching,
    "switch_node": plan_switch_trim,
}


VISIBLE_SHARE = 0.05  # own choice: a fix must improve its finding's measure by at least this share,
VISIBLE_MIN = 0.1  # and by this much in its own unit (mm or mm²), or it is not worth writing to a board


def _helps(before: float, after: float) -> bool:
    return before - after >= max(VISIBLE_MIN, VISIBLE_SHARE * before) - 1e-9


def _only_if_it_helps(f: Finding, plan: FixPlan) -> FixPlan | None:
    """The plan, or None with a sentence in the finding when nothing in it visibly improves the
    finding's own measure. That measure is the worst spot: mending only the others is no fix."""
    if plan.empty:
        f.extra["blocked"] = plan.unplaced
        return plan
    best = min([v["after"] for v in plan.variants] or [plan.after])
    plan.variants = [v for v in plan.variants if _helps(plan.before, v["after"])]
    if _helps(plan.before, best):
        return plan
    f.extra["blocked"] = plan.unplaced
    nearer = [v.note[v.note.index(NEARER):] for v in plan.vias if NEARER in v.note]
    why = "; ".join(list(dict.fromkeys([*(u["reason"] for u in plan.unplaced if u.get("reason")), *nearer]))[:3])
    size = lambda v: f.extra["not_measured"] if v >= 99.0 and f.extra.get("not_measured") else f"{v:.2f} {f.metric_unit}"  # noqa: E731
    f.fix += (f" No automatic fix is offered: the best one found leaves the {f.metric_name} at {size(best)} (now {size(plan.before)})"
              + (f"; {why}" if why else "") + ".")
    return None


def plan_fixes(ctx: Context, findings: list[Finding], rejected: set[str], choices: dict[str, int] | None = None,
               spots: dict | None = None, densities: dict | None = None) -> dict[str, FixPlan]:
    """Plans for every finding a fix exists for, best-ranked first so they get first pick of space.

    Vias planned for one finding count as obstacles for the next, so any combination of
    accepted plans is free of clashes between them.
    """
    choices = choices or {}
    targets = [f for f in findings if f.check in PLANNERS and not f.extra.get("fix_waits_for")]  # a fix waits for its premise
    if not targets:
        return {}
    placer = ctx._placer = Placer(ctx, design_rules(ctx.board))  # kept for usb_esd.py: it holds nothing of the plans
    plans: dict[str, FixPlan] = {}
    waiting = {p["uuid"] for f in targets if f.check == "io_ground" for p in f.extra.get("pads") or []}
    placer._io_pads = [p for p in ctx.board.pads if p.uuid in waiting] if waiting else []
    taken: list[NewVia] = []
    prior: list = []
    # a zone that a trim gives a new outline is not cut as well
    busy = {z.uuid for f in targets if f.check == "switch_node" for z in ctx.board.zones if z.net == f.extra.get("net")}
    for f in targets:
        cuts = len(prior)
        if f.check == "return_via":
            plan = plan_return_vias(ctx, f, placer, rejected, taken, spots, busy, prior)
        elif f.check == "io_ground":
            plan = PLANNERS[f.check](ctx, f, placer, rejected, taken, busy, prior)
        elif f.check == "stitching":
            plan = plan_stitching(ctx, f, placer, rejected, taken, (densities or {}).get(f.id))
        else:
            plan = PLANNERS[f.check](ctx, f, placer, rejected, taken)
        plan = plan and _only_if_it_helps(f, plan)
        if plan is None:
            del prior[cuts:]  # its pour cuts are not made either
            continue
        if plan.variants:
            plan.chosen = min(max(0, choices.get(f.id, 0)), len(plan.variants) - 1)
            var = plan.variants[plan.chosen]
            plan.after = var["after"]
        taken += plan.vias
        plans[f.id] = plan
    # a plan was told before the ones after it were made: what it says of a pour must hold with all of them accepted
    for var, cutter, said in placer.__dict__.get("_told_widths", []):
        plan = next((p for p in plans.values() if any(v is var for v in p.variants)), None)
        if plan and said and (now := cutter.room.words([c for cs in cutter.cuts.values() for c in cs], prior)) != said:
            var["note"], plan.summary = var["note"].replace(said, now), plan.summary.replace(said, now)
    return plans


# ---- the place for a protection part (usb_esd.py) and the planned vias ----------------------------------------


PLACE_GAP_MM = 0.2  # own choice: this much stays free around the place marked for a protection part


def _marked(place: dict) -> tuple[object, object]:
    """(the square of a place, that and the new ground via beside it)."""
    square, via = shapely.Polygon(place["square"]["corners"]), place.get("ground_via")
    return square, unary_union([square, Point(via["at"]).buffer(via["size"] / 2)]) if via and via["new"] else square


def _meets(plan, place: dict) -> bool:
    square, marked = _marked(place)
    return any(marked.distance(Point(v.at)) < v.size / 2 + PLACE_GAP_MM - 1e-3 for v in plan.vias) or any(
        t.layer == place["square"]["layer"] and square.distance(shapely.LineString([t.start, t.end])) < t.width / 2 + PLACE_GAP_MM - 1e-3 for t in plan.tracks)


def _worse(old, new) -> bool:
    """Does ``new`` serve less than ``old``? A fast line's via that had its return via within the limit and now has it beyond
    counts as lost."""
    limit = RETURN_VIA_MM if old.kind == "return_vias" else math.inf

    def served(plan) -> dict[str, bool]:
        out: dict[str, bool] = {}
        for v in plan.vias if plan else ():
            for s in v.serves:
                out[s] = out.get(s, False) or v.reach <= limit + 1e-6
        return out

    was, now = served(old), served(new)
    return any(s not in now or good and not now[s] for s, good in was.items())


def clear_places(plans: dict, places: dict, rejected, again, turn: dict[str, int] | None = None) -> dict:
    """The plans with no new copper on a place marked for a protection part. ``again(rejected)`` plans everything once more; it is asked
    only if something meets. Where only one of the two fits, the one whose finding comes first (``turn``: {finding id: its order}) keeps the
    room: the fix gives up that via, or the mark is taken back. The return via of a fast line always comes before a mark."""
    found = {k: p for k, p in places.items() if p and p["status"] == "found"}
    hit = {k: [i for i, p in found.items() if _meets(plan, p)] for k, plan in plans.items()}
    hit = {k: ids for k, ids in hit.items() if ids}
    if not hit:
        return plans
    widest = max((v.size for k in hit for v in plans[k].vias), default=0.0)
    keys = {t.key for k in hit for t in plans[k].tracks}
    after = lambda k: (turn or {}).get(k, 0)  # noqa: E731
    keep = dict(found)
    while keep:  # first with every place kept; then without those that a more important fix would lose something for
        areas = [(_marked(p)[1].buffer(widest / 2 + PLACE_GAP_MM), f"the place marked for a protection part at {p['connector']} is there") for p in keep.values()]
        new = again(type(rejected)(set(rejected) | keys, [*rejected.areas, *areas], rejected.last))
        less = [k for k in plans if _worse(plans[k], new.get(k))]
        gives = {i for k in less for i in hit.get(k, []) if i in keep and (plans[k].kind == "return_vias" or after(k) <= after(i))}
        if not gives and all(any(i in keep for i in hit.get(k, [])) for k in less) and not any(_meets(plan, p) for plan in new.values() for p in keep.values()):
            break
        if not gives:
            keep = {}
        keep = {i: p for i, p in keep.items() if i not in gives}
    if not keep:
        new = plans
    for i, p in found.items():
        if i not in keep and any(_meets(plan, p) for plan in new.values()):
            p.update(status="taken", square=None, ground_via=None,
                     text=f"There is a place for a protection part at {p['connector']}, but a more important fix offered here puts a via or a trace in it. Write that fix first; the place is then worked out again around it.")
    return new
