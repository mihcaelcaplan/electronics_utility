"""Which gaps are worth a place in the main list, and which are none: by what runs on the line and by what else lies at the
opening. The kinds come from the notes of the graders of the blind rounds; the boards here are made up, and every expected value
follows from their description."""

import pytest
from boards import Pcb
from test_gap_weight import FAST, SLOT, data_line, one, run, with_heights
from test_gaps_on_purpose import Board, advice, corners, gaps

from emc_advisor.analysis import analyse

WIDE = SLOT[2] - SLOT[0]


def chip(b, ref, at, pins, lib="Package_SO:SOIC-8", value="MCU"):
    """A chip at ``at`` with ``pins`` [(net, name)] in a column below it, 2 mm apart."""
    return b.part(ref, value, lib, at, [(str(i + 1), (0, 2.0 * i), (0.6, 0.6), n, f, "bidirectional") for i, (n, f) in enumerate(pins)])


# ---- what runs on the line ------------------------------------------------------------------------------


@pytest.mark.parametrize("net, pin, word", [("SPI_MOSI", "MOSI", "SPI"), ("USB_DP", "USB_DP", "12 Mbit/s"), ("I2S_LRCK", "LRCK", "word clock"), ("DATA", "", "only its name")])
def test_a_line_that_is_seldom_fast_is_a_note_that_says_what_was_assumed(tmp_path, net, pin, word):
    """The gap is real, 5 mm wide, and still told. What keeps it out of the main list is an assumption about the line, and the
    user can only object to it if it is there to read. Wrong: the list fills with lines nobody changes a board for, or a line is dropped in silence."""
    b = data_line(net)
    for p in (p for part in b.parts if part.ref in ("U1", "U2") for p in part.pads if p.net == net):
        p.pin = pin
    f = one(run(b, tmp_path), net)
    assert f["metric_value"] == pytest.approx(WIDE, abs=0.1) and f["list"] == "notes" and word in f["list_reason"]


def test_the_usb_pair_of_a_hub_may_run_at_480(tmp_path):
    """A chip with two USB ports is a hub or a card reader, and those run at 480 Mbit/s. Wrong: its lines are waved through as slow."""
    b = data_line("USB_DP")
    u2 = next(p for p in b.parts if p.ref == "U2")
    u2.pads[0].pin = "D1+"
    chip(b, "U3", (36, 5), [("PORT2_DP", "D+")])
    u2.pads.append(type(u2.pads[0])("9", (4, 0), (0.6, 0.6), "PORT2_DP", "D2+", "bidirectional"))
    f = one(run(b, tmp_path), "USB_DP")
    assert f["list"] == "main" or "12 Mbit/s" not in f["list_reason"]


@pytest.mark.parametrize("other, slow", [("STM32F072C8T6", True), ("CH340C", True), ("USB3300", False)])
def test_a_usb_pair_is_as_fast_as_its_slower_end(tmp_path, other, slow):
    """The same port of the same hub, with a processor behind it that can only do 12 Mbit/s, or with a part the tool does not know."""
    b = data_line("USB_DP")
    u1, u2 = (next(p for p in b.parts if p.ref == r) for r in ("U1", "U2"))
    u1.value, u1.pads[0].pin, u2.pads[0].pin = other, "D+", "D1+"
    chip(b, "U3", (36, 5), [("PORT2_DP", "D+")])
    u2.pads.append(type(u2.pads[0])("9", (4, 0), (0.6, 0.6), "PORT2_DP", "D2+", "bidirectional"))
    f = one(run(b, tmp_path), "USB_DP")
    assert (f["list"] == "notes" and "12 Mbit/s" in f["list_reason"]) == slow


@pytest.mark.parametrize("value, pin, slow", [("74HC595", "SRCLK", True), ("74HC165", "CLK", True), ("SN74LVC1G17", "CLK", False)])
def test_the_clock_of_a_shift_register(tmp_path, value, pin, slow):
    b = data_line("CLK_OUT")
    u2 = next(p for p in b.parts if p.ref == "U2")
    u2.value, u2.pads[0].pin = value, pin
    f = one(run(b, tmp_path), "CLK_OUT")
    assert ("shift register" in (f["list_reason"] or "")) == slow


