"""Gerbers and drill files of the board as it is saved, zipped for the fab's upload page. The advisor uploads nothing: you do.

Everything is made from one copy of the file, so a later save cannot mix in, and the board, its project and your own Gerber folder are only read.
The settings are those of JLCPCB's help page for KiCad 9. They are passed to kicad-cli one by one, and what it wrote is checked before anything
is kept. Two things of KiCad 9.0.1 were measured and are dealt with here:
- a board set to "use drill/place file origin" gets the coordinates of the absolute origin, but a header that says they are shifted
  (``SameCoordinates``). The copy is therefore exported with that setting off.
- its job file (.gbrjob) numbers the inner layers wrongly (L5 and L7 on a 4-layer board; the Gerbers themselves say L2 and L3). It is left out."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel
from shapely import STRtree
from shapely.geometry import Point

from . import drc, kicad_bridge, kicad_run
from .analysis import file_fingerprint, unfilled_zones
from .board import UnsupportedBoardFormat, load_board, via_layers
from .items import FILLS, Reader, edits, lines
from .writer import lock_file

SITE = "https://jlcdfm.com/"
NOTICE = "Nothing has been uploaded. If you drop this zip on JLCDFM, you hand the design to JLCPCB."
POURS = "The Gerbers show the pours as they were last filled and saved. Whether that was before your last edits can only partly be told from the file; B in KiCad fills them again."
MAX_ZIP = 50_000_000  # bytes; the upload page takes 50 MB
MAX_LINES = 12
OVERLAP_MM = 0.02  # own choice: a pour that reaches this deep into other copper was not poured around it
OUTER = [("F.Mask", "Soldermask,Top"), ("B.Mask", "Soldermask,Bot"), ("F.Silkscreen", "Legend,Top"), ("B.Silkscreen", "Legend,Bot")]
PASTE = [("F.Paste", "Paste,Top"), ("B.Paste", "Paste,Bot")]
ASKED = {"F.Silkscreen": "F.SilkS", "B.Silkscreen": "B.SilkS"}  # kicad-cli wants the names from the file
GERBER_ARGS = ["--precision", "6"]  # 4.6 in mm; Protel extensions, X2 and netlist attributes are on unless switched off
DRILL_ARGS = ["--format", "excellon", "--drill-origin", "absolute", "--excellon-zeros-format", "decimal", "--excellon-oval-format", "alternate",
              "--excellon-units", "mm", "--excellon-separate-th"]
SETTINGS = {"gerber": "RS-274X with X2 and netlist attributes, 4.6 in mm, Protel file extensions, absolute origin",
            "drill": "Excellon in mm, decimal, absolute origin, alternate mode for oval holes, separate files for plated and unplated holes"}


class ExportFailed(RuntimeError):
    """Nothing was kept."""


# ---- unsaved edits ------------------------------------------------------------------------------------------

# KiCad's own Python writes the saved file again, as KiCad would without any edit
_AGAIN = "import sys, pcbnew\npcbnew.SaveBoard(sys.argv[2], pcbnew.LoadBoard(sys.argv[1]), True)\n"


def _kicad_python() -> str | None:
    """A Python that can load boards the way the installed KiCad does; None if there is none."""
    cli = drc.kicad_cli()
    return _python_beside(cli, sys.platform) if cli else None


@lru_cache(maxsize=4)
def _python_beside(cli: str, platform: str) -> str | None:
    """On macOS the one inside the app. Elsewhere KiCad uses the system's: the python3 next to kicad-cli or in the path, if it finds pcbnew of the same version."""
    home = Path(cli).resolve().parent
    if platform == "darwin":
        p = home.parent / "Frameworks/Python.framework/Versions/Current/bin/python3"
        return str(p) if p.exists() else None
    ask = "import pcbnew; print(pcbnew.GetBuildVersion())"
    for p in dict.fromkeys([*(str(d / "python3") for d in (Path(cli).parent, home)), "/usr/bin/python3", shutil.which("python3") or ""]):
        if not p or not Path(p).exists():
            continue
        try:
            r = subprocess.run([p, "-I", "-c", ask], capture_output=True, text=True, timeout=30, env=kicad_run.kicad_env())
        except (OSError, subprocess.SubprocessError):
            continue
        said, mine = re.search(r"\d+\.\d+\.\d+", r.stdout), re.search(r"\d+\.\d+\.\d+", drc.cli_version())
        if r.returncode == 0 and said and mine and said[0] == mine[0]:
            return p
    return None


