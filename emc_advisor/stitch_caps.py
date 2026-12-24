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
import heapq
import itertools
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
from copy import copy, deepcopy
from dataclasses import dataclass, field, fields, replace
from functools import cached_property, lru_cache
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import shapely
import shapely.affinity
from shapely.geometry import LineString, Point
from shapely.ops import unary_union

from . import barrier, drc, isolation, kicad_run, sexpr
from . import schematic as sc
from .board import Track, Via, _parse_footprint, _rot, _valid_polys, arc_points, load_board
from .checks import (STITCH_CAP_MM, _guessed, check_connector, check_edge_decap, check_hot_loop, check_io_ground, check_return_gap, check_return_via,
                     check_switch_node, layer_change_needs)
from .compare import made_worse
from .drc import DrcUnavailable
from .fixes import NewTrack, NewVia, Placer, _um, design_rules
from .isolation import RATED_SHARE, volts
from .moves import FillCut
from .pour_room import AROUND_MM, KEEP_SHARE, LEAST_LEFT_MM, WIDE_MM, lost_there, narrowed, narrower_words
from .roles import PLANE_GAP_ROLES, is_connector
from .schematic import Cap, Netlist, Part, Schematic, SchematicRefused, ident, new_id
from .sexpr import QStr, child, children, value
from .writer import WriteRefused, _n, apply_zone_edits, atomic_write, insert_vias, lock_file, make_restore_point, remove_items, restore_dir, restore_zones

REACH = STITCH_CAP_MM - 0.05  # from the crossing to the middle of the capacitor
VIA_REACH = 1.6  # own choice: from a pad's middle to its via; longer, and the via's path outweighs the capacitor
AT_ONCE = 2  # KiCads running side by side; each uses several cores already
NEAR_VIA = 0.7  # mm: how far out from the nearest place for a via the first look goes
NEAR_MM = 2.0  # own choice: a pour of the net on another layer counts if it fills most of the circle this wide round the place
CLEARLY = 0.8  # own choice: what a refill leaves of a way narrower than 1 mm; less than that is refused
BATCH = 12  # places looked at together: more at once waste work when an early one is good
OTHERS, TRIED = 12, 3  # own choice: places found in place of one that makes something else worse, and how many of them are measured (1.5 s each on a dense four-layer board)
STARVED = 1.5  # own choice: a pad that may hang on too few thermal spokes counts like so many mm of distance
LOST = 2.0, 1.5  # own choice: a mm of fast trace that loses its plane counts like so many mm of distance, up to this much in all
OUTLINE_SHARE = 0.8  # own choice: only a "part" over this much of the board can be a mere outline
SCREW_MM = 2.0  # own choice: a pad with a hole of this or more is for a screw
COVER = re.compile(r"shield|cover|lid\b|heat.?sink", re.I)
HEAD = 2.0  # own choice: a screw's head takes this many times its hole, on both sides of the board (M3: 6.4 mm)
AROUND = 4.0  # own choice, mm: a fast net that comes this close to a capacitor can lose plane to its vias and pads


class Refused(SchematicRefused):
    """Nothing was written, and why."""


class Unseen(Refused):
    """Nothing was written: the user has to see ``plan`` first."""

    def __init__(self, why: str, plan: "Plan"):
        super().__init__(why)
        self.plan = plan


class SavedFirst(Refused):
    """KiCad had unsaved edits and saved them right before the write, so the file is no longer the one that was checked. The caller may start again."""


class OfferChanged(Refused):
    """The save changed what was offered: ``changed`` is [{"finding", "title", "what": "gone" | "place" | "worse", "text"}]."""

    def __init__(self, changed: list[dict]):
        super().__init__("KiCad saved your edits first. They change the offer, so nothing was added: " + ". ".join(c["text"] for c in changed))
        self.changed = changed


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
            told = x if f.check == "return_via" else x.get("reference_change") or {}
            if not set(pair) & ctx.ground_nets and told.get("to_ground") == []:  # the finding proposes no capacitor at all
                refuse(f, f"{ctx.name(pair[0])} and {ctx.name(pair[1])} share no ground that is certain, or one may carry a high voltage: keep the signal over one plane")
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
            "Better reroute the trace so that it stays over one plane, or add two capacitors by hand, one from each supply to the same ground")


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
    there = [fp for fp in children(tree, "footprint") if fp[1] == name and not any(True for _ in children(fp, "zone"))]
    for fp in sorted(there, key=_own_marks):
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


# what is said of one part on the board, not of its kind: a copy takes these from its own symbol
MARKS = {"dnp", "exclude_from_bom", "exclude_from_pos_files", "board_only"}
SETTINGS = {"clearance", "solder_mask_margin", "solder_paste_margin", "solder_paste_ratio", "solder_paste_margin_ratio", "zone_connect", "thermal_gap", "thermal_width",
            "thermal_bridge_width"}


def _own_marks(fp: list) -> tuple[int, int]:
    """How much is set for this one part alone. The one with the least is the best to copy."""
    return len(MARKS & {str(a) for a in child(fp, "attr") or []}), sum(isinstance(c, list) and c[0] in SETTINGS for n in [fp, *children(fp, "pad")] for c in n)


def _marks(part: Part) -> list[str]:
    """What the new symbol says about its footprint. It is never marked "do not populate" (``schematic._symbol``)."""
    return [] if value(part.lib, "in_bom", "yes") != "no" else ["exclude_from_bom"]


def _angle(node: list) -> float:
    at = child(node, "at")
    return float(at[3]) if at and len(at) > 3 and re.match(r"-?[\d.]", str(at[3])) else 0.0


def footprint_node(model: list, at, angle: float, uid: str, ref: str, path: str, sheet: tuple[str, str], fields: dict[str, str], nets: dict[str, list],
                   marks: list[str] = ()) -> list:
    """A copy of ``model`` at a new place. ``nets``: {pad number: its net node}. Texts and pads store their angle on the board, not
    on the part, so they turn along. What the model's own symbol said of it ("do not populate") stays behind; ``marks`` is what the new one says."""
    turn = angle - _angle(model)
    fp = [c for c in deepcopy(model) if not (isinstance(c, list) and c[0] in ("path", "sheetname", "sheetfile", "locked", "uuid", "tstamp", "at", "tedit", "placed", "component_classes", "variant"))
          and c not in ("locked", "placed")]
    fp = [[*(a for a in c if a not in MARKS), *marks] if isinstance(c, list) and c[0] == "attr" else c for c in fp]
    fp = [c for c in fp if c != ["attr"]]
    if marks and child(fp, "attr") is None:
        fp.append(["attr", *marks])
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
    lost: float = field(default=0.0, kw_only=True)  # mm of fast traces that run where a plane gives way to it
    distance: float  # to the farthest crossing it serves
    vias: list[NewVia]
    tracks: list[NewTrack]
    cuts: list
    notes: list[str] = field(default_factory=list)
    worse: list[str] = field(default_factory=list)  # what the advisor would report anew or as worse with it on the board
    rating: str = ""  # the voltage across it and what the part has to stand, always shown
    loop: dict | None = None  # for a loop's capacitor (loop_caps.py): the loop before and after
    printed: bool = False  # print that is there already crosses one of its pads or vias
    keeps: str = ""  # how wide a way each pour keeps that gives way to it
    gaps: list = field(default_factory=list)  # what a refill takes from the pours of its own nets: the thermal gaps round its pads
    measured: bool = False  # ``keeps`` is what KiCad's own refill left
    starved: str = ""  # the net of a pad that a refilled pour may reach with too few thermal spokes, as estimated here

    def said(self, ctx) -> list[str]:
        """What to know about it besides ``worse``."""
        return [*([f"{'with every pour filled again' if self.measured else 'the pours give way; only an estimate on the fills as saved, after a refill it can be clearly less'}: {self.keeps}"] if self.keeps else []), *self.notes,
                *([f"after a refill (B) its pad on {ctx.name(self.starved)} may get too few thermal spokes; that is an estimate, KiCad has not checked it yet"] if self.starved else [])]

    @property
    def id(self) -> str:
        return hashlib.sha1("|".join([*self.nets, *sorted(f"{c.finding}:{c.at[0]:.3f},{c.at[1]:.3f}" for c in self.serves)]).encode()).hexdigest()[:12]

    def to_dict(self, ctx=None) -> dict:
        return {"id": self.id, "nets": list(self.nets), "at": list(self.at), "angle": self.angle, "side": self.side, "distance_mm": round(self.distance, 2),
                "findings": sorted({c.finding for c in self.serves}), "serves": [{"signal": c.signal, "at": list(c.at), "via": c.via} for c in self.serves],
                "vias": [v.to_dict() for v in self.vias], "tracks": [t.to_dict() for t in self.tracks], "worse": self.worse, "notes": [*self.worse, *(self.said(ctx) if ctx else self.notes)], "rating": self.rating, **({"loop": self.loop} if self.loop else {})}


def outlines(board, side: str) -> set[str]:
    """The names of the "parts" on this side that are only the outline of something the board belongs to, a motor for instance: they cover nearly
    the whole board, more than half of the parts stand in them, and all they are fixed by is screws. A shield can or a module with parts
    beneath it is a body: it has ordinary pads, covers only a part of the board, or says by its name what it is. In doubt, a body."""
    if board.outline is None:
        return set()
    parts = [(shapely.box(*f.bbox), f) for f in board.footprints if f.bbox and f.side == side]
    out = set()
    for g, f in parts:
        if any((p.drill or 0) < SCREW_MM for p in f.pads) or COVER.search(f"{f.value} {f.lib_id}"):
            continue
        if g.intersection(board.outline).area < OUTLINE_SHARE * board.outline.area:
            continue
        if sum(o is not f and g.contains(h) for h, o in parts) > (len(parts) - 1) / 2:
            out.add(f.ref)
    return out


def _bodies(board, side: str) -> list[tuple]:
    """The boxes of the parts on this side; of an outline (see ``outlines``) only the pads. A connector without a courtyard takes the room
    it is drawn with: its shell lies on the board beside its pads."""
    drawn = outlines(board, side)
    room = lambda f: [shapely.box(*f.drawn)] if f.drawn and is_connector(f) else []  # noqa: E731
    return [x for f in board.footprints if f.bbox and f.side == side
            for x in ([(p.poly, f.ref) for p in f.pads] if f.ref in drawn else [(shapely.box(*shapely.total_bounds([shapely.box(*f.bbox), *room(f), *(p.poly for p in f.pads)])), f.ref)])]


def _solid(board, side: str) -> list[tuple]:
    """What is in the way of a body though no part of this side stands there: screw heads, the pins of parts on the other side, and unplated holes
    of any part (a peg goes through them, and no pad can lie on one)."""
    out = []
    for fp in board.footprints:
        if fp.prefix in ("H", "MH") or "mountinghole" in fp.lib_id.lower().replace("_", ""):
            holes = [(p.center, p.drill) for p in fp.pads if p.drill] + [(at, 2 * r) for at, r in fp.holes]
            out += [(Point(at).buffer(HEAD * d / 2), f"the screw at {fp.ref}") for at, d in holes if d >= 1.5]
            continue
        out += [(Point(at).buffer(r), f"a hole of {fp.ref}") for at, r in fp.holes]
        if fp.side != side:
            out += [(p.poly, fp.ref) for p in fp.pads if p.drill]
    for g, _ in out:
        shapely.prepare(g)
    return out


class _Cut(FillCut):
    """A cut that works out its shape once: every later place near it asks for that again."""

    def geom(self):
        if "_geom" not in self.__dict__:
            self.__dict__["_geom"] = super().geom()
        return self.__dict__["_geom"]


def _as_one(cuts: list) -> _Cut:
    return _Cut(**{f.name: getattr(cuts[0], f.name) for f in fields(FillCut)} | {"rings": [r for c in cuts for r in c.rings]})


def _by_pour(cuts: list) -> list[_Cut]:
    """What is taken from the pours of one net on one layer, as one cut."""
    by: dict[tuple, list] = defaultdict(list)
    for c in cuts:
        by[c.net, c.layer].append(c)
    return [_as_one(cs) for cs in by.values()]


