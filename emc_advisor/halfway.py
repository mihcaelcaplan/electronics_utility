"""Is this save a finished edit, or is the user in the middle of one?

Somebody who moves a part saves with its traces still where they were; somebody who draws a trace again saves with the old one gone. Such a
save is no news yet: what it tore is usually whole again a save later. So nobody is told until the copper hangs together again or the user
has left it alone for a while (feed.py). Only what this edit tore counts: a net that was open before is the user's plan, not a pause."""

from __future__ import annotations

import os

from .board import Board
from .facts import Copper
from .open_ends import Compared
from .quoting import q

HOLD_S, HOLD_MOST_S = float(os.environ.get("EMC_ADVISOR_HOLD_S") or 45), 180.0  # own choices: without another save for so long it is meant; however often it is saved, told after so long


def torn(was: Board, now: Board, nets) -> set[str]:
    """Those of these nets with pads that hung together and do not any more, pours included."""
    c = Compared(was, now)
    return {n for n in nets if n and c.torn(n, False)}


def begun(was: Copper, now: Copper, net: str) -> bool:
    """A trace that was started and leads nowhere yet: it has an end on nothing that was not there, and some pads of its net are still apart."""
    if not now.tracks[net] or (new := now.groups(net)) is None or (old := was.groups(net)) is None:
        return False
    return bool(set(new[1]) - set(old[1])) and not any(len(s) == len(now.pads[net]) for s in new[0])


def halfway(was: Board, now: Board, blocks: list, quiet: set[str]) -> tuple[set[str], list[str]]:
    """(the nets these edits tore, one line for each thing that is not finished)."""
    drawn = {n for b in blocks for n in b.nets} - quiet
    moved = {n for b in blocks for c in b.of("part") for n in c.nets} - quiet
    open_, a, b = torn(was, now, drawn | moved), Copper(was), Copper(now)
    started = {n for n in drawn - open_ if begun(a, b, n)}
    return open_, [f"{q(n)} is open since this edit" for n in sorted(open_)] + [f"{q(n)} has a new trace that ends on nothing" for n in sorted(started)]
