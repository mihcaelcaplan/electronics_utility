"""What the reviewer draws. A drawing may not show copper that is not there, nor put new copper where something is without saying so."""

import json

import pytest
from boards import Pcb, half_bridge
from shapely.geometry import LineString, Point, Polygon, box
from test_review import look, two

from emc_advisor.drawing import Desk, extent, paint


@pytest.fixture
def desk(tmp_path):
    """J1.1 and J2.1 joined by 0.4 mm of F.Cu; a pour of B on In2.Cu, and a via of B in the way of what is put at 15,12."""
    b = two().track("A", "F.Cu", (5, 5), (25, 5), width=0.4).via("B", (15, 12)).pour("B", "In2.Cu", [(0, 15), (20, 15), (20, 30), (0, 30)])
    return Desk(look(tmp_path, b))


def solid(shapes):
    return [Polygon(s["coords"][0], s["coords"][1:]) for s in shapes if s["type"] == "polygon"]


def test_the_way_is_the_copper_that_is_there(desk):
    shapes, faults = desk.draw(["way: J1.1 J2.1"], "problem")
    assert not faults and any("20" in s["text"] for s in shapes)
    copper = desk.ex.copper("A")["F.Cu"].buffer(0.01)
    assert all(copper.covers(LineString(s["coords"])) for s in shapes if s["type"] == "line" and s["layer"] == "F.Cu")


@pytest.mark.parametrize("turn, pin2", [(0, (1, 0)), (90, (0, -1)), (180, (-1, 0)), (270, (0, 1))])
def test_a_part_is_turned_as_in_kicad(desk, turn, pin2):
    """Counter-clockwise on the screen, with y down."""
    one, two_ = solid(desk.draw([f"part: 1u 0603 30,20 {turn} F.Cu | A | B"], "fix")[0])[:2]
    d = (two_.centroid.x - one.centroid.x, two_.centroid.y - one.centroid.y)
    assert d[0] * pin2[0] + d[1] * pin2[1] > 1.4 and abs(d[0] * pin2[1]) + abs(d[1] * pin2[0]) < 0.01


def test_a_moved_part_lands_as_kicad_would_put_it(tmp_path):
    """The same board with the capacitor really at the new place and angle has its pads where the drawing has them."""
    old, new = Pcb().cap("C1", (10, 10), "A", "B"), Pcb().cap("C1", (22, 14), "A", "B", turn=90)
    d = Desk(look(tmp_path / "old", old)) if (tmp_path / "old").mkdir() is None else None
    (tmp_path / "new").mkdir()
    there = [p.poly for p in look(tmp_path / "new", new).parts["C1"].pads]
    at = d.ex.parts["C1"].angle
    drawn = solid(d.draw([f"move: C1 22,14 {at + 90 if at != 90 else 90}"], "fix")[0])[:2]
    assert all(min(g.symmetric_difference(t).area for t in there) < 0.02 * g.area for g in drawn)


@pytest.mark.parametrize("mark, what", [("via: 15,12.4 A", "a via of"), ("part: 1u 0402 15,12 0 F.Cu | A | A", "a via of"), ("via: 15,5 B", "a trace of"), ("move: J1 39.9,10", "edge"), ("trace: F.Cu 0.3 10,12 20,12", "a via of")])
def test_what_is_in_the_way_is_said(desk, mark, what):
    assert what in " ".join(desk.draw([mark], "fix")[1])


def test_free_ground_is_not_complained_about(desk):
    assert not desk.draw(["via: 30,20 A", "move: J2 25,6"], "fix")[1]


def test_new_copper_is_only_where_there_is_room(desk):
    """Half of the rectangle is taken by a pour of another net."""
    shapes, _ = desk.draw(["pour: In2.Cu,10,16,30,28 | A"], "fix")
    new = solid(shapes)
    assert new and all(g.distance(desk.ex.copper("B")["In2.Cu"]) > 0.15 for g in new) and 90 < sum(g.area for g in new) < 120
    assert "no room" in " ".join(desk.draw(["pour: In2.Cu,2,17,18,28 | A"], "fix")[1])


def test_only_copper_that_is_there_can_go(desk):
    shapes, faults = desk.draw(["clear: In2.Cu,10,10,30,20 | B", "cut: 12,5.1 F.Cu", "cut: 15,12 F.Cu"], "fix")
    assert not faults and all(desk.ex.copper("B")["In2.Cu"].buffer(0.01).covers(g) and box(10, 10, 30, 20).buffer(0.01).covers(g) for g in solid(shapes))
    assert len(desk.draw(["clear: In2.Cu,30,1,38,9 | B", "cut: 35,25 F.Cu", "cut: 12,5 B.Cu"], "fix")[1]) == 3


@pytest.mark.parametrize("mark", ["bad: Q9", "bad: J1.7", "way: J1.1 J2.2", "way: J1.1", "zone: In9.Cu,1,1,2,2", "zone: F.Cu,1,nan,2,2", "note: 5,5", "note: 5,5 | this is much more than a few words", "shape: 1", "move: J1 9,9", ""])
def test_what_cannot_be_drawn_is_refused_and_the_rest_is_drawn(desk, mark):
    shapes, faults = desk.draw([mark, "bad: J2"], "problem")
    assert len(faults) == 1 and shapes and not any(s["text"] == "J1" for s in shapes)


