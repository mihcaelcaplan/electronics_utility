"""Does a proposed fix leave the rest of the board as good as it was? Looked at as the page draws it: the vias, tracks and
removed copper of a proposal, held against the board's own description. ``test_files.py`` does the same with written files."""

import math
import random
import re

import pytest
import shapely
from boards import CLEARANCE, CLOCK_ROLES, SCATTER_ROLES, Copper, Pcb, buck, clock_board, copper, isolated_board, scatter, supply_lane, supply_patch, supply_strip, usb_board
from copper_sums import Grid, clashes
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

from emc_advisor.analysis import analyse


def proposals(b, folder, **setup) -> tuple[str, list[dict]]:
    p = b.save(folder, **setup)
    res = analyse(p)[1]
    assert not res["errors"], res["errors"]
    return p.read_text(), [f["preview"] for f in res["findings"] if f.get("preview")]


def removed(preview) -> dict[str, object]:
    """layer -> the copper that a proposal takes away, as drawn in red (with 2 um for its rounded corners)."""
    out = {}
    for v in preview.get("variants", [])[:1]:
        for e in v["edits"]:
            out[e["layer"]] = unary_union([out.get(e["layer"], Polygon())] + [Polygon(r).buffer(0.002) for r in e["removed"]])
    return out


def with_it(text: str, layers: tuple, p: dict) -> tuple[list[Copper], set[str]]:
    """The board's copper with a proposal on it, and the ids of what is new."""
    gone = removed(p)
    items = copper(text)
    for c in items:
        if c.what == "pour" and c.layers[0] in gone:
            c.shape = c.shape.difference(gone[c.layers[0]])
    new = [Copper(v["net"], layers, Point(v["at"]).buffer(v["size"] / 2), "via", v["uuid"], Point(v["at"]).buffer(v["drill"] / 2), tuple(v["at"])) for v in p["vias"]]
    new += [Copper(t["net"], (t["layer"],), LineString([t["start"], t["end"]]).buffer(t["width"] / 2), "track", t["uuid"], at=(t["start"], t["end"])) for t in p.get("tracks", [])]
    return items + new, {c.uid for c in new}


@pytest.fixture(scope="module", params=range(20, 24))
def crowded(request, tmp_path_factory):
    """(board, its text, the proposals) of a random board."""
    b = scatter(request.param)
    return b, *proposals(b, tmp_path_factory.mktemp("crowded"), roles=SCATTER_ROLES)


def test_added_copper_keeps_clear(crowded):
    """New vias and tracks keep the board's clearance to every other net on every layer, holes keep their distance, no via sits
    in a pad, and all of it lies on the board. Wrong: a short, or a board the fab sends back."""
    b, text, ps = crowded
    assert sum(len(p["vias"]) for p in ps) > 5  # else there is nothing to see here
    inside = box(0.3, 0.3, 49.7, 39.7)  # the project's edge clearance
    for p in ps:
        items, new = with_it(text, tuple(b.layers), p)
        assert not clashes(items, new, CLEARANCE)
        for c in items:
            if c.uid in new:
                assert inside.covers(c.shape), c.at
                assert c.what != "via" or not any(c.shape.intersects(o.shape) for o in items if o.what == "pad"), c.at


def test_a_return_via_joins_the_planes_where_it_says(crowded):
    """A return via helps only if it stands in the ground of both planes, as near to the layer change as the fix says.
    Wrong: the user pays for a via that carries nothing."""
    b, text, ps = crowded
    planes = [c for c in copper(text) if c.what == "pour" and c.net == "GND"]
    for p in (p for p in ps if p["kind"] == "return_vias"):
        for v in p["vias"]:
            assert sum(c.shape.contains(Point(v["at"])) for c in planes) == 2
        near = [min(math.dist(at, v["at"]) for v in p["vias"]) for net, at, *_ in b.vias if net.startswith("CLK")]
        assert any(d == pytest.approx(p["after"], abs=0.02) for d in near) and p["after"] < p["before"]


