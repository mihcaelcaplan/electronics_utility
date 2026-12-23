"""The project's own gate must never pass copper it did not check: real kicad-cli runs, each on a
hole that once let bad copper through."""

from __future__ import annotations

import re

import pytest

from emc_advisor import drc, fab_rules as fr, project_rules as pr
from emc_advisor.fixes import NewTrack, ZoneEdit
from emc_advisor.moves import Move, SegEdit

from .test_fab_rules import B, board, cli, fresh, gnd, pour, seg, u, via, write  # noqa: F401  (write is a fixture)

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
    ("A.hasNetclass()", "takes 1 value in"), ("A.isPlated('x')", "takes no values"), ("A.fromTo('U1-1')", "takes 2 values"),
    ("A.existsOnLayr(('F.Cu'))", '"existsOnLayr"'), ("A.hasNetclass(A.getFild('x'))", "as plain text"), ("A . isPlatd ( )", '"isPlatd"'), ("A.NetName.isPlated()", ""),
    ("NetName == 'SIG'", "A.NetName"), ("C.NetName == 'SIG'", '"C."'), ("a.NetName == 'SIG'", '"a."'), ("L.Name == 'x'", '"L."'), ("A.NetName.Nope == 'x'", ""),
    ("L == 'F.Cuu'", '"F.Cuu"'), ("'In7.Cu' == A.Layer", '"In7.Cu"'), ("A.existsOnLayer(('In7.Cu'))", "as plain text"), ("A.Width > 5foo", "cannot be read"),
    ("A.NetName == 'SIG' and B.NetName == 'x'", '"and"'), ("A.NetName == 'SIG", "cannot be read"), ("", "empty")])
def test_functions_are_checked_without_asking_kicad(monkeypatch, condition, says):
    """KiCad 9.0.9 is reported to read an unknown function as false and keep the rule, which then never applies."""
    monkeypatch.setattr(pr, "_ask_kicad", lambda *_: "")  # a KiCad that has nothing to say
    why = pr.problem(one_mm(condition), board())
    assert says in why and "cannot read the condition" in why and '"keep SIG clear"' in why


def test_every_known_function_is_let_through(monkeypatch):
    monkeypatch.setattr(pr, "_ask_kicad", lambda *_: "")
    monkeypatch.setattr(pr, "_version_here", lambda: (9, 0, 9))
    for name, (n, _) in pr._FUNCTIONS.items():
        args = ", ".join(["'F.Cu'", "'x (y), z'"][:n])
        assert pr.problem(one_mm(f"(A.{name}({args}) && ((A.Type == 'Via')))"), board()) == ""


def test_a_newer_function_needs_a_kicad_that_has_it(monkeypatch):
    monkeypatch.setattr(pr, "_ask_kicad", lambda *_: "")
    for here, ok in (((9, 0, 1), False), ((9, 0, 9), True), ((9, 1), True), ((), False)):
        monkeypatch.setattr(pr, "_version_here", lambda: here)
        assert (pr.problem(one_mm("A.hasExactNetclass('x')"), board()) == "") is ok


@pytest.mark.parametrize("clause, says", [
    ('(constraint assertion "!A.isPlatd()")', '"isPlatd"'), ("(condition \"A.NetName == 'SIG'\")", "no constraint")])
def test_a_rule_that_asks_for_nothing_is_no_rule(monkeypatch, clause, says):
    monkeypatch.setattr(pr, "_ask_kicad", lambda *_: "")
    assert says in pr.problem("(version 1)\n" + rule(clause), board())


@cli
@pytest.mark.parametrize("clause", ["(constraint clearance (opt 0.05mm))", "(constraint clearance (max 1mm))", "(severity ignore) (constraint clearance)",
                                    "(severity warning) (constraint clearance)", "(severity ignore) (constraint hole_size) (constraint clearance) (condition \"A.Type == 'Via'\")"])
def test_a_rule_without_a_min_neither_stops_the_check_nor_loosens_it(write, clause):
    """KiCad keeps the value that held before such a rule and takes over its severity: with "ignore" the check is off
    (esp-iradio, antmicro-poe-usbc-pd). Our own copper keeps the normal limit of 0.2 mm all the same."""
    p, near = write(dru="(version 1)\n" + rule(clause)), gnd(20, 14.45)  # 0.15 mm from the SIG track
    r = drc.verify(p, [CLOSE])[CLOSE.key]
    assert r["ok"] and r["project"] == "passed"
    r = drc.verify(p, [near])[near.key]
    assert not r["ok"] and "clearance 0.2000 mm; actual 0.1500 mm" in r["errors"][0]


