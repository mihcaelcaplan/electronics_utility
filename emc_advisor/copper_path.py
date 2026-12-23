"""The shortest way between two pads of one net along the copper that is really there.

Extra information on a hot loop (feed.CopperLengths, GET /api/loops/copper): it changes no finding, rank or limit.

- **Copper.** On every layer the traces, pours, pads and via rings of the net, as one shape. It is cut into triangles, and the way
  is searched from triangle to triangle, and from layer to layer through vias and plated pads. Then it is pulled tight inside the
  triangles it passes, so it runs straight across open copper and close around holes and gaps.
- **Length.** In the plane of the board, from pad centre to pad centre. Layer changes are counted and their depth is given apart;
  the search adds the depth, so that it does not dive for nothing.
- **What it is not.** The shortest way is not where the current runs. Over a plane, fast current goes back right under the trace that
  carries it there. So where a ground plane can carry the return (``carried_by_plane``), no length is given, and the reason is.
  Elsewhere the length is the least the current has to run on this net; it may well close through another part instead.
- **Not joined** means that no copper of the net leads from one pad to the other. While a zone of the net is not filled nobody can tell.
"""

from __future__ import annotations

import hashlib
import heapq
import math
from dataclasses import dataclass, field

import numpy as np
import shapely
from shapely.geometry import LineString, Point

from .board import Board, Pad, via_layers
from .findings import Context, fill_small_holes
from .planes import _groups

TOUCH_MM = 0.01  # own choice, as in planes.py: copper this close counts as touching
SMOOTH_MM = 0.01  # own choice: outlines are simplified by no more than this
STEP_MM = 1.0  # own choice: the search may cross a long side of a triangle at points this far apart
END_VIA_MM = 2.0  # own choice, not from a source: a via this close to a pad's edge brings its current to the plane; a farther one is a detour of its own
SOLID = 0.95  # own choice: so much of the way between the two ends has to have the plane under it
NEARER_FROM_MM = 2.0  # own choice: from this much detour on, the other pads of the two parts are tried too
NEARER_TRIES = 6  # own choice: so many pairs of them, the closest first
SHOW_MM, SHOW_TIMES = 5.0, 1.2  # own choice, not from a source: a loop is only told to be longer along the copper from here on, both together


@dataclass
class Way:
    """From one pad to another along the copper."""

    joined: bool
    length: float = 0.0  # mm in the plane of the board
    straight: float = 0.0  # mm from centre to centre
    vias: int = 0  # layer changes
    depth: float = 0.0  # mm through the board, all changes together
    runs: list[tuple[str, list[tuple[float, float]]]] = field(default_factory=list)  # the drawn way: (layer, points), one after the other
    why: str = ""  # why there is none, or why its length says nothing


