"""Local web server: FastAPI on 127.0.0.1 serving the analysis API and the built web view.

The server binds to localhost. It makes no outbound calls but one kind: the AI review, which you start for a board after
saying that its data may go to Anthropic (review_routes.py).
"""

from __future__ import annotations

import json
import math
import os
import re
import signal
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Literal
from urllib.parse import unquote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from shapely.geometry import LineString
from shapely.ops import unary_union

import subprocess

from . import caps_desk, fab_export, kicad_bridge, kicad_run, loops, questions, review_routes, stitch_caps
from .asking import LOOP_NOTE, Asking
from .analysis import WAIVED, analyse, batch_summary, file_fingerprint, resolve_board_path
from .board import UnsupportedBoardFormat
from .board_view import board_geometry
from .compare import Baseline, History, backups, commits
from .drc import apply_moves_text, DrcUnavailable, fab_on_board, kicad_cli, rules_key, slow_rules, verify, verify_moves, warning_line
from .fab_rules import LAST_GATE, FabCheckUnavailable, board_summary, get_build, list_builds
from .feed import Feed, add_routes
from .findings import list_summary
from .fixes import NewTrack, NewVia, Placer, ZoneEdit, design_rules
from .roles import FAST_ROLES
from .moves import Move, Mover, compose, dependents, merged_zone_edits, touches, with_all_widths
from .pace import Pace, Superseded
from .planes import MIN_PIECE_MM2, WEAK_TIES, PlanePieces
from .project import apply_patch, decide, load_setup, save_guides, save_setup, setup_notes
from .writer import (
    WriteRefused,
    apply_zone_edits,
    edit_segments,
    undo_segments,
    atomic_write,
    copy_target,
    insert_vias,
    lock_file,
    make_restore_point,
    remove_items,
    restore_zones,
    write_copy,
    guide_lines,
    without_lines,
)

WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"
ROUNDS = 4  # how often what broke a rule is planned again
Items = list  # of NewVia, NewTrack and ZoneEdit: what one check puts on the board
SKIP_DIRS = {".git", "node_modules", ".claude", ".venv", "__pycache__", "out", ".next"}


def _vias_of(preview: dict) -> list[NewVia]:
    return [NewVia(tuple(v["at"]), v["size"], v["drill"], v["net"], tuple(v["layers"]), list(v["serves"])) for v in preview["vias"]]


def _tracks_of(preview: dict) -> list[NewTrack]:
    return [NewTrack(tuple(t["start"]), tuple(t["end"]), t["width"], t["layer"], t["net"]) for t in preview.get("tracks", [])]


def _keys_of(preview: dict) -> list[str]:
    """The verdicts this fix needs, with its chosen variant."""
    return [x.key for x in [*_vias_of(preview), *_tracks_of(preview), *_zones_of(preview)]]


def _zones_of(preview: dict, variant: int | None = None) -> list[ZoneEdit]:
    vs = preview.get("variants") or []
    if not vs:
        return []
    v = preview.get("chosen", 0) if variant is None else variant
    return [ZoneEdit(**{k: x for k, x in e.items() if k != "key"}) for e in vs[v]["edits"]]


def _items(previews: list[dict]) -> Items:
    """All these fixes put on the board, each thing once."""
    out: dict = {}
    for p in previews:
        for x in [*_vias_of(p), *_tracks_of(p), *_zones_of(p)]:
            out.setdefault(_sign(x), x)
    return list(out.values())


def _by_kind(items: Items) -> tuple[list[NewVia], list[NewTrack], list[ZoneEdit]]:
    return tuple([x for x in items if isinstance(x, t)] for t in (NewVia, NewTrack, ZoneEdit))


def _sign(x: NewVia | NewTrack | ZoneEdit) -> tuple:
    """Exactly this copper. A ``key`` says less: not the drill of a via, nor the shape of a trimmed zone."""
    if isinstance(x, NewVia):
        return x.key, x.drill, tuple(x.layers)
    return (x.key, repr((x.outline, x.fill, x.more_fills))) if isinstance(x, ZoneEdit) else (x.key,)


def _signs(items: Items) -> frozenset:
    return frozenset(_sign(x) for x in items)


def _rules_text(build: str) -> str:
    return "the project's rules" + (f" and {get_build(build).fab}'s published rules" if build else "")


# ---- queued moves across a save -------------------------------------------------------------------


def _near(p, q, tol: float = 1e-4) -> bool:
    return len(p) == len(q) and all(math.dist(a, b) <= tol for a, b in zip(p, q))


def _fills(board) -> dict:
    """The copper of every pour, to tell whether a save changed it: where it lies, not only how much there is."""
    return {(z.uuid, l): sorted(p.normalize().wkb for p in polys if p is not None) for z in board.zones for l, polys in z.fills.items()}


def _rebase_track(m: Move, was: Mover, now: Mover, kept: list[Move], gone: set[str], pours_changed: bool) -> tuple[Move | None, str]:
    """``m`` on the new board (or None and why not). ``was`` and ``now`` see the old and the new
    board as the moves before this one leave them. The copper you approved is never shifted."""
    lines: dict[tuple, list] = {}
    for e in m.seg_edits:
        if e.uuid in gone:
            return None, "it was built on a move that was dropped"
        a, b = was.tracks.get(e.uuid), now.tracks.get(e.uuid)
        if b is None:
            return None, "its trace is no longer on the board"
        if a is None or b.is_arc or (a.net, a.layer) != (b.net, b.layer) or abs(a.width - b.width) > 1e-4 or not _near(a.pts, b.pts):
            return None, "its trace was changed in KiCad"
        lines.setdefault((b.net, b.width), []).append([tuple(e.start), tuple(e.end)])
    own = {e.uuid for e in m.seg_edits}
    old_cu = {net: unary_union([now.tracks[u].line.buffer(now.tracks[u].width / 2) for u in own if now.tracks[u].net == net])
              for net, _ in lines}
    for n in m.new_segs:
        lines.setdefault((n.net, n.width), []).append([tuple(n.start), tuple(n.end)])
    for net, cu in old_cu.items():
        # something new may hang on the old copper (a branch, a via): moving it away would cut that off
        t = next(now.tracks[u] for u in own if now.tracks[u].net == net)
        ls = [l for (n, _), x in lines.items() if n == net for l in x]
        why = now._keeps_contacts(t, ls, own, cu)
        if why and not was._keeps_contacts(t, ls, own, cu):
            return None, why
    if not pours_changed:
        return m, ""
    cuts: list = []
    for (net, width), ls in lines.items():
        c, why = now._fill_cuts(m.layer, net, ls, width, kept, cuts)
        if why and not was._fill_cuts(m.layer, net, ls, width, [], [])[1]:
            return None, f"it {why}"
        if why:  # it was already so when you dropped it: the cuts of its own drags stay
            cuts = m.fill_cuts
            break
        cuts += c
    # the plane-gap figures, against the pours as they are now
    rows = {(p["net"], p["layer"]): dict(p) for p in now._plane_impact(m.layer, [], cuts)[0]}
    ctx = now.ctx
    for net in old_cu:
        ign = ctx.own_clearance_zone(net)
        over = lambda ls: sum(q.length for l, w in ls for q in ctx.gap_pieces(LineString(l), m.layer, w, net, ignore=ign))  # noqa: E731
        before = over([([now.tracks[u].pts[0], now.tracks[u].pts[-1]], now.tracks[u].width) for u in own if now.tracks[u].net == net])
        after = over([(l, w) for (n, w), x in lines.items() if n == net for l in x])
        if before >= 0.05 or after >= 0.05:
            role = ctx.role(net)
            rows[(net, m.layer)] = {"net": net, "name": ctx.name(net), "layer": m.layer, "role": role, "warned": role in FAST_ROLES,
                                    "before": round(before, 2), "after": round(after, 2)}
    note = re.sub(r"; [^;·]* pour cut back [\d.]+ mm²|; (?:more|less) over a plane gap: [^;·]*", "", m.note)
    if cuts:
        note += f"; {', '.join(sorted({c.net for c in cuts}))} pour cut back {sum(c.area for c in cuts):.2f} mm²"
    for word, sign in (("more", 1), ("less", -1)):
        ps = [p for p in rows.values() if sign * (p["after"] - p["before"]) > 0.05]
        if ps:
            note += f"; {word} over a plane gap: " + ", ".join(f"{p['name']} {p['before']:.2f}→{p['after']:.2f} mm" for p in ps)
    return replace(m, fill_cuts=cuts, plane=list(rows.values()), plane_gaps=[], note=note), ""


def _rebase_via(m: Move, was: Mover, now: Mover, kept: list[Move], gone: set[str], pours_changed: bool) -> tuple[Move | None, str]:
    v = now.vias.get(m.via_uuid)
    if v is None:
        return None, "its via is no longer on the board"
    if not _near([v.at], [m.via_from]) or abs(v.size - m.via_size) > 1e-4 or v.net != m.net:
        return None, "its via was changed in KiCad"
    if any(e.uuid in gone for e in m.seg_edits):
        return None, "it was built on a move that was dropped"
    ends = {t.uuid: t.pts for t, _ in now._via_segments(v) or []}
    if set(ends) != {e.uuid for e in m.seg_edits} or any(not _near(was.tracks[u].pts, p) for u, p in ends.items() if u in was.tracks):
        return None, "the traces on its via were changed in KiCad"
    if not pours_changed:
        return m, ""
    r = now.plan_via(m.via_uuid, m.via_from, m.via_to, kept, m.id)
    if math.dist(r.via_to, m.via_to) > 1e-3:
        return None, "its via no longer fits where you put it"
    return replace(r, steps=m.steps), ""


def _rebase_zone(m: Move, now: Mover, kept: list[Move], pours_changed: bool) -> tuple[Move | None, str]:
    z = now.zones.get(m.zone.zone_uuid)
    if z is None or z.outline is None:
        return None, "its pour is no longer on the board"
    before, after = m.before[0], m.after[0]
    if z.layers != [m.layer] or z.net != m.net or not _near(before, list(z.outline.exterior.coords)):
        return None, "its pour's outline was changed in KiCad"
    if not pours_changed:
        return m, ""
    n = len(before) - 1
    moved = lambda i: math.dist(before[i % n], after[i % n]) > 1e-4  # noqa: E731
    edge = next(i for i in range(n) if moved(i) and moved(i + 1))
    r = now.plan_zone(z.uuid, edge, before[edge], after[edge], kept, m.id)
    if abs(r.offset - m.offset) > 0.01:
        return None, "its edge can no longer be pulled back that far"
    return r, ""


def rebase_moves(moves: list[Move], was: Mover, now: Mover) -> tuple[list[Move], list[dict]]:
    """Queued moves carried over to a newly saved board: (those that still apply, those that do not,
    with a name and a reason). A move applies when the copper it edits is still there, by uuid, with
    the geometry it was planned from. Its KiCad DRC verdict is cleared: the rest of the board changed."""
    kept: list[Move] = []
    dropped: list[dict] = []
    gone: set[str] = set()  # copper of dropped moves
    pours_changed = _fills(was.board) != _fills(now.board)
    for i, m in enumerate(moves):
        then, cur = was.overlay(moves[:i]), now.overlay(kept)
        redo = pours_changed or bool(dropped)
        try:
            if m.kind == "track":
                new, why = _rebase_track(m, then, cur, kept, gone, redo)
            elif m.kind == "via":
                new, why = _rebase_via(m, then, cur, kept, gone, redo)
            else:
                new, why = _rebase_zone(m, cur, kept, redo)
        except ValueError as e:  # the planner found no legal shape
            new, why = None, str(e)
        except Exception as e:  # never keep a move that could not be checked
            new, why = None, f"it could not be checked against the new board ({type(e).__name__}: {e})"
        if new is None:
            gone |= m.touched
            dropped.append({"id": m.id, "kind": m.kind, "layer": m.layer, "name": was.ctx.name(m.net), "note": m.note, "reason": why})
        else:
            kept.append(replace(new, status=m.status, drc="pending", drc_notes=[]))
    if pours_changed or dropped:
        kept = with_all_widths(now, kept)
    return kept, dropped


