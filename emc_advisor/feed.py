"""What changed on the open board since an agent last looked, in the few blocks worth a comment (docs/mcp-server-spec.md).

The mark is the version the agent knows. Every save is compared with it at once: the edits in the file (items.py)
are grouped by part, net and place, and the groups with a significant change become blocks that list all their
edits. The quick checks and then the full analysis add their results to the same blocks. Small changes do not
move the mark, so they add up. Nothing here calls KiCad or writes a file, and every line is made for an agent:
names from the board go through ``quoting``."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
import time
from collections import Counter, defaultdict, deque
from contextlib import suppress
from dataclasses import dataclass, field, replace

from fastapi import HTTPException
from pydantic import BaseModel
from shapely.geometry import GeometryCollection, LineString, Point, box
from shapely.ops import unary_union

from .analysis import _CHECK_NAMES, _fill_check, build_context, file_fingerprint
from .board import Board, load_board
from .checks import _check_decoupling, check_connector, check_io_ground, check_return_via, check_switch_node, check_via_current
from . import unfinished
from .compare import NEAR_MM, STITCH_NOISE_MM2, TINY_SHARE, Baseline, _by_uuid, compare, match_names, stale_fills
from .copper_path import of_loops
from .drc import rules_key
from .facts import Facts, about, look
from .halfway import HOLD_MOST_S, HOLD_S, halfway, torn
from .items import SETTINGS, Edit, Items, Reader, atoms, edits, net_of, points, prop
from .items import lines as item_lines
from .joins import check_open_net, check_spacing
from .live import Live
from .loops import check_hot_loop, find_loops, loop_view
from .orient import board_map, file_format, fills, kicad_runs, rules
from .pace import MAX_PAUSE_S, Superseded
from .project import load_setup
from .quoting import prose, q, ref
from .roles import is_ic
from .act import add_act_routes
from .drc_report import add_drc_route
from .view import add_view_routes

MAX_WAIT_S, GRACE_S = 25.0, 2.5  # one request waits this long at most; one that does not wait still sees out a look under way
ANSWER_S = 1.2  # after the save: the first answer goes out then, with or without the quick checks
MOVE_MM, FAR_MM, LENGTH_MM, LENGTH_SHARE = 0.5, 2.0, 1.0, 0.05  # own choices: what counts. MOVE_MM for a part that matters to a check and for a trace pushed aside, FAR_MM for any part
MAX_NETS, MAX_ROWS, MAX_CHARS, KEEP, MAX_DETAIL, MAX_ABOUT = 8, 5, 4500, 60, 8000, 8  # rows and characters of a block, events and blocks kept, characters of one part of a detail
MAX_NAMED = 3  # so many small changes are named, more are only counted
LABELS = {"worse": "WORSE", "new": "NEW", "no_longer_checked": "NOT CHECKED ANY MORE", "better": "BETTER", "gone": "NO LONGER REPORTED", "open": "CANNOT BE JUDGED", "back": "BACK AGAIN"}
LOCAL = [check_hot_loop, check_connector, check_io_ground, check_switch_node, check_return_via, _check_decoupling, check_via_current, check_open_net, check_spacing]


@dataclass
class Change:
    kind: str  # part | route | gnd_via | zone
    what: str  # its line, without the name for parts
    where: object  # the changed copper or the part
    nets: set = field(default_factory=set)
    refs: list = field(default_factory=list)
    uuids: list = field(default_factory=list)
    big: bool = False
    aside: float = 0.0  # how far a trace was pushed aside, in mm, whatever its length
    group: tuple = ()  # parts with the same one share a block


# ---- the geometric difference -------------------------------------------------------------------


def _shift(dx: float, dy: float) -> str:
    return ", ".join(f"{abs(v):.2g} mm {neg if v < 0 else pos}" if abs(v) < 1 else f"{abs(v):.1f} mm {neg if v < 0 else pos}"
                     for v, neg, pos in ((dx, "left", "right"), (dy, "up", "down")) if abs(v) >= 0.005)


def _parts(before: Board, after: Board, net, watched: set[str]) -> list[Change]:
    ub, ua = _by_uuid(before.footprints), _by_uuid(after.footprints)
    pairs = [(b, ua[u]) for u, b in ub.items() if u in ua]
    left_b, left_a = [b for u, b in ub.items() if u not in ua], [a for u, a in ua.items() if u not in ub]
    count = Counter(fp.ref for fp in left_b), Counter(fp.ref for fp in left_a)
    again = {a.ref: a for a in left_a if a.ref and count[0][a.ref] == count[1][a.ref] == 1}  # deleted and placed again
    pairs += [(b, again[b.ref]) for b in left_b if b.ref in again]
    out = []

    def add(fp, texts, real: bool, group: tuple, old=None, plain: bool = False) -> None:  # plain: worth telling for any part
        shape = unary_union([box(*x.bbox) if x.bbox else Point(x.at) for x in (fp, old) if x])
        out.append(Change("part", ", ".join(texts), shape, {p.net for p in fp.pads if p.net}, [fp.ref], [fp.uuid],
                          real and (plain or fp.ref in watched or is_ic(fp) or fp.prefix in ("J", "P", "CN", "X")), group=group))

    for b, a in pairs:
        dx, dy, turn = a.at[0] - b.at[0], a.at[1] - b.at[1], round((a.angle - b.angle) % 360, 1) % 360
        far, moved, texts = math.hypot(dx, dy), [], []
        if far >= 0.005:
            moved = [f"moved {_shift(dx, dy) or f'{far:.2g} mm'}, to ({a.at[0]:.1f}, {a.at[1]:.1f})"]
        if a.side != b.side:
            texts.append("flipped to the " + ("front" if a.side == "F" else "back"))
        elif turn:
            texts.append(f"turned {turn:g}°")
        if a.value != b.value:
            texts.append(f"value {q(b.value)} -> {q(a.value)}")
        if a.dnp != b.dnp:
            texts.append("now marked not fitted" if a.dnp else "now fitted")
        wired = lambda fp, f: {(p.number, f(p.net)) for p in fp.pads}  # noqa: E731
        if (n := len(wired(a, str) - wired(b, net))) or len(a.pads) != len(b.pads):
            texts.append(f"{n} pads on another net" if n else "its footprint has other pads")
        if moved or texts:
            other = a.value != b.value or a.dnp != b.dnp or bool(n)  # another part, or another circuit: never a small change
            add(a, moved + texts, far >= MOVE_MM or bool(texts), ("moved", round(dx, 1), round(dy, 1), *texts) if moved else ("same", *texts), b,
                far >= FAR_MM or a.side != b.side or other)
    for b in left_b:
        if b.ref not in again:
            add(b, ["removed"], True, ("removed",), plain=True)
    for a in left_a:
        if a.ref not in again:
            add(a, ["added"], True, ("added",), plain=True)
    return out


def _same_copper(old: list, new: list) -> bool:
    """The same lines cut in other places, as KiCad does when it splits or joins segments."""
    if not old or not new or {t.width for t in old} != {t.width for t in new} or abs(sum(t.length for t in old) - sum(t.length for t in new)) > 0.01:
        return False
    return unary_union([t.line for t in old]).hausdorff_distance(unary_union([t.line for t in new])) < 0.01


def _changed(before: Board, after: Board, net) -> dict[str, tuple]:
    """net -> (tracks out, tracks in, vias out, vias in), by place and not by uuid: copper drawn again in the same place did not change."""
    r2 = lambda p: (round(p[0], 2), round(p[1], 2))  # noqa: E731
    track = lambda t, n: (n, t.layer, round(t.width, 3), *sorted((r2(t.pts[0]), r2(t.pts[-1]))), r2(t.pts[len(t.pts) // 2]) if t.is_arc else 0)  # noqa: E731
    via = lambda v, n: (n, r2(v.at), v.layers, round(v.size, 3), round(v.drill, 3))  # noqa: E731
    out: dict = defaultdict(lambda: ([], [], [], []))
    for at, key, b, a in ((0, track, before.tracks, after.tracks), (2, via, before.vias, after.vias)):
        kb, ka = Counter(key(x, net(x.net)) for x in b), Counter(key(x, x.net) for x in a)
        for i, xs, left, name in ((at, b, kb - ka, net), (at + 1, a, ka - kb, str)):
            for x in xs:
                if left[k := key(x, name(x.net))] > 0:
                    left[k] -= 1
                    out[name(x.net)][i].append(x)
    return out


def _same_path(old: list, new: list) -> bool:
    return bool(old and new) and unary_union([t.line for t in old]).hausdorff_distance(unary_union([t.line for t in new])) < 0.01


def _widths(tracks: list) -> str:
    return "/".join(f"{w:g}" for w in sorted({t.width for t in tracks}))


def _routes(before: Board, after: Board, net, roles: dict) -> list[Change]:
    changed, out = _changed(before, after, net), []
    was, now = Counter(), Counter()
    for board, name, sums in ((before, net, was), (after, str, now)):
        for t in board.tracks:
            if name(t.net) in changed:
                sums[name(t.net), t.layer] += t.length
    for n, (t_out, t_in, v_out, v_in) in changed.items():
        role = roles.get(n, "other")
        if role == "ground":
            out += [Change("gnd_via", f"ground via {word}", Point(v.at), {n}, [], [v.uuid]) for vs, word in ((v_in, "added"), (v_out, "removed")) for v in vs]
            v_in = v_out = []
        texts, big, aside, total = [], False, 0.0, sum(was[n, l] for l in before.copper_layers)
        for l in after.copper_layers:
            old, new = [t for t in t_out if t.layer == l], [t for t in t_in if t.layer == l]
            if not old and not new or _same_copper(old, new):
                continue
            b, a = was[n, l], now[n, l]
            texts.append(f"{ref(l)} " + (f"+{a:.1f} mm" if b < 0.05 else f"{b:.1f} -> {a:.1f} mm" if abs(a - b) >= 0.05 else f"same path, {a:.1f} mm" if _same_path(old, new) else f"redrawn, still {a:.1f} mm")
                         + (f", width {_widths(old)} -> {_widths(new)} mm" if old and new and {t.width for t in old} != {t.width for t in new} else ""))
            if old and new and (d := unary_union([t.line for t in new]).hausdorff_distance(unary_union([t.line for t in old]))) >= MOVE_MM - 1e-3:
                aside = max(aside, d)
            big |= abs(a - b) >= max(LENGTH_MM, LENGTH_SHARE * total) or (b < 0.05) != (a < 0.05)
        moved = ({v.uuid for v in v_out} & {v.uuid for v in v_in}) - {""}
        for k, word in ((len(v_in) - len(moved), "added"), (len(v_out) - len(moved), "removed"), (len(moved), "moved or resized")):
            if k:
                texts.append(f"{k} via{'s' if k > 1 else ''} {word}")
        if texts:
            items = [*t_out, *t_in, *v_out, *v_in]
            where = GeometryCollection([LineString(x.pts) if hasattr(x, "pts") else Point(x.at) for x in items])
            out.append(Change("route", f"{q(n)} ({role.replace('_', ' ')}): {', '.join(texts)}", where, {n}, [], [x.uuid for x in items],
                              big or bool(aside) or len(v_in) != len(v_out), aside))
    return out


def _zones(before: Board, after: Board, net, roles: dict) -> list[Change]:
    out = []

    def add(z, text: str, area: float, where) -> None:
        big = area >= STITCH_NOISE_MM2 and not z.keepout and roles.get(z.net) in ("ground", "power")
        out.append(Change("zone", f"{'keepout' if z.keepout else q(z.net)} {', '.join(map(ref, z.layers[:4]))}: {text}", where, {z.net} - {""}, [], [z.uuid], big))

    key = lambda z, n: (n, *z.layers, *(round(v, 1) for v in z.outline.bounds))  # noqa: E731
    zb, za = ([z for z in b.zones if z.outline is not None] for b in (before, after))
    ids, same, seen = {z.uuid: z for z in za if z.uuid}, {key(z, z.net): z for z in za}, set()
    for b in zb:
        a = ids.get(b.uuid) or same.get(key(b, net(b.net)))
        if a is None or id(a) in seen:
            add(b, f"removed, outline {b.outline.area:.0f} mm²", b.outline.area, b.outline)
            continue
        seen.add(id(a))
        moved = b.outline.buffer(0).symmetric_difference(a.outline.buffer(0))
        if (net(b.net), b.layers, b.priority) != (a.net, a.layers, a.priority):
            add(a, "its net, layers or priority changed", a.outline.area, a.outline)
        elif moved.area >= 0.05:
            add(a, f"outline changed by {moved.area:.1f} mm²", moved.area, moved)
    for a in za:
        if id(a) not in seen:
            add(a, f"added, outline {a.outline.area:.0f} mm²", a.outline.area, a.outline)
    if before.outline is not None and after.outline is not None and (d := before.outline.symmetric_difference(after.outline)).area >= 0.05:
        out.append(Change("zone", f"board edge changed by {d.area:.1f} mm²", d, big=d.area >= STITCH_NOISE_MM2))
    return out


def diff(before: Board, after: Board, roles: dict[str, str], watched: set[str] = frozenset()) -> list[Change]:
    """Every change of parts, traces, vias and outlines. Zone fills are not changes: they follow from the rest."""
    net = match_names(before, after).net
    return _parts(before, after, net, watched) + _routes(before, after, net, roles) + _zones(before, after, net, roles)


# ---- blocks -------------------------------------------------------------------------------------


@dataclass
class Row:
    """A result that changed: its line, a longer one for ``detail``, what it is about, and what makes it the same result."""
    short: str
    full: str
    refs: set
    nets: set
    key: tuple


@dataclass
class Block:
    changes: list[Change]
    rows: list[Row] = field(default_factory=list)
    held: int = 0
    title: str = "RESULTS that share no net or part with an edit"  # without changes
    edits: list[Edit] = field(default_factory=list)
    about: list[str] = field(default_factory=list)  # where it belongs, in facts
    weighty: bool = False  # worth telling without a change of copper
    source: str = ""  # who made these edits, if it was the advisor
    fixes: set = field(default_factory=set)  # the findings they were meant for
    replaces: list[int] = field(default_factory=list)

    @property
    def big(self) -> bool:
        return bool(self.rows) or self.weighty or any(c.big for c in self.changes)

    @property
    def refs(self) -> set:
        return {r for c in self.changes for r in c.refs}

    @property
    def nets(self) -> set:
        """The nets whose copper changed; a part's own nets do not count."""
        return {n for c in self.changes if c.kind != "part" for n in c.nets}

    def ident(self) -> tuple:
        """The same edits are the same block, whatever the checks say about it."""
        return ("edits", frozenset(Counter((e.op, e.old, e.new) for e in self.edits).items())) if self.edits else ("results", frozenset(r.key for r in self.rows))

    def of(self, kind: str) -> list[Change]:
        return [c for c in self.changes if c.kind == kind]


