"""The next question: which one answer would change the findings most, and when to stop asking.

Every ranking rests on guesses: net roles, which connectors carry cables, the stackup, the enclosure.
This module picks the one guess worth asking about. It

1. collects candidates (guesses behind the top findings, outputs nobody looks at, checks without input),
2. groups them: one chip's outputs, one bus, one connector or one ground doubt is one question,
3. re-runs the checks in memory for each plausible answer (``Engine.run``), without reading the board
   again and without planning fixes, inside a time limit,
4. scores: sum over the answers of likelihood x (findings entering or leaving the top five + checks
   switched on). The score only orders the questions; it is never part of what the user sees,
5. stops when no remaining answer would change the top five.

``open_questions`` is what the page should use: at most MAX_OPEN questions, best first, each with what every answer
would do to the main list. The question about the longest switching loop, and fixes that wait for an answer, are among them.

Nothing here changes the caller's ``Setup``, ``Board`` or ``Context``. ``answer`` and ``undo`` return new setups.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace

from . import analysis, checks, loops
from .barrier import joining_words
from .board import Board, not_fitted
from .findings import Context, Finding, rank
from .presets import presets_for
from .project import GROUND_PIN, RAIL_PINS, SUPPLY_PIN, Setup, apply_patch, isolation_answer, no_joint, refused_roles  # noqa: F401  isolation_answer: for callers
from .slots import refine
from .stackup import reference_layers
from .roles import _SLOW_DIGITAL, FAST_ROLES, connector_candidates, is_antenna, is_connector, is_crystal, is_ic, part_kind, part_words, short_name

TOP = 5  # "the top five": the main list, without waived findings
MAX_OPEN = 3  # questions open at one time, the one about a loop included (own choice, agreed with the owner)
WORTH = 0.5  # own choice: below one entry changed in two askings, a question is not worth your time
TOUCH_TOP = 10  # guesses behind this many findings are candidates
SHORTLIST = 8  # tried first; the others only when none of these changes the top five
TIME_LIMIT_S = 30.0
MAX_ANSWERS = 4  # beside "Not sure" and "Later"
UNSURE, LATER = "unsure", "later"


# ---- what the user sees -----------------------------------------------------------------


@dataclass
class Answer:
    id: str
    label: str
    patch: dict  # {"roles": {...}} | {"connectors": {...}} | {"stackup": {...}} | {"enclosure": ...} | {"isolation": {...}}
    likelihood: float = 0.0  # private: never shown
    changes: dict | None = None  # what it would do to the main list, see ``_changes``; None: not tried

    @property
    def plausible(self) -> bool:
        """Is it worth trying? A role that nothing on the net's pins supports is offered, but not tried."""
        return self.likelihood > 0

    def to_dict(self) -> dict:
        return {"id": self.id, "label": self.label}


@dataclass
class Question:
    kind: str  # "roles" | "ground" | "connector" | "stackup" | "enclosure" | "isolation" | "loop" | "grounds" | "load"
    subject: str  # what makes it one question: "outputs:U2", "connector:J2" ...
    text: str
    answers: list[Answer]
    evidence: list[str]
    nets: list[str] = field(default_factory=list)
    refs: list[str] = field(default_factory=list)
    why: str = ""
    safety: bool = False
    # private: how it was chosen
    cheap: float = 0.0
    score: float | None = None  # None: not tried
    change: int = 0  # most findings entering or leaving the top five for any one answer
    switched_on: int = 0  # most checks switched on by any one answer
    tried: int = 0
    waiting: list[str] = field(default_factory=list)  # ids of entries of the main list that wait for this answer
    doubt: float = 1.0  # how likely the present guess is wrong

    @property
    def to_try(self) -> int:
        return sum(a.plausible for a in self.answers)

    @property
    def id(self) -> str:
        return hashlib.sha1("|".join([self.kind, self.subject, *sorted(self.nets)]).encode()).hexdigest()[:12]

    def to_dict(self) -> dict:
        """For the web view. No score, no likelihood, and nothing about what any one answer would do."""
        return {
            "id": self.id, "kind": self.kind, "text": self.text, "why": self.why, "evidence": self.evidence,
            "answers": [a.to_dict() for a in self.answers] + [{"id": UNSURE, "label": "Not sure"}, {"id": LATER, "label": "Later"}],
            "nets": self.nets, "refs": self.refs, "safety": self.safety,
        }


# ---- the what-if runner --------------------------------------------------------------------


class OutOfTime(BaseException):
    """Raised inside a check when the time is up. Not an ``Exception``, so no check can swallow it."""


class _WhatIf(Context):
    """A context whose expensive geometry is shared between runs, layer by layer, where the reference copper
    is the same, and that gives up when the time is over."""

    _deadline: float | None = None
    _stop = None
    _under: dict  # layer -> what its reference copper consists of
    _store: dict  # the engine's geometry, for all runs

    def _tick(self) -> None:
        if self._deadline is not None and time.perf_counter() > self._deadline or self._stop is not None and self._stop():
            raise OutOfTime

    def _kept(self, key: tuple, make):
        if key not in self._store:
            self._store[key] = make()
        return self._store[key]

    def role(self, net):
        self._tick()
        return super().role(net)

    def reference_copper(self, layer):
        self._tick()
        return self._kept(("copper", layer, self._under[layer]), lambda: super(_WhatIf, self).reference_copper(layer))

    def reference_regions(self, layer):
        self._tick()
        return self._kept(("regions", layer, self._under[layer]), lambda: super(_WhatIf, self).reference_regions(layer))

    def gap_pieces(self, line, layer, width, net, ref=None, ignore=None):
        self._tick()
        if ref is not None:
            return super().gap_pieces(line, layer, width, net, ref, ignore)
        key = ("gaps", line.wkb, layer, width, net, self._under[layer], len(self.antennas.get(net, ())))
        return self._kept(key, lambda: super(_WhatIf, self).gap_pieces(line, layer, width, net, None, ignore))

    def reference_change(self, net, step=0.25, reported=None):
        """Depends on the net's own copper and the reference planes; ``reported`` as well (it asks which
        planes lie at the net's vias)."""
        key = ("change", net, step, reported is None, tuple(self._under.values()))
        return self._kept(key, lambda: super(_WhatIf, self).reference_change(net, step, reported))


@dataclass
class Run:
    """The checks' answer for one setup: ranked findings and what coverage says."""

    ctx: Context
    findings: list[Finding]
    coverage: dict[str, str]  # check -> status
    warnings: list[dict]
    setup: Setup
    world: tuple = ()
    parts: dict = field(default_factory=dict)  # check -> findings as the check returned them
    failed: list[str] = field(default_factory=list)  # checks that stopped with an error

    @property
    def rows(self) -> list[Finding]:
        """One per fault, the main list first and then the notes."""
        return [f for f in self.findings if not f.merged_into and f.id not in self.setup.waivers]

    @property
    def top(self) -> list[str]:
        """The faults of the main list. The fault's id, as another finding may come to stand for the same fault."""
        return [row_id(f) for f in self.rows if not f.folded][:TOP]

    def about(self, f: Finding) -> tuple[set[str], set[str]]:
        """(nets, parts) of a row, with those of the findings merged into it and of its entry."""
        ids = {f.id, *f.entry.get("parts", [])}
        ids |= {m["id"] for x in self.findings if x.id in ids for m in x.group.get("members", [])}
        fs = [x for x in self.findings if x.id in ids]
        return {n for x in fs for n in x.nets}, {p for x in fs for p in x.refs}


def _get(f, k: str, d=None):
    return f.get(k, d) if isinstance(f, dict) else getattr(f, k, d)


def row_id(f) -> str:
    """What stays the same whichever finding stands for the row: the connector's entry, the fault, the finding."""
    return (_get(f, "entry") or {}).get("id") or (_get(f, "group") or {}).get("id") or _get(f, "id")


def row_title(f) -> str:
    return (_get(f, "entry") or {}).get("title") or (_get(f, "group") or {}).get("title") or _get(f, "title")


_STATUS = ("ran", "partial", "withheld", "failed")


