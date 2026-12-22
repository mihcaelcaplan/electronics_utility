"""Published fab limits that KiCad's DRC cannot test, measured on the board file itself.

* the smallest SMD pad and BGA pad (what applies depends on the pad's type and the board's finish),
* the length of a plated slot against its width,
* the spacing between slots and other holes (KiCad compares round holes only),
* the copper ring of non-plated holes.

It also picks which of the limits nobody checks could matter for this board (``could_matter``).

``fab_rules.check`` runs these on the board as it is and on every proposal. A check that fails
raises, and the caller says "could not be checked": it is never counted as a pass.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property

from shapely import STRtree
from shapely.geometry import LineString, Point, box
from shapely.ops import nearest_points, polygonize, unary_union

from .board import _pad_local_poly, _rot, _transform, _uuid
from .sexpr import QStr, child, children, value

TOL = 0.0006  # mm: what KiCad's own DRC forgives

# finishes KiCad offers in its stackup dialog. "None" is its default and says nothing
GOLD = {"enig", "immersion gold"}
OTHER_FINISH = {"enepig", "hal snpb", "hal lead-free", "hard gold", "immersion tin", "immersion nickel", "immersion silver", "ht_osp", "osp"}
_BALL = re.compile(r"[A-Z]{1,2}\d{1,2}$")
_BALL_PACKAGE = re.compile(r"BGA|CSP|WLP|WLB", re.I)


@dataclass
class Hole:
    uuid: str
    name: str
    line: LineString | Point  # the middle line of a slot, the centre of a round hole
    width: float
    length: float
    kind: str  # via | plated | npth
    pad: tuple | None = None  # (which footprint, pad number)

    @property
    def slot(self) -> bool:
        return self.length > self.width + 1e-6


@dataclass
class PadShape:
    uuid: str
    ref: str
    number: str
    kind: str  # smd | connect | thru_hole | np_thru_hole
    shape: str
    size: tuple[float, float]
    at: tuple[float, float]
    layers: list[str]
    bga: bool
    node: list
    angle: float
    part: int  # which footprint: references are not always unique
    margin: float | None = None  # its own or its footprint's mask margin
    hole: Hole | None = None

    @cached_property
    def poly(self):
        d = child(self.node, "drill")
        off = child(d, "offset") if d is not None else None
        dx, dy = _rot(float(off[1]), float(off[2]), self.angle) if off is not None else (0.0, 0.0)
        return _transform(_pad_local_poly(self.shape, *self.size, self.node), self.angle, (self.at[0] + dx, self.at[1] + dy))

    @property
    def name(self) -> str:
        return f"{self.ref or 'a part without a reference'} pad {self.number}" if self.number else f"{self.ref or 'a part without a reference'}"

    def on(self, side: str, what: str) -> bool:
        return any(x in (f"{side}.{what}", f"*.{what}", f"F&B.{what}") for x in self.layers)

    @property
    def sides(self) -> list[str]:
        """The outer sides on which it is bare copper."""
        return [s for s in "FB" if self.on(s, "Cu") and self.on(s, "Mask")]


def _ref(f: list) -> str:
    for p in children(f, "property"):
        if p[1] == "Reference":
            return str(p[2])
    return next((str(t[2]) for t in children(f, "fp_text") if t[1] == "reference"), "")


def _num(node: list, key: str) -> float | None:
    v = value(node, key)
    return None if v is None else float(v)


class Copper:
    """The pads and holes of a board, read once from the parsed file, with true slot shapes."""

    def __init__(self, root: list):
        self.root = root
        self.pads: list[PadShape] = []
        self.vias: list[Hole] = []
        for k, f in enumerate(children(root, "footprint")):
            fa = child(f, "at")
            fx, fy, fr = float(fa[1]), float(fa[2]), float(fa[3]) if len(fa) > 3 else 0.0
            nodes, ref, own = list(children(f, "pad")), _ref(f), _num(f, "solder_mask_margin")
            round_balls = sum(str(p[3]) == "circle" and str(p[2]) == "smd" and bool(_BALL.match(str(p[1]))) for p in nodes)
            balls = round_balls >= 4 or bool(_BALL_PACKAGE.search(str(f[1])))
            for p in nodes:
                at, size = child(p, "at"), child(p, "size")
                x, y = _rot(float(at[1]), float(at[2]), fr)
                w, h = float(size[1]), float(size[2])
                m = _num(p, "solder_mask_margin")
                pad = PadShape(
                    uuid=str(_uuid(p)), ref=ref, number=str(p[1]), kind=str(p[2]), shape=str(p[3]), size=(w, h), at=(fx + x, fy + y),
                    layers=[str(v) for v in (child(p, "layers") or [])[1:]], node=p, angle=float(at[3]) if len(at) > 3 else 0.0, part=k,
                    bga=value(p, "property") == "pad_prop_bga" or (balls and str(p[2]) == "smd" and bool(_BALL.match(str(p[1]))) and abs(w - h) < 1e-6),
                    margin=own if m is None else m)
                pad.hole = self._drill(pad)
                self.pads.append(pad)
        names = {str(n[1]): str(n[2]) for n in children(root, "net") if len(n) > 2}
        for v in children(root, "via"):
            at, drill, net = child(v, "at"), float(value(v, "drill")), child(v, "net")
            label = "" if not net else str(net[1]) if isinstance(net[1], QStr) else names.get(str(net[1]), "")
            self.vias.append(Hole(str(_uuid(v)), f"via on {label}" if label else "via", Point(float(at[1]), float(at[2])), drill, drill, "via"))

    @staticmethod
    def _drill(p: PadShape) -> Hole | None:
        d = child(p.node, "drill")
        nums = [float(v) for v in (d[1:] if d else []) if not isinstance(v, list) and v != "oval"]
        if p.kind not in ("thru_hole", "np_thru_hole"):
            return None
        if not nums or min(nums) <= 0:  # KiCad allows it and drills nothing
            return None
        w, h = nums[0], nums[1] if len(nums) > 1 else nums[0]
        half = (w - h) / 2 if w > h else 0.0, (h - w) / 2 if h > w else 0.0
        ex, ey = _rot(*half, p.angle)  # the file holds the pad's angle on the board, not in the footprint
        x, y = p.at
        line = LineString([(x - ex, y - ey), (x + ex, y + ey)]) if w != h else Point(x, y)
        return Hole(p.uuid, p.name, line, min(w, h), max(w, h), "plated" if p.kind == "thru_hole" else "npth", (p.part, p.number))

    @property
    def finish(self) -> str:
        """The finish in the board's stackup, or "" when it does not say."""
        s = child(child(self.root, "setup") or [], "stackup")
        return str(value(s, "copper_finish", "") or "").strip() if s else ""