class _Net:
    """What copper a net has, by layer, with its bounds."""

    def __init__(self, board: Board, net: str, step=lambda: None) -> None:
        self.name, self._island, self.step = net, None, step
        fills: dict[str, list] = {l: [] for l in board.copper_layers}
        for z in board.zones:
            if z.net == net and not z.keepout:
                for l, gs in z.fills.items():
                    if l in fills:
                        fills[l] += [g for g in gs if g is not None and not g.is_empty]
        self.fills = {l: np.array(gs, object) for l, gs in fills.items()}
        self.tracks = {}
        for l in board.copper_layers:
            step()
            ts = [t for t in board.tracks if t.net == net and t.layer == l]
            self.tracks[l] = np.array([t.line for t in ts], object), np.array([t.width / 2 for t in ts])
        self.vias = [v for v in board.vias if v.net == net]
        self.posts = [(id(v), v.at, via_layers(board, v), v.size / 2, None) for v in self.vias]
        self.posts += [(id(p), p.center, p.layers, 0.0, p.poly) for p in board.pads if p.net == net and not p.poly.is_empty]
        self.boxes = shapely.bounds(np.array([poly if poly is not None else Point(at).buffer(r, quad_segs=1) for _, at, _, r, poly in self.posts], object)).reshape(-1, 4)
        every = [*(g for gs in self.fills.values() for g in gs), *(g for gs, _ in self.tracks.values() for g in gs)]
        b = [shapely.bounds(np.array(every, object)).reshape(-1, 4), self.boxes]
        b = np.concatenate(b) if every else self.boxes
        self.bounds = (*b[:, :2].min(axis=0), *b[:, 2:].max(axis=0)) if len(b) else (0, 0, 0, 0)

    def joined(self, board: Board, a: int, b: int) -> bool:
        """Does any copper lead from one post to another, wherever it runs? Told from what touches what, without a way."""
        if self._island is None:
            index = {l: k for k, l in enumerate(board.copper_layers)}
            shapes, on = [g for l in index for g in self.fills[l]], [(k,) for l, k in index.items() for _ in self.fills[l]]
            big = len(shapes)
            for l, k in index.items():
                self.step()
                lines, half = self.tracks[l]
                shapes += list(shapely.buffer(lines, half)) if len(lines) else []
                on += [(k,)] * len(lines)
            first = len(shapes)
            for _, at, ls, r, poly in self.posts:
                shapes.append(Point(at).buffer(r) if poly is None else poly)
                on.append(tuple(index[l] for l in ls if l in index))
            bits = np.array([sum(1 << k for k in ks) for ks in on], dtype=np.int64)
            self.step()
            # a big fill is only fast to measure from, so it is always the one that asks
            i, j = (np.concatenate(x) for x in zip(*(shapely.STRtree(shapes[k:]).query(shapes[k:n], predicate="dwithin", distance=TOUCH_MM) + k
                                                     for k, n in ((0, big), (big, len(shapes))) if n > k)))
            ok = (i != j) & ((bits[i] & bits[j]) != 0)
            self._island = _groups(len(shapes), zip(i[ok].tolist(), j[ok].tolist()))[first:]
        at = {p[0]: k for k, p in enumerate(self.posts)}
        return a in at and b in at and self._island[at[a]] == self._island[at[b]]


def _within(boxes: np.ndarray, box: tuple, wider=0.0) -> np.ndarray:
    x0, y0, x1, y1 = box
    return (boxes[:, 0] - wider <= x1) & (boxes[:, 2] + wider >= x0) & (boxes[:, 1] - wider <= y1) & (boxes[:, 3] + wider >= y0)


