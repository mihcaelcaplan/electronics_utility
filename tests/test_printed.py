"""The legend beside the supply pins. A label stands wherever there is room; only two that stand at each other's pins are wrong for sure."""

import pytest
from boards import Pcb

from emc_advisor.analysis import analyse


def supply(texts) -> Pcb:
    """A supply connector with +15V at (10, 10), GND at (10, 15) and -15V at (10, 20), an amplifier on both, and ``texts`` [(words, x, y)] on the silkscreen."""
    b = Pcb().part("J1", "SUPPLY", "Connector:Screw_1x03", (10, 10), [("1", (0, 0), (2, 2), "+15V", "", "passive", 1.0), ("2", (0, 5), (2, 2), "GND", "", "passive", 1.0), ("3", (0, 10), (2, 2), "-15V", "", "passive", 1.0)])
    b.part("U1", "OPA2134", "Package_SO:SOIC-8", (25, 15), [("8", (0, 0), (.6, .6), "+15V", "V+", "power_in"), ("4", (0, 3), (.6, .6), "-15V", "V-", "power_in"), ("1", (3, 0), (.6, .6), "OUT", "OUT", "output"), ("3", (3, 3), (.6, .6), "GND", "IN+", "input")])
    b.track("+15V", "F.Cu", (10, 10), (25, 10), (25, 15)).track("-15V", "F.Cu", (10, 20), (25, 20), (25, 18)).pour("GND", "B.Cu")
    b.printed = texts
    return b


def said(b: Pcb, folder, side="F.SilkS", hide=False) -> list[dict]:
    path = b.save(folder)
    text = path.read_text().rstrip()
    assert text.endswith(")")
    more = "".join(f'\n\t(gr_text "{w}" (at {x} {y} 0) (layer "{side}") (effects (font (size 1 1) (thickness 0.15)){" (hide yes)" if hide else ""}))' for w, x, y in b.printed)
    path.write_text(text[:-1] + more + "\n)\n")
    res = analyse(path)[1]
    assert not res["errors"]
    return [f for f in res["findings"] if f["check"] == "labels"]


RIGHT, WRONG = [("+15V", 7, 10), ("-15V", 7, 20)], [("-15V", 7, 10), ("+15V", 7, 20)]


def test_two_labels_at_each_others_pins_come_first(tmp_path):
    (f,) = said(supply(WRONG), tmp_path)
    assert f["list"] == "main" and set(f["nets"]) == {"+15V", "-15V"} and f["refs"] == ["J1"]


@pytest.mark.parametrize("texts", [RIGHT, WRONG[:1], [("-15V", 7, 10), ("+15V", 30, 27)], [("15 V AMPLIFIER", 7, 10), ("+15V", 7, 20)]])
def test_one_label_in_an_odd_place_proves_nothing(tmp_path, texts):
    assert not said(supply(texts), tmp_path)


def test_what_is_not_printed_misleads_nobody(tmp_path):
    assert not said(supply(WRONG), tmp_path, side="F.Fab")
    assert not said(supply(WRONG), tmp_path, hide=True)