class State:
    def __init__(self) -> None:
        self.lock = threading.Lock()  # guards the fields below; held only for short swaps and for turning ``result`` into JSON
        # one open, set-up change or write at a time. Order: never take ``work`` while holding ``geo``.
        self.work = threading.RLock()
        # one geometry job at a time: the mover's prepared shapes are shared and GEOS is not safe
        # to use on them from two threads at once (it crashed the server mid-drag)
        self.geo = threading.RLock()
        self.path: Path | None = None
        self.result: dict | None = None
        self.board = None  # the parsed board ``result`` describes: moves are planned on this, not on the file
        self.geometry: dict | None = None
        self.refused: dict | None = None  # the board named at the start, if it could not be opened: {"path", "reason"}
        self.sha1: str | None = None
        self.drc: dict[str, dict] = {}  # proposed via key -> its last verdict, for this board revision and ``gate``
        self.clean: list[frozenset] = []  # what was on the board together in each run in which nothing failed: only that is a pass
        self.took: dict[tuple, float] = {}  # (board, build) -> how long the last check of it took
        self.unchecked: dict[str, dict] = {}  # key -> {"reason", "project"}: the check could not run on it
        self.rejected: dict[str, list[dict]] = {}  # finding id -> why earlier proposals for it were rejected
        # what the verdicts were made with: (fab build or "", the project's rules). Another one: none of them count
        self.gate: tuple[str, str] = ("", "")
        self.order: dict | None = None  # the board as it is against the fab: {"state": running | done, "summary"}
        self.skipped: set[str] = set()
        self.version = 0  # bumps whenever ``result`` changes, so the web view knows to refetch
        self.check = {"state": "idle", "message": ""}
        self._thread: threading.Thread | None = None
        self._run, self._moves_run, self._order_run = kicad_run.Run(), kicad_run.Run(), kicad_run.Run()  # to stop them, and for their progress
        self._write_run: kicad_run.Run | None = None  # while the last check before a write runs
        self._halted: tuple | None = None  # the board, version and gate for which the user stopped the check
        self._job: tuple | None = None  # the board, version and gate the check thread works on
        self.moves: dict[str, Move] = {}  # proposed / approved moves for this board revision
        self._mover: tuple[str, Mover] | None = None
        self._pieces: tuple[tuple, PlanePieces] | None = None  # for (file version, net roles)
        self._guides: tuple | None = None  # (what was looked at, our guide lines in the saved board)
        self.view_before: list[int] | None = None  # KiCad's visible layers before the first hand-off
        self._move_n = 0
        self._moves_gen = 0
        self.session = uuid.uuid4().hex[:8]  # keeps new segment uuids unique across server runs
        self.move_rules: dict[str, dict] = {}  # move id -> which rules it passed, as ``preview["rules"]`` for a fix
        self.moves_version = 0  # bumps whenever the queue or a verdict changes
        self.dropped: list[dict] = []  # queued moves a save made impossible, until you have seen them
        self.parked: dict[Path, dict] = {}  # other boards opened in this run: their moves and skips
        self.recheck_moves = False  # the file changed under the last DRC of the moves
        self.unreadable: dict | None = None  # the file version that could not be analysed, and why
        self._loops: tuple[Mover, str, dict] | None = None  # the loop list, for this mover and these answers
        self.reranking = ""  # "running" while findings are worked out again after an answer about a loop; else why that failed
        self._rerank_again = False
        self.writing: dict | None = None  # a write to a board in progress: {"what", "step", "since"}
        self.history = History(self._compared)  # earlier versions of the open board, and what changed since
        self.pace = Pace()  # lets a full run stop for a newer save
        self.feed = Feed()  # what an agent is told about the changes, and what it points at
        self.asking = Asking(self._questions_ready)  # the few open questions

    @property
    def guides(self) -> list[str]:
        """The ids of the reroute guide lines that were drawn in KiCad for this board; kept beside it, so a restart does not forget them."""
        return load_setup(self.path).guides if self.path else []

    @guides.setter
    def guides(self, ids: list[str]) -> None:
        save_guides(self.path, list(ids))

    def saved_guides(self) -> list[str]:
        """Those of them that are in the saved board, as they were drawn. One that has been put on another layer counts as the user's."""
        if self.path is None or not (ids := self.guides):
            return []
        st = self.path.stat()
        key = str(self.path), st.st_mtime_ns, st.st_size, tuple(ids)
        if self._guides is None or self._guides[0] != key:
            self._guides = key, guide_lines(self.path.read_text(), ids)
        return self._guides[1]

    @staticmethod
    def _build_mover(board, path: Path) -> Mover:
        from .analysis import build_context

        setup = load_setup(path)
        ctx = build_context(board, setup)[0]
        ctx.user_loops = loops.load_loops(setup.loops)
        return Mover(ctx, Placer(ctx, design_rules(board)))

    def mover(self) -> Mover:
        if not self._mover or self._mover[0] != self.sha1:
            self._mover = (self.sha1, self._build_mover(self.board, self.path))
        return self._mover[1]

    def pieces(self) -> dict:
        """What is joined on each layer of the open board (planes.py): worked out when first asked for,
        a layer at a time, so a drag in progress waits for one layer at most."""
        with self.lock:
            board, sha1, roles = self.board, self.sha1, {n: r["role"] for n, r in self.result["roles"].items()}
        with self.geo:
            key = (str(board.path), sha1, tuple(sorted(roles.items())))
            if not self._pieces or self._pieces[0] != key:
                self._pieces = (key, PlanePieces(board, roles))
            p = self._pieces[1]
        layers = {}
        for l in board.copper_layers:
            with self.geo:
                layers[l] = p.layer(l)
        return {"sha1": sha1, "min_area": MIN_PIECE_MM2, "weak_ties": WEAK_TIES, "layers": layers}

    def open(self, path: str | Path) -> dict:
        """Read and analyse a board. Nothing changes until that worked: a half-written file loses
        no queued move, skip or verdict. The same board saved again keeps what still applies."""
        with self.work:
            board_path = resolve_board_path(path)
            same = board_path == self.path
            old = {} if same else self.parked.get(board_path, {})
            tries = drops = 0
            while tries < 3:
                sha1 = file_fingerprint(board_path)["sha1"]
                known = self.sha1 if same else old.get("sha1")
                setup = load_setup(board_path)
                gate = (setup.fab_build, rules_key(board_path))
                # verdicts are for one version of the board, one fab and one set of project rules
                valid = sha1 == known and gate == (self.gate if same else old.get("gate"))
                drc = (self.drc if same else old.get("drc", {})) if valid else {}
                try:
                    board, result = analyse(board_path, setup, drc=drc, skipped=self.skipped if same else old.get("skipped", set()),
                                            step=self.pace.step(board_path, sha1) if drops < 10 else None)
                except Superseded:  # saved again: start over on the newer file. Not one of the tries, or quick saves would use them up
                    drops += 1
                    continue
                tries += 1
                try:
                    if result["board"]["fingerprint"]["sha1"] == sha1:
                        now = Baseline.of(board, result, setup)
                        break
                except ValueError:
                    pass  # saved again since it was read
            else:
                raise RuntimeError(f"{board_path.name} keeps changing while it is being read")
            geom = {**board_geometry(board), "path": str(board_path), "sha1": sha1}
            mover = self._build_mover(board, board_path)
            ids = {f["id"] for f in result["findings"]}
            history = self.history if same else old.get("history") or History(self._compared)
            history.saved(now, setup)  # before the swap: the strip arrives with the analysis itself
            with self.geo:  # no move is planned while the board under it is swapped
                if same:
                    old = self._park()
                elif self.path is not None:
                    self.parked[self.path] = self._park()
                moves, dropped = list(old.get("moves", {}).values()), []
                recheck = any(m.drc == "pending" for m in moves) or (bool(moves) and not valid)
                if moves and sha1 != known:
                    moves, dropped = rebase_moves(moves, old["mover"] or self._build_mover(old["board"], board_path), mover)
                    recheck = True
                with self.lock:
                    self.parked.pop(board_path, None)
                    self.path, self.board, self.geometry, self.sha1 = board_path, board, geom, sha1
                    self.refused, self.unreadable = None, None
                    self.drc, self._mover, self.history = dict(drc), (sha1, mover), history
                    self.gate = gate
                    self.clean = list(old.get("clean", [])) if valid else []
                    self.unchecked = {}
                    self.rejected = (self.rejected if same else old.get("rejected", {})) if valid else {}
                    if not valid or not gate[0]:
                        self.order = None
                    self.skipped = {x for x in old.get("skipped", set()) if x in ids}  # a skip lasts as long as its finding
                    self.moves = {m.id: m for m in moves}
                    self.dropped = (old.get("dropped", []) + dropped)[-20:]
                    self._moves_gen += 1  # a DRC run on the old board no longer counts
                    self.moves_version += 1
                    self._publish(result)
                if recheck:
                    _check_moves()
            self.start_check()
            self.start_questions()
            return result

    def _park(self) -> dict:
        """What belongs to the open board and is only in memory."""
        return {"sha1": self.sha1, "board": self.board if self.moves else None, "moves": self.moves, "skipped": self.skipped, "drc": self.drc, "clean": self.clean, "gate": self.gate, "rejected": self.rejected, "history": self.history,
                "dropped": self.dropped, "mover": self._mover[1] if self.moves and self._mover and self._mover[0] == self.sha1 else None}

    def _publish(self, result: dict) -> None:
        """Make ``result`` the current one (``lock`` held), with the decisions as they are now: you
        may have decided something while it was being worked out."""
        self.version += 1
        result["version"], result["session"] = self.version, self.session
        self._decisions(result, load_setup(self.path))
        result["changes"] = self.history.view()
        self.result = result

    def start_questions(self) -> None:
        """Look for what is worth asking, now that the findings are on screen."""
        self.asking.start(self.path, self.sha1, load_setup(self.path))
        self._questions_ready()

    def _questions_ready(self) -> None:
        with self.lock:
            if self.result and self.path:
                self.result["questions"] = self.asking.view(self.path, self.sha1, load_setup(self.path))
                self.bump()

    def _compared(self, history: History) -> None:
        """A comparison made in the background is done."""
        with self.lock:
            if history is self.history and self.result:
                self.result["changes"] = history.view()
                self.bump()

    def offered(self, result: dict) -> list[dict]:
        """The fixes that can be accepted, or could be once they are checked: every proposal but those
        that were waived and those that could not be checked."""
        return [p for f in result["findings"] if (p := f.get("preview")) and f.get("decision") != "waived" and (ks := _keys_of(p)) and not any(k in self.unchecked for k in ks)]

    def is_clean(self, what: frozenset) -> bool:
        """Whether all of this was on the board together in one run in which nothing failed. Less than what
        was in that run is fine (you may accept any part of it); anything more or anything else is not."""
        return any(what <= c for c in self.clean)

    def to_check(self, result: dict) -> Items:
        """Everything offered, as one board, unless just that was clean before. A variant that is not chosen is
        not offered: it is checked when it is chosen."""
        items = _items(self.offered(result))
        return [] if self.is_clean(_signs(items)) or not items else items

    def _at(self) -> tuple:
        """What a verdict made now is for."""
        return self.path, self.sha1, self.gate

    def start_check(self, asked: bool = False) -> None:
        """Have KiCad check what is offered now, unless it is being checked or was already clean together. After the user stopped
        it, only when ``asked`` to, or for another version, fab or rules file."""
        self.start_order()
        why = self.kicad_too_old()
        with self.lock:
            at = self._at()
            if asked or self._halted != at:
                self._halted = None
            if self._halted:
                self.check = {"state": "unavailable", "message": STOPPED, "stopped": True}
        if self._halted:
            self._could_not(at, self.pending_keys(self.result), STOPPED, {})
            return
        with self.lock:
            if self._thread and self._thread.is_alive() and self._job == at and not self._run.stopped:
                return  # it looks at what is offered before it ends
            self._run.stop("a newer check took over")  # one for another version, build or rules file
            if not self.result or not self.to_check(self.result):
                if self.check["state"] == "running" or self._job != at:  # what it says is about another board, version or build
                    self.check = {"state": "done", "message": ""}
                return
            self._job = at
            if not why:
                self._run = kicad_run.Run()
                self.check = {"state": "running", "message": "Starting the check", "since": time.time()}
                self._thread = threading.Thread(target=self._check_loop, args=(at, self._run), daemon=True)
                self._thread.start()
                return
            self.check = {"state": "unavailable", "message": why}
        self._could_not(at, self.pending_keys(self.result), why, {})

    def kicad_too_old(self) -> str:
        """Why KiCad here cannot check anything on this board ("" if it can)."""
        return next((w["message"] for w in (self.result or {}).get("warnings", []) if w["code"] == "kicad_too_old"), "")

    def pending_keys(self, result: dict) -> list[str]:
        """What has no verdict that counts."""
        return [x.key for x in self.to_check(result)]

    def _could_not(self, at: tuple, keys: list[str], why: str, project: dict[str, dict]) -> None:
        """These proposals were not checked. That is no verdict: they are neither passed nor rejected."""
        with self.lock:
            if self._at() != at or not self.result:
                return
            for k in keys:
                self.unchecked[k] = {"reason": why, "project": project.get(k)}
            self._decisions(self.result, load_setup(self.path))
            self.bump()

    def _check_loop(self, at: tuple, run: kicad_run.Run) -> None:
        """Everything offered through the project's rules and the fab's, on one board. What breaks a rule is
        planned again, and then **all** of it is checked again: a replacement can break a rule only next to
        a fix that had passed, and an error can be held against the wrong fix. This ends when a run with
        exactly what is offered finds nothing, or when what keeps failing is set aside as not checked."""
        path, sha1, (build, _) = at
        # the same board, version, build and rules as when this started, and no newer check has taken over
        current = lambda: self._at() == at and self._thread is threading.current_thread()  # noqa: E731
        rules = _rules_text(build)
        seen: set[str] = set()
        broke: set[str] = set()
        again: dict[tuple, list] = {}  # errors that named nothing of ours -> where their causes were
        rounds = 0  # runs in which something failed
        gave_up = False
        whole = True  # with every rule. A creepage rule is left out while spots are searched for, then all is checked with it

        def say(state: str, message: str, **extra) -> None:
            with self.lock:
                if current():
                    self.check = {"state": state, "message": message, "since": started, **extra}

        started = time.time()
        try:
            with run:
                slow = slow_rules(path)
                whole = not slow
                while True:
                    with self.lock:  # nothing new can be offered between this look and the end
                        if not current():
                            return
                        result = self.result
                        items = self.to_check(result)
                        if not items:
                            n, left = len(seen), [p for f in result["findings"] if (p := f.get("preview")) and p["drc"] == "unavailable"]
                            out = sum(len(r["last"]["drop"]) for r in self.drc.values() if r.get("last"))
                            msg = (f"{n} proposed change{'s' if n != 1 else ''} checked against {rules}" + (f"; moved or dropped {len(broke)} that broke one" if broke else "")
                                   + (f". {out} via{'s' if out != 1 else ''} left out for good: KiCad rejected every place tried (the fix says where and why)" if out else ""))
                            self.check = {"state": "error" if gave_up else "done", "since": started,
                                          "message": f"{len(left)} proposed fix{'es' if len(left) != 1 else ''} not passed: every version tried so far broke a rule" if gave_up else msg}
                            self._thread = None
                            return
                    run.check()
                    n = len(items)
                    started = time.time()
                    text = path.read_text()
                    run.light = not whole
                    run.stage(self.took.get((path, build, whole)) or kicad_run.seconds(text) * (1.5 if build else 1))
                    say("running", f"Checking {n} proposed change{'s' if n != 1 else ''} together against {rules}"
                        + (f", round {rounds + 1}" if rounds else "")
                        + ("" if not slow else ". This project has a creepage rule, which KiCad can take minutes to measure, so this board takes longer: "
                           + ("it is left out while spots are searched for, and nothing passes before a last run with it" if not whole else "this run includes it")))
                    verdicts = verify(path, *_by_kind(items), build=build, **({"again": again} if again else {}))
                    if not current() or file_fingerprint(path)["sha1"] != sha1 or rules_key(path) != at[2][1]:
                        return  # the board, the build or the rules changed under us: these verdicts are for neither version
                    bad = {k for k, r in verdicts.items() if not r["ok"]}
                    searched = False
                    for r in verdicts.values():
                        for what in r.get("guessed", []):
                            again.setdefault(what, [])
                        for what, spot in r.get("caused", []):
                            searched = True
                            again.setdefault(what, []).extend([spot] if spot else [])
                    with self.lock:
                        if not current():
                            return
                        if not searched:
                            self.took[(path, build, whole)] = time.time() - started
                        self.drc.update(verdicts)
                        if not bad and whole:
                            self.clean = [*self.clean[-30:], _signs(items)]
                        for f in result["findings"]:
                            p = f.get("preview")
                            if p and (mine := bad & {*_keys_of(p), *(e.key for k in range(len(p.get("variants") or [])) for e in _zones_of(p, k))}):
                                notes = [x for k in mine for x in verdicts[k]["notes"] if x["kind"] in ("fab_error", "project_error")]
                                old = self.rejected.setdefault(f["id"], [])
                                old += [x for x in {x["text"]: x for x in notes}.values() if x not in old][:6]
                        rounds += bool(bad)
                        dropped = bool(bad) and rounds >= ROUNDS and self._drop_spots(result, verdicts, bad)
                        drc = dict(self.drc)
                    seen |= set(verdicts)
                    broke |= bad
                    if not bad and not whole:
                        whole = True  # and it stays: if the creepage rule fails now, the next rounds have to keep it
                        continue
                    if rounds <= ROUNDS or dropped:
                        _, new = analyse(path, drc=drc, skipped=self.skipped)
                        if new["board"]["fingerprint"]["sha1"] != sha1:
                            return  # saved meanwhile: this result belongs to copper that is not loaded yet
                        with self.lock:
                            if current():
                                self._publish(new)
                    else:
                        self.patch_decisions(load_setup(path))
                    if bad and rounds >= ROUNDS:
                        # no more spots: set aside what fails or has only just been planned, and check the rest without it
                        with self.lock:
                            ks = [k for p in self.offered(self.result) if not all((self.drc.get(k) or {}).get("ok") for k in _keys_of(p)) or rounds >= 2 * ROUNDS for k in _keys_of(p)]
                        gave_up = gave_up or bool(ks)
                        self._could_not(at, ks, f"every version tried so far broke a rule, and the check stops after {ROUNDS} rounds", {})
        except Exception as e:  # never take the server down
            if run.stopped or _sha1_or_none(path) == sha1:  # else a half-written file: checked again with the next version
                known = isinstance(e, (DrcUnavailable, kicad_run.Stopped))
                why = run.stopped or (str(e) if known else f"{type(e).__name__}: {e}")
                try:
                    if current():
                        self._could_not(at, self.pending_keys(self.result), why, getattr(e, "project_verdicts", {}))
                except Exception as e2:  # the fixes then stay pending, which is no pass either; the check itself has to end
                    known, why = False, f"{why} ({type(e2).__name__}: {e2})"
                say("unavailable" if known else "error", why, stopped=bool(run.stopped))
        finally:
            if self._thread is threading.current_thread() and self._at() != at:
                # another board was loaded while this ran, and found nothing to do yet
                self._thread = None
                self.start_check()

    def _drop_spots(self, result: dict, verdicts: dict[str, dict], bad: set[str]) -> bool:
        """No more rounds: a stitching fix keeps the vias that passed and leaves out the spots that failed. One bad spot
        must not sink a fix with many good vias. The rest is still checked again, as one board, before it counts."""
        any_ = False
        for f in result["findings"]:
            p = f.get("preview")
            if f["check"] != "stitching" or not p or p.get("tracks") or p.get("variants"):
                continue
            vias = {v.key: v for v in _vias_of(p)}
            drop, keep = [k for k in vias if k in bad], [k for k in vias if k in verdicts and k not in bad]
            if drop and len(keep) > len(drop):
                why = lambda k: (verdicts[k]["errors"] or ["it broke a rule"])[0]  # noqa: E731
                self.drc[drop[0]] = {**verdicts[drop[0]], "last": {
                    "finding": f["id"], "keep": keep, "drop": [(vias[k].at, f'KiCad rejected every via tried here, the last one with "{why(k)}"') for k in drop]}}
                any_ = True
        return any_

    def start_order(self) -> None:
        """Hold the board as it is against the fab's published limits, in the background."""
        at = self._at()
        build = self.gate[0]
        with self.lock:
            if not build or not self.result or (self.order and self.order["at"] == at):
                return
            self._order_run.stop("a newer check took over")
            job = self._order_run = kicad_run.Run()
            order = self.order = {"at": at, "state": "running", "since": time.time(), "summary": None}
            self.result["fab"] = self.fab_view(self.result)

        def run() -> None:
            try:
                if why := self.kicad_too_old():
                    raise FabCheckUnavailable(why)
                with job:
                    job.stage(kicad_run.seconds(at[0].read_text()) * 1.5)
                    summary = board_summary(at[0], build, result=fab_on_board(at[0], build))
            except FabCheckUnavailable as e:
                summary = {"build": build, "ran": False, "meets": None, "categories": [], "last_gate": LAST_GATE,
                           "message": f"The fab check did not finish: {job.stopped}." if job.stopped else str(e)}
            except Exception as e:  # nothing is known then, and the page must say so
                summary = {"build": build, "ran": False, "meets": None, "categories": [], "last_gate": LAST_GATE,
                           "message": f"The fab check could not run ({type(e).__name__}: {e})."}
            stale = _sha1_or_none(at[0]) != at[1]  # it read a file that is not the one shown
            with self.lock:
                if self.order is not order:
                    return
                self.order = None if stale else {**order, "state": "done", "summary": summary}
                if self.result and self._at() == at:
                    self.result["fab"] = self.fab_view(self.result)
                    self.bump()

        threading.Thread(target=run, daemon=True).start()

    def fab_view(self, result: dict) -> dict:
        """The fab picked for this board, what could be picked, and how the board as it is compares."""
        options = list_builds(len(result["board"]["copper_layers"]))
        out = {"build": self.gate[0], "options": options, "suggested": options[0]["id"] if options else None, "last_gate": LAST_GATE, "order": None}
        if self.gate[0]:
            b = get_build(self.gate[0])
            out |= {"fab": b.fab, "name": b.name, "promise": b.promise(), "source": b.source, "read_on": b.read_on,
                    "not_checked": list(b.not_checked), "unknown": list(b.unknown)}
            if self.order:
                out["order"] = {k: self.order[k] for k in ("state", "since", "summary")}
        return out

    def _rules_passed(self, f: dict, offered: frozenset) -> None:
        """Which rules this fix has passed: ``preview["rules"]``. It counts as passed only together with
        everything else that is ``offered``."""
        p = f.get("preview")
        if not p:
            return
        keys = _keys_of(p)
        got = [self.drc.get(k) for k in keys]
        lost = [self.unchecked[k] for k in keys if k in self.unchecked]
        notes: dict[str, dict] = {}
        warned = ""  # what a passed fix adds to the project's own warnings
        project = fab = "pending"
        reason = ""
        if lost:
            p["drc"], reason = "unavailable", lost[0]["reason"]
            halves = [x["project"] for x in lost]
            fab, project = "not_run", "not_run"
            if self.gate[0] and all(halves):  # only the fab's half is missing
                project = "failed" if any(h["project"] == "failed" for h in halves) else "passed"
                notes = {n["text"]: n for h in halves for n in h["notes"]}
        elif keys and self.is_clean(offered | _signs(_items([p]))):
            p["drc"] = project = fab = "passed"
            notes = {n["text"]: n for v in got if v for n in v.get("notes", []) if not n["kind"].endswith("_error")}
            warned = warning_line(v for v in got if v)
        else:
            p["drc"] = "pending"
        mine = _signs(_zones_of(p))
        for k, var in enumerate(p.get("variants") or []):
            zs = _zones_of(p, k)
            var["drc"] = ("unavailable" if lost or any(z.key in self.unchecked for z in zs)
                          else "passed" if self.is_clean((offered - mine) | _signs([*_vias_of(p), *_tracks_of(p), *zs]))
                          else "pending" if k == p.get("chosen", 0) else "when_chosen")
        p["rules"] = {"project": project, "fab": fab if self.gate[0] else "none", "reason": reason, "notes": list(notes.values()), "warned": warned,
                      "rejected": self.rejected.get(f["id"], [])}

    def _decisions(self, result: dict, setup) -> None:
        result["fab"] = self.fab_view(result)
        result["questions"] = self.asking.view(self.path, self.sha1, setup)
        for f in result["findings"]:
            fid = f["id"]
            f.pop("waiver", None)
            if fid in setup.waivers:
                f["decision"], f["waiver"] = "waived", setup.waivers[fid]
            elif fid in setup.accepted:
                f["decision"] = "accepted"
            elif fid in self.skipped:
                f["decision"] = "skipped"
            else:
                f["decision"] = None
        offered = _signs(_items(self.offered(result)))  # after every decision: a waived fix is not offered
        for f in result["findings"]:
            self._rules_passed(f, offered)
        result["batch"] = batch_summary(setup, result["findings"])
        result["lists"] = list_summary(result["findings"], result["coverage"]["checks"])  # an entry goes on without its waived part

    def patch_decisions(self, setup) -> None:
        """Reflect decisions in the current result without a full re-analysis."""
        with self.lock:
            self._decisions(self.result, setup)
            self.bump()

    def note_setup(self) -> None:
        """The setup file may have been spoilt, mended or put aside since the analysis: say it as it is now."""
        with self.lock:
            if self.result and self.path:
                notes, was = setup_notes(self.path), self.result["warnings"]
                old = [w for w in was if w["code"].startswith("setup_")]
                if old != notes:
                    self.result["warnings"] = [w for w in was if w not in old] + notes
                    self.bump()

    def bump(self) -> None:
        """``result`` was changed in place (``lock`` held)."""
        self.version += 1
        self.result["version"] = self.version


