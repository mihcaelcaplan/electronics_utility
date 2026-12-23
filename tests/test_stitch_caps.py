"""Stitching capacitors on board and schematic, on small projects made here and against the real kicad-cli. A schematic that is
open is a lock file; what KiCad does with it (saving its own state, pasting) is played by editing the files."""

from __future__ import annotations

import getpass
import itertools
import json
import re
import socket
import uuid
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import shapely

from emc_advisor import caps_repair, checks, drc, sexpr
from emc_advisor import schematic as sc
from emc_advisor import stitch_caps as caps
from emc_advisor.analysis import analyse, build_context
from emc_advisor.board import load_board
from emc_advisor.drc import DrcUnavailable
from emc_advisor.fixes import NewTrack, NewVia, Placer, design_rules, place_at
from emc_advisor.project import Setup
from emc_advisor.sexpr import QStr, child, children

pytestmark = pytest.mark.skipif(drc.kicad_cli() is None, reason="kicad-cli not installed")
CHOSEN = {"lib_id": "t:C", "value": "100nF", "footprint": "t:C_0402"}
ROOT, SUB, SUB2 = "00000000-0000-4000-8000-0000000a0000", "00000000-0000-4000-8000-0000000b0000", "00000000-0000-4000-8000-0000000b0001"


def u(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _pin(n, y, a):
    return f'(pin passive line (at 0 {y} {a}) (length 2.54) (name "~" (effects (font (size 1.27 1.27)))) (number "{n}" (effects (font (size 1.27 1.27)))))'


def _lib(name, ref, value, body, pins, power="", more=""):
    f = "(effects (font (size 1.27 1.27)))"
    leaf = name.split(":")[1]
    return (f'(symbol "{name}" {power} (exclude_from_sim no) (in_bom yes) (on_board yes) (property "Reference" "{ref}" (at 2.54 1.27 0) {f}) '
            f'(property "Value" "{value}" (at 2.54 -1.27 0) {f}) {more} (symbol "{leaf}_0_1" {body}) (symbol "{leaf}_1_1" {pins}))\n')


def _prop(k, v):
    return f'(property "{k}" "{v}" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))'


BOX = '(rectangle (start -2 2) (end 2 -2) (stroke (width 0.2) (type default)) (fill (type none)))'
C_LIB = _lib("t:C", "C", "100nF", BOX, _pin(1, 3.81, 270) + _pin(2, -3.81, 90),
             more=_prop("Footprint", "t:C_0402") + _prop("Description", "Unpolarized capacitor, 50V") + _prop("SPN", "C123456"))
U_LIB = _lib("t:U", "U", "chip", BOX, _pin(1, 5.08, 270) + _pin(2, -5.08, 90) + _pin(3, 0, 0).replace("(at 0 0 0)", "(at -5.08 0 0)"))
LIBS = C_LIB + U_LIB + "".join(_lib(f"power:{n}", "#PWR", n, "(polyline (pts (xy 0 0) (xy 0 1)) (stroke (width 0) (type default)) (fill (type none)))",
                                    _pin(1, 0, 90).replace("passive", "power_in").replace("(length 2.54)", "(length 0)"), "(power)") for n in ("GND", "+3V3"))


def _sym(n, lib, x, y, refs, value, project="t", more=""):
    f = "(effects (font (size 1.27 1.27)))"
    inst = "".join(f'(path "{p}" (reference "{r}") (unit 1))' for p, r in refs.items())
    return (f'\t(symbol (lib_id "{lib}") (at {x} {y} 0) (unit 1) (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no) (uuid "{u(n)}") '
            f'(property "Reference" "{next(iter(refs.values()))}" (at {x + 3} {y - 1} 0) {f}) (property "Value" "{value}" (at {x + 3} {y + 1} 0) {f}) {more} '
            f'(instances (project "{project}" {inst})))\n')


def _label(n, name, x, y):
    return f'\t(label "{name}" (at {x} {y} 0) (effects (font (size 1.27 1.27)) (justify left bottom)) (uuid "{u(n)}"))\n'


def _circuit(paths: list[str], rail: str) -> str:
    """U1 and U2 share SCLK; C1 sits on the rail. In a sheet used twice the second use has U11, U12 and C11."""
    ref = lambda r: {p: (r if i == 0 else f"{r[0]}1{r[1:]}") for i, p in enumerate(paths)}  # noqa: E731
    pwr = lambda n: {p: f"#PWR{n + 10 * i:03d}" for i, p in enumerate(paths)}  # noqa: E731
    top = lambda n, x, y: _sym(n, "power:+3V3", x, y, pwr(n - 40), "+3V3") if rail == "+3V3" else _label(n, rail, x, y)  # noqa: E731
    out = ""
    for k, (r, x) in enumerate((("U1", 101.6), ("U2", 127.0))):
        out += _sym(10 + k, "t:U", x, 101.6, ref(r), "chip", more=_prop("Footprint", "t:U")) + _label(20 + k, "SCLK", x - 5.08, 101.6)
        out += top(41 + k, x, 96.52) + _sym(51 + k, "power:GND", x, 106.68, pwr(11 + k), "GND")
    out += _sym(12, "t:C", 152.4, 101.6, ref("C1"), "100nF", more=_prop("Footprint", "t:C_0402") + _prop("SPN", "C123456"))
    return out + top(43, 152.4, 97.79) + _sym(53, "power:GND", 152.4, 105.41, pwr(13), "GND")


def _file(uid, body, root=False):
    end = '\t(sheet_instances\n\t\t(path "/"\n\t\t\t(page "1")\n\t\t)\n\t)\n' if root else ""
    return f'(kicad_sch\n\t(version 20250114)\n\t(generator "eeschema")\n\t(generator_version "9.0")\n\t(uuid "{uid}")\n\t(paper "A4")\n\t(lib_symbols\n{LIBS}\t)\n{body}{end}\t(embedded_fonts no)\n)\n'


def _sheet(uid, name, y):
    f = "(effects (font (size 1.27 1.27)))"
    return (f'\t(sheet (at 50.8 {y}) (size 20 15) (stroke (width 0.1) (type solid)) (fill (color 0 0 0 0)) (uuid "{uid}") (property "Sheetname" "{name}" (at 50.8 {y - 1} 0) {f}) '
            f'(property "Sheetfile" "sub.kicad_sch" (at 50.8 {y + 16} 0) {f}) (instances (project "t" (path "/{ROOT}" (page "2")))))\n')


def _board(rail: str, link: str, second: bool) -> str:
    """40 x 30 mm: SCLK goes from the front (over the ground plane) through a via to the back (over the supply plane)."""
    nets = {"GND": 1, rail: 2, "SCLK" if link == "/" else f"{link}SCLK": 3}
    if rail == "+3V3" and link == "/":
        nets = {"GND": 1, "+3V3": 2, "/SCLK": 3}
    elif link == "/":
        nets = {"GND": 1, "/" + rail: 2, "/SCLK": 3}
    name = {v: k for k, v in nets.items()}

    def pad(n, x, y, net, w=0.6):
        return f'(pad "{n}" smd rect (at {x} {y}) (size {w} 0.6) (layers "F.Cu" "F.Mask" "F.Paste") (net {net} "{name[net]}") (pintype "passive") (uuid "{u(900 + int(x * 10) + 40 * net + int(n))}"))'

    f = "(effects (font (size 1 1) (thickness 0.15)))"
    fab = f'(layer "F.Fab") (hide yes)'

    def part(n, fp, ref, value, x, y, pads, yard, path):
        sheet = f'(path "{path}") (sheetname "{link}") (sheetfile "{"t" if link == "/" else "sub"}.kicad_sch")'
        return (f'\t(footprint "t:{fp}"\n\t\t(layer "F.Cu")\n\t\t(uuid "{u(n)}")\n\t\t(at {x} {y})\n\t\t(property "Reference" "{ref}" (at 0 -2 0) {fab} (uuid "{u(n + 1)}") {f})\n'
                f'\t\t(property "Value" "{value}" (at 0 2 0) {fab} (uuid "{u(n + 2)}") {f})\n' + ('\t\t(property "SPN" "C123456" (at 0 0 0) ' + f'{fab} (uuid "{u(n + 3)}") {f})\n' if fp != "U" else "")
                + f'\t\t{sheet}\n\t\t(attr smd)\n\t\t(fp_rect (start -{yard[0]} -{yard[1]}) (end {yard[0]} {yard[1]}) (stroke (width 0.05) (type default)) (fill no) (layer "F.CrtYd") (uuid "{u(n + 4)}"))\n\t\t{pads}\n\t)\n')

    base = f"/{SUB}" if link != "/" else ""
    chip = lambda n: pad(3, 0, 0, 3) + pad(1, 1.2, 0, 2) + pad(2, 2.4, 0, 1)  # noqa: E731
    cap = pad(1, -0.5, 0, 2, 0.5) + pad(2, 0.5, 0, 1, 0.5)

    vias = [((20, 15), 3), ((30, 23), 3)]
    ties = ""
    for k, (x, y, net) in enumerate(((7.2, 15, 2), (8.4, 15, 1), (31.2, 20, 2), (32.4, 20, 1), (32.5, 5, 2), (33.5, 5, 1))):
        end = (x - 0.4 if net == 2 else x + 0.4, y - 1.2)  # every supply pad has a via to its plane
        vias.append((end, net))
        ties += f'\t(segment (start {x} {y}) (end {end[0]:.1f} {end[1]}) (width 0.2) (layer "F.Cu") (net {net}) (uuid "{u(240 + k)}"))\n'

    def pour(n, net, layer):
        gaps = [shapely.Point(at).buffer(0.55).union(shapely.box(at[0] - 0.005, 1, at[0] + 0.005, at[1])) for at, n in vias if n != net]
        hole = " ".join(f"(xy {x:.4f} {y:.4f})" for x, y in shapely.box(1, 1, 39, 29).difference(shapely.union_all(gaps)).exterior.coords[:-1])
        return (f'\t(zone\n\t\t(net {net})\n\t\t(net_name "{name[net]}")\n\t\t(layer "{layer}")\n\t\t(uuid "{u(n)}")\n\t\t(hatch edge 0.5)\n\t\t(connect_pads yes (clearance 0.2))\n\t\t(min_thickness 0.2)\n'
                f'\t\t(filled_areas_thickness no)\n\t\t(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))\n\t\t(polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                f'\t\t(filled_polygon\n\t\t\t(layer "{layer}")\n\t\t\t(pts {hole})\n\t\t)\n\t)\n')

    return ('(kicad_pcb\n\t(version 20241229)\n\t(generator "pcbnew")\n\t(generator_version "9.0")\n\t(general (thickness 1.6))\n\t(paper "A4")\n'
            '\t(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (13 "F.Paste" user) (1 "F.Mask" user) (3 "B.Mask" user) (25 "Edge.Cuts" user) '
            '(31 "F.CrtYd" user) (35 "F.Fab" user))\n\t(setup (pad_to_mask_clearance 0))\n\t(net 0 "")\n' + "".join(f'\t(net {i} "{n}")\n' for n, i in nets.items())
            + part(100, "U", "U1", "chip", 6, 15, chip(1), (3, 1), f"{base}/{u(10)}") + part(110, "U", "U2", "chip", 30, 20, chip(2), (3, 1), f"{base}/{u(11)}")
            + part(120, "C_0402", "C1", "100nF", 33, 5, cap, (0.9, 0.5), f"{base}/{u(12)}")
            + f'\t(gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts") (uuid "{u(200)}"))\n'
            + "".join(f'\t(segment (start {a}) (end {b}) (width 0.2) (layer "{l}") (net 3) (uuid "{u(n)}"))\n' for n, a, b, l in
                      ((210, "6 15", "6 12", "F.Cu"), (211, "6 12", "20 12", "F.Cu"), (212, "20 12", "20 15", "F.Cu"), (213, "20 15", "28 23", "B.Cu"), (214, "28 23", "30 23", "B.Cu"), (215, "30 23", "30 20", "F.Cu")))
            + ties + "".join(f'\t(via (at {x:.1f} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {n}) (uuid "{u(220 + k)}"))\n' for k, ((x, y), n) in enumerate(vias))
            + pour(230, 1, "In1.Cu") + pour(231, 2, "In2.Cu") + ")\n")


@pytest.fixture()
def project(tmp_path):
    def go(kind="flat", rail="+3V3", extra=""):
        """``kind``: "flat", "hier" (everything on a sheet below the root) or "twice" (that sheet used two times)."""
        d = tmp_path / "proj"
        d.mkdir()
        b, link = d / "t.kicad_pcb", "/" if kind == "flat" else "/Digital/"
        if kind == "flat":
            b.with_suffix(".kicad_sch").write_text(_file(ROOT, _circuit([f"/{ROOT}"], rail) + extra, True))
        else:
            uses = [SUB, SUB2][: 2 if kind == "twice" else 1]
            b.with_suffix(".kicad_sch").write_text(_file(ROOT, "".join(_sheet(s, n, 50.8 + 40 * i) for i, (s, n) in enumerate(zip(uses, ("Digital", "Copy")))) + extra, True))
            (d / "sub.kicad_sch").write_text(_file("00000000-0000-4000-8000-0000000c0000", _circuit([f"/{ROOT}/{s}" for s in uses], rail)))
        b.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {"rules": {"min_clearance": 0.15}}}}))
        b.write_text(_board(rail if rail == "+3V3" or link == "/" else link + rail, link, kind == "twice"))
        (d / "lib.kicad_sym").write_text(f'(kicad_symbol_lib (version 20241209) (generator "t")\n{C_LIB.replace("t:C", "C", 1)})\n')
        (d / "sym-lib-table").write_text('(sym_lib_table\n  (version 7)\n  (lib (name "t")(type "KiCad")(uri "${KIPRJMOD}/lib.kicad_sym")(options "")(descr ""))\n)\n')
        return b
    return go