def _item(uuid: str, text: str, at) -> dict:
    return {"uuid": uuid, "description": text, "pos": {"x": round(at[0], 4), "y": round(at[1], 4)}}


def _mm(v: float) -> str:
    return f"{v:.3f}".rstrip("0").rstrip(".") + " mm"


# ---- the checks: each yields (limit id, items, measured, what was found, what is asked) ---------------
# "asked" is empty where the limit's own value says it all


def pad_sizes(c: Copper, value_of: dict[str, float]):
    smd, bga, gold = value_of["smd_pad"], value_of["bga_pad"], value_of["bga_pad_finish"]
    finish = c.finish.lower()
    for p in c.pads:
        if p.kind != "smd" or not p.sides:  # copper under the mask, such as a net tie, is not a pad to solder
            continue
        w, h = sorted(p.size)
        if p.shape == "custom":
            w, h = _sides(p.poly)
        if w >= max(smd, bga, gold) - TOL:
            continue
        if not p.bga:
            # one pad drawn as several pieces counts as a whole
            more = [q.poly for q in c.pads if q.part == p.part and q is not p and q.number == p.number and set(q.sides) & set(p.sides) and q.poly.intersects(p.poly)]
            if more:
                w, h = _sides(unary_union([p.poly, *more]))
        size = f"{_mm(w)} x {_mm(h)}"
        if p.bga:
            if w < bga - TOL:
                yield "bga_pad", [_item(p.uuid, p.name, p.at)], w, f"{p.name}: the BGA pad is {_mm(w)} across", ""
            elif w < gold - TOL and finish not in GOLD:
                known = finish in OTHER_FINISH
                yield ("bga_pad_finish" if known else "bga_pad_finish_unknown"), [_item(p.uuid, p.name, p.at)], w, f"{p.name}: the BGA pad is {_mm(w)} across", (
                    f"{_mm(gold)} unless the finish is ENIG, and this board's stackup says {c.finish}" if known
                    else f"under {_mm(gold)} it needs the ENIG finish, and the board file does not say which finish it gets")
        elif h < smd - TOL:
            yield "smd_pad", [_item(p.uuid, p.name, p.at)], w, f"{p.name}: the SMD pad is {size}", f"{_mm(smd)} x {_mm(smd)}"
        elif w < smd - TOL:
            yield "smd_pad_narrow", [_item(p.uuid, p.name, p.at)], w, f"{p.name}: the SMD pad is {size}", (
                f"the published smallest pad is {_mm(smd)} x {_mm(smd)}, and the page does not say whether a longer pad may be narrower")


