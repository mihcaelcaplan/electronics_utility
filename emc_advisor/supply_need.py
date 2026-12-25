"""Does a supply pin need a capacitor of its own, and would anybody change a board for it?

The capacitor check (checks.py) asks three things of a pin, in this order, and each has one place here:

1. Is it a supply pin at all? A name is one witness, and names lie: VIOUT is an output, IN_N an input that measures, VIN beside
   VIP half of a signal. ``denies_supply`` asks the chip's other pins and the net for a word against it. ``no_chip`` asks the same of the part.
2. Where is its capacitor? ``behind`` looks through a bead in the supply line, ``ground_ends`` through a small resistor in a capacitor's ground. A node that a pin and
   an inductor share is a switching node or the bias of a radio stage: no capacitor may be proposed there.
3. Does it matter? ``quiet`` says why a true distance is not worth a change: the part draws no fast current, carries its own
   capacitors, or is a little past the limit beside pins that are served. Such a finding is a note with that reason.

Every rule is about circuits (derived) and was compared with the graded entries of the blind rounds (blind-results/cases.json). The limits are own choices.
"""

from __future__ import annotations

import math
import re

from shapely.geometry import Point

from . import unfinished
from .board import not_fitted, parse_ohms
from .loops import _SUPPLY_PIN
from .roles import FAST_ROLES, _SENSE_OUT_PIN, is_connector, is_return_pin, is_thermal_pin, part_kind, part_words, pin_name

SMALL_OHM = 2.0  # own choice: up to here a resistor in a capacitor's ground damps it and leaves it useful
FEED_OHM = (100.0, 1000.0)  # own choice: a part fed only through a resistor in this range draws milliamps (100 mA would cost it 10 V); beyond it nothing is fed
MODULE_FAR_MM = 10.0  # own choice: a module has its fast capacitors inside; from here on its supply line itself is long
ROW_STEP_MM = 2.54
DIP_WIDTHS_MM = (7.62, 10.16, 15.24, 22.86)  # between the pin rows of a chip in a DIP package
LITTLE_PAST = 1.3  # own choice: up to this share of the limit, a pin beside a served one of the same supply is a note
MOSTLY_SERVED = 0.8  # own choice: with this share of a large chip's pins of one supply served, one far pin decides nothing
COARSE_MM = 1.2  # own choice: chips with pins this far apart (DIP, SOIC) add several nH of their own at the supply pin; a millimetre of trace more changes little
SERVED_REACH = 1.6  # own choice: that holds up to this share of the limit (8 mm, the check's upper limit)

ROUTED_TRACKS = 50  # own choice: with this many tracks a board is being routed, and a part without any is still to come

_PLAIN_SUPPLY = re.compile(r"^[APDI]{0,2}V(?:DD|CC|S|A|D|P|POS)(?:$|[_+\d]|IO|[AD]$)", re.I)  # the supply a chip runs on, not its converter's input
_RESERVED = re.compile(r"^(?:RSVD|RESV|RFU|RESERVED|DNU|DNC)", re.I)  # tied where the data sheet says; draws nothing
_GIVES_OUT = re.compile(r"^V?_?I?OUT(?:$|[_+\-\d])|^V(?:IN|DD|CC)\w*_(?:SW|LX)$|^VI_?OUT", re.I)
_IN_SIGNAL = re.compile(r"^IN(?!$|_?\d?$|PUT$|\w*V(?:CC|DD))", re.I)  # INOUT2, IN_HS1, IN_N, INL; not IN, IN1, INPUT, INTVCC
_NET_MEASURES = re.compile(r"(?:^|[_\-])(?:V?SENSE?|V?SNS|V?MON|MEAS)(?:$|[_\-\d])", re.I)
_DEBUG = {"jtag", "swd", "debug", "cortex", "stlink", "swdio", "tag", "programmer"}


_CHIP_WORDS = {"dip", "pdip", "cdip", "sdip", "sip", "zip", "to", "package", "socket", "converter", "dcdc"}


