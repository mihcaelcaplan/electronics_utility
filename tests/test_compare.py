"""What changed since the last save: matching, direction of change, and the cases that must not read as "gone"."""

from __future__ import annotations

import copy
import hashlib
import subprocess
import time
import zipfile
from pathlib import Path

import pytest

from emc_advisor.analysis import analyse
from emc_advisor.compare import UNCHANGED_TEXT, Baseline, Names, _judge, _pair, backups, commits, compare, made_worse, match_names, stale_fills, worse_sign
from emc_advisor.findings import Finding
from emc_advisor.project import Setup

from .test_core import BOARD as RAW

# the shared test board, with its GND fill kept clear of the clock via and trace on B.Cu as KiCad would
FILL = "(xy 21 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 21 29.5)"
assert FILL in RAW
BOARD = RAW.replace(FILL, "(xy 21 0.5) (xy 39.5 0.5) (xy 39.5 12.4) (xy 34.4 12.4) (xy 34.4 15.2) (xy 39.5 15.2) (xy 39.5 29.5) (xy 21 29.5)")
CLK = "Net-(U1-XTALOUT)"
EMPTY = ("worse", "new", "better", "gone", "no_longer_checked", "waiting_for_refill")


def run(tmp_path: Path, text: str, setup: Setup | None = None, name: str = "b"):
    p = tmp_path / f"{name}.kicad_pcb"
    p.write_text(text)
    return analyse(p, setup=setup or Setup())


def diff(tmp_path, before: str, after: str, s0=None, s1=None) -> dict:
    bb, br = run(tmp_path, before, s0)
    ab, ar = run(tmp_path, after, s1)
    return compare(br, ar, bb, ab)


def rows(d: dict) -> dict:
    return {g: [r["check"] for r in d[g]] for g in EMPTY if d[g]}


def swap(text: str, *pairs: tuple[str, str]) -> str:
    for a, b in pairs:
        assert a in text, a
        text = text.replace(a, b)
    return text


def finding(metric="length near an edge", value=5.0, limit=None, sev=0.5, unit="mm", check="edge_decap", key="edge:A", **kw) -> dict:
    return Finding(check, key, "t", "", metric, value, unit, limit, sev, 0.5, nets=["A"], **kw).to_dict()


# ---- the same board ------------------------------------------------------------------------------


def test_a_save_that_changes_no_copper_has_no_rows(tmp_path):
    d = diff(tmp_path, BOARD, BOARD + "\n")
    assert rows(d) == {} and d["ignored"] == 0 and d["unchanged"] >= 3
    assert d["summary"] == UNCHANGED_TEXT and d["headline"] == "" and d["refill"] is None and not d["setup_changed"]


# ---- how stable the ids are ------------------------------------------------------------------------


def test_a_nudged_trace_and_a_moved_via_keep_their_finding(tmp_path):
    moved = swap(BOARD, ("(end 35 13.095)", "(end 35 13.5)"), ("(start 35 13.095)", "(start 35 13.5)"), ("(via (at 35 13.095)", "(via (at 35 13.5)"))
    d = diff(tmp_path, BOARD, moved)
    assert not d["new"] and not d["gone"]


def test_a_renamed_net_is_the_same_net(tmp_path):
    d = diff(tmp_path, BOARD, swap(BOARD, (CLK, "/MCLK")))
    assert not d["new"] and not d["gone"] and not d["no_longer_checked"]


def test_a_renumbered_part_is_the_same_part(tmp_path):
    before = swap(BOARD, ("(at 15 25 90)", "(at 30 25 90)"))  # C1 far from U1: a decoupling finding
    d = diff(tmp_path, before, swap(before, ('"U1"', '"U7"')))
    assert rows(d) == {} and d["unchanged"] >= 3


def test_swapped_designators_are_not_mixed_up(tmp_path):
    b, _ = run(tmp_path, BOARD)
    a = copy.deepcopy(b)
    a.footprints[0].ref, a.footprints[1].ref = "C1", "U1"
    assert match_names(b, a).refs == {"U1": "C1", "C1": "U1"}


