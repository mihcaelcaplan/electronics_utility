"""Loops of switched current: the tool proposes them, you confirm or correct them, the tool measures them.

A loop is an ordered list of pads. Neighbouring pads (the last and the first too) share a net, or sit on
one part: that is the current's way through a transistor, a diode, a capacitor, a sense resistor or a chip.

What is proposed (``Finder``), from pins, part types and connections, never from board names:

- buck: capacitor, supply pin, ground pin; with a separate diode or low-side transistor: capacitor, supply
  pin, switch pin, diode, capacitor ground (vendor guidance, ADI AN-139)
- boost: *output* capacitor, diode, switch pin, ground; or output pin and ground pin where the chip rectifies
- buck-boost with one inductor between two switch pins: an input loop and an output loop
- inverting: supply pin, switch, diode, negative output, output capacitor, ground, input capacitor; or a
  capacitor straight from the input to the negative output, if that is shorter (derived)
- half-bridge or phase of separate transistors: capacitor, high side, low side, current shunt; and, where a
  capacitor goes straight to the low side's source, the loop that leaves the shunt out (derived)
- class-D and motor-driver outputs: one loop per group of supply pins and the ground pins that go with it.
  The inductor's current is continuous, so the output filter is not in it (derived)
- a sense resistor of a chip, in its supply or its low side, carries the switched current and is in the loop
- flyback: primary and secondary, measured but not scored: the transformer's leakage usually dominates (background)

Everything else is listed as "loop not known, pick it". Lengths are drawn through pad centres; the numbers rank
layouts, they predict nothing, and no finding prints an inductance.

Where each constant comes from is said beside it: *derived*, *vendor*, *project default* or *own choice*.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from itertools import product

import numpy as np
import shapely
import shapely.affinity
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from .board import Footprint, Pad, _rot, not_fitted, parse_ohms
from .findings import Context, Finding, Shape, fill_small_holes, poly_shapes, r3, saturate
from .roles import (_AMP_OUT_PIN, _AMP_SUPPLY_PIN, _BRIDGE_OUT_PIN, _MOTOR_OUT_PIN, _MOTOR_PIN, _PH_PIN, _SW_PIN, DEFAULT_EDGE_NS, SHUNT_OHM, is_ic,
                    part_kind)

# ---- constants -----------------------------------------------------------------------------------------

LOCAL_CAP_MM = 10.0  # own choice: with no capacitor this close to the pin, that is the finding
FAR_CAP_MM = 5.0  # project default, not physics: from here on the capacitor's distance itself counts
MIN_CAP_F = 100e-9  # own choice; the reason is derived: 5 A for 10 ns moves 0.5 V on 100 nF, but 50 V on 1 nF
SMALL_CAP_F = 1e-6  # own choice: a loop closed by less than this is asked where its next larger capacitor is
LARGER = 1.5  # own choice: "larger" means at least this many times the value
LOOP_AREA_WARN_MM2, LOOP_AREA_ERR_MM2 = 25.0, 100.0  # project defaults, not physics; used where the height is unknown
SCORE_LOW, SCORE_HIGH = 4.0, 12.0  # own choice: severity rises from 0 to 1 between these (rule card 2). Ranking units
STRIP_MM = 2.0  # rule card 2: the current is taken to run in copper this wide
SOLID_SHARE = 0.9  # own choice: one piece of plane under this much of the loop counts as solid
UNSURE_CAP = 0.5  # own choice: highest severity where the topology, the height or the edge is unknown
BULK_SEVERITY, BULK_GUESS = 0.5, 0.3  # own choice (the second where its type is only guessed): an electrolytic is near, but no ceramic. Derived: its leads and foil alone add about as much as a whole tight loop
FAR_SEVERITY = 0.8  # own choice: no capacitor within LOCAL_CAP_MM. Above what a large switch node reaches at equal confidence
EDGE_REF_NS = 10.0  # own choice: slower edges scale the score down in proportion (derived: induced voltage follows di/dt)
MAX_PARALLEL_VIAS = 4  # own choice: more vias side by side share their field
VIA_R_MM, VIA_NEAR_MM = 0.15, 1.5  # own choice: typical via radius; a via this close to a pad serves it
PATH_HALF_MM = 0.5  # own choice: the plane is looked at under a strip this far each side of the path
PARTS_SHARE = 0.5  # own choice: with less of its length than this outside the parts, a loop's size is set by the parts
MOVE_GAIN = 0.2  # own choice: a move that shortens the loop by less than this is not worth redrawing for, unless it clears the limit
MOVE_REACH_MM, MOVE_STEP_MM = 8.0, 0.5  # own choice: where a better place for a part is looked for
SCHEMA = 1
STATES = ("proposed", "confirmed", "corrected", "drawn", "rejected")
USER_STATES = ("confirmed", "corrected", "drawn")

# ---- pins ----------------------------------------------------------------------------------------------

_SUPPLY_PIN = re.compile(r"^(?:[A-Z]{0,4}V(?:DD|CC|IN|BAT|BUS|SYS|S|M|IO|I|P)|IN|PV|V\+)(?:$|[_+A-Z0-9])", re.I)
_CONTROL_PIN = re.compile(r"^(?:V?(?:EN|SEL|REF|SENSE|SET|MON|OK)|INH|INT|IN[+\-PN]|VS(?:S|YNC|EL|ENSE|\d+$)|VP(?:P|ROG)|[A-Z]*LIM|N?(?:STDBY|STBY|STANDBY|SHDN|SLEEP|SLP|RESET|RST)\w?$)", re.I)
_PRIMARY_SUPPLY = re.compile(r"^(?:PVDD|PVCC|PVIN|VIN|PV)[_A-Z0-9]*$", re.I)
_POWER_IN = re.compile(r"^(?:PVDD|PVCC|PVIN|VINP?|IN|PV|V\+|VI|VM|VS|VBB|VMOT|SPKVDD|VDDP|VCCP)(?:_?[A-D0-9]{1,3})?(?:_\d+)?$", re.I)
_MID_PIN = re.compile(r"^[PV]MID\d?$", re.I)  # a charger's switched supply, after its input transistor
_OUT_PIN = re.compile(r"^(?:P?V?OUT_?\d?|VO\d?)$", re.I)
_GND_PIN = re.compile(r"^(?:[PAD]?GND\d*|VSS\w*|EP|PAD|EPAD|THERMAL_?PAD|EXPOSED_?PAD)$", re.I)
_ANY_GND = re.compile(r"^(?:[PADS]?GND[_A-D0-9]*|P?VSS[_A-Z0-9]*|COM|V-|EP|E?PAD|PADGND|TAB\w*|THERMAL_?PAD|EXPOSED_?PAD|PP)$", re.I)
_POWER_GND = re.compile(r"^(?:PGND|PVSS)[_A-D0-9]*$", re.I)
_QUIET_GND = re.compile(r"^(?:[ADS]GND|AVSS|DVSS)[_A-D0-9]*$", re.I)
_LOW_SENSE = re.compile(r"^(?:BR[AB]|[AB]I?SEN(?:SE)?|I?SEN(?:SE)?_?[AB]?|LSS\d?|CS[NP]?)$", re.I)
_HIGH_SENSE = re.compile(r"^(?:[IO]?LIM|I?SEN(?:SE)?[NP+\-]?|CS[NP+\-]?|ISNS\w?)$", re.I)
_DRAIN_PIN = re.compile(r"^(?:D|DRAIN)\d?$", re.I)
_CLAMP = re.compile(r"TVS|ESD|PESD|SMAJ|SMBJ|SMF\d|USBLC|PRTR|TPD\d|ESDA|SP0\d|D_TVS", re.I)


def _pin(p: Pad) -> str:
    """'V_{IN}' -> 'VIN', '~{EN}' -> 'EN'."""
    return re.sub(r"[~_]?\{([^}]*)\}", r"\1", p.pinfunction or "")


def _index(name: str) -> str:
    m = re.search(r"(\d+)$", name)
    return m.group(1) if m else ""


def _order(p: Pad) -> tuple:
    return len(p.number), p.number


def _label(p: Pad) -> str:
    return f"{p.footprint}.{p.pinfunction or p.number}"


# ---- capacitors ----------------------------------------------------------------------------------------


def parse_farads(value: str) -> float | None:
    """'100n', '4u7', 'C10uF', 'C_0402_100nF/50V' in farads. None without a unit: a bare number may
    be anything (a package size, pF or uF by the drawing's convention)."""
    m = re.search(r"(?<![\d.])(\d+)([pnuµμ])(\d+)", value or "", re.I)  # 4u7, 100n0
    if m:
        num, unit = float(f"{m.group(1)}.{m.group(3)}"), m.group(2)
    else:
        m = re.search(r"(?<![\d.])(\d*\.?\d+)\s*(?:([pnuµμ])F?|(m?)F)(?![A-Za-z])", value or "", re.I)
        if not m:
            return None
        num, unit = float(m.group(1)), m.group(2) or m.group(3)
    return num * {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1.0}[unit.lower()]


_BULK = re.compile(r"(?:^|[:_])CP(?:_|\d|$)|C_?Pol|elec|elko|polari[sz]ed|tantal|alumin|radial|(?<![A-Za-z])D\d+(?:\.\d+)?mm", re.I)
_SURE_BULK = re.compile(r"(?:^|[:_])CP(?:_|\d|$)|C_?Pol|elec|elko|polari[sz]ed|tantal|alumin", re.I)  # the others are guessed from a round leaded body
_CERAMIC = re.compile(r"(?<!\d)(?:0201|0402|0603|0805|1206|1210|1812|2220|2225)(?!\d)|X[567][RST]|C0G|NP0|MLCC|ceramic", re.I)


def cap_type(fp: Footprint) -> str:
    """"bulk" (electrolytic, tantalum), "ceramic" or "unknown", by footprint and value."""
    text = f"{fp.lib_id} {fp.value}"
    return "bulk" if _BULK.search(text) else "ceramic" if _CERAMIC.search(text) else "unknown"


def _sure_bulk(fp: Footprint) -> bool:
    return bool(_SURE_BULK.search(f"{fp.lib_id} {fp.value}"))


def _value(fp: Footprint) -> str:
    return fp.value if fp.value and fp.value != "~" else "value not given"


# ---- geometry ------------------------------------------------------------------------------------------


def ring_area(pts) -> float:
    """mm² enclosed by the closed line. Where it crosses itself, at least half its hull: the two halves of a
    bow-tie do not cancel in practice (own choice)."""
    pts = list(dict.fromkeys(pts))
    if len(pts) < 3:
        return 0.0
    poly = Polygon(pts)
    if poly.is_valid:
        return poly.area
    return max(poly.buffer(0).area, 0.5 * poly.convex_hull.area)


def ring_length(pts) -> float:
    return sum(math.dist(a, b) for a, b in zip(pts, [*pts[1:], pts[0]]))


def _long(ring: list[Pad]) -> float:
    return ring_length([p.center for p in ring])


def per_mm(h: float) -> float:
    """Ranking units per mm of STRIP_MM wide copper at height ``h`` over a solid plane (derived: the
    microstrip formula behind rule card 2's table: 0.06 at 0.12 mm, 0.10 at 0.2, 0.19 at 0.5, 0.37 at 1.5)."""
    u = STRIP_MM / max(h, 1e-3)
    return 1.2566 / (u + 1.393 + 0.667 * math.log(u + 1.444)) if u >= 1 else 0.2 * math.log(8 / u + u / 4)


def without_plane(length: float, area: float) -> float:
    """The same units for a loop with no plane under it: the rectangle of this perimeter and area
    (background formula; 7 for 5 x 5 mm, 19 for 10 x 10 mm). Its long sides are at least STRIP_MM apart: two
    strips of that width side by side come no closer (derived)."""
    if length <= 0:
        return 0.0
    half = length / 2
    area = min(max(area, STRIP_MM * (half - STRIP_MM)), (length / 4) ** 2)
    a = half / 2 + math.sqrt(max(0.0, half * half / 4 - area))
    b = max(half - a, STRIP_MM / 4)
    r = STRIP_MM / 5
    v = a * math.log(2 * a / r) + b * math.log(max(2 * b / r, 1.0)) + 2 * math.hypot(a, b) - a * math.asinh(a / b) - b * math.asinh(b / a) - 2 * (a + b)
    return max(0.0, 0.4 * v)


def shortest_ring(slots: list[list[Pad]]) -> list[Pad]:
    """One pad from each slot, so that the closed path through them is as short as it can be."""
    if not slots or not all(slots):
        return []
    best, out = math.inf, []
    k = min(range(len(slots)), key=lambda i: len(slots[i]))  # go round from the slot with the fewest pads
    turn = slots[k:] + slots[:k]
    for first in turn[0]:
        ways = [(0.0, [first])]
        for slot in turn[1:]:
            ways = [min(((d + math.dist(w[-1].center, p.center), [*w, p]) for d, w in ways), key=lambda x: x[0]) for p in slot]
        d, w = min(((d + math.dist(w[-1].center, first.center), w) for d, w in ways), key=lambda x: x[0])
        if d < best - 1e-9:
            best, out = d, w
    n = len(slots)
    return [out[(i - k) % n] for i in range(n)]


def clusters(pads: list[Pad], within: float = 1.0) -> list[list[Pad]]:
    """Pads of one net less than ``within`` mm apart (own choice: about a pin), as groups in pin order."""
    groups: list[list[Pad]] = []
    for p in pads:
        near = [g for g in groups if any(q.net == p.net and q.poly.distance(p.poly) < within for q in g)]
        groups = [g for g in groups if not any(g is x for x in near)] + [[q for g in near for q in g] + [p]]
    return sorted((sorted(g, key=_order) for g in groups), key=lambda g: _order(g[0]))


def moved(fp: Footprint, dx: float, dy: float, turn: float = 0.0) -> Footprint:
    """A copy of the part moved by (dx, dy) mm and turned ``turn`` degrees counter-clockwise about its own
    origin, as KiCad's R key does. The board is not touched."""
    x0, y0 = fp.at

    def go(x, y):
        rx, ry = _rot(x - x0, y - y0, turn)
        return x0 + dx + rx, y0 + dy + ry

    pads = []
    for p in fp.pads:
        # shapely turns counter-clockwise with y up; the board's y grows downwards
        poly = shapely.affinity.translate(shapely.affinity.rotate(p.poly, -turn, origin=(x0, y0)) if turn else p.poly, dx, dy)
        pads.append(replace(p, at=go(*p.at), offset=_rot(*p.offset, turn), angle=(p.angle + turn) % 360, poly=poly))
    box = fp.bbox
    if box:
        c = [go(x, y) for x in (box[0], box[2]) for y in (box[1], box[3])]
        box = (min(x for x, _ in c), min(y for _, y in c), max(x for x, _ in c), max(y for _, y in c))
    return replace(fp, at=(x0 + dx, y0 + dy), angle=(fp.angle + turn) % 360, pads=pads, bbox=box, holes=[(go(*c), r) for c, r in fp.holes])


# ---- the loop ------------------------------------------------------------------------------------------


@dataclass
class Loop:
    id: str
    owner: str  # the part it is named after; findings are keyed by it
    kind: str  # see KINDS
    ring: list[Pad]  # in current order, starting at the capacitor; empty when no capacitor could close it
    pin: Pad  # the pad the capacitor serves
    cap: Footprint | None = None
    reason: str = ""  # why the tool reads it so
    unsure: list[str] = field(default_factory=list)  # what it is not sure about: such a loop needs your word
    notes: list[str] = field(default_factory=list)  # worth knowing; no doubt about the loop
    missing: str = ""  # "input" | "output": no capacitor within LOCAL_CAP_MM; the ring then runs to the nearest free one
    nearest: tuple | None = None  # (distance, capacitor, its pad, the other chip it serves or None) when missing
    ceramic_mm: float | None = None  # set when only an electrolytic is near: the distance to the nearest other one (99: none)
    larger: dict | None = None  # the next larger capacitor, where a small one closes the loop
    readings: list[tuple[str, list[Pad]]] = field(default_factory=list)  # other ways to read the whole loop: (when it is so, ring)
    state: str = "proposed"
    look: list[str] = field(default_factory=list)  # "needs another look": what changed since you confirmed it
    return_net: str = ""
    switch: str = ""  # the switch net
    tool_reads: list[str] = field(default_factory=list)  # a loop of yours that the tool would read differently
    m: dict = field(default_factory=dict)

    @property
    def yours(self) -> bool:
        return self.state in USER_STATES and not self.look

    @property
    def certain(self) -> bool:
        return self.yours or self.state == "proposed" and not self.unsure

    @property
    def scored(self) -> bool:
        return not self.kind.startswith("flyback")


KINDS = {
    "buck": "buck", "buck-diode": "buck, separate diode or low-side transistor", "boost": "boost", "boost-sync": "boost, rectifier inside",
    "buck-boost-in": "buck-boost, input side", "buck-boost-out": "buck-boost, output side", "inverting": "inverting",
    "bridge": "half-bridge of separate transistors", "class-d": "class-D output stage", "motor": "motor driver output stage",
    "flyback-primary": "flyback, primary side", "flyback-secondary": "flyback, secondary side", "drawn": "drawn by you",
}
_TOPOLOGY = {"buck-diode": "buck", "boost-sync": "boost"}
_OUTPUT_SIDE = ("boost", "boost-sync", "buck-boost-out", "flyback-secondary")


class Finder:
    """Recognises loops on one placement of the parts. ``at`` replaces parts by moved copies of them."""

    def __init__(self, ctx: Context, at: dict[str, Footprint] | None = None):
        self.ctx = ctx
        self.fps = [at.get(f.ref, f) for f in ctx.board.footprints] if at else ctx.board.footprints
        self.skipped: list[tuple[str, str]] = []
        cached = getattr(ctx, "_loop_index", None)
        if cached is None:
            by_net: dict[str, list[int]] = {}
            for i, f in enumerate(ctx.board.footprints):
                for n in {p.net for p in f.pads if p.net}:
                    by_net.setdefault(n, []).append(i)
            ics = [is_ic(f) for f in ctx.board.footprints]
            kinds = [part_kind(f) for f in ctx.board.footprints]
            for i, f in enumerate(ctx.board.footprints):  # an inductor that was called U5
                if ics[i] and len(f.pads) == 2 and re.search(r"(?<![a-z])(?:IND|L)[-_]|inductor", f.lib_id, re.I):
                    kinds[i], ics[i] = "L", False
                elif ics[i] and kinds[i] == "T":  # and a transformer that was called U1
                    ics[i] = False
            refs: dict[str, int] = {}
            for i, f in enumerate(ctx.board.footprints):
                refs.setdefault(f.ref, i)
            cached = ctx._loop_index = (by_net, Counter(f.uuid for f in ctx.board.footprints), kinds, ics, refs)
        self.by_net, self.uid, self.kinds, self.ics, self.refs = cached

    # -- looking things up --

    def on(self, net: str, *kinds: str) -> list[Footprint]:
        """Fitted parts with a pad on ``net``."""
        return [self.fps[i] for i in self.by_net.get(net, ()) if (not kinds or self.kinds[i] in kinds) and not not_fitted(self.fps[i])]

    def part(self, ref: str) -> Footprint | None:
        i = self.refs.get(ref)
        return None if i is None else self.fps[i]

    def kind(self, fp: Footprint) -> str:
        return self.kinds[self.refs[fp.ref]]

    def chip_part(self, fp: Footprint) -> bool:
        return self.ics[self.refs[fp.ref]]

    def ident(self, fp: Footprint, what: str) -> str:
        """Stable through a re-save, a move, a renumbering and a net rename: it rests on the part's id in the
        file and on pin numbers."""
        who = fp.uuid if fp.uuid and self.uid[fp.uuid] == 1 else fp.ref
        return hashlib.sha1(f"loop:{who}:{what}".encode()).hexdigest()[:12]

    def grounds(self, fp: Footprint) -> set[str]:
        """The nets that can be this part's return: grounds, and a chip's own ground net."""
        return _local_returns(self.ctx, fp) if self.chip_part(fp) else set(self.ctx.ground_nets)

    # -- capacitors --

    def caps(self, owner: str, pins: list[Pad], returns: set[str], skip: tuple = ()) -> list[dict]:
        """Capacitors from the net of ``pins`` to one of ``returns``, nearest first. "serves" names another
        chip with a pin on this net that a ceramic sits closer to; a reservoir serves everybody."""
        out = []
        if not pins:
            return out
        net = pins[0].net
        for c in self.on(net, "C"):
            if c.ref in skip or len({p.net for p in c.pads if p.net}) != 2:
                continue
            plus, minus = [p for p in c.pads if p.net == net], [p for p in c.pads if p.net in returns and p.net != net]
            if not minus:
                continue
            d = min(p.poly.distance(q.poly) for p in pins for q in plus)
            kind = cap_type(c)
            out.append({"d": d, "cap": c, "plus": plus, "minus": minus, "serves": None if kind == "bulk" else self.serves(c, net, d, owner),
                        "farads": parse_farads(c.value), "type": kind})
        return sorted(out, key=lambda x: (x["d"], x["cap"].ref))

    def serves(self, cap: Footprint, net: str, within: float, but: str) -> str | None:
        """The nearest other chip with a pin on ``net`` closer to the capacitor than ``within``."""
        plus = [p for p in cap.pads if p.net == net]
        best = (within - 1e-6, None)
        for i in self.by_net.get(net, ()):
            o = self.fps[i]
            if self.ics[i] and o.ref != but and not _CLAMP.search(f"{o.value} {o.lib_id}"):
                d = min((q.poly.distance(p.poly) for q in o.pads if q.net == net for p in plus), default=math.inf)
                if d < best[0]:
                    best = (d, o.ref)
        return best[1]

    @staticmethod
    def enough(c: dict) -> bool:
        return c["farads"] is None or c["farads"] >= MIN_CAP_F * 0.99

    def usable(self, caps: list[dict], share: bool = False) -> list[dict]:
        """The capacitors that may close a loop: MIN_CAP_F or more, within LOCAL_CAP_MM, and first those that
        serve no other chip (``share``: a bridge draws on those too). An electrolytic counts only if
        no ceramic is within one and a half times that distance."""
        ok = [c for c in caps if self.enough(c)]
        near = [c for c in ok if c["d"] <= LOCAL_CAP_MM]
        free = [c for c in near if not c["serves"]]
        for some in (free, near if share else []):
            if fast := [c for c in some if c["type"] != "bulk"]:
                return fast
        if lent := [c for c in near if c["serves"] and c["d"] <= FAR_CAP_MM]:
            return lent
        return free + [c for c in ok if free and c["type"] != "bulk" and not c["serves"] and LOCAL_CAP_MM < c["d"] <= 1.5 * LOCAL_CAP_MM]

    # -- closing a loop --

    def close(self, *, owner: Footprint, kind: str, what: str, pins: list[Pad], path: list[list[Pad]], returns: set[str], reason: str, switch: str,
              unsure=(), notes=(), need: str = "input", skip: tuple = (), share: bool = False) -> Loop:
        """The shortest loop from a capacitor through ``path`` and back; ``pins`` (its first slot) are what the capacitor serves."""
        caps = self.caps(owner.ref, pins, returns, skip)
        good = self.usable(caps, share)
        notes = list(notes)

        def best_of(cs):
            rows = [(_long(r := shortest_ring([c["plus"], *path, c["minus"]])), i, c, r) for i, c in enumerate(cs)]
            return min(rows, key=lambda x: (round(x[0], 6), x[1]))[2:] if rows else (None, [])

        chosen, ring = best_of(good[:12])
        l = Loop(id=self.ident(owner, what), owner=owner.ref, kind=kind, ring=ring, pin=pins[0], reason=reason, unsure=list(unsure), notes=notes, switch=switch,
                 return_net=next((p.net for slot in reversed(path) for p in slot if p.net in returns), ""))
        if chosen is None:
            enough = [c for c in caps if self.enough(c)]
            free = [c for c in enough if share or not c["serves"]]
            l.missing = need
            if pick := (free or enough or caps):
                c = pick[0]
                l.nearest = (c["d"], c["cap"], c["plus"][0], c["serves"])
                l.pin = min(pins, key=lambda p: p.poly.distance(c["plus"][0].poly))
                if c["type"] == "bulk":
                    notes.append(f"{c['cap'].ref} is an electrolytic or tantalum capacitor, which is slower than a ceramic one")
            if free:  # drawn to where the current has to go today
                chosen, l.ring = best_of([c for c in free if c["type"] != "bulk"][:3] + [c for c in free if c["type"] == "bulk"][:1])
                l.cap, l.return_net = chosen["cap"], l.ring[-1].net
            return l
        l.cap, l.pin, l.return_net = chosen["cap"], ring[1], ring[-1].net
        ref = chosen["cap"].ref
        if chosen["type"] == "bulk":
            notes.append(f"only an electrolytic or tantalum capacitor ({ref}) is near; it is slower than a ceramic one")
            l.ceramic_mm = round(min((c["d"] for c in caps if c["type"] != "bulk" and self.enough(c) and (share or not c["serves"])), default=99.0), 1)
        if chosen["farads"] is None:
            notes.append(f"the value of {ref} could not be read ({_value(chosen['cap'])}); it is counted as large enough")
        if chosen["serves"] and not share:
            notes.append(f"{ref} sits closer to {chosen['serves']}: {owner.ref} shares it, {chosen['d']:.1f} mm from its pin, and has no capacitor of its own")
        for c in caps:
            if not self.enough(c) and c["d"] < chosen["d"]:
                notes.append(f"{c['cap'].ref} ({_value(c['cap'])}) is nearer, at {c['d']:.1f} mm, but is too small to carry the edge: it only helps with the fastest ringing")
        f = chosen["farads"]
        bigger = [c for c in caps if f and c["farads"] and c["farads"] >= LARGER * f and c is not chosen]
        if bigger:
            b, b_ring = best_of(bigger[:12])
            l.larger = {"ref": b["cap"].ref, "value": b["cap"].value, "mm": round(b["d"], 1), "length": round(_long(b_ring), 1), "type": b["type"], "serves": b["serves"]}
        if f and f < SMALL_CAP_F * 0.99 and (not bigger or l.larger["mm"] > LOCAL_CAP_MM):
            notes.append(f"{ref} ({_value(chosen['cap'])}) is the only capacitor within {LOCAL_CAP_MM:g} mm; "
                         + (f"the next larger one, {l.larger['ref']} ({l.larger['value']}), is {l.larger['mm']:.0f} mm away" if bigger else "no larger one is on this supply"))
        return l

    # -- one chip --

    def supply_pads(self, fp: Footprint, tag: str = "") -> list[Pad]:
        """The pins that feed the power stage, those numbered like the switch pin first (VIN2 for LX2)."""
        ctx, own = self.ctx, _own_ground(self.ctx, fp)
        ok = [p for p in fp.pads if p.net and p.net not in ctx.ground_nets and p.net not in own and not p.net.startswith("unconnected-")]
        named = [p for p in ok if _POWER_IN.match(_pin(p)) and not _CONTROL_PIN.match(_pin(p))]
        best = [p for p in named if _PRIMARY_SUPPLY.match(_pin(p))] or named or _supply_pads(ctx, fp)
        if tag:
            best = [p for p in best if _index(_pin(p)) == tag] or [p for p in best if not _index(_pin(p))] or best
        return best

    def ground_pads(self, fp: Footprint, tag: str = "") -> list[Pad]:
        ctx, returns = self.ctx, self.grounds(fp)
        pads = [p for p in fp.pads if p.net in returns and _ANY_GND.match(_pin(p))] or [p for p in fp.pads if p.net in ctx.ground_nets]
        pads = [p for p in pads if _POWER_GND.match(_pin(p))] or [p for p in pads if not _QUIET_GND.match(_pin(p))] or pads
        return tag and [p for p in pads if _index(_pin(p)) == tag] or pads

    def low_ohm(self, net: str, to: set[str]):
        """[pads on ``net``], [pads on the other side]: a resistor below SHUNT_OHM from ``net`` to a net of ``to``."""
        for r in self.on(net, "R"):
            far = {p.net for p in r.pads if p.net and p.net != net} & to
            ohm = parse_ohms(r.value)
            if far and ohm is not None and 0 < ohm < SHUNT_OHM:
                n = sorted(far)[0]
                return [[p for p in r.pads if p.net == net], [p for p in r.pads if p.net == n]]
        return None

    def valves(self, net: str) -> list[dict]:
        """Diodes and transistors on a switch net: {"fp", "diode", "sw" (pads on it), "far" (pads on its other
        side), "net" (the net there), "shunt" (slots of a resistor from there to ground)}."""
        out = []
        for fp in self.on(net, "D", "Q"):
            if _CLAMP.search(f"{fp.value} {fp.lib_id}"):
                continue
            diode = self.kind(fp) == "D"
            gates = {p.net for p in fp.pads if re.match(r"^G(?:ATE)?\d?$", _pin(p), re.I)}
            for other in sorted({p.net for p in fp.pads if p.net} - {net} - gates):
                shunt = self.low_ohm(other, self.ctx.ground_nets) if other not in self.ctx.ground_nets and not diode else None
                if diode or shunt or other in self.ctx.return_nets:
                    out.append({"fp": fp, "diode": diode, "sw": [p for p in fp.pads if p.net == net], "far": [p for p in fp.pads if p.net == other], "net": other,
                                "shunt": shunt or []})
        return out

    def behind(self, net: str) -> set[str]:
        return {p.net for f in self.on(net, "L") for p in f.pads if p.net and p.net != net}

    def stored(self, net: str) -> bool:
        """Is there a capacitor of MIN_CAP_F or more from this net to ground?"""
        return any(self.enough({"farads": parse_farads(c.value)}) and any(p.net in self.ctx.ground_nets for p in c.pads) for c in self.on(net, "C"))

    def switch_nets(self, fp: Footprint) -> list[tuple[str, str, list[str]]]:
        """[(net, pin name, doubts)] for the switching outputs of a chip."""
        ctx, out = self.ctx, {}
        named = any(p.pinfunction for p in fp.pads)
        for p in sorted(fp.pads, key=_order):
            r = ctx.roles.get(p.net)
            if r is None or p.net in out or p.net in ctx.ground_nets or p.net.startswith("unconnected-"):
                continue
            if r.role != "switch_node":
                # no pin names in the file: an inductor from a small chip to a net with a capacitor is a converter's all the same
                if (not named and len(fp.pads) <= 12 and r.role in ("other", "analog") and any(self.stored(n) for n in self.behind(p.net))
                        and not any(self.chip_part(f) for f in self.on(p.net) if f.ref != fp.ref)):
                    out[p.net] = (p.number, ["the file has no pin names, so the chip's pins were read from their nets"])
                continue
            f = _pin(p)
            if re.search(r"bootstrap (?:node|supply)", r.reason) or r.confidence < 0.7:
                continue
            if f and not (_SW_PIN.match(f) or _PH_PIN.match(f) or _DRAIN_PIN.match(f) or _is_output_pin(f)) and (not r.confirmed or re.match(r"^(?:VS|SH|HS)", f, re.I)):
                continue  # it only touches the net: a gate driver's return, a sense input, a module's connector
            doubt = ["its output pins could also be a class-AB amplifier's, which does not switch"] if r.confidence < 0.8 else []
            if not f:
                doubt.append("the file has no pin names, so the chip's pins were read from their nets")
            out[p.net] = (f or p.number, doubt)
        return [(n, *v) for n, v in out.items()]

    def skip(self, fp: Footprint, why: str) -> list:
        self.skipped.append((fp.ref, why))
        return []

    def chip(self, fp: Footprint) -> list[Loop]:
        nets = [] if not_fitted(fp) else self.switch_nets(fp)
        nets = [n for n in nets if not self.bridge_parts(n[0])]  # there the loop is the transistors'; this part only drives them
        if not nets:
            return []
        stage = [n for n in nets if _is_output_pin(n[1]) and not self.behind(n[0]) & self.ctx.power_nets]
        out = self.output_stage(fp, stage) if stage else []
        pairs = {n[0]: m[0] for n in nets for m in nets if n[0] != m[0] and m[0] in self.behind(n[0])}
        for net, name, doubt in nets:
            if any(net == s[0] for s in stage):
                continue
            if self.on(net, "T"):
                l = self.flyback_primary(fp, net, doubt)
                out += [l] if l else []
            elif net in pairs:
                out += self.buck_boost(fp, net, name, doubt) if net < pairs[net] else []
            else:
                out += self.converter(fp, net, name, doubt)
        kept: dict[tuple, Loop] = {}
        for l in out:  # two switch pins fed by one supply pin and one capacitor: one loop, said once
            kept.setdefault(tuple(id(p) for p in l.ring) or (l.pin.net, l.missing), l)
        have, out = {l.pin.net for l in kept.values() if not l.missing}, []
        for l in kept.values():  # a supply that lacks its capacitor is said once
            if l.missing:
                if l.pin.net in have:
                    continue
                have.add(l.pin.net)
            out.append(l)
        return out

    def common(self, fp, net, name):
        sw = [p for p in fp.pads if p.net == net]
        return sw, min(sw, key=_order).number, f"{fp.ref}.{name}"

    def buck_boost(self, fp, net, name, doubt) -> list[Loop]:
        """One inductor between two switch pins of the chip."""
        _, number, _ = self.common(fp, net, name)
        supply, gnd, returns = self.supply_pads(fp), self.ground_pads(fp), self.grounds(fp)
        outs = [p for p in fp.pads if p.net and _OUT_PIN.match(_pin(p)) and p.net not in returns]
        args = dict(owner=fp, returns=returns, switch=net, unsure=doubt, reason=f"one inductor joins two switch pins of {fp.ref}")
        out = [self.close(kind="buck-boost-in", what=f"in:{number}", pins=supply, path=[supply, gnd], **args)] if supply and gnd else []
        out += [self.close(kind="buck-boost-out", what=f"out:{number}", pins=outs, path=[outs, gnd], need="output", **args)] if outs and gnd else []
        return out or self.skip(fp, "no supply, output or ground pin found on it")

    def converter(self, fp: Footprint, net: str, name: str, doubt: list[str]) -> list[Loop]:
        ctx = self.ctx
        tag, returns = _index(name), self.grounds(fp)
        sw, number, on = self.common(fp, net, name)
        gnd = self.ground_pads(fp, tag)
        if not gnd:
            return self.skip(fp, "no ground pin found on it")
        supply = self.supply_pads(fp, tag)
        feeds, behind = {p.net for p in supply}, self.behind(net)
        rect = [p for p in fp.pads if p.net and _OUT_PIN.match(_pin(p)) and p.net not in returns | behind | {net}]
        args = dict(owner=fp, returns=returns, switch=net)
        valves = sorted(self.valves(net), key=lambda v: _gap(v["sw"], sw))
        low = sorted((v for v in valves if v["net"] in returns or v["shunt"]), key=lambda v: not v["diode"])
        high = [v for v in valves if not any(v is x for x in low) and v["net"] not in ctx.ground_nets]
        to_ground = bool(behind & ctx.ground_nets)

        # boost: the inductor comes from a supply, and what leaves the switch pin goes to another net
        lone = not behind and not low and gnd[0].net in ctx.ground_nets
        fed = bool(behind & ctx.power_nets)
        up = [v for v in high if (fed or (lone and v["net"] not in feeds)) and v["net"] not in behind and not to_ground and (v["diode"] or not low)
              and self.caps(fp.ref, v["far"], returns)]
        if up and not (feeds - behind and low):
            v = up[0]
            return [self.close(kind="boost", what=f"sw:{number}", pins=v["far"], path=[v["far"], v["sw"], sw, gnd], need="output", unsure=doubt,
                               notes=[] if behind else ["no inductor was recognised on the switch pin; the diode's nets show which way the current goes"],
                               reason=f"{v['fp'].ref} leads from {on} to {ctx.name(v['net'])}" + (", and the inductor comes from the supply" if behind else ""), **args)]
        if rect and behind and not to_ground and (behind <= feeds | {p.net for p in _supply_pads(ctx, fp)} or not supply and fed):
            return [self.close(kind="boost-sync", what=f"sw:{number}", pins=rect, path=[rect, gnd], need="output", unsure=doubt,
                               reason=f"the inductor on {on} comes from a supply, and {fp.ref} has a separate output pin", **args)]
        mid = [p for p in fp.pads if _MID_PIN.match(_pin(p)) and p.net]
        if mid and not tag:
            supply = mid  # a charger: its bridge runs from there
            feeds = {p.net for p in supply}
        if not supply:
            return self.skip(fp, "no input supply pin found on it")
        if behind and not feeds - behind:
            return self.skip(fp, f"the inductor on {on} leads back to its own supply, and no output pin was found")
        negative = {p.net for p in gnd} - ctx.ground_nets
        if to_ground or negative:
            return self.inverting(fp, net, number, sw, supply, gnd, [v for v in high if v["diode"]] if to_ground else [], negative, doubt)
        if high and not low:
            return self.skip(fp, f"{high[0]['fp'].ref} is on its switch net too, and the way to ground was not recognised")
        if not behind and not low:
            doubt = [*doubt, "no inductor was recognised on the switch pin"]
        # a sense resistor between the supply and a pin that is not a supply pin carries the switched current
        sense = None
        for q in sorted({p.net for p in fp.pads if p.net and _HIGH_SENSE.match(_pin(p)) and p.net not in feeds | returns}):
            if through := self.low_ohm(q, feeds):
                sense = [through[1], through[0], [p for p in fp.pads if p.net == q]]
        loops = []
        for i, pins in enumerate([sense[0]] if sense else clusters(supply)):
            what = f"sw:{number}" + (f":{pins[0].number}" if i else "")
            head = sense or [pins]
            why = f"{on} drives {'an inductor' if behind else 'something the tool did not recognise'}"
            if sense:
                why += f"; its supply comes through the sense resistor {pins[0].footprint}"
            if low:
                v = low[0]
                l = self.close(kind="buck-diode", what=what, pins=pins, path=[*head, sw, v["sw"], v["far"], *v["shunt"]], unsure=doubt,
                               reason=f"{why}, and {v['fp'].ref} leads to ground", **args)
                if v["diode"] and l.ring:
                    l.readings.append((f"{fp.ref} has its own low-side switch and {v['fp'].ref} only helps it", shortest_ring([[l.ring[0]], *head, gnd, [l.ring[-1]]])))
                    if not l.missing:  # the pins look the same either way; that a capacitor is missing holds for both
                        l.unsure.append(f"if {fp.ref} has its own low-side switch, the loop closes in the chip and not through {v['fp'].ref}")
            else:
                l = self.close(kind="buck", what=what, pins=pins, path=[*head, gnd], unsure=doubt, reason=f"{why}, and no separate diode or transistor leads to ground", **args)
            loops.append(l)
        return loops

    def inverting(self, fp, net, number, sw, supply, gnd, diodes, negative, doubt) -> list[Loop]:
        """The rectifier returns to the negative output: through a diode, or the chip's own ground pin."""
        ctx = self.ctx
        if diodes:
            neg, mid = diodes[0]["net"], [sw, diodes[0]["sw"], diodes[0]["far"]]
        elif negative:
            neg = sorted(negative)[0]
            mid = [[p for p in gnd if p.net == neg]]
        else:
            return self.skip(fp, "its inductor leads to ground, but no diode to a negative output was found")
        args = dict(owner=fp, kind="inverting", what=f"sw:{number}", pins=supply, switch=net, unsure=doubt,
                    reason=f"the inductor leads to ground and the current returns to {ctx.name(neg)}")
        ways = [self.close(path=[supply, *mid], returns={neg}, **args)]
        for c in self.usable(self.caps(fp.ref, mid[-1], ctx.ground_nets))[:6]:
            ways.append(self.close(path=[supply, *mid, c["plus"], c["minus"]], returns=set(ctx.ground_nets), skip=(c["cap"].ref,), **args))
        whole = [l for l in ways if not l.missing]
        return [min(whole, key=lambda l: _long(l.ring)) if whole else self.close(path=[supply, *mid], returns=set(ctx.ground_nets) | {neg}, **args)]

    def output_stage(self, fp: Footprint, nets) -> list[Loop]:
        """Class-D amplifiers and motor drivers. Each output pin takes the nearest group of supply pins and the
        nearest group of ground pins (or low-side sense pins); outputs that share both groups share the loop."""
        names = [_pin(p) for p in fp.pads]
        motor = any(map(_MOTOR_PIN.match, names)) and not any(map(_AMP_SUPPLY_PIN.match, names))
        supply, gnd = clusters(self.supply_pads(fp)), clusters(self.ground_pads(fp))
        if not supply:
            return self.skip(fp, "no power supply pin found on it")
        ends = [(g, []) for g in gnd]
        sense = {}
        for p in fp.pads:
            if p.net and _LOW_SENSE.match(_pin(p)) and p.net not in self.ctx.ground_nets and (r := self.low_ohm(p.net, self.ctx.ground_nets)):
                sense.setdefault(p.net, ([], r))[0].append(p)
        if sense:  # the low side returns through the sense resistor, not through the ground pins
            ends = list(sense.values())
        if not ends:
            return self.skip(fp, "no ground pin found on it")
        doubt = sorted({d for n in nets for d in n[2]})
        stages: dict[tuple, list[Pad]] = {}
        for g in clusters([p for p in fp.pads if p.net in {n[0] for n in nets}]):
            s = min(range(len(supply)), key=lambda i: _gap(supply[i], g))
            e = min(range(len(ends)), key=lambda i: _gap(ends[i][0], supply[s] if sense else g))
            stages.setdefault((s, e), []).extend(g)
        out = []
        for (s, e), pads in sorted(stages.items(), key=lambda kv: kv[0]):
            pins, (end, shunt) = supply[s], ends[e]
            outs = sorted({_pin(p) or p.number for p in pads})
            out.append(self.close(owner=fp, kind="motor" if motor else "class-d", what=f"stage:{pins[0].number}:{end[0].number}", pins=pins, path=[pins, end, *shunt],
                                  returns=self.grounds(fp), switch=min(pads, key=_order).net, unsure=doubt,
                                  reason=f"{', '.join(outs[:4])} {'switches' if len(outs) == 1 else 'switch'}, fed from {_pin(pins[0]) or pins[0].number}"
                                  + (f"; the low side returns through the sense resistor {shunt[0][0].footprint}" if shunt else "")))
        return out

    # -- separate transistors --

    def bridge_parts(self, net: str):
        """(high side, low side) where separate transistors join ``net`` to a supply and to ground."""
        v = [x for x in self.valves(net) if not x["diode"]]
        low = [x for x in v if x["net"] in self.ctx.ground_nets or x["shunt"]]
        high = [x for x in v if not any(x is y for y in low) and x["net"] in self.ctx.power_nets]
        return (high, low) if high and low else None

    def bridge(self, net: str) -> list[Loop]:
        ctx = self.ctx
        high, low = self.bridge_parts(net)
        doubt = [] if ctx.net_conf(net) >= 0.8 else ["it is not certain that this net switches"]
        h, l = min(product(high, low), key=lambda x: _gap(x[0]["sw"], x[1]["sw"]))
        if not any(p.pinfunction for p in h["fp"].pads):
            doubt.append("the transistors have no pin names in the file")
        notes = [f"{len(high)} high-side and {len(low)} low-side transistors share this node; the closest pair is shown"] if len(high) + len(low) > 2 else []
        why = f"{h['fp'].ref} joins {ctx.name(net)} to {ctx.name(h['net'])}, {l['fp'].ref} joins it to ground"
        args = dict(owner=h["fp"], kind="bridge", pins=h["far"], switch=net, unsure=doubt, notes=notes, share=True)
        number = min(h["sw"], key=_order).number
        path = [h["far"], h["sw"], l["sw"], l["far"]]
        out = [self.close(what=f"bridge:{number}", path=[*path, *l["shunt"]], returns=set(ctx.ground_nets), reason=why + (" through a current shunt" if l["shunt"] else ""), **args)]
        if l["shunt"]:
            straight = self.close(what=f"direct:{number}", path=path, returns={l["net"]}, reason=f"{why}; this capacitor goes straight to its source and leaves the shunt out", **args)
            out = [x for x in (*out, straight) if not x.missing] or out
        return out

    def bridges(self) -> list[Loop]:
        out = []
        for net in sorted(n for n, r in self.ctx.roles.items() if r.role == "switch_node" and n in self.by_net):
            out += self.bridge(net) if self.bridge_parts(net) else self.lone_transistor(net)
            left = [f for i in self.by_net[net] if (f := self.fps[i]) and self.kinds[i] == "Q" and not_fitted(f)]
            if left and not self.on(net, "Q") and self.on(net, "T", "L"):
                self.skip(left[0], f"it would switch {self.ctx.name(net)}, but it is marked as not fitted")
        return out

    def lone_transistor(self, net: str) -> list[Loop]:
        """One transistor and a diode around an inductor (a controller's boost or buck), or a flyback."""
        ctx = self.ctx
        v = self.valves(net)
        fets = [x for x in v if not x["diode"]]
        if not fets or any(self.chip_part(f) and net in {n[0] for n in self.switch_nets(f)} for f in self.on(net)):
            return []  # nothing here, or a chip switches it
        if self.on(net, "T"):
            l = self.flyback_primary(None, net, [])
            return [l] if l else []
        f, behind = fets[0], self.behind(net)
        fet, diodes = f["fp"], [x for x in v if x["diode"]]
        args = dict(owner=fet, returns=set(ctx.ground_nets), switch=net, what="fet:" + min(f["sw"], key=_order).number,
                    unsure=[] if any(p.pinfunction for p in fet.pads) else ["the transistor has no pin names in the file"])
        if f["net"] in ctx.ground_nets or f["shunt"]:
            up = [x for x in diodes if x["net"] not in ctx.ground_nets | behind]
            if up and behind and not behind & ctx.ground_nets:
                return [self.close(kind="boost", pins=up[0]["far"], path=[up[0]["far"], up[0]["sw"], f["sw"], f["far"], *f["shunt"]], need="output",
                                   reason=f"{fet.ref} pulls the inductor to ground and {up[0]['fp'].ref} leads on to {ctx.name(up[0]['net'])}", **args)]
        else:
            down = [x for x in diodes if x["net"] in ctx.ground_nets]
            if down and behind:
                return [self.close(kind="buck-diode", pins=f["far"], path=[f["far"], f["sw"], down[0]["sw"], down[0]["far"]],
                                   reason=f"{fet.ref} feeds the inductor and {down[0]['fp'].ref} leads to ground", **args)]
        return self.skip(fet, f"it switches {ctx.name(net)}, but the other half of the switch was not recognised")

    # -- flyback --

    def flyback_primary(self, chip: Footprint | None, net: str, doubt) -> Loop | None:
        ctx = self.ctx
        t = self.on(net, "T")[0]
        if chip is not None:
            owner, sw, back, shunt, returns = chip, [p for p in chip.pads if p.net == net], self.ground_pads(chip), [], self.grounds(chip)
        else:
            f = next((x for x in self.valves(net) if not x["diode"] and (x["net"] in ctx.ground_nets or x["shunt"])), None)
            if f is None:
                self.skip(t, "a transformer is switched here, but the switch to ground was not recognised")
                return None
            owner, sw, back, shunt = f["fp"], f["sw"], f["far"], f["shunt"]
            returns = {(shunt[-1] if shunt else back)[0].net}
        feeds = []
        for n in sorted({p.net for p in t.pads if p.net and p.net != net and p.net not in returns and ctx.role(p.net) != "switch_node"}):
            pads = [p for p in t.pads if p.net == n]
            if caps := self.caps(owner.ref, pads, returns):
                feeds.append((ctx.role(n) != "power", caps[0]["d"], n, pads))
        if not feeds or not back:
            self.skip(owner, f"it switches {t.ref}, but the winding's supply and input capacitor were not recognised")
            return None
        feed = min(feeds, key=lambda x: x[:3])[3]
        return self.close(owner=owner, kind="flyback-primary", what="flyback", pins=feed, path=[feed, [p for p in t.pads if p.net == net], sw, back, *shunt], returns=returns,
                          switch=net, reason=f"{owner.ref} switches a winding of {t.ref}", unsure=[*doubt, "which pins belong to one winding was read from the nets"])

    def flyback_secondaries(self, primary: Loop) -> list[Loop]:
        t = next((f for f in self.on(primary.switch, "T")), None)
        out, used = [], {p.net for p in primary.ring}
        for n in sorted({p.net for p in t.pads if p.net} - used - self.ctx.ground_nets) if t else ():
            back = [p for p in t.pads if p.net in self.ctx.ground_nets - used] or [p for p in t.pads if p.net in self.ctx.ground_nets]
            for d in self.on(n, "D"):
                far = [p for p in d.pads if p.net and p.net != n]
                if len({p.net for p in far}) == 1 and back and far[0].net not in used | self.ctx.ground_nets and not _CLAMP.search(d.value):
                    s = self.close(owner=d, kind="flyback-secondary", what="secondary", pins=far, path=[far, [p for p in d.pads if p.net == n], [p for p in t.pads if p.net == n], back],
                                   returns={p.net for p in back}, switch=n, need="output", reason=f"{d.ref} rectifies a winding of {t.ref}",
                                   unsure=["which pins belong to one winding was read from the nets"])
                    out += [s] if s.nearest or s.ring else []
        return out

    def all(self) -> list[Loop]:
        out = [l for i, fp in enumerate(self.fps) if self.ics[i] for l in self.chip(fp)]
        out += self.bridges()
        out += [s for l in out if l.kind == "flyback-primary" for s in self.flyback_secondaries(l)]
        uniq: dict[str, Loop] = {}
        for l in out:
            uniq.setdefault(l.id, l)
        return list(uniq.values())


def _is_output_pin(name: str) -> bool:
    return not (_SW_PIN.match(name) or _PH_PIN.match(name)) and bool(_BRIDGE_OUT_PIN.match(name) or _AMP_OUT_PIN.match(name) or _MOTOR_OUT_PIN.match(name))


def _gap(a: list[Pad], b: list[Pad]) -> float:
    return min(math.dist(p.center, q.center) for p in a for q in b)


# ---- shared with the decoupling check --------------------------------------------------------------------


def _own_ground(ctx: Context, fp) -> set[str]:
    """The nets a chip's ground pins sit on: not GND for, say, an inverting converter."""
    return {q.net for q in fp.pads if q.net and _GND_PIN.match(q.pinfunction or "")}


def _local_returns(ctx: Context, fp) -> set[str]:
    """The nets that can be a chip's return: grounds and its own ground net, on its side of any isolation."""
    own = _own_ground(ctx, fp)
    nets = ctx.ground_nets | own
    if ctx.isolation.status == "none" or not own:
        return nets
    return {n for n in nets if not ctx.split(own, {n})}


def _supply_pads(ctx: Context, fp) -> list:
    """An IC's supply pins: those named as one, else (no pin names on this board) all on a power net."""
    own = _own_ground(ctx, fp)
    pads = [p for p in fp.pads if p.net in ctx.power_nets and p.net not in own and p.net not in ctx.ground_nets
            and p.pintype not in ("power_out", "output")]
    if not any(p.pinfunction for p in fp.pads):
        return pads
    return [p for p in pads if (_SUPPLY_PIN.match(p.pinfunction or "") or p.pintype == "power_in") and not _CONTROL_PIN.match(p.pinfunction or "")]


# ---- measuring -------------------------------------------------------------------------------------------


def _plane_under(ctx: Context, region, layer: str) -> dict:
    """The nearest layer with one unbroken piece of ground or supply copper under SOLID_SHARE of the region;
    failing that, the layer that covers most of it: {"layer", "net", "share", "height"} (mm)."""
    cu = ctx.board.copper_layers
    i = cu.index(layer)
    step = -1 if i >= len(cu) / 2 else 1
    best = {"layer": None, "net": None, "share": 0.0, "height": None}
    x0, y0, x1, y1 = region.buffer(3).bounds
    height, j = 0.0, i + step
    while 0 <= j < len(cu):
        height += ctx.stackup.gaps.get(cu[j - step], {}).get(cu[j]) or 0.0
        for n in sorted(ctx.return_nets):
            whole = ctx.fill(cu[j], frozenset({n}))
            if whole.is_empty:
                continue
            g = fill_small_holes(shapely.clip_by_rect(whole, x0, y0, x1, y1))
            share = max((q.intersection(region).area for q in getattr(g, "geoms", [g])), default=0.0) / region.area
            if share > best["share"] + 1e-6:
                best = {"layer": cu[j], "net": n, "share": min(share, 1.0), "height": height}
        if best["share"] >= SOLID_SHARE:
            break
        j += step
    return best


def _joined_on_layer(ctx: Context, a: Pad, b: Pad) -> str | None:
    """The layer on which copper of their net joins two pads directly, without a via: one fill, or one run of tracks."""
    for layer in [l for l in a.layers if l in b.layers]:
        whole = ctx.fill(layer, frozenset({a.net}))
        if not whole.is_empty and any(g.distance(a.poly) < 0.01 and g.distance(b.poly) < 0.01 for g in getattr(whole, "geoms", [whole])):
            return layer
        near = Point(a.center).buffer(max(5.0, 2 * math.dist(a.center, b.center)))
        left = [(t.line, t.width / 2 + 0.01) for t in ctx.tracks_by_net.get(a.net, []) if t.layer == layer and t.line.intersects(near)]
        run = [a.poly]
        while run:
            touched = [i for i, t in enumerate(left) if any(t[0].distance(g) <= t[1] for g in run)]
            if any(left[i][0].distance(b.poly) <= left[i][1] for i in touched):
                return layer
            run = [left[i][0].buffer(left[i][1]) for i in touched]
            left = [t for i, t in enumerate(left) if i not in set(touched)]
    return None


def _return_vias(ctx: Context, ring: list[Pad]) -> dict:
    """How the ground end of the loop gets back: on one layer, or down to a plane and up again through vias."""
    pairs = [(a, b) for a, b in zip(ring, [*ring[1:], ring[0]]) if a.net == b.net and a.footprint != b.footprint and a.net in ctx.ground_nets]
    if not pairs:
        return {"on_layer": None, "vias": None}
    a, b = max(pairs, key=lambda ab: math.dist(ab[0].center, ab[1].center))
    vias = [Point(v.at) for v in ctx.vias_by_net.get(a.net, [])]

    def near(p):  # (vias at this pad, the way from the pad to its nearest via)
        if p.kind == "thru_hole":
            return MAX_PARALLEL_VIAS, 0.0
        d = [p.poly.distance(v) for v in vias]
        return sum(x <= VIA_NEAR_MM for x in d), min(d, default=0.0)

    (na, da), (nb, db) = near(a), near(b)
    return {"on_layer": _joined_on_layer(ctx, a, b), "vias": {_label(a): na, _label(b): nb}, "least": min(na, nb), "span": round(math.dist(a.center, b.center), 2),
            "to_via": round(da + db, 2)}


def measure(ctx: Context, loop: Loop) -> dict:
    """Numbers of a loop as it is placed. ``basis`` says what they are judged by: "height" (length and height
    over a solid plane), "area" (height unknown, or no solid plane) or "none"."""
    ring = loop.ring
    if not ring:
        loop.m = {"cap_mm": round(loop.nearest[0], 2) if loop.nearest else None, "basis": "none"}
        return loop.m
    pts = [p.center for p in ring]
    length, area = ring_length(pts), ring_area(pts)
    inside = sum(math.dist(a.center, b.center) for a, b in zip(ring, [*ring[1:], ring[0]]) if a.footprint == b.footprint)
    cap_mm = min((q.poly.distance(loop.pin.poly) for q in ring if loop.cap is not None and q.footprint == loop.cap.ref and q.net == loop.pin.net), default=None)
    if loop.missing and loop.nearest:
        cap_mm = loop.nearest[0]
    region = LineString([*pts, pts[0]]).buffer(PATH_HALF_MM, quad_segs=2)
    if len(set(pts)) > 2:
        region = unary_union([region, Polygon(pts).buffer(0)])
    sides = [p.layers[0] if len(p.layers) == 1 else None for p in ring]
    count = Counter(s for s in sides if s)
    layer = count.most_common(1)[0][0] if count else ctx.board.copper_layers[0]
    plane = _plane_under(ctx, region, layer)
    known, solid = not ctx.stackup.assumed, plane["share"] >= SOLID_SHARE
    filled = any(any(z.fills.values()) for z in ctx.board.zones if not z.keepout and z.net in ctx.return_nets)
    back = _return_vias(ctx, ring)
    hops = sum(1 for a, b in zip(sides, [*sides[1:], sides[0]]) if a and b and a != b)
    m = {"area": round(area, 2), "length": round(length, 2), "outside": round(length - inside, 2), "cap_mm": None if cap_mm is None else round(cap_mm, 2),
         "layer": layer, "sides": len(count), "plane": plane["layer"], "plane_net": plane["net"], "plane_share": round(plane["share"], 3), "plane_filled": filled,
         "height": round(plane["height"], 3) if known and plane["height"] else None, "return": back}
    if known and solid and plane["height"]:
        h = plane["height"]
        score = length * per_mm(h)
        if back["vias"] and back["on_layer"] is None and ctx.vias_by_net.get(loop.return_net):  # the return dives to the plane and comes up again
            score += 0.4 * h * math.log((max(back["span"], VIA_R_MM) + VIA_R_MM) / VIA_R_MM) / min(max(back["least"], 1), MAX_PARALLEL_VIAS)
            # out to the nearest vias on the surface; from there the plane carries it, so the straight leg between the pads falls away (derived)
            score += (back["to_via"] - min(back["span"], length)) * per_mm(h)
        # each change of side is one leg through the board; two legs make the pair the formula is for (rule card 1)
        score += hops / 2 * 0.4 * ctx.board.thickness * math.log((VIA_NEAR_MM + VIA_R_MM) / VIA_R_MM)
        m.update(basis="height", score=round(score if hops else min(score, without_plane(length, area)), 3))
    else:
        m.update(basis="area", score=None, why="the height to the plane is not known (the stackup is a default)" if not known else "no zone is filled yet" if not filled else
                 f"no single piece of plane covers {SOLID_SHARE:.0%} of the loop")
    loop.m = m
    return m


def _edge(ctx: Context, loop: Loop) -> float | None:
    """The switch net's edge time in ns, if somebody gave one; the built-in default is only a guess."""
    r = ctx.roles.get(loop.switch)
    e = r.edge_ns if r else None
    return e if e and e != DEFAULT_EDGE_NS["switch_node"] else None


def far_severity(d: float) -> float:
    """Severity from the capacitor's distance alone, which needs no stackup: 0 up to FAR_CAP_MM, rising to
    FAR_SEVERITY at LOCAL_CAP_MM and on towards 1 (own choice)."""
    if d <= FAR_CAP_MM:
        return 0.0
    if d <= LOCAL_CAP_MM:
        return FAR_SEVERITY * (d - FAR_CAP_MM) / (LOCAL_CAP_MM - FAR_CAP_MM)
    return FAR_SEVERITY + (1 - FAR_SEVERITY) * saturate(d - LOCAL_CAP_MM, 10.0)


def judge(ctx: Context, loop: Loop) -> dict:
    """{"severity", "metric", "value", "unit", "limit", "caps"}: what a finding reports, and why it is held
    down. Severity 0 means: nothing to report."""
    m = loop.m or measure(ctx, loop)
    edge, caps = _edge(ctx, loop), []
    cap_mm = min(99.0, m["cap_mm"]) if m["cap_mm"] is not None else 99.0 if loop.missing else 0.0
    need = loop.missing or ("output" if loop.kind in _OUTPUT_SIDE else "input")
    far = {"severity": far_severity(cap_mm), "metric": f"pin to {need} capacitor", "value": round(cap_mm, 1), "unit": "mm", "limit": LOCAL_CAP_MM if loop.missing else FAR_CAP_MM}
    if loop.kind == "bridge":  # a plain distance between known pads: silent up to LOCAL_CAP_MM, and no loop needs confirming for it
        far["limit"] = LOCAL_CAP_MM
        if cap_mm <= LOCAL_CAP_MM:
            far["severity"] = 0.0
    if loop.missing:
        out = far
    elif not loop.scored:
        out = {**far, "severity": far["severity"] if cap_mm > LOCAL_CAP_MM else 0.0}
    elif m["basis"] == "height":
        score = m["score"] * (min(1.0, EDGE_REF_NS / edge) if edge else 1.0)
        out = {"severity": min(1.0, max(0.0, (score - SCORE_LOW) / (SCORE_HIGH - SCORE_LOW))), "metric": "hot-loop length", "value": round(m["length"], 1), "unit": "mm",
               "limit": round(m["length"] * SCORE_LOW / score, 1) if score else None}
        if cap_mm > LOCAL_CAP_MM and far["severity"] > out["severity"]:
            out = far
    else:
        area = m.get("area", 0.0)
        sev = min(UNSURE_CAP, 0.35 + 0.65 * saturate(area - LOOP_AREA_WARN_MM2, LOOP_AREA_ERR_MM2 - LOOP_AREA_WARN_MM2)) if area > LOOP_AREA_WARN_MM2 else 0.0
        out = {"severity": sev, "metric": "hot-loop area", "value": round(area, 1), "unit": "mm²", "limit": LOOP_AREA_WARN_MM2}
        if far["severity"] > sev:
            out = far
        elif sev:
            caps.append(f"severity is held at {UNSURE_CAP:g} or less, because {m['why']}")
    if loop.ceramic_mm is not None and loop.scored and not loop.missing and out["severity"] < (slow := BULK_SEVERITY if _sure_bulk(loop.cap) else BULK_GUESS):
        out = {"severity": slow, "metric": f"pin to ceramic {need} capacitor", "value": min(99.0, loop.ceramic_mm), "unit": "mm", "limit": LOCAL_CAP_MM}
    held = out["severity"]
    plain = loop.kind == "bridge" and out["metric"].startswith("pin to")
    if held > UNSURE_CAP and loop.kind == "motor" and not edge:
        held = UNSURE_CAP
        caps.append(f"severity is held at {UNSURE_CAP:g}, because motor drivers often switch slowly and the edge time is not known")
    if held > UNSURE_CAP and not loop.certain and not plain:
        held = UNSURE_CAP
        caps.append(f"severity is held at {UNSURE_CAP:g} until you confirm this loop")
    return {**out, "severity": held, "caps": caps}


# ---- your word on it ---------------------------------------------------------------------------------------
#
# In the project's setup file:
#
#   "loops": {"schema": 1, "items": [
#     {"id": "3f0c...", "state": "corrected", "kind": "buck-diode", "owner": {"ref": "U16", "part": "<footprint uuid>"},
#      "switch": "/SW", "return_net": "GND", "missing": "", "note": "", "at": 1766412345.0,
#      "steps": [{"ref": "C126", "pin": "1", "net": "VDC", "part": "<footprint uuid>", "pad": "<pad uuid>"}, ...]}]}
#
# ``ctx.user_loops`` holds the items (``load_loops``); ``find_loops`` puts them in place of the proposals with the same id.


def load_loops(data) -> list[dict]:
    """The items of a setup file's ``loops`` section; what is malformed is left out, never guessed."""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("items"), list):
        return []

    def text(d, *keys):
        return isinstance(d, dict) and all(isinstance(d.get(k), str) for k in keys)

    return [it for it in data["items"] if text(it, "id", "state") and it["state"] in STATES[1:] and text(it.get("owner"), "ref") and isinstance(it.get("steps"), list)
            and it["steps"] and all(text(s, "ref", "pin", "net") for s in it["steps"])]


