"""Does a proposed fix leave the rest of the board as good as it was? Looked at as the page draws it: the vias, tracks and
removed copper of a proposal, held against the board's own description. ``test_files.py`` does the same with written files."""

import math

import pytest
from boards import CLEARANCE, CLOCK_ROLES, SCATTER_ROLES, Copper, buck, copper, isolated_board, scatter, supply_strip, usb_board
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
    was = Grid(pour)
    (trim,) = (p for p in ps if p["kind"] == "switch_trim")
    assert trim["variants"]
    for v in trim["variants"]:
        left = pour.difference(unary_union([Polygon(r).buffer(0.002) for e in v["edits"] for r in e["removed"]]))
        assert left.area < pour.area - 5
        for e in ends:
            assert left.buffer(1e-3).covers(e.intersection(pour))  # every pad keeps its copper
        now = Grid(left)
        assert now.width(*ends) >= was.width(*ends) - 0.12
        assert now.squares(*ends) <= was.squares(*ends) * 1.10 * 1.01  # 1 % for the grid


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