def test_a_part_replaced_in_place_and_a_net_known_only_by_its_copper(tmp_path):
    b, _ = run(tmp_path, BOARD)
    a = copy.deepcopy(b)
    a.footprints[0].uuid, a.footprints[0].ref = "other", "U9"
    assert match_names(b, a).refs == {"U1": "U9"}
    for x in (a, b):
        for p in x.pads:
            p.net = "" if p.net == CLK else p.net
    for t in a.tracks:
        t.net = "/MCLK"
    a.nets = ["", "GND", "/3v3", "/MCLK"]
    assert match_names(b, a).nets == {CLK: "/MCLK"}


def test_a_finding_whose_key_changed_is_paired_by_net_and_place(tmp_path):
    b, r = run(tmp_path, BOARD)
    r2 = copy.deepcopy(r)
    f = next(f for f in r2["findings"] if f["check"] == "return_via")
    f["key"], f["id"], f["metric_value"] = CLK + "#+3V3", "x", f["metric_value"] + 20
    d = compare(r, r2, b, b)
    assert rows(d) == {"worse": ["return_via"]} and d["worse"][0]["matched"] == "near"
    # the same change far away is another finding
    for s in f["shapes"]:
        if s["style"] == "problem" and s["type"] == "circle":
            s["coords"] = [200, 200]
    assert rows(compare(r, r2, b, b)) == {"new": ["return_via"], "gone": ["return_via"]}


# ---- which way is worse --------------------------------------------------------------------------


def test_direction_comes_from_the_limit_then_from_the_metric():
    assert worse_sign(finding("distance to nearest ground via", 5, 2.0)) == 1
    assert worse_sign(finding("clearance", 0.1, 0.2)) == -1  # below a minimum
    assert worse_sign(finding("length near an edge", 5)) == 1
    assert worse_sign(finding("filter parts on net", 0)) == -1
    assert worse_sign(finding("something else", 5)) == 0


def test_judging_a_pair():
    j = lambda b, a: _judge(b, a)[0]  # noqa: E731
    assert j(finding("clearance", 0.05, 0.4), finding("clearance", 0.3, 0.4)) == "better"
    assert j(finding(value=5.0), finding(value=5.05)) == "ignored"
    assert j(finding(value=0.5), finding(value=0.58)) == "worse"  # 0.08 mm, but 16 %
    assert j(finding(value=20.65), finding(value=21.04)) == "worse"  # 2 %, but 0.4 mm
    area = lambda v: finding("switch node copper area", v, 25.0, unit="mm²", check="switch_node")  # noqa: E731
    assert j(area(248.1), area(247.7)) == "ignored" and j(area(248.0), area(252.0)) == "ignored"  # areas: 5 % alone
    assert j(area(35.2), area(42.5)) == "worse" and j(area(42.9), area(39.0)) == "better"
    # no filter at all, then a filter 12 mm away: the number went up, the board got better
    none = finding("filter parts on net", 0, None, 0.6, "")
    far = finding("connector to filter distance", 12.0, 10.0, 0.4)
    assert _judge(none, far) == ("better", "severity") and j(far, none) == "worse"
    # the worst via is as far away as before, but one more via has the fault
    via = lambda n: finding("distance to nearest ground via", 4.0, 2.0, extra={"vias": [{}] * n})  # noqa: E731
    assert _judge(via(1), via(2)) == ("worse", "extent") and j(via(2), via(1)) == "better"


def test_stitching_that_got_farther_but_smaller_shows_both_numbers(tmp_path):
    b, r = run(tmp_path, BOARD)

    def pours(result, far, mm2):
        side = mm2**0.5
        ring = [[0, 0], [side, 0], [side, side], [0, side], [0, 0]]
        f = finding("overlapping ground farthest from a via", far, 5.0, check="stitching", key="GND")
        f["shapes"] = [{"type": "polygon", "style": "problem", "coords": [ring]}]
        f["title"] = f"GND pours overlap on 3 layers, with {mm2} mm² more than 5 mm from a via"
        out = copy.deepcopy(result)
        out["findings"] = [f]
        return out

    (row,) = compare(pours(r, 19.5, 1900), pours(r, 19.7, 1200), b, b)["worse"]
    assert row["change"] == "19.5 → 19.7 mm, 1900 → 1200 mm²" and row["note"] == "the farthest point is farther, but less ground is far from a via"
    (row,) = compare(pours(r, 19.5, 1200), pours(r, 19.7, 1900), b, b)["worse"]
    assert row["change"] == "19.5 → 19.7 mm" and not row["note"]


