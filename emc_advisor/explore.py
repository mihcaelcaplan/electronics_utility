"""What the reviewer may ask about the board: short questions, answered by geometry worked out here, on this computer.

One question is one line, so that a dozen of them cost the model a few hundred tokens:

    part: U3            its pins, nets and place            loop: C3.1 U3.5 U3.4 C3.2   a current loop, pad by pad
    net: +3V3           its pads, copper and what is under  neck: J1.1 Q1.5             the narrowest copper between two pads
    rail: +3V3          every capacitor and consumer on it  gap: VBUS | GND             the closest copper of two nets (* = any other)
    under: /CLK         where its return copper is missing  at: 120.5,80,3              what is around a point (mm)
    tool: f:ID          one of the static checks' findings  like: R16            other parts in the same position, a chip's supplies
    close: VBUS | HV    all copper near these nets, by pair; close: high takes the nets that seem to carry a high voltage
    area: In2.Cu,100,25,160,45   what fills a rectangle of one layer, and how much of it is free

Every answer gets a number (m1, m2, ...). A review may only state measurements that stand in the answers it cites (``unproven``), and send the user
only to places that those answers looked at (``unseen``)."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import shapely
from shapely.geometry import Point, box
from shapely.ops import nearest_points

from . import elsewhere
from . import loops as hot
from .board import not_fitted, parse_ohms, via_layers
from .copper_path import Copper as Ways, loop_way
from .facts import Facts, _net, look, sorted_box
from .findings import Context
from .items import Items
from .quoting import prose, q, ref

TOUCH = 0.02  # mm: copper this close is one piece
NECK_STEP = 0.004  # mm: how finely the narrowest width is searched
MANY, ROUGH = 60_000, 0.03  # a net with so many corners: seconds for each width tried, so to this share of the width, and the answer says so
LADDER = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0)  # widths from which a very large net is shrunk further
MAX_CHARS = 2600  # of one answer: a longer one is cut, and says so
MAX_ASKED = 24  # questions in one call
SERIES_OHMS = 10.0  # own choice: a series part up to this still lets a capacitor behind it serve the rail
KINDS = ("part", "net", "rail", "under", "loop", "neck", "gap", "at", "area", "tool", "like", "close")


@dataclass
class Answer:
    id: str
    asked: str
    text: str
    ok: bool = True
    shapes: list = field(default_factory=list)  # as a finding's, for the page
    numbers: list = field(default_factory=list)
    region: object = None  # the part of the board it looked at, if it was asked about a place


def line(pts, text="", style="measure", layer=None, width=0.15) -> dict:
    return {"type": "line", "layer": layer, "coords": [[round(x, 3), round(y, 3)] for x, y in pts], "style": style, "width": width, "text": text}


def spot(at, text="", r=0.6, style="problem", layer=None) -> dict:
    return {"type": "circle", "layer": layer, "coords": [round(at[0], 3), round(at[1], 3)], "style": style, "width": r, "text": text}


def some(xs, n: int) -> str:
    xs = list(xs)
    return ", ".join(xs[:n]) + (f" +{len(xs) - n} more" if len(xs) > n else "")


class Explorer:
    """One version of a board. Not for two threads at once; it shares nothing with the page's own geometry."""

    def __init__(self, ctx: Context, items: Items, result: dict) -> None:
        self.ctx, self.board, self.items, self.result = ctx, ctx.board, items, result
        self.finder = hot.Finder(ctx)
        self.facts = Facts(ctx, hot.loop_view(ctx))
        self.ways = Ways(ctx.board)
        self.parts = {fp.ref: fp for fp in ctx.board.footprints}
        self.answers: dict[str, Answer] = {}
        self.log: list[dict] = []  # every question in order, also the repeated ones and those without an answer
        self._region = None  # what the question at hand looks at
        self._copper: dict[str, dict] = {}
        self._ladder: dict[str, dict] = {}
        self._worn_at: dict[str, dict] = {}  # {net: {width: ...}}, the net used last at the end
        self._known: dict[str, str] = {}

    # ---- asking ------------------------------------------------------------------------------------

    def measure(self, asked: list[str]) -> str:
        return "\n".join(self.ask(a) for a in asked[:MAX_ASKED]) + (f"\nOnly the first {MAX_ASKED} were answered." if len(asked) > MAX_ASKED else "")

    def ask(self, asked: str) -> str:
        asked = " ".join(asked.split())[:400]
        if asked in self._known:
            self.log.append({"asked": asked, "same_as": self._known[asked]})
            return f"{self._known[asked]}: asked before, see there"
        kind, _, arg = asked.partition(":")
        kind, arg = kind.strip().lower(), arg.strip()
        shapes: list = []
        self._region = None
        try:
            if kind not in KINDS or not arg:
                raise ValueError(f"start with one of {', '.join(k + ':' for k in KINDS)}")
            text, ok = getattr(self, f"_{kind}")(arg, shapes), True
        except ValueError as e:
            text, ok = f"cannot answer: {e}", False
        except Exception as e:  # odd geometry in a foreign file: the review goes on without this answer
            text, ok = f"cannot answer: the geometry could not be worked out ({type(e).__name__})", False
        if len(text) > MAX_CHARS:
            text = text[:MAX_CHARS].rsplit("\n", 1)[0] + "\n… cut: ask for something smaller"
        a = Answer(f"m{len(self.answers) + 1}", asked, text, ok, shapes, numbers(text), self._region if ok else None)
        self.answers[a.id] = a
        self.log.append({"id": a.id, "asked": asked, "ok": ok, "text": text})
        if ok:
            self._known[asked] = a.id
        return f"{a.id} [{prose(asked, limit=120)}] {text}"

    # ---- names -------------------------------------------------------------------------------------

    def net(self, name: str) -> str:
        return _net(self.board, name)

    def pad(self, name: str, other=None):
        """REF.PIN, by number or, if only one pin is called so, by name. Of several pads with one number, the one nearest to ``other``."""
        r, dot, pin = name.strip().strip('"').partition(".")
        fp = self.parts.get(r)
        if fp is None or not dot:
            raise ValueError(f"{q(name)} is not a pad; write REF.PIN, as in U3.5")
        pads = [p for p in fp.pads if p.number == pin] or [p for p in fp.pads if p.pinfunction and p.pinfunction.lower() == pin.lower()]
        if not pads:
            raise ValueError(f"{ref(r)} has no pin {q(pin)}; it has {some((ref(p.number) if p.number.isalnum() else q(p.number) for p in fp.pads), 12)}")
        return min(pads, key=lambda p: math.dist(p.center, other.center)) if other is not None else pads[0]

    def grounds(self) -> set[str]:
        return self.ctx.ground_nets

    def kind(self, fp) -> str:
        return self.finder.kind(fp)

    # ---- copper of a net ---------------------------------------------------------------------------

    def copper(self, net: str) -> dict:
        """{layer: the net's copper as one shape}"""
        if net not in self._copper:
            by = defaultdict(list)
            for z in self.board.zones:
                if z.net == net and not z.keepout:
                    for l, ps in z.fills.items():
                        by[l] += ps
            for t in self.facts.tracks[net]:
                by[t.layer].append(t.line.buffer(t.width / 2, quad_segs=6))
            for v in self.facts.vias[net]:
                for l in via_layers(self.board, v):
                    by[l].append(Point(v.at).buffer(v.size / 2, quad_segs=6))
            for p in self.facts.pads[net]:
                for l in p.layers:
                    by[l].append(p.poly)
            self._copper[net] = {l: shapely.union_all(by[l]) for l in self.board.copper_layers if by.get(l)}
        return self._copper[net]

    def widths(self, net: str) -> str:
        """Its traces by width and its pours by layer, in a few words."""
        w: dict[float, float] = defaultdict(float)
        for t in self.facts.tracks[net]:
            w[round(t.width, 3)] += t.length
        out = [f"{k:g} mm wide x {v:.0f} mm" for k, v in sorted(w.items())]
        out = [f"traces {some(out, 4)}"] if out else []
        pours = [(l, sum(p.area for p in self.facts._fills(net, l))) for l in self.board.copper_layers]
        if pours := [f"{ref(l)} {a:.0f} mm²" for l, a in pours if a > 0]:
            out.append(f"pour {', '.join(pours)}")
        if n := len(self.facts.vias[net]):
            out.append(f"{n} via{'s' if n > 1 else ''}")
        return "; ".join(out) or "NO COPPER"

    # ---- the questions -----------------------------------------------------------------------------

    def _part(self, arg: str, shapes: list) -> str:
        fp = self.parts.get(arg.strip('"'))
        if fp is None:
            raise ValueError(f"{q(arg)} is not a part of this board")
        x0, y0, x1, y1 = shapely.union_all([p.poly for p in fp.pads]).bounds if fp.pads else (*fp.at, *fp.at)
        shapes.append(line([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], fp.ref, "context"))
        by = defaultdict(list)
        for p in fp.pads:
            by[p.net].append(p)
        rows = [f"{q(n) if n else 'NO NET'}: " + some([f"{p.number}{f'={prose(p.pinfunction, limit=16)}' if p.pinfunction and p.pinfunction != p.number else ''}@{p.center[0]:.1f},{p.center[1]:.1f}" for p in ps], 5)
                for n, ps in sorted(by.items(), key=lambda x: (not x[0], len(x[1])))]
        flags = " NOT FITTED" * not_fitted(fp) + (" OUTSIDE THE OUTLINE" if self.board.outline is not None and not self.board.outline.buffer(1).contains(Point(fp.at)) else "")
        return f"{q(fp.value)} {q(fp.lib_id.rpartition(':')[2])} {'bottom' if fp.side == 'B' else 'top'}{flags}\n  " + "\n  ".join(rows[:40]) + (f"\n  +{len(rows) - 40} more nets" if len(rows) > 40 else "")

    def _net(self, arg: str, shapes: list) -> str:
        n = self.net(arg)
        pads = [f"{p.footprint}.{p.number}@{p.center[0]:.1f},{p.center[1]:.1f}" for p in self.facts.pads[n]]
        return f"{self.facts.of_net(n, self.facts.tracks[n], self.facts.vias[n])}\n  copper: {self.widths(n)}\n  pads: {some(pads, 24)}"

    def caps(self, net: str) -> list[dict]:
        """Every capacitor that serves this rail: straight to ground, to ground through a small resistor, or behind a series part."""
        out, seen = [], set()

        def direct(n: str, through: str) -> None:
            for p in self.facts.pads[n]:
                fp = self.parts.get(p.footprint)
                if fp is None or fp.ref in seen or self.kind(fp) != "C" or not_fitted(fp):
                    continue
                for o in fp.pads:
                    if o.net == n or not o.net:
                        continue
                    back = "" if o.net in self.grounds() else self._to_ground(o.net, fp.ref)
                    if back is None:
                        continue
                    seen.add(fp.ref)
                    out.append({"fp": fp, "pad": p, "via": " ".join(x for x in (through, back) if x)})
                    break

        direct(net, "")
        for p in self.facts.pads[net]:
            fp = self.parts.get(p.footprint)
            if fp is None or len(fp.pads) != 2 or self.kind(fp) not in ("R", "L", "FB"):
                continue
            ohms = parse_ohms(fp.value) if self.kind(fp) == "R" else 0.0
            other = next((o.net for o in fp.pads if o.net and o.net != net), None)
            if other and other not in self.grounds() and ohms is not None and ohms <= SERIES_OHMS:
                direct(other, f"behind {ref(fp.ref)} {q(fp.value)}")
        return out

    def _to_ground(self, net: str, but: str) -> str | None:
        """What small resistor takes this net on to ground; None if nothing does."""
        for p in self.facts.pads[net]:
            fp = self.parts.get(p.footprint)
            if fp is not None and fp.ref != but and len(fp.pads) == 2 and self.kind(fp) == "R" and any(o.net in self.grounds() for o in fp.pads):
                if (ohms := parse_ohms(fp.value)) is not None and ohms <= SERIES_OHMS:
                    return f"returns through {ref(fp.ref)} {q(fp.value)}"
        return None

    def _rail(self, arg: str, shapes: list) -> str:
        n = self.net(arg)
        if n in self.grounds():
            raise ValueError(f"{q(n)} is a ground; ask for the supply")
        caps = self.caps(n)
        out = [self.widths(n)]
        out.append(f"{len(caps)} capacitor{'s' if len(caps) != 1 else ''} to ground: " + (some([f"{ref(c['fp'].ref)} {q(c['fp'].value)}{' ' + c['via'] if c['via'] else ''}" for c in caps], 16) or "none") if caps else "NO capacitor from it to ground, also none behind a series part")
        users = defaultdict(list)
        for p in self.facts.pads[n]:
            fp = self.parts.get(p.footprint)
            if fp is not None and self.kind(fp) not in ("C", "R"):
                users[fp.ref].append(p)
        rows = []
        for r, pads in users.items():
            near = min(((c["pad"].poly.distance(p.poly), c, p) for c in caps for p in pads if c["pad"].net == n), key=lambda x: x[0], default=None)
            fp = self.parts[r]
            pins = some((f"{p.number}{f'={prose(p.pinfunction, limit=14)}' if p.pinfunction and p.pinfunction != p.number else ''}" for p in pads), 4)
            rows.append((-(near[0] if near else 1e9), f"{ref(r)} {q(fp.value)} pins {pins}: " + (f"nearest {ref(near[1]['fp'].ref)} {near[0]:.1f} mm from pin {near[2].number}" if near else "no capacitor on this net")))
            if near:
                shapes.append(line([near[2].center, near[1]["pad"].center], f"{near[0]:.1f} mm"))
        rows = [t for _, t in sorted(rows)]
        return "; ".join(out) + "".join(f"\n  {t}" for t in rows[:18]) + (f"\n  +{len(rows) - 18} more, all nearer" if len(rows) > 18 else "")

    def _under(self, arg: str, shapes: list) -> str:
        n = self.net(arg)
        layers, out = self.board.copper_layers, []
        back = self.ctx.return_nets - {n}
        for l in layers:
            ts = [t for t in self.facts.tracks[n] if t.layer == l]
            if not ts:
                continue
            i = layers.index(l)
            way = shapely.union_all([t.line for t in ts])
            fills = [f for m in (i - 1, i + 1) if 0 <= m < len(layers) for g in back for f in self.facts._fills(g, layers[m]) if f.intersects(way)]
            bare = way.difference(shapely.union_all(fills)) if fills else way
            gaps = sorted((g for g in shapely.get_parts(shapely.line_merge(bare) if bare.geom_type == "MultiLineString" else bare) if g.length > 0.3), key=lambda g: -g.length)
            beside = shapely.union_all([f for g in self.grounds() - {n} for f in self.facts._fills(g, l) if f.distance(way) < 0.5] or [Point()])
            side = way.intersection(beside.buffer(0.5 + max(t.width for t in ts) / 2)).length / way.length if not beside.is_empty else 0
            out.append(f"{ref(l)} {way.length:.1f} mm: " + "; ".join(x.partition(" runs ")[2] for x in self.facts.under(ts)) + f"; ground beside it on its own layer along {side:.0%}")
            if gaps:
                out[-1] += f"; {bare.length:.1f} mm without return copper on a neighbour layer: " + some([f"{g.length:.1f} mm at {g.centroid.x:.1f},{g.centroid.y:.1f}" for g in gaps], 5)
            shapes += [line(list(g.coords), f"{g.length:.1f} mm", "problem", l, 0.3) for g in gaps[:8] if g.geom_type == "LineString"]
        return f"{q(n)} ({self.ctx.role(n)}, a guess unless confirmed) " + ("\n  ".join(out) or "has no traces")

    def _loop(self, arg: str, shapes: list) -> str:
        names = arg.replace("->", " ").replace(",", " ").split()
        pads = [self.pad(x) for x in names]
        pads = [self.pad(x, pads[i - 1]) for i, x in enumerate(names)]
        steps = [{"ref": p.footprint, "pin": p.number} for p in pads]
        items, lid = hot.draw(self.ctx, [], steps)
        loop = hot.resolve(self.ctx, next(x for x in items if x["id"] == lid), self.finder)
        m = hot.measure(self.ctx, loop)
        ring = loop.ring
        shapes.append(line([*(p.center for p in ring), ring[0].center], f"{m['length']:.0f} mm", "problem", None, 0.25))
        out = [f"{' > '.join(f'{p.footprint}.{p.number}' for p in ring)}: {m['length']:.1f} mm round, {m['outside']:.1f} mm of it outside the parts, encloses {m['area']:.0f} mm²"]
        out.append(f"{m['plane_share']:.0%} of it over one piece of {q(m['plane_net'])} on {ref(m['plane'])}" if m.get("plane") else "no plane under it")
        w = loop_way(self.ways, ring, self.grounds() | {loop.return_net})
        if w.length is not None:
            out.append(f"{w.length:.1f} mm along the copper")
        elif w.why:
            out.append(prose(w.why, self.board.nets))
        for leg in w.legs:
            if leg.way.joined and not leg.plane and leg.a.footprint != leg.b.footprint:
                got = self.neck(leg.a, leg.b)
                if got["joined"]:
                    out.append(f"{leg.a.footprint}.{leg.a.number}-{leg.b.footprint}.{leg.b.number} narrowest {self._wide(got)}" + (f", {got['vias']}" if got["vias"] else ""))
        return "; ".join(out)

    @staticmethod
    def _wide(got: dict) -> str:
        return f"{got['width']:.2f} mm" + (f" (up to {ROUGH:.0%} more: a very large net)" if got["rough"] else "")

    def _neck(self, arg: str, shapes: list) -> str:
        names = arg.replace("->", " ").replace("|", " ").replace(",", " ").split()
        if len(names) != 2:
            raise ValueError("write two pads of one net: neck: J1.1 Q1.5")
        a = self.pad(names[0])
        b = self.pad(names[1], a)
        if a.net != b.net or not a.net:
            raise ValueError(f"{names[0]} is on {q(a.net) if a.net else 'no net'} and {names[1]} on {q(b.net) if b.net else 'no net'}: ask between two pads of one net")
        got = self.neck(a, b)
        if not got["joined"]:
            shapes.append(line([a.center, b.center], "not joined", "problem"))
            return f"NOT JOINED: no copper of {q(a.net)} leads from one to the other in the saved file"
        way = self.ways.way(a, b)
        shapes += [line(pts, "", "measure", l) for l, pts in way.runs if len(pts) > 1]
        if got["at"]:
            shapes.append(spot(got["at"], f"{got['width']:.2f} mm"))
        return (f"on {q(a.net)}, narrowest copper on the widest way {self._wide(got)}" + (f" near {got['at'][0]:.1f},{got['at'][1]:.1f}" if got["at"] else "")
                + (f"; shortest way {way.length:.1f} mm" if way.joined else "") + (f"; {got['vias']}" if got["vias"] else "; no layer change"))

    def _large(self, net: str) -> bool:
        return sum(shapely.get_num_coordinates(s) for s in self.copper(net).values()) >= MANY

    def _shrunk(self, net: str, w: float) -> dict:
        """A net's copper by layer after ``w / 2`` was taken off all round. Taking 4 mm off 60 thousand corners at once needs half a minute, taking it
        off what 2 mm left of them a moment: for a very large net it goes down a ladder of fixed widths, so that the way there never depends on what was asked."""
        start, off = self.copper(net), w
        if self._large(net) and (below := [x for x in LADDER if x < w]):
            kept = self._ladder.setdefault(net, {})
            if below[-1] not in kept:
                kept[below[-1]] = self._shrunk(net, below[-1])
            start, off = kept[below[-1]], w - below[-1]
        with ThreadPoolExecutor(4) as pool:  # GEOS works without the lock: the layers side by side
            return dict(zip(start, pool.map(lambda s: s.buffer(-off / 2, quad_segs=4), start.values())))

    def _worn(self, net: str, w: float) -> tuple[list, dict]:
        """What is left of a net's copper after ``w / 2`` was taken off all round, as [(layer, piece)], and which pieces each via and plated hole
        still touches, {id: piece numbers}. A review asks for many ways on one supply and halves the same widths each time, and a loop goes from net to net: kept for a few."""
        kept = self._worn_at[net] = self._worn_at.pop(net, {})
        if len(self._worn_at) > 8:
            del self._worn_at[next(iter(self._worn_at))]
        if w not in kept:
            pieces = [(l, g) for l, s in self._shrunk(net, w).items() for g in shapely.get_parts(s) if not g.is_empty]
            shapely.prepare([g for _, g in pieces])  # a ground pour has thousands of corners: looked up, not gone through for every via
            posts = [(id(p), p.poly, p.layers) for p in self.facts.pads[net] if len(p.layers) > 1] + [(id(v), Point(v.at).buffer(v.size / 2), via_layers(self.board, v)) for v in self.facts.vias[net]]
            on: dict = defaultdict(list)
            shapes = [s for _, s, _ in posts]
            for j, (l, g) in enumerate(pieces):
                for i in shapely.dwithin(g, shapes, w / 2 + TOUCH).nonzero()[0] if shapes else ():
                    if l in posts[i][2]:
                        on[posts[i][0]].append(j)
            kept[w] = pieces, on
        return kept[w]

    def neck(self, a, b) -> dict:
        """How wide the widest way from ``a`` to ``b`` is at its narrowest. Copper that is ``w`` wide is still there after ``w / 2`` was taken off all round:
        the largest ``w`` at which what is left still leads from the one pad to the other. The pads' own size does not count."""
        posts = [(p, p.poly, p.layers) for p in self.facts.pads[a.net] if len(p.layers) > 1 or p is a or p is b]
        posts += [(v, Point(v.at).buffer(v.size / 2), via_layers(self.board, v)) for v in self.facts.vias[a.net]]
        ia, ib = (next(i for i, x in enumerate(posts) if x[0] is p) for p in (a, b))

        def at(w: float):
            pieces, on = self._worn(a.net, w)
            to = defaultdict(set)
            for i, (x, shape, ls) in enumerate(posts):
                for j in on.get(id(x), ()) if len(ls) > 1 else [j for j, (l, g) in enumerate(pieces) if l in ls and shapely.dwithin(g, shape, w / 2 + TOUCH)]:
                    to["post", i].add(("piece", j))
                    to["piece", j].add(("post", i))
            came, todo = {("post", ia): None}, [("post", ia)]
            for x in todo:
                for y in sorted(to[x]):
                    if y not in came:
                        came[y] = x
                        todo.append(y)
            return pieces, to, came

        lo, hi = 0.0, 50.0
        best = at(0.0005)
        if ("post", ib) not in best[2]:
            return {"joined": False, "width": 0.0, "at": None, "vias": ""}
        lost = None
        rough = self._large(a.net)
        while hi - lo > (max(NECK_STEP, ROUGH * lo) if rough else NECK_STEP):
            w = (lo + hi) / 2 if hi < 50 else max(lo * 2, 0.25)
            got = at(w)
            if ("post", ib) in got[2]:
                lo, best = w, got
            else:
                hi, lost = w, got
            if lo >= 25:
                break
        pieces, to, came = best
        way, x = [], ("post", ib)
        while x is not None:
            way.append(x)
            x = came[x]
        changes = []
        for k in range(1, len(way) - 1):
            if way[k][0] == "post" and way[k - 1][0] == way[k + 1][0] == "piece" and hasattr(posts[way[k][1]][0], "drill"):
                p, r = way[k + 1], way[k - 1]
                if pieces[p[1]][0] != pieces[r[1]][0]:
                    n = [posts[i][0] for _, i in to[p] & to[r]]
                    changes.append(f"{ref(pieces[p[1]][0])}>{ref(pieces[r[1]][0])} by {len(n)} via{'s' if len(n) > 1 else ''}/plated hole{'s' if len(n) > 1 else ''} of {min((v.drill or 0) for v in n):g} mm drill")
        where = None
        if lost:
            here = [g for k, (l, g) in enumerate(lost[0]) if ("piece", k) in lost[2]] or [a.poly]
            there = [g for k, (l, g) in enumerate(lost[0]) if ("piece", k) not in lost[2]] or [b.poly]
            p, r = nearest_points(shapely.union_all(here), shapely.union_all(there))
            where = ((p.x + r.x) / 2, (p.y + r.y) / 2)
        return {"joined": True, "width": lo, "rough": rough, "at": where, "vias": "layer change " + ", ".join(changes) if changes else ""}

    def _gap(self, arg: str, shapes: list) -> str:
        names = [x.strip() for x in arg.split("|")]
        if len(names) != 2:
            raise ValueError("write two nets: gap: VBUS | GND, or gap: VBUS | * for its nearest neighbours")
        a = self.net(names[0])
        others = [n for n in self.board.nets if n and n != a] if names[1] == "*" else [self.net(names[1])]
        if a in others:
            raise ValueError("these are the same net")
        mine, rows = self.copper(a), []
        for n in others:
            for l, s in self.copper(n).items():
                if l in mine and (names[1] != "*" or s.distance(mine[l]) < 5):
                    p, r = nearest_points(mine[l], s)
                    rows.append((p.distance(r), n, l, ((p.x + r.x) / 2, (p.y + r.y) / 2), p, r))
        rows.sort(key=lambda x: x[0])
        shapes += [spot(rows[0][3], f"{rows[0][0]:.2f} mm")] if rows else []
        return f"{q(a)} to " + (some([f"{q(n)} {d:.2f} mm on {ref(l)} at {at[0]:.1f},{at[1]:.1f}" for d, n, l, at, _, _ in rows], 6) if rows else "the other: they share no copper layer")

    def _at(self, arg: str, shapes: list) -> str:
        got = look(self.items, self.facts, f"at:{arg}")
        x, y, r = map(float, arg.split(",")[:3])
        shapes.append(spot((x, y), "", r, "context"))
        self._region = Point(x, y).buffer(r)
        return "\n  ".join(got[:40]) + (f"\n  +{len(got) - 40} more items" if len(got) > 40 else "")

    def _area(self, arg: str, shapes: list) -> str:
        layer, _, rest = arg.partition(",")
        layer = layer.strip().strip('"')
        try:
            x0, y0, x1, y1 = sorted_box(*map(float, rest.split(",")))
        except (ValueError, TypeError):
            raise ValueError("write area: LAYER,X0,Y0,X1,Y1 in mm, as in area: In2.Cu,100,25,160,45") from None
        if layer not in self.board.copper_layers:
            raise ValueError(f"{q(layer)} is not a copper layer of this board; there are {', '.join(map(ref, self.board.copper_layers))}")
        zone = box(x0, y0, x1, y1)
        if not (zone.is_valid and zone.area > 0 and math.isfinite(zone.area)):
            raise ValueError("this rectangle has no area")
        share = lambda g: f"{g.area / zone.area:.0%}" if g.area >= 0.005 * zone.area else "under 1%"  # noqa: E731
        inside = zone if self.board.outline is None else zone.intersection(self.board.outline)
        # copper without a net fills the place as well: pads of no net are in none of the nets' shapes
        held = {n: self.copper(n)[layer].intersection(zone) for n in self.board.nets if n and layer in self.copper(n)}
        bare = [p.poly.intersection(zone) for fp in self.board.footprints for p in fp.pads if not p.net and layer in p.layers and p.poly.intersects(zone)]
        rows = sorted(((n, g) for n, g in held.items() if g.area > 0), key=lambda x: -x[1].area)
        free = inside.difference(shapely.union_all([g for _, g in rows] + bare))
        shapes.append(line([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], "", "context", layer))
        self._region = zone
        out = [f"{zone.area:.0f} mm² on {ref(layer)}: " + ("the outline of the board is not known" if self.board.outline is None else f"{share(zone.difference(inside))} outside the board" if zone.difference(inside).area > 1e-6 else "all inside the board")]
        out.append("copper: " + (some([f"{q(n)} {share(g)}" for n, g in rows], 12) if rows else "none") + (f"; {len(bare)} pads without a net" if bare else ""))
        pieces = sorted((g for g in shapely.get_parts(free) if g.area > 1e-6), key=lambda g: -g.area)
        out.append(f"free: {share(free)}" + (", clearances not taken off; largest pieces " + some([f"{g.area:.1f} mm² within {g.bounds[0]:.1f},{g.bounds[1]:.1f} to {g.bounds[2]:.1f},{g.bounds[3]:.1f}" for g in pieces[:3]], 3) if pieces else ""))
        return "\n  ".join(out)

    def _like(self, arg: str, shapes: list) -> str:
        r = arg.strip().strip('"')
        if r not in self.parts:
            raise ValueError(f"{q(arg)} is not a part of this board")
        return elsewhere.like(self, r)

    def _close(self, arg: str, shapes: list) -> str:
        return elsewhere.close(self, arg)

    def _tool(self, arg: str, shapes: list) -> str:
        f = self.finding(arg)
        shapes += f["shapes"]
        return prose(f"{f['title']}. {f['metric_name']}: {f['metric_value']:g} {f['metric_unit']}. {f['explanation']} Its advice: {f['fix']}", self.board.nets, 1800) + (" It has a drawn fix." if f.get("preview") else "")

    def finding(self, id: str) -> dict:
        key = id.strip().removeprefix("f:")
        f = next((f for f in self.result["findings"] if f["id"] == key), None)
        if f is None:
            raise ValueError(f"there is no finding {q(id)}")
        return f


