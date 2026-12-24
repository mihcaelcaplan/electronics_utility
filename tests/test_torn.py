"""The judgement on open connections, asked directly (``drc.verify``) and not through the page as in the other files: the tool never offers
a cut that tears a connection by its own plan, so from outside this last guard cannot be seen at work."""

import json
import sys

import pytest
from boards import Pcb, copper
from conftest import REAL, drc as report
from shapely.geometry import box

from emc_advisor import drc
from emc_advisor.fixes import NewVia, ZoneEdit

pytestmark = [pytest.mark.kicad, pytest.mark.skipif(not REAL, reason="kicad-cli is not installed")]

KICAD = """#!{python}
import json, os, subprocess, sys
code = subprocess.run([{real!r}, *sys.argv[1:]]).returncode
if "drc" in sys.argv:
    out, first = sys.argv[sys.argv.index("-o") + 1], {first!r}
    got = json.load(open(out))
    if not os.path.exists(first):
        json.dump(got["unconnected_items"], open(first, "w"))
    elif {how!r} == "the same as before":
        got["unconnected_items"] = json.load(open(first))
    if {how!r} == "cut short":
        got["unconnected_items"] = (got["unconnected_items"] * 199)[:199]
    json.dump(got, open(out, "w"))
sys.exit(code)
"""


def cut(board, *xy) -> ZoneEdit:
    """The board's only pour without what lies in this box."""
    ((zone, pour),) = ((c.uid, c.shape) for c in copper(board.read_text()) if c.what == "pour")
    left = pour.difference(box(*xy))
    rings = [list(g.exterior.coords) for g in getattr(left, "geoms", [left])]
    return ZoneEdit(zone_uuid=zone, layer="F.Cu", net="VCC", outline=[], fill=rings[0], more_fills=rings[1:], removed=[list(box(*xy).intersection(pour).exterior.coords)],
                    old_area=0, new_area=0, width=0)


@pytest.mark.parametrize("what", ["hole", "square", "via"])
@pytest.mark.parametrize("overlap, ok", [(.1, True), (.02, True), (.0005, False), (-.05, False)])
def test_a_trimmed_pour_need_not_reach_the_middle_of_a_pad(tmp_path, what, overlap, ok):
    """VCC has an open end elsewhere. A trim leaves the pour on the edge of a round pad, a square one or a via: that is joined, for KiCad too. If it
    only touches by a rounding, or not at all, it is not. Wrong: every trim on an unfinished board is refused, or a hair of copper passes."""
    b = Pcb(layers=2).pour("VCC", "F.Cu", [(2, 2), (28, 2), (28, 8), (2, 8)])
    b.part("P1", "x", "t:t", (6, 5), [("1", (0, 0), (.8, .8), "VCC")]).part("P3", "x", "t:t", (6, 20), [("1", (0, 0), (.8, .8), "VCC")])
    if what == "via":
        b.via("VCC", (26, 5), size=.8, drill=.4).track("VCC", "B.Cu", (26, 5), (34, 5)).part("P2", "x", "t:t", (34, 5), [("1", (0, 0), (.8, .8), "VCC")], side="B.Cu")
    else:
        b.part("P2", "x", "t:t", (26, 5), [("1", (0, 0), (.8, .8), "VCC", "", "passive", .4 if what == "hole" else 0)])
    board = b.save(tmp_path, roles={"VCC": "power"})
    assert len(report(board)["unconnected_items"]) == 1
    (got,) = drc.verify(board, [], [], [cut(board, 25.6 + overlap, 0, 30, 10)]).values()
    assert got["ok"] == ok, got["errors"]


@pytest.mark.parametrize("how", ["as it is", "the same as before", "warnings only", "none, as the project asks", "cut short"])
def test_what_was_joined_stays_joined_whatever_kicad_lists(tmp_path, monkeypatch, how):
    """VCC is unfinished: P3 and P4 are joined neither to each other nor to the pour that joins P1 and P2. A via joins P3 and P4 while a cut
    through the pour parts P1 from P2, so there are two gaps before and after. KiCad 9.0.9 then names the very same items. The cut is
    refused, the via is not blamed for it, and a cut that parts nothing passes with it. Wrong: the user's supply is cut in two by a fix that
    was "checked"."""
    b = Pcb(layers=2).pour("VCC", "F.Cu", [(4, 6), (26, 6), (26, 10), (4, 10)])
    for ref, at, side in (("P1", (6, 8), "F.Cu"), ("P2", (24, 8), "F.Cu"), ("P3", (6, 13), "F.Cu"), ("P4", (24, 13), "B.Cu")):
        b.part(ref, "1u", "Capacitor_SMD:C_0603", at, [("1", (0, 0), (.8, .8), "VCC")], side=side)
    b.track("VCC", "F.Cu", (6, 13), (15, 13)).track("VCC", "B.Cu", (24, 13), (15, 13))
    board = b.save(tmp_path, roles={"VCC": "power"})
    if how in ("warnings only", "none, as the project asks"):
        pro = json.loads(board.with_suffix(".kicad_pro").read_text())
        pro["board"]["design_settings"]["rule_severities"]["unconnected_items"] = "warning" if how == "warnings only" else "ignore"
        board.with_suffix(".kicad_pro").write_text(json.dumps(pro))
    fake = tmp_path / "bin" / "kicad-cli"
    fake.parent.mkdir()
    fake.write_text(KICAD.format(python=sys.executable, real=REAL, first=str(tmp_path / "first"), how=how))
    fake.chmod(0o755)
    monkeypatch.setenv("KICAD_CLI", str(fake))
    drc.baseline(board)  # the first look, at the board as it is

    via, tear, trim = NewVia(at=(15, 13), size=.6, drill=.3, net="VCC", layers=("F.Cu", "B.Cu")), cut(board, 14, 5, 15, 11), cut(board, 14, 9, 15, 11)
    if how == "cut short":  # so many that a new one could go unseen: nothing is judged at all
        with pytest.raises(drc.DrcUnavailable):
            drc.verify(board, [via], [], [tear])
        return
    ok = lambda *z: {k: v["ok"] for k, v in drc.verify(board, [via], [], list(z)).items()}  # noqa: E731
    assert ok(tear) == {via.key: True, tear.key: False}
    assert ok(trim) == {via.key: True, trim.key: True}
