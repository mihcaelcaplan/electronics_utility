"""The few open questions: at most three, the loop among them, and answers that stick and change the main list."""

from __future__ import annotations

import json

import pytest

from emc_advisor import questions as Q
from emc_advisor.analysis import analyse
from emc_advisor.board import load_board
from emc_advisor.findings import Finding, rank
from emc_advisor.project import Setup, answered_facts, load_setup, refused_roles, save_setup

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


def test_two_grounds_that_nothing_joins_are_asked_about_and_only_keeping_them_apart_frees_the_fix(tmp_path):
    path = split(tmp_path)
    gap = lambda r: next(f for f in r["findings"] if f["key"] == SCK and f["check"] == "return_gap")  # noqa: E731
    assert gap(analyse(path)[1])["extra"]["fix_waits_for"]["kind"] == "grounds"
    o = ask(path)
    q, = [q for q in o.questions if q.kind == "grounds"]
    assert q.text == "Are GND and GNDA kept apart on purpose?" and q.waiting and "waits for this" in q.why
    assert {a.id: a.changes["fixes"] for a in q.answers} == {"apart": 1, "joined": 0}
    with pytest.raises(ValueError, match="join them in the schematic first"):  # the file shows no joint: a capacitor across would undo that
        o.answer(q.id, "joined")
    apart = gap(after(path, o.answer(q.id, "apart")))
    assert "fix_waits_for" not in apart["extra"] and "Add no via" in apart["fix"]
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


HINTED = [*ISOLATED[:2], ("U2", "XY12", [("P1", "/A"), ("P2", "GND"), ("P3", "GND_ISO"), ("P4", "/C")])]  # nobody knows what U2 is


def test_only_an_answer_about_these_circuits_lifts_the_isolation(tmp_path):
    b = board_of(tmp_path, HINTED)
    c = Q._Collector(Q.Engine(b).run(Setup()), Setup())
    q = next(q for q in c.questions() if q.kind == "isolation")
    said = Q.answer(c.ctx, Setup(), q, "joined")
    save_setup(b.path, said)
    kept = load_setup(b.path)
    assert kept.asked == said.asked and Q.Engine(b).context(kept).isolation.status == "none"
    kept.asked[q.id]["set"]["isolation"]["returns"] = [["GND"], ["OTHER"]]
    assert Q.Engine(b).context(kept).isolation.status != "none"


def test_joined_ends_the_question_but_unlocks_nothing_across_an_isolating_part(tmp_path):
    b = board_of(tmp_path, ISOLATED)
    eng = Q.Engine(b)
    c = Q._Collector(eng.run(Setup()), Setup())
    q = next(q for q in c.questions() if q.kind == "isolation")
    said = Q.answer(c.ctx, Setup(), q, "joined")
    run = eng.run(said)
    assert not run.ctx.barrier("GND").is_empty and run.ctx.isolation.crosses(["GND", "GND_ISO"])
    assert not any(run.ctx.isolation.crosses(g) for g in run.ctx.joined_grounds)  # no via or capacitor may join them either
    assert "U2" in run.ctx.isolation.overruled and "nothing across or near the gap" in run.ctx.isolation.overruled
    assert not [x for x in Q._Collector(run, said).questions() if x.kind == "isolation"]
    assert not [f for f in run.findings if f.check == "isolation"]


def test_nets_of_two_separated_circuits_are_never_one_question(tmp_path):
    parts = [*ISOLATED[:2], ("U2", "PC817", [("ANODE", "/A"), ("CATHODE", "GND"), ("EMITTER", "GND_ISO"), ("COLLECTOR", "/C"), ("NC1", "/SIG1"), ("NC2", "/SIG2")])]
    parts[0] = ("U1", "MCU", [*parts[0][2], ("PB1", "/SIG1")])
    parts[1] = ("U3", "AFE", [*parts[1][2], ("PB2", "/SIG2")])
    c = Q._Collector(Q.Engine(board_of(tmp_path, parts)).run(Setup()), Setup())
    assert c.ctx.isolation.crosses(["/SIG1", "/SIG2"])
    assert not any(c.ctx.isolation.crosses(ns) for _, _, ns in c.group({n: "finding" for n in ("/SIG1", "/SIG2", "/A", "/C", "/B", "/D")}))


def test_isolation_is_asked_for_one_pair_at_a_time(tmp_path):
    third = [("U4", "AFE", [("VDD", "+5V_X"), ("GND", "GND_X"), ("IN", "/E"), ("OUT", "/F")]),
             ("U5", "PC817", [("ANODE", "/B"), ("CATHODE", "GND"), ("EMITTER", "GND_X"), ("COLLECTOR", "/E")])]
    eng, setup, seen = Q.Engine(board_of(tmp_path, ISOLATED + third)), Setup(), []
    for _ in range(3):
        c = Q._Collector(eng.run(setup), setup)
        qs = [q for q in c.questions() if q.kind == "isolation"]
        assert len(qs) <= 1
        if qs:
            assert len(qs[0].answers[0].patch["isolation"]["returns"]) == 2
            seen.append(tuple(qs[0].nets))
            setup = Q.answer(c.ctx, setup, qs[0], "isolated")
    assert sorted(seen) == [("GND", "GND_ISO"), ("GND", "GND_X")]


