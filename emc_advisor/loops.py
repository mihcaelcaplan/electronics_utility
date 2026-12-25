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

- a chip with power supply, power ground and output but no switch pin: its inductor is inside, and the loop is that
  of its input capacitor; always a question to the user

A switch pin is known by its name or by what it drives: an inductor or a winding that leads to a net with a
capacitor, from a net without one, must be switched (derived).

A part gets its role only on what the board shows. A net that itself switches is nobody's supply; the two transistors of one package are
two; an isolator and a finished module switch nothing outside; a part parked beside the board is not measured. Where that
rules a loop out, it is not guessed, and no other check gets it.

Everything else that switches by its connections is listed as "loop not known, pick it", never left out in silence. Lengths are drawn through pad centres; the numbers rank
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
from shapely.geometry import LinearRing, LineString, MultiPoint, Point, Polygon
from shapely.ops import unary_union

from . import isolation
from .board import Footprint, Pad, _rot, not_fitted, parse_ohms
from .findings import Context, Finding, Shape, fill_small_holes, poly_shapes, r3, saturate
from .roles import (_AMP_OUT_PIN, _AMP_SUPPLY_PIN, _BRIDGE_OUT_PIN, _MOTOR_OUT_PIN, _MOTOR_PIN, _PH_PIN, _SW_PIN, DEFAULT_EDGE_NS, SHUNT_OHM,
                    _GATE_HIGH_PIN, _GATE_LOW_PIN, is_connector, is_ic, is_thermal_pin, part_kind, part_words)

# ---- constants -----------------------------------------------------------------------------------------

LOCAL_CAP_MM = 10.0  # own choice: with no capacitor this close to the pin, that is the finding
FAR_CAP_MM = 5.0  # project default, not physics: from here on the capacitor's distance itself counts
MIN_COIL_H = 100e-9  # own choice: smaller inductors match radios or filter noise; those of converters start about here (background)
MIN_CAP_F = 100e-9  # own choice; the reason is derived: 5 A for 10 ns moves 0.5 V on 100 nF, but 50 V on 1 nF
LEADED_BULK_F = 10e-6  # own choice: a round leaded capacitor from here on is electrolytic; film ones of this size are boxes (background)
HOP_SHARE = 10.0  # own choice: of two resistors that lead to a capacitor, one with this many times the resistance of the other carries too little to count
LINK_OHM = 0.1  # own choice: up to here a resistor is a link or a current shunt, whatever stands beside it
SMALL_CAP_F = 1e-6  # own choice: a loop closed by less than this is asked where its next larger capacitor is
WINDING_SHUNT_OHM = 10.0  # own choice: a transistor that switches a winding senses a small current through up to this much; elsewhere such a resistor is no shunt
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
NEAR_SHARE = 0.1  # own choice: copper under less of the loop than this is not named as its closest plane
NEAR_AS_MM = 1.0  # own choice: two capacitors whose distances to a pin differ by less than this are equally near
PATH_HALF_MM = 0.5  # own choice: the plane is looked at under a strip this far each side of the path
PARTS_SHARE = 0.5  # own choice: with less of its length than this outside the parts, a loop's size is set by the parts
OWN_SIDE = " Keep it on its own side of the gap."
PART_GAP_MM = 0.2  # own choice: what a moved part keeps from the outlines of others
MOVE_TRIES, MOVE_APART_MM = 5, 1.0  # own choice: how many places for a part are tried, and how far apart they are at least
NEW_CAP_MM = (3.4, 2.0, 0.95, 1.1, 1.4)  # an 0805 with its courtyard: width, height, half its pad pitch, pad width and height
MOVE_GAIN = 0.2  # own choice: a move that shortens the loop by less than this is not worth redrawing for, unless it clears the limit
MOVE_REACH_MM, MOVE_STEP_MM = 8.0, 0.5  # own choice: where a better place for a part is looked for
ASK_MM = 20.0  # own choice: from here on the longest loop is worth a question
GROWN_MM = 0.5  # own choice: a loop you called fine is asked about again once it is this much longer; less is a pad nudged
ASK_SEVERITY = 0.3  # own choice: where a question, or a move for a loop you confirmed, stands when no limit is passed. Order only
SCHEMA = 1
STATES = ("proposed", "confirmed", "corrected", "drawn", "rejected", "fine")  # "fine": its length is; nothing was said about its path
USER_STATES = ("confirmed", "corrected", "drawn")

# ---- pins ----------------------------------------------------------------------------------------------

_SUPPLY_PIN = re.compile(r"^(?:[A-Z]{0,4}V(?:DD|CC|IN|BAT|BUS|SYS|S|M|IO|I|P)|IN|PV|V\+)(?:$|[_+A-Z0-9])", re.I)
_CONTROL_PIN = re.compile(r"^(?:V?(?:EN|SEL|REF|SENSE|SET|MON|OK)|INH|INT|IN[+\-PN]|VS(?:S|YNC|EL|ENSE|\d+$)|VP(?:P|ROG)|[A-Z]*LIM|N?(?:STDBY|STBY|STANDBY|SHDN|SLEEP|SLP|RESET|RST)\w?$)", re.I)
_PRIMARY_SUPPLY = re.compile(r"^(?:PVDD|PVCC|PVIN|VIN|PV)[_A-Z0-9]*$", re.I)
_POWER_IN = re.compile(r"^(?:PVDD|PVCC|PVIN|\+?VINP?|IN|PV|V\+|VI|VMM?|VS|VBB|VMOT|VSUP|VPWR|HVIN|SPKVDD|VDDP|VCCP|VDD_?SPK)(?:_?[A-D0-9]{1,3})?(?:_\d+)?$", re.I)
_MID_PIN = re.compile(r"^[PV]MID\d?$", re.I)  # a charger's switched supply, after its input transistor
_OUT_PIN = re.compile(r"^(?:P?V?OUT_?\d?|\+?VOUT(?:_?[A-D0-9]{1,2})?(?:_\d+)?|VO\d?)$", re.I)
_GND_PIN = re.compile(r"^(?:[PAD]?GND\d*|VSS\w*|EP|PAD|EPAD|THERMAL_?PAD|EXPOSED_?PAD)$", re.I)
_ANY_GND = re.compile(r"^(?:[PADS]?GND[_A-D0-9]*|P?VSS[_A-Z0-9]*|COM|V-|EP|E?PAD|PADGND|TAB\w*|THERMAL_?PAD|EXPOSED_?PAD|PP)$", re.I)
_POWER_GND = re.compile(r"^(?:PGND|PVSS)[_A-D0-9]*$", re.I)
_QUIET_GND = re.compile(r"^(?:[ADS]GND|AVSS|DVSS)[_A-D0-9]*$", re.I)
_LOW_SENSE = re.compile(r"^(?:[A-D]?_?(?:BR|I?SEN(?:SE)?|LSS|RS|SR|CS)_?(?:[A-D]|\d|[NP])?)$", re.I)  # only counts with a low resistor to ground on it, or on ground itself
_HIGH_SENSE = re.compile(r"^(?:[IO]?LIM|I?SEN(?:SE)?[NP+\-]?|CS[NP+\-]?|ISNS\w?)$", re.I)
_DRAIN_PIN = re.compile(r"^(?:D|DRAIN)\d?$", re.I)
_TOUCHES = re.compile(r"^(?:V?FB\w*|I?SEN(?:SE)?\w*|V?SNS\w*|CS\w*|ISNS\w*|VS(?:_?[A-CU-W])?\d?|SH[A-CU-W\d]?|HS\w?|V?REF\w*|COMP\w*|EN\w*|AIN\w*|.*(?:RF|ANT|LNA|XTAL|XT[AB]|MIC|BIAS).*)$", re.I)  # such a pin looks at a net, it does not switch it
_FLYING = re.compile(r"^(?:C(?:P|AP|FLY)?\d?_?[PN+-]|CP[OIHL]|CAP\d?[+-]|FLY\w*)$", re.I)  # a charge pump's flying capacitor
_LOGIC_IN = re.compile(r"^(?:[A-D]?_?IN_?[A-D1-4][12A-D]?|N?IN[HL]_?[A-CU-W1-3]|[A-D]IN[12]|[HL]IN\w?|I?PWM\w*|PH(?:ASE)?|DIR|STEP|MODE|N?SLEEP|N?STBY)$", re.I)
_ANALOG_IN = re.compile(r"^(?:[+-]|V-|IN[A-DLR1-4]?_?[+-]|[+-]IN[A-DLR1-4]?|[A-D1-4]?IN[+-]|IN[LR]\w?|(?:N?CS|SYNC|LDAC|SCLK|SCK|SDI|DIN))$", re.I)
_DIGITAL_AUDIO = re.compile(r"^(?:[BLM]R?CLK|LRCK|BCK|WCLK|I2S\w*|SDATA\w*|FSYNC)$", re.I)
_DCDC_WORDS = {"dcdc", "smps", "buck", "boost"}
_BRICK = re.compile(r"^(?:TSRN?[-_ ]?\d|R-?78|OKI-?78|[KVP]78|VXO78|AMSR|LMO78)", re.I)  # replaces a 78xx regulator, its input capacitor included
_FET_PIN = re.compile(r"^(?:(?:[GDS]|GATE|DRAIN|SOURCE)_?\d?(?:/|$))+$|^(?:EP|E?PAD|NC)$", re.I)
_SAYS_SWITCH = re.compile(r"SW|LX|^PH|DC_?DC|DCC|BUCK|SMPS|REG_?\w*OUT|DRAIN|^D\d?$|OUT", re.I)
_HIGH_RETURN = re.compile(r"^(?:VS|SH|HS)_?[A-CU-W]?\d?$", re.I)
_LOADS = {"M", "MOT", "LS", "SPK", "SP", "K", "RLY", "BZ"}  # reference letters of motors, speakers, relays, buzzers
_SLOW_LOADS = {"K", "RLY", "BZ"}  # relays and buzzers: too slow or too weak to matter
MAYBE_STILL = "it is not certain that this net switches"
NO_NAMES = "the file has no pin names, so the chip's pins were read from their nets"
_CONTROL_END = re.compile(r"^G(?:ATE)?\d?$", re.I)
_BASE = re.compile(r"^B(?:ASE)?\d?$", re.I)
_BAT_PIN = re.compile(r"^V?BATT?\d?$", re.I)
_NUMBERED_SIDE = re.compile(r"^(?:V(?:CC|DD)|GND)_?([12AB])$", re.I)  # VCC1 and GND1 beside VCC2 and GND2: the two sides of an isolator
_TRANSISTOR_WORDS = re.compile(r"(?<![A-Z0-9])(?:TO-?\d{1,3}P?|SOT-?\d+|D2?PAK|2N\d{3,}|2S[ABCDJK]\d+|B[CDF]\d{3}|IRF\w*\d|[A-Z]{2,4}\d{2,3}N\d{2}\w*|[NP]-?MOS\w*|MOSFET|NPN|PNP)(?![a-z])", re.I)
_PART_CODE = re.compile(r"(?:X[5678][RST]|Y5V|C0G|NP0)\d[A-Z](\d{2})(\d)[FGJKMZ]|^(?:GR[MT]|GC[MJ])\w{4,6}?\d[A-Z](\d{2})(\d)[FGJKMZ]", re.I)  # 'CGA9N3X7R1H106K': voltage code, two digits and a power of ten in pF, tolerance
_CLAMP = re.compile(r"TVS|ESD|PESD|SM[ABCD]J|SMF\d|P[46]KE|USBLC|PRTR|TPD\d|ESDA|SP0\d|D_TVS", re.I)


def _pin(p: Pad) -> str:
    """'V_{IN}' -> 'VIN', '~{EN}' -> 'EN'."""
    return re.sub(r"[~_]?\{([^}]*)\}", r"\1", p.pinfunction or "")


_LEG = re.compile(r"^(.*?OUT_?)(?:[A-DUVW]|\d)(?:_?\d)?$", re.I)  # OUTA, OUT_B, OUTC_1: the legs of one stage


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
    be anything (a package size, pF or uF by the drawing's convention). In a maker's part number the capacitance is a code of
    three digits after the voltage: the "9N3" of 'CGA9N3X7R1H106K' is its size, not 9.3 nF."""
    if m := _PART_CODE.search(value or ""):
        a, b = [x for x in m.groups() if x]
        return int(a) * 10 ** int(b) * 1e-12
    m = re.search(r"(?<![\d.])(\d+)([pnuµμ])(\d+)", value or "", re.I)  # 4u7, 100n0
    if m:
        num, unit = float(f"{m.group(1)}.{m.group(3)}"), m.group(2)
    else:
        m = re.search(r"(?<![\d.])(\d*\.?\d+)\s*(?:([pnuµμ])F?|(m?)F)(?![A-Za-z])", value or "", re.I)
        if not m:
            return None
        num, unit = float(m.group(1)), m.group(2) or m.group(3)
    return num * {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1.0}[unit.lower()]


def parse_henries(value: str) -> float | None:
    """'10uH', '3u3', '15 nH', '300nH' in henries; 0.0 for a ferrite bead ('120R', '600OHM@100MHz'); None if it cannot be read."""
    v = value or ""
    if re.search(r"\d\s*(?:R(?!\d)|ohm|Ω)(?![a-z])|@\s*\d+\s*MHz|(?<![a-z])(?:FB|BLM|MPZ|ferrite|bead)", v, re.I) and not re.search(r"\d\s*[nuµμ]H", v):
        return 0.0
    f = parse_farads(re.sub(r"(?<=[nuµμm\d])H\b", "", re.sub(r"(\d)R(\d)", r"\1.\2", v)))
    return f


_ROUND = re.compile(r"radial|(?<![A-Za-z])D\d+(?:\.\d+)?mm", re.I)  # a round leaded body: only a guess
_POLAR = re.compile(r"(?:^|[:_])CP(?:_|\d|$)|C_?Pol", re.I)
_BULK_WORDS = {"elec", "elect", "electrolytic", "elko", "polarized", "polarised", "alum"}
_BULK_STEMS = ("tantal", "alumin")
_DIELECTRIC = re.compile(r"(?<![A-Z0-9])(?:X[5678][RST]|Y5V|C0G|NP0|MLCC|ceramic)(?![A-Z0-9])", re.I)
_CERAMIC = re.compile(r"(?<!\d)(?:0201|0402|0603|0805|1206|1210|1812|2220|2225)(?!\d)|X[567][RST]|C0G|NP0|MLCC|ceramic", re.I)


def _sure_bulk(fp: Footprint) -> bool:
    """Said to be electrolytic or tantalum. Whole words count: "Electronics" and "Electro-Mechanics" are makers' names."""
    text = f"{fp.lib_id} {fp.value}"
    if _DIELECTRIC.search(text):
        return False
    words = part_words(text)
    return bool(_POLAR.search(text) or set(words) & _BULK_WORDS or any(w.startswith(_BULK_STEMS) for w in words)
                or any(w == "electro" and not n.startswith("mech") for w, n in zip(words, [*words[1:], ""])))


def cap_type(fp: Footprint) -> str:
    """"bulk" (electrolytic, tantalum), "ceramic" or "unknown", by footprint and value. A stated dielectric (X5R, X7R) wins."""
    text = f"{fp.lib_id} {fp.value}"
    if _DIELECTRIC.search(text):
        return "ceramic"
    return "bulk" if _sure_bulk(fp) or _ROUND.search(text) else "ceramic" if _CERAMIC.search(text) else "unknown"


def _type_words(fp: Footprint) -> str:
    """"an electrolytic capacitor" and the like where the footprint or the value shows it, else "": a box is as often a film
    capacitor, whatever its name begins with, and a small round body may be anything."""
    text, farads = f"{fp.lib_id} {fp.value}", parse_farads(fp.value)
    if _DIELECTRIC.search(text) or re.search(r"(?<![A-Za-z])Rect(?![a-z])|film|(?<![A-Za-z])MK[TPS](?![A-Za-z])", text, re.I):
        return ""
    if re.search(r"tantal|EIA-\d", text, re.I) and _sure_bulk(fp):
        return "a tantalum capacitor"
    if _ROUND.search(text) and (_sure_bulk(fp) or farads and farads >= LEADED_BULK_F) or _sure_bulk(fp) and re.search(r"elec|elko|alum", text, re.I):
        return "an electrolytic capacitor"
    return "an electrolytic or tantalum capacitor" if _sure_bulk(fp) else ""


def _slow_type(fp: Footprint) -> str:
    """A sentence about a capacitor that may be too slow, or "": what is known of its type, and no more."""
    if cap_type(fp) != "bulk":
        return ""
    known = _type_words(fp)
    return (f"{fp.ref} is {known}, which is too slow for the edges" if known else
            f"The file does not show what type {fp.ref} is; if it is electrolytic or tantalum, it is too slow for the edges")


def _value(fp: Footprint) -> str:
    return fp.value if fp.value and fp.value != "~" else "value not given"


# ---- geometry ------------------------------------------------------------------------------------------


def crosses(pts) -> bool:
    """Does the closed line cross or touch itself?"""
    pts = list(dict.fromkeys(pts))
    return len(pts) > 3 and not LinearRing(pts).is_simple


def ring_area(pts) -> float:
    """mm² enclosed by the closed line. Where it crosses itself, the area of its hull: the signed areas of a
    bow-tie's halves cancel, and even their plain sum shrinks as the path gets longer (own choice, on the safe side)."""
    pts = list(dict.fromkeys(pts))
    if len(pts) < 3:
        return 0.0
    return MultiPoint(pts).convex_hull.area if crosses(pts) else Polygon(pts).area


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
    for p in [*fp.pads, *fp.rings]:
        # shapely turns counter-clockwise with y up; the board's y grows downwards
        poly = shapely.affinity.translate(shapely.affinity.rotate(p.poly, -turn, origin=(x0, y0)) if turn else p.poly, dx, dy)
        pads.append(replace(p, at=go(*p.at), offset=_rot(*p.offset, turn), angle=(p.angle + turn) % 360, poly=poly))
    box = fp.bbox
    if box:
        c = [go(x, y) for x in (box[0], box[2]) for y in (box[1], box[3])]
        box = (min(x for x, _ in c), min(y for _, y in c), max(x for x, _ in c), max(y for _, y in c))
    return replace(fp, at=(x0 + dx, y0 + dy), angle=(fp.angle + turn) % 360, pads=pads[:len(fp.pads)], rings=pads[len(fp.pads):], bbox=box, holes=[(go(*c), r) for c, r in fp.holes])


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
    reserve: dict | None = None  # {"ref", "value", "mm", "power"}: where the next SMALL_CAP_F is, for an output with less than that nearby
    readings: list[tuple[str, list[Pad]]] = field(default_factory=list)  # other ways to read the whole loop: (when it is so, ring)
    state: str = "proposed"
    look: list[str] = field(default_factory=list)  # "needs another look": what changed since you confirmed it
    return_net: str = ""
    switch: str = ""  # the switch net
    tool_reads: list[str] = field(default_factory=list)  # a loop of yours that the tool would read differently
    m: dict = field(default_factory=dict)
    nets: set[str] = field(default_factory=set)  # every net this stage switches, where there are more than ``switch``
    legs: list[dict] = field(default_factory=list)  # {"net", "pins"} of each output that draws on this one loop, where there are several
    fine: float | None = None  # the length in mm you said is fine
    placed: dict | None = None  # {"part", "at"}: its capacitor was put there by the search for a place, and has not moved since
    way: list[Pad] = field(default_factory=list)  # the path without a capacitor, from the supply pad to the return pad, at its shortest; see ``way_of``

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
    "flyback-primary": "transformer primary side", "flyback-secondary": "transformer secondary side", "drawn": "drawn by you",
}
_TOPOLOGY = {"buck-diode": "buck", "boost-sync": "boost"}
_TOPS_UP = ("boost", "boost-sync", "buck-boost-out")
_OUTPUT_SIDE = ("boost", "boost-sync", "buck-boost-out", "flyback-secondary")


