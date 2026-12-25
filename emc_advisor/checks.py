"""The six first EMC checks (product brief, "What it checks first").

Each check takes the shared ``Context`` and returns ``Finding`` objects. Thresholds
come from the technical report and are marked with their source.
"""

from __future__ import annotations

import math
import re

import numpy as np
import shapely
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from . import barrier, supply_need
from .board import net_bridges, not_fitted, parse_ohms
from .coppers import kept
from .fixes import fence_cover
from .findings import PIN_TO_INDUCTOR_MM, Context, Finding, Shape, line_shapes, poly_shapes, r3, saturate
from .loops import LINK_OHM, _CONTROL_PIN, _OUTPUT_SIDE, _DCDC_WORDS, _POWER_IN, _SUPPLY_PIN, _local_returns, _own_ground, _supply_pads, _sure_bulk, asks_for_cap, find_loops, get_loop, parse_farads
from .loops import check_hot_loop as _hot_loops
from .joins import check_open_net, check_spacing
from .printed import check_labels
from .via_current import check_via_current
from .roles import SHUNT_OHM, supply_by_its_pin, _BST_PIN, _SIGNAL_TYPES, _SW_PIN, is_thermal_pin, says_supply, _USB_PIN, _AMP_SUPPLY_PIN, _BOOT_PIN, _GATE_HIGH_PIN, _GATE_LOW_PIN, _HIGH_SUPPLY_PIN, _MOTOR_PIN, _REGULATOR_PIN, _is_rail_name, _pin_names, _transistors, is_connector, is_return_pin, is_sense_input, is_status_pin, pin_name, FAST_ROLES, OVERLAP_VICTIM_ROLES, PLANE_GAP_ROLES, SENSITIVE_ROLES, is_ic, part_kind, part_words, short_name
from .stackup import PRIMARY_SHARE, reference_layers, reference_shares

# thresholds ---------------------------------------------------------------------
GAP_MIN_PIECE_MM = 0.2  # ignore slivers shorter than this (fill rounding)
REF_CHANGE_PENALTY_MM = 2.0  # rank a reference change like a 2 mm gap
STITCH_CAP_MM = 3.0  # a stitching cap this close to where the reference changes carries the return across
RETURN_VIA_MM = 1.5  # Altium Return Path default; kistitch
SW_AREA_WARN_MM2, SW_AREA_ERR_MM2 = 25.0, 100.0  # kicad-happy
SW_PROXIMITY_MM = 1.0  # own choice; flagged as such in the finding
FILTER_DIST_MM = 15.0  # kicad-happy TVS distance
EDGE_MM = 2.0  # Hubing
DECAP_WARN_MM, DECAP_ERR_MM = 5.0, 8.0  # kicad-happy



def _plane_names(ctx: Context, layer: str, lines=None) -> str:
    """'In2.Cu (-10v)': each reference layer with the plane nets under ``lines`` (the trace), or
    with the layer's largest planes when no trace is given or none lies under it."""
    out = []
    for l in ctx.reference_planes(layer):
        nets = []
        if lines:
            nets = [short_name(n) or n for n in sorted(ctx.return_nets)
                    if any(ctx.fill(l, frozenset({n})).intersects(ln) for ln in lines)][:3]
        if not nets:
            nets = [short_name(n) or n for n, f in ctx.planes[l].nets.items() if f > 0.05 and n in ctx.return_nets][:2]
        out.append(f"{l} ({', '.join(nets) if nets else 'no plane'})")
    return " and ".join(out)


def _uuids(items) -> list[str]:
    return [i.uuid for i in items if getattr(i, "uuid", "")]


def _pieces(geom) -> list[LineString]:
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, LineString):
        return [geom]
    out = []
    for g in getattr(geom, "geoms", []):
        out.extend(_pieces(g))
    return out


def _two_pin_caps(ctx: Context):
    for fp in ctx.board.footprints:
        if part_kind(fp) == "C" and len(fp.pads) == 2 and not not_fitted(fp):
            yield fp


# ---- a fix inherits its premise ------------------------------------------------------

SURE = 0.7  # own choice: roles read from a pin, a part, a supply name or a clock name; below it (data, radio and analog lines by name alone) the role is a guess


def _guessed(ctx: Context, nets) -> list[str]:
    """The nets among ``nets`` whose role is a guess the user could settle with one click."""
    return [n for n in dict.fromkeys(nets) if (r := ctx.roles.get(n)) and not r.confirmed and r.confidence < SURE
            and not (r.role == "power" and _is_rail_name(n))]


def _hold(f: Finding, wait: dict, why: str) -> Finding:
    """Hide the fix until the user has answered: ``extra["fix_waits_for"]`` names the answer that is missing."""
    f.extra["held_fix"] = {"fix": f.fix, "fix_kind": f.fix_kind}  # what the user reads once it is confirmed (held.py)
    f.fix, f.fix_kind = f"{why} The fix is shown after that.", "flag"
    f.shapes = [s for s in f.shapes if s.style != "fix"]
    if f.extra.get("reference_change"):
        f.extra["reference_change"]["stitch_spot"] = None
    f.extra["fix_waits_for"] = wait
    return f


def _hold_guess(ctx: Context, f: Finding, nets) -> Finding:
    """Hold the fix of ``f`` while the role of one of ``nets`` is a guess. For fixes that add or fill copper, vias or parts;
    moving a trace or a part is harmless when the guess is wrong."""
    nets = _guessed(ctx, nets)
    if not nets or f.extra.get("fix_waits_for"):
        return f
    if no := [w for n in nets if (w := getattr(ctx, "ruled_out", {}).get(n))]:  # not "confirm that": that answer would be turned down
        return _hold(f, {"kind": "net", "nets": nets, "roles": {n: ctx.role(n) for n in nets if n not in ctx.ruled_out}}, f"Say first what {' and '.join(ctx.name(n) for n in nets[:3])} {'is' if len(nets) == 1 else 'are'}: {no[0]}.")
    says = ", ".join(f"{ctx.name(n)} is {ROLE_WORDS.get(ctx.role(n), 'of the kind the tool took it for')}" for n in nets[:3])
    return _hold(f, {"kind": "net", "nets": nets, "roles": {n: ctx.role(n) for n in nets}}, f"Confirm first that {says}: the tool read that from {'its name' if len(nets) == 1 else 'their names'} or wiring, and it is not sure.")


ROLE_WORDS = {"ground": "a ground", "power": "a supply", "switch_node": "a switching node", "clock": "a clock", "rf": "a radio line", "fast_digital": "a fast data line",
              "gate_drive": "a gate drive", "slow_digital": "a slow logic line", "analog": "an analog line"}


def _grounds_near(ctx: Context, at, layers: list[str], reach: float) -> list[str]:
    """The ground nets with a pour within ``reach`` of ``at`` on the planes next to ``layers``."""
    pt = Point(at)
    planes = {r for l in layers for r in reference_layers(ctx.board, l)}
    return sorted(n for n in ctx.ground_nets if any(ctx.fill(l, frozenset({n})).distance(pt) <= reach
                                                   for l in planes if not ctx.fill(l, frozenset({n})).is_empty))


def _settled_grounds(ctx: Context, nets) -> bool:
    """Did the user say that these grounds are one circuit? ``ctx.joined_grounds``: a set of frozensets of net names."""
    nets = set(nets)
    return len(nets) < 2 or any(nets <= g for g in getattr(ctx, "joined_grounds", ()))


def _hold_grounds(ctx: Context, f: Finding, nets, why: str) -> Finding:
    nets = sorted(nets)
    return _hold(f, {"kind": "grounds", "nets": nets}, f"{why} Say first whether {' and '.join(ctx.name(n) for n in nets)} are kept apart on purpose.")


def check_hot_loop(ctx: Context) -> list[Finding]:
    """The loop check of loops.py; a loop the tool is not sure of keeps its fix back and says which loop to confirm."""
    out = _hot_loops(ctx)
    for f in out:
        if f.extra.get("loop_state") != "proposed" or f.extra.get("loop") == "question" or get_loop(ctx, f.extra["loop_id"]).certain or re.match(r"(?:Move|Bring) ", f.fix):
            continue
        said = f.fix if f.fix.startswith("Confirm or correct this loop first") else ""  # it already holds back, and may add a note on isolation
        _hold(f, {"kind": "loop", "loop": f.extra["loop_id"]}, "Confirm or correct this loop first: the tool is not sure of it.")
        f.fix = said or f.fix
    return out


# ---- 1. trace over a gap in its reference plane -------------------------------------

from . import line_speed, line_weight, split_planes, under_line  # noqa: E402  (kept with the one check that uses them)


def check_return_gap(ctx: Context) -> list[Finding]:
    """Fast traces not wholly over their reference copper (gaps, slots, plane edges, measured on
    the trace's outline), and fast nets whose reference changes between two nets (GND to 5V)."""
    left = ctx.left_on_purpose = {"antenna": {}, "cleared": {}, "below": {}, "other": {}, "line_side": {}}  # what is not called a gap, for under_line.notes
    if not ctx.ground_nets:
        return []  # which copper carries the return is not known, so neither is what a gap in it is; the coverage says so
    out, bare = _missing_planes(ctx)
    unknown_pours: dict[str, dict] = {}  # pour net -> {signal net: [(layer, piece), ...]}
    for net, tracks in ctx.tracks_by_net.items():
        role = ctx.role(net)
        if role not in PLANE_GAP_ROLES or _high_side_gate(ctx, net) or _low_side_elsewhere(ctx, net) or _bootstrap_of(ctx, net):
            continue
        if under_line.line_side(ctx, net):
            left["line_side"][net] = sum(t.line.length for t in tracks)
            continue
        ignore = ctx.own_clearance_zone(net).union(ctx.antenna_conductor(net))
        # copper that is left out on purpose where this line has to run: its antenna's clearance, an area cleared on every layer around its pad
        clearings = {"antenna": under_line.antenna_clearing(ctx, net), "cleared": under_line.cleared_for(ctx, net)}
        gap_pieces: dict[str, list[LineString]] = {}
        close: dict[str, float] = {}  # farther layer -> mm of gap with ground close below
        below: dict[tuple[str, str], float] = {}  # (the trace's layer, deeper layer) -> mm that have their reference there, over a cut-out made for it
        involved = []
        total = 0.0
        for t in tracks:
            total += t.line.length
            if t.layer in bare or ctx.is_quiet(t):
                continue
            pcs = ctx.gap_pieces(t.line, t.layer, t.width, net, ignore=ignore)
            for why, clearing in clearings.items():
                if pcs and not clearing.is_empty and clearing.intersects(t.line):
                    ignore_ = ignore.union(clearings["antenna"]) if why == "antenna" else ignore.union(clearings["antenna"]).union(clearing)
                    kept_ = ctx.gap_pieces(t.line, t.layer, t.width, net, ignore=ignore_)
                    if (mm := sum(p.length for p in pcs) - sum(p.length for p in kept_)) > 0:
                        left[why][net] = left[why].get(net, 0.0) + mm
                    pcs = kept_
            for pour, g in ctx.other_pours(t.layer) if pcs else []:
                on = [q for p in pcs for q in _pieces(p.intersection(g)) if q.length >= GAP_MIN_PIECE_MM]
                if on and pour != net:
                    unknown_pours.setdefault(pour, {}).setdefault(net, []).extend((t.layer, q) for q in on)
                    pcs = [q for p in pcs for q in _pieces(p.difference(g)) if q.length >= GAP_MIN_PIECE_MM]
            if pcs:
                pcs, deep = under_line.deeper_reference(ctx, net, t.layer, t.width, pcs)
                for l, ps in deep.items():
                    below[(t.layer, l)] = below.get((t.layer, l), 0.0) + sum(p.length for p in ps)
            if pcs:
                pcs, other = under_line.other_side(ctx, net, t.layer, t.width, pcs)
                for l, mm in other.items():
                    left["other"].setdefault(net, {})[l] = left["other"].get(net, {}).get(l, 0.0) + mm
            if pcs:
                gap_pieces.setdefault(t.layer, []).extend(pcs)
                involved.append(t)
                for l, mm in line_weight.ground_close_below(ctx, net, t.layer, t.width, pcs).items():
                    close[l] = close.get(l, 0.0) + mm
        if below:
            left["below"][net] = below
        change = ctx.reference_change(net, reported=lambda *c: _at_layer_change(ctx, net, *c))
        if change and change["layer"] and under_line.other_side_whole(ctx, net, change["layer"]) and not _from_supply_to_supply(ctx, change):
            change = None  # it only passes a small area on the nearer side; the ground on the other side stays under it
        if not gap_pieces and not change:
            continue
        stitch, supplies, grounds = None, False, []
        if change:
            a_n, b_n = (set(x) for x in change["pair"])
            supplies = _two_supplies(ctx, a_n, b_n)
            grounds = _shared_grounds(ctx, a_n | b_n) if supplies else []
            stitch = _stitch_cap(ctx, net, a_n, b_n, change["at"])
            if stitch and stitch["near"] and not gap_pieces:
                continue  # a stitching cap already sits where it changes: the return has its path
        unc_len = sum(p.length for ps in gap_pieces.values() for p in ps)
        layers = sorted(gap_pieces) or sorted({t.layer for t in tracks})
        openings = sorted((mm for ps in gap_pieces.values() for mm in _openings(ps)), reverse=True)
        crossings = len(openings)
        name = ctx.name(net)
        refs = "; ".join(_plane_names(ctx, l, [t.line for t in tracks if t.layer == l]) for l in layers)
        parts = []
        if gap_pieces:
            parts.append(
                f"{unc_len:.2f} mm of {name} run over no ground or power copper on the reference layer ({refs}), in {crossings} place{f's (the longest {openings[0]:.2f} mm)' if crossings != 1 else ''}, "
                "counting where part of the trace's width hangs over a gap, slot or plane edge. "
                "The return current must detour around each gap, which enlarges the loop that radiates."
            )
            pair = _between_cables(ctx, net)
            if pair:
                parts.append(f"{name} also runs between cable connectors {pair[0]} and {pair[1]}, so noise from the gap can drive one cable against the other.")
        # an offset trace over a slot in its near plane, with copper in the far one behind it
        eff_len = unc_len
        unknown = False
        for l, ps in gap_pieces.items():
            shares = reference_shares(ctx.board, ctx.stackup, l)
            near = ctx.reference_planes(l)
            unknown |= ctx.stackup.assumed and len(shares) > 1
            if len(near) == len(shares):
                continue
            far = next(x for x in shares if x not in near)
            behind = sum(p.intersection(ctx.fill(far, frozenset(ctx.return_nets))).length for p in ps)
            if behind >= GAP_MIN_PIECE_MM:
                eff_len -= behind * shares[far]
                h = ctx.stackup.gaps[l]
                parts.append(f"{far} has copper behind {behind:.2f} mm of that, but at {h[far]:.2f} mm against {h[near[0]]:.2f} mm "
                             f"it carries only about {100 * shares[far]:.0f}% of the return current.")
        # what makes a true gap matter less: ground close below, a small share of the line, a line that cannot be fast
        minor = ""
        shared = eff_len < unc_len
        close_mm = sum(close.values())
        close_all = bool(gap_pieces) and not change and close_mm >= line_weight.MOSTLY * unc_len
        if close_all:
            eff_len -= close_mm * (1.0 - line_weight.CLOSE_WEIGHT)
            parts.append(f"Ground on {' and '.join(sorted(close))} lies under the whole gap, within {line_weight.CLOSE_BELOW_MM:g} mm of board from the trace: "
                         "there the return current has a plane, and only the height of the loop grows.")
            minor = f"ground on {' and '.join(sorted(close))} lies close under all of the gap"
        if slow := line_weight.slow_reason(ctx, net):
            minor = slow
            parts.append(f"On {name}: {slow}.")
        carries = "clock" if role == "clock" else "pair that leads to a network jack" if net in _jack_pairs(ctx) else "line that leaves on a cable" if net in _cable_nets(ctx) else None
        weight = line_weight.SLOW_WEIGHT if slow else 1.0
        # a clock, or a line that leaves the board, is judged by its gap alone: a single opening is enough to matter there
        if not minor and gap_pieces and not change and role == "fast_digital" and not carries and total and unc_len < line_weight.MINOR_SHARE * total:
            minor = f"{100 * unc_len / total:.0f}% of this data line's {total:.0f} mm lie over gaps, and it is neither a clock nor a line to a cable"
        lying = under_line.in_opening(ctx, net, gap_pieces)
        to_cable = under_line.cable_in_opening(ctx, net, lying) if lying and gap_pieces else []
        if gap_pieces:
            supply = {n: mm for n, mm in lying.items() if n in ctx.return_nets}
            if supply:
                parts.append(f"A track of {' and '.join(ctx.name(n) for n in sorted(supply, key=lambda n: -supply[n])[:3])} lies in the opening, right under {min(sum(supply.values()), unc_len):.1f} mm of that. "
                             "It carries part of the return as far as its capacitors tie it to ground.")
            if to_cable:
                parts.append(f"{' and '.join(ctx.name(n) for n in to_cable[:3])} in the opening lead{'s' if len(to_cable) == 1 else ''} to a cable: what crosses there couples straight into it.")
            minor = minor or ("" if to_cable else _why_minor(ctx, net, tracks, gap_pieces, unc_len, total, sum(supply.values()), change))
        if not minor and not to_cable:
            minor = line_speed.modest_reason(ctx, net)
        ref_names = None
        if change:
            a, b = change["pair"]
            ref_names = (" + ".join(ctx.name(x) for x in a), " + ".join(ctx.name(x) for x in b))
            la = sum(change["lengths"].get(x, 0) for x in a)
            lb = sum(change["lengths"].get(x, 0) for x in b)
            parts.append(
                f"{name} changes reference: about {la:.2f} mm over {ref_names[0]} and {lb:.2f} mm over {ref_names[1]}. "
                "Its return current has to jump between those planes, and can only do so through a part that joins them"
                + (f" ({', '.join(stitch['tied'][:3])} does)." if stitch and stitch["tied"]
                   else f", such as a capacitor from each to {_ground_words(ctx, grounds)}." if grounds else ", such as a capacitor.")
            )
            if stitch and stitch["near"]:
                parts.append(f"{stitch['near'][1]} already bridge{'' if ' and ' in stitch['near'][1] else 's'} {ref_names[0]} and {ref_names[1]} {stitch['near'][0]:.1f} mm from where it changes.")
            elif stitch:
                far = f" (the nearest, {stitch['nearest'][1]}, is {stitch['nearest'][0]:.1f} mm away)" if stitch["nearest"] else ""
                parts.append(f"Nothing bridges {ref_names[0]} and {ref_names[1]} within {STITCH_CAP_MM:g} mm of where it changes{far}.")
        if gap_pieces:
            title = f"{name} crosses a gap in its reference plane"
            if change:
                title += f" and changes reference ({ref_names[0]} → {ref_names[1]})"
        else:
            title = f"{name} changes reference plane ({ref_names[0]} → {ref_names[1]})"
        # a reference change counts as a gap of REF_CHANGE_PENALTY_MM: what matters is that it is ranked
        bridged = bool(stitch and stitch["near"])
        metric = unc_len + (REF_CHANGE_PENALTY_MM if change and not bridged else 0.0)
        if metric > unc_len:
            parts.append(f"To rank it, the tool counts the reference change as {REF_CHANGE_PENALTY_MM:g} mm over a gap"
                         + (f", on top of the {unc_len:.2f} mm: {metric:.2f} mm in all." if gap_pieces else "."))
        shapes = []
        for t in ctx.tracks_by_net[net]:
            shapes += line_shapes(t.line, t.layer, "context", t.width)
        for l, ps in gap_pieces.items():
            for p in ps:
                shapes += line_shapes(p, l, "problem", 0.3)
        if change:
            at = [r3(change["at"][0]), r3(change["at"][1])]
            shapes.append(Shape("circle", None, at, "problem", width=0.8))
            shapes.append(Shape("label", None, at, "measure", text=f"{ref_names[0]} → {ref_names[1]}"))
            if stitch and not stitch["near"] and not stitch["withheld"] and not _apart(ctx, a_n, b_n, stitch, layers) and (grounds or not supplies):
                # where the stitching cap goes: within STITCH_CAP_MM of the layer-change via
                shapes.append(Shape("circle", None, stitch["spot"], "fix", width=STITCH_CAP_MM))
                shapes.append(Shape("label", None, stitch["spot"], "fix", text=f"a capacitor from each supply to {_ground_words(ctx, grounds)}" if supplies else f"stitching cap {ref_names[0]}–{ref_names[1]}"))
        fixes = []
        held = stitch is not None and stitch["withheld"]
        apart = _apart(ctx, a_n, b_n, stitch, layers) if change and stitch and not stitch["near"] and not held else set()
        if gap_pieces:
            here = unary_union([p for ps in gap_pieces.values() for p in ps])
            fixes.append(_gap_fix(ctx, net, here, gap_pieces, lying))
            held |= fixes[-1].startswith("reroute") and ctx.barrier(net).intersects(here)
        if change and (held or apart or supplies and not stitch):
            fixes.append("keep it over one plane")
        elif change and stitch and not stitch["near"]:
            where = "the via where it changes layer" if stitch["via"] else "where it changes reference"
            if supplies:
                fixes.append(_supplies_fix(ctx, *ref_names, grounds, f"{where} (the dashed circle)"))
            else:
                fixes.append(f"add a stitching capacitor ({_cap_label(ctx)}, short fat vias to both planes) between "
                             f"{ref_names[0]} and {ref_names[1]} within {STITCH_CAP_MM:g} mm of {where} (the dashed circle), "
                             "or keep it over one plane")
        elif change and not bridged:
            fixes.append(f"keep it over one plane, or add a stitching capacitor between {ref_names[0]} and {ref_names[1]} right where it changes")
        f = Finding(
            check="return_gap",
            key=net,
            title=title,
            explanation=" ".join(parts),
            metric_name="length over a gap" if not change or bridged else "length over a gap, plus %g mm counted for the reference change" % REF_CHANGE_PENALTY_MM,
            metric_value=r3(metric),
            metric_unit="mm",
            threshold=0.0,
            severity=saturate(metric - unc_len + max(eff_len, 0.0), 4.0) * weight,
            confidence=ctx.net_conf(net),
            nets=[net],
            layers=layers,
            item_uuids=_uuids(involved) if involved else _uuids(tracks),
            shapes=shapes,
            fix=(lambda t: t[:1].upper() + t[1:])("; ".join(fixes) + ". Never cut a moat to fix it." + (f" {ctx.barrier_note()}." if held else "")),
            aggressor=ctx.aggressor(net),
            assumptions=([f"role '{role}' inferred: {ctx.roles[net].reason}"] if net in ctx.roles else [])
            + (["heights are unknown, so either adjacent plane counts as the reference"] if unknown else [])
            + ([f"the nearer plane alone is the reference when it carries at least {PRIMARY_SHARE:.0%} of the return current "
                "(far height / sum of heights); this weighting is our own choice, not a cited limit"] if shared else [])
            + ([f"a gap with ground within {line_weight.CLOSE_BELOW_MM:g} mm of board below all of it counts {line_weight.CLOSE_WEIGHT:g} of its length (own choices)"] if close_all else []),
        )
        f.subject = name
        f.assumptions += under_line.said(ctx, net, left)
        if apart:
            f.assumptions.append(f"no capacitor is proposed: {' and '.join(ctx.name(n) for n in sorted(apart))} meet here, and they may be kept apart on purpose")
        f.extra = {**({"minor": minor} if minor else {}), "total_length_mm": r3(total), "crossings": crossings, "gap_mm": r3(unc_len), "longest_mm": r3(openings[0]) if openings else 0.0,
                   "returns_in": _returns_elsewhere(ctx, net, tracks) if role in ("switch_node", "gate_drive") else None,
                   "known_cable": net in _known_cable_nets(ctx),
                   "line": carries,
                   "reference_change": {"from": ref_names[0], "to": ref_names[1], "at": change["at"], "layer": change["layer"],
                                        "shorter_mm": r3(min(la, lb)),
                                        "grounds": set(change["pair"][0]) | set(change["pair"][1]) <= ctx.ground_nets,
                                        "stitch_spot": stitch["spot"] if stitch and not apart and (grounds or not supplies) else None,
                                        **({"to_ground": grounds} if supplies else {}),
                                        "bridged_by": stitch["near"][1] if bridged else None} if change else None}
        f = _hold_guess(ctx, f, [net])  # a guessed role comes first: the advice to fill or reroute rests on it
        if apart and not f.extra.get("fix_waits_for"):
            f.extra["fix_waits_for"] = {"kind": "grounds", "nets": sorted(apart)}
        out.append(f)
    if unknown_pours:
        out.append(_unknown_pour_finding(ctx, unknown_pours))
    return out