def _sides(poly) -> tuple[float, float]:
    pts = list(poly.minimum_rotated_rectangle.exterior.coords)
    a, b = sorted((Point(pts[0]).distance(Point(pts[1])), Point(pts[1]).distance(Point(pts[2]))))
    return a, b


def slot_lengths(c: Copper, value_of: dict[str, float]):
    times = value_of["plated_slot_length"]
    for p in c.pads:
        s = p.hole
        if s and s.kind == "plated" and s.slot and s.length < times * s.width - TOL:
            yield "plated_slot_length", [_item(p.uuid, p.name, p.at)], s.length / s.width, (
                f"{p.name}: the plated slot is {_mm(s.length)} long and {_mm(s.width)} wide"), (
                f"a length of {_mm(times * s.width)} or more, {times:g} times its width")


def slot_spacing(c: Copper, value_of: dict[str, float]):
    """Every pair of holes with at least one slot in it. Two pad holes: the pad hole limit. The page gives none
    for a via beside a pad hole or for a non-plated slot, which is milled, not drilled: there only the smallest
    spacing it gives for any holes is held as a limit, and the pad hole limit is a note."""
    low, pad_limit, note = value_of["slot_to_hole"], value_of["slot_to_pad_hole"], value_of["slot_to_hole_unclear"]
    holes = [p.hole for p in c.pads if p.hole] + c.vias
    slots = [i for i, h in enumerate(holes) if h.slot]
    if not slots:
        return
    reach = max(low, pad_limit, note)
    tree, widest = STRtree([h.line for h in holes]), max(h.width for h in holes) / 2
    done = set()
    for i in slots:
        a = holes[i]
        for j in tree.query(a.line, predicate="dwithin", distance=reach + a.width / 2 + widest):
            j = int(j)
            b = holes[j]
            if i == j or (min(i, j), max(i, j)) in done:
                continue
            done.add((min(i, j), max(i, j)))
            gap = a.line.distance(b.line) - (a.width + b.width) / 2
            pads = b.kind != "via" and not any(h.slot and h.kind == "npth" for h in (a, b))
            same = gap <= 0 and a.pad == b.pad  # one opening drawn as several holes of one pad: no wall between them to be thin
            which = "slot_to_hole_unclear" if same else "slot_to_pad_hole" if pads and gap < pad_limit - TOL else "slot_to_hole" if gap < low - TOL else "slot_to_hole_unclear"
            if gap >= (pad_limit if pads else note) - TOL:
                continue
            p, q = nearest_points(a.line, b.line)
            what = "the slot" if a.kind == "plated" else "the non-plated slot"
            other = "" if b.kind == "via" else "the slot of " if b.slot else "the hole of "
            state = f"are {_mm(gap)} apart" if gap > 0 else "overlap"
            yield which, [_item(a.uuid, a.name, (p.x, p.y)), _item(b.uuid, b.name, (q.x, q.y))], max(gap, 0.0), f"{what} of {a.name} and {other}{b.name} {state}", (
                "the page does not say whether one pad may have overlapping holes" if same
                else "" if which != "slot_to_hole_unclear" else f"two pad holes need {_mm(note)}, and the page gives nothing for a via or a non-plated slot beside another hole")


def npth_rings(c: Copper, value_of: dict[str, float]):
    want = value_of["npth_ring"]
    for p in c.pads:
        if not p.hole or p.hole.kind != "npth" or not any(x.endswith(".Cu") for x in p.layers):
            continue
        h = p.hole
        if child(p.node, "padstack") is not None:
            raise ValueError(f"{p.name} has its own shape on each layer")
        if p.shape in ("circle", "oval") and child(child(p.node, "drill"), "offset") is None:
            # same axes: exact, and a pad no bigger than its hole leaves no copper, as is normal
            w, ht = p.size if p.shape == "oval" else (p.size[0], p.size[0])
            dw, dh = _axes(p)
            if w <= dw + TOL and ht <= dh + TOL:
                continue
        cut = h.line.buffer(h.width / 2, quad_segs=32)
        if cut.buffer(0.002).covers(p.poly):
            continue
        if p.shape == "circle" and not h.slot and p.poly.centroid.distance(h.line) < 1e-6:
            ring = (p.size[0] - h.width) / 2
        elif not p.poly.covers(h.line):
            ring = 0.0
        else:
            ring = p.poly.exterior.distance(h.line) - h.width / 2
        ring = max(ring, 0.0)
        if ring < want - max(TOL, 0.005 * max(p.size) if p.shape in ("oval", "custom") else 0):
            yield "npth_ring", [_item(p.uuid, p.name, p.at)], ring, f"{p.name}: the copper ring around the non-plated hole is {_mm(ring)}", ""


