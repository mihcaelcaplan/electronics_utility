"""One place per bare connector, the track that cuts the ground, and nets that cross between two joined grounds."""

from __future__ import annotations

import pytest

from emc_advisor.findings import MAIN_MAX, Finding, rank
from emc_advisor.project import Setup

from .test_lists import SLOT4, of, result, rows, trace
from .test_return_path import C4, FAR, GND, SCK, make
from .test_rules import SOLID, part

# ---- one bare connector is one place --------------------------------------------------------------------------


def line(con, net, aggressor=0.8, severity=0.6, exposed="why", **extra):
    return Finding("connector", f"{con}:{net}", f"{net} leaves the board on {con} with no filter or protection part", "e", "filter parts on net", 0, "", None,
                   severity, 0.9, nets=[net], refs=[con], aggressor=aggressor, subject=net, extra={"exposed": exposed, **extra})


def leads(fs, which="main"):
    return [f for f in rank(fs) if f.list == which and not f.merged_into]


def test_ten_bare_lines_of_one_connector_take_one_place_and_are_all_inside():
    names = [f"{b}_{p}" for b in ("TX0", "TX1", "RX0", "RX1", "USB") for p in "PN"]
    f, = leads([line("J9", n) for n in names])
    assert sorted(m["name"] for m in f.group["members"]) == sorted(names)
    assert f.group["title"].startswith("10 lines leave the board on J9") and "and 6 more" in f.group["title"]


def test_two_connectors_and_two_kinds_of_line_stay_apart():
    usb, spk = [line("J1", n) for n in ("D+", "D-")], [line("J1", n, aggressor=1.0) for n in ("OUT_A", "OUT_B")]
    assert len(leads(usb + spk)) == 2 and len(leads([line("J1", "D+"), line("J2", "TX")])) == 2
    # the role, where the check names it, counts for more than how the line was weighed
    assert len(leads([line("J1", "D+", role="fast_digital"), line("J1", "MIC", role="analog")])) == 2


def test_the_place_of_a_connector_keeps_its_id_when_lines_go():
    all_, one = leads([line("J9", n) for n in ("A_P", "A_N", "CK")]), leads([line("J9", "CK")])
    assert all_[0].group["id"] == one[0].group["id"]


def test_a_filter_that_is_far_away_is_another_fault_than_none():
    far = Finding("connector", "J1:TX", "t", "e", "connector to filter distance", 30.0, "mm", 15.0, 0.6, 0.9, nets=["TX"], refs=["J1", "L1"], subject="TX")
    assert {f.key for f in rank([line("J1", "D+"), line("J1", "CK"), far]) if not f.merged_into} >= {"J1:TX"}


# ---- a track that cuts the ground -----------------------------------------------------------------------------------

CUT = {"In1.Cu": [("GND", [(1, 1, 59, 19.7), (1, 20.3, 59, 39), (1, 19.7, 10, 20.3), (50, 19.7, 59, 20.3)])], "In2.Cu": [GND]}  # around a track at y = 20
WIDE = {"In1.Cu": [("GND", [(1, 1, 59, 18.2), (1, 21.8, 59, 39), (1, 18.2, 10, 21.8), (50, 18.2, 59, 21.8)])], "In2.Cu": [GND]}  # 3.6 mm


def down(net, x, a=5, b=35, layer="F.Cu"):
    return ("seg", layer, net, (x, a), (x, b))


def slots_of(r):
    return [f for f in r["findings"] if f["key"].startswith("#slot:")]


CUTTER = trace("/SENSE", 20, 10.3, 49.7, "In1.Cu")


