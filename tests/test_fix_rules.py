"""Rules the fix planner once missed, so that KiCad rejected what it offered (found on libresolar-bms-c1,
castor-pollux and kicad-multichannel-unrouted). Each spot is held against KiCad's own verdict too."""

from __future__ import annotations

import json

import numpy as np
import pytest
import shapely.ops
from shapely.geometry import Point

from emc_advisor import drc
from emc_advisor.analysis import build_context
from emc_advisor.board import load_board
from emc_advisor.fixes import NewTrack, NewVia, Placer, design_rules
from emc_advisor.project import Setup

from .test_fab_rules import board, cli, pour, seg, u, write  # noqa: F401  (write is a fixture)

CLASSES = {"classes": [{"name": "Default", "clearance": 0.2, "priority": 2147483647}, {"name": "HV", "clearance": 0.6, "priority": 0}],
           "netclass_patterns": [{"netclass": "HV", "pattern": "SIG"}], "meta": {"version": 4}}


def placer(path) -> Placer:
    b = load_board(path)
    return Placer(build_context(b, Setup())[0], design_rules(b))


def legal(p: Placer, x: float, y: float, size=0.6, drill=0.3) -> bool:
    """What both ways of asking say; they must agree."""
    a = bool(p.legal_points(np.array([x]), np.array([y]), "GND", size, drill)[0])
    assert a == p.check((x, y), "GND", size, drill, [])
    return a


def kicad(path, *new) -> list[str]:
    tracks = [n for n in new if isinstance(n, NewTrack)]
    r = drc.verify(path, [n for n in new if isinstance(n, NewVia)], tracks)
    return [e.split(":")[0] for v in r.values() for e in v["errors"] if not e.startswith("unconnected")]


def gnd(x, y):
    return NewVia((x, y), 0.6, 0.3, "GND", ("F.Cu", "B.Cu"))


def keepout(vias="not_allowed", tracks="not_allowed", layer="F.Cu"):
    pts = "(pts (xy 18 5) (xy 22 5) (xy 22 9) (xy 18 9))"
    return (f'  (footprint "t:jack" (layer "F.Cu") (uuid "{u(60)}") (at 20 7 90)\n    (zone (net 0) (net_name "") (layer "{layer}") (uuid "{u(61)}") (hatch edge 0.5)'
            f' (connect_pads (clearance 0)) (min_thickness 0.25) (keepout (tracks {tracks}) (vias {vias}) (pads allowed) (copperpour allowed) (footprints allowed))'
            f' (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon {pts})))\n')


def npth(x, y, d=1.0):
    return (f'  (footprint "t:h" (layer "F.Cu") (uuid "{u(70)}") (at {x} {y})\n    (pad "" np_thru_hole circle (at 0 0) (size {d} {d}) (drill {d}) (layers "*.Cu" "*.Mask") (uuid "{u(71)}")))\n')


@cli
def test_net_class_clearance(write):
    p = write()
    pro = p.with_suffix(".kicad_pro")
    assert legal(placer(p), 20, 14.2)  # 0.4 mm from the SIG track: fine without the class
    pro.write_text(json.dumps({**json.loads(pro.read_text()), "net_settings": CLASSES}))
    q = placer(p)
    assert not legal(q, 20, 14.2) and kicad(p, gnd(20, 14.2)) == ["clearance"]
    assert legal(q, 20, 13.95) and kicad(p, gnd(20, 13.95)) == []
    # a new track too
    assert not q.track_ok((10, 14.4), (12, 14.4), 0.3, "F.Cu", "GND") and q.track_ok((10, 14.1), (12, 14.1), 0.3, "F.Cu", "GND")


@cli
@pytest.mark.parametrize("size", [4, 10])  # a small pour and a big one are looked up in different ways
def test_a_zones_own_clearance(write, size):
    p = write(pour(20, 2, 20, 16.0, 20 + size, 16.0 + size, "B.Cu"))  # it asks for 0.5 mm
    q = placer(p)
    assert not legal(q, 19.3, 18) and kicad(p, gnd(19.3, 18)) == ["clearance"]
    assert legal(q, 19.15, 18) and kicad(p, gnd(19.15, 18)) == []


