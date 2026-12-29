"""What a new zone outline does to the board, worked out before anything is written.

``problems``: what speaks against the outline by its shape alone, in milliseconds. ``Candidate``: the very text that would be written,
with the pours filled again, and what KiCad's check says to it that it did not say before.

**Filling.** kicad-cli 9 cannot fill zones, and a new outline can need copper where there was none. KiCad's own Python can: it fills the
board as it is and the board with the new outline, both on temporary copies, and only the zones whose fill differs between the two are
taken over (a neighbour gives way, say). Whatever else is stale in the file stays as it is. Without that Python the old fill is cut
to the new outline: never too much copper, but none yet where the outline grew.

**Checking** is ``drc.py``'s, as for a fix: the zones that change are its edits, so a new violation is held against them by the same rules.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np
import shapely
from shapely.geometry import LineString, Polygon

from .. import drc, kicad_run
from ..fab_export import _kicad_python
from ..fixes import ZoneEdit, keyhole
from ..sexpr import children, fvalue, parse, value
from ..writer import _add_fill, _coords, _drop_fill, _fill_geom, _fills_of, _pts, zone_block
from .fit import flatten
from .kicad_io import points, write_outline
from .types import Context, Outline

SLACK_MM = 0.005  # own choice: new ground that is gone when shrunk by this is a sliver from fitting, however long. KiCad's check has the last word
SPECK_MM2 = 1e-6


# ---- the shape alone ------------------------------------------------------------------------------


def _crossing(ring: list):
    """The area where the ring crosses itself, empty if it does not. KiCad joins a cut-out to the edge by a slit that runs there and back: that only touches. So what counts is
    an area the ring goes round twice, or the other way round than the rest."""
    a = np.array(ring, dtype=float)
    x, y, x2, y2 = *a[:-1].T, *a[1:].T
    main, bad = 0, []
    faces = [f for f in shapely.get_parts(shapely.polygonize([shapely.node(LineString(ring))])) if f.area > SPECK_MM2]
    for f in sorted(faces, key=lambda f: -f.area):
        p = f.representative_point()
        side = (x2 - x) * (p.y - y) - (p.x - x) * (y2 - y)
        turns = int(((y <= p.y) & (y2 > p.y) & (side > 0)).sum() - ((y > p.y) & (y2 <= p.y) & (side < 0)).sum())
        main = main or turns
        if turns and (abs(turns) > 1 or turns * main < 0):
            bad.append(f)
    return shapely.union_all(bad)


def area(outline: Outline):
    return flatten(outline).buffer(0) if len(points(outline)) > 3 else Polygon()


def everywhere(contexts: dict[str, Context], layer: str) -> Context:
    """The limits of all layers of a zone at once, as it has one outline for all of them, with the neighbours of ``layer`` to follow. A fit
    that knows of one layer only would propose what another one forbids."""
    if len(contexts) == 1:
        return contexts[layer]
    return replace(contexts[layer], inside=shapely.intersection_all([c.inside for c in contexts.values()]), avoid=shapely.union_all([c.avoid for c in contexts.values()]))


def _spot(g) -> str:
    p = max(shapely.get_parts(g), key=lambda q: q.area).representative_point()
    return f"near ({p.x:.2f}, {p.y:.2f}) mm"


def problems(old: Outline, new: Outline, contexts: dict[str, Context]) -> list[str]:
    """What stands against ``new``, for the user. ``contexts``: for each layer of the zone. Only new ground is judged: where the old
    outline lay already, over the board edge for one, or where it crosses itself as KiCad lets it, is none of this helper's business."""
    ring = points(new)
    if len(ring) < 4:
        return ["The outline encloses nothing."]
    if not (bad := _crossing(ring).difference(_crossing(points(old)).buffer(SLACK_MM)).buffer(-SPECK_MM2)).is_empty:
        return [f"The outline crosses itself {_spot(bad)}."]
    grown = area(new).difference(area(old))
    out: dict[str, list[str]] = {}
    for layer, c in contexts.items():
        for bad, said in ((grown.difference(c.inside), "The outline leaves the area it may be in"), (grown.intersection(c.avoid), "The outline covers what it must keep off")):
            if not (bad := bad.buffer(-SLACK_MM)).is_empty:
                out.setdefault(f"{said}, {_spot(bad)}", []).append(layer)
    return [f"{t} ({', '.join(ls)})." for t, ls in out.items()]


# ---- the text to write ----------------------------------------------------------------------------

_FILL = """import sys, pcbnew
for p in sys.argv[1:]:
    b = pcbnew.LoadBoard(p)
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    pcbnew.SaveBoard(p, b, True)
"""


def _filled_by_kicad(path: Path, texts: list[str]) -> list[str] | None:
    """These boards with every zone filled by KiCad under the project's rules; None if KiCad's Python is not there or does not manage."""
    if not (py := _kicad_python()):
        return None
    with kicad_run.folder("emc-fill-") as d:
        files = []
        for i, t in enumerate(texts):
            f = Path(d) / f"b{i}.kicad_pcb"
            f.write_text(t)
            for ext in (".kicad_pro", ".kicad_dru"):
                if (rules := path.with_suffix(ext)).exists():
                    shutil.copy2(rules, f.with_suffix(ext))
            files.append(f)
        with kicad_run.label("filling the zones"):
            r = kicad_run.run([py, "-I", "-c", _FILL, *map(str, files)], kicad_run.limit(texts[0]))
        return [f.read_text() for f in files] if r.returncode == 0 else None


