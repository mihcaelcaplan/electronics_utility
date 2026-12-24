"""May a capacitor go between two nets, and where may it not be? One answer for the step a loop gets (loops.py) and for the places
that are offered (stitch_caps.py, loop_caps.py).

barrier.py finds the circuits and what separates them. It judges a net by its own circuit alone; here circuits that nothing isolating
separates count as one side, and what counts is how far a place is from the copper and the parts of the other side. As there: nothing
here says that a board is isolated or safe."""

from __future__ import annotations

import math
import re

import numpy as np
import shapely
from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from . import barrier
from .barrier import HIGH_V, HIGH_RATED_V, KEEP_MM, KNOWN
from .roles import part_kind

RATED_SHARE = 0.8  # own choice: how much of its rated voltage a capacitor may get
_MAINS = re.compile(r"(?:^|[^a-z])(?:mains|ac|vac|acin|ac_?(?:line|l|n|in)|neut(?:ral)?|live)(?:$|[^a-z])", re.I)
_BRIDGE = re.compile(r"bridge|^(?:KB[LPUJ]|GB[UJ]|MB\d+[SMF]|DB1\d\d|DF\d+[SM]|ABS\d|[BW]\d+C\d+)", re.I)
_X_CAP = re.compile(r"(?<![A-Za-z0-9])X[123](?![A-Za-z0-9])")
_Y_CAP = re.compile(r"(?<![A-Za-z0-9])Y[1-4](?![A-Za-z0-9])")
_ARRESTER = re.compile(r"K(?:1[3-9]\d|[2-9]\d\d)|D(?:2[2-9]|[3-9]\d)1|(?<!\d)(?:[2-9]\d\d)\s*V", re.I)  # S14K275, 14D471, 275V
_HV = re.compile(r"(?:^|[^a-z])hv(?:$|[^a-z])", re.I)
_SIGNAL = re.compile(r"(?:^|[^a-z])(?:en|enable|ok|pg|good|on|off|sense|sns|fb|mon|adc|ctrl|pwm|int|fault)(?:$|[^a-z])", re.I)
MOST_V = HIGH_RATED_V  # own choice: above this no place is offered, whatever the part
_THROUGH = {"L", "F", "FB", "TH", "NTC", "RT", "FL", "D", "BR", "DB"}  # what lies between the plug and the storage capacitor


def _kept(ctx, name: str, make):
    store = ctx.__dict__.setdefault("_sides", {})
    if name not in store:
        store[name] = make()
    return store[name]


# ---- the sides ------------------------------------------------------------------------------------------------


def _groups(ctx) -> list[int]:
    """For each circuit the number of its side."""
    def make():
        side = list(range(len(ctx.isolation.domains)))
        for k in getattr(ctx.isolation, "known", ()):
            for group in k["domains"]:
                for d in group[1:]:
                    old, new = side[d], side[group[0]]
                    side = [new if s == old else s for s in side]
        return side
    return _kept(ctx, "groups", make)


def side_of(ctx, net: str) -> int | None:
    """The side a net is on. None if that is not clear. A net that ends at an isolating part, and is in no circuit, is on the side of
    the pins it stands with there, if they are clearly nearer than those of the other side and all such parts agree."""
    iso = ctx.isolation
    if iso.status == "none":
        return 0
    if (d := iso.domain_of(net)) is not None:
        return _groups(ctx)[d]

    def make():
        says = set()
        known = {s.ref for s in iso.straddlers if s.kind in KNOWN}
        for fp in ctx.board.footprints:
            mine = [p.center for p in fp.pads if p.net == net]
            if fp.ref not in known or not mine:
                continue
            far: dict[int, float] = {}
            for p in fp.pads:
                if p.net and (d := iso.domain_of(p.net)) is not None:
                    s = _groups(ctx)[d]
                    far[s] = min([far.get(s, math.inf), *(math.dist(p.center, m) for m in mine)])
            near = sorted((mm, s) for s, mm in far.items())
            says.add(near[0][1] if len(near) > 1 and near[0][0] <= near[1][0] / 2 else None)
        return says.pop() if len(says) == 1 else None
    return _kept(ctx, f"side:{net}", make)


