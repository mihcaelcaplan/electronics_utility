"""File formats, project files and missing zone fills."""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

import pytest

from emc_advisor.__main__ import main
from emc_advisor.analysis import analyse, build_context, coverage
from emc_advisor.board import UnsupportedBoardFormat, load_board
from emc_advisor.project import Setup

HEAD = '(kicad_pcb (version {v}) (generator "test") (general (thickness 1.6)) (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))'
NETS = '(net 0 "") (net 1 "GND") (net 2 "SPI_SCK") (net 3 "+3V3")'
EDGE = '(gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts") (width 0.1))'


def zone(net: int, name: str, layer: str, uuid: str, filled=True, box=(1, 1, 59, 39)) -> str:
    a, b, c, d = box
    pts = f"(pts (xy {a} {b}) (xy {c} {b}) (xy {c} {d}) (xy {a} {d}))"
    fill = f'(filled_polygon (layer "{layer}") {pts})' if filled else ""
    return f'(zone (net {net}) (net_name "{name}") (layer "{layer}") (uuid "{uuid}") (polygon {pts}) {fill})'


def track(layer: str, y: float, uuid: str) -> str:
    return f'(segment (start 10 {y}) (end 50 {y}) (width 0.2) (layer "{layer}") (net 2) (uuid "{uuid}"))'


GND_VIA = '(via (at 3 3) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "gv"))'


def write(tmp_path, *items: str, version: int = 20241229, edge: str = EDGE):
    p = tmp_path / "b.kicad_pcb"
    p.write_text(HEAD.format(v=version) + NETS + edge + "".join(items) + ")")
    return p


def codes(result: dict) -> list[str]:
    """Warning codes about the file itself (coverage notes are tested on their own)."""
    return [w["code"] for w in result["warnings"] if w["code"] in ("old_format", "unknown_format", "zones_unfilled")]


# ---- formats ------------------------------------------------------------------------------


def test_kicad5_board_is_refused_with_advice(tmp_path):
    part = ('(module R_0402 (layer F.Cu) (tedit 5) (tstamp 5) (at 5 5) (fp_text reference R1 (at 0 0) (layer F.SilkS))'
            ' (pad 1 smd rect (at 0 0) (size 1 1) (layers F.Cu) (net 1 GND)))')
    for version in (4, 20171130):
        with pytest.raises(UnsupportedBoardFormat) as e:
            load_board(write(tmp_path, part, version=version))
        assert "KiCad 9" in str(e.value) and "save" in str(e.value)
    with pytest.raises(UnsupportedBoardFormat):
        load_board(write(tmp_path, version=20171130))  # even with no parts


@pytest.mark.parametrize("version,release", [(20211014, "KiCad 6"), (20221018, "KiCad 7")])
def test_kicad6_and_7_load_with_a_warning(tmp_path, version, release):
    part = ('(footprint "R:R_0402" (layer "F.Cu") (tstamp "fp-1") (at 5 5 90) (fp_text reference "R1" (at 0 0) (layer "F.SilkS")) (fp_text value "10k" (at 0 0) (layer "F.Fab"))'
            ' (pad "1" smd rect (at 1 0 90) (size 1 0.5) (layers "F.Cu") (net 1 "GND") (tstamp "pad-1")))')
    p = write(tmp_path, part, track("F.Cu", 20, "x").replace("uuid", "tstamp"), zone(1, "GND", "In1.Cu", "z").replace("uuid", "tstamp"), version=version)
    b = load_board(p)
    fp = b.footprint("R1")
    assert fp.value == "10k" and fp.pads[0].at == pytest.approx((5, 4)) and fp.pads[0].net == "GND"
    assert (fp.uuid, fp.pads[0].uuid, b.tracks[0].uuid, b.zones[0].uuid) == ("fp-1", "pad-1", "x", "z")
    w = next(w for w in analyse(p)[1]["warnings"] if w["code"] == "old_format")
    assert release in w["message"] and f"{release} may no longer open" in w["action"] and "before" not in w["action"] and w["severity"] == "warning"


