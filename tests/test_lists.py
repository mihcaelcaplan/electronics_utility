"""The order in which the user is told about problems. Most people mend the first three; what stands below may never be read."""

import random

import pytest
from boards import CLOCK_ROLES, Pcb, half_bridge

from emc_advisor.analysis import analyse


def rows(res) -> list[str]:
    return res["lists"]["main"] + [i for t in res["lists"]["notes"]["by_type"] for i in t["ids"]]


def many_clocks(far: list[float]) -> Pcb:
    """Clocks that each change layer once, 14 mm apart, with a ground via ``far`` mm away from that place. Alike in everything else."""
    b = Pcb(14 * len(far) + 6, 40)
    for k, d in enumerate(far):
        x = 10 + 14 * k
        b.via(f"CLK{k}", (x, 20)).track(f"CLK{k}", "F.Cu", (x, 20), (x, 8)).track(f"CLK{k}", "B.Cu", (x, 20), (x, 32)).via("GND", (x + d, 20))
    for l in b.layers[1:-1]:
        b.pour("GND", l)
    return b


def cut_clocks(wide: list[float]) -> Pcb:
    """Clocks that each cross one gap in the plane below, ``wide`` mm wide."""
    b = Pcb(14 * len(wide) + 6, 40, layers=2)
    for k in range(len(wide)):
        b.track(f"CLK{k}", "F.Cu", (10 + 14 * k, 5), (10 + 14 * k, 35))
    return b.pour("GND", "B.Cu", holes=[[(6 + 14 * k, 20), (14 + 14 * k, 20), (14 + 14 * k, 20 + w), (6 + 14 * k, 20 + w)] for k, w in enumerate(wide)])


@pytest.mark.parametrize("make, check, sizes", [(many_clocks, "return_via", [1.8, 2.6, 3.5, 4.6, 6.0]), (cut_clocks, "return_gap", [0.8, 1.6, 3.0, 5.0, 8.0])], ids=["return via", "gap"])
@pytest.mark.parametrize("seed", range(3))
def test_the_worse_of_two_alike_comes_first(tmp_path, make, check, sizes, seed):
    """Five clocks with the same kind of fault, alike but for its size, laid out in any order. The list goes by size. Wrong: the user mends
    a trifle and leaves the real one."""
    random.Random(seed).shuffle(sizes := list(sizes))
    res = analyse(make(sizes).save(tmp_path, roles=CLOCK_ROLES | {f"CLK{k}": "clock" for k in range(5)}))[1]
    got = {f["id"]: f for f in res["findings"] if f["check"] == check}
    order = [sizes[int(got[i]["nets"][0][3:])] for i in rows(res) if i in got]
    assert len(order) >= 3 and order == sorted(order, reverse=True)


def test_nothing_found_is_kept_quiet(tmp_path):
    """The main list holds a handful. Whatever else was found is in the notes, or named by the entry it was taken together with. Wrong: a
    fault that the tool knows of and never shows."""
    for n, b in enumerate((many_clocks([3, 4, 5, 6, 6.5, 3.4, 4.4, 5.4]), cut_clocks([1, 2, 3, 4, 5, 6, 7]), half_bridge(cap=(34, 24)))):
        res = analyse(b.save(tmp_path / str(n), roles={"GND": "ground", **{f"CLK{k}": "clock" for k in range(8)}}))[1]
        shown = rows(res)
        assert len(res["lists"]["main"]) <= res["lists"]["main_max"] and len(set(shown)) == len(shown)
        by_id = {f["id"]: f for f in res["findings"]}
        assert set(shown) <= set(by_id) and shown
        for f in res["findings"]:
            top = by_id[f["merged_into"]] if f["merged_into"] else f
            entry = (top.get("entry") or {}).get("ids") or [top["id"]]
            assert top["id"] in shown or set(entry) & set(shown), f["title"]


def waived(app, folder) -> tuple:
    """Seven clocks over gaps, the worst one waived and the board saved since. (its id, the main list before, the main list now)."""
    board = cut_clocks([5, 3.5, 8, 4, 6, 7, 9]).save(folder, roles={"GND": "ground", **{f"CLK{k}": "clock" for k in range(7)}})
    first = app.open(board)["lists"]["main"]
    assert len(first) >= 3
    app.ok("POST", "/api/decide", {"id": first[0], "action": "waive", "reason": "measured, it is quiet"})
    assert set(app.ok("GET", "/api/analysis")["lists"]["main"]) >= set(first[1:]) and first[0] not in app.ok("GET", "/api/analysis")["lists"]["main"]
    save(app, board)
    return board, first


def save(app, board) -> None:
    board.write_text(board.read_text() + "\n")
    app.ok("POST", "/api/reanalyse")


def test_a_waived_finding_leaves_the_main_list_and_stays_away(app, tmp_path):
    """The user looked at it and gave a reason. After a save it is still not in the main list, what comes next has moved up, and it stands
    among the waived ones. Taken back and saved again, all is as before. Wrong: the same discussion at every opening, or a waiver nobody
    can undo."""
    board, first = waived(app, tmp_path)
    res = app.ok("GET", "/api/analysis")
    assert first[0] not in res["lists"]["main"] and len(res["lists"]["main"]) == len(first) and res["lists"]["main"][:len(first) - 1] == first[1:]
    assert next(f for f in res["findings"] if f["id"] == first[0])["decision"] == "waived"
    app.ok("POST", "/api/decide", {"id": first[0], "action": "unwaive"})
    save(app, board)
    assert app.ok("GET", "/api/analysis")["lists"]["main"] == first


def test_a_waiver_taken_back_counts_at_once(app, tmp_path):
    """The worst fault of the board is no longer waived. The list is as it was, without another save."""
    _, first = waived(app, tmp_path)
    app.ok("POST", "/api/decide", {"id": first[0], "action": "unwaive"})
    res = app.ok("GET", "/api/analysis")
    assert res["lists"]["main"] == first


def test_a_waiver_taken_back_brings_the_fix_back(app, tmp_path):
    """A via that lacks its ground via was waived, and the board saved since. Taken back, the same fix is offered as before the waiver."""
    board = many_clocks([3, 4, 5]).save(tmp_path, roles={"GND": "ground", **{f"CLK{k}": "clock" for k in range(8)}})
    fix = lambda i: (next(f for f in app.ok("GET", "/api/analysis")["findings"] if f["id"] == i).get("preview") or {}).get("vias")  # noqa: E731
    mine = next(f["id"] for f in app.open(board)["findings"] if (f.get("preview") or {}).get("vias"))
    had = [v["at"] for v in fix(mine)]
    app.ok("POST", "/api/decide", {"id": mine, "action": "waive", "reason": "measured, it is quiet"})
    save(app, board)
    app.ok("POST", "/api/decide", {"id": mine, "action": "unwaive"})
    assert [v["at"] for v in fix(mine) or []] == had