# ---- acceptance tests of the spec ----------------------------------------------------------------


def test_deleting_a_ground_via_is_worse_or_new_and_nothing_else_moves(tmp_path):
    via = '  (via (at 34.1 14) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "via-g2"))\n'
    d = diff(tmp_path, BOARD.replace("  (zone (net 1)", via + "  (zone (net 1)", 1), BOARD)
    assert {r["check"] for r in d["worse"] + d["new"]} == {"return_via"}
    assert not d["better"] and not d["gone"] and d["unchanged"] >= 2 and d["headline"] in ("1 worse", "1 new")


EDGE = swap(BOARD, ('(gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts") (uuid "edge"))',
                    "".join(f'(gr_line (start {a}) (end {b}) (stroke (width 0.1) (type default)) (layer "Edge.Cuts") (uuid "e{i}"))\n'
                            for i, (a, b) in enumerate((("0 0", "40 0"), ("40 0", "40 30"), ("40 30", "0 30"), ("0 30", "0 0"))))),
            ("(start 5 13.095) (end 35 13.095)", "(start 5 1) (end 35 1)"), ("(at 35 13.095)", "(at 35 1)"), ("(start 35 13.095)", "(start 35 1)"),
            ("(xy 39.5 0.5) (xy 39.5 12.4) (xy 34.4 12.4)", "(xy 34.4 0.5)"))


def test_an_open_outline_is_no_longer_checked_not_gone(tmp_path):
    side = '(gr_line (start 40 30) (end 0 30) (stroke (width 0.1) (type default)) (layer "Edge.Cuts") (uuid "e2"))'
    d = diff(tmp_path, EDGE, swap(EDGE, (side, "")))
    assert not d["gone"] and [r["check"] for r in d["no_longer_checked"]] == ["edge_decap"]
    assert "outline" in d["no_longer_checked"][0]["note"] and not d["better"]  # what is left is the plane edge


def test_a_finding_that_lost_its_net_is_gone_even_if_coverage_fell(tmp_path):
    b, r = run(tmp_path, EDGE)
    r2 = copy.deepcopy(r)
    r2["findings"] = [f for f in r2["findings"] if not f["key"].startswith("edge:")]
    next(c for c in r2["coverage"]["checks"] if c["check"] == "edge").update(status="partial", why=["no closed board outline"])
    b2 = copy.deepcopy(b)
    assert compare(r, r2, b, b2)["no_longer_checked"]
    del r2["roles"][CLK]
    for p in b2.pads:
        p.net = "" if p.net == CLK else p.net
    b2.tracks = [t for t in b2.tracks if t.net != CLK]
    assert compare(r, r2, b, b2)["gone"]


def test_a_track_over_another_pour_asks_for_a_refill(tmp_path):
    # the clock leaves its via on B.Cu and now runs across the GND fill, which was not refilled
    d = diff(tmp_path, BOARD, swap(BOARD, ("(end 35 14.6)", "(end 24 26)")))
    assert d["refill"] and d["stale_fills"][0]["zone_net"] == "GND" and d["stale_fills"][0]["net"] == CLK
    planes = ("return_gap", "return_via", "stitching", "switch_node")
    assert not [r for g in ("worse", "new", "better", "gone") for r in d[g] if r["check"] in planes]


def test_user_setup_changes_give_no_rows(tmp_path):
    p = tmp_path / "b.kicad_pcb"
    p.write_text(BOARD)
    old, new = Setup(), Setup(roles={CLK: "other"}, enclosure="metal")
    base = Baseline.of(*analyse(p, setup=old), old)
    board, result = analyse(p, setup=new)
    raw = compare(base.result, result, base.board, board)
    assert raw["setup_changed"] == ["roles", "enclosure"] and raw["no_longer_checked"] and not raw["gone"]
    d = base.compare(board, result, new)
    assert rows(d) == {} and d["setup_changed"] == [] and d["baseline"] == "last save"
    assert base.under(old) is base


