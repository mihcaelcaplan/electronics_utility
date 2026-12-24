"""Switching or motor current that has to change layer through one small via.

What is looked at: the copper between two parts that pass the current of a switching stage to each other. These are the
legs of the loops ``loops.find_loops`` reads (capacitor to transistor, transistor to shunt, shunt to capacitor) and, on each
net the stage switches, the way from the part that switches it to its inductor, transformer or output connector.

How a leg is judged, from the layout alone:

- **Islands.** On each layer the copper of the net (fills, tracks, pads, via rings) is grouped into pieces that touch.
- **Posts.** A via or a plated hole joins the islands it touches on the layers it spans. A via in a pad belongs to the pad's island.
- **The squeeze.** If the two parts share an island the current can stay on one layer, and nothing is said. Otherwise the least
  number of posts that every way between them has to share is counted (a minimum cut: vias side by side that join the same
  copper on both sides count together, a second route through other copper counts too). One post: every ampere of the leg
  goes through that one barrel.
- **Cross-sections.** The barrel is a tube: (drill + plating) x pi x plating. It is compared with the widest track of the
  copper the via joins, track width x foil thickness; a pour there is named as such, since it has no width.
- **Capacitors side by side.** Where the leg ends at a capacitor, the others across the same two nets close by count with it:
  the current is drawn from all of them, so a via that only one of them needs squeezes nothing.

What is said: the tool does not know the current. One via in the ground of a small converter's capacitor is how most boards are
built, and reporting each would bury the few that matter (tried on 120 public boards: 19 more findings, 7 on one board). So a
squeeze is reported only where the layout itself says that the current is large: a transistor or a low shunt of its own on
the leg, or a track into the via that has more copper than the via's barrel.

What it is not: nothing here says that a via is overloaded, and a leg that is not reported is not thereby good enough. A chip
whose whole ground reaches the plane by one via is not looked for, nor a thin neck in a track. Blind and buried vias are taken
to have a ring on every layer they span, as elsewhere.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

import numpy as np
import shapely
from shapely.geometry import Point
from shapely.ops import unary_union

from .board import Pad, Via, not_fitted, parse_ohms, via_layers
from .findings import Context, Finding, Shape, poly_shapes, r3, saturate
from .loops import LOCAL_CAP_MM, MIN_CAP_F, Loop, find_loops, parse_farads
from .roles import is_connector, part_kind

TOUCH_MM = 0.01  # own choice, as in planes.py and copper_path.py: copper this close counts as touching
PLATING_MM = 0.020  # IPC-6012 class 2: copper in a plated hole, 20 um on average, 18 um at the thinnest (class 3: 25 and 20). As fabricators quote the standard; its own table was not read. A fab may plate more
FOIL_MM = 0.035  # 1 oz/ft2 copper, KiCad's own default for a copper layer; used where the board file gives no thickness
FOIL_RANGE_MM = (0.008, 0.25)  # own choice: a quarter ounce to seven ounces; a thickness outside it in the file is a typing slip, and the default stands
PLENTY = 4  # own choice, as loops.MAX_PARALLEL_VIAS: from this many vias side by side on, nothing is counted further
MIN_DRILL_MM = 0.05  # own choice: a via with a smaller hole in the file has no hole one could plate; nothing is said about it
POWER_SHUNT_OHM = 0.25  # own choice: a shunt below this is there for amperes (derived: sense voltages are 0.1 to 0.25 V, so 0.25 ohm means 0.4 A or more; 2 ohm means 0.1 A)
SEV_ONE = 0.4  # own choice: vias with no more copper than the track into them, on a leg with a transistor or shunt of its own
SEV_TIGHT = 0.8  # own choice: where the track into them has several times their copper
STUB = 1.0  # own choice: a track whose length outside the via's ring and the pads it runs into is under this many times its width is a blob that joins them, not a track with a width to compare
LONG_ROW_MM = 5.0  # own choice: two single vias this far apart with a thin track between them are a detour, and the detour is the fault
TIGHT_TIMES = 1.0  # own choice: a track with twice the copper of the barrels gets 63 % of the way from SEV_ONE to SEV_TIGHT


def barrel_mm2(drill: float, plating: float = PLATING_MM) -> float:
    """The copper cross-section of a plated hole: a tube with the finished hole as its inside."""
    return math.pi * (drill + plating) * plating


def _groups(n: int, pairs) -> list[int]:
    """Group number per item after joining ``pairs``. As planes._groups; not imported, because planes.py imports the analysis, which
    imports the checks, and this module is to be one of them."""
    up = list(range(n))

    def root(i: int) -> int:
        while up[i] != i:
            up[i] = up[up[i]]
            i = up[i]
        return i

    for a, b in pairs:
        up[root(a)] = root(b)
    return [root(i) for i in range(n)]


@dataclass
class Post:
    """A via or plated pad of a net, and the islands it joins."""

    at: tuple[float, float]
    drill: float
    size: float
    item: object  # the Via or the Pad
    islands: set[int] = field(default_factory=set)

    @property
    def name(self) -> str:
        return f"{self.item.footprint}.{self.item.number}" if isinstance(self.item, Pad) else f"via at {self.at[0]:.2f}, {self.at[1]:.2f}"


class NetCopper:
    """The copper of one net as islands per layer and the posts between them."""

    def __init__(self, ctx: Context, net: str) -> None:
        board = ctx.board
        index = {l: k for k, l in enumerate(board.copper_layers)}
        shapes, on = [], []
        for z in board.zones:
            if z.net == net and not z.keepout:
                for l, gs in z.fills.items():
                    if l in index:
                        for g in gs:
                            if g is not None and not g.is_empty:
                                shapes.append(g)
                                on.append(index[l])
        big = len(shapes)
        self.tracks = [t for t in ctx._all_tracks.get(net, []) if t.layer in index]  # a printed antenna's copper included: it joins like any other
        for t in self.tracks:
            shapes.append(t.line.buffer(t.width / 2, quad_segs=4))
            on.append(index[t.layer])
        self.posts: list[Post] = []
        self.pad_island: dict[int, int] = {}  # id of a pad -> its island, for pads on one layer
        owner: list = [None] * len(shapes)
        for p in ctx.pads_by_net.get(net, []):
            if p.poly.is_empty:
                continue
            post = Post(p.at, p.drill or 0.0, min(p.size), p) if p.kind == "thru_hole" and len(p.layers) > 1 and p.drill else None
            if post:
                self.posts.append(post)
            for l in p.layers:
                if l in index:
                    shapes.append(p.poly)
                    on.append(index[l])
                    owner.append(post or p)
        for v in ctx.vias_by_net.get(net, []):
            post = Post(v.at, v.drill, v.size, v)
            self.posts.append(post)
            ring = Point(v.at).buffer(v.size / 2, quad_segs=4)
            for l in via_layers(board, v):
                shapes.append(ring)
                on.append(index[l])
                owner.append(post)
        self.count, self._of_post, self.at_island, self.poured, self.track_island = len(shapes), {}, {}, {}, []
        if not shapes:
            return
        layer = np.array(on)
        # a big fill is only fast to measure from, so it is always the one that asks (as copper_path._Net.joined)
        pairs = [shapely.STRtree(shapes[k:]).query(shapes[k:n], predicate="dwithin", distance=TOUCH_MM) + k for k, n in ((0, big), (big, len(shapes))) if n > k]
        i, j = (np.concatenate(x) for x in zip(*pairs))
        ok = (i != j) & (layer[i] == layer[j])
        group = _groups(len(shapes), zip(i[ok].tolist(), j[ok].tolist()))
        self.poured = {group[k]: board.copper_layers[on[k]] for k in range(big)}  # island with a fill in it -> its layer
        self.track_island = group[big:big + len(self.tracks)]
        for k, o in enumerate(owner):
            if isinstance(o, Post):
                o.islands.add(group[k])
            elif o is not None:
                self.pad_island[id(o)] = group[k]
        self._of_post = {id(p.item): p for p in self.posts}
        self.at_island: dict[int, list[int]] = {}
        for k, p in enumerate(self.posts):
            for g in p.islands:
                self.at_island.setdefault(g, []).append(k)

    def ends(self, pads: list[Pad]) -> set[int]:
        """The islands the current of these pads starts from."""
        islands = set()
        for p in pads:
            if id(p) in self.pad_island:
                islands.add(self.pad_island[id(p)])
            elif post := self._of_post.get(id(p)):
                islands |= post.islands  # a leg soldered into a plated hole is on every layer at once
        return islands

    def cut(self, a: set[int], b: set[int], weight=None, enough: float = PLENTY) -> tuple[float, list[Post]]:
        """(how much gets from the islands ``a`` to the islands ``b``, the posts that limit it). Each post carries ``weight(post)``,
        1 without one: the amount is then the number of posts that every way has to share (Menger). ``inf`` where the two share
        an island, 0 where no copper joins them. Counting stops at ``enough``: then the posts are not a limit and none are named.

        A maximum flow with the room in the posts: node ``n + 2k`` is where current enters post k, ``n + 2k + 1`` where it leaves."""
        if a & b:
            return math.inf, []
        n, posts = self.count, self.posts
        room = [weight(p) if weight else 1.0 for p in posts]
        flow: dict[tuple[int, int], float] = {}
        eps = 1e-12

        def ways(u):  # (next node, what still fits)
            if u < n:
                for k in self.at_island.get(u, ()):
                    yield n + 2 * k, math.inf
                    if (f := flow.get((n + 2 * k + 1, u), 0.0)) > eps:
                        yield n + 2 * k + 1, f
                return
            k, out = divmod(u - n, 2)
            if out:
                for g in posts[k].islands:
                    yield g, math.inf
                if (f := flow.get((u - 1, u), 0.0)) > eps:
                    yield u - 1, f
            else:
                if (f := room[k] - flow.get((u, u + 1), 0.0)) > eps:
                    yield u + 1, f
                for g in posts[k].islands:
                    if (f := flow.get((g, u), 0.0)) > eps:
                        yield g, f

        total = 0.0
        while True:
            came: dict[int, tuple | None] = dict.fromkeys(a)
            todo, end = deque(a), None
            while todo and end is None:
                u = todo.popleft()
                for v, f in ways(u):
                    if v not in came:
                        came[v] = (u, f)
                        if v in b:
                            end = v
                            break
                        todo.append(v)
            if end is None:
                break
            path, v = [], end
            while came[v] is not None:
                u, f = came[v]
                path.append((u, v, f))
                v = u
            push = min(f for _, _, f in path)
            for u, v, _ in path:
                back = flow.get((v, u), 0.0)
                undo = min(back, push)
                if undo > 0:
                    flow[v, u] = back - undo
                if push - undo > 0:
                    flow[u, v] = flow.get((u, v), 0.0) + push - undo
            total += push
            if total >= enough - eps:
                return total, []
        return total, [p for k, p in enumerate(posts) if n + 2 * k in came and n + 2 * k + 1 not in came]


# ---- the legs of a switching stage ----------------------------------------------------------------------


@dataclass
class Leg:
    """Copper of one net that carries a stage's current from one part to the next."""

    net: str
    a: list[Pad]  # every pad of the first part on the net
    b: list[Pad]
    loop: Loop
    what: str  # "loop": a leg of the loop itself; "output": from the switch to its inductor, transformer or connector
    beside: list[str] = field(default_factory=list)  # capacitors across the same two nets that share the work of the one named: their pads are in ``a`` or ``b``

    @property
    def parts(self) -> tuple[str, str]:
        return self.a[0].footprint, self.b[0].footprint


