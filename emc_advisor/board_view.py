"""Serialise board geometry for the web renderer (compact JSON, mm, 3 decimals)."""

from __future__ import annotations

from shapely.geometry import Polygon

from .board import Board, via_layers


def _r(v: float) -> float:
    return round(v, 3)


def _ring(coords) -> list[float]:
    out: list[float] = []
    for x, y in coords:
        out.append(_r(x))
        out.append(_r(y))
    return out


def _poly(p: Polygon) -> list[list[float]]:
    return [_ring(p.exterior.coords)] + [_ring(h.coords) for h in p.interiors]


def board_geometry(board: Board) -> dict:
    nets = sorted({n for n in board.nets})
    net_ix = {n: i for i, n in enumerate(nets)}
    layers: dict[str, dict] = {l: {"tracks": [], "pads": [], "zones": []} for l in board.copper_layers}

    for t in board.tracks:
        layers[t.layer]["tracks"].append({"p": _ring(t.pts), "w": _r(t.width), "n": net_ix.get(t.net, -1), "u": t.uuid})
    for fp in board.footprints:
        for p in fp.pads:
            entry = {"poly": _poly(p.poly) if isinstance(p.poly, Polygon) else [], "n": net_ix.get(p.net, -1), "u": p.uuid, "r": fp.ref}
            if not entry["poly"]:
                geoms = getattr(p.poly, "geoms", [])
                entry["poly"] = _poly(max(geoms, key=lambda g: g.area)) if geoms else []
            for l in p.layers:
                layers[l]["pads"].append(entry)
    for p in board.loose:
        for l in p.layers:
            layers[l]["pads"].append({"poly": _poly(p.poly), "n": -1, "u": p.uuid, "r": p.footprint})
    for z in board.zones:
        if z.keepout:
            continue
        for l, polys in z.fills.items():
            if l in layers:
                for p in polys:
                    layers[l]["zones"].append({"poly": _poly(p), "n": net_ix.get(z.net, -1)})

    vias = [
        {"at": [_r(v.at[0]), _r(v.at[1])], "d": _r(v.size), "h": _r(v.drill), "n": net_ix.get(v.net, -1), "u": v.uuid, "l": via_layers(board, v)}
        for v in board.vias
    ]
    holes = [
        {"at": [_r(p.at[0]), _r(p.at[1])], "h": _r(p.drill)} for p in board.pads if p.kind == "thru_hole" and p.drill
    ]
    footprints = [
        {"ref": fp.ref, "value": fp.value, "side": fp.side, "bbox": [_r(v) for v in fp.bbox] if fp.bbox else None, "at": [_r(fp.at[0]), _r(fp.at[1])]}
        for fp in board.footprints
    ]
    outline = _poly(board.outline) if board.outline is not None else None
    bounds = board.outline.bounds if board.outline is not None else None
    return {
        "nets": nets,
        "copper_layers": board.copper_layers,
        "layers": layers,
        "vias": vias,
        "holes": holes,
        "footprints": footprints,
        "outline": outline,
        "bounds": [_r(b) for b in bounds] if bounds else None,
    }
