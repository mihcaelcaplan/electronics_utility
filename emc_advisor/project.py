"""Per-project setup the board file cannot hold, kept in a sidecar JSON next to the board.

``<board>.emc-advisor.json`` stores what the user confirmed: net roles, the stackup
choice, which connectors carry cables, the enclosure, rough edge rates and the fab
build whose published rules fixes must pass. The board file itself is never written.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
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
    via_spots: dict[str, list] = field(default_factory=dict)  # signal via uuid -> [x, y] you dragged its ground via to
    parts: dict = field(default_factory=dict)  # "gnd_via": {size, drill}; "stitch_cap": {lib_id, value, footprint}
    fab_build: str = ""  # the fab build whose published rules every fix must pass; "": not checked against a fab
    loops: dict = field(default_factory=dict)  # what you said about the hot loops, as loops.dump_loops writes it
    loop_notes: list[dict] = field(default_factory=list)  # moves tried on a loop and kept: {id, loop, title, text, moves, at}
    loops_left: dict[str, str] = field(default_factory=dict)  # part whose loop is not known -> the reason you left it at that
    asked: dict[str, dict] = field(default_factory=dict)  # question id -> your answer, as questions.answer writes it
    batches: list[dict] = field(default_factory=list)  # applied batches, newest last

    def to_dict(self) -> dict:
        return {"schema": SCHEMA, **asdict(self)}


def sidecar_path(board_path: str | Path) -> Path:
    p = Path(board_path)
    return p.with_name(p.stem + SIDECAR_SUFFIX)


def known_build(build) -> bool:
    from .fab_rules import list_builds

    return isinstance(build, str) and build in {b["id"] for b in list_builds()}


def load_setup(board_path: str | Path) -> Setup:
    p = sidecar_path(board_path)
    if not p.exists():
        return Setup()
    try:
        data = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return Setup()
    s = Setup()
    for k in ("roles", "stackup", "connectors", "edge_ns", "confirmed", "waivers", "choices", "via_spots", "parts", "loops", "loops_left"):
        if isinstance(data.get(k), dict):
            setattr(s, k, data[k])
    if isinstance(data.get("asked"), dict):
        s.asked = {k: v for k, v in data["asked"].items() if isinstance(v, dict) and all(isinstance(v.get(x), str) for x in ("kind", "answer"))}
    if isinstance(data.get("accepted"), list):
        s.accepted = [x for x in data["accepted"] if isinstance(x, str)]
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


def chosen_parts(board_path: str | Path) -> dict:
    """The via size and stitching cap you picked for this board's fixes ({} if none)."""
    return load_setup(board_path).parts


def save_setup(board_path: str | Path, setup: Setup) -> Path:
    p = sidecar_path(board_path)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".emc-advisor-", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        d = setup.to_dict()
        # what a roll back needs is thousands of coordinates: one line per batch, the rest readable
        batches = ",\n    ".join(json.dumps(b, sort_keys=True, separators=(",", ":")) for b in d.pop("batches"))
        rest = json.dumps(d, indent=2, sort_keys=True)
        f.write(f'{rest[:-2]},\n  "batches": [{batches}]\n}}\n')
    os.replace(tmp, p)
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
    said = isolation_answer(setup)
    return bool(said and said.get("joined") is True and _circuits(said.get("returns")) == _circuits(returns))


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
