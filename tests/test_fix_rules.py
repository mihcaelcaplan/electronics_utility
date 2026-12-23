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
from emc_advisor.parts import via_options
from emc_advisor.project import Setup

from .test_fab_rules import board, cli, pour, seg, u, via, write  # noqa: F401  (write is a fixture)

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
@pytest.mark.parametrize("layers, size, copper", [('"*.Cu" "*.Mask"', "4 4", True), ('"B.Cu"', "4 4", True), ('"*.Cu" "*.Mask"', "2.3 2.3", False), ('"F.Mask"', "4 4", False)])
def test_copper_around_a_bare_hole_is_in_the_way(write, layers, size, copper):
    """A 4 mm ring around a 2.3 mm hole without plating (tokay-lite): vias once landed on it."""
    p = write(npth(20, 8).replace("(size 1.0 1.0) (drill 1.0)", f"(size {size}) (drill 2.3)").replace('"*.Cu" "*.Mask"', layers), rules={"min_hole_clearance": 0.25})
    b, q = load_board(p), placer(p)
    assert len(b.loose) == copper and not b.pads and b.footprints[0].holes == [((20.0, 8.0), 1.15)]
    assert legal(q, 21.9, 8) is not copper and (kicad(p, gnd(21.9, 8)) != []) is copper
    assert ([x["kind"] for x in q.blockers((21.9, 8), "GND", 0.6, 0.3)][:1] == ["pad"]) is copper
    assert legal(q, 22.55, 8) and kicad(p, gnd(22.55, 8)) == []
    side = "F.Cu" if "*" in layers else "B.Cu"
    assert q.track_ok((17, 9.8), (23, 9.8), 0.3, side, "GND") is not copper and q.track_ok((17, 10.4), (23, 10.4), 0.3, side, "GND")


@cli
def test_a_size_is_never_rounded_under_the_boards_minimum(write):
    """0.4572 mm (18 mil) became 0.457, and KiCad refused the via (ecp5-sbc-pd-booster)."""
    ground = "".join(via(30 + k, 5 + 3 * k, 5, 0.4572, 0.2032) for k in range(3)) + via(40, 5, 9, 0.6096, 0.3048)
    p = write(ground, rules={"min_via_diameter": 0.4572, "min_through_hole_diameter": 0.2032, "min_via_annular_width": 0.127, "min_track_width": 0.2032})
    r = design_rules(b := load_board(p))
    assert (r.via_size, r.via_drill, r.track_width) == (0.4572, 0.2032, 0.2032)
    v = NewVia((20, 8), r.via_size, r.via_drill, "GND", ("F.Cu", "B.Cu"))
    assert kicad(p, v) == [] and kicad(p, NewVia((20, 8), 0.457, 0.203, "GND", ("F.Cu", "B.Cu"))) != []
    assert {(0.4572, 0.2032, True), (0.6096, 0.3048, False)} <= {(o["size"], o["drill"], o["default"]) for o in via_options(b, r)}
    # the other way round: the smaller size is the way out where the usual one does not fit
    p = write(ground + via(41, 8, 9, 0.6096, 0.3048) + via(42, 11, 9, 0.6096, 0.3048) + via(43, 14, 9, 0.6096, 0.3048), rules={"min_via_diameter": 0.4572, "min_through_hole_diameter": 0.2, "min_via_annular_width": 0.1})
    r = design_rules(load_board(p))
    assert r.via_size == 0.6096 and [0.4572, 0.2032] in r.alternates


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
    monkeypatch.setattr(drc, "baseline", lambda *_: _report(a)["violations"])
    loose: list = []
    drc._judge(_report(a, rename(b)), None, vias, [], [], [], {}, None, orphans=loose)
    assert len(loose) == 1  # and nothing is near it: its cause is searched for
    with pytest.raises(drc.DrcUnavailable):  # who does not ask for those gets no verdict
        drc._judge(_report(a, rename(b)), None, vias, [], [], [], {}, None)


@pytest.fixture()
def lost_spoke(write, monkeypatch):
    """A KiCad whose pad at (10, 10) loses a spoke whenever ``world.when(vias on the board)`` says so. It names no via."""
    from types import SimpleNamespace

    w = SimpleNamespace(vias=[gnd(14 + 0.4 * k, 4) for k in range(40)], runs=[], when=lambda have: False)
    starved = _report(("starved_thermal", "error", [("Zone [GND] on F.Cu", 40, 40), ("PTH pad 2 [GND] of C2", 10, 10)]))

    def kicad_here(path, text, build=None, allow_cut=False):
        have = [k for k, v in enumerate(w.vias) if v.uuid in text]
        w.runs.append(have)
        return starved if w.when(have) else _report()

    monkeypatch.setattr(drc, "_copy_and_run", kicad_here)
    monkeypatch.setattr(drc, "baseline", lambda *_: [])
    p = write()
    w.check = lambda **k: drc.verify(p, w.vias, **k)
    w.blamed = lambda r: [k for k, v in enumerate(w.vias) if not r[v.key]["ok"]]
    return w


