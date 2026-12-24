"""Reading a KiCad schematic, and adding a small block of parts to a free corner of it.

A sheet is never re-serialised: new items go in as text, so a diff shows added blocks only. Which wire belongs to which net
is not guessed from names: KiCad's own netlist says it, through the pins on the wire (``Schematic.names``).

What KiCad 9.0.1 does with an open schematic (its source, https://gitlab.com/kicad/code/kicad/-/tree/9.0.1):

- It does not notice that a sheet changed on disk. The only file watched is a symbol library (``SCH_BASE_FRAME::OnSymChange``,
  eeschema/sch_base_frame.cpp), and ``saveSchematicFile`` (eeschema/files-io.cpp) renames its new file over the old one without
  looking. ``SaveProject`` there writes every sheet, not just the changed ones. So nothing is written while it is open.
- Opening locks the root sheet only (``OpenProjectFiles``), with user and host in ``~<name>.kicad_sch.lck`` (include/lockfile.h).
  "Update PCB from Schematic" opens the schematic the same way (``PCB_EDIT_FRAME::TestStandalone``). A crash leaves the lock
  behind; KiCad then ignores it if user and host are its own and no other KiCad runs (``EDA_DRAW_FRAME::LockFile``,
  common/eda_draw_frame.cpp), and so does ``lock_state``. In a folder KiCad cannot write to there is no lock at all.
- After a crash it offers to put ``_autosave-<sheet>`` files back, over whatever is in the sheet by then.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import itertools
import json
import math
import os
import re
import socket
import struct
import subprocess
import uuid as uuidlib
import xml.etree.ElementTree as ET
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import NamedTuple

import shapely

from . import sexpr
from .sexpr import QStr, child, children, value

GRID = 1.27  # KiCad's 50 mil connection grid
OLDEST = 20231120  # KiCad 8: older sheets keep fields and references in another form
HEADING = "EMC stitching capacitors"
HEADINGS = {HEADING, "EMC loop capacitor"}
WRAPS = (1, 2, 3)  # lines the heading may take: a block of one capacitor is narrower than its heading in one line
MARGIN = 2.54  # own choice: kept free around the new block
_PAPER = {"A5": (210, 148), "A4": (297, 210), "A3": (420, 297), "A2": (594, 420), "A1": (841, 594), "A0": (1189, 841), "A": (279.4, 215.9),
          "B": (431.8, 279.4), "C": (558.8, 431.8), "D": (863.6, 558.8), "E": (1117.6, 863.6), "USLetter": (279.4, 215.9),
          "USLegal": (355.6, 215.9), "USLedger": (431.8, 279.4)}


class SchematicRefused(RuntimeError):
    """Nothing can be added, and why, in words for the user."""


class NoRoom(SchematicRefused):
    """The sheet is full."""


# ---- text ---------------------------------------------------------------------------------------------

_PAREN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]', re.S)


def spans(text: str, start: int = 0, depth: int = 1) -> list[tuple[str, int, int]]:
    """(kind, start, end) of every block directly inside the one that opens at ``start``."""
    out, level, a = [], 0, 0
    for m in _PAREN.finditer(text, start):
        c = text[m.start()]
        if c == "(":
            if level == depth:
                a = m.start()
            level += 1
        elif c == ")":
            level -= 1
            if level == depth:
                out.append((re.match(r"\(([^\s()\"]*)", text[a : a + 60]).group(1), a, m.end()))
            elif level < depth:
                return out
    raise SchematicRefused("the file is not complete: its parentheses do not match")


def _atom(a) -> str:
    if isinstance(a, QStr):
        return '"' + a.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    return str(a)


def dump(node: list, depth: int = 0) -> str:
    """A block the way KiCad lays it out: one line for a plain list, else one line per inner list."""
    pad = "\t" * depth
    if not any(isinstance(c, list) for c in node):
        return pad + "(" + " ".join(_atom(c) for c in node) + ")\n"
    k = next(i for i, c in enumerate(node) if isinstance(c, list))
    out = pad + "(" + " ".join(_atom(c) for c in node[:k]) + "\n"
    if node[0] == "pts" and all(isinstance(c, list) and not any(isinstance(x, list) for x in c) for c in node[k:]):
        return out + pad + "\t" + " ".join(dump(c).strip() for c in node[k:]) + "\n" + pad + ")\n"
    for c in node[k:]:
        out += dump(c, depth + 1) if isinstance(c, list) else pad + "\t" + _atom(c) + "\n"
    return out + pad + ")\n"


def new_id() -> str:
    return str(uuidlib.uuid4())


def num(x: float) -> str:
    t = f"{x:.4f}".rstrip("0").rstrip(".")
    return "0" if t in ("-0", "") else t


def ident(node: list) -> str:
    return str(value(node, "uuid", "") or "")


# ---- is it open? --------------------------------------------------------------------------------------


def kicad_running() -> bool | None:
    """Is a KiCad with windows running? ``kicad-cli`` does not count. None if it cannot be told."""
    try:
        r = subprocess.run(["ps", "-axww", "-o", "comm="], capture_output=True, text=True, errors="replace", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode or not r.stdout.strip():
        return None
    return any(os.path.basename(line.strip()).lower() in ("kicad", "eeschema", "pcbnew") for line in r.stdout.splitlines())


def lock_state(files: list[Path], running=None) -> dict:
    """{"state": "closed" | "open" | "stale", "why"}. ``files``: the project's sheets, the root first.
    "stale": left by a KiCad that crashed, by KiCad's own test; the sheet may be written. When in doubt it is open."""
    for f in files:
        lock = f.with_name(f"~{f.name}.lck")
        if not lock.exists():
            continue
        try:
            who = json.loads(lock.read_text())
            user, host = str(who["username"]), str(who["hostname"])
        except (OSError, ValueError, KeyError, TypeError):
            return {"state": "open", "why": f"{lock.name} cannot be read, so it is not known whether {f.name} is open"}
        same = lambda a, b: a.split(".")[0].lower() == b.split(".")[0].lower()  # noqa: E731
        if user != getpass.getuser() or not same(host, socket.gethostname()):
            return {"state": "open", "why": f"{f.name} is open, or was left locked, by {user} on {host}"}
        if (running or kicad_running)() is not False:
            return {"state": "open", "why": f"{f.name} is open in KiCad"}
        return {"state": "stale", "why": f"{lock.name} was left behind by a KiCad that is no longer running"}
    return {"state": "closed", "why": ""}


