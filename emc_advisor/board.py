"""Board model read straight from ``.kicad_pcb`` (KiCad 8/9/10 S-expression format).

KiCad 6 and 7 files use the same geometry and are read too, with a warning (see
``format_warning``); older ones are refused, because their footprints would be lost.

Only what the EMC checks and the board view need: copper layers, nets,
tracks, arcs, vias, pads (with absolute geometry), zone fills, the board
outline and the stackup block. Everything is in millimetres, KiCad's board
coordinates (y grows downwards).
"""

from __future__ import annotations

import hashlib
import json
import math
import pickle
import re
import threading
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import numpy as np
import shapely
import shapely.affinity
import shapely.ops
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.ops import unary_union

from . import sexpr as sx
from .sexpr import child, children, fvalue, value, xy

ARC_SEG_MM = 0.25  # chord length used when flattening arcs


# ---- primitives -------------------------------------------------------------


@dataclass
class Track:
    uuid: str
    layer: str
    net: str
    width: float
    pts: list[tuple[float, float]]  # 2 points for a segment, more for a flattened arc
    is_arc: bool = False
    graphic: bool = False  # drawn as a graphic with a net: copper like any track, but no tool of ours may move it

    @property
    def line(self) -> LineString:
        """Kept with the points it was made of: it is asked for hundreds of thousands of times."""
        kept = self.__dict__.get("_line")
        if kept is None or kept[0] != self.pts:
            kept = self.__dict__["_line"] = list(self.pts), LineString(self.pts)
        return kept[1]

    @property
    def length(self) -> float:
        return self.line.length


@dataclass
class Via:
    uuid: str
    at: tuple[float, float]
    size: float
    drill: float
    layers: tuple[str, str]  # (from, to) copper layers
    net: str


@dataclass
class Pad:
    uuid: str
    footprint: str  # reference designator
    number: str
    net: str
    kind: str  # smd, thru_hole, np_thru_hole, connect
    shape: str
    at: tuple[float, float]
    angle: float
    size: tuple[float, float]
    layers: list[str]  # resolved copper layers
    drill: float | None
    pinfunction: str
    pintype: str
    poly: Polygon
    offset: tuple[float, float] = (0.0, 0.0)  # from ``at`` to the middle of the copper, in board axes
    clearance: float = 0.0  # set on this pad or on its footprint in KiCad, for other nets' copper to keep; 0: none set

    @property
    def center(self) -> tuple[float, float]:
        """The middle of the copper. ``at`` is KiCad's pad position: the hole, where there is one.
        They differ on pads whose drill has an ``(offset ...)``; SMD pads can have one too."""
        return (self.at[0] + self.offset[0], self.at[1] + self.offset[1])


@dataclass
class Footprint:
    uuid: str
    ref: str
    value: str
    lib_id: str
    at: tuple[float, float]
    angle: float
    side: str  # "F" or "B"
    pads: list[Pad] = field(default_factory=list)
    bbox: tuple[float, float, float, float] | None = None  # from courtyard, else pads
    drawn: tuple[float, float, float, float] | None = None  # of a part without a courtyard: the box round what is drawn of it on silkscreen and fab layer
    holes: list = field(default_factory=list)  # non-plated holes: [((x, y), radius), ...]
    rings: list[Pad] = field(default_factory=list)  # copper around non-plated holes: no net and no pin, so not among ``pads``
    net_tie: bool = False  # the footprint joins nets on purpose (net_tie_pad_groups)
    dnp: bool = False  # marked "do not populate"
    clearance: float = 0.0  # set on the footprint in KiCad: for its pads that set none themselves, and for its holes; 0: none set

    @property
    def prefix(self) -> str:
        return _prefix(self.ref)


@lru_cache(maxsize=65536)
def _prefix(ref: str) -> str:
    m = re.match(r"[A-Za-z_#]+", ref)
    return m.group(0).upper() if m else ""


@dataclass
class Zone:
    uuid: str
    net: str
    layers: list[str]
    priority: int
    keepout: bool
    outline: Polygon | None
    fills: dict[str, list[Polygon]] = field(default_factory=dict)  # layer -> polygons
    clearance: float = 0.0  # the zone's own clearance to other nets (0: board rules only)
    min_thickness: float = 0.0  # the fill drops copper narrower than this
    bans: frozenset = frozenset()  # what a rule area does not allow: "tracks", "vias", "pads", "copperpour", "footprints"
    connect: str = ""  # how it joins its own pads: "" on thermal spokes, "thru_hole_only" (solid to the others), "yes" solid, "no" not at all
    thermal_gap: float = 0.5
    graphic: bool = False  # a filled shape drawn with a net. It has no outline and is never refilled: its copper stays as drawn


@dataclass
class StackupLayer:
    name: str
    type: str
    thickness: float | None
    material: str | None
    epsilon_r: float | None
    loss_tangent: float | None


@dataclass
class Board:
    path: Path
    version: str
    copper_layers: list[str]  # top to bottom
    nets: list[str]
    tracks: list[Track]
    vias: list[Via]
    footprints: list[Footprint]
    zones: list[Zone]
    outline: Polygon | None
    thickness: float
    stackup: list[StackupLayer] | None
    netclasses: dict[str, str]  # net name -> netclass (from .kicad_pro), "Default" omitted
    # rule areas inside footprints: [(outline, copper layers, what is not allowed: {"tracks", "vias", "pads", ...})]
    part_keepouts: list = field(default_factory=list)
    drawn: list[Pad] = field(default_factory=list)  # copper drawn without a net, texts too: see ``loose``
    mask: tuple[float, float] = (0.0, 0.0)  # the narrowest strip of solder mask the board setup allows, and how far the openings reach past the pads
    area: object = None  # all that Edge.Cuts encloses, every piece of a panel, also where a gap in the drawing is too wide for ``outline``; None: nothing
    mask_open: list = field(default_factory=list)  # [(mask layer, shape, what it is)]: where the solder mask is open and no pad's copper is the reason
    printed: list = field(default_factory=list)  # [(text, (x, y), "F" or "B")]: the texts on the silkscreen, but for references and values

    # --- convenience --------------------------------------------------------

    @property
    def pads(self) -> list[Pad]:
        return [p for fp in self.footprints for p in fp.pads]

    @property
    def loose(self) -> list[Pad]:
        """Copper without a net: rings of non-plated holes, and what is drawn. It carries no return current, but new copper has to keep clear of it."""
        return [p for fp in self.footprints for p in fp.rings] + self.drawn

    def footprint(self, ref: str) -> Footprint | None:
        for fp in self.footprints:
            if fp.ref == ref:
                return fp
        return None

    def layer_index(self, layer: str) -> int:
        return self.copper_layers.index(layer)

    def zone_fill(self, layer: str, nets: set[str] | None = None):
        """Union of filled zone copper on ``layer`` (optionally only for ``nets``)."""
        polys = [
            p
            for z in self.zones
            if not z.keepout and (nets is None or z.net in nets)
            for p in z.fills.get(layer, [])
        ]
        return unary_union(polys) if polys else Polygon()


# ---- geometry helpers -------------------------------------------------------


