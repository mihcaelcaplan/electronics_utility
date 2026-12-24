"""Tiny boards for the tests: described in absolute millimetres, written as KiCad 9 text.

Shares no code with the tool. ``Pcb`` keeps every item as plain numbers, so a test can work out what must be true from
the same description it wrote the file from. ``moved`` gives the same board turned, mirrored, shifted or renamed.
"""

from __future__ import annotations

import copy
import json
import math
import random
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

CLEARANCE = 0.2


@dataclass
class Pad:
    num: str
    at: tuple  # relative to the part, before it is turned
    size: tuple
    net: str = ""
    pin: str = ""  # the pin's name in the schematic
    kind: str = "passive"  # its electrical type there
    drill: float = 0.0
    clearance: float = 0.0  # set on this pad alone: what other nets' copper must keep from it


@dataclass
class Part:
    ref: str
    value: str
    lib: str
    at: tuple
    pads: list
    turn: float = 0.0
    side: str = "F.Cu"
    clearance: float = 0.0  # set on the part: for all its pads


@dataclass
class Pour:
    net: str
    layer: str
    outline: list
    holes: list = field(default_factory=list)  # polygons without copper, whatever is in them
    filled: bool = True
    spokes: bool = False  # pads of its net are joined by thermal spokes; the fill written here has none, let KiCad fill it


def _n(v: float) -> str:
    return f"{v:.6f}".rstrip("0").rstrip(".") if abs(v) > 5e-7 else "0"


