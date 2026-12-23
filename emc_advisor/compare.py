"""What changed between two analyses of a board: worse, new, better, gone ("Since your last save").

``compare(before, after, before_board, after_board)`` takes two results of ``analysis.analyse`` and the
boards that came with them. A finding's id is a hash of its check and key, and keys are made of net
names and reference designators, so ids survive moved copper but not a renamed net or renumbered part.
Findings are therefore matched on ids translated through a before -> after map of parts and nets, and
what is left over is paired by check, subject and place.

Only copper should differ between the two runs. If the setup changed as well, the baseline must be run
again with the current one: ``Baseline.under`` does that, and ``compare`` lists what differs in
``setup_changed`` if it was not done.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import tempfile
import threading
import time
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import numpy as np
import shapely
from shapely.geometry import Point

from .analysis import analyse
from .board import Board, net_bridges, via_layers
from .project import Setup
from .roles import FAST_ROLES, PLANE_GAP_ROLES

TINY_SHARE = 0.05  # own choice (spec): a change under 5 % and under 0.1 of the unit is only counted
TINY_ABS = 0.1  # not for areas, see ``_tiny``
NEAR_MM = 5.0  # own choice: how far a finding may move and still be the same one, when its id changed
TOP_N = 10  # rows for findings in the overall top ten are marked
NOT_FOUND = 99.0  # the checks write 99 for "none found"
STITCH_NOISE_MM2 = 10.0  # the stitching check's own noise floor
OVERLAP_TOL_MM = 0.03  # copper this deep inside another net's fill is an overlap, not outline rounding
PAD_CORE_MM = 0.05  # how much of a pad, around its anchor, is tested against the fills

GROUPS = ("worse", "new", "better", "gone")
FAST_NOT_SWITCH = FAST_ROLES - {"switch_node"}
UNCHANGED_TEXT = "Nothing the advisor checks changed"
REFILL_TEXT = "Zones look unfilled since your edit: press B in KiCad, save."


# ---- which way is worse -------------------------------------------------------------------------


def _family(f: dict) -> str:
    """Two values are only comparable if they measure the same thing."""
    n = f["metric_name"]
    if n.startswith("length over a gap"):
        return "length over a gap"  # with or without the penalty for a reference change, both in mm of gap
    if n.startswith("distance to nearest") and n.endswith("via"):
        return "distance to nearest via"
    return n


_NO_LIMIT_UP = ("length", "distance", "area", "pin to")  # more of it is worse, where the finding has no limit


def worse_sign(f: dict) -> int:
    """+1 if a larger metric is worse, -1 if a smaller one is, 0 if unknown.

    A finding exists because its value is on the wrong side of its limit, so the side it is on gives
    the direction. Without a limit (or exactly on it) the metric's name decides."""
    if f["check"] == "isolation":
        return -1  # a distance to keep, not one to shorten
    v, limit = f["metric_value"], f.get("threshold")
    if limit is not None and v != limit:
        return 1 if v > limit else -1
    name = f["metric_name"]
    if name == "filter parts on net":
        return -1
    return 1 if any(w in name for w in _NO_LIMIT_UP) else 0


def _tiny(b: float, a: float, unit: str = "mm") -> bool:
    """Both must hold, as the spec says: 20.6 → 21.0 mm counts (2 %, but 0.4 mm).

    Areas depart from the spec: under 5 % is enough. 0.1 is a distance worth seeing in mm, but means
    nothing in mm²: a switch node of 248 mm² that lost 0.4 mm² got a row, and 13 of the 16 rows that
    were not real changes on the measured revisions were of this kind. Chosen after seeing those
    revisions, so it still has to hold on boards that were not used for it."""
    small = abs(a - b) < TINY_SHARE * max(abs(b), abs(a))
    return small and (unit == "mm²" or abs(a - b) < TINY_ABS)


def _ring_area(ring) -> float:
    return abs(sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(ring, ring[1:]))) / 2


def _extent(f: dict) -> tuple[float, str, float]:
    """(how much of the board has this problem, unit, smallest change that counts). The metric is the
    worst single place; one more via with the same fault does not move it."""
    ex = f.get("extra") or {}
    for k, unit in (("vias", "via"), ("pads", "pad")):
        if isinstance(ex.get(k), list):
            return len(ex[k]), unit, 1
    if f["check"] == "stitching":
        polys = [s["coords"] for s in f["shapes"] if s["type"] == "polygon" and s["style"] == "problem"]
        return sum(_ring_area(p[0]) - sum(map(_ring_area, p[1:])) for p in polys if p), "mm²", STITCH_NOISE_MM2
    return 0, "", math.inf


def _judge(b: dict, a: dict) -> tuple[str, str]:
    """("worse" | "better" | "ignored" | "unchanged", what the verdict rests on) for one matched pair."""
    vb, va = b["metric_value"], a["metric_value"]
    sign = worse_sign(a) if _family(a) == _family(b) else 0
    if not sign:  # the finding now measures something else (a missing capacitor became a loop area)
        if vb == va and _family(a) == _family(b):
            return "unchanged", "metric"
        d = a["severity"] - b["severity"]
        return ("ignored" if abs(d) < TINY_SHARE else "worse" if d > 0 else "better"), "severity"
    if vb != va and not _tiny(vb, va, a["metric_unit"]):
        return ("worse" if (va - vb) * sign > 0 else "better"), "metric"
    (nb, _, _), (na, _, step) = _extent(b), _extent(a)
    if abs(na - nb) >= step and abs(na - nb) >= TINY_SHARE * max(na, nb):
        return ("worse" if na > nb else "better"), "extent"
    return ("unchanged" if vb == va and nb == na else "ignored"), "metric"


