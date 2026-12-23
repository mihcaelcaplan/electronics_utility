"""Stitching capacitors through the server: jobs beside the page, one write at a time, and what happens to the schematic meanwhile.
The projects and the way KiCad is played are those of test_stitch_caps."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from emc_advisor import caps_desk, drc, fab_export, kicad_run, server
from emc_advisor import schematic as sc
from emc_advisor import stitch_caps as caps
from emc_advisor.project import load_setup, save_caps, save_setup

from .test_stitch_caps import ROOT, ROW, SUB, _sym, files, linked, lock, netlist, paste, project, running, same_ids, setup, u  # noqa: F401  (fixtures)

pytestmark = pytest.mark.skipif(drc.kicad_cli() is None, reason="kicad-cli not installed")
own_python = pytest.mark.skipif(drc.kicad_cli() is None or fab_export._kicad_python() is None, reason="needs KiCad's own Python")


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
        elif not s["caps"]["job"] and (not server.desk.live(server.desk.kept(c.board)) or server.desk.book(c.board).seen in (None, server.desk.book(c.board).synced)):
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
    v = rest(c)
    print(what, v["last"])  # shown when a test fails
    return v


def kinds(v) -> list[str]:
    return [e["kind"] for e in v["events"]]


def wait(c):
    """Accepted while the schematic is open."""
    lk = lock(c.board)
    v = do(c, "accept", ids=c.ids)
    assert v["last"]["ok"] and [x["status"] for x in v["caps"]] == ["waiting"] and v["schematic"] == "open", v["last"]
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


class Editor:
    """KiCad's board editor with the board open: ``text`` is what it holds in memory."""

    def __init__(self, c, monkeypatch):
        self.board, self.text, self.saves = c.board, c.board.read_text(), 0
        monkeypatch.setattr(server.kicad_bridge, "reload_hook", lambda p: (self.save, self.load))

    def save(self):
        self.saves += 1
        if self.board.read_text() != self.text:
            self.board.write_text(self.text)

    def load(self):
        self.text = self.board.read_text()


def stages(c, monkeypatch) -> list:
    """Every state of the steps that a job goes through."""
    seen, go = [], caps_desk.Job.go
    monkeypatch.setattr(caps_desk.Job, "go", lambda job, stage: (go(job, stage), seen.append([(x["id"], x["state"]) for x in job.view()["steps"]]))[0])
    return seen


MARK = '\t(gr_text "mine" (at 3 3) (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000abcd") (effects (font (size 1 1) (thickness 0.15))))\n'  # an edit of the user, far away


def edited(text: str, more: str = MARK) -> str:
    return text.rstrip()[:-1] + more + ")\n"