class Window:
    """The copper of one net inside a box, ready to be searched."""

    def __init__(self, board: Board, net: _Net, box: tuple[float, float, float, float]) -> None:
        self.net, self.step, cu = net.name, net.step, board.copper_layers
        gaps = _depths(board)
        posts = [net.posts[i] for i in np.flatnonzero(_within(net.boxes, box))]
        self.post = {p[0]: k for k, p in enumerate(posts)}
        # one shape per layer; fills that meet edge to edge are joined
        tri, layer = [], []
        for k, l in enumerate(cu):
            self.step()
            gs = net.fills[l]
            if len(gs):
                gs = shapely.get_parts(shapely.clip_by_rect(gs[_within(shapely.bounds(gs), box)], *box))
                gs = gs[(shapely.get_type_id(gs) == 3) & ~shapely.is_empty(gs)]
                gs = shapely.buffer(gs, TOUCH_MM / 2, join_style="mitre") if len(gs) > 1 else gs
            lines, half = net.tracks[l]
            if len(lines):
                near = _within(shapely.bounds(lines), box, half)
                gs = np.r_[gs, shapely.buffer(lines[near], half[near], quad_segs=3)]
            rings = [(at, r) for _, at, ls, r, poly in posts if poly is None and l in ls]
            gs = np.r_[gs, shapely.buffer(shapely.points([at for at, _ in rings]), [r for _, r in rings], quad_segs=3)] if rings else gs
            pads = [poly for *_, ls, _, poly in posts if poly is not None and l in ls]
            gs = np.r_[gs, np.array(pads, object)] if pads else gs
            if not len(gs):
                continue
            self.step()
            whole = shapely.get_parts(shapely.simplify(shapely.union_all(gs), SMOOTH_MM))
            whole = whole[(shapely.get_type_id(whole) == 3) & ~shapely.is_empty(whole)]
            if not len(whole):
                continue
            ts = shapely.get_parts(shapely.constrained_delaunay_triangles(whole))
            tri.append(shapely.get_coordinates(ts).reshape(-1, 4, 2)[:, :3])
            layer.append(np.full(len(ts), k))
        self.cu, self.z = cu, [gaps[l] for l in cu]
        if not tri:
            self.nodes_of = [{} for _ in posts]
            return
        self.step()
        xy, layer = np.concatenate(tri), np.concatenate(layer)
        u, w = xy[:, 1] - xy[:, 0], xy[:, 2] - xy[:, 0]
        turn = u[:, 0] * w[:, 1] - u[:, 1] * w[:, 0] < 0
        xy[turn] = xy[turn][:, ::-1]  # all the same way round
        n = len(xy)
        key = np.c_[np.repeat(layer, 3), np.round(xy.reshape(-1, 2) * 1e6).astype(np.int64)]
        _, corner = np.unique(key, axis=0, return_inverse=True)
        corner = corner.reshape(n, 3)
        a, b = corner, np.roll(corner, -1, axis=1)
        sides = np.sort(np.stack([a, b], axis=2).reshape(-1, 2), axis=1)
        _, first, side, count = np.unique(sides[:, 0] * (int(corner.max()) + 1) + sides[:, 1], return_index=True, return_inverse=True, return_counts=True)
        self.step()
        # points to cross at: some on every side that two triangles share
        ends = np.stack([xy, np.roll(xy, -1, axis=1)], axis=2).reshape(-1, 2, 2)[first]
        shared = np.flatnonzero(count == 2)
        many = np.maximum(1, np.ceil(np.linalg.norm(ends[shared, 1] - ends[shared, 0], axis=1) / STEP_MM).astype(int))
        edge = np.repeat(shared, many)
        start = np.repeat(np.cumsum(many) - many, many)
        t = ((np.arange(len(edge)) - start) + 0.5) / np.repeat(many, many)
        pts = ends[edge, 0] + (ends[edge, 1] - ends[edge, 0]) * t[:, None]
        by_side: list[list[int]] = [[] for _ in range(len(first))]
        for node, e in enumerate(edge.tolist()):
            by_side[e].append(node)
        side = side.reshape(n, 3)
        self.step()
        self.tri_nodes = [[q for e in es for q in by_side[e]] for es in side.tolist()]
        self.node_tris: list[list[int]] = [[] for _ in range(len(edge))]
        for k, qs in enumerate(self.tri_nodes):
            for q in qs:
                self.node_tris[q].append(k)
        self.step()
        self.at, self.edge, self.xy, self.side, self.layer = pts.tolist(), edge.tolist(), xy, side, layer.tolist()
        # posts: one node per layer, in the triangle under the centre
        self.nodes_of: list[dict[int, int]] = [{} for _ in posts]
        self.post_of: dict[int, tuple[int, int]] = {}
        tree = shapely.STRtree(shapely.polygons(xy))
        self.index = {l: k for k, l in enumerate(cu)}
        want = [(k, self.index[l], at) for k, (_, at, ls, *_) in enumerate(posts) for l in ls]
        if want:
            q, hit = tree.query(shapely.points([at for *_, at in want]), predicate="dwithin", distance=TOUCH_MM)
            lay = np.array([w[1] for w in want])
            ok = lay[q] == layer[hit]
            for i, h in zip(q[ok].tolist(), hit[ok].tolist()):
                k, l, at = want[i]
                if l not in self.nodes_of[k]:
                    node = len(self.at)
                    self.at.append(list(at))
                    self.edge.append(-1)
                    self.node_tris.append([])
                    self.nodes_of[k][l] = node
                    self.post_of[node] = (k, l)
                self.node_tris[self.nodes_of[k][l]].append(h)
                self.tri_nodes[h].append(self.nodes_of[k][l])

    def way(self, a: Pad, b: Pad) -> Way:
        straight = math.dist(a.center, b.center)
        ka, kb = self.post.get(id(a)), self.post.get(id(b))
        starts, goals = (self.nodes_of[ka] if ka is not None else {}), (self.nodes_of[kb] if kb is not None else {})
        path = self._search(list(starts.values()), set(goals.values()), b.center) if starts and goals else None
        if path is None:
            return Way(False, straight=straight, why=f"no copper of {self.net} leads from one pad to the other")
        out = Way(True, straight=straight)
        run = [path[0]]
        for node, tri in path[1:]:
            if tri < 0:  # a change of layer
                self._add(out, run)
                (_, l0), (_, l1) = self.post_of[run[-1][0]], self.post_of[node]
                out.vias += 1
                out.depth += abs(self.z[l1] - self.z[l0])
                run = [(node, -1)]
            else:
                run.append((node, tri))
        self._add(out, run)
        return out

    def _add(self, out: Way, run: list[tuple[int, int]]) -> None:
        if len(run) < 2:
            return
        pts = self._tight(run)
        out.runs.append((self.cu[self.layer[run[1][1]]], pts))
        out.length += sum(math.dist(p, q) for p, q in zip(pts, pts[1:]))

    def _search(self, starts: list[int], goals: set[int], to: tuple[float, float]) -> list[tuple[int, int]] | None:
        """The nodes of the shortest way, each with the triangle through which it was reached (-1: through a via)."""
        at, tri_nodes, node_tris, z = self.at, self.tri_nodes, self.node_tris, self.z
        dist, heap, came, done = dict.fromkeys(starts, 0.0), [], {}, set()
        tx, ty = to
        hypot = math.hypot
        for s in starts:
            heap.append((hypot(at[s][0] - tx, at[s][1] - ty), s))
        heapq.heapify(heap)
        while heap:
            _, u = heapq.heappop(heap)
            if u in done:
                continue
            done.add(u)
            if len(done) % 256 == 0:
                self.step()
            if u in goals:
                path = [(u, -1)]
                while u in came:
                    u, t = came[u]
                    path[-1] = (path[-1][0], t)
                    path.append((u, -1))
                return path[::-1]
            d, (x, y) = dist[u], at[u]
            post = u in self.post_of
            for t in () if post and u in came and came[u][1] >= 0 else node_tris[u]:  # at a via the way changes layer; else it need not go there
                for v in tri_nodes[t]:
                    if v in done:
                        continue
                    vx, vy = at[v]
                    e = d + hypot(vx - x, vy - y)
                    if e < dist.get(v, math.inf) - 1e-12:
                        dist[v], came[v] = e, (u, t)
                        heapq.heappush(heap, (e + hypot(vx - tx, vy - ty), v))
            if post:
                k, l = self.post_of[u]
                for l2, v in self.nodes_of[k].items():
                    if v not in done and (e := d + abs(z[l2] - z[l])) < dist.get(v, math.inf) - 1e-12:
                        dist[v], came[v] = e, (u, -1)
                        heapq.heappush(heap, (e + hypot(x - tx, y - ty), v))
        return None

    def _tight(self, run: list[tuple[int, int]]) -> list[tuple[float, float]]:
        """The shortest line from the first to the last point through the sides that ``run`` crosses (the funnel algorithm)."""
        gates = []
        for (u, t), (_, t2) in zip(run[1:], run[2:]):
            if t != t2:  # else it only went along inside one triangle
                k = self.side[t].tolist().index(self.edge[u])
                p, q = self.xy[t][k].tolist(), self.xy[t][(k + 1) % 3].tolist()
                gates.append((q, p))  # left, right
        first, last = tuple(self.at[run[0][0]]), tuple(self.at[run[-1][0]])
        gates.append((last, last))
        cross = lambda a, b, c: (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])  # noqa: E731
        out, tip, left, right, il, ir, i = [first], first, first, first, -1, -1, 0
        while i < len(gates):
            l, r = gates[i]
            if cross(tip, right, r) >= 0:  # the right side comes in
                if tip == right or cross(tip, left, r) < 0:
                    right, ir = r, i
                else:  # it crossed the left one: the way bends there
                    out.append(tuple(left))
                    tip, i = left, il + 1
                    left = right = tip
                    il = ir = i - 1
                    continue
            if cross(tip, left, l) <= 0:
                if tip == left or cross(tip, right, l) > 0:
                    left, il = l, i
                else:
                    out.append(tuple(right))
                    tip, i = right, ir + 1
                    left = right = tip
                    il = ir = i - 1
                    continue
            i += 1
        out.append(last)
        return [p for p, q in zip(out, [None, *out]) if p != q]


