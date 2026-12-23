"""Plane pieces: what is joined on a layer, and what ties it to the rest of its net."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from emc_advisor.board import load_board
from emc_advisor.board_view import board_geometry
from emc_advisor.planes import N_COLOURS, PlanePieces
from emc_advisor.roles import infer_roles

from .test_core import BOARD
from .test_server_state import client, drc  # noqa: F401  (fixtures)


def _pieces(tmp_path: Path, extra: str = "", text: str = BOARD) -> PlanePieces:
    """BOARD: GND fills B.Cu left (one via, at 2,2) and right (no via) of a 2 mm slot at x = 19..21."""
    p = tmp_path / "p.kicad_pcb"
    p.write_text(text.replace("  (gr_rect", extra + "  (gr_rect"))
    b = load_board(p)
    return PlanePieces(b, {n: r.role for n, r in infer_roles(b).items()})


def _gnd(pp: PlanePieces, layer: str = "B.Cu") -> tuple[dict, list[dict]]:
    d = pp.layer(layer)
    return next(n for n in d["nets"] if n["net"] == "GND"), [p for p in d["pieces"] if p["net"] == "GND"]


def _seg(a, b, net=1, layer="B.Cu", width=0.2) -> str:
    return f'  (segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {width}) (layer "{layer}") (net {net}) (uuid "s-{a}-{b}"))\n'


def _via(x, y, net=1) -> str:
    return f'  (via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {net}) (uuid "v-{x}-{y}"))\n'


def _zone(name, layer, rings, x0, y0, x1, y1, net=1) -> str:
    fills = "".join(f'(filled_polygon (layer "{layer}") (pts {" ".join(f"(xy {x} {y})" for x, y in r)}))' for r in rings)
    return (f'  (zone (net {net}) (net_name "{"GND" if net == 1 else "/3v3"}") (layer "{layer}") (uuid "{name}") (priority 5)'
            f' (polygon (pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))) {fills})\n')


def test_a_slot_makes_two_pieces_and_a_thin_track_joins_them(tmp_path):
    row, ps = _gnd(_pieces(tmp_path))
    assert row["pieces"] == 2 and [p["area"] for p in ps] == [536.5, 536.5] and row["largest"] == 0.5
    row, ps = _gnd(_pieces(tmp_path, _seg((18, 5), (22, 5))))
    assert row["pieces"] == 1 and row["largest"] == 1.0 and ps[0]["area"] == 1073.0
    assert len(ps[0]["fills"]) == 2 and len(ps[0]["tracks"]) == 1


def test_only_this_net_and_layer_join(tmp_path):
    for other in (_seg((18, 5), (22, 5), net=3), _seg((18, 5), (22, 5), layer="F.Cu"), _seg((18, 5), (20.5, 5))):
        assert _gnd(_pieces(tmp_path, other))[0]["pieces"] == 2


def test_an_arc_track_joins_where_its_chord_would_not(tmp_path):
    # both ends lie in the left piece; only the bulge of the arc reaches the right one
    arc = '  (arc (start 18.8 4) (mid 21.3 6.5) (end 18.8 9) (width 0.2) (layer "B.Cu") (net 1) (uuid "arc-1"))\n'
    assert _gnd(_pieces(tmp_path, arc))[0]["pieces"] == 1


def test_rounding_gaps_join_and_clearances_do_not(tmp_path):
    for x, n in ((19.001, 1), (19.005, 1), (19.1, 2)):
        text = BOARD.replace("(xy 21 0.5)", f"(xy {x} 0.5)").replace("(xy 21 29.5)", f"(xy {x} 29.5)")
        assert _gnd(_pieces(tmp_path, text=text))[0]["pieces"] == n


def test_overlapping_fills_are_counted_once(tmp_path):
    over = _zone("z-over", "B.Cu", [[(1, 1), (11, 1), (11, 11), (1, 11)]], 1, 1, 11, 11)
    row, ps = _gnd(_pieces(tmp_path, over))
    assert row["pieces"] == 2 and row["area"] == 1073.0


def test_a_tie_must_lead_to_copper_of_the_net_on_another_layer(tmp_path):
    _, ps = _gnd(_pieces(tmp_path, _via(10, 10) + _via(12, 10, net=3)))
    assert sum(p["ties"] for p in ps) == 0  # GND vias that end in nothing, and a via of another net
    _, ps = _gnd(_pieces(tmp_path, _via(10, 10) + _seg((10, 10), (12, 10), layer="F.Cu")))
    left = next(p for p in ps if p["bbox"][0] < 1)
    assert left["ties"] == 1 and left["tie_at"] == [[10, 10]]
    _, ps = _gnd(_pieces(tmp_path, _via(36, 17)))  # into the F.Cu pour
    assert next(p for p in ps if p["bbox"][0] > 20)["ties"] == 1


def test_a_tie_can_touch_a_joined_track_instead_of_the_pour(tmp_path):
    extra = _seg((18, 5), (20, 5)) + _via(20, 5) + _seg((20, 5), (20, 7), layer="F.Cu")
    _, ps = _gnd(_pieces(tmp_path, extra))
    assert next(p for p in ps if p["bbox"][0] < 1)["ties"] == 1


def _pad(ref, x, y, size=2.4, kind="thru_hole circle", drill="(drill 1) ", layers="*.Cu") -> str:
    return (f'  (footprint "test:Pin" (layer "F.Cu") (uuid "fp-{ref}") (at {x} {y}) (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))\n'
            f'    (pad "1" {kind} (at 0 0) (size {size} {size}) {drill}(layers "{layers}") (net 1 "GND") (uuid "{ref}-1")))\n')


def test_a_ring_joins_what_it_touches_and_is_named(tmp_path):
    row, ps = _gnd(_pieces(tmp_path, _pad("H1", 20, 20)))
    assert row["pieces"] == 1 and ps[0]["through"] == ["H1.1"] and ps[0]["ties"] == 0 and ps[0]["area"] == 1073.0
    _, ps = _gnd(_pieces(tmp_path, _pad("H1", 20, 20) + _seg((20, 20), (25, 20), layer="F.Cu")))
    assert ps[0]["ties"] == 1
    assert _gnd(_pieces(tmp_path, _pad("J1", 20, 20, kind="smd circle", drill="", layers="B.Cu")))[0]["pieces"] == 1
    assert _gnd(_pieces(tmp_path, _pad("J1", 20, 20, kind="smd circle", drill="", layers="F.Cu")))[0]["pieces"] == 2


def test_a_joint_by_ring_track_and_ring_names_both(tmp_path):
    # left piece - pin A - track - pin B - right piece; pin C only ends a stub
    extra = _pad("A", 18.6, 9, 1.0) + _pad("B", 21.4, 9, 1.0) + _seg((18.6, 9), (21.4, 9), width=0.2)
    assert _gnd(_pieces(tmp_path, extra))[1][0]["through"] == []  # the track touches both pieces itself
    apart = _pad("A", 19.4, 9, 1.0) + _pad("B", 20.6, 9, 1.0) + _seg((19.4, 9), (20.6, 9), width=0.2) + _pad("C", 30, 20, 1.0) + _seg((30, 20), (31, 20))
    row, ps = _gnd(_pieces(tmp_path, apart))
    assert row["pieces"] == 1 and ps[0]["through"] == ["A.1", "B.1"]


def test_a_stacked_via_leads_on():
    from types import SimpleNamespace as NS

    from shapely.geometry import box

    from emc_advisor.board import Via, Zone

    cu = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    plane = Zone("z", "GND", ["In2.Cu"], 0, False, box(0, 0, 10, 10), {"In2.Cu": [box(0, 0, 10, 10)]})
    low, up = Via("a", (5, 5), 0.4, 0.2, ("In1.Cu", "In2.Cu"), "GND"), Via("b", (5, 5), 0.4, 0.2, ("F.Cu", "In1.Cu"), "GND")
    for vias, ties in (([low], 0), ([low, up], 1)):
        b = NS(copper_layers=cu, zones=[plane], tracks=[], vias=vias, pads=[], footprints=[], outline=box(0, 0, 10, 10))
        assert PlanePieces(b, {"GND": "ground"}).layer("In2.Cu")["pieces"][0]["ties"] == ties


def test_small_pieces_are_only_counted(tmp_path):
    z = _zone("z-small", "F.Cu", [[(10, 2), (12, 2), (12, 4), (10, 4)]], 10, 2, 12, 4)
    row, ps = _gnd(_pieces(tmp_path, z), "F.Cu")
    assert (row["pieces"], row["smaller"], len(ps)) == (1, 1, 1)
    assert ps[0]["share"] == pytest.approx(17.4 / 21.4, abs=1e-4)  # of all the net's pour there


def test_an_unfilled_zone_is_said_not_counted(tmp_path):
    bare = BOARD[: BOARD.index("    (filled_polygon")] + ")\n)\n"
    row, ps = _gnd(_pieces(tmp_path, text=bare))
    assert row["filled"] is False and "pieces" not in row and ps == []
    # one of the net's two zones on the layer has no fill: the count would be wrong too
    pin = _via(30, 25, net=3) + _via(20, 25)
    half = BOARD.replace('(filled_polygon (layer "F.Cu")', '(was_filled (layer "F.Cu")') + ""
    z = _zone("z-ok", "F.Cu", [[(8, 2), (18, 2), (18, 9), (8, 9)]], 8, 2, 18, 9)
    big = half.replace("(xy 33 13.65) (xy 37 13.65) (xy 37 18) (xy 33 18)", "(xy 22 15) (xy 39 15) (xy 39 29) (xy 22 29)", 1)
    row, ps = _gnd(_pieces(tmp_path, z + pin + _via(25, 20), text=big), "F.Cu")
    assert row["filled"] is False and ps == []


def test_other_nets_count_only_when_large(tmp_path):
    zones = (_zone("a", "F.Cu", [[(6, 16), (12, 16), (12, 28), (6, 28)]], 6, 16, 12, 28, net=3))
    p = tmp_path / "p.kicad_pcb"
    p.write_text(BOARD.replace("  (gr_rect", zones + "  (gr_rect"))
    b = load_board(p)
    names = lambda roles: [n["net"] for n in PlanePieces(b, roles).layer("F.Cu")["nets"]]  # noqa: E731
    assert names({"GND": "ground", "/3v3": "power"}) == ["/3v3", "GND"]
    assert names({"GND": "ground"}) == ["GND"]  # 72 of 1200 mm²


def test_indices_match_the_drawn_lists_and_neighbours_differ_in_colour(tmp_path):
    pp = _pieces(tmp_path, _seg((18, 5), (22, 5)) + _zone("z3", "B.Cu", [[(19.2, 10), (20.8, 10), (20.8, 28), (19.2, 28)]], 19.2, 10, 20.8, 28, net=3))
    geom = board_geometry(pp.board)
    d = pp.layer("B.Cu")
    for p in d["pieces"]:
        for i in p["fills"]:
            assert geom["nets"][geom["layers"]["B.Cu"]["zones"][i]["n"]] == p["net"]
        for i in p["tracks"]:
            assert geom["layers"]["B.Cu"]["tracks"][i]["u"] == "s-(18, 5)-(22, 5)"
    assert {p["net"] for p in d["pieces"]} == {"GND", "/3v3"} and len({p["colour"] for p in d["pieces"]}) == 2


def test_links_to_other_nets_are_listed(tmp_path):
    r = ('  (footprint "Resistor_SMD:R_0402" (layer "F.Cu") (uuid "fp-r") (at 25 5) (property "Reference" "R9" (at 0 0 0) (layer "F.SilkS"))\n'
         '    (property "Value" "0R" (at 0 0 0) (layer "F.Fab"))\n'
         '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND") (uuid "r-1"))\n'
         '    (pad "2" smd rect (at 1 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "/3v3") (uuid "r-2")))\n')
    row, _ = _gnd(_pieces(tmp_path, r))
    assert row["links"] == [{"ref": "R9", "kind": "0R", "nets": ["/3v3"]}]


def test_the_colours_of_the_web_view_are_as_many_as_here():
    src = (Path(__file__).parent.parent / "web" / "src" / "copper.ts").read_text()
    line = next(l for l in src.splitlines() if l.startswith("export const PIECE_COLORS"))
    assert line.count('"#') == N_COLOURS


# ---- the server ---------------------------------------------------------------------------------------


def test_the_server_works_them_out_once_and_again_after_a_save(client):  # noqa: F811
    from emc_advisor import server

    assert server.state._pieces is None  # opening a board does not wait for them
    a = client.get("/api/planes/pieces").json()
    kept = server.state._pieces[1]
    assert a["sha1"] == client.get("/api/status").json()["sha1"] and len(a["layers"]["B.Cu"]["pieces"]) == 2
    client.get("/api/planes/pieces")
    assert server.state._pieces[1] is kept
    client.board.write_text(client.board.read_text().replace("  (gr_rect", _seg((18, 5), (22, 5)) + "  (gr_rect"))
    client.post("/api/reanalyse").raise_for_status()
    b = client.get("/api/planes/pieces").json()
    assert b["sha1"] != a["sha1"] and len(b["layers"]["B.Cu"]["pieces"]) == 1


def test_a_corrected_role_changes_which_nets_are_shown(client):  # noqa: F811
    nets = lambda: [n["net"] for n in client.get("/api/planes/pieces").json()["layers"]["F.Cu"]["nets"]]  # noqa: E731
    assert nets() == ["GND"]
    client.post("/api/setup", json={"roles": {"GND": "analog"}}).raise_for_status()
    assert nets() == []


def test_a_window_showing_another_board_is_refused(client):  # noqa: F811
    assert client.get("/api/planes/pieces", headers={"X-Board": "/other.kicad_pcb"}).status_code == 412


# ---- real boards: EMC_TEST_BOARDS=<folder with one folder per board> -------------------------------------
# The numbers were checked against KiCad 9's own polygon engine (fills, tracks, pads and vias of the net merged on the layer).

BOARDS = os.environ.get("EMC_TEST_BOARDS")


@pytest.mark.skipif(not BOARDS, reason="EMC_TEST_BOARDS is not set")
@pytest.mark.parametrize("slug, layer, pieces, largest, some", [
    ("ulx3s", "In2.Cu", 18, 0.715, [((98.5, 79.4, 121.5, 80.2), 14.28, 1), ((149.4, 90.5, 183.7, 101.8), 239.93, 8)]),
    ("ulx3s", "F.Cu", 5, 0.981, []),
    ("hackrf-one", "In1.Cu", 1, 1.0, []),
    ("esp32-poe", "In1.Cu", 2, 0.987, [((102.2, 102.8, 110.5, 104.3), 7.32, 1)]),
    ("usb2speakon", "In1.Cu", 2, 0.952, [((137.6, 104.6, 140.3, 111.9), 11.22, 1)]),
])
def test_real_boards(slug, layer, pieces, largest, some):
    b = load_board(next(p for p in sorted((Path(BOARDS) / slug).glob("*.kicad_pcb")) if not p.stem.endswith("-emc")))
    row, ps = _gnd(PlanePieces(b, {n: r.role for n, r in infer_roles(b).items()}), layer)
    assert row["pieces"] == pieces and row["largest"] == pytest.approx(largest, abs=0.001)
    for bbox, area, ties in some:
        p = next(p for p in ps if p["bbox"] == pytest.approx(bbox, abs=0.06))
        assert p["area"] == pytest.approx(area, abs=0.05) and p["ties"] == ties
