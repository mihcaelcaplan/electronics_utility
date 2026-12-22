"""What changed on the open board since an agent last looked, in the few blocks worth a comment (docs/mcp-server-spec.md).

The mark is the version the agent knows. A burst of saves is settled once (``Feed.settle``): the difference
mark -> latest is grouped by place, and only groups with a significant change become blocks. Small changes do
not move the mark, so they add up. Nothing here calls KiCad or writes a file, and every line is made for an
agent: names from the board go through ``quoting``."""

from __future__ import annotations

import json
import math
import threading
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field

from fastapi import HTTPException
from pydantic import BaseModel
from shapely.geometry import GeometryCollection, LineString, Point, box
from shapely.ops import unary_union

from .analysis import _CHECK_NAMES, _fill_check, build_context, file_fingerprint
from .board import Board, load_board
from .checks import _check_decoupling, check_connector, check_io_ground, check_return_via, check_switch_node
from .compare import NEAR_MM, STITCH_NOISE_MM2, TINY_SHARE, Baseline, _by_uuid, compare, match_names, stale_fills
from .drc import rules_key
from .loops import check_hot_loop
from .project import load_setup
from .quoting import prose, q, ref
from .roles import FAST_ROLES, is_ic

QUIET_S, FORCE_S = 20.0, 180.0  # a burst is over after this long without a save, or has gone on for this long
MOVE_MM, LENGTH_MM, LENGTH_SHARE = 0.5, 1.0, 0.05  # own choices (spec): what counts for parts and for traces
MAX_NETS, MAX_ROWS, MAX_CHARS, KEEP, MAX_DETAIL = 8, 5, 1000, 50, 100
LABELS = {"worse": "WORSE", "new": "NEW", "no_longer_checked": "NOT CHECKED ANY MORE", "better": "BETTER", "gone": "NO LONGER REPORTED"}
LOCAL = [check_hot_loop, check_connector, check_io_ground, check_switch_node, check_return_via, _check_decoupling]


@dataclass
class Change:
    kind: str  # part | route | gnd_via | zone
    what: str  # its line, without the name for parts
    where: object  # the changed copper or the part
    nets: set = field(default_factory=set)
    refs: list = field(default_factory=list)
    uuids: list = field(default_factory=list)
    big: bool = False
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

    def add(fp, texts, real: bool, group: tuple, old=None) -> None:
        shape = unary_union([box(*x.bbox) if x.bbox else Point(x.at) for x in (fp, old) if x])
        out.append(Change("part", ", ".join(texts), shape, {p.net for p in fp.pads if p.net}, [fp.ref], [fp.uuid],
                          real and (fp.ref in watched or is_ic(fp) or fp.prefix in ("J", "P", "CN", "X")), group))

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
            add(a, moved + texts, far >= MOVE_MM or bool(texts), ("moved", round(dx, 1), round(dy, 1), *texts) if moved else ("same", *texts), b)
    for b in left_b:
        if b.ref not in again:
            add(b, ["removed"], True, ("removed",))
    for a in left_a:
        if a.ref not in again:
            add(a, ["added"], True, ("added",))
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
        texts, big, total = [], False, sum(was[n, l] for l in before.copper_layers)
        for l in after.copper_layers:
            old, new = [t for t in t_out if t.layer == l], [t for t in t_in if t.layer == l]
            if not old and not new or _same_copper(old, new):
                continue
            b, a = was[n, l], now[n, l]
            texts.append(f"{ref(l)} " + (f"+{a:.1f} mm" if b < 0.05 else f"{b:.1f} -> {a:.1f} mm" if abs(a - b) >= 0.05 else f"redrawn, still {a:.1f} mm")
                         + (", other width" if old and new and {t.width for t in old} != {t.width for t in new} else ""))
            big |= abs(a - b) >= max(LENGTH_MM, LENGTH_SHARE * total) or (b < 0.05) != (a < 0.05)
        moved = ({v.uuid for v in v_out} & {v.uuid for v in v_in}) - {""}
        for k, word in ((len(v_in) - len(moved), "added"), (len(v_out) - len(moved), "removed"), (len(moved), "moved or resized")):
            if k:
                texts.append(f"{k} via{'s' if k > 1 else ''} {word}")
        if texts:
            items = [*t_out, *t_in, *v_out, *v_in]
            where = GeometryCollection([LineString(x.pts) if hasattr(x, "pts") else Point(x.at) for x in items])
            out.append(Change("route", f"{q(n)} ({role.replace('_', ' ')}): {', '.join(texts)}", where, {n}, [], [x.uuid for x in items],
                              (big or len(v_in) != len(v_out)) and role in FAST_ROLES))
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
class Block:
    changes: list[Change]
    rows: list[tuple[str, str]] = field(default_factory=list)  # (line, longer line for ``detail``)
    held: int = 0
    title: str = "RESULTS that share no net or part with an edit"  # without changes

    @property
    def big(self) -> bool:
        return bool(self.rows) or any(c.big for c in self.changes)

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
        elif to := next((m for m in merged if len(m.changes) < MAX_NETS and any(x.where.distance(c.where) <= NEAR_MM for x in m.changes)), None):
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
    return text + (f" (place {r['rank']} in the list)" if ranks and r["top"] else "") + (" (waived by the user)" if r["decision"] == "waived" else "")


