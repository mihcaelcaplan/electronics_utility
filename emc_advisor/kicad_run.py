"""Running ``kicad-cli``: time limits that follow the size of the board, progress, and a way to stop it.

A ``Run`` is one check that can be watched and stopped. The checking code does not pass it along: it is found
through a context variable, which ``carry`` takes into thread pools. Stopping a run ends its KiCad processes, and
every later start in it fails, so the callers unwind and remove their own temporary folders.

No KiCad outlives the advisor. ``end_all`` runs at its end and on Ctrl+C, SIGTERM and SIGHUP (``on_signals``). After a
crash or SIGKILL nothing can run, so every temporary folder says whose it is and what runs in it, and the next start
ends what is certainly left over (``sweep``).

Whoever is told ``Stopped`` or ``TooLong`` knows nothing about the board: it was not checked.

KiCad's command-line tool writes its settings files anew each time it runs. So that it never writes the user's own, every
KiCad started here is given a copy of them to work on (``kicad_env``).
"""

from __future__ import annotations

import atexit
import fcntl
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from pathlib import Path

_RUN: ContextVar["Run | None"] = ContextVar("kicad_run", default=None)
_LABEL: ContextVar[str] = ContextVar("kicad_run_label", default="")
_LIVE: set[subprocess.Popen] = set()  # every KiCad started here, to end them with the server
_FOLDERS: set[str] = set()  # our temporary folders that exist now
_starting: list[int] = []  # one entry per KiCad that is just being started
_closing = threading.Event()  # the advisor is ending: nothing is started any more
_OWNER, _STARTED = ".emc-owner.json", ".emc-run-"  # in each folder: which advisor made it, and each KiCad started in it
_CHECKS = (" pcb drc ", " pcb export ", " sch erc ", " sch export netlist ")  # what is started here
_SETTINGS: list[str] = []  # our copy of KiCad's settings, made at the first start
_SETTINGS_LOCK = threading.Lock()
_SAME_S = 3.0  # how far a start time read from the system may be from the one written down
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
        self.light = False  # leave out creepage rules (drc.py). What such a run finds clean has not passed yet
        self.stopped = ""  # why, once it is
        self.step = ""  # what it is doing, in words for the page, where that is more than KiCad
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


def user_settings() -> Path:
    """Where KiCad keeps the user's settings, one folder per version, when nobody tells it another place."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Preferences" / "kicad"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "kicad"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "kicad"


def kicad_env() -> dict[str, str]:
    """The environment for a KiCad started by the advisor: its settings folder is a copy of the user's, made once per advisor
    and removed with it. The copy keeps the library tables and paths, which KiCad's checks read; what KiCad writes goes into
    the copy and is thrown away. A place that is already chosen (``KICAD_CONFIG_HOME``, as on the cloud machines) stays."""
    if os.environ.get("KICAD_CONFIG_HOME"):
        return dict(os.environ)
    with _SETTINGS_LOCK:
        if not _SETTINGS or not os.path.isdir(_SETTINGS[0]):
            d = tempfile.mkdtemp(prefix="kicad-settings-emc-")
            try:
                src = user_settings()
                if src.is_dir():
                    shutil.copytree(src, d, dirs_exist_ok=True, ignore=shutil.ignore_patterns("3d", "*.bak*", ".DS_Store", "*.lock"))
            except (OSError, shutil.Error):
                pass  # without the user's settings KiCad starts with its defaults: library warnings may differ, the copper rules do not
            _SETTINGS[:] = [d]
            atexit.register(shutil.rmtree, d, ignore_errors=True)
        return {**os.environ, "KICAD_CONFIG_HOME": _SETTINGS[0]}


def run(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Like ``subprocess.run`` with text output, as part of the current ``Run``. Raises ``Stopped`` or ``TooLong``."""
    job = current() or Run()
    with job._lock:  # a stop comes either before the start or finds the process
        if job.stopped:
            raise Stopped(job.stopped)
        _starting.append(1)  # ``end_all`` waits for it: a KiCad it does not know about would stay
        try:
            if _closing.is_set():
                raise Stopped(_CLOSED)
            p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, errors="replace", process_group=0, env=kicad_env())
            _LIVE.add(p)
        finally:
            _starting.pop()
        job._procs[p] = _LABEL.get() or "the project's rules"
    try:
        _write_down(p, args[-1])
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
        _LIVE.discard(p)
    if _closing.is_set():
        raise Stopped(_CLOSED)
    job.check()
    return subprocess.CompletedProcess(args, p.returncode, out, err)


_CLOSED = "the advisor was closed"


