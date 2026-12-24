"""Shortcuts in the planning say the same as the long way: a pour grown hole by hole, the centres worth asking about, the look close to a cut."""

import math
import random
import re

import numpy as np
import pytest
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


def test_slivers_along_an_edge_are_nothing_lost_but_a_slit_is():
    """KiCad's refill moves edges by a hair. That takes no way, and must not hide the slit, just as thin, that parts the copper."""
    copper = shapely.box(0, 0, 12, 4)
    ends = [shapely.box(0, 1, 1, 3), shapely.box(11, 1, 12, 3)]
    slivers = shapely.union_all([shapely.box(x / 10, y, x / 10 + .06, y + .005) for x in range(120) for y in (0, 3.995)])
    slit = shapely.box(6, 0, 6.004, 4)
    hole = shapely.Point(6, 2).buffer(1.0)
    ask = lambda gone: pour_room._worst(copper, copper.difference(gone), ends)  # noqa: E731
    assert ask(slivers) is None
    assert ask(slivers.union(slit))[1] == ask(slit)[1] == 0
    assert ask(slivers.union(hole)) == ask(hole) and 0 < ask(hole)[1] <= 1.0


def test_a_limit_is_held_against_what_was_measured_and_not_against_the_text():
    """1.20 of 2.33 mm is more than half, 1.1 of 2.3 is not. The text rounds down, so that it never promises more than is there; what may be written
    is decided before that. Wrong: a good place is refused by a rounding."""
    class Ctx:
        name = staticmethod(str)

    for k, w in enumerate(pour_room.TOLD):
        for b in pour_room.TOLD[k:]:
            left, before = map(float, re.findall(r"([\d.]+) mm", pour_room.narrower_words(Ctx, "+5V", "F.Cu", b, w)))
            assert left <= w and before <= b
    strip = shapely.box(0, 0, 12, 2.4)
    ends = [shapely.box(0, 0, 1, 2.4), shapely.box(11, 0, 12, 2.4)]
    before, left = pour_room._worst(strip, strip.difference(shapely.box(5, 0, 7, 1.19)), ends)
    assert left >= pour_room.KEEP_SHARE * before


def test_copper_in_rounded_rings_is_still_copper():
    """What a move takes is kept as rings rounded to the file's grid, and there a ring may touch or cross itself. Wrong: an edge pulled back ends in an error."""
    r, crossed = random.Random(1), 0
    for _ in range(600):
        whole = shapely.union_all([shapely.Point(0, 0).buffer(2), shapely.Point(3, 0).buffer(1.5)]).difference(
            shapely.union_all([shapely.Point(r.uniform(-2, 5), r.uniform(-2, 2)).buffer(r.uniform(.2, .9), quad_segs=16) for _ in range(9)]))
        parts = [shapely.Polygon(q.exterior) for q in shapely.get_parts(whole)]
        rings = [[(round(x, 2), round(y, 2)) for x, y in q.exterior.coords] for q in parts]
        crossed += any(len(q) >= 4 and not shapely.Polygon(q).is_valid for q in rings)
        assert abs(FillCut("", "", "", rings, 0.0).geom().area - shapely.union_all(parts).area) < 0.01 * whole.length
    assert crossed > 20


@pytest.mark.parametrize("ask", ["select", "handoff"])
def test_a_busy_kicad_is_left_alone_and_the_user_is_told_what_to_press(ask, monkeypatch, tmp_path):
    """KiCad takes no call while a tool or a dialog is open. Then nothing may be half done there, and the page says how to go on."""
    from fastapi import HTTPException

    from emc_advisor import kicad_bridge, server

    touched = []

    class Busy:
        name = "b.kicad_pcb"

        def get_board(self):
            return self

        def __getattr__(self, what):
            if what.startswith("_"):
                raise AttributeError(what)

            def call(*_, **__):
                if what != "get_item_bounding_box":
                    touched.append(what)
                raise RuntimeError("KiCad returned error: KiCad is busy and cannot respond to API requests right now")
            return call

    monkeypatch.setattr(kicad_bridge, "_connect", lambda *a, **k: Busy())
    monkeypatch.setattr(kicad_bridge, "FREE_WAIT_S", 0.0, raising=False)
    monkeypatch.setattr(server, "_require", lambda: (tmp_path / "b.kicad_pcb", None))
    monkeypatch.setattr(server, "_handoff_plan", lambda req: {k: [] for k in ("rip", "focus", "rings", "layer", "label", "view")})
    with pytest.raises(HTTPException) as told:
        server.kicad_select(server.SelectReq(uuids=["x"])) if ask == "select" else server.kicad_handoff(server.HandoffReq())
    assert "press Esc" in told.value.detail and not touched
