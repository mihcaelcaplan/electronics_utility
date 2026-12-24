"""Circuits that may be isolated from each other: which part separates them, how close their copper comes, and what must
not be added near the gap.

Nothing here says that a board is isolated or safe, or how large a distance should be. That depends on voltage, material
and the standard that applies, which the board file does not hold. So the finding names a place and asks a question."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np
import shapely
from shapely import STRtree
from shapely.geometry import Point, Polygon, box
from shapely.ops import nearest_points, unary_union

from .board import Board, Footprint, net_bridges, not_fitted, parse_ohms, via_layers
from .coppers import kept
from .roles import (OPEN_OHM, Isolation, NetRole, Straddler, _isolator_kind, _two_pin_links, is_connector, is_ic, part_kind)

KNOWN = ("transformer", "optocoupler", "digital isolator", "isolated converter")
KEEP_MM = 8.0  # own choice, not a creepage figure: new copper this close to the other circuit is not proposed
WORTH_SHARE = 0.5  # own choice: copper closer than half of what the isolating part itself keeps apart goes to the main list
ROWS_MM = 2.0  # own choice: an unknown chip may be an isolator only if its two rows of pads are at least this far apart
BESIDE_MM = 0.1  # own choice: "away from" a part that bridges the gap starts this far from its pads
HIGH_V = 60.0  # own choice for "high voltage" in a net name: above it, direct voltage no longer counts as extra-low by most standards
HIGH_RATED_V = 200.0  # own choice: a capacitor rated this high hints at a high-voltage net
_EARTH = re.compile(r"(?:^|[^a-z])(?:pe|earth|chassis|shield|frame)(?:$|[^a-z])", re.I)
_VOLTS = re.compile(r"(?<![\d.])(\d{2,4})\s*V(?:ac|dc)?(?![A-Za-z0-9])", re.I)
_HIGH_NAME = re.compile(r"(?:^|[^a-z])(?:hv|mains|ac_?(?:line|l|n)|neut(?:ral)?)(?:$|[^a-z])", re.I)


@dataclass
class Gap(Isolation):
    """``known``: {"parts": [refs], "kinds": [str], "sides": [[return nets], [return nets]], "domains": [[int], [int]],
    "pad_gap_mm", "pad_part", "across": [see ``_across``]} per pair of circuits with a known isolating part between them, the
    closest pads first."""

    known: list[dict] = field(default_factory=list)
    overruled: str = ""  # why "they are joined" was not taken over

    def to_dict(self) -> dict:
        return super().to_dict() | {"known": self.known, "overruled": self.overruled}


# ---- which circuits ------------------------------------------------------------------------------------


def _windings(fp: Footprint) -> list[list[str]]:
    """The nets at the two ends of each winding, by the usual pin names (AA and AB, SA and SB, SC and SD). A winding conducts:
    without it, an output that has only a rectifier and a capacitor would fall into two halves."""
    ends: dict[tuple[str, int], set[str]] = defaultdict(set)
    for p in fp.pads:
        if p.net and re.fullmatch(r"[AS][A-H]", p.pinfunction or ""):
            ends[p.pinfunction[0], (ord(p.pinfunction[1]) - ord("A")) // 2].add(p.net)
    return [sorted(n) for n in ends.values() if len(n) == 2]


def _return_of(board: Board, nets: set[str]) -> list[str]:
    """A name for a circuit without a ground that any rule knows: the net on most of its capacitors."""
    n: dict[str, int] = defaultdict(int)
    for fp, a, b in _two_pin_links(board, {"C"}):
        if a in nets and b in nets:
            n[a] += 1
            n[b] += 1
    named = lambda x: not re.search(r"Net-\(", x)  # noqa: E731
    return sorted(n, key=lambda x: (-n[x], not named(x), x))[:1]


def find_gap(board: Board, roles: dict[str, NetRole], guessed: dict[str, str] | None = None) -> Gap:
    """Circuits that share no conductive path, and the parts between them.

    Nets are joined through every part except: known isolators, capacitors, resistors of 100 k and up,
    connectors, parts that are not fitted, and parts with pins on two grounds that have no DC tie (such a
    part may be an isolator this code does not know). Ties are 0R, net ties, closed solder jumpers,
    ferrites, inductors and low-value resistors. Every group with a ground net, or with its own supply, is a domain.

    Errs towards reporting: use the result to hold back copper, vias, capacitors and moves between
    domains and to ask the user, never to state that a board is isolated or safe."""
    # what a net was taken for before you answered still counts: an answer about a net must not make a gap disappear
    grounds = {n for n, r in roles.items() if "ground" in (r.role, (guessed or {}).get(n))}
    supplies = {n for n, r in roles.items() if "power" in (r.role, (guessed or {}).get(n))} - grounds
    parent: dict[str, str] = {}

    def find(n):
        while parent.setdefault(n, n) != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    def join(nets):
        nets = list(nets)
        for n in nets[1:]:
            parent[find(n)] = find(nets[0])

    pins = {fp.ref: sorted({p.net for p in fp.pads if p.net in roles}) for fp in board.footprints}
    for b in net_bridges(board):
        join(n for n in b.nets if n in roles)
    for fp, a, b in _two_pin_links(board, {"R", "L", "FB"}):
        ohm = parse_ohms(fp.value) if part_kind(fp) == "R" else 0
        if not not_fitted(fp) and ohm is not None and ohm <= 10:
            join((a, b))
    tie = {n: find(n) for n in grounds}

    held: list[tuple[Footprint, str]] = []
    for fp in board.footprints:
        nets, kind = pins[fp.ref], part_kind(fp)
        if len(nets) < 2 or is_connector(fp) or fp.prefix in ("TP", "H", "MH"):
            continue
        if re.search(r"jumper", fp.lib_id, re.I) or (not_fitted(fp) and not is_ic(fp) and len(nets) == 2):
            continue  # an open jumper or an empty place; closed ones are ties, joined above
        iso = _isolator_kind(fp)
        if iso:
            held.append((fp, iso))
            for w in _windings(fp) if iso == "transformer" else ():
                join(w)
        elif kind == "C":
            held.append((fp, "capacitor"))
        elif kind == "R" and len(nets) == 2 and (parse_ohms(fp.value) or 0) >= OPEN_OHM:
            continue
        elif len({tie[n] for n in nets if n in grounds}) > 1 or (len(nets) > 2 and fp.prefix in ("SW", "S", "K", "RN", "RA")):
            # also switches, relays and resistor networks: their poles are separate, and which pins pair up is not known
            held.append((fp, "unknown"))
        else:
            join(nets)

    groups: dict[str, set[str]] = defaultdict(set)
    for n in roles:
        groups[find(n)].add(n)
    # a transformer's secondary may have no net that any rule calls ground or power; an isolator's far side still counts
    far = {find(n) for fp, k in held if k not in ("capacitor", "unknown") for n in pins[fp.ref]}
    live = {find(n) for fp in board.footprints if is_ic(fp) or part_kind(fp) in ("Q", "D") for n in pins[fp.ref]}
    # ... if it has a supply, or a capacitor between two of its own nets, whatever they are called ("OUT DC -")
    fed = {find(a) for fp, a, b in _two_pin_links(board, {"C"}) if not not_fitted(fp) and find(a) == find(b)}
    chosen = [g for root, g in groups.items() if root in live and ((g & grounds) or root in far and (g & supplies and len(g) > 1 or root in fed))]
    if len(chosen) < 2:
        return Gap()
    chosen.sort(key=lambda g: (-len(g), sorted(g)))
    out = Gap("possible", chosen, [sorted(g & grounds)[:3] or sorted(g & supplies)[:3] or _return_of(board, g) for g in chosen])
    where = {n: i for i, g in enumerate(chosen) for n in g}
    for fp, kind in held:
        ds = tuple(sorted({where[n] for n in pins[fp.ref] if n in where}))
        if len(ds) > 1:
            out.straddlers.append(Straddler(fp.ref, kind, ds, fp.at))
    if any(s.kind in KNOWN for s in out.straddlers):
        out.status = "likely"
        out.known = _known(board, out)
    return out


def _pad_gap(fp: Footprint, a: set[str], b: set[str]) -> float:
    pa, pb = ([p.poly for p in fp.pads if p.net in s] for s in (a, b))
    return min((x.distance(y) for x in pa for y in pb), default=math.inf)


def _two_rows(fp: Footprint, a: set[str], b: set[str]) -> bool:
    """All pads of ``a`` on one side of the part and all of ``b`` on the other, well apart, as on a part made to separate them."""
    if _pad_gap(fp, a, b) < ROWS_MM:
        return False
    t = -math.radians(fp.angle)  # KiCad turns counter-clockwise, with y pointing down
    along = lambda p, u: p.center[0] * u[0] + p.center[1] * u[1]  # noqa: E731
    for u in ((math.cos(t), math.sin(t)), (-math.sin(t), math.cos(t))):
        xs, ys = ([along(p, u) for p in fp.pads if p.net in s] for s in (a, b))
        if xs and ys and (max(xs) < min(ys) or max(ys) < min(xs)):
            return True
    return False


def _known(board: Board, iso: Gap) -> list[dict]:
    """The pairs of circuits on opposite sides of a known isolating part. Circuits that share one side of it (a PoE input
    and its switched return) are one side, not a pair of their own."""
    fps, dom = {f.ref: f for f in board.footprints}, iso.domains
    apart: dict[tuple[int, int], list[Straddler]] = defaultdict(list)
    for s in iso.straddlers:
        if s.kind in KNOWN:
            d = {(i, j): _pad_gap(fps[s.ref], dom[i], dom[j]) for i in s.domains for j in s.domains if i < j}
            for ij, mm in d.items():
                if len(d) == 1 or mm >= 0.5 * max(d.values()):
                    apart[ij].append(s)
    # circuits that another part links without separating them (a hot-swap switch in the return) are one side
    side = {i: i for i in range(len(dom))}
    for s in iso.straddlers:
        if s.kind != "unknown" or is_ic(fps[s.ref]) and len(s.domains) == 2 and _two_rows(fps[s.ref], *(dom[i] for i in s.domains)):
            continue
        for i in s.domains:
            for j in s.domains:
                a, b = ({k for k in side if side[k] == side[x]} for x in (i, j))
                if side[i] != side[j] and not any(tuple(sorted((x, y))) in apart for x in a for y in b):
                    for k in b:
                        side[k] = side[i]
    pairs: dict[tuple, list[Straddler]] = defaultdict(list)
    for (i, j), ss in apart.items():
        pairs[tuple(sorted((side[i], side[j])))] += ss
    out = []
    for (i, j), ss in pairs.items():
        groups = [[k for k in side if side[k] == x] for x in (i, j)]
        a, b = (set().union(*(dom[k] for k in g)) for g in groups)
        near = {s.ref: _pad_gap(fps[s.ref], a, b) for s in ss}
        # an isolating chip this code does not know counts for the distance if its pins lie in two rows, one per side
        near |= {s.ref: _pad_gap(fps[s.ref], a, b) for s in iso.straddlers if s.kind == "unknown" and is_ic(fps[s.ref])
                 and {side[k] for k in s.domains} == {i, j} and _two_rows(fps[s.ref], a, b)}
        part = min(near, key=lambda r: (near[r], r))
        refs = sorted({s.ref for s in ss}, key=lambda r: (near[r], r))
        kinds = {s.ref: s.kind for s in ss}
        out.append({"parts": refs, "kinds": [kinds[r] for r in refs], "sides": [[n for k in g for n in iso.returns[k]][:3] for g in groups],
                    "domains": groups, "pad_gap_mm": round(near[part], 2), "pad_part": part, "across": _across(board, a, b, set(refs))})
    return sorted(out, key=lambda k: (k["pad_gap_mm"], k["parts"]))


def _coil(board: Board, fp: Footprint) -> set[str]:
    """The pad numbers of a relay's coil: by name, else the only two pins with a diode across them. Empty if neither tells."""
    named = {p.number for p in fp.pads if re.fullmatch(r"A[12]|COIL.*", p.number, re.I) or re.search(r"coil|^A[12]$", p.pinfunction or "", re.I)}
    if named:
        return named
    diodes = [{a, b} for _, a, b in _two_pin_links(board, {"D"})]
    pairs = {frozenset((p.number, q.number)) for p in fp.pads for q in fp.pads if p.net and q.net and p.net != q.net and {p.net, q.net} in diodes}
    return set(*pairs) if len(pairs) == 1 else set()


