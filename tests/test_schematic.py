"""Reading sheets and finding room on them, without KiCad."""

from __future__ import annotations

import pytest
import shapely

from emc_advisor import schematic as sc
from emc_advisor import sexpr


def test_what_is_written_is_read_back():
    node = ["text", sexpr.QStr('a "b" \\ c\nd'), ["at", "1", "2", "0"], ["pts", ["xy", "0", "0"], ["xy", "1", "1"]]]
    got = sexpr.parse(sc.dump(node, 1))
    assert got == node and sc.dump(got, 1) == sc.dump(node, 1)


def test_insert_and_remove_leave_the_rest_alone():
    text = '(kicad_sch\n\t(uuid "r")\n\t(lib_symbols\n\t\t(symbol "a:A"\n\t\t\t(pin_names)\n\t\t)\n\t\t(symbol "c:C"\n\t\t\t(pin_names)\n\t\t)\n\t)\n\t(text "a ) \\" (b"\n\t\t(uuid "1")\n\t)\n\t(embedded_fonts no)\n)\n'
    node = ["text", sexpr.QStr("new"), ["uuid", sexpr.QStr("2")]]
    new, libs = sc.insert(text, sc.Block([node], {"b:B": ["symbol", sexpr.QStr("B"), ["pin_names"]], "a:A": ["symbol", "x"]}))
    assert libs == ["b:B"] and [s[1] for s in sc.children(sc.child(sexpr.parse(new), "lib_symbols"), "symbol")] == ["a:A", "b:B", "c:C"]
    assert sc.remove(new, {"2"}, libs) == (text, 1)


def test_an_incomplete_file_is_refused():
    with pytest.raises(sc.SchematicRefused):
        sc.spans("(kicad_sch (text")


@pytest.mark.parametrize("angle,mirror,want", [(0, None, (10, 6)), (90, None, (6, 10)), (180, None, (10, 14)), (270, None, (14, 10)), (0, "x", (10, 14)), (90, "y", (14, 10))])
def test_pins_turn_with_their_symbol(angle, mirror, want):
    sym = ["symbol", ["at", "10", "10", str(angle)], *([["mirror", mirror]] if mirror else [])]
    assert sc._turn(0, 4, sym) == want


def test_free_spot_keeps_clear_and_near_a_corner():
    sheet = sc.Sheet(None, b'(kicad_sch (paper "A4"))')
    taken = [shapely.box(0, 0, 297, 12), shapely.box(0, 0, 12, 210), shapely.box(0, 0, 150, 60), shapely.box(180, 170, 297, 210)]
    x, y = sc.free_spot(sheet, taken, (-5, -5, 25, 20))
    mine = shapely.box(x - 5, y - 5, x + 25, y + 20)
    assert all(mine.distance(t) >= sc.MARGIN for t in taken) and x > 200 and y < 30
    assert sc.free_spot(sheet, [shapely.box(20, 20, 280, 190)], (0, 0, 60, 60)) is None