def setup(b) -> Setup:
    s = Setup()
    s.parts = {"stitch_cap": dict(CHOSEN)}
    return s


def lock(b: Path, host=None, user=None) -> Path:
    p = b.with_name(f"~{b.stem}.kicad_sch.lck")
    p.write_text(json.dumps({"hostname": host or socket.gethostname(), "username": user or getpass.getuser()}))
    return p


@pytest.fixture(autouse=True)
def same_ids(monkeypatch):
    """New ids count up from the same number in every test. What KiCad said about a file is kept by its content (``caps._once``), so
    tests that come to the same files share its runs."""
    n = itertools.count(1)
    monkeypatch.setattr(caps, "KEPT", 1000)
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=0x9000_0000_0000_4000_8000_0000_0000_0000 + next(n)))


@pytest.fixture()
def nothing_kept(monkeypatch):
    monkeypatch.setattr(caps, "_MEMO", type(caps._MEMO)())
    monkeypatch.setattr(drc, "_CACHE", {})


@pytest.fixture(autouse=True)
def running(monkeypatch):
    """Whether a KiCad runs is what the test says, not what this computer does."""
    is_on = {"kicad": True}
    monkeypatch.setattr(sc, "kicad_running", lambda: is_on["kicad"])
    return is_on


def go(b, **kw):
    state = caps.new_state()
    return state, caps.accept(b, setup(b), state, **kw)


def netlist(b) -> sc.Netlist:
    return caps._netlist(sc.Schematic(b))


def linked(b, ref):
    """The reference and link of the footprint that has this reference."""
    for fp in children(sexpr.parse(b.read_text()), "footprint"):
        if sc.props(fp)["Reference"] == ref:
            return str(sexpr.value(fp, "path"))
    return None


def files(b) -> dict:
    return {f.name: f.read_bytes() for f in b.parent.iterdir() if f.suffix in (".kicad_sch", ".kicad_pcb")}


