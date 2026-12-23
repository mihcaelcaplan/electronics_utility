"""Stitching capacitors through the server: jobs beside the page, one write at a time, and what happens to the schematic meanwhile.
The projects and the way KiCad is played are those of test_stitch_caps."""

from __future__ import annotations

import threading
import time

import pytest

from emc_advisor import caps_desk, drc, kicad_run, server
from emc_advisor import schematic as sc
from emc_advisor import stitch_caps as caps
from emc_advisor.project import load_setup, save_caps, save_setup

from .test_stitch_caps import ROOT, SUB, _sym, files, linked, lock, netlist, paste, project, running, same_ids, setup, u  # noqa: F401  (fixtures)

pytestmark = pytest.mark.skipif(drc.kicad_cli() is None, reason="kicad-cli not installed")


@pytest.fixture()
def client(monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(server, "state", server.State())
    monkeypatch.setattr(server.State, "start_check", lambda self: None)
    monkeypatch.setattr(caps_desk, "CLOSED_FOR_S", 0.6)
    monkeypatch.setattr(caps_desk, "QUIET_S", 0.05)
    c = TestClient(server.app)

    def go(b, **kw):
        save_setup(b, setup(b))
        c.post("/api/open", json={"path": str(b)}).raise_for_status()
        c.board = b
        c.ids = [f["id"] for f in c.get("/api/analysis").json()["findings"] if f["check"].startswith("return_")]
        return c
    c.go = go
    yield c
    end = time.time() + 60
    while server.desk.job and time.time() < end:
        time.sleep(0.05)


def rest(c, seconds=60) -> dict:
    """Poll like the page until nothing is going on and nothing is due."""
    end = time.time() + seconds
    while time.time() < end:
        s = c.get("/api/status").json()
        if s["stale"]:
            c.post("/api/reanalyse").raise_for_status()
        elif not s["caps"]["job"] and server.desk.book(c.board).seen in (None, server.desk.book(c.board).synced):
            return c.get("/api/caps").json()
        time.sleep(0.05)
    raise AssertionError(f"still going on: {s}")


def do(c, what, **body) -> dict:
    r = c.post(f"/api/caps/{what}", json=body)
    assert r.status_code == 200, r.text
    end = time.time() + 60
    while c.get("/api/status").json()["caps"]["job"]:
        assert time.time() < end
        time.sleep(0.02)
    return rest(c)


def kinds(v) -> list[str]:
    return [e["kind"] for e in v["events"]]


def wait(c):
    """Accepted while the schematic is open."""
    lk = lock(c.board)
    v = do(c, "accept", ids=c.ids)
    assert v["last"]["ok"] and [x["status"] for x in v["caps"]] == ["waiting"] and v["schematic"] == "open", v
    return lk, v


# ---- the jobs ------------------------------------------------------------------------------------------


def test_plan_then_accept_then_undo(client, project):  # noqa: F811
    b = project()
    c = client.go(b)
    before = files(b)
    v = do(c, "plan")
    assert v["plan"]["current"] and len(v["plan"]["caps"]) == 1 and v["last"] is None and files(b) == before
    shown = v["plan"]["caps"][0]
    v = do(c, "accept", ids=shown["findings"])
    (x,) = v["caps"]
    assert v["last"]["ok"] and x["ref"] == "C2" and x["at"] == shown["at"] and x["status"] == "written" and x["sheet"]  # the place that was shown
    assert not v["plan"]["current"] and v["line"] == "" and v["paste"] == [] and v["events"] == []
    assert not c.get("/api/status").json()["stale"] and server.state.sha1 == drc_sha(b)  # analysed again
    r = c.post("/api/batch/rollback", json={"batch_id": x["batch"]})
    assert r.status_code == 409 and "their own list" in r.json()["detail"]
    v = do(c, "undo", batch=x["batch"])
    assert v["last"]["ok"] and v["caps"] == [] and v["batches"][0]["undone"] and files(b) == before
    assert c.post("/api/caps/undo", json={"batch": x["batch"]}).status_code == 409


def drc_sha(b):
    return server.file_fingerprint(b)["sha1"]


def test_what_is_refused_at_once(client, project):  # noqa: F811
    c = client.go(project())
    assert c.post("/api/caps/accept", json={"ids": ["nope"]}).status_code == 404
    assert c.post("/api/caps/accept", json={"ids": []}).status_code == 422
    assert c.post("/api/caps/accept", json={"ids": c.ids, "between": ["x"]}).status_code == 404
    assert c.post("/api/caps/undo", json={"batch": "nope"}).status_code == 404
    assert c.post("/api/caps/restore", json={"refs": ["C2"]}).status_code == 409
    assert c.post("/api/caps/cancel").json() == {"stopped": False}
    assert c.post("/api/caps/plan", json={}, headers={"X-Board": "/other.kicad_pcb"}).status_code == 412
    assert c.post("/api/caps/plan", json={}, headers={"Origin": "http://example.com"}).status_code == 403
    server.state.writing = {"what": "Writing the batch"}
    assert c.post("/api/caps/accept", json={"ids": c.ids}).status_code == 409
    server.state.writing = None
    c.board.write_text(c.board.read_text() + "\n")
    assert "changed on disk" in c.post("/api/caps/accept", json={"ids": c.ids}).json()["detail"]
    s = load_setup(c.board)
    s.parts = {}
    save_setup(c.board, s)
    assert "pick a stitching capacitor" in c.post("/api/caps/plan", json={}).json()["detail"]


def test_the_page_goes_on_while_it_is_proved_and_it_can_be_stopped(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    before, hold, there = files(c.board), threading.Event(), threading.Event()
    real = caps.prove
    monkeypatch.setattr(caps, "prove", lambda *a, **k: (there.set(), hold.wait(20), kicad_run.current().check(), real(*a, **k))[-1])
    c.post("/api/caps/accept", json={"ids": c.ids}).raise_for_status()
    assert there.wait(20)
    s = c.get("/api/status").json()
    assert s["writing"] is None and s["caps"]["job"]["what"] == "accept" and s["caps"]["job"]["can_stop"] and "copy" in s["caps"]["job"]["step"]
    c.post("/api/decide", json={"id": c.ids[0], "action": "skip"}).raise_for_status()  # answers are taken
    assert c.post("/api/caps/accept", json={"ids": c.ids}).status_code == 409
    assert c.post("/api/caps/cancel").json() == {"stopped": True}
    hold.set()
    v = rest(c)
    assert v["last"]["stopped"] and "Nothing was written" in v["last"]["message"] and files(c.board) == before and v["batches"] == []


def test_saved_while_it_is_proved(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    before, real = files(c.board), caps.prove

    def late(*a, **k):
        out = real(*a, **k)
        c.board.write_text(c.board.read_text() + "\n")
        return out
    monkeypatch.setattr(caps, "prove", late)
    v = do(c, "accept", ids=c.ids)
    assert not v["last"]["ok"] and v["caps"] == [] and "saved meanwhile" in v["last"]["message"]
    before["t.kicad_pcb"] += b"\n"
    assert files(c.board) == before


def test_it_waits_for_another_write_and_an_answer_given_meanwhile_stays(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    real, state = caps.prove, server.state

    def late(*a, **k):
        out = real(*a, **k)
        state.writing = {"what": "Writing the batch to a copy"}
        threading.Timer(0.5, lambda: setattr(state, "writing", None)).start()
        return out
    monkeypatch.setattr(caps, "prove", late)
    old = load_setup(c.board)  # as an answer that is being worked out now has it
    v = do(c, "accept", ids=c.ids)
    assert v["last"]["ok"], v["last"]
    old.enclosure = "metal"
    save_setup(c.board, old)
    s = load_setup(c.board)
    assert s.enclosure == "metal" and len(s.stitch_caps["caps"]) == 1


def test_a_board_without_capacitors_costs_nothing(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())

    def no(*a, **k):
        raise AssertionError("nothing is looked at")
    for owner, name in ((server.desk, "stamp"), (server.desk, "start"), (caps_desk, "Schematic"), (caps_desk, "lock_file"), (caps, "sync")):
        monkeypatch.setattr(owner, name, no)
    before = threading.active_count()
    for i in range(3):
        c.board.write_text(c.board.read_text() + "\n")
        assert c.get("/api/status").json()["stale"]
        c.post("/api/reanalyse").raise_for_status()
        assert c.get("/api/status").json()["caps"] == {"version": server.desk.version, "job": None, "line": "", "schematic": "", "settling": False}
    assert threading.active_count() <= before


# ---- the schematic is open ------------------------------------------------------------------------------


def test_closed_later_it_is_added_by_itself_but_not_at_once(client, project):  # noqa: F811
    c = client.go(project())
    lk, v = wait(c)
    assert "close it, or paste" in v["line"] and v["paste"][0]["refs"] == ["C2"] and v["paste"][0]["text"].startswith("(lib_symbols")
    was = files(c.board)
    lk.unlink()
    t = time.time()
    s = c.get("/api/status").json()["caps"]
    assert s["settling"] and s["job"] is None
    while files(c.board) == was:
        c.get("/api/status")
        assert time.time() < t + 30
        time.sleep(0.02)
    assert time.time() - t > 0.6
    v = rest(c)
    assert kinds(v) == ["written"] and v["line"] == "" and netlist(c.board).of("C2") == {"1": "+3V3", "2": "GND"}


def test_a_lock_that_comes_back_holds_it_up(client, project):  # noqa: F811
    c = client.go(project())
    lk, _ = wait(c)
    was = files(c.board)
    lk.unlink()
    c.get("/api/status")
    time.sleep(0.3)
    lock(c.board)
    v = rest(c)
    time.sleep(0.6)
    v = rest(c)
    assert v["caps"][0]["status"] == "waiting" and files(c.board) == was


def test_pasted_and_saved(client, project):  # noqa: F811
    c = client.go(project())
    _, v = wait(c)
    paste(c.board.with_suffix(".kicad_sch"), v["paste"][0]["text"], f"/{ROOT}")
    v = rest(c)
    assert kinds(v) == ["pasted"] and v["caps"][0]["status"] == "written" and v["line"] == "" and v["paste"] == []


def test_a_stale_lock_after_a_crash(client, project, running):  # noqa: F811
    c = client.go(project())
    lk, _ = wait(c)
    running["kicad"] = False  # it crashed: its lock file stays
    c.board.with_suffix(".kicad_sch").touch()
    v = rest(c)
    assert lk.exists() and v["schematic"] == "stale" and kinds(v) == ["written"] and v["caps"][0]["status"] == "written"
    assert netlist(c.board).of("C2") == {"1": "+3V3", "2": "GND"}


def test_unsaved_work_left_by_a_crash_is_kept(client, project, running):  # noqa: F811
    c = client.go(project())
    wait(c)
    running["kicad"] = False
    root = c.board.with_suffix(".kicad_sch")
    root.with_name(f"_autosave-{root.name}").write_text(root.read_text())
    was = files(c.board)
    v = rest(c)
    assert files(c.board) == was and v["schematic"] == "unsaved" and "unsaved changes" in v["line"]


def test_an_old_state_saved_over_the_symbols(client, project):  # noqa: F811
    c = client.go(project())
    root = c.board.with_suffix(".kicad_sch")
    old = root.read_text()
    do(c, "accept", ids=c.ids)
    root.write_text(old)
    v = rest(c)
    (n,) = v["notes"]
    assert kinds(v) == ["gone"] and n["add_again"] and n["refs"] == ["C2"] and "Add again?" in n["text"] and root.read_text() == old  # never unasked
    root.touch()
    assert kinds(rest(c)) == ["gone"]  # told once
    v = do(c, "restore", refs=["C2"])
    assert v["last"]["ok"] and v["notes"] == [] and v["caps"][0]["status"] == "written" and "C2" in netlist(c.board).parts


def test_pasted_on_the_wrong_sheet(client, project):  # noqa: F811
    c = client.go(project("hier", rail="VDD_3V3"))
    lk, v = wait(c)
    root = c.board.with_suffix(".kicad_sch")
    old = root.read_text()
    assert v["paste"][0]["sheet"] == "/Digital/"
    paste(root, v["paste"][0]["text"], f"/{ROOT}")
    v = rest(c)
    assert [n["kind"] for n in v["notes"]] == ["wrong_nets"] and "another sheet" in v["notes"][0]["text"] and v["caps"][0]["status"] == "waiting" and v["line"]
    lk.unlink()
    v = rest(c)
    assert "move it to its own sheet or delete it" in v["problems"][0] and len(v["events"]) == 1  # it is not added a second time
    root.write_text(old)
    v = rest(c)
    assert v["notes"] == [] and v["problems"] == [] and v["caps"][0]["status"] == "written" and netlist(c.board).of("C2") == {"1": "/Digital/VDD_3V3", "2": "GND"}


def test_pasted_twice(client, project):  # noqa: F811
    c = client.go(project())
    _, v = wait(c)
    root = c.board.with_suffix(".kicad_sch")
    clip = v["paste"][0]["text"]
    paste(root, clip, f"/{ROOT}")
    once = root.read_text()
    paste(root, clip, f"/{ROOT}", keep_ids=False, refs={"C2": "C3"}, at=(40, 60))
    v = rest(c)
    assert sorted(kinds(v)) == ["pasted", "twice"] and [n["kind"] for n in v["notes"]] == ["twice"] and "C3" in v["notes"][0]["text"] and not v["notes"][0]["add_again"]
    root.write_text(root.read_text() + "\n")
    assert rest(c)["notes"]  # it stays until the copy is gone
    root.write_text(once)
    v = rest(c)
    assert v["notes"] == [] and v["caps"][0]["status"] == "written"


# ---- KiCad has the board open -----------------------------------------------------------------------------


def test_an_open_board_is_relinked_only_when_asked(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    b = c.board
    _, v = wait(c)
    held = b.with_name(f"~{b.name}.lck")
    held.write_text("{}")
    calls = []
    monkeypatch.setattr(server.kicad_bridge, "reload_hook", lambda p: (lambda: calls.append("save"), lambda: calls.append("reload")))
    paste(b.with_suffix(".kicad_sch"), v["paste"][0]["text"], f"/{ROOT}", keep_ids=False, refs={"C2": "C7"})
    # the number went to another part meanwhile, so KiCad gave the pasted one a new number and id
    other = _sym(301, "t:C", 200, 101.6, {f"/{ROOT}": "C2"}, "1uF")
    f = b.with_suffix(".kicad_sch")
    f.write_text(f.read_text().replace("\t(sheet_instances", other + "\t(sheet_instances"))
    was = b.read_bytes()
    v = rest(c)
    assert calls == [] and b.read_bytes() == was and "Try again" in v["problems"][0], v
    v = do(c, "sync")
    assert "reload" in calls and v["problems"] == [] and v["last"]["ok"] and linked(b, "C7") and not linked(b, "C2")


def test_what_is_kept_is_checked_when_the_board_is_opened_again(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    lk, _ = wait(c)
    lk.unlink()
    server.desk.books.clear()  # the advisor was started again
    monkeypatch.setattr(server, "state", server.State())
    c.post("/api/open", json={"path": str(c.board)}).raise_for_status()
    v = rest(c)
    assert kinds(v) == ["written"] and v["caps"][0]["status"] == "written"
    save_caps(c.board, {})
    assert rest(c)["caps"] == []