@pytest.mark.parametrize("version", [20240108, 20241229, 20260206])
def test_kicad8_to_10_load_without_a_warning(tmp_path, version):
    assert codes(analyse(write(tmp_path, zone(1, "GND", "In1.Cu", "z"), version=version))[1]) == []


def test_newer_format_is_flagged(tmp_path):
    assert codes(analyse(write(tmp_path, version=20280101))[1]) == ["unknown_format"]


def test_kicad10_nets_and_pin_names(tmp_path):
    """KiCad 10 drops the net table and writes pin functions as name_padnumber."""
    p = tmp_path / "b.kicad_pcb"
    pad = '(pad "{n}" smd rect (at {n} 0) (size 0.5 0.5) (layers "F.Cu") (net "{net}") (pinfunction "{f}_{n}") (uuid "p{n}"))'
    pads = pad.format(n=1, net="A", f="SW") + pad.format(n=2, net="B", f="Pin_2")
    p.write_text(HEAD.format(v=20260206) + EDGE + f'(footprint "t:X" (layer "F.Cu") (uuid "f") (at 5 5) (property "Reference" "U1") {pads})'
                 '(zone (net "PLANE") (layer "In1.Cu") (uuid "z") (polygon (pts (xy 1 1) (xy 9 1) (xy 9 9)))))')
    b = load_board(p)
    assert [x.pinfunction for x in b.pads] == ["SW", "Pin_2"]
    assert b.nets == ["A", "B", "PLANE"]
    p.write_text(p.read_text().replace("20260206", "20241229"))
    assert [x.pinfunction for x in load_board(p).pads] == ["SW_1", "Pin_2_2"]  # a real name in KiCad 9


# ---- project files ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ns",
    [
        {"classes": [{"name": "Default", "nets": ["GND"]}, {"name": "RF", "nets": ["SPI_SCK"]}], "meta": {"version": 2}},  # KiCad 6
        {"classes": [{"name": "RF"}], "netclass_assignments": {"SPI_SCK": "RF"}, "meta": {"version": 3}},  # KiCad 7, 8
        {"classes": [{"name": "Wide", "priority": 3}, {"name": "RF", "priority": 0}], "netclass_assignments": {"SPI_SCK": ["Wide", "RF"]}},  # KiCad 9, 10
        {"classes": [{"name": "Wide", "priority": 3}, {"name": "RF", "priority": 0}],
         "netclass_patterns": [{"netclass": "RF", "pattern": "SPI*"}, {"netclass": "Wide", "pattern": "*SCK"}]},
    ],
)
def test_net_classes_of_every_project_format(tmp_path, ns):
    p = write(tmp_path)
    p.with_suffix(".kicad_pro").write_text(json.dumps({"net_settings": ns}))
    assert load_board(p).netclasses == {"SPI_SCK": "RF"}


# ---- missing fills ---------------------------------------------------------------------------------


def test_no_fills_skips_the_plane_checks(tmp_path, capsys):
    p = write(tmp_path, zone(1, "GND", "In1.Cu", "z1", False), zone(3, "+3V3", "In2.Cu", "z2", False), track("F.Cu", 20, "s1"), GND_VIA)
    _, r = analyse(p)
    w = next(w for w in r["warnings"] if w["code"] == "zones_unfilled")
    assert set(w) >= {"code", "severity", "message", "action"}
    assert w["severity"] == "error" and "Not checked" in w["message"] and "B" in w["action"]
    assert not [f for f in r["findings"] if f["check"] in ("return_gap", "return_via", "stitching")]
    assert not {"check_return_gap", "check_return_via", "check_stitching"} & set(r["timings"])
    assert main(["report", str(p)]) == 0
    assert w["message"] in capsys.readouterr().out


