"""Stitching capacitors behind the page: planning, proving, writing and keeping in step (stitch_caps.py), as one job at a time.

A job runs in the background and holds nothing that the page needs. Only its last step, the writing, is a write like any other
(``writing`` of server.py): alone, on the board it was made for, and not to be stopped any more. When the board is saved while a job
is still working, the job ends by itself, because what it found is about a file that is gone.

``watch`` is called with every status answer. It looks at file stamps only and starts a sync when something changed."""

from __future__ import annotations

import copy
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel

from . import kicad_run, stitch_caps
from .analysis import file_fingerprint
from .drc import DrcUnavailable
from .project import load_setup, save_caps, sidecar_path
from .schematic import Schematic, SchematicRefused
from .writer import WriteRefused, atomic_write, lock_file

CLOSED_FOR_S = 3.0  # how long the schematic's lock file must have been gone: KiCad is still busy with the files while it closes
QUIET_S = 0.5  # after any other change: a save of several sheets comes one file at a time
STOPPED = "you stopped it before it finished"
SAVED = "a file of the project was saved meanwhile"
WORDS = {"plan": "Looking for places", "accept": "Adding the capacitors", "undo": "Taking the capacitors out", "restore": "Adding them again", "sync": "Comparing board and schematic"}


def _stat(f: Path) -> tuple | None:
    try:
        st = f.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


class Work(kicad_run.Run):
    """The run of a job. Wherever it can be stopped it also makes room for the quick answer to a save (pace.py)."""

    def __init__(self, desk: "Desk", path: Path):
        super().__init__()
        self.desk, self.path = desk, path
        self.stamp = None  # of the board, once the job has read it
        self.writing = False

    def check(self) -> None:
        self.saved()
        if not self.writing:
            self.desk.state().pace.idle.wait(2.0)
        super().check()

    def saved(self) -> None:
        """End it, KiCad and all, when the board it looks at was saved."""
        if self.stamp and not self.writing and _stat(self.path) != self.stamp:
            self.stop(SAVED)


@dataclass
class Job:
    what: str
    path: Path
    run: Work
    auto: bool  # started by ``watch``, not by the user
    since: float = field(default_factory=time.time)

    def view(self) -> dict:
        v = self.run.view()
        return {"what": self.what, "auto": self.auto, "text": WORDS[self.what], "step": self.run.step, "since": self.since,
                "elapsed": round(time.time() - self.since, 1), "expected": v["expected"], "now": v["now"], "can_stop": not self.run.writing}


@dataclass
class Book:
    """What is known about one board, in memory only."""

    plan: tuple | None = None  # (what it was made for, the plan)
    last: dict | None = None  # how the last job the user started ended
    events: deque = field(default_factory=lambda: deque(maxlen=30))
    paste: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # what the last look could not put right
    line: str = ""
    schematic: str = ""  # as stitch_caps.schematic_state
    files: list[Path] = field(default_factory=list)  # the sheets
    seen: tuple | None = None  # stamps at the last look
    quiet_at: float = 0.0  # when the files will have been left alone long enough
    synced: tuple | None = None  # the stamps for which board and schematic were compared
    kept: tuple | None = None  # (stamp of the setup file, the capacitors in it)