def group(changes: list[Change]) -> list[Block]:
    parts: dict[tuple, Block] = {}
    for c in changes:
        if c.kind == "part":
            parts.setdefault(c.group, Block([])).changes.append(c)
    blocks, merged, alone = list(parts.values()), [], Block([])
    for c in sorted((c for c in changes if c.kind == "route"), key=lambda c: not c.big):  # the ones that matter find a place first
        near = [(p.where.distance(c.where), i) for i, b in enumerate(blocks) for p in b.of("part") if p.nets & c.nets]
        if near and min(near)[0] <= NEAR_MM:
            blocks[min(near)[1]].changes.append(c)
        elif to := next((m for m in merged if any(c.aside and x.aside and abs(c.aside - x.aside) < 0.1 for x in m.changes)  # pushed by the same amount
                         or len(m.changes) < MAX_NETS and any(x.where.distance(c.where) <= NEAR_MM for x in m.changes)), None):
            to.changes.append(c)
        else:
            merged.append(Block([c]))
    blocks += merged
    for c in (c for c in changes if c.kind == "gnd_via"):
        near = [(x.where.distance(c.where), i) for i, b in enumerate(blocks) for x in b.changes if x.kind != "gnd_via"]
        (blocks[min(near)[1]] if near and min(near)[0] <= NEAR_MM else alone).changes.append(c)
    return blocks + [Block([c]) for c in changes if c.kind == "zone"] + [alone] * bool(alone.changes)


def _plane(r: dict) -> bool:
    return r["check"] in ("return_gap", "return_via", "stitching", "switch_node") or r["check"] == "edge_decap" and not r["metric"].startswith("pin to")


def _row_text(kind: str, r: dict, ranks: bool = True) -> str:
    name = _CHECK_NAMES[("edge" if _plane(r) else "decoupling") if r["check"] == "edge_decap" else r["check"]]
    about = " ".join([ref(x) for x in r["refs"][:1]] + [q(x) for x in r["nets"][:1]])
    text = f"{LABELS[kind]} f:{r['id'] or r['before_id']} {name} {about}: " + ("was " if r["after"] is None else "") + r["change"].replace("→", "->")
    text += f", limit {r['limit']:g}" if r["limit"] else ""
    text += f" ({prose(r['metric'], limit=60)})" if r["check"] in ("edge_decap", "spacing") and r.get("metric") else ""
    return text + (f" (place {r['rank']} in the list)" if ranks and r["top"] else "") + (" (waived by the user)" if r["decision"] == "waived" else "")


def loop_rows(before: dict, after: dict) -> list[Row]:
    """For loops that need a look, close through another capacitor, changed size or are lost."""
    out, used = [], set()
    old, ids = {l["id"]: l for l in before["loops"]}, {l["id"] for l in after["loops"]}
    spare = {(l["owner"], l.get("switch_net")): l for l in before["loops"] if l["id"] not in ids}
    lost = {x["ref"]: x for x in after["not_known"] if x["ref"] not in {y["ref"] for y in before["not_known"]}}

    def add(l, text: str, tag: str = "", was: dict | None = None) -> None:
        line = f"LOOP {tag}{ref(l['owner'])} {q(l.get('switch_net') or l['kind'])}: {text}"
        out.append(Row(line, line, {l["owner"], *(s["ref"] for x in (l, was or {}) for s in x.get("steps") or [])}, {l.get("switch_net")} - {None, ""},  # a part it left counts too
                       ("loop", l["owner"], l.get("switch_net"))))

    for a in after["loops"]:
        b = old.get(a["id"]) or spare.get((a["owner"], a.get("switch_net")))
        if b is None:
            add(a, "new loop proposed, not confirmed by the user", f"l:{a['id']} ")
            continue
        used.add(b["id"])
        ra, rb, texts = a.get("reported") or {}, b.get("reported") or {}, []
        if a["state"] == "needs_look" != b["state"]:
            texts.append("needs another look by the user: " + prose("; ".join(a.get("look") or []), [a.get("switch_net")], 160))
        if a.get("cap") != b.get("cap"):
            texts.append(f"closes through {ref(a['cap']) if a.get('cap') else 'no capacitor'}, before through {ref(b['cap']) if b.get('cap') else 'none'}")
        if bool(ra.get("over_limit")) != bool(rb.get("over_limit")):
            texts.append("crossed its limit")
        ma, mb = a.get("measured") or {}, b.get("measured") or {}
        for name, unit in (("length", "mm"), ("area", "mm²")):
            if None not in (mb.get(name), ma.get(name)) and abs(ma[name] - mb[name]) >= TINY_SHARE * max(ma[name], mb[name]) > 0:
                texts.append(f"{name} {mb[name]:.1f} -> {ma[name]:.1f} {unit}")
        if texts and ra.get("limit") and ra.get("value") is not None:
            texts.append(f"{'OVER its limit: ' if ra.get('over_limit') else ''}{ra['metric']} {ra['value']:g} {ra['unit']}, limit {ra['limit']:g}")
        if texts:
            add(a, "; ".join(texts), f"l:{a['id']} ", b)
    for b in before["loops"]:
        if b["id"] not in used:
            add(b, "loop not known any more" if b["owner"] in lost else "this loop is no longer proposed")
    done = {r for x in out for r in x.refs}
    return out + [Row(line, line, {r}, set(x.get("switch_nets") or []), ("loop", r)) for r, x in lost.items() if r not in done
                  for line in [f"LOOP {ref(r)}: loop not known: {prose(x['reason'], x.get('switch_nets') or [], 160)}"]]