@cli
def test_a_rule_with_a_min_beside_one_without_still_counts(write):
    dru = one_mm("A.NetName == 'SIG'") + rule("(severity ignore) (constraint courtyard_clearance)", "sockets") + rule("(severity ignore) (constraint clearance)", "off")
    assert not drc.verify(write(dru=dru), [CLOSE])[CLOSE.key]["ok"]


@cli
def test_a_rule_without_a_min_can_make_a_warning_an_error(write):
    old, new = gnd(20, 8), gnd(20.52, 8)  # holes 0.22 mm apart
    for dru, ok in ((None, True), ("(version 1)\n" + rule("(severity error) (constraint hole_to_hole)"), False)):
        p = write(via(30, *old.at), rules={"min_hole_to_hole": 0.25}, dru=dru, severities={"hole_to_hole": "warning"})
        r = drc.verify(p, [new])[new.key]
        assert r["ok"] is ok and any("hole_to_hole" in m for m in r["warnings" if ok else "errors"])


def test_only_what_can_loosen_is_left_out():
    keep = rule("(constraint track_width (max 2mm))", "max") + rule("(constraint clearance (min 0.3mm))", "min") + rule("(severity ignore) (constraint skew (max 1mm))", "skew")
    dru = "(version 1)\n" + keep
    assert pr.strict(dru) == (dru, set())
    text, errors = pr.strict(dru + rule('(severity error) (constraint silk_clearance) (constraint hole_size (min 0.3mm)) (condition "A.NetName == \'(constraint x)\'")', "both"))
    assert "silk_clearance" not in text and "hole_size (min 0.3mm)" in text and "'(constraint x)'" in text and len(pr.parse_rules(text)) == 4
    assert errors == {"silk_overlap", "silk_over_copper", "silk_edge_clearance"}
    assert len(pr.parse_rules(pr.strict(dru + rule("(severity ignore) (constraint track_width (max 2mm))", "off"))[0])) == 3


@cli
def test_a_property_in_an_assertion_is_asked_about_too():
    assert '"Widht"' in pr.problem("(version 1)\n" + rule('(constraint assertion "A.Widht > 0.1mm")'), board())
    assert pr.problem("(version 1)\n" + rule('(constraint assertion "A.Width > 0.1mm")'), board()) == ""


# for every function a condition that holds for something on ``ZOO``. hasExactNetclass compares the whole name of the
# effective class, which lists every class it is made of
TRUE_FOR = {
    "isPlated": "A.isPlated()", "isMicroVia": "A.isMicroVia()", "isBlindBuriedVia": "A.isBlindBuriedVia()", "existsOnLayer": "A.existsOnLayer('B.Cu')",
    "insideCourtyard": "A.insideCourtyard('U1')", "insideFrontCourtyard": "A.insideFrontCourtyard('U1')", "insideBackCourtyard": "A.insideBackCourtyard('U2')",
    "intersectsCourtyard": "A.intersectsCourtyard('U1')", "intersectsFrontCourtyard": "A.intersectsFrontCourtyard('U1')", "intersectsBackCourtyard": "A.intersectsBackCourtyard('U2')",
    "insideArea": "A.insideArea('area')", "intersectsArea": "A.intersectsArea('area')", "enclosedByArea": "A.enclosedByArea('area')",
    "memberOf": "A.memberOf('grp')", "memberOfGroup": "A.memberOfGroup('grp')", "memberOfFootprint": "A.memberOfFootprint('U1')", "memberOfSheet": "A.memberOfSheet('/a/')",
    "memberOfSheetOrChildren": "A.memberOfSheetOrChildren('/a/')", "inDiffPair": "A.inDiffPair('/d')", "getField": "A.getField('Mark') == 'yes'", "hasNetclass": "A.hasNetclass('fast')",
    "hasExactNetclass": "A.hasExactNetclass('fast,Default')", "hasComponentClass": "A.hasComponentClass('cc')"}