class Desk:
    def __init__(self, the_state, write, put, too_old, taken) -> None:
        """``write(path, what)``: the context of a write to this board. ``put(path, text)``: write the board, through KiCad where it
        has it open. ``taken()``: the vias of the fixes in the batch."""
        self.state, self.write, self.put, self.too_old, self.taken = the_state, write, put, too_old, taken
        self.lock = threading.Lock()
        self.turn = threading.Lock()  # held by the job that works; the next one waits for it
        self.job: Job | None = None
        self.books: dict[Path, Book] = {}
        self.took: dict[tuple, float] = {}
        self.version = 0
        self.events = 0

    # -- what is kept --

    def book(self, path: Path) -> Book:
        return self.books.setdefault(path, Book())

    def kept(self, path: Path) -> dict:
        """The capacitors of this board as the setup file has them. To be read, not changed."""
        b, stamp = self.book(path), _stat(sidecar_path(path))
        if not b.kept or b.kept[0] != stamp:
            b.kept = stamp, {**stitch_caps.new_state(), **load_setup(path).stitch_caps}
        return b.kept[1]

    @staticmethod
    def live(state: dict) -> list[dict]:
        return [c for c in state.get("caps", ()) if c["status"] != "removed"]

    # -- jobs --

    def start(self, path: Path, what: str, fn, auto: bool = False) -> Job:
        run = Work(self, path)
        run.expected = self.took.get((path, what), 0.0)
        with self.lock:
            old = self.job
            if old and (auto or not old.auto and (old.run.writing or old.what != "plan" and old.path == path)):
                raise HTTPException(409, f"{WORDS[old.what]} is still going on; stop it or wait for it")
            if old and not old.auto:  # a plan nobody waits for any more, or a job for a board that was left
                old.run.stop("something else was asked for")
            job = self.job = Job(what, path, run, auto)
            self.version += 1
        threading.Thread(target=self._run, args=(job, fn), daemon=True).start()
        return job

    def _run(self, job: Job, fn) -> None:
        b, out, why, stopped = self.book(job.path), {}, "", False
        with self.turn:
            try:
                with job.run:
                    job.run.since = time.time()
                    job.run.check()
                    out = fn(job) or {}
                    self.took[job.path, job.what] = time.time() - job.run.since
            except Exception as e:  # nothing was written, whatever it is; the server goes on
                stopped = bool(job.run.stopped) and not job.run.writing
                why = (f"Stopped: {job.run.stopped}. Nothing was written." if stopped
                       else str(e.detail) if isinstance(e, HTTPException)
                       else f"It could not be checked, so nothing was written: {e}" if isinstance(e, DrcUnavailable)
                       else str(e) if isinstance(e, (SchematicRefused, WriteRefused, kicad_run.Stopped))
                       else f"It ended with an error: {type(e).__name__}: {e}")
            with self.lock:
                if job.what == "plan" and (stopped or not why):
                    b.last = None if b.last and b.last["what"] == "plan" else b.last  # the plan speaks for itself
                elif not job.auto:
                    b.last = {"what": job.what, "ok": not why, "stopped": stopped, "at": time.time(), "message": why, "refused": [], "notes": [], "refs": [], **out}
                elif why and not stopped:
                    b.problems = [why]
                if self.job is job:
                    self.job = None
                self.version += 1

    def stop(self) -> bool:
        with self.lock:
            if (job := self.job) is None:
                return False
            if job.run.writing:
                raise HTTPException(409, "it has been checked and is being written; it cannot be stopped any more")
            job.run.stop(STOPPED)
            return True

    def writing(self, job: Job):
        @contextmanager
        def go():
            with self.write(job.path, WORDS[job.what]):
                job.run.check()
                with self.lock:
                    if job.run.stopped:
                        raise kicad_run.Stopped(job.run.stopped)
                    job.run.writing = True
                    job.run.step = "Writing"
                yield
        return go

    def _how(self, job: Job) -> dict:
        """How this job saves and writes."""
        path = job.path

        def put(text: str) -> None:
            if not job.auto:
                return self.put(path, text)
            if lock_file(path) or self._in_kicad(path):  # the user's unsaved edits are not saved for them unasked
                raise stitch_caps.Refused(f"{path.name} is open in KiCad. Try again to have it saved there, changed and loaded again, or close it")
            atomic_write(path, text)
        return {"save": lambda s: save_caps(path, s), "write_board": put, "writing": self.writing(job)}

    @staticmethod
    def _in_kicad(path: Path) -> bool:
        from . import kicad_bridge

        return kicad_bridge.reload_hook(str(path)) is not None

    def _own(self, path: Path) -> dict:
        return copy.deepcopy(self.kept(path))

    # -- the jobs themselves --

    def key(self, path: Path, only, between) -> tuple:
        setup = load_setup(path)
        return only and frozenset(only), frozenset(between), repr(setup.parts), setup.fab_build

    def do_plan(self, only: set[str] | None, between: set[str]):
        def fn(job: Job) -> dict:
            path, b = job.path, self.book(job.path)
            job.run.stamp, job.run.step = _stat(path), WORDS["plan"]
            key, setup = self.key(path, only, between), load_setup(path)
            p = stitch_caps.plan(path, setup, only, between, taken=self.taken())
            b.files, b.plan = list(Schematic(path).files), (key, p)
            return {}
        return fn

    def do_accept(self, only: set[str], between: set[str]):
        def fn(job: Job) -> dict:
            path, b, setup, taken = job.path, self.book(job.path), load_setup(job.path), self.taken()
            job.run.stamp, job.run.step = _stat(path), WORDS["plan"]
            shown = b.plan and b.plan[1]
            asked = lambda f: {c.finding for c in f.serves}  # noqa: E731
            # exactly the places that were shown, as far as they were chosen
            keep = [f for f in shown.fixes if asked(f) & only and not asked(f) & b.plan[0][1] - between] if shown and b.plan[0][2:] == self.key(path, only, between)[2:] else []
            p = stitch_caps.plan(path, setup, only, between, taken=taken, again=shown if keep else None, keep=keep)
            r = stitch_caps.accept(path, setup, state := self._own(path), only, between, plan_=p, taken=taken, **self._how(job))
            self.after(job, state)
            return {"ok": r["status"] != "nothing", "message": r["message"], "refused": r["refused"], "notes": r.get("notes", []), "refs": [c["ref"] for c in r["caps"]], "status": r["status"]}
        return fn

    def do_undo(self, batch: str):
        def fn(job: Job) -> dict:
            state = self._own(job.path)
            left = stitch_caps.undo(job.path, state, batch, **self._how(job))["left"]
            self.after(job, state)
            return {"message": "The capacitors are out of the board and the schematic." + (f" Not found any more: {', '.join(left)}." if left else ""), "left": left}
        return fn

    def do_sync(self, refs: list[str] = ()):
        def fn(job: Job) -> dict:
            state = self._own(job.path)
            if refs:
                stitch_caps.restore(state, refs)
                save_caps(job.path, state)
            events = self.look(job, state)
            return {"message": " ".join(e["text"] + "." for e in events), "ok": not any(e["kind"] == "problem" for e in events)}
        return fn

    def look(self, job: Job, state: dict) -> list[dict]:
        b, path = self.book(job.path), job.path
        sha, was = file_fingerprint(path)["sha1"], self.stamp(path, b)
        b.files = list(Schematic(path).files)
        job.run.stamp, job.run.step = _stat(path), WORDS["sync"]
        told = {n["text"] for c in state["caps"] if (n := c.get("note"))}
        r = stitch_caps.sync(path, state, **self._how(job))
        with self.lock:
            for e in r["events"]:
                if e["kind"] != "problem" and e["text"] not in told:
                    self.events += 1
                    b.events.append({"n": self.events, "at": time.time(), **e})
            b.problems = [e["text"] for e in r["events"] if e["kind"] == "problem"]
            b.synced = was if len(was) == len(self.stamp(path, b)) else None  # a sheet was added: look once more
        self.after(job, state, sha)
        return r["events"]

    def after(self, job: Job, state: dict, sha: str | None = None) -> None:
        """What the page shows from now on; and the board is analysed again if it was written."""
        path, b = job.path, self.book(job.path)
        job.run.step = "Preparing the symbols to paste"
        sch = Schematic(path)
        b.files, b.schematic, b.line = list(sch.files), stitch_caps.schematic_state(sch)["state"], stitch_caps.waiting_line(sch, state)
        try:
            b.paste = stitch_caps.to_paste(path, state) if b.schematic in ("open", "unsaved") else []
        except (SchematicRefused, DrcUnavailable) as e:
            b.paste, b.problems = [], [*b.problems, f"the symbols to paste could not be prepared: {e}"]
        s = self.state()
        if job.run.writing and s.path == path and file_fingerprint(path)["sha1"] != (sha or s.sha1):
            with self.lock:
                self.version += 1
            job.run.step = "Re-analysing the written board"
            with s.work:
                if s.path == path and file_fingerprint(path)["sha1"] != s.sha1:
                    s.open(path)

    # -- keeping in step --

    @staticmethod
    def stamp(path: Path, b: Book) -> tuple:
        files = b.files or [path.with_suffix(".kicad_sch")]
        return tuple([_stat(path), lock_file(path) is not None, *((_stat(f), f.with_name(f"~{f.name}.lck").exists(), f.with_name(f"_autosave-{f.name}").exists()) for f in files)])

    def watch(self, path: Path, stale: bool) -> dict:
        """For ``/api/status``: the line for the page. Starts a sync when a sheet, the board or a lock file changed and they have
        been left alone since."""
        s, b, job = self.state(), self.book(path), self.job
        if job and job.path == path:
            job.run.saved()
        if not (caps := self.kept(path)["caps"]):  # nothing else is looked at then
            return {"version": self.version, "job": job.view() if job and job.path == path else None, "line": "", "schematic": "", "settling": False}
        live, settling = [c for c in caps if c["status"] != "removed"], False
        if live:
            now, t = self.stamp(path, b), time.monotonic()
            if now != b.seen:
                open_before = b.seen is None or any(x[1] for x in b.seen[2:])
                closed = open_before and not any(x[1] for x in now[2:])
                b.quiet_at, b.seen = max(b.quiet_at, t + (CLOSED_FOR_S if closed else QUIET_S)), now
            if now != b.synced:
                settling = True
                if t >= b.quiet_at and not stale and job is None and not s.writing and s.pace.idle.is_set() and not self.too_old() and s.work.acquire(blocking=False):
                    s.work.release()  # no analysis is going on
                    try:
                        job = self.start(path, "sync", self.do_sync(), auto=True)
                    except HTTPException:  # the user was quicker
                        job = self.job
        mine = job if job and job.path == path else None
        waiting = any(c["status"] == "waiting" for c in live)
        return {"version": self.version, "job": mine.view() if mine else None, "line": b.line if waiting else "", "schematic": b.schematic if live else "",
                "settling": settling and waiting and not any(x[1] for x in b.seen[2:])}

    # -- for the page --

    def view(self, path: Path) -> dict:
        setup, b, state = load_setup(path), self.book(path), self.kept(path)
        sch = Schematic(path) if state["caps"] or b.plan else None
        live, names = self.live(state), {x.path: x.name for x in sch.places} if state["caps"] else {}
        groups: dict[tuple, list[str]] = {}
        for c in live:
            if n := c.get("note"):
                groups.setdefault((n["kind"], n["text"]), []).append(c["ref"])
        with self.lock:
            job, s = self.job, self.state()
            plan = None
            if b.plan:
                key, p = b.plan
                plan = {**p.to_dict(), "asked": sorted(key[0]) if key[0] else None, "between": sorted(key[1]),
                        "current": key == self.key(path, key[0], key[1]) and p.shas[str(path)].startswith(s.sha1) and p.shas == stitch_caps._shas(path, sch)}
            return {"version": self.version, "part": (setup.parts or {}).get("stitch_cap"), "job": job.view() if job and job.path == path else None, "plan": plan, "last": b.last,
                    "schematic": b.schematic, "line": b.line if any(c["status"] == "waiting" for c in live) else "", "paste": b.paste if any(c["status"] == "waiting" for c in live) else [],
                    "paste_help": stitch_caps.PASTE_HELP, "problems": list(b.problems) if live else [],
                    "notes": [{"kind": k, "refs": refs, "text": t, "add_again": k in ("gone", "deleted")} for (k, t), refs in groups.items()], "events": list(b.events),
                    "caps": [{k: c.get(k) for k in ("ref", "nets", "value", "at", "findings", "status", "batch", "footprint", "symbol")} | {"sheet": names.get(c["sheet"], "")} for c in live],
                    "batches": [{"id": x["id"], "at": x["at"], "refs": [c["ref"] for c in state["caps"] if c["batch"] == x["id"]], "undone": x.get("undone")} for x in state["batches"]]}