def autosaves(files: list[Path]) -> list[Path]:
    """Unsaved work of a KiCad that crashed: it would offer to put it back, over what is written now."""
    return [p for f in files if (p := f.with_name(f"_autosave-{f.name}")).exists()]


# ---- the sheets ---------------------------------------------------------------------------------------


@dataclass
class Sheet:
    file: Path
    data: bytes
    taken: object = field(default=None, repr=False)  # the room its items take, once it was asked for

    @cached_property
    def text(self) -> str:
        return self.data.decode("utf-8").replace("\r\n", "\n")

    @cached_property
    def tree(self) -> list:
        return sexpr.parse(self.text)

    @property
    def sha(self) -> str:
        return hashlib.sha1(self.data).hexdigest()

    @cached_property
    def libs(self) -> dict[str, list]:
        return {str(s[1]): s for s in children(child(self.tree, "lib_symbols") or [], "symbol")}

    @cached_property
    def ids(self) -> set[str]:
        """The ids of all items on the sheet: what tells an old state from a new one."""
        return {ident(n) for n in self.tree[1:] if isinstance(n, list) and n[0] not in ("uuid", "lib_symbols")} - {""}

    @property
    def size(self) -> tuple[float, float]:
        p = child(self.tree, "paper") or ["paper", "A4"]
        if p[1] == "User":
            return float(p[2]), float(p[3])
        if str(p[1]) not in _PAPER:
            raise SchematicRefused(f"the paper size {p[1]} of {self.file.name} is not known")
        w, h = _PAPER[str(p[1])]
        return (h, w) if "portrait" in p[2:] else (w, h)


@dataclass
class Place:
    """One use of a sheet in the project."""

    path: str  # "/<root uuid>/<sheet uuid>...", as symbols name it
    name: str  # "/DAC/"
    sheet: Sheet

    @property
    def board_path(self) -> str:
        """The same as footprints name it: without the root."""
        return "/" + "/".join(self.path.split("/")[2:])


def lib_of(sheet: Sheet, sym: list) -> list | None:
    return sheet.libs.get(str(value(sym, "lib_name") or value(sym, "lib_id") or ""))


def props(node: list) -> dict[str, str]:
    return {str(p[1]): str(p[2]) for p in children(node, "property") if len(p) > 2 and not isinstance(p[2], list)}


def unit_of(sym: list, path: str) -> int:
    """Which part of a multi-unit symbol it is there: on a sheet used several times each use has its own."""
    for proj in children(child(sym, "instances") or [], "project"):
        for p in children(proj, "path"):
            if str(p[1]) == path and value(p, "unit") is not None:
                return int(value(p, "unit"))
    return int(value(sym, "unit", 1))


def pins_of(lib: list, unit: int = 1) -> list[dict]:
    out = []
    for u in children(lib, "symbol"):
        m = re.search(r"_(\d+)_(\d+)$", str(u[1]))
        if m and int(m[1]) in (0, unit) and int(m[2]) in (0, 1):
            for p in children(u, "pin"):
                at = child(p, "at")
                name, number = child(p, "name"), child(p, "number")
                out.append({"number": str(number[1]), "name": str(name[1]) if name else "", "type": str(p[1]), "at": (float(at[1]), float(at[2])),
                            "angle": float(at[3]) if len(at) > 3 else 0.0, "length": float(value(p, "length", 0) or 0)})
    return out


def renamed(lib: list, lib_id: str) -> list:
    """A copy of this definition under another name. Its units go by the name too, without the library: KiCad reads nothing of a file where they differ."""
    lib = deepcopy(lib)
    lib[1] = QStr(lib_id)
    for u in children(lib, "symbol"):
        if m := re.search(r"_\d+_\d+$", str(u[1])):
            u[1] = QStr(lib_id.partition(":")[2] + m[0] if ":" in lib_id else lib_id + m[0])
    return lib


def is_power(lib: list | None) -> bool:
    """A power symbol whose net is the same on every sheet."""
    p = child(lib, "power") if lib else None
    return p is not None and "local" not in p


def _turn(x: float, y: float, sym: list) -> tuple[float, float]:
    """A point of the library symbol (y up) on the sheet (y down)."""
    at, mirror = child(sym, "at"), child(sym, "mirror") or []
    a = math.radians(float(at[3]) if len(at) > 3 else 0.0)
    y = -y
    x, y = x * math.cos(a) + y * math.sin(a), -x * math.sin(a) + y * math.cos(a)
    if "x" in mirror:
        y = -y
    if "y" in mirror:
        x = -x
    return round(float(at[1]) + x, 4), round(float(at[2]) + y, 4)


def _pt(x, y) -> tuple[float, float]:
    return round(float(x), 3), round(float(y), 3)


def _on(p, a, b) -> bool:
    """Does ``p`` lie on the wire from ``a`` to ``b``?"""
    if not (min(a[0], b[0]) - 1e-3 <= p[0] <= max(a[0], b[0]) + 1e-3 and min(a[1], b[1]) - 1e-3 <= p[1] <= max(a[1], b[1]) + 1e-3):
        return False
    n = math.dist(a, b)
    return n > 0 and abs((b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])) / n < 1e-3


_LABELS = {"label": "local", "hierarchical_label": "local", "global_label": "global"}


_READ: dict[Path, Sheet] = {}  # the last sheets as they were read; reading one again is a second of work on a large project


def _read(file: Path) -> Sheet:
    """The sheet as it is on disk, parsed only if it changed. Nobody changes a tree: what is put into a file is copied first."""
    data, old = file.read_bytes(), _READ.pop(file, None)
    sheet = _READ[file] = old if old and old.data == data else Sheet(file, data)
    for f in list(_READ)[:-64]:
        _READ.pop(f, None)
    return sheet


