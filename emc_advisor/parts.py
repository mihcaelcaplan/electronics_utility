"""What the fixes are built from: ground via sizes and stitching-cap parts to pick from.

Read-only. Via sizes come from the board (its ground vias, its via presets, its net classes);
capacitors from the project's own symbol libraries (the ones its schematics use, found through
the project's and KiCad's ``sym-lib-table``) and from the capacitors already on the board.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path

from . import sexpr
from .board import Board
from .roles import part_kind

_CAP_NAME = re.compile(r"^(C|CAP)([_\- ]|$)|capacitor", re.I)
_LIB_ID = re.compile(r'\(lib_id "([^"]+)"\)')
_VALUE = re.compile(r"(\d+(?:\.\d+)?)\s*([pnuµm]?)F?", re.I)
_SIZE = re.compile(r"(?<!\d)(0201|0402|0603|0805|1206)(?!\d)")
_SCALE = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "": 1.0}


def _farads(text: str) -> float | None:
    m = _VALUE.search(text.replace(",", "."))
    return float(m.group(1)) * _SCALE[m.group(2).lower() if m.group(2) != "µ" else "µ"] if m else None


def via_options(board: Board, rules) -> list[dict]:
    """Ground via sizes to choose from, most used first."""
    from .fixes import _looks_ground

    seen: dict[tuple, dict] = {}

    def add(size, drill, source, count=0):
        k = (round(float(size), 6), round(float(drill), 6))  # as in design_rules
        if k[0] <= k[1]:
            return
        o = seen.setdefault(k, {"size": k[0], "drill": k[1], "sources": [], "count": 0})
        if source not in o["sources"]:
            o["sources"].append(source)
        o["count"] += count

    for k, n in Counter((round(v.size, 6), round(v.drill, 6)) for v in board.vias if v.net and _looks_ground(v.net)).items():
        add(*k, "ground vias on the board", n)
    try:
        pro = json.loads(board.path.with_suffix(".kicad_pro").read_text())
        for d in pro["board"]["design_settings"].get("via_dimensions", []):
            if d.get("diameter"):
                add(d["diameter"], d["drill"], "via size preset")
        for c in pro.get("net_settings", {}).get("classes", []):
            if c.get("via_diameter") and c.get("via_drill"):
                add(c["via_diameter"], c["via_drill"], f"net class {c.get('name', '?')}")
    except Exception:
        pass
    out = sorted(seen.values(), key=lambda o: (-o["count"], o["size"]))
    for o in out:
        o["default"] = (o["size"], o["drill"]) == (rules.via_size, rules.via_drill)
    return out


def _lib_tables(project_dir: Path) -> dict[str, Path]:
    """Symbol library nickname -> file, project table first, then KiCad's own."""
    tables = [project_dir / "sym-lib-table"]
    home = Path.home() / "Library/Preferences/kicad"
    if home.exists():
        tables += sorted(home.glob("*/sym-lib-table"), reverse=True)  # newest KiCad version first
    tables.append(Path.home() / ".config/kicad/9.0/sym-lib-table")
    libs: dict[str, Path] = {}
    for t in tables:
        try:
            text = t.read_text()
        except OSError:
            continue
        for name, uri in re.findall(r'\(lib \(name "([^"]+)"\)\s*\(type "[^"]*"\)\s*\(uri "([^"]+)"\)', text):
            uri = uri.replace("${KIPRJMOD}", str(project_dir))
            uri = re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m.group(1), m.group(0)), uri)
            libs.setdefault(name, Path(uri))
    return libs


def _symbol_props(path: Path) -> list[dict]:
    try:
        tree = sexpr.parse(path.read_text())
    except Exception:
        return []
    out = []
    for sym in sexpr.children(tree, "symbol"):
        name = str(sym[1]) if len(sym) > 1 else ""
        props = {str(p[1]): str(p[2]) for p in sexpr.children(sym, "property") if len(p) > 2}
        out.append({"name": name, **props})
    return out