def _nets(fp) -> set[str]:
    return {p.net for p in fp.pads if p.net}


def _names(fp) -> set[str]:
    """The upper-case names of a part's pins, each alternative by itself."""
    return {a.upper() for p in fp.pads for a in pin_name(p).split("/") if a}


def _others(ctx, fp, net: str) -> list:
    """The fitted parts on ``net`` beside ``fp`` and test points."""
    refs = {p.footprint for p in ctx.pads_by_net.get(net, [])} - {fp.ref}
    return [o for o in ctx.board.footprints if o.ref in refs and not not_fitted(o) and part_kind(o) != "TP"]


def _signals(ctx, fp) -> set[str]:
    """The nets of a chip that are neither a supply nor a ground, unused pins aside."""
    return {n for n in _nets(fp) if not n.startswith("unconnected") and len(ctx.pads_by_net.get(n, [])) > 1} - ctx.power_nets - ctx.ground_nets


def _lively(ctx, nets) -> bool:
    return any(ctx.role(n) in FAST_ROLES | {"gate_drive"} for n in nets)


# ---- the part ------------------------------------------------------------------------------------------------


_FILTER_FAMILY = re.compile(r"(?<![A-Za-z0-9])(?:EMIF\d|NUF\d|IP42\d\d|SRV\d\d|RCLAMP|PRTR|USBLC)", re.I)
_HEADER_WORDS = {"header", "connector", "receptacle", "mezzanine"}


def no_chip(fp) -> str | None:
    """Why a part with a chip's letters is none that draws a supply current: a filter or clamp array (its supply pin only holds the
    clamps' common rail), or a connector, told by its reference (JB1) or by its footprint where the pins have no names of their own."""
    if _FILTER_FAMILY.search(f"{fp.value} {fp.lib_id}".replace("_", " ")):
        return "a filter or clamp array"
    names = _names(fp)
    if {"VP", "VN"} <= names and all(re.match(r"^(?:VP|VN|I/?O\d*|CH\d*|O|I|NC)$", n) for n in names):
        return "a clamp array"  # rails VP and VN, and nothing but lines between them
    if re.match(r"^J[A-Z]?$", fp.prefix) and fp.prefix != "JP":
        return "a connector"
    if set(part_words(fp.lib_id)) & _HEADER_WORDS and not any(_SUPPLY_PIN.match(n) for n in names):
        return "a connector"
    return None


def unplaced(ctx, fp) -> str | None:
    """Why a part is parked and not placed yet, so that a distance to it says nothing, or None: it lies beside the board (unfinished.py);
    or, where the outline is not known, no copper at all reaches it on a board that has tracks."""
    if fp.ref in unfinished.look(ctx.board).outside:
        return "outside the board's outline"
    if ctx.board.outline is not None:
        return None
    if len(ctx.board.tracks) < ROUTED_TRACKS or any(_touched(ctx, p) for p in fp.pads if p.net):
        return None
    return "not connected by any copper, on a board whose outline is not closed"


def _touched(ctx, pad) -> bool:
    return (any(t.layer in pad.layers and pad.poly.distance(t.line) <= t.width / 2 for t in ctx.tracks_by_net.get(pad.net, []))
            or any(pad.poly.distance(Point(v.at)) <= v.size / 2 for v in ctx.vias_by_net.get(pad.net, []))
            or any(ctx.fill(l, frozenset({pad.net})).intersects(pad.poly) for l in pad.layers if l in ctx.board.copper_layers))


# ---- 1. is the pin a supply ----------------------------------------------------------------------------------


