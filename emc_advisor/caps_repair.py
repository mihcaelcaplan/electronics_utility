"""Putting right what happened to the capacitors by hand: pasted on the wrong sheet, or deleted on the board while their symbols stayed.

Each is done only when the user asked for it, proved on a copy by KiCad like any other change, and written whole or not at all. What cannot be told
for sure to belong to the tool's own paste is left alone, and that is said."""

from __future__ import annotations

import math
import re
import time
from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from shapely.geometry import LineString, Point

from . import schematic as sc
from . import stitch_caps as caps_
from .sexpr import child, children, value
from .stitch_caps import Refused, Schematic, _refs


class Unclear(Refused):
    """It cannot be told what belongs to the paste."""


def sheet_words(name: str, the: bool = True) -> str:
    """"/Amplifier/" -> "sheet Amplifier"."""
    inner = " / ".join(x for x in name.split("/") if x)
    return f"sheet {inner}" if inner else f"{'the ' if the else ''}main sheet"


def name_at(sch: Schematic, path: str) -> str:
    return next((p.name for p in sch.places if p.path == path), "")


# ---- what belongs to a paste --------------------------------------------------------------------------------------


def _at(node: list) -> tuple[float, float]:
    return sc._pt(*child(node, "at")[1:3])


def _turned(node: list) -> str:
    a = child(node, "at")
    return sc.num(float(a[3]) % 360) if len(a) > 3 and not isinstance(a[3], list) else "0"


def _ends(node: list) -> list[tuple]:
    return [sc._pt(*c[1:3]) for c in children(child(node, "pts") or [], "xy")]


def pasted_items(sch: Schematic, state: dict, names: dict, c: dict, uid: str) -> tuple[set[str], set[str], str]:
    """({ids of all that came with this symbol}, names of the definitions they use, id of the heading above it or ""). The block is drawn again and laid over
    the sheet: every wire, label and power symbol must be where it was pasted, and nothing else may hang on them."""
    got = sch.find(uid)
    if got is None:
        raise Unclear(f"{c['ref']} is not in the schematic any more")
    place, sym = got
    home = next((p for p in sch.places if p.path == c["sheet"]), None)
    if home is None:
        raise Unclear(f"the sheet that {c['ref']} belongs on is not in the schematic any more")
    part = caps_._part_of(sch, caps_._by_part(state, [c])[0][0])
    block = sc.draw(part, [sc.Cap(c["ref"], uid, caps_._ways_at(sch, names, c["nets"], home))], sch, home, 1, set())
    drawn = next(n for n in block.nodes if n[0] == "symbol" and sc.ident(n) == uid)
    dx, dy = (a - b for a, b in zip(_at(sym), _at(drawn)))
    cannot = f"it can't be told for sure what belongs to the paste of {c['ref']}"
    if _turned(sym) != _turned(drawn) or child(sym, "mirror") is not None:
        raise Unclear(f"{cannot}: it was turned after pasting")
    on = lambda p: (round(p[0] + dx, 3), round(p[1] + dy, 3))  # noqa: E731
    near = lambda p, q: math.dist(p, q) < 0.002  # noqa: E731
    items = [n for n in place.sheet.tree[1:] if isinstance(n, list) and n and sc.ident(n) and n[0] not in ("uuid", "lib_symbols", "sheet_instances")]
    ids, points, heading = {uid}, [], ""
    for n in block.nodes:
        if n is drawn:
            continue
        free = [x for x in items if x[0] == n[0] and sc.ident(x) not in ids]
        if n[0] == "wire":
            a, b = map(on, _ends(n))
            points += [a, b]
            hit = [x for x in free if len(e := _ends(x)) == 2 and (near(e[0], a) and near(e[1], b) or near(e[0], b) and near(e[1], a))]
        elif n[0] == "symbol":
            hit = [x for x in free if near(_at(x), on(_at(n))) and str(value(x, "lib_id", "")) == str(value(n, "lib_id", ""))]
        elif n[0] == "text":  # how high it stands depends on the labels of the whole row
            above = [x for x in free if sc.is_heading(x[1], str(n[1])) and abs(_at(x)[0] - on(_at(n))[0]) < 0.002 and 0 < _at(sym)[1] - _at(x)[1] < 60]
            heading = sc.ident(above[0]) if len(above) == 1 else ""
            continue
        else:
            hit = [x for x in free if str(x[1]) == str(n[1]) and near(_at(x), on(_at(n)))]
        if not hit:
            raise Unclear(f"{cannot}: its {'wires' if n[0] == 'wire' else 'power symbol' if n[0] == 'symbol' else 'label'} is not where it was pasted".replace("wires is", "wires are"))
        ids.add(sc.ident(hit[0]))
    for x in items:
        if sc.ident(x) in ids:
            continue
        touches = []
        if x[0] in ("wire", "bus") and len(e := _ends(x)) >= 2:
            line = LineString(e)
            touches = [p for p in points if line.distance(Point(p)) < 0.002] or [p for p in e if any(LineString((a, b)).distance(Point(p)) < 0.002 for a, b in zip(points[::2], points[1::2]))]
        elif x[0] == "symbol" and (lib := sc.lib_of(place.sheet, x)):
            touches = [q for p in sc.pins_of(lib, sc.unit_of(x, place.path)) if any(near(q := sc._pt(*sc._turn(*p["at"], x)), r) for r in points)]
        elif x[0] in (*sc._LABELS, "junction", "no_connect") and child(x, "at"):
            touches = [p for p in [_at(x)] if any(LineString((a, b)).distance(Point(p)) < 0.002 for a, b in zip(points[::2], points[1::2]))]
        if touches:
            raise Unclear(f"{cannot}: something else is joined to it on {sheet_words(place.name)}")
    return ids, set(block.libs), heading


