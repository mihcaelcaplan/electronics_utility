"""Run a full analysis of one board and package the results for the web view."""

from __future__ import annotations

import hashlib
import re
import time
import traceback
from pathlib import Path

from shapely import STRtree
from shapely.geometry import LineString, Point
from shapely.ops import unary_union

from .board import Board, format_warning, load_board, net_bridges, via_layers
from . import barrier
from .coppers import kept
from .checks import ALL_CHECKS, ROLE_WORDS, SURE, cable_connectors
from .drc import newer_than_cli
from .fixes import Rejected, clear_places, plan_fixes
from .findings import Context, Finding, list_summary, rank
from .presets import presets_for
from .project import Setup, load_setup, refused_roles, settle, setup_notes, sidecar_path
from . import joins, under_line, unfinished
from .roles import (FAST_ROLES, antenna_tracks, apply_user_roles, connector_candidates, infer_roles, is_ic, part_kind,
                    reference_nets)
from .slots import refine
from .stackup import analyse_stackup, infer_planes, reference_layers


def file_fingerprint(path: Path, data: bytes | None = None) -> dict:
    """``data``: the file's bytes, if already read, so that the fingerprint is that of what was read."""
    st = path.stat()
    if data is None:
        data = path.read_bytes()
    return {"mtime": st.st_mtime, "size": len(data), "sha1": hashlib.sha1(data).hexdigest()[:16]}


def resolve_board_path(path: str | Path) -> Path:
    """Accept a .kicad_pcb, a .kicad_pro, or a project directory."""
    p = Path(path).expanduser().resolve()
    if p.is_dir():
        # the advisor's own batch copy (<board>-emc) sits next to the board: never pick it over the board
        mine = lambda f: f.stem.endswith("-emc")  # noqa: E731
        pcbs = sorted((f for f in p.glob("*.kicad_pcb") if not mine(f))) or sorted(p.glob("*.kicad_pcb"))
        pro = sorted(p.glob("*.kicad_pro"), key=lambda f: (mine(f), f.name))
        if pro and (p / (pro[0].stem + ".kicad_pcb")).exists():
            return p / (pro[0].stem + ".kicad_pcb")
        if len(pcbs) == 1:
            return pcbs[0]
        raise FileNotFoundError(f"no unique .kicad_pcb in {p}")
    if p.suffix == ".kicad_pro":
        p = p.with_suffix(".kicad_pcb")
    if p.suffix != ".kicad_pcb" or not p.exists():
        raise FileNotFoundError(f"not a KiCad board: {p}")
    return p


def _setup_summary(board: Board, setup: Setup, roles: dict, guesses: dict, stack, connectors: list[dict], refused: dict[str, str]) -> dict:
    """What the setup flow shows: guesses, user choices and how much is left to review."""
    review = [n for n, r in roles.items() if r.role != "ground" or r.source != "name"]
    roles_left = sum(1 for n in review if n not in setup.roles or n in refused)
    conn_left = sum(1 for c in connectors if not c["confirmed"])
    stack_needs = stack.status != "confirmed"
    return {
        "sidecar": str(sidecar_path(board.path)),
        "saved": sidecar_path(board.path).exists(),
        "guesses": guesses,
        "refused": {n: {"role": setup.roles[n], "why": why} for n, why in refused.items()},  # you said it, the pins rule it out: not used
        "presets": presets_for(len(board.copper_layers)),
        "connectors": connectors,
        "enclosure": setup.enclosure,
        "edge_ns": setup.edge_ns,
        "confirmed": setup.confirmed,
        "stackup_choice": setup.stackup,
        "progress": {
            "roles_left": roles_left,
            "roles_total": len(review),
            "stackup_needed": stack_needs,
            "connectors_left": conn_left,
            "enclosure_needed": setup.enclosure == "unknown",
            "done": roles_left == 0 and not stack_needs and conn_left == 0 and setup.enclosure != "unknown",
        },
        "orphans": sorted(n for n in setup.roles if n not in roles),
    }


