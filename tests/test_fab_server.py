"""The fab build picked in Setup, on the server: which verdicts count, and what is never shown as a pass."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from emc_advisor import fab_rules, server
from emc_advisor.project import Setup, load_setup, save_setup

from .test_core import BOARD
from .test_server_state import TWO, _moves, _two_moves, client, drc, passing_batch  # noqa: F401  (fixtures)

B = "jlcpcb-4l-1oz"
STACK = """(layer "In1.Cu" (type "copper") (thickness 0.035)) (layer "d2" (type "core") (thickness 1.1) (material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))
    (layer "In2.Cu" (type "copper") (thickness 0.035)) (layer "d3" (type "prepreg") (thickness 0.2) (material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))
    (layer "B.Cu" (type "copper")"""


def _plane(layer: str) -> str:
    r = "(pts (xy 0.5 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 0.5 29.5))"
    return (f'  (zone (net 1) (net_name "GND") (layer "{layer}") (uuid "z-{layer}") (connect_pads (clearance 0.2)) (min_thickness 0.2) (fill yes)'
            f' (polygon {r}) (filled_polygon (layer "{layer}") {r}))\n')


def four(text: str) -> str:
    """The shared 2-layer test board with two ground planes inside."""
    return (text.replace('(0 "F.Cu" signal) (2 "B.Cu" signal)', '(0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)')
            .replace("(thickness 1.51)", "(thickness 0.2)").replace('(layer "B.Cu" (type "copper")', STACK)
            .replace("  (gr_rect", _plane("In1.Cu") + _plane("In2.Cu") + "  (gr_rect", 1))


BOARD4, TWO4 = four(BOARD), four(TWO)
SUMMARY = {"build": B, "ran": True, "meets": True, "categories": [], "last_gate": fab_rules.LAST_GATE, "message": "m"}


def verdict(ok=True, build=None, text="too close", kind=None):
    fab = None if not build else "passed" if ok else "failed"
    return {"ok": ok, "errors": [] if ok else [text], "warnings": [], "project": "passed" if ok or build else "failed", "fab": fab,
            "notes": [] if ok else [{"kind": kind or ("fab_error" if build else "project_error"), "text": text}]}


class Gate:
    """Stands in for kicad-cli. ``say`` decides each verdict; ``hold`` keeps a check with that build waiting."""

    def __init__(self):
        self.builds, self.say, self.hold = [], (lambda key, build: verdict(build=build)), {}

    def verify(self, path, vias, tracks=None, zones=None, moves=None, build=None):
        self.builds.append(build)
        if build in self.hold:
            self.hold[build].wait(20)
        keys = [x.key for x in [*vias, *(tracks or []), *(zones or [])]] + [m.id for m in moves or []]
        return {k: self.say(k, build) for k in keys}

    def verify_moves(self, path, moves, build=None):
        return self.verify(path, [], moves=moves, build=build)


@pytest.fixture()
def gate(monkeypatch):
    g = Gate()
    monkeypatch.setattr(server, "verify", g.verify)
    monkeypatch.setattr(server, "verify_moves", g.verify_moves)
    monkeypatch.setattr(server, "fab_on_board", lambda path, build, text=None: {})
    monkeypatch.setattr(server, "board_summary", lambda path, build, result=None: dict(SUMMARY))
    return g


@pytest.fixture()
def c(tmp_path: Path, monkeypatch, gate):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(server, "state", server.State())
    p = tmp_path / "t.kicad_pcb"
    p.write_text(TWO4)
    c = TestClient(server.app)
    c.post("/api/open", json={"path": str(p)}).raise_for_status()
    c.board = p
    return c


def settled(c) -> dict:
    for _ in range(400):
        s = c.get("/api/status").json()["check"]["state"]
        a = c.get("/api/analysis").json()
        if s != "running" and (not a["fab"]["order"] or a["fab"]["order"]["state"] == "done"):
            return a
        time.sleep(0.02)
    raise AssertionError("the check never finished")


def fixes(a: dict) -> list[dict]:
    return [f["preview"] for f in a["findings"] if f.get("preview")]


def pick(c, build):
    return c.post("/api/setup", json={"fab_build": build})


# ---- picking ------------------------------------------------------------------------------------------


def test_no_fab_is_the_default_and_one_is_only_suggested(c, gate):
    a = settled(c)
    assert (a["fab"]["build"], a["fab"]["suggested"], a["fab"]["order"]) == ("", B, None)
    assert fixes(a) and all((p["drc"], p["rules"]["project"], p["rules"]["fab"]) == ("passed", "passed", "none") for p in fixes(a))
    assert set(gate.builds) == {""} and "last step" in a["fab"]["last_gate"]


def test_a_build_that_does_not_exist_or_is_for_other_layers_is_refused(c, monkeypatch):
    assert pick(c, "acme-2l").status_code == 422
    real = server.list_builds()
    monkeypatch.setattr(server, "list_builds", lambda layers=None: [{**b, "layers": 6} for b in real])
    r = pick(c, B)
    assert r.status_code == 422 and "6 copper layers" in r.json()["detail"] and load_setup(c.board).fab_build == ""


def test_a_sidecar_with_an_unknown_build_means_not_checked(tmp_path):
    p = tmp_path / "t.kicad_pcb"
    save_setup(p, Setup(fab_build=B))
    assert load_setup(p).fab_build == B
    side = next(tmp_path.glob("*.json"))
    side.write_text(side.read_text().replace(B, "gone-4l"))
    assert load_setup(p).fab_build == ""


# ---- old verdicts ---------------------------------------------------------------------------------------


def test_a_verdict_without_the_fab_is_never_shown_as_a_fab_pass(c, gate):
    _two_moves(c)
    settled(c)
    gate.hold[B] = threading.Event()
    pick(c, B).raise_for_status()
    a = c.get("/api/analysis").json()
    assert fixes(a) and all((p["drc"], p["rules"]["project"], p["rules"]["fab"]) == ("pending",) * 3 for p in fixes(a))
    assert all(m["drc"] == "pending" and not m["rules"] for m in _moves(c, settled=False)["moves"])
    gate.hold.pop(B).set()
    a = settled(c)
    assert all(p["rules"]["fab"] == "passed" for p in fixes(a)) and a["fab"]["order"]["summary"]["ran"]
    assert all(m["rules"]["fab"] == "passed" for m in _moves(c)["moves"])
    pick(c, "").raise_for_status()  # and back: the fab's passes are gone too
    assert all(p["rules"]["fab"] == "none" for p in fixes(settled(c))) and c.get("/api/analysis").json()["fab"]["order"] is None


def test_a_check_in_flight_when_the_build_changes_is_thrown_away(c, gate):
    settled(c)
    slow = gate.hold[B] = threading.Event()
    gate.say = lambda key, build: verdict(ok=not build, build=build)
    pick(c, B).raise_for_status()
    for _ in range(500):
        if B in gate.builds:
            break
        time.sleep(0.01)
    assert B in gate.builds
    pick(c, "").raise_for_status()
    a = settled(c)
    slow.set()
    time.sleep(0.3)
    a = settled(c)
    assert fixes(a) and all((p["drc"], p["rules"]["fab"], p["rules"]["rejected"]) == ("passed", "none", []) for p in fixes(a))
    assert all(v["fab"] is None for v in server.state.drc.values())


def test_changed_project_rules_make_the_board_stale_and_check_again(c, gate):
    settled(c)
    n = len(gate.builds)
    c.board.with_suffix(".kicad_dru").write_text('(version 1)\n(rule "x" (constraint clearance (min 0.3mm)))\n')
    assert c.get("/api/status").json()["stale"]
    c.post("/api/reanalyse").raise_for_status()
    settled(c)
    assert len(gate.builds) > n and not c.get("/api/status").json()["stale"]


# ---- could not run -----------------------------------------------------------------------------------------


def test_a_check_that_could_not_run_is_no_pass_and_can_be_repeated(c, gate):
    settled(c)

    def lost(key, build):
        e = fab_rules.FabCheckUnavailable("The fab check could not run: KiCad is gone.")
        e.project_verdicts = {key: verdict()}
        raise e

    ok, gate.say = gate.say, lost
    pick(c, B).raise_for_status()
    a = settled(c)
    assert c.get("/api/status").json()["check"]["state"] == "unavailable" and server.state.drc == {}
    for p in fixes(a):
        assert p["drc"] == "unavailable" and p["rules"]["fab"] == "not_run" and "KiCad is gone" in p["rules"]["reason"]
    f = next(f for f in a["findings"] if f.get("preview"))
    assert c.post("/api/decide", json={"id": f["id"], "action": "accept"}).status_code == 409
    gate.say = ok
    c.post("/api/check/retry").raise_for_status()
    assert all(p["drc"] == "passed" and p["rules"]["fab"] == "passed" for p in fixes(settled(c)))


def test_what_a_check_said_about_one_board_is_not_shown_on_the_next(c, gate, tmp_path):
    gate.say = lambda *a: (_ for _ in ()).throw(server.DrcUnavailable("the first board's rules are broken"))
    c.post("/api/check/retry").raise_for_status()
    c.board.with_suffix(".kicad_dru").write_text("(version 1)\n(rule x (constraint clearance (min 1mm)))\n")
    c.post("/api/reanalyse").raise_for_status()
    settled(c)
    assert c.get("/api/status").json()["check"]["state"] == "unavailable"
    empty = tmp_path / "empty" / "e.kicad_pcb"  # nothing to fix on it
    empty.parent.mkdir()
    empty.write_text(four(BOARD).split("  (footprint")[0] + '  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts") (uuid "e"))\n)\n')
    c.post("/api/open", json={"path": str(empty)}).raise_for_status()
    assert c.get("/api/status").json()["check"] == {"state": "done", "message": ""}


def test_the_reply_to_picking_a_fab_says_the_board_is_being_checked(c, gate, monkeypatch):
    settled(c)
    go = threading.Event()
    monkeypatch.setattr(server, "fab_on_board", lambda *a, **k: go.wait(20) and {})
    assert pick(c, B).json()["fab"]["order"]["state"] == "running"
    go.set()
    assert settled(c)["fab"]["order"]["summary"]["meets"]


def test_a_move_that_could_not_be_checked_stops_the_write(c, gate):
    settled(c)
    gate.say = lambda *a: (_ for _ in ()).throw(server.DrcUnavailable("the rule \"x\" could not be read"))
    _two_moves(c)
    ms = _moves(c)["moves"]
    assert all(m["drc"] == "unchecked" and m["rules"]["project"] == "not_run" for m in ms)
    r = c.post("/api/batch/apply", json={"target": "board"})
    assert r.status_code in (409, 503) and c.board.read_text() == TWO4


def test_a_rejected_spot_says_which_rule_it_broke(c, gate):
    settled(c)
    seen = set()

    def once(key, build):  # the first spot of each breaks the fab's rule, the next is fine
        first = len(gate.builds) <= n + 1
        seen.add(key)
        return verdict(ok=not first, build=build)

    n = len(gate.builds)
    gate.say = once
    pick(c, B).raise_for_status()
    a = settled(c)
    assert seen and server.state.rejected
    assert all(x["kind"] == "fab_error" for p in fixes(a) for x in p["rules"]["rejected"])


def test_a_file_too_new_for_this_kicad_is_not_checked_at_all(tmp_path, monkeypatch, gate):
    from fastapi.testclient import TestClient

    real = server.analyse

    def old(*a, **k):
        b, r = real(*a, **k)
        r["warnings"] = [*r["warnings"], {"code": "kicad_too_old", "severity": "warning", "message": "This file needs KiCad 10."}]
        return b, r

    monkeypatch.setattr(server, "analyse", old)
    monkeypatch.setattr(server, "state", server.State())
    p = tmp_path / "t.kicad_pcb"
    p.write_text(BOARD4)
    save_setup(p, Setup(fab_build=B))
    c = TestClient(server.app)
    c.post("/api/open", json={"path": str(p)}).raise_for_status()
    a = settled(c)
    assert gate.builds == [] and all(p["drc"] == "unavailable" for p in fixes(a))
    s = a["fab"]["order"]["summary"]
    assert (s["ran"], s["meets"]) == (False, None) and "KiCad 10" in s["message"]


# ---- writing -------------------------------------------------------------------------------------------------


def test_the_build_goes_with_the_write_and_into_the_record(c, gate):
    settled(c)
    pick(c, B).raise_for_status()
    settled(c)
    _two_moves(c)
    gate.builds.clear()
    r = c.post("/api/batch/apply", json={"target": "board"})
    r.raise_for_status()
    assert gate.builds[0] == B and r.json()["record"]["fab_build"] == B


def test_an_existing_copy_is_replaced_only_when_told(client, passing_batch):  # noqa: F811
    _two_moves(client)
    copy = client.board.with_name("t-emc.kicad_pcb")
    copy.write_text("mine")
    r = client.post("/api/batch/apply", json={"target": "copy"})
    assert r.status_code == 409 and "already exists" in r.json()["detail"] and copy.read_text() == "mine"
    client.post("/api/batch/apply", json={"target": "copy", "overwrite": True}).raise_for_status()
    assert copy.read_text() != "mine"


def test_the_roll_back_record_is_saved_before_the_board_changes(client, passing_batch, monkeypatch):  # noqa: F811
    _two_moves(client)
    real, at_write = server._write_in_place, []

    def write(path, text, hook, base_sha=None):
        at_write.extend(load_setup(path).batches)
        real(path, text, hook, base_sha)
        monkeypatch.setattr(server, "save_setup", lambda *a: (_ for _ in ()).throw(OSError("disk full")))

    monkeypatch.setattr(server, "_write_in_place", write)
    r = client.post("/api/batch/apply", json={"target": "board"})
    assert r.status_code == 500 and "can be rolled back" in r.json()["detail"] and client.board.read_text() != TWO
    assert len(at_write) == 1 and at_write[0]["unfinished"] and [b["id"] for b in load_setup(client.board).batches] == [at_write[0]["id"]]
    monkeypatch.undo()


def test_no_record_no_write(client, passing_batch, monkeypatch):  # noqa: F811
    _two_moves(client)
    monkeypatch.setattr(server, "save_setup", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    r = client.post("/api/batch/apply", json={"target": "board"})
    assert r.status_code == 500 and "nothing was written" in r.json()["detail"] and client.board.read_text() == TWO


def test_a_failed_write_leaves_no_record(client, passing_batch, monkeypatch):  # noqa: F811
    _two_moves(client)
    monkeypatch.setattr(server, "_write_in_place", lambda *a, **k: (_ for _ in ()).throw(server.HTTPException(409, "saved meanwhile")))
    assert client.post("/api/batch/apply", json={"target": "board"}).status_code == 409
    assert load_setup(client.board).batches == [] and client.board.read_text() == TWO


# ---- the planners ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("own, build, hole, dia", [({}, "", 0.2, 0.25), ({}, B, 0.2, 0.25), ({"min_through_hole_diameter": 0.1, "min_via_diameter": 0.1}, "", 0.1, 0.1),
                                                   ({"min_through_hole_diameter": 0.1, "min_via_diameter": 0.1}, B, 0.15, 0.25),
                                                   ({"min_through_hole_diameter": 0.4, "min_via_diameter": 0.8}, B, 0.4, 0.8)])
def test_the_stricter_limit_wins(tmp_path, own, build, hole, dia):
    from emc_advisor.board import load_board
    from emc_advisor.fixes import design_rules

    p = tmp_path / "t.kicad_pcb"
    p.write_text(BOARD)
    p.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {"rules": own}}}))
    save_setup(p, Setup(fab_build=build))
    r = design_rules(load_board(p))
    assert r.via_drill >= hole - 1e-9 and r.via_size >= dia - 1e-9 and ("JLCPCB" in r.source) == bool(build)
    print(r)


# ---- the last round ------------------------------------------------------------------------------------


@pytest.fixture()
def wide(c):
    """The board with a second ground pour, so that one fix has many stitching vias."""
    from .test_more_fixes import FRONT_GND

    text = BOARD.replace("  (zone (net 1)", FRONT_GND.replace("xy 19", "xy 39") + "  (zone (net 1)", 1)
    c.board.write_text(text)
    c.post("/api/open", json={"path": str(c.board)}).raise_for_status()
    return c


def _stitch(a: dict) -> dict:
    return next(f["preview"] for f in a["findings"] if f["check"] == "stitching")


def _places(p: dict) -> set:
    return {tuple(v["at"]) for v in p["vias"]}


def test_a_spot_that_never_works_is_left_out_and_the_other_vias_pass(wide, gate):
    """jellyfish-opp: one or two bad spots once sank a fix with 80 good vias."""
    first = _stitch(settled(wide))
    bad = min(_places(first))
    near = lambda at: abs(at[0] - bad[0]) < 3 and abs(at[1] - bad[1]) < 3  # noqa: E731
    at = lambda key: tuple(float(x) for x in key.split("@")[1].split("/")[0].split(","))  # noqa: E731
    gate.say = lambda key, build: verdict(ok=not ("@" in key and near(at(key))), build=build, text="Items shorting two nets")
    ran = []
    verify = gate.verify
    server.verify = lambda *a, **k: ran.append({x.key for x in a[1]}) or verify(*a, **k)  # the fixture puts the real one back
    pick(wide, "jlcpcb-2l-1oz").raise_for_status()
    a = settled(wide)
    p = _stitch(a)
    assert p["drc"] == "passed" and len(p["vias"]) >= 2 and not any(near(q) for q in _places(p))
    out = [u for u in p["unplaced"] if u["reason"].startswith("left out")]
    assert out and near(out[0]["at"]) and 'KiCad rejected every via tried here, the last one with "Items shorting two nets"' in out[0]["reason"] and "left out" in p["summary"]
    assert {v["key"] for v in p["vias"]} <= ran[-1] and not any(near(at(k)) for k in ran[-1])  # exactly this set was clean in a last run
    assert len(ran) > server.ROUNDS and wide.get("/api/status").json()["check"]["state"] == "done"


def test_a_fix_with_mostly_bad_spots_is_still_set_aside(wide, gate):
    settled(wide)
    gate.say = lambda key, build: verdict(ok=False, build=build)
    pick(wide, "jlcpcb-2l-1oz").raise_for_status()
    p = _stitch(settled(wide))
    assert p["drc"] == "unavailable" and "stops after" in p["rules"]["reason"]


def test_creepage_is_measured_in_a_last_run_and_nothing_passes_before_it(c, gate, monkeypatch):
    settled(c)
    runs, fail = [], [1]
    verify = gate.verify

    def spy(path, *a, **k):
        light = server.kicad_run.current().light
        runs.append((light, {p["drc"] for p in fixes(c.get("/api/analysis").json())}, c.get("/api/status").json()["check"]["message"]))
        ok = light or not fail or fail.pop() is None  # the first run with the creepage rule finds something
        gate.say = lambda key, build: verdict(ok=ok, build=build)
        return verify(path, *a, **k)

    monkeypatch.setattr(server, "verify", spy)
    c.board.with_suffix(".kicad_dru").write_text('(version 1)\n(rule "hv" (constraint creepage (min 6.3mm)))\n')
    c.post("/api/open", json={"path": str(c.board)}).raise_for_status()
    a = settled(c)
    assert [light for light, *_ in runs] == [True, False, False]  # once it failed, it stays in
    assert all("passed" not in seen for _, seen, _ in runs) and all(p["drc"] == "passed" for p in fixes(a))
    assert "left out while spots are searched for" in runs[0][2] and "includes it" in runs[1][2]