class Finder:
    """Recognises loops on one placement of the parts. ``at`` replaces parts by moved copies of them."""

    def __init__(self, ctx: Context, at: dict[str, Footprint] | None = None):
        self.ctx = ctx
        self.fps = [at.get(f.ref, f) for f in ctx.board.footprints] if at else ctx.board.footprints
        self.skipped: list[dict] = []  # {"ref", "why", "nets": the switch nets left without a loop, "pads"}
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
                elif ics[i] and len(f.pads) <= 16 and len(names := [_pin(p) for p in f.pads if _pin(p)]) >= 3 and all(_FET_PIN.match(n) for n in names):
                    kinds[i], ics[i] = "Q", False  # transistors in a package called U3
                elif (kinds[i] == "T" or f.prefix == "M" and kinds[i] == "M") and len({p.number for p in f.pads if p.number}) == 3 and _TRANSISTOR_WORDS.search(f"{f.lib_id.rpartition(':')[2].replace('_', ' ')} {f.value}") and not re.search(r"transfo|trafo", f"{f.lib_id} {f.value}", re.I):
                    kinds[i] = "Q"  # and a transistor that was called T1 or M1, in a file without pin names
            refs: dict[str, int] = {}
            for i, f in enumerate(ctx.board.footprints):
                refs.setdefault(f.ref, i)
            cached = ctx._loop_index = (by_net, Counter(f.uuid for f in ctx.board.footprints), kinds, ics, refs)
        self.by_net, self.uid, self.kinds, self.ics, self.refs = cached
        self._bridges: dict[str, tuple | None] = {}
        self._windings: dict[str, bool] = {}
        self._no_bridge: dict[str, tuple[Footprint, str]] = {}  # net -> (transistor, why the pair on it is not taken for a bridge)
        self._stiff, self._switched = ctx.__dict__.setdefault("_loop_nets", ({}, {}))  # connections only: moving a part changes nothing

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

    def load(self, fp: Footprint) -> bool:
        """A motor, a speaker, a relay or a buzzer, by its reference letters; not a transistor that is called M1."""
        return fp.prefix in _LOADS and self.kind(fp) != "Q"

    def ident(self, fp: Footprint, what: str) -> str:
        """Stable through a re-save, a move, a renumbering and a net rename: it rests on the part's id in the
        file and on pin numbers."""
        who = fp.uuid if fp.uuid and self.uid[fp.uuid] == 1 else fp.ref
        return hashlib.sha1(f"loop:{who}:{what}".encode()).hexdigest()[:12]

    def grounds(self, fp: Footprint) -> set[str]:
        """The nets that can be this part's return: grounds, a chip's own ground net, and a power ground of its own that
        a link or a small resistor ties to ground."""
        if not self.chip_part(fp):
            return set(self.ctx.ground_nets)
        nets = _local_returns(self.ctx, fp)
        real = {p.net for p in fp.pads if p.net in self.ctx.ground_nets}
        for p in fp.pads:
            f = _pin(p)
            if p.net in nets and p.net not in self.ctx.ground_nets and re.match(r"^VSS", f, re.I) and p.net in self.ctx.power_nets and real:
                nets = nets - {p.net}  # "VSS" is the logic supply of some old bridge drivers
            elif p.net and p.net not in nets and _ANY_GND.match(f) and self.tie(p.net, self.ctx.ground_nets):
                nets = nets | {p.net}
        return nets

    # -- what the connections say, whatever the pins and nets are called --

    def tie(self, net: str, to: set[str]):
        """Slots of a part that joins ``net`` to one of ``to`` with next to no resistance: a small resistor, 0R, a net tie."""
        if r := self.low_ohm(net, to, zero=True):
            return r
        for b in self.ctx.bridges:
            if net in b.nets and (far := sorted(set(b.nets) & to - {net})) and (fp := self.part(b.ref)):
                a, z = [p for p in fp.pads if p.net == net], [p for p in fp.pads if p.net == far[0]]
                if a and z:
                    return [a, z]
        return None

    def stiff(self, net: str) -> bool:
        """Does this net hold its voltage: a ground, or a net with a capacitor of MIN_CAP_F or more to a ground? A net
        that switches cannot have one: it would carry the whole edge."""
        if net not in self._stiff:
            self._stiff[net] = net in self.ctx.ground_nets or self.stored(net)
        return self._stiff[net]

    def coil(self, fp: Footprint) -> bool:
        """An inductor big enough for a converter, not a bead, a radio's matching part or a common-mode choke."""
        if self.kind(fp) != "L" or len({p.net for p in fp.pads if p.net}) != 2:
            return False
        h = parse_henries(fp.value)
        return (h is None or h >= MIN_COIL_H * 0.99) and not re.search(r"ferrite|bead", fp.lib_id, re.I)

    def beyond(self, net: str, hops: int = 2) -> set[str]:
        """The nets that hold their voltage behind the inductors on ``net``; small series parts are followed."""
        out, seen, front = set(), {net}, {n for f in self.on(net, "L") if self.coil(f) for n in self._other(f, net)}
        for _ in range(hops + 1):
            out |= {n for n in front if self.stiff(n)}
            seen |= front
            front = {n for m in front - out for f in self.on(m, "L", "FB", "R") for n in self._other(f, m)
                     if self.kind(f) != "R" or (o := parse_ohms(f.value)) is not None and o < SHUNT_OHM} - seen
        return out

    @staticmethod
    def _other(fp: Footprint, net: str) -> set[str]:
        nets = {p.net for p in fp.pads if p.net}
        return nets - {net} if len(nets) == 2 else set()

    def switched(self, net: str) -> bool:
        """An inductor or a transformer winding leads from ``net`` to something that holds its voltage (or to another
        such net), and ``net`` itself holds none: whatever drives it has to switch."""
        if net not in self._switched:
            ok = bool(net) and not net.startswith("unconnected-") and self.ctx.role(net) not in ("rf", "ground", "fast_digital", "clock") and not self.stiff(net) and not self.feeds_through(net) and not self._balanced(net)
            if ok:
                ok = bool(self.beyond(net)) or any(self.stiff(n) or self.feeds_through(n) for t in self.on(net, "T") for n in {p.net for p in t.pads if p.net} - {net})
                if not ok:  # one inductor between two switches: neither end holds its voltage
                    ok = any(self.coil(f) and all(self._driver(n) for n in (net, *self._other(f, net))) for f in self.on(net, "L"))
            self._switched[net] = ok
        return self._switched[net]

    def _balanced(self, net: str) -> bool:
        """Both ends of one winding on one chip, each fed through its own inductor: the balanced output of a radio or an
        amplifier. A converter that switches both ends of a winding has no inductor there."""
        for t in self.on(net, "T"):
            for n in {p.net for p in t.pads if p.net} - {net} - self.ctx.return_nets:
                if self.on(net, "L") and self.on(n, "L") and {o.ref for o in self.on(net) if self.chip_part(o)} & {o.ref for o in self.on(n) if self.chip_part(o)}:
                    return True
        return False

    def _driver(self, net: str) -> bool:
        if any(self.kind(f) == "Q" for f in self.on(net)):
            return True
        return any(self.chip_part(f) and any(p.net == net and _SW_PIN.match(_pin(p)) for p in f.pads) for f in self.on(net))

    def moves(self, net: str) -> bool:
        """Is this net itself a switch node, by its role, or because a switch pin or a transistor to ground drives an inductor from it? Then it is nobody's supply: what
        joins it to another net is a driver or a bootstrap part, and a capacitor from it to ground would carry the whole edge."""
        if net in self.ctx.ground_nets or self.stiff(net):
            return False
        r = self.ctx.roles.get(net)
        if r and r.role == "switch_node" and (r.confirmed or r.confidence >= 0.7) and not re.search(r"bootstrap (?:node|supply)", r.reason):
            return True
        if not self.switched(net):
            return False
        return (any(self.chip_part(f) and any(p.net == net and _SW_PIN.match(_pin(p)) for p in f.pads) for f in self.on(net))
                or any(not v["diode"] and (v["net"] in self.ctx.ground_nets or v["shunt"]) for v in self.valves(net)))  # no supply behind a filter inductor has a transistor to ground

    def parked(self, fp: Footprint) -> bool:
        """Does this part lie outside the board's outline, with no copper to it? Then it still waits to be placed, and distances to it say
        nothing. A part on the board that is only not routed yet is judged: that is when a loop is cheapest to shorten."""
        shape = self.ctx.board.outline
        return shape is not None and bool(fp.pads) and not any(shape.intersects(p.poly) for p in fp.pads) and self._unrouted([p for p in fp.pads if p.net])

    def _unrouted(self, pads: list[Pad]) -> bool:
        """Does no track, via or zone reach any of these pads?"""
        known = self.ctx.__dict__.setdefault("_loop_copper", {})

        def reached(p):
            if p.net not in known:
                b = self.ctx.board
                tracks = [(shapely.STRtree(g), layer) for layer in b.copper_layers if (g := [t.line.buffer(t.width / 2) for t in b.tracks if t.net == p.net and t.layer == layer])]
                known[p.net] = (tracks, [v for v in b.vias if v.net == p.net], [z for z in b.zones if z.net == p.net and not z.keepout and z.layers])
            tracks, vias, zones = known[p.net]
            home = next((q for q in self.ctx.board.footprint(p.footprint).pads if q.uuid == p.uuid and q.number == p.number), p)  # where the file has it, also for a part that is only tried elsewhere
            return (any(layer in home.layers and len(tree.query(home.poly, predicate="intersects")) for tree, layer in tracks) or any(home.poly.distance(Point(v.at)) <= v.size / 2 for v in vias)
                    or any(set(z.layers) & set(home.layers) and (z.outline is not None and z.outline.intersects(home.poly) or any(g.intersects(home.poly) for k in home.layers for g in z.fills.get(k, ()))) for z in zones))

        return not any(map(reached, pads))

    def is_switch(self, net: str) -> bool:
        r = self.ctx.roles.get(net)
        return bool(r and r.role == "switch_node" and not re.search(r"bootstrap (?:node|supply)", r.reason) and (r.confirmed or not self.stiff(net))) or self.switched(net) or self._driven_winding(net)

    def _driven_winding(self, net: str) -> bool:
        """A transistor with a driven gate pulls one end of a winding to ground, and another end of the transformer holds a
        supply: that switches, whatever the net is called."""
        if net not in self._windings:
            r = self.ctx.roles.get(net)
            self._windings[net] = bool(net) and not (r and r.confirmed) and not self.rail(net) and any(
                self.stiff(n) and n not in self.ctx.ground_nets or self.feeds_through(n) for t in self.on(net, "T") for n in {p.net for p in t.pads if p.net} - {net}) and any(
                not v["diode"] and (v["net"] in self.ctx.ground_nets or v["shunt"]) and self._drivers(v["fp"]) for v in self.valves(net))
        return self._windings[net]

    def rail(self, net: str) -> bool:
        return net in self.ctx.return_nets or self.stiff(net)

    def feeds_through(self, net: str) -> bool:
        """Is this net a supply behind a sense resistor?"""
        return not self.stiff(net) and any(self.stiff(n) and n not in self.ctx.ground_nets for r in self.on(net, "R") if (o := parse_ohms(r.value)) is not None and o < SHUNT_OHM for n in self._other(r, net))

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
                        "farads": parse_farads(c.value), "type": kind, "near_side": any(set(p.layers) & set(q.layers) for p in pins for q in plus)})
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
        if fast := [c for c in (near if share else free) if c["type"] != "bulk"]:
            return [c for c in fast if not any(self._outdone(c, o) for o in fast)] if share else fast
        if lent := [c for c in near if c["serves"] and c["d"] <= FAR_CAP_MM]:
            return lent
        return free + [c for c in ok if free and c["type"] != "bulk" and not c["serves"] and LOCAL_CAP_MM < c["d"] <= 1.5 * LOCAL_CAP_MM]

    @staticmethod
    def _outdone(c: dict, by: dict) -> bool:
        """Is ``c`` a small capacitor of another stage beside the bridge's own? ``by`` is as near to the transistor, holds LARGER times
        as much or more, and lies on the transistor's side, while ``c`` belongs to another chip or lies on the other side: the
        bridge's charge comes from ``by``, even where a straight line through ``c`` is shorter."""
        return (by is not c and by["d"] <= c["d"] + NEAR_AS_MM and bool(by["farads"] and c["farads"]) and by["farads"] >= LARGER * c["farads"] and by["near_side"]
                and (bool(c["serves"]) or not c["near_side"]))

    # -- closing a loop --

    def close(self, *, owner: Footprint, kind: str, what: str, pins: list[Pad], path: list[list[Pad]], returns: set[str], reason: str, switch: str,
              unsure=(), notes=(), need: str = "input", skip: tuple = (), share: bool = False, hop: bool = True) -> Loop:
        """The shortest loop from a capacitor through ``path`` and back; ``pins`` (its first slot) are what the capacitor serves."""
        ends: dict[str, list] = {}

        def way(c):
            """The slots from the path's end to the capacitor's other pad, on one net; a link between two grounds is part of it."""
            back = c["minus"][0].net
            if back not in ends:
                last = [p for p in path[-1] if p.net == back]
                link = None if last else next((t for n in sorted({p.net for p in path[-1]}) if (t := self.tie(n, {back}))), None)
                ends[back] = [last] if last else [[p for p in path[-1] if p.net == link[0][0].net], *link] if link else []
            return ends[back]

        # a capacitor that returns to the far side of a current shunt in the ground line closes the loop through that shunt (derived:
        # the shunt is in series with it; "must end on ground" would leave the input capacitors of every such stage out)
        on_path = {p.net for slot in path for p in slot}
        returns = returns | {m for n in sorted({p.net for p in path[-1]} & returns) for r in self.on(n, "R") if (o := parse_ohms(r.value)) is not None and o < SHUNT_OHM
                             for m in {p.net for p in r.pads if p.net} - on_path if self.ctx.role(m) in ("power", "ground")}
        caps = [c for c in self.caps(owner.ref, pins, returns, skip) if way(c)]
        good = self.usable(caps, share)
        notes = list(notes)

        def best_of(cs):
            rows = [(_long(r := shortest_ring([c["plus"], *path[:-1], *way(c), c["minus"]])), i, c, r) for i, c in enumerate(cs)]
            return min(rows, key=lambda x: (round(x[0], 6), x[1]))[2:] if rows else (None, [])

        behind = None
        if not good and hop and pins:  # the capacitor may sit behind a sense resistor
            near = pins[0].net
            ways = [(ohm, r, far[0]) for r in self.on(near, "R") if (ohm := parse_ohms(r.value)) is not None and ohm < SHUNT_OHM
                    and (far := sorted(self._other(r, near) - returns)) and far[0] not in on_path and self.stiff(far[0])]
            least = min((w[0] for w in ways), default=0.0)
            found = []
            for ohm, r, far in ways:
                if ohm > max(HOP_SHARE * least, LINK_OHM):
                    continue  # beside a shunt of milliohms, a resistor of an ohm feeds a chip's filtered supply: the edge does not come that way
                head = [[p for p in r.pads if p.net == far], [p for p in r.pads if p.net == near]]
                l = self.close(owner=owner, kind=kind, what=what, pins=head[0], path=[*head, *path], returns=returns, reason=f"{reason}; the current comes through {r.ref} ({r.value})",
                               switch=switch, unsure=unsure, notes=notes, need=need, skip=skip, share=share, hop=False)
                if not l.missing:
                    found.append(l)
            behind = min(found, key=lambda l: (round(_long(l.ring), 6), l.cap.ref), default=None)

        chosen, ring = best_of(good[:12])
        if chosen is not None and not share:  # the current does not ask whose capacitor it is: one beside another chip counts if the way through it is clearly shorter
            lent, way_ = best_of([c for c in caps if c["serves"] and c["type"] != "bulk" and self.enough(c) and c["d"] <= LOCAL_CAP_MM])
            if lent and _long(way_) < (1 - MOVE_GAIN) * _long(ring):
                chosen, ring = lent, way_
        l = Loop(id=self.ident(owner, what), owner=owner.ref, kind=kind, ring=ring, pin=pins[0], reason=reason, unsure=list(unsure), notes=notes, switch=switch,
                 return_net=next((p.net for slot in reversed(path) for p in slot if p.net in returns), ""), way=shortest_ring(path) if path and all(path) else [])
        if chosen is None:
            enough = [c for c in caps if self.enough(c)]
            l.missing = need
            pick = caps[0] if caps else None
            if enough:  # drawn to where the current has to go today, even if that capacitor stands beside another chip
                pick, l.ring = best_of([c for c in enough if c["type"] != "bulk"][:3] + [c for c in enough if c["type"] == "bulk"][:1])
                l.cap, l.return_net = pick["cap"], l.ring[-1].net
            if behind is not None and (not l.ring or _long(behind.ring) < _long(l.ring)):
                return behind  # shorter than through any capacitor on this side of the shunt: that is the way the current takes
            if pick:
                l.nearest = (pick["d"], pick["cap"], pick["plus"][0], None if share else pick["serves"])
                l.pin = min(pins, key=lambda p: p.poly.distance(pick["plus"][0].poly))
                if slow := _slow_type(pick["cap"]):
                    notes.append(slow[0].lower() + slow[1:] if slow.startswith("The ") else slow)
            return l
        l.cap, l.pin, l.return_net = chosen["cap"], ring[1], ring[-1].net
        ref = chosen["cap"].ref
        if chosen["type"] == "bulk":
            known = _type_words(chosen["cap"])
            notes.append(f"the capacitor it uses, {ref}, is {known}, slower than a ceramic one" if known else f"the file does not show what type {ref} is")
            l.ceramic_mm = round(min((c["d"] for c in caps if c["type"] != "bulk" and self.enough(c) and (share or not c["serves"])), default=99.0), 1)
        if chosen["farads"] is None:
            notes.append(f"the value of {ref} could not be read ({_value(chosen['cap'])}); it is counted as large enough")
        if chosen["serves"] and not share:
            notes.append(f"{ref} sits closer to {chosen['serves']}: {owner.ref} shares it, {chosen['d']:.1f} mm from its pin, and has no capacitor of its own")
        for c in caps:
            if not self.enough(c) and c["d"] < chosen["d"]:
                notes.append(f"{c['cap'].ref} ({_value(c['cap'])}) is nearer, at {c['d']:.1f} mm, but is too small to carry the edge: it only helps with the fastest ringing")
        if need == "output" and kind in _TOPS_UP:
            l.reserve = self._reserve(owner, pins, returns, caps)
        f = chosen["farads"]
        bigger = [c for c in caps if f and c["farads"] and c["farads"] >= LARGER * f and c is not chosen]
        if bigger:
            b, b_ring = best_of(bigger[:12])
            l.larger = {"ref": b["cap"].ref, "value": b["cap"].value, "mm": round(b["d"], 1), "length": round(_long(b_ring), 1), "type": b["type"], "serves": b["serves"]}
        if l.reserve:
            far = f"the next {_uf(SMALL_CAP_F)} or more, {l.reserve['ref']} ({l.reserve['value']}), is {l.reserve['mm']:.0f} mm away" if l.reserve["ref"] else f"no capacitor of {_uf(SMALL_CAP_F)} or more leads from it to its ground"
            notes.append(f"less than {_uf(SMALL_CAP_F)} is within {LOCAL_CAP_MM:g} mm of this output: {far}")
        elif f and f < SMALL_CAP_F * 0.99 and (not bigger or l.larger["mm"] > LOCAL_CAP_MM):
            notes.append(f"{ref} ({_value(chosen['cap'])}) is the only capacitor within {LOCAL_CAP_MM:g} mm that leads to {self.ctx.name(l.return_net)}; "
                         + (f"the next larger one, {l.larger['ref']} ({l.larger['value']}), is {l.larger['mm']:.0f} mm away" if bigger else "no larger one on this supply does"))
        return l

    def _reserve(self, owner: Footprint, pins: list[Pad], returns: set[str], caps: list[dict]) -> dict | None:
        """The output of a converter that steps up is fed in pulses, so a capacitor has to carry the load in between. None if
        those within LOCAL_CAP_MM add up to SMALL_CAP_F, or if one there cannot be read; else where the next one is."""
        net = pins[0].net
        caps = list(caps)
        for link in self.on(net, "FB", "L", "R"):  # behind a bead, a small inductor or a shunt it still helps
            if self.kind(link) != "R" or (o := parse_ohms(link.value)) is not None and o < SHUNT_OHM:
                for m in self._other(link, net) - returns - self.ctx.ground_nets:
                    for c in self.caps(owner.ref, [p for p in link.pads if p.net == m], returns):
                        caps.append({**c, "d": min(p.poly.distance(q.poly) for p in pins for q in c["plus"])})
        near = [c["farads"] for c in caps if c["d"] <= LOCAL_CAP_MM]
        if None in near or sum(near) >= SMALL_CAP_F * 0.99:
            return None
        far = min((c for c in caps if c["d"] > LOCAL_CAP_MM and (c["farads"] is None or c["farads"] >= SMALL_CAP_F * 0.99)), key=lambda c: (c["d"], c["cap"].ref), default=None)
        if far is not None and far["farads"] is None:
            return None
        return {"ref": far["cap"].ref if far else None, "value": _value(far["cap"]) if far else None, "mm": round(far["d"], 1) if far else 99.0, "power": self._feeds_power(owner, net)}

    def _feeds_power(self, owner: Footprint, net: str) -> bool:
        """Does this supply leave by a connector of its own, or feed another part that switches a load? A bias for a display
        or a sensor does neither."""
        near = {net} | {m for f in self.on(net, "FB", "L", "R") if self.kind(f) != "R" or (o := parse_ohms(f.value)) is not None and o < SHUNT_OHM for m in self._other(f, net)}
        for n in near - self.ctx.ground_nets:
            for f in self.on(n):
                if f.ref == owner.ref:
                    continue
                # own choice: a plug with up to 4 contacts, or two contacts on this net, is a power outlet; one contact among many is a bias
                if is_connector(f) and (len(f.pads) <= 4 or sum(p.net == n for p in f.pads) >= 2):
                    return True
                if self.chip_part(f):
                    said = len(self.skipped)
                    stage = self.switch_nets(f) and any(p.net == n and p in self.supply_pads(f) for p in f.pads)
                    del self.skipped[said:]
                    if stage:
                        return True
        return False

    # -- one chip --

    def supply_pads(self, fp: Footprint, tag: str = "", sw: list[Pad] = (), but: set[str] = frozenset()) -> list[Pad]:
        """The pins that feed the power stage, those numbered like the switch pin first (VIN2 for LX2). Where the names do
        not single one out, the supply next to the switch pin ``sw`` (derived: chips put a stage's supply, switch and
        ground side by side). ``but``: nets the stage makes itself."""
        ctx, own = self.ctx, _own_ground(self.ctx, fp) & self.grounds(fp)
        ok = [p for p in fp.pads if p.net and p.net not in ctx.ground_nets and p.net not in own and not p.net.startswith("unconnected-") and p.net not in {q.net for q in sw}]
        gates = any(_GATE_HIGH_PIN.match(_pin(p)) for p in fp.pads)

        def control(p):
            return _CONTROL_PIN.match(_pin(p)) and (gates or not re.match(r"^VS_?\d$", _pin(p), re.I))

        named = [p for p in ok if _POWER_IN.match(_pin(p)) and not control(p)]
        if named and not any(_PRIMARY_SUPPLY.match(_pin(p)) for p in named):
            named = [p for p in named if self.rail(p.net)]  # "IN1" is also a logic input
        best = [p for p in named if _PRIMARY_SUPPLY.match(_pin(p))] or named
        if not best or sw and {p.net for p in best} <= set(but):
            rest = _supply_pads(ctx, fp) + [p for p in ok if self.stiff(p.net) and p.pintype not in ("power_out", "output") and (_SUPPLY_PIN.match(_pin(p)) or not any(q.pinfunction for q in fp.pads)) and not control(p)]
            rest = [p for p in {id(p): p for p in rest}.values() if p.net not in {q.net for q in sw}]
            rest = [p for p in rest if p.net not in but] or ([] if best else rest)
            if len({p.net for p in rest}) > 1 and sw:
                rest = [p for p in rest if self.stiff(p.net)] or rest
                near = min(rest, key=lambda p: _gap([p], list(sw)))
                rest = [p for p in rest if p.net == near.net]
            if len(clusters(rest)) > 1 and sw:  # a big chip has the same supply all round
                rest = min(clusters(rest), key=lambda g: _gap(g, list(sw)))
            best = rest or best
        best = best or [p for p in ok if re.match(r"^(?:IN|VS|VM|VBB|VI)$", _pin(p), re.I)]  # by name alone, where no capacitor confirms it
        if tag:
            best = [p for p in best if _index(_pin(p)) == tag] or [p for p in best if not _index(_pin(p))] or best
        return best

    def ground_pads(self, fp: Footprint, tag: str = "") -> list[Pad]:
        ctx, returns = self.ctx, self.grounds(fp)
        pads = [p for p in fp.pads if p.net in returns and (_ANY_GND.match(_pin(p)) or not _pin(p))] or [p for p in fp.pads if p.net in ctx.ground_nets]
        pads = [p for p in pads if _POWER_GND.match(_pin(p))] or [p for p in pads if not _QUIET_GND.match(_pin(p))] or pads
        return tag and [p for p in pads if _index(_pin(p)) == tag] or pads

    def low_ohm(self, net: str, to: set[str], zero: bool = False, near: list[Pad] = (), upto: float = 0.0):
        """[pads on ``net``], [pads on the other side]: a resistor below SHUNT_OHM (or up to ``upto``) from ``net`` to a net
        of ``to``; of several side by side, the one closest to ``near``."""
        rs = self.on(net, "R")
        if near and len(rs) > 1:
            rs = sorted(rs, key=lambda r: _gap([p for p in r.pads if p.net == net], near))
        for r in rs:
            far = {p.net for p in r.pads if p.net and p.net != net} & to
            ohm = parse_ohms(r.value)
            if far and ohm is not None and (0 < ohm or zero) and (ohm < SHUNT_OHM or ohm <= upto):
                n = sorted(far)[0]
                return [[p for p in r.pads if p.net == net], [p for p in r.pads if p.net == n]]
        return None

    def valves(self, net: str) -> list[dict]:
        """Diodes and transistors on a switch net: {"fp", "diode", "sw" (pads on it), "far" (pads on its other
        side), "net" (the net there), "shunt" (slots of a resistor from there to ground)}."""
        out, upto = [], WINDING_SHUNT_OHM if self.on(net, "T") else 0.0
        for fp in self.on(net, "D", "Q"):
            if _CLAMP.search(f"{fp.value} {fp.lib_id}"):
                continue
            diode = self.kind(fp) == "D"
            if not diode and self._optocoupler(fp):
                continue  # no current runs from its LED to its transistor
            if not diode and not self._carries(fp, net):
                continue
            gates = {p.net for p in fp.pads if re.match(r"^G(?:ATE)?\d?$", _pin(p), re.I)}
            drains = {p.net for p in fp.pads if re.match(r"^D(?:RAIN)?\d?$", _pin(p), re.I)}
            source = {p.net for p in fp.pads if re.match(r"^S(?:OURCE)?\d?$", _pin(p), re.I)}
            path = self._channel(fp)
            for other in sorted({p.net for p in fp.pads if p.net} - {net} - gates):
                if not diode and not self._one_channel(fp, net, other):
                    continue  # one is a pin of the first transistor in the package, the other of the second
                if net in path and other not in path:
                    continue  # the switched current runs from drain to source; the other pins feed and steer a driver built into the part
                if len(gates) == 1 and len(drains) == 1 and (not drains & {net, other} or source and not source & {net, other}):
                    continue  # two source pins, one of them for the gate driver's return: no current is switched between them
                # a current shunt is in series with the switched path and ground; the pin's name does not decide, symbols swap D and S
                shunt = self.low_ohm(other, self.ctx.ground_nets, near=[p for p in fp.pads if p.net == other], upto=upto) if other not in self.ctx.ground_nets and not diode else None
                # without pin names a gate's net must not pass for a supply because it is in a "power" net class
                far_ok = self.rail(other) if gates or diode else self.stiff(other) or other in self.ctx.return_nets and len(self.by_net.get(other, ())) > 3
                if diode or shunt or far_ok or self.feeds_through(other):
                    chan = {d for p in fp.pads if p.net == other for d in re.findall(r"\d", _pin(p))}  # two transistors in one package: the pads of this one
                    sw = [p for p in fp.pads if p.net == net]
                    sw = [p for p in sw if chan & set(re.findall(r"\d", _pin(p)))] or sw
                    out.append({"fp": fp, "diode": diode, "sw": sw, "far": [p for p in fp.pads if p.net == other], "net": other,
                                "shunt": shunt or []})
        return out

    @staticmethod
    def _ends(p: Pad) -> list[tuple[str, str]]:
        """[("D" or "S" or "G", its number)] for a transistor's pin; "D2/S1" is two of them."""
        rx = r"^(D|DRAIN|S|SOURCE|G|GATE)_?(\d?)$"
        return [(m[1][0].upper(), m[2]) for x in re.split(r"[/,]", _pin(p)) if (m := re.match(rx, x.strip(), re.I))]

    def _carries(self, fp: Footprint, net: str) -> bool:
        """Can switched current pass through this transistor's pins on ``net``? Not where the file names its drain and source, or its
        collector and emitter, and only a gate, a base or a gate's return is on this net. A pin without a name may be either."""
        if not all(_pin(p) for p in fp.pads if p.net == net):
            return True
        ends = {e for p in fp.pads for e, _ in self._ends(p)}
        if {"D", "S"} <= ends:
            return any(e in "DS" for p in fp.pads if p.net == net for e, _ in self._ends(p)) or any(p.net == net and (_SW_PIN.match(_pin(p)) or _PH_PIN.match(_pin(p)) or _ANY_GND.match(_pin(p))) for p in fp.pads)
        names = {_pin(p).upper()[:1] for p in fp.pads if re.match(r"^(?:C|E|B|COLLECTOR|EMITTER|BASE)\d?$", _pin(p), re.I)}
        return not {"C", "E"} <= names or any(p.net == net and re.match(r"^(?:C|E|COLLECTOR|EMITTER)\d?$", _pin(p), re.I) for p in fp.pads)

    def _one_channel(self, fp: Footprint, a: str, b: str) -> bool:
        """Do these two nets sit on one transistor of a package that holds several, each with a gate of its own (G1, G2)?"""
        pins = [(p.net, e, n) for p in fp.pads for e, n in self._ends(p) if n]
        if len({(net, n) for net, e, n in pins if e == "G"}) < 2 or len({n for _, e, n in pins if e == "G"}) < 2:
            return True
        x, y = ({n for net, e, n in pins if e in "DS" and net == k} for k in (a, b))
        return not x or not y or bool(x & y)

    @staticmethod
    def _anode_on(fp: Footprint, net: str) -> bool:
        return any(p.net == net and re.match(r"^A(?:NODE)?\d?$", _pin(p), re.I) for p in fp.pads)

    @staticmethod
    def _optocoupler(fp: Footprint) -> bool:
        ends = {_pin(p).upper() for p in fp.pads}
        return {"A", "K"} <= ends and bool(ends & {"C", "E"})

    @staticmethod
    def _channel(fp: Footprint) -> set[str]:
        """The nets on the drain and source pins of a transistor, if the file names both ends; else empty. Where no pin is
        called source, a drain's other end is the ground pin."""
        ends = [{p.net for p in fp.pads if p.net and re.match(rx, _pin(p), re.I)} for rx in (r"^D(?:RAIN)?\d?$", r"^S(?:OURCE)?\d?$")]
        ends[1] = ends[1] or {p.net for p in fp.pads if p.net and re.match(r"^(?:P(?:OWER)?_?GND|GND)\d?$", _pin(p), re.I)}
        return ends[0] | ends[1] if all(ends) and ends[0] != ends[1] else set()

    def behind(self, net: str) -> set[str]:
        return {p.net for f in self.on(net, "L") for p in f.pads if p.net and p.net != net} | self.beyond(net)

    def stored(self, net: str) -> bool:
        """Is there a capacitor of MIN_CAP_F or more from this net to ground?"""
        return any(self.enough({"farads": parse_farads(c.value)}) and any(p.net in self.ctx.ground_nets for p in c.pads) for c in self.on(net, "C"))

    def _others_drive(self, fp: Footprint, net: str) -> bool:
        """Does another part switch this net: a chip with a switch pin on it, or a transistor to a supply or ground?"""
        for o in self.on(net):
            if o.ref != fp.ref and self.chip_part(o) and any(p.net == net and (_SW_PIN.match(_pin(p)) or _PH_PIN.match(_pin(p)) or _DRAIN_PIN.match(_pin(p))) for p in o.pads):
                return True
        return any(not v["diode"] for v in self.valves(net))

    def switch_nets(self, fp: Footprint) -> list[tuple[str, str, list[str]]]:
        """[(net, pin name, doubts)] for the switching outputs of a chip: by pin name, or because the pin drives an
        inductor or a winding and its net holds no voltage."""
        ctx, out = self.ctx, {}
        fets = any(_GATE_HIGH_PIN.match(_pin(p)) or _GATE_LOW_PIN.match(_pin(p)) or re.match(r"^(?:EXT|N?GATE|N?DRV|GDRV|DRIVE)\d?$", _pin(p), re.I) for p in fp.pads)
        def says(p):
            return bool(_SW_PIN.match(_pin(p)) or _PH_PIN.match(_pin(p)) or _DRAIN_PIN.match(_pin(p)) or _is_output_pin(_pin(p)))

        for p in sorted(fp.pads, key=lambda p: (not says(p), _order(p))):
            r = ctx.roles.get(p.net)
            if r is None or p.net in out or p.net in ctx.ground_nets or p.net.startswith("unconnected-"):
                continue
            f = _pin(p)
            named = bool(_SW_PIN.match(f) or _PH_PIN.match(f) or _DRAIN_PIN.match(f) or _is_output_pin(f))
            by_role = r.role == "switch_node" and not re.search(r"bootstrap (?:node|supply)", r.reason) and r.confidence >= 0.7
            if fets and any(not v["diode"] for v in self.valves(p.net)):
                continue  # a controller watches the node its transistors switch
            if by_role and named and not r.confirmed and self.stiff(p.net) and _SW_PIN.match(f):
                self.skip(fp, f"its switch pin {f} sits on {ctx.name(p.net)}, which holds its voltage: a stage that is not in use is wired like this", pads=[p])
                continue
            if by_role and (not f or named) and not (r.confirmed and re.match(r"^(?:VS|SH|HS)", f, re.I)):
                doubt = ["its output pins could also be a class-AB amplifier's, which does not switch"] if r.confidence < 0.8 else []
                if not f:
                    doubt.append(NO_NAMES)
                out[p.net] = (f or p.number, doubt)
                continue
            if by_role and r.confirmed and not _TOUCHES.match(f):
                out[p.net] = (f, [])
                continue
            if not self.switched(p.net) or self._others_drive(fp, p.net):
                continue
            if f and not named and (_TOUCHES.match(f) or _SUPPLY_PIN.match(f) or _POWER_IN.match(f) or _ANY_GND.match(f) or _FLYING.match(f)):
                continue
            if self.on(p.net, "T") and not self.behind(p.net) and not (named or not f and len(fp.pads) <= 12):
                continue  # a signal through a transformer
            out[p.net] = (f or p.number, [] if named or _SAYS_SWITCH.search(f) else [NO_NAMES] if not f else [f"its pin {f} was read as a switch pin because it drives an inductor into a filtered supply"])
        for a, b in self._coil_across(fp):
            for n in (a, b):
                f = next(_pin(p) or p.number for p in fp.pads if p.net == n)
                out.setdefault(n, (f, [] if re.match(r"^(?:SW|LX|L|PH)", f, re.I) else [f"its pins were read as switch pins because one inductor joins {ctx.name(a)} and {ctx.name(b)}"]))
        if out:  # OUTC beside OUTA and OUTB is a leg of the same stage, whatever its net was taken for
            stems = {m.group(1).upper() for _, (f, _) in out.items() if _is_output_pin(f) and (m := _LEG.match(f))}
            for p in sorted(fp.pads, key=_order):
                r, m = ctx.roles.get(p.net), _LEG.match(_pin(p))
                if m and m.group(1).upper() in stems and _is_output_pin(_pin(p)) and p.net not in out and r is not None and not r.confirmed and p.net not in ctx.ground_nets and not self.stiff(p.net) and not p.net.startswith("unconnected-"):
                    out[p.net] = (_pin(p), [])
        return [(n, *v) for n, v in out.items()] or self.plain_outputs(fp)

    def _coil_across(self, fp: Footprint) -> list[tuple[str, str]]:
        """Pairs of nets of this chip that one inductor joins and that hold no voltage at either end: both ends are
        switched, as in a buck-boost. The chip has to take in and give out power by name, which an antenna's reader or a
        bridge that drives a coil does not."""
        mine, found = {p.net for p in fp.pads if p.net} - self.ctx.return_nets, []
        if not any(_POWER_IN.match(_pin(p)) and self.rail(p.net) for p in fp.pads) or not any(_OUT_PIN.match(_pin(p)) and self.stiff(p.net) and p.net not in self.ctx.ground_nets for p in fp.pads):
            return []
        for a in sorted(mine):
            for c in self.on(a, "L"):
                b = next(iter(self._other(c, a)), "")
                if a < b and b in mine and self.coil(c) and not any(
                        self.stiff(n) or self.feeds_through(n) or self.ctx.role(n) == "rf" or (r := self.ctx.roles.get(n)) and r.confirmed and r.role != "switch_node"
                        or any(_is_output_pin(_pin(p)) or _TOUCHES.match(_pin(p)) for p in fp.pads if p.net == n)
                        or any(o.ref != fp.ref and (self.chip_part(o) or is_connector(o) or self.kind(o) == "Q") for o in self.on(n)) for n in (a, b)):
                    found.append((a, b))
        return found

    def plain_outputs(self, fp: Footprint) -> list[tuple[str, str, list[str]]]:
        """Paired outputs that leave the board by a connector or feed a coil, on a chip whose pins do not say what it
        is: a small motor driver (logic inputs), or a power amplifier (outputs + and -)."""
        names = {_pin(p) for p in fp.pads if _pin(p)}
        if any(_GATE_HIGH_PIN.match(n) or _GATE_LOW_PIN.match(n) for n in names) or not 5 <= len(fp.pads) <= 80:
            return []
        sides = {(n.upper()[0], m[1].upper()) for n in names if (m := _NUMBERED_SIDE.match(n))}
        if any({("V", a), ("V", b), ("G", a), ("G", b)} <= sides for a, b in ("12", "AB")):
            return []  # a supply and a ground for each side: a digital isolator, which passes signals on
        outs: dict[str, str] = {}
        for p in sorted(fp.pads, key=_order):
            if p.net and _is_output_pin(_pin(p)) and p.net not in self.ctx.ground_nets and not self.stiff(p.net):
                outs.setdefault(p.net, _pin(p))
        mine = {p.net for p in fp.pads}
        leaving = {}
        for net, f in outs.items():
            on = [o for i in self.by_net.get(net, ()) if (o := self.fps[i]).ref != fp.ref]  # a pad for a wire is often marked as not fitted
            shunts = [r for r in on if self.kind(r) == "R" and (v := parse_ohms(r.value)) is not None and v < SHUNT_OHM]
            on += [q for r in shunts for n in self._other(r, net) for i in self.by_net.get(n, ()) if (q := self.fps[i]) is not r]  # the current is measured on its way out
            if any(self.kind(o) in ("Q", "LED") or self.chip_part(o) and not shunts and not self.load(o) for o in on) or any(self.kind(o) == "R" and any(p.net == net for p in o.pads) and self._other(o, net) & mine for o in on):
                continue  # a signal to another chip, or feedback round a linear amplifier
            far = [*on, *(q for o in on if self.kind(o) in ("L", "FB") for n in self._other(o, net) for i in self.by_net.get(n, ()) if (q := self.fps[i]) is not o)]
            if any(is_connector(o) or self.load(o) or len(o.pads) <= 2 and o.prefix in ("TP", "H", "MH", "J", "P") for o in far):
                leaving[net] = f
        poles = {re.sub(r"[PNM+-]$", "", f) for f in leaving.values() if re.search(r"[PNM+-]$", f)}
        halves = [f for f in leaving.values() if not re.search(r"[LR]$", f)]
        if len(leaving) < 2 or len(leaving) > 8 or len(halves) < 2:
            return []
        logic = sum(bool(_LOGIC_IN.match(n)) for n in names)
        halves_in = all(any(re.match(rf"^N?IN{side}_?[A-CU-W1-3]$", n, re.I) for n in names) for side in "HL")  # INHA and INLA: a high and a low side to switch
        audio = any(_DIGITAL_AUDIO.match(n) for n in names)
        if halves_in or logic >= 2 and not any(_ANALOG_IN.match(n) and not _LOGIC_IN.match(n) for n in names):
            doubt = ["it was read as a motor or coil driver from its logic inputs and its paired outputs to a connector"]
        elif len(poles) < len(halves) and poles:
            doubt = [] if audio else ["its output pins could also be a class-AB amplifier's, which does not switch"]
        else:
            self.skip(fp, f"its outputs {' and '.join(sorted(halves)[:2])} go straight to a connector; if they switch, it draws pulses from its supply", nets=set(leaving))
            return []
        return [(n, f, doubt) for n, f in leaving.items()]

    def skip(self, fp: Footprint, why: str, nets=(), pads=()) -> list:
        self.skipped.append({"ref": fp.ref, "why": why, "nets": set(nets), "pads": list(pads)})
        return []

    def _half_of(self, fp: Footprint) -> tuple[str, str] | None:
        """(net, why) for a chip that is one switch of a stage: it has a drain and a source, and the node between them and
        the load is also another such part's. Its own supply feeds only its driver, so no loop is closed through that."""
        path, drains = self._channel(fp), {p.net for p in fp.pads if p.net and _DRAIN_PIN.match(_pin(p))}
        gnd = self.ctx.ground_nets
        for net in sorted(path):
            # the node may pass for a ground because the upper part's ground pins sit on it: then the lower part has to lead on to a ground and the upper one to none
            posing = net in gnd and net in drains and path - {net} <= gnd
            if self.stiff(net) and not posing or self.on(net, "T"):
                continue
            for o in self.on(net):
                if o.ref != fp.ref and net in (ends := self._channel(o)) and not (posing and (ends - {net}) & gnd) and (net in drains) != any(p.net == net and _DRAIN_PIN.match(_pin(p)) for p in o.pads):
                    return net, f"{fp.ref} and {o.ref} are in series on {self.ctx.name(net)}, each with its driver inside: a half-bridge, but its path from the bus was not recognised"
            if not posing and net in drains and path & gnd and self.on(net, "L") and not any(v["diode"] for v in self.valves(net)):
                return net, f"it pulls {self.ctx.name(net)} to ground, but the other half of the switch was not recognised"
        return None

    def chip(self, fp: Footprint) -> list[Loop]:
        if not not_fitted(fp) and (half := self._half_of(fp)):
            return self.skip(fp, half[1], nets={half[0]}, pads=[p for p in fp.pads if p.net == half[0]][:1])
        if not not_fitted(fp) and (why := self._closed_inside(fp)):
            return self.skip(fp, why)
        found = [] if not_fitted(fp) else self.switch_nets(fp)
        nets = [n for n in found if not self.bridge_parts(n[0])]  # there the loop is the transistors'; this part only drives them
        if not nets:
            return [] if found or not_fitted(fp) else self.no_switch_pin(fp)
        ctx = self.ctx

        def regulated(net):  # "OUT" is also the switch pin of old converters
            low = any(v["net"] in ctx.ground_nets for v in self.valves(net))
            return bool(self.behind(net) & ctx.power_nets) or bool(self.beyond(net)) and len(nets) == 1 and (low or any(re.match(r"^V?(?:FB|SENSE|ADJ)", _pin(p), re.I) for p in fp.pads))

        stage = [n for n in nets if _is_output_pin(n[1]) and not regulated(n[0])]
        out = self.output_stage(fp, stage) if stage else []
        pairs = {n[0]: m[0] for n in nets for m in nets if n[0] != m[0] and m[0] in self.behind(n[0])}
        for net, name, doubt in nets:
            if any(net == s[0] for s in stage):
                continue
            legs = [b for n in sorted(self.behind(net)) if (b := self.bridge_parts(n))]
            if self.on(net, "T"):
                l = self.flyback_primary(fp, net, doubt)
                out += [l] if l else []
            elif net in pairs:
                out += self.buck_boost(fp, net, name, doubt, pairs[net]) if net < pairs[net] else []
            elif legs:  # the other end of the inductor is switched by transistors: this chip is the output side
                out += self.second_leg(fp, net, name, doubt, legs[0][0][0]["net"])
            else:
                out += self.converter(fp, net, name, doubt, len(nets) == 1)
        kept: dict[tuple, Loop] = {}
        for l in out:  # two switch pins fed by one supply pin and one capacitor: one loop, said once
            k = kept.setdefault(tuple(id(p) for p in l.ring) or (l.pin.net, l.missing), l)
            k.nets |= l.nets | {l.switch}
        have, out = {l.pin.net: l for l in kept.values() if not l.missing}, []
        for l in kept.values():  # a supply that lacks its capacitor is said once
            if l.missing:
                if l.pin.net in have:
                    have[l.pin.net].nets |= l.nets
                    continue
                have[l.pin.net] = l
            out.append(l)
        for l in out:
            nets_on = {} if l.kind.startswith("buck-boost") else {n: sorted({_pin(p) or p.number for p in fp.pads if p.net == n}) for n in sorted(l.nets)}
            l.legs = [{"net": n, "pins": pins} for n, pins in nets_on.items() if pins]
            if len(l.legs) < 2:
                l.legs = []
            else:
                l.notes.append(f"{', '.join(x['pins'][0] for x in l.legs)} share this loop: one supply pin and one capacitor feed them all")
        return out

    def _closed_inside(self, fp: Footprint) -> str:
        """Why no switched current of this part runs on the board, or "": a ready-made module carries its inductor and its own capacitors."""
        names = {_pin(p).upper() for p in fp.pads}
        if names & {"VIN-", "-VIN", "IN-"} and names & {"VIN+", "+VIN", "IN+"} and names & {"VOUT+", "+VOUT", "OUT+"} and names & {"0V", "VOUT-", "-VOUT", "OUT-", "COM"} and set(part_words(fp.lib_id)) & (_DCDC_WORDS | {"dc", "converter"}):
            return "it is a finished isolated converter: its switched loop runs inside, from its input to its own input ground"
        words = set(part_words(f"{fp.lib_id.rpartition(':')[2]} {fp.value}"))
        if words & {"module", "modules"} and len(fp.pads) <= 8 and not any(p.net and _SW_PIN.match(_pin(p)) for p in fp.pads) and any(_POWER_IN.match(_pin(p)) for p in fp.pads) and any(_OUT_PIN.match(_pin(p)) for p in fp.pads):
            return "it is a finished converter module: its switched loop runs inside, and hardly any switched current flows outside it"
        return ""

    def no_switch_pin(self, fp: Footprint) -> list[Loop]:
        """A chip with no recognised switch pin: a converter with its inductor inside, or something with a power stage
        that has to be listed."""
        names = {_pin(p) for p in fp.pads if _pin(p)}
        if any(s["ref"] == fp.ref for s in self.skipped) or any(_GATE_HIGH_PIN.match(n) or _GATE_LOW_PIN.match(n) or _FLYING.match(n) for n in names):
            return []
        def converter_words(text):
            words = part_words(text)
            return bool(set(words) & _DCDC_WORDS) or any(a == "dc" == b for a, b in zip(words, words[1:])) or len(fp.pads) <= 8 and bool(set(words) & {"module", "modules"}), set(words)

        library, _, name = fp.lib_id.rpartition(":")
        says, words = converter_words(f"{fp.lib_id} {fp.value}")
        # derived: a library that also holds resistors is named after a project; it says nothing about this part
        by_library = says and bool(library) and not converter_words(f"{name} {fp.value}")[0] and any(self.kind(o) in ("R", "C", "D", "Q") and o.lib_id.startswith(library + ":") for o in self.fps)
        returns, power = self.grounds(fp), [p for p in fp.pads if p.net and _POWER_GND.match(_pin(p))]
        idle = [p for p in fp.pads if p.net and _SW_PIN.match(_pin(p)) and not any(self.kind(o) in ("L", "Q", "D", "SW") or is_connector(o) or self.chip_part(o) for o in self.on(p.net) if o.ref != fp.ref)]
        outs = [p for p in fp.pads if p.net and _OUT_PIN.match(_pin(p)) and p.net not in returns and self.rail(p.net)]
        supply = [p for p in self.supply_pads(fp) if p.net not in {q.net for q in outs} and _POWER_IN.match(_pin(p))] if self.ground_pads(fp) else []
        gnd = self.ground_pads(fp)
        no_word = (f"only the name of its library ({library}) speaks of a converter, and other kinds of parts come from there too, so it was not taken for one: "
                   "a linear regulator, for example, does not switch")
        if supply and outs and gnd and by_library and not power and not idle:
            return self.skip(fp, no_word)
        if supply and outs and gnd and _BRICK.match(fp.value) and not power and not {p.net for p in fp.pads if p.net and not p.net.startswith("unconnected-")} - {supply[0].net, outs[0].net} - returns:
            return self.skip(fp, "it is a finished converter module: its switched loop runs inside, and hardly any switched current flows outside it")
        if supply and outs and gnd and (power or idle or says):
            why = "has power ground pins" if power else "has a switch pin that leads nowhere" if idle else "is called a converter"
            return [self.close(owner=fp, kind="buck", what=f"module:{supply[0].number}", pins=supply, path=[supply, gnd], returns=returns, switch="",
                               reason=f"{fp.ref} {why}, a supply and an output, and no inductor outside: the inductor is taken to be inside",
                               unsure=[f"if {fp.ref} steps the voltage up, the loop is the one at its output {_pin(outs[0])}"])]
        rails = {p.net for p in fp.pads if p.net and p.net not in returns and self.rail(p.net)}
        used = {p.net for p in fp.pads if p.net and not p.net.startswith("unconnected-")}
        if says and rails and words & _DCDC_WORDS:
            return self.skip(fp, no_word if by_library else "it is called a converter, but which of its pins is the supply was not recognised")
        if not names and len(rails) >= 2 and used <= rails | self.ctx.ground_nets and len(used & self.ctx.ground_nets) >= 2 and len(fp.pads) <= 12:
            return self.skip(fp, "all its pins are supplies and two separate grounds: it may be an isolated converter")
        # PVDD and PGND are also a PLL's or a headphone output's: a power stage has to lead somewhere
        ways = [n for n in used - rails - self.ctx.ground_nets if self.ctx.role(n) not in ("fast_digital", "slow_digital", "clock", "analog", "rf")
                and any(self.kind(o) in ("L", "FB", "T", "D", "Q") or is_connector(o) or self.load(o) for o in self.on(n) if o.ref != fp.ref)]
        if power and ways and any(p.net in self.ctx.ground_nets or self.tie(p.net, self.ctx.ground_nets) for p in power) and self.supply_pads(fp) and any(_POWER_IN.match(_pin(p)) for p in self.supply_pads(fp)):
            return self.skip(fp, "it has power ground and power supply pins, which points to a switching stage, but no switch pin was recognised", pads=self.supply_pads(fp)[:1])
        return []

    def _tag(self, fp: Footprint, net: str, name: str) -> str:
        """The channel number in a switch pin's name (SW2 goes with VIN2); "" where the numbers only tell apart several
        pins on one net, as in SW_4 to SW_7."""
        stem = re.sub(r"_?\d+$", "", name)
        copies = {_pin(p) for p in fp.pads if p.net == net and re.sub(r"_?\d+$", "", _pin(p)) == stem and _index(_pin(p))}
        return "" if len(copies) > 1 else _index(name)

    def common(self, fp, net, name):
        sw = [p for p in fp.pads if p.net == net]
        return sw, min(sw, key=_order).number, f"{fp.ref}.{name}"

    def second_leg(self, fp, net, name, doubt, first: str) -> list[Loop]:
        """The chip's own half of a buck-boost whose other half is transistors fed from ``first``."""
        sw, number, on = self.common(fp, net, name)
        gnd, returns = self.ground_pads(fp, self._tag(fp, net, name)), self.grounds(fp)
        outs = [p for p in fp.pads if p.net and p.net not in returns | {first, net} and self.stiff(p.net) and _OUT_PIN.match(_pin(p))]
        outs = outs or [p for p in self.supply_pads(fp, "", sw, {first}) if p.net != first]
        if not outs or not gnd:
            return self.skip(fp, f"its pin {name} switches the far end of an inductor, but the output it feeds was not recognised", nets={net}, pads=sw[:1])
        return [self.close(owner=fp, kind="buck-boost-out", what=f"out:{number}", pins=outs, path=[outs, gnd], returns=returns, switch=net, unsure=doubt, need="output",
                           reason=f"transistors switch one end of the inductor and {on} the other")]

    def buck_boost(self, fp, net, name, doubt, other: str) -> list[Loop]:
        """One inductor between two switch pins of the chip."""
        _, number, _ = self.common(fp, net, name)
        supply, gnd, returns = [p for p in fp.pads if _MID_PIN.match(_pin(p)) and p.net] or self.supply_pads(fp), self.ground_pads(fp), self.grounds(fp)
        outs = [p for p in fp.pads if p.net and _OUT_PIN.match(_pin(p)) and p.net not in returns]
        args = dict(owner=fp, returns=returns, switch=net, unsure=doubt, reason=f"one inductor joins two switch pins of {fp.ref}")
        out = [self.close(kind="buck-boost-in", what=f"in:{number}", pins=supply, path=[supply, gnd], **args)] if supply and gnd else []
        out += [self.close(kind="buck-boost-out", what=f"out:{number}", pins=outs, path=[outs, gnd], need="output", **args)] if outs and gnd else []
        for l in out:
            l.nets = {net, other}
        if out and not outs:
            self.skip(fp, "one inductor joins two of its switch pins, but the output they feed was not recognised", nets={net, other})
        return out or self.skip(fp, "no supply, output or ground pin found on it", nets={net, other})

    def converter(self, fp: Footprint, net: str, name: str, doubt: list[str], alone: bool = True) -> list[Loop]:
        ctx = self.ctx
        tag, returns = self._tag(fp, net, name), self.grounds(fp)
        sw, number, on = self.common(fp, net, name)
        gnd = self.ground_pads(fp, tag)
        if not gnd:
            return self.skip(fp, "no ground pin found on it", nets={net}, pads=sw[:1])
        behind = self.behind(net)
        supply = self.supply_pads(fp, tag, sw, behind)
        if len(clusters(supply)) > 1 and (not alone or len({_index(_pin(p)) for p in supply}) > 1 and all(_index(_pin(p)) for p in supply)):
            supply = min(clusters(supply), key=lambda g: _gap(g, sw))  # supply pins of several stages: this one's are next to its switch pin
        feeds = {p.net for p in supply}
        outs = [p for p in fp.pads if p.net and _OUT_PIN.match(_pin(p)) and (not tag or _index(_pin(p)) in ("", tag))]
        # an output pin behind the inductor measures or passes on what this stage makes: then it steps down
        rect = [] if any(p.net in behind for p in outs) else [p for p in outs if p.net not in returns | behind | {net}]
        args = dict(owner=fp, returns=returns, switch=net)
        valves = sorted(self.valves(net), key=lambda v: _gap(v["sw"], sw))
        low = sorted((v for v in valves if v["net"] in returns or v["shunt"]), key=lambda v: not v["diode"])
        high = [v for v in valves if not any(v is x for x in low) and v["net"] not in ctx.ground_nets]
        to_ground = bool(behind & ctx.ground_nets)
        down = self._source_out(fp) or [gnd]

        # boost: the inductor comes from a supply, and what leaves the switch pin goes to another net
        lone = not behind and not low and gnd[0].net in ctx.ground_nets
        fed = bool(behind & ctx.power_nets)
        up = [v for v in high if (fed or (lone and v["net"] not in feeds)) and v["net"] not in behind and not to_ground and (v["diode"] or not low)
              and self.caps(fp.ref, v["far"], returns)]
        if up and not (feeds - behind and low):
            v = up[0]
            return [self.close(kind="boost", what=f"sw:{number}", pins=v["far"], path=[v["far"], v["sw"], sw, *down], need="output", unsure=doubt,
                               notes=[] if behind else ["no inductor was recognised on the switch pin; the diode's nets show which way the current goes"],
                               reason=f"{v['fp'].ref} leads from {on} to {ctx.name(v['net'])}" + (", and the inductor comes from the supply" if behind else ""), **args)]
        if not up and not low and (l := self.sepic(sw, down, net, dict(owner=fp, returns=returns, switch=net, what=f"sw:{number}", unsure=doubt))):
            return [l]
        # a power bank's chip: the inductor leads to the battery, so the switched current runs at the output pin, whatever other input there is
        cell = {p.net for p in fp.pads if p.net and _BAT_PIN.match(_pin(p))}
        cell = behind & (cell | {n for b in cell for q in self.on(b, "R") if (o := parse_ohms(q.value)) is not None and o < SHUNT_OHM for n in self._other(q, b)})
        if rect and cell and not to_ground and not low and self.caps(fp.ref, rect, returns):
            return [self.close(kind="boost-sync", what=f"sw:{number}", pins=rect, path=[rect, gnd], need="output", unsure=doubt,
                               reason=f"the inductor on {on} leads to the battery, and {fp.ref} has a separate output pin", **args)]
        if rect and behind and not to_ground and (behind <= feeds | {p.net for p in _supply_pads(ctx, fp)} or not supply and fed):
            return [self.close(kind="boost-sync", what=f"sw:{number}", pins=rect, path=[rect, gnd], need="output", unsure=doubt,
                               reason=f"the inductor on {on} comes from a supply, and {fp.ref} has a separate output pin", **args)]
        mid = [p for p in fp.pads if _MID_PIN.match(_pin(p)) and p.net]
        if mid and not tag:
            supply = mid  # a charger: its bridge runs from there
            feeds = {p.net for p in supply}
        if not supply:
            return self.skip(fp, "no input supply pin found on it", nets={net}, pads=sw[:1])
        if behind and not feeds - behind:
            return self.skip(fp, f"the inductor on {on} leads back to its own supply, and no output pin was found", nets={net}, pads=[*supply[:1], *sw[:1]])
        # a diode with its anode on the switch pin leads up to a supply: the chip pulls the pin down to its own ground, and the diode
        # carries the inductor's current back to that supply (derived: an inverting converter's diode has its cathode on the pin).
        # The loop is that supply's capacitor, the diode, the switch and the chip's ground: a step-down with the switch in the return line
        back = [v for v in high if v["diode"] and to_ground and self._anode_on(v["fp"], net) and v["net"] not in behind and self.caps(fp.ref, v["far"], returns)]
        if back:
            v = back[0]
            return [self.close(kind="buck-diode", what=f"sw:{number}", pins=v["far"], path=[v["far"], v["sw"], sw, *down], unsure=doubt,
                               reason=f"{on} pulls its inductor down to the chip's ground, and {v['fp'].ref} leads back up to {ctx.name(v['net'])}", **args)]
        negative = {n for n in {p.net for p in gnd} - ctx.ground_nets if not self.tie(n, ctx.ground_nets)}
        if to_ground or negative:
            return self.inverting(fp, net, number, sw, supply, gnd, [v for v in high if v["diode"]] if to_ground else [], negative, doubt)
        if high and not low:
            return self.skip(fp, f"{high[0]['fp'].ref} is on its switch net too, and the way to ground was not recognised", nets={net}, pads=[*supply[:1], *sw[:1]])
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
            if l.missing and not (_SW_PIN.match(name) or _PH_PIN.match(name) or name.isdigit()):
                l.unsure.append(f"{fp.ref} may have this capacitor inside")
            loops.append(l)
        return loops

    def _source_out(self, fp: Footprint) -> list[list[Pad]]:
        """[the pins, the resistor's pads on them, its pads on ground] where a chip's internal switch leaves by a pin called CS or the
        like and returns through a resistor. Two pads or a resistor of a shunt's size show that the pin carries the current, and nothing else is on its net: a pin that only
        measures has the measured current's path on its net as well."""
        for n in sorted({p.net for p in fp.pads if p.net and _LOW_SENSE.match(_pin(p)) and p.net not in self.ctx.ground_nets}):
            mine, on = [p for p in fp.pads if p.net == n], [f for f in self.on(n) if f.ref != fp.ref]
            to_gnd = [f for f in on if self.kind(f) == "R" and self._other(f, n) & self.ctx.ground_nets]
            if not to_gnd or any(self.kind(f) not in ("R", "C") for f in on) or any(_GATE_LOW_PIN.match(_pin(p)) or _GATE_HIGH_PIN.match(_pin(p)) for p in fp.pads):
                continue
            ohm = [parse_ohms(f.value) for f in to_gnd]
            if any(o is not None and o < SHUNT_OHM for o in ohm) or len(mine) > 1 and None in ohm:
                r = min(to_gnd, key=lambda f: _gap([p for p in f.pads if p.net == n], mine))
                return [mine, [p for p in r.pads if p.net == n], [p for p in r.pads if p.net in self.ctx.ground_nets]]
        return []

    def sepic(self, sw: list[Pad], down: list[list[Pad]], net: str, args: dict) -> Loop | None:
        """The switch pin hands its edge through a series capacitor to a second inductor and a diode (SEPIC). The loop runs
        through that capacitor, the diode and the output capacitor (derived: only the inductors carry steady current)."""
        for c in self.on(net, "C"):
            for m in sorted(self._other(c, net)):
                if self.stiff(m) or not self.enough({"farads": parse_farads(c.value)}) or not self.behind(m) & self.ctx.ground_nets:
                    continue
                for v in self.valves(m):
                    if v["diode"] and v["net"] not in self.ctx.ground_nets and self.stiff(v["net"]):
                        l = self.close(kind="boost", pins=v["far"], path=[v["far"], v["sw"], [p for p in c.pads if p.net == m], [p for p in c.pads if p.net == net], sw, *down], need="output",
                                       skip=(c.ref,), reason=f"{c.ref} passes the switched voltage on to a second inductor, and {v['fp'].ref} leads to {self.ctx.name(v['net'])} (SEPIC)", **args)
                        l.nets = {net, m}
                        return l
        return None

    def inverting(self, fp, net, number, sw, supply, gnd, diodes, negative, doubt) -> list[Loop]:
        """The rectifier returns to the negative output: through a diode, or the chip's own ground pin."""
        ctx = self.ctx
        if diodes:
            neg, mid = diodes[0]["net"], [sw, diodes[0]["sw"], diodes[0]["far"]]
        elif negative:
            neg = sorted(negative)[0]
            mid = [[p for p in gnd if p.net == neg]]
        else:
            return self.skip(fp, "its inductor leads to ground, but no diode to a negative output was found", nets={net}, pads=[*supply[:1], *sw[:1]])
        args = dict(owner=fp, kind="inverting", what=f"sw:{number}", pins=supply, switch=net, unsure=doubt,
                    reason=f"the inductor leads to ground and the current returns to {ctx.name(neg)}")
        return [self._inverted(supply, mid, neg, args)]

    def _inverted(self, supply: list[Pad], mid: list[list[Pad]], neg: str, args: dict) -> Loop:
        """The shorter of the two ways back: a capacitor from the input straight to the negative output, or the output
        capacitor to ground and the input capacitor."""
        ctx = self.ctx
        args = {k: v for k, v in args.items() if k != "returns"}
        ways = [self.close(path=[supply, *mid], returns={neg}, **args)]
        for c in self.usable(self.caps(args["owner"].ref, mid[-1], ctx.ground_nets))[:6]:
            ways.append(self.close(path=[supply, *mid, c["plus"], c["minus"]], returns=set(ctx.ground_nets), skip=(c["cap"].ref,), **args))
        whole = [l for l in ways if not l.missing]
        return min(whole, key=lambda l: _long(l.ring)) if whole else self.close(path=[supply, *mid], returns=set(ctx.ground_nets) | {neg}, **args)

    def output_stage(self, fp: Footprint, nets) -> list[Loop]:
        """Class-D amplifiers and motor drivers. Each output pin takes the nearest group of supply pins and the
        nearest group of ground pins (or low-side sense pins); outputs that share both groups share the loop."""
        names = [_pin(p) for p in fp.pads]
        motor = (any(map(_MOTOR_PIN.match, names)) or any("motor or coil driver" in d for n in nets for d in n[2])) and not any(map(_AMP_SUPPLY_PIN.match, names))
        mine = [p for p in fp.pads if p.net in {n[0] for n in nets}]
        supply, gnd = clusters(self.supply_pads(fp, "", mine)), clusters(self.ground_pads(fp))
        if not supply:
            return self.skip(fp, "no power supply pin found on it", nets={n[0] for n in nets}, pads=mine[:1])
        lows = [p for p in fp.pads if p.net in self.ctx.ground_nets and _LOW_SENSE.match(_pin(p))]
        if motor and lows:  # the bridges' sources, wired straight to ground
            gnd = clusters(lows)
        ends = [(g, []) for g in gnd]
        sense = {}
        for p in fp.pads:
            if p.net and _LOW_SENSE.match(_pin(p)) and p.net not in self.ctx.ground_nets and (r := self.low_ohm(p.net, self.ctx.ground_nets)):
                sense.setdefault(p.net, ([], r))[0].append(p)
        if sense:  # the low side returns through the sense resistor, not through the ground pins
            ends = list(sense.values())
        if not ends:
            return self.skip(fp, "no ground pin found on it", nets={n[0] for n in nets}, pads=mine[:1])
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
            out[-1].nets = {p.net for p in pads}
        return out

    # -- separate transistors --

    def bridge_parts(self, net: str):
        """(high side, low side) where separate transistors join ``net`` to a supply and to ground."""
        if net not in self._bridges:
            v = [] if self.stiff(net) and not self._pushed(net) else [x for x in self.valves(net) if not x["diode"]]
            low = [x for x in v if x["net"] in self.ctx.ground_nets or x["shunt"]]
            high = [x for x in v if not any(x is y for y in low) and x["net"] not in self.ctx.ground_nets and not self.moves(x["net"])]
            if not low and (pair := self._between_rails(net, high)):
                high, low = pair
            found = (high, low) if high and low and not self._gate_only(net) else None
            if found and (why := self._idle_pair(net, high, low)):
                own = {x["fp"].ref: self._channel(x["fp"]) for x in (*high, *low)}
                if len(own) > 1 or not (path := next(iter(own.values()))) or net in path:
                    self._no_bridge[net] = why  # else a pin of the driver inside the part, which is judged by its drain and source
                found = None
            if found and (why := self._rectifies(net, high, low)):
                self._no_bridge[net], found = why, None
            self._bridges[net] = found
        return self._bridges[net]

    def _rectifies(self, net: str, high: list[dict], low: list[dict]) -> tuple[Footprint, str] | None:
        """(transistor, why) if power comes in at ``net`` and not at the supply: the node leads to a connector, and the
        supply feeds more than this bridge while nothing but two or more such legs feeds it. An input bridge of transistors in place of diodes is wired like a motor bridge."""
        if self.on(net, "L", "T") or any(self._behind_cap(net)) or not any(is_connector(f) for f in self.on(net)):
            return None
        rail = high[0]["net"]
        behind_diode, legs, loads = set(), {net}, 0
        drivers = {c for x in (*high, *low) for c in self._drivers(x["fp"])}
        front, seen, bridge = {rail}, set(self.ctx.ground_nets), {x["fp"].ref for x in (*high, *low)}
        for _ in range(4):
            after = set()
            for n in front:
                for f in (self.fps[i] for i in self.by_net.get(n, ())):  # a wire pad is often marked as not fitted
                    mine = [p for p in f.pads if p.net == n]
                    others = {p.net for p in f.pads if p.net} - seen - front
                    kind = self.kind(f)
                    if f.ref in bridge:
                        continue
                    if is_connector(f) or f.prefix in ("BT", "BAT", "TP", "H", "MH", "J", "P") or len(f.pads) == 1 or kind == "T" and n in behind_diode:
                        return None
                    if self.chip_part(f):
                        if any(p.pintype == "power_out" or _OUT_PIN.match(_pin(p)) for p in mine):
                            return None
                        loads += f.ref not in drivers
                    elif kind == "T":
                        loads += 1
                    elif kind == "Q" and any(self._end(f, n, "D") and self._end(f, m, "S") and any(is_connector(o) for o in self.on(m)) and self.valves(m) and
                                             any(v["net"] in self.ctx.ground_nets for v in self.valves(m)) for m in others):
                        legs |= others  # another leg of the same bridge
                        drivers |= self._drivers(f)
                    elif kind == "D":
                        if not any(re.match(r"^A(?:NODE)?\d?$", _pin(p), re.I) for p in mine):  # what a diode leads to from here is a load
                            after |= others
                            behind_diode |= others
                    elif kind in ("Q", "L", "FB", "F") or kind == "R" and (o := parse_ohms(f.value)) is not None and o < SHUNT_OHM:
                        after |= others
            seen |= front
            front = after - seen
        if len(legs) < 2 or not loads:
            return None
        return high[0]["fp"], f"nothing on this board feeds {self.ctx.name(rail)} except through {self.ctx.name(net)}, which comes from a connector: a bridge that rectifies the input is wired like this"

    @staticmethod
    def _end(fp: Footprint, net: str, x: str) -> bool:
        """Is this net on the transistor's drain ("D") or source ("S")?"""
        rx = r"^D(?:RAIN)?\d?$" if x == "D" else r"^S(?:OURCE)?\d?$"
        return any(p.net == net and re.match(rx, _pin(p), re.I) for p in fp.pads)

    def _pushed(self, net: str) -> bool:
        """Do two transistors in series on this net take turns by a half-bridge gate driver? Then it switches, even with a
        capacitor on it that would keep it still."""
        q = [f for f in self.on(net, "Q") if self._channel(f)]
        for h, l in product(q, q):
            if h is not l and self._end(h, net, "S") and self._end(l, net, "D"):
                for ref in self._drivers(h) & self._drivers(l):
                    names = {_pin(p) for p in self.part(ref).pads}
                    if any(map(_GATE_HIGH_PIN.match, names)) and any(map(_GATE_LOW_PIN.match, names)):
                        return True
        return False

    def _between_rails(self, net: str, valves: list[dict]) -> tuple[list[dict], list[dict]] | None:
        """(high side, low side) of a half-bridge between a positive and a negative supply. Which is which follows from the
        transistors: their body diodes block only if the drain of an N-channel part is the higher end. Two transistors that
        select one of two supplies face the same way, and are not taken."""
        pairs = []
        for h, l in product(valves, valves):
            if h["net"] == l["net"] or h["shunt"] or l["shunt"] or not self.rail(h["net"]) or not self.rail(l["net"]) or not self._end(l["fp"], net, "D") or not self._end(l["fp"], l["net"], "S"):
                continue
            pmos = re.search(r"P-?MOS|P-?CH|PFET", f"{h['fp'].value} {h['fp'].lib_id}", re.I) and self._end(h["fp"], h["net"], "S")
            if not (self._end(h["fp"], net, "S") and self._end(h["fp"], h["net"], "D") or pmos and self._end(h["fp"], net, "D")):
                continue
            pairs.append((h, l))
        if not pairs:
            return None
        h, l = min(pairs, key=lambda x: _gap(x[0]["sw"], x[1]["sw"]))
        driven = self._drivers(h["fp"]) and self._drivers(l["fp"])
        if driven and (self.is_switch(net) or self.on(net, "L", "T") or any(self._behind_cap(net)) or self._pushed(net)):
            return [x for x in valves if x["net"] == h["net"]], [x for x in valves if x["net"] == l["net"]]
        if driven:
            self._no_bridge[net] = h["fp"], (f"{h['fp'].ref} and {l['fp'].ref} are in series between {self.ctx.name(h['net'])} and {self.ctx.name(l['net'])}, but nothing shows that they switch: "
                                             "a linear output stage or an analogue switch is wired like this")
        return None

    def _controls(self, fp: Footprint) -> set[str]:
        """The nets on a transistor's gate or base; empty where the pins have no names. "B" is a base only beside a collector or an emitter."""
        bipolar = any(re.match(r"^(?:C|E|COLLECTOR|EMITTER)\d?$", _pin(p), re.I) for p in fp.pads)
        return {p.net for p in fp.pads if p.net and (_CONTROL_END.match(_pin(p)) or bipolar and _BASE.match(_pin(p)))}

    def _held(self, net: str) -> bool:
        """Is a gate or base on this net held still: a capacitor keeps its voltage, or it is a supply or ground that others use too?"""
        return self.stored(net) or net in self.ctx.return_nets and len(self.by_net.get(net, ())) > 3

    def held_off(self, fp: Footprint) -> str:
        """Why nothing can switch this transistor, or "": every gate or base it has sits on a net that holds its voltage."""
        nets = sorted(self._controls(fp))
        if nets and all(self._held(n) for n in nets):
            return f"the gate or base of {fp.ref} sits on {self.ctx.name(nets[0])}, which holds its voltage, so nothing switches it"
        return ""

    def _drivers(self, fp: Footprint) -> set[str]:
        """The chips on a transistor's gate, directly or behind a gate resistor or diode."""
        nets = {n for n in self._controls(fp) if not self._held(n)}
        nets |= {m for n in nets for f in self.on(n, "R", "D") for m in self._other(f, n) if not self.rail(m)}
        nets |= {b for n in nets for f in self.on(n, "Q") if f is not fp and any(p.net == n and re.match(r"^E(?:MITTER)?\d?$", _pin(p), re.I) for p in f.pads)
                 for b in self._controls(f) if not self._held(b)}  # an emitter follower or a pair of them between the chip and the gate
        return {f.ref for n in nets for f in self.on(n) if self.chip_part(f)}

    def _idle_pair(self, net: str, high: list[dict], low: list[dict]) -> tuple[Footprint, str] | None:
        """(transistor, why) if the two transistors on ``net`` are no half-bridge: nothing switches one of them, or the node leads nowhere."""
        for side in (high, low):
            if all(self.held_off(x["fp"]) for x in side):
                return side[0]["fp"], f"{self.held_off(side[0]['fp'])}: it clamps or follows {self.ctx.name(net)} and is no half-bridge"
        pair = {x["fp"].ref for x in (*high, *low)}
        reach = {net} | {n for r in self.on(net, "R") for n in self._other(r, net)}
        if not any(f.ref not in pair and self.kind(f) not in ("R", "C") for n in {net} | reach - self.ctx.return_nets for i in self.by_net.get(n, ()) for f in [self.fps[i]]) and not any(self._behind_cap(net)):
            return high[0]["fp"], f"its {self.ctx.name(net)} leads to no inductor, transformer, motor, speaker or connector, so it was not taken for a power stage"
        return None

    def _gate_only(self, net: str) -> bool:
        """Two transistors between supply and ground that only push a gate or a logic input: no power stage."""
        if self.is_switch(net):
            return False
        if self.on(net, "L", "T") or any(self._behind_cap(net)):
            return False
        reach = {net} | {n for r in self.on(net, "R") for n in self._other(r, net)}
        others = [f for n in reach - self.ctx.return_nets for i in self.by_net.get(n, ()) if self.kind(f := self.fps[i]) not in ("R", "C", "D")]
        gates = [f for f in others if self.kind(f) == "Q" and any(p.net in reach and re.match(r"^(?:G|GATE|B|BASE)\d?$", _pin(p), re.I) for p in f.pads)]
        drivers = {c for f in self.on(net, "Q") for c in self._drivers(f)}  # a driver watches the node it switches: that is no signal
        signal = [f for f in others if self.chip_part(f) and f.ref not in drivers and not any(p.net in reach and (_HIGH_RETURN.match(_pin(p)) or _PH_PIN.match(_pin(p)) or _SW_PIN.match(_pin(p))) for p in f.pads)]
        out = [f for f in others if is_connector(f) or self.load(f)]
        return bool(gates or signal) and not out

    def _behind_cap(self, net: str) -> list[Footprint]:
        """Windings and inductors behind a series capacitor: a resonant or capacitor-coupled half-bridge."""
        return [f for c in self.on(net, "C") for n in self._other(c, net) if not self.stiff(n) for f in self.on(n, "L", "T")]

    def bridge(self, net: str) -> list[Loop]:
        ctx = self.ctx
        high, low = self.bridge_parts(net)
        r = ctx.roles.get(net)
        sure = r is not None and r.role == "switch_node" and r.confidence >= 0.8 or bool(self.on(net, "L", "T")) or bool(self._behind_cap(net))
        pairs = sorted(product(high, low), key=lambda x: _gap(x[0]["sw"], x[1]["sw"]))
        out = self._bridge_pair(net, *pairs[0], sure, len(high), len(low))
        if len(pairs) > 1 and all(x.missing for x in out):
            # several transistors side by side and no capacitor at the closest pair: the current takes the pair with the shortest way round.
            # The loop keeps its id, which rests on the closest pair
            for h, l in pairs[1:9]:
                more = self._bridge_pair(net, h, l, sure, len(high), len(low))
                if more[0].ring and (not out[0].ring or _long(more[0].ring) < _long(out[0].ring) - 1e-6):
                    out = [replace(more[0], id=out[0].id)]
        return out

    def _bridge_pair(self, net: str, h: dict, l: dict, sure: bool, highs: int, lows: int) -> list[Loop]:
        """The loops of one high-side and one low-side transistor on ``net``."""
        ctx, doubt = self.ctx, [] if sure else [MAYBE_STILL]
        if not any(p.pinfunction for p in h["fp"].pads):
            doubt.append("the transistors have no pin names in the file")
        notes = [f"{highs} high-side and {lows} low-side transistors share this node; one pair is shown"] if highs + lows > 2 else []
        why = f"{h['fp'].ref} joins {ctx.name(net)} to {ctx.name(h['net'])}, {l['fp'].ref} joins it to ground"
        args = dict(owner=h["fp"], kind="bridge", pins=h["far"], switch=net, unsure=doubt, notes=notes, share=True)
        number = min(h["sw"], key=_order).number
        both = [p for p in h["sw"] if any(p is q for q in l["sw"])]
        path = [h["far"], *([both] if both else [h["sw"], l["sw"]]), l["far"]]
        if l["net"] not in ctx.ground_nets and not l["shunt"]:
            args["reason"] = f"{h['fp'].ref} joins {ctx.name(net)} to {ctx.name(h['net'])}, {l['fp'].ref} joins it to {ctx.name(l['net'])}"
            ways = [self.close(what=f"bridge:{number}", path=path, returns={l["net"]}, **args)]
            for c in self.usable(self.caps(l["fp"].ref, l["far"], ctx.ground_nets), True)[:6]:  # two capacitors in series, by way of ground
                ways.append(self.close(what=f"bridge:{number}", path=[*path, c["plus"], c["minus"]], returns=set(ctx.ground_nets), skip=(c["cap"].ref,), **args))
            whole = [x for x in ways if not x.missing]
            return [min(whole, key=lambda x: _long(x.ring)) if whole else ways[0]]
        out = [self.close(what=f"bridge:{number}", path=[*path, *l["shunt"]], returns=set(ctx.ground_nets), reason=why + (" through a current shunt" if l["shunt"] else ""), **args)]
        if l["shunt"]:
            straight = self.close(what=f"direct:{number}", path=path, returns={l["net"]}, reason=f"{why}; this capacitor goes straight to its source and leaves the shunt out", **args)
            if out[0].missing and straight.missing and straight.ring and (not out[0].ring or _long(straight.ring) < _long(out[0].ring) - 1e-6):
                out = [replace(straight, id=out[0].id)]  # what there is returns above the shunt, on a shorter way
            elif not straight.missing and (out[0].missing or _long(straight.ring) < _long(out[0].ring) - 1e-6):
                # capacitors straight across the bridge, above the shunt: the edge takes them. The way round through the shunt and a
                # capacitor to ground is longer and has the shunt's inductance in it, so it is no second loop of its own
                out = [replace(straight, id=out[0].id)]
        return out

    def bridges(self) -> list[Loop]:
        out = []
        for net in sorted(n for n, idx in self.by_net.items() if n in self.ctx.roles and n not in self.ctx.ground_nets and any(self.kinds[i] == "Q" for i in idx)):
            if self.bridge_parts(net):
                out += self.bridge(net)
                continue
            if net in self._no_bridge:
                fp, why = self._no_bridge[net]
                self.skip(fp, why, nets={net}, pads=[p for p in fp.pads if p.net == net][:1])
                continue
            if not self.is_switch(net):
                continue
            for q in self.on(net, "Q"):
                if self._optocoupler(q):
                    self.skip(q, f"its pins are an optocoupler's, so no switched current runs through it from {self.ctx.name(net)}", nets={net})
            out += self.lone_transistor(net)
            left = [f for i in self.by_net[net] if (f := self.fps[i]) and self.kinds[i] == "Q" and not_fitted(f)]
            if left and not self.on(net, "Q") and self.on(net, "T", "L"):
                self.skip(left[0], f"it would switch {self.ctx.name(net)}, but it is marked as not fitted", nets={net})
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
        if why := self.held_off(fets[0]["fp"]) if len(fets) == 1 else "":
            return self.skip(fets[0]["fp"], why, nets={net}, pads=fets[0]["sw"][:1])
        fets.sort(key=lambda x: not (x["net"] in ctx.ground_nets or x["shunt"]))
        f, behind = fets[0], self.behind(net)
        fet, diodes = f["fp"], [x for x in v if x["diode"]]
        args = dict(owner=fet, returns=set(ctx.ground_nets), switch=net, what="fet:" + min(f["sw"], key=_order).number,
                    unsure=[] if any(p.pinfunction for p in fet.pads) else ["the transistor has no pin names in the file"])
        if f["net"] in ctx.ground_nets or f["shunt"]:
            up = [x for x in diodes if x["net"] not in ctx.ground_nets | behind]
            if up and behind and not behind & ctx.ground_nets:
                return [self.close(kind="boost", pins=up[0]["far"], path=[up[0]["far"], up[0]["sw"], f["sw"], f["far"], *f["shunt"]], need="output",
                                   reason=f"{fet.ref} pulls the inductor to ground and {up[0]['fp'].ref} leads on to {ctx.name(up[0]['net'])}", **args)]
            if back := [x for x in diodes if x["net"] in behind]:  # an inductive load between supply and switch: its current circles through the diode
                d = back[0]
                return [self.close(kind="buck-diode", pins=d["far"], path=[d["far"], d["sw"], f["sw"], f["far"], *f["shunt"]],
                                   reason=f"{fet.ref} pulls the inductor to ground and {d['fp'].ref} leads back to its supply", **args)]
            if l := self.sepic(f["sw"], [f["far"], *f["shunt"]], net, args):
                return [l]
        else:
            down = [x for x in diodes if x["net"] in ctx.ground_nets]
            if behind & ctx.ground_nets and (neg := [x for x in diodes if x["net"] not in ctx.ground_nets]):
                d = neg[0]
                return [self._inverted(f["far"], [f["sw"], d["sw"], d["far"]], d["net"], dict(args, kind="inverting", pins=f["far"],
                                       reason=f"{fet.ref} feeds an inductor to ground and {d['fp'].ref} leads to {ctx.name(d['net'])}"))]
            if down and behind:
                return [self.close(kind="buck-diode", pins=f["far"], path=[f["far"], f["sw"], down[0]["sw"], down[0]["far"]],
                                   reason=f"{fet.ref} feeds the inductor and {down[0]['fp'].ref} leads to ground", **args)]
        return self.skip(fet, f"it switches {ctx.name(net)}, but the other half of the switch was not recognised", nets={net}, pads=[f["far"][0], f["sw"][0]])

    # -- flyback --

    def _switched_elsewhere(self, t: Footprint, net: str) -> bool:
        """Is another winding of this transformer driven by a half-bridge or a chip's switch pin? Then what sits on
        ``net`` rectifies. Followed through the series capacitor and inductor of a resonant converter."""
        front, seen = {p.net for p in t.pads if p.net and p.net != net}, {net}
        for _ in range(3):
            for n in front - seen:
                if self.bridge_parts(n) or any(self.chip_part(f) and any(p.net == n and (_SW_PIN.match(_pin(p)) or _DRAIN_PIN.match(_pin(p))) for p in f.pads) for f in self.on(n)):
                    return True
            seen |= front
            front = {m for n in front if not self.stiff(n) for f in self.on(n, "C", "L") for m in self._other(f, n) if not self.stiff(m)} - seen
        return False

    def _sensed_elsewhere(self, t: Footprint, net: str, returns: set[str]) -> bool:
        """Does a transistor with a current shunt switch another winding of this transformer to another ground? That one
        meters the energy in, so a transistor without a shunt on this side rectifies."""
        return any(not v["diode"] and v["shunt"] and v["shunt"][-1][0].net not in returns for n in {p.net for p in t.pads if p.net} - {net} for v in self.valves(n))

    def flyback_primary(self, chip: Footprint | None, net: str, doubt) -> Loop | None:
        """A winding switched to ground: the primary side, or a transistor that rectifies on the secondary side. The path
        is the same: capacitor, winding, switch, ground."""
        ctx = self.ctx
        t = self.on(net, "T")[0]
        if chip is not None:
            owner, sw, back, shunt, returns = chip, [p for p in chip.pads if p.net == net], self.ground_pads(chip), [], self.grounds(chip)
        else:
            f = next((x for x in self.valves(net) if not x["diode"] and (x["net"] in ctx.ground_nets or x["shunt"])), None)
            if f is None:
                self.skip(t, f"a transformer is switched at {ctx.name(net)}, but the switch to ground was not recognised", nets={net})
                return None
            owner, sw, back, shunt = f["fp"], f["sw"], f["far"], f["shunt"]
            returns = {(shunt[-1] if shunt else back)[0].net}
            if turns := self._takes_turns(net, t):
                return turns
        feeds = []
        for n in sorted({p.net for p in t.pads if p.net and p.net != net and p.net not in returns and not self.is_switch(p.net)}):
            pads = [p for p in t.pads if p.net == n]
            link = None if (caps := self.caps(owner.ref, pads, returns)) else next((r for r in self.on(n, "R") if (o := parse_ohms(r.value)) is not None and o < SHUNT_OHM), None)
            if link and (far := sorted(self._other(link, n) - returns)):
                caps = self.caps(owner.ref, [p for p in link.pads if p.net == far[0]], returns)
            caps = [c for c in caps if self.enough(c)] or ([] if n in ctx.ground_nets else caps)  # a small capacitor between two grounds feeds nothing
            if caps:
                feeds.append((n in ctx.ground_nets, ctx.role(n) != "power" and not link, caps[0]["d"], n, pads))
        if not feeds or not back:
            self.skip(owner, f"it switches {t.ref}, but the winding's supply and input capacitor were not recognised", nets={net}, pads=sw[:1])
            return None
        feed = min(feeds, key=lambda x: x[:4])[4]
        rectifies = chip is None and (self._switched_elsewhere(t, net) or not shunt and self._sensed_elsewhere(t, net, returns))
        return self.close(owner=owner, kind="flyback-secondary" if rectifies else "flyback-primary", what="flyback", pins=feed, need="output" if rectifies else "input",
                          path=[feed, [p for p in t.pads if p.net == net], sw, back, *shunt], returns=returns, switch=net,
                          reason=f"{owner.ref} rectifies a winding of {t.ref}, whose other side is switched elsewhere" if rectifies else f"{owner.ref} switches a winding of {t.ref}",
                          unsure=[*doubt, "which pins belong to one winding was read from the nets"], share=rectifies)

    def _takes_turns(self, net: str, t: Footprint) -> Loop | None:
        """Two transistors that take turns on a winding, the upper one on a supply of its own (a split one, or that of an active
        clamp): the current jumps between them while the winding's runs on, so the winding is not in the fast loop. It closes
        through one capacitor to ground, or through two in series."""
        ctx, found = self.ctx, []
        low = [x for x in self.valves(net) if not x["diode"] and (x["net"] in ctx.ground_nets or x["shunt"])]
        for h, l in product(self.on(net, "Q"), low):
            tops = sorted({p.net for p in h.pads if p.net and p.net != net and self._end(h, p.net, "D")} - ctx.ground_nets)
            if h is l["fp"] or not_fitted(h) or not self._end(h, net, "S") or len(tops) != 1:
                continue
            top, back = [p for p in h.pads if p.net == tops[0]], (l["shunt"] or [l["far"]])[-1]
            sw = [p for p in h.pads if p.net == net and re.match(r"^S", _pin(p), re.I)]
            args = dict(owner=h, kind="bridge", what=f"bridge:{min(sw, key=_order).number}", pins=top, switch=net, share=True, hop=False, unsure=["the supply of its upper transistor was read from the capacitors on it"],
                        reason=f"{h.ref} and {l['fp'].ref} take turns on a winding of {t.ref}: the current jumps between them, and the winding is not in the fast loop")
            path, returns = [top, sw, l["sw"], l["far"], *l["shunt"]], {p.net for p in back}
            found.append(self.close(path=path, returns=returns, **args))
            for c in self.on(back[0].net, "C"):
                mids = self._other(c, back[0].net) - ctx.ground_nets - {tops[0], net}
                if len(mids) == 1 and self.enough({"farads": parse_farads(c.value)}):
                    m = mids.pop()
                    found.append(self.close(path=[*path, [p for p in c.pads if p.net == back[0].net], [p for p in c.pads if p.net == m]], returns={m}, skip=(c.ref,), **args))
        return min((l for l in found if l.ring and not l.missing), key=lambda l: _long(l.ring), default=None)

    def _pair_loop(self, d: Footprint, n: str, t: Footprint) -> Loop | None:
        """Two diodes in series on a winding pin, as in a doubler, a half-bridge or a full-bridge rectifier: the current jumps
        from one to the other while the winding's own current runs on. The fast loop is both diodes and the output
        capacitor, or the two capacitors in series across the output; the winding is not in it."""
        def ends(f):
            return [{p.net for p in f.pads if p.net and re.match(rf"^{x}\d?$", _pin(p), re.I)} for x in ("(?:A|ANODE)", "(?:K|C|CATHODE)")]

        up = n in ends(d)[0]  # the current leaves the winding pin through this diode
        far = [p for p in d.pads if p.net and p.net != n]
        out, best = far[0].net, []
        for e in self.on(n, "D"):
            a, k = ends(e)
            if e.ref == d.ref or _CLAMP.search(f"{e.value} {e.lib_id}") or n not in (k if up else a) or n not in ends(d)[0] | ends(d)[1]:
                continue
            low = [p for p in e.pads if p.net and p.net != n]
            if len({p.net for p in low}) != 1 or low[0].net == out:
                continue
            path = [far, [p for p in d.pads if p.net == n], [p for p in e.pads if p.net == n], low]
            args = dict(owner=d, kind="flyback-secondary", what="secondary", pins=far, switch=n, need="output", share=True, hop=False)
            why = f"{d.ref} and {e.ref} take turns on a winding of {t.ref}: the current jumps between them, and the winding is not in the fast loop"
            found = [self.close(path=path, returns=self.ctx.ground_nets if low[0].net in self.ctx.ground_nets else {low[0].net}, reason=why, **args)]
            for c in self.on(low[0].net, "C"):  # two capacitors in series across the output, the winding's other end between them
                mids = self._other(c, low[0].net) - self.ctx.ground_nets - {out, n}
                if len(mids) == 1 and self.enough({"farads": parse_farads(c.value)}):
                    m = mids.pop()
                    found.append(self.close(path=[*path, [p for p in c.pads if p.net == low[0].net], [p for p in c.pads if p.net == m]], returns={m}, reason=f"{why}; {c.ref} is in series in it", **args))
            best += [l for l in found if l.ring and not l.missing]
        return min(best, key=lambda l: l.m["length"] if l.m else _long(l.ring), default=None)

    def rectifiers(self, t: Footprint, used: set[str], owner: str) -> list[Loop]:
        """Diodes that rectify the windings of a transformer that something switches. The current returns to whichever
        winding pin the output capacitor's other end leads to."""
        out, nets = [], {p.net for p in t.pads if p.net}
        for n in sorted(nets - used - self.ctx.ground_nets):
            for i in self.by_net.get(n, ()):
                d = self.fps[i]
                far = [p for p in d.pads if p.net and p.net != n]
                if self.kinds[i] != "D" or len({p.net for p in far}) != 1 or far[0].net in used | self.ctx.ground_nets | nets or _CLAMP.search(f"{d.value} {d.lib_id}"):
                    continue
                if not_fitted(d):
                    if n not in self.ctx.power_nets:
                        self.skip(d, f"it would rectify a winding of {t.ref}, but it is marked as not fitted", nets={n})
                    continue
                if pair := self._pair_loop(d, n, t):
                    if not any({id(p) for p in pair.ring} == {id(p) for p in l.ring} for l in out):  # both diodes of the pair lead to it
                        out.append(pair)
                    continue
                # the winding's other end is the pin that the output capacitor leads to, whether or not it is called a ground
                ends = {m for c in self.on(far[0].net, "C") if self.enough({"farads": parse_farads(c.value)}) for m in self._other(c, far[0].net)} - {n}
                back = [p for p in t.pads if p.net and p.net != n and (p.net in ends or ends and self.tie(p.net, ends))]
                back = [p for p in back if p.net not in used] or back
                if not back:
                    back = [p for p in t.pads if p.net in self.ctx.ground_nets - used] or [p for p in t.pads if p.net in self.ctx.ground_nets]
                if not back:
                    if ends:
                        self.skip(d, f"it rectifies a winding of {t.ref}, but the way back to the winding was not recognised", nets={n}, pads=[p for p in d.pads if p.net == n][:1])
                    continue
                s = self.close(owner=d, kind="flyback-secondary", what="secondary", pins=far, path=[far, [p for p in d.pads if p.net == n], [p for p in t.pads if p.net == n], back],
                               returns=ends | {p.net for p in back}, switch=n, need="output", share=True, reason=f"{d.ref} rectifies a winding of {t.ref}",
                               unsure=["which pins belong to one winding was read from the nets"])
                out += [s] if s.nearest or s.ring else []
        return out

    def all(self) -> list[Loop]:
        out = [l for i, fp in enumerate(self.fps) if self.ics[i] for l in self.chip(fp)]
        out += self.bridges()
        by_net = {l.switch: l for l in out if l.switch}
        for i, t in enumerate(self.fps):
            if self.kinds[i] == "T" and not not_fitted(t):
                nets = {p.net for p in t.pads if p.net}
                driven = [by_net[n] for n in sorted(nets) if n in by_net]
                if driven or any(self.is_switch(n) for n in nets) or self._switched_elsewhere(t, ""):
                    out += self.rectifiers(t, {p.net for l in driven if l.kind != "bridge" for p in l.ring} | {l.switch for l in driven}, "")
        kept = []
        for l in out:
            if self.moves(l.pin.net):  # last line of defence: no text may ask for a capacitor from a switch node to ground
                self.skip(self.part(l.owner), f"what it would draw on, {self.ctx.name(l.pin.net)}, switches itself, so it is no supply", nets={l.switch})
            elif off := next((f for ref in dict.fromkeys([l.owner, *([l.nearest[1].ref] if l.nearest else []), *(p.footprint for p in l.ring)]) if self.parked(f := self.part(ref))), None):
                self.skip(self.part(l.owner), f"{off.ref} lies outside the board and no copper leads to it: it is not placed yet, so no distance to it was judged", nets={l.switch} - {""})
            else:
                kept.append(l)
        out = kept
        self.sweep(out)
        uniq: dict[str, Loop] = {}
        for l in out:
            uniq.setdefault(l.id, l)
        return list(uniq.values())

    def sweep(self, loops: list[Loop]) -> None:
        """No silent miss: whatever switches by its connections and has neither a loop nor a reason yet is listed."""
        seen = {n for l in loops for n in (l.switch, *l.nets, *(p.net for p in l.ring))} | {n for s in self.skipped for n in s["nets"]}
        for b in self.ctx.bridges:
            if set(b.nets) & seen - self.ctx.return_nets:
                seen |= set(b.nets)
        for net in sorted(self.by_net.keys() - seen):
            if not net or net not in self.ctx.roles or not self.is_switch(net) or self._gate_only_role(net):
                continue
            on = [(f, p) for f in self.on(net) for p in f.pads if p.net == net]
            who = ([x for x in on if self.kind(x[0]) == "Q"] or [x for x in on if self.chip_part(x[0]) and (_SW_PIN.match(_pin(x[1])) or _PH_PIN.match(_pin(x[1])) or _DRAIN_PIN.match(_pin(x[1])) or _is_output_pin(_pin(x[1])))]
                   or [x for x in on if self.chip_part(x[0]) and _HIGH_RETURN.match(_pin(x[1]))])
            if who:
                fp, pad = who[0]
                seen.add(net)
                self.skip(fp, f"its pin {_pin(pad) or pad.number} is on {self.ctx.name(net)}, which switches, but the way of the current was not recognised", nets={net}, pads=[pad])
        self.stacked(seen)
        self.loads(seen)

    def loads(self, seen: set[str]) -> None:
        """A coil that is not on the board: a transistor to ground, a diode from the same net to a supply, and a connector.
        The diode is there because the load is inductive. Relays and buzzers are left out."""
        for net in sorted(self.by_net.keys() - seen - self.ctx.ground_nets):
            on = self.on(net) if net and not self.stiff(net) else []
            if len(on) > 8 or not any(is_connector(o) or self.load(o) and o.prefix not in _SLOW_LOADS for o in on) or any(o.prefix in _SLOW_LOADS for o in on):
                continue
            v = self.valves(net)
            low = [x for x in v if not x["diode"] and (x["net"] in self.ctx.ground_nets or x["shunt"])]
            up = [x for x in v if x["diode"] and x["net"] not in self.ctx.ground_nets and self.rail(x["net"])]
            if low and up:
                q, d = low[0], up[0]
                self.skip(q["fp"], f"it switches a coil outside the board: {d['fp'].ref} leads from {self.ctx.name(net)} to {self.ctx.name(d['net'])}. If it is switched fast (PWM), the loop runs through {d['fp'].ref} and a capacitor on {self.ctx.name(d['net'])}",
                          nets={net}, pads=q["sw"][:1])

    def stacked(self, seen: set[str]) -> None:
        """Two transistors in series, source of one on drain of the other, each with a gate of its own from a chip: a half-bridge
        even if neither end has a capacitor or a name on this board."""
        def at(fp, net, x):
            return any(p.net == net and re.match(rf"^{x}\d?$", _pin(p), re.I) for p in fp.pads)

        for net in sorted(self.by_net.keys() - seen - self.ctx.ground_nets):
            if not net or self.stiff(net):
                continue
            q = [f for f in self.on(net, "Q") if not not_fitted(f)]
            for h, l in product(q, q):
                if h is l or not (at(h, net, "S") and at(l, net, "D")):
                    continue
                gates = [{p.net for p in f.pads if re.match(r"^G\d?$", _pin(p), re.I)} for f in (h, l)]
                chips = [{o.ref for g in gs for n in {g} | {m for r in self.on(g, "R") for m in self._other(r, g)} - self.ctx.ground_nets for o in self.on(n) if self.chip_part(o)} for gs in gates]
                if gates[0] & gates[1] or not chips[0] & chips[1]:
                    continue
                self.skip(h, f"{h.ref} and {l.ref} are in series on {self.ctx.name(net)}, which looks like a half-bridge, but no capacitor across the two was found on this board", nets={net}, pads=[p for p in h.pads if at(h, net, "S") and p.net == net][:1])
                seen.add(net)
                break

    def _gate_only_role(self, net: str) -> bool:
        r = self.ctx.roles.get(net)
        return not self.switched(net) and (r is None or r.confidence < 0.7)

    def known(self, s: dict) -> list[Pad]:
        """The part of a loop that is certain, in current order, for whoever draws the rest: capacitor, supply pin, switch pin."""
        fp = self.part(s["ref"])
        sw = [p for p in s["pads"] if p.net in s["nets"]][:1]
        feed = [p for p in s["pads"] if p.net not in s["nets"]][:1]
        if not feed and fp is not None and self.chip_part(fp):
            feed = self.supply_pads(fp, "", sw)[:1]
        if feed and feed[0].net not in self.ctx.ground_nets and (cs := self.usable(self.caps(fp.ref, feed, self.grounds(fp)), True)):
            return [cs[0]["plus"][0], *feed, *sw]
        return [*feed, *sw]


