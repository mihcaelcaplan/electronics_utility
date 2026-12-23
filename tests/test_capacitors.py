"""A capacitor that the tool adds is a part: it has to be on the board and in the schematic. If only one of them has it, the next
"Update PCB from Schematic" silently deletes it, or the parts list misses it."""

import os
import stat
import subprocess
import time

import pytest
from boards import CLEARANCE, capacitor_project, copper, kids, parse, val
from conftest import REAL, finding
from copper_sums import broken_or_shorted, clashes

pytestmark = pytest.mark.kicad


def job(app, path, body) -> dict:
    """Start a job, wait for its end, and return how it ended."""
    app.ok("POST", path, body)
    for _ in range(6000):
        got = app.ok("GET", "/api/caps")
        if not got["job"]:
            return got
        time.sleep(0.1)
    raise AssertionError("the job did not end")


def netlist(sch) -> dict:
    """net -> {(part, pin)}, by KiCad's own reading of the schematic."""
    out = sch.parent / "out.net"
    subprocess.run([REAL, "sch", "export", "netlist", "-o", str(out), str(sch)], check=True, capture_output=True)
    root = parse(out.read_text())
    out.unlink()
    return {val(n, "name")[0]: {(val(x, "ref")[0], val(x, "pin")[0]) for x in kids(n, "node")} for n in kids(kids(root, "nets")[0], "net")}


def on_board(text) -> dict:
    """The same, by the board's pads."""
    out: dict[str, set] = {}
    for f in kids(parse(text), "footprint"):
        ref = next(p[2] for p in kids(f, "property") if p[1] == "Reference")
        for p in kids(f, "pad"):
            out.setdefault(val(p, "net")[1], set()).add((ref, p[1]))
    return out


def test_a_capacitor_goes_into_both_files_and_out_of_both(kicad, tmp_path):
    """After "Add capacitor" the schematic, read by KiCad, and the board agree on every part and net, and the return current has
    its way. "Take out" gives both files back to the byte."""
    board = capacitor_project(tmp_path)
    sch = board.with_suffix(".kicad_sch")
    was = board.read_bytes(), sch.read_bytes()
    before = netlist(sch)
    assert before == on_board(was[0].decode())
    f = finding(kicad.open(board), "return_via")
    kicad.checked()
    job(kicad, "/api/caps/plan", {"ids": [f["id"]]})
    assert (board.read_bytes(), sch.read_bytes()) == was  # looking for a place writes nothing
    got = job(kicad, "/api/caps/accept", {"ids": [f["id"]]})
    now = board.read_text()
    after = netlist(sch)
    assert after == on_board(now) and all(len(after[n]) == len(before[n]) + 1 for n in ("GND", "+3V3"))
    old = {c.uid for c in copper(was[0].decode())}
    assert not clashes(copper(now), {c.uid for c in copper(now)} - old, CLEARANCE) and not broken_or_shorted(was[0].decode(), now)
    assert not [f for f in kicad.checked()["findings"] if f["check"] == "return_via"]
    job(kicad, "/api/caps/undo", {"batch": got["batches"][0]["id"]})
    assert (board.read_bytes(), sch.read_bytes()) == was


@pytest.mark.parametrize("trouble", ["KiCad crashes", "the schematic is broken", "the schematic cannot be written", "the board is saved meanwhile"])
def test_a_capacitor_that_cannot_go_into_both_goes_into_neither(kicad, tmp_path, trouble):
    """Whatever goes wrong on the way: neither file is touched, and what somebody else saved meanwhile stays."""
    board = capacitor_project(tmp_path)
    sch = board.with_suffix(".kicad_sch")
    f = finding(kicad.open(board), "return_via")
    kicad.checked()
    job(kicad, "/api/caps/plan", {"ids": [f["id"]]})
    want = board.read_text()
    if trouble == "KiCad crashes":
        kicad.kicad("crash")
    elif trouble == "the schematic is broken":
        sch.write_text(sch.read_text()[:-40])
    elif trouble == "the schematic cannot be written":  # locked in the Finder: only noticed once the board has been written
        if not hasattr(os, "chflags"):
            pytest.skip("needs macOS")
        os.chflags(sch, stat.UF_IMMUTABLE)
    else:
        want = want.replace("(thickness 1.6)", "(thickness 1.2)")
        (tmp_path / "theirs").write_text(want)
        kicad.kicad(f"real, but first {tmp_path / 'theirs'} -> {board}")
    drawn = sch.read_bytes()
    kicad.call("POST", "/api/caps/accept", {"ids": [f["id"]]})
    for _ in range(6000):
        code, got = kicad.call("GET", "/api/caps")
        if code != 200 or not got["job"]:
            break
        time.sleep(0.1)
    if hasattr(os, "chflags"):
        os.chflags(sch, 0)
    assert board.read_text() == want and sch.read_bytes() == drawn
