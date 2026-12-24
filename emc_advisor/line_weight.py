"""How much a gap under a line matters: what hangs on the line, and what lies close below it.

A gap finding is true whenever the plane next to a trace is missing. Whether it is worth a board change depends on more:

- **What is on the line.** A net is called fast from a pin or a name ("IO5", "MOSI", "TX_..."). A push button, a capacitor of a
  nanofarad or more to ground, an indicator LED or a relay coil cannot follow a fast edge; a 32 kHz crystal says what the
  line is for; and a line with a single chip on it and nothing to talk to carries no data. Such a line is slow whatever its
  pin is called. ``slow_signs`` reads that from the parts on the net, and on the net behind a series resistor.
  A pin's name alone is one witness, and often a wrong one (an SPI display labels its pins SCL and SDA): an I2C pin or a
  reset or enable pin counts only with a pull resistor on the line, which the board shows and a name does not, and never
  when another pin on the line or the net's own name says clock or data. I2C needs both halves: the part's other bus pin
  must sit on a pulled-up net too. A role the user confirmed is never second-guessed; "nothing to talk to" counts only while the role is a
  guess, and a net on a transformer is left alone (it is no signal line at all; ``under_line.transformers_on``).
- **Ground close below.** Where the plane next to the trace is open but ground lies under the whole width of the trace on a
  layer a little farther down, the return current has a plane: the loop gets higher by that distance, it does not go round
  the opening. ``ground_close_below`` measures those stretches. "Close" is ``CLOSE_BELOW_MM`` of board between the trace and
  that ground; it needs a stackup with real heights.
- **How much of the line lies over the gap.** A data line with less than ``MINOR_SHARE`` of its length over gaps is a note.
  Not a clock and not a line that leaves the board: there one opening is enough to matter.

None of this removes a finding. It lowers its severity and may give ``extra["minor"]``, the reason why it is a note.
"""

from __future__ import annotations

import re

from shapely.geometry import Polygon

from .board import not_fitted, parse_ohms
from .loops import parse_farads
from .roles import is_connector, is_ic, part_kind, part_words
from .stackup import reference_layers

SLOW_CAP_F = 1e-9  # own choice: with a driver of 50 ohm that is a corner near 3 MHz, and far lower with any series resistor
SERIES_MAX_PARTS = 3  # own choice: the line is followed through this many series resistors or beads, no farther
CLOSE_BELOW_MM = 0.6  # own choice: ground this close under the trace keeps the loop low; a 1.6 mm board's far side is not close
CLOSE_WEIGHT = 0.3  # own choice: a stretch over ground close below counts this much of a stretch over nothing
SLOW_WEIGHT = 0.25  # own choice: a line that cannot be fast counts this much
MOSTLY = 0.9  # own choice: "all of it" for a note
MINOR_SHARE = 0.1  # own choice: a data line with less than this share of its length over gaps is a note (not a clock, not a line to a cable)

_I2C_PIN = re.compile(r"^(?:I2C\d*_?)?(?:SCL|SDA|SCK_?I2C|SDA_?I2C)\d*$|I2C", re.I)
_STATIC_PIN = re.compile(r"^[~{/#]*N?(?:RST|RESET|RES|RSTN|EN|ENABLE|SHDN|SHUTDOWN|PWDN|PWRDN|DISABLE|DIS|BOOT\d?|PG|PGOOD|STBY|STANDBY|SLEEP|WAKE|WAKEUP)[}#]*(?:_?[NB])?$", re.I)
_BUSY = re.compile(r"(?:^|[^A-Z])(?:S?CLK\d*|SCK\d*|SCLK\d*|MOSI|MISO|SDI|SDO|DIN|DOUT|COPI|CIPO|SPI\w*|QSPI\w*|D[+-]|TX\d*|RX\d*|MCLK|BCLK|LRCLK?|WCLK|XTAL\w*|OSC\w*)(?:$|[^A-Z])", re.I)  # a pin or net name that says clock or data
PULL_MIN_OHM = 1e3  # own choice: from here a resistor to a supply or to ground holds a level; below it, it terminates
_32K = re.compile(r"32[.,]?768|(?<!\d)32\s*k(?:Hz)?", re.I)

