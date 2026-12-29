"""Writing accepted fixes into a ``.kicad_pcb``: text-level, additive, and reversible.

The board is never re-serialised. New items are inserted as text just before the board's
closing parenthesis, in KiCad's own layout, so the rest of the file stays byte-identical and
a diff shows exactly what was added. Every batch is wrapped in a named group, so it can be
found and selected in KiCad, and removed again by uuid.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
import uuid as uuidlib
from pathlib import Path

from .fixes import NewTrack, NewVia, ZoneEdit, keyhole

GROUP_PREFIX = "emc-advisor"


def _n(x: float) -> str:
    """A coordinate as KiCad writes it: up to nm precision, no trailing zeros (``:g`` keeps only
    6 significant digits, which cuts 147.410201 to 147.41)."""
    t = f"{float(x):.6f}".rstrip("0").rstrip(".")
    return "0" if t in ("-0", "") else t


class WriteRefused(RuntimeError):
    pass


def lock_file(board_path: Path) -> Path | None:
    """KiCad's lock file, present while the board is open in an editor."""
    for name in (f"~{board_path.name}.lck", f".~lock.{board_path.name}#"):
        p = board_path.parent / name
        if p.exists():
            return p
    return None


def net_numbers(text: str) -> dict[str, int]:
    return {m.group(2).replace('\\"', '"'): int(m.group(1)) for m in re.finditer(r'^[ \t]*\(net (\d+) "((?:[^"\\]|\\.)*)"\)\s*$', text, re.M)}


def _net_ref(text: str, net: str) -> str:
    nums = net_numbers(text)
    if net in nums:
        return f"(net {nums[net]})"
    if nums:
        raise WriteRefused(f"net {net!r} is not declared on this board")
    # KiCad 10 boards name nets instead of numbering them
    return '(net "' + net.replace('"', '\\"') + '")'


def via_sexpr(v: NewVia, net_ref: str) -> str:
    return (
        "\t(via\n"
        f"\t\t(at {_n(v.at[0])} {_n(v.at[1])})\n"
        f"\t\t(size {_n(v.size)})\n"
        f"\t\t(drill {_n(v.drill)})\n"
        f'\t\t(layers "{v.layers[0]}" "{v.layers[1]}")\n'
        f"\t\t{net_ref}\n"
        f'\t\t(uuid "{v.uuid}")\n'
        "\t)\n"
    )


def track_sexpr(t: NewTrack, net_ref: str) -> str:
    return (
        "\t(segment\n"
        f"\t\t(start {_n(t.start[0])} {_n(t.start[1])})\n"
        f"\t\t(end {_n(t.end[0])} {_n(t.end[1])})\n"
        f"\t\t(width {_n(t.width)})\n"
        f'\t\t(layer "{t.layer}")\n'
        f"\t\t{net_ref}\n"
        f'\t\t(uuid "{t.uuid}")\n'
        "\t)\n"
    )


def insert_vias(text: str, vias: list[NewVia], label: str, tracks: list[NewTrack] | None = None) -> tuple[str, str]:
    """``text`` with the vias (and tracks) and a group holding them added. Returns (text, group uuid)."""
    tracks = tracks or []
    end = text.rstrip().rfind(")")
    if end < 0 or not text.lstrip().startswith("(kicad_pcb"):
        raise WriteRefused("this does not look like a KiCad board file")
    existing = set(re.findall(r'\(uuid "([0-9a-f-]+)"\)', text))
    clash = [v.uuid for v in [*vias, *tracks] if v.uuid in existing]
    if clash:
        raise WriteRefused(f"{len(clash)} of these items are already on the board")
    if not vias and not tracks:
        return text, ""
    gid = str(uuidlib.uuid4())
    parts = [via_sexpr(v, _net_ref(text, v.net)) for v in vias] + [track_sexpr(t, _net_ref(text, t.net)) for t in tracks]
    members = " ".join(f'"{v.uuid}"' for v in [*vias, *tracks])
    parts.append(f'\t(group "{GROUP_PREFIX} {label}"\n\t\t(uuid "{gid}")\n\t\t(members {members})\n\t)\n')
    return text[:end] + "".join(parts) + text[end:], gid