def _axes(p: PadShape) -> tuple[float, float]:
    d = child(p.node, "drill")
    nums = [float(v) for v in d[1:] if not isinstance(v, list) and v != "oval"]
    return nums[0], nums[1] if len(nums) > 1 else nums[0]


# title when it cannot run, the limits it needs, the check
def via_kind(v: list) -> str:
    """"" for a through via, "blind" or "buried", or "?" where the marking and the layers do not say which."""
    mark = next((str(x) for x in v[1:] if str(x) in ("blind", "buried", "micro")), "")
    if not mark:
        return ""
    outer = {"F.Cu", "B.Cu"} & {str(x) for x in (child(v, "layers") or [])[1:]}
    return "?" if len(outer) == 2 else "blind" if outer else "?" if mark == "micro" else "buried"


def hdi_holes(c: Copper, value_of: dict[str, float]):
    """Hole sizes of blind and buried vias, the only thing published about them."""
    by_id = {str(_uuid(v)): v for v in children(c.root, "via")}
    for h in c.vias:
        kind = via_kind(by_id[h.uuid])
        if kind not in ("blind", "buried"):
            continue
        lo, hi = value_of[f"{kind}_hole_min"], value_of[f"{kind}_hole_max"]
        out = f"{kind}_hole_min" if h.width < lo - TOL else f"{kind}_hole_max" if hi and h.width > hi + TOL else None
        if out:
            made = "laser-drilled blind" if kind == "blind" else "buried"
            at = h.line.centroid
            yield out, [_item(h.uuid, h.name, (at.x, at.y))], h.width, f"This {kind} via has a {_mm(h.width)} hole", f"{_mm(lo)} to {_mm(hi)} for {made} vias"


CHECKS = [
    ("Holes of blind and buried vias", ("blind_hole_min", "blind_hole_max", "buried_hole_min", "buried_hole_max"), hdi_holes),
    ("Smallest SMD pad and BGA pad", ("smd_pad", "smd_pad_narrow", "bga_pad", "bga_pad_finish", "bga_pad_finish_unknown"), pad_sizes),
    ("Plated slot length", ("plated_slot_length",), slot_lengths),
    ("Spacing between slots and other holes", ("slot_to_hole", "slot_to_pad_hole", "slot_to_hole_unclear"), slot_spacing),
    ("Copper ring of non-plated holes", ("npth_ring",), npth_rings),
]


# ---- limits nobody checks: which could matter here -----------------------------------------------


