"""Fast lines whose nearest plane is a split supply layer: said once for the layer, not once per line.

On a common four-layer stack (signals, ground, supplies, signals) the lines on the bottom have the supply layer next to
them. That layer is cut into islands, and a line that runs from one island to the next leaves its return current behind: it has to
find a capacitor. The slit itself is only a few tenths of a millimetre wide, so measured as a gap it looks harmless,
and on their own these lines end in the notes. The fault is the stack and the way the bus is laid across it.
Graders of the blind rounds named this on several boards as a real problem that no finding covered.

``split`` counts, for one signal layer, the lines that
* may well be fast (``line_speed.modest_reason`` and ``line_weight.slow_reason`` say nothing against it),
* change from one supply net to another (or to ground) along that layer, for at least ``RUN_MM`` over each,
* with nothing that bridges the two near the place.
A clock or a fast USB pair among them, or ``LINES`` of them, make one finding. It takes the gap findings of those lines in.
"""

from __future__ import annotations

from . import line_speed, line_weight
from .findings import Context, Finding, Shape, line_shapes, r3, saturate

KEY = "#split:"
LINES = 3  # own choice: one data line over a slit is a note, a bus is a way of laying out the board
RUN_MM = 3.0  # own choice: a line that only clips the edge of an island is not laid across the split


def _some(names: list[str], n: int = 4) -> str:
    names = list(dict.fromkeys(names))
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


def split(ctx: Context, findings: list[Finding]) -> list[Finding]:
    """One finding per signal layer whose fast lines are laid across a split supply layer."""
    layers: dict[str, list[Finding]] = {}
    for f in findings:
        c = f.extra.get("reference_change") if f.check == "return_gap" and f.nets and f.key == f.nets[0] else None
        if not c or not c.get("layer") or c.get("grounds") or c.get("bridged_by") or c.get("shorter_mm", 0.0) < RUN_MM:
            continue
        if f.extra.get("returns_in") or ctx.role(f.nets[0]) not in ("fast_digital", "clock"):
            continue
        if line_weight.slow_reason(ctx, f.nets[0]) or line_speed.modest_reason(ctx, f.nets[0]):
            continue
        layers.setdefault(c["layer"], []).append(f)
    out = []
    for layer, fs in layers.items():
        alone = [f for f in fs if ctx.role(f.nets[0]) == "clock" or line_speed.quick_usb(ctx, f.nets[0])]
        if not alone and len(fs) < LINES:
            continue
        fs.sort(key=lambda f: (ctx.role(f.nets[0]) != "clock", -f.extra["reference_change"]["shorter_mm"], f.key))
        planes = ctx.reference_planes(layer)
        if len(planes) != 1 or not ctx.planes.get(planes[0]) or not ctx.planes[planes[0]].is_plane:
            continue  # copper on two sides, or a few pours: no one layer that could be called split
        ref = planes[0]
        names = [ctx.name(f.nets[0]) for f in fs]
        changes = _some(list(dict.fromkeys(" and ".join(sorted((c["from"], c["to"]))) for f in fs for c in [f.extra["reference_change"]])), 3)
        height = ctx.stackup.gaps.get(layer, {}).get(planes[0]) if planes and not ctx.stackup.assumed else None
        shapes = []
        for f in fs:
            for t in ctx.tracks_by_net.get(f.nets[0], []):
                shapes += line_shapes(t.line, t.layer, "context", t.width)
            shapes.append(Shape("circle", None, [r3(x) for x in f.extra["reference_change"]["at"]], "problem", width=0.8))
        total = sum(f.extra["reference_change"]["shorter_mm"] for f in fs)
        out.append(Finding(
            check="return_gap", key=KEY + layer,
            title=f"{len(fs)} fast line{'s' if len(fs) > 1 else ''} on {layer} run{'' if len(fs) > 1 else 's'} across the split supply layer {ref}: {_some(names)}",
            explanation=(f"The plane next to {layer} is {ref}{f', {height:.2f} mm away' if height else ''}, and it is divided between supplies. {_some(names, 6)} "
                         f"run{'s' if len(fs) == 1 else ''} from one of its areas over another ({changes}). The return current in the plane cannot follow across the split. It has to find a capacitor that joins the two, "
                         "and nothing near the crossings does. The split itself is narrow, so the length without copper says little here; "
                         "what counts is that the line and its return part."),
            metric_name="lines across the split", metric_value=float(len(fs)), metric_unit="", threshold=0.0,
            severity=saturate(total, 20.0), confidence=max(ctx.net_conf(f.nets[0]) for f in fs), nets=[f.nets[0] for f in fs], layers=[layer, *planes],
            item_uuids=[t.uuid for f in fs for t in ctx.tracks_by_net.get(f.nets[0], []) if t.layer == layer and t.uuid], shapes=shapes,
            fix=(f"Keep each of these lines over one area of {ref}: move the split, or the bus. Where that cannot be done, move them to a layer next to ground, "
                 "or place a capacitor from each of the two supplies to ground beside the place where the bus crosses. "
                 f"On the next revision, a whole ground plane next to {layer} cures all of it."),
            aggressor=max(ctx.aggressor(f.nets[0]) for f in fs), subject=layer,
            assumptions=[f"counted: lines that run at least {RUN_MM:g} mm over each of two supplies on {ref} and are not known to be slow; one clock, one fast USB pair or {LINES} lines make a finding (own choices)"]
            + (["the heights in the stack are not known"] if ctx.stackup.assumed else []),
            extra={"covers": sorted(f.key for f in fs)}))
    return out