def _zoo() -> str:
    n = iter(range(900, 999))
    i = lambda: f'(uuid "{u(next(n))}")'  # noqa: E731
    box = lambda x, s: f'(fp_rect (start -{x} -{x}) (end {x} {x}) (stroke (width 0.05) (type solid)) (fill no) (layer "{s}.CrtYd") {i()})'  # noqa: E731
    part = lambda ref, x, side: (f'(footprint "l:p" (layer "{side}.Cu") {i()} (at {x} 10) (property "Reference" "{ref}" (at 0 0) (layer "{side}.SilkS") {i()})'  # noqa: E731
                                 f' (property "Value" "v" (at 0 0) (layer "{side}.Fab") {i()}) (property "Mark" "yes" (at 0 0) (layer "{side}.Fab") {i()}) (component_classes (class "cc"))'
                                 f' (path "/{u(1)}/{u(2)}") (sheetname "/a/") (sheetfile "a.kicad_sch") {box(3, side)}'
                                 f' (pad "1" thru_hole circle (at 0 0) (size 1.5 1.5) (drill 0.8) (layers "*.Cu") {i()}))')
    grouped = u(890)
    return ('(kicad_pcb (version 20241229) (generator "x") (general (thickness 1.6)) (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)'
            ' (5 "F.SilkS" user) (7 "B.SilkS" user) (25 "Edge.Cuts" user) (31 "F.CrtYd" user) (29 "B.CrtYd" user) (35 "F.Fab" user) (33 "B.Fab" user))\n(setup (pad_to_mask_clearance 0))'
            ' (net 0 "") (net 1 "/d_P") (net 2 "/d_N")\n' + part("U1", 10, "F") + part("U2", 30, "B")
            + f'(segment (start 9 12) (end 11 12) (width 0.2) (layer "F.Cu") (net 1) {i()}) (segment (start 29 12) (end 31 12) (width 0.2) (layer "B.Cu") (net 2) {i()})'
            f'(segment (start 50 10) (end 52 10) (width 0.2) (layer "F.Cu") (net 1) (uuid "{grouped}"))'
            f'(via micro (at 60 10) (size 0.3) (drill 0.1) (layers "F.Cu" "In1.Cu") (net 1) {i()}) (via blind (at 63 10) (size 0.5) (drill 0.2) (layers "F.Cu" "In2.Cu") (net 1) {i()})'
            f'(zone (net 0) (net_name "") (layer "F.Cu") {i()} (name "area") (hatch edge 0.5) (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))'
            f' (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 48 8) (xy 54 8) (xy 54 12) (xy 48 12)))) (group "grp" {i()} (members "{grouped}")))')


@cli
def test_every_function_on_the_list_works_in_the_kicad_here(tmp_path):
    """Each has to be true for something and so break a rule: a name KiCad reads as "false", or drops, would not."""
    import json

    left = {"fromto", "iscoupleddiffpair"}  # these need a routed connection and a coupled pair; not shown here
    assert {n.lower() for n in TRUE_FOR} | left == set(pr._FUNCTIONS)
    here = pr._version_here()
    known = {n: c for n, c in TRUE_FOR.items() if pr._FUNCTIONS[n.lower()][1] <= here}
    p = tmp_path / "zoo.kicad_pcb"
    p.write_text(_zoo())
    p.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {"rules": {}}}, "meta": {"version": 3}, "net_settings": {
        "classes": [{"name": n, "clearance": 0.1, "track_width": 0.2, "via_diameter": 0.5, "via_drill": 0.2, "priority": k} for k, n in enumerate(("fast", "Default"))],
        "netclass_patterns": [{"netclass": "fast", "pattern": "/d_P"}], "meta": {"version": 4}}}))
    silent = []
    for name, c in {**known, "none": "A.notThere('x')"}.items():  # one file each: with several broken, KiCad reports one rule only
        p.with_suffix(".kicad_dru").write_text(f'(version 1)\n(rule "fn" (constraint disallow track via micro_via buried_via pad zone graphic text footprint) (condition "{c}"))\n')
        if not any("rule 'fn'" in v["description"] for v in drc.run_drc(p)["violations"]):
            silent.append(name)
    assert silent == ["none"]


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


def _full_list(monkeypatch, kind: str, n: int, severity: str):
    """KiCad's report with ``n`` violations of one kind, and the sentinel that proves the rules were read."""
    def run(pcb, *_, **__):
        sentinel = re.findall(r'\(uuid "([^"]+)"\)\)\s*\)\s*$', pcb.read_text())[-1]
        return {"violations": [{"type": "track_width", "severity": "error", "description": "", "items": [{"uuid": sentinel}]}]
                + [{"type": kind, "severity": severity, "description": kind, "items": [{"uuid": str(k)}]} for k in range(n)], "unconnected_items": []}
    monkeypatch.setattr(drc, "run_drc", run)
    monkeypatch.setattr(pr, "problem", lambda *_: "")


