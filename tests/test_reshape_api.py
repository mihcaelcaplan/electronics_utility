"""The reshape helper over HTTP, on a server of its own whose outlines are known beforehand (``reshape_stand_in.py``)."""

import hashlib
import math
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from boards import Pcb
from conftest import KICAD_PYTHON, REAL, App, drc, refill
from shapely.geometry import Point
from shapely.ops import unary_union

from emc_advisor.board import load_board

HERE = Path(__file__).parent
needs_kicad = pytest.mark.skipif(not KICAD_PYTHON, reason="KiCad's Python is not installed")


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    d = tmp_path_factory.mktemp("reshape")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "KICAD_API_SOCKET": f"ipc://{d}/none.sock", "PYTHONPATH": str(HERE.parent)} | ({"KICAD_CLI": REAL} if REAL else {})
    with open(d / "log", "w") as log:
        p = subprocess.Popen([sys.executable, str(HERE / "reshape_stand_in.py"), str(port)], env=env, stdout=log, stderr=log)
    try:
        a = App(f"http://127.0.0.1:{port}", d / "mode")
        for _ in range(1200):
            try:
                a.call("GET", "/api/status")
                break
            except OSError:
                assert p.poll() is None, (d / "log").read_text()
                time.sleep(0.05)
        yield a
    finally:
        p.terminate()
        p.wait(20)


def ground(folder, **more) -> Path:
    """Ground on the left half of the bottom of a board of 40 x 30 mm, with two chips on it that only this pour joins, at x = 6 and x = 17."""
    b = Pcb(layers=2)
    for ref, x in (("J1", 6), ("J2", 17)):
        b.part(ref, "X", "Connector:P", (x, 15), [("1", (0, 0), (1.6, 1.6), "GND", "GND", "passive", 0.8)])
    b.pour("GND", "B.Cu", [(2, 2), (20, 2), (20, 28), (2, 28)])
    p = b.save(folder, roles={"GND": "ground"}, **more)
    return p


def filled(folder) -> Path:
    p = ground(folder)
    refill(p)
    return p


def body(app, board, nudges=None, **options) -> dict:
    app.open(board)
    got = app.ok("GET", "/api/reshape/zones")
    (z,) = got["zones"]
    return {"zone": z["uuid"], "index": 0, "layer": "B.Cu", "options": {"curve": "straight", **options}, "nudges": nudges or {}, "sha1": got["sha1"]}


