"""The whole way on real boards, half a minute and more each: not part of a normal run. Name the boards to run it, for example

    EMC_CAP_BOARDS=/path/a.kicad_pcb:/path/b.kicad_pcb pytest tests/test_stitch_caps_long.py

Each is copied first; the file named is only read. The capacitor is the ceramic one that is used most on the board."""

from __future__ import annotations

import os
import shutil
from collections import Counter
from pathlib import Path

import pytest

from emc_advisor import schematic as sc
from emc_advisor import stitch_caps as caps
from emc_advisor.project import Setup

BOARDS = [Path(p) for p in os.environ.get("EMC_CAP_BOARDS", "").split(":") if p]


@pytest.mark.skipif(not BOARDS, reason="EMC_CAP_BOARDS names no boards")
@pytest.mark.parametrize("board", BOARDS or [None], ids=lambda b: b.stem if b else "none")
def test_written_agreed_and_undone(board, tmp_path):
    d = tmp_path / "copy"
    shutil.copytree(board.parent, d, ignore=shutil.ignore_patterns("*-emc-*", "*.lck", "_autosave-*", "*.zip", "gerber*"))
    b = d / board.name
    sch = sc.Schematic(b)
    used = Counter()
    for _, s, _ in sch.symbols():
        p, lib = sc.props(s), str(sc.value(s, "lib_id"))
        if lib.split(":")[-1].startswith("C") and any(x in p.get("Footprint", "") for x in ("0402", "0603")):
            used[lib, p["Value"], p["Footprint"]] += 1
    setup = Setup()
    setup.parts = {"stitch_cap": dict(zip(("lib_id", "value", "footprint"), used.most_common(1)[0][0]))}
    before = {f: f.read_bytes() for f in [b, *sch.files]}
    state = caps.new_state()
    r = caps.accept(b, setup, state)
    print(r["message"], *(f"{c['ref']} {c['nets']} {c['at']}" for c in r["caps"]), *r.get("notes", []), sep="\n  ")
    assert r["status"] == "written", r["refused"]
    after = caps._netlist(sc.Schematic(b))
    for c in r["caps"]:
        assert set(after.of(c["ref"]).values()) == set(c["nets"]) and after.parts[c["ref"]]["path"] == [c["path"]]
        assert caps._link(b.read_text(), c["footprint"]) == {"ref": c["ref"], "path": c["path"]}
    assert caps.sync(b, state)["events"] == []
    assert caps.undo(b, state, state["batches"][0]["id"]) == {"left": []}
    assert {f: f.read_bytes() for f in before} == before
