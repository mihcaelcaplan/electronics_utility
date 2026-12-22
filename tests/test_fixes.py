"""Release 3: fix planning, the board writer, decisions, and apply / roll back."""

from __future__ import annotations

import math
import time
from pathlib import Path

import pytest
from shapely.geometry import Point

from emc_advisor.analysis import analyse
from emc_advisor.board import load_board
from emc_advisor.drc import kicad_cli, verify_vias
from emc_advisor.fixes import NewVia
from emc_advisor.project import Setup, decide, load_setup
from emc_advisor.writer import WriteRefused, insert_vias, lock_file, remove_items

from .test_core import BOARD

HAS_CLI = kicad_cli() is not None

# For the DRC tests the GND fill right of the slot must be tied to the rest of ground;
# otherwise KiCad rightly reports a via landing on it as unconnected and rejects it.
TIE = """  (segment (start 2 2) (end 2 28) (width 0.3) (layer "F.Cu") (net 1) (uuid "tie-1"))
  (segment (start 2 28) (end 38 28) (width 0.3) (layer "F.Cu") (net 1) (uuid "tie-2"))
  (via (at 38 28) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "tie-via"))
"""
TIED = BOARD.replace('  (zone (net 1)', TIE + '  (zone (net 1)')


@pytest.fixture()
def board_path(tmp_path: Path) -> Path:
    p = tmp_path / "t.kicad_pcb"
    p.write_text(BOARD)
    return p


@pytest.fixture()
def tied_path(tmp_path: Path) -> Path:
    p = tmp_path / "t.kicad_pcb"
    p.write_text(TIED)
    return p


def _preview(res: dict) -> dict:
    f = next(f for f in res["findings"] if f["check"] == "return_via")
    assert f["preview"], f["fix"]
    return f


def test_plan_places_a_legal_ground_via(board_path: Path):
    board, res = analyse(board_path)
    f = _preview(res)
    p = f["preview"]
    assert f["fix_kind"] == "preview" and p["drc"] == "pending"
    assert len(p["vias"]) == 1 and not p["unplaced"]
    v = p["vias"][0]
    assert v["net"] == "GND" and "B.Cu" in v["connects"]
    assert math.dist(v["at"], (35, 13.095)) <= 1.5
    assert p["after"] <= 1.5 < p["before"]
    # clear of the clock net's copper by at least the board clearance
    disk = Point(v["at"]).buffer(v["size"] / 2)
    for t in board.tracks:
        assert t.line.buffer(t.width / 2).distance(disk) >= 0.15 - 1e-6
    # inside the board, away from the edge
    assert board.outline.exterior.distance(Point(v["at"])) >= v["size"] / 2 + 0.5


def test_rejected_spot_is_replanned(board_path: Path):
    _, res = analyse(board_path)
    first = _preview(res)["preview"]["vias"][0]
    _, res2 = analyse(board_path, drc={first["key"]: {"ok": False, "errors": ["x"], "warnings": []}})
    second = _preview(res2)["preview"]["vias"][0]
    assert second["key"] != first["key"]
    verdicts = {first["key"]: {"ok": False, "errors": ["x"], "warnings": []}, second["key"]: {"ok": True, "errors": [], "warnings": ["silk"]}}
    _, res3 = analyse(board_path, drc=verdicts)
    p = _preview(res3)["preview"]
    assert p["drc"] == "passed" and p["drc_notes"] == ["silk"]


def test_insert_and_remove_roundtrip(board_path: Path, tmp_path: Path):
    v = NewVia((30.0, 20.0), 0.6, 0.3, "GND", ("F.Cu", "B.Cu"))
    text, gid = insert_vias(BOARD, [v], "test")
    out = tmp_path / "out.kicad_pcb"
    out.write_text(text)
    b = load_board(out)
    added = [x for x in b.vias if x.uuid == v.uuid]
    assert len(added) == 1 and added[0].net == "GND" and added[0].at == (30.0, 20.0)
    with pytest.raises(WriteRefused):
        insert_vias(text, [v], "again")  # never added twice
    back, n = remove_items(text, [v.uuid], gid)
    assert n == 1 and back == BOARD


