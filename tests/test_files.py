"""What happens to the user's files? A board is weeks of work. The tool may write to it only when asked, only what it announced,
and must be able to take that back exactly."""

import contextlib
import json

import pytest
from boards import CLEARANCE, CLOCK_ROLES, buck, clock_board, copper, half_bridge, supply_strip, usb_board
from conftest import KICAD_PYTHON, ROOT, finding, locked, refill
from copper_sums import broken_or_shorted, clashes
from shapely.geometry import Point


def sidecar(board):
    return board.with_name(board.stem + ".emc-advisor.json")


def others(board) -> dict:
    """Every file beside the board except the tool's own setup file and restore points."""
    return {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in board.parent.rglob("*") if f.is_file() and f != sidecar(board) and "-emc-restore" not in str(f)}


def write(app, target="board", **extra) -> dict:
    return app.ok("POST", "/api/batch/apply", {"target": target, **extra})["record"]


def roll_back(app, record) -> None:
    app.ok("POST", "/api/batch/rollback", {"batch_id": record["id"]})


# ---- without a write -------------------------------------------------------------------------------------


def test_looking_and_answering_write_nothing_but_the_setup_file(app, tmp_path):
    """Opening, analysing, answering, deciding, dragging and comparing leave every file as it was, to the byte and the time stamp;
    looking alone does not even make a setup file. Wrong: KiCad says the board changed on disk, and git shows edits nobody made."""
    board = half_bridge().save(tmp_path)
    before = others(board)
    res = app.open(board)
    app.checked()
    for path in ("/api/board", "/api/loops", "/api/planes/pieces", "/api/parts", "/api/changes/versions", "/api/status"):
        app.ok("GET", path)
    assert others(board) == before and not sidecar(board).exists()
    loop = app.ok("GET", "/api/loops")["loops"][0]
    app.ok("POST", "/api/loops/decide", {"action": "confirm", "id": loop["id"]})
    app.ok("POST", "/api/setup", {"roles": {"SW": "switch_node"}, "confirm": ["roles"]})
    app.ok("POST", "/api/decide", {"id": finding(res, "stitching")["id"], "action": "waive", "reason": "a test board"})
    app.checked()
    assert others(board) == before
    assert json.loads(sidecar(board).read_text())["roles"] == {"SW": "switch_node"}


def test_answers_survive_a_restart_and_reach_the_result(app, tmp_path):
    """What the user confirmed is kept beside the board and used the next time. Wrong: an hour of answers is gone."""
    board = clock_board().save(tmp_path / "a")
    app.open(board)
    app.ok("POST", "/api/setup", {"roles": {"CLK": "slow_digital"}})
    app.open(clock_board().save(tmp_path / "b"))
    res = app.open(board)
    assert res["roles"]["CLK"]["role"] == "slow_digital"
    assert not [f for f in res["findings"] if f["check"] == "return_via"]  # a slow line needs none


SPOILT = {  # what may come back from git, another program or another version; all of it holds a waiver worth keeping
    "merge conflict": b'{"schema": 1, "waivers": {"abc": {"reason": "measured in the lab"}},\n<<<<<<< HEAD\n',
    "cut short": b'{"schema": 1, "waivers": {"abc": {"reason": "measured in the lab"',
    "a list": b'[{"waivers": {"abc": {"reason": "measured in the lab"}}}]',
    "both sides of a merge": b'{"waivers": {"abc": {"reason": "measured in the lab"}}, "waivers": {}}',
    "not UTF-8": b'{"waivers": {"abc": {"reason": "measured in the lab \xe4"}}}',
    "wrong kinds": b'{"roles": {"SW": 5}, "batches": {"a": 1}, "accepted": "x", "waivers": ["measured in the lab"]}',
    "from a newer version": b'{"schema": 1, "measured": {"abc": "measured in the lab"}}',
    "not readable": b'{"waivers": {"abc": {"reason": "measured in the lab"}}}',
}