@pytest.mark.parametrize("above, below", [(4.0, 4.0), (2.6, 2.6), (2.0, 1.2), (1.8, 1.0), (1.6, 1.2)])
def test_a_pour_that_gives_way_stays_wide_enough(tmp_path, above, below):
    """README: another net's pour gives way only where it keeps a way at least 1 mm wide and half as wide as before, or as wide
    as it was. Measured here between the supply's two capacitors. Wrong: the supply runs through a hair of copper."""
    b = supply_strip(above, below, (14, 26))
    text, ps = proposals(b, tmp_path, roles=CLOCK_ROLES)
    ends = [g for _, q, _, g in b.pads() if q.net == "+5V"]
    pour = unary_union([c.shape for c in copper(text) if c.net == "+5V" and c.what == "pour"])
    was = Grid(pour).width(*ends)
    for p in ps:
        left = pour.difference(removed(p).get("F.Cu", Polygon()))
        now = Grid(left).width(*ends)
        assert now >= min(was, max(1.0, was / 2)) - 0.1, (was, now)  # a grid of 0.1 mm


def supply_ways(b, folder, **setup) -> tuple[float, list, list[float], list[float], str]:
    """(the width of the supply's way from capacitor to capacitor, the proposals that cut its pour, its width with each of them alone and then with
    all, the widths they state, what they say)."""
    text, ps = proposals(b, folder, **setup)
    ends = [g for _, q, _, g in b.pads() if q.net == "+5V"]
    pour = unary_union([c.shape for c in copper(text) if c.net == "+5V" and c.what == "pour"])
    ps = [p for p in ps if "F.Cu" in removed(p)]
    cuts = [removed(p)["F.Cu"] for p in ps]
    now = [Grid(pour.difference(g)).width(*ends) for g in [*cuts, unary_union(cuts)]]
    said = " ".join(p["variants"][0]["note"] for p in ps)
    return Grid(pour).width(*ends), ps, now, [float(x) for x in re.findall(r"keeps a way at least ([\d.]+) mm", said)], said


@pytest.mark.parametrize("wide", [3.8, 4.0, 4.4])
def test_fixes_accepted_together_leave_a_pour_wide_enough(tmp_path, wide):
    """The rule for one via holds for all that are accepted, against the board as saved, and so does what each of them says is
    left. Wrong: two fixes, each harmless, take the supply's way down to a third."""
    was, ps, now, stated, said = supply_ways(supply_lane(wide), tmp_path, roles={**CLOCK_ROLES, "CLK0": "clock", "CLK1": "clock", "S": "slow_digital"})
    assert ps and min(now[:-1]) < was - 0.5  # else there is nothing to see here
    assert now[-1] >= min(was, max(1.0, was / 2)) - 0.1, (was, now)
    assert len(stated) == len(ps) and max(stated) <= now[-1] + 0.1, (now, said)


@pytest.mark.parametrize("neck", [1.2, 2.2])
def test_a_stated_width_is_that_of_a_way(tmp_path, neck):
    """What is said to be left of a pour leads somewhere, and is as wide as that. Wrong: "a way 4 mm wide" for a patch that hangs on
    a neck of one."""
    was, ps, now, stated, said = supply_ways(supply_patch(neck), tmp_path, roles=CLOCK_ROLES)
    assert ps and was < neck + 0.1
    assert stated and max(stated) <= now[-1] + 0.1, (now, said)


BUCKS = [((11.2, 12.3), (25, 4), (25, 24), (11.2, 15.5)),  # a fan; then a straight way with a flap below, a corner, a wedge
         ((11.2, 12.6), (24.5, 12.6), (24.5, 15.4), (20, 15.4), (20, 27), (15, 27), (15, 15.4), (11.2, 15.4)),
         ((11.2, 12.6), (24.5, 12.6), (24.5, 28), (17, 28), (17, 15.4), (11.2, 15.4)), ((11.2, 12.5), (24.5, 12.5), (24.5, 15.5), (14.5, 28), (11.2, 28))]