def _depths(board: Board) -> dict[str, float]:
    """How deep each copper layer lies, the layers evenly spread. Only used to choose between ways, never shown."""
    cu = board.copper_layers
    return {l: board.thickness * k / max(len(cu) - 1, 1) for k, l in enumerate(cu)}


class Copper:
    """The copper of a board, worked out where it is asked for."""

    def __init__(self, board: Board, step=lambda: None) -> None:
        self.board, self.step = board, step  # ``step`` is called every so often; what it raises ends the work
        self._nets: dict[str, _Net] = {}
        self._tied: dict[int, list] = {}
        self._between: dict[tuple[int, int], tuple] = {}
        self._by_part: dict[tuple[str, str], list[Pad]] | None = None

    def net(self, name: str) -> _Net:
        if name not in self._nets:
            self._nets[name] = _Net(self.board, name, self.step)
        return self._nets[name]

    def way(self, a: Pad, b: Pad, limit: float = math.inf) -> Way:
        """The shortest way from ``a`` to ``b``. Only the copper around them is looked at: no way of a given length leaves the
        ellipse of that length around the two ends. If the way found is longer than that, a larger piece is looked at. With ``limit``
        a way that is longer may come back as not joined."""
        (ax, ay), (bx, by) = a.center, b.center
        straight = math.dist(a.center, b.center)
        if a.net != b.net:
            return Way(False, straight=straight, why="the two pads are not on one net")
        net = self.net(a.net)
        nx0, ny0, nx1, ny1 = net.bounds
        reach = min(straight * 1.3 + 3, limit)  # own choice: what most ways stay under
        while True:
            self.step()
            # half axes of the ellipse, put in a box
            c, major = straight / 2, reach / 2
            minor = math.sqrt(max(major * major - c * c, 0.0))
            ux, uy = ((bx - ax) / straight, (by - ay) / straight) if straight else (1.0, 0.0)
            hx, hy = math.hypot(major * ux, minor * uy), math.hypot(major * uy, minor * ux)
            mx, my = (ax + bx) / 2, (ay + by) / 2
            box = (mx - hx, my - hy, mx + hx, my + hy)
            all_of_it = box[0] <= nx0 and box[1] <= ny0 and box[2] >= nx1 and box[3] >= ny1
            w = Window(self.board, net, box).way(a, b)
            if all_of_it or reach >= limit or w.joined and w.length <= reach or not w.joined and not net.joined(self.board, id(a), id(b)):
                return w
            # known: it is no longer than what was found, so the next window is surely large enough
            reach = min(w.length + 1e-6 if w.joined else reach * 3, limit)

    def carried_by_plane(self, a: Pad, b: Pad, outward: set[str], under: list | None = None) -> str:
        """Why the return from ``a`` to ``b`` needs no length: a plane of their net, on a layer other than ``outward``, has a via to it
        close to each end, and it lies in one piece either straight between them or under ``under``, the way the current takes out.
        "" if there is none."""
        self.step()
        net = self.net(a.net)
        ends = [self._ties(net, p) for p in (a, b)]
        if not all(ends):
            return ""
        lines = [LineString(p) for p in under or () if len(p) > 1 and math.dist(p[0], p[-1]) + LineString(p).length > 1e-6]
        out = shapely.union_all(lines) if lines else None
        for l in self.board.copper_layers:
            fills = net.fills[l]
            if l in outward or not len(fills):
                continue
            here = [[(at, r) for at, ls, r in e if l in ls] for e in ends]
            if not all(here):
                continue
            xs, ys = zip(*(at for e in here for at, _ in e), *(q for x in lines for q in x.coords))
            box = (min(xs) - 3, min(ys) - 3, max(xs) + 3, max(ys) + 3)
            cut = shapely.get_parts(shapely.clip_by_rect(fills[_within(shapely.bounds(fills), box)], *box))
            cut = cut[(shapely.get_type_id(cut) == 3) & ~shapely.is_empty(cut)]
            for piece in shapely.get_parts(shapely.union_all(cut)) if len(cut) > 1 else cut:
                on = [[at for at, r in e if piece.distance(Point(at)) <= r + TOUCH_MM] for e in here]
                if not all(on):
                    continue
                whole = fill_small_holes(piece)
                ways = [LineString([p, q]) for p in on[0][:3] for q in on[1][:3]] + ([out] if out is not None else [])
                if any(w.length < 1e-6 or whole.intersection(w).length >= SOLID * w.length for w in ways):
                    return l
        return ""

    def _ties(self, net: _Net, pad: Pad) -> list[tuple]:
        """(centre, layers, radius) of the plated pad itself, or of the vias that sit on the copper around it, ``END_VIA_MM`` or closer."""
        key = id(pad)
        if key not in self._tied:
            self._tied[key] = self._find_ties(net, pad)
        return self._tied[key]

    def _find_ties(self, net: _Net, pad: Pad) -> list[tuple]:
        if len(pad.layers) > 1:
            x0, y0, x1, y1 = pad.poly.bounds
            return [(pad.center, pad.layers, max(x1 - x0, y1 - y0) / 2)]
        l, reach = pad.layers[0], pad.poly.buffer(END_VIA_MM)
        near = [(v.at, via_layers(self.board, v), v.size / 2) for v in net.vias if pad.poly.distance(Point(v.at)) <= END_VIA_MM]
        near = sorted((v for v in near if l in v[1]), key=lambda v: (math.dist(v[0], pad.center), v[0]))
        if not near:
            return []
        lines, half = net.tracks[l]
        ok = _within(shapely.bounds(lines), reach.bounds, half) if len(lines) else []
        parts = [pad.poly, *(shapely.buffer(lines[ok], half[ok]) if len(lines) else ()), *(shapely.clip_by_rect(net.fills[l], *reach.bounds) if len(net.fills[l]) else ()),
                 *(Point(at).buffer(r) for at, _, r in near)]
        own = next((g for g in shapely.get_parts(shapely.union_all(parts).intersection(reach.buffer(1))) if g.intersects(pad.poly)), None)
        return [v for v in near if own is not None and own.distance(Point(v[0])) < TOUCH_MM]

    def between_parts(self, a: Pad, b: Pad) -> tuple[Pad, Pad, Way]:
        """The way from ``a`` to ``b``; where it is a detour, the shortest from any pad of the one part to any of the other on this net:
        those pads are one inside the part, so a way around the board between two of them that lie far apart says nothing."""
        key = id(a), id(b)
        if key not in self._between:
            self._between[key] = self._shortest_between(a, b)
        return self._between[key]

    def _shortest_between(self, a: Pad, b: Pad) -> tuple[Pad, Pad, Way]:
        best, straight = (a, b, self.way(a, b)), math.dist(a.center, b.center)
        if best[2].joined and best[2].length - straight < NEARER_FROM_MM:
            return best
        if self._by_part is None:
            self._by_part = {}
            for p in self.board.pads:
                self._by_part.setdefault((p.footprint, p.net), []).append(p)
        pairs = sorted(((math.dist(p.center, q.center), i, j, p, q) for i, p in enumerate(self._by_part.get((a.footprint, a.net), [a]))
                        for j, q in enumerate(self._by_part.get((b.footprint, b.net), [b])) if (p is not a or q is not b) and p is not q), key=lambda x: x[:3])
        for d, _, _, p, q in pairs[:NEARER_TRIES]:
            if best[2].joined and (d >= best[2].length or best[2].length - straight < NEARER_FROM_MM):
                break
            w = self.way(p, q, best[2].length if best[2].joined else math.inf)
            if w.joined and (not best[2].joined or w.length < best[2].length):
                w.straight = min(straight, d)  # the detour is counted against the pads the loop is drawn with
                best = p, q, w
        return best