@pytest.mark.parametrize("how, save", [*((how, "an answer") for how in SPOILT), *(("merge conflict", save) for save in ("a waiver", "a loop", "a part"))])
def test_a_spoilt_setup_file_is_neither_lost_nor_in_the_way(app, tmp_path, how, save):
    """The setup file is shared in git and may come back broken, while it still holds waivers and what a roll back needs. The
    board opens, nothing is written, and the page names the file. The first thing that is saved then leaves the old content
    whole beside it, and the page says where. Wrong: months of answers vanish at a click."""
    if how == "not readable" and ROOT:
        pytest.skip("root can read every file")
    board = half_bridge().save(tmp_path)
    side = sidecar(board)
    side.write_bytes(SPOILT[how])
    side.chmod(0 if how == "not readable" else 0o644)
    before = others(board), side.stat().st_mtime_ns
    said = lambda: " ".join(w["message"] for w in app.ok("GET", "/api/analysis")["warnings"])  # noqa: E731
    res = app.open(board)
    app.checked()
    assert (others(board), side.stat().st_mtime_ns) == before and side.name in said()
    if save == "an answer":
        app.ok("POST", "/api/setup", {"enclosure": "metal"})
    elif save == "a waiver":
        app.ok("POST", "/api/decide", {"id": res["findings"][0]["id"], "action": "waive", "reason": "a test"})
    elif save == "a loop":
        app.ok("POST", "/api/loops/decide", {"action": "confirm", "id": app.ok("GET", "/api/loops")["loops"][0]["id"]})
    else:
        app.ok("POST", "/api/parts", {"gnd_via": {"size": 0.6, "drill": 0.3}})
    new = [f for f in tmp_path.iterdir() if f not in before[0] and f != side]
    for f in new:
        f.chmod(0o644)
    assert [f.read_bytes() for f in new] == [SPOILT[how]]
    app.ok("GET", "/api/status")
    assert new[0].name in said()
    assert isinstance(json.loads(side.read_text()), dict)


def test_nothing_accepted_nothing_written(app, tmp_path):
    """An empty batch is refused, not written as an empty change."""
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    app.open(board)
    app.checked()
    before = others(board)
    for target in ("board", "copy"):
        assert app.call("POST", "/api/batch/apply", {"target": target})[0] == 409
    assert others(board) == before


# ---- a write and its way back -----------------------------------------------------------------------------

WRITES = {  # board, the fixes to accept, whether pours change
    "return via": (clock_board, ["return_via"], False),
    "pour gives way": (supply_strip, ["return_via", "stitching"], True),
    "trim": (buck, ["switch_node", "stitching"], True),
    "connector": (usb_board, ["io_ground"], False),
}


@pytest.mark.kicad
@pytest.mark.parametrize("name", WRITES)
def test_a_batch_writes_what_it_announced_and_comes_back_whole(kicad, tmp_path, name):
    """The board on disk after a write: exactly the vias and tracks that were shown are new, nothing else of copper moved except
    pours that were to give way, all of it keeps clear of other nets, no joint is lost and no two nets are joined. Roll back
    then gives the very bytes from before, and the restore point holds them too. Wrong: a board that differs from what the
    user agreed to, or one that cannot be brought back."""
    make, checks, pours = WRITES[name]
    b = make()
    board = b.save(tmp_path, crlf=name == "connector", **({"roles": CLOCK_ROLES} if name in ("return via", "pour gives way") else {}))
    was, project = board.read_bytes(), board.with_suffix(".kicad_pro").read_bytes()
    res = kicad.accept(board, *checks)
    assert board.read_bytes() == was  # accepting is not writing
    shown = [finding(kicad.ok("GET", "/api/analysis"), c)["preview"] for c in checks]
    record = write(kicad)
    now = board.read_bytes()
    assert now != was and board.with_suffix(".kicad_pro").read_bytes() == project

    text, before = now.decode().replace("\r\n", "\n"), was.decode().replace("\r\n", "\n")
    old, new = {c.uid: c for c in copper(before)}, {c.uid: c for c in copper(text)}
    added = {u: c for u, c in new.items() if u not in old}
    assert set(old) <= set(new)
    at = lambda net, p: (net, round(p[0], 3), round(p[1], 3))  # noqa: E731
    assert sorted(at(c.net, c.at) for c in added.values() if c.what == "via") == sorted(at(v["net"], v["at"]) for p in shown for v in p["vias"])
    assert sorted((c.net, c.layers[0]) for c in added.values() if c.what == "track") == sorted((t["net"], t["layer"]) for p in shown for t in p["tracks"])
    for u, c in old.items():
        assert c.what == "pour" and pours or c.shape.equals(new[u].shape), (c.what, c.at)
    assert not clashes(copper(text), set(added), CLEARANCE)
    assert not broken_or_shorted(before, text)
    if not pours:  # purely additive: the old text is still there, whole, around what was put in
        start = next(i for i, (x, y) in enumerate(zip(was, now)) if x != y)
        assert now.startswith(was[:start]) and now.endswith(was[start:])

    points = [f for f in tmp_path.rglob("*.kicad_pcb") if f != board]
    assert was in [f.read_bytes() for f in points]
    after = {f["check"]: f["metric_value"] for f in kicad.ok("GET", "/api/analysis")["findings"]}
    for c in checks:
        assert after.get(c, 0) < finding(res, c)["metric_value"]  # it helped
    roll_back(kicad, record)
    assert board.read_bytes() == was


