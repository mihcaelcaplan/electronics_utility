"""What the reviewer draws on the board for one finding: the problem as it is, and the board as it should be.

A mark is one line. It names parts, pins and nets; the geometry is worked out here, so a drawing cannot show copper that is not there, and what
is to be added is held against what is. A mark that cannot stand is not drawn, and the reviewer is told why.

    the problem                                      the change
    bad: C7          a part, or a pin: U2.5       move: C7 42.5,31.0 90      a part to a place (its origin), turned to an angle
    way: C7.1 U2.5      the copper between them   part: 1uF 0402 42.5,31.0 90 F.Cu | VCC | GND    a new two-pad part, pin 1 left at angle 0
    loop: C3.1 Q1.5 Q1.3 C3.2     pad by pad         via: 42.5,29.6 GND
    apart: C7.1 U2.5    how far, as a line        pour: In2.Cu,20,15,34,26 | GND    new copper where there is room for it
    bare: /CLK        where it lacks return copper   widen: C7.1 U2.5 0.4             the copper between them, that wide
    zone: In2.Cu,20,15,34,26 | no copper here      remove: R4
                          trace: F.Cu 0.3 U4.3 55.0,40.0 55.0,37.5       a new trace, from a pad or a point over points
                          cut: 53.2,44.1 F.Cu                           the trace or via that is there goes
                          clear: F.Cu,10,50,45,80 | GND               the copper of a net goes from a rectangle
    gap: VBUS | GND | 30,65   the closest copper there      keep: F.Cu,10,50,45,80 | no GND      a rectangle that has to stay free
    also: U7 (or X,Y)          another place with the same fault: only on the small map in the corner
                          note: 42.5,28 | a few words   in either"""

from __future__ import annotations

import math

import shapely
from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import nearest_points

from .board import via_layers
from .explore import Explorer, line
from .facts import sorted_box
from .quoting import prose, q, ref

PROBLEM, CHANGE = ("bad", "way", "loop", "apart", "gap", "bare", "zone", "also", "note"), ("move", "part", "via", "pour", "widen", "remove", "trace", "cut", "clear", "keep", "also", "note")
MOST = 10  # marks of one side
ROOM = 0.13  # mm between new copper and that of another net: less is said to be in the way. The fab's rule is checked elsewhere
POUR_GAP = 0.2  # mm that a new pour keeps
VIA = 0.6
# usual lands, mm: (middle of a pad from the middle of the part, along, across)
LANDS = {"0201": (0.29, 0.3, 0.3), "0402": (0.48, 0.56, 0.62), "0603": (0.78, 0.8, 0.95), "0805": (0.95, 1.0, 1.45), "1206": (1.48, 1.15, 1.8), "1210": (1.48, 1.15, 2.7), "1812": (2.15, 1.3, 3.4), "2512": (3.0, 1.3, 3.4)}


def _numbers(s: str, n: int) -> list[float]:
    got = [float(x) for x in s.split(",")]
    if len(got) != n or not all(map(math.isfinite, got)):
        raise ValueError(f"{n} numbers are needed, in mm")
    return got


def area_of(g, style: str, layer=None, text: str = "") -> list[dict]:
    """Shapes for the page, the text on the largest piece only."""
    out = [{"type": "polygon", "layer": layer, "coords": [[[round(x, 3), round(y, 3)] for x, y in r.coords] for r in (p.exterior, *p.interiors)], "style": style, "width": 0.1, "text": ""}
           for p in sorted(shapely.get_parts(g), key=lambda p: -p.area) if p.geom_type == "Polygon" and p.area > 1e-4]
    if text and out:
        out.append(label(max(shapely.get_parts(g), key=lambda p: p.area).representative_point().coords[0], text, style))
    return out


def label(at, text: str, style: str) -> dict:
    return {"type": "label", "layer": None, "coords": [round(at[0], 3), round(at[1], 3)], "style": style, "width": 0, "text": prose(text, limit=60)}


def arrow(a, b, style: str = "fix") -> list[dict]:
    d = math.dist(a, b)
    if d < 0.6:
        return []
    u, size = ((b[0] - a[0]) / d, (b[1] - a[1]) / d), min(1.2, d / 3)
    foot = (b[0] - u[0] * size, b[1] - u[1] * size)
    head = Polygon([b, (foot[0] - u[1] * size / 2.4, foot[1] + u[0] * size / 2.4), (foot[0] + u[1] * size / 2.4, foot[1] - u[0] * size / 2.4)])
    return [line([a, foot], "", style, None, 0.12), *area_of(head, style)]