state = State()

# reads, and calls that only act on KiCad: fine while a batch is being written
DURING_WRITE = ("/api/loops/detail", "/api/loops/validate", "/api/loops/try", "/api/moves/pick", "/api/moves/preview", "/api/moves/dropped/seen", "/api/fix/via/try", "/api/kicad/select", "/api/kicad/view/restore",
                "/api/feed/local", "/api/pointer", "/api/view", "/api/view/shown", "/api/check/cancel", "/api/caps/cancel")
ANY_BOARD = ("/api/open", "/api/status", "/api/projects")


def _same_board(request: Request) -> None:
    """A window sends the board it shows (``X-Board``). There is one open board per server, and
    another window may have changed it: then nothing is read or changed in its name."""
    want = request.headers.get("x-board")
    if want and state.path and unquote(want) != str(state.path) and request.url.path not in ANY_BOARD:
        raise HTTPException(412, f"another window opened {state.path.name}; this one still shows {Path(unquote(want)).name}")


def _busy_409() -> HTTPException:
    what = (state.writing or {}).get("what", "A write")
    return HTTPException(409, f"{what} is still running; try again when it has finished")


async def _guard(request: Request) -> None:
    _same_board(request)
    if state.writing and request.method == "POST" and request.url.path not in DURING_WRITE:
        raise _busy_409()


app = FastAPI(title="EMC routing advisor", docs_url="/api/docs", openapi_url="/api/openapi.json", dependencies=[Depends(_guard)])


LOCAL_NAMES = ("127.0.0.1", "localhost", "[::1]")
DEV_PORT = 5173  # `npm run dev`: its proxy puts our own address in Host and leaves the page's Origin


class LocalOnly:
    """Around every route and file: only this server's own page, the dev page and local programs get in.

    Binding to localhost does not keep other web pages out: the user's browser can post here for them, or
    be led here under a foreign name that points at 127.0.0.1 (DNS rebinding)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        why = self.refusal(scope) if scope["type"] == "http" else ""
        await (JSONResponse({"detail": why}, 403) if why else self.app)(scope, receive, send)

    @staticmethod
    def refusal(scope) -> str:
        def values(name: bytes) -> list[str]:
            return [v.decode("latin-1").strip().lower() for k, v in scope["headers"] if k.lower() == name]

        port = scope["server"][1]  # the port the connection came in on
        own = {f"{n}:{port}" for n in LOCAL_NAMES} | (set(LOCAL_NAMES) if port == 80 else set())
        hosts = values(b"host")
        if len(hosts) != 1 or hosts[0] not in own:
            return f"This server only answers as localhost:{port}"
        if scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return ""
        pages = {f"http://{h}" for h in own} | {f"http://{n}:{DEV_PORT}" for n in LOCAL_NAMES}
        if any(o not in pages for o in values(b"origin")) or "cross-site" in values(b"sec-fetch-site"):
            return "Another web page may not change anything here"
        return ""


app.add_middleware(LocalOnly)


@contextmanager
def _write_job(request: Request, what: str):
    """The one write that may run. Yields a function that says which step it is at (shown in every window)."""
    with state.lock:
        if state.writing:
            raise _busy_409()
        state.writing = {"what": what, "step": "Starting", "since": time.time()}
    try:
        with state.work:
            _same_board(request)
            yield lambda step: state.writing.update(step=step)
    finally:
        state.writing = None


def _reply(**extra) -> JSONResponse:
    """The current analysis (as ``analysis`` next to ``extra``, if any). Turned into JSON under the
    lock: another thread may be marking decisions in it."""
    with state.lock:
        return JSONResponse({**extra, "analysis": state.result} if extra else state.result)


class OpenReq(BaseModel):
    path: str


class SetupPatch(BaseModel):
    roles: dict[str, str | None] | None = None
    stackup: dict | None = None
    connectors: dict[str, str | None] | None = None
    enclosure: str | None = None
    edge_ns: dict[str, float | None] | None = None
    fab_build: str | None = None  # "" or null: not checked against a fab
    confirm: list[str] | None = None
    unconfirm: list[str] | None = None


class DecideReq(BaseModel):
    id: str
    action: str  # accept | unaccept | skip | unskip | waive | unwaive | choose
    reason: str = ""
    variant: int | None = None  # for fixes with variants (switch-node trim)
    density: float | None = None  # choose, for ground stitching: no overlapping ground farther than this from a via, in mm
    ids: list[str] = []  # the others decided with it: of the same fault (skip, waive and their undoing), or the parts of one connector's entry


class ApplyReq(BaseModel):
    target: str  # "board" | "copy"
    overwrite: bool = False  # replace a copy that is already there


class RollbackReq(BaseModel):
    batch_id: str


class OpenInKicadReq(BaseModel):
    path: str | None = None


class SelectReq(BaseModel):
    uuids: list[str]
    zoom: bool = True
    front: bool = False  # and the board editor to the front: only straight from the user's click


def _require() -> tuple[Path, dict]:
    if state.path is None or state.result is None:
        raise HTTPException(409, "no board open")
    return state.path, state.result


@app.post("/api/open")
def open_board(req: OpenReq):
    try:
        state.open(req.path)
        return _reply()
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except UnsupportedBoardFormat as e:  # says itself what to do
        raise HTTPException(422, str(e))
    except Exception as e:  # parsing a foreign file can fail in many ways
        raise HTTPException(422, f"{type(e).__name__}: {e}")


@app.post("/api/reanalyse")
def reanalyse():
    """Read the saved file again. While KiCad is writing it, it can be cut short or missing for a
    moment: that is retried for a few seconds before it counts as a failure."""
    path, _ = _require()
    desk.hold(path)
    with state.work:
        _still(path)
        for wait in (0.4, 0.8, 1.6, 0):
            try:
                if file_fingerprint(path)["sha1"] != state.sha1 or rules_key(path) != state.gate[1]:
                    state.open(path)  # else another window already had it read
                return _reply()
            except Exception as e:
                err = e
            time.sleep(wait)
        state.unreadable = {"stamp": _stamp(path), "reason": str(err) or type(err).__name__}
        raise HTTPException(422, f"{path.name} could not be read: {state.unreadable['reason']}")


def _still(path: Path) -> None:
    """After waiting for ``work``: never switch every window back to a board that was left meanwhile."""
    if state.path != path:
        raise HTTPException(412, f"another window opened {state.path.name} in the meantime")


def _stamp(path: Path) -> tuple | None:
    try:
        st = path.stat()
        return st.st_mtime, st.st_size
    except OSError:
        return None


@app.post("/api/setup")
def update_setup(patch: SetupPatch):
    """Merge the user's confirmations into the sidecar, save it, and re-rank."""
    path, res = _require()
    if patch.fab_build:
        b = next((b for b in list_builds() if b["id"] == patch.fab_build), None)
        have = len(res["board"]["copper_layers"])
        if b and b["layers"] != have:
            raise HTTPException(422, f"{b['name']} is for {b['layers']} copper layers and this board has {have}")
    try:
        setup = apply_patch(load_setup(path), patch.model_dump(exclude_unset=True))
    except ValueError as e:
        raise HTTPException(422, str(e))
    try:
        save_setup(path, setup)
    except OSError as e:
        raise HTTPException(500, f"could not save the setup file next to the board: {e}")
    return _reopen(path)


