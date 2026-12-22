"""The background check: "passed" only for what was in one run with everything offered, and nothing failed in it.

The planner and KiCad are stand-ins here, so that every order of rejections, replacements and answers can be played."""

from __future__ import annotations

import copy
import os
import random
import tempfile
import threading
import time
from pathlib import Path

import pytest

from emc_advisor import server
from emc_advisor.drc import DrcUnavailable

from .test_core import BOARD
from .test_fab_server import SUMMARY, B, four
from .test_server_state import TWO, _moves, _two_moves

X = {"a": 1.0, "b": 11.0, "c": 21.0}  # where each finding's spots start


def via(name: str) -> dict:
    """Spot "b2" is the third choice of finding "b"."""
    return {"at": [X[name[0]] + int(name[1:]), 3.0], "size": 0.6, "drill": 0.3, "net": "GND", "layers": ["F.Cu", "B.Cu"], "serves": [name[0]]}


def trim(name: str, k: int) -> dict:
    ring = [[0, 0], [k + 1, 0], [k + 1, 1], [0, 0]]
    return {"label": f"v{k}", "after": 1.0, "edits": [{"zone_uuid": f"z-{name}", "layer": "F.Cu", "net": "SW", "outline": ring, "removed": [ring], "old_area": 2.0,
                                                          "new_area": 1.0, "width": float(k), "fill": ring, "more_fills": []}]}


def names(vias, zones=()) -> frozenset[str]:
    out = {next(n for n, x in X.items() if x <= v.at[0] < x + 10) + str(round(v.at[0] % 10) - 1) for v in vias}
    return frozenset(out | {f"{z.zone_uuid[2:]}~{round(z.width)}" for z in zones})


class World:
    """``rules(offered)`` -> the names that KiCad would hold an error against. ``plan(rejected)`` -> finding -> its spots."""

    def __init__(self):
        self.runs: list[tuple[frozenset, frozenset]] = []
        self.on: list[tuple] = []  # for which file and build each of them was
        self.read: dict = {}
        self.rules = lambda have: set()
        self.plan = None  # or a planner of the test's own
        self.trims: dict[str, int] = {}  # finding -> its number of variants (it has no via then)
        self.before = lambda have: None
        self.real = server.analyse

    def verify(self, path, vias, tracks=None, zones=None, moves=None, build=None):
        have = names(vias, zones or [])
        self.before(have)
        bad = frozenset(self.rules(have) & have)
        self.on.append((server.file_fingerprint(path)["sha1"], build or ""))
        self.runs.append((have, bad))
        out = {}
        for x in [*vias, *(zones or [])]:
            n = next(iter(names([x]) if hasattr(x, "at") else names([], [x])))
            ok = n not in bad
            out[x.key] = {"ok": ok, "errors": [] if ok else ["too close"], "warnings": [], "project": "passed" if ok else "failed", "fab": "passed" if build else None,
                          "notes": [] if ok else [{"kind": "project_error", "text": "too close"}]}
        return out | {m.id: {"ok": True, "errors": [], "warnings": [], "notes": [], "project": "passed", "fab": None} for m in moves or []}

    def analyse(self, path, setup=None, drc=None, skipped=frozenset(), step=None):
        from emc_advisor.project import load_setup

        sha1 = server.file_fingerprint(path)["sha1"]
        if sha1 not in self.read:  # what does not depend on the plan is worked out once
            self.read[sha1] = self.real(path, setup)
        board, r = self.read[sha1][0], copy.deepcopy(self.read[sha1][1])
        setup = setup or load_setup(path)
        rejected = {k for k, v in (drc or {}).items() if not v["ok"]}
        free = lambda n: server._vias_of({"vias": [via(n)]})[0].key not in rejected  # noqa: E731
        base = next(f for f in r["findings"] if f.get("preview"))
        r["findings"] = []
        spots = self.plan(lambda n: not free(n)) if self.plan else {n: next((f"{n}{i}" for i in range(6) if free(f"{n}{i}")), None) for n in X}
        for n, s in spots.items():
            f = copy.deepcopy(base)
            f |= {"id": f"id-{n}", "title": n, "check": "return_via"}
            if n in self.trims:
                vs = [trim(n, k) for k in range(self.trims[n])]
                vs = [v for v in vs if server._zones_of({"variants": [v]}, 0)[0].key not in rejected]
                f["preview"] |= {"vias": [], "variants": vs, "chosen": min(setup.choices.get(f["id"], 0), max(len(vs) - 1, 0))}
                s = vs
            else:
                mine = setup.via_spots.get(n)
                f["preview"] |= {"vias": [{**via(s), "at": mine} if mine else via(s)] if s else []}
            if not s:
                f["preview"] = None
            r["findings"].append(f)
        return board, r