def legs(ctx: Context) -> list[Leg]:
    """The legs of every loop the tool reads, each pair of parts once per net."""
    fps = {fp.ref: fp for fp in ctx.board.footprints}
    by_part: dict[tuple[str, str], list[Pad]] = {}
    for net, pads in ctx.pads_by_net.items():
        for p in pads:
            by_part.setdefault((p.footprint, net), []).append(p)
    out, seen = [], set()
    caps = [fp for fp in ctx.board.footprints if part_kind(fp) == "C" and len(fp.pads) == 2 and not not_fitted(fp) and (parse_farads(fp.value) or 0) >= MIN_CAP_F]

    def beside(ref, net, other):
        """The capacitors that stand across the same two nets as ``ref`` within ``LOCAL_CAP_MM`` of the part it serves: the current
        is theirs as much as its own, so a via that only one of them needs squeezes nothing."""
        fp = fps.get(ref)
        if fp is None or part_kind(fp) != "C" or len(fp.pads) != 2:
            return []
        across = {p.net for p in fp.pads}
        return [c.ref for c in caps if c.ref != ref and {p.net for p in c.pads} == across
                and min(p.poly.distance(q.poly) for p in c.pads if p.net == net for q in other) <= LOCAL_CAP_MM]

    def add(net, x, y, loop, what):
        key = (net, *sorted((x, y)))
        if key not in seen and by_part.get((x, net)) and by_part.get((y, net)):
            seen.add(key)
            a, b = by_part[x, net], by_part[y, net]
            more_a, more_b = beside(x, net, b), beside(y, net, a)
            out.append(Leg(net, a + [p for r in more_a for p in by_part[r, net]], b + [p for r in more_b for p in by_part[r, net]], loop, what, more_a + more_b))

    for l in find_loops(ctx).loops:
        if not l.ring:
            continue
        if not l.missing:  # else the ring runs to a capacitor that is too far away to serve it, which the loop check says
            for p, q in zip(l.ring, [*l.ring[1:], l.ring[0]]):
                if p.net == q.net and p.footprint != q.footprint:
                    add(p.net, p.footprint, q.footprint, l, "loop")
        mine = {p.footprint for p in l.ring} | {l.owner}
        for net in sorted(({l.switch} | set(l.nets)) - {""}):
            there = {p.footprint for p in ctx.pads_by_net.get(net, [])}
            for y in sorted(there - mine):
                fp = fps.get(y)
                if fp is None or not_fitted(fp) or not (part_kind(fp) in ("L", "T") or is_connector(fp)):
                    continue
                for x in sorted(there & mine):
                    if (fx := fps.get(x)) is not None and part_kind(fx) != "C":
                        add(net, x, y, l, "output")
    return out