def loop_rows(before: dict, after: dict) -> list[tuple[str, set, set]]:
    """[(line, refs, nets)] for loops that need a look, close through another capacitor, changed size or are lost."""
    out, used = [], set()
    old, ids = {l["id"]: l for l in before["loops"]}, {l["id"] for l in after["loops"]}
    spare = {(l["owner"], l.get("switch_net")): l for l in before["loops"] if l["id"] not in ids}
    lost = {x["ref"]: x for x in after["not_known"] if x["ref"] not in {y["ref"] for y in before["not_known"]}}

    def add(l, text: str, tag: str = "", was: dict | None = None) -> None:
        out.append((f"LOOP {tag}{ref(l['owner'])} {q(l.get('switch_net') or l['kind'])}: {text}",
                    {l["owner"], *(s["ref"] for x in (l, was or {}) for s in x.get("steps") or [])}, {l.get("switch_net")} - {None, ""}))  # a part it left counts too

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
    done = {r for _, refs, _ in out for r in refs}
    return out + [(f"LOOP {ref(r)}: loop not known: {prose(x['reason'], x.get('switch_nets') or [], 160)}", {r}, set(x.get("switch_nets") or []))
                  for r, x in lost.items() if r not in done]


def attach(blocks: list[Block], rows: list[tuple[str, str, set, set]], held: list[dict], quiet: set[str]) -> int:
    """Put each result with the change that shares a part or net with it (``quiet``: ground nets join nothing);
    the rest in a block of their own. Returns how many held results belong to no block."""
    def home(refs, nets):
        return next((b for b in blocks if any(set(c.refs) & refs or (c.nets & nets) - quiet for c in b.changes)), None)

    elsewhere, left = Block([]), 0
    for short, full, refs, nets in rows:
        (home(refs, nets) or elsewhere).rows.append((short, full))
    for r in held:
        if b := home(set(r["refs"]), set(r["nets"])):
            b.held += 1
        else:
            left += 1
    if elsewhere.rows:
        blocks.append(elsewhere)
    return left


def _some(xs: list[str], n: int = 4) -> str:
    return ", ".join(xs[:n]) + (f" +{len(xs) - n} more" if len(xs) > n else "")


def _head(b: Block, values: dict[str, str]) -> list[str]:
    parts, routes, zones, vias = (b.of(k) for k in ("part", "route", "zone", "gnd_via"))
    at = lambda cs: "near ({0.x:.1f}, {0.y:.1f}) mm".format(unary_union([c.where for c in cs]).centroid)  # noqa: E731
    if parts:
        out = [f"PART {ref(parts[0].refs[0])} {q(values.get(parts[0].refs[0], ''))} {parts[0].what}" if len(parts) == 1 else
               f"{len(parts)} PARTS {_some([ref(c.refs[0]) for c in parts], 6)}: {parts[0].what.split(', to (')[0]}"]
        out += [f"  Route {c.what}" for c in routes[:2]] or ["  No traces changed with " + ("it." if len(parts) == 1 else "them.")]
        out += [f"  Routes of {len(routes) - 2} more nets changed"] * (len(routes) > 2)
    elif routes:
        name, _, what = routes[0].what.partition("): ")
        out = [f"ROUTING {name}) {at(routes[:1])}", f"  {what}"] + [f"  Also {_some([c.what.partition(' (')[0] for c in routes[1:]])}"] * (len(routes) > 1)
    elif zones:
        out = [f"OUTLINE {zones[0].what}, {at(zones)}"]
    else:
        out = ["GROUND VIAS " + at(vias) if vias else b.title]
    if vias:
        out.append("  " + _some([f"{n} {t.replace('via', 'vias') if n > 1 else t}" for t, n in Counter(c.what for c in vias).items()]))
    return out


