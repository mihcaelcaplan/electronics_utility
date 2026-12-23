"""A capacitor that shortens a hot loop, on the small project of test_stitch_caps and against the real kicad-cli. The loop is drawn
there by the user: U1's supply pin, U1's ground pin, and C1, which is far away."""

from __future__ import annotations

import pytest
from shapely.geometry import box

from emc_advisor import drc, isolation, loop_caps, loops, server
from emc_advisor import schematic as sc
from emc_advisor import stitch_caps as caps
from emc_advisor.analysis import build_context
from emc_advisor.board import load_board
from emc_advisor.project import load_setup, save_caps, save_setup

from .test_caps_server import client, do, kinds, rest  # noqa: F401
from .test_loop_steps import bridge
from .test_loops_general import diode
from .test_rules import cap, coil, context, isolated, make, part as fp_part
from .test_loops import C4, SOLID
from .test_stitch_caps import CHOSEN as STITCH, files, lock, netlist, paste, project, running, same_ids, setup  # noqa: F401

CHOSEN = STITCH | {"value": "1uF"}
pytestmark = pytest.mark.skipif(drc.kicad_cli() is None, reason="kicad-cli not installed")


def now(b):
    s = load_setup(b)
    return build_context(load_board(b), s)[0], s


def drawn(b, keep=True) -> str:
    """The user draws the loop; ``keep`` False: only the id it would have."""
    s = setup(b)
    ctx = build_context(load_board(b), s)[0]
    items, lid = loops.draw(ctx, [], [{"ref": "C1", "pin": "1"}, {"ref": "U1", "pin": "1"}, {"ref": "U1", "pin": "2"}, {"ref": "C1", "pin": "2"}], "GND")
    s.loops = loops.dump_loops(items) if keep else {}
    save_setup(b, s)
    return lid


def add(b, lid, state=None, **kw):
    state = caps.new_state() if state is None else state
    p = loop_caps.plan(b, load_setup(b), lid, CHOSEN)
    return state, p, loop_caps.accept(b, load_setup(b), state, lid, CHOSEN, plan_=p, shown={(f.id, f.at) for f in p.fixes}, save=lambda s: save_caps(b, s), **kw)


def test_the_loop_gets_short_and_undo_is_exact(project):  # noqa: F811
    b = project()
    lid = drawn(b)
    before, item = files(b), load_setup(b).loops
    long = loop_caps.measured(ctx := now(b)[0], loops.get_loop(ctx, lid))
    state, p, r = add(b, lid)
    f, = p.fixes
    assert r["status"] == "written" and f.loop["before"] == long and f.loop["volts"] == 3.3 and "3.3 V between +3V3 and GND" in f.rating
    ctx, s = now(b)
    l, ref = loops.get_loop(ctx, lid), r["caps"][0]["ref"]
    got = loop_caps.measured(ctx, l)
    assert l.cap.ref == ref and l.yours and got == {**f.loop["after"], "ref": ref} and got["whole"] < long["whole"] / 4
    assert set(netlist(b).of(ref).values()) == {"+3V3", "GND"} and sc.HEADINGS - {sc.HEADING} <= set(b.with_suffix(".kicad_sch").read_text().split('"'))
    assert caps.undo(b, state, state["batches"][0]["id"], save=lambda s: save_caps(b, s)) == {"left": [], "notes": []}
    assert files(b) == before and load_setup(b).loops == item


def test_what_the_user_said_since_then_stays(project):  # noqa: F811
    b = project()
    lid = drawn(b)
    state, _, _ = add(b, lid)
    s = load_setup(b)
    s.loops["items"][0]["note"] = "mine"
    save_setup(b, s)
    kept = load_setup(b).loops
    r = caps.undo(b, state, state["batches"][0]["id"])
    assert "You changed the loop since" in r["notes"][0] and load_setup(b).loops == kept


@pytest.mark.parametrize("part, volts, why, words", [
    (CHOSEN | {"value": "10nF"}, None, "part", "too small"),
    (CHOSEN | {"value": "1uF 4V"}, None, "part", "rated 4 V"),
])
def test_a_part_that_does_not_do_is_refused(project, part, volts, why, words):  # noqa: F811
    b = project()
    p = loop_caps.plan(b, setup_with(b), drawn(b), part, volts)
    assert not p.fixes and p.refused[0]["why"] == why and words in p.refused[0]["reason"]


def setup_with(b):
    drawn(b)
    return load_setup(b)


def test_no_part_is_chosen_for_the_user(project):  # noqa: F811
    b = project()
    with pytest.raises(caps.Refused, match="pick a capacitor first"):
        loop_caps.plan(b, setup_with(b), drawn(b), {})


