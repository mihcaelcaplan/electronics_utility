"""The main list and the notes, one place per fault, and the wrong findings that took places in the second
round of the board reviews. All but the opposite cases failed on the version those reviews graded."""

from __future__ import annotations

import pytest

from emc_advisor.analysis import analyse
from emc_advisor.board import Footprint, not_fitted
from emc_advisor.findings import Finding, fault_key, rank
from emc_advisor.project import Setup

from .test_return_path import C4, FAR, FULL, GND, P3, SCK, change, make
from .test_roles_inference import MCU, roles_of
from .test_rules import SOLID, buck, cap, coil, part

SLOT4 = {"In1.Cu": [("GND", [(1, 1, 28, 39), (32, 1, 59, 39)])], "In2.Cu": [GND]}  # 4 mm


def result(path, setup=None) -> dict:
    _, r = analyse(path, setup)
    assert not r["errors"], r["errors"]
    return r


def rows(r, which="main") -> list[dict]:
    """What the page shows in a list: one row per fault."""
    return [f for f in r["findings"] if f["list"] == which and not f["merged_into"]]


def of(r, check) -> list[dict]:
    return [f for f in r["findings"] if f["check"] == check]


def trace(net, y, a=10, b=50, layer="F.Cu"):
    return ("seg", layer, net, (a, y), (b, y))


def strips(width, openings, pitch=4.0, start=12.0):
    """A ground plane with ``openings`` slots of ``width`` mm across the board."""
    edges = [1.0] + [x for i in range(openings) for x in (start + i * pitch, start + i * pitch + width)] + [59.0]
    return ("GND", [(edges[i], 1, edges[i + 1], 39) for i in range(0, len(edges), 2)])


# ---- 1. two lists, never filled up ------------------------------------------------------------------


def test_a_board_with_only_minor_types_has_an_empty_main_list_and_all_its_notes(tmp_path):
    r = result(make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [P3, ], "B.Cu": [GND]}, [*change("F.Cu", "In2.Cu"), FAR]))
    assert {f["check"] for f in r["findings"]} >= {"stitching", "return_via"}
    assert not rows(r) and all(f["folded"] and f["list_reason"] for f in r["findings"])
    lists = r["lists"]
    assert lists["main"] == [] and lists["notes"]["count"] == len(rows(r, "notes")) == sum(t["count"] for t in lists["notes"]["by_type"])
    assert lists["empty"]["text"] == "Nothing worth changing found by these checks"
    assert lists["empty"]["not_checked"] == lists["not_checked"] and "not an approval" in lists["empty"]["caveat"]


def test_the_main_list_stops_at_five_and_says_why_the_sixth_is_a_note(tmp_path):
    names = ["SPI_SCK", "SPI_MOSI", "SPI_MISO", "I2S_BCLK", "I2S_MCLK", "QSPI_CLK", "SD_CLK"]
    own = {"In1.Cu": [("GND", [*SLOT4["In1.Cu"][0][1], *((27, 6.5 + 4 * i, 33, 7.5 + 4 * i) for i in range(7))])], "In2.Cu": [GND]}  # one opening for each net
    r = result(make(tmp_path, C4, own, [*(trace(n, 5 + 4 * i) for i, n in enumerate(names)), FAR]))
    assert len(rows(r)) == 5 and r["lists"]["empty"] is None
    over = [f for f in rows(r, "notes") if f["check"] == "return_gap"]
    assert len(over) == 2 and all("5 others rank higher" in f["list_reason"] for f in over)
    assert [f["id"] for f in r["findings"][:5]] == r["lists"]["main"]


def test_a_waived_finding_is_no_note_and_holds_no_place(tmp_path):
    path = make(tmp_path, C4, SLOT4, [trace(SCK, 20), FAR])
    f, = rows(result(path))
    r = result(path, Setup(waivers={f["id"]: {"reason": "x"}}))
    assert not rows(r) and f["id"] not in [i for t in r["lists"]["notes"]["by_type"] for i in t["ids"]] and r["lists"]["empty"]["waived"] == 1