@pytest.mark.kicad
def test_a_moved_trace_keeps_its_ends_and_comes_back(kicad, tmp_path):
    """A trace dragged aside still joins what it joined, touches no other net, and can be taken back to the byte."""
    b = clock_board([(20, 16)]).track("DATA", "F.Cu", (12, 11), (28, 11))
    b.part("R1", "33", "Resistor_SMD:R_0402", (12, 11), [("1", (0, 0), (.6, .6), "DATA")]).part("R2", "33", "Resistor_SMD:R_0402", (28, 11), [("1", (0, 0), (.6, .6), "DATA")])
    board = b.save(tmp_path, roles=CLOCK_ROLES)
    was = board.read_bytes()
    kicad.open(board)
    seg = next(c for c in copper(was.decode()) if c.net == "DATA" and c.what == "track")
    kicad.ok("POST", "/api/moves/plan", {"kind": "track", "uuid": seg.uid, "grab": [20, 11], "drop": [20, 9]})
    kicad.checked()
    assert board.read_bytes() == was
    record = write(kicad)
    now = board.read_text()
    assert not broken_or_shorted(was.decode(), now)
    moved = [c for c in copper(now) if c.net == "DATA" and c.what == "track"]
    assert not clashes(copper(now), {c.uid for c in moved}, CLEARANCE)
    assert min(c.shape.distance(Point(20, 9)) for c in moved) < 0.2  # it is where it was dropped
    roll_back(kicad, record)
    assert board.read_bytes() == was


@pytest.mark.kicad
def test_a_copy_leaves_the_board_alone(kicad, tmp_path):
    """Writing to a copy touches neither the board nor, unasked, a copy that is there already."""
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    kicad.accept(board, "return_via")
    before = others(board)
    record = write(kicad, "copy")
    copy = next(f for f in tmp_path.glob("*.kicad_pcb") if f != board)
    assert str(copy.resolve()) == record["written_to"]
    assert len(copper(copy.read_text())) == len(copper(board.read_text())) + 1
    copy.write_text("mine")
    assert kicad.call("POST", "/api/batch/apply", {"target": "copy"})[0] == 409
    assert copy.read_text() == "mine"
    assert {f: x for f, x in others(board).items() if f in before} == before


@pytest.mark.kicad
def test_edits_made_after_a_write_survive_its_roll_back(kicad, tmp_path):
    """The user went on working after the write. Roll back takes out the batch and nothing of theirs."""
    board = supply_strip().save(tmp_path, roles=CLOCK_ROLES)
    was = board.read_text()
    kicad.accept(board, "return_via")
    record = write(kicad)
    mine = '\t(gr_line\n\t\t(start 1 1)\n\t\t(end 5 1)\n\t\t(stroke\n\t\t\t(width 0.1)\n\t\t\t(type default)\n\t\t)\n\t\t(layer "Cmts.User")\n\t\t(uuid "11111111-2222-3333-4444-555555555555")\n\t)\n'
    edit = lambda t: t.replace("\t(gr_line\n", mine + "\t(gr_line\n", 1)  # noqa: E731
    board.write_text(edit(board.read_text()))
    kicad.ok("POST", "/api/reanalyse")
    roll_back(kicad, record)
    assert board.read_text() == edit(was)


