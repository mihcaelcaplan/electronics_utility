"""The project's own gate must never pass copper it did not check: real kicad-cli runs, each on a
hole that once let bad copper through."""

from __future__ import annotations

import re

import pytest

from emc_advisor import drc, fab_rules as fr, project_rules as pr
from emc_advisor.fixes import NewTrack, ZoneEdit
from emc_advisor.moves import Move, SegEdit

from .test_fab_rules import B, board, cli, gnd, pour, seg, u, via, write  # noqa: F401  (write is a fixture)

QUIET = {"unconnected_items": "ignore", "track_dangling": "ignore", "via_dangling": "ignore"}
CLOSE = gnd(20, 14.2)  # its copper is 0.4 mm from the SIG track


def rule(clause: str, name: str = "keep SIG clear") -> str:
    return f'(rule "{name}" {clause})\n'


def one_mm(condition: str) -> str:
    return "(version 1)\n" + rule(f'(constraint clearance (min 1mm)) (condition "{condition}")')


# ---- every project rule is proven to be loaded ------------------------------------------------------


@cli
def test_a_rule_kicad_uses_rejects_the_via(write):
    r = drc.verify(write(dru=one_mm("A.NetName == 'SIG'")), [CLOSE])[CLOSE.key]
    assert not r["ok"] and r["project"] == "failed" and r["fab"] is None and [n["kind"] for n in r["notes"]].count("project_error") == 1


@cli
@pytest.mark.parametrize("dru, says", [
    (one_mm("A.NetNam == 'SIG'"), 'property KiCad does not know ("NetNam")'),
    (one_mm("A.NetName == 'SIG' || B.Nope == 3"), '"Nope"'),
    (one_mm("A.isOnNet('SIG')"), "cannot read the condition"),
    (one_mm("A.NetName = 'SIG'"), "cannot read the condition"),
    ("(version 1)\n" + rule('(layer "In7.Cu") (constraint clearance (min 1mm))'), '"In7.Cu"'),
    (one_mm("A.existsOnLayer('In7.Cu')"), '"In7.Cu"'),
    ("(version 1)\n" + rule("(constraint clearence (min 1mm))"), "then drops every custom rule"),
    ("(version 1)\n" + rule("(constraint clearance (min 1))"), "then drops every custom rule"),
])
def test_one_bad_rule_means_not_run_and_is_named(write, dru, says):
    good = rule('(constraint track_width (min 0.1mm))', "fine")
    with pytest.raises(drc.DrcUnavailable, match="could not run") as e:
        drc.verify(write(dru=dru + good), [CLOSE])
    assert says in str(e.value) and '"keep SIG clear"' in str(e.value) and "Nothing is marked as passed" in str(e.value)


@pytest.mark.parametrize("condition, says", [
    ("A.isOnNet('SIG')", '"isOnNet"'), ("A.NetName == 'SIG' && !B.isPlatted()", '"isPlatted"'), ("(A.Type == 'Via') || hasNetclass('x')", "without an item"),
    ("A.hasNetclass()", "takes 1 value in"), ("A.isPlated('x')", "takes no values"), ("A.fromTo('U1-1')", "takes 2 values")])
def test_functions_are_checked_without_asking_kicad(monkeypatch, condition, says):
    """KiCad 9.0.9 is reported to read an unknown function as false and keep the rule, which then never applies."""
    monkeypatch.setattr(pr, "_ask_kicad", lambda *_: "")  # a KiCad that has nothing to say
    why = pr.problem(one_mm(condition), board())
    assert says in why and "cannot read the condition" in why and '"keep SIG clear"' in why


def test_every_known_function_is_let_through(monkeypatch):
    monkeypatch.setattr(pr, "_ask_kicad", lambda *_: "")
    for name, n in pr._FUNCTIONS.items():
        args = ", ".join(["'F.Cu'", "'x (y), z'"][:n])
        assert pr.problem(one_mm(f"(A.{name}({args}) && ((A.Type == 'Via')))"), board()) == ""


@cli
def test_kicad_here_accepts_every_function_on_the_list():
    b = pr._Bench()
    for name, n in pr._FUNCTIONS.items():
        b.condition((name,), f"A.{name}({', '.join(["'F.Cu'", "'x'"][:n])})" + (" == 'x'" if name == "getfield" else ""))
    assert b.run("(version 1)\n") == {(name,) for name in pr._FUNCTIONS}