def test_the_track_is_named_with_its_length_and_the_nets_that_cross(tmp_path):
    r = result(make(tmp_path, C4, WIDE, [CUTTER, down(SCK, 30), down("I2S_BCLK", 25), FAR]))
    f, = slots_of(r)
    assert f["list"] == "main" and f["title"].startswith("SENSE cuts a 39 mm slot in the ground on In1.Cu") and "SPI_SCK" in f["title"] and "I2S_BCLK" in f["title"]
    assert f["metric_value"] == pytest.approx(39.4, abs=0.6) and f["extra"]["serious"] == ["clock"]
    ends = {c["net"]: c["to_end_mm"] for c in f["extra"]["slot"]["crossing"]}
    assert ends[SCK] == pytest.approx(19.7, abs=0.6) and "Route SENSE on F.Cu or B.Cu" in f["fix"] and "not on In2.Cu" in f["fix"]
    # it stands in for the gaps it explains: one place, nothing lost
    gaps = [g for g in of(r, "return_gap") if g["key"] in (SCK, "I2S_BCLK")]
    assert len(rows(r)) == 1 and len(gaps) == 2 and all(g["merged_into"] == f["id"] for g in gaps)


@pytest.mark.parametrize("items, name", [
    ([CUTTER, down(SCK, 11.5)], "it passes the end of the slot"),
    ([CUTTER, down(SCK, 30, 5, 18)], "it does not cross"),
    ([trace("GND", 20, 10.3, 49.7, "In1.Cu"), down(SCK, 30)], "a ground track cuts nothing"),
    ([down(SCK, 30)], "no track in the slot"),
    ([CUTTER, down("/SENSE", 30)], "its own net")])
def test_no_slot_is_reported_when(tmp_path, items, name):
    assert not slots_of(result(make(tmp_path, C4, CUT, [*items, FAR]))), name


def test_a_slot_adds_no_entry_where_no_gap_had_one(tmp_path):
    r = result(make(tmp_path, C4, CUT, [CUTTER, down(SCK, 30), FAR]))
    f, = slots_of(r)
    assert not rows(r) and f["list"] == "notes" and f["extra"]["serious"] == ["clock"] and "under 3 mm" in f["list_reason"]
    assert [g["merged_into"] for g in of(r, "return_gap") if g["key"] == SCK] == [f["id"]]


def test_a_slot_that_only_slow_data_crosses_is_a_note(tmp_path):
    r = result(make(tmp_path, C4, WIDE, [CUTTER, down("/DATA9", 30), FAR]), Setup(roles={"/DATA9": "fast_digital"}))
    f, = slots_of(r)
    assert f["list"] == "notes" and not f["extra"]["serious"]
    gap, = [g for g in of(r, "return_gap") if g["key"] == "/DATA9"]
    assert gap["list"] == "main" and not gap["merged_into"]  # the note does not take the gap out of the main list


def test_one_slot_per_board_the_worse_one(tmp_path):
    two = {"In1.Cu": [("GND", [(1, 1, 59, 9.7), (1, 10.3, 59, 24.7), (1, 25.3, 59, 39), (1, 9.7, 10, 10.3), (25, 9.7, 59, 10.3), (1, 24.7, 10, 25.3), (50, 24.7, 59, 25.3)])],
           "In2.Cu": [GND]}
    r = result(make(tmp_path, C4, two, [trace("/A1", 10, 10.3, 24.7, "In1.Cu"), trace("/B2", 25, 10.3, 49.7, "In1.Cu"), down(SCK, 18, 5, 35), FAR]))
    f, = slots_of(r)
    assert f["extra"]["slot"]["net"] == "/B2"


def test_another_opening_of_the_same_net_keeps_its_own_place(tmp_path):
    # 4 mm wide opening at y = 28 to 32, beside the slot at y = 20
    more = {"In1.Cu": [("GND", [(1, 1, 59, 19.7), (1, 20.3, 59, 28), (1, 32, 59, 39), (1, 19.7, 10, 20.3), (50, 19.7, 59, 20.3), (1, 28, 10, 32), (50, 28, 59, 32)])], "In2.Cu": [GND]}
    r = result(make(tmp_path, C4, more, [CUTTER, down(SCK, 30), FAR]))
    gap = next(g for g in of(r, "return_gap") if g["key"] == SCK)
    assert SCK not in slots_of(r)[0]["extra"]["covers"] and gap["list"] == "main" and not gap["merged_into"]