def test_partly_filled_withholds_only_what_depends_on_it(tmp_path):
    """In1 is unfilled: the trace on F.Cu cannot be judged. The one on B.Cu crosses a real slot in In2."""
    slot = [zone(1, "GND", "In2.Cu", "z2", box=(1, 1, 28, 39)), zone(1, "GND", "In2.Cu", "z3", box=(32, 1, 59, 39))]
    other = track("B.Cu", 10, "s2").replace("(net 2)", "(net 4)")
    p = write(tmp_path, '(net 4 "I2S_BCLK")', zone(1, "GND", "In1.Cu", "z1", False), *slot, track("F.Cu", 20, "s1"), other, GND_VIA)
    _, r = analyse(p)
    w = next(w for w in r["warnings"] if w["code"] == "zones_unfilled")
    assert w["severity"] == "warning" and "In1.Cu" in w["message"] and "In2.Cu" not in w["message"] and w["withheld"] >= 1
    assert [f["nets"] for f in r["findings"] if f["check"] == "return_gap"] == [["I2S_BCLK"]]


def test_filled_and_legitimately_empty_zones_do_not_warn(tmp_path):
    full = zone(1, "GND", "In1.Cu", "z1")
    covered = zone(3, "+3V3", "In1.Cu", "z2", False, box=(20, 10, 30, 20))  # GND copper already sits there
    island = zone(3, "+3V3", "B.Cu", "z3", False)  # no +3V3 pad or via: KiCad removes the island
    assert codes(analyse(write(tmp_path, full, covered, island, GND_VIA))[1]) == []


def test_board_without_zones_still_reports_missing_planes(tmp_path):
    _, r = analyse(write(tmp_path, track("F.Cu", 20, "s1")))
    assert codes(r) == []
    assert [f["check"] for f in r["findings"] if f["check"] == "return_gap"]


def test_unfilled_signal_zone_is_only_a_note(tmp_path):
    p = write(tmp_path, zone(1, "GND", "In1.Cu", "z1"), zone(2, "SPI_SCK", "B.Cu", "z2", False), track("B.Cu", 20, "s1"),
              '(via (at 10 20) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "v"))', GND_VIA)
    w = next(w for w in analyse(p)[1]["warnings"] if w["code"] == "zones_unfilled")
    assert w["severity"] == "info" and re.search(r"B\.Cu", w["message"])


# ---- outline -------------------------------------------------------------------------------------


def lines(*pts, layer="Edge.Cuts") -> str:
    return "".join(f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (layer "{layer}") (width 0.1))' for a, b in zip(pts, pts[1:]))


def test_outline_ends_within_a_small_gap_are_joined(tmp_path):
    gap = lines((0, 0), (60, 0), (60, 40)) + lines((60.0009, 40.0006), (0, 40), (0, 0.004))
    assert load_board(write(tmp_path, edge=gap)).outline.area == pytest.approx(2400, abs=1)
    wide = lines((0, 0), (60, 0), (60, 40)) + lines((60, 40), (0, 40), (0, 1))
    assert load_board(write(tmp_path, edge=wide)).outline is None  # a real 1 mm opening is not closed


def test_outline_drawn_with_curves_in_a_footprint(tmp_path):
    f = lambda a, b: f'(fp_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (layer "Edge.Cuts") (width 0.1))'  # noqa: E731
    curve = '(fp_curve (pts (xy 20 0) (xy 25 0) (xy 25 20) (xy 20 20)) (layer "Edge.Cuts") (width 0.1))'
    fp = f'(footprint "t:Edge" (layer "F.Cu") (uuid "e") (at 5 5) (property "Reference" "U4") {f((0, 0), (20, 0))}{curve}{f((20, 20), (0, 20))}{f((0, 20), (0, 0))})'
    assert load_board(write(tmp_path, fp, edge="")).outline.area == pytest.approx(400 + 60, abs=1)  # the curve adds 3/20 * 20 * 20 mm²


def test_a_cut_out_in_a_broken_outline_is_not_the_board(tmp_path):
    pads = "".join(f'(pad "{i}" smd rect (at {i * 4} 0) (size 1 1) (layers "F.Cu") (net 1 "GND"))' for i in range(5))
    hole = '(gr_circle (center 50 30) (end 52 30) (layer "Edge.Cuts") (width 0.1))'
    p = write(tmp_path, f'(footprint "t:X" (layer "F.Cu") (uuid "f") (at 5 5) (property "Reference" "U1") {pads})', hole, edge=lines((0, 0), (60, 0), (60, 40)))
    assert load_board(p).outline is None
    assert "no_outline" in [w["code"] for w in analyse(p)[1]["warnings"]]