class Desk:
    """Draws for one board. ``draw`` gives (shapes, what could not be drawn)."""

    def __init__(self, ex: Explorer) -> None:
        self.ex, self.board = ex, ex.board

    def draw(self, marks: list[str], side: str) -> tuple[list[dict], list[str]]:
        out, faults, may = [], [], PROBLEM if side == "problem" else CHANGE
        if len(marks) > MOST:
            faults.append(f"{len(marks)} marks: only the first {MOST} were drawn")
        self.gone = {m.partition(":")[2].split()[0] for m in marks if side == "fix" and m.partition(":")[0].strip() in ("move", "remove") and m.partition(":")[2].split()}
        self.style = "problem" if side == "problem" else "fix"
        self.cuts, self.lands = set(), []  # tracks and vias that go; (name, layers, land, net) of parts at their new places
        for kind, arg in (((k.strip().lower(), a.strip()) for k, _, a in (" ".join(m.split())[:200].partition(":") for m in marks[:MOST])) if side == "fix" else ()):
            try:  # whatever the order of the marks. What is wrong with one is said when it is drawn
                if kind == "cut":
                    self.cuts.add(id(self._there(arg)[0]))
                elif kind == "move":
                    fp, _, new = self._moved(arg)
                    self.lands += [(f"{ref(fp.ref)}.{ref(p.number) if p.number.isalnum() else q(p.number)} at its new place", p.layers, g, p.net) for p, g in new]
                elif kind == "part":
                    value, _, layer, nets, pads = self._parted(arg)
                    self.lands += [(f"pin {i} of the new {prose(value, limit=12)}", [layer], g, n) for i, (g, n) in enumerate(zip(pads, nets), 1)]
            except Exception:
                pass
        loose: list = []  # (mark, pin, its land, net, layer): new lands on no copper of their net
        new: list = []  # (layer, or None for all, copper that a mark adds)
        self.loose = loose
        for m in marks[:MOST]:
            kind, _, arg = " ".join(m.split())[:200].partition(":")
            kind = kind.strip().lower()
            try:
                if kind not in may or not arg.strip():
                    raise ValueError(f"for the {'problem' if side == 'problem' else 'change'} start with one of {', '.join(k + ':' for k in may)}")
                had = len(loose)
                shapes, said = getattr(self, f"_{kind}")(arg.strip())
                loose[had:] = [(m, *x) for x in loose[had:]]
                if kind in ("trace", "via", "pour", "widen"):
                    new += [(s["layer"], Polygon(s["coords"][0], s["coords"][1:])) for s in shapes if s["type"] == "polygon"]
                out += shapes
                faults += [f"{m}: {said}"] if said else []
            except ValueError as e:
                faults.append(f"{m}: not drawn: {e}")
            except Exception as e:
                faults.append(f"{m}: not drawn: the geometry could not be worked out ({type(e).__name__})")
        # a new trace, via or pour of the same drawing may be what joins it
        faults += [f"{m}: pin {i} does not touch copper of {q(n)}: a trace or via is needed" for m, i, g, n, l in loose if not any(on in (None, l) and c.distance(g) < 0.02 for on, c in new)]
        # one name for one thing: "U9.5" goes where "U9.5 RTN" stands, and nothing is named twice at one place
        named = [s for s in out if s["type"] == "label"]
        double = {i for i, s in enumerate(named) for k, o in enumerate(named) if i != k and math.dist(s["coords"], o["coords"]) < 1.5 and (o["text"].startswith(s["text"] + " ") or o["text"] == s["text"] and k < i)}
        drop = {id(named[i]) for i in double}
        return [s for s in out if id(s) not in drop], faults

    # ---- what is in the way of new copper --------------------------------------------------------

    def blocked(self, g, layers, net: str) -> str:
        """The first things of other nets that new copper would touch. Pours do not count: they are filled again around it."""
        hit = []
        for fp in self.board.footprints:
            if fp.ref not in self.gone:
                hit += [f"{ref(fp.ref)}.{ref(p.number) if p.number.isalnum() else q(p.number)}" for p in fp.pads if (not p.net or p.net != net) and set(p.layers) & set(layers) and p.poly.distance(g) < ROOM]
        hit += [f"a trace of {q(t.net)} on {ref(t.layer)}" for t in self.board.tracks if t.net != net and t.layer in layers and id(t) not in self.cuts and t.line.distance(g) < t.width / 2 + ROOM]
        hit += [f"a via of {q(v.net)} at {v.at[0]:.1f},{v.at[1]:.1f}" for v in self.board.vias if v.net != net and id(v) not in self.cuts and set(via_layers(self.board, v)) & set(layers) and Point(v.at).distance(g) < v.size / 2 + ROOM]
        hit += [name for name, on, land, n in self.lands if n != net and set(on) & set(layers) and land.distance(g) < ROOM]
        said = [f"in the way: {', '.join(list(dict.fromkeys(hit))[:4])}"] if hit else []
        if self.board.outline is not None and not self.board.outline.covers(g):
            said.append("it hangs over the edge of the board")
        return "; ".join(said)

    def _name(self, r: str):
        fp = self.ex.parts.get(r.strip().strip('"'))
        if fp is None:
            raise ValueError(f"{q(r)} is not a part of this board")
        return fp

    @staticmethod
    def _body(polys):
        return shapely.union_all(polys).minimum_rotated_rectangle.buffer(0.15, join_style="mitre")

    # ---- the problem ------------------------------------------------------------------------------

    def _bad(self, arg: str):
        if "." in arg and arg.split(".")[0] in self.ex.parts:
            p = self.ex.pad(arg)
            return area_of(p.poly.buffer(0.08), "problem", None, arg), ""
        fp = self._name(arg)
        if not fp.pads:
            raise ValueError("it has no pads")
        return area_of(self._body([p.poly for p in fp.pads]), "problem", None, fp.ref), ""

    def _between(self, names: list[str]):
        if len(names) != 2:
            raise ValueError("two pads are needed, as in C7.1 U2.5")
        a = self.ex.pad(names[0])
        b = self.ex.pad(names[1], a)
        return self.ex.pad(names[0], b), b

    def _runs(self, names: list[str]):
        a, b = self._between(names)
        if not a.net or a.net != b.net:
            raise ValueError("the two are not on one net")
        way = self.ex.ways.way(a, b)
        if not way.joined:
            raise ValueError("no copper joins them")
        return a, b, way, [(l, pts) for l, pts in way.runs if len(pts) > 1]

    def _way(self, arg: str):
        a, b, way, runs = self._runs(arg.split())
        out = [line(pts, "", "problem", l, 0.25) for l, pts in runs]
        if runs:
            pts = max(runs, key=lambda r: LineString(r[1]).length)[1]
            out.append(label(LineString(pts).interpolate(0.5, normalized=True).coords[0], f"{way.length:.1f} mm, {' and '.join(dict.fromkeys(l for l, _ in runs))}", "problem"))
        return out + self._ends([a, b]), ""

    def _loop(self, arg: str):
        shapes: list = []
        self.ex._loop(arg, shapes)
        return shapes + self._ends([self.ex.pad(x) for x in arg.replace("->", " ").replace(",", " ").split()]), ""

    def _apart(self, arg: str):
        a, b = self._between(arg.split())
        return [line([a.center, b.center], f"{math.dist(a.center, b.center):.1f} mm", "measure"), *self._ends([a, b])], ""

    def _ends(self, pads) -> list[dict]:
        """Which pins they are, as the board file names them."""
        return [label(p.center, f"{p.footprint}.{p.number} {(p.pinfunction if p.pinfunction and p.pinfunction != p.number else '') or p.net.rpartition('/')[2]}", "context") for p in pads]

    def _gap(self, arg: str):
        names = [x.strip() for x in arg.split("|")]
        if len(names) != 3:
            raise ValueError("write gap: NET | NET | X,Y")
        (a, b), here = (self.ex.net(n) for n in names[:2]), Point(_numbers(names[2], 2)).buffer(8)
        if a == b:
            raise ValueError("these are the same net")
        rows = []
        for l in self.board.copper_layers:
            if l in self.ex.copper(a) and l in self.ex.copper(b):
                g, h = (self.ex.copper(n)[l].intersection(here) for n in (a, b))
                if g.area > 0 and h.area > 0:
                    rows.append((g.distance(h), l, *nearest_points(g, h)))
        if not rows:
            raise ValueError("the two nets have no copper on one layer within 8 mm of there")
        d, l, p, r = min(rows, key=lambda x: x[0])
        away = max(1.0, d)
        u = ((r.x - p.x) / d, (r.y - p.y) / d) if d > 1e-6 else (1.0, 0.0)
        side = lambda at, s, n: label((at.x + s * u[0] * away, at.y + s * u[1] * away), n.rpartition("/")[2], "context")  # noqa: E731
        return [line([(p.x, p.y), (r.x, r.y)], f"{d:.2f} mm, {l}", "problem", None, 0.12), {"type": "circle", "layer": None, "coords": [(p.x + r.x) / 2, (p.y + r.y) / 2], "style": "problem", "width": max(0.6, d), "text": ""},
                side(p, -1, a), side(r, 1, b)], ""

    def _also(self, arg: str):
        at = _numbers(arg, 2) if "," in arg else self._body([p.poly for p in self._name(arg).pads]).centroid.coords[0]
        return [{"type": "circle", "layer": None, "coords": [round(at[0], 3), round(at[1], 3)], "style": "context", "width": 1.0, "text": "", "also": True}], ""

    def _keep(self, arg: str):
        layer, g, text = self._rect(arg)
        return [{**s, "hatch": True} if s["type"] == "polygon" else s for s in area_of(g, "fix", None, self._short(text) or f"keep free, {layer}")], ""

    @staticmethod
    def _short(text: str) -> str:
        if len(text.strip()) > 28:
            raise ValueError("at most 28 characters: draw it instead of writing it")
        return text.strip()

    def _bare(self, arg: str):
        shapes: list = []
        self.ex._under(arg, shapes)
        if not shapes:
            raise ValueError("it has return copper all along")
        return shapes, ""

    def _rect(self, arg: str):
        where, _, text = arg.partition("|")
        layer, _, rest = where.partition(",")
        layer = layer.strip()
        if layer not in self.board.copper_layers:
            raise ValueError(f"{q(layer)} is not a copper layer; there are {', '.join(map(ref, self.board.copper_layers))}")
        zone = box(*sorted_box(*_numbers(rest, 4)))
        return layer, zone if self.board.outline is None else zone.intersection(self.board.outline), text.strip()

    def _zone(self, arg: str):
        _, g, text = self._rect(arg)
        return area_of(g, "problem", None, self._short(text)), ""

    def _note(self, arg: str):
        at, _, text = arg.partition("|")
        if not text.strip():
            raise ValueError("write note: X,Y | a few words")
        return [label(_numbers(at, 2), self._short(text), self.style)], ""

    # ---- the change --------------------------------------------------------------------------------

    def _moved(self, arg: str):
        name, at, *turn = arg.split()
        fp, to = self._name(name), _numbers(at, 2)
        by = (float(turn[0]) if turn else fp.angle) - fp.angle
        new = [(p, affinity.translate(affinity.rotate(p.poly, -by, origin=fp.at), to[0] - fp.at[0], to[1] - fp.at[1])) for p in fp.pads]
        if not new:
            raise ValueError("it has no pads")
        return fp, to, new

    def _move(self, arg: str):
        fp, _, new = self._moved(arg)
        self.gone.add(fp.ref)
        said = "; ".join(dict.fromkeys(filter(None, (self.blocked(g, p.layers, p.net) for p, g in new))))
        out = [s for _, g in new for s in area_of(g, "fix")]
        body, was = self._body([g for _, g in new]), self._body([p.poly for p in fp.pads])
        out += [line(body.exterior.coords, "", "fix", None, 0.1), line(was.exterior.coords, "", "context", None, 0.1), *arrow(was.centroid.coords[0], body.centroid.coords[0]), label(body.representative_point().coords[0], fp.ref, "fix")]
        return out, said

    def _parted(self, arg: str):
        head, *nets = [x.strip() for x in arg.split("|")]
        words = head.split()
        if len(words) != 5 or len(nets) != 2 or words[1] not in LANDS:
            raise ValueError(f"write part: 1uF 0402 X,Y ANGLE LAYER | NET of pin 1 | NET of pin 2, with a size of {', '.join(LANDS)}")
        value, size, at, turn, layer = words
        if layer not in (self.board.copper_layers[0], self.board.copper_layers[-1]):
            raise ValueError("a part sits on an outer layer")
        (x, y), (off, along, across), nets = _numbers(at, 2), LANDS[size], [self.ex.net(n) for n in nets]
        pads = [affinity.rotate(box(x + s * off - along / 2, y - across / 2, x + s * off + along / 2, y + across / 2), -float(turn), origin=(x, y)) for s in (-1, 1)]
        return value, (x, y), layer, nets, pads

    def _part(self, arg: str):
        value, (x, y), layer, nets, pads = self._parted(arg)
        said = "; ".join(dict.fromkeys(filter(None, (self.blocked(g, [layer], n) for g, n in zip(pads, nets)))))
        self.loose += [(i, g, n, layer) for i, (g, n) in enumerate(zip(pads, nets), 1) if layer not in self.ex.copper(n) or self.ex.copper(n)[layer].distance(g) > 0.02]
        out = [s for g in pads for s in area_of(g, "fix")] + [line(self._body(pads).exterior.coords, "", "fix", None, 0.1), label((x, y), f"new {value}{' (bottom)' if layer != self.board.copper_layers[0] else ''}", "fix")]
        out += [label(g.centroid.coords[0], n.rpartition("/")[2], "context") for g, n in zip(pads, nets)]
        return out, said

    def _via(self, arg: str):
        at, _, net = arg.partition(" ")
        (x, y), n = _numbers(at, 2), self.ex.net(net)
        g = Point(x, y).buffer(VIA / 2)
        return [{"type": "circle", "layer": None, "coords": [x, y], "style": "fix", "width": VIA / 2, "text": ""}, *area_of(g, "fix"), label((x, y), f"via {n.rpartition('/')[2]}", "fix")], self.blocked(g, self.board.copper_layers, n)

    def _pour(self, arg: str):
        layer, zone, net = self._rect(arg)
        n = self.ex.net(net)
        others = [self.ex.copper(m)[layer] for m in self.board.nets if m and m != n and layer in self.ex.copper(m)]
        near = shapely.union_all([g.intersection(zone.buffer(1)) for g in others if g.intersects(zone.buffer(1))] or [Point()])
        new = zone.difference(near.buffer(POUR_GAP)).buffer(-0.1).buffer(0.1)  # nothing thinner than a fab makes
        if n and layer in self.ex.copper(n):
            new = new.difference(self.ex.copper(n)[layer])
        pieces = [p for p in shapely.get_parts(new) if p.area > 0.3]
        if not pieces:
            raise ValueError("there is no room for new copper: ask area: what is there")
        got = shapely.union_all(pieces)
        said = f"only {got.area / zone.area:.0%} of this rectangle is room for new copper, in {len(pieces)} pieces" if got.area < 0.5 * zone.area else ""
        return area_of(got, "fix", None, f"new {n.rpartition('/')[2]}, {layer}"), said

    def _widen(self, arg: str):
        *names, wide = arg.split()
        a, _, _, runs = self._runs(names)
        w = float(wide)
        if not 0.05 <= w <= 20:
            raise ValueError("the width is in mm")
        said, out = [], []
        for l, pts in runs:
            g = LineString(pts).buffer(w / 2, cap_style="flat")
            said.append(self.blocked(g, [l], a.net))
            out += area_of(g, "fix", l)
        if runs:
            out.append(label(LineString(max(runs, key=lambda r: LineString(r[1]).length)[1]).interpolate(0.5, normalized=True).coords[0], f"{w:g} mm wide", "fix"))
        return out, "; ".join(dict.fromkeys(filter(None, said)))

    def _trace(self, arg: str):
        layer, wide, *names = arg.split()
        if layer not in self.board.copper_layers:
            raise ValueError(f"write trace: LAYER WIDTH and then pads or points; the layers are {', '.join(map(ref, self.board.copper_layers))}")
        w, pads, pts = float(wide), [], []
        for x in names:
            if "," in x:
                pts.append(tuple(_numbers(x, 2)))
            else:
                pads.append(self.ex.pad(x))
                pts.append(pads[-1].center)
        if len(pts) < 2 or not 0.05 <= w <= 20:
            raise ValueError("a width in mm and at least two pads or points are needed")
        g = LineString(pts).buffer(w / 2)
        # the net it is to carry: that of what it ends on. The pads it starts from may be on the wrong one, which is why it is drawn
        # A part that moves counts at its new place. A trace that ends in the open carries the net it starts from
        at = lambda p: next((n for _, on, land, n in self.lands if layer in on and land.distance(p) < 0.05), "") or next((n for n in self.board.nets if n and layer in self.ex.copper(n) and self.ex.copper(n)[layer].distance(p) < 0.05), "")  # noqa: E731
        net = at(Point(pts[-1])) or (pads[-1].net if pads else at(Point(pts[0])))
        hit = self.blocked(g.difference(shapely.union_all([p.poly.buffer(ROOM + 0.02) for p in pads] or [Point()])), [layer], net)
        return [*area_of(g, "fix", layer), label(LineString(pts).interpolate(0.5, normalized=True).coords[0], f"new trace, {layer}", "fix")], hit

    def _there(self, arg: str):
        """The via or the piece of trace at a place, and where on it that is."""
        at, layer = arg.split()
        here = Point(_numbers(at, 2))
        if layer not in self.board.copper_layers:
            raise ValueError(f"{q(layer)} is not a copper layer")
        v = min((v for v in self.board.vias if layer in via_layers(self.board, v)), key=lambda v: here.distance(Point(v.at)), default=None)
        t = min((t for t in self.board.tracks if t.layer == layer), key=lambda t: here.distance(t.line), default=None)
        if v is not None and here.distance(Point(v.at)) <= v.size / 2 + 0.1:
            return v, v.at
        if t is not None and here.distance(t.line) <= t.width / 2 + 0.2:
            p = t.line.interpolate(t.line.project(here))
            return t, (p.x, p.y)
        raise ValueError(f"no trace or via of {ref(layer)} lies there")

    def _cut(self, arg: str):
        what, c = self._there(arg)
        r, what = (what.size * 0.8, "remove via") if hasattr(what, "size") else (max(what.width, 0.3), "cut")
        return [line([(c[0] - r, c[1] - r), (c[0] + r, c[1] + r)], "", "fix", None, 0.12), line([(c[0] - r, c[1] + r), (c[0] + r, c[1] - r)], "", "fix", None, 0.12), label(c, what, "fix")], ""

    def _clear(self, arg: str):
        layer, zone, net = self._rect(arg)
        n = self.ex.net(net)
        gone = self.ex.copper(n)[layer].intersection(zone) if n and layer in self.ex.copper(n) else Point()
        if gone.area < 0.05:
            raise ValueError(f"there is no copper of {q(n)} in this rectangle")
        return [{**s, "hatch": True} if s["type"] == "polygon" else s for s in area_of(gone, "fix", None, f"no {n.rpartition('/')[2]} here, {layer}")], ""

    def _remove(self, arg: str):
        fp = self._name(arg)
        x0, y0, x1, y1 = self._body([p.poly for p in fp.pads]).bounds
        return [line([(x0, y0), (x1, y1)], "", "fix", None, 0.15), line([(x0, y1), (x1, y0)], "", "fix", None, 0.15), label(((x0 + x1) / 2, y0), f"remove {fp.ref}", "fix")], ""


