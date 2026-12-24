"""Advice about what is on the board and nothing else: a layout that is not finished is said to be one, no via is offered where the ground is
there already, and a protection part is only offered with a place for it and a voltage it can stand."""

import re

import pytest
from boards import Pcb, usb_board
from shapely.geometry import Point, Polygon, box
from test_usb import socket

from emc_advisor.analysis import analyse

NETS = 12


def rows(routed: int, parked=()) -> Pcb:
    """Twelve nets, each from the left capacitor of a row to the right one; the first ``routed`` have their track. ``parked`` parts stand below the board."""
    b = Pcb(40, 40)
    for k in range(NETS):
        y = 3 + 3 * k
        b.cap(f"C{k + 1}", (10, y), "GND", f"S{k}").cap(f"C{k + 101}", (25, y), f"S{k}", "GND")
        if k < routed:
            b.track(f"S{k}", "F.Cu", (10.8, y), (24.2, y))
    for ref, x in parked:
        b.cap(ref, (x, 60), "S0", "GND")
    return b.pour("GND", "F.Cu").pour("GND", "B.Cu")


def run(b: Pcb, folder, edit=lambda t: t, **setup) -> dict:
    p = b.save(folder, **setup)
    p.write_text(edit(p.read_text()))
    res = analyse(p)[1]
    assert not res["errors"], res["errors"]
    return res


@pytest.mark.parametrize("routed, code", [(0, "not_routed"), (4, "not_routed"), (9, "partly_routed"), (NETS, None)])
def test_a_board_that_is_not_routed_is_said_to_be_one(tmp_path, routed, code):
    """The number of nets without their track is known from the drawing, and so is that of all nets with two ends (GND has its pour). It is the
    first thing said, and nothing is said once all are routed. Wrong: the user reads distances of a layout that does not exist."""
    says = [w for w in run(rows(routed), tmp_path)["warnings"] if w["code"] in ("not_routed", "partly_routed")]
    assert [w["code"] for w in says] == ([code] if code else [])
    if code:
        assert f"{NETS - routed} of its {NETS + 1} nets" in says[0]["message"]
        assert run(rows(routed), tmp_path)["warnings"][0]["code"] == code


def chip(cap_at, more=()) -> Pcb:
    """A chip whose supply pin has one capacitor, at ``cap_at``; its track is there only where the capacitor stands on the board."""
    b = Pcb()
    b.part("U1", "STM32F103", "Package_QFP:LQFP-48", (10, 10), [("1", (0, 0), (.4, .6), "+3V3", "VDD", "power_in"), ("2", (0, 2), (.4, .6), "GND", "VSS", "power_in"),
                                                               *((str(k), (6, k), (.4, .6), f"IO{k}", f"PA{k}", "bidirectional") for k in range(3, 14))])
    b.cap("C1", cap_at, "+3V3", "GND").via("GND", (9, 12)).track("GND", "F.Cu", (9, 12), (10, 12))
    for k, at in enumerate(more):
        b.cap(f"C{k + 2}", at, "+3V3", "GND")
    if cap_at[1] < 30:
        b.track("+3V3", "F.Cu", (10, 10), (cap_at[0] - .8, cap_at[1])).via("GND", (cap_at[0] + .8, cap_at[1] + 1.5)).track("GND", "F.Cu", (cap_at[0] + .8, cap_at[1]), (cap_at[0] + .8, cap_at[1] + 1.5))
    return b.pour("GND", "In1.Cu").pour("GND", "In2.Cu")


ROLES = {"GND": "ground", "+3V3": "power"}


def test_nothing_is_measured_to_a_part_beside_the_board(tmp_path):
    """A capacitor 20 mm away on the board is a finding. The same capacitor below the edge, not connected, is not on the board: it is named as such
    and no finding names it. Wrong: "the nearest capacitor is 30 mm away", of a part that waits for its place."""
    near = run(chip((30, 10)), tmp_path / "on", roles=ROLES)
    assert any("C1" in f["refs"] for f in near["findings"]) and not any(w["code"] == "parts_outside" for w in near["warnings"])
    off = run(chip((15, 40), [(20, 40), (25, 40)]), tmp_path / "off", roles=ROLES)
    (w,) = (w for w in off["warnings"] if w["code"] == "parts_outside")
    assert w["message"].startswith("3 of 4 parts stand outside") and all(f"C{k}" in w["message"] for k in (1, 2, 3))
    assert not [f for f in off["findings"] if {"C1", "C2", "C3"} & set(f["refs"]) or "+3V3" in f["nets"]]