def _zones(text: str) -> dict[str, dict[str, list[str]]]:
    """zone id -> layer -> its fill, as text."""
    out = {}
    for z in children(parse(text), "zone"):
        if uid := str(value(z, "uuid") or value(z, "tstamp") or ""):
            a, b = zone_block(text, uid)
            out[uid] = _fills_of(text[a:b])
    return out


def _shape(polys: list[str]) -> list:
    return sorted(_coords(p) for p in polys)


def _with_fills(text: str, uid: str, fills: dict[str, list[str]]) -> str:
    a, b = zone_block(text, uid)
    block = text[a:b]
    for layer in {*_fills_of(block), *fills}:
        block = _add_fill(_drop_fill(block, layer), "".join(p + "\n" for p in fills.get(layer, ())))
    return text[:a] + block + text[b:]


def _cut(text: str, uid: str, outline: Outline) -> str:
    """The zone's own fill, no farther than the new outline."""
    a, b = zone_block(text, uid)
    block, new = text[a:b], area(outline)
    r = (fvalue(parse(block), "min_thickness", 0.25) or 0.0) / 2
    fills = {}
    for layer, polys in _fills_of(block).items():
        g = _fill_geom(polys).intersection(new)
        g = g.buffer(-r).buffer(r).intersection(g)  # KiCad leaves no copper thinner than that
        fills[layer] = [f'\t\t(filled_polygon\n\t\t\t(layer "{layer}")\n' + _pts(keyhole(q)[:-1], "\t\t\t") + "\t\t)" for q in shapely.get_parts(g) if q.geom_type == "Polygon" and q.area > 1e-3]
    return _with_fills(text, uid, fills)


@dataclass
class Candidate:
    """``text``: the board as it would be written. ``zones``: what a roll back needs, as ``writer.apply_zone_edits`` records it."""

    text: str
    filled: str  # "kicad" | "cut"
    zones: dict[str, dict[str, str]]
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    refilled: str = ""  # the board with its old outline, the same zones filled again
    by_refill: list[str] = field(default_factory=list)  # those of ``errors`` that are there with the old outline too, once it is filled again


def candidate(path: Path, zone_uuid: str, index: int, outline: Outline) -> Candidate:
    """The board at ``path`` with this outline, filled. Not checked yet."""
    was = path.read_text()
    now, refilled = write_outline(was, zone_uuid, index, outline), was
    got = _filled_by_kicad(path, [was, now])
    if got:
        old, new, have = _zones(got[0]), _zones(got[1]), _zones(was)
        for uid in new:
            if uid in have and (uid == zone_uuid or any(_shape(old.get(uid, {}).get(l, [])) != _shape(new[uid].get(l, [])) for l in {*old.get(uid, {}), *new[uid]})):
                now, refilled = _with_fills(now, uid, new[uid]), _with_fills(refilled, uid, old.get(uid, {}))
    else:
        now = _cut(now, zone_uuid, outline)
    zones = {}
    for uid in _zones(was):
        (a, b), (c, d) = zone_block(was, uid), zone_block(now, uid)
        if was[a:b] != now[c:d]:
            zones[uid] = {"before": was[a:b], "after": now[c:d]}
    return Candidate(now, "kicad" if got else "cut", zones, refilled=refilled if got else "")


def check(path: Path, c: Candidate, build: str = "") -> None:
    """Let KiCad check the candidate, and say in ``errors`` and ``warnings`` what the board at ``path`` does not have already.
    Raises ``drc.DrcUnavailable`` if the check did not run: then nothing may be written.

    A file whose fill is out of date breaks rules as soon as it is filled again, whatever the outline. That is no reason to write it, but
    the user has to hear what it is: so errors are looked for with the old outline as well."""
    c.errors, c.warnings = _new(path, c.text, c.zones, build)
    if c.errors and c.refilled:
        was = path.read_text()
        zones = {u: {"before": was[slice(*zone_block(was, u))], "after": c.refilled[slice(*zone_block(c.refilled, u))]} for u in c.zones}
        same = set(_new(path, c.refilled, zones, build)[0])
        c.by_refill = [e for e in c.errors if e in same]


def _new(path: Path, text: str, zones: dict[str, dict[str, str]], build: str) -> tuple[list[str], list[str]]:
    """(errors, warnings) of ``text``, the board at ``path`` with these zones changed, that the board does not have."""
    board = drc._as_it_is(path, drc.hashlib.sha1(path.read_bytes()).hexdigest())
    nets = {z.uuid: z.net for z in board.zones}
    edits = []
    for uid, r in zones.items():
        a, b = _fills_of(r["before"]), _fills_of(r["after"])
        for layer in sorted({*a, *b}):
            if _shape(a.get(layer, [])) != _shape(b.get(layer, [])):
                had, has = _fill_geom(a.get(layer, [])), _fill_geom(b.get(layer, []))
                # the judge asks where copper changed, so what came counts as well as what went
                other = [list(q.exterior.coords) for q in shapely.get_parts(had.symmetric_difference(has)) if q.geom_type == "Polygon"]
                edits.append(ZoneEdit(uid, layer, nets.get(uid, ""), [], other, had.area, has.area, 0.0))
    if not edits:
        return [], []
    report = drc._copy_and_run(path, text, build)
    loose: list[dict] = []
    said = drc._judge(report, path, text, [], [], edits, [], {}, build, None, loose)
    for item in loose:  # new, and nowhere near: it is new all the same
        drc._add(said[edits[0].key], item)
    return tuple(list(dict.fromkeys(m for v in said.values() for m in v[k])) for k in ("errors", "warnings"))