def test_the_picture_holds_all_marks_and_the_page_can_read_them(tmp_path):
    d = Desk(look(tmp_path, half_bridge()))
    shapes, _ = d.draw(["bad: C1", "note: 30,20 | here"], "problem")
    x0, y0, x1, y1 = extent(shapes)
    assert box(x0 - 0.01, y0 - 0.01, x1 + 0.01, y1 + 0.01).covers(Point(30, 20)) and paint(d.board, shapes, ["VIN"], 300).startswith(b"\x89PNG")
    assert {s["type"] for s in json.loads(json.dumps(shapes))} <= {"line", "polygon", "circle", "label"}


def test_the_reviewer_cannot_end_before_all_is_drawn(tmp_path):
    from emc_advisor.illustrate import tools_for

    drawn: dict = {}
    draw, done = tools_for(look(tmp_path, half_bridge()), [{"id": "r1", "nets": ["VIN"]}, {"id": "r2", "nets": ["VIN"]}], drawn)
    got = draw.call({"finding": "r1", "problem": ["bad: C1"], "fix": ["move: C1 26,11"]})
    assert [b["type"] for b in got] == ["text", "image", "text", "image"]
    with pytest.raises(ValueError, match="r2"):
        done.call({})
    with pytest.raises(ValueError):
        draw.call({"finding": "r2", "problem": ["bad: Q9"], "fix": []})
    assert set(drawn) == {"r1"}


def test_a_gap_is_the_real_one_and_names_both_sides(tmp_path):
    d = Desk(look(tmp_path, two().track("A", "F.Cu", (5, 5), (25, 5), width=0.4).track("B", "F.Cu", (10, 5.9), (20, 5.9), width=0.4)))
    shapes, faults = d.draw(["gap: A | B | 15,5"], "problem")
    assert not faults and {"0.50 mm, F.Cu", "A", "B"} <= {s["text"] for s in shapes}
    assert len(d.draw(["gap: A | B | 35,25", "gap: A | A | 15,5"], "problem")[1]) == 2


def test_other_places_do_not_widen_the_picture(desk):
    near, _ = desk.draw(["bad: J1"], "problem")
    both, faults = desk.draw(["bad: J1", "also: J2", "also: 30,25"], "problem")
    assert not faults and extent(both) == extent(near) and len(both) == len(near) + 2


@pytest.mark.parametrize("mark", ["zone: F.Cu,1,1,9,9 | this is much more than a few words", "note: 5,5 | this is much more than a few words"])
def test_no_mark_is_a_way_to_write_a_text(desk, mark):
    assert "28 characters" in desk.draw([mark], "problem")[1][0]


def test_a_new_part_is_joined_by_what_the_same_drawing_adds(desk):
    """Pin 1 lies on the trace of A; pin 2 is on nothing, until the drawing gives it a via or a trace, whichever mark comes first."""
    part = "part: 1u 0603 15,5.78 270 F.Cu | A | B"
    alone = desk.draw([part], "fix")[1]
    assert len(alone) == 1 and "pin 2" in alone[0]
    assert not desk.draw([part, "via: 15,6.9 B"], "fix")[1] and not desk.draw(["trace: F.Cu 0.3 15,6.6 15,9", part], "fix")[1]
    assert desk.draw([part, "via: 30,20 B"], "fix")[1] == alone


def test_what_the_drawing_takes_away_is_not_in_the_way(desk):
    """The trace A at y 5 and the via of B at 15,12, in any order of the marks. What stays is in the way as before."""
    part, trace = "part: 1u 0603 15,5 0 F.Cu | B | B", "trace: F.Cu 0.3 10,12 20,12"
    assert "a trace of" in str(desk.draw([part], "fix")[1]) and "a via of" in str(desk.draw([trace], "fix")[1])
    for marks in ([part, "cut: 15,5 F.Cu"], ["cut: 15,5 F.Cu", part], [trace, "cut: 15,12 F.Cu"]):
        assert "in the way" not in str(desk.draw(marks, "fix")[1])
    assert "a via of" in str(desk.draw([trace, "cut: 15,5 F.Cu"], "fix")[1])
    assert "a trace of" in str(desk.draw([part], "fix")[1])  # a cut counts for its own drawing only


def test_new_copper_has_to_fit_the_parts_where_the_drawing_puts_them(desk):
    """Pin 1 of the new part (A) is at 29.2,20 and pin 2 (B) at 30.8,20."""
    part = "part: 1u 0603 30,20 0 F.Cu | A | B"
    along = lambda y: f"trace: F.Cu 0.3 27,{y} 29.2,{y}"  # noqa: E731
    assert "in the way" not in str(desk.draw([part, along(20)], "fix")[1])  # it ends on pin 1 and carries its net
    said = str(desk.draw([part, "trace: F.Cu 0.3 27,20 29.2,20 33,20", ], "fix")[1])
    assert "pin 1 of the new 1u" in said and "pin 2 of the new 1u" in said
    assert "in the way" not in str(desk.draw([part, "trace: F.Cu 0.3 27,24 33,24"], "fix")[1])


def test_the_same_fault_elsewhere_may_be_shown_with_the_change(desk):
    shapes, faults = desk.draw(["note: 10,10 | the same at both", "also: J2"], "fix")
    assert not faults and sum(bool(s.get("also")) for s in shapes) == 1
