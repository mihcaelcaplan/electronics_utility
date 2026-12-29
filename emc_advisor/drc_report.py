"""KiCad's design rule check of the board as saved, for an agent: what KiCad's own DRC window lists
with "Report all errors for each track" on.

It runs on a copy in a temporary folder, with the project's settings, custom rules and footprint libraries. Nothing is changed in them, unlike
in ``drc.py``, whose stricter runs judge our own proposals: here a severity or an exclusion the user has set counts as it does in KiCad.

What KiCad does not say itself is said here: custom rules it dropped, and lists it cut short. A check that did not run is ``failed``, never clean."""

from __future__ import annotations

import hashlib
import shutil
import threading
import time
from collections import Counter
from pathlib import Path

from . import drc, kicad_run
from .drc import DrcUnavailable

MAX_WAIT_S = 45.0  # one request; the check goes on after it


def check(path: Path, text: str) -> dict:
    """KiCad's report on this board text beside the project's files. Raises ``DrcUnavailable`` if KiCad gave none."""
    from .project_rules import problem

    with kicad_run.folder("emc-drc-") as d, kicad_run.label("KiCad's design rule check of the board"):
        dst = Path(d) / path.name
        dst.write_text(text)
        for end in (".kicad_pro", ".kicad_dru"):
            if (src := path.with_suffix(end)).exists():
                shutil.copy2(src, dst.with_suffix(end))
        if (libs := path.parent / "fp-lib-table").exists():  # its paths start at the project, which is elsewhere for the copy
            (Path(d) / libs.name).write_text(libs.read_text().replace("${KIPRJMOD}", str(path.parent)))
        report = drc.run_drc(dst)
        try:
            rules = problem(drc._rules_of(path), text)
        except DrcUnavailable as e:
            rules = f"it could not be told whether KiCad uses the custom rules ({e})"
    every = [*report.get("violations", []), *report.get("unconnected_items", [])]
    listed = Counter(v.get("type") for v in every)
    return {"items": [{"type": str(v.get("type")), "severity": str(v.get("severity")), "description": str(v.get("description", "")),
                       "on": [{"description": str(i.get("description", "")), "at": [i["pos"]["x"], i["pos"]["y"]] if i.get("pos") else None} for i in v.get("items", [])]}
                      for v in every if not v.get("excluded")],
            "excluded": sum(bool(v.get("excluded")) for v in every), "cut": sorted(k for k, n in listed.items() if n >= drc.report_cap(k)),
            "rules": rules, "kicad": drc.cli_version()}


class Job:
    """One check in the background: a request may end before it does."""

    def __init__(self, key: tuple, path: Path, text: str, saved_at: float):
        self.key, self.saved_at, self.done, self.out = key, saved_at, threading.Event(), {}
        self.told = False  # has anybody had the result?
        self.run = kicad_run.Run(kicad_run.seconds(text))
        threading.Thread(target=self._go, args=(path, text), daemon=True).start()

    def _go(self, path: Path, text: str) -> None:
        try:
            with self.run:
                self.out = {"state": "done", **check(path, text)}
        except Exception as e:  # whatever went wrong, it is no clean board
            self.out = {"state": "failed", "why": str(e) or type(e).__name__}
        self.done.set()


def _key(path: Path, raw: bytes) -> tuple:
    """Changes with anything the check reads."""
    libs = path.parent / "fp-lib-table"
    beside = [p.read_bytes() if p.exists() else b"" for p in (path.with_suffix(".kicad_pro"), path.with_suffix(".kicad_dru"), libs)]
    return str(path), *(hashlib.sha1(x).hexdigest() for x in (raw, *beside))


def add_drc_route(app, _require, stale) -> None:
    """``stale()``: are the zone fills older than the copper?"""
    from fastapi import HTTPException

    lock, last = threading.Lock(), {}

    @app.get("/api/drc")
    def report(wait: float = 0):
        """The check of the file as it is now: started if there is none, waited for up to ``wait`` seconds. A failure is told once, then tried again."""
        path, _ = _require()
        try:
            raw, at = path.read_bytes(), path.stat().st_mtime
            key = _key(path, raw)
            text = raw.decode()
        except (OSError, ValueError) as e:
            raise HTTPException(422, f"the saved file could not be read just now ({type(e).__name__})") from None
        with lock:
            job = last.get("job")
            if job is None or job.key != key or job.told and job.out["state"] == "failed":
                if job:
                    job.run.stop("a newer version of the board is checked")
                job = last["job"] = Job(key, path, text, at)
        job.done.wait(min(max(wait, 0), MAX_WAIT_S))
        if not job.done.is_set():
            return {"state": "running", "elapsed": round(time.time() - job.run.since), "expected": round(job.run.expected)}
        job.told = True
        return {**job.out, "path": str(path), "saved_at": job.saved_at, "stale_fills": bool(stale())}