def _written_again(data: bytes, project: bytes | None) -> bytes | None:
    """The saved board as this KiCad writes it. None if that could not be done."""
    py = _kicad_python()
    if not py:
        return None
    with kicad_run.folder("emc-same-") as d:
        src, dst = Path(d) / "b.kicad_pcb", Path(d) / "again.kicad_pcb"
        src.write_bytes(data)
        if project is not None:
            src.with_suffix(".kicad_pro").write_bytes(project)
        with kicad_run.label("whether KiCad has unsaved edits"):
            r = kicad_run.run(["/usr/bin/env", f"KICAD_CONFIG_HOME={d}/cfg", py, "-I", "-c", _AGAIN, str(src), str(dst)], 120)
        return dst.read_bytes() if r.returncode == 0 and dst.exists() else None


def _edits(old: bytes, new: bytes, project: bytes | None) -> list[str]:
    r = Reader()
    a, b = r.read(old, project), r.read(new, project)
    out = [t for t, _ in lines(edits(a, b)[0])]
    if not out:  # a refill alone is no edit there, but it changes the Gerbers
        n = (Counter(_fills(b)) - Counter(_fills(a))).total() or (Counter(_fills(a)) - Counter(_fills(b))).total()
        out += [f"~ {n} zone{'s' if n > 1 else ''} filled again"] if n else []
    return out


def _fills(items) -> list[str]:
    return [repr(got) for x in items.items if x.kind == "zone" and (got := [k for k in x.node if isinstance(k, list) and k and k[0] in FILLS])]


_told: dict[tuple, list[str]] = {}  # the last answer, for the two texts it was about


def not_saved(data: bytes, live: bytes, project: bytes | None) -> list[str] | None:
    """What KiCad's board ``live`` has and the saved file has not, an item a line; None if it can't be told. A file does not come back
    from KiCad as it was written: another version, or its own formatting, changes hundreds of items. So where the two differ,
    KiCad's board is held against the same file written again by KiCad, and only what is left counts. That takes seconds: not for a click."""
    if live == data:
        return []
    key = tuple(hashlib.sha1(x or b"").digest() for x in (data, live, project))
    if key not in _told:
        try:
            if found := _edits(data, live, project):
                if (again := _written_again(data, project)) is None:
                    return None
                found = _edits(again, live, project)
        except Exception:  # an unknown format, a stopped KiCad: then it is said that it is not known
            return None
        _told.clear()
        _told[key] = found
    return list(_told[key])


def unsaved_edits(path: Path, data: bytes, project: bytes | None) -> dict:
    """Does KiCad have edits that are not in ``data``? {"state": "none" | "edits" | "unknown", "count", "lines", "text"}."""
    def out(state, text, found=()):
        return {"state": state, "count": len(found) if state != "unknown" else None, "lines": list(found)[:MAX_LINES], "text": text}

    try:
        live = kicad_bridge._now(kicad_bridge.open_board(str(path)).get_as_string).encode()
    except kicad_bridge.KiCadBusy:
        return out("unknown", "KiCad is busy (a tool is active or a dialog is open), so it can't be told whether it has unsaved edits. Press Esc there and try again.")
    except kicad_bridge.KiCadUnavailable:
        if lock_file(path) is None:
            return out("none", "The board is not open in KiCad.")
        return out("unknown", "The board seems to be open in KiCad, which does not answer, so it can't be told whether it has unsaved edits.")
    if (found := not_saved(data, live, project)) is None:
        return out("unknown", "KiCad has this board open, and it can't be told whether it has unsaved edits.")
    n = len(found)
    return out("edits", f"KiCad has {n} unsaved change{'s' if n > 1 else ''} on this board.", found) if n else out("none", "KiCad has no unsaved edits on this board.")


# ---- the copy --------------------------------------------------------------------------------------------------


