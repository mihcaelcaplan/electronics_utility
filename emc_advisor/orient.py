"""What an agent needs once, before it can place an edit: what is loaded, and a short map of the board.
Only facts the advisor has; what it guessed is marked so. Names go through ``quoting``."""

from __future__ import annotations

import subprocess
from collections import Counter, defaultdict

from . import sexpr as sx
from .board import Board
from .items import Items
from .project_rules import parse_rules
from .quoting import q, ref
from .roles import is_ic

MAX_PARTS, MAX_NETS, SURE = 14, 6, 0.8
KICAD = {20211014: "6", 20221018: "7", 20240108: "8", 20241229: "9"}


def kicad_runs() -> bool | None:
    """Whether KiCad or its PCB editor is among the running programs. It is not asked anything."""
    try:
        names = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, timeout=3).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    return any(n.strip().rsplit("/", 1)[-1].lower() in ("kicad", "pcbnew", "kicad.exe", "pcbnew.exe") for n in names)


def fills(board: Board, stale: list[dict]) -> str:
    """How the copper fills stand to the traces and vias."""
    if not any(z.fills for z in board.zones if not z.keepout and not z.graphic):
        return "no zone is filled"
    if not stale:
        return "no trace, via or pad lies in another net's fill, so they look current"  # a trace that moved away leaves nothing to see
    by = Counter((s["layer"], s["zone_net"]) for s in stale)
    return "OLDER than the copper in " + ", ".join(f"{ref(l)} {q(n)}" for (l, n) in list(by)[:6]) + (f" +{len(by) - 6} more" if len(by) > 6 else "") + "; press B in KiCad, then save"


def rules(path) -> str:
    dru = path.with_suffix(".kicad_dru")
    if not dru.exists():
        return "none"
    got = parse_rules(dru.read_text(errors="replace"))
    return "INVALID file: KiCad drops every rule in it" if got is None else f"{len(got)} in the file; whether KiCad applies each is tested only when a fix is checked"


def file_format(version: str) -> str:
    v = int(version) if version.isdigit() else 0
    return f"{version[:20]}" + next((f" (KiCad {k})" for n, k in sorted(KICAD.items(), reverse=True) if v == n), "")


def _some(xs: list[str], n: int) -> str:
    return ", ".join(xs[:n]) + (f" +{len(xs) - n} more" if len(xs) > n else "")


def _what(items: Items) -> dict[str, str]:
    """ref -> what the part is, where the value does not say it: its MPN or description."""
    out = {}
    for x in items.items:
        if x.kind == "footprint":
            p = {str(k[1]): str(k[2]) for k in sx.children(x.node, "property") if len(k) > 2}
            text = next((p[k] for k in ("Value", "MPN", "Description") if p.get(k, "~") not in ("", "~")), "")
            out[p.get("Reference", "")] = text
    return out


def board_map(board: Board, result: dict, loops: dict, items: Items) -> list[str]:
    """The board in some 20 lines."""
    roles, what = result["roles"], _what(items)
    of = defaultdict(list)
    for n, r in roles.items():
        of[r["role"]].append(n)
    size = Counter(p.net for fp in board.footprints for p in fp.pads)
    net = lambda n: q(n) + ("" if roles[n]["confirmed"] else "?" if roles[n]["confidence"] < SURE else "")  # noqa: E731
    nets = lambda ns, k=MAX_NETS: _some([net(n) for n in sorted(ns, key=lambda n: -size[n])], k)  # noqa: E731
    place = lambda fp: f"({fp.at[0]:.0f},{fp.at[1]:.0f})" + (" back" if fp.side == "B" else "")  # noqa: E731
    by_ref = {fp.ref: fp for fp in board.footprints}
    out = ["BOARD MAP. Coordinates in mm, x grows to the right, y grows DOWN, as in the file. \"?\" after a net: its role is a weak guess."]
    if board.outline is not None:
        x0, y0, x1, y1 = board.outline.bounds
        out.append(f"Outline: ({x0:.1f},{y0:.1f}) top left to ({x1:.1f},{y1:.1f}) bottom right, {x1 - x0:.1f} x {y1 - y0:.1f} mm")
    else:
        out.append("Outline: not closed, so the board edge is unknown")
    for l, p in result["planes"].items():
        share = sorted(p["nets"].items(), key=lambda x: -x[1])
        ground = sum(v for n, v in share if roles.get(n, {}).get("role") == "ground")
        tracks = sum(t.length for t in board.tracks if t.layer == l)
        job = "no plane" if not p["is_plane"] else "ground plane" if ground >= 0.8 else "ground pour" if ground >= 0.4 else "mixed pours"
        out.append(f"Layer {ref(l)}: {job}; " + (", ".join(f"{q(n)} {v:.0%}" for n, v in share[:4] if v >= 0.03) or "no pour") + f"; {tracks:.0f} mm of traces")
    owners = defaultdict(list)
    for l in loops["loops"]:
        owners[l["owner"]].append(l)
    switching = {r: f"{ls[0]['kind']}, {len(ls)} switching loop{'s' if len(ls) > 1 else ''}" for r, ls in owners.items()}
    switching |= {x["ref"]: "switching, loop not known" for x in loops["not_known"]}
    radio = {r for r, fp in by_ref.items() if any(roles.get(p.net, {}).get("role") == "rf" for p in fp.pads)}
    chips = sorted((fp for fp in board.footprints if is_ic(fp) or fp.ref in switching), key=lambda fp: (fp.ref not in switching, fp.ref not in radio, -len(fp.pads)))
    out.append(f"Main parts ({len(chips)} chips and switching parts of {len(board.footprints)} parts):")
    for fp in chips[:MAX_PARTS]:
        mine = {p.net for p in fp.pads if p.net in roles}
        key = [n for r in ("switch_node", "rf", "clock", "fast_digital", "analog") for n in sorted(mine) if roles[n]["role"] == r]
        supply = [n for n in sorted(mine) if roles[n]["role"] == "power"]
        out.append(f"  {ref(fp.ref)} {q(what.get(fp.ref) or fp.lib_id.rpartition(':')[2])} {place(fp)}" + (f" [{switching[fp.ref]}]" if fp.ref in switching else " [radio]" if fp.ref in radio else "")
                   + (f" on {_some([q(n) for n in supply], 2)}" if supply else "") + (f"; {_some([net(n) for n in key], 2)}" if key else ""))
    if len(chips) > MAX_PARTS:
        out.append(f"  +{len(chips) - MAX_PARTS} more: {_some([ref(fp.ref) for fp in chips[MAX_PARTS:]], 12)}")
    cons = [c for c in result["setup"]["connectors"] if c["ref"] in by_ref]
    if cons:
        out.append("Connectors: " + _some([f"{ref(c['ref'])} {place(by_ref[c['ref']])} {str(c['kind']).replace('_', ' ')}{'' if c['confirmed'] else ' (guess)'}" for c in cons], 10))
    for role, title in (("ground", "Ground nets"), ("power", "Supply nets"), ("switch_node", "Switching nets"), ("clock", "Clocks"), ("rf", "Radio nets"), ("fast_digital", "Fast digital"), ("analog", "Analog")):
        if of[role]:
            said = sum(roles[n]["confirmed"] for n in of[role])
            out.append(f"{title} ({len(of[role])}, {said} confirmed by the user): {nets(of[role])}")
    rest = {r: len(ns) for r, ns in of.items() if r in ("slow_digital", "gate_drive", "other")}
    if rest:
        out.append("Other nets: " + ", ".join(f"{n} {r.replace('_', ' ')}" for r, n in rest.items()))
    return out