def dump_loops(items: list[dict]) -> dict:
    """The ``loops`` section for the setup file."""
    return {"schema": SCHEMA, "items": sorted(items, key=lambda i: i["id"])}


def _item(ctx: Context, loop: Loop, state: str, note: str = "") -> dict:
    f = Finder(ctx)

    def uid(ref):
        fp = f.part(ref)
        return fp.uuid if fp else ""

    return {"id": loop.id, "state": state, "kind": loop.kind, "owner": {"ref": loop.owner, "part": uid(loop.owner)}, "switch": loop.switch,
            "return_net": loop.return_net, "missing": loop.missing, "note": note[:500], "at": time.time(),
            "steps": [{"ref": p.footprint, "pin": p.number, "net": p.net, "part": uid(p.footprint), "pad": p.uuid} for p in ([loop.pin] if loop.missing or not loop.ring else loop.ring)]}


def resolve(ctx: Context, item: dict, finder: Finder | None = None) -> Loop:
    """A saved loop on the board as it is now. Parts are followed by their id in the file, then by name.
    What cannot be followed goes into ``look``; nothing is replaced silently."""
    f = finder or Finder(ctx)
    ids = {fp.uuid: fp for fp in f.fps if fp.uuid and f.uid[fp.uuid] == 1}
    look, found = [], []

    def part(d):
        return ids.get(d.get("part")) or f.part(d.get("ref", ""))

    for s in item["steps"]:
        fp = part(s)
        same = [p for p in fp.pads if p.number == s["pin"]] if fp else []
        pad = next((p for p in same if s.get("pad") and p.uuid == s["pad"]), None) or next((p for p in same if p.net == s["net"]), None) or (same or [None])[0]
        if fp is None:
            look.append(f"{s['ref']} is no longer on the board")
        elif pad is None:
            look.append(f"{fp.ref} no longer has a pin {s['pin']}")
        elif not_fitted(fp):
            look.append(f"{fp.ref} is now marked as not fitted")
        found.append((s, pad))
    # a net only got another name if the old name is gone and all the loop's pads on it are together on one other net
    now: dict[str, set[str]] = {}
    for s, p in found:
        if p is not None:
            now.setdefault(s["net"], set()).add(p.net)
    live = {p.net for fp in f.fps for p in fp.pads}
    names = {old: next(iter(new)) for old, new in now.items() if len(new) == 1 and "" not in new and old not in live}
    if len(set(names.values())) < len(names) or set(names.values()) & (now.keys() - names.keys()):
        names = {}  # two nets became one: that is a change, not a name
    for s, p in found:
        if p is not None and p.net != names.get(s["net"], s["net"]):
            look.append(f"{p.footprint}.{p.number} moved from {ctx.name(s['net'])} to {ctx.name(p.net) if p.net else 'no net'}")
    owner, pads = part(item["owner"]), [p for _, p in found if p is not None]
    missing = item.get("missing") or ""
    ring = pads if len(pads) == len(found) and not missing else []
    back = names.get(item.get("return_net", ""), item.get("return_net", ""))
    cap, pin = _cap_of(f, ring, back)
    slow = None
    if cap is not None and pin is not None and cap_type(cap) == "bulk":
        near = [c["d"] for c in f.caps(owner.ref if owner else "", [pin], {back}) if c["type"] != "bulk" and f.enough(c) and not c["serves"]]
        slow = None if near and min(near) <= LOCAL_CAP_MM else round(min(near, default=99.0), 1)
    pin = pin or (pads[0] if pads else next((p for p in owner.pads), None) if owner else None)
    return Loop(id=item["id"], owner=owner.ref if owner else item["owner"]["ref"], kind=item.get("kind") if item.get("kind") in KINDS else "drawn", ring=ring, pin=pin, cap=cap,
                reason={"confirmed": "confirmed by you", "corrected": "corrected by you", "drawn": "drawn by you", "rejected": "you said it is not a switching loop"}[item["state"]],
                notes=[f"your note: {item['note']}"] if item.get("note") else [], missing=missing, ceramic_mm=slow, state=item["state"], look=list(dict.fromkeys(look)), return_net=back,
                switch=names.get(item.get("switch", ""), item.get("switch", "")))


