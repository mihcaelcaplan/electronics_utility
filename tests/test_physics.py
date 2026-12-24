"""Do the numbers of the findings follow from the board's geometry? Every expected value here is worked out from the
description of the board, never by the tool."""

import math
import random

import pytest
from boards import CLOCK_ROLES, SCATTER_ROLES, Pcb, buck, clock_board, half_bridge, isolated_board, scatter, usb_board
from shapely.geometry import LineString, Polygon
from shapely.ops import unary_union

from emc_advisor.analysis import analyse

RETURN_VIA_MM = 1.5  # README, check 3
STITCH_MM = 5.0  # README, ground stitching


def run(b: Pcb, folder, **setup) -> dict:
    res = analyse(b.save(folder, **setup))[1]
    assert not res["errors"], res["errors"]
    return res


def of(res: dict, check: str) -> list[dict]:
    return [f for f in res["findings"] if f["check"] == check]


def value(res: dict, check: str) -> float:
    (f,) = of(res, check)
    return f["metric_value"]


# ---- layer changes ---------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(3))
def test_return_current_needs_the_nearest_ground_via(tmp_path, seed):
    """The return current of a layer change crosses between the planes at the nearest ground via, so the distance to that
    one is the measure, and a via of another net does not count. Wrong: the board radiates where the list is silent."""
    b, vias = scatter(seed), {}
    ground = [at for net, at, *_ in b.vias if net == "GND"]
    vias = {net: min(math.dist(at, g) for g in ground) for net, at, *_ in b.vias if net.startswith("CLK")}
    got = {f["nets"][0]: f["metric_value"] for f in of(run(b, tmp_path, roles=SCATTER_ROLES), "return_via")}
    assert got == pytest.approx({net: d for net, d in vias.items() if d > RETURN_VIA_MM}, abs=0.01)


@pytest.mark.parametrize("d, found", [(1.4, False), (1.6, True)])
def test_limit_for_a_return_via(tmp_path, d, found):
    """1.5 mm is the limit the README names. Wrong: a user who kept to it is told off, or one who did not hears nothing."""
    assert bool(of(run(clock_board([(20, 15 + d)]), tmp_path, roles=CLOCK_ROLES), "return_via")) is found


def test_a_via_that_misses_a_plane_joins_nothing(tmp_path):
    """The nearest ground via stands in an opening of the lower plane: no current can step across there. The next one that
    touches both planes counts. Wrong: a layer change without a return path is called fine."""
    b = clock_board([(20, 16)])
    b.pours[1].holes = [[(19.5, 15.5), (20.5, 15.5), (20.5, 16.5), (19.5, 16.5)]]
    assert value(run(b, tmp_path, roles=CLOCK_ROLES), "return_via") == pytest.approx(math.dist((20, 15), (10, 18)), abs=0.01)


def test_more_ground_vias_never_make_it_worse(tmp_path):
    """A further ground via is one more way for the current. Wrong: the user learns to leave vias out."""
    rng, spots, before = random.Random(5), [], (math.inf, math.inf)
    for k in range(6):
        res = run(clock_board(spots), tmp_path / str(k), roles=CLOCK_ROLES)
        now = tuple(max([f["metric_value"] for f in of(res, c)], default=0) for c in ("return_via", "stitching"))
        assert all(n <= b for n, b in zip(now, before)), (spots, now, before)
        before = now
        spots.append((rng.uniform(12, 28), rng.uniform(20, 28)) if k % 2 else (rng.uniform(16, 24), rng.uniform(5, 14)))


# ---- planes ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("width, slope", [(0.5, 0), (2, 0), (4, 0), (2, 1.5)])
def test_trace_over_a_slot(tmp_path, width, slope):
    """Where the plane under a trace is missing, its return current has to go round, over just the length that crosses the
    slot. Wrong: the most harmful fault on a board is missed or ranked by a made-up size."""
    b = clock_board([(20, 16)])
    slot = [(14 - slope, 11), (14 - slope + width, 11), (14 + slope + width, 19), (14 + slope, 19)]
    b.pours[0].holes = [slot]  # the layer under the top side
    over = LineString([(10, 15), (20, 15)]).intersection(Polygon(slot).buffer(0)).length
    assert value(run(b, tmp_path, roles=CLOCK_ROLES), "return_gap") == pytest.approx(over, abs=0.35)  # the trace's edges reach a little farther on a slanted slot