@cli
def test_a_rule_area_inside_a_part(write):
    p = write(keepout())
    q = placer(p)
    assert not legal(q, 20, 7) and "items_not_allowed" in kicad(p, gnd(20, 7))
    assert legal(q, 24, 7) and kicad(p, gnd(24, 7)) == []
    assert not q.track_ok((17, 7), (23, 7), 0.3, "F.Cu", "GND") and q.track_ok((17, 7), (23, 7), 0.3, "B.Cu", "GND")
    assert "items_not_allowed" in kicad(p, NewTrack((17, 7), (23, 7), 0.3, "F.Cu", "GND"))
    # one that allows vias, or tracks, is not in their way
    assert legal(placer(write(keepout(vias="allowed"))), 20, 7)
    assert placer(write(keepout(tracks="allowed"))).track_ok((17, 7), (23, 7), 0.3, "F.Cu", "GND")


@cli
def test_a_track_never_crosses_a_bare_hole(write):
    p = write(npth(20, 8), rules={"min_hole_clearance": 0.25})
    q = placer(p)
    for y, ok in ((8, False), (8.8, False), (8.95, True)):
        assert q.track_ok((17, y), (23, y), 0.3, "F.Cu", "GND") is ok
        assert ("hole_clearance" in kicad(p, NewTrack((17, y), (23, y), 0.3, "F.Cu", "GND"))) is not ok


@cli
@pytest.mark.parametrize("pro", [None, "{}", '{"board": {"design_settings": {"rules": {}}}}'])
def test_kicads_own_defaults_when_the_project_sets_nothing(write, pro):
    p = write()
    p.with_suffix(".kicad_pro").unlink()
    if pro:
        p.with_suffix(".kicad_pro").write_text(pro)
    r = design_rules(load_board(p))
    assert r.edge >= 0.5 and r.via_size >= 0.5 and r.via_drill >= 0.3
    assert not legal(placer(p), 0.7, 8) and "copper_edge_clearance" in kicad(p, gnd(0.7, 8))
    assert legal(placer(p), 1.3, 8) and "copper_edge_clearance" not in kicad(p, gnd(1.3, 8))


@cli
def test_spots_at_the_very_edge_of_the_region_pass_kicad(write):
    """The region's round corners once cut a few µm into the clearance: 0.2475 mm where 0.25 was asked for."""
    p = write(npth(20, 8), rules={"min_hole_clearance": 0.25, "min_clearance": 0.2})
    reg = placer(p).region((20, 8), 2.0, "GND", 0.6, 0.3, [])
    at = shapely.ops.nearest_points(reg, Point(20, 8))[0]
    assert at.distance(Point(20, 8)) >= 0.5 + 0.3 + 0.25 - 5e-4
    assert kicad(p, gnd(at.x, at.y)) == []


@cli
def test_a_big_pad_never_gives_way_like_a_pour(write):
    """A 5.2 mm mounting pad is over 20 mm², which once counted as a pour (butterstick, J4)."""
    big = (f'  (footprint "t:mh" (layer "F.Cu") (uuid "{u(80)}") (at 20 7)\n    (pad "" thru_hole circle (at 0 0) (size 5.2 5.2) (drill 3.2)'
           f' (layers "*.Cu" "*.Mask") (uuid "{u(81)}")))\n')
    p = write(big)
    q = placer(p)
    for x, ok in ((22.4, False), (23.2, True)):
        for give in (False, True):
            assert bool(q.legal_points(np.array([x]), np.array([7.0]), "GND", 0.6, 0.3, fills_give_way=give)[0]) is ok
    assert "shorting_items" in kicad(p, gnd(22.4, 7)) and kicad(p, gnd(23.2, 7)) == []


def _report(*items):
    return {"violations": [{"type": t, "severity": s, "description": t, "items": [{"uuid": f"{t}{i}", "description": d, "pos": {"x": x, "y": y}}
                                                                                 for i, (d, x, y) in enumerate(named)]} for t, s, named in items]}