def _cap_of(finder: Finder, ring: list[Pad], return_net: str) -> tuple[Footprint | None, Pad | None]:
    """The capacitor that closes a ring to its return net, and the pad it serves: the ring's next one on its other side."""
    n, options = len(ring), []
    for i, p in enumerate(ring):
        q, fp = ring[(i + 1) % n], finder.part(p.footprint)
        if p.footprint == q.footprint and fp is not None and finder.kind(fp) == "C":
            for back, nb in ((q, ring[i - 1]), (p, ring[(i + 2) % n])):
                options.append((back.net != return_net, len(options), fp, nb))
    best = min(options, key=lambda o: o[:2]) if options else None
    return best[2:] if best else (None, None)


class LoopSet(dict):
    """{owner: [the loop as the other checks read it]}, with the ``Loop`` objects in ``loops``."""

    loops: list[Loop]
    skipped: list[dict]
    rejected: list[Loop]


def _plain(l: Loop) -> dict:
    d = {"topology": _TOPOLOGY.get(l.kind, l.kind), "pin": l.pin, "loop": l}
    if l.ring:
        d |= {"cap": l.cap, "ring": l.ring, "area": l.m["area"]}
    return d | ({"missing": l.missing, "nearest": l.nearest} if l.missing else {})


def _same_ring(a: list[Pad], b: list[Pad]) -> bool:
    return {(p.footprint, p.net) for p in a} == {(p.footprint, p.net) for p in b}