def _changes(before: Run, after: Run) -> dict:
    """What an answer does to the main list: {"enter": [titles], "leave": [titles], "become": [[title, new title]],
    "fixes": how many fixes stop waiting, "text"}."""
    a, b = ({row_id(f): row_title(f) for f in r.rows if not f.folded} for r in (before, after))
    enter, leave = [t for i, t in b.items() if i not in a], [t for i, t in a.items() if i not in b]
    become = [[t, b[i]] for i, t in a.items() if i in b and b[i] != t]
    count = lambda n: f"{n} entr{'y' if n == 1 else 'ies'}"  # noqa: E731
    bits = ([f"{count(len(enter))} would enter the main list"] if enter else []) + ([f"{count(len(leave))} would leave it" if enter else f"{count(len(leave))} would leave the main list"] if leave else [])
    held = lambda r: {f.id for f in r.findings if f.list == "main" and f.extra.get("fix_waits_for")}  # noqa: E731
    shown = {f.id for f in after.findings if f.list == "main"}
    fixes = len({i for i in held(before) - held(after) if i in shown})
    text = " and ".join(bits) + "." if bits else "" if become else "The main list would stay as it is."
    if become:
        text += f"{' ' if text else ''}An entry would then read: {become[0][1].rstrip('.?')}." + (f" {len(become) - 1} more would change too." if len(become) > 1 else "")
    if fixes:
        text += f" {fixes} fix{'es' if fixes > 1 else ''} would no longer wait."
    return {"enter": enter, "leave": leave, "become": become, "fixes": fixes, "text": text}


def _checks_on(before: Run, after: Run) -> int:
    return sum(_STATUS.index(after.coverage[k]) < _STATUS.index(s) for k, s in before.coverage.items() if k in after.coverage)


def _change(before: Run, after: Run) -> int:
    return len(set(before.top) ^ set(after.top))


class Engine:
    """Re-runs the checks on one loaded board for different setups. Keeps geometry between runs."""

    def __init__(self, board: Board):
        fills: dict = {}
        on = {l: frozenset(z.net for z in board.zones if not z.keepout and z.fills.get(l)) for l in board.copper_layers}

        def zone_fill(layer, nets=None):
            key = (layer, on.get(layer, frozenset()) & frozenset(nets) if nets is not None else None)
            if key not in fills:
                fills[key] = Board.zone_fill(board, layer, nets)
            return fills[key]

        self.board = copy.copy(board)  # shallow: the caller's board object keeps its own method
        self.board.zone_fill = zone_fill
        self._on = on
        self._store: dict[tuple, object] = {}
        self._fills: dict = {}
        self._closed: dict = {}
        self._scores: dict[tuple, tuple] = {}  # (setup, question id) -> what was found, so an unfinished search can go on

    def _beneath(self, ctx: Context) -> dict[str, tuple]:
        """{layer: what its reference copper consists of}: equal means the same copper."""
        st = ctx.stackup
        return {l: (tuple((o, self._on[o] & ctx.return_nets) for o in reference_layers(self.board, l)), st.assumed, st.status,
                    tuple(sorted(st.gaps.get(l, {}).items())), tuple(ctx.reference_planes(l))) for l in self.board.copper_layers}

    @staticmethod
    def _world(ctx: Context) -> tuple:
        """What signal findings depend on beside the net's own role and the reference copper: (grounds and
        circuits, connectors, pours that may be reference copper)."""
        return ((frozenset(ctx.joined_grounds), frozenset(ctx.apart_grounds), tuple(sorted(ctx.loads.items())), frozenset(ctx.ground_nets), ctx.isolation.status, tuple(frozenset(d) for d in ctx.isolation.domains),
                 tuple(sorted((n, len(t)) for n, t in ctx.antennas.items()))),
                (frozenset(ctx.cable_refs), frozenset(ctx.confirmed_refs)), tuple(sorted(ctx.unknown_pours.items())))

    def context(self, setup: Setup, deadline: float | None = None, stop=None) -> Context:
        ctx = analysis.build_context(self.board, setup)[0]
        ctx.__class__ = _WhatIf
        ctx._deadline, ctx._stop = deadline, stop
        ctx._store, ctx._fill_cache, ctx._closed_cache = self._store, self._fills, self._closed
        ctx._under = self._beneath(ctx)
        return ctx

    def run(self, setup: Setup, base: Run | None = None, deadline: float | None = None, stop=None) -> Run:
        """The findings under ``setup``, ranked as ``analysis.analyse`` ranks them. With ``base`` (an earlier
        run), findings of nets the change does not touch are taken over from it instead of measured again."""
        setup = copy.deepcopy(setup)
        ctx = self.context(setup, deadline, stop)
        world = self._world(ctx)
        changed = None
        if base is not None and base.parts and base.world[0] == world[0]:
            changed = {n for n, r in ctx.roles.items() if r != base.ctx.roles.get(n)}
        missing, no_planes, _ = analysis._fill_check(ctx)
        found, parts, failed = [], {}, set()
        for check in checks.ALL_CHECKS:
            name = check.__name__.removeprefix("check_")
            if no_planes and name in analysis.PLANE_CHECKS:
                continue
            ctx._tick()
            try:
                got = self._reuse(check, name, ctx, base, world, changed) if changed is not None else None
                parts[name] = check(ctx) if got is None else got
            except Exception:  # as in analysis: a broken check must not hide the others
                failed.add(name)
                parts[name] = []
            found += parts[name]
        found = [replace(f) for f in found]  # ranking writes on them
        if missing and not no_planes:
            found = [f for f in found if not analysis._needs_missing_copper(ctx, f, missing)]
        try:
            found = refine(ctx, found)
        except Exception:
            failed.add("slots")
        cover, warnings = analysis.coverage(ctx, no_planes, missing, failed)
        rank([f for f in found if f.id not in setup.waivers], setup.enclosure)
        found.sort(key=lambda f: (f.id in setup.waivers, f.place))
        return Run(ctx, found, {c["check"]: c["status"] for c in cover["checks"]}, warnings, setup, world, {} if failed else parts, sorted(failed))

    @staticmethod
    def _slice(ctx: Context, **changes) -> Context:
        s = copy.copy(ctx)
        for k, v in changes.items():
            setattr(s, k, v)
        return s

    def _reuse(self, check, name: str, ctx: Context, base: Run, world: tuple, changed: set[str]) -> list[Finding] | None:
        """This check's findings, measuring only what the change can reach. None: that would not be exact, run
        it whole. The grounds and circuits are the same in both runs; the reference copper need not be."""
        old = base.parts[name]
        copper = {l for l, u in ctx._under.items() if u != base.ctx._under[l]}  # layers with other reference copper now
        few = {n: ts for n, ts in ctx.tracks_by_net.items() if n in changed}
        # loops and decoupling look at supplies, grounds and switch nodes only
        wiring = any(r.roles[n].role in ("power", "ground", "switch_node") for n in changed for r in (ctx, base.ctx) if n in r.roles)
        if name == "stitching":  # depends on the grounds alone
            return [replace(f, confidence=ctx.net_conf(f.key)) for f in old]
        if name == "hot_loop" and not wiring and getattr(ctx, "user_loops", None) == getattr(base.ctx, "user_loops", None):
            ctx.hot_loops = base.ctx.hot_loops
            ctx.not_checked += [e for e in base.ctx.not_checked if e["check"] == name]
            return list(old)
        if name == "io_ground" and world[1] == base.world[1] and not wiring:
            return list(old)
        if name == "return_gap":
            one_per_board = lambda fs: any(f.key.startswith("#") for f in fs)  # noqa: E731
            whole_layers = getattr(checks, "_missing_planes", None)
            if copper or base.world != world or one_per_board(old) or whole_layers is None or whole_layers(ctx)[0]:
                return None
            new = check(self._slice(ctx, tracks_by_net=few))
            if one_per_board(new):
                return None
            order = {n: i for i, n in enumerate(ctx.tracks_by_net)}
            place = lambda f: order[f.key]  # noqa: E731
        elif name == "return_via":
            if copper:
                return None
            new = check(self._slice(ctx, roles={n: r for n, r in ctx.roles.items() if n in changed}))
            redone = {ctx.name(n) for n in changed}
            ctx.not_checked += [e for e in base.ctx.not_checked if e["check"] == name and e["ref"] not in redone]
            at = {v.uuid: i for i, v in enumerate(ctx.board.vias)}
            first: dict[str, int] = {}
            for f in old + new:
                first[f.nets[0]] = min([first.get(f.nets[0], len(at)), *(at.get(u, len(at)) for u in f.item_uuids)])
            place = lambda f: first[f.nets[0]]  # noqa: E731
        elif name == "edge_decap":
            if copper:
                few |= {n: ts for n, ts in ctx.tracks_by_net.items() if any(t.layer in copper for t in ts)}
            order = {f"edge:{n}": i for i, n in enumerate(ctx.tracks_by_net)}
            new = check(self._slice(ctx, tracks_by_net=few))
            keep = [f for f in old if f.key.startswith("edge:") and f.nets[0] not in few and f.nets[0] not in changed]
            return sorted(keep + [f for f in new if f.key.startswith("edge:")], key=lambda f: order[f.key]) + [
                f for f in new if not f.key.startswith("edge:")]
        else:
            return None
        return sorted([f for f in old if f.nets[0] not in changed] + new, key=place)


