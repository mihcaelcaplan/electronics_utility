"""The zip for the fab's upload page: made from one copy of the saved file, checked, and never without saying what is not in it."""

from __future__ import annotations

import hashlib
import re
import subprocess
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from emc_advisor import drc, fab_export, fab_rules, kicad_bridge, server
from emc_advisor.board import load_board

from .test_act import Kicad
from .test_core import BOARD as PLAIN
from .test_fab_server import four

kicad = pytest.mark.skipif(drc.kicad_cli() is None, reason="needs kicad-cli")
own_python = pytest.mark.skipif(drc.kicad_cli() is None or fab_export._kicad_python() is None, reason="needs KiCad's own Python")
BOARD = PLAIN.replace('(25 "Edge.Cuts" user)', '(9 "F.Mask" user) (11 "B.Mask" user) (5 "F.SilkS" user) (7 "B.SilkS" user) (13 "F.Paste" user) (15 "B.Paste" user) (25 "Edge.Cuts" user)')
BOARD4 = four(BOARD)
CLEAN = {"state": "done", "summary": {"ran": True, "meets": True, "message": "Nothing found."}}


def files(folder: Path) -> dict:
    return {str(p.relative_to(folder)): hashlib.sha1(p.read_bytes()).hexdigest() for p in folder.rglob("*") if p.is_file()}


class Site:
    def __init__(self, path: Path):
        self.path, self.order, self.build = path, None, ""
        app = FastAPI()
        fab_export.add_routes(app, lambda: (self.path, {}), lambda: (self.order, self.build))
        self.web = TestClient(app)

    def export(self, code=200, **kw):
        r = self.web.post("/api/fab/export", json=kw)
        assert r.status_code == code, r.text
        return r.json()


@pytest.fixture()
def site(tmp_path, monkeypatch):
    def gone(path):
        raise kicad_bridge.KiCadUnavailable("KiCad is not running")

    monkeypatch.setattr(kicad_bridge, "_board_for", gone)

    def make(text=BOARD4, name="b"):
        d = tmp_path / "project"
        d.mkdir(exist_ok=True)
        (d / f"{name}.kicad_pro").write_text("{}")
        (d / f"{name}.kicad_pcb").write_text(text)
        return Site(d / f"{name}.kicad_pcb")
    return make


def codes(r) -> set:
    return {w["code"] for w in r["warnings"]}


# ---- what is in it -------------------------------------------------------------------------------------------


@kicad
@pytest.mark.parametrize("text, copper", [(BOARD, ["F_Cu.gtl", "B_Cu.gbl"]), (BOARD4, ["F_Cu.gtl", "In1_Cu.g1", "In2_Cu.g2", "B_Cu.gbl"])])
def test_every_layer_and_both_drill_files_are_in_it(site, text, copper):
    s = site(text)
    before = files(s.path.parent)
    r = s.export()
    names = [f"b-{x}" for x in [*copper, "F_Mask.gts", "B_Mask.gbs", "F_Silkscreen.gto", "B_Silkscreen.gbo", "Edge_Cuts.gm1", "PTH.drl", "NPTH.drl"]]
    with zipfile.ZipFile(r["zip"]["path"]) as z:
        assert z.namelist() == names == [f["name"] for f in r["zip"]["files"]]  # flat, copper from top to bottom, no paste and no job file
        for i, n in enumerate(copper, 1):
            assert f"TF.FileFunction,Copper,L{i}," in z.read(f"b-{n}").decode()
        holes = z.read("b-PTH.drl").decode()
        assert "\nMETRIC" in holes and "absolute / metric / decimal" in holes
        gerbers = [z.read(n).decode() for n in names if n.endswith(".drl") is False]
        assert all("%FSLAX46Y46*%" in g and "%MOMM*%" in g and "%TF.SameCoordinates,Original*%" in g for g in gerbers) and any("%TO.N," in g for g in gerbers)
        vias = {(round(v.at[0], 3), round(-v.at[1], 3)) for v in load_board(s.path).vias}
        hits = {(float(a), float(b)) for a, b in re.findall(r"^X(-?[\d.]+)Y(-?[\d.]+)", holes, re.M)}
        assert vias and vias <= hits
    after = files(s.path.parent)
    assert {k: after[k] for k in before} == before and [k for k in after if k not in before] == [f"b-emc-gerbers/{r['zip']['name']}"]
    assert re.fullmatch(r"b-\d{8}-\d{6}-[0-9a-f]{8}\.zip", r["zip"]["name"]) and r["board"]["sha1"].startswith(r["zip"]["name"][-12:-4])
    assert r["site"] == "https://jlcdfm.com/" and "Nothing has been uploaded" in r["notice"] and "hand the design to JLCPCB" in r["notice"] and "last filled" in r["pours"]