@dataclass
class Squeeze:
    """A leg whose current has to share posts, and which ones."""

    leg: Leg
    count: int  # posts every way has to share at its tightest place
    posts: list[Post]  # with ``count`` 1: every post the whole current passes, in the order it meets them; else the tightest set
    feeds: list[dict]  # per post: {"track": widest track of the copper it joins in mm or 0, "layer": its layer, "pour": layers where it lands in a fill}
    barrel: float  # mm2 of plating the current has at the tightest place
    track: float  # mm2 of the widest track into those posts, 0 where there is none
    power: str = ""  # the transistor or shunt on the leg
    others: list[Leg] = field(default_factory=list)  # further legs that pass the same posts
    thin_row: tuple | None = None  # (mm apart, mm wide, layer): two single vias far apart, joined by a track with no more copper than a barrel

    @property
    def times(self) -> float:
        """How many times the copper of the barrels the widest track into them has; 0 without a track."""
        return self.track / self.barrel if self.barrel else 0.0


def foil_mm(ctx: Context, layer: str) -> tuple[float, bool]:
    """(thickness of the copper on a layer, is it from the board file?)."""
    for l in ctx.board.stackup or []:
        if l.name == layer and l.thickness and FOIL_RANGE_MM[0] <= l.thickness <= FOIL_RANGE_MM[1]:
            return l.thickness, True
    return FOIL_MM, False