def cap_options(board: Board) -> list[dict]:
    """Capacitors to choose from: the project's own capacitor symbols, and the ones on the board."""
    project = board.path.parent
    used = Counter()
    for sch in project.glob("*.kicad_sch"):
        try:
            used.update(_LIB_ID.findall(sch.read_text()))
        except OSError:
            pass
    libs = _lib_tables(project)
    nicks = {lib_id.split(":", 1)[0] for lib_id in used if ":" in lib_id}
    out: dict[str, dict] = {}
    for nick in sorted(nicks):
        path = libs.get(nick)
        if not path or not path.exists() or nick in ("power",):
            continue
        for s in _symbol_props(path):
            text = " ".join([s["name"], s.get("ki_keywords", ""), s.get("Description", ""), s.get("ki_description", "")])
            if not _CAP_NAME.search(s["name"]) and "capacitor" not in text.lower():
                continue
            lib_id = f"{nick}:{s['name']}"
            out[lib_id] = {
                "lib_id": lib_id,
                "value": s.get("Value", s["name"]),
                "footprint": s.get("Footprint", ""),
                "description": s.get("Description", "") or s.get("ki_description", ""),
                "used": used.get(lib_id, 0),
                "source": f"library {nick}",
            }
    # capacitors on the board whose symbol was not found above: value + footprint
    by_part = Counter((fp.value, fp.lib_id) for fp in board.footprints if part_kind(fp) == "C" and len(fp.pads) == 2)
    known = {(o["value"], o["footprint"]) for o in out.values()}
    for (value, fp_id), n in by_part.items():
        if (value, fp_id) in known or any(o["footprint"] == fp_id and o["value"] == value for o in out.values()):
            continue
        key = f"board:{value}:{fp_id}"
        out[key] = {"lib_id": "", "value": value, "footprint": fp_id, "description": "", "used": n, "source": "on the board"}
    for o in out.values():
        f = _farads(o["value"] + " " + o["lib_id"])
        m = _SIZE.search(o["footprint"] + " " + o["lib_id"])
        o["farads"] = f
        o["size"] = m.group(1) if m else ""
        # a stitching cap wants 10–100 nF in a small package
        o["suits"] = bool(f and 4.7e-9 <= f <= 220e-9) and o["size"] in ("0201", "0402", "")
    return sorted(out.values(), key=lambda o: (not o["suits"], -o["used"], o["farads"] or 1, o["value"]))


def usable(board: Board, options: list[dict]) -> tuple[list[dict], str]:
    """(the capacitors that can be put into board and schematic, why some of the others are not offered). Without a schematic beside the board
    they are only named in the advice, and all are offered."""
    from .schematic import Schematic, SchematicRefused, find_part
    from .stitch_caps import footprints_for

    if not board.path.with_suffix(".kicad_sch").exists():
        return options, ""
    try:
        sch, tree = Schematic(board.path), sexpr.parse(board.path.read_text())
    except (SchematicRefused, OSError, ValueError):
        return options, ""  # said when a place is asked for
    out, why, seen = [], Counter(), {}
    for o in options:
        try:
            fp = find_part(sch, o).fields["Footprint"]
            if fp not in seen:
                try:
                    seen[fp] = footprints_for(board.path, tree, fp) and ""
                except SchematicRefused as e:
                    seen[fp] = str(e)
            if seen[fp]:
                raise SchematicRefused(seen[fp])
            out.append(o)
        except SchematicRefused as e:
            why[str(e)] += 1
    n = len(options) - len(out)
    return out, f"{n} capacitor{'s' if n > 1 else ''} of this project {'are' if n > 1 else 'is'} not offered: {'; '.join(w for w, _ in why.most_common(2))}{', and more' if len(why) > 2 else ''}." if n else ""


def cap_label(part: dict | None) -> str:
    """How a fix names the cap: your pick, or the generic advice."""
    if not part:
        return "10–100 nF, 0402 or smaller"
    bits = [part.get("value") or ""]
    if part.get("lib_id"):
        bits.append(part["lib_id"])
    elif part.get("footprint"):
        bits.append(part["footprint"].split(":")[-1])
    return ", ".join(b for b in bits if b)
