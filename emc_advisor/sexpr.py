"""Minimal, fast S-expression reader for KiCad files.

Every node is a Python list whose first element is its head symbol, e.g.
``["segment", ["start", "1.0", "2.0"], ...]``. Atoms are kept as ``str``;
quoted strings become ``QStr`` (a ``str`` subclass) so callers can tell a
quoted ``"1"`` from a bare ``1`` when that matters.
"""

from __future__ import annotations

import gc
import re
from contextlib import contextmanager
from typing import Iterator

_ATOM, _QUOTED = r'[^\s()"]++', r'"([^"\\]*+(?:\\.[^"\\]*+)*+)"'
_POINT = rf"\(xy\s++{_ATOM}\s++{_ATOM}\s*+\)"
# what comes next, by the number of the group: most of a file is points and short lists of bare atoms, taken in one go
_TOKEN = re.compile(rf"""\s*+(?:
    ({_POINT}(?:\s*+{_POINT})++)               # 1: two points or more, (xy 1.0 2.0) (xy 3.0 4.0)
  | \(\s*+({_ATOM}(?:\s++{_ATOM})*+)\s*+\)  # 2: a whole list of bare atoms, (start 1.0 2.0)
  | \(\s*+({_ATOM})                          # 3: "(" and the head
  | (\))                                     # 4
  | {_QUOTED}                                # 5
  | ({_ATOM})                                # 6
  | (\()                                     # 7: "(" before anything but an atom
  | (")                                      # 8: a quote that nothing closes
)""", re.S | re.X)


class QStr(str):
    """A string that appeared quoted in the source file."""

    __slots__ = ()


def _unescape(s: str) -> str:
    if "\\" not in s:
        return s
    return s.replace('\\"', '"').replace("\\\\", "\\").replace("\\n", "\n")


@contextmanager
def no_collecting():
    """Without Python's search for unused cycles: a parsed board is millions of lists and has none. Whoever switched it off switches it on
    again, so two threads in here at once do no harm."""
    if not gc.isenabled():
        yield
        return
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


@no_collecting()
def parse(text: str, alone: bool = False) -> list | None:
    """Parse one top-level S-expression from ``text``. ``alone``: None unless ``text`` is one complete list and nothing else."""
    stack: list[list] = []
    top: list | None = None  # the innermost open list
    for m in _TOKEN.finditer(text):
        kind = m.lastindex
        if kind == 2:
            node = m[2].split()
            if top is None:
                return node if not alone or not text[m.end():].strip() else None
            top.append(node)
        elif kind == 3 or kind == 7:
            node = [m[3]] if kind == 3 else []
            if top is not None:
                top.append(node)
            stack.append(node)
            top = node
        elif kind == 4:
            if top is None:
                if alone:
                    return None
                raise ValueError("unbalanced ')' in S-expression")
            stack.pop()
            if not stack:
                return top if not alone or not text[m.end():].strip() else None
            top = stack[-1]
        elif kind == 1:
            numbers = iter(m[1].replace("(xy", " ").replace(")", " ").split())
            points = [["xy", x, y] for x, y in zip(numbers, numbers)]
            if top is None:
                return None if alone else points[0]
            top += points
        elif alone and (top is None or kind == 8):
            return None
        elif top is not None and kind != 8:
            top.append(QStr(_unescape(m[5])) if kind == 5 else m[6])
    if alone:
        return None
    raise ValueError("no complete S-expression found")


# ---- navigation helpers -------------------------------------------------


def children(node: list, key: str) -> Iterator[list]:
    """All direct child lists whose head is ``key``."""
    for c in node:
        if type(c) is list and c and c[0] == key:
            yield c


def child(node: list, key: str) -> list | None:
    for c in node:
        if type(c) is list and c and c[0] == key:
            return c
    return None


def value(node: list, key: str, default=None):
    """First atom of child ``key``, e.g. ``(width 0.2)`` -> ``"0.2"``."""
    c = child(node, key)
    if c is None or len(c) < 2:
        return default
    return c[1]


def fvalue(node: list, key: str, default: float | None = None) -> float | None:
    v = value(node, key)
    if v is None:
        return default
    try:
        return float(v)
    except ValueError:
        return default


def xy(node: list | None) -> tuple[float, float] | None:
    if node is None or len(node) < 3:
        return None
    return float(node[1]), float(node[2])