def test_a_guessed_role_that_changed_is_not_called_gone(tmp_path):
    b, r = run(tmp_path, BOARD)
    _, r2 = run(tmp_path, BOARD, Setup(roles={CLK: "analog"}))
    for x in r2["roles"].values():
        x["source"] = "name"
    d = compare(r, r2, b, b)
    assert not d["gone"] and d["no_longer_checked"] and "analog" in d["no_longer_checked"][0]["note"]
    back = compare(r2, r, b, b)
    assert back["new"] and all("not checked in the baseline" in x["note"] for x in back["new"])


# ---- fills, layers without a plane, baselines ----------------------------------------------------


def test_fills_that_keep_clear_are_not_stale(tmp_path):
    b, _ = run(tmp_path, BOARD)
    assert stale_fills(b) == []
    b.tracks[0].layer = "B.Cu"  # the long clock trace, now across the fill
    assert [s["item"] for s in stale_fills(b)] == ["track"]
    assert {s["item"] for s in stale_fills(run(tmp_path, RAW)[0])} == {"track", "via"}


@pytest.mark.parametrize("at, offset, stale", [((30, 24), -10, []), ((20, 24), 10, ["pad"])])
def test_a_pad_is_where_its_copper_is_not_where_its_hole_is(tmp_path, at, offset, stale):
    # KiCad pours over the position of a pad whose copper is offset away from it, and never over the copper
    pad = (f'  (footprint "t:p" (layer "B.Cu") (uuid "fp-off") (at {at[0]} {at[1]}) (attr smd)\n    (pad "1" smd rect (at 0 0) (size 0.6 0.6)'
           f' (drill (offset {offset} 0)) (layers "B.Cu") (net 3 "3v3") (uuid "pad-off")))\n')
    b, _ = run(tmp_path, BOARD.replace("  (gr_rect", pad + "  (gr_rect", 1))
    assert next(p for p in b.pads if p.uuid == "pad-off").center == (at[0] + offset, at[1])
    assert [s["item"] for s in stale_fills(b)] == stale


def test_one_finding_for_a_bare_layer_replaces_the_ones_per_net(tmp_path):
    b, r = run(tmp_path, BOARD)
    r2 = copy.deepcopy(r)
    f = next(f for f in r2["findings"] if f["check"] == "return_gap")
    f["key"], f["id"] = "#plane", "plane"
    d = compare(r, r2, b, b)
    assert rows(d) == {"new": ["return_gap"]}
    assert d["regrouped"] == 1
    assert rows(compare(r2, r, b, b)) == {"gone": ["return_gap"]}


def test_a_capacitor_now_asked_for_by_the_loop_check_is_not_gone(tmp_path):
    b, r = run(tmp_path, BOARD)
    r2 = copy.deepcopy(r)
    f = next(f for f in r2["findings"] if f["key"].startswith("decap:"))
    f.update(check="hot_loop", key="U1", id="loop", metric_name="pin to input capacitor")
    d = compare(r, r2, b, b)
    assert rows(d) == {"new": ["hot_loop"]} and d["regrouped"] == 1
    assert rows(compare(r2, r, b, b)) == {"gone": ["hot_loop"]}


def test_a_baseline_outlives_the_file(tmp_path):
    p = tmp_path / "b.kicad_pcb"
    p.write_text(BOARD)
    board, result = analyse(p, setup=Setup())
    p.write_text(BOARD + "\n")
    with pytest.raises(ValueError):
        Baseline.of(board, result, Setup())
    base = Baseline.of(board, result, Setup(), data=BOARD.encode())
    p.unlink()
    again = base.under(Setup(enclosure="metal"))
    assert again.at == base.at == result["board"]["fingerprint"]["mtime"]
    assert again.result["setup"]["enclosure"] == "metal" and hashlib.sha1(again.data).digest() == hashlib.sha1(BOARD.encode()).digest()