@pytest.mark.parametrize("corners", BUCKS)
def test_a_trimmed_switch_node_carries_its_current(tmp_path, corners):
    """README: no way gets narrower than its narrowest spot, and the resistance between chip and inductor rises by at most
    10 %. Wrong: the fix for a quiet board makes a hot one."""
    b = buck(corners)
    text, ps = proposals(b, tmp_path)
    pour = unary_union([c.shape for c in copper(text) if c.net == "SW" and c.what == "pour"])
    ends = [g for _, q, _, g in b.pads() if q.net == "SW"]
    was = Grid(pour, 0.05)
    (trim,) = (p for p in ps if p["kind"] == "switch_trim")
    assert trim["variants"]
    for v in trim["variants"]:
        left = pour.difference(unary_union([Polygon(r).buffer(0.002) for e in v["edits"] for r in e["removed"]]))
        assert left.area < pour.area - 5
        for e in ends:
            assert left.buffer(1e-3).covers(e.intersection(pour))  # every pad keeps its copper
        now = Grid(left, 0.05)
        assert now.width(*ends) >= was.width(*ends) - 0.12
        assert now.squares(*ends) <= was.squares(*ends) * 1.10 * 1.01  # 1 % for the grid


@pytest.mark.parametrize("turn", [0, 30])
def test_a_trimmed_pour_has_straight_edges_along_its_pads(turn):
    """A person cuts a pour square to its parts. New edges run along the pads or across them, and nothing that is needed goes.
    Wrong: an outline that follows every bend of the shortest way."""
    from emc_advisor.fixes import _pad_angle, _squared

    r = random.Random(turn)
    spin = lambda g: shapely.affinity.rotate(g, turn, origin=(0, 0))  # noqa: E731
    pads = [spin(shapely.box(0, 0, 1, 2)), spin(shapely.box(9, 5, 10, 7))]
    assert abs(_pad_angle(pads) - turn) < 0.11
    fill, offered = spin(shapely.box(-1, -1, 11, 11)), 0
    for _ in range(25):
        bends = [(0.5, 1), (r.uniform(0, 9), r.uniform(0, 6)), (9.5, 6)]
        must = unary_union([*pads, spin(shapely.LineString(bends)).buffer(r.uniform(.3, .8)) if turn == 0 else spin(shapely.LineString(bends).buffer(r.uniform(.3, .8)))])
        left = _squared(fill, must, turn)
        if left is None:
            continue
        offered += 1
        assert left.geom_type == "Polygon" and must.difference(left).area < 1e-9 and left.difference(fill).area < 1e-6
        new = left.boundary.difference(must.buffer(1e-3)).difference(fill.boundary.buffer(1e-3))
        for q in getattr(new, "geoms", [new]):
            c = shapely.get_coordinates(q)
            for (ax, ay), (bx, by) in zip(c, c[1:]):
                if math.hypot(bx - ax, by - ay) > 0.05:
                    off = (math.degrees(math.atan2(by - ay, bx - ax)) - turn) % 90
                    assert min(off, 90 - off) < 0.5
    assert offered >= 20


def test_nothing_is_added_across_an_isolation_gap(tmp_path):
    """Two circuits joined only by an optocoupler may be kept apart for someone's life. A via is copper on every layer: placed at
    the edge of a plane it can narrow the gap on the outside. On no layer may the circuits come closer than they were. Wrong:
    mains on the USB socket."""
    b = isolated_board()
    text, ps = proposals(b, tmp_path, roles=CLOCK_ROLES | {"GND_ISO": "ground", "SIG": "slow_digital"})
    side = {"GND": "a", "SIG": "a", "GND_ISO": "b", "CLK": "b"}
    have, new = copper(text), []
    for p in ps:
        items, ids = with_it(text, tuple(b.layers), p)
        new += [c for c in items if c.uid in ids]
    assert len(new) > 5
    for l in b.layers:
        gap = lambda cs: min(p.shape.distance(q.shape) for p in cs for q in cs if side[p.net] == "a" and side[q.net] == "b" and l in p.layers and l in q.layers)  # noqa: B023, E731
        assert gap(have + new) >= gap(have) - 1e-6, l