@dataclass
class Leg:
    net: str
    a: Pad
    b: Pad
    back: bool  # is it the return?
    way: Way
    moved: bool = False  # measured from other pads of the same parts, which are nearer along the copper
    asked: tuple = ()  # the pads of the loop it stands for
    plane: str = ""  # the layer of the plane that carries it; then ``way`` is empty


@dataclass
class LoopWay:
    """A loop along the copper. ``length`` is None where a number would mislead; ``code`` and ``why`` say why."""

    legs: list[Leg]
    inside: float  # mm through the parts, straight from pad to pad
    straight: float  # mm: the same loop with every leg straight
    length: float | None
    show: bool  # is the way so much longer that it is worth telling?
    code: str = ""  # "" | "plane" | "not_joined" | "not_filled"
    why: str = ""


def loop_way(copper: Copper, ring: list[Pad], returns: set[str], unfilled: set[str] = frozenset()) -> LoopWay:
    """The pads of a loop in current order, the nets its current comes back on, and the nets with a zone that is not filled."""
    pairs = list(zip(ring, [*ring[1:], ring[0]]))
    through = [(a, b) for a, b in pairs if a.footprint == b.footprint and a.net != b.net]
    legs: list[Leg] = []
    outward = {p.layers[0] for p in ring if len(p.layers) == 1}
    order = [(a, b) for a, b in pairs if (a, b) not in through]
    done: dict[int, Leg] = {}
    is_back = [a.net == b.net and a.net in returns for a, b in order]
    under = [[a.center, b.center] for a, b in through]
    for i, (a, b) in sorted(enumerate(order), key=lambda x: is_back[x[0]]):  # the way out first: the return is judged by what lies under it
        if is_back[i] and (l := copper.carried_by_plane(a, b, outward, under)):
            done[i] = Leg(a.net, a, b, True, Way(True, straight=math.dist(a.center, b.center)), plane=l)
            continue
        p, q, w = copper.between_parts(a, b)
        done[i] = Leg(a.net, p, q, is_back[i], w, moved=p is not a or q is not b, asked=(a, b))
        if not is_back[i]:
            under += [pts for _, pts in w.runs]
    legs = [done[i] for i in range(len(order))]
    inside = sum(math.dist(a.center, b.center) for a, b in through)
    straight = inside + sum(x.way.straight for x in legs)
    if gone := [x for x in legs if not x.way.joined]:
        open_ = sorted({x.net for x in gone} & unfilled)
        if open_:
            return LoopWay(legs, inside, straight, None, False, "not_filled", f"A zone on {', '.join(open_)} is not filled, so nobody can tell how the copper runs. Fill the zones in KiCad (B) and save.")
        x = gone[0]
        return LoopWay(legs, inside, straight, None, False, "not_joined", f"No copper on {x.net} joins {x.a.footprint} pin {x.a.number} to {x.b.footprint} pin {x.b.number}.")
    if x := next((x for x in legs if x.plane), None):
        return LoopWay(legs, inside, straight, None, False, "plane", f"The {x.net} plane on {x.plane} carries the return right under the loop, so its length along the copper says little.")
    length = inside + sum(x.way.length for x in legs)
    return LoopWay(legs, inside, straight, length, length - straight >= SHOW_MM and length >= SHOW_TIMES * straight)