def _rot(x: float, y: float, deg: float) -> tuple[float, float]:
    """Rotate by ``deg`` counter-clockwise as seen on screen (KiCad, y down)."""
    if not deg:
        return x, y
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    return x * c + y * s, -x * s + y * c


def arc_points(start, mid, end, seg: float = ARC_SEG_MM) -> list[tuple[float, float]]:
    """Flatten a three-point arc into a polyline (start and end included)."""
    (x1, y1), (x2, y2), (x3, y3) = start, mid, end
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return [start, end]
    ux = ((x1**2 + y1**2) * (y2 - y3) + (x2**2 + y2**2) * (y3 - y1) + (x3**2 + y3**2) * (y1 - y2)) / d
    uy = ((x1**2 + y1**2) * (x3 - x2) + (x2**2 + y2**2) * (x1 - x3) + (x3**2 + y3**2) * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    a1 = math.atan2(y1 - uy, x1 - ux)
    a2 = math.atan2(y2 - uy, x2 - ux)
    a3 = math.atan2(y3 - uy, x3 - ux)

    def sweep(a, b):
        return (b - a) % (2 * math.pi)

    # pick the direction from a1 to a3 that passes through a2
    if sweep(a1, a2) <= sweep(a1, a3):
        total = sweep(a1, a3)
    else:
        total = sweep(a1, a3) - 2 * math.pi
    n = max(2, int(abs(total) * r / seg) + 1)
    return [(ux + r * math.cos(a1 + total * i / n), uy + r * math.sin(a1 + total * i / n)) for i in range(n + 1)]


def _circle_arc_from_center(center, start, angle_deg):
    """Older KiCad arcs: (start=center) (end=start point) (angle)."""
    cx, cy = center
    sx_, sy_ = start
    r = math.hypot(sx_ - cx, sy_ - cy)
    a0 = math.atan2(sy_ - cy, sx_ - cx)
    total = math.radians(angle_deg)
    n = max(2, int(abs(total) * r / ARC_SEG_MM) + 1)
    return [(cx + r * math.cos(a0 + total * i / n), cy + r * math.sin(a0 + total * i / n)) for i in range(n + 1)]


def _pts(node: list | None) -> list[tuple[float, float]]:
    """Read a ``(pts (xy ..) (arc (start)(mid)(end)) ..)`` list."""
    out: list[tuple[float, float]] = []
    for c in node or ():
        if type(c) is not list:
            continue
        if c[0] == "xy":
            out.append((float(c[1]), float(c[2])))
        elif c[0] == "arc":
            s, m, e = xy(child(c, "start")), xy(child(c, "mid")), xy(child(c, "end"))
            if s and m and e:
                pts = arc_points(s, m, e)
                out.extend(pts if not out or out[-1] != pts[0] else pts[1:])
    return out


def _valid_polys(geom) -> list[Polygon]:
    """Repair KiCad's fractured fill outlines into proper polygons with holes."""
    if geom.is_empty:
        return []
    if not geom.is_valid:
        # "structure" reads a self-touching fractured outline the way KiCad does (holes stay holes);
        # the default "linework" repair can turn a hole joined by touching cuts into copper
        try:
            geom = shapely.make_valid(geom, method="structure")
        except (TypeError, ValueError):  # shapely < 2.1
            geom = geom.buffer(0)
    if isinstance(geom, Polygon):
        return [geom]
    out = []
    for g in getattr(geom, "geoms", []):
        out.extend(_valid_polys(g) if not isinstance(g, Polygon) else [g])
    return [p for p in out if isinstance(p, Polygon) and p.area > 0]


# ---- layers -----------------------------------------------------------------


def _copper_layers(root: list) -> list[str]:
    layers = child(root, "layers")
    names = []
    for c in layers or []:
        if isinstance(c, list) and len(c) >= 3 and str(c[1]).endswith(".Cu"):
            names.append(str(c[1]))

    def order(n: str) -> tuple[int, int]:
        if n == "F.Cu":
            return (0, 0)
        if n == "B.Cu":
            return (2, 0)
        m = re.match(r"In(\d+)\.Cu", n)
        return (1, int(m.group(1)) if m else 0)

    return sorted(set(names), key=order)


def _resolve_layers(spec: list[str], copper: list[str]) -> list[str]:
    out: list[str] = []
    for s in spec:
        s = str(s)
        if s in ("*.Cu", "F&B.Cu"):
            out.extend(copper if s == "*.Cu" else ["F.Cu", "B.Cu"])
        elif s in copper:
            out.append(s)
    seen: set[str] = set()
    return [x for x in out if not (x in seen or seen.add(x))]


def _via_span(a: str, b: str, copper: list[str]) -> list[str]:
    i, j = sorted((copper.index(a), copper.index(b)))
    return copper[i : j + 1]


# ---- pads -------------------------------------------------------------------


def _pad_local_poly(shape: str, w: float, h: float, node: list) -> Polygon:
    if shape == "circle":
        return Point(0, 0).buffer(w / 2, quad_segs=8)
    if shape == "oval":
        if abs(w - h) < 1e-9:
            return Point(0, 0).buffer(w / 2, quad_segs=8)
        if w > h:
            return LineString([(-(w - h) / 2, 0), ((w - h) / 2, 0)]).buffer(h / 2, quad_segs=8)
        return LineString([(0, -(h - w) / 2), (0, (h - w) / 2)]).buffer(w / 2, quad_segs=8)
    if shape == "roundrect":
        r = min(w, h) * (fvalue(node, "roundrect_rratio", 0.25) or 0.0)
        if r <= 1e-6:
            return box(-w / 2, -h / 2, w / 2, h / 2)
        return box(-w / 2 + r, -h / 2 + r, w / 2 - r, h / 2 - r).buffer(r, quad_segs=4)
    if shape == "trapezoid":
        delta = child(node, "rect_delta")
        dx, dy = (float(delta[1]), float(delta[2])) if delta else (0.0, 0.0)
        return Polygon(
            [
                (-w / 2 - dy / 2, h / 2 + dx / 2),
                (w / 2 + dy / 2, h / 2 - dx / 2),
                (w / 2 - dy / 2, -h / 2 + dx / 2),
                (-w / 2 + dy / 2, -h / 2 - dx / 2),
            ]
        )
    if shape == "custom":
        parts = []
        opts = child(node, "options")
        anchor = value(opts, "anchor", "rect") if opts else "rect"
        parts.append(Point(0, 0).buffer(w / 2) if anchor == "circle" else box(-w / 2, -h / 2, w / 2, h / 2))
        prims = child(node, "primitives")
        for p in prims or []:
            if not isinstance(p, list):
                continue
            pw = fvalue(p, "width", 0.0) or 0.0
            if p[0] == "gr_poly":
                pts = _pts(child(p, "pts"))
                if len(pts) >= 3:
                    g = Polygon(pts)
                    parts.append(g.buffer(pw / 2) if pw else g)
            elif p[0] == "gr_circle":
                c, e = xy(child(p, "center")), xy(child(p, "end"))
                if c and e:
                    parts.append(Point(c).buffer(math.dist(c, e) + pw / 2))
            elif p[0] in ("gr_line", "gr_arc"):
                s, e = xy(child(p, "start")), xy(child(p, "end"))
                if s and e:
                    parts.append(LineString([s, e]).buffer(max(pw, 0.01) / 2))
            elif p[0] == "gr_rect":
                s, e = xy(child(p, "start")), xy(child(p, "end"))
                if s and e:
                    parts.append(box(min(s[0], e[0]), min(s[1], e[1]), max(s[0], e[0]), max(s[1], e[1])))
        return unary_union(parts)
    return box(-w / 2, -h / 2, w / 2, h / 2)  # rect and anything unknown


def _transform(geom, angle: float, at: tuple[float, float]):
    """Rotate a local-frame geometry by ``angle`` (KiCad sense) then move to ``at``."""
    a = math.radians(angle)
    c, s = math.cos(a), math.sin(a)
    # x' = x c + y s ; y' = -x s + y c
    return shapely.affinity.affine_transform(geom, [c, s, -s, c, at[0], at[1]])


def _net_name(node: list, net_names: dict[str, str]) -> str:
    n = child(node, "net")
    if n is None or len(n) < 2:
        return ""
    if len(n) >= 3:  # (net 5 "name")
        return str(n[2])
    v = n[1]
    if isinstance(v, sx.QStr):  # KiCad 10 style (net "name")
        return str(v)
    return net_names.get(str(v), "")


def _uuid(node: list) -> str:
    """The item's id: ``uuid`` since KiCad 8, ``tstamp`` before."""
    return value(node, "uuid") or value(node, "tstamp", "")


def _parse_footprint(node: list, copper: list[str], net_names: dict[str, str]) -> Footprint:
    at_node = child(node, "at")
    at = (float(at_node[1]), float(at_node[2]))
    fp_angle = float(at_node[3]) if len(at_node) > 3 else 0.0
    side = "B" if value(node, "layer", "F.Cu") == "B.Cu" else "F"
    ref, val = "", ""
    for p in children(node, "property"):
        if p[1] == "Reference":
            ref = str(p[2])
        elif p[1] == "Value":
            val = str(p[2])
    for t in children(node, "fp_text"):  # KiCad 6/7
        if t[1] == "reference" and not ref:
            ref = str(t[2])
        elif t[1] == "value" and not val:
            val = str(t[2])
    fp = Footprint(
        uuid=str(_uuid(node)),
        ref=ref,
        value=val,
        lib_id=str(node[1]),
        at=at,
        angle=fp_angle,
        side=side,
        net_tie=child(node, "net_tie_pad_groups") is not None,
        dnp="dnp" in [str(a) for a in child(node, "attr") or []],
        clearance=fvalue(node, "clearance", 0.0) or 0.0,
    )
    for pn in children(node, "pad"):
        kind, shape = str(pn[2]), str(pn[3])
        bare = kind == "np_thru_hole"
        if bare:
            pat = child(pn, "at")
            dx, dy = _rot(float(pat[1]), float(pat[2]), fp_angle)
            dn = child(pn, "drill")
            nums = [float(x) for x in (dn[1:] if dn is not None else []) if not isinstance(x, list) and x != "oval"]
            if nums:
                fp.holes.append(((at[0] + dx, at[1] + dy), max(nums) / 2))
            if not nums or child(pn, "size") is None:
                continue
            bore = nums[0], nums[-1]
        pat = child(pn, "at")
        lx, ly = float(pat[1]), float(pat[2])
        pad_angle = float(pat[3]) if len(pat) > 3 else 0.0
        dx, dy = _rot(lx, ly, fp_angle)
        pos = (at[0] + dx, at[1] + dy)
        size = child(pn, "size")
        w, h = float(size[1]), float(size[2])
        layers = _resolve_layers(child(pn, "layers")[1:], copper)
        if not layers:
            continue
        drill_node = child(pn, "drill")
        drill = None
        if drill_node is not None:
            nums = [x for x in drill_node[1:] if not isinstance(x, list) and x != "oval"]
            drill = float(nums[0]) if nums else None
        # the copper is shifted from the pad's position (its hole) in the pad's own rotated frame. Pad angles
        # in the file are absolute, and a footprint on the back is stored already mirrored: no side to handle
        off = child(drill_node, "offset") if drill_node is not None else None
        shift = _rot(float(off[1]), float(off[2]), pad_angle) if off is not None else (0.0, 0.0)
        poly = _transform(_pad_local_poly(shape, w, h, pn), pad_angle, (pos[0] + shift[0], pos[1] + shift[1]))
        if bare and _transform(_pad_local_poly("oval", *bore, pn), pad_angle, pos).buffer(1e-3).covers(poly):
            continue  # the usual mounting hole: the drill takes all of it, and no copper is left
        (fp.rings if bare else fp.pads).append(
            Pad(
                uuid=str(_uuid(pn)),
                footprint=ref,
                number=str(pn[1]),
                net="" if bare else _net_name(pn, net_names),
                kind=kind,
                shape=shape,
                at=pos,
                angle=pad_angle,
                size=(w, h),
                layers=layers,
                drill=drill,
                pinfunction=str(value(pn, "pinfunction", "") or ""),
                pintype=str(value(pn, "pintype", "") or ""),
                poly=poly,
                offset=shift,
                clearance=fvalue(pn, "clearance", 0.0) or fp.clearance,
            )
        )
    # bounding box: courtyard if present, else pads
    crt, seen = [], []
    for kind in ("fp_line", "fp_rect", "fp_poly", "fp_circle", "fp_arc"):
        for g in children(node, kind):
            on = str(value(g, "layer", ""))
            if on.endswith("CrtYd"):
                for key in ("start", "end", "center", "mid"):
                    p = xy(child(g, key))
                    if p:
                        crt.append(p)
                crt.extend(_pts(child(g, "pts")))
            elif on.endswith((".SilkS", ".Fab")):
                seen.append(g)

    def box_of(points) -> tuple[float, float, float, float]:
        pts = [(at[0] + _rot(x, y, fp_angle)[0], at[1] + _rot(x, y, fp_angle)[1]) for x, y in points]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)

    if crt:
        fp.bbox = box_of(crt)
    elif fp.pads:
        fp.bbox = unary_union([p.poly for p in fp.pads]).bounds
        if shape := [p for g in seen for p in _drawn_shape(g)[1]]:
            fp.drawn = box_of(shape)
    return fp