def _is_output_pin(name: str) -> bool:
    name = re.sub(r"(?<=[A-Z\d])_\d+$", "", name) if re.match(r"^OUT_?[A-D\d]", name, re.I) else name  # OUT_D_27: output D on pad 27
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
    return own | {n for n in nets if not ctx.split(own, {n})}  # its own two grounds, AGND and PGND, may themselves count as two circuits


def _supply_pads(ctx: Context, fp) -> list:
    """An IC's supply pins: those named as one, else (no pin names on this board) all on a power net."""
    own = _own_ground(ctx, fp)
    pads = [p for p in fp.pads if p.net in ctx.power_nets and p.net not in own and p.net not in ctx.ground_nets
            and p.pintype not in ("power_out", "output") and not is_thermal_pin(p)]
    if not any(p.pinfunction for p in fp.pads):
        return pads
    return [p for p in pads if (_SUPPLY_PIN.match(p.pinfunction or "") or p.pintype == "power_in") and not _CONTROL_PIN.match(p.pinfunction or "")]


# ---- measuring -------------------------------------------------------------------------------------------


def _plane_under(ctx: Context, region, layer: str, path: LineString) -> dict:
    """The nearest layer with one unbroken piece of ground or supply copper under SOLID_SHARE of the region;
    failing that, the layer that covers most of it: {"layer", "net", "share", "height"} (mm). "path" is the share of the drawn
    path that lies over that net's copper there, in one piece or several; "near" is the closest layer where that is NEAR_SHARE or more."""
    cu = ctx.board.copper_layers
    i = cu.index(layer)
    step = -1 if i >= len(cu) / 2 else 1
    best, near = {"layer": None, "net": None, "share": 0.0, "height": None, "path": 0.0}, None
    x0, y0, x1, y1 = region.buffer(3).bounds
    height, j = 0.0, i + step
    while 0 <= j < len(cu):
        height += ctx.stackup.gaps.get(cu[j - step], {}).get(cu[j]) or 0.0
        here = None
        for n in sorted(ctx.return_nets):
            whole = ctx.fill(cu[j], frozenset({n}))
            if whole.is_empty:
                continue
            g = fill_small_holes(shapely.clip_by_rect(whole, x0, y0, x1, y1))
            share = max((q.intersection(region).area for q in getattr(g, "geoms", [g])), default=0.0) / region.area
            along = min(g.intersection(path).length / path.length, 1.0) if path.length else 0.0
            if along >= NEAR_SHARE and (here is None or along > here["path"] + 1e-6):
                here = {"layer": cu[j], "net": n, "path": along, "height": height}
            if share > best["share"] + 1e-6:
                best = {"layer": cu[j], "net": n, "share": min(share, 1.0), "height": height, "path": along}
        near = near or here
        if best["share"] >= SOLID_SHARE:
            break
        j += step
    return best | {"near": near}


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
    plane = _plane_under(ctx, region, layer, LineString([*pts, pts[0]]))
    known, solid = not ctx.stackup.assumed, plane["share"] >= SOLID_SHARE
    filled = any(any(z.fills.values()) for z in ctx.board.zones if not z.keepout and not z.graphic and z.net in ctx.return_nets)
    back = _return_vias(ctx, ring)
    hops = sum(1 for a, b in zip(sides, [*sides[1:], sides[0]]) if a and b and a != b)
    m = {"area": round(area, 2), "area_of": "hull" if crosses(pts) else "path", "length": round(length, 2), "outside": round(length - inside, 2), "cap_mm": None if cap_mm is None else round(cap_mm, 2),
         "layer": layer, "sides": len(count), "plane": plane["layer"], "plane_net": plane["net"], "plane_share": round(plane["share"], 3), "plane_filled": filled,
         "height": round(plane["height"], 3) if known and plane["height"] else None, "return": back, "path_share": round(plane["path"], 3),
         "near": {"plane": n["layer"], "plane_net": n["net"], "path_share": round(n["path"], 3), "height": round(n["height"], 3) if known and n["height"] else None} if (n := plane["near"]) else None}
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