def test_a_connector_via_reaches_its_pad(tmp_path):
    """The via for a socket's ground pad is joined to that pad by copper of its own. Wrong: a via that looks right and is
    connected to nothing."""
    b = usb_board()
    text, ps = proposals(b, tmp_path)
    (p,) = (p for p in ps if p["kind"] not in ("return_vias", "stitching", "switch_trim"))
    items, new = with_it(text, tuple(b.layers), p)
    assert not clashes(items, new, CLEARANCE)
    pad = Point(3, 12)
    (via,) = (c for c in items if c.uid in new and c.what == "via")
    metal = unary_union([c.shape for c in items if c.net == "GND" and "F.Cu" in c.layers])
    piece = next(g for g in getattr(metal, "geoms", [metal]) if g.contains(pad))
    assert piece.contains(Point(via.at)) and math.dist(via.at, (3, 12)) < 2.0


def lane_and_via(*holes) -> Pcb:
    """A +5V lane, 8 mm high, between two capacitors, and a via of another net below it."""
    b = Pcb()
    b.pour("+5V", "F.Cu", [(4, 10), (36, 10), (36, 18), (4, 18)], holes=holes)
    for ref, x in (("C1", 5), ("C2", 35)):
        b.part(ref, "10u", "Capacitor_SMD:C_0603_1608Metric", (x, 15.5), [("1", (0, 0), (.6, .6), "+5V"), ("2", (0, -8), (.6, .6), "GND")])
    return b.via("SIG", (20, 21)).track("SIG", "B.Cu", (20, 21), (20, 26)).track("SIG", "F.Cu", (20, 21), (25, 21))


def test_a_move_is_measured_again_when_a_save_moved_a_hole(app, tmp_path):
    """A via is dragged into the lane; then KiCad saves the board with a hole of the lane somewhere else, right above the via. There is as much copper as
    before, but not where it was. Wrong: the move keeps the width it had."""
    hole = lambda x: [(x - 1, 11), (x + 1, 11), (x + 1, 12.5), (x - 1, 12.5)]  # noqa: E731
    board = lane_and_via(hole(30)).save(tmp_path)
    app.open(board)
    app.ok("POST", "/api/moves/plan", {"kind": "via", "uuid": next(c.uid for c in copper(board.read_text()) if c.what == "via"), "grab": [20, 21], "drop": [20, 14.6]})
    left = lambda: float(re.search(r"keeps a way ([\d.]+) mm", app.ok("GET", "/api/moves")["moves"][0]["note"])[1])  # noqa: E731
    assert left() > 3
    lane_and_via(hole(20)).save(tmp_path)
    app.ok("POST", "/api/reanalyse")
    assert left() <= 14.6 - .3 - CLEARANCE - 12.5 + .02