def _feed(copper: NetCopper, ctx: Context, post: Post) -> dict:
    """What copper a via joins: the pours it lands in, and the widest track of the pieces it joins that are tracks and pads only.
    That track need not end on the via: a via between two pads of a row of capacitors is fed by the track that joins the row."""
    order = ctx.board.copper_layers.index
    ring = Point(post.at).buffer(post.size / 2)
    pads = ctx.pads_by_net.get(post.item.net, [])
    best = None
    for t, g in zip(copper.tracks, copper.track_island):
        if g not in post.islands or g in copper.poured:
            continue
        if best is not None and t.width * foil_mm(ctx, t.layer)[0] <= best.width * foil_mm(ctx, best.layer)[0]:
            continue
        ends = unary_union([ring, *(p.poly for p in pads if t.layer in p.layers and p.poly.intersects(t.line))])
        if t.line.difference(ends).length > STUB * t.width:
            best = t
    pour = sorted({copper.poured[g] for g in post.islands if g in copper.poured}, key=order)
    return {"track": best.width if best else 0.0, "layer": best.layer if best else "", "pour": pour}


def _thin_row(copper: NetCopper, ctx: Context, posts: list[Post], barrel: float) -> tuple | None:
    """(mm apart, track width, its layer) of the two single vias that lie farthest apart with nothing but tracks and pads between
    them, where the widest of those tracks has no more copper than the smallest barrel and they are ``LONG_ROW_MM`` apart or more.
    There the way between the vias is the narrow part: another via beside each of them would feed the same thin track."""
    best = None
    for i, p in enumerate(posts):
        for q in posts[i + 1:]:
            between = (p.islands & q.islands) - set(copper.poured)
            tracks = [t for t, g in zip(copper.tracks, copper.track_island) if g in between]
            d = math.dist(p.at, q.at)
            if not tracks or d < LONG_ROW_MM or best and d <= best[0]:
                continue
            t = max(tracks, key=lambda t: t.width * foil_mm(ctx, t.layer)[0])
            if t.width * foil_mm(ctx, t.layer)[0] <= barrel:
                best = (d, t.width, t.layer)
    return best


def _power_part(fps: dict, leg: Leg) -> str:
    """The transistor or low shunt at an end of a leg: a stage with one of its own was built for more current than a chip switches alone."""
    for ref in leg.parts:
        fp = fps.get(ref)
        if fp is None:
            continue
        if part_kind(fp) == "Q" or part_kind(fp) == "R" and (ohm := parse_ohms(fp.value)) is not None and ohm < POWER_SHUNT_OHM:
            return ref
    return ""


