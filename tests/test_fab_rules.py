"""The fab check against real kicad-cli runs: legal copper passes, a fab-only violation fails as the
fab's, a project-only one as the project's, and a check that did not run is never a pass."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

from emc_advisor import drc, fab_rules as fr
from emc_advisor.fixes import NewTrack, NewVia

B = "jlcpcb-4l-1oz"
cli = pytest.mark.skipif(drc.kicad_cli() is None, reason="kicad-cli not installed")
RULES0 = {"min_clearance": 0.0, "min_copper_edge_clearance": 0.0, "min_hole_clearance": 0.0, "min_hole_to_hole": 0.0, "min_through_hole_diameter": 0.0,
          "min_track_width": 0.0, "min_via_annular_width": 0.0, "min_via_diameter": 0.0}


def u(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def seg(n, x1, y1, x2, y2, w=0.2, net=1, layer="F.Cu"):
    return f'  (segment (start {x1} {y1}) (end {x2} {y2}) (width {w}) (layer "{layer}") (net {net}) (uuid "{u(n)}"))\n'


def via(n, x, y, size=0.6, drill=0.3, net=1):
    return f'  (via (at {x} {y}) (size {size}) (drill {drill}) (layers "F.Cu" "B.Cu") (net {net}) (uuid "{u(n)}"))\n'


def pour(n, net, x0, y0, x1, y1, layer="In1.Cu"):
    pts = f"(pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))"
    return (f'  (zone (net {net}) (net_name "{["", "GND", "SIG"][net]}") (layer "{layer}") (uuid "{u(n)}") (connect_pads yes (clearance 0.5)) (min_thickness 0.2) (filled_areas_thickness no) (fill yes)\n'
            f'    (polygon {pts})\n    (filled_polygon (layer "{layer}") {pts}))\n')


def pad(n, x, y, kind="thru_hole", size=1.6, drill=1.0, net=2, extra=""):
    shape, layers = ("rect", '"F.Cu" "F.Mask"') if kind == "smd" else ("circle", '"*.Cu" "*.Mask"')
    d = "" if kind == "smd" else f"(drill {drill})"
    return (f'  (footprint "t:p" (layer "F.Cu") (uuid "{u(n)}") (at {x} {y}) (attr smd)\n    (pad "1" {kind} {shape} (at 0 0) (size {size} {size}) {d} '
            f'(layers {layers}) (net {net} "{["", "GND", "SIG"][net]}") {extra} (uuid "{u(n + 1)}")))\n')


def board(extra: str = "") -> str:
    """40 x 30 mm, 4 layers: a GND track ending in vias, a SIG track, and a GND pour on In1."""
    return ('(kicad_pcb (version 20241229) (generator "test")\n  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (1 "F.Mask" user) (3 "B.Mask" user) (25 "Edge.Cuts" user))\n'
            '  (setup (pad_to_mask_clearance 0))\n  (net 0 "")\n  (net 1 "GND")\n  (net 2 "SIG")\n'
            f'  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts") (uuid "{u(1)}"))\n'
            + seg(2, 2, 2, 38, 2) + via(3, 2, 2) + seg(4, 5, 15, 35, 15, net=2) + pour(5, 1, 1, 1, 39, 14.9) + extra + ")\n")


@pytest.fixture()
def write(tmp_path: Path):
    def go(extra="", rules=None, dru=None, severities=None) -> Path:
        d = tmp_path / "proj"
        d.mkdir(exist_ok=True)
        p = d / "t.kicad_pcb"
        p.write_text(board(extra))
        p.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {"rules": {**RULES0, **(rules or {})}, "rule_severities": severities or {}}}}))
        if dru is not None:
            p.with_suffix(".kicad_dru").write_text(dru)
        return p
    return go


@pytest.fixture()
def fresh(monkeypatch):
    """Nothing remembered from another test's run."""
    monkeypatch.setattr(drc, "_CACHE", {})


def gnd(x, y, size=0.6, drill=0.3) -> NewVia:
    return NewVia(at=(x, y), size=size, drill=drill, net="GND", layers=("F.Cu", "B.Cu"))


def one(path, v):
    return drc.verify(path, [v], build=B)[v.key]


def limits(text, kind="hard", **kw):
    """limit id -> count, for one kind."""
    out: dict = {}
    for v in fr.check(text, B, **kw)["violations"]:
        if v["fab"]["kind"] == kind:
            out[v["fab"]["limit"]] = out.get(v["fab"]["limit"], 0) + 1
    return out