def test_a_part_that_hangs_over_the_edge_is_on_the_board(tmp_path):
    """An edge connector reaches over the outline, and a part outside that is wired belongs to the board. Wrong: a finished board is called unfinished."""
    b = chip((30, 10))
    b.cap("C5", (30, 30), "+3V3", "GND", turn=90)  # one pad inside, one outside
    b.cap("C6", (20, 33), "+3V3", "GND").track("+3V3", "F.Cu", (10, 10), (19.2, 33))
    assert not any(w["code"] == "parts_outside" for w in run(b, tmp_path, roles=ROLES)["warnings"])


def connector(lib: str, via_at, slit: bool = False, tabs: str = "") -> Pcb:
    """A connector whose ground pad (3, 12), 0.6 mm wide, lies in a pour that leads to a ground via ``via_at``; with ``slit`` only round a cut."""
    b = Pcb()
    pads = [("1", (0, 0), (.6, 1), "GND", "Pin_1"), ("2", (0, 3), (.6, 1), "SCL", "Pin_2"), ("3", (0, 5), (.6, 1), "SDA", "Pin_3")]
    pads += [(tabs, (-1, y), (1, 1.5), "GND", tabs) for y in (-3, 9)] if tabs else []
    b.part("J1", "Conn", lib, (3, 12), pads)
    b.part("U1", "MCU", "Package_SO:SOIC-8", (30, 15), [("1", (0, 0), (.4, .6), "SCL", "SCL"), ("2", (0, 2), (.4, .6), "SDA", "SDA"), ("3", (0, 4), (.4, .6), "GND", "GND", "power_in")])
    b.track("SCL", "F.Cu", (3, 15), (30, 15)).track("SDA", "F.Cu", (3, 17), (30, 17)).via("GND", via_at)
    b.pour("GND", "F.Cu", holes=[[(4, 5), (4.3, 5), (4.3, 14), (4, 14)]] if slit else [])
    for l in b.layers[1:]:
        b.pour("GND", l)
    return b


def new_vias(res: dict) -> list:
    return [v["at"] for f in res["findings"] if f["check"] == "io_ground" and f["preview"] for v in f["preview"]["vias"]]


def test_no_via_where_the_pour_leads_to_one(tmp_path):
    """The pad's pour reaches a via 1.9 mm away: one more beside the pad gains nothing. With a slit between them the pour leads there only round
    the slit, more than 10 mm, and a via on the pad's side is worth its hole. Wrong: holes in the planes for nothing, or a pad called grounded that is not."""
    lib, setup = "Connector_JST:JST_PH_B3B", {"cables": ["J1"]}
    assert not new_vias(run(connector(lib, (5.5, 12)), tmp_path / "a", **setup))
    vias = new_vias(run(connector(lib, (5.5, 12), slit=True), tmp_path / "b", **setup))
    assert vias and all(x < 4 for x, _ in vias)


def test_soldering_tabs_need_no_via(tmp_path):
    """The two tabs of a plastic wire-to-board connector hold it down: no current of the cable flows there, whatever the symbol calls them. The same tabs
    on a socket with a metal shell carry the current of the cable's screen. Wrong: holes beside tabs, or a shield without a ground."""
    far = (3, 12.9)  # the via serves the ground pin; the tabs are far from any
    seen = lambda lib, where: {p["at"][1] for f in run(connector(lib, far, tabs="SHIELD"), tmp_path / where)["findings"] if f["check"] == "io_ground" for p in f["extra"]["pads"]}  # noqa: E731
    assert not seen("Connector_JST:JST_SH_SM03B-SRSS-TB", "jst")
    assert seen("Connector_USB:USB_Micro-B", "usb") == {9, 21}


def plain_socket() -> Pcb:
    """The USB socket of test_usb.py and its controller, with nothing else on the board."""
    b = socket(0)
    b.parts, b.vias, b.tracks = b.parts[:2], b.vias[:1], b.tracks[:3]
    return b


def entries(res: dict) -> list[dict]:
    return [p for f in res["findings"] if (p := f.get("esd_place")) and p["status"] != "see"]


