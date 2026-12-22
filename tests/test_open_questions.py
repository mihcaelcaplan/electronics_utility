"""The few open questions: at most three, the loop among them, and answers that stick and change the main list."""

from __future__ import annotations

import json

import pytest

from emc_advisor import questions as Q
from emc_advisor.analysis import analyse
from emc_advisor.board import load_board
from emc_advisor.project import Setup, answered_facts, load_setup, save_setup

from .test_loop_question import BUCK, board, far_cap
from .test_return_path import C4, FAR, SCK, make
from .test_roles_inference import board_of
from .test_questions import ISOLATED
from .test_rules import SOLID, cap, part
from .test_lists import trace
from .test_slots import SPLIT


def ask(path, setup=None, **k):
    return Q.open_questions(load_board(path), setup or Setup(), **k)


def after(path, setup):
    """Saved, read back and analysed, as the next save of the board does it."""
    save_setup(path, setup)
    return analyse(path)[1]


def loops_of(r):
    return [f for f in r["findings"] if f["check"] == "hot_loop"]


# ---- the budget --------------------------------------------------------------------------------------------------


def busy(tmp_path):
    items = [*BUCK, far_cap(26), FAR]
    for i in range(6):  # connectors and data lines enough for a dozen questions
        items += [part(f"J{i + 2}", (4 + 9 * i, 36), (0, 0, f"/L{i}"), (0, 1, "GND"), lib="Connector:PinHeader_1x02"), part(f"U{i + 5}", (4 + 9 * i, 30), (0, 0, f"/L{i}", "OUT"), (0, 1, "GND", "GND"))]
    return board(tmp_path, items)


def test_three_at_most_with_the_loop_among_them(tmp_path):
    o = ask(busy(tmp_path))
    assert o.state == "question" and 1 <= len(o.questions) <= Q.MAX_OPEN == 3
    assert [q.kind for q in o.questions].count("loop") == 1
    assert len(ask(busy(tmp_path), budget=1).questions) == 1 and ask(busy(tmp_path), budget=1).questions[0].kind == "loop"


def test_each_choice_says_what_it_would_change(tmp_path):
    d = ask(busy(tmp_path)).to_dict()
    json.dumps(d)
    q = next(q for q in d["questions"] if q["kind"] == "loop")
    assert q["text"] == "This is your longest switching loop: U1, C1, 26 mm. Is this the path?"
    assert [a["id"] for a in q["answers"]] == ["yes", "fine", "no", "unsure", "later"]
    by_id = {a["id"]: a["changes"] for a in q["answers"]}
    assert q["text"] in by_id["no"]["leave"] and by_id["unsure"] is None and by_id["later"] is None


def test_without_time_there_are_still_questions(tmp_path):
    o = ask(busy(tmp_path), limit_s=0.0)
    assert o.questions and len(o.questions) <= 3 and any(q.kind == "loop" for q in o.questions)


# ---- the loop ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("choice, state", [("yes", "confirmed"), ("fine", "fine"), ("no", "rejected")])
def test_an_answer_about_the_loop_survives_a_save_and_is_not_asked_again(tmp_path, choice, state):
    path = board(tmp_path, [*BUCK, far_cap(26)])
    o = ask(path)
    q, = [q for q in o.questions if q.kind == "loop"]
    r = after(path, o.answer(q.id, choice))
    assert [i["state"] for i in load_setup(path).loops["items"]] == [state]
    assert not [f for f in loops_of(r) if f["extra"]["loop"] == "question"]
    assert not [q for q in ask(path, load_setup(path)).questions if q.kind == "loop"]
    back = Q.undo(load_setup(path), q.id)
    assert back.loops == {} and [q.kind for q in ask(path, back).questions].count("loop") == 1


def test_a_loop_that_is_short_for_its_parts_is_a_note_and_not_asked_about(tmp_path):
    for mm, name in ((21, "short"), (26, "long")):  # 6 mm of either lie inside the parts
        path = board(tmp_path, [*BUCK, far_cap(mm)], name=name)
        f, = [f for f in analyse(path)[1]["findings"] if f["extra"].get("loop") == "question"]
        assert f["list"] == ("main" if name == "long" else "notes") and bool([q for q in ask(path).questions if q.kind == "loop"]) == (name == "long")
        assert name == "long" or "short for its parts" in f["list_reason"] and "loop screen" in f["list_reason"]


def test_not_sure_about_the_loop_holds_until_it_changes(tmp_path):
    path = board(tmp_path, [*BUCK, far_cap(26)])
    o = ask(path)
    q, = [q for q in o.questions if q.kind == "loop"]
    unsure = o.answer(q.id, "unsure")
    assert not [q for q in ask(path, unsure).questions if q.kind == "loop"]
    (tmp_path / "n").mkdir()
    assert [q for q in ask(board(tmp_path / "n", [*BUCK, far_cap(25)]), unsure).questions if q.kind == "loop"]


def test_an_answer_about_one_loop_leaves_the_others_alone(tmp_path):
    path = board(tmp_path, [*BUCK, far_cap(26)])
    o = ask(path)
    q, = [q for q in o.questions if q.kind == "loop"]
    other = {"id": "other", "state": "confirmed", "owner": {"ref": "U9"}, "steps": [{"ref": "U9", "pin": "1", "net": "X"}]}
    newer = Setup(loops={"schema": 1, "items": [other]})  # confirmed in the meantime
    said = Q.answer(o.base.ctx, newer, q, "yes")
    assert {i["id"] for i in said.loops["items"]} == {"other", q.answers[0].patch["loop"]["id"]}
    assert said.asked[q.id]["label"] == "Yes, this is the path"
    assert Q.undo(said, q.id).loops == newer.loops
    said.loops["items"] = [{**i, "note": "mine"} for i in said.loops["items"]]  # changed by hand since: it stays
    assert len(Q.undo(said, q.id).loops["items"]) == 2