@kicad
def test_paste_only_when_asked_for(site):
    r = site().export(paste=True)
    assert {"b-F_Paste.gtp", "b-B_Paste.gbp"} <= {f["name"] for f in r["zip"]["files"]}


@kicad
def test_a_shifted_origin_in_the_board_does_not_reach_the_gerbers(site):
    s = site(BOARD4.replace("(setup", "(setup (aux_axis_origin 12 7) (pcbplotparams (useauxorigin yes) (outputdirectory \"mine/\"))", 1))
    assert "(useauxorigin yes)" in s.path.read_text()
    with zipfile.ZipFile(s.export()["zip"]["path"]) as z:
        assert b"SameCoordinates,Original" in z.read("b-F_Cu.gtl")
    assert "(useauxorigin yes)" in s.path.read_text() and not (s.path.parent / "mine").exists()


@kicad
def test_strange_names_and_layers_with_names_of_your_own(site):
    s = site(BOARD4.replace('(4 "In1.Cu" signal)', '(4 "In1.Cu" signal "L2 (GND)")'), "Büro #3 v1.2 (neu)")
    r = s.export()
    names = [f["name"] for f in r["zip"]["files"]]
    assert "Buro_3_v1_2_neu-In1_Cu.g1" in names and all(re.fullmatch(r"[A-Za-z0-9_-]+\.[a-z0-9]+", n) for n in [*names, r["zip"]["name"]])


@pytest.mark.parametrize("name, says", [("a b", "a_b"), ("--x", "x"), ("板", "board"), ("a - b", "a-b"), ("ok-1_2", "ok-1_2"), ("x" * 200, "x" * 60)])
def test_plain_names(name, says):
    assert fab_export.plain(name) == says


@kicad
def test_a_save_during_the_export_does_not_mix_in(site, monkeypatch):
    s, real = site(), fab_export._cli

    def saving(cli, args, src, out, what):
        s.path.write_text(BOARD)  # two layers only
        return real(cli, args, src, out, what)

    monkeypatch.setattr(fab_export, "_cli", saving)
    r = s.export()
    assert len(r["copper_layers"]) == 4 and any(f["layer"] == "In2.Cu" for f in r["zip"]["files"]) and "saved_since" in codes(r)
    assert r["board"]["sha1"] == hashlib.sha1(BOARD4.encode()).hexdigest()[:16]


@kicad
def test_an_earlier_zip_is_never_replaced(site, monkeypatch):
    s = site()
    monkeypatch.setattr(fab_export.time, "strftime", lambda *a: "20260101-000000")
    a = s.export()["zip"]
    was = Path(a["path"]).read_bytes()
    b = s.export()["zip"]
    assert b["name"] == a["name"].replace(".zip", "-2.zip") and Path(a["path"]).read_bytes() == was and len(list(Path(a["folder"]).iterdir())) == 2


# ---- nothing is kept that is not right ------------------------------------------------------------------------------


@kicad
@pytest.mark.parametrize("spoil", [lambda out: (out / "b-In1_Cu.g1").unlink(), lambda out: (out / "b-NPTH.drl").unlink(),
                                   lambda out: (out / "b-F_Cu.gtl").write_text((out / "b-F_Cu.gtl").read_text().replace("FSLAX46Y46", "FSLAX45Y45"))])
def test_a_wrong_result_is_not_kept(site, monkeypatch, spoil):
    s, real = site(), fab_export._sorted_out
    monkeypatch.setattr(fab_export, "_sorted_out", lambda made, *a: (spoil(made), real(made, *a))[1])
    assert "Nothing was kept" in s.export(422)["detail"] and not fab_export.export_dir(s.path).exists()


