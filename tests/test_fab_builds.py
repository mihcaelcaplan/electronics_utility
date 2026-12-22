"""The 2, 6 and 8 layer builds, and blind, buried and laser vias: what each adds to the 4-layer build."""

from __future__ import annotations

import re

import pytest

from emc_advisor import fab_rules as fr

from .test_fab_rules import board, cli, pad, pour, seg, u, via

IDS = {2: "jlcpcb-2l-1oz", 4: "jlcpcb-4l-1oz", 6: "jlcpcb-6l-1oz", 8: "jlcpcb-8l-1oz"}


def layered(n: int, extra: str = "") -> str:
    """The small test board with ``n`` copper layers."""
    inner = " ".join(f'({2 * k + 2} "In{k}.Cu" signal)' for k in range(1, n - 1))
    text = re.sub(r'\(4 "In1.Cu" signal\) \(6 "In2.Cu" signal\)', inner, board(extra))
    return text if n > 2 else text.replace('"In1.Cu"', '"B.Cu"')


def hdi(n, x, y, mark, drill, a, b, size=0.3):
    return f'  (via {mark} (at {x} {y}) (size {size}) (drill {drill}) (layers "{a}" "{b}") (net 1) (uuid "{u(n)}"))\n'


def broken(text: str, build: str) -> set[str]:
    r = fr.check(text, build)
    return {v["fab"]["limit"] for v in r["violations"] if v["fab"]["kind"] == "hard"}


def test_builds_per_layer_count():
    assert [b["id"] for b in fr.list_builds(4)] == [IDS[4]] and [b["id"] for b in fr.list_builds(2)] == [IDS[2]]
    for n in (6, 8):  # the default inner copper first: the page suggests the first one
        assert [b["id"] for b in fr.list_builds(n)] == [IDS[n], IDS[n] + "-inner-2oz"]


def test_every_limit_names_its_row_and_date():
    for b in fr._builds().values():
        assert all(x.row and x.source.startswith("https://jlcpcb.com/") and re.fullmatch(r"\d{4}-\d\d-\d\d", x.read_on) for x in b.limits)
        assert all(x["title"] and x["why"] for x in [*b.not_checked, *b.unknown])


def test_values_that_differ_by_layer_count():
    get = lambda b: {x.id: x.value for x in fr.get_build(b).limits}  # noqa: E731
    two, four, six, thick = get(IDS[2]), get(IDS[4]), get(IDS[6]), get(IDS[6] + "-inner-2oz")
    assert (two["track_width"], two["spacing"], two["pth_ring"], two["pth_ring_recommended"], two["plated_slot"]) == (0.1, 0.1, 0.18, 0.25, 0.5)
    assert not {"via_hole_inner", "pth_inner", "buried_hole_min"} & set(two)
    assert six == four == get(IDS[8])  # the page gives one set for all multilayer boards
    assert {k: v for k, v in thick.items() if k not in six} == {"track_width_inner": 0.15, "spacing_inner": 0.15, "pth_ring_2oz": 0.254}
    titles = lambda b: {x["title"] for x in fr.get_build(b).not_checked}  # noqa: E731
    assert "2 oz inner copper" in titles(IDS[6]) and "2 oz inner copper" not in titles(IDS[6] + "-inner-2oz") and "Surface finish" in titles(IDS[8])


@cli
@pytest.mark.parametrize("build", [b for b in ["jlcpcb-2l-1oz", "jlcpcb-6l-1oz", "jlcpcb-6l-1oz-inner-2oz", "jlcpcb-8l-1oz", "jlcpcb-8l-1oz-inner-2oz"]])
def test_every_rule_fires_and_a_clean_board_passes(build):
    """``check`` refuses unless KiCad flags the test copper of every single rule."""
    n = fr.get_build(build).layers
    r = fr.check(layered(n), build)
    assert r["notes_ran"] and not [v for v in r["violations"] if v["fab"]["kind"] == "hard"]
    with pytest.raises(fr.FabCheckUnavailable, match="copper layers"):
        fr.check(layered(10 - n if n != 2 else 4), build)


@cli
def test_two_layers():
    text = layered(2, seg(20, 5, 20, 9, 20, w=0.095) + pad(30, 20, 22, size=1.33, drill=1.0))
    assert broken(text, IDS[2]) == {"track_width", "pth_ring"}
    slot = pad(40, 30, 22, size=2.0).replace("(drill 1.0)", "(drill oval 0.4 1.2)")
    hole = pad(50, 10, 25, kind="np_thru_hole", size=0.4, drill=0.4)
    assert broken(layered(2, slot), IDS[2]) == {"plated_slot"} and broken(layered(2, hole), IDS[2]) == {"npth_hole"}  # both limits are 0.5 mm


@cli
def test_two_ounce_inner_layers():
    fine, thick = IDS[6], IDS[6] + "-inner-2oz"
    thin = seg(20, 5, 20, 9, 20, w=0.12, layer="In2.Cu")
    close = seg(21, 5, 22, 9, 22, layer="In3.Cu") + seg(22, 5, 22.32, 9, 22.32, net=2, layer="In3.Cu")
    pours = pour(23, 1, 12, 20, 16, 24, "In4.Cu") + pour(24, 2, 16.12, 20, 20, 24, "In4.Cu")
    for extra, limit in ((thin, "track_width_inner"), (close, "spacing_inner"), (pours, "spacing_inner")):
        assert broken(layered(6, extra), fine) == set() and broken(layered(6, extra), thick) == {limit}
        assert broken(layered(6, re.sub(r'"In[234]\.Cu"', '"F.Cu"', extra)), thick) == set()  # the outer layers stay 1 oz


@cli
def test_blind_and_buried_vias_never_pass():
    good = hdi(20, 10, 20, "micro", 0.1, "F.Cu", "In1.Cu") + hdi(21, 14, 20, "blind", 0.2, "In1.Cu", "In4.Cu", 0.45)
    r = fr.check(layered(6, good), IDS[6])
    assert not [v for v in r["violations"] if v["fab"]["kind"] == "hard"]  # a 0.1 mm laser hole is not held to the 0.15 mm of a through via
    left = [x for x in r["incomplete"] if x["title"] == "Blind, buried and laser vias"]
    assert left and "hole size" in left[0]["why"] and left[0] in r["not_checked"]
    bad = hdi(20, 10, 20, "micro", 0.2, "F.Cu", "In1.Cu") + hdi(21, 14, 20, "blind", 0.1, "In1.Cu", "In4.Cu") + hdi(22, 18, 20, "blind", 0.05, "In4.Cu", "B.Cu")
    assert broken(layered(6, bad), IDS[6]) == {"blind_hole_max", "buried_hole_min", "blind_hole_min"}


@cli
def test_a_board_with_blind_vias_does_not_meet_the_limits(tmp_path):
    p = tmp_path / "t.kicad_pcb"
    # marked blind but drawn through the whole board: nothing can be said about it
    for extra, meets in (("", True), (hdi(20, 10, 20, "blind", 0.00001, "F.Cu", "B.Cu"), None), (hdi(20, 10, 20, "micro", 0.1, "F.Cu", "In1.Cu"), None), (via(20, 10, 20, 0.24, 0.12), False)):
        p.write_text(layered(6, extra))
        assert fr.board_summary(p, IDS[6])["meets"] is meets