def denies_supply(ctx, fp, pin) -> str | None:
    """What speaks against a pin on a supply-like net being a supply pin of its chip, or None."""
    name = pin_name(pin).split("/")[0]
    others = {pin_name(q).split("/")[0].upper(): q for q in fp.pads if q.net and q.net != pin.net}
    runs_on = [q for n, q in others.items() if _PLAIN_SUPPLY.match(n) and not is_return_pin(q) and q.net in ctx.power_nets]
    if name:
        if _RESERVED.match(name):
            return "a reserved pin, tied where the data sheet says"
        if re.match(r"^V?OUT(?:$|_?[A-D\d]$)", name, re.I) or (_GIVES_OUT.match(name) or _SENSE_OUT_PIN.match(name)) and pin.pintype != "power_in":
            return "an output by its name"
        if re.match(r"^V_?S(?:E?NS|ENSE)", name, re.I):
            return "an input that measures a voltage, by its name"
        if re.match(r"^VMP?$|^V-$", name, re.I) and {"VDD", "VCC"} & others.keys() and {"DOP", "COP", "DO", "CO", "DOUT", "COUT"} & others.keys():
            return "the pin by which a battery protector watches the pack's far side"
        if _IN_SIGNAL.match(name):
            return "an input for a signal by its name"
        if re.match(r"^VIN$", name, re.I) and "VIP" in others:
            return "the negative one of a pair of signal inputs (VIP, VIN)"
        if re.match(r"^(?:VIN|IN)_?[+P]$", name, re.I) and any(re.match(r"^(?:VIN|IN)_?[-N]$", n) for n in others) and runs_on:
            return f"one of a pair of signal inputs; the chip runs on {pin_name(runs_on[0])}"
        if re.match(r"^VBUS_?[AC]\d?$", name, re.I) and any(n in ("VIN", "PVIN", "VDD", "VCC", "VDRV") for n in others):
            return "the chip's watch on the voltage of a USB port"
    elif not any(p.pinfunction for p in fp.pads):
        net = ctx.name(pin.net)
        rails = {q.net for q in fp.pads if q.net in ctx.power_nets} - {pin.net}
        if _NET_MEASURES.search(net):
            return "a measured voltage by its net's name"
        if rails and len({p.number for p in fp.pads}) > 24 and sum(p.net == pin.net for p in fp.pads) == 1 and re.match(r"^(?:USB_)?VBUS\w*$", net, re.I):
            return "a controller's watch on the USB voltage; it runs on its other supply"
    if not name or not _SUPPLY_PIN.match(name):
        if measured(ctx, fp, pin):
            return "a measurement: a divider feeds it"
    if name and not _supply_caps_on(ctx, pin.net) and _own_source(ctx, fp, pin):
        return "nothing but a debug connector and pull-ups are on it: the chip gives this voltage out"
    return None


def _supply_caps_on(ctx, net: str) -> bool:
    return any(part_kind(o) == "C" and _nets(o) & ctx.ground_nets for o in ctx.board.footprints if net in _nets(o))


def measured(ctx, fp, pin) -> bool:
    """Is the net the middle of a divider: resistors of a kilohm and more, one of them to ground, and beside them only capacitors and
    clamping diodes? No supply current can come through that."""
    parts = _others(ctx, fp, pin.net)
    ohms = [o for o in parts if part_kind(o) == "R"]
    far = lambda o: _nets(o) - {pin.net}  # noqa: E731
    return (len(ohms) >= 2 and all(part_kind(o) in ("R", "C", "D") for o in parts) and min(parse_ohms(o.value) or 0.0 for o in ohms) >= 1000.0
            and any(far(o) & ctx.ground_nets for o in ohms) and any(far(o) - ctx.ground_nets for o in ohms))


def _own_source(ctx, fp, pin) -> bool:
    """A supply pin whose net holds only resistors to signals and a debug connector, on a chip that has another supply."""
    parts = _others(ctx, fp, pin.net)
    plugs = [o for o in parts if is_connector(o)]
    return (bool(plugs) and all(set(part_words(f"{o.value} {o.lib_id}")) & _DEBUG for o in plugs)
            and all(o in plugs or part_kind(o) == "R" and not (_nets(o) - {pin.net}) & (ctx.power_nets | ctx.ground_nets) for o in parts)
            and any(q.net in ctx.power_nets and q.net != pin.net and _SUPPLY_PIN.match(pin_name(q)) for q in fp.pads))