def snapshot(path: Path) -> dict:
    """The board and its project, read once. ``sha1`` is the one the analysis goes by."""
    for _ in range(20):
        before = path.stat()
        data = path.read_bytes()
        after = path.stat()
        if (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size) and data.rstrip().endswith(b")"):
            break
        time.sleep(0.1)  # it is being saved
    else:
        raise ExportFailed(f"{path.name} is being written all the time, or it is cut short, so nothing was exported.")
    pro = path.with_suffix(".kicad_pro")
    return {"data": data, "project": pro.read_bytes() if pro.exists() else None, "fp": file_fingerprint(path, data), "saved_at": before.st_mtime, "at": time.time()}


# ---- what to know about the board ------------------------------------------------------------------------------------


def _some(xs: list[str]) -> str:
    xs = list(dict.fromkeys(xs))
    return ", ".join(xs[:4]) + (f" and {len(xs) - 4} more" if len(xs) > 4 else "")


def overrun(board) -> list[tuple[str, str]]:
    """[(layer, net of the pour)] where a pour lies on a trace, an SMD pad or a hole of another net: that came there after the pour was made. A pour
    can be old without this, for example where a trace was only taken away. Not looked at: the rings of vias and plated holes, which a board
    can leave out on layers that do not use them, and the pour's own outline, which rounded corners may cross."""
    by_layer: dict[str, list] = {}

    def add(net, layers, g):
        for l in layers if not g.is_empty else ():
            by_layer.setdefault(l, []).append((net, g))

    for t in board.tracks:
        add(t.net, [t.layer], t.line.buffer(max(t.width / 2 - OVERLAP_MM, 0.001)))
    for v in board.vias:
        add(v.net, via_layers(board, v), Point(v.at).buffer(v.drill / 2))
    for p in board.pads:
        add(p.net, p.layers, p.poly.centroid.buffer(OVERLAP_MM) if p.kind == "smd" else Point(p.at).buffer(OVERLAP_MM))
    trees = {l: STRtree([g for _, g in xs]) for l, xs in by_layer.items()}
    ties = {p.net for fp in board.footprints if re.search(r"net.?tie", fp.lib_id, re.I) for p in fp.pads}
    out = set()
    for z in board.zones:
        if z.keepout or z.graphic:
            continue
        for l, polys in z.fills.items():
            if l in trees and any((n := by_layer[l][i][0]) != z.net and not {n, z.net} <= ties for p in polys for i in trees[l].query(p, "intersects")):
                out.add((l, z.net))
    return sorted(out)


def board_warnings(board) -> list[dict]:
    out = []
    if missing := unfilled_zones(board):
        out.append({"code": "pours_missing", "message": f"{len(missing)} zone{'s have' if len(missing) > 1 else ' has'} no fill in the file ({_some([f'{z.net} on {l}' for z, l, _ in missing])}), "
                    "so that copper is missing from the Gerbers. In KiCad press B, save, and export again."})
    if old := overrun(board):
        out.append({"code": "pours_old", "message": f"Some pours do not fit the board any more ({_some([f'{n} on {l}' for l, n in old])}): they were filled before the last edits, "
                    "and the Gerbers show them as they are in the file. In KiCad press B, save, and export again."})
    if board.outline is None:
        out.append({"code": "no_outline", "message": "Edge.Cuts has no closed board outline, so the fab cannot tell the shape of the board."})
    return out


def fab_check(order: dict | None, build: str, path: Path, sha1: str) -> dict:
    """What the advisor's own fab check says about exactly this file: {"state", "build", "message"}. ``order``: the server's ``state.order``."""
    def out(state, message):
        return {"state": state, "build": build or None, "message": message}

    if not build:
        return out("not_chosen", "This board was not checked against a fab's limits here: no fab is picked in Setup.")
    if not order or tuple(order["at"][:2]) != (path, sha1) or order["at"][2][0] != build:
        return out("not_run", "The advisor's fab check has not run on this version of the board.")
    if order["state"] != "done":
        return out("running", "The advisor's fab check is still running on this version of the board.")
    s = order["summary"]
    if not s.get("ran"):
        return out("failed", s.get("message") or "The advisor's fab check could not run on this version of the board.")
    text = s["message"].replace("are listed below with the reason", "are listed with the fab check")
    return out("errors" if s["meets"] is False else "incomplete" if s["meets"] is None else "nothing_found", text)


# ---- the export -------------------------------------------------------------------------------------------------


