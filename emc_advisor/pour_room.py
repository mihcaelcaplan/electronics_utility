"""May another net's pour give way to a new ground via, and how wide a way does it keep? And what a trace, via or edge moved by hand leaves of one.

The cut itself, and whether KiCad's refill would strand a pad, is ``moves.Mover._fill_cuts``; the isolation gaps are kept clear by
``fixes.Placer``. Here is only what such a cut must not touch. When unsure, the pour stays. All limits are own choices."""

from __future__ import annotations

import math
from functools import cache

import numpy as np
import shapely
from shapely.geometry import Point, Polygon, box
from shapely.ops import unary_union

from .roles import FAST_ROLES

FAST_KEEP_MM = 1.0  # from the edge of a fast trace to a cut in a pour beside it, or in the pour that carries its return
TOLD = tuple(5.0 / 1.1**k for k in range(31, -1, -1))  # own choice: a move by hand is told in steps of 10 %, from 0.26 to 5 mm
AROUND_MM = 8.0  # as far around the cut as a way past it counts: a longer way round is no replacement
TILE_MM = 3.0  # cuts this near each other share the slow part of the work
LEAST_LEFT_MM = 1.0  # a supply pour keeps at least this
KEEP_SHARE = 0.5  # and at least this share of the way it had there
WIDE_MM = 3.0  # a way this wide counts as wide, whatever it was before
LOOK_MM = 2.5  # ways up to this wide are looked at close to the cut first,
PLAIN = 600  # if the copper there has more corners than this: a plain piece is asked as a whole just as fast
ROUND_MM = 0.6  # with at least this much copper round what the cut takes away
WIDTHS = (5.0, 4.0, 3.0, 2.5, 2.0, 1.5, 1.25, 1.0, 0.75, 0.5, 0.35, 0.25)  # the widths measured, widest first
FINE = tuple(sorted({*(round(0.25 * 1.05**k, 2) for k in range(65)), 1.0, 3.0, 6.0}))  # up to 6 mm, twice WIDE_MM: the steps of 5 % that decide near a limit
ORDER = (1.0, 5.0, 2.5, 4.0, 2.0, 3.0, 1.5, 1.25, 0.75, 0.5, 0.35, 0.25)  # and the order they are tried in: what decides most often first


def _polys(g) -> list:
    return [q for q in getattr(g, "geoms", [g]) if q.geom_type == "Polygon" and not q.is_empty]


def _together(parts: list, ends: list, width: float) -> np.ndarray:
    """Which two of ``ends`` one of ``parts`` joins, the parts being where the middle of a way ``width`` wide can run; on the diagonal, which ends
    any of them reaches. A pad may lie on several parts, and then it is joined with the ends on each."""
    if not parts or not ends:
        return np.zeros((len(ends), len(ends)), dtype=bool)
    on = shapely.distance(np.array(parts, dtype=object)[:, None], np.array(ends, dtype=object)[None, :]) <= width / 2 + 0.01
    return (on.T.astype(int) @ on.astype(int)) > 0


def _narrow(before: float, left: float) -> bool:
    return left < min(before, LEAST_LEFT_MM) or left < WIDE_MM and left < KEEP_SHARE * before


def _core(copper, w: float):
    """Where the middle of a way ``w`` wide can run in ``copper``."""
    return copper.buffer(-w / 2 + 1e-4, quad_segs=4)