def _finding_out(f: Finding, plans: dict, setup: Setup, skipped: set[str], held: set[str] = frozenset(), overruled: str = "", caps: dict | None = None, esd: dict | None = None) -> dict:
    d = f.to_dict()
    if caps and f.id in caps:
        d["stitch_cap"] = caps[f.id]
    if esd and f.id in esd:
        d["esd_place"] = esd[f.id]
    if f.id in held:
        d["fix"] += " Possible isolation here: no automatic fix is offered, and nothing should be added across the gap" + ("." if overruled else " until you have confirmed it.")
    plan = plans.get(f.id)
    d["preview"] = plan.to_dict() if plan is not None and not plan.empty else None
    if plan is not None and not plan.empty:
        d["fix_kind"] = "preview"
    elif plan is not None:
        little = f.extra.get("too_little")
        d["fix"] += (f" No automatic fix is offered: {little}. " if little else " No fix is offered automatically: ") + "; ".join(
            list(dict.fromkeys(u["reason"] for u in plan.unplaced))[:3] or ["no spot was found for a via"])
    if f.id in setup.waivers:
        d["decision"], d["waiver"] = "waived", setup.waivers[f.id]
    elif f.id in setup.accepted:
        d["decision"] = "accepted"
    elif f.id in skipped:
        d["decision"] = "skipped"
    else:
        d["decision"] = None
    return d


def batch_summary(setup: Setup, findings: list[dict]) -> dict:
    """The accepted batch, from analysed findings (dicts with their ``preview``)."""
    by_id = {f["id"]: f for f in findings}
    items, stale = [], []
    for fid in setup.accepted:
        f = by_id.get(fid)
        p = f and f.get("preview")
        if not p:
            stale.append(fid)  # finding gone (fixed in KiCad?) or no fix fits any more
            continue
        items.append({"finding_id": fid, "title": f["title"], "vias": len(p["vias"]), "tracks": len(p["tracks"]),
                      "zones": len(p["variants"][p["chosen"]]["edits"]) if p["variants"] else 0,
                      "variant": p["variants"][p["chosen"]]["label"] if p["variants"] else None, "drc": p["drc"],
                      "before": p["before"], "after": p["after"], "unit": p["unit"]})
    return {
        "items": items,
        "stale": stale,
        "vias": sum(i["vias"] for i in items),
        "tracks": sum(i["tracks"] for i in items),
        "zones": sum(i["zones"] for i in items),
        "ready": bool(items) and all(i["drc"] == "passed" for i in items),
        "history": setup.batches[-10:],
    }


def _own_guesses(board: Board, roles: dict) -> dict[str, str]:
    """What the tool only guessed is held against the same facts as your answers, so that it never asks you to confirm what it would then turn down.
    A line on an audio jack that looked fast by its name becomes an analog one. Returns {net: why} for the guesses that stay and are ruled out."""
    unsure = {n: r.role for n, r in roles.items() if r.confidence < SURE and not r.confirmed and r.role in ROLE_WORDS}
    out = refused_roles(board, unsure)
    fast = [n for n in out if unsure[n] in ("clock", "fast_digital", "rf")]
    other = refused_roles(board, dict.fromkeys(fast, "analog"))
    for n in fast:
        if n not in other:
            roles[n].role, roles[n].reason, roles[n].edge_ns = "analog", out.pop(n), None
    return out