# ---- 2. the capacitor behind a part in the supply line --------------------------------------------------------


def behind(ctx, fp, net: str) -> tuple[str, list]:
    """What stands in the supply line at a pin whose own net has no capacitor to ground: ("coil" | "bead" | "",
    [(part, the net behind it)]). A coil whose other end switches does not count: then this side is a converter's input. A resistor is not looked through: ten ohms keep a capacitor behind them from giving a fast current. A coil comes first: whatever else is there, that node takes no capacitor."""
    found: dict[str, list] = {}
    for o in _others(ctx, fp, net):
        far = _nets(o) - {net}
        if len(far) != 1 or far & ctx.ground_nets:
            continue
        kind, (n,) = part_kind(o), far
        if kind == "L" and not is_bead(o):
            if ctx.role(n) == "switch_node" and not _supply_caps_on(ctx, n):
                continue
            found.setdefault("coil", []).append((o, n))
        elif kind == "FB" or kind == "L":
            found.setdefault("bead", []).append((o, n))
    return next(((k, found[k]) for k in ("coil", "bead") if k in found), ("", []))


def answers_itself(ctx, fp, pin) -> bool:
    """Is it plain that a pin drawn as a power input is no supply, so that nobody need be asked: an inductor starts there (a
    switching node), or it is the anode of a light."""
    return behind(ctx, fp, pin.net)[0] == "coil" or bool(re.search(r"^(?:BL_?)?(?:A|ANODE)$|(?:^|_)LED(?:_?[A+]|\(\+\)|$)", pin_name(pin), re.I))


def is_bead(fp) -> bool:
    text = f"{fp.value} {fp.lib_id}"
    return part_kind(fp) == "FB" or bool(re.search(r"ferrite|bead|@\s*\d+\s*M|\bBL[MKE]\d|\d\s*(?:R|Ω|ohms?)\b", text, re.I))


def ground_ends(ctx, returns: set[str]) -> set[str]:
    """The nets behind a small resistor on one of ``returns``: a capacitor that ends there still leads to ground, only damped."""
    out = set()
    for o in ctx.board.footprints:
        ends = _nets(o)
        if len(ends) == 2 and len(ends & returns) == 1 and part_kind(o) == "R" and not not_fitted(o) and (parse_ohms(o.value) if parse_ohms(o.value) is not None else 1e9) <= SMALL_OHM:
            (n,) = ends - returns
            if n not in ctx.power_nets and len({p.footprint for p in ctx.pads_by_net.get(n, [])}) == 2:  # the capacitor and the resistor, nothing else
                out.add(n)
    return out


def feedthrough(fp, net: str, returns: set[str]) -> bool:
    """A capacitor with three nets: the supply passes through it, and its middle is grounded."""
    ends = _nets(fp)
    return part_kind(fp) == "C" and net in ends and len(ends) == 3 and len(ends & returns) == 1


# ---- 3. does it matter ---------------------------------------------------------------------------------------


