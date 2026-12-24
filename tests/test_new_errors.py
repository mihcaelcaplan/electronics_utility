"""Which of KiCad's errors after a write are new? Asked of the comparison itself (``drc.new_since``) with reports as KiCad words them, and of
``drc.verify`` with the real KiCad. An error is a fact about the board: if the board has three where it had one, two came with the write,
whatever they are called."""

import pytest
from boards import Pcb
from conftest import REAL, drc as report

from emc_advisor import drc
from emc_advisor.fixes import NewVia

TEXT, TRACK, OTHER, VIA = "f4c3ba55", "d758c4ac", "0a1b2c3d", "emc-new-via"


def bridge(*ids) -> dict:
    """KiCad's error for a mask opening over copper of two nets, naming these items."""
    return {"type": "solder_mask_bridge", "severity": "error", "description": "Rear solder mask aperture bridges items with different nets",
            "items": [{"uuid": u, "description": f"item {u}", "pos": {"x": 1.0 * k, "y": 2.0}} for k, u in enumerate(ids)]}


def clearance(actual: float, *ids) -> dict:
    return {**bridge(*ids), "type": "clearance", "description": f"Clearance violation (netclass 'Default' clearance 0.2000 mm; actual {actual:.4f} mm)"}


def test_an_error_that_names_what_was_just_written_is_new():
    """The via did not exist before the write, so no error about it did. That the opening it lies under was in an error before, or even that
    a report from before holds an error with these very ids (a via written, undone and written again gets the same id), changes nothing.
    Wrong: a new fault passes because its neighbour was already faulty."""
    old, new = bridge(TEXT, TRACK), bridge(TEXT, VIA)
    assert drc.new_since([old, new], [old], {VIA}) == [new]
    assert drc.new_since([old, new], [old, bridge(TEXT, VIA)], {VIA}) == [new]
    assert drc.new_since([new], [bridge(TEXT, VIA)], set()) == []  # nothing of it was written now: the board had this error


@pytest.mark.parametrize("before, after, new", [(1, 3, 2), (1, 1, 0), (2, 1, 0), (0, 1, 1), (3, 5, 2)])
def test_more_errors_of_a_kind_at_the_same_items_are_new_ones(before, after, new):
    """KiCad reports copper put under a mask opening with the opening and a track that lay there before, once per piece of copper: the
    report after the write repeats an error it had, word for word. As many of them as before are the old ones; the rest came with the
    write. Wrong: two vias under a text pass as "nothing new" (hkust-g473-mcb-ext)."""
    other = bridge(TEXT, OTHER)
    got = drc.new_since([other] + [bridge(TEXT, TRACK) for _ in range(after)], [bridge(TEXT, TRACK) for _ in range(before)] + [other], {VIA})
    assert len(got) == new and other not in got


def test_an_old_error_answers_only_for_one_no_worse_than_itself():
    """Two tracks are 0.15 mm apart where 0.2 is asked. The same error at 0.15 or 0.18 is that old one; at 0.10 the board got worse, which
    is new. KiCad also makes up ids for items that have none, anew each run: then what lies where says that it is the same."""
    was = clearance(0.15, "a", "b")
    assert drc.new_since([clearance(0.15, "a", "b")], [was]) == [] and drc.new_since([clearance(0.18, "a", "b")], [was]) == []
    assert len(drc.new_since([clearance(0.10, "a", "b")], [was])) == 1
    renamed = clearance(0.15, "x", "y")
    for mine, theirs in zip(renamed["items"], was["items"]):
        mine["description"] = theirs["description"]
    assert drc.new_since([renamed], [was]) == []
    assert len(drc.new_since([renamed, clearance(0.15, "a", "b")], [was])) == 1  # but one old error is not two


@pytest.mark.kicad
@pytest.mark.skipif(not REAL, reason="kicad-cli is not installed")
def test_a_via_under_a_mask_opening_is_rejected_though_kicad_never_names_it(tmp_path):
    """A shape in the back's mask already bares tracks of two nets: one error on the board as it is. A ground via under it is a third net's
    copper in the same opening and KiCad then has more such errors, none naming the via. That via is rejected, and one that stands in the
    open elsewhere is not blamed for it. Wrong: either the fault passes, or a harmless via nearby is thrown out for it."""
    b = Pcb(layers=2).opening("B.Mask", [(8, 8), (22, 8), (22, 14), (8, 14)])
    b.track("A", "B.Cu", (5, 10), (15, 10)).track("B", "B.Cu", (5, 12), (15, 12)).track("GND", "F.Cu", (19, 11), (19, 20), (30, 20))
    board = b.save(tmp_path, roles={"GND": "ground"})
    had = [v for v in report(board)["violations"] if v["type"] == "solder_mask_bridge"]
    assert len(had) == 1
    under, clear = (NewVia(at=at, size=.6, drill=.3, net="GND", layers=("F.Cu", "B.Cu")) for at in ((19.0, 11.0), (25.0, 20.0)))  # both on the ground track
    written = drc.insert_vias(board.read_text(), [under, clear], "test")[0]
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / board.name).write_text(written)
    now = [v for v in report(tmp_path / "w" / board.name)["violations"] if v["type"] == "solder_mask_bridge"]
    assert len(now) > len(had) and not any(i["uuid"] in (under.uuid, clear.uuid) for v in now for i in v["items"])  # what this test is about
    got = drc.verify(board, [under, clear])
    assert (got[under.key]["ok"], got[clear.key]["ok"]) == (False, True), got
    assert all(e.startswith("solder_mask_bridge") for e in got[under.key]["errors"])