def _reopen(path: Path) -> JSONResponse:
    """Analyse again after an answer was saved. If the board file cannot be read just now, say so;
    the answer is kept either way."""
    try:
        with state.work:
            _still(path)
            state.open(path)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(422, f"your answer is saved, but {path.name} could not be read again ({e})")
    return _reply()


@app.post("/api/check/retry")
def check_retry():
    """Check again what could not be checked (KiCad was busy, or a rules file was mended)."""
    path, _ = _require()
    with state.work:
        _still(path)
        state._halted = None
        state.open(path)  # reads the project's rules again too
        if any(m.drc == "unchecked" for m in state.moves.values()):
            _check_moves()
        with state.lock:
            if state.order and state.order["summary"] and not state.order["summary"]["ran"]:
                state.order = None
        state.start_order()
    return _reply()


STOPPED = "you stopped the check before it finished"


@app.post("/api/check/cancel")
def check_cancel():
    """Stop KiCad. What was being checked then counts as not checked, never as passed. During a write only
    the check of the batch can be stopped, and then nothing is written."""
    _require()
    if state.writing:
        if (run := state._write_run) is None:
            raise HTTPException(409, "the batch has been checked and is being written; it cannot be stopped any more")
        run.stop(STOPPED)
    else:
        with state.lock:
            if state.check["state"] == "running":
                state._halted = state._at()
            waiting = [m for m in state.moves.values() if m.drc == "pending"]
            if waiting:
                state._moves_gen += 1  # what that run still says does not count
                state.moves_version += 1
            for m in waiting:
                m.drc, m.drc_notes = "unchecked", [STOPPED]
                state.move_rules[m.id] = {"project": "not_run", "fab": "not_run" if state.gate[0] else "none", "reason": STOPPED, "notes": [], "warned": "", "rejected": []}
        for run in (state._run, state._moves_run, state._order_run):
            run.stop(STOPPED)
        if state._halted:
            state.start_check()  # starts nothing now: it says so, and marks what was not checked
    return {"stopped": True}


class CompareReq(BaseModel):
    kind: str  # last | opened | pinned | pin (keep the version open now) | backup | file | commit
    value: str = ""  # the backup's name, the file's path or the commit


@app.get("/api/changes/versions")
def changes_versions():
    """What the board can be compared with."""
    path, _ = _require()
    return {**state.history.versions(), "backups": [{k: b[k] for k in ("name", "at", "same")} for b in backups(path)], "commits": commits(path)}


@app.post("/api/changes/compare")
def changes_compare(req: CompareReq):
    """Choose what to compare with. Versions not analysed yet are read in the background, never written."""
    path, _ = _require()
    v = req.value.strip()
    load = {"backup": lambda setup: Baseline.from_backup(path, v, setup), "commit": lambda setup: Baseline.from_commit(path, v, setup),
            "file": lambda setup: Baseline.from_file(resolve_board_path(v), setup)}.get(req.kind)
    if load and not v:
        raise HTTPException(422, "say which version to compare with")
    history = state.history
    try:
        history.choose(req.kind, load)
    except ValueError as e:
        raise HTTPException(409, str(e))
    state._compared(history)
    return _reply()


class PartsReq(BaseModel):
    gnd_via: dict | None = None  # {size, drill}; None: the board's most used ground via
    stitch_cap: dict | None = None  # {lib_id, value, footprint}; None: generic advice


@app.get("/api/parts")
def parts_options():
    """Via sizes and capacitors to build fixes from, and what you picked."""
    from .board import load_board
    from .parts import cap_options, usable, via_options

    path, _ = _require()
    with state.geo:
        board = load_board(path)
        rules_default = design_rules(board, use_pick=False)
    caps, why = usable(board, cap_options(board))
    return {"vias": via_options(board, rules_default), "caps": caps, "caps_note": why, "chosen": load_setup(path).parts}


@app.post("/api/parts")
def parts_choose(req: PartsReq):
    """Keep your via size and stitching cap; proposals and fix text use them from now on."""
    path, _ = _require()
    setup = load_setup(path)
    setup.parts = {k: v for k, v in req.model_dump().items() if v}
    try:
        save_setup(path, setup)
    except OSError as e:
        raise HTTPException(500, f"could not save the setup file next to the board: {e}")
    return _reopen(path)  # also builds a new mover, whose placer holds the via size


def _choose_density(path: Path, setup, f: dict, req: DecideReq) -> JSONResponse:
    """Stitch denser, or back at the rule of thumb. All is planned again: the vias of one fix are in the way of the next ones."""
    has = (f.get("preview") or {}).get("density")
    if req.action != "choose" or not has:
        raise HTTPException(422, "this finding has no density to choose")
    if not has["floor"] <= req.density <= has["rule"]:
        raise HTTPException(422, f"the density goes from {has['floor']:g} to {has['rule']:g} mm")
    if req.density == has["rule"]:
        setup.densities.pop(f["id"], None)
    else:
        setup.densities[f["id"]] = {"mm": req.density, "vias": sum(s[2] > req.density for s in has["steps"])}
    save_setup(path, setup)
    with state.lock:  # new spots may be tried again; what KiCad rejected stays rejected
        for k, r in state.drc.items():
            if (r.get("last") or {}).get("finding") == f["id"]:
                state.drc[k] = {**r, "last": None}
    return _reopen(path)


@app.post("/api/decide")
def decide_on(req: DecideReq):
    path, res = _require()
    f = next((f for f in res["findings"] if f["id"] == req.id), None)
    if f is None:
        raise HTTPException(404, "that finding is not in the current analysis")
    setup = load_setup(path)
    if req.density is not None:
        return _choose_density(path, setup, f, req)
    whole = [f] + [x for x in res["findings"] if x["id"] in req.ids and x["id"] != req.id]
    if req.action in ("skip", "unskip"):
        for x in whole:
            (state.skipped.add if req.action == "skip" else state.skipped.discard)(x["id"])
        if req.action == "skip":
            ids = {x["id"] for x in whole}
            setup.accepted = [x for x in setup.accepted if x not in ids]
    else:
        if req.action == "accept":  # all of them or none
            if any(not x.get("preview") for x in whole):
                raise HTTPException(409, "this finding has no fix to accept")
            if lost := next((x for x in whole if x["preview"]["drc"] == "unavailable"), None):
                raise HTTPException(409, f"this fix could not be checked, so it cannot go into the batch: {lost['preview']['rules']['reason']}")
        variants = (f.get("preview") or {}).get("variants") or []
        if req.variant is not None and not 0 <= req.variant < len(variants):
            raise HTTPException(422, "no such variant")
        try:
            for x in whole if req.action != "choose" else [f]:
                decide(setup, x, req.action, req.reason, req.variant if x is f else None)
        except ValueError as e:
            raise HTTPException(422, str(e))
        if req.action != "choose":
            state.skipped -= {x["id"] for x in whole}
        if req.variant is not None:
            with state.lock:
                p = f["preview"]
                p["chosen"] = req.variant
                p["drc"] = "pending"  # until it is known whether just this was checked: no pass of the other variant is left over
                var = variants[req.variant]
                p["after"] = var["after"]
    save_setup(path, setup)
    if req.action == "unwaive" and any(x["list_reason"] == WAIVED for x in whole):  # waived since before the analysis: it has no place and no fix yet
        return _reopen(path)
    state.patch_decisions(setup)
    state.start_check(asked=req.variant is not None)  # a waiver taken back or another variant may be offered together for the first time
    if req.action in ("waive", "unwaive"):
        state.start_questions()  # nothing is asked for the sake of a finding you waived
    return _reply()


# ---- hot loops: proposed by loops.py, confirmed, corrected or drawn by you -------------------------


class LoopReq(BaseModel):
    action: str  # confirm | correct | reject | draw | fine | not_fine | forget | leave | unleave (a part whose loop is not known)
    id: str = ""  # of the loop; of the part for leave and unleave
    steps: list[dict] = []  # correct, draw: [{"ref", "pin", "pad"}] in order
    return_net: str = ""
    note: str = ""


class LoopTryReq(BaseModel):
    id: str = ""
    steps: list[dict] = []
    return_net: str = ""
    whole: bool = True
    moves: list[dict] = []  # [{"ref", "dx", "dy", "turn"}]
    swap: list[str] = []  # [part in the loop, part to take its place]
    step: bool = False  # for the detail: only the next step


class LoopNoteReq(BaseModel):
    id: str = ""  # the loop a move was tried on
    moves: list[dict] = []
    remove: str = ""  # or the note to take away


@contextmanager
def _loop_ctx():
    """The open board's context for loops.py, one user at a time; what it refuses becomes a 4xx with its own words."""
    path, _ = _require()
    with state.geo:
        try:
            ctx, answers = state.mover().ctx, load_setup(path).loops
            if getattr(ctx, "loop_answers", None) != answers:  # given while this board version was being analysed
                loops.refresh(ctx, loops.load_loops(answers))
                ctx.loop_answers = answers
            yield path, ctx
        except KeyError as e:
            raise HTTPException(404, str(e.args[0]) if e.args else "that loop is not on the board as it is now")
        except ValueError as e:
            raise HTTPException(422, str(e))


def _node(board: Board, owner: str, net: str) -> str:
    """What to call a loop's switching node: its net, or the pins on it where KiCad made the name up. It tells the outputs of one chip apart."""
    if net and not net.startswith(("Net-(", "unconnected-(")):
        return net.lstrip("/").replace("{slash}", "/")
    pins = [p.pinfunction for fp in board.footprints if fp.ref == owner for p in fp.pads if net and p.net == net and p.pinfunction]
    return " ".join(dict.fromkeys(pins[:2]))


def _loop_list(path: Path, view: dict | None = None) -> dict:
    """The loop list with your notes (``geo`` held). Worked out once per board version and set of answers."""
    mv, setup = state.mover(), load_setup(path)
    key = json.dumps(setup.loops, sort_keys=True)
    if view is None and state._loops and state._loops[0] is mv and state._loops[1] == key:
        view = state._loops[2]
    if view is None:
        view = loops.loop_view(mv.ctx)
    if view is not (state._loops or (0, 0, 0))[2]:
        for l in view["loops"]:
            l["node"] = _node(mv.ctx.board, l["owner"], l["switch_net"])
            # you said its length is fine and it has not grown since: nothing is asked
            l["quiet"] = l["fine"] is not None and not l["look"] and l["measured"].get("length", 1e9) <= l["fine"] + loops.GROWN_MM
    state._loops = (mv, key, view)
    left = setup.loops_left
    return {**view, "not_known": [{**x, "left": left.get(x["ref"]) == x["reason"]} for x in view["not_known"]],
            "notes": setup.loop_notes, "sha1": state.sha1}


def _measured(ctx, loop_id: str, steps: list[dict], return_net: str = "") -> dict:
    """That loop with another path, measured but not kept."""
    loop = loops.resolve(ctx, loops.correct(ctx, [], loop_id, steps, return_net)[0])
    loops.measure(ctx, loop)
    return loops.to_dict(ctx, loop)


def _save_answers(path: Path, setup) -> None:
    try:
        save_setup(path, setup)
    except OSError as e:
        raise HTTPException(500, f"could not save the setup file next to the board: {e}")


def _rerank_soon(path: Path) -> None:
    """Findings and their order after an answer about a loop, in the background: the next loop does
    not wait for it. Answers given meanwhile are taken together in one more run."""
    with state.lock:
        state._rerank_again = True
        if state.reranking == "running":
            return
        state.reranking = "running"

    def run() -> None:
        why = ""
        while True:
            with state.lock:
                if not state._rerank_again:
                    state.reranking = why
                    return
                state._rerank_again = False
            why = ""
            try:
                with state.work:
                    if state.path == path:  # else it is analysed with the answers when it is opened again
                        state.open(path)
            except Exception as e:  # e.g. a half-written file: the next analysis has the answers
                why = str(e) or type(e).__name__

    threading.Thread(target=run, daemon=True).start()