def only_added(old: str, new: str) -> bool:
    lines = iter(new.splitlines())
    return all(line in lines for line in old.splitlines())


def paste(file: Path, clip: str, path: str, keep_ids=True, refs: dict | None = None, at=(0, 60)) -> None:
    """What Paste of KiCad 9.0.1 does: new ids for everything but the symbols, and for those too when their reference is taken."""
    tree = sexpr.parse(f"(x {clip})")
    text = ""
    for n in tree[1:]:
        if n[0] == "lib_symbols":
            continue
        n = deepcopy(n)
        sc.shift(n, *at)
        if n[0] != "symbol" or not keep_ids or not sc.ident(n):
            child(n, "uuid")[1] = QStr(sc.new_id())
        if n[0] == "symbol":
            p = child(child(child(n, "instances"), "project"), "path")
            assert p[1] == ""
            p[1] = QStr(path)
            if new := (refs or {}).get(str(child(p, "reference")[1])):
                child(p, "reference")[1] = QStr(new)
                next(x for x in children(n, "property") if x[1] == "Reference")[2] = QStr(new)
        text += sc.dump(n, 1)
    t = file.read_text()
    i = 1 + min(x for x in (t.find("\n\t(sheet_instances"), t.find("\n\t(embedded_fonts")) if x > 0)
    file.write_text(t[:i] + text + t[i:])


# ---- written at once ---------------------------------------------------------------------------------------


def test_flat_both_files(project):
    b = project()
    before = files(b)
    state, r = go(b)
    assert r["status"] == "written" and len(r["caps"]) == 1, r
    c = r["caps"][0]
    assert c["ref"] == "C2" and c["path"] == f"/{c['symbol']}" == linked(b, "C2")
    net = netlist(b)
    assert net.of("C2") == {"1": "+3V3", "2": "GND"}
    assert net.parts["C2"]["fields"]["SPN"] == "C123456" and net.parts["C2"]["footprint"] == "t:C_0402"
    assert only_added(before["t.kicad_sch"].decode(), b.with_suffix(".kicad_sch").read_text())
    assert b.with_suffix(".kicad_sch").read_text().count(sc.HEADING) == 1
    assert len(state["batches"][0]["restore"]) == 2 and all(Path(p).exists() for p in state["batches"][0]["restore"])
    assert caps.sync(b, state)["events"] == []
    assert caps.undo(b, state, state["batches"][0]["id"]) == {"left": [], "notes": []}
    assert files(b) == before


def test_global_nets_go_to_the_root_and_missing_definitions_come_along(project):
    b = project("hier")
    root = b.with_suffix(".kicad_sch")
    root.write_text(root.read_text().replace(LIBS, ""))
    before = files(b)
    state, r = go(b)
    assert r["status"] == "written" and r["caps"][0]["sheet"] == f"/{ROOT}"
    assert files(b)["sub.kicad_sch"] == before["sub.kicad_sch"]
    assert set(sc.Schematic(b).sheets[root].libs) == {"t:C", "power:+3V3", "power:GND"}
    caps.undo(b, state, state["batches"][0]["id"])
    assert root.read_text().replace("(lib_symbols)", "") == re.sub(r"\(lib_symbols\s*\)", "", before["t.kicad_sch"].decode())


def test_a_local_net_stays_on_its_sheet(project):
    b = project("hier", rail="VDD_3V3")
    before = files(b)
    _, r = go(b)
    assert r["status"] == "written", r
    assert r["caps"][0]["sheet"] == f"/{ROOT}/{SUB}" and linked(b, "C2") == f"/{SUB}/{r['caps'][0]['symbol']}"
    assert files(b)["t.kicad_sch"] == before["t.kicad_sch"]
    assert netlist(b).of("C2") == {"1": "/Digital/VDD_3V3", "2": "GND"}


def test_a_sheet_used_twice_is_not_written(project):
    b = project("twice", rail="VDD_3V3")
    before = files(b)
    _, r = go(b)
    assert r["status"] == "nothing" and "used 2 times" in r["refused"][0]["reason"]
    assert files(b) == before


def test_two_grounds_are_not_joined(project):
    b = project(rail="GNDA")
    before = files(b)
    _, r = go(b)
    assert r["status"] == "nothing" and r["refused"], r
    assert files(b) == before


def test_a_full_sheet_says_so(project):
    b = project(extra=f'\t(rectangle (start 5 5) (end 290 200) (stroke (width 0) (type default)) (fill (type none)) (uuid "{u(300)}"))\n')
    before = files(b)
    _, r = go(b)
    assert r["status"] == "nothing" and "no free space" in r["refused"][0]["reason"]
    assert files(b) == before


def test_missing_library(project):
    b = project()
    (b.parent / "lib.kicad_sym").unlink()
    assert go(b)[1]["status"] == "written"  # the schematic holds a copy of the symbol
    s = setup(b)
    s.parts["stitch_cap"]["lib_id"] = "gone:C"
    with pytest.raises(sc.SchematicRefused, match="neither in its library nor"):
        caps.accept(b, s, caps.new_state())
    s.parts = {}
    with pytest.raises(caps.Refused, match="pick a stitching capacitor"):
        caps.accept(b, s, caps.new_state())


def test_a_polarised_part_is_refused(project):
    b = project()
    f = b.parent / "lib.kicad_sym"
    f.write_text(f.read_text().replace("Unpolarized capacitor", "Polarized capacitor"))
    with pytest.raises(sc.SchematicRefused, match="polarised"):
        go(b)


def test_unchecked_is_not_written(project, monkeypatch, nothing_kept):
    b = project()
    before, real = files(b), caps._cli

    def fail(args, *a, **k):
        if "erc" in args:
            raise DrcUnavailable("KiCad failed")
        real(args, *a, **k)

    monkeypatch.setattr(caps, "_cli", fail)
    state = caps.new_state()
    with pytest.raises(DrcUnavailable):
        caps.accept(b, setup(b), state)
    assert files(b) == before and state == caps.new_state()


def test_both_files_or_neither(project, monkeypatch):
    b = project()
    before, real = files(b), caps.atomic_write

    def fail(path, text):
        if path.suffix == ".kicad_sch":
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(caps, "atomic_write", fail)
    state = caps.new_state()
    with pytest.raises(caps.Refused, match="disk full"):
        caps.accept(b, setup(b), state)
    assert files(b) == before and not state["caps"]


def test_a_wrong_connection_does_not_pass(project, monkeypatch):
    b = project()
    before, real = files(b), caps._where
    monkeypatch.setattr(caps, "_where", lambda s, n, nets: [(p, w[::-1]) for p, w in real(s, n, nets)])
    with pytest.raises(caps.Refused, match="connected to"):
        go(b)
    assert files(b) == before


def test_changed_since_the_plan_is_planned_again(project):
    b = project()
    p = caps.plan(b, setup(b))
    root = b.with_suffix(".kicad_sch")
    root.write_text(root.read_text().replace('"C1"', '"C7"'))
    b.write_text(b.read_text().replace('"C1"', '"C7"'))
    _, r = go(b, plan_=p)
    assert r["caps"][0]["ref"] == "C8"


def test_no_capacitor_between_supplies_that_share_no_ground(project):
    """The finding then only says to keep the signal over one plane, so there is no button for it either."""
    b = project()
    for f in b.parent.iterdir():
        if f.suffix in (".kicad_pcb", ".kicad_sch"):
            f.write_text(f.read_text().replace("GND", "+5V"))
    _, r = go(b, between={r["finding"] for r in caps.plan(b, setup(b)).refused})
    assert r["status"] == "nothing" and all("choice" not in x for x in r["refused"])


