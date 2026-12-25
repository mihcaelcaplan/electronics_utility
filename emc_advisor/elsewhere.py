"""Where else on this board is it the same? A reviewer who finds a fault at three resistors tends to miss the fourth, and one tight gap hides
the next. What is alike can be read from the board, so it is not left to the reviewer's memory: two questions it may ask (``like:`` and
``close:``, see explore.py).

Nothing here says that anything is wrong: only that a part, a rail or a gap is in the same position as one that was called wrong."""

from __future__ import annotations

import re

import shapely
from shapely.ops import nearest_points

from . import barrier, isolation
from .board import not_fitted
from .quoting import q, ref

NEAR, MOST, HOPS = 3.0, 10, 2  # mm; rows of each kind; through how many transistors, diodes, coils and fuses a high voltage is followed
THROUGH = {"Q", "D", "L", "T", "F", "FB", "BR", "DB", "RV", "SH"}
HV = re.compile(r"(?:^|[^a-z])hv[a-z]?\d*(?:$|[^a-z0-9])", re.I)  # HV, HVP1, HVN_IN
ARRESTER = re.compile(r"\bMOV|\b\d{2}D[2-9]\d1|\bS\d\dK[1-9]\d\d\b|\bB72\d{3}S\d", re.I)  # by its value: its reference may be anything
EARTH = re.compile(r"(?:^|[^a-z])(?:earth|chassis|pe|shield)(?:$|[^a-z])", re.I)


# ---- parts in the same position ------------------------------------------------------------------


def _chips(ex, net: str, but: str) -> set[str]:
    """The parts with three pads or more on this net."""
    return {p.footprint for p in ex.facts.pads[net] if p.footprint != but and p.footprint in ex.parts and len(ex.parts[p.footprint].pads) > 2}


def _series(ex, fp) -> set[str] | None:
    """The chips at both ends of a small part that lies in a line, or None: an end on a supply or ground, or on nothing."""
    nets = {p.net for p in fp.pads if p.net}
    if len(fp.pads) != 2 or len(nets) != 2 or any(n in ex.grounds() or ex.ctx.role(n) in ("power", "ground") for n in nets):
        return None
    ends = [_chips(ex, n, fp.ref) for n in nets]
    return set.union(*ends) if all(ends) else None


def alike(ex, r: str) -> list[str]:
    """Parts in the same position as this one: another part in series with a line of the same chip, or another copy of the same chip,
    transistor, coil or socket."""
    fp = ex.parts[r]
    if not_fitted(fp):
        return []
    if len(fp.pads) == 2 and ex.kind(fp) in ("R", "FB", "L"):
        ends = _series(ex, fp)
        if not ends:
            return []
        return [o.ref for o in ex.board.footprints if o.ref != r and ex.kind(o) == ex.kind(fp) and not not_fitted(o) and (_series(ex, o) or set()) & ends]
    if ex.kind(fp) in ("R", "C", "FB") or len({p.net for p in fp.pads if p.net}) < 2 or not fp.value:
        return []
    return [o.ref for o in ex.board.footprints if o.ref != r and o.value == fp.value and o.lib_id == fp.lib_id and not not_fitted(o)]


def supplies(ex, r: str) -> list[tuple[str, float | None, str]]:
    """[(net, distance of its nearest capacitor or None, that capacitor)] for the supply nets of a chip, the worst first."""
    fp, out = ex.parts[r], []
    for n in dict.fromkeys(p.net for p in fp.pads if p.net and ex.ctx.role(p.net) == "power"):
        caps = [c for c in ex.caps(n) if c["pad"].net == n]
        best = min(((c["pad"].poly.distance(p.poly), c["fp"].ref) for c in caps for p in fp.pads if p.net == n), default=None)
        out.append((n, best[0] if best else None, best[1] if best else ""))
    return sorted(out, key=lambda x: -(x[1] if x[1] is not None else 1e9))


def like(ex, r: str) -> str:
    fp, got = ex.parts[r], alike(ex, r)
    out = []
    for o in got[:12]:
        x = ex.parts[o]
        nets = list(dict.fromkeys(p.net for p in x.pads if p.net))
        out.append(f"{ref(o)} {q(x.value)} at {x.at[0]:.1f},{x.at[1]:.1f}: " + ", ".join(map(q, nets[:4])) + (f" +{len(nets) - 4}" if len(nets) > 4 else ""))
    if len(got) > 12:
        out.append(f"+{len(got) - 12} more")
    said = f"{len(got)} in the same position:\n  " + "\n  ".join(out) if got else "no other part in the same position"
    if len(fp.pads) > 2 and (rows := supplies(ex, r)):
        said += "\n  its supplies: " + "; ".join(f"{q(n)} " + (f"nearest {ref(c)} {d:.1f} mm" if d is not None else "no capacitor") for n, d, c in rows[:10])
    return said


