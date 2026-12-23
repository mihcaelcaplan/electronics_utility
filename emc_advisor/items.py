"""The edits in a .kicad_pcb file, item by item: every segment, via, footprint, zone or setting that was added,
removed or changed, with the old and the new value of each field at the file's own precision.

The file is cut into its top-level items, so only the items whose text changed are read again (``Reader``).
What KiCad rewrites without an edit is not a change: ids, the order of items, net numbers, the way a number is
written, the direction of a segment, and zone fills (counted only)."""

from __future__ import annotations

import difflib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from . import sexpr as sx
from .quoting import q, ref

IDS = {"uuid", "tstamp", "tedit"}
FILE_HEAD = {"version", "generator", "generator_version"}  # KiCad's API hands some footprints out with the head of a library file
FILLS = {"filled_polygon", "fill_segments"}
ORDERED = {"pts", "stackup", "layers"}  # here the order means something
TRACKS = ("segment", "arc")
SETTINGS = {"general", "paper", "layers", "setup", "version", "generator", "generator_version", "title_block", "property", "netclass", "netclass_pattern", "netclass_assignment", "design_rule"}
_NUMBER = re.compile(r"-?\d+(?:\.\d*)?|-?\.\d+")
_INDENT = re.compile(r"\n([ \t]+)\(")


# ---- reading ------------------------------------------------------------------------------------


def _one(text: str) -> list | None:
    """``text`` as one complete list, or None if it is anything else (cut short, two lists, a loose quote)."""
    stack: list[list] = []
    root, pos = None, 0
    for m in sx._TOKEN.finditer(text):
        if m.start() != pos or root is not None:
            return None
        pos = m.end()
        open_, close, quoted, atom = m.groups()
        if open_:
            node: list = []
            if stack:
                stack[-1].append(node)
            stack.append(node)
        elif not stack:
            return None
        elif close:
            node = stack.pop()
            root = None if stack else node
        else:
            stack[-1].append(atom if quoted is None else sx.QStr(sx._unescape(quoted)))
    return root if root is not None and not text[pos:].strip() else None


class Item:
    """One top-level item. ``text`` is its part of the file, ``node`` the same as nested lists."""

    __slots__ = ("text", "node", "uid", "_canon", "_nets")

    def __init__(self, text: str, node: list) -> None:
        self.text, self.node = text, node
        self.uid = str(sx.value(node, "uuid") or sx.value(node, "tstamp", "") or "")
        self._canon = self._nets = None

    @property
    def kind(self) -> str:
        return str(self.node[0])

    def canon(self, nets: dict) -> tuple:
        if self._canon is None or self._nets is not nets:
            self._canon, self._nets = canon(self.node, nets), nets
        return self._canon


@dataclass
class Items:
    """A saved file as its items. ``root`` is the same nested list ``sexpr.parse`` gives for the whole text."""
    items: list[Item]
    root: list
    nets: dict[str, str]

    def multiset(self) -> Counter:
        return Counter(x.canon(self.nets) for x in self.items)


class Reader:
    """Reads files that are versions of one another: an item whose text is known already is not read again."""

    def __init__(self) -> None:
        self.known: dict[str, Item] = {}
        self.nets: dict[str, str] = {}

    def read(self, data: bytes, project: bytes | None = None) -> Items:
        text = data.decode("utf-8").replace("\r\n", "\n")
        root, items = self._blocks(text) or self._whole(text)
        nets = {str(n[1]): str(n[2]) for n in sx.children(root, "net") if len(n) >= 3}
        if nets == self.nets:
            nets = self.nets  # the same object: what was worked out with it stays good
        self.nets = nets
        return Items(items + _project(project), root, nets)

    def _blocks(self, text: str) -> tuple[list, list[Item]] | None:
        """Cut before every "(" at the first indent. Each piece must be one complete list on its own: then reading them
        one by one is the same as reading the whole text. If one is not, None, and the text is read whole."""
        text = text.rstrip()
        m = _INDENT.search(text)
        if not m or not text.endswith(")"):
            return None
        head, *pieces = text[:-1].split("\n" + m[1] + "(")
        root = _one(head + ")")
        if not root or isinstance(root[0], list):
            return None
        items = [Item(json.dumps(n), n) for n in root[1:] if isinstance(n, list) and n]
        for s in pieces:
            x = self.known.get(s)
            if x is None:
                node = _one("(" + s)
                if not node or isinstance(node[0], list):
                    return None
                x = Item(s, node)
            items.append(x)
        new = {x.text: x for x in items}
        self.known = new if len(self.known) > 3 * len(items) + 100 else self.known | new
        return [*root, *(x.node for x in items[len(items) - len(pieces):])], items

    @staticmethod
    def _whole(text: str) -> tuple[list, list[Item]]:
        root = sx.parse(text)
        return root, [Item(json.dumps(n), n) for n in root[1:] if isinstance(n, list) and n and not isinstance(n[0], list)]


