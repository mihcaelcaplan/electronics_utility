"""The open questions on the server: looked for after the analysis, answered, changed, taken back, kept beside the board."""

from __future__ import annotations

import hashlib
import threading

import pytest

from emc_advisor import questions as Q, server
from emc_advisor.project import Setup, load_setup

from .test_loop_question import BUCK, board, far_cap
from .test_open_questions import split
from .test_questions import ISOLATED
from .test_roles_inference import board_of


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(server, "state", server.State())
    monkeypatch.setattr(server.State, "start_check", lambda self: None)
    c = TestClient(server.app)
    c.path = board(tmp_path, [*BUCK, far_cap(24)])
    c.post("/api/open", json={"path": str(c.path)}).raise_for_status()
    was = hashlib.sha1(c.path.read_bytes()).hexdigest()
    yield c
    found(c)
    assert hashlib.sha1(c.path.read_bytes()).hexdigest() == was  # nothing here writes the board


def found(c) -> dict:
    for _ in range(2000):
        q = c.get("/api/analysis").json()["questions"]
        if q["state"] != "looking":
            return q
        threading.Event().wait(0.01)
    raise AssertionError("the search never ended")


def loop_question(c) -> dict:
    return next(q for q in found(c)["open"] if q["kind"] == "loop")


def say(c, qid, answer):
    return c.post("/api/questions/answer", json={"id": qid, "answer": answer})


def test_the_questions_come_after_the_analysis_and_say_nothing_of_the_outcome(client):
    q = loop_question(client)
    assert found(client)["current"] and len(found(client)["open"]) <= 3
    assert [a["id"] for a in q["answers"]][-1] == "unsure" and all(set(a) == {"id", "label"} for a in q["answers"])
    assert q["waiting"] and q["why"]


@pytest.mark.parametrize("answer, state", [("yes", "confirmed"), ("fine", "fine"), ("no", "rejected"), ("unsure", None)])
def test_an_answer_is_kept_told_and_taken_back(client, answer, state):
    q = loop_question(client)
    r = say(client, q["id"], answer)
    r.raise_for_status()
    now = r.json()["questions"]
    assert q["id"] not in [x["id"] for x in now["open"]] and now["effect"]["id"] == q["id"] and now["effect"]["text"]
    assert ("more than 0.5 mm longer" in now["effect"]["text"]) == (answer == "fine")
    assert now["answered"][0]["id"] == q["id"] and now["answered"][0]["label"]
    assert next(iter((i["state"] for i in load_setup(client.path).loops.get("items", []))), None) == state
    server.state = server.State()  # restarted
    client.post("/api/open", json={"path": str(client.path)}).raise_for_status()
    again = found(client)
    assert [x["id"] for x in again["answered"]] == [q["id"]] and q["id"] not in [x["id"] for x in again["open"]] and again["effect"] is None
    client.post("/api/questions/undo", json={"id": q["id"]}).raise_for_status()
    assert not load_setup(client.path).asked and loop_question(client)["id"] == q["id"]


def test_an_answer_can_be_changed_at_once(client):
    q = loop_question(client)
    say(client, q["id"], "no").raise_for_status()
    r = say(client, q["id"], "yes")
    assert r.status_code == 200, r.text
    assert [i["state"] for i in load_setup(client.path).loops["items"]] == ["confirmed"]
    assert [(e["answer"], bool(e["answers"])) for e in r.json()["questions"]["answered"]] == [("yes", True)]


def test_what_was_changed_by_hand_is_no_longer_listed_as_your_answer(client):
    q = loop_question(client)
    say(client, q["id"], "yes").raise_for_status()
    lid = client.get("/api/loops").json()["loops"][0]["id"]
    client.post("/api/loops/decide", json={"action": "forget", "id": lid}).raise_for_status()
    for _ in range(1000):
        if client.get("/api/status").json()["reranking"] != "running":
            break
        threading.Event().wait(0.01)
    assert not found(client)["answered"]


def test_a_fix_that_no_longer_waits_is_told(client, tmp_path):
    (tmp_path / "g").mkdir()
    client.post("/api/open", json={"path": str(split(tmp_path / "g"))}).raise_for_status()
    q = next(q for q in found(client)["open"] if q["kind"] == "grounds")
    f = next(f for f in client.get("/api/analysis").json()["findings"] if f["id"] in q["waiting"])
    assert f["extra"]["fix_waits_for"] and not f["preview"]
    assert "1 fix no longer waits" in say(client, q["id"], "apart").json()["questions"]["effect"]["text"]
    client.post("/api/questions/undo", json={"id": q["id"]}).raise_for_status()
    assert not load_setup(tmp_path / "g" / "b.kicad_pcb").asked


