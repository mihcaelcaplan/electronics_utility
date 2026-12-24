"""Is switching current through one via found, and only there? Every expected value is worked out from the description of
the board, never by the tool. The check is called directly: it is not yet in the list of checks that ``analyse`` runs."""

import math

import pytest
from boards import Pcb, buck, half_bridge

from emc_advisor.analysis import build_context
from emc_advisor.board import load_board
from emc_advisor.project import load_setup
from emc_advisor.via_current import check_via_current, legs, neck

PLATING = 0.020  # mm of copper in a plated hole: IPC-6012 class 2, the module's stated assumption
FOIL = 0.035  # mm, 1 oz copper: the boards written here give no stackup
DRILL = 0.3
HUB = (16, 11)  # where the switch node leaves the top layer


def barrel(drill: float = DRILL) -> float:
    """Copper cross-section of a plated hole: a tube round the finished hole."""
    return math.pi * (drill + PLATING) * PLATING


def stage(vias: int = 1, width: float = 1.0, coil: str = "B.Cu", ground: str = "top") -> Pcb:
    """The half bridge of boards.py with its copper. On top: the input capacitor to Q1's drain, Q1's source to Q2's drain and on to
    a hub at (16, 11). ``coil`` is the side of the inductor: on the bottom the switch node gets there through ``vias`` vias in a
    column, 1 mm apart, joined by tracks ``width`` wide on both sides; on top by a track. The ground of Q2 and of the capacitor
    is joined on top, or (``ground="vias"``) only through one via each into the inner planes. The gate of Q1 always comes from
    the driver through two vias and the bottom layer: a signal."""
    b = half_bridge()
    next(p for p in b.parts if p.ref == "L1").side = coil
    b.track("VIN", "F.Cu", (25.2, 12), (21, 10), width=width)
    b.track("SW", "F.Cu", (21, 14), (20, 12), (19, 11), HUB, width=width)
    if coil == "B.Cu":
        last = (HUB[0], HUB[1] + vias - 1)
        for k in range(vias):
            b.via("SW", (HUB[0], HUB[1] + k), drill=DRILL)
        b.track("SW", "F.Cu", HUB, last, width=width).track("SW", "B.Cu", last, HUB, (11.5, 12), width=width)
    else:
        b.track("SW", "F.Cu", HUB, (11.5, 12), width=width)
    if ground == "top":
        b.track("GND", "F.Cu", (19, 15), (19, 17), (26.8, 17), (26.8, 12), width=width)
    else:
        b.track("GND", "F.Cu", (19, 15), (19, 17)).via("GND", (19, 17), drill=DRILL).track("GND", "F.Cu", (26.8, 12), (28.5, 12)).via("GND", (28.5, 12), drill=DRILL)
    b.track("HG", "F.Cu", (20.64, 26.5), (23, 27)).via("HG", (23, 27)).track("HG", "B.Cu", (23, 27), (23, 8), (17, 8)).via("HG", (17, 8)).track("HG", "F.Cu", (17, 8), (19, 9))
    return b


def found(b: Pcb, folder) -> list:
    path = b.save(folder)
    return check_via_current(build_context(load_board(path), load_setup(path))[0])


def places(f) -> list[tuple]:
    return [tuple(v["at"]) for v in f.extra["vias"]]


# ---- one via ---------------------------------------------------------------------------------------


def test_one_via_in_the_switch_node_carries_all_of_it(tmp_path):
    """The inductor is on the other side and one via is the only copper that leads there, so the whole inductor current is in
    that barrel. The finding names the via, counts one, and compares the two cross-sections that follow from the drill and the
    track width. Wrong: the most common fault the graders saw stays unseen."""
    (f,) = found(stage(), tmp_path)
    assert f.check == "via_current" and f.nets == ["SW"] and places(f) == [HUB]
    assert f.metric_value == 1
    assert f.extra["barrel_mm2"] == pytest.approx(barrel(), abs=1e-4)
    assert f.extra["track_mm2"] == pytest.approx(1.0 * FOIL, abs=1e-4)
    assert {"Q1", "Q2", "L1"} <= set(f.refs)  # both transistors feed the inductor through it: one finding, not two