def extent(shapes: list[dict]) -> tuple[float, float, float, float] | None:
    pts = []
    for s in shapes:
        if s.get("also"):
            continue
        if s["type"] == "polygon":
            pts += [p for r in s["coords"] for p in r]
        elif s["type"] in ("circle", "label"):
            (x, y), r = s["coords"], s["width"] if s["type"] == "circle" else 0
            pts += [(x - r, y - r), (x + r, y + r)]
        else:
            pts += s["coords"]
    return (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)) if pts else None


# ---- the picture -----------------------------------------------------------------------------------

STYLE = {"problem": "#ff4d4d", "context": "#ffcf5a", "fix": "#46e08a", "measure": "#e8eaed"}
LAYER = ["#c8605a", "#b89a4a", "#4f9e78", "#5b7fc4"]
SIDE = 1000


def paint(board, shapes: list[dict], nets: list[str], wide: int = SIDE) -> bytes:
    """Much as the page shows it: the board dimmed, the nets of the finding in the colours of their layers, the marks on top."""
    import io

    from PIL import Image, ImageDraw, ImageFont

    b = extent(shapes)
    if b is None:
        raise ValueError("nothing is drawn")
    side = max(b[2] - b[0], b[3] - b[1], 5.0)
    mx, my, half = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2, side / 2 * 1.3 + 1
    x0, y0, k = mx - half, my - half, wide / (2 * half)
    window = box(x0, y0, x0 + 2 * half, y0 + 2 * half)
    at = lambda c: [((p[0] - x0) * k, (p[1] - y0) * k) for p in c]  # noqa: E731
    img = Image.new("RGB", (wide, wide), "#0b0e12")
    colours = {l: LAYER[0] if i == 0 else LAYER[3] if i == len(board.copper_layers) - 1 else LAYER[1 + (i - 1) % 2] for i, l in enumerate(board.copper_layers)}

    def fill(g, colour: str, strength: float) -> None:
        nonlocal img
        mask = Image.new("L", img.size)
        pen = ImageDraw.Draw(mask)
        for p in shapely.get_parts(g):
            if p.geom_type == "Polygon" and not p.is_empty:
                pen.polygon(at(p.exterior.coords), fill=round(255 * strength))
                for r in p.interiors:
                    pen.polygon(at(r.coords), fill=0)
        img.paste(Image.new("RGB", img.size, colour), (0, 0), mask)

    if board.outline is not None:
        fill(board.outline.intersection(window), "#1b222b", 1)
    for l in reversed(board.copper_layers):
        outer = l in (board.copper_layers[0], board.copper_layers[-1])
        for on in (False, True):
            polys = [f for z in board.zones if not z.keepout and (z.net in nets) == on for f in z.fills.get(l, ()) if f.intersects(window)]
            if polys:
                fill(shapely.union_all(polys).intersection(window), colours[l], 0.22 if on else 0.08)
            polys = [t.line.buffer(t.width / 2) for t in board.tracks if t.layer == l and (t.net in nets) == on and t.line.distance(window) < 3]
            polys += [p.poly for fp in board.footprints for p in fp.pads if p.layers and p.layers[0] == l and (p.net in nets) == on and p.poly.intersects(window)]
            if polys:
                fill(shapely.union_all(polys), colours[l], 0.95 if on else 0.42 if outer else 0.25)
    pen = ImageDraw.Draw(img)
    for v in board.vias:
        if Point(v.at).within(window):
            (x, y), r = at([v.at])[0], v.size / 2 * k
            pen.ellipse((x - r, y - r, x + r, y + r), outline="#8b949e", width=max(1, round(r / 3)))
    font, labels = ImageFont.load_default(17), []
    for style in ("context", "problem", "fix", "measure"):
        for s in shapes:
            if s["style"] != style or s.get("also"):
                continue
            c, w = STYLE[style], max(round(s["width"] * k), 2 if style in ("measure", "context") else 4)
            if s["type"] == "polygon":
                g = Polygon(s["coords"][0], s["coords"][1:])
                if s.get("hatch"):
                    gx0, gy0, gx1, gy1 = g.bounds
                    step = 16 / k
                    rows = [LineString([(gx0 + i * step, gy0), (gx0 + i * step - (gy1 - gy0), gy1)]) for i in range(int((gx1 - gx0 + gy1 - gy0) / step) + 1)]
                    fill(shapely.union_all(rows).intersection(g).buffer(1.2 / k), c, 0.8)
                else:
                    fill(g, c, 0.45)
                pen = ImageDraw.Draw(img)
                for r in s["coords"]:
                    pen.line(at(r), fill=c, width=2)
            elif s["type"] == "circle":
                (x, y), r = at([s["coords"]])[0], max(s["width"] * k, 5)
                pen.ellipse((x - r, y - r, x + r, y + r), outline=c, width=3)
            elif s["type"] == "line":
                pts = at(s["coords"])
                if style in ("problem", "fix"):
                    pen.line(pts, fill="#0b0e12", width=w + 4, joint="curve")
                pen.line(pts, fill=c, width=w, joint="curve")
                if s["text"]:
                    m = LineString(s["coords"]).interpolate(0.5, normalized=True).coords[0]
                    labels.append((at([m])[0], s["text"], c))
            if s["type"] in ("label", "circle") and s["text"]:
                labels.append((at([s["coords"]])[0], s["text"], c))
    named = [f for f in board.footprints if f.pads and Point(f.pads[0].center).within(window)]
    placed: list = [_map(img, board, window, [s for s in shapes if s.get("also")])]
    pen = ImageDraw.Draw(img)
    for (x, y), text, c in dict.fromkeys(labels):
        tw = pen.textlength(text, font=font)
        spots = [(x + dx - (tw + 12) / 2, y + dy - 13) for r in (0, 34, 62, 92, 130) for dx, dy in ((0, -r), (0, r), (r + tw / 2, 0), (-r - tw / 2, 0), (r + tw / 2, -r), (-r - tw / 2, r))]
        spots = [(min(max(a, 2), wide - tw - 14), min(max(b_, 2), wide - 28)) for a, b_ in spots]
        free = next((s for s in spots if not any(s[0] < p[2] and s[0] + tw + 12 > p[0] and s[1] < p[3] and s[1] + 26 > p[1] for p in placed)), spots[0])
        bx = (free[0], free[1], free[0] + tw + 12, free[1] + 26)
        placed.append(bx)
        pen.line([(x, y), ((bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2)], fill=c, width=1)
        pen.rounded_rectangle(bx, 5, fill="#0e1116", outline=c)
        pen.text((bx[0] + 6, bx[1] + 13), text, fill=c, anchor="lm", font=font)
    # parts: all of them if there is room, else those that a mark touches; never over a label or another name
    marks = shapely.union_all([Point(s["coords"]).buffer(0.3) if s["type"] in ("label", "circle") else Polygon(s["coords"][0]) if s["type"] == "polygon" else LineString(s["coords"]) for s in shapes if not s.get("also")])
    lit, small = {f.ref for f in named if any(p.poly.distance(marks) < 0.2 for p in f.pads)}, ImageFont.load_default(13)
    for f in sorted(named, key=lambda f: f.ref not in lit):
        if len(named) > 60 and f.ref not in lit:
            break
        (x, y), tw = at([shapely.union_all([p.poly for p in f.pads]).centroid.coords[0]])[0], pen.textlength(f.ref[:8], font=small)
        for dx, dy in ((0, 0), (0, -20), (0, 20), (tw / 2 + 14, 0), (-tw / 2 - 14, 0)):
            bx = (x + dx - tw / 2 - 2, y + dy - 8, x + dx + tw / 2 + 2, y + dy + 8)
            if not any(bx[0] < p[2] and bx[2] > p[0] and bx[1] < p[3] and bx[3] > p[1] for p in placed):
                placed.append(bx)
                pen.text((x + dx, y + dy), f.ref[:8], fill="#ffffff" if f.ref in lit else "#aeb6c0", anchor="mm", stroke_width=2, stroke_fill="#0b0e12", font=small)
                break
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def _map(img, board, window, also: list[dict]) -> tuple:
    """A small map of the whole board in the lower left corner: where the picture is, and other places with the same fault. Gives the room it takes."""
    from PIL import ImageDraw

    b = board.outline.bounds if board.outline is not None else extent([{"type": "label", "coords": p.center, "width": 0} for f in board.footprints for p in f.pads])
    if b is None or window.area > 0.4 * (b[2] - b[0]) * (b[3] - b[1]) and not also:
        return (0, 0, 0, 0)  # the picture shows most of the board already
    size = img.size[0] * 0.2
    k = (size - 12) / max(b[2] - b[0], b[3] - b[1])
    w, h = (b[2] - b[0]) * k + 12, (b[3] - b[1]) * k + 12
    x0, y0, pen = 6, img.size[1] - h - 6, ImageDraw.Draw(img)
    at = lambda p: (x0 + 6 + (p[0] - b[0]) * k, y0 + 6 + (p[1] - b[1]) * k)  # noqa: E731
    pen.rectangle((x0, y0, x0 + w, y0 + h), fill="#0e1116", outline="#5b6572")
    for g in shapely.get_parts(board.outline) if board.outline is not None else []:
        pen.polygon([at(p) for p in g.exterior.coords], fill="#26303b")
        for r in g.interiors:
            pen.polygon([at(p) for p in r.coords], fill="#0e1116")
    (ax, ay), (bx, by) = at(window.bounds[:2]), at(window.bounds[2:])
    pen.rectangle((max(ax, x0), max(ay, y0), min(bx, x0 + w), min(by, y0 + h)), outline="#ffffff", width=2)
    for s in also:
        x, y = at(s["coords"])
        pen.ellipse((x - 5, y - 5, x + 5, y + 5), fill=STYLE["problem"], outline="#ffffff")
    return (x0, y0, x0 + w, y0 + h)