@app.get("/api/loops")
def loop_list():
    """Every power stage's loop. Not part of the analysis: the page asks for it once it is drawn."""
    with _loop_ctx() as (path, _):
        return JSONResponse(_loop_list(path))


@app.get("/api/loops/pins")
def loop_pins():
    """Pad uuid -> its number, for picking pads on the board."""
    _require()
    with state.lock:
        board, sha1 = state.board, state.sha1
    return {"sha1": sha1, "pins": {p.uuid: str(p.number) for fp in board.footprints for p in fp.pads}}


@app.post("/api/loops/detail")
def loop_detail(req: LoopTryReq):
    """What could take each step's place, and the path through the larger capacitor if there is one. "step" is there if it is
    known already; else ask again with ``step``: it can take 0.3 s, and the loop is drawn without it."""
    with _loop_ctx() as (path, ctx):
        if req.step:
            return JSONResponse({"step": loops.next_step(ctx, req.id)})
        loop = next((x for x in _loop_list(path)["loops"] if x["id"] == req.id), None)
        if loop is None:
            raise HTTPException(404, "that loop is not on the board as it is now")
        big, larger = loop.get("larger_cap"), None
        if big and loop.get("cap"):
            try:
                larger = _measured(ctx, req.id, loops.swapped(ctx, req.id, loop["cap"], big["ref"]), loop["return_net"])
            except ValueError:
                pass  # its numbers stay in the list; there is only no second path to draw
        known = "_next" in loops.get_loop(ctx, req.id).__dict__
        return JSONResponse({"alternatives": loops.alternatives(ctx, req.id), "larger": larger, **({"step": loops.next_step(ctx, req.id)} if known else {})})


@app.post("/api/loops/validate")
def loop_validate(req: LoopTryReq):
    """Do these steps join, and with ``id``: what would that loop measure? With ``swap``: its path with one part in another's place."""
    with _loop_ctx() as (_, ctx):
        steps = loops.swapped(ctx, req.id, *req.swap) if len(req.swap) == 2 else req.steps
        out = loops.validate(ctx, steps, req.return_net, req.whole)
        known = req.id and any(l["id"] == req.id for l in _loop_list(state.path)["loops"])
        return JSONResponse({**out, "sent": steps, "loop": _measured(ctx, req.id, steps, req.return_net) if known and req.whole and out["ok"] else None})


@app.post("/api/loops/try")
def loop_try(req: LoopTryReq):
    """The loop with parts moved. Nothing is written, here or on the board."""
    with _loop_ctx() as (_, ctx):
        return JSONResponse(loops.recompute(ctx, req.id, req.moves))


@app.post("/api/loops/decide")
def loop_decide(req: LoopReq):
    """Keep what you said about a loop. The new loop list comes back at once; findings follow."""
    with _loop_ctx() as (path, ctx):
        setup = load_setup(path)
        if req.action in ("leave", "unleave"):
            row = next((x for x in _loop_list(path)["not_known"] if x["ref"] == req.id), None)
            if row is None:
                raise HTTPException(404, f"{req.id} is no longer listed")
            setup.loops_left.pop(req.id, None)
            if req.action == "leave":
                setup.loops_left[req.id] = row["reason"]
            _save_answers(path, setup)
            return JSONResponse({"loops": _loop_list(path), "id": req.id})
        items, lid = loops.load_loops(setup.loops), req.id
        if req.action == "confirm":
            items = loops.confirm(ctx, items, lid, req.note)
        elif req.action == "correct":
            items = loops.correct(ctx, items, lid, req.steps, req.return_net, req.note)
        elif req.action == "reject":
            items = loops.reject(ctx, items, lid, req.note)
        elif req.action == "draw":
            items, lid = loops.draw(ctx, items, req.steps, req.return_net, req.note)
        elif req.action == "fine":
            items = loops.fine(ctx, items, lid, req.note)
        elif req.action == "not_fine":
            items = loops.not_fine(items, lid)
        elif req.action == "forget":
            items = loops.forget(items, lid)
        else:
            raise HTTPException(422, f"unknown action {req.action!r}")
        setup.loops = loops.dump_loops(items)
        _save_answers(path, setup)
        view = loops.refresh(ctx, items)
        ctx.loop_answers = load_setup(path).loops
        out = {"loops": _loop_list(path, view), "id": lid}
    _rerank_soon(path)
    return JSONResponse(out)


# ---- the open questions: questions.py chooses them, only you answer them -----------------------------


class AnswerReq(BaseModel):
    id: str  # of the question
    answer: str = ""  # one of its choices, or "unsure"


def _answered(path: Path, res: dict, setup, qid: str, note: str = "", loop: str = "", joined: list[str] | None = None) -> JSONResponse:
    """Save, analyse again, and say what that did to the main list. ``loop``: the one the answer was about. ``joined``: the
    grounds of circuits that you said may be connected."""
    _save_answers(path, setup)
    out = _reopen(path)
    if joined:
        with state.geo:
            iso = state.mover().ctx.isolation if state.path == path else None
        if iso and getattr(iso, "overruled", "") and iso.crosses(joined):
            note = f"{iso.overruled}."  # otherwise you would not be told that your answer changed nothing
    with state.lock:
        now = state.result if state.path == path else None
        if now is None:
            return out
        did = questions.effect(res["findings"], now["findings"], set(setup.waivers))
        if loop and any(f["extra"].get("loop_id") == loop and f["extra"].get("move") for f in now["findings"]):
            note = "A move that makes the loop smaller is now suggested on its finding."
        text = did["text"]
        held = lambda r: {f["id"] for f in r["findings"] if f["list"] == "main" and f["extra"].get("fix_waits_for")}  # noqa: E731
        freed = len((held(res) - held(now)) & {f["id"] for f in now["findings"] if f["list"] == "main"})
        if freed and not did["fixes"]:  # advice in words, which nothing else counts
            more = f"{freed} fix{'es' if freed > 1 else ''} no longer wait{'' if freed > 1 else 's'} for an answer."
            text = f"{text} {more}" if any(did[k] for k in ("added", "gone", "noted", "changed")) else more
        state.asking.effect = {"id": qid, "text": " ".join(filter(None, (text, note)))}
        now["questions"] = state.asking.view(path, state.sha1, setup)
        state.bump()
    return _reply()


@app.post("/api/questions/answer")
def question_answer(req: AnswerReq):
    """Keep your answer to an open question, or another one to a question you answered in this run."""
    with state.work:
        with _loop_ctx() as (path, ctx):
            q, setup, res = state.asking.question(req.id, path, state.sha1), load_setup(path), state.result
            ctx.loop_answers = None  # whatever happens next, they are read from the file again
            if req.id in setup.asked:
                setup = questions.undo(setup, req.id)
                loops.refresh(ctx, loops.load_loops(setup.loops))  # the loop is again as it was before that answer
            new = questions.answer(ctx, setup, q, req.answer)
        return _answered(path, res, new, req.id, LOOP_NOTE.get(req.answer, "") if q.kind == "loop" else "", (new.asked.get(req.id, {}).get("set", {}).get("loop") or {}).get("id", ""),
                         q.nets if q.kind == "isolation" and req.answer == "joined" else None)


@app.post("/api/questions/undo")
def question_undo(req: AnswerReq):
    """Take an answer back. What you changed by hand since stays."""
    with state.work:
        path, res = _require()
        try:
            setup = questions.undo(load_setup(path), req.id)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return _answered(path, res, setup, req.id)


def _move_text(m: dict) -> str:
    """"3.1 mm left, 0.5 mm up, turned 90°" (y grows downwards)."""
    dx, dy, turn = (float(m.get(k) or 0) for k in ("dx", "dy", "turn"))
    out = [f"{abs(v):.1f} mm {neg if v < 0 else pos}" for v, neg, pos in ((dx, "left", "right"), (dy, "up", "down")) if abs(v) >= 0.05]
    if turn % 360:
        out.append(f"turned {turn % 360:g}°")
    return ", ".join(out) or "not moved"


@app.post("/api/loops/note")
def loop_note(req: LoopNoteReq):
    """Keep a move that was tried, as a line of text with its numbers, or take one away. The board is not changed."""
    with _loop_ctx() as (path, ctx):
        setup = load_setup(path)
        if req.remove:
            setup.loop_notes = [x for x in setup.loop_notes if x["id"] != req.remove]
        else:
            now = next((x for x in _loop_list(path)["loops"] if x["id"] == req.id), None)
            if now is None or not req.moves:
                raise HTTPException(422, "there is no move to keep")
            then = loops.recompute(ctx, req.id, req.moves)
            a, b = now["measured"], then["measured"]
            text = "; ".join(f"{m['ref']}: {_move_text(m)}" for m in req.moves)
            if a.get("length") is not None and b.get("length") is not None:
                text += f", loop {a['length']:.1f} → {b['length']:.1f} mm, area {a['area']:.1f} → {b['area']:.1f} mm²"
            if then.get("change"):
                text += {"better": ": smaller loop", "worse": ": larger loop", "mixed": ": mixed, one up and one down", "same": ": same size"}[then["change"]["verdict"]]
            if then.get("cap") != now.get("cap"):
                text += f", then through {then['cap'] or 'no capacitor'}"
            if then.get("overlaps"):
                text += f" (overlaps {', '.join(then['overlaps'])})"
            setup.loop_notes.append({"id": uuid.uuid4().hex[:8], "loop": req.id, "title": now["title"], "text": text, "moves": req.moves, "at": time.time()})
        _save_answers(path, setup)
        return JSONResponse(_loop_list(path))


class ViaDragReq(BaseModel):
    finding_id: str
    index: int = 0
    at: list[float] | None = None  # None (on place): forget your spot, back to the planner's


def _via_drag(req: ViaDragReq) -> tuple[dict, dict]:
    from .fixes import drag_return_via

    _, res = _require()
    f = next((x for x in res["findings"] if x["id"] == req.finding_id), None)
    p = (f or {}).get("preview") or {}
    if f is None or f["check"] != "return_via" or not 0 <= req.index < len(p.get("vias") or []):
        raise HTTPException(404, "no such proposed via (the board was re-analysed?)")
    mv = state.mover()
    others = [v for g in res["findings"] if g["id"] != f["id"] and g.get("preview") for v in _vias_of(g["preview"])]
    return f, drag_return_via(mv.ctx, mv.placer, (f.get("extra") or {}).get("vias") or [], p["vias"], req.index, req.at, others)


def _via_try_impl(req: ViaDragReq):
    """Live, while you drag a proposed ground via: where it would land and what it does."""
    if req.at is None:
        raise HTTPException(422, "at is required")
    return _via_drag(req)[1]


@app.post("/api/fix/via/try")
def via_try(req: ViaDragReq):
    with state.geo:
        return _via_try_impl(req)


def _via_place_impl(req: ViaDragReq):
    """Drop: keep the via there (it is planned there from now on) and have KiCad's DRC check it."""
    path, res = _require()
    f = next((x for x in res["findings"] if x["id"] == req.finding_id), None)
    if f is None or not (f.get("preview") or {}).get("vias"):
        raise HTTPException(404, "no such proposed via")
    setup = load_setup(path)
    serves = (f["preview"]["vias"][req.index].get("serves") or []) if req.index < len(f["preview"]["vias"]) else []
    if req.at is None:
        for u in serves:
            setup.via_spots.pop(u, None)
    else:
        _, r = _via_drag(req)
        if not r["ok"]:
            raise HTTPException(409, r["reason"])
        for u in r["via"]["serves"][:1]:
            setup.via_spots[u] = list(r["via"]["at"])
        with state.lock:
            p = f["preview"]
            p["vias"][req.index] = r["via"]
            p["after"] = r["after"]
            state._decisions(res, setup)  # the new spot has no verdict yet
            state.bump()
    save_setup(path, setup)
    state.start_check(asked=True)  # KiCad DRC on the new spot; the loop re-analyses with your spot afterwards
    return path


@app.post("/api/fix/via/place")
def via_place(req: ViaDragReq):
    with state.geo:
        path = _via_place_impl(req)
    if req.at is None:
        state.open(path)  # re-plan it (outside ``geo``: see State.work)
    return _reply()


def _current_or_409(path: Path, res: dict) -> None:
    if file_fingerprint(path)["sha1"] != res["board"]["fingerprint"]["sha1"]:
        raise HTTPException(409, "the board changed on disk since the analysis; re-analyse first")


def _kicad_hook(path: Path):
    """None if KiCad does not have the board open. If it does, it must be open in the PCB editor
    we can reach, so it can save first and reload after; then (save, reload) is returned.

    Saving first matters: if KiCad held unsaved edits, the file changes and the analysis no longer
    matches it, so nothing is written and the board is re-analysed instead."""
    hook = kicad_bridge.reload_hook(str(path))  # asked over the API, lock file or not
    if hook is None and not lock_file(path):
        return None
    if hook is None:
        raise HTTPException(409, f"KiCad has {path.name} open in a window the advisor cannot reach, so it cannot reload it after "
                                 "writing. Write to a copy, or close the board in KiCad first.")
    save, _ = hook
    before = file_fingerprint(path)["sha1"]
    try:
        save()
    except Exception as e:
        raise HTTPException(409, f"KiCad did not save {path.name} ({e}); nothing was written")
    if file_fingerprint(path)["sha1"] != before:
        state.open(path)
        raise HTTPException(409, "KiCad had unsaved edits, so it saved them first. The board is being re-analysed; "
                                 "check the batch and write again (moves that no longer fit the board are dropped).")
    return hook