class Schematic:
    """All sheets of the project beside a board."""

    def __init__(self, board: Path):
        self.board, self.root = Path(board), Path(board).with_suffix(".kicad_sch")
        self.sheets: dict[Path, Sheet] = {}
        self.places: list[Place] = []
        self._refs: tuple | None = None
        if not self.root.exists():
            raise SchematicRefused(f"there is no schematic {self.root.name} beside the board")
        self._load(self.root, "", "/", ())
        self.project = self.root.stem

    def _load(self, file: Path, path: str, name: str, above: tuple) -> None:
        file = Path(os.path.normpath(file))
        if file in above:
            raise SchematicRefused(f"{file.name} contains itself")
        if file not in self.sheets:
            try:
                sheet = _read(file)
                tree = sheet.tree
            except (OSError, UnicodeDecodeError, ValueError) as e:
                raise SchematicRefused(f"the sheet {file.name} cannot be read ({type(e).__name__})") from e
            if tree[0] != "kicad_sch" or not str(value(tree, "version", "")).isdigit() or int(value(tree, "version")) < OLDEST:
                raise SchematicRefused(f"{file.name} was saved by a KiCad older than 8: open the schematic in KiCad and save it once")
            self.sheets[file] = sheet
        sheet = self.sheets[file]
        path = path or "/" + str(value(sheet.tree, "uuid", ""))
        self.places.append(Place(path, name, sheet))
        for s in children(sheet.tree, "sheet"):
            p = props(s)
            self._load(file.parent / p.get("Sheetfile", ""), f"{path}/{ident(s)}", f"{name}{p.get('Sheetname', '')}/", (*above, file))

    @property
    def files(self) -> list[Path]:
        return list(self.sheets)

    def uses(self, sheet: Sheet) -> list[Place]:
        return [p for p in self.places if p.sheet is sheet]

    def symbols(self):
        """(place, symbol, its reference there)"""
        for place in self.places:
            for s in children(place.sheet.tree, "symbol"):
                yield place, s, self.ref(place, s)

    def ref(self, place: Place, sym: list) -> str:
        for proj in children(child(sym, "instances") or [], "project"):
            for p in children(proj, "path"):
                if str(p[1]) == place.path:
                    return str(value(p, "reference", ""))
        return props(sym).get("Reference", "")

    def refs_of(self, uuid: str) -> set[str]:
        """The references of one symbol: one per use of its sheet."""
        return {r for _, s, r in self.symbols() if ident(s) == uuid}

    def refs(self) -> set[str]:
        """Every reference in use, those of other uses of a sheet included."""
        key = tuple(map(id, self.sheets.values()))
        if self._refs is None or self._refs[0] != key:
            out = {r for *_, r in self.symbols()}
            for sheet in self.sheets.values():
                out |= set(re.findall(r'\(reference "([^"]+)"\)', sheet.text))
            self._refs = key, out
        return set(self._refs[1])

    def find(self, uuid: str) -> tuple[Place, list] | None:
        for place, s, _ in self.symbols():
            if ident(s) == uuid:
                return place, s
        return None

    # ---- nets ----

    def _clusters(self, place: Place) -> tuple[dict, dict]:
        """What is wired together on one sheet: ({point: group}, {group: [(kind, text), ...]})."""
        parent: dict = {}

        def find(p):
            while parent.setdefault(p, p) != p:
                parent[p] = parent[parent[p]]
                p = parent[p]
            return p

        tree, wires = place.sheet.tree, []
        for w in children(tree, "wire"):
            a, b = (_pt(*c[1:3]) for c in children(child(w, "pts"), "xy"))
            wires.append((a, b))
            parent[find(a)] = find(b)
        marks = []
        for n in tree[1:]:
            if not isinstance(n, list):
                continue
            if n[0] in _LABELS:
                marks.append((_pt(*child(n, "at")[1:3]), (_LABELS[n[0]], str(n[1]))))
            elif n[0] == "junction":
                marks.append((_pt(*child(n, "at")[1:3]), None))
            elif n[0] == "sheet":
                marks += [(_pt(*child(p, "at")[1:3]), ("sheet", f"{ident(n)}/{p[1]}")) for p in children(n, "pin")]
            elif n[0] == "symbol" and (lib := lib_of(place.sheet, n)):
                kind = "power" if is_power(lib) else "pin"
                for p in pins_of(lib, unit_of(n, place.path)):
                    if kind == "power" and p["type"] != "power_in":
                        continue  # PWR_FLAG: it names no net
                    what = props(n).get("Value", "") if kind == "power" else f"{self.ref(place, n)}\0{p['number']}"
                    marks.append((_pt(*_turn(*p["at"], n)), (kind, what)))
        for p, what in marks:
            find(p)
            if what is None or what[0] in ("local", "global"):
                for a, b in wires:
                    if _on(p, a, b):
                        parent[find(p)] = find(a)
        at, groups = {}, defaultdict(list)
        for p, what in marks:
            if what:
                groups[find(p)].append(what)
        for p in parent:
            at[p] = find(p)
        return at, groups

    def names(self, netlist: "Netlist") -> "Names":
        """{net: {place path or "": {(kind, text)}}}, with ``Names.unsure``: what a new wire on that sheet may be called to join the net. Kinds: "local"
        (a label there), and under "" (any sheet) "power" and "global"."""
        parent: dict = {}

        def find(k):
            while parent.setdefault(k, k) != k:
                parent[k] = parent[parent[k]]
                k = parent[k]
            return k

        def join(a, b):
            parent[find(a)] = find(b)

        net_of = {(r, p): n for n, nodes in netlist.nets.items() for r, p in nodes}
        found: dict = defaultdict(set)
        two: list[tuple] = []  # wires with more than one name: (wire, names)
        for place in self.places:
            at, groups = self._clusters(place)
            for g, whats in groups.items():
                me = ("wire", place.path, g)
                if len(said := sorted({text for kind, text in whats if kind in ("local", "global", "power")})) > 1:
                    two.append((me, Twice(tuple(said), place.name, min(p for p, to in at.items() if to == g))))
                for kind, text in whats:
                    if kind == "local":
                        join(me, ("local", place.path, text))
                    elif kind in ("global", "power"):
                        join(me, ("global", text))
                    elif kind == "sheet":
                        sub, _, pin = text.partition("/")
                        join(me, ("local", f"{place.path}/{sub}", pin))
                    elif (n := net_of.get(tuple(text.split("\0")))) is not None:
                        found[me].add(n)
                    if kind in ("local", "global", "power"):
                        parent.setdefault(("name", place.path, kind, text), me)
        nets: dict = defaultdict(set)
        for me, ns in found.items():
            nets[find(me)] |= ns
        out = Names(lambda: defaultdict(set))
        leaf = lambda n: n.rsplit("/", 1)[-1]  # noqa: E731
        for me, wire in two:
            ns = nets.get(find(me), ())
            for n in sorted(ns) if len(ns) > 1 else ():
                if leaf(n) in wire.names or n not in out.unsure:  # the wire that carries its name, before others that hang together with it
                    out.unsure[n] = wire
            for name in wire.names:  # KiCad makes one net of them, and this may not be what it is called
                out.merged.setdefault(name, wire)
        for k in list(parent):
            if k[0] == "name" and len(ns := nets.get(find(k), ())) == 1:
                _, path, kind, text = k
                out[next(iter(ns))][path if kind == "local" else ""].add((kind, text))
        return out


