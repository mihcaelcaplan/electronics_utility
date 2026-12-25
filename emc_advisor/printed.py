"""What is printed beside the pins: does the board's own legend say the truth about its supplies?

Whoever wires a supply up by the legend destroys the board when two labels are swapped. No rule check sees that: the copper is right, and the
text is only a drawing. A label near a pin of another net proves nothing by itself, since labels stand wherever there is room for them. Two
labels that each stand at the *other* one's pin do: "+15V" beside the pin on -15V, and "-15V" beside the pin on +15V. Only that is reported."""

from __future__ import annotations

import math
import re

from shapely.geometry import Point

from .findings import Context, Finding, Shape, r3
from .roles import part_kind
from .sexpr import child, children, value

NEAR_MM = 4.0  # own choice: farther off, a label belongs to something else
CLEARLY_MM = 0.5  # own choice: by so much the wrong pin has to be nearer than the right one
SAME_ROW_MM = 30.0  # own choice: two pins farther apart than this are not read as a pair


def _shown(t: list) -> bool:
    """KiCad writes a bare ``hide`` or ``(hide yes)``, in the text or in its ``effects``, depending on the version."""
    return not any("hide" in [x for x in n if not isinstance(x, list)] or str(value(n, "hide", "no")) == "yes" for n in (t, child(t, "effects") or []))


def read(root: list) -> list[tuple[str, tuple[float, float], str]]:
    """(text, where, "F" or "B") of every text on the silkscreen, but for the references and values of the parts."""
    out = []

    def add(t: list, at: tuple[float, float]) -> None:
        layer = str(value(t, "layer", ""))
        if layer.endswith(".SilkS") and _shown(t):
            out.append((str(t[1] if t[0] == "gr_text" else t[2]), at, layer[0]))

    for t in children(root, "gr_text"):
        if a := child(t, "at"):
            add(t, (float(a[1]), float(a[2])))
    for f in children(root, "footprint"):
        if not (a := child(f, "at")):
            continue
        turn = math.radians(float(a[3])) if len(a) > 3 else 0.0
        for t in children(f, "fp_text"):
            if str(t[1]) == "user" and (b := child(t, "at")):
                x, y = float(b[1]), float(b[2])
                add(t, (float(a[1]) + x * math.cos(turn) + y * math.sin(turn), float(a[2]) - x * math.sin(turn) + y * math.cos(turn)))
    return out


def _plain(name: str) -> str:
    return re.sub(r"[^A-Z0-9+\-]", "", name.upper().rsplit("/", 1)[-1])


def swapped(ctx: Context) -> list[tuple]:
    """[(label, where, pad it stands at, the other label, where, pad)]: pairs of supply labels that stand at each other's pins."""
    supplies = {_plain(n): n for n in ctx.power_nets | ctx.ground_nets if n}
    parts = [f for f in ctx.board.footprints if part_kind(f) not in ("R", "C", "L", "FB", "D", "Q")]
    said = []
    for text, at, side in ctx.board.printed:
        if not (mine := supplies.get(_plain(text))):
            continue
        near = sorted(((p.poly.distance(Point(at)), i, p, f) for i, (f, p) in enumerate((f, p) for f in parts for p in f.pads if p.net and (p.kind == "thru_hole" or f.side == side))), key=lambda r: r[:2])[:12]
        if near and near[0][0] <= NEAR_MM and (net := near[0][2].net) != mine and net in supplies.values() and all(d > near[0][0] + CLEARLY_MM for d, _, p, _ in near if p.net == mine):
            said.append((text, at, near[0][2], near[0][3], mine))
    out = []
    for i, (t, at, p, f, mine) in enumerate(said):
        for u, bt, q, g, other in said[i + 1:]:
            if p.net == other and q.net == mine and p is not q and f.lib_id == g.lib_id and math.dist(p.center, q.center) <= SAME_ROW_MM:
                out.append((t.strip(), at, p, u.strip(), bt, q))
    return out


def check_labels(ctx: Context) -> list[Finding]:
    """Supply labels on the silkscreen that stand at each other's pins."""
    out = []
    for t, at, p, u, bt, q in swapped(ctx):
        out.append(Finding(
            check="labels", key="swap:" + ":".join(sorted((t, u))), title=f"The labels {t} and {u} are printed at each other's pins",
            explanation=(f"The board says \"{t}\" at ({at[0]:.1f}, {at[1]:.1f}), beside a pin that is on {ctx.name(p.net)}, and \"{u}\" at ({bt[0]:.1f}, {bt[1]:.1f}), beside a pin that is on {ctx.name(q.net)}. "
                         "Whoever connects or measures the supplies by the legend gets them the wrong way round."),
            metric_name="labels at the wrong pin", metric_value=2.0, metric_unit="", threshold=0.0, severity=1.0, confidence=0.85, nets=[p.net, q.net], refs=list(dict.fromkeys(x.footprint for x in (p, q) if x.footprint)),
            shapes=[Shape("circle", None, [r3(c) for c in x.center], "problem", width=r3(max(0.8, math.sqrt(x.poly.area / math.pi))), text=ctx.name(x.net)) for x in (p, q)],
            fix="Swap the two texts on the silkscreen, or the two pins if the legend is what you want.", aggressor=1.0, subject=f"{t} / {u}"))
    return out
