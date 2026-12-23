"""Stitching capacitors on the board and in the schematic, kept in step.

Where a fast signal's return changes from one reference net to another (GND to 3V3), ``plan`` finds a spot for the capacitor
picked in Fix parts, and ``accept`` puts it on the board. Its symbol goes into a free corner of the schematic: at once if the
schematic is closed. While it is open nothing is written there (KiCad would save its own state over it, see schematic.py);
the caller offers ``clipboard_text`` to paste, and ``sync`` writes what is still missing once the schematic is closed.

The symbols are a wanted state, not a one-off write. ``state`` (kept in the setup file) holds each capacitor's id and reference
from the moment it is accepted; ``sync`` compares it with the files after every save. A symbol that was pasted is found by its
id, or by reference, value and both nets, and then the board follows it. One that is gone again is reported, never put back
unasked.

Nothing is written before KiCad has proved it on a copy (``prove``): the netlist differs by the new capacitors only, and ERC, DRC
and the comparison of board and schematic find nothing new. What could not be checked is not written.

"Update PCB from Schematic" with KiCad 9.0.1's defaults keeps a footprint whose symbol is missing, but clears its link to it
(``BOARD_NETLIST_UPDATER::UpdateNetlist``, pcbnew/netlist_reader/board_netlist_updater.cpp); with "Delete footprints with no
symbols" ticked, which KiCad remembers, it deletes it. ``sync`` therefore restores the link too."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import shapely
import shapely.affinity
from shapely.geometry import LineString, Point
from shapely.ops import unary_union

from . import barrier, drc, kicad_run, sexpr
from . import schematic as sc
from .board import _parse_footprint, _rot, arc_points, load_board
from .checks import STITCH_CAP_MM, _guessed, check_return_gap, check_return_via, layer_change_needs
from .drc import DrcUnavailable
from .fixes import NewTrack, NewVia, Placer, _ring_points, design_rules
from .schematic import Cap, Netlist, Part, Schematic, SchematicRefused, ident, new_id
from .sexpr import QStr, child, children, value
from .writer import WriteRefused, _n, apply_zone_edits, atomic_write, insert_vias, lock_file, make_restore_point, remove_items, restore_dir, restore_zones

REACH = STITCH_CAP_MM - 0.05  # from the crossing to the middle of the capacitor
VIA_REACH = 1.6  # own choice: from a pad's middle to its via; longer, and the via's path outweighs the capacitor
AT_ONCE = 2  # KiCads running side by side; each uses several cores already
BATCH = 12  # places looked at together: more at once waste work when an early one is good
RATED_SHARE = 0.8  # own choice: at most this much of a capacitor's rated voltage
PASTE_HELP = "Paste into the schematic with Ctrl/Cmd+V, then save"


class Refused(SchematicRefused):
    """Nothing was written, and why."""


class Changed(Refused):
    """A file is not the one the plan was made from."""


# ---- where ------------------------------------------------------------------------------------------------


@dataclass
class Crossing:
    finding: str
    title: str
    signal: str
    nets: tuple[str, str]  # (upper pin, lower pin): the ground, else the lower supply, last
    at: tuple[float, float]
    planes: dict[str, set]  # net -> layers whose copper of it carries the return
    via: str = ""


def volts(net: str) -> float | None:
    """The voltage in a net's name: 5v_ANA, 3v3, +12V, -10v. None if it does not say."""
    s = net.rsplit("/", 1)[-1]
    if m := re.search(r"(?<![A-Za-z0-9.])([+-]?)(\d+)[vV](\d+)(?!\d)", s):
        return float(f"{m[1]}{m[2]}.{m[3]}")
    if m := re.search(r"(?<![A-Za-z0-9.])([+-]?)(\d+(?:\.\d+)?)\s*[vV](?![a-z0-9])", s):
        return float(m[1] + m[2])
    return None