@pytest.fixture()
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(server, "analyse", w.analyse)
    monkeypatch.setattr(server, "verify", w.verify)
    monkeypatch.setattr(server, "verify_moves", lambda path, moves, build=None: w.verify(path, [], moves=moves, build=build))
    monkeypatch.setattr(server, "fab_on_board", lambda path, build, text=None: {})
    monkeypatch.setattr(server, "board_summary", lambda path, build, result=None: dict(SUMMARY))
    return w


def start(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(server, "state", server.State())
    p = tmp_path / "t.kicad_pcb"
    p.write_text(four(TWO))
    c = TestClient(server.app)
    c.board = p
    c.post("/api/open", json={"path": str(p)}).raise_for_status()
    return c


def settled(c) -> dict:
    for _ in range(1500):
        s, a = c.get("/api/status").json()["check"]["state"], c.get("/api/analysis").json()
        if s != "running" and all((f.get("preview") or {}).get("drc") != "pending" or f["decision"] == "waived" for f in a["findings"]):
            return a
        time.sleep(0.01)
    raise AssertionError(f"the check never finished: {server.state.check}")


def offered(a: dict) -> frozenset[str]:
    ps = [f["preview"] for f in a["findings"] if f.get("preview") and f["decision"] != "waived" and f["preview"]["drc"] != "unavailable"]
    return names([v for p in ps for v in server._vias_of(p)], [z for p in ps for z in server._zones_of(p)])


def passed(a: dict) -> frozenset[str]:
    ps = [f["preview"] for f in a["findings"] if f.get("preview") and f["preview"]["drc"] == "passed" and f["decision"] != "waived"]
    return names([v for p in ps for v in server._vias_of(p)], [z for p in ps for z in server._zones_of(p)])


def honest(w: World, a: dict) -> None:
    """Whatever is shown as passed, all that is offered went through one run together in which nothing failed."""
    if passed(a):
        now = (a["board"]["fingerprint"]["sha1"], a["fab"]["build"])
        assert any(offered(a) <= have and not bad for (have, bad), on in zip(w.runs, w.on) if on == now), (sorted(offered(a)), sorted(passed(a)), w.runs)


def decide(c, name, action, **kw):
    r = c.post("/api/decide", json={"id": f"id-{name}", "action": action, **kw})
    r.raise_for_status()
    return r.json()


# ---- one order at a time ------------------------------------------------------------------------------


def test_a_replacement_is_checked_with_the_fixes_that_passed(tmp_path, monkeypatch, world):
    world.rules = lambda have: {"b0"} | ({"b1"} if "a0" in have else set())  # b1 breaks a rule only next to a0
    a = settled(start(tmp_path, monkeypatch))
    honest(world, a)
    assert passed(a) == {"a0", "b2", "c0"}


def test_a_passed_fix_loses_its_pass_when_the_replacement_breaks_it(tmp_path, monkeypatch, world):
    world.rules = lambda have: {"b0"} | ({"a0"} if "b1" in have else set())
    a = settled(start(tmp_path, monkeypatch))
    honest(world, a)
    assert passed(a) == {"a1", "b1", "c0"}


def test_a_spot_that_comes_back_is_checked_in_its_new_company(tmp_path, monkeypatch, world):
    # b0 fails; b1 pushes a to a1, which fails, so a goes back to a0, which was never on the board with b1
    def plan(gone):
        b = next(f"b{i}" for i in range(6) if not gone(f"b{i}"))
        return {"a": "a1" if b == "b1" and not gone("a1") else next(x for x in ("a0", "a2") if not gone(x)), "b": b, "c": "c0"}

    world.plan = plan
    world.rules = lambda have: ({"b0", "a1"} | ({"a0"} if "b1" in have else set()))
    a = settled(start(tmp_path, monkeypatch))
    honest(world, a)
    assert passed(a) == {"a2", "b1", "c0"}


def test_a_dropped_fix_does_not_leave_the_real_culprit_passed(tmp_path, monkeypatch, world):
    # the error names nothing: it is held against b while there is one, and is really a's
    world.plan = lambda gone: {"a": next(f"a{i}" for i in range(6) if not gone(f"a{i}")), "b": None if gone("b0") else "b0", "c": "c0"}
    world.rules = lambda have: set() if "a0" not in have else {"b0"} if "b0" in have else {"a0"}
    a = settled(start(tmp_path, monkeypatch))
    honest(world, a)
    assert passed(a) == {"a1", "c0"}


def test_after_the_last_round_only_what_is_left_and_clean_together_passes(tmp_path, monkeypatch, world):
    world.rules = lambda have: {n for n in have if n[0] == "b"} | ({"a0"} if not any(n[0] == "b" for n in have) else set())
    a = settled(start(tmp_path, monkeypatch))
    honest(world, a)
    by = {f["title"]: f["preview"] for f in a["findings"]}
    assert by["b"]["drc"] == "unavailable" and "every version" in by["b"]["rules"]["reason"]
    assert by["a"]["drc"] == "unavailable" and passed(a) == {"c0"}  # a fails once b is out


def test_no_run_is_repeated_for_a_set_that_was_already_clean(tmp_path, monkeypatch, world):
    c = start(tmp_path, monkeypatch)
    settled(c)
    assert [have for have, _ in world.runs] == [{"a0", "b0", "c0"}]
    decide(c, "a", "accept"), decide(c, "b", "skip"), decide(c, "b", "waive", reason="ok")
    a = settled(c)
    assert len(world.runs) == 1 and passed(a) == {"a0", "c0"}
    decide(c, "b", "unwaive")
    assert passed(settled(c)) == {"a0", "b0", "c0"} and len(world.runs) == 1


def test_a_fix_that_comes_out_of_a_waiver_is_checked_with_the_rest(tmp_path, monkeypatch, world):
    from emc_advisor.project import Setup, save_setup

    world.rules = lambda have: {"b0"} if "a0" in have else set()
    save_setup(tmp_path / "t.kicad_pcb", Setup(waivers={"id-b": {"reason": "r", "at": 0, "title": "b", "check": "x"}}))
    c = start(tmp_path, monkeypatch)
    assert passed(settled(c)) == {"a0", "c0"}
    honest(world, decide(c, "b", "unwaive"))
    a = settled(c)
    honest(world, a)
    assert passed(a) == {"a0", "b1", "c0"}


def test_a_pass_of_two_halves_is_no_pass_of_the_whole():
    """The old fault: each item had been clean in some run, the three never together."""
    s = server.State()
    s.clean = [frozenset("ab"), frozenset("bc")]
    assert s.is_clean(frozenset("ab")) and s.is_clean(frozenset("c")) and not s.is_clean(frozenset("abc"))


def test_each_choice_of_variants_is_checked_as_it_would_be_written(tmp_path, monkeypatch, world):
    world.trims = {"a": 2, "b": 2}
    world.rules = lambda have: {"b~0"} if {"a~1", "b~0"} <= have else set()  # this mix only
    c = start(tmp_path, monkeypatch)
    a = settled(c)
    assert passed(a) == {"a~0", "b~0", "c0"} and len(world.runs) == 1
    shown = lambda a, n: [v["drc"] for f in a["findings"] if f["id"] == f"id-{n}" for v in f["preview"]["variants"]]  # noqa: E731
    assert shown(a, "a") == shown(a, "b") == ["passed", "when_chosen"]  # nothing "pending" with no check running
    decide(c, "a", "accept")
    go = threading.Event()
    world.before = lambda have: go.wait(20)
    a = decide(c, "a", "choose", variant=1)
    assert next(f for f in a["findings"] if f["id"] == "id-a")["preview"]["drc"] == "pending" and passed(a) == frozenset()
    assert c.get("/api/status").json()["check"]["state"] == "running"  # choosing it starts its check
    before = c.board.read_bytes()
    assert c.post("/api/batch/apply", json={"target": "copy"}).status_code == 409 and c.board.read_bytes() == before  # it is in the batch, unchecked
    go.set()
    a = settled(c)
    honest(world, a)
    assert "a~1" in passed(a) and "b~0" not in passed(a)


def test_an_error_nobody_was_named_for_is_known_in_the_next_round(tmp_path, monkeypatch, world):
    """The first replacement did not help: the next round is told about the error and where it was thought to come from."""
    told, what = [], ("starved_thermal", ())
    real = world.verify

    def verify(*a, again=None, **k):
        told.append(copy.deepcopy(again))
        out = real(*a, **k)
        for r in out.values():
            if not r["ok"]:
                r |= {"guessed": [what]} if len(told) == 1 else {"caused": [(what, (1.0, 3.0))]}
        return out

    monkeypatch.setattr(server, "verify", verify)
    world.rules = lambda have: {"a0"} if "a0" in have else {"a1"}
    a = settled(start(tmp_path, monkeypatch))
    assert told == [None, {what: []}, {what: [(1.0, 3.0)]}] and passed(a) == {"a2", "b0", "c0"}


def test_a_dragged_via_is_checked_with_the_fixes_that_passed(tmp_path, monkeypatch, world):
    c = start(tmp_path, monkeypatch)
    settled(c)
    world.rules = lambda have: {"a0"} if "b4" in have else set()
    monkeypatch.setattr(server, "_via_drag", lambda req: (None, {"ok": True, "via": via("b4"), "after": 1.0}))
    r = c.post("/api/fix/via/place", json={"finding_id": "id-b", "index": 0, "at": via("b4")["at"]})
    r.raise_for_status()
    honest(world, r.json())
    a = settled(c)
    honest(world, a)
    assert passed(a) == {"a1", "b4", "c0"}


def test_another_drill_in_the_same_spot_is_not_the_same_via(tmp_path, monkeypatch, world):
    c = start(tmp_path, monkeypatch)
    settled(c)
    plain = globals()["via"]
    monkeypatch.setitem(globals(), "via", lambda n: {**plain(n), "drill": 0.2})
    go = threading.Event()
    world.before = lambda have: go.wait(20)
    c.post("/api/check/retry").raise_for_status()
    assert passed(c.get("/api/analysis").json()) == frozenset()
    go.set()
    assert passed(settled(c)) == {"a0", "b0", "c0"} and len(world.runs) == 2


# ---- any order --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(int(os.environ.get("SEEDS", 16))))
def test_no_order_of_events_leaves_a_pass_that_was_not_earned(tmp_path, monkeypatch, world, seed):
    rnd = random.Random(seed)
    if seed % 3 == 0:
        world.trims = {"c": 2}
    spots = [f"{n}{i}" for n in X for i in range(4)] + [f"c~{k}" for k in range(2)]
    pairs = [(rnd.sample(spots, 2), rnd.random() < 0.5) for _ in range(14)]
    alone = set(rnd.sample(spots, 2))

    def rules(have):
        bad = alone & have
        for (p, q), other in pairs:
            if p in have and q in have:
                bad |= {q if other else p}  # sometimes held against the wrong one
        return bad

    def before(have):
        time.sleep(rnd.random() * 0.004)
        if rnd.random() < 0.07:
            raise DrcUnavailable("KiCad went away")

    world.rules, world.before = rules, before
    monkeypatch.setattr(server, "_via_drag", lambda req: (None, {"ok": True, "via": drop, "after": 1.0}))
    c = start(tmp_path, monkeypatch)
    for _ in range(14):
        n = rnd.choice(sorted(X))
        what = rnd.choice(["waive", "unwaive", "skip", "drag", "undrag", "retry", "fab", "choose", "cancel", "save", "wait", "wait"])
        if what in ("waive", "unwaive", "skip"):
            c.post("/api/decide", json={"id": f"id-{n}", "action": what, "reason": "r"})
        elif what == "drag":
            drop = via(f"{n}{rnd.randrange(4)}")
            c.post("/api/fix/via/place", json={"finding_id": f"id-{n}", "index": 0, "at": drop["at"]})
        elif what == "undrag":
            c.post("/api/fix/via/place", json={"finding_id": f"id-{n}", "index": 0})
        elif what == "retry":
            c.post("/api/check/retry").raise_for_status()
        elif what == "fab":
            c.post("/api/setup", json={"fab_build": rnd.choice(["", B])}).raise_for_status()
        elif what == "choose":
            c.post("/api/decide", json={"id": "id-c", "action": "choose", "variant": rnd.randrange(2)})
        elif what == "cancel":
            c.post("/api/check/cancel").raise_for_status()
        elif what == "save":
            c.board.write_text(c.board.read_text() + "\n")
            c.post("/api/reanalyse").raise_for_status()
        else:
            settled(c)
        for _ in range(3):
            honest(world, c.get("/api/analysis").json())
            time.sleep(0.002)
    honest(world, settled(c))


# ---- the write ----------------------------------------------------------------------------------------------


def _plain(text: str) -> str:
    import re

    text = re.sub(r'\(group "[^"]*"\s*\(uuid "[^"]*"\)', "(group", text)
    return re.sub(r"emc-advisor[^\"]*", "", text)


@pytest.mark.parametrize("target", ["board", "copy"])
def test_what_is_written_is_what_was_checked_last(tmp_path, monkeypatch, world, target):
    """With real text: the board the last check saw is the board that is written, label aside."""
    from emc_advisor import drc

    world.verify_real, seen = drc.verify, []
    c = start(tmp_path, monkeypatch)
    settled(c)
    _two_moves(c)
    decide(c, "a", "accept"), decide(c, "b", "accept")
    clash = [True]

    def report(board_path, text, build=None, allow_cut=False):
        seen.append(text)
        hit = [{"type": "clearance", "severity": "error", "description": "x", "items": [{"uuid": server._vias_of({"vias": [via("b0")]})[0].uuid, "pos": {"x": 1, "y": 1}}]}]
        return {"violations": hit if clash and clash.pop() else [], "unconnected_items": []}

    monkeypatch.setattr(drc, "_copy_and_run", report)
    monkeypatch.setattr(drc, "baseline", lambda *a, **k: [])
    monkeypatch.setattr(server, "verify", drc.verify)
    r = c.post("/api/batch/apply", json={"target": target})
    r.raise_for_status()
    rec = r.json()["record"]
    assert [h["finding_id"] for h in rec["held_back"]] == ["id-b"] and rec["counts"]["vias"] == 1 and rec["counts"]["moves"] == 2
    text = Path(rec["written_to"]).read_text()
    last = seen[1]  # the first had b in it
    assert _plain(text) == _plain(last) != _plain(seen[0])


def test_a_board_saved_during_the_last_check_is_not_written_even_to_a_copy(tmp_path, monkeypatch, world):
    c = start(tmp_path, monkeypatch)
    settled(c)
    decide(c, "a", "accept")
    changed = c.board.read_text() + "\n"
    world.before = lambda have: c.board.write_text(changed)
    r = c.post("/api/batch/apply", json={"target": "copy"})
    assert r.status_code == 409 and "changed" in r.json()["detail"] and not c.board.with_name("t-emc.kicad_pcb").exists()


def test_a_fix_changed_during_the_last_check_is_written_as_it_was_checked(tmp_path, monkeypatch, world):
    c = start(tmp_path, monkeypatch)
    settled(c)
    decide(c, "a", "accept")
    res = server.state.result

    def meanwhile(have):  # a drop that got in just before the write began
        next(f for f in res["findings"] if f["title"] == "a")["preview"]["vias"][0] = via("a3")

    world.before = meanwhile
    r = c.post("/api/batch/apply", json={"target": "copy"})
    r.raise_for_status()
    assert r.json()["record"]["vias"] == [server._vias_of({"vias": [via("a0")]})[0].uuid]


# ---- moves ------------------------------------------------------------------------------------------------------


def test_a_verdict_on_an_earlier_queue_never_reaches_the_moves(tmp_path, monkeypatch, world):
    c = start(tmp_path, monkeypatch)
    settled(c)
    go, sizes = threading.Event(), []

    def check(path, moves, build=None):
        sizes.append(len(moves))
        if len(moves) == 1:
            go.wait(20)
        return {m.id: {"ok": len(moves) == 1, "errors": ["clash"], "warnings": []} for m in moves}

    monkeypatch.setattr(server, "verify_moves", check)
    from .test_server_state import _drag

    _drag(c, "w-1", (11, 5), (11, 5.6)), _drag(c, "x-1", (27, 22), (27, 22.6))
    go.set()
    assert {m["drc"] for m in _moves(c)["moves"]} == {"failed"} and sorted(sizes) == [1, 2]
    time.sleep(0.05)
    assert {m["drc"] for m in _moves(c)["moves"]} == {"failed"}


# ---- stopping --------------------------------------------------------------------------------------------------------


@pytest.fixture()
def hanging(tmp_path, monkeypatch):
    """The real code around a KiCad that never finishes, once ``on`` is set."""
    from emc_advisor import drc

    from .test_kicad_run import FAKE

    log, cli = tmp_path / "pids", tmp_path / "kicad-cli"
    cli.write_text(FAKE % log)
    cli.chmod(0o755)
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))

    class H:
        def on(self):
            monkeypatch.setattr(drc, "kicad_cli", lambda: str(cli))
            monkeypatch.setattr(server, "kicad_cli", lambda: str(cli))
            monkeypatch.setattr(server, "verify", drc.verify)
            monkeypatch.setattr(server, "verify_moves", drc.verify_moves)

        def alive(self) -> list[int]:
            out = []
            for p in log.read_text().split() if log.exists() else []:
                try:
                    os.kill(int(p), 0)
                    out.append(int(p))
                except ProcessLookupError:
                    pass
            return out

        def wait(self, n: int) -> None:
            for _ in range(1000):
                if len(self.alive()) == n and (n or not os.listdir(temp)):
                    return
                time.sleep(0.01)
            raise AssertionError((self.alive(), os.listdir(temp)))

    return H()