BESIDE_MM, BESIDE_SHARE = 1.0, 0.5  # own choice: a source trace this close along this much of a gate trace carries its return


def _gate_ends(ctx: Context, net: str) -> list[tuple[str, str]]:
    """The (drain, source) nets of the transistors whose gate is on ``net``."""
    if ctx.gate_ends is None:
        ctx.gate_ends = {}
        for _, d, g, s in _transistors(ctx.board):
            ctx.gate_ends.setdefault(g, []).append((d, s))
    return ctx.gate_ends.get(net, [])


def _high_side_gate(ctx: Context, net: str) -> bool:
    """A high-side gate drive returns through its switch node (the source, and the driver's HS pin), never through the ground
    (derived). So no gap, slot or missing plane in the ground says anything about it."""
    return ctx.role(net) == "gate_drive" and (any(ctx.role(s) == "switch_node" for _, s in _gate_ends(ctx, net))
                                              or any(_GATE_HIGH_PIN.match(p.pinfunction or "") for p in ctx.pads_by_net.get(net, [])))


def _through(ctx: Context, net: str, kind: str, most: float = math.inf) -> set[str]:
    """The nets behind the two-ended parts of one kind on ``net`` (resistors up to ``most`` ohm). One whose value cannot be read counts, but not
    as a link to a chip's signal pin: a pull-up without a value does not make the reset line a supply."""
    out = set()

    def unread(n: str) -> float:
        if most > LINK_OHM or n in ctx.power_nets | ctx.ground_nets:
            return 0.0
        chips = {f.ref for f in ctx.board.footprints if is_ic(f)}
        return math.inf if any(p.footprint in chips and not _SUPPLY_PIN.match(pin_name(p)) for p in ctx.pads_by_net.get(n, [])) else 0.0

    for fp in ctx.board.footprints:
        ends = {p.net for p in fp.pads if p.net}
        if len(ends) == 2 and net in ends and part_kind(fp) == kind and not not_fitted(fp) and (kind != "R" or (unread(next(iter(ends - {net}))) if (ohm := parse_ohms(fp.value)) is None else ohm) <= most):
            out |= ends - {net}
    return out


GATE_OHM = 1000.0  # own choice: up to here a resistor stands in the gate's line; a larger one holds the gate at a level


def _gate_sources(ctx: Context, net: str) -> set[str]:
    """The source nets of the transistors this gate trace drives, directly or through its gate resistor."""
    return {s for n in {net} | _through(ctx, net, "R", GATE_OHM) for _, s in _gate_ends(ctx, n)}


def _bootstrap_of(ctx: Context, net: str) -> set[str]:
    """The nets a bootstrap supply floats on: those at the other end of its capacitor."""
    pins = [pin_name(p) for p in ctx.pads_by_net.get(net, [])]
    if net in ctx.ground_nets or not any(_HIGH_SUPPLY_PIN.match(f) or _BOOT_PIN.match(f) or re.match(r"^V?BST", f, re.I) for f in pins):
        return set()
    ends = _through(ctx, net, "C") - ctx.ground_nets
    return ends if any(_HIGH_SUPPLY_PIN.match(f) for f in pins) else ends - ctx.power_nets  # VB and HB say it themselves


def _rides_on(ctx: Context, sw: str) -> set[str]:
    """The gate and bootstrap nets that use the switch node ``sw`` as their return (derived: the high-side driver, its supply and
    the transistor's source all sit on it). They belong beside it. For a bootstrap net: its switch node and that node's others."""
    asked = sw
    if base := _bootstrap_of(ctx, sw):
        sw = min(base)
    high: dict[str, set[str]] = {}  # by driver: a driver of several phases does not say which gate goes with which
    for f in ctx.board.footprints:
        if any(p.net == sw for p in f.pads):
            high[f.ref] = {p.net for p in f.pads if p.net and _GATE_HIGH_PIN.match(p.pinfunction or "")}
    lone = {n for ns in high.values() if len(ns) == 1 for n in ns}
    own = {sw} if base else set()
    for net, r in ctx.roles.items():
        if net == sw or net in ctx.ground_nets or r.role not in ("gate_drive", "switch_node", "other", "power"):
            continue
        if sw in _bootstrap_of(ctx, net) or r.role == "gate_drive" and (
                sw in _gate_sources(ctx, net) or net in lone):
            own.add(net)
    return own - {asked}


def _low_side_elsewhere(ctx: Context, net: str) -> bool:
    """A low-side gate output whose driver has its COM pin on another net than a ground, such as a negative rail: the current
    returns there (derived)."""
    pads = [p for p in ctx.pads_by_net.get(net, []) if _GATE_LOW_PIN.match(p.pinfunction or "")]
    chips = {f.ref: f for f in ctx.board.footprints} if pads else {}
    return any((com := _driver_return(chips.get(p.footprint))) and com not in ctx.ground_nets for p in pads)


def _returns_in_ground(ctx: Context, net: str) -> bool:
    """May this fast net's return run in the ground? Not for a gate whose transistor's source is elsewhere (a switch node, a
    negative supply), nor for a bootstrap supply (derived)."""
    if _bootstrap_of(ctx, net):
        return False
    if ctx.role(net) != "gate_drive":
        return True
    if _low_side_elsewhere(ctx, net):
        return False
    ends = _gate_sources(ctx, net)
    return not _high_side_gate(ctx, net) and (not ends or any(s in ctx.ground_nets or _through(ctx, s, "R", SHUNT_OHM) & ctx.ground_nets for s in ends))


def _returns_elsewhere(ctx: Context, net: str, tracks) -> str | None:
    """Why the return current of a switch-node or gate trace is not in the plane below, or None if it is (derived):
    a phase returns through its switching loop. A low-side gate returns in the ground plane, unless a trace of its source
    runs beside it. High-side gates are not measured against the ground at all (_high_side_gate)."""
    if ctx.role(net) == "switch_node":
        return "a switching output returns through its loop, not in the plane under it; the loop check covers that"
    ends = _gate_ends(ctx, net)
    pins = [p.pinfunction or "" for p in ctx.pads_by_net.get(net, [])]
    low = {s for d, s in ends if ctx.role(d) == "switch_node" and s not in ctx.power_nets}
    if not low and not any(_GATE_LOW_PIN.match(f) for f in pins):
        return "a gate whose side of the bridge is not known; only a low-side gate returns in the plane"
    total = beside = 0.0
    for t in tracks:
        total += t.line.length
        near = [o.line for n in low for o in ctx.tracks_by_net.get(n, []) if o.layer == t.layer and o.line.distance(t.line) <= BESIDE_MM]
        beside += t.line.intersection(unary_union(near).buffer(BESIDE_MM)).length if near else 0.0
    return "a source trace runs beside this gate trace and carries its return" if total and beside >= BESIDE_SHARE * total else None


def _apart(ctx: Context, a: set[str], b: set[str], stitch: dict, layers: list[str]) -> set[str]:
    """The grounds between which a stitching capacitor would be a guess, or none: a change between two grounds, or a spot
    where two ground areas meet, so that the capacitor could land on the wrong one. Until the user says they are one circuit."""
    grounds = [x & ctx.ground_nets for x in (a, b)]
    if all(grounds):
        # two grounds are two nets on purpose, whether nothing joins them or one tie does: a capacitor would be a second joint
        out = grounds[0] | grounds[1]
    else:
        out = set(_grounds_near(ctx, stitch["spot"], layers, STITCH_CAP_MM)) if any(grounds) else set()
    return set() if _settled_grounds(ctx, out) else out


def _openings(pieces) -> list[float]:
    """The lengths of the separate openings: a trace drawn in several segments crosses one slot once."""
    whole = unary_union(pieces)
    spots = whole.buffer(0.02, quad_segs=2)  # neighbouring segments need not end on the very same point
    return [whole.intersection(s).length for s in getattr(spots, "geoms", [spots])]


def _from_supply_to_supply(ctx: Context, change: dict) -> bool:
    """Is this line laid from one supply area over another, rather than past the corner of one?"""
    a, b = (set(x) for x in change["pair"])
    return not (a | b) & ctx.ground_nets and min(sum(change["lengths"].get(x, 0.0) for x in s) for s in (a, b)) >= split_planes.RUN_MM


def _why_minor(ctx: Context, net: str, tracks, gap_pieces: dict, unc_len: float, total: float, supply_mm: float, change) -> str:
    """What about the board, not the line, makes this gap one that no change is worth, or ''."""
    if supply_mm >= under_line.MOSTLY * unc_len:
        return "a supply track lies in the opening right under the trace and carries the return there"
    if not change and under_line.beside(ctx, max(t.width for t in tracks), gap_pieces) >= under_line.MOSTLY:
        return "ground lies close beside the trace on both sides, on its own layer, all along the gap"
    heights = [h for l in gap_pieces for r in ctx.reference_planes(l) if (h := ctx.stackup.gaps.get(l, {}).get(r))]
    named = net in ctx.roles and ctx.roles[net].confirmed  # the user said what this line is: its gap alone decides
    if heights and not named and min(heights) >= under_line.FAR_PLANE_MM and unc_len < 0.5 * total:
        return (f"the nearest plane is {min(heights):.1f} mm away, as on most two-layer boards: the return current is spread wide there and the loop is as high as the board, "
                "so an opening under less than half of the line adds little")
    return ""


def _gap_fix(ctx: Context, net: str, here, gap_pieces, lying: dict | None = None) -> str:
    """How to close a gap: never by pouring towards an isolation barrier, into an antenna's clearance or into a drawn keepout."""
    if ctx.isolation.status != "none" and (ctx.isolation.domain_of(net) is None or ctx.barrier(net).intersects(here)):
        return "reroute the trace over copper of its own circuit"
    if ts := under_line.transformers_on(ctx, net):
        return (f"check first which clearance {ctx.name(net)} needs: it is on {' and '.join(ts)}, and copper is often kept away from a transformer's nets for their voltage. "
                "Only if it is a low-voltage signal: close the opening under the trace, or move the trace over solid copper")
    if ant := under_line.antenna_at(ctx, here, net):
        return f"reroute the trace out of the clearance of antenna {ant}, and pour no copper there: the antenna needs that area free on every layer"
    drawn = [z for z in ctx.board.zones if z.keepout and z.outline is not None
             and any(z.outline.intersects(p) for l, ps in gap_pieces.items() if set(z.layers) & set(ctx.reference_planes(l)) for p in ps)]
    if drawn:
        return "reroute the trace over solid copper: a drawn keepout leaves the void there on purpose, so check why before filling it"
    if why := barrier.keeps_void(ctx, net, gap_pieces):
        return f"reroute the trace over solid copper and leave the opening as it is: {why}"
    if lying:
        names_ = sorted(lying, key=lambda n: (-lying[n], n))
        listed = ", ".join(ctx.name(n) for n in names_[:3]) + (f" and {len(names_) - 3} more" if len(names_) > 3 else "")
        return f"reroute the trace over solid copper, or move the tracks that lie in the opening under it ({listed}) to another layer: with them there it cannot be filled"
    return "fill the void on the reference layer under the trace, or reroute the trace over solid copper"


BARE_SHARE = 0.5  # own choice: more than half the fast track on a layer has no plane next to it
BARE_MIN_MM = 10.0  # own choice
BARE_COVER = 0.25  # own choice, half of what counts as a plane (stackup.infer_planes): above it there is a plane, with slots


def _board_area(board) -> float:
    """The outline's area; without an outline, the box around all copper."""
    if board.outline is not None:
        return board.outline.area
    cu = [t.line for t in board.tracks] + [p.poly for p in board.pads] + [g for z in board.zones for gs in z.fills.values() for g in gs]
    return shapely.box(*shapely.total_bounds(cu)).area if cu else 0.0


def _missing_planes(ctx: Context) -> tuple[list[Finding], set[str]]:
    """Layers whose fast nets mostly have no ground or power copper next to them. That is one fault
    of the board's stack, not one per net: at most one finding, and those layers are then left out
    of the per-net gaps."""
    bare: dict[str, dict] = {}
    for layer in ctx.board.copper_layers:
        ref = ctx.reference_copper(layer)
        others = [g for _, g in ctx.other_pours(layer)]
        known = unary_union([ref, *others]) if others else ref
        if known.area >= BARE_COVER * _board_area(ctx.board):
            continue  # a plane with slots: which traces cross them is worth saying net by net
        shapely.prepare(known)
        total, nets = 0.0, {}
        for net, tracks in ctx.tracks_by_net.items():
            if ctx.role(net) not in PLANE_GAP_ROLES or not _returns_in_ground(ctx, net):
                continue
            for t in tracks:
                if t.layer == layer:
                    total += t.line.length
                    if known.covers(t.line):
                        continue
                    g = t.line.difference(known).difference(ctx.antenna_conductor(net)).difference(under_line.antenna_clearing(ctx, net))
                    if g.length >= GAP_MIN_PIECE_MM:
                        nets.setdefault(net, []).append((t, g))
        open_mm = sum(g.length for ps in nets.values() for _, g in ps)
        if open_mm > BARE_SHARE * total and (ref.is_empty or (open_mm >= BARE_MIN_MM and len(nets) > 1)):
            bare[layer] = {"open": open_mm, "total": total, "nets": nets}
    if not bare:
        return [], set()
    none_at_all = all(ctx.fill(l, frozenset(ctx.return_nets)).is_empty for l in ctx.board.copper_layers)
    open_mm = sum(b["open"] for b in bare.values())
    per_net: dict[str, float] = {}
    for b in bare.values():
        for n, ps in b["nets"].items():
            per_net[n] = per_net.get(n, 0.0) + sum(g.length for _, g in ps)
    modest = {n: why for n in per_net if (why := line_weight.slow_reason(ctx, n) or line_speed.modest_reason(ctx, n))}
    poured = [l for l, b in bare.items() if ctx.fill(l, frozenset(ctx.ground_nets)).area >= BARE_COVER * _board_area(ctx.board)
              or under_line.ground_along(ctx, [(l, t.width, g) for ps in b["nets"].values() for t, g in ps]) >= 0.5]
    minor = ("ground is poured beside these traces, on their own layer" if len(poured) == len(bare) else
             f"none of these lines is known to be fast: {ctx.name(max(modest, key=per_net.get))}, for one: {modest[max(modest, key=per_net.get)]}" if len(modest) == len(per_net) else "")
    # what each net adds to the problem: how long it is and how fast
    nets = sorted(per_net, key=lambda n: (n in modest, -per_net[n] * ctx.aggressor(n)))
    listed = ", ".join(f"{ctx.name(n)} ({per_net[n]:.0f} mm)" for n in nets[:4]) + (f" and {len(nets) - 4} more" if len(nets) > 4 else "")
    layers = sorted(bare, key=ctx.board.copper_layers.index)
    where = " and ".join(layers)
    title = "No ground or power pour on this board" if none_at_all else f"{where} {'have' if len(layers) > 1 else 'has'} almost no ground or power plane next to {'them' if len(layers) > 1 else 'it'}"
    shapes = [s for b in bare.values() for ps in b["nets"].values() for t, g in ps for s in line_shapes(g, t.layer, "problem", t.width)]
    weight = sum(per_net.values()) or 1.0
    return [Finding(
        check="return_gap", key="#plane", title=title,
        explanation=(f"{open_mm:.0f} mm of {sum(b['total'] for b in bare.values()):.0f} mm of fast traces on {where} have no ground or power copper on the "
                     f"next layer: {listed}. "
                     + ("Ground is poured on the same layer; where it runs close beside a trace it carries the return. " if poured else
                        "The return current has to use whatever ground track or farther plane there is, so the loop is larger than it needs to be. ") +
                     "This is one property of the board, so it is reported once instead of per net."),
        metric_name="fast track with no plane next to it", metric_value=r3(open_mm), metric_unit="mm", threshold=0.0,
        severity=saturate(open_mm, 20.0), confidence=sum(ctx.net_conf(n) * mm for n, mm in per_net.items()) / weight,
        nets=nets, layers=layers, item_uuids=list(dict.fromkeys(_uuids([t for b in bare.values() for ps in b["nets"].values() for t, _ in ps]))),
        shapes=shapes,
        fix=("Pour ground on the layer next to these traces, as unbroken as the routing allows, and tie it to the ground net with vias; "
             "or move the fastest nets to a layer that has a plane next to it."
             + (f" {ctx.barrier_note()}, and keep each pour on its own side." if ctx.isolation.status != "none" else "")),
        aggressor=max(ctx.aggressor(n) for n in per_net),
        assumptions=[f"a layer counts as having no plane when more than {BARE_SHARE:.0%} of its fast track has none next to it and that copper covers less than {BARE_COVER:.0%} of the board (own choices)"],
        extra={"lengths": {n: round(mm, 1) for n, mm in per_net.items()}, **({"minor": minor} if minor else {})},
    )], set(bare)


