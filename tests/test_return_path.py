"""Return-path physics: which plane carries the return current, what a layer change needs, and
planned ground vias that other nets' pours give way to. Synthetic boards with a known answer."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from emc_advisor.analysis import analyse
from emc_advisor.drc import kicad_cli, verify
from emc_advisor.fixes import NewVia, ZoneEdit

C4 = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
C6 = ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"]
FULL = [(1, 1, 59, 39)]
GND, P3 = ("GND", FULL), ("+3V3", FULL)
SLOT = ("GND", [(1, 1, 28, 39), (32, 1, 59, 39)])  # 4 mm slot, x = 28 to 32
FAR = ("via", "GND", (3, 3))
SCK = "SPI_SCK"
# every real supply has a capacitor to ground somewhere; without one its pour is no return plane
BULK = [x for ref, y, net in (("C98", 5, "+3V3"), ("C99", 35, "+5V"))
        for x in (("cap", ref, (55, y), "GND", net), ("via", "GND", (54.6, y)), ("via", net, (55.4, y)))]


def make(tmp_path: Path, cu, planes, items, gaps=None, name="b", er=4.3) -> Path:
    """A 60 x 40 mm board. planes: {layer: [(net, [rect, ...])]}, one zone each."""
    nets = ["", "GND", "+3V3", "+5V", SCK, "SPI_MOSI"]
    items = list(items)
    for it in items:  # and any other net a footprint, trace or via names
        named = [p[2] for p in it[5]] if it[0] == "fp" else [it[2]] if it[0] == "seg" else [it[1]] if it[0] == "via" else []
        nets += [n for n in dict.fromkeys(named) if n not in nets]
    nets += [n for n in dict.fromkeys(n for zs in planes.values() for n, _ in zs) if n not in nets]
    gaps = gaps or [0.1] + [0.4] * (len(cu) - 3) + [0.1]
    out = ['(kicad_pcb (version 20241229) (generator "syn") (general (thickness 1.6))',
           "  (layers " + " ".join(f'({ {"F.Cu": 0, "B.Cu": 2}.get(l, 2 * i + 2)} "{l}" signal)' for i, l in enumerate(cu))
           + ' (25 "Edge.Cuts" user))', "  (setup (stackup"]
    for i, l in enumerate(cu):
        out.append(f'    (layer "{l}" (type "copper") (thickness 0.035))')
        if i < len(cu) - 1:
            out.append(f'    (layer "dielectric {i + 1}" (type "prepreg") (thickness {gaps[i]}) (material "FR4") (epsilon_r {er}) (loss_tangent 0.02))')
    out.append("  ))")
    out += [f'  (net {i} "{n}")' for i, n in enumerate(nets)]
    out.append('  (gr_rect (start 0 0) (end 60 40) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts") (uuid "00000000-0000-4000-8000-00000000eeee"))')
    k = 0

    def uid():
        nonlocal k
        k += 1
        return f"00000000-0000-4000-8000-{k:012d}"

    for layer, zones in planes.items():
        for net, rects in zones:
            out += [f'  (zone\n    (net {nets.index(net)})\n    (net_name "{net}")\n    (layer "{layer}")\n    (uuid "{uid()}")\n    (hatch edge 0.5)',
                    "    (connect_pads yes (clearance 0.2))\n    (min_thickness 0.2)\n    (filled_areas_thickness no)\n    (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))",
                    "    (polygon\n      (pts (xy 1 1) (xy 59 1) (xy 59 39) (xy 1 39))\n    )"]
            out += [f'    (filled_polygon\n      (layer "{layer}")\n      (pts (xy {a} {b}) (xy {c} {b}) (xy {c} {d}) (xy {a} {d}))\n    )' for a, b, c, d in rects]
            out.append("  )")
    for it in [*items, *(BULK if any(n[0] != "GND" for zs in planes.values() for n in zs) else [])]:
        if it[0] == "seg":
            _, l, net, a, b = it
            out.append(f'  (segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.15) (layer "{l}") (net {nets.index(net)}) (uuid "{uid()}"))')
        elif it[0] == "via":
            _, net, a, *sp = it
            blind, sp = ("blind", sp) if sp else ("", ["F.Cu", "B.Cu"])
            out.append(f'  (via {blind} (at {a[0]} {a[1]}) (size 0.6) (drill 0.3) (layers "{sp[0]}" "{sp[1]}") (net {nets.index(net)}) (uuid "{uid()}"))')
        elif it[0] == "fp":  # ("fp", ref, value, library, (x, y), [(dx, dy, net, pin name, pin type, "smd" | "thru_hole")])
            _, ref, value, lib, at, ps = it
            pads = ""
            for i, (dx, dy, n, *more) in enumerate(ps):
                fn, ty, kind = [*more, *["", "passive", "smd"][len(more):]]
                body = 'thru_hole circle' if kind == "thru_hole" else "smd rect"
                size, on = ("(size 1.6 1.6) (drill 0.8)", '"*.Cu"') if kind == "thru_hole" else ("(size 0.6 0.4)", '"F.Cu"')
                pads += f'\n    (pad "{i + 1}" {body} (at {dx} {dy}) {size} (layers {on}) (net {nets.index(n)} "{n}") (pinfunction "{fn}") (pintype "{ty}") (uuid "{uid()}"))'
            out.append(f'  (footprint "{lib}" (layer "F.Cu") (uuid "{uid()}") (at {at[0]} {at[1]})\n    (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))'
                       f'\n    (property "Value" "{value}" (at 0 0 0) (layer "F.Fab")){pads})')
        elif it[0] == "cap":
            _, ref, at, n1, n2 = it
            pads = "".join(f'\n    (pad "{i + 1}" smd rect (at {dx} 0) (size 0.4 0.4) (layers "F.Cu") (net {nets.index(n)} "{n}") (uuid "{uid()}"))'
                           for i, (dx, n) in enumerate([(-0.4, n1), (0.4, n2)]))
            out.append(f'  (footprint "x:C0402" (layer "F.Cu") (uuid "{uid()}") (at {at[0]} {at[1]})\n    (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))'
                       f'\n    (property "Value" "100n" (at 0 0 0) (layer "F.Fab")){pads})')
    p = tmp_path / f"{name}.kicad_pcb"
    p.write_text("\n".join(out) + "\n)\n")
    return p


def change(a="F.Cu", b="B.Cu", net=SCK, x=30, y=20):
    return [("seg", a, net, (x - 10, y), (x, y)), ("via", net, (x, y)), ("seg", b, net, (x, y), (x + 10, y))]


def run(p: Path, drc=None) -> dict:
    _, r = analyse(p, drc=drc)
    assert not r["errors"], r["errors"]
    return {c: [f for f in r["findings"] if f["check"] == c] for c in ("return_via", "return_gap")}


# ---- A. the same plane on both sides --------------------------------------------------------------


def test_two_faces_of_one_plane_need_nothing(tmp_path):
    p = make(tmp_path, C6, {"In1.Cu": [GND], "In4.Cu": [GND]}, [*change("F.Cu", "In2.Cu"), FAR])
    assert run(p) == {"return_via": [], "return_gap": []}


def test_the_same_net_on_two_planes_still_needs_a_via(tmp_path):
    p = make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [GND]}, [*change(), ("via", "GND", (36, 20))])
    f, = run(p)["return_via"]
    assert f["metric_value"] == 6.0 and f["extra"]["need"] == "via"


def test_the_nearer_plane_decides_what_is_shared(tmp_path):
    # In2 lies between In1 (GND) and In3 (GND). Near In1 it shares F.Cu's plane; near In3 it does not.
    planes = {"In1.Cu": [GND], "In3.Cu": [GND]}
    items = [*change("F.Cu", "In2.Cu"), FAR]
    assert not run(make(tmp_path, C6, planes, items, [0.1, 0.1, 1.0, 0.1, 0.1]))["return_via"]
    assert run(make(tmp_path, C6, planes, items, [0.1, 1.0, 0.1, 0.1, 0.1]))["return_via"]


# ---- B. a return via must join the planes -----------------------------------------------------------


def test_a_blind_via_that_stops_at_the_first_plane_does_not_count(tmp_path):
    planes = {"In1.Cu": [GND], "In2.Cu": [GND]}
    blind = make(tmp_path, C4, planes, [*change(), ("via", "GND", (31, 20), "F.Cu", "In1.Cu"), ("via", "GND", (40, 25))])
    f, = run(blind)["return_via"]
    assert f["metric_value"] == pytest.approx(math.dist((30, 20), (40, 25)), abs=0.01)
    assert "1.00 mm away does not connect to both" in f["explanation"]
    buried = make(tmp_path, C4, planes, [*change(), ("via", "GND", (31, 20), "In1.Cu", "In2.Cu")])
    assert not run(buried)["return_via"]  # it joins exactly the two planes


def test_a_via_that_misses_the_plane_copper_does_not_count(tmp_path):
    # a through via 1 mm away, but In2's ground is cut away around it
    planes = {"In1.Cu": [GND], "In2.Cu": [("GND", [(1, 1, 30.5, 39), (34, 1, 59, 39)])]}
    p = make(tmp_path, C4, planes, [*change(), ("via", "GND", (31.4, 20))])
    assert len(run(p)["return_via"]) == 1


def test_no_joining_via_at_all_stays_finite(tmp_path):
    p = make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [GND]}, change())
    f, = run(p)["return_via"]
    assert f["metric_value"] == 99.0 and "inf" not in f["explanation"]


# ---- C. the nearer plane of an offset stripline ---------------------------------------------------------


def _inner(tmp_path, gaps, in1, in3=GND, er=4.3):
    p = make(tmp_path, C6, {"In1.Cu": [in1], "In3.Cu": [in3]}, [("seg", "In2.Cu", SCK, (20, 20), (40, 20)), FAR], gaps, er=er)
    _, r = analyse(p)
    return [f for f in r["findings"] if f["check"] == "return_gap"], r


def test_a_slot_in_the_near_plane_is_not_hidden_by_the_far_one(tmp_path):
    (f,), _ = _inner(tmp_path, [0.1, 0.1, 1.0, 0.1, 0.1], SLOT)
    assert f["metric_value"] == pytest.approx(4.0, abs=0.05)
    assert "9% of the return current" in f["explanation"]
    assert any("our own choice" in a for a in f["assumptions"])


def test_a_slot_in_the_far_plane_is_silent(tmp_path):
    assert not _inner(tmp_path, [0.1, 0.1, 1.0, 0.1, 0.1], GND, SLOT)[0]


def test_a_symmetric_stripline_with_one_solid_plane_is_silent(tmp_path):
    assert not _inner(tmp_path, [0.1, 0.3, 0.3, 0.1, 0.1], SLOT)[0]


def test_an_unknown_stackup_does_not_pick_a_plane(tmp_path):
    # all dielectrics equal, Er 4.5: KiCad's untouched default. Nothing is scored, and the summary says so.
    found, r = _inner(tmp_path, [0.3] * 5, SLOT, er=4.5)
    assert r["stackup"]["status"] == "placeholder" and not found
    assert "not reported until the stackup is set" in r["stackup"]["message"]


# ---- D. one clear instruction for a change of reference net ---------------------------------------------


def test_gnd_to_a_plus_named_rail_asks_for_a_cap_once(tmp_path):
    p = make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [P3]}, [*change(), ("via", "GND", (31, 20))])
    r = run(p)
    assert not r["return_gap"]  # it used to repeat the fault here, because "+3V3" was split at its "+"
    f, = r["return_via"]
    assert f["key"] == SCK + "#cap" and "capacitor" in f["fix"] and "ground via" not in f["fix"] and not f["preview"]


def test_a_cap_at_the_layer_change_settles_it(tmp_path):
    p = make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [P3]}, [*change(), ("cap", "C1", (31, 21), "GND", "+3V3")])
    assert run(p) == {"return_via": [], "return_gap": []}


def test_a_via_just_off_the_plane_takes_the_plane_the_trace_runs_over(tmp_path):
    # +3V3 starts 1 mm after the via: still GND to 3V3, so a cap, not a ground via
    p = make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [("+3V3", [(31, 1, 59, 39)])]}, [*change(), FAR])
    f, = run(p)["return_via"]
    assert f["extra"]["need"] == "cap"


def test_one_power_net_on_both_planes_asks_for_a_via_of_that_net(tmp_path):
    planes = {"In1.Cu": [P3], "In2.Cu": [P3]}
    f, = run(make(tmp_path, C4, planes, [*change(), ("via", "GND", (31, 20))]))["return_via"]
    assert "3V3 via" in f["title"] and "ground" not in f["fix"]
    assert {v["net"] for v in f["preview"]["vias"]} == {"+3V3"}
    assert not run(make(tmp_path, C4, planes, [*change(), ("via", "+3V3", (31, 20))]))["return_via"]


def test_caps_between_different_planes_are_separate_instructions(tmp_path):
    planes = {"In1.Cu": [GND], "In2.Cu": [("+3V3", [(1, 1, 30, 39)]), ("+5V", [(30, 1, 59, 39)])]}
    items = [("seg", "F.Cu", SCK, (15, 20), (20, 20)), ("via", SCK, (20, 20)), ("seg", "B.Cu", SCK, (20, 20), (40, 20)),
             ("via", SCK, (40, 20)), ("seg", "F.Cu", SCK, (40, 20), (45, 20))]
    r = run(make(tmp_path, C4, planes, items))
    fixes = sorted(f["fix"] for f in r["return_via"])
    assert len(fixes) == 2 and "3V3" in fixes[0] and "5V" in fixes[1] and "5V" not in fixes[0]
    f, = r["return_gap"]  # the change along B.Cu is another fault, at x = 30, and keeps its own finding
    assert {f["extra"]["reference_change"][k] for k in ("from", "to")} == {"+3V3", "+5V"}
    assert f["extra"]["reference_change"]["at"][0] == pytest.approx(30, abs=0.5)


# ---- E. pours give way to a planned return via -------------------------------------------------------------

POURED = {"In1.Cu": [GND], "In2.Cu": [P3], "In4.Cu": [GND]}  # a ground via must pass the 3V3 plane


def _edits(p) -> list[ZoneEdit]:
    return [ZoneEdit(**{k: x for k, x in e.items() if k != "key"}) for e in p["variants"][0]["edits"]]


def _vias(p) -> list[NewVia]:
    return [NewVia(tuple(v["at"]), v["size"], v["drill"], v["net"], tuple(v["layers"])) for v in p["vias"]]


def test_a_return_via_passes_another_nets_plane(tmp_path):
    f, = run(make(tmp_path, C6, POURED, [*change(), FAR]))["return_via"]
    p = f["preview"]
    v, = _vias(p)
    assert p["after"] <= 1.5 and p["drc"] == "pending" and "refill zones in KiCad" in p["summary"]
    e, = _edits(p)
    assert (e.net, e.layer, e.outline) == ("+3V3", "In2.Cu", []) and e.removed
    left = unary_union([Polygon(r).buffer(0) for r in [e.fill, *e.more_fills]])
    assert left.distance(Point(v.at)) >= v.size / 2 + 0.2 - 1e-3


def test_no_cut_where_a_via_fits_without_one(tmp_path):
    f, = run(make(tmp_path, C6, {"In1.Cu": [GND], "In4.Cu": [GND]}, [*change(), FAR]))["return_via"]
    assert f["preview"]["vias"] and not f["preview"]["variants"]


def test_a_rejected_cut_is_planned_elsewhere(tmp_path):
    path = make(tmp_path, C6, POURED, [*change(), FAR])
    p = run(path)["return_via"][0]["preview"]
    bad = {"ok": False, "errors": ["x"], "warnings": []}
    drc = {p["variants"][0]["edits"][0]["key"]: bad, p["vias"][0]["key"]: {"ok": True, "errors": [], "warnings": []}}
    q = run(path, drc)["return_via"][0]["preview"]
    assert q["vias"][0]["key"] != p["vias"][0]["key"] and q["drc"] == "pending"
    assert q["variants"][0]["edits"][0]["key"] not in drc


@pytest.mark.skipif(kicad_cli() is None, reason="kicad-cli not installed")
def test_kicad_passes_the_cut_and_rejects_the_via_without_it(tmp_path):
    path = make(tmp_path, C6, POURED, [*change(), FAR])
    p = run(path)["return_via"][0]["preview"]
    vias, edits = _vias(p), _edits(p)
    with_cut = verify(path, vias, [], edits)
    assert all(v["ok"] for v in with_cut.values()), with_cut
    assert not verify(path, vias)[vias[0].key]["ok"]  # the gate still means something
    done = run(path, with_cut)["return_via"][0]["preview"]
    assert done["drc"] == "passed"


@pytest.mark.skipif(kicad_cli() is None, reason="kicad-cli not installed")
def test_a_cut_is_written_and_rolled_back_with_its_via(tmp_path):
    import time

    from fastapi.testclient import TestClient

    from emc_advisor import server

    path = make(tmp_path, C6, POURED, [*change(), FAR])
    before = path.read_text()
    server.state = server.State()
    c = TestClient(server.app)
    c.post("/api/open", json={"path": str(path)}).raise_for_status()
    for _ in range(120):
        if server.state.check["state"] in ("done", "error", "unavailable"):
            break
        time.sleep(0.25)
    f = next(f for f in c.get("/api/analysis").json()["findings"] if f["check"] == "return_via")
    assert f["preview"]["drc"] == "passed", server.state.check
    c.post("/api/decide", json={"id": f["id"], "action": "accept"}).raise_for_status()
    r = c.post("/api/batch/apply", json={"target": "board"})
    r.raise_for_status()
    assert r.json()["record"]["counts"] == {"vias": 1, "tracks": 0, "zones": 1, "moves": 0}
    assert not [x for x in r.json()["analysis"]["findings"] if x["check"] == "return_via"]
    c.post("/api/batch/rollback", json={"batch_id": r.json()["record"]["id"]}).raise_for_status()
    assert path.read_text() == before