NOT_COPIED = ("ki_", "Spice_")  # fields of a definition, and old simulation settings: KiCad writes the value of a symbol anew from those


class Twice(NamedTuple):
    """A wire with more than one name."""

    names: tuple[str, ...]
    sheet: str
    at: tuple[float, float]


class Names(defaultdict):
    def __init__(self, *a):
        super().__init__(*a)
        self.unsure: dict[str, Twice] = {}  # net -> the wire with several names, where they stand for different nets
        self.merged: dict[str, Twice] = {}  # each name on such a wire -> the wire


@dataclass
class Netlist:
    """What KiCad makes of the schematic."""

    parts: dict[str, dict]  # reference -> {"value", "footprint", "fields", "path"}
    nets: dict[str, frozenset]  # net -> {(reference, pin)}

    @classmethod
    def parse(cls, xml: str) -> "Netlist":
        root = ET.fromstring(xml)
        parts = {}
        for c in root.iterfind("components/comp"):
            sheet = c.find("sheetpath").get("tstamps", "/")
            parts[c.get("ref")] = {"value": c.findtext("value", ""), "footprint": c.findtext("footprint", ""),
                                   "fields": {f.get("name"): f.text or "" for f in c.iterfind("fields/field")},
                                   "path": [sheet + t for t in (c.findtext("tstamps") or "").split()]}
        nets = {n.get("name"): frozenset((x.get("ref"), x.get("pin")) for x in n.iterfind("node")) for n in root.iterfind("nets/net")}
        return cls(parts, nets)

    def of(self, ref: str) -> dict[str, str]:
        """{pin: net} of one part."""
        return {p: n for n, nodes in self.nets.items() for r, p in nodes if r == ref}


# ---- what is where on a sheet ---------------------------------------------------------------------------


def _hidden(node: list) -> bool:
    for n in (node, child(node, "effects") or []):
        if "hide" in n or value(n, "hide") == "yes":
            return True
    return False


def _text_box(x: float, y: float, text: str, node: list, angle: float, loose: bool = False):
    """Room for a text, a little too much rather than too little. ``loose``: which way it runs is not certain."""
    eff = child(node, "effects") or []
    size = child(child(eff, "font") or [], "size")
    s = float(size[1]) if size else 1.27
    lines = re.sub(r"[~^_]\{([^}]*)\}", r"\1", text).split("\n")
    w, h = max(map(len, lines)) * s * 1.02 + 0.3, len(lines) * s * 1.7
    just = child(eff, "justify") or []
    x0, x1 = (0, w) if "left" in just else (-w, 0) if "right" in just else (-w / 2, w / 2)
    y0, y1 = (-h, 0.3 * s) if "bottom" in just else (-0.3 * s, h) if "top" in just else (-h / 2, h / 2)
    if loose:
        x0, x1, y0, y1 = -w, w, -h, h
    if round(angle) % 180 == 90:
        x0, x1, y0, y1 = y0, y1, -x1, -x0
    return shapely.box(x + x0, y + y0, x + x1, y + y1)


def _points(node: list) -> list[tuple[float, float]]:
    out = []
    for c in node:
        if isinstance(c, list):
            if c and c[0] in ("xy", "start", "mid", "end", "center", "at") and len(c) > 2:
                out.append((float(c[1]), float(c[2])))
            else:
                out += _points(c)
    return out


def _bounds(pts, grow: float = 0.0):
    xs, ys = zip(*pts)
    return shapely.box(min(xs) - grow, min(ys) - grow, max(xs) + grow, max(ys) + grow)


def _image(node: list):
    at, scale = child(node, "at"), float(value(node, "scale", 1) or 1)
    try:
        raw = base64.b64decode("".join(str(x) for x in child(node, "data")[1:]))
        if raw[:4] == b"\x89PNG":
            w, h = struct.unpack(">II", raw[16:24])
            ppi = 300.0
            if (i := raw.find(b"pHYs")) > 0:
                ppi = min(ppi, struct.unpack(">I", raw[i + 4 : i + 8])[0] * 0.0254 or ppi)
            w, h = w * 25.4 / max(ppi, 20) * scale, h * 25.4 / max(ppi, 20) * scale
            x, y = float(at[1]), float(at[2])
            return shapely.box(x - w / 2, y - h / 2, x + w / 2, y + h / 2)
    except (ValueError, TypeError, struct.error, IndexError):
        pass
    raise SchematicRefused("there is a picture on the sheet whose size cannot be read, so its free space is not known")


def _symbol_boxes(sym: list, lib: list | None) -> list:
    at = child(sym, "at")
    x, y = float(at[1]), float(at[2])
    out = [shapely.box(x - 1.27, y - 1.27, x + 1.27, y + 1.27)]
    units = {0, int(value(sym, "unit", 1)), *(int(value(p, "unit", 1)) for j in children(child(sym, "instances") or [], "project") for p in children(j, "path"))}
    for u in children(lib or [], "symbol"):
        m = re.search(r"_(\d+)_(\d+)$", str(u[1]))
        if not m or int(m[1]) not in units:
            continue
        for g in u[2:]:
            if not isinstance(g, list):
                continue
            if g[0] == "pin":
                p = child(g, "at")
                px, py, a, ln = float(p[1]), float(p[2]), math.radians(float(p[3]) if len(p) > 3 else 0), float(value(g, "length", 0) or 0)
                pts = [(px, py), (px + ln * math.cos(a), py + ln * math.sin(a))]
            elif g[0] == "circle":
                c, r = child(g, "center"), float(value(g, "radius", 0))
                cx, cy = float(c[1]), float(c[2])
                pts = [(cx - r, cy - r), (cx + r, cy + r)]
            elif g[0] == "text":
                p = child(g, "at")
                b = _text_box(float(p[1]), float(p[2]), str(g[1]), g, 0, loose=True).bounds
                pts = [b[:2], b[2:]]
            else:
                pts = _points(g)
            if pts:
                out.append(_bounds([_turn(*p, sym) for p in pts], 0.3))
    turned = (float(at[3]) if len(at) > 3 else 0) or child(sym, "mirror")
    for p in children(sym, "property"):
        if not _hidden(p) and str(p[2]).strip():
            pa = child(p, "at")
            a = (float(pa[3]) if len(pa) > 3 else 0) + (float(at[3]) if len(at) > 3 else 0)
            out.append(_text_box(float(pa[1]), float(pa[2]), str(p[2]), p, a, loose=bool(turned)))
    return out