def attach(blocks: list[Block], rows: list[Row], held: list[dict], quiet: set[str], alone: bool = True) -> int:
    """Put each result with the change that shares a part or net with it (``quiet``: ground nets join nothing);
    the rest in a block of their own. Returns how many held results belong to no block."""
    def home(refs, nets, id=""):
        if b := next((b for b in blocks if id in b.fixes), None):
            return b
        return next((b for b in blocks if any(set(c.refs) & refs or (c.nets & nets) - quiet for c in b.changes)), None)

    elsewhere, left = Block([]), 0
    for r in rows:
        (home(r.refs, r.nets, r.key[0]) or elsewhere).rows.append(r)
    for r in held:
        if b := home(set(r["refs"]), set(r["nets"])):
            b.held += 1
        else:
            left += 1
    if elsewhere.rows and alone:
        blocks.append(elsewhere)
    return left


def _some(xs: list[str], n: int = 4) -> str:
    return ", ".join(xs[:n]) + (f" +{len(xs) - n} more" if len(xs) > n else "")


def _head(b: Block, values: dict[str, str]) -> str:
    """The one line above the edits of a block."""
    if b.source:
        return b.source
    parts, routes, zones, vias = (b.of(k) for k in ("part", "route", "zone", "gnd_via"))
    def at(cs) -> str:
        u = unary_union([c.where for c in cs])
        x0, y0, x1, y1 = u.bounds
        return f" between ({x0:.1f},{y0:.1f}) and ({x1:.1f},{y1:.1f})" if max(x1 - x0, y1 - y0) > 30 else f" near ({u.centroid.x:.1f},{u.centroid.y:.1f})"

    more = f"; {len(vias)} ground vias" if len(vias) > 1 else f"; {vias[0].what}" if vias else ""
    if parts:
        one, nets = parts[0], f"; traces of {_some([c.what.partition(' (')[0] for c in routes])} changed" if routes else "; no trace of its nets near it was moved or redrawn"
        return (f"PART {ref(one.refs[0])} {q(values.get(one.refs[0], ''))} {one.what}" if len(parts) == 1 else
                f"{len(parts)} PARTS {_some([ref(c.refs[0]) for c in parts], 8)}: {one.what.split(', to (')[0]}") + nets + more
    if len(routes) == 1:
        return f"ROUTING {routes[0].what}{at(routes)}{more}"
    if routes:
        by = [c.aside for c in routes]
        push = f" pushed {max(by):.1f} mm aside" if min(by) and max(by) - min(by) < 0.1 else ""
        return f"ROUTING of {len(routes)} nets{push}{at(routes)}: {_some([c.what.partition(':')[0] for c in routes], MAX_NETS)}{more}"
    if zones:
        return f"OUTLINE {zones[0].what}{at(zones)}"
    return "GROUND VIAS" + at(vias) if vias else b.title


def _items(b: Block, room: int, n: int) -> list[str]:
    """The edits in the space there is, and how many are left out."""
    rows, out = item_lines(b.edits), []
    for i, (text, _) in enumerate(rows):
        if len(text) + 3 > room - (80 if i < len(rows) - 1 else 0):
            left = sum(k for _, k in rows[i:])
            return [*out, f"  {left} more item{'s' if left > 1 else ''} of this block, not shown: detail b:{n}"]
        out.append(f"  {text}")
        room -= len(text) + 3
    return out


def render(b: Block, n: int, values: dict[str, str], full: bool = True, note: str = "") -> tuple[list[str], list[str]]:
    """(the block as an agent gets it, everything in it). ``full``: the whole analysis has seen it."""
    first = f"b:{n} {_head(b, values)}{note}"
    end = [f"  {r.short}" for r in b.rows[:MAX_ROWS]] + [f"  {len(b.rows) - MAX_ROWS} more results: detail b:{n}"] * (len(b.rows) > MAX_ROWS)
    if full and not b.rows:
        end.append(f"  A change, not a concern: no {'result that could be compared' if b.held else 'checked result'} changed with it.")
    if b.held:
        end.append(f"  HELD: {b.held} plane result{'s' if b.held > 1 else ''}. Zone fills are older than this copper.")
    about = [f"  @ {x}" for x in b.about[:MAX_ABOUT]] + [f"  @ {len(b.about) - MAX_ABOUT} more nets or parts: detail b:{n}"] * (len(b.about) > MAX_ABOUT)
    lines = [first, *_items(b, MAX_CHARS - sum(len(x) + 1 for x in [first, *about, *end]), n), *about, *end]
    while sum(map(len, lines)) + len(lines) > MAX_CHARS and len(lines) > 2:  # names are cut already, so this is rare
        lines = [*lines[:-2], f"  Cut short: detail b:{n}"]
    return lines, [first, *(f"  {x}" for x, _ in item_lines(b.edits, True)), *(f"  @ {x}" for x in b.about), *(f"  {r.full}" for r in b.rows)]


def page(lines: list[str], what: str, k: int = 1) -> list[str]:
    """Part ``k`` of a long answer about ``what``; a line too long for one part goes on in the next."""
    parts, room = [[]], 0
    for x in lines:
        for i in range(0, max(len(x), 1), MAX_DETAIL):
            piece = x[i : i + MAX_DETAIL]
            if room + len(piece) > MAX_DETAIL:
                parts.append([])
                room = 0
            parts[-1].append(piece)
            room += len(piece) + 1
    parts = [p for p in parts if p] or [[]]
    if not 1 <= k <= len(parts):
        raise HTTPException(404, f"{what} has {len(parts)} part{'s' if len(parts) > 1 else ''}")
    return [*parts[k - 1], *[f"Part {k} of {len(parts)}; the next: detail {what} with part={k + 1}"] * (k < len(parts))]


def _counted(blocks: list[Block], filled: int, unchanged: int | None, held: int) -> str:
    named = sum(len(b.edits) for b in blocks if b.title == "NETS RENAMED")
    n, k = Counter(c.kind for b in blocks for c in b.changes), Counter(e.kind for b in blocks if not b.changes and b.title != "NETS RENAMED" for e in b.edits)
    words = {"part": ("part change", "part changes"), "route": ("net with small trace changes", "nets with small trace changes"), "gnd_via": ("ground via", "ground vias"), "zone": ("outline change", "outline changes")}
    out = [f"{n[x]} {w[n[x] > 1]}" for x, w in words.items() if n[x]] + [f"{v} {re.sub('[^a-z_]', '', x)[:24]} edit{'s' if v > 1 else ''}" for x, v in k.items()]
    out += [f"{named} item{'s' if named > 1 else ''} on renamed nets"] * bool(named)
    out += [f"{filled} zone{'s' if filled > 1 else ''} refilled"] * bool(filled)
    out += [f"{held} plane results held until the zones are refilled"] * bool(held)
    small = [f"{', '.join(map(ref, c.refs))} {c.what}".strip() for b in blocks for c in b.changes if c.kind != "gnd_via"]
    if small and len(small) <= MAX_NAMED and all(len(x) <= 160 for x in small):  # few enough to say what they are
        out[0] += f" [{'; '.join(small)}]" if len(out) == 1 else ""
        out += [f"these are: {'; '.join(small)}"] * (len(out) > 1)
    return "; ".join(filter(None, [", ".join(out), "the other findings are unchanged" if unchanged is not None else ""]))


# ---- one version against the mark ------------------------------------------------------------------


@dataclass
class Version:
    """A saved file as it was read for the quick look, or as the full analysis had it."""
    board: Board
    items: Items
    sha: str
    at: float
    base: Baseline | None = None  # with a full analysis
    batches: tuple = ()  # what the user had the advisor write, by its own records
    live: bool = False  # not a file: what KiCad has and has not saved


@dataclass
class Told:
    """A block the agent has, since the mark."""
    n: int
    refs: set
    nets: set
    rows: dict  # key -> text
    about: list


@dataclass
class Mark:
    """The version everything is compared with: the last one the agent knows with its full analysis."""
    now: Version
    good: Baseline | None  # the newest known version whose fills were good: plane results are compared with it
    loops: dict
    key: str  # setup and loop answers
    open: dict = field(default_factory=dict)  # what a block is about -> Told
    last: Version | None = None  # what the agent was told about since, without a full analysis
    held: bool = False  # plane results wait for a refill
    lost: dict = field(default_factory=dict)  # finding -> (its row, the board before its net was torn): neither there nor solved

    @property
    def base(self) -> Baseline:
        return self.now.base


def _roles(*results: dict) -> dict[str, str]:
    return {n: r["role"] for res in results for n, r in res["roles"].items()}


def _watched(loops: list[dict], *results: dict) -> set[str]:
    return ({r for res in results for f in res["findings"] for r in f["refs"]} | {c["ref"] for c in results[-1]["setup"]["connectors"]}
            | {s["ref"] for v in loops for l in v["loops"] for s in l.get("steps") or []})