def test_stopping_the_check_marks_nothing_as_passed_and_offers_it_again(tmp_path, monkeypatch, world, hanging):
    verify = server.verify
    hanging.on()
    c = start(tmp_path, monkeypatch)
    hanging.wait(2)
    s = c.get("/api/status").json()["check"]
    assert s["state"] == "running" and s["progress"]["what"] == "fixes" and s["progress"]["expected"] and s["progress"]["now"] == ["the project's rules"]
    c.post("/api/check/cancel").raise_for_status()
    a = settled(c)
    hanging.wait(0)  # KiCad, its child and the temporary folder are gone
    assert passed(a) == frozenset() and all(f["preview"]["drc"] == "unavailable" and "you stopped" in f["preview"]["rules"]["reason"] for f in a["findings"])
    s = c.get("/api/status").json()["check"]
    assert s["state"] == "unavailable" and s["stopped"] and "progress" not in s
    assert c.post("/api/decide", json={"id": "id-a", "action": "accept"}).status_code == 409
    time.sleep(0.1)
    assert c.get("/api/status").json()["check"]["state"] == "unavailable" and not hanging.alive()  # it does not start again by itself
    monkeypatch.setattr(server, "verify", verify)
    c.post("/api/check/retry").raise_for_status()
    assert passed(settled(c)) == {"a0", "b0", "c0"}