def test_between_two_supplies_only_when_asked(project, monkeypatch):
    monkeypatch.setattr(checks, "_shared_grounds", lambda ctx, supplies: ["GND"])
    b = project()
    for f in b.parent.iterdir():
        if f.suffix in (".kicad_pcb", ".kicad_sch"):
            f.write_text(f.read_text().replace("GND", "+5V"))
    before = files(b)
    _, r = go(b)
    no = r["refused"][0]
    assert r["status"] == "nothing" and no["choice"] == "between_supplies" and "reroute" in no["reason"] and files(b) == before
    _, r = go(b, between={no["finding"]})
    assert r["status"] == "written" and any("as you asked" in n for n in r["notes"])
    assert set(netlist(b).of("C2").values()) == {"+3V3", "+5V"}


def _offer(b, s=None):
    res = analyse(b, s or setup(b))[1]
    assert res["errors"] == []
    return res, {f["id"]: f["stitch_cap"] for f in res["findings"] if "stitch_cap" in f}


def test_the_finding_says_what_can_be_offered(project, monkeypatch):
    monkeypatch.setattr(checks, "_shared_grounds", lambda ctx, supplies: ["GND"])
    b = project()
    res, of = _offer(b)
    p = caps.plan(b, setup(b))
    assert of == {i: {"nets": [["+3V3", "GND"]], "refused": []} for c in p.fixes for i in c.to_dict()["findings"]} and of
    without, none = _offer(b, Setup())  # no part picked: nothing is different
    assert none == {}
    for f in res["findings"]:
        f.pop("stitch_cap", None)
    assert json.dumps(res["findings"], default=str) == json.dumps(without["findings"], default=str)
    b.write_text(b.read_text().replace("GND", "+5V"))
    (o,) = _offer(b)[1].values()
    assert o["nets"] == [] and [r["choice"] for r in o["refused"]] == ["between_supplies"]


def test_the_batch_and_the_capacitor_keep_clear_of_each_other(project):
    b = project()
    (c,) = caps.plan(b, setup(b)).fixes
    x, y = c.at
    for other in (NewVia((x, y), 0.6, 0.3, "/SCLK", ("F.Cu", "B.Cu")), NewTrack((x - 1, y), (x + 1, y), 0.2, "B.Cu" if c.side == "B" else "F.Cu", "/SCLK")):
        p = caps.plan(b, setup(b), taken=[other])
        assert all(q.at != c.at for q in p.fixes) and (p.fixes or p.refused)
    go(b)
    ctx = build_context(load_board(b), setup(b))[0]
    placer = Placer(ctx, design_rules(ctx.board))
    pads = [q for f in ctx.board.footprints if f.ref == "C2" for q in f.pads]
    assert len(pads) == 2
    for q in pads:
        assert place_at(placer, q.at, "GND" if q.net != "GND" else "+3V3", placer.cu, [(0.6, 0.3)], []) is None


def test_what_it_would_change_is_what_it_changes(project):
    b = project()
    s, p = setup(b), caps.plan(b, setup(b))
    told = analyse(b, s, board=caps._with(p.base, p.part, p.fixes), fixes=False)[1]
    caps.accept(b, s, caps.new_state(), plan_=p)
    now = analyse(b, s, fixes=False)[1]
    said = lambda r: sorted((f["check"], f["key"], round(f["metric_value"], 2)) for f in r["findings"])  # noqa: E731
    assert said(told) == said(now)


ROW = {"check": "return_gap", "title": "LRCK crosses a gap in its reference plane", "nets": ["/SCLK"], "unit": "mm", "metric": "length over a gap", "before": None, "after": 0.254, "bbox": [0, 0, 1, 1]}


def test_a_spot_that_makes_nothing_worse_is_preferred(project, monkeypatch):
    b = project()
    (first,) = caps.plan(b, setup(b)).fixes
    asked = []

    def worse(before, after, bad=1):
        asked.append(1)
        return [ROW] if len(asked) <= bad else []
    monkeypatch.setattr(caps, "made_worse", worse)
    (f,) = caps.plan(b, setup(b)).fixes
    assert f.at != first.at or f.vias[0].at != first.vias[0].at
    assert f.worse == [] and len(asked) == 2 and f.serves == first.serves
    asked.clear()
    monkeypatch.setattr(caps, "made_worse", lambda x, y: worse(x, y, 99))
    p = caps.plan(b, setup(b))
    (f,) = p.fixes
    assert f.at == first.at and len(asked) <= 1 + caps.TRIED
    assert f.to_dict()["notes"][0] == f.to_dict()["worse"][0] == "SCLK then crosses a 0.25 mm gap in its plane"
    asked.clear()  # what was shown is not looked at again, and is said once more afterwards
    r = caps.accept(b, setup(b), caps.new_state(), plan_=caps.plan(b, setup(b), again=p, keep=p.fixes))
    assert not asked and r["notes"][0] == f.worse[0] and r["caps"][0]["at"] == list(first.at)


@pytest.mark.parametrize("row, text", [
    ({"before": 0.2}, "SCLK then crosses 0.25 mm of gaps in its plane instead of 0.20 mm"),
    ({"check": "edge_decap", "metric": "length near an edge", "title": "LRCK runs 23.8 mm within 2 mm of the board edge", "before": 23.0, "after": 23.8},
     "SCLK then runs 23.8 mm along the board edge instead of 23.0 mm"),
    ({"check": "edge_decap", "metric": "length near an edge", "title": "LRCK runs 3.9 mm along the edge of its reference plane", "before": 2.4, "after": 3.9},
     "SCLK then runs 3.9 mm along the edge of its plane instead of 2.4 mm"),
    ({"check": "hot_loop", "title": "The loop of U1 is large", "refs": ["U1", "C1"], "metric": "hot-loop length", "before": 10.0, "after": 12.5}, "U1: hot-loop length then 12.5 mm instead of 10.0 mm"),
    ({"check": "switch_node", "title": "Switch node SW: 113 mm²", "metric": "switch-node copper area", "unit": "mm²", "before": 110.0, "after": 113.0}, "SCLK: switch-node copper area then 113 mm² instead of 110 mm²"),
    ({"check": "hot_loop", "title": "The loop of U1 is large", "before": 5.0, "after": 6.0, "judged_by": "severity"}, "then reported as worse: The loop of U1 is large"),
    ({"check": "hot_loop", "title": "The loop of U1 is large"}, "then reported as new: The loop of U1 is large")])
def test_what_gets_worse_in_words(project, row, text):
    ctx = build_context(load_board(project()), Setup())[0]
    assert caps._in_words(ctx, ROW | row) == text


def test_a_place_kicad_turns_down_is_replaced(project, monkeypatch):
    b = project()
    real, seen = caps._rules_broken, []

    def once(board, text, build, own):
        seen.append(own[0]["at"])
        return ({0: "too close"}, []) if len(seen) == 1 else real(board, text, build, own)

    monkeypatch.setattr(caps, "_rules_broken", once)
    _, r = go(b)
    assert r["status"] == "written" and len(seen) == 2 and tuple(r["caps"][0]["at"]) == tuple(seen[1]) != tuple(seen[0])


def test_the_quick_comparison_finds_what_the_whole_one_does(project):
    b = project()
    sch = sc.Schematic(b)
    text = b.read_text().replace(f'(path "/{u(12)}") ', "").replace('"U1"', '"U9"').replace('(property "Value" "chip"', '(property "Value" "other"')
    text = text.replace('(net 2 "+3V3") (pintype', '(net 1 "GND") (pintype', 1)
    whole = caps._report("all", ["pcb", "drc", "--schematic-parity"], lambda d: caps._copy_project(sch, d, text, {}).with_name(b.name), lambda j: j["schematic_parity"])
    key = lambda vs: sorted(json.dumps(v, sort_keys=True) for v in vs)  # noqa: E731
    assert len({v["type"] for v in whole}) >= 3 and key(caps._parity(sch, text, {})) == key(whole)


# ---- the print ---------------------------------------------------------------------------------------------------


def _printed(at=(10, 10), turn=90):
    return sexpr.parse(f'(footprint "t:C" (layer "F.Cu") (at {at[0]} {at[1]} {turn}) (property "Reference" "C12" (at 0 -1.5 {turn}) (layer "F.SilkS") '
                       '(effects (font (size 1 1) (thickness 0.15)))))')