def _unknown_pour_finding(ctx: Context, pours: dict[str, dict]) -> Finding:
    """Fast traces over a solid pour whose net has no known role: say so once, and ask."""
    mm = {p: sum(q.length for ps in by.values() for _, q in ps) for p, by in pours.items()}
    order = sorted(pours, key=lambda p: -mm[p])
    names = [ctx.name(p) for p in order]
    total = sum(mm.values())
    signals = sorted({n for by in pours.values() for n in by})
    some = ", ".join(f"{ctx.name(p)} ({mm[p]:.1f} mm; {ctx.unknown_pours.get(p, 'its role is not known')})" for p in order[:3]) + (f" and {len(order) - 3} more" if len(order) > 3 else "")
    return Finding(
        check="return_gap", key="#unknown-pour",
        title=f"Fast traces run over {names[0]}, a pour that may not be a return plane" + (f" (and {len(order) - 1} more)" if len(order) > 1 else ""),
        explanation=(f"The copper next to {', '.join(ctx.name(n) for n in signals[:4])}{' and others' if len(signals) > 4 else ''} is a pour of {some}. "
                     "If that net is a ground, or a supply with capacitors to ground, the return current is fine there; if it is a signal, it is not."),
        metric_name="length over an unidentified pour", metric_value=r3(total), metric_unit="mm", threshold=None,
        severity=0.15,  # own choice: a question, not a fault
        confidence=0.5, nets=signals + order, layers=sorted({l for by in pours.values() for ps in by.values() for l, _ in ps}),
        shapes=[s for by in pours.values() for ps in by.values() for l, q in ps for s in line_shapes(q, l, "problem", 0.3)],
        fix=f"Set the role of {', '.join(names[:3])} in setup.", aggressor=max(ctx.aggressor(n) for n in signals),
    )


def _cap_label(ctx: Context) -> str:
    from .parts import cap_label
    from .project import chosen_parts

    try:
        return cap_label(chosen_parts(ctx.board.path).get("stitch_cap"))
    except Exception:
        return cap_label(None)


def _two_supplies(ctx: Context, a: set[str], b: set[str]) -> bool:
    """Neither side has a ground: one capacitor between them carries the return too, but also the noise of one supply into the other."""
    return not (a | b) & ctx.ground_nets


def _returns_to(ctx: Context, net: str) -> set[str]:
    """The grounds that a supply returns to: where its capacitors go."""
    return {n for fp in _two_pin_caps(ctx) if net in (nets := {p.net for p in fp.pads}) for n in nets & ctx.ground_nets}


def _shared_grounds(ctx: Context, supplies: set[str]) -> list[str]:
    """The grounds that all of these supplies return to. None where the circuits may be isolated from each other or from that ground,
    and none for a supply that may carry a high voltage: a capacitor there could do harm."""
    if not supplies or supplies & barrier.high_voltage(ctx).keys():
        return []
    return sorted(g for g in set.intersection(*(_returns_to(ctx, n) for n in supplies)) if all(barrier.one_side(ctx, n, {g}) for n in supplies))


def _ground_words(ctx: Context, grounds: list[str]) -> str:
    names = [ctx.name(g) for g in grounds]
    return names[0] if len(names) == 1 else f"the same ground ({' or '.join(names)})"


def _supplies_fix(ctx: Context, a: str, b: str, grounds: list[str], where: str) -> str:
    """The one advice for a signal that moves between two supply planes. The capacitor straight between them stays the user's own choice
    (stitch_caps.py asks for it apart). Two capacitors to ground are derived: in series through the ground they join the planes at high frequency."""
    if not grounds:
        return "keep the signal over one plane"
    return (f"keep the signal over one plane, or add two capacitors ({_cap_label(ctx)}, short vias, each rated for its supply), one from {a} and one from {b} "
            f"to {_ground_words(ctx, grounds)}, both within {STITCH_CAP_MM:g} mm of {where}. "
            f"One capacitor straight between {a} and {b} also lets the noise of one supply into the other: only if you choose that")


def _pair_to_ground(ctx: Context, a_nets: set[str], b_nets: set[str], spot) -> tuple[float, str] | None:
    """Two capacitors, one from each of two supplies to the same ground net, both within STITCH_CAP_MM of ``spot``: (the farther one's
    distance, "C1 and C2"). In series through that ground they carry the return as one between the supplies does (derived)."""
    if not _two_supplies(ctx, a_nets, b_nets) or ctx.split(a_nets, b_nets):
        return None
    near = [(d, fp.ref, {q.net for q in fp.pads}) for fp in _two_pin_caps(ctx) if (d := math.dist(fp.at, spot)) <= STITCH_CAP_MM]
    best = []
    for g in {n for _, _, nets in near for n in nets & ctx.ground_nets}:
        ends = [min(((d, ref) for d, ref, nets in near if g in nets and any(n in side and barrier.one_side(ctx, n, {g}) for n in nets)), default=None)
                for side in (a_nets, b_nets)]
        if all(ends):
            best.append((max(e[0] for e in ends), " and ".join(e[1] for e in ends)))
    return min(best, default=None)


def _stitch_cap(ctx: Context, net: str, a_nets: set[str], b_nets: set[str], at) -> dict | None:
    """For a reference change between different nets, two supplies included: where a stitching cap
    goes (next to the via where the trace changes layer, else where the reference changes) and
    whether one is already there ("near"; between two supplies also a pair to one ground). None when the sides share a net: a via joins those."""
    if not a_nets or not b_nets or a_nets & b_nets:
        return None
    vias = ctx.vias_by_net.get(net, [])
    spot = min((v.at for v in vias), key=lambda q: math.dist(q, at), default=None)
    at_via = spot is not None and math.dist(spot, at) <= 0.05  # asked for at that very via
    if not at_via:
        spot = tuple(at)
    caps = []
    for fp in _two_pin_caps(ctx):
        nets = {q.net for q in fp.pads}
        if nets & a_nets and nets & b_nets:
            caps.append((math.dist(fp.at, spot), fp.ref))
    ties = {b.ref for b in ctx.ties(a_nets, b_nets)}
    caps += [(math.dist(b.at, spot), b.ref) for b in ctx.ties(a_nets, b_nets)]
    caps.sort()
    return {"spot": [r3(spot[0]), r3(spot[1])], "via": at_via,
            "tied": sorted(ties), "withheld": ctx.split(a_nets, b_nets),
            "near": caps[0] if caps and caps[0][0] <= STITCH_CAP_MM else _pair_to_ground(ctx, a_nets, b_nets, spot),
            "nearest": caps[0] if caps else None}


# ---- 2. switching hot loop: see loops.py -------------------------------------------------


def _pad_on(fp, nets):
    return next((p for p in fp.pads if p.net in nets), None)


_loops_of = find_loops


# ---- 3. layer change without a return via -----------------------------------------------


def ref_sides(ctx: Context, at, layers: list[str]) -> tuple[set, set]:
    """The return nets under a layer change at ``at``: on the first layer's reference plane(s) and
    on the last layer's."""
    a, b = (ctx.return_planes(None, at, l) for l in (layers[0], layers[-1]))
    return {n for _, n in a}, {n for _, n in b}


def layer_change_needs(ctx: Context, at, layers: list[str], net: str | None = None) -> tuple[str, set, set]:
    """What carries the return current across a layer change: "none" (both sides reference the same
    plane: the current passes between its two faces through the via's antipad), "via" (the same net
    on two planes, so a via of that net joins them) or "cap" (different nets, e.g. GND and 3v3: only
    a capacitor between them can). Also the two sides' nets. ``net`` is the signal's: with it, a via
    just off a plane takes the plane its trace runs over next."""
    pa, pb = (ctx.return_planes(net, at, l) for l in (layers[0], layers[-1]))
    a, b = {n for _, n in pa}, {n for _, n in pb}
    if pa & pb:
        return "none", a, b
    if a and b and not (a & b):
        return "cap", a, b
    if not a or not b:
        # no plane on one side (or either): a via there would join nothing. The fault is the missing
        # plane, which the return-gap check reports
        return "none", a, b
    return "via", a, b


def return_via_nets(ctx: Context, net: str, at, layers: list[str]) -> tuple[set, list]:
    """For a layer change that needs a via: the nets whose via carries the return across, and what
    it must join, as ``Context.joining_via`` takes it. The check and via moves share this."""
    pa, pb = (ctx.return_planes(net, at, l) for l in (layers[0], layers[-1]))
    nets = {n for _, n in pa} & {n for _, n in pb}
    nets = (nets & ctx.ground_nets) or nets
    return nets, [({x for x in planes if x[1] in nets}, set(reference_layers(ctx.board, l)))
                  for planes, l in ((pa, layers[0]), (pb, layers[-1]))]


def _change_layers(ctx: Context, v) -> list[str]:
    """The layers a signal via joins: those with one of its net's traces or SMD pads on it."""
    reach = v.size / 2 + 0.05
    layers = {
        t.layer
        for t in ctx.tracks_by_net.get(v.net, [])
        if not ctx.is_quiet(t) and min(math.dist(t.pts[0], v.at), math.dist(t.pts[-1], v.at)) <= reach
    }
    pt = Point(v.at)
    layers |= {l for p in ctx.pads_by_net.get(v.net, []) if p.kind == "smd" and p.poly.distance(pt) < 0.01 and not ctx.is_quiet_pad(p) for l in p.layers}
    return sorted(layers, key=ctx.board.copper_layers.index)


def _at_layer_change(ctx: Context, net: str, a: set, b: set, at, layer: str | None) -> bool:
    """Is a reference change from ``a`` to ``b`` near ``at`` the one a layer-change via makes? The
    layer-change check then owns it: it asks for the stitching cap, or finds one already there.
    With no ``layer`` the change is between two layers, so any via of the net that changes reference
    owns it (without one, the net changes layer at a through-hole pad, which only this check sees)."""
    for v in ctx.vias_by_net.get(net, []):
        if layer and math.dist(v.at, at) > STITCH_CAP_MM:
            continue
        layers = _change_layers(ctx, v)
        if len(layers) < 2:
            continue
        need, sa, sb = layer_change_needs(ctx, v.at, layers, net)
        if need == "cap" and (not layer or (a & sa and b & sb) or (a & sb and b & sa)):
            return True
    return False


def check_return_via(ctx: Context) -> list[Finding]:
    by_net: dict[str, list] = {}
    for v in ctx.board.vias:
        role = ctx.role(v.net)
        if role not in FAST_ROLES or role == "switch_node":  # a switch node returns through its loop, not in the planes (derived): no ground via helps it
            continue
        layers = _change_layers(ctx, v)
        if len(layers) < 2:
            continue
        need, a, b = layer_change_needs(ctx, v.at, layers, v.net)
        if need == "none" or ctx.antenna_conductor(v.net).contains(Point(v.at)):
            continue
        if need == "cap":
            # different planes on the two sides: a ground via cannot carry the return across;
            # a stitching capacitor between them can (measured to the nearest one)
            if ctx.split(a, b):
                ctx.not_checked.append({"check": "return_via", "ref": ctx.name(v.net), "reason": ctx.barrier_note()})
                continue
            st = _stitch_cap(ctx, v.net, a, b, v.at) or {"nearest": None}
            nearest = st["nearest"]
            caps = [fp for fp in ctx.board.footprints if nearest and fp.ref == nearest[1]]
            d = nearest[0] if nearest else math.inf
            if st.get("near"):
                continue
            rv = tuple(caps[0].at) if caps else None
            by_net.setdefault(v.net, []).append((v, rv, d, layers, ("cap", *sorted("+".join(sorted(x)) for x in (a, b))), (a, b)))
            continue
        # only a via that joins the planes the return moves between counts, by its net and its span
        nets, sides = return_via_nets(ctx, v.net, v.at, layers)
        rv, d = ctx.joining_via(v.at, nets, sides)
        if d <= RETURN_VIA_MM:
            continue
        kind = "via" if nets <= ctx.ground_nets else " + ".join(ctx.name(n) for n in sorted(nets))
        join = [sorted({pl for pl, _ in planes}) for planes, _ in sides]
        by_net.setdefault(v.net, []).append((v, rv, d, layers, kind, (a, b), join, sorted(nets)))
    out = []
    # one finding per net and remedy: ground vias, vias of a power net, or caps between one pair of planes
    groups: dict[tuple, list] = {}
    for n, its in by_net.items():
        for x in its:
            groups.setdefault((n, x[4]), []).append(x)
    first_pair = {n: min(k for m, k in groups if m == n and k[0] == "cap") for n, k in groups if k[0] == "cap"}
    for (net, need), items in groups.items():
        cap_key = ""
        if need[0] == "cap":
            cap_key = "#cap" if need == first_pair[net] else f"#cap:{need[1]}/{need[2]}"
            need = "cap"
        items.sort(key=lambda x: -x[2])
        worst = items[0]
        name = ctx.name(net)
        limit = STITCH_CAP_MM if need == "cap" else RETURN_VIA_MM
        shapes = []
        for v, rv, d, layers, *_ in items:
            shapes.append(Shape("circle", None, [r3(v.at[0]), r3(v.at[1])], "problem", width=r3(v.size / 2 + 0.15)))
            if rv is not None and d < 20:
                shapes.append(Shape("circle", None, [r3(rv[0]), r3(rv[1])], "context", width=0.4))
                shapes.append(Shape("line", None, [[r3(v.at[0]), r3(v.at[1])], [r3(rv[0]), r3(rv[1])]], "measure", 0.08, text=f"{d:.2f} mm"))
            shapes.append(Shape("circle", None, [r3(v.at[0]), r3(v.at[1])], "fix", width=limit))
        for t in ctx.tracks_by_net.get(net, []):
            shapes += line_shapes(t.line, t.layer, "context", t.width)
        v, rv, d, layers, _, (sa, sb) = worst[:6]
        at = [Point(v.at)]  # name the planes at the via itself, not the layer's biggest pours
        ref_change = f"{_plane_names(ctx, layers[0], at)} to {_plane_names(ctx, layers[-1], at)}"
        n_s = f"{len(items)} via{'s' if len(items) != 1 else ''} on {name} move{'' if len(items) != 1 else 's'} the signal from {layers[0]} to {layers[-1]}"
        if need == "cap":
            pa, pb = " + ".join(ctx.name(x) for x in sorted(sa)), " + ".join(ctx.name(x) for x in sorted(sb))
            meet = {n for x in items if (sa | sb) & ctx.ground_nets for n in _grounds_near(ctx, x[0].at, x[3], STITCH_CAP_MM)}
            if _settled_grounds(ctx, meet):
                meet = set()
            elif meet:  # the via stands between two ground areas: say so instead of picking one
                either = " or ".join(ctx.name(x) for x in sorted(meet))
                pa, pb = (either if x & ctx.ground_nets else t for x, t in ((sa, pa), (sb, pb)))
            ties = ctx.ties(sa, sb)
            nearest = _stitch_cap(ctx, net, sa, sb, v.at)["nearest"]
            what = "" if not nearest else f"{nearest[1]}, a direct tie between them," if nearest[1] in {t.ref for t in ties} else f"{nearest[1]}, the nearest capacitor between them,"
            far = f"{what} is {d:.2f} mm away" if nearest else "nothing on the board does"
            supplies = _two_supplies(ctx, sa, sb)
            grounds = _shared_grounds(ctx, sa | sb) if supplies else []
            such = f"such as a capacitor from each to {_ground_words(ctx, grounds)}" if grounds else "such as a capacitor"
            fix = _supplies_fix(ctx, pa, pb, grounds, "each via (dashed circle)") + "." if supplies else (
                f"Add a stitching capacitor ({_cap_label(ctx)}, short vias to both planes) between {pa} and {pb} "
                f"within {STITCH_CAP_MM:g} mm of each via (dashed circle), or keep the signal over one plane.")
            out.append(Finding(
                check="return_via", key=net + cap_key,
                title=f"{name} changes layer between the {pa} and {pb} planes with no stitching cap within {STITCH_CAP_MM:g} mm",
                explanation=(f"{n_s}, from over {pa} to over {pb}. A ground via cannot carry the return current across "
                             f"two different planes; only a part that joins them can, {such}, and {far}."),
                metric_name="distance to nearest stitching cap", metric_value=round(min(d, 99.0), 2), metric_unit="mm",
                threshold=STITCH_CAP_MM,
                severity=min(1.0, 0.3 + 0.7 * saturate(min(d, 20) - STITCH_CAP_MM, 5.0)) * min(1.0, 0.7 + 0.1 * len(items)),
                confidence=ctx.net_conf(net), nets=[net], layers=layers, item_uuids=[x[0].uuid for x in items], shapes=shapes,
                fix=fix[0].upper() + fix[1:],
                fix_kind="suggest",
                extra={"need": "cap", "planes": sorted([sorted(sa), sorted(sb)]), **({"to_ground": grounds} if supplies else {}), "vias": [{"uuid": x[0].uuid, "at": [r3(x[0].at[0]), r3(x[0].at[1])], "size": x[0].size,
                                               "d": round(min(x[2], 99.0), 3), "layers": x[3]} for x in items]},
                aggressor=ctx.aggressor(net), assumptions=["straight-line distance, not through copper"], subject=name,
            ))
            if supplies and not grounds:  # no capacitor is proposed, so no place for one either
                out[-1].shapes = [s for s in out[-1].shapes if s.style != "fix"]
            if not math.isfinite(d):
                out[-1].extra["not_measured"] = f"no part joins {pa} and {pb}"
            if meet:
                _hold_grounds(ctx, out[-1], meet, "Two grounds meet at this via, and a capacitor could land on the wrong one.")
            _hold_guess(ctx, out[-1], [net])
            continue
        kind = "ground" if need == "via" else need  # both sides may be one power net: then a via of that net
        meet = {n for x in items for n in _grounds_near(ctx, x[0].at, x[3], RETURN_VIA_MM)} if need == "via" else set()
        near_txt = f"The nearest {kind} via that joins them is {d:.2f} mm away" if math.isfinite(d) else f"No {kind} via joins them"
        short = ctx.nearest_return_via(v.at)[1] if need == "via" else math.inf
        if short < d - 0.01:
            near_txt += f" (one {short:.2f} mm away does not connect to both)"
        out.append(
            Finding(
                check="return_via",
                key=net if need == "via" else f"{net}#{need}",
                title=f"{name} changes layer with no {kind} via within {RETURN_VIA_MM} mm",
                explanation=(
                    f"{n_s}, so its return current "
                    f"has to move between reference planes ({ref_change}). {near_txt}; "
                    f"without one close by, the return current spreads out and the loop grows."
                ),
                metric_name=f"distance to nearest {kind} via",
                metric_value=round(min(d, 99.0), 2),
                metric_unit="mm",
                threshold=RETURN_VIA_MM,
                severity=min(1.0, 0.3 + 0.7 * saturate(d - RETURN_VIA_MM, 3.0)) * min(1.0, 0.7 + 0.1 * len(items)),
                confidence=ctx.net_conf(net),
                nets=[net],
                layers=layers,
                item_uuids=[x[0].uuid for x in items],
                shapes=shapes,
                fix=f"Add a {kind} via within {RETURN_VIA_MM} mm of each signal via (dashed circle).",
                fix_kind="suggest",
                extra={
                    **({} if math.isfinite(d) else {"not_measured": f"no {kind} via joins these planes"}),
                    "vias": [
                        {"nets": x[7], "uuid": x[0].uuid, "at": [r3(x[0].at[0]), r3(x[0].at[1])], "size": x[0].size, "d": round(min(x[2], 99.0), 3), "layers": x[3],
                         "join": x[6]}
                        for x in items
                    ],
                    "need": "via",
                    "nets": sorted({n for x in items for n in x[7]}),
                },
                aggressor=ctx.aggressor(net),
                subject=name,
                assumptions=["straight-line distance, not through copper"],
            )
        )
        if not _settled_grounds(ctx, meet):
            _hold_grounds(ctx, out[-1], meet, "Two grounds meet at this via, and a new via could land in the wrong one.")
        _hold_guess(ctx, out[-1], [net])
    return out


# ---- 4. connectors: protection and filtering distance ---------------------------------------


def cable_connectors(ctx: Context):
    """Footprints marked (or, until the user marks them, guessed) as carrying a cable."""
    return [fp for fp in ctx.board.footprints if fp.ref in ctx.cable_refs]


def _cable_conf(ctx: Context, ref: str, net: str) -> float:
    if ref in ctx.confirmed_refs:
        return ctx.net_conf(net)
    return 0.5 * ctx.net_conf(net) + 0.25


def _cable_note(ctx: Context, ref: str) -> list[str]:
    if ref in ctx.confirmed_refs:
        return []
    return [f"{ref} assumed to carry a cable from its footprint name; mark it in setup"]