def test_the_voltage_is_asked_for(project):  # noqa: F811
    b = project(rail="VBUS")
    lid, s = drawn(b), setup_with(b)
    p = loop_caps.plan(b, s, lid, CHOSEN)
    assert not p.fixes and p.refused[0]["why"] == "volts" and "VBUS and GND" in p.refused[0]["reason"]
    assert loop_caps.plan(b, s, lid, CHOSEN, 12.0).fixes[0].loop["volts"] == 12
    assert loop_caps.plan(b, s, lid, CHOSEN, 48.0).refused[0]["why"] == "part"  # the library says 50 V
    assert loop_caps.plan(b, s, lid, CHOSEN, 325.0).refused[0]["why"] == "high"


def test_less_than_a_fifth_is_no_offer(project, monkeypatch):  # noqa: F811
    b = project()
    lid = drawn(b)
    monkeypatch.setattr(loop_caps, "TOO_LITTLE", 0.97)
    p = loop_caps.plan(b, load_setup(b), lid, CHOSEN)
    assert not p.fixes and p.refused[0]["why"] in ("gain", "room")


def test_the_way_through_the_board_counts():
    pad = lambda *on: part_pad(on)  # noqa: E731
    assert loop_caps.sides([pad("F.Cu"), pad("F.Cu"), pad("B.Cu"), pad("B.Cu")]) == 2
    assert loop_caps.sides([pad("F.Cu"), pad("F.Cu", "B.Cu"), pad("B.Cu"), pad("F.Cu", "B.Cu")]) == 2
    assert loop_caps.sides([pad("F.Cu"), pad("F.Cu", "B.Cu")]) == 0


def part_pad(on):
    from types import SimpleNamespace

    return SimpleNamespace(layers=list(on))


# ---- through the server ------------------------------------------------------------------------------------------------


PICK = {"lib_id": CHOSEN["lib_id"], "value": CHOSEN["value"], "footprint": CHOSEN["footprint"]}


def opened(client, b, monkeypatch):  # noqa: F811
    lid = drawn(b)
    monkeypatch.setattr(server.kicad_bridge, "reload_hook", lambda p: None)
    client.post("/api/open", json={"path": str(b)}).raise_for_status()
    client.board = b
    return lid


def test_plan_accept_and_undo_through_the_server(client, project, monkeypatch):  # noqa: F811
    b = project()
    lid = opened(client, b, monkeypatch)
    before, item = files(b), load_setup(b).loops
    req = {"loop": lid, "part": PICK}
    v = do(client, "loop/accept", **req)  # nothing was shown yet
    assert v["last"]["status"] == "shown" and v["last"]["loop"] == lid and files(b) == before and v["loop"]["current"]
    v = do(client, "loop/plan", **req)
    c, = v["loop"]["caps"]
    assert v["loop"]["loop"] == lid and v["plan"] is None and c["loop"]["after"]["whole"] < c["loop"]["before"]["whole"] / 4 and "3.3 V" in c["rating"]
    v = do(client, "loop/accept", **req)
    assert v["last"]["ok"] and v["last"]["loop"] == lid and v["batches"][0]["loop"] == lid and v["caps"][0]["at"] == c["at"] and not v["loop"]["current"]
    assert load_setup(b).parts == {"stitch_cap": STITCH}  # what was picked here is not the stitching capacitor
    v = do(client, "undo", batch=v["batches"][0]["id"])
    assert v["last"]["ok"] and v["last"]["notes"] == [] and files(b) == before and load_setup(b).loops == item


def test_only_for_a_loop_the_user_confirmed(client, project, monkeypatch):  # noqa: F811
    b = project()
    opened(client, b, monkeypatch)
    r = client.post("/api/caps/loop/plan", json={"loop": "0" * 12, "part": PICK})
    assert r.status_code == 409 and "confirm this loop first" in r.json()["detail"]


def test_a_new_reference_from_pasting_reaches_the_loop(client, project, monkeypatch):  # noqa: F811
    b = project()
    lid = opened(client, b, monkeypatch)
    lk = lock(b)
    do(client, "loop/plan", loop=lid, part=PICK)
    v = do(client, "loop/accept", loop=lid, part=PICK)
    c, = v["caps"]
    assert c["status"] == "waiting" and v["paste"]
    text = v["paste"][0]["text"] if "text" in v["paste"][0] else v["paste"][0]["clipboard"]
    paste(b.with_suffix(".kicad_sch"), text, v["paste"][0].get("path", "/"), refs={c["ref"]: "C77"})
    lk.unlink()
    v = rest(client)
    assert v["caps"][0]["ref"] == "C77" and v["caps"][0]["status"] == "written"
    assert "C77" in str(load_setup(b).loops) and loops.get_loop(now(b)[0], lid).cap.ref == "C77"


# ---- the other side of an isolation gap, the mains and high voltages -----------------------------------------------------