def squeezes(ctx: Context) -> list[Squeeze]:
    """The legs that are worth a word, the posts of each named once.

    - One via: where a transistor or a low shunt stands at an end of the leg, or the widest track into the via has more copper
      than its barrel.
    - Two or three vias side by side: where the widest track into them has more copper than all their barrels together.
    """
    fps = {fp.ref: fp for fp in ctx.board.footprints}
    nets: dict[str, NetCopper] = {}
    out: dict[tuple, Squeeze] = {}
    holds = lambda p: PLENTY if isinstance(p.item, Pad) else 1.0  # noqa: E731  a part's leg soldered into its hole is no small via
    for leg in legs(ctx):
        cu = nets.get(leg.net) or nets.setdefault(leg.net, NetCopper(ctx, leg.net))
        a, b = cu.ends(leg.a), cu.ends(leg.b)
        if not a or not b:
            continue
        n, limit = cu.cut(a, b, weight=holds)
        # nothing to say: one island, enough vias, not joined at all (an unfilled zone, an unrouted net), or a hole nobody could drill
        if not limit or any(p.drill < MIN_DRILL_MM for p in limit):
            continue
        count = round(n)
        if count == 1:  # two single vias one after the other limit it twice: name both, in the order the current meets them
            limit = [p for p in cu.posts if isinstance(p.item, Via) and cu.cut(a, b, weight=lambda q, p=p: 0.0 if q is p else holds(q))[0] == 0]
            limit.sort(key=lambda p: math.dist(p.at, leg.a[0].center))
        feeds = [_feed(cu, ctx, p) for p in limit]
        barrel = min(barrel_mm2(p.drill) for p in limit) if count == 1 else sum(barrel_mm2(p.drill) for p in limit)
        track = max((f["track"] * foil_mm(ctx, f["layer"])[0] for f in feeds if f["track"]), default=0.0)
        s = Squeeze(leg, count, limit, feeds, barrel, track, _power_part(fps, leg) if count == 1 else "")
        if s.times <= 1 and not s.power:
            continue
        if count == 1:
            s.thin_row = _thin_row(cu, ctx, limit, barrel)
        key = (leg.net, *sorted(p.at for p in limit))
        if key in out:
            out[key].others.append(leg)
        else:
            out[key] = s
    return list(out.values())


# ---- the findings -----------------------------------------------------------------------------------------


def _mm(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".")


def _carries(ctx: Context, s: Squeeze) -> str:
    """What current the leg carries, in words."""
    leg, loop = s.leg, s.leg.loop
    a, b = leg.parts
    if leg.what == "output":
        fp = ctx.board.footprint(b)
        load = "inductor" if fp is not None and part_kind(fp) in ("L", "T") else "load"
        return f"the {load} current of {loop.owner} on its way from {a} to {b}"
    side = "return" if leg.net in ctx.ground_nets else "supply"
    return f"the switched current of {loop.owner}'s loop on its {side} side"


