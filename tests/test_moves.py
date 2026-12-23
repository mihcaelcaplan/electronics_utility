"""Release 5: trace moves and plane pull-backs keep topology and clearance."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
import shapely
from shapely.geometry import LineString, Point, box
from shapely.ops import unary_union

from emc_advisor.analysis import build_context
from emc_advisor.board import load_board
from emc_advisor.fixes import Placer, design_rules
from emc_advisor.moves import Mover
from emc_advisor.project import Setup
from emc_advisor.writer import edit_segments, undo_segments

from .test_core import BOARD
from .test_fab_rules import cli

# a free-ended 3v3 trace: horizontal, 45°, horizontal
WIGGLE = """  (segment (start 8 5) (end 15 5) (width 0.25) (layer "F.Cu") (net 3) (uuid "w-1"))
  (segment (start 15 5) (end 20 10) (width 0.25) (layer "F.Cu") (net 3) (uuid "w-2"))
  (segment (start 20 10) (end 30 10) (width 0.25) (layer "F.Cu") (net 3) (uuid "w-3"))
"""
# another net's trace parallel to w-3, 1 mm above it
OTHER = """  (segment (start 20 9) (end 30 9) (width 0.25) (layer "F.Cu") (net 2) (uuid "o-1"))
"""


def _mover(tmp_path: Path, text: str) -> tuple[Mover, object]:
    p = tmp_path / "t.kicad_pcb"
    p.write_text(text)
    b = load_board(p)
    ctx = build_context(b, Setup())[0]
    return Mover(ctx, Placer(ctx, design_rules(b))), b


def _ang(p, q):
    return math.degrees(math.atan2(q[1] - p[1], q[0] - p[0]))


def test_middle_segment_moves_and_neighbours_keep_their_angles(tmp_path: Path):
    m, b = _mover(tmp_path, BOARD.replace("  (gr_rect", WIGGLE + "  (gr_rect"))
    mv = m.plan_track("w-2", (17.5, 7.5), (18.2, 6.8), [], "t1")  # drag up-right, off the 45° line
    assert abs(mv.offset) == pytest.approx(math.hypot(0.7, 0.7), abs=0.03)
    segs = {e.uuid: e for e in mv.seg_edits}
    w1, w2, w3 = segs["w-1"], segs["w-2"], segs["w-3"]
    assert _ang(w1.start, w1.end) == pytest.approx(0, abs=1e-6)  # still horizontal
    assert _ang(w3.start, w3.end) == pytest.approx(0, abs=1e-6)
    assert _ang(w2.start, w2.end) == pytest.approx(45, abs=1e-6)  # still 45°
    assert w1.end == w2.start and w2.end == w3.start  # still joined, exactly
    assert w1.start == (8, 5) and w3.end == (30, 10)  # far ends untouched
    assert not mv.new_segs


def test_anchored_ends_get_a_jog_and_stay_on_their_pad_and_via(tmp_path: Path):
    m, b = _mover(tmp_path, BOARD)
    mv = m.plan_track("seg-1", (20, 13.095), (20, 14.0), [], "t2")
    poly = mv.after[0]
    assert poly[0] == pytest.approx([5, 13.095]) and poly[-1] == pytest.approx([35, 13.095])
    assert len(poly) == 4 and len(mv.new_segs) == 2  # seg-1 itself becomes the first jog
    assert abs(_ang(poly[0], poly[1])) == pytest.approx(45, abs=1e-6)


def test_snap_keeps_clearance_to_another_net(tmp_path: Path):
    m, b = _mover(tmp_path, BOARD.replace("  (gr_rect", WIGGLE + OTHER + "  (gr_rect"))
    mv = m.plan_track("w-3", (25, 10), (25, 9.0), [], "t3", push=False)  # dropped right onto the other net
    new = LineString(mv.after[0]).buffer(0.125)
    other = LineString([(20, 9), (30, 9)]).buffer(0.125)
    assert new.distance(other) >= 0.2 - 1e-3
    assert abs(mv.offset) < 1.0 and "snapped" in mv.note


def test_no_new_connection_is_made(tmp_path: Path):
    # a 3v3 via just above w-3: moving onto it would join copper that was apart
    via = '  (via (at 25 11) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 3) (uuid "v-3"))\n'
    m, _ = _mover(tmp_path, BOARD.replace("  (gr_rect", WIGGLE + via + "  (gr_rect"))
    mv = m.plan_track("w-3", (25, 10), (25, 11), [], "t6")
    assert not LineString(mv.after[0]).buffer(0.125).intersects(Point(25, 11).buffer(0.3))


def test_plane_edge_pulls_back_only_and_keeps_pads_covered(tmp_path: Path):
    m, b = _mover(tmp_path, BOARD)
    # zone-gnd outline: (0.5,0.5) (39.5,0.5) (39.5,29.5) (0.5,29.5); edge 2 is the top... find the left edge
    ring = list(b.zones[0].outline.exterior.coords)
    left = next(i for i in range(4) if ring[i][0] == ring[i + 1][0] == 0.5)
    with pytest.raises(ValueError, match="pulled back"):
        m.plan_zone("zone-gnd", left, (0.5, 15), (-1, 15), [], "z1")
    mv = m.plan_zone("zone-gnd", left, (0.5, 15), (3, 15), [], "z2")
    assert 0 < mv.offset <= 2.5
    xs = [x for x, _ in mv.zone.outline]
    assert min(xs) == pytest.approx(0.5 + mv.offset)
    # the GND via at (2, 2) keeps its copper on B.Cu: the pull-back stops short of it
    assert min(xs) <= 2 - 0.3 + 1e-6


def test_segment_edit_round_trip():
    text = BOARD.replace("  (gr_rect", WIGGLE + "  (gr_rect")
    from emc_advisor.moves import NewSeg, SegEdit

    new, rec = edit_segments(text, [SegEdit("w-2", (15.5, 4.5), (20.5, 9.5))], [NewSeg((1, 1), (2, 1), 0.2, "F.Cu", "/3v3", "x")], "t")
    assert "(start 15.5 4.5) (end 20.5 9.5)" in new and len(rec["added"]) == 1
    back, skipped = undo_segments(new, rec)
    assert back == text and not skipped


def test_keyhole_ring_keeps_the_area():
    from shapely.geometry import Polygon

    from emc_advisor.fixes import keyhole

    poly = box(0, 0, 10, 10).difference(Point(3, 3).buffer(1)).difference(Point(7, 7).buffer(1.5))
    ring = keyhole(poly)
    assert ring[0] == ring[-1]
    assert Polygon(ring).buffer(0).area == pytest.approx(poly.area, rel=1e-3)


# ---- other nets' pours give way to a moved trace ------------------------------------------------

POUR = BOARD.replace('''  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "zone-gnd") (priority 0)''', '''  (segment (start 29 10.2) (end 31 10.2) (width 0.25) (layer "B.Cu") (net 3) (uuid "p-1"))
  (via (at 22 9.3) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1) (uuid "v-a"))
  (via (at 38 9.3) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1) (uuid "v-b"))
  (zone (net 1) (net_name "GND") (layers "F.Cu" "B.Cu") (uuid "zone-strip") (priority 1)
    (connect_pads (clearance 0.3))
    (polygon (pts (xy 21 9) (xy 39 9) (xy 39 9.6) (xy 21 9.6)))
    (filled_polygon (layer "F.Cu") (pts (xy 21 9) (xy 39 9) (xy 39 9.6) (xy 21 9.6)))
    (filled_polygon (layer "B.Cu") (pts (xy 21 9) (xy 39 9) (xy 39 9.6) (xy 21 9.6))))
  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "zone-gnd") (priority 0)''').replace(
    '''    (filled_polygon (layer "B.Cu") (pts (xy 21 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 21 29.5))))''', "  )")  # keep the strip alone


def test_a_pour_of_another_net_is_cut_back_not_a_wall(tmp_path: Path):
    from emc_advisor.moves import merged_zone_edits
    from emc_advisor.writer import apply_zone_edits

    m, b = _mover(tmp_path, POUR)
    mv = m.plan_track("p-1", (30, 10.2), (30, 9.7), [], "c1")  # 0.5 mm toward the GND strip
    assert mv.offset == pytest.approx(-0.5, abs=1e-6)  # not refused, not snapped away
    assert [c.zone_uuid for c in mv.fill_cuts] == ["zone-strip"] and mv.fill_cuts[0].layer == "B.Cu"
    assert "GND pour cut back" in mv.note
    (e,) = merged_zone_edits(b, [mv])
    assert e.outline == []  # the outline stays; only the fill changes
    new = unary_union([shapely.Polygon(r).buffer(0) for r in [e.fill, *e.more_fills]])
    trace = LineString(mv.after[0]).buffer(0.125)
    assert new.distance(trace) >= 0.3  # the pour's own clearance, measured to the true arc
    text, _ = apply_zone_edits(POUR, [e])
    b2 = load_board(_write(tmp_path, text))
    z = next(z for z in b2.zones if z.uuid == "zone-strip")
    assert z.outline.area == pytest.approx(18 * 0.6)  # outline untouched
    assert sum(p.area for p in z.fills["F.Cu"]) == pytest.approx(18 * 0.6)  # other layer's fill kept
    assert sum(p.area for p in z.fills["B.Cu"]) < 18 * 0.6


def test_a_cut_that_splits_the_pour_is_refused(tmp_path: Path):
    m, _ = _mover(tmp_path, POUR)
    # straight through the strip: the two GND vias would lose their connection
    cuts, why = m._fill_cuts("B.Cu", "/3v3", [[(29, 9.3), (31, 9.3)]], 0.25, [])
    assert not cuts and "in two" in why
    # dragged all the way, the move snaps back to where the strip still joins both vias
    mv = m.plan_track("p-1", (30, 10.2), (30, 9.3), [], "c2")
    assert -0.9 < mv.offset < 0
    left = unary_union([p for p in next(z for z in load_board(_write(tmp_path, POUR)).zones if z.uuid == "zone-strip").fills["B.Cu"]])
    assert left.difference(unary_union([c.geom() for c in mv.fill_cuts])).geom_type == "Polygon"


def test_two_cuts_on_one_pour_merge(tmp_path: Path):
    from emc_advisor.moves import merged_zone_edits

    text = POUR.replace('''  (via (at 22 9.3)''', '''  (segment (start 33 10.2) (end 35 10.2) (width 0.25) (layer "B.Cu") (net 3) (uuid "p-2"))
  (via (at 22 9.3)''')
    m, b = _mover(tmp_path, text)
    a = m.plan_track("p-1", (30, 10.2), (30, 9.7), [], "c3")
    c = m.plan_track("p-2", (34, 10.2), (34, 9.7), [a], "c4")
    (e,) = merged_zone_edits(b, [a, c])
    new = unary_union([shapely.Polygon(r).buffer(0) for r in [e.fill, *e.more_fills]])
    for mv in (a, c):
        assert new.distance(LineString(mv.after[0]).buffer(0.125)) >= 0.3


def _write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "w.kicad_pcb"
    p.write_text(text)
    return p


def test_an_unfed_sliver_left_by_a_cut_is_dropped(tmp_path: Path):
    from emc_advisor.moves import merged_zone_edits

    # only the left via feeds the strip; cutting near the right end leaves an unfed tail
    text = POUR.replace('''  (via (at 38 9.3) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1) (uuid "v-b"))\n''', "")
    text = text.replace('''(segment (start 29 10.2) (end 31 10.2)''', '''(segment (start 36 10.2) (end 38 10.2)''')
    m, b = _mover(tmp_path, text)
    mv = m.plan_track("p-1", (37, 10.2), (37, 9.3), [], "c5")  # straight through the strip
    (e,) = merged_zone_edits(b, [mv])
    new = unary_union([shapely.Polygon(r).buffer(0) for r in [e.fill, *e.more_fills]])
    assert new.geom_type == "Polygon" and new.bounds[2] < 36  # the tail past the cut is gone


def test_rollback_reports_a_partial_undo_and_keeps_old_fill_off_edited_copper(tmp_path: Path):
    from fastapi.testclient import TestClient

    from emc_advisor import server
    from emc_advisor.drc import apply_moves_text
    from emc_advisor.project import load_setup, save_setup

    board = POUR.replace('''  (via (at 22 9.3)''', '''  (segment (start 33 10.2) (end 35 10.2) (width 0.25) (layer "B.Cu") (net 3) (uuid "p-2"))
  (via (at 22 9.3)''')
    m, b = _mover(tmp_path, board)
    p = _write(tmp_path, board)
    a = m.plan_track("p-1", (30, 10.2), (30, 9.7), [], "rb1")
    c2 = m.plan_track("p-2", (34, 10.2), (34, 9.7), [a], "rb2")
    text, recs, zone_rec, _ = apply_moves_text(board, b, [a, c2], "t")
    p.write_text(text)
    c = TestClient(server.app)
    assert c.post("/api/open", json={"path": str(p)}).status_code == 200
    setup = load_setup(p)
    setup.batches.append({"id": "b1", "target": "board", "group": "", "vias": [], "zones": zone_rec, "track_edits": recs,
                          "counts": {}, "findings": [], "held_back": [], "rolled_back": None, "at": 0})
    save_setup(p, setup)
    # you move that segment again in KiCad and save
    p.write_text(p.read_text().replace("(start 29 9.7)", "(start 29 9.65)"))
    c.post("/api/reanalyse", json={})
    r = c.post("/api/batch/rollback", json={"batch_id": "b1"})
    assert r.status_code == 200, r.text
    rb = r.json()["rollback"]
    assert rb["partial"] and rb["segments_left"] == ["p-1"] and rb["segments_restored"] == 1  # p-2 went back
    assert rb["zones_left"] == ["zone-strip"] and rb["zones_restored"] == 0  # old fill not put back over p-1
    assert '(start 33 10.2) (end 35 10.2)' in p.read_text()



# ---- push routing ---------------------------------------------------------------------------------

def test_push_moves_the_trace_in_the_way_and_keeps_clearance(tmp_path: Path):
    m, _ = _mover(tmp_path, BOARD.replace("  (gr_rect", WIGGLE + OTHER + "  (gr_rect"))
    mv = m.plan_track("w-3", (25, 10), (25, 9.3), [], "pu1")  # 0.7 mm toward o-1, which sits 1 mm away
    assert mv.offset == pytest.approx(-0.7, abs=1e-6)  # the drop is not snapped back
    assert "pushed 1 trace" in mv.note
    pushed = next(e for e in mv.seg_edits if e.uuid == "o-1")
    assert pushed.start[1] < 9 and pushed.end[1] < 9  # o-1 went up, out of the way
    w3 = LineString(mv.after[0]).buffer(0.125)
    o1 = LineString([pushed.start, pushed.end]).buffer(0.125)
    assert w3.distance(o1) >= 0.2 - 1e-4
    assert mv.after_w and len(mv.after_w) == len(mv.after)


def test_push_fades_out_with_distance(tmp_path: Path):
    far = """  (segment (start 20 7.5) (end 30 7.5) (width 0.25) (layer "F.Cu") (net 2) (uuid "o-2"))\n"""
    m, _ = _mover(tmp_path, BOARD.replace("  (gr_rect", WIGGLE + OTHER + far + "  (gr_rect"))
    mv = m.plan_track("w-3", (25, 10), (25, 9.5), [], "pu2")
    shift = {e.uuid: abs(e.start[1] - y) for e, y in ((e, {"o-1": 9.0, "o-2": 7.5}.get(e.uuid)) for e in mv.seg_edits) if y is not None}
    assert shift.get("o-1", 0) > shift.get("o-2", 0)  # the nearer trace moves more
    assert shift.get("o-2", 0) < 0.5 * 0.5  # 2.25 mm away (9 widths): a small nudge at most


def test_push_off_snaps_instead(tmp_path: Path):
    m, _ = _mover(tmp_path, BOARD.replace("  (gr_rect", WIGGLE + OTHER + "  (gr_rect"))
    mv = m.plan_track("w-3", (25, 10), (25, 9.3), [], "pu3", push=False)
    assert all(e.uuid != "o-1" for e in mv.seg_edits) and abs(mv.offset) < 0.7


def test_an_end_joined_only_by_overlapping_copper_stays_put(tmp_path: Path):
    # w-3 ends at (30, 10); x-1 starts 0.1 mm further on, joined only because the copper overlaps
    tail = """  (segment (start 30.1 10) (end 36 10) (width 0.25) (layer "F.Cu") (net 3) (uuid "x-1"))\\n"""
    m, _ = _mover(tmp_path, BOARD.replace("  (gr_rect", WIGGLE + tail + "  (gr_rect"))
    mv = m.plan_track("w-3", (25, 10), (25, 10.5), [], "ov", push=False)
    assert any(abs(p[0] - 30) < 1e-6 and abs(p[1] - 10) < 1e-6 for p in mv.after[0])  # jogs back to (30, 10)


def test_keyhole_bridges_never_cross_another_hole():
    from shapely.geometry import LineString, Polygon, box

    from emc_advisor.fixes import keyhole

    outer = box(0, 0, 10, 10)
    # a big hole between the outline and a small one: the nearest vertex pair would cross it
    poly = outer.difference(box(4, 1, 6, 8)).difference(box(4.8, 8.6, 5.2, 9.0)).difference(box(1, 4, 2, 5))
    ring = keyhole(poly)
    pts = ring[:-1]
    pairs = set(zip(pts, pts[1:] + pts[:1]))
    bridges = [(p, q) for p, q in pairs if (q, p) in pairs and p < q]
    assert bridges
    for p, q in bridges:
        mid = LineString([p, q]).interpolate(0.5, normalized=True)
        assert poly.buffer(1e-6).contains(mid)  # every bridge runs through copper
    assert abs(Polygon(ring).buffer(0).area - poly.area) < 1e-6


def test_a_via_in_mid_segment_stays_connected(tmp_path: Path):
    from shapely.geometry import Point

    via = """  (via (at 25 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 3) (uuid "v-mid"))\\n"""
    m, _ = _mover(tmp_path, BOARD.replace("  (gr_rect", WIGGLE + via + "  (gr_rect"))
    try:
        mv = m.plan_track("w-3", (27, 10), (27, 10.8), [], "vm", push=False)
    except ValueError as e:
        assert "connection" in str(e) or "no legal spot" in str(e)
        return
    core = LineString(mv.after[0]).buffer(0.125 - 0.075)
    assert core.intersects(Point(25, 10).buffer(0.3))  # still overlaps the via by the minimum width


def test_handoff_plan_picks_the_segments_over_a_gap(tmp_path: Path, monkeypatch):
    """The hand-off takes up only segments that cross a plane gap, and outlines the gaps."""
    from fastapi.testclient import TestClient

    from emc_advisor import kicad_bridge, server

    path = _write(tmp_path, BOARD)
    c = TestClient(server.app)
    res = c.post("/api/open", json={"path": str(path)}).json()
    gap = [f for f in res["findings"] if f["check"] == "return_gap" and f["item_uuids"]]
    if not gap:
        pytest.skip("fixture board has no return-gap finding")
    f = gap[0]
    plan = server._handoff_plan(server.HandoffReq(finding_id=f["id"], rip_up=True))
    assert plan["rip"] and set(plan["rip"]) <= set(f["item_uuids"])
    assert plan["rings"], "a gap finding gets a guide outline"
    assert all(r[0] == r[-1] for r in plan["rings"])

    seen = {}

    def fake(board_path, rip, focus, rings, layer, label, view_layers=None):
        seen.update(rip=rip, rings=len(rings), layer=layer, view=view_layers)
        return {"guide_ids": ["g1", "g2"], "ripped": len(rip), "guide_lines": 2, "shown_before": [1, 2, 3], "front": {"app": True, "raised": False}}

    monkeypatch.setattr(kicad_bridge, "handoff", fake)
    monkeypatch.setattr(kicad_bridge, "clear_guides", lambda p, ids: len(ids))
    r = c.post("/api/kicad/handoff", json={"finding_id": f["id"], "rip_up": False}).json()
    assert seen["rip"] == [] and r["ripped_up"] is False and r["segments"] == len(plan["rip"])
    assert "PCB Editor window of" in r["front"]["text"]
    assert server.state.guides == ["g1", "g2"]
    # KiCad shows the trace's layer and the plane it returns on, and can go back to how it was
    assert seen["view"][0] == plan["layer"] and len(seen["view"]) >= 2
    assert "shown_before" not in r and server.state.view_before == [1, 2, 3]
    restored = {}
    monkeypatch.setattr(kicad_bridge, "restore_view", lambda p, layers: restored.update(layers=layers) or {})
    c.post("/api/kicad/view/restore")
    assert restored["layers"] == [1, 2, 3] and server.state.view_before is None
    assert c.post("/api/kicad/guides/clear", json={}).json()["removed"] == 2
    assert server.state.guides == []


def _guide(uid: str, layer="Cmts.User") -> str:
    return f'\t(gr_line\n\t\t(start 1 1)\n\t\t(end 2 2)\n\t\t(stroke\n\t\t\t(width 0.12)\n\t\t\t(type solid)\n\t\t)\n\t\t(layer "{layer}")\n\t\t(uuid "{uid}")\n\t)\n'


def _with(path, *lines) -> str:
    """The board with these drawn lines; returns it as it was before."""
    old = path.read_text()
    path.write_text(old.rstrip()[:-1] + "".join(lines) + ")\n")
    return old


def test_saved_guide_lines_are_told_and_taken_out_only_when_asked(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from emc_advisor import kicad_bridge, server
    from emc_advisor.project import load_setup, save_setup

    monkeypatch.setattr(server, "state", server.State())
    monkeypatch.setattr(kicad_bridge, "reload_hook", lambda p: None)
    path = _write(tmp_path, BOARD)
    c = TestClient(server.app, base_url="http://127.0.0.1")
    c.post("/api/open", json={"path": str(path)}).raise_for_status()
    server.state.guides = ["g1", "g2", "g3"]
    assert c.get("/api/status").json()["guides"] is None  # drawn, not saved
    _with(path, _guide("g1"), _guide("mine"), _guide("g2", "Dwgs.User"), _guide("g3"))
    theirs = path.read_text().replace(_guide("g1"), "").replace(_guide("g3"), "")
    save_setup(path, load_setup(path).__class__())  # an answer that was being worked out does not lose them
    monkeypatch.setattr(server, "state", server.State())  # a restart
    c.post("/api/open", json={"path": str(path)}).raise_for_status()
    g = c.get("/api/status").json()["guides"]
    assert g["saved"] == 2 and g["label"] == "Remove guide lines" and _guide("g1") in path.read_text()
    assert c.post(g["path"], json=g["body"]).json() == {"removed": 2, "saved": True}
    assert path.read_text() == theirs and server.state.guides == [] and list(path.parent.glob("*-emc-restore/*.kicad_pcb"))
    c.post("/api/reanalyse")
    assert c.get("/api/status").json()["guides"] is None


def test_guide_lines_stay_when_kicad_has_the_board_and_cannot_be_reached(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from emc_advisor import kicad_bridge, server

    monkeypatch.setattr(server, "state", server.State())
    monkeypatch.setattr(kicad_bridge, "reload_hook", lambda p: None)
    path = _write(tmp_path, BOARD)
    c = TestClient(server.app, base_url="http://127.0.0.1")
    c.post("/api/open", json={"path": str(path)}).raise_for_status()
    server.state.guides = ["g1"]
    _with(path, _guide("g1"))
    now = path.read_text()
    monkeypatch.setattr(server, "lock_file", lambda p: p)
    assert c.post("/api/kicad/guides/clear", json={"save": True}).status_code == 409
    assert path.read_text() == now and server.state.guides == ["g1"]


def test_a_partial_undo_never_takes_a_moves_jogs_and_leaves_an_open_net(tmp_path: Path):
    """seg-1 runs pad to via; moving it adds jogs. If you then edit seg-1 (or a jog) in KiCad,
    rolling back must leave the whole move as it is, not delete the jogs under the edited stub."""
    import re

    from .test_core import BOARD as CORE

    m, _ = _mover(tmp_path, CORE)
    mv = m.plan_track("seg-1", (20, 13.095), (20, 14.0), [], "jg")
    assert mv.new_segs, "a move between two anchored ends adds jogs"
    text, rec = edit_segments(CORE, mv.seg_edits, mv.new_segs, "x")
    for target in [mv.seg_edits[0].uuid, mv.new_segs[0].uuid]:
        a = text.find(f'(uuid "{target}")')
        s = text.rfind("(segment", 0, a)
        blk = text[s:a]
        nb = re.sub(r"\(end ([-\d.]+) ([-\d.]+)\)", lambda q: f"(end {float(q.group(1)) + 0.01} {q.group(2)})", blk, count=1)
        edited = text[:s] + nb + text[a:]
        back, skipped = undo_segments(edited, rec)
        assert skipped and back == edited, f"editing {target} in KiCad leaves the move whole"
        assert all(f'(uuid "{t.uuid}")' in back for t in mv.new_segs)
    # untouched: the undo is complete
    back, skipped = undo_segments(text, rec)
    assert not skipped and all(f'(uuid "{t.uuid}")' not in back for t in mv.new_segs)


def test_dragging_back_gives_the_pour_back(tmp_path: Path):
    from emc_advisor.moves import compose

    m, _ = _mover(tmp_path, POUR)
    a = m.plan_track("p-1", (30, 10.2), (30, 9.7), [], "c1")
    assert sum(c.area for c in a.fill_cuts) > 0.5
    n = m.overlay([a]).plan_track("p-1", (30, 9.7), (30, 10.2), [a], "c2")
    c = compose(a, n, m)
    assert sum(x.area for x in c.fill_cuts) < 0.05, "back where it started: no cut left"


# a clock net (net 2) changing layer through a via: F.Cu in, B.Cu out
LAYER_CHANGE = """  (segment (start 20 20) (end 25 20) (width 0.2) (layer "F.Cu") (net 2) (uuid "lc-f"))
  (via (at 25 20) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "lc-v"))
  (segment (start 25 20) (end 30 20) (width 0.2) (layer "B.Cu") (net 2) (uuid "lc-b"))