@cli
def test_good_rules_of_every_shape_are_accepted(write):
    dru = ("(version 1)\n# a comment (with a bracket\n" + rule('(constraint silk_clearance (min 0.15mm)) (condition "A.Type == \'Pad\'")', "a")
           + rule("(layer outer) (constraint clearance (min 0.16mm))", "b")
           + rule("(constraint disallow via) (condition \"A.hasNetclass('USB') || A.NetName == '/D*' && B.Pad_Type == 'SMD'\")", "c")
           + rule("(constraint skew (max 1mm)) (condition \"A.inDiffPair('*') && A.Hole_Size_X != A.Hole_Size_Y\")", "d")
           + rule("(constraint edge_clearance (min 0.3mm)) (condition \"A.Reference == 'J1' || A.intersectsCourtyard('J1')\")", "e")
           + "".join(rule(f"(constraint clearance (min 0.1mm)) (condition \"A.Net_Class == 'c{k}'\")", f"n{k}") for k in range(70)))
    assert pr.problem(dru, board()) == ""


@cli
def test_a_file_that_is_no_rules_file(write):
    for dru in ("\t(condition \"A.isPlated()\"))\n", '(version 1)\n(rule "x" (constraint clearance (min 1mm))', '(rule "x" (constraint clearance (min 1mm)))'):
        assert "drops every rule in it" in pr.problem(dru, board())
    assert pr.problem("(version 1)\n", board()) == ""
    assert drc._rules_of(write(dru="# only a comment\n")) == "(version 1)\n"  # as good as no file


def test_layer_names(write):
    text = board().replace('(6 "In2.Cu" signal)', '(6 "In2.Cu" signal "Power")')
    have = pr.board_layers(text)
    assert {"F.Cu", "In1.Cu", "Power", "Edge.Cuts"} <= have
    assert pr._names_a_layer("?.Cu", have) and pr._names_a_layer("In*.Cu", have) and not pr._names_a_layer("In3.Cu", have)


# ---- KiCad's cap, and what used to fill it --------------------------------------------------------------