def _without(sch: Schematic, state: dict, names: dict, wrong: list[tuple[dict, str]]) -> dict[Path, str]:
    """The sheets without these pastes: [(capacitor, id of its symbol there)]."""
    out: dict[Path, str] = {}
    by_sheet = defaultdict(list)
    for c, uid in wrong:
        ids, libs, heading = pasted_items(sch, state, names, c, uid)
        by_sheet[sch.find(uid)[0].path].append((uid, ids, libs, heading))
    for path, found in by_sheet.items():
        place, uids = next(p for p in sch.places if p.path == path), {u for u, *_ in found}
        stay = [s for c in state["caps"] if c["symbol"] not in uids and (g := sch.find(c["symbol"])) and g[0].path == path for s in [g[1]]]
        ids, libs = {i for _, i, *_ in found for i in i}, {x for *_, l, _ in found for x in l}
        for uid, *_, heading in found:
            here = _at(sch.find(uid)[1])
            if heading and not any(abs(_at(s)[1] - here[1]) < 60 and abs(_at(s)[0] - here[0]) < 150 for s in stay):  # it stands above others too
                ids.add(heading)
        text, n = sc.remove(out.get(place.sheet.file, place.sheet.text), ids, [*sorted(libs), *caps_.renamed_defs(place, ids)])
        if n != len(ids):
            raise Unclear("what was pasted was not found whole")
        out[place.sheet.file] = text
    return out


def overlay(board: Path, sheets: dict[Path, str]) -> Schematic:
    """The schematic as it would be with these sheets."""
    sch = Schematic(board)
    for f, text in sheets.items():
        new = sc.Sheet(f, text.encode())
        for p in sch.places:
            if p.sheet.file == f:
                p.sheet = new
        sch.sheets[f] = new
    return sch


def move(board: Path, state: dict, refs: list[str], save=None, write_board=None, writing=nullcontext) -> list[dict]:
    """Take these off the sheet they were pasted on by mistake and write them on their own, both in one write. One whose right copy is there
    already is only taken away. Returns the capacitors that were put right."""
    save, sch = save or (lambda s: None), Schematic(board)
    caps_._closed(sch)
    mine = [c for c in state["caps"] if c["ref"] in refs and (c.get("misplaced") or c.get("stray")) and c["status"] in ("waiting", "written")]
    if not mine:
        raise Refused("none of them is on a wrong sheet any more")
    done = []
    if stray := [c for c in mine if c.get("stray")]:
        names = sch.names(caps_._netlist(sch))
        sheets = _without(sch, state, names, [(c, c["stray"]["symbol"]) for c in stray])
        gone = {r for c in stray for r in sch.refs_of(c["stray"]["symbol"])}
        shas, text = caps_._shas(sch.board, sch), sch.board.read_text()
        _proved(sch, text, sheets, gone=gone)
        with writing():
            caps_._write(sch, shas, None, sheets, write_board)
            for c in stray:
                c.pop("stray"), c.pop("note", None), c.pop("wish", None)
            save(state)
        done += stray
        sch = Schematic(board)
    for _, some in caps_._by_part(state, [c for c in mine if c.get("misplaced")]):
        names = sch.names(caps_._netlist(sch))
        sheets = _without(sch, state, names, [(c, c["misplaced"]["symbol"]) for c in some])
        caps_._write_waiting(sch, state, some, save, write_board, writing, cleaned=sheets)
        done += some
        sch = Schematic(board)
    return done


def _proved(sch, text, sheets, gone=frozenset(), own=()) -> None:
    v = caps_.prove(sch, text, sheets, {}, gone, own=own)
    if not v.ok:
        raise Refused(f"KiCad does not agree with the change on a copy, so nothing was written: {'; '.join([*v.problems, *v.bad.values()][:3])}")


# ---- deleted on the board ------------------------------------------------------------------------------------------