def test_a_guide_that_was_saved_along_is_told(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    k = Editor(c, monkeypatch)
    server.state.guides = ["g1"]
    k.text = edited(k.text, '\t(gr_line\n\t\t(start 3 3)\n\t\t(end 4 3)\n\t\t(stroke\n\t\t\t(width 0.12)\n\t\t\t(type solid)\n\t\t)\n\t\t(layer "Cmts.User")\n\t\t(uuid "g1")\n\t)\n')
    v = do(c, "accept", ids=c.ids)
    assert v["last"]["ok"] and "1 reroute guide line that was still drawn" in " ".join(v["last"]["notes"]) and '(uuid "g1")' in c.board.read_text()
    assert c.get("/api/status").json()["guides"]["saved"] == 1


def test_one_click_saves_the_users_edits_and_goes_on(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    k, seen = Editor(c, monkeypatch), stages(c, monkeypatch)
    shown = do(c, "plan")["plan"]["caps"][0]
    k.text = mine = edited(k.text)
    v = do(c, "accept", ids=shown["findings"])
    assert v["last"]["ok"] and v["caps"][0]["at"] == shown["at"] and '"mine"' in c.board.read_text() and '"C2"' in c.board.read_text() and k.text == c.board.read_text()
    assert [next(i for i, st in x if st == "now") for x in seen] == ["saving", "reading", "checking", "adding"] and dict(seen[-1])["reading"] == "done"
    k.text = twice = edited(k.text, MARK.replace("mine", "more").replace("abcd", "abce"))
    v = do(c, "undo", batch=v["caps"][0]["batch"])
    assert v["last"]["ok"] and v["caps"] == [] and c.board.read_text() == edited(mine, MARK.replace("mine", "more").replace("abcd", "abce")) and twice != mine  # as if the capacitor had never been


def test_nothing_unsaved_skips_the_reading(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    Editor(c, monkeypatch)
    seen = stages(c, monkeypatch)
    assert do(c, "accept", ids=do(c, "plan")["plan"]["caps"][0]["findings"])["last"]["ok"]
    assert dict(seen[-1]) == {"saving": "done", "reading": "skipped", "checking": "done", "adding": "now"}


def test_a_save_that_takes_the_place_stops_it(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    k = Editor(c, monkeypatch)
    before, shown = files(c.board), do(c, "plan")["plan"]["caps"][0]
    x, y = shown["at"]
    k.text = edited(k.text, f'\t(segment (start {x - 1} {y}) (end {x + 1} {y}) (width 0.2) (layer "{shown["side"]}.Cu") (net 1) (uuid "00000000-0000-4000-8000-00000000abcd"))\n')
    v = do(c, "accept", ids=shown["findings"])
    (one,) = v["last"]["changed"]
    assert v["last"]["status"] == "changed" and not v["last"]["ok"] and one["what"] == "place" and "not free any more" in one["text"] and "They change the offer" in v["last"]["message"]
    assert v["caps"] == [] and v["batches"] == [] and c.board.read_text() == k.text and files(c.board).items() - before.items() == {(c.board.name, k.text.encode())}  # saved, and nothing else


def test_a_save_that_settles_the_finding_stops_it(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    k, shown = Editor(c, monkeypatch), do(c, "plan")["plan"]["caps"][0]
    monkeypatch.setattr(caps, "check_return_via", lambda ctx: [])
    monkeypatch.setattr(caps, "check_return_gap", lambda ctx: [])
    k.text = edited(k.text)
    v = do(c, "accept", ids=shown["findings"])
    assert [x["what"] for x in v["last"]["changed"]] == ["gone"] and v["caps"] == [] and c.board.read_text() == k.text


def test_a_save_that_makes_the_place_worse_stops_it(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    k, shown = Editor(c, monkeypatch), do(c, "plan")["plan"]["caps"][0]
    monkeypatch.setattr(caps, "made_worse", lambda x, y: [ROW])
    k.text = edited(k.text)
    v = do(c, "accept", ids=shown["findings"])
    assert [x["what"] for x in v["last"]["changed"]] == ["worse"] and "0.25 mm gap" in v["last"]["message"] and v["caps"] == [] and c.board.read_text() == k.text


def test_a_place_kicad_turns_down_after_a_save_is_not_swapped(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    k, shown = Editor(c, monkeypatch), do(c, "plan")["plan"]["caps"][0]
    monkeypatch.setattr(caps, "_rules_broken", lambda *a: ({0: "too close"}, []))
    k.text = edited(k.text)
    v = do(c, "accept", ids=shown["findings"])
    assert v["last"]["status"] == "changed" and "KiCad turns down the place that was shown: too close" in v["last"]["message"] and v["caps"] == [] and c.board.read_text() == k.text


def test_edits_made_while_it_is_proved_are_kept_and_it_starts_again(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    k, shown = Editor(c, monkeypatch), do(c, "plan")["plan"]["caps"][0]
    real, runs = caps.prove, []

    def prove(*a, **kw):
        runs.append(1)
        if len(runs) == 1:
            k.text = edited(k.text)
        return real(*a, **kw)
    monkeypatch.setattr(caps, "prove", prove)
    v = do(c, "accept", ids=shown["findings"])
    assert v["last"]["ok"] and len(runs) == 2 and '"mine"' in c.board.read_text() and len(v["caps"]) == len(v["batches"]) == 1 and v["caps"][0]["at"] == shown["at"]
    monkeypatch.setattr(caps, "prove", real)
    n = [0]

    def always(*a, **kw):
        n[0] += 1
        k.text = edited(k.text, MARK.replace("mine", f"m{n[0]}").replace("abcd", f"ab{n[0]:02d}"))
        return checks(*a, **kw)
    checks = caps._checks
    monkeypatch.setattr(caps, "_checks", always)
    v = do(c, "undo", batch=v["caps"][0]["batch"])
    assert not v["last"]["ok"] and "again and again" in v["last"]["message"] and v["caps"] and '"C2"' in c.board.read_text()


def test_the_full_analysis_waits_for_a_click_that_goes_on(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    k, shown = Editor(c, monkeypatch), do(c, "plan")["plan"]["caps"][0]
    k.text = edited(k.text)
    opened, real, hold, there = [], server.State.open, threading.Event(), threading.Event()
    monkeypatch.setattr(server.State, "open", lambda self, p: (opened.append(caps_desk._stat(c.board)), real(self, p))[1])
    prove = caps.prove
    monkeypatch.setattr(caps, "prove", lambda *a, **kw: (there.set(), hold.wait(20), prove(*a, **kw))[-1])
    c.post("/api/caps/accept", json={"ids": shown["findings"]}).raise_for_status()
    assert there.wait(20)
    t = threading.Thread(target=lambda: c.post("/api/reanalyse"))
    t.start()
    time.sleep(0.5)
    assert opened == []
    hold.set()
    t.join(30)
    v = rest(c)
    assert v["last"]["ok"] and len(opened) == 1  # only the written board


def test_between_two_supplies_the_spot_is_shown_first(client, project, monkeypatch):  # noqa: F811
    monkeypatch.setattr("emc_advisor.checks._shared_grounds", lambda ctx, supplies: ["GND"])
    b = project()
    for f in b.parent.iterdir():
        if f.suffix in (".kicad_pcb", ".kicad_sch"):
            f.write_text(f.read_text().replace("GND", "+5V"))
    c, before = client.go(b), files(b)
    (no,) = do(c, "plan")["plan"]["refused"]
    ids = [no["finding"]]
    v = do(c, "accept", ids=ids, between=ids)  # the button below the refusal
    assert v["last"]["stopped"] and "Look at the spot first" in v["last"]["message"] and v["caps"] == [] and files(b) == before
    (o,) = v["plan"]["caps"]
    assert v["plan"]["current"] and o["findings"] == ids and any("as you asked" in n for n in o["notes"])
    v = do(c, "accept", ids=ids)  # "Add capacitor" on what is shown now
    assert v["last"]["ok"] and v["caps"][0]["at"] == o["at"]


def test_another_spot_that_makes_something_worse_is_shown_first(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    first = do(c, "plan")["plan"]["caps"][0]
    before, real, tried = files(c.board), caps._rules_broken, []

    def once(board, text, build, own):
        tried.append(1)
        return ({0: "too close"}, []) if len(tried) == 1 else real(board, text, build, own)
    monkeypatch.setattr(caps, "_rules_broken", once)
    monkeypatch.setattr(caps, "made_worse", lambda x, y: [ROW])
    v = do(c, "accept", ids=first["findings"])
    (other,) = v["plan"]["caps"]
    assert v["last"]["stopped"] and "KiCad turned down the spot that was shown" in v["last"]["message"] and "0.25 mm gap" in v["last"]["message"]
    assert files(c.board) == before and v["caps"] == [] and other["at"] != first["at"] and other["worse"] and v["plan"]["current"]
    v = do(c, "accept", ids=first["findings"])
    assert v["last"]["ok"] and v["caps"][0]["at"] == other["at"]


@own_python
def test_unsaved_changes_can_be_told_before_the_click(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    held = {"text": c.board.read_text()}
    monkeypatch.setattr(server.kicad_bridge, "open_board", lambda p: SimpleNamespace(get_as_string=lambda: held["text"]))
    ask = lambda: c.get("/api/caps/unsaved").json()  # noqa: E731
    assert ask() == {"unsaved": 0, "text": ""}
    held["text"] = held["text"].replace("(start 28 23)", "(start 28.5 23)")
    r, before = ask(), c.board.read_text()
    assert r["unsaved"] and "unsaved change" in r["text"] and "goes on by itself" in r["text"] and "add" not in r["text"] and c.board.read_text() == before

    def busy(p):
        raise server.kicad_bridge.KiCadBusy("routing")
    monkeypatch.setattr(server.kicad_bridge, "open_board", busy)
    assert ask() == {"unsaved": None, "text": ""}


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
    assert "save and close the schematic and the tool adds it" in v["line"] and v["paste"][0]["refs"] == ["C2"] and v["paste"][0]["text"].startswith("(lib_symbols")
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


def test_both_ways_are_told_alike(client, project):  # noqa: F811
    c = client.go(project("hier", rail="VDD_3V3"))
    lk, v = wait(c)
    (p,), (one, two) = v["paste"], v["routes"]
    assert p["label"] == "Copy for sheet Digital" and "sheet Digital" in p["help"] and "sheet Digital" in v["last"]["message"] and "sheet Digital" in v["line"]
    assert (one["id"], two["id"]) == ("paste", "close") and set(one) == set(two) and v["done"] is None
    for r in (one, two):
        assert r["ready"] and r["sheets"] == ["sheet Digital"] and "sheet Digital" in r["next"] and r["refs"] == ["C2"] and r["waiting_for"]
    lk.unlink()
    v = rest(c)
    assert v["routes"] == [] and v["done"]["route"] == "close" and v["done"]["text"] == "Done: C2 is on sheet Digital."


def test_the_main_sheet_has_a_name_too(client, project):  # noqa: F811
    c = client.go(project())
    _, v = wait(c)
    assert v["paste"][0]["label"] == "Copy for the main sheet"
    paste(c.board.with_suffix(".kicad_sch"), v["paste"][0]["text"], f"/{ROOT}")
    v = rest(c)
    assert v["done"]["route"] == "paste" and v["done"]["refs"] == ["C2"] and "the main sheet" in v["done"]["text"]


def test_a_reference_used_again_is_told_once(client, project):  # noqa: F811
    c = client.go(project())
    do(c, "accept", ids=c.ids)
    batch = c.get("/api/caps").json()["batches"][0]["id"]
    do(c, "undo", id=batch) if "id" in caps_desk.UndoReq.model_fields else do(c, "undo", batch=batch)
    c.ids = [f["id"] for f in c.get("/api/analysis").json()["findings"] if f["check"].startswith("return_")]
    _, v = wait(c)
    paste(c.board.with_suffix(".kicad_sch"), v["paste"][0]["text"], f"/{ROOT}")
    v = rest(c)
    assert v["done"]["refs"] == ["C2"] and v["done"]["text"].startswith("Done: C2 is on the main sheet")


def _wrong(client, project):
    c = client.go(project("hier", rail="VDD_3V3"))
    lk, v = wait(c)
    root = c.board.with_suffix(".kicad_sch")
    old = root.read_text()
    paste(root, v["paste"][0]["text"], f"/{ROOT}")
    return c, lk, root, old, rest(c)


def test_pasted_on_the_wrong_sheet(client, project):  # noqa: F811
    c, lk, root, old, v = _wrong(client, project)
    (n,) = v["notes"]
    assert (n["kind"], n["sheet_now"], n["sheet"], n["moving"]) == ("wrong_sheet", "/", "/Digital/", False) and v["caps"][0]["status"] == "waiting" and v["paste"] == []
    assert [(a["id"], a["label"], a["path"], a["ready"]) for a in n["actions"]] == [("move", "Move to sheet Digital", "/api/caps/move", True)]
    pasted = files(c.board)
    lk.unlink()
    v = rest(c)
    assert files(c.board) == pasted and v["notes"][0]["kind"] == "wrong_sheet" and v["notes"][0]["actions"][0]["ready"]  # it lasts, and nothing is done unasked
    root.write_text(old)
    v = rest(c)
    assert v["notes"] == [] and v["problems"] == [] and v["caps"][0]["status"] == "written" and netlist(c.board).of("C2") == {"1": "/Digital/VDD_3V3", "2": "GND"}


def test_move_waits_for_the_schematic_to_be_closed(client, project):  # noqa: F811
    c, lk, root, old, _ = _wrong(client, project)
    pasted = files(c.board)
    v = do(c, "move", refs=["C2"])
    assert files(c.board) == pasted and v["notes"][0]["moving"] and not v["notes"][0]["actions"][0]["ready"] and v["last"]["status"] == "waiting" and "close the schematic" in v["last"]["message"]
    v = do(c, "move", refs=["C2"], cancel=True)
    assert not v["notes"][0]["moving"]
    do(c, "move", refs=["C2"])
    lk.unlink()
    v = rest(c)
    assert v["notes"] == [] and v["caps"][0]["status"] == "written" and v["done"]["route"] == "move" and netlist(c.board).of("C2") == {"1": "/Digital/VDD_3V3", "2": "GND"}
    assert c.post("/api/caps/move", json={"refs": ["C2"]}).status_code == 409


def test_deleted_on_the_board(client, project):  # noqa: F811
    c = client.go(project())
    first = files(c.board)
    do(c, "accept", ids=c.ids)
    whole = c.board.read_text()
    cap = server.desk.kept(c.board)["caps"][0]
    text = sc._cut(whole, *caps._footprint_span(whole, cap["footprint"]))
    gone = caps.remove_items(text, list(cap["on_board"]["items"]), None)[0]
    c.board.write_text(gone)
    v = rest(c)
    (n,) = v["notes"]
    assert n["kind"] == "off_board" and [(a["id"], a["label"], a["ready"]) for a in n["actions"]] == [("drop_symbols", "Take the symbol out too", True), ("put_back", "Put it back", True)]
    v = do(c, "put_back", refs=["C2"])
    assert v["last"]["ok"] and v["notes"] == [] and v["caps"][0]["status"] == "written" and linked(c.board, "C2")
    text = c.board.read_text()
    text = sc._cut(text, *caps._footprint_span(text, cap["footprint"]))
    c.board.write_text(caps.remove_items(text, list(cap["on_board"]["items"]), None)[0])
    rest(c)
    lk = lock(c.board)
    v = do(c, "drop_symbols", refs=["C2"])
    assert v["notes"][0]["moving"] and [a["ready"] for a in v["notes"][0]["actions"]] == [False, True] and "C2" in netlist(c.board).parts
    v = do(c, "drop_symbols", refs=["C2"], cancel=True)
    assert [a["ready"] for a in v["notes"][0]["actions"]] == [True, True]
    lk.unlink()
    rest(c)
    v = do(c, "drop_symbols", refs=["C2"])
    assert v["last"]["ok"] and v["notes"] == [] and c.board.with_suffix(".kicad_sch").read_bytes() == first["t.kicad_sch"]


# ---- the schematic window to the front ------------------------------------------------------------------


def _kicads(monkeypatch, boards: dict, status=None, program="kicad"):
    """Played KiCads: {process: the board it has open}. Returns what was asked of them."""
    from pathlib import Path

    from kipy.proto.common.commands import editor_commands_pb2 as ec

    kb, calls = server.kicad_bridge, []

    def at(sock):
        pid = int(sock.stem.split("-")[1])
        b = boards[pid]
        doc = SimpleNamespace(project=SimpleNamespace(path=str(b.parent)))
        return SimpleNamespace(get_board=lambda: SimpleNamespace(_doc=doc, name=b.name),
                               run_action=lambda a: (calls.append((pid, a)), SimpleNamespace(status=status if status is not None else ec.RunActionStatus.RAS_OK))[1])
    monkeypatch.setattr(kb, "sockets", lambda: [Path(f"/x/api-{p}.sock") for p in boards])
    monkeypatch.setattr(kb, "_kicad_at", at)
    monkeypatch.setattr(kb, "_activate", lambda pid, every=False: (calls.append((pid, "front")), True)[1])
    monkeypatch.setattr(kb, "_program", lambda pid: program)
    monkeypatch.setattr(kb, "bring_to_front", lambda: (calls.append("any"), True)[1])
    return calls


def test_the_right_kicad_comes_to_the_front(client, project, monkeypatch, tmp_path):  # noqa: F811
    c = client.go(project())
    lock(c.board)
    calls = _kicads(monkeypatch, {7: tmp_path / "other" / c.board.name, 8: c.board})
    r = c.post("/api/kicad/front", json={"window": "schematic"}).json()
    assert r == {"raised": True, "app": True, "window": "schematic", "text": ""} and calls == [(8, server.kicad_bridge.SCHEMATIC_WINDOW), (8, "front")]


@pytest.mark.parametrize("case", ["none", "other project", "not known", "closed", "too late", "macOS says no, two run"])
def test_if_it_cannot_be_raised_the_window_is_named(client, project, monkeypatch, tmp_path, case):  # noqa: F811
    c = client.go(project())
    lk = lock(c.board)
    other = tmp_path / "other" / c.board.name
    calls = _kicads(monkeypatch, {"none": {}, "other project": {7: other}, "macOS says no, two run": {7: other, 8: c.board}}.get(case, {8: c.board}), status=99 if case == "not known" else None)
    if case == "closed":
        lk.unlink()
    if case == "too late":
        monkeypatch.setattr(server.kicad_bridge, "FRONT_S", -1)
    if case.startswith("macOS"):
        monkeypatch.setattr(server.kicad_bridge, "_activate", lambda pid, every=False: False)
    r = c.post("/api/kicad/front", json={"window": "schematic"})
    assert r.status_code == 200 and not r.json()["raised"] and "t.kicad_sch" in r.json()["text"] and "any" not in calls and not [x for x in calls if x[1] == "front"]


@pytest.mark.parametrize("program, sure", [("pcbnew", True), ("kicad", False)])
def test_the_board_editor_of_the_right_kicad(client, project, monkeypatch, tmp_path, program, sure):  # noqa: F811
    """Among several editors KiCad has no way to raise the board, so the page says which window it is."""
    c = client.go(project())
    calls = _kicads(monkeypatch, {7: tmp_path / "other" / c.board.name, 8: c.board}, program=program)
    r = c.post("/api/kicad/front", json={"window": "board"}).json()
    assert r["app"] and r["raised"] is sure and calls == [(8, "front")] and ("PCB Editor window of t.kicad_pcb" in r["text"]) is not sure


def test_show_in_kicad_raises_only_when_the_click_says_so(client, project, monkeypatch):  # noqa: F811
    c, kb = client.go(project()), server.kicad_bridge
    calls = _kicads(monkeypatch, {8: c.board})
    monkeypatch.setattr(kb, "select", lambda p, u, zoom=True: {"selected": len(u), "requested": len(u), "zoomed": True})
    assert "front" not in c.post("/api/kicad/select", json={"uuids": ["a"]}).json()
    assert c.post("/api/kicad/select", json={"uuids": [], "front": True}).json()["front"] is None and calls == []  # nothing to see there
    assert c.post("/api/kicad/select", json={"uuids": ["a"], "front": True}).json()["front"]["app"] and calls == [(8, "front")]
    monkeypatch.setattr(kb, "CLICK_S", -1)  # KiCad took too long: the user may be somewhere else by now
    assert "Click the PCB Editor" in c.post("/api/kicad/select", json={"uuids": ["a"], "front": True}).json()["front"]["text"] and len(calls) == 1


def test_a_call_goes_to_the_kicad_that_has_the_board(monkeypatch, tmp_path):
    from pathlib import Path

    import kipy

    kb, b, made = server.kicad_bridge, tmp_path / "t.kicad_pcb", []
    _kicads(monkeypatch, {7: tmp_path / "other" / b.name, 8: b})
    monkeypatch.delenv("KICAD_API_SOCKET", raising=False)
    monkeypatch.setattr(kipy, "KiCad", lambda **kw: (made.append(kw.get("socket_path")), SimpleNamespace(ping=lambda: None))[1])
    kb._connect(board_path=str(b))
    kb._connect(board_path=str(tmp_path / "third.kicad_pcb"))
    monkeypatch.setattr(kb, "sockets", lambda: [Path("/x/api-7.sock")])
    kb._connect(board_path=str(b))
    assert made == ["ipc:///x/api-8.sock", None, None]  # else the usual one, which is then asked which board it has


def test_the_main_program_is_never_started_to_raise_a_window(monkeypatch, tmp_path):
    kb, b = server.kicad_bridge, tmp_path / "t.kicad_pcb"
    calls = _kicads(monkeypatch, {8: b}, program="pcbnew")
    monkeypatch.setattr(kb, "_activate", lambda pid, every=False: False)
    assert kb.raise_window(str(b), "board") == {"app": False, "raised": False} and calls == []


def test_nothing_but_the_click_moves_a_window(client, project, monkeypatch):  # noqa: F811
    c = client.go(project())
    calls = _kicads(monkeypatch, {8: c.board})
    lk, v = wait(c)
    paste(c.board.with_suffix(".kicad_sch"), v["paste"][0]["text"], f"/{ROOT}")
    rest(c)
    lk.unlink()
    rest(c)
    assert calls == []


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