def test_stopping_the_check_of_moves(tmp_path, monkeypatch, world, hanging):
    from .test_server_state import _drag

    c = start(tmp_path, monkeypatch)
    settled(c)
    again = server.verify_moves
    hanging.on()
    _drag(c, "w-1", (11, 5), (11, 5.6))
    hanging.wait(2)
    first = hanging.alive()
    _drag(c, "x-1", (27, 22), (27, 22.6))  # a newer queue ends the check of the old one
    for _ in range(500):
        if len(hanging.alive()) == 2 and not set(first) & set(hanging.alive()):
            break
        time.sleep(0.01)
    assert len(hanging.alive()) == 2 and not set(first) & set(hanging.alive())
    assert c.get("/api/status").json()["check"]["progress"]["what"] == "moves"
    c.post("/api/check/cancel").raise_for_status()
    ms = _moves(c)["moves"]
    assert len(ms) == 2 and all(m["drc"] == "unchecked" and "you stopped" in m["rules"]["reason"] for m in ms)
    hanging.wait(0)
    monkeypatch.setattr(server, "verify_moves", again)
    c.post("/api/check/retry").raise_for_status()
    assert all(m["drc"] == "passed" for m in _moves(c)["moves"])


@pytest.mark.parametrize("event", ["save", "fab", "board"])
def test_a_save_a_fab_change_and_another_board_end_the_running_check(tmp_path, monkeypatch, world, hanging, event):
    quick = server.verify
    hanging.on()
    c = start(tmp_path, monkeypatch)
    hanging.wait(2)
    monkeypatch.setattr(server, "verify", quick)
    if event == "save":
        c.board.write_text(c.board.read_text() + "\n")
        c.post("/api/reanalyse").raise_for_status()
    elif event == "fab":
        c.post("/api/setup", json={"fab_build": B}).raise_for_status()
    else:
        other = tmp_path / "other" / "o.kicad_pcb"
        other.parent.mkdir()
        other.write_text(c.board.read_text())
        c.post("/api/open", json={"path": str(other)}).raise_for_status()
    hanging.wait(0)
    assert passed(settled(c)) == {"a0", "b0", "c0"}


