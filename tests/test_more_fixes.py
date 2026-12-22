"""The edge fence, I/O ground vias, stitching and the switch-node trim, plus their writer paths."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
import shapely
from shapely.geometry import Point, box

from emc_advisor.analysis import analyse
from emc_advisor.board import load_board
from emc_advisor.fixes import ZoneEdit, _trim
from emc_advisor.writer import apply_zone_edits, insert_vias, remove_items, restore_zones
from emc_advisor.fixes import NewTrack

from .test_core import BOARD

ESD = """  (footprint "test:SOD523" (layer "F.Cu") (uuid "fp-d1") (at 10 25 0)
    (property "Reference" "D1" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "ESD9B5.0ST5G" (at 0 0 0) (layer "F.Fab"))
    (pad "1" smd rect (at -0.7 0 0) (size 0.6 0.5) (layers "F.Cu") (net 1 "GND") (uuid "d1-1"))
    (pad "2" smd rect (at 0.7 0 0) (size 0.6 0.5) (layers "F.Cu") (net 3 "/3v3") (uuid "d1-2"))
  )
  (footprint "test:MountingHole_3.2mm" (layer "F.Cu") (uuid "fp-h1") (at 30 25 0)
    (property "Reference" "H1" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "MountingHole" (at 0 0 0) (layer "F.Fab"))
    (pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask") (uuid "h1-1"))
  )
"""
FRONT_GND = """  (zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "zone-gnd-f") (priority 0)
    (polygon (pts (xy 0.5 16) (xy 19 16) (xy 19 29.5) (xy 0.5 29.5)))
    (filled_polygon (layer "F.Cu") (pts (xy 0.5 16) (xy 19 16) (xy 19 29.5) (xy 0.5 29.5))))
