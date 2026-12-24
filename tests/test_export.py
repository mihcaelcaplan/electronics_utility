"""The Gerbers are what the fab builds. They have to be those of the board as it is saved, or say that they are not."""

import json
import re
import zipfile
from pathlib import Path

import pytest
from boards import CLOCK_ROLES, Pcb, clock_board

pytestmark = pytest.mark.kicad


def board_with_holes(more=()) -> Pcb:
    b = clock_board([(20, 16), *more])
    return b.part("J1", "PLUG", "Connector:Plug", (5, 25), [("1", (0, 0), (1.6, 1.6), "GND", "", "passive", .9), ("2", (2.54, 0), (1.6, 1.6), "CLK", "", "passive", .9)])


def holes(b: Pcb) -> list[tuple]:
    out = [(d, *at) for _, at, _, d in b.vias] + [(q.drill, *at) for _, q, at, _ in b.pads() if q.drill]
    return sorted((round(d, 3), round(x, 3), round(y, 3)) for d, x, y in out)


def drilled(got: dict) -> list[tuple]:
    """(diameter, x, y) of every hole in the zip, read from the drill files."""
    out, tools, now = [], {}, None
    with zipfile.ZipFile(got["zip"]["path"]) as z:
        for text in (z.read(n).decode() for n in z.namelist() if n.endswith(".drl")):
            for line in text.splitlines():
                if m := re.fullmatch(r"T(\d+)C([\d.]+)", line):
                    tools[m[1]] = float(m[2])
                elif m := re.fullmatch(r"T(\d+)", line):
                    now = tools.get(m[1])
                elif m := re.fullmatch(r"X(-?[\d.]+)Y(-?[\d.]+)", line):
                    out.append((round(now, 3), round(float(m[1]), 3), round(-float(m[2]), 3)))
            tools = {}
    return sorted(out)


def zips(board) -> list[Path]:
    return sorted(board.parent.rglob("*.zip"))


def codes(got) -> set[str]:
    return {w["code"] for w in got["warnings"]}


def test_the_zip_is_the_board_as_saved(kicad, tmp_path):
    """Saved in KiCad after the last analysis: the Gerbers show the newest file, not the one that was analysed. Every hole of the board is in
    them and no other, every copper layer is there, and the board itself is untouched. Wrong: the fab builds yesterday's board."""
    board = board_with_holes().save(tmp_path, roles=CLOCK_ROLES)
    kicad.open(board)
    old = kicad.ok("POST", "/api/fab/export", {})
    assert drilled(old) == holes(board_with_holes())
    new = board_with_holes([(24, 20), (6, 6)])
    board.write_text(new.text())
    was = board.read_bytes()
    got = kicad.ok("POST", "/api/fab/export", {})
    assert drilled(got) == holes(new) and got["board"]["sha1"] != old["board"]["sha1"]
    assert {f["layer"] for f in got["zip"]["files"] if f["what"] == "copper"} == set(new.layers)
    assert board.read_bytes() == was and len(zips(board)) == 2  # the older zip stays, under its own name


def test_a_board_saved_during_the_export(kicad, tmp_path):
    """KiCad saves while the Gerbers are being made. All of them show one and the same version, and the page says that it is not the newest."""
    board, new = board_with_holes().save(tmp_path, roles=CLOCK_ROLES), board_with_holes([(24, 20)])
    kicad.open(board)
    kicad.checked()
    (tmp_path / "theirs").write_text(new.text())
    kicad.kicad(f"real, but first {tmp_path / 'theirs'} -> {board}")
    got = kicad.ok("POST", "/api/fab/export", {})
    assert drilled(got) == holes(board_with_holes()) and "saved_since" in codes(got)


def test_edits_that_are_not_saved_are_asked_about(kicad, tmp_path):
    """KiCad has the board open and cannot be asked whether it has unsaved edits. So the user is, before anything is made; and if they go on
    without them, the page says what the Gerbers do not show."""
    board = board_with_holes().save(tmp_path, roles=CLOCK_ROLES)
    kicad.open(board)
    (tmp_path / f"~{board.name}.lck").write_text('{"hostname": "x", "username": "y"}')
    got = kicad.ok("POST", "/api/fab/export", {})
    assert got.get("needs") == "choice" and not got.get("done") and not zips(board)
    got = kicad.ok("POST", "/api/fab/export", {"unsaved": "without"})
    assert drilled(got) == holes(board_with_holes()) and "unsaved_unknown" in codes(got)


@pytest.mark.parametrize("how", ["crash", "nothing", "garbage", "real, then crash"])
def test_a_kicad_that_fails_makes_no_zip(kicad, tmp_path, how):
    """Half a set of Gerbers looks like a whole one. So there is none."""
    board = board_with_holes().save(tmp_path, roles=CLOCK_ROLES)
    kicad.open(board)
    kicad.kicad(how)
    code, got = kicad.call("POST", "/api/fab/export", {})
    assert code >= 400 and got["detail"] and not zips(board)


def test_pours_and_fab_limits_that_nobody_checked(kicad, tmp_path):
    """No fab is picked, and pours were never filled: a zip can be made, and it says both. Wrong: a board without its ground planes gets built."""
    b = board_with_holes()
    b.pours[0].filled = False
    kicad.open(b.save(tmp_path, roles=CLOCK_ROLES))
    got = kicad.ok("POST", "/api/fab/export", {})
    assert got["fab_check"]["state"] != "nothing_found" and "fab_not_checked" in codes(got)
    assert "fill" in json.dumps(got["warnings"]).lower()