def build_context(board: Board, setup: Setup):
    """The analysis context for a board and its confirmed setup."""
    roles = infer_roles(board)
    ruled_out = _own_guesses(board, roles)
    guesses = {n: {"role": r.role, "confidence": r.confidence, "reason": r.reason} for n, r in roles.items()}
    refused = refused_roles(board, setup.roles)  # {net: reason}: the pins rule out what you said
    apply_user_roles(roles, {n: r for n, r in setup.roles.items() if n not in refused}, setup.edge_ns)
    for n, why in refused.items():
        if n in roles:
            roles[n].reason = f"{roles[n].reason}. You said {setup.roles[n].replace('_', ' ')}, but {why}"
    stack = analyse_stackup(board, setup.stackup or None)
    planes = infer_planes(board, roles)
    connectors = []
    for c in connector_candidates(board):
        mark = setup.connectors.get(c["ref"])
        connectors.append({**c, "kind": mark or c["guess"], "confirmed": mark is not None})
    ctx = Context(board, roles, stack, planes, connectors, setup.enclosure)
    ctx.refused_roles = refused
    ctx.ruled_out = {n: why for n, why in ruled_out.items() if not roles[n].confirmed}
    # what counts as return copper, and what the checks and fixes should know about the board's wiring
    ctx.return_nets, ctx.unknown_pours = reference_nets(board, roles)
    ctx.bridges = net_bridges(board)
    ctx.isolation = barrier.find_gap(board, roles, {n: g["role"] for n, g in guesses.items()})
    settle(ctx, setup)
    ctx.antennas = antenna_tracks(board, roles)
    if getattr(setup, "loops", None):  # switching loops the user confirmed, corrected or drew
        from .loops import load_loops

        ctx.user_loops = load_loops(setup.loops)
    for net, tracks in ctx.antennas.items():  # the radiating copper has no plane on purpose; the feed stays
        ids = {id(t) for t in tracks}
        ctx.tracks_by_net[net] = [t for t in ctx.tracks_by_net[net] if id(t) not in ids]
    return ctx, guesses, stack, planes, connectors


# Checks that read the fill of the ground and power planes; without it their findings mean nothing.
PLANE_CHECKS = {"return_gap": "traces over plane gaps", "return_via": "layer changes without a return via", "stitching": "ground stitching"}
UNFILLED_MIN_MM2 = 20.0  # smaller leftovers are normal: a zone squeezed out by its neighbours
UNFILLED_MIN_SHARE = 0.2


def unfilled_zones(board: Board) -> list[tuple]:
    """[(zone, layer, area)] for copper zones with no fill on a layer where they should have some.

    ``area`` is the outline less what other zones there may rightly take (higher-priority outlines,
    keepouts and existing fill). A zone left with little room is not reported, and neither is one that
    no pad or via of its net touches: KiCad removes such islands, so its empty fill is real."""
    return kept(board, ("unfilled", UNFILLED_MIN_MM2, UNFILLED_MIN_SHARE), lambda: _unfilled_zones(board))


def _unfilled_zones(board) -> list[tuple]:
    out = []
    any_fill = any(any(z.fills.values()) for z in board.zones if not z.keepout and not z.graphic)

    def connected(z, layer) -> bool:
        spots = [p.poly for p in board.pads if p.net == z.net and layer in p.layers]
        spots += [Point(v.at) for v in board.vias if v.net == z.net and layer in via_layers(board, v)]
        outline = z.outline.buffer(0)
        return any(outline.intersects(g) for g in spots)

    for z in board.zones:
        if z.keepout or not z.net or z.outline is None:
            continue
        for layer in z.layers:
            if z.fills.get(layer) or any_fill and not connected(z, layer):
                continue
            taken = [o.outline.buffer(0) for o in board.zones if o is not z and layer in o.layers and o.outline is not None
                     and o.net != z.net and (o.keepout or o.priority > z.priority)]
            taken += [p for o in board.zones if o is not z for p in o.fills.get(layer, [])]
            want = z.outline.buffer(0)
            if board.outline is not None:
                want = want.intersection(board.outline)
            least, rest = max(UNFILLED_MIN_MM2, UNFILLED_MIN_SHARE * want.area), want
            for p in sorted(taken, key=lambda p: -p.area)[:8]:  # the largest alone often leave too little, and uniting them all is slow
                if rest.area >= least:
                    rest = rest.difference(p)
            if rest.area < least:
                continue
            free = want.difference(unary_union(taken)) if taken else want
            if free.area >= least:
                out.append((z, layer, free))
    return out


def _layers_text(layers) -> str:
    layers = list(layers)
    return layers[0] if len(layers) == 1 else ", ".join(layers[:-1]) + " and " + layers[-1]