# ---- the data ------------------------------------------------------------------------------


def test_every_value_names_its_source_and_date():
    assert [b["id"] for b in fr.list_builds(4)] == [B] and fr.list_builds(3) == []
    b = fr.get_build(B)
    for x in b.limits:
        assert x.source == "https://jlcpcb.com/capabilities/pcb-capabilities" and re.fullmatch(r"\d{4}-\d\d-\d\d", x.read_on) and x.row and x.kind in fr.KINDS
        # a KiCad rule that leaves pours out must be measured against them here
        assert ("Zone" in (x.when or "")) == bool(x.pours)
    assert len({x.id for x in b.limits}) == len(b.limits) and b.not_checked and b.unknown


def test_another_build_is_data_only():
    data = json.loads((fr.DATA_DIR / "jlcpcb.json").read_text())
    data["builds"].append({"id": "x-2oz", "extends": B, "name": "X 2 oz", "copper_oz": 2, "read_on": "2030-01-01",
                           "limits": [{"id": "track_width", "value": 0.5}, {"id": "mask_bridge", "value": None}]})
    b = fr.parse_builds(data)[-1]
    got = {x.id: x for x in b.limits}
    assert b.layers == 4 and b.copper_oz == 2 and got["track_width"].value == 0.5 and got["spacing"].value == 0.09
    assert "mask_bridge" not in got and got["spacing"].read_on == "2030-01-01"


def test_effective_limits_and_placement(write):
    p = write(rules={"min_clearance": 0.2, "min_hole_to_hole": 0.1}, dru='(version 1)\n# note\n(rule "wide" (constraint clearance (min 1mm)))\n',
              severities={"track_width": "ignore"})
    e = {x["id"]: x for x in fr.effective_limits(p, B)}
    assert (e["spacing"]["effective"], e["spacing"]["from"]) == (0.2, "project") and "wide" in e["spacing"]["reason"]
    assert (e["via_hole_to_hole"]["effective"], e["via_hole_to_hole"]["from"]) == (0.2, "fab")
    assert "switched off" in e["track_width"]["reason"] and e["track_width"]["effective"] == 0.09
    r = fr.placement_rules({"min_clearance": 0.5, "min_via_diameter": 0.1, "other": 1}, B)
    assert r["min_clearance"] == 0.5 and r["min_via_diameter"] == 0.25 and r["other"] == 1 and r["min_hole_clearance"] == 0.3
    assert r["min_hole_to_hole"] == 0.2 and r["min_via_annular_width"] == 0.05


def test_rules_run_loosest_to_strictest():
    b = fr.get_build(B)
    for kinds in (("hard",), fr.NOTE_KINDS):
        text = fr.rules_text(b.of(*kinds))
        for c in {x.constraint for x in b.limits}:
            got = [float(m) for m in re.findall(rf"\(constraint {c} \(min ([\d.]+)mm\)\)", text)]
            assert got == sorted(got)


# ---- proposals, through drc.verify -----------------------------------------------------------


@cli
def test_legal_via_passes_and_the_project_is_untouched(write):
    p = write(dru='(version 1)\n(rule "own" (constraint clearance (min 0.2mm)))\n')
    before = {f.name: f.read_bytes() for f in p.parent.iterdir()}
    r = one(p, gnd(20, 8))
    assert r["ok"] and not r["errors"], r
    assert {f.name: f.read_bytes() for f in p.parent.iterdir()} == before


@cli
def test_fab_only_violation_fails_as_fab(write):
    r = one(write(), gnd(20, 8, 0.24, 0.12))
    assert not r["ok"] and r["errors"] and all(e.startswith("fab_") and "JLCPCB" in e for e in r["errors"])


@cli
@pytest.mark.parametrize("own", [
    {"rules": {"min_via_diameter": 0.8}},
    {"dru": '(version 1)\n(rule "big" (constraint via_diameter (min 0.8mm)) (condition "A.NetName == \'GND\'"))\n'},
    {"dru": '(version 1)\n(rule "far" (constraint clearance (min 1mm)) (condition "A.NetName == \'SIG\'"))\n', "at": (20, 14.2)},
])
def test_stricter_project_rule_still_fails_as_project(write, own):
    at = own.pop("at", (20, 8))
    r = one(write(**own), gnd(*at))
    assert not r["ok"] and r["errors"] and not any(e.startswith("fab_") for e in r["errors"])


