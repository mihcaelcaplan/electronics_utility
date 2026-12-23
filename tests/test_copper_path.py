"""The shortest way along the copper, on made-up boards with a known answer."""

import math
import threading
import time

import pytest

from emc_advisor import copper_path as C
from emc_advisor import feed
from emc_advisor.board import load_board
from emc_advisor.pace import Superseded

from .test_return_path import C4, FULL, make


def board(tmp_path, planes, items, name="b"):
    return load_board(make(tmp_path, C4, planes, items, name=name))


def pin(ref, at, net="GND"):
    return ("fp", ref, ref, "x:part", at, [(0, 0, net)])


def way(b, a="A", z="B"):
    p = {x.footprint: x for x in b.pads}
    return C.Copper(b).way(p[a], p[z])


def test_straight_across_an_open_pour(tmp_path):
    w = way(board(tmp_path, {"F.Cu": [("GND", FULL)]}, [pin("A", (10, 10)), pin("B", (40, 30))]))
    assert w.joined and w.length == pytest.approx(math.dist((10, 10), (40, 30)), rel=0.001) and not w.vias


def test_close_around_the_end_of_a_slot(tmp_path):
    """A slot from the top down to y = 30, 4 mm wide."""
    w = way(board(tmp_path, {"F.Cu": [("GND", [(1, 1, 28, 39), (32, 1, 59, 39), (27, 30, 33, 39)])]}, [pin("A", (20, 10)), pin("B", (40, 10))]))
    assert w.length == pytest.approx(2 * math.dist((20, 10), (28, 30)) + 4, abs=0.05)


def test_along_a_trace_and_through_two_vias(tmp_path):
    items = [pin("A", (10, 10)), ("seg", "F.Cu", "GND", (10, 10), (12, 10)), ("via", "GND", (12, 10)), ("seg", "B.Cu", "GND", (12, 10), (12, 20)), ("seg", "B.Cu", "GND", (12, 20), (30, 20)),
             ("via", "GND", (30, 20)), ("seg", "F.Cu", "GND", (30, 20), (32, 20)), pin("B", (32, 20))]
    w = way(board(tmp_path, {}, items))
    assert w.vias == 2 and [l for l, _ in w.runs] == ["F.Cu", "B.Cu", "F.Cu"]
    assert w.length == pytest.approx(32, abs=0.2) and w.length <= 32  # it cuts the corner inside the trace


def test_copper_that_only_crosses_on_another_layer_does_not_join(tmp_path):
    w = way(board(tmp_path, {}, [pin("A", (10, 10)), ("seg", "F.Cu", "GND", (10, 10), (20, 10)), ("seg", "B.Cu", "GND", (15, 5), (15, 20)), pin("B", (15, 20))]))
    assert not w.joined


def loop(b, unfilled=frozenset()):
    """C1 -> U1 (1 in, 2 out) and back on GND."""
    p = {(x.footprint, x.number): x for x in b.pads}
    return C.loop_ways(b, [("x", [p["C1", "1"], p["U1", "1"], p["U1", "2"], p["C1", "2"]], {"GND"})], unfilled)["x"]


LOOP = [("fp", "U1", "U1", "x:part", (20, 10), [(0, 0, "+5V"), (0, 2, "GND")]), ("fp", "C1", "C1", "x:part", (10, 10), [(0, 0, "+5V"), (0, 2, "GND")]), ("seg", "F.Cu", "+5V", (10, 10), (20, 10))]
AROUND = [("seg", "F.Cu", "GND", a, b) for a, b in (((20, 12), (20, 25)), ((20, 25), (10, 25)), ((10, 25), (10, 12)))]


def test_a_detour_of_the_return_is_shown(tmp_path):
    d = loop(board(tmp_path, {}, [*LOOP, *AROUND]))
    assert d["show"] and d["reason"] is None and d["length"] == pytest.approx(4 + 10 + 36, abs=0.5) and d["straight"] == pytest.approx(24)
    assert d["ground"] | {"length": 0} == {"net": "GND", "joined": True, "on": ["F.Cu"], "length": 0, "straight": 10.0, "at": []}