# ---- what is known about a net ------------------------------------------------------------------

_GROUND_NAME = re.compile(r"(?:^|_)[A-Z]?(?:GND|VSS)(?:$|[A-Z0-9_])|^(?:GROUND|EARTH|0V)$", re.I)
_RAIL_NAME = re.compile(r"^[+-]\d|^\d+V\d*|(?:^|_)(?:V(?:CC|DD|BUS|BAT|IN|SYS)\w*|[+-]?\d+V\d*)(?:$|_)", re.I)
_STAGE_PIN = re.compile(  # outputs of amplifiers, motor drivers, converters and half-bridges
    r"^(?:V?OUT_?[A-Z0-9]{0,3}[+-]?|O[AB]\d?|SPK\w*[+-]?|SW\d?|LX\w?\d?|PH(?:ASE)?_?[A-CU-W]?|(?:VS|SH|HS)_?[A-CU-W1-3]?)$", re.I)
_CLOCK_WORD = re.compile(r"CLK|SCK|XTAL|OSC|^X(?:IN|OUT|I|O)$|(?:^|_)CK", re.I)
_RF_WORD = re.compile(r"(?:^|_)(?:RF|ANT)", re.I)
RAIL_PADS = 12  # own choice: a net on this many pads is a rail, not a signal


_CARD_PINS = {"CMD", "CLK", "DAT0"}
_PLUG_WORDS = {"usb", "jack", "rj", "barrel", "xlr", "trs", "trrs", "bnc", "audio"}
_DEBUG_WORD = re.compile(r"(?:^|_)(?:SW(?:D|C|DIO|CLK|DCLK|O)|TCK|TMS|TDI|TDO|JTAG)(?:$|_)", re.I)
_SPI_WORD = re.compile(r"^N?(?:MOSI|MISO|SCK|SCLK|SDI|SDO|CS)\d*$", re.I)


def _bus_word(name: str) -> str:
    """What the lines of one bus have in common in their names: SPI_SCK and SPI_MOSI give SPI. A port name
    (GPIO17, PA3) says nothing about the bus, so such a line stands alone."""
    if _DEBUG_WORD.search(re.sub(r"[^A-Za-z0-9]", "_", name)):
        return "debug"
    if _SPI_WORD.match(name):
        return "SPI"
    word = re.match(r"[^A-Za-z0-9]*([A-Za-z]*)", name).group(1).upper()
    return name if re.fullmatch(r"GPIO?|IO|P[A-K]?|D|A|", word) and not re.fullmatch(r"[DA]\d+", name, re.I) else word


def _pin(p) -> str:
    return re.sub(r"~\{([^}]*)\}", r"\1", p.pinfunction or "")


class Facts:
    """What the board says about each net, apart from its role."""

    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.fps = {fp.ref: fp for fp in ctx.board.footprints}
        self.kind = {r: part_kind(fp) for r, fp in self.fps.items()}
        self.ics = {r for r, fp in self.fps.items() if is_ic(fp) and self.kind[r] != "T"}
        self.connectors = {r for r, fp in self.fps.items() if is_connector(fp)}
        self.caps: dict[str, list[tuple[str, str]]] = defaultdict(list)  # net -> [(cap, other net)]
        for fp in ctx.board.footprints:
            nets = sorted({p.net for p in fp.pads if p.net})
            if self.kind[fp.ref] == "C" and len(nets) == 2 and not not_fitted(fp):
                self.caps[nets[0]].append((fp.ref, nets[1]))
                self.caps[nets[1]].append((fp.ref, nets[0]))
        self.pours = {z.net for z in ctx.board.zones if z.net and not z.keepout}  # copper laid out to carry current
        self._of: dict[str, dict] = {}

    def of(self, net: str) -> dict:
        if net not in self._of:
            pads = self.ctx.pads_by_net.get(net, [])
            on = [p for p in pads if p.footprint in self.ics]
            refs = {p.footprint for p in pads}
            supply = [p for p in on if p.pintype == "power_in" and not GROUND_PIN.match(_pin(p)) or SUPPLY_PIN.match(_pin(p))]
            ground = [p for p in on if GROUND_PIN.match(_pin(p))]
            name = short_name(net)
            self._of[net] = {
                "pads": pads, "ic": on, "chips": sorted({p.footprint for p in on}), "supply": supply, "ground": ground,
                "stage": [p for p in on if _STAGE_PIN.match(_pin(p)) or p.pintype == "power_out"],
                "clock": [p for p in on if "/" not in _pin(p) and _CLOCK_WORD.search(_pin(p))],  # of several functions, which one is in use is not known
                "connectors": sorted(refs & self.connectors),
                "coils": sorted(r for r in refs if self.kind[r] in ("L", "T")),
                "valves": sorted(r for r in refs if self.kind[r] == "Q"),
                "crystals": sorted(r for r in refs - self.connectors if is_crystal(self.fps[r])),
                "antennas": sorted(r for r in refs if is_antenna(self.fps[r])),
                "to_ground": [c for c, o in self.caps.get(net, []) if self.ctx.role(o) == "ground"],
                "ground_name": bool(_GROUND_NAME.search(name)), "rail_name": bool(_RAIL_NAME.search(name)),
                "slow_name": bool(_SLOW_DIGITAL.search(name)), "clock_name": bool(_CLOCK_WORD.search(name)), "rf_name": bool(_RF_WORD.search(name)),
                "poured": net in self.pours, "rail": len(supply) + len(ground) >= 3 or len(pads) >= RAIL_PADS,
            }
        return self._of[net]

    def roles(self, net: str) -> dict[str, float]:
        """{role: weight} for the roles these pins allow, the present one included however badly it fits.
        The weights are own choices: they say how well a role fits what is wired to the net."""
        f, now = self.of(net), self.ctx.role(net)
        n_sup, n_gnd, n_cap = len(f["supply"]), len(f["ground"]), len(f["to_ground"])
        out: dict[str, float] = {}
        if n_gnd or f["ground_name"]:
            out["ground"] = 0.3 if n_sup > n_gnd else 4.0 * f["ground_name"] + min(n_gnd, 4)
        if n_sup or f["rail_name"] or f["rail"] or f["poured"] or n_cap >= 2:
            out["power"] = 0.3 if n_gnd > n_sup else max(0.5, min(n_sup, 4) + 2.0 * f["rail_name"] + f["poured"] + (n_cap >= 2))
        if f["stage"] or f["coils"] or len(f["valves"]) >= 2:
            fits = 2.0 * bool(f["stage"]) + bool(f["stage"] and f["connectors"]) + bool(f["coils"]) + (len(f["valves"]) >= 2)
            out["switch_node"] = fits if n_cap < 2 else 0.3 * fits  # a switching net carries no large capacitors to ground
        if (f["ic"] or f["connectors"] or f["valves"]) and not f["rail"]:
            out["slow_digital"] = 3.0 if f["slow_name"] else 1.0
            out["fast_digital"] = out["analog"] = 1.0  # nothing wired to the net tells these apart
            if f["clock"] or f["clock_name"] or f["crystals"]:
                out["clock"] = 1.0 + bool(f["clock"]) + bool(f["crystals"])
            if f["rf_name"] or f["antennas"]:
                out["rf"] = 1.0 + 2 * bool(f["antennas"])
        if now != "other":
            out.setdefault(now, 0.1)  # nothing wired to the net supports it
        return {r: w for r, w in out.items() if w > 0}

    def settled(self, net: str) -> bool:
        """Do the pins say what this net is, so that asking would only waste your time and invite a wrong answer?
        A pin's own function does; so does a bus or rail name that the chip at its end bears out."""
        f, r = self.of(net), self.ctx.roles.get(net)
        if r is None:
            return False
        if r.role == "ground":
            return f["ground_name"] or len(f["ground"]) >= RAIL_PINS
        if r.role == "power":  # a supply pin on it, and no switching output, coil or pair of transistors that could make it switch
            switches = f["coils"] or len(f["valves"]) > 1 or any(_STAGE_PIN.match(_pin(p)) and p.pintype != "power_in" for p in f["stage"])
            return f["rail_name"] or len(f["supply"]) >= RAIL_PINS or bool(f["supply"]) and not switches
        if r.source in ("pin", "topology", "netclass") and r.confidence >= 0.7:
            return True
        if r.role in ("clock", "fast_digital", "slow_digital"):  # by its name: a chip or card at one end, and nothing on it that switches power
            return bool(f["ic"]) and not (f["coils"] or f["valves"] or f["stage"])
        return False


