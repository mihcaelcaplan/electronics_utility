"""Is every pin joined to its net, and does copper of two nets touch or nearly touch?

KiCad's design rule check answers both, if it is run and read. Graders of the blind rounds and of the AI review's findings met boards where it was
not: a chip whose supply pin hangs on nothing, a capacitor island beside its ground, 0.05 mm between 12 V and a gate. Nothing else on such a
board matters as much, so these come first in the list.

What is not said, because it would be noise or wrong:
* on a board that is not routed, or only in part (``unfinished.py``): that warning says it once for all nets;
* pads of one number on one part are one pin: the part joins them (a push button, the shell of a connector);
* test points, mounting holes and parts that are not fitted: they are named only beside another gap;
* copper of a net against a *pour* that reaches into it: the pour was filled before the copper was laid. That is a warning to fill the zones again;
* pads of one footprint against each other, and parts that join nets on purpose.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

import shapely
from shapely.ops import nearest_points

from . import unfinished
from .board import Board, net_bridges, not_fitted, via_layers
from .coppers import kept
from .findings import Context, Finding, Shape, r3
from .open_ends import GRAZE_MM, _joined

TOUCH_MM = 0.001  # as in open_ends.py: coordinates in a file are rounded
TIGHT_MM = 0.075  # own choice: 3 mil. Low-cost fabs ask for 0.09 to 0.13 mm; what is drawn closer than this by hand is hardly ever meant
OWN_RULE = 12  # own choice: at more places than this the board is drawn to such a gap; that is a question to the fab and no slip
SHOWN = 6
LARGE_PAD_MM2 = 5.0  # own choice: a pad under a part from this size on is there for heat; the smaller ones under sensors and memories may stay open
_PAD_UNDER = re.compile(r"^(?:EP|EPAD|E-?PAD|PAD|TAB|THERMAL(?:_?PAD)?|EXP(?:OSED)?(?:_?PAD)?|PWP|POWERPAD)$", re.I)


def _by_net(board: Board) -> dict[str, list[tuple]]:
    """{net: its copper} in the form ``open_ends._joined`` reads, made in one pass over the board."""
    out, seen = defaultdict(list), Counter()

    def add(net, kind, thing, layers, shape) -> None:
        out[net].append(((kind, id(thing)), frozenset(layers), shape, []))

    for t in board.tracks:
        add(t.net, "track", t, [t.layer], t.line.buffer(t.width / 2))
    for v in board.vias:
        add(v.net, "via", v, via_layers(board, v), shapely.Point(v.at).buffer(v.size / 2))
    for p in board.pads:
        if not p.poly.is_empty:  # a hair larger: a pour that is filled up to the edge of a pad is joined to it, as KiCad has it, though they share no area
            add(p.net, "pad", p, p.layers, p.poly.buffer(GRAZE_MM + TOUCH_MM, join_style="mitre"))
    for z in board.zones:
        for layer, pieces in z.fills.items() if not z.keepout else ():
            out[z.net] += [(None, frozenset([layer]), g, []) for g in pieces if g is not None and not g.is_empty]
    return out


def _by_the_way(fp) -> bool:
    return fp is None or not_fitted(fp) or fp.prefix in ("TP", "H", "MH", "FID") or bool(re.search(r"mounting_?hole|test_?point", fp.lib_id, re.I))


def missing(board: Board) -> dict[str, list[list]]:
    """{net: groups of its pads that no copper joins, the largest first}, for nets that join two parts or more."""
    return kept(board, ("missing joins",), lambda: _missing(board))


def _missing(board: Board) -> dict[str, list[list]]:
    copper, parts, out = _by_net(board), {f.ref: f for f in board.footprints}, {}
    empty = {z.net for z in board.zones if not z.keepout and not z.graphic and not any(z.fills.values())}  # a warning of its own says so
    pads = defaultdict(list)
    for p in board.pads:
        if p.net and not p.net.startswith("unconnected-") and not p.poly.is_empty:
            pads[p.net].append(p)
    for net, ps in pads.items():
        if net in empty or len({p.footprint for p in ps}) < 2:
            continue
        at = _joined(copper[net], False)
        up = {k: k for k in at.values()}

        def top(k):
            while up[k] != k:
                k = up[k]
            return k

        pins = defaultdict(list)
        for p in ps:
            pins[p.footprint, p.number].append(at["pad", id(p)])
        for ks in pins.values():
            for k in ks[1:]:
                up[top(k)] = top(ks[0])
        groups = defaultdict(list)
        for p in ps:
            groups[top(at["pad", id(p)])].append(p)
        if len(groups) < 2:
            continue
        rows = sorted(groups.values(), key=lambda g: -len(g))  # equal ones stay in the order of the file: neither names nor places decide
        if sum(any(not _by_the_way(parts.get(p.footprint)) for p in g) for g in rows) > 1:
            out[net] = rows
    return out


def _pins(ps: list, n: int = 3) -> str:
    names = list(dict.fromkeys(f"{p.footprint}.{p.number}" + (f" ({p.pinfunction})" if p.pinfunction and p.pinfunction != p.number else "") for p in ps))
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


def _bare_pads(ctx: Context) -> list:
    """Large pads under a chip, or cooling tabs, that have no net although other pins of the part have one: they carry its heat and often its ground."""
    out = []
    for fp in ctx.board.footprints:
        if fp.prefix not in ("U", "IC", "Q", "VR", "REG", "M") or not_fitted(fp) or len({p.net for p in fp.pads if p.net and not p.net.startswith("unconnected-")}) < 2:
            continue
        sizes = sorted(p.poly.area for p in fp.pads)
        largest = max(fp.pads, key=lambda p: p.poly.area)
        named = [p for p in fp.pads if p.kind == "smd" and (_PAD_UNDER.match(p.pinfunction or "") or p.number.upper() in ("EP", "EPAD", "TAB", "PAD"))]
        those = named or [largest] * (len(sizes) > 3 and largest.kind == "smd" and largest.poly.area >= 2 * sizes[len(sizes) // 2])  # the tab of a SOT-223
        if those and max(p.poly.area for p in those) >= LARGE_PAD_MM2 and all(not p.net or p.net.startswith("unconnected-") for p in those):
            out.append(max(those, key=lambda p: p.poly.area))
    return out


def _spot(p, text: str = "") -> Shape:
    return Shape("circle", None, [r3(p.center[0]), r3(p.center[1])], "problem", width=r3(max(0.6, math.sqrt(p.poly.area / math.pi))), text=text)


def waits(board: Board) -> str:
    """Why this board is not asked for missing connections, or "": it is still being routed, and that is said once for all of them."""
    u = unfinished.look(board)
    if u.nets and len(u.open) > unfinished.MOST_OPEN * u.nets:  # also on a board with very few nets
        return "the board is not routed"
    return "part of the nets are not connected" if u.nets >= unfinished.FEWEST_NETS and len(u.open) >= unfinished.SOME_OPEN * u.nets else ""


def check_open_net(ctx: Context) -> list[Finding]:
    """Pins that no copper joins to their net, all in one finding; and cooling pads without a net."""
    board, u, out = ctx.board, unfinished.look(ctx.board), _bare(ctx)  # a pad without a net is a matter of the schematic, routed or not
    if waits(board):
        return out
    parts, away, rows = {f.ref: f for f in board.footprints}, set(u.outside), []
    for net, groups in missing(board).items():
        fed = [bool(net not in ctx.ground_nets and _feeders(g)) for g in groups]
        if sum(fed) > 1:
            out.append(_two_rails(ctx, net, [g for g, f in zip(groups, fed) if f]))
            groups = [[p for g, f in zip(groups, fed) if f for p in g]] + [g for g, f in zip(groups, fed) if not f]  # what no source reaches is still open
        for g in groups[1:]:
            real = [p for p in g if p.footprint not in away and not _by_the_way(parts.get(p.footprint))]
            if real:
                rest = [p for o in groups if o is not g for p in o if p.footprint not in away]
                if not rest:  # it waits for a part that has no place yet
                    continue
                a, b = min(((p, r) for p in real for r in rest), key=lambda x: x[0].poly.distance(x[1].poly))
                supply = net in ctx.return_nets
                rows.append((not supply, -len(real), net, real, a, b))
    rows.sort(key=lambda r: r[:2] + (round(-r[4].poly.distance(r[5].poly), 2),))
    if rows:
        shapes = []
        for _, _, net, real, a, b in rows:
            shapes += [_spot(p) for p in real[:8]]
            p, r = nearest_points(a.poly, b.poly)
            shapes.append(Shape("line", None, [[r3(p.x), r3(p.y)], [r3(r.x), r3(r.y)]], "measure", 0.15, f"{p.distance(r):.1f} mm"))
        say = [f"{_pins(real)} {'is' if len({(p.footprint, p.number) for p in real}) == 1 else 'are'} not joined to the rest of {ctx.name(net)}; the nearest pad of it is {b.footprint}.{b.number}, {a.poly.distance(b.poly):.1f} mm away" for _, _, net, real, a, b in rows]
        nets = list(dict.fromkeys(r[2] for r in rows))
        first = rows[0]
        title = f"{_pins(first[3], 2)} {'has' if len({(p.footprint, p.number) for p in first[3]}) == 1 else 'have'} no copper to the rest of {ctx.name(first[2])}"
        if len(rows) > 1:
            title += f", and {len(rows) - 1} more connection{'s are' if len(rows) > 2 else ' is'} missing"
        out.append(Finding(
            check="open_net", key="#open", title=title,
            explanation="These pins belong to a net and no copper joins them to the rest of it: " + "; ".join(say[:SHOWN]) + (f"; and {len(say) - SHOWN} more" if len(say) > SHOWN else "") + ". On the finished board they are open.",
            metric_name="missing connection" + "s" * (len(rows) > 1), metric_value=float(len(rows)), metric_unit="", threshold=0.0, severity=1.0, confidence=1.0,
            nets=nets, refs=list(dict.fromkeys(p.footprint for r in rows for p in r[3]))[:12], shapes=shapes,
            fix=("Route " + ("this connection" if len(rows) == 1 else "these connections") + ", or fill the zones again if a pour should reach there. If one is open on purpose, take the net off that pin in the schematic. "
                 "Then run KiCad's design rule check: it lists every connection that is still missing."),
            aggressor=1.0, subject=_pins(first[3], 1),
            assumptions=["pads of one number on one part count as joined by the part"]))
    return out


def _feeders(pads: list) -> list[str]:
    """The parts that put a supply on one of these pads, by the type of the pin in the schematic."""
    return sorted({p.footprint for p in pads if p.pintype == "power_out"})


def _two_rails(ctx: Context, net: str, groups: list[list]) -> Finding:
    """One name, and a source of its own on each piece: nothing is open, and joining them would tie two regulators together."""
    name, fed = ctx.name(net), [_feeders(g) for g in groups]
    return Finding(
        check="open_net", key=f"#rails:{net}", title=f"{name} is {len(groups)} separate supplies with one name",
        explanation=f"No copper joins the pieces of {name}, and each has a source of its own: {'; '.join(', '.join(f) for f in fed)}. Every part on them is fed. But KiCad reports the gap as a missing connection, and a trace drawn to close it would tie the sources' outputs together.",
        metric_name="supplies with one name", metric_value=float(len(groups)), metric_unit="", threshold=1.0, severity=0.3, confidence=0.8, nets=[net], refs=[r for f in fed for r in f][:12],
        shapes=[_spot(p) for g in groups for p in g if p.pintype == "power_out"],
        fix="Give each supply a name of its own in the schematic. Do not join them on the board.", fix_kind="flag", aggressor=0.3, subject=name, extra={"two_rails": True})


def _bare(ctx: Context) -> list[Finding]:
    pads, parts = _bare_pads(ctx), {f.ref: f for f in ctx.board.footprints}
    if not pads:
        return []
    names = [f"{p.footprint}.{p.number} ({parts[p.footprint].value or 'no value'}, {p.poly.area:.1f} mm²)" for p in pads]
    one, value = len(pads) == 1, parts[pads[0].footprint].value or "the part"
    return [Finding(
        check="open_net", key="#pad", title=(f"The large pad {pads[0].footprint}.{pads[0].number} of {value} has no net" if one else f"The large pads of {len(pads)} parts have no net: {', '.join(p.footprint for p in pads[:4])}" + (f" and {len(pads) - 4} more" if len(pads) > 4 else "")),
        explanation=(", ".join(names[:SHOWN]) + (f" and {len(names) - SHOWN} more" if len(names) > SHOWN else "") + f": {'this pad belongs' if one else 'these pads belong'} to no net, while the other pins of the part do. "
                     "Such a pad carries the heat away, and on most parts it is also the ground, the output or the drain."),
        metric_name="large pad" + "s" * (len(pads) > 1) + " without a net", metric_value=float(len(pads)), metric_unit="", threshold=0.0, severity=0.8, confidence=0.7, refs=[p.footprint for p in pads][:12], shapes=[_spot(p) for p in pads],
        fix="Look up in the datasheet whether the part has this pad and what it must be joined to. If it has one, give it that net in the schematic and join it to a pour, with vias beside or in the pad where the pour is on another layer. "
            "If it has none, the footprint is meant for another version of the part: choose the one the datasheet draws.",
        aggressor=0.8, subject=f"{pads[0].footprint}.{pads[0].number}", assumptions=["what the pad must be joined to stands in the datasheet, not in the board file", f"looked at: pads from {LARGE_PAD_MM2:g} mm²"],
        extra={"bare_pad": True})]


def _close(board: Board) -> tuple[list[tuple], int]:
    """([(distance, layer, x, y, net, what, net, what)], how many pieces of copper a pour of another net reaches into)."""
    parts = {f.ref: f for f in board.footprints}
    tied = {frozenset(p) for b in net_bridges(board) if b.kind == "net_tie" for i, a in enumerate(b.nets) for c in b.nets[i + 1:] for p in [(a, c)]}
    by = defaultdict(list)
    for t in board.tracks:
        by[t.layer].append((t.net, t.line.buffer(t.width / 2), "a trace", None))
    for v in board.vias:
        for l in via_layers(board, v):
            by[l].append((v.net, shapely.Point(v.at).buffer(v.size / 2), "a via", None))
    for p in board.pads:
        for l in p.layers:
            by[l].append((p.net, p.poly, f"{p.footprint}.{p.number}", p.footprint))
    for z in board.zones:
        for l, ps in z.fills.items() if not z.keepout else ():
            by[l] += [(z.net, g, "", None) for g in ps if g is not None and not g.is_empty]
    rows, reached = [], set()
    for l in board.copper_layers:
        xs = [x for x in by[l] if x[0] and not x[1].is_empty]
        small = [i for i, x in enumerate(xs) if x[2]]
        if not small:
            continue
        shapes = [x[1] for x in xs]
        for k, j in zip(*shapely.STRtree(shapes).query([shapes[i] for i in small], predicate="dwithin", distance=TIGHT_MM - 1e-4)):
            i, j = small[k], int(j)
            a, b = xs[i], xs[j]
            if a[0] == b[0] or b[2] and j <= i or a[3] and a[3] == b[3] or frozenset((a[0], b[0])) in tied:
                continue
            if any(x[3] and x[0].startswith("unconnected-") and parts[x[3]].net_tie for x in (a, b) if x[3] in parts):
                continue
            p, r = nearest_points(a[1], b[1])
            d = p.distance(r)
            if not b[2] and d <= TOUCH_MM:
                reached.add((l, i))
            else:
                rows.append((round(d, 3), l, round((p.x + r.x) / 2, 2), round((p.y + r.y) / 2, 2), a[0], a[2], b[0], b[2] or "its pour"))
    return sorted(rows), len(reached)


def close(board: Board) -> tuple[list[tuple], int]:
    return kept(board, ("close copper",), lambda: _close(board))


def _sorted_touches(rows: list[tuple]) -> tuple[list[tuple], list[tuple]]:
    """(shorts, copper that ends on a pad the schematic joins to nothing). A trace drawn to such a pad joins one net to a pin without a name:
    that is mostly what was meant, and no short. Where two nets meet on the pad, they are shorted through it."""
    free = lambda n: n.startswith("unconnected-")  # noqa: E731
    reach = defaultdict(set)
    for _, _, _, _, a, _, b, _ in rows:
        for x, y in ((a, b), (b, a)):
            if free(x) and not free(y):
                reach[x].add(y)
    shorts, nameless = [], []
    for r in rows:
        a, b = r[4], r[6]
        if free(a) and free(b):
            continue  # KiCad gives each pad of one unused pin a net of its own
        (nameless if any(free(x) and len(reach[x]) == 1 for x in (a, b)) else shorts).append(r)
    return shorts, nameless


def _on_nameless(ctx: Context, rows: list[tuple]) -> list[Finding]:
    at = {}
    for _, l, x, y, a, wa, b, wb in rows:
        pad, net = (wa, b) if a.startswith("unconnected-") else (wb, a)
        at.setdefault((pad if pad[:2] != "a " else "a pad", net), (l, x, y))
    if not at:
        return []
    say = [f"{ctx.name(n)} reaches {p} on {l} at ({x:.1f}, {y:.1f})" for (p, n), (l, x, y) in at.items()]
    (pad, net), n = next(iter(at)), len(at)
    return [Finding(
        check="spacing", key="#nameless", title=f"{ctx.name(net)} is drawn to {pad}, which has no net in the schematic" + (f", and {n - 1} more" if n > 1 else ""),
        explanation="; ".join(say[:SHOWN]) + (f"; and {n - SHOWN} more" if n > SHOWN else "") + ". On the finished board they are joined. If that is meant, only the schematic does not know it, and KiCad reports a short; if not, the trace is in the wrong place.",
        metric_name="pad" + "s" * (n > 1) + " without a net with a trace on it", metric_value=float(n), metric_unit="", threshold=0.0, severity=0.4, confidence=0.9, nets=list(dict.fromkeys(k[1] for k in at))[:12],
        refs=list(dict.fromkeys(k[0].partition(".")[0] for k in at if k[0] != "a pad"))[:12], layers=list(dict.fromkeys(v[0] for v in at.values())),
        shapes=[Shape("circle", l, [r3(x), r3(y)], "problem", width=0.5) for l, x, y in list(at.values())[:40]],
        fix="If the joint is meant, join the pin to that net in the schematic and update the board. If not, move the trace.", fix_kind="flag", aggressor=0.4, subject=pad, extra={"nameless": True})]


DRAWN = "nets joined by a shape drawn without a net"


def _by_drawing(ctx: Context) -> list[Finding]:
    """A line, arc or area drawn on a copper layer has no net, but it is copper: what it touches is joined on the finished board. Pours keep clear
    of it when they are filled, and a shape in a part (an aerial, a net tie) is meant."""
    board, groups = ctx.board, []
    shapes = [p for p in board.drawn if not p.footprint and p.pintype != "text"]
    for l in dict.fromkeys(p.layers[0] for p in shapes):
        mine = [p.poly for p in shapes if p.layers[0] == l]
        xs = [(t.net, t.line.buffer(t.width / 2)) for t in board.tracks if t.layer == l] + [(v.net, shapely.Point(v.at).buffer(v.size / 2)) for v in board.vias if l in via_layers(board, v)]
        xs += [(p.net, p.poly) for p in board.pads if l in p.layers]
        xs = [x for x in xs if x[0]]
        tree = shapely.STRtree([g for _, g in xs]) if xs else None
        for whole in shapely.get_parts(shapely.union_all([g.buffer(TOUCH_MM) for g in mine])) if tree else ():  # lines that meet are one piece of copper
            at: dict = {}
            for j in tree.query(whole, predicate="intersects"):
                p = whole.intersection(xs[j][1]).representative_point()
                at.setdefault(xs[j][0], (l, round(p.x, 2), round(p.y, 2)))
            if len(at) > 1:
                groups.append(at)
    if not groups:
        return []
    say = [f"on {next(iter(at.values()))[0]} it touches " + ", ".join(f"{ctx.name(n)} at ({x:.1f}, {y:.1f})" for n, (_, x, y) in list(at.items())[:SHOWN]) + (f" and {len(at) - SHOWN} more nets" if len(at) > SHOWN else "") for at in groups]
    nets, layers = list(dict.fromkeys(n for at in groups for n in at)), list(dict.fromkeys(v[0] for at in groups for v in at.values()))
    return [Finding(
        check="spacing", key="#drawn", title=f"A shape drawn on {layers[0]} without a net joins {len(nets)} nets",
        explanation="A line, arc or area drawn on a copper layer becomes copper: " + "; ".join(say[:3]) + ". On the finished board these nets are shorted.",
        metric_name=DRAWN, metric_value=float(len(nets)), metric_unit="", threshold=0.0, severity=1.0, confidence=0.95, nets=nets[:12], layers=layers,
        shapes=[Shape("circle", l, [r3(x), r3(y)], "problem", width=0.5) for at in groups for l, x, y in list(at.values())[:40]],
        fix="If the shape was only a help for drawing, delete it or put it on a drawing layer such as User.Drawings.", fix_kind="flag", aggressor=1.0, subject=f"shape on {layers[0]}", extra={"drawn": True})]


def check_spacing(ctx: Context) -> list[Finding]:
    """Copper of two nets that touches, and copper too close for a fab to make apart."""
    if waits(ctx.board) == "the board is not routed":
        return []
    rows, stale = close(ctx.board)
    touching, nameless = _sorted_touches([r for r in rows if r[0] <= TOUCH_MM])
    out = _by_drawing(ctx) + _on_nameless(ctx, nameless)
    for key, those in (("#touch", touching), ("#tight", [r for r in rows if r[0] > TOUCH_MM and not (stale and r[7] == "its pour")])):
        best: dict = {}
        for r in those:  # one row for two nets at one place, whatever number of layers and pieces
            if not any(math.dist(r[2:4], o[2:4]) < 1.0 for o in best.get(frozenset((r[4], r[6])), [])):
                best.setdefault(frozenset((r[4], r[6])), []).append(r)
        spots = sorted(r for v in best.values() for r in v)
        if not spots:
            continue
        name = lambda n, what: f"{ctx.name(n)}" + (f" ({what})" if what[:2] != "a " and what != "its pour" else "")  # noqa: E731
        say = [f"{name(a, x)} and {name(b, y)} {'touch' if d <= TOUCH_MM else f'are {d:.3f} mm apart'} on {l} at ({px:.1f}, {py:.1f})" for d, l, px, py, a, x, b, y in spots]
        d, l, px, py, a, x, b, y = spots[0]
        touch, many = key == "#touch", len(spots) > OWN_RULE
        more = f", and {len(spots) - 1} more place{'s' if len(spots) > 2 else ''}" if len(spots) > 1 else ""
        out.append(Finding(
            check="spacing", key=key,
            title=(f"{name(a, x)} touches {name(b, y)} on {l}{more}" if touch else f"{name(a, x)} and {name(b, y)} are only {d:.3f} mm apart on {l}{more}"),
            explanation="; ".join(say[:SHOWN]) + (f"; and {len(say) - SHOWN} more" if len(say) > SHOWN else "") + (
                ". Copper of two nets that touches is a short on the finished board." if touch else
                f". Most fabs ask for 0.09 mm or more; at under {TIGHT_MM:g} mm the two can come out joined."),
            metric_name=("places" if len(spots) > 1 else "place") + " where two nets touch" if touch else "closest copper of two nets", metric_value=float(len(spots)) if touch else d, metric_unit="" if touch else "mm",
            threshold=0.0 if touch else TIGHT_MM, severity=1.0 if touch else 0.9, confidence=0.9, nets=list(dict.fromkeys(n for r in spots for n in (r[4], r[6])))[:12],
            refs=list(dict.fromkeys(w.partition(".")[0] for r in spots for w in (r[5], r[7]) if w[:2] != "a " and w != "its pour"))[:12], layers=list(dict.fromkeys(r[1] for r in spots)),
            shapes=[Shape("circle", None if len({r[1] for r in spots}) > 1 else r[1], [r3(r[2]), r3(r[3])], "problem", width=0.5, text="" if touch else f"{r[0]:.3f} mm") for r in spots[:40]],
            fix=("Separate them. If they are meant to be one net, join the two names in the schematic, by a net tie where the joint must be at one place."
                 if touch else f"Move the trace or via away until the gap is what your fab asks for, or change the rule that let it pass. KiCad's design rule check finds the places if the board's clearance is set to the fab's."),
            aggressor=1.0, subject=f"{ctx.name(a)} / {ctx.name(b)}", extra={"own_rule": many and not touch}))
    return out


def notes(board: Board) -> list[tuple[str, str, str, str, str]]:
    """As ``unfinished.notes``: pours that were filled before other copper was laid."""
    n = close(board)[1]
    if not n:
        return []
    return [("pours_outdated", "warning", f"The copper pours are out of date: at {n} place{'s' if n > 1 else ''} a pour reaches into a trace, via or pad of another net. Distances, gaps and planes are measured on the pours in the file.",
             "In KiCad's PCB editor press B to fill all zones, save, and check again. What still touches after that is a short.", "the pours are out of date")]
