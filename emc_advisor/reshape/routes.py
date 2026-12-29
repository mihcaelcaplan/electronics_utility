"""The reshape helper over HTTP: which zones there are, what an outline would look like, and writing it.

``preview`` changes nothing. ``apply`` works the outline out again from the same request, so what is written is what was shown, and then
goes the way of every write (``server.py``): one write at a time, KiCad saves first if it has the board open, KiCad's check before anything
is written, a restore point, a record for ``/api/batch/rollback``, and a new analysis."""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, fields
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import kicad_run
from ..drc import DrcUnavailable, rules_key
from ..project import load_setup, save_setup
from ..writer import WriteRefused, make_restore_point
from . import check, kicad_io
from .types import Context, Options, Outline, Piece

router = APIRouter()
KEPT_CONTEXTS = 24  # one for each layer of the zones looked at last


class ReshapeReq(BaseModel):
    zone: str
    index: int = 0
    layer: str = ""
    options: dict = {}
    nudges: dict[str, tuple[float, float]] = {}
    sha1: str = ""


def _server():
    """Its state and its way of writing. Asked for when needed: server.py includes this router."""
    from .. import server

    return server


# ---- what the page gets ---------------------------------------------------------------------------


def piece_json(p: Piece) -> dict:
    return {"start": list(p.start), "end": list(p.end), **({"mid": list(p.mid)} if p.mid else {})}


def outline_json(o: Outline) -> list[dict]:
    return [piece_json(p) for p in o.pieces]