# ---- coverage ------------------------------------------------------------------------------------------


def part(ref: str, value: str, pins, at=(20, 20), lib="t:X") -> str:
    pads = "".join(f'(pad "{i + 1}" smd rect (at {i} 0) (size 0.5 0.5) (layers "F.Cu") (net {n} "{name}") (pinfunction "{f}") (uuid "{ref}-{i}"))'
                   for i, (f, n, name) in enumerate(pins))
    return f'(footprint "{lib}" (layer "F.Cu") (uuid "{ref}") (at {at[0]} {at[1]}) (property "Reference" "{ref}") (property "Value" "{value}") {pads})'


G, V = (1, "GND"), (3, "+3V3")


def test_a_clean_run_reports_full_coverage(tmp_path):
    items = [zone(1, "GND", "In1.Cu", "z1"), zone(3, "+3V3", "In2.Cu", "z2"), track("F.Cu", 20, "s1"), GND_VIA,
             part("U1", "X", [("VDD", *V), ("GND", *G), ("SCK", 2, "SPI_SCK")]), part("C1", "100nF", [("", *V), ("", *G)], (20, 18))]
    r = analyse(write(tmp_path, *items))[1]
    assert r["warnings"] == [] and r["coverage"]["complete"]


def test_empty_boards_never_look_clean(tmp_path):
    """No ground net, no outline, no pour, nothing fast: no findings, but every gap is named."""
    p = write(tmp_path, '(net 4 "/A")', part("U1", "X", [("", 4, "/A"), ("", 4, "/A")]), edge="")
    p.write_text(p.read_text().replace('(net 1 "GND")', "").replace('(net 2 "SPI_SCK")', ""))
    r = analyse(p)[1]
    got = {w["code"]: w for w in r["warnings"]}
    assert not r["findings"]
    assert {"no_ground", "no_outline", "no_reference_pour", "no_pin_names", "no_fast_nets"} <= set(got)
    assert got["no_ground"]["severity"] == "error" and all(w["message"] and w["action"] for w in got.values())
    cov = r["coverage"]
    by = {c["check"]: c for c in cov["checks"]}
    assert not cov["complete"] and by["hot_loop"]["status"] == "withheld" and "no ground net" in by["stitching"]["why"]


def test_converter_without_a_switch_node_is_named(tmp_path):
    base = [zone(1, "GND", "In1.Cu", "z1"), '(net 4 "/N1")']
    unnamed = part("U1", "TLV62569", [("", *V), ("", *G), ("", 4, "/N1")]) + part("L1", "2.2uH", [("", 4, "/N1"), ("", *V)], (30, 20))
    w = {w["code"]: w for w in analyse(write(tmp_path, *base, unnamed))[1]["warnings"]}
    assert "L1" in w["no_switch_node"]["message"]
    named = unnamed.replace('"/N1") (pinfunction ""', '"/N1") (pinfunction "SW"', 1)
    assert "no_switch_node" not in [w["code"] for w in analyse(write(tmp_path, *base, named))[1]["warnings"]]


def test_a_bridge_of_separate_transistors_is_not_silent(tmp_path):
    nets = '(net 4 "OUTX") (net 5 "GHA") (net 6 "GLA")'
    q = (part("Q1", "N", [("S", 4, "OUTX"), ("G", 5, "GHA"), ("D", *V)]) + part("Q2", "N", [("S", *G), ("G", 6, "GLA"), ("D", 4, "OUTX")], (20, 25))
         + part("J1", "Motor", [("Pin_1", 4, "OUTX")], (40, 20)))
    r = analyse(write(tmp_path, nets, zone(1, "GND", "In1.Cu", "z1"), q))[1]
    assert r["roles"]["OUTX"]["role"] == "switch_node"
    assert "Q1, Q2" in next(w for w in r["warnings"] if w["code"] == "transistor_loops")["message"]
    assert next(c for c in r["coverage"]["checks"] if c["check"] == "hot_loop")["status"] == "partial"