def class_d(x, coil_too=True):
    amp = part("U1", (10, 20), (0, 0, "PVDD", "PVDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "OUTA", "OUT_A"), (2, 1, "BSTA", "BST_A"))
    return [amp, cap("C1", (9, 21), "PVDD", "GND"), cap("C2", (13, 21), "BSTA", "OUTA"), *([coil("L1", (x + 1.5, 20), "OUTA", "SPK")] if coil_too else [])]


def test_switch_copper_counts_when_the_inductor_is_far_away_not_by_its_area(tmp_path):
    pour = lambda x: {"In1.Cu": [GND], "F.Cu": [("OUTA", [(11.8, 17, x, 22)])]}  # noqa: E731
    far = result(make(tmp_path, C4, pour(47), class_d(47)))
    f, = [f for f in rows(far) if f["check"] == "switch_node"]
    assert "inductor 34 mm away" in f["title"] and f["fix"].startswith("Move the inductor")
    phase = result(make(tmp_path, C4, pour(36), class_d(36, coil_too=False), name="p"))
    f, = of(phase, "switch_node")
    assert f["metric_value"] > 100 and f["list"] == "notes"


def test_a_clamp_far_from_its_via_is_worth_a_place_a_nearer_one_is_a_note(tmp_path):
    clamp = part("D1", (20, 20), (0, 0, "GND", "A"), (2, 0, "/IN", "K"), value="SMBJ5.0A")
    at = lambda x, n: result(make(tmp_path, C4, SOLID, [clamp, ("via", "GND", (20 - x, 20))], name=n))  # noqa: E731
    assert [f["list"] for f in of(at(7, "a"), "io_ground")] == ["main"]
    assert [f["list"] for f in of(at(4, "b"), "io_ground")] == ["notes"]


# ---- 2. supply faults first ---------------------------------------------------------------------------


def test_a_missing_input_capacitor_ranks_above_a_long_gap(tmp_path):
    slow = Setup(roles={"DATA9": "fast_digital"})
    r = result(make(tmp_path, C4, {"In1.Cu": [("GND", [(1, 1, 59, 25)])], "In2.Cu": [("GND", [(1, 1, 59, 25)])]},
                    [buck(), coil("L1", (25, 20), "BUCK_SW", "+3V3"), part("D1", (22, 22), (0, 0, "BUCK_SW", "K"), (2, 0, "GND", "A")),
                     cap("C5", (28, 20), "+3V3", "GND"), part("U5", (40, 10), (0, 0, "+5V", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in")), cap("C6", (52, 10), "+5V", "GND"),
                     trace("DATA9", 32, 5, 55), trace("SPI_SCK", 30, 30, 45), FAR]), slow)
    main = rows(r)
    assert [f["check"] for f in main][:1] == ["hot_loop"]
    order = [(f["check"], f["nets"][0]) for f in main]
    assert order.index(("return_gap", "SPI_SCK")) < order.index(("edge_decap", "+5V")) < order.index(("return_gap", "DATA9"))


def test_the_kind_of_loop_decides_its_place():
    def loop(kind, metric="hot-loop area"):
        return Finding("hot_loop", f"U{kind}", "t", "e", metric, 40.0, "mm²", 25.0, 0.5, 0.9, extra={"loop": kind} if kind else {})

    gap = Finding("return_gap", "CLK", "t", "e", "length over a gap", 9.0, "mm", 0.0, 0.9, 0.9, nets=["CLK"], extra={"longest_mm": 9.0, "line": "clock"})
    fs = rank([gap, loop("estimate"), loop("note"), loop("confirmed"), loop("capacitor", "pin to input capacitor")])
    assert [(f.key, f.list) for f in fs] == [("Ucapacitor", "main"), ("Uconfirmed", "main"), ("CLK", "main"), ("Uestimate", "main"), ("Unote", "notes")]
    assert rank([loop(None, "pin to input capacitor")])[0].list_reason == "a switching stage without a capacitor close by"


# ---- 4. capacitors that are there ----------------------------------------------------------------------


@pytest.mark.parametrize("value, missing", [("100NF", False), ("CC1206_100NF_50V", False), ("NC7SZ125", False), ("NF", True), ("10k NF", True), ("NA(10uF)", True),
                                            ("DNP", True), ("10uF_DNP", True), ("N/A", True)])
def test_not_fitted_is_a_word_not_a_unit(value, missing):
    assert not_fitted(Footprint(ref="C1", value=value, lib_id="x:C", at=(0, 0), angle=0, side="F.Cu", uuid="")) is missing


def test_an_isolated_driver_has_a_ground_on_each_side(tmp_path):
    drv = part("U1", (30, 20), (-3, 0, "+5V", "VCCI", "power_in"), (-3, 1, "GND", "GND", "power_in"), (3, 0, "VDDA", "VDDA", "power_in"), (3, 1, "VSSA", "VSSA", "power_in"),
               value="ISO5852")
    r = result(make(tmp_path, C4, {"In1.Cu": [("GND", [(1, 1, 28, 39)]), ("VSSA", [(32, 1, 59, 39)])]},
                    [drv, cap("C1", (25, 20), "+5V", "GND", "100nF"), cap("C2", (35, 20), "VDDA", "VSSA", "100nF")]))
    assert not of(r, "edge_decap")
    bare = result(make(tmp_path, C4, {"In1.Cu": [("GND", [(1, 1, 28, 39)]), ("VSSA", [(32, 1, 59, 39)])]}, [drv, cap("C2", (35, 20), "VDDA", "VSSA", "100nF")], name="n"))
    assert [f["key"] for f in of(bare, "edge_decap")] == ["decap:U1:+5V"]


@pytest.mark.parametrize("pin, net", [("VBUS", "+5V"), ("VBUSc", "+5V"), ("CFGBVS_0", "+5V"), ("VBAT", "VBAT")])
def test_sense_straps_and_unused_supplies_need_no_capacitor(tmp_path, pin, net):
    chip = part("U1", (20, 20), (0, 0, "+3V3", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, net, pin, "power_in"))
    r = result(make(tmp_path, C4, SOLID, [chip, cap("C1", (18.5, 20), "+3V3", "GND"), *([cap("C2", (50, 30), "+5V", "GND")] if net == "+5V" else [])]))
    assert not of(r, "edge_decap")


def test_a_chip_that_lives_on_vbus_still_needs_one(tmp_path):
    chip = part("U1", (20, 20), (0, 0, "VBUS", "VBUS", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "/X", "OUT"))
    r = result(make(tmp_path, C4, SOLID, [chip, cap("C2", (50, 30), "VBUS", "GND")]))
    assert [f["key"] for f in of(r, "edge_decap")] == ["decap:U1:VBUS"]


# ---- 5. slow nets ---------------------------------------------------------------------------------------


def test_what_a_port_pin_could_do_does_not_make_a_clock(tmp_path):
    pins = [*MCU, ("GPIO47/SPICLK_P", "/PIR_OUT"), ("GPIO14/SPICLK", "/SD_CLK"), ("MTDO/GPIO40/CLK_OUT2", "Net-(U1-MTDO{slash}GPIO40{slash}CLK_OUT2)")]
    r = roles_of(tmp_path, [("U1", "ESP32", pins)])
    assert r["/PIR_OUT"].role == "other" and "role unknown" in r["/PIR_OUT"].reason and "GPIO47/SPICLK_P" in r["/PIR_OUT"].reason
    assert r["Net-(U1-MTDO{slash}GPIO40{slash}CLK_OUT2)"].role == "other"
    assert r["/SD_CLK"].role == "clock"


def test_a_net_class_alone_makes_no_switch_node(tmp_path):
    classes = {"classes": [{"name": "Default"}, {"name": "BTN/SW"}], "netclass_patterns": [{"netclass": "BTN/SW", "pattern": "*SW*"}]}
    button = ("SW1", "PUSH", [("1", "/SW1"), ("2", "GND")])
    r = roles_of(tmp_path, [("U1", "MCU", [*MCU, ("PA3", "/SW1")]), button, ("U2", "TPS54331", [("VIN", "+12V"), ("GND", "GND"), ("LX", "/SW_3V3")])], classes)
    assert r["/SW1"].role != "switch_node" and r["/SW_3V3"].role == "switch_node"


def test_i2c_and_led_data_are_slow(tmp_path):
    led = lambda n, a, b: (n, "WS2812B", [("VDD", "+5V"), ("GND", "GND"), ("DIN", a), ("DOUT", b)], "LED_SMD:LED_WS2812B")  # noqa: E731
    r = roles_of(tmp_path, [("U1", "MCU", [*MCU, ("PA3", "/SAO SCK"), ("PA4", "/SAO SDA"), ("PA5", "/SPI_SCK")]),
                            ("U2", "SENSOR", [("SMCLK", "/SCL"), ("SDA", "/SDA"), ("GND", "GND")]), led("D1", "/LEDS", "Net-(D1-DOUT)"), led("D2", "Net-(D1-DOUT)", "/X")])
    assert {r[n].role for n in ("/SAO SCK", "/SCL", "/LEDS", "Net-(D1-DOUT)")} == {"slow_digital"} and r["/SPI_SCK"].role == "clock"


# ---- 6. small openings ----------------------------------------------------------------------------------


def test_many_nicks_are_a_note_one_slot_is_not(tmp_path):
    one = lambda plane, name: of(result(make(tmp_path, C4, {"In1.Cu": [plane], "In2.Cu": [GND]}, [trace(SCK, 20, 5, 55), FAR], name=name)), "return_gap")[0]  # noqa: E731
    nicks, slot = one(strips(0.7, 10), "n"), one(strips(3.5, 1), "s")
    assert nicks["metric_value"] == pytest.approx(7.0, abs=0.1) and nicks["list"] == "notes" and slot["list"] == "main"
    assert nicks["extra"]["longest_mm"] == pytest.approx(0.7, abs=0.02) and "0.70 mm" in nicks["explanation"] and "0.7 mm" in nicks["list_reason"]


def test_a_slot_crossed_by_several_segments_is_one_opening(tmp_path):
    segs = [("seg", "F.Cu", SCK, (10 + 1.5 * i, 20), (11.5 + 1.5 * i, 20)) for i in range(26)]
    f, = of(result(make(tmp_path, C4, SLOT4, [*segs, FAR])), "return_gap")
    assert f["extra"]["crossings"] == 1 and f["extra"]["longest_mm"] == pytest.approx(4.0, abs=0.05) and f["list"] == "main"


def test_a_narrow_split_between_two_grounds_stays_in_the_main_list(tmp_path):
    split = {"In1.Cu": [("GND", [(1, 1, 30, 39)]), ("GNDPWR", [(30.6, 1, 59, 39)])]}
    f, = of(result(make(tmp_path, C4, split, [trace(SCK, 20), FAR, ("via", "GNDPWR", (57, 3))])), "return_gap")
    assert f["extra"]["longest_mm"] < 1 and f["list"] == "main"


def test_a_small_step_from_ground_to_a_supply_is_a_note_unless_it_is_usb(tmp_path):
    split = {"In1.Cu": [("GND", [(1, 1, 30, 39)]), ("+3V3", [(30.6, 1, 59, 39)])]}
    f, = of(result(make(tmp_path, C4, split, [trace(SCK, 20), FAR])), "return_gap")
    assert f["extra"]["reference_change"] and f["list"] == "notes" and "changes reference" in f["title"]
    j = part("J1", (9, 20), (0, 0, "/USB_D+", "D+"), (0, 1, "/USB_D-", "D-"), lib="Connector_USB:USB_C")
    f, = of(result(make(tmp_path, C4, split, [trace("/USB_D+", 20), j, FAR], name="u")), "return_gap")
    assert f["list"] == "main"


def bridge(gate_y=12):
    """Q1 over Q2 with switch node PH_SW; the gates' traces run over the slot."""
    return [part("Q1", (50, 10), (0, 0, "VBUS", "D"), (2, 0, "PH_SW", "S"), (0, 1, "GH", "G")), part("Q2", (50, 30), (0, 0, "PH_SW", "D"), (2, 0, "PGND", "S"), (0, 1, "GL", "G")),
            coil("L1", (55, 20), "PH_SW", "+3V3"), ("seg", "F.Cu", "GH", (10, 11), (50, 11)), ("seg", "F.Cu", "GL", (10, 31), (50, 31)), ("seg", "F.Cu", "PH_SW", (10, 20), (53, 20))]


def test_only_a_low_side_gate_without_its_source_beside_it_needs_the_plane(tmp_path):
    lists = lambda extra, n: {f["nets"][0]: f["list"] for f in of(result(make(tmp_path, C4, SLOT4, [*bridge(), *extra, FAR], name=n)), "return_gap")}  # noqa: E731
    assert lists([], "a") == {"GL": "main", "PH_SW": "notes"}  # GH returns through PH_SW: not measured against the ground
    assert lists([("seg", "F.Cu", "PGND", (10, 31.5), (50, 31.5))], "b")["GL"] == "notes"


# ---- 7. one fault, one place ----------------------------------------------------------------------------


def pair(tmp_path, n_from=10, name="b", setup=None):
    # D- starts beyond the slot when n_from is 34, and then has no gap
    return result(make(tmp_path, C4, SLOT4, [trace("/USB_D+", 20), ("seg", "F.Cu", "/USB_D-", (n_from, 20.4), (50, 20.4)), FAR], name=name), setup)


def test_both_halves_of_a_pair_take_one_place_with_both_numbers(tmp_path):
    r = pair(tmp_path)
    gaps = of(r, "return_gap")
    f, = [f for f in rows(r) if f["check"] == "return_gap"]
    assert len(gaps) == 2 and [m["name"] for m in f["group"]["members"]] == [x["nets"][0][1:] for x in sorted(gaps, key=lambda g: g["id"] != f["id"])]
    assert "USB_D+" in f["group"]["title"] and "USB_D-" in f["group"]["title"] and "4 mm" in f["group"]["note"]
    assert f["metric_value"] == max(g["metric_value"] for g in gaps)
    other, = [g for g in gaps if g["id"] != f["id"]]
    assert other["merged_into"] == f["id"] and other["list"] == "main" and other["folded"]
    one = pair(tmp_path, n_from=34, name="one")
    g, = of(one, "return_gap")
    assert "USB_D-" not in g["group"]["title"] and g["group"]["id"] == f["group"]["id"]


@pytest.mark.parametrize("nets, same", [
    (("/USB_D+", "/USB_D-"), True), (("Net-(J2-DN1)", "Net-(J2-DP1)"), True), (("Net-(J5-D+-PadA6)", "Net-(J5-D--PadA7)"), True),
    (("/D+_1", "/D-_1"), True), (("/ESC1/CLK_P", "/ESC2/CLK_N"), True), (("/A0", "/A1"), False), (("/SPI_MOSI", "/SPI_MISO"), False), (("Net-(D1-A)", "Net-(D2-A)"), False)])
def test_which_nets_are_one_fault(nets, same):
    a, b = (Finding("return_gap", n, "t", "e", "length over a gap", 5.0, "mm", 0.0, 0.5, 0.9, nets=[n]) for n in nets)
    assert (fault_key(a) == fault_key(b)) is same


def test_three_phases_take_one_place_two_converters_two():
    def sw(net, area):
        return Finding("switch_node", net, f"Switch node {net}: {area} mm²", "e", "switch-node copper area", area, "mm²", 25.0, 0.5, 0.9, nets=[net], aggressor=1.0)

    fs = rank([sw("/PHASE_A", 90.0), sw("/PHASE_B", 120.0), sw("/PHASE_C", 80.0), sw("/3V3_SW", 50.0), sw("/5V_SW", 50.0)])
    leads = [f for f in fs if not f.merged_into]
    assert sorted(f.key for f in leads) == ["/3V3_SW", "/5V_SW", "/PHASE_B"]
    assert [m["metric_value"] for m in next(f for f in leads if f.key == "/PHASE_B").group["members"]] == [120.0, 90.0, 80.0]


def test_chips_on_one_bare_supply_are_one_fault_chips_far_from_a_capacitor_are_not(tmp_path):
    chips = [part(f"U{i}", (10 * i, 20), (0, 0, "+12V", "VDD", "power_in"), (0, 1, "GND", "GND", "power_in")) for i in (1, 2, 3)]
    bare = result(make(tmp_path, C4, SOLID, chips))
    f, = [f for f in rows(bare) if f["check"] == "edge_decap"]
    assert [m["name"] for m in f["group"]["members"]] == ["U1.VDD", "U2.VDD", "U3.VDD"] or len(f["group"]["members"]) == 3
    far = result(make(tmp_path, C4, SOLID, [*chips, cap("C1", (55, 35), "+12V", "GND")], name="far"))
    assert len([f for f in rows(far) if f["check"] == "edge_decap"]) == 3


def test_numbered_lines_over_one_split_are_one_fault_and_keep_their_id(tmp_path):
    split = {"In1.Cu": [("GND", [(1, 1, 30, 39)]), ("EGND", [(32, 1, 59, 39)])]}
    lines = [trace(f"/ENET_TRD{i}_{p}", 10 + i + 0.4 * (p == "N")) for i in range(4) for p in "PN"]
    setup = Setup(roles={x[2]: "fast_digital" for x in lines})
    r = result(make(tmp_path, C4, split, [*lines, FAR, ("via", "EGND", (57, 3))]), setup)
    f, = [f for f in rows(r) if f["check"] == "return_gap"]
    assert len(f["group"]["members"]) == 8 and f["group"]["note"].count(" mm") == 7
    less = result(make(tmp_path, C4, split, [*lines[2:3], FAR, ("via", "EGND", (57, 3))], name="l"), setup)
    assert [g["group"]["id"] for g in rows(less) if g["check"] == "return_gap"] == [f["group"]["id"]]


def test_numbered_lines_over_slots_far_apart_are_two_faults(tmp_path):
    slots = {"In1.Cu": [("GND", [(1, 1, 10, 39), (14, 1, 44, 39), (48, 1, 59, 39)])], "In2.Cu": [GND]}
    setup = Setup(roles={"/OUT1": "fast_digital", "/OUT2": "fast_digital"})
    r = result(make(tmp_path, C4, slots, [trace("/OUT1", 20, 5, 25), trace("/OUT2", 20, 35, 55), FAR]), setup)
    assert len([f for f in rows(r) if f["check"] == "return_gap"]) == 2


def usb(tmp_path, res=None):
    """A USB-C receptacle: every line on two pads."""
    j = part("J1", (10, 20), (0, 0, "/USB_D+", "D+"), (0, 1, "/USB_D-", "D-"), (0, 2, "/USB_D+", "D+"), (0, 3, "/USB_D-", "D-"), (0, 4, "GND", "GND"), lib="Connector_USB:USB_C")
    u = part("U1", (40, 20), (0, 0, "/USB_D+", "D+"), (0, 1, "/USB_D-", "D-"), (0, 2, "GND", "GND"))
    return result(make(tmp_path, C4, SOLID, [j, u, *(res or [])]))


def test_an_unprotected_usb_port_is_one_finding_not_three(tmp_path):
    r = usb(tmp_path)
    fs = of(r, "connector")
    assert len(fs) == len({f["id"] for f in fs}) == 2 and len([f for f in rows(r) if f["check"] == "connector"]) == 1


def test_a_merged_finding_keeps_the_fix_of_every_member(tmp_path):
    path = make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [GND]}, [*change(net="/USB_D+", y=20), *change(net="/USB_D-", y=25), FAR])
    r = result(path)
    f, = [f for f in rows(r, "notes") if f["check"] == "return_via"]
    by_id = {x["id"]: x for x in r["findings"]}
    assert len(f["group"]["members"]) == 2 and all(by_id[m["id"]]["preview"]["vias"] for m in f["group"]["members"])


# ---- 8. branches without a signal, resistors that are no filter ------------------------------------------


@pytest.mark.parametrize("end, silent", [
    (part("TP1", (45, 20), (0, 0, SCK), lib="TestPoint:TestPoint_Pad"), True),
    (part("R1", (45, 20), (0, 0, SCK), (1, 0, "+3V3"), value="10k", lib="x:R_0402"), True),
    (part("R1", (45, 20), (0, 0, SCK), (1, 0, "GND"), value="50", lib="x:R_0402"), False),  # a termination
    (part("R1", (45, 20), (0, 0, SCK), (1, 0, "/FAR"), value="33", lib="x:R_0402"), False),
    (part("R1", (45, 20), (0, 0, SCK), (1, 0, "/FAR"), value="DNP", lib="x:R_0402"), True),
    (part("U2", (45, 20), (0, 0, SCK, "SCK")), False)])
def test_a_branch_that_ends_where_no_signal_goes_is_left_out(tmp_path, end, silent):
    # U1 drives U3 on F.Cu; at x = 20 a branch goes down to In2 and along to ``end``, over a slot
    items = [part("U1", (10, 20), (0, 0, SCK, "SCK")), part("U3", (20, 10), (0, 0, SCK, "SCK")), ("seg", "F.Cu", SCK, (10, 20), (20, 20)), ("seg", "F.Cu", SCK, (20, 20), (20, 10)),
             ("via", SCK, (20, 20)), ("seg", "B.Cu", SCK, (20, 20), (44, 20)), ("via", SCK, (44, 20)), ("seg", "F.Cu", SCK, (44, 20), (45, 20)), end, FAR]
    r = result(make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [("GND", [(1, 1, 28, 39), (32, 1, 59, 39)])]}, items))
    assert bool([f for f in r["findings"] if f["check"] in ("return_gap", "return_via")]) is not silent