def test_a_move_by_hand_says_what_all_planned_moves_leave(app, tmp_path):
    """A via dragged into a +5V lane, and the lane's edge pulled back. What each move says is left must hold for the two together, whichever came
    first, and again for the one that stays when the other is undone. Wrong: the first keeps saying 3.4 mm where the second left 2.5."""
    board = lane_and_via().save(tmp_path)
    app.open(board)
    via = next(c.uid for c in copper(board.read_text()) if c.what == "via")
    zone = re.search(r'\(zone.*?\(uuid "([^"]+)"', board.read_text(), re.S)[1]
    drags = {"via": {"kind": "via", "uuid": via, "grab": [20, 21], "drop": [20, 14.6]}, "zone": {"kind": "zone", "uuid": zone, "edge": 0, "grab": [12, 10], "drop": [12, 12]}}
    left = lambda: {m["kind"]: float(m_[1]) if (m_ := re.search(r"keeps a way ([\d.]+) mm", m["note"])) else None for m in app.ok("GET", "/api/moves")["moves"]}  # noqa: E731
    undo = lambda kind: app.ok("POST", "/api/moves/decide", {"id": next(m["id"] for m in app.ok("GET", "/api/moves")["moves"] if m["kind"] == kind), "action": "reject"})  # noqa: E731
    alone, both = {}, []
    for first, second in (("via", "zone"), ("zone", "via")):
        app.ok("POST", "/api/moves/plan", drags[first])
        alone[first] = left()[first]
        app.ok("POST", "/api/moves/plan", drags[second])
        both.append(left())
        undo(second)
        assert left() == {first: alone[first]}
        undo(first)
    y = 14.6 - .3 - CLEARANCE  # the lane's copper ends here, above the via
    assert both[0] == both[1] and both[0]["via"] <= (y - 12) * 1.01 < alone["via"] <= (y - 10) * 1.01


@pytest.mark.parametrize("side", ["F.Mask", "B.Mask"])
def test_no_via_under_a_mask_opening_that_is_no_pads(tmp_path, side):
    """Where a shape or a text is drawn in the solder mask, the mask is open and all copper under it lies bare. A via's ring is copper on both
    sides of the board. So two places where the tool wants a via are given such an opening, one of each sort, and it must then keep every
    ring out of both. Wrong: a bare ring in the middle of a logo, tinned with it, and joined by solder to whatever else the logo bares."""
    b = scatter(21)
    first = [v for p in proposals(b, tmp_path / "plain", roles=SCATTER_ROLES)[1] for v in p["vias"]]
    (x, y), (s, t) = first[0]["at"], max((v["at"] for v in first), key=lambda at: math.dist(at, first[0]["at"]))
    h, word = 1.5, "HHHH"  # each letter is as high as the font and they stand side by side: the middle 0.6 of the line is covered for sure
    shape, letters = box(x - 1, y - 1, x + 1, y + 1), box(s - 0.3 * len(word) * h, t - h / 2, s + 0.3 * len(word) * h, t + h / 2)
    b.opening(side, list(shape.exterior.coords)[:-1]).label(side, (s, t), word, h)
    ps = proposals(b, tmp_path / "open", roles=SCATTER_ROLES)[1]
    rings = [Point(v["at"]).buffer(v["size"] / 2) for p in ps for v in p["vias"]]
    assert len(rings) > 5 and not [r.centroid.coords[0] for r in rings if r.intersects(shape) or r.intersects(letters)]


def test_no_new_track_under_a_mask_opening_that_is_no_pads(tmp_path):
    """The socket's ground pad gets a via beside it and a short track to it. A strip drawn in the front's solder mask lies across that
    track: copper under it would be bare. So no new track may cross the strip and no new ring may touch it, on the first choice or any
    other. Wrong: a bare stretch of track where the designer drew a line, a marking or a logo."""
    b = usb_board()
    (first,) = [p for p in proposals(b, tmp_path / "plain")[1] if p["kind"] == "io_ground"]
    (t,) = first["tracks"]
    (ax, ay), (bx, by) = t["start"], t["end"]
    mx, my, ux, uy = ax + .6 * (bx - ax), ay + .6 * (by - ay), (by - ay) / math.dist((ax, ay), (bx, by)), (ax - bx) / math.dist((ax, ay), (bx, by))
    strip = LineString([(mx - .4 * ux, my - .4 * uy), (mx + .4 * ux, my + .4 * uy)]).buffer(0.05, cap_style=2)  # across it, just clear of the pad
    assert not any(g.intersects(strip) for _, _, _, g in b.pads())  # it bares no pad: only what is added can come under it
    b.opening("F.Mask", list(strip.exterior.coords)[:-1])
    for p in proposals(b, tmp_path / "open")[1]:
        assert not [x["at"] for x in p["vias"] if Point(x["at"]).buffer(x["size"] / 2).intersects(strip)]
        assert not [x["start"] for x in p.get("tracks", []) if x["layer"] == "F.Cu" and LineString([x["start"], x["end"]]).buffer(x["width"] / 2).intersects(strip)]