def test_what_a_check_leaves_out_is_reported(tmp_path):
    ctx = build_context(load_board(write(tmp_path, zone(1, "GND", "In1.Cu", "z1"))), Setup())[0]
    ctx.not_checked = [{"check": "hot_loop", "ref": "U1", "reason": "no diode found"}] * 2 + [{"check": "hot_loop", "ref": "U2", "reason": "no diode found"}]
    cov, warnings = coverage(ctx, False, {}, {"stitching"})
    by = {c["check"]: c for c in cov["checks"]}
    assert (by["hot_loop"]["status"], by["stitching"]["status"], by["connector"]["status"]) == ("partial", "failed", "ran")
    assert not cov["complete"] and all(c["name"] and bool(c["why"]) == (c["status"] != "ran") for c in cov["checks"])
    assert "U1, U2: no diode found" in next(w for w in warnings if w["code"] == "hot_loop_not_checked")["message"]


def test_fingerprint_and_contents_come_from_one_read(tmp_path, monkeypatch):
    """A save while the board is being analysed must not pair the new hash with the old contents."""
    p = write(tmp_path, zone(1, "GND", "In1.Cu", "z1"))
    before, reads, real = p.read_bytes(), [], Path.read_bytes

    def read(self):
        data = real(self)
        if self == p:
            reads.append(1)
            p.write_bytes(before + b" ")
        return data

    monkeypatch.setattr(Path, "read_bytes", read)
    fp = analyse(p)[1]["board"]["fingerprint"]
    assert len(reads) == 1 and fp["sha1"] == hashlib.sha1(before).hexdigest()[:16] and fp["size"] == len(before)


def test_power_class_does_not_silence_the_ground_checks(tmp_path):
    p = write(tmp_path, zone(1, "GND", "In1.Cu", "z1"), track("F.Cu", 20, "s1"), GND_VIA)
    p.with_suffix(".kicad_pro").write_text(json.dumps({"net_settings": {"classes": [{"name": "Power"}], "netclass_patterns": [{"netclass": "Power", "pattern": "GND"}]}}))
    r = analyse(p)[1]
    assert r["roles"]["GND"]["role"] == "ground" and "no_ground" not in [w["code"] for w in r["warnings"]]


def test_supply_pour_needs_a_capacitor_to_count_as_a_plane(tmp_path):
    slot = [zone(3, "+3V3", "In1.Cu", "z1"), '(net 4 "+5V")', part("C9", "100nF", [("", 4, "+5V"), ("", *G)], (55, 5)), track("F.Cu", 20, "s1")]
    r = analyse(write(tmp_path, *slot))[1]
    assert "unknown_reference" in [w["code"] for w in r["warnings"]] and [f for f in r["findings"] if f["check"] == "return_gap"]
    r = analyse(write(tmp_path, *slot, part("C1", "100nF", [("", *V), ("", *G)], (20, 18))))[1]
    assert "unknown_reference" not in [w["code"] for w in r["warnings"]] and not [f for f in r["findings"] if f["check"] == "return_gap"]


def test_printed_antenna_is_left_out_but_its_feed_is_checked(tmp_path):
    """The plane stops at x = 30. The strip beyond it is the antenna; the feed crosses a slot at x = 10 to 14."""
    plane = zone(1, "GND", "In1.Cu", "z1", box=(1, 1, 10, 39)) + zone(1, "GND", "In1.Cu", "z2", box=(14, 1, 30, 39))
    seg = lambda a, b, u: f'(segment (start {a} 20) (end {b} 20) (width 0.3) (layer "F.Cu") (net 4) (uuid "{u}"))'  # noqa: E731
    p = write(tmp_path, '(net 4 "ANT_433")', plane, part("AE1", "433MHz", [("", 4, "ANT_433")], (55, 20)), seg(4, 30, "feed"), seg(30, 55, "ant"), GND_VIA)
    r = analyse(p)[1]
    assert r["roles"]["ANT_433"]["role"] == "rf"
    assert "25 mm" in next(w for w in r["warnings"] if w["code"] == "antenna")["message"]
    gaps = [f for f in r["findings"] if f["check"] == "return_gap"]
    assert len(gaps) == 1 and gaps[0]["metric_value"] == pytest.approx(4, abs=0.8)
    assert not [f for f in r["findings"] if f["check"] == "edge_decap" and "ANT_433" in f["nets"]]