def check_connector(ctx: Context) -> list[Finding]:
    out = []
    cables = cable_connectors(ctx)
    fps = {fp.ref: fp for fp in ctx.board.footprints}
    for con in cables:
        data = usb_data(ctx, con)
        said: dict[str, Finding] = {}  # by net: a USB-C receptacle has each line on two pads, but it is one line
        for pad in con.pads:
            net = pad.net
            if not net or net in ctx.return_nets or net.startswith("unconnected"):
                continue
            role = ctx.role(net)
            others = [p for p in ctx.pads_by_net.get(net, []) if p.footprint != con.ref]
            filt = []
            for p in others:
                fp = fps.get(p.footprint)
                if fp is None:
                    continue
                kind = None
                if fp.prefix in ("L", "FB"):
                    kind = "series inductor/ferrite"
                elif fp.prefix == "C" and any(q.net in ctx.ground_nets for q in fp.pads):
                    kind = "shunt capacitor"
                elif is_clamp(fp):
                    kind = "TVS/ESD"
                elif fp.prefix == "R" and _is_series_filter(ctx, fp, net):
                    kind = "series resistor"
                if kind and kind.startswith("series") and _direct_to_chip(ctx, others):
                    continue  # it stands in a branch: the line reaches a chip without passing it
                if kind:
                    filt.append((pad.poly.distance(p.poly), fp, p, kind))
            name, series = ctx.name(net), []
            if net in data and filt and all(k.startswith("series") for *_, k in filt) and not clamp_behind(ctx, net, con):
                filt, role, series = [], "fast_digital", sorted(r for r, x in _on_line(ctx, net, con).items() if _goes_on(ctx, x, net)) or sorted({x.ref for _, x, _, _ in filt})  # it does not stop a discharge
            if not filt and net in said:
                continue
            if not filt:
                if not others:
                    continue  # its contacts reach no other part: there is nothing here to protect or to quieten
                if all((fp := fps.get(p.footprint)) and part_kind(fp) == "R" and len(fp.pads) == 2 and {q.net for q in fp.pads} <= {net} | ctx.return_nets | ctx.power_nets for p in others):
                    continue  # only a resistor to ground or to a supply hangs on it, as on the CC line of a USB-C port: no chip to protect, no edge to quieten
                if role in FAST_ROLES - {"switch_node"} and _cable_side(ctx, net):
                    continue  # the transformer is the barrier; a clamp from this side of it to ground would bridge that
                if role in FAST_ROLES - {"switch_node"} and _has_transformer(con):
                    continue  # the jack holds the isolation transformer and common-mode chokes
                if role == "fast_digital" and clamp_behind(ctx, net, con):
                    continue  # it stands right behind a choke or another series part
                if role in FAST_ROLES or role == "analog":
                    load = output_load(ctx, net, con) if role == "switch_node" else None
                    out.append(
                        Finding(
                            check="connector",
                            key=f"{con.ref}:{net}",
                            title=f"{name} leaves the board on {con.ref} with no filter or protection part",
                            explanation=(
                                f"{con.ref} ({con.value}) carries a cable. {name} reaches it with no series ferrite, "
                                "shunt capacitor or TVS, so anything on this net is carried straight onto the cable."
                                + (" That is normal for a motor phase." if load == "motor" else "")
                            ),
                            metric_name="filter parts on net",
                            metric_value=0,
                            metric_unit="",
                            threshold=None,
                            severity=0.6 if role in FAST_ROLES else 0.35,
                            confidence=_cable_conf(ctx, con.ref, net),
                            nets=[net],
                            refs=[con.ref],
                            layers=pad.layers[:1],
                            item_uuids=[pad.uuid],
                            shapes=poly_shapes(pad.poly, pad.layers[0], "problem"),
                            fix=(_OUTPUT_FIX[load].format(name=name, con=con.ref) if load else
                                 protection_advice(role, name, con.ref, "" if usb_sign(ctx, con, pad) and is_usb(con) else _may_be_high(ctx, net) or "unknown")),
                            aggressor=ctx.aggressor(net),
                            subject=name,
                            extra={"role": role, "exposed": None if load == "motor" else _exposed(ctx, con, role), **({"load": load} if load else {})},
                            assumptions=_cable_note(ctx, con.ref),
                        )
                    )
                    if series:
                        what = " and ".join(series)
                        out[-1].title = f"{name} leaves the board on {con.ref} with no protection part"
                        out[-1].explanation = (f"{con.ref} ({con.value}) carries a cable. {name} reaches it only through {what}. A series part does not stop a static "
                                               "discharge, and no protection part was found on either side of it.")
                        out[-1].extra["series_parts"] = series
                    if load is None and role == "fast_digital" and (unsure := unknown_parts(ctx, net, con)):
                        _say_unsure(ctx, out[-1], unsure)
                    if load is None:
                        _hold_guess(ctx, out[-1], [net])
                    elif load == "unknown":
                        _hold(out[-1], {"kind": "load", "ref": con.ref, "nets": [net], "answers": ["motor", "speaker", "supply"]},
                              f"Say first what {con.ref} feeds: a motor, a loudspeaker or a supply. The right filter depends on it, and a motor phase takes none.")
                    said[net] = out[-1]
                continue
            d, fp, p, kind = min(filt, key=lambda x: x[0])
            if d <= FILTER_DIST_MM or net in said and said[net].metric_value >= round(d, 1):
                continue
            # only a clamp that protects nothing nearer: a filter far from the connector mostly belongs to
            # something else, such as a pull-up or an amplifier's output
            if not ((_names_clamp(fp) or _TVS_SERIES.search(fp.value)) and any(q.net in ctx.ground_nets for q in fp.pads)) or _serves(ctx, fp, con, net, d):
                continue
            if net in said:
                out.remove(said[net])  # the pad farther from the filter speaks for the line
            shapes = poly_shapes(pad.poly, pad.layers[0], "problem") + poly_shapes(p.poly, p.layers[0], "problem")
            shapes.append(Shape("line", None, [[r3(q) for q in pad.center], [r3(q) for q in p.center]], "measure", 0.1, text=f"{d:.1f} mm"))
            for t in ctx.tracks_by_net.get(net, []):
                shapes += line_shapes(t.line, t.layer, "context", t.width)
            out.append(
                Finding(
                    check="connector",
                    key=f"{con.ref}:{net}",
                    title=f"{fp.ref} ({kind}) is {d:.1f} mm from {con.ref} on {name}",
                    explanation=(
                        f"The nearest filter or protection part on {name}, {fp.ref}, sits {d:.1f} mm from cable connector {con.ref}. "
                        f"Copper between the connector and the filter is unfiltered and can couple noise onto the cable (guide: within {FILTER_DIST_MM:.0f} mm)."
                    ),
                    metric_name="connector to filter distance",
                    metric_value=round(d, 1),
                    metric_unit="mm",
                    threshold=FILTER_DIST_MM,
                    severity=min(1.0, 0.3 + 0.7 * saturate(d - FILTER_DIST_MM, 15.0)),
                    confidence=_cable_conf(ctx, con.ref, net),
                    nets=[net],
                    refs=[con.ref, fp.ref],
                    layers=pad.layers[:1],
                    item_uuids=[pad.uuid, p.uuid],
                    shapes=shapes,
                    fix=f"Move {fp.ref} next to {con.ref}, so the protection is the first thing the net meets on the board.",
                    fix_kind="suggest",
                    aggressor=max(ctx.aggressor(net), 0.5),
                    subject=name,
                    assumptions=_cable_note(ctx, con.ref),
                )
            )
            said[net] = out[-1]

    return out


_CLAMP = re.compile(r"tvs|esd|pesd|tpd|usblc|smaj|smbj|prtr", re.I)
# Families that hold clamps for data lines, alone or inside a filter. By whole names: AZ1117 is a regulator and SP3485 a transceiver.
_CLAMP_FAMILY = re.compile(r"(?<![A-Za-z0-9])(?:r-?clamp\w*|(?:u|µ|μ)clamp\w*|SRV05\w*|SMF05\w*|SRDA\w*|SP(?:05|10|12|30[0-2])\d*\w*|D[358]V[03][A-Z]\w*|D1213\w*|DT1[01]\d\d\w*|IP42\d\d\w*|PUSB\d\w*|"
                           r"NUP\d\w*|NUF\d\w*|CM12\d\d\w*|AZ(?:10[14]\d|5\d\d\d)\w*|ECMF\w*|EMIF\d\w*|PCMF\w*|PRTR\w*|CDSOT\w*|CDDFN\w*|SM712\w*|USB6B\w*|LC03\w*|SLVU\w*|8240\d{4,5}|SESD\w*)(?![A-Za-z0-9])", re.I)
_CHOKE = re.compile(r"common.?mode|choke|cmc|dlw\d|dlm\d|dlp\d|acm\d|filter_emi_cm", re.I)
_CHIP_SUPPLY = re.compile(r"^(?:A|D|IO|P)?V(?:CC|DD|IN|BAT|IO|\+)\w*$|^V3$|^\+?3V3\w*$|^V\+$|^VREG\w*$", re.I)
_DATA_PIN = re.compile(r"USB|GPIO|^U?D(?:\+|-|P|M|N)\d?$|^\d?D[+-]$|^P[A-Z]\d+$|^IO\d\d$", re.I)
MANY_PINS = 12  # own choice: a part with more pads on a USB line is the chip that talks on it, not a protection part


_TVS_SERIES = re.compile(r"^(?:SM[ABCD]J|SMF\d|P[46]?KE|P[46]SM[ABC])", re.I)  # series of suppressor diodes, by their part numbers


def is_clamp(fp) -> bool:
    """A TVS or ESD part, also one inside a combined filter: by its letters, its value or its footprint."""
    return fp.prefix == "D" or _names_clamp(fp)


def _names_clamp(fp) -> bool:
    """Is it called a TVS or ESD part? A plain diode is not."""
    text = f"{fp.value} {fp.lib_id}"
    return fp.prefix in ("TVS", "ESD") or bool(_CLAMP.search(text)) or bool(_CLAMP_FAMILY.search(text.replace("_", " ")))


def _on_line(ctx: Context, net: str, con) -> dict[str, object]:
    fps = {f.ref: f for f in ctx.board.footprints}
    return {p.footprint: fps[p.footprint] for p in ctx.pads_by_net.get(net, []) if p.footprint != con.ref and p.footprint in fps}


def _in_line(ctx: Context, fp, net: str) -> set[str]:
    """The nets a line goes on with behind a series part: a small resistor, a coil or a choke."""
    kind = part_kind(fp)
    if kind == "R" or fp.prefix in ("RN", "RM"):
        ok = _is_series_filter(ctx, fp, net) or fp.prefix in ("RN", "RM")
    else:
        ok = kind in ("L", "FB", "FL", "CMC", "T") or bool(_CHOKE.search(f"{fp.value} {fp.lib_id}"))
    return {p.net for p in fp.pads if p.net} - {net} - ctx.ground_nets - ctx.power_nets if ok and len(fp.pads) <= 8 else set()


SERIES_PARTS = 3  # own choice: a choke, a resistor and one more
SERIES_OHM = 100.0  # own choice: a data line does not go on behind a larger resistor; that is a tap or a pull-up


def _goes_on(ctx: Context, fp, net: str) -> set[str]:
    """The nets a data line goes on with behind this part; none if the part is a clamp, a tap or a pull-up."""
    return set() if is_clamp(fp) or part_kind(fp) == "R" and (parse_ohms(fp.value) or 0) > SERIES_OHM else _in_line(ctx, fp, net)


def line_nets(ctx: Context, net: str, con) -> list[str]:
    """This net and those the line goes on with behind small series parts, away from the connector."""
    out, own, new = [net], {p.net for p in con.pads}, [net]
    for _ in range(SERIES_PARTS):
        new = sorted({m for n in new for fp in _on_line(ctx, n, con).values() for m in _goes_on(ctx, fp, n)} - own - set(out))
        out += new
    return out


def clamp_behind(ctx: Context, net: str, con) -> str:
    """The protection part right behind a choke or other series parts in this line, or ""."""
    near = set(_on_line(ctx, net, con))
    return next((ref for n in line_nets(ctx, net, con)[1:] for ref, q in _on_line(ctx, n, con).items() if ref not in near and is_clamp(q)), "")


_USB_NAME = re.compile(r"usb.*D(?:ATA)?_?(?:\+|-|P|M|N)\d?$", re.I)
_LINE_NAME = re.compile(r"(?:^|[^A-Za-z])D(?:ATA)?_?(?:\+|-|P|M|N)\d?$", re.I)


def is_usb(con) -> bool:
    return con.prefix == "USB" or bool((set(part_words(con.value)) | set(part_words(con.lib_id))) & {"usb", "thunderbolt"})


def usb_sign(ctx: Context, con, pad) -> str:
    """"+" or "-" for a D+ or D- contact, else ""."""
    name = pin_name(pad)
    if _USB_PIN.match(name):
        return "+" if re.search(r"[+P]\d?$", name, re.I) else "-"
    numbers = {p.number for p in con.pads}
    if {"A6", "A7"} <= numbers and pad.number in ("A6", "A7", "B6", "B7"):  # a USB-C receptacle whose contacts have no names
        return "+" if pad.number[1] == "6" else "-"
    if pad.net and (m := (_LINE_NAME if is_usb(con) else _USB_NAME).search(ctx.name(pad.net))):
        return "+" if re.search(r"[+P]\d?$", m[0], re.I) else "-"
    return ""


def usb_data(ctx: Context, con) -> set[str]:
    """The D+ and D- lines of a USB connector that lead to a chip or to another connector, also through small series parts. Empty unless both do."""
    if not is_usb(con):
        return set()
    signs = {p.net: s for p in con.pads if p.net and not p.net.startswith("unconnected") and p.net not in ctx.return_nets | ctx.power_nets and (s := usb_sign(ctx, con, p))}
    used = {n for n in signs if any(is_connector(fp) or is_ic(fp) and not is_clamp(fp) for m in line_nets(ctx, n, con) for fp in _on_line(ctx, m, con).values())}
    return used if {signs[n] for n in used} == {"+", "-"} else set()


def unknown_parts(ctx: Context, net: str, con) -> list:
    """Parts on this line that may be protection parts, for all the tool can tell. A connector, a plain R, C, L or switch, a choke without a
    ground pin and the chip that talks on the line (many pins, or a supply pin and data pins) are not."""
    out, on = [], {}
    for n in line_nets(ctx, net, con):
        for ref, fp in _on_line(ctx, n, con).items():
            on.setdefault(ref, (n, fp))
    for net, fp in on.values():
        names = _pin_names(fp)
        kind, grounded = part_kind(fp), any(p.net in ctx.ground_nets for p in fp.pads)
        if len(fp.pads) > MANY_PINS or is_connector(fp) or is_clamp(fp) or not grounded or kind in ("R", "C", "FB", "Q", "Y", "TP", "SW", "JP", "RN", "RM", "BT", "NT"):
            continue
        if any(_CHIP_SUPPLY.match(n) for n in names) and any(_DATA_PIN.search(a) for p in fp.pads if p.net == net for a in pin_name(p).split("/")):
            continue
        out.append(fp)
    return out


def _say_unsure(ctx: Context, f: Finding, parts: list) -> None:
    refs = " and ".join(f"{fp.ref} ({fp.value})" if fp.value else fp.ref for fp in parts[:2])
    are = "are parts" if len(parts) > 1 else "is a part"
    f.title = f"{f.subject} leaves the board on {f.refs[0]}, and it is not clear whether it is protected"
    f.explanation = f"{refs} on this line {are} the tool does not know. It may protect the line against static discharge, or not."
    f.fix = f"Check whether {refs} protects this line against static discharge. If not, it needs a protection part right at {f.refs[0]}."
    f.extra["unknown_parts"] = [fp.ref for fp in parts]


def _may_be_high(ctx: Context, net: str) -> str:
    """Why this line may stand far above a logic level, or ""."""
    from . import barrier

    return barrier.high_voltage(ctx).get(net, "")


def _cable_side(ctx: Context, net: str) -> bool:
    """Does this line end at an isolation transformer, with no chip before it? Not at a common-mode choke, which joins the line to the chip."""
    on = [fp for r in sorted({p.footprint for p in ctx.pads_by_net.get(net, [])}) if (fp := ctx.board.footprint(r)) is not None]
    wound = [fp for fp in on if part_kind(fp) == "T" and len(fp.pads) >= 6 and not _CHOKE.search(f"{fp.value} {fp.lib_id}")]
    return bool(wound) and not any(is_ic(fp) and fp not in wound for fp in on)


def protection_advice(role: str, name: str, at: str, high: str = "") -> str:
    """The only place that proposes a filter or protection part on a line. Never a ferrite or a capacitor to ground on a clock,
    a fast data line or a radio line: they slow its edges or spoil its impedance (derived). A clamp made for less than the line carries conducts
    all the time. ``high``: "" for a line whose level its interface sets (USB data), "unknown", or why it may be high: then no part is named."""
    if high and high != "unknown":
        return f"No part is named here: {name} may carry a high voltage ({high}). Find out the highest voltage between it and ground first; a protection part has to be made for more than that."
    if high:
        rated = " Its working voltage has to be above the highest one on the line, a supply carried over the cable included."
        return protection_advice(role, name, at) + rated
    if role in FAST_ROLES:
        why = "they would spoil a fast differential pair" if _PAIR_NET.search(name) else "they would detune a radio line" if role == "rf" else "they would slow the edges of a fast line"
        return f"Add a low-capacitance ESD part made for this interface on {name}, right at {at}. No ferrite or capacitor to ground: {why}."
    return f"Add a filter (ferrite plus capacitor to ground) or TVS on {name}, placed right at {at}."


def _serves(ctx: Context, fp, con, net: str, d: float) -> str:
    """What a filter or protection part already stands at, nearer than the connector asked about ("" for nothing):
    another connector on the line, the transistors a clamp guards, or the switching stage whose output inductor it is."""
    fps = {f.ref: f for f in ctx.board.footprints}
    nets = {q.net for q in fp.pads if q.net}
    if part_kind(fp) in ("L", "FB"):
        if any(ctx.role(n) == "switch_node" for n in nets):
            return "the switching stage it belongs to"
        # a coil straight on a chip's output is the output filter of that chip, also where the net was not read as switching
        far = nets - {net} - ctx.power_nets - ctx.ground_nets
        return "the output it filters" if part_kind(fp) == "L" and len(nets) == 2 and any(_direct_to_chip(ctx, ctx.pads_by_net.get(n, [])) for n in far) else ""

    def nearest(test, on) -> tuple[float, str]:
        return min(((min(q.poly.distance(o.poly) for q in fp.pads for o in ctx.pads_by_net.get(n, []) if o.footprint == r), r)
                    for n in on for r in {o.footprint for o in ctx.pads_by_net.get(n, [])} if r in fps and r not in (fp.ref, con.ref) and test(fps[r])),
                   default=(math.inf, ""))

    clamp = part_kind(fp) == "D" or bool(TVS_HINT.search(f"{fp.value} {fp.lib_id}"))
    # a clamp array stands at one connector with all its lines, also with those that go on to another one
    far, ref = nearest(is_connector, {net} | (nets - ctx.ground_nets - ctx.power_nets) if clamp else {net})
    if far < d:
        return ref
    if clamp:
        far, ref = nearest(lambda f: part_kind(f) == "Q", nets - ctx.ground_nets)
        if far < d:
            return f"the transistors around {ref}"
    return ""


# Derived: a capacitor on a switching output is charged and discharged on every edge, and a ferrite there carries the whole load current.
_OUTPUT_FIX = {
    "motor": "None: a motor phase takes no ferrite and no capacitor to ground. Keep the phase wires short and together.",
    "speaker": "The output filter belongs to the amplifier's design: take its parts and values from the amplifier's datasheet, and place them between the amplifier and {con}.",
    "supply": "The output filter belongs to the converter's design: its inductor and capacitors stand between the switch node and {con}.",
    "unknown": "",
}
_LOAD_WORDS = {"motor": {"motor", "bldc", "stepper"}, "speaker": {"speaker", "spk", "loudspeaker", "speakon"}}
_AUDIO_PIN = re.compile(r"^(?:[BLM]?R?CLK|LRCK|BCK|WCLK|I2S\w*|SDATA\w*|N?MUTE|GAIN\d?|SPK\w*|BTL|PBTL|PLIMIT|GVDD\w*)$", re.I)