def blocks_of(before: Version, after: Version, roles: dict, watched: set[str]) -> tuple[list[Block], int]:
    """(every edit from one version to the other, in groups; how many zones were only filled again)."""
    es, filled = edits(before.items, after.items)
    if not es:
        return [], filled
    name, still = match_names(before.board, after.board).net, set(after.board.nets)
    renamed = Block([], title="NETS RENAMED", edits=[e for e in es if _only_renamed(e, name, still)])
    if renamed.edits:
        skip = {id(e) for e in renamed.edits}
        es = [e for e in es if id(e) not in skip]
    return by_the_advisor(_assign(group(diff(before.board, after.board, roles, watched)), es), after.batches) + [renamed] * bool(renamed.edits), filled


def written(path) -> tuple:
    """The records of the batches that were written to this board."""
    try:
        setup = load_setup(path)
        return tuple(b for b in setup.batches if b.get("target") == "board") + cap_batches(setup.stitch_caps)
    except Exception:  # an unreadable setup file is told elsewhere
        return ()


def cap_batches(state: dict) -> tuple:
    """The batches of stitching capacitors (stitch_caps.py), each with its capacitors."""
    return tuple({**b, "stitch_caps": [c for c in state.get("caps", ()) if c.get("batch") == b["id"]]} for b in state.get("batches", ()))


_SYMBOL = {"waiting": "its symbol waits for the schematic", "written": "its symbol is in the schematic", "writing": "its symbol is just being added to the schematic",
           "gone": "its symbol is missing from the schematic", "deleted": "its symbol was deleted from the schematic"}


def _of_caps(e: Edit, r: dict) -> str:
    """What the advisor did in this edit, by its record of the capacitors: "added", "gone", "linked", or "" if someone else made it."""
    parts = {c["footprint"]: c for c in r["stitch_caps"]}
    if not {*parts, *r["items"], r.get("group")} - {None, ""} & set(e.uids):
        return ""
    if e.op != "~":
        return {"+": "", "-": "gone"}[e.op] if r.get("undone") else {"+": "added", "-": ""}[e.op]
    c = next((parts[u] for u in e.uids if u in parts), None)
    heads = [f[0][0] if f[0] and isinstance(f[0][0], tuple) else f[1] or f[2] for f in e.fields]
    only_link = all(isinstance(k, tuple) and (k[0] in ("path", "sheetname", "sheetfile") or k[0] == "property" and "Reference" in str(k[1])) for k in heads)
    return "linked" if c and c.get("linked") and only_link and prop(e.item, "Reference") == c["ref"] else ""


def caps_by_the_advisor(blocks: list[Block], r: dict) -> list[Block]:
    for did in ("added", "gone", "linked"):
        own = Block([], weighty=True)
        for b in blocks:
            if b.source or not (mine := [e for e in b.edits if _of_caps(e, r) == did]):
                continue
            uids = {u for e in mine for u in e.uids}
            own.edits += mine
            b.edits = [e for e in b.edits if e not in mine]
            left = {u for e in b.edits for u in e.uids}
            own.changes += [c for c in b.changes if uids & set(c.uuids)]
            b.changes = [c for c in b.changes if not uids & set(c.uuids) or left & set(c.uuids)]
        there = {u for e in own.edits if e.kind == "footprint" for u in e.uids}
        caps = [c for c in r["stitch_caps"] if c["footprint"] in there]
        if not own.edits:
            continue
        one, names = len(caps) == 1, _some([ref(c["ref"]) for c in caps], 6) or "traces and vias of a stitching capacitor"

        def about_it(c: dict) -> str:
            said = f"{ref(c['ref'])} between {' and '.join(map(q, c['nets']))} on finding {', '.join(f'f:{i}' for i in c['findings'][:3])}"
            return said + (f", {_SYMBOL[c['status']]}" if did == "added" and c["status"] in _SYMBOL else "")
        many = f"{len(caps)} stitching capacitors ({names})" if len(caps) > 1 else names
        if did == "linked":
            own.source = f"THE ADVISOR LINKED {names} to {'its symbol' if one else 'their symbols'} in the schematic: only the reference and the link changed"
        else:
            copper = _of_what(own.edits)
            own.source = (f"THE ADVISOR {'ADDED' if did == 'added' else 'TOOK OUT'} {about_it(caps[0]) if one else many}, at the user's request on the page"
                          + (f"; {copper} {'added' if did == 'added' else 'gone'} with {'it' if one else 'them'}" if copper else ""))
            own.about = [] if one else [about_it(c) for c in caps]
            own.fixes = {i for c in caps for i in c["findings"]} if did == "added" else set()
        blocks = [own, *(b for b in blocks if b.edits or b.changes or b.rows)]
    return blocks


def _of_what(es: list[Edit]) -> str:
    return ", ".join(f"{n} {w}{'s' if n > 1 else ''}" for n, w in ((sum(e.kind == "via" for e in es), "via"), (sum(e.kind in ("segment", "arc") for e in es), "trace piece"), (sum(e.kind == "zone" for e in es), "zone")) if n)


def by_the_advisor(blocks: list[Block], batches: tuple) -> list[Block]:
    """Edits that the user had the advisor write, or take back, go into one block that says so."""
    for r in batches:
        if "stitch_caps" in r:
            blocks = caps_by_the_advisor(blocks, r)
            continue
        ids = {*(r.get("vias") or ()), *(r.get("zones") or ()), *(u for t in r.get("track_edits") or () for u in [*t.get("segments", {}), *t.get("added", ())]), r.get("group")} - {None, ""}
        back = bool(r.get("rolled_back"))
        ours = lambda e: bool(ids & set(e.uids)) and (e.op != "+" if back else e.op != "-")  # noqa: E731
        own = Block([], weighty=True)
        for b in blocks:
            if mine := [e for e in b.edits if not b.source and ours(e)]:
                own.edits += mine
                b.edits = [e for e in b.edits if e not in mine]
                left = {u for e in b.edits for u in e.uids}
                own.changes += [c for c in b.changes if ids & set(c.uuids)]
                b.changes = [c for c in b.changes if not ids & set(c.uuids) or left & set(c.uuids)]
        if not own.edits:
            continue
        found = [f for f in r.get("findings") or () if not f.get("move")]
        moves = len(r.get("findings") or ()) - len(found)
        what = _of_what(own.edits)
        name = f"fix f:{found[0]['id']}" if len(found) == 1 and not moves else " and ".join([f"{len(found)} fixes"] * bool(found) + [f"{moves} moves"] * bool(moves)) or "batch"
        own.source = f"THE USER {'ROLLED BACK' if back else 'APPLIED'} THE ADVISOR'S {name}, on the page: {what or 'no copper'} {'gone' if back else 'written'}"
        own.fixes = {f["id"] for f in found}
        own.about = [] if back else [f"f:{f['id']} {prose(f.get('title') or '', limit=160)}: {prose(f.get('metric') or '', limit=60)} {f['before']:g} -> {f['after']:g} {prose(f.get('unit') or '', limit=10)}, as worked out before it was written" for f in found[:MAX_ABOUT]
                                     if isinstance(f.get("before"), (int, float)) and isinstance(f.get("after"), (int, float))]
        blocks = [own, *(b for b in blocks if b.edits or b.changes or b.rows)]
    return blocks


def _still(blocks: list[Block], result: dict) -> None:
    """After the full analysis: findings that a written fix was meant for and that nothing changed for."""
    now = {f["id"]: f for f in result["findings"]}
    for b in blocks:
        for i in sorted(b.fixes - {r.key[0] for r in b.rows}):
            if f := now.get(i):
                line = f"STILL THERE f:{i} {_CHECK_NAMES.get(f['check'], 'finding')}: {f['metric_name']} {f['metric_value']:g} {f['metric_unit']}"
                b.rows.append(Row(line, line, set(), set(), (i, "still")))


def _only_renamed(e: Edit, name, still: set[str]) -> bool:
    """The item has the same net under a new name, and nothing else changed in it."""
    return e.op == "~" and all(p and isinstance(p[-1], tuple) and p[-1][0] in ("net", "net_name") and "".join(a) not in still and name("".join(a)) == "".join(b) for p, a, b in e.fields)


def _assign(blocks: list[Block], es: list[Edit]) -> list[Block]:
    """Put every edit in the block it belongs to; those of no block in blocks of their own. None is left out."""
    by_uid, by_net, by_ref, edge = {}, {}, {}, None
    for b in blocks:
        for c in b.changes:
            by_uid |= dict.fromkeys((u for u in c.uuids if u), b)
            if c.kind == "route":
                by_net |= dict.fromkeys(c.nets, b)
            elif c.kind == "part":
                by_ref |= dict.fromkeys(c.refs, b)
            elif c.what.startswith("board edge"):
                edge = b
    settings, other, parts = Block([], title="BOARD SETTINGS"), Block([], title="OTHER EDITS"), []
    for e in es:
        c = e.item
        home = next((by_uid[u] for u in e.uids if u in by_uid), None)
        if home is None and e.kind in ("segment", "arc", "via"):
            home = by_net.get(net_of(c))
        elif home is None and e.kind == "footprint":
            home = by_ref.get(prop(c, "Reference"))
            if home is None:  # neither moved nor rewired: a pad, a text or a drawing in it
                pad = any(k[0] == "pad" for f in e.fields for k in [f[0][0] if f[0] and isinstance(f[0][0], tuple) else f[1] or f[2]] if isinstance(k, tuple))
                at = tuple(map(float, (atoms(c, "at") + ("0", "0"))[:2]))
                home = Block([Change("part", "has changed pads" if pad else "has changed texts, drawings or properties", Point(at), set(), [prop(c, "Reference")], list(e.uids), pad)])
                parts.append(home)
        elif home is None and edge and "Edge.Cuts" in atoms(c, "layer"):
            home = edge
        elif home is None and e.kind == "zone":  # its clearance, its way to join pads, its name
            net = net_of(c)
            home = Block([Change("zone", f"{q(net)} {', '.join(map(ref, (atoms(c, 'layer') or atoms(c, 'layers'))[:4]))}: a setting changed", _where(c), {net} - {""}, [], list(e.uids),
                                 e.op != "~" or any(f[0] and f[0][0][0] not in ("name", "hatch", "filled_areas_thickness", "locked") for f in e.fields))])
            parts.append(home)
        (home or (settings if e.kind in SETTINGS else other)).edits.append(e)
    settings.weighty = any(e.kind in ("setup", "layers", "general", "netclass", "netclass_pattern", "netclass_assignment", "design_rule") for e in settings.edits)
    return [b for b in [*blocks, *parts, settings, other] if b.edits or b.changes]