@pytest.mark.parametrize("kind", sorted(set(fr._ALL_TYPES) - drc.NOT_OURS))
def test_a_full_list_of_any_kind_is_seen_by_the_projects_check(write, monkeypatch, kind):
    p, full = write(), drc.REPORT_CAPS.get(kind, drc.REPORT_CAP)
    _full_list(monkeypatch, kind, full, "error")
    with pytest.raises(drc.DrcUnavailable, match="stops listing them"):
        drc._run_project(p, p.read_text(), allow_cut=False)
    _full_list(monkeypatch, kind, full - 2, "error")
    assert drc._run_project(p, p.read_text(), allow_cut=False)["cut"] == []


@pytest.mark.parametrize("severity, project, blocks", [
    ("(severity warning)", "error", True), ("( severity  warning )", "error", True), ("(severity warning)", None, True),  # None: the project does not say
    ("(severity error)", "warning", True), ("(severity warning)", "warning", False), ("", "warning", False)])
def test_a_list_full_of_warnings_can_hide_an_error_of_the_same_kind(write, monkeypatch, severity, project, blocks):
    p = write(dru="(version 1)\n" + rule(f"{severity} (constraint hole_to_hole (min 1mm)) (condition \"A.NetName == 'SIG'\")"),
              severities={"hole_to_hole": project} if project else {})
    _full_list(monkeypatch, "hole_to_hole", drc.REPORT_CAP, "warning")
    if blocks:
        with pytest.raises(drc.DrcUnavailable, match="stops listing them.*hole to hole"):
            drc._run_project(p, p.read_text(), allow_cut=False)
    else:
        assert drc._run_project(p, p.read_text(), allow_cut=False)["cut_warnings"] == ["hole_to_hole"]


@pytest.mark.parametrize("constraint, kind", [(c, t) for c, (_, types, _) in fr.CONSTRAINTS.items() for t in types])
def test_a_full_list_of_any_kind_is_seen_by_the_fab_check(monkeypatch, constraint, kind):
    b = fr.get_build(B)
    x = next(x for x in b.of("hard") if x.constraint == constraint)
    full = [{"type": kind, "severity": "error", "description": "", "items": []}] * drc.REPORT_CAPS.get(kind, drc.REPORT_CAP)
    monkeypatch.setattr(fr, "_run_cli", lambda *_, **__: full)
    assert fr._pass(board(), b, [x], ({}, {}), 60)[1] == {constraint}
    monkeypatch.setattr(fr, "_run_cli", lambda *_, **__: full[:-2])
    with pytest.raises(fr.FabCheckUnavailable, match="did not apply"):  # not full, so the missing test copper is noticed
        fr._pass(board(), b, [x], ({}, {}), 60)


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
    # without a value of its own a rule changes nothing here, but it can make the limit an error
    ({"rules": {"min_copper_edge_clearance": 0.5}, "dru": "(version 1)\n" + rule("(severity ignore) (constraint edge_clearance)", "sockets")}, False),
    # a condition is not worked out for a pour: the limit counts, and the rule is named
    ({"dru": "(version 1)\n" + rule("(constraint edge_clearance (min 0.5mm)) (condition \"A.NetName == 'GND'\")", "edge")}, False),
])
def test_a_pour_at_the_edge_meets_the_projects_own_rule(write, own, ok):
    z = _reshaped(0.1)
    r = drc.verify(write(**own), [], [], [z])[z.key]
    assert r["ok"] is ok
    if not ok:
        assert "pour on In1.Cu" in r["errors"][0] and "actual 0.1000 mm" in r["errors"][0] and ("rule 'edge'" in r["errors"][0]) == ('"edge"' in own.get("dru", ""))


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


# ---- how long a list this KiCad gives -------------------------------------------------------------------


@pytest.mark.parametrize("version, lists, other, clearance", [
    ("9.0.1", None, 199, 499),  # known: not asked
    ("9.0.9", {"track_width": 199, "clearance": 511}, 199, 499),
    ("9.0.9", {"track_width": 600, "clearance": 600}, 199, 499),  # it lists more: other kinds may still stop where 9.0.1 does
    ("9.0.9", {"track_width": 120, "clearance": 199}, 108, 179)])
def test_another_kicad_is_asked_where_it_stops_listing(monkeypatch, version, lists, other, clearance):
    monkeypatch.setattr(drc, "kicad_cli", lambda: __file__)
    monkeypatch.setattr(drc, "_version", lambda *_: version)
    monkeypatch.setattr(drc, "_longest_lists", lambda *_: lists)
    assert (drc.report_cap("hole_to_hole"), drc.report_cap("clearance")) == (other, clearance)


@cli
def test_the_kicad_here_stops_where_we_think_it_does():
    import os

    k = drc.kicad_cli()
    got = drc._longest_lists(k, os.path.getmtime(k))
    assert drc.REPORT_CAP <= got["track_width"] < 600 and drc.REPORT_CAPS["clearance"] <= got["clearance"] < 600


