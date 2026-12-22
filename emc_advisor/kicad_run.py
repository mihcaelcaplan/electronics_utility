"""Running ``kicad-cli``: time limits that follow the size of the board, progress, and a way to stop it.

A ``Run`` is one check that can be watched and stopped. The checking code does not pass it along: it is found
through a context variable, which ``carry`` takes into thread pools. Stopping a run ends its KiCad processes, and
every later start in it fails, so the callers unwind and remove their own temporary folders.

Whoever is told ``Stopped`` or ``TooLong`` knows nothing about the board: it was not checked.
"""

from __future__ import annotations

import atexit
import os
import re
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar, copy_context

_RUN: ContextVar["Run | None"] = ContextVar("kicad_run", default=None)
_LABEL: ContextVar[str] = ContextVar("kicad_run_label", default="")
_LIVE: set[subprocess.Popen] = set()  # every KiCad started here, to end them with the server
_GUARD = threading.Lock()
SEARCH_RUNS = 30  # per check: one cause among 100 changes takes about 8


class Stopped(Exception):
    """The check was stopped before it finished."""


class TooLong(Exception):
    """KiCad did not finish within its time limit."""


def seconds(text: str) -> float:
    """Roughly how long one KiCad check of this board takes: from its outlines and pours, and its tracks. Fitted
    to 28 boards of 0.3 to 27 MB. Most took between half of this and all of it; four took 3 to 30 times as
    long, and nothing in the file tells which."""
    return round(2 + 4e-5 * text.count("(xy ") + 0.001 * len(re.findall(r"\(segment\b", text)), 1)


def limit(text: str) -> float:
    """When to give up on one KiCad check: 10 minutes for a small board, up to 2 hours. It is there for a KiCad
    that hangs; whoever does not want to wait can stop it. Of 28 boards the heaviest for its size (ulx3s) needed
    1600 s of processor time: with this it still finishes on a computer that has one core to spare."""
    return round(min(max(600.0, 180 * seconds(text)), 7200.0))


def span(s: float) -> str:
    return f"{s:.0f} s" if s < 120 else f"{s / 60:.0f} minutes"


class Run:
    """One check: what it is doing, since when, and how to stop it. Use it as a context manager."""

    def __init__(self, expected: float = 0.0):
        self.since = time.time()
        self.expected = expected  # seconds; 0: not known
        self.spare = SEARCH_RUNS  # KiCad runs left for finding what causes an error that names nothing we added (drc.py)
        self.stopped = ""  # why, once it is
        self._lock = threading.Lock()
        self._procs: dict[subprocess.Popen, str] = {}
        self._tokens: list = []

    def __enter__(self) -> "Run":
        self._tokens.append(_RUN.set(self))
        return self

    def __exit__(self, *exc) -> None:
        _RUN.reset(self._tokens.pop())

    def stage(self, expected: float) -> None:
        """The next pass of the same check starts now."""
        self.since, self.expected = time.time(), expected

    def stop(self, why: str) -> None:
        with self._lock:
            self.stopped = self.stopped or why
            procs = list(self._procs)
        for p in procs:
            _kill(p)

    def check(self) -> None:
        if self.stopped:
            raise Stopped(self.stopped)

    def view(self) -> dict:
        """For the page: seconds so far, roughly how many in all (or None), and what KiCad is on right now."""
        with self._lock:
            now = list(dict.fromkeys(self._procs.values()))
        return {"since": self.since, "elapsed": round(time.time() - self.since, 1), "expected": round(self.expected) or None, "now": now}


@contextmanager
def label(text: str):
    """What the KiCad checks started in here are for, in words for the page."""
    token = _LABEL.set(text)
    try:
        yield
    finally:
        _LABEL.reset(token)


def current() -> Run | None:
    return _RUN.get()


def carry(fn):
    """``fn`` for a thread pool: it runs there as part of the same check."""
    ctx = copy_context()
    return lambda *a, **k: ctx.copy().run(fn, *a, **k)


def _kill(p: subprocess.Popen) -> None:
    """End KiCad and whatever it started: it leads a process group of its own."""
    if p.returncode is not None:
        return  # reaped: its number may belong to someone else by now
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            p.kill()
        except OSError:
            pass


def run(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Like ``subprocess.run`` with text output, as part of the current ``Run``. Raises ``Stopped`` or ``TooLong``."""
    job = current() or Run()
    with job._lock:  # a stop comes either before the start or finds the process
        if job.stopped:
            raise Stopped(job.stopped)
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, errors="replace", process_group=0)
        job._procs[p] = _LABEL.get() or "the project's rules"
    with _GUARD:
        _LIVE.add(p)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TooLong(f"KiCad did not finish within {span(timeout)}")
    finally:
        _kill(p)  # nothing is left behind, whichever way this ends
        p.wait()
        for f in (p.stdout, p.stderr):
            f.close()
        with job._lock:
            job._procs.pop(p, None)
        with _GUARD:
            _LIVE.discard(p)
    job.check()
    return subprocess.CompletedProcess(args, p.returncode, out, err)


@atexit.register
def _end_all() -> None:
    with _GUARD:
        live = list(_LIVE)
    for p in live:
        _kill(p)