# ---- outline ------------------------------------------------------------------


def _bezier(ctrl: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Flatten a cubic curve given by its four control points."""
    a, b, c, d = ctrl
    n = max(4, int((math.dist(a, b) + math.dist(b, c) + math.dist(c, d)) / ARC_SEG_MM) + 1)
    out = []
    for i in range(n + 1):
        t = i / n
        w = ((1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t**3)
        out.append(tuple(sum(k * p[j] for k, p in zip(w, ctrl)) for j in (0, 1)))
    return out


def _edge_lines(node: list, transform=None) -> list:
    lines = []
    prefix = "fp_" if transform else "gr_"
    for c in node:
        if not isinstance(c, list) or not c or not str(c[0]).startswith(prefix):
            continue
        if value(c, "layer") != "Edge.Cuts":
            continue
        kind = str(c[0])[3:]
        pts: list = []
        if kind == "line":
            pts = [xy(child(c, "start")), xy(child(c, "end"))]
        elif kind == "arc":
            s, m, e = xy(child(c, "start")), xy(child(c, "mid")), xy(child(c, "end"))
            if m:
                pts = arc_points(s, m, e)
            else:
                pts = _circle_arc_from_center(s, e, fvalue(c, "angle", 0.0))
        elif kind == "circle":
            ctr, e = xy(child(c, "center")), xy(child(c, "end"))
            r = math.dist(ctr, e)
            n = max(16, int(2 * math.pi * r / ARC_SEG_MM))
            pts = [(ctr[0] + r * math.cos(2 * math.pi * i / n), ctr[1] + r * math.sin(2 * math.pi * i / n)) for i in range(n + 1)]
        elif kind == "rect":
            s, e = xy(child(c, "start")), xy(child(c, "end"))
            pts = [s, (e[0], s[1]), e, (s[0], e[1]), s]
        elif kind == "poly":
            pts = _pts(child(c, "pts"))
            if pts:
                pts = pts + [pts[0]]
        elif kind == "curve":
            pts = _pts(child(c, "pts"))
            if len(pts) == 4:
                pts = _bezier(pts)
        pts = [p for p in pts if p]
        if len(pts) >= 2:
            if transform:
                pts = [transform(p) for p in pts]
            lines.append(LineString(pts))
    return lines


OUTLINE_JOIN_MM = (0.01, 0.05)  # own choice: gaps between outline ends that are closed, smallest first


def _join_ends(lines: list, tol: float) -> list:
    """Move the ends of open lines that lie within ``tol`` of each other onto one point."""
    spots: list[tuple[float, float]] = []

    def snap(p):
        for q in spots:
            if math.dist(p, q) <= tol:
                return q
        spots.append(p)
        return p

    out = []
    for ln in lines:
        c = list(ln.coords)
        if c[0] != c[-1] and ln.length > 2 * tol:
            c[0], c[-1] = snap(c[0]), snap(c[-1])
        out.append(LineString(c))
    return out


AREA_JOIN_MM = 0.2  # own choice: to tell which parts lie beside the board, its outline may have gaps up to this


def _all_edge_lines(root: list) -> list:
    lines = _edge_lines(root)
    for fp in children(root, "footprint"):
        at_node = child(fp, "at")
        at = (float(at_node[1]), float(at_node[2]))
        ang = float(at_node[3]) if len(at_node) > 3 else 0.0

        def tf(p, at=at, ang=ang):
            r = _rot(p[0], p[1], ang)
            return (at[0] + r[0], at[1] + r[1])

        lines.extend(_edge_lines(fp, tf))
    return lines


def _area(lines: list, pads: list) -> object:
    """Everything the outline encloses, cut-outs included. None if that is less than a quarter of the pads: then it is not the board."""
    for tol in (0.0, *OUTLINE_JOIN_MM, AREA_JOIN_MM):
        merged = shapely.set_precision(unary_union(_join_ends(lines, tol) if tol else lines), 1e-3)
        faces = [Polygon(f.exterior) for f in shapely.ops.polygonize(merged) if f.area > 0]
        if faces and pads and sum(shapely.intersects_xy(area := unary_union(faces), *np.array([p.at for p in pads]).T)) >= 0.25 * len(pads):
            return area
    return None


def _outline(lines: list, pads: list | None = None) -> Polygon | None:
    """The board area from Edge.Cuts, or None when the drawing does not close. With ``pads``, an area
    that misses most of them is not the board (a closed cut-out inside a broken outline)."""
    if not lines:
        return None
    for tol in (0.0, *OUTLINE_JOIN_MM):
        outer = _outline_from(_join_ends(lines, tol) if tol else lines)
        if outer is not None and not (pads and sum(outer.intersects(Point(p.at)) for p in pads) < 0.5 * len(pads)):
            return outer
    return None


def _outline_from(lines: list) -> Polygon | None:
    merged = shapely.set_precision(unary_union(lines), 1e-3)
    faces = [f for f in shapely.ops.polygonize(merged) if f.area > 0]
    if not faces:
        return None
    faces.sort(key=lambda f: f.area, reverse=True)
    outer = Polygon(faces[0].exterior)
    for f in faces[1:]:
        if outer.contains(f.representative_point()) and f.area < outer.area:
            # a face inside the outer one is either a cut-out or the board itself
            # when nested; treat nested faces of odd depth as holes
            depth = sum(1 for g in faces if g is not f and Polygon(g.exterior).contains(f.representative_point()))
            if depth % 2 == 1:
                outer = outer.difference(Polygon(f.exterior))
    outer = outer if isinstance(outer, Polygon) else max(_valid_polys(outer), key=lambda p: p.area)
    return shapely.from_wkb(shapely.to_wkb(outer))  # without the grid of set_precision: a remembered board has lost it, and buffers would come out differently


# ---- copper drawn as graphics -----------------------------------------------------


def _filled(node: list) -> bool:
    """``(fill yes)`` or ``(fill solid)``. A polygon without the entry is filled: so KiCad 6 and 7 read it."""
    f = child(node, "fill")
    if f is None:
        return node[0] in ("gr_poly", "fp_poly")
    f = child(f, "type") or f  # (fill (type solid)) in some files
    return str(f[1]) not in ("no", "none") if len(f) > 1 else False


def _copper_of(g: list, copper: list[str]) -> str:
    """The copper layer a graphic is on, or "". One that opens the mask as well names both layers."""
    on = [str(x) for x in (child(g, "layers") or ["", value(g, "layer", "")])[1:]]
    return next((x for x in on if x in copper), "")


def _drawn_shape(g: list) -> tuple[float, list, bool]:
    """(line width, points, is it filled) of a ``gr_`` or ``fp_`` shape, in its own frame. No points: nothing that can be read."""
    kind = str(g[0])[3:]
    width = fvalue(child(g, "stroke") or g, "width", 0.0) or 0.0
    s, e, pts = xy(child(g, "start")), xy(child(g, "end")), []
    if kind == "line":
        pts = [s, e]
    elif kind == "arc":
        m = xy(child(g, "mid"))
        pts = arc_points(s, m, e) if s and m and e else _circle_arc_from_center(s, e, fvalue(g, "angle", 0.0)) if s and e and child(g, "angle") else []
    elif kind == "curve":
        pts = _pts(child(g, "pts"))
        pts = _bezier(pts) if len(pts) == 4 else []
    elif kind == "rect":
        pts = [s, (e[0], s[1]), e, (s[0], e[1]), s] if s and e else []
    elif kind == "circle":
        c = xy(child(g, "center"))
        pts = [*(Point(c).buffer(math.dist(c, e), quad_segs=16).exterior.coords)] if c and e and math.dist(c, e) > 0 else []
    elif kind == "poly":
        pts = _pts(child(g, "pts"))
        pts = [*pts, pts[0]] if len(pts) >= 3 else []
    return width, [] if any(p is None for p in pts) else pts, kind in ("rect", "circle", "poly") and _filled(g)


def _filled_polys(pts: list, width: float) -> list[Polygon]:
    polys = _valid_polys(Polygon(pts))
    return _valid_polys(unary_union([p.buffer(width / 2, quad_segs=8) for p in polys])) if width else polys


def _text_room(node: list, text: str) -> tuple[Polygon, float] | None:
    """The box that holds a text in KiCad's stroke font, around (0, 0), and its angle. The widest letter, W, takes 1.1 times its size.
    None for a hidden or empty one."""
    fx = child(node, "effects") or []
    if not text.strip() or any("hide" in n or str(value(n, "hide", "no")) == "yes" for n in (node, fx)):
        return None
    font, just, lines = child(fx, "font") or [], child(fx, "justify") or [], text.split("\n")
    size, thick = child(font, "size") or ["size", "1", "1"], float(value(font, "thickness", 0.15) or 0.15)
    w, h = 1.12 * max(map(len, lines)) * float(size[2]) + thick, float(size[1]) * (1.05 + 1.62 * (len(lines) - 1)) + thick
    x = 0.0 if "left" in just else -w if "right" in just else -w / 2
    y = 0.0 if "top" in just else -h if "bottom" in just else -h / 2
    x = -x - w if "mirror" in just else x
    at = child(node, "at") or []
    up = float(size[1])
    room = shapely.box(x, y - 0.15 * up, x + w, y + h + 0.3 * up)  # "|" and "j" reach out of the line (measured with KiCad 9.0.1)
    return room.buffer(up / 4) if "knockout" in (child(node, "layer") or []) else room, float(at[3]) if len(at) > 3 and not isinstance(at[3], list) else 0.0


def _drawn_loose(root: list, copper: list[str], net_names: dict[str, str]) -> list[Pad]:
    """Copper drawn without a net: every shape and text on a copper layer of a part (a logo, an aerial, a net tie), and the
    board's own shapes and texts that have none. Pictures are left out: KiCad does not make them of copper."""
    out: list[Pad] = []

    def add(g: list, ref: str, polys: list, layer: str, room: str = "") -> None:
        """``room``: "text" if this is the box of a text and not its copper."""
        out.extend(Pad(uuid=str(_uuid(g)), footprint=ref, number="", net="", kind="drawn", shape="custom", at=(p.centroid.x, p.centroid.y), angle=0.0,
                       size=(0.0, 0.0), layers=[layer], drill=None, pinfunction="", pintype=room, poly=p) for p in polys)

    def read(node: list, prefix: str, ref: str, val: str, at: tuple[float, float], turn: float) -> None:
        for g in node:
            if not isinstance(g, list) or not g or not str(g[0]).startswith((prefix, "property")) or not (layer := _copper_of(g, copper)):
                continue
            kind = str(g[0]).removeprefix(prefix)
            if prefix == "gr_" and _net_name(g, net_names):
                continue  # see _drawn_copper
            if kind in ("text", "property"):
                text = str(g[1] if prefix == "gr_" else g[2]).replace("${REFERENCE}", ref).replace("${VALUE}", val)
                if room := _text_room(g, text):
                    x, y = _rot(*xy(child(g, "at")), turn)
                    add(g, ref, [_transform(room[0], room[1], (at[0] + x, at[1] + y))], layer, "text")
                continue
            if kind == "text_box":
                s, e = xy(child(g, "start")), xy(child(g, "end"))
                width, pts, filled = 0.0, [s, (e[0], s[1]), e, (s[0], e[1]), s] if s and e else _pts(child(g, "pts")), True
            else:
                width, pts, filled = _drawn_shape(g)
            if len(pts) < (4 if filled else 2) or not filled and (width <= 0 or LineString(pts).length == 0):
                continue
            shape = _filled_polys(pts, width) if filled else _valid_polys(LineString(pts).buffer(width / 2 + (0.005 if len(pts) > 5 else 0), quad_segs=8))  # chords lie inside a curve
            add(g, ref, [_transform(p, turn, at) for p in shape], layer, "text" if kind == "text_box" else "")

    read(root, "gr_", "", "", (0.0, 0.0), 0.0)
    for f in children(root, "footprint"):
        at, names = child(f, "at"), {str(p[1]): str(p[2]) for p in children(f, "property")} | {str(t[1]).capitalize(): str(t[2]) for t in children(f, "fp_text")}
        read(f, "fp_", names.get("Reference", ""), names.get("Value", ""), (float(at[1]), float(at[2])), float(at[3]) if len(at) > 3 else 0.0)
    return out


MASKS = ("F.Mask", "B.Mask")


def _mask_openings(root: list, copper: list[str]) -> list[tuple[str, Polygon, str]]:
    """(mask layer, shape, what it is) of everything that opens the solder mask and is not the opening of a pad's own copper: shapes, texts,
    text boxes and zones on a mask layer, of the board or of a part, and pads that lie on a mask layer but on no copper. Copper under such
    an opening is left bare; KiCad reports it as a bridge when the copper is of two nets.

    A text counts as the area it covers, not letter by letter: what KiCad drew of it (``render_cache``) with a line round it, or
    else the box of ``_text_room``."""
    out: list[tuple[str, Polygon, str]] = []

    def on(g: list, key: str = "layers") -> list[str]:
        named = [str(x) for x in (child(g, key) or ["", value(g, "layer", "")])[1:]]
        return [m for m in MASKS if m in named or "*.Mask" in named or "F&B.Mask" in named]

    def read(node: list, prefix: str, ref: str, val: str, at: tuple[float, float], turn: float) -> None:
        whose = f"in {ref}" if ref else "on the board"
        for g in node:
            if not isinstance(g, list) or not g or not isinstance(g[0], str):
                continue
            kind = str(g[0]).removeprefix(prefix)
            if g[0] == "zone":  # stored in board coordinates, also in a part
                fills = [Polygon(pts) for f in children(g, "filled_polygon") if len(pts := _pts(child(f, "pts"))) >= 3]
                edge = _pts(child(child(g, "polygon") or [], "pts"))
                polys = fills or ([Polygon(edge)] if len(edge) >= 3 else [])
                if child(g, "keepout") is None:
                    out.extend((m, q, f"a zone {whose}") for m in on(g) for p in polys for q in _valid_polys(p))
                continue
            if g[0] == "pad" and prefix == "fp_":
                size, pat = child(g, "size"), child(g, "at")
                if size is None or pat is None or _resolve_layers([str(x) for x in (child(g, "layers") or [])[1:]], copper) or not on(g):
                    continue  # a pad with copper: its opening is its own
                x, y = _rot(float(pat[1]), float(pat[2]), turn)
                poly = _transform(_pad_local_poly(str(g[3]), float(size[1]), float(size[2]), g), float(pat[3]) if len(pat) > 3 else 0.0, (at[0] + x, at[1] + y))
                out.extend((m, q, f"a mask opening of {ref}") for m in on(g) for q in _valid_polys(poly))
                continue
            if not str(g[0]).startswith((prefix, "property")) or not (masks := on(g)):
                continue
            if kind in ("text", "property"):
                text = str(g[1] if prefix == "gr_" else g[2]).replace("${REFERENCE}", ref).replace("${VALUE}", val)
                if not (room := _text_room(g, text)):
                    continue
                x, y = _rot(*xy(child(g, "at")), turn)
                cached = [p for c in children(g, "render_cache") for q in children(c, "polygon") for p in _pts(child(q, "pts"))]
                # the cache is in board coordinates, and there for a font of the computer's own, whose width nothing else here tells
                shapes = _valid_polys(shapely.MultiPoint(cached).convex_hull if len(cached) >= 3 else _transform(room[0], room[1], (at[0] + x, at[1] + y)))
            elif kind == "text_box":
                s, e = xy(child(g, "start")), xy(child(g, "end"))
                pts = [s, (e[0], s[1]), e, (s[0], e[1]), s] if s and e else _pts(child(g, "pts"))
                shapes = [_transform(p, turn, at) for p in _filled_polys(pts, 0.0)] if len(pts) >= 4 else []
            else:
                width, pts, filled = _drawn_shape(g)
                if len(pts) < (4 if filled else 2) or not filled and (width <= 0 or LineString(pts).length == 0):
                    continue
                shape = _filled_polys(pts, width) if filled else _valid_polys(LineString(pts).buffer(width / 2 + (0.005 if len(pts) > 5 else 0), quad_segs=8))
                shapes = [_transform(p, turn, at) for p in shape]
            what = f"a text {whose}" if kind in ("text", "property", "text_box") else f"a shape drawn {whose}"
            out.extend((m, p, what) for m in masks for p in shapes if not p.is_empty)

    read(root, "gr_", "", "", (0.0, 0.0), 0.0)
    for f in children(root, "footprint"):
        at, names = child(f, "at"), {str(p[1]): str(p[2]) for p in children(f, "property")} | {str(t[1]).capitalize(): str(t[2]) for t in children(f, "fp_text")}
        read(f, "fp_", names.get("Reference", ""), names.get("Value", ""), (float(at[1]), float(at[2])), float(at[3]) if len(at) > 3 else 0.0)
    return out


def _drawn_copper(root: list, copper: list[str], net_names: dict[str, str]) -> tuple[list[Track], list[Zone]]:
    """Graphics on a copper layer that have a net: (lines and outlines as tracks, filled shapes as fills of that net).

    KiCad treats them as copper of the net. Those without a net, and texts, are in ``_drawn_loose``."""
    tracks, shapes = [], []
    for g in root:
        if not isinstance(g, list) or not g or not str(g[0]).startswith("gr_"):
            continue
        layer, net = _copper_of(g, copper), _net_name(g, net_names)
        if not layer or not net:
            continue
        uid = str(_uuid(g))
        width, pts, filled = _drawn_shape(g)
        if len(pts) < 2:
            continue
        if filled:
            polys = _filled_polys(pts, width)
            if polys:
                shapes.append(Zone(uuid=uid, net=net, layers=[layer], priority=0, keepout=False, outline=None, fills={layer: polys}, graphic=True))
        elif width > 0 and LineString(pts).length > 0:
            # ``is_arc``: read and measured like any track, but never dragged as a straight one
            tracks.append(Track(uuid=uid, layer=layer, net=net, width=width, pts=pts, is_arc=True, graphic=True))
    return tracks, shapes


# ---- stackup / project --------------------------------------------------------


def _stackup(root: list) -> list[StackupLayer] | None:
    setup = child(root, "setup")
    st = child(setup, "stackup") if setup else None
    if st is None:
        return None
    out = []
    for ln in children(st, "layer"):
        out.append(
            StackupLayer(
                name=str(ln[1]),
                type=str(value(ln, "type", "")),
                thickness=fvalue(ln, "thickness"),
                material=(str(value(ln, "material")) if value(ln, "material") is not None else None),
                epsilon_r=fvalue(ln, "epsilon_r"),
                loss_tangent=fvalue(ln, "loss_tangent"),
            )
        )
    return out


def _bans(zone: list) -> frozenset:
    return frozenset(str(k[0]) for k in child(zone, "keepout") or [] if isinstance(k, list) and len(k) > 1 and k[1] == "not_allowed")


def _netclasses(pro_path: Path, nets: list[str]) -> dict[str, str]:
    if not pro_path.exists():
        return {}
    try:
        data = json.loads(pro_path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    ns = data.get("net_settings") or {}
    classes = ns.get("classes") or []
    # KiCad 9 and 10 give each class a priority; the lowest number wins when a net is in several
    prio = {c.get("name"): c.get("priority", 0) for c in classes}
    found: dict[str, list[str]] = {}
    for pat in ns.get("netclass_patterns") or []:
        rx = re.compile("^" + re.escape(pat.get("pattern", "")).replace(r"\*", ".*").replace(r"\?", ".") + "$")
        for n in nets:
            if rx.match(n):
                found.setdefault(n, []).append(pat.get("netclass", ""))
    # KiCad 6 lists the nets inside each class instead
    known = {n.replace("{slash}", "/"): n for n in nets}
    for c in classes:
        for n in c.get("nets") or []:
            found.setdefault(known.get(str(n).replace("{slash}", "/"), str(n)), []).append(c.get("name", ""))
    for n, cls in (ns.get("netclass_assignments") or {}).items():
        # a string up to KiCad 8, a list since KiCad 9
        found.setdefault(n, []).extend(cls if isinstance(cls, list) else [cls])
    out = {}
    for n, cs in found.items():
        cs = [c for c in cs if c and c != "Default"]
        if cs:
            # equal or missing priorities: the later entry wins, so an explicit assignment beats a pattern
            out[n] = min(reversed(cs), key=lambda c: prio.get(c, 0))
    return out


# ---- file format ----------------------------------------------------------------

FORMAT_V6 = 20211014  # KiCad 6.0: first release with (footprint ...) and three-point arcs
FORMAT_V8 = 20240108  # KiCad 8.0: first release with (uuid ...) on every item
FORMAT_V9 = 20241229  # KiCad 9.0
FORMAT_NEWEST = 20260206  # KiCad 10.0: newest format this reader was checked against


class UnsupportedBoardFormat(ValueError):
    """The board file is too old to read correctly."""


def _format_number(version: str) -> int | None:
    return int(version) if version.isdigit() else None


def _refuse_old_format(root: list, path: Path) -> None:
    v = _format_number(str(value(root, "version", "")))
    if child(root, "module") is not None or (v is not None and v < FORMAT_V6):
        raise UnsupportedBoardFormat(
            f"{path.name} was saved by KiCad 5 or older (file format {v if v is not None else 'unknown'}). Its footprints and pads cannot be "
            "read, so any result would be wrong. Open the board in KiCad 9, press B to refill the zones, save it, then open it here again."
        )


def format_warning(board: Board) -> dict | None:
    """A warning about the board's file format, or None for KiCad 8 to 10."""
    v = _format_number(board.version)
    if v is not None and FORMAT_V8 <= v <= FORMAT_NEWEST:
        return None
    if v is not None and v < FORMAT_V8:
        release = "KiCad 7" if v >= 20221018 else "KiCad 6"
        return {
            "code": "old_format",
            "severity": "warning",
            "message": f"This board was saved by {release} (file format {v}). Its copper, pads and nets are read correctly, "
                       "and fixes can be written to it.",
            "action": f"After you apply a fix or move, open the board in KiCad 9 or later: {release} may no longer open the file. If you still use {release}, write to a copy.",
        }
    return {
        "code": "unknown_format",
        "severity": "warning",
        "message": f"This board's file format ({board.version or 'none given'}) is newer than KiCad 10 or not known, so parts of it may be read wrongly.",
        "action": "Check the track, pad and zone counts against KiCad before you trust the findings.",
    }


def _strip_pin_suffix(footprints: list[Footprint], version: int | None) -> None:
    """Most KiCad 10 files write pin functions as name_padnumber ('BSNL_20' on pad 20). Drop the suffix,
    or no pin rule matches; only when nearly every pin of the board has it ('Pin_1' is a real name)."""
    if version is None or version <= FORMAT_V9:
        return
    pads = [p for fp in footprints for p in fp.pads if p.pinfunction and p.number]
    suffixed = [p for p in pads if p.pinfunction.endswith("_" + p.number)]
    if len(suffixed) >= 0.9 * len(pads):
        for p in suffixed:
            p.pinfunction = p.pinfunction[: -len(p.number) - 1]


# ---- deliberate joins between nets ------------------------------------------------


@dataclass
class NetBridge:
    """A part that joins nets at DC on purpose, so return current can pass from one to the other there."""

    ref: str
    kind: str  # "0R" | "net_tie" | "solder_bridge"
    nets: tuple[str, ...]  # sorted; usually two
    at: tuple[float, float]
    uuid: str


# standing alone: not the unit in "100NF", nor the head of a part number ("NC7SZ125")
_NOT_FITTED = re.compile(r"(?:^|[^A-Za-z0-9])(?:DNP|DNF|DNI|DNM|NF|NC|NA|N/A|NM)(?:$|[^A-Za-z0-9])")


def not_fitted(fp: Footprint) -> bool:
    """Marked 'do not populate' in KiCad, or by a value such as DNP, NF or NA."""
    return fp.dnp or bool(_NOT_FITTED.search(fp.value))


def parse_ohms(value: str) -> float | None:
    """'0R' 0, '0R01' 0.01, 'R010' 0.01, '5m' and '5mR' 0.005, '4k7' 4700, '1M' 1e6, '0.5' 0.5; else None."""
    value = re.sub(r"^\s*R(?:ES)?[-_ ](?=\d*[.,]?\d*\s*(?:[mkM]|[Rr]|Ω|[Oo]hm))", "", value or "")  # a library part name: R-4k7-0402; not R_0402
    m = re.match(r"^\s*(\d*)([.,]?)(\d*)\s*(m|k|K|M|R|r|E|Ω|Ohms?|ohms?|OHMS?)?(\d*)", value or "")
    if not m or not (m.group(1) or m.group(3) or (m.group(4) and m.group(5))):
        return None
    unit, tail = m.group(4) or "", m.group(5)
    if tail and m.group(2):
        return None
    num = float(f"{m.group(1) or 0}.{m.group(3) or tail or 0}") if m.group(2) or tail else float(m.group(1))
    return num * {"m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6}.get(unit, 1.0)


def net_bridges(board: Board) -> list[NetBridge]:
    """Fitted 0R resistors, net ties and closed solder jumpers that join two or more nets.

    Inductors and ferrites are left out: they pass DC but not the frequencies that matter here."""
    out = []
    for fp in board.footprints:
        nets = tuple(sorted({p.net for p in fp.pads if p.net and not p.net.startswith("unconnected-")}))
        if len(nets) < 2 or not_fitted(fp):
            continue
        if fp.net_tie or fp.prefix == "NT" or re.search(r"net[_-]?tie", f"{fp.lib_id} {fp.value}", re.I):
            kind = "net_tie"
        elif re.search(r"jumper", fp.lib_id, re.I):
            if not re.search(r"bridged", fp.lib_id, re.I):
                continue
            kind = "solder_bridge"
        elif len(nets) == 2 and parse_ohms(fp.value) == 0 and (fp.prefix == "R" or re.match(r"resistor|(?:.*:)?R_", fp.lib_id, re.I)):
            kind = "0R"
        else:
            continue
        out.append(NetBridge(fp.ref, kind, nets, fp.at, fp.uuid))
    return out


# ---- branches that carry no signal --------------------------------------------------

STRAP_MIN_OHM = 1000.0  # own choice: from here up a resistor to a supply or ground sets a level and does not terminate a line


def _carries_nothing(fp: Footprint, net: str, rails: set[str]) -> bool:
    """A test point, a part that is not fitted, or a strap resistor from ``net`` to a supply or ground."""
    if fp.prefix == "TP" or "testpoint" in re.sub(r"[^a-z]", "", fp.lib_id.lower()) or not_fitted(fp):
        return True
    other = {p.net for p in fp.pads if p.net} - {net}
    return fp.prefix == "R" and len(fp.pads) == 2 and bool(other) and other <= rails and (parse_ohms(fp.value) or 0.0) >= STRAP_MIN_OHM


def quiet_branches(board: Board, net: str, tracks: list[Track], vias: list[Via], pads: list[Pad], rails: set[str]) -> tuple[set[int], set[int]]:
    """(ids of tracks, ids of pads) of ``net`` that lead only to parts ``_carries_nothing`` is true for.

    The net is a graph of joints (pads, vias, track ends) and tracks. Ends at a quiet pad are taken away one
    after the other, back to where the branch leaves the rest. A loop is left alone, and so is a track that
    ends in the open: that may be unfinished, or an antenna."""
    parts = {p.footprint for p in pads}
    fps = {fp.ref: fp for fp in board.footprints if fp.ref in parts}
    quiet = {i for i, p in enumerate(pads) if p.footprint in fps and _carries_nothing(fps[p.footprint], net, rails)}
    if not quiet or not tracks:
        return set(), {id(pads[i]) for i in quiet}
    # joints: (layers, shape, pad index or None)
    joints = [(set(p.layers), p.poly, i) for i, p in enumerate(pads)] + [(set(via_layers(board, v)), Point(v.at).buffer(v.size / 2), None) for v in vias]
    joints += [({l}, g, None) for z in board.zones if z.net == net and not z.keepout for l, gs in z.fills.items() for g in gs]
    joints += [({t.layer}, Point(e).buffer(0.01), None) for t in tracks for e in (t.pts[0], t.pts[-1])]
    root = list(range(len(joints)))

    def find(i):
        while root[i] != i:
            root[i] = root[root[i]]
            i = root[i]
        return i

    tree = shapely.STRtree([g for _, g, _ in joints])
    for i, j in zip(*tree.query([g for _, g, _ in joints], predicate="intersects")):
        if i < j and joints[i][0] & joints[j][0]:
            root[find(int(j))] = find(int(i))
    held: dict[int, list[int]] = {}
    for i, (_, _, pad) in enumerate(joints):
        held.setdefault(find(i), [])
        if pad is not None:
            held[find(i)].append(pad)
    # a track reaches every joint its copper touches, a branch in its middle included
    reach: list[set[int]] = [set() for _ in tracks]
    at: dict[int, set[int]] = {r: set() for r in held}
    for k, j in zip(*tree.query([t.line for t in tracks], predicate="dwithin", distance=[t.width / 2 for t in tracks])):
        if tracks[k].layer in joints[j][0]:
            r = find(int(j))
            reach[k].add(r)
            at[r].add(int(k))
    gone: set[int] = set()
    todo = [r for r, ps in held.items() if ps and set(ps) <= quiet and len(at[r]) <= 1]
    dead = set(todo)
    while todo:
        r = todo.pop()
        for k in list(at[r]):
            reach[k].discard(r)
            if len(reach[k]) <= 1:
                gone.add(k)
                for q in reach[k]:
                    at[q].discard(k)
                    if q not in dead and len(at[q]) <= 1 and set(held[q]) <= quiet:
                        dead.add(q)
                        todo.append(q)
    return {id(tracks[k]) for k in gone}, {id(pads[i]) for i in quiet}


# ---- entry point ----------------------------------------------------------------


KEEP_READ = 3  # own choice: so many files stay read, a few MB each. One save is read by the analysis, the questions, the feed and the KiCad checks
_read: dict[bytes, bytes] = {}  # what a file says -> its board, pickled, the last used at the end
_read_lock = threading.Lock()


@sx.no_collecting()
def load_board(path: str | Path, data: bytes | None = None, root: list | None = None) -> Board:
    """``data``: the file's bytes, if already read (the project file is still read from beside ``path``). ``root``: the same, parsed already; it is only read.

    What was read is remembered by the content of the file alone, never by its name or time. Every caller gets a board of its own."""
    path = Path(path)
    if data is None and root is None:
        data = path.read_bytes()
    key = hashlib.sha256(data).digest() if data is not None else None
    with _read_lock:
        kept = _read.pop(key, None)
        if kept:
            _read[key] = kept
    if kept:
        board = pickle.loads(kept)
    else:
        board = _board(path, sx.parse(data.decode("utf-8").replace("\r\n", "\n")) if root is None else root)
        if key:
            kept = pickle.dumps(board, pickle.HIGHEST_PROTOCOL)
            with _read_lock:
                _read[key] = kept
                for old in list(_read)[:-KEEP_READ]:
                    del _read[old]
    board.path, board.netclasses = path, _netclasses(path.with_suffix(".kicad_pro"), board.nets)
    return board


def _printed(root: list) -> list:
    from .printed import read  # here: that module builds on this one

    return read(root)


def _board(path: Path, root: list) -> Board:
    """The board a parsed file describes, without what the project file says. ``path`` is for the messages."""
    if root[0] != "kicad_pcb":
        raise ValueError(f"{path} is not a KiCad board file")
    _refuse_old_format(root, path)
    copper = _copper_layers(root)
    net_names = {str(n[1]): str(n[2]) for n in children(root, "net") if len(n) >= 3}

    tracks: list[Track] = []
    for s in children(root, "segment"):
        layer = str(value(s, "layer"))
        if layer not in copper:
            continue
        tracks.append(
            Track(
                uuid=str(_uuid(s)),
                layer=layer,
                net=_net_name(s, net_names),
                width=fvalue(s, "width", 0.2),
                pts=[xy(child(s, "start")), xy(child(s, "end"))],
            )
        )
    for a in children(root, "arc"):
        layer = str(value(a, "layer"))
        if layer not in copper:
            continue
        tracks.append(
            Track(
                uuid=str(_uuid(a)),
                layer=layer,
                net=_net_name(a, net_names),
                width=fvalue(a, "width", 0.2),
                pts=arc_points(xy(child(a, "start")), xy(child(a, "mid")), xy(child(a, "end"))),
                is_arc=True,
            )
        )

    vias: list[Via] = []
    for v in children(root, "via"):
        ly = [str(x) for x in (child(v, "layers") or [])[1:]]
        if len(ly) < 2:
            ly = [copper[0], copper[-1]]
        vias.append(
            Via(
                uuid=str(_uuid(v)),
                at=xy(child(v, "at")),
                size=fvalue(v, "size", 0.6),
                drill=fvalue(v, "drill", 0.3),
                layers=(ly[0], ly[1]),
                net=_net_name(v, net_names),
            )
        )

    footprints = [_parse_footprint(f, copper, net_names) for f in children(root, "footprint")]
    _strip_pin_suffix(footprints, _format_number(str(value(root, "version", ""))))

    zones: list[Zone] = []
    for z in children(root, "zone"):
        zl = child(z, "layers")
        layers = _resolve_layers(zl[1:], copper) if zl else _resolve_layers([value(z, "layer", "")], copper)
        poly_pts = _pts(child(child(z, "polygon") or [], "pts"))
        zone = Zone(
            uuid=str(_uuid(z)),
            net=str(value(z, "net_name", "") or _net_name(z, net_names)),
            layers=layers,
            priority=int(value(z, "priority", "0")),
            keepout=child(z, "keepout") is not None,
            bans=_bans(z),
            outline=Polygon(poly_pts) if len(poly_pts) >= 3 else None,
            clearance=fvalue(child(z, "connect_pads") or [], "clearance", 0.0),
            min_thickness=fvalue(z, "min_thickness", 0.0),
            connect=next((str(a) for a in (child(z, "connect_pads") or [])[1:] if not isinstance(a, list)), ""),
            thermal_gap=fvalue(child(z, "fill") or [], "thermal_gap", 0.5),
        )
        for fpoly in children(z, "filled_polygon"):
            layer = str(value(fpoly, "layer", layers[0] if layers else ""))
            pts = _pts(child(fpoly, "pts"))
            if len(pts) >= 3:
                zone.fills.setdefault(layer, []).extend(_valid_polys(Polygon(np.array(pts))))
        zones.append(zone)

    drawn_tracks, drawn_shapes = _drawn_copper(root, copper, net_names)
    tracks += drawn_tracks
    zones += drawn_shapes

    part_keepouts = []  # KiCad stores them in board coordinates
    for f in children(root, "footprint"):
        for z in children(f, "zone"):
            banned = _bans(z)
            zl, pts = child(z, "layers"), _pts(child(child(z, "polygon") or [], "pts"))
            on = _resolve_layers(zl[1:] if zl else [value(z, "layer", "")], copper)
            if banned and on and len(pts) >= 3:
                part_keepouts.append((Polygon(pts).buffer(0), on, banned))

    nets = sorted({n for n in net_names.values() if n} | {t.net for t in tracks if t.net} | {p.net for f in footprints for p in f.pads if p.net}
                  | {v.net for v in vias if v.net} | {z.net for z in zones if z.net})  # KiCad 10 files have no net table

    edges = _all_edge_lines(root)
    return Board(
        path=path,
        version=str(value(root, "version", "")),
        copper_layers=copper,
        nets=nets,
        tracks=tracks,
        vias=vias,
        footprints=footprints,
        zones=zones,
        outline=_outline(edges, [p for f in footprints for p in f.pads]),
        area=_area(edges, [p for f in footprints for p in f.pads]) if edges else None,
        thickness=fvalue(child(root, "general") or [], "thickness", 1.6),
        stackup=_stackup(root),
        netclasses={},
        part_keepouts=part_keepouts,
        drawn=_drawn_loose(root, copper, net_names),
        mask=tuple(fvalue(child(root, "setup") or [], k, 0.0) for k in ("solder_mask_min_width", "pad_to_mask_clearance")),
        mask_open=_mask_openings(root, copper),
        printed=_printed(root),
    )


def via_layers(board: Board, via: Via) -> list[str]:
    return _via_span(via.layers[0], via.layers[1], board.copper_layers)