@pytest.mark.kicad
@pytest.mark.parametrize("name", ["loose pad", "unfinished converter"])
def test_a_fault_the_board_had_is_not_held_against_a_fix(kicad, tmp_path, name):
    """A capacitor's ground pad is not connected yet, as on any unfinished board. New ground vias elsewhere neither cause nor
    mend that, so they pass. Wrong: no fix is offered until the board is finished, when it is too late to be cheap."""
    b = clock_board([(20, 16)]) if name == "loose pad" else buck()
    b.part("C9", "1u", "Capacitor_SMD:C_0603_1608Metric", (8, 6), [("1", (0, 0), (.8, .9), "GND"), ("2", (1.6, 0), (.8, .9), "VIN")])
    kicad.open(b.save(tmp_path, **({"roles": CLOCK_ROLES} if name == "loose pad" else {})))
    res = kicad.checked()
    for check in ("stitching",) if name == "loose pad" else ("stitching", "switch_node"):
        assert finding(res, check)["preview"]["drc"] == "passed"


@pytest.mark.kicad
def test_a_connection_torn_on_an_unfinished_net_counts(kicad, tmp_path):
    """The same loose pad, but with the new vias KiCad finds two gaps on that net where there was one: something came apart. That
    the net had an open end already is no excuse. Wrong: on every unfinished board a fix may cut a ground in two."""
    b = clock_board([(20, 16)]).part("C9", "1u", "Capacitor_SMD:C_0603_1608Metric", (8, 6), [("1", (0, 0), (.8, .9), "GND")])
    board = b.save(tmp_path, roles=CLOCK_ROLES)
    kicad.kicad(f"real, one gap more than {board}")
    kicad.open(board)
    assert finding(kicad.checked(), "stitching")["preview"]["drc"] != "passed"
    assert kicad.ok("GET", "/api/status")["check"]["state"] == "error"  # checked and refused, not merely unchecked


# ---- somebody else writes too -------------------------------------------------------------------------------


@pytest.mark.kicad
@pytest.mark.parametrize("when", ["before the click", "while KiCad checks the batch"])
def test_a_board_saved_meanwhile_is_not_overwritten(kicad, tmp_path, when):
    """KiCad saves new work between the analysis and the write, or in the seconds the last check takes. The write is refused and
    the new work stays. Wrong: the user's last edits are gone without a trace."""
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    kicad.accept(board, "return_via")
    theirs = board.read_text().replace("(thickness 1.6)", "(thickness 1.2)")
    if when == "before the click":
        board.write_text(theirs)
    else:
        (tmp_path / "theirs").write_text(theirs)
        kicad.kicad(f"real, but first {tmp_path / 'theirs'} -> {board}")
    code, _ = kicad.call("POST", "/api/batch/apply", {"target": "board"})
    assert code == 409 and board.read_text() == theirs


@pytest.mark.kicad
def test_a_board_open_in_a_kicad_that_does_not_answer(kicad, tmp_path):
    """KiCad has the board open (its lock file is there) and cannot be told to reload it: its next save would undo the write, or
    the write would undo its edits. So nothing is written."""
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    kicad.accept(board, "return_via")
    (tmp_path / f"~{board.name}.lck").write_text('{"hostname": "x", "username": "y"}')
    was = board.read_bytes()
    assert kicad.call("POST", "/api/batch/apply", {"target": "board"})[0] == 409
    assert board.read_bytes() == was


@pytest.mark.kicad
def test_a_write_that_cannot_be_recorded_does_not_happen(kicad, tmp_path):
    """The way back is kept beside the board. If that cannot be saved (a folder without write access), the board stays as it is."""
    board = clock_board().save(tmp_path / "p", roles=CLOCK_ROLES)
    kicad.accept(board, "return_via")
    was = board.read_bytes()
    board.parent.chmod(0o555)
    try:
        with locked(board.parent) if ROOT else contextlib.nullcontext():
            code, _ = kicad.call("POST", "/api/batch/apply", {"target": "board"})
        assert code >= 400 and board.read_bytes() == was
    finally:
        board.parent.chmod(0o755)