def test_a_driver_called_y1_is_no_crystal(tmp_path):
    """The motor driver of the Y axis, with 28 pads, and its enable line. Wrong: a static line is called a clock because of a letter."""
    b = Board()
    b.part("Y1", "TMC2209", "Package_DFN_QFN:TQFN-28", (30, 15), [(str(k), (0.5 * (k % 7), 0.5 * (k // 7)), (0.3, 0.3), "ENN" if k == 0 else f"N{k}", "ENN" if k == 0 else "") for k in range(28)])
    chip(b, "U1", (10, 15), [("ENN", "IO13")])
    b.track("ENN", "F.Cu", (10, 15), (30, 15)).pour("GND", "In1.Cu", holes=[corners(SLOT)]).pour("GND", "In2.Cu")
    assert not [f for f in gaps(run(b, tmp_path), "ENN") if "clock" in " ".join(f["assumptions"])]


# ---- what else lies at the opening -----------------------------------------------------------------------


def inner_clock(hole_below=None) -> Board:
    """A clock on In1 from (10, 15) to (30, 15): 0.1 mm under the top layer, whose ground is open over ``SLOT``, and 1.2 mm over In2,
    which is ground too, open over ``hole_below``."""
    b = Board()
    for ref, x in (("U1", 10), ("U2", 30)):
        chip(b, ref, (x, 15), [("CLK", "CLK"), ("GND", "GND")])
        b.via("CLK", (x, 15)).via("GND", (x, 17))
    b.track("CLK", "In1.Cu", (10, 15), (30, 15))
    b.pour("GND", "F.Cu", holes=[corners(SLOT)]).pour("GND", "In2.Cu", holes=[corners(hole_below)] if hole_below else [])
    return with_heights(b, (0.1, 1.2, 0.1))


def test_an_inner_line_with_ground_on_its_other_side_crosses_no_gap(tmp_path):
    """Where the pour between the parts is open, the plane on the other side of the line carries the return. Wrong: the tool asks to
    fill the component side under a line that never leaves its ground."""
    assert not gaps(run(inner_clock(), tmp_path), "CLK")


def test_an_inner_line_open_on_both_sides_does(tmp_path):
    """Both openings overlap from x = 21 to 24: 3 mm with nothing on either side. Wrong: any ground somewhere below closes any gap."""
    f = one(run(inner_clock((21, 5, 28, 25)), tmp_path), "CLK")
    assert f["metric_value"] == pytest.approx(24 - 21, abs=0.1)


def test_an_opening_with_a_track_in_it_is_not_to_be_filled(tmp_path):
    """A signal track runs through the slot, across the line. Copper cannot be poured where a track lies. Wrong: "fill the void"."""
    b = data_line(FAST)
    b.track("LED", "In1.Cu", (21.5, 6), (21.5, 24))
    fix = one(run(b, tmp_path, LED="slow_digital"), FAST)["fix"]
    assert "LED" in fix and "ill the void" not in fix


def test_a_supply_track_along_the_opening_carries_the_return(tmp_path):
    """The opening is the lane of a wide +3V3 track that runs right under the line, tied to ground by the capacitors at both chips.
    Wrong: "no copper" where there is copper."""
    b = data_line(FAST)
    b.track("+3V3", "In1.Cu", (19.2, 15), (23.8, 15), width=1.0)
    f = one(run(b, tmp_path), FAST)
    assert f["list"] == "notes" and "+3V3" in f["explanation"] and "supply track" in f["list_reason"]


# ---- the plane as a whole --------------------------------------------------------------------------------


def two_layer(pour_top: bool, ground=True) -> Pcb:
    """Two layers, a clock on top, nothing on the bottom; with ``pour_top`` ground round the clock on its own layer."""
    b = Board(layers=2)
    for ref, x in (("U1", 10), ("U2", 30)):
        chip(b, ref, (x, 15), [("CLK", "CLK"), ("GND" if ground else "DC-", "GND" if ground else "")])
    b.track("CLK", "F.Cu", (10, 15), (30, 15)).track("SDIO_CLK", "F.Cu", (10, 8), (30, 8))
    return b.pour("GND" if ground else "DC-", "F.Cu", holes=[corners((9, 14.4, 31, 15.6)), corners((9, 7.4, 31, 8.6))]) if pour_top else b


def test_a_board_without_a_plane_is_told_but_not_when_ground_runs_beside(tmp_path):
    """No ground anywhere near a clock is worth a layer of copper. With ground poured 0.5 mm beside it on its own layer the loop is
    lower than any plane on the bottom could make it. Wrong: both boards get the same alarm."""
    bare = [f for f in run(two_layer(False), tmp_path, CLK="clock", SDIO_CLK="clock")["findings"] if f["key"] == "#plane"]
    beside = [f for f in run(two_layer(True), tmp_path / "p", CLK="clock", SDIO_CLK="clock")["findings"] if f["key"] == "#plane"]
    assert [f["list"] for f in bare] == ["main"] and all(f["list"] == "notes" and "own layer" in f["list_reason"] for f in beside)


def test_no_ground_net_no_advice_to_pour_it(tmp_path):
    """A power board with DC-, DC+ and a phase has no ground net. Wrong: the tool wants ground poured, which would tie a bus to nothing or take its copper."""
    b = two_layer(True, ground=False)
    res = analyse(b.save(tmp_path, roles={"DC-": "power", "CLK": "clock", "SDIO_CLK": "clock"}))[1]
    assert not res["errors"] and not [f for f in res["findings"] if f["check"] == "return_gap"]


# ---- the cable side of a transformer ---------------------------------------------------------------------


def test_nothing_is_said_about_the_cable_side_of_a_transformer(tmp_path):
    """T1 stands between the network chip and the jack. The planes end under it, 1500 V away from the cable on purpose. Wrong: the user pours ground
    under the cable's pair and the isolation is gone."""
    b = Board()
    chip(b, "U1", (6, 14), [("TD_P", "TXP"), ("TD_N", "TXN"), ("GND", "GND")])
    b.part("T1", "Pulse H1102", "Transformer:Pulse_H1102", (20, 15), [("1", (-3, -1), (0.6, 0.6), "TD_P", "TD+"), ("2", (-3, 1), (0.6, 0.6), "TD_N", "TD-"),
                                                                     ("3", (3, -1), (0.6, 0.6), "LINE_P", "TX+"), ("4", (3, 1), (0.6, 0.6), "LINE_N", "TX-")])
    b.part("J1", "RJ45", "Connector_RJ:RJ45", (35, 15), [(str(k + 1), (0, k - 1), (0.6, 0.6), n, "") for k, n in enumerate(("LINE_P", "X1", "LINE_N"))])
    b.track("LINE_P", "F.Cu", (23, 14), (35, 14)).track("LINE_N", "F.Cu", (23, 16), (35, 16)).track("TD_P", "F.Cu", (6, 14), (17, 14)).track("TD_N", "F.Cu", (6, 16), (17, 16))
    for l in ("In1.Cu", "In2.Cu"):
        b.pour("GND", l, holes=[corners((20, 0.5, 39.5, 29.5))])
    res = run(b, tmp_path, LINE_P="fast_digital", LINE_N="fast_digital", TD_P="fast_digital", TD_N="fast_digital")
    assert not gaps(res, "LINE_P") and not gaps(res, "LINE_N") and "cable side of a transformer" in str(res["coverage"]) + advice(res)


# ---- a split supply layer --------------------------------------------------------------------------------


def split_board(net="CLK", at=20.0, caps=False, solid=False) -> Board:
    """``net`` runs on the bottom from x = 8 to 32, 0.1 mm from In2, which is +3V3 left of ``at`` and +5V right of it, 0.5 mm apart.
    In1 is whole ground, 1.2 mm farther up. ``caps``: a capacitor from each supply to ground, within 2.5 mm of the crossing."""
    b = Board()
    for ref, x in (("U1", 8), ("U2", 32)):
        chip(b, ref, (x, 15), [(net, net), ("GND", "GND")])
        b.via(net, (x, 15)).via("GND", (x, 17))
    b.track(net, "B.Cu", (8, 15), (32, 15)).pour("GND", "In1.Cu")
    if solid:
        b.pour("+3V3", "In2.Cu")
    else:
        b.pour("+3V3", "In2.Cu", [(0.5, 0.5), (at - 0.25, 0.5), (at - 0.25, 29.5), (0.5, 29.5)]).pour("+5V", "In2.Cu", [(at + 0.25, 0.5), (39.5, 0.5), (39.5, 29.5), (at + 0.25, 29.5)])
    if caps:
        for ref, n, x, y, turn in (("C1", "+3V3", 19, 13.6, 0), ("C2", "+5V", 21, 16.4, 180)):
            out = 0.8 if turn else -0.8  # the supply's pad lies away from the split
            b.cap(ref, (x, y), n, "GND", turn=turn).via(n, (x + out, y)).via("GND", (x - out, y))
    return with_heights(b, (0.1, 1.2, 0.1))


def splits(res) -> list[dict]:
    return [f for f in res["findings"] if f["key"].startswith("#split:")]


def test_a_clock_laid_across_a_split_supply_layer_is_in_the_main_list(tmp_path):
    """12 mm over one supply, 12 mm over the other, nothing that joins them. The slit is 0.5 mm wide, and that is not what matters. Wrong: it ends in the
    notes because "its longest opening is 0.5 mm"."""
    (f,) = splits(run(split_board(), tmp_path, CLK="clock", **{"+5V": "power"}))
    assert f["list"] == "main" and f["nets"] == ["CLK"] and "In2.Cu" in f["title"] and "+3V3" in f["explanation"] and "+5V" in f["explanation"]


@pytest.mark.parametrize("kw, net", [(dict(caps=True), "CLK"), (dict(solid=True), "CLK"), (dict(at=30.5), "CLK"), (dict(net="SPI_MOSI"), "SPI_MOSI")], ids=["bridged", "one supply", "only its corner", "slow"])
def test_no_split_is_reported_where_none_matters(tmp_path, kw, net):
    """With a capacitor from each supply to ground at the crossing the return has its way; over one supply there is no crossing; the last 1.5 mm at a pad
    are no way of laying a bus; one line of an SPI bus is none either. Wrong: every four-layer board gets this entry."""
    assert not splits(run(split_board(**kw), tmp_path, **{"+5V": "power"}, **({} if net == "SPI_MOSI" else {"CLK": "clock"})))