def render(b: Block, n: int, values: dict[str, str], remind: str = "") -> tuple[list[str], list[str]]:
    """(the block as an agent gets it, everything in it)."""
    lines = _head(b, values)
    lines[0] = f"b:{n} {lines[0]}"
    if b.rows:
        lines += [f"  {s}" for s, _ in b.rows[:MAX_ROWS]] + [f"  {len(b.rows) - MAX_ROWS} more results: detail b:{n}"] * (len(b.rows) > MAX_ROWS)
    else:
        lines.append(f"  A change, not a concern: no {'result that could be compared' if b.held else 'checked result'} changed with it.")
    if b.held:
        lines.append(f"  HELD: {b.held} plane result{'s' if b.held > 1 else ''}. Zone fills are older than this copper.{remind}")
    while sum(map(len, lines)) + len(lines) > MAX_CHARS and len(lines) > 2:  # names are cut already, so this is rare
        lines = [*lines[:-2], f"  Cut short: detail b:{n}"]
    raw = [f"{ref(c.refs[0])} {c.what}" if c.kind == "part" else f"{c.what} at ({c.where.x:.1f}, {c.where.y:.1f})" if c.kind == "gnd_via" else c.what for c in b.changes]
    full = [f"b:{n} in full", *(f"  {x}" for x in raw), *(f"  {x}" for _, x in b.rows)]
    return lines, full if len(full) <= MAX_DETAIL else [*full[: MAX_DETAIL - 1], f"  and {len(full) - MAX_DETAIL + 1} more lines"]


def _counted(blocks: list[Block], unchanged: int | None, held: int) -> str:
    n = Counter(c.kind for b in blocks for c in b.changes)
    words = {"part": ("part change", "part changes"), "route": ("net rerouted", "nets rerouted"), "gnd_via": ("ground via", "ground vias"), "zone": ("outline change", "outline changes")}
    out = [f"{n[k]} {w[n[k] > 1]}" for k, w in words.items() if n[k]]
    out += [f"{held} plane results held until the zones are refilled"] * bool(held)
    return ", ".join(out + [f"{unchanged} findings unchanged"] * (unchanged is not None))


# ---- the feed -----------------------------------------------------------------------------------


@dataclass
class Mark:
    base: Baseline
    good: Baseline | None  # the newest known version whose fills were good: plane results are compared with it
    loops: dict
    key: str  # setup and loop answers
    seq: int
    first: float | None = None  # when the burst going on now was first seen
    told: bool = False  # the refill reminder was given for this stretch of outdated fills
    done: tuple = (None, "", "")  # the version already settled without a block, what was only counted in it, and a note


def evaluate(m: Mark, now: Baseline, loops: dict, same_setup: bool = True) -> tuple[list[Block], str, dict[str, str]]:
    """(blocks worth sending, what was only counted, part values)."""
    old, new = m.base.result, now.result
    roles = {n: r["role"] for res in (old, new) for n, r in res["roles"].items()}
    watched = {r for res in (old, new) for f in res["findings"] for r in f["refs"]} | {c["ref"] for c in new["setup"]["connectors"]}
    watched |= {s["ref"] for v in (m.loops, loops) for l in v["loops"] for s in l.get("steps") or []}
    blocks = group(diff(m.base.board, now.board, roles, watched))
    rows, held, unchanged = [], [], None
    if same_setup:
        d = plane = compare(old, new, m.base.board, now.board, m.base.stale, now.stale_fills)
        held, unchanged = d["waiting_for_refill"], d["unchanged"]
        if m.good and m.good is not m.base:
            plane = compare(m.good.result, new, m.good.board, now.board, False, now.stale_fills)
        for kind in LABELS:
            if kind == "better":
                rows += [(t, t, refs, nets) for t, refs, nets in loop_rows(m.loops, loops)]
            for r in [r for r in d[kind] if not _plane(r)] + [r for r in plane[kind] if _plane(r) and m.good]:
                short = _row_text(kind, r)
                rows.append((short, short + (f". {prose(r['note'], r['nets'] + r['refs'], 300)}" if r["note"] else ""), set(r["refs"]), set(r["nets"])))
    left = attach(blocks, rows, held, {n for n, r in roles.items() if r == "ground"})
    small = [b for b in blocks if not b.big]
    return [b for b in blocks if b.big], _counted(small, unchanged, left + sum(b.held for b in small)), {fp.ref: fp.value for b in (m.base.board, now.board) for fp in b.footprints}