def test_fixes_near_a_possible_isolation_gap_are_withheld(tmp_path):
    clk = ('(net 4 "GND_ISO") (net 5 "+5V_ISO") (via (at 15 20) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "sv"))'
           '(segment (start 10 20) (end 15 20) (width 0.2) (layer "F.Cu") (net 2) (uuid "a")) (segment (start 15 20) (end 20 20) (width 0.2) (layer "B.Cu") (net 2) (uuid "b"))')
    side = lambda x: [part("U1", "X", [("VDD", *V), ("GND", *G), ("SCK", 2, "SPI_SCK")], (8, 10)),  # noqa: E731
                      part("U2", "Y", [("VDD", 5, "+5V_ISO"), ("GND", 4, "GND_ISO")], (x, 25)),
                      part("U3", "ISO7721", [("VCC1", *V), ("GND1", *G), ("VCC2", 5, "+5V_ISO"), ("GND2", 4, "GND_ISO")], (x, 5))]
    planes = [zone(1, "GND", "In1.Cu", "z1", box=(1, 1, 30, 39)), zone(1, "GND", "In2.Cu", "z2", box=(1, 1, 30, 39)), GND_VIA]
    far = analyse(write(tmp_path, clk, *planes, *side(50)))[1]
    near = analyse(write(tmp_path, clk, *planes, *side(15)))[1]
    for r in (far, near):
        w = next(w for w in r["warnings"] if w["code"] == "possible_isolation")
        assert "please confirm" in w["message"] and "safe" not in w["message"]
    via = lambda r: next(f for f in r["findings"] if f["check"] == "return_via")  # noqa: E731
    assert via(far)["preview"] and not via(near)["preview"] and "may be isolated" in via(near)["fix"]


@pytest.mark.parametrize("installed,version,warned", [(9, 20260206, True), (9, 20241229, False), (10, 20260206, False), (8, 20241229, True), (None, 20260206, False)])
def test_a_board_newer_than_the_installed_kicad_says_fixes_cannot_be_checked(tmp_path, monkeypatch, installed, version, warned):
    monkeypatch.setattr("emc_advisor.drc.cli_major", lambda: installed)
    ws = [w for w in analyse(write(tmp_path, version=version))[1]["warnings"] if w["code"] == "kicad_too_old"]
    assert bool(ws) == warned
    if warned:
        assert f"KiCad {installed}" in ws[0]["message"] and "DRC cannot check" in ws[0]["message"]


# ---- pads whose copper is not centred on their hole ---------------------------------------------------