"""


def test_via_drag_stretches_its_traces_and_brings_a_ground_via(tmp_path: Path):
    m, b = _mover(tmp_path, BOARD.replace("  (gr_rect", LAYER_CHANGE + "  (gr_rect"))
    assert m.pick((25.1, 20), ["F.Cu", "B.Cu"])["kind"] == "via"
    mv = m.plan_via("lc-v", (25, 20), (25, 21), [], "v1")
    to = mv.via_to
    assert math.dist(to, (25, 21)) < 0.3  # where you dropped it, or the nearest legal spot
    # both trace ends follow the via; their far ends stay put
    ends = {e.uuid: (e.start, e.end) for e in mv.seg_edits}
    assert ends["lc-f"][0] == (20, 20) and math.dist(ends["lc-f"][1], to) < 1e-6
    assert ends["lc-b"][1] == (30, 20) and math.dist(ends["lc-b"][0], to) < 1e-6
    # a ground via close by, if the board's ground copper reaches there
    for g in mv.new_vias:
        assert g.net == "GND" and math.dist(g.at, to) <= 2.5
        assert math.dist(g.at, to) >= (g.size + 0.6) / 2 + 0.2 - 1e-6  # keeps the copper clearance


def test_via_move_writes_and_undoes(tmp_path: Path):
    text = BOARD.replace("  (gr_rect", LAYER_CHANGE + "  (gr_rect")
    m, _ = _mover(tmp_path, text)
    mv = m.plan_via("lc-v", (25, 20), (25, 21), [], "v2")
    out, rec = edit_segments(text, mv.seg_edits, [], "t", [(mv.via_uuid, mv.via_to)], mv.new_vias)
    p = tmp_path / "w.kicad_pcb"
    p.write_text(out)
    b2 = load_board(p)
    v = next(x for x in b2.vias if x.uuid == "lc-v")
    assert math.dist(v.at, mv.via_to) < 1e-4
    assert len(b2.vias) == len(load_board(tmp_path / "t.kicad_pcb").vias) + len(mv.new_vias)
    back, skipped = undo_segments(out, rec)
    assert not skipped and back == text


# ---- the rules KiCad holds a dragged trace to: each case against its own verdict too --------------------------


@pytest.fixture()
def rules_board(tmp_path):
    """A mover on a small board with a GND trace at y = 11 to drag, and what KiCad says of its moves."""
    from emc_advisor import drc

    from .test_fab_rules import RULES0, board, seg, u
    from .test_fix_rules import CLASSES

    def make(extra: str = "", classes: bool = False, y: float = 11, trace: str | None = None):
        p = tmp_path / "t.kicad_pcb"
        p.write_text(board((trace if trace is not None else seg(90, 17, y, 23, y, net=1)) + extra))
        pro = {"board": {"design_settings": {"rules": {**RULES0, "min_hole_clearance": 0.25}}}}
        p.with_suffix(".kicad_pro").write_text(json.dumps({**pro, "net_settings": CLASSES} if classes else pro))
        b = load_board(p)
        ctx = build_context(b, Setup())[0]
        m = Mover(ctx, Placer(ctx, design_rules(b)))

        def drag(dy: float, push: bool = False, kind=m.plan_track, uid=90, taken=(), **kw):
            return kind(u(uid), (20, y), (20, y + dy), list(taken), "m1", **({"push": push} if kind == m.plan_track else kw))

        def kicad(mv) -> list[str]:
            return [e.split(":")[0] for e in drc.verify_moves(p, [mv])[mv.id]["errors"] if not e.startswith("unconnected")]

        return m, drag, kicad

    return make


def _copper(mv):
    return unary_union([LineString(l).buffer(mv.width / 2) for l in mv.after])


@cli
def test_a_dragged_trace_stays_out_of_an_area_without_traces(rules_board):
    from .test_fix_rules import keepout

    m, drag, kicad = rules_board(keepout())  # no traces and vias in y 5 to 9
    mv = drag(-3)
    assert _copper(mv).bounds[1] >= 9 - 1e-3 and mv.offset < -1.5 and kicad(mv) == []
    m, drag, kicad = rules_board(keepout(tracks="allowed"))
    assert drag(-3).offset == pytest.approx(-3)
    with pytest.raises(ValueError, match="allows no traces"):  # nothing legal within reach of the drop
        rules_board(keepout(), y=9.13)[1](-2)


@cli
def test_a_via_may_enter_an_area_that_only_bans_traces(rules_board):
    from .test_fab_rules import via
    from .test_fix_rules import keepout

    m, drag, kicad = rules_board(keepout(vias="allowed"), trace=via(91, 20, 11))
    mv = drag(-3, kind=m.plan_via, uid=91, ground=False)
    assert mv.via_to == pytest.approx((20, 8)) and kicad(mv) == []


@cli
def test_a_dragged_trace_keeps_off_a_bare_hole(rules_board):
    from .test_fix_rules import npth

    m, drag, kicad = rules_board(npth(20, 8))
    mv = drag(-3)
    assert _copper(mv).distance(Point(20, 8)) >= 0.5 + 0.25 - 1e-3 and kicad(mv) == []


@cli
@pytest.mark.parametrize("push", [False, True])
def test_a_dragged_trace_keeps_the_net_class_clearance(rules_board, push):
    m, drag, kicad = rules_board(classes=True)  # SIG, at y = 15, asks for 0.6 mm
    mv = drag(3.45, push=push)
    now = {e.uuid: LineString([e.start, e.end]) for e in mv.seg_edits}
    sig = [now.get(t.uuid, t.line).buffer(t.width / 2) for t in m.board.tracks if t.net == "SIG" and t.layer == mv.layer]
    dragged = LineString(mv.after[0]).buffer(mv.width / 2)
    assert min(dragged.distance(g) for g in sig) >= 0.6 - 1e-3 and kicad(mv) == []


@cli
def test_a_trace_already_too_close_may_move_away_but_not_closer(rules_board):
    y = 14.45  # 0.35 mm from SIG, which asks for 0.6
    m, drag, kicad = rules_board(classes=True, y=y)
    away = drag(-0.1)
    assert away.after[0][0][1] == pytest.approx(y - 0.1) and kicad(away) == []
    with pytest.raises(ValueError, match="0.60 mm its net class asks for"):  # nor is it moved the other way instead
        drag(0.1)
    # moved away and dragged back: where it was saved is allowed again, nearer is not
    m2 = m.overlay([away])
    from .test_fab_rules import u
    back = m2.plan_track(u(90), (20, y - 0.1), (20, y), [], "m2", push=False)
    assert back.after[0][0][1] == pytest.approx(y)


def test_in_kicad_only_our_lines_on_the_comments_layer_go(monkeypatch):
    from types import SimpleNamespace as N

    from emc_advisor import kicad_bridge

    ours, moved = N(layer=kicad_bridge.layer_id("User.Comments")), N(layer=kicad_bridge.layer_id("F.Cu"))
    gone = []
    b = N(begin_commit=lambda: 1, remove_items=gone.extend, push_commit=lambda c, m: None)
    monkeypatch.setattr(kicad_bridge, "_board_for", lambda p: b)
    monkeypatch.setattr(kicad_bridge, "_ids", lambda ids: ids)
    monkeypatch.setattr(kicad_bridge, "_find_items", lambda b, ids, want: [ours, moved])
    assert kicad_bridge.clear_guides("x", ["g1", "g2"]) == 1 and gone == [ours]


def test_guide_lines_go_through_kicad_when_it_has_the_board(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from emc_advisor import kicad_bridge, server

    monkeypatch.setattr(server, "state", server.State())
    path = _write(tmp_path, BOARD)
    c = TestClient(server.app, base_url="http://127.0.0.1")
    c.post("/api/open", json={"path": str(path)}).raise_for_status()
    server.state.guides = ["g1"]
    before = _with(path, _guide("g1"))
    monkeypatch.setattr(kicad_bridge, "reload_hook", lambda p: (lambda: path.write_text(before), lambda: None))
    for n in (0, 1):  # 0: taken out by hand in KiCad, not saved yet
        path.write_text(before)
        _with(path, _guide("g1"))
        server.state.guides = ["g1"]
        monkeypatch.setattr(kicad_bridge, "clear_guides", lambda p, ids: n)
        assert c.post("/api/kicad/guides/clear", json={"save": True}).json() == {"removed": n, "saved": True}
        assert path.read_text() == before and server.state.guides == []


def test_a_reroute_brings_the_right_kicad_forward(monkeypatch, tmp_path: Path):
    from types import SimpleNamespace as N

    from emc_advisor import kicad_bridge as kb

    asked, raised = [], []
    k = N(run_action=lambda a: None)
    b = N(clear_selection=lambda: None, set_active_layer=lambda l: None)
    monkeypatch.setattr(kb, "_connect", lambda timeout_ms=0, board_path=None: (asked.append(board_path), k)[1])
    monkeypatch.setattr(kb, "_board_for", lambda p: b)
    monkeypatch.setattr(kb, "raise_window", lambda *a: (raised.append(a), {"app": True, "raised": False})[1])
    out = kb.handoff("/x/b.kicad_pcb", [], [], [], "F.Cu", "x")
    assert asked == ["/x/b.kicad_pcb"] and out["front"]["app"] and raised[0][:2] == ("/x/b.kicad_pcb", "board") and raised[0][3] == kb.CLICK_S