def _where(c: tuple):
    pts = [tuple(map(float, x[1:-1].split(","))) for x in points(c) if re.fullmatch(r"\([-\d.]+,[-\d.]+\)", x)]
    return LineString(pts) if len(pts) > 1 else Point(pts[0]) if pts else Point(0, 0)


def full_rows(m: Mark, now: Baseline, loops: dict) -> tuple[list[Row], list[dict], int]:
    """(what the whole analysis says changed since the mark, plane results held, findings unchanged)."""
    d = plane = compare(m.base.result, now.result, m.base.board, now.board, m.base.stale, now.stale_fills)
    if m.good and m.good is not m.base:
        plane = compare(m.good.result, now.result, m.good.board, now.board, False, now.stale_fills)
    rows, m.losing, open_ = [], dict(m.lost), _open(m, now.board, [r for x in (d, plane) for k in ("gone", "better") for r in x[k]])
    there = {f["id"] for f in now.result["findings"]}
    for kind in ("worse", "new", "no_longer_checked", "better", "gone"):
        if kind == "better":
            rows += loop_rows(m.loops, loops)
        for r in [r for r in d[kind] if not _plane(r)] + [r for r in plane[kind] if _plane(r) and m.good]:
            short = _lost_text(m, kind, r, open_) or _row_text(kind, r)
            if kind == "gone" and set(r["nets"]) & open_:
                m.losing[r["before_id"]] = (r, m.now.board)
            rows.append(Row(short, short + (f". {prose(r['note'], r['nets'] + r['refs'], 300)}" if r["note"] else ""), set(r["refs"]), set(r["nets"]), (r["id"] or r["before_id"], kind)))
    for i, (r, was) in m.lost.items():  # what a torn net hid: seen again, or solved now that the net is whole
        if i in there or not torn(was, now.board, r["nets"]):
            del m.losing[i]
            if i not in there and not now.stale_fills:
                short = _row_text("gone", r)
                rows.append(Row(short, short, set(r["refs"]), set(r["nets"]), (i, "gone")))
    return rows, d["waiting_for_refill"], d["unchanged"]


def _open(m: Mark, now: Board, rows: list[dict]) -> set[str]:
    """The nets of these results that were whole at the mark and are torn now: nothing got better on them."""
    ground = {n for n, r in m.base.result["roles"].items() if r["role"] == "ground"}
    return torn(m.now.board, now, {n for r in rows for n in r["nets"]} - ground)


def _lost_text(m: Mark, kind: str, r: dict, open_: set[str]) -> str:
    """The line for a result that only left, or only came back, because its net was open meanwhile."""
    if kind in ("gone", "better") and (nets := set(r["nets"]) & open_):
        return f"{_row_text('open', r)}: {_some(sorted(map(q, nets)), 2)} is open now, so this is no repair"
    if kind == "new" and r["id"] in m.lost:
        was = m.lost[r["id"]][0]["change"].replace("→", "->")
        return f"{_row_text('back', r)}, not new: it was hidden while the net was open ({was.removeprefix('was ')} before)"
    return ""


def evaluate(m: Mark, now: Version, loops: dict, same_setup: bool = True) -> tuple[list[Block], list[Block], str, dict[str, str]]:
    """With a full analysis: (blocks worth sending, the others, those counted, part values)."""
    roles = _roles(m.base.result, now.base.result)
    blocks, filled = blocks_of(m.now, now, roles, _watched([m.loops, loops], m.base.result, now.base.result))
    rows, held, unchanged = full_rows(m, now.base, loops) if same_setup else ([], [], None)
    left = attach(blocks, rows, held, {n for n, r in roles.items() if r == "ground"})
    small = [b for b in blocks if not b.big]
    return [b for b in blocks if b.big], small, _counted(small, filled, unchanged, left + sum(b.held for b in small)), _values(m.now.board, now.board)


def _values(*boards: Board) -> dict[str, str]:
    return {fp.ref: fp.value for b in boards for fp in b.footprints}


# ---- the quick checks ---------------------------------------------------------------------------


def quick_checks(ctx, base: Baseline, go=lambda: True) -> tuple[dict, list[dict], list, bool]:
    """The checks that are quick and not about distant copper, on the whole board, against ``base``:
    (the comparison, the findings, the checks that ran, whether outdated fills held some back)."""
    missing, no_planes, _ = _fill_check(ctx)
    held = bool(missing or no_planes or stale_fills(ctx.board, 1))
    checks = [c for c in LOCAL if not held or c not in (check_switch_node, check_return_via)]
    found = [{**f.to_dict(), "decision": None} for c in checks if go() for f in unfinished.judged(ctx, c(ctx))]
    names = {c.__name__.removeprefix("check_") for c in checks}
    old = {**base.result, "findings": [f for f in base.result["findings"] if f["check"] in names or f["key"].startswith("decap:")]}
    d = compare(old, {**base.result, "findings": found, "roles": {n: {**r.to_dict(), "display": ctx.name(n)} for n, r in ctx.roles.items()}}, base.board, ctx.board, False, [])
    return d, found, checks, held


def quick_rows(m: Mark, d: dict, loops: dict, now: Board | None = None) -> list[Row]:
    """The same as ``full_rows`` from the quick checks: each line says that it is provisional."""
    rows, open_ = [], _open(m, now, d["gone"] + d["better"]) if now else set()
    for kind in ("worse", "new", "better", "gone"):
        if kind == "better":
            rows += [replace(r, short=f"QUICK {r.short}", full=f"QUICK {r.full}") for r in loop_rows(m.loops, loops)]
        for r in d[kind]:
            if _plane(r) and m.good is not m.base:
                continue  # the mark's fills were outdated: only the full analysis compares with an older version
            short = "QUICK " + (_lost_text(m, kind, r, open_) or _row_text(kind, r, ranks=False)).replace(LABELS["gone"], "NOT SEEN ANY MORE", 1)
            rows.append(Row(short, short, set(r["refs"]), set(r["nets"]), (r["id"] or r["before_id"], kind)))
    return rows


def local_run(path, last: Baseline) -> tuple[list[str], list[dict]]:
    """The quick checks on the saved board against the last full analysis, asked for by the agent."""
    d, found, checks, held = quick_checks(build_context(load_board(path), load_setup(path))[0], last)
    out = ["PROVISIONAL, local: plane gaps, edges, stitching and ranking not run" + ("; return vias and switch-node area held, zone fills are out of date or missing" if held else "")]
    rows = [_row_text(k, r, ranks=False) for k in ("worse", "new", "better") for r in d[k]]
    out += [*rows[:20], *[f"{len(rows) - 20} more"] * (len(rows) > 20)] or []
    out += ["No difference from the last full analysis in the checks that ran."] * (not rows)
    if k := len(d["gone"]) + len(d["no_longer_checked"]):
        out.append(f"{k} earlier findings were not seen in this run. Only a full run can say whether they are gone.")
    return [*out, f"{len(found)} findings from {len(checks)} checks, {d['unchanged']} as before."], found


# ---- the feed -----------------------------------------------------------------------------------


REFILLED = "No copper lies in another net's fill any more, so the zone fills count as current. Results that waited for them come with the full analysis."