class _Smooth:
    """The pours for ``pour_room.Room`` without their corners finer than 0.01 mm: on a dense board these take most of the time, and a new capacitor is measured
    at many places."""

    def __init__(self, mover):
        self.mover, self.ctx, self.all_zones, self._fills = mover, mover.ctx, mover.all_zones, {}

    def _zone_fill(self, z, layer: str) -> tuple:
        if (key := (id(z), layer)) not in self._fills:
            fill, terms = self.mover._zone_fill(z, layer)
            fill = fill.simplify(0.01)
            shapely.prepare(fill)
            self._fills[key] = fill, terms
        return self._fills[key]


class Spots:
    """Finds places for the capacitor. What it places is an obstacle for the next one."""

    reach = REACH  # from the middle of what is asked for to the middle of the capacitor
    via_reach = VIA_REACH
    vias_each = 1  # vias per pad, as far as there is room
    wide_ways = True  # a pour gives way only where it keeps a wide enough way (``pour_room.Room``)

    def __init__(self, ctx, placer: Placer, models: dict[str, list], pad_of: tuple[str, str], taken: list = (), silk: dict | None = None):
        from .moves import Mover
        from .pour_room import Room

        self.ctx, self.placer, self.rules = ctx, placer, placer.rules
        if getattr(placer, "_mover", None) is None:
            placer._mover = Mover(ctx, placer)
        self.mover, self.pad_of = placer._mover, pad_of  # pad numbers for (upper net, lower net)
        self.room, self.smooth = Room(ctx, self.mover, careful=False), Room(ctx, self.mover.__dict__.setdefault("_smooth", _Smooth(self.mover)), careful=False)
        self.narrow = Counter()  # why it refused places that were free
        self._said = self.mover.__dict__.setdefault("_said", {})  # what the pours said
        self._refusers: dict[tuple, tuple] = {}  # for each middle of a search: the pours that refused places for too narrow a way, and the layers on which one could not give way at all
        self._tight, self._stubborn = Counter(), Counter()  # those of this search
        b = ctx.board
        self.shapes, self.models = {}, models
        self.through = False  # its pads go through the board: they are copper on every layer
        for side, model in models.items():
            for angle in (0, 90, 180, 270):
                node = footprint_node(model, (0, 0), angle, "", "", "", ("", ""), {}, {})
                fp = _parse_footprint(node, b.copper_layers, {})
                self.shapes[side, angle] = {p.number: p.poly for p in fp.pads}, shapely.box(*fp.bbox)
                self.through |= any(p.drill for p in fp.pads)
        self.yards = {s: _bodies(b, s) for s in "FB"}
        areas = [(z.outline, z.layers, z.bans) for z in b.zones if z.keepout and z.outline is not None] + b.part_keepouts
        self.solid = {s: _solid(b, s) for s in "FB"}
        self.traces = {}  # per layer: the traces, and a tree of them
        for l in (b.copper_layers[0], b.copper_layers[-1]):
            on = [t for ts in ctx.tracks_by_net.values() for t in ts if t.layer == l]
            self.traces[l] = on, shapely.STRtree([t.line for t in on])
        self.only: tuple | None = None  # (side, angle, place): look at this one alone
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
        self.near, self.vias, self.cuts, self.gaps = [], vias, [], []
        for g in (placer.outline, placer.inner(0.0)):
            if g is not None:
                shapely.prepare(g)
        self.why: Counter = Counter()

    MASK_WORDS = "an opening in the solder mask that is no pad's"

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
            gi, hi = p.hole_tree.query(geoms, predicate="dwithin", distance=self.rules.hole_clearance + float(p._hole_asks.max(initial=0.0)) + max(r for _, r in p.holes))
            for g, h in zip(gi, hi):
                c, r = p.holes[int(h)]
                if not bad[g] and geoms[g].distance(Point(c)) < r + max(self.rules.hole_clearance, float(p._hole_asks[int(h)])):
                    bad[g], who[int(g)] = True, "a hole"
        if p.outline is not None:
            out = ~shapely.covers(p.inner(0.0), geoms)
            who.update({int(g): "the board edge" for g in np.flatnonzero(out & ~bad)})
            bad |= out
        wall = barrier.keep_out(self.ctx, net)
        for area, word in ((wall, "a possible isolation gap"), (self.no_pads[layer[0]] if same_net_pads and layer[0] in self.no_pads else p.no_tracks[layer], "a keep-out"),
                           (p.mask_on[layer], self.MASK_WORDS)):  # a pad or a track there would lie bare in an opening made for something else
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

    def find(self, c: Crossing, others: list[Crossing], banned: list[tuple], many: list | None = None) -> Fix | None:
        """The best place for a capacitor at ``c``. One that also serves some of ``others`` (same two nets) is preferred.
        ``many``: a list that gets up to ``OTHERS`` different places, about the best first; the widths that pours keep there are still to be asked (``_keeps``)."""
        self.why, self.narrow = Counter(), Counter()
        self._tight, self._stubborn = self._refusers.setdefault(tuple(c.at), (Counter(), Counter()))
        self.near = [n for n in self.new if n[0].distance(Point(c.at)) < 3 * self.reach]
        k = np.arange(-self.reach, self.reach + 1e-6, 0.2)
        X, Y = (a.ravel() for a in np.meshgrid(k, k))
        far = np.hypot(X, Y)
        X, Y, far = (a[far <= self.reach] for a in (X, Y, far))
        X, Y = np.round(c.at[0] + X, 3), np.round(c.at[1] + Y, 3)
        if self.only:
            X, Y = (np.array([v]) for v in self.only[2])
        near = {i: np.hypot(X - o.at[0], Y - o.at[1]) for i, o in enumerate(others)}
        self.fast = [(t.layer, t.line, t.width) for n, ts in self.ctx.tracks_by_net.items() if self.ctx.role(n) in PLANE_GAP_ROLES for t in ts if t.line.distance(Point(c.at)) < self.reach + AROUND]
        good = []
        for (side, angle), (pads, yard) in self.shapes.items():
            if self.only and (side, angle) != self.only[:2]:
                continue
            _step()
            move = lambda g: _copies(g, X, Y)  # noqa: E731
            rank = self._rank(c, side, angle, X, Y)
            boxes, bad = move(yard), ~np.isfinite(rank)
            for x, y in banned:
                bad |= np.hypot(X - x, Y - y) < 0.3
            under = move(unary_union([pads[k] for k in self.pad_of]).convex_hull)
            self._body(side, boxes, bad, self._off(c), under, c.nets)  # a trace of another net would run between its pads
            for net, number in zip(c.nets, self.pad_of):
                left = np.flatnonzero(~bad)
                if len(left):
                    for layer in self._layers(side):
                        hit, who = self._hits(move(pads[number])[left], layer, net)
                        self.why.update(who[int(g)] for g in np.flatnonzero(hit & ~bad[left]) if int(g) in who)
                        bad[left[hit]] = True
                    if self.through:  # its pins come out under the parts of the other side
                        other = self.yards["B" if side == "F" else "F"]
                        gi, yi = shapely.STRtree([g for g, _ in other]).query(move(pads[number]), predicate="intersects")
                        for g, i in zip(gi, yi):
                            if not bad[g]:
                                bad[g] = True
                                self.why[other[i][1] or "a part"] += 1
            for i in np.flatnonzero(~bad):
                more = sum(1 for d in near.values() if d[i] <= REACH)
                good.append((float(rank[i]) - 1.5 * more, side, angle, int(i)))
        good.sort()
        tried, todo = defaultdict(list), []
        for score, side, angle, i in good:
            if not any(math.hypot(X[i] - X[j], Y[i] - Y[j]) < 0.35 for j in tried[side, angle]):
                tried[side, angle].append(i)
                todo.append((score, side, angle, i, (float(X[i]), float(Y[i]))))
                if len(todo) == 200:
                    break
        def looked(some: list) -> list[tuple]:
            """Those that can be connected: (what it costs at least, place in ``some``, how)."""
            _step()
            return [(got[0] + s[0], n, s, got) for n, (s, got) in enumerate(zip(some, self._connect(c, some))) if got is not None]

        def whole(least: float, spot: tuple, got: tuple) -> tuple[float, Fix] | None:
            """What it costs with the pours that give way, whose widths are still to be asked (``_keeps``)."""
            _, side, angle, i, at = spot
            if (cuts := self._cuts(f"{side}.Cu", *got[1:], sure=many is None)) is None:
                return None
            serves, lost, starved = [c] + [o for n, o in enumerate(others) if near[n][i] <= REACH], self._lost(cuts), self._starved(side, *got[1:], cuts)
            cost = least + min(LOST[0] * lost, LOST[1]) + self._price(c, side, cuts) + (STARVED if starved else 0)
            return cost, Fix(c.nets, serves, at, float(angle), side, max(math.dist(at, s.at) for s in serves), *got[2:], cuts, lost=lost, starved=starved, gaps=self._gaps(side, got[1]))

        if many is not None:
            while todo:
                now, todo = todo[:BATCH], todo[BATCH:]
                for least, _, spot, got in looked(now):
                    if any(math.dist(spot[4], f.at) < 0.5 and math.dist(v.at, w.at) < 0.3 for f in many for v, w in zip(f.vias, got[2])):
                        continue  # as good as one that is in the list
                    if new := whole(least, spot, got):
                        many.append(new[1])
                        if len(many) == OTHERS:
                            return many[0]
            return many[0] if many else None
        # the cheapest first, as far as that is known: how the pours give way takes long, and how wide a way they keep the longest
        ready, seen, first = [], 0, self.wide_ways and not self._tight  # [(cost, is it whole, which came first, ...)]
        while todo or ready:
            if todo and (not ready or ready[0][0] > todo[0][0] + 0.5):  # the way to its vias only adds to it
                now, todo = todo[:BATCH], todo[BATCH:]
                for least, n, spot, got in looked(now):
                    heapq.heappush(ready, (least, False, seen + n, spot, got))
                seen += len(now)
                continue
            cost, done, n, spot, got = heapq.heappop(ready)
            if done:
                if (keeps := self._keeps(got)) is not None:
                    got.keeps = keeps
                    return got
            elif new := whole(cost, spot, got):
                if first and self._refused(self.smooth, _by_pour(new[1].cuts)):  # so that the next ones are asked about that pour before anything else
                    continue
                first = False
                heapq.heappush(ready, (new[0], True, n, spot, new[1]))
        return None

    def _body(self, side: str, boxes, bad: np.ndarray, off, under, nets) -> None:
        """Mark in ``bad`` the boxes no part may stand in: on a part, a screw head, a pin from the other side, a keep-out, the board edge or
        ``off``; and those with a trace of a net not in ``nets`` beneath ``under``, the same places' shapes."""
        tree = shapely.STRtree([g for g, _ in self.yards[side]])
        gi, yi = tree.query(boxes, predicate="intersects")
        a, o = shapely.bounds(boxes[gi]), shapely.bounds(tree.geometries[yi])
        lap = np.minimum(a[:, 2:], o[:, 2:]) - np.maximum(a[:, :2], o[:, :2])
        touch = (lap > 0).all(axis=1) & (lap.prod(axis=1) > 1e-6)
        for g, i in zip(gi[touch], yi[touch]):
            if not bad[g]:
                bad[g] = True
                self.why[self.yards[side][i][1] or "a part"] += 1
        for g, who in self.solid[side]:
            hit = shapely.intersects(g, boxes)
            if (hit & ~bad).any():
                self.why[who] += int((hit & ~bad).sum())
                bad |= hit
        on, traces = self.traces[f"{side}.Cu"]
        gi, ti = traces.query(under, predicate="intersects")
        for g, i in zip(gi, ti):
            if not bad[g] and on[i].net not in nets:
                bad[g] = True
                self.why[f"the trace of {self.ctx.name(on[i].net)}"] += 1
        if not self.no_parts[side].is_empty:
            bad |= shapely.intersects(self.no_parts[side], boxes)
        if self.placer.outline is not None:
            bad |= ~shapely.covers(self.placer.outline, boxes)
        if not off.is_empty:
            hit = shapely.intersects(off, boxes)
            self.why["a possible isolation gap"] += int((hit & ~bad).sum())
            bad |= hit

    def _layers(self, side: str) -> list[str]:
        """Where its pads are copper."""
        return list(self.placer.cu) if self.through else [f"{side}.Cu"]

    def _price(self, c: Crossing, side: str, cuts: list) -> float:
        """What it costs, in mm, that these pours give way."""
        return 0.0

    def _off(self, c: Crossing):
        """Where its body may not be, whatever is free there."""
        return isolation.forbidden(self.ctx, *c.nets)

    def _rank(self, c: Crossing, side: str, angle: int, X, Y) -> np.ndarray:
        """How good each place is by itself, in mm; infinite where it must not go."""
        return np.hypot(X - c.at[0], Y - c.at[1]) + (0.6 if side == "B" else 0) + 0.02 * (angle % 180 > 0)

    def _fill(self, layer: str, net: str):
        """The pour of ``net`` that a via may lead to."""
        return self.placer.ground_fill(layer, net)

    def _joined(self, c: Crossing, net: str, job) -> bool:
        """Is this pad connected as it lies, or with a trace that is added here, so that it needs no via?"""
        return False

    def _connect(self, c: Crossing, places: list[tuple]) -> list[tuple | None]:
        """For each place: (cost, {net: pad}, vias, tracks), or None where a net cannot be reached. The pours are not asked yet."""
        jobs = []
        for _, side, angle, _, at in places:
            pads = {n: shapely.transform(self.shapes[side, angle][0][k], lambda a, at=at: a + at) for n, k in zip(c.nets, self.pad_of)}
            jobs.append(SimpleNamespace(layer=f"{side}.Cu", pads=pads, vias=[], tracks=[], ok=True, copper=[(g, n, set(self._layers(side))) for n, g in pads.items()]))
        for net in c.nets:
            joined = [j for j in jobs if j.ok and self._joined(c, net, j)]
            for n in range(self.vias_each):
                self._add_vias(net, c.planes[net], [j for j in jobs if j.ok and j not in joined], n + 1)
            joined += [j for j in jobs if j.ok and j not in joined and self._idle(net, self._layers(j.layer[0]), j)]
            for j in jobs:
                if j.ok and j not in joined and not any(v.net == net for v in j.vias) and not self._in_pour(net, j.layer, j.pads[net], c.planes[net]):
                    self.why[f"no room for a via to {self.ctx.name(net)}"] += 1
                    j.ok = False
        cost = lambda j: sum(0.5 * _line(t).length for t in j.tracks) + 0.6 * sum(self.silk[j.layer[0]].under(g) for g in [*j.pads.values(), *(_disc(v) for v in j.vias)])  # noqa: E731
        return [(cost(j), j.pads, j.vias, j.tracks) if j.ok else None for j in jobs]

    def _idle(self, net: str, own: list[str], j) -> bool:
        """The net has copper there on the capacitor's own layer only: its vias lead nowhere new and are left out. The pad lies in that copper, or keeps
        the trace into it. True if that was so."""
        vias = [v for v in j.vias if v.net == net]
        if not vias or any(set(v.connects) - set(own) for v in vias):
            return False
        inside = any(self._fill(l, net).intersection(j.pads[net]).area >= 0.9 * j.pads[net].area for l in own)
        ours = [t for t in j.tracks if t.net == net]
        j.vias = [v for v in j.vias if v.net != net]
        j.tracks = [t for t in j.tracks if t.net != net] + ([] if inside else ours[:1])
        return True

    def _cuts(self, layer: str, pads: dict, vias: list, tracks: list, sure: bool = False) -> list | None:
        """How the pours give way to it, or None if one must not. ``sure``: also if a pour that refused places before would keep too narrow a way. It is asked
        first, with the least that it must give: that is quick to say, and enough for most places. What happens on one layer says nothing about the others,
        so those that refused most often come first here too."""
        _step()
        jobs = [(l, net, [line], w) for net, g in pads.items() for line, w in [_spine(g)] for l in self._layers(layer[0])]
        jobs += [(layer, t.net, [[t.start, t.end]], t.width) for t in tracks]
        jobs += [(l, v.net, [[v.at, (v.at[0] + 1e-6, v.at[1])]], v.size) for v in vias for l in self.placer.cu]
        if sure and self.wide_ways:
            for (net, l), _ in self._tight.most_common():
                if (least := self._least(net, [j for j in jobs if j[0] == l and j[1] != net])) and self._refused(self.smooth, self._beside(least)):
                    return None
        made: dict[int, list] = {}
        for l in sorted(dict.fromkeys(j[0] for j in jobs), key=lambda l: -self._stubborn[l]):
            here: list = []
            for k, job in enumerate(jobs):
                if job[0] == l:
                    n = len(here)
                    if not self._cut(*job, here):
                        self._stubborn[l] += 1
                        return None
                    made[k] = here[n:]
        return [c for k in sorted(made) for c in made[k]]

    def _least(self, net: str, jobs: list) -> _Cut | None:
        """What a pour of ``net`` must give at least for this copper of other nets on one layer; ``_fill_cuts`` also takes what would be left too thin."""
        if not jobs or not (zones := [z for z in self.mover.all_zones if z.net == net and not z.keepout and jobs[0][0] in z.fills]):
            return None
        gap = min(z.clearance for z in zones)
        shapes = [LineString(line).buffer(w / 2 + max(self.mover._gap(own, net), gap) + 0.01, quad_segs=4) for _, own, lines, w in jobs for line in lines]
        return _Cut("", jobs[0][0], net, [list(g.exterior.coords) for g in shapes], 0.0)

    def _gaps(self, side: str, pads: dict) -> list[_Cut]:
        """The thermal gaps that a refill leaves round these pads in the pours of their own nets. The spokes are not counted as a way."""
        out = []
        for net, pad in pads.items():
            for layer in self._layers(side):
                for z in self.mover.all_zones:
                    if z.net == net and not z.keepout and not z.graphic and layer in z.fills and z.connect in ("", "thru_hole_only" if self.through else ""):
                        gap = pad.buffer(z.thermal_gap + 0.01, quad_segs=8)
                        if self.mover._zone_fill(z, layer)[0].intersects(gap):
                            out.append(_Cut(z.uuid, layer, net, [list(gap.exterior.coords)], 0.0))
        return out

    def _beside(self, own: _Cut, gaps: list = ()) -> list[_Cut]:
        """``own``, and if other new capacitors near by take from that pour too, what they all take together. ``gaps``: with the thermal gaps, too."""
        near = [c for c in [*self.cuts, *(self.gaps if gaps else ()), *gaps] if (c.net, c.layer) == (own.net, own.layer) and c.geom().dwithin(own.geom(), AROUND_MM)]
        return [own, _as_one([own, *near])] if near else [own]

    def _refused(self, room, cuts: list) -> bool:
        """Would one of these pours keep too narrow a way?"""
        for c in sorted(cuts, key=lambda c: -self._tight[c.net, c.layer]):
            if why := self._asked(room, c):
                self._tight[c.net, c.layer] += 1
                self.narrow[why] += 1
                return True
        return False

    def _keeps(self, fix: Fix) -> str | None:
        """How wide a way each pour keeps past these cuts, in words, or None if one would keep too narrow a way: the same rule as for a new via. What a capacitor
        takes from the pours of a net on a layer counts as one cut, and what all new ones near here take together must pass too, both held against the saved board:
        else each could halve what the last one left. What the thermal gaps round its own pads will do is only told: how KiCad draws the spokes is
        not known here, and ``_ways_left`` measures it before anything is written."""
        cuts = fix.cuts
        if not self.wide_ways:
            return ""
        asked = [self._beside(own) for own in _by_pour(cuts)]
        told, whole = [a[-1] for a in asked], [a[0] for a in asked] + [a[1] for a in asked if len(a) > 1]
        for room in (self.smooth, self.room):  # what passes is measured on the pours as they are
            if self._refused(room, whole):
                return None
        said = []
        for own in _by_pour(fix.gaps):
            whole = self._beside(own, [c for c in cuts if (c.net, c.layer) == (own.net, own.layer)] or [own])[-1]
            if not self._asked(self.room, whole):
                told = [*(c for c in told if (c.net, c.layer) != (own.net, own.layer)), whole]
            elif lost := narrowed(self.mover, [whole]):
                said.append(f"after a refill perhaps less, by the thermal gaps round its own pads: {lost}")
        return "; ".join(w for w in [self.room.words(told), *said] if w)

    def _asked(self, room, cut) -> str:
        """``room``'s answer for this cut. Many places share a via, so it is kept. The key names what ``Room.words`` looks it up by."""
        key = room is self.room, cut.zone_uuid, cut.net, cut.layer, repr(cut.rings)
        if key not in self._said:
            self._said[key] = room([cut], [])
        return self._said[key]

    @cached_property
    def _spokes(self) -> int:
        """How many thermal spokes the project asks for."""
        try:
            return int(json.loads(self.ctx.board.path.with_suffix(".kicad_pro").read_text())["board"]["design_settings"]["rules"]["min_resolved_spokes"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return 2

    def _starved(self, side: str, pads: dict, vias: list, tracks: list, cuts: list) -> str:
        """The net of a pad that its pour would reach with too few thermal spokes, once it is filled again. An estimate: straight out from the middle of
        each edge, is there copper past the thermal gap? A trace of its own counts like a spoke if it stays inside the pour's outline, as in KiCad 9.0.1."""
        for net, pad in pads.items():
            x0, y0, x1, y1 = pad.bounds
            x, y, own = (x0 + x1) / 2, (y0 + y1) / 2, [t for t in tracks if t.net == net]
            for layer in self._layers(side):
                for z in self.mover.all_zones:
                    if z.net != net or z.keepout or z.graphic or layer not in z.fills or z.connect not in ("", "thru_hole_only" if self.through else ""):
                        continue
                    far = z.thermal_gap + z.min_thickness / 2 + 0.02
                    fill = self.mover._fill_near(z, layer, pad.buffer(far + 1))
                    if fill.intersection(pad).area < 1e-3:
                        continue
                    if gone := [c.geom() for c in [*self.cuts, *cuts] if c.zone_uuid == z.uuid and c.layer == layer]:
                        fill = fill.difference(unary_union(gone))
                    n = sum(fill.intersects(Point(p)) for p in ((x0 - far, y), (x1 + far, y), (x, y0 - far), (x, y1 + far)))
                    if n + sum(z.outline is not None and z.outline.covers(_line(t)) for t in own) < self._spokes and (n or not own):
                        return net
        return ""

    def _lost(self, cuts: list) -> float:
        """How much of the fast traces near by runs where these cuts take plane copper away, or right beside it."""
        on: dict[str, list] = defaultdict(list)
        for k in cuts:
            if k.net in self.ctx.return_nets:
                on[k.layer].append(k.geom())
        gone, mm = {l: unary_union(g) for l, g in on.items()}, 0.0
        for layer, line, width in self.fast:
            if hit := [gone[l] for l in self.ctx.reference_planes(layer) if l in gone]:
                mm += line.intersection(unary_union(hit).buffer(width / 2 + 0.1)).length
        return round(mm, 3)

    def _cut(self, layer: str, net: str, lines, width: float, cuts: list) -> bool:
        got, why = self.mover._fill_cuts(layer, net, lines, width, [], self.cuts + cuts)
        if why:
            self.why[f"a pour on {layer}: it {why}"] += 1
            return False
        cuts += [_Cut(**vars(c)) for c in got]
        return True

    def _in_pour(self, net: str, layer: str, pad, planes: set) -> bool:
        """The pad lies in the net's pour on its own layer, and that pour is the plane, or a via next to it leads there."""
        for g in getattr(self._fill(layer, net), "geoms", [self._fill(layer, net)]):
            if g.is_empty or g.intersection(pad).area < 0.9 * pad.area:
                continue
            return layer in planes or any(v.net == net and g.covers(Point(v.at)) and pad.distance(Point(v.at)) < VIA_REACH for v in self.ctx.board.vias)
        return False

    def _add_vias(self, net: str, planes: set, jobs: list, want: int = 1) -> None:
        """Give each job a via to ``planes`` and the trace to it from the pad of ``net``, where there is room. All places are asked at once."""
        gap = max(self.rules.clearance, self.placer.class_clearance(net)) + 0.01
        # mostly there is room close by, so only the nearest ones are looked at first
        for (size, drill), wide in itertools.product([(self.rules.via_size, self.rules.via_drill), *map(tuple, self.rules.alternates)], (NEAR_VIA, math.inf)):
            jobs = [j for j in jobs if sum(v.net == net for v in j.vias) < want]
            if not jobs:
                return
            _step()
            rings = []
            for j in jobs:
                pad = j.pads[net]
                x0, y0, x1, y1 = pad.bounds
                j.wide = min(x1 - x0, y1 - y0)
                least = size / 2 + j.wide / 2 + self.rules.clearance
                rx, ry, rr = _rings((pad.centroid.x, pad.centroid.y), least, self.via_reach, 0.1 if self.via_reach <= VIA_REACH else 0.2)
                j.known = least + wide  # every place up to there is among them
                rings.append((rx[rr <= j.known], ry[rr <= j.known], rr[rr <= j.known]))
            whose = np.repeat(np.arange(len(jobs)), [len(r[0]) for r in rings])
            xs, ys, rs = (np.concatenate(a) for a in zip(*rings))
            ok = np.zeros(len(xs), bool)
            for l in planes:
                ok |= shapely.contains_xy(self._fill(l, net), xs, ys)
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
                        far = rs[i] + 0.6 * self.silk[layer[0]].under(shapely.buffer(pts[i], size / 2))
                        first = np.argsort(far, kind="stable")[:80]
                        cand += [(k, x) for x in i[first[far[first] <= j.known]]]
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
                        on = [l for l in self.placer.cu if self._fill(l, net).contains(Point(end))]
                        v, t = NewVia(end, size, drill, net, self.placer.span, connects=on), NewTrack(tuple(start[k].tolist()), end, float(width[k]), layer, net)
                        j.vias.append(v)
                        j.tracks.append(t)
                        j.copper += [(_disc(v), net, set(self.placer.cu)), (_line(t).buffer(t.width / 2), net, {layer})]

    def take(self, fix: Fix) -> None:
        pads, yard = self.shapes[fix.side, int(fix.angle)]
        on = lambda g: shapely.transform(g, lambda a: a + fix.at)  # noqa: E731
        self.new += [(on(pads[k]), n, set(self._layers(fix.side))) for n, k in zip(fix.nets, self.pad_of)]
        self.new += [(Point(v.at).buffer(v.size / 2), v.net, set(self.placer.cu)) for v in fix.vias]
        self.new += [(_line(t).buffer(t.width / 2), t.net, {t.layer}) for t in fix.tracks]
        self.yards[fix.side].append((on(yard), "another new capacitor"))
        bare = [on(pads[k]) for k in self.pad_of] + [_disc(v) for v in fix.vias]
        fix.printed = any(self.silk[fix.side].under(g) for g in bare)
        self.silk[fix.side].bare += bare
        self.vias += fix.vias
        self.cuts += fix.cuts
        self.gaps += fix.gaps

    def reason(self) -> str:
        if self.narrow:
            return f"there is no legal place within {STITCH_CAP_MM:g} mm. The free ones would cut a pour too narrow: {self.narrow.most_common(1)[0][0]}"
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
    bans: dict[str, list] = field(default_factory=dict)  # {crossing: places KiCad turned down}, for the next click too
    held: bool = False  # made to see whether places shown for an earlier save still stand; none of them was swapped for another

    def to_dict(self) -> dict:
        return {"caps": [f.to_dict(self.base and self.base.ctx) for f in self.fixes], "refused": self.refused, "part": {"lib_id": self.part.lib_id, **self.part.fields}, "warnings": self.warnings}


def _shas(board: Path, sch: Schematic) -> dict[str, str]:
    files = [board, board.with_suffix(".kicad_pro"), board.with_suffix(".kicad_dru"), *sch.files]
    return {str(f): hashlib.sha1(f.read_bytes()).hexdigest() for f in files if f.exists()}


@lru_cache(maxsize=64)
def _circles(r0: float, r1: float, step: float) -> tuple:
    """The points of ``fixes._ring_points`` round (0, 0), not rounded yet."""
    out, r = [], r0
    while r <= r1 + 1e-9:
        k = max(12, int(2 * math.pi * r / step))
        a = np.linspace(0, 2 * math.pi, k, endpoint=False)
        out.append((r * np.cos(a), r * np.sin(a), np.full(k, r)))
        r += step
    return tuple(np.concatenate(x) for x in zip(*out))


def _rings(center, r0: float, r1: float, step: float) -> tuple:
    """``fixes._ring_points``: asked for hundreds of places, and always for the same few sizes."""
    x, y, r = _circles(r0, r1, step)
    return _um(center[0] + x), _um(center[1] + y), r


def _step(text: str = "") -> None:
    """A place to stop at, and what comes next in words for the page."""
    if run := kicad_run.current():
        run.check()
        run.step = text or run.step


class Stitching:
    """What sets this kind of capacitor apart for ``plan`` and ``accept``. Another kind is a subclass (loop_caps.py)."""

    label = "EMC stitching capacitors"
    spots = Spots
    warn_between = True  # say what a capacitor between two supplies brings with it

    def part(self, setup) -> dict:
        if not (chosen := (setup.parts or {}).get("stitch_cap")):
            raise Refused("pick a stitching capacitor in Fix parts first; the tool does not choose a part for you")
        return chosen

    def findings(self, ctx) -> list:
        found = check_return_via(ctx)
        _step()
        return found + check_return_gap(ctx)

    def wants(self, ctx, findings: list, only: set[str] | None, part: Part) -> tuple[list[Crossing], list[dict]]:
        return crossings(ctx, [f for f in findings if only is None or f.id in only])

    def across(self, ctx, c: Crossing) -> float | None:
        """The voltage it has to stand, if that is known."""
        v = [0.0 if n in ctx.ground_nets else volts(n) for n in c.nets]
        return abs(v[0] - v[1]) if None not in v else None

    def told(self, ctx) -> str | None:
        """``ctx`` is the board with the new capacitor, its last part: add what will be saved about it. Returns the loop it is for, if any:
        that one is measured before and after by itself."""
        return None

    def finish(self, p: "Plan", setup, spots_for) -> None:
        """A last look at the plan, with every capacitor in its place. ``spots_for(fixes)``: ``Spots`` beside these."""

    def show_first(self, ctx, f: Fix) -> bool:
        """Must the user have seen just this place before it is written?"""
        return bool(f.worse) or not set(f.nets) & ctx.ground_nets

    def written(self, board: Path, batch: dict, caps: list[dict]) -> str:
        """The files are written. What goes into ``batch`` is kept. Returns what the user should know, if anything."""
        return ""


STITCHING = Stitching()


def plan(board: Path, setup, only: set[str] | None = None, between: set[str] = frozenset(), bans: dict[str, list] | None = None, taken: list[NewVia] = (), ctx=None, findings=None,
         skip: set[str] = frozenset(), again: Plan | None = None, keep: list[Fix] = (), kind: Stitching = STITCHING, hold: list[Fix] = ()) -> Plan:
    """What can be placed for the findings in ``only`` (all without it). Writes nothing. ``between``: the findings for which the user
    asked for a capacitor between two supplies; the others are refused with "choice": "between_supplies". ``bans``: {crossing: places KiCad turned
    down}. ``taken``: vias and traces of the other fixes in the batch. ``ctx`` and ``findings``: the analysis of this very board, if there is one.
    ``skip``: crossings given up. ``again``: the last plan for the same files, of which the fixes in ``keep`` stay as they are.
    ``hold``: places shown for an earlier version of the files. Each is looked at again just where it was: it stands, or it is refused."""
    from .analysis import build_context

    board = Path(board)
    chosen = kind.part(setup)
    sch = Schematic(board)
    shas = _shas(board, sch)
    if again is not None and again.shas == shas:
        base, part = again.base, again.part
        bans = {k: [*again.bans.get(k, []), *(bans or {}).get(k, [])] for k in {*again.bans, *(bans or {})}}
    else:
        keep, part = [], sc.find_part(sch, chosen)
        part.heading = kind.label
        _step()
        tree = sexpr.parse(board.read_text())
        _step()
        if ctx is None:
            ctx = build_context(load_board(board, root=tree), setup)[0]
            _step()
            findings = kind.findings(ctx)
        base = SimpleNamespace(ctx=ctx, findings=findings, tree=tree, models=footprints_for(board, tree, part.fields["Footprint"]), names=sch.names(_netlist(sch)),
                               placer=Placer(ctx, design_rules(ctx.board)))
    ctx, models, names = base.ctx, base.models, base.names
    todo, refused = kind.wants(ctx, base.findings, only, part)

    def spots_for(there) -> Spots:
        s = kind.spots(ctx, base.placer, models, tuple(n for *_, n in sc.facing(part)[1]), taken, read_silk(base.tree, ctx.board))
        for f in there:
            s.take(f)
        return s

    spots = spots_for(keep)
    done = {_key(c) for f in keep for c in f.serves} | set(skip)
    todo = [c for c in todo if _key(c) not in done]
    limit, fixes = rated(chosen, part.fields), list(keep)
    refs, homes = _next_refs(sch, board.read_text(), 1, new_state()), {}  # each is offered that fits on a sheet by itself; ``accept`` counts them together
    no = lambda c, why: refused.append({"finding": c.finding, "title": c.title, "at": list(c.at), "reason": why})  # noqa: E731
    while todo:
        _step()
        c = todo.pop(0)
        if (why := _between_supplies(ctx, c)) and c.finding not in between:
            no(c, why)
            refused[-1]["choice"] = "between_supplies"
            continue
        across = kind.across(ctx, c)
        if held := isolation.may_join(ctx, *c.nets, across):
            no(c, held["text"])
            refused[-1]["why"] = held["code"]
            continue
        if limit and across is not None and across > RATED_SHARE * limit:
            no(c, f"the chosen capacitor is rated {limit:g} V, and there are {across:g} V between {ctx.name(c.nets[0])} and {ctx.name(c.nets[1])}")
            continue
        if c.nets not in homes:
            try:
                homes[c.nets] = House(sch, part, names, refs).room(c.nets) and None
            except SchematicRefused as e:
                homes[c.nets] = e
        if e := homes[c.nets]:
            no(c, str(e))
            refused[-1]["why"] = "room" if isinstance(e, sc.NoRoom) else "name"
            continue
        old = next((f for f in hold if f.nets == c.nets and any(_key(s) == _key(c) for s in f.serves)), None)
        spots.only = (old.side, int(old.angle), old.at) if old else None
        fix = spots.find(c, [o for o in todo if o.nets == c.nets], (bans or {}).get(_key(c), []))
        if fix is None and old:
            no(c, "the place that was shown is not free any more" + (f"; in the way: {'; '.join(w for w, _ in spots.why.most_common(2))}" if spots.why else ""))
            continue
        if fix is None:
            no(c, spots.reason())
            continue
        fix.rating = isolation.rating_words(across, *map(ctx.name, c.nets))
        if across is None or not limit:
            fix.notes.append(f"check that the capacitor is rated for the voltage between {ctx.name(c.nets[0])} and {ctx.name(c.nets[1])}")
        if kind.warn_between and not set(c.nets) & ctx.ground_nets:
            fix.notes.append(f"it joins two supplies, {ctx.name(c.nets[0])} and {ctx.name(c.nets[1])}, as you asked; noise can pass from one to the other")
        spots.take(fix)
        fixes.append(fix)
        todo = [o for o in todo if o not in fix.serves]
    p = Plan(board, chosen, part, fixes, refused, shas, models, build=getattr(setup, "fab_build", "") or None, base=base, bans={k: list(v) for k, v in (bans or {}).items()}, held=bool(hold))
    if _spare(p, setup, spots_for, bans or {}, {f.id for f in keep}, kind.told, move=not hold):
        spots = spots_for(p.fixes)
    kind.finish(p, setup, spots_for)
    p.zones, p.silk, p.outline = _zone_edits(ctx.board, p.fixes), spots.silk, spots.placer.outline
    return p


# ---- what it makes worse --------------------------------------------------------------------------------------


def _parts(base, part: Part, fixes: list[Fix]) -> list:
    numbers = [n for *_, n in sc.facing(part)[1]]
    return [_parse_footprint(footprint_node(base.models[f.side], f.at, f.angle, new_id(), f"C?{i}", "/", ("/", ""), part.fields, {k: ["net", "1", QStr(n)] for k, n in zip(numbers, f.nets)}),
                             base.ctx.board.copper_layers, {}) for i, f in enumerate(fixes)]


def _with(base, part: Part, fixes: list[Fix]):
    """The board as it would be with these capacitors on it."""
    b = copy(base.ctx.board)
    b.vias = b.vias + [Via(v.uuid, v.at, v.size, v.drill, v.layers, v.net) for f in fixes for v in f.vias]
    b.tracks = b.tracks + [Track(t.uuid, t.layer, t.net, t.width, [t.start, t.end]) for f in fixes for t in f.tracks]
    b.footprints = b.footprints + _parts(base, part, fixes)
    left: dict = defaultdict(dict)
    for e in _zone_edits(base.ctx.board, fixes):
        left[e.zone_uuid][e.layer] = [p for r in [e.fill, *e.more_fills] if len(r) >= 3 for p in _valid_polys(shapely.Polygon(r))]
    b.zones = [z if z.uuid not in left else replace(z, fills={**z.fills, **left[z.uuid]}) for z in b.zones]
    return b


def _copper_of(base, part: Part, f: Fix):
    return unary_union([*(q.poly for q in _parts(base, part, [f])[0].pads), *map(_disc, f.vias), *(_line(t).buffer(t.width / 2) for t in f.tracks)])


def _in_words(ctx, r: dict) -> str:
    """One row of ``made_worse`` as a consequence, with before and after once each: "LRCK then runs 23.8 mm along the board edge instead of 23.0 mm"."""
    a, b, unit, title = r["after"], r["before"], f" {r['unit']}".rstrip(), r["title"]
    part = r["check"] in ("hot_loop", "io_ground") or r["metric"].startswith("pin to")
    who = r["refs"][0] if part and r.get("refs") else ctx.name(r["nets"][0]) if r["nets"] else ""
    if b is None:
        if r["check"] == "return_gap" and who and r["unit"] == "mm" and title.endswith(" crosses a gap in its reference plane"):
            return f"{who} then crosses a {f'{a:.2f}'.rstrip('0').rstrip('.')} mm gap in its plane"
        return f"then reported as new: {re.sub(r'C[?]\d+', 'the new capacitor', title)}"
    if b == a or not who or r.get("judged_by", "metric") != "metric":  # the numbers do not say what got worse
        return f"then reported as worse: {title}"
    digits = next((d for d in ((0, 1, 2) if unit != " mm" else (1, 2)) if f"{a:.{d}f}" != f"{b:.{d}f}" and max(abs(round(x, d) - x) for x in (a, b)) <= 0.02 * max(a, b)), 3)
    now, was = (f"{x:.{digits}f}{unit}" for x in (a, b))
    if r["check"] == "return_gap" and title.endswith(" crosses a gap in its reference plane"):
        return f"{who} then crosses {now} of gaps in its plane instead of {was}"
    if r["metric"] == "length near an edge":
        where = [w for k, w in (("of the board edge", "the board edge"), ("edge of its reference plane", "the edge of its plane")) if k in title]
        return f"{who} then runs {now} along {' and '.join(where) or 'an edge'} instead of {was}"
    return f"{who}: {r['metric']} then {now} instead of {was}"


def _harm(rows: list[dict]) -> tuple:
    return len(rows), sum(abs((r["after"] or 0) - (r["before"] or 0)) for r in rows)


def _near_nets(ctx, spots: list) -> set[str]:
    """The fast nets that a capacitor at one of these places could take plane from."""
    area = unary_union([Point(p).buffer(AROUND) for p in spots])
    return {n for n, ts in ctx.tracks_by_net.items() if any(t.line.intersects(area) for t in ts)}


def _look_at(ctx, nets: set[str], gaps: list | None = None) -> list[dict]:
    """The findings that a new capacitor can make worse. Lost plane is looked for under ``nets`` only. Not asked: ground stitching, layer
    changes and distances to capacitors, which gain by it. ``gaps``: the plane gaps, if they are known."""
    c = copy(ctx)
    c.tracks_by_net = {n: ts for n, ts in ctx.tracks_by_net.items() if n in nets}
    lost = [f for f in [*(check_return_gap(c) if gaps is None else gaps), *check_edge_decap(c)] if f.nets and f.nets[0] in nets]
    return [f.to_dict() for f in [*lost, *check_hot_loop(ctx), *check_switch_node(ctx), *check_connector(ctx), *check_io_ground(ctx)]]


def _spare(p: "Plan", setup, spots_for, bans: dict, fixed: set[str], told=lambda ctx: None, move: bool = True) -> bool:
    """Move capacitors that make something else worse, if a place near by does not, and write what is left into ``Fix.worse``.
    True if one was moved. Those in ``fixed`` stay, and what is known about them. ``told``: tells the board as it would be what the user's
    setup will say by then (``Stitching.told``). Without ``move`` it is only written down."""
    from .analysis import build_context

    base, ctx = p.base, p.base.ctx
    if all(f.id in fixed for f in p.fixes):
        return False
    _step("Comparing the findings before and after")
    copper = [_copper_of(base, p.part, f) for f in p.fixes]
    nets = _near_nets(ctx, [f.at for f in p.fixes])
    was = _look_at(ctx, nets, [f for f in base.findings if f.check == "return_gap"])

    def rows(fixes: list[Fix]) -> list[dict]:
        _step()
        then = build_context(_with(base, p.part, fixes), setup)[0]
        mine = told(then)
        base.then = list(fixes), then  # the loop's capacitor is measured on the same board next
        return made_worse(was, [f for f in _look_at(then, nets) if not mine or (f.get("extra") or {}).get("loop_id") != mine])

    def blame(rows) -> dict[int, list[dict]]:
        """Each row belongs to the capacitor nearest to the net it is about."""
        out: dict[int, list[dict]] = defaultdict(list)
        for r in rows:
            where = unary_union([t.line for n in r["nets"][:1] for t in ctx.tracks_by_net.get(n, ())] or [shapely.box(*r["bbox"])])
            out[min(range(len(copper)), key=lambda i: copper[i].distance(where))].append(r)
        return out

    now, moved = rows(p.fixes), False
    for i in sorted(blame(now)) if move else ():
        f = p.fixes[i]
        if f.id in fixed or i not in blame(now):
            continue
        rest, many = [p.fixes[:i], p.fixes[i + 1:]], []
        spots, tried = spots_for(rest[0] + rest[1]), 0
        spots.find(f.serves[0], f.serves[1:], bans.get(_key(f.serves[0]), []), many)
        for m in sorted((m for m in many if len(m.serves) == len(f.serves)), key=lambda m: m.lost):
            if tried == TRIED:
                break
            if (keeps := spots._keeps(m)) is None:
                continue
            m.keeps, tried = keeps, tried + 1
            if _harm(got := rows([*rest[0], m, *rest[1]])) < _harm(now):
                m.notes, p.fixes[i], copper[i], now, moved = f.notes, m, _copper_of(base, p.part, m), got, True
            if i not in blame(now):
                break
    bad = blame(now)
    for i, f in enumerate(p.fixes):
        if f.id not in fixed:
            f.worse = [_in_words(ctx, r) for r in bad.get(i, ())]
    return moved


def changed_offer(shown: list[Fix], new: Plan, only: set[str] | None = None) -> list[dict]:
    """What the edits that were saved meanwhile changed about the places ``shown``, held against ``new``, a plan with ``hold``. ``only``: findings that were
    asked for without a place to show for them."""
    there, out, told = {f.id for f in new.base.findings}, [], set()
    why = {r["finding"]: r for r in new.refused}

    def say(finding, title, what, text):
        if (finding, what) not in told:
            told.add((finding, what))
            out.append({"finding": finding, "title": title, "what": what, "text": text})

    for f in shown:
        now = next((g for g in new.fixes if g.at == f.at and (g.side, g.angle) == (f.side, f.angle) and g.nets == f.nets), None)
        for c in f.serves:
            if not c.finding.startswith("loop:") and c.finding not in there:
                say(c.finding, c.title, "gone", f"{c.title}: this finding is gone")
            elif now is None or not any(c.finding == s.finding for s in now.serves):
                say(c.finding, c.title, "place", f"{c.title}: {(why.get(c.finding) or {}).get('reason') or 'it is somewhere else now, so the place that was shown does not fit it'}")
            elif worse := [w for w in now.worse if w not in f.worse]:
                say(c.finding, c.title, "worse", f"{c.title}: a capacitor in the place that was shown would now make something worse ({'; '.join(worse)})")
    for i in sorted((only or set()) - there - {c.finding for f in shown for c in f.serves}):
        say(i, "", "gone", "a finding you chose is gone")
    return out


def _key(c: Crossing) -> str:
    return f"{c.finding}:{c.at[0]:.3f},{c.at[1]:.3f}"


def _zone_edits(board, fixes: list[Fix]) -> list:
    from .moves import merged_zone_edits

    cuts = [c for f in fixes for c in f.cuts]
    return merged_zone_edits(board, [SimpleNamespace(kind="via", zone=None, fill_cuts=cuts)]) if cuts else []


def _where(sch: Schematic, names: dict, nets) -> list[tuple[sc.Place, tuple]]:
    """The sheets on which both nets can be reached by name, and how each is reached there, the best first: the root if both are known everywhere."""
    def ways(net, path):
        got = names.get(net, {})
        leaf = net.rsplit("/", 1)[-1]
        best = lambda kind, xs: min((t for k, t in xs if k == kind), key=lambda t: (t != leaf, t), default=None)  # noqa: E731
        for kind, xs in (("power", got.get("", ())), ("global", got.get("", ())), ("local", got.get(path, ()))):
            if (t := best(kind, xs)) is not None:
                return kind, t
        return None

    for n in nets:
        if n not in names and (wire := names.unsure.get(n) or names.merged.get(n.rsplit("/", 1)[-1])):
            two = wire.names
            raise SchematicRefused(f"{n} cannot be reached by name: one wire in the schematic has {'two' if len(two) == 2 else len(two)} names, {', '.join(two[:-1])} and {two[-1]} "
                                   f"({caps_repair.sheet_words(wire.sheet)}, at x {wire.at[0]:g}, y {wire.at[1]:g} mm), so it is not certain which net a new symbol would join. Take off the wrong one")
        if n not in names:
            raise SchematicRefused(f"{n} has no name in the schematic (no label or power symbol), so a new symbol cannot be connected to it")
    reused, out = None, []
    for place in sch.places:
        got = tuple(ways(n, place.path) for n in nets)
        if all(got):
            if len(uses := sch.uses(place.sheet)) > 1:
                reused = place.sheet.file.name, len(uses)
                continue
            out.append((place, got))
    if out:
        return out
    if reused:
        raise SchematicRefused(f"the net lives on the sheet {reused[0]}, which is used {reused[1]} times: a capacitor there would appear {reused[1]} times. Add it by hand")
    raise SchematicRefused(f"no sheet has both {nets[0]} and {nets[1]} by name, so the tool cannot connect one symbol to both. Lead one of them to the other's sheet first")


def _ways_at(sch: Schematic, names: dict, nets, place: sc.Place) -> tuple:
    """How the two nets are reached on this sheet."""
    got = next((w for p, w in _where(sch, names, nets) if p.path == place.path), None)
    if got is None:
        raise SchematicRefused(f"{nets[0]} and {nets[1]} cannot both be reached by name on {caps_repair.sheet_words(place.name)} any more")
    return got


class House:
    """Which sheet each new symbol goes on: the best one that has both nets and room for it beside those that came before."""

    def __init__(self, sch: Schematic, part: Part, names: dict, refs: list[str] = ()):
        self.sch, self.part, self.names, self.refs = sch, part, names, list(refs)
        self.on: dict[str, list[Cap]] = defaultdict(list)

    def _cap(self, ways) -> Cap:
        n = sum(map(len, self.on.values()))
        return Cap(self.refs[n] if n < len(self.refs) else "C9999", "", ways)

    def room(self, nets, first: str = "") -> sc.Place:
        """The sheet for one more. ``first``: the path of a sheet to try before the others. Raises ``SchematicRefused``, ``NoRoom`` where they are all full."""
        full, some = None, _where(self.sch, self.names, nets)
        for place, ways in sorted(some, key=lambda x: x[0].path != first):
            try:
                sc.fit(self.part, [*self.on[place.path], self._cap(ways)], self.sch, place)
                return place
            except sc.NoRoom as e:
                full = full or e
        if len(some) > 1:
            raise sc.NoRoom(f"{full}. Nor is there on the other {'sheet' if len(some) == 2 else f'{len(some) - 1} sheets'} with both nets")
        raise full

    def take(self, nets, place: sc.Place) -> None:
        self.on[place.path].append(self._cap(_ways_at(self.sch, self.names, nets, place)))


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


def _checks(sch: Schematic, board_text: str, sheets: dict[Path, str], also=()) -> dict:
    """Netlist, ERC and the comparison of board and schematic for the project with these texts, and the results of ``also``. Two KiCads at a time."""
    with ThreadPoolExecutor(AT_ONCE) as pool:
        go = lambda f, *a: pool.submit(kicad_run.carry(f), *a)  # noqa: E731
        rest = [go(f) for f in also]  # the longest first
        both = go(lambda: (_netlist(sch, sheets), _erc(sch, sheets)))
        parity = go(_parity, sch, board_text, sheets)
        return {"parity": parity.result(), "net": both.result()[0], "erc": both.result()[1], "also": [r.result() for r in rest]}


def _same(part: dict) -> dict:
    """A part of the netlist to compare: KiCad lists the units of a part in no fixed order."""
    return {**part, "path": sorted(part["path"])}


def netlist_changes(before: Netlist, after: Netlist, added: dict[str, dict], gone: set[str] = frozenset()) -> list[str]:
    """What differs besides the capacitors in ``added`` ({reference: {"pins": {number: net}, "path", "fields"}}) and ``gone``."""
    out = []
    for r in sorted((set(before.parts) ^ set(after.parts)) - set(added) - set(gone)):
        out.append(f"{r} {'is new' if r in after.parts else 'is missing'}")
    out += [f"{r} is still there" for r in sorted(set(gone) & set(after.parts))]
    out += [f"{r} changed" for r in sorted(set(before.parts) & set(after.parts)) if r not in added and _same(before.parts[r]) != _same(after.parts[r])]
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
    refilled: bool = False  # the pads were looked at with every pour filled again


def prove(sch: Schematic, board_text: str, sheets: dict[Path, str], added: dict[str, dict], gone: set[str] = frozenset(), build: str | None = None,
          own: list[dict] = (), refill=None) -> Verdict:
    """Hold the new files against KiCad, on a copy. ``own``: per capacitor {"ids": its items on the board, "at"}; without it the board's
    copper is not checked (nothing on it changed). ``refill``: also with every pour filled again, for the thermal spokes at their pads; it is called with that board. Raises ``DrcUnavailable`` when any of it could not be checked."""
    before = _checks(sch, sch.board.read_text(), {})
    after = _checks(sch, board_text, sheets, [lambda: _rules_broken(sch.board, board_text, build, own), *([lambda: _refilled(sch.board, board_text, own, refill)] if refill else [])] if own else ())
    problems = netlist_changes(before["net"], after["net"], added, gone) + _erc_new(before["erc"], after["erc"])
    had, linked = Counter(drc._what(v) for v in before["parity"]), set(re.findall(r'\(path "([^"]+)"\)', sch.board.read_text()))
    lacking = [r for r, d in before["net"].parts.items() if r not in added and not linked & set(d["path"])]  # the user's own, not on the board yet
    problems += [f"{v['description']} ({', '.join(i.get('description', '') for i in v.get('items', []))})" for v in after["parity"]
                 if had[drc._what(v)] == 0 and not (v["type"] == "missing_footprint" and any(f" {r} (" in v["description"] for r in lacking))]
    out = Verdict(not problems, problems)
    if own:
        (out.bad, out.notes), *rest = after["also"]
        if refill and rest[0] is None:
            out.notes = [*out.notes, "the pours could not be filled again here: the thermal spokes are not checked, and how wide a way the pours keep is reckoned, not measured. Refill them in KiCad (B) and run DRC"]
        elif refill:
            out.refilled = True
            out.bad = {**rest[0], **out.bad}
        out.ok &= not out.bad
    return out


def _only(pro: Path, kinds: set[str]) -> str:
    """This project file with all other kinds of violations off, which makes KiCad fast. Without a readable one: KiCad's own settings."""
    from .fab_rules import _ALL_TYPES

    try:
        out = json.loads(pro.read_text())
    except (OSError, ValueError):
        out = None
    out = d = out if isinstance(out, dict) else {"meta": {"version": 3}}
    for k in ("board", "design_settings", "rule_severities"):
        if not isinstance(d.get(k), dict):
            d[k] = {}
        d = d[k]
    d.update(dict.fromkeys(set(_ALL_TYPES) - kinds, "ignore"))
    return json.dumps(out)


_REFILL = ("import sys, pcbnew; b = pcbnew.LoadBoard(sys.argv[2]); ok = pcbnew.ZONE_FILLER(b).Fill(b.Zones()); "
           "ok and pcbnew.SaveBoard(sys.argv[1], b, True)")


def _ways_left(p: Plan):
    """Takes the board as KiCad refilled it, and writes down for each capacitor how wide a way the pours really keep past it. Returns {index: why not} for
    those that leave a pour too narrow a way where its net has no pour to speak of on another layer."""
    def look(there) -> dict[int, str]:
        ctx, placer, bad = p.base.ctx, p.base.placer, {}
        mover = placer._mover
        for k, f in enumerate(p.fixes):
            said = []
            for net, layer in dict.fromkeys((c.net, c.layer) for c in [*f.cuts, *f.gaps]):
                where = unary_union([c.geom() for c in [*f.cuts, *f.gaps] if (c.net, c.layer) == (net, layer)])
                fills, terms = zip(*[mover._zone_fill(z, layer) for z in mover.all_zones if z.net == net and not z.keepout and layer in z.fills])
                now = unary_union([q for z in there.zones if z.net == net and not z.keepout for q in z.fills.get(layer, ()) if q.dwithin(where, 2 * AROUND_MM)])
                if lost := lost_there(fills, [t for ts in terms for t in ts], where, lambda _, win, now=now: now.intersection(win)):
                    said.append(narrower_words(ctx, net, layer, *lost))
                    before, left = lost
                    if (left < CLEARLY * min(before, LEAST_LEFT_MM) or left < min(WIDE_MM, KEEP_SHARE * before)) and not any(
                            l != layer and placer.ground_fill(l, net).intersection(here := Point(f.at).buffer(NEAR_MM, quad_segs=4)).area > here.area / 2 for l in placer.cu):
                        bad[k] = f"once the pours are filled again: {said[-1]}"
            f.keeps, f.measured = "; ".join(said), True
        return bad
    return look


def _refilled(board: Path, text: str, own: list[dict], look=None) -> dict[int, str] | None:
    """What a refill of all pours does to the pads of the new capacitors: {index: the design rule it then breaks}. None if KiCad could not refill
    them here. Everything else about the copper is up to ``_rules_broken``."""
    from .fab_export import _kicad_python
    from .project_rules import strict, without_creepage

    if "(filled_polygon" not in text:
        return {}
    if (py := _kicad_python()) is None:
        return None
    whose, bad = {u: k for k, o in enumerate(own) for u in o["ids"]}, {}
    with kicad_run.folder("emc-refill-") as x, kicad_run.label("the thermal spokes in refilled pours"):
        src, dst = Path(x) / "b.kicad_pcb", Path(x) / "filled.kicad_pcb"
        src.write_text(text)
        rules, pro = without_creepage(strict(drc._rules_of(board))[0]), _only(board.with_suffix(".kicad_pro"), {"starved_thermal"})
        for f in (src, dst):
            f.with_suffix(".kicad_dru").write_text(rules)
            f.with_suffix(".kicad_pro").write_text(pro)
        try:
            r = kicad_run.run(["/usr/bin/env", f"KICAD_CONFIG_HOME={x}/cfg", py, "-I", "-c", _REFILL, str(dst), str(src)], kicad_run.limit(text))
        except kicad_run.Stopped as e:
            raise DrcUnavailable(str(e)) from e
        except kicad_run.TooLong:
            return None
        if r.returncode or not dst.exists():
            return None
        for v in drc.run_drc(dst)["violations"]:
            if v.get("type") == "starved_thermal" and v.get("severity") == "error" and not v.get("excluded"):
                for k in {whose[i["uuid"]] for i in v.get("items", []) if i.get("uuid") in whose}:
                    bad.setdefault(k, f"once the pours are filled again: {v.get('description')}")
        there = load_board(dst)
        for q in there.pads:  # joined by its pour alone, and the refilled one does not reach it
            if (k := whose.get(q.uuid)) is None or k in bad or any(t.uuid in own[k]["ids"] and t.net == q.net for t in there.tracks):
                continue
            if not any(p.dwithin(q.poly, 0.001) for z in there.zones if z.net == q.net for l in q.layers for p in z.fills.get(l, ())):
                bad[k] = "once the pours are filled again: a pad has no copper that joins it"
        if look:
            bad = {**look(there), **bad}
    return bad


def _rules_broken(board: Path, text: str, build: str | None, own: list[dict]) -> tuple[dict[int, str], list[str]]:
    before = _baseline(board, build)
    report = drc._copy_and_run(board, text, build)
    items = [i for i in report.get("violations", []) + report.get("unconnected_items", []) if not i.get("excluded")]
    full = {t for t, n in Counter(i.get("type") for i in items if i.get("severity") == "error").items() if n >= drc.report_cap(t)}
    if full:
        raise DrcUnavailable(f"the board already breaks {', '.join(sorted(t.replace('_', ' ') for t in full))} in so many places that KiCad stops listing them, "
                             "so a new problem could go unseen")
    opens = Counter(drc._nets(i) for i in items if i.get("type") == "unconnected_items")
    opens.subtract(Counter(drc._nets(i) for i in before if i.get("type") == "unconnected_items"))
    whose = {u: k for k, o in enumerate(own) for u in o["ids"]}
    bad, notes, near_us = {}, Counter(), Counter()
    for i in drc.new_since(items, before, set(whose)):
        if i.get("type") == "unconnected_items" and opens[drc._nets(i)] <= 0:
            continue
        hit = {whose[x["uuid"]] for x in i.get("items", []) if x.get("uuid") in whose}
        if i.get("severity") != "error":
            if i["type"] == "lib_footprint_issues":
                continue  # its library is missing here, as for the parts like it
            if hit:
                notes[i["type"]] += 1
            elif not i["type"].startswith("silk") and any(math.dist(p, o["at"]) < o.get("reach", 0) + STITCH_CAP_MM + VIA_REACH for p in drc._places(i) for o in own):
                near_us[i["type"]] += 1
            continue
        if not hit:
            at = drc._places(i)
            near = sorted((min(math.dist(p, o["at"]) for p in at) - o.get("reach", 0), k) for k, o in enumerate(own)) if at else []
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
                                    p.part.fields, {k: nets[n] for k, n in zip(numbers, f.nets)}, _marks(p.part)))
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
        draw = [Cap(c["ref"], c["symbol"], _ways_at(sch, names, c["nets"], place)) for c in here]
        blocks[path] = sc.fit(part, draw, sch, place)
        texts[place.sheet.file], libs[path] = sc.insert(place.sheet.text, blocks[path])
    return texts, blocks, libs