def _contact(board: Board, fp: Footprint, a: set[str], b: set[str]) -> list | None:
    """Two pads of this relay or switch, one on each side, that a contact may join, or None. Pads are paired by the usual
    numbering where it is known (21, 22 and 24 are one pole of a relay; 1 and 12 one of six slide switches); else any two may be."""
    coil = _coil(board, fp) if fp.prefix == "K" else set()
    pads = [p for p in fp.pads if p.number not in coil]
    count = len({p.number for p in fp.pads})
    if fp.prefix == "K" and pads and all(re.fullmatch(r"[1-9][1-9]", p.number) for p in pads):
        pole = lambda p: p.number[0]  # noqa: E731
    elif re.search(r"SPSTx\d+", fp.lib_id, re.I) and count % 2 == 0 and all(p.number.isdigit() and 1 <= int(p.number) <= count for p in pads):
        pole = lambda p: min(int(p.number), count + 1 - int(p.number))  # noqa: E731
    else:
        pole = lambda p: 0  # noqa: E731
    pairs = [(p, q) for p in pads for q in pads if p.net in a and q.net in b and pole(p) == pole(q)]
    grounded = lambda pq: -sum(bool(re.search(r"gnd|vss", x.net, re.I)) for x in pq)  # noqa: E731
    return min(pairs, key=grounded) if pairs else None