def test_the_reference_goes_where_there_is_room():
    walls = [shapely.box(8, 5, 12, 11), shapely.box(5, 9, 9, 15)]
    silk, fp = caps.Silk(walls[:1], walls[1:]), _printed()
    assert caps.place_reference(fp, silk, "F", shapely.box(0, 0, 30, 30))
    at = child(next(iter(children(fp, "property"))), "at")
    x, y = caps._rot(float(at[1]), float(at[2]), 90)
    room = caps._glyphs("C12", next(iter(children(fp, "property"))), (10 + x, 10 + y), float(at[3]))
    assert all(room.distance(w) >= 0.149 for w in walls) and silk.print[-1].equals_exact(room, 1e-3)
    assert not sc._hidden(next(iter(children(fp, "property"))))


def test_without_room_the_reference_is_hidden():
    fp = _printed()
    assert not caps.place_reference(fp, caps.Silk([shapely.box(0, 0, 30, 30)]), "F", None)
    assert sc._hidden(next(iter(children(fp, "property"))))


def test_new_print_brings_no_warning(project):
    """The reference would land on the via and the chip: KiCad has nothing to say about where it went."""
    b = project()
    text = b.read_text().replace('(25 "Edge.Cuts" user)', '(5 "F.SilkS" user) (25 "Edge.Cuts" user)')
    i = text.index('(property "Reference" "C1"')
    b.write_text(text[:i] + text[i:].replace('(layer "F.Fab") (hide yes)', '(layer "F.SilkS")', 1))
    _, r = go(b)
    assert r["status"] == "written" and r["notes"] == [], r["notes"]
    fp = next(f for f in children(sexpr.parse(b.read_text()), "footprint") if sc.props(f)["Reference"] == "C2")
    assert not sc._hidden(next(p for p in children(fp, "property") if p[1] == "Reference"))


# ---- the schematic is open -----------------------------------------------------------------------------------


def test_open_while_accepting_then_closed(project):
    b = project()
    root, before = b.with_suffix(".kicad_sch"), files(b)
    lk = lock(b)
    state, r = go(b)
    assert r["status"] == "waiting" and root.read_bytes() == before["t.kicad_sch"]
    assert linked(b, "C2") == r["caps"][0]["path"]
    assert r["message"].endswith("C2 waits for the main sheet: paste it there and save, or save and close the schematic and the tool adds it.")
    assert list(r["clipboard"]) == ["/"] and "C123456" in r["clipboard"]["/"] and sc.HEADING in r["clipboard"]["/"]
    assert caps.sync(b, state)["events"] == [] and root.read_bytes() == before["t.kicad_sch"]
    lk.unlink()
    assert [e["kind"] for e in caps.sync(b, state)["events"]] == ["written"]
    assert netlist(b).parts["C2"]["path"] == [linked(b, "C2")]
    assert caps.sync(b, state) == {"state": "closed", "events": [], "line": ""}
    caps.undo(b, state, state["batches"][0]["id"])
    assert files(b) == before


def test_changed_and_reference_taken_meanwhile(project):
    b = project()
    root = b.with_suffix(".kicad_sch")
    lk = lock(b)
    state, _ = go(b)
    taken = _sym(400, "t:C", 20.32, 25.4, {f"/{ROOT}": "C2"}, "1uF", more=_prop("Footprint", "t:C_0402"))
    root.write_text(root.read_text().replace("\t(sheet_instances", taken + "\t(sheet_instances"))
    lk.unlink()
    r = caps.sync(b, state)
    assert [e["kind"] for e in r["events"]] == ["written"], r
    c = state["caps"][0]
    assert c["ref"] == "C3" and linked(b, "C3") == c["path"] and linked(b, "C2") is None
    assert netlist(b).parts["C2"]["value"] == "1uF" and netlist(b).of("C3") == {"1": "+3V3", "2": "GND"}


@pytest.mark.parametrize("keep_ids", [True, False])
def test_pasted_and_saved(project, keep_ids):
    b = project()
    lk = lock(b)
    state, r = go(b)
    paste(b.with_suffix(".kicad_sch"), r["clipboard"]["/"], f"/{ROOT}", keep_ids)
    s = caps.sync(b, state)
    assert s["events"][0]["kind"] == "pasted" and s["line"] == ""
    assert linked(b, "C2") == state["caps"][0]["path"] == netlist(b).parts["C2"]["path"][0]
    lk.unlink()
    text = b.with_suffix(".kicad_sch").read_text()
    assert caps.sync(b, state)["events"] == [] and b.with_suffix(".kicad_sch").read_text() == text  # not a second time
    caps.undo(b, state, state["batches"][0]["id"])
    assert set(netlist(b).parts) == {"U1", "U2", "C1"} and sc.HEADING not in b.with_suffix(".kicad_sch").read_text()


def test_pasted_and_renumbered(project):
    b = project()
    root = b.with_suffix(".kicad_sch")
    lock(b)
    state, r = go(b)
    taken = _sym(400, "t:C", 20.32, 25.4, {f"/{ROOT}": "C2"}, "1uF", more=_prop("Footprint", "t:C_0402"))
    root.write_text(root.read_text().replace("\t(sheet_instances", taken + "\t(sheet_instances"))
    paste(root, r["clipboard"]["/"], f"/{ROOT}", False, {"C2": "C5"})
    kinds = [e["kind"] for e in caps.sync(b, state)["events"]]
    assert kinds == ["pasted", "relinked"] and state["caps"][0]["ref"] == "C5"
    assert linked(b, "C5") == netlist(b).parts["C5"]["path"][0]


def test_pasted_but_not_saved_then_closed(project):
    b = project()
    lk = lock(b)
    state, _ = go(b)
    assert caps.sync(b, state)["line"]  # nothing of the paste is in the file
    lk.unlink()  # closed without saving
    assert [e["kind"] for e in caps.sync(b, state)["events"]] == ["written"]


def test_pasted_twice_is_told(project):
    b = project()
    lock(b)
    state, r = go(b)
    paste(b.with_suffix(".kicad_sch"), r["clipboard"]["/"], f"/{ROOT}")
    paste(b.with_suffix(".kicad_sch"), r["clipboard"]["/"], f"/{ROOT}", False, {"C2": "C3"}, at=(0, 110))
    ev = caps.sync(b, state)["events"]
    assert [e["kind"] for e in ev] == ["pasted", "twice"] and "C3" in ev[1]["text"]


def _wrong(project):
    """Pasted on the main sheet, where its label means nothing: (board, state, the capacitor, the root as it was, as pasted)."""
    b = project("hier", rail="VDD_3V3")
    lk = lock(b)
    state, r = go(b)
    assert list(r["clipboard"]) == ["/Digital/"] and "sheet Digital" in r["message"] and "sheet Digital" in r["paste_help"]
    root = b.with_suffix(".kicad_sch")
    root.write_text(root.read_text().replace("(lib_symbols\n" + LIBS + "\t)", "(lib_symbols)"))  # KiCad keeps no definition that the sheet does not use
    clean = root.read_text()
    paste(root, r["clipboard"]["/Digital/"], f"/{ROOT}")
    root.write_text(root.read_text().replace("(lib_symbols)", "(lib_symbols\n" + C_LIB + LIBS[LIBS.index('(symbol "power:GND"'):LIBS.index('(symbol "power:+3V3"')] + "\t)", 1))  # they come with the paste
    return SimpleNamespace(b=b, state=state, c=state["caps"][0], root=root, clean=clean, pasted=root.read_text(), lock=lk, clip=r["clipboard"]["/Digital/"])


