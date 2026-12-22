"""Plane pieces: which copper of a ground or power pour is really joined on one layer.

This only describes the copper. Many pieces are not a fault (other layers may join them) and one
piece can still have a long slot in it, so nothing here says whether a layer is any good.

- **Piece.** Pour copper of one net on one layer that is joined on that layer: by the fill itself, by
  tracks of the net (arcs included), or by its pads and via rings, which are copper there too. Copper closer than ``TOUCH_MM`` counts as touching: the
  fills of two zones of one net meet edge to edge, and polygon rounding leaves hairline gaps there.
- **Tie.** A via or plated pad of the net that belongs to the piece (it touches its fill, tracks or
  pads) and, on another layer it reaches, touches other copper of the net: a fill, a track, another
  pad, or a via stacked on it. A via that ends in nothing ties nothing. One that ends in a small
  scrap still counts; where that scrap leads is not followed.
- **Through.** Where fills or tracks are joined only by a pad or via ring, the piece names it: that is a
  thin joint, often just the thermal spokes. ``board.py`` does not read KiCad's option to leave unused
  rings out, so a ring that is really missing on a layer is taken to be there.
- **Not filled.** A net with an unfilled zone on the layer is not counted there at all.
"""

from __future__ import annotations

from shapely.geometry import Point
from shapely.ops import unary_union
from shapely.strtree import STRtree

from .analysis import unfilled_zones
from .board import Board, net_bridges, via_layers

TOUCH_MM = 0.01  # own choice: twice KiCad's 0.005 mm arc error, a tenth of the smallest usual clearance
MIN_PIECE_MM2 = 5.0  # own choice: smaller pieces are counted but not told apart
OTHER_NET_SHARE = 0.10  # own choice: a net that is neither ground nor power counts from this share of the board area
WEAK_TIES = 1  # pieces with this many ties or fewer are outlined
N_COLOURS = 7  # the web view has this many
NEAR_MM = 1.5  # own choice: pieces this close get different colours


def _groups(n: int, pairs) -> list[int]:
    """Group number per item after joining ``pairs``."""
    up = list(range(n))

    def root(i: int) -> int:
        while up[i] != i:
            up[i] = up[up[i]]
            i = up[i]
        return i

    for a, b in pairs:
        up[root(a)] = root(b)
    return [root(i) for i in range(n)]


def _touching(big: list, small: list, within: float = TOUCH_MM) -> list[tuple[int, int]]:
    """Index pairs (big, small) no further apart than ``within``."""
    if not big or not small:
        return []
    return list(zip(*STRtree(small).query(big, predicate="dwithin", distance=within).tolist()))