_NO_PLACE = {"version", "generator", "generator_version", "uuid", "paper", "title_block", "lib_symbols", "sheet_instances", "symbol_instances",
             "embedded_fonts", "embedded_files", "group", "bus_alias"}


def item_boxes(node: list, libs: dict[str, list]) -> list:
    """The room one item of a sheet takes. An item of an unknown kind takes everything between its points."""
    kind = node[0]
    if kind in _NO_PLACE:
        return []
    if kind == "symbol":
        return _symbol_boxes(node, libs.get(str(value(node, "lib_name") or value(node, "lib_id") or "")))
    if kind == "image":
        return [_image(node)]
    if kind in _LABELS or kind == "text":
        at = child(node, "at")
        x, y, a = float(at[1]), float(at[2]), float(at[3]) if len(at) > 3 else 0.0
        if kind == "text":
            return [_text_box(x, y, str(node[1]), node, a)]
        ln = (len(re.sub(r"~\{([^}]*)\}", r"\1", str(node[1]))) + (0 if kind == "label" else 3)) * 1.27 + 0.6
        ends = {0: (x + ln, y), 90: (x, y - ln), 180: (x - ln, y), 270: (x, y + ln)}[round(a) % 360 // 90 * 90]
        return [_bounds([(x, y), ends], 2.2 if kind == "label" else 1.9)]
    if kind == "sheet":
        at, size = child(node, "at"), child(node, "size")
        x, y = float(at[1]), float(at[2])
        out = [shapely.box(x, y, x + float(size[1]), y + float(size[2]))]
        return out + [_text_box(float(child(p, "at")[1]), float(child(p, "at")[2]), str(p[2]), p, 0) for p in children(node, "property") if not _hidden(p)]
    if kind == "text_box" or kind == "table":
        pts, size = _points(node), child(node, "size")
        if size and pts:
            pts.append((pts[0][0] + float(size[1]), pts[0][1] + float(size[2])))
        for c in children(child(node, "cells") or [], "table_cell"):
            (x, y), s = _points(c)[0], child(c, "size")
            pts.append((x + float(s[1]), y + float(s[2])))
        return [_bounds(pts, 0.5)] if pts else []
    if kind == "circle":
        c, r = child(node, "center"), float(value(node, "radius", 0))
        return [_square(float(c[1]), float(c[2]), r)]
    if kind == "bus_entry":
        at, s = child(node, "at"), child(node, "size")
        x, y = float(at[1]), float(at[2])
        return [_bounds([(x, y), (x + float(s[1]), y + float(s[2]))], 0.3)]
    pts = _points(node)
    if kind in ("wire", "bus", "polyline") and len(pts) > 1:
        return [shapely.LineString([a, b]).buffer(0.3, cap_style="square") for a, b in zip(pts, pts[1:]) if a != b]
    if kind == "rectangle":
        (ax, ay), (bx, by) = pts[:2]  # a frame drawn around a part of the circuit: what is inside belongs to it
        return [shapely.box(min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))]
    return [_bounds(pts, 1.5)] if pts else []


def _square(x: float, y: float, r: float):
    return shapely.box(x - r, y - r, x + r, y + r)


def title_boxes(board: Path, size: tuple[float, float]) -> list:
    """The frame and title block. KiCad's own drawing sheet: 10 mm border, and a title block of 108 x 32 mm in the lower right corner
    of the frame. A drawing sheet of the project's own is read."""
    w, h = size
    wks = ""
    try:
        wks = json.loads(board.with_suffix(".kicad_pro").read_text())["schematic"].get("page_layout_descr_file", "")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    border = lambda l, r, t, b: [shapely.box(0, 0, w, t), shapely.box(0, h - b, w, h), shapely.box(0, 0, l, h), shapely.box(w - r, 0, w, h)]  # noqa: E731
    file = board.parent / wks.replace("${KIPRJMOD}", str(board.parent))
    if wks and not wks.startswith("kicad-embed") and "${" not in str(file) and not (file.is_file() and b"kicad_wks" in file.read_bytes()[:200]):
        wks = ""  # not there, or no drawing sheet: KiCad then draws its own
    if not wks:
        return [*border(12, 12, 12, 12), shapely.box(w - 10 - 110, h - 10 - 34, w, h)]
    try:
        tree = sexpr.parse(file.read_text())
        setup = child(tree, "setup") or []
        l, r, t, b = (float(value(setup, k, 10) or 10) for k in ("left_margin", "right_margin", "top_margin", "bottom_margin"))
        out = border(l + 2, r + 2, t + 2, b + 2)

        def spot(n):
            x, y = float(n[1]), float(n[2])
            corner = next((str(a) for a in n[3:] if str(a).endswith("corner")), "rbcorner")
            return (l + x if corner[0] == "l" else w - r - x), (t + y if corner[1] == "t" else h - b - y)

        inner = []
        for n in tree[1:]:
            if isinstance(n, list) and n[0] in ("line", "rect", "tbtext", "polygon", "bitmap"):
                pts = [spot(c) for c in n if isinstance(c, list) and c[0] in ("start", "end", "pos")]
                if n[0] == "rect" and len(pts) == 2 and abs(pts[0][0] - pts[1][0]) > 0.8 * w and abs(pts[0][1] - pts[1][1]) > 0.8 * h:
                    continue  # the frame itself
                times = int(value(n, "repeat", 1) or 1)
                if times > 1 or n[0] == "bitmap":
                    pts += [(x + times * float(value(n, "incrx", 0) or 0), y + times * float(value(n, "incry", 0) or 0)) for x, y in list(pts)]
                if pts:
                    inner.append(_bounds(pts, 20.0 if n[0] == "bitmap" else 4.0))
        return out + inner
    except (OSError, ValueError, IndexError, TypeError) as e:
        raise SchematicRefused(f"the project's own drawing sheet {wks} cannot be read, so where its title block is is not known") from e


