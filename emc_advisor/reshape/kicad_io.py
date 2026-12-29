"""Zone outlines in a ``.kicad_pcb``, with their arcs: read them, and write one back without touching anything else.

``board.py`` turns every arc of an outline into short straight pieces, which is right for measuring copper and useless for changing
the outline. Here an outline is what the file says: straight pieces and three-point arcs, KiCad's only two (``(xy x y)`` and
``(arc (start ..) (mid ..) (end ..))`` inside ``(polygon (pts ..))``). KiCad reads arcs in zone outlines since version 6, the oldest
format the advisor opens, so nothing has to be written flattened.

A zone may have several ``(polygon ..)`` blocks. ``index`` counts them in the order of the file.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from ..board import arc_points
from ..sexpr import child, children, parse, value, xy
from ..writer import WriteRefused, _n, zone_block
from .types import Outline, Piece, Pt

SAME_MM = 1e-6  # KiCad keeps whole nanometres: two points nearer than this are one
_STEP = re.compile(r'"(?:[^"\\]|\\.)*"|\(\s*([^\s()"]*)|\)', re.S)


@dataclass(frozen=True)
class FileZone:
    """A zone as the file describes it. ``why_not``: why its outline is not to be reshaped, or empty."""

    uuid: str
    net: str
    layers: tuple[str, ...]
    outlines: tuple[Outline, ...] = field(default=())
    why_not: str = ""


# ---- reading --------------------------------------------------------------------------------------


def _same(a: Pt, b: Pt) -> bool:
    return abs(a[0] - b[0]) < SAME_MM and abs(a[1] - b[1]) < SAME_MM


def nm(p: Pt) -> Pt:
    """The point as the file can hold it."""
    return float(_n(p[0])), float(_n(p[1]))


def _halves(p: Piece) -> list[Piece]:
    """KiCad may write a full circle as one arc that ends where it starts, with ``mid`` on the far side. As two halves it is an arc like any."""
    if not p.mid or not _same(p.start, p.end) or _same(p.start, p.mid):
        return [p]
    (x, y), (u, v) = p.start, p.mid
    cx, cy, dx, dy = (x + u) / 2, (y + v) / 2, (u - x) / 2, (v - y) / 2
    return [Piece(p.start, p.mid, nm((cx + dy, cy - dx))), Piece(p.mid, p.end, nm((cx - dy, cy + dx)))]


def _outline(polygon: list) -> Outline:
    """What KiCad draws for this ``(polygon (pts ..))``: neighbours in the list that do not touch are joined by a straight piece."""
    steps: list[tuple[Pt, Piece | None]] = []  # where each entry of the list begins, and its arc
    for e in child(polygon, "pts") or ():
        if type(e) is not list:
            continue
        if e[0] == "xy":
            steps.append((xy(e), None))
        elif e[0] == "arc":
            s, m, t = xy(child(e, "start")), xy(child(e, "mid")), xy(child(e, "end"))
            if s and m and t:
                steps.append((s, Piece(s, t, m)))
    out: list[Piece] = []
    for i, (at, arc) in enumerate(steps):
        if arc:
            out += _halves(arc)
        here, there = arc.end if arc else at, steps[(i + 1) % len(steps)][0]
        if not _same(here, there):
            out.append(Piece(here, there))
    return Outline(tuple(out))


def _net(z: list, names: dict[str, str]) -> str:
    if n := value(z, "net_name", ""):
        return str(n)
    n = str(value(z, "net", "") or "")
    return names.get(n, "" if n.isdigit() else n)  # KiCad 10 writes the name itself


def _why_not(z: list, part: str) -> str:
    if part:
        return f"it belongs to the footprint of {part}; change it in the footprint editor"
    if child(z, "keepout") is not None:
        return "it is a rule area, not copper: a new outline would change what is allowed where"
    if child(child(z, "attr") or [], "teardrop") is not None:
        return "it is a teardrop: KiCad draws it again by itself"
    if value(z, "locked") == "yes" or "locked" in z[1:]:
        return "it is locked in KiCad"
    on = [str(l) for l in (child(z, "layers") or child(z, "layer") or [])[1:]]
    if not any(l.endswith(".Cu") for l in on):
        return f"it is not on a copper layer but on {', '.join(on) or 'none'}"
    return "" if child(z, "polygon") is not None else "it has no outline in the board file"


def read_zones(text: str) -> list[FileZone]:
    """Every zone of the board in the order of the file, those inside footprints last."""
    root = parse(text)
    names = {str(n[1]): str(n[2]) for n in children(root, "net") if len(n) > 2}
    found = [(z, "") for z in children(root, "zone")]
    for f in children(root, "footprint"):
        ref = next((str(p[2]) for p in children(f, "property") if len(p) > 2 and p[1] == "Reference"), "") or \
            next((str(t[2]) for t in children(f, "fp_text") if len(t) > 2 and t[1] == "reference"), "") or "a part"
        found += [(z, ref) for z in children(f, "zone")]
    out = []
    for z, part in found:
        on = child(z, "layers") or child(z, "layer") or []
        out.append(FileZone(str(value(z, "uuid") or value(z, "tstamp") or ""), _net(z, names), tuple(str(l) for l in on[1:]),
                            tuple(_outline(p) for p in children(z, "polygon")), _why_not(z, part)))
    return out


def same_curve(a: Outline, b: Outline) -> bool:
    """The same pieces in the same order, wherever the outline begins and whichever way round it is drawn."""
    def key(o: Outline) -> list:
        return [(p.start, p.mid, p.end) for p in o.pieces]

    if len(a.pieces) != len(b.pieces):
        return False
    one, back = key(a), [(e, m, s) for s, m, e in reversed(key(a))]
    two = key(b)
    return not two or any(k[i:] + k[:i] == two for k in (one, back) for i in range(len(k)) if k[i] == two[0])


def points(outline: Outline) -> list[Pt]:
    """The outline as a closed ring of points, its arcs in short pieces as everywhere in the advisor."""
    out: list[Pt] = []
    for p in outline.pieces:
        out += arc_points(p.start, p.mid, p.end)[:-1] if p.mid else [p.start]
    return [*out, out[0]] if out else []


# ---- writing --------------------------------------------------------------------------------------


def _inner(text: str, start: int, end: int, head: str) -> list[tuple[int, int]]:
    """(start, end) of every list called ``head`` directly inside the one at ``start``. Names in quotes may hold brackets."""
    depth, open_at, got = 0, -1, []
    for m in _STEP.finditer(text, start, end):
        if m[0] == ")":
            if depth == 2 and open_at >= 0:
                got.append((open_at, m.end()))
                open_at = -1
            depth -= 1
            if depth == 0:
                break
        elif m[0][0] == "(":
            depth += 1
            if depth == 2 and m[1] == head:
                open_at = m.start()
    return got


def _bends(p: Piece) -> bool:
    """False for an arc whose three points lie on one line, or two of them on each other: KiCad has no such arc."""
    if p.mid is None or _same(p.start, p.mid) or _same(p.mid, p.end) or _same(p.start, p.end):
        return False
    (ax, ay), (bx, by), (cx, cy) = p.start, p.mid, p.end
    return abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) > SAME_MM * math.dist(p.start, p.end)


def as_written(outline: Outline) -> Outline:
    """The outline as a file holds it, the same curve: in whole nanometres, without pieces of no length, with flat arcs as the straight
    pieces they are. An arc that ends where the outline starts comes first: KiCad puts it there when it saves, and a roll back compares
    the points in their order."""
    ps = outline.pieces
    if not ps:
        raise WriteRefused("the new outline is empty")
    for a, b in zip(ps, (*ps[1:], ps[0])):
        if math.dist(a.end, b.start) > 1e-5:
            raise WriteRefused("the new outline is not closed")
    if not all(math.isfinite(c) for p in ps for q in (p.start, p.end, p.mid or p.end) for c in q):
        raise WriteRefused("the new outline has a point that is no number")
    out = []
    for p, after in zip(ps, (*ps[1:], ps[0])):
        for q in _halves(Piece(nm(p.start), nm(after.start), nm(p.mid) if p.mid else None)):
            if q.mid and not _bends(q):
                q = Piece(q.start, q.end)
            if not _same(q.start, q.end):
                out.append(q)
    if len(out) < 2 or len(out) == 2 and not any(p.mid for p in out):
        raise WriteRefused("the new outline encloses nothing")
    if out[-1].mid and not out[0].mid:
        out = [out[-1], *out[:-1]]
    return Outline(tuple(out))


def _pts(outline: Outline, ind: str) -> str:
    """``(pts ..)`` as KiCad lays it out. A straight piece needs its start only, and not even that after an arc."""
    lines: list[str] = []
    row: list[str] = []

    def flush() -> None:
        if row:
            lines.append(f"{ind}\t{' '.join(row)}")
            row.clear()

    at = lambda k, p: f"({k} {_n(p[0])} {_n(p[1])})"  # noqa: E731
    before = outline.pieces[-1]
    for p in outline.pieces:
        if p.mid:
            flush()
            lines += [f"{ind}\t(arc", f"{ind}\t\t{at('start', p.start)}", f"{ind}\t\t{at('mid', p.mid)}", f"{ind}\t\t{at('end', p.end)}", f"{ind}\t)"]
        elif before.mid is None:
            row.append(at("xy", p.start))
            if len(row) == 4:
                flush()
        before = p
    flush()
    return "(pts\n" + "\n".join(lines) + f"\n{ind})"


def write_outline(text: str, zone_uuid: str, index: int, outline: Outline) -> str:
    """The board with this one outline replaced. Not a byte outside its ``(pts ..)`` changes; the fill is as old as before."""
    a, b = zone_block(text, zone_uuid)
    a = text.index("(", a)
    z = parse(text[a:b])
    if z[0] != "zone" or str(value(z, "uuid") or value(z, "tstamp") or "") != zone_uuid:
        raise WriteRefused(f"zone {zone_uuid[:8]} could not be found for sure; nothing was written")
    if len(re.findall(r'\((?:uuid|tstamp) "?' + re.escape(zone_uuid) + r'"?\)', text)) > 1:
        raise WriteRefused(f"two items on the board have the id {zone_uuid[:8]}; save the board in KiCad first")
    polygons = _inner(text, a, b, "polygon")
    if not 0 <= index < len(polygons):
        raise WriteRefused(f"zone {zone_uuid[:8]} has no outline number {index + 1}")
    new = as_written(outline)
    if same_curve(new, _outline(list(children(z, "polygon"))[index])):
        return text
    [(c, d)] = _inner(text, *polygons[index], "pts")
    ind = re.search(r"[ \t]*$", text[:c])[0]
    return text[:c] + _pts(new, ind) + text[d:]