def test_a_net_that_is_all_pour_has_no_branches(tmp_path):
    # a test point and a via in a pour, no track at all: stopped the check with an error on a real board
    planes = {"In1.Cu": [GND], "F.Cu": [(SCK, [(10, 10, 20, 20)])], "B.Cu": [(SCK, [(10, 10, 20, 20)])]}
    result(make(tmp_path, C4, planes, [part("TP1", (15, 15), (0, 0, SCK), lib="TestPoint:TestPoint_Pad"), part("U1", (12, 12), (0, 0, SCK, "SCK")), ("via", SCK, (18, 18)), FAR]))


@pytest.mark.parametrize("value, other, is_filter", [("100k", "/AMP_IN", False), ("2k2", "+3V3", False), ("33", "/AMP_IN", True), ("1k", "/AMP_IN", True)])
def test_which_resistor_is_a_filter(tmp_path, value, other, is_filter):
    j = part("J1", (10, 20), (0, 0, "/TIP", "T"), (0, 2, "GND", "S"), value="AudioJack", lib="Connector_Audio:Jack_3.5mm")
    r = result(make(tmp_path, C4, SOLID, [j, part("R1", (40, 20), (0, 0, "/TIP"), (1, 0, other), value=value, lib="x:R_0402")]), Setup(roles={"/TIP": "analog"}))
    fs = of(r, "connector")  # a filter far away is not reported, a line without one is
    assert (not fs) is is_filter and all("no filter" in f["title"] for f in fs)