def _fill_check(ctx: Context):
    """What missing zone fills do to this run: (missing reference copper per layer, no reference
    fill at all, warning or None)."""
    board = ctx.board
    empty = unfilled_zones(board)
    if not empty:
        return {}, False, None
    missing: dict[str, list] = {}
    for z, layer, area in empty:
        if z.net in ctx.return_nets:
            missing.setdefault(layer, []).append(area)
    ref_missing = {l: unary_union(missing[l]) for l in board.copper_layers if l in missing}
    any_ref = any(z.net in ctx.return_nets and any(z.fills.values()) for z in board.zones if not z.keepout and not z.graphic)
    any_fill = any(any(z.fills.values()) for z in board.zones if not z.keepout and not z.graphic)
    n = len({id(z) for z, _, _ in empty})
    zones = f"{n} copper zone{'s' if n != 1 else ''}"
    nets = sorted({ctx.name(z.net) for z, _, _ in empty})
    names = ", ".join(nets[:4]) + (f" and {len(nets) - 4} more" if len(nets) > 4 else "")
    if ref_missing and not any_ref:
        severity = "error"
        msg = ("No copper zone on this board is filled" if not any_fill else "No ground or power zone on this board is filled") + (
            f" ({names}), so the reference planes are unknown. Not checked: {', '.join(PLANE_CHECKS.values())}.")
    elif ref_missing:
        severity = "warning"
        msg = f"{zones} ({names}) have no fill; ground or power copper is missing on {_layers_text(ref_missing)}." if n > 1 else (
            f"{zones} ({names}) has no fill; ground or power copper is missing on {_layers_text(ref_missing)}.")
    else:
        severity = "info"
        layers = [l for l in board.copper_layers if any(l == x for _, x, _ in empty)]
        msg = f"{zones} ({names}) {'have' if n > 1 else 'has'} no fill on {_layers_text(layers)}. Areas measured on {'those nets' if n > 1 else 'that net'} are too small."
    sw = sorted({ctx.name(z.net) for z, _, _ in empty if ctx.role(z.net) == "switch_node"})
    if sw and severity != "info":
        msg += f" The copper area of switch node {', '.join(sw[:3])} is measured too small."
    return ref_missing, bool(ref_missing) and not any_ref, {
        "code": "zones_unfilled",
        "severity": severity,
        "message": msg,
        "action": "In KiCad's PCB editor press B to fill all zones, then save. If a zone stays empty, reshape or delete it.",
    }


def _needs_missing_copper(ctx: Context, f: Finding, missing: dict) -> bool:
    """Does a plane-dependent finding rest on copper that is only missing because a zone is unfilled?
    True when one of its nets runs (or has a via) where that copper should be on a neighbouring layer."""
    if f.check not in ("return_gap", "return_via") and not (f.check == "edge_decap" and f.key.startswith("edge:")):
        return False
    under = {layer: [missing[r] for r in reference_layers(ctx.board, layer) if r in missing] for layer in ctx.board.copper_layers}
    for net in f.nets:
        for t in ctx.tracks_by_net.get(net, []):
            if f.check == "edge_decap" and ctx.reference_copper(t.layer).is_empty:
                continue  # only the board edge was measured there
            if any(g.intersects(t.line) for g in under.get(t.layer, [])):
                return True
    return False


# ---- coverage: what this run could not check ------------------------------------------

UNKNOWN_POUR_MIN_MM2 = 100.0  # own choice: smaller pours on unclassified nets are not worth a warning
_CHECK_NAMES = {
    "return_gap": "plane gaps", "hot_loop": "switching loops", "return_via": "return vias", "connector": "connectors",
    "switch_node": "switch nodes", "edge": "board edge", "decoupling": "decoupling", "io_ground": "I/O grounds", "stitching": "ground stitching",
    "via_current": "vias in switching paths", "open_net": "missing connections", "spacing": "copper too close", "labels": "supply labels",
}


def _some(names, n: int = 4) -> str:
    names = list(names)
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


def _converter_like(ctx: Context) -> list[str]:
    """Parts that look like a switching converter or bridge although no net near them is a switch node:
    an inductor between a supply and an IC or transistor, or two transistors that meet on one net."""
    board, out = ctx.board, []
    quiet = {"other", "analog"}  # RF chokes, clocks and rails are not candidates
    actives: dict[str, set[str]] = {}
    for fp in board.footprints:
        if is_ic(fp) or part_kind(fp) == "Q":
            for p in fp.pads:
                if p.net:
                    actives.setdefault(p.net, set()).add(fp.ref)
    for fp in board.footprints:
        if part_kind(fp) not in ("L", "T"):
            continue
        nets = {p.net for p in fp.pads if p.net}
        if any(ctx.role(n) == "switch_node" for n in nets):
            continue
        hot = [n for n in nets if ctx.role(n) in quiet and actives.get(n)]
        if hot and (part_kind(fp) == "T" or any(ctx.role(n) == "power" for n in nets)
                    or any(len(ctx.pads_by_net.get(n, [])) >= 4 for n in nets - set(hot))):
            out.append(fp.ref)
    return sorted(out)