def test_a_board_from_a_newer_kicad_is_said_plainly(site, monkeypatch):
    monkeypatch.setattr(drc, "kicad_cli", lambda: "/bin/ls")
    monkeypatch.setattr(drc, "cli_version", lambda: "9.0.1")
    s = site(re.sub(r"\(version \d+\)", "(version 20260206)", BOARD4))
    assert "saved by a newer KiCad" in s.export(422)["detail"] and not fab_export.export_dir(s.path).exists()


def test_without_kicad(site, monkeypatch):
    monkeypatch.setattr(drc, "kicad_cli", lambda: None)
    assert "kicad-cli was not found" in site().export(422)["detail"]


# ---- what it says ----------------------------------------------------------------------------------------------------


@kicad
def test_pours_and_outline(site):
    """The shared board's ground on B.Cu, as it is, lies on the trace seg-2: made without it, it fits."""
    fits = "\n".join(l for l in BOARD.splitlines() if 'uuid "seg-2"' not in l and 'uuid "via-1"' not in l)
    assert not codes(site(fits).export()) & {"pours_missing", "pours_old", "no_outline"} and "pours_old" in codes(site(BOARD).export())
    empty = re.sub(r"\(filled_polygon \(layer \"\w\.Cu\"\) \(pts[^\n]*?\)\)\)", "", fits)
    assert empty.count("filled_polygon") < fits.count("filled_polygon") and "pours_missing" in codes(site(empty).export())
    assert "no_outline" in codes(site(re.sub(r"  \(gr_rect.*Edge\.Cuts.*\n", "", fits)).export())


@kicad
def test_too_big_is_said_and_not_refused(site, monkeypatch):
    monkeypatch.setattr(fab_export, "MAX_ZIP", 1000)
    assert "too_big" in codes(site().export())


def test_the_fab_check_counts_only_for_this_very_file():
    p = Path("/x/b.kicad_pcb")
    say = lambda order, build="j": fab_export.fab_check(order, build, p, "aa")["state"]  # noqa: E731
    at = (p, "aa", ("j", "rules"))
    done = lambda meets, ran=True: {"at": at, "state": "done", "summary": {"ran": ran, "meets": meets, "message": "m"}}  # noqa: E731
    assert [say(done(True)), say(done(False)), say(done(None)), say(done(None, False))] == ["nothing_found", "errors", "incomplete", "failed"]
    assert say({**done(True), "at": (p, "bb", at[2])}) == "not_run" and say({**done(True), "at": (p, "aa", ("other", "rules"))}) == "not_run"
    full = {**done(True), "summary": {"ran": True, "meets": True, "message": fab_rules.unchecked_line(12, None)}}
    assert fab_export.fab_check(full, "j", p, "aa")["message"].endswith("12 published limits that are not checked are listed with the fab check.")  # not "below"
    assert say(None) == "not_run" and say(done(True), "") == "not_chosen" and say({"at": at, "state": "running", "summary": None}) == "running"


@kicad
def test_an_unchecked_board_never_looks_checked(site):
    s = site()
    r = s.export()
    assert "fab_not_checked" in codes(r) and r["fab_check"]["state"] == "not_chosen" and "passed" not in str(r).lower()
    s.build = "j"
    s.order = {**CLEAN, "at": (s.path, r["board"]["sha1"], ("j", "rules"))}
    assert not codes(s.export()) & {"fab_not_checked", "fab_errors"}
    s.order["summary"] = {"ran": True, "meets": False, "message": "3 places are under the limits."}
    assert "3 places are under the limits." in [w["message"] for w in s.export()["warnings"] if w["code"] == "fab_errors"]


# ---- unsaved edits in KiCad ----------------------------------------------------------------------------------------------


@pytest.fixture()
def opened(site, monkeypatch):
    s = site()
    k = Kicad(s.path)
    monkeypatch.setattr(kicad_bridge, "_board_for", lambda path: k)
    monkeypatch.setattr(fab_export, "_written_again", lambda data, project: data)
    monkeypatch.setattr(fab_export, "_told", {})
    return s, k