class Pcb:
    def __init__(self, w: float = 40, h: float = 30, layers: int = 4, version: str = "20241229"):
        self.outline = [(0, 0), (w, 0), (w, h), (0, h)]
        self.layers = ["F.Cu", *(f"In{i}.Cu" for i in range(1, layers - 1)), "B.Cu"]
        self.version = version
        self.parts: list[Part] = []
        self.tracks: list[tuple] = []  # net, layer, a, b, width
        self.vias: list[tuple] = []  # net, at, size, drill
        self.pours: list[Pour] = []
        self.openings: list[tuple] = []  # mask layer, corners: a shape drawn there takes the solder mask away
        self.labels: list[tuple] = []  # mask layer, middle, text, letter height: so does a text

    # ---- describing ----------------------------------------------------------------------------------

    def part(self, ref, value, lib, at, pads, turn=0.0, side="F.Cu", clearance=0.0) -> "Pcb":
        self.parts.append(Part(ref, value, lib, at, [Pad(*p) for p in pads], turn, side, clearance))
        return self

    def cap(self, ref, at, a, b, value="100n", turn=0.0) -> "Pcb":
        """A 0603 capacitor: pad 1 on ``a`` 0.8 mm left of the middle, pad 2 on ``b`` 0.8 mm right."""
        return self.part(ref, value, "Capacitor_SMD:C_0603_1608Metric", at, [("1", (-0.8, 0), (0.8, 0.9), a), ("2", (0.8, 0), (0.8, 0.9), b)], turn)

    def track(self, net, layer, *pts, width=0.2) -> "Pcb":
        self.tracks += [(net, layer, a, b, width) for a, b in zip(pts, pts[1:])]
        return self

    def via(self, net, at, size=0.6, drill=0.3) -> "Pcb":
        self.vias.append((net, at, size, drill))
        return self

    def pour(self, net, layer, outline=None, holes=(), filled=True, spokes=False) -> "Pcb":
        x0, y0, x1, y1 = Polygon(self.outline).bounds
        self.pours.append(Pour(net, layer, list(outline or [(x0 + .5, y0 + .5), (x1 - .5, y0 + .5), (x1 - .5, y1 - .5), (x0 + .5, y1 - .5)]), list(holes), filled, spokes))
        return self

    def opening(self, layer, corners) -> "Pcb":
        self.openings.append((layer, list(corners)))
        return self

    def label(self, layer, at, text, height=1.0) -> "Pcb":
        self.labels.append((layer, at, text, height))
        return self

    def moved(self, turn: int = 0, mirror: bool = False, by=(0.0, 0.0), rename=None) -> "Pcb":
        """The same board: mirrored left to right, then turned by quarter turns, then shifted; nets and parts renamed."""
        rename = rename or (lambda s: s)
        c, s = [(1, 0), (0, 1), (-1, 0), (0, -1)][turn % 4]

        def at(p):
            x, y = (-p[0], p[1]) if mirror else p
            return (x * c + y * s + by[0], -x * s + y * c + by[1])  # as KiCad turns: y points down

        b = copy.deepcopy(self)
        b.outline = [at(p) for p in self.outline]
        for p in b.parts:
            p.at, p.turn, p.ref = at(p.at), (-p.turn if mirror else p.turn) + 90 * turn, rename(p.ref)
            for q in p.pads:
                q.net, q.at = rename(q.net), (-q.at[0], q.at[1]) if mirror else q.at
        b.tracks = [(rename(n), l, at(p), at(q), w) for n, l, p, q, w in self.tracks]
        b.vias = [(rename(n), at(p), *r) for n, p, *r in self.vias]
        b.openings = [(l, [at(p) for p in ps]) for l, ps in self.openings]
        assert not self.labels, "a text cannot be turned or mirrored here"
        for z in b.pours:
            z.net, z.outline, z.holes = rename(z.net), [at(p) for p in z.outline], [[at(p) for p in h] for h in z.holes]
        return b

    # ---- its copper ------------------------------------------------------------------------------------

    def pads(self):
        """(part, pad, centre, shape) of every pad."""
        for p in self.parts:
            for q in p.pads:
                at, g = _placed(p.at, p.turn, q.at, q.size, bool(q.drill))
                yield p, q, at, g

    def items(self, layer):
        """(net, shape) of all copper on a layer except pours."""
        out = [(n, LineString([a, b]).buffer(w / 2)) for n, l, a, b, w in self.tracks if l == layer]
        out += [(n, Point(at).buffer(size / 2)) for n, at, size, _ in self.vias]
        return out + [(q.net, g) for p, q, _, g in self.pads() if q.drill or p.side == layer]

    def fill(self, z: Pour):
        gap = CLEARANCE + 0.01
        g = Polygon(z.outline).intersection(Polygon(self.outline).buffer(-0.5, join_style=2))
        cut = [s.buffer(gap) for n, s in self.items(z.layer) if n != z.net] + [Polygon(h) for h in z.holes]
        cut += [Polygon(o.outline).buffer(gap, join_style=2) for o in self.pours if o.layer == z.layer and o.net != z.net and Polygon(o.outline).area < Polygon(z.outline).area]
        g = g.difference(unary_union(cut)) if cut else g
        return [p for p in getattr(g, "geoms", [g]) if p.area > 0.1]

    # ---- the file ------------------------------------------------------------------------------------

    def text(self) -> str:
        n = iter(range(10**6))
        uid = lambda: f'(uuid "{uuid.uuid5(uuid.NAMESPACE_OID, str(next(n)))}")'  # noqa: E731
        nets = sorted({x[0] for x in self.tracks} | {x[0] for x in self.vias} | {z.net for z in self.pours} | {q.net for p in self.parts for q in p.pads} | {""})
        num = {k: i for i, k in enumerate(nets)}
        xy = lambda p: f"{_n(p[0])} {_n(p[1])}"  # noqa: E731
        ids = {"F.Cu": 0, "B.Cu": 2, **{f"In{i}.Cu": 2 * i + 2 for i in range(1, 31)}}
        out = [f'(kicad_pcb\n\t(version {self.version})\n\t(generator "pcbnew")\n\t(generator_version "9.0")\n\t(general\n\t\t(thickness 1.6)\n\t\t(legacy_teardrops no)\n\t)\n\t(paper "A4")\n\t(layers\n']
        out += [f'\t\t({ids[l]} "{l}" signal)\n' for l in self.layers]
        out += ['\t\t(1 "F.Mask" user)\n\t\t(3 "B.Mask" user)\n\t\t(5 "F.SilkS" user "F.Silkscreen")\n\t\t(19 "Cmts.User" user "User.Comments")\n\t\t(25 "Edge.Cuts" user)\n\t\t(35 "F.Fab" user)\n\t)\n\t(setup\n\t\t(pad_to_mask_clearance 0)\n\t)\n']
        out += [f'\t(net {i} "{k}")\n' for k, i in num.items()]
        for p in self.parts:
            out.append(f'\t(footprint "{p.lib}"\n\t\t(layer "{p.side}")\n\t\t{uid()}\n\t\t(at {xy(p.at)} {_n(p.turn % 360)})\n')
            for key, val_ in (("Reference", p.ref), ("Value", p.value)):
                out.append(f'\t\t(property "{key}" "{val_}"\n\t\t\t(at 0 0 0)\n\t\t\t(layer "F.Fab")\n\t\t\t{uid()}\n\t\t\t(effects\n\t\t\t\t(font\n\t\t\t\t\t(size 1 1)\n\t\t\t\t)\n\t\t\t)\n\t\t)\n')
            if p.clearance:
                out.append(f"\t\t(clearance {_n(p.clearance)})\n")
            for q in p.pads:
                kind, layers, drill = ("thru_hole circle", '"*.Cu" "*.Mask"', f"\t\t\t(drill {_n(q.drill)})\n") if q.drill else ("smd rect", f'"{p.side}" "{p.side[0]}.Mask"', "")
                net = f'\t\t\t(net {num[q.net]} "{q.net}")\n' if q.net else ""
                pin = f'\t\t\t(pinfunction "{q.pin}")\n' if q.pin else ""
                out.append(f'\t\t(pad "{q.num}" {kind}\n\t\t\t(at {xy(q.at)} {_n(p.turn % 360)})\n\t\t\t(size {xy(q.size)})\n{drill}\t\t\t(layers {layers})\n{net}{pin}\t\t\t(pintype "{q.kind}")\n{f"{chr(9) * 3}(clearance {_n(q.clearance)}){chr(10)}" if q.clearance else ""}\t\t\t{uid()}\n\t\t)\n')
            out.append("\t)\n")
        for a, b in zip(self.outline, self.outline[1:] + self.outline[:1]):
            out.append(f'\t(gr_line\n\t\t(start {xy(a)})\n\t\t(end {xy(b)})\n\t\t(stroke\n\t\t\t(width 0.05)\n\t\t\t(type default)\n\t\t)\n\t\t(layer "Edge.Cuts")\n\t\t{uid()}\n\t)\n')
        for net, l, a, b, w in self.tracks:
            out.append(f'\t(segment\n\t\t(start {xy(a)})\n\t\t(end {xy(b)})\n\t\t(width {_n(w)})\n\t\t(layer "{l}")\n\t\t(net {num[net]})\n\t\t{uid()}\n\t)\n')
        for net, at, size, drill in self.vias:
            out.append(f'\t(via\n\t\t(at {xy(at)})\n\t\t(size {_n(size)})\n\t\t(drill {_n(drill)})\n\t\t(layers "F.Cu" "B.Cu")\n\t\t(net {num[net]})\n\t\t{uid()}\n\t)\n')
        ring = lambda pts, ind: f"{ind}(pts\n" + "".join(f"{ind}\t(xy {xy(p)})\n" for p in pts) + f"{ind})\n"  # noqa: E731
        for l, pts in self.openings:
            out.append(f'\t(gr_poly\n{ring(pts, chr(9) * 2)}\t\t(stroke\n\t\t\t(width 0)\n\t\t\t(type solid)\n\t\t)\n\t\t(fill yes)\n\t\t(layer "{l}")\n\t\t{uid()}\n\t)\n')
        for l, at, words, h in self.labels:
            mirror = "\n\t\t\t(justify mirror)" if l.startswith("B.") else ""
            out.append(f'\t(gr_text "{words}"\n\t\t(at {xy(at)} 0)\n\t\t(layer "{l}")\n\t\t{uid()}\n\t\t(effects\n\t\t\t(font\n\t\t\t\t(size {_n(h)} {_n(h)})\n\t\t\t\t(thickness {_n(h * 0.15)})\n\t\t\t){mirror}\n\t\t)\n\t)\n')
        for z in self.pours:
            out.append(f'\t(zone\n\t\t(net {num[z.net]})\n\t\t(net_name "{z.net}")\n\t\t(layer "{z.layer}")\n\t\t{uid()}\n\t\t(hatch edge 0.5)\n\t\t(connect_pads{'' if z.spokes else ' yes'}\n\t\t\t(clearance {_n(CLEARANCE)})\n\t\t)\n\t\t(min_thickness 0.2)\n'
                       f"\t\t(filled_areas_thickness no)\n\t\t(fill{' yes' if z.filled else ''}\n\t\t\t(thermal_gap 0.3)\n\t\t\t(thermal_bridge_width 0.3)\n\t\t)\n\t\t(polygon\n{ring(z.outline, chr(9) * 3)}\t\t)\n")
            for g in self.fill(z) if z.filled else []:
                out.append(f'\t\t(filled_polygon\n\t\t\t(layer "{z.layer}")\n{ring(_keyholed(g), chr(9) * 3)}\t\t)\n')
            out.append("\t)\n")
        return "".join(out) + "\t(embedded_fonts no)\n)\n"

    def save(self, folder: Path, name: str = "board", crlf: bool = False, **setup) -> Path:
        """Write the board, its project file, and what the user has confirmed (``setup``)."""
        folder.mkdir(parents=True, exist_ok=True)
        p = folder / f"{name}.kicad_pcb"
        p.write_bytes(self.text().replace("\n", "\r\n" if crlf else "\n").encode())
        rules = {"min_clearance": CLEARANCE, "min_copper_edge_clearance": 0.3, "min_hole_to_hole": 0.25, "min_hole_clearance": 0.2, "min_track_width": 0.15,
                 "min_via_diameter": 0.5, "min_via_annular_width": 0.1, "min_through_hole_diameter": 0.3}
        quiet = dict.fromkeys(("lib_footprint_issues", "lib_footprint_mismatch", "missing_courtyard", "track_dangling", "via_dangling"), "ignore")
        cls = {"name": "Default", "clearance": CLEARANCE, "track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3, "priority": 2147483647}
        p.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {"rules": rules, "rule_severities": quiet}}, "meta": {"filename": f"{name}.kicad_pro", "version": 3},
                                                           "net_settings": {"classes": [cls], "meta": {"version": 4}}}, indent=2))
        if setup:
            p.with_name(f"{name}.emc-advisor.json").write_text(json.dumps({"schema": 1, **setup}))
        return p


