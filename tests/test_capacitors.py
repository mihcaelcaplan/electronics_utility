"""A capacitor that the tool adds is a part: it has to be on the board and in the schematic. If only one of them has it, the next
"Update PCB from Schematic" silently deletes it, or the parts list misses it."""

import contextlib
import json
import subprocess
import time

import pytest
from boards import CLEARANCE, FP, Sheet, cap_symbol, capacitor_pcb, capacitor_project, copper, kids, parse, val
from conftest import KICAD_PYTHON, REAL, drc, finding, locked, refill, serving
from copper_sums import Grid, broken_or_shorted, clashes
from shapely.geometry import Point
from shapely.ops import unary_union
from test_files import SPOILT, sidecar

pytestmark = pytest.mark.kicad


def job(app, path, body) -> dict:
    """Start a job, wait for its end, and return how it ended."""
    app.ok("POST", path, body)
    for _ in range(6000):
        got = app.ok("GET", "/api/caps")
        if not got["job"]:
            return got
        time.sleep(0.1)
    raise AssertionError("the job did not end")


def netlist(sch) -> dict:
    """net -> {(part, pin)}, by KiCad's own reading of the schematic."""
    out = sch.parent / "out.net"
    subprocess.run([REAL, "sch", "export", "netlist", "-o", str(out), str(sch)], check=True, capture_output=True)
    root = parse(out.read_text())
    out.unlink()
    return {val(n, "name")[0]: {(val(x, "ref")[0], val(x, "pin")[0]) for x in kids(n, "node")} for n in kids(kids(root, "nets")[0], "net")}


def on_board(text) -> dict:
    """The same, by the board's pads."""
    out: dict[str, set] = {}
    for f in kids(parse(text), "footprint"):
        ref = next(p[2] for p in kids(f, "property") if p[1] == "Reference")
        for p in kids(f, "pad"):
            out.setdefault(val(p, "net")[1], set()).add((ref, p[1]))
    return out


def test_a_capacitor_goes_into_both_files_and_out_of_both(kicad, tmp_path):
    """After "Add capacitor" the schematic, read by KiCad, and the board agree on every part and net, and the return current has
    its way. "Take out" gives both files back to the byte."""
    board = capacitor_project(tmp_path)
    sch = board.with_suffix(".kicad_sch")
    was = board.read_bytes(), sch.read_bytes()
    before = netlist(sch)
    assert before == on_board(was[0].decode())
    f = finding(kicad.open(board), "return_via")
    kicad.checked()
    job(kicad, "/api/caps/plan", {"ids": [f["id"]]})
    assert (board.read_bytes(), sch.read_bytes()) == was  # looking for a place writes nothing
    got = job(kicad, "/api/caps/accept", {"ids": [f["id"]]})
    now = board.read_text()
    after = netlist(sch)
    assert after == on_board(now) and all(len(after[n]) == len(before[n]) + 1 for n in ("GND", "+3V3"))
    old = {c.uid for c in copper(was[0].decode())}
    assert not clashes(copper(now), {c.uid for c in copper(now)} - old, CLEARANCE) and not broken_or_shorted(was[0].decode(), now)
    assert not [f for f in kicad.checked()["findings"] if f["check"] == "return_via"]
    job(kicad, "/api/caps/undo", {"batch": got["batches"][0]["id"]})
    assert (board.read_bytes(), sch.read_bytes()) == was