def _write_in_place(path: Path, text: str, hook, base_sha: str | None = None, reopen: bool = True) -> None:
    """Write the board; if KiCad has it open, make KiCad reload it. If the reload fails, undo the write
    so KiCad never holds an older copy that it could save over the new one.

    ``base_sha`` is the file the new text was built (and DRC-checked) from. Right before writing,
    KiCad saves once more: anything edited there in the meantime (the DRC takes many seconds)
    changes the file, and then nothing is written, instead of the reload discarding those edits."""
    if hook is not None:
        try:
            hook[0]()
        except Exception as e:
            raise HTTPException(409, f"KiCad did not save {path.name} ({e}); nothing was written")
    if base_sha is not None and file_fingerprint(path)["sha1"] != base_sha:
        if reopen:
            state.open(path)
        raise HTTPException(409, f"{path.name} changed while the batch was being checked (edits saved in KiCad?). "
                                 "Nothing was written; the board is being re-analysed, so check the batch and write again.")
    old = path.read_text()
    atomic_write(path, text)
    if hook is None:
        return
    try:
        hook[1]()
    except Exception as e:
        atomic_write(path, old)
        raise HTTPException(409, f"KiCad did not reload {path.name} ({e}); the write was undone")
    try:
        # let KiCad write the file once in its own format, so its next save changes nothing
        # unless you edit something (that is how unsaved edits are told apart)
        hook[0]()
    except Exception:
        pass


# ---- stitching capacitors: caps_desk.py has the jobs, here is how they write ----------------------------


@contextmanager
def _caps_write(path: Path, what: str):
    """A write that a job in the background has prepared: it waits for one that is running instead of failing."""
    while True:
        with state.lock:
            if not state.writing:
                state.writing = {"what": what, "step": "Writing", "since": time.time()}
                break
        time.sleep(0.1)
    try:
        with state.work:
            if state.path != path:
                raise stitch_caps.Refused(f"another window opened {state.path.name} in the meantime; nothing was written")
            yield
    finally:
        state.writing = None


def _caps_settle(path: Path) -> bool:
    """KiCad saves the board if it has it open. True if that changed the file."""
    before, hook = file_fingerprint(path)["sha1"], kicad_bridge.reload_hook(str(path))
    if hook is None:
        return False  # if it is open where it cannot be reached, writing it says so
    try:
        hook[0]()
    except Exception as e:
        raise stitch_caps.Refused(f"KiCad did not save {path.name} ({e}); nothing was written") from e
    return file_fingerprint(path)["sha1"] != before


def _caps_put(path: Path, text: str) -> None:
    """Write the board as a batch is written. What KiCad saves on the way must not have changed it."""
    before = file_fingerprint(path)["sha1"]
    try:
        _write_in_place(path, text, _kicad_hook(path), before, reopen=False)
    except HTTPException as e:
        if file_fingerprint(path)["sha1"] != before:
            raise stitch_caps.SavedFirst("KiCad had unsaved changes on the board, so it saved them first. Nothing else was written") from e
        raise stitch_caps.Refused(str(e.detail)) from e


def _batch_copper() -> list[NewVia | NewTrack]:
    """The vias and traces of the accepted fixes: a capacitor keeps clear of them. The other way round nothing is needed: a new
    capacitor is on the board, so the fixes are planned again around it."""
    path, res = _require()
    accepted = set(load_setup(path).accepted)
    vias, tracks, _ = _by_kind(_items([f["preview"] for f in res["findings"] if f["id"] in accepted and f.get("preview")]))
    return [*vias, *tracks]


desk = caps_desk.Desk(lambda: state, _caps_write, _caps_put, lambda: state.kicad_too_old(), _batch_copper, _caps_settle)
caps_desk.add_routes(app, desk, _require, _current_or_409)


@app.post("/api/batch/apply")
def apply_batch(req: ApplyReq, request: Request):
    """Write every accepted, DRC-checked fix in one go: to the board (with a restore point) or to a copy."""
    with _write_job(request, "Writing the batch to a copy" if req.target == "copy" else "Writing the batch") as step:
        return _apply_batch(req, step)


def _apply_batch(req: ApplyReq, step):
    path, res = _require()
    if state.kicad_too_old():
        raise HTTPException(409, f"{state.kicad_too_old()} Nothing was written.")
    step("Checking with KiCad what is open")
    _current_or_409(path, res)
    if req.target not in ("board", "copy"):
        raise HTTPException(422, "target must be 'board' or 'copy'")
    if req.target == "copy" and copy_target(path).exists() and not req.overwrite:
        raise HTTPException(409, f"{copy_target(path).name} already exists. Nothing was written; confirm to replace it.")
    hook = _kicad_hook(path) if req.target == "board" else None
    setup = load_setup(path)
    build = state.gate[0]
    by_id = {f["id"]: f for f in res["findings"]}
    chosen = [by_id[i] for i in setup.accepted if i in by_id and by_id[i].get("preview")]
    moves = list(state.moves.values())
    if not chosen and not moves:
        raise HTTPException(409, "nothing accepted or moved to apply")
    if any(m.drc == "pending" for m in moves):
        raise HTTPException(409, "KiCad DRC is still checking the moves; try again in a few seconds")
    if any(m.drc == "failed" for m in moves):
        raise HTTPException(409, "some moves break a rule; undo them in the batch list first. Nothing was written.")
    # the net and layer: neighbouring pours of one net carry each other's current, so what both take from them adds up
    move_pours = {(z.net, z.layer) for z in merged_zone_edits(state.mover().ctx.board, moves)} if moves else set()
    if lost := next((f for f in chosen if f["preview"]["drc"] == "unavailable"), None):
        raise HTTPException(409, f"some of these fixes could not be checked: {lost['preview']['rules']['reason']} Nothing was written.")
    if any(f["preview"]["drc"] != "passed" for f in chosen):
        raise HTTPException(409, "KiCad DRC is still checking some of these fixes; try again in a few seconds")
    # the whole batch, together, through KiCad's DRC once more: two fixes may clash. What is written is
    # exactly what this checked: the same items, on the same file
    base_sha = res["board"]["fingerprint"]["sha1"]
    step(f"Checking the whole batch against {_rules_text(build)}")
    held: list[dict] = []
    for _ in range(3):
        owner: dict[str, set[str]] = {}
        for f in list(chosen):
            p = f["preview"]
            if any((z.net, z.layer) in move_pours for z in _zones_of(p)):
                # a fix reshaping a pour that a move also cuts: one would undo the other, or both halve one way
                held.append({"finding_id": f["id"], "title": f["title"], "reason": "reshapes a pour that an approved move also changes"})
                chosen.remove(f)
                continue
            for x in _items([p]):
                owner.setdefault(x.key, set()).add(f["id"])
        vias, tracks, zones = _by_kind(_items([f["preview"] for f in chosen]))
        run = state._write_run = kicad_run.Run()
        try:
            with run:
                run.stage(state.took.get((path, build)) or kicad_run.seconds(path.read_text()) * (1.5 if build else 1))
                verdicts = verify(path, vias, tracks, zones, moves, build=build)
                run.check()
        except (DrcUnavailable, kicad_run.Stopped) as e:
            raise HTTPException(503, f"The batch could not be checked, so nothing was written: {run.stopped or e}")
        except WriteRefused as e:
            raise HTTPException(409, str(e))
        finally:
            state._write_run = None
        bad_moves = [m.id for m in moves if not verdicts[m.id]["ok"]]
        if bad_moves:
            raise HTTPException(409, f"{len(bad_moves)} approved move(s) break a rule together with the rest of the batch; "
                                     "undo them in the Moves panel and write again. Nothing was written.")
        bad = {fid for k, r in verdicts.items() if not r["ok"] for fid in owner.get(k, ())}
        if not bad:
            break
        held += [{"finding_id": fid, "title": by_id[fid]["title"], "reason": "breaks a rule together with the rest of the batch: "
                  + next((n["text"] for k, r in verdicts.items() if fid in owner.get(k, ()) for n in r["notes"] if n["kind"].endswith("_error")), "")} for fid in bad]
        chosen = [f for f in chosen if f["id"] not in bad]
        if not chosen and not moves:
            raise HTTPException(409, "every fix in the batch breaks a rule when combined; nothing was written")
    else:
        raise HTTPException(409, "the batch still breaks a rule; nothing was written")
    stamp = time.strftime("%Y-%m-%d %H:%M")
    src = path.read_text()
    if file_fingerprint(path)["sha1"] != base_sha:
        raise HTTPException(409, f"{path.name} changed while the batch was being checked (edits saved in KiCad?). Nothing was written; check the batch and write again.")
    if list(state.moves.values()) != moves:
        raise HTTPException(409, "the moves changed while the batch was being checked. Nothing was written; write again.")
    try:
        text, track_recs, move_zone_rec, _ = apply_moves_text(src, state.mover().ctx.board, moves, f"{stamp} move")
        text, gid = insert_vias(text, vias, stamp, tracks)
        text, zone_rec = apply_zone_edits(text, zones) if zones else (text, {})
    except WriteRefused as e:
        raise HTTPException(409, str(e))
    zone_rec = {**move_zone_rec, **zone_rec}
    record = {
        "id": f"b{int(time.time() * 1000)}",
        "at": time.time(),
        "target": req.target,
        "group": gid,
        "vias": [v.uuid for v in vias] + [t.uuid for t in tracks],
        "zones": zone_rec,
        "track_edits": track_recs,
        "counts": {"vias": len(vias), "tracks": len(tracks) + sum(len(r["segments"]) + len(r["added"]) for r in track_recs),
                   "zones": len(zone_rec), "moves": len(moves)},
        "findings": [{"id": f["id"], "title": f["title"], "metric": f["preview"]["metric_name"], "before": f["preview"]["before"],
                      "after": f["preview"]["after"], "unit": f["preview"]["unit"]} for f in chosen]
        + [{"id": m.id, "title": f"{ {'track': 'Trace', 'via': 'Via'}.get(m.kind, 'Plane edge') } move on {m.layer} ({state.mover().ctx.name(m.net)}): {m.note}",
            "metric": "", "before": None, "after": None, "unit": "", "move": True} for m in moves],
        "held_back": held,
        "rolled_back": None,
        "fab_build": build,
    }
    step("Writing the copy" if req.target == "copy" else "Saving a restore point and writing the board")
    if state.gate != (build, rules_key(path)):  # while the batch was being checked
        raise HTTPException(409, "the project's rules or the fab changed while the batch was being checked; nothing was written. Write again.")
    if req.target == "copy":
        if copy_target(path).exists() and not req.overwrite:
            raise HTTPException(409, f"{copy_target(path).name} already exists. Nothing was written; confirm to replace it.")
        record["written_to"] = str(write_copy(path, text))
        setup = load_setup(path)  # as it is now: the DRC took a while
        # the board has not changed: the batch stays, ready to be written to it. A copy cannot be
        # rolled back, so what a roll back needs is not kept (it is most of a record's size)
        setup.batches.append({**record, "zones": {}, "track_edits": []})
        save_setup(path, setup)
        state.patch_decisions(setup)
        return _reply(record=record)
    record |= {"restore_point": str(make_restore_point(path)), "written_to": str(path), "reloaded_in_kicad": hook is not None}
    # what a roll back needs is on disk before the board changes: a save that fails afterwards loses nothing
    setup = load_setup(path)
    setup.batches.append({**record, "unfinished": True})
    try:
        save_setup(path, setup)
    except OSError as e:
        raise HTTPException(500, f"the record a roll back needs could not be saved next to the board ({e}); nothing was written")
    try:
        _write_in_place(path, text, hook, base_sha)
    except BaseException:
        _forget_unwritten(path, record["id"], text)
        raise
    applied = {f["id"] for f in chosen}
    setup = load_setup(path)
    setup.accepted = [x for x in setup.accepted if x not in applied]
    setup.batches = [record if x.get("id") == record["id"] else x for x in setup.batches]
    unsaved = ""
    try:
        save_setup(path, setup)
    except OSError as e:
        unsaved = f"the batch was written to {path.name} and can be rolled back, but the setup file next to the board could not be updated ({e})"
    state.moves = {}
    step("Re-analysing the written board")
    _reopen_written(path, f"The batch was written to {path.name}")
    if unsaved:
        raise HTTPException(500, unsaved)
    return _reply(record=record)


def _forget_unwritten(path: Path, batch_id: str, text: str) -> None:
    """The write failed: drop the batch's record, unless its copper is on the board after all."""
    try:
        if path.read_text() == text:
            return
        setup = load_setup(path)
        setup.batches = [b for b in setup.batches if b.get("id") != batch_id]
        save_setup(path, setup)
        state.patch_decisions(setup)
    except OSError:
        pass  # the record stays, marked unfinished: rolling it back finds nothing and says so


def _reopen_written(path: Path, done: str) -> None:
    try:
        state.open(path)
    except Exception as e:
        raise HTTPException(500, f"{done}, but analysing it again failed ({e}). The restore point has the board from before.")


@app.post("/api/batch/rollback")
def rollback(req: RollbackReq, request: Request):
    """Remove a batch's vias (and its group) by uuid; later edits to the board are kept."""
    with _write_job(request, "Rolling back the batch") as step:
        return _rollback(req, step)


def _rollback(req: RollbackReq, step):
    path, res = _require()
    step("Taking the batch's changes out")
    _current_or_409(path, res)
    setup = load_setup(path)
    rec = next((b for b in setup.batches if b.get("id") == req.batch_id), None)
    if rec is None:
        if any(b.get("id") == req.batch_id for b in setup.stitch_caps.get("batches", ())):
            raise HTTPException(409, "these are stitching capacitors: they are taken out of the board and the schematic together, in their own list")
        raise HTTPException(404, "no such batch")
    if rec["target"] != "board":
        raise HTTPException(409, f"that batch went to a copy ({rec.get('written_to')}); the board itself was never changed")
    if rec.get("rolled_back"):
        raise HTTPException(409, "that batch was already rolled back")
    hook = _kicad_hook(path)
    base_sha = res["board"]["fingerprint"]["sha1"]
    text = path.read_text()
    # moved segments first, newest first (a later move may build on an earlier one's segments)
    seg_left: list[str] = []
    seg_back = 0
    for te in reversed(rec.get("track_edits") or []):
        if seg_left:
            # a newer move was left as it is; an older one may be what it was built on: leave it too
            seg_left += list(te.get("segments", {}))
            continue
        text, sk = undo_segments(text, te)
        if not sk:
            seg_back += len(te.get("segments", {}))
        seg_left += sk
    text, n = remove_items(text, rec["vias"], rec.get("group"))
    zones = rec.get("zones") or {}
    if seg_left:
        # a segment was edited again in KiCad: putting the old fill back could overlap it
        zones_left, zones_back = list(zones), 0
    else:
        text, zones_left = restore_zones(text, zones)
        zones_back = len(zones) - len(zones_left)
    missing = len(rec["vias"]) - n
    if n == 0 and zones_back == 0 and seg_back == 0:
        raise HTTPException(409, "nothing from that batch is on the board any more in the form it was written")
    make_restore_point(path)
    _write_in_place(path, text, hook, base_sha)
    partial = bool(missing or zones_left or seg_left)
    rec["rolled_back"] = {"at": time.time(), "removed": n, "not_found": missing, "zones_restored": zones_back,
                          "zones_left": zones_left, "segments_restored": seg_back, "segments_left": seg_left,
                          "partial": partial}
    try:
        save_setup(path, setup)
    except OSError as e:
        _reopen_written(path, "The batch was rolled back")
        raise HTTPException(500, f"the batch was taken out of {path.name}, but the setup file next to the board could not be updated ({e}), so it is still listed as applied")
    step("Re-analysing the board")
    _reopen_written(path, "The batch was rolled back")
    with state.lock:
        return JSONResponse({**state.result, "rollback": rec["rolled_back"]})