class Feed:
    """The marks and the last blocks. One mark per board: agents on the same board share it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.marks: dict = {}
        self.blocks: deque = deque(maxlen=KEEP)  # {"n", "path", "at", "lines", "full", "uuids", "bbox"}
        self.n = 0
        self.pointer: dict | None = None  # what an agent points at; the page shows one line for it

    def settle(self, path, now: Baseline, seq: int, key: str, loops, clock: float, stale: bool, busy: bool) -> dict:
        """Close the burst if it is over. ``loops()``: the loop list of ``now``, asked for only when it is needed."""
        with self.lock:
            m = self.marks.get(path)
            if m is None or now.data == m.base.data:
                note = "Watching starts here." if m is None else "" if key == m.key else "Setup or loop answers changed: a new mark, nothing to compare."
                if note:
                    m = self.marks[path] = Mark(now, None if now.stale else now, loops(), key, seq)
                if not stale:
                    m.first, m.done = None, (None, "", "")  # undone, if there was anything
                return {"saves": seq - m.seq, "settling": stale, "counted": "", "note": note}
            m.first = m.first or min(clock, now.at or clock)
            out = {"saves": seq - m.seq, "settling": True, "counted": "", "note": ""}
            if m.done[0] == (now.data, key) and not stale:
                m.first = None
                return {**out, "settling": False, "counted": m.done[1], "note": m.done[2]}
            if busy or not ((not stale and clock - (now.at or 0) >= QUIET_S) or clock - m.first >= FORCE_S):
                return out
            view, same = loops(), key == m.key
            blocks, counted, values = evaluate(m, now, view, same)
            note = "" if same else "Setup or loop answers changed as well: findings and loops were not compared across that."
            if m.told and not now.stale and same and not blocks:
                note = "The zones are filled again; none of the held plane results changed enough to list."
            told = m.told
            for b in blocks:
                b.title = "RESULTS held until the refill, for the edits before it" if m.told and not now.stale else b.title
                self.n += 1
                lines, full = render(b, self.n, values, "" if told else "\n  To get them: in KiCad press B, then save.")
                told |= bool(b.held)
                shape = unary_union([c.where for c in b.changes]) if b.changes else None
                self.blocks.append({"n": self.n, "path": path, "at": now.at, "lines": lines, "full": full, "uuids": [u for c in b.changes for u in c.uuids if u],
                                    "bbox": list(shape.bounds) if shape is not None and not shape.is_empty else None})
            m.first, m.told = None, told and now.stale
            if blocks or not same:
                self.marks[path] = Mark(now, now if not now.stale else m.good if same else None, view, key, seq, told=m.told)
            else:
                m.done = (now.data, key), counted, note
            return {**out, "settling": False, "counted": counted, "note": note}


# ---- the quick look -----------------------------------------------------------------------------


def local_run(path, last: Baseline) -> tuple[list[str], list[dict]]:
    """The checks that are quick and not about distant copper, on the whole saved board, against the last full analysis."""
    new, result = load_board(path), last.result
    ctx = build_context(new, load_setup(path))[0]
    missing, no_planes, _ = _fill_check(ctx)
    held = bool(missing or no_planes or stale_fills(new, 1))
    checks = [c for c in LOCAL if not held or c not in (check_switch_node, check_return_via)]
    found = [{**f.to_dict(), "decision": None} for c in checks for f in c(ctx)]
    names = {c.__name__.removeprefix("check_") for c in checks}
    base = {**result, "findings": [f for f in result["findings"] if f["check"] in names or f["key"].startswith("decap:")]}
    d = compare(base, {**result, "findings": found, "roles": {n: {**r.to_dict(), "display": ctx.name(n)} for n, r in ctx.roles.items()}}, last.board, new, False, [])
    out = ["PROVISIONAL, local: plane gaps, edges, stitching and ranking not run" + ("; return vias and switch-node area held, zone fills are out of date or missing" if held else "")]
    rows = [_row_text(k, r, ranks=False) for k in ("worse", "new", "better") for r in d[k]]
    out += [*rows[:20], *[f"{len(rows) - 20} more"] * (len(rows) > 20)] or []
    out += ["No difference from the last full analysis in the checks that ran."] * (not rows)
    if k := len(d["gone"]) + len(d["no_longer_checked"]):
        out.append(f"{k} earlier findings were not seen in this run. Only a full run can say whether they are gone.")
    return [*out, f"{len(found)} findings from {len(checks)} checks, {d['unchanged']} as before."], found


class LocalReq(BaseModel):
    scale: str = "local"  # diff | local


class PointReq(BaseModel):
    id: str  # f:, l: or b:
    note: str = ""
    show: bool = True  # False: only say which items it is about


def add_routes(app, the_state, _require, _loop_ctx, _loop_list) -> None:
    """GET /api/feed, POST /api/feed/local and POST /api/pointer. None of them writes a file or calls KiCad."""
    def loops_now() -> dict:
        with _loop_ctx() as (path, _):
            return _loop_list(path)

    @app.get("/api/feed")
    def feed(since: int = -1, detail: int = 0):
        """The blocks after ``since``; closes a burst that is over."""
        path, _ = _require()
        state = the_state()
        f = state.feed
        if detail:
            b = next((b for b in f.blocks if b["n"] == detail), None)
            if b is None:
                raise HTTPException(404, f"there is no block b:{detail}: the last {KEEP} are kept, and none after a restart of the advisor")
            return {"lines": b["full"]}
        with state.lock:  # one version throughout
            now, seq, fp = state.history.current, state.history.seq, state.result["board"]["fingerprint"]
        bad = state.unreadable and state.unreadable["reason"]
        try:
            st = path.stat()
            stale = ((st.st_mtime, st.st_size) != (fp["mtime"], fp["size"]) and file_fingerprint(path)["sha1"] != fp["sha1"]) or rules_key(path) != state.gate[1]
        except OSError:
            stale, bad = True, "the board file is gone"
        key = json.dumps([now.setup_key, load_setup(path).loops], sort_keys=True)
        s = f.settle(path, now, seq, key, loops_now, time.time(), stale, bool(state.writing) or state.reranking == "running")
        return {**s, "session": state.session, "path": str(path), "saved_at": now.at, "stale": stale, "unreadable": stale and bad or "", "writing": state.writing,
                "fills_stale": now.stale, "last": f.n, "not_checked": [f"{c['name']} ({c['status']})" for c in now.result["lists"]["not_checked"]], "blocks": [{k: b[k] for k in ("n", "at", "lines")} for b in list(f.blocks) if b["path"] == path and b["n"] > since >= 0]}

    @app.post("/api/feed/local")
    def local(req: LocalReq):
        """A quick look at the saved file. Nothing is kept: neither the mark nor the page changes."""
        path, _ = _require()
        state = the_state()
        with state.lock:
            now, m = state.history.current, state.feed.marks.get(path)
        try:
            if req.scale != "diff":
                return {"lines": local_run(path, now)[0]}
            cs = diff((m.base if m else now).board, load_board(path), {n: r["role"] for n, r in now.result["roles"].items()})
        except Exception as e:  # a half-written file fails in many ways
            raise HTTPException(422, f"the saved file could not be read just now ({type(e).__name__})")
        lines = [f"{ref(c.refs[0])} {c.what}" if c.kind == "part" else c.what for c in cs] or ["No part, trace, via or outline changed since the last block."]
        return {"lines": ["GEOMETRY ONLY, diff: no check ran", *lines[:40], *[f"{len(lines) - 40} more"] * (len(lines) > 40)]}

    @app.post("/api/pointer")
    def point(req: PointReq):
        """What an agent wants the user to look at. The page shows one line for it; the view stays where it is."""
        path, result = _require()
        state = the_state()
        kind, _, key = req.id.partition(":")
        x = pts = None
        if kind == "f":
            x = next((x for x in result["findings"] if x["id"] == key), None)
        elif kind == "l":
            x = next((x for x in loops_now()["loops"] if x["id"] == key), None)
            pts = [s["at"] for s in (x or {}).get("steps") or []]
        elif kind == "b":
            x = next((x for x in list(state.feed.blocks) if str(x["n"]) == key and x["path"] == path), None)
        if x is None:
            raise HTTPException(404, f"{q(req.id)} is not on the board as it is now")
        uuids = [s["pad"] for s in x.get("steps") or []] if kind == "l" else x["item_uuids"] if kind == "f" else x["uuids"]
        bbox = [*map(min, *pts), *map(max, *pts)] if pts and len(pts) > 1 else x.get("bbox")
        p = {"id": req.id, "label": prose(x["lines"][0].partition(" ")[2] if kind == "b" else x["title"], limit=160), "note": prose(req.note, limit=200),
             "bbox": bbox, "uuids": uuids[:500], "at": time.time()}
        if req.show:
            with state.lock:
                state.feed.pointer = p | {"n": (state.feed.pointer or {"n": 0})["n"] + 1}
        return p