def test_a_class_d_output_is_not_told_to_avoid_a_filter(tmp_path):
    amp = part("U1", (20, 20), (0, 0, "PVDD", "PVDD", "power_in"), (0, 1, "GND", "GND", "power_in"), (2, 0, "OUT+", "OUTP"), (2, 1, "OUT-", "OUTN"))
    j = part("J2", (26, 20), (0, 0, "OUT+", "1"), (0, 2, "OUT-", "2"), value="Speaker", lib="TerminalBlock:Screw_1x02")
    r = result(make(tmp_path, C4, SOLID, [amp, j, cap("C1", (18.5, 20), "PVDD", "GND")]))
    f, = [f for f in rows(r) if f["check"] == "connector"]
    assert "No ferrite" not in f["fix"] and "belongs to the amplifier's design" in f["fix"] and len(f["group"]["members"]) == 2


# ---- the page and the lists --------------------------------------------------------------------------------


def test_nothing_is_lost_on_the_way_into_the_lists(tmp_path):
    names = ["SPI_SCK", "SPI_MOSI", "/USB_D+", "/USB_D-", "I2S_MCLK", "QSPI_CLK", "SD_CLK"]
    r = result(make(tmp_path, C4, SLOT4, [*(trace(n, 5 + 4 * i) for i, n in enumerate(names)), *change(net="SPI_CLK2", y=36), FAR]))
    ids = [f["id"] for f in r["findings"]]
    shown = [m["id"] for k in ("main", "notes") for f in rows(r, k) for m in f["group"]["members"]]
    assert len(set(ids)) == len(ids) and sorted(shown) == sorted(ids) and {f["list"] for f in r["findings"]} <= {"main", "notes"}
    assert [f["folded"] for f in r["findings"]] == [f["list"] != "main" or bool(f["merged_into"]) for f in r["findings"]]


def test_the_printed_report_never_reads_as_an_approval(tmp_path, capsys):
    from emc_advisor.__main__ import main

    main(["report", str(make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [P3], "B.Cu": [GND]}, [*change("F.Cu", "In2.Cu"), FAR]))])
    text = capsys.readouterr().out
    assert "Nothing worth changing found by these checks" in text and "not an approval" in text and "notes (" in text
