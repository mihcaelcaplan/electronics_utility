"""Shortcuts in the planning say the same as the long way: a pour grown hole by hole, the centres worth asking about, the look close to a cut."""

import math
import random

import numpy as np
import shapely

from emc_advisor import pour_room
from boards import supply_strip
from emc_advisor.analysis import build_context
from emc_advisor.board import load_board
from emc_advisor.fixes import ARC, Placer, _Grown, _mends, design_rules
from emc_advisor.moves import FillCut
from emc_advisor.project import Setup
from emc_advisor.stitch_caps import Spots


def pour(seed: int):
    """A pour with a notch and some 60 holes round pads, vias and traces, some of them run together."""
    r = random.Random(seed)
    gone = [shapely.Point(r.uniform(1, 23), r.uniform(1, 23)).buffer(r.uniform(0.3, 1.2), quad_segs=r.choice([2, 8])) for _ in range(50)]
    gone += [shapely.LineString([(x := r.uniform(2, 20), y := r.uniform(2, 20)), (x + r.uniform(-4, 4), y + r.uniform(-4, 4))]).buffer(0.25) for _ in range(12)]
    return max(shapely.get_parts(shapely.box(0, 0, 24, 24).difference(shapely.union_all([*gone, shapely.box(10, 20, 11, 30)]))), key=lambda q: q.area)


def test_a_pour_grown_hole_by_hole_is_the_pour_grown_whole():
    rng = np.random.default_rng(1)
    for seed in range(4):
        q, by = pour(seed), 0.5 * ARC
        whole = q.buffer(by, quad_segs=8)
        c = shapely.get_coordinates(whole)
        at = np.concatenate([c + rng.normal(0, 1e-3, c.shape), rng.uniform(-2, 26, (3000, 2))])
        old = shapely.contains_xy(whole, at[:, 0], at[:, 1])
        assert old.any() and not old.all() and (_Grown([(q, by)]).over(at[:, 0], at[:, 1]) == old).all()


def test_no_centre_near_far_ground_is_left_out():
    rng = np.random.default_rng(2)
    for _ in range(40):
        far = rng.uniform(-30, 40, 2) + rng.integers(0, 30, (int(rng.integers(1, 30)), 2))
        at = rng.uniform(-50, 90, (2000, 2))
        near = shapely.distance(shapely.multipoints(far), shapely.points(at)) <= 5.0
        asked = _mends(far, at[:, 0], at[:, 1])
        assert asked[near].all() and not asked.all()


def test_the_look_close_to_a_cut_says_what_the_whole_window_says(monkeypatch):
    r, said = random.Random(3), set()
    for seed in range(4):
        copper = pour(seed)
        ends = [shapely.Point(x, y).buffer(0.3) for x, y in ((1, 1), (23, 1), (1, 23), (23, 23))]
        for _ in range(6):
            at = shapely.Point(r.uniform(4, 20), r.uniform(4, 20))
            cut, win, answers = at.buffer(0.7, quad_segs=16), at.buffer(pour_room.AROUND_MM, quad_segs=8), []
            for plain in (0, math.inf):  # always look close first; never
                monkeypatch.setattr(pour_room, "PLAIN", plain)
                old = copper.intersection(win)
                rim = pour_room._polys(old.difference(at.buffer(pour_room.AROUND_MM - 0.5, quad_segs=8)))
                ladder = pour_room.Ladder(lambda w: pour_room._core(copper, w), win, [], old, cut, copper)
                answers.append(ladder.measure([*[e for e in ends if e.intersects(old)], *rim]))
            assert answers[0] == answers[1]
            said.add(answers[0])
    assert len(said) > 3  # not one answer for all


def test_a_capacitor_names_a_pour_also_when_its_cuts_come_in_another_order(tmp_path):
    """The same holes in the same pour, listed the other way round: a place looked at again. Wrong: the pour is left out of the text."""
    board = load_board(supply_strip().save(tmp_path))
    ctx = build_context(board, Setup())[0]
    pour = max((z for z in board.zones if z.net == "+5V"), key=lambda z: z.outline.area)
    layer = next(iter(pour.fills))
    at = pour.outline.centroid
    rings = [list(shapely.Point(at.x + dx, at.y).buffer(0.4).exterior.coords) for dx in (-0.6, 0.6)]
    spots = Spots(ctx, Placer(ctx, design_rules(board)), {}, ("1", "2"))
    texts = []
    for order in (rings, rings[::-1]):
        cut = FillCut(pour.uuid, layer, pour.net, order, 0.0)
        assert not spots._asked(spots.room, cut)
        texts.append(spots.room.words([cut]))
    assert texts[0] == texts[1] and "+5V" in texts[0]
