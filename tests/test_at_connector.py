"""One entry in the list per connector: its parts keep their ids and are decided one by one."""

from __future__ import annotations

from pathlib import Path

import pytest
from shapely.geometry import Point, Polygon

from emc_advisor import server
from emc_advisor.analysis import analyse
from emc_advisor.at_connector import TYPE, connector_of, parts
from emc_advisor.findings import MAIN_MAX, Finding, rank
from emc_advisor.fixes import PLACE_GAP_MM, FixPlan, NewVia, Rejected, clear_places
from emc_advisor.project import load_setup

from .test_connector_vias import FAR_VIA, clamp, jack
from .test_return_path import C4, GND, make

TWO_CLAMPS = [jack(), clamp(), clamp((20, 28), "D2", "AUX2"), jack((14, 28), "AUX2", "J2"), clamp((14, 13), "D3"), FAR_VIA]  # D1 and D3 at J1, D2 alone at J2


@pytest.fixture()
def board(tmp_path) -> Path:
    return make(tmp_path, C4, {"In1.Cu": [GND]}, TWO_CLAMPS)


def entries(r: dict) -> dict[str, list[str]]:
    return {f["entry"]["connector"]: [p["key"] for p in parts(r["findings"], f)] for f in r["findings"] if f["entry"]}


def test_what_belongs_to_one_connector_is_one_entry_and_connectors_stay_apart(board):
    r = analyse(board)[1]
    assert not r["errors"] and set(entries(r)) == {"J1"}
    mine = entries(r)["J1"]
    assert {"D1", "D3"} <= set(mine) and not any("D2" in k or "J2" in k for k in mine)
    rows = r["lists"]["main"] + [i for t in r["lists"]["notes"]["by_type"] for i in t["ids"]]
    assert len(rows) == sum(not f["merged_into"] for f in r["findings"]) - len(mine) + 1 and len(rows) == len(set(rows))
    title = next(f["entry"]["title"] for f in r["findings"] if f["entry"])
    assert title.startswith("J1: ") and "D1" in title and "D3" in title


def finding(check: str, key: str, ref: str = "", severity: float = 0.9, **extra) -> Finding:
    con = {"connector": ref} if check == "io_ground" else {}
    metric = "filter parts on net" if check == "connector" else "mm"
    return Finding(check, key, key, "", metric, 5.0, "mm", 1.0, severity=severity, confidence=1.0, nets=[key], refs=[ref or key], extra={**con, **extra}, aggressor=1.0, subject=key)


def test_other_checks_never_join_an_entry():
    for check in ("hot_loop", "return_gap", "return_via", "switch_node", "edge_decap", "stitching", "isolation"):
        assert connector_of(finding(check, "x", "J1", connector="J1")) == ""


def test_the_entry_has_the_place_of_its_most_important_part_and_nothing_important_is_hidden():
    lines = [finding("connector", f"J{i}:USB{i}", f"J{i}", 0.9 - i / 100, role="fast_digital", exposed="a USB line") for i in range(1, 8)]
    alone = [f.id for f in rank([*lines]) if f.list == "main"]
    assert len(alone) == MAIN_MAX
    note = finding("io_ground", "D1", "J1", 0.01)
    out = rank([note, *lines])
    main = [f for f in out if f.list == "main"]
    assert [f.id for f in main if not f.folded] == alone  # the small part took no place
    assert main[:2] == [lines[0], note] and note.folded and note.entry == lines[0].entry and "J1" in note.list_reason
    # two important ones at one connector take one place, so the next in line comes in
    second = finding("connector", "J1:AUDIO", "J1", 0.89, role="switch_node", exposed="a loud line")
    main = [f for f in rank([second, *lines]) if f.list == "main"]
    assert len([f for f in main if not f.folded]) == MAIN_MAX and len(main) >= MAIN_MAX


def test_without_two_things_at_one_connector_the_order_is_that_of_before():
    fs = [finding("connector", f"J{i}:N{i}", f"J{i}", 0.9 - i / 50, role="fast_digital", exposed="a USB line") for i in range(1, 9)]
    rank(fs)
    assert [f.turn for f in fs] == [f.place for f in fs] and not any(f.entry for f in fs)


# ---- decisions --------------------------------------------------------------------------------------------