class PlanePieces:
    """Pieces per layer of one board, worked out when asked for and kept."""

    def __init__(self, board: Board, roles: dict[str, str]) -> None:
        self.board = board
        self.roles = roles  # net -> role name
        self._layers: dict[str, dict] = {}
        self._copper: dict[tuple[str, str], tuple[list, list]] = {}
        self._reach: dict[tuple[str, str], set[int]] = {}
        self._posts: dict[str, list[tuple[int, tuple, list[str], object, str]]] = {}
        self._unfilled: list | None = None
        # position of every item in the lists the web view draws (board_view.board_geometry)
        self.fills: dict[str, list[tuple[str, object]]] = {l: [] for l in board.copper_layers}
        for z in board.zones:
            if not z.keepout:
                for l, polys in z.fills.items():
                    if l in self.fills:
                        self.fills[l] += [(z.net, p) for p in polys]
        self.tracks: dict[str, list] = {l: [] for l in board.copper_layers}
        for t in board.tracks:
            self.tracks[t.layer].append(t)
        links = net_bridges(board)
        self.links = {n: [{"ref": b.ref, "kind": b.kind, "nets": [x for x in b.nets if x != n]} for b in links if n in b.nets]
                      for b in links for n in b.nets}

    def posts(self, net: str) -> list[tuple[int, tuple, list[str], object, str]]:
        """Vias and plated pads of a net: (id, centre, layers, copper outline, name)."""
        if net not in self._posts:
            b = self.board
            out = [(id(v), v.at, via_layers(b, v), Point(v.at).buffer(v.size / 2), f"via at {v.at[0]:.1f}, {v.at[1]:.1f}") for v in b.vias if v.net == net]
            out += [(id(p), p.at, p.layers, p.poly, f"{p.footprint}.{p.number}") for p in b.pads if p.net == net and p.kind == "thru_hole" and len(p.layers) > 1]
            self._posts[net] = out
        return self._posts[net]

    def _other_copper(self, net: str, layer: str) -> tuple[list, list]:
        """Shapes of the net on a layer that a tie can lead to, and whose they are (None: not a post)."""
        key = (net, layer)
        if key not in self._copper:
            shapes = [p for n, p in self.fills[layer] if n == net]
            shapes += [t.line.buffer(t.width / 2) for t in self.tracks[layer] if t.net == net]
            owner: list = [None] * len(shapes)
            full = len(self.board.copper_layers)
            for p in self.board.pads:
                if p.net == net and layer in p.layers:
                    shapes.append(p.poly)
                    owner.append(id(p))
            for i, _, layers, ring, _ in self.posts(net):
                if layer in (layers[0], layers[-1]) and len(layers) < full:  # a blind or buried via may be stacked on another
                    shapes.append(ring)
                    owner.append(i)
            self._copper[key] = shapes, owner
        return self._copper[key]

    def _reaches(self, net: str, layer: str) -> set[int]:
        """The posts of the net that touch other copper of it on this layer."""
        key = (net, layer)
        if key not in self._reach:
            shapes, owner = self._other_copper(net, layer)
            posts = [p for p in self.posts(net) if layer in p[2]]
            self._reach[key] = {posts[b][0] for a, b in _touching(shapes, [p[3] for p in posts]) if owner[a] != posts[b][0]}
        return self._reach[key]

    def _nets(self, layer: str) -> tuple[list[str], set[str]]:
        """The nets to show on a layer, most copper first, and those with an unfilled zone there."""
        area: dict[str, float] = {}
        for net, p in self.fills[layer]:
            area[net] = area.get(net, 0.0) + p.area
        if self._unfilled is None:
            self._unfilled = unfilled_zones(self.board)
        empty = set()
        for z, l, free in self._unfilled:
            if l == layer:
                empty.add(z.net)
                area[z.net] = area.get(z.net, 0.0) + free.area
        whole = self.board.outline.area if self.board.outline is not None else sum(area.values())
        nets = [n for n in area if n and (self.roles.get(n) in ("ground", "power") or area[n] > OTHER_NET_SHARE * whole)]
        return sorted(nets, key=lambda n: (-area[n], n)), empty

    @staticmethod
    def _joints(n_fills: int, n: int, total: int, pairs) -> list[int]:
        """The rings (items ``n`` and up) that hold together fills which the fills and tracks (the items
        before them) do not join by themselves. A dead-end track on a ring does not make it a joint."""
        group = _groups(total, [(a, b) for a, b in pairs if a < n and b < n] + [(a, b) for a, b in pairs if a >= n and b >= n])
        poured = {group[i] for i in range(n_fills)}
        links: dict[int, set[int]] = {}
        for a, b in pairs:
            if a >= n > b:
                links.setdefault(group[a], set()).add(group[b])
                links.setdefault(group[b], set()).add(group[a])
        while ends := [g for g, to in links.items() if len(to) < 2 and g not in poured]:
            for g in ends:
                for to in links.pop(g):
                    if to in links:
                        links[to].discard(g)
        touches = {a for a, b in pairs if a >= n > b}
        return [i for i in range(n, total) if i in touches and group[i] in links]

    def _net_pieces(self, layer: str, net: str) -> list[dict]:
        fill_ix = [i for i, (n, _) in enumerate(self.fills[layer]) if n == net]
        track_ix = [i for i, t in enumerate(self.tracks[layer]) if t.net == net]
        fills = [self.fills[layer][i][1] for i in fill_ix]
        items = fills + [self.tracks[layer][i].line.buffer(self.tracks[layer][i].width / 2) for i in track_ix]
        n = len(items)
        posts = [p for p in self.posts(net) if layer in p[2]]
        own = {p[0] for p in posts}
        flat = [p for p in self.board.pads if p.net == net and layer in p.layers and id(p) not in own]
        names = [p[4] for p in posts] + [f"{p.footprint}.{p.number}" for p in flat]
        items += [p[3] for p in posts] + [p.poly for p in flat]
        # a big fill is only fast to measure from (it is prepared), so it is never on the "small" side of a track or ring
        k = len(fills)
        pairs = _touching(fills, items) + [(a + k, b + k) for a, b in _touching(items[k:], items[k:])]
        pairs += [(b, a) for a, b in pairs]
        group = _groups(len(items), pairs)
        poured = {group[i] for i in range(len(fills))}  # tracks and pads alone are not a piece of the pour
        ties: dict[int, list[int]] = {}
        for k, p in enumerate(posts):
            if group[n + k] in poured and any(p[0] in self._reaches(net, o) for o in p[2] if o != layer):
                ties.setdefault(group[n + k], []).append(k)
        through = self._joints(len(fills), n, len(items), pairs)
        out = []
        for g in sorted(poured):
            mine = [i for i in range(len(fills)) if group[i] == g]
            shape = fills[mine[0]] if len(mine) == 1 else unary_union([fills[i] for i in mine])
            out.append({
                "net": net,
                "area": shape.area,
                "ties": len(ties.get(g, ())),
                "tie_at": [[round(c, 3) for c in posts[k][1]] for k in ties.get(g, ())],
                "through": list(dict.fromkeys(names[i - n] for i in through if group[i] == g)),
                "fills": [fill_ix[i] for i in mine],
                "tracks": [track_ix[i - len(fills)] for i in range(len(fills), n) if group[i] == g],
                "bbox": [round(c, 3) for c in shape.bounds],
                "shape": shape,
            })
        return sorted(out, key=lambda p: -p["area"])

    def layer(self, layer: str) -> dict:
        """What is joined on one layer: {"nets": [...], "pieces": [...]}, both largest first.
        ``pieces`` holds those of ``MIN_PIECE_MM2`` or more; each net says how many smaller ones it has."""
        if layer in self._layers:
            return self._layers[layer]
        nets, shown = [], []
        names, empty = self._nets(layer)
        for net in names:
            row = {"net": net, "role": self.roles.get(net, "other"), "filled": net not in empty, "links": self.links.get(net, [])}
            nets.append(row)
            if net in empty:
                continue
            pieces = self._net_pieces(layer, net)
            total = sum(p["area"] for p in pieces)
            for p in pieces:
                p["share"] = round(p["area"] / total, 4) if total else 0.0
            big = [p for p in pieces if p["area"] >= MIN_PIECE_MM2]
            row.update(area=round(total, 1), pieces=len(big), smaller=len(pieces) - len(big), largest=pieces[0]["share"] if pieces else 0.0,
                       weak=sum(p["ties"] <= WEAK_TIES for p in big), ties=big[0]["ties"] if big else 0)
            shown += big
        shown.sort(key=lambda p: -p["area"])
        shapes = [p.pop("shape") for p in shown]
        near: list[set[int]] = [set() for _ in shown]
        for a, b in _touching(shapes, shapes, NEAR_MM):
            if a != b:
                near[a].add(b)
        for i, p in enumerate(shown):
            # colours go round in order of size, skipping what a neighbour already has
            taken = {shown[j]["colour"] for j in near[i] if j < i}
            turn = [(i + k) % N_COLOURS for k in range(N_COLOURS)]
            p["colour"] = next((c for c in turn if c not in taken), turn[0])
            p["area"] = round(p["area"], 2)
        self._layers[layer] = {"nets": nets, "pieces": shown}
        return self._layers[layer]