def _placed(part_at, turn, pad_at, size, round_):
    """Where a pad of a turned part lies on the board: (centre, shape)."""
    a = math.radians(turn)
    x, y = part_at[0] + pad_at[0] * math.cos(a) + pad_at[1] * math.sin(a), part_at[1] - pad_at[0] * math.sin(a) + pad_at[1] * math.cos(a)
    w, h = size
    g = Point(x, y).buffer(w / 2) if round_ else affinity.rotate(box(x - w / 2, y - h / 2, x + w / 2, y + h / 2), -turn, origin=(x, y))
    return (x, y), g


def _keyholed(g: Polygon) -> list:
    """One ring round a polygon with holes, as KiCad writes a fill: each hole is joined to the outside by a cut of no width."""
    ring = list(g.exterior.coords)[:-1]
    for hole in sorted((list(h.coords)[:-1] for h in g.interiors), key=lambda h: min(p[0] for p in h)):
        i = min(range(len(hole)), key=lambda k: hole[k][0])
        x, y = hole[i]
        best = None
        for k, (a, b) in enumerate(zip(ring, ring[1:] + ring[:1])):  # the nearest edge straight to the left
            if (a[1] <= y) != (b[1] <= y):
                at = a[0] + (y - a[1]) / (b[1] - a[1]) * (b[0] - a[0])
                if at < x and (best is None or at > best[1]):
                    best = (k, at)
        k, at = best
        ring[k + 1:k + 1] = [(at, y), *hole[i:], *hole[:i + 1], (at, y)]
    return ring