def _pile(n: int, w: float) -> str:
    return "".join(seg(1000 + i, 2 + 0.15 * (i % 230), 18 + (i // 230) * 3, 2 + 0.15 * (i % 230), 19 + (i // 230) * 3, w=w) for i in range(n))


THIN = NewTrack(start=(10, 8), end=(12, 8), width=0.05, net="GND", layer="B.Cu")


@cli
def test_a_pile_of_old_violations_is_not_a_pass(write):
    p = write(_pile(460, 0.05), rules={"min_track_width": 0.2}, severities=QUIET)
    with pytest.raises(drc.DrcUnavailable, match="stops listing them.*track width"):
        drc.verify(p, [], [THIN])
    with pytest.raises(drc.DrcUnavailable):
        drc.verify(p, [gnd(20, 8)])  # even copper that is fine: nobody can tell
    assert len(drc.baseline(p)) >= drc.REPORT_CAP  # the board as it is can still be described


@cli
def test_many_legal_tracks_do_not_fill_the_cap(write):
    # the sentinel used to fire on every track of a net, and hide that net's own width violations
    r = drc.verify(write(_pile(460, 0.08), rules={"min_track_width": 0.07}, severities=QUIET), [], [THIN])[THIN.key]
    assert [e.split(":")[0] for e in r["errors"]] == ["track_width"]


@cli
def test_a_cut_list_of_warnings_is_said_but_does_not_block(write):
    p = write(_pile(460, 0.2), severities={**QUIET, "track_dangling": "warning"})
    r = drc.verify(p, [gnd(20, 8)])[gnd(20, 8).key]
    assert r["ok"] and any("there may be more" in w for w in r["warnings"]) and any(n["kind"] == "cut_note" for n in r["notes"])


@cli
def test_a_second_error_on_one_trace_is_seen(write):
    # by default KiCad stops at the first error of a trace
    old = seg(31, 5, 14.75, 35, 14.75)
    v = gnd(20, 14.45)  # 0.15 mm from SIG, which is already 0.05 mm from the old trace
    r = drc.verify(write(old, rules={"min_clearance": 0.2}, severities=QUIET), [v])[v.key]
    assert len(r["errors"]) == 1 and "actual 0.1500 mm" in r["errors"][0]


# ---- pours at the board edge ---------------------------------------------------------------------------------


def _reshaped(x0: float) -> ZoneEdit:
    ring = [(x0, 1), (39, 1), (39, 14.9), (x0, 14.9)]
    return ZoneEdit(u(5), "In1.Cu", "GND", ring, [], 500, 510, 0.3, ring)


@cli
@pytest.mark.parametrize("own, ok", [
    ({"rules": {"min_copper_edge_clearance": 0.5}}, False),
    ({"rules": {"min_copper_edge_clearance": 0.05}}, True),
    ({"rules": {"min_copper_edge_clearance": 0.05}, "dru": "(version 1)\n" + rule("(constraint edge_clearance (min 20mil))", "edge")}, False),
    ({"rules": {"min_copper_edge_clearance": 0.5}, "dru": "(version 1)\n" + rule("(constraint edge_clearance (min 0.05mm))", "edge")}, True),
    ({"rules": {"min_copper_edge_clearance": 0.5}, "severities": {"copper_edge_clearance": "ignore"}}, True),
    # a condition is not worked out for a pour: the limit counts, and the rule is named
    ({"dru": "(version 1)\n" + rule("(constraint edge_clearance (min 0.5mm)) (condition \"A.NetName == 'GND'\")", "edge")}, False),
])
def test_a_pour_at_the_edge_meets_the_projects_own_rule(write, own, ok):
    z = _reshaped(0.1)
    r = drc.verify(write(**own), [], [], [z])[z.key]
    assert r["ok"] is ok
    if not ok:
        assert "pour on In1.Cu" in r["errors"][0] and "actual 0.1000 mm" in r["errors"][0] and ("rule 'edge'" in r["errors"][0]) == ("dru" in own)


@cli
def test_a_pour_already_at_the_edge_is_not_held_against_a_cut_elsewhere(write):
    p = write(pour(40, 1, 0.1, 20, 5, 25, "B.Cu"), rules={"min_copper_edge_clearance": 0.5}, severities=QUIET)
    z = _reshaped(1)
    assert drc.verify(p, [], [], [z])[z.key]["ok"]


# ---- an old violation made worse -------------------------------------------------------------------------------


def _dragged(to: float) -> Move:
    return Move("m1", "track", "F.Cu", "GND", 0, 0, "", [], [], seg_edits=[SegEdit(u(30), (10, to), (20, to))])


@cli
@pytest.mark.parametrize("to, ok", [(15.25, False), (15.36, True), (15.6, True)])  # 0.05, 0.16 and 0.4 mm from SIG; it was 0.15
def test_a_move_that_makes_a_violation_worse_fails(write, to, ok):
    p = write(seg(30, 10, 15.35, 20, 15.35), rules={"min_clearance": 0.2}, severities=QUIET)
    r = drc.verify_moves(p, [_dragged(to)])["m1"]
    assert r["ok"] is ok, r


@cli
def test_with_a_build_the_same_holds_for_the_fabs_rules(write):
    # 0.07 mm: this project allows 0.01, JLCPCB asks for 0.09
    p = write(seg(30, 10, 15.27, 20, 15.27), severities=QUIET, dru="(version 1)\n" + rule("(constraint clearance (min 0.01mm))", "tight"))
    r = drc.verify_moves(p, [_dragged(15.25)], build=B)["m1"]
    assert (r["ok"], r["project"], r["fab"]) == (False, "passed", "failed") and {n["kind"] for n in r["notes"]} == {"fab_error"}
    assert drc.verify_moves(p, [_dragged(15.28)], build=B)["m1"]["ok"]


def test_worse_for_a_maximum_is_longer():
    v = lambda text: {"type": "t", "items": [{"uuid": "a"}], "description": text}  # noqa: E731
    long, longer = (v(f"Trace length out of range (rule 'x' max length 5.0000 mm; actual {n}.0000 mm)") for n in (6, 7))
    assert len(fr.new_items([longer], [long])) == 1 and fr.new_items([long], [longer]) == []


# ---- the baseline is remembered per build and per rules file -----------------------------------------------------


@cli
def test_the_baseline_follows_the_build_and_the_rules(write, monkeypatch):
    monkeypatch.setattr(drc, "_CACHE", {})
    p = write(via(21, 30, 8, 0.2, 0.1), severities=QUIET)
    runs, real = [], drc.run_drc
    monkeypatch.setattr(drc, "run_drc", lambda *a, **k: runs.append(1) or real(*a, **k))
    plain, with_fab = drc.baseline(p), drc.baseline(p, B)
    assert not any("fab" in i for i in plain) and {i["fab"]["limit"] for i in with_fab if "fab" in i} >= {"via_diameter", "drill"}
    assert drc.baseline(p) == plain and len(runs) == 1
    p.with_suffix(".kicad_pro").write_text(p.with_suffix(".kicad_pro").read_text().replace('"min_via_diameter": 0.0', '"min_via_diameter": 0.5'))
    assert any(i["type"] == "via_diameter" for i in drc.baseline(p)) and len(runs) == 2


@cli
def test_only_the_fabs_half_failing_still_tells_what_the_project_said(write, monkeypatch):
    p = write()
    monkeypatch.setattr(fr, "_run_cli", lambda pcb, timeout: (_ for _ in ()).throw(fr.FabCheckUnavailable("The fab check could not run: gone.")))
    v = gnd(20, 8)
    with pytest.raises(fr.FabCheckUnavailable) as e:
        drc.verify(p, [v], build=B)
    half = e.value.project_verdicts[v.key]
    assert half["project"] == "passed" and half["fab"] is None and re.search("could not run", str(e.value))
