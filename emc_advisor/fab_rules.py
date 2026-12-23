"""A fab's published design rules as a second, separate KiCad DRC.

**Strictest wins.** KiCad applies only the last matching custom rule, even over the Board Setup
minimums, so fab rules appended to a project's ``.kicad_dru`` would loosen any stricter project
rule. The two sets are therefore never mixed. The project's rules run as before (``drc.py``);
the fab's run on a second temporary copy that holds nothing else. Copper must pass both, which is
the stricter limit everywhere, whatever conditions the project's rules use. Inside the fab file the
rules are sorted from loosest to strictest, so where several match, the strictest is the last.

The fab copy has its own ``.kicad_pro``, so a check the project switched off still runs, and pad,
footprint and zone clearances are removed from it, because KiCad lets those override custom rules.

**Never a false pass.** KiCad drops a rule it cannot read without saying so, sometimes one rule and
not the rest. So the copy carries, far off the board, one small piece of copper per rule that breaks
it. If any of them goes unreported, or KiCad hit its cap on reported violations, the check raises
``FabCheckUnavailable``: it did not run, and nothing may be called passed.

Three things are measured here instead: poured copper to the board edge and to other pours, which
KiCad 9 leaves out, and holes to inner-layer pours, on which it can take minutes. Limits KiCad has no
test for at all (pad sizes, slots, rings of non-plated holes) are measured in ``fab_geometry.py``.

Passing means "passes the published rules" that are listed as checked, and no more. The fab's own
online check stays the last gate.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path

from shapely import STRtree
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import nearest_points

from . import fab_geometry, kicad_run, sexpr
from .board import FORMAT_V9, _pts, _rot, _uuid, _valid_polys, arc_points
from .drc import DrcUnavailable, kicad_cli, report_cap
from .sexpr import child, children, value, xy

DATA_DIR = Path(__file__).parent / "fab"
KINDS = ("hard", "cost", "recommended", "unclear")
NOTE_KINDS = KINDS[1:]
GEOM_TOL = 0.005  # mm: KiCad's own error when it pours along a curve (its default max_error)
DRC_TOL = 0.0006  # mm: KiCad forgives 0.0005
LAST_GATE = "The fab's own online check is still the last step before you order."

# our constraint -> (KiCad rule constraint, violation types it raises, Board Setup key)
CONSTRAINTS = {
    "track_width": ("track_width", ("track_width",), "min_track_width"),
    "clearance": ("clearance", ("clearance", "shorting_items", "tracks_crossing"), "min_clearance"),
    "via_diameter": ("via_diameter", ("via_diameter",), "min_via_diameter"),
    "hole_size": ("hole_size", ("drill_out_of_range",), "min_through_hole_diameter"),
    "annular_width": ("annular_width", ("annular_width",), "min_via_annular_width"),
    "hole_to_hole": ("hole_to_hole", ("hole_to_hole", "holes_co_located"), "min_hole_to_hole"),
    "hole_clearance": ("hole_clearance", ("hole_clearance",), "min_hole_clearance"),
    "edge_clearance": ("edge_clearance", ("copper_edge_clearance",), "min_copper_edge_clearance"),
    "mask_web": (None, ("solder_mask_bridge",), None),  # a board setting, not a rule
    # no KiCad check: measured in fab_geometry.py
    "pad_size": (None, (), None), "slot_length": (None, (), None), "slot_spacing": (None, (), None), "npth_ring": (None, (), None),
    "hdi_hole": (None, (), None),
}
# severity names that share one check: KiCad 9 reports close holes as hole_to_hole but reads this one's severity
SEVERITY_ALIASES = {"hole_to_hole": "hole_near_hole"}

# every check KiCad 9 knows: all but the ones a pass needs are switched off
_ALL_TYPES = """annular_width assertion_failure clearance connection_width copper_edge_clearance copper_sliver courtyards_overlap
creepage diff_pair_gap_out_of_range diff_pair_uncoupled_length_too_long drill_out_of_range duplicate_footprints extra_footprint
footprint footprint_filters_mismatch footprint_symbol_mismatch footprint_type_mismatch hole_clearance hole_near_hole hole_to_hole
holes_co_located invalid_outline isolated_copper item_on_disabled_layer items_not_allowed length_out_of_range
lib_footprint_issues lib_footprint_mismatch malformed_courtyard microvia_drill_out_of_range mirrored_text_on_front_layer
missing_courtyard missing_footprint net_conflict nonmirrored_text_on_back_layer npth_inside_courtyard padstack
pth_inside_courtyard shorting_items silk_edge_clearance silk_over_copper silk_overlap skew_out_of_range solder_mask_bridge
starved_thermal text_height text_on_edge_cuts text_thickness through_hole_pad_without_hole too_many_vias track_angle
track_dangling track_segment_length track_width tracks_crossing unconnected_items unresolved_variable via_dangling via_diameter
zones_intersect""".split()


class FabCheckUnavailable(DrcUnavailable):
    """The fab check did not run, so nothing may be shown as passing the fab's rules."""


# ---- builds ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Limit:
    id: str
    kind: str  # hard | cost | recommended | unclear
    title: str
    value: float  # mm, always a minimum
    constraint: str
    when: str | None
    layer: str | None  # None | "inner" | "outer"
    probe: str  # the test copper that must break this limit; "" where KiCad has no check
    row: str  # the row on the fab's page
    note: str
    source: str
    read_on: str
    pours: str | None = None  # "via" | "pad": holes measured here against pours; the KiCad rule leaves pours out
    unit: str = "mm"

    @property
    def by_kicad(self) -> bool:
        return bool(CONSTRAINTS[self.constraint][1])

    @property
    def rule(self) -> str:
        return f"emcfab_{self.id}"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Build:
    id: str
    fab: str
    name: str
    layers: int
    copper_oz: float
    source: str
    read_on: str
    limits: tuple[Limit, ...]
    not_checked: tuple[dict, ...]
    unknown: tuple[dict, ...]

    def of(self, *kinds: str) -> list[Limit]:
        return [x for x in self.limits if x.kind in kinds]

    def promise(self) -> str:
        return f"passes {self.fab}'s published rules that we check ({self.name}, read {self.read_on})"


