"""Proof that KiCad uses every custom rule in a project's ``.kicad_dru``.

kicad-cli says nothing about a rule it cannot use. Seen with KiCad 9.0.1:

- a syntax error (unknown constraint, missing unit, unknown clause) drops the whole file;
- an unknown function, or ``=`` for ``==``, drops that one rule and keeps the rest (9.0.9 is reported to
  read an unknown function as false instead, so function names are checked here, without asking KiCad);
- an unknown property (``A.NetNam``) keeps the rule, which then never matches;
- a layer this board does not have keeps the rule, which then never matches;
- so do a word that means nothing (``NetName`` for ``A.NetName``), an item other than A, B and AB, and an
  ``assertion`` with any of these in it.

A constraint without a ``min`` is fine: KiCad keeps the smallest value that held before it and takes over only the
rule's severity (drc_engine.cpp; tried with 9.0.1 for every constraint in ``_KINDS``). With ``(severity ignore)`` it
switches that check off, so ``strict`` leaves such constraints out of the check of our own fixes.

So KiCad is asked, once per rules file, on a small board of our own: every condition is repeated in a
rule that must fire if the condition can be read, and every property is compared with itself on one item
of each kind, which holds only if KiCad knows the name. Layer names are compared with the board's own.

Not covered: a text that matches nothing (a net, a net class, ``A.Type == 'Vai'``). KiCad allows that on purpose.
"""

from __future__ import annotations

import fnmatch
import json
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import kicad_run, sexpr
from .sexpr import child, children, value

_STRINGS = re.compile(r"'[^']*'")
_PROPERTY = re.compile(r"\b(?:A|B|AB)\.(\w+)\b(?!\s*\()", re.I)
_TOKEN = re.compile(r"(?P<space>\s+)|(?P<text>'[^'\\]*')|(?P<number>\d+(?:\.\d*)?(?:mm|mil|in|deg|fs|ps)?(?![\w.]))|(?P<word>[A-Za-z_]\w*)|(?P<op>==|!=|<=|>=|&&|\|\||[-+*/<>!(),.])")
# the functions of KiCad 9: how many values each takes, and the first version known to have it (test_drc_gate.py shows
# that each works in the KiCad installed here); KiCad does not mind the case
_FUNCTIONS = {f.lower(): (n, ()) for n, names in enumerate((
    "isPlated isMicroVia isBlindBuriedVia isCoupledDiffPair",
    "existsOnLayer insideCourtyard insideFrontCourtyard insideBackCourtyard insideArea intersectsCourtyard intersectsFrontCourtyard "
    "intersectsBackCourtyard intersectsArea enclosedByArea memberOf memberOfGroup memberOfFootprint memberOfSheet inDiffPair getField "
    "hasNetclass",
    "fromTo")) for f in names.split()} | {"hasexactnetclass": (1, (9, 0, 9)), "memberofsheetorchildren": (1, (9, 0, 9)), "hascomponentclass": (1, (9,))}
_UNITS = {"mm": 1.0, "mil": 0.0254, "mils": 0.0254, "in": 25.4, "um": 0.001}
RULES_PER_RUN, PROPERTIES_PER_RUN = 60, 8  # KiCad stops at 199 violations of one kind


@dataclass
class CustomRule:
    name: str
    text: str  # as written
    conditions: tuple[str, ...]
    layers: tuple[str, ...]
    node: list