class Feed:
    """What the agent has been told. One mark per board: agents on the same board share it.

    ``save`` answers a save from its edits, before any analysis; ``checked`` adds what the quick checks say, and
    ``full`` what the whole analysis says, to the same blocks. Then the mark moves on."""

    def __init__(self) -> None:
        self.lock = threading.RLock()  # guards what is below; held for short work only
        self.news = threading.Condition(self.lock)
        self.marks: dict = {}
        self.events: deque = deque(maxlen=KEEP)  # {"e", "path", "sha", "at", "lines"}: what since= counts
        self.blocks: dict[int, dict] = {}  # n -> {"n", "path", "at", "lines", "full", "uuids", "bbox"}
        self.e = self.n = 0
        self.newest: dict = {}  # path -> the last version that was read
        self.past: dict = {}  # path -> the last versions, to know one again
        self.state: dict = {}  # path -> {"counted", "note", "saves", "stage", "fills_stale", "unreadable"}
        self.hold: dict = {}  # path -> {"sha", "first", "until", "why"}: a save in the middle of an edit, not told yet
        self.reader = Reader()
        self.reading = threading.Lock()  # one file is read at a time
        self.pointer: dict | None = None  # what an agent points at; the page shows one line for it

    # -- what is said --

    def _event(self, path, v: Version, lines: list[str], kind: str = "") -> None:
        """``kind``: "matters" if a result changed; "settled" for a finished edit without one, which only goes to those who ask for it."""
        self.e += 1
        self.events.append({"e": self.e, "path": path, "sha": v.sha, "at": v.at, "live": v.live, "kind": kind, "lines": lines})
        self.news.notify_all()

    def _keep(self, path, v: Version, b: Block, lines: list[str], full: list[str], n: int) -> None:
        shape = unary_union([c.where for c in b.changes]) if b.changes else None
        self.blocks[n] = {"n": n, "path": path, "at": v.at, "lines": lines, "full": full, "nets": sorted(b.nets), "refs": sorted(b.refs), "uuids": list(dict.fromkeys([u for c in b.changes for u in c.uuids if u] + [u for e in b.edits for u in e.uids])),
                          "bbox": list(shape.bounds) if shape is not None and not shape.is_empty else None}
        for old in sorted(self.blocks)[:-KEEP]:
            del self.blocks[old]

    def _number(self) -> int:
        self.n += 1
        return self.n

    def _tell(self, path, m: Mark, v: Version, blocks: list[Block], values: dict, quiet: set, full: bool, note: str = "") -> None:
        """Send the blocks the agent does not have yet, what is new about those it has, and which of them are undone."""
        now = {b.ident(): b for b in blocks}
        for ident in [i for i in m.open if i not in now]:
            t = m.open.pop(ident)
            new = next((b for b in blocks if b.ident() not in m.open and (t.refs & b.refs or (t.nets & b.nets) - quiet)), None)
            if new is not None:
                new.replaces.append(t.n)
            else:
                self._event(path, v, [f"b:{t.n} is undone: back to how it was at {_clock(m.now.at)}."], "matters" if t.rows else "")
        for ident, b in now.items():
            rows = {r.key: r.short for r in b.rows}
            if ident in m.open:
                t = m.open[ident]
                b.about = b.about or t.about
                _, everything = render(b, t.n, values, full)
                news = [r.short for r in b.rows if _bare(t.rows.get(r.key, "")) != _bare(r.short)]
                off = [f"NOT CONFIRMED by the full analysis: {x}" for k, x in t.rows.items() if k not in rows and not (b.held and _CHECK_NAMES["return_gap"] in x)] if full else []
                if news or off:
                    more = [f"  {len(news) + len(off) - MAX_ROWS} more results: detail b:{t.n}"] * (len(news) + len(off) > MAX_ROWS)
                    self._event(path, v, [f"b:{t.n} {'FULL ANALYSIS' if full else 'QUICK CHECKS'} of {_head(b, values)}", *(f"  {x}" for x in [*news, *off][:MAX_ROWS]), *more], "matters")
                self._keep(path, v, b, self.blocks.get(t.n, {}).get("lines") or everything[:1], everything, t.n)
                t.rows = rows
            else:
                n = self._number()
                old = f", replaces {', '.join(f'b:{x}' for x in b.replaces)}" if b.replaces else ""
                lines, everything = render(b, n, values, full, old)
                if note:
                    first = f"b:{n} {note}{old}"
                    lines, everything = [first, f"  {len(b.edits)} items changed back: detail b:{n}"] if len(b.edits) > 3 else [first, *lines[1:]], [first, *everything[1:]]
                self._keep(path, v, b, lines, everything, n)
                self._event(path, v, lines, "matters" if b.rows else "")
                m.open[ident] = Told(n, b.refs, b.nets, rows, b.about)

    @staticmethod
    def _rename(m: Mark, blocks: list[Block], quiet: set) -> None:
        """A small further edit: the blocks stay the ones the agent has."""
        now = {b.ident(): b for b in blocks}
        for ident in [i for i in m.open if i not in now]:
            t = m.open[ident]
            if new := next((i for i, b in now.items() if i not in m.open and (t.refs & b.refs or (t.nets & b.nets) - quiet)), None):
                m.open[new] = m.open.pop(ident)

    def _small(self, path, v: Version, blocks: list[Block], values: dict, counted: str) -> str:
        """The groups that are only counted can be looked at too."""
        if not (es := [e for b in blocks for e in b.edits]):
            return counted
        b = Block([c for x in blocks for c in x.changes], edits=es)
        n = self._number()
        self._keep(path, v, b, [f"b:{n} {len(es)} small edits"], [f"b:{n} SMALL EDITS, only counted", *(f"  {x}" for x, _ in item_lines(es, True))], n)
        return f"{counted} (detail b:{n})"

    def _was(self, path, v: Version) -> Version | None:
        return next((p for p in reversed(self.past.get(path, ())) if edits(p.items, v.items)[0] == []), None)

    def _remember(self, path, v: Version) -> None:
        self.past.setdefault(path, deque(maxlen=8)).append(v)

    # -- the three stages --

    def read(self, path, data: bytes, project: bytes | None, at: float) -> Version:
        with self.reading:
            items = self.reader.read(data, project)
        return Version(load_board(path, data, items.root), items, hashlib.sha1(data).hexdigest()[:8], at, None, written(path))

    def of(self, now: Baseline) -> Version:
        with self.reading:
            items = self.reader.read(now.data, now.project)
        return Version(now.board, items, hashlib.sha1(now.data).hexdigest()[:8], now.at or 0, now, written(now.board.path))

    def save(self, path, v: Version) -> tuple[Mark, list[Block], dict, set] | None:
        """A save, before any analysis. Returns what the quick checks can add to, or None if nothing significant changed."""
        with self.lock:
            m, s = self.marks[path], self.state[path]
            s["saves"] += 1
            roles, watched = _roles(m.base.result), _watched([m.loops], m.base.result)
        blocks, filled = blocks_of(m.now, v, roles, watched)
        self.newest[path] = v
        values, quiet = _values(m.now.board, v.board), {n for n, r in roles.items() if r == "ground"}
        open_, why = halfway(m.now.board, v.board, [b for b in blocks if not b.source], quiet) if m.now.board is not v.board else (set(), [])
        for b in blocks:  # however small, an edit that tears a net counts
            b.weighty |= bool(open_ & (b.nets | {n for c in b.of("part") for n in c.nets}))
        big, small = [b for b in blocks if b.big], [b for b in blocks if not b.big]
        since = blocks_of(m.last, v, roles, watched)[0] if m.last else blocks
        same = not any(b.big for b in since)  # compared with what the agent heard last
        back = self._was(path, v) if big and not same else None
        stale = bool(stale_fills(v.board, 1))
        with self.lock:
            if self.marks.get(path) is not m:
                return None  # a full analysis came first
            if self._wait_for_more(path, v, why):
                s["counted"], s["note"], s["stage"], s["fills_stale"] = "", "", "held", stale
                return None
            s["counted"], s["note"], s["stage"] = self._small(path, v, small, values, _counted(small, filled, None, 0)), "", "quick"
            refilled, s["fills_stale"] = s["fills_stale"] and not stale and m.held, stale  # news only if a result waits for it
            if same and m.last or not big and not m.open:
                self._rename(m, big, quiet)
                if refilled:
                    self._event(path, v, [REFILLED])
                return None
            note = f"BACK to how the whole board was at {_clock(back.at)} (version {back.sha})" if back and back is not m.now else ""
            self._ready = (path, m, v, big, values, quiet, note, refilled)
        return m, big, values, quiet, v

    def _wait_for_more(self, path, v: Version, why: list[str]) -> bool:
        """Is this save to be kept back? Every further save that is not finished either starts the wait again, up to a limit."""
        old = self.hold.pop(path, None)
        if not why:
            return False
        t = time.time()
        first = old["first"] if old else t
        until = min(t + HOLD_S, first + HOLD_MOST_S)
        self.hold[path] = {"sha": v.sha, "first": first, "until": until, "why": why}
        return until > t

    def at_work(self, path) -> None:
        """The user is busy in KiCad, so a save that is held back goes on waiting, up to the limit."""
        if h := self.hold.get(path):
            h["until"] = max(h["until"], min(time.time() + HOLD_S / 2, h["first"] + HOLD_MOST_S)) if h["until"] > time.time() else h["until"]

    def holding(self, path, sha1: str) -> dict | None:
        """The wait that this version of the file is under, if it is not over."""
        h = self.hold.get(path)
        return h if h and sha1.startswith(h["sha"]) and time.time() < h["until"] else None

    def settled(self, path, v: Version, blocks: list[Block], values: dict) -> None:
        """An edit that came to rest and changed no result."""
        lines = [x for b in blocks for x in [_head(b, values), *(f"  {t}" for t, _ in item_lines(b.edits)[:8]), *(f"  @ {t}" for t in b.about[:3])]]
        self._event(path, v, ["FINISHED, and no quick check says anything else because of it:", *lines[:40]], "settled")

    def answer(self) -> None:
        """Send the first answer: with the quick checks in it if they were done in time."""
        with self.lock:
            if (r := self.__dict__.pop("_ready", None)) and self.marks.get(r[0]) is r[1]:
                path, m, v, big, values, quiet, note, refilled = r
                self._tell(path, m, v, big, values, quiet, False, note)
                if refilled:
                    self._event(path, v, [REFILLED])
                m.last = v
                self._remember(path, v)

    def checked(self, path, m: Mark, v: Version, big: list[Block], values: dict, quiet: set, rows: list[Row]) -> None:
        """What the quick checks say, tied to the blocks. What belongs to none of them waits for the full analysis."""
        attach(big, rows, [], quiet, alone=False)
        with self.lock:
            if self.marks.get(path) is not m:
                return
            if "_ready" in self.__dict__:
                self.answer()
            elif m.last is v:
                self._tell(path, m, v, big, values, quiet, False)

    def look(self, path, what: str, live: Version | None = None) -> tuple[Version, list[str]]:
        """What is there now, in the notation of the edits. ``live``: the board as KiCad has it, if that is another than the file."""
        with self.lock:
            v = live or self.newest.get(path)
            m = self.marks.get(path)
            v = v or m.now
        return v, look(v.items, Facts(build_context(v.board, load_setup(path))[0], m.loops if m else {"loops": []}, bool(stale_fills(v.board, 1))), what)

    def full(self, path, now: Baseline, key: str, loops) -> None:
        """The whole analysis of the saved file is there. ``loops()``: the loop list of ``now``."""
        with self.lock:
            m = self.marks.get(path)
            s = self.state.setdefault(path, {"counted": "", "note": "", "saves": 0, "stage": "", "fills_stale": now.stale, "unreadable": ""})
            s["stage"] = "full"
        if m and now is m.base:
            return
        v, view = self.of(now), loops()
        self.newest[path] = v
        if m is None or now.data == m.base.data and key != m.key:
            with self.lock:
                s["note"] = "Watching starts here." if m is None else "Setup or loop answers changed: a new mark, nothing to compare."
                self.marks[path] = Mark(v, None if now.stale else now, view, key)
                self._remember(path, v)
            return
        same = key == m.key
        blocks, small, counted, values = evaluate(m, v, view, same)
        if same:
            _still(blocks, now.result)
        if any(b.changes and b.ident() not in m.open for b in blocks):
            place(blocks, Facts(build_context(now.board, load_setup(path))[0], view, now.stale, m.now.board))
        quiet = {n for n, r in _roles(now.result).items() if r == "ground"}
        with self.lock:
            s["note"] = "" if same else "Setup or loop answers changed as well: findings and loops were not compared across that."
            if m.held and not now.stale:
                for b in blocks:
                    b.title = "RESULTS held until the refill, for the edits before it"
                if same and not blocks:
                    s["note"] = "The zones are filled again; none of the held plane results changed enough to list."
            s["counted"] = self._small(path, v, small, values, counted)
            told = bool(m.open)
            self._tell(path, m, v, blocks, values, quiet, True)
            if blocks or told or not same:
                held = now.stale and (m.held or any(b.held for b in blocks))
                self.marks[path] = Mark(v, now if not now.stale else m.good if same else None, view, key, held=held, lost=getattr(m, "losing", {}) if same else {})
                self._remember(path, v)


