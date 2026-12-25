"""``serve --reload``: the advisor starts itself again when its own code was changed, with the board it has open. Not while something of the
user's waits in its memory (queued moves, accepted fixes) or a board is being written, and not with code that does not compile."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

HERE, QUIET_S = Path(__file__).resolve().parent, 1.5  # so long after the last change


def stamps() -> dict[str, int]:
    return {p.name: p.stat().st_mtime_ns for p in HERE.glob("*.py")}


def compiles() -> bool:
    try:
        for p in HERE.glob("*.py"):
            compile(p.read_bytes(), str(p), "exec")
        return True
    except (SyntaxError, ValueError, OSError):
        return False


def watch(idle, board, port: int, before) -> None:
    """``idle()``: may it stop now? ``board()``: what to open again. ``before()``: what has to end first."""
    def run() -> None:
        was = stamps()
        while True:
            time.sleep(0.5)
            try:
                now = stamps()
                if now == was:
                    continue
                time.sleep(QUIET_S)
                if stamps() != now or not compiles() or not idle():
                    continue
                before()
                args = [sys.executable, "-m", "emc_advisor", "serve", *([str(b)] if (b := board()) else []), "--port", str(port), "--reload"]
                print("its code changed: starting again", flush=True)
                os.execv(sys.executable, args)
            except Exception as e:  # e.g. another board is just being opened: looked at again
                print(f"could not start again: {e}", flush=True)
    threading.Thread(target=run, daemon=True).start()