# ---- reading a written file back, with no help from the tool ---------------------------------------------


def parse(text: str) -> list:
    """S-expressions as nested lists of strings."""
    stack: list = [[]]
    for m in re.finditer(r'"((?:[^"\\]|\\.)*)"|([()])|([^\s()"]+)', text):
        if m[2] == "(":
            stack.append([])
        elif m[2] == ")":
            stack[-2].append(stack.pop())
        else:
            stack[-1].append(m[1] if m[1] is not None else m[3])
    assert len(stack) == 1, "unbalanced parentheses"
    return stack[0][0]


def kids(node, name):
    return [k for k in node if isinstance(k, list) and k and k[0] == name]


def val(node, name, default=None):
    return next((k[1:] for k in kids(node, name)), default)


@dataclass
class Copper:
    net: str
    layers: tuple
    shape: object
    what: str  # track | via | pad | pour
    uid: str = ""
    hole: object = None
    at: tuple = ()


def copper(text: str) -> list[Copper]:
    """Everything of copper in a board file, as shapes."""
    root = parse(text)
    nets = {n[1]: n[2] for n in kids(root, "net")}
    all_layers = tuple(l[1] for l in kids(root, "layers")[0][1:] if l[1].endswith(".Cu"))
    pt = lambda v: (float(v[0]), float(v[1]))  # noqa: E731
    uid = lambda n: val(n, "uuid", [""])[0]  # noqa: E731
    out = []
    for s in kids(root, "segment"):
        a, b = pt(val(s, "start")), pt(val(s, "end"))
        out.append(Copper(nets[val(s, "net")[0]], (val(s, "layer")[0],), LineString([a, b]).buffer(float(val(s, "width")[0]) / 2), "track", uid(s), at=(a, b)))
    for v in kids(root, "via"):
        at = pt(val(v, "at"))
        out.append(Copper(nets[val(v, "net")[0]], all_layers, Point(at).buffer(float(val(v, "size")[0]) / 2), "via", uid(v), Point(at).buffer(float(val(v, "drill")[0]) / 2), at))
    for f in kids(root, "footprint"):
        x, y, *t = map(float, val(f, "at"))
        for p in kids(f, "pad"):
            d = val(p, "drill")
            at, g = _placed((x, y), t[0] if t else 0, pt(val(p, "at")), pt(val(p, "size")), p[3] == "circle")
            out.append(Copper(val(p, "net", ["0", ""])[1], all_layers if d else (val(f, "layer")[0],), g, "pad", uid(p), Point(at).buffer(float(d[0]) / 2) if d else None, at))
    for z in kids(root, "zone"):
        for q in kids(z, "filled_polygon"):
            out.append(Copper(nets[val(z, "net")[0]], (val(q, "layer")[0],), Polygon([pt(p[1:]) for p in kids(kids(q, "pts")[0], "xy")]).buffer(0), "pour", uid(z)))
    return out


# ---- boards that more than one test uses -------------------------------------------------------------------


def clock_board(gnd_vias=(), **kw) -> Pcb:
    """Ground on both inner layers. A clock runs on top from U1 to a via at (20, 15), then on the bottom to U2.
    Each chip has a ground via of its own, at (10, 18) and (30, 18); ``gnd_vias`` adds more."""
    b = Pcb(**kw)
    for ref, value, x, pin, kind, side in (("U1", "OSC", 10, "CLKOUT", "output", "F.Cu"), ("U2", "MCU", 30, "CLKIN", "input", "B.Cu")):
        b.part(ref, value, "Package_SO:SOIC-8", (x, 15), [("1", (0, 0), (0.6, 0.6), "CLK", pin, kind), ("2", (0, 2), (0.6, 0.6), "GND", "GND", "power_in")], side=side)
        b.track("GND", side, (x, 17), (x, 18)).via("GND", (x, 18)).track("CLK", side, (x, 15), (20, 15))
    b.via("CLK", (20, 15))
    for at in gnd_vias:
        b.via("GND", at)
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    return b


