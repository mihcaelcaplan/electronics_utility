"""The loop screen's endpoints: your answers are kept beside the board, the board is never written, findings follow."""

from __future__ import annotations

import hashlib
import threading

import pytest

from emc_advisor import server
from emc_advisor.project import load_setup

from .test_loops import BUCK, board
from .test_rules import cap


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(server, "state", server.State())
    monkeypatch.setattr(server.State, "start_check", lambda self: None)
    c = TestClient(server.app)
    c.path = board(tmp_path, [*BUCK, cap("C9", (18, 20), "+12V", "GND"), cap("C8", (18, 23), "+12V", "GND")])
    c.post("/api/open", json={"path": str(c.path)}).raise_for_status()
    c.bytes = hashlib.sha1(c.path.read_bytes()).hexdigest()
    yield c
    settled(c)
    assert hashlib.sha1(c.path.read_bytes()).hexdigest() == c.bytes  # nothing here writes the board


def settled(c) -> dict:
    for _ in range(1000):
        s = c.get("/api/status").json()
        if s["reranking"] != "running":
            return s
        threading.Event().wait(0.01)
    raise AssertionError("the findings never caught up")


def first(c) -> dict:
    return c.get("/api/loops").json()["loops"][0]


def decide(c, action, **kw):
    return c.post("/api/loops/decide", json={"action": action, **kw})


def sent(loop) -> list[dict]:
    return [{k: s[k] for k in ("ref", "pin", "pad")} for s in loop["steps"]]


def test_an_answer_is_in_the_reply_kept_beside_the_board_and_taken_back(client):
    l = first(client)
    assert l["state"] == "proposed" and l["node"]
    r = decide(client, "confirm", id=l["id"]).json()
    assert r["id"] == l["id"] and [x["state"] for x in r["loops"]["loops"]] == ["confirmed"]
    assert load_setup(client.path).loops
    assert settled(client)["reranking"] == ""
    assert first(client)["state"] == "confirmed"  # also by the analysis that followed
    client.post("/api/open", json={"path": str(client.path)}).raise_for_status()
    assert first(client)["state"] == "confirmed"
    assert decide(client, "forget", id=l["id"]).json()["loops"]["loops"][0]["state"] == "proposed"


def test_a_change_is_measured_before_it_is_saved(client):
    l = first(client)
    other = next(o["ref"] for a in client.post("/api/loops/detail", json={"id": l["id"]}).json()["alternatives"] if a["ref"] == l["cap"] for o in a["options"])
    v = client.post("/api/loops/validate", json={"id": l["id"], "swap": [l["cap"], other]}).json()
    assert v["ok"] and v["loop"]["cap"] == other and v["loop"]["measured"]["length"] > 0
    assert first(client)["cap"] == l["cap"] and not load_setup(client.path).loops  # asking kept nothing
    r = decide(client, "correct", id=l["id"], steps=v["sent"]).json()
    assert r["loops"]["loops"][0]["state"] == "corrected" and r["loops"]["loops"][0]["cap"] == other
    assert r["loops"]["loops"][0]["measured"]["length"] == v["loop"]["measured"]["length"]


def test_steps_that_do_not_join_are_refused_with_the_reason(client):
    l = first(client)
    bad = [sent(l)[0], sent(l)[2]]
    assert client.post("/api/loops/validate", json={"steps": bad, "whole": False}).json()["errors"][0]["why"]
    r = decide(client, "correct", id=l["id"], steps=bad)
    assert r.status_code == 422 and "step" in r.json()["detail"]
    assert decide(client, "confirm", id="nothing").status_code == 404
    assert decide(client, "praise", id=l["id"]).status_code == 422
    assert not load_setup(client.path).loops


def test_a_loop_can_be_drawn_and_one_rejected(client):
    l = first(client)
    r = decide(client, "reject", id=l["id"]).json()["loops"]
    assert not r["loops"] and [x["id"] for x in r["rejected"]] == [l["id"]]
    r = decide(client, "draw", steps=sent(l)).json()
    assert [(x["id"], x["state"]) for x in r["loops"]["loops"]] == [(r["id"], "drawn")]


def test_answers_in_a_row_do_not_start_an_analysis_each(client, monkeypatch):
    l, runs, go = first(client), [], threading.Event()
    real = server.State.open

    def slow(self, path):
        runs.append(1)
        go.wait(10)
        return real(self, path)

    monkeypatch.setattr(server.State, "open", slow)
    for action in ("confirm", "forget", "confirm", "forget", "confirm"):
        assert decide(client, action, id=l["id"]).status_code == 200  # not held up by the one that runs
    go.set()
    settled(client)
    assert len(runs) == 2  # the first, and one for all that came while it ran
    assert first(client)["state"] == "confirmed"