def _open_in_pcbnew(target: Path) -> None:
    cli = kicad_cli()
    app_dir = Path(cli).resolve().parent.parent / "Applications" / "pcbnew.app" if cli else None
    cmd = ["open", "-a", str(app_dir), str(target)] if app_dir and app_dir.exists() else ["open", str(target)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if proc.returncode:
        raise HTTPException(500, proc.stderr.strip() or "could not open KiCad")


# ---- release 5: moves -----------------------------------------------------------------------------


class PickReq(BaseModel):
    at: list[float]
    layers: list[str]
    tol: float = 0.4


def _plan(req: "PlanReq", mid: str):
    """Plan a drag on the board as the moves in the batch leave it. The widths left are measured once it is dropped. A drag on the last move's
    own copper (its green line, or a segment joined to it) is folded into that move."""
    mv = state.mover()
    queued = list(state.moves.values())
    last = queued[-1] if queued else None
    if req.kind == "track":
        if last is not None and touches(last, req.uuid, mv.overlay(queued)):
            before = queued[:-1]
            nxt = mv.overlay(queued).plan_track(req.uuid, tuple(req.grab), tuple(req.drop), queued, mid, push=req.push)
            return compose(last, nxt, mv.overlay(before))
        return mv.overlay(queued).plan_track(req.uuid, tuple(req.grab), tuple(req.drop), queued, mid, push=req.push)
    if req.kind == "zone":
        return mv.overlay(queued).plan_zone(req.uuid, req.edge, tuple(req.grab), tuple(req.drop), queued, mid)
    if req.kind == "via":
        if last is not None and last.kind == "via" and last.via_uuid == req.uuid:
            # dragging the same via again: plan it afresh from where it started, as one move
            to = (last.via_to[0] + req.drop[0] - req.grab[0], last.via_to[1] + req.drop[1] - req.grab[1])
            m = mv.overlay(queued[:-1]).plan_via(req.uuid, last.via_from, to, queued[:-1], last.id if mid != "preview" else mid,
                                                 tries=15 if mid == "preview" else 80)
            m.steps = last.steps + 1
            return m
        return mv.overlay(queued).plan_via(req.uuid, tuple(req.grab), tuple(req.drop), queued, mid,
                                           tries=15 if mid == "preview" else 80)
    raise ValueError("kind must be track, zone or via")


def _check_moves() -> None:
    """KiCad DRC on every queued move together, in the background. A newer change wins."""
    why = state.kicad_too_old()
    with state.lock:
        path, sha1, gate = state.path, state.sha1, state.gate
        state._moves_gen += 1
        state.moves_version += 1
        gen, state.recheck_moves = state._moves_gen, False
        state._moves_run.stop("the moves changed")
        ms = list(state.moves.values())
        for m in ms:
            m.drc, m.drc_notes = "unchecked" if why else "pending", [why] if why else []
        state.move_rules = {}
        if not ms or path is None or why:
            return
        job = state._moves_run = kicad_run.Run()

    def run():
        half: dict = {}
        try:
            with job:
                job.stage(kicad_run.seconds(path.read_text()) * (1.5 if gate[0] else 1))
                verdicts = verify_moves(path, ms, build=gate[0])
        except Exception as e:  # keep the server alive; show why
            half = getattr(e, "project_verdicts", {})
            why = job.stopped or (str(e) if isinstance(e, (DrcUnavailable, WriteRefused)) else f"the check stopped with an error: {type(e).__name__}: {e}")
            verdicts = {m.id: {"ok": None, "errors": [why], "warnings": [], "project": half.get(m.id, {}).get("project", "not_run"), "fab": "not_run",
                               "notes": half.get(m.id, {}).get("notes", [])} for m in ms}
        try:
            same_file = _sha1_or_none(path) == sha1 and rules_key(path) == gate[1]
        except OSError:  # the rules file is being replaced
            same_file = False
        with state.lock:
            if gen != state._moves_gen or state.gate != gate:
                return  # the queue or the rules changed while this ran; a newer check is on its way
            if not same_file:
                # KiCad saved during the check: the verdicts are not for the board shown. They stay
                # pending, and are checked again once the new file is read (or the old one is back)
                state.recheck_moves = True
                return
            for m in ms:
                v = verdicts.get(m.id, {"ok": None, "errors": ["it was not checked"], "warnings": []})
                m.drc = "unchecked" if v["ok"] is None else "passed" if v["ok"] else "failed"
                m.drc_notes = v["errors"] + v["warnings"]
                state.move_rules[m.id] = {"project": v.get("project", "not_run"), "fab": v.get("fab") or ("not_run" if gate[0] else "none"),
                                          "reason": v["errors"][0] if v["ok"] is None and v["errors"] else "", "notes": v.get("notes", []), "warned": warning_line([v]) if v["ok"] else "", "rejected": []}
            state.moves_version += 1

    threading.Thread(target=run, daemon=True).start()


def _sha1_or_none(path: Path) -> str | None:
    try:
        return file_fingerprint(path)["sha1"]
    except OSError:
        return None


def _pick_impl(req: PickReq):
    _require()
    mv = state.mover()
    # the copper as it will be: approved moves and the open proposal, green lines and all
    return {"hit": mv.overlay(list(state.moves.values())).pick(tuple(req.at), req.layers, req.tol)}


@app.post("/api/moves/pick")
def pick(req: PickReq):
    with state.geo:
        return _pick_impl(req)


class PlanReq(BaseModel):
    kind: str  # track | zone | via
    uuid: str
    edge: int = 0
    grab: list[float]
    drop: list[float]
    push: bool = True  # push other nets' traces aside


def _moves_out() -> list[dict]:
    """Each move, with the net's readable name (Net-(D3-K) reads as U4.SW, as in the findings)."""
    if not state.moves:
        return []
    ctx = state.mover().ctx
    return [{**m.to_dict(), "name": ctx.name(m.net), "rules": state.move_rules.get(m.id)} for m in list(state.moves.values())]


def _preview_move_impl(req: PlanReq):
    """The snapped result of a drag in progress, not kept: drawn live while you drag."""
    _require()
    try:
        m = _plan(req, "preview")
    except ValueError as e:
        return {"ok": False, "reason": str(e)}
    return {"ok": True, "after": m.after, "after_w": m.after_w, "width": m.width, "kind": m.kind, "offset": m.offset,
            "via_to": m.via_to, "via_size": m.via_size, "new_vias": [v.to_dict() for v in m.new_vias],
            "cuts": [r for c in m.fill_cuts for r in c.removed], "note": m.note,
            "plane": m.plane, "plane_gaps": m.plane_gaps}


@app.post("/api/moves/preview")
def preview_move(req: PlanReq):
    with state.geo:
        return _preview_move_impl(req)


def _plan_move_impl(req: PlanReq):
    _require()
    state._move_n += 1
    try:
        m = _plan(req, f"m{state._move_n}-{state.session}")
    except ValueError as e:
        raise HTTPException(422, str(e))
    m.status = "approved"  # a drop goes straight into the batch; KiCad DRC checks it next
    if m.steps > 1:
        state.moves.pop(list(state.moves)[-1])  # folded into the last move: replace it
    _queue([*state.moves.values(), m])
    return {"move": state.moves[m.id].to_dict(), "moves": _moves_out()}


def _queue(moves: list[Move]) -> None:
    """These are the planned moves now: what each leaves of a pour is measured again, since it depends on the others, and KiCad checks them."""
    state.moves = {m.id: m for m in with_all_widths(state.mover(), moves)}
    _check_moves()


@app.post("/api/moves/plan")
def plan_move(req: PlanReq, request: Request):
    with state.geo:
        _same_board(request)  # it may have changed while this waited
        if state.writing:
            raise _busy_409()
        return _plan_move_impl(req)


class MoveDecideReq(BaseModel):
    id: str
    action: str  # approve | reject


@app.post("/api/moves/decide")
def decide_move(req: MoveDecideReq):
    """Undo a queued move (``reject``); moves that built on its copper go with it."""
    _require()
    with state.geo:
        m = state.moves.get(req.id)
        if m is None:
            raise HTTPException(404, "no such move (the board may have changed)")
        if req.action != "reject":
            raise HTTPException(422, "moves are approved by dropping them; the only action is reject (undo)")
        gone = {m.id, *(d.id for d in dependents(list(state.moves.values()), m))}
        _queue([x for x in state.moves.values() if x.id not in gone])
        return {"moves": _moves_out()}


class MovesApplyReq(BaseModel):
    target: str = "board"


@app.post("/api/moves/apply")
def apply_moves(req: MovesApplyReq, request: Request):
    """Approved moves are written with the batch (together with accepted fixes)."""
    return apply_batch(ApplyReq(target=req.target), request)


@app.post("/api/kicad/refill")
def kicad_refill(request: Request):
    """Refill zones in KiCad and save; the advisor re-analyses the saved board as usual."""
    with _write_job(request, "Refilling zones in KiCad") as step:
        path, _ = _require()
        step("KiCad is refilling and saving")
        r = kicad_bridge.refill(str(path))
        if not r["ok"]:
            raise HTTPException(409, r["reason"])
        step("Re-analysing the board")
        _reopen_written(path, "KiCad refilled the zones and saved")
        return _reply(ok=True)


@app.get("/api/moves")
def list_moves():
    _require()
    with state.geo:
        return {"moves": _moves_out(), "version": state.moves_version, "dropped": state.dropped}


@app.post("/api/moves/dropped/seen")
def dropped_seen():
    """You have read which moves a save made impossible."""
    state.dropped = []
    state.moves_version += 1
    return {"dropped": []}


@app.post("/api/kicad/open")
def open_in_kicad(req: OpenInKicadReq):
    """Open a board (default: the batch copy) in KiCad's PCB editor as a separate window."""
    path, _ = _require()
    target = Path(req.path) if req.path else copy_target(path)
    if target.suffix != ".kicad_pcb" or not target.exists():
        raise HTTPException(404, f"{target.name} does not exist yet")
    if target.resolve().parent != path.resolve().parent:
        raise HTTPException(403, "only boards next to the open one")
    _open_in_pcbnew(target)
    return {"opened": str(target)}


class SwitchReq(BaseModel):
    beside: bool = False  # open in a separate PCB editor window, leaving KiCad's project alone


def _kicad_app() -> Path | None:
    cli = kicad_cli()
    app_dir = Path(cli).resolve().parents[2] if cli else None  # .../KiCad.app/Contents/MacOS/kicad-cli (often via a symlink)
    return app_dir if app_dir and app_dir.suffix == ".app" and app_dir.exists() else None


@app.post("/api/kicad/switch")
def kicad_switch(req: SwitchReq):
    """Bring the analysed board's project up in KiCad's own project window.

    KiCad's API has no "open file" command, so this hands the board's .kicad_pro to the main KiCad
    app the way Finder does. KiCad then switches project itself, and asks to save any editor with
    unsaved changes before it closes them. With nothing open but the project window, the switch
    just happens. Another board open: answers ``needs: "choice"`` first, so the page can say that
    KiCad is about to close it. ``beside`` opens a separate PCB editor window instead.
    """
    path, _ = _require()
    k = kicad_bridge.status(str(path))
    app_dir = _kicad_app()
    pro = path.with_suffix(".kicad_pro")
    if req.beside:
        _open_in_pcbnew(path)
        return {"done": f"opened {path.name} in a separate PCB editor window"}
    if app_dir is None:
        raise HTTPException(404, "could not find the KiCad app (set KICAD_CLI to its kicad-cli)")
    if not pro.exists():
        raise HTTPException(404, f"no {pro.name} next to the board, so KiCad has no project to switch to; use 'Open in a separate window'")
    if k.get("same_board"):
        subprocess.run(["open", "-a", str(app_dir)], capture_output=True, timeout=20)
        return {"done": "already open in KiCad; brought forward"}
    if k.get("connected") and k.get("open_board"):
        return {"needs": "choice", "open_board": k["open_board"], "open_path": k.get("open_path"), "project": pro.name}
    proc = subprocess.run(["open", "-a", str(app_dir), str(pro)], capture_output=True, text=True, timeout=20)
    if proc.returncode:
        raise HTTPException(500, proc.stderr.strip() or "could not open KiCad")
    return {"done": f"KiCad switched to {pro.name}; open its PCB editor from the project window"}


@app.post("/api/kicad/switch/confirm")
def kicad_switch_confirm():
    """The user said yes: let KiCad switch project (it asks about unsaved changes itself)."""
    path, _ = _require()
    app_dir, pro = _kicad_app(), path.with_suffix(".kicad_pro")
    if app_dir is None or not pro.exists():
        raise HTTPException(404, "no KiCad app or no .kicad_pro next to the board")
    proc = subprocess.run(["open", "-a", str(app_dir), str(pro)], capture_output=True, text=True, timeout=20)
    if proc.returncode:
        raise HTTPException(500, proc.stderr.strip() or "could not open KiCad")
    return {"done": f"KiCad is switching to {pro.name}. It asks before closing anything unsaved"}


@app.get("/api/analysis")
def analysis():
    _require()
    return _reply()


@app.get("/api/board")
def board():
    _require()
    return JSONResponse(state.geometry)


@app.get("/api/planes/pieces")
def plane_pieces():
    """Not part of the analysis: the view asks for it once the page is drawn."""
    _require()
    return JSONResponse(state.pieces())


def _check_view() -> dict:
    """The check line of the page. ``progress``: the KiCad run that is going on, whoever asked for it."""
    out = dict(state.check)
    busy = {"write": state._write_run if state.writing else None, "fixes": state._run if out["state"] == "running" else None,
            "moves": state._moves_run if any(m.drc == "pending" for m in list(state.moves.values())) else None,
            "order": state._order_run if state.order and state.order["state"] == "running" else None}
    for what, run in busy.items():
        if run is not None and not run.stopped:
            return {**out, "progress": {"what": what, **run.view()}}
    return out


@app.get("/api/status")
def status():
    """Does the analysis still match the file on disk?"""
    state.note_setup()
    with state.lock:
        path, res, version, moves_version = state.path, state.result, state.version, state.moves_version
    if path is None or res is None:
        return {"open": False, "session": state.session, "writing": state.writing, **({"refused": state.refused} if state.refused else {})}
    fp = res["board"]["fingerprint"]
    out = {
        "open": True,
        "session": state.session,
        "path": str(path),
        "sha1": fp["sha1"],
        "version": version,
        "moves_version": moves_version,
        "check": _check_view(),
        "writing": state.writing,
        "reranking": state.reranking,
        "pointer": state.feed.pointer,
        "copy_exists": copy_target(path).exists(),
        "analysed_at": res["analysed_at"],
    }
    # a file that could not be read is not worth another try until it changes
    bad = state.unreadable
    if bad and bad["stamp"] == _stamp(path):
        return {**out, "stale": True, "unreadable": bad["reason"]}
    try:
        st = path.stat()
        stale = (st.st_mtime, st.st_size) != (fp["mtime"], fp["size"]) and file_fingerprint(path)["sha1"] != fp["sha1"]
        # Board Setup or the custom rules were changed: what was checked with the old ones does not count
        stale = stale or rules_key(path) != state.gate[1]
    except OSError:
        return {**out, "stale": True, "reason": "board file is gone"}
    if not stale:
        state.unreadable = None  # back to the version that was analysed
        if state.recheck_moves:
            _check_moves()
        if state.asking.cut:
            state.start_questions()  # it gave way to a save, and the file is back as it was
        if state.check["state"] == "running":
            state.start_check()  # does nothing unless the run gave up because the file changed under it
    return {
        **out,
        "kicad_has_it_open": (locked := lock_file(path) is not None),
        "kicad_can_reload": locked and kicad_bridge.reload_hook(str(path)) is not None,
        "caps": desk.watch(path, stale),
        "guides": _guides_view(),
        "stale": stale,
        "file_mtime": st.st_mtime,
    }


@app.get("/api/projects")
def projects(root: str = "~/Documents", depth: int = 4):
    """KiCad projects under ``root`` (newest first) for the open dialog."""
    base = Path(root).expanduser()
    found = []
    t0 = time.time()
    for dirpath, dirnames, filenames in os.walk(base):
        rel = Path(dirpath).relative_to(base)
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".") and not d.endswith("-backups")]
        if len(rel.parts) >= depth:
            dirnames[:] = []
        for f in filenames:
            if f.endswith(".kicad_pro"):
                pcb = Path(dirpath) / (f[: -len(".kicad_pro")] + ".kicad_pcb")
                if pcb.exists():
                    found.append({"name": pcb.stem, "path": str(pcb), "mtime": pcb.stat().st_mtime})
        if time.time() - t0 > 3:
            break
    found.sort(key=lambda p: -p["mtime"])
    return {"root": str(base), "projects": found[:200]}