def test_lock_file(board_path: Path):
    assert lock_file(board_path) is None
    (board_path.parent / f"~{board_path.name}.lck").write_text("{}")
    assert lock_file(board_path) is not None


def test_decisions(board_path: Path):
    _, res = analyse(board_path)
    f = _preview(res)
    s = Setup()
    with pytest.raises(ValueError):
        decide(s, f, "waive", "  ")
    decide(s, f, "accept")
    _, res = analyse(board_path, s)
    assert _preview(res)["decision"] == "accepted" and res["batch"]["items"][0]["vias"] == 1
    decide(s, f, "waive", "slow edges here")
    assert s.accepted == [] and s.waivers[f["id"]]["reason"] == "slow edges here"
    _, res = analyse(board_path, s)
    w = next(x for x in res["findings"] if x["id"] == f["id"])
    assert w["decision"] == "waived" and res["findings"][-1]["id"] == f["id"]  # waived sinks to the end
    _, res = analyse(board_path, s, skipped={res["findings"][0]["id"]})
    assert res["findings"][0]["decision"] == "skipped"


@pytest.mark.skipif(not HAS_CLI, reason="kicad-cli not installed")
def test_drc_gate(tied_path: Path):
    board_path = tied_path
    _, res = analyse(board_path)
    v = _preview(res)["preview"]["vias"][0]
    good = NewVia(tuple(v["at"]), v["size"], v["drill"], v["net"], tuple(v["layers"]))
    bad = NewVia((25.0, 13.2), 0.6, 0.3, "GND", ("F.Cu", "B.Cu"))  # on the clock trace
    r = verify_vias(board_path, [good, bad])
    assert r[good.key]["ok"] and not r[bad.key]["ok"]


@pytest.mark.skipif(not HAS_CLI, reason="kicad-cli not installed")
def test_apply_and_roll_back(tied_path: Path):
    from fastapi.testclient import TestClient

    board_path, BOARD = tied_path, TIED

    from emc_advisor import server

    server.state = server.State()
    c = TestClient(server.app)
    c.post("/api/open", json={"path": str(board_path)}).raise_for_status()
    for _ in range(120):  # the DRC check runs in the background
        if server.state.check["state"] in ("done", "error", "unavailable"):
            break
        time.sleep(0.25)
    assert server.state.check["state"] == "done", server.state.check
    f = _preview(c.get("/api/analysis").json())
    assert f["preview"]["drc"] == "passed"
    c.post("/api/decide", json={"id": f["id"], "action": "accept"}).raise_for_status()

    lock = board_path.parent / f"~{board_path.name}.lck"
    lock.write_text("{}")
    r = c.post("/api/batch/apply", json={"target": "board"})
    assert r.status_code == 409 and "open" in r.json()["detail"]
    r = c.post("/api/batch/apply", json={"target": "copy"})
    r.raise_for_status()
    copy = Path(r.json()["record"]["written_to"])
    assert copy.name == "t-emc.kicad_pcb" and board_path.read_text() == BOARD
    lock.unlink()

    c.post("/api/decide", json={"id": f["id"], "action": "accept"}).raise_for_status()
    r = c.post("/api/batch/apply", json={"target": "board"})
    r.raise_for_status()
    rec = r.json()["record"]
    assert Path(rec["restore_point"]).read_text() == BOARD
    assert board_path.read_text() != BOARD and len(load_setup(board_path).batches) == 2
    after = r.json()["analysis"]
    assert not any(x["check"] == "return_via" for x in after["findings"])  # the fix worked

    c.post("/api/batch/rollback", json={"batch_id": rec["id"]}).raise_for_status()
    assert board_path.read_text() == BOARD