def _cli(cli: str, args: list[str], src: Path, out: Path, what: str) -> str:
    with kicad_run.label(what):
        r = kicad_run.run([cli, "pcb", "export", *args, "-o", f"{out}/", str(src)], 600)
    said = f"{r.stdout}\n{r.stderr}"
    if r.returncode:
        why = [x for x in said.splitlines() if x.strip() and not x.startswith("Fontconfig")]
        raise ExportFailed(f"KiCad could not write {what} ({' '.join(why)[:300] or f'it ended with code {r.returncode}'}). Nothing was kept.")
    return said


def _function(f: Path) -> str:
    m = re.search(r"TF\.FileFunction,([^*\n]+)", f.read_bytes()[:4000].decode("utf-8", "replace"))
    return m[1].strip() if m else ""


def plain(name: str, fallback: str = "board") -> str:
    """``name`` in plain letters, digits, dash and underscore."""
    text = unicodedata.normalize("NFKD", name.replace("ß", "ss")).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9_]*-[^A-Za-z0-9_]*|[^A-Za-z0-9_-]+", lambda m: "-" if "-" in m[0] else "_", text).strip("-_")[:60].strip("-_") or fallback


def _sorted_out(made: Path, copper: list[str], paste: bool, name: str) -> tuple[list[dict], list[str]]:
    """What KiCad wrote, by what each file says it is and not by its name (that follows the names you gave the layers).
    ([{"src", "name", "layer", "what"}], layers it did not write). Raises where it is not what was asked for."""
    top = len(copper)
    want = {f"Copper,L{i},{'Top' if i == 1 else 'Bot' if i == top else 'Inr'}": l for i, l in enumerate(copper, 1)}
    want |= {f: l for l, f in [*OUTER, *(PASTE if paste else [])]} | {"Profile,NP": "Edge.Cuts"}
    order, files, drills = list(want), [], []
    for f in sorted(made.iterdir()):
        if f.suffix == ".gbrjob":
            continue
        what, text = _function(f), f.read_bytes()[:4000].decode("utf-8", "replace")
        if f.suffix == ".drl":
            if not re.search(r"^METRIC", text, re.M) or "absolute / metric / decimal" not in text or not (m := re.fullmatch(r"(Plated|NonPlated),(\d+),(\d+),(\w+)", what)):
                raise ExportFailed(f"KiCad wrote a drill file with other settings than asked for ({f.name}). Nothing was kept.")
            a, b = int(m[2]), int(m[3])
            kind = "holes of the whole board" if (a, b) == (1, top) else f"holes from L{a} to L{b}"
            part = m[4] if (a, b) == (1, top) else f"{'PTH' if m[1] == 'Plated' else 'NPTH'}-L{a}-L{b}"
            drills.append({"src": f, "name": f"{name}-{part}.drl", "layer": None, "what": f"{'plated' if m[1] == 'Plated' else 'unplated'} {kind}"})
        elif what in want and "%FSLAX46Y46*%" in text and "%MOMM*%" in text and "%TF.SameCoordinates,Original*%" in text:
            layer = want.pop(what)
            files.append({"src": f, "name": f"{name}-{layer.replace('.', '_')}{f.suffix}", "layer": layer, "what": "copper" if layer in copper else "board outline" if layer == "Edge.Cuts" else
                          {"M": "solder mask", "S": "silkscreen", "P": "solder paste"}[layer[2]], "at": order.index(what)})
        else:
            raise ExportFailed(f"KiCad wrote a Gerber file with other settings than asked for ({f.name}). Nothing was kept.")
    left = list(want.values())
    if gone := [l for l in left if l in copper or l == "Edge.Cuts"]:
        raise ExportFailed(f"KiCad did not write {', '.join(gone)}. Nothing was kept.")
    if len({d["name"] for d in drills}) != len(drills) or not {f"{name}-PTH.drl", f"{name}-NPTH.drl"} <= {d["name"] for d in drills}:
        raise ExportFailed("KiCad did not write the drill files for plated and unplated holes. Nothing was kept.")
    files.sort(key=lambda x: x.pop("at"))
    return files + sorted(drills, key=lambda d: ("NPTH" in d["name"], d["name"])), left


def export_dir(path: Path) -> Path:
    return path.parent / f"{path.stem}-emc-gerbers"