def _uf(farads: float) -> str:
    if farads < 0.99e-6:
        return f"{farads * 1e9:g} nF"
    return f"{farads * 1e6:g} µF"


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
    if (r := loop.reserve) and r["power"] and not loop.missing and out["severity"] < far_severity(r["mm"]):
        out = {"severity": far_severity(r["mm"]), "metric": f"pin to output capacitor of {_uf(SMALL_CAP_F)}", "value": r["mm"], "unit": "mm", "limit": LOCAL_CAP_MM}
    held = out["severity"]
    plain = loop.kind == "bridge" and out["metric"].startswith("pin to") and MAYBE_STILL not in loop.unsure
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
            and it["steps"] and all(text(s, "ref", "pin", "net") for s in it["steps"])
            and (_number(it.get("fine")) if it["state"] == "fine" else it.get("fine") is None or _number(it["fine"]))]


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and 0 < x < 1e4


def dump_loops(items: list[dict]) -> dict:
    """The ``loops`` section for the setup file."""
    return {"schema": SCHEMA, "items": sorted(items, key=lambda i: i["id"])}


def _item(ctx: Context, loop: Loop, state: str, note: str = "") -> dict:
    f = Finder(ctx)

    def uid(ref):
        fp = f.part(ref)
        return fp.uuid if fp else ""

    return {"id": loop.id, "state": state, "kind": loop.kind, "owner": {"ref": loop.owner, "part": uid(loop.owner)}, "switch": loop.switch,
            "return_net": loop.return_net, "missing": loop.missing, "note": note[:500], "at": time.time(), **({"fine": loop.fine} if loop.fine else {}), **({"placed": loop.placed} if loop.placed else {}),
            "steps": [{"ref": p.footprint, "pin": p.number, "net": p.net, "part": uid(p.footprint), "pad": p.uuid, "fitted": not not_fitted(f.part(p.footprint))} for p in ([loop.pin] if loop.missing or not loop.ring else loop.ring)]}


