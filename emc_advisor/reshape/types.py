"""What the parts of the reshape helper hand to each other. Points are (x, y) in mm, y grows down, as in the board file."""

from __future__ import annotations

from dataclasses import dataclass

from shapely.geometry import Polygon

Pt = tuple[float, float]


@dataclass(frozen=True)
class Piece:
    """A straight piece, or with ``mid`` the arc from ``start`` through ``mid`` to ``end``."""

    start: Pt
    end: Pt
    mid: Pt | None = None


@dataclass(frozen=True)
class Outline:
    """Closed: each piece starts where the last one ended, and the first where the last ends."""

    pieces: tuple[Piece, ...]


@dataclass(frozen=True)
class Guide:
    """A neighbour's edge to run alongside at this gap."""

    piece: Piece
    gap: float
    what: str  # "board edge", "zone GND", "track /CLK"


@dataclass(frozen=True)
class Axis:
    """A line the board outline is symmetric about."""

    point: Pt
    direction: Pt
    what: str


@dataclass(frozen=True)
class Context:
    """Where the outline may be, and what it must not cover. Either area may be a MultiPolygon, and ``avoid`` may be empty."""

    inside: Polygon
    avoid: Polygon
    guides: tuple[Guide, ...]
    axes: tuple[Axis, ...]


@dataclass(frozen=True)
class Handle:
    """A control point the user may nudge. Its id stays the same between two calls with the same input."""

    id: str
    at: Pt
    kind: str


@dataclass(frozen=True)
class Options:
    curve: str = "arc"
    tolerance_mm: float = 0.1
    min_radius_mm: float = 0.2
    follow: bool = True
    mirror: int | None = None  # index into Context.axes
    mirror_keep: str = "larger"  # "larger" | "left" | "right", seen along the axis's direction on the screen


@dataclass(frozen=True)
class Result:
    outline: Outline
    handles: tuple[Handle, ...]
    notes: tuple[str, ...]
    moved_mm: float  # the furthest the outline went from the original