def item_text(text: str, uid: str) -> str:
    """An item of the board, a line of the file each, or "" if it is not there."""
    i = text.find(f'(uuid "{uid}")')
    while i > 0 and (a := text.rfind("\n\t(", 0, i) + 2) > 1:
        if (end := sc._end(text, a)) > i:
            return "\t" + text[a:end] + "\n"
        i = text.find(f'(uuid "{uid}")', i + 1)  # only named there, by a group before it
    return ""


def keep(text: str, fixes: list, caps: list[dict]) -> None:
    """What ``put_back`` needs of each capacitor on this new board."""
    for f, c in zip(fixes, caps):
        c["on_board"] = {"side": f.side, "angle": f.angle, "footprint": item_text(text, c["footprint"]), "items": {x.uuid: item_text(text, x.uuid) for x in [*f.vias, *f.tracks]}}


def left_over(text: str, caps: list[dict]) -> str:
    """What to say about vias and traces that came with these capacitors and are still on the board."""
    n = sum(bool(item_text(text, u)) for c in caps for u in (c.get("on_board") or {}).get("items", ()))
    if not n:
        return ""
    return f"{n} {'vias or traces' if n > 1 else 'via or trace'} that came with {_refs(caps)} {'are' if n > 1 else 'is'} still on the board; delete {'them' if n > 1 else 'it'} there"


def drop_symbols(board: Path, state: dict, refs: list[str], save=None, write_board=None, writing=nullcontext) -> dict:
    """Take the symbols of capacitors that are not on the board any more out of the schematic, with what hangs on nothing else. The board is not touched.
    Returns {"caps", "notes"}."""
    save, sch = save or (lambda s: None), Schematic(board)
    caps_._closed(sch)
    mine = [c for c in state["caps"] if c["ref"] in refs and c["status"] == "off_board"]
    if not mine:
        raise Refused("their symbols are not left over any more")
    symbols, sheets, by = {c["symbol"] for c in mine}, {}, {b["id"]: b for b in state["batches"]}
    for place in sch.places:
        here = [c for c in mine if c["symbol"] in place.sheet.ids and (g := sch.find(c["symbol"])) and g[0].path == place.path]
        if not here:
            continue
        ids, libs = {c["symbol"] for c in here}, []
        for b in {c["batch"]: by.get(c["batch"]) for c in here}.values():
            rec = ((b or {}).get("sheets") or {}).get(place.path, {})
            others = [c for c in state["caps"] if b and c["batch"] == b["id"] and c["symbol"] not in symbols and c["symbol"] in place.sheet.ids]
            ids |= caps_._pasted_with(place, [c for c in here if b and c["batch"] == b["id"]]) - ({sc.ident(n) for n in children(place.sheet.tree, "text")} if others else set())
            ids |= set() if others else set(rec.get("ids", ()))
            libs += caps_._defs(b, place, ids)
        sheets[place.sheet.file], _ = sc.remove(sheets.get(place.sheet.file, place.sheet.text), ids & place.sheet.ids, libs)
    gone = {r for c in mine for r in sch.refs_of(c["symbol"])}
    shas, text = caps_._shas(sch.board, sch), sch.board.read_text()
    _proved(sch, text, sheets, gone=gone)
    # a batch that goes as a whole says so below
    whole = {b["id"] for b in state["batches"] if all(c in mine or c["status"] == "removed" for c in state["caps"] if c["batch"] == b["id"])}
    notes = [said] if (said := left_over(text, [c for c in mine if c["batch"] not in whole])) else []
    with writing():
        caps_._write(sch, shas, None, sheets, write_board)
        for c in mine:
            c["status"] = "removed"
            c.pop("note", None), c.pop("wish", None)
        for b in {c["batch"]: by.get(c["batch"]) for c in mine}.values():
            if not b or b.get("undone") or any(c["batch"] == b["id"] and c["status"] != "removed" for c in state["caps"]):
                continue
            if b.get("loop"):
                from .loop_caps import undone

                notes += undone(board, b)
            if left := sum(f'(uuid "{u}")' in text for u in b["items"]):
                notes.append(f"{left} vias or traces that came with them are still on the board; take them out there, or with Take out")
            else:
                b["undone"] = {"at": time.time(), "left": []}
        save(state)
    return {"caps": mine, "notes": notes}


