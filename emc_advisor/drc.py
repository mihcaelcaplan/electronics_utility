"""KiCad's own DRC as the gate for every proposed via.

The proposals are written into a copy of the board in a temporary folder (with the project
and rule files beside it, so the board's own constraints apply) and ``kicad-cli pcb drc`` runs
on it. A violation that names one of our via uuids is caused by that via. Errors reject the
via; warnings are kept as notes (a silkscreen line over a tented via, for instance).

With a fab ``build`` the same copper must also pass that fab's published rules (``fab_rules.py``).

**Never a false pass.** ``DrcUnavailable`` means the check did not run and nothing may be called
passed. It is raised when KiCad did not use every one of the project's custom rules
(``project_rules.py``), when a sentinel rule did not fire, and when KiCad reached the number of
violations of one kind at which it stops listing them, since a new one could then go unseen.

**Nobody is blamed for something far away.** A new error may name nothing we added: a pad loses a spoke
because a via joined up the pour. The addition beside it is held responsible. If none is near, or the error
comes back after that one was replaced, the cause is found by trying parts of the set (``_find_cause``).

**What is new is counted.** ``new_since`` states the rule: an error that names what was written is new, and of the others as many are
old as the board had before, kind by kind and item by item. KiCad repeats an old error word for word for new copper under a mask opening.

KiCad 9's CLI does not refill zones, so new ground vias are checked against the existing
fills; refilling in KiCad after applying only pulls other nets' pours away from them. It does not
compare pours with the board edge either: that is measured here.
"""

from __future__ import annotations

import glob
import json
import math
import re
import os
import shutil
import subprocess
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from functools import lru_cache
from pathlib import Path

import hashlib

import numpy as np
import shapely

from . import kicad_run
from .fixes import NewTrack, NewVia, ZoneEdit
from .writer import apply_zone_edits, edit_segments, insert_vias

CLI_GLOBS = [
    "/Applications/KiCad*/KiCad*.app/Contents/MacOS/kicad-cli",
    "/Applications/KiCad*/Contents/MacOS/kicad-cli",
    "/Applications/KiCad*.app/Contents/MacOS/kicad-cli",
]


def kicad_cli() -> str | None:
    env = os.environ.get("KICAD_CLI")
    if env and Path(env).exists():
        return env
    found = shutil.which("kicad-cli")
    if found:
        return found
    hits = sorted({h for g in CLI_GLOBS for h in glob.glob(g)}, reverse=True)
    return hits[0] if hits else None


@lru_cache(maxsize=4)
def _version(cli: str, mtime: float) -> str:
    try:
        return subprocess.run([cli, "version"], capture_output=True, text=True, timeout=20, env=kicad_run.kicad_env()).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def cli_version() -> str:
    """What the installed kicad-cli calls itself, such as "9.0.1"; "" if there is none or it does not say."""
    cli = kicad_cli()
    return _version(cli, os.path.getmtime(cli)) if cli else ""


def cli_major() -> int | None:
    """The installed kicad-cli's major version; None if there is none or it does not say."""
    m = re.match(r"(\d+)\.", cli_version())
    return int(m.group(1)) if m else None


def newer_than_cli(version: str) -> dict | None:
    """A warning when a board's file format is newer than the installed KiCad reads."""
    have = cli_major()
    # the format of each release's final files; betas in between count as the later release
    newest = {6: 20211014, 7: 20221018, 8: 20240108, 9: 20241229}.get(have)
    if newest is None or not version.isdigit() or int(version) <= newest:
        return None
    return {
        "code": "kicad_too_old", "severity": "warning",
        "message": f"This board was saved by a newer KiCad than the one installed here (KiCad {have}), so KiCad's DRC cannot check any fix or move on it.",
        "action": "Update KiCad on this computer, then analyse the board again. Until then, treat every proposed fix as unchecked.",
    }


class DrcUnavailable(RuntimeError):
    pass


def run_drc(pcb: Path, timeout: float | None = None) -> dict:
    """KiCad's report on this file. ``timeout``: by default it follows the size of the board."""
    cli = kicad_cli()
    if not cli:
        raise DrcUnavailable("kicad-cli was not found; set KICAD_CLI to its path")
    out = pcb.with_suffix(".drc.json")
    try:
        with kicad_run.one_at_a_time("creepage") if _measures_creepage(pcb) else nullcontext():
            # by its real path: started through a link, KiCad looks for its footprint libraries beside the link and misses them all
            proc = kicad_run.run([os.path.realpath(cli), "pcb", "drc", "--format", "json", "--units", "mm", "--severity-all", "--all-track-errors", "-o", str(out), str(pcb)],
                                 timeout or kicad_run.limit(pcb.read_text()))
    except (kicad_run.Stopped, kicad_run.TooLong) as e:
        raise DrcUnavailable(str(e)) from e
    if proc.returncode in (-9, 128 + 9):
        raise DrcUnavailable("KiCad was ended before it finished, as happens when the computer runs out of memory. So this could not be checked, and nothing is marked as passed")
    if proc.returncode or not out.exists():  # a crash may leave a report behind: it does not count
        said = (proc.stderr or proc.stdout).strip()[:300] or f"it ended with code {proc.returncode}"
        raise DrcUnavailable(f"KiCad failed ({said})")
    try:
        return json.loads(out.read_text())
    except ValueError as e:
        raise DrcUnavailable(f"kicad-cli wrote a DRC report that could not be read ({e})")


def _measures_creepage(pcb: Path) -> bool:
    """Is there a creepage rule beside this file that KiCad will measure? One such run took 7.5 GB (uverter-microinverter)."""
    from .project_rules import without_creepage

    rules = _rules_of(pcb)
    return without_creepage(rules) != rules and (_severities(pcb) or {}).get("creepage") != "ignore"


# KiCad 9.0.1 stops listing violations of one kind at this many (it can overshoot a little)
REPORT_CAP = 199
REPORT_CAPS = {"clearance": 499}
CAPS_KNOWN_FOR = "9.0.1"


def report_cap(kind: str) -> int:
    """A list this long may have been cut short by the KiCad installed here. Another version than the one we
    know is asked: it checks a board with more faults than it lists, once."""
    known = REPORT_CAPS.get(kind, REPORT_CAP)
    cli = kicad_cli()
    if not cli or _version(cli, os.path.getmtime(cli)) == CAPS_KNOWN_FOR:
        return known
    seen = _longest_lists(cli, os.path.getmtime(cli))["clearance" if kind == "clearance" else "track_width"]
    return known if seen >= known else int(0.9 * seen)  # it can overshoot, so its limit may be a little lower