def _expected(part: Part, caps: list[dict]) -> dict[str, dict]:
    numbers = [n for *_, n in sc.facing(part)[1]]
    return {c["ref"]: {"pins": dict(zip(numbers, c["nets"])), "path": c["path"], "fields": part.fields} for c in caps}


def accept(board: Path, setup, state: dict, only: set[str] | None = None, between: set[str] = frozenset(), plan_: Plan | None = None, save=None, write_board=None, taken: list[NewVia] = (),
           writing=nullcontext, shown: set[tuple] | None = None, kind: Stitching = STITCHING, held: bool = False) -> dict:
    """Place the capacitors for the findings in ``only``. Returns {"status": "written" | "waiting" | "nothing", "caps", "refused",
    "message", "clipboard"}.

    With the schematic closed both files are written, or neither. With it open the board gets the capacitors, their symbols wait,
    and "clipboard" holds them to paste. ``save(state)`` is called before the first write and after the last. ``writing()`` is held around
    the writing alone: not while places are searched and proved. ``shown``: the places the user has seen, as (id, at). With it, a capacitor
    that makes something worse or joins two supplies is only placed where it was shown, else ``Unseen`` is raised. ``held``: ``plan_`` has the places that were shown before KiCad saved the user's edits;
    if KiCad turns one down now, ``OfferChanged`` is raised instead of taking another."""
    board = Path(board)
    bans: dict[str, list] = defaultdict(list)
    save = save or (lambda s: None)
    if plan_:
        bans.update({k: list(v) for k, v in plan_.bans.items()})
    turned, failed = "", {}  # what KiCad said last, and about the last place of each crossing
    p, last, keep, dropped = plan_, None, [], []  # dropped: [(crossing, what the user reads)]
    drop = lambda c, why: dropped.append((_key(c), {"finding": c.finding, "title": c.title, "at": list(c.at), "reason": why}))  # noqa: E731
    build = getattr(setup, "fab_build", "") or None
    ahead = threading.Thread(target=kicad_run.carry(_warm), args=(Schematic(board), build), daemon=True)
    ahead.start()
    for _ in range(5):
        if p is None or p.shas != _shas(board, Schematic(board)):
            if held and (last is None or last.shas != _shas(board, Schematic(board))):
                raise SavedFirst("a file of the project was saved again; nothing was written")
            _step("Looking for places")
            p = plan(board, setup, only, between, bans, taken, skip={k for k, _ in dropped}, again=last, keep=keep, kind=kind)
        p.refused = [{**d, "reason": f"KiCad turned down the place it had: {why}. For another one: {d['reason']}"} if (why := failed.get((d["finding"], *d.get("at", ())))) else d for d in p.refused]
        p.refused += [d for _, d in dropped if d not in p.refused]
        if shown is not None and (new := [f for f in p.fixes if (f.id, f.at) not in shown and kind.show_first(p.base.ctx, f)]):
            raise Unseen((f"KiCad turned down the spot that was shown{f': {turned}' if turned else ''}. " if last else "") + "Nothing was added yet. Look at the spot first" + (f": {'; '.join(w for f in new for w in f.worse)}" if any(f.worse for f in new) else "") + ". Then add it", p)
        _step("KiCad checks it on a copy")
        if not p.fixes:
            return {"status": "nothing", "caps": [], "refused": p.refused, "message": "No capacitor can be placed.", "clipboard": ""}
        sch, src = Schematic(board), board.read_text()
        names = sch.names(_netlist(sch))
        places = {x.path: x for x in sch.places}
        caps, refs = [], _next_refs(sch, src, len(p.fixes), state)
        house, full = House(sch, p.part, names, refs), {}
        for f, ref in zip(p.fixes, refs):
            try:
                place = house.room(f.nets)
                house.take(f.nets, place)
            except sc.NoRoom as e:
                full[f.id] = str(e)
                continue
            sym = new_id()
            caps.append({"id": f.id, "ref": ref, "symbol": sym, "footprint": new_id(), "sheet": place.path, "path": place.board_path + ("" if place.board_path == "/" else "/") + sym,
                         "nets": list(f.nets), "value": p.part.fields["Value"], "at": list(f.at), "findings": sorted({c.finding for c in f.serves}), "status": "writing", "accepted_at": time.time()})
        if full:  # the others can still go in
            for f in p.fixes:
                for c in f.serves if f.id in full else ():
                    drop(c, ("it fits by itself, but not together with the others: " if caps else "") + full[f.id])
            last, keep, p = p, [f for f in p.fixes if f.id not in full], None
            continue
        text, record = _board_with(src, p, caps, places, kind.label)
        caps_repair.keep(text, p.fixes, caps)
        sheets, blocks, libs = _blocks(sch, p.part, caps, names)
        own = [{"at": f.at, "reach": max([0.0, *(math.dist(f.at, v.at) - VIA_REACH for v in f.vias)]), "ids": {x.uuid for x in [*f.vias, *f.tracks]} | set(re.findall(r'\(uuid "([^"]+)"\)', text[slice(*_footprint_span(text, c["footprint"]))]))}
               for f, c in zip(p.fixes, caps)]
        v = prove(sch, text, sheets, _expected(p.part, caps), build=p.build, own=own, refill=_ways_left(p))
        if v.problems:
            raise Refused(f"KiCad does not agree with the change on a copy, so nothing was written: {'; '.join(v.problems[:3])}")
        if v.ok:
            break
        if held:
            raise OfferChanged([{"finding": c.finding, "title": c.title, "what": "place", "text": f"{c.title}: KiCad turns down the place that was shown: {why}"} for k, why in v.bad.items() for c in p.fixes[k].serves[:1]])
        for k, why in v.bad.items():
            turned = why
            for c in p.fixes[k].serves:
                failed[c.finding, *c.at] = why
                bans[_key(c)].append(p.fixes[k].at)
                if len(bans[_key(c)]) >= 4:
                    drop(c, f"KiCad turned down every place that was tried: {why}")
        last, keep, p = p, [f for k, f in enumerate(p.fixes) if k not in v.bad], None
    else:
        raise Refused("no set of places passed KiCad's check together; nothing was written")
    st = schematic_state(sch)
    direct = st["state"] in ("closed", "stale")
    batch = {"id": f"s{int(time.time() * 1000)}", "at": time.time(), "caps": [c["symbol"] for c in caps], "part": {**p.chosen, **({"heading": kind.label} if kind.label != sc.HEADING else {})}, **record,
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
            need = {n for b in blocks.values() for n in b.libs}  # what a paste brings along, on whichever sheet: it goes again with the capacitors
            batch["defs"] = {x.path: new for x in sch.places if (new := sorted(need - set(x.sheet.libs)))}
        said = kind.written(board, batch, caps)
        save(state)
    if v.refilled:
        for f in p.fixes:
            f.starved = ""
    unseen = record["unseen"]
    crossed = [c["ref"] for f, c in zip(p.fixes, caps) if f.printed]
    notes = v.notes + ([f"print that is there already crosses a pad or via of {', '.join(crossed)}; the fab leaves it out there"] if crossed else []) + [x for f in p.fixes for x in [*f.worse, *f.said(p.base.ctx)]] + ([f"there is no room to print {', '.join(unseen)} on the board, so {'it is' if len(unseen) == 1 else 'they are'} hidden there"] if unseen else [])
    notes += [said] if said else []
    n = len(caps)
    what = f"{n} capacitor{'s' if n != 1 else ''}"
    message = f"{what} added to the board and the schematic." if direct else f"{what} added to the board. {waiting_line(sch, state)}"
    return {"status": "written" if direct else "waiting", "caps": caps, "refused": p.refused, "notes": notes, "message": message,
            "clipboard": "" if direct else {places[k].name: sc.clipboard(b) for k, b in blocks.items()}, "paste_help": "" if direct else ". ".join(paste_help(places[k].name) for k in blocks)}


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
    caps = [c for c in state["caps"] if c["status"] == "waiting" and not c.get("misplaced")]
    if not (n := len(caps)):
        return ""
    st, who = schematic_state(sch), f"{_refs(caps)} {'waits' if n == 1 else 'wait'} for {_sheets(sch, caps)}"
    if st["state"] == "unsaved":
        return f"{who}. {st['why']}."
    if st["state"] != "open":
        return f"{_refs(caps)} {'is' if n == 1 else 'are'} not in the schematic yet."
    it = "it" if n == 1 else "them"
    return f"{who}: paste {it} there and save, or save and close the schematic and the tool adds {it}."


def _sheets(sch: Schematic, caps: list[dict]) -> str:
    """The sheets they belong on, in words."""
    return " and ".join(dict.fromkeys(caps_repair.sheet_words(caps_repair.name_at(sch, c["sheet"])) for c in caps))


def paste_help(sheet: str) -> str:
    return f"In KiCad open {caps_repair.sheet_words(sheet)}, paste with Ctrl/Cmd+V, then save"


def routes(sch: Schematic, state: dict) -> list[dict]:
    """The two ways for the waiting symbols, as good as each other: which one suits depends on the user and on what else is open. Each: {"id", "label",
    "sheets", "refs", "next", "waiting_for", "ready", "why"}."""
    caps = [c for c in state["caps"] if c["status"] == "waiting" and not c.get("misplaced")]
    if not caps:
        return []
    st, where, it, n = schematic_state(sch), _sheets(sch, caps), "it" if len(caps) == 1 else "them", _refs(caps)
    names = list(dict.fromkeys(caps_repair.sheet_words(caps_repair.name_at(sch, c["sheet"]), False) for c in caps))
    is_open, left = st["state"] == "open", st["state"] == "unsaved"
    return [{"id": "paste", "label": "Copy and paste", "sheets": names, "refs": [c["ref"] for c in caps], "ready": is_open or left, "why": "" if is_open else st["why"] if left else "the schematic is closed, so the tool adds it by itself",
             "next": f"Copy {n}, open {where} in KiCad, paste with Ctrl/Cmd+V and save.", "waiting_for": f"a save of the schematic with {n} on {where}"},
            {"id": "close", "label": "Close the schematic", "sheets": names, "refs": [c["ref"] for c in caps], "ready": not left, "why": st["why"] if left else "",
             "next": f"Save and close the schematic in KiCad. The tool then adds {n} to {where} by itself." if is_open else f"Nothing to do: the tool adds {n} to {where} now.",
             "waiting_for": "the schematic to be closed" if is_open else f"a moment, until KiCad has finished with the files, then {n} goes in" if len(caps) == 1 else "a moment, until KiCad has finished with the files, then they go in"}]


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
    caps = [c for c in state["caps"] if c["status"] == "waiting" and not c.get("misplaced")]
    if not caps:
        return []
    names, out = sch.names(_netlist(sch)), []
    for path in dict.fromkeys(c["sheet"] for c in caps):
        place = next((p for p in sch.places if p.path == path), None)
        for b in _by_part(state, [c for c in caps if c["sheet"] == path]) if place else ():
            part = _part_of(sch, b[0])
            draw = [Cap(c["ref"], c["symbol"], _ways_at(sch, names, c["nets"], place)) for c in b[1]]
            block = sc.draw(part, draw, sch, place, max(math.ceil(math.sqrt(len(draw) * 2)), 1), set(sch.refs()))
            out.append({"sheet": place.name, "refs": [c["ref"] for c in b[1]], "text": sc.clipboard(block)})
    words = [caps_repair.sheet_words(x["sheet"]) for x in out]
    for x, w in zip(out, words):  # two parts on one sheet are two pastes
        x.update(label=f"Copy for {w}" + (f": {', '.join(x['refs'])}" if words.count(w) > 1 else ""), sheet_name=caps_repair.sheet_words(x["sheet"], False), help=paste_help(x["sheet"]))
    return out


def _part_of(sch: Schematic, kept: dict) -> Part:
    part = sc.find_part(sch, kept)
    part.heading = kept.get("heading", sc.HEADING)
    return part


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
    "gone" (offer ``restore``), "deleted", "problem"; "wrong_sheet" and "off_board" (caps_repair.py puts them right when asked), "moved", "dropped",
    "back", "removed". What the user asked for while the schematic was open is kept as "wish" and done here once it is closed.

    It writes the waiting symbols when the schematic is closed, and the board when a footprint's reference or link differs from
    its symbol's. ``write`` False only looks. What needs an answer stays with the capacitor as "note": {"kind", "text"}, until it is settled."""
    board = Path(board)
    save = save or (lambda s: None)
    live = [c for c in state["caps"] if c["status"] in ("writing", "waiting", "written", "gone", "deleted", "off_board")]
    if not live:
        return {"state": "", "events": [], "line": ""}
    sch, text = Schematic(board), board.read_text()
    st, events = schematic_state(sch), []
    was = json.dumps(state, sort_keys=True)

    def say(kind: str, caps: list[dict], t: str, **more) -> None:
        events.append({"kind": kind, "refs": [c["ref"] for c in caps], "text": t})
        for c in caps:
            if kind in ("wrong_nets", "wrong_sheet", "twice", "gone", "deleted", "off_board"):
                c["note"] = {"kind": kind, "text": t, **more}
            elif kind not in ("problem", "relinked"):  # neither of them settles anything
                c.pop("note", None)

    for c in live:
        if "twins" in c and not any(sch.find(x) for x in c["twins"]):  # the second copy is gone
            c.pop("twins")
            c.pop("note", None)
        if "stray" in c and not sch.find(c["stray"]["symbol"]):
            for k in ("stray", "note", "wish"):
                c.pop(k, None)
    for c in live:
        if c["status"] == "writing":  # the advisor ended while it wrote: the files tell how far it came
            c["status"] = "written" if sch.find(c["symbol"]) else "waiting"
        elif c["status"] == "written" and (g := sch.find(c["symbol"])) and len(sch.uses(g[0].sheet)) > 1:  # it is there as often as the sheet is used
            c["status"] = "waiting"
            c.pop("twins", None), c.pop("note", None)
    taken = {c["footprint"] for c in state["caps"]}
    for c in live:  # "Update PCB from Schematic" brought it back, as a new footprint
        if _link(text, c["footprint"]) is None and (new := caps_repair.linked_to(text, c["path"])) and new not in taken:
            c["footprint"] = new
    gone = [c for c in live if _link(text, c["footprint"]) is None]
    if back := [c for c in live if c["status"] == "off_board" and c not in gone]:
        for c in back:
            c["status"] = "written"
            c.pop("wish", None)
        say("back", back, f"{_refs(back)} {'is' if len(back) == 1 else 'are'} on the board again")
    left = [c for c in gone if sch.find(c["symbol"]) is not None]
    if out := [c for c in gone if c not in left]:
        for c in out:
            c["status"] = "removed"
            c.pop("note", None)
        rest = caps_repair.left_over(text, out)
        say("removed", out, f"{_refs(out)} {'is' if len(out) == 1 else 'are'} not on the board any more{'. ' + rest if rest else ''}")
    if new := [c for c in left if c["status"] != "off_board"]:
        for c in left:
            c["status"] = "off_board"
        one = len(left) == 1
        say("off_board", left, f"{_refs(left)} {'was' if one else 'were'} deleted on the board, but {'its symbol is' if one else 'their symbols are'} still in the schematic. "
            f"\"Update PCB from Schematic\" would bring {'it' if one else 'them'} back")
    if write and (drop := [c for c in left if c.get("wish") == "drop_symbols"]) and st["state"] in ("closed", "stale"):
        try:
            r = caps_repair.drop_symbols(board, state, [c["ref"] for c in drop], save, write_board, writing)
            say("dropped", drop, f"the symbol{'s' if len(drop) > 1 else ''} of {_refs(drop)} {'are' if len(drop) > 1 else 'is'} out of the schematic{''.join('. ' + n for n in r['notes'])}")
            sch = Schematic(board)
        except (SchematicRefused, WriteRefused, DrcUnavailable) as e:
            for c in drop:
                c.pop("wish", None)
            say("problem", drop, f"the symbols of {_refs(drop)} could not be taken out: {e}")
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
    wish = [c for c in live if c.get("wish") == "move"] if write and st["state"] in ("closed", "stale") else []
    copies = [c for c in wish if c.get("stray")]
    for some in [copies] * bool(copies) + [cs for _, cs in _by_part(state, [c for c in wish if c.get("misplaced")])]:  # each of them whole or not at all
        them = "it" if len(some) == 1 else "them"
        try:
            caps_repair.move(board, state, [c["ref"] for c in some], save, write_board, writing)
            sch, text = Schematic(board), board.read_text()
            say("moved", some, f"the second copy of {_refs(some)} is out of the schematic" if some is copies else f"{_refs(some)} moved to {_sheets(sch, some)}")
        except (SchematicRefused, WriteRefused, DrcUnavailable) as e:
            for c in some:
                c.pop("wish", None)
            say("problem", some, f"{_refs(some)} could not be moved, and nothing was changed: {e}. Move {them} in KiCad, or delete {them} there and save")
    waiting = [c for c in live if c["status"] == "waiting" and not c.get("misplaced")]  # where the wrong one is, the note asks what to do
    if write:
        for _, caps in _by_part(state, waiting) if st["state"] in ("closed", "stale") else ():
            try:
                _write_waiting(sch, state, caps, save, write_board, writing)
                say("written", caps, f"{_refs(caps)} added to the schematic")
                sch, text = Schematic(board), board.read_text()
            except (SchematicRefused, WriteRefused, DrcUnavailable) as e:
                say("problem", caps, f"{_refs(caps)} could not be added to the schematic: {e}")
        _follow(sch, text, [c for c in live if c["status"] == "written"], say, write_board, writing)
        if any(b.get("loop") and not b.get("undone") for b in state["batches"]):
            from .loop_caps import renamed

            renamed(board, state)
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

    uid_of = lambda path: path.rsplit("/", 1)[-1]  # noqa: E731
    copies = defaultdict(list)  # symbol -> the references it has: several on a sheet that is used several times
    for p, r in where.items():
        copies[uid_of(p)].append(r)

    def take(c, ref, path):
        nets = set(net.of(ref).values())
        if len(copies[uid_of(path)]) > 1:
            wrong.append((c, ref, nets, uid_of(path)))
            return
        if nets != set(c["nets"]):
            wrong.append((c, ref, nets, path.rsplit("/", 1)[-1]))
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
    name = lambda path: caps_repair.sheet_words(caps_repair.name_at(sch, path))  # noqa: E731
    for c, ref, nets, uid in list(wrong):  # pasted wrongly, and then once more where it belongs: that one counts
        right = [r for r, d in free.items() if r not in copies[uid] and len(copies[uid_of(d["path"][0])]) == 1 and r.startswith("C") and like(c, d, r)]
        if len(right) == 1:
            wrong = [w for w in wrong if w[0] is not c]
            take(c, right[0], free[right[0]]["path"][0])
            c["stray"] = {"symbol": uid, "sheet": sch.find(uid)[0].path}
    if found:
        say("pasted", found, f"{_refs(found)} found on {_sheets(sch, found)}")
    for c in [c for c in found if c.get("stray")]:
        here = c["stray"]["sheet"]
        say("wrong_sheet", [c], f"A second copy of {c['ref']} is on {name(here)}; the right one is on {name(c['sheet'])}", sheet=caps_repair.name_at(sch, c["sheet"]), sheet_now=caps_repair.name_at(sch, here), copy=True)
    away: dict[tuple, list] = defaultdict(list)
    for c, ref, nets, uid in wrong:
        place, _ = sch.find(uid)
        c["status"] = "waiting"
        c["misplaced"] = {"symbol": uid, "sheet": place.path}
        if place.path != c["sheet"] or len(copies[uid]) > 1:
            away[place.path, c["sheet"]].append(c)
        else:
            say("wrong_nets", [c], f"{ref} is on {name(place.path)} but joins {' and '.join(sorted(nets)) or 'nothing'}, not {' and '.join(c['nets'])}. Was one of its labels or wires changed?")
    for (now, home), some in away.items():
        one, uses = len(some) == 1, len(sch.uses(next(p.sheet for p in sch.places if p.path == now)))
        each = ", ".join(sorted({r for c in some for r in copies[c["misplaced"]["symbol"]]}, key=_natural))
        often = f". That sheet is used {uses} times, so {'it' if one else 'each of them'} would exist {uses} times ({each})" if uses > 1 else ""
        say("wrong_sheet", some, f"{_refs(some)} {'is' if one else 'are'} on {name(now)}, {'it belongs' if one else 'they belong'} on {name(home)}{often}", sheet=caps_repair.name_at(sch, home), sheet_now=caps_repair.name_at(sch, now))
    if found:
        twins = [r for r, d in free.items() if any(like(c, d, r) and uid_of(d["path"][0]) != c["symbol"] for c in found)]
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


def _write_waiting(sch: Schematic, state: dict, caps: list[dict], save, write_board, writing, cleaned: dict[Path, str] | None = None) -> None:
    """Plan the symbols (all of one part) anew on the sheets as they are now, prove them and write them. ``cleaned``: sheets off which a wrong paste of
    them is taken in the same write."""
    text, old_text = sch.board.read_text(), sch.board.read_text()
    shas, disk, moved = _shas(sch.board, sch), sch, set()
    if cleaned:
        moved, sch = {r for c in caps for r in sch.refs_of(c["misplaced"]["symbol"])}, caps_repair.overlay(sch.board, cleaned)
    names = sch.names(_netlist(disk, cleaned))
    taken = sch.refs() | {r for r in re.findall(r'\(property "Reference" "([^"]+)"', text) if r not in {c["ref"] for c in caps}}
    fresh = [dict(c) for c in caps]
    for c, ref in zip([c for c in fresh if c["ref"] in taken], _next_refs(sch, text, len(fresh), state)):
        c["ref"] = ref  # someone else has it by now; the board follows
    part = _part_of(sch, _by_part(state, fresh)[0][0])
    house = House(sch, part, names, [c["ref"] for c in fresh])
    for c in fresh:
        place = house.room(c["nets"], c["sheet"])
        house.take(c["nets"], place)
        c["sheet"], c["path"] = place.path, place.board_path + ("" if place.board_path == "/" else "/") + c["symbol"]
        if _link(text, c["footprint"]) != {"ref": c["ref"], "path": c["path"]}:
            text, c["linked"] = _relink(text, c["footprint"], c["ref"], c["path"], (place.name, place.sheet.file.name)), True
    sheets, blocks, libs = _blocks(sch, part, fresh, names)
    sheets = {**(cleaned or {}), **sheets}
    v = prove(disk, text, sheets, _expected(part, fresh), moved - {c["ref"] for c in fresh})
    if not v.ok:
        raise Refused(f"KiCad does not agree with the change on a copy: {'; '.join(v.problems[:3])}")
    records = _records(blocks, libs, sch)
    with writing():
        saved = _write(disk, shas, text if text != old_text else None, sheets, write_board)
        for c, f in zip(caps, fresh):
            c.update(f, status="written")
            for k in ("misplaced", "note", "wish"):
                c.pop(k, None)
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
    """Take a batch of capacitors out of both files, or out of neither. Later work stays. Returns {"left": what was not found, "notes": what else to know}."""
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
        gone |= {r for c in caps for r in sch.refs_of(c["symbol"])}
        ids |= _pasted_with(place, [c for c in caps if c["symbol"] in place.sheet.ids])
        new, _ = sc.remove(place.sheet.text, ids & place.sheet.ids, _defs(b, place, ids))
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
    notes = []
    with writing():
        _write(sch, shas, text, sheets, write_board)
        for c in caps:
            c["status"] = "removed"
            c.pop("note", None)
        if b.get("loop"):
            from .loop_caps import undone

            notes = undone(board, b)
        b["undone"] = {"at": time.time(), "left": left}
        b["zones"] = {}
        if save:
            save(state)
    return {"left": left, "notes": notes}


def renamed_defs(place: sc.Place, ids: set[str]) -> list[str]:
    """Where the sheet had another definition of that name, KiCad pasted ours under a name of its own, which the symbol then carries."""
    return [str(value(s, "lib_name")) for s in children(place.sheet.tree, "symbol") if ident(s) in ids and value(s, "lib_name")]


def _defs(b: dict | None, place: sc.Place, ids: set[str]) -> list[str]:
    """The definitions that came onto this sheet with a batch, written or pasted. ``ids``: what goes."""
    b = b or {}
    came = (b.get("sheets") or {}).get(place.path, {}).get("libs") or (b.get("defs") or {}).get(place.path, [])
    return [*came, *renamed_defs(place, ids)]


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
            for p in sc.pins_of(lib, sc.unit_of(n, place.path)):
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
    others = [n for n in children(tree, "text") if sc.is_heading(n[1])]
    blocks = shapely.MultiPoint([sc._pt(*child(n, "at")[1:3]) for n in children(tree, "symbol") if ident(n) in ours])
    if len(others) == 1 and not blocks.is_empty and blocks.distance(Point(sc._pt(*child(others[0], "at")[1:3]))) < 30:
        out.add(ident(others[0]))
    return out


from . import caps_repair  # noqa: E402  (it builds on what is above)