def _strip_comments(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def parse_rules(text: str) -> list[CustomRule] | None:
    """The rules of a ``.kicad_dru``, or None if the file does not read as one."""
    try:
        text = _strip_comments(text)
        top = sexpr.parse("(dru " + text + "\n)")
        if not text.strip():
            return []
        if any(not isinstance(x, list) or not x or str(x[0]) not in ("version", "rule") for x in top[1:]) or child(top, "version") is None:
            return None
        blocks = _blocks(text)
        rules = [r for r in children(top, "rule")]
        if len(blocks) != len(rules):
            return None
        return [CustomRule(str(r[1]) if len(r) > 1 and not isinstance(r[1], list) else "", b,
                           (*(str(c[1]) for c in children(r, "condition") if len(c) > 1),
                            *(str(c[2]) for c in children(r, "constraint") if len(c) > 2 and str(c[1]) == "assertion")), tuple(str(c[1]) for c in children(r, "layer") if len(c) > 1), r)
                for r, b in zip(rules, blocks)]
    except (ValueError, IndexError, TypeError):
        return None


def _blocks(text: str, head: str = "rule") -> list[str]:
    """The source text of each top-level ``(rule ...)``, or ``(head ...)``."""
    out, depth, start, quoted, i = [], 0, 0, False, 0
    while i < len(text):
        c = text[i]
        if quoted:
            if c == "\\":
                i += 1
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c == "(":
            if depth == 0:
                start = i
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced")
            if depth == 0 and re.match(rf"\(\s*{head}\b", text[start:i]):
                out.append(text[start:i + 1])
        i += 1
    if depth or quoted:
        raise ValueError("unbalanced")
    return out


def board_layers(board_text: str) -> set[str]:
    """Every layer name of the board, with the names the user gave them."""
    m = re.search(r"\(layers\s*\(", board_text)
    if not m:
        return set()
    names: set[str] = set()
    for a, b in re.findall(r'\(\d+\s+"?([^"\s()]+)"?\s+\w+(?:\s+"([^"]*)")?[^()]*\)', board_text[m.start():m.start() + 12000].split("(setup", 1)[0]):
        names |= {a, b} - {""}
    return names


def _names_a_layer(name: str, have: set[str]) -> bool:
    return name in ("outer", "inner") or any(fnmatch.fnmatchcase(x, name) for x in have)


# ---- the small board ---------------------------------------------------------------------------


class _Bench:
    """A board of test items, and the rules that must fire on them."""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.nets: list[str] = ["emc"]
        self.rules: list[str] = []
        self.owner: dict[str, tuple] = {}  # item uuid -> what it proves

    def _id(self, what) -> str:
        u = str(uuid.uuid4())
        self.owner[u] = what
        return f'(uuid "{u}")'

    def condition(self, key: tuple, condition: str | None) -> None:
        """A track that breaks a rule of its own, whose condition repeats ``condition``."""
        k = len(self.nets) + 1
        net = f"__emc_rule_{k}"
        self.nets.append(net)
        test = f"A.NetName == '{net}'" + (f" && (({condition}) || 1 == 1)" if condition is not None else "")
        y = 3.0 * k
        self.items.append(f'(segment (start 10 {y}) (end 12 {y}) (width 0.2) (layer "F.Cu") (net {k}) {self._id(key)})')
        self.rules.append(f'(rule "{net}" (severity error) (constraint track_width (min 47mm)) (condition "{_quote(test)}"))')

    def prop(self, name: str, k: int) -> None:
        """One item of each kind, forbidden if the property has a value there."""
        x, y, key = 100 + 20 * k, 50, ("property", name)
        i = lambda: self._id(key)  # noqa: E731
        near = f"A.Position_X > {x}mm && A.Position_X < {x + 19}mm"
        self.items += [
            f'(segment (start {x + 1} {y}) (end {x + 1} {y + 1}) (width 0.3) (layer "F.Cu") (net 1) {i()})',
            f'(via (at {x + 3} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) {i()})',
            f'(footprint "emc:p" (layer "F.Cu") {i()} (at {x + 5} {y}) (property "Reference" "R{k}" (at 0 -2) (layer "F.SilkS") {i()})'
            f' (property "Value" "v" (at 0 2) (layer "F.Fab") {i()}) (path "/{uuid.uuid4()}") (sheetname "/a/") (sheetfile "a.kicad_sch") (attr smd)'
            f' (fp_line (start -1 -1) (end 1 -1) (stroke (width 0.1) (type solid)) (layer "F.CrtYd") {i()})'
            f' (pad "1" smd roundrect (at 0 0) (size 1 1) (layers "F.Cu") (roundrect_rratio 0.2) (net 1 "emc") {i()})'
            f' (pad "2" thru_hole circle (at 2 0) (size 1.6 1.6) (drill 1) (layers "*.Cu") (net 1 "emc") {i()}))',
            f'(gr_line (start {x + 10} {y}) (end {x + 10} {y + 1}) (stroke (width 0.2) (type solid)) (layer "F.Cu") {i()})',
            f'(gr_text "t" (at {x + 12} {y}) (layer "F.Cu") {i()} (effects (font (size 1 1) (thickness 0.15))))',
            f'(zone (net 1) (net_name "emc") (layer "F.Cu") {i()} (name "z") (priority 1) (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.2)'
            f' (filled_areas_thickness no) (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy {x + 14} {y}) (xy {x + 16} {y}) (xy {x + 16} {y + 2}) (xy {x + 14} {y + 2})))'
            f' (filled_polygon (layer "F.Cu") (pts (xy {x + 14} {y}) (xy {x + 16} {y}) (xy {x + 16} {y + 2}) (xy {x + 14} {y + 2}))))',
        ]
        self.rules.append(f'(rule "__emc_property_{k}" (severity error) (constraint disallow track via hole pad zone graphic text footprint)'
                          f' (condition "A.{name} == A.{name} && {near}"))')

    def run(self, dru: str) -> set[tuple]:
        """What fired, with the project's own rules in front."""
        from . import drc

        nets = "".join(f'(net {k} "{n}")\n' for k, n in enumerate(self.nets, 1))
        text = ('(kicad_pcb (version 20241229) (generator "emc_advisor") (general (thickness 1.6))\n'
                '(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (1 "F.Mask" user) (3 "B.Mask" user) (5 "F.SilkS" user)'
                ' (7 "B.SilkS" user) (25 "Edge.Cuts" user) (31 "F.CrtYd" user) (29 "B.CrtYd" user) (35 "F.Fab" user) (33 "B.Fab" user))\n'
                f'(setup (pad_to_mask_clearance 0))\n(net 0 "")\n{nets}' + "\n".join(self.items) + "\n)\n")
        from .fab_rules import _ALL_TYPES

        with kicad_run.folder("emc-rules-") as d:
            pcb = Path(d) / "rules.kicad_pcb"
            pcb.write_text(text)
            pcb.with_suffix(".kicad_dru").write_text(dru + "\n" + "\n".join(self.rules) + "\n")
            pcb.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {"rules": {}, "rule_severities": {
                t: "error" if t in ("track_width", "items_not_allowed") else "ignore" for t in _ALL_TYPES}}}, "meta": {"version": 3}}))
            with kicad_run.label("whether KiCad uses the project's custom rules"):
                found = drc.run_drc(pcb).get("violations", [])
        return {self.owner[i["uuid"]] for v in found if v.get("type") in ("track_width", "items_not_allowed") for i in v.get("items", []) if i.get("uuid") in self.owner}