def test_one_side_by_what_separates_and_not_by_the_circuit_alone(tmp_path):
    ctx = context(isolated(tmp_path))
    assert isolation.may_join(ctx, "+12V", "GND")["code"] == "gap" and isolation.may_join(ctx, "+12V", "PGND") is None
    off, other = isolation.forbidden(ctx, "+12V", "PGND"), isolation.other_side(ctx, "+12V", "PGND")
    assert off.covers(box(5, 5, 25, 35)) and not off.covers(box(40, 5, 45, 30)) and other.distance(box(45, 9, 46, 12)) > 8
    pin = box(44.8, 9.8, 45.2, 10.2)
    assert list(isolation.way_clear(ctx, "+12V", "PGND", pin, [47.0, 10.0], [12.0, 12.0])) == [True, False]


@pytest.mark.parametrize("supply, code", [("+48V", None), ("+155V", None), ("+325V", "high"), ("+HV", "high"), ("HV_EN", None)])
def test_no_place_above_the_limit(tmp_path, supply, code):
    ctx = context(make(tmp_path, C4, SOLID, [cap("C1", (20, 20), supply, "GND")]))
    got = isolation.may_join(ctx, supply, "GND")
    assert (got and got["code"]) == code and (not got or got["text"].endswith("Choose a part rated for it."))


def bridge_of_four(value):
    return [fp_part("J1", (5, 5), (0, 0, "A"), (0, 5, "N"), lib="x:Screw"), cap("C9", (10, 5), "A", "N", value=value), diode("D1", (20, 5), "A", "VDC"), diode("D2", (20, 10), "N", "VDC"),
            diode("D3", (20, 15), "GND", "A"), diode("D4", (20, 20), "GND", "N"), cap("C1", (30, 10), "VDC", "GND", value="100uF"), coil("L1", (40, 10), "VDC", "VOUT")]


def test_the_mains_are_followed_through_single_diodes(tmp_path):
    ctx = context(make(tmp_path, C4, SOLID, bridge_of_four("0.15uF X2")))
    assert isolation.may_join(ctx, "VDC", "GND")["code"] == "mains"
    ctx = context(make(tmp_path, C4, SOLID, bridge_of_four("0.15uF X7R"), name="low"))
    assert isolation.may_join(ctx, "VDC", "GND") is None


def test_the_voltage_is_always_said():
    assert isolation.rating_words(48, "+48V", "GND") == "There are 48 V between +48V and GND. Pick a part that is rated clearly above that, for 60 V or more."
    assert "not known here" in isolation.rating_words(None, "VBUS", "GND")


def test_a_low_voltage_by_name_on_the_mains_side_but_not_by_the_user(tmp_path):
    ctx = context(make(tmp_path, C4, SOLID, [*bridge_of_four("0.15uF X2"), cap("C2", (45, 20), "+12V", "GND")]))
    assert isolation.may_join(ctx, "+12V", "GND") is None and isolation.may_join(ctx, "VDC", "GND", 12.0)["code"] == "mains"


def test_no_ring_round_the_nets_of_the_loop_itself(tmp_path):
    ctx = context(isolated(tmp_path))
    every, some = isolation.forbidden(ctx, "+12V", "PGND"), isolation.forbidden(ctx, "+12V", "PGND", ("PRI",))
    assert every.covers(some) and every.area >= some.area


# ---- what the place must keep off, and that nobody is told to move the new part at once -----------------------------------


def stands(tmp_path, *more, at=(24.0, 16.0), turn=180, planes=None, name="b"):
    """C3 of a half-bridge, moved to ``at``. Turned by 180: GND on the left, +24V on the right, towards the transistor."""
    path = make(tmp_path, C4, planes or SOLID, bridge(cap("C3", (12, 30), "+24V", "GND", value="1uF"), ("via", "GND", (30, 21)), *more), name=name)
    ctx = context(path)
    ctx.user_loops = loops.confirm(ctx, [], loops.find_loops(ctx).loops[0].id)
    loops.refresh(ctx, ctx.user_loops)
    return loop_caps.can_stand(ctx, loops.find_loops(ctx).loops[0], "C3", at, turn)


def test_what_keeps_a_part_from_standing_there(tmp_path):
    assert stands(tmp_path) is None and stands(tmp_path, turn=270, name="t") is None
    assert stands(tmp_path, turn=0, name="u")["code"] == "cut_off"  # its own GND pad is in the way
    screw = fp_part("H1", (26.5, 16), (0, 0, ""), lib="MountingHole:MountingHole_3.2mm_M3")
    path = make(tmp_path, C4, SOLID, [screw], name="screw")
    path.write_text(path.read_text().replace("smd rect (at 0 0) (size 0.6 0.4)", "np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2)"))
    (head, who), = caps._solid(load_board(path), "F")
    assert who == "the screw at H1" and head.bounds[0] == pytest.approx(23.3, abs=0.01)  # the head, not the hole
    got = stands(tmp_path, fp_part("U9", (24, 16), (-1, -1, ""), (1, 1, "")), name="part")
    assert got["code"] == "part" and got["text"] == "U9" and got["at"] == [24.0, 16.0]