@app.get("/api/kicad/status")
def kicad_status():
    return kicad_bridge.status(str(state.path) if state.path else None)


@app.post("/api/kicad/select")
def kicad_select(req: SelectReq):
    path, _ = _require()
    try:
        since = time.monotonic()
        out = kicad_bridge.select(str(path), req.uuids, zoom=req.zoom)
        if req.front:  # nothing found: the answer is on the page, so the user stays there
            out["front"] = _front_view(path, "board", kicad_bridge.raise_window(str(path), "board", since, kicad_bridge.CLICK_S)) if out["selected"] else None
        return out
    except kicad_bridge.KiCadUnavailable as e:
        raise HTTPException(503, str(e))


class HandoffReq(BaseModel):
    finding_id: str | None = None
    uuids: list[str] = []  # trace segments, when not from a finding
    rip_up: bool = False  # take the segments up in KiCad so its ratsnest shows what to route
    guide: bool = True


def _handoff_plan(req: HandoffReq) -> dict:
    """What to hand to KiCad: the segments to reroute, the plane gaps under them (as outlines to
    route around), the layer, and a label."""
    from shapely.geometry import Polygon as _P

    _, res = _require()
    mv = state.mover()
    ctx = mv.ctx
    label, layers = "the selection", []
    uuids = list(req.uuids)
    if req.finding_id:
        f = next((x for x in res["findings"] if x["id"] == req.finding_id), None)
        if f is None:
            raise HTTPException(404, "no such finding (the board was re-analysed?)")
        label = f["title"]
        uuids = list(f.get("item_uuids") or [])
        layers = list(f.get("layers") or [])
    tracks = [mv.tracks[u] for u in uuids if u in mv.tracks]
    if not tracks:
        raise HTTPException(409, "nothing to reroute: this has no trace segments")
    rip, rings = [], []
    for t in tracks:
        try:
            ref = ctx.reference_copper(t.layer)
        except Exception:
            ref = _P()
        near = t.line.buffer(2.5)
        void = near if ref.is_empty else near.difference(ref)
        gap_here = bool(ctx.gap_pieces(t.line, t.layer, t.width, t.net))
        if req.finding_id and not gap_here and len(tracks) > 1:
            continue  # only the segments that actually cross a gap are rerouted
        rip.append(t.uuid)
        if req.guide and not ref.is_empty:
            for q in getattr(void, "geoms", [void]):
                if q.geom_type == "Polygon" and q.area > 0.05 and q.intersects(t.line):
                    q = q.simplify(0.03)
                    rings.append([(round(x, 4), round(y, 4)) for x, y in q.exterior.coords])
    # merge overlapping outlines from neighbouring segments
    if rings:
        from shapely.ops import unary_union as _u

        merged = _u([_P(r).buffer(0) for r in rings])
        rings = [[(round(x, 4), round(y, 4)) for x, y in g.simplify(0.03).exterior.coords]
                 for g in getattr(merged, "geoms", [merged]) if g.geom_type == "Polygon"]
    layer = (layers or [tracks[0].layer])[0]
    from .stackup import reference_layers

    seg_layers = list(dict.fromkeys(t.layer for t in tracks))
    view = list(seg_layers)
    for l in seg_layers:
        for r in reference_layers(ctx.board, l):
            if not ctx.fill(r, frozenset(ctx.return_nets)).is_empty and r not in view:
                view.append(r)
    return {"view": view, "rip": rip, "focus": rip or [t.uuid for t in tracks], "rings": rings[:40], "layer": layer, "label": label,
            "net": ctx.name(tracks[0].net), "length": round(sum(mv.tracks[u].line.length for u in rip), 2)}


def _kicad_handoff_impl(req: HandoffReq):
    """Reroute in KiCad: guide drawn on User.Comments, the segments optionally taken up, KiCad
    zoomed there and brought forward. The advisor picks the result up when you save."""
    path, _ = _require()
    plan = _handoff_plan(req)
    try:
        kicad_bridge.when_free(str(path))  # before the guides of the last one go
        if state.guides:
            kicad_bridge.clear_guides(str(path), state.guides)
        out = kicad_bridge.handoff(str(path), plan["rip"] if req.rip_up else [], plan["focus"], plan["rings"],
                                   plan["layer"], plan["label"], plan["view"])
    except kicad_bridge.KiCadUnavailable as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # KiCad API errors
        raise HTTPException(409, f"KiCad did not take the hand-off ({e})")
    state.guides = [*state.saved_guides(), *out["guide_ids"]]  # what is in the file stays known until a save drops it
    if state.view_before is None and out.get("shown_before"):
        state.view_before = out["shown_before"]  # the first hand-off's view is what "restore" goes back to
    out = {k: v for k, v in out.items() if k not in ("guide_ids", "shown_before")}
    if "front" in out:
        out["front"] = _front_view(path, "board", out["front"])
    return {**out, "segments": len(plan["rip"]), "layer": plan["layer"], "net": plan["net"], "length": plan["length"],
            "ripped_up": req.rip_up}


@app.post("/api/kicad/handoff")
def kicad_handoff(req: HandoffReq):
    with state.geo:
        return _kicad_handoff_impl(req)


class FrontReq(BaseModel):
    window: Literal["schematic", "board"] = "schematic"


def _front_view(path: Path, window: str, got: dict) -> dict:
    """What became of a window that was to come to the front. ``text`` is what is left for the user to do, "" if nothing is."""
    sheet = window == "schematic"
    name = path.with_suffix(".kicad_sch" if sheet else ".kicad_pcb").name
    which = f"{'Schematic' if sheet else 'PCB'} Editor window of {name}"
    text = "" if got["raised"] else f"KiCad is in front. If another of its windows covers the board, click the {which}." if got["app"] else f"Click the {which}."
    return {"raised": got["raised"], "app": got["app"], "window": window, "text": text}


@app.post("/api/kicad/front")
def kicad_front(req: FrontReq):
    """A KiCad window to the front: the schematic, so that a paste can follow or it can be closed, or the board. For the page to call straight from
    the user's click; nothing in here calls it. That it did not work is no error: ``text`` then says which window to click."""
    path, _ = _require()
    if req.window == "schematic" and stitch_caps.schematic_state(stitch_caps.Schematic(path))["state"] != "open":  # the action would open a closed one
        return {"raised": False, "app": False, "window": req.window, "text": f"Open {path.with_suffix('.kicad_sch').name} in KiCad."}
    return _front_view(path, req.window, kicad_bridge.raise_window(str(path), req.window))


class GuidesReq(BaseModel):
    save: bool = False  # save in KiCad afterwards (after you saved your reroute, this only drops the guide)


@app.post("/api/kicad/view/restore")
def kicad_view_restore():
    """Put KiCad's layer visibility back as it was before the hand-off and clear the net highlight."""
    path, _ = _require()
    try:
        out = kicad_bridge.restore_view(str(path), state.view_before)
    except kicad_bridge.KiCadUnavailable as e:
        raise HTTPException(503, str(e))
    state.view_before = None
    return out


def _guides_view() -> dict | None:
    """The lasting line about our guide lines in the saved board; None if there are none."""
    if not (n := len(state.saved_guides())):
        return None
    return {"saved": n, "text": f"{n} reroute guide line{'s are' if n > 1 else ' is'} saved in the board, on User.Comments. Remove {'them' if n > 1 else 'it'} when the reroute is done.",
            "label": f"Remove guide line{'s' if n > 1 else ''}", "path": "/api/kicad/guides/clear", "body": {"save": True}}


@app.post("/api/kicad/guides/clear")
def kicad_guides_clear(request: Request, req: GuidesReq | None = None):
    """Only when the user asks. Only lines this tool drew, by id: in KiCad if it has the board open, else in the file."""
    path, _ = _require()
    ids, saved = state.guides, False
    hook = kicad_bridge.reload_hook(str(path)) if req is not None and req.save else None
    if req is not None and req.save and hook is None and state.saved_guides():
        if lock_file(path) is not None:
            raise HTTPException(409, f"KiCad has {path.name} open but cannot be reached, so nothing was removed. Close it there, or turn on its API, and try again")
        with _write_job(request, "Removing guide lines"):
            text, mine = path.read_text(), state.saved_guides()
            make_restore_point(path)
            _write_in_place(path, without_lines(text, mine), None, file_fingerprint(path)["sha1"])
        state.guides = []
        return {"removed": len(mine), "saved": True}
    try:
        n = kicad_bridge.clear_guides(str(path), ids)
        if hook and (n or state.saved_guides()):  # taken out by hand in KiCad and not saved yet: the save is what is missing
            hook[0]()
            saved = True
    except kicad_bridge.KiCadUnavailable as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # the lines are out in KiCad; the file still has them
        raise HTTPException(409, f"KiCad did not save the board ({e}). Save it there")
    state.guides = state.saved_guides()
    return {"removed": n, "saved": saved}


add_routes(app, lambda: state, _require, _loop_ctx, _loop_list, reanalyse)
fab_export.add_routes(app, _require, lambda: (state.order, state.gate[0]))
review_routes.add_routes(app, lambda: state, _require)
from .reshape.routes import router as _reshape; app.include_router(_reshape)  # noqa: E402, E702

if WEB_DIST.exists():
    app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")

    @app.get("/")
    def index():
        # never cache the page itself: its asset names change with every build
        return FileResponse(WEB_DIST / "index.html", headers={"Cache-Control": "no-store"})


def run(board: str | None, host: str = "127.0.0.1", port: int = 8765, reload: bool = False) -> None:
    import uvicorn

    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("refusing to bind outside localhost: design files never leave the machine")
    kicad_run.on_signals()
    threading.Thread(target=kicad_run.sweep, daemon=True).start()
    if board:
        try:
            state.open(board)
            print(f"opened {state.path} ({len(state.result['findings'])} findings)")
        except UnsupportedBoardFormat as e:  # the page says so too
            state.refused = {"path": str(board), "reason": str(e)}
            print(f"not opened: {e}")
    if not WEB_DIST.exists():
        print("web view not built yet: run `npm run build` in tools/emc-advisor/web (API still available)")
    print(f"EMC advisor on http://{host}:{port}")

    class Server(uvicorn.Server):
        def handle_exit(self, sig, frame) -> None:  # it then waits for open requests: a KiCad in one of them must not go on
            kicad_run.end_all()
            super().handle_exit(sig, frame)

    server = Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        signal.signal(signal.SIGHUP, server.handle_exit)  # uvicorn itself only listens to the other two
    if reload:
        from . import reload as again

        def idle() -> bool:  # nothing of the user's would be lost
            return not state.path or not state.writing and not list_moves()["moves"] and not json.loads(analysis().body)["batch"]["items"]
        again.watch(idle, lambda: state.path, port, kicad_run.end_all)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        raise SystemExit(3)
