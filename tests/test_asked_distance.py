"""A project can ask for distances that only its custom rules know: 2 mm round a high-voltage net, say. The planner cannot read those rules;
KiCad can, and says in its error how far apart it wants the two items. Asked directly (``drc.verify`` and the plan that follows it), with
the real KiCad."""

import math

import pytest
from boards import CLOCK_ROLES, clock_board
from conftest import REAL
from shapely.geometry import LineString, Point

from emc_advisor import drc
from emc_advisor.analysis import analyse
from emc_advisor.fixes import NewVia

pytestmark = [pytest.mark.kicad, pytest.mark.skipif(not REAL, reason="kicad-cli is not installed")]

RULE = """(version 1)
(rule "hv_apart"
\t(condition "A.NetName == 'HV' && B.NetName != 'HV'")
\t(constraint clearance (min {mm}mm)))
"""


def planned(board, verdicts=None) -> list[NewVia]:
    res = analyse(board, drc=verdicts or {})[1]
    assert not res["errors"], res["errors"]
    return [NewVia(at=tuple(v["at"]), size=v["size"], drill=v["drill"], net=v["net"], layers=tuple(v["layers"])) for f in res["findings"] if f.get("preview") for v in f["preview"]["vias"]]


@pytest.mark.parametrize("mm", [1.0, 2.0])
def test_a_replacement_keeps_the_distance_kicad_asked_for(tmp_path, mm):
    """A high-voltage track runs past the place where the clock's return via would go, and a rule of the project wants ``mm`` between that
    net and all others. The first via is rejected: nothing here knew the rule. What KiCad said is enough to know it now, so the next
    plan keeps every ground via that far from the track, and KiCad passes it at once. Wrong: replacements a step away, round after
    round, until the vias are given up (uverter-microinverter: 47 of 158)."""
    first = min(planned(clock_board().save(tmp_path / "plain", roles=CLOCK_ROLES)), key=lambda v: math.dist(v.at, (20, 15)))
    dx, dy = ((first.at[0] - 20) / math.dist(first.at, (20, 15)), (first.at[1] - 15) / math.dist(first.at, (20, 15)))
    mid = (first.at[0] + .9 * dx, first.at[1] + .9 * dy)  # beyond the via as seen from the clock: 0.5 mm from its ring
    hv = [(mid[0] - 3 * dy, mid[1] + 3 * dx), (mid[0] + 3 * dy, mid[1] - 3 * dx)]
    copper = LineString(hv).buffer(0.1)
    board = clock_board().track("HV", "F.Cu", *hv).save(tmp_path / "hv", roles={**CLOCK_ROLES, "HV": "power"})
    board.with_suffix(".kicad_dru").write_text(RULE.format(mm=mm))
    far = lambda v: Point(v.at).buffer(v.size / 2).distance(copper)  # noqa: E731

    vias = planned(board)
    near = [v for v in vias if far(v) < mm]
    assert near  # else this board shows nothing
    verdicts = drc.verify(board, vias)
    assert {v.key for v in vias if not verdicts[v.key]["ok"]} == {v.key for v in near}
    again = planned(board, verdicts)
    assert len(again) >= len(vias) - 1 and not [v.at for v in again if far(v) < mm - 1e-6]
    assert all(r["ok"] for r in drc.verify(board, again).values())