def test_slot_in_a_plane_that_carries_no_return(tmp_path):
    """The return runs in the plane next to the trace. A slot in the plane behind that one, or beside the trace, is no gap.
    Wrong: the user repairs a plane that was fine."""
    b = clock_board([(20, 16)])
    b.pours[1].holes = [[(14, 11), (16, 11), (16, 19), (14, 19)]]  # In2, while the trace there runs on top
    b.pours[0].holes = [[(12, 18), (18, 18), (18, 20), (12, 20)]]  # In1, but 3 mm beside it
    assert not of(run(b, tmp_path, roles=CLOCK_ROLES), "return_gap")


@pytest.mark.parametrize("seed", range(3))
def test_farthest_ground_from_a_via(tmp_path, seed):
    """Two ground pours are one plane only near their vias; what counts is the spot farthest from any. Wrong: patches of
    plane that resonate go unseen. (The tool looks on a 1 mm grid, so half a grid square may be missing.)"""
    rng = random.Random(seed)
    spots = [(rng.uniform(2, 38), rng.uniform(2, 11)) for _ in range(4)]
    ground = [*spots, (10, 18), (30, 18)]
    far = max(min(math.dist((x / 4, y / 4), g) for g in ground) for x in range(2, 159) for y in range(2, 119))  # the pours: 0.5 to 39.5, 0.5 to 29.5
    res = run(clock_board(spots), tmp_path, roles=CLOCK_ROLES)
    assert value(res, "stitching") == pytest.approx(far, abs=0.75)
    p = of(res, "stitching")[0]["preview"]
    ground += [v["at"] for v in p["vias"]]
    after = max(min(math.dist((x / 4, y / 4), g) for g in ground) for x in range(2, 159) for y in range(2, 119))
    assert p["after"] == pytest.approx(after, abs=0.75)  # nor may the fix promise more than it does


@pytest.mark.parametrize("xs, ys, found", [(range(2, 39, 6), range(3, 28, 6), False), (range(5, 36, 10), range(5, 26, 10), True)])
def test_limit_for_stitching(tmp_path, xs, ys, found):
    """In a square of vias the middle is 0.707 of the pitch from each: with 6 mm that is 4.2 mm, within the README's 5 mm; with
    10 mm it is 7.1 mm and too far. (The corners of the board are nearer: 6.4 mm at most.)"""
    b = Pcb().pour("GND", "In1.Cu").pour("GND", "In2.Cu")
    for x in xs:
        for y in ys:
            b.via("GND", (x, y))
    assert bool(of(run(b, tmp_path, roles=CLOCK_ROLES), "stitching")) is found


# ---- converters --------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(3))
def test_loop_of_a_half_bridge(app, tmp_path, seed):
    """The switched current runs capacitor, high side, low side, capacitor: its length is the way round those six pads, its
    area what they enclose. Wrong: the wrong converter is called the noisy one."""
    rng = random.Random(seed)
    cap, high, low = (26 + rng.uniform(-1, 5), 12 + rng.uniform(-1, 1)), (20 + rng.uniform(-1, 1), 9 + rng.uniform(-2, 1)), (20 + rng.uniform(-1, 1), 14 + rng.uniform(0, 2))
    (x, y), (a, b), (c, d) = cap, high, low
    way = Polygon([(x - .8, y), (a + 1, b), (a - 1, b + 1), (c + 1, d), (c - 1, d + 1), (x + .8, y)])
    app.open(half_bridge(cap, high, low).save(tmp_path))
    (loop,) = app.ok("GET", "/api/loops")["loops"]
    assert loop["cap"] == "C1"
    assert loop["measured"]["length"] == pytest.approx(way.length, abs=0.02)
    if way.is_valid:  # a way that crosses itself: the README says what is measured then
        assert loop["measured"]["area"] == pytest.approx(way.area, abs=0.1)


def test_copper_of_a_switch_node(tmp_path):
    """The copper that swings with the switch node couples by its area: pour and pads together, counted once. Wrong: the
    trim is offered for the wrong node."""
    b = buck()
    copper = unary_union([Polygon(b.pours[0].outline)] + [g for _, q, _, g in b.pads() if q.net == "SW"])
    assert value(run(b, tmp_path), "switch_node") == pytest.approx(copper.area, rel=0.01)


# ---- connectors --------------------------------------------------------------------------------------