@pytest.mark.parametrize("trouble", ["KiCad crashes", "the schematic is broken", "the schematic cannot be written", "the board is saved meanwhile"])
def test_a_capacitor_that_cannot_go_into_both_goes_into_neither(kicad, tmp_path, trouble):
    """Whatever goes wrong on the way: neither file is touched, and what somebody else saved meanwhile stays."""
    board = capacitor_project(tmp_path)
    sch = board.with_suffix(".kicad_sch")
    f = finding(kicad.open(board), "return_via")
    kicad.checked()
    job(kicad, "/api/caps/plan", {"ids": [f["id"]]})
    want, whole = board.read_text(), sch.read_bytes()
    if trouble == "KiCad crashes":
        kicad.kicad("crash")
    elif trouble == "the schematic is broken":
        sch.write_text(sch.read_text()[:-40])
    elif trouble == "the board is saved meanwhile":
        want = want.replace("(thickness 1.6)", "(thickness 1.2)")
        (tmp_path / "theirs").write_text(want)
        kicad.kicad(f"real, but first {tmp_path / 'theirs'} -> {board}")
    drawn = sch.read_bytes()
    # a locked schematic is only noticed once the board has been written
    with locked(sch) if trouble == "the schematic cannot be written" else contextlib.nullcontext():
        kicad.call("POST", "/api/caps/accept", {"ids": [f["id"]]})
        calm = 0
        for _ in range(6000):  # with a broken schematic the desk only says that it is broken: then what counts is that nobody is writing for a while
            code, got = kicad.call("GET", "/api/caps")
            calm = calm + 1 if code != 200 and not kicad.ok("GET", "/api/status")["writing"] else 0
            if calm > 20 or code == 200 and not got["job"]:
                break
            time.sleep(0.1)
    assert board.read_text() == want and sch.read_bytes() == drawn
    if trouble == "the schematic is broken":  # it can say now whether the job has ended; it must not run on into the next test
        sch.write_bytes(whole)
        while kicad.ok("GET", "/api/caps")["job"]:
            time.sleep(0.1)
        assert board.read_text() == want and sch.read_bytes() == whole


# ---- what a new capacitor is ------------------------------------------------------------------------------------


def offered(app, board) -> list[str]:
    """Open the project, have places looked for, and return the findings that want a capacitor."""
    app.open(board)
    ids = [f["id"] for f in app.checked()["findings"] if f["check"] == "return_via"]
    job(app, "/api/caps/plan", {"ids": ids})
    return ids


def add(app, board, ids=None) -> dict:
    return job(app, "/api/caps/accept", {"ids": ids or offered(app, board)})


def files(board) -> dict:
    """All sheets and the board, byte by byte."""
    return {f.name: f.read_bytes() for f in board.parent.iterdir() if f.suffix in (".kicad_sch", ".kicad_pcb")}


def agree(board) -> None:
    """KiCad itself finds no difference between schematic and board: parts, nets, values, footprints, marks."""
    assert netlist(board.with_suffix(".kicad_sch")) == on_board(board.read_text())
    assert not drc(board, "--schematic-parity")["schematic_parity"]


def marks(board, ref) -> set:
    """How the board marks a part."""
    f = next(f for f in kids(parse(board.read_text()), "footprint") if ["Reference", ref] in [p[1:3] for p in kids(f, "property")])
    return {"dnp", "exclude_from_bom"} & set(val(f, "attr", []))


@pytest.mark.parametrize("in_bom", ["yes", "no"])
def test_a_new_capacitor_has_the_marks_of_its_own_symbol(kicad, tmp_path, in_bom):
    """The only capacitor on the board, from which the new one's footprint is taken, is not to be fitted. That says nothing about the
    new one: its own symbol does. Wrong: the capacitor that mends the return path is never bought or never placed."""
    board = capacitor_project(tmp_path, sheet=Sheet(1, libs=cap_symbol(in_bom=in_bom)).cap("C1", "+3V3", "GND", uid=2, dnp="yes", in_bom="no"))
    board.write_text(board.read_text().replace('(sheetfile "board.kicad_sch")\n', '(sheetfile "board.kicad_sch")\n\t\t(attr smd exclude_from_bom dnp)\n', 1))
    add(kicad, board)
    assert marks(board, "C1") == {"dnp", "exclude_from_bom"} and marks(board, "C2") == ({"exclude_from_bom"} if in_bom == "no" else set())
    agree(board)


def test_a_footprint_without_its_library_is_the_same_part(kicad, tmp_path):
    """The board says "C_0402_1005Metric", the schematic "Capacitor_SMD:C_0402_1005Metric": one and the same. Wrong: the user is told that
    no capacitor of theirs can be used."""
    bare = FP.split(":")[1]
    board = capacitor_project(tmp_path, capacitor_pcb(fp=bare), fp=bare)
    kicad.open(board)
    assert [c["footprint"].split(":")[-1] for c in kicad.ok("GET", "/api/parts")["caps"]] == [bare]
    was = files(board)
    got = add(kicad, board)
    assert got["last"]["status"] == "written"
    assert netlist(board.with_suffix(".kicad_sch")) == on_board(board.read_text())
    job(kicad, "/api/caps/undo", {"batch": got["batches"][0]["id"]})
    assert files(board) == was