def state(folder) -> dict:
    return {p.name: p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_the_zones_with_their_outlines(app, tmp_path):
    """Wrong: the page cannot draw what it is to change, or changes a board that is not the one shown."""
    p = ground(tmp_path)
    app.open(p)
    got = app.ok("GET", "/api/reshape/zones")
    (z,) = got["zones"]
    assert z["net"] == "GND" and z["layers"] == ["B.Cu"] and z["why_not"] == "" and got["sha1"] and hashlib.sha1(p.read_bytes()).hexdigest().startswith(got["sha1"])
    assert z["outlines"] == [[{"start": [2, 2], "end": [20, 2]}, {"start": [20, 2], "end": [20, 28]}, {"start": [20, 28], "end": [2, 28]}, {"start": [2, 28], "end": [2, 2]}]]
    assert {"name": "arc", "about": "round corners"} in got["curves"]


def test_a_preview_changes_nothing_on_disk(app, tmp_path):
    """Four corners become four arcs and four sides. The folder holds the same files with the same bytes. Wrong: looking is writing."""
    b = body(app, ground(tmp_path), curve="arc", min_radius_mm=3)
    before = state(tmp_path)
    got = app.ok("POST", "/api/reshape/preview", b)
    assert sum("mid" in p for p in got["outline"]) == 4 and len(got["outline"]) == 8 and len(got["handles"]) == 4 and got["problems"] == []
    assert [a["what"] for a in got["axes"]] == ["board"] and state(tmp_path) == before


@pytest.mark.parametrize("nudges, word", [({"c1": (45, 2)}, "leaves"), ({"c0": (20, 2), "c1": (2, 2)}, "crosses itself")], ids=["off the board", "crossed"])
def test_what_stands_against_it_is_said_and_stops_the_write(app, tmp_path, nudges, word):
    """Wrong: a shape the page shows as bad is written all the same."""
    b = body(app, ground(tmp_path), nudges)
    assert word in " ".join(app.ok("POST", "/api/reshape/preview", b)["problems"])
    before = state(tmp_path)
    got = app.ok("POST", "/api/reshape/apply", b)
    assert got["written"] is False and word in got["why"] and "check" not in got and state(tmp_path) == before


def test_another_board_or_another_version_is_refused(app, tmp_path):
    """The file was saved again, or another window opened another board. Wrong: an outline drawn for one board is written into another."""
    p = ground(tmp_path)
    b = body(app, p)
    assert app.call("POST", "/api/reshape/preview", {**b, "sha1": "0" * 40})[0] == 409
    assert app.call("POST", "/api/reshape/apply", b, {"X-Board": "/somewhere/else.kicad_pcb"})[0] == 412
    p.write_text(p.read_text() + "\n")
    assert app.call("POST", "/api/reshape/apply", b)[0] == 409


@pytest.mark.parametrize("change, code", [({"zone": "nobody"}, 404), ({"index": 1}, 422), ({"layer": "F.Cu"}, 422), ({"options": {"curve": "ruler"}}, 422), ({"options": {"tolerance_mm": -1}}, 422),
                                          ({"options": {"mirror": 7}}, 422), ({"options": {"colour": "red"}}, 422)])
def test_nonsense_is_refused_in_words(app, tmp_path, change, code):
    got = app.call("POST", "/api/reshape/preview", {**body(app, ground(tmp_path)), **change})
    assert got[0] == code and isinstance(got[1]["detail"], str)


def test_a_rule_area_is_listed_with_the_reason_and_never_written(app, tmp_path):
    p = ground(tmp_path)
    t = p.read_text()
    i = t.index("\t\t(polygon")
    p.write_text(t[:i] + "\t\t(keepout\n\t\t\t(tracks not_allowed)\n\t\t\t(vias allowed)\n\t\t\t(pads allowed)\n\t\t\t(copperpour allowed)\n\t\t\t(footprints allowed)\n\t\t)\n" + t[i:])
    b, before = body(app, p), None
    assert "rule area" in app.ok("GET", "/api/reshape/zones")["zones"][0]["why_not"]
    before = p.read_bytes()
    got = app.ok("POST", "/api/reshape/apply", b)
    assert got["written"] is False and "rule area" in got["why"] and p.read_bytes() == before


def fill(p):
    return unary_union([g for z in load_board(p).zones for gs in z.fills.values() for g in gs])


@needs_kicad
@pytest.mark.kicad
def test_written_checked_analysed_again_and_taken_back(app, tmp_path):
    """The right side goes from x = 20 to x = 30, with round corners. The board then has copper there, KiCad finds nothing it did not find
    before, the analysis is of the new file, and the roll back gives the old file back to the byte. Wrong: any of these."""
    p = filled(tmp_path)
    before, had = p.read_bytes(), len(drc(p)["violations"])
    got = app.ok("POST", "/api/reshape/apply", body(app, p, {"c1": (30, 2), "c2": (30, 28)}, curve="arc", min_radius_mm=3))
    assert got["written"] is True and got["check"] == {"errors": [], "warnings": [], "filled": "kicad"}, got
    assert fill(p).contains(Point(28, 15)) and not fill(p).contains(Point(29.8, 2.2)) and len(drc(p)["violations"]) == had
    assert hashlib.sha1(p.read_bytes()).hexdigest().startswith(app.ok("GET", "/api/analysis")["board"]["fingerprint"]["sha1"])
    assert app.ok("GET", "/api/reshape/zones")["zones"][0]["outlines"][0] == got["outline"]
    assert any(f.read_bytes() == before for f in (tmp_path / "board-emc-restore").iterdir())
    back = app.ok("POST", "/api/batch/rollback", {"batch_id": got["batch_id"]})
    assert not back["rollback"]["partial"] and p.read_bytes() == before


@needs_kicad
@pytest.mark.kicad
def test_taken_back_after_kicad_has_saved_the_board(app, tmp_path):
    """KiCad fills and saves in its own layout after the write. The outline must still come back. Wrong: the user's first save closes the way back."""
    p = filled(tmp_path)
    b = body(app, p, {"c1": (30, 2), "c2": (30, 28)}, curve="arc", min_radius_mm=3)
    was = app.ok("GET", "/api/reshape/zones")["zones"][0]["outlines"]
    got = app.ok("POST", "/api/reshape/apply", b)
    refill(p)
    app.open(p)
    assert not app.ok("POST", "/api/batch/rollback", {"batch_id": got["batch_id"]})["rollback"]["partial"]
    assert app.ok("GET", "/api/reshape/zones")["zones"][0]["outlines"] == was and fill(p).bounds[2] <= 20.001


@needs_kicad
@pytest.mark.kicad
def test_an_outline_that_tears_the_net_is_not_written(app, tmp_path):
    """The right side goes to x = 12, and the chip at x = 17 loses its only ground. No shape rule forbids that; KiCad's check does. Wrong: a
    helper for looks opens a connection."""
    p = filled(tmp_path)
    b, before = body(app, p, {"c1": (12, 2), "c2": (12, 28)}), p.read_bytes()
    assert app.ok("POST", "/api/reshape/preview", b)["problems"] == []
    got = app.ok("POST", "/api/reshape/apply", b)
    assert got["written"] is False and got["check"]["errors"] and "onnect" in got["check"]["errors"][0] and p.read_bytes() == before
    assert not (tmp_path / "board-emc-restore").exists()


@needs_kicad
@pytest.mark.kicad
def test_a_file_from_windows_keeps_its_line_ends(app, tmp_path):
    p = filled(tmp_path)
    p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
    before = p.read_bytes()
    got = app.ok("POST", "/api/reshape/apply", body(app, p, curve="arc", min_radius_mm=3))
    after = p.read_bytes()
    assert got["written"] and after.count(b"\n") == after.count(b"\r\n") and after != before
    assert not app.ok("POST", "/api/batch/rollback", {"batch_id": got["batch_id"]})["rollback"]["partial"] and p.read_bytes() == before


@needs_kicad
@pytest.mark.kicad
def test_a_stale_fill_is_not_blamed_on_the_outline(app, tmp_path):
    """After the last fill a clock was laid right across the pour, between its two chips. Filled again, the pour falls apart with any outline.
    Nothing may be written, and the user must hear the true reason. Wrong: they go on bending an outline that was never at fault."""
    p = filled(tmp_path)
    t = p.read_text().rstrip()
    p.write_text(t[:-1] + '\t(segment\n\t\t(start 11.5 1)\n\t\t(end 11.5 29)\n\t\t(width 0.2)\n\t\t(layer "B.Cu")\n\t\t(net 0)\n\t\t(uuid "00000000-0000-4000-8000-00000000abcd")\n\t)\n)\n')
    b, before = body(app, p, curve="arc", min_radius_mm=1), p.read_bytes()
    got = app.ok("POST", "/api/reshape/apply", b)
    assert got["written"] is False and "out of date" in got["why"] and got["check"]["errors"] and p.read_bytes() == before