# ---- close copper ----------------------------------------------------------------------------------


def high(ex, hops: int = HOPS) -> set[str]:
    """Nets that seem to carry a high voltage: a guess from names, ratings and what they are joined to."""
    ctx, by = ex.ctx, {n: {p.footprint for p in pads} for n, pads in ex.facts.pads.items() if n and not n.startswith("unconnected-")}
    sides = isolation._mains(ctx)
    leaf = lambda n: n.rsplit("/", 1)[-1]  # noqa: E731
    hot = {n for n in by if n not in ex.grounds() and (abs(isolation.volts(n) or 0) >= barrier.HIGH_V or HV.search(leaf(n)) or isolation._MAINS.search(leaf(n)) and sides)}
    for fp in ex.board.footprints:
        if ex.kind(fp) == "C" and max((float(v) for v in barrier._VOLTS.findall(fp.value)), default=0) >= barrier.HIGH_RATED_V or ARRESTER.search(fp.value):
            hot |= {p.net for p in fp.pads if p.net in by and p.net not in ex.grounds()}
    low = {n for n in by if isolation.volts(n) is not None and abs(isolation.volts(n)) < barrier.HIGH_V}
    for _ in range(hops):
        more = {p.net for n in hot for x in by[n] if x in ex.parts and (ex.kind(ex.parts[x]) in THROUGH or ex.parts[x].prefix in THROUGH) and len(ex.parts[x].pads) <= 12 for p in ex.parts[x].pads}
        hot |= {n for n in more if n in by and n not in low and n not in ex.grounds()}
    return {n for n in hot if not EARTH.search(leaf(n))}


def pairs(ex, nets: set[str], within: float = NEAR) -> list[list[tuple]]:
    """[[(distance, net, other net, layer, x, y), ...]]: for each pair of nets its closest place on every layer, the closest pair first."""
    rows, seen = {}, set()
    every = [n for n in ex.facts.pads if n and not n.startswith("unconnected-")]
    for a in sorted(nets):
        for l, g in ex.copper(a).items():
            shapely.prepare(g)
            for n in every:
                if n == a or (k := frozenset((a, n, l))) in seen or l not in ex.copper(n):
                    continue
                seen.add(k)
                h = ex.copper(n)[l]
                if shapely.dwithin(g, h, within):
                    p, r = nearest_points(g, h)
                    rows.setdefault(frozenset((a, n)), []).append((p.distance(r), a, n, l, (p.x + r.x) / 2, (p.y + r.y) / 2))
    return sorted((sorted(v) for v in rows.values()), key=lambda v: v[0])


def _row(v: list[tuple]) -> str:
    d, a, n, l, x, y = v[0]
    also = [f"{e:.2f} mm on {ref(k)}" for e, _, _, k, _, _ in v[1:4] if e <= d + 0.3]
    return f"{q(a)} to {q(n)}: {d:.2f} mm on {ref(l)} at {x:.1f},{y:.1f}" + (f"; {', '.join(also)}" if also else "")


def close(ex, arg: str) -> str:
    if arg.strip().lower() == "high":
        nets = high(ex)
        if not nets:
            return "no net here seems to carry a high voltage, by names, ratings and what they are joined to; name the nets yourself"
    else:
        nets = {ex.net(x.strip()) for x in arg.split("|") if x.strip()}
    got = pairs(ex, nets)
    whole = lambda v: any(n in ex.grounds() or EARTH.search(n.rsplit("/", 1)[-1]) for n in v[0][1:3])  # noqa: E731
    out = []
    for title, kind in (("to a ground or the earth", True), ("to each other and to other nets", False)):
        those = [v for v in got if whole(v) == kind]
        if those:
            out += [f"{title}:", *("  " + _row(v) for v in those[:MOST]), *([f"  +{len(those) - MOST} more pairs within {NEAR:g} mm"] if len(those) > MOST else [])]
    return "\n  ".join(out) or f"nothing within {NEAR:g} mm of them"


# ---- what a finished review leaves out ----------------------------------------------------------------