@pytest.mark.parametrize("on", ["the pad", "the part"])
@pytest.mark.parametrize("drill", [0.0, 0.8])
def test_a_clearance_set_on_a_pad_or_its_part_is_kept(tmp_path, on, drill):
    """In KiCad a pad, or a whole part, can ask other nets to keep further away than the board's rules do: a high-voltage pin, a mounting
    hole under a screw head. A test point stands right where the clock's return via would go and asks for 1.5 mm. Every new via keeps
    1.5 mm from its copper, or the user's own rule is broken by a "checked" fix."""
    def vias(b, folder):
        return [v for p in proposals(b, folder, roles=CLOCK_ROLES)[1] for v in p["vias"]]

    plain = clock_board()
    near = min(vias(plain, tmp_path / "plain"), key=lambda v: math.dist(v["at"], (20, 15)))
    spot = (near["at"][0] + 0.9, near["at"][1])  # 0.2 mm from the ring of that via, were it to stay
    pad = Point(spot).buffer(0.3) if drill else box(spot[0] - .3, spot[1] - .3, spot[0] + .3, spot[1] + .3)
    assert Point(near["at"]).buffer(near["size"] / 2).distance(pad) < 0.5
    b = clock_board().part("TP1", "x", "TestPoint:TestPoint", spot, [("1", (0, 0), (.6, .6), "X", "", "passive", drill, 1.5 if on == "the pad" else 0.0)],
                           clearance=1.5 if on == "the part" else 0.0)
    got = vias(b, tmp_path / "asked")
    assert got and not [v["at"] for v in got if Point(v["at"]).buffer(v["size"] / 2).distance(pad) < 1.5 - 1e-6]


def test_vias_left_out_for_good_are_counted_and_the_reason_given(tmp_path):
    """KiCad has rejected every place tried for three of a stitching fix's vias, and the check has used up its rounds. The fix then offers
    the vias that passed and no others, shows the three places, and says in its one line how many it leaves out and what KiCad said, so
    that the user can see which rule of theirs stands in the way. Wrong: a third of the vias vanish without a word (uverter-microinverter:
    47 of 158), and the user believes the ground is stitched."""
    from emc_advisor import drc

    board = usb_board().save(tmp_path)
    (f,) = [f for f in analyse(board)[1]["findings"] if f["check"] == "stitching"]
    vias = f["preview"]["vias"]
    drop, keep = vias[:3], vias[3:]
    said = "clearance: Clearance violation (rule 'hv_to_earth' clearance 6.3000 mm; actual {:.4f} mm)"
    verdicts = {v["key"]: drc._verdict(None) for v in keep}
    verdicts[drop[0]["key"]] = {**drc._verdict(None), "ok": False, "errors": [said.format(4.0)], "last": {
        "finding": f["id"], "keep": [v["key"] for v in keep],
        "drop": [(tuple(v["at"]), f'KiCad rejected every via tried here, the last one with "{said.format(4 + k / 10)}"') for k, v in enumerate(drop)]}}
    (g,) = [g for g in analyse(board, drc=verdicts)[1]["findings"] if g["check"] == "stitching"]
    p = g["preview"]
    assert {v["key"] for v in p["vias"]} == {v["key"] for v in keep}
    out = [u for u in p["unplaced"] if u["reason"].startswith("left out")]
    assert sorted(tuple(u["at"]) for u in out) == sorted(tuple(v["at"]) for v in drop) and all("hv_to_earth" in u["reason"] for u in out)
    assert "3 spots left out" in p["summary"] and "rule 'hv_to_earth' clearance 6.3000 mm" in p["summary"]