"""


def _write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "t.kicad_pcb"
    p.write_text(text)
    return p


def test_npth_holes_are_parsed(tmp_path: Path):
    b = load_board(_write(tmp_path, BOARD.replace("  (gr_rect", ESD + "  (gr_rect")))
    h1 = b.footprint("H1")
    assert h1.holes == [((30.0, 25.0), 1.6)] and not h1.pads


def test_io_ground_via_next_to_tvs_ground_pad(tmp_path: Path):
    _, res = analyse(_write(tmp_path, BOARD.replace("  (gr_rect", ESD + "  (gr_rect")))
    f = next(f for f in res["findings"] if f["check"] == "io_ground")
    assert f["refs"] == ["D1"] and f["metric_value"] > 1.0
    p = f["preview"]
    assert p and len(p["vias"]) == 1
    v = p["vias"][0]
    pad = box(9.0, 24.75, 9.6, 25.25)
    assert pad.distance(Point(v["at"])) - v["size"] / 2 <= 1.0
    assert not pad.buffer(0.01).intersects(Point(v["at"]).buffer(v["size"] / 2))  # no via in pad
    # no ground pour on F.Cu joins pad and via, so a short track is proposed
    assert len(p["tracks"]) == 1 and p["tracks"][0]["layer"] == "F.Cu"
    assert p["after"] <= 1.0 < p["before"]


def test_stitching_plan_shrinks_the_farthest_distance(tmp_path: Path):
    _, res = analyse(_write(tmp_path, BOARD.replace("  (zone (net 1)", FRONT_GND + "  (zone (net 1)", 1)))
    f = next(f for f in res["findings"] if f["check"] == "stitching")
    p = f["preview"]
    assert p and len(p["vias"]) >= 2
    assert p["after"] < p["before"]
    for v in p["vias"]:  # inside the overlap of both pours, so the via joins them
        assert box(0.5, 16, 19, 29.5).contains(Point(v["at"]))


def test_trim_keeps_terminals_and_never_adds_copper():
    fill = box(0, 0, 20, 6)
    terms = [box(0, 0, 2, 2), box(18, 4, 20, 6), Point(10, 3).buffer(0.3)]
    new = _trim(fill, terms, 1.5)
    assert new is not None and new.geom_type == "Polygon"
    assert new.difference(fill).area < 1e-6  # nothing added
    for t in terms:
        assert t.difference(new).area < 1e-6  # every terminal keeps all its copper
    assert new.area < 0.6 * fill.area


def test_trim_refuses_when_a_corridor_would_leave_the_fill():
    fill = shapely.Polygon([(0, 0), (10, 0), (10, 1), (1, 1), (1, 9), (10, 9), (10, 10), (0, 10)])  # a C shape
    terms = [box(8, 0, 10, 1), box(8, 9, 10, 10)]
    # the straight line between the ends crosses the gap of the C: the result would split
    assert _trim(fill, terms, 0.8) is None


ZONE_BLOCK = """\t(zone
\t\t(net 1)
\t\t(net_name "GND")
\t\t(layer "B.Cu")
\t\t(uuid "zz-1")
\t\t(hatch edge 0.5)
\t\t(fill yes
\t\t\t(thermal_gap 0.5)
\t\t)
\t\t(polygon
\t\t\t(pts
\t\t\t\t(xy 0 0) (xy 10 0) (xy 10 10) (xy 0 10)
\t\t\t)
\t\t)
\t\t(filled_polygon
\t\t\t(layer "B.Cu")
\t\t\t(pts
\t\t\t\t(xy 0 0) (xy 10 0) (xy 10 10) (xy 0 10)
\t\t\t)
\t\t)
\t)
"""


def test_zone_reshape_round_trip(tmp_path: Path):
    text = BOARD.replace("  (gr_rect", ZONE_BLOCK + "  (gr_rect")
    e = ZoneEdit("zz-1", "B.Cu", "GND", [(0, 0), (4, 0), (4, 10), (0, 10), (0, 0)], [[(4, 0), (10, 0), (10, 10), (4, 10), (4, 0)]],
                 100.0, 40.0, 4.0, [(0, 0), (4, 0), (4, 10), (0, 10), (0, 0)])
    new, rec = apply_zone_edits(text, [e])
    assert "(thermal_gap 0.5)" in new and new.count("(filled_polygon") == text.count("(filled_polygon")
    b = load_board(_write(tmp_path, new))
    z = next(z for z in b.zones if z.uuid == "zz-1")
    assert z.outline.area == pytest.approx(40) and sum(p.area for p in z.fills["B.Cu"]) == pytest.approx(40)
    back, skipped = restore_zones(new, rec)
    assert back == text and not skipped


def test_tracks_insert_and_remove():
    t = NewTrack((1.0, 1.0), (2.0, 1.0), 0.3, "F.Cu", "GND")
    text, gid = insert_vias(BOARD, [], "t", [t])
    assert "(segment" in text and t.uuid in text and gid
    back, n = remove_items(text, [t.uuid], gid)
    assert n == 1 and back == BOARD


def test_write_in_place_undoes_when_kicad_cannot_reload(tmp_path: Path):
    from fastapi import HTTPException

    from emc_advisor.server import _write_in_place

    p = _write(tmp_path, BOARD)
    calls = []

    def bad_reload():
        calls.append("reload")
        raise RuntimeError("no handler")

    with pytest.raises(HTTPException):
        _write_in_place(p, BOARD + "\n", (lambda: None, bad_reload))
    assert calls == ["reload"] and p.read_text() == BOARD  # KiCad never holds an older copy than the file
    _write_in_place(p, BOARD + "\n", (lambda: None, lambda: calls.append("ok")))
    assert p.read_text() == BOARD + "\n" and calls[-1] == "ok"


def test_write_in_place_refuses_when_kicad_saved_new_edits(tmp_path: Path, monkeypatch):
    """KiCad saves right before the write; edits made there during the DRC change the file,
    and then nothing may be written (the reload would throw those edits away)."""
    from fastapi import HTTPException

    from emc_advisor import server
    from emc_advisor.analysis import file_fingerprint

    p = _write(tmp_path, BOARD)
    base = file_fingerprint(p)["sha1"]
    monkeypatch.setattr(server.state, "open", lambda path: {})
    reloads = []

    def kicad_save_with_new_edit():
        p.write_text(BOARD.replace("(width 0.2)", "(width 0.25)", 1))  # what you did in KiCad meanwhile

    with pytest.raises(HTTPException) as e:
        server._write_in_place(p, BOARD + "\n", (kicad_save_with_new_edit, lambda: reloads.append(1)), base)
    assert e.value.status_code == 409 and not reloads
    assert "(width 0.25)" in p.read_text()  # your edit is kept, the batch was not written


def test_restore_points_never_collide(tmp_path: Path):
    from emc_advisor.writer import make_restore_point

    p = _write(tmp_path, BOARD)
    pts = {make_restore_point(p) for _ in range(3)}
    assert len(pts) == 3 and all(x.exists() for x in pts)


# ---- DRC must fail closed ----------------------------------------------------------------------

def test_drc_without_the_sentinel_firing_does_not_pass(tmp_path: Path, monkeypatch):
    from emc_advisor import drc

    monkeypatch.setattr(drc, "run_drc", lambda p, timeout=120: {"violations": []})
    p = tmp_path / "x.kicad_pcb"
    p.write_text("(kicad_pcb)")
    with pytest.raises(drc.DrcUnavailable, match="did not apply"):
        drc._copy_and_run(p, '(kicad_pcb (net 1 "GND") (via (at 1 1) (net 1)))')


def test_drc_timeout_and_unreadable_report_are_could_not_run(tmp_path: Path, monkeypatch):
    import subprocess

    from emc_advisor import drc, kicad_run

    monkeypatch.setattr(drc, "kicad_cli", lambda: "/bin/true")
    (tmp_path / "a.kicad_pcb").write_text("(kicad_pcb)")

    def slow(*a, **k):
        raise kicad_run.TooLong("KiCad did not finish within 1 s")

    monkeypatch.setattr(kicad_run, "run", slow)
    with pytest.raises(drc.DrcUnavailable):
        drc.run_drc(tmp_path / "a.kicad_pcb", timeout=1)

    def garbage(cmd, *a, **k):
        Path(cmd[cmd.index("-o") + 1]).write_text("{not json")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(kicad_run, "run", garbage)
    with pytest.raises(drc.DrcUnavailable):
        drc.run_drc(tmp_path / "a.kicad_pcb")


@pytest.mark.skipif(not __import__("emc_advisor.drc", fromlist=["kicad_cli"]).kicad_cli(), reason="kicad-cli not installed")
def test_a_broken_rules_file_is_could_not_run_not_a_pass(tmp_path: Path):
    from emc_advisor import drc

    from .test_core import BOARD

    p = tmp_path / "t.kicad_pcb"
    p.write_text(BOARD)
    assert isinstance(drc._copy_and_run(p, BOARD), dict)  # the sentinel fires and is filtered out
    p.with_suffix(".kicad_dru").write_text('(version 1)\n(rule "oops" (constraint clearance (min 0.2mm)) (condition "A.NetName == ')
    with pytest.raises(drc.DrcUnavailable):
        drc._copy_and_run(p, BOARD)
