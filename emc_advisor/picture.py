"""One copper layer of a piece of the board as a small picture, for the reviewer."""

from __future__ import annotations

import io
from collections import Counter

from shapely.geometry import Point, box

from .board import Board, via_layers
from .quoting import q, ref

SIDE = 900  # pixels of the longer side
COLOURS = ["#e6554d", "#4d8fe6", "#e6b04d", "#a86be0", "#45b8ac", "#e07bb5", "#9bbf3b", "#c98a5a"]
GROUND, REST = "#2f6b3f", "#6d7681"


def draw(board: Board, area: tuple[float, float, float, float], layer: str) -> tuple[bytes, str]:
    """(PNG, what the colours mean)."""
    from PIL import Image, ImageDraw

    if layer not in board.copper_layers:
        raise ValueError(f"{q(layer)} is not a copper layer; there are {', '.join(map(ref, board.copper_layers))}")
    x0, y0, x1, y1 = area
    if not (1 <= x1 - x0 <= 400 and 1 <= y1 - y0 <= 400):
        raise ValueError("the rectangle has to be 1 to 400 mm on each side")
    k = SIDE / max(x1 - x0, y1 - y0)
    img = Image.new("RGB", (round((x1 - x0) * k), round((y1 - y0) * k)), "#0b0e12")
    pen, window = ImageDraw.Draw(img), box(*area)
    shapes = [(z.net, f) for z in board.zones if not z.keepout for f in z.fills.get(layer, ()) if f.intersects(window)]
    shapes += [(t.net, t.line.buffer(t.width / 2, quad_segs=4)) for t in board.tracks if t.layer == layer and t.line.distance(window) < 5]
    pads = [p for fp in board.footprints for p in fp.pads if layer in p.layers and p.poly.intersects(window)]
    shapes += [(p.net, p.poly) for p in pads]
    size: Counter = Counter()
    for n, s in shapes:
        size[n] += s.intersection(window).area
    ground = {n for n in size if n and n.rstrip("0123456789").split("/")[-1].upper() in ("GND", "PGND", "AGND", "DGND", "VSS", "GNDREF")}
    named = [n for n, _ in size.most_common() if n and n not in ground][: len(COLOURS)]
    colour = {n: c for n, c in zip(named, COLOURS)} | {n: GROUND for n in ground}
    at = lambda c: [((x - x0) * k, (y - y0) * k) for x, y in c]  # noqa: E731
    for n, s in shapes:
        for g in getattr(s, "geoms", [s]):
            if g.geom_type != "Polygon" or g.is_empty:
                continue
            if not g.interiors:
                pen.polygon(at(g.exterior.coords), fill=colour.get(n, REST))
                continue
            mask = Image.new("1", img.size)  # a fill with holes must not cover what lies in them
            hole = ImageDraw.Draw(mask)
            hole.polygon(at(g.exterior.coords), fill=1)
            for r in g.interiors:
                hole.polygon(at(r.coords), fill=0)
            img.paste(colour.get(n, REST), (0, 0, *img.size), mask)
    for v in board.vias:
        if layer in via_layers(board, v) and Point(v.at).within(window):
            (x, y), r = at([v.at])[0], v.size / 2 * k
            pen.ellipse((x - r, y - r, x + r, y + r), outline="#ffffff", width=2)
    for r in dict.fromkeys(p.footprint for p in pads):
        mine = [p.center for p in pads if p.footprint == r]
        x, y = at([(sum(c[0] for c in mine) / len(mine), sum(c[1] for c in mine) / len(mine))])[0]
        pen.text((x, y), r[:12], fill="#ffffff", anchor="mm", stroke_width=2, stroke_fill="#000000", font_size=15)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    words = dict(zip(COLOURS, ("red", "blue", "amber", "violet", "teal", "pink", "lime", "brown")))
    return out.getvalue(), f"{ref(layer)}, {x1 - x0:g} x {y1 - y0:g} mm. Green: ground. " + ", ".join(f"{words[c]}: {q(n)}" for n, c in colour.items() if c != GROUND) + ". Grey: other nets. White rings: vias."