@cli
@pytest.mark.parametrize("own", [
    {"dru": '(version 1)\n(rule "loose" (constraint clearance (min 0.01mm)))\n'},  # KiCad lets this undercut anything before it
    {"severities": {"clearance": "ignore", "hole_near_hole": "ignore"}},
])
def test_project_cannot_loosen_or_silence_the_fab(write, own):
    r = one(write(**own), gnd(20, 14.55))  # 0.05 mm from the SIG track
    assert [e.split(":")[0] for e in r["errors"]] == ["fab_spacing"]


@cli
def test_new_track_too_thin(write):
    t = NewTrack(start=(10, 8), end=(12, 8), width=0.08, net="GND", layer="B.Cu")
    r = drc.verify(write(), [], [t], build=B)[t.key]
    assert any(e.startswith("fab_track_width") for e in r["errors"])


@cli
def test_existing_violations_do_not_fail_a_proposal(write):
    r = one(write(seg(20, 5, 8, 10, 8, w=0.05) + via(21, 30, 8, 0.2, 0.1)), gnd(20, 8))
    assert r["ok"] and not r["errors"], r


@cli
def test_cost_note_is_a_warning(write):
    r = one(write(), gnd(20, 8, 0.4, 0.2))
    assert r["ok"] and any(w.startswith("fab_small_via") and "may cost extra" in w for w in r["warnings"])


# ---- never a false pass ------------------------------------------------------------------------


@cli
def test_broken_project_rules_do_not_pass(write):
    with pytest.raises(drc.DrcUnavailable):
        one(write(dru='(version 1)\n(rule "oops" (constraint clearance (min 0.2mm)) (condition "A.NetName == '), gnd(20, 8))


@cli
@pytest.mark.parametrize("bad", [{"when": "A.Nope == 3"}, {"layer": "In9.Cu"}, {"when": 'A.Type == "'}])
def test_one_broken_fab_rule_means_not_run(write, bad):
    # KiCad drops such a rule without a word, and may keep the others
    b = fr.get_build(B)
    b = replace(b, limits=tuple(replace(x, **bad) if x.id == "via_hole_to_hole" else x for x in b.limits))
    p = write()
    with pytest.raises(fr.FabCheckUnavailable, match="could not run"):
        fr.check(p.read_text(), b)
    s = fr.board_summary(p, b)
    assert s["ran"] is False and s["meets"] is None and "could not run" in s["message"]


def test_other_reasons_it_cannot_run(write, monkeypatch):
    p = write()
    with pytest.raises(fr.FabCheckUnavailable, match="4 copper layers"):
        fr.check(p.read_text().replace('(4 "In1.Cu" signal) (6 "In2.Cu" signal)', ""), B)
    with pytest.raises(fr.FabCheckUnavailable):
        fr.check(p.read_text(), "nobody")
    monkeypatch.setattr(fr, "kicad_cli", lambda: None)
    s = fr.board_summary(p, B)
    assert s["meets"] is None and "not found" in s["message"]
    assert issubclass(fr.FabCheckUnavailable, drc.DrcUnavailable)


@cli
def test_a_timeout_means_not_run(write, fresh, monkeypatch):
    p, v = write(), gnd(20, 8)
    real = fr._run_cli
    monkeypatch.setattr(fr, "_run_cli", lambda pcb, timeout: real(pcb, 0.01))
    with pytest.raises(fr.FabCheckUnavailable, match="could not run.*did not finish"):
        drc.verify(p, [v], build=B)  # neither a pass nor a fab error: there is no verdict
    s = fr.board_summary(p, B)
    assert s["ran"] is False and s["meets"] is None and not s["categories"]

    # only the notes run out of time: the hard limits still count, and the gap is stated
    def notes_late(pcb, timeout):
        return real(pcb, 0.01 if "emcfab_small_via" in pcb.with_suffix(".kicad_dru").read_text() else timeout)
    monkeypatch.setattr(fr, "_run_cli", notes_late)
    r = fr.check(p.read_text(), B)
    assert r["notes_ran"] is False and not [x for x in r["violations"] if x["severity"] == "error"]


@cli
def test_a_project_drc_timeout_means_not_run(write, monkeypatch):
    real = drc.run_drc
    monkeypatch.setattr(drc, "run_drc", lambda pcb, timeout=120: real(pcb, 0.01))
    with pytest.raises(drc.DrcUnavailable, match="did not finish"):
        one(write(), gnd(20, 8))


