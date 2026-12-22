"""Apply and roll back must leave the board byte for byte as it was, whatever the batch did, and a
write that fails half-way must leave the file alone."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from shapely.geometry import Point, box
from shapely.ops import unary_union

from emc_advisor import writer
from emc_advisor.analysis import analyse
from emc_advisor.board import load_board
from emc_advisor.drc import apply_moves_text, kicad_cli, verify
from emc_advisor.fixes import ZoneEdit, keyhole
from emc_advisor.moves import FillCut, Move
from emc_advisor.project import Setup
from emc_advisor.writer import WriteRefused, apply_zone_edits, atomic_write, insert_vias, make_restore_point, remove_items, restore_zones, write_copy

from .test_return_path import C4, C6, FAR, FULL, GND, P3, _edits, _vias, change, make, run

FILL = box(*FULL[0])


def _zone(path, net="+3V3"):
    return next(z for z in load_board(path).zones if z.net == net)


def _cut(z, layer, x, y=10.0, r=0.6) -> ZoneEdit:
    left = FILL.difference(Point(x, y).buffer(r))
    return ZoneEdit(z.uuid, layer, z.net, [], [], FILL.area, left.area, 0.0, keyhole(left))


def _fill(text: str, tmp_path: Path, layer: str, net="+3V3"):
    p = tmp_path / "read.kicad_pcb"
    p.write_text(text)
    return unary_union(_zone(p, net).fills[layer])


@pytest.fixture()
def board(tmp_path):
    return make(tmp_path, C4, {"In1.Cu": [GND], "In2.Cu": [P3]}, change())


@pytest.fixture()
def two_layer(board):
    """The +3V3 zone fills two layers, as KiCad writes a multi-layer zone."""
    t = board.read_text()
    a, b = writer.zone_block(t, _zone(board).uuid)
    z = t[a:b].replace('(layer "In2.Cu")\n    (uuid', '(layers "In2.Cu" "B.Cu")\n    (uuid')
    one = z[z.index("    (filled_polygon"):z.rindex("  )")]
    board.write_text(t[:a] + z.replace(one, one + one.replace("In2.Cu", "B.Cu")) + t[b:])
    assert set(_zone(board).fills) == {"In2.Cu", "B.Cu"}
    return board


# ---- editing one zone more than once ---------------------------------------------------------------


def test_two_edits_to_one_zone_both_hold_and_roll_back(board, tmp_path):
    before, z = board.read_text(), _zone(board)
    text, rec = apply_zone_edits(before, [_cut(z, "In2.Cu", 10), _cut(z, "In2.Cu", 50)])
    left = _fill(text, tmp_path, "In2.Cu")
    assert not left.contains(Point(10, 10)) and not left.contains(Point(50, 10))  # the second kept the first's cut
    assert restore_zones(text, rec) == (before, [])


def test_one_move_cutting_a_zone_on_two_layers_rolls_back(two_layer, tmp_path):
    before, z = two_layer.read_text(), _zone(two_layer)
    cuts = [FillCut(z.uuid, l, "+3V3", [list(Point(10, 10).buffer(0.6).exterior.coords)], 1.1) for l in ("In2.Cu", "B.Cu")]
    mv = Move("m1", "track", "F.Cu", "GND", 0, 0, "", [], [], fill_cuts=cuts)
    text, _, rec, _ = apply_moves_text(before, load_board(two_layer), [mv], "t")
    for l in ("In2.Cu", "B.Cu"):
        assert not _fill(text, tmp_path, l).contains(Point(10, 10))
    assert restore_zones(text, rec) == (before, [])


def test_rolling_back_the_older_of_two_batches_keeps_the_newer_cut(board, tmp_path):
    before, z = board.read_text(), _zone(board)
    one, rec1 = apply_zone_edits(before, [_cut(z, "In2.Cu", 10)])
    two = FILL.difference(unary_union([Point(10, 10).buffer(0.6), Point(50, 10).buffer(0.6)]))
    both, rec2 = apply_zone_edits(one, [ZoneEdit(z.uuid, "In2.Cu", "+3V3", [], [], 0, 0, 0.0, keyhole(two))])
    text, skipped = restore_zones(both, rec1)
    # the newer batch's via still stands at x = 50: putting the old fill back there would short it
    assert not skipped and not _fill(text, tmp_path, "In2.Cu").contains(Point(50, 10))
    # newest first is exact
    assert restore_zones(restore_zones(both, rec2)[0], rec1) == (before, [])


def test_a_refill_in_between_never_puts_copper_over_newer_items(board, tmp_path):
    before, z = board.read_text(), _zone(board)
    text, rec = apply_zone_edits(before, [_cut(z, "In2.Cu", 10)])
    refilled, _ = apply_zone_edits(text, [_cut(z, "In2.Cu", 30)])  # you added a via at x = 30 and pressed B
    back, skipped = restore_zones(refilled, rec)
    assert not skipped and not _fill(back, tmp_path, "In2.Cu").contains(Point(30, 10))


def test_an_outline_edited_since_is_left_alone(board):
    before, z = board.read_text(), _zone(board)
    text, rec = apply_zone_edits(before, [_cut(z, "In2.Cu", 10)])
    a, b = writer.zone_block(text, z.uuid)
    edited = text[:a] + text[a:b].replace("(xy 59 39)", "(xy 40 39)", 1) + text[b:]
    assert edited != text and restore_zones(edited, rec) == (edited, [z.uuid])


# ---- writing the file -------------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["replace", "fsync"])
def test_a_failed_write_leaves_the_board_and_no_litter(board, monkeypatch, step):
    before, names = board.read_bytes(), sorted(os.listdir(board.parent))

    def full(*a):
        raise OSError("No space left on device")

    monkeypatch.setattr(writer.os, step, full)
    with pytest.raises(OSError):
        atomic_write(board, "(kicad_pcb)")
    assert board.read_bytes() == before and sorted(os.listdir(board.parent)) == names


def test_a_failed_restore_point_is_not_left_half_written(board, monkeypatch):
    def half(src, dst, **k):
        Path(dst).write_text("(kicad_pcb")
        raise OSError("No space left on device")

    monkeypatch.setattr(writer.shutil, "copy2", half)
    with pytest.raises(OSError):
        make_restore_point(board)
    assert not list(writer.restore_dir(board).iterdir())


def test_a_write_keeps_the_file_mode_and_a_symlink(board, tmp_path):
    board.chmod(0o644)
    link = tmp_path / "link.kicad_pcb"
    link.symlink_to(board)
    atomic_write(link, "(kicad_pcb)")
    assert link.is_symlink() and board.read_text() == "(kicad_pcb)"
    assert stat.S_IMODE(board.stat().st_mode) == 0o644
    assert stat.S_IMODE(write_copy(board, "(kicad_pcb)").stat().st_mode) == 0o644


def test_windows_line_endings_survive_a_round_trip(board):
    raw = board.read_bytes().replace(b"\n", b"\r\n")
    board.write_bytes(raw)
    z = _zone(board)
    text, rec = apply_zone_edits(board.read_text(), [_cut(z, "In2.Cu", 10)])
    atomic_write(board, text)
    assert board.read_bytes().count(b"\n") == board.read_bytes().count(b"\r\n")
    atomic_write(board, restore_zones(board.read_text(), rec)[0])
    assert board.read_bytes() == raw
    board.write_bytes(raw.replace(b"\r\n", b"\n", 1))
    with pytest.raises(WriteRefused):
        atomic_write(board, text)  # mixed endings cannot be put back exactly


# ---- two fixes cutting one plane, together ------------------------------------------------------------


@pytest.mark.skipif(kicad_cli() is None, reason="kicad-cli not installed")
def test_two_fixes_cut_one_plane_and_pass_drc_together(tmp_path):
    path = make(tmp_path, C6, {"In1.Cu": [GND], "In2.Cu": [P3], "In4.Cu": [GND]}, [*change(), *change(net="SPI_MOSI", y=30), FAR])
    before = path.read_text()
    found = analyse(path, Setup(roles={"SPI_MOSI": "fast_digital"}))[1]["findings"]  # its fix waits until the role is known
    a, b = (f["preview"] for f in found if f["check"] == "return_via")
    vias, edits = _vias(a) + _vias(b), _edits(a) + _edits(b)
    assert len(vias) == 2 and len({e.key for e in edits}) == 2 and len({e.zone_uuid for e in edits}) == 1
    verdicts = verify(path, vias, [], edits)
    assert all(v["ok"] for v in verdicts.values()), verdicts
    text, gid = insert_vias(before, vias, "t")
    text, rec = apply_zone_edits(text, edits)
    text, n = remove_items(text, [v.uuid for v in vias], gid)
    assert n == 2 and restore_zones(text, rec) == (before, [])