_SWITCH = re.compile(r"^(?:SW|S|BTN|BUT|KEY|PB|TACT)$")
_SWITCH_WORDS = {"switch", "button", "pushbutton", "tactile", "tact"}
_LED_WORDS = {"led"}


def _kind(fp) -> str:
    """'switch', 'led', 'relay', or the part kind of roles.py."""
    words = set(part_words(fp.lib_id)) | set(part_words(fp.value))
    if _SWITCH.match(fp.prefix) or (words & _SWITCH_WORDS and not is_ic(fp)):
        return "switch"
    if fp.prefix == "LED" or (part_kind(fp) == "D" and words & _LED_WORDS):
        return "led"
    if fp.prefix in ("K", "RL", "RLY"):
        return "relay"
    return part_kind(fp)


def _talks(fp) -> bool:
    """Could this part send or receive data: a chip, a module, a display, a connector, an oscillator. Not a passive, a
    transistor, a switch or a test point. A part of a kind the tool does not know counts: it may be a module."""
    if _kind(fp) in ("R", "C", "L", "FB", "D", "Q", "switch", "led", "relay", "T") or fp.prefix in ("TP", "JP", "NT", "H", "MH", "F"):
        return False
    return len(fp.pads) > 2 or (len(fp.pads) == 2 and (is_ic(fp) or is_connector(fp) or fp.prefix in ("Y", "X", "XTAL", "OSC")))  # a part of an unknown kind may talk


def _line(ctx, net: str) -> tuple[list[tuple[str, object, object]], list[str]]:
    """(the pads on the line as (net, part, pad), its nets): ``net`` and what lies behind series resistors and beads."""
    fps = {fp.ref: fp for fp in ctx.board.footprints}
    nets, out, hops = [net], [], 0
    for n in nets:
        for p in ctx.pads_by_net.get(n, []):
            fp = fps.get(p.footprint)
            if fp is None or not_fitted(fp):
                continue
            out.append((n, fp, p))
            if part_kind(fp) in ("R", "FB") and len(fp.pads) == 2 and hops < SERIES_MAX_PARTS:
                other = next((q.net for q in fp.pads if q.net and q.net != n), None)
                if other and other not in nets and other not in ctx.return_nets:
                    nets.append(other)
                    hops += 1
    return out, nets


def _pulled(ctx, net: str, up: bool = False) -> str:
    """The resistor that pulls ``net`` to a supply (or, unless ``up``, to ground), or ''."""
    to = ctx.power_nets if up else ctx.return_nets
    for fp in ctx.board.footprints:
        if part_kind(fp) == "R" and len(fp.pads) == 2 and not not_fitted(fp) and {p.net for p in fp.pads} & {net} and ({p.net for p in fp.pads} - {net}) & to:
            if (ohms := parse_ohms(fp.value)) is not None and ohms >= PULL_MIN_OHM:
                return fp.ref
    return ""


def _i2c_bus(ctx, fp, pad) -> str:
    """The pull-up of this line if it is half of an I2C bus on ``fp``: pulled up itself, and the part's other bus pin on a
    net that is pulled up as well. '' otherwise."""
    name = (pad.pinfunction or "").upper()
    if not (mine := _pulled(ctx, pad.net, up=True)):
        return ""
    half = "SDA" if "SCL" in name or "SCK" in name else "SCL" if "SDA" in name else ""
    other = [q for q in fp.pads if q is not pad and q.net and q.net != pad.net and half and half in (q.pinfunction or "").upper()]
    return mine if other and all(_pulled(ctx, q.net, up=True) for q in other) else ""


