"""Per-project setup the board file cannot hold, kept in a sidecar JSON next to the board.

``<board>.emc-advisor.json`` stores what the user confirmed: net roles, the stackup
choice, which connectors carry cables, the enclosure, rough edge rates and the fab
build whose published rules fixes must pass. The board file itself is never written.
"""

from __future__ import annotations

import copy
import glob
import json
import math
import os
import re
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from pathlib import Path

SIDECAR_SUFFIX = ".emc-advisor.json"
SCHEMA = 1
CONNECTOR_KINDS = ("cable", "board_to_board", "none")
ENCLOSURES = ("unknown", "none", "plastic", "metal")


@dataclass
class Setup:
    roles: dict[str, str] = field(default_factory=dict)  # net -> role confirmed by the user
    stackup: dict = field(default_factory=dict)  # {"source": "preset"|"board"|"custom", "preset": id, "dielectrics": [...]}
    connectors: dict[str, str] = field(default_factory=dict)  # footprint ref -> cable | board_to_board | none
    enclosure: str = "unknown"
    edge_ns: dict[str, float] = field(default_factory=dict)  # role -> 10-90 % edge time
    confirmed: dict[str, float] = field(default_factory=dict)  # step -> unix time ("roles", "stackup", "outside")
    waivers: dict[str, dict] = field(default_factory=dict)  # finding id -> {reason, at, title, check}
    accepted: list[str] = field(default_factory=list)  # finding ids whose fix is in the batch
    choices: dict[str, int] = field(default_factory=dict)  # finding id -> chosen variant of its fix
    densities: dict[str, dict] = field(default_factory=dict)  # finding id -> {"mm", "vias"}: denser ground stitching than the rule of thumb asks for, and how many vias the page showed for it
    via_spots: dict[str, list] = field(default_factory=dict)  # signal via uuid -> [x, y] you dragged its ground via to
    parts: dict = field(default_factory=dict)  # "gnd_via": {size, drill}; "stitch_cap": {lib_id, value, footprint}
    fab_build: str = ""  # the fab build whose published rules every fix must pass; "": not checked against a fab
    loops: dict = field(default_factory=dict)  # what you said about the hot loops, as loops.dump_loops writes it
    loop_notes: list[dict] = field(default_factory=list)  # moves tried on a loop and kept: {id, loop, title, text, moves, at}
    loops_left: dict[str, str] = field(default_factory=dict)  # part whose loop is not known -> the reason you left it at that
    asked: dict[str, dict] = field(default_factory=dict)  # question id -> your answer, as questions.answer writes it
    batches: list[dict] = field(default_factory=list)  # applied batches, newest last
    # stitching capacitors on board and schematic, as stitch_caps.new_state writes it. Only ``save_caps`` changes it
    stitch_caps: dict = field(default_factory=dict)
    guides: list[str] = field(default_factory=list)  # ids of the reroute guide lines this tool drew in KiCad. Only ``save_guides`` changes it

    partial = False  # not saved: the file held something that could not be read when this was loaded. It may be readable again by the time this is saved

    def to_dict(self) -> dict:
        return {"schema": SCHEMA, **asdict(self)}


def sidecar_path(board_path: str | Path) -> Path:
    p = Path(board_path)
    return p.with_name(p.stem + SIDECAR_SUFFIX)


def known_build(build) -> bool:
    from .fab_rules import list_builds

    return isinstance(build, str) and build in {b["id"] for b in list_builds()}


def _read(p: Path) -> tuple[dict, str]:
    """(what the setup file holds, why it cannot be used as it is or ""). {} without a file."""
    twice: list[str] = []

    def pairs(ps: list) -> dict:
        d = dict(ps)
        if len(d) < len(ps):  # both sides of a merge: only the last one would count
            twice.append(next(k for k, _ in ps if [x for x, _ in ps].count(k) > 1))
        return d

    try:
        data = json.loads(p.read_bytes().decode("utf-8"), object_pairs_hook=pairs)
    except FileNotFoundError:
        return {}, ""
    except OSError as e:
        return {}, e.strerror or type(e).__name__
    except UnicodeDecodeError:
        return {}, "it is not UTF-8 text"
    except (ValueError, RecursionError) as e:
        return {}, f"it is not valid JSON: {e}"
    if not isinstance(data, dict):
        return {}, "it holds no setup"
    return data, f'"{twice[0]}" is in it twice' if twice else ""