def _mains(ctx) -> dict[int, str]:
    """{side: why it is taken to be joined to the mains}. A sign of the mains is a net named so with a fuse or a surge arrester on it, an X
    capacitor, a surge arrester for 200 V and more, or a capacitor rated that high behind a bridge rectifier. From there it goes on through
    fuses, chokes and diodes, and with that to the whole side."""
    def make():
        parts, by_net = {}, {}
        for fp in ctx.board.footprints:
            parts[id(fp)] = nets = {p.net for p in fp.pads if p.net and not p.net.startswith("unconnected-")}
            for n in nets:
                by_net.setdefault(n, []).append(fp)
        is_in = lambda fp, kinds: part_kind(fp) in kinds or fp.prefix in kinds  # noqa: E731
        arrester = lambda fp: fp.prefix in ("RV", "MOV", "VDR")  # noqa: E731

        def low(n):  # its name gives a voltage that is not dangerous
            v = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*V", n, re.I)]
            return bool(v) and max(v) <= HIGH_V
        signs = []  # (net, what says so)
        for n, on in by_net.items():
            if _MAINS.search(n.rsplit("/", 1)[-1]) and not n.startswith("Net-(") and not low(n) and any(is_in(q, {"F"}) or arrester(q) for q in on):
                signs.append((n, f"the name {ctx.name(n)}"))
        for fp in ctx.board.footprints:
            nets, text = parts[id(fp)], f"{fp.value} {fp.lib_id.split(':')[-1]}"
            if len(nets) == 2 and part_kind(fp) == "C" and _X_CAP.search(fp.value) and not _Y_CAP.search(fp.value):  # a Y capacitor bridges two sides
                signs += [(n, f"the X capacitor {fp.ref}") for n in nets]
            if arrester(fp) and _ARRESTER.search(fp.value):
                signs += [(n, f"the surge arrester {fp.ref}") for n in nets]
            if len(nets) == 4 and is_in(fp, {"D", "BR", "DB"}) and _BRIDGE.search(text):
                for n in nets:
                    if any(part_kind(q) == "C" and max((float(v) for v in barrier._VOLTS.findall(q.value)), default=0) >= HIGH_RATED_V for q in by_net[n]):
                        signs.append((n, f"the rectifier {fp.ref} with a capacitor rated {HIGH_RATED_V:g} V or more"))
        out: dict[int, str] = {}
        for net, why in signs:
            seen, todo = {net}, [net]
            while todo:
                n = todo.pop()
                if (s := side_of(ctx, n)) is not None:
                    out.setdefault(s, why)
                if n in ctx.ground_nets:
                    continue
                for q in by_net[n]:
                    if is_in(q, _THROUGH) and len(parts[id(q)]) <= 4:
                        more = parts[id(q)] - seen
                        seen |= more
                        todo += more
        return out
    return _kept(ctx, "mains", make)


# ---- what is asked ------------------------------------------------------------------------------------------------


def may_join(ctx, a: str, b: str, value: float | None = None) -> dict | None:
    """Why no capacitor is offered between these two nets wherever it lies: {"code": "gap" | "mains" | "high", "text"}; None if one may be.
    ``value``: the voltage the user gave, where the names do not say it. On a side joined to the mains a place is offered only between
    nets whose own names give a low voltage (+12V and GND); a number the user gives does not lift that."""
    no = lambda code, text: {"code": code, "text": f"{text} No place is offered here. Choose a part rated for it."}  # noqa: E731
    sa, sb = side_of(ctx, a), side_of(ctx, b)
    if sa is None or sa != sb:
        return {"code": "gap", "text": f"{ctx.barrier_note()}."}
    named = volts_between(ctx, a, b)
    if (why := _mains(ctx).get(sa)) and not (named and named["value"] <= HIGH_V):
        return no("mains", f"This circuit looks joined to the mains ({why}), and so does what lies behind its rectifier.")
    v = named["value"] if named else value
    if v is not None and v > MOST_V:
        return no("high", f"There are {v:g} V between {ctx.name(a)} and {ctx.name(b)}.")
    if v is None and (high := [ctx.name(n) for n in (a, b) if _HV.search(n.rsplit("/", 1)[-1]) and not _SIGNAL.search(n.rsplit("/", 1)[-1])]):
        return no("high", f"{high[0]} looks like a high voltage by its name.")
    return None


def _others(ctx, a: str, b: str) -> tuple[list | None, list]:
    """(its circuits, bodies) of the other side, seen from above; None for the circuits where that side may be anywhere."""
    iso = ctx.isolation
    if iso.status == "none":
        return [], []
    mine = side_of(ctx, a)
    if mine is None or mine != side_of(ctx, b):
        return None, []
    groups = _groups(ctx)
    circuits = [d for d, layers in enumerate(barrier._by_domain(ctx)) if groups[d] != mine and layers]
    bodies = []
    for fp in ctx.board.footprints:
        on = {side_of(ctx, p.net) for p in fp.pads if p.net} - {None}
        if on and mine not in on and fp.bbox:
            bodies.append(box(*fp.bbox))
    return circuits, bodies