def test_stopping_the_last_check_writes_nothing(tmp_path, monkeypatch, world, hanging):
    c = start(tmp_path, monkeypatch)
    settled(c)
    decide(c, "a", "accept")
    before = c.board.read_text()
    hanging.on()
    got = []
    t = threading.Thread(target=lambda: got.append(c.post("/api/batch/apply", json={"target": "board"})))
    t.start()
    hanging.wait(2)
    assert c.get("/api/status").json()["check"]["progress"]["what"] == "write"
    c.post("/api/check/cancel").raise_for_status()
    t.join(20)
    assert got[0].status_code == 503 and "nothing was written" in got[0].json()["detail"] and "you stopped" in got[0].json()["detail"]
    assert c.board.read_text() == before and not c.board.with_name("t-emc-restore").exists()
    hanging.wait(0)
    assert server.state.writing is None


def test_a_time_limit_and_a_crash_can_be_checked_again(tmp_path, monkeypatch, world):
    for e in (DrcUnavailable("KiCad did not finish within 5 minutes"), RuntimeError("boom")):
        world.before = lambda have, e=e: (_ for _ in ()).throw(e)
        c = start(tmp_path, monkeypatch)
        a = settled(c)
        assert passed(a) == frozenset() and c.get("/api/status").json()["check"]["state"] in ("unavailable", "error")
        world.before = lambda have: None
        c.post("/api/check/retry").raise_for_status()
        assert passed(settled(c)) == {"a0", "b0", "c0"}