def test_two_grounds_the_file_joins_nowhere_are_not_one_ground_whatever_the_answer(tmp_path):
    from .test_roles_inference import two
    parts = [("U1", "MCU", [("VDD", "+3V3"), ("GND", "GND"), ("PA0", "/X")]), ("U2", "PHY", [("VDD", "+3V3"), ("CGND", "CGND"), ("P1", "/X")])]
    for value, joined in (("10M", False), ("0R", True)):
        (tmp_path / value).mkdir()
        b = board_of(tmp_path / value, [*parts, two("R1", "GND", "CGND", value)])
        ctx = Q.Engine(b).context(Setup())
        q = Q.Question("grounds", "x", "?", [Q.Answer("joined", "", {"grounds": {"joined": True, "nets": ["CGND", "GND"]}}, 1.0)], [], nets=["CGND", "GND"])
        if joined:
            said = Q.answer(ctx, Setup(), q, "joined")
            assert Q.Engine(b).context(said).joined_grounds == {frozenset({"GND", "CGND"})}
        else:
            with pytest.raises(ValueError, match="joins CGND and GND nowhere"):
                Q.answer(ctx, Setup(), q, "joined")
            assert not Q.Engine(b).context(Q.patched(Setup(), q.answers[0].patch)).joined_grounds


def test_a_loop_question_displaces_no_finding_with_a_clear_fix_unless_the_loop_itself_is_bad():
    def f(key, check="edge_decap", **extra):
        return Finding(check=check, key=key, title=key, explanation="", metric_name="pin to decoupling cap", metric_value=9.0, metric_unit="mm", threshold=5.0, severity=0.5,
                       confidence=1.0, nets=[key], refs=[key], layers=["F.Cu"], extra=extra)

    def listed(n, held=False, **loop):
        caps = [f(f"decap:U{i}:1", **({"fix_waits_for": {"kind": "net", "nets": []}} if held else {})) for i in range(n)]
        fs = rank([*caps, f("Q1", "hot_loop", loop="question", length=40.0, **loop)])
        assert len(fs) == n + 1  # nothing is lost
        return next(x for x in fs if x.key == "Q1")

    assert listed(4, outside=20.0).list == "main" and listed(5, held=True, outside=20.0).list == "main"
    q = listed(5, outside=20.0)
    assert q.list == "notes" and "clear fix" in q.list_reason
    assert listed(5, outside=40.0).list == "main" and listed(5, outside=20.0, reported={"unit": "mm²", "value": 60.0}).list == "main"


# ---- what an answer may not do ------------------------------------------------------------------------------------------------------


def test_an_answer_the_pins_rule_out_is_refused_with_the_reason_and_the_question_stays(tmp_path):
    usb = ("J1", "USB_C_Receptacle", [("VBUS", "VBUS"), ("D+", "/UP"), ("D-", "/UN"), ("GND", "GND")])
    chips = [(f"U{i}", "MCU", [("VDD", "/RAIL"), ("GND", "GND"), ("DP", "/UP"), ("DM", "/UN")]) for i in (1, 2, 3)]
    b = board_of(tmp_path, [usb, *chips])
    ctx = Q.Engine(b).context(Setup())
    for net, role, word in (("/RAIL", "switch_node", "3 supply pins"), ("/UP", "analog", "USB connector J1"), ("GND", "power", "ground pins")):
        q = Q.Question("roles", "x", "?", [Q.Answer(role, role, {"roles": {net: role}}, 1.0)], [], nets=[net])
        with pytest.raises(ValueError, match=word):
            Q.answer(ctx, Setup(), q, role)
        # the same said on the roles screen changes nothing, and the reason stands beside the net
        hand = Q.Engine(b).context(Setup(roles={net: role}))
        assert hand.role(net) == ctx.role(net) != role and word in hand.roles[net].reason
    assert Q.Engine(b).context(Setup(roles={"/RAIL": "power"})).refused_roles == {}


def test_a_card_socket_is_not_asked_about_and_a_usb_socket_gets_fitting_answers(tmp_path):
    card = ("J1", "104031-0811", [("DAT0", "/D0"), ("CMD", "/CMD"), ("CLK", "/CLK"), ("VDD", "+3V3"), ("VSS", "GND")], "Connector_Card:microSD_HC")
    usb = ("J2", "USB_C_Receptacle", [("VBUS", "VBUS"), ("D+", "/UP"), ("D-", "/UN"), ("GND", "GND")], "Connector_USB:USB_C")
    head = ("J3", "Conn", [("1", "/D0"), ("2", "GND")], "Connector_PinHeader_2.54mm:PinHeader_1x02")
    c = Q._Collector(Q.Engine(board_of(tmp_path, [card, usb, head])).run(Setup()), Setup())
    asked = {q.refs[0]: [a.id for a in q.answers] for q in c.connector_questions()}
    assert asked == {"J2": ["cable", "none"], "J3": ["cable", "board_to_board", "none"]}
    assert "programming" in next(a.label for q in c.connector_questions() for a in q.answers if a.id == "none")