def test_nets_over_one_opening_take_one_place_and_nets_far_apart_in_it_do_not(tmp_path):
    names = ["SPI_SCK", "I2S_BCLK", "SD_CLK"]  # three nets of nothing in common but the hole; the last is 24 mm away
    r = result(make(tmp_path, C4, SLOT4, [*(trace(n, y) for n, y in zip(names, (5, 9, 33))), FAR]))
    first, far = sorted(rows(r), key=lambda f: -len(f["group"]["members"]))
    assert {m["name"] for m in first["group"]["members"]} == {"SPI_SCK", "I2S_BCLK"} and far["nets"][0] == "SD_CLK"
    assert "also" in first["group"]["title"] and len(of(r, "return_gap")) == 3


def test_a_slot_names_every_track_that_cuts_where_the_nets_cross(tmp_path):
    r = result(make(tmp_path, C4, WIDE, [CUTTER, trace("/AUX", 20.05, 20, 40, "In1.Cu"), trace("/ELSEWHERE", 20.05, 11, 15, "In1.Cu"), down(SCK, 30), FAR]))
    f, = slots_of(r)
    assert f["extra"]["slot"]["cutters"] == ["/SENSE", "/AUX"] and f["title"].startswith("SENSE and AUX cut a 39 mm slot")
    assert "Move all of them" in f["fix"] and "ELSEWHERE" in f["explanation"]


# ---- two grounds joined by one part ------------------------------------------------------------------------------------

SPLIT = {"In1.Cu": [("GND", [(1, 1, 30, 39)]), ("GNDA", [(30.6, 1, 59, 39)])]}


def test_a_net_that_crosses_two_grounds_names_the_joint_and_its_distance(tmp_path):
    tie = part("R9", (30, 35), (-0.5, 0, "GND"), (0.5, 0, "GNDA"), value="0R", lib="x:R_0402")
    r = result(make(tmp_path, C4, SPLIT, [trace(SCK, 20), tie, FAR, ("via", "GNDA", (57, 3))]))
    f, = [f for f in of(r, "return_gap") if f["key"] == SCK]
    assert f["extra"]["joint"]["ref"] == "R9" and f["extra"]["joint"]["mm"] == pytest.approx(15, abs=0.5)
    assert "joined 15 mm away, at R9" in f["title"] and "only at R9 (a 0R resistor)" in f["explanation"] and "past R9" in f["fix"] and len(rows(r)) == 1


def test_without_a_joint_none_is_named_and_a_supply_is_no_ground(tmp_path):
    r = result(make(tmp_path, C4, SPLIT, [trace(SCK, 20), FAR, ("via", "GNDA", (57, 3))]))
    f, = [f for f in of(r, "return_gap") if f["key"] == SCK]
    assert f["extra"]["joint"] is None and "joined" not in f["title"]
    supply = {"In1.Cu": [("GND", [(1, 1, 28, 39)]), ("+3V3", [(32, 1, 59, 39)])]}
    f, = [f for f in of(result(make(tmp_path, C4, supply, [trace(SCK, 20), FAR], name="s")), "return_gap") if f["key"] == SCK]
    assert "joint" not in f["extra"]