def _transistor_loops(ctx: Context) -> list[str]:
    """Switch nodes driven by separate transistors that no measured hot loop runs through. A bridge's loop
    holds both its transistors: one through the gate driver and a single transistor is another loop."""
    rings = [{p.footprint for p in l.get("ring") or []} for loops in (getattr(ctx, "hot_loops", None) or {}).values() for l in loops]
    nodes: dict[str, set[str]] = {}
    for fp in ctx.board.footprints:
        if part_kind(fp) == "Q":
            for p in fp.pads:
                if ctx.role(p.net) == "switch_node":
                    nodes.setdefault(p.net, set()).add(fp.ref)
    return sorted(", ".join(sorted(refs)) for refs in nodes.values() if not any(len(refs & r) >= min(2, len(refs)) for r in rings))


def _left_out(ctx: Context) -> dict[str, list[dict]]:
    """What the checks themselves had to skip (``ctx.not_checked``), by check, without repeats."""
    out: dict[str, list[dict]] = {}
    for e in getattr(ctx, "not_checked", []):
        rows = out.setdefault(e["check"], [])
        if e not in rows:
            rows.append(e)
    return out


def coverage(ctx: Context, no_planes: bool, missing: dict, failed: set[str]) -> tuple[dict, list[dict]]:
    """({"complete": bool, "checks": [{"check", "name", "status", "why"}, ...]}, warnings).

    ``status`` is "ran", "partial" (ran, but blind to something), "withheld" (not run, or nothing it could
    measure) or "failed" (stopped with an error); ``why`` lists the reasons and is empty only for "ran".

    Says which checks had nothing to work on, so that an empty findings list is not read as a clean board."""
    board = ctx.board
    checks = {k: {"status": "ran", "why": []} for k in _CHECK_NAMES}
    warnings: list[dict] = []

    def limit(names: str, status: str, why: str) -> None:
        for n in names.split():
            c = checks[n]
            c["why"].append(why)
            c["status"] = max(c["status"], status, key=("ran", "partial", "withheld", "failed").index)

    def warn(code: str, severity: str, message: str, action: str) -> None:
        warnings.append({"code": code, "severity": severity, "message": message, "action": action})

    if no_planes:
        limit("return_gap return_via stitching", "withheld", "no plane is filled")
    elif missing:
        limit("return_gap return_via stitching edge", "partial", f"zones are not filled on {_layers_text(missing)}")
    for name in failed:
        for k in ("edge", "decoupling") if name == "edge_decap" else (name,):
            if k in checks:
                limit(k, "failed", "the check stopped with an error")

    if not ctx.ground_nets:
        limit("hot_loop via_current return_via decoupling io_ground stitching", "withheld", "no ground net")
        limit("return_gap", "partial", "no ground net")
        warn("no_ground", "error", "No ground net was found. Switching loops, return vias, decoupling, I/O grounds and ground stitching could not be checked.",
             "Set the ground net's role in setup.")
    for code, severity, text, do, why in unfinished.notes(board):
        limit("hot_loop switch_node io_ground" + (" decoupling" if code == "parts_outside" else ""), "withheld" if code == "not_routed" else "partial", why)
        warn(code, severity, text, do)
    if why := joins.waits(board):
        limit("open_net" + (" spacing" if why == "the board is not routed" else ""), "withheld", why)
    for code, severity, text, do, why in joins.notes(board):
        limit("spacing return_gap", "partial", why)
        warn(code, severity, text, do)
    if board.outline is None:
        limit("edge", "partial", "no closed board outline")
        warn("no_outline", "warning", "The board outline (Edge.Cuts) is missing or does not close, so distances to the board edge were not checked.",
             "Close the outline in KiCad; its design rule check shows where it is open.")
    poured = any(z.net in ctx.return_nets and any(z.fills.values()) for z in board.zones if not z.keepout and not z.graphic)
    if not poured and not no_planes:
        limit("stitching", "withheld", "no ground or power pour")
        limit("return_gap return_via edge", "partial", "no ground or power pour")
        warn("no_reference_pour", "warning", "This board has no ground or power pour at all. Every trace lacks a return plane: that is one fault, "
             "however many findings repeat it, and there is no plane edge, gap or stitching to check.",
             "Add a ground pour, best on the layer next to the fast traces, and analyse again.")
    ic_pads = [p for fp in board.footprints if is_ic(fp) for p in fp.pads if p.net]
    unnamed = sum(1 for p in ic_pads if not p.pinfunction)
    if ic_pads and unnamed > 0.5 * len(ic_pads):
        limit("hot_loop switch_node decoupling", "partial", "most IC pins have no names in the file")
        warn("no_pin_names", "warning", f"{unnamed} of {len(ic_pads)} IC pins have no pin name in this file. Converters, supply pins and clocks are then "
             "recognised from net names only, so switching loops, switch nodes and decoupling may be missed.",
             "Update the PCB from the schematic in KiCad to bring the pin names in, or set the roles in setup.")
    if likely := _converter_like(ctx):
        limit("hot_loop switch_node", "partial", f"possible converters without a known switch node ({_some(likely)})")
        warn("no_switch_node", "warning", f"{_some(likely)} {'look' if len(likely) > 1 else 'looks'} like part of a switching converter or filter, but no switch node "
             "was recognised there, so its loop and copper area were not checked.", "Set the role of the net between the inductor and the switch in setup.")
    if loops := _transistor_loops(ctx):
        text = "; ".join(loops[:4]) + (f" and {len(loops) - 4} more" if len(loops) > 4 else "")
        limit("hot_loop", "partial", f"loops of separate transistors not measured ({text})")
        warn("transistor_loops", "info", f"The switching loops of separate transistors are not measured: {text}.",
             "Check by eye that each bridge has a capacitor close by, from its supply to its ground.")
    for check, rows in _left_out(ctx).items():
        if check not in checks:
            continue
        reasons: dict[str, list[str]] = {}
        for e in rows:
            reasons.setdefault(e["reason"].rstrip("."), []).append(e["ref"])
        text = "; ".join(f"{_some(refs)}: {why}" for why, refs in list(reasons.items())[:3])
        limit(check, "partial", text)
        warn(f"{check}_not_checked", "info", f"Left out of the {_CHECK_NAMES[check]} check: {text}.", "Look at these by eye.")
    if not any(r.role in FAST_ROLES for r in ctx.roles.values()):
        limit("return_gap return_via connector edge", "partial", "no fast net was recognised")
        warn("no_fast_nets", "warning", "No clock, RF, switching or fast digital net was recognised, so the checks on fast nets had nothing to look at.",
             "Set the roles of the board's fastest nets in setup.")
    big = {}
    for z in board.zones:
        if z.net in ctx.unknown_pours and not z.keepout:
            big[z.net] = big.get(z.net, 0.0) + sum(p.area for ps in z.fills.values() for p in ps)
    big = {n: a for n, a in big.items() if a >= UNKNOWN_POUR_MIN_MM2}
    if big:
        limit("return_gap return_via", "partial", "some pours may or may not be return planes")
        text = _some([f"{ctx.name(n)} ({a:.0f} mm², {ctx.unknown_pours[n]})" for n, a in sorted(big.items(), key=lambda kv: -kv[1])], 3)
        warn("unknown_reference", "info", f"Not counted as return planes: {text}. A gap reported over such a pour may not be one.",
             "If a net listed here is a supply or ground, set its role in setup.")
    if ctx.antennas:
        limit("return_gap edge", "partial", "printed antennas are left out")
        text = _some([f"{sum(t.length for t in ts):.0f} mm of {ctx.name(n)}" for n, ts in ctx.antennas.items()])
        warn("antenna", "info", f"{text} is taken as a printed antenna, because no layer has copper under or over it. It is not checked for plane gaps or edge "
             "distance; the rest of the net is.", "If this is not an antenna, the missing copper is a fault: add a plane under it.")
    for key, why, text, do in under_line.notes(ctx):  # what the gap check did not call a gap, and why
        limit("return_gap", "partial", why)
        warn(key, "info", text, do)
    iso = ctx.isolation
    if iso.status != "none":
        ends = [" / ".join(ctx.name(n) for n in r) for r in iso.returns]
        parts = [s.ref for s in iso.straddlers]
        across = f" ({_some(parts)} {'sit' if len(parts) > 1 else 'sits'} across it)" if parts else ""
        warn("possible_isolation", "warning", f"Possible isolation between {' and '.join(ends)}{across}. Automatic fixes near it are withheld{f'. {iso.overruled}' if iso.overruled else '; please confirm'}.",
             "Treat every suggestion near this gap with care: add no copper, via or capacitor across it unless you know the circuits may be joined.")
    out = {"complete": all(c["status"] == "ran" for c in checks.values()),
           "checks": [{"check": k, "name": _CHECK_NAMES[k], **c} for k, c in checks.items()]}
    return out, warnings