def test_a_new_error_that_names_nothing_added_is_held_against_the_nearest(monkeypatch):
    """KiCad blamed a pad and its pour for a lost spoke, not the via that caused it (kicad-multichannel-unrouted)."""
    starved = ("starved_thermal", "error", [("Zone [GND] on F.Cu", 40, 40), ("PTH pad 2 [GND] of C2", 10, 10)])
    vias = [gnd(12, 10), gnd(39, 40), NewVia((10, 10.5), 0.6, 0.3, "SIG", ("F.Cu", "B.Cu"))]

    def judge(before, *after):
        monkeypatch.setattr(drc, "baseline", lambda *_: _report(*before)["violations"])
        r = drc._judge(_report(*after), None, vias, [], [], [], {}, None)
        return [r[v.key]["ok"] for v in vias]

    assert judge([], starved) == [False, True, True]
    assert judge([starved], starved) == [True] * 3  # it was there before
    assert judge([], ("starved_thermal", "warning", starved[2])) == [True] * 3
    assert judge([], ("courtyards_overlap", "error", starved[2])) == [True] * 3  # copper cannot cause it
    # ids that KiCad made up differ from run to run; a smaller gap at the same place is still worse
    old, now, worse = ([{**v, "items": [{**i, "uuid": f"{run}-{i['uuid']}"} for i in v["items"]], "description": f"actual {gap} mm"}
                        for v in _report(starved)["violations"]] for run, gap in (("a", 0.2), ("b", 0.2), ("c", 0.1)))
    for after, ok in ((now, True), (worse, False)):
        monkeypatch.setattr(drc, "baseline", lambda *_: old)
        assert drc._judge({"violations": after}, None, vias[:1], [], [], [], {}, None)[vias[0].key]["ok"] is ok
    # an open net listed with another pair is not a new one; one more is
    a, b = (("unconnected_items", "error", [("Pad 1 [X] of R1", x, 1), ("Pad 2 [X] of R2", 5, 5)]) for x in (1, 2))
    rename = lambda v: (v[0], v[1], [("Pad 9 [X] of R9", 3, 3)])  # noqa: E731
    assert judge([a], rename(b)) == [True] * 3
    assert judge([a], a, rename(b)).count(False) == 1


@cli
@pytest.mark.parametrize("ban", ["vias", "tracks", "copperpour"])
def test_a_drawn_rule_area_forbids_only_what_it_says(write, ban):
    rules = " ".join(f"({k} {'not_allowed' if k == ban else 'allowed'})" for k in ("tracks", "vias", "pads", "copperpour", "footprints"))
    p = write(f'  (zone (net 0) (net_name "") (layer "F.Cu") (uuid "{u(90)}") (hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.25)'
              f' (keepout {rules}) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 18 5) (xy 22 5) (xy 22 9) (xy 18 9))))\n')
    q, trk = placer(p), NewTrack((17, 7), (23, 7), 0.3, "F.Cu", "GND")
    assert legal(q, 20, 7) is (ban != "vias") and ("items_not_allowed" in kicad(p, gnd(20, 7))) is (ban == "vias")
    assert q.track_ok(trk.start, trk.end, 0.3, "F.Cu", "GND") is (ban != "tracks") and ("items_not_allowed" in kicad(p, trk)) is (ban == "tracks")


def test_new_warnings_are_counted_with_a_passed_fix(monkeypatch):
    """Vias clip the silkscreen of parts beside them. KiCad names the silkscreen, never the via."""
    silk = [("silk_over_copper", "warning", [("Segment of C66 on F.Silkscreen", x, 10)]) for x in (12, 12.1, 12.2)]
    vias = [gnd(12, 10), gnd(39, 40)]

    def judge(before, after, cut=()):
        def report(vs):
            r = _report(*vs)
            for v in r["violations"]:  # ids of their own
                v["items"][0]["uuid"] += f"-{v['items'][0]['pos']['x']}"
            return r
        monkeypatch.setattr(drc, "baseline", lambda *_: report(before)["violations"])
        return drc._judge(report(after) | {"cut_warnings": list(cut)}, None, vias, [], [], [], {}, None)

    r = judge(silk[:1], silk)  # the first was there before
    near, far = (r[v.key] for v in vias)
    assert near["ok"] and near["project"] == "passed" and near["warned"] == {"silk_over_copper": 2} and far["warned"] == {}
    assert drc.warning_line(r.values()) == "2 new silkscreen warnings"
    assert drc.warning_line(judge(silk, silk).values()) == ""
    # KiCad stopped listing them: which ones it lists says nothing
    assert all(not v["warned"] for v in judge([], silk, cut=["silk_over_copper"]).values())
    assert drc.warning_line([{"warned": {"starved_thermal": 1, "isolated_copper": 2}}, {"ok": True}]) == "2 new isolated copper warnings, 1 new thermal spoke warning"