def place(blocks: list[Block], facts: Facts) -> None:
    """Say of each block where it belongs. Facts are an extra: without them the edits still go out."""
    for b in blocks:
        with suppress(Exception):
            if not b.source:
                b.about = about(facts, b.changes)


def _bare(row: str) -> str:
    """A result without what only the full analysis adds, to see whether it says the same."""
    return re.sub(r" \(place \d+ in the list\)$", "", row.removeprefix("QUICK ")).replace("NOT SEEN ANY MORE", LABELS["gone"], 1)


def _clock(t) -> str:
    return time.strftime("%H:%M:%S", time.localtime(t)) if t else "?"


# ---- the loops along the copper -------------------------------------------------------------------


class CopperLengths:
    """How long each hot loop is along the copper (copper_path.py), measured in the background, behind everything else. Each
    result belongs to one saved file and one path: when either is another, it is not given out any more."""

    def __init__(self, the_state, loop_ctx, loop_list) -> None:
        self.the_state, self.loop_ctx, self.loop_list = the_state, loop_ctx, loop_list
        self.lock = threading.Lock()
        self.worker: threading.Thread | None = None
        self.again = False
        self.known: tuple = (None, {})  # (board file, what was measured: only what changed is measured again)
        self.got: tuple = (None, {}, "")  # ((file, sha1), {loop id: (its path, data)}, what went wrong)

    @staticmethod
    def path_of(row: dict) -> str:
        return json.dumps([[(s["ref"], s["pin"], s["pad"], s["at"]) for s in row["steps"]], row["return_net"], row["missing"]])

    def start(self) -> None:
        with self.lock:
            if self.worker and self.worker.is_alive():
                self.again = True
                return
            self.again = False
            self.worker = threading.Thread(target=self._run, daemon=True)
            self.worker.start()

    def _run(self) -> None:
        while True:
            try:
                self._measure()
            except (Superseded, HTTPException):
                pass  # saved again, or another board was opened: whoever sees to that asks anew
            with self.lock:
                if not self.again:
                    self.worker = None
                    return
                self.again = False

    def _measure(self) -> None:
        state = self.the_state()
        with self.loop_ctx() as (path, ctx):
            view = self.loop_list(path)
            loops = [copy.copy(l) for l in find_loops(ctx).loops]  # an answer given meanwhile changes the originals
        if state.history.current.stale:
            return
        key, paths = (path, view["sha1"]), {r["id"]: self.path_of(r) for r in view["loops"]}
        if self.known[0] != path:
            self.known = (path, {})
        try:
            out, wrong = of_loops(ctx, loops, self.known[1], self._step(path, view["sha1"])), ""
        except Superseded:
            raise
        except Exception as e:  # an extra: the loops themselves are not touched by it
            out, wrong = {}, f"{type(e).__name__}: {e}"
        self.got = (key, {i: (p, out.get(i)) for i, p in paths.items()}, wrong)

    def _step(self, path, sha1):
        """What the measuring calls every few milliseconds: it ends at once when the file changes, and waits while a save is looked at."""
        pace = self.the_state().pace
        look = lambda: (st := path.stat()) and (st.st_mtime_ns, st.st_size)  # noqa: E731

        def step() -> None:
            try:
                same = look() == was
            except OSError:
                same = False
            if not same:
                raise Superseded(f"{path.name} was saved again")
            if not pace.idle.is_set():
                pace.idle.wait(MAX_PAUSE_S)
        try:
            was = look()
        except OSError:
            raise Superseded(f"{path.name} is gone") from None
        pace.step(path, sha1)()  # is the file still the one that was analysed?
        return step

    def now(self) -> dict:
        """{"sha1", "state": ready | working | fills_stale | failed, "loops": {id: data}}; asks for what is missing."""
        state = self.the_state()
        with self.loop_ctx() as (path, _):
            view = self.loop_list(path)
        if state.history.current.stale:
            return {"sha1": view["sha1"], "state": "fills_stale", "loops": {}}
        key, got, wrong = self.got
        if key != (path, view["sha1"]):
            got, wrong = {}, ""
        loops, missing = {}, False
        for r in view["loops"]:
            p, data = got.get(r["id"], (None, None))
            if p != self.path_of(r):
                missing = True
            elif data:
                loops[r["id"]] = {**data, "confirmed": r["state"] in ("confirmed", "corrected", "drawn")}
        if missing:
            self.start()
        return {"sha1": view["sha1"], "state": "working" if missing else "failed" if wrong else "ready", "loops": loops}


# ---- watching the file ---------------------------------------------------------------------------


class Watch:
    """Looks at the file ten times a second while an agent waits, and answers a save as soon as it is whole on disk."""

    def __init__(self, the_state, loops_now, reanalyse, copper: CopperLengths) -> None:
        self.the_state, self.loops_now, self.reanalyse, self.copper = the_state, loops_now, reanalyse, copper
        self.lock = threading.Lock()
        self.worker: threading.Thread | None = None
        self.turn = 0  # counts the looks
        self.did: dict = {}  # path -> what was dealt with last
        self.shas: dict = {}  # path -> (stamp, sha1, rules)

    @staticmethod
    def stamp(path) -> tuple:
        out = []
        for e in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
            try:
                st = path.with_suffix(e).stat()
                out += [st.st_mtime_ns, st.st_size]
            except OSError:
                out.append(None)
        return tuple(out)

    def job(self, path) -> tuple | None:
        """What there is to do now, or None."""
        state = self.the_state()
        with state.lock:
            if state.path != path or state.writing:
                return None
            now, gate = state.history.current, state.gate[1]
        stamp = self.stamp(path)
        if stamp[0] is None:
            return None
        if (known := self.shas.get(path)) is None or known[0] != stamp:
            try:
                known = self.shas[path] = (stamp, file_fingerprint(path)["sha1"], rules_key(path))
            except OSError:
                return None
        if state.feed.holding(path, known[1]):
            return None if self.did.get(path) == ("quick", known[1], known[2]) else ("quick", known[1], known[2])
        if known[1] == now_sha(now) and known[2] == gate:
            if state.reranking == "running":
                return None
            return ("full", id(now), json.dumps([now.setup_key, load_setup(path).loops], sort_keys=True))
        return ("quick", known[1], known[2])

    def tick(self, path) -> bool:
        """Start what there is to do. True while something is under way."""
        with self.lock:
            if self.worker and self.worker.is_alive():
                return True
            job = self.job(path)
            if job is None or self.did.get(path) == job:
                return False
            self.worker = threading.Thread(target=self.run, args=(path,), daemon=True)
            self.worker.start()
            return True

    def run(self, path) -> None:
        while (job := self.job(path)) and self.did.get(path) != job:
            try:
                (self.full if job[0] == "full" else self.quick)(path, job)
            except Exception as e:  # e.g. a half-written file: looked at again when it changes, or by the full analysis
                feed = self.the_state().feed
                with feed.lock:
                    feed.state.setdefault(path, {})["unreadable"] = f"{type(e).__name__}: {e}"
            self.did[path] = job

    def full(self, path, job) -> None:
        state = self.the_state()
        state.feed.full(path, state.history.current, job[2], self.loops_now)

    def quick(self, path, job) -> None:
        state = self.the_state()
        feed, pace, t0 = state.feed, state.pace, time.time()
        if path not in feed.marks:  # the file moved on before the agent came: start from what was analysed
            now = state.history.current
            feed.full(path, now, json.dumps([now.setup_key, load_setup(path).loops], sort_keys=True), self.loops_now)
        self.turn += 1
        pace.idle.clear()
        v = got = ctx = None
        was = feed.marks[path].now.board
        try:
            for _ in range(25):  # until it is whole: KiCad may still be writing it
                stamp = self.stamp(path)
                try:
                    data, pro = path.read_bytes(), path.with_suffix(".kicad_pro")
                    v = feed.read(path, data, pro.read_bytes() if pro.exists() else None, stamp[0] / 1e9)
                    if self.stamp(path) == stamp:
                        break
                except (ValueError, OSError, IndexError, TypeError) as e:
                    err = e
                time.sleep(0.1)
            else:
                raise ValueError(f"the file is not whole ({err})")
            with feed.lock:
                feed.state[path]["unreadable"] = ""
            got = feed.save(path, v)
            if got:
                with suppress(Exception):  # the edits go out without facts then
                    ctx = build_context(v.board, load_setup(path))[0]
                    place(got[1], Facts(ctx, got[0].loops, feed.state[path]["fills_stale"], was))
        finally:  # the full analysis follows in any case
            rest = threading.Thread(target=self.rest, args=(path, stamp, got, ctx, self.turn), daemon=True)
            rest.start()
        if got:
            rest.join(max(0.05, min(max(v.at, t0 - 0.5) + ANSWER_S - time.time(), ANSWER_S)))
            feed.answer()  # the edits alone, unless the checks have sent them

    def rest(self, path, stamp, got, ctx, turn) -> None:
        """The quick checks, then the full analysis; both only while the file is still the one they are about."""
        state = self.the_state()
        go = lambda: self.stamp(path) == stamp  # noqa: E731
        try:
            if got and ctx:
                m, big, values, quiet, v = got
                view = loop_view(ctx)
                d = quick_checks(ctx, m.base, go)[0]
                if go():
                    state.feed.checked(path, m, v, big, values, quiet, quick_rows(m, d, view, v.board))
        except Exception:  # the full analysis follows and says what cannot be checked
            pass
        if turn == self.turn:  # else the look at a newer save has its own
            state.pace.idle.set()
        if go():
            with suppress(Exception):  # what went wrong is in the state of the advisor
                self.reanalyse()
                self.copper.start()  # last: nothing waits for it