def could_matter(c: Copper, edges: list, fills: dict[str, list], need: dict[str, float]) -> dict[str, str]:
    """key -> why that unchecked limit could matter for this board, most telling first. ``need``: key -> mm.
    ``edges`` and ``fills`` as ``fab_rules`` reads them."""
    out: dict[str, str] = {}
    lines = [g for _, g in edges]
    tree = STRtree(lines)
    if lines and "v_cut" in need:
        near = min((d for d in _to_edge(c, fills, lines, need["v_cut"])), default=None)
        if near is not None:
            out["v_cut"] = f"V-cut edges, which need {_mm(need['v_cut'])} to copper: yours comes within {_mm(near)}"
    if "mask_dark" in need and (color := _mask_color(c.root)) in ("", "black", "white"):
        gap = _mask_gap(c, need["mask_dark"])
        if gap is not None:
            out["mask_dark"] = (f"the mask bridge on {'a ' + color if color else 'a black or white'} board, which needs {_mm(need['mask_dark'])}: "
                                f"your narrowest is {_mm(gap)}")
    if lines and "half_holes" in need:
        n = sum(1 for p in c.pads if p.hole and p.hole.kind == "plated" and _edge_crossed(tree, p.hole))
        if n:
            out["half_holes"] = f"castellated holes: {n} plated hole{'s cross' if n != 1 else ' crosses'} the board edge"
    if "via_in_pad" in need:
        smd = [p for p in c.pads if p.kind == "smd" and p.sides]
        t = STRtree([p.poly for p in smd])
        n = len({int(i) for i in t.query([v.line for v in c.vias], predicate="within")[0]}) if smd and c.vias else 0
        if n:
            out["via_in_pad"] = f"filled or plugged vias: {n} via{'s sit in SMD pads' if n != 1 else ' sits in an SMD pad'}"
    if "drawn_slot" in need and len(lines) > 1:
        rings = sorted(polygonize(unary_union(lines)), key=lambda g: -g.envelope.area)
        inner = [g.exterior for g in rings[1:]]
        holes = [p.hole for p in c.pads if p.hole] + c.vias
        if inner and holes:
            t, widest = STRtree([h.line for h in holes]), max(h.width for h in holes) / 2
            gaps = [r.distance(holes[int(j)].line) - holes[int(j)].width / 2 for r in inner for j in t.query(r, predicate="dwithin", distance=need["drawn_slot"] + widest)]
            if gaps and min(gaps) < need["drawn_slot"]:
                out["drawn_slot"] = f"holes beside a cut-out drawn on the outline: the nearest is {_mm(max(min(gaps), 0.0))} away"
    if "big_hole" in need:
        big = max((p.hole.width for p in c.pads if p.hole and not p.hole.slot), default=0.0)
        if big > need["big_hole"]:
            out["big_hole"] = f"holes over {_mm(need['big_hole'])}, which are milled: your largest is {_mm(big)}"
    return out


def _edge_crossed(tree: STRtree, h: Hole) -> bool:
    return len(tree.query(h.line, predicate="dwithin", distance=h.width / 2 - 0.01)) > 0


def _to_edge(c: Copper, fills, lines, reach: float):
    """Distances to the outline of all copper closer to it than ``reach``."""
    # the outer ring of a pour is what faces the outline, or one of its holes around a cut-out
    shapes = [(ring, 0.0) for polys in fills.values() for _, _, p in polys for ring in (p.exterior, *p.interiors)]
    pads = [p for p in c.pads if any(x.endswith(".Cu") for x in p.layers) and p.kind != "np_thru_hole"]
    # building a pad's shape is slow: only those whose surroundings meet the box of an edge line
    around = [box(x - m, y - m, x + m, y + m) for p in pads for x, y, m in [(*p.at, reach + 1.5 * sum(p.size))]]
    near = {int(i) for i in STRtree(lines).query(around)[0]} if pads else set()
    shapes += [(p.poly, 0.0) for i, p in enumerate(pads) if i in near or p.shape == "custom"]
    for kind in ("segment", "arc"):
        for t in children(c.root, kind):
            pts = [child(t, k) for k in ("start", "mid", "end")]
            shapes.append((LineString([(float(q[1]), float(q[2])) for q in pts if q]), float(value(t, "width")) / 2))
    shapes += [(Point(float(a[1]), float(a[2])), float(value(v, "size")) / 2) for v in children(c.root, "via") if (a := child(v, "at"))]
    for r in {r for _, r in shapes}:
        some = [g for g, q in shapes if q == r]
        for i, j in zip(*STRtree(some).query(lines, predicate="dwithin", distance=reach + r)):
            d = lines[int(i)].distance(some[int(j)]) - r
            if d < reach - 0.005:
                yield max(d, 0.0)


def _mask_color(root: list) -> str:
    for x in children(child(child(root, "setup") or [], "stackup") or [], "layer"):
        if str(x[1]).endswith(".Mask") and (v := str(value(x, "color", "") or "")):
            return "" if v.lower() in ("none", "not specified", "user defined") else v.lower()
    return ""


def _mask_gap(c: Copper, reach: float) -> float | None:
    """The narrowest strip of mask between two pad openings, if narrower than ``reach``. Openings that touch leave none."""
    every = _num(child(c.root, "setup") or [], "pad_to_mask_clearance") or 0.0
    best = None
    for side in "FB":
        ps = [p for p in c.pads if side in p.sides]
        if len(ps) < 2:
            continue
        ms = [every if p.margin is None else p.margin for p in ps]
        polys = [p.poly for p in ps]
        most = max(ms)
        t = STRtree(polys)
        for i, j in zip(*t.query(polys, predicate="dwithin", distance=reach + 2 * max(most, 0.0))):
            if i < j:
                gap = polys[i].distance(polys[j]) - ms[i] - ms[j]
                if TOL < gap < reach - TOL and (best is None or gap < best):
                    best = gap
    return best