def other_side(ctx, a: str, b: str):
    """The copper and the parts of the other side, on all layers, without a distance. Empty without isolation."""
    def make():
        circuits, bodies = _others(ctx, a, b)
        copper = [barrier._EVERYWHERE] if circuits is None else [g for d in circuits for g in barrier._by_domain(ctx)[d].values()]
        out = unary_union([*copper, *bodies]) if copper or bodies else Polygon()
        shapely.prepare(out)
        return out
    return _kept(ctx, f"other:{min(a, b)}\0{max(a, b)}", make)


def forbidden(ctx, a: str, b: str, own=()):
    """Where neither the body nor the copper of a capacitor between these nets may be, on either side of the board: within
    ``KEEP_MM`` of the other side's copper, on its parts, under a part that separates the two, and in the clearance kept today around
    other high-voltage nets. ``own``: the nets of the capacitor's own loop, which it has to be beside; no clearance is kept for them here
    beyond the board's rules."""
    def make():
        circuits, bodies = _others(ctx, a, b)
        out = [unary_union([barrier._EVERYWHERE]).buffer(KEEP_MM, quad_segs=8)] if circuits is None else [barrier.round_others(ctx, circuits, KEEP_MM)] if circuits else []
        out += bodies
        if circuits != []:
            under = {s.ref for s in ctx.isolation.straddlers if len({_groups(ctx)[d] for d in s.domains}) > 1}
            out += [box(*fp.bbox) for fp in ctx.board.footprints if fp.ref in under and fp.bbox and len(fp.pads) > 2]
        barrier.rings(ctx, a)
        out += [g for n, g in ctx._rings.items() if n not in (a, b, *own)]
        area = unary_union(out) if out else Polygon()
        shapely.prepare(area)
        return area
    return _kept(ctx, "\0".join(["forbidden:", *sorted((a, b)), "own:", *sorted(set(own) - {a, b})]), make)


def way_clear(ctx, a: str, b: str, pin, xs, ys) -> np.ndarray:
    """For each place of a pad: does the straight line to its pin (a polygon) keep off the other side? A pin beside a transformer is
    near it already, so the line may come as near as the pin is, and no nearer."""
    xs, ys = np.atleast_1d(xs), np.atleast_1d(ys)
    other = other_side(ctx, a, b)
    if other.is_empty:
        return np.ones(len(xs), bool)
    c = pin.centroid
    lines = shapely.linestrings(np.stack([np.c_[xs, ys], np.tile([c.x, c.y], (len(xs), 1))], axis=1))
    keep = min(pin.distance(other), KEEP_MM)
    return ~shapely.intersects(other, lines) & (shapely.distance(lines, other) >= keep - 1e-3)


# ---- the voltage ----------------------------------------------------------------------------------------------------


def volts(net: str) -> float | None:
    """The voltage in a net's name: 5v_A, 3v3, +12V, -10v. None if it does not say."""
    s = net.rsplit("/", 1)[-1]
    if m := re.search(r"(?<![A-Za-z0-9.])([+-]?)(\d+)[vV](\d+)(?!\d)", s):
        return float(f"{m[1]}{m[2]}.{m[3]}")
    if m := re.search(r"(?<![A-Za-z0-9.])([+-]?)(\d+(?:\.\d+)?)\s*[vV](?![a-z0-9])", s):
        return float(m[1] + m[2])
    return None


def volts_between(ctx, a: str, b: str) -> dict | None:
    """{"value", "from"} if the names of both nets say it (a ground is 0 V), else None: only the user can know."""
    v = [0.0 if n in ctx.ground_nets else volts(n) for n in (a, b)]
    return None if None in v else {"value": round(abs(v[0] - v[1]), 2), "from": "the names of the nets"}


def rating_words(value: dict | float | None, a: str, b: str) -> str:
    """What to say about the part's rating, always. ``a`` and ``b``: the nets as the user reads them (``ctx.name``)."""
    v = value["value"] if isinstance(value, dict) else value
    if not v:
        return f"The voltage between {a} and {b} is not known here. Check it, and pick a part that is rated clearly above it."
    return f"There are {v:g} V between {a} and {b}. Pick a part that is rated clearly above that, for {math.ceil(v / RATED_SHARE - 1e-9):g} V or more."
