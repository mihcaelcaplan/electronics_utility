"""Showing things: where a command goes, what the page and KiCad answer, and that nothing else happens. KiCad is a stand-in."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace as Thing

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from kipy.proto.common.commands import editor_commands_pb2 as ec
from shapely.geometry import box

from emc_advisor import kicad_bridge, view
from emc_advisor.board import Track
from emc_advisor.feed import Version

from .test_facts import BOARD, board

SHOWN = {"result": "shown", "why": "", "now": "there"}


class Kicad:
    """Notes every call; ``busy``: the user is routing. A call that is not here, a write above all, fails the test."""

    def __init__(self):
        self.name, self.calls, self.visible, self.active, self.chosen, self.zooms, self.busy, self.knows = "b.kicad_pcb", [], [3, 34], 3, ["mine"], [], False, True

    def __getattr__(self, name):
        raise AssertionError(f"the view must not call {name}")

    def _in(self, name):
        self.calls.append(name)
        if self.busy:
            raise RuntimeError("KiCad is busy and cannot respond to API requests right now")

    def get_item_bounding_box(self, x):
        self._in("idle?")
        return []

    def get_visible_layers(self):  # KiCad 9.0.1 answers this one, the next two and get_as_string also while a tool is active
        return list(self.visible)

    def set_visible_layers(self, x):
        self._in("layers")
        self.visible = list(x)

    def get_active_layer(self):
        return self.active

    def set_active_layer(self, x):
        self._in("active")
        self.active = x

    def get_selection(self):
        return [kicad_bridge._Id(u) for u in self.chosen]

    def clear_selection(self):
        self._in("clear")
        self.chosen = []

    def add_to_selection(self, x):
        self._in("select")
        self.chosen += [i.id.value for i in x]
        return self.chosen

    def run_action(self, a):
        self._in(a)
        if a.endswith("zoomFitSelection"):
            self.zooms.append(list(self.chosen))
        return ec.RunActionResponse(status=ec.RunActionStatus.RAS_OK if self.knows else ec.RunActionStatus.RAS_INVALID)


@pytest.fixture()
def site(tmp_path, monkeypatch):
    """The routes on a small board, with a stand-in KiCad."""
    items, facts = board(tmp_path)
    path, k = tmp_path / "b.kicad_pcb", Kicad()
    monkeypatch.setattr(kicad_bridge, "_connect", lambda **kw: k)
    monkeypatch.setattr(kicad_bridge, "_board_for", lambda p: k)
    monkeypatch.setattr(kicad_bridge, "raise_window", lambda p, w: k.calls.append("front") or {"app": True, "raised": False})
    now = Thing(board=facts.board, result={"board": {"fingerprint": {"sha1": "aa"}}})
    state = Thing(session="s1", history=Thing(current=now), feed=Thing(lock=threading.RLock(), past={}, newest={}))

    def pointed(id):
        if id != "f:1":
            raise HTTPException(404, "gone")
        return ["a"], [5, 5, 6, 6], "a finding", ["/CLK"], []

    app = FastAPI()
    pages = view.add_view_routes(app, lambda: state, lambda: (path, {}), pointed)
    web = TestClient(app)
    return Thing(kicad=k, pages=pages, state=state, path=path, items=items, board=facts.board, web=web, go=lambda **kw: web.post("/api/view", json=kw))


def tab(site, name="t", idle=0.0, answer=None, for_s=1.5):
    """A page that asks every 50 ms and answers with ``answer``; returns the commands it gets."""
    got, stop = [], time.time() + for_s

    def run():
        while time.time() < stop:
            if c := site.pages.ask(name, idle, got[-1]["n"] if got else 0):
                got.append(c)
                if answer:
                    site.pages.shown(name, c["n"], answer)
            time.sleep(0.05)

    threading.Thread(target=run, daemon=True).start()
    time.sleep(0.15)
    return got


# ---- the page --------------------------------------------------------------------------------------------


def test_the_page_shows_and_says_so(site):
    got = tab(site, answer=SHOWN)
    r = site.go(to="net:/CLK", note="look\nhere").json()
    assert r["result"] == "shown" and got[0]["to"]["kind"] == "net" and got[0]["to"]["id"] == "/CLK" and got[0]["highlight"]["nets"] == ["/CLK"] and "\n" not in got[0]["note"]


def test_no_page_and_a_silent_page_are_never_called_shown(site, monkeypatch):
    monkeypatch.setattr(view, "REPLY_S", 0.3)
    r = site.go(to="part:R1").json()
    assert (r["result"], r["why"]) == ("no", "the page is not open")
    tab(site)
    r = site.go(to="part:R1").json()
    assert r["result"] == "unknown"


def test_only_the_tab_used_last_moves_and_only_it_can_answer(site):
    old, new = tab(site, "old", 60, SHOWN), tab(site, "new", 1, None)
    threading.Timer(0.4, lambda: site.pages.shown("old", 1, SHOWN)).start()
    threading.Timer(0.8, lambda: site.pages.shown("new", 1, {**SHOWN, "result": "offered"})).start()
    assert site.go(to="part:R1").json()["result"] == "offered" and len(new) == 1 and not old


def test_a_page_opened_later_does_not_jump(site, monkeypatch):
    monkeypatch.setattr(view, "FRESH_S", 0.1)
    monkeypatch.setattr(view, "REPLY_S", 0.2)
    site.pages.tabs["x"] = (time.monotonic(), time.monotonic())
    site.go(to="part:R1")
    assert site.pages.ask("y", 0, 0) is None


def test_the_user_pressing_show_later_is_told_once(site):
    tab(site, answer={"result": "offered", "why": "following is off", "now": ""}, for_s=4)
    assert site.go(to="part:R1").json()["result"] == "offered"
    site.pages.shown("t", 1, {"result": "shown", "why": "the user pressed Show", "now": ""})
    assert site.go(to="part:R1").json()["late"]["why"] == "the user pressed Show" and site.go(to="part:R1").json()["late"] is None


def test_the_page_is_opened_once(site, monkeypatch):
    runs = []
    monkeypatch.setattr(view.subprocess, "run", lambda cmd, **kw: runs.append(cmd) or Thing(returncode=0, stderr=""))
    monkeypatch.setattr(site.pages.news, "wait_for", lambda *a, **kw: None)
    assert site.go(to="open").json()["now"] == "The page is not open." and not runs
    for _ in range(2):
        site.go(to="open", browser=True)
    assert len(runs) == 1 and runs[0][0] == "open" and runs[0][1].startswith("http://127.0.0.1:")
    site.pages.opened = -1e9
    site.pages.tabs["t"] = (time.monotonic() - 20, 0)  # a hidden tab asks seldom
    assert "not visible" in site.go(to="open", browser=True).json()["now"] and len(runs) == 1


# ---- KiCad -------------------------------------------------------------------------------------------------


def test_kicad_zooms_with_room_and_the_selection_is_the_thing_itself(site):
    r = site.go(to="part:R1", where="kicad").json()
    assert r["result"] == "shown" and "1 of 1 items selected" in r["now"] and site.kicad.chosen == ["r"] and site.kicad.zooms and "front" not in site.kicad.calls


def test_an_empty_spot_is_framed_and_the_users_selection_comes_back(site):
    r = site.go(to="at:9,6,3", where="kicad").json()
    assert r["result"] == "shown" and site.kicad.chosen == ["mine"] and site.kicad.zooms[0] and "mine" not in site.kicad.zooms[0] and "the user's selection kept" in r["now"]


def test_while_the_user_is_routing_nothing_is_touched_and_nobody_waits(site):
    site.kicad.busy, t0 = True, time.time()
    r = site.go(to="part:R1", where="kicad").json()
    assert r["result"] == "no" and "in the middle of something" in r["why"] and time.time() - t0 < 1 and site.kicad.calls == ["idle?"]


def test_a_zoom_that_kicad_refused_is_not_claimed(site):
    site.kicad.knows = False
    r = site.go(to="part:R1", where="kicad").json()
    assert r["result"] == "no" and "NOT zoomed" in r["now"]


def test_layers_and_back(site):
    f, b, edge = (kicad_bridge.layer_id(x) for x in ("F.Cu", "B.Cu", "Edge.Cuts"))
    site.kicad.visible = [f, edge]
    site.go(layers="+B.Cu", active="B.Cu", where="kicad")
    assert site.kicad.visible == [f, edge, b] and site.kicad.active == b
    site.go(layers="B.Cu", to="part:U1", where="kicad")
    assert site.kicad.visible == [b, edge]
    r = site.go(to="back", where="kicad").json()
    assert site.kicad.visible == [f, edge] and site.kicad.active == 3 and site.kicad.chosen == ["mine"] and "cannot put the zoom back" in r["now"]
    assert site.go(to="back", where="kicad").status_code == 422


def test_back_leaves_layers_alone_that_the_user_changed_since(site):
    site.go(layers="B.Cu", where="kicad")
    site.kicad.visible = [7]
    assert "had changed the layers since" in site.go(to="back", where="kicad").json()["now"] and site.kicad.visible == [7]


def test_items_around_a_spot_frame_it():
    row = [Track(f"{x},{y}", "F.Cu", "n", 0.2, [(x, y), (x + 1, y)]) for x in range(0, 100, 5) for y in range(0, 100, 5)]
    b, want = Thing(footprints=[], vias=[], tracks=[*row, Track("long", "F.Cu", "n", 0.2, [(0, 0), (99, 99)])]), (31, 41, 49, 59)
    ids = view.around(b, want)
    got = box(*view._bounds([t.line for t in b.tracks if t.uuid in ids]))
    assert "long" not in ids and got.intersection(box(*want)).area > 0.6 * box(*want).area and got.area < 2.5 * box(*want).area


# ---- both ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("ask, says", [
    ({"to": "net:nope"}, "not one net"), ({"to": "part:Q9"}, "not a part"), ({"to": "at:1"}, "write at:"), ({"to": "area:F.Cu,0,0"}, "write at:"), ({"to": "x"}, "go to f:"), ({}, "say where"),
    ({"layers": "X.Cu"}, "not a copper layer"), ({"layers": "+F.Cu"}, "KiCad only"), ({"layers": "X.Cu", "where": "kicad"}, "not a layer"), ({"to": "part:R1", "show": "after"}, "drawn fix"),
    ({"to": "changes", "where": "kicad"}, "only be shown on the page"), ({"to": "changes"}, "no earlier save")])
def test_what_cannot_be_shown_says_why(site, ask, says):
    r = site.go(**ask)
    assert r.status_code == 422 and says in r.json()["detail"]


def test_the_last_save_as_shapes(site, tmp_path):
    (d := tmp_path / "n").mkdir()
    items, f = board(d, BOARD.replace("(start 10 5) (end 15 5)", "(start 10 5) (end 15 6)").replace("(at 15 5)", "(at 15 6)"))
    old, new = Version(site.board, site.items, "a", 1.0), Version(f.board, items, "b", 2.0)
    before, after, cut = view.shapes(old, new)
    assert cut == 0 and {"type": "line", "layer": "F.Cu", "pts": [[10, 5], [15, 6]], "width": 0.2} in after and len(before) == 3 == len(after)
    site.state.feed.past[site.path], site.state.feed.newest[site.path] = [old, new], new
    got = tab(site, answer=SHOWN)
    assert site.go(to="changes", show="before").json()["result"] == "shown" and got[0]["changes"]["show"] == "before" and got[0]["changes"]["at"] == 1.0


# ---- late and slow pages ---------------------------------------------------------------------------


def test_a_late_report_comes_with_the_next_answer(site, monkeypatch):
    monkeypatch.setattr(view, "REPLY_S", 0.3)
    tab(site)
    assert site.go(to="part:R1").json()["result"] == "unknown"
    site.pages.cmd["tab"] = "t"
    site.pages.shown("t", 1, SHOWN)
    late = site.go(to="net:/CLK").json()["late"]
    assert late["result"] == "shown" and "R1" in late["label"] and late["n"] == 1


def test_a_page_that_was_slow_to_ask_still_gets_the_command(site):
    site.pages.tabs["t"] = (time.monotonic() - 8, time.monotonic() - 8)
    threading.Timer(0.3, lambda: tab(site, answer=SHOWN)).start()
    assert site.go(to="part:R1").json()["result"] == "shown"


def test_a_page_that_nobody_sees_is_said_at_once_and_goes_there_later(site):
    site.pages.ask("t", 0, 0, True)
    t0 = time.monotonic()
    assert site.go(to="part:R1").json()["result"] == "hidden" and time.monotonic() - t0 < 1
    assert site.go(to="net:/CLK").json()["result"] == "hidden"
    site.pages.cmd["at"] -= 300  # long after it was sent
    assert site.pages.ask("new", 0, 0) is None  # a page opened since does not jump
    c = site.pages.ask("t", 0, 0)
    assert c["n"] == 2 and "known" not in c  # only the newest
    site.pages.shown("t", 2, {**SHOWN, "result": "hidden"})
    assert site.pages.late is None
    site.pages.shown("t", 2, SHOWN)
    assert site.pages.late["result"] == "shown"


def test_a_tab_that_can_be_seen_comes_before_a_hidden_one(site):
    site.pages.ask("hidden", 0, 0, True)
    got = tab(site, "seen", 60, SHOWN)
    assert site.go(to="part:R1").json()["result"] == "shown" and len(got) == 1


def test_a_tab_is_a_place_on_the_page_only():
    for key, name in view.TABS.items():
        t = view.resolve(f"tab:{key}", None, None)
        assert (t["kind"], t["id"], t["label"], t["box"]) == ("tab", key, f"the tab {name}", None)
    with pytest.raises(ValueError, match="tab:problems"):
        view.resolve("tab:billing", None, None)