def remove_items(text: str, uuids: list[str], group_uuid: str | None) -> tuple[str, int]:
    """Remove the vias with these uuids (and their group). Returns (text, number removed)."""
    n = 0
    for u in uuids:
        pat = re.compile(r'\t\((?:via|segment)\n(?:\t\t[^\n]*\n)*?\t\t\(uuid "' + re.escape(u) + r'"\)\n\t\)\n')
        text, k = pat.subn("", text, count=1)
        n += k
    if group_uuid:
        pat = re.compile(r'\t\(group "[^"\n]*"\n\t\t\(uuid "' + re.escape(group_uuid) + r'"\)\n(?:\t\t[^\n]*\n)*?\t\)\n')
        text = pat.sub("", text, count=1)
    return text, n


def _drawn_line(text: str, uid: str) -> tuple[int, int] | None:
    """(start, end) of the drawn line with this id if it is on User.Comments."""
    if (i := text.find(f'(uuid "{uid}")')) < 0 or (a := text.rfind("\n\t(", 0, i) + 1) < 1 or not text.startswith("\t(gr_line", a):
        return None
    end = text.find("\n\t)\n", i)
    return (a, end + 4) if end > 0 and '(layer "Cmts.User")' in text[a:end] else None


def guide_lines(text: str, ids: list[str]) -> list[str]:
    """Those of these lines that are in the board."""
    return [u for u in ids if _drawn_line(text, u)]


def without_lines(text: str, ids: list[str]) -> str:
    for u in ids:
        if span := _drawn_line(text, u):
            text = text[:span[0]] + text[span[1]:]
    return text


def _line_ending(path: Path) -> str:
    """The file's line ending. Boards are read with every ending as a newline, so a write must
    put the original one back; a file that mixes two cannot be kept as it is."""
    raw = path.read_bytes() if path.exists() else b""
    crlf, lf = raw.count(b"\r\n"), raw.count(b"\n")
    if crlf and crlf != lf:
        raise WriteRefused(f"{path.name} mixes two kinds of line endings; open and save it in KiCad first")
    return "\r\n" if crlf else "\n"