_AMP_PIN = re.compile(r"^(?:[A-D]?[+-]|\d?[A-D]?IN_?[A-D\d]?_?[+\-]|[+-]IN_?[A-D\d]?|V?O(?:UT)?_?[A-D\d]?|V?OUT_?[+-]|VOCM|REF\d?|NC|NULL|BAL\w*|~?(?:PD|SHDN|SD|DIS|EN))$", re.I)
_AMP_IN = re.compile(r"^(?:[A-D]?([+-])|\d?[A-D]?IN_?[A-D\d]?_?([+-])|([+-])IN_?[A-D\d]?)$", re.I)
_GATE_LINE = re.compile(r"^(?:\d?[ABCY]\d?|\d?N?OE\d?|\d?G\d?|DIR|NC|IN\d?|OUT\d?|Y\d?)$", re.I)
_GATE_OUT = re.compile(r"^\d?Y\d?$", re.I)
_LED_CHAIN = re.compile(r"^(?:DIN|DOUT|DI|DO|CKI|CKO|SDI|SDO|CIN|CI)$", re.I)
_SWITCH_ONLY = re.compile(r"^(?:FLG|FLT|FAULT|OC|OCB|ILIM|I_?SET|SET|SR|DV_?DT|BLEED|IMON|ITIMER|QOD|CT)[AB\d]?$", re.I)
_REGULATES = re.compile(r"^(?:V?FB\d?|ADJ|SW\d?|LX\d?|BST|BOOT|COMP|NR|BYP|V?SENSE|OUTS|VIOC)$", re.I)
_MUX = re.compile(r"^(?:[XYZ]\d{0,2}|[XYZ]_?COM|[ABC]|A\d|S\d{0,2}[AB]?|D[AB]?|IN\d?|COM\d?|N[OC]\d?|INH|N?EN|E|VEE|VSS|NC|VL)$", re.I)
_MODULE_WORDS = {"module", "wroom", "wrover", "oled", "lcd", "breakout"}
_CONTROL_SUPPLY = re.compile(r"^(?:VINA|AVIN|V?BIAS|SVIN)$", re.I)


def module(fp) -> bool:
    """A part that is a small board of its own, by the words of its value or library. (A board with pin rows that has its own
    regulator is passed over before: checks._plug_in_board.)"""
    return bool(set(part_words(f"{fp.value} {fp.lib_id}")) & _MODULE_WORDS)


def on_pin_rows(fp) -> bool:
    """A ready-made board by its pins: a display, a sensor or a processor board that stands on one row of at least four pins 2.54 mm apart, or on two
    rows at a distance no chip package has. A part that hands out a supply is left out: a converter wants its capacitors outside."""
    pins = [p for p in fp.pads if p.kind == "thru_hole" and (p.net or p.pinfunction)]
    if len({p.number for p in pins}) < 4 or any(p.kind == "smd" and p.net for p in fp.pads) or set(part_words(fp.lib_id)) & _CHIP_WORDS or any(re.search(r"V(?:_|-)?OUT|^OUT[+\-]?$", n) for n in _names(fp)):
        return False
    at = sorted({p.center for p in pins})
    step, a, b = min((math.dist(a, b), a, b) for i, a in enumerate(at) for b in at[i + 1:])
    if abs(step - ROW_STEP_MM) > 0.05:
        return False
    ux, uy = (b[0] - a[0]) / step, (b[1] - a[1]) / step
    across = sorted((x - a[0]) * uy - (y - a[1]) * ux for x, y in at)
    rows = [v for i, v in enumerate(across) if not i or v - across[i - 1] > 0.3]
    return len(rows) == 1 or len(rows) == 2 and rows[1] - rows[0] > 2 * ROW_STEP_MM + 0.3 and all(abs(rows[1] - rows[0] - w) > 0.3 for w in DIP_WIDTHS_MM)


def pin_pitch(fp) -> float | None:
    """The distance between neighbouring pins."""
    at = sorted({p.center for p in fp.pads if p.net or p.pinfunction})
    return min((math.dist(a, b) for i, a in enumerate(at) for b in at[i + 1:]), default=None)


def path_input(fp, pin, loops: list) -> bool:
    """The input of a charger or power bank whose converter works behind it: a switch inside the chip hands this input on to another pin,
    and there the switched current is drawn. The board shows it: the chip has a battery pin, all its switching loops (``loops``) are found
    and have their capacitors, and none of them uses this input."""
    return (bool(re.match(r"^(?:VIN|VBUS|VAC|ACIN|DCIN|VCHG)\d?$", pin_name(pin).split("/")[0], re.I)) and any(re.match(r"^V?BATT?P?\d?(?:$|_)", n) for n in _names(fp))
            and bool(loops) and all(l.ring and not l.missing and pin.net not in l.nets for l in loops))