def free_spot(sheet: Sheet, taken, bounds: tuple) -> tuple[float, float] | None:
    """Where the origin of a block with these ``bounds`` can go: on the grid, free of everything, nearest to a corner."""
    import numpy as np

    w, h = sheet.size
    x0, y0, x1, y1 = bounds
    xs = np.arange(math.ceil(-x0 / GRID / 2) * GRID * 2, w - x1, GRID * 2)
    ys = np.arange(math.ceil(-y0 / GRID / 2) * GRID * 2, h - y1, GRID * 2)
    if not len(xs) or not len(ys):
        return None
    X, Y = (a.ravel() for a in np.meshgrid(xs, ys))
    boxes = shapely.box(X + x0 - MARGIN, Y + y0 - MARGIN, X + x1 + MARGIN, Y + y1 + MARGIN)
    ok = np.ones(len(X), bool)
    for g in taken:
        ok[ok] = ~shapely.intersects(g, boxes[ok])
    if not ok.any():
        return None
    dx = np.minimum(X + x0, w - X - x1)
    dy = np.minimum(Y + y0, h - Y - y1)
    far = np.where(ok, np.hypot(dx, dy), np.inf)
    i = min(np.flatnonzero(far < far.min() + 0.002), key=lambda i: (round(math.hypot(dx[i], dy[i]), 3), Y[i], X[i]))
    return round(float(X[i]), 4), round(float(Y[i]), 4)


# ---- the block that is added ------------------------------------------------------------------------------


@dataclass
class Cap:
    """One capacitor to draw. ``nets``: for the upper and the lower pin (kind, text) as ``Schematic.names`` gives them."""

    ref: str
    uuid: str
    nets: tuple[tuple[str, str], tuple[str, str]]


@dataclass
class Part:
    """The chosen capacitor as a symbol: ``lib`` is its definition under its full name, ``fields`` what an instance carries."""

    lib_id: str
    lib: list
    fields: dict[str, str]
    heading: str = HEADING  # what stands above it on the sheet

    @property
    def pins(self) -> list[dict]:
        return pins_of(self.lib)


@dataclass
class Block:
    """What goes on one sheet."""

    nodes: list[list]
    libs: dict[str, list]  # definitions the nodes need
    ids: list[str] = field(default_factory=list)
    at: tuple[float, float] = (0.0, 0.0)


def _font(*more) -> list:
    return ["effects", ["font", ["size", "1.27", "1.27"]], *more]


def _wire(a, b) -> list:
    return ["wire", ["pts", ["xy", num(a[0]), num(a[1])], ["xy", num(b[0]), num(b[1])]], ["stroke", ["width", "0"], ["type", "default"]], ["uuid", QStr(new_id())]]


def _field(name: str, text: str, x: float, y: float, hide: bool, *just) -> list:
    more = ([["justify", *just]] if just else []) + ([["hide", "yes"]] if hide else [])
    return ["property", QStr(name), QStr(text), ["at", num(x), num(y), "0"], _font(*more)]


def _symbol(lib_id: str, lib: list, at, rot: int, ref: str, uid: str, fields: list[list], project: str, path: str) -> list:
    flag = lambda k, d: [k, str(value(lib, k, d) or d)]  # noqa: E731
    return ["symbol", ["lib_id", QStr(lib_id)], ["at", num(at[0]), num(at[1]), str(rot)], ["unit", "1"], flag("exclude_from_sim", "no"),
            flag("in_bom", "yes"), flag("on_board", "yes"), ["dnp", "no"], ["uuid", QStr(uid)], *fields,
            *[["pin", QStr(p["number"]), ["uuid", QStr(new_id())]] for p in pins_of(lib)],
            ["instances", ["project", QStr(project), ["path", QStr(path), ["reference", QStr(ref)], ["unit", "1"]]]]]


def _power_node(lib_id: str, lib: list, name: str, at, up: bool, ref: str, project: str, path: str) -> list:
    """A power symbol with its pin at ``at``, its body above it (``up``) or below."""
    p = pins_of(lib)[0]["at"]
    ys = [y for u in children(lib, "symbol") for g in u[2:] if isinstance(g, list) and g[0] != "pin" for _, y in _points(g)] or [1.0]
    rot = 0 if (sum(ys) / len(ys) >= p[1]) == up else 180
    s = 1 if rot == 0 else -1
    x, y = at[0] - s * p[0], at[1] + s * p[1]
    fields = [_field("Reference", ref, x, y, True), _field("Value", name, at[0], at[1] + (-5.08 if up else 5.08), False)]
    fields += [_field(k, v, x, y, True) for k, v in props(lib).items() if k not in ("Reference", "Value") and not k.startswith(NOT_COPIED)]
    return _symbol(lib_id, lib, (x, y), rot, ref, new_id(), fields, project, path)


def facing(part: Part) -> tuple[int, list[tuple[float, float, str]]]:
    """How to turn the symbol so that its pins stand above each other, and [(y, x, pin number)], the upper pin first."""
    (ax, ay), (bx, by) = (p["at"] for p in part.pins)
    rot = 0 if abs(ay - by) >= abs(ax - bx) else 270
    ends = sorted((*_turn(*p["at"], ["symbol", ["at", "0", "0", str(rot)]])[::-1], p["number"]) for p in part.pins)
    if abs(ends[0][1] - ends[1][1]) > 1e-6:
        raise SchematicRefused(f"the pins of {part.lib_id} do not face each other, so it cannot be drawn in a row")
    return rot, ends


def is_heading(text: str, *which: str) -> bool:
    """One of the tool's headings (or of ``which``), in however many lines."""
    return " ".join(str(text).split()) in (which or HEADINGS)


def _wrapped(text: str, lines: int) -> str:
    words = text.split()
    rows = lambda cut: [" ".join(words[a:b]) for a, b in zip((0, *cut), (*cut, len(words)))]  # noqa: E731
    return "\n".join(min(map(rows, itertools.combinations(range(1, len(words)), min(lines, len(words)) - 1)), key=lambda r: max(map(len, r))))