def put_back(board: Path, state: dict, refs: list[str], save=None, write_board=None, writing=nullcontext, setup=None) -> list[dict]:
    """The same parts in the same places again, with the vias and traces that came with them, linked to the symbols that are still there."""
    from .analysis import build_context
    from .board import load_board
    from .fixes import NewTrack, NewVia, Placer, design_rules
    from .project import load_setup
    from .writer import apply_zone_edits

    save, sch, setup = save or (lambda s: None), Schematic(board), setup or load_setup(board)
    mine = [c for c in state["caps"] if c["ref"] in refs and c["status"] == "off_board"]
    if not mine:
        raise Refused("they are on the board again, or their symbols are gone")
    if old := [c for c in mine if not (c.get("on_board") or {}).get("footprint")]:
        raise Refused(f"{_refs(old)} {'was' if len(old) == 1 else 'were'} added by an earlier version, which did not keep what this needs. Undo the deletion in KiCad, or take the symbols out")
    shas, src = caps_._shas(sch.board, sch), sch.board.read_text()
    text, new, own = src, "", []
    for c in mine:
        was = c["on_board"]
        lines = [t for u, t in was["items"].items() if t and not item_text(src, u)]
        new += "".join(lines) + was["footprint"]
        ids = {c["footprint"], *was["items"], *re.findall(r'\(uuid "([^"]+)"\)', was["footprint"])}
        own.append({"at": c["at"], "reach": 4.0, "ids": ids})
    end = text.rstrip().rfind(")")
    text = text[:end] + new + text[end:]
    ctx = build_context(load_board(sch.board), setup)[0]
    there = load_board(sch.board, data=text.encode())
    zones = {}
    spots = caps_.Spots(ctx, Placer(ctx, design_rules(ctx.board)), {}, ("1", "2"))
    cuts = []
    for c in mine:
        pads = next(f for f in there.footprints if f.uuid == c["footprint"]).pads
        vias = [NewVia(v.at, v.size, v.drill, v.net, (v.layers[0], v.layers[-1])) for v in there.vias if v.uuid in c["on_board"]["items"]]
        tracks = [NewTrack(t.line.coords[0], t.line.coords[-1], t.width, t.layer, t.net) for t in there.tracks if t.uuid in c["on_board"]["items"]]
        got = spots._cuts(f"{c['on_board']['side']}.Cu", {p.net: p.poly for p in pads}, vias, tracks)
        if got is None:
            raise Refused(f"{c['ref']} would cut a filled area in two now. Undo the deletion in KiCad, or take the symbols out")
        cuts += got
    if edits := caps_._zone_edits(ctx.board, [SimpleNamespace(cuts=cuts)]):
        text, zones = apply_zone_edits(text, edits)
    groups = {}
    for b in {c["batch"]: next(b for b in state["batches"] if b["id"] == c["batch"]) for c in mine}.values():
        some = [c for c in mine if c["batch"] == b["id"]]
        members = " ".join(f'"{u}"' for c in some for u in [c["footprint"], *c["on_board"]["items"]])
        if b["group"] and (g := item_text(text, b["group"])):
            have = set(re.findall(r'"([0-9a-f-]{36})"', g[g.find("(members"):]))
            more = " ".join(f'"{u}"' for c in some for u in [c["footprint"], *c["on_board"]["items"]] if u not in have)
            text = text.replace(g, re.sub(r"\(members\s*", lambda m: m[0] + more + " ", g, count=1), 1) if more else text
        else:
            groups[b["id"]] = uid = caps_.new_id()
            end = text.rstrip().rfind(")")
            text = text[:end] + f'\t(group "emc-advisor {b["part"].get("heading") or caps_.STITCHING.label}"\n\t\t(uuid "{uid}")\n\t\t(members {members})\n\t)\n' + text[end:]
    for c in mine:
        place, sym = sch.find(c["symbol"])
        text = caps_._relink(text, c["footprint"], sch.ref(place, sym), place.board_path + ("" if place.board_path == "/" else "/") + c["symbol"], (place.name, place.sheet.file.name))
    v = caps_.prove(sch, text, {}, {}, own=own)
    if not v.ok:
        raise Refused(f"KiCad turns them down in their old places, so nothing was written: {'; '.join([*v.problems, *v.bad.values()][:3])}. Undo the deletion in KiCad, or take the symbols out")
    with writing():
        saved = caps_._write(sch, shas, text, {}, write_board)
        for c in mine:
            c["status"] = "written"
            c.pop("note", None), c.pop("wish", None)
        for b in state["batches"]:
            if any(c["batch"] == b["id"] for c in mine):
                b["group"] = groups.get(b["id"], b["group"])
                b["zones"] = {**b["zones"], **zones}
                b["restore"] = b.get("restore", []) + saved
        save(state)
    return mine


def linked_to(text: str, path: str) -> str:
    """The id of the footprint that this symbol has on the board now ("" if none): "Update PCB from Schematic" gives it a new one."""
    i = text.find(f'\n\t\t(path "{path}")') if path else -1
    a = text.rfind("\n\t(footprint ", 0, i) + 2 if i > 0 else 1
    if a <= 1:
        return ""
    end = sc._end(text, a)
    m = re.search(r'\n\t\t\(uuid "([^"]+)"\)', text[a:end]) if end > i else None
    return m[1] if m else ""