def _place(tmp: Path, folder: Path, stem: str) -> Path:
    """Under its real name only once it is whole, and never over another file."""
    folder.mkdir(exist_ok=True)
    part = folder / f".{stem}.{os.getpid()}-{threading.get_ident()}.part"
    try:
        shutil.copyfile(tmp, part)
        for k in range(1, 1000):
            dst = folder / f"{stem}{f'-{k}' if k > 1 else ''}.zip"
            try:
                os.link(part, dst)  # fails if it exists, unlike a rename
                return dst
            except FileExistsError:
                continue
            except OSError:  # a disk without links
                with open(dst, "xb") as f, open(part, "rb") as g:
                    shutil.copyfileobj(g, f)
                return dst
        raise ExportFailed(f"There are too many files called {stem} already.")
    finally:
        part.unlink(missing_ok=True)


def export(path: Path, snap: dict, paste: bool = False) -> dict:
    """Write the zip from ``snap``. Raises ``ExportFailed`` with a plain message; then nothing is left behind."""
    cli = drc.kicad_cli()
    if not cli:
        raise ExportFailed("kicad-cli was not found, so no Gerbers could be made. Install KiCad, or set KICAD_CLI to its path.")
    version = re.search(rb'\(version\s+"?(\d+)', snap["data"][:2000])
    if version and drc.newer_than_cli(version[1].decode()):
        raise ExportFailed(f"This board was saved by a newer KiCad than the one installed here (KiCad {drc.cli_version()}), which cannot open it. "
                           "Update KiCad on this computer, or make the Gerbers in the KiCad that saved the board.")
    with kicad_run.folder("emc-gerbers-") as d:
        src, made = Path(d) / path.name, Path(d) / "out"  # the real name: texts on the board may show it
        made.mkdir()
        src.write_bytes(re.sub(rb"\(useauxorigin\s+(?:yes|true)\)", b"(useauxorigin no)", snap["data"]))
        if snap["project"] is not None:  # it holds the text variables
            src.with_suffix(".kicad_pro").write_bytes(snap["project"])
        try:
            board = load_board(src)
        except UnsupportedBoardFormat as e:
            raise ExportFailed(str(e)) from e
        layers = [*board.copper_layers, *(ASKED.get(l, l) for l, _ in [*OUTER, *(PASTE if paste else [])]), "Edge.Cuts"]
        with ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(kicad_run.carry(_cli), cli, ["gerbers", "--layers", ",".join(layers), *GERBER_ARGS], src, made, "the Gerbers"),
                    pool.submit(kicad_run.carry(_cli), cli, ["drill", *DRILL_ARGS], src, made, "the drill files"),
                    pool.submit(board_warnings, board)]
            said, warnings = jobs[0].result(), None
            jobs[1].result()
            warnings = jobs[2].result()
        name = plain(path.stem)
        files, left = _sorted_out(made, board.copper_layers, paste, name)
        if left:
            warnings.append({"code": "no_layer", "message": f"KiCad wrote no {_some(left)}: the board does not use {'them' if len(left) > 1 else 'it'}."})
        if fonts := re.findall(r"Font '(.+?)' not found; substituting '(.+?)'", said):
            warnings.append({"code": "font_replaced", "message": f"Not installed on this computer: {_some([a for a, _ in fonts])}. KiCad drew that text in another font."})
        tmp = Path(d) / "z.zip"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            for f in files:
                z.write(f["src"], f["name"])
        size = tmp.stat().st_size
        if size > MAX_ZIP:
            warnings.append({"code": "too_big", "message": f"The zip has {size / 1e6:.0f} MB. JLCPCB takes 50 MB at most."})
        stem = f"{name}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(snap['at']))}-{snap['fp']['sha1'][:8]}"
        dst = _place(tmp, export_dir(path), stem)
    return {"zip": {"path": str(dst), "name": dst.name, "folder": str(dst.parent), "bytes": size,
                    "files": [{"name": f["name"], "layer": f["layer"], "what": f["what"], "bytes": f["bytes"]} for f in _sizes(dst, files)]},
            "copper_layers": board.copper_layers, "kicad": drc.cli_version(), "settings": SETTINGS, "warnings": warnings}