def find_loops(ctx: Context) -> LoopSet:
    """Every loop on the board, once per context: yours first, then the tool's proposals for the rest."""
    if ctx.hot_loops is not None:
        return ctx.hot_loops
    f = Finder(ctx)
    by_id = {l.id: l for l in (f.all() if ctx.ground_nets else [])}
    mine, rejected = [], []
    for item in getattr(ctx, "user_loops", None) or []:
        l, own = resolve(ctx, item, f), by_id.pop(item["id"], None)
        if l.state == "rejected":
            rejected.append(l)
            continue
        if own is not None and l.missing:
            l.nearest = own.nearest
            if not own.missing:  # you agreed that a capacitor was missing; there is one now
                l.ring, l.pin, l.cap, l.missing, l.return_net = own.ring, own.pin, own.cap, "", own.return_net
                l.look.append(f"{own.cap.ref} now closes this loop")
        elif own is not None and own.ring and l.ring and not _same_ring(own.ring, l.ring):
            l.tool_reads = [_label(p) for p in own.ring]
        if l.pin is not None:  # else nothing of it is left on the board
            mine.append(l)
        elif own is not None:
            by_id[own.id] = own
    out = LoopSet()
    out.loops, out.rejected = mine + list(by_id.values()), rejected
    for l in out.loops:
        measure(ctx, l)
        if l.ring and not l.missing and (l.m["cap_mm"] or 0) > FAR_CAP_MM:
            l.notes.append(f"no capacitor within {FAR_CAP_MM:g} mm of {_label(l.pin)}: the nearest, {l.cap.ref if l.cap else '?'}, is {l.m['cap_mm']:.1f} mm away, {l.m['length']:.0f} mm round")
        out.setdefault(l.owner, []).append(_plain(l))
    done = {l.owner for l in [*out.loops, *rejected]} | {p.footprint for l in out.loops for p in l.ring}
    out.skipped = [{"ref": r, "reason": why} for r, why in dict.fromkeys(f.skipped) if r not in done]
    ctx.not_checked += [{"check": "hot_loop", "ref": s["ref"], "reason": f"loop not known, pick it: {s['reason']}"} for s in out.skipped]
    ctx.hot_loops = out
    return out


