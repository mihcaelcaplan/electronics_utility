"""Plane geometry for fit.py: arcs through three points, fitted lines and circles, corner blends, a smooth curve through points."""

from __future__ import annotations

import math

import numpy as np

from .types import Piece, Pt

FINE_MM = 0.002  # own choice: the chords used for every check stay this close to their arc


def add(p: Pt, v: Pt, k: float = 1.0) -> Pt:
    return p[0] + k * v[0], p[1] + k * v[1]


def sub(p: Pt, q: Pt) -> Pt:
    return p[0] - q[0], p[1] - q[1]


def dot(a: Pt, b: Pt) -> float:
    return a[0] * b[0] + a[1] * b[1]


def cross(a: Pt, b: Pt) -> float:
    return a[0] * b[1] - a[1] * b[0]


def unit(v: Pt) -> Pt:
    d = math.hypot(*v)
    return (v[0] / d, v[1] / d) if d > 0 else (0.0, 0.0)


def turned(v: Pt, a: float) -> Pt:
    c, s = math.cos(a), math.sin(a)
    return v[0] * c - v[1] * s, v[0] * s + v[1] * c


def turn(u: Pt, v: Pt) -> float:
    """The signed angle from one direction to another, -pi to pi."""
    return math.atan2(cross(u, v), dot(u, v))


def circle(a: Pt, b: Pt, c: Pt) -> tuple[Pt, float] | None:
    """(centre, radius) through three points; None if they lie on a line."""
    p, q = sub(b, a), sub(c, a)
    d = 2 * cross(p, q)
    if abs(d) <= 1e-9 * (math.hypot(*p) * math.hypot(*q) + 1e-12):
        return None
    pp, qq = dot(p, p), dot(q, q)
    o = ((q[1] * pp - p[1] * qq) / d, (p[0] * qq - q[0] * pp) / d)
    return add(a, o), math.hypot(*o)


def sweep(p: Piece) -> tuple[Pt, float, float, float] | None:
    """(centre, radius, angle of the start, signed angle covered) of an arc; None for a straight piece."""
    if p.mid is None or (got := circle(p.start, p.mid, p.end)) is None:
        return None
    c, r = got
    a, m, b = (math.atan2(q[1] - c[1], q[0] - c[0]) for q in (p.start, p.mid, p.end))
    full = 2 * math.pi
    total = (b - a) % full
    return c, r, a, total if (m - a) % full <= total else total - full


def points(p: Piece, seg: float = math.inf, err: float = FINE_MM) -> list[Pt]:
    """The piece as straight steps of at most ``seg`` that stay within ``err`` of it, both ends included."""
    got = sweep(p)
    if got is None:
        return [p.start, p.end]
    c, r, a, total = got
    step = 2 * math.acos(max(0.0, 1 - err / r)) if r > err else math.pi / 2
    n = max(2, math.ceil(abs(total) / min(step, math.pi / 2)), math.ceil(abs(total) * r / seg))
    return [p.start, *((c[0] + r * math.cos(a + total * k / n), c[1] + r * math.sin(a + total * k / n)) for k in range(1, n)), p.end]


def ends(p: Piece) -> tuple[Pt, Pt]:
    """The directions in which the piece starts and arrives."""
    got = sweep(p)
    if got is None:
        return (u := unit(sub(p.end, p.start))), u
    c, _, _, total = got
    quarter = math.copysign(math.pi / 2, total)
    return unit(turned(sub(p.start, c), quarter)), unit(turned(sub(p.end, c), quarter))


def meet(p: Pt, u: Pt, q: Pt, v: Pt) -> Pt | None:
    """Where the line through ``p`` along ``u`` crosses the one through ``q`` along ``v``; None if they hardly turn against each other."""
    d = cross(u, v)
    return add(p, u, cross(sub(q, p), v) / d) if abs(d) > math.sin(math.radians(8)) else None


def line_through(pts: np.ndarray, w: np.ndarray) -> tuple[Pt, Pt, float]:
    """(a point, the direction, the largest distance of a point from it) of the straight line that fits these points best, each with its weight."""
    m = (pts * w[:, None]).sum(axis=0) / w.sum()
    d = pts - m
    a = 0.5 * math.atan2(2 * float((w * d[:, 0] * d[:, 1]).sum()), float((w * d[:, 0] ** 2).sum() - (w * d[:, 1] ** 2).sum()))
    u = math.cos(a), math.sin(a)
    if u[0] * (pts[-1, 0] - pts[0, 0]) + u[1] * (pts[-1, 1] - pts[0, 1]) < 0:
        u = -u[0], -u[1]
    return (float(m[0]), float(m[1])), u, float(np.abs(d[:, 0] * u[1] - d[:, 1] * u[0]).max())