def _where(fp: Footprint) -> dict:
    return {"part": fp.uuid or fp.ref, "at": [r3(v) for v in fp.at], "turn": r3(fp.angle % 360), "side": fp.side}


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
        elif s.get("fitted") in (True, False) and s["fitted"] == not_fitted(fp):  # only a change since the answer; older answers do not say
            look.append(f"{fp.ref} is now marked as {'not fitted' if s['fitted'] else 'fitted'}")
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
    placed = item.get("placed")  # by the part's id: its name can change when its symbol is pasted
    if cap is None or placed != _where(cap):
        placed = None
    return Loop(id=item["id"], owner=owner.ref if owner else item["owner"]["ref"], kind=item.get("kind") if item.get("kind") in KINDS else "drawn", ring=ring, pin=pin, cap=cap,
                reason={"confirmed": "confirmed by you", "corrected": "corrected by you", "drawn": "drawn by you", "rejected": "you said it is not a switching loop"}[item["state"]],
                notes=[f"your note: {item['note']}"] if item.get("note") else [], fine=item.get("fine"), missing=missing, ceramic_mm=slow, placed=placed, state=item["state"], look=list(dict.fromkeys(look)), return_net=back,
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
        if item["state"] == "fine":  # says nothing about the path: the tool's own proposal stays, with your word on its length
            if item["id"] in by_id:
                by_id[item["id"]].fine = item["fine"]
            continue
        l, own = resolve(ctx, item, f), by_id.pop(item["id"], None)
        if l.state == "rejected":
            rejected.append(l)
            continue
        if own is not None and l.missing:
            l.nearest, l.way = own.nearest, own.way
            if own.missing:
                l.ring, l.cap = own.ring, own.cap
            else:  # you agreed that a capacitor was missing; there is one now
                l.ring, l.pin, l.cap, l.missing, l.return_net = own.ring, own.pin, own.cap, "", own.return_net
                l.look.append(f"{own.cap.ref} now closes this loop")
        elif l.ring and not l.look and l.kind in _TOPS_UP and l.pin is not None and (fp := f.part(l.owner)):  # confirming the path does not add charge to the output
            l.reserve = f._reserve(fp, [l.pin], {l.return_net}, f.caps(l.owner, [l.pin], {l.return_net}))
        if own is not None and not l.missing and own.ring and l.ring:
            if not _same_ring(own.ring, l.ring):
                l.tool_reads = [_label(p) for p in own.ring]
            elif not own.missing and l.pin is not None:  # of two capacitors in series the same one counts before and after your word on it
                l.cap, l.pin = own.cap, own.pin
        if l.pin is not None:  # else nothing of it is left on the board
            mine.append(l)
        elif own is not None:
            by_id[own.id] = own
    out = LoopSet()
    out.loops, out.rejected = mine + list(by_id.values()), rejected
    for l in out.loops:
        measure(ctx, l)
        if l.ring and not l.missing and (l.m["cap_mm"] or 0) > FAR_CAP_MM:
            l.notes.append(f"no capacitor within {FAR_CAP_MM:g} mm of {_label(l.pin)} closes this loop: the one that does, {l.cap.ref if l.cap else '?'}, is {l.m['cap_mm']:.1f} mm away, {l.m['length']:.0f} mm round")
        out.setdefault(l.owner, []).append(_plain(l))
    yours = [l for l in [*out.loops, *rejected] if l.state != "proposed"]
    settled = {l.owner for l in yours} | {p.footprint for l in yours for p in l.ring}
    done = {l.owner for l in out.loops} | {p.footprint for l in out.loops for p in l.ring}
    left: dict[str, dict] = {}
    for s in f.skipped:  # one entry per part; a part with a loop is still listed for a switch net that has none
        if s["ref"] in settled or s["ref"] in done and not s["nets"]:
            continue
        e = left.setdefault(s["ref"], {"ref": s["ref"], "reason": s["why"], "known": _refs(f.known(s)), "switch_nets": []})
        if s["why"] not in e["reason"]:
            e["reason"] += "; " + s["why"]
        e["switch_nets"] = sorted({*e["switch_nets"], *s["nets"]})
    out.skipped = list(left.values())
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
        "larger_cap": loop.larger, "reserve": loop.reserve, "legs": loop.legs, "fine": loop.fine, "missing": loop.missing or None,
        "nearest": {"ref": loop.nearest[1].ref, "value": loop.nearest[1].value, "mm": round(loop.nearest[0], 1), "serves": loop.nearest[3]} if loop.nearest else None,
        "readings": [{"when": why, "steps": _refs(ring)} for why, ring in loop.readings], "measured": {k: v for k, v in loop.m.items() if k != "score"},
        "reported": {k: j[k] for k in ("metric", "value", "unit", "limit", "caps")} | {"over_limit": j["severity"] > 0} if loop.ring or loop.missing else None,
        "may_move": bool(loop.ring) and ctx.isolation.status == "none",
    }