WAIVED = "you waived it"  # the reason of a finding that was neither ranked nor given a fix


def analyse(
    path: str | Path,
    setup: Setup | None = None,
    drc: dict | None = None,
    skipped: set[str] | None = None,
    step=None,
    board: Board | None = None,
    fixes: bool = True,
) -> tuple[Board, dict]:
    """One full run. ``board``: this board in place of the one in the file, for a change that is not written yet. ``fixes=False``: findings
    only, no fixes are planned for them. ``step`` is called before each part of it and may stop it by raising. ``drc`` holds KiCad DRC verdicts per proposed via key (``{"ok", "errors",
    "warnings"}``); proposals KiCad rejected are re-planned elsewhere, the rest are marked."""
    drc = drc or {}
    skipped = skipped or set()
    step = step or (lambda: None)
    step()
    t0 = time.perf_counter()
    path = resolve_board_path(path)
    mtime = path.stat().st_mtime  # before the read: a save in between then shows as a changed file
    data = path.read_bytes()
    fingerprint = {**file_fingerprint(path, data), "mtime": mtime}
    board = board or load_board(path, data)
    if setup is None:
        setup = load_setup(path)
    t_load = time.perf_counter()
    ctx, guesses, stack, planes, connectors = build_context(board, setup)
    roles = ctx.roles
    t_ctx = time.perf_counter()

    findings: list[Finding] = []
    timings = {"load_s": round(t_load - t0, 3), "context_s": round(t_ctx - t_load, 3)}
    errors = []
    missing, no_planes, fill_warning = _fill_check(ctx)
    warnings = [w for w in (format_warning(board), newer_than_cli(board.version), fill_warning) if w]
    for check in ALL_CHECKS:
        if no_planes and check.__name__.removeprefix("check_") in PLANE_CHECKS:
            continue  # the warning says so
        step()
        t = time.perf_counter()
        try:
            findings.extend(check(ctx))
        except Exception as e:  # a broken check must not hide the others
            errors.append({"check": check.__name__, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc(limit=4)})
        timings[check.__name__] = round(time.perf_counter() - t, 3)
    findings = unfinished.judged(ctx, findings)
    if missing and not no_planes:
        real = [f for f in findings if not _needs_missing_copper(ctx, f, missing)]
        held = len(findings) - len(real)
        findings = real
        fill_warning["withheld"] = held
        fill_warning["message"] += (
            f" {held} finding{'s that depend' if held != 1 else ' that depends'} on that copper {'are' if held != 1 else 'is'} left out until it is filled."
            if held else " No finding depends on that copper.")
    t = time.perf_counter()
    try:  # what one track or one joint explains, seen over the findings that are left
        findings = refine(ctx, findings)
    except Exception as e:
        errors.append({"check": "check_slots", "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc(limit=4)})
    timings["check_slots"] = round(time.perf_counter() - t, 3)
    cover, cover_warnings = coverage(ctx, no_planes, missing, {e["check"].removeprefix("check_") for e in errors})
    warnings += [*cover_warnings, *setup_notes(path)]
    warnings.sort(key=lambda w: w["code"] not in ("not_routed", "partly_routed", "parts_outside", "pours_outdated"))  # what makes the rest of the page mean less comes first
    waived = set(setup.waivers)
    rank([f for f in findings if f.id not in waived], setup.enclosure)
    for f in findings:
        if f.id in waived:
            f.list, f.list_reason = "notes", WAIVED
    findings.sort(key=lambda f: (f.id in waived, f.place))
    step()
    t = time.perf_counter()
    plans: dict = {}
    try:
        rejected = Rejected((k for k, r in drc.items() if not r["ok"]), (r["avoid"] for r in drc.values() if r.get("avoid")),
                            (r["last"] for r in drc.values() if r.get("last")))
        todo = sorted((f for f in findings if f.id not in waived), key=lambda f: f.turn)
        again = lambda rejected: plan_fixes(ctx, todo, rejected, setup.choices, setup.via_spots, setup.densities)  # noqa: E731
        plans = again(rejected) if fixes else {}
    except Exception as e:
        errors.append({"check": "plan_fixes", "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc(limit=4)})
    timings["plan_fixes"] = round(time.perf_counter() - t, 3)
    t = time.perf_counter()
    esd: dict = {}
    try:  # only shown, never written
        from . import usb_esd  # here: it needs what imports this module

        esd = usb_esd.places(ctx, [f for f in findings if f.id not in waived]) if fixes else {}
        plans = clear_places(plans, esd, rejected, again, {f.id: f.turn for f in findings}) if plans else plans
        esd = usb_esd.settle(ctx, [f for f in findings if f.id not in waived], esd, plans)
        for f in findings:
            f.shapes = f.shapes + usb_esd.shapes(esd.get(f.id))
    except Exception as e:
        errors.append({"check": "usb_esd", "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc(limit=4)})
    timings["usb_esd"] = round(time.perf_counter() - t, 3)
    held = barrier.withhold(ctx, findings, plans)
    for plan in plans.values():
        for k, var in enumerate(plan.variants):
            vv = [drc.get(key) for key in plan.keys(k)]
            var["drc"] = "passed" if vv and all(vv) else "pending"
        verdicts = [drc.get(key) for key in plan.keys()]
        if not plan.empty and verdicts and all(verdicts):
            plan.drc = "passed"
            plan.drc_notes = sorted({w for r in verdicts for w in r["warnings"]})
    caps: dict = {}
    if (setup.parts or {}).get("stitch_cap"):  # without a part picked there is nothing to offer
        try:
            from .stitch_caps import offers

            caps = offers(ctx, [f for f in findings if f.id not in waived])
        except Exception as e:
            errors.append({"check": "stitch_caps", "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc(limit=4)})
    timings["total_s"] = round(time.perf_counter() - t0, 3)

    result = {
        "board": {
            "path": str(board.path),
            "name": board.path.stem,
            "version": board.version,
            "copper_layers": board.copper_layers,
            "thickness": board.thickness,
            "counts": {
                "tracks": sum(not t.graphic for t in board.tracks),
                "vias": len(board.vias),
                "footprints": len(board.footprints),
                "pads": len(board.pads),
                "zones": sum(not z.graphic for z in board.zones),
                "nets": len(board.nets),
            },
            "fingerprint": fingerprint,
        },
        "stackup": stack.to_dict(),
        "planes": {
            l: {"is_plane": p.is_plane, "nets": {k: round(v, 3) for k, v in list(p.nets.items())[:6]}} for l, p in planes.items()
        },
        "roles": {n: {**r.to_dict(), "display": ctx.name(n)} for n, r in roles.items()},
        "cable_connectors": [c.ref for c in cable_connectors(ctx)],
        "setup": _setup_summary(board, setup, roles, guesses, stack, connectors, ctx.refused_roles),
        "provisional": stack.assumed,
        "findings": [_finding_out(f, plans, setup, skipped, held, getattr(ctx.isolation, "overruled", ""), caps, esd) for f in findings],
        "warnings": warnings,
        "coverage": cover,
        "errors": errors,
        "timings": timings,
        "analysed_at": time.time(),
    }
    result["batch"] = batch_summary(setup, result["findings"])
    result["lists"] = list_summary(result["findings"], cover["checks"])
    return board, result