def test_a_fab_error_that_names_nothing_new_is_still_held_against_someone(monkeypatch):
    v = gnd(20, 8)
    item = {"type": "fab_x", "severity": "error", "description": "too thin, here 0.100 mm", "fab": {"kind": "hard", "actual": 0.1},
            "items": [{"uuid": "old-pad", "description": "Pad 1 [GND]", "pos": {"x": 20, "y": 9}}]}
    monkeypatch.setattr(drc, "baseline", lambda *_: [])
    r = drc._judge({"violations": [item], "unconnected_items": []}, None, [v], [], [], [], {}, B)[v.key]
    assert not r["ok"] and r["fab"] == "failed"


EDGE_FX = "(effects (font (size 2 2) (thickness 0.3)))"


@cli
@pytest.mark.parametrize("note", [
    f'(gr_text "V-CUT" (at 1.2 8) (layer "Edge.Cuts") (uuid "{u(90)}") {EDGE_FX})',
    f'(gr_text_box "V-CUT" (start 0.5 6) (end 5 9) (layer "Edge.Cuts") (uuid "{u(90)}") {EDGE_FX} (border yes) (stroke (width 0.1) (type solid)))',
    f'(footprint "t:n" (layer "F.Cu") (uuid "{u(91)}") (at 1.2 8) (fp_text user "V-CUT" (at 0 0) (layer "Edge.Cuts") (uuid "{u(90)}") {EDGE_FX}))'])
def test_a_text_on_the_outlines_layer_is_a_note(write, note):
    """cm5-minima, robomotor-gim6010-v2: a text there once stopped every check of a pour. KiCad warns about it and measures nothing to it."""
    p, v = write(note + "\n", rules={"min_copper_edge_clearance": 0.5}, severities=QUIET), gnd(3, 8)
    seen = [x["type"] for x in drc.run_drc(p)["violations"]]
    assert "text_on_edge_cuts" in seen and "invalid_outline" not in seen
    assert drc.verify(p, [v], [], [_reshaped(1.05)])[v.key]["ok"]
    z = _reshaped(0.1)
    assert not drc.verify(p, [], [], [z])[z.key]["ok"]  # the outline itself still counts


def test_an_outline_that_cannot_be_read_still_stops_the_check():
    from emc_advisor.sexpr import parse

    with pytest.raises(fr.FabCheckUnavailable, match="outline could not be read"):
        fr._edge_shapes(parse(board('  (gr_spiral (start 1 1) (end 2 2) (layer "Edge.Cuts"))\n')))
    assert len(fr._edge_shapes(parse(board('  (gr_text "x" (at 1 1) (layer "Edge.Cuts"))\n')))) == 1


@cli
def test_a_light_run_leaves_out_only_creepage(write):
    from emc_advisor import kicad_run

    p = write(dru="(version 1)\n" + rule('(constraint creepage (min 2mm)) (constraint clearance (min 0.3mm)) (condition "A.NetName == \'SIG\'")', "hv"))
    assert drc.slow_rules(p) and not drc.slow_rules(write(dru=one_mm("A.NetName == 'SIG'")).with_name("none.kicad_pcb"))
    p = write(dru="(version 1)\n" + rule('(constraint creepage (min 2mm)) (constraint clearance (min 0.3mm)) (condition "A.NetName == \'SIG\'")', "hv"))
    near = gnd(20, 14.35)  # 0.25 mm
    with (job := kicad_run.Run()):
        for light, via_, kinds in ((True, CLOSE, set()), (True, near, {"clearance"}), (False, CLOSE, {"creepage"})):
            job.light = light
            assert {e.split(":")[0] for e in drc.verify(p, [via_])[via_.key]["errors"]} == kinds
    assert pr.without_creepage(one_mm("A.NetName == 'SIG'")) == one_mm("A.NetName == 'SIG'")


# ---- creepage: KiCad lists one path per two nets and layer ---------------------------------------------------


def _creep(mm: float = 2, more: str = "") -> str:
    return "(version 1)\n" + rule(f"(constraint creepage (min {mm}mm)) (condition \"A.NetName == 'SIG'\")", "hv") + more