def test_pasted_on_the_wrong_sheet(project):
    x = _wrong(project)
    (e,) = caps.sync(x.b, x.state)["events"]
    assert e["kind"] == "wrong_sheet" and e["text"] == "C2 is on the main sheet, it belongs on sheet Digital" and (x.c["note"]["sheet_now"], x.c["note"]["sheet"]) == ("/", "/Digital/")
    board = x.b.read_bytes()
    x.lock.unlink()
    assert [e["kind"] for e in caps.sync(x.b, x.state)["events"]] == ["wrong_sheet"] and x.b.read_bytes() == board and x.root.read_text() == x.pasted  # nothing unasked, and no relink
    x.root.write_text(x.clean)
    assert [e["kind"] for e in caps.sync(x.b, x.state)["events"]] == ["written"] and "note" not in x.c


def test_moved_to_its_sheet_in_one_step(project):
    x = _wrong(project)
    sub, first = x.b.parent / "sub.kicad_sch", (x.b.parent / "sub.kicad_sch").read_text()
    caps.sync(x.b, x.state)
    x.c["wish"] = "move"
    caps.sync(x.b, x.state)
    assert x.root.read_text() == x.pasted and x.c["status"] == "waiting"  # the schematic is open
    x.lock.unlink()
    assert [e["kind"] for e in caps.sync(x.b, x.state)["events"]][-1] == "moved"
    assert x.root.read_text() == x.clean and x.c["status"] == "written" and not {"wish", "note", "misplaced"} & set(x.c)
    assert netlist(x.b).of("C2") == {"1": "/Digital/VDD_3V3", "2": "GND"} and linked(x.b, "C2") == x.c["path"]
    caps.undo(x.b, x.state, x.state["batches"][0]["id"])
    assert sub.read_text() == first and x.root.read_text() == x.clean


@pytest.mark.parametrize("what", ["a wire", "a moved label", "a turned symbol"])
def test_what_does_not_surely_belong_to_the_paste_is_not_touched(project, what):
    x = _wrong(project)
    caps.sync(x.b, x.state)
    x.lock.unlink()
    tree = sexpr.parse(x.root.read_text())
    sym = next(s for s in children(tree, "symbol") if sc.ident(s) == x.c["symbol"])
    lab = next(n for n in children(tree, "label") if str(n[1]) == "VDD_3V3")
    at = child(lab, "at")
    if what == "a wire":
        text = x.pasted.replace("\t(sheet_instances", f"\t(wire (pts (xy {at[1]} {at[2]}) (xy {float(at[1]) + 20} {at[2]})) (stroke (width 0) (type default)) (uuid \"{u(990)}\"))\n\t(sheet_instances", 1)
    elif what == "a moved label":
        i = x.pasted.index('(label "VDD_3V3"')
        text = x.pasted[:i] + x.pasted[i:].replace(f"(at {at[1]} {at[2]}", f"(at {float(at[1]) + 2.54:g} {at[2]}", 1)
    else:
        i = x.pasted.rindex("(symbol", 0, x.pasted.index(x.c["symbol"]))
        a = child(sym, "at")
        text = x.pasted[:i] + x.pasted[i:].replace(f"(at {a[1]} {a[2]} {a[3]})", f"(at {a[1]} {a[2]} 90)", 1)
    assert text != x.pasted
    x.root.write_text(text)
    before = files(x.b)
    x.c["wish"] = "move"
    e = caps.sync(x.b, x.state)["events"][-1]
    assert e["kind"] == "problem" and "nothing was changed" in e["text"] and "belongs to the paste" in e["text"] and files(x.b) == before and "wish" not in x.c and x.c["note"]["kind"] == "wrong_sheet"


def test_pasted_wrongly_and_then_rightly(project):
    x = _wrong(project)
    caps.sync(x.b, x.state)
    paste(x.b.parent / "sub.kicad_sch", x.clip, x.c["sheet"], keep_ids=False, refs={"C2": "C3"})
    ev = caps.sync(x.b, x.state)["events"]
    assert [e["kind"] for e in ev] == ["pasted", "wrong_sheet", "relinked"] and x.c["ref"] == "C3" and x.c["status"] == "written" and x.c["note"]["copy"] and "second copy" in x.c["note"]["text"]
    assert linked(x.b, "C3") == x.c["path"]
    right = (x.b.parent / "sub.kicad_sch").read_text()
    x.lock.unlink()
    x.c["wish"] = "move"
    caps.sync(x.b, x.state)
    assert x.root.read_text() == x.clean and (x.b.parent / "sub.kicad_sch").read_text() == right and not {"stray", "note", "wish"} & set(x.c)


# ---- deleted on the board ----------------------------------------------------------------------------------------


def _delete(b, c, all_of_it=True) -> None:
    text = b.read_text()
    text = sc._cut(text, *caps._footprint_span(text, c["footprint"]))
    b.write_text(caps.remove_items(text, list(c["on_board"]["items"]), None)[0] if all_of_it else text)


def test_deleted_on_the_board_is_asked_about_and_lasts(project):
    b = project()
    state, r = go(b)
    c, sheets = state["caps"][0], b.with_suffix(".kicad_sch").read_bytes()
    _delete(b, c)
    (e,) = caps.sync(b, state)["events"]
    assert e["kind"] == "off_board" and "still in the schematic" in e["text"] and "Update PCB from Schematic" in e["text"] and c["status"] == "off_board"
    assert caps.sync(b, state)["events"] == [] and c["note"]["kind"] == "off_board" and b.with_suffix(".kicad_sch").read_bytes() == sheets  # never by itself


def test_the_symbols_go_too_when_asked(project):
    b = project()
    old = b.with_suffix(".kicad_sch").read_bytes()
    state, _ = go(b)
    c = state["caps"][0]
    _delete(b, c)
    board = b.read_bytes()
    lk = lock(b)
    c["wish"] = "drop_symbols"
    caps.sync(b, state)
    assert c["status"] == "off_board" and "C2" in netlist(b).parts  # it waits
    lk.unlink()
    assert [e["kind"] for e in caps.sync(b, state)["events"]] == ["dropped"]
    assert b.with_suffix(".kicad_sch").read_bytes() == old and b.read_bytes() == board and c["status"] == "removed" and state["batches"][0]["undone"]


def test_what_is_left_of_them_on_the_board_is_said(project):
    b = project()
    state, _ = go(b)
    c = state["caps"][0]
    _delete(b, c, all_of_it=False)
    caps.sync(b, state)
    c["wish"] = "drop_symbols"
    (e,) = caps.sync(b, state)["events"]
    assert e["kind"] == "dropped" and "still on the board" in e["text"] and not state["batches"][0]["undone"]
    caps.undo(b, state, state["batches"][0]["id"])
    assert not any(u in b.read_text() for u in c["on_board"]["items"])


@pytest.mark.parametrize("all_of_it", [True, False])
def test_put_back_where_it_was(project, all_of_it):
    b = project()
    start = files(b)
    state, _ = go(b)
    c, whole, sheets = state["caps"][0], b.read_text(), b.with_suffix(".kicad_sch").read_bytes()
    _delete(b, c, all_of_it)
    caps.sync(b, state)
    caps_repair.put_back(b, state, ["C2"])
    now = b.read_text()
    assert c["status"] == "written" and "note" not in c and linked(b, "C2") == c["path"] and b.with_suffix(".kicad_sch").read_bytes() == sheets
    assert sorted(x.strip() for x in now.splitlines() if "uuid" not in x and "members" not in x) == sorted(x.strip() for x in whole.splitlines() if "uuid" not in x and "members" not in x)
    assert caps.sync(b, state)["events"] == []
    caps.undo(b, state, state["batches"][0]["id"])
    assert files(b) == start


def test_not_put_back_where_something_else_is_now(project):
    b = project()
    state, _ = go(b)
    c = state["caps"][0]
    _delete(b, c)
    x, y = c["at"]
    layer = c["on_board"]["side"] + ".Cu"
    t = b.read_text().rstrip()
    b.write_text(t[:-1] + f'\t(segment (start {x - 1} {y}) (end {x + 1} {y}) (width 0.2) (layer "{layer}") (net 1) (uuid "{u(991)}"))\n)\n')
    caps.sync(b, state)
    before = files(b)
    with pytest.raises(caps.Refused, match="KiCad turns them down"):
        caps_repair.put_back(b, state, ["C2"])
    assert files(b) == before and c["status"] == "off_board"