def row(i, list_="main", preview=None, **k):
    return {"id": i, "title": f"T{i}", "list": list_, "merged_into": None, "group": {"id": f"g{i}", "members": [{"id": i}]}, "extra": {}, "preview": preview, **k}


@pytest.mark.parametrize("before, after_, text", [
    ([row("a"), row("b"), row("c")], [row("a", preview={"vias": 1})], "2 findings gone, 1 fix now offered."),
    ([row("a"), row("b")], [row("a"), row("b", "notes")], "1 moved to the notes."),
    ([row("a")], [row("a"), row("n", "notes")], "Nothing changed in the main list."),
    ([row("a")], [row("a"), row("b")], "1 finding added.")])
def test_what_an_answer_did_in_words(before, after_, text):
    assert Q.effect(before, after_)["text"] == text


# ---- fixes that wait ------------------------------------------------------------------------------------------------------


def split(tmp_path, tie=False):
    r9 = [part("R9", (30, 35), (-0.5, 0, "GND"), (0.5, 0, "GNDA"), value="0R", lib="x:R_0402")] if tie else []
    return make(tmp_path, C4, SPLIT, [trace(SCK, 20), *r9, FAR, ("via", "GNDA", (57, 3))])


def test_two_grounds_that_nothing_joins_are_asked_about_and_the_answer_frees_the_fix(tmp_path):
    path = split(tmp_path)
    gap = lambda r: next(f for f in r["findings"] if f["key"] == SCK and f["check"] == "return_gap")  # noqa: E731
    assert gap(analyse(path)[1])["extra"]["fix_waits_for"]["kind"] == "grounds"
    o = ask(path)
    q, = [q for q in o.questions if q.kind == "grounds"]
    assert q.text == "Are GND and GNDA kept apart on purpose?" and q.waiting and "waits for this" in q.why
    assert {a.id: a.changes["fixes"] for a in q.answers} == {"apart": 1, "joined": 1}
    apart = gap(after(path, o.answer(q.id, "apart")))
    assert "fix_waits_for" not in apart["extra"] and "Add no via" in apart["fix"]
    joined = gap(after(path, o.answer(q.id, "joined")))
    assert "fix_waits_for" not in joined["extra"] and "stitching capacitor" in joined["fix"]
    assert not [q for q in ask(path, load_setup(path)).questions if q.kind == "grounds"]


def test_grounds_joined_by_a_part_need_no_question(tmp_path):
    assert not [q for q in ask(split(tmp_path, tie=True)).questions if q.kind == "grounds"]


def test_an_answer_about_two_grounds_says_nothing_about_a_third():
    s = Setup(asked={"a": {"kind": "grounds", "answer": "joined", "set": {"grounds": {"joined": True, "nets": ["GND", "GNDA"]}}}, "b": {"kind": "x", "answer": "y", "set": "junk"}})
    assert answered_facts(s) == {"joined": {frozenset({"GND", "GNDA"})}, "apart": set(), "loads": {}}


def test_what_a_connector_feeds_is_asked_and_kept(tmp_path):
    q1, q2 = part("Q1", (20, 20), (0, 0, "HB", "D"), (0, 1, "G1", "G"), (0, 2, "OUT_X", "S")), part("Q2", (20, 26), (0, 0, "OUT_X", "D"), (0, 1, "G2", "G"), (0, 2, "GND", "S"))
    j = part("J2", (30, 20), (0, 0, "OUT_X", "1"), (0, 2, "GND", "2"), lib="TerminalBlock:Screw_1x02")
    path = make(tmp_path, C4, SOLID, [q1, q2, j, cap("C1", (18, 16), "HB", "GND")])
    setup = Setup(roles={"OUT_X": "switch_node"})
    o = ask(path, setup)
    q, = [q for q in o.questions if q.kind == "load"]
    assert "J2" in q.text and q.text.endswith("feed?") and [a.id for a in q.answers] == ["motor", "speaker", "supply"]
    new = o.answer(q.id, "motor")
    assert answered_facts(new)["loads"] == {"J2": "motor"}
    r = after(path, new)
    assert not [f for f in r["findings"] if f["check"] == "connector" and f["list"] == "main"]


# ---- isolation ----------------------------------------------------------------------------------------------------------------


def test_only_an_answer_about_these_circuits_lifts_the_isolation(tmp_path):
    b = board_of(tmp_path, ISOLATED)
    c = Q._Collector(Q.Engine(b).run(Setup()), Setup())
    q = next(q for q in c.questions() if q.kind == "isolation")
    said = Q.answer(c.ctx, Setup(), q, "joined")
    save_setup(b.path, said)
    kept = load_setup(b.path)
    assert kept.asked == said.asked and Q.Engine(b).context(kept).isolation.status == "none"
    kept.asked[q.id]["set"]["isolation"]["returns"] = [["GND"], ["OTHER"]]
    assert Q.Engine(b).context(kept).isolation.status != "none"


def test_the_runner_agrees_with_the_analysis_on_slots_and_joints(tmp_path):
    path = split(tmp_path, tie=True)
    run = Q.Engine(load_board(path)).run(Setup())
    full = analyse(path)[1]["findings"]
    assert [(f.id, f.title, f.list, f.fix) for f in run.findings if f.check != "hot_loop"] == [
        (f["id"], f["title"], f["list"], run_fix(f, run)) for f in full if f["check"] != "hot_loop"]


def run_fix(f, run):
    """The analysis may add a sentence after the check's own text (no legal spot, possible isolation)."""
    mine = next(x.fix for x in run.findings if x.id == f["id"])
    return mine if f["fix"].startswith(mine) else f["fix"]
