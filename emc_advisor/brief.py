"""The board in about two pages, for a reviewer who has never seen it: what is on it, where the current switches, what the rails have, what is
not joined, and what the static checks found. Everything is worked out here; nothing in it is an opinion except the roles, which are marked."""

from __future__ import annotations

from collections import defaultdict

from shapely.geometry import Point

from .analysis import build_context, load_setup
from .board import load_board, not_fitted
from .explore import Explorer, islands, some
from .items import Reader
from .orient import board_map
from .quoting import prose, q, ref

MAX_RAILS, MAX_POWER_PARTS, MAX_NOTES = 24, 36, 24


def explorer(path, result: dict) -> Explorer:
    """The board of ``result`` again, for this reviewer alone. ValueError if the file has been saved since."""
    from .analysis import file_fingerprint

    data = path.read_bytes()
    if file_fingerprint(path, data)["sha1"] != result["board"]["fingerprint"]["sha1"]:
        raise ValueError("the board was saved again since it was analysed")
    ctx = build_context(load_board(path, data), load_setup(path))[0]
    pro = path.with_suffix(".kicad_pro")
    return Explorer(ctx, Reader().read(data, pro.read_bytes() if pro.exists() else None), result)


def power_parts(ex: Explorer) -> list[str]:
    """Transistors, inductors, diodes, transformers: what a power stage is made of, with the net on each pin."""
    out = []
    for fp in sorted(ex.board.footprints, key=lambda f: ({"Q": 0, "L": 1, "T": 1, "D": 2}.get(ex.kind(f), 9), f.ref)):
        if ex.kind(fp) not in ("Q", "L", "T", "D") or len({p.net for p in fp.pads if p.net}) < 2 or "LED" in f"{fp.value} {fp.lib_id}".upper():
            continue
        by = defaultdict(list)
        for p in fp.pads:
            by[p.net].append(p.pinfunction if p.pinfunction and p.pinfunction != p.number else p.number)
        pins = " ".join(f"{prose('/'.join(sorted(set(v))), limit=14)}:{q(n) if n else 'none'}" for n, v in by.items())
        out.append(f"  {ref(fp.ref)} {q(fp.value)} {fp.at[0]:.0f},{fp.at[1]:.0f}{' NOT FITTED' * not_fitted(fp)} {pins}")
    return out


def rails(ex: Explorer) -> list[str]:
    """Supplies and switching nets, the ones with transistors, coils and converters first."""
    def weight(n: str) -> tuple:
        kinds = [ex.kind(ex.parts[p.footprint]) for p in ex.facts.pads[n] if p.footprint in ex.parts]
        return -sum(k in ("Q", "L", "T") for k in kinds), -len(kinds)

    nets = [n for n, r in ex.ctx.roles.items() if r.role in ("power", "switch_node") and len(ex.facts.pads[n]) > 1]
    nets += [n for n in ex.facts.pads if n and n not in nets and n not in ex.grounds() and weight(n)[0] <= -2]
    out = []
    for n in sorted(nets, key=weight):
        caps = ex.caps(n)
        users = [p.footprint for p in ex.facts.pads[n] if p.footprint in ex.parts and ex.kind(ex.parts[p.footprint]) not in ("C", "R")]
        what = "switches; " if ex.ctx.role(n) == "switch_node" else ("caps " + some([f"{ref(c['fp'].ref)} {q(c['fp'].value)}{' ' + c['via'] if c['via'] else ''}" for c in caps], 5) if caps else "NO CAPS to ground") + "; "
        out.append(f"  {q(n)}: {what}{ex.widths(n)}; at {some(map(ref, dict.fromkeys(users)), 7) or 'no active part'}")
    return out


