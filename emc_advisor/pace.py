"""How a full analysis makes room: it stops when the file it reads was saved again, and it waits a moment
while the quick look at the same save is under way (feed.py)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from .analysis import file_fingerprint

MAX_PAUSE_S = 2.0  # for a whole run


class Superseded(Exception):
    """The board was saved again: this run is about a file that is gone."""


class Pace:
    def __init__(self) -> None:
        self.idle = threading.Event()  # cleared while a quick look is under way; needs no other lock
        self.idle.set()

    def step(self, path: Path, sha1: str):
        """For ``analyse``, called before each of its steps, on the version ``sha1`` of the file."""
        left, seen = MAX_PAUSE_S, None

        def step() -> None:
            nonlocal left, seen
            try:
                st = path.stat()
                if (now := (st.st_mtime_ns, st.st_size)) != seen:
                    if file_fingerprint(path)["sha1"] != sha1:
                        raise Superseded(f"{path.name} was saved again")
                    seen = now
            except OSError:
                return  # gone for a moment: the caller finds out when it reads it again
            if left > 0 and not self.idle.is_set():
                t = time.monotonic()
                self.idle.wait(left)
                left -= time.monotonic() - t
        return step