def half_bridge(cap=(26, 12), high=(20, 10), low=(20, 14), **kw) -> Pcb:
    """Two transistors, an inductor and one input capacitor over ground. Each transistor's gate and source lie 1 mm left of
    its middle (1 mm above and below), its drain 1 mm right."""
    b = Pcb(**kw)
    for ref, at, g, s, d in (("Q1", high, "HG", "SW", "VIN"), ("Q2", low, "LG", "GND", "SW")):
        b.part(ref, "NMOS", "Package_TO_SOT_SMD:SOT-23", at, [("1", (-1, -1), (.6, .6), g, "G", "input"), ("2", (-1, 1), (.6, .6), s, "S"), ("3", (1, 0), (.6, .6), d, "D")])
    b.cap("C1", cap, "VIN", "GND", "10u").cap("C2", (5, 12), "VOUT", "GND", "10u")
    b.part("L1", "10uH", "Inductor_SMD:L_1210", (10, 12), [("1", (-1.5, 0), (1, 2), "VOUT"), ("2", (1.5, 0), (1, 2), "SW")])
    pins = [("VCC", "VCC", "power_in"), ("PWM", "IN", "input"), ("PWM", "SD", "input"), ("GND", "COM", "power_in"), ("LG", "LO", "output"), ("SW", "VS"), ("HG", "HO", "output"), ("VB", "VB")]
    b.part("U1", "IR2104", "Package_SO:SOIC-8", (20, 24), [(str(i + 1), (i % 4 * 1.27 - 1.9, -2.5 if i < 4 else 2.5), (.6, 1.2), *p) for i, p in enumerate(pins)])
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    return b


def buck(corners=((11.2, 12.3), (25, 4), (25, 24), (11.2, 15.5))) -> Pcb:
    """A converter whose switch node is a pour far larger than the way from the chip (12, 14) to the inductor (23.5, 14)."""
    b = Pcb()
    b.part("U1", "TPS54331", "Package_SO:SOIC-8", (12, 14), [("1", (0, 0), (1, .6), "SW", "SW", "output"), ("2", (0, -3), (1, .6), "VIN", "VIN", "power_in"),
                                                            ("3", (0, 3), (1, .6), "GND", "GND", "power_in"), ("4", (-2, 0), (1, .6), "FB", "FB", "input")])
    b.part("L1", "10uH", "Inductor_SMD:L_1210", (25, 14), [("1", (-1.5, 0), (1, 2), "SW"), ("2", (1.5, 0), (1, 2), "VOUT")])
    b.cap("C1", (12, 8), "VIN", "GND", "10u").cap("C2", (30, 14), "VOUT", "GND", "22u")
    b.pour("SW", "F.Cu", corners)
    for a, z in (((12, 17), (10, 17)), ((12.8, 8), (14.5, 8)), ((30.8, 14), (32.5, 14))):  # each ground pad has its via
        b.track("GND", "F.Cu", a, z).via("GND", z)
    b.track("VIN", "F.Cu", (11.2, 8), (11.2, 11), (12, 11)).track("VOUT", "F.Cu", (26.5, 14), (29.2, 14))
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    return b


def usb_board(via_x=9.0) -> Pcb:
    """A USB socket on the left edge whose ground pad (3, 12), 0.6 mm wide, reaches its via at (via_x, 12) by a track."""
    b = Pcb()
    b.part("J1", "USB_C_Receptacle", "Connector_USB:USB_C_Receptacle", (3, 15), [("A6", (0, 0), (.4, 1), "USB_DP", "D+", "bidirectional"), ("A7", (0, 2), (.4, 1), "USB_DM", "D-", "bidirectional"),
                                                                                ("A1", (0, -3), (.6, 1), "GND", "GND", "power_in"), ("A4", (0, -6), (.6, 1), "VBUS", "VBUS", "power_in")])
    b.part("U1", "MCU", "Package_SO:SOIC-8", (30, 15), [("1", (0, 0), (.4, .6), "USB_DP", "USB_DP", "bidirectional"), ("2", (0, 2), (.4, .6), "USB_DM", "USB_DM", "bidirectional"), ("3", (0, 4), (.4, .6), "GND", "GND", "power_in")])
    b.track("USB_DP", "F.Cu", (3, 15), (30, 15)).track("USB_DM", "F.Cu", (3, 17), (30, 17))
    b.track("GND", "F.Cu", (3, 12), (via_x, 12)).via("GND", (via_x, 12)).track("GND", "F.Cu", (30, 19), (30, 20)).via("GND", (30, 20))
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    return b


def supply_strip(above=4.0, below=4.0, x=(12, 28)) -> Pcb:
    """The clock board with a +5V pour on top round the clock's via: a ground via there has to cut it. A capacitor's +5V pad lies
    at each end, above the clock's track; the current between them runs past the via."""
    b = clock_board()
    b.pour("+5V", "F.Cu", [(x[0], 15 - above), (x[1], 15 - above), (x[1], 15 + below), (x[0], 15 + below)])
    for ref, at in (("C1", x[0] + 1), ("C2", x[1] - 1)):
        b.part(ref, "10u", "Capacitor_SMD:C_0603_1608Metric", (at, min(16 - above, 14.4)), [("1", (0, 0), (.6, .6), "+5V"), ("2", (0, -3), (.6, .6), "GND")])
    return b