# ---- numbers and their proof ---------------------------------------------------------------------------

_NUMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(mm²|mm2|mm|%)(?![\w²])")


def numbers(text: str) -> list[tuple[float, str]]:
    return [(float(m[1]), m[2].replace("mm2", "mm²")) for m in _NUMBER.finditer(text)]


def unproven(text: str, cited: list[Answer]) -> list[str]:
    """Lengths, areas and shares in ``text`` that none of the cited answers holds. Rounding to what was written is allowed."""
    known = [n for a in cited for n in a.numbers]
    out = []
    for m in _NUMBER.finditer(text):
        v, unit = float(m[1]), m[2].replace("mm2", "mm²")
        half = 0.5 * 10 ** -len(m[1].partition(".")[2]) + 1e-9
        if not any(u == unit and abs(v - k) <= half for k, u in known):
            out.append(m[0])
    return out


_XY = r"(-?\d+(?:\.\d+)?)"
_PAIR = re.compile(rf"(?<![\w.,-]){_XY},{_XY}(?![\w,]|\.\d)")  # 162.1,122.6
_IN_BRACKETS = re.compile(rf"\({_XY}\s*(?:mm)?\s*,\s*{_XY}\s*(?:mm)?\)")  # (162.1, 122.6)
_TO = r"\s*(?:mm)?\s*(?:to|-|–|\.\.)\s*"
_RANGE = re.compile(rf"\bx\s*(?:=|:|from|about)?\s*{_XY}{_TO}{_XY}\D{{0,25}}?\by\s*(?:=|:|from|about)?\s*{_XY}{_TO}{_XY}", re.I)  # x 100 to 160 and y 25 to 45
_ANY_PAIR = re.compile(rf"(?<![\d.]){_XY},{_XY}")