def test_no_place_under_the_shell_of_the_socket(tmp_path):
    """A socket drawn 12 mm deep without a courtyard covers that much of the board. The place for the protection part lies beside it; without the drawing
    it would lie where the shell is. Wrong: the part cannot be soldered."""
    shell = (-3, 5, 12, 25)
    corners = [(shell[0], shell[1]), (shell[2], shell[1]), (shell[2], shell[3]), (shell[0], shell[3])]

    def drawn(text: str) -> str:
        lines = "".join(f'\t\t(fp_line (start {a[0] - 3} {a[1] - 15}) (end {b[0] - 3} {b[1] - 15}) (stroke (width 0.12) (type solid)) (layer "F.SilkS"))\n'
                        for a, b in zip(corners, corners[1:] + corners[:1]))
        return re.sub(r'(\(footprint "Connector_USB[^\n]*\n)', lambda m: m[1] + lines, text, count=1)

    (plain,), (beside,) = entries(run(plain_socket(), tmp_path / "a", roles=ROLES)), entries(run(plain_socket(), tmp_path / "b", drawn, roles=ROLES))
    under = lambda p: Polygon(p["square"]["corners"]).intersection(box(*shell)).area  # noqa: E731
    assert plain["status"] == beside["status"] == "found" and under(plain) > 1
    assert under(beside) < 1e-6 or beside["square"]["side"] == "B"


def network(end: str) -> Pcb:
    """A network socket whose pairs go to a transformer, or straight to a chip."""
    b = Pcb()
    b.part("J1", "RJ45", "Connector_RJ:RJ45_Amphenol", (3, 10), [(str(k + 1), (0, 2 * k), (.6, 1), f"TRD{k // 2}_{'PN'[k % 2]}", f"TRD{k // 2}{'+-'[k % 2]}") for k in range(4)])
    ends = [(str(k + 1), (0, 2 * k), (.6, 1), f"TRD{k // 2}_{'PN'[k % 2]}", f"TD{k}") for k in range(4)] + [(str(k + 5), (8, 2 * k), (.6, 1), f"PHY{k}", f"PD{k}") for k in range(4)]
    b.part("T1" if end == "transformer" else "U2", "H1102" if end == "transformer" else "LAN8720", "Transformer:H1102" if end == "transformer" else "Package_DFN:QFN-24", (15, 10), ends)
    for k in range(4):
        b.track(f"TRD{k // 2}_{'PN'[k % 2]}", "F.Cu", (3, 10 + 2 * k), (15, 10 + 2 * k))
    return b.pour("GND", "In1.Cu").pour("GND", "In2.Cu")


def test_protection_has_to_fit_the_voltage(tmp_path):
    """Before its transformer a network line may stand at the 48 V or more that feed a device over the cable, and the transformer keeps it apart from the
    board: no part to ground is advised there. Straight at a chip one is, for more than the line carries. A USB line has its own fixed level.
    Wrong: a 5 V clamp on a 54 V line conducts until it burns."""
    roles = {"GND": "ground", **{f"TRD{k}_{s}": "fast_digital" for k in (0, 1) for s in "PN"}}
    lines = lambda b, d, r: [f for f in run(b, tmp_path / d, roles=r)["findings"] if f["check"] == "connector"]  # noqa: E731
    assert not lines(network("transformer"), "t", roles)
    straight = lines(network("chip"), "c", roles)
    assert straight and all("working voltage has to be above" in f["fix"] for f in straight)
    named = {**{n: r for n, r in roles.items() if n != "TRD0_P"}, "TRD_400V_P": "fast_digital"}
    fixes = {f["nets"][0]: f["fix"] for f in run(network("chip"), tmp_path / "h", lambda t: t.replace('"TRD0_P"', '"TRD_400V_P"'), roles=named)["findings"] if f["check"] == "connector"}
    assert fixes["TRD_400V_P"].startswith("No part is named") and "ESD part" in fixes["TRD1_P"]
    assert all("voltage" not in f["fix"] for f in lines(usb_board(4.4), "u", {}))


def test_every_marked_entry_has_its_place(tmp_path):
    """An entry for a protection part shows where: a square on the board, clear of the vias that the fixes offered beside it would add."""
    res = run(plain_socket(), tmp_path, roles=ROLES)
    (p,) = entries(res)
    square = Polygon(p["square"]["corners"])
    assert box(0, 0, 40, 30).covers(square)
    assert all(square.distance(Point(v["at"])) >= v["size"] / 2 for f in res["findings"] if f["preview"] for v in f["preview"]["vias"])