def refresh(ctx: Context, items: list[dict]) -> dict:
    """``loop_view`` with these items in place of the ones the context had."""
    ctx.user_loops, ctx.hot_loops = items, None
    ctx.not_checked[:] = [n for n in ctx.not_checked if n.get("check") != "hot_loop"]
    return loop_view(ctx)


# ---- the API for the loop view ------------------------------------------------------------------------------


def get_loop(ctx: Context, loop: Loop | str) -> Loop:
    if isinstance(loop, Loop):
        return loop
    found = find_loops(ctx)
    l = next((l for l in [*found.loops, *found.rejected] if l.id == loop), None)
    if l is None:
        raise KeyError(f"there is no loop {loop!r} on this board")
    return l


def _refs(steps: list[Pad]) -> list[dict]:
    return [{"ref": p.footprint, "pin": p.number, "pad": p.uuid} for p in steps]


def _pad_out(p: Pad, finder: Finder) -> dict:
    fp = finder.part(p.footprint)
    return {"ref": p.footprint, "pin": p.number, "name": p.pinfunction or "", "net": p.net, "at": [r3(c) for c in p.center], "layer": p.layers[0], "pad": p.uuid,
            "value": fp.value if fp else "", "kind": finder.kind(fp) if fp else ""}


def to_dict(ctx: Context, loop: Loop, finder: Finder | None = None) -> dict:
    """A loop for the web view: mm and mm² only. The ranking score stays inside."""
    f = finder or Finder(ctx)
    j = judge(ctx, loop)
    return {
        "id": loop.id, "owner": loop.owner, "kind": loop.kind, "title": f"{loop.owner} {KINDS[loop.kind]}", "state": "needs_look" if loop.look else loop.state, "user_state": loop.state,
        "certain": loop.certain, "scored": loop.scored, "reason": loop.reason, "unsure": loop.unsure, "notes": loop.notes, "look": loop.look, "tool_reads": loop.tool_reads,
        "switch_net": loop.switch, "return_net": loop.return_net, "steps": [_pad_out(p, f) for p in loop.ring], "pin": _pad_out(loop.pin, f), "cap": loop.cap.ref if loop.cap else None,
        "larger_cap": loop.larger, "missing": loop.missing or None,
        "nearest": {"ref": loop.nearest[1].ref, "value": loop.nearest[1].value, "mm": round(loop.nearest[0], 1), "serves": loop.nearest[3]} if loop.nearest else None,
        "readings": [{"when": why, "steps": _refs(ring)} for why, ring in loop.readings], "measured": {k: v for k, v in loop.m.items() if k != "score"},
        "reported": {k: j[k] for k in ("metric", "value", "unit", "limit", "caps")} | {"over_limit": j["severity"] > 0} if loop.ring or loop.missing else None,
        "may_move": bool(loop.ring) and ctx.isolation.status == "none",
    }