def _project(data: bytes | None) -> list[Item]:
    """Net classes and design rules, which KiCad keeps in the .kicad_pro beside the board."""
    try:
        d = json.loads(data or b"{}")
        ns, rules = d.get("net_settings") or {}, ((d.get("board") or {}).get("design_settings") or {}).get("rules") or {}
        val = lambda v: v if isinstance(v, str) else json.dumps(v)  # noqa: E731
        rows = [["netclass", sx.QStr(c.get("name", "")), *([k, val(v)] for k, v in c.items() if k != "name" and "color" not in k)] for c in ns.get("classes") or []]
        rows += [["netclass_pattern", sx.QStr(p.get("pattern", "")), sx.QStr(p.get("netclass", ""))] for p in ns.get("netclass_patterns") or []]
        rows += [["netclass_assignment", sx.QStr(n), *map(sx.QStr, c if isinstance(c, list) else [c])] for n, c in (ns.get("netclass_assignments") or {}).items()]
        rows += [["design_rule", k, val(v)] for k, v in rules.items()]
    except (ValueError, AttributeError, TypeError):
        return []
    return [Item(json.dumps(r), r) for r in rows]


# ---- one way to write an item --------------------------------------------------------------------


def number(s: str) -> str:
    """0.200000 and 0.2 are one number, and so are -0 and 0."""
    if not _NUMBER.fullmatch(s):
        return s
    if "." in s:
        s = s.rstrip("0").rstrip(".")
        s = "-0" + s[1:] if s.startswith("-.") else "0" + s if s.startswith(".") else s
    return "0" if s in ("-0", "", "-") else s


def canon(node: list, nets: dict) -> tuple:
    """(head, (atoms), (children)): without ids and fills, nets by name, in one order."""
    head = str(node[0])
    if head == "net":  # (net 5), (net 5 "GND") or (net "GND")
        last = node[-1]
        return head, (str(last) if isinstance(last, sx.QStr) else nets.get(str(last), "" if str(last) == "0" else str(last)),), ()
    atoms, kids = [], []
    for x in node[1:]:
        if not isinstance(x, list):
            atoms.append(str(x) if isinstance(x, sx.QStr) else number(x))
        elif x and not isinstance(x[0], list) and x[0] not in IDS and x[0] not in FILLS and not (head == "footprint" and x[0] in FILE_HEAD):
            kids.append(canon(x, nets))
    if head not in ORDERED:
        kids.sort()
    if head in TRACKS and (s := _kid(kids, "start")) and (e := _kid(kids, "end")) and e[1] < s[1]:
        kids = [("start", e[1], ()) if k is s else ("end", s[1], ()) if k is e else k for k in kids]
    return head, tuple(atoms), tuple(kids)


def _kid(kids, head: str) -> tuple | None:
    return next((k for k in kids if k[0] == head), None)


def atoms(c: tuple, head: str) -> tuple:
    k = _kid(c[2], head)
    return k[1] if k else ()


def net_of(c: tuple) -> str:
    return "".join((atoms(c, "net") or atoms(c, "net_name"))[:1])


# ---- the difference -------------------------------------------------------------------------------


@dataclass
class Edit:
    """``fields`` of a changed item: [(path, old, new)]. A path is a chain of (head, name), name None for the only one
    with that head. The value is the tuple of atoms there; after "-" or "+" a whole child; after "*" an ordered list."""
    op: str  # "+", "-" or "~"
    kind: str
    old: tuple | None = None
    new: tuple | None = None
    fields: list = field(default_factory=list)
    uids: tuple = ()

    @property
    def item(self) -> tuple:
        return self.new or self.old


def _named(k: tuple, head: str, name: str | None) -> bool:
    return k[0] == head and (name is None or (k[1][0] if k[1] else "") == name)


