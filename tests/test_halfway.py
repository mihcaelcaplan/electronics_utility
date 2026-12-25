"""What an agent hears while somebody is in the middle of an edit, and what it hears about results that a torn net hides."""

import copy
import time

import pytest
from boards import CLOCK_ROLES, Pcb, clock_board
from conftest import serving
from test_agent import Agent, _stand_in

HOLD = 6


@pytest.fixture(scope="module")
def slow(tmp_path_factory):
    with pytest.MonkeyPatch.context() as m:
        m.setenv("EMC_ADVISOR_HOLD_S", str(HOLD))
        with serving(tmp_path_factory.mktemp("own")) as app:
            m.setenv("EMC_ADVISOR_URL", app.url)
            with _stand_in():
                from emc_advisor import mcp as tools
                yield app, Agent(tools)


def gap_board() -> Pcb:
    """The clock's second half runs over a slot in the ground under it."""
    b = clock_board()
    for z in b.pours:
        z.holes = [[(23, 5), (26, 5), (26, 25), (23, 25)]]
    return b


@pytest.fixture
def desk(slow, tmp_path):
    app, agent = slow
    board = gap_board().save(tmp_path, roles=CLOCK_ROLES)
    app.open(board)
    app.checked()
    agent.session()
    agent.wait_for_changes(None, timeout_s=1)

    def save(b: Pcb) -> None:
        time.sleep(0.05)
        board.write_text(b.text())

    def hear(s: float) -> str:
        return agent.wait_for_changes(None, timeout_s=s)
    return save, hear, agent


def without_half(b: Pcb) -> Pcb:
    b = copy.deepcopy(b)
    b.tracks = [t for t in b.tracks if not (t[0] == "CLK" and t[1] == "B.Cu")]
    return b


def test_a_tear_that_is_mended_is_never_told(desk):
    """A trace taken out, saved, and put back. Wrong: an alarm about an open net while the user is drawing it again."""
    save, hear, _ = desk
    save(without_half(gap_board()))
    said = hear(3)
    assert "HALFWAY" in said and "CLK" in said and "b:" not in said, said
    save(gap_board())
    said = hear(HOLD + 3)
    assert "Nothing new" in said and "HALFWAY" not in said, said


def test_a_tear_that_stays_is_told_and_is_no_repair(desk):
    """The trace stays away. It is told after the wait; the gap it ran over is not solved by that. Then it comes back as it was, and later over
    whole ground. Wrong: "no longer reported" for a net that is open, "new" for an old result, or no word when it is really solved."""
    save, hear, _ = desk
    t = time.monotonic()
    save(without_half(gap_board()))
    said = hear(30)
    if "NO LONGER JOINED" not in said:
        said += hear(20)
    assert time.monotonic() - t >= HOLD - 0.5
    assert "b:" in said and "CANNOT BE JUDGED" in said and "no repair" in said and "NO LONGER REPORTED" not in said, said
    save(gap_board())
    said = hear(20) + hear(10)
    assert "BACK AGAIN" in said and "not new" in said and not [x for x in said.splitlines() if x.strip().startswith(("NEW", "QUICK NEW")) and "gap" in x], said


def test_a_net_that_is_whole_again_without_the_fault_is_solved(desk):
    save, hear, _ = desk
    save(without_half(gap_board()))
    said = hear(30) + hear(5)
    assert "CANNOT BE JUDGED" in said, said
    b = without_half(gap_board())
    for z in b.pours:
        z.holes = []
    b.track("CLK", "B.Cu", (30, 15), (20, 15))
    save(b)
    said = hear(20) + hear(10)
    assert "NO LONGER REPORTED" in said, said


def test_a_whole_edit_is_told_at_once(desk):
    save, hear, _ = desk
    b = without_half(gap_board())
    b.track("CLK", "B.Cu", (30, 15), (30, 27), (20, 27), (20, 15))
    t = time.monotonic()
    save(b)
    said = hear(20)
    assert "b:" in said and "HALFWAY" not in said and time.monotonic() - t < HOLD - 1, said