def load_setup(board_path: str | Path) -> Setup:
    """What the user confirmed. A file that cannot be used counts as empty here; ``setup_notes`` says so, and it is kept when the next answer is saved."""
    data, why = _read(sidecar_path(board_path))
    s = _setup(data)
    s.partial = bool(why or _lost(data, s))
    return s


def _lost(data: dict, s: Setup) -> list[str]:
    """What is in the file but not, or not as it is there, in the setup made from it."""
    now = {"schema": SCHEMA, **vars(s)}
    return [k for k, v in data.items() if k not in now or now[k] != v]


def _setup(data: dict) -> Setup:
    s = Setup()
    for k in ("roles", "stackup", "connectors", "edge_ns", "confirmed", "waivers", "choices", "densities", "via_spots", "parts", "loops", "loops_left", "stitch_caps"):
        if isinstance(data.get(k), dict):
            setattr(s, k, data[k])
    s.roles = {k: v for k, v in s.roles.items() if isinstance(v, str)}
    if isinstance(data.get("asked"), dict):
        s.asked = {k: v for k, v in data["asked"].items() if isinstance(v, dict) and all(isinstance(v.get(x), str) for x in ("kind", "answer"))}
    number = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)  # noqa: E731
    s.densities = {k: v for k, v in s.densities.items() if isinstance(v, dict) and number(v.get("mm")) and number(v.get("vias"))}
    if isinstance(data.get("accepted"), list):
        s.accepted = [x for x in data["accepted"] if isinstance(x, str)]
    if isinstance(data.get("guides"), list):
        s.guides = [x for x in data["guides"] if isinstance(x, str)]
    if isinstance(data.get("loop_notes"), list):
        s.loop_notes = [x for x in data["loop_notes"] if isinstance(x, dict) and all(isinstance(x.get(k), str) for k in ("id", "loop", "text"))]
    if isinstance(data.get("batches"), list):
        s.batches = [x for x in data["batches"] if isinstance(x, dict)]
    if data.get("enclosure") in ENCLOSURES:
        s.enclosure = data["enclosure"]
    if data.get("fab_build") and known_build(data["fab_build"]):
        s.fab_build = data["fab_build"]  # one that is no longer known means "not checked", never a pass
    s.connectors = {k: v for k, v in s.connectors.items() if v in CONNECTOR_KINDS}
    return s


KEPT = ".emc-advisor.kept-"  # <board>.emc-advisor.kept-<time>.json: an earlier setup file that could not be used as it was