@lru_cache(maxsize=4)
def _longest_lists(cli: str, mtime: float) -> dict[str, int]:
    """How many of 600 faults of a kind this KiCad lists. Raises ``DrcUnavailable`` when it cannot be told."""
    pairs = "\n".join(f'(segment (start 0 {k}) (end 5 {k}) (width 0.2) (layer "F.Cu") (net 1) (uuid "{uuid.uuid4()}"))\n'
                      f'(segment (start 0 {k + 0.25}) (end 5 {k + 0.25}) (width 0.2) (layer "F.Cu") (net 2) (uuid "{uuid.uuid4()}"))' for k in range(600))
    with kicad_run.folder("emc-caps-") as d, kicad_run.label("how many faults of a kind this KiCad lists"):
        pcb = Path(d) / "caps.kicad_pcb"
        pcb.write_text('(kicad_pcb (version 20241229) (generator "emc_advisor") (general (thickness 1.6))\n(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))\n'
                       f'(setup (pad_to_mask_clearance 0))\n(net 0 "")\n(net 1 "a")\n(net 2 "b")\n{pairs}\n)\n')
        pcb.with_suffix(".kicad_dru").write_text('(version 1)\n(rule "w" (severity error) (constraint track_width (min 0.5mm)))\n(rule "c" (severity error) (constraint clearance (min 0.2mm)))\n')
        found = Counter(v.get("type") for v in run_drc(pcb).get("violations", []))
    if not found["track_width"] or not found["clearance"]:
        raise DrcUnavailable("it could not be told how many faults of a kind this KiCad lists, so a new one could go unseen. Nothing is marked as passed")
    return {k: found[k] for k in ("track_width", "clearance")}


# kinds that added vias, short tracks and reshaped pours cannot cause: a full list of them hides nothing
NOT_OURS = {"courtyards_overlap", "malformed_courtyard", "missing_courtyard", "npth_inside_courtyard", "pth_inside_courtyard", "duplicate_footprints",
            "extra_footprint", "missing_footprint", "footprint", "footprint_filters_mismatch", "footprint_symbol_mismatch", "footprint_type_mismatch",
            "lib_footprint_issues", "lib_footprint_mismatch", "net_conflict", "silk_overlap", "silk_edge_clearance", "text_height", "text_thickness",
            "text_on_edge_cuts", "mirrored_text_on_front_layer", "nonmirrored_text_on_back_layer", "unresolved_variable", "through_hole_pad_without_hole"}

SENTINEL_MIN_MM = 47.1123  # an impossible track width: only the sentinel rule asks for it
SENTINEL_NET = "__emc_advisor_sentinel"


def _with_sentinel(text: str) -> tuple[str, str]:
    """The board with one short track far off it, on a net of its own, and that track's uuid."""
    text = text.rstrip()
    if not text.endswith(")"):
        raise DrcUnavailable("the DRC check could not run: the board file is not complete, so nothing is marked as passed")
    far = max((abs(float(v)) for m in re.finditer(r"\((?:at|start|mid|end|center|xy)\s+(-?[\d.]+)\s+(-?[\d.]+)", text) for v in m.groups()), default=0.0)
    x = min(2 * far, 1500) + 50  # KiCad's own limit is about 2100 mm
    nums = [int(n) for n in re.findall(r'\(net (\d+) "', text)]  # KiCad 10 names nets in place, without a table
    uid = str(uuid.uuid4())
    table = f'(net {max(nums) + 1} "{SENTINEL_NET}")\n' if nums else ""
    net = f"(net {max(nums) + 1})" if nums else f'(net "{SENTINEL_NET}")'
    return f'{text[:-1]}\n{table}(segment (start {x:.4f} 0) (end {x:.4f} 1) (width 0.2) (layer "F.Cu") {net} (uuid "{uid}"))\n)\n', uid


def _rules_of(board_path: Path) -> str:
    dru = board_path.with_suffix(".kicad_dru")
    text = dru.read_text() if dru.exists() else ""
    return text if any(ln.strip() and not ln.lstrip().startswith("#") for ln in text.splitlines()) else "(version 1)\n"


def slow_rules(board_path: Path) -> bool:
    """Has the project a creepage rule? KiCad can take minutes to measure one."""
    from .project_rules import strict, without_creepage

    rules = strict(_rules_of(board_path))[0]
    return without_creepage(rules) != rules


def _light() -> bool:
    return bool((job := kicad_run.current()) and job.light)


def rules_key(board_path: Path) -> str:
    """Changes whenever the project's own rules do: Board Setup, net classes, custom rules. The rest
    of a ``.kicad_pro`` (open sheets, plot settings) does not count."""
    pro, dru = (board_path.with_suffix(e) for e in (".kicad_pro", ".kicad_dru"))
    raw = pro.read_bytes() if pro.exists() else b""
    try:
        d = json.loads(raw)
        raw = json.dumps([d["board"]["design_settings"], d.get("net_settings")], sort_keys=True).encode()
    except (ValueError, KeyError, TypeError):
        pass
    return hashlib.sha1(raw + b"|" + (dru.read_bytes() if dru.exists() else b"")).hexdigest()[:16]