def slow_signs(ctx, net: str) -> list[str]:
    """What on the line says that it cannot be fast, in words; empty when nothing does or the role is not a guess."""
    from .checks import SURE  # the limit below which a role is a guess

    r = ctx.roles.get(net)
    if r is None or r.confirmed or r.role not in ("fast_digital", "clock"):
        return []
    pads, nets = _line(ctx, net)
    if any(_kind(fp) == "T" for _, fp, _ in pads):
        return []
    # a name on this line that says clock or data silences the signs that rest on a pin's name
    busy = bool(_BUSY.search(ctx.name(net))) or any(_BUSY.search(p.pinfunction or "") and not _I2C_PIN.search(p.pinfunction or "") for n, _, p in pads if n == net)
    signs, seen = [], set()
    for n, fp, p in pads:
        if fp.ref in seen:
            continue
        kind = _kind(fp)
        if kind == "switch":
            signs.append(f"a switch or push button ({fp.ref})")
        elif kind == "led":
            signs.append(f"an LED ({fp.ref})")
        elif kind == "relay":
            signs.append(f"a relay ({fp.ref})")
        elif kind == "C" and len(fp.pads) == 2:
            other = next((q.net for q in fp.pads if q.net != n), None)
            farads = parse_farads(fp.value)
            if other in ctx.return_nets and farads is not None and farads >= SLOW_CAP_F:
                signs.append(f"{_farads(farads)} to {'ground' if other in ctx.ground_nets else 'a supply'} ({fp.ref})")
        elif kind == "R" and len(fp.pads) == 2 and (ohms := parse_ohms(fp.value)) is not None and ohms >= 1e5 and not ({q.net for q in fp.pads} - set(nets)) & ctx.return_nets:
            signs.append(f"{fp.value} in series ({fp.ref})")
        elif fp.prefix in ("Y", "X", "XTAL") and _32K.search(fp.value):
            signs.append(f"a 32 kHz crystal ({fp.ref})")
        elif n == net and not busy and _I2C_PIN.search(p.pinfunction or "") and (pull := _i2c_bus(ctx, fp, p)):
            signs.append(f"an I2C pin ({fp.ref}.{p.pinfunction}) with its pull-up ({pull})")
        elif not busy and _STATIC_PIN.match(p.pinfunction or "") and _talks(fp) and (pull := _pulled(ctx, n)):
            signs.append(f"a reset or enable pin ({fp.ref}.{p.pinfunction}) held by {pull}")
        else:
            continue
        seen.add(fp.ref)
    talkers = sorted({fp.ref for _, fp, _ in pads if _talks(fp)})
    if len(talkers) <= 1 and not signs and r.confidence < SURE:
        signs.append(f"only {talkers[0]} on it and no part to exchange data with" if talkers else "no chip or connector on it")
    return signs


def _farads(f: float) -> str:
    for unit, k in (("µF", 1e-6), ("nF", 1e-9), ("pF", 1e-12)):
        if f >= k:
            return f"{f / k:g} {unit}"
    return f"{f:g} F"


def slow_reason(ctx, net: str) -> str:
    """Why a gap under this line is a note, or ''."""
    signs = slow_signs(ctx, net)
    if not signs:
        return ""
    return f"{' and '.join(signs[:3])}: this line is not fast, whatever its pin or name says"


def ground_close_below(ctx, net: str, layer: str, width: float, pieces: list) -> dict[str, float]:
    """{layer: mm} of the gap ``pieces`` (stretches of a trace of ``width`` on ``layer``) that have ground under their whole
    width on a layer beyond the adjacent ones, no more than ``CLOSE_BELOW_MM`` of board away. Each stretch counts once, for
    the nearest such layer. Empty while the heights are guesses."""
    if ctx.stackup.assumed:
        return {}
    cu = ctx.board.copper_layers
    at = cu.index(layer)
    near = set(reference_layers(ctx.board, layer))
    grounds = frozenset(ctx.ground_nets)
    far = []
    for i, l in enumerate(cu):
        if l == layer or l in near:
            continue
        a, b = sorted((at, i))
        hs = [ctx.stackup.gaps.get(cu[k], {}).get(cu[k + 1]) for k in range(a, b)]
        if all(hs) and sum(hs) <= CLOSE_BELOW_MM and not (g := ctx.closed(l, grounds)).is_empty:
            far.append((sum(hs), l, g))
    out: dict[str, float] = {}
    for p in pieces:
        for _, l, g in sorted(far, key=lambda x: x[0]):
            over = p.length - sum(q.length for q in ctx.gap_pieces(p, layer, width, net, ref=g, ignore=Polygon()))
            if over >= MOSTLY * p.length:
                out[l] = out.get(l, 0.0) + p.length
                break
    return out