class PlanReq(BaseModel):
    ids: list[str] | None = None  # findings; None: all that were not waived
    between: list[str] = []  # of these: a capacitor between two supplies is wanted


class AcceptReq(BaseModel):
    ids: list[str]
    between: list[str] = []


class RefsReq(BaseModel):
    refs: list[str]


class UndoReq(BaseModel):
    batch: str


def add_routes(app, desk: Desk, _require, _current_or_409) -> None:
    """Under /api/caps. Every POST but cancel starts a job and answers at once; ``version`` in /api/status says when to look again."""

    def ready() -> tuple[Path, dict]:
        path, res = _require()
        if why := desk.too_old():
            raise HTTPException(409, why)
        return path, res

    def wanted(ids, between, res) -> tuple[set[str], set[str]]:
        known = {f["id"]: f for f in res["findings"]}
        ids, between = set(ids if ids is not None else (i for i, f in known.items() if f.get("decision") != "waived")), set(between)
        if (ids | between) - set(known):
            raise HTTPException(404, "that finding is not in the current analysis")
        if between - ids:
            raise HTTPException(422, "``between`` names a finding that is not in ``ids``")
        return ids, between

    def started(job: Job) -> dict:
        return {"job": job.view(), "version": desk.version}

    def part(path: Path) -> None:
        if not (load_setup(path).parts or {}).get("stitch_cap"):
            raise HTTPException(409, "pick a stitching capacitor in Fix parts first; the tool does not choose a part for you")

    @app.get("/api/caps")
    def caps():
        path, _ = _require()
        try:
            return desk.view(path)
        except SchematicRefused as e:
            raise HTTPException(409, str(e))

    @app.post("/api/caps/plan")
    def plan(req: PlanReq):
        path, res = ready()
        part(path)
        _current_or_409(path, res)
        ids, between = wanted(req.ids, req.between, res)
        return started(desk.start(path, "plan", desk.do_plan(ids, between)))

    @app.post("/api/caps/accept")
    def accept(req: AcceptReq):
        path, res = ready()
        part(path)
        _current_or_409(path, res)
        ids, between = wanted(req.ids, req.between, res)
        if not ids:
            raise HTTPException(422, "say for which findings")
        return started(desk.start(path, "accept", desk.do_accept(ids, between)))

    @app.post("/api/caps/undo")
    def undo(req: UndoReq):
        path, _ = ready()
        b = next((x for x in desk.kept(path)["batches"] if x["id"] == req.batch), None)
        if b is None:
            raise HTTPException(404, "no such batch of capacitors")
        if b.get("undone"):
            raise HTTPException(409, "that batch was already taken out")
        return started(desk.start(path, "undo", desk.do_undo(req.batch)))

    @app.post("/api/caps/restore")
    def restore(req: RefsReq):
        path, _ = ready()
        if not req.refs or set(req.refs) - {c["ref"] for c in desk.live(desk.kept(path)) if c["status"] in ("gone", "deleted")}:
            raise HTTPException(409, "not all of these are missing from the schematic")
        return started(desk.start(path, "restore", desk.do_sync(req.refs)))

    @app.post("/api/caps/sync")
    def sync():
        path, _ = ready()
        return started(desk.start(path, "sync", desk.do_sync()))

    @app.post("/api/caps/cancel")
    def cancel():
        _require()
        return {"stopped": desk.stop()}