def _finding(ctx: Context, s: Squeeze) -> Finding:
    leg, loop, name = s.leg, s.leg.loop, ctx.name(s.leg.net)
    a, b = leg.parts
    alone, row = s.count == 1 and len(s.posts) == 1, s.count == 1 and len(s.posts) > 1
    sizes = sorted({p.drill for p in s.posts})
    drill = " and ".join(_mm(d) for d in sizes)
    where = "; ".join(f"({p.at[0]:.2f}, {p.at[1]:.2f})" for p in s.posts)
    if alone:
        count, title = f"one via with a {drill} mm hole", f"one {drill} mm via"
    elif row:
        count, title = f"{len(s.posts)} single vias one after the other ({drill} mm holes)", f"{len(s.posts)} single {drill} mm vias in a row"
    else:
        count, title = f"{s.count} vias side by side ({drill} mm holes)", f"only {s.count} vias of {drill} mm"
    joins = []
    for p, f in zip(s.posts, s.feeds):
        bits = ([f"copper with a {_mm(f['track'])} mm track on {f['layer']}"] if f["track"] else []) + ([f"the pour on {' and '.join(f['pour'])}"] if f["pour"] else [])
        joins.append(f"the via at ({p.at[0]:.2f}, {p.at[1]:.2f}) joins {' and '.join(bits) if bits else 'pads alone'}")
    joins = "; ".join(joins)
    foil, known = foil_mm(ctx, next((f["layer"] for f in s.feeds if f["track"]), ctx.board.copper_layers[0]))
    sums = (f"Its barrel has about {s.barrel:.3f} mm² of copper" if alone else f"The smallest of these barrels has about {s.barrel:.3f} mm² of copper" if row else
            f"Their barrels have about {s.barrel:.3f} mm² of copper together")
    match = math.ceil(s.track / barrel_mm2(min(sizes)) - 1e-9) if s.times > 1 else 0  # vias of the smallest size with the copper of the track
    if s.times > 1:
        sums += f", the widest track into {'it' if alone else 'them'} {s.track:.3f} mm²: {s.times:.1f} times as much, the copper of {match} such vias."
    elif s.track:
        sums += f", the widest track into {'it' if alone else 'them'} {s.track:.3f} mm², which is no more."
    else:
        sums += f"; no track leads into {'it' if alone else 'them'}, so there is no width to compare."
    if s.power:
        fp = ctx.board.footprint(s.power)
        sums += f" {s.power} is a {'transistor' if part_kind(fp) == 'Q' else f'shunt of {fp.value}'} of the stage's own: it was built for more current than a chip switches alone."
    if leg.beside:
        many = len(leg.beside) > 1
        sums += (f" {', '.join(leg.beside[:3])}{' and others' if len(leg.beside) > 3 else ''}, across the same two nets within {LOCAL_CAP_MM:g} mm, "
                 f"{'are' if many else 'is'} counted with the capacitor named, and {'give' if many else 'gives'} the current no way round.")
    also = "".join(f" The way from {x} to {y} passes the same {'via' if alone else 'vias'}." for x, y in dict.fromkeys(l.parts for l in s.others))
    explanation = (f"Between {a} and {b} the copper of {name} changes layer through {count}, at {where}. No other copper joins the two parts, so "
                   f"{_carries(ctx, s)} passes there in full. {joins[:1].upper()}{joins[1:]}. {sums}{also} "
                   "Vias side by side share the current and the inductance they add to the loop; fewer of them carry all of it and run warmer than the copper around them. "
                   "The tool does not know the current: this says where the copper is tight, not that a via is overloaded.")
    add = max(match - s.count, 1)
    fix = (f"Put {'another via' if add == 1 else f'{add} more vias'} of this size beside {'it' if alone else 'each of them' if row else 'them'}, joined to the same copper on both layers"
           + (f": {match} of them have the copper of the {_mm(max(f['track'] for f in s.feeds))} mm track" if match else "")
           + f". Or bring {a} and {b} onto one layer, so that this current need not change layer at all.")
    if s.thin_row:  # the detour comes first: more vias would feed the same thin track
        d, w, layer = s.thin_row
        fix = (f"Bring {a} and {b} together on one layer, so that this current need not change layer at all: the vias are {d:.0f} mm apart, and the {_mm(w)} mm track "
               f"that joins them on {layer} has no more copper than one barrel. Another via beside each of them helps only once that track is wider.")
    shapes = [Shape("circle", None, [r3(p.at[0]), r3(p.at[1])], "problem", width=r3(p.size / 2)) for p in s.posts]
    for q in [*leg.a, *leg.b]:
        shapes += poly_shapes(q.poly, q.layers[0] if len(q.layers) == 1 else None, "context")
    f = Finding(
        check="via_current",
        key=f"{leg.net} {' '.join(f'{p.at[0]:.2f},{p.at[1]:.2f}' for p in s.posts)}",
        title=f"{name}: {title} between {a} and {b}",
        subject=name,
        explanation=explanation,
        metric_name="vias that share this current",
        metric_value=s.count,
        metric_unit="",
        threshold=None,  # no source gives a number of vias without the current
        severity=round(SEV_ONE + (SEV_TIGHT - SEV_ONE) * saturate(s.times - 1, TIGHT_TIMES), 3),
        confidence=1.0 if loop.yours else min(ctx.net_conf(loop.switch) if loop.switch else 0.7, 0.9),  # as the loop it belongs to (loops._finding)
        nets=[leg.net],
        refs=list(dict.fromkeys([a, b, *(r for l in s.others for r in l.parts)])),
        layers=sorted({l for p in s.posts for l in via_layers(ctx.board, p.item)}, key=ctx.board.copper_layers.index),
        item_uuids=[p.item.uuid for p in s.posts if p.item.uuid],
        shapes=shapes,
        fix=fix,
        fix_kind="suggest",
        aggressor=1.0,
        extra={"net": leg.net, "loop_id": loop.id, "leg": [a, b], "what": leg.what, "count": s.count, "barrel_mm2": round(s.barrel, 4), "track_mm2": round(s.track, 4),
               "power_part": s.power, "counted_with": leg.beside, "thin_row": list(s.thin_row) if s.thin_row else None,
               # one entry for the phases of one bridge, the windings of one driver and the two ends of one inductor (findings.fault_key)
               "same_fault": "|".join(["vias", loop.pin.net if loop.kind == "bridge" else loop.owner, "output" if leg.what == "output" else leg.net]),
               "vias": [{"at": [r3(p.at[0]), r3(p.at[1])], "drill": p.drill, "size": p.size, **f} for p, f in zip(s.posts, s.feeds)]},
        assumptions=[f"hole plating taken as {PLATING_MM * 1000:.0f} µm (IPC-6012 class 2, average); your fab may plate more or less",
                     f"copper foil {foil * 1000:.0f} µm" + (" (from the board's stackup)" if known else " (1 oz, KiCad's default: the board file gives none)"),
                     "the current is not known; only the copper is compared",
                     "a via is taken to have a ring on every layer it spans"],
    )
    if not loop.certain:
        from .checks import _hold  # here, because checks.py is where this check gets registered

        _hold(f, {"kind": "loop", "loop": loop.id}, f"Confirm or correct the loop of {loop.owner} first: the tool is not sure that this copper carries its current.")
    return f