@pytest.mark.kicad
@pytest.mark.parametrize("first", ["older", "newer"])
def test_two_batches_that_cut_the_same_pour(kicad, tmp_path, first):
    """Two ground vias, written one after the other, each through the same +5V pour. Whichever batch is rolled back first, the other one's via
    keeps its gap in the pour. After both the board is as it was, or lacks a little of the pour where KiCad's next refill (B) puts it back. Wrong: taking back one fix fills the pour over
    the via of the other, a short between supply and ground."""
    b = supply_strip(4, 4, (4, 36))
    b.via("CLK2", (29, 13)).track("CLK2", "F.Cu", (29, 13), (33, 13)).track("CLK2", "B.Cu", (29, 13), (33, 13))
    board = b.save(tmp_path, roles=CLOCK_ROLES | {"CLK2": "clock"})
    was = board.read_text()
    kicad.open(board)
    records = []
    for net in ("CLK", "CLK2"):
        f = next(f for f in kicad.checked()["findings"] if f["check"] == "return_via" and f["nets"][0] == net)
        assert f["preview"]["drc"] == "passed" and f["preview"]["variants"]  # it cuts the pour
        kicad.ok("POST", "/api/decide", {"id": f["id"], "action": "accept"})
        records.append(write(kicad))
    both = board.read_text()
    for n, record in enumerate(records if first == "older" else records[::-1]):
        roll_back(kicad, record)
        now = board.read_text()
        assert not broken_or_shorted(was, now)
        assert not clashes(copper(now), {c.uid for c in copper(now) if c.what == "via"}, CLEARANCE)
        assert len([c for c in copper(now) if c.what == "via"]) == len([c for c in copper(both) if c.what == "via"]) - n - 1
    if first == "newer":  # in the order of an undo
        assert now == was
        return
    if KICAD_PYTHON:
        refill(board)
        old = tmp_path / "old" / board.name
        old.parent.mkdir()
        old.write_text(was)
        refill(old)
        area = lambda f: {c.uid: c.shape.area for c in copper(f.read_text())}  # noqa: E731
        assert area(board) == pytest.approx(area(old), abs=0.2)  # a via's gap is 0.7 mm²


def test_a_board_read_again_is_the_file_as_it_is_now_and_nobody_elses(tmp_path):
    """A file is read once and remembered by its content. Wrong: a save, an undo or new net classes are not seen, or one part of the tool
    changes the board another one works on."""
    from emc_advisor.board import load_board

    path = half_bridge().save(tmp_path)
    text, project = path.read_text(), path.with_suffix(".kicad_pro")
    first, again = load_board(path), load_board(path)
    net = next(p.net for p in first.pads if p.net)
    spot = again.pads[0].poly.bounds
    first.tracks, first.pads[0].net, first.pads[0].poly = [], "other", Point(0, 0).buffer(1)
    assert load_board(path).tracks == again.tracks and load_board(path).pads[0].poly.bounds == spot and again.pads[0].net != "other"
    path.write_text(text.replace("1.6)", "0.8)", 1))
    assert (again.thickness, load_board(path).thickness) == (1.6, 0.8)
    path.write_text(text)
    project.write_text(json.dumps({"net_settings": {"classes": [{"name": "Fast"}], "netclass_assignments": {net: ["Fast"]}}}))
    assert load_board(path).thickness == 1.6 and load_board(path).netclasses == {net: "Fast"}


def test_what_is_worked_out_from_a_remembered_board_is_the_same_to_the_last_digit(tmp_path):
    """The first reading comes from the file, the next from memory. Wrong: the same distance from the edge is another one the second time."""
    from emc_advisor.board import load_board

    board = half_bridge()
    board.outline = [(0, 0), (39.123, 1.234), (37.017, 29.871), (18.5, 27.333), (1.777, 28.9)]  # no side straight along an axis
    path = board.save(tmp_path)
    first, again = load_board(path), load_board(path)
    near = [b.outline.boundary.buffer(2.0, quad_segs=4) for b in (first, again)]
    assert first.outline.wkb == again.outline.wkb and near[0].wkb == near[1].wkb