def _unusable(p: Path) -> tuple[str, bool]:
    """(why saving would lose something that is in this file or "", whether none of it can be used)."""
    try:
        st = p.stat()
    except OSError:
        return "", False
    return _judged(p, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


@lru_cache(maxsize=4)
def _judged(p: Path, *_stamp: int) -> tuple[str, bool]:
    """Asked with every status request, and the file can hold megabytes of roll back records."""
    data, why = _read(p)
    if why:
        return why, not data
    lost = _lost(data, _setup(data))
    return f"this version cannot use its {', '.join(json.dumps(k) for k in lost[:4])}" if lost else "", False


def setup_notes(board_path: str | Path) -> list[dict]:
    """Warnings for the page: a setup file that cannot be used, and earlier ones that were kept for that reason. Only reads."""
    p, out = sidecar_path(board_path), []
    why, whole = _unusable(p)
    if why:
        out.append({"code": "setup_unusable", "severity": "error", "message": f"{p.name}, with your answers about this board, {'cannot be read' if whole else 'cannot all be used'}: {why}. "
                    f"{'None of it' if whole else 'That part'} counts for now. The file is as it was.",
                    "action": "Mend it, for example from git, and analyse again. If you answer something first, it is kept under another name and a new one is started."})
    if kept := sorted(f.name for f in p.parent.glob(f"{glob.escape(Path(board_path).stem)}{KEPT}*.json")):
        out.append({"code": "setup_kept", "severity": "error", "message": f"An earlier setup file could not be used as it was, so it was kept as {', '.join(kept)}. Your waivers, answers and what a roll back needs may be in it.",
                    "action": "Take over what you need, then delete it or move it away."})
    return out


def _keep(p: Path, partial: bool) -> None:
    """Before ``p`` is replaced: if that would lose anything in it, or what replaces it was loaded without all of it (``partial``), give the old file another name. That works for one that cannot be read, too."""
    if not p.exists() or not (partial or _unusable(p)[0]):
        return
    base, k = p.name.removesuffix(SIDECAR_SUFFIX) + KEPT + time.strftime("%Y%m%d-%H%M%S"), 1
    to = p.with_name(f"{base}.json")
    while to.exists():
        k += 1
        to = p.with_name(f"{base}-{k}.json")
    os.rename(p, to)


def chosen_parts(board_path: str | Path) -> dict:
    """The via size and stitching cap you picked for this board's fixes ({} if none)."""
    return load_setup(board_path).parts


_SAVING = threading.Lock()


def save_setup(board_path: str | Path, setup: Setup) -> Path:
    """Write it, with the capacitors and guide lines as the file has them: they are kept up to date in the background, and an answer that was
    being worked out meanwhile must not put back how they were."""
    with _SAVING:
        kept = load_setup(board_path)
        setup.stitch_caps, setup.guides = kept.stitch_caps, kept.guides
        setup.partial |= kept.partial
        return _save(board_path, setup)


def save_caps(board_path: str | Path, caps: dict) -> Path:
    """Write the state of the stitching capacitors and leave everything else as it is."""
    with _SAVING:
        setup = load_setup(board_path)
        setup.stitch_caps = caps
        return _save(board_path, setup)


def save_guides(board_path: str | Path, ids: list[str]) -> None:
    """Write the ids of our guide lines and leave everything else as it is."""
    with _SAVING:
        setup = load_setup(board_path)
        if setup.guides != ids:
            setup.guides = ids
            _save(board_path, setup)


def save_loops(board_path: str | Path, change) -> dict:
    """Let ``change`` make new loop items from the saved ones, and write them; everything else stays."""
    from .loops import dump_loops, load_loops

    with _SAVING:
        setup = load_setup(board_path)
        setup.loops = dump_loops(change(load_loops(setup.loops)))
        _save(board_path, setup)
        return setup.loops


def _save(board_path: str | Path, setup: Setup) -> Path:
    p = sidecar_path(board_path)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".emc-advisor-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        d = setup.to_dict()
        # what a roll back needs is thousands of coordinates: one line per batch, the rest readable
        line = lambda b: json.dumps(b, sort_keys=True, separators=(",", ":"))  # noqa: E731
        batches, caps = ",\n    ".join(map(line, d.pop("batches"))), line(d.pop("stitch_caps"))
        rest = json.dumps(d, indent=2, sort_keys=True)
        f.write(f'{rest[:-2]},\n  "stitch_caps": {caps},\n  "batches": [{batches}]\n}}\n')
    try:
        _keep(p, setup.partial)
        os.replace(tmp, p)
        setup.partial = False
    except OSError:
        os.unlink(tmp)
        raise
    return p


def apply_patch(setup: Setup, patch: dict) -> Setup:
    """Merge a partial update from the web view into ``setup``."""
    from .roles import ROLES

    if "roles" in patch:
        for net, role in patch["roles"].items():
            if role is None:
                setup.roles.pop(net, None)
            elif role in ROLES:
                setup.roles[net] = role
    if "stackup" in patch and isinstance(patch["stackup"], dict):
        setup.stackup = patch["stackup"]
    if "connectors" in patch:
        for ref, kind in patch["connectors"].items():
            if kind is None:
                setup.connectors.pop(ref, None)
            elif kind in CONNECTOR_KINDS:
                setup.connectors[ref] = kind
    if patch.get("enclosure") in ENCLOSURES:
        setup.enclosure = patch["enclosure"]
    if "edge_ns" in patch:
        for role, ns in patch["edge_ns"].items():
            if ns is None:
                setup.edge_ns.pop(role, None)
            elif isinstance(ns, (int, float)) and 0.01 <= ns <= 10000:
                setup.edge_ns[role] = float(ns)
    if "fab_build" in patch:
        if patch["fab_build"] and not known_build(patch["fab_build"]):
            raise ValueError(f"there is no fab build called {patch['fab_build']!r}")
        setup.fab_build = patch["fab_build"] or ""
    for step in patch.get("confirm", []) or []:
        if step in ("roles", "stackup", "outside"):
            setup.confirmed[step] = time.time()
    for step in patch.get("unconfirm", []) or []:
        setup.confirmed.pop(step, None)
    return setup


def isolation_answer(setup: Setup) -> dict | None:
    """What you said about circuits that may be isolated: {"joined": bool, "returns": [[net, ...], ...]}."""
    said = (e.get("set") for e in setup.asked.values() if e.get("kind") == "isolation")
    return next((s["isolation"] for s in said if isinstance(s, dict) and isinstance(s.get("isolation"), dict)), None)


def says_joined(setup: Setup, returns: list[list[str]]) -> bool:
    """Did you say that just these circuits may be connected? An answer about other grounds does not count."""
    return any(_circuits(one.get("returns")) == _circuits(returns) for one in _joined(setup))


def _joined(setup: Setup) -> list[dict]:
    """Your answers that circuits may be connected."""
    said = (e.get("set") for e in setup.asked.values())
    return [s["isolation"] for s in said if isinstance(s, dict) and isinstance(s.get("isolation"), dict) and s["isolation"].get("joined") is True]


def _known_between(iso, a: int, b: int) -> dict | None:
    """The entry of ``iso.known`` for a part made to separate these two circuits."""
    for k in getattr(iso, "known", ()):
        x, y = (set(g) for g in k["domains"])
        if a in x and b in y or b in x and a in y:
            return k
    return None


def settle(ctx, setup: Setup) -> None:
    """Take your answers about circuits, grounds and connectors into the context. An answer may take a finding away or make a
    fix stricter; it never unlocks a fix that the board file itself speaks against. "They may be connected" joins two circuits
    only where nothing but the wiring hinted at a gap. With a part between them that is made to separate circuits they stay
    apart for every fix, and ``ctx.isolation.overruled`` says so."""
    iso, said = ctx.isolation, answered_facts(setup)
    group, against = list(range(len(iso.domains))), []
    for one in _joined(setup):
        ends = [{iso.domain_of(n) for n in r} - {None} for r in _circuits(one.get("returns"))]
        if len(ends) < 2 or not all(ends):
            continue  # the circuits have changed since: the answer was about others
        for i, x in enumerate(ends):
            for y in ends[i + 1:]:
                for a, b in ((a, b) for a in x for b in y if a != b):
                    if k := _known_between(iso, a, b):
                        k["joined"] = True
                        against += k["parts"][:1]
                    elif not any(_known_between(iso, c, d) for c in range(len(group)) if group[c] == group[a] for d in range(len(group)) if group[d] == group[b]):
                        group = [group[a] if g == group[b] else g for g in group]
    keep = sorted(set(group))
    if len(group) and len(keep) < 2:
        iso = type(iso)()
    elif len(keep) < len(group):
        iso = copy.copy(iso)
        at = lambda ds: tuple(sorted({keep.index(group[d]) for d in ds}))  # noqa: E731
        iso.domains = [set().union(*(d for d, g in zip(ctx.isolation.domains, group) if g == k)) for k in keep]
        iso.returns = [sorted({n for r, g in zip(ctx.isolation.returns, group) if g == k for n in r})[:3] for k in keep]
        iso.straddlers = [replace(x, domains=at(x.domains)) for x in iso.straddlers if len(at(x.domains)) > 1]
        if getattr(iso, "known", None):
            iso.known = [{**k, "domains": [list(at(g)) for g in k["domains"]]} for k in iso.known]
    if against:
        parts = " and ".join(dict.fromkeys(against))
        iso.overruled = (f"You said these circuits may be connected. {parts} {'are parts' if ' and ' in parts else 'is a part'} made to separate circuits, "
                         "so the tool still adds nothing across or near the gap")
    ctx.isolation = iso
    ctx.joined_grounds = {g for g in said["joined"] if not iso.crosses(g) and not no_joint(ctx.board, g)}
    ctx.apart_grounds, ctx.loads = said["apart"], said["loads"]


JOINT_OHM = 10.0  # own choice, as for circuits: up to here a resistor joins two grounds; one of 10 M only bleeds charge


def no_joint(board, nets) -> str:
    """Why these nets cannot be one ground, or "": the board file shows no direct joint between them. A capacitor or a
    large resistor between two grounds is there because they are apart."""
    from .board import net_bridges, not_fitted, parse_ohms
    from .roles import part_kind

    nets = sorted(nets)
    group = {n: n for n in nets}

    def join(ns):
        ns = [n for n in ns if n in group]
        for n in ns[1:]:
            old, new = group[n], group[ns[0]]
            for k in group:
                group[k] = new if group[k] == old else group[k]

    for b in net_bridges(board):
        join(b.nets)
    for fp in board.footprints:
        ends, kind = sorted({p.net for p in fp.pads if p.net in group}), part_kind(fp)
        if len(ends) == 2 and not not_fitted(fp) and (kind in ("L", "FB") or kind == "R" and (ohm := parse_ohms(fp.value)) is not None and ohm <= JOINT_OHM):
            join(ends)
    if len(set(group.values())) < 2:
        return ""
    names = " and ".join(n.rsplit("/", 1)[-1] for n in nets)
    return f"the board file joins {names} nowhere. If they are one ground, join them in the schematic first. Until then the tool adds nothing between them"


SUPPLY_PIN = re.compile(r"^(?:[A-Z]{0,4}V(?:DD|CC|IN|BAT|BUS|SYS)\w*|VS|VM\d?|V\+|IOVDD\w*)$", re.I)
GROUND_PIN = re.compile(r"^(?:[A-Z]{0,2}GND\w*|GROUND|VSS\w*|EP|EPAD)$", re.I)
RAIL_PINS = 3  # own choice: a net on this many supply (or ground) pins of chips is that supply (or ground)


_VALVE_END = re.compile(r"^(?:D|DRAIN|S|SOURCE|C|COLLECTOR|E|EMITTER)\d*$", re.I)


def _switched(pads, fps: dict, part_kind, role: str) -> tuple[str, str] | None:
    """(transistor, winding or inductor) where a net joins a transistor's main current to a coil. A radio stage has a choke
    too, so with an inductor "radio" stays possible; with a transformer it does not."""
    ends = [p for p in pads if p.footprint in fps]
    valve = next((p.footprint for p in ends if part_kind(fps[p.footprint]) == "Q" and _VALVE_END.match(p.pinfunction or "")), None)
    coil = next((p.footprint for p in ends if part_kind(fps[p.footprint]) in (("T",) if role == "rf" else ("T", "L"))), None)
    return (valve, coil) if valve and coil else None


def refused_roles(board, user: dict[str, str]) -> dict[str, str]:
    """{net: why the board file rules out what you said it is}. Only what the pins leave no doubt about."""
    from .roles import _usb_pin, is_connector, is_ic, part_kind, part_words

    fps, out = {fp.ref: fp for fp in board.footprints}, {}
    chips, plugs = {r for r, fp in fps.items() if is_ic(fp)}, {r: {*part_words(fp.value), *part_words(fp.lib_id)} for r, fp in fps.items() if is_connector(fp)}
    usb, audio = {r: fps[r] for r, words in plugs.items() if "usb" in words}, {r for r, words in plugs.items() if words & {"audio", "trs", "trrs", "xlr"}}
    pads: dict[str, list] = {n: [] for n in user}
    for p in board.pads:
        if p.net in pads:
            pads[p.net].append(p)
    pin = lambda p: re.sub(r"~\{([^}]*)\}", r"\1", p.pinfunction or "")  # noqa: E731
    listed = lambda ps: ", ".join(f"{p.footprint}.{pin(p) or p.number}" for p in ps[:3])  # noqa: E731
    for net, role in user.items():
        on = [p for p in pads[net] if p.footprint in chips]
        ground = {(p.footprint, p.number): p for p in on if GROUND_PIN.match(pin(p))}
        supply = {(p.footprint, p.number): p for p in on if (p.footprint, p.number) not in ground and (p.pintype == "power_in" or SUPPLY_PIN.match(pin(p)))}
        name = net.rsplit("/", 1)[-1]
        feeds = RAIL_PINS if role == "switch_node" else 2  # the high side of a gate driver has supply pins that swing with the switch node
        if len(supply) >= feeds and len(supply) > len(ground) and role != "power":
            out[net] = f"{name} feeds {len(supply)} supply pins ({listed(list(supply.values()))}), so it is a supply"
        elif len(ground) >= RAIL_PINS and len(ground) > len(supply) and role != "ground":
            out[net] = f"{name} is on {len(ground)} ground pins ({listed(list(ground.values()))}), so it is a ground"
        elif role != "fast_digital" and _usb_pin([p for p in pads[net] if p.footprint in usb], usb):
            out[net] = f"{name} is a data line of the USB connector {next(p.footprint for p in pads[net] if p.footprint in usb)}, so the advice for USB lines stays"
        elif role not in ("switch_node", "power", "ground") and (coil := _switched(pads[net], fps, part_kind, role)):
            out[net] = f"{name} joins the transistor {coil[0]} to {coil[1]}, so it carries switched current and is no signal"
        elif role in ("clock", "fast_digital", "rf") and (jack := next((p.footprint for p in pads[net] if p.footprint in audio), None)):
            out[net] = f"{name} is on the audio jack {jack}, so it is an audio line"
        elif role in ("switch_node", "gate_drive") and pads[net] and all(p.footprint not in fps or p.footprint in plugs or part_kind(fps[p.footprint]) in ("R", "C", "FB", "TP") for p in pads[net]):
            out[net] = f"nothing on {name} can switch it: only connectors, resistors and capacitors are on it"
        elif role == "ground" and supply and not ground:
            out[net] = f"{name} is on the supply pin {listed(list(supply.values()))}, so it is not a ground"
    return out


def answered_facts(setup: Setup) -> dict:
    """What your answers say that no other field holds: {"joined": {frozenset of ground nets}, "apart": the same,
    "loads": {connector: "motor" | "speaker" | "supply"}}."""
    out: dict = {"joined": set(), "apart": set(), "loads": {}}
    for e in setup.asked.values():
        s = e.get("set") if isinstance(e.get("set"), dict) else {}
        g, iso = s.get("grounds"), s.get("isolation")
        if isinstance(g, dict) and isinstance(g.get("nets"), list):
            out["joined" if g.get("joined") is True else "apart"].add(frozenset(map(str, g["nets"])))
        if isinstance(iso, dict):
            out["joined" if iso.get("joined") is True else "apart"].add(frozenset(n for r in _circuits(iso.get("returns")) for n in r))
        if isinstance(s.get("loads"), dict):
            out["loads"] |= {str(k): v for k, v in s["loads"].items() if v in ("motor", "speaker", "supply")}
    return out


def _circuits(returns) -> set[frozenset]:
    return {frozenset(r) for r in returns or [] if isinstance(r, (list, tuple))}


DECISIONS = ("accept", "unaccept", "waive", "unwaive")


def decide(setup: Setup, finding: dict, action: str, reason: str = "", variant: int | None = None) -> Setup:
    """Record a decision on a finding. Skips live only in the server's memory: they last
    until it is restarted or the finding is gone, so they are never written down."""
    fid = finding["id"]
    if variant is not None:
        setup.choices[fid] = int(variant)
    if action == "choose":
        return setup
    if action == "accept":
        if fid not in setup.accepted:
            setup.accepted.append(fid)
        setup.waivers.pop(fid, None)
    elif action == "unaccept":
        setup.accepted = [x for x in setup.accepted if x != fid]
    elif action == "waive":
        if not reason.strip():
            raise ValueError("a waiver needs a short reason")
        setup.waivers[fid] = {"reason": reason.strip()[:500], "at": time.time(), "title": finding.get("title", ""), "check": finding.get("check", "")}
        setup.accepted = [x for x in setup.accepted if x != fid]
    elif action == "unwaive":
        setup.waivers.pop(fid, None)
    else:
        raise ValueError(f"unknown action {action!r}")
    return setup