@cli
def test_a_longer_path_that_breaks_the_rule_is_not_passed(write, fresh):
    """Seen on resonant-llc-60v-12v: the board had 0.600 mm where 3 mm were asked for, and vias at 0.600 and 0.701 mm passed."""
    p = write(via(20, 20, 14.2), dru=_creep())  # its 0.4 mm to SIG are the only path KiCad lists
    near, nearer, far = gnd(30, 14.0), gnd(10, 14.1), gnd(33, 12.55)  # 0.6, 0.5 and 2.05 mm
    r = drc.verify(p, [near, nearer, far])
    assert [r[v.key]["ok"] for v in (near, nearer, far)] == [False, False, True]
    said, = r[near.key]["errors"]
    assert "lists only the shortest" in said and "creepage 2.0000 mm" in said and "actual 0.6000 mm in a straight line, to SIG" in said
    assert r[near.key]["project"] == "failed" and "project_error" in {n["kind"] for n in r[near.key]["notes"]}
    strip, why, net = r[near.key]["avoid"]
    from emc_advisor.fixes import Rejected
    rejected = Rejected([], [r[near.key]["avoid"]])
    assert gnd(25, 14).key in rejected and far.key not in rejected and gnd(25, 14).key.replace("GND", "SIG") not in rejected and "2 mm to SIG" in why and net == "GND"


@cli
def test_two_new_vias_that_break_it_are_both_told(write, fresh):
    p, a, b = write(dru=_creep()), gnd(20, 14.2), gnd(30, 14.0)
    r = drc.verify(p, [a, b])
    assert not r[a.key]["ok"] and not r[b.key]["ok"]
    assert drc.verify(p, [gnd(33, 12.55)])[gnd(33, 12.55).key]["ok"]


@cli
def test_only_the_layer_with_the_short_path_counts(write, fresh):
    """On another layer KiCad would list a path of its own."""
    p = write(seg(20, 20, 14.3, 21, 14.3) + seg(21, 5, 20, 35, 20, net=2, layer="B.Cu"), dru=_creep(), severities=QUIET)
    v = gnd(20, 12)  # 2.6 mm from SIG on F.Cu, 7.6 mm on B.Cu
    assert drc.verify(p, [v])[v.key]["ok"]


@cli
@pytest.mark.parametrize("where", ["B.Cu, In1.Cu and F.Cu", "B.Cu, In1.Cu and 2 more", "B.Cu, In1.Cu and connected layers", "B.Cu and F.Cu"])
def test_an_item_on_several_layers_does_not_tell_which(write, fresh, monkeypatch, where):
    """Seen on resonant-llc-60v-12v: "Zone [GND] on B.Cu, In1.Cu and In2.Cu" was read as B.Cu, and a via 1.1 mm from a track on In1.Cu passed."""
    p, near, run = write(via(20, 20, 14.2), dru=_creep()), gnd(30, 14.0), drc.run_drc

    def zones(*a, **k):
        report = run(*a, **k)
        for v in report["violations"]:
            if v["type"] == "creepage" and len(v["items"]) == 2:
                for i, net in zip(v["items"], ("GND", "SIG")):
                    i["description"] = f"Zone [{net}] on {where}"
        return report

    monkeypatch.setattr(drc, "run_drc", zones)
    assert not drc.verify(p, [near])[near.key]["ok"]


@cli
@pytest.mark.parametrize("front, back", [("B.Cu", "F.Cu"), ("SIGNALS", "GROUND"), ("Same", "Same")])
def test_layers_are_read_by_the_names_the_user_gave_them(write, fresh, front, back):
    """KiCad reports the user's names. With F.Cu called "B.Cu" the other layer was measured, and a via 0.6 mm away passed."""
    p, near = write(via(20, 20, 14.2), dru=_creep()), gnd(30, 14.0)
    text = p.read_text()
    for l, name in (("F.Cu", front), ("B.Cu", back)):
        text, n = re.subn(rf'(\(\d+ "{re.escape(l)}" signal)\)', rf'\1 "{name}")', text, count=1)
        assert n == 1
    p.write_text(text)
    assert drc._layer_names(text)["F.Cu"] == front
    assert not drc.verify(p, [near])[near.key]["ok"]


@cli
def test_a_moved_via_that_broke_the_rule_before_is_measured_again(write, fresh):
    """KiCad lists its shortest path only. That it is listed must not hide what it comes too near to at the new place."""
    p = write(via(20, 20, 14.2), dru=_creep(), severities=QUIET)
    now = p.read_text().replace(via(20, 20, 14.2), via(20, 25, 14.1))
    assert now != p.read_text()
    hidden = drc._hidden_creepage(p, now, [v for v in drc.run_drc(p)["violations"] if v["type"] == "creepage"])
    assert u(20) in {i["uuid"] for v in hidden for i in v["items"]}