def test_a_search_gives_way_to_a_new_save(client, monkeypatch):
    found(client)
    was, seen = client.path.read_bytes(), threading.Event()
    asking, base = server.state.asking, Q.Engine.run

    def endless(self, setup, stop=None, **kw):
        seen.set()
        for _ in range(3000):
            if stop():
                raise Q.OutOfTime
            threading.Event().wait(0.001)
        raise AssertionError("it did not give way")

    monkeypatch.setattr(Q.Engine, "run", endless)
    before = client.get("/api/analysis").json()["questions"]["open"]
    asking.cut = True  # look again
    server.state.start_questions()
    assert seen.wait(5)
    client.path.write_bytes(was + b"\n")
    for _ in range(500):
        if asking.cut:
            break
        threading.Event().wait(0.01)
    q = client.get("/api/analysis").json()["questions"]
    assert asking.cut and q["state"] == "looking" and [x["id"] for x in q["open"]] == [x["id"] for x in before]
    # the file is as it was after all: nothing is analysed again, and the search goes on by itself
    monkeypatch.setattr(Q.Engine, "run", base)
    client.path.write_bytes(was)
    client.get("/api/status").raise_for_status()
    assert not asking.cut and found(client)["open"]


def test_strange_answers_are_refused(client):
    q = loop_question(client)
    assert say(client, "nope", "yes").status_code == 404 and say(client, q["id"], "certainly").status_code == 422
    assert client.post("/api/questions/undo", json={"id": "nope"}).status_code == 422
    assert client.post("/api/questions/answer", json={"id": q["id"], "answer": "yes"}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert not load_setup(client.path).asked


# ---- an answer that the board speaks against ----------------------------------------------------------


def _opened(client, tmp_path, parts):
    (tmp_path / "other").mkdir()
    b = board_of(tmp_path / "other", parts)
    client.post("/api/open", json={"path": str(b.path)}).raise_for_status()
    found(client)
    return b


def test_you_are_told_when_the_parts_overrule_that_two_circuits_may_be_connected(client, tmp_path):
    b = _opened(client, tmp_path, ISOLATED)
    q = next(q for q in Q._Collector(Q.Engine(b).run(Setup()), Setup()).questions() if q.kind == "isolation")
    server.state.asking.question = lambda *_: q
    r = say(client, q.id, "joined").json()
    assert "U2 is a part made to separate circuits" in r["questions"]["effect"]["text"] and r["questions"]["effect"]["text"].endswith("the gap.")
    w = next(w["message"] for w in r["warnings"] if w["code"] == "possible_isolation")
    assert "U2 is a part made to separate circuits" in w and "please confirm" not in w


def test_a_role_that_the_pins_rule_out_is_refused_and_named_on_the_roles_screen(client, tmp_path):
    chips = [(f"U{i}", "MCU", [("VDD", "/RAIL"), ("GND", "GND"), ("PA0", f"/A{i}")]) for i in (1, 2, 3)]
    path = _opened(client, tmp_path, chips).path
    r = client.post("/api/setup", json={"roles": {"/RAIL": "switch_node"}}).json()
    no = r["setup"]["refused"]["/RAIL"]
    assert no["role"] == "switch_node" and "3 supply pins" in no["why"] and r["roles"]["/RAIL"]["role"] != "switch_node"
    left = r["setup"]["progress"]["roles_left"]
    r = client.post("/api/setup", json={"roles": {"/RAIL": "power"}}).json()
    assert not r["setup"]["refused"] and r["setup"]["progress"]["roles_left"] == left - 1

    q = Q.Question("roles", "rail", "What is /RAIL?", [Q.Answer(x, x, {"roles": {"/RAIL": x}}, 0.5) for x in ("switch_node", "power")], [], nets=["/RAIL"])
    server.state.asking.question = lambda *_: q
    r = say(client, q.id, "switch_node")
    assert r.status_code == 422 and r.json()["detail"].startswith("This answer was not taken over: ") and q.id not in load_setup(path).asked