# (side, footprint angle, pad kind, shape, at in the footprint, pad angle, size, drill, offset) -> the pad's position and
# the box around its copper, both read from KiCad 9.0.1's own board engine (pcbnew, TransformShapeToPolygon)
OFFSET_PADS = [
    ("F.Cu", 0, "thru_hole", "oval", (2, 1), 20, (2.4, 1.2), "0.8", (0.6, 0.1), (22.0, 13.0), (21.435, 12.084, 23.761, 13.693)),
    ("F.Cu", 0, "smd", "roundrect", (-2, 1), 90, (1.6, 0.9), "", (0.3, -0.4), (18.0, 13.0), (17.15, 11.9, 18.05, 13.5)),
    ("F.Cu", 30, "thru_hole", "oval", (2, 1), 50, (2.4, 1.2), "0.8", (0.6, 0.1), (22.232, 11.866), (21.709, 10.411, 23.68, 12.53)),
    ("F.Cu", 30, "smd", "roundrect", (-2, 1), 120, (1.6, 0.9), "", (0.3, -0.4), (18.768, 13.866), (17.564, 12.971, 18.979, 14.642)),
    ("B.Cu", 0, "thru_hole", "oval", (2, 1), 20, (2.4, 1.2), "0.8", (0.6, 0.1), (22.0, 13.0), (21.435, 12.084, 23.761, 13.693)),
    ("B.Cu", 0, "smd", "roundrect", (-2, 1), 90, (1.6, 0.9), "", (0.3, -0.4), (18.0, 13.0), (17.15, 11.9, 18.05, 13.5)),
    ("B.Cu", 30, "thru_hole", "oval", (2, 1), 50, (2.4, 1.2), "0.8", (0.6, 0.1), (22.232, 11.866), (21.709, 10.411, 23.68, 12.53)),
    ("B.Cu", 30, "smd", "roundrect", (-2, 1), 120, (1.6, 0.9), "", (0.3, -0.4), (18.768, 13.866), (17.564, 12.971, 18.979, 14.642)),
    ("F.Cu", 90, "thru_hole", "oval", (2, 1), 110, (2.4, 1.2), "0.8", (0.6, 0.1), (21.0, 10.0), (20.084, 8.239, 21.693, 10.565)),
    ("F.Cu", 90, "smd", "roundrect", (-2, 1), 180, (1.6, 0.9), "", (0.3, -0.4), (21.0, 14.0), (19.9, 13.95, 21.5, 14.85)),
    ("B.Cu", -135, "thru_hole", "oval", (2, 1), -115, (2.4, 1.2), "0.8", (0.6, 0.1), (17.879, 12.707), (16.681, 12.065, 18.387, 14.352)),
    ("B.Cu", -135, "smd", "roundrect", (-2, 1), 315, (1.6, 0.9), "", (0.3, -0.4), (20.707, 9.879), (20.412, 9.018, 21.992, 10.598)),
]


@pytest.mark.parametrize("side, turn, kind, shape, local, angle, size, drill, offset, at, bounds", OFFSET_PADS)
def test_an_offset_pad_has_its_copper_where_kicad_puts_it(tmp_path, side, turn, kind, shape, local, angle, size, drill, offset, at, bounds):
    layers = '"*.Cu"' if kind == "thru_hole" else f'"{side}"'
    part = (f'(footprint "x:off" (layer "{side}") (uuid "fp") (at 20 12 {turn}) (property "Reference" "J1" (at 0 0 0)) (pad "1" {kind} {shape} (at {local[0]} {local[1]} {angle}) '
            f'(size {size[0]} {size[1]}) (drill {drill} (offset {offset[0]} {offset[1]})) (layers {layers}) (roundrect_rratio 0.25) (net 1 "GND") (uuid "p1")))')
    p, = load_board(write(tmp_path, part)).footprint("J1").pads
    assert p.at == pytest.approx(at, abs=1e-3)  # the hole stays where it was
    assert p.poly.bounds == pytest.approx(bounds, abs=5e-3)
    assert p.center == pytest.approx(((bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2), abs=5e-3)
    assert math.dist(p.at, p.center) == pytest.approx(math.hypot(*offset), abs=1e-6)


def test_a_via_keeps_clear_of_the_hole_and_of_the_copper_of_an_offset_pad(tmp_path):
    part = ('(footprint "x:off" (layer "F.Cu") (uuid "fp") (at 20 15 0) (property "Reference" "J1" (at 0 0 0)) (pad "1" thru_hole oval (at 0 0) (size 4 1.6) '
            '(drill 1 (offset 1.2 0)) (layers "*.Cu") (net 1 "GND") (uuid "p1")))')
    from emc_advisor.analysis import build_context
    from emc_advisor.fixes import Placer, design_rules
    from emc_advisor.project import Setup

    b = load_board(write(tmp_path, part))
    placer = Placer(build_context(b, Setup())[0], design_rules(b))
    assert ((20.0, 15.0), 0.5) in placer.holes  # drill at the pad's position
    copper = [g for g, pad in zip(placer.geoms["F.Cu"], placer.ispad["F.Cu"]) if pad][0]
    assert copper.bounds == pytest.approx((19.2, 14.2, 23.2, 15.8), abs=5e-3)