def test_a_polarised_footprint_is_not_for_any_capacitor(kicad, tmp_path):
    """An unpolarised symbol that somebody gave the footprint of an electrolytic. It is not offered, and the page says why. Wrong: a
    tantalum soldered the wrong way round, because nothing in the schematic shows a plus."""
    fp = "Capacitor_SMD:CP_Elec_4x5.4"
    kicad.open(capacitor_project(tmp_path, capacitor_pcb(fp=fp), Sheet(1, libs=cap_symbol()).cap("C1", "+3V3", "GND", uid=2, footprint=fp), fp=fp))
    got = kicad.ok("GET", "/api/parts")
    assert got["caps"] == [] and "CP_Elec_4x5.4" in got["caps_note"] and "polarised" in got["caps_note"]


# ---- where its symbol goes ----------------------------------------------------------------------------------------


def two_sheets(libs, lib_name="", main_libs="") -> tuple[Sheet, Sheet]:
    """The main sheet names both nets and has room; C1 is on the sheet below it."""
    sub = Sheet(3, "sub", libs=libs)
    root = Sheet(1, libs=main_libs).label("+3V3", 50, 50).label("GND", 50, 60).sub(sub, 200, 50)
    sub.cap("C1", "+3V3", "GND", uid=2, lib_name=lib_name)
    return root, sub


@pytest.mark.parametrize("name", ["", "C_1"])
def test_a_definition_from_another_sheet_works_on_the_new_one(kicad, tmp_path, name):
    """The capacitor's definition exists only on the sheet of C1, there possibly under a variant's name (KiCad's "C_1"). On the main
    sheet it goes by its real name, its units with it. Wrong: KiCad cannot load the schematic any more."""
    root, sub = two_sheets(cap_symbol(name or "Device:C", name or "C"), name)
    board = capacitor_project(tmp_path, sheet=root, c1=sub)
    was = files(board)
    got = add(kicad, board)
    assert [c["sheet"] for c in got["caps"]] == ["/"] and got["last"]["status"] == "written"
    (lib,) = (d for d in kids(kids(parse((tmp_path / "board.kicad_sch").read_text()), "lib_symbols")[0], "symbol"))
    assert all(u[1].rsplit("_", 2)[0] == lib[1].split(":")[-1] for u in kids(lib, "symbol"))
    agree(board)
    job(kicad, "/api/caps/undo", {"batch": got["batches"][0]["id"]})
    assert files(board) == was


def paste(sheet: Sheet, folder, clip: str) -> None:
    """What KiCad does with text pasted on a sheet: a definition that the sheet has already under that name stays, and if the pasted one
    differs it comes in as "C_1"; the symbols are used on this sheet from now on."""
    f = folder / f"{sheet.name}.kicad_sch"
    text, node = f.read_text(), parse(f"(x {clip})")
    (new,) = kids(kids(node, "lib_symbols")[0], "symbol")
    items = clip[_end(clip, 0):].replace('(path ""', f'(path "{sheet.path}"')
    have = [d for d in kids(kids(parse(text), "lib_symbols")[0], "symbol") if d[1] == new[1]]
    if not have or len(have[0]) != len(new) or _units(have[0]) != _units(new):
        a = clip.index("(symbol", 0)
        d = clip[a:_end(clip, a)]
        if have:
            d = d.replace('"Device:C"', '"C_1"').replace('"C_0_1"', '"C_1_0_1"').replace('"C_1_1"', '"C_1_1_1"')
            items = items.replace('(lib_id "Device:C")', '(lib_name "C_1")\n\t(lib_id "Device:C")')
        text = text.replace("\t(lib_symbols)", "\t(lib_symbols\n\t)").replace("\t(lib_symbols\n", f"\t(lib_symbols\n\t\t{d}\n", 1)
    end = text.index("\t(sheet_instances") if "(sheet_instances" in text else text.index("\t(embedded_fonts no)\n)")
    f.write_text(text[:end] + items.strip() + "\n" + text[end:])