@pytest.mark.parametrize("near, code", [(1.0, "plane"), (5.0, None)])
def test_a_plane_with_a_via_close_to_each_end_hides_the_number(tmp_path, near, code):
    vias = [x for px, s in ((20, 1), (10, -1)) for x in (("via", "GND", (px + s * near, 12)), ("seg", "F.Cu", "GND", (px, 12), (px + s * near, 12)))]
    d = loop(board(tmp_path, {"In1.Cu": [("GND", FULL)]}, [*LOOP, *vias]))
    assert (d["reason"] or {"code": None})["code"] == code and (d["length"] is None) == (code == "plane")
    if not code:
        assert d["show"] and d["ground"]["on"] == ["F.Cu", "In1.Cu", "F.Cu"][:2] and len(d["ground"]["at"]) == 2


def test_the_plane_counts_under_the_way_out_too(tmp_path):
    """The plane has a gap between the two ground pads, but it is whole under the trace above it, where the current comes back."""
    vias = [x for px, s in ((20, 1), (10, -1)) for x in (("via", "GND", (px + s, 12)), ("seg", "F.Cu", "GND", (px, 12), (px + s, 12)))]
    d = loop(board(tmp_path, {"In1.Cu": [("GND", [(1, 1, 59, 10.9), (1, 1, 11, 39), (18, 1, 59, 39)])]}, [*LOOP, *vias]))
    assert d["reason"]["code"] == "plane"


def test_not_joined_is_said_and_an_empty_zone_says_nobody_can_tell(tmp_path):
    b = board(tmp_path, {}, LOOP)
    assert loop(b)["reason"]["code"] == "not_joined" and loop(b, {"GND"})["reason"]["code"] == "not_filled"
    assert not loop(b)["show"] and loop(b)["ground"]["joined"] is False


def test_another_pin_of_the_part_that_is_nearer_counts(tmp_path):
    items = [("fp", "U1", "U1", "x:part", (20, 10), [(0, 0, "+5V"), (0, 2, "GND"), (0, 4, "GND")]), *LOOP[1:], *AROUND[1:],
             ("seg", "F.Cu", "GND", (20, 25), (24, 25)), ("seg", "F.Cu", "GND", (24, 25), (24, 12)), ("seg", "F.Cu", "GND", (24, 12), (20, 12)), ("seg", "F.Cu", "GND", (20, 14), (10, 14))]
    leg = loop(board(tmp_path, {}, items))["legs"][1]
    assert leg["nearer_pads"] and leg["from"]["number"] == "3" and leg["length"] == pytest.approx(12, abs=0.5) and leg["straight"] == 10


def test_nothing_is_measured_again_while_the_copper_is_the_same(tmp_path, monkeypatch):
    b, known = board(tmp_path, {}, [*LOOP, *AROUND]), {}
    p = {(x.footprint, x.number): x for x in b.pads}
    ask = lambda b: C.loop_ways(b, [("x", [p["C1", "1"], p["U1", "1"], p["U1", "2"], p["C1", "2"]], {"GND"})], known=known)  # noqa: E731
    first, calls, was = ask(b), [], C.loop_way
    monkeypatch.setattr(C, "loop_way", lambda *a: calls.append(1) or was(*a))
    assert ask(b) == first and not calls
    b.tracks = [t for t in b.tracks if t.net != "GND"]
    assert ask(b)["x"]["reason"]["code"] == "not_joined" and calls


def test_the_loops_of_the_finder_can_be_asked_directly(tmp_path):
    from emc_advisor import loops as L
    from .test_rules import SOLID, buck, cap, coil, context
    b = make(tmp_path, C4, SOLID, [buck(), coil("L1", (30, 12), "BUCK_SW", "+3V3"), cap("C5", (33, 12), "+3V3", "GND"), cap("C1", (18.5, 20), "+12V", "GND")])
    ctx = context(b)
    d = C.of_loops(ctx, L.find_loops(ctx).loops)
    l, = L.find_loops(ctx).loops
    assert set(d) == {l.id} and d[l.id]["reason"]["code"] == "not_joined" and not d[l.id]["show"]