def now_sha(b: Baseline) -> str:
    return b.result["board"]["fingerprint"]["sha1"]


class LocalReq(BaseModel):
    scale: str = "local"  # diff | local


class PointReq(BaseModel):
    id: str  # f:, l: or b:
    note: str = ""
    show: bool = True  # False: only say which items it is about


def add_routes(app, the_state, _require, _loop_ctx, _loop_list, reanalyse) -> None:
    """GET /api/feed, GET /api/loops/copper, POST /api/feed/local and POST /api/pointer. None of them writes a file or calls KiCad."""
    def loops_now() -> dict:
        with _loop_ctx() as (path, _):
            return _loop_list(path)

    copper = CopperLengths(the_state, _loop_ctx, _loop_list)
    watch = Watch(the_state, loops_now, reanalyse, copper)
    live = Live(the_state, watch)

    def pointed(id: str) -> tuple[list, list | None, str, list, list]:
        """(uuids, box, label, nets, parts) of an f:, l: or b: id."""
        path, result = _require()
        kind, _, key = id.partition(":")
        x = pts = None
        if kind == "f":
            x = next((x for x in result["findings"] if x["id"] == key), None)
        elif kind == "l":
            x = next((x for x in loops_now()["loops"] if x["id"] == key), None)
            pts = [s["at"] for s in (x or {}).get("steps") or []]
        elif kind == "b":
            x = next((x for x in list(the_state().feed.blocks.values()) if str(x["n"]) == key and x["path"] == path), None)
        if x is None:
            raise HTTPException(404, f"{q(id)} is not on the board as it is now")
        uuids = [s["pad"] for s in x.get("steps") or []] if kind == "l" else x["item_uuids"] if kind == "f" else x["uuids"]
        nets, refs = (x["nets"], x["refs"]) if kind != "l" else ([x["switch_net"]] if x.get("switch_net") else [], [s["ref"] for s in x.get("steps") or []])
        return uuids, [*map(min, *pts), *map(max, *pts)] if pts and len(pts) > 1 else x.get("bbox"), prose(x["lines"][0].partition(" ")[2] if kind == "b" else x["title"], limit=160), list(nets), list(refs)

    pages = add_view_routes(app, the_state, _require, pointed, live.current, lambda: live.said)
    add_act_routes(app, _require)
    add_drc_route(app, _require, lambda: the_state().history.current.stale)

    @app.get("/api/loops/copper")
    def loops_copper():
        """How long the loops are along the copper. Ask again while it says "working"."""
        return copper.now()

    @app.get("/api/feed")
    def feed(since: int = -1, detail: int = 0, part: int = 1, wait: float = 0, about: bool = False, look: str = "", kind: str = ""):
        """What is new after event ``since``, of one ``kind`` or all but the settled ones; waits up to ``wait`` seconds for it. A save is answered in here (``Watch``)."""
        path, _ = _require()
        state = the_state()
        f = state.feed
        if detail:
            b = f.blocks.get(detail)
            if b is None:
                raise HTTPException(404, f"there is no block b:{detail}: the last {KEEP} are kept, and none after a restart of the advisor")
            return {"lines": page(b["full"], f"b:{detail}", part)}
        if look:
            now = state.history.current
            if path not in f.marks:
                watch.tick(path)
            try:
                if path not in f.marks and path not in f.newest:
                    f.newest[path] = f.of(now)
                v, lines = f.look(path, look[:200], (live.current(path) or (None,))[0])
            except ValueError as e:
                raise HTTPException(422, str(e))
            return {"lines": page(lines, q(look[:60]), part), "sha": v.sha, "saved_at": v.at, "path": str(path), "live": v.live}
        if about:  # once, when an agent arrives
            with state.lock:
                now, fab, asked = state.history.current, state.result.get("fab") or {}, (state.result.get("questions") or {}).get("open") or []
            return {"map": board_map(now.board, now.result, loops_now(), f.of(now).items), "fills": fills(now.board, now.stale_fills), "rules": rules(path), "format": file_format(now.board.version),
                    "fab": fab.get("name") or "", "questions": [str(x["text"]) for x in asked if x.get("text")], "kicad_runs": kicad_runs(), "page": pages.state()}
        t0 = time.monotonic()
        if since >= 0:
            live.ask(path)
            while live.seen(path) is None and time.monotonic() - t0 < 3:  # the first look takes a moment
                time.sleep(0.05)
        while True:
            live.asked = time.monotonic() if since >= 0 else live.asked
            busy = watch.tick(path)
            with f.lock:
                top = f.e
                got = [e for e in f.events if e["path"] == path and e["e"] > since >= 0 and (e["kind"] == kind if kind else e["kind"] != "settled")]
                if got or not busy and time.monotonic() - t0 >= min(wait, MAX_WAIT_S) or time.monotonic() - t0 > max(min(wait, MAX_WAIT_S), GRACE_S):
                    break
                f.news.wait(0.05 if busy else 0.1)
            if state.path != path:
                raise HTTPException(412, f"another window opened {state.path.name} in the meantime")
        with state.lock:
            now, seq = state.history.current, state.history.seq
        with f.lock:
            s = {"counted": "", "note": "", "saves": 0, "stage": "", "unreadable": "", "fills_stale": now.stale} | f.state.get(path, {})
            f.state.get(path, {}).update(saves=0, note="") if since >= 0 else None
            first = f.events[0]["e"] if f.events else f.e + 1
        job = watch.job(path)
        current = bool(job and job[0] == "full")
        gone = watch.stamp(path)[0] is None
        h = f.holding(path, watch.shas[path][1]) if path in watch.shas else None
        held = {"why": h["why"][:4], "more": max(0, len(h["why"]) - 4), "left": round(h["until"] - time.time())} if h else None
        return {**s, "session": state.session, "path": str(path), "last": top, "missed": max(0, first - since - 1) if 0 <= since < top else 0,
                "saved_at": watch.shas[path][0][0] / 1e9 if path in watch.shas else now.at, "held": held, "sha": watch.shas[path][1][:8] if path in watch.shas else now_sha(now)[:8],
                "current": current, "settling": busy, "stale": not current, "unreadable": "the board file is gone" if gone else (state.unreadable or {}).get("reason", "") if not current else "",
                "writing": state.writing, "kicad": live.seen(path), "not_checked": [f"{c['name']} ({c['status']})" for c in now.result["lists"]["not_checked"]],
                "blocks": [{k: e[k] for k in ("e", "at", "sha", "live", "lines")} for e in got]}

    @app.post("/api/feed/local")
    def local(req: LocalReq):
        """A quick look at the saved file. Nothing is kept: neither the mark nor the page changes."""
        path, _ = _require()
        state = the_state()
        with state.lock:
            now, m = state.history.current, state.feed.marks.get(path)
        feed = state.feed
        try:
            if req.scale != "diff":
                return {"lines": local_run(path, now)[0]}
            pro = path.with_suffix(".kicad_pro")
            with feed.reading:
                new = feed.reader.read(path.read_bytes(), pro.read_bytes() if pro.exists() else None)
            es, filled = edits((m.now if m else feed.of(now)).items, new)
        except Exception as e:  # a half-written file fails in many ways
            raise HTTPException(422, f"the saved file could not be read just now ({type(e).__name__})")
        lines = item_lines(es) or [("No item of the file changed since then.", 0)]
        since = f"since the version of {_clock((m.now if m else now).at)}"
        return {"lines": [f"EDITS ONLY, diff: no check ran; {since}", *(x for x, _ in lines[:40]), *[f"{sum(n for _, n in lines[40:])} more items"] * (len(lines) > 40), *[f"{filled} zones refilled"] * bool(filled)]}

    @app.post("/api/pointer")
    def point(req: PointReq):
        """What an agent wants the user to look at. The page shows one line for it; the view stays where it is."""
        state = the_state()
        uuids, bbox, label, _, _ = pointed(req.id)
        p = {"id": req.id, "label": label, "note": prose(req.note, limit=200), "bbox": bbox, "uuids": uuids[:500], "at": time.time()}
        if req.show:
            with state.lock:
                state.feed.pointer = p | {"n": (state.feed.pointer or {"n": 0})["n"] + 1}
        return p