def test_back_by_undo_or_by_update_pcb(project):
    b = project()
    state, _ = go(b)
    c, whole = state["caps"][0], b.read_text()
    _delete(b, c)
    caps.sync(b, state)
    b.write_text(whole)  # Cmd+Z in KiCad
    assert [e["kind"] for e in caps.sync(b, state)["events"]] == ["back"] and c["status"] == "written" and "note" not in c
    b.write_text(whole.replace(c["footprint"], u(992)))  # "Update PCB from Schematic" makes a new footprint
    caps.sync(b, state)
    assert c["footprint"] == u(992) and c["status"] == "written"


def test_an_old_state_saved_over_it(project):
    b = project()
    root = b.with_suffix(".kicad_sch")
    old = root.read_bytes()
    state, _ = go(b)
    root.write_bytes(old)
    ev = caps.sync(b, state)["events"]
    assert [e["kind"] for e in ev] == ["gone"] and "Add again?" in ev[0]["text"]
    assert caps.sync(b, state)["events"] == [] and root.read_bytes() == old  # never unasked
    caps.restore(state, ["C2"])
    assert [e["kind"] for e in caps.sync(b, state)["events"]] == ["written"] and "C2" in netlist(b).parts


def test_deleted_on_purpose(project):
    b = project()
    root = b.with_suffix(".kicad_sch")
    state, r = go(b)
    text, n = sc.remove(root.read_text(), {r["caps"][0]["symbol"]})
    assert n == 1
    root.write_text(text)
    assert [e["kind"] for e in caps.sync(b, state)["events"]] == ["deleted"]
    assert caps.sync(b, state)["events"] == [] and root.read_text() == text


def test_the_link_cut_by_update_pcb_is_repaired(project):
    b = project()
    state, r = go(b)
    c = r["caps"][0]
    b.write_text(b.read_text().replace(f'\t\t(path "{c["path"]}")\n', ""))
    assert linked(b, "C2") == "None"
    assert [e["kind"] for e in caps.sync(b, state)["events"]] == ["relinked"] and linked(b, "C2") == c["path"]


def test_what_cannot_be_looked_at_is_not_written(project, monkeypatch):
    b = project()
    lk = lock(b)
    state, _ = go(b)
    lk.unlink()
    monkeypatch.setattr(caps, "_MEMO", type(caps._MEMO)())
    before = files(b)

    def fail(*a, **k):
        raise DrcUnavailable("KiCad failed")

    monkeypatch.setattr(caps, "_cli", fail)
    ev = caps.sync(b, state)["events"]
    assert [e["kind"] for e in ev] == ["problem"] and "could not be checked" in ev[0]["text"]
    assert files(b) == before and state["caps"][0]["status"] == "waiting"


def test_ended_while_writing(project):
    b = project()
    root, old = b.with_suffix(".kicad_sch"), None
    old = root.read_bytes()
    kept = []
    go(b, save=lambda s: kept.append(json.dumps(s)))
    root.write_bytes(old)  # the board was written, the sheet not yet
    state = json.loads(kept[0])
    assert state["caps"][0]["status"] == "writing"
    assert [e["kind"] for e in caps.sync(b, state)["events"]] == ["written"] and "C2" in netlist(b).parts


# ---- locks ---------------------------------------------------------------------------------------------------


def test_stale_and_foreign_locks(project, running):
    b = project()
    f = [b.with_suffix(".kicad_sch")]
    assert sc.lock_state(f)["state"] == "closed"
    lk = lock(b)
    assert sc.lock_state(f)["state"] == "open"
    running["kicad"] = None
    assert sc.lock_state(f)["state"] == "open"
    running["kicad"] = False
    assert sc.lock_state(f)["state"] == "stale"
    lock(b, host="another-mac")
    assert sc.lock_state(f)["state"] == "open"
    lk.write_text("{")
    assert sc.lock_state(f)["state"] == "open"


def test_a_stale_lock_does_not_hold_it_up(project, running):
    b = project()
    running["kicad"] = False
    lock(b)
    assert go(b)[1]["status"] == "written"


def test_unsaved_work_after_a_crash(project, running):
    b = project()
    left = b.with_name("_autosave-t.kicad_sch")
    left.write_text("x")
    state, r = go(b)
    assert r["status"] == "waiting" and "unsaved changes" in r["message"]
    left.unlink()
    assert [e["kind"] for e in caps.sync(b, state)["events"]] == ["written"]


def test_opened_at_the_last_moment(project):
    """The board is written first; if the schematic is opened during that, both stay as they were."""
    b = project()
    before = files(b)

    def write_board(text):
        b.write_text(text)
        lock(b)

    with pytest.raises(caps.Refused, match="close the schematic"):
        go(b, write_board=write_board)
    assert files(b) == before


@pytest.mark.parametrize("shared", [True, False])
def test_a_layer_change_between_two_supplies_follows_its_finding(tmp_path, monkeypatch, shared):
    from .test_return_path import C4, SCK, make
    from .test_rules import context

    if not shared:
        monkeypatch.setattr(checks, "_shared_grounds", lambda ctx, supplies: [])
    path = make(tmp_path, C4, {"In1.Cu": [("+3V3", [(1, 1, 59, 39)])], "In2.Cu": [("+5V", [(1, 1, 59, 39)])]},
                [("seg", "F.Cu", SCK, (10, 20), (30, 20)), ("via", SCK, (30, 20)), ("seg", "B.Cu", SCK, (30, 20), (50, 20))])
    ctx = context(path)
    found = [f for f in checks.check_return_via(ctx) if f.extra.get("need") == "cap"]
    assert found and all(bool(f.extra["to_ground"]) == shared for f in found)
    (o,) = caps.offers(ctx, found).values()
    assert o["nets"] == [] and [r.get("choice") for r in o["refused"]] == (["between_supplies"] if shared else [None])
    assert ("two capacitors by hand" if shared else "share no ground") in o["refused"][0]["reason"]


# ---- found on 26 public projects -------------------------------------------------------------------------------------


def _pasted_on_a_sheet_used_twice(project):
    """The nets are known everywhere, so it belongs on the main sheet; it was pasted on the sheet that is there two times: one symbol, two references."""
    b = project("twice")
    lk = lock(b)
    state, r = go(b)
    assert list(r["clipboard"]) == ["/"]
    sub = b.parent / "sub.kicad_sch"
    clean = sub.read_text()
    paste(sub, r["clipboard"]["/"], f"/{ROOT}/{SUB}")
    second = f'(path "/{ROOT}/{SUB}"\n\t\t\t\t\t(reference "C12")\n\t\t\t\t\t(unit 1)\n\t\t\t\t)'
    text = sub.read_text()
    assert text.count(second) == 1
    sub.write_text(text.replace(second, second + "\n\t\t\t\t" + second.replace(SUB, SUB2).replace("C12", "C13")))
    return SimpleNamespace(b=b, state=state, c=state["caps"][0], sub=sub, clean=clean, lock=lk)


def test_pasted_on_a_sheet_that_is_used_several_times(project):
    x = _pasted_on_a_sheet_used_twice(project)
    assert {"C12", "C13"} <= set(netlist(x.b).parts)
    (e,) = caps.sync(x.b, x.state)["events"]
    assert e["kind"] == "wrong_sheet" and "used 2 times" in e["text"] and "would exist 2 times (C12, C13)" in e["text"] and "belongs on the main sheet" in e["text"] and "second copy" not in e["text"]
    assert x.c["status"] == "waiting" and "twins" not in x.c
    x.c.update(status="written", twins=[x.c["symbol"]])  # as an earlier version kept it
    assert [e["kind"] for e in caps.sync(x.b, x.state)["events"]] == ["wrong_sheet"] and x.c["status"] == "waiting" and "twins" not in x.c
    x.lock.unlink()
    x.c["wish"] = "move"
    assert [e["kind"] for e in caps.sync(x.b, x.state)["events"]][-1] == "moved"
    assert x.sub.read_text() == x.clean and x.c["status"] == "written" and "C13" not in netlist(x.b).parts
    assert netlist(x.b).of(x.c["ref"]) == {"1": "+3V3", "2": "GND"} and linked(x.b, x.c["ref"]) == x.c["path"]


