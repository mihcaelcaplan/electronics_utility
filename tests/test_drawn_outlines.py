"""A rule area may be drawn with an outline that crosses itself; KiCad opens such a board, so the checks must read it."""
from types import SimpleNamespace

from shapely.geometry import Polygon

from emc_advisor import under_line


def _area(points):
    return SimpleNamespace(outline=Polygon(points), keepout=True, layers=["F.Cu", "B.Cu"], bans={"copperpour"})


def test_a_rule_area_whose_outline_crosses_itself_is_still_read():
    bowtie = _area([(0, 0), (10, 10), (10, 0), (0, 10)])
    beside = _area([(4, 2), (12, 2), (12, 8), (4, 8)])  # overlaps the crossing point: a plain union fails here
    assert not bowtie.outline.is_valid
    board = SimpleNamespace(zones=[bowtie, beside], part_keepouts=[], copper_layers=["F.Cu", "B.Cu"])
    banned = under_line._no_pour_everywhere(board)
    assert banned.is_valid and banned.area > beside.outline.area  # both areas count, none is dropped