@pytest.fixture()
def client(board, monkeypatch):
    from fastapi.testclient import TestClient

    good = lambda path, vias, tracks=None, zones=None, moves=None, build=None: {x.key: {"ok": True, "errors": [], "warnings": [], "notes": []} for x in [*vias, *(tracks or []), *(zones or [])]}  # noqa: E731
    monkeypatch.setattr(server, "verify", good)
    monkeypatch.setattr(server.state, "start_check", lambda: None)
    c = TestClient(server.app)
    c.board = board
    c.post("/api/open", json={"path": str(board)}).raise_for_status()
    for f in server.state.result["findings"]:
        if f.get("preview"):
            f["preview"]["drc"] = "passed"
    return c


def ids(r: dict) -> dict[str, str]:
    return {f["key"]: f["id"] for f in r["findings"]}


def test_one_accept_for_all_but_the_refused_part_one_batch_and_one_undo(client, monkeypatch):
    before, r = client.board.read_bytes(), client.get("/api/analysis").json()
    at = ids(r)
    client.post("/api/decide", json={"id": at["D3"], "action": "skip"}).raise_for_status()
    rest = [f["id"] for f in parts(r["findings"], next(f for f in r["findings"] if f["key"] == "D1")) if f["preview"] and f["key"] != "D3"]
    a = client.post("/api/decide", json={"id": rest[0], "ids": rest, "action": "accept"}).json()
    assert {i["finding_id"] for i in a["batch"]["items"]} == set(rest) and at["D3"] not in rest
    monkeypatch.setattr(server.State, "_rules_passed", lambda self, f, offered: f.get("preview") and f["preview"].update(drc="passed"))
    client.post("/api/decide", json={"id": rest[0], "ids": rest, "action": "accept"}).raise_for_status()
    done = client.post("/api/batch/apply", json={"target": "board"})
    done.raise_for_status()
    record, text = done.json()["record"], client.board.read_text()
    spots = {k: next(f for f in r["findings"] if f["key"] == k)["preview"]["vias"][0]["at"] for k in ("D1", "D3")}
    assert "(at {:g} {:g})".format(*spots["D1"]) in text and "(at {:g} {:g})".format(*spots["D3"]) not in text
    client.post("/api/batch/rollback", json={"batch_id": record["id"]}).raise_for_status()
    assert client.board.read_bytes() == before


def test_a_part_without_a_fix_accepts_nothing(client):
    r = client.get("/api/analysis").json()
    bare = next(f for f in r["findings"] if f["key"] == "D2")
    next(f for f in server.state.result["findings"] if f["key"] == "D2")["preview"] = None
    assert client.post("/api/decide", json={"id": ids(r)["D1"], "ids": [bare["id"]], "action": "accept"}).status_code == 409
    assert load_setup(client.board).accepted == []


def test_a_waived_part_leaves_the_entry_and_its_waiver_is_kept(client):
    r = client.get("/api/analysis").json()
    n, at = len(parts(r["findings"], next(f for f in r["findings"] if f["key"] == "D1"))), ids(r)
    a = client.post("/api/decide", json={"id": at["D3"], "action": "waive", "reason": "not used"}).json()
    assert load_setup(client.board).waivers.keys() == {at["D3"]}
    listed = a["lists"]["main"] + [i for t in a["lists"]["notes"]["by_type"] for i in t["ids"]]
    assert at["D3"] not in listed and len(parts(a["findings"], next(f for f in a["findings"] if f["key"] == "D1"))) in (n - 1, 1)
    again = analyse(client.board)[1]  # and it is the same after a fresh look at the board
    assert next(f for f in again["findings"] if f["key"] == "D3")["decision"] == "waived" and "D3" not in str(entries(again))


def test_the_agent_sees_each_part_under_its_own_id(board):
    pytest.importorskip("mcp")
    from emc_advisor import mcp

    r = analyse(board)[1]
    f = next(f for f in r["findings"] if f["entry"])
    text = "\n".join(mcp._entry(r, f, 1))
    assert text.startswith("1. J1: ") and all(f"f:{i}" in text for i in f["entry"]["parts"])
    alone = next(f for f in r["findings"] if not f["entry"] and not f["merged_into"])
    assert mcp._entry(r, alone, 2) == [mcp._finding(alone, 2)]
    assert TYPE in {t["type"] for t in r["lists"]["notes"]["by_type"]} or f["list"] == "main"