def test_it_says_what_it_assumed_and_claims_no_overload(tmp_path):
    """Plating and foil thickness are not in the file and the current is not known. Wrong: a number the fab can change, or a
    verdict nobody can give, is read as a fact."""
    (f,) = found(stage(), tmp_path)
    text = " ".join(f.assumptions)
    assert "20 µm" in text and "35 µm" in text and "current is not known" in text
    assert "not that a via is overloaded" in f.explanation


def test_a_path_that_stays_on_one_layer_is_not_found(tmp_path):
    """With the inductor on the transistors' side a track joins them, and no current has to pass a via. Wrong: every converter
    is reported."""
    assert found(stage(coil="F.Cu"), tmp_path) == []


def test_a_via_beside_a_path_on_one_layer_squeezes_nothing(tmp_path):
    """The same, with a via on the switch node that leads to a track on the other side: the current still has its way on top.
    Wrong: a test point or a snubber's via is taken for the path."""
    b = stage(coil="F.Cu")
    b.via("SW", (14, 11.5)).track("SW", "B.Cu", (14, 11.5), (14, 20))
    assert found(b, tmp_path) == []


def test_a_signal_through_a_via_is_not_found(tmp_path):
    """The gate of Q1 passes two single vias on every one of these boards. It carries no power, so it is never named. Wrong: the
    list fills with every signal that changes layer."""
    for k, b in enumerate((stage(), stage(coil="F.Cu"))):
        assert all("HG" not in f.nets for f in found(b, tmp_path / str(k)))


# ---- several vias ----------------------------------------------------------------------------------


def test_vias_with_the_copper_of_their_track_are_not_found(tmp_path):
    """Two vias side by side share the current, and their barrels together have more copper than the 1 mm track into them.
    Wrong: a designer who did it properly is told off."""
    assert 2 * barrel() > 1.0 * FOIL
    assert found(stage(vias=2), tmp_path) == []


def test_vias_with_less_copper_than_their_track_are_found(tmp_path):
    """A 2 mm track has more copper than two such barrels: the vias are the narrow place of this path, and the designer's own
    track says so. Both are named and their copper is added up. Wrong: two vias always count as enough."""
    assert 2 * barrel() < 2.0 * FOIL
    (f,) = found(stage(vias=2, width=2.0), tmp_path)
    assert f.metric_value == 2 and sorted(places(f)) == [HUB, (HUB[0], HUB[1] + 1)]
    assert f.extra["barrel_mm2"] == pytest.approx(2 * barrel(), abs=1e-4)
    assert f.extra["track_mm2"] == pytest.approx(2.0 * FOIL, abs=1e-4)


def test_another_via_never_makes_it_worse(tmp_path):
    """Each via added beside the others is one more way for the current. Wrong: the user learns to leave vias out."""
    before = (math.inf, math.inf)
    for n in range(1, 7):
        fs = found(stage(vias=n, width=2.0), tmp_path / str(n))
        now = (len(fs), max((f.severity for f in fs), default=0.0))
        assert now[0] <= before[0] and now[1] <= before[1] + 1e-9, (n, now, before)
        before = now
    assert before == (0, 0.0)  # six of them have three times the copper of the track


def test_a_second_way_through_other_copper_counts(tmp_path):
    """One via, and beside it a second via with a track of its own to the inductor: no single barrel has all the current, though
    no two vias touch the same copper on the bottom. Wrong: only vias in one pad are counted together."""
    b = stage()
    b.track("SW", "F.Cu", HUB, (16, 14)).via("SW", (16, 14), drill=DRILL).track("SW", "B.Cu", (16, 14), (11.5, 12.5), width=1.0)
    assert found(b, tmp_path) == []


def test_two_single_vias_one_after_the_other_are_both_named(tmp_path):
    """Down through one via and up again through another to an inductor on top: the current passes both, each alone, in the
    order named. Wrong: adding a via beside the first is taken for the cure."""
    b = stage(coil="F.Cu")
    b.tracks = [t for t in b.tracks if not (t[0] == "SW" and t[3] == (11.5, 12))]  # no way on top any more
    b.via("SW", HUB, drill=DRILL).track("SW", "B.Cu", HUB, (13.5, 12), width=1.0).via("SW", (13.5, 12), drill=DRILL).track("SW", "F.Cu", (13.5, 12), (11.5, 12), width=1.0)
    (f,) = found(b, tmp_path)
    assert f.metric_value == 1 and places(f) == [HUB, (13.5, 12)]