def loop_view(ctx: Context) -> dict:
    """Every loop, good ones included: {"loops", "rejected", "not_known": [{"ref", "reason"}]}. Those that wait for you come first."""
    found, f = find_loops(ctx), Finder(ctx)
    order = {"needs_look": 0, "proposed": 1}
    rows = sorted((to_dict(ctx, l, f) for l in found.loops), key=lambda d: (order.get(d["state"], 2), d["certain"], d["owner"]))
    return {"loops": rows, "rejected": [{"id": l.id, "owner": l.owner, "kind": l.kind} for l in found.rejected], "not_known": found.skipped}


def _pads_for(finder: Finder, steps: list[dict]) -> list[list[Pad]]:
    """The pads each step can mean: one, or several with the same number (an exposed pad in pieces)."""
    out = []
    for s in steps:
        fp = finder.part(str(s.get("ref", "")))
        pads = [p for p in fp.pads if p.number == str(s.get("pin", ""))] if fp else []
        out.append([p for p in pads if s.get("pad") and p.uuid == s["pad"]] or pads)
    return out


def _check_steps(ctx: Context, steps: list[dict], return_net: str = "", whole: bool = True) -> tuple[list[dict], list[str], list[Pad]]:
    """(errors, warnings, the pads the steps mean; none if there are errors)."""
    f = Finder(ctx)
    slots = _pads_for(f, steps)
    errors, warnings, pads = [], [], []
    for i, (s, slot) in enumerate(zip(steps, slots)):
        ref = str(s.get("ref", ""))
        if not slot:
            errors.append({"step": i, "why": f"{ref} has no pin {s.get('pin')}" if f.part(ref) else f"there is no part {ref} on this board"})
    if not errors and slots:
        # of several pads with one number, those that join the neighbours, then the nearest
        for i, slot in enumerate(slots):
            nb = [q for j in (i - 1, (i + 1) % len(slots)) if j != i for q in slots[j] if q.footprint != slot[0].footprint]
            slots[i] = [p for p in slot if any(p.net == q.net for q in nb)] or slot
        pads = shortest_ring(slots)
    for i, p in enumerate(pads):
        if not p.net:
            errors.append({"step": i, "why": f"{_label(p)} is not connected"})
        elif any(p is q for q in pads[:i]):
            errors.append({"step": i, "why": f"{_label(p)} is in the loop twice"})
        elif not_fitted(f.part(p.footprint)):
            warnings.append(f"{p.footprint} is marked as not fitted")
    n = len(pads)
    for i in range(n if whole and n > 1 else n - 1):
        a, b = pads[i], pads[(i + 1) % n]
        if a.footprint == b.footprint or a.net == b.net:
            continue
        tie = next((t for t in ctx.bridges if a.net in t.nets and b.net in t.nets), None)
        errors.append({"step": (i + 1) % n, "why": f"{_label(a)} is on {ctx.name(a.net) or 'no net'} and {_label(b)} is on {ctx.name(b.net) or 'no net'}: they share no net and are not on one part"
                       + (f". {tie.ref} joins the two nets: add its pads between them" if tie else "")})
    if whole and pads and not errors:
        if n < 4:
            errors.append({"step": n - 1, "why": "a loop needs at least two parts and two pads on each"})
        for i, p in enumerate(pads):
            if n >= 4 and pads[i - 1].footprint != p.footprint != pads[(i + 1) % n].footprint:
                errors.append({"step": i, "why": f"the current enters {p.footprint} at {_label(p)} but does not leave it: add the pin where it leaves"})
        if return_net and return_net not in {p.net for p in pads}:
            errors.append({"step": 0, "why": f"no step is on the return net {ctx.name(return_net)}"})
        if not any(f.kind(f.part(p.footprint)) == "C" for p in pads):
            warnings.append("there is no capacitor in this loop")
        if ctx.split({p.net for p in pads}):
            warnings.append("this loop joins circuits that may be isolated from each other")
    return sorted(errors, key=lambda e: e["step"]), list(dict.fromkeys(warnings)), pads if not errors else []


def validate(ctx: Context, steps: list[dict], return_net: str = "", whole: bool = True) -> dict:
    """Is this list of {"ref", "pin"} a loop? {"ok", "errors": [{"step", "why"}], "warnings", "steps"}.

    ``step`` counts from 0; where two neighbours do not join it is the later one (0 for the closing step).
    ``whole`` False checks a list that is still being picked: it need not close yet."""
    errors, warnings, pads = _check_steps(ctx, steps, return_net, whole)
    f = Finder(ctx)
    return {"ok": not errors and bool(pads), "errors": errors, "warnings": warnings, "steps": [_pad_out(p, f) for p in pads]}


def alternatives(ctx: Context, loop: Loop | str, limit: int = 3) -> list[dict]:
    """For each part of the loop in current order, what could take its place, likeliest first:
    [{"ref", "steps": [index, ...], "options": [{"ref", "pin"?, "value", "mm", "why", "warning"}]}].

    ``mm`` is the distance to the pad the part serves (or, for a pin, to the pin it replaces). A capacitor that
    serves another chip comes last and says so. Other ways to read the whole loop are in ``to_dict``'s "readings"."""
    loop, f, out = get_loop(ctx, loop), Finder(ctx), []
    if not loop.ring:
        owner = f.part(loop.owner)
        return [{"ref": None, "steps": [], "options": _cap_options(f.caps(loop.owner, [loop.pin], f.grounds(owner)), limit)}] if owner else []
    for ref in dict.fromkeys(p.footprint for p in loop.ring):
        idx = [i for i, p in enumerate(loop.ring) if p.footprint == ref]
        nets = {loop.ring[i].net for i in idx}
        fp, prev = f.part(ref), loop.ring[idx[0] - 1]
        kind, opts = f.kind(fp), []
        if kind == "C" and len(nets) == 2:
            pin = loop.pin if loop.pin.net in nets else prev
            opts = _cap_options(f.caps(loop.owner, [pin], nets - {pin.net}, skip=(ref,)), limit)
        elif kind in ("D", "Q", "R", "L"):
            found = [o for o in f.on(loop.ring[idx[0]].net, kind) if o.ref != ref and nets <= {p.net for p in o.pads}]
            opts = sorted(({"ref": o.ref, "value": o.value, "mm": round(min(p.poly.distance(prev.poly) for p in o.pads if p.net in nets), 1), "why": "joins the same nets", "warning": ""}
                           for o in found), key=lambda o: o["mm"])[:limit]
        else:  # a chip: its other pins on the same nets
            for i in idx:
                here = loop.ring[i]
                pins: dict[str, float] = {}
                for p in fp.pads:
                    if p.net == here.net and p.number != here.number:
                        pins[p.number] = min(pins.get(p.number, math.inf), math.dist(p.center, here.center))
                opts += [{"ref": ref, "pin": n, "step": i, "value": next(p.pinfunction or "" for p in fp.pads if p.number == n), "mm": round(d, 1), "why": "same net on the same part", "warning": ""}
                         for n, d in sorted(pins.items(), key=lambda kv: kv[1])[:limit]]
        out.append({"ref": ref, "steps": idx, "options": opts})
    return out