def of_loops(ctx: Context, loops: list, known: dict | None = None, step=lambda: None) -> dict[str, dict]:
    """{loop id: ``as_data``} for the loops of ``loops.find_loops``, for the page. ``known``: see ``loop_ways``. Takes up to a few seconds
    on a large board, so it belongs behind the first answer to a save."""
    from .analysis import unfilled_zones  # it imports the finder, which may come to import this

    ask = lambda unfilled: loop_ways(ctx.board, [(l.id, l.ring, ctx.ground_nets | {l.return_net}) for l in loops if l.ring], unfilled, known, step)  # noqa: E731
    out = ask(set())
    if any((d["reason"] or {}).get("code") == "not_joined" for d in out.values()) and (empty := {z.net for z, _, _ in unfilled_zones(ctx.board)}):
        out = ask(empty)
    for l in loops:
        if l.missing and out.get(l.id, {}).get("show"):  # the way to a capacitor that is too far away to serve it says nothing more
            out[l.id] = out[l.id] | {"show": False, "text": "", "reason": {"code": "no_capacitor", "text": ""}}
    return out


def loop_ways(board: Board, loops: list[tuple[str, list[Pad], set[str]]], unfilled: set[str] = frozenset(), known: dict | None = None, step=lambda: None) -> dict[str, dict]:
    """{id: ``as_data``} for loops given as (id, ring, return nets). Give the same ``known`` at the next save: a loop whose nets have the
    same copper as before is not measured again."""
    copper, out, marks, fresh = Copper(board, step), {}, _marks(board, {p.net for _, ring, _ in loops for p in ring}, step), {}
    for id_, ring, returns in loops:
        if not ring:
            continue
        key = (tuple((p.uuid, p.footprint, p.number, p.net, p.center) for p in ring), tuple(sorted(returns & {p.net for p in ring})),
               tuple(marks[n] for n in sorted({p.net for p in ring})), tuple(sorted(unfilled & {p.net for p in ring})), tuple(board.copper_layers), board.thickness)
        d = (known or {}).get(key) or as_data(loop_way(copper, ring, returns, unfilled))
        fresh[key] = d
        if known is not None:
            known[key] = d  # kept if a newer save ends the work here
        out[id_] = d
    if known is not None:
        known.clear()
        known.update(fresh)
    return out