def _severities(board_path: Path) -> dict | None:
    """The project's severity per kind of violation. None if the project does not say."""
    try:
        got = json.loads(board_path.with_suffix(".kicad_pro").read_text())["board"]["design_settings"]["rule_severities"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return got if isinstance(got, dict) and got else None


def _raise_to_errors(pro: Path, kinds: set[str]) -> None:
    """Every violation of these kinds counts as an error, in this copy of a project file."""
    try:
        d = json.loads(pro.read_text()) if pro.exists() else {"meta": {"version": 3}}
        d.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rule_severities", {}).update(dict.fromkeys(kinds, "error"))
    except (OSError, ValueError, TypeError, AttributeError) as e:
        raise DrcUnavailable(f"the check against the project's rules could not run: its .kicad_pro cannot be read ({e}). Nothing is marked as passed.") from e
    pro.write_text(json.dumps(d))


def _run_project(board_path: Path, text: str, allow_cut: bool, root: list | None = None) -> dict:
    """KiCad's DRC on a temporary copy of the board, with the project's rules."""
    from .project_rules import problem, strict, without_creepage

    rules = _rules_of(board_path)
    if why := problem(rules, text):
        raise DrcUnavailable(f"the check against the project's rules could not run: {why}. Nothing is marked as passed. Fix it in KiCad under Board Setup, Custom Rules.")
    rules, raised = strict(rules)
    if _light():
        rules = without_creepage(rules)
    body, sentinel = _with_sentinel(text)
    with kicad_run.folder("emc-drc-") as d:
        dst = Path(d) / board_path.name
        dst.write_text(body)
        pro = board_path.with_suffix(".kicad_pro")
        if pro.exists():
            shutil.copy2(pro, dst.with_suffix(".kicad_pro"))
        if raised:
            _raise_to_errors(dst.with_suffix(".kicad_pro"), raised)
        dst.with_suffix(".kicad_dru").write_text(
            f'{rules}\n(rule "emc_advisor_sentinel"\n\t(severity error)\n\t(constraint track_width (min {SENTINEL_MIN_MM}mm))\n'
            f'\t(condition "A.NetName == \'{SENTINEL_NET}\'"))\n')
        report = run_drc(dst)
    raw = {k: report.get(k, []) for k in ("violations", "unconnected_items")}
    counts = Counter(v.get("type") for vs in raw.values() for v in vs)
    cut = {t for t, n in counts.items() if t not in NOT_OURS and n >= report_cap(t)}
    fired = any(v.get("type") == "track_width" and any(i.get("uuid") == sentinel for i in v.get("items", [])) for v in raw["violations"])
    if not fired and "track_width" not in cut:
        raise DrcUnavailable("KiCad did not apply the project's design rules (is the .kicad_dru valid?); "
                             "the DRC result cannot be trusted, so nothing is marked as passed")
    for k, vs in raw.items():
        report[k] = [v for v in vs if not any(i.get("uuid") == sentinel for i in v.get("items", []))]
    # a kind that is only ever a warning here cannot reject anything, listed or not. A custom rule can turn an error into
    # a warning for some items, though: those may fill the list and leave a real error of the same kind unlisted
    own = _severities(board_path) if re.search(r"\(\s*severity\b", rules) else {}
    to_error = re.search(r"\(\s*severity\s+\"?error\b", rules)
    errors = {t for t in cut if to_error or (own is None or own and own.get(t, "error") == "error")
              or any(v.get("type") == t and v.get("severity") == "error" for vs in raw.values() for v in vs)}
    if errors and not allow_cut:
        raise DrcUnavailable("the check against the project's rules could not run: the board already breaks them in so many places that KiCad stops listing them "
                             f"({', '.join(sorted(t.replace('_', ' ') for t in errors))}), so a new problem could go unseen. Nothing is marked as passed.")
    report["cut"], report["cut_warnings"] = sorted(errors), sorted(cut - errors)
    if not allow_cut:
        report["violations"] = [*report["violations"], *_hidden_creepage(board_path, text, report["violations"])]
    from .fab_rules import pours_at_edge

    report["violations"] += pours_at_edge(board_path, text, root)
    return report


OUTLINE_MM = 0.01  # own choice: our outline of a round pad may run this much inside KiCad's
_UNESCAPED = {"{slash}": "/", "{backslash}": "\\", "{lt}": "<", "{gt}": ">", "{colon}": ":", "{dblquote}": '"', "{space}": " ", "{brace}": "{"}


def _hidden_creepage(board_path: Path, text: str, listed: list[dict]) -> list[dict]:
    """New or moved copper that may break a creepage rule without KiCad saying so, as violations of that rule.

    KiCad lists the shortest path only, per two nets and layer. So where it lists one, a longer path that also breaks the rule goes
    unlisted; where it lists none, there is none. A path is never shorter than the straight line: copper as far away as the rule asks
    is fine, and nearer copper counts as broken, though a slot may in truth make its path long enough. Raises ``DrcUnavailable`` when
    KiCad's report does not say which nets, or how far."""
    from .board import load_board

    found = [v for v in listed if v.get("type") == "creepage"]  # one that the user excluded hides others just the same
    if not found or text == board_path.read_text():
        return []
    was, now = load_board(board_path), load_board(board_path, text.encode())
    names: dict[str, list[str]] = {}
    for n in sorted({*now.nets, *(x.net for xs in (now.tracks, now.vias, now.pads, now.zones) for x in xs)}):  # KiCad 10 files have no table of nets
        shown = n
        for a, b in _UNESCAPED.items():
            shown = shown.replace(a, b)
        names.setdefault(shown, []).append(n)
    called = _layer_names(text)
    from .project_rules import creepage_asked, strict

    # KiCad lists two items once, with what the first layer asks. So with several rules the strictest one counts for every line.
    rules = creepage_asked(strict(_rules_of(board_path))[0])
    if len(rules) > 1 and any(mm is None for mm, _ in rules):
        raise DrcUnavailable("one of the project's creepage rules asks for a distance that cannot be read here, so a new problem could go unseen. Nothing is marked as passed")
    least = max(mm for mm, _ in rules) if len(rules) > 1 else 0.0
    usual = (_severities(board_path) or {}).get("creepage", "error")
    strictest = "error" if len(rules) > 1 and any((said or usual) != "warning" for _, said in rules) else "warning"
    asked: dict[tuple, dict] = {}  # (net, other net, layer) -> what is asked for
    for v in found:
        said = [str(i.get("description", "")) for i in v.get("items", [])]
        ends = [max((n for n in names if n and d[d.find("["):].startswith(f"[{n}]")), key=len, default="") for d in said]
        need = re.search(r"creepage (-?[\d.]+) mm; actual", v.get("description", ""))
        if len(ends) != 2 or not all(ends) or ends[0] == ends[1] or not need:
            raise DrcUnavailable(f"KiCad lists only the shortest creepage path of two nets, and its report does not tell which nets or how far apart they must be ({v.get('description')}), "
                                 "so a new problem could go unseen. Nothing is marked as passed")
        on = {l for d, n in zip(said, ends) if (l := _one_layer(d.split(f"[{n}]", 1)[1], called))}
        for l in on if len(on) == 1 else now.copper_layers:  # an item on one layer tells which: another layer has a line of its own
            for a in names[ends[0]]:
                for b in names[ends[1]]:
                    severity = "warning" if v.get("severity") == strictest == "warning" else "error"
                    x = {"need": max(float(need[1]), least), "rule": v["description"].split(";")[0].split("(", 1)[-1], "severity": severity}
                    for pair in ((a, b, l), (b, a, l)):
                        x = asked.setdefault(pair, x)
                        x["need"], x["severity"] = max(x["need"], float(need[1])), min(x["severity"], severity)  # "error" comes first
    nets = {a for a, _, _ in asked}
    old, new = _copper(was, nets), _copper(now, nets)
    out: dict[tuple, tuple] = {}  # the worst per item and other net
    for (net, other, l), x in asked.items():
        fresh, theirs = _fresh(old.get((net, l), []), new.get((net, l), [])), new.get((other, l), [])
        if not fresh or not theirs:
            continue
        shapes, half = np.array([g for _, g, _ in theirs], object), np.array([r for *_, r in theirs])
        for uid, g, r in fresh:
            gap = float((shapely.distance(shapes, g) - half).min()) - r
            if gap < x["need"] + OUTLINE_MM and gap < out.get((uid, other), (math.inf,))[0]:
                at = g.representative_point()
                out[uid, other] = gap, {"type": "creepage", "severity": x["severity"], "items": [{"uuid": uid, "description": f"[{net}] on {l}", "pos": {"x": at.x, "y": at.y}}],
                                        "description": f"KiCad lists only the shortest creepage path of two nets, and that one is too short already, so this one counts as broken too ({x['rule']}; "
                                                       f"actual {max(gap, 0.0):.4f} mm in a straight line, to {other})",
                                        "near": (net, other, x["need"], theirs)}
    return [v for _, v in out.values()]


def _one_layer(said: str, called: dict[str, str]) -> str:
    """The copper layer that KiCad's words behind a net name, as in " on F.Cu, length 3 mm", can only mean. "" if they may mean several:
    "B.Cu, In1.Cu and In2.Cu", or a name that two layers share or that begins like another one with a comma."""
    if not said.startswith(" on ") or " and " in said:
        return ""
    on = [l for l, name in called.items() if said[4:] == name or said[4:].startswith(name + ",")]
    return on[0] if len(on) == 1 else ""


def _layer_names(text: str) -> dict[str, str]:
    """Copper layer -> the name KiCad shows for it."""
    return {l: name or l for l, name in re.findall(r'\(\d+\s+"?([^\s"()]+\.Cu)"?\s+\w+(?:\s+"([^"]*)")?\s*\)', text[:text.find("(setup")])}


def _copper(board, nets: set[str]) -> dict[tuple[str, str], list[tuple]]:
    """(net, layer) -> its copper as (uuid, shape, how far the copper reaches beyond that shape)."""
    from shapely.geometry import Point

    from .fixes import via_layers

    out: dict[tuple[str, str], list] = {}
    for t in board.tracks:
        if t.net in nets:
            out.setdefault((t.net, t.layer), []).append((t.uuid, t.line, t.width / 2))
    for v in board.vias:
        for l in via_layers(board, v) if v.net in nets else ():
            out.setdefault((v.net, l), []).append((v.uuid, Point(v.at), v.size / 2))
    for p in board.pads:
        for l in p.layers if p.net in nets and not p.poly.is_empty else ():
            out.setdefault((p.net, l), []).append((p.uuid, p.poly, 0.0))
    for z in board.zones:
        for l, fills in z.fills.items() if z.net in nets and not z.keepout else ():
            out.setdefault((z.net, l), []).extend((z.uuid, g, 0.0) for g in fills if g is not None and not g.is_empty)
    return out


def _fresh(old: list[tuple], new: list[tuple]) -> list[tuple]:
    """The copper in ``new`` that was not there, each piece without what lies on copper this net had: no path starts there that did not before."""
    had = {(g.wkb, r) for _, g, r in old}
    if not (new := [x for x in new if (x[1].wkb, x[2]) not in had]):
        return []
    was = shapely.union_all([g.buffer(r + 1e-3, quad_segs=32) for _, g, r in old])  # 1 um: cut edges are rounded
    shapely.prepare(was)
    out = [(uid, (g.buffer(r, quad_segs=32) if r else g).difference(was), 0.0) for uid, g, r in new]
    return [x for x in out if not x[1].is_empty]


def _copy_and_run(board_path: Path, text: str, build=None, allow_cut: bool = False) -> dict:
    """KiCad's report on this board text under the project's rules, with the fab's violations added
    when there is a ``build``. Raises ``DrcUnavailable`` unless all of it ran. If only the fab's half
    could not run, the exception carries the project's report as ``project_report``."""
    if not build:
        return _run_project(board_path, text, allow_cut)
    from . import fab_rules

    with ThreadPoolExecutor(1) as pool:
        half = pool.submit(kicad_run.carry(fab_rules.check), text, build, allow_cut=allow_cut)
        report = _run_project(board_path, text, allow_cut)
        try:
            found = dict(half.result())
        except fab_rules.FabCheckUnavailable as e:
            e.project_report = report
            raise
    report["violations"] = [*report["violations"], *found.pop("violations")]
    report["fab"] = found
    return report


_CACHE: dict[tuple, object] = {}  # what the board as saved already breaks
_CACHE_LOCKS: dict[tuple, threading.Lock] = {}
_CACHE_GUARD = threading.Lock()


def _once(key: tuple, make):
    """``make()`` the first time; a second caller waits for it. A failure is not kept."""
    with _CACHE_GUARD:
        lock = _CACHE_LOCKS.setdefault(key, threading.Lock())
    with lock:
        if key not in _CACHE:
            value = make()
            with _CACHE_GUARD:
                while len(_CACHE) >= 6:
                    old = next(iter(_CACHE))
                    _CACHE.pop(old), _CACHE_LOCKS.pop(old, None)
                _CACHE[key] = value
            return value
        return _CACHE[key]


def fab_on_board(board_path: Path, build: str, text: str | None = None) -> dict:
    """The fab check of the board as it is, for its summary and as a baseline. Counts may be cut short."""
    from . import fab_rules

    text = board_path.read_text() if text is None else text
    return _once(("fab", hashlib.sha1(text.encode()).hexdigest(), build), lambda: fab_rules.check(text, build, allow_cut=True))


def baseline(board_path: Path, build: str | None = None) -> list[dict]:
    """Violations the board already has, so a reshape is only blamed for new or worse ones."""
    text = board_path.read_text()
    sha = hashlib.sha1(text.encode()).hexdigest()

    def project() -> list[dict]:
        rep = _run_project(board_path, text, allow_cut=True)
        return [i for i in rep.get("violations", []) + rep.get("unconnected_items", []) if not i.get("excluded")]

    own = _once(("project", str(board_path), sha, rules_key(board_path), _light()), project)
    return [*own, *fab_on_board(board_path, build, text)["violations"]] if build else own


def _verdict(build) -> dict:
    return {"ok": True, "errors": [], "warnings": [], "warned": {}, "notes": [], "project": "passed", "fab": "passed" if build else None}


def _add(r: dict, item: dict) -> None:
    """Hold a violation against a verdict. ``notes`` says whose rule it is: see ``fab_rules.classify``."""
    from .fab_rules import classify

    kind, msg = classify(item), f"{item.get('type')}: {item.get('description')}"
    if kind == "project_warning":  # counted before the same words are folded into one
        r["warned"][item.get("type")] = r["warned"].get(item.get("type"), 0) + 1
    if msg in r["errors"] or msg in r["warnings"]:
        return
    r["notes"].append({"kind": kind, "text": str(item.get("description"))})
    if item.get("severity") == "error":
        r["ok"] = False
        r["errors"].append(msg)
        r["fab" if kind == "fab_error" else "project"] = "failed"
    else:
        r["warnings"].append(msg)


NEAR_MM = 3.0  # own choice: a new error that names nothing we added is held against an addition within this distance
AVOID_MM = 1.5  # own choice: kept clear around a via whose replacement caused the same error again, if no piece of copper can be named


def verify(board_path: Path, vias: list[NewVia], tracks: list[NewTrack] | None = None, zones: list[ZoneEdit] | None = None,
           moves: list | None = None, build: str | None = None, again: dict[tuple, list] | None = None) -> dict[str, dict]:
    """DRC the board with these additions and reshapes, under the project's rules and, with a
    ``build``, the fab's. Returns key -> {"ok", "errors", "warnings", "notes", "project", "fab"}.

    Added items are blamed by uuid. A new error that names none of them is held against one that is near, else its
    cause is searched for, with more runs. ``again``: such errors from earlier rounds (a verdict's "guessed" and
    "caused") with the places that caused them; for these nothing is guessed any more. A reshaped zone or a move is blamed for any violation that is new
    or worse than on the board as it is, and that names it or sits on the copper it removed.

    Raises ``DrcUnavailable`` when the check did not run. When only the fab's half did not, that is a
    ``FabCheckUnavailable`` whose ``project_verdicts`` hold the project's half: not a pass, but worth showing."""
    tracks, zones, moves = tracks or [], zones or [], moves or []
    if not (vias or tracks or zones or moves):
        return {}
    again, orphans = again or {}, []
    started = time.time()
    result = _verify_once(board_path, vias, tracks, zones, moves, build, again, orphans)
    if orphans and all(r["ok"] for r in result.values()):  # else what is to blame for sure is replaced first
        _find_cause(result, orphans, board_path, vias, tracks, zones, moves, build, again, time.time() - started)
    _note_rejections(board_path, [*vias, *tracks, *zones, *moves], result, time.time() - started)
    return result


REJECTIONS = "EMC_ADVISOR_REJECTIONS"  # a file: one line per check, with what KiCad rejected of it and why (cloud/check_boards.py --rejections)


def _note_rejections(board_path: Path, offered: list, result: dict[str, dict], took: float) -> None:
    """Each rejection is a rule that KiCad knows and the planner did not: written down, they tell which to teach it. Changes no verdict."""
    if not (log := os.environ.get(REJECTIONS)):
        return
    bad = []
    for x in offered:
        r = result.get(getattr(x, "key", None) or getattr(x, "id", ""))
        if r and not r["ok"]:
            at = _shape(x).centroid
            bad.append({"what": type(x).__name__, "net": getattr(x, "net", ""), "at": None if at.is_empty else [round(at.x, 3), round(at.y, 3)], "errors": r["errors"],
                        "blame": "searched" if r.get("caused") else "guessed" if r.get("guessed") else "named"})
    with open(log, "a") as f:
        f.write(json.dumps({"board": board_path.name, "offered": len(offered), "seconds": round(took, 1), "rejected": bad}) + "\n")


def _verify_once(board_path: Path, vias, tracks, zones, moves, build, again, orphans: list) -> dict[str, dict]:
    """One run. New errors that nothing here can be held responsible for are added to ``orphans``: with any of
    those, "ok" in the verdicts means nothing."""
    from .fab_rules import FabCheckUnavailable

    text = board_path.read_text()
    owner: dict[str, set] = {}
    if moves:  # moves first (a batch writes them first too), then the fixes on top
        from .board import load_board

        text, _, _, owner = apply_moves_text(text, load_board(board_path), moves, "drc check")
    text, _ = insert_vias(text, vias, "drc check", tracks)
    if zones:
        text, _ = apply_zone_edits(text, zones)
    try:
        report = _copy_and_run(board_path, text, build)
    except FabCheckUnavailable as e:
        if (half := getattr(e, "project_report", None)) is not None:
            loose: list = []
            got = _judge(half, board_path, text, vias, tracks, zones, moves, owner, None, again, loose)
            if not loose:
                e.project_verdicts = got
        raise
    return _judge(report, board_path, text, vias, tracks, zones, moves, owner, build, again, orphans)


def _find_cause(result: dict[str, dict], orphans: list[dict], board_path: Path, vias, tracks, zones, moves, build, again: dict, took: float) -> None:
    """Hold ``orphans`` against what causes them: the shortest start of the list that shows one ends with a cause.
    That one is taken away, until what is left shows none. Raises ``DrcUnavailable`` when the runs are used up."""
    from shapely.geometry import MultiPoint

    job = kicad_run.current() or kicad_run.Run()
    targets = {_what(o): again.get(_what(o), []) for o in orphans}
    build = build if any(o.get("fab") for o in orphans) else None  # the fab's half only if it found one
    said = str(orphans[0].get("description"))

    def shows(els: list) -> bool:
        if job.spare <= 0:
            raise DrcUnavailable(f"KiCad reports a new error that names none of the proposed changes ({said}), and its cause was not found "
                                 f"in {kicad_run.SEARCH_RUNS} more runs. Nothing is marked as passed.")
        job.spare -= 1
        job.expected = time.time() - job.since + took
        left: list = []
        only = [[x for x in els if isinstance(x, t)] for t in (NewVia, NewTrack, ZoneEdit)]
        with kicad_run.label("what causes an error that names none of the changes"):
            _verify_once(board_path, *only, [m for m in els if any(m is x for x in moves)], build, targets, left)
        return any(_what(o) in targets for o in left)

    hints = [p for ps in targets.values() for p in ps]
    at = MultiPoint(hints or [p for o in orphans for p in _places(o)])
    far = lambda x: math.inf if at.is_empty or (g := _shape(x)).is_empty else g.distance(at)  # noqa: E731
    # a move may build on the ones before it, so moves stay in order; what is near the error, or where its last cause was, goes first
    els = [*moves, *sorted([*vias, *tracks, *zones], key=far)]
    clear, guess = 0, 1 if hints and not moves else 0
    while True:
        lo, hi = clear, len(els)  # els[:lo] does not show it, els[:hi] does
        while hi - lo > 1:
            mid = guess if lo < guess < hi else (lo + hi) // 2
            guess = 0
            lo, hi = (lo, mid) if shows(els[:mid]) else (mid, hi)
        x = els.pop(hi - 1)
        clear = hi - 1
        r = result[x.id if any(x is m for m in moves) else x.key]
        for o in orphans:
            _add(r, o)
        here = getattr(x, "at", None)
        r["caused"] = [(w, tuple(here) if here else None) for w in targets]
        if here and hints:
            r["avoid"] = _keep_clear(board_path, x, orphans, [e for e in els if isinstance(e, NewVia)])
        if clear < len(moves) or not els or len(els) == clear or not shows(els):
            return  # without a move, the ones after it may not fit any more: undo it, then all is checked again


def _keep_clear(board_path: Path, via: NewVia, orphans: list[dict], others: list[NewVia]) -> tuple:
    """(where no replacement for this via may go, why). A via that ties a loose piece of a pour to its net does so
    from anywhere in the piece. So that is the whole piece, on the layers the error names, unless it is the net's
    main copper there or holds another new via, which did no harm. Else it is a circle."""
    from shapely.geometry import Point

    from .board import load_board

    spot, shapes, area = Point(via.at), [Point(via.at).buffer(AVOID_MM)], 0.0
    board = load_board(board_path)
    named = " ".join(i.get("description", "") for o in orphans for i in o.get("items", []) if i.get("description", "").startswith("Zone"))
    for l in board.copper_layers:
        if not re.search(rf"(?<![\w.]){re.escape(l)}(?!\w)", named):
            continue
        pieces = sorted((p for z in board.zones if z.net == via.net for p in z.fills.get(l, []) if p is not None and not p.is_empty), key=lambda p: p.area)
        for p in pieces[:-1]:
            whole = p.buffer(via.size / 2)  # a via at its edge still touches it
            if whole.covers(spot) and not any(whole.covers(Point(v.at)) for v in others if v.net == via.net):
                shapes.append(whole)
                area = max(area, p.area)
    from shapely.ops import unary_union

    where = f"this {area:.0f} mm² piece of {via.net} copper" if area else f"{AVOID_MM:g} mm of ({via.at[0]:.2f}, {via.at[1]:.2f})"
    return unary_union(shapes), f'a via {"in" if area else "within"} {where} makes KiCad report "{orphans[0].get("description")}", and so did its replacement'


def _as_shown(net: str) -> str:
    for a, b in _UNESCAPED.items():
        net = net.replace(a, b)
    return net


def _hold_torn(result: dict[str, dict], gaps: set[tuple], board_path: Path, text: str, vias, tracks, zones, moves, owner: dict[str, set]) -> None:
    """Hold what was joined and is not any more in ``text`` against what took the copper away, whatever KiCad lists. ``gaps``: the nets, as KiCad
    shows them, on which it lists an open connection now; new copper that hangs on nothing counts only there."""
    from .board import load_board
    from .open_ends import Compared

    if not zones and not moves and not any((_as_shown(x.net),) in gaps for x in [*vias, *tracks]):
        return  # copper was only added, and all of it is joined
    both = Compared(_as_it_is(board_path, hashlib.sha1(board_path.read_bytes()).hexdigest()), load_board(board_path, text.encode()))
    for net in both.changed():
        open_ = (_as_shown(net),) in gaps
        guilty: list[str] = []
        if torn := both.torn(net, open_):
            cuts = [z for z in zones if z.net == net]
            uuids = {x.uuid for xs in (both.was.tracks, both.was.vias, both.was.zones) for x in xs if x.net == net}
            guilty = [z.key for z in cuts if both.tears(net, z)] or [z.key for z in cuts]
            guilty += sorted({m for u in uuids for m in owner.get(u, ())})
            guilty = guilty or list(result)  # nothing here takes copper from that net, so nothing is sure
        if open_:
            loose = both.loose(net)
            guilty += [x.key for x in [*vias, *tracks] if x.uuid in loose] + sorted({m for u in loose for m in owner.get(u, ())})
        said = f"Missing connection between items: {_as_shown(net)} " + (f"would fall apart between {_ends(both.was, torn[0])}" if torn else "has new copper that hangs on nothing")
        for key in dict.fromkeys(guilty):
            _add(result[key], {"type": "unconnected_items", "severity": "error", "description": said})


@lru_cache(maxsize=1)
def _as_it_is(board_path: Path, sha1: str):
    """The board as saved, read once for all the runs about it. Not to be changed."""
    from .board import load_board

    return load_board(board_path)


def _ends(board, keys: tuple) -> str:
    """Where two of these pieces are, for the user."""
    at = {**{("track", t.uuid): t.pts[0] for t in board.tracks}, **{("via", v.uuid): v.at for v in board.vias}, **{("pad", p.uuid): (*p.center, f"{p.footprint}.{p.number} ") for p in board.pads}}
    return " and ".join(f"{(*p, '')[2]}({p[0]:.2f}, {p[1]:.2f})" for k in keys[:2] for p in [at[k[:2]]])


def _judge(report: dict, board_path: Path, text: str, vias, tracks, zones, moves, owner: dict[str, set], build, again: dict | None = None,
           orphans: list | None = None) -> dict[str, dict]:
    """``text``: the board that KiCad's ``report`` is about."""
    from shapely.geometry import Point, Polygon

    result = {x.key: _verdict(build) for x in [*vias, *tracks, *zones]}
    result.update({m.id: _verdict(build) for m in moves})
    by_uuid = {x.uuid: x for x in [*vias, *tracks]}
    by_zone: dict[str, list] = {}  # several fixes may cut one zone
    for z in zones:
        by_zone.setdefault(z.zone_uuid, []).append(z)
    removed = {z.key: [Polygon(r).buffer(0.5) for r in z.removed if len(r) >= 3] for z in zones}
    items = [i for i in report.get("violations", []) + report.get("unconnected_items", []) if not i.get("excluded")]
    new, unnamed = set(), set()
    asked: dict = {}  # what ``_asked_area`` has worked out for this report
    is_open = lambda i: i.get("type") == "unconnected_items"  # noqa: E731
    if zones or moves or any(is_open(i) or (i.get("severity") == "error" or not i.get("fab")) and i.get("type") not in NOT_OURS and not any(x.get("uuid") in by_uuid for x in i.get("items", [])) for i in items):
        before = baseline(board_path, build)
        new = {id(i) for i in new_since(items, before, set(by_uuid))}
        # KiCad names other pairs of an open net from run to run, new copper among them: what is new there is a higher count.
        # What it takes no count of, _hold_torn does
        opens = Counter(_nets(i) for i in items if is_open(i))
        opens.subtract(Counter(_nets(i) for i in before if is_open(i)))
        items = [i for i in items if not (is_open(i) and opens[_nets(i)] <= 0)]
        unnamed = {id(i) for i in items if id(i) in new and i.get("type") not in NOT_OURS
                   # where KiCad cut the list of a warning short, which ones it lists can change by itself
                   and (i.get("severity") == "error" or not i.get("fab") and i.get("type") not in report.get("cut_warnings", []))}
    for item in items:
        uu = [i.get("uuid") for i in item.get("items", [])]
        hit = [by_uuid[u] for u in uu if u in by_uuid]
        mids = _blame(item, owner, moves) if id(item) in new else set()
        if zones and id(item) in new:
            pos = [i.get("pos") for i in item.get("items", []) if i.get("pos")]
            for u in uu:
                own = by_zone.get(u, [])
                # of several cuts in one zone, blame the one at the violation; all if none is
                at = [z for z in own if any(g.contains(Point(p["x"], p["y"])) for p in pos for g in removed[z.key])]
                hit += [z for z in at or own if z not in hit]
            for z in zones:
                if z not in hit and any(g.contains(Point(p["x"], p["y"])) for p in pos for g in removed[z.key]):
                    hit.append(z)
        if not hit and not mids and id(item) in unnamed:
            hit, mids, away = _nearest(item, vias, tracks, zones, moves)
            if item.get("type") == "solder_mask_bridge":
                # KiCad names the opening and copper that lay under it before, by a text's anchor or a track's end: no place to measure
                # from. What we put under an opening is at fault; if nothing, the cause has to be searched for
                hit, mids, away = _bared(board_path, vias, tracks), set(), math.inf
            if hit and math.isinf(away):
                pass
            elif item.get("severity") == "error":
                if away > NEAR_MM or _what(item) in (again or {}):
                    if orphans is None:
                        raise DrcUnavailable(f"KiCad reports a new error that names none of the proposed changes: {item.get('description')}")
                    orphans.append(item)
                    continue
                for key in [*(x.key for x in hit), *mids]:
                    result[key].setdefault("guessed", []).append(_what(item))
        for key in [*(x.key for x in hit), *mids]:
            _add(result[key], item)
        if item.get("severity") == "error" and item.get("type") in ("clearance", "hole_clearance"):
            for v in hit:
                if isinstance(v, NewVia) and (area := _asked_area(board_path, item, v, asked)):
                    had = result[v.key].get("avoid")
                    result[v.key]["avoid"] = area if not had or had[1] == area[1] else (shapely.union_all([had[0], area[0]]), had[1], v.net)
        if "near" in item and item.get("severity") == "error":  # the whole strip is out: no use in trying it spot by spot
            net, other, need, theirs = item["near"]
            for v in hit:
                if isinstance(v, NewVia):
                    strip = shapely.union_all([g.buffer(r + need + OUTLINE_MM + v.size / 2, quad_segs=8) for _, g, r in theirs])
                    shapely.prepare(strip)
                    result[v.key]["avoid"] = strip, (f"the project's creepage rule asks for {need:g} mm to {other}, which the board already breaks elsewhere. "
                                                     "KiCad then lists only the shortest path, so no via is proposed nearer than that in a straight line"), net
    _hold_torn(result, {_nets(i) for i in report.get("unconnected_items", [])}, board_path, text, vias, tracks, zones, moves, owner)
    for r in result.values():
        for t in report.get("cut_warnings", []):
            r["warnings"].append(f"{t}: KiCad stopped listing these warnings at {report_cap(t)}, so there may be more")
            r["notes"].append({"kind": "cut_note", "text": f"KiCad stopped listing {t.replace('_', ' ')} warnings at {report_cap(t)}, so there may be more"})
        if build and not (report.get("fab") or {}).get("notes_ran", True):
            r["notes"].append({"kind": "notes_missing", "text": "Cost notes, recommendations and unclear rules could not be checked; the fab's hard limits were."})
    return result


# KiCad's names for the warnings that new copper can cause, in plain words
_WARNING_WORDS = {"silk_over_copper": "silkscreen", "starved_thermal": "thermal spoke", "isolated_copper": "isolated copper", "via_dangling": "dangling via",
                  "track_dangling": "dangling track", "solder_mask_bridge": "solder mask", "unconnected_items": "open connection"}


def warning_line(verdicts) -> str:
    """What passed fixes add to the project's own warnings, in one line: "5 new silkscreen warnings". "" if nothing."""
    total: Counter = Counter()
    for v in verdicts:
        total.update(v.get("warned") or {})
    return ", ".join(f"{n} new {_WARNING_WORDS.get(t, str(t).replace('_', ' '))} warning{'s' if n != 1 else ''}" for t, n in total.most_common())


def new_since(items: list[dict], before: list[dict], added=frozenset()) -> list[dict]:
    """The violations in ``items`` that the board did not have ``before``, in their order. ``added``: the uuids of what was just written.

    1. A violation that names something just written is new, whatever else it names and whatever was reported before.
    2. Any other is old only if one of ``before`` answers for it: one of the same kind, on the same items, that was no nearer to its
       limit. The same items are those with the same ids or, as KiCad makes up ids anew each run for items whose own are missing,
       repeated or no uuid, with the same words at the same places.
    3. Each one of ``before`` answers for one violation only. Where there was one and there are three alike now, two are new: KiCad
       reports a mask opening over copper of two nets with the opening and a track that was there all along, once more for each via
       put under it, and never names the via.

    Open connections are named by other ends from run to run: of those a caller counts the nets as well."""
    from .fab_rules import DRC_TOL, _margin

    had: dict[tuple, list] = {}  # what a violation is known by -> those of before: [how near to the limit, has it answered for one]
    for v in before:
        old = [_margin(v), False]
        for k in _known_by(v):
            had.setdefault(k, []).append(old)
    new = set()
    for v in sorted(items, key=_margin):  # the worst first: whatever answers for it may answer for any after it just as well
        if not added.isdisjoint(i.get("uuid") for i in v.get("items", [])):
            new.add(id(v))
            continue
        old = next((o for k in _known_by(v) for o in had.get(k, ()) if not o[1] and o[0] <= _margin(v) + DRC_TOL), None)
        if old is None:
            new.add(id(v))
        else:
            old[1] = True
    return [v for v in items if id(v) in new]


def _known_by(item: dict) -> tuple:
    """A violation by its kind and the ids it names, and by its kind and what lies where."""
    return ("ids", item.get("type"), tuple(sorted(i.get("uuid", "") for i in item.get("items", [])))), ("what", *_what(item))


def _asked_area(board_path: Path, item: dict, via: NewVia, memo: dict) -> tuple | None:
    """(where no via of this net may stand, why, the net), from a clearance error that names ``via`` and one item of another net.

    KiCad says how far apart it wants the two: by a custom rule of the project, which the planner cannot read, or a clearance set on the
    item. A replacement a step away breaks it again. That distance holds for all copper of the other item's net on the item's layers, since
    such a rule goes by net and layer: so the via's net keeps it from all of that. It says what the project's rules ask for, no more."""
    need = re.search(r"clearance (-?[\d.]+) mm; actual", item.get("description", ""))
    others = [i for i in item.get("items", []) if i.get("uuid") != via.uuid]
    if not need or float(need[1]) <= 0 or len(others) != 1:
        return None
    if "board" not in memo:
        from .fixes import via_layers

        b = memo["board"] = _as_it_is(board_path, hashlib.sha1(board_path.read_bytes()).hexdigest())
        memo["items"] = {**{t.uuid: (t.net, [t.layer]) for t in b.tracks}, **{v.uuid: (v.net, via_layers(b, v)) for v in b.vias},
                         **{p.uuid: (p.net, list(p.layers)) for p in b.pads}, **{z.uuid: (z.net, list(z.fills)) for z in b.zones if not z.keepout}}
        memo["shown"] = _layer_names(board_path.read_text())
    net, layers = memo["items"].get(others[0].get("uuid"), (via.net, []))
    said = others[0].get("description", "")
    named = [l for l in layers if re.search(rf"(?<![\w.]){re.escape(memo['shown'].get(l, l))}(?![\w.])", said)]
    layers = named or layers  # a zone on several layers: the one KiCad names
    if net == via.net or not layers:
        return None  # of the same net, or nothing we know: nothing to keep away from
    key = (net, tuple(layers), float(need[1]), via.size, via.net)
    if key not in memo:
        if ("copper", net) not in memo:
            memo["copper", net] = _copper(memo["board"], {net})
        theirs = [x for l in layers for x in memo["copper", net].get((net, l), [])]
        shape = shapely.union_all([g.buffer(r + float(need[1]) + OUTLINE_MM + via.size / 2, quad_segs=8) for _, g, r in theirs])
        shapely.prepare(shape)
        rule = item["description"].split(";")[0].split("(", 1)[-1]
        memo[key] = shape, (f"KiCad rejected a via here: the project's rules ask for {float(need[1]):g} mm to {_as_shown(net) or 'copper without a net'} on {', '.join(layers)} "
                            f"({rule}). So no {_as_shown(via.net)} via is proposed nearer to it than that"), via.net
    return memo[key]


def _bared(board_path: Path, vias, tracks) -> list:
    """The new vias and tracks with copper under a solder mask opening that is no pad's (``Board.mask_open``)."""
    from shapely.geometry import LineString, Point

    board = _as_it_is(board_path, hashlib.sha1(board_path.read_bytes()).hexdigest())
    grow = max(board.mask[1], 0.0)
    open_ = {m: shapely.union_all([g.buffer(grow) for side, g, _ in board.mask_open if side == m]) for m in ("F.Mask", "B.Mask")}
    both = shapely.union_all(list(open_.values()))
    out = [v for v in vias if both.intersects(Point(v.at).buffer(v.size / 2))]
    return out + [t for t in tracks if (m := t.layer.replace(".Cu", ".Mask")) in open_ and open_[m].intersects(LineString([t.start, t.end]).buffer(t.width / 2))]


def _nets(item: dict) -> tuple:
    return tuple(sorted({n for i in item.get("items", []) for n in re.findall(r"\[([^\]]*)\]", i.get("description", ""))}))


def _what(item: dict) -> tuple:
    """A violation by its kind and by what lies where, without ids."""
    return item.get("type"), tuple(sorted((i.get("description", ""), *(round(i.get("pos", {}).get(k, 0.0), 3) for k in "xy")) for i in item.get("items", [])))


def _places(item: dict) -> list[tuple[float, float]]:
    """Where a violation is. A zone's position is just a corner of its outline, so it counts only if there is nothing else."""
    named = [i for i in item.get("items", []) if i.get("pos")]
    return [(i["pos"]["x"], i["pos"]["y"]) for i in [i for i in named if not i.get("description", "").startswith("Zone")] or named]


def _shape(x):
    """Where an addition, a cut or a move changes copper."""
    from shapely.geometry import LineString, MultiPoint, Point

    if isinstance(x, NewVia):
        return Point(x.at)
    if isinstance(x, NewTrack):
        return LineString([x.start, x.end])
    return MultiPoint([p for ps in (x.removed if isinstance(x, ZoneEdit) else x.after) for p in ps])


def _nearest(item: dict, vias, tracks, zones, moves) -> tuple[list, set, float]:
    """What is nearest to a new violation that names nothing that was added, such as a pad left with too few
    spokes because a via joined up the pour: an addition, of the same net if there is one. And how far away it is."""
    from shapely.geometry import MultiPoint

    every = [*vias, *tracks, *zones, *moves]
    every = [x for x in every if x.net in _nets(item)] or every
    at = MultiPoint(_places(item))
    far = lambda x: math.inf if at.is_empty or (g := _shape(x)).is_empty else g.distance(at)  # noqa: E731
    x = min(every, key=far)
    return ([], {x.id}, far(x)) if any(x is m for m in moves) else ([x], set(), far(x))


def verify_vias(board_path: Path, vias: list[NewVia], build: str | None = None) -> dict[str, dict]:
    return verify(board_path, vias, build=build)


def apply_moves_text(text: str, board, moves, label: str):
    """The board text with these moves applied in order (a later move may edit an earlier one's
    segments), and their pour edits merged. Returns (text, track records, zone record, owner),
    where owner maps an edited or added item uuid to the ids of the moves that changed it."""
    from .moves import merged_zone_edits

    owner: dict[str, set] = {}
    recs = []
    for m in moves:
        if m.kind in ("track", "via"):
            vm = [(m.via_uuid, m.via_to)] if m.kind == "via" else []
            text, rec = edit_segments(text, m.seg_edits, m.new_segs, label, vm, m.new_vias)
            for u in rec.get("vias_moved", {}):
                owner.setdefault(u, set()).add(m.id)
            recs.append(rec)
            for u in [*rec["segments"], *rec["added"]]:
                owner.setdefault(u, set()).add(m.id)
        else:
            owner.setdefault(m.zone.zone_uuid, set()).add(m.id)
        for c in m.fill_cuts:
            owner.setdefault(c.zone_uuid, set()).add(m.id)
    edits = merged_zone_edits(board, moves)
    zone_rec = {}
    if edits:
        text, zone_rec = apply_zone_edits(text, edits)
    return text, recs, zone_rec, owner


def _blame(item: dict, owner: dict, moves) -> set:
    """Moves to blame for a violation. A pour that several moves cut back belongs to all of them;
    then only the moves whose copper or cut lies near the violation's other item(s) are blamed."""
    from shapely.geometry import LineString, Point

    named = [i for i in item.get("items", []) if i.get("uuid") in owner]
    mids = {x for i in named for x in owner[i["uuid"]]}
    if len(mids) <= 1:
        return mids
    sure = {x for i in named if len(owner[i["uuid"]]) == 1 for x in owner[i["uuid"]]}
    if sure:
        return sure
    pts = [Point(i["pos"]["x"], i["pos"]["y"]) for i in item.get("items", []) if i.get("pos") and i.get("uuid") not in owner]
    if not pts:
        return mids
    near = set()
    for m in moves:
        if m.id not in mids:
            continue
        geoms = [LineString(l) for l in m.after if len(l) > 1] + [c.geom() for c in m.fill_cuts]
        if any(g.distance(p) < 1.0 for g in geoms for p in pts):
            near.add(m.id)
    return near or mids


def verify_moves(board_path: Path, moves, build: str | None = None) -> dict[str, dict]:
    """DRC the board with these moves applied. Returns move id -> verdict, as ``verify``."""
    return verify(board_path, [], moves=moves, build=build)