def parse_builds(data: dict) -> list[Build]:
    """Builds from one fab file. ``extends`` starts from another build of the same file and
    replaces the limits, by id, that the new one lists (a limit with ``"value": null`` is dropped). The
    unchecked and unknown points go the same way, by title (``"why": null`` drops one)."""
    raw = {b["id"]: b for b in data["builds"]}
    out = []
    for b in data["builds"]:
        chain, at = [b], b
        while at.get("extends"):
            at = raw[at["extends"]]
            if at in chain:
                raise ValueError(f"build {b['id']} extends itself")
            chain.insert(0, at)
        merged: dict = {}
        limits: dict[str, dict] = {}
        told: dict[str, dict[str, dict]] = {"not_checked": {}, "unknown": {}}
        for part in chain:
            merged.update({k: v for k, v in part.items() if k != "limits"})
            for k, by_title in told.items():
                by_title.update({x["title"]: x for x in part.get(k, [])})
            for x in part.get("limits", []):
                limits[x["id"]] = {**limits.get(x["id"], {}), **x}
        made = []
        for x in limits.values():
            if x["value"] is None:
                continue
            if x["kind"] not in KINDS or x["constraint"] not in CONSTRAINTS or (x.get("probe") not in _PROBES if CONSTRAINTS[x["constraint"]][1] else x["id"] not in _OWN):
                raise ValueError(f"build {b['id']}: limit {x['id']} has an unknown kind, constraint or probe")
            made.append(Limit(
                id=x["id"], kind=x["kind"], title=x["title"], value=float(x["value"]), constraint=x["constraint"],
                when=x.get("when"), layer=x.get("layer"), probe=x.get("probe", ""), row=x["row"], note=x.get("note", ""), pours=x.get("pours"),
                unit=x.get("unit", "mm"),
                source=x.get("source") or merged.get("source") or data["source"],
                read_on=x.get("read_on") or merged.get("read_on") or data["read_on"]))
        out.append(Build(
            id=b["id"], fab=data["fab"], name=merged["name"], layers=int(merged["layers"]), copper_oz=float(merged["copper_oz"]),
            source=merged.get("source") or data["source"], read_on=merged.get("read_on") or data["read_on"], limits=tuple(made),
            **{k: tuple(x for x in by_title.values() if x["why"] is not None) for k, by_title in told.items()}))
    return out


@lru_cache(maxsize=1)  # read once: a running server must not meet a data file newer than its code
def _builds() -> dict[str, Build]:
    return {b.id: b for p in sorted(DATA_DIR.glob("*.json")) for b in parse_builds(json.loads(p.read_text()))}


def list_builds(layers: int | None = None) -> list[dict]:
    """The builds the user can pick, optionally only those for a board with this many copper layers."""
    return [{"id": b.id, "fab": b.fab, "name": b.name, "layers": b.layers, "copper_oz": b.copper_oz, "source": b.source, "read_on": b.read_on}
            for b in _builds().values() if layers is None or b.layers == layers]


def get_build(build: str | Build) -> Build:
    if isinstance(build, Build):
        return build
    try:
        b = _builds().get(build)
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise FabCheckUnavailable(f"The fab check could not run: the fab's limits could not be read ({e}).")
    if b is None:
        raise FabCheckUnavailable(f"The fab check could not run: there is no fab build called {build!r}.")
    return b


# ---- effective limits ----------------------------------------------------------------------


def _project(board_path: Path) -> tuple[dict, dict]:
    """The project's Board Setup minimums and severities ({} when there is no readable .kicad_pro)."""
    try:
        ds = json.loads(Path(board_path).with_suffix(".kicad_pro").read_text())["board"]["design_settings"]
        return dict(ds.get("rules") or {}), dict(ds.get("rule_severities") or {})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}, {}


def _custom_rules(board_path: Path) -> dict[str, list[str]] | None:
    """Constraint -> names of the project's own custom rules on it. None if the file can't be read."""
    p = Path(board_path).with_suffix(".kicad_dru")
    if not p.exists():
        return {}
    try:
        text = "\n".join(ln for ln in p.read_text().splitlines() if not ln.lstrip().startswith("#"))
        out: dict[str, list[str]] = {}
        for r in children(sexpr.parse("(dru " + text + "\n)"), "rule"):
            for c in children(r, "constraint"):
                out.setdefault(str(c[1]), []).append(str(r[1]))
        return out
    except (OSError, ValueError, IndexError):
        return None


def effective_limits(board_path: str | Path, build: str | Build) -> list[dict]:
    """Per hard limit: the fab's value, the project's Board Setup value, the stricter, and why.

    The project's custom rules are listed, not evaluated: KiCad applies them in the project's own
    run, and they may ask for more in places."""
    b = get_build(build)
    rules, sev = _project(Path(board_path))
    custom = _custom_rules(Path(board_path))
    out = []
    for x in b.of("hard"):
        kc, types, key = CONSTRAINTS[x.constraint]
        # the Board Setup ring and diameter minimums: KiCad applies the ring to pads and vias alike
        raw = rules.get(key) if key else None
        proj = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
        off = bool(types) and sev.get(types[0]) == "ignore"
        if proj is None:
            who, eff, why = "fab", x.value, f"{b.fab} publishes {x.value:g} mm; the project sets no value."
        elif off:
            who, eff, why = "fab", x.value, f"{b.fab} publishes {x.value:g} mm; the project asks for {proj:g} mm but has this check switched off."
        elif proj > x.value + 1e-9:
            who, eff, why = "project", proj, f"The project asks for {proj:g} mm, more than {b.fab}'s {x.value:g} mm."
        elif proj < x.value - 1e-9:
            who, eff, why = "fab", x.value, f"{b.fab} publishes {x.value:g} mm, more than the project's {proj:g} mm."
        else:
            who, eff, why = "both", x.value, f"The project and {b.fab} both ask for {x.value:g} mm."
        names = (custom or {}).get(kc or "", [])
        if names:
            why += f" The project's custom rules ({', '.join(names[:4])}{', …' if len(names) > 4 else ''}) also apply and may differ in places."
        elif custom is None:
            why += " The project's custom rules file could not be read."
        out.append({"id": x.id, "title": x.title, "constraint": x.constraint, "fab": x.value, "project": proj, "effective": eff, "from": who,
                    "reason": why, "custom_rules": names, "note": x.note, "row": x.row, "source": x.source, "read_on": x.read_on})
    return out


def placement_rules(project_rules: dict, build: str | Build) -> dict:
    """The project's Board Setup ``rules`` raised to the fab's hard limits for a new through via,
    so that planned vias start out legal. Never lowers a value."""
    need: dict[str, float] = {}
    for x in get_build(build).of("hard"):
        key = CONSTRAINTS[x.constraint][2]
        other_pads_only = x.id in ("pad_hole_to_hole", "smd_pad_pad") or (x.constraint in ("hole_size", "annular_width") and "A.Type == 'Via'" not in (x.when or ""))
        if key and not other_pads_only:
            need[key] = max(need.get(key, 0.0), x.value)
    out = dict(project_rules)
    for k, v in need.items():
        have = out.get(k)
        out[k] = max(float(have), v) if isinstance(have, (int, float)) else v
    return out