def _half(s: str) -> float:
    return 0.5 * 10 ** -len(s.partition(".")[2])


def unseen(text: str, cited: list[Answer]) -> list[str]:
    """Places in ``text`` that none of the cited answers looked at. A point may also be one that stands in an answer, such as a via or a pad;
    a rectangle has to lie within one that was asked about."""
    regions = [a.region.buffer(0.1) for a in cited if a.region is not None]
    known = [(float(m[1]), float(m[2])) for a in cited for m in _ANY_PAIR.finditer(a.text)]
    out = []
    for m in _RANGE.finditer(text):
        x0, x1, y0, y1 = map(float, m.groups())
        if not any(r.covers(box(*sorted_box(x0, y0, x1, y1))) for r in regions):
            out.append(f"x {m[1]} to {m[2]}, y {m[3]} to {m[4]}")
    points = {(m.start(1), m[1], m[2]) for m in _IN_BRACKETS.finditer(text)} | {(m.start(1), m[1], m[2]) for m in _PAIR.finditer(text) if "." in m[1] + m[2]}
    for _, a, b in sorted(points):
        x, y = float(a), float(b)
        stands = any(abs(x - u) <= _half(a) + 0.05 + 1e-9 and abs(y - v) <= _half(b) + 0.05 + 1e-9 for u, v in known)  # both may be rounded
        if not stands and not any(r.covers(Point(x, y)) for r in regions):
            out.append(f"{a},{b}")
    return list(dict.fromkeys(out))


def islands(ex: Explorer, net: str) -> int:
    """Into how many pieces that are not joined the pads of this net fall."""
    n = ex.ways.net(net)
    pads = ex.facts.pads[net]
    if len(pads) < 2:
        return 1
    n.joined(ex.board, id(pads[0]), id(pads[1]))
    at = {p[0]: k for k, p in enumerate(n.posts)}
    return len({int(n._island[at[id(p)]]) for p in pads if id(p) in at})