def test_grounds_that_may_be_isolated_are_asked_about_first(tmp_path):
    opto = part("U2", (30, 10), (-3, 0, "/A", "ANODE"), (-3, 1, "GND", "CATHODE"), (3, 0, "/C", "COLLECTOR"), (3, 1, "GNDA", "EMITTER"), value="PC817")
    chip = part("U3", (50, 30), (0, 0, "+5V_A", "VDD", "power_in"), (0, 1, "GNDA", "GND", "power_in"), (0, 2, "/C", "IN"))
    main = part("U1", (10, 30), (0, 0, "+3V3", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (0, 2, "/A", "OUT"))
    r = result(make(tmp_path, C4, SPLIT, [trace(SCK, 20), opto, chip, main, FAR, ("via", "GNDA", (57, 3))]))
    f, = [f for f in of(r, "return_gap") if f["key"] == SCK]
    assert f["extra"]["ask"] == "isolation" and "may be isolated on purpose" in f["explanation"] and "past" not in f["fix"]


def test_a_slot_takes_a_place_only_from_a_gap_it_explains():
    def gap(net, severity):
        return Finding("return_gap", net, f"{net} crosses a gap", "e", "opening", 9.0, "mm", 3.0, severity, 0.9, nets=[net], aggressor=1.0, subject=net,
                       extra={"longest_mm": 9.0, "line": "clock"})
    big, low = [gap(f"CLK{i}", 1.0) for i in range(MAIN_MAX)], gap("LOW", 0.1)

    def cut(net):
        return Finding("return_gap", "#slot:In1.Cu:VBUS", "VBUS cuts a 60 mm slot", "e", "slot length", 60.0, "mm", 10.0, 1.0, 0.9, nets=["VBUS", net], aggressor=1.0,
                       subject="VBUS", extra={"slot": {"net": "VBUS"}, "serious": ["clock"], "covers": [net], "replaces": [net]})
    before = {f.id for f in leads([*big, low])}
    assert len(before) == MAIN_MAX and {f.id for f in leads([*big, low, cut("LOW")])} == before  # LOW had no place to give
    c = cut("CLK0")
    after = {f.id for f in leads([*big, low, c])}
    assert after == before - {big[0].id} | {c.id}


def test_the_main_list_never_grows_beyond_its_limit_with_slots_and_connectors():
    many = [line(f"J{i}", "D+") for i in range(9)]
    assert len(leads(many)) == MAIN_MAX


def test_a_far_capacitor_of_a_quiet_part_is_a_note_with_the_reason():
    def far(ref, **extra):
        return Finding("edge_decap", f"decap:{ref}:VCC", f"Nearest decoupling cap for {ref}.VCC is 58 mm away", "e", "distance", 58.0, "mm", 5.0, 1.0, 0.9,
                       nets=["VCC"], refs=[ref], subject=ref, extra=extra)
    loud, quiet = far("U1"), far("U5", quiet="a small EEPROM")
    rank([loud, quiet])
    assert (loud.list, quiet.list, quiet.list_reason) == ("main", "notes", "a small EEPROM")


def test_solid_ground_gives_no_slot(tmp_path):
    assert not slots_of(result(make(tmp_path, C4, SOLID, [down(SCK, 30), FAR])))


def test_the_fix_never_sends_a_track_into_a_whole_plane_but_offers_a_poured_signal_layer(tmp_path):
    poured = {**WIDE, "B.Cu": [GND]}  # B.Cu is poured and carries most of the tracks
    busy = [trace(f"/N{i}", 5 + i, layer="B.Cu") for i in range(6)]
    f, = slots_of(result(make(tmp_path, C4, poured, [CUTTER, down(SCK, 30), *busy, FAR])))
    offered, kept = f["fix"].split("so that")[0], f["fix"].split("not on ")[1].split(":")[0]
    assert "B.Cu" in offered and "In2.Cu" not in offered and kept == "In2.Cu"


def test_an_inner_plane_that_is_whole_under_the_run_is_kept_out_however_busy_it_is_elsewhere(tmp_path):
    cu = {**WIDE, "In2.Cu": [GND]}
    busy = [trace(f"/N{i}", 32 + i, layer="In2.Cu") for i in range(4)]  # well away from the slot at y = 20
    f, = slots_of(result(make(tmp_path, C4, cu, [CUTTER, down(SCK, 30, 5, 30), *busy, FAR])))
    assert "not on In2.Cu" in f["fix"]