def rated(part: dict, fields: dict) -> float | None:
    text = " ".join([part.get("lib_id") or "", part.get("value") or "", fields.get("Description", ""), fields.get("Voltage", "")])
    got = [float(m) for m in re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*[vV](?:[dD][cC])?(?![A-Za-z0-9])", text.replace("_", " "))]
    return min(got) if got else None


def crossings(ctx, findings: list) -> tuple[list[Crossing], list[dict]]:
    """Every place where the tool advises a stitching capacitor and may place one, and the others with the reason."""
    out, no = [], []

    def refuse(f, why):
        if not any(r["finding"] == f.id and r["reason"] == why for r in no):
            no.append({"finding": f.id, "title": f.title, "reason": why})

    for f in findings:
        x, signal = f.extra, (f.nets or [""])[0]
        spots = []
        if f.check == "return_via" and x.get("need") == "cap":
            for v in x["vias"]:
                need, a, b = layer_change_needs(ctx, v["at"], v["layers"], signal)
                if need == "cap":
                    carry = [ctx.return_planes(signal, v["at"], l) for l in (v["layers"][0], v["layers"][-1])]
                    spots.append((tuple(v["at"]), a, b, carry, v["uuid"]))
        elif f.check == "return_gap" and (c := x.get("reference_change")) and not c.get("bridged_by"):
            if (ch := ctx.reference_change(signal, reported=_reported(ctx, signal))) is None or not (c.get("stitch_spot") or x.get("fix_waits_for")):
                continue
            a, b = (set(n) for n in ch["pair"])
            at = tuple(c["stitch_spot"] or ch["at"])
            near = [{(l, n) for l in ctx.board.copper_layers for n in side if ctx.fill(l, frozenset({n})).dwithin(Point(at), REACH)} for side in (a, b)]
            spots.append((at, a, b, near, ""))
        if not spots:
            continue
        if x.get("fix_waits_for"):
            refuse(f, f.fix)
            continue
        for at, a, b, carry, via in spots:
            pair = []
            for side in (a, b):
                g = side & ctx.ground_nets
                pair.append(next(iter(g or side)) if len(g or side) == 1 else "")
            if not all(pair) or pair[0] == pair[1]:
                refuse(f, "more than one plane carries the return on one side here, so it is not certain which nets the capacitor must join")
                continue
            if guess := _guessed(ctx, pair) or [n for n in pair if ctx.role(n) not in ("ground", "power")]:
                refuse(f, f"it is not certain that {' and '.join(ctx.name(n) for n in guess)} is a supply or a ground; say so first")
                continue
            if set(pair) <= ctx.ground_nets:
                refuse(f, f"{ctx.name(pair[0])} and {ctx.name(pair[1])} are two grounds, and a capacitor would join them for noise; if that is what you want, add it by hand")
                continue
            if ctx.split(a, b) or not barrier.one_side(ctx, pair[0], {pair[1]}):
                refuse(f, f"{ctx.barrier_note()}")
                continue
            if high := [n for n in pair if n in barrier.high_voltage(ctx)]:
                refuse(f, f"{ctx.name(high[0])} may carry a high voltage")
                continue
            pair.sort(key=lambda n: (n in ctx.ground_nets, -(volts(n) or 0.0), n))
            planes = {n: {l for side in carry for l, m in side if m == n} for n in pair}
            out.append(Crossing(f.id, f.title, signal, tuple(pair), at, planes, via))
    return out, no


def _between_supplies(ctx, c: Crossing) -> str:
    """Why a capacitor here is only placed when the user asks for just that ("" if one side is ground)."""
    if set(c.nets) & ctx.ground_nets:
        return ""
    return (f"a capacitor here would join two supplies, {ctx.name(c.nets[0])} and {ctx.name(c.nets[1])}, and let the noise of one into the other. "
            "Better reroute the trace so that it stays over one plane")


def offers(ctx, findings: list) -> dict[str, dict]:
    """{finding: {"nets": the pairs a capacitor may join, "refused": [{"reason", "choice"}]}}, as far as it can be told without looking
    for a place: whether there is room and whether the schematic can take it is up to ``plan``."""
    todo, refused = crossings(ctx, findings)
    out: dict[str, dict] = defaultdict(lambda: {"nets": [], "refused": []})
    for r in refused:
        out[r["finding"]]["refused"].append({"reason": r["reason"]})
    for c in todo:
        o, why = out[c.finding], _between_supplies(ctx, c)
        new = {"reason": why, "choice": "between_supplies"}
        if why and new not in o["refused"]:
            o["refused"].append(new)
        elif not why and list(c.nets) not in o["nets"]:
            o["nets"].append(list(c.nets))
    return dict(out)


def _reported(ctx, net):
    from .checks import _at_layer_change

    return lambda *c: _at_layer_change(ctx, net, *c)


# ---- the footprint ------------------------------------------------------------------------------------------


def _footprint_dirs(project: Path) -> dict[str, Path]:
    tables = [project / "fp-lib-table"]
    home = Path.home() / "Library/Preferences/kicad"
    tables += sorted(home.glob("*/fp-lib-table"), key=lambda p: [int(n) for n in re.findall(r"\d+", p.parent.name)], reverse=True) if home.exists() else []
    tables += sorted((Path.home() / ".config/kicad").glob("*/fp-lib-table"), reverse=True)
    out: dict[str, Path] = {}
    for t in tables:
        try:
            text = t.read_text()
        except OSError:
            continue
        for name, uri in re.findall(r'\(lib\s*\(name "?([^")]+)"?\)\s*\(type "?[^")]*"?\)\s*\(uri "?([^")]+)"?\)', text):
            uri = re.sub(r"\$\{(\w+)\}", lambda m: str(project) if m[1] == "KIPRJMOD" else os.environ.get(m[1], m[0]), uri)
            if (m := re.match(r"\$\{KICAD\d+_FOOTPRINT_DIR\}(.*)", uri)) and (cli := drc.kicad_cli()):
                uri = str(Path(os.path.realpath(cli)).parent.parent / "SharedSupport/footprints") + m[1]
            out.setdefault(name, Path(uri))
    return out


def footprints_for(board: Path, tree: list, name: str) -> dict[str, list]:
    """{side: a footprint of this name to copy}: one on the board for each side, else the library's for the front. The back only
    where the board has one there already: KiCad stores it mirrored."""
    out: dict[str, list] = {}
    for fp in children(tree, "footprint"):
        if fp[1] == name and not any(True for _ in children(fp, "zone")):
            out.setdefault("B" if value(fp, "layer") == "B.Cu" else "F", fp)
    if "F" not in out:
        nick, _, stem = name.partition(":")
        file = _footprint_dirs(board.parent).get(nick, Path("/nowhere")) / f"{stem}.kicad_mod"
        if file.exists():
            fp = sexpr.parse(file.read_text())
            fp = [c for c in fp if not (isinstance(c, list) and c[0] in ("version", "generator", "generator_version", "tedit"))]
            fp[0], fp[1] = "footprint", QStr(name)
            if not any(True for _ in children(fp, "zone")):
                out["F"] = fp
    if not out:
        raise SchematicRefused(f"the footprint {name} was found neither on the board nor in a library")
    for fp in out.values():
        pads = [str(p[1]) for p in children(fp, "pad") if p[1]]
        if sorted(pads) != ["1", "2"]:
            raise SchematicRefused(f"the footprint {name} does not have just the pads 1 and 2")
    return out


def _angle(node: list) -> float:
    at = child(node, "at")
    return float(at[3]) if at and len(at) > 3 and re.match(r"-?[\d.]", str(at[3])) else 0.0


def footprint_node(model: list, at, angle: float, uid: str, ref: str, path: str, sheet: tuple[str, str], fields: dict[str, str], nets: dict[str, list]) -> list:
    """A copy of ``model`` at a new place. ``nets``: {pad number: its net node}. Texts and pads store their angle on the board, not
    on the part, so they turn along."""
    turn = angle - _angle(model)
    fp = [c for c in deepcopy(model) if not (isinstance(c, list) and c[0] in ("path", "sheetname", "sheetfile", "locked", "uuid", "tstamp", "at", "tedit", "placed"))
          and c not in ("locked", "placed")]
    have = {}
    for n in list(children(fp, "property")):
        if len(n) > 3 and str(n[1]) != "ki_fp_filters" and isinstance(n[1], QStr):
            have[str(n[1])] = n
    want = {"Reference": ref, **fields}
    want.pop("Footprint", None)
    for name, node in have.items():
        if name in want:
            node[2] = QStr("" if want[name] == "~" and name == "Datasheet" and node[2] == "" else want[name])
        else:
            fp.remove(node)
    pattern = have.get("Datasheet") or have.get("Value")
    last = max((i for i, c in enumerate(fp) if isinstance(c, list) and c[0] == "property"), default=2)
    for name in [k for k in want if k not in have]:
        new = deepcopy(pattern) if pattern else ["property", "", "", ["at", "0", "0", "0"], ["layer", QStr("F.Fab")], ["effects", ["font", ["size", "1", "1"], ["thickness", "0.15"]]]]
        new[1], new[2] = QStr(name), QStr(want[name])
        if not sc._hidden(new):
            new.insert(5, ["hide", "yes"])
        last += 1
        fp.insert(last, new)
    for n in fp:
        if not isinstance(n, list) or n[0] in ("model", "attr"):
            continue
        if n[0] in ("property", "fp_text", "pad") and child(n, "at"):
            a = child(n, "at")
            ang = (_angle(n) + turn) % 360
            a[:] = [*a[:3], *([_n(ang)] if ang or n[0] != "pad" else []), *[x for x in a[3:] if x == "unlocked"]]
        for u in [c for c in n if isinstance(c, list) and c[0] in ("uuid", "tstamp")]:
            n.remove(u)
        if n[0] in ("property", "pad") or str(n[0]).startswith("fp_"):
            if n[0] == "pad" and str(n[1]) in nets:
                for old in [c for c in n if isinstance(c, list) and c[0] in ("net", "pintype", "pinfunction")]:
                    n.remove(old)
                n += [list(nets[str(n[1])]), ["pintype", QStr("passive")]]
            if not (n[0] == "property" and not isinstance(n[1], QStr)):
                n.append(["uuid", QStr(new_id())])
    k = next(i for i, c in enumerate(fp) if isinstance(c, list) and c[0] == "layer") + 1
    fp[k:k] = [["uuid", QStr(uid)], ["at", _n(at[0]), _n(at[1]), *([_n(angle)] if angle else [])]]
    last = max(i for i, c in enumerate(fp) if isinstance(c, list) and c[0] == "property") + 1
    fp[last:last] = [["path", QStr(path)], ["sheetname", QStr(sheet[0])], ["sheetfile", QStr(sheet[1])]]
    return fp


# ---- the print --------------------------------------------------------------------------------------------------


@dataclass
class Silk:
    """What is printed on one side, and the bare copper that print must stay off."""

    print: list = field(default_factory=list)
    bare: list = field(default_factory=list)

    def under(self, geoms):
        """Which of these lie under print that is there already."""
        if not hasattr(self, "_tree"):
            self._tree = shapely.STRtree(self.print)
        many = isinstance(geoms, np.ndarray)
        geoms = geoms if many else np.array([geoms], dtype=object)
        out = np.zeros(len(geoms), bool)
        if len(geoms):
            out[self._tree.query(geoms, predicate="dwithin", distance=0.05)[0]] = True
        return out if many else bool(out[0])


def _glyphs(text: str, node: list, at, angle: float):
    """The room of a printed text, for KiCad's stroke font: the widest letter, W, takes 1.1 times its size, and "|" and "j" reach
    out of the line (measured with KiCad 9.0.1, as in board._text_room)."""
    font = child(child(node, "effects") or [], "font") or []
    size, thick = child(font, "size") or ["size", "1", "1"], float(value(font, "thickness", 0.15) or 0.15)
    just = child(child(node, "effects") or [], "justify") or []
    lines = text.split("\n")
    w, h = 1.12 * max(map(len, lines)) * float(size[2]) + thick, float(size[1]) * (1.05 + 1.62 * (len(lines) - 1)) + thick
    x = 0.0 if "left" in just else -w if "right" in just else -w / 2
    y = 0.0 if "top" in just else -h if "bottom" in just else -h / 2
    if "mirror" in just:
        x = -x - w
    return shapely.affinity.translate(shapely.affinity.rotate(shapely.box(x, y - 0.15 * float(size[1]), x + w, y + h + 0.3 * float(size[1])), -angle, origin=(0, 0)), *at)


def read_silk(tree: list, board) -> dict[str, Silk]:
    out = {s: Silk() for s in "FB"}

    def add(node: list, at=(0.0, 0.0), turn=0.0, ref="", val=""):
        on = str(value(node, "layer", ""))
        if on not in ("F.SilkS", "B.SilkS", "F.Silkscreen", "B.Silkscreen"):
            return
        move = lambda p: tuple(a + b for a, b in zip(_rot(float(p[1]), float(p[2]), turn), at))  # noqa: E731
        width = float(value(child(node, "stroke") or node, "width", 0.12) or 0.12)
        kind = str(node[0]).split("_")[-1]
        if kind in ("text", "property"):
            text = str(node[2] if node[0] != "gr_text" else node[1])
            if not sc._hidden(node) and text.strip():
                text = text.replace("${REFERENCE}", ref).replace("${VALUE}", val)
                out[on[0]].print.append(_glyphs(text, node, move(child(node, "at")), _angle(node)))
            return
        pts = [move(c) for c in node if isinstance(c, list) and c[0] in ("start", "mid", "end", "center")]
        filled = value(node, "fill") in ("yes", "solid")
        if kind == "circle" and len(pts) == 2:
            ring = Point(pts[0]).buffer(math.dist(*pts))
        elif kind == "arc" and len(pts) == 3:
            ring = LineString(arc_points(*pts))
        elif kind == "rect" and len(pts) == 2:
            (a, b), (c, d) = ([float(x) for x in child(node, k)[1:3]] for k in ("start", "end"))
            ring = shapely.Polygon([move((0, *p)) for p in ((a, b), (c, b), (c, d), (a, d))])
        elif kind == "poly":
            ring = shapely.Polygon([move(c) for c in children(child(node, "pts") or [], "xy")]) if len(child(node, "pts") or []) > 3 else None
        else:
            ring = LineString(pts) if len(pts) == 2 else None
        if ring is not None and not ring.is_empty:
            out[on[0]].print.append((ring if filled or ring.geom_type == "LineString" else ring.exterior).buffer(width / 2))

    for n in tree[1:]:
        if isinstance(n, list) and str(n[0]).startswith("gr_"):
            add(n)
        elif isinstance(n, list) and n[0] == "footprint":
            at, turn, p = child(n, "at"), _angle(n), sc.props(n)
            for c in n[2:]:
                if isinstance(c, list) and (c[0] in ("property", "fp_text") or str(c[0]).startswith("fp_")):
                    add(c, (float(at[1]), float(at[2])), turn, p.get("Reference", ""), p.get("Value", ""))
    for s, silk in out.items():
        silk.bare = [p.poly for p in [*board.pads, *board.loose] if f"{s}.Cu" in p.layers] + [Point(v.at).buffer(v.size / 2) for v in board.vias]
    return out


def place_reference(fp: list, silk: Silk, side: str, outline) -> bool:
    """Put the reference of a new footprint where it touches neither copper nor print, as near as it can be. Hides it if there is
    no such place within 4 mm. Returns whether it is to be seen (or was never on the print)."""
    node = next((n for n in children(fp, "property") if n[1] == "Reference"), None)
    if node is None or sc._hidden(node) or str(value(node, "layer", ""))[2:] not in ("SilkS", "Silkscreen"):
        return True
    at, turn = child(fp, "at"), _angle(fp)
    x, y = float(at[1]), float(at[2])
    blocked = shapely.STRtree([*silk.print, *silk.bare])
    k = np.arange(-4, 4.01, 0.2)
    dx, dy, a = (v.ravel() for v in np.meshgrid(k, k, [0, 90], indexing="ij"))
    order = np.lexsort((dy, dx, np.round(np.hypot(dx, dy) + 0.3 * (a > 0), 6)))
    dx, dy, a = (v[order[np.hypot(dx, dy)[order] <= 4]] for v in (dx, dy, a))
    boxes = np.empty(len(a), dtype=object)
    for turned in (0, 90):
        boxes[a == turned] = _copies(_glyphs(str(node[2]), node, (x, y), turned), dx[a == turned], dy[a == turned])
    free = np.ones(len(boxes), bool)
    free[blocked.query(boxes, predicate="dwithin", distance=0.15)[0]] = False
    if outline is not None:
        free &= shapely.covers(outline.buffer(-0.3), boxes)
    if not free.any():
        node.insert(5, ["hide", "yes"])
        return False
    i = int(np.flatnonzero(free)[0])
    lx, ly = _rot(float(dx[i]), float(dy[i]), -turn)
    child(node, "at")[:] = ["at", _n(lx), _n(ly), str(a[i])]
    silk.print.append(boxes[i])
    return True


# ---- the spot on the board ----------------------------------------------------------------------------------


@dataclass
class Fix:
    """One capacitor that can be placed."""

    nets: tuple[str, str]
    serves: list[Crossing]
    at: tuple[float, float]
    angle: float
    side: str
    distance: float  # to the farthest crossing it serves
    vias: list[NewVia]
    tracks: list[NewTrack]
    cuts: list
    notes: list[str] = field(default_factory=list)
    printed: bool = False  # print that is there already crosses one of its pads or vias

    @property
    def id(self) -> str:
        return hashlib.sha1("|".join([*self.nets, *sorted(f"{c.finding}:{c.at[0]:.3f},{c.at[1]:.3f}" for c in self.serves)]).encode()).hexdigest()[:12]

    def to_dict(self) -> dict:
        return {"id": self.id, "nets": list(self.nets), "at": list(self.at), "angle": self.angle, "side": self.side, "distance_mm": round(self.distance, 2),
                "findings": sorted({c.finding for c in self.serves}), "serves": [{"signal": c.signal, "at": list(c.at), "via": c.via} for c in self.serves],
                "vias": [v.to_dict() for v in self.vias], "tracks": [t.to_dict() for t in self.tracks], "notes": self.notes}


class Spots:
    """Finds places for the capacitor. What it places is an obstacle for the next one."""

    def __init__(self, ctx, placer: Placer, models: dict[str, list], pad_of: tuple[str, str], taken: list = (), silk: dict | None = None):
        from .moves import Mover

        self.ctx, self.placer, self.rules = ctx, placer, placer.rules
        if getattr(placer, "_mover", None) is None:
            placer._mover = Mover(ctx, placer)
        self.mover, self.pad_of = placer._mover, pad_of  # pad numbers for (upper net, lower net)
        b = ctx.board
        self.shapes = {}
        for side, model in models.items():
            for angle in (0, 90, 180, 270):
                node = footprint_node(model, (0, 0), angle, "", "", "", ("", ""), {}, {})
                fp = _parse_footprint(node, b.copper_layers, {})
                self.shapes[side, angle] = {p.number: p.poly for p in fp.pads}, shapely.box(*fp.bbox)
        self.yards = {s: [(shapely.box(*f.bbox), f.ref) for f in b.footprints if f.bbox and f.side == s] for s in "FB"}
        areas = [(z.outline, z.layers, z.bans) for z in b.zones if z.keepout and z.outline is not None] + b.part_keepouts
        self.no_parts = {s: unary_union([g for g, on, no in areas if f"{s}.Cu" in on and "footprints" in no]) for s in "FB"}
        self.no_pads = {s: unary_union([g for g, on, no in areas if f"{s}.Cu" in on and "pads" in no]) for s in "FB"}
        self.pad_names = {id(p.poly): p.footprint or "copper without a net" for p in [*b.pads, *b.loose]}
        vias = np.array([v.uuid for v in b.vias if v.uuid])
        self.firm = {l: np.flatnonzero(~placer.isfill[l]) for l in placer.cu}  # all but the pours, which give way: their outlines are huge
        self.firm_tree = {l: shapely.STRtree(placer.geoms[l][i]) for l, i in self.firm.items()}
        self.is_via = {l: np.isin(np.asarray(placer.uids[l], str), vias) for l in placer.cu}
        self.silk = silk or {s: Silk() for s in "FB"}
        vias = [v for v in taken if isinstance(v, NewVia)]
        self.new: list[tuple] = [(_disc(v), v.net, set(b.copper_layers)) for v in vias]
        self.new += [(_line(t).buffer(t.width / 2), t.net, {t.layer}) for t in taken if isinstance(t, NewTrack)]
        self.near, self.vias, self.cuts = [], vias, []
        for g in (placer.outline, placer.inner(0.0)):
            if g is not None:
                shapely.prepare(g)
        self.why: Counter = Counter()

    def _hits(self, geoms, layer: str, net: str, same_net_pads: bool = True) -> tuple[np.ndarray, dict[int, str]]:
        """Which shapes of ``net`` copper come too close to something that does not give way, and to what."""
        p, bad, who = self.placer, np.zeros(len(geoms), bool), {}
        gi, ii = self.firm_tree[layer].query(geoms, predicate="dwithin", distance=p.most(layer, net))
        ii = self.firm[layer][ii]
        d = shapely.distance(geoms[gi], p.geoms[layer][ii])
        other, via = p.nets[layer][ii] != net, self.is_via[layer][ii]
        own = (via | (p.ispad[layer][ii] & same_net_pads)) & ~other
        close = other & (d < p.gaps(layer, ii, net) + 1e-3) | own & (d < self.rules.clearance)
        for g, i in zip(gi[close], ii[close]):
            if not bad[g]:
                bad[g] = True
                n = str(p.nets[layer][i])
                who[int(g)] = self.pad_names.get(id(p.geoms[layer][i])) or f"{'a via' if self.is_via[layer][i] else 'the trace'} of {self.ctx.name(n) if n else 'no net'}"
        if p.hole_tree is not None:
            gi, hi = p.hole_tree.query(geoms, predicate="dwithin", distance=self.rules.hole_clearance + max(r for _, r in p.holes))
            for g, h in zip(gi, hi):
                c, r = p.holes[int(h)]
                if not bad[g] and geoms[g].distance(Point(c)) < r + self.rules.hole_clearance:
                    bad[g], who[int(g)] = True, "a hole"
        if p.outline is not None:
            out = ~shapely.covers(p.inner(0.0), geoms)
            who.update({int(g): "the board edge" for g in np.flatnonzero(out & ~bad)})
            bad |= out
        wall = barrier.keep_out(self.ctx, net)
        for area, word in ((wall, "a possible isolation gap"), (self.no_pads[layer[0]] if same_net_pads else p.no_tracks[layer], "a keep-out")):
            if not area.is_empty:
                hit = shapely.intersects(area, geoms)
                who.update({int(g): word for g in np.flatnonzero(hit & ~bad)})
                bad |= hit
        gap = max(self.rules.clearance, p.class_clearance(net)) + 0.01
        for g, n, on in self.near:
            if layer in on and n != net:
                hit = shapely.dwithin(geoms, g, max(gap, p.class_clearance(n) + 0.01))
                who.update({int(k): "another new capacitor" for k in np.flatnonzero(hit & ~bad)})
                bad |= hit
        return bad, who

    def find(self, c: Crossing, others: list[Crossing], banned: list[tuple]) -> Fix | None:
        """The best place for a capacitor at ``c``. One that also serves some of ``others`` (same two nets) is preferred."""
        self.why = Counter()
        self.near = [n for n in self.new if n[0].distance(Point(c.at)) < 3 * REACH]
        k = np.arange(-REACH, REACH + 1e-6, 0.2)
        X, Y = (a.ravel() for a in np.meshgrid(k, k))
        far = np.hypot(X, Y)
        X, Y, far = (a[far <= REACH] for a in (X, Y, far))
        X, Y = np.round(c.at[0] + X, 3), np.round(c.at[1] + Y, 3)
        far = np.hypot(X - c.at[0], Y - c.at[1])
        near = {i: np.hypot(X - o.at[0], Y - o.at[1]) for i, o in enumerate(others)}
        good = []
        for (side, angle), (pads, yard) in self.shapes.items():
            _step()
            move = lambda g: _copies(g, X, Y)  # noqa: E731
            boxes, bad = move(yard), np.zeros(len(X), bool)
            for x, y in banned:
                bad |= np.hypot(X - x, Y - y) < 0.3
            tree = shapely.STRtree([g for g, _ in self.yards[side]])
            gi, yi = tree.query(boxes, predicate="intersects")
            a, o = shapely.bounds(boxes[gi]), shapely.bounds(tree.geometries[yi])
            lap = np.minimum(a[:, 2:], o[:, 2:]) - np.maximum(a[:, :2], o[:, :2])
            touch = (lap > 0).all(axis=1) & (lap.prod(axis=1) > 1e-6)
            for g, i in zip(gi[touch], yi[touch]):
                if not bad[g]:
                    bad[g] = True
                    self.why[self.yards[side][i][1] or "a part"] += 1
            if not self.no_parts[side].is_empty:
                bad |= shapely.intersects(self.no_parts[side], boxes)
            if self.placer.outline is not None:
                bad |= ~shapely.covers(self.placer.outline, boxes)
            for net, number in zip(c.nets, self.pad_of):
                left = np.flatnonzero(~bad)
                if len(left):
                    hit, who = self._hits(move(pads[number])[left], f"{side}.Cu", net)
                    self.why.update(who.values())
                    bad[left[hit]] = True
            for i in np.flatnonzero(~bad):
                more = sum(1 for d in near.values() if d[i] <= REACH)
                good.append((far[i] - 1.5 * more + (0.6 if side == "B" else 0) + 0.02 * (angle % 180 > 0), side, angle, int(i)))
        good.sort()
        best, tried, todo = None, defaultdict(list), []
        for score, side, angle, i in good:
            if not any(math.hypot(X[i] - X[j], Y[i] - Y[j]) < 0.35 for j in tried[side, angle]):
                tried[side, angle].append(i)
                todo.append((score, side, angle, i, (float(X[i]), float(Y[i]))))
                if len(todo) == 200:
                    break
        while todo:
            _step()
            now, todo = todo[:BATCH], todo[BATCH:]
            for (score, side, angle, i, at), got in zip(now, self._connect(c, now)):
                if got is None or best and got[0] + score >= best[0]:
                    continue
                if (cuts := self._cuts(f"{side}.Cu", *got[1:])) is not None:
                    serves = [c] + [o for n, o in enumerate(others) if near[n][i] <= REACH]
                    best = score + got[0], Fix(c.nets, serves, at, float(angle), side, max(math.dist(at, s.at) for s in serves), *got[2:], cuts)
            if best and todo and todo[0][0] + 0.5 >= best[0]:
                break  # the way to its vias only adds to it
        return best[1] if best else None

    def _connect(self, c: Crossing, places: list[tuple]) -> list[tuple | None]:
        """For each place: (cost, {net: pad}, vias, tracks), or None where a net cannot be reached. The pours are not asked yet."""
        jobs = []
        for _, side, angle, _, at in places:
            pads = {n: shapely.transform(self.shapes[side, angle][0][k], lambda a, at=at: a + at) for n, k in zip(c.nets, self.pad_of)}
            jobs.append(SimpleNamespace(layer=f"{side}.Cu", pads=pads, vias=[], tracks=[], ok=True, copper=[(g, n, {f"{side}.Cu"}) for n, g in pads.items()]))
        for net in c.nets:
            self._add_vias(net, c.planes[net], [j for j in jobs if j.ok])
            for j in jobs:
                if j.ok and not any(v.net == net for v in j.vias) and not self._in_pour(net, j.layer, j.pads[net], c.planes[net]):
                    self.why[f"no room for a via to {self.ctx.name(net)}"] += 1
                    j.ok = False
        cost = lambda j: sum(0.5 * _line(t).length for t in j.tracks) + 0.6 * sum(self.silk[j.layer[0]].under(g) for g in [*j.pads.values(), *(_disc(v) for v in j.vias)])  # noqa: E731
        return [(cost(j), j.pads, j.vias, j.tracks) if j.ok else None for j in jobs]

    def _cuts(self, layer: str, pads: dict, vias: list, tracks: list) -> list | None:
        """How the pours give way to it, or None if one must not."""
        _step()
        cuts: list = []
        for net, g in pads.items():
            line, w = _spine(g)
            if not self._cut(layer, net, [line], w, cuts):
                return None
        for t in tracks:
            if not self._cut(layer, t.net, [[t.start, t.end]], t.width, cuts):
                return None
        for v in vias:
            if not all(self._cut(l, v.net, [[v.at, (v.at[0] + 1e-6, v.at[1])]], v.size, cuts) for l in self.placer.cu):
                return None
        return cuts

    def _cut(self, layer: str, net: str, lines, width: float, cuts: list) -> bool:
        got, why = self.mover._fill_cuts(layer, net, lines, width, [], self.cuts + cuts)
        if why:
            self.why[f"a pour on {layer}: it {why}"] += 1
            return False
        cuts += got
        return True

    def _in_pour(self, net: str, layer: str, pad, planes: set) -> bool:
        """The pad lies in the net's pour on its own layer, and that pour is the plane, or a via next to it leads there."""
        for g in getattr(self.placer.ground_fill(layer, net), "geoms", [self.placer.ground_fill(layer, net)]):
            if g.is_empty or g.intersection(pad).area < 0.9 * pad.area:
                continue
            return layer in planes or any(v.net == net and g.covers(Point(v.at)) and pad.distance(Point(v.at)) < VIA_REACH for v in self.ctx.board.vias)
        return False

    def _add_vias(self, net: str, planes: set, jobs: list) -> None:
        """Give each job a via to ``planes`` and the trace to it from the pad of ``net``, where there is room. All places are asked at once."""
        gap = max(self.rules.clearance, self.placer.class_clearance(net)) + 0.01
        for size, drill in [(self.rules.via_size, self.rules.via_drill), *map(tuple, self.rules.alternates)]:
            jobs = [j for j in jobs if not any(v.net == net for v in j.vias)]
            if not jobs:
                return
            _step()
            rings = []
            for j in jobs:
                pad = j.pads[net]
                x0, y0, x1, y1 = pad.bounds
                j.wide = min(x1 - x0, y1 - y0)
                rings.append(_ring_points((pad.centroid.x, pad.centroid.y), size / 2 + j.wide / 2 + self.rules.clearance, VIA_REACH, 0.1))
            whose = np.repeat(np.arange(len(jobs)), [len(r[0]) for r in rings])
            xs, ys, rs = (np.concatenate(a) for a in zip(*rings))
            ok = np.zeros(len(xs), bool)
            for l in planes:
                ok |= shapely.contains_xy(self.placer.ground_fill(l, net), xs, ys)
            pts = shapely.points(xs, ys)
            for k, j in enumerate(jobs):
                i = np.flatnonzero(ok & (whose == k))
                for g, n, _ in [*j.copper, *self.near]:
                    i = i[shapely.distance(pts[i], g) >= size / 2 + (gap if n != net else self.rules.clearance)]
                for v in j.vias:
                    i = i[np.hypot(xs[i] - v.at[0], ys[i] - v.at[1]) >= v.drill / 2 + drill / 2 + self.rules.hole_to_hole]
                ok[whose == k] = False
                ok[i] = True
            if ok.any():
                ok[ok] = self.placer.legal_points(xs[ok], ys[ok], net, size, drill, self.vias, fills_give_way=True)
            for layer in {j.layer for j in jobs}:
                cand = []  # (job, point), the nearest first; a via under existing print counts as farther away
                for k, j in enumerate(jobs):
                    if j.layer == layer:
                        i = np.flatnonzero(ok & (whose == k))
                        i = i[np.argsort(rs[i] + 0.6 * self.silk[layer[0]].under(shapely.buffer(pts[i], size / 2)), kind="stable")][:80]
                        cand += [(k, x) for x in i]
                if not cand:
                    continue
                ks, i = np.array(cand).T
                start = np.array([[round(j.pads[net].centroid.x, 6), round(j.pads[net].centroid.y, 6)] for j in jobs])
                width = np.array([max(round(min(j.wide, 0.5, size), 3), self.rules.track_width) for j in jobs])
                lines = shapely.buffer(shapely.linestrings(np.stack([start[ks], np.c_[xs[i], ys[i]]], axis=1)), width[ks] / 2)
                bad, _ = self._hits(lines, layer, net, same_net_pads=False)
                for k, j in enumerate(jobs):
                    mine = np.flatnonzero(ks == k)
                    for g, n, on in j.copper:
                        if n != net and layer in on:
                            bad[mine] |= shapely.distance(lines[mine], g) < gap
                    if len(free := mine[~bad[mine]]):
                        end = (float(xs[i[free[0]]]), float(ys[i[free[0]]]))
                        on = [l for l in self.placer.cu if self.placer.ground_fill(l, net).contains(Point(end))]
                        v, t = NewVia(end, size, drill, net, self.placer.span, connects=on), NewTrack(tuple(start[k].tolist()), end, float(width[k]), layer, net)
                        j.vias.append(v)
                        j.tracks.append(t)
                        j.copper += [(_disc(v), net, set(self.placer.cu)), (_line(t).buffer(t.width / 2), net, {layer})]

    def take(self, fix: Fix) -> None:
        pads, yard = self.shapes[fix.side, int(fix.angle)]
        on = lambda g: shapely.transform(g, lambda a: a + fix.at)  # noqa: E731
        self.new += [(on(pads[k]), n, {f"{fix.side}.Cu"}) for n, k in zip(fix.nets, self.pad_of)]
        self.new += [(Point(v.at).buffer(v.size / 2), v.net, set(self.placer.cu)) for v in fix.vias]
        self.new += [(_line(t).buffer(t.width / 2), t.net, {t.layer}) for t in fix.tracks]
        self.yards[fix.side].append((on(yard), "another new capacitor"))
        bare = [on(pads[k]) for k in self.pad_of] + [_disc(v) for v in fix.vias]
        fix.printed = any(self.silk[fix.side].under(g) for g in bare)
        self.silk[fix.side].bare += bare
        self.vias += fix.vias
        self.cuts += fix.cuts

    def reason(self) -> str:
        top = [w for w, _ in self.why.most_common(4)]
        return f"there is no legal place within {STITCH_CAP_MM:g} mm; in the way: {'; '.join(top) if top else 'the board edge or a keep-out'}"


def _copies(g, xs, ys) -> np.ndarray:
    """The shape at each of these places."""
    many = np.repeat(np.array([g], dtype=object), len(xs))
    return shapely.set_coordinates(many, shapely.get_coordinates(many) + np.repeat(np.c_[xs, ys], shapely.get_num_coordinates(g), axis=0))


def _disc(v: NewVia):
    return Point(v.at).buffer(v.size / 2)


def _line(t: NewTrack) -> LineString:
    return LineString([t.start, t.end])


def _spine(g) -> tuple[list, float]:
    """A line and a width that cover a pad, for ``Mover._fill_cuts``."""
    box = list(g.minimum_rotated_rectangle.exterior.coords)
    (a, b, c) = box[:3]
    if math.dist(a, b) < math.dist(b, c):
        a, b, c = b, c, box[3]
    short, long = math.dist(b, c), math.dist(a, b)
    m = g.minimum_rotated_rectangle.centroid
    u = ((b[0] - a[0]) / long, (b[1] - a[1]) / long)
    h = max((long - short) / 2, 1e-6)
    return [(m.x - u[0] * h, m.y - u[1] * h), (m.x + u[0] * h, m.y + u[1] * h)], short * math.sqrt(2)


# ---- the plan -----------------------------------------------------------------------------------------------


@dataclass
class Plan:
    board: Path
    chosen: dict
    part: Part
    fixes: list[Fix]
    refused: list[dict]  # [{"finding", "title", "reason"}]
    shas: dict[str, str]
    models: dict[str, list]
    zones: list = field(default_factory=list)
    silk: dict = field(default_factory=dict)
    outline: object = None
    build: str | None = None
    warnings: list[str] = field(default_factory=list)
    base: SimpleNamespace | None = None  # what the next round can take over

    def to_dict(self) -> dict:
        return {"caps": [f.to_dict() for f in self.fixes], "refused": self.refused, "part": {"lib_id": self.part.lib_id, **self.part.fields}, "warnings": self.warnings}


def _shas(board: Path, sch: Schematic) -> dict[str, str]:
    files = [board, board.with_suffix(".kicad_pro"), board.with_suffix(".kicad_dru"), *sch.files]
    return {str(f): hashlib.sha1(f.read_bytes()).hexdigest() for f in files if f.exists()}


def _step(text: str = "") -> None:
    """A place to stop at, and what comes next in words for the page."""
    if run := kicad_run.current():
        run.check()
        run.step = text or run.step


def plan(board: Path, setup, only: set[str] | None = None, between: set[str] = frozenset(), bans: dict[str, list] | None = None, taken: list[NewVia] = (), ctx=None, findings=None,
         skip: set[str] = frozenset(), again: Plan | None = None, keep: list[Fix] = ()) -> Plan:
    """What can be placed for the findings in ``only`` (all without it). Writes nothing. ``between``: the findings for which the user
    asked for a capacitor between two supplies; the others are refused with "choice": "between_supplies". ``bans``: {crossing: places KiCad turned
    down}. ``taken``: vias and traces of the other fixes in the batch. ``ctx`` and ``findings``: the analysis of this very board, if there is one.
    ``skip``: crossings given up. ``again``: the last plan for the same files, of which the fixes in ``keep`` stay as they are."""
    from .analysis import build_context

    board = Path(board)
    chosen = (setup.parts or {}).get("stitch_cap")
    if not chosen:
        raise Refused("pick a stitching capacitor in Fix parts first; the tool does not choose a part for you")
    sch = Schematic(board)
    shas = _shas(board, sch)
    if again is not None and again.shas == shas:
        base, part = again.base, again.part
    else:
        keep, part = [], sc.find_part(sch, chosen)
        _step()
        tree = sexpr.parse(board.read_text())
        _step()
        if ctx is None:
            ctx = build_context(load_board(board, root=tree), setup)[0]
            _step()
            findings = check_return_via(ctx)
            _step()
            findings += check_return_gap(ctx)
        base = SimpleNamespace(ctx=ctx, findings=findings, tree=tree, models=footprints_for(board, tree, part.fields["Footprint"]), names=sch.names(_netlist(sch)),
                               placer=Placer(ctx, design_rules(ctx.board)))
    ctx, models, names = base.ctx, base.models, base.names
    todo, refused = crossings(ctx, [f for f in base.findings if only is None or f.id in only])
    spots = Spots(ctx, base.placer, models, tuple(n for *_, n in sc.facing(part)[1]), taken, read_silk(base.tree, ctx.board))
    for f in keep:
        spots.take(f)
    done = {_key(c) for f in keep for c in f.serves} | set(skip)
    todo = [c for c in todo if _key(c) not in done]
    limit, fixes = rated(chosen, part.fields), list(keep)
    no = lambda c, why: refused.append({"finding": c.finding, "title": c.title, "at": list(c.at), "reason": why})  # noqa: E731
    while todo:
        _step()
        c = todo.pop(0)
        if (why := _between_supplies(ctx, c)) and c.finding not in between:
            no(c, why)
            refused[-1]["choice"] = "between_supplies"
            continue
        v = [0.0 if n in ctx.ground_nets else volts(n) for n in c.nets]
        across = abs(v[0] - v[1]) if None not in v else None
        if limit and across is not None and across > RATED_SHARE * limit:
            no(c, f"the chosen capacitor is rated {limit:g} V, and there are {across:g} V between {ctx.name(c.nets[0])} and {ctx.name(c.nets[1])}")
            continue
        try:
            _where(sch, names, c.nets)
        except SchematicRefused as e:
            no(c, str(e))
            continue
        fix = spots.find(c, [o for o in todo if o.nets == c.nets], (bans or {}).get(_key(c), []))
        if fix is None:
            no(c, spots.reason())
            continue
        if across is None or not limit:
            fix.notes.append(f"check that the capacitor is rated for the voltage between {ctx.name(c.nets[0])} and {ctx.name(c.nets[1])}")
        if not set(c.nets) & ctx.ground_nets:
            fix.notes.append(f"it joins two supplies, {ctx.name(c.nets[0])} and {ctx.name(c.nets[1])}, as you asked; noise can pass from one to the other")
        spots.take(fix)
        fixes.append(fix)
        todo = [o for o in todo if o not in fix.serves]
    return Plan(board, chosen, part, fixes, refused, shas, models, _zone_edits(ctx.board, fixes), spots.silk, spots.placer.outline, getattr(setup, "fab_build", "") or None, base=base)


def _key(c: Crossing) -> str:
    return f"{c.finding}:{c.at[0]:.3f},{c.at[1]:.3f}"


def _zone_edits(board, fixes: list[Fix]) -> list:
    from .moves import merged_zone_edits

    cuts = [c for f in fixes for c in f.cuts]
    return merged_zone_edits(board, [SimpleNamespace(kind="via", zone=None, fill_cuts=cuts)]) if cuts else []


def _where(sch: Schematic, names: dict, nets) -> tuple[sc.Place, tuple]:
    """The sheet on which both nets can be reached by name, and how each is reached there. The root if both are known everywhere."""
    def ways(net, path):
        got = names.get(net, {})
        leaf = net.rsplit("/", 1)[-1]
        best = lambda kind, xs: min((t for k, t in xs if k == kind), key=lambda t: (t != leaf, t), default=None)  # noqa: E731
        for kind, xs in (("power", got.get("", ())), ("global", got.get("", ())), ("local", got.get(path, ()))):
            if (t := best(kind, xs)) is not None:
                return kind, t
        return None

    for n in nets:
        if n not in names:
            raise SchematicRefused(f"{n} has no name in the schematic (no label or power symbol), so a new symbol cannot be connected to it")
    reused = None
    for place in sch.places:
        got = tuple(ways(n, place.path) for n in nets)
        if all(got):
            if len(uses := sch.uses(place.sheet)) > 1:
                reused = place.sheet.file.name, len(uses)
                continue
            return place, got
    if reused:
        raise SchematicRefused(f"the net lives on the sheet {reused[0]}, which is used {reused[1]} times: a capacitor there would appear {reused[1]} times. Add it by hand")
    raise SchematicRefused(f"no sheet has both {nets[0]} and {nets[1]} by name, so the tool cannot connect one symbol to both. Lead one of them to the other's sheet first")


# ---- KiCad's word for it --------------------------------------------------------------------------------------


def _cli(args: list[str], file: Path, timeout: float = 300) -> None:
    cli = drc.kicad_cli()
    if not cli:
        raise DrcUnavailable("kicad-cli was not found; set KICAD_CLI to its path")
    out = Path(args[args.index("-o") + 1])
    try:
        r = kicad_run.run([cli, *args, str(file)], timeout)
    except (kicad_run.Stopped, kicad_run.TooLong) as e:
        raise DrcUnavailable(str(e)) from e
    if r.returncode or not out.exists():
        raise DrcUnavailable(f"KiCad failed ({(r.stderr or r.stdout).strip()[-300:] or f'it ended with code {r.returncode}'})")


_MEMO: OrderedDict[tuple, Future] = OrderedDict()  # what KiCad said about files with this content
_MEMO_LOCK = threading.Lock()
KEPT = 24  # answers: about three rounds before and after a change


def _once(key: tuple, make):
    """``make()`` the first time; whoever asks meanwhile waits for it. A failure is not kept."""
    with _MEMO_LOCK:
        got = _MEMO.get(key)
        if mine := got is None:
            got = _MEMO[key] = Future()
            while len(_MEMO) > KEPT:
                _MEMO.popitem(last=False)
        _MEMO.move_to_end(key)
    if mine:
        try:
            got.set_result(make())
        except BaseException as e:
            with _MEMO_LOCK:
                _MEMO.pop(key, None)
            got.set_exception(e)
    return got.result()


def _content(sch: Schematic, board_text: str | None, sheets: dict[Path, str]) -> str:
    """Tells apart everything KiCad reads of the project: its sheets, board, rules, and libraries of its own."""
    h, home = hashlib.sha1(), sch.board.parent
    for f, s in sch.sheets.items():
        h.update(f"{os.path.relpath(f, home)}\0{sheets.get(f, s.text)}\0".encode())
    h.update((board_text or "").encode())
    for f in (sch.board.with_suffix(".kicad_pro"), sch.board.with_suffix(".kicad_dru"), home / "sym-lib-table", home / "fp-lib-table"):
        raw = f.read_bytes() if f.exists() else b""
        h.update(raw + b"\0")
        for uri in re.findall(rb"\$\{KIPRJMOD\}/([^\")]+\.kicad_sym)", raw):
            lib = home / uri.decode(errors="replace")
            h.update(lib.read_bytes() if lib.is_file() else b"")
    return h.hexdigest()


def _netlist(sch: Schematic, sheets: dict[Path, str] | None = None) -> Netlist:
    sheets = sheets or {}

    def make():
        with kicad_run.folder("emc-net-") as x, kicad_run.label("the schematic's netlist"):
            d = Path(x)
            _cli(["sch", "export", "netlist", "--format", "kicadxml", "-o", str(d / "net.xml")], _copy_project(sch, d, None, sheets))
            try:
                return Netlist.parse((d / "net.xml").read_text())
            except (OSError, sc.ET.ParseError, AttributeError) as e:
                raise DrcUnavailable(f"KiCad's netlist could not be read ({type(e).__name__})") from e
    return _once(("net", _content(sch, None, sheets)), make)


def _report(what: str, args: list[str], file, take, limit: float = 300):
    try:
        with kicad_run.folder("emc-caps-") as x, kicad_run.label(what):
            out = Path(x) / "report.json"
            _cli([*args, "--format", "json", "--severity-all", "-o", str(out)], file(Path(x)), limit)
            return take(json.loads(out.read_text()))
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise DrcUnavailable(f"KiCad's report could not be read ({type(e).__name__})") from e


def _erc(sch: Schematic, sheets: dict[Path, str]) -> list:
    return _once(("erc", _content(sch, None, sheets)), lambda: _report("the schematic's electrical rules", ["sch", "erc"], lambda d: _copy_project(sch, d, None, sheets),
                                                                       lambda j: [(s.get("path"), v) for s in j["sheets"] for v in s["violations"]]))


PARITY = {"duplicate_footprints", "extra_footprint", "missing_footprint", "net_conflict", "footprint_symbol_mismatch", "footprint_symbol_field_mismatch",
          "footprint_filters_mismatch"}


def _parity(sch: Schematic, board_text: str, sheets: dict[Path, str]) -> list:
    """Where board and schematic differ. Everything else of the DRC is off here: ``_rules_broken`` runs it, with the project's rules."""
    from .fab_rules import _ALL_TYPES

    def project(d: Path) -> Path:
        pro = _copy_project(sch, d, board_text, sheets).with_name(sch.board.with_suffix(".kicad_pro").name)
        try:
            j = json.loads(pro.read_text())
            j["board"]["design_settings"].setdefault("rule_severities", {}).update(dict.fromkeys(set(_ALL_TYPES) - PARITY, "ignore"))
            pro.write_text(json.dumps(j))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # then all of it runs: slower, not less
        return d / sch.board.name

    return _once(("parity", _content(sch, board_text, sheets)),
                 lambda: _report("whether board and schematic agree", ["pcb", "drc", "--schematic-parity"], project, lambda j: j["schematic_parity"], kicad_run.limit(board_text)))


def _baseline(board: Path, build: str | None) -> list[dict]:
    return _once(("rules", hashlib.sha1(board.read_bytes()).hexdigest(), drc.rules_key(board), build), lambda: drc.baseline(board, build))


def _warm(sch: Schematic, build: str | None) -> None:
    """Have KiCad look at the files as they are, one run after the other, while the places are searched. ``prove`` finds the results
    or reports the failure itself."""
    try:
        text = sch.board.read_text()
        _netlist(sch), _erc(sch, {}), _parity(sch, text, {}), _baseline(sch.board, build)
    except (DrcUnavailable, SchematicRefused, OSError):
        pass


def _copy_project(sch: Schematic, d: Path, board_text: str | None, sheets: dict[Path, str]) -> Path:
    """The project in a temporary folder, with these texts in place of the files'. Returns its root sheet."""
    home = sch.board.parent
    for f, s in sch.sheets.items():
        try:
            dst = d / f.relative_to(os.path.normpath(home))
        except ValueError:
            raise DrcUnavailable(f"the sheet {f.name} lies outside the project folder, so the project could not be checked as a copy") from None
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(sheets.get(f, s.text))
    for name in (sch.board.with_suffix(".kicad_pro").name, sch.board.with_suffix(".kicad_dru").name, "sym-lib-table", "fp-lib-table"):
        if (home / name).exists():
            (d / name).write_text((home / name).read_text().replace("${KIPRJMOD}", str(home)) if name.endswith("table") else (home / name).read_text())
    if board_text is not None:
        (d / sch.board.name).write_text(board_text)
    return d / sch.root.name


def _checks(sch: Schematic, board_text: str, sheets: dict[Path, str], also=None) -> dict:
    """Netlist, ERC and the comparison of board and schematic for the project with these texts, and the result of ``also``. Two KiCads at a time."""
    with ThreadPoolExecutor(AT_ONCE) as pool:
        go = lambda f, *a: pool.submit(kicad_run.carry(f), *a)  # noqa: E731
        rest = go(also) if also else None  # the longest first
        both = go(lambda: (_netlist(sch, sheets), _erc(sch, sheets)))
        parity = go(_parity, sch, board_text, sheets)
        return {"parity": parity.result(), "net": both.result()[0], "erc": both.result()[1], "also": rest.result() if rest else None}


def netlist_changes(before: Netlist, after: Netlist, added: dict[str, dict], gone: set[str] = frozenset()) -> list[str]:
    """What differs besides the capacitors in ``added`` ({reference: {"pins": {number: net}, "path", "fields"}}) and ``gone``."""
    out = []
    for r in sorted((set(before.parts) ^ set(after.parts)) - set(added) - set(gone)):
        out.append(f"{r} {'is new' if r in after.parts else 'is missing'}")
    out += [f"{r} is still there" for r in sorted(set(gone) & set(after.parts))]
    out += [f"{r} changed" for r in sorted(set(before.parts) & set(after.parts)) if r not in added and before.parts[r] != after.parts[r]]
    ours = set(added) | set(gone)
    strip = lambda nets: {n: s for n, x in nets.items() if (s := frozenset(p for p in x if p[0] not in ours))}  # noqa: E731
    a, b = strip(before.nets), strip(after.nets)
    out += [f"the net {n} changed" for n in sorted(set(a) | set(b)) if a.get(n) != b.get(n)]
    for r, w in added.items():
        if r not in after.parts:
            out.append(f"{r} is not in the netlist")
            continue
        got = after.parts[r]
        if after.of(r) != w["pins"]:
            out.append(f"{r} is connected to {after.of(r)}, not to {w['pins']}")
        if got["path"] != [w["path"]]:
            out.append(f"{r} has the path {got['path']}, not {w['path']}")
        out += [f"{r}: the field {k} is {got['fields'].get(k)!r}, not {v!r}" for k, v in w["fields"].items()
                if k not in ("Value", "Footprint") and got["fields"].get(k, "") not in (v, "" if v == "~" else v)]
        out += [f"{r}: the {k.lower()} is {got[k.lower()]!r}, not {w['fields'][k]!r}" for k in ("Value", "Footprint") if got[k.lower()] != w["fields"][k]]
    return out


def _erc_new(before: list, after: list) -> list[str]:
    """Counted over all sheets: KiCad reports an undriven supply once, at any one of its symbols, so a new symbol can move the report."""
    ids = lambda v: frozenset(i.get("uuid") for i in v.get("items", []))  # noqa: E731
    had = {(s, v["type"], ids(v)) for s, v in before}
    count = lambda xs: Counter(v["type"] for _, v in xs if v.get("severity") == "error" and not v.get("excluded"))  # noqa: E731
    more = count(after) - count(before)
    return [f"{v['description']} ({', '.join(i.get('description', '') for i in v.get('items', []))})" for s, v in after
            if v.get("severity") == "error" and not v.get("excluded") and (s, v["type"], ids(v)) not in had and more[v["type"]] > 0]


@dataclass
class Verdict:
    ok: bool
    problems: list[str] = field(default_factory=list)  # about the schematic or the project as a whole
    bad: dict[int, str] = field(default_factory=dict)  # index of a capacitor -> the design rule it breaks
    notes: list[str] = field(default_factory=list)


def prove(sch: Schematic, board_text: str, sheets: dict[Path, str], added: dict[str, dict], gone: set[str] = frozenset(), build: str | None = None,
          own: list[dict] = ()) -> Verdict:
    """Hold the new files against KiCad, on a copy. ``own``: per capacitor {"ids": its items on the board, "at"}; without it the board's
    copper is not checked (nothing on it changed). Raises ``DrcUnavailable`` when any of it could not be checked."""
    before = _checks(sch, sch.board.read_text(), {})
    after = _checks(sch, board_text, sheets, (lambda: _rules_broken(sch.board, board_text, build, own)) if own else None)
    problems = netlist_changes(before["net"], after["net"], added, gone) + _erc_new(before["erc"], after["erc"])
    had, linked = Counter(drc._what(v) for v in before["parity"]), set(re.findall(r'\(path "([^"]+)"\)', sch.board.read_text()))
    lacking = [r for r, d in before["net"].parts.items() if r not in added and not linked & set(d["path"])]  # the user's own, not on the board yet
    problems += [f"{v['description']} ({', '.join(i.get('description', '') for i in v.get('items', []))})" for v in after["parity"]
                 if had[drc._what(v)] == 0 and not (v["type"] == "missing_footprint" and any(f" {r} (" in v["description"] for r in lacking))]
    out = Verdict(not problems, problems)
    if own:
        out.bad, out.notes = after["also"]
        out.ok &= not out.bad
    return out


def _rules_broken(board: Path, text: str, build: str | None, own: list[dict]) -> tuple[dict[int, str], list[str]]:
    from .fab_rules import DRC_TOL, _margin, new_items

    before = _baseline(board, build)
    report = drc._copy_and_run(board, text, build)
    items = [i for i in report.get("violations", []) + report.get("unconnected_items", []) if not i.get("excluded")]
    full = {t for t, n in Counter(i.get("type") for i in items if i.get("severity") == "error").items() if n >= drc.report_cap(t)}
    if full:
        raise DrcUnavailable(f"the board already breaks {', '.join(sorted(t.replace('_', ' ') for t in full))} in so many places that KiCad stops listing them, "
                             "so a new problem could go unseen")
    had: dict = {}
    for i in before:
        had[drc._what(i)] = min(had.get(drc._what(i), math.inf), _margin(i))
    opens = Counter(drc._nets(i) for i in items if i.get("type") == "unconnected_items")
    opens.subtract(Counter(drc._nets(i) for i in before if i.get("type") == "unconnected_items"))
    whose = {u: k for k, o in enumerate(own) for u in o["ids"]}
    bad, notes, near_us = {}, Counter(), Counter()
    for i in new_items(items, before):
        if _margin(i) >= had.get(drc._what(i), math.inf) - DRC_TOL or i.get("type") == "unconnected_items" and opens[drc._nets(i)] <= 0:
            continue
        hit = {whose[x["uuid"]] for x in i.get("items", []) if x.get("uuid") in whose}
        if i.get("severity") != "error":
            if i["type"] == "lib_footprint_issues":
                continue  # its library is missing here, as for the parts like it
            if hit:
                notes[i["type"]] += 1
            elif not i["type"].startswith("silk") and any(math.dist(p, o["at"]) < STITCH_CAP_MM + VIA_REACH for p in drc._places(i) for o in own):
                near_us[i["type"]] += 1
            continue
        if not hit:
            at = drc._places(i)
            near = sorted((min(math.dist(p, o["at"]) for p in at), k) for k, o in enumerate(own)) if at else []
            if not near or near[0][0] > STITCH_CAP_MM + VIA_REACH:
                raise DrcUnavailable(f"KiCad reports a new error that names none of the new capacitors: {i.get('description')}")
            hit = {near[0][1]}
        for k in hit:
            bad.setdefault(k, str(i.get("description")))
    # what names none of ours can be an old warning that KiCad words differently now: it counts only as far as there are more than before.
    # Print is told from its geometry (``Fix.printed``): KiCad picks any one spot per line, and a warning you excluded comes back with another
    more = Counter(i.get("type") for i in items) - Counter(i.get("type") for i in before)
    for t, n in near_us.items():
        if (k := min(n, more[t] - notes[t])) > 0:
            notes[t] += k
    return bad, [f"{n} new {drc._WARNING_WORDS.get(t, t.replace('_', ' '))} warning{'s' if n > 1 else ''}" for t, n in notes.items()]


# ---- the files ----------------------------------------------------------------------------------------------


def _net_node(text: str, net: str) -> list:
    m = re.search(r'^[ \t]*\(net (\d+) ' + re.escape(sc._atom(QStr(net))) + r"\)\s*$", text, re.M)
    if m:
        return ["net", m[1], QStr(net)]
    if re.search(r'^[ \t]*\(net \d+ "', text, re.M):
        raise WriteRefused(f"net {net!r} is not declared on this board")
    return ["net", QStr(net)]


def _board_with(text: str, p: Plan, caps: list[dict], places: dict[str, sc.Place], label: str) -> tuple[str, dict]:
    """The board with the capacitors on it, and what taking them away again needs."""
    vias, tracks = [v for f in p.fixes for v in f.vias], [t for f in p.fixes for t in f.tracks]
    nets = {n: _net_node(text, n) for f in p.fixes for n in f.nets}
    text, group = insert_vias(text, vias, label, tracks)
    text, zones = apply_zone_edits(text, p.zones) if p.zones else (text, {})
    numbers = [n for *_, n in sc.facing(p.part)[1]]
    nodes, unseen = [], []
    silk = {s: Silk([*x.print], [*x.bare]) for s, x in p.silk.items()}
    for f, c in zip(p.fixes, caps):
        place = places[c["sheet"]]
        nodes.append(footprint_node(p.models[f.side], f.at, f.angle, c["footprint"], c["ref"], c["path"], (place.name, place.sheet.file.name),
                                    p.part.fields, {k: nets[n] for k, n in zip(numbers, f.nets)}))
        if not place_reference(nodes[-1], silk[f.side], f.side, p.outline):
            unseen.append(c["ref"])
    end = text.rstrip().rfind(")")
    ids = " ".join(f'"{c["footprint"]}"' for c in caps)
    body = "".join(sc.dump(n, 1) for n in nodes)
    if group:
        text = text[:end] + body + text[end:]
        text = re.sub(r'(\(uuid "' + group + r'"\)\s*\(members )', lambda m: m[1] + ids + " ", text, count=1)
    else:
        group = new_id()
        text = text[:end] + body + f'\t(group "emc-advisor {label}"\n\t\t(uuid "{group}")\n\t\t(members {ids})\n\t)\n' + text[end:]
    return text, {"group": group, "items": [x.uuid for x in [*vias, *tracks]], "zones": zones, "unseen": unseen}


def _footprint_span(text: str, uid: str) -> tuple[int, int] | None:
    i = text.find(f'(uuid "{uid}")')
    a = text.rfind("\n\t(footprint ", 0, i) + 2 if i > 0 else 1
    return (a, sc._end(text, a)) if a > 1 and sc._end(text, a) > i else None


def _relink(text: str, uid: str, ref: str, path: str, sheet: tuple[str, str]) -> str:
    """The footprint named after its symbol, whatever it was before. The rest of it stays as it is."""
    span = _footprint_span(text, uid)
    if span is None:
        raise WriteRefused(f"{ref} is not on the board any more")
    fp = text[slice(*span)]
    fp = re.sub(r'(\(property "Reference" )"(?:[^"\\]|\\.)*"', lambda m: m[1] + sc._atom(QStr(ref)), fp, count=1)
    for k, v in (("sheetfile", sheet[1]), ("sheetname", sheet[0]), ("path", path)):
        line = f"({k} {sc._atom(QStr(v))})"
        if re.search(rf'\n\t\t\({k} "(?:[^"\\]|\\.)*"\)', fp):
            fp = re.sub(rf'\n\t\t\({k} "(?:[^"\\]|\\.)*"\)', lambda _: "\n\t\t" + line, fp, count=1)
        else:
            at = next(a for kind, a, _ in reversed(sc.spans(fp)) if kind == "property")
            at = sc._end(fp, at)
            fp = fp[:at] + "\n\t\t" + line + fp[at:]
    return text[: span[0]] + fp + text[span[1] :]


def _link(text: str, uid: str) -> dict | None:
    """What a footprint says about its symbol: {"ref", "path"}. None if it is not on the board."""
    if (span := _footprint_span(text, uid)) is None:
        return None
    fp = sexpr.parse(text[slice(*span)])
    return {"ref": sc.props(fp).get("Reference", ""), "path": str(value(fp, "path", "") or "")}


def _restore_point(file: Path, board: Path) -> Path:
    d = restore_dir(board)
    d.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    dst = d / f"{file.stem}-{stamp}{file.suffix}"
    k = 0
    while dst.exists():
        k += 1
        dst = d / f"{file.stem}-{stamp}-{k}{file.suffix}"
    shutil.copy2(file, dst)
    return dst


def _write(sch: Schematic, shas: dict[str, str], board_text: str | None, sheets: dict[Path, str], write_board=None) -> list[str]:
    """All files or none, each with a restore point. ``write_board(text)`` replaces the plain write where KiCad has the board open
    and must reload it; it raises if that failed."""
    board = sch.board

    def fresh():
        for f, sha in shas.items():
            if not Path(f).exists() or hashlib.sha1(Path(f).read_bytes()).hexdigest() != sha:
                raise Changed(f"{Path(f).name} changed in the meantime; nothing was written")
        if sheets:
            _closed(sch)

    fresh()
    put = write_board
    if put is None and board_text is not None:
        if lock_file(board):
            raise Refused(f"{board.name} is open in KiCad, so it was not written; close it there first")
        put = lambda t: atomic_write(board, t)  # noqa: E731
    saved = [str(make_restore_point(board))] if board_text is not None else []
    saved += [str(_restore_point(f, board)) for f in sheets]
    old_board, old = board.read_text(), {f: f.read_bytes() for f in sheets}
    fresh()
    done: list[Path] = []
    try:
        if board_text is not None:
            put(board_text)
        try:
            if sheets:
                _closed(sch)  # it may have been opened while KiCad reloaded the board
            for f, t in sheets.items():
                atomic_write(f, t)
                done.append(f)
        except BaseException:
            for f in done:
                f.write_bytes(old[f])
            if board_text is not None:
                put(old_board)
            raise
    except (OSError, WriteRefused) as e:
        raise Refused(f"writing failed ({e}); every file is as it was") from e
    return saved


def _closed(sch: Schematic) -> dict:
    st = schematic_state(sch)
    if st["state"] not in ("closed", "stale"):
        raise Refused(f"{st['why']}; save and close the schematic first")
    return st


def schematic_state(sch: Schematic) -> dict:
    """{"state": "closed" | "stale" | "open" | "unsaved", "why"}: only in the first two may a sheet be written."""
    st = sc.lock_state(sch.files)
    if st["state"] != "open" and (left := sc.autosaves(sch.files)):
        return {"state": "unsaved", "why": f"KiCad ended with unsaved changes ({left[0].name}). Open the schematic, take them or drop them, save and close it"}
    return st


# ---- accepting ------------------------------------------------------------------------------------------------


def new_state() -> dict:
    """What the setup file keeps. ``caps``: one entry each, see ``accept``; ``batches``: what taking them away again needs."""
    return {"caps": [], "batches": []}


def _next_refs(sch: Schematic, board_text: str, n: int, state: dict) -> list[str]:
    used = sch.refs() | set(re.findall(r'\(property "Reference" "([^"]+)"', board_text)) | {c["ref"] for c in state["caps"] if c["status"] != "removed"}
    top = max((int(m[1]) for r in used if (m := re.fullmatch(r"C(\d+)", r))), default=0)
    return [f"C{top + 1 + i}" for i in range(n)]


def _blocks(sch: Schematic, part: Part, caps: list[dict], names: dict) -> tuple[dict[Path, str], dict[str, sc.Block], dict]:
    """The sheets with the symbols added: ({file: text}, {place path: block}, {place path: definitions added})."""
    texts, blocks, libs = {}, {}, {}
    for path in dict.fromkeys(c["sheet"] for c in caps):
        here = [c for c in caps if c["sheet"] == path]
        place = next(p for p in sch.places if p.path == path)
        draw = [Cap(c["ref"], c["symbol"], _where(sch, names, c["nets"])[1]) for c in here]
        try:
            blocks[path] = sc.fit(part, draw, sch, place)
        except sc.NoRoom as e:
            e.sheet = path
            raise
        texts[place.sheet.file], libs[path] = sc.insert(place.sheet.text, blocks[path])
    return texts, blocks, libs


def _expected(part: Part, caps: list[dict]) -> dict[str, dict]:
    numbers = [n for *_, n in sc.facing(part)[1]]
    return {c["ref"]: {"pins": dict(zip(numbers, c["nets"])), "path": c["path"], "fields": part.fields} for c in caps}


def accept(board: Path, setup, state: dict, only: set[str] | None = None, between: set[str] = frozenset(), plan_: Plan | None = None, save=None, write_board=None, taken: list[NewVia] = (),
           writing=nullcontext) -> dict:
    """Place the capacitors for the findings in ``only``. Returns {"status": "written" | "waiting" | "nothing", "caps", "refused",
    "message", "clipboard"}.

    With the schematic closed both files are written, or neither. With it open the board gets the capacitors, their symbols wait,
    and "clipboard" holds them to paste. ``save(state)`` is called before the first write and after the last. ``writing()`` is held around
    the writing alone: not while places are searched and proved."""
    board = Path(board)
    bans: dict[str, list] = defaultdict(list)
    save = save or (lambda s: None)
    p, last, keep, dropped = plan_, None, [], []  # dropped: [(crossing, what the user reads)]
    drop = lambda c, why: dropped.append((_key(c), {"finding": c.finding, "title": c.title, "at": list(c.at), "reason": why}))  # noqa: E731
    build = getattr(setup, "fab_build", "") or None
    ahead = threading.Thread(target=kicad_run.carry(_warm), args=(Schematic(board), build), daemon=True)
    ahead.start()
    for _ in range(5):
        if p is None or p.shas != _shas(board, Schematic(board)):
            _step("Looking for places")
            p = plan(board, setup, only, between, bans, taken, skip={k for k, _ in dropped}, again=last, keep=keep)
        p.refused += [d for _, d in dropped if d not in p.refused]
        _step("KiCad checks it on a copy")
        if not p.fixes:
            return {"status": "nothing", "caps": [], "refused": p.refused, "message": "No capacitor can be placed.", "clipboard": ""}
        sch, src = Schematic(board), board.read_text()
        names = sch.names(_netlist(sch))
        places = {x.path: x for x in sch.places}
        caps = []
        for f, ref in zip(p.fixes, _next_refs(sch, src, len(p.fixes), state)):
            place, _ = _where(sch, names, f.nets)
            sym = new_id()
            caps.append({"id": f.id, "ref": ref, "symbol": sym, "footprint": new_id(), "sheet": place.path, "path": place.board_path + ("" if place.board_path == "/" else "/") + sym,
                         "nets": list(f.nets), "value": p.part.fields["Value"], "at": list(f.at), "findings": sorted({c.finding for c in f.serves}), "status": "writing", "accepted_at": time.time()})
        label = "EMC stitching capacitors"
        text, record = _board_with(src, p, caps, places, label)
        try:
            sheets, blocks, libs = _blocks(sch, p.part, caps, names)
        except sc.NoRoom as e:  # the capacitors of the other sheets can still go in
            full = {c["id"] for c in caps if c["sheet"] == e.sheet}
            for c in [c for f in p.fixes if f.id in full for c in f.serves]:
                drop(c, str(e))
            last, keep, p = p, [f for f in p.fixes if f.id not in full], None
            continue
        own = [{"at": f.at, "ids": {x.uuid for x in [*f.vias, *f.tracks]} | set(re.findall(r'\(uuid "([^"]+)"\)', text[slice(*_footprint_span(text, c["footprint"]))]))}
               for f, c in zip(p.fixes, caps)]
        v = prove(sch, text, sheets, _expected(p.part, caps), build=p.build, own=own)
        if v.problems:
            raise Refused(f"KiCad does not agree with the change on a copy, so nothing was written: {'; '.join(v.problems[:3])}")
        if v.ok:
            break
        for k, why in v.bad.items():
            for c in p.fixes[k].serves:
                bans[_key(c)].append(p.fixes[k].at)
                if len(bans[_key(c)]) >= 4:
                    drop(c, f"KiCad turned down every place that was tried: {why}")
        last, keep, p = p, [f for k, f in enumerate(p.fixes) if k not in v.bad], None
    else:
        raise Refused("no set of places passed KiCad's check together; nothing was written")
    st = schematic_state(sch)
    direct = st["state"] in ("closed", "stale")
    batch = {"id": f"s{int(time.time() * 1000)}", "at": time.time(), "caps": [c["symbol"] for c in caps], "part": dict(p.chosen), **record,
             "sheets": _records(blocks, libs, sch), "undone": None}
    for c in caps:
        c["batch"] = batch["id"]
    with writing():
        state["caps"] += caps
        state["batches"].append(batch)
        try:
            save(state)
            batch["restore"] = _write(sch, p.shas, text, sheets if direct else {}, write_board)
        except BaseException:
            state["caps"] = [c for c in state["caps"] if c not in caps]
            state["batches"].remove(batch)
            save(state)
            raise
        for c in caps:
            c["status"] = "written" if direct else "waiting"
        if not direct:
            batch["sheets"] = {}
        save(state)
    unseen = record["unseen"]
    crossed = [c["ref"] for f, c in zip(p.fixes, caps) if f.printed]
    notes = v.notes + ([f"print that is there already crosses a pad or via of {', '.join(crossed)}; the fab leaves it out there"] if crossed else []) + [x for f in p.fixes for x in f.notes] + ([f"there is no room to print {', '.join(unseen)} on the board, so {'it is' if len(unseen) == 1 else 'they are'} hidden there"] if unseen else [])
    n = len(caps)
    what = f"{n} capacitor{'s' if n != 1 else ''}"
    message = f"{what} added to the board and the schematic." if direct else f"{what} added to the board. {waiting_line(sch, state)}"
    return {"status": "written" if direct else "waiting", "caps": caps, "refused": p.refused, "notes": notes, "message": message,
            "clipboard": "" if direct else {places[k].name: sc.clipboard(b) for k, b in blocks.items()}, "paste_help": "" if direct else PASTE_HELP}


def _records(blocks: dict, libs: dict, sch: Schematic) -> dict:
    """Per sheet: the ids of what was added, the definitions added with it, and a print of the sheet as it was."""
    out = {}
    for path, b in blocks.items():
        sheet = next(p.sheet for p in sch.places if p.path == path)
        out[path] = {"ids": b.ids, "libs": libs[path], "before": _print(sheet)}
    return out


def _print(sheet: sc.Sheet) -> str:
    return hashlib.sha1("\n".join(sorted(sheet.ids)).encode()).hexdigest()


def waiting_line(sch: Schematic, state: dict) -> str:
    n = sum(c["status"] == "waiting" for c in state["caps"])
    if not n:
        return ""
    st = schematic_state(sch)
    if st["state"] == "unsaved":
        return f"{n} capacitor{'s wait' if n > 1 else ' waits'} for the schematic: {st['why']}."
    if st["state"] != "open":
        return f"{n} capacitor{'s are' if n > 1 else ' is'} not in the schematic yet."
    return f"{n} capacitor{'s wait' if n > 1 else ' waits'} for the schematic: close it, or paste {'them' if n > 1 else 'it'} and save with Ctrl/Cmd+S."


def clipboard_text(board: Path, state: dict) -> dict[str, str]:
    """{sheet: the waiting symbols as KiCad clipboard text}."""
    out: dict[str, str] = {}
    for x in to_paste(board, state):
        out[x["sheet"]] = out.get(x["sheet"], "") + x["text"]
    return out


def to_paste(board: Path, state: dict) -> list[dict]:
    """[{"sheet", "refs", "text": the waiting symbols as KiCad clipboard text}]. Each goes onto the sheet it is named for: its labels
    mean nothing on another one."""
    sch = Schematic(Path(board))
    caps = [c for c in state["caps"] if c["status"] == "waiting"]
    if not caps:
        return []
    names, out = sch.names(_netlist(sch)), []
    for path in dict.fromkeys(c["sheet"] for c in caps):
        place = next((p for p in sch.places if p.path == path), None)
        for b in _by_part(state, [c for c in caps if c["sheet"] == path]) if place else ():
            part = sc.find_part(sch, b[0])
            draw = [Cap(c["ref"], c["symbol"], _where(sch, names, c["nets"])[1]) for c in b[1]]
            block = sc.draw(part, draw, sch, place, max(math.ceil(math.sqrt(len(draw) * 2)), 1), set(sch.refs()))
            out.append({"sheet": place.name, "refs": [c["ref"] for c in b[1]], "text": sc.clipboard(block)})
    return out


def _by_part(state: dict, caps: list[dict]) -> list[tuple[dict, list[dict]]]:
    parts = {b["id"]: b["part"] for b in state["batches"]}
    out: dict[str, tuple] = {}
    for c in caps:
        part = parts[c["batch"]]
        out.setdefault(json.dumps(part, sort_keys=True), (part, []))[1].append(c)
    return list(out.values())


# ---- keeping in step ------------------------------------------------------------------------------------------


def sync(board: Path, state: dict, save=None, write_board=None, write: bool = True, writing=nullcontext) -> dict:
    """Compare the wanted state with the files, after every save and when the schematic closes. Returns {"state": see
    ``schematic_state``, "events": [{"kind", "refs", "text"}], "line"}. Kinds: "pasted", "written", "relinked", "wrong_nets", "twice",
    "gone" (offer ``restore``), "deleted", "off_board", "problem".

    It writes the waiting symbols when the schematic is closed, and the board when a footprint's reference or link differs from
    its symbol's. ``write`` False only looks. What needs an answer stays with the capacitor as "note": {"kind", "text"}, until it is settled."""
    board = Path(board)
    save = save or (lambda s: None)
    live = [c for c in state["caps"] if c["status"] in ("writing", "waiting", "written", "gone", "deleted")]
    if not live:
        return {"state": "", "events": [], "line": ""}
    sch, text = Schematic(board), board.read_text()
    st, events = schematic_state(sch), []
    was = json.dumps(state, sort_keys=True)

    def say(kind: str, caps: list[dict], t: str) -> None:
        events.append({"kind": kind, "refs": [c["ref"] for c in caps], "text": t})
        for c in caps:
            if kind in ("wrong_nets", "twice", "gone", "deleted"):
                c["note"] = {"kind": kind, "text": t}
            elif kind != "problem":
                c.pop("note", None)

    for c in live:
        if "twins" in c and not any(sch.find(x) for x in c["twins"]):  # the second copy is gone
            c.pop("twins")
            c.pop("note", None)
    for c in live:
        if c["status"] == "writing":  # the advisor ended while it wrote: the files tell how far it came
            c["status"] = "written" if sch.find(c["symbol"]) else "waiting"
    gone = [c for c in live if _link(text, c["footprint"]) is None]
    for c in gone:
        c["status"] = "removed" if sch.find(c["symbol"]) is None else c["status"]
    if gone:
        say("off_board", gone, f"{_refs(gone)} {'is' if len(gone) == 1 else 'are'} not on the board any more")
    live = [c for c in live if c not in gone]
    lost = [c for c in live if sch.find(c["symbol"]) is None]
    if [c for c in live if c["status"] in ("waiting", "gone", "deleted") and c not in lost] or [c for c in lost if c["status"] == "waiting"]:
        unknown = [c for c in live if c["status"] in ("waiting", "gone", "deleted")]
        try:
            _find_pasted(sch, text, unknown, say)
        except DrcUnavailable as e:  # without this, a pasted symbol could be written a second time
            say("problem", unknown, f"whether {_refs(unknown)} {'is' if len(unknown) == 1 else 'are'} in the schematic could not be checked: {e}")
            return {"state": st["state"], "events": events, "line": waiting_line(sch, state)}
    _find_missing(sch, state, [c for c in live if c["status"] == "written" and sch.find(c["symbol"]) is None], say)
    waiting = [c for c in live if c["status"] == "waiting"]
    if write:
        for _, caps in _by_part(state, waiting) if st["state"] in ("closed", "stale") else ():
            try:
                _write_waiting(sch, state, caps, save, write_board, writing)
                say("written", caps, f"{_refs(caps)} added to the schematic")
                sch, text = Schematic(board), board.read_text()
            except (SchematicRefused, WriteRefused, DrcUnavailable) as e:
                say("problem", caps, f"{_refs(caps)} could not be added to the schematic: {e}")
        _follow(sch, text, [c for c in live if c["status"] == "written"], say, write_board, writing)
    if json.dumps(state, sort_keys=True) != was:
        save(state)
    return {"state": st["state"], "events": events, "line": waiting_line(sch, state)}


def _refs(caps: list[dict]) -> str:
    r = [c["ref"] for c in caps]
    return r[0] if len(r) == 1 else ", ".join(r[:-1]) + " and " + r[-1]


def _find_pasted(sch: Schematic, text: str, caps: list[dict], say) -> None:
    """Symbols that were pasted (or came back by Undo in KiCad). By id first. Pasting gives a symbol a new id only if its reference
    was in use, and then a new reference too: so without the id, the reference must match, or have been taken by another part."""
    net = _netlist(sch)
    known = set(re.findall(r'\(path "([^"]+)"\)', text))  # symbols that have a footprint
    where = {p: r for r, d in net.parts.items() for p in d["path"]}
    free = {r: d for r, d in net.parts.items() if not set(d["path"]) & known}
    found, wrong = [], []
    for c in caps:
        if c.pop("misplaced", None):
            c.pop("note", None)

    def take(c, ref, path):
        nets = set(net.of(ref).values())
        if nets != set(c["nets"]):
            wrong.append((c, ref, nets))
            return
        c["ref"], c["path"], c["symbol"] = ref, path, path.rsplit("/", 1)[-1]
        place, _ = sch.find(c["symbol"])
        c["sheet"], c["status"] = place.path, "written"
        free.pop(ref, None)
        found.append(c)

    for c in caps:
        if ref := next((r for p, r in where.items() if p.endswith("/" + c["symbol"])), None):
            take(c, ref, next(p for p in net.parts[ref]["path"] if p.endswith("/" + c["symbol"])))
    left = [c for c in caps if c not in found and not any(c is w[0] for w in wrong) and c["status"] == "waiting"]
    like = lambda c, d, r: d["value"] == c["value"] and set(net.of(r).values()) == set(c["nets"])  # noqa: E731
    for c in left:
        if c["ref"] in free and like(c, free[c["ref"]], c["ref"]):
            take(c, c["ref"], free[c["ref"]]["path"][0])
    left = [c for c in left if c not in found]
    for nets in {tuple(c["nets"]) for c in left}:
        mine = [c for c in left if tuple(c["nets"]) == nets and c["ref"] in net.parts]  # its reference went to another part
        new = [r for r, d in free.items() if r.startswith("C") and mine and like(mine[0], d, r)]
        if mine and len(new) == len(mine):
            for c, r in zip(mine, sorted(new, key=_natural)):
                take(c, r, free[r]["path"][0])
    if found:
        say("pasted", found, f"{_refs(found)} found in the schematic")
    for c, ref, nets in wrong:
        say("wrong_nets", [c], f"{ref} is in the schematic but joins {' and '.join(sorted(nets)) or 'nothing'}, not {' and '.join(c['nets'])}. Was it pasted on another sheet?")
        c["status"] = "waiting"
        c["misplaced"] = True
    if found:
        twins = [r for r, d in free.items() if any(like(c, d, r) for c in found)]
        if twins:
            say("twice", found, f"{', '.join(sorted(twins, key=_natural))} join the same nets and have no footprint: a second copy, if you pasted twice")
            for c in found:
                c["twins"] = [free[r]["path"][0].rsplit("/", 1)[-1] for r in twins]


def _natural(r: str):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", r)]


def _find_missing(sch: Schematic, state: dict, caps: list[dict], say) -> None:
    """Symbols that were in the schematic and are not any more. If the sheet is back to what it was before they came, an old state was
    saved over them. If only part of what came with them is gone, someone took it out. Otherwise it cannot be told: ask."""
    batches = {b["id"]: b for b in state["batches"]}
    old, cut, unclear = [], [], []
    for c in caps:
        rec = batches.get(c["batch"], {}).get("sheets", {}).get(c["sheet"])
        sheet = next((p.sheet for p in sch.places if p.path == c["sheet"]), None)
        if rec and sheet and _print(sheet) == rec["before"]:
            old.append(c)
        elif rec and sheet and set(rec["ids"]) & sheet.ids:
            cut.append(c)
        else:
            unclear.append(c)
    for c in old + unclear:
        c["status"] = "gone"
    for c in cut:
        c["status"] = "deleted"
    if old:
        say("gone", old, f"{_refs(old)} {'is' if len(old) == 1 else 'are'} gone, and the sheet is as it was before: an older state was saved over it, or the whole block was deleted. Add again?")
    if unclear:
        say("gone", unclear, f"{_refs(unclear)} {'is' if len(unclear) == 1 else 'are'} not in the schematic any more. Add again, or was that on purpose?")
    if cut:
        say("deleted", cut, f"{_refs(cut)} {'was' if len(cut) == 1 else 'were'} deleted from the schematic; the footprint is still on the board")


def restore(state: dict, refs: list[str], save=None) -> None:
    """The user wants these back: the next ``sync`` writes them when the schematic is closed."""
    for c in state["caps"]:
        if c["ref"] in refs and c["status"] in ("gone", "deleted"):
            c["status"] = "waiting"
            c.pop("note", None)
    if save:
        save(state)


def _write_waiting(sch: Schematic, state: dict, caps: list[dict], save, write_board, writing) -> None:
    """Plan the symbols (all of one part) anew on the sheets as they are now, prove them and write them."""
    if any(c.get("misplaced") for c in caps):
        raise Refused("one of them is in the schematic with other nets; move it to its own sheet or delete it there, then save")
    text, old_text = sch.board.read_text(), sch.board.read_text()
    shas = _shas(sch.board, sch)
    names = sch.names(_netlist(sch))
    taken = sch.refs() | {r for r in re.findall(r'\(property "Reference" "([^"]+)"', text) if r not in {c["ref"] for c in caps}}
    fresh = [dict(c) for c in caps]
    for c, ref in zip([c for c in fresh if c["ref"] in taken], _next_refs(sch, text, len(fresh), state)):
        c["ref"] = ref  # someone else has it by now; the board follows
    by = {p.path: p for p in sch.places}
    for c in fresh:
        place, _ = _where(sch, names, c["nets"])
        c["sheet"], c["path"] = place.path, place.board_path + ("" if place.board_path == "/" else "/") + c["symbol"]
        if _link(text, c["footprint"]) != {"ref": c["ref"], "path": c["path"]}:
            text, c["linked"] = _relink(text, c["footprint"], c["ref"], c["path"], (place.name, place.sheet.file.name)), True
    part = sc.find_part(sch, _by_part(state, fresh)[0][0])
    sheets, blocks, libs = _blocks(sch, part, fresh, names)
    v = prove(sch, text, sheets, _expected(part, fresh))
    if not v.ok:
        raise Refused(f"KiCad does not agree with the change on a copy: {'; '.join(v.problems[:3])}")
    records = _records(blocks, libs, sch)
    with writing():
        saved = _write(sch, shas, text if text != old_text else None, sheets, write_board)
        for c, f in zip(caps, fresh):
            c.update(f, status="written")
        for b in state["batches"]:
            if any(c["batch"] == b["id"] for c in fresh):
                for path, r in records.items():
                    b.setdefault("sheets", {})[path] = r
                b["restore"] = b.get("restore", []) + saved
        save(state)


def _follow(sch: Schematic, text: str, caps: list[dict], say, write_board, writing) -> None:
    """The board takes over each symbol's reference and link: after a paste, a new annotation, or an "Update PCB" that cut the link."""
    new, changed = text, []
    for c in caps:
        got = sch.find(c["symbol"])
        if got is None:
            continue
        place, sym = got
        ref, path = sch.ref(place, sym), place.board_path + ("" if place.board_path == "/" else "/") + c["symbol"]
        c["ref"], c["path"] = ref, path
        have = _link(new, c["footprint"])
        if have and have != {"ref": ref, "path": path}:
            new = _relink(new, c["footprint"], ref, path, (place.name, place.sheet.file.name))
            c["linked"] = True  # by the tool: feed.py tells it from an edit of the user
            changed.append(c)
    if not changed:
        return
    if len(set(p := re.findall(r'\n\t\t\(path "([^"]+)"\)', new))) != len(p) and len(set(q := re.findall(r'\n\t\t\(path "([^"]+)"\)', text))) == len(q):
        say("problem", changed, f"{_refs(changed)}: another footprint is already linked to the symbol; run Update PCB from Schematic and look at both")
        return
    try:
        with writing():
            sha = hashlib.sha1(sch.board.read_bytes()).hexdigest()
            if sch.board.read_text() != text:
                raise Changed(f"{sch.board.name} was saved in the meantime")
            _write(sch, {str(sch.board): sha}, new, {}, write_board)
        say("relinked", changed, f"{_refs(changed)}: the footprint on the board follows its symbol")
    except (Refused, WriteRefused) as e:
        say("problem", changed, f"{_refs(changed)}: the footprint could not be linked to its symbol: {e}")


# ---- taking away ------------------------------------------------------------------------------------------------


def undo(board: Path, state: dict, batch: str, save=None, write_board=None, writing=nullcontext) -> dict:
    """Take a batch of capacitors out of both files, or out of neither. Later work stays. Returns {"left": what was not found}."""
    board = Path(board)
    b = next((x for x in state["batches"] if x["id"] == batch), None)
    if b is None or b.get("undone"):
        raise Refused("there is no such batch, or it was undone already")
    caps = [c for c in state["caps"] if c["batch"] == batch and c["status"] != "removed"]
    sch = Schematic(board)
    shas, text, left = _shas(board, sch), board.read_text(), []
    sheets: dict[Path, str] = {}
    gone = set()
    for place in sch.places:
        rec = b.get("sheets", {}).get(place.path, {})
        ids = {c["symbol"] for c in caps} | set(rec.get("ids", ()))
        if not ids & place.sheet.ids:
            continue
        gone |= {sch.ref(place, s) for s in children(place.sheet.tree, "symbol") if ident(s) in {c["symbol"] for c in caps}}
        ids |= _pasted_with(place, [c for c in caps if c["symbol"] in place.sheet.ids])
        new, _ = sc.remove(place.sheet.text, ids & place.sheet.ids, rec.get("libs", []))
        sheets[place.sheet.file] = new
    if sheets:
        _closed(sch)
    text, n = remove_items(text, b["items"], None)
    left += [f"{len(b['items']) - n} vias or traces"] if n < len(b["items"]) else []
    for c in caps:
        if span := _footprint_span(text, c["footprint"]):
            text = sc._cut(text, *span)
        else:
            left.append(c["ref"])
    text = _drop_group(text, b["group"])
    text, zones = restore_zones(text, b["zones"])
    left += [f"the fill of {len(zones)} pour{'s' if len(zones) > 1 else ''} (press B in KiCad)"] if zones else []
    if wrong := netlist_changes(_netlist(sch), _checks(sch, text, sheets)["net"], {}, gone):
        raise Refused(f"taking them out would change more than these capacitors, so nothing was written: {'; '.join(wrong[:3])}")
    with writing():
        _write(sch, shas, text, sheets, write_board)
        for c in caps:
            c["status"] = "removed"
            c.pop("note", None)
        b["undone"] = {"at": time.time(), "left": left}
        b["zones"] = {}
        if save:
            save(state)
    return {"left": left}


def _drop_group(text: str, uid: str) -> str:
    i = text.find(f'(uuid "{uid}")') if uid else -1
    a = text.rfind("\n\t(group ", 0, i) + 2 if i > 0 else 1
    return sc._cut(text, a, sc._end(text, a)) if a > 1 and sc._end(text, a) > i else text


def _pasted_with(place: sc.Place, caps: list[dict]) -> set[str]:
    """What hangs on nothing but these symbols: pasting gave it new ids, so it is found by its place."""
    tree, out = place.sheet.tree, set()
    ours = {c["symbol"] for c in caps}
    ends = defaultdict(list)  # point -> [(id, kind)]
    for n in tree[1:]:
        if not isinstance(n, list):
            continue
        if n[0] == "wire":
            for c in children(child(n, "pts"), "xy"):
                ends[sc._pt(*c[1:3])].append((ident(n), "wire"))
        elif n[0] in sc._LABELS:
            ends[sc._pt(*child(n, "at")[1:3])].append((ident(n), "label"))
        elif n[0] == "symbol" and (lib := sc.lib_of(place.sheet, n)):
            for p in sc.pins_of(lib, int(value(n, "unit", 1))):
                ends[sc._pt(*sc._turn(*p["at"], n))].append((ident(n), "ours" if ident(n) in ours else "power" if sc.is_power(lib) and p["type"] == "power_in" else "part"))
    todo = [p for p, xs in ends.items() if any(k == "ours" for _, k in xs)]
    for start in todo:
        seen, stack, items = {start}, [start], {}
        while stack:
            for i, k in ends[stack.pop()]:
                items[i] = k
                if k == "wire":
                    for q, xs in ends.items():
                        if q not in seen and (i, "wire") in xs:
                            seen.add(q)
                            stack.append(q)
        if "part" not in items.values():
            out |= {i for i, k in items.items() if k != "ours"}
    others = [n for n in children(tree, "text") if str(n[1]) == sc.HEADING]
    blocks = shapely.MultiPoint([sc._pt(*child(n, "at")[1:3]) for n in children(tree, "symbol") if ident(n) in ours])
    if len(others) == 1 and not blocks.is_empty and blocks.distance(Point(sc._pt(*child(others[0], "at")[1:3]))) < 30:
        out.add(ident(others[0]))
    return out