def loop_view(ctx: Context) -> dict:
    """Every loop, good ones included: {"loops", "rejected", "not_known": [{"ref", "reason"}], "ask": the id of the loop to ask about}. Those that wait for you come first."""
    found, f = find_loops(ctx), Finder(ctx)
    order = {"needs_look": 0, "proposed": 1}
    rows = sorted((to_dict(ctx, l, f) for l in found.loops), key=lambda d: (order.get(d["state"], 2), d["certain"], d["owner"]))
    return {"loops": rows, "rejected": [{"id": l.id, "owner": l.owner, "kind": l.kind} for l in found.rejected], "not_known": found.skipped,
            "ask": ask.id if (ask := to_ask(ctx)) else None}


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
        return {"ref": c["cap"].ref, "value": c["cap"].value, "mm": round(c["d"], 1), "why": "ceramic" if c["type"] == "ceramic" else re.sub(r"^an? | capacitor$", "", _type_words(c["cap"])) or "type unknown", "warning": "; ".join(warn)}

    ranked = sorted(caps, key=lambda c: (c["serves"] is not None, c["type"] == "bulk", not Finder.enough(c), c["d"]))
    small = [c for c in ranked[limit:] if not Finder.enough(c) and not c["serves"] and c["d"] < min((x["d"] for x in ranked[:limit]), default=0.0)]
    out = ranked[:limit - 1] + small[:1] if small and limit > 1 else ranked[:limit]
    lent = [c for c in caps if c["serves"] and Finder.enough(c) and c["type"] != "bulk" and c not in out and c["d"] < 0.8 * min((x["d"] for x in out), default=0.0)]
    if lent and limit > 1:  # clearly nearer than all of them, though another chip has it closer
        out = [min(lent, key=lambda c: c["d"]), *out[:limit - 1]]
    return [row(c) for c in out]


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
    return replace(base, ring=ring, cap=cap, placed=None, pin=pin or ring[0], return_net=return_net, missing="", nearest=None, ceramic_mm=None, larger=None, reserve=None, readings=[], unsure=[], notes=[], look=[], tool_reads=[], legs=[], fine=None, m={})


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


def fine(ctx: Context, items: list[dict], loop_id: str, note: str = "") -> list[dict]:
    """"That's fine": this loop may be as long as it is now. It is not asked about again, and its length is only noted,
    until it grows by more than GROWN_MM. What you said about its path stays; without that, the path stays a proposal."""
    l = get_loop(ctx, loop_id)
    if not l.ring or l.missing or l.state == "rejected":
        raise ValueError("this loop has no length to call fine: a part or a capacitor of it is missing" if l.state != "rejected" else "you said this is not a switching loop")
    if l.look:
        raise ValueError(f"this loop needs another look first: {'; '.join(l.look)}")
    old = next((i for i in items if i["id"] == loop_id), None)
    length = round(l.m["length"], 2)
    if old is not None and old["state"] != "fine":
        return _put(items, {**old, "fine": length, "note": note[:500] or old.get("note", "")})
    return _put(items, {**_item(ctx, l, "fine", note), "fine": length})


def not_fine(items: list[dict], loop_id: str) -> list[dict]:
    """Take only "that's fine" back; what you said about the path stays."""
    return [{k: v for k, v in i.items() if k != "fine"} if i["id"] == loop_id else i for i in items if i["id"] != loop_id or i["state"] != "fine"]


def forget(items: list[dict], loop_id: str) -> list[dict]:
    """Take your word back: the tool's proposal, if it has one, returns."""
    return [i for i in items if i["id"] != loop_id]


def _placed(ctx: Context, loop: Loop, at: dict[str, Footprint], hold: bool = False) -> tuple[Loop, Finder]:
    """The loop with the parts of ``at`` in their new places. ``hold``: with its own pads, as if you had confirmed it."""
    f = Finder(ctx, at)

    def now(p: Pad) -> Pad:
        i = next((i for i, q in enumerate(ctx.board.footprints[f.refs[p.footprint]].pads) if q is p), None) if p.footprint in at else None
        return p if i is None else at[p.footprint].pads[i]

    new = None
    if loop.state == "proposed" and not hold:
        owner = f.part(loop.owner)
        again = f.chip(owner) if f.chip_part(owner) else f.bridge(loop.switch) if loop.kind == "bridge" else []
        new = next((l for l in again if l.id == loop.id), None)
    if new is None:
        new = replace(loop, ring=[now(p) for p in loop.ring], pin=now(loop.pin), m={})
    new.fine = loop.fine
    measure(ctx, new)
    return new, f


def _change(was: dict, now: dict) -> dict | None:
    """{"length", "area" (now less before), "verdict": "better" | "worse" | "same" | "mixed"}."""
    if "length" not in was or "length" not in now:
        return None
    d = {k: round(now[k] - was[k], 2) for k in ("length", "area")}
    up, down = any(v > 0.05 for v in d.values()), any(v < -0.05 for v in d.values())
    return {**d, "verdict": "mixed" if up and down else "worse" if up else "better" if down else "same"}


def recompute(ctx: Context, loop: Loop | str, moves: list[dict]) -> dict:
    """The loop with parts moved: ``moves`` = [{"ref", "dx", "dy", "turn"}] (mm, y down; degrees counter-clockwise).
    Writes nothing and changes nothing in ``ctx``. A proposal is recognised anew, so another capacitor may take over; a
    loop of yours keeps its parts. ``overlaps`` lists the parts whose boxes the moved ones touch, ``change`` compares
    with the saved places: a longer path is never "better", whatever its area does."""
    loop = get_loop(ctx, loop)
    at: dict[str, Footprint] = {}
    base = Finder(ctx)
    for mv in moves:
        fp = at.get(mv["ref"]) or base.part(mv["ref"])
        if fp is None:
            raise ValueError(f"there is no part {mv['ref']} on this board")
        at[mv["ref"]] = moved(fp, float(mv.get("dx", 0)), float(mv.get("dy", 0)), float(mv.get("turn", 0)))
    new, f = _placed(ctx, loop, at)
    return {**to_dict(ctx, new, f), "change": _change(loop.m, new.m), "overlaps": sorted({o for r in at for o in _overlaps(f, at[r])})}


# ---- where a part would do better ------------------------------------------------------------------------------


def _box(fp: Footprint):
    return fp.bbox or (unary_union([p.poly for p in fp.pads]).bounds if fp.pads else (*fp.at, *fp.at))


def _both_sides(fp: Footprint) -> bool:
    return bool(fp.holes) or any(p.kind == "thru_hole" for p in fp.pads)


def _in_the_way(finder: Finder, fp: Footprint) -> list[Footprint]:
    """The parts that cannot share a place with ``fp``: those on its side, and those that go through the board."""
    from .stitch_caps import outlines  # that module builds on this one

    if (drawn := finder.__dict__.get("_drawn")) is None:  # the outline of a motor the board sits on is no body
        drawn = finder.__dict__["_drawn"] = outlines(finder.ctx.board, "F") | outlines(finder.ctx.board, "B")
    through = _both_sides(fp)
    return [o for o in finder.fps if o.ref != fp.ref and o.ref not in drawn and (o.pads or o.holes) and (o.side == fp.side or through or _both_sides(o))]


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


def _kind_only(j: dict) -> bool:
    """Is the kind or the value of the nearest capacitor the fault, and not the way round? Then moving it changes nothing."""
    return j["metric"].startswith("pin to ceramic") or j["metric"].endswith(_uf(SMALL_CAP_F))


def _bare(ctx: Context) -> list:
    """The vias without any distance round them. A part on top of one needs it moved or filled, whatever its net."""
    return [Point(v.at).buffer(v.size / 2 - 0.01, quad_segs=2) for v in ctx.board.vias]


def _hot_nets(ctx: Context, finder: Finder) -> set[str]:
    """Supplies, whatever a switched loop runs through, and the outputs of chips: no pad of another net may come to lie on their copper."""
    if (kept := finder.__dict__.get("_hot")) is None:
        kept = {n for n, x in ctx.roles.items() if x.role in ("power", "switch_node")} | {n for l in find_loops(ctx).loops for n in l.nets | {l.switch} | {p.net for p in l.ring}}
        kept |= {p.net for fp in finder.fps if finder.chip_part(fp) for p in fp.pads if p.pintype == "power_out" or _OUT_PIN.match(_pin(p))}
        kept |= {p.net for fp in finder.fps for p in fp.pads if p.net and finder.rail(p.net)}
        kept = finder.__dict__["_hot"] = kept - ctx.ground_nets - {""}
    return kept


def _lands_on(ctx: Context, finder: Finder, new: Footprint) -> str:
    """The net of a supply or of switched copper whose pour a pad would come to lie in, or "". Pours of the part's own two nets do not
    count: ``_stands`` proves that each pad still gets to its net."""
    hot = _hot_nets(ctx, finder) - {p.net for p in new.pads}
    return next((z.net for z in ctx.board.zones if z.net in hot and not z.keepout
                 for p in new.pads for y in p.layers if any(g.intersection(p.poly).area > 0.01 for g in z.fills.get(y, ()))), "")


def _beside(finder: Finder, loop: Loop, but: str) -> tuple[Footprint, float] | None:
    """The other ceramic capacitor that closes this loop on the shortest way: (it, the loop's length with it)."""
    way = way_of(loop)
    if len(way) < 2:
        return None
    rows = [(_long(shortest_ring([c["plus"], *[[p] for p in way], c["minus"]])), c["cap"].ref, c["cap"]) for c in finder.caps(loop.owner, [way[0]], {way[-1].net}, (but,)) if c["type"] != "bulk" and finder.enough(c)]
    return (min(rows)[2], min(rows)[0]) if rows else None


def _stands(ctx: Context, loop: Loop, fp: Footprint, dx: float, dy: float, turn: int) -> dict | None:
    """What keeps the part from standing there, by the rules of the search for a new capacitor's place: {"code", "text", "at"}."""
    from .loop_caps import can_stand  # that module builds on this one

    return can_stand(ctx, loop, fp.ref, (round(fp.at[0] + dx, 3), round(fp.at[1] + dy, 3)), turn)


def better_place(ctx: Context, loop: Loop, others: list[Loop], by_length: bool = False) -> tuple[dict | None, str]:
    """``_better_place``, once per loop: {"ref", "dx", "dy", "turn", "before", "after", "metric", "unit", "clears"} and why there is none."""
    kept = loop.__dict__.setdefault("_moves", {})
    if by_length not in kept:
        kept[by_length] = _better_place(ctx, loop, others, by_length)
    row, why = kept[by_length]
    return row and dict(row), why


def _better_place(ctx: Context, loop: Loop, others: list[Loop], by_length: bool) -> tuple[dict | None, str]:
    """({"ref", "dx", "dy", "turn", "before", "after", "metric", "unit", "clears"}, why there is none).

    ``by_length``: judge the move by the loop's length, whatever limit applies to it. The smallest move of one part that comes within 5 % of the shortest loop its free places allow. Free: no other
    part's box, inside the outline, and no via of any net under it. Of up to MOVE_TRIES
    such places, the first where the part can stand wins (``_stands``: nothing in the way, and each pad gets to its own net there)."""
    way = way_of(loop)
    if ctx.isolation.status != "none" and (len(way) < 2 or isolation.may_join(ctx, way[0].net, way[-1].net)):
        return None, "circuits on this board may be isolated from each other"
    if loop.missing or not loop.ring or not by_length and _kind_only(judge(ctx, loop)):
        return None, "there is no capacitor to move"
    f = Finder(ctx)
    parts, why = _movable(f, loop, others)
    now, ring, n = judge(ctx, loop), loop.ring, len(loop.ring)
    if by_length:
        now = {**now, "metric": "hot-loop length", "value": round(loop.m["length"], 1), "unit": "mm"}
    vias = [(v.net, Point(v.at).buffer(v.size / 2 + 0.2, quad_segs=2)) for v in ctx.board.vias]
    tree, bare = shapely.STRtree([g for _, g in vias]), shapely.STRtree(_bare(ctx))
    inner = ctx.board.outline.buffer(-0.3) if ctx.board.outline is not None else None
    k = int(MOVE_REACH_MM / MOVE_STEP_MM)
    gx, gy = (g.ravel() * MOVE_STEP_MM for g in np.meshgrid(np.arange(-k, k + 1), np.arange(-k, k + 1)))
    key = {"hot-loop area": "area", "hot-loop length": "length"}.get(now["metric"], "cap_mm")
    best = None
    keep = isolation.forbidden(ctx, way[0].net, way[-1].net, own=tuple(sorted({p.net for p in way}))) if ctx.isolation.status != "none" else Polygon()
    for fp in parts:
        i = next((i for i in range(n) if ring[i].footprint == ring[(i + 1) % n].footprint == fp.ref), None)
        if i is None:
            continue
        ia, ib = (next(x for x, q in enumerate(fp.pads) if q is p) for p in (ring[i], ring[(i + 1) % n]))
        before, after = np.array(ring[i - 1].center), np.array(ring[(i + 2) % n].center)
        if {p.net for p in fp.pads if p.net} != {ring[i].net, ring[(i + 1) % n].net}:  # whether a third net gets there is not looked at
            continue
        others_box, rows, turned = np.array([_box(o) for o in _in_the_way(f, fp)], float), [], {}
        for turn in (0, 90, 180, 270):
            t = turned[turn] = moved(fp, 0, 0, turn)
            pa, pb = np.array(t.pads[ia].center), np.array(t.pads[ib].center)
            aim = (before + after) / 2 - (pa + pb) / 2
            dx, dy = np.round(aim[0] + gx, 1), np.round(aim[1] + gy, 1)
            d = np.hypot(pa[0] + dx - before[0], pa[1] + dy - before[1]) + np.hypot(pb[0] + dx - after[0], pb[1] + dy - after[1])
            free = ~_hits(_box(t), others_box, dx, dy, -PART_GAP_MM).any(axis=1)
            rows += [(float(d[q]), turn, float(dx[q]), float(dy[q])) for q in np.flatnonzero(free)]
        rows.sort(key=lambda r: (r[0], r[1]))
        was = math.dist(before, ring[i].center) + math.dist(ring[(i + 1) % n].center, after)
        def spot(turn, dx, dy):  # the middle between the two pads: a part's origin can lie at one of them
            (ax, ay), (bx, by) = (turned[turn].pads[x].center for x in (ia, ib))
            return turn, round((ax + bx) / 2 + dx, 1) + 0.0, round((ay + by) / 2 + dy, 1) + 0.0

        first, legal, legs, beside = None, [], {}, _beside(f, loop, fp.ref)
        for d, turn, dx, dy in rows:
            if d > was - 0.1 or first is not None and d > first + 0.05 * loop.m["length"]:
                break
            t = turned[turn]
            x0, y0, x1, y1 = _box(t)
            if inner is not None and not inner.contains(shapely.box(x0 + dx, y0 + dy, x1 + dx, y1 + dy)):
                continue
            if not keep.is_empty and (keep.intersects(shapely.box(x0 + dx, y0 + dy, x1 + dx, y1 + dy)) or not all(
                    isolation.way_clear(ctx, way[0].net, way[-1].net, q.poly, t.pads[k_].center[0] + dx, t.pads[k_].center[1] + dy)[0] for k_, q in ((ia, ring[i - 1]), (ib, ring[(i + 2) % n])))):
                continue
            if any(vias[q][0] != p.net for p in t.pads for q in tree.query(shapely.affinity.translate(p.poly, dx, dy), predicate="intersects")) or len(
                    bare.query(shapely.box(x0 + dx, y0 + dy, x1 + dx, y1 + dy), predicate="intersects")):
                continue
            first = d if first is None else first
            legs[spot(turn, dx, dy)] = d, next((math.dist((t.pads[x].center[0] + dx, t.pads[x].center[1] + dy), end) for x, end in ((ia, before), (ib, after)) if t.pads[x].net in loop.nets | {loop.switch}), 0.0)
            legal.append((round(math.hypot(dx, dy), 3) + (0.5 if turn else 0.0), turn, dx, dy))  # own choice: a turn is worth half a mm
        def turned_away(turn, dx, dy):
            """At the same place, turned round, the loop is as short and the switched pad nearer to its pin."""
            _, x, y = here = spot(turn, dx, dy)
            (d, leg), (d2, leg2) = legs[here], legs.get(((turn + 180) % 360, x, y), (math.inf, 0.0))
            return d2 < d + 0.1 and leg2 < leg - 0.5

        tries, tried = [], sorted(r for r in legal if not turned_away(*r[-3:]))
        while tried and len(tries) < MOVE_TRIES:  # not five times nearly the same place
            tries.append(tried[0])
            tried = [t for t in tried if t[1] != tries[-1][1] or math.dist(t[2:], tries[-1][2:]) >= MOVE_APART_MM]
        for _, turn, dx, dy in tries:
            new, _ = _placed(ctx, loop, {fp.ref: moved(fp, dx, dy, turn)}, hold=True)  # the same number before and after your word on it
            j, value = judge(ctx, new), new.m.get(key)
            if value is None or new.missing or fp.ref not in {p.footprint for p in new.ring} or new.m["length"] > loop.m["length"] or now["value"] - value < max(0.1, MOVE_GAIN * now["value"]):
                continue
            if new.m["length"] > (1 - MOVE_GAIN) * loop.m["length"] and beside and beside[1] <= new.m["length"] * 1.02:
                why = f"{beside[0].ref} ({_value(beside[0])}) already closes this loop at {beside[1]:.0f} mm, and moving {fp.ref} gives no shorter one"
                continue
            row = {"ref": fp.ref, "dx": round(dx, 1) + 0.0, "dy": round(dy, 1) + 0.0, "turn": turn, "before": now["value"], "after": round(value, 1), "metric": now["metric"], "unit": now["unit"],
                   "clears": j["severity"] == 0}
            if stop := _stands(ctx, loop, fp, dx, dy, turn):
                why = why or f"where {fp.ref} would do better, it cannot stand: {stop['text']}"
                continue
            if lands := _lands_on(ctx, f, moved(fp, dx, dy, turn)):
                why = why or f"where {fp.ref} would do better, one of its pads would lie on the copper of {ctx.name(lands)}"
                continue
            if best is None or (not row["clears"], row["after"]) < (not best["clears"], best["after"]):
                best = row
            break
    return best, "" if best else why or f"no move of one part was found that shortens it by {MOVE_GAIN:.0%}"