def whole(ex: Explorer) -> list[str]:
    """Is the board finished? What is not routed, not joined or lies outside."""
    out, bare, split = [], [], []
    for n, pads in ex.facts.pads.items():
        if not n or len(pads) < 2 or n.startswith("unconnected-"):
            continue
        if not ex.facts.tracks[n] and not any(ex.facts._fills(n, l) for l in ex.board.copper_layers):
            if islands(ex, n) > 1:
                bare.append(n)
        elif (k := islands(ex, n)) > 1:
            split.append((n, k))
    total = sum(1 for n, p in ex.facts.pads.items() if n and len(p) > 1 and not n.startswith("unconnected-"))
    if bare:
        out.append(f"{len(bare)} of {total} nets have NO copper at all: {some(map(q, bare), 10)}")
    if split:
        out.append(f"{len(split)} nets are in pieces that no copper joins: {some([f'{q(n)} ({k} pieces)' for n, k in sorted(split, key=lambda x: -len(ex.facts.pads[x[0]]))], 10)}")
    if ex.board.outline is not None:
        edge = ex.board.outline.buffer(1)
        if away := [fp.ref for fp in ex.board.footprints if fp.pads and not edge.contains(Point(fp.at))]:
            out.append(f"{len(away)} parts lie outside the outline: {some(map(ref, away), 10)}")
    return out or ["every net with two pads or more is joined, and all parts are inside the outline"]


def static_findings(ex: Explorer) -> list[str]:
    names = [n for n in ex.board.nets if n]
    main = [f for f in ex.result["findings"] if f.get("list") == "main" and not f.get("merged_into")]
    notes = [f for f in ex.result["findings"] if f.get("list") != "main" and not f.get("merged_into")]
    row = lambda f: f"  f:{f['id']} [{f['check']}] {prose(f['title'], names, 150)}" + (" (has a drawn fix)" if f.get("preview") else "")  # noqa: E731
    return [*map(row, main), *([f"  notes, which it ranks low ({len(notes)}):"] if notes else []), *map(row, notes[:MAX_NOTES]), *([f"  +{len(notes) - MAX_NOTES} more"] if len(notes) > MAX_NOTES else [])]


def main_ids(result: dict) -> list[str]:
    return [f["id"] for f in result["findings"] if f.get("list") == "main" and not f.get("merged_into")]


def brief(ex: Explorer) -> str:
    names = [n for n in ex.board.nets if n]
    parts, nets = power_parts(ex), rails(ex)
    out = [*board_map(ex.board, ex.result, ex.facts.loops, ex.items),
           "", "IS IT FINISHED:", *(f"  {x}" for x in whole(ex)),
           "", f"POWER PARTS ({len(parts)}): ref, value, place, pin:net", *parts[:MAX_POWER_PARTS], *([f"  +{len(parts) - MAX_POWER_PARTS} more"] if len(parts) > MAX_POWER_PARTS else []),
           "", f"SUPPLIES AND SWITCHING NETS ({len(nets)}): capacitors to ground, copper, active parts", *nets[:MAX_RAILS], *([f"  +{len(nets) - MAX_RAILS} more: use rail:"] if len(nets) > MAX_RAILS else []),
           "", "SWITCHING LOOPS THE STATIC CHECK GUESSED (often the wrong path):"]
    ls = sorted(ex.facts.loops["loops"], key=lambda l: -(l["measured"].get("length") or 0))
    out += [f"  {ref(l['owner'])} {l['kind']}: " + (" > ".join(f"{s['ref']}.{s.get('pin', '')}" for s in l.get("steps") or []) or "no path") + (f", {l['measured']['length']:.0f} mm round" if l["measured"].get("length") else "") for l in ls[:10]] or ["  none"]
    out += ["", "FINDINGS OF THE STATIC CHECKS (true measurements, poor judgement of what matters):", *(static_findings(ex) or ["  none"])]
    if ws := [w for w in ex.result["warnings"] if w["severity"] in ("error", "warning")]:
        out += ["", "WARNINGS:", *(f"  {prose(w['message'], names, 260)}" for w in ws[:6])]
    return "\n".join(out)
