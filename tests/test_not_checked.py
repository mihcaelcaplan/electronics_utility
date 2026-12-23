"""Is "not checked" ever shown as "passed"? The tool stands or falls with this: a user who sees "passed" orders the board."""

import time

import pytest
from boards import CLOCK_ROLES, clock_board
from conftest import finding


def nothing_passed(app, board, res) -> None:
    """No fix counts as checked, none can be taken into the batch, nothing can be written."""
    before = board.read_bytes()
    fixes = [f for f in res["findings"] if f.get("preview")]
    assert fixes
    for f in fixes:
        assert f["preview"]["drc"] != "passed" and "passed" not in (f["preview"]["rules"]["project"], f["preview"]["rules"]["fab"])
        assert f["preview"]["rules"]["reason"]  # and it says why
        assert app.call("POST", "/api/decide", {"id": f["id"], "action": "accept"})[0] == 409
    assert app.call("POST", "/api/batch/apply", {"target": "board"})[0] == 409
    assert board.read_bytes() == before


@pytest.mark.parametrize("how", ["crash", "crash after report", "nothing", "garbage", "clean"])
def test_a_kicad_that_fails_passes_nothing(app, tmp_path, how):
    """KiCad crashes, with or without a report; ends without one; writes half of one; or finds nothing although it was given a
    rule that must be broken, so it did not read the rules at all. Each is "not checked"."""
    app.kicad(how)
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    app.open(board)
    nothing_passed(app, board, app.checked())


def test_a_check_that_was_stopped_passes_nothing(app, tmp_path):
    """KiCad hangs and the user presses Stop."""
    app.kicad("hangs")
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    app.open(board)
    assert app.ok("GET", "/api/status")["check"]["state"] == "running"
    assert finding(app.ok("GET", "/api/analysis"), "return_via")["preview"]["drc"] != "passed"
    app.ok("POST", "/api/check/cancel")
    nothing_passed(app, board, app.checked(60))


def test_stop_means_stop(app, tmp_path):
    """The page asks for the status all the time, also right after the user pressed Stop, and every answer reads the board again.
    None of that may start the check anew; asking for it, or saving the board, does. Wrong: Stop does nothing, and a KiCad that
    hangs keeps the computer busy; or the board is never checked again."""
    app.kicad("hangs")
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    state = lambda: app.ok("GET", "/api/status")["check"]["state"]  # noqa: E731
    app.open(board)
    for start in (lambda: app.ok("POST", "/api/check/retry"), lambda: (board.write_text(board.read_text() + "\n"), app.ok("POST", "/api/reanalyse"))):
        assert state() == "running"
        app.ok("POST", "/api/check/cancel")
        assert state() == "unavailable"
        nothing_passed(app, board, app.ok("GET", "/api/analysis"))
        app.ok("POST", "/api/setup", {"enclosure": "metal"})
        time.sleep(0.5)
        assert state() == "unavailable"
        nothing_passed(app, board, app.ok("GET", "/api/analysis"))
        start()
    assert state() == "running"
    app.ok("POST", "/api/check/cancel")


def test_a_board_newer_than_kicad(app, tmp_path):
    """An older KiCad may read a newer file wrongly or not at all, so what it says about it is no check, and the page says so."""
    app.kicad("clean")
    board = clock_board(version="20270101").save(tmp_path, roles=CLOCK_ROLES)
    res = app.open(board)
    assert any("KiCad" in w["message"] for w in res["warnings"])
    nothing_passed(app, board, app.checked())


def test_a_fab_check_that_did_not_run(app, tmp_path):
    """A board held against a fab's limits by a KiCad that crashes neither meets them nor breaks them."""
    app.kicad("crash")
    app.open(clock_board().save(tmp_path, roles=CLOCK_ROLES))
    build = app.ok("GET", "/api/analysis")["fab"]["options"][0]["id"]
    app.ok("POST", "/api/setup", {"fab_build": build})
    app.checked()
    for _ in range(100):
        order = app.ok("GET", "/api/analysis")["fab"]["order"]
        if order["state"] == "done":
            break
        time.sleep(0.1)
    assert order["summary"]["ran"] is False and not order["summary"]["meets"] and order["summary"]["message"]