# ---- names: parts and nets of the old board as the new one calls them ------------------------------


@dataclass
class Names:
    nets: dict[str, str]  # only those that changed
    refs: dict[str, str]

    def net(self, n: str) -> str:
        return self.nets.get(n, n)

    def ref(self, r: str) -> str:
        return self.refs.get(r, r)


def _by_uuid(footprints) -> dict:
    n = Counter(fp.uuid for fp in footprints if fp.uuid)
    return {fp.uuid: fp for fp in footprints if n.get(fp.uuid) == 1}


def match_names(before: Board | None, after: Board | None) -> Names:
    """Parts are followed by their id in the file, else by name, else by standing in the same place.
    Nets are followed by the pads they join, or by their copper if they have no matched pad."""
    if before is None or after is None:
        return Names({}, {})
    au = _by_uuid(after.footprints)
    pairs = [(fp, au[u]) for u, fp in _by_uuid(before.footprints).items() if u in au]
    left_b = {id(fp) for fp in before.footprints} - {id(b) for b, _ in pairs}
    left_a = {id(fp) for fp in after.footprints} - {id(a) for _, a in pairs}

    def rest(key) -> None:
        """Pair what is left where ``key`` is unique on both sides."""
        sides = []
        for fps, left in ((before.footprints, left_b), (after.footprints, left_a)):
            d: dict = {}
            for fp in fps:
                if id(fp) in left and (k := key(fp)):
                    d.setdefault(k, []).append(fp)
            sides.append({k: v[0] for k, v in d.items() if len(v) == 1})
        for k in sides[0].keys() & sides[1].keys():
            b, a = sides[0][k], sides[1][k]
            pairs.append((b, a))
            left_b.discard(id(b))
            left_a.discard(id(a))

    rest(lambda fp: fp.ref)
    rest(lambda fp: (fp.lib_id, fp.side, round(fp.at[0], 1), round(fp.at[1], 1)))
    refs = {b.ref: a.ref for b, a in pairs if b.ref and a.ref and b.ref != a.ref}

    votes: dict[str, Counter] = {}
    for b, a in pairs:
        pads: dict[str, set] = {}
        for p in a.pads:
            pads.setdefault(p.number, set()).add(p.net)
        for num, net in {(p.number, p.net) for p in b.pads if p.net}:
            for x in pads.get(num, ()):
                if x:
                    votes.setdefault(net, Counter())[x] += 1
    ends = lambda t: (t.layer, *sorted((round(x, 2), round(y, 2)) for x, y in (t.pts[0], t.pts[-1])))  # noqa: E731
    copper = {ends(t): t.net for t in after.tracks}
    unvoted: dict[str, Counter] = {}
    for t in before.tracks:
        if t.net and t.net not in votes and copper.get(ends(t)):
            unvoted.setdefault(t.net, Counter())[copper[ends(t)]] += 1
    votes |= unvoted
    came: dict[str, Counter] = {}
    for b, c in votes.items():
        for a, n in c.items():
            came.setdefault(a, Counter())[b] += n
    here, nets = set(after.nets), {}
    for b, c in votes.items():
        total = sum(c.values())
        if b in here and c[b] * 2 >= total:
            continue
        a, n = c.most_common(1)[0]
        if a != b and n * 2 > total and came[a].most_common(1)[0][0] == b:
            nets[b] = a
    return Names(nets, refs)


def _new_key(f: dict, names: Names) -> str:
    """The key this finding would have had under the new names."""
    key, check = f["key"], f["check"]
    if key.startswith("#") or key == "between:connectors":
        return key
    if check in ("hot_loop", "io_ground"):
        return names.ref(key)
    if check == "connector":
        ref, _, net = key.partition(":")
        return f"{names.ref(ref)}:{names.net(net)}"
    if key.startswith("decap:"):
        _, ref, net = key.split(":", 2)
        return f"decap:{names.ref(ref)}:{names.net(net)}"
    pre = "edge:" if key.startswith("edge:") else ""
    net = f["nets"][0] if f["nets"] and key[len(pre):].startswith(f["nets"][0]) else key[len(pre):]
    return pre + names.net(net) + key[len(pre) + len(net):]


# ---- pairing ------------------------------------------------------------------------------------


def _subject(f: dict, names: Names | None = None) -> tuple:
    """What the finding is about, without the part of its key that says how to fix it."""
    names = names or Names({}, {})
    check, key = f["check"], f["key"]
    if check in ("hot_loop", "io_ground"):
        return check, names.ref(key)
    if key.startswith("decap:"):  # one per chip: the key also names its worst pin's net, which may change
        return "decap", names.ref(key.split(":", 2)[1])
    return ("edge" if key.startswith("edge:") else check), *sorted(names.net(n) for n in f["nets"])


def _place(f: dict):
    """The geometry of the fault itself, without the context drawn around it."""
    out = []
    for s in f["shapes"]:
        if s["style"] != "problem":
            continue
        c = s["coords"]
        if s["type"] == "line" and len(c) > 1:
            out.append(shapely.LineString(c))
        elif s["type"] == "polygon" and c and len(c[0]) > 3:
            out.append(shapely.Polygon(c[0]))
        elif s["type"] == "circle":
            out.append(Point(c))
    return shapely.GeometryCollection(out)


def _cap_vias(f: dict) -> set[str]:
    """The signal vias of a "no stitching capacitor" finding. One net can have several, each for another pair of planes, and the key does not
    say which: the plain one goes to the next pair once the first is solved. A via lies between one pair, so the vias tell."""
    x = f.get("extra") or {}
    return {v["uuid"] for v in x.get("vias") or () if v.get("uuid")} if f["check"] == "return_via" and x.get("need") == "cap" else set()