# ---- the temporary fab project -------------------------------------------------------------


def rules_text(limits: list[Limit]) -> str:
    """The .kicad_dru: loosest first, so the last matching rule is always the strictest."""
    out = ["(version 1)"]
    for x in sorted(limits, key=lambda x: x.value):
        kc = CONSTRAINTS[x.constraint][0]
        if kc is None:
            continue
        out.append(f'(rule "{x.rule}"' + (f"\n\t(layer {x.layer})" if x.layer else "") + f"\n\t(constraint {kc} (min {x.value:g}mm))"
                   + (f'\n\t(condition "{x.when}")' if x.when else "") + ")")
    return "\n".join(out) + "\n"


def _project_text(limits: list[Limit]) -> str:
    on = {t for x in limits for t in CONSTRAINTS[x.constraint][1]}
    on |= {SEVERITY_ALIASES[t] for t in on if t in SEVERITY_ALIASES}
    zero = {k: 0.0 for _, _, k in CONSTRAINTS.values() if k}
    return json.dumps({
        "board": {"design_settings": {
            "rules": {**zero, "min_microvia_diameter": 0.0, "min_microvia_drill": 0.0},
            "rule_severities": {t: ("error" if t in on else "ignore") for t in _ALL_TYPES}}},
        "meta": {"version": 3},
        "net_settings": {"classes": [{"name": "Default", "clearance": 0.0, "track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3, "priority": 2147483647}],
                         "meta": {"version": 4}},
    })


class _Coupon:
    """Copper that breaks each rule on purpose, placed clear of the board."""

    def __init__(self, x: float, y: float, inner: str, numbers: tuple[int, int] | None):
        self.x, self.y, self.inner, self.numbers = x, y, inner, numbers
        self.out: list[str] = []
        self.ids: dict[str, str] = {}  # uuid -> probe name
        self.probe = ""
        if numbers:
            self.out += [f'(net {numbers[k]} "{self._name(k)}")' for k in (0, 1)]

    @staticmethod
    def _name(k: int) -> str:
        return f"__emcfab_{'ab'[k]}"

    def _net(self, k: int, pad: bool = False) -> str:
        if self.numbers is None:
            return f'(net "{self._name(k)}")'
        return f'(net {self.numbers[k]} "{self._name(k)}")' if pad else f"(net {self.numbers[k]})"

    def _id(self) -> str:
        u = str(uuid.uuid4())
        self.ids[u] = self.probe
        return f'(uuid "{u}")'

    def track(self, dx, dy, w=0.3, k=0, layer="F.Cu", length=1.0):
        x, y = self.x + dx, self.y + dy
        self.out.append(f'(segment (start {x:.4f} {y - length / 2:.4f}) (end {x:.4f} {y + length / 2:.4f}) (width {w:.4f}) (layer "{layer}") {self._net(k)} {self._id()})')

    def via(self, dx, size, drill, k=0):
        self.out.append(f'(via (at {self.x + dx:.4f} {self.y:.4f}) (size {size:.4f}) (drill {drill:.4f}) (layers "F.Cu" "B.Cu") {self._net(k)} {self._id()})')

    def pad(self, dx, kind, size, drill="", k=0, margin=0.0):
        layers = '"F.Cu" "F.Mask"' if kind == "smd" else '"*.Cu" "*.Mask"'
        shape = "rect" if kind == "smd" else "oval" if "oval" in drill else "circle"
        net = "" if kind == "np_thru_hole" else self._net(k, pad=True)
        self.out.append(f'(footprint "emcfab:probe" (layer "F.Cu") {self._id()} (at {self.x + dx:.4f} {self.y:.4f}) (attr exclude_from_pos_files exclude_from_bom)'
                        f' (pad "{k + 1}" {kind} {shape} (at 0 0) (size {size[0]:.4f} {size[1]:.4f}) {f"(drill {drill})" if drill else ""} (layers {layers}) {net}'
                        f' (solder_mask_margin {margin:.4f}) {self._id()}))')

    def edge(self, dx):
        x = self.x + dx
        self.out.append(f'(gr_line (start {x:.4f} {self.y - 1:.4f}) (end {x:.4f} {self.y + 1:.4f}) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") {self._id()})')


# each probe breaks its limit v (mm) by a clear margin and leaves the rest of the limits alone where it can
_PROBES = {
    "track": lambda c, v: c.track(0, 0, v * 0.6),
    "track_track": lambda c, v: (c.track(0, 0), c.track(0.3 + v * 0.6, 0, k=1)),
    "track_inner": lambda c, v: c.track(0, 0, v * 0.8, layer=c.inner),
    "track_track_inner": lambda c, v: (c.track(0, 0, layer=c.inner), c.track(0.3 + v * 0.8, 0, k=1, layer=c.inner)),
    "pad_track": lambda c, v: (c.pad(0, "smd", (1, 1)), c.track(0.65 + v * 0.95, 0, k=1)),
    "smd_smd": lambda c, v: (c.pad(0, "smd", (1, 1)), c.pad(1 + v * 0.95, "smd", (1, 1), k=1)),
    "via_small": lambda c, v: c.via(0, v * 0.8, min(v * 0.8, 0.25) * 0.5),
    "via_ring": lambda c, v: c.via(0, 0.6 + v * 1.2, 0.6),
    "pad_ring": lambda c, v: c.pad(0, "thru_hole", (1 + v * 1.2, 1 + v * 1.2), "1.0"),
    "pth_hole": lambda c, v: c.pad(0, "thru_hole", (2, 2), f"{v * 0.8:.4f}"),
    "npth_hole": lambda c, v: c.pad(0, "np_thru_hole", (v * 0.8, v * 0.8), f"{v * 0.8:.4f}"),
    "plated_slot": lambda c, v: c.pad(0, "thru_hole", (1.5, 2.5), f"oval {v * 0.8:.4f} 1.5"),
    "npth_slot": lambda c, v: c.pad(0, "np_thru_hole", (v * 0.8, v * 3), f"oval {v * 0.8:.4f} {v * 3:.4f}"),
    "via_via": lambda c, v: (c.via(0, 0.6, 0.3), c.via(0.3 + v * 0.6, 0.6, 0.3)),
    "pad_pad": lambda c, v: (c.pad(0, "thru_hole", (1.4, 1.4), "1.0"), c.pad(1 + v * 0.8, "thru_hole", (1.4, 1.4), "1.0")),
    "via_pad": lambda c, v: (c.pad(0, "thru_hole", (1.4, 1.4), "1.0"), c.via(0.65 + v * 0.8, 0.6, 0.3)),
    "via_hole_track": lambda c, v: (c.via(0, 0.7, 0.6), c.track(0.45 + v * 0.8, 0, k=1)),
    "via_hole_inner": lambda c, v: (c.via(0, 0.7, 0.6), c.track(0.45 + v * 0.8, 0, k=1, layer=c.inner)),
    "npth_track": lambda c, v: (c.pad(0, "np_thru_hole", (2, 2), "2.0"), c.track(1.15 + v * 0.8, 0, k=1)),
    "pth_track": lambda c, v: (c.pad(0, "thru_hole", (1.2, 1.2), "1.0"), c.track(0.65 + v * 0.8, 0, k=1)),
    "pth_inner": lambda c, v: (c.pad(0, "thru_hole", (1.2, 1.2), "1.0"), c.track(0.65 + v * 0.95, 0, k=1, layer=c.inner)),
    "edge": lambda c, v: (c.edge(0), c.track(0.15 + v * 0.8, 0)),
    "mask_web": lambda c, v: (c.pad(0, "smd", (1, 1), margin=0.05), c.pad(1.1 + v * 0.6, "smd", (1, 1), k=1, margin=0.05)),
}

_OWN = {i for _, ids, _ in fab_geometry.CHECKS for i in ids}  # the limits fab_geometry.py measures

VIA_OWN = {"via_diameter", "hole_size", "annular_width"}  # limits on a via by itself
_HDI = re.compile(r"\(via\s+(blind|buried|micro)\b")

_LAYER = re.compile(r'\(\d+\s+"?((?:F|B|In\d+)\.Cu)"?\s+(?:signal|power|mixed|jumper|user)\b')
_COORD = re.compile(r"\((?:at|start|mid|end|center|xy)\s+(-?[\d.]+)\s+(-?[\d.]+)")
_LOCAL_CLEARANCE = re.compile(r"\(clearance\s+-?[\d.]+\s*\)")
_MASK_WEB = re.compile(r"\(solder_mask_min_width\s+[\d.]+\s*\)")


def copper_layers(text: str) -> list[str]:
    m = re.search(r"\(layers\s*\(", text)
    return list(dict.fromkeys(_LAYER.findall(text[m.start():m.start() + 8000]))) if m else []


def _fab_board(text: str, limits: list[Limit]) -> tuple[str, _Coupon]:
    """The board with its local clearances removed and the test copper added."""
    text = text.rstrip()
    if not text.endswith(")"):
        raise FabCheckUnavailable("The fab check could not run: the board file is not complete.")
    text = _LOCAL_CLEARANCE.sub("", text)
    web = next((x.value for x in limits if x.constraint == "mask_web"), None)
    if web is not None:
        text, n = _MASK_WEB.subn(f"(solder_mask_min_width {web:g})", text)
        if not n:
            text, n = re.subn(r"\(setup\b", f"(setup (solder_mask_min_width {web:g})", text, count=1)
        if not n:
            text = text[:-1] + f"(setup (solder_mask_min_width {web:g})))"
    far = max((abs(float(v)) for m in _COORD.finditer(text) for v in m.groups()), default=0.0)
    if far > 1500:  # KiCad's own limit is about 2100 mm
        raise FabCheckUnavailable("The fab check could not run: the board is drawn too far from the origin to add the test copper.")
    # KiCad 9 numbers its nets in a table; KiCad 10 names them in place
    nums = [int(n) for n in re.findall(r'\(net (\d+) "', text)]
    layers = copper_layers(text)
    inner = next((n for n in layers if n.startswith("In")), "B.Cu")
    # the farthest coordinate, doubled: footprint-local coordinates add to the footprint's own
    c = _Coupon(min(2 * far, 1500) + 50, 0, inner, (max(nums) + 1, max(nums) + 2) if nums else None)
    for i, x in enumerate(x for x in limits if x.by_kicad):
        c.probe, c.y = x.id, 6.0 * i
        _PROBES[x.probe](c, x.value)
    return text[:-1] + "\n" + "\n".join(c.out) + "\n)\n", c


def write_fab_project(folder: str | Path, name: str, text: str, limits: list[Limit]) -> tuple[Path, _Coupon]:
    """Write the board copy, its project and its rules into a temporary folder. Refuses to
    write beside anything already there, so it can never touch a user's project."""
    folder = Path(folder)
    pcb = folder / (Path(name).stem + ".kicad_pcb")
    body, coupon = _fab_board(text, limits)
    for p, t in ((pcb, body), (pcb.with_suffix(".kicad_pro"), _project_text(limits)), (pcb.with_suffix(".kicad_dru"), rules_text(limits))):
        with open(p, "x") as f:
            f.write(t)
    return pcb, coupon


# ---- running it ------------------------------------------------------------------------------


def _run_cli(pcb: Path, timeout: float | None = None) -> list[dict]:
    cli = kicad_cli()
    if not cli:
        raise FabCheckUnavailable("The fab check could not run: kicad-cli was not found; set KICAD_CLI to its path.")
    out = pcb.with_suffix(".fab.json")
    try:
        proc = kicad_run.run([cli, "pcb", "drc", "--format", "json", "--units", "mm", "--severity-all", "--all-track-errors", "-o", str(out), str(pcb)],
                             timeout or kicad_run.limit(pcb.read_text()))
        if proc.returncode or not out.exists():  # a crash may leave a report behind: it does not count
            said = (proc.stderr or proc.stdout).strip()[:200] or f"it ended with code {proc.returncode}"
            raise FabCheckUnavailable(f"The fab check could not run: KiCad failed ({said}).")
        return json.loads(out.read_text())["violations"]
    except (kicad_run.Stopped, kicad_run.TooLong) as e:
        raise FabCheckUnavailable(f"The fab check could not run: {e}.") from e
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise FabCheckUnavailable(f"The fab check could not run: KiCad's report could not be read ({type(e).__name__}).")


_ACTUAL = re.compile(r"actual:? (-?[\d.]+) ?mm")
_MAXIMUM = re.compile(r"\bmax(?:imum)?\b[^;]*; actual")
_ASKED = re.compile(r"(?:min|clearance)\b[a-z ]*? ([\d.]+) mm; actual")
_RULE = re.compile(r"rule '(emcfab_\w+)'")


def _match(v: dict, limits: list[Limit]) -> Limit | None:
    """The limit a violation is about. KiCad 9 names the rule for most checks; for hole size, track
    width and via diameter it says "board setup constraints" but prints the rule's value (the copy's
    own Board Setup asks for nothing), so those go by type and value."""
    text = v.get("description", "")
    m = _RULE.search(text)
    if m:
        return next((x for x in limits if x.rule == m.group(1)), None)
    mine = [x for x in limits if v.get("type") in CONSTRAINTS[x.constraint][1]]
    asked = _ASKED.search(text)
    if asked:
        mine = [x for x in mine if abs(x.value - float(asked.group(1))) < DRC_TOL]
        # a slot and a non-plated hole can have the same limit: the pad's own kind tells them apart
        bare = any(i.get("description", "").startswith("NPTH") for i in v.get("items", []))
        return next((x for x in mine if ("NPTH" in (x.when or "")) == bare), mine[0] if mine else None)
    # nothing asked (a short, co-located holes, the mask): the constraint's general limit
    return min(mine, key=lambda x: (bool(x.when), x.value), default=None)


def _item(x: Limit, b: Build, items: list[dict], actual: float | None, kicad_type: str, text: str = "") -> dict:
    here = f", here {actual:.3f} mm" if actual is not None else ""
    text = text or {
        "hard": f"{x.title} is under {b.fab}'s published {x.value:g} mm{here}",
        "cost": f"{x.title}: may cost extra at {b.fab}",
        "recommended": f"{x.title} is under the {x.value:g} mm {b.fab} recommends{here}",
        "unclear": f"{x.title} is under {x.value:g} mm{here}; {b.fab}'s page does not say which limit applies",
    }[x.kind]
    return {"type": f"fab_{x.id}", "severity": "error" if x.kind == "hard" else "warning", "description": text, "items": items,
            "fab": {"build": b.id, "limit": x.id, "constraint": x.constraint, "kind": x.kind, "required": x.value, "unit": x.unit, "actual": actual, "kicad_type": kicad_type, "source": x.source, "read_on": x.read_on}}


def _net(node: list) -> str:
    n = child(node, "net")
    return str(n[1]) if n and len(n) > 1 else ""


def _hole_nodes(root: list) -> tuple[dict, dict]:
    """(pad uuid -> (hole as a line, its radius, net, plated) or None without a hole; via uuid -> (centre, size, hole, net))."""
    pads: dict[str, tuple | None] = {}
    for f in children(root, "footprint"):
        fa = child(f, "at")
        fx, fy, fr = float(fa[1]), float(fa[2]), float(fa[3]) if len(fa) > 3 else 0.0
        for p in children(f, "pad"):
            dn, at = child(p, "drill"), child(p, "at")
            nums = [float(v) for v in (dn[1:] if dn else []) if not isinstance(v, list) and v != "oval"]
            hole = None
            if nums:
                w, h = nums[0], nums[1] if len(nums) > 1 else nums[0]
                x, y = _rot(float(at[1]), float(at[2]), fr)
                half = ((w - h) / 2, 0.0) if w > h else (0.0, (h - w) / 2)
                ex, ey = _rot(*half, float(at[3]) if len(at) > 3 else 0.0)  # a pad's angle is already the board's
                hole = (LineString([(fx + x - ex, fy + y - ey), (fx + x + ex, fy + y + ey)]), min(w, h) / 2, _net(p), str(p[2]) == "thru_hole")
            pads[str(_uuid(p))] = hole
    vias = {}
    for v in children(root, "via"):
        at, size, drill = child(v, "at"), value(v, "size"), value(v, "drill")
        if at and size and drill:
            vias[str(_uuid(v))] = (Point(float(at[1]), float(at[2])), float(size), float(drill), _net(v))
    return pads, vias


def _via_near_pad(x: Limit, uu: list[str], actual: float | None, limits: list[Limit], holes: tuple[dict, dict]) -> tuple[Limit | None, float | None]:
    """A via beside a plated pad on an inner layer has two gaps with different limits, pad hole to
    via copper and via hole to pad copper, and KiCad tests both against the larger limit."""
    pads, vias = holes
    via, hole = next((vias[u] for u in uu if u in vias), None), next((pads[u] for u in uu if pads.get(u)), None)
    if not via or not hole:
        return x, actual
    gap = hole[0].distance(via[0]) - hole[1] - via[1] / 2
    if gap < x.value - DRC_TOL:
        return x, round(max(gap, 0.0), 4)
    y = next((y for y in limits if y.id == "via_hole_inner"), None)
    if y is None or actual is None:
        return x, actual
    return (y if actual < y.value - DRC_TOL else None), actual


def _pass(text: str, b: Build, limits: list[Limit], holes: tuple[dict, dict], timeout: float | None = None) -> tuple[list[dict], set[str]]:
    """One DRC with these limits. Returns (violations, constraints whose report KiCad cut short)."""
    limits = [x for x in limits if x.by_kicad]
    if not limits:
        return [], set()
    with kicad_run.folder("emc-fab-") as d:
        pcb, coupon = write_fab_project(d, "board", text, limits)
        with kicad_run.label(f"{b.fab}'s " + ("limits" if any(x.kind == "hard" for x in limits) else "cost notes and recommendations")):
            raw = _run_cli(pcb, timeout)
    fired: set[str] = set()
    out = []
    hdi = {str(_uuid(v)) for v in children(sexpr.parse(text), "via") if fab_geometry.via_kind(v)} if _HDI.search(text) else set()
    for v in raw:
        uu = [i.get("uuid", "") for i in v.get("items", [])]
        x = _match(v, limits)
        if x and x.constraint in VIA_OWN and any(u in hdi for u in uu):
            continue  # the page's via sizes are for through vias: see fab_geometry.hdi_holes
        if any(u in coupon.ids for u in uu):
            if x:
                fired.add(x.id)
            continue
        if x is None or v.get("excluded"):
            continue
        if x.constraint == "mask_web" and not (len(uu) == 2 and all(u in holes[0] for u in uu)):
            continue  # a track or pour under a mask opening: the project's own DRC reports that
        m = _ACTUAL.search(v.get("description", ""))
        actual = float(m.group(1)) if m else None
        if x.id == "pth_inner":
            x, actual = _via_near_pad(x, uu, actual, limits, holes)
            if x is None:
                continue
        out.append(_item(x, b, v.get("items", []), actual, v.get("type", "")))
    seen: dict[tuple, dict] = {}  # KiCad repeats a pair of items for each layer they share
    for v in out:
        k = (v["type"], _uuids(v))
        if k not in seen or _actual(v) < _actual(seen[k]):
            seen[k] = v
    out = list(seen.values())
    counts = Counter(v.get("type") for v in raw)
    cut = {k for k, (_, types, _) in CONSTRAINTS.items() if any(counts[t] >= report_cap(t) for t in types)}
    silent = [x for x in limits if x.id not in fired and x.constraint not in cut]
    if silent:
        raise FabCheckUnavailable("The fab check could not run: KiCad did not apply "
                                  + (f"the rule for {silent[0].title.lower()}" if len(silent) == 1 else f"{len(silent)} of the {len(limits)} fab rules")
                                  + ", so nothing is marked as passing.")
    return out, cut


# ---- poured copper, which KiCad 9 does not compare with the edge ------------------------------


def _edge_shapes(root: list) -> list[tuple[str, LineString]]:
    """(uuid, line) for everything on Edge.Cuts, with curves drawn finely."""
    out = []

    def add(node, prefix, tf):
        for c in node:
            if not (isinstance(c, list) and c and str(c[0]).startswith(prefix)) or value(c, "layer") != "Edge.Cuts":
                continue
            kind = str(c[0])[3:]
            if kind in ("text", "text_box"):
                continue  # a note: KiCad takes no text into the outline, and measures nothing to it
            s, e, m, ctr = (xy(child(c, k)) if child(c, k) else None for k in ("start", "end", "mid", "center"))
            if kind == "line":
                pts = [s, e]
            elif kind == "rect":
                pts = [s, (e[0], s[1]), e, (s[0], e[1]), s]
            elif kind == "arc" and m:
                pts = arc_points(s, m, e, seg=0.05)
            elif kind == "circle":
                far = (2 * ctr[0] - e[0], 2 * ctr[1] - e[1])
                q = (ctr[0] - (e[1] - ctr[1]), ctr[1] + (e[0] - ctr[0]))
                r = (2 * ctr[0] - q[0], 2 * ctr[1] - q[1])
                pts = arc_points(e, q, far, seg=0.05) + arc_points(far, r, e, seg=0.05)[1:]
            elif kind == "poly":
                pts = _pts(child(c, "pts"))
                pts = pts + pts[:1]
            elif kind == "curve":
                p = _pts(child(c, "pts"))
                pts = [tuple(sum(w * q[k] for w, q in zip(((1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t**3), p)) for k in (0, 1))
                       for t in (i / 100 for i in range(101))] if len(p) == 4 else p
            else:
                raise FabCheckUnavailable("The fab check could not run: part of the board outline could not be read.")
            if len(pts) > 1:
                out.append((str(_uuid(c)), LineString([tf(p) for p in pts])))

    add(root, "gr_", lambda p: p)
    for f in children(root, "footprint"):
        at = child(f, "at")
        x, y, a = float(at[1]), float(at[2]), float(at[3]) if len(at) > 3 else 0.0
        add(f, "fp_", lambda p, x=x, y=y, a=a: (x + _rot(p[0], p[1], a)[0], y + _rot(p[0], p[1], a)[1]))
    return out


def _fills(root: list) -> tuple[dict[str, list], int]:
    """(layer -> [(net, zone uuid, polygon)] of the poured copper as it will be made, zones without any)."""
    fills: dict[str, list] = {}
    unfilled = 0
    version = str(value(root, "version", ""))
    by_pen = version.isdigit() and int(version) <= FORMAT_V9
    for z in children(root, "zone"):
        if child(z, "keepout") is not None:
            continue
        got = list(children(z, "filled_polygon"))
        unfilled += not got
        # old files draw a pour's outline with a pen as wide as its minimum width; KiCad 9 says "no" when it doesn't
        pen = float(value(z, "min_thickness", 0) or 0) / 2 if by_pen and value(z, "filled_areas_thickness") != "no" else 0.0
        for f in got:
            pts = _pts(child(f, "pts"))
            if len(pts) >= 3:
                shape = Polygon(pts)
                for p in _valid_polys(shape.buffer(pen) if pen and shape.is_valid else shape):
                    fills.setdefault(str(value(f, "layer", "")), []).append((_net(z), str(_uuid(z)), p))
    return fills, unfilled


def _near_edge(polys: list, edges: list, tree: STRtree, limit: float):
    """(zone uuid, edge uuid, distance, where) for each pour closer to the outline than ``limit``."""
    for _, u, p in polys:
        for i in tree.query(p, predicate="dwithin", distance=limit):
            d = p.distance(edges[i][1])
            if d < limit - GEOM_TOL:
                at = nearest_points(p, edges[i][1])[0]
                yield u, edges[i][0], round(d, 4), {"x": round(at.x, 4), "y": round(at.y, 4)}


def pours_at_edge(board_path: Path, text: str, root: list | None = None) -> list[dict]:
    """The project's own copper-to-edge rule for poured copper, which KiCad 9 leaves out, shaped like
    KiCad's violations. Limits that depend on a rule's condition are held against every pour."""
    from .project_rules import edge_limits

    try:
        root = root or sexpr.parse(text)
        fills, _ = _fills(root)
        edges = _edge_shapes(root)
    except FabCheckUnavailable:
        raise DrcUnavailable("the check against the project's rules could not run: part of the board outline could not be read, so pours near the edge "
                             "were not checked. Nothing is marked as passed.")
    except Exception as e:
        raise DrcUnavailable(f"the check against the project's rules could not run: the board could not be read ({type(e).__name__}: {e}). Nothing is marked as passed.")
    if not edges or not fills:
        return []
    tree, out = STRtree([g for _, g in edges]), []
    for layer, polys in fills.items():
        for limit, severity, who in edge_limits(Path(board_path), layer):
            for zone, edge, d, pos in _near_edge(polys, edges, tree, limit):
                out.append({"type": "copper_edge_clearance", "severity": severity,
                            "description": f"Board edge clearance violation: pour on {layer} ({who} clearance {limit:.4f} mm; actual {d:.4f} mm)",
                            "items": [{"uuid": zone, "description": f"Pour on {layer}", "pos": pos}, {"uuid": edge, "description": "Board edge", "pos": pos}]})
    return out


def _pour_items(b: Build, holes: tuple[dict, dict], poured: tuple[dict[str, list], int], edges: list) -> tuple[list[dict], list[dict]]:
    """(violations of poured copper against the edge, holes and other pours, things that could not be checked).
    ``poured`` and ``edges``: what ``_fills`` and ``_edge_shapes`` read."""
    hard = {x.constraint: x for x in sorted(b.of("hard"), key=lambda x: (bool(x.when), x.value), reverse=True)}
    edge_x = hard.get("edge_clearance")
    gaps = [x for x in b.of("hard") if x.constraint == "clearance" and not x.when]
    fills, unfilled = poured
    out, skipped = [], []
    if unfilled:
        skipped.append({"title": "Pours that are not filled", "value": f"{unfilled} zone{'s' if unfilled != 1 else ''}",
                        "why": "There is no poured copper in the file to check. Refill the zones in KiCad (B) and save. Zones KiCad leaves empty also count here."})
    if not edges:
        skipped.append({"title": "Copper to the board edge", "value": f"{edge_x.value:g} mm" if edge_x else "", "why": "The board has no outline."})
    tree = STRtree([g for _, g in edges]) if edges else None

    pads, vias = holes
    drilled = []  # (limit, tree, [(net, uuid, line or centre, radius, description)])
    for x in b.of("hard"):
        if x.pours:
            hs = ([(v[3], u, v[0], v[2] / 2, "Via hole") for u, v in vias.items()] if x.pours == "via"
                  else [(h[2], u, h[0], h[1], "Plated pad hole") for u, h in pads.items() if h and h[3]])
            drilled.append((x, STRtree([h[2].buffer(h[3], quad_segs=16) for h in hs]), hs))

    def found(x, a, z, other, desc, other_uuid, layer, r=0.0):
        d = max(z.distance(other) - r, 0.0)
        if d < x.value - GEOM_TOL:
            p = nearest_points(z, other)[0]
            pos = {"x": round(p.x, 4), "y": round(p.y, 4)}
            out.append(_item(x, b, [{"uuid": a, "description": f"Pour on {layer}", "pos": pos}, {"uuid": other_uuid, "description": desc, "pos": pos}], round(d, 4), "pour"))

    for layer, polys in fills.items():
        if edge_x and tree is not None:
            for u, e, d, pos in _near_edge(polys, edges, tree, edge_x.value):
                out.append(_item(edge_x, b, [{"uuid": u, "description": f"Pour on {layer}", "pos": pos}, {"uuid": e, "description": "Board edge", "pos": pos}], d, "pour"))
        for x, tr, hs in drilled if layer.startswith("In") else []:
            for n, u, p in polys:
                for i in tr.query(p, predicate="dwithin", distance=x.value):
                    if hs[i][0] != n:
                        found(x, u, p, hs[i][2], hs[i][4], hs[i][1], layer, hs[i][3])
        gap_x = max((x for x in gaps if x.layer is None or (x.layer == "inner") == layer.startswith("In")), key=lambda x: x.value, default=None)
        if gap_x and len({n for n, _, _ in polys}) > 1:
            t = STRtree([p for _, _, p in polys])
            for i, (n, u, p) in enumerate(polys):
                for j in t.query(p, predicate="dwithin", distance=gap_x.value):
                    if j > i and polys[j][0] != n:
                        found(gap_x, u, p, polys[j][2], f"Pour on {layer}", polys[j][1], layer)
    return out, skipped


# ---- limits KiCad cannot test ------------------------------------------------------------------


def _own_items(copper, b: Build) -> tuple[list[dict], list[dict]]:
    """(violations of the limits measured in ``fab_geometry``, the checks that could not run). Each of the
    latter says whether it holds a hard limit. ``copper``: a ``Copper``, or the error that kept it from being read."""
    limits = {x.id: x for x in b.limits if not x.by_kicad}
    out, failed = [], []
    for title, ids, run in fab_geometry.CHECKS:
        mine = {i: limits[i].value if i in limits else 0.0 for i in ids}  # 0: this build has no such limit
        if not any(mine.values()):
            continue
        try:
            if isinstance(copper, Exception):
                raise copper
            for i, items, actual, found, asked in run(copper, mine):
                x = limits[i]
                asked = asked or f"{x.value:g} {x.unit}"
                text = {"hard": f"{found}; {b.fab}'s published limit is {asked}", "recommended": f"{found}; {b.fab} recommends {asked}"}.get(x.kind, f"{found}; {asked}")
                out.append(_item(x, b, items, round(actual, 4), "geometry", text))
        except Exception as e:
            failed.append({"title": title, "value": "", "why": f"This check could not run ({type(e).__name__}: {e}).", "hard": any(limits[i].kind == "hard" for i in ids if i in limits)})
    return out, failed


def _could_matter(copper, b: Build, fills: dict[str, list], edges: list) -> list[str] | None:
    """Up to three unchecked limits that could matter for this board, in words. None: not worked out."""
    try:
        need = {x["key"]: float(x["mm"]) for x in b.not_checked if "key" in x}
        return list(fab_geometry.could_matter(copper, edges, fills, need).values())[:3]
    except Exception:
        return None


def unchecked_line(count: int, matter: list[str] | None) -> str:
    """The closing line of "Before ordering": what was left out, never an approval."""
    rest = f"All {count} published limits that are not checked are listed below with the reason."
    if matter:
        return "Not checked, and could matter for this board: " + "; ".join(matter) + ". " + rest
    if matter is None:
        return "Which unchecked limits matter for this board could not be worked out. " + rest
    return "None of the limits we do not check stood out for this board, which is not an approval. " + rest


# ---- the check --------------------------------------------------------------------------------


def check(text: str, build: str | Build, notes: bool = True, timeout: float | None = None, allow_cut: bool = False) -> dict:
    """Check a board's text against a build. The caller's files are never touched.

    Returns ``{"build", "violations", "not_checked", "incomplete", "notes_ran", "cut"}``. ``incomplete``
    lists what this board itself kept from being checked, such as pours that are not filled. ``violations`` are shaped
    like KiCad's (hard limits are errors, the rest warnings) with a ``fab`` entry each. Raises
    ``FabCheckUnavailable`` when the hard limits could not all be checked. ``allow_cut`` accepts a
    report KiCad cut short, for counting; a proposal must not, as its own violation may be missing."""
    b = get_build(build)
    cu = copper_layers(text)
    if len(cu) != b.layers:
        raise FabCheckUnavailable(f"The fab check could not run: {b.name} is for {b.layers} copper layers and this board has {len(cu)}.")
    try:
        root = sexpr.parse(text)
        holes = _hole_nodes(root)
        poured, edges = _fills(root), _edge_shapes(root)
        pours, skipped = _pour_items(b, holes, poured, edges)
        try:
            copper = fab_geometry.Copper(root)
        except Exception as e:
            copper = e
        own, failed = _own_items(copper, b)
    except FabCheckUnavailable:
        raise
    except Exception as e:
        raise FabCheckUnavailable(f"The fab check could not run: the board could not be read ({type(e).__name__}: {e}).")
    if _HDI.search(text):
        skipped.append({"title": "Blind, buried and laser vias", "value": "", "why": "The board has some. " + (
            f"Only their hole size could be checked: {b.fab} publishes no copper ring, spacing or stacking limits for them, and makes them as HDI, a separate service."
            if any(x.constraint == "hdi_hole" for x in b.limits) else f"{b.name} covers through vias only.")})
    if any(x["hard"] for x in failed) and not allow_cut:
        raise FabCheckUnavailable(f"The fab check could not run: {next(x for x in failed if x['hard'])['title'].lower()} could not be checked, so nothing is marked as passing.")
    skipped += [{k: v for k, v in x.items() if k != "hard"} for x in failed]
    matter = _could_matter(copper, b, poured[0], edges) if allow_cut else None  # for the board's summary only
    pours += [v for v in own if v["severity"] == "error"]
    with ThreadPoolExecutor(2) as pool:
        soft = pool.submit(kicad_run.carry(_pass), text, b, b.of(*NOTE_KINDS), holes, timeout) if notes else None
        hard, cut = _pass(text, b, b.of("hard"), holes, timeout)
        extra, notes_ran = [], False
        if soft:
            try:
                extra, soft_cut = soft.result()
                notes_ran = (not soft_cut or allow_cut) and not any(not x["hard"] for x in failed)
            except FabCheckUnavailable:
                pass  # notes never block; the caller is told they are missing
    if cut and not allow_cut:
        raise FabCheckUnavailable("The fab check could not run: the board already breaks the fab's limits in so many places that KiCad stops listing them "
                                  f"({', '.join(sorted(x.title.lower() for x in b.of('hard') if x.constraint in cut and not x.when)) or 'spacing'}), so a new problem could go unseen.")
    if notes:
        extra += [v for v in own if v["severity"] != "error"]
    broken = {(v["fab"]["constraint"], _uuids(v)) for v in hard + pours}
    extra = [v for v in extra if (v["fab"]["constraint"], _uuids(v)) not in broken]
    return {"build": b.id, "name": b.name, "violations": hard + pours + extra, "not_checked": [*b.not_checked, *skipped], "incomplete": skipped, "notes_ran": notes_ran, "matter": matter,
            "cut": sorted(cut | (soft_cut if notes and notes_ran else set())), "promise": b.promise(), "last_gate": LAST_GATE}


def _uuids(v: dict) -> tuple:
    return tuple(sorted(i.get("uuid", "") for i in v.get("items", [])))


def classify(item: dict) -> str:
    """fab_error | cost_note | recommended_note | unclear_note | project_error | project_warning"""
    f = item.get("fab")
    if f:
        return "fab_error" if f["kind"] == "hard" else f"{f['kind']}_note"
    return "project_error" if item.get("severity") == "error" else "project_warning"


def new_items(items: list[dict], before: list[dict]) -> list[dict]:
    """The violations a proposal caused: absent before, or on the same items but now further off the limit."""
    had: dict[tuple, float] = {}
    for v in before:
        k = (v.get("type"), _uuids(v))
        had[k] = min(had.get(k, _margin(v)), _margin(v))
    return [v for v in items if (v.get("type"), _uuids(v)) not in had or _margin(v) < had[(v.get("type"), _uuids(v))] - DRC_TOL]


def _actual(v: dict) -> float:
    a = (v.get("fab") or {}).get("actual")
    if a is None:
        m = _ACTUAL.search(v.get("description", ""))
        a = float(m.group(1)) if m else 0.0
    return a


def _margin(v: dict) -> float:
    """Smaller is worse: the measured value, or its negative where the rule sets a maximum."""
    return -_actual(v) if _MAXIMUM.search(v.get("description", "")) else _actual(v)


# ---- the board as a whole -----------------------------------------------------------------------


def board_summary(board_path: str | Path, build: str | Build, examples: int = 5, timeout: float | None = None, result: dict | None = None) -> dict:
    """Does the board as saved meet the fab's published limits? Counts per limit, worst kind first.

    ``meets`` is True, False, or None when the check, or part of it (``incomplete``), could not run. ``at_least`` marks a count KiCad
    may have cut short. Reads the board; writes nothing beside it. ``result``: what ``check`` with
    ``allow_cut`` said, if it already ran."""
    head = {"build": build if isinstance(build, str) else build.id, "ran": False, "meets": None, "categories": [], "last_gate": LAST_GATE}
    try:
        b = get_build(build)
        r = result or check(Path(board_path).read_text(), b, notes=True, timeout=timeout, allow_cut=True)
    except FabCheckUnavailable as e:
        return {**head, "message": str(e)}
    except (OSError, UnicodeDecodeError) as e:
        return {**head, "message": f"The fab check could not run: the board could not be read ({type(e).__name__})."}
    cats = []
    for x in sorted(b.limits, key=lambda x: KINDS.index(x.kind)):
        vs = [v for v in r["violations"] if v["fab"]["limit"] == x.id]
        if not vs:
            continue
        known = [v["fab"]["actual"] for v in vs if v["fab"]["actual"] is not None]
        cats.append({"limit": x.id, "kind": x.kind, "title": x.title, "required": x.value, "unit": x.unit, "count": len(vs), "at_least": x.constraint in r["cut"],
                     "smallest": min(known) if known else None, "note": x.note, "row": x.row, "source": x.source, "read_on": x.read_on,
                     "examples": [{"description": v["description"], "items": v["items"], "actual": v["fab"]["actual"]}
                                  for v in sorted(vs, key=lambda v: (v["fab"]["actual"] is None, v["fab"]["actual"] or 0))[:examples]]})
    n = sum(c["count"] for c in cats if c["kind"] == "hard")
    more = any(c["at_least"] for c in cats if c["kind"] == "hard")
    if n:
        msg = f"{'At least ' if more else ''}{n} place{'s' if n != 1 else ''} on this board {'are' if n != 1 else 'is'} under {b.fab}'s published limits for {b.name}."
    elif r["incomplete"]:
        msg = (f"Nothing under {b.fab}'s published limits was found, but part of this board could not be checked: "
               + ", ".join(x["title"].lower() for x in r["incomplete"]) + ".")
    else:
        msg = f"Nothing under the published limits that we check for {b.name} was found."
    line = unchecked_line(len(r["not_checked"]), r.get("matter"))
    msg += " " + line
    return {**head, "build": b.id, "name": b.name, "ran": True, "meets": False if n else None if r["incomplete"] else True, "incomplete": r["incomplete"], "message": msg, "unchecked_line": line, "hard_count": n, "categories": cats, "notes_ran": r["notes_ran"],
            "not_checked": r["not_checked"], "unknown": list(b.unknown), "source": b.source, "read_on": b.read_on}