def supply_lane(wide: float) -> Pcb:
    """A +5V lane ``wide`` mm high between the vias of two clocks. Tracks leave each via's ground via no place but in the lane, across
    from the other's: both together take twice as much of it."""
    b = Pcb()
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    top, bottom = 15 - wide / 2, 15 + wide / 2
    b.pour("+5V", "F.Cu", [(4, top), (36, top), (36, bottom), (4, bottom)])
    for ref, x in (("C1", 5), ("C2", 35)):
        b.part(ref, "10u", "Capacitor_SMD:C_0603_1608Metric", (x, 15), [("1", (0, 0), (.6, .6), "+5V"), ("2", (0, -8), (.6, .6), "GND")])
    for k, y, out in ((0, top, -1), (1, bottom, 1)):
        b.via(f"CLK{k}", (20, y)).track(f"CLK{k}", "F.Cu", (20, y), (20, y + 5 * out)).track(f"CLK{k}", "B.Cu", (20, y), (20, y + 6 * out))
        for side in (-1, 1):
            b.track("S", "B.Cu", (20 + 3 * side, y - .4 * out), (20 + .65 * side, y - .4 * out))
            for d in (.7, 1.3, 1.9, 2.5):
                b.track("S", "F.Cu", (20 + 3 * side, y + d * out), (20 + .4 * side, y + d * out))
    return b


def supply_patch(neck: float) -> Pcb:
    """The clock board with a +5V patch of 9 x 12 mm on top round the clock's via. Only necks ``neck`` mm high lead to it, from a capacitor on each side."""
    b = clock_board()
    a, z = 21.5 - neck / 2, 21.5 + neck / 2
    b.pour("+5V", "F.Cu", [(3, a), (15.5, a), (15.5, 11), (24.5, 11), (24.5, a), (37, a), (37, z), (24.5, z), (24.5, 23), (15.5, 23), (15.5, z), (3, z)])
    for ref, x in (("C1", 4), ("C2", 36)):
        b.part(ref, "10u", "Capacitor_SMD:C_0603_1608Metric", (x, 21.5), [("1", (0, 0), (.6, .6), "+5V"), ("2", (0, 4), (.6, .6), "GND")])
    return b


def isolated_board() -> Pcb:
    """Two circuits joined only by an optocoupler. Inside, their planes come closer than their copper on the outside, 5.5 mm.
    On the right a clock whose via (30, 4) wants a ground via."""
    b = Pcb()
    b.part("U3", "PC817", "Package_DIP:DIP-4_W7.62mm", (20, 8), [("1", (-3.8, -1.27), (1.6, 1.6), "SIG", "A", "passive", .8), ("2", (-3.8, 1.27), (1.6, 1.6), "GND", "K", "passive", .8),
                                                               ("3", (3.8, 1.27), (1.6, 1.6), "GND_ISO", "E", "passive", .8), ("4", (3.8, -1.27), (1.6, 1.6), "CLK", "C", "passive", .8)])
    b.track("CLK", "F.Cu", (23.8, 6.73), (23.8, 4), (30, 4)).via("CLK", (30, 4)).track("CLK", "B.Cu", (30, 4), (36, 4), (36, 20))
    b.part("U4", "MCU", "Package_SO:SOIC-8", (36, 20), [("1", (0, 0), (.6, .6), "CLK", "CLKIN", "input"), ("2", (0, 2), (.6, .6), "GND_ISO", "GND", "power_in")], side="B.Cu")
    b.part("U5", "MCU", "Package_SO:SOIC-8", (6, 20), [("1", (0, 0), (.6, .6), "SIG", "CLKOUT", "output"), ("2", (0, 2), (.6, .6), "GND", "GND", "power_in")])
    b.track("SIG", "F.Cu", (16.2, 6.73), (12, 6.73), (12, 20), (6, 20)).track("GND", "F.Cu", (16.2, 9.27), (16.9, 12), (16.9, 28))
    for l in ("F.Cu", "B.Cu"):
        b.track("GND_ISO", l, (23.8, 9.27), (22.6, 12), (22.6, 28))
    for l in b.layers[1:-1]:
        b.pour("GND", l, [(.5, .5), (19.5, .5), (19.5, 29.5), (.5, 29.5)]).pour("GND_ISO", l, [(23.3, .5), (39.5, .5), (39.5, 29.5), (23.3, 29.5)])
    return b


