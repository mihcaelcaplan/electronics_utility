"""Minimal, fast S-expression reader for KiCad files.

Every node is a Python list whose first element is its head symbol, e.g.
``["segment", ["start", "1.0", "2.0"], ...]``. Atoms are kept as ``str``;
quoted strings become ``QStr`` (a ``str`` subclass) so callers can tell a
quoted ``"1"`` from a bare ``1`` when that matters.
"""

from __future__ import annotations

import re
from typing import Iterator

_TOKEN = re.compile(r'\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|([^\s()"]+))', re.S)


class QStr(str):
    """A string that appeared quoted in the source file."""

    __slots__ = ()


def _unescape(s: str) -> str:
    if "\\" not in s:
        return s
    return s.replace('\\"', '"').replace("\\\\", "\\").replace("\\n", "\n")


def parse(text: str) -> list:
    """Parse one top-level S-expression from ``text``."""
    stack: list[list] = []
    root: list | None = None
    for m in _TOKEN.finditer(text):
        open_, close, quoted, atom = m.groups()
        if open_:
            node: list = []
            if stack:
                stack[-1].append(node)
            stack.append(node)
        elif close:
            if not stack:
                raise ValueError("unbalanced ')' in S-expression")
            node = stack.pop()
            if not stack:
                root = node
                break
        elif quoted is not None:
            if stack:
                stack[-1].append(QStr(_unescape(quoted)))
        elif atom is not None:
            if stack:
                stack[-1].append(atom)
    if root is None:
        raise ValueError("no complete S-expression found")
    return root


# ---- navigation helpers -------------------------------------------------


def children(node: list, key: str) -> Iterator[list]:
    """All direct child lists whose head is ``key``."""
    for c in node:
        if isinstance(c, list) and c and c[0] == key:
            yield c


def child(node: list, key: str) -> list | None:
    for c in node:
        if isinstance(c, list) and c and c[0] == key:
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