@pytest.mark.parametrize("cause, when", [([23], lambda h: 23 in h), ([31], lambda h: {7, 31} <= set(h)), ([5, 30], lambda h: 5 in h or 30 in h)])
def test_the_cause_of_an_error_far_from_every_change_is_found(lost_spoke, cause, when):
    lost_spoke.when = when
    r = lost_spoke.check()
    assert lost_spoke.blamed(r) == cause and len(lost_spoke.runs) <= 1 + 8 * len(cause)
    assert not when([k for k in range(40) if k not in cause])  # what is left is free of it


def test_the_same_error_after_a_replacement_costs_two_runs_and_keeps_the_place_clear(lost_spoke):
    lost_spoke.when = lambda h: 23 in h
    r = lost_spoke.check()
    (what, spot), = r[lost_spoke.vias[23].key]["caused"]
    assert spot == lost_spoke.vias[23].at and "avoid" not in r[lost_spoke.vias[23].key]
    lost_spoke.runs.clear()
    r = lost_spoke.check(again={what: [spot]})
    assert lost_spoke.blamed(r) == [23] and len(lost_spoke.runs) == 3 and r[lost_spoke.vias[23].key]["avoid"][0].contains(Point(spot))


def test_a_cause_that_is_not_found_in_time_is_no_verdict(lost_spoke):
    from emc_advisor import kicad_run

    lost_spoke.when = lambda h: 23 in h
    with kicad_run.Run() as run:
        run.spare = 3
        with pytest.raises(drc.DrcUnavailable, match="cause was not found.*Nothing is marked as passed"):
            lost_spoke.check()
    assert len(lost_spoke.runs) == 4


def test_a_near_change_is_replaced_first_and_not_blamed_twice(lost_spoke):
    lost_spoke.vias[0] = gnd(12, 10)
    lost_spoke.when = lambda h: 23 in h
    r = lost_spoke.check()
    assert lost_spoke.blamed(r) == [0] and len(lost_spoke.runs) == 1
    what, = r[lost_spoke.vias[0].key]["guessed"]
    assert lost_spoke.blamed(lost_spoke.check(again={what: []})) == [23]


def test_the_whole_loose_piece_is_kept_clear_and_nothing_else(tmp_path, monkeypatch):
    """kicad-multichannel-unrouted: any via in a 33 mm² island beside C2 ties it to ground, 1.5 mm away as well."""
    from types import SimpleNamespace

    from shapely.geometry import box

    from emc_advisor import board as board_mod

    island, main = box(10, 10, 20, 13), box(30, 0, 80, 40)
    z = SimpleNamespace(net="GND", fills={"F.Cu": [island, main], "In1.Cu": [box(0, 0, 80, 40)]})
    monkeypatch.setattr(board_mod, "load_board", lambda *_: SimpleNamespace(copper_layers=["F.Cu", "In1.Cu"], zones=[z]))
    err = [{"description": "Thermal relief", "items": [{"description": "Zone [GND] on F.Cu"}, {"description": "PTH pad 2 [GND] of C2"}]}]
    shape, why = drc._keep_clear(tmp_path, gnd(11, 11), err, [gnd(40, 20)])
    assert shape.contains(Point(19.5, 12.5)) and shape.contains(Point(20.2, 11)) and not shape.contains(Point(21, 11)) and not shape.contains(Point(40, 20))
    assert "30 mm² piece of GND copper" in why and "Thermal relief" in why
    for via, others in ((gnd(40, 20), []), (gnd(11, 11), [gnd(18, 11)])):  # the main pour; a piece where another new via did no harm
        shape, why = drc._keep_clear(tmp_path, via, err, others)
        assert shape.area < 7.1 and "within 1.5 mm" in why


def test_a_place_to_keep_clear_rejects_every_via_there():
    from emc_advisor.fixes import Rejected

    r = Rejected({"k"}, [(Point(10, 10).buffer(1.5), "because")])
    for s in (r, r | {"x"}):
        assert "k" in s and gnd(10.9, 10.9).key in s and gnd(11.2, 11.2).key not in s and gnd(-10, 10).key not in s
        assert NewTrack((10, 10), (11, 10), 0.3, "F.Cu", "GND").key not in s and "zone:u:F.Cu:abc" not in s
    assert "x" in (r | {"x"})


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