def test_the_isolation_finding_comes_first_in_the_main_list_only_when_the_gap_is_small():
    def iso(worth):
        return Finding(check="isolation", key="#barrier:U2", title="t", explanation="", metric_name="gap", metric_value=0.2, metric_unit="mm", threshold=None, severity=0.1,
                       confidence=0.5, nets=["GND"], refs=["U2"], layers=["F.Cu"], extra={"barrier": {"worth": worth, "sure": True}})

    cap_ = Finding(check="edge_decap", key="decap:U1:1", title="d", explanation="", metric_name="pin to decoupling cap", metric_value=9.0, metric_unit="mm", threshold=5.0,
                   severity=1.0, confidence=1.0, nets=["+3V3"], refs=["U1"], layers=["F.Cu"])
    assert [f.check for f in rank([cap_, iso(True)]) if f.list == "main"] == ["isolation", "edge_decap"]
    assert [f.check for f in rank([cap_, iso(False)]) if f.list == "main"] == ["edge_decap"]


def test_a_transistor_on_a_coil_is_no_signal(tmp_path):
    for i, (coil, rf_ok) in enumerate((("T1", False), ("L1", True))):
        (tmp_path / coil).mkdir()
        b = board_of(tmp_path / coil, [("Q1", "FET", [("G", "/G"), ("D", "/PL"), ("S", "GND")]), (coil, "COIL", [("1", "/PL"), ("2", "+12V")]),
                                       ("U1", "MCU", [("VDD", "+3V3"), ("GND", "GND"), ("PA0", "/G")])])
        assert set(refused_roles(b, {"/PL": "clock"})) == {"/PL"} and not refused_roles(b, {"/PL": "switch_node"}) and not refused_roles(b, {"/G": "clock"})
        assert bool(refused_roles(b, {"/PL": "rf"})) != rf_ok


def test_a_line_that_nothing_can_drive_does_not_switch_and_an_audio_jack_carries_audio(tmp_path):
    b = board_of(tmp_path, [("J1", "AudioJack3", [("T", "/IN"), ("S", "GND")], "Connector_Audio:Jack_3.5mm"), ("R1", "10k", [("1", "/IN"), ("2", "/AMP")], "x:R_0402"),
                            ("U1", "AMP", [("VDD", "+5V"), ("GND", "GND"), ("IN", "/AMP")])])
    no = lambda net, role: refused_roles(b, {net: role}).get(net, "")  # noqa: E731
    assert "audio jack J1" in no("/IN", "clock") and "can switch it" in no("/IN", "switch_node") and not no("/IN", "analog")
    assert not no("/AMP", "switch_node") and not no("/AMP", "clock")


def test_every_role_is_offered_and_pins_that_settle_a_net_are_not_asked_about(tmp_path):
    b = board_of(tmp_path, [("U1", "MCU", [("VDD", "+3V3"), ("GND", "GND"), ("PA0", "/X"), ("SCK", "/SPI_SCK")]),
                            ("U2", "DAC", [("VDD", "+3V3"), ("GND", "GND"), ("P1", "/X"), ("SCK", "/SPI_SCK")])])
    c = Q._Collector(Q.Engine(b).run(Setup()), Setup())
    q = c.role_question("roles", "x", ["/X"])
    assert [a.id for a in q.answers] == [r for r in Q._ORDER if r != "fast_bus"]
    assert 0 < q.to_try <= Q.MAX_ANSWERS and not next(a for a in q.answers if a.id == "rf").plausible
    assert c.facts.settled("/SPI_SCK") and c.facts.settled("+3V3") and not c.facts.settled("/X")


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


def test_nobody_is_asked_to_confirm_what_would_then_be_turned_down(tmp_path):
    from emc_advisor.analysis import build_context

    b = board_of(tmp_path, [("J1", "AudioJack3", [("T", "/A"), ("SN", "/JACK_DETECT"), ("S", "GND")], "Connector_Audio:Jack_3.5mm"),
                            ("U1", "MCU", [("VDD", "+3V3"), ("GND", "GND"), ("IO4", "/JACK_DETECT"), ("IO5", "/X")]), ("U2", "MCU", [("VDD", "+3V3"), ("GND", "GND"), ("IO5", "/X")])])
    ctx = build_context(b, Setup())[0]
    r = ctx.roles["/JACK_DETECT"]
    assert r.role == "analog" and "audio jack J1" in r.reason and not r.confirmed and ctx.roles["/X"].role == "fast_digital"
    said = build_context(b, Setup(roles={"/JACK_DETECT": "analog"}))[0]
    assert said.roles["/JACK_DETECT"].confirmed and not said.refused_roles