def _end(text: str, start: int) -> int:
    depth = 0
    for i in range(start, len(text)):
        depth += (text[i] == "(") - (text[i] == ")")
        if text[i] == ")" and not depth:
            return i + 1
    raise AssertionError("unbalanced")


def _units(d) -> list:
    """A definition's pins: enough to tell the variants here apart."""
    return [[val(p, "length"), [float(x) for x in val(p, "at")]] for u in kids(d, "symbol") for p in kids(u, "pin")]


@pytest.mark.parametrize("there", ["nothing", "the same definition", "another one of that name"])
@pytest.mark.parametrize("where", ["main sheet", "sub"])
def test_what_a_paste_brought_goes_with_it(kicad, tmp_path, there, where):
    """The schematic is open in KiCad, so the user pastes the capacitor, on the sheet that was named or on the other one. "Take out" removes
    it there and the definitions that came with it, and never one that another symbol of the sheet uses. Wrong: C1 loses its symbol, or
    leftovers pile up in the schematic."""
    libs = {"nothing": "", "the same definition": cap_symbol(), "another one of that name": cap_symbol().replace("2.794", "1.27")}[there]
    root, sub = two_sheets(cap_symbol(), main_libs=libs if where == "main sheet" else "")
    if where == "sub":  # C1 and the good definition on the main sheet instead; the other sheet names the nets too
        sub = Sheet(3, "sub", libs=libs).label("+3V3", 50, 50).label("GND", 50, 60)
        root = Sheet(1, libs=cap_symbol()).cap("C1", "+3V3", "GND", uid=2).sub(sub, 200, 50)
    if libs:  # someone uses it
        (root if where == "main sheet" else sub).cap("C7", "A", "B", x=150, y=100)
    board = capacitor_project(tmp_path, sheet=root, c1=sub if where == "main sheet" else None)
    was = {n: x for n, x in files(board).items() if n.endswith("sch")}
    lock = tmp_path / "~board.kicad_sch.lck"
    lock.write_text('{"hostname": "elsewhere", "username": "somebody"}')
    got = add(kicad, board)
    assert got["last"]["status"] == "waiting" and {n: x for n, x in files(board).items() if n in was} == was
    paste(root if where == "main sheet" else sub, tmp_path, got["paste"][0]["text"])
    got = job(kicad, "/api/caps/sync", {})
    assert [(c["status"], c["sheet"]) for c in got["caps"]] == [("written", "/" if where == "main sheet" else "/sub/")], got
    lock.unlink()
    assert (got["caps"][0]["ref"], "1") in netlist(tmp_path / "board.kicad_sch")["+3V3"]
    job(kicad, "/api/caps/undo", {"batch": got["batches"][0]["id"]})
    assert {n: x for n, x in files(board).items() if n in was} == was


def test_each_that_fits_by_itself_is_offered(kicad, tmp_path):
    """Two vias want a capacitor each, and the sheet has room for one. Both are offered; taken together, one is added and the other is
    named with the reason. Taken alone, the other one can be added just as well. Wrong: nothing is added because not everything can be,
    or one is missing without a word."""
    sheet = Sheet(1, libs=cap_symbol()).cap("C1", "+3V3", "GND", uid=2).used(5, 5, 240, 200).used(268, 5, 292, 200).used(5, 70, 292, 205)
    board = capacitor_project(tmp_path, capacitor_pcb([(20, 12), (20, 20)]), sheet)
    was = files(board)
    ids = offered(kicad, board)
    plan = kicad.ok("GET", "/api/caps")["plan"]
    assert len(ids) == 2 and sorted(i for c in plan["caps"] for i in c["findings"]) == sorted(ids) and not plan["refused"]
    got = add(kicad, board, ids)
    (left,) = got["last"]["refused"]
    (there,) = (c["findings"][0] for c in got["caps"])
    assert {left["finding"], there} == set(ids) and "sheet" in left["reason"]
    agree(board)
    job(kicad, "/api/caps/undo", {"batch": got["batches"][0]["id"]})
    assert files(board) == was
    offered(kicad, board)
    got = add(kicad, board, [left["finding"]])
    assert [c["findings"] for c in got["caps"] if c["status"] == "written"] == [[left["finding"]]] and not got["last"]["refused"]


