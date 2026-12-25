"""A line drawn on a copper layer has no net, but on the finished board it is copper."""

import pytest
from boards import CLOCK_ROLES, clock_board

from emc_advisor.analysis import analyse


def _with_line(tmp_path, a, b, layer="F.Cu"):
    b_ = clock_board()
    b_.track("OTHER", "F.Cu", (12, 12), (18, 12))
    path = b_.save(tmp_path, roles=CLOCK_ROLES)
    text = path.read_text().rstrip()
    line = f'\t(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.2) (type default)) (layer "{layer}") (uuid "11111111-2222-3333-4444-555555555555"))\n'
    path.write_text(text[:-1] + line + ")\n")
    return [f for f in analyse(path)[1]["findings"] if f["check"] == "spacing" and f["extra"].get("drawn")]


def test_a_drawn_line_across_two_nets_is_a_short(tmp_path):
    """Drawn as a help for a pour, on the wrong layer. Wrong: no word about it, and two nets are joined."""
    got = _with_line(tmp_path, (15, 10), (15, 17))
    assert len(got) == 1 and {"CLK", "OTHER"} <= set(got[0]["nets"])


@pytest.mark.parametrize("a, b, layer", [((15, 13), (15, 14), "F.Cu"), ((15, 10), (15, 13), "F.Cu"), ((15, 10), (15, 17), "Dwgs.User")])
def test_a_line_that_joins_nothing_is_none(tmp_path, a, b, layer):
    assert not _with_line(tmp_path, a, b, layer)