class Zones:
    """The zones of the open board, read once for each version of its file, and the surroundings of those looked at."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.key: tuple | None = None
        self.zones: list[kicad_io.FileZone] = []
        self.near: OrderedDict[tuple, Context] = OrderedDict()

    def of(self, path: Path, sha1: str) -> list[kicad_io.FileZone]:
        with self.lock:
            if self.key != (path, sha1):
                from ..analysis import file_fingerprint

                text = path.read_text()
                if file_fingerprint(path)["sha1"] != sha1:
                    raise HTTPException(409, "the board changed on disk since the analysis; re-analyse first")
                self.zones, self.key = kicad_io.read_zones(text), (path, sha1)
                self.near.clear()
            return self.zones

    def context(self, board, sha1: str, uuid: str, layer: str) -> Context:
        from .around import context

        key = (str(board.path), sha1, uuid, layer)
        if key not in self.near:
            self.near[key] = context(board, uuid, layer)
            while len(self.near) > KEPT_CONTEXTS:
                self.near.popitem(last=False)
        return self.near[key]


seen = Zones()


def _open(sha1: str = "") -> tuple[Path, object, str, list[kicad_io.FileZone]]:
    """The open board: its path, the board that was analysed, its version, its zones. 409 if the page or the file is at another version."""
    s = _server()
    path, res = s._require()
    s._current_or_409(path, res)
    with s.state.lock:
        board, now = s.state.board, s.state.sha1
    if sha1 and sha1 != now:
        raise HTTPException(409, "the board has changed since these zones were read; look at them again")
    return path, board, now, seen.of(path, now)


def _layers(board, z: kicad_io.FileZone) -> list[str]:
    """Copper layers by name: a zone may say "F&B.Cu"."""
    return next((list(b.layers) for b in board.zones if b.uuid == z.uuid), list(z.layers))


@router.get("/api/reshape/zones")
def zones():
    from .fit import CURVES

    _, board, sha1, found = _open()
    out = [{"uuid": z.uuid, "net": z.net, "layers": _layers(board, z), "outlines": [outline_json(o) for o in z.outlines[:1]], "why_not": z.why_not} for z in found]
    out += [{"uuid": z.uuid, "net": z.net, "layers": list(z.layers), "outlines": [], "why_not": "it is a drawn shape, not a zone: it has no outline that KiCad fills"} for z in board.zones if z.graphic]
    return {"zones": out, "curves": [{"name": n, "about": a} for n, a in dict(CURVES).items()], "sha1": sha1}


def _options(given: dict) -> Options:
    from .fit import CURVES

    known = {f.name for f in fields(Options)}
    if odd := sorted(set(given) - known):
        raise HTTPException(422, f"unknown option: {', '.join(odd)}")
    o = Options(**given)
    if o.curve not in dict(CURVES):
        raise HTTPException(422, f"unknown curve: {o.curve}")
    number = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)  # noqa: E731
    if not (number(o.tolerance_mm) and o.tolerance_mm > 0 and number(o.min_radius_mm) and o.min_radius_mm >= 0):
        raise HTTPException(422, "the tolerance must be more than 0 mm and the smallest radius not less than 0 mm")
    if not isinstance(o.follow, bool) or not (o.mirror is None or type(o.mirror) is int):
        raise HTTPException(422, "follow is yes or no, and mirror the number of an axis")
    if getattr(o, "mirror_keep", "larger") not in ("larger", "left", "right"):
        raise HTTPException(422, "mirror_keep is larger, left or right")
    return o


def _shape(req: ReshapeReq) -> tuple[dict, Path, str, Outline | None, kicad_io.FileZone]:
    """(the answer of a preview, the board, its version, the outline to write, the zone)."""
    from .fit import reshape

    path, board, sha1, found = _open(req.sha1)
    if any(z.uuid == req.zone and z.graphic for z in board.zones):
        raise HTTPException(422, "that is a drawn shape, not a zone: it has no outline that KiCad fills")
    if not req.zone or (z := next((z for z in found if z.uuid == req.zone), None)) is None:
        raise HTTPException(404, "that zone is not on the board")
    if z.why_not:
        old = z.outlines[0] if z.outlines else Outline(())
        return {"outline": outline_json(old), "handles": [], "notes": [], "moved_mm": 0.0, "guides": [], "axes": [], "problems": [f"This zone cannot be reshaped: {z.why_not}."]}, path, sha1, None, z
    if req.index != 0:
        raise HTTPException(422, "only the outer outline of a zone can be reshaped")
    layers, options, old = _layers(board, z), _options(req.options), z.outlines[0]
    if (layer := req.layer or layers[0]) not in layers:
        raise HTTPException(422, f"that zone is not on {layer}")
    with _server().state.geo:  # one geometry job at a time, as everywhere
        near = {l: seen.context(board, sha1, z.uuid, l) for l in layers}
        around = near[layer]
        if options.mirror is not None and not 0 <= options.mirror < len(around.axes):
            raise HTTPException(422, "there is no such axis")
        bad = ""
        try:
            got = reshape(old, options, around, {k: tuple(v) for k, v in req.nudges.items()})
            new = kicad_io.as_written(got.outline)
        except WriteRefused as e:
            bad = str(e)
        except ValueError as e:  # PART 2's MirrorError has words for the user; anything else is a fault of ours
            if type(e).__name__ != "MirrorError":
                raise
            bad = str(e)
        axes = [asdict(a) for a in around.axes]
        guides = [{"piece": piece_json(g.piece), "gap": g.gap, "what": g.what} for g in around.guides]
        if bad:
            return {"outline": outline_json(old), "handles": [], "notes": [], "moved_mm": 0.0, "guides": guides, "axes": axes, "problems": [bad[:1].upper() + bad[1:]]}, path, sha1, None, z
        against = check.problems(old, new, near)
    said = {"outline": outline_json(new), "handles": [{"id": h.id, "at": list(h.at), "kind": h.kind} for h in got.handles], "notes": list(got.notes),
            "moved_mm": got.moved_mm, "guides": guides, "axes": axes, "problems": against}
    return said, path, sha1, new, z


@router.post("/api/reshape/preview")
def preview(req: ReshapeReq):
    return _shape(req)[0]


# ---- writing --------------------------------------------------------------------------------------


@router.post("/api/reshape/apply")
def apply(req: ReshapeReq, request: Request):
    with _server()._write_job(request, "Writing the new outline") as step:
        return _apply(req, step)


def _apply(req: ReshapeReq, step) -> dict:
    s = _server()
    state = s.state
    if why := state.kicad_too_old():
        raise HTTPException(409, f"{why} Nothing was written.")
    said, path, sha1, new, z = _shape(req)
    no = lambda why, **more: {**said, "written": False, "why": why, **more}  # noqa: E731
    if said["problems"] or new is None:
        return no(" ".join(said["problems"]))
    if new == kicad_io.as_written(z.outlines[0]):
        return no("The outline is already like this.")
    step("Checking with KiCad what is open")
    hook = s._kicad_hook(path)
    build, gate = state.gate[0], state.gate
    run = state._write_run = kicad_run.Run()
    try:
        with run:
            text = path.read_text()
            run.stage(3 * kicad_run.seconds(text) * (1.5 if build else 1))
            step("Filling the pours again")
            c = check.candidate(path, z.uuid, req.index, new)
            run.check()
            step(f"Checking the board against {s._rules_text(build)}")
            check.check(path, c, build)
            run.check()
    except (DrcUnavailable, kicad_run.Stopped, kicad_run.TooLong) as e:
        raise HTTPException(503, f"The new outline could not be checked, so nothing was written: {run.stopped or e}")
    except WriteRefused as e:
        raise HTTPException(409, str(e))
    finally:
        state._write_run = None
    found = {"errors": c.errors, "warnings": c.warnings, "filled": c.filled}
    if c.errors:
        own = len(c.errors) - len(c.by_refill)
        return no("KiCad's check finds errors that the board does not have now. Nothing was written." if own else
                  "The fill in the file is out of date: filled again, the board breaks rules with its old outline as well. Nothing was written. "
                  "In KiCad press B to fill the zones, save, and try again.", check=found)
    if state.gate != gate or rules_key(path) != gate[1]:
        raise HTTPException(409, "the project's rules or the fab changed while the outline was being checked; nothing was written. Write again.")
    step("Saving a restore point and writing the board")
    now = time.time()
    layers = ", ".join(_layers(state.board, z))
    record = {
        "id": f"b{int(now * 1000)}", "at": now, "target": "board", "group": "", "vias": [], "zones": c.zones, "track_edits": [],
        "counts": {"vias": 0, "tracks": 0, "zones": len(c.zones), "moves": 0},
        "findings": [{"id": z.uuid, "title": f"New outline for the {z.net or 'unconnected'} zone on {layers}", "metric": "", "before": None, "after": None, "unit": "", "move": True}],
        "held_back": [], "rolled_back": None, "fab_build": build,
        "restore_point": str(make_restore_point(path)), "written_to": str(path), "reloaded_in_kicad": hook is not None,
    }
    # as a batch does it: what a roll back needs is on disk before the board changes
    setup = load_setup(path)
    setup.batches.append({**record, "unfinished": True})
    try:
        save_setup(path, setup)
    except OSError as e:
        raise HTTPException(500, f"the record a roll back needs could not be saved next to the board ({e}); nothing was written")
    try:
        s._write_in_place(path, c.text, hook, sha1)
    except BaseException:
        s._forget_unwritten(path, record["id"], c.text)
        raise
    setup = load_setup(path)
    setup.batches = [record if x.get("id") == record["id"] else x for x in setup.batches]
    try:
        save_setup(path, setup)
    except OSError:
        pass  # the record stays, marked as not confirmed: it can be rolled back all the same
    step("Re-analysing the written board")
    s._reopen_written(path, f"The new outline was written to {path.name}")
    if c.filled == "cut":
        said["notes"] = [*said["notes"], "KiCad's Python was not found, so the old fill was only cut to the new outline. In KiCad press B to fill the zones, save, and check again."]
    return {**said, "written": True, "why": "", "check": found, "batch_id": record["id"]}
