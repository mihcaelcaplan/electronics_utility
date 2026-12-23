"""The batched search for legal via places against the plain definition, one centre and one item at a time."""

from __future__ import annotations

import math

import numpy as np
import pytest
import shapely
from shapely.geometry import Point

from emc_advisor.analysis import build_context
from emc_advisor.board import load_board
from emc_advisor.fixes import Placer, _cores, _tiles, design_rules
from emc_advisor.project import Setup

from .test_return_path import C4, make
from .test_rules import part


@pytest.fixture(scope="module")
def placer(tmp_path_factory):
    rng = np.random.default_rng(3)
    items = [("seg", str(rng.choice(["F.Cu", "In2.Cu", "B.Cu"])), str(rng.choice(["GND", "SIG", "CLK"])), tuple(p), tuple(p + d))
             for p, d in zip(rng.uniform(3, 34, (60, 2)).round(2), rng.uniform(-6, 6, (60, 2)).round(2))]
    items += [("via", str(rng.choice(["GND", "SIG"])), tuple(p)) for p in rng.uniform(3, 37, (25, 2)).round(2)]
    items += [part(f"U{i}", tuple(p), (0, 0, "GND"), (1.2, 0, "SIG"), (0, 1.5, "CLK", "", "passive", "thru_hole")) for i, p in enumerate(rng.uniform(5, 34, (12, 2)).round(1), 1)]
    pours = {"In1.Cu": [("GND", [(1, 1, 44, 39)])], "In2.Cu": [("SIG", [(36, 5, 55, 35)]), ("CLK", [(6, 6, 9, 9)])], "B.Cu": [("GND", [(1, 1, 44, 39)])]}
    ctx = build_context(load_board(make(tmp_path_factory.mktemp("b"), C4, pours, items)), Setup())[0]
    return Placer(ctx, design_rules(ctx.board))


def plain(pl, x, y, net, size, drill, give):
    """Is there room for a via here? Every item of every layer by itself."""
    R, here = size / 2, Point(x, y)
    if not pl.inner(R).contains(here):
        return False
    for l in pl.cu:
        for i, g in enumerate(pl.geoms[l]):
            other = pl.nets[l][i] != net
            if (other or pl.ispad[l][i]) and not (give and pl.isfill[l][i]):
                need = R + (float(pl.gaps(l, i, net)) if other else pl.rules.clearance)
                if g.distance(here) <= need - 1e-4:
                    return False
    return all(math.dist(c, (x, y)) >= pl.rules.hole_gap(size, drill, r) for c, r in pl.holes)


@pytest.mark.parametrize("net", ["GND", "SIG"])
@pytest.mark.parametrize("give", [False, True])
def test_many_centres_at_once_give_the_answer_of_one_at_a_time(placer, net, give):
    rng = np.random.default_rng(5)
    xs, ys = rng.uniform(0, 60, 1500).round(3), rng.uniform(0, 40, 1500).round(3)
    want = np.array([plain(placer, x, y, net, 0.6, 0.3, give) for x, y in zip(xs, ys)])
    got = placer.legal_points(xs, ys, net, 0.6, 0.3, fills_give_way=give)
    big = [g for l in placer.cu for g, n in zip(placer.geoms[l][placer.isfill[l]], placer.nets[l][placer.isfill[l]]) if n != net and g.area >= 20]
    sure = np.array([all(abs(g.distance(Point(x, y)) - 0.5) > 0.01 for g in big) for x, y in zip(xs, ys)])  # a big pour is grown as a drawn shape, a little wide
    assert (got == want)[sure].all() and 50 < want.sum() < 1450


def test_a_large_grid_in_tiles_gives_the_answer_of_small_lots(placer):
    xs, ys = (g.ravel().round(3) for g in np.meshgrid(np.arange(0.5, 59, 0.5), np.arange(0.5, 39, 0.5)))
    assert len(_tiles(xs, ys, np.ones(len(xs), bool))) > 1 and sorted(np.concatenate(_tiles(xs, ys, xs > 3))) == list(np.flatnonzero(xs > 3))
    whole = placer.legal_points(xs, ys, "GND", 0.6, 0.3)
    assert (whole == np.concatenate([placer.legal_points(xs[k : k + 500], ys[k : k + 500], "GND", 0.6, 0.3) for k in range(0, len(xs), 500)])).all()


def test_blockers_of_many_centres_are_those_of_each(placer):
    ats = [tuple(p) for p in np.random.default_rng(7).uniform(0, 40, (80, 2)).round(3)]
    assert placer.blockers_at(ats, "GND", 0.6, 0.3) == [placer.blockers(a, "GND", 0.6, 0.3) for a in ats]


def test_a_core_lies_inside_its_shape(placer):
    ell = shapely.Polygon([(0, 0), (4, 0), (4, 1), (1, 1), (1, 4), (0, 4)])
    shapes = [shapely.box(0, 0, 2, 1), shapely.affinity.rotate(shapely.box(0, 0, 3, 1), 30), Point(3, 3).buffer(1), ell]
    cores = _cores(shapes)
    assert cores[3] is None and all(cores[:3])
    for i in np.flatnonzero(placer.firm.r > 0):
        assert placer.firm.geoms[i].buffer(1e-6).contains(shapely.LineString([placer.firm.a[i], placer.firm.b[i]]).buffer(placer.firm.r[i]))


# ---- the same answer on every processor --------------------------------------------------------------------


def _shaken(seed: int, monkeypatch):
    """numpy as on another processor: cos, sin and hypot differ in the last digit, and a sort that is not stable breaks ties its own way."""
    rng = np.random.default_rng(seed)
    argsort = np.argsort

    def shake(f):
        def g(*a, **k):
            y = np.asarray(f(*a, **k))
            return np.nextafter(y, rng.choice([-np.inf, np.inf], y.shape)) if y.ndim else y
        return g

    for name in ("cos", "sin", "hypot"):
        monkeypatch.setattr(np, name, shake(getattr(np, name)))
    monkeypatch.setattr(np, "argsort", lambda a, axis=-1, kind=None, **k: argsort(a, axis=axis, kind=kind, **k) if kind == "stable" or np.ndim(a) != 1
                        else np.lexsort((rng.random(len(a)), a)))


@pytest.mark.parametrize("case", ["vias", "vias_through_a_pour", "esd", "stitching"])
def test_the_processor_does_not_choose_the_vias(tmp_path, case):
    """With numpy's AVX routines off, 29 of 114 boards once got other previews from the same version."""
    from emc_advisor.analysis import analyse

    from . import test_guard

    path = getattr(test_guard, case)(tmp_path)
    plans = lambda: {f["id"]: f["preview"] for f in analyse(path)[1]["findings"]}  # noqa: E731
    first = plans()
    assert any(p and p["vias"] for p in first.values())
    for seed in range(4):
        with pytest.MonkeyPatch.context() as m:
            _shaken(seed, m)
            assert plans() == first


def test_centres_and_order_do_not_hang_on_the_last_digit():
    from emc_advisor import fixes

    half = 10.0005
    assert len({float(fixes._um(np.array([x]))[0]) for x in (half, np.nextafter(half, 0), np.nextafter(half, 99))}) == 1
    assert list(fixes._best_first(np.array([2.0, 1.0 + 1e-15, 1.0, np.inf, 0.999]))) == [4, 1, 2, 0, 3]
