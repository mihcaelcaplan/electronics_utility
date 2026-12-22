"""What can only be said once the return-path findings are known.

* ``slot``: a track routed on a plane layer cuts a slot in the ground there. Traces on the next layer that cross
  it each get a gap finding of their own, but the cause is one track, and moving it cures them all.
* ``joints``: a net that crosses from one ground to another returns through the part that joins them. How far
  away that part is decides how large the loop is.

``refine`` runs after the checks and before the ranking. It adds at most one finding per board and never changes
the findings it is given: those it has something to add to are replaced by copies.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import replace

import numpy as np
import shapely
from shapely.geometry import LineString, Point
from shapely.ops import linemerge, substring, unary_union

from .checks import _openings
from .findings import GAP_OPENING_MM, Context, Finding, Shape, _main_group, line_shapes, r3, saturate

SLOT_MIN_MM = 10.0  # own choice: around a shorter slot the way is short
SIDE_REACH_MM = 2.0  # own choice: ground this close on both sides of a track means that the track parts it
SAMPLE_MM = 0.5
BESIDE_MM = 0.6  # own choice: tracks whose edges are this close share one slot
SLOT_KEY = "#slot:"


# ---- a track that cuts the ground ------------------------------------------------------------------------------


def _parted(track, ground) -> list[LineString]:
    """The stretches of ``track`` with ``ground`` on both sides."""
    line = track.line
    n = max(1, math.ceil(line.length / SAMPLE_MM))
    step = line.length / n
    if step <= 0:
        return []
    mid = (np.arange(n) + 0.5) * step
    p, q = (shapely.get_coordinates(shapely.line_interpolate_point(line, np.clip(mid + d, 0, line.length))) for d in (-0.01, 0.01))
    along = q - p
    size = np.hypot(along[:, 0], along[:, 1])
    size[size == 0] = 1.0
    normal = np.column_stack([-along[:, 1], along[:, 0]]) / size[:, None]
    at = (p + q) / 2
    ok = np.ones(n, bool)
    for side in (1, -1):
        ok &= shapely.intersects(ground, shapely.linestrings(np.stack([at, at + side * (track.width / 2 + SIDE_REACH_MM) * normal], axis=1)))
    out, start = [], None
    for i, good in enumerate([*ok, False]):
        if good and start is None:
            start = i
        elif not good and start is not None:
            out.append(substring(line, start * step, i * step))
            start = None
    return [g for g in out if g.geom_type == "LineString" and g.length > 0]


def _ends(lines: list[LineString]) -> list[Point]:
    """The open ends of a run of tracks: where the return current can get round it."""
    whole = linemerge(lines) if len(lines) > 1 else lines[0]
    parts = list(getattr(whole, "geoms", [whole]))
    tips = [Point(c) for g in parts for c in (g.coords[0], g.coords[-1])]
    return [t for i, t in enumerate(tips) if not any(j != i and t.distance(o) < 0.05 for j, o in enumerate(tips))]


def _slots_on(ctx: Context, layer: str) -> list[dict]:
    """The slots that tracks cut into the ground on ``layer``: {layer, net, length, lines, area, ends, nets}."""
    ground = ctx.fill(layer, frozenset(ctx.ground_nets))
    if ground.is_empty:
        return []
    shapely.prepare(ground)
    cuts = [(t.net, g, t.width) for net, ts in ctx.tracks_by_net.items() if net and net not in ctx.ground_nets
            for t in ts if t.layer == layer for g in _parted(t, ground)]
    if not cuts:
        return []
    near = [g.buffer(w / 2 + BESIDE_MM / 2, quad_segs=2) for _, g, w in cuts]
    whole = unary_union(near)
    out = []
    parts = list(getattr(whole, "geoms", [whole]))
    tree = shapely.STRtree(parts)
    mine: dict[int, list[int]] = defaultdict(list)
    for i, g in enumerate(near):
        mine[int(tree.query(g.representative_point(), predicate="intersects")[0])].append(i)
    for idx in mine.values():
        per: dict[str, list] = defaultdict(list)
        for i in idx:
            per[cuts[i][0]].append(cuts[i][1])
        length = {n: unary_union(ls).length for n, ls in per.items()}
        net = max(length, key=lambda n: (length[n], n))
        if length[net] < SLOT_MIN_MM:
            continue
        lines = [cuts[i][1] for i in idx]
        area = unary_union([cuts[i][1].buffer(cuts[i][2] / 2 + SIDE_REACH_MM, quad_segs=2) for i in idx])
        shapely.prepare(area)
        out.append({"layer": layer, "net": net, "length": length[net], "lines": per[net], "all": lines, "area": area, "ends": _ends(per[net]),
                    "nets": sorted(per, key=lambda n: (-length[n], n)), "width": max(cuts[i][2] for i in idx)})
    return out


def _gaps(f: Finding) -> list[tuple[str, LineString]]:
    return [(s.layer, LineString(s.coords)) for s in f.shapes if s.style == "problem" and s.type == "line" and s.layer]


def _kind(ctx: Context, f: Finding) -> str | None:
    """Why the crossing net is worth a place in the main list. A switching net counts where its return current is in the
    plane; ``returns_in`` says where it is not."""
    line = f.extra.get("line")
    if line:
        return "clock" if line == "clock" else "cable"
    return "switching" if ctx.role(f.nets[0]) in ("switch_node", "gate_drive") and not f.extra.get("returns_in") else None


def _crossings(ctx: Context, slot: dict, gaps: list[tuple[Finding, list]]) -> list[dict]:
    partner = {r.diff_partner for n in slot["nets"] if (r := ctx.roles.get(n))}
    out = []
    for f, pieces in gaps:
        net = f.nets[0]
        if net in slot["nets"] or net in partner:
            continue
        here = [g for l, g in pieces if slot["layer"] in ctx.reference_planes(l) and slot["area"].intersects(g)]
        if not here:
            continue
        whole = unary_union(here)
        at = min((g.interpolate(0.5, normalized=True) for g in here), key=lambda p: -min((p.distance(e) for e in slot["ends"]), default=math.inf))
        way = min((whole.distance(e) for e in slot["ends"]), default=slot["length"] / 2)
        if min(way, at.distance(unary_union(slot["ends"])) if slot["ends"] else way) < GAP_OPENING_MM:
            continue  # it passes the end of the slot: the way round is short
        away = [p for _, g in pieces if not slot["area"].covers(g) for p in [g.difference(slot["area"])] if not p.is_empty]
        left = max(_openings(away)) if away else 0.0
        change = f.extra.get("reference_change")
        out.append({"finding": f, "net": net, "at": at, "way": way, "kind": _kind(ctx, f),
                    "only": left < GAP_OPENING_MM and not (change and not change.get("bridged_by"))})
    return out


def slot(ctx: Context, findings: list[Finding]) -> Finding | None:
    """The one track whose slot in the ground matters most, or None. Its finding names the gap findings it explains
    (``extra["covers"]``: their keys), which the ranking then puts inside it."""
    gaps = [(f, _gaps(f)) for f in findings if f.check == "return_gap" and f.nets and f.key == f.nets[0]]
    gaps = [(f, g) for f, g in gaps if g]
    used = {l for _, ps in gaps for x, _ in ps for l in ctx.reference_planes(x)}
    best = None
    for layer in ctx.board.copper_layers:
        if layer not in used or not ctx.planes.get(layer) or not ctx.planes[layer].is_plane:
            continue
        for s in _slots_on(ctx, layer):
            over = _crossings(ctx, s, gaps)
            if not over:
                continue
            serious = [c for c in over if c["kind"]]
            taken = [c for c in over if c["only"] and _main_group(c["finding"])[0] is not None]
            weight = (bool(serious and taken), bool(serious), max(ctx.aggressor(c["net"]) for c in serious or over) * saturate(s["length"], 20.0), len(over), s["net"])
            if best is None or weight > best[0]:
                best = (weight, s, over, serious)
    if best is None:
        return None
    _, s, over, serious = best
    first = serious or over
    first.sort(key=lambda c: (-ctx.aggressor(c["net"]), -c["way"], c["net"]))
    rest = sorted((c for c in over if all(c is not x for x in first)), key=lambda c: c["net"])
    name, layer = ctx.name(s["net"]), s["layer"]
    crossing = [ctx.name(c["net"]) for c in [*first, *rest]]
    listed = _some(crossing)
    beside = [ctx.name(n) for n in s["nets"][1:]]
    shapes = line_shapes(unary_union(s["lines"]), layer, "problem", r3(s["width"] + 0.3))
    for c in [*first, *rest]:
        for t in ctx.tracks_by_net.get(c["net"], []):
            shapes += line_shapes(t.line, t.layer, "context", t.width)
        shapes.append(Shape("circle", None, [r3(c["at"].x), r3(c["at"].y)], "problem", width=0.6))
    others = [f for c in over if c["only"] for f in [c["finding"]]]
    way = max(c["way"] for c in first)
    f = Finding(
        check="return_gap", key=f"{SLOT_KEY}{layer}:{s['net']}",
        title=f"{name} cuts a {s['length']:.0f} mm slot in the ground on {layer}, and {listed} cross{'es' if len(crossing) == 1 else ''} it",
        explanation=(f"{name} runs {s['length']:.1f} mm on {layer} with ground on both sides, so it parts the ground there"
                     + (f"; {_some(beside)} run{'s' if len(beside) == 1 else ''} in the same slot" if beside else "") + f". {listed} cross{'es' if len(crossing) == 1 else ''} it on the next layer. "
                     f"The return current on {layer} cannot follow across the slot. It has to go round its end, up to {way:.0f} mm away, or through another plane, and the loop grows by that much. "
                     "The cause is this one track, so it is reported once instead of per crossing net."),
        metric_name="slot length", metric_value=r3(s["length"]), metric_unit="mm", threshold=SLOT_MIN_MM,
        severity=saturate(s["length"], 20.0), confidence=max(ctx.net_conf(c["net"]) for c in first),
        nets=[s["net"], *(c["net"] for c in [*first, *rest])], layers=[layer],
        item_uuids=[t.uuid for t in ctx.tracks_by_net.get(s["net"], []) if t.layer == layer and t.uuid], shapes=shapes,
        fix=(f"Route {name} on another layer, so that the ground on {layer} stays whole under {_some(crossing, 3)}. "
             f"If it has to stay on {layer}, keep that stretch short and away from where they cross."),
        aggressor=max(ctx.aggressor(c["net"]) for c in first), subject=name,
        assumptions=[f"a slot counts from {SLOT_MIN_MM:g} mm, with ground within {SIDE_REACH_MM:g} mm on both sides of the track, crossed more than {GAP_OPENING_MM:g} mm from its end (own choices)"],
        extra={"slot": {"layer": layer, "net": s["net"], "length_mm": r3(s["length"]), "beside": s["nets"][1:],
                        "crossing": [{"net": c["net"], "kind": c["kind"], "at": [r3(c["at"].x), r3(c["at"].y)], "to_end_mm": r3(c["way"])} for c in [*first, *rest]]},
               "serious": sorted({c["kind"] for c in serious}), "covers": sorted(f.key for f in others),
               "replaces": sorted(f.key for f in others if _main_group(f)[0] is not None)})
    return f


def _some(names: list[str], n: int = 4) -> str:
    names = list(dict.fromkeys(names))
    if len(names) > n:
        return ", ".join(names[:n]) + f" and {len(names) - n} more"
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""


# ---- two grounds joined by one part --------------------------------------------------------------------------------

_JOINT = {"0R": "a 0R resistor", "net_tie": "a net tie", "solder_bridge": "a closed solder jumper"}


def with_joint(ctx: Context, f: Finding) -> Finding:
    """A finding of a net that crosses between two grounds, with where these are joined and how far that is."""
    change = f.extra.get("reference_change") if f.check == "return_gap" else None
    if not change or not change.get("grounds") or change.get("bridged_by") or "joint" in f.extra:
        return f
    by_name: dict[str, set] = defaultdict(set)
    for n in ctx.ground_nets:
        by_name[ctx.name(n)].add(n)
    a, b = ({n for x in change[k].split(" + ") for n in by_name.get(x, ())} for k in ("from", "to"))
    if not a or not b:
        return f
    at, pair = change["at"], f"{change['from']} and {change['to']}"
    if ctx.split(a, b):
        text = f"No conductive path between {pair} was found, so they may be isolated on purpose. That has to be settled before anything is changed here."
        return replace(f, explanation=f"{f.explanation} {text}", extra={**f.extra, "joint": None, "ask": "isolation"})
    ties = sorted(((math.dist(t.at, at), t.ref, t) for t in ctx.ties(a, b)), key=lambda x: x[:2])
    if not ties:
        return replace(f, extra={**f.extra, "joint": None})
    d, ref, tie = ties[0]
    more = [t[1] for t in ties[1:]]
    text = (f"{pair} are joined {'only ' if not more else ''}at {ref} ({_JOINT.get(tie.kind, tie.kind)}), {d:.1f} mm from where {ctx.name(f.nets[0])} crosses"
            + (f", and at {_some(more, 3)}, farther away" if more else "") + ". Its return current has to go through there and back.")
    spot = [r3(tie.at[0]), r3(tie.at[1])]
    shapes = [*f.shapes, Shape("circle", None, spot, "context", width=1.0), Shape("label", None, spot, "context", text=f"{ref} joins them"),
              Shape("line", None, [[r3(at[0]), r3(at[1])], spot], "measure", 0.1, text=f"{d:.1f} mm")]
    fix = f.fix if f.extra.get("fix_waits_for") else f"{f.fix} Or route it past {ref}, where the two grounds meet."
    return replace(f, title=f"{f.title}; they are joined {d:.0f} mm away, at {ref}", explanation=f"{f.explanation} {text}", shapes=shapes,
                   fix=fix,
                   extra={**f.extra, "joint": {"ref": ref, "kind": tie.kind, "at": spot, "mm": round(d, 1), "others": more}})


def kept_apart(ctx: Context, f: Finding) -> Finding:
    """You said that these grounds are kept apart on purpose: the fix no longer waits, and it bridges nothing."""
    wait = f.extra.get("fix_waits_for") or {}
    nets = set(wait.get("nets", []))
    if wait.get("kind") != "grounds" or not any(nets <= g for g in getattr(ctx, "apart_grounds", ())):
        return f
    joint = f.extra.get("joint")
    fix = (f"You said that {_some(sorted(ctx.name(n) for n in nets))} are kept apart on purpose. Keep {f.subject or ctx.name(f.nets[0])} over one of them"
           + (f", or route it past {joint['ref']}, where they meet" if joint else "") + ". Add no via, capacitor or copper between them here.")
    return replace(f, fix=fix, fix_kind="flag", extra={k: v for k, v in f.extra.items() if k != "fix_waits_for"})


def refine(ctx: Context, findings: list[Finding]) -> list[Finding]:
    out = [kept_apart(ctx, with_joint(ctx, f)) for f in findings]
    found = slot(ctx, out)
    return [*out, found] if found else out