@pytest.mark.parametrize("width, first", [(0.2, "together"), (1.0, "via")])
def test_a_long_thin_track_between_two_vias_is_what_to_cure(tmp_path, width, first):
    """Down through a via in Q1's pad, 5.6 mm along the bottom and up again to the inductor. Drawn 0.2 mm wide, that track has less
    copper than one barrel, so a second via beside each would feed the same thin track: the advice is to bring the parts together,
    and only then speaks of vias. Drawn 1 mm wide, the barrels are the narrow part and a via beside each is the cure.
    Wrong: the user adds two vias and the fault stays (endeavour2-2b, a switch node 12 mm long on a 0.25 mm inner track)."""
    assert 0.2 * FOIL < barrel() < 1.0 * FOIL and math.dist((19, 11), (13.5, 12)) > 5
    b = stage(coil="F.Cu")
    b.tracks = [t for t in b.tracks if not (t[0] == "SW" and t[3] == (11.5, 12))]  # no way on top any more
    b.via("SW", (19, 11), drill=DRILL).track("SW", "B.Cu", (19, 11), (13.5, 12), width=width).via("SW", (13.5, 12), drill=DRILL).track("SW", "F.Cu", (13.5, 12), (11.5, 12), width=1.0)
    (f,) = found(b, tmp_path)
    assert places(f) == [(19, 11), (13.5, 12)]
    together, via = f.fix.find("together"), f.fix.find("via")
    assert -1 < (together if first == "together" else via) and (first == "via" or together < via), f.fix
    assert ("0.2 mm track" in f.fix) is (width == 0.2)
    assert (f.fix.startswith("Put another via")) is (width == 1.0)


# ---- supply and return -----------------------------------------------------------------------------


def test_the_return_of_a_transistor_through_one_via(tmp_path):
    """Q2's source and the capacitor's ground pad each reach the plane through one via and are joined nowhere else: the loop
    current passes both. A second via beside each halves it, and two barrels have more copper than the 0.2 mm tracks there.
    Wrong: a motor phase returning through one via (the graders' foc lead) is missed, or still reported after the fix."""
    (f,) = found(stage(coil="F.Cu", ground="vias"), tmp_path / "one")
    assert f.nets == ["GND"] and sorted(places(f)) == [(19, 17), (28.5, 12)] and f.metric_value == 1
    b = stage(coil="F.Cu", ground="vias")
    b.track("GND", "F.Cu", (19, 17), (20, 17)).via("GND", (20, 17), drill=DRILL).track("GND", "F.Cu", (28.5, 12), (28.5, 13)).via("GND", (28.5, 13), drill=DRILL)
    assert found(b, tmp_path / "two") == []


def test_a_capacitor_on_the_transistors_side_takes_the_current(tmp_path):
    """The input capacitor is on the bottom, behind one via in the supply and one in the ground. A second capacitor across the
    same two nets, on top and joined there, closes the loop without any via: the current is drawn from both, so the vias of the
    far one squeeze nothing. Wrong: every bulk capacitor on the other side is reported."""
    def far() -> Pcb:
        b = stage(coil="F.Cu")
        b.tracks = [t for t in b.tracks if t[0] not in ("VIN", "GND")]
        next(p for p in b.parts if p.ref == "C1").side = "B.Cu"
        b.track("VIN", "F.Cu", (21, 10), (23, 10), width=1.0).via("VIN", (23, 10), drill=DRILL).track("VIN", "B.Cu", (23, 10), (25.2, 12), width=1.0)
        b.track("GND", "F.Cu", (19, 15), (19, 17), (28.5, 17), width=1.0).via("GND", (28.5, 17), drill=DRILL).track("GND", "B.Cu", (28.5, 17), (26.8, 12), width=1.0)
        return b

    fs = found(far(), tmp_path / "far")
    assert sorted((f.nets[0], places(f)) for f in fs) == [("GND", [(28.5, 17)]), ("VIN", [(23, 10)])]
    b = far().cap("C3", (22, 12.5), "VIN", "GND", "10u", turn=90)  # pad 1 at (22, 13.3), pad 2 at (22, 11.7): turned as KiCad turns
    b.track("VIN", "F.Cu", (21, 10), (20, 13.3), (22, 13.3), width=0.5).track("GND", "F.Cu", (22, 11.7), (24, 11.7), (24, 17), width=0.5)
    assert found(b, tmp_path / "near") == []