def scatter(seed: int) -> Pcb:
    """Clocks that change layer among tracks, capacitors, vias and a supply pour, all placed at random and all legal."""
    rng = random.Random(seed)
    b = Pcb(50, 40)
    for l in b.layers[1:-1]:
        b.pour("GND", l)

    def fits(n: Pcb) -> bool:
        for l in b.layers:
            have = b.items(l)
            for net, g in n.items(l):
                if g.buffer(0.5).intersects(Polygon(b.outline).exterior) or any(o != net and g.distance(s) < 0.25 for o, s in have):
                    return False
        holes = [Point(v[1]).buffer(v[3] / 2) for v in b.vias]
        return all(Point(v[1]).buffer(v[3] / 2).distance(h) > 0.3 for v in n.vias for h in holes)

    def put(make, tries=60) -> None:
        for _ in range(tries):
            n = make(Pcb(50, 40), rng.uniform(3, 47), rng.uniform(3, 37))
            if fits(n):
                b.parts += n.parts
                b.tracks += n.tracks
                b.vias += n.vias
                return

    for k in range(4):
        put(lambda n, x, y: n.via(f"CLK{k}", (x, y)).track(f"CLK{k}", "F.Cu", (x, y), (x + rng.uniform(-9, 9), y)).track(f"CLK{k}", "B.Cu", (x, y), (x, y + rng.uniform(-9, 9))))
    for k in range(12):
        put(lambda n, x, y: n.track(f"S{k}", rng.choice(("F.Cu", "B.Cu")), (x, y), (x + rng.uniform(-12, 12), y + rng.uniform(-3, 3)), width=rng.choice((.2, .3))))
    for k in range(6):
        put(lambda n, x, y: n.cap(f"C{k}", (x, y), "+5V", "GND", turn=rng.choice((0, 45, 90, 200))))
    for net in ("GND", "+5V"):
        for _ in range(6):
            put(lambda n, x, y: n.via(net, (x, y)))
    x, y = rng.uniform(5, 20), rng.uniform(5, 15)
    b.pour("+5V", rng.choice(("F.Cu", "B.Cu")), [(x, y), (x + 20, y), (x + 20, y + 18), (x, y + 18)])
    return b


SCATTER_ROLES = {"GND": "ground", "+5V": "power", **{f"CLK{k}": "clock" for k in range(4)}, **{f"S{k}": "slow_digital" for k in range(12)}}
CLOCK_ROLES = {"CLK": "clock", "GND": "ground", "+5V": "power"}


FP = "Capacitor_SMD:C_0402_1005Metric"
_FONT = "(effects (font (size 1.27 1.27)))"


def _id(n: int) -> str:
    return f"aaaaaaaa-0000-4000-8000-{n:012d}"


def _field(k, v, x=0.0, y=0.0) -> str:
    return f'\t\t(property "{k}" "{v}"\n\t\t\t(at {x} {y} 0)\n\t\t\t{_FONT}\n\t\t)\n'


def cap_symbol(name="Device:C", unit="C", in_bom="yes", footprint="") -> str:
    """The definition of a capacitor, as a sheet keeps it. ``unit``: the name its units go by."""
    pin = lambda n, y, turn: f'(pin passive line (at 0 {y} {turn}) (length 2.794) (name "~" {_FONT}) (number "{n}" {_FONT}))'  # noqa: E731
    return (f'\t\t(symbol "{name}"\n\t\t\t(pin_numbers (hide yes))\n\t\t\t(pin_names (offset 0.254))\n\t\t\t(exclude_from_sim no)\n\t\t\t(in_bom {in_bom})\n\t\t\t(on_board yes)\n'
            + "".join(_field(k, v) for k, v in (("Reference", "C"), ("Value", "C"), ("Footprint", footprint), ("Datasheet", "~"), ("Description", "Unpolarized capacitor")))
            + f'\t\t\t(symbol "{unit}_0_1"\n\t\t\t\t(polyline (pts (xy -2.032 -0.762) (xy 2.032 -0.762)) (stroke (width 0.508) (type default)) (fill (type none)))\n'
            '\t\t\t\t(polyline (pts (xy -2.032 0.762) (xy 2.032 0.762)) (stroke (width 0.508) (type default)) (fill (type none)))\n\t\t\t)\n'
            f'\t\t\t(symbol "{unit}_1_1"\n\t\t\t\t{pin(1, 3.81, 270)}\n\t\t\t\t{pin(2, -3.81, 90)}\n\t\t\t)\n\t\t)\n')


