"""The open questions for the page: looked for in the background after each analysis, answered, changed, taken back.

``questions.py`` decides what is worth asking and what an answer does. This keeps the result for the open board:
one search at a time, stopped as soon as the file is saved again or an answer changes, on a board of its own (its geometry is
not shared with a drag). Answers live in the setup file next to the board; everything else here is only in memory.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from . import loops, questions
from .analysis import file_fingerprint
from .board import load_board
from .project import Setup

SEARCH_S = 15.0  # own choice: trying every answer takes longer on a large board, and it runs again after each save
AT_ONCE = 3
LOOP_NOTE = {"fine": f"Nothing is asked about this loop until it is more than {loops.GROWN_MM:g} mm longer."}


def _key(setup: Setup) -> str:
    """What the questions depend on: every answer, but not the batch or what was written."""
    d = setup.to_dict()
    return json.dumps({k: d[k] for k in ("roles", "stackup", "connectors", "enclosure", "edge_ns", "waivers", "loops", "asked")}, sort_keys=True, default=str)


def holds(setup: Setup, entry: dict) -> bool:
    """Is this answer still what the setup says? You may have set it otherwise by hand since."""
    said = entry.get("set") if isinstance(entry.get("set"), dict) else {}
    if any(getattr(setup, f).get(k) != v for f in ("roles", "connectors") for k, v in (said.get(f) or {}).items()):
        return False
    if any(f in said and getattr(setup, f) != said[f] for f in ("stackup", "enclosure")):
        return False
    loop = said.get("loop")
    return not loop or next((i for i in loops.load_loops(setup.loops) if i["id"] == loop.get("id")), None) == loop.get("item")


class Asking:
    def __init__(self, changed):
        self._changed = changed  # called when a search has ended
        self._lock = threading.Lock()
        self._busy = threading.Lock()  # one search at a time: an engine is for one thread
        self._gen = 0
        self._engine: tuple[tuple, questions.Engine] | None = None
        self._for: tuple | None = None  # (path, sha1, answers) looked at last, or being looked at
        self._rows: list[questions.Question] = []
        self._rows_for: tuple | None = None  # (path, sha1) they were found on
        self._old: set[str] = set()  # those found on an earlier save: shown until the search ends, not to be answered
        self.cut = False  # the search gave way to a new save
        self._seen: dict[str, questions.Question] = {}  # asked in this run: to change an answer without asking again
        self.state, self.message = "idle", ""
        self.effect: dict | None = None  # what the last answer did: {"id", "text"}

    def start(self, path: Path, sha1: str, setup: Setup) -> None:
        """Look for the questions again, unless this version with these answers was looked at."""
        want = (str(path), sha1, _key(setup))
        with self._lock:
            if self._for == want and not self.cut:
                return
            if self._for and self._for[0] != want[0]:
                self._rows, self._rows_for, self._old, self._seen, self._engine = [], None, set(), {}, None
            if self._for and self._for[:2] != want[:2]:
                self.effect = None
            self._for, self.state, self.message, self.cut = want, "looking", "", False
            self._gen += 1
            gen = self._gen
        threading.Thread(target=self._look, args=(gen, path, sha1, setup), daemon=True).start()

    def _look(self, gen: int, path: Path, sha1: str, setup: Setup) -> None:
        at, stamp = (str(path), sha1), None

        def stop() -> bool:
            """Asked thousands of times: a new save gets the machine for itself, whoever notices it first."""
            nonlocal stamp
            if gen != self._gen:
                return True
            try:
                st = path.stat()
                if (now := (st.st_mtime_ns, st.st_size)) != stamp:
                    if file_fingerprint(path)["sha1"] != sha1:
                        self._give_way(gen)
                        return True
                    stamp = now
            except OSError:  # being replaced
                self._give_way(gen)
                return True
            return False

        try:
            with self._busy:
                if stop():
                    return
                if not self._engine or self._engine[0] != at:
                    data = path.read_bytes()
                    if file_fingerprint(path, data)["sha1"] != sha1:
                        return self._give_way(gen)  # saved again: the next analysis starts a new search
                    self._engine = (at, questions.Engine(load_board(path, data)))
                eng = self._engine[1]
                base = eng.run(setup, stop=stop)
                # the one about a loop is asked whatever the others would change: it need not wait for them
                first = [q for q in questions.open_questions(eng, setup, limit_s=0, stop=stop, base=base).questions if q.kind == "loop"]
                kept = [q for q in self._rows if q.kind != "loop"][:AT_ONCE - len(first)]  # until it is known whether they still matter
                old = self._old if self._rows_for == at else {q.id for q in kept}
                if first and self._show(gen, at, first + kept, "looking", "", old):
                    self._changed()
                found = questions.open_questions(eng, setup, limit_s=SEARCH_S, stop=stop, base=base)
            rows, state, message = found.questions, found.state, found.message
        except questions.OutOfTime:
            return
        except Exception as e:  # the findings are there without it
            rows, state, message = [], "failed", str(e) or type(e).__name__
        if self._show(gen, at, rows, state, message):
            self._changed()

    def _show(self, gen: int, at: tuple, rows: list[questions.Question], state: str, message: str, old: set[str] = frozenset()) -> bool:
        with self._lock:
            if gen != self._gen:
                return False
            self._rows, self._rows_for, self._old, self.state, self.message = rows, at, set(old), state, message
            self._seen |= {q.id: q for q in rows}
            return True

    def _give_way(self, gen: int) -> None:
        """What was found stays; the next analysis starts a new search."""
        with self._lock:
            if gen == self._gen:
                self.cut = True

    def question(self, qid: str, path: Path, sha1: str) -> questions.Question:
        """An open question of this board version, or one answered earlier in this run. Else ``KeyError`` or ``ValueError``."""
        with self._lock:
            q = self._seen.get(qid)
            if q is None or self._for is None or self._for[0] != str(path):
                raise KeyError("that question is no longer open")
            if qid in {x.id for x in self._rows} and (self._rows_for != (str(path), sha1) or qid in self._old):
                raise ValueError("the board was saved meanwhile and its questions are being worked out again; try again in a moment")
            return q

    def view(self, path: Path | None, sha1: str | None, setup: Setup) -> dict:
        """For the page. What an answer would do is left out: beside the choices it would lead the answer."""
        def out(q: questions.Question) -> dict:
            d = q.to_dict()
            return {**d, "answers": [a for a in d["answers"] if a["id"] != questions.LATER], "waiting": q.waiting, "current": q.id not in self._old}

        with self._lock:
            mine = self._for is not None and self._for[0] == str(path)
            rows = [out(q) for q in self._rows if q.id not in setup.asked] if mine else []
            seen = {k: out(q)["answers"] for k, q in self._seen.items()} if mine else {}
            said = [{"id": k, **{x: e.get(x) or "" for x in ("kind", "text", "answer", "at")}, "label": e.get("label") or e["answer"], "nets": list(e.get("nets") or {}), "refs": list(e.get("refs") or {}),
                     "answers": seen.get(k, [])} for k, e in setup.asked.items() if holds(setup, e)]
            said.sort(key=lambda e: -(e["at"] or 0))
            return {"state": self.state if mine else "idle", "message": self.message if mine else "", "open": rows, "current": self._rows_for == (str(path), sha1),
                    "answered": said, "effect": self.effect if mine else None}
