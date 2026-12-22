"""The next question: the what-if runner, grouping, wording, the stop condition, answers and undo."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from emc_advisor import analysis
from emc_advisor import questions as Q
from emc_advisor.board import load_board
from emc_advisor.project import Setup, load_setup, save_setup, sidecar_path

from .test_core import BOARD
from .test_roles_inference import board_of, two

XTAL = "Net-(U1-XTALOUT)"


@pytest.fixture()
def path(tmp_path: Path) -> Path:
    p = tmp_path / "t.kicad_pcb"
    # with the slot at 4 mm instead of 2: a smaller one is a note, and a question is about the main list
    p.write_text(BOARD.replace("(xy 19 0.5) (xy 19 29.5)", "(xy 18 0.5) (xy 18 29.5)").replace("(xy 21 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 21 29.5)", "(xy 22 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 22 29.5)"))
    return p


@pytest.fixture()
def board(path, monkeypatch):
    """Its one doubtful net is a crystal's, which the pin names settle. These tests are about what happens with a question,
    not about which nets deserve one, so here it counts as open."""
    settled = Q.Facts.settled
    monkeypatch.setattr(Q.Facts, "settled", lambda self, net: net != XTAL and settled(self, net))
    return load_board(path)


def key(findings):
    get = lambda f, k: f[k] if isinstance(f, dict) else getattr(f, k)  # noqa: E731
    return [tuple(get(f, k) for k in ("id", "score", "folded", "title", "metric_value")) for f in findings]


def collector(b, setup=None):
    setup = setup or Setup()
    return Q._Collector(Q.Engine(b).run(setup), setup)


def amp(tmp_path, out="t:PinHeader_1x02"):
    """A class-D amplifier whose pins no rule knows, on a header."""
    return board_of(tmp_path, [
        ("U1", "AMP", [("VDD", "+5V"), ("GND", "GND"), ("OUTX1", "/SPA"), ("OUTX2", "/SPB"), ("SDA", "/SDA"), ("SCL", "/SCL")]),
        ("U2", "MCU", [("VDD", "+5V"), ("GND", "GND"), ("PB6", "/SCL"), ("PB7", "/SDA"), ("PA1", "/X1"), ("PA2", "/X2")]),
        ("J1", "OUT", [("1", "/SPA"), ("2", "/SPB")], out), two("C1", "+5V", "GND", "10u")])


ISOLATED = [
    ("U1", "MCU", [("VDD", "+3V3"), ("GND", "GND"), ("PA0", "/A"), ("PA1", "/B")]),
    ("U3", "AFE", [("VDD", "+5V_ISO"), ("GND", "GND_ISO"), ("IN", "/C"), ("OUT", "/D")]),
    ("U2", "PC817", [("ANODE", "/A"), ("CATHODE", "GND"), ("EMITTER", "GND_ISO"), ("COLLECTOR", "/C")])]


# ---- the runner ---------------------------------------------------------------------------------


def test_runner_agrees_with_the_analysis(path, board):
    for setup in (Setup(), Setup(roles={XTAL: "slow_digital"}), Setup(enclosure="metal"), Setup(roles={"GND": "power"})):
        _, full = analysis.analyse(path, copy.deepcopy(setup))
        run = Q.Engine(board).run(setup)
        assert key(run.findings) == key(full["findings"])
        assert run.coverage == {c["check"]: c["status"] for c in full["coverage"]["checks"]}


def test_reusing_an_earlier_run_changes_nothing_but_the_time(board):
    eng = Q.Engine(board)
    base = eng.run(Setup())
    for setup in (Setup(roles={XTAL: r}) for r in ("clock", "slow_digital", "fast_digital", "switch_node", "power", "ground")):
        fast, full = eng.run(setup, base), Q.Engine(board).run(setup)
        assert key(fast.findings) == key(full.findings) and fast.coverage == full.coverage


def test_reuse_is_exact_with_two_circuits_and_a_plane_change(tmp_path):
    """What a check had to leave out near an isolation gap is part of the answer too."""
    b = board_of(tmp_path, ISOLATED)
    eng = Q.Engine(b)
    base = eng.run(Setup())
    assert not base.failed
    for q in Q._Collector(base, Setup()).questions():
        for a in q.answers:
            setup = Q.patched(Setup(), a.patch, base.ctx)
            fast, full = eng.run(setup, base), Q.Engine(b).run(setup)
            assert key(fast.findings) == key(full.findings) and fast.coverage == full.coverage


def test_the_callers_setup_board_and_context_are_untouched(board):
    setup = Setup(roles={"/3v3": "power"}, waivers={"x": {"reason": "r"}})
    ctx = analysis.build_context(board, setup)[0]
    before = json.dumps(setup.to_dict(), sort_keys=True), {n: r.to_dict() for n, r in ctx.roles.items()}, set(vars(board)), type(ctx)
    r = Q.next_question(board, setup)
    for a in r.question.answers:
        Q.answer(ctx, setup, r.question, a.id)
    assert before == (json.dumps(setup.to_dict(), sort_keys=True), {n: r.to_dict() for n, r in ctx.roles.items()}, set(vars(board)), type(ctx))
    assert not hasattr(setup, "asked") or not setup.asked


def test_the_board_is_not_read_again_and_no_fix_is_planned(path, board, monkeypatch):
    def no(*a, **k):
        raise AssertionError("not during a what-if")

    monkeypatch.setattr(analysis, "load_board", no)
    monkeypatch.setattr(analysis, "plan_fixes", no)
    path.unlink()
    assert Q.next_question(board, Setup()).state == "question"


def test_no_time_falls_back_to_the_cheap_count(board):
    r = Q.next_question(board, Setup(), limit_s=0.0)
    assert r.untried and r.state == "question" and r.question.score is None
    assert r.question.cheap == max(q.cheap for q in r.ranked)
    assert "%" not in r.question.why and r.question.why


def test_a_search_that_is_no_longer_wanted_ends(board):
    base = Q.Engine(board).run(Setup())
    assert Q.next_question(board, Setup(), base=base, stop=lambda: True).untried


# ---- candidates and wording --------------------------------------------------------------------------


def test_one_chips_outputs_are_one_question(tmp_path):
    qs = collector(amp(tmp_path)).questions()
    out = [q for q in qs if "/SPA" in q.nets]
    assert len(out) == 1 and out[0].nets == ["/SPA", "/SPB"]
    q = out[0]
    assert "U1" in q.text and "J1" in q.text and any("U1.OUTX1" in e for e in q.evidence)
    assert {"switch_node", "ground"} <= {a.id for a in q.answers} and "ground" not in {a.id for a in q.answers if a.plausible}


def test_no_question_says_what_an_answer_would_do(board):
    r = Q.next_question(board, Setup())
    for q in r.ranked:
        d = q.to_dict()
        assert set(d) == {"id", "kind", "text", "why", "evidence", "answers", "nets", "refs", "safety"}
        assert all(set(a) == {"id", "label"} for a in d["answers"])
        assert [a["id"] for a in d["answers"]][-2:] == ["unsure", "later"]
        assert not any(w in json.dumps(d) for w in ("score", "likelihood"))


def test_answers_keep_one_order_whatever_the_guess(board):
    for q in collector(board).questions():
        if q.kind in ("roles", "ground"):
            ids = [a.id for a in q.answers]
            assert ids == sorted(ids, key=Q._ORDER.index)


def test_isolation_is_asked_without_a_harmless_default(tmp_path):
    b = board_of(tmp_path, ISOLATED)
    c = collector(b)
    assert c.ctx.isolation.status != "none"
    q = next(q for q in c.questions() if q.kind == "isolation")
    assert q.safety and q.answers[0].id == "isolated" and "treated as isolated" in " ".join(q.evidence)
    assert "not isolated" not in json.dumps(q.to_dict()).lower()
    # no answer lifts it here: a part made to separate circuits lies between them
    eng = Q.Engine(b)
    for a in ("isolated", "unsure", "joined"):
        iso = eng.context(Q.answer(c.ctx, Setup(), q, a)).isolation
        assert iso.status == c.ctx.isolation.status and bool(iso.overruled) == (a == "joined")


# ---- stopping --------------------------------------------------------------------------------------------


def confirmed(b) -> Setup:
    ctx, _, stack, _, connectors = analysis.build_context(b, Setup())
    return Setup(roles={n: r.role for n, r in ctx.roles.items()}, stackup={"source": "board"}, enclosure="none",
                 connectors={c["ref"]: c["kind"] for c in connectors})


def test_a_fully_confirmed_board_gets_no_question(board):
    r = Q.next_question(board, confirmed(board))
    assert r.state == "done" and r.question is None
    assert "top five" in r.message and "0 nets are still unconfirmed" in r.message


def test_it_stops_and_says_so_about_the_top_five_only(board):
    setup, eng = Setup(), Q.Engine(board)
    for _ in range(12):
        r = Q.next_question(eng, setup)
        if r.state != "question":
            break
        setup = Q.answer(r.base.ctx, setup, r.question, max(r.question.answers, key=lambda a: a.likelihood).id)
    assert r.state == "done" and "would change your top five" in r.message and "unconfirmed" in r.message


def test_later_and_not_sure(board):
    setup, eng = Setup(), Q.Engine(board)
    r = Q.next_question(eng, setup)
    q = r.question
    assert Q.answer(r.base.ctx, setup, q, "later").to_dict() == setup.to_dict()
    r2 = Q.next_question(eng, setup, later={q.id})
    assert r2.question is None or r2.question.id != q.id
    everything = {x.id for x in Q._Collector(r.base, setup).questions()}
    assert Q.next_question(eng, setup, later=everything).state == "waiting"
    unsure = Q.answer(r.base.ctx, setup, q, "unsure")
    assert unsure.roles == setup.roles  # nothing is confirmed
    assert q.id not in {x.id for x in Q._Collector(eng.run(unsure), unsure).questions()}


def test_not_sure_holds_until_the_net_changes(tmp_path):
    b = amp(tmp_path)
    c = collector(b)
    q = next(q for q in c.questions() if "/SPA" in q.nets)
    unsure = Q.answer(c.ctx, Setup(), q, "unsure")
    assert not any("/SPA" in x.nets for x in collector(b, unsure).questions())
    (tmp_path / "b").mkdir()
    changed = board_of(tmp_path / "b", [
        ("U1", "AMP", [("VDD", "+5V"), ("GND", "GND"), ("OUTX1", "/SPA"), ("OUTX2", "/SPB"), ("SDA", "/SDA"), ("SCL", "/SCL")]),
        ("J1", "OUT", [("1", "/SPA"), ("2", "/SPB"), ("3", "/SPA")], "t:PinHeader_1x03"), two("C1", "+5V", "GND", "10u")])
    assert any("/SPA" in x.nets for x in collector(changed, unsure).questions())


# ---- answers and undo ----------------------------------------------------------------------------------------


def test_an_answer_is_a_confirmed_role_and_overrides_the_rules(board):
    eng = Q.Engine(board)
    r = Q.next_question(eng, Setup())
    q = next(q for q in r.ranked if XTAL in q.nets)
    after = eng.run(Q.answer(r.base.ctx, Setup(), q, "slow_digital"))
    role = after.ctx.roles[XTAL]
    assert (role.role, role.confirmed, role.source, role.confidence) == ("slow_digital", True, "user", 1.0)
    e = Q.effect(r.base.findings, after.findings)
    assert e["gone"] + e["noted"] >= 1 and ("gone" in e["text"] or "moved to the notes" in e["text"])
    assert Q.effect(r.base.findings, r.base.findings)["text"] == "Nothing changed in the main list."
    with pytest.raises(ValueError):
        Q.answer(r.base.ctx, Setup(), q, "nonsense")


def test_undo_gives_back_the_same_file_and_ranking(path, board):
    eng = Q.Engine(board)
    save_setup(path, Setup(roles={"/3v3": "power"}, waivers={"a": {"reason": "b"}}, stackup={"source": "board"}))
    setup, file = load_setup(path), sidecar_path(path).read_bytes()
    base = eng.run(setup)
    for q in Q._Collector(base, setup).questions():
        for a in [*(a.id for a in q.answers), "unsure"]:
            back = Q.undo(Q.answer(base.ctx, setup, q, a), q.id)
            assert back == setup and vars(back) == vars(setup)
            save_setup(path, back)
            assert sidecar_path(path).read_bytes() == file
            assert key(eng.run(back).findings) == key(base.findings)


def test_undo_keeps_what_was_changed_by_hand_since(board):
    r = Q.next_question(board, Setup())
    q = next(q for q in r.ranked if XTAL in q.nets)
    new = Q.answer(r.base.ctx, Setup(), q, "slow_digital")
    new.roles[XTAL] = "rf"
    new.roles["/3v3"] = "power"
    assert Q.undo(new, q.id).roles == {XTAL: "rf", "/3v3": "power"}
    with pytest.raises(ValueError):
        Q.undo(Setup(), q.id)