def output_load(ctx: Context, net: str, con) -> str:
    """What a switching output on a connector feeds: "motor", "speaker", "supply" or "unknown". From the user's answer
    (``ctx.loads``: {connector: load}), the words of the connector, the pins of the driving chip, or three phases side by side."""
    said = getattr(ctx, "loads", {}).get(con.ref)
    if said:
        return said
    words = set(part_words(con.value)) | set(part_words(con.lib_id))
    found = {k for k, ws in _LOAD_WORDS.items() if words & ws}
    if con.prefix in ("M", "MOT"):
        found.add("motor")
    here = {p.footprint for p in ctx.pads_by_net.get(net, [])}
    for fp in ctx.board.footprints:
        if fp.ref in here and is_ic(fp) and not found:
            pins = _pin_names(fp)
            if any(_MOTOR_PIN.match(f) for f in pins):
                found.add("motor")
            elif any(_AMP_SUPPLY_PIN.match(f) or _AUDIO_PIN.match(f) for f in pins):
                found.add("speaker")
    if len(found) == 1:
        return found.pop()
    phases = {p.net for p in con.pads if ctx.role(p.net) == "switch_node"}
    if not found and len(phases) == 3:  # a loudspeaker has two ends, a converter one: three switching outputs drive a three-phase motor
        return "motor"
    return "unknown"


def _direct_to_chip(ctx: Context, pads) -> bool:
    fps = {fp.ref: fp for fp in ctx.board.footprints}
    return any(p.footprint in fps and is_ic(fps[p.footprint]) and not TVS_HINT.search(f"{fps[p.footprint].value} {fps[p.footprint].lib_id}") for p in pads)


FILTER_MAX_OHM = 1000.0  # own choice: a larger resistor feeds an input, it does not filter a cable


def _is_series_filter(ctx: Context, fp, net: str) -> bool:
    """Does this resistor stand in the line? Not one to a supply or ground (a pull-up, a bias), nor a large one."""
    other = {p.net for p in fp.pads if p.net} - {net}
    ohm = parse_ohms(fp.value)
    return len(fp.pads) == 2 and len(other) == 1 and not other & (ctx.power_nets | ctx.ground_nets) and (ohm is None or ohm <= FILTER_MAX_OHM)


def _data_connector(con) -> bool:
    """A USB or Ethernet connector, by whole words."""
    return con.prefix == "USB" or bool((set(part_words(con.value)) | set(part_words(con.lib_id))) & {"usb", "rj45", "rj", "ethernet"})


def _known_cable_nets(ctx: Context) -> set[str]:
    """The lines that surely leave on a cable: on a USB or Ethernet connector, or on one the user marked."""
    if ctx.known_cable_nets is None:
        ctx.known_cable_nets = {n for c in cable_connectors(ctx) if c.ref in ctx.confirmed_refs or _data_connector(c) for n in _connector_nets(ctx, c)}
    return ctx.known_cable_nets


def _exposed(ctx: Context, con, role: str) -> str | None:
    """Why a line without any part on a connector is worth a place in the main list, or None."""
    if role == "switch_node":
        return "a switching output goes straight to a cable"
    if role == "fast_digital" and _data_connector(con):
        return "a USB or Ethernet line without a protection part"
    return "an unprotected line on a connector you marked as a cable" if con.ref in ctx.confirmed_refs else None


def _cable_nets(ctx: Context) -> set[str]:
    """The nets that leave on a cable (marked, or guessed from the connector), one series part included."""
    if ctx.cable_nets is None:
        ctx.cable_nets = {n for c in cable_connectors(ctx) for n in _connector_nets(ctx, c)}
    return ctx.cable_nets


_PAIR_NET = re.compile(r"(?:[+\-]|[_.][PN])$|(?:^|[_.])D[PMN]\d?$", re.I)
_MAGJACK = re.compile(r"mag_?jack|hr911105|hanrun|rj45\w*(?:mag|transformer|xfmr)", re.I)
_JACK_EXTRA = re.compile(r"LED|YEL|YLW|GRN|GREEN|ORG|^[YGAK]\d?(?:[_+\-]|$)|ANODE|CATHODE|SH(?:IE)?LD|^SH\d?$|CHASSIS|^(?:NC|MP|EP)\d?$|^\d*$", re.I)


def _has_transformer(con) -> bool:
    """A network jack with its isolation transformer inside: by name, or by its contacts. A plain RJ45 jack has eight and
    nothing else but LEDs and a shield; centre taps, a supply or a ground beside the pairs belong to a transformer (derived).
    Its pairs are the board side of that transformer, not the cable's."""
    text = f"{con.value} {con.lib_id}"
    if _MAGJACK.search(text):
        return True
    names = {(p.number, pin_name(p)) for p in con.pads}
    return bool({"rj45", "rj"} & set(part_words(text))) and "usb" not in text.lower() and sum(not _JACK_EXTRA.search(n) for _, n in names) > 8


def _jack_pairs(ctx: Context) -> set[str]:
    """The pairs between the board and the transformer inside a network jack. They stay as important as a cable's lines (what
    couples into them passes the transformer), but they are not the cable."""
    return {n for c in cable_connectors(ctx) if _has_transformer(c) for n in _connector_nets(ctx, c) if ctx.role(n) in FAST_ROLES - {"switch_node"}}


_SERIES_OR_CLAMP = {"R", "RN", "L", "FB", "FL", "D", "TVS", "ESD", "CMC"}


def _connector_nets(ctx: Context, con) -> set[str]:
    """The nets on a connector, and those one series part, choke or clamp behind them: its own bus."""
    own = {p.net for p in con.pads if p.net} - ctx.return_nets
    out = set(own)
    for fp in ctx.board.footprints:
        if fp.prefix in _SERIES_OR_CLAMP or TVS_HINT.search(f"{fp.value} {fp.lib_id}"):
            nets = {p.net for p in fp.pads if p.net} - ctx.return_nets
            if nets & own:
                out |= nets
    return out


def _between_cables(ctx: Context, net: str) -> tuple | None:
    """The two connectors ``net`` runs between (most of its length), of those the user confirmed as
    cables; its own connectors do not count. Only used to add a sentence to the net's gap finding:
    length between connectors alone proves nothing, and guessed cables say nothing here."""
    cables = [c for c in cable_connectors(ctx) if c.ref in ctx.confirmed_refs and c.bbox and net not in _connector_nets(ctx, c)]
    best = (1.0, None)  # mm: less than this is a trace that clips the area
    for i, a in enumerate(cables):
        for b in cables[i + 1 :]:
            ba, bb = Polygon.from_bounds(*a.bbox), Polygon.from_bounds(*b.bbox)
            region = unary_union([ba, bb]).convex_hull.difference(ba.buffer(0.5)).difference(bb.buffer(0.5))
            mm = sum(t.line.intersection(region).length for t in ctx.tracks_by_net[net])
            if mm > best[0]:
                best = (mm, (a.ref, b.ref))
    return best[1]


# ---- 5. switch-node copper -----------------------------------------------------------------


def net_copper(ctx: Context, net: str, fills: dict | None = None) -> dict[str, object]:
    """All copper of a net per layer. ``fills``: {(zone id, layer): copper that replaces its fill}."""
    fills = fills or {}
    parts: dict[str, list] = {}
    for t in ctx.tracks_by_net.get(net, []):
        parts.setdefault(t.layer, []).append(t.line.buffer(t.width / 2, quad_segs=4))
    for p in ctx.pads_by_net.get(net, []):
        for l in p.layers:
            parts.setdefault(l, []).append(p.poly)
    for z in ctx.board.zones:
        if z.net == net and not z.keepout:
            for l, polys in z.fills.items():
                parts.setdefault(l, []).extend([fills[z.uuid, l]] if (z.uuid, l) in fills else polys)
    for v in ctx.vias_by_net.get(net, []):
        for l in ctx.board.copper_layers:
            parts.setdefault(l, []).append(Point(v.at).buffer(v.size / 2, quad_segs=4))
    return {l: unary_union(ps) for l, ps in parts.items()}


def _pin_to_inductor(ctx: Context, net: str) -> tuple[float, str]:
    """(mm, part): from the farthest-off part that switches ``net`` to its inductor, ferrite or transformer. Transistors on the net
    carry the current, so a driver or controller beside them only senses it and does not count; without any, the chip switches
    itself. (0, "") without an inductor (a motor phase), or where a driver's transistors are not recognised."""
    fps = {fp.ref: fp for fp in ctx.board.footprints}
    pads: dict[str, list] = {}
    for p in ctx.pads_by_net.get(net, []):
        pads.setdefault(p.footprint, []).append(p)
    fets = {r for r, d, _, src in _transistors(ctx.board) if net in (d, src)}
    fets |= {r for r, ps in pads.items() if part_kind(fps[r]) == "Q" and not all(re.match(r"^(?:G|GATE|B|BASE)\d?$", pin_name(p), re.I) for p in ps)}
    drivers = fets & set(pads) or {r for r in pads if is_ic(fps[r]) and not any(_GATE_HIGH_PIN.match(f) for f in _pin_names(fps[r]))}
    coils = [q.poly for r, ps in pads.items() if part_kind(fps[r]) in ("L", "FB", "T") for q in ps]
    if not coils:
        return 0.0, ""
    return max(((min(p.poly.distance(c) for p in pads[r] for c in coils), r) for r in drivers), default=(0.0, ""))


def check_switch_node(ctx: Context) -> list[Finding]:
    out = []
    sw_nets = [n for n, r in ctx.roles.items() if r.role == "switch_node"]
    victims = [n for n, r in ctx.roles.items() if r.role in OVERLAP_VICTIM_ROLES and r.role != "switch_node"]
    for net in sw_nets:
        cu = net_copper(ctx, net)
        own = _rides_on(ctx, net)  # not disturbed by it: they move with it
        # pads alone are unavoidable; area counts copper on each layer
        area = sum(g.area for g in cu.values())
        near = []
        for vnet in victims:
            if vnet in own:
                continue
            for t in ctx.tracks_by_net.get(vnet, []):
                same = cu.get(t.layer)  # a gate trace beside its own phase is normal; one above or below it is not
                if same is not None and not same.is_empty and ctx.role(vnet) in SENSITIVE_ROLES:
                    d = same.distance(t.line) - t.width / 2
                    if d < SW_PROXIMITY_MM:
                        near.append((d, vnet, t, "same layer"))
                for adj in reference_layers(ctx.board, t.layer):
                    g = cu.get(adj)
                    if g is not None and not g.is_empty:
                        ov = t.line.intersection(g).length
                        if ov > 0.5:
                            near.append((-ov, vnet, t, f"over it on {adj}"))
        if area <= SW_AREA_WARN_MM2 and not near:
            continue
        name = ctx.name(net)
        sev_area = 0.0 if area <= SW_AREA_WARN_MM2 else 0.3 + 0.7 * saturate(area - SW_AREA_WARN_MM2, SW_AREA_ERR_MM2 - SW_AREA_WARN_MM2)
        sev_near = 0.6 if near else 0.0
        reach, driver = _pin_to_inductor(ctx, net)
        victim_names = sorted({ctx.name(v) for _, v, _, _ in near})
        shapes = []
        for l, g in cu.items():
            shapes += poly_shapes(g, l, "problem")
        for d, vnet, t, how in near:
            shapes += line_shapes(t.line, t.layer, "context", t.width)
        parts = [f"{name} has {area:.0f} mm² of copper (warning above {SW_AREA_WARN_MM2:.0f} mm²)."]
        if near:
            parts.append(f"Sensitive nets close to it: {', '.join(victim_names[:4])}" + (" and more." if len(victim_names) > 4 else "."))
        if reach > PIN_TO_INDUCTOR_MM:
            parts.append(f"Its inductor is {reach:.0f} mm from {driver}, which switches it, so this copper has to span that distance.")
        parts.append("Switch-node copper is driven with fast, large voltage swings and couples capacitively into anything near it.")
        out.append(
            Finding(
                check="switch_node",
                key=net,
                title=f"Switch node {name}: {area:.0f} mm²" + (f", inductor {reach:.0f} mm away" if reach > PIN_TO_INDUCTOR_MM else "") + (f", near {victim_names[0]}" if near else ""),
                subject=name,
                explanation=" ".join(parts),
                metric_name="switch-node copper area",
                metric_value=round(area, 1),
                metric_unit="mm²",
                threshold=SW_AREA_WARN_MM2,
                severity=max(sev_area, sev_near),
                confidence=ctx.net_conf(net),
                nets=[net] + sorted({v for _, v, _, _ in near}),
                layers=sorted(cu),
                item_uuids=_uuids(ctx.tracks_by_net.get(net, [])),
                shapes=shapes,
                fix=(f"Move the inductor and {driver} closer together. " if reach > PIN_TO_INDUCTOR_MM else "") + "Keep the switch node as small as the current allows, and route sensitive nets away from it or shield them with ground."
                + (f" {name} floats on {ctx.name(min(_bootstrap_of(ctx, net)))}: keep the two together, without ground between." if own and _bootstrap_of(ctx, net) else
                   f" Keep {' and '.join(sorted(ctx.name(n) for n in own))} close to it, without ground between: {'they return' if len(own) > 1 else 'it returns'} through this switch node." if own else ""),
                aggressor=1.0,
                extra={"net": net, "pin_to_inductor_mm": round(reach, 1), "switched_by": driver},
                assumptions=[f"proximity threshold {SW_PROXIMITY_MM} mm is our own choice"] if near else [],
            )
        )
    return out


# ---- 6. edges and decoupling ---------------------------------------------------------------


def _plane_band(ctx: Context, layer: str, reach: float, lines: list):
    """The strip ``reach`` wide along the edges of ``layer``'s reference copper, as far as one of ``lines`` can meet it: a plane has a hole
    round every via of another net, and most of them are nowhere near."""
    ref = ctx.reference_copper(layer)
    rings = shapely.get_parts(ctx.reference_edge(layer))
    near = np.unique(shapely.STRtree(lines).query(rings, predicate="dwithin", distance=reach + 0.01)[0]).tolist()

    def make():
        band = shapely.multilinestrings(rings[near]).buffer(reach, quad_segs=4).intersection(ref) if near else Polygon()
        shapely.prepare(band)
        return band
    return kept(ctx.board, ("edge band", *ctx.reference_key(layer), reach, tuple(near)), make)


CALLOUTS = 3  # own choice: distances drawn for each kind of edge, at the longest runs along it


def _edge_callouts(near: list, edge_of, what: str) -> list[Shape]:
    """How far the copper of a trace is from an edge, drawn where it is closest, for the longest runs of ``near`` [(track, the part near the edge)]."""
    runs: dict[tuple, list] = {}
    for t, g in near:
        runs.setdefault((t.layer, t.width), []).extend(q for q in getattr(g, "geoms", [g]) if q.geom_type == "LineString" and q.length > 0)
    joined = [(q, *k) for k, lines in runs.items() for q in shapely.get_parts(shapely.line_merge(shapely.multilinestrings(lines)))]
    out = []
    for line, layer, width in sorted(joined, key=lambda r: -r[0].length)[:CALLOUTS]:
        edge = edge_of(layer)
        close = shapely.shortest_line(line, edge)
        middle = shapely.shortest_line(line.interpolate(0.5, normalized=True), edge)
        if middle.length <= close.length + 0.05:  # as close there as anywhere: a run beside a straight edge is told at its middle
            close = middle
        (ax, ay), (bx, by) = close.coords[0], close.coords[-1]
        gap = close.length - width / 2
        if gap < 0.01:  # the copper reaches the edge: nothing to draw a distance across
            out.append(Shape("label", None, [r3(ax), r3(ay)], "measure", text=f"on the {what}"))
            continue
        k = width / 2 / close.length
        out.append(Shape("line", None, [[r3(ax + (bx - ax) * k), r3(ay + (by - ay) * k)], [r3(bx), r3(by)]], "measure", 0.1, text=f"{gap:.2f} mm to {what}"))
    return out


def check_edge_decap(ctx: Context) -> list[Finding]:
    out = []
    board_band = None
    if ctx.board.outline is not None:
        board_band = ctx.board.outline.boundary.buffer(EDGE_MM, quad_segs=4)
        shapely.prepare(board_band)
    plane_band: dict[str, object] = {}  # layer -> band along the edges of its reference copper
    fast: dict[str, list] = {}  # layer -> the lines measured against it
    for net, tracks in ctx.tracks_by_net.items():
        if ctx.role(net) in FAST_ROLES and ctx.role(net) != "switch_node":
            for t in tracks:
                fast.setdefault(t.layer, []).append(t.line)
    for net, tracks in ctx.tracks_by_net.items():
        role = ctx.role(net)
        if role not in FAST_ROLES or role == "switch_node":
            continue
        radiator = ctx.antenna_conductor(net)  # an antenna belongs at the edge
        ignore = ctx.own_clearance_zone(net, extra=1.0).union(radiator)
        near_board, near_plane = [], []
        for t in tracks:
            if board_band is not None and board_band.intersects(t.line):
                g = t.line.intersection(board_band).difference(radiator)
                if g.length > 0.2:
                    near_board.append((t, g))
            ref = ctx.reference_copper(t.layer)
            if ref.is_empty or ctx.stackup.assumed:
                continue
            if t.layer not in plane_band:
                h = ctx.height_to_ref(t.layer) or 0.2
                plane_band[t.layer] = _plane_band(ctx, t.layer, max(3 * h, 0.5), fast[t.layer])
            band = plane_band[t.layer]
            if not band.intersects(t.line):
                continue
            g = t.line if band.covers(t.line) else t.line.intersection(band)
            if not ignore.is_empty:
                g = g.difference(ignore)
            if g.length > 0.5:
                near_plane.append((t, g))
        lb = sum(g.length for _, g in near_board)
        lp = sum(g.length for _, g in near_plane)
        if lb < 1.0 and lp < 2.0:
            continue
        name = ctx.name(net)
        shapes = []
        for t in tracks:
            shapes += line_shapes(t.line, t.layer, "context", t.width)
        for t, g in near_board + near_plane:
            shapes += line_shapes(g, t.layer, "problem", max(t.width, 0.25))
        if lb >= 1.0:
            shapes += _edge_callouts(near_board, lambda _: ctx.board.outline.boundary, "board edge")
        if lp >= 2.0:
            shapes += _edge_callouts(near_plane, ctx.reference_edge, "plane edge")
        bits = []
        if lb >= 1.0:
            bits.append(f"{lb:.1f} mm within {EDGE_MM:.0f} mm of the board edge")
        if lp >= 2.0:
            bits.append(f"{lp:.1f} mm along the edge of its reference plane")
        runs = [
            {"layer": t.layer, "width": t.width, "coords": [[r3(x), r3(y)] for x, y in line.coords]}
            for t, g in near_board
            for line in getattr(g, "geoms", [g])
            if line.geom_type == "LineString" and line.length > 0.2
        ]
        fenced = fence_cover(ctx, runs)[1]
        out.append(
            Finding(
                check="edge_decap",
                key=f"edge:{net}",
                title=f"{name} runs {' and '.join(bits)}",
                explanation=(
                    f"{name} runs {' and '.join(bits)}. Near an edge the return current cannot spread on both sides of the trace, "
                    "so more field escapes and the net radiates more."
                    + (f" {fenced:.1f} mm of it has ground vias between it and the board edge. That is not counted as a cure: a measured benefit is only "
                       "known for traces between two ground planes." if fenced >= 1.0 else "")
                ),
                metric_name="length near an edge",
                metric_value=round(lb + lp, 1),
                metric_unit="mm",
                threshold=None,
                severity=saturate(lb, 6.0) * 0.8 + saturate(lp, 10.0) * 0.5,
                confidence=ctx.net_conf(net),
                nets=[net],
                layers=sorted({t.layer for t, _ in near_board + near_plane}),
                item_uuids=list(dict.fromkeys(_uuids([t for t, _ in near_board + near_plane]))),
                shapes=shapes,
                fix=f"Pull {name} at least {EDGE_MM:.0f} mm in from the board edge and about 3x the dielectric height in from plane edges, or route it on an inner layer between planes.",
                aggressor=ctx.aggressor(net),
                subject=name,
                extra={"runs": runs, "fenced_mm": round(fenced, 1)},
                assumptions=(
                    ["plane-edge distance withheld: the stackup is a placeholder, so heights are unknown"]
                    if ctx.stackup.assumed
                    else ["plane edge band is 3 x height to the reference plane"]
                ),
            )
        )
        out[-1].severity = min(1.0, out[-1].severity)

    return out + _check_decoupling(ctx)


DECAP_MIN_F = 1e-9  # own choice: a smaller one is an RF bypass and does not serve a supply pin alone


_STRAP_PIN = re.compile(r"^(?:CFG|STRAP|MODE|PUDC|BOOT)(?!.*V(?:DD|CC))", re.I)  # tied to a supply to set a level; draws nothing
_VBUS_PIN = re.compile(r"^V?BUS(?:$|[^A-Z]|C$|SENSE|DET|MON)", re.I)