def _sizes(z: Path, files: list[dict]) -> list[dict]:
    with zipfile.ZipFile(z) as f:
        return [{**x, "bytes": f.getinfo(x["name"]).file_size} for x in files]


# ---- the routes --------------------------------------------------------------------------------------------------


class ExportReq(BaseModel):
    unsaved: str = ""  # your answer if KiCad has unsaved edits: "save" them first, or export "without" them
    paste: bool = False  # the paste layers too: only for a stencil or for assembly


class ShowReq(BaseModel):
    name: str


CHOICES = [{"value": "save", "label": "Save in KiCad, then export"}, {"value": "without", "label": "Export the saved file without them"}]


def add_routes(app, _require, the_order) -> None:
    """``the_order()``: (the server's fab check, the fab build picked)."""
    busy = threading.Lock()

    def save(path: Path) -> None:
        try:
            kicad_bridge._now(kicad_bridge.open_board(str(path)).save)
        except kicad_bridge.KiCadBusy:
            raise HTTPException(409, "KiCad is busy: a tool is active, or a dialog is open. It saved nothing and nothing was exported. Press Esc in the PCB editor, then try again") from None
        except kicad_bridge.KiCadUnavailable as e:
            raise HTTPException(503, f"KiCad did not save the board, so nothing was exported: {e}. Save it in KiCad, then try again") from None

    @app.post("/api/fab/export")
    def fab_export(req: ExportReq):
        """Gerbers and drill files of the saved board as one zip beside it. Unsaved edits in KiCad are asked about first: ``needs`` is "choice" then."""
        path, _ = _require()
        if req.unsaved not in ("", "save", "without"):
            raise HTTPException(422, 'unsaved is "save" or "without"')
        if not busy.acquire(blocking=False):
            raise HTTPException(409, "an export is running; wait for it")
        try:
            if req.unsaved == "save":
                save(path)
            snap = snapshot(path)
            left = unsaved_edits(path, snap["data"], snap["project"])
            if left["state"] != "none" and req.unsaved != "without":
                return {"needs": "choice", "unsaved": left, "choices": CHOICES}
            with kicad_run.Run():
                out = export(path, snap, req.paste)
            order, build = the_order()
            fab = fab_check(order, build, path, snap["fp"]["sha1"])
            warnings = []
            if left["state"] == "edits":
                warnings.append({"code": "unsaved_left_out", "message": f"{left['text']} They are not in these Gerbers."})
            elif left["state"] == "unknown":
                warnings.append({"code": "unsaved_unknown", "message": f"{left['text']} These Gerbers show the saved file only."})
            warnings += out.pop("warnings")
            if fab["state"] != "nothing_found":
                warnings.append({"code": "fab_errors" if fab["state"] == "errors" else "fab_not_checked", "message": fab["message"]})
            try:
                later = file_fingerprint(path)["sha1"] != snap["fp"]["sha1"]
            except OSError:
                later = True
            if later:
                warnings.append({"code": "saved_since", "message": "The board was saved again meanwhile. These Gerbers show the version from before."})
            return {"done": True, **out, "board": {"name": path.name, "path": str(path), "sha1": snap["fp"]["sha1"], "saved_at": snap["saved_at"]}, "exported_at": snap["at"],
                    "unsaved": left, "fab_check": fab, "warnings": warnings, "site": SITE, "notice": NOTICE, "pours": POURS}
        except ExportFailed as e:
            raise HTTPException(422, str(e)) from None
        except (kicad_run.Stopped, kicad_run.TooLong) as e:
            raise HTTPException(503, f"The export did not finish: {e}. Nothing was kept") from None
        except OSError as e:
            raise HTTPException(500, f"The zip could not be written ({e.strerror or type(e).__name__}). Nothing was kept") from None
        finally:
            busy.release()

    @app.post("/api/fab/export/show")
    def show(req: ShowReq):
        """The zip in Finder, to drag it from there."""
        path, _ = _require()
        folder = export_dir(path)
        f = folder / req.name
        if Path(req.name).name != req.name or f.suffix != ".zip" or not f.is_file():
            raise HTTPException(404, f"there is no such zip in {folder.name}")
        try:
            subprocess.run(["open", "-R", str(f)], check=True, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            raise HTTPException(501, f"The Finder could not be opened. The zip is in {folder}") from None
        return {"shown": str(f)}