@pytest.mark.parametrize("which", ["all", "one"])
def test_pours_that_are_not_filled(app, tmp_path, which):
    """The file holds an outline but no copper. What depends on the plane was then not looked at: the slot in it is unknown, not
    absent. Wrong: "no findings" on a board nobody has checked."""
    b = clock_board([(20, 16)])
    for z in b.pours[:1] if which == "one" else b.pours:
        z.filled = False
    res = app.open(b.save(tmp_path, roles=CLOCK_ROLES))
    assert not res["coverage"]["complete"]
    ran = {c["check"]: c for c in res["coverage"]["checks"]}
    for c in ("return_gap", "return_via", "stitching"):
        assert ran[c]["status"] != "ran" and ran[c]["why"]
    assert any("fill" in w["message"] for w in res["warnings"])
    if not [f for f in res["findings"] if f["list"] == "main"]:
        assert {c["check"] for c in res["lists"]["empty"]["not_checked"]} >= {"return_gap", "return_via"}


def test_a_board_without_ground_or_names(app, tmp_path):
    """If the tool cannot tell which net is the ground, the checks that need it did not run."""
    b = clock_board().moved(rename=lambda s: {"GND": "X1", "CLK": "X2"}.get(s, s))
    for p in b.parts:
        for q in p.pads:
            q.pin = ""
    res = app.open(b.save(tmp_path))
    ran = {c["check"]: c["status"] for c in res["coverage"]["checks"]}
    assert not {"return_via", "hot_loop", "stitching"} & {c for c, s in ran.items() if s == "ran"}


@pytest.mark.parametrize("spoil", [lambda t: t[: len(t) // 2], lambda t: t.replace("20241229", "20171130"), lambda t: "", lambda t: t.replace("(kicad_pcb", "(kicad_sch", 1)],
                         ids=["cut short", "KiCad 5", "empty", "a schematic"])
def test_a_file_that_cannot_be_read(app, tmp_path, spoil):
    """No analysis at all must not look like one without findings, and the board that was open stays open."""
    good = clock_board().save(tmp_path / "good", roles=CLOCK_ROLES)
    app.open(good)
    bad = clock_board().save(tmp_path / "bad")
    bad.write_text(spoil(bad.read_text()))
    code, got = app.call("POST", "/api/open", {"path": str(bad)})
    assert 400 <= code < 500 and got["detail"]
    assert app.ok("GET", "/api/status")["path"] == str(good.resolve())


@pytest.mark.kicad
def test_a_kicad_that_crashes_after_a_good_report(kicad, tmp_path):
    """The report is there and looks right, but KiCad crashed: what it had not come to yet is not in it."""
    kicad.kicad("real, then crash")
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    kicad.open(board)
    nothing_passed(kicad, board, kicad.checked())


@pytest.mark.kicad
@pytest.mark.parametrize("rule", ['(rule "a" (constraint clearance (min 0.2mm)) (condition "A.NoSuchThing == \'x\'"))', '(rule "a" (constraint clearance (min 0.2mm)',
                                  '(rule "a" (layer "Nowhere.Cu") (constraint clearance (min 0.2mm)))'], ids=["unknown property", "not closed", "unknown layer"])
def test_a_project_rule_that_kicad_drops(kicad, tmp_path, rule):
    """KiCad drops a rule it cannot read without a word. Nobody knows what it was to catch, so nothing passes until it is mended."""
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    board.with_suffix(".kicad_dru").write_text(f"(version 1)\n{rule}\n")
    kicad.open(board)
    nothing_passed(kicad, board, kicad.checked())


@pytest.mark.kicad
def test_a_project_rule_that_every_fix_breaks(kicad, tmp_path):
    """The project forbids ground vias as small as those on offer, so none may pass."""
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    board.with_suffix(".kicad_dru").write_text('(version 1)\n(rule "a" (constraint via_diameter (min 0.9mm)) (condition "A.NetName == \'GND\'"))\n')
    kicad.open(board)
    assert all(f["preview"]["drc"] != "passed" for f in kicad.checked()["findings"] if f.get("preview"))