def test_a_wire_with_two_names_is_reported_with_both(kicad, tmp_path):
    """In the schematic the supply's wire also carries the name of another net. Which of them a new symbol would join cannot be told, so
    none is added, and both names are given. Wrong: "net not found", and the user searches for a net that is plainly there."""
    sheet = Sheet(1, libs=cap_symbol()).cap("C1", "+3V3", "GND", uid=2).label("+1V8", 50.8, 46.99).cap("C5", "+1V8", "GND", x=100)
    pcb = capacitor_pcb().part("C5", "100n", FP, (34, 27), [("1", (-.48, 0), (.56, .62), "+1V8"), ("2", (.48, 0), (.56, .62), "GND")])
    board = capacitor_project(tmp_path, pcb, sheet)
    was = files(board)
    ids = offered(kicad, board)
    (no,) = kicad.ok("GET", "/api/caps")["plan"]["refused"]
    assert no["finding"] == ids[0] and "+3V3" in no["reason"] and "+1V8" in no["reason"], no
    assert files(board) == was


# ---- what it does to the pours --------------------------------------------------------------------------------------


STRIP = [(16, 14.2), (24, 14.2), (24, 14.95), (16, 14.95)]  # the ground pad of the nearest place would hang on one spoke in it


@pytest.mark.skipif(not KICAD_PYTHON, reason="KiCad's own Python is needed to fill the pours")
def test_every_pad_keeps_its_spokes_when_kicad_fills_again(kicad, tmp_path):
    """The project wants two thermal spokes per pad (KiCad's default). Whatever the stored fill shows, after the next refill (B) every new
    pad has them. Wrong: the user's next check is full of errors that this tool made."""
    board = capacitor_project(tmp_path, capacitor_pcb().via("GND", (23.5, 14.57)).pour("GND", "F.Cu", STRIP, spokes=True))
    refill(board)
    had = [v["description"] for v in drc(board)["violations"]]
    got = add(kicad, board)
    assert got["last"]["status"] == "written"
    refill(board)
    assert [v["description"] for v in drc(board)["violations"]] == had and not drc(board)["unconnected_items"]


def test_spokes_that_could_not_be_checked_are_named(tmp_path):
    """Without KiCad's Python the pours cannot be filled again, so nobody knows. The capacitor may be added, but the page says it."""
    with serving(tmp_path, python=False) as app:
        app.kicad("real, of another version")
        got = add(app, capacitor_project(tmp_path / "p", capacitor_pcb().via("GND", (23.5, 14.57)).pour("GND", "F.Cu", STRIP, spokes=True)))
        assert got["last"]["status"] == "written" and any("spokes" in n and ("could not" in n or "estimate" in n) for n in got["last"]["notes"]), got["last"]


@pytest.mark.skipif(not KICAD_PYTHON, reason="KiCad's own Python is needed to fill the pours")
@pytest.mark.parametrize("neck", [(20.4, 21.8), (20, 22), (19, 22.2)])
@pytest.mark.parametrize("vias", [[(20, 15)], [(20, 11), (20, 19)]], ids=["one", "two"])
def test_a_supply_keeps_a_wide_way_past_the_new_capacitors(kicad, tmp_path, vias, neck):
    """The +3V3 plane has a neck beside the clocks, and what it feeds is on the far side. A capacitor's ground via is a hole in that
    plane. README: the way keeps at least 1 mm and half its width, or all it had. Measured here after KiCad's own refill, past all new
    capacitors together. Wrong: a supply that ran through 2 mm of copper runs through a hair."""
    x0, x1 = neck
    pcb = capacitor_pcb(vias)
    pcb.pours.pop()
    pcb.pour("+3V3", "In2.Cu", [(.5, .5), (39.5, .5), (39.5, 8), (x1, 8), (x1, 22), (39.5, 22), (39.5, 29.5), (.5, 29.5), (.5, 22), (x0, 22), (x0, 8), (.5, 8)])
    pcb.via("+3V3", (30, 5)).track("+3V3", "F.Cu", (30, 5), (31, 5)).cap("C5", (31.8, 5), "+3V3", "GND").track("GND", "F.Cu", (32.6, 5), (34, 5)).via("GND", (34, 5))
    sheet = Sheet(1, libs=cap_symbol()).cap("C1", "+3V3", "GND", uid=2)
    board = capacitor_project(tmp_path, pcb, sheet)
    refill(board)
    way = lambda: Grid(unary_union([c.shape for c in copper(board.read_text()) if c.what == "pour" and c.net == "+3V3"])).width(Point(26.5, 23).buffer(.5), Point(30, 5).buffer(.5))  # noqa: E731
    was = way()
    got = add(kicad, board)
    assert len([c for c in got["caps"] if c["status"] == "written"]) == len(vias), got["last"]  # else there is nothing to see here
    refill(board)
    assert way() >= min(was, max(1.0, was / 2)) - 0.1, (was, way())