def _across(board: Board, a: set[str], b: set[str], known: set[str]) -> list[dict]:
    """The other parts with pads on both sides: {"ref", "kind", "joins", "pins", "nets"}. ``joins``: "may" for a contact that may be
    closed, "if closed" for an open jumper, "if fitted" for an empty place, else "". ``pins`` and ``nets`` say which contact."""
    out = []
    for fp in board.footprints:
        nets = {p.net for p in fp.pads}
        if fp.ref in known or not nets & a or not nets & b:
            continue
        kind, joins, pins, on = part_kind(fp), "", [], []
        if re.search(r"jumper", fp.lib_id, re.I) or fp.prefix == "JP":
            what, joins = "jumper", "if closed"
        elif fp.prefix in ("K", "SW", "S"):
            what = "relay" if fp.prefix == "K" else "switch"
            if pq := _contact(board, fp, a, b):
                joins, pins, on = "may", [p.number for p in pq], [p.net for p in pq]
        elif is_connector(fp):
            jack = re.search(r"rj-?45|magjack|8p8c", f"{fp.value} {fp.lib_id}", re.I) or {"TD+", "RD+"} <= {(p.pinfunction or "").upper() for p in fp.pads}
            what = "network jack" if jack else "connector"
        elif kind == "C":
            what = "capacitor"
        elif kind in ("R", "L", "FB") and len(nets) == 2:
            what, joins = {"R": "resistor", "L": "inductor", "FB": "ferrite"}[kind], "if fitted" if not_fitted(fp) else ""
        else:
            what = "chip" if is_ic(fp) or fp.prefix in ("U", "IC") else "part"
        out.append({"ref": fp.ref, "kind": what, "joins": joins, "pins": pins, "nets": on})
    return sorted(out, key=lambda x: (x["kind"], [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", x["ref"])]))


def across_words(ctx, k: dict) -> str:
    """The other parts with pads on both sides, said by kind, as whole sentences. Empty if there are none."""
    by: dict[tuple, list[dict]] = defaultdict(list)
    for x in k.get("across", ()):
        by[x["kind"], x["joins"]].append(x)
    said = []
    for (kind, joins), xs in by.items():
        refs, many = _some([x["ref"] for x in xs]), len(xs) > 1
        if joins == "may":
            continue  # said first, see ``check_isolation``
        if kind == "relay":
            said.append(f"relay{'s' * many} {refs}, with no contact found that joins the sides")
        elif kind == "switch":
            said.append(f"switch{'es' * many} {refs}, whose contacts do not join the sides by the usual pin numbering")
        elif kind == "jumper":
            said.append(f"open jumper{'s' * many} {refs}, which would join the sides if closed")
        elif joins:
            said.append(f"empty place{'s' * many} for {kind}{'s' * many} {refs}, which would join the sides if fitted")
        elif kind == "capacitor":
            said.append(f"capacitor{'s' * many} {refs} across the gap")
        elif kind == "network jack":
            said.append(f"network jack{'s' * many} {refs}, taken to hold the transformers that such a jack may have")
        elif kind == "resistor":
            said.append(f"resistor{'s' * many} {refs} of 100 k or more")
        else:
            said.append(f"{kind}{'s' * many} {refs}, taken not to join the sides, which the file does not show")
    return f"Other parts with pads on both sides: {'; '.join(said)}. " if said else ""


def may_join(k: dict) -> list[dict]:
    """The relays and switches through which the two circuits may be joined: which contact is closed, the board file does not say."""
    return [x for x in k.get("across", ()) if x["joins"] == "may"]


def joining_words(k: dict) -> str:
    """What the question must mention: parts that join the two circuits, or would. Empty if there are none."""
    may, would = may_join(k), [x for x in k.get("across", ()) if x["joins"] in ("if closed", "if fitted")]
    said = ""
    if may:
        said = (f"Are they ever joined through {_some([x['kind'] + ' ' + x['ref'] for x in may])}? The board file does not show which contact is closed, "
                "with the power off or on.")
    if would:
        said += (" " if said else "") + (f"{_some([x['ref'] for x in would])} would join them if {' or '.join(sorted({x['joins'][3:] for x in would}))}, so keeping them apart may be optional here.")
    return said


# ---- how close -----------------------------------------------------------------------------------------


def _copper(ctx, nets: set[str]) -> dict[str, list]:
    """{layer: [(shape, net)]}: every piece of copper of these nets, on inner layers too."""
    return kept(ctx.board, ("pieces", frozenset(nets)), lambda: _pieces(ctx.board, nets))


def _whole(ctx, nets: set[str]) -> dict[str, object]:
    """{layer: all copper of these nets as one shape}"""
    return {l: kept(ctx.board, ("circuit", l, frozenset(n for _, n in gs)), lambda: unary_union([g for g, _ in gs])) for l, gs in _copper(ctx, nets).items()}


def _pieces(b, nets: set[str]) -> dict[str, list]:
    out = defaultdict(list)
    tracks, vias = [t for t in b.tracks if t.net in nets], [v for v in b.vias if v.net in nets]
    for t, g in zip(tracks, shapely.buffer([t.line for t in tracks], [t.width / 2 for t in tracks], quad_segs=8)):
        out[t.layer].append((g, t.net))
    for v, g in zip(vias, shapely.buffer(shapely.points([v.at for v in vias]) if vias else [], [v.size / 2 for v in vias], quad_segs=8)):
        for l in via_layers(b, v):
            out[l].append((g, v.net))
    for p in b.pads:
        if p.net in nets:
            for l in p.layers:
                if l in b.copper_layers:
                    out[l].append((p.poly, p.net))
    for z in b.zones:
        if z.net in nets and not z.keepout:
            for l, polys in z.fills.items():
                out[l] += [(g, z.net) for g in polys]
    return out


def closest(ctx, pair: dict) -> dict | None:
    """Where the copper of the two sides comes closest on one layer: {"gap_mm", "layer", "at", "nets", "ends", "by_layer", "near"}.
    Protective earth is left out: it may run beside either circuit, and be joined to one, on purpose."""
    iso = ctx.isolation
    a, b = ({n for k in g for n in iso.domains[k] if not _EARTH.search(n)} for g in pair["domains"])
    ca, cb = _copper(ctx, a), _copper(ctx, b)
    if (at := _nearest(ctx, ca, cb)) is None:
        return None
    # at the pads of a part that is there to bridge the gap, that part sets the distance: name it, and look elsewhere too
    parts, at_part, there = {f.ref: f for f in ctx.board.footprints if f.ref in {*pair["parts"], *(x["ref"] for x in pair.get("across", ()))}}, "", at
    elsewhere, left_out = None, []
    while there and (own := next((f for f in parts.values() if _at_pads(f, a, b, there)), None)):
        at_part = at_part or own.ref
        left_out.append(own.ref)
        del parts[own.ref]
        ca, cb = (_without(c, own) for c in (ca, cb))
        there = elsewhere = _nearest(ctx, ca, cb)
    if elsewhere and elsewhere["gap_mm"] < at["gap_mm"] + 0.1:  # just as close without that part: it is not what sets the distance
        at_part, elsewhere, left_out = "", None, []
    out = at | {"at_part": at_part, "left_out": left_out, "elsewhere": {q: elsewhere[q] for q in ("gap_mm", "layer", "at", "nets")} if elsewhere else None}
    whole = [_whole(ctx, a), _whole(ctx, b)]
    cu = ctx.board.copper_layers
    out["overlap_mm2"] = {f"{l} and {m}": round(area) for l, m in zip(cu, cu[1:])
                          if (area := sum(x[l].intersection(y[m]).area for x, y in (whole, whole[::-1]) if l in x and m in y)) >= 1}
    return out


def _at_pads(fp: Footprint, a: set[str], b: set[str], at: dict) -> bool:
    """Is this place just the gap between the part's own pads, and not other copper that comes closer under it?"""
    area = unary_union([p.poly for p in fp.pads if p.net in a | b]).convex_hull.buffer(0.01)
    return area.contains(Point(at["at"])) and at["gap_mm"] >= 0.9 * _pad_gap(fp, a, b)


def _without(copper: dict[str, list], fp: Footprint) -> dict[str, list]:
    """The copper less what lies within the area of this part's pads, on their layers."""
    area = unary_union([p.poly for p in fp.pads]).convex_hull.buffer(BESIDE_MM)
    on = {l for p in fp.pads for l in p.layers}
    return {l: [(h, n) for g, n in gs if not (h := g.difference(area) if g.intersects(area) else g).is_empty] if l in on else gs for l, gs in copper.items()}


def _pairs(ga: list, gb: list) -> tuple:
    """(which of ``ga``, the one of ``gb`` nearest to it, their distance), for all that may be the closest pair. Looks close by first."""
    ga, gb = np.array(ga, dtype=object), np.array(gb, dtype=object)
    large = shapely.get_num_coordinates(gb) > 100
    shapely.prepare(gb[large])  # a trace against a pour is quick to measure only with the pour prepared
    small, near, reach = STRtree(gb[~large]), np.zeros(len(ga), dtype=bool), 0.1
    while not near.any() and reach < 1000:
        reach *= 1.6
        near[small.query(ga, predicate="dwithin", distance=reach)[0]] = True
        for g in gb[large]:
            near |= shapely.dwithin(g, ga, reach)
    k = np.flatnonzero(near) if near.any() else np.arange(len(ga))
    (i, j), d = STRtree(gb).query_nearest(ga[k], return_distance=True, all_matches=False)
    return k[i], j, d


def _nearest(ctx, ca: dict[str, list], cb: dict[str, list]) -> dict | None:
    best, by_layer = None, {}
    for l in ctx.board.copper_layers:
        if not ca.get(l) or not cb.get(l):
            continue
        ga, gb = [g for g, _ in ca[l]], [g for g, _ in cb[l]]
        i, j, d = _pairs(ga, gb)
        k = int(d.round(6).argmin())
        by_layer[l] = round(float(d[k]), 2)
        if best is None or d[k] < best[0] - 1e-6:
            best = (float(d[k]), l, ca[l][int(i[k])], cb[l][int(j[k])])
    if best is None:
        return None
    d, l, (ga, na), (gb, nb) = best
    p, q = nearest_points(ga, gb)
    return {"gap_mm": round(d, 2), "layer": l, "at": [round((p.x + q.x) / 2, 3), round((p.y + q.y) / 2, 3)], "nets": [na, nb],
            "ends": [[round(p.x, 3), round(p.y, 3)], [round(q.x, 3), round(q.y, 3)]], "by_layer": by_layer, "near": (ga, gb)}


def _some(xs: list[str], most: int = 3) -> str:
    xs = xs[:most] + ([f"{len(xs) - most} more"] if len(xs) > most else [])
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]


def _main_returns(ctx, k: dict) -> list[list[str]]:
    """The grounds that name each side: those with the most pads first. A floating driver's own ground does not name a circuit."""
    count: dict[str, int] = defaultdict(int)
    for p in ctx.board.pads:
        count[p.net] += 1
    out = []
    for group, given in zip(k["domains"], k["sides"]):
        nets = [n for i in group for n in ctx.isolation.domains[i] if n in ctx.ground_nets]
        nets = sorted(nets, key=lambda n: (-count[n], n))
        out.append([n for n in nets if count[n] >= 0.2 * count[nets[0]]][:2] if nets else given)
    return out


def check_isolation(ctx) -> list:
    """At most one finding per board: the pair of circuits that comes closest, measured against its own isolating part."""
    from .findings import Finding, Shape, poly_shapes

    iso = ctx.isolation
    seen = [(at["gap_mm"] / max(k["pad_gap_mm"], 1e-6), k, at) for k in getattr(iso, "known", ()) if not k.get("joined") and (at := closest(ctx, k))]
    if not seen:
        return []
    share, k, at = min(seen, key=lambda x: (x[0], x[1]["parts"]))
    contacts = may_join(k)  # then nothing here says that they are separate at all: only a question, and in the notes
    worth, sure = share < WORTH_SHARE, not contacts
    names = [ctx.name(n) for n in at["nets"]]
    sides = [_some([ctx.name(n) for n in s], 2) if s else ctx.name(n) for s, n in zip(_main_returns(ctx, k), at["nets"])]
    contact = _some([f"{x['kind']} {x['ref']}" for x in contacts]) if contacts else ""
    there = at["elsewhere"]
    many = len(k["parts"]) > 1
    x, y = at["at"]
    here = Point(x, y).buffer(4.0)
    shapes = [s for g in at["near"] for s in poly_shapes(g.intersection(here), at["layer"], "problem")]
    shapes += [Shape("line", at["layer"], at["ends"], "measure", 0.1, text=f"{at['gap_mm']:.2f} mm"), Shape("circle", None, [x, y], "problem", width=2.0)]
    shapes += [Shape("label", None, [round(q, 3) for q in f.at], "context", text=f.ref) for f in ctx.board.footprints if f.ref in k["parts"][:3]]
    return [Finding(
        check="isolation", key="#barrier:" + "+".join(sorted(k["parts"])),
        title=(f"Two circuits that {contact} may join come within {at['gap_mm']:.2f} mm of each other" if contacts else
               f"{_some(k['parts'])} {'separate' if many else 'separates'} two circuits whose copper comes within {at['gap_mm']:.2f} mm"),
        explanation=(
            f"The circuit of {sides[0]} and that of {sides[1]} meet at {_some([f'{r} ({kind})' for r, kind in zip(k['parts'], k['kinds'])])}, made to separate two circuits. "
            + ("But " + "; ".join(f"{x['kind']} {x['ref']} has contacts on both sides (pins {x['pins'][0]} and {x['pins'][1]}, on {ctx.name(x['nets'][0])} and {ctx.name(x['nets'][1])})" for x in contacts)
               + ", so the two may be joined at times. " if contacts else "No conducting path was found between them. ")
            + across_words(ctx, k) + f"On {at['layer']}, near ({x:.1f}, {y:.1f}), {names[0]} and {names[1]} are "
            f"{at['gap_mm']:.2f} mm apart. "
            + (f"That is the gap between the pads of {at['at_part']}, which bridges the two circuits" + (
                f"; leaving out the pads of {_some(at['left_out'])}, the smallest distance is {there['gap_mm']:.2f} mm, on {there['layer']} near ({there['at'][0]:.1f}, {there['at'][1]:.1f}). " if there else ". ")
               if at["at_part"] else "")
            + ("" if at["at_part"] == k["pad_part"] else f"The pads of {k['pad_part']} itself are {k['pad_gap_mm']:.1f} mm apart. ")
            + (f"Smallest distance per layer: {', '.join(f'{l} {d:.2f} mm' for l, d in at['by_layer'].items())}. " if len(at["by_layer"]) > 1 else "")
            + (f"Seen from above, the two also overlap on neighbouring layers, with only board material between them: {', '.join(f'{a} mm² on {l}' for l, a in at['overlap_mm2'].items())}. "
               if at["overlap_mm2"] else "")
            + "Whether that matters depends on what the isolation is for, which the board file does not say."),
        metric_name="copper between two separated circuits", metric_value=at["gap_mm"], metric_unit="mm", threshold=None,
        severity=1.0 if worth and sure else 0.2, confidence=0.9 if sure else 0.5, nets=at["nets"], refs=k["parts"][:3], layers=[at["layer"]], shapes=shapes,
        fix="Must these circuits stay isolated? " + (f"{hint} " if (hint := joining_words(k)) else "") + "If they must, check this distance and the rest of the gap against the spacing your standard asks for. "
            "Until you answer, the tool adds no copper, via or capacitor across or near the gap.",
        fix_kind="flag", aggressor=1.0, subject=_some(k["parts"]),
        extra={"ask": "isolation", "barrier": {"parts": k["parts"], "kinds": k["kinds"], "sides": k["sides"], "nets": at["nets"], "gap_mm": at["gap_mm"],
                                               "pad_gap_mm": k["pad_gap_mm"], "pad_part": k["pad_part"], "layer": at["layer"], "at": at["at"],
                                               "by_layer": at["by_layer"], "overlap_mm2": at["overlap_mm2"], "worth": worth, "sure": sure,
                                               "across": k.get("across", []), "at_part": at["at_part"], "elsewhere": there, "may_join": [x["ref"] for x in contacts], "hint": joining_words(k)}},
        assumptions=["only copper on the same layer is compared; the distance over the board's surface around an edge or slot is not worked out",
                     f"main list if the distance is under {WORTH_SHARE:.0%} of the distance between the part's own pads (own choice)",
                     "protective earth is not compared"],
    )]


# ---- what must not be added ----------------------------------------------------------------------------


def _by_domain(ctx) -> list[dict]:
    if ctx._iso_copper is None:
        ctx._iso_copper = [_whole(ctx, d) for d in ctx.isolation.domains]
    return ctx._iso_copper


def round_others(ctx, others: list[int], keep: float):
    """The copper of the circuits ``others`` on all layers, seen from above, and ``keep`` around it."""
    nets = frozenset(n for i in others for n in ctx.isolation.domains[i])

    def make():
        shapes = [_solid(g, keep) for gs in _copper(ctx, nets).values() for g, _ in gs]
        # most traces, vias and pads lie within a pour, seen from above, and add nothing
        area, tree, idle = shapely.area(shapes), STRtree(shapes), np.zeros(len(shapes), dtype=bool)
        for k in np.flatnonzero(area >= 20).tolist():
            inside = tree.query(shapes[k], predicate="covers")
            idle[inside[area[inside] < area[k]]] = True
        return unary_union([g for g, out in zip(shapes, idle) if not out]).buffer(keep, quad_segs=8)
    return kept(ctx.board, ("round", nets, keep), make)


def _solid(g, keep: float):
    """``g`` without the holes that close anyway when it grows by ``keep``."""
    if not len(g.interiors):
        return g
    x0, y0, x1, y1 = shapely.bounds(shapely.get_rings(g)[1:]).T
    return Polygon(g.exterior, [r for r, small in zip(g.interiors, np.minimum(x1 - x0, y1 - y0) <= 1.9 * keep) if not small])


def smallest_gap(ctx) -> float:
    """The smallest distance between copper of two circuits on one layer, as the board is now."""
    if ctx._iso_gap is None:
        cu = [{l: [g for g, _ in gs] for l, gs in _copper(ctx, d).items() if gs} for d in ctx.isolation.domains]
        ctx._iso_gap = min((float(_pairs(cu[i][l], cu[j][l])[2].min()) for i in range(len(cu)) for j in range(i) for l in cu[i] if l in cu[j]), default=0.0)
    return ctx._iso_gap


_EVERYWHERE = box(-1e5, -1e5, 1e5, 1e5)


def wall(ctx, net: str, keep: float | None = None):
    """Where no copper of ``net`` may be added: within ``keep`` of another circuit (seen from above, on any layer) or under a
    part that straddles two of them. Without ``keep``: as far as the isolating part's own pads are apart, and never less than
    the smallest gap there is now. Everywhere, for a net whose circuit is unknown or has no recognised ground: when unsure,
    withhold. Empty without isolation."""
    iso = ctx.isolation
    if iso.status == "none":
        return Polygon()
    mine = iso.domain_of(net)
    if mine is None or not iso.domains[mine] & ctx.ground_nets:
        return _EVERYWHERE
    if keep is None:
        keep = max([smallest_gap(ctx)] + [min(k["pad_gap_mm"], KEEP_MM) for k in getattr(iso, "known", ()) if any(mine in g for g in k["domains"])])
    if (mine, keep) not in ctx._barriers:
        away = [i for i, d in enumerate(iso.domains) if i != mine and _copper(ctx, d)]
        zone = [round_others(ctx, away, keep)] if away else []
        under = {s.ref for s in iso.straddlers}
        zone += [box(*fp.bbox) for fp in ctx.board.footprints if fp.ref in under and fp.bbox and len(fp.pads) > 2]
        ctx._barriers[mine, keep] = unary_union(zone) if zone else Polygon()
    return ctx._barriers[mine, keep]


def rings(ctx, net: str):
    """The clearance kept around the high-voltage nets other than ``net``, on every layer: as far as the nearest pour of
    another net stays away from them today. A through via must not land in it, even where its own layer has copper."""
    if (made := getattr(ctx, "_rings", None)) is None:
        made = ctx._rings = {}
        high, pours = high_voltage(ctx), defaultdict(list)
        for z in ctx.board.zones:
            if z.net and not z.keepout:
                for l, polys in z.fills.items():
                    pours[l] += [(g, z.net) for g in polys]
        by_net: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
        for l, gs in _copper(ctx, set(high)).items():
            for g, n in gs:
                by_net[n][l].append(g)
        for n, layers in by_net.items():
            whole = {l: unary_union(gs) for l, gs in layers.items()}
            gap = min((g.distance(whole[l]) for l in whole for g, other in pours[l] if other != n), default=0.0)
            if gap > 0:
                made[n] = unary_union(list(whole.values())).buffer(min(gap, KEEP_MM) - 1e-3, quad_segs=8)
    return unary_union([g for n, g in made.items() if n != net])


def keep_out(ctx, net: str):
    """Where no automatic fix adds copper of ``net``: near another circuit, or in the clearance of a high-voltage net."""
    if net not in (made := ctx.__dict__.setdefault("_keep_out", {})):
        made[net] = unary_union([wall(ctx, net, KEEP_MM), rings(ctx, net), _other_side(ctx, net)])
    return made[net]


# a ground called so belongs to one side of an isolation, also where no known isolating part was recognised
_SIDE = re.compile(r"(?:^|[^A-Za-z0-9])(?:SEC|SECONDARY|PRI|PRIMARY|ISO|ISOLATED)(?:$|[^A-Za-z])", re.I)


def _other_side(ctx, net: str):
    """KEEP_MM around the copper of the other side, where only the name of a ground tells that there is one (GND_SEC): the nets
    behind a single part, such as a supply module, that no other part joins to this side. When unsure, withhold."""
    named = sorted(n for n in ctx.ground_nets if _SIDE.search(ctx.name(n)))
    if ctx.isolation.status != "none" or not named:
        return Polygon()
    if (sides := ctx.__dict__.get("_named_sides")) is None:
        sides = ctx.__dict__["_named_sides"] = _named_sides(ctx, named)
    away = set().union(*[far for far in sides if net not in far]) if sides else set()
    return unary_union([g for gs in _copper(ctx, away).values() for g, _ in gs]).buffer(KEEP_MM, quad_segs=8) if away else Polygon()


def _named_sides(ctx, named: list[str]) -> list[set[str]]:
    """The groups of nets that hang on each of these grounds through one part only."""
    links = []
    for fp in ctx.board.footprints:
        nets = sorted({p.net for p in fp.pads if p.net in ctx.roles})
        if len(nets) > 1 and not is_connector(fp) and part_kind(fp) != "C":
            links.append((fp, nets))
    out: list[set[str]] = []
    for ground in named:
        for one, nets in links:
            if ground not in nets or len(nets) < 3:
                continue
            seen, todo = {ground}, [ground]
            by_net = defaultdict(list)
            for fp, ns in links:
                if fp is not one:
                    for n in ns:
                        by_net[n].append(ns)
            while todo:
                for ns in by_net[todo.pop()]:
                    todo += [n for n in ns if n not in seen]
                    seen.update(ns)
            # one net alone is a pin of that part; a side of its own has a supply and its return
            far = {n for n in nets if n not in seen}
            grown = set(far)
            todo = list(far)
            while todo:
                for ns in by_net[todo.pop()]:
                    todo += [n for n in ns if n not in grown]
                    grown.update(ns)
            other = [n for n in far if ctx.role(n) in ("power", "ground") or len(by_net[n]) > 1]
            if len(other) > 1:
                out.append(grown)
    return out


def into_gap(ctx, net: str, new, old) -> bool:
    """Would moved copper of ``net`` go into the gap: inside the wall, and closer to the other circuit than it was? ``old`` is the
    copper it replaces."""
    if new.is_empty:
        return False
    ring = rings(ctx, net)
    if ring.intersects(new) and ring.intersection(new).area > ring.intersection(old).area + 1e-3:
        return True
    w = wall(ctx, net)
    if w.is_empty or not w.intersects(new):
        return False
    mine = ctx.isolation.domain_of(net)
    if mine is None or not ctx.isolation.domains[mine] & ctx.ground_nets or old.is_empty:
        return True
    away = [g for i, d in enumerate(_by_domain(ctx)) if i != mine for g in d.values()]
    dist = lambda x: min((g.distance(x) for g in away), default=math.inf)  # noqa: E731
    under = {s.ref for s in ctx.isolation.straddlers}
    boxes = [box(*fp.bbox) for fp in ctx.board.footprints if fp.ref in under and fp.bbox and len(fp.pads) > 2]
    return dist(new) < dist(old) - 1e-3 or any(b.intersects(new) and not b.intersects(old) for b in boxes)


def one_side(ctx, net: str, returns) -> bool:
    """May a capacitor join ``net`` to one of ``returns``? Yes if all of them lie in the same circuit as ``net``."""
    iso, returns = ctx.isolation, set(returns)
    if iso.status == "none":
        return True
    mine = iso.domain_of(net)
    return mine is not None and bool(returns) and all(n in iso.domains[mine] for n in returns)


def high_voltage(ctx) -> dict[str, str]:
    """{net: why it may carry a high voltage}. Hints only: a winding of a transformer that separates two circuits, a voltage or
    a word in the name, a capacitor rated for it."""
    if (known := getattr(ctx, "_high_voltage", None)) is not None:
        return known
    out: dict[str, str] = {}
    wound = {s.ref for s in ctx.isolation.straddlers if s.kind == "transformer"}
    for fp in ctx.board.footprints:
        nets = {p.net for p in fp.pads if p.net} - ctx.ground_nets
        rated = max((float(v) for v in _VOLTS.findall(fp.value)), default=0.0) if part_kind(fp) == "C" else 0.0
        for n in nets:
            if fp.ref in wound:
                out.setdefault(n, f"a winding of {fp.ref}")
            elif rated >= HIGH_RATED_V:
                out.setdefault(n, f"{fp.ref} on it is rated {rated:.0f} V")
    for n in sorted({p.net for p in ctx.board.pads if p.net} - ctx.ground_nets):
        short = n.rsplit("/", 1)[-1]
        if not short.startswith("Net-(") and (_HIGH_NAME.search(short) or any(float(v) >= HIGH_V for v in _VOLTS.findall(short))):
            out.setdefault(n, "its name")
    ctx._high_voltage = out
    return out


def keeps_void(ctx, net: str, pieces: dict) -> str:
    """Why an opening in a plane under ``net`` is to stay open, or "". ``pieces``: {layer: [lines]}, the stretches of the trace
    that lie over it. It stays if it is the clearance around a high-voltage net, or part of the gap between two circuits."""
    lines = [g for gs in pieces.values() for g in gs]
    if not lines:
        return ""
    here = unary_union(lines)
    if ctx.isolation.status != "none":
        near = [i for i, d in enumerate(_by_domain(ctx)) if any(g.distance(here) < KEEP_MM for g in d.values())]
        if len(near) > 1:
            return "the opening is part of the gap between circuits that may be isolated"
    high = high_voltage(ctx)
    if net in high:
        return f"the opening may be the clearance around {ctx.name(net)}, a net that may carry a high voltage ({high[net]})"
    planes = {r for l in pieces for r in ctx.reference_planes(l)}
    for l, gs in _copper(ctx, set(high)).items():
        for g, n in gs:
            if l in planes and g.distance(here) < 1.0:
                return f"the opening may be the clearance around {ctx.name(n)}, a net that may carry a high voltage ({high[n]})"
    return ""


def withhold(ctx, findings: list, plans: dict) -> set[str]:
    """Drop automatic fixes that would work across or near a gap. Returns the ids of the findings affected, those that name nets
    of two circuits included."""
    from shapely.geometry import LineString

    iso, held = ctx.isolation, set()
    for f in findings:
        nets, spots = set(f.nets), []
        plan = plans.get(f.id)
        if plan is not None:
            nets |= {v.net for v in plan.vias} | {t.net for t in plan.tracks}
            spots = [(v.net, Point(v.at).buffer(v.size / 2 - 1e-3)) for v in plan.vias] + [(t.net, LineString([t.start, t.end]).buffer(t.width / 2 - 1e-3)) for t in plan.tracks]
        if iso.crosses(nets) or any(keep_out(ctx, n).intersects(g) for n, g in spots):
            held.add(f.id)
            plans.pop(f.id, None)
    return held
