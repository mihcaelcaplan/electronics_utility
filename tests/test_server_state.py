"""What the server keeps, drops and refuses: board saved again, half-written files, two windows, writes."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from urllib.parse import quote

import pytest

from emc_advisor import server
from emc_advisor.project import Setup, load_setup, save_setup

from .test_compare import BOARD as CLEAR  # its GND fill keeps clear of every trace
from .test_core import BOARD
from .test_fixes import HAS_CLI

# two free-ended 3v3 traces on F.Cu, well apart
TRACES = """  (segment (start 8 5) (end 15 5) (width 0.25) (layer "F.Cu") (net 3) (uuid "w-1"))
  (segment (start 22 22) (end 32 22) (width 0.25) (layer "F.Cu") (net 3) (uuid "x-1"))
"""
TWO = BOARD.replace("  (gr_rect", TRACES + "  (gr_rect")


@pytest.fixture()
def drc(monkeypatch):
    """KiCad's DRC, stubbed: every move passes, no fix preview is checked."""
    calls = []

    def fake(path, moves, build=None):
        calls.append([m.id for m in moves])
        return {m.id: {"ok": True, "errors": [], "warnings": []} for m in moves}

    monkeypatch.setattr(server, "verify_moves", fake)
    monkeypatch.setattr(server.State, "start_check", lambda self: None)
    return calls


@pytest.fixture()
def client(tmp_path: Path, monkeypatch, drc):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(server, "state", server.State())
    monkeypatch.setattr(server.time, "sleep", lambda s: None)  # the quiet retries need no real wait here
    p = tmp_path / "t.kicad_pcb"
    p.write_text(TWO)
    c = TestClient(server.app)
    c.post("/api/open", json={"path": str(p)}).raise_for_status()
    c.board = p
    return c