_VOLTAGE_PIN = re.compile(r"^\+?(\d+(?:V\d*|\.\d+V))(?:$|_\()", re.I)  # a pin named after its voltage alone: 5V, 3V3, +3.3V, +5V_(INPUT); not a module's 1V8_OUT
_BOARD_WORDS = {"devkit", "devkitc", "devkitm", "devboard", "breakout"}


def _plug_in_board(fp) -> bool:
    """A development or breakout board plugged in as one part: it regulates and decouples its own supplies. Told by its name,
    or by pins for two supplies of which at least one is named after a voltage (chips and radio modules name VDD, or one voltage)."""
    if set(re.findall(r"[a-z]+", f"{fp.value} {fp.lib_id}".lower())) & _BOARD_WORDS:
        return True
    names = {pin_name(p).upper().lstrip("+") for p in fp.pads}
    if {"VSYS", "3V3_EN", "RUN"} <= names:  # the pins of a Raspberry Pi Pico and of the boards built like it, also when soldered flat
        return True
    if {"RAW", "VCC"} <= names and len(names) >= 10:  # an Arduino Pro Mini or Pro Micro: RAW goes to its own regulator
        return True
    volts = {m.group(1) for n in names if (m := _VOLTAGE_PIN.match(n))}
    return len(volts) > 1 or bool(volts) and len(names) >= 10 and bool(names & {"VBUS", "VSYS", "VBAT", "VIN"}) and 2 * len({p.number for p in fp.pads if p.kind == "thru_hole"}) > len({p.number for p in fp.pads})  # pin rows, also with a pad beside each hole; a soldered module has at most thermal holes


def _served_pins(ctx: Context, fp) -> list:
    """The supply pins that need a capacitor of their own. Not returns (-VIN, V-, VSSA), status and sync pins, inputs that
    measure a voltage beside the chip's real supply, or strap pins; not a supply net that reaches nothing else; and not a
    VBUS pin beside another supply pin: that one senses the cable's voltage (measured on the grades: five such findings, all
    wrong). In a converter VBUS and VIN are the input, so they stay."""
    converter = any(ctx.role(p.net) == "switch_node" for p in fp.pads)
    loose = _loose_types(ctx, fp)
    com = _driver_return(fp)
    floats = {n for q in fp.pads if q.net for n in _bootstrap_of(ctx, q.net)}  # VS under VB: the high side's return, a switching output
    pads = [p for p in _supply_pads(ctx, fp) if not (p.net == com and re.match(r"^COM\d?$", pin_name(p), re.I)) and p.net not in floats and not _STRAP_PIN.match(p.pinfunction or "") and not is_return_pin(p) and not is_status_pin(p)
            and (converter and _CONVERTER_IN.match(pin_name(p)) or not is_sense_input(fp, p))
            and (len(ctx.pads_by_net.get(p.net, [])) > 1 or ctx.tracks_by_net.get(p.net))
            and not (loose and p.pinfunction and not _SUPPLY_PIN.match(p.pinfunction) and not says_supply(p)) and not supply_need.denies_supply(ctx, fp, p)]
    if converter:
        return pads
    others = [p for p in fp.pads if p.net in ctx.power_nets and not _VBUS_PIN.match(p.pinfunction or "") and not _CONTROL_PIN.match(p.pinfunction or "")
              and not is_return_pin(p) and not is_status_pin(p) and (_SUPPLY_PIN.match(p.pinfunction or "") or p.pintype == "power_in")]
    return [p for p in pads if not (others and _VBUS_PIN.match(p.pinfunction or ""))]


def _loose_types(ctx: Context, fp) -> bool:
    """Does the symbol type pins as power inputs that are plainly none: a switch pin, a bootstrap pin, a pin on a switching
    node? Then its types say nothing, and only a pin's name makes it a supply pin."""
    return any(p.pintype == "power_in" and (ctx.role(p.net) == "switch_node" or _SW_PIN.match(pin_name(p)) or _BST_PIN.match(pin_name(p))) for p in fp.pads)


def _passive_network(ctx: Context, fp) -> str | None:
    """Why a part is a filter or protection array and no chip, or None. Its symbol has to say so: every pin that is neither a supply
    nor a ground is typed passive. That alone holds for a part without pin names (an optocoupler, a clamp array, a header drawn as a
    box). A part with pin names needs the board to agree, because controllers are drawn with plain pins too: at least half of those
    pins must sit on a line of a connector, or of a card holder, where a filter array stands, and none on a gate or a switching node. A controller's
    plain pins lead to resistors, capacitors and transistors. Or the symbol itself says that the part only gives: power outputs and no power input."""
    types = {p.pintype for p in fp.pads if p.pintype}
    if not types or types & _SIGNAL_TYPES:
        return None
    rest = [p for p in fp.pads if p.pintype not in ("power_in", "power_out") and "no_connect" not in p.pintype and p.net and not p.net.startswith("unconnected-")]
    if not rest or any(p.pintype != "passive" for p in rest):
        return None
    if not any(p.pinfunction for p in fp.pads):
        return "no pin has a name and all are typed passive"
    kinds = {t.split("+")[0] for t in types}
    if "power_out" in kinds and "power_in" not in kinds:
        # the symbol does use the power types, and says: this part gives supplies and takes none. A chip has a power input (derived)
        return "its symbol has power outputs, no power input and no pin typed as a signal: where supplies come onto the board (a connector, a module's contact field), not a chip that draws from them"
    rest = [p for p in rest if p.net not in ctx.ground_nets | ctx.power_nets]  # a regulator's ground pins are drawn passive too
    if not types & {"power_in", "power_out"} or len(rest) < 2 or any(ctx.role(p.net) in ("gate_drive", "switch_node") for p in rest):
        return None
    plugs = {q.footprint for p in rest for q in ctx.pads_by_net.get(p.net, []) if q.footprint != fp.ref and q.footprint in _connector_refs(ctx)}
    at = sum(any(q.footprint in plugs for q in ctx.pads_by_net.get(p.net, [])) for p in rest)
    return f"its signal pins are typed passive and {at} of {len(rest)} sit on lines of {', '.join(sorted(plugs)[:2])}: a filter or protection array" if 2 * at >= len(rest) else None


def _connector_refs(ctx: Context) -> set[str]:
    """Connectors and holders of cards: where a line leaves the board."""
    return kept(ctx.board, ("connector refs",), lambda: frozenset(f.ref for f in ctx.board.footprints if is_connector(f) or set(part_words(f"{f.value} {f.lib_id}")) & _HOLDER_WORDS))


_HOLDER_WORDS = {"sim", "simcard", "microsd", "sd", "card", "holder"}


_CONVERTER_IN = re.compile(r"^(?:P?VIN|VBUS|PVDD|PVCC)[_A-D\d]*$", re.I)


def _index_of(name: str) -> str:
    """What tells the supply pins of one chip apart: 'VDDA' and 'VSSA' give A, 'VIN+' and '-VIN' give VIN, 'V+' and 'V-' give V."""
    if m := re.match(r"^(?:VDD|VCC|VSS|VEE)_?([A-Z0-9])$", name, re.I):
        return m.group(1).upper()
    if m := re.match(r"^[-+\u2212]?_?(V[A-Z]*?)_?[-+\u2212]?(?:_?\d+)?$", name, re.I):
        return m.group(1).upper()
    return name.upper()


def _driver_return(fp) -> str | None:
    """The net on the COM pin of a gate driver with a low-side output: where that gate's current returns, on a negative rail too."""
    if fp is None or not any(_GATE_LOW_PIN.match(f) for f in _pin_names(fp)):
        return None
    return next((p.net for p in fp.pads if p.net and re.match(r"^COM\d?$", pin_name(p), re.I)), None)


def _own_returns(fp, pin) -> set[str]:
    """The nets of the return pins that belong to this supply pin: -VIN for +VIN, V- for V+, VSSA for VDDA, and COM for the
    supply of a gate driver's low side."""
    if re.match(r"^(?:VCC|VDRV|VCCL|VL)$", pin_name(pin), re.I) and (com := _driver_return(fp)) and com != pin.net:
        return {com}
    want = _index_of(pin_name(pin).split("/")[0])
    return {q.net for q in fp.pads if q.net and q.net != pin.net and is_return_pin(q) and _index_of(pin_name(q).split("/")[0]) == want}


def _pin_returns(ctx: Context, fp, pin) -> set[str]:
    """The nets that can be the return of one supply pin. A chip across an isolation gap has a ground on each
    side, so this is asked per pin and not per chip. Where the pin's own circuit has no known ground (only
    capacitors would tell), every ground of the chip will do. The pin's own return pin always counts."""
    own = _own_returns(fp, pin)
    nets = ctx.ground_nets | _own_ground(ctx, fp)
    d = ctx.isolation.domain_of(pin.net)
    if d is None or not ctx.isolation.domains[d] & nets:
        return nets | own
    return {n for n in nets if not ctx.split({pin.net}, {n})} | own


_CHIP_GND_PIN = re.compile(r"^[ADPS]?(?:GND|VSS)", re.I)  # also a ground for one block: GNDPLL
_DCDC_OUT_PIN = re.compile(r"^(?:DCC|DCDC|SW|LX|PH|L\d|VSW|VLX|DCCH)", re.I)
SMALL_CHIP_PADS = 24  # own choice


def _chip_grounds(fp) -> set[str]:
    return {p.net for p in fp.pads if p.net and _CHIP_GND_PIN.match(pin_name(p))}


UNKNOWN_SIDE = "on the far side of the chip's own inductor, and without pin names nothing tells a step-down's output from a step-up's input"


def _inductor_side(ctx: Context, fp, pin) -> str | None:
    """Which side of the chip's own converter a pin is on that an inductor joins to another, switched pin of the chip: "output" (a
    step-down delivers here; the pin only watches), "input" (a step-up draws from here), "unknown", or None where no such inductor is.
    A step-down with both switches inside and a step-up with its rectifier inside are the same circuit run in opposite directions,
    so the wiring of the power path cannot tell them apart (derived). What tells them: a pin's name; a diode that leads on from
    the switched end (step-up); the feedback divider, which hangs on the output whichever way the power runs."""
    mine = {q.net for q in fp.pads if q.net} - {pin.net}
    if not _through(ctx, pin.net, "L") & mine - ctx.return_nets:
        return None
    if _boost_through_diode(ctx, fp, pin):
        return "input"
    if pin.pinfunction:
        return "output"
    watched = {n for m in mine - ctx.return_nets if (ends := _through(ctx, m, "R")) & ctx.ground_nets for n in ends & ctx.power_nets}  # what a divider to ground hangs on
    return "output" if pin.net in watched else "input" if watched & mine else "unknown"


def _no_supply(ctx: Context, fp, pin) -> str | None:
    """Why a pin on a supply-like net draws no supply current, told by what is on the net (derived), or None. A pin with a supply's
    name stays one, unless it is a converter's output."""
    rest = [o for o in ctx.board.footprints if o.ref != fp.ref and any(p.net == pin.net for p in o.pads) and part_kind(o) != "TP"]
    if any(part_kind(o) == "L" for o in rest) and _DCDC_OUT_PIN.match(pin_name(pin)):
        return "a converter output: it drives an inductor"
    if not _SUPPLY_PIN.match(pin_name(pin)) and (side := _inductor_side(ctx, fp, pin)) in ("output", "unknown"):
        # an inductor leads here from another pin of this chip, on a net that holds no voltage: the chip switches that end. A pin
        # with a name that says no supply watches what the inductor delivers (FB, SRP)
        return UNKNOWN_SIDE if side == "unknown" else "on the far side of the chip's own inductor: its output or feedback"
    if (through := _only_kilohms(ctx, fp, pin)) and any(to & ctx.power_nets for _, to in through):
        return "fed from a supply through a kilohm or more and nothing else: no supply current can run there, whatever the pin is called"
    if _SUPPLY_PIN.match(pin.pinfunction or "") or not rest:
        return None
    far = {o.ref: {p.net for p in o.pads if p.net} - {pin.net} for o in rest}
    own = {p.net for p in fp.pads if p.net} - ctx.ground_nets
    if all(part_kind(o) == "C" and far[o.ref] and far[o.ref] <= own for o in rest):
        return "a charge pump: only capacitors between pins of this chip"
    ohms = {o.ref: parse_ohms(o.value) or 0.0 for o in rest if part_kind(o) == "R"}
    if (all(part_kind(o) in ("R", "C") for o in rest) and len(ohms) >= 2 and min(ohms.values()) >= DIVIDER_OHM
            and any(far[r] & ctx.ground_nets for r in ohms) and any(far[r] - ctx.ground_nets for r in ohms)):
        return "a measurement: a divider feeds it"
    return None


DIVIDER_OHM = 1000.0  # own choice: no supply is fed through resistors this large


def _only_kilohms(ctx: Context, fp, pin) -> list[tuple]:
    """[(resistor, the nets behind it)] if nothing but fitted resistors of a kilohm or more is on the pin's net beside the chip
    itself; else []. Where one of them leads to a supply, the pin is fed too weakly to draw a supply current. Where none does,
    nothing feeds the pin at all."""
    rest = [o for o in ctx.board.footprints if o.ref != fp.ref and not not_fitted(o) and part_kind(o) != "TP" and any(p.net == pin.net for p in o.pads)]
    if not rest or not all(part_kind(o) == "R" and (parse_ohms(o.value) or 0.0) >= DIVIDER_OHM for o in rest):
        return []
    return [(o, {p.net for p in o.pads if p.net} - {pin.net}) for o in rest]


_SOURCE_PIN = re.compile(r"^(?:P?V?OUT|VO|REG|\+?\d+V)", re.I)


def _measures_only(ctx: Context, fp, pin) -> bool:
    """Is a pin called VIN the analog input of a converter that has its supply elsewhere (VA, VDD)? Yes if another pin of the chip
    sits on a supply with a capacitor, nothing on this chip regulates, and nothing on the net can feed a chip or draws from it: no
    capacitor, inductor, diode, transistor, connector, supply pin or regulator output, and no resistor to a supply (derived)."""
    if not re.match(r"^VIN\d?$", pin_name(pin), re.I) or pin.pintype == "power_in":
        return False
    if any(_REGULATOR_PIN.match(a) or _SOURCE_PIN.match(a) for q in fp.pads for a in pin_name(q).split("/")):
        return False
    if not any(q.net != pin.net and q.net in ctx.power_nets and re.match(r"^[A-Z]{0,2}V(?:A|D|DD|CC|S|IO)?(?:$|[_A-D\d+])", pin_name(q), re.I)
               and _supply_caps(ctx, q.net, ctx.ground_nets)[0] for q in fp.pads):
        return False
    rest = [o for o in ctx.board.footprints if o.ref != fp.ref and any(p.net == pin.net for p in o.pads) and part_kind(o) != "TP"]
    for o in rest:
        if part_kind(o) == "R" and not {p.net for p in o.pads if p.net} & (ctx.power_nets - {pin.net}):
            continue
        if not is_ic(o) or is_connector(o) or any(p.net == pin.net and (p.pintype in ("power_out", "power_in") or not p.pinfunction or _SOURCE_PIN.match(pin_name(p)) or _SUPPLY_PIN.match(pin_name(p)))
                                                  for p in o.pads):
            return False
    return bool(rest)


_RAIL_WORD = re.compile(r"^(?:V?(?:IN|BAT|BATT|BUS|SYS)|\d+V\d*|\d+\.\d+V)$", re.I)


def _same_rail(a: str, b: str) -> bool:
    """Do two net names begin with the same input, battery or voltage (+5V and +5V_SW, V_IN_A and V_IN_B), and name no other
    voltage after it?"""
    a, b = ([w for w in re.split(r"[_\s+-]+", n.upper()) if w] for n in (a, b))
    k = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return any(_RAIL_WORD.match(w) for w in a[:k]) and not any(re.search(r"\dV", w) for w in a[k:] + b[k:])


def _pass_element(ctx: Context, fp) -> bool:
    """A switch, electronic fuse or ideal diode in a supply line, on a board without pin names: a small chip with two supply nets
    that are one rail by name, and otherwise only resistors, capacitors and unused pins. A regulator changes the voltage, a level
    shifter has signals (derived). It passes the current on; which side is its supply is not known."""
    if any(p.pinfunction for p in fp.pads) or len(fp.pads) > SMALL_CHIP_PADS:
        return False
    nets = {p.net for p in fp.pads if p.net}
    rails = sorted(nets & ctx.power_nets - ctx.ground_nets)
    if len(rails) != 2 or not _same_rail(short_name(rails[0]), short_name(rails[1])):
        return False
    others = nets - set(rails) - ctx.ground_nets
    return all(part_kind(o) in ("R", "C", "TP") for o in ctx.board.footprints if o.ref != fp.ref and any(p.net in others for p in o.pads))