@pytest.mark.parametrize("said, layer", [
    (" on F.Cu", "F.Cu"), (" on F.Cu, length 3 mm", "F.Cu"), (" on GND", "In1.Cu"), (" on GND, lower", ""), (" on GND, lower, length 3 mm", ""), (" on F.Cu and GND", ""),
    (" on F.Cu, GND and B.Cu", ""), (" on Twice", ""), (" on all copper layers", ""), (" of C1 on F.Cu", ""), (" on Sig, top", "In5.Cu"), (" on F.Cux", "")])
def test_only_words_that_can_mean_one_layer_name_it(said, layer):
    called = {"F.Cu": "F.Cu", "In1.Cu": "GND", "In2.Cu": "GND, lower", "In3.Cu": "Twice", "In4.Cu": "Twice", "In5.Cu": "Sig, top", "B.Cu": "B.Cu"}
    assert drc._one_layer(said, called) == layer


@cli
@pytest.mark.parametrize("second, ok", [
    ("(severity error) (constraint creepage (min 2mm))", False), ("(constraint creepage (min 2mm))", False), ("(severity warning) (constraint creepage (min 2mm))", True)])
def test_of_several_creepage_rules_the_strictest_counts(write, fresh, second, ok):
    """KiCad lists two items that meet on several layers once, with what the first layer asks. A warning there hid the error on another."""
    p, near = write(via(20, 20, 14.2)), gnd(30, 14.0)  # 0.6 mm
    p.with_suffix(".kicad_dru").write_text("(version 1)\n" + rule(f"(layer \"B.Cu\") {second} (condition \"A.NetName == 'SIG'\")", "inner")
                                           + rule("(layer \"F.Cu\") (severity warning) (constraint creepage (min 1mm)) (condition \"A.NetName == 'SIG'\")", "outer"))
    r = drc.verify(p, [near])[near.key]
    assert r["ok"] is ok and ok == any("creepage" in w for w in r["warnings"])


def test_an_ignored_creepage_rule_becomes_a_warning_and_nothing_else_does():
    dru = "(version 1)\n" + rule("(severity ignore) (constraint creepage (min 2mm)) (constraint track_width (min 1mm))", "a") + rule("(severity ignore) (constraint clearance (min 1mm))", "b")
    out, errors = pr.strict(dru)
    rules = [(r.name, "warning" if "warning" in r.text else "ignore", re.findall(r"constraint (\w+)", r.text)) for r in pr.parse_rules(out)]
    assert rules == [("a", "warning", ["creepage"]), ("a", "ignore", ["track_width"]), ("b", "ignore", ["clearance"])] and not errors
    assert pr.creepage_asked(out) == [(2.0, "warning")]


@cli
def test_an_ignored_layer_does_not_hide_the_next_one(write, fresh):
    """The board is clean before. The new via meets SIG's via on both layers; F.Cu is ignored, B.Cu is an error."""
    p, near = write(via(20, 20, 8, net=2)), gnd(21.5, 8)
    on = lambda l, how: rule(f"(layer \"{l}\") (severity {how}) (constraint creepage (min 2mm)) (condition \"A.NetName == 'SIG'\")", l)  # noqa: E731
    dru = p.with_suffix(".kicad_dru")
    for front, back, ok in (("ignore", "error", False), ("error", "ignore", False), ("ignore", "ignore", True)):
        dru.write_text("(version 1)\n" + on("F.Cu", front) + on("B.Cu", back))
        assert drc.verify(p, [near])[near.key]["ok"] is ok, (front, back)


@cli
def test_an_excluded_path_hides_others_too(write, fresh, monkeypatch):
    p, near = write(via(20, 20, 14.2), dru=_creep()), gnd(30, 14.0)
    run = drc.run_drc

    def excluded(*a, **k):
        report = run(*a, **k)
        for v in report["violations"]:
            if v["type"] == "creepage":
                v["excluded"] = True
        return report

    monkeypatch.setattr(drc, "run_drc", excluded)
    assert not drc.verify(p, [near])[near.key]["ok"]


@cli
@pytest.mark.parametrize("spoil", [{"description": "Creepage violation"}, {"items": []}])
def test_a_creepage_report_that_does_not_say_enough_is_no_pass(write, fresh, monkeypatch, spoil):
    p, run = write(via(20, 20, 14.2), dru=_creep()), drc.run_drc

    def vague(*a, **k):
        report = run(*a, **k)
        report["violations"] = [{**v, **spoil} if v["type"] == "creepage" else v for v in report["violations"]]
        return report

    monkeypatch.setattr(drc, "run_drc", vague)
    with pytest.raises(drc.DrcUnavailable, match="shortest creepage path.*Nothing is marked as passed"):
        drc.verify(p, [gnd(30, 14.0)])