# ---- candidates --------------------------------------------------------------------------------------

_LABEL = {
    "clock": ("A clock: it switches all the time", "Clocks: they switch all the time"),
    "fast_digital": ("Fast data", "Fast data"),
    "fast_bus": ("Fast data with its clock", "Fast data with its clock"),
    "slow_digital": ("Slow or static: enable, strap, chip select, debug, UART", "Slow or static: enables, straps, chip selects, debug, UART"),
    "analog": ("An analog signal: sensor, microphone, audio at line level", "Analog signals: sensors, microphones, audio at line level"),
    "switch_node": ("A switching output: converter, motor or class-D loudspeaker", "Switching outputs: converter, motor or class-D loudspeaker"),
    "gate_drive": ("A transistor gate drive", "Transistor gate drives"),
    "rf": ("A radio signal or antenna", "Radio signals or antennas"),
    "power": ("A supply", "Supplies"),
    "ground": ("Ground", "Grounds"),
}
_ORDER = list(_LABEL)  # answers always in this order, so their place says nothing about the guess
_NOW = {"clock": "a clock", "fast_digital": "fast data", "slow_digital": "slow or static", "analog": "analog", "switch_node": "switching",
        "gate_drive": "gate drive", "rf": "radio", "power": "a supply", "ground": "ground", "other": "unknown"}


def joint_text(f: Finding) -> str:
    """Where a net crosses two grounds and how far away these are joined."""
    j = f.extra.get("joint")
    return f"{f.subject} crosses from one to the other {j['mm']:.0f} mm from {j['ref']}." if j else ""


def _some(items, n: int = 4) -> str:
    items = list(dict.fromkeys(items))
    if len(items) > n:
        return ", ".join(items[:n]) + f" and {len(items) - n} more"
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1] if items else ""


def _likelihoods(now: str, conf: float, options: dict[str, float]) -> dict[str, float]:
    """The present guess gets its confidence and the other plausible roles share the rest, by weight. A
    guess that fits the pins worse than another role is trusted less than its rule claims."""
    left = {r: w for r, w in options.items() if r != now}
    out = {r: (1 - conf if now in options else 1.0) * w / sum(left.values()) for r, w in left.items()}
    if now in options:
        out[now] = conf * min(1.0, options[now] / max(options.values()))
    total = sum(out.values())
    return {r: p / total for r, p in out.items()} if total else {}