def _marks(board: Board, nets: set[str], step) -> dict[str, str]:
    """A mark for each net that changes with any of its copper."""
    sums = {n: hashlib.blake2b(digest_size=16) for n in nets}
    for z in board.zones:
        if z.net in sums and not z.keepout:
            for l, gs in z.fills.items():
                step()
                for g in gs:
                    sums[z.net].update(l.encode() + g.wkb)
    for t in board.tracks:
        if t.net in sums:
            sums[t.net].update(f"{t.layer}{t.width}".encode() + t.line.wkb)
    for v in board.vias:
        if v.net in sums:
            sums[v.net].update(f"{v.at}{v.size}{via_layers(board, v)}".encode())
    for p in board.pads:
        if p.net in sums:
            sums[p.net].update(f"{p.footprint}.{p.number}{p.layers}".encode() + p.poly.wkb)
    return {n: s.hexdigest() for n, s in sums.items()}


def as_data(w: LoopWay) -> dict:
    """What the page needs; see API.md."""
    r = lambda x: round(x, 2)  # noqa: E731
    pad = lambda p: {"ref": p.footprint, "number": p.number, "net": p.net, "at": [r(p.center[0]), r(p.center[1])], "layers": list(p.layers)}  # noqa: E731
    legs = [{"net": x.net, "from": pad(x.a), "to": pad(x.b), "return": x.back, "nearer_pads": x.moved, "joined": x.way.joined, "plane": x.plane or None, "straight": r(x.way.straight),
             "length": None if x.plane or not x.way.joined else r(x.way.length), "layer_changes": x.way.vias,
             "way": [{"layer": l, "points": [[r(a), r(b)] for a, b in pts]} for l, pts in x.way.runs]} for x in w.legs]
    text = f"Along the copper this loop is {w.length:.0f} mm, not {w.straight:.0f} mm." if w.show else w.why
    meet = None
    if back := [x for x in w.legs if x.back]:
        x = max(back, key=lambda x: x.way.length - x.way.straight)
        ls = [l for l, _ in x.way.runs]
        meet = {"net": x.net, "joined": x.way.joined, "on": [x.plane] if x.plane else sorted(set(ls), key=ls.index), "length": None if x.plane or not x.way.joined else r(x.way.length),
                "straight": r(x.way.straight), "at": [[r(a), r(b)] for (_, p), (_, _) in zip(x.way.runs, x.way.runs[1:]) for a, b in p[-1:]]}
    notes = [f"{p.footprint} is measured from pin {p.number} instead of pin {was.number}, which is farther along the copper. This assumes that the pins of {p.footprint} on {p.net} are joined inside the part."
             for x in w.legs if x.moved for p, was in ((x.a, x.asked[0]), (x.b, x.asked[1])) if p is not was]
    return {"show": w.show, "notes": list(dict.fromkeys(notes)), "length": None if w.length is None else r(w.length), "straight": r(w.straight), "inside_parts": r(w.inside), "text": text,
            "reason": {"code": w.code, "text": w.why} if w.code else None, "ground": meet, "legs": legs}