def draw(part: Part, caps: list[Cap], sch: Schematic, place: Place, per_row: int, taken_refs: set[str], lines: int = 1) -> Block:
    """The heading (in this many ``lines``) and the capacitors in rows, around the origin."""
    rot, ends = facing(part)
    own = place.sheet.libs.get(part.lib_id)  # KiCad draws with the sheet's own definition
    if own is not None and pins_of(own) != part.pins:
        raise SchematicRefused(f"{part.lib_id} on the sheet {place.sheet.file.name} differs from the one in the library: use Update Symbols from Library in KiCad first")
    top, bottom = ends[0][0], ends[1][0]
    libs, nodes = {part.lib_id: part.lib}, []
    n = 1

    def power_ref() -> str:
        nonlocal n
        while (r := f"#PWR{n:03d}") in taken_refs:
            n += 1
        taken_refs.add(r)
        return r

    wide = max(len(t) for c in caps for k, t in c.nets if k != "power") if any(k != "power" for c in caps for k, _ in c.nets) else 0
    text = max(len(c.ref) for c in caps), len(part.fields.get("Value", ""))
    pitch = math.ceil(max(wide * 1.3 + 3.81, max(text) * 1.3 + 6.35, 10.16) / 2.54) * 2.54
    rise = 17.78 + (bottom - top)
    for i, c in enumerate(caps):
        cx, cy = (i % per_row) * pitch, (i // per_row) * math.ceil(rise / 2.54) * 2.54
        fields = [_field("Reference", c.ref, cx + 2.54, cy - 1.27, False, "left"), _field("Value", part.fields.get("Value", ""), cx + 2.54, cy + 1.27, False, "left")]
        fields += [_field(k, v, cx, cy, True) for k, v in part.fields.items() if k not in ("Reference", "Value")]
        nodes.append(_symbol(part.lib_id, part.lib, (cx, cy), rot, c.ref, c.uuid, fields, sch.project, place.path))
        x = cx + ends[0][1]
        for (kind, name), y, d in ((c.nets[0], cy + top, -1), (c.nets[1], cy + bottom, 1)):
            end = (x, y + d * 2.54)
            nodes.append(_wire((x, y), end))
            if kind == "power":
                lib_id, lib = _power_lib(sch, name, place)
                libs[lib_id] = lib
                nodes.append(_power_node(lib_id, lib, name, end, d < 0, power_ref(), sch.project, place.path))
            elif kind == "global":
                nodes.append(["global_label", QStr(name), ["shape", "passive"], ["at", num(end[0]), num(end[1]), "90" if d < 0 else "270"], ["fields_autoplaced", "yes"],
                              _font(["justify", "left" if d < 0 else "right"]), ["uuid", QStr(new_id())]])
            else:
                nodes.append(["label", QStr(name), ["at", num(end[0]), num(end[1]), "0"], _font(["justify", "left", "bottom"]), ["uuid", QStr(new_id())]])
    head = min(b.bounds[1] for nd in nodes for b in item_boxes(nd, libs))
    nodes.insert(0, ["text", QStr(_wrapped(part.heading, lines)), ["exclude_from_sim", "no"], ["at", num(-2.54), num(math.floor(head / GRID) * GRID - GRID), "0"],
                     _font(["justify", "left", "bottom"]), ["uuid", QStr(new_id())]])
    return Block(nodes, libs, [ident(nd) for nd in nodes])


def _power_lib(sch: Schematic, name: str, here: Place) -> tuple[str, list]:
    for place in sorted(sch.places, key=lambda p: p is not here):
        for s in children(place.sheet.tree, "symbol"):
            if is_power(lib := lib_of(place.sheet, s)) and props(s).get("Value") == name:
                return str(lib[1]), lib
    raise SchematicRefused(f"no power symbol for {name} was found in the schematic")


def shift(node: list, dx: float, dy: float) -> None:
    for c in node:
        if isinstance(c, list):
            if c and c[0] in ("at", "xy") and len(c) > 2:
                c[1], c[2] = num(float(c[1]) + dx), num(float(c[2]) + dy)
            elif c:
                shift(c, dx, dy)


def block_bounds(block: Block) -> tuple:
    return shapely.total_bounds([b for n in block.nodes for b in item_boxes(n, block.libs)])


def fit(part: Part, caps: list[Cap], sch: Schematic, place: Place) -> Block:
    """The block in a free corner of the sheet: one row if it fits, else more; the heading in one line if that fits, else wrapped. Raises ``NoRoom``."""
    sheet = place.sheet
    if sheet.taken is None:
        sheet.taken = shapely.union_all([b for n in sheet.tree[1:] if isinstance(n, list) for b in item_boxes(n, sheet.libs)])
        shapely.prepare(sheet.taken)
    taken = [*title_boxes(sch.board, sheet.size), sheet.taken]
    for rows in range(1, len(caps) + 1):
        per = math.ceil(len(caps) / rows)
        if rows > 1 and per == math.ceil(len(caps) / (rows - 1)):
            continue
        for lines in WRAPS:
            block = draw(part, caps, sch, place, per, set(sch.refs()), lines)
            if at := free_spot(sheet, taken, block_bounds(block)):
                for n in block.nodes:
                    shift(n, *at)
                block.at = at
                return block
    b = block_bounds(draw(part, caps, sch, place, len(caps), set(), WRAPS[-1]))
    raise NoRoom(f"there is no free space of {b[2] - b[0]:.0f} x {b[3] - b[1]:.0f} mm for {len(caps)} capacitor{'s' if len(caps) > 1 else ''} on the sheet "
                 f"{sheet.file.name}: make room, or give it a larger paper size, and try again")


def insert(text: str, block: Block) -> tuple[str, list[str]]:
    """The sheet with the block added, and the names of the definitions that had to be added for it."""
    top = spans(text)
    end = next((a for k, a, _ in top if k in ("sheet_instances", "embedded_fonts", "embedded_files")), None)
    end = text.rfind("\n", 0, end) + 1 if end is not None else text.rstrip().rfind(")")
    text = text[:end] + "".join(dump(n, 1) for n in block.nodes) + text[end:]
    lib = next(((a, b) for k, a, b in top if k == "lib_symbols"), None)
    if lib is None:
        raise SchematicRefused("the sheet has no list of symbols")
    added = []
    for name, node in sorted(block.libs.items(), reverse=True):
        inside = [(sexpr.parse(text[a:b])[1], a) for k, a, b in spans(text, lib[0]) if k == "symbol"]
        if any(n == name for n, _ in inside):
            continue
        added.append(name)
        node = renamed(node, name)
        after = next((a for n, a in inside if n > name), None)
        if after is not None:
            at = text.rfind("\n", 0, after) + 1
        elif inside:
            at = text.rfind("\n", 0, _end(text, lib[0])) + 1
        else:  # "(lib_symbols)"
            close = _end(text, lib[0]) - 1
            text = text[:close].rstrip() + "\n" + dump(node, 2) + "\t" + text[close:]
            continue
        text = text[:at] + dump(node, 2) + text[at:]
    return text, added


def _end(text: str, start: int) -> int:
    level = 0
    for m in _PAREN.finditer(text, start):
        c = text[m.start()]
        level += (c == "(") - (c == ")")
        if level == 0:
            return m.end()
    raise SchematicRefused("the file is not complete: its parentheses do not match")


def remove(text: str, ids: set[str], libs: list[str] = ()) -> tuple[str, int]:
    """The sheet without these items, and without those of ``libs`` that nothing uses any more."""
    n = 0
    for kind, a, b in reversed(spans(text)):
        if kind in _NO_PLACE or ident(sexpr.parse(text[a:b])) not in ids:
            continue
        text, n = _cut(text, a, b), n + 1
    name = r'"((?:[^"\\]|\\.)*)"\)'  # a symbol with a "lib_name" uses the sheet's own variant of that name, not the definition called like its "lib_id"
    used = {own or lib for own, lib in re.findall(rf'(?:\(lib_name {name}\s*)?\(lib_id {name}', text)}
    lib = next((a for k, a, _ in spans(text) if k == "lib_symbols"), None)
    if lib is not None and libs:
        for kind, a, b in reversed(spans(text, lib)):
            if kind == "symbol" and (name := sexpr.parse(text[a:b])[1]) in libs and name not in used:
                text = _cut(text, a, b)
        text = re.sub(r"\(lib_symbols\s*\)", "(lib_symbols)", text)
    return text, n


def _cut(text: str, a: int, b: int) -> str:
    a = text.rfind("\n", 0, a) + 1 if not text[text.rfind("\n", 0, a) + 1 : a].strip() else a
    return text[:a] + text[b + 1 if text[b : b + 1] == "\n" else b :]


def clipboard(block: Block) -> str:
    """The block as KiCad copies it (``SCH_IO_KICAD_SEXPR::Format`` for a selection): definitions, then the items, with their
    references relative to the sheet. ``SCH_EDITOR_CONTROL::Paste`` of 9.0.1 keeps a symbol's id and reference unless the reference
    is in use; wires, labels and texts always get new ids. It takes the sheet's own definition of a symbol if there is one."""
    nodes = deepcopy(block.nodes)
    x0, y0 = block.at
    for n in nodes:
        shift(n, -x0, -y0)
        for proj in children(child(n, "instances") or [], "project"):
            for p in children(proj, "path"):
                p[1] = QStr("")
    defs = ["lib_symbols"]
    for name, lib in sorted(block.libs.items()):
        defs.append(renamed(lib, name))
    return dump(defs) + "".join(dump(n) for n in nodes)


# ---- the chosen part --------------------------------------------------------------------------------------


def _library_symbol(path: Path, name: str) -> list | None:
    """A symbol of a library as a schematic holds it: one that extends another gets the other's body."""
    try:
        syms = {str(s[1]): s for s in children(sexpr.parse(path.read_text()), "symbol")}
    except (OSError, ValueError):
        return None
    sym, seen = syms.get(name), set()
    while sym is not None and (base := value(sym, "extends")) is not None:
        if base in seen or str(base) not in syms:
            return None
        seen.add(base)
        body = deepcopy(syms[str(base)])
        for u in children(body, "symbol"):
            u[1] = QStr(re.sub(rf"^{re.escape(str(base))}(?=_\d+_\d+$)", lambda _: name, str(u[1])))
        own = {str(p[1]): p for p in children(sym, "property")}
        body = [own.pop(str(c[1]), c) if isinstance(c, list) and c[0] == "property" else c for c in body]
        k = next((i for i, c in enumerate(body) if isinstance(c, list) and c[0] == "symbol"), len(body))
        body[k:k] = list(own.values())
        ext = child(syms[str(base)], "extends")
        body[1] = QStr(name)
        sym = body if ext is None else [*body, ext]
    return sym


_POLAR = re.compile(r"(?<!un)(?<!non)(?<!non-)polari[sz]ed|electrolytic|tantalum", re.I)


def find_part(sch: Schematic, chosen: dict) -> Part:
    """The symbol of the capacitor picked in Fix parts, and its fields. From its library; if that is gone, from the copy the
    schematic holds; for one known from the board only, from a symbol with the same value and footprint."""
    from . import drc
    from .parts import _lib_tables

    lib_id, lib, fields = chosen.get("lib_id") or "", None, None
    if lib_id:
        nick, _, name = lib_id.partition(":")
        file = _lib_tables(sch.board.parent).get(nick)
        if file and (m := re.match(r"\$\{KICAD\d+_SYMBOL_DIR\}/(.*)", str(file))) and (cli := drc.kicad_cli()):  # KiCad's own libraries
            file = Path(os.path.realpath(cli)).parent.parent / "SharedSupport/symbols" / m[1]
        lib = _library_symbol(file, name) if file and file.exists() else None
        if lib is not None:
            fields = props(lib)
        else:
            lib = next((s.libs[lib_id] for s in sch.sheets.values() if lib_id in s.libs), None)
            fields = props(lib) if lib else None
    leaf = lambda f: (f or "").rpartition(":")[2]  # noqa: E731
    wanted = lib_id
    for same in (str, leaf):  # board and schematic may name the footprint's library differently
        for place, s, _ in sch.symbols() if lib is None else ():
            p = props(s)
            if (str(value(s, "lib_id")) == wanted if wanted else p.get("Value") == chosen.get("value") and p.get("Footprint") and same(p["Footprint"]) == same(chosen.get("footprint") or "")):
                if (lib := lib_of(place.sheet, s)) is not None:
                    fields, lib_id = p, str(value(s, "lib_id"))
                    break
    if lib is None:
        what = lib_id or f"{chosen.get('value')} in {chosen.get('footprint')}"
        raise SchematicRefused(f"the symbol of the chosen capacitor ({what}) was found neither in its library nor in the schematic")
    lib = renamed(lib, lib_id)  # a sheet's own variant is called C_1, for instance
    fields = {k: v for k, v in fields.items() if not k.startswith(NOT_COPIED) and k != "Reference"}
    for k, key in (("Value", "value"), ("Footprint", "footprint")):
        fields[k] = chosen.get(key) or fields.get(k, "")
    words = " ".join([lib_id, *props(lib).values()])
    pins = pins_of(lib)
    if len(pins) != 2 or {p["number"] for p in pins} != {"1", "2"}:
        raise SchematicRefused(f"{lib_id} does not have just the pins 1 and 2, so the tool does not know how to connect it")
    if _POLAR.search(words) or any("+" in p["name"] for p in pins):
        raise SchematicRefused(f"{lib_id} is a polarised capacitor; pick a ceramic one")
    if leaf(fields["Footprint"]).startswith("CP_"):
        raise SchematicRefused(f"{leaf(fields['Footprint'])} is the footprint of a polarised capacitor; pick a ceramic one")
    if not fields["Footprint"]:
        raise SchematicRefused(f"{lib_id} has no footprint, so it cannot be placed on the board")
    return Part(lib_id, lib, fields)