def _other_planes(b: dict, a: dict, names: Names) -> bool:
    """Do two such findings want a capacitor between different pairs of planes? Not told if nets were renamed. Reports
    saved before the finding listed its planes name the pair in the title only."""
    if (old := (b.get("extra") or {}).get("planes")) and (new := (a.get("extra") or {}).get("planes")):
        return not names.nets and old != new
    pb, pa = (re.search(r" between the (.+) planes with no stitching cap", f["title"]) for f in (b, a))
    return bool(pb and pa and not names.nets and pb[1] != pa[1])


def _pair(before: list[dict], after: list[dict], names: Names) -> tuple[list[tuple[dict, dict, str]], list[dict], list[dict]]:
    """([(before, after, how)], left over before, left over after)."""
    by_key = {(f["check"], f["key"]): f for f in after}
    pairs, left, used = [], [], set()
    caps = [(a, v) for a in after if (v := _cap_vias(a))]
    for b in before:
        if mine := _cap_vias(b):  # like with like: only the same vias, or (below) others at the same place
            n, a = max(((len(mine & v), a) for a, v in caps if a["id"] not in used), key=lambda x: x[0], default=(0, None))
            if n:
                used.add(a["id"])
                pairs.append((b, a, "id" if a["key"] == b["key"] else "near"))
            else:
                left.append(b)
            continue
        a = by_key.get((b["check"], _new_key(b, names)))
        if a is not None and a["id"] not in used:
            used.add(a["id"])
            pairs.append((b, a, "id" if a["key"] == b["key"] else "renamed"))
        else:
            left.append(b)
    new = [a for a in after if a["id"] not in used]
    options = []
    for i, b in enumerate(left):
        for j, a in enumerate(new):
            if a["check"] != b["check"] or a["key"][:1] == "#" or b["key"][:1] == "#" or _subject(b, names) != _subject(a) or _other_planes(b, a, names):
                continue
            gb, ga = _place(b), _place(a)
            d = 0.0 if a["key"].startswith("decap:") else (math.inf if gb.is_empty or ga.is_empty else gb.distance(ga))
            if d <= NEAR_MM:
                options.append((d, i, j))
    ib, ja = set(), set()
    for d, i, j in sorted(options):
        if i not in ib and j not in ja:
            ib.add(i)
            ja.add(j)
            pairs.append((left[i], new[j], "near"))
    return pairs, [b for i, b in enumerate(left) if i not in ib], [a for j, a in enumerate(new) if j not in ja]


# ---- was it checked at all ----------------------------------------------------------------------


_STATUS = ("ran", "partial", "withheld", "failed")


def _coverage_check(f: dict) -> str:
    if f["check"] == "edge_decap":
        return "decoupling" if f["key"].startswith("decap:") else "edge"
    return f["check"]


def _split_names(text: str) -> set[str]:
    return {x for x in re.split(r", | and ", text) if x}


def _limits(entry: dict) -> dict[str, set[str] | None]:
    """{reason: the parts or nets it is about, or None for the whole check}."""
    out: dict[str, set[str] | None] = {}
    for why in entry["why"]:
        for part in why.split("; "):
            if m := re.match(r"(?P<n>[^:()]{1,200}): (?P<why>.+)$", part):
                out.setdefault(m["why"], set())
                if out[m["why"]] is not None:
                    out[m["why"]] |= _split_names(m["n"])
            elif m := re.match(r"(?P<why>.+) \((?P<n>[^()]+)\)$", part):
                out[m["why"]] = _split_names(m["n"])
            else:
                out[part] = None
    return out


def _coverage_fell(before: dict, after: dict) -> dict[str, list[tuple[str, set[str] | None]]]:
    """{check: [(new reason, the parts or nets it is about or None for all of them)]}."""
    old = {c["check"]: c for c in before["coverage"]["checks"]}
    out: dict[str, list] = {}
    for c in after["coverage"]["checks"]:
        was = old.get(c["check"], {"status": "ran", "why": []})
        lb, la = _limits(was), _limits(c)
        rows = []
        for why, about in la.items():
            if why not in lb:
                rows.append((why, about))
            elif about and lb[why] is not None and about - lb[why]:
                rows.append((why, about - lb[why]))
        if not rows and _STATUS.index(c["status"]) > _STATUS.index(was["status"]):
            rows.append(("; ".join(c["why"]) or c["status"], None))
        if rows:
            out[c["check"]] = rows
    return out


def _touches(f: dict, about: set[str], result: dict, board: Board | None) -> bool:
    """Is the finding about one of these parts or nets (as shown to the user), or next to one?"""
    roles = result["roles"]
    mine = set(f["nets"]) | set(f["refs"]) | {roles[n]["display"] for n in f["nets"] if n in roles}
    if mine & about or any(re.match(r"\d+ more$", x) for x in about):
        return True
    if board is None:
        return True  # cannot tell: do not call it gone
    nets = set(f["nets"]) | {p.net for fp in board.footprints if fp.ref in f["refs"] for p in fp.pads}
    grounds = {n for n, r in roles.items() if r["role"] in ("ground", "power")}
    return any(fp.ref in about and {p.net for p in fp.pads} & nets - grounds - {""} for fp in board.footprints)


# The roles a net must have for a check to look at it. The others do not depend on one net's role.
_ELIGIBLE = {
    "return_gap": PLANE_GAP_ROLES, "return_via": FAST_ROLES, "switch_node": {"switch_node"}, "edge": FAST_NOT_SWITCH, "stitching": {"ground"},
}


def _role_text(role: str) -> str:
    return role.replace("_", " ")