def _drag(c, uuid: str, grab, drop, **headers):
    r = c.post("/api/moves/plan", json={"kind": "track", "uuid": uuid, "grab": grab, "drop": drop}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["move"]


def _moves(c, settled: bool = True) -> dict:
    for _ in range(200):
        r = c.get("/api/moves").json()
        if not settled or all(m["drc"] != "pending" for m in r["moves"]):
            return r
        threading.Event().wait(0.01)
    raise AssertionError("the DRC of the moves never finished")


def _two_moves(c):
    a = _drag(c, "w-1", (11, 5), (11, 5.6))
    b = _drag(c, "x-1", (27, 22), (27, 22.6))
    _moves(c)
    return a, b


# ---- the board is saved again -----------------------------------------------------------------------


def test_moves_and_skips_survive_a_save_that_does_not_touch_them(client, drc):
    a, b = _two_moves(client)
    fid = client.get("/api/analysis").json()["findings"][0]["id"]
    client.post("/api/decide", json={"id": fid, "action": "skip"}).raise_for_status()
    n = len(drc)
    client.board.write_text(TWO + "\n")
    assert client.get("/api/status").json()["stale"]
    res = client.post("/api/reanalyse").json()
    assert next(f for f in res["findings"] if f["id"] == fid)["decision"] == "skipped"
    out = _moves(client)
    assert [m["id"] for m in out["moves"]] == [a["id"], b["id"]] and out["dropped"] == []
    assert [m["after"] for m in out["moves"]] == [a["after"], b["after"]]
    assert len(drc) == n + 1  # the old verdict was for the old file: checked again
    assert not client.get("/api/status").json()["stale"]


def test_a_move_whose_trace_changed_is_dropped_by_name_and_the_other_stays(client):
    a, b = _two_moves(client)
    client.board.write_text(TWO.replace("(start 8 5) (end 15 5)", "(start 8 6) (end 15 6)"))
    client.post("/api/reanalyse").raise_for_status()
    out = _moves(client)
    assert [m["id"] for m in out["moves"]] == [b["id"]]
    (d,) = out["dropped"]
    assert d["id"] == a["id"] and d["name"] == "3v3" and d["layer"] == "F.Cu" and "changed in KiCad" in d["reason"]
    # it stays listed until it was seen, whatever is saved next
    client.board.write_text(client.board.read_text() + "\n")
    client.post("/api/reanalyse").raise_for_status()
    assert len(_moves(client)["dropped"]) == 1
    client.post("/api/moves/dropped/seen").raise_for_status()
    assert _moves(client)["dropped"] == []


def test_a_move_whose_trace_is_gone_is_dropped(client):
    _two_moves(client)
    client.board.write_text(BOARD.replace("  (gr_rect", TRACES.splitlines(True)[1] + "  (gr_rect"))
    client.post("/api/reanalyse").raise_for_status()
    out = _moves(client)
    assert len(out["moves"]) == 1 and "no longer on the board" in out["dropped"][0]["reason"]


def test_a_move_that_would_cut_off_a_new_branch_is_dropped(client):
    a, b = _two_moves(client)
    # a new via drawn on the old trace: the moved trace would leave it behind
    via = '  (via (at 11 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 3) (uuid "v-new"))\n'
    client.board.write_text(TWO.replace("  (gr_rect", via + "  (gr_rect"))
    client.post("/api/reanalyse").raise_for_status()
    out = _moves(client)
    assert [m["id"] for m in out["moves"]] == [b["id"]] and "connection" in out["dropped"][0]["reason"]


def test_pour_cuts_are_worked_out_again_when_the_pour_changed(client):
    pour = """  (zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "zone-f") (priority 0) (min_thickness 0.2) (connect_pads (clearance 0.2))
    (polygon (pts (xy 20 20) (xy 38 20) (xy 38 28) (xy 20 28)))
    (filled_polygon (layer "F.Cu") (pts (xy 20 %s) (xy 38 %s) (xy 38 28) (xy 20 28))))
"""
    with_pour = lambda y: TWO.replace("  (zone (net 1)", pour % (y, y) + "  (zone (net 1)", 1)  # noqa: E731
    client.board.write_text(with_pour(22.5))
    client.post("/api/reanalyse").raise_for_status()
    m = _drag(client, "x-1", (27, 22), (27, 22.6))
    area = sum(c["area"] for c in m["fill_cuts"])
    assert area > 0
    client.board.write_text(with_pour(22.8))  # refilled further away
    client.post("/api/reanalyse").raise_for_status()
    (n,) = _moves(client)["moves"]
    assert n["after"] == m["after"] and 0 < sum(c["area"] for c in n["fill_cuts"]) < area
    assert f"cut back {sum(c['area'] for c in n['fill_cuts']):.2f} mm²" in n["note"]


def test_stacked_moves_stay_together_and_fall_together(client):
    a = _drag(client, "w-1", (11, 5), (11, 5.6))
    other = _drag(client, "x-1", (27, 22), (27, 22.6))
    again = _drag(client, "w-1", (11, 5.6), (11, 6.0))  # not folded: another move came between
    assert len(_moves(client)["moves"]) == 3
    client.board.write_text(TWO + "\n")
    client.post("/api/reanalyse").raise_for_status()
    assert [m["id"] for m in _moves(client)["moves"]] == [a["id"], other["id"], again["id"]]
    client.board.write_text(TWO.replace("(start 8 5) (end 15 5)", "(start 8 6) (end 15 6)"))
    client.post("/api/reanalyse").raise_for_status()
    out = _moves(client)
    assert [m["id"] for m in out["moves"]] == [other["id"]]
    assert "built on a move that was dropped" in out["dropped"][1]["reason"]


# ---- half-written and missing files ------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", TWO[: len(TWO) // 2], None])
def test_an_unreadable_file_drops_nothing(client, bad):
    a, b = _two_moves(client)
    before = client.get("/api/analysis").json()
    client.post("/api/decide", json={"id": before["findings"][0]["id"], "action": "skip"}).raise_for_status()
    client.board.unlink() if bad is None else client.board.write_text(bad)
    r = client.post("/api/reanalyse")
    assert r.status_code == 422 and "could not be read" in r.json()["detail"]
    s = client.get("/api/status").json()
    assert s["stale"] and s["unreadable"]  # never reported as a match, and why
    assert [m["id"] for m in _moves(client)["moves"]] == [a["id"], b["id"]]
    assert client.get("/api/analysis").json()["findings"][0]["decision"] == "skipped"
    client.board.write_text(TWO)  # the save finished
    s = client.get("/api/status").json()
    assert not s["stale"] and "unreadable" not in s
    assert [m["id"] for m in _moves(client)["moves"]] == [a["id"], b["id"]]


def test_a_file_caught_half_written_is_retried_quietly(client, monkeypatch):
    client.board.write_text(TWO[:2000])
    monkeypatch.setattr(server.time, "sleep", lambda s: client.board.write_text(TWO + "\n"))  # KiCad finishes meanwhile
    assert client.post("/api/reanalyse").status_code == 200
    assert not client.get("/api/status").json()["stale"]


def test_a_verdict_from_a_file_saved_during_the_check_does_not_count(client, monkeypatch):
    def slow(path, moves, build=None):
        path.write_text(TWO + "\n")
        return {m.id: {"ok": True, "errors": [], "warnings": []} for m in moves}

    good = server.verify_moves
    monkeypatch.setattr(server, "verify_moves", slow)
    _drag(client, "w-1", (11, 5), (11, 5.6))
    for _ in range(200):
        if server.state.recheck_moves:
            break
        threading.Event().wait(0.01)
    assert _moves(client, settled=False)["moves"][0]["drc"] == "pending"
    monkeypatch.setattr(server, "verify_moves", good)
    client.post("/api/reanalyse").raise_for_status()
    assert _moves(client)["moves"][0]["drc"] == "passed"


# ---- two windows ---------------------------------------------------------------------------------------


def test_a_window_showing_another_board_is_refused_and_moves_wait_for_their_board(client, tmp_path):
    a, b = _two_moves(client)
    mine = {"X-Board": quote(str(client.board))}
    other = tmp_path / "ö ther.kicad_pcb"
    other.write_text(BOARD)
    client.post("/api/open", json={"path": str(other)}, headers=mine).raise_for_status()
    fid = client.get("/api/analysis").json()["findings"][0]["id"]
    for r in (client.get("/api/analysis", headers=mine), client.get("/api/board", headers=mine), client.get("/api/moves", headers=mine),
              client.post("/api/decide", json={"id": fid, "action": "skip"}, headers=mine),
              client.post("/api/batch/apply", json={"target": "board"}, headers=mine)):
        assert r.status_code == 412 and "another window" in r.json()["detail"]
    assert client.get("/api/analysis").json()["findings"][0]["decision"] is None
    assert client.get("/api/status", headers=mine).json()["path"] == str(other)
    assert client.get("/api/analysis", headers={"X-Board": quote(str(other))}).status_code == 200
    assert _moves(client)["moves"] == []
    client.post("/api/open", json={"path": str(client.board)}).raise_for_status()
    assert [m["id"] for m in _moves(client)["moves"]] == [a["id"], b["id"]]


def test_analysis_and_copper_say_which_file_they_are_from(client):
    a, g, s = client.get("/api/analysis").json(), client.get("/api/board").json(), client.get("/api/status").json()
    assert a["board"]["fingerprint"]["sha1"] == g["sha1"] == s["sha1"]
    assert a["board"]["path"] == g["path"] == s["path"]
    assert (a["version"], a["session"]) == (s["version"], s["session"])


# ---- writes ----------------------------------------------------------------------------------------------


@pytest.fixture()
def passing_batch(monkeypatch):
    def fake(path, vias, tracks=None, zones=None, moves=None, build=None):
        keys = [x.key for x in [*vias, *(tracks or []), *(zones or [])]] + [m.id for m in moves or []]
        return {k: {"ok": True, "errors": [], "warnings": []} for k in keys}

    monkeypatch.setattr(server, "verify", fake)


def test_writing_a_copy_keeps_the_batch(client, passing_batch):
    a, b = _two_moves(client)
    r = client.post("/api/batch/apply", json={"target": "copy"})
    r.raise_for_status()
    assert client.board.read_text() == TWO and "(start 8 5.6)" in Path(r.json()["record"]["written_to"]).read_text()
    assert [m["id"] for m in _moves(client)["moves"]] == [a["id"], b["id"]]
    assert len(r.json()["analysis"]["batch"]["history"]) == 1
    r = client.post("/api/batch/apply", json={"target": "board"})
    r.raise_for_status()
    assert "(start 8 5.6)" in client.board.read_text()
    out = _moves(client)
    assert out["moves"] == [] and out["dropped"] == []  # written, not lost
    assert not client.get("/api/status").json()["stale"]  # the tool's own write is no news


def test_a_write_says_what_it_is_doing_and_holds_off_other_changes(client, passing_batch, monkeypatch):
    _two_moves(client)
    seen = {}
    real = server._write_in_place

    def during(path, text, hook, base_sha=None):
        fid = client.get("/api/analysis").json()["findings"][0]["id"]
        seen["status"] = client.get("/api/status").json()
        seen["decide"] = client.post("/api/decide", json={"id": fid, "action": "skip"})
        seen["again"] = client.post("/api/batch/apply", json={"target": "copy"})
        real(path, text, hook, base_sha)

    monkeypatch.setattr(server, "_write_in_place", during)
    client.post("/api/batch/apply", json={"target": "board"}).raise_for_status()
    assert "writing the board" in seen["status"]["writing"]["step"]
    assert seen["decide"].status_code == seen["again"].status_code == 409
    assert client.get("/api/status").json()["writing"] is None


def test_a_write_that_cannot_be_reanalysed_says_it_was_written(client, passing_batch, monkeypatch):
    _two_moves(client)
    monkeypatch.setattr(server.state, "open", lambda p: (_ for _ in ()).throw(ValueError("boom")))
    r = client.post("/api/batch/apply", json={"target": "board"})
    assert r.status_code == 500 and "was written" in r.json()["detail"] and "boom" in r.json()["detail"]
    assert client.board.read_text() != TWO and len(load_setup(client.board).batches) == 1
    assert client.get("/api/status").json()["writing"] is None


def test_sidecar_round_trip_keeps_batches_on_one_line_each(tmp_path):
    p = tmp_path / "t.kicad_pcb"
    for batches in ([], [{"id": "b1", "zones": {"z": [[1.5, 2], [3, 4]]}}, {"id": "b2"}]):
        path = save_setup(p, Setup(roles={"/a": "clock"}, batches=batches))
        assert load_setup(p).batches == batches and load_setup(p).roles == {"/a": "clock"}
        assert json.loads(path.read_text())["schema"] == 1
        assert sum('"id"' in line for line in path.read_text().splitlines()) == len(batches)


# ---- the background check of the previews ---------------------------------------------------------------


@pytest.mark.skipif(not HAS_CLI, reason="kicad-cli not installed")
def test_the_preview_check_starts_over_when_the_board_changes_under_it(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(server, "state", server.State())
    p = tmp_path / "t.kicad_pcb"
    p.write_text(BOARD)
    c = TestClient(server.app)
    entered, go, real = threading.Event(), threading.Event(), server.verify

    def slow(*a, **k):
        r = real(*a, **k)
        entered.set()
        go.wait(20)
        return r

    monkeypatch.setattr(server, "verify", slow)
    c.post("/api/open", json={"path": str(p)}).raise_for_status()
    assert entered.wait(60)
    p.write_text(BOARD + "\n")
    c.post("/api/reanalyse").raise_for_status()  # the old check is still running
    go.set()
    for _ in range(240):
        if server.state.check["state"] != "running":
            break
        time.sleep(0.25)
    assert server.state.check["state"] in ("done", "error") and server.state.drc
    assert c.get("/api/analysis").json()["board"]["fingerprint"]["sha1"] == c.get("/api/board").json()["sha1"]


@pytest.mark.skipif(not HAS_CLI, reason="kicad-cli not installed")
def test_a_check_that_failed_on_a_half_written_file_is_run_again(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from .test_fixes import TIED  # on the untied board the via lands on an island and adds an open net

    monkeypatch.setattr(server, "state", server.State())
    p = tmp_path / "t.kicad_pcb"
    p.write_text(TIED)
    c = TestClient(server.app)
    calls, real = [], server.verify

    def torn(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            p.write_text(TIED[:200])
            raise server.DrcUnavailable("no routed net")
        return real(*a, **k)

    monkeypatch.setattr(server, "verify", torn)
    c.post("/api/open", json={"path": str(p)}).raise_for_status()
    server.state._thread.join(60)
    p.write_text(TIED)
    for _ in range(240):
        if c.get("/api/status").json()["check"]["state"] != "running":
            break
        time.sleep(0.25)
    assert server.state.check["state"] == "done" and len(calls) > 1


# ---- boards that are too old, and what the page is told ---------------------------------------------------


def test_a_refused_board_says_why_in_plain_words(client, tmp_path, monkeypatch):
    old = tmp_path / "old.kicad_pcb"
    old.write_text('(kicad_pcb (version 20171130) (host pcbnew 5.1.6) (layers (0 F.Cu signal) (31 B.Cu signal)))')
    r = client.post("/api/open", json={"path": str(old)})
    assert r.status_code == 422 and r.json()["detail"].startswith("old.kicad_pcb was saved by KiCad 5 or older")
    # named when the server starts: it still starts, and the page can say what happened
    import signal

    import uvicorn

    def no_loop(self, sockets=None):  # the start itself runs, only the waiting for requests does not
        self.started = True

    monkeypatch.setattr(server, "state", server.State())
    monkeypatch.setattr(uvicorn.Server, "run", no_loop)
    monkeypatch.setattr(server.kicad_run, "sweep", lambda *a, **k: None)
    before = {x: signal.getsignal(x) for x in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        server.run(str(old))
    finally:
        for x, h in before.items():
            signal.signal(x, h)
    s = client.get("/api/status").json()
    assert s["open"] is False and "KiCad 5 or older" in s["refused"]["reason"]


def test_every_role_can_be_chosen_in_setup():
    from emc_advisor.roles import ROLES

    src = (Path(__file__).parent.parent / "web" / "src" / "setup.ts").read_text()
    order, keys = (json.loads(next(l for l in src.splitlines() if l.startswith(f"const {n} ")).split("= ")[1].rstrip(";")) for n in ("ROLE_ORDER", "ROLE_KEYS"))
    assert set(order) == set(ROLES) and len(set(keys)) == len(keys) == len(order)


# ---- what changed since the last save ----------------------------------------------------------------

CLK_FAR = '  (via (at 34.1 14) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "via-g2"))\n'
WITH_VIA = CLEAR.replace("  (zone (net 1)", CLK_FAR + "  (zone (net 1)", 1)


def _save(c, text: str) -> dict:
    c.board.write_text(text)
    r = c.post("/api/reanalyse")
    r.raise_for_status()
    return r.json()["changes"]


def _changes(c) -> dict:
    """Once nothing is being analysed in the background any more."""
    for _ in range(1000):
        d = c.get("/api/analysis").json()["changes"]
        if not d["pending"]:
            return d
        threading.Event().wait(0.01)
    raise AssertionError("the comparison never finished")


def _compare_with(c, kind, value=""):
    c.post("/api/changes/compare", json={"kind": kind, "value": value}).raise_for_status()
    return _changes(c)


def test_the_changes_come_with_the_analysis_of_the_save(client):
    d = client.get("/api/analysis").json()["changes"]
    assert not d["compared"] and d["seq"] == 0
    _save(client, CLEAR)
    d = _save(client, WITH_VIA)
    assert d["compared"] and d["seq"] == 2 and d["better"] + d["gone"] and not d["worse"] + d["new"]
    d = _save(client, CLEAR)
    assert d["seq"] == 3 and [r["check"] for r in d["worse"] + d["new"]] == ["return_via"] and d["baseline"] == "last save"
    d = _save(client, CLEAR + "\n")
    assert d["seq"] == 4 and d["summary"].startswith("Nothing") and not d["headline"]


def test_the_changes_survive_new_verdicts_decisions_and_another_board(client, tmp_path):
    _save(client, WITH_VIA)
    d = _save(client, CLEAR)
    with server.state.lock:  # as the DRC loop does with its own analysis
        server.state._publish(server.analyse(client.board)[1])
    assert client.get("/api/analysis").json()["changes"] == d
    fid = client.get("/api/analysis").json()["findings"][0]["id"]
    assert client.post("/api/decide", json={"id": fid, "action": "skip"}).json()["changes"] == d
    other = tmp_path / "other.kicad_pcb"
    other.write_text(WITH_VIA)
    assert not client.post("/api/open", json={"path": str(other)}).json()["changes"]["compared"]
    back = client.post("/api/open", json={"path": str(client.board)}).json()["changes"]
    assert back == d


def test_a_setup_answer_compares_again_and_adds_no_rows(client):
    d = _save(client, WITH_VIA + "\n")
    d = _save(client, WITH_VIA)
    assert d["summary"].startswith("Nothing")
    now = client.post("/api/setup", json={"roles": {"Net-(U1-XTALOUT)": "other"}}).json()["changes"]
    assert now["pending"] and now["summary"] == d["summary"]  # the old comparison stays meanwhile
    after = _changes(client)
    assert after["compared"] and after["summary"] == d["summary"] and after["setup_changed"] == [] and after["seq"] == d["seq"]


def test_a_save_with_old_fills_is_passed_over(client):
    _save(client, CLEAR)
    kept = client.get("/api/analysis").json()["board"]["fingerprint"]["mtime"]
    stale = CLEAR.replace("  (gr_rect", '  (segment (start 24 20) (end 30 20) (width 0.25) (layer "B.Cu") (net 3) (uuid "s-1"))\n  (gr_rect')
    d = _save(client, stale)
    assert d["refill"] and "skipped_at" not in d
    d = _save(client, CLEAR + "\n")
    assert d["skipped_at"] and d["baseline_at"] == kept and not d["refill"] and d["summary"].startswith("Nothing")


def test_other_versions_to_compare_with(client):
    client.board.with_name("first.kicad_pcb").write_text(CLEAR)
    first = client.post("/api/open", json={"path": str(client.board.with_name("first.kicad_pcb"))}).json()["board"]["fingerprint"]["mtime"]
    client.board = client.board.with_name("first.kicad_pcb")
    _save(client, WITH_VIA)
    assert _compare_with(client, "pin")["summary"].startswith("Nothing")
    d = _save(client, CLEAR)
    assert d["choice"] == "pinned" and len(d["worse"] + d["new"]) == 1
    d = _save(client, CLEAR + "\n")
    assert len(d["worse"] + d["new"]) == 1  # still against the pinned one
    d = _compare_with(client, "opened")
    assert d["baseline_at"] == first and d["summary"].startswith("Nothing")
    copy = client.board.with_name("copy.kicad_pcb")
    copy.write_text(WITH_VIA)
    d = _compare_with(client, "file", str(copy))
    assert d["choice"] == "other" and d["baseline"] == "copy.kicad_pcb" and len(d["worse"] + d["new"]) == 1
    bad = _compare_with(client, "file", str(copy) + "x")
    assert "not a KiCad board" in bad["error"] and bad["baseline"] == "copy.kicad_pcb"  # the last one stays
    v = client.get("/api/changes/versions").json()
    assert v["opened"] == first and v["pinned"] and v["backups"] == [] and v["commits"] == []
    assert client.post("/api/changes/compare", json={"kind": "backup"}).status_code == 422
    assert client.post("/api/changes/compare", json={"kind": "nonsense"}).status_code == 409
    r = client.post("/api/changes/compare", json={"kind": "last"}, headers={"X-Board": quote("/elsewhere/x.kicad_pcb")})
    assert r.status_code == 412


def test_a_comparison_that_fails_does_not_keep_the_board_from_opening(client, monkeypatch):
    from emc_advisor import compare as module

    def broken(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(module, "compare", broken)
    d = _save(client, WITH_VIA)
    assert not d["compared"] and "boom" in d["error"]


def test_a_fault_with_several_findings_is_skipped_waived_and_restored_whole(client):
    ids = [f["id"] for f in client.get("/api/analysis").json()["findings"]][:2]
    assert len(ids) == 2

    def do(action, **more):
        r = client.post("/api/decide", json={"id": ids[0], "action": action, "ids": [*ids, "gone"], **more})
        assert r.status_code == 200, r.text
        return [f["decision"] for f in r.json()["findings"] if f["id"] in ids]

    assert do("skip") == ["skipped", "skipped"]
    assert do("waive", reason="slow edges") == ["waived", "waived"]
    assert {w["reason"] for w in load_setup(client.board).waivers.values()} == {"slow edges"}
    assert do("unwaive") == [None, None]