class _Collector:
    def __init__(self, run: Run, setup: Setup):
        self.run, self.setup, self.ctx = run, setup, run.ctx
        self.facts = Facts(run.ctx)
        self.asked = asked_of(setup)

    def open_net(self, net: str) -> bool:
        """May this net still be asked about: a known net, not confirmed, not answered 'Not sure' before?"""
        r = self.ctx.roles.get(net)
        if r is None or net in self.setup.roles:
            return False
        sig = signature(self.ctx, net=net)
        return not any(e.get("answer") == UNSURE and e.get("nets", {}).get(net) == sig for e in self.asked.values())

    def open_ref(self, ref: str, kind: str = "connector") -> bool:
        sig = signature(self.ctx, ref=ref)
        return not any(e.get("answer") == UNSURE and e.get("refs", {}).get(ref) == sig for e in self.asked.values() if e.get("kind") == kind)

    def open_kind(self, kind: str) -> bool:
        return not any(e.get("kind") == kind for e in self.asked.values())

    def nets(self) -> dict[str, str]:
        """{net: why it is a candidate}, in order of interest."""
        ctx, out = self.ctx, {}
        for f in self.run.rows[:TOUCH_TOP]:
            for n in [*f.nets, *sorted(self.run.about(f)[0])]:
                out.setdefault(n, "finding")
        for n, r in ctx.roles.items():
            f = self.facts.of(n)
            if r.role not in ("switch_node", "power", "ground") and f["stage"] and (f["connectors"] or f["coils"]):
                out.setdefault(n, "output")
            if r.role != "ground" and (f["ground_name"] or len(f["ground"]) >= 2 and len(f["ground"]) > len(f["supply"])):
                out.setdefault(n, "ground")
            # a loop or switch-node check has no input here: an inductor or two transistors on a net that no rule calls switching
            if r.role not in ("switch_node", "ground") and f["ic"] and (len(f["valves"]) >= 2 or r.role in ("other", "analog") and f["coils"]):
                out.setdefault(n, "switch")
        for n in ctx.unknown_pours:
            out.setdefault(n, "pour")
        if not any(r.role in FAST_ROLES for r in ctx.roles.values()):
            idle = [n for n, r in ctx.roles.items() if r.role == "other" and self.facts.of(n)["ic"] and not self.facts.of(n)["rail"]]
            for n in sorted(idle, key=lambda n: -sum(t.length for t in ctx.tracks_by_net.get(n, [])))[:12]:
                out.setdefault(n, "fast")
        # a ground or supply that is taken as one and named as one is no doubt
        waits = {n for f in self.main() if (w := f.extra.get("fix_waits_for") or {}).get("kind") == "net" for n in w.get("nets", [])}  # your word frees the fix
        return {n: why for n, why in out.items() if self.open_net(n) and (n in waits or not self.facts.settled(n))}

    def _word(self, net: str) -> str:
        if xtal := self.facts.of(net)["crystals"]:
            return xtal[0]
        return _bus_word(short_name(net) or self.ctx.name(net))

    def _class(self, net: str) -> str:
        role = self.ctx.role(net)
        return "fast" if role in ("clock", "fast_digital") else role

    def _mate(self, net: str, ends: tuple, cls: str) -> bool:
        f = self.facts.of(net)
        return not self.facts.settled(net) and self._class(net) == cls and tuple(f["chips"] or f["connectors"]) == ends and not f["rail"] and not f["stage"] and self.open_net(net)

    def group(self, nets: dict[str, str]) -> list[tuple[str, str, list[str]]]:
        """[(kind, subject, nets)]"""
        out: dict[tuple, list[str]] = {}
        loose: dict[tuple, list[str]] = defaultdict(list)
        for n in nets:
            f, role = self.facts.of(n), self.ctx.role(n)
            if role == "ground" or f["ground_name"] or f["ground"] and nets[n] == "ground":
                out[("ground", f"ground:{n}")] = [n]
            elif f["stage"] and not f["rail"]:
                # all outputs of that chip, also those no finding names
                chip = f["stage"][0].footprint
                mates = {p.net for p in self.facts.fps[chip].pads if p.net and self.open_net(p.net) and self.ctx.role(p.net) == role and not self.facts.settled(p.net)
                         and any(q.footprint == chip for q in self.facts.of(p.net)["stage"]) and not self.facts.of(p.net)["rail"]}
                out[("roles", f"outputs:{chip}:{role}")] = sorted(mates | {n})
            elif f["rail"] or role == "power" or not (f["ic"] or f["connectors"]):
                out[("roles", f"net:{n}")] = [n]
            else:
                ends = tuple(f["chips"] or f["connectors"])
                loose[(ends, self._class(n), self.ctx.isolation.domain_of(n))].append(n)  # nets of two separated circuits are never one question
        for (ends, cls, side), members in loose.items():
            if ends[0] in self.facts.connectors:  # no chip on them: that connector's lines
                more = {self.ctx.roles[n].diff_partner for n in members} - {None}
                out[("roles", f"lines:{'+'.join(ends)}:{cls}" + (f"@{side}" if side is not None else ""))] = sorted(set(members) | {n for n in more if self._mate(n, ends, cls)})
                continue
            # one bus: the same chips at its ends and names that begin with the same word; also its lines no finding names
            for word in dict.fromkeys(self._word(n) for n in members):
                mine = {n for n in self.ctx.roles if self._word(n) == word and (n in members or self._mate(n, ends, cls)) and not self.ctx.isolation.crosses([n, members[0]])}
                mine |= {p for n in mine if (p := self.ctx.roles[n].diff_partner) and self._mate(p, ends, cls)}
                if any(set(mine) & set(ns) for (k, s), ns in out.items() if s.startswith("bus:")):
                    continue  # the other half of a pair already there
                out[("roles", f"bus:{'+'.join(ends)}:{word}:{cls}" + (f"@{side}" if side is not None else ""))] = sorted(mine)
        return [(k, s, ns) for (k, s), ns in out.items()]

    # ---- wording ---------------------------------------------------------------------------

    def _pins(self, nets: list[str], pads_of: str = "ic") -> str:
        pins = [f"{p.footprint}.{_pin(p) or p.number}" for n in nets for p in self.facts.of(n)[pads_of]]
        return _some(pins, 5)

    def _evidence(self, nets: list[str]) -> list[str]:
        ctx, fs = self.ctx, [self.facts.of(n) for n in nets]
        out = []
        if pins := self._pins(nets):
            out.append(f"Chip pins: {pins}.")
        for key, what in (("connectors", "Connectors"), ("coils", "Inductors or transformers"), ("valves", "Transistors"), ("crystals", "Crystals or oscillators"),
                          ("antennas", "Antennas")):
            if refs := sorted({r for f in fs for r in f[key]}):
                out.append(f"{what}: {_some([f'{r} ({v})' if (v := self.facts.fps[r].value) not in ('', '~') else r for r in refs])}.")
        n_sup, n_gnd, n_cap = (sum(len(f[k]) for f in fs) for k in ("supply", "ground", "to_ground"))
        if n_sup or n_gnd or n_cap:
            count = lambda n, one: f"{n} {one}{'' if n == 1 else 's'}"  # noqa: E731
            out.append(f"On {'it' if len(nets) == 1 else 'them'}: {count(n_sup, 'supply pin')}, {count(n_gnd, 'ground pin')}, {count(n_cap, 'capacitor')} to ground.")
        by_role: dict[str, list[str]] = defaultdict(list)
        for n in nets:
            by_role[ctx.role(n)].append(n)
        for role, ns in by_role.items():
            out.append(f"Taken as {_NOW[role]} for now{'' if len(by_role) == 1 else ' (' + _some([ctx.name(n) for n in ns], 3) + ')'}: {ctx.roles[ns[0]].reason}.")
        return out

    def role_question(self, kind: str, subject: str, nets: list[str]) -> Question | None:
        ctx = self.ctx
        votes: dict[str, float] = defaultdict(float)
        for n in nets:
            for r, w in self.facts.roles(n).items():
                votes[r] += w / len(nets)
        now = [ctx.role(n) for n in nets]
        allowed = {r: sum(r in self.facts.roles(n) for n in nets) for r in votes}
        options = {r: w for r, w in votes.items() if 2 * allowed[r] >= len(nets) or r in now}
        conf = sum(ctx.net_conf(n) for n in nets) / len(nets)
        mixed = {"clock", "fast_digital"} == set(now)
        if mixed:
            options = {r: w for r, w in options.items() if r not in ("clock", "fast_digital")} | {"fast_bus": max(votes["clock"], votes["fast_digital"])}
        like = _likelihoods("fast_bus" if mixed else now[0], conf, options)
        if len(like) < 2:
            return None
        tried = sorted(like, key=lambda r: (-like[r], _ORDER.index(r)))[:MAX_ANSWERS]
        answers = []  # always every role: the right one may be the one the pins do not suggest
        for r in _ORDER:
            if r == "fast_bus" and not mixed or r in ("clock", "fast_digital") and mixed:
                continue
            patch = {n: (ctx.role(n) if r == "fast_bus" else r) for n in nets}
            answers.append(Answer(r, _LABEL[r][len(nets) > 1], {"roles": patch}, like.get(r, 0.0) if r in tried else 0.0))
        names = _some([ctx.name(n) for n in nets])
        many = len(nets) > 1
        chips = sorted({c for n in nets for c in self.facts.of(n)["chips"]})
        cons = sorted({c for n in nets for c in self.facts.of(n)["connectors"]})
        if kind == "ground":
            text = f"What is {names}?"
        else:
            if chips and cons:
                where = f" {'go' if many else 'goes'} from {_some(chips, 3)} to {'connector ' if len(cons) == 1 else 'connectors '}{_some(cons, 3)}"
            elif len(chips) > 1:
                where = f" {'join' if many else 'joins'} {_some(chips, 3)}"
            elif chips or cons:
                where = f" {'are' if many else 'is'} on {(chips or cons)[0]}"
            else:
                where = ""
            text = f"{names}{where}. What {'are they' if many else 'is it'}?" if where else f"What {'are' if many else 'is'} {names}?"
        return Question(kind, subject, text, answers, self._evidence(nets), nets=nets, doubt=1 - like.get("fast_bus" if mixed else now[0], 0.0))

    def connector_questions(self) -> list[Question]:
        out = []
        guess = {c["ref"]: c for c in self.ctx.connectors}
        for ref, c in guess.items():
            if c["confirmed"] or c["guess"] not in ("cable", "board_to_board") or not self.open_ref(ref):
                continue
            fp = self.facts.fps[ref]
            if _CARD_PINS <= {re.sub(r"\W.*", "", _pin(p)).upper().replace("DATA", "DAT") for p in fp.pads}:
                continue  # a socket for a memory card: neither a cable nor a board, and what lies in it is no secret
            signals = [n for n in c["nets"] if self.ctx.role(n) not in ("ground", "power")]
            names = _some([self.ctx.name(n) for n in signals], 5) if signals else "only supplies and grounds"
            like = _likelihoods(c["guess"], 0.6, {"cable": 1.0, "board_to_board": 1.0, "none": 1.0})  # 0.6: own choice, a guess from the footprint name
            what = f"{ref} ({fp.value})" if fp.value not in ("", "~") else ref
            plug = c["guess"] == "cable" and _PLUG_WORDS & {*part_words(fp.value), *part_words(fp.lib_id)}  # made for a plug on a cable
            answers = [Answer("cable", "A cable or loose wires", {"connectors": {ref: "cable"}}, like["cable"]),
                       Answer("board_to_board", "Another circuit board, directly", {"connectors": {ref: "board_to_board"}}, like["board_to_board"]),
                       Answer("none", "Nothing: it is only for programming, service or tests", {"connectors": {ref: "none"}}, like["none"])]
            out.append(Question(
                "connector", f"connector:{ref}", f"What is plugged into {what} when the product is in use?",
                [a for a in answers if a.id != "board_to_board" or not plug],
                [f"Footprint: {fp.lib_id.split(':')[-1] or 'no name'}.", f"It carries {names}.",
                 f"Taken as {'a cable connector' if c['guess'] == 'cable' else 'a board-to-board connector'} for now: {c['why']}."],
                refs=[ref], doubt=0.4))
        return out

    def pair(self) -> tuple[list[list[str]], list[str], str] | None:
        """The one pair of circuits to ask about: ([returns of one, returns of the other], parts across the gap in words, what else may join them).
        The pair of the isolation finding, else the first one with an isolating part, else the first two that a part links."""
        iso, ctx = self.ctx.isolation, self.ctx
        if iso.status == "none" or len(iso.returns) < 2:
            return None
        kind = {s.ref: s.kind for s in iso.straddlers}
        words = lambda refs: [f"{r} ({kind.get(r, 'unknown')})" for r in refs]  # noqa: E731
        pairs = [(b["sides"], words(b["parts"]), b.get("hint", "")) for f in self.main() if f.check == "isolation" and (b := f.extra.get("barrier"))]
        pairs += [(k["sides"], words(k["parts"]), joining_words(k)) for k in getattr(iso, "known", ())]
        if not pairs:
            across: dict[tuple, list[str]] = defaultdict(list)
            for s in iso.straddlers:
                for i, a in enumerate(s.domains):
                    for b in s.domains[i + 1:]:
                        across[a, b].append(s.ref)
            pairs = [([iso.returns[a], iso.returns[b]], words(rs), "") for (a, b), rs in sorted(across.items())] or [(iso.returns[:2], [], "")]
        for sides, parts, hint in pairs:
            nets = {n: signature(ctx, net=n) for r in sides for n in r}
            if not any(e.get("kind") == "isolation" and e.get("nets") == nets for e in self.asked.values()):
                return [list(r) for r in sides], parts, hint
        return None

    def board_questions(self) -> list[Question]:
        ctx, out = self.ctx, []
        st = ctx.stackup
        if st.status != "confirmed" and self.open_kind("stackup"):
            options = [(p["id"], p["name"], {"source": "preset", "preset": p["id"]}) for p in presets_for(len(ctx.board.copper_layers))][:MAX_ANSWERS - 1]
            if st.dielectrics and not st.assumed:
                options.insert(0, ("board", "As the board file says", {"source": "board"}))
            if options:
                out.append(Question("stackup", "stackup", "Which layer stack will this board be made with?",
                                    [Answer(i, name, {"stackup": p}, 1 / len(options)) for i, name, p in options],
                                    [f"{len(ctx.board.copper_layers)} copper layers.", st.message or "The board file does not say."]))
        if ctx.enclosure == "unknown" and self.open_kind("enclosure"):
            out.append(Question("enclosure", "enclosure", "What will the board sit in?",
                                [Answer(k, label, {"enclosure": k}, 1 / 3) for k, label in (("none", "No box"), ("plastic", "A plastic box"), ("metal", "A metal box"))],
                                ["The board file does not say."]))
        if pair := self.pair():
            iso, (sides, parts, hint) = ctx.isolation, pair
            ends = [" / ".join(ctx.name(n) for n in r) or "an unnamed circuit" for r in sides]
            refs = [p.split(" ")[0] for p in parts]
            out.append(Question(
                "isolation", "isolation:" + "|".join(sorted("+".join(sorted(r)) for r in sides)), f"Must {_some(ends)} stay electrically isolated from each other, for safety or to keep noise apart?",
                [Answer("isolated", "Yes, they must stay isolated", {"isolation": {"joined": False, "returns": sides}}, 0.8),
                 Answer("joined", "No, I have checked: they may be connected", {"isolation": {"joined": True, "returns": sides}}, 0.2)],
                [f"No conductive path was found between {_some(ends)}.", f"Parts across the gap: {_some(parts)}." if parts else "No part was found across the gap.",
                 "Until you answer, and if you are not sure, they are treated as isolated."]
                + ([hint] if hint else []) + ([f"{refs[0]} is made to separate circuits: whatever you answer, nothing is added across or near the gap."] if getattr(iso, "known", None) else []),
                nets=sorted(n for r in sides for n in r), refs=refs, safety=True))
        return out

    def loop_questions(self) -> list[Question]:
        """The loop that ``loops.py`` asks about: a finding of its own, so at most one."""
        mine = [f for f in self.main() if f.check == "hot_loop" and f.extra.get("loop_id")]
        longest = next((f for f in mine if f.extra.get("loop") == "question"), None)
        # without one, the first loop whose fix waits until somebody says that it was read right
        f = longest or next((f for f in mine if (f.extra.get("fix_waits_for") or {}).get("kind") == "loop"), None)
        if f is None:
            return []
        loop_id = f.extra["loop_id"]
        # "Not sure" holds until the loop has another length or other parts
        said = f"{loop_id}:{round(f.metric_value)}:{'+'.join(sorted(f.refs))}"
        if any(e.get("kind") == "loop" and e.get("answer") == UNSURE and e.get("subject") == f"loop:{said}" for e in self.asked.values()):
            return []
        items = loops.load_loops(self.setup.loops)
        answers = []
        for i, label, act, p in (("yes", "Yes, this is the path", loops.confirm, 0.6), ("fine", "Its length is fine, leave it", loops.fine, 0.2),
                                 ("no", "No, this is not a switching loop", loops.reject, 0.2)):
            if i == "fine" and longest is None:
                continue  # the question is another one there
            try:
                act(self.ctx, items, loop_id)
                answers.append(Answer(i, label, {"loop": {"id": loop_id, "say": act.__name__}}, p))
            except ValueError:  # the loop cannot take this answer
                continue
        text = f.title
        if longest is None:
            if not (path := self._path(loop_id)):
                return []  # nothing to look at, so nothing to confirm
            text = f"{f.title.removesuffix(' (to be confirmed)')}. {path}"
        return [Question("loop", f"loop:{said}", text, answers, [f.explanation], nets=list(f.nets), refs=list(f.refs), doubt=0.4)] if answers else []

    def _path(self, loop_id: str) -> str:
        """The question about a loop whose finding is not itself one: which way the current runs, as the tool reads it."""
        try:
            loop = loops.get_loop(self.ctx, loop_id)
        except KeyError:
            return ""
        ring = [p for p in loop.ring if not (loop.missing and loop.cap is not None and p.footprint == loop.cap.ref)]  # without one nearby, it is not part of the path
        steps = list(dict.fromkeys(f"{p.footprint}.{_pin(p) or p.number}" for p in ring))
        if len(steps) < 2:
            return ""
        owner = loops._stage(self.ctx, loop, loops.find_loops(self.ctx).loops)
        return f"The tool reads the switched current of {owner} as running {' to '.join(steps)}{'' if loop.missing else ' and back'}. Is this the path?"

    def main(self) -> list[Finding]:
        """What the main list shows, the entries inside another one included."""
        return [f for f in self.run.findings if f.list == "main" and f.id not in self.setup.waivers]

    def fix_questions(self) -> list[Question]:
        """What a fix in the main list waits for and no other question covers: whether two grounds are kept apart, and
        what a connector feeds."""
        ctx, out = self.ctx, {}
        for f in self.main():
            wait = f.extra.get("fix_waits_for") or {}
            nets = sorted(wait.get("nets", []))
            if wait.get("kind") == "grounds" and not ctx.isolation.crosses(nets):
                q = out.get(("grounds", *nets))
                if q is None and self.open_as("grounds", nets):
                    names = _some([ctx.name(n) for n in nets])
                    ties = [t.ref for t in ctx.bridges if len(set(t.nets) & set(nets)) > 1]
                    q = out[("grounds", *nets)] = Question(
                        "grounds", "grounds:" + "+".join(nets), f"Are {names} kept apart on purpose?",
                        [Answer("apart", "Yes, keep them apart" + (f" except at {_some(ties, 2)}" if ties else ""), {"grounds": {"joined": False, "nets": nets}}, 0.5),
                         Answer("joined", "No, they are one ground", {"grounds": {"joined": True, "nets": nets}}, 0.5)],
                        [f"Joined at {_some(ties)}." if ties else "No 0R resistor, net tie or closed jumper joins them."], nets=nets, refs=ties, doubt=0.5)
                if q is not None and joint_text(f) and joint_text(f) not in q.evidence:
                    q.evidence.append(joint_text(f))
            elif wait.get("kind") == "load" and ("load", wait["ref"]) not in out and self.open_ref(wait["ref"], "load"):
                ref = wait["ref"]
                fp = self.facts.fps[ref]
                on = sorted({n for g in self.main() if (w := g.extra.get("fix_waits_for") or {}).get("kind") == "load" and w["ref"] == ref for n in w["nets"]})
                labels = {"motor": "A motor", "speaker": "A loudspeaker", "supply": "A supply for something else"}
                out[("load", ref)] = Question("load", f"load:{ref}", f"What does {f'{ref} ({fp.value})' if fp.value not in ('', '~') else ref} feed?",
                                              [Answer(k, labels[k], {"loads": {ref: k}}, 1 / 3) for k in labels],
                                              [f"It carries the switching output{'s' if len(on) > 1 else ''} {_some([ctx.name(n) for n in on])}."], nets=on, refs=[ref], doubt=0.6)
        return list(out.values())

    def open_as(self, kind: str, nets: list[str]) -> bool:
        """Was this kind of question never answered for these nets, as they are wired now?"""
        now = {n: signature(self.ctx, net=n) for n in nets}
        return not any(e.get("kind") == kind and e.get("nets") == now for e in self.asked.values())

    def waiting(self, q: Question) -> list[str]:
        """The entries of the main list that wait for this question's answer: the loop asked about, and what is held back
        until somebody says whether two grounds are isolated or what a net is."""
        out, mine = [], set(q.nets)
        for f in self.main():
            wait = f.extra.get("fix_waits_for") or {}
            kind, nets = wait.get("kind"), set(wait.get("nets", []))
            if (q.kind == "loop" and (f.extra.get("loop") == "question" or kind == "loop") and f.extra.get("loop_id") in q.subject
                    or q.kind == "isolation" and (f.extra.get("ask") == "isolation" or kind == "grounds" and self.ctx.isolation.crosses(nets))
                    or q.kind == "grounds" and kind == "grounds" and nets <= mine
                    or q.kind == "load" and kind == "load" and wait["ref"] in q.refs
                    or q.kind in ("roles", "ground") and kind == "net" and nets & mine):
                out.append(f.merged_into or f.id)
        return list(dict.fromkeys(out))

    def questions(self) -> list[Question]:
        why = self.nets()
        out = [q for k, s, ns in self.group(why) if (q := self.role_question(k, s, ns))]
        out += self.connector_questions() + self.board_questions() + self.loop_questions() + self.fix_questions()
        for q in out:
            q.waiting = self.waiting(q)
            q.cheap = self.cheap(q, why)
        return sorted(out, key=lambda q: -q.cheap)

    def touched(self, q: Question, n: int) -> int:
        """How many of the first ``n`` findings name this question's nets or connector."""
        if q.kind == "enclosure":
            return 0
        nets, refs = set(q.nets), set(q.refs) if q.kind == "connector" else set()
        rows = [f for f in self.run.rows if n > TOP or not f.folded][:n]
        return sum(bool(nets & (at := self.run.about(f))[0] or refs & at[1]) for f in rows)

    def cheap(self, q: Question, why: dict[str, str]) -> float:
        """Findings touched and checks that would get their input, without running anything."""
        ctx, cover, on = self.ctx, self.run.coverage, 0
        roles = {r for a in q.answers for r in a.patch.get("roles", {}).values()}
        if "ground" in roles and not ctx.ground_nets:
            on += 5
        if roles & FAST_ROLES and not any(r.role in FAST_ROLES for r in ctx.roles.values()):
            on += 4
        if "switch_node" in roles and ctx.role(q.nets[0]) != "switch_node":
            on += (cover.get("hot_loop") != "ran") + (cover.get("switch_node") != "ran") + 1
        if any(why.get(n) == "pour" for n in q.nets):
            on += 2
        if q.kind == "connector" and not ctx.cable_refs:
            on += 1
        return 2 * len(q.waiting) + (self.touched(q, TOP) + self.touched(q, TOUCH_TOP) + on) * (0.1 + q.doubt)  # a guess that is surely right is no use asking about