def _left_by_role(f: dict, net: str, here: dict, there: dict) -> str | None:
    """Why the other run did not look at this net: its role is not one the check covers."""
    ok = _ELIGIBLE.get(_coverage_check(f))
    if ok is None or f["key"].startswith("#"):
        return None
    a, b = here["roles"].get(f["nets"][0]), there["roles"].get(net)
    return b["role"] if a and b and a["role"] in ok and b["role"] not in ok else None


# ---- fills older than the copper ------------------------------------------------------------------


def stale_fills(board: Board, limit: int = 20) -> list[dict]:
    """Tracks, vias and pads that overlap another net's zone fill. KiCad's fill always keeps clear of
    them, so such a fill is older than the copper. ``[{"layer", "zone_net", "net", "item", "uuid", "at"}]``.

    Pads are tested near the middle of their copper (``Pad.center``). ``Pad.at`` is the hole, which can
    lie off the copper of a pad with an offset, where another net's fill is legal. Not seen: a trace that moved away and left its old
    channel behind (nothing overlaps then)."""
    ties = {b.ref for b in net_bridges(board) if b.kind != "0R"}  # these join nets on purpose
    fills: dict[str, list] = {}
    for z in board.zones:
        if not z.keepout:
            for l, polys in z.fills.items():
                fills.setdefault(l, []).extend((z.net, p) for p in polys)
    items: dict[str, list] = {l: [] for l in fills}  # layer: [(item, kind, index in ``shapes``)]
    segments, half = [], []  # every item as segments with half its width; an arc has several
    middle = []  # where each item is

    def add(x, kind: str, pts, r: float, layers) -> None:  # called for every item: it is most of the time taken here
        k, first, r = len(middle), len(segments), max(r - OVERLAP_TOL_MM, 0.001)
        if len(pts) == 2:
            (x0, y0), (x1, y1) = pts
            middle.append(((x0 + x1) / 2, (y0 + y1) / 2))
            segments.append((pts[0], pts[1]))
            half.append(r)
        elif len(pts) == 1:
            middle.append(pts[0])
            segments.append((pts[0], pts[0]))
            half.append(r)
        else:
            middle.append(pts[len(pts) // 2])
            segments.extend(zip(pts, pts[1:]))
            half.extend([r] * (len(pts) - 1))
        for l in layers:
            if (on := items.get(l)) is not None:
                for s in range(first, len(segments)):
                    on.append((x, kind, s, k))

    for t in board.tracks:
        add(t, "track", t.pts, t.width / 2, (t.layer,))
    for v in board.vias:  # an unused ring may be left out on any layer, the hole never is
        add(v, "via", [v.at], v.drill / 2 * math.sqrt(0.5), via_layers(board, v))
    for p in board.pads:
        if p.footprint not in ties and p.kind != "np_thru_hole":
            add(p, "pad", [p.center], PAD_CORE_MM + OVERLAP_TOL_MM, p.layers)
    if not segments:
        return []
    # as rectangles: buffering thousands of lines takes longer than all the rest
    ends, r = np.array(segments, dtype=float), np.array(half)[:, None]
    along = ends[:, 1] - ends[:, 0]
    size = np.hypot(*along.T)[:, None]
    along = np.where(size > 0, along / np.where(size > 0, size, 1), [1.0, 0.0])
    side = along[:, ::-1] * [-1, 1] * r
    cap = np.where(size > 0, 0.0, along * r)  # a point becomes a square
    p0, p1 = ends[:, 0] - cap, ends[:, 1] + cap
    shapes = shapely.polygons(np.stack([p0 + side, p1 + side, p1 - side, p0 - side, p0 + side], axis=1))
    out = []
    for l, group in items.items():
        if not group:
            continue
        tree = shapely.STRtree(shapes[[k for _, _, k, _ in group]])
        seen = set()
        for i, g in zip(*tree.query(np.array([p for _, p in fills[l]], dtype=object), predicate="intersects")):
            (x, kind, _, k), zone_net = group[g], fills[l][i][0]
            if x.net != zone_net and k not in seen:
                seen.add(k)
                out.append({"layer": l, "zone_net": zone_net, "net": x.net, "item": kind, "uuid": x.uuid, "at": [round(c, 3) for c in middle[k]]})
    return out[:limit]


def _plane_row(f: dict) -> bool:
    """Does this finding's value rest on zone fills? A switch node counts: its pour is part of its area."""
    return f["check"] in ("return_gap", "return_via", "stitching", "switch_node") or f["key"].startswith("edge:")


# ---- the comparison -----------------------------------------------------------------------------


def _num(f: dict) -> str:
    v = f["metric_value"]
    if v >= NOT_FOUND and f["metric_unit"] == "mm" and ("distance" in f["metric_name"] or f["metric_name"].startswith("pin to")):
        return "none"
    return f"{v:.3g}" if abs(v) < 100 else f"{v:.0f}"


def _change_text(b: dict | None, a: dict | None, by: str = "metric") -> str:
    if b is None or a is None:
        f = a or b
        return f"{_num(f)} {f['metric_unit']}".strip()
    if by == "extent":
        (nb, unit, _), (na, _, _) = _extent(b), _extent(a)
        many = "s" if unit in ("via", "pad") and na != 1 else ""
        return f"{nb:.0f} → {na:.0f} {unit}{many}"
    if _family(a) != _family(b):
        return f"{b['metric_name']} {_num(b)} {b['metric_unit']}".strip() + f" → {a['metric_name']} {_num(a)} {a['metric_unit']}".rstrip()
    x, y = _num(b), _num(a)
    if x == y:  # the rounding would hide the change
        x, y = f"{b['metric_value']:g}", f"{a['metric_value']:g}"
    return f"{x} → {y} {a['metric_unit']}".strip()


def _far_area(f: dict) -> float:
    """The stitching check's area as its title gives it (its shapes are simplified, so theirs differs a little)."""
    m = re.search(r"with (\d+) mm²", f["title"])
    return float(m[1]) if m else _extent(f)[0]


def _stitching(b: dict | None, a: dict | None, by: str, note: str) -> tuple[str, str]:
    """(change, note) with both numbers where the distance and the area do not go the same way."""
    if b is None or a is None or a["check"] != "stitching":
        return _change_text(b, a, by), note
    far, area = a["metric_value"] - b["metric_value"], _extent(a)[0] - _extent(b)[0]
    if far * area >= 0 or abs(area) < STITCH_NOISE_MM2 or abs(area) < TINY_SHARE * max(_extent(a)[0], _extent(b)[0]):
        return _change_text(b, a, by), note
    both = f"{_change_text(b, a)}, {_far_area(b):.0f} → {_far_area(a):.0f} mm²"
    says = "the farthest point is {}, but {} ground is far from a via".format(*(("farther", "less") if far > 0 else ("nearer", "more")))
    return both, f"{says}; {note}" if note else says


def _row(b: dict | None, a: dict | None, ranks: dict[str, int], by: str = "metric", note: str = "", how: str = "") -> dict:
    f = a or b
    rank = ranks.get(a["id"]) if a else None
    change, note = _stitching(b, a, by, note)
    return {
        "id": a["id"] if a else None,  # the finding to select in the list; None if it is only in the baseline
        "before_id": b["id"] if b else None,
        "check": f["check"],
        "title": f["title"],
        "before_title": b["title"] if b else None,
        "change": change,
        "metric": f["metric_name"],
        "unit": f["metric_unit"],
        "limit": f["threshold"],
        "before": b["metric_value"] if b else None,
        "after": a["metric_value"] if a else None,
        "judged_by": by,  # "metric" | "extent" (more or fewer places) | "severity" (it now measures something else)
        "matched": how,  # "id" | "renamed" | "near"
        "nets": f["nets"],
        "refs": f["refs"],
        "layers": f["layers"],
        "bbox": f["bbox"],
        "rank": rank,
        "top": rank is not None and rank <= TOP_N,
        "decision": f.get("decision"),
        "note": note,
    }


def _setup_changed(before: dict, after: dict) -> list[str]:
    """Which confirmed inputs differ between the two runs, as far as the results tell."""
    b, a = before["setup"], after["setup"]
    out = []
    mine = lambda r: {n: x["role"] for n, x in r["roles"].items() if x["source"] == "user"}  # noqa: E731
    rb, ra, both = mine(before), mine(after), before["roles"].keys() & after["roles"].keys()
    if any(rb.get(n) != ra.get(n) for n in both):
        out.append("roles")
    if b["stackup_choice"] != a["stackup_choice"]:
        out.append("stackup")
    marks = lambda s: {c["ref"]: c["kind"] for c in s["connectors"] if c["confirmed"]}  # noqa: E731
    cb, ca = marks(b), marks(a)
    known = {c["ref"] for c in b["connectors"]} & {c["ref"] for c in a["connectors"]}
    if any(cb.get(r) != ca.get(r) for r in known):
        out.append("connectors")
    out += [k for k in ("enclosure", "edge_ns") if b[k] != a[k]]
    return out


def _asks_for_cap(f: dict, ref: str, net: str) -> bool:
    return f["check"] == "hot_loop" and f["key"] == ref and f["metric_name"].startswith("pin to") and net in f["nets"]


def _regrouped(gone: list[dict], new: list[dict], before: list[dict], after: list[dict], names: Names) -> set[str]:
    """Ids of findings that only moved into another finding, or came out of one. Listing them as gone
    would read as fixed.

    - Bare layers are reported once as "#plane" instead of net by net.
    - A supply pin without its capacitor is reported by the switching-loop check, if that sees the pin,
      and then no longer by the decoupling check."""
    out = set()
    for one, many, nm in ((new, gone, names), (gone, new, Names({}, {}))):
        for g in (f for f in one if f["check"] == "return_gap" and f["key"] == "#plane"):
            covered = set(g["nets"]) if one is new else {names.net(n) for n in g["nets"]}
            out |= {f["id"] for f in many if f["check"] == "return_gap" and f["key"][:1] != "#" and nm.net(f["nets"][0]) in covered}
    decap = lambda fs: [(f, *f["key"].split(":", 2)[1:]) for f in fs if f["key"].startswith("decap:")]  # noqa: E731
    out |= {f["id"] for f, ref, net in decap(gone) if any(_asks_for_cap(a, names.ref(ref), names.net(net)) for a in after)}
    out |= {f["id"] for f, ref, net in decap(new) if any(_asks_for_cap({**b, "key": names.ref(b["key"]), "nets": [names.net(n) for n in b["nets"]]}, ref, net) for b in before)}
    return out


def made_worse(before: list[dict], after: list[dict]) -> list[dict]:
    """What a change that is not written yet makes new or worse, as rows, from the findings of the same checks without and with it."""
    pairs, _, new = _pair(before, after, Names({}, {}))  # a question about a loop is no harm, so it is left out below

    def left_over(a) -> bool:
        """One entry stood for several loops, and only the others are left of it."""
        return a["check"] == "hot_loop" and any(b["check"] == "hot_loop" and b["metric_name"] == a["metric_name"] and set(a["refs"]) < set(b["refs"])
                                                and (b["metric_value"] is None if a["metric_value"] is None else a["metric_value"] <= (b["metric_value"] or 0)) for b in before)
    return [_row(None, a, {}) for a in new if not left_over(a) and (a.get("extra") or {}).get("loop") != "question"] + [_row(b, a, {}, by=by, how=how) for b, a, how in pairs for verdict, by in [_judge(b, a)] if verdict == "worse"]


def compare(before: dict, after: dict, before_board: Board | None = None, after_board: Board | None = None,
            baseline_stale: bool | None = None, stale: list[dict] | None = None) -> dict:
    """Compare two results of ``analysis.analyse``; ``before`` is the baseline.

    With the boards, renamed nets and parts are followed and outdated zone fills are noticed; without
    them only equal names match. Returns::

        {"worse": [row], "new": [row], "better": [row], "gone": [row],
         "no_longer_checked": [row],     # their check lost sight of them: never "gone"
         "waiting_for_refill": [row],    # plane-related changes while a fill is out of date
         "unchanged": int, "ignored": int,   # ignored: changed by next to nothing
         "regrouped": int,               # now part of another finding, or no longer part of one
         "stale_fills": [...], "baseline_stale": bool, "refill": str | None,
         "setup_changed": [str],         # not empty: run the baseline again (``Baseline.under``)
         "headline": str, "summary": str}

    ``baseline_stale`` and ``stale`` (of the new board) save checking the fills again, if that is known.
    See ``_row`` for a row. Rows are in rank order. Decisions (waived, accepted) do not matter here."""
    names = match_names(before_board, after_board)
    if stale is None:
        stale = stale_fills(after_board) if after_board is not None else []
    out: dict = {g: [] for g in (*GROUPS, "no_longer_checked", "waiting_for_refill")}
    unchanged = ignored = 0
    ranks = {f["id"]: i + 1 for i, f in enumerate(f for f in after["findings"] if f.get("decision") != "waived")}

    def put(group: str, b, a, **kw) -> None:
        f = a or b
        if stale and _plane_row(f) and group in GROUPS:
            group = "waiting_for_refill"
        out[group].append(_row(b, a, ranks, **kw))

    fell, rose = _coverage_fell(before, after), _coverage_fell(after, before)

    def blind(f, rows, result, board) -> str | None:
        return next((why for why, about in rows if about is None or _touches(f, about, result, board)), None)

    pairs, gone, new = _pair(before["findings"], after["findings"], names)
    for b, a, how in pairs:
        verdict, by = _judge(b, a)
        if verdict == "unchanged":
            unchanged += 1
        elif verdict == "ignored":
            ignored += 1
        elif verdict == "better" and (why := blind(b, fell.get(_coverage_check(b), []), before, before_board)):
            put("no_longer_checked", b, a, by=by, how=how, note=f"only part of it is still checked: {why}")
        else:
            why = verdict == "worse" and blind(a, rose.get(_coverage_check(a), []), after, after_board)
            put(verdict, b, a, by=by, how=how, note=f"part of it was not checked in the baseline: {why}" if why else "")

    regrouped = _regrouped(gone, new, before["findings"], after["findings"], names)
    nets_after = set(after["roles"]) | ({p.net for p in after_board.pads} if after_board is not None else set())
    refs_after = {fp.ref for fp in after_board.footprints} if after_board is not None else None
    for b in gone:
        if b["id"] in regrouped:
            continue
        nets, refs = [names.net(n) for n in b["nets"]], [names.ref(r) for r in b["refs"][:1]]
        if (nets and nets[0] not in nets_after) or (refs and refs_after is not None and refs[0] not in refs_after):
            put("gone", b, None, note="its net or part is no longer on the board")
            continue
        why = blind(b, fell.get(_coverage_check(b), []), before, before_board)
        role = _left_by_role(b, nets[0], before, after) if nets else None
        if why or role:
            put("no_longer_checked", b, None, note=f"its net now counts as {_role_text(role)}" if role else why)
        else:
            put("gone", b, None)
    back = {v: k for k, v in names.nets.items()}
    for a in new:
        if a["id"] in regrouped:
            continue
        why = blind(a, rose.get(_coverage_check(a), []), after, after_board)
        role = _left_by_role(a, back.get(a["nets"][0], a["nets"][0]), after, before) if a["nets"] else None
        why = f"its net counted as {_role_text(role)}" if role else why
        note = f"not checked in the baseline: {why}" if why else ""
        put("new", None, a, note=note)

    for g, rows in out.items():
        rows.sort(key=lambda r: r["rank"] or math.inf)
    n = {g: len(out[g]) for g in GROUPS}
    waiting, lost = len(out["waiting_for_refill"]), len(out["no_longer_checked"])
    headline = f"{n['worse']} worse" if n["worse"] else f"{n['new']} new" if n["new"] else "better" if n["better"] + n["gone"] else ""
    parts = [f"{n[g]} {g}" for g in GROUPS if n[g]] + [f"{lost} no longer checked"] * bool(lost) + [f"{waiting} waiting for refill"] * bool(waiting)
    return {
        **out,
        "unchanged": unchanged,
        "ignored": ignored,
        "regrouped": len(regrouped),
        "stale_fills": stale,
        "baseline_stale": bool(before_board is not None and stale_fills(before_board, 1)) if baseline_stale is None else baseline_stale,
        "refill": REFILL_TEXT if stale else None,
        "setup_changed": _setup_changed(before, after),
        "headline": headline,  # for the page title: "<headline> · <board>", or the board alone
        "summary": " · ".join(parts) or UNCHANGED_TEXT,
    }


# ---- baselines ----------------------------------------------------------------------------------


MAX_BACKUP_BYTES = 500_000_000  # own choice: a file in a zip that says it is larger is not unpacked


def _git(folder: Path, *args: str) -> bytes:
    r = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, timeout=60)
    if r.returncode:
        raise ValueError(r.stderr.decode(errors="replace").strip()[:300] or "git failed")
    return r.stdout


def commits(path: str | Path, limit: int = 30) -> list[dict]:
    """The commits that changed this board, newest first; none if it is not in git."""
    p = Path(path).resolve()
    try:
        out = _git(p.parent, "log", f"-n{limit}", "--format=%H%x1f%ct%x1f%s", "--", f"./{p.name}").decode(errors="replace")
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return []
    rows = [line.split("\x1f", 2) for line in out.splitlines()]
    return [{"id": r[0], "at": float(r[1]), "subject": r[2][:120]} for r in rows if len(r) == 3]


def _member(z: zipfile.ZipFile, name: str) -> bytes:
    if z.getinfo(name).file_size > MAX_BACKUP_BYTES:
        raise ValueError(f"{name} in the backup is too large")
    return z.read(name)


def backups(path: str | Path) -> list[dict]:
    """KiCad's own backups of this board, newest first: ``<project>-backups/<project>-<date>_<time>.zip``.
    KiCad writes one for any change in the project, so most hold the same board as the one before:
    of those only the oldest is listed, which is when that version was first kept."""
    p = Path(path)
    out: list[dict] = []
    for z in p.parent.glob("*-backups/*.zip"):
        m = re.search(r"-(\d{4}-\d\d-\d\d_\d{6})\.zip$", z.name)
        try:
            at = time.mktime(time.strptime(m[1], "%Y-%m-%d_%H%M%S")) if m else z.stat().st_mtime
            with zipfile.ZipFile(z) as f:  # only its table of contents
                info = f.getinfo(p.name)
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            continue  # not a backup of this board, or not readable
        out.append({"name": z.name, "folder": z.parent.name, "at": at, "same": (info.CRC, info.file_size)})
    out.sort(key=lambda b: (b["at"], b["name"]))
    out = [b for i, b in enumerate(out) if not i or b["same"] != out[i - 1]["same"]]
    try:
        data = p.read_bytes()
        now = (zlib.crc32(data), len(data))
    except OSError:
        now = None
    return [{**b, "same": b["same"] == now} for b in reversed(out)]

def _setup_key(setup: Setup) -> str:
    """The inputs that change what the checks find. Decisions, waivers and chosen fixes do not."""
    return json.dumps([setup.roles, setup.stackup, setup.connectors, setup.enclosure, setup.edge_ns], sort_keys=True)


@dataclass
class Baseline:
    """One version of a board to compare with, kept in memory with its bytes so that it can be run
    again after the file itself has moved on."""

    label: str
    name: str  # file name
    data: bytes
    project: bytes | None  # the .kicad_pro of that moment: it holds the net classes
    setup_key: str
    board: Board
    result: dict
    at: float | None = None  # when this version was saved or committed

    @cached_property
    def stale_fills(self) -> list[dict]:
        return stale_fills(self.board)

    @property
    def stale(self) -> bool:
        return bool(self.stale_fills)

    @classmethod
    def of(cls, board: Board, result: dict, setup: Setup, label: str = "last save", data: bytes | None = None) -> Baseline:
        """From an analysis just made. ``data`` is the file as it was read; without it the file is
        read again, which fails with ValueError if it was saved in between."""
        path = Path(board.path)
        data = path.read_bytes() if data is None else data
        if hashlib.sha1(data).hexdigest()[:16] != result["board"]["fingerprint"]["sha1"]:
            raise ValueError(f"{path.name} was saved again since it was analysed")
        pro = path.with_suffix(".kicad_pro")
        return cls(label, path.name, data, pro.read_bytes() if pro.exists() else None, _setup_key(setup), board, result,
                   result["board"]["fingerprint"]["mtime"])

    @classmethod
    def run(cls, name: str, data: bytes, project: bytes | None, setup: Setup, label: str, at: float | None = None) -> Baseline:
        """Analyse a board from its bytes, in a temporary folder. Takes as long as any analysis."""
        with tempfile.TemporaryDirectory(prefix="emc-baseline-") as d:
            p = Path(d) / Path(name).with_suffix(".kicad_pcb").name
            p.write_bytes(data)
            if project is not None:
                p.with_suffix(".kicad_pro").write_bytes(project)
            board, result = analyse(p, setup=setup)
        return cls(label, p.name, data, project, _setup_key(setup), board, result, at)

    @classmethod
    def from_file(cls, path: str | Path, setup: Setup, label: str | None = None) -> Baseline:
        p = Path(path)
        pro = p.with_suffix(".kicad_pro")
        return cls.run(p.name, p.read_bytes(), pro.read_bytes() if pro.exists() else None, setup, label or p.name, p.stat().st_mtime)

    @classmethod
    def from_commit(cls, path: str | Path, commit: str, setup: Setup) -> Baseline:
        """The board as committed. Only reads the repository; nothing is checked out."""
        p = Path(path).resolve()
        git = lambda *args: _git(p.parent, *args)  # noqa: E731
        sha = git("rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}").decode().strip()
        data = git("show", "--no-textconv", f"{sha}:./{p.name}")
        try:
            project = git("show", "--no-textconv", f"{sha}:./{p.with_suffix('.kicad_pro').name}")
        except ValueError:
            project = None
        at = float(git("show", "-s", "--format=%ct", sha).decode().split()[-1])
        return cls.run(p.name, data, project, setup, f"commit {sha[:8]}", at)

    @classmethod
    def from_backup(cls, path: str | Path, name: str, setup: Setup) -> Baseline:
        """The board from one of the zip files KiCad keeps beside it. The zip is only read."""
        p = Path(path)
        b = next((b for b in backups(p) if b["name"] == name), None)
        if b is None:
            raise ValueError(f"there is no KiCad backup {name} of {p.name}")
        with zipfile.ZipFile(p.parent / b["folder"] / name) as z:
            data = _member(z, p.name)
            pro = p.with_suffix(".kicad_pro").name
            project = _member(z, pro) if pro in z.namelist() else None
        return cls.run(p.name, data, project, setup, "KiCad backup", b["at"])

    def under(self, setup: Setup) -> Baseline:
        """This baseline as analysed with the current setup, so that only copper is compared."""
        if _setup_key(setup) == self.setup_key:
            return self
        return self.run(self.name, self.data, self.project, setup, self.label, self.at)

    def compare(self, board: Board, result: dict, setup: Setup) -> dict:
        """What changed since this baseline. Runs it again first if the setup is not the same."""
        base = self.under(setup)
        return {"baseline": self.label, "baseline_at": self.at, **compare(base.result, result, base.board, board, base.stale)}


class History:
    """The versions of one board that can be compared with, and the comparison shown now.

    Comparing takes well under 0.1 s and happens in ``saved``. A version that was analysed with another
    setup, or not at all yet (a backup, a commit), is analysed in the background first; the comparison
    before stays until that is done, and then ``changed`` is called."""

    SLOTS = ("last", "good", "opened", "pinned", "other")

    def __init__(self, changed=lambda history: None) -> None:
        self.lock = threading.Lock()  # guards the fields; never held during an analysis
        self.changed = changed
        self.current: Baseline | None = None
        self.last = self.good = self.opened = self.pinned = self.other = None  # good: the newest earlier save with good fills
        self.setup: Setup | None = None
        self.choice = "last"
        self.seq = 0  # counts saves
        self.changes: dict | None = None
        self.pending = self.error = ""
        self._load = None  # reads and analyses the version asked for
        self._busy = False

    def saved(self, now: Baseline, setup: Setup) -> None:
        """The board was analysed: saved again, or the same file with another setup."""
        now.stale_fills  # worked out here, while nothing else uses the board's shapes
        with self.lock:
            was, self.current, self.setup = self.current, now, setup
            if was is None:
                self.opened = now
            elif was.data == now.data:
                self._swap(was, now)
                if was.setup_key == now.setup_key:
                    return  # the comparison still holds
            else:
                self.last, self.seq = was, self.seq + 1
                if not was.stale:
                    self.good = was
        self._refresh()

    def choose(self, kind: str, load=None) -> None:
        """Compare with "last", "opened", "pinned", or with what ``load(setup)`` returns. "pin" keeps
        the version open now and compares with it from here on."""
        with self.lock:
            if load is None:
                if kind == "pin":
                    self.pinned, kind = self.current, "pinned"
                if kind not in ("last", "opened", "pinned") or (kind != "last" and getattr(self, kind) is None):
                    raise ValueError("there is no such version to compare with")
                self.choice = kind
            self._load, self.error = load, ""
        self._refresh()

    def view(self) -> dict:
        """What the page shows."""
        with self.lock:
            return {**(self.changes or {}), "compared": self.changes is not None, "choice": self.choice, "seq": self.seq,
                    "pending": self.pending, "error": self.error}

    def versions(self) -> dict:
        with self.lock:
            return {k: b and b.at for k in ("last", "opened", "pinned") for b in (getattr(self, k),)}

    def _swap(self, old: Baseline, new: Baseline) -> None:
        for k in self.SLOTS:
            if getattr(self, k) is old:
                setattr(self, k, new)

    def _base(self) -> Baseline | None:
        b = getattr(self, self.choice)
        return self.good if self.choice == "last" and b and b.stale and self.good else b

    def _refresh(self) -> None:
        with self.lock:
            base, now = self._base(), self.current
            if base is None and not self._load:
                self.changes, self.pending = None, ""
                return
            if self._load or base.setup_key != now.setup_key:
                self.pending = "Analysing the version to compare with…" if self._load else "Comparing again with the new setup…"
                if not self._busy:
                    self._busy = True
                    threading.Thread(target=self._work, daemon=True).start()
                return
        self._compare(base, now)

    def _compare(self, base: Baseline, now: Baseline) -> None:
        try:
            d, error = compare(base.result, now.result, base.board, now.board, base.stale, now.stale_fills), ""
            d |= {"kind": self.choice, "baseline": base.label, "baseline_at": base.at}
        except Exception as e:  # a comparison that fails must not keep the board from opening
            d, error = None, f"The two versions could not be compared ({type(e).__name__}: {e})"
        with self.lock:
            if self.current is now and self._base() is base:
                self.changes, self.pending, self.error = d, "", error
                if d and self.choice == "last" and base is not self.last:
                    d["skipped_at"] = self.last.at  # its fills were out of date

    def _work(self) -> None:
        failed = False
        while True:
            with self.lock:
                load, base, now, setup = self._load, self._base(), self.current, self.setup
                if not load and (base is None or base.setup_key == now.setup_key):
                    self._busy = False
                    break
            try:
                new, error = load(setup) if load else base.under(setup), ""
            except Exception as e:
                new, error = None, str(e) or type(e).__name__
            with self.lock:
                if load and self._load is not load:
                    continue  # something else was chosen meanwhile
                self._load = None
                if new is None:
                    self._busy, self.pending = False, ""
                    self.error, failed = f"The version to compare with could not be analysed: {error}", True
                    break
                if load:
                    self.other, self.choice = new, "other"
                else:
                    self._swap(base, new)
        if not failed:
            self._refresh()
        self.changed(self)