def _corner_supply(ctx: Context, fp) -> str | None:
    """The supply pin of a two-row chip without pin names where its ground is the last pin of the first row: then the last pin of
    all is the supply (the usual order of logic chips and op-amps, derived)."""
    n = len(numbers := {p.number for p in fp.pads if p.number.isdigit()})
    if n not in (8, 14, 16, 20) or numbers != {str(i) for i in range(1, n + 1)}:
        return None
    on = {p.number: p.net for p in fp.pads}
    return str(n) if on[str(n // 2)] in ctx.ground_nets else None


def _boost_through_diode(ctx: Context, fp, pin) -> bool:
    own = {p.net for p in fp.pads if p.net} - ctx.ground_nets
    return any(_through(ctx, sw, "D") - ctx.ground_nets - {pin.net} for sw in _through(ctx, pin.net, "L") & own)


def _boost_input(ctx: Context, fp, pin) -> bool:
    """The input of a step-up converter: an inductor leads from this supply to another pin of the chip, and a diode from there on
    to a third net; or, with the rectifier inside the chip, the feedback divider hangs on the chip's other supply (derived)."""
    return _boost_through_diode(ctx, fp, pin) or not pin.pinfunction and _inductor_side(ctx, fp, pin) == "input"


def _into_plane(ctx: Context, pin) -> bool:
    """Does the pin reach a plane of its net through a via next to it?"""
    near = [v for v in ctx.vias_by_net.get(pin.net, []) if Point(v.at).distance(pin.poly) <= OWN_VIA_MM]
    pours = [ctx.fill(l, frozenset({pin.net})) for l in ctx.board.copper_layers if l not in pin.layers] if near else []
    return any(not g.is_empty and g.distance(Point(v.at)) <= v.size / 2 for g in pours for v in near)


OWN_VIA_MM = 2.0  # own choice


def _module_input(ctx: Context, fp, pin) -> bool:
    """The input of a converter module, whose switching loop is inside: an input and an output, and either a return for each of
    them on a different net, or a name that says converter. Nothing on it switches outside."""
    if not _POWER_IN.match(pin_name(pin).strip("+")) or any(ctx.role(p.net) == "switch_node" for p in fp.pads):
        return False
    outs = [p for p in fp.pads if p.net and p.net != pin.net and re.match(r"^\+?V?(?:OUT|O)\d?[_+]?$", pin_name(p), re.I)]
    back = _own_returns(fp, pin)
    return bool(outs) and (any(back and (b := _own_returns(fp, o)) and not b & back for o in outs) or bool(set(part_words(f"{fp.value} {fp.lib_id}")) & _DCDC_WORDS))


def _named_return(ctx: Context, fp, pin, cap) -> str | None:
    """The net a new capacitor for this pin must lead to, where that is not simply the board's ground; else None."""
    main = max(ctx.ground_nets, key=lambda n: (len(ctx.pads_by_net.get(n, [])), n), default=None)
    same = lambda n: not ctx.split({pin.net}, {n})  # noqa: E731
    own = _own_returns(fp, pin) or {n for n in _own_ground(ctx, fp) | _chip_grounds(fp) | {p.net for p in fp.pads if p.net in ctx.ground_nets} if same(n)}
    ends = {p.net for p in cap.pads if p.net} - {pin.net} - _through(ctx, pin.net, "R", LINK_OHM) if cap else set()
    if not own & ends and main in own or not (own or ends):
        return None
    net = min(own & ends or own or ends)  # a capacitor to one of the chip's grounds settles which of them it is
    tied = any({net, main} <= set(b.nets) for b in net_bridges(ctx.board)) or main in _through(ctx, net, "R", 10.0) | _through(ctx, net, "FB") | _through(ctx, net, "L")
    return None if net == main or tied else net


def _supply_caps(ctx: Context, net: str, returns: set[str]) -> tuple[list, list]:
    """([(capacitor, its pad on ``net``)] that lead to one of ``returns``, the same for those that lead elsewhere). Also
    capacitors with more than two pads, such as large film and electrolytic ones, as long as they join two nets."""
    good, other = [], []
    damped = returns | supply_need.ground_ends(ctx, returns)
    # the same supply on the other side of a link or a current shunt: a capacitor there still serves the pin. A larger resistor makes a filter with one on the pin's side
    nets = {net} | _through(ctx, net, "R", LINK_OHM) - returns
    for fp in ctx.board.footprints:
        if part_kind(fp) != "C" or not_fitted(fp) or not (pad := _pad_on(fp, nets)):
            continue
        ends = {q.net for q in fp.pads if q.net} - {pad.net}
        if supply_need.feedthrough(fp, pad.net, returns):  # made for this, so its small value counts
            good.append((fp, pad))
        elif (parse_farads(fp.value) or 1.0) >= DECAP_MIN_F and len(ends) == 1:
            (good if ends & damped else other).append((fp, pad))
    return good, other


def _caps_behind(ctx: Context, fp, net: str, returns: set[str]) -> tuple[str, object, list]:
    """(what stands in the supply line, that part, the capacitors behind it) for a pin whose own net has no capacitor to its return."""
    kind, found = supply_need.behind(ctx, fp, net)
    for part, far in found:
        if caps := _supply_caps(ctx, far, returns)[0]:
            return kind, part, caps
    return kind, found[0][0] if found else None, []


_REGULATOR_PIN = re.compile(r"^(?:VI|VIN|IN|VO|VOUT|OUT|GND|EP|PAD|TAB|NC|DNC|~?\{?(?:EN|ENABLE|CE|SHDN|SD|ON)\}?|BP|BYP|BYPASS|NR|SS|ADJ|FB|SENSE|SNS|PG|POK)\d?$", re.I)  # with these alone nothing can switch a coil outside


def _linear_regulator(ctx: Context, fp) -> bool:
    """A small regulator by its pins: an input and an output, and nothing on it that switches. A finished module switches inside."""
    if supply_need.module(fp):
        return False
    alts = {a.upper() for p in fp.pads for a in pin_name(p).split("/")}
    return (len({p.number for p in fp.pads}) <= 8 and any(re.match(r"^(?:VO|VOUT|OUT)\d?$", a) for a in alts) and any(re.match(r"^(?:VI|VIN|IN)\d?$", a) for a in alts)
            and (any(p.pintype == "power_out" for p in fp.pads) or len({p.number for p in fp.pads}) == 3 or all(_REGULATOR_PIN.match(a) for a in alts if a)) and not any(ctx.role(p.net) == "switch_node" for p in fp.pads))


_GATE_PIN = re.compile(r"^(?:\d?(?:A|B|C|Y|OE|EN|IN|OUT)\d?|NC|\d*)$", re.I)  # a logic gate or buffer; a charger's STAT or a regulator's FB is not
_LED_DATA_PIN = re.compile(r"^(?:DIN|DI|DOUT|DO|SDI|SDO|CKI|CKO|CIN|VDD|VCC)$", re.I)  # an addressable LED takes a data line
_MEMORY_PIN = re.compile(r"^(?:SDA|SCL|WP|NC|A\d|E\d|GND|EP)$", re.I)


def _light_load(ctx: Context, fp) -> str | None:
    """Why a small chip draws too little, too rarely, for a far capacitor to matter (derived), or None: a serial memory on the
    two-wire bus (SDA, SCL, address and write-protect pins, nothing else), or a gate that only lights an LED."""
    count = len({p.number for p in fp.pads})
    if count > 8:
        return None
    signals = [p for p in fp.pads if p.net and not p.net.startswith("unconnected") and p.net not in ctx.power_nets | ctx.ground_nets]
    if any(ctx.role(p.net) in FAST_ROLES | {"gate_drive", "analog"} for p in signals):
        return None
    supply = {p.number for p in _served_pins(ctx, fp)}
    names = {pin_name(p).upper() for p in fp.pads if p.number not in supply and not is_return_pin(p) and pin_name(p)}
    if {"SDA", "SCL", "WP"} <= names and all(_MEMORY_PIN.match(n) for n in names):
        return "a small serial memory, rarely accessed"
    fps = {f.ref: f for f in ctx.board.footprints}

    def lights(net: str, came: str, deep: bool = False) -> bool:
        """Does ``net`` lead to an LED, and to nothing but LEDs, resistors and test points?"""
        ends = [fps[r] for r in {q.footprint for q in ctx.pads_by_net.get(net, [])} - {came, fp.ref} if r in fps]
        led = [e for e in ends if part_kind(e) in ("D", "LED") and not any(_LED_DATA_PIN.match(pin_name(q)) for q in e.pads) and "led" in {*part_words(e.value), *part_words(e.lib_id)}]
        res = [e for e in ends if part_kind(e) == "R"]
        if any(e not in led and e not in res and e.prefix != "TP" for e in ends):
            return False
        onward = [] if deep else [lights(q.net, r.ref, True) for r in res for q in r.pads if q.net != net and q.net not in ctx.power_nets | ctx.ground_nets]
        return all(onward) and bool(led or onward)

    if count <= 6 and all(_GATE_PIN.match(pin_name(p).strip("/~")) for p in signals) and any(lights(p.net, "") for p in signals):
        return "a gate that only lights an LED"
    return None


def _why_quiet(ctx: Context, fp, pick: tuple, on_net: list, linear: bool) -> str | None:
    """Why the distance of this pin is only worth a note, or None. ``pick`` and ``on_net``: what _check_decoupling measured for the pin
    and for all pins of the chip on its net."""
    d, cap, p = pick[0], pick[1], pick[3]
    if linear:  # it can oscillate without its capacitor: with none at all it keeps its place in the list
        return "a linear regulator draws no switching current" if cap else None
    rest = [x for x in on_net if x[3] is not p]
    return _light_load(ctx, fp) or supply_need.quiet(ctx, fp, p, d if cap else None, DECAP_WARN_MM, [x[0] for x in rest if pin_name(x[3]) == pin_name(p)], [x[0] for x in rest], _into_plane(ctx, p),
                                                    [l for l in find_loops(ctx).loops if l.owner == fp.ref])


UNFED_CONFIDENCE = 0.5  # own choice: a supply pin that nothing feeds is a fault or a pull-up source; the board does not say which
LOCAL_SUPPLY_CONFIDENCE = 0.5  # own choice: a capacitor that is there but far, on one part's own supply behind a diode or a switch, ranks below the same on a rail
ASK_SUPPLY_SEVERITY = 0.3  # own choice: a question, below every measured distance


def _feeds(ctx: Context, fp, net: str) -> list[str]:
    """What could feed a supply on ``net``, in words: a resistor, bead or inductor from a supply, a regulator's output, a
    connector. Gates, diodes, windings and the chip's own pins feed nothing."""
    out = []
    for o in ctx.board.footprints:
        if o.ref == fp.ref or not_fitted(o) or not any(q.net == net for q in o.pads):
            continue
        far = sorted({q.net for q in o.pads if q.net} - {net})
        if part_kind(o) in ("R", "L", "FB") and len(far) == 1 and far[0] in ctx.power_nets:
            out.append(f"{o.ref} ({o.value}) leads to {ctx.name(far[0])}")
        elif is_connector(o):
            out.append(f"{o.ref} is a connector")
        elif any(q.net == net and q.pintype == "power_out" for q in o.pads):
            out.append(f"{o.ref} has an output on it")
    return out


def _supply_questions(ctx: Context, fp) -> list[Finding]:
    """Pins that the symbol types as power inputs under a name that says no supply, on a net that nothing else makes a supply:
    no capacitor to ground, no rail's name. The pin's type alone does not make the net a supply and then the pin a supply pin
    (that was a circle); where something could feed a supply there, the user is asked what the net is. A gate drive, a sense
    line or the middle of a bridge has nothing that feeds it, and is left alone."""
    out, seen = [], set()
    if _loose_types(ctx, fp):
        return out
    for p in fp.pads:
        r = ctx.roles.get(p.net)
        if (p.pintype != "power_in" or supply_need.answers_itself(ctx, fp, p) or r is None or r.role != "other" or r.confirmed or p.net in seen or not p.pinfunction or says_supply(p) or is_thermal_pin(p)
                or is_return_pin(p) or is_status_pin(p) or _CHIP_GND_PIN.match(pin_name(p)) or _STRAP_PIN.match(pin_name(p)) or _CONTROL_PIN.match(pin_name(p))
                or _supply_caps(ctx, p.net, ctx.ground_nets | _own_ground(ctx, fp))[0] or not (feeds := _feeds(ctx, fp, p.net))):
            continue
        seen.add(p.net)
        pin, net = f"{fp.ref}.{pin_name(p)}", ctx.name(p.net)
        f = Finding(
            check="edge_decap", key=f"decap:{fp.ref}:{p.net}", title=f"Is {net} a supply? {pin} is drawn as a power input and has no capacitor",
            explanation=(f"The symbol of {fp.ref} types {pin_name(p)} as a power input, and {feeds[0]}. Nothing else says that {net} is a supply: it has no supply's name and no "
                         f"capacitor to ground. A reference, a calibration or a sense pin is drawn like this too, and needs no capacitor here; a supply pin does."),
            metric_name="pin to decoupling cap", metric_value=99.0, metric_unit="mm", threshold=DECAP_WARN_MM, severity=ASK_SUPPLY_SEVERITY, confidence=0.5,
            nets=[p.net], refs=[fp.ref], layers=p.layers[:1], item_uuids=_uuids([p]), shapes=poly_shapes(p.poly, p.layers[0], "problem"), fix="", fix_kind="flag",
            aggressor=0.5, subject=pin, extra={"not_measured": "whether this pin is a supply is not known", "ask": "supply"},
            assumptions=["a pin typed as a power input under a name that says no supply was not taken for a supply pin"])
        out.append(_hold(f, {"kind": "net", "nets": [p.net], "roles": {p.net: "power"}}, f"Say first whether {net} is a supply."))
    return out


def _check_decoupling(ctx: Context) -> list[Finding]:
    """Supply pins whose nearest capacitor is far away, or that have none at all. Any value counts (at
    these distances the connection matters more), unless it is known to be an RF bypass."""
    out = []
    ctx.not_checked[:] = [n for n in ctx.not_checked if n.get("check") != "decoupling"]
    looped = asks_for_cap(ctx)
    closed: dict[str, set[str]] = {}  # part -> the supplies from which its switching loop draws, through a capacitor that is there
    for l in find_loops(ctx).loops:
        if l.ring and not l.missing and l.kind not in _OUTPUT_SIDE:
            closed.setdefault(l.owner, set()).add(l.ring[0].net)
    for fp in ctx.board.footprints:
        if not is_ic(fp) or fp.prefix in ("RN", "RM", "VP", "ESD") or TVS_HINT.search(f"{fp.value} {fp.lib_id}") or not_fitted(fp):
            continue  # arrays, terminals and clamps draw no switching current
        if is_connector(fp) or fp.prefix in ("FPC", "FFC") or _plug_in_board(fp) or supply_need.no_chip(fp):
            continue  # a debug header draws nothing; a plugged-in board has its own regulator and capacitors
        named = any(p.pinfunction for p in fp.pads)
        if why := supply_need.unplaced(ctx, fp):
            if any(p.net in ctx.power_nets for p in fp.pads):
                ctx.not_checked.append({"check": "decoupling", "ref": fp.ref, "reason": f"{why}: not placed yet, so no distance was measured"})
            continue
        if not named and not any(p.net in ctx.ground_nets for p in fp.pads):
            continue  # nothing says that this part has a supply: an optocoupler, a switch
        if why := _passive_network(ctx, fp):
            if named and any(p.net in ctx.power_nets for p in fp.pads):  # said, not passed over in silence: the board agreed, but nothing proves it
                ctx.not_checked.append({"check": "decoupling", "ref": fp.ref, "reason": f"{why}, so its supply pin was not measured to a capacitor"})
            continue
        out += _supply_questions(ctx, fp)
        by_net: dict[str, list] = {}
        for p in _served_pins(ctx, fp):
            if (fp.ref, p.net) in looped or (why := _no_supply(ctx, fp, p)) or _measures_only(ctx, fp, p):
                if (fp.ref, p.net) not in looped and why == UNKNOWN_SIDE:
                    ctx.not_checked.append({"check": "decoupling", "ref": f"{fp.ref}.{p.number}", "reason": f"{why}; if it is an input, look at its capacitor by eye"})
                continue  # the switching-loop check already asks for this capacitor, or the pin needs none
            if (mine := closed.get(fp.ref)) and p.net not in mine and any(q.net in mine and q.pintype == "power_out" for q in fp.pads):
                continue  # the chip's own output pin holds the supply its loop draws from: it hands this pin's supply on through a switch inside, and the capacitors behind that carry the pulses
            returns = _pin_returns(ctx, fp, p)
            good, other = _supply_caps(ctx, p.net, returns)
            if not good and (more := _chip_grounds(fp) - returns):  # a capacitor to another ground pin of the same chip, such as its PLL's
                good, other = _supply_caps(ctx, p.net, more)
            through = None
            if not good:
                kind, part, more = _caps_behind(ctx, fp, p.net, returns)
                if kind == "coil":  # a switching node, or a choke that keeps radio signals out of the supply: a capacitor here would do harm, whatever the pin is called
                    ctx.not_checked.append({"check": "decoupling", "ref": f"{fp.ref}.{pin_name(p) or p.number}", "reason": f"behind the inductor {part.ref}, where no capacitor belongs; look at the one on its other side by eye"})
                    continue
                good, through = more, part if more else None
            caps = [(min(p.poly.distance(q.poly) for q in c.pads if q.net == cs.net), c, cs) for c, cs in good]
            if not caps and not named:
                continue  # without pin names, a power net alone does not make this a supply pin
            if not caps and not (_chip_grounds(fp) | _own_ground(ctx, fp) | _own_returns(fp, p) or any(q.net in ctx.ground_nets for q in fp.pads)):
                continue  # no ground pin either: too little is known to say that something is missing
            d, cap, cpad = min(caps, key=lambda x: x[0]) if caps else (math.inf, None, None)
            if cap and (why := supply_need.unplaced(ctx, cap)):
                ctx.not_checked.append({"check": "decoupling", "ref": f"{fp.ref}.{pin_name(p) or p.number}", "reason": f"its nearest capacitor, {cap.ref}, is {why}: not placed yet"})
                continue
            by_net.setdefault(p.net, []).append((d, cap, cpad, p, other, through))
        # pins, not pads: the holes in the pad under a chip are drawn as pads too
        small, corner, picks = len({p.number for p in fp.pads}) <= SMALL_CHIP_PADS, None if named else _corner_supply(ctx, fp), []
        for pins in by_net.values():
            # a small chip has one supply per net and pin name, and one capacitor serves all its pins; without pin names, which of
            # them is the supply is not known. A large chip needs a capacitor near each, so there the worst one counts
            groups: dict[str, list] = {}
            for x in pins:
                groups.setdefault(pin_name(x[3]) if small else x[3].number, []).append(x)
            if corner and (at := [x for x in pins if x[3].number == corner]):
                groups = {"": at}
            picks += [(min(g, key=lambda x: x[0]), sorted({x[3].number for x in g}, key=lambda n: (len(n), n))) for g in groups.values()]
        if picks and _pass_element(ctx, fp):
            picks = [min(picks, key=lambda x: x[0][0])]
        far = [x for x in picks if x[0][0] > DECAP_WARN_MM]
        if not far:
            continue
        linear = _linear_regulator(ctx, fp)
        # one finding for a chip: the worst pin that matters. A far pin that does not (the backup supply) must not hide it
        why_quiet = {id(x[0][3]): _why_quiet(ctx, fp, x[0], by_net[x[0][3].net], linear) for x in far}
        (d, cap, cpad, p, other, through), alike = max(far, key=lambda x: (why_quiet[id(x[0][3])] is None, x[0][0]))
        quiet = why_quiet[id(p)]
        back = _named_return(ctx, fp, p, cap)  # a floating side: a capacitor to the board's ground would bridge it
        unsure = not named and len(alike) > 1
        pin = f"{fp.ref}.{p.pinfunction or ('/'.join(alike) if unsure else p.number)}"
        module, boost = _module_input(ctx, fp, p), _boost_input(ctx, fp, p)
        what = "input capacitor" if module or boost else "decoupling cap"
        to = {back} if back else {q.net for q in cap.pads if q.net} - {p.net, cpad.net} if cap else _pin_returns(ctx, fp, p)
        both = not cap and not back and ctx.isolation.status != "none" and len(_own_ground(ctx, fp)) > 1  # a chip with two grounds, and nothing tells which
        near_gap = both or ctx.barrier(p.net).intersects(p.poly)
        # on its side for sure: the pin's own return pin, and a ground pin of this chip that a capacitor already joins to it
        if near_gap and not (to <= _own_returns(fp, p) or cap and to <= _own_ground(ctx, fp) | _chip_grounds(fp) or barrier.one_side(ctx, p.net, to)):
            advice = f"{ctx.barrier_note()}."
        else:
            advice = (f"Place {'an input capacitor, of the value its data sheet asks for,' if module or boost else 'a 100 nF capacitor'} within a few mm of {pin}, "
                      + (f"between {ctx.name(p.net)} and {ctx.name(back)}, the return of that supply, not to the board's ground." if back else "with short vias to ground.")
                      + (" Keep it on its own side of the gap." if near_gap and ctx.isolation.status == "likely" else ""))
        shapes = poly_shapes(p.poly, p.layers[0], "problem")
        unfed = [] if cap else _only_kilohms(ctx, fp, p)
        if cap:
            title = f"Nearest {what} for {pin} is {d:.1f} mm away"
            text = (f"The closest capacitor on {ctx.name(p.net)} to {pin} is {cap.ref} ({cap.value}), {f'behind {through.ref} ({through.value}) on ' + ctx.name(cpad.net) + ', ' if through else 'behind a link or shunt on ' + ctx.name(cpad.net) + ', ' if cpad.net != p.net else ''}{d:.1f} mm away "
                    f"(warning above {DECAP_WARN_MM:.0f} mm, error above {DECAP_ERR_MM:.0f} mm). ")
            owner = next((o.ref for o in ctx.board.footprints if o.ref != fp.ref and is_ic(o)
                          and any(q.net == p.net and q.poly.distance(cpad.poly) < d for q in o.pads)), None)
            if owner:
                text += f"{cap.ref} sits closer to {owner}: leave it there. "
            shapes += poly_shapes(cpad.poly, cpad.layers[0], "context")
            shapes.append(Shape("line", None, [[r3(q) for q in p.center], [r3(q) for q in cpad.center]], "measure", 0.1, text=f"{d:.1f} mm"))
        elif unfed:
            # a supply pin by its name, and nothing on its net that could feed it: said as it is, not as a missing capacitor
            title = f"Nothing feeds {pin}"
            text = (f"{pin} is a supply pin by its name, and its net holds only {', '.join(f'{o.ref} ({o.value})' for o, _ in unfed[:4])}, which lead{'s' if len(unfed) == 1 else ''} to "
                    f"{', '.join(sorted({ctx.name(n) for _, to in unfed for n in to})[:4])}: to no supply. If this pin is a supply input, it is not connected to any supply, and the chip "
                    "runs on what leaks in through its other pins. If the chip makes this voltage itself, as a source for pull-ups, nothing is missing. Its data sheet says which. ")
            advice = f"Check {pin} in the data sheet. If it is an input, connect it to its supply, with a 100 nF capacitor within a few mm."
        else:
            title = f"{pin} has no {what} at all"
            text = f"No capacitor on the board joins {ctx.name(p.net)}, the supply of {pin}, to its ground. "
            if other:
                near = min(other, key=lambda c: p.poly.distance(c[1].poly))
                ends = sorted({ctx.name(q.net) for q in near[0].pads if q.net and q.net != p.net})
                text += f"The nearest one on that net, {near[0].ref} ({near[0].value}), {p.poly.distance(near[1].poly):.1f} mm away, leads to {ends[0]} instead. "
        if unsure:
            text += f"The board has no pin names: which of these pins is the supply, and which is only tied to {ctx.name(p.net)}, is not known. "
        whose = "The module switches inside; the changes in its input current" if module else "The changes in the converter's input current" if boost else "Fast changes in the chip's supply current"
        out.append(Finding(
            check="edge_decap", key=f"decap:{fp.ref}:{p.net}", title=title,
            explanation=text + ("" if unfed else "A linear regulator draws no switching current, but without a capacitor close by it can oscillate." if linear else
                                f"A capacitor close by is good practice, but little depends on it here: {quiet}." if quiet else
                                f"{whose} then {'run through the plane that the via at the pin reaches' if _into_plane(ctx, p) else 'run through long supply copper'}, over a larger area."),
            metric_name="pin to decoupling cap", metric_value=round(d, 1) if cap else 99.0, metric_unit="mm", threshold=DECAP_WARN_MM,
            severity=min(1.0, 0.3 + 0.7 * saturate(min(d, 99.0) - DECAP_WARN_MM, DECAP_ERR_MM - DECAP_WARN_MM)),
            confidence=UNFED_CONFIDENCE if unfed else LOCAL_SUPPLY_CONFIDENCE if cap and supply_by_its_pin(ctx.roles.get(p.net)) else 0.7, nets=[p.net], refs=[fp.ref] + ([cap.ref] if cap else []), layers=p.layers[:1],
            item_uuids=_uuids([p] + ([cpad] if cap else [])), shapes=shapes,
            fix=advice,
            fix_kind="flag" if unfed else "suggest", aggressor=0.5, subject=pin,
            extra={**({} if cap else {"not_measured": "nothing feeds this pin" if unfed else "no such capacitor on the board"}), **({"quiet": quiet} if quiet else {}), **({"unfed": True} if unfed else {})},
            assumptions=[f"{DECAP_WARN_MM:g} and {DECAP_ERR_MM:g} mm are project defaults, not cited limits", "capacitors of 1 nF and up, or of unreadable value, counted (own choice)"]
            + ([] if named else ["the board has no pin names, so any pin on a supply net counted as a supply pin"]),
        ))
    return out


# ---- 7. ground pads of cable connectors and TVS/ESD parts --------------------------------------

TVS_HINT = re.compile(r"TVS|ESD|PESD|SMAJ|SMBJ|SMF\d|USBLC|PRTR|TPD\d|ESDA|SP0\d|D_TVS", re.I)


def ground_holes(ctx: Context, net: str, layer: str):
    """Where ``net`` leaves ``layer`` for its other copper: the outlines of its vias, and of plated pads that really reach a
    pour of the net on another layer. A plated pad that meets only traces is no way into a plane. An array, kept for the next pad."""
    made = ctx.__dict__.setdefault("_ground_holes", {})
    if (net, layer) not in made:
        vias = ctx.vias_by_net.get(net, [])
        out = shapely.buffer(shapely.points(np.array([v.at for v in vias], dtype=float).reshape(-1, 2)), np.array([v.size / 2 for v in vias], dtype=float), quad_segs=16)
        pours = [g for l in ctx.board.copper_layers if l != layer and not (g := ctx.fill(l, frozenset({net}))).is_empty]
        pads = [p.poly for p in ctx.pads_by_net.get(net, []) if p.kind == "thru_hole" and any(g.distance(p.poly) <= 0.01 for g in pours)]
        made[net, layer] = np.concatenate([out, np.array(pads + [None], dtype=object)[:-1]])
    return made[net, layer]


def _across_two_supplies(ctx: Context, fp, pad) -> bool:
    """Does this clamp sit between two nets of which neither is the board's ground? Told by its ground: not the net most
    grounded pads use, and no copper of it on another layer, so a via would lead nowhere, or into another net's plane."""
    main = max(ctx.ground_nets, key=lambda n: (len(ctx.pads_by_net.get(n, [])), n), default=None)
    return len({p.net for p in fp.pads if p.net}) == 2 and pad.net != main and all(ctx.fill(l, frozenset({pad.net})).is_empty for l in ctx.board.copper_layers if l not in pad.layers)


GOOD_WAY_MM = 1.5  # own choice: a pad with a via of its ground this near, along the copper, is grounded well: another one gains too little
POUR_WAY_MM = 3.0  # own choice: a connector's ground pad whose pour leads to a via or a plated hole within this is grounded: one more via beside it changes little
CLAMP_WAY_MM = 2.0  # own choice: several vias count together for a clamp on a signal line only if one of them is this near
SHARED_WAY_MM = 3.0  # own choice: vias up to here share the current; taken in parallel they count as one via at 1 / (sum of 1 / way)
WAY_NECK_MM = 0.2  # own choice: narrower copper does not count as a way
# a soldering tab that only holds the housing, by the pad's number or pin name
_TAB = re.compile(r"^(?:MP|MNT|MOUNT\w*|MECH\w*|ANCHOR\w*|HOLD\w*|TAB)[-_]?\d*$", re.I)
_SHELL = re.compile(r"^(?:SH|SHLD|SHIELD\w*|SHELL\w*|SCREEN|CHASSIS|EARTH)[-_]?\d*$", re.I)
# connector families whose metal shell carries on the screen of the cable
_SCREENED = re.compile(r"(?<![A-Za-z])(?:RJ-?45|8P8C|Ethernet|HDMI|Display-?Port|DVI|VGA|D-?Sub|Mini-?DIN|FireWire|e?SATA|Q?SFP\+?|XLR|SMA|SMB|BNC|U\.?FL|Coax(?:ial)?)(?![a-z])", re.I)
# wire-to-board families: a plastic housing, whatever the symbol calls the tabs that solder it down
_NO_SHELL = re.compile(r"(?<![A-Za-z])(?:JST|Pico-?(?:Blade|Clasp|Lock|EZmate)|Micro-?Lock|Qwiic|STEMMA|Grove|DF13|S[HM]?\d{1,2}B-(?:PH|XH|ZH|EH|SRSS|GHS|SURS|PASS)|B[M]?\d{1,2}B-(?:PH|XH|ZH|EH|SRSS|GHS|SURS|PASS))(?![a-z])", re.I)
_TAB_NUMBER = re.compile(r"^(?:S|M|SH|MP|MNT)[-_]?\d*$", re.I)
SLOW_CAP_F = 2.2e-6  # own choice: from here on a capacitor on a signal line only smooths something slow; its own resistance and inductance hide its via's. 1 µF also stands at transformer centre taps


def _only_holds(con) -> set[str]:
    """The uuids of this connector's pads that only hold its housing: soldering tabs of a connector without a metal shell. The
    shell of a screened one takes the current of the cable's screen, whatever its pads are called."""
    says = [(p, {str(p.number or ""), pin_name(p)}) for p in con.pads]
    if _NO_SHELL.search(f"{con.value} {con.lib_id.replace('_', ' ')}") and not is_usb(con):
        return {p.uuid for p, ns in says if _TAB_NUMBER.match(str(p.number or "")) or any(_TAB.match(n) or _SHELL.match(n) for n in ns)}
    if is_usb(con) or any(_SHELL.match(n) for _, ns in says for n in ns) or _SCREENED.search(f"{con.value} {con.lib_id.replace('_', ' ')}"):
        return set()
    return {p.uuid for p, ns in says if any(_TAB.match(n) for n in ns)}


def copper_ways(ctx: Context, pad, holes, most: float, tracks=(), only_pour: bool = False) -> list[float]:
    """How far it is from the pad's edge to each via up to ``most`` away along the pad's own net on its own layer: pours, tracks and
    pads, round gaps and through spokes, nearest first, to about 0.1 mm. ``tracks`` are new ones of its net. ``only_pour``: no way along a
    track, whose inductance several vias would share."""
    step, layer, net = 0.1, pad.layers[0], pad.net
    near = holes[shapely.dwithin(holes, pad.poly, most)] if len(holes) else holes
    if not len(near):
        return []
    win = pad.poly.buffer(most + 0.5)
    slim = WAY_NECK_MM / 2 - 1e-3
    copper = [ctx.fill(layer, frozenset({net})).intersection(win).buffer(-slim, quad_segs=4).buffer(slim, quad_segs=4)]
    if not only_pour:
        copper += [t.line.buffer(t.width / 2) for t in ctx.tracks_by_net.get(net, []) if t.layer == layer and t.line.intersects(win)]
        copper += [q.poly for q in ctx.pads_by_net.get(net, []) if layer in q.layers and q.poly.intersects(win)]
    copper = unary_union([pad.poly, *tracks, *copper])
    copper = next((g for g in getattr(copper, "geoms", [copper]) if g.intersects(pad.poly)), pad.poly)  # the piece the pad lies on; the rest is never reached
    near = near[shapely.dwithin(near, copper, 0.01)]
    reach, at, out, left = pad.poly, 0.0, [], near
    while len(left) and at < most + 1e-9:
        shapely.prepare(reach)
        got = shapely.dwithin(reach, left, 0.01)
        out += [round(at, 1)] * int(got.sum())
        left = left[~got]
        at += step
        if not len(left):
            break
        grown = reach.buffer(step, quad_segs=8).intersection(copper)  # only what hangs together with the pad: no jump over a gap
        new = unary_union([g for g in getattr(grown, "geoms", [grown]) if g.geom_type == "Polygon" and g.intersects(reach)] or [reach])
        if new.area <= reach.area + 1e-6:
            break
        reach = new
    return out


def _slow_clamp(ctx: Context, fp) -> bool:
    """Does this clamp stand on a chip's side of large series resistors, at every line it guards? Then little current reaches it."""
    found = False
    for net in {p.net for p in fp.pads if p.net} - ctx.power_nets - ctx.ground_nets:
        others = {q.footprint: ctx.board.footprint(q.footprint) for q in ctx.pads_by_net.get(net, []) if q.footprint != fp.ref}
        if not others:
            continue  # a channel that is not used
        series = [q for q in others.values() if q is not None and part_kind(q) == "R" and (parse_ohms(q.value) or 0) >= SERIES_OHM
                  and len(ends := {p.net for p in q.pads if p.net} - {net}) == 1 and not ends & (ctx.power_nets | ctx.ground_nets)]
        rest = [q for q in others.values() if q not in series]
        if not series or any(q is None or is_connector(q) or part_kind(q) not in ("C", "R") and not is_ic(q) for q in rest):
            return False
        found = True
    return found


def _good_together(ways: list[float], limit: float) -> bool:
    """Are several vias together as good as one within the ``limit``? Not asked for the shell of a screened connector, which people
    touch and discharge into."""
    return bool(ways) and 1 / sum(1 / max(w, 0.1) for w in ways) <= limit + 1e-6


def _is_shell(pad) -> bool:
    return any(_SHELL.match(n) for n in (str(pad.number or ""), pin_name(pad)))


CABLE_CAP_MM = 5.0  # own choice: a capacitor to ground this close to a connector filters the line that leaves on it
CAP_VIA_MM = 2.0  # own choice: a filter capacitor's via is only mentioned from here on
# a contact for a signal that is only tied to ground, such as an unused channel or an ID pin: no current is shunted through it
_SIGNAL_PIN = re.compile(r"^(?:I/?O|CH|D[+-]|DP|DM|DN|USB_?D\S?|ID|CC|SBU|DET|CD|EN|NC|TX|RX|SDA|SCL)[+-]?\d*$", re.I)


def _cable_caps(ctx: Context, cables: list) -> dict[str, tuple]:
    """{ref: (capacitor, connector)}: capacitors from a line to ground, right at the connector the line leaves on."""
    out: dict[str, tuple] = {}
    for con in cables:
        for pad in con.pads:
            if not pad.net or pad.net in ctx.return_nets or pad.net.startswith("unconnected"):
                continue
            for p in ctx.pads_by_net.get(pad.net, []):
                fp = ctx.board.footprint(p.footprint)
                if fp is not None and fp.prefix == "C" and any(q.net in ctx.ground_nets for q in fp.pads) and pad.poly.distance(p.poly) <= CABLE_CAP_MM:
                    if pad.net not in ctx.power_nets and ((parse_farads(fp.value) or 0.0) >= SLOW_CAP_F * 0.99 or _sure_bulk(fp)):
                        continue
                    out.setdefault(fp.ref, (fp, con))
    return out


def _at_connector(ctx: Context, fp, cables: list) -> str:
    """The cable connector whose line this part guards, the nearest one of several; "" if none."""
    nets = {p.net for p in fp.pads if p.net} - ctx.ground_nets
    near = [(min(p.poly.distance(q.poly) for p in fp.pads for q in con.pads if q.net == p.net and p.net in nets), con.ref)
            for con in cables if con.ref != fp.ref and nets & {q.net for q in con.pads}]
    return min(near, default=(0.0, ""))[1]


def check_io_ground(ctx: Context) -> list[Finding]:
    from .fixes import IO_GND_VIA_MM

    out = []
    cables = cable_connectors(ctx)
    parts = {fp.ref: (fp, "cable connector") for fp in cables}
    for fp in ctx.board.footprints:
        if TVS_HINT.search(f"{fp.value} {getattr(fp, 'lib_id', '')}") and fp.ref[:1] in "DU" and not _slow_clamp(ctx, fp):
            parts.setdefault(fp.ref, (fp, "TVS/ESD part"))
    for ref, (fp, _) in _cable_caps(ctx, cables).items():
        parts.setdefault(ref, (fp, "filter capacitor"))
    leads = lambda p: any(not ctx.fill(l, frozenset({p.net})).is_empty for l in ctx.board.copper_layers if l not in p.layers)  # noqa: E731
    for ref, (fp, what) in parts.items():
        far, limit = [], CAP_VIA_MM if what == "filter capacitor" else IO_GND_VIA_MM
        holding = _only_holds(fp) if what == "cable connector" else set()
        # an ESD pulse on a signal line rises within a nanosecond, so every millimetre behind its clamp counts; on a supply the capacitors take the edge
        on_line = what == "TVS/ESD part" and any(p.net and p.net not in ctx.power_nets | ctx.ground_nets and not p.net.startswith("unconnected") for p in fp.pads)
        for p in fp.pads:
            if p.net not in ctx.ground_nets or p.kind != "smd" or what != "cable connector" and _across_two_supplies(ctx, fp, p):
                continue
            if p.uuid in holding or _SIGNAL_PIN.match(pin_name(p)):
                continue
            if what == "filter capacitor" and not leads(p):  # there is nothing nearer for a capacitor's current to reach
                ctx.not_checked.append({"check": "io_ground", "ref": ref, "reason": f"no other layer has a {ctx.name(p.net)} pour, so a ground via there would lead nowhere"})
                continue
            # pad edge to via edge, over every via and plated ground pad of the pad's net: the planner's measure
            d = min(shapely.distance(p.poly, ground_holes(ctx, p.net, p.layers[0])).tolist(), default=math.inf)
            if d > limit:
                holes = ground_holes(ctx, p.net, p.layers[0])
                if d <= GOOD_WAY_MM and copper_ways(ctx, p, holes, GOOD_WAY_MM):
                    continue
                shell = what == "cable connector" and _is_shell(p)
                if what == "cable connector" and not shell and d <= POUR_WAY_MM and copper_ways(ctx, p, holes, POUR_WAY_MM, only_pour=True):
                    continue
                # no way is shorter than the straight line, so most pads need no closer look
                if not (on_line and d > CLAMP_WAY_MM) and not shell and _good_together([w for w in shapely.distance(p.poly, holes).tolist() if w <= SHARED_WAY_MM], IO_GND_VIA_MM) \
                        and _good_together(ways := copper_ways(ctx, p, holes, SHARED_WAY_MM, only_pour=True), IO_GND_VIA_MM) and not (on_line and ways[0] > CLAMP_WAY_MM):
                    continue
                far.append((p, d))
        if not far:
            continue
        worst = max(d for _, d in far)
        shapes = []
        for p, d in far:
            shapes += poly_shapes(p.poly, p.layers[0], "problem")
            shapes.append(Shape("circle", None, [r3(q) for q in p.center], "fix", width=IO_GND_VIA_MM + 0.5))
        conf = ctx.net_conf(far[0][0].net) * (1.0 if ref in ctx.confirmed_refs or what != "cable connector" else 0.8)
        shown = min(worst, 99.0)
        bare = sorted({ctx.name(p.net) for p, d in far if not math.isfinite(d)})  # nets without any via: there is no distance
        out.append(
            Finding(
                check="io_ground",
                key=ref,
                title=(f"{ref} ({what}) ground pad{'s' if len(far) > 1 else ''} on {', '.join(bare)}, which has no ground via at all" if bare else
                       f"{ref} ({what}) ground pad{'s' if len(far) > 1 else ''} {shown:.1f} mm from a ground via"),
                explanation=(
                    (f"No via and no plated pad takes {', '.join(bare)} to another layer, so {ref}'s ground has no way into a plane and there is no distance to give. " if bare else
                     f"{len(far)} ground pad(s) of {ref} reach the ground plane only through {shown:.1f} mm or more of copper. ")
                    +
                    f"Whatever this {what} {'passes' if what == 'cable connector' else 'shunts'} to ground, such as ESD or cable common-mode current, takes that longer path and its inductance."
                ),
                metric_name="ground pad to nearest ground via",
                metric_value=round(shown, 2),
                metric_unit="mm",
                threshold=limit,
                severity=min(1.0, 0.3 + 0.7 * saturate(worst - IO_GND_VIA_MM, 3.0)),
                confidence=conf,
                refs=[ref],
                nets=sorted({p.net for p, _ in far}),
                layers=sorted({p.layers[0] for p, _ in far}),
                item_uuids=[p.uuid for p, _ in far],
                shapes=shapes,
                fix=(f"Put a ground via within {IO_GND_VIA_MM:g} mm of each ground pad." if any(leads(p) for p, _ in far) else
                     f"A via alone does not help: no other layer has a {', '.join(sorted({ctx.name(p.net) for p, _ in far}))} pour it could lead to. That ground needs an area of its own first."),
                fix_kind="suggest",
                aggressor=0.6,
                subject=ref,
                assumptions=[f"{limit:g} mm is a rule of thumb, not a cited limit", "TVS/ESD parts recognised by value or library name"],
                extra={**({"not_measured": f"no via on {', '.join(bare)}"} if bare else {}), "clamp": what == "TVS/ESD part",
                       "connector": ref if what == "cable connector" else _at_connector(ctx, fp, cables), "pads": [{"uuid": p.uuid, "at": [r3(q) for q in p.center], "layer": p.layers[0], "d": round(min(d, 99.0), 2)} for p, d in far]},
            )
        )
        _hold_guess(ctx, out[-1], [p.net for p, _ in far])
    return out


# ---- 8. ground pours on several layers, sparsely stitched -----------------------------------------


def check_stitching(ctx: Context) -> list[Finding]:
    from .fixes import STITCH_MAX_MM, stitch_grid

    out = []
    for net in sorted(ctx.ground_nets):
        ov, layers, pts, d = stitch_grid(ctx, net)
        if not len(pts):
            continue
        far = d > STITCH_MAX_MM
        if far.sum() < 10:  # 1 mm grid: under 10 mm² of poorly stitched ground is noise
            continue
        worst = float(min(d.max(), 99.0))
        joined = math.isfinite(d.max())
        shapes = poly_shapes(ov, None, "context")
        far_area = kept(ctx.board, ("badly stitched", net, STITCH_MAX_MM),
                        lambda: unary_union(shapely.buffer(shapely.points(pts[far]), 0.75, quad_segs=2)).buffer(-0.2).simplify(0.2))
        shapes += poly_shapes(far_area, None, "problem")
        out.append(
            Finding(
                check="stitching",
                key=net,
                title=f"{ctx.name(net)} pours overlap on {len(layers)} layers, " + (f"with {int(far.sum())} mm² more than {STITCH_MAX_MM:g} mm from a via" if joined else "with no via between them"),
                explanation=(
                    f"{ctx.name(net)} is poured on {', '.join(layers)}. Where these pours overlap, they act as one return plane only where vias tie them together. "
                    + (f"{int(far.sum())} mm² of the overlap is more than {STITCH_MAX_MM:g} mm from any {ctx.name(net)} via (up to {worst:.1f} mm), " if joined else
                       f"No {ctx.name(net)} via joins them anywhere, ")
                    +
                    "so the pours there can resonate and radiate on their own."
                ),
                metric_name="overlapping ground farthest from a via",
                metric_value=round(worst, 2),
                metric_unit="mm",
                threshold=STITCH_MAX_MM,
                severity=min(1.0, 0.2 + 0.6 * saturate(worst - STITCH_MAX_MM, 10.0) + 0.2 * saturate(far.sum(), 200)),
                confidence=ctx.net_conf(net),
                nets=[net],
                layers=layers,
                shapes=shapes,
                fix=f"Add {ctx.name(net)} stitching vias so no point of the overlap is more than {STITCH_MAX_MM:g} mm from one.",
                fix_kind="suggest",
                aggressor=0.4,
                subject=ctx.name(net),
                assumptions=[f"{STITCH_MAX_MM:g} mm is a rule of thumb, not a cited limit", "only pours over 20 mm² count"],
                extra={"net": net, "far_mm2": int(far.sum()), **({} if joined else {"not_measured": f"no via on {ctx.name(net)}"})},
            )
        )
        _hold_guess(ctx, out[-1], [net])
    return out


ALL_CHECKS = [barrier.check_isolation, check_return_gap, check_hot_loop, check_return_via, check_connector, check_switch_node, check_edge_decap, check_io_ground, check_stitching, check_via_current, check_open_net, check_spacing, check_labels]