class Sheet:
    """One sheet of a schematic of the project "board"."""

    def __init__(self, n: int, name: str = "board", libs: str = ""):
        self.n, self.name, self.libs, self.items, self.subs = n, name, libs, [], []
        self.path = f"/{_id(n)}"
        self._ids = iter(range(n * 1000, n * 1000 + 999))

    def label(self, net, x, y) -> "Sheet":
        self.items.append(f'\t(global_label "{net}"\n\t\t(shape input)\n\t\t(at {x} {y} 0)\n\t\t{_FONT}\n\t\t(uuid "{_id(next(self._ids))}")\n\t)\n')
        return self

    def cap(self, ref, a, b, x=50.8, y=50.8, dnp="no", in_bom="yes", lib_name="", footprint=FP, uid=0) -> "Sheet":
        """A capacitor between two nets, each named by a label at its pin."""
        name = f'\t\t(lib_name "{lib_name}")\n' if lib_name else ""
        self.items.append(
            f'\t(symbol\n{name}\t\t(lib_id "Device:C")\n\t\t(at {x} {y} 0)\n\t\t(unit 1)\n\t\t(exclude_from_sim no)\n\t\t(in_bom {in_bom})\n\t\t(on_board yes)\n\t\t(dnp {dnp})\n\t\t(uuid "{_id(uid or next(self._ids))}")\n'
            + "".join(_field(k, v, x + 2.2, y - .8) for k, v in (("Reference", ref), ("Value", "100n"), ("Footprint", footprint), ("Datasheet", "~"), ("Description", "")))
            + "".join(f'\t\t(pin "{p}"\n\t\t\t(uuid "{_id(next(self._ids))}")\n\t\t)\n' for p in "12")
            + f'\t\t(instances\n\t\t\t(project "board"\n\t\t\t\t(path "{self.path}"\n\t\t\t\t\t(reference "{ref}")\n\t\t\t\t\t(unit 1)\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n')
        return self.label(a, x, y - 3.81).label(b, x, y + 3.81)

    def used(self, x0, y0, x1, y1) -> "Sheet":
        """A drawn box with lines in it: no room there."""
        for k in range(int((y1 - y0) // 5) + 1):
            self.items.append(f'\t(rectangle\n\t\t(start {x0} {y0})\n\t\t(end {x1} {y0 + 5 * k})\n\t\t(stroke (width 0) (type default))\n\t\t(fill (type background))\n\t\t(uuid "{_id(next(self._ids))}")\n\t)\n')
        return self

    def sub(self, child: "Sheet", x, y) -> "Sheet":
        self.subs.append(child)
        child.path = f"{self.path}/{_id(child.n * 10**6 + len(self.subs))}"
        self.items.append(f'\t(sheet\n\t\t(at {x} {y})\n\t\t(size 20 10)\n\t\t(stroke (width 0.15) (type solid))\n\t\t(fill (color 0 0 0 0.0))\n\t\t(uuid "{child.path.rsplit("/", 1)[1]}")\n'
                          + _field("Sheetname", child.name, x, y - 1) + _field("Sheetfile", f"{child.name}.kicad_sch", x, y + 11)
                          + f'\t\t(instances\n\t\t\t(project "board"\n\t\t\t\t(path "{self.path}"\n\t\t\t\t\t(page "{child.n}")\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n')
        return self

    def save(self, folder: Path) -> Path:
        f = folder / f"{self.name}.kicad_sch"
        top = '\t(sheet_instances\n\t\t(path "/"\n\t\t\t(page "1")\n\t\t)\n\t)\n' if self.path.count("/") == 1 else ""
        f.write_text(f'(kicad_sch\n\t(version 20250114)\n\t(generator "eeschema")\n\t(generator_version "9.0")\n\t(uuid "{_id(self.n)}")\n\t(paper "A4")\n\t(lib_symbols{chr(10) + self.libs + chr(9) if self.libs else ""})\n'
                     + "".join(self.items) + top + "\t(embedded_fonts no)\n)\n")
        for s in self.subs:
            s.save(folder)
        return f


def capacitor_pcb(vias=((20, 15),), fp=FP) -> Pcb:
    """The clock over a GND plane on one side and a +3V3 plane on the other: its return needs a capacitor beside each of its vias. The
    only one, C1, is far from them."""
    b = Pcb()
    b.part("C1", "100n", fp, (28, 23), [("1", (-.48, 0), (.56, .62), "+3V3"), ("2", (.48, 0), (.56, .62), "GND")])
    for x, net in ((26.5, "+3V3"), (29.5, "GND")):
        b.track(net, "F.Cu", (28 + (.48 if x > 28 else -.48), 23), (x, 23)).via(net, (x, 23))
    for n, (x, y) in enumerate(vias):
        net = f"CLK{n or ''}"
        b.via(net, (x, y)).track(net, "F.Cu", (x - 10, y), (x, y)).track(net, "B.Cu", (x, y), (x + 10, y))
    return b.pour("GND", "In1.Cu").pour("+3V3", "In2.Cu")


def capacitor_project(folder: Path, pcb: Pcb | None = None, sheet: Sheet | None = None, c1: Sheet | None = None, fp: str = FP) -> Path:
    """``capacitor_pcb`` with a schematic that holds C1, so that board and schematic belong together. ``c1``: the sheet it is on, if not the main one."""
    pcb = pcb or capacitor_pcb()
    sheet = sheet or Sheet(1, libs=cap_symbol()).cap("C1", "+3V3", "GND", uid=2)
    roles = {"GND": "ground", "+3V3": "power", **{v[0]: "clock" for v in pcb.vias if v[0].startswith("CLK")}}
    board = pcb.save(folder, roles=roles, parts={"stitch_cap": {"lib_id": "Device:C", "value": "100n", "footprint": fp}})
    at = c1 or sheet
    path = "/".join(["", *at.path.split("/")[2:], _id(2)])
    where = ("/", "board.kicad_sch") if at is sheet else (f"/{at.name}/", f"{at.name}.kicad_sch")
    board.write_text(board.read_text().replace("\t\t(at 28 23 0)\n", f'\t\t(at 28 23 0)\n\t\t(path "{path}")\n\t\t(sheetname "{where[0]}")\n\t\t(sheetfile "{where[1]}")\n', 1))
    sheet.save(folder)
    return board