def _quote(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


# ---- the proof ------------------------------------------------------------------------------------

_LOCK = threading.Lock()
_PROVEN: dict[str, str] = {}  # rules text -> "" if KiCad uses every rule, else what is wrong


def _where(r: CustomRule) -> str:
    return f'the project\'s custom rule "{r.name}"' if r.name else "one of the project's custom rules (it has no name)"


def _ask_kicad(dru: str, rules: list[CustomRule]) -> str:
    conditions = [(k, c) for k, r in enumerate(rules) for c in r.conditions if c.strip()]
    props: dict[str, int] = {}  # name -> the first rule that uses it
    for k, c in conditions:
        for p in _PROPERTY.findall(_STRINGS.sub("''", c)):
            if p.lower() not in {x.lower() for x in props}:  # KiCad does not mind the case
                props[p] = k
    names = list(props)
    runs = max(-(-len(conditions) // RULES_PER_RUN), -(-len(names) // PROPERTIES_PER_RUN), 1)

    def one(n: int) -> tuple[set, _Bench]:
        b = _Bench()
        b.condition(("file",), None)
        for k, c in conditions[n * RULES_PER_RUN:(n + 1) * RULES_PER_RUN]:
            b.condition(("rule", k, c), c)
        for i, p in enumerate(names[n * PROPERTIES_PER_RUN:(n + 1) * PROPERTIES_PER_RUN]):
            b.prop(p, i)
        return b.run(dru), b

    with ThreadPoolExecutor(3) as pool:
        got = list(pool.map(kicad_run.carry(one), range(runs)))
    fired = set().union(*(f for f, _ in got))
    if any(("file",) not in f for f, _ in got):
        # a syntax error anywhere drops the whole file: find the rule by loading each on its own
        head = "(version 1)\n"

        def alone(r: CustomRule) -> bool:
            b = _Bench()
            b.condition(("file",), None)
            return bool(b.run(head + r.text))

        with ThreadPoolExecutor(4) as pool:
            for r, ok in zip(rules, pool.map(kicad_run.carry(alone), rules)):
                if not ok:
                    return f"KiCad cannot read {_where(r)}, and then drops every custom rule"
        return "KiCad cannot read the project's custom rules file, and then drops every rule in it"
    for k, c in conditions:
        if ("rule", k, c) not in fired:
            return f"KiCad cannot read the condition of {_where(rules[k])}, and drops the rule"
    for p in names:
        if ("property", p) not in fired:
            return f'{_where(rules[props[p]])} uses a property KiCad does not know ("{p}"), so it never applies'
    return ""


def _tokens(condition: str) -> list[tuple[str, str]] | None:
    """[(kind, text)]: text, number, word, op. None if something in it is none of these."""
    out, at = [], 0
    while at < len(condition):
        m = _TOKEN.match(condition, at)
        if not m:
            return None
        if m.lastgroup != "space":
            out.append((m.lastgroup, m.group(m.lastgroup)))
        at = m.end()
    return out


def _version_here() -> tuple[int, ...]:
    from . import drc

    return tuple(int(x) for x in re.findall(r"\d+", drc.cli_version())[:3])


def _bad_condition(condition: str, have: set[str]) -> str:
    """What in a condition KiCad may not know, or "". KiCad 9.0.1 says nothing about most of it, and the rule then
    never applies: every word must be one we know, or a property, which KiCad is asked about."""
    ts = _tokens(condition)
    if ts is None or not ts:
        return "it cannot be read" if ts is None else "it is empty"
    texts = [x[1:-1] if k == "text" else x for k, x in ts] + [""] * 3
    kinds = [k for k, _ in ts] + [""] * 3
    layers = []  # texts that must name a layer
    i = 0
    while i < len(ts):
        word = texts[i]
        if kinds[i] != "word":
            i += 1
            continue
        if texts[i + 1] == "(" and kinds[i + 1] == "op":
            return f'"{word}" is called without an item, such as A.{word}'
        if texts[i + 1] != "." or kinds[i + 1] != "op":
            if word != "L":
                return f'"{word}" stands for nothing; a property needs an item, such as A.{word}'
            start = i
            i += 1
        else:
            if word not in ("A", "B", "AB"):
                return f'"{word}." is no item; it has to be A, B or AB'
            name, start = texts[i + 2], i
            if kinds[i + 2] != "word":
                return "it cannot be read"
            i += 3
            if texts[i] == "(" and kinds[i] == "op":
                need, since = _FUNCTIONS.get(name.lower(), (None, ()))
                if need is None:
                    return f'it uses a function that is not known ("{name}")'
                if since > _version_here():
                    return f'it uses a function that this KiCad may not know ("{name}")'
                args, i = 0, i + 1
                while texts[i] != ")" or kinds[i] != "op":
                    if args and (texts[i], kinds[i]) != (",", "op"):
                        return f'the values of "{name}" are more than plain texts'
                    i += bool(args)
                    if kinds[i] != "text":  # KiCad can work a value out, but nobody can tell here whether it means anything
                        return f'"{name}" takes {need or "no"} value{"" if need == 1 else "s"} in the brackets, as plain text'
                    if name.lower() == "existsonlayer":
                        layers.append(texts[i])
                    args, i = args + 1, i + 1
                i += 1
                if args != need:
                    return f'"{name}" takes {need or "no"} value{"" if need == 1 else "s"} in the brackets'
                continue
            if not name.lower().startswith("layer"):
                continue
            if name.lower() not in ("layer", "layer_top", "layer_bottom"):
                continue
        # a layer, compared with a name on either side
        if texts[i] == "==" and kinds[i + 1] == "text":
            layers.append(texts[i + 1])
        if start >= 2 and texts[start - 1] == "==" and kinds[start - 2] == "text":
            layers.append(texts[start - 2])
    for name in layers:
        if not _names_a_layer(name, have):
            return f'it is for a layer this board does not have ("{name}")'
    return ""


# constraint with a smallest value -> the kinds of violation KiCad reports for it
_KINDS = {
    "clearance": ("clearance", "shorting_items", "tracks_crossing"), "hole_clearance": ("hole_clearance",), "edge_clearance": ("copper_edge_clearance",),
    "hole_to_hole": ("hole_to_hole",), "courtyard_clearance": ("courtyards_overlap",), "silk_clearance": ("silk_overlap", "silk_over_copper", "silk_edge_clearance"),
    "physical_clearance": ("clearance",), "physical_hole_clearance": ("hole_clearance",), "creepage": ("creepage",), "track_width": ("track_width",),
    "annular_width": ("annular_width",), "via_diameter": ("via_diameter",), "hole_size": ("drill_out_of_range", "microvia_drill_out_of_range"),
}


def strict(dru: str) -> tuple[str, set[str]]:
    """(the rules without the constraints that can only loosen a check, the kinds of violation to treat as errors).

    Without a ``min`` a constraint changes nothing but the severity. Left out, the board's normal rule holds, which our
    fixes have to keep. A rule that says ``error`` could have made a warning an error: then that kind is one everywhere.

    A creepage rule with ``ignore`` becomes a warning. KiCad lists two items once, with what the first layer says, so an ignored
    layer would hide an error on the next one."""
    out, errors, changed = ["(version 1)"], set(), False
    for r in parse_rules(dru) or []:
        severity, cs = str(value(r.node, "severity", "") or ""), list(children(r.node, "constraint"))
        loose = [str(c[1]) in _KINDS and child(c, "min") is None
                 and (str(c[1]).endswith("clearance") or str(c[1]) in ("hole_to_hole", "creepage") or child(c, "max") is None or severity not in ("", "error"))
                 for c in cs]
        if any(loose):
            changed = True
            if severity == "error":
                errors |= {k for c, x in zip(cs, loose) if x for k in _KINDS[str(c[1])]}
        quiet = [severity == "ignore" and str(c[1]) == "creepage" and not x for c, x in zip(cs, loose)]
        if any(quiet):
            changed = True
            out += [re.sub(r"(\(\s*severity\s+)\"?ignore\"?(?=\s*\))", r"\1warning", t) for t in _less(r, [not q for q in quiet])]
        out += _less(r, [x or q for x, q in zip(loose, quiet)])
    return ("\n".join(out) + "\n", errors) if changed else (dru, set())


def _less(r: CustomRule, gone: list[bool]) -> list[str]:
    """The rule's text without these of its constraints; nothing if none is left."""
    text = r.text
    for clause, x in zip(_blocks(text[1:-1], "constraint"), gone):
        text = text.replace(clause, "", 1) if x else text
    return [] if all(gone) else [text]


def without_creepage(dru: str) -> str:
    """The rules without creepage, which KiCad can take minutes to measure between large pours (uverter-microinverter: 223 s of
    227 s). For the rounds that look for good spots only: nothing passes before a run with every rule. The same text if there is none."""
    rules = parse_rules(dru) or []
    gone = [[str(c[1]) == "creepage" for c in children(r.node, "constraint")] for r in rules]
    return "\n".join(["(version 1)", *(t for r, g in zip(rules, gone) for t in _less(r, g))]) + "\n" if any(map(any, gone)) else dru


def creepage_asked(dru: str) -> list[tuple[float | None, str]]:
    """What each creepage constraint asks for: (mm, or None if it cannot be read; the severity the rule names, or "")."""
    return [(_mm(value(c, "min", "")), str(value(r.node, "severity", "") or ""))
            for r in parse_rules(dru) or [] for c in children(r.node, "constraint") if str(c[1]) == "creepage" and child(c, "min") is not None]


def problem(dru: str, board_text: str) -> str:
    """Why the project's custom rules cannot all be relied on, naming the rule; "" if they can."""
    rules = parse_rules(dru)
    if rules is None:
        return "the project's custom rules file is not valid, and KiCad then drops every rule in it"
    if not rules:
        return ""
    have = board_layers(board_text)
    for r in rules:
        if child(r.node, "constraint") is None:
            return f"{_where(r)} has no constraint, so it asks for nothing"
        for c in r.conditions:
            if why := _bad_condition(c, have):
                return f"KiCad cannot read the condition of {_where(r)}: {why}, so the rule is dropped or never applies"
        for name in r.layers:
            if not _names_a_layer(name, have):
                return f'{_where(r)} is for a layer this board does not have ("{name}"), so it never applies'
    with _LOCK:  # one proof at a time: the next caller finds the answer
        if dru not in _PROVEN:
            while len(_PROVEN) > 8:
                _PROVEN.pop(next(iter(_PROVEN)))
            _PROVEN[dru] = _ask_kicad(dru, rules)
        return _PROVEN[dru]


# ---- the project's own edge rule, for poured copper ---------------------------------------------------


def _mm(text: str) -> float | None:
    m = re.fullmatch(r"\s*(-?[\d.]+)\s*([a-z]+)\s*", str(text))
    return float(m[1]) * _UNITS[m[2]] if m and m[2] in _UNITS else None


KICAD_EDGE_DEFAULT = 0.5  # mm: Board Setup's own value when the project has none


def edge_limits(board_path: Path, layer: str) -> list[tuple[float, str, str]]:
    """What the project asks between a pour on ``layer`` and the board edge: ``[(mm, "error" |
    "warning", whose rule)]``, the plain limit first.

    A custom rule replaces the Board Setup value, as in KiCad. A rule with a condition cannot be
    worked out here, so its limit is held against every pour it might mean."""
    try:
        ds = json.loads(board_path.with_suffix(".kicad_pro").read_text())["board"]["design_settings"]
    except (OSError, ValueError, KeyError, TypeError):
        ds = {}
    raw = (ds.get("rules") or {}).get("min_copper_edge_clearance", KICAD_EDGE_DEFAULT)
    severity = (ds.get("rule_severities") or {}).get("copper_edge_clearance", "error")
    limit, who, maybe = float(raw) if isinstance(raw, (int, float)) else KICAD_EDGE_DEFAULT, "board setup constraints edge", []
    dru = board_path.with_suffix(".kicad_dru")
    for r in (parse_rules(dru.read_text()) or []) if dru.exists() else []:
        mins = [_mm(m[1]) for c in children(r.node, "constraint") if str(c[1]) == "edge_clearance" for m in children(c, "min")]
        if not mins and str(value(r.node, "severity", "")) == "error" and any(str(c[1]) == "edge_clearance" for c in children(r.node, "constraint")):
            severity, maybe = "error", [(v, "error", w) for v, _, w in maybe]  # it asks for no value of its own, but it may make this an error
        if not mins or mins[-1] is None:
            continue
        on = lambda n: {"outer": layer in ("F.Cu", "B.Cu"), "inner": layer.startswith("In")}.get(n, fnmatch.fnmatchcase(layer, n))  # noqa: E731
        if r.layers and not on(r.layers[-1]):
            continue
        own = str(value(r.node, "severity", "") or severity)
        if any(c.strip() for c in r.conditions):
            maybe.append((mins[-1], own, f"rule '{r.name}'"))
        else:
            limit, who, severity, maybe = mins[-1], f"rule '{r.name}'", own, []
    return [(v, s, w) for v, s, w in [(limit, severity, who), *maybe] if v > 0 and s in ("error", "warning")]