def atomic_write(path: Path, text: str, like: Path | None = None) -> None:
    """Replace ``path`` in one step: a write that fails leaves the old file untouched. Keeps the
    file's permissions and line endings (those of ``like`` for a new file), and a symlink a link."""
    path = path.resolve()
    model = like or path
    nl = _line_ending(model)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline=nl, encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if model.exists():
            os.chmod(tmp, model.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def restore_dir(board_path: Path) -> Path:
    return board_path.parent / f"{board_path.stem}-emc-restore"


def make_restore_point(board_path: Path) -> Path:
    d = restore_dir(board_path)
    d.mkdir(exist_ok=True)
    now = time.time()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{int(now * 1000) % 1000:03d}"
    dst = d / f"{board_path.stem}-{stamp}.kicad_pcb"
    k = 1
    while dst.exists():  # never overwrite an earlier restore point
        dst = d / f"{board_path.stem}-{stamp}-{k}.kicad_pcb"
        k += 1
    part = dst.with_suffix(".tmp")  # under its real name only once it is whole
    try:
        shutil.copy2(board_path, part)
        os.replace(part, dst)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return dst


def copy_target(board_path: Path) -> Path:
    return board_path.with_name(f"{board_path.stem}-emc.kicad_pcb")


def write_copy(board_path: Path, text: str) -> Path:
    """Write ``text`` as ``<stem>-emc.kicad_pcb`` with the project file beside it, so KiCad
    opens the copy with the same design rules and net classes."""
    dst = copy_target(board_path)
    pro = board_path.with_suffix(".kicad_pro")
    if pro.exists():
        shutil.copy2(pro, dst.with_suffix(".kicad_pro"))
    dru = board_path.with_suffix(".kicad_dru")
    if dru.exists():
        shutil.copy2(dru, dst.with_suffix(".kicad_dru"))
    atomic_write(dst, text, like=board_path)  # last: a new board never sits beside old rules
    return dst


# ---- zone reshapes -----------------------------------------------------------------------------


def _block(text: str, start: int) -> int:
    """Index just past the parenthesised block that opens at ``start`` (strings respected)."""
    depth, i, n, in_str = 0, start, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            if c == "\\":
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise WriteRefused("unbalanced parentheses in the board file")


def _find_id(text: str, item: str):
    """Where an item states its id: ``(uuid "...")`` since KiCad 8, ``(tstamp ...)`` before."""
    return re.search(r'\((?:uuid|tstamp) "?' + re.escape(item) + r'"?\)', text) if item else None


def zone_block(text: str, zone_uuid: str) -> tuple[int, int]:
    """(start, end) of the ``(zone ...)`` block with this uuid, including its trailing newline."""
    m = _find_id(text, zone_uuid)
    if not m:
        raise WriteRefused(f"zone {zone_uuid[:8]} is not on the board any more")
    start = last = text.rfind("(zone", 0, m.start())
    while start > 0 and text[text.rfind("\n", 0, start) + 1 : start].strip():  # in the middle of a line: a net may be called "Net-(zone1-Pad1)"
        start = text.rfind("(zone", 0, start)
    start = start if start >= 0 else last
    if start < 0:
        raise WriteRefused("zone not found")
    start = text.rfind("\n", 0, start) + 1
    end = _block(text, text.index("(zone", start))
    if end < m.end():
        raise WriteRefused(f"{zone_uuid[:8]} is not a zone")
    if text[end : end + 1] == "\n":
        end += 1
    return start, end


def _pts(coords, indent: str) -> str:
    xy = [f"(xy {_n(x)} {_n(y)})" for x, y in coords]
    lines = [" ".join(xy[i : i + 4]) for i in range(0, len(xy), 4)]
    return f"{indent}(pts\n" + "".join(f"{indent}\t{l}\n" for l in lines) + f"{indent})\n"


def reshape_zone(block: str, edit: ZoneEdit, fill_rings: list) -> str:
    """The zone block with a new outline and new fill. Everything else in it is kept."""
    ring = list(edit.outline)
    if ring and ring[0] == ring[-1]:
        ring = ring[:-1]
    m = re.search(r"\n([\t ]+)\(polygon\b", block)
    if not m and ring:
        raise WriteRefused("zone has no outline polygon")
    ind = m.group(1) if m else "\t\t"
    if ring:
        p0 = m.start() + 1
        p1 = _block(block, block.index("(polygon", p0))
        if block[p1 : p1 + 1] == "\n":
            p1 += 1
        out = block[:p0] + f"{ind}(polygon\n" + _pts(ring, ind + "\t") + f"{ind})\n" + block[p1:]
    else:
        out = block  # a fill-only edit keeps the outline as it is
    # drop this layer's old fill and write the new one (KiCad refills on B anyway); other layers'
    # fills of a multi-layer zone stay
    out = _drop_fill(out, edit.layer)
    return _add_fill(out, "".join(
        f'{ind}(filled_polygon\n{ind}\t(layer "{edit.layer}")\n' + _pts(r[:-1] if r[0] == r[-1] else r, ind + "\t") + f"{ind})\n"
        for r in fill_rings
    ))


def _drop_fill(out: str, layer: str) -> str:
    pos = 0
    while True:
        m = re.compile(r"\n[\t ]+\(filled_polygon\b").search(out, pos)
        if not m:
            break
        q0 = m.start() + 1
        q1 = _block(out, out.index("(filled_polygon", q0))
        lm = re.search(r'\(layer "([^"]+)"\)', out[q0:q1])
        if lm and lm.group(1) != layer:
            pos = q1
            continue
        if out[q1 : q1 + 1] == "\n":
            q1 += 1
        out = out[:q0] + out[q1:]
        pos = q0 - 1
    return out


def _add_fill(out: str, fills: str) -> str:
    close = out.rstrip().rfind(")")
    line_start = out.rfind("\n", 0, close) + 1
    return out[:line_start] + fills + out[line_start:]


def _outline_span(block: str) -> tuple[int, int] | None:
    m = re.search(r"\n[\t ]+(\(polygon)\b", block)
    return (m.start(1), _block(block, m.start(1))) if m else None


def _coords(block: str) -> list[tuple[int, int]]:
    """Every point in a block, in nm, however KiCad formatted it."""
    return [(round(float(x) * 1e6), round(float(y) * 1e6)) for x, y in re.findall(r"\((?:xy|start|mid|end) ([-\d.eE]+) ([-\d.eE]+)\)", block)]


def _outline_of(block: str) -> list:
    span = _outline_span(block)
    return _coords(block[slice(*span)]) if span else []


def _fills_of(block: str) -> dict[str, list[str]]:
    """{layer: its filled_polygon blocks}, as text."""
    out: dict[str, list[str]] = {}
    for m in re.finditer(r"\n[\t ]+\(filled_polygon\b", block):
        q = block[m.start() + 1 : _block(block, block.index("(", m.start()))]
        lm = re.search(r'\(layer "([^"]+)"\)', q)
        out.setdefault(lm.group(1) if lm else "", []).append(q)
    return out


def _fill_geom(polys: list[str]):
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    from .board import _valid_polys

    rings = [[(x / 1e6, y / 1e6) for x, y in _coords(p)] for p in polys]
    return unary_union([q for r in rings if len(r) >= 3 for q in _valid_polys(Polygon(r))])


def _common_fill(a: list[str], b: list[str]) -> list:
    """Rings of the copper two fills of one layer share. Each keeps clear of the items it was filled
    around, so what they share keeps clear of all of them."""
    g = _fill_geom(a).intersection(_fill_geom(b))
    return [keyhole(q) for q in getattr(g, "geoms", [g]) if q.geom_type == "Polygon" and q.area > 1e-3]


def apply_zone_edits(text: str, edits: list[ZoneEdit]) -> tuple[str, dict[str, dict]]:
    """Reshape zones. Returns (text, {zone uuid: {"before": block, "after": block}}) for rollback.

    A zone may be edited more than once (several fixes cutting one plane, or one zone filling several
    layers): every edit starts from the board's own fill, so a second one on the same layer keeps
    only the copper both leave, and the record spans from the first "before" to the last "after"."""
    record: dict[str, dict] = {}
    done: set[tuple[str, str]] = set()
    for e in edits:
        a, b = zone_block(text, e.zone_uuid)
        before = text[a:b]
        rings = [r for r in [e.fill, *getattr(e, "more_fills", [])] if r]
        after = reshape_zone(before, e, rings)
        if (e.zone_uuid, e.layer) in done:
            both = _common_fill(_fills_of(before).get(e.layer, []), _fills_of(after).get(e.layer, []))
            after = reshape_zone(before, e, both)
        done.add((e.zone_uuid, e.layer))
        text = text[:a] + after + text[b:]
        record.setdefault(e.zone_uuid, {"before": before})["after"] = after
    return text, record


def _unreshape(now: str, before: str, after: str) -> str:
    """The zone as it was before a batch, when it has changed again since (a refill, a newer batch,
    KiCad's own formatting). The old outline comes back. A fill still as the batch left it is put
    back; otherwise only copper that is in both the old and the present fill stays, so nothing lands
    on what was added in the meantime. A refill in KiCad (B) then completes it."""
    out = now
    old, cur = _outline_span(before), _outline_span(now)
    if old and cur and _outline_of(before) != _outline_of(after):
        out = now[: cur[0]] + before[slice(*old)] + now[cur[1] :]
    fb, fa, fn = _fills_of(before), _fills_of(after), _fills_of(now)
    for layer in sorted(set(fb) | set(fa)):
        b, a, n = ([_coords(p) for p in f.get(layer, [])] for f in (fb, fa, fn))
        if b == a or not n:
            continue  # the batch did not touch this layer, or it is unfilled now
        ind = re.match(r"[\t ]*", fn[layer][0]).group(0)
        out = _drop_fill(out, layer)
        if n == a:
            out = _add_fill(out, "".join(p + "\n" for p in fb.get(layer, [])))
        else:
            out = _add_fill(out, "".join(f'{ind}(filled_polygon\n{ind}\t(layer "{layer}")\n' + _pts(r[:-1], ind + "\t") + f"{ind})\n"
                                         for r in _common_fill(fb.get(layer, []), fn[layer])))
    return out


def restore_zones(text: str, record: dict[str, dict]) -> tuple[str, list[str]]:
    """Put reshaped zones back: exactly, if they are still as written, else as ``_unreshape`` says.
    A zone whose outline was edited since is left to the restore point. Returns (text, skipped)."""
    skipped = []
    for zid, r in record.items():
        try:
            a, b = zone_block(text, zid)
        except WriteRefused:
            skipped.append(zid)
            continue
        if text[a:b] == r["after"]:
            new = r["before"]
        elif _outline_of(text[a:b]) != _outline_of(r["after"]):
            skipped.append(zid)
            continue
        else:
            new = _unreshape(text[a:b], r["before"], r["after"])
        text = text[:a] + new + text[b:]
    return text, skipped


# ---- trace moves ----------------------------------------------------------------------------------


def _item_block(text: str, kind: str, uuid: str) -> tuple[int, int]:
    """(start, end) of the ``(kind ...)`` block with this uuid, both one-line and multi-line forms."""
    m = _find_id(text, uuid)
    if not m:
        raise WriteRefused(f"{kind} {uuid[:8]} is not on the board any more")
    start = text.rfind("(" + kind, 0, m.start())
    if start < 0:
        raise WriteRefused(f"{kind} {uuid[:8]} not found")
    end = _block(text, start)
    if end < m.end():
        raise WriteRefused(f"{uuid[:8]} is not a {kind}")
    return start, end


def edit_segments(text: str, edits, new_segs, label: str, via_moves=(), new_vias=()) -> tuple[str, dict]:
    """Move segment ends (by uuid), move vias (``via_moves``: (uuid, (x, y))), and add the new jog
    segments and vias in a group. Returns (text, record) where the record lets ``undo_segments``
    put everything back."""
    record = {"segments": {}, "added": [], "group": "", "vias_moved": {}}
    for uuid, at in via_moves:
        a, b = _item_block(text, "via", uuid)
        before = text[a:b]
        after = re.sub(r"\(at [^)]*\)", f"(at {_n(at[0])} {_n(at[1])})", before, count=1)
        text = text[:a] + after + text[b:]
        record["vias_moved"].setdefault(uuid, {"before": before})["after"] = after
    for e in edits:
        a, b = _item_block(text, "segment", e.uuid)
        before = text[a:b]
        after = re.sub(r"\(start [^)]*\)", f"(start {_n(e.start[0])} {_n(e.start[1])})", before, count=1)
        after = re.sub(r"\(end [^)]*\)", f"(end {_n(e.end[0])} {_n(e.end[1])})", after, count=1)
        text = text[:a] + after + text[b:]
        record["segments"].setdefault(e.uuid, {"before": before})["after"] = after
    if new_segs or new_vias:
        # written with the move's own uuids: a later move (or a later drag) refers to them
        text, gid = insert_vias(text, list(new_vias), label, list(new_segs))
        record["added"] = [t.uuid for t in new_segs] + [v.uuid for v in new_vias]
        record["added_ends"] = {t.uuid: [list(x) if x else None for x in _ends(_seg_block(text, t.uuid))] for t in new_segs}
        record["group"] = gid
    return text, record


def _ends(block: str) -> tuple:
    """A segment's start and end in nm, however KiCad formatted the block."""
    out = []
    for k in ("start", "end"):
        m = re.search(r"\(" + k + r" ([-\d.eE]+) ([-\d.eE]+)\)", block)
        out.append((round(float(m.group(1)) * 1e6), round(float(m.group(2)) * 1e6)) if m else None)
    return tuple(out)


def _seg_block(text: str, uuid: str) -> str:
    a, b = _item_block(text, "segment", uuid)
    return text[a:b]


def _via_at(block: str):
    m = re.search(r"\(at ([-\d.eE]+) ([-\d.eE]+)", block)
    return (round(float(m.group(1)) * 1e6), round(float(m.group(2)) * 1e6)) if m else None


def segments_unchanged(text: str, record: dict) -> list[str]:
    """The uuids of a move's segments and vias (moved and added) no longer exactly as written."""
    changed = []
    for uuid, r in record.get("vias_moved", {}).items():
        try:
            a, b = _item_block(text, "via", uuid)
            if _via_at(text[a:b]) != _via_at(r["after"]):
                changed.append(uuid)
        except WriteRefused:
            changed.append(uuid)
    for uuid, r in record.get("segments", {}).items():
        try:
            if _ends(_seg_block(text, uuid)) != _ends(r["after"]):
                changed.append(uuid)  # moved again in KiCad since
        except WriteRefused:
            changed.append(uuid)  # deleted in KiCad since
    for uuid, ends in (record.get("added_ends") or {}).items():
        try:
            if [list(x) if x else None for x in _ends(_seg_block(text, uuid))] != ends:
                changed.append(uuid)
        except WriteRefused:
            changed.append(uuid)
    return changed


def undo_segments(text: str, record: dict) -> tuple[str, list[str]]:
    """Undo ``edit_segments``, all or nothing: if any of the move's segments (moved or added) was
    edited in KiCad since, the move is left exactly as it is, so a rollback never leaves half a
    move (a stub without its jogs, an open net). Returns (text, skipped uuids)."""
    changed = segments_unchanged(text, record)
    if changed:
        return text, list(record.get("segments", {})) + [u for u in changed if u not in record.get("segments", {})]
    for uuid, r in record.get("segments", {}).items():
        a, b = _item_block(text, "segment", uuid)
        text = text[:a] + r["before"] + text[b:]
    for uuid, r in record.get("vias_moved", {}).items():
        a, b = _item_block(text, "via", uuid)
        text = text[:a] + r["before"] + text[b:]
    if record.get("added"):
        text, _ = remove_items(text, record["added"], record.get("group") or None)
    return text, []