def circle_through(pts: np.ndarray) -> tuple[Pt, float, float] | None:
    """(centre, radius, the largest distance of a point from it) of the circle that fits these points best."""
    m = pts.mean(axis=0)
    d = pts - m
    z = (d**2).sum(axis=1)
    sxx, syy, sxy = float((d[:, 0] ** 2).sum()), float((d[:, 1] ** 2).sum()), float((d[:, 0] * d[:, 1]).sum())
    sxz, syz = float((d[:, 0] * z).sum()), float((d[:, 1] * z).sum())
    det = sxx * syy - sxy * sxy
    if det <= 1e-12 * (sxx + syy) ** 2:
        return None
    x, y = (sxz * syy - syz * sxy) / (2 * det), (syz * sxx - sxz * sxy) / (2 * det)
    r = math.sqrt(x * x + y * y + float(z.mean()))
    return (float(m[0]) + x, float(m[1]) + y), r, float(np.abs(np.hypot(d[:, 0] - x, d[:, 1] - y) - r).max())


def arc_from(s: Pt, u: Pt, e: Pt) -> Piece:
    """The arc that leaves ``s`` along ``u`` and ends in ``e``; straight if that is no arc to speak of."""
    c = sub(e, s)
    a = turn(u, c)  # half of what the arc turns
    if abs(a) < 1e-4 or math.hypot(*c) < 1e-6:
        return Piece(s, e)
    return Piece(s, e, add(add(s, c, 0.5), turned(c, -math.pi / 2), math.tan(a / 2) / 2))


def blend(x: Pt, u: Pt, v: Pt, r: float, kind: str) -> list[Piece]:
    """What takes the place of the corner ``x`` between a straight piece along ``u`` and one along ``v``. "round": one arc of radius ``r``. "smooth": the
    same sharpest radius, with a wider arc before and after it. "chamfer": a straight cut ``r`` from the corner."""
    a = turn(u, v)
    if kind == "chamfer":
        return [Piece(add(x, u, -r), add(x, v, r))]
    parts = [(1.0, r)] if kind == "round" else [(0.2, EASE * r), (0.6, r), (0.2, EASE * r)]
    at, way, out = (0.0, 0.0), u, []
    for share, rr in parts:
        b = a * share
        to = add(at, turned(way, b / 2), 2 * rr * math.sin(abs(b) / 2))
        out.append(arc_from(at, way, to))
        at, way = to, turned(way, b)
    t = reach_of(a, r, kind)
    off = add(x, u, -t)
    move = lambda p: add(p, off)  # noqa: E731
    return [Piece(move(p.start), move(p.end), move(p.mid) if p.mid else None) for p in out]


EASE = 2.5  # own choice: the arcs before and after a smooth corner are this much wider


def reach_of(a: float, r: float, kind: str) -> float:
    """How much of each straight piece the blend of a corner turning by ``a`` takes."""
    if kind == "chamfer":
        return r
    if kind == "round":
        return r * math.tan(abs(a) / 2)
    half, at, way = abs(a) / 2, (0.0, 0.0), 0.0
    for share, rr in ((0.2, EASE * r), (0.6, r), (0.2, EASE * r)):
        b = 2 * half * share
        at = add(at, (math.cos(way + b / 2), math.sin(way + b / 2)), 2 * rr * math.sin(b / 2))
        way += b
    return math.hypot(*at) / (2 * math.cos(half))  # the blend is symmetric: its two ends lie equally far from the corner


def biarc(p: Pt, u: Pt, q: Pt, v: Pt) -> list[Piece]:
    """From ``p``, leaving along ``u``, to ``q``, arriving along ``v``, without a kink: two arcs, or one where one does it."""
    c, t = sub(q, p), add(u, v)
    k, b = 2 * (1 - dot(u, v)), dot(c, t)
    d = (dot(c, c) / (2 * b) if b > 0 else 0.0) if k < 1e-9 else (math.sqrt(b * b + k * dot(c, c)) - b) / k
    if d <= 1e-6:
        return [Piece(p, q)]
    g, h = add(p, u, d), add(q, v, -d)
    m = add(g, sub(h, g), 0.5)
    one, two = arc_from(p, u, m), arc_from(m, unit(sub(h, g)), q)
    a, z = circle(one.start, one.mid, one.end) if one.mid else None, circle(two.start, two.mid, two.end) if two.mid else None
    if a and z and math.dist(a[0], z[0]) + abs(a[1] - z[1]) < 1e-5 * a[1] or a is None and z is None:
        return [Piece(p, q, m if a else None)]
    return [one, two]