# ---- choosing -------------------------------------------------------------------------------------------


def _why(q: Question, touched: int) -> str:
    if q.kind == "loop":
        if "The tool reads the switched current" in q.text:  # asked because a fix waits, not for its length
            return "The fix for this finding waits for this."
        return "Every fix for this loop depends on the path being right."
    if q.waiting and q.kind in ("grounds", "load"):
        return f"The fix for {len(q.waiting)} of your top {TOP} findings waits for this."
    if q.safety:
        return "Nothing is suggested across this gap until you confirm it."
    if touched:
        return f"{touched} of your top {TOP} findings rest{'s' if touched == 1 else ''} on this."
    if q.switched_on:
        return f"{q.switched_on} check{'s have' if q.switched_on > 1 else ' has'} too little to look at while this is unknown."
    if q.change:
        return f"Up to {q.change} finding{'s' if q.change > 1 else ''} could enter or leave your top {TOP}, depending on this."
    return "There was no time to work out how much depends on this."


@dataclass
class Result:
    """``state``: "question", "done" (nothing left that would change the top five), "waiting" (only questions
    you put off) or "unfinished" (the time ran out before every candidate was tried and none so far matters)."""

    state: str
    question: Question | None
    message: str
    unconfirmed: int
    ranked: list[Question] = field(default_factory=list)  # private, best first
    candidates: list[Question] = field(default_factory=list)  # private, all that were not put off, tried or not
    base: Run | None = None
    untried: int = 0
    seconds: float = 0.0

    def to_dict(self) -> dict:
        return {"state": self.state, "question": self.question.to_dict() if self.question else None, "message": self.message, "unconfirmed": self.unconfirmed}