def check_via_current(ctx: Context) -> list[Finding]:
    """Switching or motor current that changes layer through one via, or through fewer than its own track asks for.
    An empty list says that no such place was found on the loops the tool reads, not that the vias are sufficient."""
    return [_finding(ctx, s) for s in squeezes(ctx)]


# ---- a trial: the narrowest copper of a leg ---------------------------------------------------------------
# Not called by ``check_via_current`` and by nothing else in the tool: cloud/neck_trial.py runs it to see whether it is worth building.
# Verdict of the trial on 122 readable public boards: not built into the check. It measures the widest single strip, so the thermal
# spokes of a pad in a pour read as a neck although several of them share the current; kept to copper without pours it is quiet
# but adds little. About 1.3 s a board, ten times the via check.

NECK_MAX_MM = 2.0  # own choice (trial): copper that is this wide all the way is not measured further
NECK_STEPS = 7  # own choice (trial): halvings of NECK_MAX_MM, so a neck is known to 0.016 mm
NECK_ROOM_MM = 5.0  # own choice (trial): the copper is looked at this far round the two parts, or 0.75 of their distance if that is more


def _pieces_of(geom) -> list:
    return [g for g in getattr(geom, "geoms", [geom]) if g.geom_type == "Polygon" and not g.is_empty]


def neck(ctx: Context, leg: Leg) -> dict | None:
    """The narrowest place of the copper between the two parts of a leg: the largest width that a strip could have and still get
    from one to the other, through vias where it has to (each via counts as wide: the via count is the other measure).
    {"width", "wide" (True: at least NECK_MAX_MM everywhere), "at", "layer", "length" (about how long the narrow stretch is)},
    or None where no copper joins them in the piece of board looked at.

    How: the copper of the net on each layer is shrunk by half the width on every side. What is narrower disappears. The pads
    and via rings keep their size and join whatever of the shrunk copper they still touch."""
    board, net = ctx.board, leg.net
    xs = [c for p in [*leg.a, *leg.b] for c in (p.poly.bounds[0], p.poly.bounds[2])]
    ys = [c for p in [*leg.a, *leg.b] for c in (p.poly.bounds[1], p.poly.bounds[3])]
    for grow in (1.0, 4.0):
        room = grow * max(NECK_ROOM_MM, 0.75 * math.hypot(max(xs) - min(xs), max(ys) - min(ys)))
        window = shapely.box(min(xs) - room, min(ys) - room, max(xs) + room, max(ys) + room)
        got = _neck_in(ctx, leg, window)
        if got is not None:
            return got
    return None