# ---- in the server ------------------------------------------------------------------------------------------


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from emc_advisor import server
    from .test_loops import BUCK
    from .test_rules import SOLID, cap

    monkeypatch.setattr(server, "state", server.State())
    monkeypatch.setattr(server.State, "start_check", lambda self: None)
    c = TestClient(server.app)
    c.path = make(tmp_path, C4, SOLID, [*BUCK, cap("C9", (18, 20), "+12V", "GND"), cap("C8", (18, 23), "+12V", "GND")])
    c.post("/api/open", json={"path": str(c.path)}).raise_for_status()
    return c


def copper(c, wait=True) -> dict:
    for _ in range(500):
        d = c.get("/api/loops/copper").json()
        if d["state"] != "working" or not wait:
            return d
        time.sleep(0.01)
    raise AssertionError("never ready")


def test_the_page_gets_it_for_the_path_as_it_is_and_never_an_old_one(client, monkeypatch):
    l = client.get("/api/loops").json()["loops"][0]
    before = client.get("/api/loops").json()
    d = copper(client)
    assert d["state"] == "ready" and d["loops"][l["id"]]["confirmed"] is False and client.get("/api/loops").json() == before
    go, was = threading.Event(), feed.of_loops
    monkeypatch.setattr(feed, "of_loops", lambda *a: go.wait(10) and was(*a))
    steps = [{k: s[k] for k in ("ref", "pin", "pad")} for s in l["steps"]]
    other = "C8" if l["cap"] == "C9" else "C9"
    v = client.post("/api/loops/validate", json={"id": l["id"], "swap": [l["cap"], other]}).json()
    client.post("/api/loops/decide", json={"action": "correct", "id": l["id"], "steps": v["sent"]}).raise_for_status()
    assert steps != v["sent"] and copper(client, wait=False) | {"sha1": 0} == {"sha1": 0, "state": "working", "loops": {}}  # not the number of the old path
    go.set()
    d = copper(client)
    refs = {x[k]["ref"] for x in d["loops"][l["id"]]["legs"] for k in ("from", "to")}
    assert d["loops"][l["id"]]["confirmed"] and other in refs and l["cap"] not in refs


def test_a_failure_is_said_once_and_leaves_the_loops_alone(client, monkeypatch):
    calls = []
    monkeypatch.setattr(feed, "of_loops", lambda *a: calls.append(1) and None or 1 / 0)
    assert copper(client)["state"] == "failed" and copper(client)["loops"] == {} and len(calls) == 1
    assert client.get("/api/loops").json()["loops"]


def test_outdated_fills_give_no_number(client, monkeypatch):
    from emc_advisor import server
    monkeypatch.setattr(type(server.state.history.current), "stale", property(lambda self: [1]))
    assert copper(client)["state"] == "fills_stale" and not copper(client)["loops"]


def test_a_newer_save_ends_the_work_and_what_was_measured_is_kept(tmp_path):
    b, known = board(tmp_path, {}, [*LOOP, *AROUND]), {}
    p = {(x.footprint, x.number): x for x in b.pads}
    ring = [p["C1", "1"], p["U1", "1"], p["U1", "2"], p["C1", "2"]]
    n = []

    def step():
        n.append(1)
        if len(known) == 1:
            raise Superseded("saved again")
    with pytest.raises(Superseded):
        C.loop_ways(b, [("x", ring, {"GND"}), ("y", ring[::-1], {"GND"})], known=known, step=step)
    assert len(known) == 1 and n


def test_a_nearer_pin_is_named_with_what_that_assumes(tmp_path):
    items = [("fp", "U1", "U1", "x:part", (20, 10), [(0, 0, "+5V"), (0, 2, "GND"), (0, 4, "GND")]), *LOOP[1:], *AROUND[1:], ("seg", "F.Cu", "GND", (20, 25), (24, 25)),
             ("seg", "F.Cu", "GND", (24, 25), (24, 12)), ("seg", "F.Cu", "GND", (24, 12), (20, 12)), ("seg", "F.Cu", "GND", (20, 14), (10, 14))]
    n, = loop(board(tmp_path, {}, items))["notes"]
    assert "U1 is measured from pin 3 instead of pin 2" in n and "assumes" in n and not loop(board(tmp_path, {}, [*LOOP, *AROUND], name="c"))["notes"]
