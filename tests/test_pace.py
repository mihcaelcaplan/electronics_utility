"""A full run stops for a newer save, and what it hands over is always the file as it is."""

from __future__ import annotations

import threading
import time

import pytest

from emc_advisor import server
from emc_advisor.analysis import file_fingerprint
from emc_advisor.pace import MAX_PAUSE_S, Pace, Superseded

from .test_compare import BOARD, swap


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(server.State, "start_check", lambda self: None)
    monkeypatch.setattr(server.State, "start_questions", lambda self: None)
    s = server.State()
    s.board_file = tmp_path / "b.kicad_pcb"
    s.board_file.write_text(BOARD)
    return s


def saves(state, monkeypatch, n: int) -> list:
    """The board is saved again during the first ``n`` runs, in the middle of the checks."""
    real, runs = server.analyse, []

    def analyse(path, setup=None, step=None, **kw):
        runs.append(step)
        calls = []

        def mine():
            calls.append(1)
            if len(calls) == 3 and len(runs) <= n:
                path.write_text(swap(BOARD, ("(at 15 25 90)", f"(at {16 + len(runs)} 25 90)")))
            if step:
                step()
        return real(path, setup, step=mine, **kw)

    monkeypatch.setattr(server, "analyse", analyse)
    return runs


@pytest.mark.parametrize("n", [0, 1, 6])
def test_a_newer_save_stops_the_run_and_is_what_gets_shown(state, monkeypatch, n):
    runs = saves(state, monkeypatch, n)
    r = state.open(state.board_file)
    assert len(runs) == n + 1 and r["board"]["fingerprint"]["sha1"] == state.sha1 == file_fingerprint(state.board_file)["sha1"]
    assert state.history.seq == 0  # the versions in between were never shown


def test_a_file_that_never_rests_is_refused_and_the_old_result_stays(state, monkeypatch):
    state.open(state.board_file)
    was = state.result
    runs = saves(state, monkeypatch, 10**6)
    with pytest.raises(RuntimeError, match="keeps changing"):
        state.open(state.board_file)
    assert state.result is was and len(runs) == 13 and runs[-1] is None


def test_touching_the_file_without_a_change_stops_nothing(tmp_path):
    p = tmp_path / "b"
    p.write_text("a")
    step = Pace().step(p, file_fingerprint(p)["sha1"])
    step()
    time.sleep(0.01)
    p.touch()
    step()
    p.write_text("b")
    with pytest.raises(Superseded):
        step()


def test_the_pause_ends_with_the_quick_look_and_is_bounded_for_the_whole_run(tmp_path):
    p, pace = tmp_path / "b", Pace()
    p.write_text("a")
    step = pace.step(p, file_fingerprint(p)["sha1"])
    pace.idle.clear()
    threading.Timer(0.2, pace.idle.set).start()
    t = time.monotonic()
    step()
    assert 0.15 < time.monotonic() - t < 1
    pace.idle.clear()
    for _ in range(3):
        step()
    assert time.monotonic() - t < MAX_PAUSE_S + 0.6