def fields(a: tuple, b: tuple, path: tuple = ()) -> list:
    out = [(path, a[1], b[1])] if a[1] != b[1] else []
    if a[0] in ORDERED:
        return out + ([((*path, "*"), a[2], b[2])] if a[2] != b[2] else [])
    ca, cb = Counter(a[2]), Counter(b[2])
    gone, came = list((ca - cb).elements()), list((cb - ca).elements())
    for head in dict.fromkeys(k[0] for k in [*gone, *came]):
        alone = all(sum(k[0] == head for k in x[2]) == 1 for x in (a, b)) and head not in ("pad", "property", "fp_text")
        for n in [None] if alone else dict.fromkeys(k[1][0] if k[1] else "" for k in [*gone, *came] if k[0] == head):
            xs, ys = ([k for k in x[2] if _named(k, head, n)] for x in (a, b))
            if len(xs) == len(ys) == 1:
                out += fields(xs[0], ys[0], (*path, (head, n)))
            else:
                out += [((*path, "-"), k, None) for k in gone if _named(k, head, n)] + [((*path, "+"), None, k) for k in came if _named(k, head, n)]
    return out


def apply_fields(a: tuple, changes: list) -> tuple:
    """The new item from the old one and its changed fields: whatever ``fields`` left out would be missing here."""
    head, own, kids, deeper = a[0], a[1], list(a[2]), defaultdict(list)
    for path, old, new in changes:
        if not path:
            own = new
        elif path[0] == "*":
            kids = list(new)
        elif path[0] == "-":
            kids.remove(old)
        elif path[0] == "+":
            kids.append(new)
        else:
            deeper[path[0]].append((path[1:], old, new))
    for (h, n), more in deeper.items():
        i = next(i for i, k in enumerate(kids) if _named(k, h, n))
        kids[i] = apply_fields(kids[i], more)
    return head, own, tuple(kids if head in ORDERED else sorted(kids))


def prop(c: tuple, name: str) -> str:
    """A footprint's property; KiCad 6 and 7 keep the first two in fp_text."""
    return next((k[1][1] for k in c[2] if len(k[1]) > 1 and (k[0] == "property" and k[1][0] == name or k[0] == "fp_text" and k[1][0] == name.lower())), "")


def _pair_key(kind: str, c: tuple):
    """What makes it the same item without its id: a part's name, the kind of a setting."""
    if kind == "footprint":
        return prop(c, "Reference") or None
    if kind in ("netclass", "netclass_assignment", "design_rule", "property"):
        return c[1][:1]
    return kind if kind in SETTINGS and kind != "netclass_pattern" else None


def _take(items, left: Counter, key=lambda x: x.text) -> list:
    out, left = [], Counter(left)
    for x in items:
        if left[k := key(x)] > 0:
            left[k] -= 1
            out.append(x)
    return out


def edits(old: Items, new: Items) -> tuple[list[Edit], int]:
    """(every edit from ``old`` to ``new``, how many zones were only filled again)."""
    of_old, of_new = (lambda x: x.canon(old.nets)), (lambda x: x.canon(new.nets))
    a, b = old.items, new.items
    if old.nets is new.nets:  # then equal text is an equal item
        ta, tb = Counter(x.text for x in a), Counter(x.text for x in b)
        a, b = _take(a, ta - tb), _take(b, tb - ta)
    ca, cb = Counter(map(of_old, a)), Counter(map(of_new, b))
    same, texts = ca & cb, {x.text for x in a}
    gone, came = _take(a, ca - cb, of_old), _take(b, cb - ca, of_new)
    filled = sum(x.kind == "zone" and x.text not in texts and same[of_new(x)] > 0 and any(isinstance(k, list) and k and k[0] in FILLS for k in x.node) for x in b)
    pairs, used, ids = [], set(), {}
    by_id = {(x.kind, x.uid): x for x in came if x.uid}
    named = [defaultdict(list), defaultdict(list)]
    for side, xs, of in ((0, gone, of_old), (1, came, of_new)):
        for x in xs:
            if (k := _pair_key(x.kind, of(x))) is not None:
                named[side][x.kind, k].append(x)
    alone = []
    for x in gone:
        c, y = of_old(x), by_id.get((x.kind, x.uid))
        k = (x.kind, _pair_key(x.kind, c))
        if y is None and k[1] is not None and len(named[0][k]) == len(named[1][k]) == 1:
            y = named[1][k][0]
        if y is None or id(y) in used or x.kind in TRACKS and any(atoms(c, e) != atoms(of_new(y), e) for e in ("start", "mid", "end")):
            alone.append(x)  # a trace drawn elsewhere is told as removed and added: its pieces join into whole lines that way
        else:
            used.add(id(y))
            pairs.append((x, y))
    if any(x.kind in ("group", "generated") for x, _ in pairs):  # they list ids: a new id of the same item is no edit
        where = {of_new(y): y.uid for y in new.items}
        ids = {x.uid: u for x in old.items if x.uid and (u := where.get(of_old(x)))}
    out = []
    for x, y in pairs:
        co, cn = of_old(x), of_new(y)
        if ids and x.kind in ("group", "generated"):
            co, cn = _members(co, ids), _members(cn, {})
        if co != cn:
            out.append(Edit("~", x.kind, co, cn, fields(co, cn), tuple(dict.fromkeys(u for u in (x.uid, y.uid) if u))))
    out += [Edit("-", x.kind, of_old(x), None, [], (x.uid,) if x.uid else ()) for x in alone]
    out += [Edit("+", x.kind, None, of_new(x), [], (x.uid,) if x.uid else ()) for x in _unused(came, used)]
    return out, filled