def test_the_order_of_the_units_in_the_netlist_is_no_change():
    part = lambda path: {"value": "4x33", "footprint": "t:RN", "fields": {}, "path": path}  # noqa: E731
    net = lambda *path: sc.Netlist({"RN12": part(list(path))}, {})  # noqa: E731
    assert caps.netlist_changes(net("/a", "/b", "/c"), net("/c", "/a", "/b"), {}) == []
    assert caps.netlist_changes(net("/a", "/b", "/c"), net("/a", "/b"), {}) == ["RN12 changed"]


def test_each_use_of_a_sheet_has_its_own_unit():
    lib = '(symbol "t:Q" (symbol "Q_1_1" (pin passive line (at -5.08 0 0) (length 0) (name "A") (number "1"))) (symbol "Q_2_1" (pin passive line (at 5.08 0 0) (length 0) (name "B") (number "2"))))'
    inst = "".join(f'(path "/r/{s}" (reference "U1") (unit {n}))' for s, n in (("a", 1), ("b", 2)))
    text = f'(kicad_sch (version 20250114) (lib_symbols {lib}) (symbol (lib_id "t:Q") (at 100 100 0) (unit 1) (uuid "s") (instances (project "t" {inst}))))'
    sheet = sc.Sheet(Path("x"), text.encode())
    sch = object.__new__(sc.Schematic)
    pins = lambda s: {w for g in sch._clusters(sc.Place(f"/r/{s}", s, sheet))[1].values() for w in g}  # noqa: E731
    assert pins("a") == {("pin", "U1\x001")} and pins("b") == {("pin", "U1\x002")}
    xs = [b.bounds for b in sc.item_boxes(sheet.tree[3], sheet.libs)]
    assert min(b[0] for b in xs) < 95 and max(b[2] for b in xs) > 105  # the room of both


def _filled(n: int, x0, y0, x1, y1) -> str:
    return f'\t(rectangle (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0) (type default)) (fill (type none)) (uuid "{u(n)}"))\n'


def test_one_capacitor_needs_no_more_width_than_itself(project):
    b = project(extra=_filled(300, 5, 5, 240, 200) + _filled(301, 268, 5, 292, 200) + _filled(302, 5, 120, 292, 205))  # 28 mm are free, margins included
    before = files(b)
    state, r = go(b)
    assert r["status"] == "written", r
    root = b.with_suffix(".kicad_sch")
    assert sc.HEADING not in root.read_text() and [n for n in children(sexpr.parse(root.read_text()), "text") if sc.is_heading(n[1])]
    assert caps.undo(b, state, state["batches"][0]["id"])["left"] == [] and files(b) == before


FULL = _filled(300, 5, 5, 292, 205)


def test_another_sheet_with_both_nets_is_taken_when_the_first_is_full(project):
    b = project("hier", extra=FULL)
    before = files(b)
    state, r = go(b)
    assert r["status"] == "written" and r["caps"][0]["sheet"] == f"/{ROOT}/{SUB}", r
    assert files(b)["t.kicad_sch"] == before["t.kicad_sch"] and netlist(b).of("C2") == {"1": "+3V3", "2": "GND"} and linked(b, "C2") == f"/{SUB}/{r['caps'][0]['symbol']}"
    assert caps.sync(b, state)["events"] == []
    caps.undo(b, state, state["batches"][0]["id"])
    assert files(b) == before


def test_a_full_schematic_is_told_before_a_place_is_offered(project):
    b = project("hier", extra=FULL)
    sub = b.parent / "sub.kicad_sch"
    sub.write_text(sub.read_text().replace("\t(embedded_fonts", FULL.replace(u(300), u(301)) + "\t(embedded_fonts"))
    p = caps.plan(b, setup(b))
    assert not p.fixes and p.refused[0]["why"] == "room" and "no free space" in p.refused[0]["reason"] and "other sheet with both nets" in p.refused[0]["reason"]


def test_what_a_paste_brought_along_goes_with_it(project):
    b = project("hier")
    root = b.with_suffix(".kicad_sch")
    root.write_text(root.read_text().replace("(lib_symbols\n" + LIBS + "\t)", "(lib_symbols)"))
    clean, lk = root.read_text(), lock(b)
    state, r = go(b)
    paste(root, r["clipboard"]["/"], f"/{ROOT}")
    root.write_text(root.read_text().replace("(lib_symbols)", "(lib_symbols\n" + C_LIB + LIBS[LIBS.index('(symbol "power:GND"'):] + "\t)", 1))
    assert [e["kind"] for e in caps.sync(b, state)["events"]] == ["pasted"]
    lk.unlink()
    caps.undo(b, state, state["batches"][0]["id"])
    assert root.read_text() == clean


def test_copper_left_of_one_of_several_is_said(project):
    b = project()
    state, _ = go(b)
    c = state["caps"][0]
    state["caps"].append({**c, "ref": "C9", "symbol": u(980), "footprint": u(981), "on_board": {}})  # another one of the same click
    _delete(b, c, all_of_it=False)
    c["status"] = "off_board"
    r = caps_repair.drop_symbols(b, state, ["C2"])
    n = len(c["on_board"]["items"])
    assert n > 1 and r["notes"] == [f"{n} vias or traces that came with C2 are still on the board; delete them there"] and not state["batches"][0]["undone"]


def test_no_via_where_the_net_is_only_on_the_layer_of_the_capacitor():
    pad, area = shapely.box(0, 0, 0.5, 0.5), shapely.box(-1, -1, 3, 3)
    spots = SimpleNamespace(_fill=lambda l, n: area if l == "F.Cu" else shapely.Polygon())
    job = lambda *on: SimpleNamespace(pads={"V": pad}, vias=[NewVia((1.0, 0.25), 0.4, 0.2, "V", ("F.Cu", "B.Cu"), connects=list(on))], tracks=[NewTrack((0.25, 0.25), (1.0, 0.25), 0.2, "F.Cu", "V")])  # noqa: E731
    j = job("F.Cu")
    assert caps.Spots._idle(spots, "V", ["F.Cu"], j) and not j.vias and not j.tracks  # it lies in the pour
    area = shapely.box(0.8, -1, 3, 3)
    j = job("F.Cu")
    assert caps.Spots._idle(spots, "V", ["F.Cu"], j) and not j.vias and len(j.tracks) == 1  # a trace leads into it
    j = job("F.Cu", "In2.Cu")
    assert not caps.Spots._idle(spots, "V", ["F.Cu"], j) and len(j.vias) == 1


def test_only_capacitors_that_can_be_used_are_offered(project):
    from emc_advisor.parts import cap_options, usable

    b = project()
    (b.parent / "sym-lib-table").unlink()
    offer = lambda: usable(load_board(b), cap_options(load_board(b)))  # noqa: E731
    assert [o["value"] for o in offer()[0]] == ["100nF"] and offer()[1] == ""
    text = b.read_text()
    b.write_text(text.replace('"t:C_0402"', '"other:C_0402"').replace('"C1"', '"C_BYP1"'))  # the footprint's library has another name on the board, and the reference is unusual
    (o,), why = offer()
    assert o["footprint"] == "other:C_0402" and why == "" and sc.find_part(sc.Schematic(b), o).lib_id == "t:C"
    b.write_text(text.replace('"100nF"', '"47nF"'))
    some, why = offer()
    assert some == [] and "1 capacitor of this project is not offered" in why and "47nF" in why