def test_an_answer_given_during_an_analysis_is_not_lost(client, monkeypatch):
    l = first(client)
    monkeypatch.setattr(server, "_rerank_soon", lambda path: None)
    old = server.state.mover()
    decide(client, "confirm", id=l["id"])
    old.ctx.user_loops, old.ctx.hot_loops, old.ctx.loop_answers = [], None, {}  # as a context built just before the answer
    server.state._loops = None
    assert first(client)["state"] == "confirmed"


def test_a_tried_move_is_kept_as_words_only(client):
    l = first(client)
    mv = [{"ref": l["cap"], "dx": -3.1, "dy": 0, "turn": 90}]
    t = client.post("/api/loops/try", json={"id": l["id"], "moves": mv}).json()
    n, = client.post("/api/loops/note", json={"id": l["id"], "moves": mv}).json()["notes"]
    assert n["text"].startswith(f"{l['cap']}: 3.1 mm left, turned 90°, loop {l['measured']['length']:.1f} → {t['measured']['length']:.1f} mm")
    assert any(w in n["text"] for w in ("smaller loop", "larger loop", "mixed", "same size"))
    assert n["moves"] == mv and load_setup(client.path).loop_notes == [n]
    assert first(client)["measured"] == l["measured"]
    assert client.post("/api/loops/note", json={"remove": n["id"]}).json()["notes"] == []
    assert client.post("/api/loops/note", json={"id": l["id"], "moves": []}).status_code == 422


def test_a_part_without_a_known_loop_can_be_left_at_that(client, monkeypatch):
    real = server.loops.loop_view
    monkeypatch.setattr(server.loops, "loop_view", lambda ctx: {**real(ctx), "not_known": [{"ref": "Q4", "reason": "no gate net"}]})
    assert client.get("/api/loops").json()["not_known"] == [{"ref": "Q4", "reason": "no gate net", "left": False}]
    assert decide(client, "leave", id="Q4").json()["loops"]["not_known"][0]["left"]
    assert not decide(client, "unleave", id="Q4").json()["loops"]["not_known"][0]["left"]
    assert decide(client, "leave", id="Q9").status_code == 404


def test_pins_name_every_pad(client):
    l, r = first(client), client.get("/api/loops/pins").json()
    assert r["sha1"] == client.get("/api/loops").json()["sha1"]
    assert all(r["pins"][s["pad"]] == s["pin"] for s in l["steps"])


def test_a_fine_length_is_quiet_kept_and_taken_back(client):
    l = first(client)
    assert l["fine"] is None and l["quiet"] is False
    r = decide(client, "fine", id=l["id"]).json()["loops"]["loops"][0]
    assert r["quiet"] and r["state"] == "proposed" and r["fine"] == pytest.approx(l["measured"]["length"], abs=0.01)  # nothing was said about the path
    settled(client)
    client.post("/api/open", json={"path": str(client.path)}).raise_for_status()
    assert first(client)["quiet"] and load_setup(client.path).loops
    assert decide(client, "confirm", id=l["id"]).status_code == 200
    r = decide(client, "not_fine", id=l["id"]).json()["loops"]["loops"][0]
    assert r["fine"] is None and not r["quiet"]


def test_each_phase_has_its_own_next_step_and_a_new_one_after_confirm(tmp_path, client):
    from .test_loops import bridge
    from .test_rules import part

    items = [x for i in range(3) for x in bridge(2 * i + 1, (15 + 8 * i, 15), f"PH{i}_SW")]
    items.append(part("J1", (55, 30), *((0, i, f"PH{i}_SW") for i in range(3))))
    path = board(tmp_path, items, "phases")
    client.post("/api/open", json={"path": str(path)}).raise_for_status()
    f, = (f for f in client.get("/api/analysis").json()["findings"] if f["check"] == "hot_loop")
    ids = f["extra"]["step_loops"]
    detail = lambda i, **kw: client.post("/api/loops/detail", json={"id": i, **kw}).json()  # noqa: E731
    assert len(ids) == 3 and "step" not in detail(ids[0])  # not worked out yet: the loop is not kept waiting
    steps = [detail(i, step=True)["step"] for i in ids]
    assert len({s["text"] for s in steps}) == 3 and all(s["kind"] == "add_capacitor" and s["confirm_first"] for s in steps)
    assert detail(ids[1])["step"] == steps[1]
    decide(client, "confirm", id=ids[1]).raise_for_status()
    now = detail(ids[1], step=True)["step"]  # without waiting for the findings
    assert now["kind"] == "add_capacitor" and not now["confirm_first"] and now["need"]["possible"] and now["need"]["loop_id"] == ids[1]
    assert detail(ids[0], step=True)["step"]["confirm_first"]