def power_switch(ctx, fp) -> bool:
    """A load switch, USB power switch or electronic fuse: an input, an output, a pin that only such a part has, nothing that regulates."""
    names = _names(fp)
    return (any(re.match(r"^(?:P_?)?V?IN\d?$", n) for n in names) and any(re.match(r"^V?OUT_?[AB\d]?$", n) for n in names)
            and any(_SWITCH_ONLY.match(n) for n in names) and not any(_REGULATES.match(n) for n in names) and not any(ctx.role(n) == "switch_node" for n in _nets(fp)))


def _bare_plug(ctx, fp) -> bool:
    """Does an output of this switch go to a connector without any capacitor to ground? Then what is plugged in there charges
    itself through the switch from the capacitor at its input."""
    outs = {p.net for p in fp.pads if p.net and re.match(r"^V?OUT_?[AB\d]?$", pin_name(p), re.I)}
    return any(any(is_connector(o) for o in _others(ctx, fp, n)) and not _supply_caps_on(ctx, n) for n in outs)


def _backup(ctx, fp, pin) -> bool:
    """VBAT beside the supply that the chip runs on: the backup of its clock and memory, or a watch on the battery. A charger, a
    converter or a radio takes its main current from VBAT: there no other pin of the plain kind exists."""
    if not re.match(r"^(?:VBAT|VCCBATT?|V_?BCKP|VBACKUP|VRTC|VDD_?RTC)(?:$|_?\d|_)", pin_name(pin), re.I):
        return False
    return any(q.net and q.net != pin.net and re.match(r"^(?:VDD|VCC(?:INT|AUX|O\w*|PINT)?|VS)(?:$|_?\d|_)", pin_name(q), re.I) for q in fp.pads) and not _names(fp) & {"SW", "PMID", "SYS", "LX"}


def _weakly_fed(ctx, fp, pin) -> float | None:
    """The smallest resistor from another supply to this one, if resistors within FEED_OHM are all that can feed it, else None."""
    ohms = []
    for o in _others(ctx, fp, pin.net):
        kind, far = part_kind(o), _nets(o) - {pin.net}
        if kind == "R":
            if far & ctx.power_nets:  # one to a signal or a light takes current from here: then the pin may give this voltage out
                ohms.append(parse_ohms(o.value) or 0.0)
        elif not (kind == "C" or kind in ("D", "ESD", "TVS") and far and far <= ctx.ground_nets):
            return None
    return min(ohms) if ohms and FEED_OHM[0] <= min(ohms) <= FEED_OHM[1] else None