def _unused(items: list[Item], used: set[int]) -> list[Item]:
    """Without the ones that have a partner; a copy of an item is the same object twice and only one of them has."""
    used, out = set(used), []
    for x in items:
        if id(x) in used:
            used.remove(id(x))
        else:
            out.append(x)
    return out


def _members(c: tuple, ids: dict) -> tuple:
    return c[0], c[1], tuple(sorted((k[0], tuple(sorted(ids.get(u, u) for u in k[1])), k[2]) if k[0] == "members" else k for k in c[2]))


# ---- the notation ------------------------------------------------------------------------------------


def _xy(a) -> str:
    return f"({a[0]},{a[1]})" if len(a) > 1 else "(?)"


def _word(s: str) -> str:
    return s if re.fullmatch(r"[a-z_]{1,24}|-?[\d.]{1,12}", s) else ref(s)


def lisp(c: tuple, room: int = 10**9) -> str:
    """Any item as the file writes it, every text from the board quoted."""
    s = f"({_word(c[0])}" + "".join(f" {_word(a)}" for a in c[1]) + "".join(" " + lisp(k) for k in c[2]) + ")"
    return s if len(s) <= room else s[: room - 1].rsplit(" ", 1)[0] + " …"


def _extras(c: tuple, known: set[str], long: bool) -> str:
    """What the short form leaves out: written out in ``detail``, one sign for it in a block."""
    kids = [k for k in c[2] if k[0] not in known]
    if not kids and not c[1]:
        return ""
    return " " + " ".join([*map(_word, c[1]), *map(lisp, kids)]) if long else " …"


def points(c: tuple) -> list[str]:
    """The corners of a zone or drawing."""
    pts = _kid((_kid(c[2], "polygon") or c)[2], "pts")
    return [_xy(k[1]) if k[0] == "xy" else lisp(k) for k in pts[2]] if pts else []


def _place(c: tuple, long: bool = False) -> str:
    if a := atoms(c, "at"):
        return f"at {_xy(a)}" + (f" {a[2]}°" if len(a) > 2 and a[2] != "0" else "")
    ends = [atoms(c, e) for e in ("start", "mid", "center", "end")]
    if any(ends):
        return "->".join(_xy(e) for e in ends if e)
    pts = points(c)
    return "" if not pts else "corners " + " ".join(pts) if long or len(pts) <= 8 else f"{len(pts)} corners from {pts[0]}"


def _layers(c: tuple) -> str:
    return " ".join(map(ref, atoms(c, "layer") or atoms(c, "layers")))


def _width(c: tuple) -> str:
    w = atoms(c, "width") or atoms(_kid(c[2], "stroke") or ("", (), ()), "width")
    return f" w{w[0]}" if w else ""


def _drilled(c: tuple) -> str:
    ls = atoms(c, "layers")
    return "/".join([*atoms(c, "size"), *atoms(c, "drill")]) + ("" if ls in ((), ("F.Cu", "B.Cu")) else " " + "-".join(map(ref, ls)))