@cli
def test_net_names_are_read_as_kicad_writes_them(write, fresh):
    p = write(via(20, 20, 14.2))
    name = "/pow er{slash}x/HV[1]"
    p.write_text(p.read_text().replace('"SIG"', f'"{name}"'))
    p.with_suffix(".kicad_dru").write_text(_creep().replace("SIG", name))
    assert not drc.verify(p, [gnd(30, 14.0)])[gnd(30, 14.0).key]["ok"]


@cli
def test_a_moved_track_and_a_new_one_are_held_to_it_as_well(write, fresh):
    p = write(via(20, 20, 14.2) + seg(30, 8, 8, 12, 8), dru=_creep(), severities=QUIET)
    for y, ok in ((13.9, False), (12.7, True)):
        m = Move("m1", "track", "F.Cu", "GND", 0, 0, "", [], [], seg_edits=[SegEdit(u(30), (8, y), (12, y))])
        assert drc.verify_moves(p, [m])["m1"]["ok"] is ok
        t = NewTrack((25, y), (28, y), 0.2, "F.Cu", "GND")
        assert drc.verify(p, [], [t])[t.key]["ok"] is ok


@cli
def test_a_via_on_copper_that_was_there_brings_nothing_nearer(write, fresh):
    p = write(via(20, 20, 14.2, size=1.2) + seg(30, 25, 13.5, 30, 13.5, w=1.6), dru=_creep(), severities=QUIET)
    v = gnd(27, 13.5)  # on its own on the other layers, where no path is too short
    assert drc.verify(p, [v])[v.key]["ok"]


def test_only_one_creepage_check_runs_at_a_time(write, monkeypatch):
    import subprocess
    import threading
    import time

    from emc_advisor import kicad_run

    busy, most, lock = [], [], threading.Lock()

    def run(args, timeout):
        with lock:
            busy.append(1)
            most.append(len(busy))
        time.sleep(0.2)
        with lock:
            busy.pop()
        return subprocess.CompletedProcess(args, -9, "", "")

    monkeypatch.setattr(drc, "kicad_cli", lambda: "kicad-cli")
    monkeypatch.setattr(kicad_run, "run", run)

    def many(p) -> int:
        most.clear()
        said = []

        def one():
            with pytest.raises(drc.DrcUnavailable, match="could not be checked") as e:  # it was killed
                drc.run_drc(p)
            said.append(str(e.value))

        ts = [threading.Thread(target=one) for _ in range(4)]
        [t.start() for t in ts], [t.join() for t in ts]
        assert len(said) == 4 and all("memory" in s for s in said)
        return max(most)

    assert many(write(dru=_creep())) == 1
    assert many(write(dru=one_mm("A.NetName == 'SIG'"))) > 1


def test_waiting_for_another_creepage_check_can_be_stopped():
    import threading

    from emc_advisor import kicad_run

    first, second = kicad_run.Run(), kicad_run.Run()
    with first, kicad_run.one_at_a_time("creepage"):
        threading.Timer(0.3, second.stop, ["you stopped it"]).start()
        with second, pytest.raises(kicad_run.Stopped, match="you stopped it"), kicad_run.one_at_a_time("creepage"):
            raise AssertionError("two at once")


@cli
def test_a_killed_creepage_run_is_no_pass(write, fresh, monkeypatch, tmp_path):
    p = write(dru=_creep())
    fake = tmp_path / "kicad-cli"
    fake.write_text(f'#!/bin/sh\ncase "$*" in *emc-drc-*) echo "some warning" >&2; kill -9 $$;; esac\nexec "{drc.kicad_cli()}" "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setenv("KICAD_CLI", str(fake))
    with pytest.raises(drc.DrcUnavailable, match="ended before it finished.*could not be checked"):
        drc.verify(p, [gnd(33, 12.55)])


@cli
def test_a_pour_that_breaks_it_in_one_place_may_not_grow_nearer_in_another(write, fresh):
    p = write(seg(20, 5, 15.3, 35, 15.3, net=2, layer="In1.Cu") + seg(21, 0.2, 3, 0.2, 12, w=0.1, net=2, layer="In1.Cu"), dru=_creep(0.5), severities=QUIET)
    for x0, ok in ((0.6, False), (0.9, True)):  # 0.35 and 0.65 mm from the second track; the first one has been 0.3 mm away all along
        z = _reshaped(x0)
        assert drc.verify(p, [], [], [z])[z.key]["ok"] is ok