@pytest.mark.parametrize("x", [4.4, 6.0, 9.0])
def test_ground_of_a_connector(tmp_path, x):
    """What a cable brings in goes to ground through the socket's ground pad, and all the way to the plane is inductance:
    from the pad's edge (x = 3.3) to the via's (x - 0.3). Up to 1.5 mm is good by the README. Wrong: ESD goes into the chip."""
    got = of(run(usb_board(x), tmp_path), "io_ground")
    assert [f["metric_value"] for f in got] == ([pytest.approx(x - 0.3 - 3.3, abs=0.01)] if x > 5.1 else [])


# ---- the whole board ----------------------------------------------------------------------------------


def clean_board() -> Pcb:
    return clock_board([(20, 16), *((x, y) for x in range(3, 40, 5) for y in (3, 7, 11, 20, 24, 27))])


def test_clean_board_has_no_findings(tmp_path):
    """Solid planes, a ground via at the layer change, ground stitched every 5 mm: nothing is wrong. Wrong: the list cries
    wolf, and nobody reads it."""
    res = run(clean_board(), tmp_path, roles=CLOCK_ROLES)
    assert res["findings"] == [] and res["coverage"]["complete"]


BOARDS = {
    "slot": lambda: _with_slot(clock_board()), "bridge": half_bridge, "buck": buck, "usb": usb_board, "isolated": isolated_board, "random": lambda: scatter(11),
}


def _with_slot(b: Pcb) -> Pcb:
    b.pours[0].holes = [[(14, 11), (16, 11), (16, 19), (14, 19)]]
    return b


@pytest.mark.parametrize("name", BOARDS)
def test_findings_do_not_depend_on_how_the_board_lies(tmp_path, name):
    """Physics knows no left and right and no origin. The same board turned, mirrored or shifted has the same findings with the
    same sizes. Wrong: a finding is an accident of where the user put the board on the sheet."""
    def seen(b, where):
        return sorted((f["check"], f["metric_name"], sorted(f["nets"]), sorted(f["refs"]), f["metric_value"]) for f in run(b, tmp_path / where, **({} if name in ("bridge", "buck", "usb") else {"roles": SCATTER_ROLES | CLOCK_ROLES}))["findings"])

    here = seen(BOARDS[name](), "here")
    for k, how in enumerate(({"turn": 1, "by": (100.3, 80.7)}, {"turn": 2, "mirror": True, "by": (60, 13.37)})):
        there = seen(BOARDS[name]().moved(**how), str(k))
        assert [f[:4] for f in there] == [f[:4] for f in here], how
        for a, b in zip(here, there):
            assert b[4] == pytest.approx(a[4], abs=1.0 if a[0] == "stitching" else 0.03, rel=0.003), (how, a, b)  # stitching: seen on a 1 mm grid


def test_names_carry_no_physics_once_roles_are_known(tmp_path):
    """When the user has said what each net is, its name says nothing more. Wrong: a German or terse net name hides a fault."""
    roles = CLOCK_ROLES | SCATTER_ROLES
    new = {n: f"N{k}" for k, n in enumerate(roles)}
    b = scatter(4)
    a = run(b, tmp_path / "a", roles=roles)
    c = run(b.moved(rename=lambda s: new.get(s, s)), tmp_path / "b", roles={new[n]: r for n, r in roles.items()})
    seen = lambda res, name: sorted((f["check"], [name(n) for n in f["nets"]], f["metric_value"]) for f in res["findings"])  # noqa: E731
    assert seen(a, new.get) == seen(c, str)


@pytest.mark.parametrize("width, gap", [(0.2, 0.4), (0.3, 1.1)])
def test_an_edge_distance_is_drawn_from_the_copper_to_the_edge(tmp_path, width, gap):
    """The number beside the line is what a ruler shows in KiCad: from the edge of the trace to the edge of the board. Wrong: measured from the
    middle of the trace, or to another edge."""
    b = Pcb()
    y = gap + width / 2
    b.track("CLK", "F.Cu", (5, y), (25, y), width=width)
    p = b.save(tmp_path, roles={"CLK": "clock", "GND": "ground"})
    (f,) = (f for f in analyse(p)[1]["findings"] if "board edge" in f["title"])
    (line,) = (s for s in f["shapes"] if "board edge" in (s["text"] or ""))
    (ax, ay), (bx, by) = line["coords"]
    assert line["text"] == f"{gap:.2f} mm to board edge"
    assert abs(math.hypot(bx - ax, by - ay) - gap) < 0.003 and abs(by) < 0.003 and abs(ay - gap) < 0.003