class Ladder:
    """The copper of a pour round a cut, before and after, seen with only what is at least so wide. Finding the core of a pour takes nearly all of the
    time. So each width is looked at once, only if the answer still depends on it, and starts from ``core``: what copper anywhere near has as its
    core, shared by all cuts there. The core of a piece of it is the core of both, and a cut takes away what is within half a width of it.

    Most answers are found right beside the cut, in a small piece of the copper (``near``, without ``prior`` taken off), see ``_passed``."""

    def __init__(self, core, win, prior: list, before, cut, near):
        self.core, self.win, self.prior, self.cut, self.gone = core, win, unary_union(prior), cut, before.intersection(cut)
        self.look = LOOK_MM if shapely.get_num_coordinates(near) > PLAIN else 0.0
        self.near = near.intersection(box(*cut.bounds).buffer(LOOK_MM * 1.5 + 0.1, join_style="mitre")) if self.look else None
        self._made: dict[tuple, tuple] = {}

    def _beside(self, w: float) -> tuple:
        """The core close to the cut: ([(a part of it that the cut takes from, what stays of it)], how far the core is from the cut, and after the cut)."""
        if (hit := self._made.get(("beside", w))) is None:
            x0, y0, x1, y1 = self.cut.bounds
            frame = lambda m: box(x0 - m, y0 - m, x1 + m, y1 + m)  # noqa: E731
            out = w / 2 + max(ROUND_MM, w / 2)
            here = _core(self.near.intersection(frame(out + w / 2 + 0.02)), w)
            if not here.is_empty:
                here = here.intersection(frame(out))
            if not here.is_empty and not self.prior.is_empty:
                here = here.difference(self.prior.buffer(w / 2 - 1e-4, quad_segs=4))
            away = math.inf if here.is_empty else here.distance(self.cut)
            if away > w / 2:
                hit = [], away, away
            else:
                take = self._near_cut(w)
                left = here.difference(take)
                hit = [(q, _polys(q.difference(take))) for q in _polys(here) if q.intersects(take)], away, math.inf if left.is_empty else left.distance(self.cut)
            self._made["beside", w] = hit
        return hit

    def _reaches(self, w: float) -> bool:
        """May the middle of a way ``w`` wide or wider run so close that the cut takes from it? Copper that has no room for a narrower one there has none for a wider."""
        return not self.look or self._beside(min(w, self.look))[1] <= min(w, self.look) / 2 + 0.06

    def _passed(self, w: float, ends: list) -> bool:
        """A quick yes: close to the cut, each part of the core that it takes something from stays in one piece, and every end that lay on such a
        part still does. Then every way ``w`` wide that ran through there has another one right beside the cut, and none is lost. False says nothing."""
        if not self._reaches(w):
            return True
        if w > self.look:
            return False
        parts = self._beside(w)[0]
        if any(len(left) != 1 for _, left in parts):
            return False
        close = [e for e in ends if e.dwithin(self.cut, w + 0.1)] if parts else []
        return not any(q.dwithin(e, w / 2 + 0.01) and not left[0].dwithin(e, w / 2 + 0.01) for q, left in parts for e in close)

    def _near_cut(self, w: float):
        """What the cut takes from the middles of ways ``w`` wide."""
        if (hit := self._made.get(("near", w))) is None:
            hit = self._made["near", w] = self.cut.buffer(w / 2 - 1e-4, quad_segs=4)
        return hit

    def _where(self, which: str, w: float) -> tuple:
        """(where the middle of a way ``w`` wide can run, its parts)"""
        if (hit := self._made.get((which, w))) is None:
            if which == "after":
                g = self._where("before", w)[0].difference(self._near_cut(w))
            else:
                g = self.core(w).intersection(_core(self.win, w))
                g = g if self.prior.is_empty else g.difference(self.prior.buffer(w / 2 - 1e-4, quad_segs=4))
            hit = self._made[which, w] = (g, _polys(g))
        return hit

    def _joined(self, w: float, ends: list) -> tuple[np.ndarray, np.ndarray]:
        """Which ends such a way joins, before and after."""
        reach, parts = self._where("before", w)
        old = _together(parts, ends, w)
        # only near what is gone can there be a difference
        if not old.any() or self.gone.is_empty or not reach.dwithin(self.gone, w / 2 + 0.05):
            return old, old
        return old, _together(self._where("after", w)[1], ends, w)

    def measure(self, ends: list) -> tuple[float, float, bool]:
        """(how wide the pour is where it is cut, how wide a way it keeps past the cut, True), each at least so wide, up to 5 mm. ``ends`` are the places
        there that it has to join: pads, vias, and where the copper goes on. As soon as it is certain that this is too narrow:
        (at least this wide before, less than this wide after, False).

        ``WIDTHS`` come first. Where the rule could still say either between two of them, the steps of ``FINE`` in between decide."""
        lost: dict[float, np.ndarray] = {}  # width -> which two ends had a way so wide and have none now
        kept, every = {0.0}, None  # the widths at which nothing is lost
        joined = cache(lambda w: self._joined(w, ends))

        def look(w: float) -> bool:
            """Is a way ``w`` wide lost?"""
            nonlocal every
            if w in lost or w in kept:
                return w in lost
            if self._passed(w, ends):
                kept.add(w)
                return False
            old, new = joined(w)
            if (gone := old & ~new).any():
                lost[w] = gone
                return True
            if every is None:
                every = _together(self._where("before", WIDTHS[-1])[1], ends, WIDTHS[-1])
            kept.update({w} if (every & ~new).any() else {x for x in FINE + WIDTHS if x <= w})  # what is joined at all is joined this wide, so narrower too
            return False

        def pairs() -> list[tuple]:
            """(at least before, less than before, at least after, less than after), for every two ends that lose a way; an end with itself: how wide the copper is that reaches it"""
            out = set()
            for i, j in np.argwhere(np.triu(np.logical_or.reduce(list(lost.values())))).tolist() if lost else ():
                mine = [w for w in lost if lost[w][i, j]]
                rest = (kept | set(lost)) - set(mine)
                out.add((max(mine), min((w for w in rest if w > max(mine)), default=math.inf), max(w for w in rest if w < min(mine)), min(mine)))
            return sorted(out)

        def certain() -> tuple | None:
            return next(((b, a, False) for b, _, _, a in pairs() if a <= LEAST_LEFT_MM or a <= min(WIDE_MM, KEEP_SHARE * b)), None)

        def halve(low: float, high: float) -> bool:
            between = [w for w in FINE if low < w < high]
            if between:
                look(between[len(between) // 2])
            return bool(between)

        for w in ORDER:
            if look(w) and (no := certain()):
                return no
        for low, high in zip(WIDTHS[1:], WIDTHS):  # under 1 mm nothing may be lost, between the steps either
            steps = [low, *(w for w in FINE if low < w < high), high]
            if high > LEAST_LEFT_MM or all(w in kept or self._passed(w, ends) for w in steps[1:-1]):
                continue
            todo = [(0, len(steps) - 1)]
            while todo:  # a loss shows at the widest step that a way had: find those steps, and look there
                a, b = todo.pop()
                if b - a > 1 and (joined(steps[a])[0] & ~joined(steps[b])[0]).any():
                    m = (a + b) // 2
                    if look(steps[m]):
                        return certain()
                    todo += [(a, m), (m, b)]
        while True:  # each round halves a step
            if no := certain():
                return no
            if not any(a < min(WIDE_MM, KEEP_SHARE * b1) and (halve(a, a1) or halve(b, b1)) for b, b1, a, a1 in pairs()):
                break
        if lost:
            b, _, a, _ = min(pairs(), key=lambda p: (p[2] >= min(WIDE_MM, KEEP_SHARE * p[0]), p[2], -p[0]))
            return b, a, True
        # every way there was is there still, or another as wide; what is told is the widest that ran where the cut is
        far = lambda w: (self._beside(w)[1] if w <= self.look else math.inf if (g := self._where("before", w)[0]).is_empty else g.distance(self.cut))  # noqa: E731
        there = next((w for w in WIDTHS if self._reaches(w) and far(w) <= w / 2), 0.0)
        return there, there, True


def parted(before, after, ends: list) -> bool:
    """Are two of ``ends`` that some copper joined, however narrow, joined by none any more?"""
    where = lambda g: [{k for k, q in enumerate(_polys(g)) if q.distance(e) <= 0.01} for e in ends]  # noqa: E731
    old, new = where(before), where(after)
    return any(old[i] & old[j] and not new[i] & new[j] for i in range(len(ends)) for j in range(i))


def leads_on(fills: list, terms: list, win, rim: list) -> list:
    """Those pieces of ``rim``, where a pour goes on beyond ``win``, from which it still leads to a pad, a via or a trace out there."""
    if not rim:
        return []
    beyond = [q for q in _polys(unary_union(fills).difference(win)) if any(q.intersects(t) for t in terms)]
    return [r for r in rim if any(r.intersects(q) for q in beyond)]


def narrowed(mover, cuts: list, prior: list = ()) -> str:
    """"+3V3 on In2.Cu keeps a way 1.5 mm wide there, 2.5 mm before", for every pour that ``cuts`` leave a narrower way than it has on the
    saved board; "" if none. For moves by hand: they are not refused, but told."""
    said = {}
    for net, layer in dict.fromkeys((c.net, c.layer) for c in cuts):
        shapes = unary_union([c.geom() for c in cuts if (c.net, c.layer) == (net, layer)])
        gone = unary_union([shapes, *[c.geom() for c in prior if (c.net, c.layer) == (net, layer)]])
        zones = [z for z in mover.all_zones if z.net == net and not z.keepout and layer in z.fills]
        fills, terms = zip(*[mover._zone_fill(z, layer) for z in zones]) if zones else ((), ())
        for g in _polys(unary_union([shapes.buffer(AROUND_MM / 2)])):  # cuts near each other are looked at together
            if lost := lost_there(fills, [t for ts in terms for t in ts], shapes.intersection(g), lambda old, _: old.difference(gone)):
                said[net, layer] = min(said.get((net, layer), lost), lost, key=lambda x: x[1])
    return ", ".join(narrower_words(mover.ctx, *k, *v) for k, v in said.items())


def edge_narrowed(mover, z, edit, prior: list = ()) -> str:
    """The same for a plane edge that ``edit`` pulls back."""
    layer = edit.layer
    was = mover._zone_fill(z, layer)[0]
    new = unary_union([Polygon(r).buffer(0) for r in [edit.fill, *edit.more_fills] if len(r) > 3])
    gone = was.difference(new)
    pulled = unary_union([q for q in _polys(gone) if q.area > 1e-3])
    if pulled.is_empty:
        return ""
    zones = [o for o in mover.all_zones if o.net == z.net and not o.keepout and layer in o.fills]
    fills, terms = zip(*[mover._zone_fill(o, layer) for o in zones])
    others = [new if o is z else f for o, f in zip(zones, fills)]
    cuts = unary_union([c.geom() for c in prior if (c.net, c.layer) == (z.net, layer)])
    after = lambda _, win: unary_union([f.intersection(win) for f in others if f.intersects(win)]).difference(cuts)  # noqa: E731
    lost = lost_there(fills, [t for ts in terms for t in ts], pulled, after)
    return narrower_words(mover.ctx, z.net, layer, *lost) if lost else ""


def narrower_words(ctx, net: str, layer: str, before: float, left: float) -> str:
    kept = f"keeps a way {left:g} mm wide there" if left else "keeps no way there, only one farther round,"
    return f"{ctx.name(net)} on {layer} {kept} ({before:g} mm" + (" or more" if before >= TOLD[-1] else "") + " before)"


def lost_there(fills, terms: list, where, cut) -> tuple[float, float] | None:
    """(before, after): the widest way round ``where`` that ``cut(copper, window)`` takes away, and what is left; None if none is lost."""
    win = where.buffer(AROUND_MM, quad_segs=8)
    old = unary_union([f.intersection(win) for f in fills if f.intersects(win)])
    new = cut(old, win)
    rim = _polys(old.difference(where.buffer(AROUND_MM - 0.5, quad_segs=8)))
    here = [t for t in terms if t.intersects(old)]
    if (lost := _worst(old, new, [*here, *rim])) and rim:
        lost = _worst(old, new, [*here, *leads_on(list(fills), terms, where.buffer(AROUND_MM - 0.25, quad_segs=8), rim)])
    return lost


def _worst(old, new, ends: list) -> tuple[float, float] | None:
    """(before, after) of the two ``ends`` with the narrowest way left, of those whose way got narrower by a step of ``TOLD``."""
    if len(ends) < 2:
        return None
    arr, gone = np.array(ends, dtype=object), old.difference(new)
    old = old.simplify(0.01)  # you wait for this, and the fine corners of a pour cost the time

    def joined(parts, w):
        if not parts:
            return np.zeros((len(ends), len(ends)), dtype=bool)
        parts = np.array(parts, dtype=object)
        shapely.prepare(parts)
        on = shapely.dwithin(parts[:, None], arr[None, :], w / 2 + 0.02).astype(int)
        return (on.T @ on) > 0

    before = np.full((len(ends), len(ends)), -1)
    after = before.copy()
    for k, w in enumerate(TOLD):
        mid = old.buffer(-w / 2 + 1e-4, quad_segs=4)  # where the middle of a way this wide can run
        was = now = joined(_polys(mid), w)
        if (near := gone.buffer(w / 2 - 1e-4, quad_segs=8)).intersects(mid):
            now = joined(_polys(mid.difference(near)), w)
        before[was], after[now] = k, k
        if not was.any():
            break
    less = np.argwhere(np.triu(after < before, 1))
    if not len(less):
        return None
    i, j = min(less.tolist(), key=lambda p: (after[p[0], p[1]], -before[p[0], p[1]]))
    size = lambda k: round(TOLD[k], 1 if TOLD[k] >= 1 else 2) if k >= 0 else 0.0  # noqa: E731
    return size(before[i, j]), size(after[i, j])


class Room:
    """The rule for ``fixes.PourCuts``: why these cuts may not be made ("" if they may), and the widths left by those that may.

    With ``careful`` (a via beside a connector) only a quiet supply gives way at all. Without (the return via of a fast line) every pour
    may, and copper that leads nowhere needs no width."""

    def __init__(self, ctx, mover, careful: bool = True):
        self.ctx, self.mover, self.careful = ctx, mover, careful
        # (zone, layer, rings of the cut) -> (net, before, left); kept for the plans that share a via
        self.left: dict[tuple, tuple] = mover.__dict__.setdefault("_ways_left", {})
        # (the cut, the cuts near it) -> (why not, before, left): the fills never change, and plans are made again when KiCad turns one down
        store = ctx.__dict__.setdefault("_room_known", {})
        self.known: dict[tuple, tuple] = store.setdefault((type(mover).__name__, careful), {})
        self.tiles: dict[tuple, tuple] = store.setdefault(type(mover).__name__, {})  # (net, layer, x, y) -> (its copper round there, {width: its core})
        if not careful:
            return
        if (known := ctx.__dict__.get("_fast_lines")) is None:
            by_layer: dict[str, list] = {}
            for t in ctx.board.tracks:
                if not t.graphic and ctx.role(t.net) in FAST_ROLES and not ctx.is_quiet(t):
                    for l in {t.layer, *ctx.reference_planes(t.layer)}:
                        by_layer.setdefault(l, []).append(t)
            known = ctx.__dict__["_fast_lines"] = {l: (ts, shapely.STRtree([t.line for t in ts])) for l, ts in by_layer.items()}
        self.fast = known

    def pour(self, net: str) -> str:
        """Why a pour of this net never gives way, or ""."""
        from .fixes import _looks_ground

        name, role = self.ctx.name(net), self.ctx.role(net)
        if net in self.ctx.ground_nets or _looks_ground(name):
            return f"{name} is a ground of its own"
        if role == "switch_node":
            return f"{name} is a switching node"
        if net not in self.ctx.power_nets:
            return f"it is not sure that {name} is a quiet supply"
        return ""

    def __call__(self, cuts: list, have: list) -> str:
        if self.careful and (why := next(filter(None, (self.pour(c.net) or self._fast_near(c) for c in cuts)), "")):
            return why
        return next(filter(None, (self._too_narrow(c, have) for c in cuts)), "")

    def _fast_near(self, c) -> str:
        ts, tree = self.fast.get(c.layer, ([], None))
        if not ts:
            return ""
        g = c.geom()
        for i in sorted(tree.query(g, predicate="dwithin", distance=FAST_KEEP_MM + 3.0).tolist()):
            if ts[i].line.distance(g) < ts[i].width / 2 + FAST_KEEP_MM:
                return f"the fast line {self.ctx.name(ts[i].net)} runs beside or over the place"
        return ""

    def _too_narrow(self, c, have: list) -> str:
        g = c.geom()
        win = Point(g.centroid).buffer(AROUND_MM, quad_segs=8)
        prior = [q for p in have if p.net == c.net and p.layer == c.layer and (q := p.geom()).intersects(win)]
        key = (c.net, c.layer, g.wkb, tuple(sorted(q.wkb for q in prior)))
        if (known := self.known.get(key)) is None:
            known = self.known[key] = self._measure(c, g, win, prior)
        why, before, left = known
        if not why:
            self.left[c.zone_uuid, c.layer, repr(c.rings)] = (c.net, before, left)
        return why

    def _measure(self, c, g, win, prior: list) -> tuple[str, float, float]:
        name = self.ctx.name(c.net)
        zones = [z for z in self.mover.all_zones if z.net == c.net and not z.keepout and c.layer in z.fills]
        fills, terms = zip(*[self.mover._zone_fill(z, c.layer) for z in zones]) if zones else ((), ())
        terms = [t for ts in terms for t in ts]
        x, y = (math.floor(v / TILE_MM) * TILE_MM for v in g.centroid.coords[0])
        near, cores = self.tiles.get((c.net, c.layer, x, y)) or (None, None)
        if near is None:
            around = box(x, y, x + TILE_MM, y + TILE_MM).buffer(AROUND_MM + 0.1, quad_segs=8)
            near, cores = self.tiles[c.net, c.layer, x, y] = unary_union([f.intersection(around) for f in fills if f.intersects(around)]), {}

        def core(w: float):
            if w not in cores:
                cores[w] = _core(near, w)
            return cores[w]

        old = near.intersection(win)
        if prior:
            old = old.difference(unary_union(prior))
        new = old.difference(g)
        split = len([q for q in _polys(new) if q.area > 1e-3]) > len([q for q in _polys(old) if q.area > 1e-3])
        if split and self.careful:
            return f"the cut would split the {name} pour", 0.0, 0.0
        rim = _polys(old.difference(Point(g.centroid).buffer(AROUND_MM - 0.5, quad_segs=8)))
        here = [t for t in terms if t.intersects(win) and t.intersects(old)]
        ways = Ladder(core, win, prior, old, g, near)
        before, left, exact = ways.measure([*here, *rim])
        if not self.careful and (split or not exact or _narrow(before, left)):
            ends = [*here, *leads_on(list(fills), terms, win.buffer(-0.25), rim)]
            if len(ends) < 2:
                return "", 0.0, 0.0  # a dead end
            if parted(old, new, ends):
                return f"the cut would leave the {name} pour on {c.layer} no way through there, only one round farther than {AROUND_MM:g} mm", 0.0, 0.0
            before, left, exact = ways.measure(ends)
        if not exact:
            return f"the {name} pour would keep a way less than {left:g} mm wide there (now {before:g} mm or more)", 0.0, 0.0
        if _narrow(before, left):
            return f"the {name} pour would keep a way only about {left:g} mm wide there, of {before:g} mm", 0.0, 0.0
        return "", before, left

    def words(self, cuts: list) -> str:
        """"+3V3 on In2.Cu keeps a way at least 3 mm wide past it (at least 5 mm before)", for the narrowest of each pour."""
        worst: dict[tuple, tuple] = {}
        for c in cuts:
            if (known := self.left.get((c.zone_uuid, c.layer, repr(c.rings)))) is None:
                continue  # a via shared with a plan of another kind, which does not measure this
            net, before, left = known
            if not before:
                continue  # it leads nowhere
            worst[net, c.layer] = min(worst.get((net, c.layer), (99.0, 99.0)), (left, before))
        most = lambda w: f"{min(w, WIDTHS[0]):g} mm"  # noqa: E731
        return "; ".join(f"{self.ctx.name(n)} on {l} keeps a way at least {most(left)} wide past it (at least {most(before)} before)" for (n, l), (left, before) in sorted(worst.items()))