def name(c: tuple) -> str:
    """What an item is, without its place."""
    k = c[0]
    if k == "footprint":
        return f"footprint {ref(prop(c, 'Reference'))} {q(prop(c, 'Value'))}"
    if k in TRACKS:
        return f"{k} {_layers(c)} {q(net_of(c))}"
    if k == "via":
        return f"via {q(net_of(c))}"
    if k == "zone":
        return f"zone {'keepout' if _kid(c[2], 'keepout') else q(net_of(c))} {_layers(c)}"
    if k == "net":
        return f"net {q(''.join(c[1]))}"
    if k in SETTINGS:
        return " ".join([k, *map(_word, c[1][:1] if k in ("property", "design_rule") or k.startswith("netclass") else ())])
    return " ".join(filter(None, [_word(k), _layers(c), q(c[1][0]) if k in ("gr_text", "dimension", "group", "image") and c[1] else ""]))


VIA, TRACK = {"at", "size", "drill", "layers", "net"}, {"start", "mid", "end", "width", "layer", "net"}


UUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _no_ids(x: tuple) -> tuple:
    """Names of an item, or an item, with ids as a count: they say nothing to a reader, and a group has one for every member."""
    if len(x) == 3 and isinstance(x[0], str) and isinstance(x[1], tuple) and isinstance(x[2], tuple):
        return x[0], _no_ids(x[1]), tuple(map(_no_ids, x[2]))
    rest = tuple(_no_ids(a) if isinstance(a, tuple) else a for a in x if not (isinstance(a, str) and UUID.fullmatch(a)))
    n = len(x) - len(rest)
    return rest + ((f"{n}_item{'s' if n > 1 else ''}",) if n else ())


def whole(c: tuple, long: bool = False) -> str:
    """An added or removed item."""
    c = _no_ids(c)
    k = c[0]
    if k == "via":
        return f"{name(c)} {_xy(atoms(c, 'at'))} {_drilled(c)}{_extras(c, VIA, long)}"
    if k == "footprint":
        pads = [f"{_word(p[1][0]) if p[1] else '?'} {q(net_of(p))}" for p in c[2] if p[0] == "pad"]
        n = len(pads) if long else 4
        return (f"{name(c)} {_place(c)} {_layers(c)}, {len(pads)} pads: {', '.join(pads[:n]) or 'none'}" + (f" +{len(pads) - n} more" if len(pads) > n else "")
                + _extras(c, {"at", "layer"}, long))
    if k in SETTINGS:
        return lisp(c, 10**9 if long else 300)
    if k == "net":
        return name(c)
    own = (c[0], c[1][1:], c[2]) if k in ("gr_text", "group", "dimension", "image") else c
    return " ".join(filter(None, [name(c), _place(c, long)])) + _width(c) + _extras(own, TRACK | {"at", "center", "layers", "net_name", "polygon", "pts", "stroke"}, long)


def _value(v, long: bool) -> str:
    v = _no_ids(v)
    if len(v) == 3 and isinstance(v[0], str) and isinstance(v[1], tuple):
        return lisp(v, 10**9 if long else 100)
    return " ".join(_word(a) if isinstance(a, str) else lisp(a, 10**9 if long else 60) for a in v) or "nothing"


def _corners(old: tuple, new: tuple, long: bool) -> str:
    a, b = ([_xy(k[1]) if k[0] == "xy" else lisp(k) for k in ks] for ks in (old, new))
    out = [(f"[{i}] " if long else "") + f"{' '.join(a[i:j]) or 'nothing'} -> {' '.join(b[k:m]) or 'nothing'}"
           for tag, i, j, k, m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if tag != "equal"]
    n = len(out) if long else 4
    return f"{len(a)} -> {len(b)} {'corners' if old and old[0][0] == 'xy' else 'entries'}: " + "; ".join(out[:n]) + (f"; +{len(out) - n} more places" if len(out) > n else "")


def _path(path: tuple) -> str:
    return ".".join(_word(h) + (f" {_word(n)}" if n else "") for h, n in (p for p in path if isinstance(p, tuple)))


def _follows(e: Edit) -> tuple[list, str]:
    """A footprint's fields without the angles that only turned with it, and a sentence for those."""
    angle = lambda at: float(at[2]) if len(at) > 2 else 0.0  # noqa: E731
    rest, n = [], 0
    try:
        turn = round((angle(atoms(e.new, "at")) - angle(atoms(e.old, "at"))) % 360, 4)
        for f in e.fields:
            p, x, y = f
            own = turn and len(p) == 2 and p[1] == ("at", None) and x[:2] == y[:2] and round((angle(y) - angle(x)) % 360, 4) == turn
            n += bool(own)
            if not own:
                rest.append(f)
    except ValueError:
        return e.fields, ""
    return rest, f"{n} pad and text angles turned with it" if n else ""