def test_a_check_that_fails_twice_still_ends(tmp_path, monkeypatch, world):
    """The check fails, and so does marking the fixes as not checked: the page must not say "checking" for ever."""
    verify, could_not = server.verify, server.State._could_not

    def broken(*a, **k):
        raise RuntimeError("no")

    monkeypatch.setattr(server, "verify", broken)
    monkeypatch.setattr(server.State, "_could_not", broken)
    c = start(tmp_path, monkeypatch)
    for _ in range(300):
        s = c.get("/api/status").json()["check"]
        if s["state"] != "running":
            break
        time.sleep(0.01)
    assert s["state"] == "error" and passed(c.get("/api/analysis").json()) == frozenset()
    monkeypatch.setattr(server, "verify", verify)
    monkeypatch.setattr(server.State, "_could_not", could_not)
    c.post("/api/check/retry").raise_for_status()
    assert passed(settled(c)) == {"a0", "b0", "c0"}


def test_a_passed_fix_says_in_one_line_which_warnings_it_adds(tmp_path, monkeypatch, world):
    real = world.verify

    def verify(*a, **k):
        r = real(*a, **k)
        for key, v in r.items():
            v["warned"] = {"silk_over_copper": 5} if server._vias_of({"vias": [via("a0")]})[0].key == key else {}
        return r

    monkeypatch.setattr(server, "verify", verify)
    a = settled(start(tmp_path, monkeypatch))
    assert {f["title"]: f["preview"]["rules"]["warned"] for f in a["findings"]} == {"a": "5 new silkscreen warnings", "b": "", "c": ""}
    assert passed(a) == {"a0", "b0", "c0"}