def _cap_options(caps: list[dict], limit: int) -> list[dict]:
    def row(c):
        warn = [f"sits closer to {c['serves']}, which it probably serves"] if c["serves"] else []
        warn += [] if Finder.enough(c) else ["too small to carry the edge"]
        return {"ref": c["cap"].ref, "value": c["cap"].value, "mm": round(c["d"], 1), "why": {"bulk": "electrolytic or tantalum", "ceramic": "ceramic"}.get(c["type"], "type unknown"), "warning": "; ".join(warn)}

    return [row(c) for c in sorted(caps, key=lambda c: (c["serves"] is not None, c["type"] == "bulk", not Finder.enough(c), c["d"]))[:limit]]


def swapped(ctx: Context, loop: Loop | str, old: str, new: str) -> list[dict]:
    """The steps with part ``old`` replaced by ``new`` ("the capacitor is C12, not C7"): the pads of ``new``
    on the same nets. ValueError if it does not fit."""
    loop, f = get_loop(ctx, loop), Finder(ctx)
    fp = f.part(new)
    if fp is None:
        raise ValueError(f"there is no part {new} on this board")
    if old not in {p.footprint for p in loop.ring}:
        raise ValueError(f"{old} is not in this loop")
    slots = [[q for q in fp.pads if q.net == p.net] if p.footprint == old else [p] for p in loop.ring]
    wrong = dict.fromkeys(ctx.name(p.net) for p, s in zip(loop.ring, slots) if not s)
    if wrong:
        raise ValueError(f"{new} has no pad on {' or '.join(wrong)}, where {old} connects")
    return _refs(shortest_ring(slots))


def _put(items: list[dict], item: dict) -> list[dict]:
    return [i for i in items if i["id"] != item["id"]] + [item]


def _checked_ring(ctx: Context, steps: list[dict], return_net: str) -> list[Pad]:
    errors, _, pads = _check_steps(ctx, steps, return_net)
    if errors or not pads:
        e = errors[0] if errors else {"step": 0, "why": "no steps were given"}
        raise ValueError(f"step {e['step'] + 1}: {e['why']}")
    return pads


def confirm(ctx: Context, items: list[dict], loop_id: str, note: str = "") -> list[dict]:
    """Your yes to a proposal, or to a loop that needed another look, as the board is now. Returns the new items."""
    l = get_loop(ctx, loop_id)
    if not l.ring and not l.missing:
        raise ValueError(f"this loop cannot be confirmed as it is: {'; '.join(l.look)}. Correct it instead")
    if not l.missing:
        _checked_ring(ctx, _refs(l.ring), l.return_net)
    return _put(items, _item(ctx, l, l.state if l.state in ("corrected", "drawn") else "confirmed", note))


def _return_of(ctx: Context, steps: list[dict]) -> str:
    nets = [slot[0].net for slot in _pads_for(Finder(ctx), steps) if slot]
    return next((n for n in reversed(nets) if n in ctx.ground_nets), nets[-1] if nets else "")


def _built(ctx: Context, base: Loop, ring: list[Pad], return_net: str) -> Loop:
    cap, pin = _cap_of(Finder(ctx), ring, return_net)
    return replace(base, ring=ring, cap=cap, pin=pin or ring[0], return_net=return_net, missing="", nearest=None, ceramic_mm=None, larger=None, readings=[], unsure=[], notes=[], look=[], tool_reads=[], m={})


def correct(ctx: Context, items: list[dict], loop_id: str, steps: list[dict], return_net: str = "", note: str = "") -> list[dict]:
    """The loop as you say it runs, under the same id. ValueError names the step that breaks it."""
    l = get_loop(ctx, loop_id)
    return_net = return_net or _return_of(ctx, steps)
    ring = _checked_ring(ctx, steps, return_net)
    if l.kind == "buck-diode" and not {Finder(ctx).kind(Finder(ctx).part(p.footprint)) for p in ring} & {"D", "Q"}:
        l = replace(l, kind="buck")
    return _put(items, _item(ctx, _built(ctx, l, ring, return_net), "drawn" if l.state == "drawn" else "corrected", note))


def draw(ctx: Context, items: list[dict], steps: list[dict], return_net: str = "", note: str = "") -> tuple[list[dict], str]:
    """A loop the tool never found, picked pad by pad: (the new items, its id)."""
    return_net = return_net or _return_of(ctx, steps)
    ring = _checked_ring(ctx, steps, return_net)
    f = Finder(ctx)
    refs = list(dict.fromkeys(p.footprint for p in ring))
    owner = next((r for r in refs if f.chip_part(f.part(r))), None) or next((r for r in refs if f.kind(f.part(r)) == "Q"), refs[0])
    lid = f.ident(f.part(owner), "drawn:" + ",".join(sorted(f"{f.part(p.footprint).uuid or p.footprint}.{p.number}" for p in ring)))
    l = Loop(id=lid, owner=owner, kind="drawn", ring=ring, pin=ring[0], switch=next((p.net for p in ring if ctx.role(p.net) == "switch_node"), ""))
    return _put(items, _item(ctx, _built(ctx, l, ring, return_net), "drawn", note)), lid


def reject(ctx: Context, items: list[dict], loop_id: str, note: str = "") -> list[dict]:
    """"This is not a switching loop": it is not proposed again. A loop you drew is simply removed."""
    l = get_loop(ctx, loop_id)
    return forget(items, loop_id) if l.state == "drawn" else _put(items, _item(ctx, l, "rejected", note))


def forget(items: list[dict], loop_id: str) -> list[dict]:
    """Take your word back: the tool's proposal, if it has one, returns."""
    return [i for i in items if i["id"] != loop_id]


def _placed(ctx: Context, loop: Loop, at: dict[str, Footprint]) -> tuple[Loop, Finder]:
    """The loop with the parts of ``at`` in their new places."""
    f = Finder(ctx, at)

    def now(p: Pad) -> Pad:
        i = next((i for i, q in enumerate(ctx.board.footprints[f.refs[p.footprint]].pads) if q is p), None) if p.footprint in at else None
        return p if i is None else at[p.footprint].pads[i]

    new = None
    if loop.state == "proposed":
        owner = f.part(loop.owner)
        again = f.chip(owner) if f.chip_part(owner) else f.bridge(loop.switch) if loop.kind == "bridge" else []
        new = next((l for l in again if l.id == loop.id), None)
    if new is None:
        new = replace(loop, ring=[now(p) for p in loop.ring], pin=now(loop.pin), m={})
    measure(ctx, new)
    return new, f


def recompute(ctx: Context, loop: Loop | str, moves: list[dict]) -> dict:
    """The loop with parts moved: ``moves`` = [{"ref", "dx", "dy", "turn"}] (mm, y down; degrees counter-clockwise).
    Writes nothing and changes nothing in ``ctx``. A proposal is recognised anew, so another capacitor may take over; a
    loop of yours keeps its parts. ``overlaps`` lists the parts whose boxes the moved ones touch."""
    loop = get_loop(ctx, loop)
    at: dict[str, Footprint] = {}
    base = Finder(ctx)
    for mv in moves:
        fp = at.get(mv["ref"]) or base.part(mv["ref"])
        if fp is None:
            raise ValueError(f"there is no part {mv['ref']} on this board")
        at[mv["ref"]] = moved(fp, float(mv.get("dx", 0)), float(mv.get("dy", 0)), float(mv.get("turn", 0)))
    new, f = _placed(ctx, loop, at)
    return {**to_dict(ctx, new, f), "overlaps": sorted({o for r in at for o in _overlaps(f, at[r])})}


# ---- where a part would do better ------------------------------------------------------------------------------


def _box(fp: Footprint):
    return fp.bbox or (unary_union([p.poly for p in fp.pads]).bounds if fp.pads else (*fp.at, *fp.at))


def _both_sides(fp: Footprint) -> bool:
    return bool(fp.holes) or any(p.kind == "thru_hole" for p in fp.pads)


def _in_the_way(finder: Finder, fp: Footprint) -> list[Footprint]:
    """The parts that cannot share a place with ``fp``: those on its side, and those that go through the board."""
    through = _both_sides(fp)
    return [o for o in finder.fps if o.ref != fp.ref and (o.pads or o.holes) and (o.side == fp.side or through or _both_sides(o))]


def _hits(box, others: np.ndarray, dx=0.0, dy=0.0, tol: float = 0.01) -> np.ndarray:
    """[place, other]: does ``box`` moved by (dx, dy) overlap each of the boxes ``others`` (n x 4)?"""
    dx, dy, o = np.atleast_1d(dx)[:, None], np.atleast_1d(dy)[:, None], others.reshape(-1, 4)
    return ((np.minimum(box[2] + dx, o[:, 2]) - np.maximum(box[0] + dx, o[:, 0]) > tol)
            & (np.minimum(box[3] + dy, o[:, 3]) - np.maximum(box[1] + dy, o[:, 1]) > tol))


def _overlaps(finder: Finder, fp: Footprint) -> list[str]:
    others = _in_the_way(finder, fp)
    hit = _hits(_box(fp), np.array([_box(o) for o in others], float))[0]
    return [o.ref for o, h in zip(others, hit) if h]


def _movable(finder: Finder, loop: Loop, others: list[Loop]) -> tuple[list[Footprint], str]:
    """The parts of a loop that may be moved for it, and why its capacitor may not be."""
    out, why = [], ""
    shared = {p.footprint: l.owner for l in others if l.id != loop.id for p in l.ring}
    for ref in dict.fromkeys(p.footprint for p in loop.ring):
        fp = finder.part(ref)
        if finder.kind(fp) == "C":
            net = loop.pin.net
            mine = min((q.poly.distance(loop.pin.poly) for q in fp.pads if q.net == net), default=math.inf)
            if who := finder.serves(fp, net, mine, loop.owner) or shared.get(ref):
                why = f"{ref} also serves {who}, so leave it where it is"
            else:
                out.append(fp)
        elif finder.kind(fp) == "D" and ref not in shared:
            out.append(fp)
    return out, why


def better_place(ctx: Context, loop: Loop, others: list[Loop]) -> tuple[dict | None, str]:
    """({"ref", "dx", "dy", "turn", "before", "after", "metric", "unit", "clears"}, why there is none).

    The smallest move of one part that comes within 5 % of the shortest loop its free places allow. Free: no other
    part's box, inside the outline, and no pad on a via of another net. Traces are not looked at: they have to be redrawn."""
    if ctx.isolation.status != "none":
        return None, "circuits on this board may be isolated from each other"
    if loop.missing or not loop.ring or judge(ctx, loop)["metric"].startswith("pin to ceramic"):
        return None, "there is no capacitor to move"
    f = Finder(ctx)
    parts, why = _movable(f, loop, others)
    now, ring, n = judge(ctx, loop), loop.ring, len(loop.ring)
    vias = [(v.net, Point(v.at).buffer(v.size / 2 + 0.2, quad_segs=2)) for v in ctx.board.vias]
    tree = shapely.STRtree([g for _, g in vias])
    inner = ctx.board.outline.buffer(-0.3) if ctx.board.outline is not None else None
    k = int(MOVE_REACH_MM / MOVE_STEP_MM)
    gx, gy = (g.ravel() * MOVE_STEP_MM for g in np.meshgrid(np.arange(-k, k + 1), np.arange(-k, k + 1)))
    key = {"hot-loop area": "area", "hot-loop length": "length"}.get(now["metric"], "cap_mm")
    best = None
    for fp in parts:
        i = next((i for i in range(n) if ring[i].footprint == ring[(i + 1) % n].footprint == fp.ref), None)
        if i is None:
            continue
        ia, ib = (next(x for x, q in enumerate(fp.pads) if q is p) for p in (ring[i], ring[(i + 1) % n]))
        before, after = np.array(ring[i - 1].center), np.array(ring[(i + 2) % n].center)
        others_box, rows, turned = np.array([_box(o) for o in _in_the_way(f, fp)], float), [], {}
        for turn in (0, 90, 180, 270):
            t = turned[turn] = moved(fp, 0, 0, turn)
            pa, pb = np.array(t.pads[ia].center), np.array(t.pads[ib].center)
            aim = (before + after) / 2 - (pa + pb) / 2
            dx, dy = np.round(aim[0] + gx, 1), np.round(aim[1] + gy, 1)
            d = np.hypot(pa[0] + dx - before[0], pa[1] + dy - before[1]) + np.hypot(pb[0] + dx - after[0], pb[1] + dy - after[1])
            free = ~_hits(_box(t), others_box, dx, dy).any(axis=1)
            rows += [(float(d[q]), turn, float(dx[q]), float(dy[q])) for q in np.flatnonzero(free)]
        rows.sort(key=lambda r: (r[0], r[1]))
        was = math.dist(before, ring[i].center) + math.dist(ring[(i + 1) % n].center, after)
        first, legal = None, []
        for d, turn, dx, dy in rows:
            if d > was - 0.1 or first is not None and d > first + 0.05 * loop.m["length"]:
                break
            t = turned[turn]
            x0, y0, x1, y1 = _box(t)
            if inner is not None and not inner.contains(shapely.box(x0 + dx, y0 + dy, x1 + dx, y1 + dy)):
                continue
            if any(vias[q][0] != p.net for p in t.pads for q in tree.query(shapely.affinity.translate(p.poly, dx, dy), predicate="intersects")):
                continue
            first = d if first is None else first
            legal.append((round(math.hypot(dx, dy), 3) + (0.5 if turn else 0.0), turn, dx, dy))  # own choice: a turn is worth half a mm
        for _, turn, dx, dy in sorted(legal)[:5]:
            new, _ = _placed(ctx, loop, {fp.ref: moved(fp, dx, dy, turn)})
            j, value = judge(ctx, new), new.m.get(key)
            if value is None or new.missing or fp.ref not in {p.footprint for p in new.ring} or new.m["length"] > loop.m["length"] or now["value"] - value < max(0.1, (0.05 if j["severity"] == 0 else MOVE_GAIN) * now["value"]):
                continue
            row = {"ref": fp.ref, "dx": round(dx, 1) + 0.0, "dy": round(dy, 1) + 0.0, "turn": turn, "before": now["value"], "after": round(value, 1), "metric": now["metric"], "unit": now["unit"],
                   "clears": j["severity"] == 0}
            if best is None or (not row["clears"], row["after"]) < (not best["clears"], best["after"]):
                best = row
            break
    return best, "" if best else why or f"no free place was found that shortens it by {MOVE_GAIN:.0%}"