def describe_move(mv: dict) -> str:
    bits = [f"{abs(mv[k]):g} mm {pos if mv[k] > 0 else neg}" for k, pos, neg in (("dx", "right", "left"), ("dy", "down", "up")) if mv[k]]
    turn = {90: "turn it 90° counter-clockwise", 180: "turn it by 180°", 270: "turn it 90° clockwise"}.get(mv["turn"], "")
    if not bits:
        return turn.replace("turn it", f"Turn {mv['ref']}")
    return f"Move {mv['ref']} {' and '.join(bits)}" + (f" and {turn}" if turn else "")


# ---- the next step ------------------------------------------------------------------------------------------------


def way_of(loop: Loop) -> list[Pad]:
    """The path without its capacitor, from the supply pad to the return pad. For a loop of yours it is your path."""
    ring, n = loop.ring, len(loop.ring)
    if ring and loop.cap is not None and not (loop.missing and loop.way):
        i = next((i for i in range(n) if ring[i].footprint == ring[(i + 1) % n].footprint == loop.cap.ref), None)
        if i is not None:
            rest = [ring[(i + 2 + k) % n] for k in range(n - 2)]
            if rest and rest[0].net != loop.pin.net:
                rest = rest[::-1]
            pair = lambda x: len(rest) >= 4 and x[0].footprint == x[1].footprint and re.match(r"C\d", x[0].footprint)  # noqa: E731
            if pair(rest[:2]):  # a second capacitor in series: a new one goes straight across both
                rest = rest[2:]
            if pair(rest[-2:]):
                rest = rest[:-2]
            return rest
    return loop.way


def _open_long(way: list[Pad]) -> float:
    return sum(math.dist(a.center, b.center) for a, b in zip(way, way[1:]))


def _best_spot(ctx: Context, way: list[Pad], apart: bool = True) -> float | None:
    """The shortest this loop can become with an 0805 across the ends of ``way``: whole length in mm, with the way through the board
    where the part sits on the other side. No promise that the spot is free: only the bodies of the loop's own parts are kept out, LOCAL_CAP_MM
    from the first pin, and (``apart``) the distance to a circuit that may be isolated from this one. None if nothing is left within that."""
    a, b = way[0], way[-1]
    f, (w, h, half, pw, ph) = Finder(ctx), NEW_CAP_MM
    cu, own = ctx.board.copper_layers, [f.part(ref) for ref in dict.fromkeys(p.footprint for p in way)]
    nets = a.net, b.net
    keep = isolation.forbidden(ctx, *nets, own=tuple(sorted({p.net for p in way}))) if apart else Polygon()
    k = int(MOVE_REACH_MM / MOVE_STEP_MM)
    gx, gy = (g.ravel() * MOVE_STEP_MM for g in np.meshgrid(np.arange(-k, k + 1), np.arange(-k, k + 1)))
    part = min(0.5, LOCAL_CAP_MM / 2 / max(math.dist(a.center, b.center), 1e-6))  # between the two ends, but never far from the first
    x, y = (p + part * (q - p) + g for p, q, g in zip(a.center, b.center, (gx, gy)))
    around = lambda px, py, bw, bh: shapely.box(px - bw / 2, py - bh / 2, px + bw / 2, py + bh / 2)  # noqa: E731
    best = math.inf
    for layer in dict.fromkeys((cu[0], cu[-1])):
        side = "F" if layer == cu[0] else "B"
        boxes = np.array([b for o in own for b in ([_box(o)] if o.side == side else [p.poly.bounds for p in o.pads if layer in p.layers])], float).reshape(-1, 4)  # under a part that goes through the board only its pins are in the way
        through = sum(layer not in p.layers for p in (a, b)) * ctx.board.thickness
        for ux, uy in ((1, 0), (0, -1), (-1, 0), (0, 1)):  # from its supply pad to its other pad
            bw, bh, qw, qh = (w, h, pw, ph) if ux else (h, w, ph, pw)
            ok = ~_hits((-bw / 2, -bh / 2, bw / 2, bh / 2), boxes, x, y).any(axis=1)
            px, py = x[ok], y[ok]
            d = np.hypot(px - half * ux - a.center[0], py - half * uy - a.center[1]) + np.hypot(px + half * ux - b.center[0], py + half * uy - b.center[1]) + 2 * half + through
            order = np.argsort(d, kind="stable")
            for n in range(0, len(order), 200):  # the shortest ones first: mostly the first lot already has one
                q = order[n:n + 200]
                q = q[d[q] < best]
                if not len(q):
                    break
                q = q[shapely.distance(around(px[q] - half * ux, py[q] - half * uy, qw, qh), a.poly) <= LOCAL_CAP_MM]
                if len(q) and not keep.is_empty:
                    q = q[~shapely.intersects(keep, around(px[q], py[q], bw, bh))]
                    if len(q):
                        q = q[isolation.way_clear(ctx, *nets, a.poly, px[q] - half * ux, py[q] - half * uy) & isolation.way_clear(ctx, *nets, b.poly, px[q] + half * ux, py[q] + half * uy)]
                if len(q):
                    best = float(d[q[0]])
                    break
    return None if best == math.inf else round(best + _open_long(way), 1)


def _short(p: Pad) -> dict:
    return {"ref": p.footprint, "number": p.number, "net": p.net, "at": [r3(c) for c in p.center], "layers": list(p.layers)}


def _over(ctx: Context, loop: Loop) -> bool:
    return bool(loop.ring or loop.missing) and not _quiet(loop) and judge(ctx, loop)["severity"] > 0


def capacitor_need(ctx: Context, loop: Loop | str) -> dict:
    """What a new capacitor for this loop has to do, for the part of the tool that places it: work/round5/API.md. "possible"
    is true only for a loop you confirmed, corrected or drew; it never leads across a possible isolation gap."""
    loop = get_loop(ctx, loop)
    if (kept := loop.__dict__.get("_need")) is not None:
        return kept
    way, j = way_of(loop), judge(ctx, loop)
    out = {"loop_id": loop.id, "owner": loop.owner, "kind": loop.kind, "possible": False, "reason": None, "supply": loop.pin.net, "return": way[-1].net if way else loop.return_net, "near": None, "also": None,
           "path_mm": None, "today": None, "target": None, "best": None, "estimate": None, "min_farads": MIN_CAP_F, "size": "", "sheet": "", "rating": "", "volts": None, "layer": None, "both": False, "gap": ctx.isolation.status != "none"}
    loop.__dict__["_need"] = out  # with the loop, so that it goes when the loop does

    def no(code, text):
        out["reason"] = {"code": code, "text": text}
        return out

    if not _over(ctx, loop):
        return no("not_over", "This loop is over no limit.")
    if len(way) < 2 or way[0].net == way[-1].net:
        return no("no_return", "The way of the current back to the supply is not known.")
    a, b = way[0], way[-1]
    out |= {"supply": a.net, "path_mm": round(_open_long(way), 1), "layer": a.layers[0], "both": len(a.layers) > 1 and len(b.layers) > 1,
            "near": {"supply": _short(a), "return": _short(b)}}
    f = Finder(ctx)
    out["also"] = {k: [_short(q) for q in f.part(p.footprint).pads if q.net == p.net and q is not p][:20] for k, p in (("supply", a), ("return", b))}
    m, length = loop.m, None
    if loop.ring:
        length = m["length"]
        out["today"] = {"length": round(length, 1), "area": round(m["area"], 1), "cap": loop.cap.ref if loop.cap else None, "cap_mm": m["cap_mm"]}
    charge = j["metric"].endswith(_uf(SMALL_CAP_F))
    close = [c for c in f.caps(loop.owner, [a], {b.net}) if c["type"] != "bulk" and c["d"] <= LOCAL_CAP_MM]
    enough = any(c["farads"] is None for c in close) or sum(c["farads"] or 0 for c in close) >= SMALL_CAP_F * 0.99
    chip = f.part(loop.owner)
    out["min_farads"] = MIN_CAP_F if enough else SMALL_CAP_F
    out["size"] = f"{_uf(MIN_CAP_F)} or more" if enough else "several µF"
    whose = loop.owner if chip and f.kind(chip) not in ("Q", "D") else "the part that drives the transistors" if loop.kind == "bridge" else "the converter"
    out["sheet"] = "" if enough else whose
    out["rating"] = "" if enough else f"No larger ceramic one is near, so take the value from the data sheet of {whose}. "
    out["target"] = {"length": None if charge or length is None else round((1 - MOVE_GAIN) * length, 1), "pin_mm": LOCAL_CAP_MM}
    if (v := isolation.volts_between(ctx, a.net, b.net)) and v.get("value"):
        out["volts"] = v
    out["rating"] += isolation.rating_words(v, ctx.name(a.net), ctx.name(b.net))
    bar = isolation.may_join(ctx, a.net, b.net)
    if bar and bar["code"] == "gap":
        return no("isolation", f"{ctx.barrier_note()}.")  # without "choose a part rated for it": no part belongs there
    if bar:  # said in words only: which part it takes and how far away its copper has to stay is not the tool's to say
        best = out["path_mm"] + math.dist(a.center, b.center)
    elif (best := _best_spot(ctx, way)) is None:
        if out["gap"] and _best_spot(ctx, way, apart=False) is not None:
            return no("isolation", "The tool places no capacitor this close to a possible isolation gap. One that stays wholly on one side may be possible; check it yourself.")
        best = out["path_mm"] + math.dist(a.center, b.center)  # its own parts lie all round the pin: then only the shortest there can be is known
    out["best"] = {"length": round(best, 1)}
    farads = parse_farads(loop.cap.value) if loop.cap else None
    if loop.placed and not loop.missing and not charge:
        return no("has_one", f"{loop.cap.ref} ({_value(loop.cap)}) stands at the best free place the search found for it; {out['path_mm']:.0f} of the loop's {length:.0f} mm do not depend on it.")
    if loop.state in ("corrected", "drawn") and loop.yours and not loop.missing and not charge and cap_type(loop.cap) != "bulk" and farads and farads >= SMALL_CAP_F * 0.99 and m["cap_mm"] <= LOCAL_CAP_MM:
        return no("has_one", f"{loop.cap.ref} ({_value(loop.cap)}), {m['cap_mm']:.1f} mm from {_label(a)}, is the capacitor you chose for this loop; {out['path_mm']:.0f} of its {length:.0f} mm do not depend on the capacitor.")
    slow = j["metric"].startswith("pin to ceramic")  # the kind is the fault: a ceramic one is also worth it where the loop is short anyway
    if slow and out["target"]["length"] is not None and best <= ASK_MM:
        out["target"]["length"] = None
    if out["target"]["length"] is not None and best > out["target"]["length"]:
        digits = next((k for k in (0, 1) if round(best, k) >= (1 - MOVE_GAIN) * round(length, k)), 2)  # as many as it takes for the numbers to bear out the sentence
        return no("too_little", f"A capacitor at {_label(a)} from {ctx.name(a.net)} to {ctx.name(b.net)} {'shortens this loop by less than a fifth' if best < length else 'does not shorten this loop'}: {length:.{digits}f} mm today, at best {best:.{digits}f} mm.")
    if bar:
        return no(bar["code"], bar["text"])
    if not loop.certain:
        return no("not_sure", "The tool is not sure of this loop. Confirm or correct it first.")
    if not loop.yours:
        return no("not_confirmed", "Confirm this loop first.")
    out["possible"] = True
    return out


def with_capacitor(ctx: Context, items: list[dict], loop_id: str, ref: str, placed: bool = False) -> list[dict]:
    """The saved loops with ``ref`` as the capacitor of a loop of yours; the rest of its path stays as you confirmed it. Also for
    a loop that had none. ``placed``: the search for a place put it there; as long as it stays there, no step asks to clear another
    place for it. ValueError if the part does not join the two ends, or if the loop is not yours."""
    loop, f = get_loop(ctx, loop_id), Finder(ctx)
    fp, way = f.part(ref), way_of(loop)
    if loop.state not in USER_STATES:
        raise ValueError("this loop is not confirmed")
    if fp is None or f.kind(fp) != "C":
        raise ValueError(f"there is no capacitor {ref} on this board")
    if len(way) < 2:
        raise ValueError("the way of this loop is not known")
    ends = [[p for p in fp.pads if p.net == way[i].net] for i in (0, -1)]
    if not all(ends):
        raise ValueError(f"{ref} does not join {ctx.name(way[0].net)} and {ctx.name(way[-1].net)}")
    ring = shortest_ring([ends[0], *[[p] for p in way], ends[1]])
    note = next((i.get("note", "") for i in items if i["id"] == loop_id), "")
    new = correct(ctx, items, loop_id, _refs(ring), way[-1].net, note)
    return [{**i, "placed": _where(fp)} if placed and i["id"] == loop_id else i for i in new]


def next_step(ctx: Context, loop: Loop | str) -> dict | None:
    """The one next step for a loop over its limit, the first that works: move a part; the same with something in the way,
    named; add a capacitor; or a plain no with the measured reason. {"kind", "text", "confirm_first", "move", "blockers",
    "need", "why"}. None if the loop is over no limit, or if you called it fine."""
    loop = get_loop(ctx, loop)
    if not _over(ctx, loop):
        return None
    if loop.__dict__.get("_next") is None:
        loop.__dict__["_next"] = _step(ctx, loop)
    return loop.__dict__["_next"]


def _step(ctx: Context, loop: Loop) -> dict:
    others = find_loops(ctx).loops
    out = {"kind": "none", "text": "", "confirm_first": not loop.certain, "move": None, "blockers": [], "need": None, "why": None, "notes": []}
    move, why = better_place(ctx, loop, others)
    need = None if move else capacitor_need(ctx, loop)
    code = need["reason"]["code"] if need and need["reason"] else ""
    if code in ("mains", "high"):
        looks = need["reason"]["text"].split(" No place is offered")[0]
        need["reason"]["text"] = f"{looks} A capacitor at {_label(way_of(loop)[0])} would shorten this loop, but it has to be rated for that, so no place is offered."
    if move:
        out["kind"] = "move"
    elif code in ("", "not_confirmed", "not_sure"):
        out |= {"kind": "add_capacitor", "confirm_first": not loop.yours}
    if not loop.certain:
        later = {"move": "to move a part", "add_capacitor": "to add a capacitor", "none": ""}[out["kind"]]
        out["text"] = "Confirm or correct this loop first." + (f" If the path is right, the next step is {later}." if later else f" {need['reason']['text']}")
        if not later:
            out["why"] = {"code": code, "text": need["reason"]["text"], "numbers": {}}
        return out
    if move:
        out |= {"move": move, "text": f"{describe_move(move)}: {move['before']:g} → {move['after']:g} {move['unit']}.", "notes": ["its old traces have to be redrawn"]}
        return out
    a = need["near"] and need["near"]["supply"]
    if out["kind"] == "add_capacitor":
        t, best = need["today"], need["best"]["length"]
        cap, v = loop.cap, need["volts"]
        gain = (f"Loop today {t['length']:.0f} mm through {cap.ref}, at best about {best:.0f} mm." if t and need["target"]["length"] is not None else
                f"Loop today {t['length']:.0f} mm through {cap.ref} ({_value(cap)}): it lacks {'charge' if judge(ctx, loop)['metric'].endswith(_uf(SMALL_CAP_F)) else 'a fast capacitor'}, not a shorter way." if t else
                f"No capacitor closes this loop today; with one, at best about {best:.0f} mm.")
        out["notes"] = [f"{v['value']:g} V here: rated {math.ceil(v['value'] / isolation.RATED_SHARE - 1e-9):g} V or more" if v else "voltage not known: check it, and rate the part clearly above it",
                        *([f"value from the data sheet of {need['sheet']}"] if need["sheet"] else []),
                        *([f"{cap.ref} stands beside {loop.nearest[3]}"] if t and loop.missing and loop.nearest and loop.nearest[3] else []),
                        *([f"{cap.ref} stays: the new one is added to it"] if t and cap_type(cap) == "bulk" else []),
                        *([] if loop.yours else ["confirm this loop first"])]
        out |= {"need": need, "text": f"Add a ceramic capacitor of {need['size']} at {a['ref']}.{_label(way_of(loop)[0]).split('.', 1)[1]}, from {ctx.name(need['supply'])} to {ctx.name(need['return'])}. {gain}"}
        return out
    text, numbers = need["reason"]["text"], {}
    way = way_of(loop)
    if code == "too_little":
        legs = sorted(((math.dist(p.center, q.center), p, q) for p, q in zip(way, way[1:])), key=lambda x: -x[0])
        d, p, q = legs[0]
        numbers = {"length": need["today"]["length"], "with_capacitor": need["best"]["length"], "without_capacitor": need["path_mm"], "longest_leg": round(d, 1), "from": _label(p), "to": _label(q)}
        out["notes"] = [f"{need['path_mm']:.0f} mm of it do not depend on the capacitor", f"longest stretch: {d:.0f} mm, {'inside ' + p.footprint if p.footprint == q.footprint else f'between {_label(p)} and {_label(q)}'}"]
        if why and ("also serves" in why or "already closes" in why):
            out["notes"].append(why)
    elif code == "isolation" and need["path_mm"] and not isolation.may_join(ctx, need["supply"], need["return"]):
        out["notes"] = ["only a capacitor was tried, not moving a transistor or a transformer"]
    out |= {"text": text, "why": {"code": code, "text": text, "numbers": numbers}}
    return out


# ---- the check ----------------------------------------------------------------------------------------------------


def _ask(loop: Loop) -> str:
    if loop.look:
        return f" You confirmed this loop, but it needs another look: {'; '.join(loop.look)}."
    if loop.yours:
        return ""
    return " This loop is the tool's reading" + (f", and it is not sure: {'; '.join(loop.unsure)}" if loop.unsure else "") + ". Please confirm or correct it."


def _same_fault(ctx: Context, loop: Loop) -> str:
    return "|".join(["bridge", loop.pin.net, judge(ctx, loop)["metric"], *sorted(Finder(ctx).behind(loop.switch))])


def _copies(ctx: Context, loop: Loop, everything: list[Loop]) -> str:
    """A key shared by the copies of one stage that a board repeats, or "": the same parts and pins round the loop on the same supply, over
    the same limit of size. A stage that lacks its capacitor is no such copy: each one needs a part of its own."""
    def drawn(l):
        if not l.ring or l.missing or judge(ctx, l)["metric"].startswith("pin to"):
            return None
        parts = [ctx.board.footprint(p.footprint) for p in l.ring]
        return (l.kind, l.pin.net, judge(ctx, l)["metric"], *((f.value, f.lib_id, p.number) for f, p in zip(parts, l.ring)))

    mine = drawn(loop)
    if mine is None or not any(l is not loop and l.owner != loop.owner and drawn(l) == mine for l in everything):
        return ""
    if loop.kind == "bridge" and any(l.kind == "bridge" and l.ring and _same_fault(ctx, l) == _same_fault(ctx, loop) and drawn(l) != mine for l in everything):
        return ""  # the phases of one bridge share an entry already, also where their parts differ
    return "copies|" + hashlib.sha1(repr(mine).encode()).hexdigest()[:12]


def _group(j: dict, loop: Loop) -> str:
    """The main list's group: a capacitor missing or too far from a known pad; a loop you confirmed; the tool's own reading."""
    return "capacitor" if j["metric"].startswith("pin to") and j["value"] > LOCAL_CAP_MM and j["severity"] > 0 else "confirmed" if loop.yours else "estimate"