def test_a_commit_as_baseline(tmp_path):
    git = lambda *a: subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)  # noqa: E731
    p = tmp_path / "b.kicad_pcb"
    p.write_text(BOARD)
    git("init", "-q")
    git("add", "b.kicad_pcb")
    git("commit", "-qm", "one")
    p.write_text(BOARD + "\n")
    base = Baseline.from_commit(p, "HEAD", Setup())
    assert base.data == BOARD.encode() and base.label.startswith("commit ")
    with pytest.raises(ValueError):
        Baseline.from_commit(p, "--output=x", Setup())
    assert p.read_text() == BOARD + "\n" and not (tmp_path / "x").exists()
    (c,) = commits(p)
    assert c["subject"] == "one" and c["at"] == base.at and commits(tmp_path.parent / "none.kicad_pcb") == []


def test_kicad_backups_are_listed_once_per_version_and_only_read(tmp_path):
    p = tmp_path / "b.kicad_pcb"
    p.write_text(BOARD + "\n")
    d = tmp_path / "proj-backups"
    d.mkdir()
    for day, text in ((1, BOARD), (2, BOARD), (3, BOARD + "\n")):
        with zipfile.ZipFile(d / f"proj-2026-01-0{day}_101500.zip", "w") as z:
            z.writestr("b.kicad_pcb", text)
    with zipfile.ZipFile(d / "proj-2026-01-04_101500.zip", "w") as z:
        z.writestr("other.kicad_pcb", BOARD)
    (d / "proj-2026-01-05_101500.zip").write_bytes(b"cut short")
    before = sorted(x.name for x in tmp_path.rglob("*"))
    assert [(b["name"][5:15], b["same"]) for b in backups(p)] == [("2026-01-03", True), ("2026-01-01", False)]
    base = Baseline.from_backup(p, "proj-2026-01-01_101500.zip", Setup())
    assert base.data == BOARD.encode() and time.localtime(base.at)[:5] == (2026, 1, 1, 10, 15)
    for bad in ("../b.kicad_pcb", "proj-2026-01-05_101500.zip"):
        with pytest.raises(ValueError):
            Baseline.from_backup(p, bad, Setup())
    assert sorted(x.name for x in tmp_path.rglob("*")) == before


def test_comparing_is_quick(tmp_path):
    b, r = run(tmp_path, BOARD)
    t = time.perf_counter()
    compare(r, r, b, b)
    assert time.perf_counter() - t < 0.1


# ---- several findings on one net --------------------------------------------------------------------


def test_the_next_pair_of_planes_is_not_the_first_one_made_worse():
    """The plain key goes to the next pair of planes once the first is solved."""
    def f(key, value, *vias):
        return finding("distance to nearest stitching cap", value, 3.0, check="return_via", key=key, extra={"need": "cap", "vias": [{"uuid": u} for u in vias]})
    solved, still, moved = f("A#cap", 36.41, "v1"), f("A#cap:GND/amp", 77.23, "v2", "v3"), f("A#cap", 77.23, "v2", "v3")
    pairs, gone, new = _pair([solved, still], [moved], Names({}, {}))
    assert [(b["key"], a["key"]) for b, a, _ in pairs] == [("A#cap:GND/amp", "A#cap")] and gone == [solved] and new == []
    assert made_worse([solved, still], [moved]) == []
    (row,) = made_worse([solved, still], [f("A#cap", 80.0, "v3")])  # the same vias, and really farther
    assert (row["before"], row["after"]) == (77.23, 80.0)
    # a new via between another pair, beside the solved one, is new and not the old one made worse
    old, other = ({**f("A#cap", v, u), "title": f"A changes layer between the GND and {p} planes with no stitching cap within 3 mm",
                   "shapes": [{"type": "circle", "layer": None, "coords": [1, 1], "style": "problem"}]} for v, u, p in ((36.41, "v1", "opa"), (77.23, "v9", "amp")))
    assert _pair([old], [other], Names({}, {})) == ([], [old], [other])
    assert [(b, a) for b, a, _ in _pair([old], [{**other, "title": old["title"]}], Names({}, {}))[0]] == [(old, {**other, "title": old["title"]})]