def test_one_ground_via_at_a_small_converter_is_not_reported(tmp_path):
    """A chip with its capacitor, each ground pad with its own via by a thin track, no transistor or shunt of its own. Nothing in
    this layout says that the current is large, and most boards are built so. Wrong: one finding per converter on every board,
    which is how the first version of this check behaved on the public boards it was tried on."""
    assert found(buck(), tmp_path) == []


def test_a_board_without_a_switching_stage_has_nothing_to_find(tmp_path):
    """Vias on a supply with no transistor, inductor or converter anywhere: no switching current, so nothing to squeeze."""
    b = Pcb()
    b.cap("C1", (10, 10), "VCC", "GND").cap("C2", (30, 10), "VCC", "GND")
    b.track("VCC", "F.Cu", (9.2, 10), (9.2, 14)).via("VCC", (9.2, 14)).track("VCC", "B.Cu", (9.2, 14), (29.2, 14)).via("VCC", (29.2, 14)).track("VCC", "F.Cu", (29.2, 14), (29.2, 10))
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    assert found(b, tmp_path) == []


# ---- the same board, seen differently ---------------------------------------------------------------


@pytest.mark.parametrize("turn, mirror", [(1, False), (2, True), (3, True)])
def test_turning_the_board_changes_nothing(tmp_path, turn, mirror):
    """A board turned, mirrored and shifted is the same board: the same via, the same numbers. Wrong: a finding depends on how
    the board lies on the screen."""
    b = stage(width=2.0, vias=2)
    (f,), (g,) = found(b, tmp_path / "a"), found(b.moved(turn=turn, mirror=mirror, by=(60, 50)), tmp_path / "b")
    assert (g.metric_value, g.extra["barrel_mm2"], g.extra["track_mm2"], g.severity) == pytest.approx((f.metric_value, f.extra["barrel_mm2"], f.extra["track_mm2"], f.severity))
    c, s = [(1, 0), (0, 1), (-1, 0), (0, -1)][turn % 4]
    at = lambda p: ((-p[0] if mirror else p[0]) * c + p[1] * s + 60, -(-p[0] if mirror else p[0]) * s + p[1] * c + 50)  # noqa: E731  as boards.Pcb.moved
    flat = lambda pts: [v for p in sorted(pts) for v in p]  # noqa: E731
    assert flat(places(g)) == pytest.approx(flat(at(p) for p in places(f)), abs=1e-3)


# ---- the trial: the narrowest copper of a leg (not part of any finding) ------------------------------


@pytest.mark.parametrize("thin", [None, 0.3])
def test_the_neck_of_a_leg_is_its_narrowest_track(tmp_path, thin):
    """From the transistors to the inductor on one layer by a 1 mm track: a strip can be 1 mm wide all the way. With 2 mm of it
    drawn 0.3 mm wide, no strip wider than that gets through. Wrong: the trial would measure something else than it says."""
    b = stage(coil="F.Cu")
    if thin:
        b.tracks = [t for t in b.tracks if not (t[0] == "SW" and t[3] == (11.5, 12))]
        b.track("SW", "F.Cu", HUB, (15, 11.2), width=1.0).track("SW", "F.Cu", (15, 11.2), (13, 11.6), width=thin).track("SW", "F.Cu", (13, 11.6), (11.5, 12), width=1.0)
    path = b.save(tmp_path)
    ctx = build_context(load_board(path), load_setup(path))[0]
    leg = next(g for g in legs(ctx) if g.net == "SW" and g.parts == ("Q1", "L1"))
    assert neck(ctx, leg)["width"] == pytest.approx(thin or 1.0, abs=0.02)
    assert check_via_current(ctx) == []  # the trial is in no finding