def describe_move(mv: dict) -> str:
    bits = [f"{abs(mv[k]):g} mm {pos if mv[k] > 0 else neg}" for k, pos, neg in (("dx", "right", "left"), ("dy", "down", "up")) if mv[k]]
    turn = {90: "turn it 90° counter-clockwise", 180: "turn it by 180°", 270: "turn it 90° clockwise"}.get(mv["turn"], "")
    if not bits:
        return turn.replace("turn it", f"Turn {mv['ref']}")
    return f"Move {mv['ref']} {' and '.join(bits)}" + (f" and {turn}" if turn else "")


# ---- the check ----------------------------------------------------------------------------------------------------


def _ask(loop: Loop) -> str:
    if loop.look:
        return f" You confirmed this loop, but it needs another look: {'; '.join(loop.look)}."
    if loop.yours:
        return ""
    return " This loop is the tool's reading" + (f", and it is not sure: {'; '.join(loop.unsure)}" if loop.unsure else "") + ". Please confirm or correct it."


def _finding(ctx: Context, loop: Loop, mine: list[Loop], everything: list[Loop]) -> Finding:
    j, m, name, pin = judge(ctx, loop), loop.m, loop.owner, loop.pin
    conf = 1.0 if loop.yours else min(ctx.net_conf(loop.switch) if loop.switch else 0.7, 0.9)
    what, distance = _label(pin), j["metric"].startswith("pin to")
    # the main list's group: a capacitor missing or too far from a known pad; a loop you confirmed; the tool's own reading
    group = "capacitor" if distance and j["value"] > LOCAL_CAP_MM else "confirmed" if loop.yours else "estimate"
    extra = {"loop": group, "loop_id": loop.id, "loop_state": "needs_look" if loop.look else loop.state}
    base = dict(check="hot_loop", key=name, metric_name=j["metric"], metric_value=j["value"], metric_unit=j["unit"], threshold=j["limit"], severity=j["severity"], confidence=conf,
                fix_kind="suggest", aggressor=1.0, extra=extra)
    unsure = "" if loop.certain else " (to be confirmed)"
    if loop.missing:
        near, phases = loop.nearest, [l for l in mine if l.missing and l.kind == "bridge" and l.pin.net == pin.net]
        many = len(phases) > 1
        refs = list(dict.fromkeys(l.owner for l in phases)) if many else [name]
        base["key"] = refs[0]
        if near is None:
            far = f"none of {MIN_CAP_F * 1e9:g} nF or more on {ctx.name(pin.net)} leads to its ground"
        else:
            far = f"the nearest one, {near[1].ref} ({_value(near[1])}), is {near[0]:.0f} mm away" + (f" and serves {near[3]}" if near[3] else "")
            if cap_type(near[1]) == "bulk":
                far += ". It is an electrolytic or tantalum capacitor, which is too slow for the edges"
        shapes = []
        for l in phases if many else [loop]:
            shapes += poly_shapes(l.pin.poly, l.pin.layers[0], "problem") + [Shape("circle", None, [r3(q) for q in l.pin.center], "fix", width=3.0)]
            if l.nearest:
                shapes.append(Shape("line", None, [[r3(q) for q in l.pin.center], [r3(q) for q in l.nearest[2].center]], "measure", 0.1, text=f"{l.nearest[0]:.1f} mm"))
        need = "an output" if loop.missing == "output" else "an input"
        fix = (f"{ctx.barrier_note()}." if ctx.isolation.status != "none" and ctx.barrier(pin.net).intersects(pin.poly) else
               "Confirm this loop first; then add the capacitor." if not loop.certain and loop.kind != "bridge" else
               f"Add {need} capacitor right at {what}{' and at each of the others' if many else ''}, on the same side as {pin.footprint}, with its other pad next to "
               + ("the low side's ground" if loop.kind == "bridge" else f"{name}'s ground") + ". Leave the capacitors that serve other chips where they are.")
        return Finding(
            title=f"{', '.join(refs)} {'switch' if many else 'switches'} with no {loop.missing} capacitor nearby" + ("" if loop.kind == "bridge" else unsure),
            explanation=(f"{name} draws its switched current at {what} ({ctx.name(pin.net)}) and has no capacitor of {MIN_CAP_F * 1e9:g} nF or more there within {LOCAL_CAP_MM:g} mm: {far}. "
                         "The switched current then flows through the supply copper across the board, and that large loop radiates." + ("" if loop.kind == "bridge" else _ask(loop))),
            nets=[pin.net], refs=refs + ([] if pin.footprint in refs else [pin.footprint]), layers=pin.layers[:1], item_uuids=[l.pin.uuid for l in (phases if many else [loop]) if l.pin.uuid],
            shapes=shapes, fix=fix,
            assumptions=[*j["caps"], f"{LOCAL_CAP_MM:g} mm and {MIN_CAP_F * 1e9:g} nF are our own choice, not cited limits", "a ceramic capacitor closer to another chip's pin on the same net is counted as that chip's"], **base)
    ring, cap = loop.ring, loop.cap
    shapes = []
    for l in mine:
        if l.ring and not l.missing:
            poly = Polygon([p.center for p in l.ring])
            shapes += poly_shapes(poly if poly.is_valid else poly.convex_hull, None, "problem" if l is loop else "context")
            if l.cap:
                shapes.append(Shape("label", None, [r3(c) for c in l.cap.at], "measure", text=f"{l.cap.ref}: {l.m['length']:.0f} mm round"))
    for p in ring:
        shapes += poly_shapes(p.poly, p.layers[0], "problem")
    refs = list(dict.fromkeys([name, *([cap.ref] if cap else []), *(p.footprint for p in ring)]))
    path = " to ".join(dict.fromkeys(map(_label, ring)))
    if m["basis"] == "height":
        plane = f" It lies {m['height']:.2g} mm from the {ctx.name(m['plane_net'])} plane on {m['plane']}" + (f"; at that height a loop of this shape is reported from {j['limit']:.0f} mm." if not distance else ".")
    else:
        plane = f" It is judged by {'the distance of its capacitor' if distance else 'its area'} alone, because {m['why']}" + (
            f" (the largest covers {m['plane_share']:.0%})" if m["plane_filled"] and m["plane_share"] < SOLID_SHARE and not ctx.stackup.assumed else "") + "."
    ret = m["return"]
    if ret["vias"] and ret["on_layer"] is None:
        few = min(ret["vias"], key=ret["vias"].get)
        k = ret["vias"][few]
        plane += f" Its ground ends are not joined on one layer, and {few} has {'no via' if not k else f'{k} via' + 's' * (k > 1)} within {VIA_NEAR_MM:g} mm."
    slow = j["metric"].startswith("pin to ceramic")
    if slow:
        need = j["metric"].split()[3]
        other = f"The nearest ceramic one is {j['value']:g} mm away" if j["value"] < 99 else f"There is no ceramic one on {ctx.name(pin.net)} for it"
        return Finding(
            title=f"{name} has only an electrolytic {need} capacitor nearby",
            explanation=(f"{name} draws its switched current at {what} ({ctx.name(pin.net)}), and {cap.ref} ({_value(cap)}), an electrolytic or tantalum capacitor, is the only one of "
                         f"{MIN_CAP_F * 1e9:g} nF or more within {LOCAL_CAP_MM:g} mm. {other}. An electrolytic is too slow for the switching edges, so their current looks for a longer way.{_ask(loop)}"),
            nets=[pin.net], refs=[name, cap.ref], layers=pin.layers[:1], item_uuids=[p.uuid for p in ring if p.uuid], shapes=shapes,
            fix=f"{ctx.barrier_note()}." if ctx.isolation.status != "none" else f"Add a ceramic {need} capacitor right at {what}, and keep {cap.ref}.",
            assumptions=[*j["caps"], "electrolytic and tantalum capacitors are recognised by their footprint and value"
                         if _sure_bulk(cap) else f"the type of {cap.ref} is unknown and was guessed from its round leaded body: please confirm it", f"{LOCAL_CAP_MM:g} mm and {MIN_CAP_F * 1e9:g} nF are our own choice, not cited limits"], **base)
    title = (f"{name}'s {j['metric'].split()[2]} capacitor {cap.ref} is {m['cap_mm']:.1f} mm from {what}" if distance else
             f"{name} switching loop is {m['length']:.0f} mm long, {m['height']:.2g} mm above its plane" if j["metric"] == "hot-loop length" else f"{name} switching loop encloses about {m['area']:.0f} mm²")
    fixed = not distance and m["outside"] < PARTS_SHARE * m["length"]
    if fixed and not loop.yours:
        extra["loop"] = "note"
    parts = f" Only {m['outside']:.0f} mm of it lie outside the parts, so its size is mostly set by the parts." if fixed else ""
    move, why = better_place(ctx, loop, everything) if loop.certain else (None, "")
    if not loop.certain:
        fix = "Confirm or correct this loop first. No change is proposed for a loop the tool is not sure about."
    elif move:
        extra["move"] = move
        label = {"hot-loop length": "loop length", "hot-loop area": "loop area"}.get(move["metric"], f"distance from {what} to {cap.ref if cap else 'its capacitor'}")
        fix = f"{describe_move(move)}: {label} {move['before']:g} → {move['after']:g} {move['unit']}. That place is free of other parts; the traces there have to be redrawn."
        fix += "" if move["clears"] or not j["limit"] else f" It helps, but stays above the limit of {j['limit']:g} {j['unit']}."
    elif ctx.isolation.status != "none":
        fix = f"{ctx.barrier_note()}."
    elif "also serves" in why:
        fix = f"Add {'an output' if loop.kind in _OUTPUT_SIDE else 'an input'} capacitor right at {what}: {why}."
    else:
        fix = f"Bring {' and '.join(refs[1:])} closer to {name}, so that the path {path} is as short as it can be. No single move is offered: {why}."
    assumptions = [*loop.notes, *j["caps"], f"drawn through pad centres ({KINDS[loop.kind]}); trace routing is not followed"]
    assumptions.append(f"{LOOP_AREA_WARN_MM2:.0f} and {LOOP_AREA_ERR_MM2:.0f} mm² are project defaults, not physics" if j["unit"] == "mm²" else
                       f"{j['limit']:g} mm is a project default, not physics" if distance else "the limit is our own choice: it ranks loops and predicts nothing")
    if m["sides"] > 1:
        assumptions.append("its parts are on both sides of the board; the real loop also runs through vias and the board thickness")
    return Finding(
        title=title + unsure,
        explanation=(f"The current that {name} switches on and off runs {path} and back, around about {m['area']:.0f} mm² and {m['length']:.0f} mm long.{plane} "
                     f"The longer this loop and the higher above its plane, the more strongly it radiates.{parts}{_ask(loop)}"),
        nets=sorted({p.net for p in ring}), refs=refs, layers=sorted({p.layers[0] for p in ring}), item_uuids=[p.uuid for p in ring if p.uuid], shapes=shapes, fix=fix, assumptions=assumptions, **base)


def _natural(ref: str) -> list:
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", ref)]


def _reported(ctx: Context) -> list[tuple[Loop, list[Loop]]]:
    """[(the worst loop, all loops of its group)] for what is over a limit: one entry per part, but bridges on
    one supply that all lack its capacitor share one."""
    groups: dict[str, list[Loop]] = {}
    lead: dict[str, str] = {}
    for l in find_loops(ctx).loops:
        if l.ring or l.missing:  # else a part of a loop of yours is gone: the loop view says so
            who = lead.setdefault(l.pin.net, l.owner) if l.missing and l.kind == "bridge" else l.owner
            groups.setdefault(who, []).append(l)
    worst = [(max(mine, key=lambda l: judge(ctx, l)["severity"]), mine) for mine in groups.values()]
    return [(l, sorted(mine, key=lambda l: _natural(l.owner))) for l, mine in worst if judge(ctx, l)["severity"] > 0]


def asks_for_cap(ctx: Context) -> set[tuple[str, str]]:
    """{(part, net)}: the supply pins whose capacitor this check already reports as missing or far away."""
    return {(l.pin.footprint, l.pin.net) for l, _ in _reported(ctx) if judge(ctx, l)["metric"].startswith("pin to")}


def check_hot_loop(ctx: Context) -> list[Finding]:
    everything = find_loops(ctx).loops
    return [_finding(ctx, worst, mine, everything) for worst, mine in _reported(ctx)]