def _unconfirmed(run: Run, setup: Setup) -> int:
    return sum(1 for n, r in run.ctx.roles.items() if (r.role != "ground" or r.source != "name") and n not in setup.roles)


def next_question(board: Board | Engine, setup: Setup, later: set[str] = frozenset(), limit_s: float = TIME_LIMIT_S, stop=None, base: Run | None = None) -> Result:
    """The question to ask now. ``later``: ids of questions put off in this session. ``stop``: a function that
    says the search is no longer wanted (``OutOfTime`` is then raised from the first run, else the search ends).
    ``base``: ``Engine.run(setup)`` if the caller has it; it is not counted in the time limit."""
    eng = board if isinstance(board, Engine) else Engine(board)
    base = base or eng.run(setup, stop=stop)
    t0 = time.perf_counter()
    deadline = t0 + limit_s
    pick = _Collector(base, setup)
    all_ = pick.questions()
    todo = [q for q in all_ if q.id not in later]
    tried: list[Question] = []
    late = False
    for i, q in enumerate(todo):
        if i >= SHORTLIST and any(x.change for x in tried):
            break
        try:
            _try(eng, base, setup, q, deadline, stop)
        except OutOfTime:
            late = True
        if q.tried:
            tried.append(q)
        if late:
            break
    untried = [q for q in todo if q.tried < q.to_try] if late else []
    # as long as some answer changes the top five, a question that only switches checks on may come first
    ranked = sorted([q for q in tried if q.score], key=lambda q: (-q.score, -q.cheap)) if any(q.change or q.waiting for q in tried) else []
    n = _unconfirmed(base, setup)
    nets = f"{n} net{'s are' if n != 1 else ' is'} still unconfirmed."
    out = Result("question", None, "", n, ranked, todo, base, len(untried), 0.0)
    if not ranked and untried and untried[0].cheap >= 0.5:
        out.ranked = ranked = untried[:SHORTLIST]  # the cheap count has to do
    if ranked:
        out.question = ranked[0]
        out.question.why = _why(out.question, pick.touched(out.question, TOP))
    elif untried:
        out.state, out.message = "unfinished", f"There was no time to try {len(untried)} more question{'s' if len(untried) != 1 else ''}. {nets}"
    elif len(todo) < len(all_):
        k = len(all_) - len(todo)
        out.state, out.message = "waiting", f"{k} question{'s' if k != 1 else ''} put off for later. {nets}"
    else:
        out.state, out.message = "done", f"Nothing else I could ask would change your top five findings. {nets}"
    out.seconds = time.perf_counter() - t0
    return out


def _try(eng: Engine, base: Run, setup: Setup, q: Question, deadline: float, stop) -> None:
    """Fill in the question's score. If the time runs out part-way, what was tried counts."""
    key = (json.dumps([setup.to_dict(), asked_of(setup)], sort_keys=True, default=str), q.id)
    if key in eng._scores:
        q.score, q.change, q.switched_on, q.tried, changes = eng._scores[key]
        for a in q.answers:
            a.changes = changes.get(a.id)
        return
    score = float(len(q.waiting))  # any answer settles these
    for a in sorted((a for a in q.answers if a.plausible), key=lambda a: -a.likelihood):
        run = eng.run(patched(setup, a.patch, base.ctx), base, deadline, stop)
        change, on = _change(base, run), _checks_on(base, run)
        q.change, q.switched_on = max(q.change, change), max(q.switched_on, on)
        score += a.likelihood * (change + on)
        a.changes = _changes(base, run)
        q.tried += 1
        q.score = score
    eng._scores[key] = (q.score, q.change, q.switched_on, q.tried, {a.id: a.changes for a in q.answers})


# ---- the few open questions --------------------------------------------------------------------------------


@dataclass
class Open:
    """At most MAX_OPEN questions, the one whose answers change the main list most first. ``state`` and ``message``
    as in ``Result``; with questions to show the state is "question"."""

    state: str
    questions: list[Question]
    message: str
    setup: Setup
    base: Run
    seconds: float = 0.0

    def to_dict(self) -> dict:
        """Each answer also carries ``changes``: {"enter": [titles], "leave": [titles], "text"}, or None if there was no
        time to try it. "Not sure" and "Later" change nothing."""
        rows = []
        for q in self.questions:
            by_id = {a.id: a.changes for a in q.answers}
            d = q.to_dict()
            d["answers"] = [{**a, "changes": by_id.get(a["id"])} for a in d["answers"]]
            rows.append({**d, "waiting": q.waiting})
        return {"state": self.state, "questions": rows, "message": self.message}

    def answer(self, question_id: str, answer_id: str, at: float | None = None) -> Setup:
        """The setup with this answer in it: save it with ``project.save_setup`` and analyse again."""
        q = next((q for q in self.questions if q.id == question_id), None)
        if q is None:
            raise ValueError("that question is not open")
        return answer(self.base.ctx, self.setup, q, answer_id, at)


def open_questions(board: Board | Engine, setup: Setup, later: set[str] = frozenset(), limit_s: float = TIME_LIMIT_S, stop=None, base: Run | None = None,
                   budget: int = MAX_OPEN) -> Open:
    """The questions to show now, ``budget`` at most. Arguments as for ``next_question``. With ``limit_s=0`` no answer is
    tried and the order is a rough count, which takes no time. A question whose answers leave the main list as it is
    is not shown, nor one there was no time to try, unless an entry of the main list waits for it."""
    r = next_question(board, setup, later, limit_s, stop, base)
    look = _Collector(r.base, setup)

    def worth(q: Question) -> float:
        return len(q.waiting) + sum(a.likelihood * max(len(a.changes["enter"]), len(a.changes["leave"])) for a in q.answers if a.changes)  # in a full list, one entry for another is one change

    rows = [q for q in r.candidates if worth(q) >= WORTH - 1e-9]
    rows.sort(key=lambda q: (-worth(q), -(q.score or 0.0), -q.cheap))
    # a question about a loop takes a place in the main list, so it is always one of the few
    first = [q for q in rows if q.kind == "loop"][:1]
    picked = []
    for q in rows:
        if len(picked) + len(first) >= budget:
            break
        if q.kind != "loop" and not (q.nets and any(set(q.nets) & set(p.nets) and q.kind == p.kind for p in picked)):
            picked.append(q)
    out = sorted(first + picked, key=rows.index)[:budget]
    for q in out:
        q.why = _why(q, look.touched(q, TOP))
    state, message = "question" if out else r.state, "" if out else r.message
    if not out and state == "question":  # what is left would only switch checks on
        state, message = "done", f"Nothing else I could ask would change your top five findings. {r.unconfirmed} net{'s are' if r.unconfirmed != 1 else ' is'} still unconfirmed."
    return Open(state, out, message, copy.deepcopy(setup), r.base, r.seconds)