@contextmanager
def one_at_a_time(what: str):
    """Only one KiCad on this computer does ``what``; the next one waits, also one of another advisor. A stop ends the wait."""
    job = current() or Run()
    with open(os.path.join(tempfile.gettempdir(), f"emc-{what}-{os.getuid()}.lock"), "a") as f:  # it opens again if the advisor dies
        said = job.step
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                job.step = f"waiting for another check with a {what} rule: KiCad needs so much memory for one that only one runs at a time"
            if _closing.is_set():
                raise Stopped(_CLOSED)
            job.check()
            time.sleep(0.1)
        job.step = said
        yield


@contextmanager
def folder(prefix: str):
    """A temporary folder for one KiCad check. It goes with the check, or with the advisor."""
    if _closing.is_set():
        raise Stopped(_CLOSED)
    with tempfile.TemporaryDirectory(prefix=prefix) as d:
        _FOLDERS.add(d)
        try:
            (Path(d) / _OWNER).write_text(json.dumps({"pid": os.getpid(), "at": time.time()}))
            yield d
        finally:
            _FOLDERS.discard(d)


def _write_down(p: subprocess.Popen, board: str) -> None:
    """For ``sweep``, should the advisor die."""
    d = os.path.dirname(board)
    if d in _FOLDERS:
        try:
            Path(d, f"{_STARTED}{p.pid}.json").write_text(json.dumps({"pid": p.pid, "at": time.time()}))
        except OSError:
            pass  # the folder is just being removed: so is KiCad


@atexit.register
def end_all() -> None:
    """End every KiCad started here and remove the temporary folders. It may run inside a signal handler, which can
    interrupt anything, so it takes no lock."""
    _closing.set()
    until = time.monotonic() + 1
    while _starting and time.monotonic() < until:
        time.sleep(0.005)
    for p in _snapshot(_LIVE):
        _kill(p)
    while (left := [d for d in _snapshot(_FOLDERS) if os.path.isdir(d)]) and time.monotonic() < until:
        for d in left:
            shutil.rmtree(d, ignore_errors=True)


def _snapshot(s: set) -> list:
    while True:
        try:
            return list(s)
        except RuntimeError:  # another thread changed it meanwhile
            pass


def on_signals() -> None:
    """Have the signals that end the advisor end its KiCads first. Then they do what they did before."""
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        before = signal.getsignal(sig)
        if before is signal.SIG_IGN:
            continue  # nohup: it is meant to go on

        def handle(num, frame, before=before) -> None:
            end_all()
            if callable(before):
                before(num, frame)
            else:
                signal.signal(num, signal.SIG_DFL)
                signal.raise_signal(num)

        signal.signal(sig, handle)


def _processes() -> dict[int, tuple[int, int, float, str]]:
    """Every process: pid -> (its group, its user, when it started, its command line)."""
    out = subprocess.run(["ps", "-axww", "-o", "pid=,pgid=,uid=,lstart=,command="], capture_output=True, text=True, errors="replace", timeout=20,
                         env={**os.environ, "LC_ALL": "C"}).stdout
    got = {}
    for line in out.splitlines():
        if m := re.match(r"\s*(\d+)\s+(\d+)\s+(\d+)\s+(\w+\s+\w+\s+\d+\s+[\d:]+\s+\d+)\s+(.*)", line):
            got[int(m[1])] = (int(m[2]), int(m[3]), time.mktime(time.strptime(" ".join(m[4].split()), "%a %b %d %H:%M:%S %Y")), m[5])
    return got


def sweep() -> int:
    """End the KiCads that an advisor left behind when it crashed or was killed, and remove their folders. Returns how
    many it ended. One is ended only if all of this holds: the advisor that made the folder no longer runs, the number
    and the start time are the ones written down there, and its command line is a check of a board or schematic in that folder."""
    ended = 0
    try:
        now = _processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0
    if os.getpid() not in now:
        return 0  # the list cannot be read here: nothing is certain
    for owner in glob.glob(os.path.join(glob.escape(tempfile.gettempdir()), "emc-*", _OWNER)):
        d = os.path.dirname(owner)
        try:
            if os.path.islink(d) or os.stat(d).st_uid != os.getuid():
                continue
            made = json.loads(Path(owner).read_text())
            who = now.get(int(made["pid"]))
            if who and who[2] <= made["at"] + _SAME_S:
                continue  # that advisor still runs; a later process with its number would have started after the folder was made
            for note in glob.glob(os.path.join(glob.escape(d), f"{_STARTED}*.json")):
                run = json.loads(Path(note).read_text())
                pid = int(run["pid"])
                if pid not in now:
                    continue
                group, user, since, command = now[pid]
                if group == pid and user == os.getuid() and abs(since - run["at"]) <= _SAME_S and any(c in command for c in _CHECKS) and f" {d}/" in command:
                    os.killpg(pid, signal.SIGKILL)
                    ended += 1
                    del now[pid]
            if not any(d in command for *_, command in now.values()):
                shutil.rmtree(d, ignore_errors=True)
        except (OSError, ValueError, KeyError, TypeError):
            continue  # not certain: left alone
    return ended