# ---- its record ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("when", ["after the plan", "after adding"])
def test_a_spoilt_setup_file_and_capacitors(kicad, tmp_path, when):
    """The capacitors are kept up to date in the setup file in the background, too. If it came back broken from git, that content is not
    lost to such a save either; and once the good file is back, the capacitor can be taken out of both files."""
    board = capacitor_project(tmp_path)
    was, side = files(board), sidecar(board)
    ids = offered(kicad, board)
    spoilt = side.read_bytes().replace(b"{", b'{"measured": {"abc": "measured in the lab"}, ', 1)
    if when == "after the plan":
        side.write_bytes(spoilt)
    got = add(kicad, board, ids)
    if when == "after adding":
        good = side.read_bytes()
        side.write_bytes(SPOILT["merge conflict"])
        kicad.ok("GET", "/api/caps")
        kicad.ok("GET", "/api/status")
        assert side.name in " ".join(w["message"] for w in kicad.ok("GET", "/api/analysis")["warnings"])
        assert kicad.call("POST", "/api/caps/undo", {"batch": got["batches"][0]["id"]})[0] == 404  # nothing is known of it now
        assert SPOILT["merge conflict"] in [f.read_bytes() for f in tmp_path.iterdir() if f.is_file()]
        side.write_bytes(good)
    else:
        assert [f.read_bytes() for f in tmp_path.iterdir() if ".kept-" in f.name] == [spoilt]
        assert json.loads(side.read_text())["stitch_caps"]["caps"]
    job(kicad, "/api/caps/undo", {"batch": got["batches"][0]["id"]})
    assert files(board) == was


def test_no_capacitor_pad_under_a_mask_opening_that_is_no_pads(kicad, tmp_path):
    """A shape drawn in the solder mask opens it, and copper under it lies bare. The place the tool chooses for its capacitor is given
    such an opening, on that side of the board: it must then choose another, with no pad of the new part in the opening. Wrong: a pad
    soldered into somebody's logo, joined by tin to whatever else the logo bares."""
    def new_pads(board, was):
        old = {c.uid for c in copper(was)}
        return [c for c in copper(board.read_text()) if c.what == "pad" and c.uid not in old]

    plain = capacitor_project(tmp_path / "plain")
    was = plain.read_text()
    add(kicad, plain)
    first = new_pads(plain, was)
    assert len(first) == 2
    side = first[0].layers[0].replace(".Cu", ".Mask")
    hole = unary_union([c.shape for c in first]).envelope.buffer(0.2, join_style=2)
    pcb = capacitor_pcb().opening(side, list(hole.exterior.coords)[:-1])
    board = capacitor_project(tmp_path / "open", pcb)
    was = board.read_text()
    got = add(kicad, board)
    pads = new_pads(board, was)
    assert got["last"]["status"] == "written" and len(pads) == 2
    assert not [c.at for c in pads if c.layers[0].replace(".Cu", ".Mask") == side and c.shape.intersects(hole)]
    assert not [v for v in drc(board)["violations"] if v["type"] == "solder_mask_bridge"]
