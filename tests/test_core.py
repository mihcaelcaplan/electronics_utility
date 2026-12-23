"""Unit tests on small synthetic boards (real boards are used for manual validation)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from emc_advisor import sexpr
from emc_advisor.analysis import analyse
from emc_advisor.board import arc_points, load_board
from emc_advisor.checks import parse_farads
from emc_advisor.roles import infer_roles, short_name

# A 40 x 30 mm 2-layer board. GND fills B.Cu except a 2 mm wide slot at x = 19..21.
# A clock net (pin XTALOUT on U1) runs along F.Cu straight across the slot,
# then changes layer through a via with no ground via nearby. A small F.Cu ground pour is the
# reference of the B.Cu end, so a ground via there joins two planes.
BOARD = """(kicad_pcb (version 20241229) (generator "test")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (setup (stackup
    (layer "F.Cu" (type "copper") (thickness 0.035))
    (layer "dielectric 1" (type "core") (thickness 1.51) (material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))
    (layer "B.Cu" (type "copper") (thickness 0.035))))
  (net 0 "")
  (net 1 "GND")
  (net 2 "Net-(U1-XTALOUT)")
  (net 3 "/3v3")
  (footprint "test:SOIC8" (layer "F.Cu") (uuid "fp-u1") (at 5 15 0)
    (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "MCU" (at 0 0 0) (layer "F.Fab"))
    (pad "1" smd rect (at 0 -1.905 0) (size 1.5 0.6) (layers "F.Cu") (net 2 "Net-(U1-XTALOUT)") (pinfunction "XTALOUT") (pintype "output") (uuid "pad-1"))
    (pad "2" smd rect (at 0 -0.635 0) (size 1.5 0.6) (layers "F.Cu") (net 1 "GND") (pinfunction "GND") (pintype "power_in") (uuid "pad-2"))
    (pad "3" smd rect (at 0 0.635 0) (size 1.5 0.6) (layers "F.Cu") (net 3 "/3v3") (pinfunction "VDD") (pintype "power_in") (uuid "pad-3"))
    (pad "4" smd rect (at 0 1.905 0) (size 1.5 0.6) (layers "F.Cu") (net 0 "") (uuid "pad-4"))
    (pad "5" smd rect (at 4 -1.905 0) (size 1.5 0.6) (layers "F.Cu") (net 0 "") (uuid "pad-5"))
    (pad "6" smd rect (at 4 -0.635 0) (size 1.5 0.6) (layers "F.Cu") (net 0 "") (uuid "pad-6"))
  )
  (footprint "test:C0603" (layer "F.Cu") (uuid "fp-c1") (at 15 25 90)
    (property "Reference" "C1" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "100n" (at 0 0 0) (layer "F.Fab"))
    (pad "1" smd rect (at -0.8 0 90) (size 0.9 0.8) (layers "F.Cu") (net 3 "/3v3") (uuid "c1-1"))
    (pad "2" smd rect (at 0.8 0 90) (size 0.9 0.8) (layers "F.Cu") (net 1 "GND") (uuid "c1-2"))
  )
  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts") (uuid "edge"))
  (segment (start 5 13.095) (end 35 13.095) (width 0.2) (layer "F.Cu") (net 2) (uuid "seg-1"))
  (segment (start 35 13.095) (end 35 14.6) (width 0.2) (layer "B.Cu") (net 2) (uuid "seg-2"))
  (via (at 35 13.095) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "via-1"))
  (via (at 2 2) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "via-gnd"))
  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "zone-gnd") (priority 0)
    (polygon (pts (xy 0.5 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 0.5 29.5)))
    (filled_polygon (layer "B.Cu") (pts (xy 0.5 0.5) (xy 19 0.5) (xy 19 29.5) (xy 0.5 29.5)))
    (filled_polygon (layer "B.Cu") (pts (xy 21 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 21 29.5))))
  (zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "zone-gnd-f") (priority 0)
    (polygon (pts (xy 33 13.65) (xy 37 13.65) (xy 37 18) (xy 33 18)))
    (filled_polygon (layer "F.Cu") (pts (xy 33 13.65) (xy 37 13.65) (xy 37 18) (xy 33 18))))
)
"""


@pytest.fixture()
def board_path(tmp_path: Path) -> Path:
    p = tmp_path / "t.kicad_pcb"
    p.write_text(BOARD)
    return p


def test_sexpr_roundtrip_and_quotes():
    n = sexpr.parse('(a "x y" (b 1 2) (c "q\\"uote"))')
    assert n[0] == "a" and n[1] == "x y" and isinstance(n[1], sexpr.QStr)
    assert sexpr.child(n, "b") == ["b", "1", "2"]
    assert sexpr.value(n, "c") == 'q"uote'


def test_arc_points_passes_through_mid():
    pts = arc_points((1, 0), (0, 1), (-1, 0))
    assert pts[0] == pytest.approx((1, 0)) and pts[-1] == pytest.approx((-1, 0))
    assert all(math.hypot(x, y) == pytest.approx(1, abs=1e-9) for x, y in pts)
    assert any(y > 0.99 for _, y in pts)  # goes over the top, not the bottom


def test_short_name_and_farads():
    assert short_name("/DAC/BCK") == "BCK"
    assert short_name("Net-(U7-XTALIN{slash}MCLK)") == "XTALIN/MCLK"
    assert short_name("Net-(C62-Pad2)") == ""
    assert parse_farads("100n") == pytest.approx(1e-7)
    assert parse_farads("4u7") == pytest.approx(4.7e-6)
    assert parse_farads("1uF/10V") == pytest.approx(1e-6)
    assert parse_farads("~") is None


def test_load_board(board_path: Path):
    b = load_board(board_path)
    assert b.copper_layers == ["F.Cu", "B.Cu"]
    assert b.outline.area == pytest.approx(1200, rel=1e-3)
    u1 = b.footprint("U1")
    assert u1 is not None and len(u1.pads) == 6
    pad1 = next(p for p in u1.pads if p.number == "1")
    assert pad1.at == pytest.approx((5, 13.095))
    assert pad1.net == "Net-(U1-XTALOUT)"
    assert sum(p.area for p in b.zones[0].fills["B.Cu"]) == pytest.approx(18.5 * 29 + 18.5 * 29)


def test_footprint_rotation(board_path: Path):
    c1 = load_board(board_path).footprint("C1")
    p1 = next(p for p in c1.pads if p.number == "1")
    # pad at local (-0.8, 0) rotated 90 deg CCW on screen (y down) lands above the centre
    assert p1.at == pytest.approx((15, 25.8))


def test_roles(board_path: Path):
    r = infer_roles(load_board(board_path))
    assert r["GND"].role == "ground"
    assert r["Net-(U1-XTALOUT)"].role == "clock"
    assert r["/3v3"].role == "power"


def test_checks_find_the_slot_and_the_lonely_via(board_path: Path):
    _, res = analyse(board_path)
    assert not res["errors"]
    by_check = {f["check"]: f for f in res["findings"]}
    gap = by_check["return_gap"]
    assert gap["nets"] == ["Net-(U1-XTALOUT)"]
    assert gap["metric_value"] == pytest.approx(2.0, abs=0.05)  # the 2 mm slot
    via = by_check["return_via"]
    # the only ground via on the board misses the F.Cu pour, so nothing joins the two planes
    assert via["metric_value"] == 99.0 and "No ground via joins them" in via["explanation"]
    assert res["stackup"]["status"] == "two_layer_default"
    places = [f["place"] for f in res["findings"]]
    assert places == sorted(places)


def test_no_gap_without_slot(tmp_path: Path):
    solid = BOARD.replace(
        '(filled_polygon (layer "B.Cu") (pts (xy 0.5 0.5) (xy 19 0.5) (xy 19 29.5) (xy 0.5 29.5)))\n'
        '    (filled_polygon (layer "B.Cu") (pts (xy 21 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 21 29.5)))',
        '(filled_polygon (layer "B.Cu") (pts (xy 0.5 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 0.5 29.5)))',
    )
    assert solid != BOARD
    p = tmp_path / "s.kicad_pcb"
    p.write_text(solid)
    _, res = analyse(p)
    assert not [f for f in res["findings"] if f["check"] == "return_gap"]


def _with_fill(tmp_path: Path, fills: str, name: str = "v.kicad_pcb") -> Path:
    """The test board with the GND B.Cu fill replaced by ``fills`` (filled_polygon / zone text)."""
    old = (
        '  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "zone-gnd") (priority 0)\n'
        '    (polygon (pts (xy 0.5 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 0.5 29.5)))\n'
        '    (filled_polygon (layer "B.Cu") (pts (xy 0.5 0.5) (xy 19 0.5) (xy 19 29.5) (xy 0.5 29.5)))\n'
        '    (filled_polygon (layer "B.Cu") (pts (xy 21 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 21 29.5))))\n'
    )
    assert old in BOARD
    p = tmp_path / name
    p.write_text(BOARD.replace(old, fills))
    return p


def _gap(res):
    return [f for f in res["findings"] if f["check"] == "return_gap"]


def test_a_thin_slot_under_4_mm2_is_still_a_gap(tmp_path: Path):
    """A 0.3 x 10 mm slot (3 mm²) is long, not an antipad: the trace crossing it is reported."""
    slot = (
        '  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "zone-gnd") (priority 0)\n'
        '    (polygon (pts (xy 0.5 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 0.5 29.5)))\n'
        '    (filled_polygon (layer "B.Cu") (pts (xy 0.5 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 0.5 29.5)\n'
        '      (xy 0.5 0.5) (xy 20 8) (xy 20 18) (xy 20.3 18) (xy 20.3 8) (xy 20 8) (xy 0.5 0.5))))\n'
    )
    _, res = analyse(_with_fill(tmp_path, slot))
    g = _gap(res)
    assert g and g[0]["metric_value"] == pytest.approx(0.3, abs=0.05)
    # a compact antipad-sized hole of the same area is not
    pad = slot.replace("(xy 20 8) (xy 20 18) (xy 20.3 18) (xy 20.3 8) (xy 20 8)", "(xy 19.4 12.4) (xy 19.4 13.8) (xy 20.6 13.8) (xy 20.6 12.4) (xy 19.4 12.4)")
    _, res = analyse(_with_fill(tmp_path, pad, "w.kicad_pcb"))
    assert not _gap(res)


def test_a_trace_hanging_over_the_plane_edge_counts(tmp_path: Path):
    """The centreline is on copper, but one edge of the trace runs 0.05 mm past the plane edge."""
    edge = (
        '  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "zone-gnd") (priority 0)\n'
        '    (polygon (pts (xy 0.5 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 0.5 29.5)))\n'
        '    (filled_polygon (layer "B.Cu") (pts (xy 0.5 13.045) (xy 39.5 13.045) (xy 39.5 29.5) (xy 0.5 29.5))))\n'
    )
    _, res = analyse(_with_fill(tmp_path, edge))
    g = _gap(res)
    assert g, "the trace's outline is off the plane along its whole length"
    assert g[0]["metric_value"] > 20


def test_a_change_of_reference_net_is_reported_without_a_gap(tmp_path: Path):
    """GND under the left half, 3v3 under the right, abutting: no gap, but the return current
    has to change planes."""
    split = (
        '  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "zone-gnd") (priority 0)\n'
        '    (polygon (pts (xy 0.5 0.5) (xy 20 0.5) (xy 20 29.5) (xy 0.5 29.5)))\n'
        '    (filled_polygon (layer "B.Cu") (pts (xy 0.5 0.5) (xy 20 0.5) (xy 20 29.5) (xy 0.5 29.5))))\n'
        '  (zone (net 3) (net_name "/3v3") (layer "B.Cu") (uuid "zone-3v3") (priority 0)\n'
        '    (polygon (pts (xy 20 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 20 29.5)))\n'
        '    (filled_polygon (layer "B.Cu") (pts (xy 20 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 20 29.5))))\n'
    )
    _, res = analyse(_with_fill(tmp_path, split))
    g = _gap(res)
    assert len(g) == 1
    f = g[0]
    assert "changes reference" in f["title"]
    rc = f["extra"]["reference_change"]
    assert (rc["from"], rc["to"]) == ("GND", "3v3")
    assert f["extra"]["gap_mm"] == 0
    assert abs(rc["at"][0] - 20) < 0.5
    assert f["metric_value"] == 2.0 and "counts the reference change as 2 mm over a gap." in f["explanation"]
    # with a gap as well, the figure of the finding is more than the length in the text, and the text says why
    f, = _gap(analyse(_with_fill(tmp_path, split.replace("xy 20 0.5) (xy 39.5", "xy 21 0.5) (xy 39.5").replace("(xy 20 29.5)))\n    (filled_polygon", "(xy 21 29.5)))\n    (filled_polygon")
                                 .replace("(xy 39.5 29.5) (xy 20 29.5)", "(xy 39.5 29.5) (xy 21 29.5)"), "both.kicad_pcb"))[1])
    gap = f["extra"]["gap_mm"]
    assert gap > 0.5 and f["metric_value"] == pytest.approx(gap + 2, abs=2e-3) and "plus 2 mm counted" in f["metric_name"]
    assert f"{gap:.2f} mm of" in f["explanation"] and f"on top of the {gap:.2f} mm: {f['metric_value']:.2f} mm in all" in f["explanation"]


def _decap_titles(tmp_path: Path, text: str) -> list[str]:
    p = tmp_path / "d.kicad_pcb"
    p.write_text(text)
    _, res = analyse(p)
    return [f["title"] for f in res["findings"] if f["check"] == "edge_decap" and f["key"].startswith("decap:")]


def test_decap_to_the_chips_own_ground_counts(tmp_path: Path):
    # U1's ground pin sits on -10v (an inverting converter). C1 (3v3 to GND) is far away;
    # C2 (3v3 to -10v) sits right at the chip and is its real decoupling cap.
    text = BOARD.replace('(net 3 "/3v3")\n  (footprint', '(net 3 "/3v3")\n  (net 4 "/-10v")\n  (footprint', 1)
    text = text.replace('(net 1 "GND") (pinfunction "GND")', '(net 4 "/-10v") (pinfunction "GND")')
    text = text.replace('(uuid "fp-c1") (at 15 25 90)', '(uuid "fp-c1") (at 38 28 90)')
    assert any("U1.VDD" in t for t in _decap_titles(tmp_path, text))
    c2 = """  (footprint "test:C0603" (layer "F.Cu") (uuid "fp-c2") (at 7 17 0)
    (property "Reference" "C2" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "100n" (at 0 0 0) (layer "F.Fab"))
    (pad "1" smd rect (at -0.8 0 0) (size 0.9 0.8) (layers "F.Cu") (net 3 "/3v3") (uuid "c2-1"))
    (pad "2" smd rect (at 0.8 0 0) (size 0.9 0.8) (layers "F.Cu") (net 4 "/-10v") (uuid "c2-2"))
  )
  (gr_rect"""
    assert not _decap_titles(tmp_path, text.replace("  (gr_rect", c2, 1))


def test_auto_net_named_after_a_passive_pin_gets_its_part():
    from emc_advisor.analysis import build_context
    from emc_advisor.project import Setup
    import tempfile
    text = BOARD.replace("Net-(U1-XTALOUT)", "Net-(D3-K)")
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "n.kicad_pcb"
        p.write_text(text)
        ctx = build_context(load_board(p), Setup())[0]
    assert ctx.name("Net-(D3-K)") == "U1.XTALOUT"
    assert ctx.name("Net-(U1-XTALOUT)") == "XTALOUT"


def test_a_folder_opens_the_board_not_the_advisors_copy(tmp_path: Path):
    from emc_advisor.analysis import resolve_board_path
    for stem in ("boardx", "boardx-emc"):
        (tmp_path / f"{stem}.kicad_pcb").write_text(BOARD)
        (tmp_path / f"{stem}.kicad_pro").write_text("{}")
    assert resolve_board_path(tmp_path).name == "boardx.kicad_pcb"


def test_unnamed_rail_that_only_feeds_power_pins_is_power(tmp_path: Path):
    # a supply behind a ferrite often keeps KiCad's auto name (Net-(C41-Pad1)); its pour is a plane
    text = BOARD.replace('(net 3 "/3v3")', '(net 3 "Net-(C1-Pad1)")')
    text = text.replace('(pad "4" smd rect (at 0 1.905 0) (size 1.5 0.6) (layers "F.Cu") (net 0 "")',
                        '(pad "4" smd rect (at 0 1.905 0) (size 1.5 0.6) (layers "F.Cu") (net 3 "Net-(C1-Pad1)") (pinfunction "VDDQ") (pintype "power_in")')
    p = tmp_path / "r.kicad_pcb"
    p.write_text(text)
    assert infer_roles(load_board(p))["Net-(C1-Pad1)"].role == "power"
    # one power pin alone is not enough to call an unnamed net a rail
    p.write_text(BOARD.replace('(net 3 "/3v3")', '(net 3 "Net-(C1-Pad1)")'))
    assert infer_roles(load_board(p))["Net-(C1-Pad1)"].role != "power"


def test_stitching_cap_spot_and_existing_cap(board_path: Path):
    from emc_advisor.analysis import build_context
    from emc_advisor.checks import _stitch_cap
    from emc_advisor.project import Setup
    ctx = build_context(load_board(board_path), Setup())[0]
    net = "Net-(U1-XTALOUT)"
    # C1 (100n, 3v3-GND) sits at (15, 25): it bridges a change right next to it ...
    near = _stitch_cap(ctx, net, {"GND"}, {"/3v3"}, (15, 26))
    assert near["near"][1] == "C1"
    # ... but not one 10 mm away, where a cap is suggested instead
    far = _stitch_cap(ctx, net, {"/3v3"}, {"GND"}, (15, 40))
    assert far["near"] is None and far["nearest"][1] == "C1" and far["spot"]
    # only power <-> ground changes get the suggestion
    assert _stitch_cap(ctx, net, {"GND"}, {"GND"}, (15, 26)) is None


def test_parts_options_and_picked_via_size(tmp_path):
    from emc_advisor.fixes import design_rules
    from emc_advisor.parts import cap_label, cap_options, via_options
    from emc_advisor.project import Setup, save_setup

    p = tmp_path / "b.kicad_pcb"
    p.write_text(BOARD)
    b = load_board(p)
    base = design_rules(b)
    opts = via_options(b, base)
    assert any(o["default"] for o in opts)
    (tmp_path / "b.kicad_sch").write_text('(kicad_sch (symbol (lib_id "proj:C_100nF_0402")))')
    (tmp_path / "proj.kicad_sym").write_text(
        '(kicad_symbol_lib (symbol "C_100nF_0402" (property "Value" "100nF") (property "Footprint" "proj:C_0402"))'
        ' (symbol "R_10k" (property "Value" "10k")))')
    (tmp_path / "sym-lib-table").write_text('(sym_lib_table (lib (name "proj")(type "KiCad")(uri "${KIPRJMOD}/proj.kicad_sym")(options "")(descr "")))')
    caps = cap_options(b)
    top = caps[0]
    assert top["lib_id"] == "proj:C_100nF_0402" and top["suits"] and top["used"] == 1
    assert not any(c["lib_id"].endswith("R_10k") for c in caps)
    assert cap_label(top) == "100nF, proj:C_100nF_0402" and "10–100 nF" in cap_label(None)
    s = Setup()
    s.parts = {"gnd_via": {"size": 0.8, "drill": 0.4}}
    save_setup(p, s)
    r = design_rules(load_board(p))
    assert (r.via_size, r.via_drill) == (0.8, 0.4) and "picked" in r.source
    assert (design_rules(load_board(p), use_pick=False).via_size) == base.via_size