def _neck_in(ctx: Context, leg: Leg, window) -> dict | None:
    board, net = ctx.board, leg.net
    layers = board.copper_layers
    raw: dict[str, list] = {l: [] for l in layers}
    for z in board.zones:
        if z.net == net and not z.keepout:
            for l, gs in z.fills.items():
                if l in raw:
                    raw[l] += [g.intersection(window) for g in gs if g is not None and not g.is_empty and g.intersects(window)]
    for t in ctx._all_tracks.get(net, []):
        if t.layer in raw and t.line.intersects(window):
            raw[t.layer].append(t.line.buffer(t.width / 2, quad_segs=4))
    posts = []  # (shape, layers)
    for p in ctx.pads_by_net.get(net, []):
        if not p.poly.is_empty and p.poly.intersects(window):
            for l in p.layers:
                if l in raw:
                    raw[l].append(p.poly)
            if len(p.layers) > 1:
                posts.append((p.poly, [l for l in p.layers if l in raw]))
    for v in ctx.vias_by_net.get(net, []):
        ring = Point(v.at).buffer(v.size / 2, quad_segs=4)
        if ring.intersects(window):
            span = via_layers(board, v)
            for l in span:
                raw[l].append(ring)
            posts.append((ring, span))
    whole = {l: unary_union(gs) for l, gs in raw.items() if gs}

    def reach(w: float, back: bool = False):
        """(pieces as (layer, polygon), which of them the first part reaches, is the second part reached); ``back``: from the second."""
        pieces = [(l, g) for l, u in whole.items() for g in _pieces_of(u.buffer(-w / 2, quad_segs=4) if w else u)]
        if not pieces:
            return pieces, set(), False
        tree = shapely.STRtree([g for _, g in pieces])
        touch = lambda shape, ls: [int(k) for k in tree.query(shape, predicate="intersects") if pieces[k][0] in ls]  # noqa: E731
        links: dict[int, set[int]] = {}
        for shape, ls in posts:
            ks = touch(shape, ls)
            for k in ks:
                links.setdefault(k, set()).update(ks)
        seen = {k for p in leg.a for k in touch(p.poly, p.layers)}
        ends = {k for p in leg.b for k in touch(p.poly, p.layers)}
        if back:
            seen, ends = ends, seen
        todo = list(seen)
        while todo:
            for k in links.get(todo.pop(), ()):
                if k not in seen:
                    seen.add(k)
                    todo.append(k)
        return pieces, seen, bool(seen & ends)

    if not reach(0.0)[2]:
        return None
    if reach(NECK_MAX_MM)[2]:
        return {"width": NECK_MAX_MM, "wide": True, "at": None, "layer": "", "length": 0.0}
    lo, hi = 0.0, NECK_MAX_MM
    for _ in range(NECK_STEPS):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if reach(mid)[2] else (lo, mid)
    pieces, seen, _ = reach(hi)
    far = reach(hi, back=True)[1]
    best = None  # the narrow stretch lies between what each part still reaches, on the layer where the two come closest
    for l in whole:
        mine = [g for k, (pl, g) in enumerate(pieces) if pl == l and k in seen] or [p.poly for p in leg.a if l in p.layers]  # a pad alone, its track gone
        rest = [g for k, (pl, g) in enumerate(pieces) if pl == l and k in far] or [p.poly for p in leg.b if l in p.layers]
        if not mine or not rest:
            continue
        a, b = unary_union(mine), unary_union(rest)
        d = a.distance(b)
        if best is None or d < best[0]:
            p, q = shapely.ops.nearest_points(a, b)
            best = (d, ((p.x + q.x) / 2, (p.y + q.y) / 2), l)
    return {"width": round((lo + hi) / 2, 3), "wide": False, "at": best[1] if best else None, "layer": best[2] if best else "", "length": round(best[0], 2) if best else 0.0}


def necks(ctx: Context) -> list[dict]:
    """Every leg with its neck, and what the rule of the via check would know about it: for the trial's table."""
    fps = {fp.ref: fp for fp in ctx.board.footprints}
    nets: dict[str, NetCopper] = {}
    out = []
    for leg in legs(ctx):
        n = neck(ctx, leg)
        if n is None:
            continue
        cu = nets.get(leg.net) or nets.setdefault(leg.net, NetCopper(ctx, leg.net))
        islands = cu.ends(leg.a) | cu.ends(leg.b)
        widest = max((t.width for t, g in zip(cu.tracks, cu.track_island) if g in islands and g not in cu.poured), default=0.0)
        pad = lambda pads: max(min(p.size) for p in pads)  # noqa: E731  the wider of a part's pads, across its narrow side
        out.append({**n, "net": leg.net, "parts": list(leg.parts), "what": leg.what, "loop": leg.loop.id, "owner": leg.loop.owner, "kind": leg.loop.kind, "certain": leg.loop.certain,
                    "power": _power_part(fps, leg), "widest_track": widest, "pads": [pad(leg.a[:len([p for p in leg.a if p.footprint == leg.parts[0]])]), pad([p for p in leg.b if p.footprint == leg.parts[1]])],
                    "poured": bool(islands & set(cu.poured)), "ground": leg.net in ctx.ground_nets})
    return out