# ---- answers and undo --------------------------------------------------------------------------------------


def asked_of(setup: Setup) -> dict[str, dict]:
    return setup.asked or {}


def signature(ctx: Context, net: str | None = None, ref: str | None = None) -> str:
    """What a net or connector is connected to. "Not sure" holds until this changes."""
    if net is not None:
        rows = sorted(f"{p.footprint}.{p.number}:{p.pinfunction}" for p in ctx.pads_by_net.get(net, []))
    else:
        rows = sorted(f"{p.number}:{p.net}" for fp in ctx.board.footprints if fp.ref == ref for p in fp.pads)
    return hashlib.sha1("|".join(rows).encode()).hexdigest()[:12]


def patched(setup: Setup, patch: dict, ctx: Context | None = None) -> Setup:
    """A copy of ``setup`` with an answer in it. ``setup`` itself is not touched. An answer about a loop needs ``ctx``."""
    new = copy.deepcopy(setup)
    if only := {k: patch[k] for k in ("isolation", "grounds", "loads") if k in patch}:  # kept nowhere but with the answers
        new.asked = {**asked_of(new), "#try": {"kind": next(iter(only)), "answer": "", "set": copy.deepcopy(only)}}
    return _apply(new, patch, ctx)


_SAY = {"confirm": loops.confirm, "fine": loops.fine, "reject": loops.reject}


def _apply(setup: Setup, patch: dict, ctx: Context | None) -> Setup:
    """Only that one loop is touched: what was said about others meanwhile stays."""
    patch = copy.deepcopy(patch)
    if loop := patch.pop("loop", None):
        setup.loops = loops.dump_loops(_SAY[loop["say"]](ctx, loops.load_loops(setup.loops), loop["id"]))
    return apply_patch(setup, patch)


def _loop_item(setup: Setup, loop_id: str) -> dict | None:
    return copy.deepcopy(next((i for i in loops.load_loops(setup.loops) if i["id"] == loop_id), None))


_FIELDS = ("roles", "connectors")
_WHOLE = ("stackup", "enclosure")


def answer(ctx: Context, setup: Setup, q: Question, answer_id: str, at: float | None = None) -> Setup:
    """A new setup with this answer recorded. Roles set here are the user's: they override every rule.
    "Later" changes nothing: keep the question's id in memory and pass it to ``next_question``. ``setup`` may be newer
    than the one the question was made for."""
    if answer_id == LATER:
        return copy.deepcopy(setup)
    a = next((a for a in q.answers if a.id == answer_id), None)
    if a is None and answer_id != UNSURE:
        raise ValueError(f"unknown answer {answer_id!r}")
    patch = a.patch if a else {}
    if no := refused_roles(ctx.board, patch.get("roles", {})):  # the question stays open
        raise ValueError(f"This answer was not taken over: {next(iter(no.values()))}. Please look again and choose another answer.")
    if (g := patch.get("grounds")) and g["joined"] and (no := no_joint(ctx.board, g["nets"])):
        raise ValueError(f"This answer was not taken over: {no}.")
    before: dict = {f: {k: getattr(setup, f).get(k) for k in patch[f]} for f in _FIELDS if f in patch}
    before |= {f: copy.deepcopy(getattr(setup, f)) for f in _WHOLE if f in patch}
    new = _apply(copy.deepcopy(setup), patch, ctx)
    if "loop" in patch:
        before["loop"], after = _loop_item(setup, patch["loop"]["id"]), _loop_item(new, patch["loop"]["id"])
        patch = {"loop": {**patch["loop"], "item": after}}
    entry = {"kind": q.kind, "subject": q.subject, "text": q.text, "answer": answer_id, "label": a.label if a else "Not sure", "at": time.time() if at is None else at,
             "nets": {n: signature(ctx, net=n) for n in q.nets}, "refs": {r: signature(ctx, ref=r) for r in q.refs},
             "set": copy.deepcopy(patch), "before": before}
    new.asked = {**copy.deepcopy(asked_of(setup)), q.id: entry}
    return new


def undo(setup: Setup, question_id: str) -> Setup:
    """The setup as it was before that answer. What you changed by hand since then stays."""
    new = copy.deepcopy(setup)
    entry = asked_of(new).get(question_id)
    if entry is None:
        raise ValueError("that question has no answer to undo")
    for f in _FIELDS:
        now = getattr(new, f)
        for k, old in entry["before"].get(f, {}).items():
            if now.get(k) != entry["set"][f][k]:
                continue
            if old is None:
                now.pop(k)
            else:
                now[k] = old
    for f in _WHOLE:
        if f in entry["before"] and getattr(new, f) == entry["set"][f]:
            setattr(new, f, entry["before"][f])
    if loop := entry["set"].get("loop"):
        if _loop_item(new, loop["id"]) == loop.get("item"):  # else you changed it yourself since
            old = entry["before"].get("loop")
            items = [i for i in loops.load_loops(new.loops) if i["id"] != loop["id"]] + ([old] if old else [])
            new.loops = loops.dump_loops(items) if items else {}
    new.asked = {k: v for k, v in asked_of(new).items() if k != question_id}
    return new


def effect(before: list, after: list, waived: set[str] = frozenset()) -> dict:
    """What an answer did to the main list, once it is given: {"added", "gone", "noted", "changed", "fixes", "first", "text"}.
    Takes findings as objects or dicts. ``noted``: entries that are still true but are only notes now. ``fixes``: findings
    of the main list that offer a fix (``preview``) and did not before; without previews, those whose fix waited."""
    get = _get

    def main(fs) -> dict:
        out: dict = {}
        for f in fs:  # the first one of an entry stands for it
            if get(f, "list") == "main" and not get(f, "merged_into") and get(f, "id") not in waived:
                out.setdefault(row_id(f), f)
        return out

    title = row_title
    members = lambda f: {m["id"] for m in get(f, "group").get("members", [])} | {get(f, "id"), *(get(f, "entry") or {}).get("parts", [])}  # noqa: E731
    a, b, still = main(before), main(after), {get(f, "id") for f in after}
    added, left = [i for i in b if i not in a], [f for i, f in a.items() if i not in b]
    noted = sum(bool(members(f) & still) for f in left)
    gone, changed = len(left) - noted, sum(i in a and title(a[i]) != title(f) for i, f in b.items())

    def ready(fs) -> set[str]:
        shown = [f for f in fs if get(f, "list") == "main" and get(f, "id") not in waived]
        if any(isinstance(f, dict) and "preview" in f for f in fs):
            return {get(f, "id") for f in shown if get(f, "preview")}
        return {get(f, "id") for f in shown if not get(f, "extra").get("fix_waits_for")}

    known = {get(f, "id") for f in before}
    fixes = len((ready(after) - ready(before)) & known)
    count = lambda n, what: f"{n} {what}{'' if n == 1 else 's'}"  # noqa: E731
    bits = [t for n, t in ((len(added), f"{count(len(added), 'finding')} added"), (gone, f"{count(gone, 'finding')} gone"), (noted, f"{noted} moved to the notes"),
                           (changed, f"{count(changed, 'finding')} changed"), (fixes, f"{count(fixes, 'fix').replace('fixs', 'fixes')} now offered")) if n]
    text = ", ".join(bits) + "." if bits else "Nothing changed in the main list."
    first = next(iter(b.values()), None)
    was = next(iter(a.values()), None)
    if first is not None and (was is None or get(first, "id") != get(was, "id")):
        text += f" New first: {title(first).rstrip('.')}{'' if title(first).endswith('?') else '.'}"
    return {"added": len(added), "gone": gone, "noted": noted, "changed": changed, "fixes": fixes, "first": get(first, "id") if first is not None else None, "text": text}