def _finding(ctx: Context, loop: Loop, mine: list[Loop], everything: list[Loop], shorter: dict | None = None) -> Finding:
    j, m, name, pin = judge(ctx, loop), loop.m, loop.owner, loop.pin
    conf = 1.0 if loop.yours else min(ctx.net_conf(loop.switch) if loop.switch else 0.7, 0.9)
    what, distance = _label(pin), j["metric"].startswith("pin to")
    extra = {"loop": _group(j, loop), "loop_id": loop.id, "loop_state": "needs_look" if loop.look else loop.state}
    if loop.kind == "bridge":  # the phases of one bridge: one entry in the main list, see findings.fault_key
        extra["same_fault"] = _same_fault(ctx, loop)
    if again := _copies(ctx, loop, everything):
        extra["same_fault"] = again
    base = dict(check="hot_loop", key=name, metric_name=j["metric"], metric_value=j["value"], metric_unit=j["unit"], threshold=j["limit"], severity=j["severity"], confidence=conf,
                fix_kind="suggest", aggressor=1.0, extra=extra)
    unsure = "" if loop.certain else " (to be confirmed)"
    # a capacitor with both pads in one circuit may be added on a board with an isolation gap; one across it may not
    bar = isolation.may_join(ctx, pin.net, loop.return_net) if loop.return_net else {"code": "gap"} if ctx.isolation.status != "none" else None
    withheld = f"{ctx.barrier_note()}." if bar and bar["code"] == "gap" else ""
    keep = OWN_SIDE if ctx.isolation.status == "likely" else ""  # a gap that is only possible has no entry that explains it
    split = loop.kind == "bridge" and loop.return_net not in ctx.ground_nets | {""} and not Finder(ctx).low_ohm(loop.return_net, ctx.ground_nets, zero=True)  # between a positive and a negative supply
    if loop.missing:
        near, phases = loop.nearest, [l for l in mine if l.missing and l.kind == "bridge" and l.pin.net == pin.net]
        many = len(phases) > 1
        refs = list(dict.fromkeys(l.owner for l in phases)) if many else [name]
        base["key"] = refs[0]
        if near is None:
            far = "there is none farther away either"
            passed = _passed(ctx, phases if many else [loop], LOCAL_CAP_MM)
        else:
            passed = _passed(ctx, phases if many else [loop], near[0])
            which = "nearest one that serves no other chip" if not near[3] and any(x["serves"] for x in passed) else "nearest one"
            small = " and is too small to carry the edges" if not Finder.enough({"farads": parse_farads(near[1].value)}) else ""
            far = f"the {which}, {near[1].ref} ({_value(near[1])}), is {near[0]:.0f} mm away" + (f" and serves {near[3]}" if near[3] else "") + small
            if slow := _slow_type(near[1]):
                far += f". {slow}"
        own = " and serves no other chip" if near and near[3] and near[0] <= LOCAL_CAP_MM or any(x["serves"] and x["mm"] <= LOCAL_CAP_MM for x in passed) else ""
        above = _elsewhere(ctx, loop, passed, "Nearer, at {}," if near else "On this net, at {},")
        shapes = []
        for l in phases if many else [loop]:
            shapes += poly_shapes(l.pin.poly, l.pin.layers[0], "problem") + [Shape("circle", None, [r3(q) for q in l.pin.center], "fix", width=3.0)]
            if l.nearest:
                shapes.append(Shape("line", None, [[r3(q) for q in l.pin.center], [r3(q) for q in l.nearest[2].center]], "measure", 0.1, text=f"{l.nearest[0]:.1f} mm"))
        need = "an output" if loop.missing == "output" else "an input"
        fix = (withheld if withheld else
               f"Confirm this loop first; then add the capacitor.{keep}" if not loop.certain and loop.kind != "bridge" else
               f"Add {need} capacitor right at {what}{' and at each of the others' if many else ''}, on the same side as {pin.footprint}, with its other pad next to "
               + ("the low side's ground" if loop.kind == "bridge" and loop.return_net in ctx.ground_nets | {""} else f"the low side's pin on {ctx.name(loop.return_net)}" if loop.kind == "bridge" else f"{name}'s ground")
               + (_rating(ctx, pin.net, loop.return_net) if split else "") + ". Leave the capacitors that serve other chips where they are." + keep)
        return Finding(
            title=((who := _stage(ctx, loop, everything))[0].upper() + who[1:] + " has no output capacitor nearby" if loop.kind == "flyback-secondary" else
                   f"{', '.join(refs)} {'switch' if many else 'switches'} with no {loop.missing} capacitor nearby") + ("" if loop.kind == "bridge" else unsure),
            explanation=(f"{name} draws its switched current at {what} ({ctx.name(pin.net)}) and has no capacitor of {MIN_CAP_F * 1e9:g} nF or more within {LOCAL_CAP_MM:g} mm that leads from there to {ctx.name(loop.return_net) if loop.return_net else 'ground'}{own}: {far}.{above} "
                         f"The switched current then flows through the supply copper across the board, and that large loop radiates.{_least(loop)}" + (f" {' and '.join(x['pins'][0] for x in loop.legs)} both draw on this pin." if len(loop.legs) == 2 else "") + ("" if loop.kind == "bridge" else _ask(loop))),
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
    if (closer := _closer(ctx, m)) and m["basis"] == "height":
        plane += f" {closer}"
    ret = m["return"]
    if ret["vias"] and ret["on_layer"] is None:
        few = min(ret["vias"], key=ret["vias"].get)
        k = ret["vias"][few]
        plane += f" Its ground ends are not joined on one layer, and {few} has {'no via' if not k else f'{k} via' + 's' * (k > 1)} within {VIA_NEAR_MM:g} mm."
    slow = j["metric"].startswith("pin to ceramic")
    if slow:
        need = j["metric"].split()[3]
        passed, back = _passed(ctx, [loop], LOCAL_CAP_MM), ctx.name(loop.return_net)
        free = " that serves no other chip" if any(x["serves"] for x in _passed(ctx, [loop], math.inf)) else ""
        other = (f"The nearest one from {ctx.name(pin.net)} to {back}{free} that is not of such a type is {j['value']:g} mm away" if j["value"] < 99 else
                 f"There is no ceramic one from {ctx.name(pin.net)} to {back}{free}")
        also = sorted((x["cap"].ref for x in passed if x["same"]), key=_natural)
        known = _type_words(cap)
        return Finding(
            title=f"{name} has only {known.removesuffix(' capacitor')} {need} capacitor nearby" if known else f"{name}'s {need} capacitor {cap.ref} is of unknown type, and no ceramic one is nearby",
            explanation=(f"{name} draws its switched current at {what} ({ctx.name(pin.net)}), and {cap.ref} ({_value(cap)}){f', {known},' if known else ''} {f'and {', '.join(also)} are the only ones' if also else 'is the only one'} of "
                         f"{MIN_CAP_F * 1e9:g} nF or more within {LOCAL_CAP_MM:g} mm that {'lead' if also else 'leads'} from there to {back}{' and serves no other chip' * any(x['serves'] for x in passed)}.{_elsewhere(ctx, loop, passed, 'Also there, at {},')} {other}. {_slow_type(cap)}, and their current then looks for a longer way.{_ask(loop)}"),
            nets=[pin.net], refs=[name, cap.ref], layers=pin.layers[:1], item_uuids=[p.uuid for p in ring if p.uuid], shapes=shapes,
            fix=withheld or f"Add a ceramic {need} capacitor right at {what}, and keep {cap.ref}.{keep}",
            assumptions=[*j["caps"], "electrolytic and tantalum capacitors are recognised by their footprint and value"
                         if known else f"the type of {cap.ref} is unknown and was guessed from its footprint: please confirm it", f"{LOCAL_CAP_MM:g} mm and {MIN_CAP_F * 1e9:g} nF are our own choice, not cited limits"], **base)
    if loop.reserve and j["metric"].endswith(_uf(SMALL_CAP_F)):
        r, size = loop.reserve, _uf(SMALL_CAP_F)
        far = f"The next one of {size} or more, {r['ref']} ({r['value']}), is {r['mm']:.0f} mm away" if r["ref"] else f"No capacitor of {size} or more leads from {ctx.name(pin.net)} to {ctx.name(loop.return_net)}"
        passed = [x for x in _passed(ctx, [loop], r["mm"] if r["ref"] else LOCAL_CAP_MM, SMALL_CAP_F) if x["net"]]
        return Finding(
            title=f"{name} has less than {size} at its output" + unsure,
            explanation=(f"{name} feeds {ctx.name(pin.net)} at {what} in pulses, and between them a capacitor carries the load. Within {LOCAL_CAP_MM:g} mm, all that leads from there to {ctx.name(loop.return_net)} is {cap.ref} ({_value(cap)}) or the like, "
                         f"less than {size} together. {far}.{_elsewhere(ctx, loop, passed, 'Nearer, at {},' if r['ref'] else 'On this net, at {},')} The loop through {cap.ref} is {m['length']:.0f} mm round and carries only the fast edges; the pulses themselves flow through the supply copper.{_ask(loop)}"),
            nets=[pin.net], refs=[name, cap.ref, *([r["ref"]] if r["ref"] else [])], layers=pin.layers[:1], item_uuids=[p.uuid for p in ring if p.uuid], shapes=shapes,
            fix=(withheld if withheld else f"Confirm this loop first; then add the capacitor.{keep}" if not loop.certain else
                 f"Add a ceramic output capacitor of {size} or more right at {what}, with its other pad next to {name}'s ground, and keep {cap.ref}. The data sheet of {name} says how much it needs.{keep}"),
            assumptions=[*j["caps"], f"{size} and {LOCAL_CAP_MM:g} mm are our own choice, not cited limits", f"{ctx.name(pin.net)} was taken for a power output because it leads to a connector or to a part that switches a load"], **base)
    title = (f"{name}'s {j['metric'].split()[2]} capacitor {cap.ref} is {m['cap_mm']:.1f} mm from {what}" if distance else
             f"{name} switching loop is {m['length']:.0f} mm long, {m['height']:.2g} mm above its plane" if j["metric"] == "hot-loop length" else f"{name} switching loop encloses about {m['area']:.0f} mm²")
    fixed = not distance and m["outside"] < PARTS_SHARE * m["length"]
    if fixed and not loop.yours:
        extra["loop"] = "note"
    parts = f" Only {m['outside']:.0f} mm of it lie outside the parts, so its size is mostly set by the parts." if fixed else ""
    move, why = (shorter, "") if shorter else better_place(ctx, loop, everything) if loop.certain else (None, "")
    if not loop.certain:
        fix = "Confirm or correct this loop first. No change is proposed for a loop the tool is not sure about."
    elif move:
        extra["move"] = move
        label = {"hot-loop length": "loop length", "hot-loop area": "loop area"}.get(move["metric"], f"distance from {what} to {cap.ref if cap else 'its capacitor'}")
        fix = f"{describe_move(move)}: {label} {move['before']:g} → {move['after']:g} {move['unit']}. It can stand there; its old traces have to be redrawn."
        fix += "" if move["clears"] or not j["limit"] else f" It helps, but stays above the limit of {j['limit']:g} {j['unit']}."
    elif withheld:
        fix = withheld
    elif "also serves" in why:
        fix = f"Add {'an output' if loop.kind in _OUTPUT_SIDE else 'an input'} capacitor right at {what}: {why}.{keep}"
    else:
        fix = f"Bring {' and '.join(refs[1:])} closer to {name}, so that the path {path} is as short as it can be. No single move is offered: {why}.{keep}"
    assumptions = [*loop.notes, *j["caps"], f"drawn through pad centres ({KINDS[loop.kind]}); trace routing is not followed"]
    assumptions.append(f"{LOOP_AREA_WARN_MM2:.0f} and {LOOP_AREA_ERR_MM2:.0f} mm² are project defaults, not physics" if j["unit"] == "mm²" else
                       f"{j['limit']:g} mm is a project default, not physics" if distance else "the limit is our own choice: it ranks loops and predicts nothing")
    if m["area_of"] == "hull":
        assumptions.append("the path crosses itself, so its area is that of its outer hull")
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


def _quiet(loop: Loop) -> bool:
    """You said its length is fine, and it has not grown since."""
    return loop.fine is not None and bool(loop.ring) and not loop.look and loop.m["length"] <= loop.fine + GROWN_MM


def to_ask(ctx: Context) -> Loop | None:
    """The loop to ask about: the longest one that you have neither confirmed nor called fine, from ASK_MM on. A loop
    whose capacitor is missing or far away is left out: that is reported as it is, and its length follows from it."""
    def open_(l):
        return l.state == "proposed" and l.ring and not l.missing and not _quiet(l) and l.m["length"] >= ASK_MM and _group(judge(ctx, l), l) != "capacitor"

    return max(filter(open_, find_loops(ctx).loops), key=lambda l: (round(l.m["length"], 1), l.owner, l.id), default=None)


def _stage(ctx: Context, loop: Loop, everything: list[Loop]) -> str:
    """What the loop is named after, in words where the reference alone would mislead: a rectifier is not what switches."""
    if loop.kind != "flyback-secondary":
        return loop.owner
    f = Finder(ctx)

    def core(l):
        return {t.ref for t in f.on(l.switch, "T")}

    kin = [l for l in everything if l is not loop and core(l) & core(loop)]
    bias = any(l.kind == "flyback-primary" and l.return_net == loop.return_net for l in kin) and any(l.kind == "flyback-secondary" and l.return_net != loop.return_net for l in kin)
    return f"the bias supply behind {loop.owner}" if bias else f"rectifier {loop.owner} on a transformer winding"


def _closer(ctx: Context, m: dict) -> str:
    """A sentence about copper of a plane closer to the loop than the one it is judged by, or ""."""
    n = m.get("near")
    if not n or n["plane"] == m["plane"]:
        return ""
    return f"Closer to it, {ctx.name(n['plane_net'])} on {n['plane']}{f', {n['height']:.2g} mm away,' if n['height'] else ''} lies under {n['path_share']:.0%} of the path."


def _least(loop: Loop) -> str:
    """How long the loop is where its capacitor is far away: the distance to the capacitor alone understates it."""
    if not loop.ring or loop.cap is None or loop.nearest is None or loop.cap is not loop.nearest[1]:
        return ""
    return f" Through {loop.cap.ref} the loop is {loop.m['length']:.0f} mm round, measured straight from pad centre to pad centre; the traces usually make it longer." + (
        " Its ground ends are not joined on one layer, so the real way is longer still." if (loop.m.get("return") or {}).get("vias") and loop.m["return"]["on_layer"] is None else "")


def _passed(ctx: Context, loops: list[Loop], within: float, least: float = MIN_CAP_F) -> list[dict]:
    """The capacitors of ``least`` farads or more on the supply of these loops, nearer than ``within``, that do not close
    them: {"cap", "mm", "net" (it returns to this other net, or ""), "shunt" (a current shunt lies between there and the
    loop's return, or ""), "serves" (another chip it sits closer to, or ""), "same" (it could close the loop as well)}.
    A text that says "the only one" or "the nearest" has to name them."""
    f, rows = Finder(ctx), {}
    for l in loops:
        fp = f.part(l.pin.footprint)
        pins = [p for p in fp.pads if p.net == l.pin.net] if fp else [l.pin]
        used = {p.footprint for p in l.ring}
        for c in f.on(l.pin.net, "C"):
            other, farads = next(iter(f._other(c, l.pin.net)), None), parse_farads(c.value)
            if other is None or c is l.cap or l.nearest and c is l.nearest[1] or farads is not None and farads < least * 0.99:
                continue
            mm = min(p.poly.distance(q.poly) for p in pins for q in c.pads if q.net == l.pin.net)
            if mm >= within or c.ref in rows and rows[c.ref]["mm"] <= mm:
                continue
            same = other == l.return_net or not l.return_net and other in ctx.ground_nets
            shunt = "" if same else next((x.ref for x in f.on(other, "R") if (l.return_net in f._other(x, other) or not l.return_net and f._other(x, other) & ctx.ground_nets)
                                          and (x.ref in used or (o := parse_ohms(x.value)) is not None and 0 < o < SHUNT_OHM)), "")
            serves = (f.serves(c, l.pin.net, mm, l.owner) or "") if same and cap_type(c) != "bulk" else ""
            rows[c.ref] = {"cap": c, "mm": mm, "net": "" if same else other, "shunt": shunt, "serves": serves, "same": same and not serves}
    return [rows[k] for k in sorted(rows, key=_natural)]


def _elsewhere(ctx: Context, loop: Loop, passed: list[dict], lead: str) -> str:
    """Sentences about capacitors that are near and still do not close the loop, by the reason why; "" if there are none."""
    goal = ctx.name(loop.return_net) if loop.return_net else "ground"
    groups: dict[tuple, list[dict]] = {}
    for x in passed:
        if x["shunt"] or x["net"]:
            groups.setdefault(("shunt",) if x["shunt"] else ("net", x["net"]), []).append(x)
        elif x["serves"] and x["mm"] <= LOCAL_CAP_MM:
            groups.setdefault(("serves", x["serves"]), []).append(x)
    text = ""
    for key, rows in groups.items():
        one, lo, hi = len(rows) == 1, min(x["mm"] for x in rows), max(x["mm"] for x in rows)
        span = f"{lo:.0f} mm" if round(lo) == round(hi) else f"{lo:.0f} to {hi:.0f} mm"
        values, types = {_value(x["cap"]) for x in rows}, {_type_words(x["cap"]) for x in rows}
        names = ", ".join(x["cap"].ref for x in rows) + (f" ({values.pop()})" if len(values) == 1 else "")
        known = types.pop() if len(types) == 1 else ""
        slow = f"; {'it is' if one else 'they are'} {known if one else re.sub('^an? ', '', known) + 's'}, too slow for the edges" if known else ""
        if key[0] == "shunt":
            shunts = sorted({x["shunt"] for x in rows}, key=_natural)
            why = f"{'it returns' if one else 'they return'} above the current shunt{'s' * (len(shunts) > 1)} {', '.join(shunts)} and not at {goal}"
        elif key[0] == "net":
            why = f"{'it returns' if one else 'they return'} to {ctx.name(key[1])} and not to {goal}"
        else:
            why = f"{'it sits' if one else 'they sit'} closer to {key[1]} and {'is' if one else 'are'} counted as that chip's"
        text += f" {lead.format(span)} {'is' if one else 'are'} {names}, but {why}{slow}."
    return text


def _rating(ctx: Context, plus: str, minus: str) -> str:
    """What a capacitor between a positive and a negative supply has to stand; in volts only where both names give them."""
    def volts(net):
        m = re.fullmatch(r"([+-]?)(\d+(?:\.\d+)?)V(\d*)", ctx.name(net).rsplit("/", 1)[-1], re.I)
        return None if not m or m[3] and "." in m[2] else (-1 if m[1] == "-" else 1) * float(f"{m[2]}.{m[3]}" if m[3] else m[2])

    a, b = volts(plus), volts(minus)
    known = f" ({a - b:g} V by their names)" if a is not None and b is not None and a > 0 > b else ""
    return f". It sits across {ctx.name(plus)} and {ctx.name(minus)}, so rate it for the full voltage between them{known}, with a margin"


def _question(ctx: Context, loop: Loop, everything: list[Loop], replaces: Finding | None) -> Finding:
    """What is known about the longest loop, and whether the tool read it right. It calls nothing a fault and offers no change."""
    m, cap = loop.m, loop.cap
    length, path = m["length"], list(dict.fromkeys(map(_label, loop.ring)))
    longer = any(l.ring and not l.missing and l is not loop and l.m["length"] > length + 0.05 for l in everything)
    found = find_loops(ctx)
    unread = bool(found.skipped) or any(not l.ring for l in found.loops)
    first = "The longest switching loop you have not looked at yet" if longer else "The longest switching loop the tool could read" if unread else "This is your longest switching loop"
    title = f"{first}: {_stage(ctx, loop, everything)}, {cap.ref if cap else 'no capacitor'}, {length:.0f} mm. Is this the path?"
    share, closer = f"{m['plane_share']:.0%}", _closer(ctx, m)
    if m["height"] and m["plane_share"] >= SOLID_SHARE:
        height = f"It lies {m['height']:.2g} mm from the {ctx.name(m['plane_net'])} plane on {m['plane']}." + (f" {closer}" if closer else "")
    elif closer:
        n = m["near"]
        height = (f"The closest plane, {ctx.name(n['plane_net'])} on {n['plane']}{f', {n['height']:.2g} mm away' if n['height'] else ''}, lies under {n['path_share']:.0%} of the path. "
                  f"{ctx.name(m['plane_net'])} on {m['plane']}{f', {m['height']:.2g} mm away,' if m['height'] else ''} lies under {m['path_share']:.0%} of it."
                  + ("" if m["height"] else " How far away they are is not known until the stackup is confirmed."))
    elif m["height"]:
        height = f"The closest plane, {ctx.name(m['plane_net'])} on {m['plane']}, {m['height']:.2g} mm away, lies under {share} of it."
    elif m["plane"]:
        height = f"The {ctx.name(m['plane_net'])} copper on {m['plane']} lies under {share} of it; how far away is not known until the stackup is confirmed."
    else:
        height = "No plane was found under it."
    alike = [l for l in everything if l is not loop and loop.kind == l.kind == "bridge" and l.ring and not l.missing and l.state == "proposed" and l.pin.net == loop.pin.net and l.m["length"] >= ASK_MM]
    alike.sort(key=lambda l: _natural(l.owner))
    grown = loop.fine
    text = f"The current that {loop.owner} switches runs {' to '.join(path)} and back: {length:.1f} mm round, {m['outside']:.1f} mm of it outside the parts. {height}"
    if cap:
        text += f" {cap.ref} ({_value(cap)}) closes it, {m['cap_mm']:.1f} mm from {_label(loop.pin)}." if m["cap_mm"] is not None else f" {cap.ref} ({_value(cap)}) closes it."
    if grown is not None:
        text += f" You called it fine at {grown:.1f} mm; it has grown since."
    if alike:
        text += f" Loops of the same kind on this supply: {', '.join(f'{l.owner} ({l.m['length']:.0f} mm)' for l in alike)}."
    if loop.unsure:
        text += f" The tool is not sure: {'; '.join(loop.unsure)}."
    shapes = [Shape("line", None, [[r3(c) for c in p.center] for p in [*loop.ring, loop.ring[0]]], "measure", 0.15, text=f"{length:.0f} mm")]
    for p in loop.ring:
        shapes += poly_shapes(p.poly, p.layers[0], "context")
    extra = {"loop": "question", "loop_id": loop.id, "loop_state": loop.state, "length": length, "outside": m["outside"], "height": m["height"], "plane": m["plane"], "plane_net": m["plane_net"],
             "plane_share": m["plane_share"], "cap": {"ref": cap.ref, "value": cap.value, "mm": m["cap_mm"], "type": cap_type(cap)} if cap else None, "path": path, "steps": _refs(loop.ring),
             "certain": loop.certain, "unsure": list(loop.unsure), "readings": len(loop.readings), "fine_at": grown, "alike": [{"id": l.id, "owner": l.owner, "length": l.m["length"]} for l in alike],
             "answers": ["confirm", "correct", "fine", "reject"]}
    if loop.kind == "bridge":  # its other phases, if they are reported, take no second place in the list
        extra["same_fault"] = _same_fault(ctx, loop)
    if again := _copies(ctx, loop, everything):
        extra["same_fault"] = again
    if replaces is not None:
        extra["reported"] = {"metric": replaces.metric_name, "value": replaces.metric_value, "unit": replaces.metric_unit, "limit": replaces.threshold}
    refs = list(dict.fromkeys([loop.owner, *([cap.ref] if cap else []), *(p.footprint for p in loop.ring)]))
    return Finding(
        check="hot_loop", key=loop.owner, title=title, explanation=text, metric_name="hot-loop length", metric_value=round(length, 1), metric_unit="mm", threshold=None,
        severity=max(replaces.severity if replaces else 0.0, ASK_SEVERITY), confidence=min(ctx.net_conf(loop.switch) if loop.switch else 0.7, 0.9),
        nets=sorted({p.net for p in loop.ring}), refs=refs, layers=sorted({p.layers[0] for p in loop.ring}), item_uuids=[p.uuid for p in loop.ring if p.uuid], shapes=shapes,
        fix="Confirm the path, correct it, or say that its length is fine. Changes are looked for once the path is confirmed.", fix_kind="flag", aggressor=1.0, extra=extra,
        assumptions=[f"asked from {ASK_MM:g} mm on, our own choice", f"drawn through pad centres ({KINDS[loop.kind]}); trace routing is not followed"])


def _shorter(ctx: Context, loop: Loop, everything: list[Loop]) -> Finding | None:
    """A move for a long loop that you confirmed and that is over no limit; None if no free place shortens it enough."""
    move, _ = better_place(ctx, loop, everything, by_length=True)
    if move is None:
        return None
    f = _finding(ctx, loop, [loop], everything, move)
    f.title = f"{loop.owner} switching loop, {loop.m['length']:.0f} mm long, can be {move['after']:.0f} mm"
    f.metric_name, f.metric_value, f.metric_unit, f.threshold, f.severity = "hot-loop length", move["before"], "mm", None, ASK_SEVERITY
    return f


def check_hot_loop(ctx: Context) -> list[Finding]:
    everything = find_loops(ctx).loops
    rows = [(worst, _finding(ctx, worst, mine, everything)) for worst, mine in _reported(ctx)]
    for l, f in rows:
        if _quiet(l) and f.extra["loop"] != "capacitor":  # you know about it: said once in the notes, no change asked for
            f.extra["loop"] = "note"
            f.extra.pop("move", None)
            f.fix = f"Nothing to do: you said this loop is fine at {l.fine:.1f} mm. It comes back when it gets longer."
    told = {id(l) for l, _ in rows}
    keys = {f.key for _, f in rows}
    for l in everything:  # a long loop you confirmed: a shorter way, if there is one
        if l.yours and id(l) not in told and l.owner not in keys and l.ring and not l.missing and l.m["length"] >= ASK_MM and not _quiet(l) and (f := _shorter(ctx, l, everything)):
            rows.append((l, f))
            keys.add(f.key)
    if (ask := to_ask(ctx)) is not None:
        own = next((f for l, f in rows if l is ask), None)
        q = _question(ctx, ask, everything, own)
        rows = [(l, f) for l, f in rows if f is not own]  # one place for one loop: the question, until you answer it
        if any(f.key == q.key for _, f in rows):  # another loop of the same part is reported beside it
            q.key = f"{q.key} longest"
        rows.append((ask, q))
    for l, f in rows:
        if (step := next_step(ctx, l)) is None:
            continue
        f.extra["step"] = step
        if l.missing and l.kind == "bridge":  # the other phases in this entry have a step of their own
            f.extra["step_loops"] = [x.id for x in everything if x.missing and x.kind == "bridge" and x.pin.net == l.pin.net]
        if l.certain and f.extra["loop"] != "question" and (step["kind"] == "none" or step["kind"] == "add_capacitor" and not f.fix.startswith("Add ")):
            f.fix = " ".join([step["text"], *(f"{n[0].upper()}{n[1:]}." for n in step["notes"])])  # one text there, with nothing left out
        elif l.certain and f.extra["loop"] != "question" and step["need"] and "rate it for" not in f.fix:  # whoever is told to add one is told which one
            last = OWN_SIDE if f.fix.endswith(OWN_SIDE) else ""
            f.fix = f"{f.fix.removesuffix(OWN_SIDE)} It takes {step['need']['size']}. {step['need']['rating']}{last}"
    return [f for _, f in rows]