@cli
def test_a_report_kicad_cut_short_is_not_a_pass(write):
    p = write("".join(seg(100 + i, 2 + 0.15 * i, 20, 2 + 0.15 * i, 21, w=0.05) for i in range(220)))
    with pytest.raises(fr.FabCheckUnavailable, match="stops listing"):
        fr.check(p.read_text(), B)
    s = fr.board_summary(p, B)
    assert s["meets"] is False and s["message"].startswith("At least")
    assert next(c for c in s["categories"] if c["limit"] == "track_width")["at_least"]


def test_never_writes_beside_an_existing_file(write):
    p = write()
    before = p.read_bytes()
    with pytest.raises(FileExistsError):
        fr.write_fab_project(p.parent, p.name, p.read_text(), list(fr.get_build(B).of("hard")))
    assert p.read_bytes() == before


# ---- each kind of copper ------------------------------------------------------------------------


@cli
@pytest.mark.parametrize("extra, want", [
    ("", {}),
    (via(20, 0.35, 20) + seg(21, 39.85, 20, 39.85, 25), {"copper_edge": 2}),
    (pour(20, 1, 0.1, 20, 5, 25, "B.Cu"), {"copper_edge": 1}),
    (pour(20, 1, 0.2, 20, 5, 25, "B.Cu"), {}),
    (pour(20, 1, 5, 20, 10, 25, "B.Cu") + pour(21, 2, 10.05, 20, 15, 25, "B.Cu"), {"spacing": 1}),
    (via(20, 10, 20) + via(21, 10.45, 20), {"via_hole_to_hole": 1}),
    (via(20, 10, 20) + via(21, 10, 20), {"via_hole_to_hole": 1}),
    (via(20, 10, 20, 0.4, 0.3) + seg(21, 10.4, 19, 10.4, 21, net=2), {"via_hole_track": 1}),
    (via(20, 10, 20, 0.4, 0.3) + pour(21, 2, 10.3, 18, 14, 22, "In2.Cu"), {"via_hole_inner": 1}),
    (pad(20, 10, 20) + pour(22, 1, 10.75, 18, 14, 22, "In2.Cu"), {"spacing": 1, "pth_inner": 1}),
    (pad(20, 10, 20, "smd", 1, extra="(clearance 0.01)") + seg(22, 10.695, 19, 10.695, 21), {"pad_track": 1}),
    (pad(20, 10, 20, "smd", 1, extra="(clearance 0.9)") + seg(22, 10.8, 19, 10.8, 21), {}),
    # a via beside a plated pad: 0.3 mm from the pad's hole, but 0.2 mm from the via's own
    (pad(20, 10, 20, size=1.4) + via(22, 11.07, 20, 0.46, 0.25), {}),
    (pad(20, 10, 20, size=1.3) + via(22, 11.05, 20, 0.6, 0.3), {"pth_inner": 1}),
])
def test_each_limit(write, extra, want):
    assert limits(write(extra).read_text(), notes=False) == want


@cli
def test_unclear_and_recommended_never_fail(write):
    s = fr.board_summary(write(pad(20, 10, 20, size=1.3, net=1) + via(22, 11.05, 20)), B)
    kinds = {c["limit"]: c["kind"] for c in s["categories"]}
    assert s["meets"] is True and kinds.get("pth_ring_recommended") == "recommended" and kinds.get("mixed_hole_to_hole") == "unclear"
    assert "check" in s["message"] and "not checked" in s["message"] and "online check" in s["last_gate"]


@cli
def test_unfilled_pours_are_not_called_a_pass(write):
    p = write()
    p.write_text(re.sub(r"\n    \(filled_polygon .*\)\)\)\n", ")\n", p.read_text()))
    s = fr.board_summary(p, B)
    assert s["ran"] and s["meets"] is None and "not filled" in s["message"]


def test_new_items_sees_a_pair_that_got_closer():
    def v(actual, *uu):
        return {"type": "fab_spacing", "severity": "error", "description": "", "items": [{"uuid": x} for x in uu], "fab": {"kind": "hard", "actual": actual}}
    base = [v(0.08, "a", "b")]
    assert fr.new_items([v(0.08, "b", "a")], base) == []
    assert len(fr.new_items([v(0.05, "a", "b"), v(0.08, "a", "c")], base)) == 2
    assert fr.classify(v(1, "a")) == "fab_error" and fr.classify({"severity": "error"}) == "project_error"