def changed(e: Edit, long: bool = False) -> str:
    """A changed item: where it is, then each field, old -> new."""
    c, k = e.old, e.kind
    fs, note = _follows(e) if k == "footprint" else (e.fields, "")
    at = next((f for f in fs if f[0] == (("at", None),)), None)
    place = "" if k in SETTINGS else _place(c, long)
    if at:
        x, y = at[1:]
        place = f"at {_xy(x)}" + (f" -> {_xy(y)}" if x[:2] != y[:2] else "")
        if x[2:] != y[2:]:
            place += f" turned {''.join(x[2:]) or 0}° -> {''.join(y[2:]) or 0}°"
    flipped = k == "footprint" and any(f[0] == (("layer", None),) for f in fs)
    out, small = [], 0
    for f in fs:
        path, x, y = f
        if f is at:
            continue
        last, own = path[-1] if path else "", _path(path)
        own += " " if own else ""
        if flipped and not long and len(path) > 1:
            small += 1
        elif last == "*":
            out.append((own if len(path) < 2 or path[-2][0] != "pts" else "") + _corners(x, y, long))
        elif last in ("+", "-"):
            out.append(f"{last} {own}{_value(y if x is None else x, long)}")
        elif len(path) == 1 and path[0][0] in ("property", "fp_text"):
            out.append(f"{_word(path[0][1])} {q(''.join(x[1:]))} -> {q(''.join(y[1:]))}")
        else:
            out.append(f"{own}{_value(x, long)} -> {_value(y, long)}")
    if small:
        out.append(f"{small} fields of its pads and drawings changed with the flip")
    n = len(out) if long else 6
    text = "; ".join([*out[:n], *[f"+{len(out) - n} more fields"] * (len(out) > n), *[note] * bool(note)])
    size = f" {_drilled(c)}" if k == "via" else _width(c) if k in TRACKS else ""
    return " ".join(filter(None, [name(c), place])) + size + ((": " if k in SETTINGS else ", ") + text if text else "")


def _chains(cs: list[tuple]) -> list[list[tuple]]:
    """Segments joined end to end, as lists of points; a fork ends a line."""
    at = defaultdict(list)
    for i, c in enumerate(cs):
        for e in ("start", "end"):
            at[atoms(c, e)].append(i)
    left, out = dict.fromkeys(range(len(cs))), []

    def walk(i: int | None, p: tuple) -> None:
        pts = [p]
        while i is not None:
            del left[i]
            s, e = atoms(cs[i], "start"), atoms(cs[i], "end")
            p = e if p == s else s
            pts.append(p)
            i = next((j for j in at[p] if j in left), None) if len(at[p]) == 2 else None
        out.append(pts)

    for i in range(len(cs)):  # from loose ends and forks first; what is left then are closed rings
        for e in ("start", "end"):
            if i in left and len(at[atoms(cs[i], e)]) != 2:
                walk(i, atoms(cs[i], e))
    while left:
        i = next(iter(left))
        walk(i, atoms(cs[i], "start"))
    return out


def lines(es: list[Edit], long: bool = False) -> list[tuple[str, int]]:
    """[(line, how many items it stands for)]: changed items, then removed ones, then added ones.
    Segments that join are one line with all their points, equal vias one line with all their places."""
    out = [(f"~ {changed(e, long)}", 1) for e in es if e.op == "~"]
    for op in "-+":
        runs: dict = defaultdict(list)
        for c in (e.item for e in es if e.op == op):
            if c[0] in ("segment", "via"):
                runs[c[0], c[1], tuple(k for k in c[2] if k[0] not in ("start", "end", "at"))].append(c)
            else:
                out.append((f"{op} {whole(c, long)}", 1))
        for (kind, _, _), cs in runs.items():
            c = cs[0]
            if kind == "via" and len(cs) > 1:
                out.append((f"{op} {len(cs)} vias {q(net_of(c))} {_drilled(c)} at {' '.join(_xy(atoms(x, 'at')) for x in cs)}{_extras(c, VIA, long)}", len(cs)))
            elif kind == "via":
                out.append((f"{op} {whole(c, long)}", 1))
            else:
                for pts in _chains(cs):
                    n = len(pts) - 1
                    out.append((f"{op} {f'{n} segments' if n > 1 else 'segment'} {_layers(c)} {q(net_of(c))} {'->'.join(map(_xy, pts))}{_width(c)}{_extras(c, TRACK, long)}", n))
    return out
