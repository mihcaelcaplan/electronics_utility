"""Release 2: sidecar setup, user overrides and re-ranking."""

from __future__ import annotations

from pathlib import Path

import pytest

from emc_advisor.analysis import analyse
from emc_advisor.presets import PRESETS, closest_preset, get_preset
from emc_advisor.project import Setup, apply_patch, load_setup, save_setup, sidecar_path

from .test_core import BOARD


@pytest.fixture()
def board_path(tmp_path: Path) -> Path:
    p = tmp_path / "t.kicad_pcb"
    p.write_text(BOARD)
    return p


def test_presets_are_consistent():
    for p in PRESETS:
        assert len(p["copper"]) == p["layers"]
        assert len(p["dielectrics"]) == p["layers"] - 1
        assert p["source"].startswith("https://")
        total = sum(p["copper"]) + sum(d["thickness"] for d in p["dielectrics"])
        assert 1.45 < total < 1.7, p["id"]


def test_closest_preset_finds_jlc_3313():
    p, err = closest_preset([0.1, 1.24, 0.1])
    assert p["id"] == "jlc04161h-3313" and err < 0.05


def test_sidecar_roundtrip_and_patch(board_path: Path):
    s = load_setup(board_path)
    assert s.roles == {} and not sidecar_path(board_path).exists()
    apply_patch(s, {"roles": {"GND": "ground", "X": "nonsense"}, "connectors": {"J1": "cable", "J2": "bogus"}, "enclosure": "metal", "confirm": ["roles"]})
    assert s.roles == {"GND": "ground"} and s.connectors == {"J1": "cable"} and s.enclosure == "metal"
    assert "roles" in s.confirmed
    save_setup(board_path, s)
    s2 = load_setup(board_path)
    assert s2.roles == s.roles and s2.connectors == s.connectors and s2.enclosure == "metal"
    apply_patch(s2, {"roles": {"GND": None}, "connectors": {"J1": None}})
    assert s2.roles == {} and s2.connectors == {}
    assert board_path.read_text() == BOARD  # the board is never touched


def test_user_role_removes_finding(board_path: Path):
    _, res = analyse(board_path)
    assert any(f["check"] == "return_gap" for f in res["findings"])
    s = Setup(roles={"Net-(U1-XTALOUT)": "slow_digital"})
    _, res2 = analyse(board_path, s)
    r = res2["roles"]["Net-(U1-XTALOUT)"]
    assert r["role"] == "slow_digital" and r["source"] == "user" and r["confidence"] == 1.0
    assert not any(f["check"] == "return_gap" for f in res2["findings"])


def test_confirmed_role_raises_confidence(board_path: Path):
    _, res = analyse(board_path)
    _, res2 = analyse(board_path, Setup(roles={"Net-(U1-XTALOUT)": "clock"}))
    f1 = next(f for f in res["findings"] if f["check"] == "return_gap")
    f2 = next(f for f in res2["findings"] if f["check"] == "return_gap")
    assert f2["confidence"] == 1.0 > f1["confidence"]
    assert f2["score"] > f1["score"]


def test_faster_edges_rank_higher(board_path: Path):
    _, slow = analyse(board_path, Setup(edge_ns={"clock": 20}))
    _, fast = analyse(board_path, Setup(edge_ns={"clock": 0.5}))
    s = next(f for f in slow["findings"] if f["check"] == "return_gap")["score"]
    q = next(f for f in fast["findings"] if f["check"] == "return_gap")["score"]
    assert q > s


def test_stackup_preset_and_placeholder(board_path: Path, tmp_path: Path):
    _, res = analyse(board_path, Setup(stackup={"source": "preset", "preset": "oshpark-2l"}))
    assert res["stackup"]["status"] == "confirmed"
    assert res["stackup"]["gaps"]["F.Cu"]["B.Cu"] == pytest.approx(get_preset("oshpark-2l")["dielectrics"][0]["thickness"])
    # a preset for the wrong layer count is refused
    _, res = analyse(board_path, Setup(stackup={"source": "preset", "preset": "jlc04161h-3313"}))
    assert res["stackup"]["status"] != "confirmed"
    # a board with no stackup block is provisional until confirmed
    bare = tmp_path / "bare.kicad_pcb"
    start = BOARD.index("(setup")
    end = BOARD.index("(net 0")
    bare.write_text(BOARD[:start] + BOARD[end:])
    _, res = analyse(bare)
    assert res["provisional"] is True and res["stackup"]["status"] == "missing"
    _, res = analyse(bare, Setup(stackup={"source": "custom", "dielectrics": [{"type": "core", "thickness": 1.5, "epsilon_r": 4.5}]}))
    assert res["provisional"] is False


def test_progress_counts(board_path: Path):
    _, res = analyse(board_path)
    p = res["setup"]["progress"]
    assert p["roles_left"] == p["roles_total"] > 0 and p["stackup_needed"] and not p["done"]
    nets = list(res["roles"])
    _, res = analyse(
        board_path,
        Setup(roles={n: res["roles"][n]["role"] for n in nets}, stackup={"source": "board"}, enclosure="none"),
    )
    p = res["setup"]["progress"]
    assert p["roles_left"] == 0 and not p["stackup_needed"] and p["done"] == (p["connectors_left"] == 0)