def test_pads_with_a_hole_keep_clear_on_every_layer(tmp_path, monkeypatch):
    """A trace of another net on the back is no matter for flat pads, but it is for pins."""
    more = [("seg", "B.Cu", "+5V", (22, 16), (26, 16))]
    assert stands(tmp_path, *more) is None
    real = load_board

    def pins(path):
        b = real(path)
        for p in next(f for f in b.footprints if f.ref == "C3").pads:
            p.drill = 0.3
        return b
    monkeypatch.setattr("tests.test_rules.load_board", pins)
    got = stands(tmp_path, *more, name="pins")
    assert got["code"] == "trace" and "+5V" in got["text"]


def test_a_pour_of_another_net_is_not_cut_in_two(tmp_path):
    strip = SOLID | {"F.Cu": [("+24V", [(23.25, 5, 23.75, 35)])]}
    ends = [cap("C8", (23.5, 6), "+24V", "+24V"), cap("C9", (23.5, 34), "+24V", "+24V")]
    got = stands(tmp_path, *ends, planes=strip)
    assert got and got["code"] == "pour" and "+24V pour" in got["text"], got


@pytest.mark.parametrize("what, drawn", [("motor", True), ("shield by its name", False), ("module with pins", False), ("can with flat pads", False), ("small", False)])
def test_an_outline_is_no_body_but_a_shield_or_a_module_is(tmp_path, what, drawn):
    """A motor's footprint covers the board and holds no place; a can or a module with parts beneath it does."""
    w = 15 if what == "small" else 29
    body = fp_part("H1", (30, 20), (-w, -19, "GND"), (w, 19, "GND"), lib="x:rf-shield" if "name" in what else "x:nema17")
    inside = [cap("C1", (20, 12), "+5V", "GND"), cap("C2", (25, 25), "+5V", "GND"), cap("C7", (35, 25), "+5V", "GND")]
    b = load_board(make(tmp_path, C4, SOLID, [body, *inside]))
    drill = {"module with pins": 1.0, "can with flat pads": 0.0}.get(what, 3.1)
    for p in next(f for f in b.footprints if f.ref == "H1").pads:
        p.drill = drill
    assert caps.outlines(b, "F") == ({"H1"} if drawn else set())
    big = max(g.area for g, who in caps._bodies(b, "F") if who == "H1")
    assert big < 1 if drawn else big > 400
    if drawn:  # its screws still are in the way
        assert [who for _, who in caps._solid(b, "F")] == ["the screw at H1"] * 2


@pytest.mark.parametrize("free", [True, False])
def test_the_next_step_does_not_move_the_new_capacitor(project, monkeypatch, free):  # noqa: F811
    """What a user met on a real board: a place was offered, and once the part stood there the next step had it moved."""
    b = project()
    lid = drawn(b)
    best = loop_caps.plan(b, load_setup(b), lid, CHOSEN).fixes[0]
    to = best.at if free else (6.0, 15.0)  # under U1
    worse = (best.at[0], best.at[1] + 4)
    find = loop_caps.LoopSpots.find

    def far(self, c, others, banned, many=None):  # a search that stops at a worse place
        if self.only is None:
            self.only = best.side, int(best.angle), worse
        return find(self, c, others, banned, many)

    def step(ctx, loop):
        cap_ = loops.get_loop(ctx, loop).cap
        fp = next(f for f in ctx.board.footprints if f.ref == cap_.ref)
        d = to[0] - fp.at[0], to[1] - fp.at[1]
        return {"kind": "move", "text": "", "confirm_first": False, "blockers": [], "need": None, "why": None, "move": {"ref": cap_.ref, "dx": d[0], "dy": d[1], "turn": 0}} if max(map(abs, d)) > 0.1 else None
    monkeypatch.setattr(loop_caps.LoopSpots, "find", far)
    monkeypatch.setattr(loops, "next_step", step)
    f, = loop_caps.plan(b, load_setup(b), lid, CHOSEN).fixes
    assert f.at == (best.at if free else worse) and f.loop["after"]["whole"] == pytest.approx(f.loop["after"]["length"])


def test_a_refusal_says_how_far_it_looked(project, monkeypatch):  # noqa: F811
    b = project()
    lid = drawn(b)
    monkeypatch.setattr(loop_caps.LoopSpots, "_connect", lambda self, c, jobs: [None] * len(jobs))
    r = loop_caps.plan(b, load_setup(b), lid, CHOSEN).refused[0]
    assert r["why"] == "room" and "up to 12 mm round the pins of U1" in r["reason"] and "In the way, the most frequent first" in r["reason"]