def quiet(ctx, fp, pin, d: float | None, limit: float, siblings: list[float], rail: list[float], own_plane: bool, loops: list = ()) -> str | None:
    """Why a true finding about this pin is not worth a change (a clause that follows "a note: "), or None. ``d``: the distance to its
    capacitor, None if there is none. ``siblings``: the distances of the chip's other pins of the same supply and name; ``rail``: of all its other pins on that supply; ``loops``: the
    switching loops of this chip."""
    names = _names(fp)
    if ohm := _weakly_fed(ctx, fp, pin):
        return f"it is fed through {ohm:g} ohm and nothing else, so it draws a few milliamps at most"
    if _backup(ctx, fp, pin):
        return "a backup or battery-watching pin draws microamps; the chip runs on its other supply"
    if {"CMD", "CLK", "DAT0"} <= names and "DAT4" not in names and len({p.number for p in fp.pads}) <= 16:
        return "a card holder: the card has its own capacitors, and what helps against its inrush is a few microfarads on the supply"
    if module(fp) and (d is None or d <= MODULE_FAR_MM):
        return "a module carries the capacitors for its fast currents itself"
    if on_pin_rows(fp) and not re.match(r"^V_?M(?:OT|M|S|\d)?$", pin_name(pin), re.I):  # a plug-in motor driver asks for a large capacitor beside its motor supply
        return "it stands on pin rows like a ready-made board (a display, a sensor or processor board), and such a board carries its own capacitors"
    if _CONTROL_SUPPLY.match(pin_name(pin)) and ({"VIN", "PVIN", "VCC"} & names):
        return "it supplies only the converter's control circuit; the switched current comes in elsewhere"
    if re.match(r"^VDD$", pin_name(pin), re.I) and {"VB", "HO", "LO"} <= names and "VCC" in names:
        return "the logic supply of a gate driver; the gate current comes from VCC and VB"
    if power_switch(ctx, fp) and re.match(r"^(?:P_?)?V?IN\d?$", pin_name(pin), re.I) and not (d is not None and not own_plane and _bare_plug(ctx, fp)):
        return "a power switch passes a slow current on and draws none that changes fast"
    if path_input(fp, pin, loops):
        return "the chip hands this input on through a switch inside, and draws its switched current at another pin, which has its capacitor"
    live = _lively(ctx, _signals(ctx, fp))
    if not live and (why := _slow_part(ctx, fp, names)):
        return why
    if d is not None and not any(ctx.role(n) == "switch_node" for n in _nets(fp)):  # in a power stage each supply pin carries the switched current of its own output
        if any(s <= limit for s in siblings) and d <= limit * LITTLE_PAST:
            return f"{d:.1f} mm is a little past the {limit:.0f} mm limit, and another pin of the same supply has its capacitor within it"
        if d <= limit * LITTLE_PAST and not live and (pitch := pin_pitch(fp)) and pitch >= COARSE_MM:
            return f"{d:.1f} mm is a little past the {limit:.0f} mm limit, no line of this chip is known to be fast, and its pins stand {pitch:.2f} mm apart, as on slow parts"
        served = [s for s in rail if s <= limit]
        if d <= limit * SERVED_REACH and len(rail) >= 5 and len(served) >= MOSTLY_SERVED * (len(rail) + 1):
            return f"{len(served)} of the chip's {len(rail) + 1} pins of this supply have a capacitor within {limit:.0f} mm"
    return None


def _slow_part(ctx, fp, names: set[str]) -> str | None:
    """A part whose supply current hardly changes, by what its pins are, on a board where none of its lines is fast."""
    rest = {pin_name(p) for p in fp.pads if pin_name(p) and p.net not in ctx.power_nets and p.net not in ctx.ground_nets and not is_thermal_pin(p) and not is_return_pin(p) and not _SUPPLY_PIN.match(pin_name(p))}
    signs = {next(g for g in m.groups() if g) for n in rest | names if (m := _AMP_IN.match(n))}
    bridge = ({"OUT+", "OUT-"} <= names or {"VO+", "VO-"} <= names) and "VOCM" not in names  # a loudspeaker amplifier; with VOCM a differential one for signals
    if signs == {"+", "-"} and not bridge and all(_AMP_PIN.match(n) for n in rest):
        return "an amplifier or comparator draws no current that changes fast"
    if "RESET" in {n.strip("~{}").lstrip("N") for n in names} and names & {"PFI", "WDI", "MR", "~{MR}"}:
        return "a supervisor draws microamps"
    if {"X", "X0", "X1"} <= names and all(_MUX.match(n) for n in rest) or {"D", "IN"} <= names and names & {"S1", "SA", "S"} and all(_MUX.match(n) for n in rest):
        return "an analog switch draws microamps"
    count, lines = len({p.number for p in fp.pads if not is_thermal_pin(p)}), _signals(ctx, fp)
    if count <= 8 and rest and any(_GATE_OUT.match(n) for n in rest) and all(_GATE_LINE.match(n.strip("~")) for n in rest):
        return "a logic gate or buffer on slow lines"
    if (count <= 4 and 1 <= len(lines) <= 2 and any(p.pinfunction for p in fp.pads) and not any(_LED_CHAIN.match(n) or _REGULATES.match(n) for n in names)
            and not any(p.pintype == "power_out" for p in fp.pads) and not any(re.match(r"^V_?OUT$|^VO$", n) for n in names) and not any(part_kind(o) in ("L", "Q") for n in lines for o in _others(ctx, fp, n))):
        return "a sensor, detector or supervisor with one slow output"
    return None