MOVED = BOARD4.replace("(at 15 25 90)", "(at 15 26 90)")


@kicad
def test_unsaved_edits_are_asked_about_and_can_be_saved_first(opened):
    s, k = opened
    assert MOVED != BOARD4
    k.live = MOVED
    r = s.export()
    assert r["needs"] == "choice" and r["unsaved"]["state"] == "edits" and r["unsaved"]["count"] == 1 and "(15,26)" in r["unsaved"]["lines"][0]
    assert [c["value"] for c in r["choices"]] == ["save", "without"] and not fab_export.export_dir(s.path).exists() and s.path.read_text() == BOARD4
    r = s.export(unsaved="save")
    assert r["done"] and s.path.read_text() == MOVED and r["board"]["sha1"] == hashlib.sha1(MOVED.encode()).hexdigest()[:16] and "unsaved_left_out" not in codes(r)


@kicad
def test_without_them_only_after_that_answer_and_it_is_said(opened):
    s, k = opened
    k.live = MOVED
    r = s.export(unsaved="without")
    assert "unsaved_left_out" in codes(r) and s.path.read_text() == BOARD4


def test_what_cannot_be_told_is_asked_too(opened, monkeypatch):
    s, k = opened
    k.busy = True
    r = s.export()
    assert r["needs"] == "choice" and r["unsaved"]["state"] == "unknown" and r["unsaved"]["count"] is None
    assert s.export(409, unsaved="save")["detail"].startswith("KiCad is busy") and not fab_export.export_dir(s.path).exists()
    k.busy, k.live = False, MOVED
    monkeypatch.setattr(fab_export, "_written_again", lambda data, project: None)
    assert s.export()["unsaved"]["state"] == "unknown"


def test_a_lock_without_an_answer_from_kicad(site):
    s = site()
    s.path.with_name(f"~{s.path.name}.lck").write_text("{}")
    assert s.export()["unsaved"]["state"] == "unknown"


def test_a_refill_that_was_not_saved_counts(opened):
    s, k = opened
    k.live = re.sub(r'(\(filled_polygon \(layer "In1.Cu"\) \(pts \(xy) 0\.5 0\.5', r"\1 0.6 0.5", BOARD4)
    assert k.live != BOARD4 and s.export()["unsaved"]["lines"] == ["~ 1 zone filled again"]


@own_python
def test_how_kicad_writes_a_file_is_no_edit(site, monkeypatch, tmp_path):
    """The file from the fixture is hand-made: KiCad writes nearly every item of it another way."""
    s = site()
    data = s.path.read_bytes()
    k = Kicad(s.path)
    k.live = fab_export._written_again(data, b"{}").decode()
    monkeypatch.setattr(kicad_bridge, "_board_for", lambda path: k)
    assert fab_export._edits(data, k.live.encode(), None) and fab_export.unsaved_edits(s.path, data, b"{}")["state"] == "none"
    moved = k.live.replace("(at 15 25 90)", "(at 15 26 90)")
    k.live, was = moved, k.live
    assert moved != was
    r = fab_export.unsaved_edits(s.path, data, b"{}")
    assert r["state"] == "edits" and r["count"] == 1


# ---- the routes ----------------------------------------------------------------------------------------------------------------


def test_show_only_zips_of_this_board(site, monkeypatch):
    s, ran = site(), []
    monkeypatch.setattr(fab_export.subprocess, "run", lambda a, **k: ran.append(a) or subprocess.CompletedProcess(a, 0))
    d = fab_export.export_dir(s.path)
    d.mkdir()
    (d / "b.zip").write_bytes(b"x")
    (s.path.parent / "other.zip").write_bytes(b"x")
    ask = lambda n: s.web.post("/api/fab/export/show", json={"name": n}).status_code  # noqa: E731
    assert [ask(n) for n in ("../other.zip", "none.zip", "", str(s.path.parent / "other.zip"))] == [404] * 4 and not ran
    assert ask("b.zip") == 200 and ran == [["open", "-R", str(d / "b.zip")]]


def test_the_server_has_both_routes():
    assert {"/api/fab/export", "/api/fab/export/show"} <= {r.path for r in server.app.routes}