# ---- the place for a protection part and the new vias -----------------------------------------------------


PLACE = {"status": "found", "connector": "J1", "notes": [], "ground_via": None, "square": {"layer": "F.Cu", "corners": [[10, 10], [12, 10], [12, 12], [10, 12]]}}


def plan(*at) -> FixPlan:
    vias = [NewVia(p, 0.6, 0.3, "GND", ("F.Cu", "B.Cu"), [f"pad{i}"]) for i, p in enumerate(at)]
    return FixPlan("f", "io_ground", "", vias, [], "", 3.0, 0.2, "mm")


def test_a_via_on_a_marked_place_is_planned_again_clear_of_it():
    asked = []

    def again(rejected):
        asked.append(rejected)
        return {"a": plan((13.0, 11))}

    free = {"a": plan((14, 11))}
    assert clear_places(free, {"x": PLACE}, Rejected(), again) is free and not asked  # nothing in the way costs nothing
    out = clear_places({"a": plan((11, 11))}, {"x": PLACE}, Rejected(), again)
    assert Polygon(PLACE["square"]["corners"]).distance(Point(out["a"].vias[0].at)) >= 0.3 + PLACE_GAP_MM - 1e-3
    assert "GND@11.5,11/0.600" in asked[0] and "protection part at J1" in asked[0].why("GND@11.5,11/0.600") and "GND@14,11/0.600" not in asked[0]


def test_where_only_one_fits_the_more_important_one_keeps_the_room():
    was = {"a": plan((11, 11))}
    first = {**PLACE}
    assert clear_places(was, {"x": first}, Rejected(), lambda rejected: {}, {"x": 1, "a": 2}) == {} and first["status"] == "found"
    second = {**PLACE}
    assert clear_places(was, {"x": second}, Rejected(), lambda rejected: {}, {"x": 2, "a": 1}) is was
    assert second["status"] == "taken" and second["square"] is None and "Write that fix first" in second["text"] and PLACE["square"]


def test_a_fix_elsewhere_never_loses_a_via_to_a_mark():
    was, place = {"a": plan((11, 11)), "b": plan((30, 30))}, {**PLACE}
    out = clear_places(was, {"x": place}, Rejected(), lambda rejected: {"a": plan((13, 11))}, {"x": 1, "a": 2, "b": 3})
    assert out is was and place["status"] == "taken"  # the new round would have cost b its via


def test_the_return_via_of_a_fast_line_stays_within_its_limit():
    def back(*at_reach):
        return FixPlan("f", "return_vias", "", [NewVia(at, 0.6, 0.3, "GND", ("F.Cu", "B.Cu"), ["via1"], reach=r) for at, r in at_reach], [], "", 3.0, 0.2, "mm")

    was, order = {"a": back(((11, 11), 0.8))}, {"x": 1, "a": 2}  # the mark's own finding comes first in the list
    place = {**PLACE}
    assert clear_places(was, {"x": place}, Rejected(), lambda rejected: {"a": back(((13, 11), 1.6))}, order) is was
    assert place["status"] == "taken" and place["square"] is None
    place = {**PLACE}  # another spot within the limit: both stay
    new = clear_places(was, {"x": place}, Rejected(), lambda rejected: {"a": back(((13, 11), 1.4))}, order)
    assert new["a"].vias[0].reach == 1.4 and place["status"] == "found"


def test_only_the_place_in_the_way_is_given_up():
    far = {**PLACE, "connector": "J2", "square": {"layer": "F.Cu", "corners": [[30, 30], [32, 30], [32, 32], [30, 32]]}}
    was, places = {"a": plan((11, 11)), "b": plan((31, 31))}, {"x": {**PLACE}, "y": far}

    def both(rejected):
        out = {"b": plan((33, 31)) if "GND@31,31/0.600" in rejected else plan((31, 31))}
        return out if "GND@11,11/0.600" in rejected else {"a": plan((11, 11)), **out}

    new = clear_places(was, places, Rejected(), both, {"a": 1, "x": 2, "y": 3, "b": 4})
    assert new["a"].vias[0].at == (11, 11) and new["b"].vias[0].at == (33, 31)
    assert places["x"]["status"] == "taken" and places["y"]["status"] == "found"
