"""Net-role inference on small synthetic parts: switch pins, debug ports, fast interfaces, UARTs,
net classes and converter rails."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from emc_advisor.board import load_board, net_bridges, parse_ohms
from emc_advisor.roles import (AGGRESSOR_WEIGHT, FAST_ROLES, PLANE_GAP_ROLES, _netclass_role, connector_candidates, infer_roles, is_connector, is_crystal,
                               is_ic, isolation_domains, reference_nets)


def board_of(tmp_path: Path, parts: list[tuple], classes: dict | None = None):
    """parts: (ref, value, [(pin function, net[, pin type]), ...][, library id])."""
    nets = sorted({pin[1] for part in parts for pin in part[2] if pin[1]})
    ids = {n: i + 1 for i, n in enumerate(nets)}
    s = '(kicad_pcb (version 20241229) (generator "test") (general (thickness 1.6)) (layers (0 "F.Cu" signal) (2 "B.Cu" signal))(net 0 "")'
    s += "".join(f'(net {i} "{n}")' for n, i in ids.items())
    for k, (ref, value, pins, *lib) in enumerate(parts):
        pads = "".join(
            f'(pad "{i + 1}" smd rect (at {i} 0) (size 0.5 0.5) (layers "F.Cu") (net {ids[n]} "{n}") (pinfunction "{f}") '
            f'(pintype "{t[0] if t else "passive"}") (uuid "p{k}-{i}"))'
            for i, (f, n, *t) in enumerate(pins)
        )
        s += (f'(footprint "{lib[0] if lib else "t:X"}" (layer "F.Cu") (uuid "f{k}") (at 0 {k * 5}) (property "Reference" "{ref}" (at 0 0)) '
              f'(property "Value" "{value}" (at 0 0)) {pads})')
    p = tmp_path / "t.kicad_pcb"
    p.write_text(s + ")")
    if classes is not None:
        (tmp_path / "t.kicad_pro").write_text(json.dumps({"net_settings": classes}))
    return load_board(p)


def roles_of(tmp_path: Path, parts: list[tuple], classes: dict | None = None) -> dict:
    return infer_roles(board_of(tmp_path, parts, classes))


def two(ref: str, a: str, b: str, value: str = "x") -> tuple:
    return (ref, value, [("", a), ("", b)])


MCU = [("VDD", "+3V3"), ("VSS", "GND"), ("PA0", "/A"), ("PB1", "/B"), ("PC2", "/C")]


# ---- debug and boot pins are not switch nodes ------------------------------------------------


@pytest.mark.parametrize("pin", ["SWDIO", "SWCLK", "SWD", "SWO"])
def test_debug_pins_are_slow_not_switch_nodes(tmp_path, pin):
    r = roles_of(tmp_path, [("U1", "MCU", [*MCU, (pin, f"/{pin}"), (pin, f"Net-(U1-{pin})")])])
    for net in (f"/{pin}", f"Net-(U1-{pin})"):
        assert r[net].role == "slow_digital" and "debug" in r[net].reason


def test_port_h_and_boot_pins_of_a_microcontroller(tmp_path):
    pins = [*MCU, ("PH0", "Net-(U1-PH0)"), ("PH1", "/LED"), ("BOOT0", "/BOOT0"), ("OUT1", "/OUT1")]
    r = roles_of(tmp_path, [("U1", "STM32", pins), ("U2", "RP2040", [("BOOTSEL", "/BSEL"), ("GND", "GND")])])
    assert not [n for n, x in r.items() if x.role == "switch_node"]
    assert r["/BOOT0"].role == "slow_digital"


def test_microcontroller_with_its_own_switching_regulator(tmp_path):
    """An LX pin on a microcontroller is real, but it does not make BOOT0 a bootstrap pin."""
    r = roles_of(tmp_path, [("U1", "STM32U5", [*MCU, ("VLXSMPS", "/VLX"), ("BOOT0", "Net-(U1-BOOT0)")]), two("L1", "/VLX", "/VDD11")])
    assert r["/VLX"].role == "switch_node"
    assert r["Net-(U1-BOOT0)"].role != "switch_node"


@pytest.mark.parametrize("sw,bst", [("SW", "BST"), ("SW1", "BST1"), ("LX", "BS"), ("PH", "BOOT"), ("PHASE", "BOOT"), ("SW", "CB"), ("LX1", "BOOT")])
def test_real_converter_pins_still_work(tmp_path, sw, bst):
    pins = [("VIN", "+12V"), ("GND", "GND"), (sw, "/N1"), (bst, "/N2"), ("FB", "/FB"), ("EN", "+12V")]
    r = roles_of(tmp_path, [("U1", "TPS54331", pins), two("L1", "/N1", "/VOUT"), two("C1", "/N1", "/N2")])
    assert r["/N1"].role == "switch_node" and r["/N1"].confidence >= 0.8  # the hot-loop check needs 0.8
    assert r["/N2"].role == "switch_node"


def test_ph_pin_counts_with_converter_evidence_only(tmp_path):
    inductor = roles_of(tmp_path, [("U1", "X", [("VIN", "+5V"), ("GND", "GND"), ("PH", "/P")]), two("L1", "/P", "/OUT")])
    pins = roles_of(tmp_path, [("U1", "X", [("PVIN", "+5V"), ("GND", "GND"), ("PH", "/P"), ("VSENSE", "/S")])])
    motor = roles_of(tmp_path, [("U1", "DRV8838", [("VM", "+5V"), ("GND", "GND"), ("PH", "/DIR"), ("EN", "/E")])])
    assert inductor["/P"].role == pins["/P"].role == "switch_node"
    assert motor["/DIR"].role != "switch_node"


def test_class_d_outputs_and_buck_output_pin(tmp_path):
    """Bootstrap pins make OUT a half-bridge on an amplifier, not on a buck that has its own SW pin."""
    amp = roles_of(tmp_path, [("U1", "TPA3116", [("PVCC", "+24V"), ("GND", "GND"), ("OUTPL", "/OP"), ("BSPL", "/BP"), ("OUTNL", "/ON"), ("BSNL", "/BN")]),
                              two("C1", "/OP", "/BP"), two("C2", "/ON", "/BN")])
    assert {amp[n].role for n in ("/OP", "/ON", "/BP", "/BN")} == {"switch_node"}
    buck = roles_of(tmp_path, [("U1", "X", [("VIN", "+12V"), ("GND", "GND"), ("SW", "/S"), ("BST", "/B"), ("OUT", "/RAIL")]), two("L1", "/S", "/RAIL")])
    assert buck["/RAIL"].role == "power"


# ---- fast interfaces ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "net,role",
    [
        ("/DDR_DQ0", "fast_digital"), ("/DDR_DQS0_P", "fast_digital"), ("/DDR3_DM1", "fast_digital"), ("/DDR_A13", "fast_digital"),
        ("/DDR_CAS_N", "fast_digital"), ("/DDR4-PS.BA0", "fast_digital"), ("/DRAM/SA3", "fast_digital"), ("/DDR_CK_P", "clock"), ("/DDR_CK_N", "clock"),
        ("/HDMI_D0_P", "fast_digital"), ("/HDMI/TMDS_D2-", "fast_digital"), ("/HDMI_CLK+", "clock"), ("/HDMI_HPD", "slow_digital"),
        ("/LVDS0_P", "fast_digital"), ("/CSI_D0_P", "fast_digital"), ("/CAM0.CSI0_CLK+", "clock"), ("/DSI_D1_N", "fast_digital"),
        ("/SGMII_TX_P", "fast_digital"), ("/SATA_RXN", "fast_digital"), ("/PCIE_TX0_P", "fast_digital"), ("/PCIE_CLKREQ", "slow_digital"),
        ("/RGMII_TXC", "clock"), ("/RGMII_TXD0", "fast_digital"), ("/RGMII_TX_CTL", "fast_digital"), ("/ETH0.RX2", "fast_digital"),
        ("/RMII_REF_CLK", "clock"), ("/ETH_MDC", "slow_digital"), ("/USB_D_P", "fast_digital"), ("/SD_CMD", "fast_digital"),
        ("/LCD_PCLK", "clock"), ("/CLK_EN", "slow_digital"), ("/VSYNC", "slow_digital"),
    ],
)
def test_interface_names(tmp_path, net, role):
    r = roles_of(tmp_path, [("U1", "A", [("IO", net), ("GND", "GND")]), ("U2", "B", [("X", net), ("GND", "GND")])])[net]
    assert r.role == role, r.reason


@pytest.mark.parametrize("net", ["/D0", "/A0", "/DDR_VREF", "/DDR_ZQ", "/DQ1"])
def test_lone_or_static_names_are_not_fast(tmp_path, net):
    """An Arduino D0 or A0, a 1-Wire DQ, and reference pins of a DDR bus."""
    r = roles_of(tmp_path, [("U1", "MCU", [*MCU, ("IO", net)]), ("J1", "Header", [("Pin_1", net)])])
    assert r[net].role not in ("fast_digital", "clock"), r[net].reason


def test_arduino_header_is_not_a_bus(tmp_path):
    nets = [f"/D{i}" for i in range(14)] + [f"/A{i}" for i in range(6)]
    r = roles_of(tmp_path, [("U1", "ATmega328", [("IO", n) for n in nets]), ("J1", "Header", [("Pin_1", n) for n in nets])])
    assert {r[n].role for n in nets} == {"other"}


def test_parallel_bus_needs_two_ics_or_a_strobe(tmp_path):
    data, addr = [f"/D{i}" for i in range(16)], [f"/A{i}" for i in range(12)]
    r = roles_of(tmp_path, [("U1", "CPU", [("IO", n) for n in data + addr]), ("U2", "SRAM", [("X", n) for n in data + addr])])
    assert {r[n].role for n in data + addr} == {"fast_digital"}
    assert r["/D3"].confidence <= 0.5 and "not known" in r["/D3"].reason
    lcd = [f"/LCD_D{i}" for i in range(8)]
    r = roles_of(tmp_path, [("U1", "MCU", [("IO", n) for n in [*lcd, "/LCD_WR"]]), ("J1", "LCD", [("Pin_1", n) for n in [*lcd, "/LCD_WR"]])])
    assert {r[n].role for n in lcd} == {"fast_digital"}


def test_memory_chip_pins_name_the_net(tmp_path):
    pins = [(f"DQ{i}", f"/N{i}") for i in range(8)] + [("A3", "/M3"), ("~{RAS}", "/M4"), ("CK", "/M5"), ("CKE", "/M6"), ("VREFDQ", "/M7")]
    r = roles_of(tmp_path, [("U2", "MT41K", pins), ("U1", "CPU", [("IO", n) for _, n in pins])])
    assert {r[n].role for n in ("/N0", "/M3", "/M4", "/M6")} == {"fast_digital"}
    assert r["/M5"].role == "clock" and r["/M7"].role not in ("fast_digital", "clock")


# ---- UARTs and chip selects ----------------------------------------------------------------------


@pytest.mark.parametrize("net", ["/UART_TX", "/USART1_RX", "/TXD", "/RX", "/CAN_TX", "/U0TXD", "/SPI_CS", "/FLASH_nCS", "/NSS", "/TX_LED"])
def test_low_rate_lines_rank_below_clocks(tmp_path, net):
    r = roles_of(tmp_path, [("U1", "MCU", [*MCU, ("PA9", net)]), ("U2", "B", [("X", net), ("GND", "GND")])])[net]
    assert r.role == "slow_digital", r.reason
    assert AGGRESSOR_WEIGHT[r.role] < AGGRESSOR_WEIGHT["fast_digital"]


@pytest.mark.parametrize("net", ["/SPI_MOSI", "/SPI0_TX", "/I2S_TX", "/SPDIF_TX", "/RX_IF"])
def test_tx_names_that_are_not_uarts_stay_fast(tmp_path, net):
    r = roles_of(tmp_path, [("U1", "MCU", [*MCU, ("PA9", net)])])[net]
    assert r.role == "fast_digital", r.reason


def test_rmii_group_without_a_prefix_is_fast(tmp_path):
    nets = ["/TXD0", "/TXD1", "/TX_EN", "/RXD0", "/RXD1", "/CRS_DV"]
    r = roles_of(tmp_path, [("U1", "MCU", [("X", n) for n in nets]), ("U2", "PHY", [("X", n) for n in nets])])
    assert {r[n].role for n in nets} == {"fast_digital"}


def test_soft_start_pin_is_not_a_chip_select(tmp_path):
    r = roles_of(tmp_path, [("U1", "X", [("VIN", "+5V"), ("SW", "/S"), ("FB", "/FB"), ("SS", "Net-(U1-SS)"), ("GND", "GND")])])
    assert r["Net-(U1-SS)"].role == "analog"


# ---- net classes ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cls,role",
    [
        ("Interface", None), ("Quantum", None), ("Constant", None), ("Power_ctrl", None), ("rough", None), ("SWD", "slow_digital"),
        ("RF50", "rf"), ("ANT", "rf"), ("SW", "switch_node"), ("Switch_Node", "switch_node"), ("HighSpeed", "fast_digital"), ("High Speed", "fast_digital"),
        ("DDR4_BYTE0", "fast_digital"), ("USB_DIFF_90", "fast_digital"), ("90ohm_diff", "fast_digital"), ("DDR_CLOCK", "clock"), ("clk", "clock"),
        ("Power", "power"), ("High power", "power"), ("PWR_GND", "ground"), ("+3V3", "power"), ("GND", "ground"), ("Current Sense", "analog"),
    ],
)
def test_netclass_words(cls, role):
    assert _netclass_role(cls) == role


def test_power_class_does_not_swallow_ground_or_switch_nodes(tmp_path):
    ns = {"classes": [{"name": "Default"}, {"name": "Power"}],
          "netclass_patterns": [{"netclass": "Power", "pattern": p} for p in ("GND", "/N1", "/BULK")]}
    r = roles_of(tmp_path, [("U1", "X", [("VIN", "/BULK"), ("GND", "GND"), ("SW", "/N1")])], ns)
    assert (r["GND"].role, r["/N1"].role, r["/BULK"].role) == ("ground", "switch_node", "power")


def test_impedance_class_is_a_weak_hint(tmp_path):
    ns = {"classes": [{"name": "50ohm"}], "netclass_patterns": [{"netclass": "50ohm", "pattern": "*"}]}
    r = roles_of(tmp_path, [("U1", "X", [("IO", "/FOO"), ("GND", "GND"), ("IO", "/I2C_SDA")])], ns)
    assert r["/FOO"].role == "fast_digital" and r["/FOO"].confidence <= 0.5
    assert r["GND"].role == "ground" and r["/I2C_SDA"].role == "slow_digital"


# ---- converter rails -----------------------------------------------------------------------------------


def test_converter_outputs_are_power(tmp_path):
    buck = roles_of(tmp_path, [("U1", "X", [("VIN", "+12V"), ("GND", "GND"), ("SW", "/S"), ("FB", "/FB")]), two("L1", "/S", "/VOUT")])
    boost = roles_of(tmp_path, [("U1", "TPS61088", [("VIN", "VIN"), ("GND", "GND"), ("SW", "SW"), ("FB", "FB")]), two("L1", "VIN", "SW"), two("D1", "SW", "VOUT")])
    ldo = roles_of(tmp_path, [("U1", "X", [("IN", "+5V"), ("GND", "GND"), ("OUT", "/MCU_SUPPLY")])])
    assert buck["/VOUT"].role == boost["VOUT"].role == ldo["/MCU_SUPPLY"].role == "power"


def test_other_outputs_are_not_power(tmp_path):
    dac = roles_of(tmp_path, [("U1", "MCP4725", [("VDD", "+3V3"), ("VSS", "GND"), ("VOUT", "/DAC_VOUT")])])
    clamp = roles_of(tmp_path, [("U1", "X", [("VIN", "+5V"), ("GND", "GND"), ("SW", "/S")]), two("D1", "/S", "/CLAMP")])
    trim = roles_of(tmp_path, [("U1", "X", [("VIN", "+5V"), ("GND", "GND"), ("FB", "/FB")]), two("R1", "/FB", "/TRIM"), two("C1", "/TRIM", "GND")])
    assert "power" not in (dac["/DAC_VOUT"].role, clamp["/CLAMP"].role, trim["/TRIM"].role)


# ---- half-bridges and other switch nodes from the wiring --------------------------------------


def bridge(phase: str, k: int, gate=("/GH", "/GL"), low="GND") -> list[tuple]:
    return [(f"Q{k}", "NMOS", [("S", phase), ("G", gate[0]), ("D", "+BATT")]), (f"Q{k + 1}", "NMOS", [("S", low), ("G", gate[1]), ("D", phase)])]


def test_motor_phases_of_a_gate_driver_are_switch_nodes_not_supplies(tmp_path):
    """VS1 is the high-side return of the driver; it matched the supply pattern V(...|S)."""
    drv = ("U1", "DRV", [("VCC", "+10V"), ("COM", "GND"), ("HO1", "/GHA"), ("VS1", "/MotorA"), ("VB1", "Net-(U1-VB1)"), ("LO1", "/GLA")])
    b = board_of(tmp_path, [drv, *bridge("/MotorA", 1, ("Net-(Q1-G)", "Net-(Q2-G)")), two("R1", "/GHA", "Net-(Q1-G)"), two("R2", "/MotorA", "GND", "10k")])
    r = infer_roles(b)
    assert r["/MotorA"].role == "switch_node" and r["/MotorA"].confidence >= 0.8
    assert "/MotorA" not in reference_nets(b, r)[0]
    assert {r[n].role for n in ("/GHA", "/GLA", "Net-(Q1-G)", "Net-(Q2-G)")} == {"gate_drive"}
    assert "gate_drive" not in FAST_ROLES and "gate_drive" in PLANE_GAP_ROLES
    assert r["+BATT"].role == "power" and r["GND"].role == "ground"  # they also join two transistors


def test_half_bridge_without_a_known_driver(tmp_path):
    shunt = [*bridge("/OUTX", 1, low="/SX"), two("R1", "/SX", "GND", "2m")]
    r = roles_of(tmp_path, [*shunt, ("J1", "Motor", [("Pin_1", "/OUTX")])])
    assert r["/OUTX"].role == "switch_node" and "Q1 and Q2" in r["/OUTX"].reason
    # a load switch with a discharge transistor behind a resistor, and a level shifter, are not bridges
    r = roles_of(tmp_path, [("Q1", "N", [("S", "/LOAD"), ("G", "/ON"), ("D", "+5V")]), ("Q2", "N", [("S", "GND"), ("G", "/OFF"), ("D", "/DIS")]),
                            two("R1", "/LOAD", "/DIS", "100"), ("J1", "Out", [("Pin_1", "/LOAD")])])
    assert "switch_node" not in {x.role for x in r.values()}


def test_boost_and_flyback_transistors(tmp_path):
    r = roles_of(tmp_path, [("Q1", "N", [("S", "GND"), ("G", "/G"), ("D", "/N1")]), two("L1", "+5V", "/N1"), two("D1", "/N1", "/OUT")])
    assert r["/N1"].role == "switch_node" and r["+5V"].role == "power"
    # pins without names: the transistor, a diode and a transformer winding meet
    r = roles_of(tmp_path, [("Q2", "Mosfet", [("", "/G"), ("", "/DRAIN"), ("", "/SRC")]), two("R1", "/SRC", "GND", "2.2R"), two("D1", "/DRAIN", "/BUS"),
                            ("U1", "~", [("", "/BUS"), ("", "/DRAIN"), ("", "/SEC")], "Trafo:EE16")])
    assert r["/DRAIN"].role == "switch_node" and r["/G"].role != "switch_node"


def test_amplifier_and_motor_driver_outputs(tmp_path):
    pins = [("PVDD", "VBUS"), ("PGND", "GND"), ("OUTL+", "/A"), ("OUTL-", "/B"), ("OUTR+", "/C"), ("OUTR-", "/D"), ("INL+", "/E")]
    b = board_of(tmp_path, [("U2", "TPA2012D2", pins), ("J2", "Conn_01x04", [("Pin_1", n) for n in ("/A", "/B", "/C", "/D")], "Connector_PinHeader:PinHeader_1x04")])
    r = infer_roles(b)
    assert {r[n].role for n in ("/A", "/B", "/C", "/D")} == {"switch_node"} and "check" in r["/A"].reason and r["/E"].role != "switch_node"
    assert [c["guess"] for c in connector_candidates(b)] == ["cable"]  # a speaker header, not board to board
    r = roles_of(tmp_path, [("U7", "TMC2209", [("VS", "+28V"), ("GND", "GND"), ("STEP", "/S"), ("OA1", "/M1"), ("OA2", "/M2"), ("BRA", "/BRA")])])
    assert r["/M1"].role == r["/M2"].role == "switch_node" and r["/BRA"].role != "switch_node"
    r = roles_of(tmp_path, [("U3", "ADC driver", [("VDD", "+5V"), ("GND", "GND"), ("OUT+", "/P"), ("OUT-", "/N")])])
    assert "switch_node" not in {x.role for x in r.values()}


# ---- rails, grounds and strapped pins ---------------------------------------------------------


@pytest.mark.parametrize("rail", ["+3V3", "/FPGA/ULIP_VDDIO"])
def test_a_strapped_clock_pin_does_not_make_a_rail_a_clock(tmp_path, rail):
    r = roles_of(tmp_path, [("U1", "PHY", [("VDDIO", rail), ("CLKOUT", rail), ("VDD33", rail), ("GND", "GND")]), two("C1", rail, "GND")])
    assert r[rail].role == "power"
    clk = roles_of(tmp_path, [("U1", "PHY", [("VDDIO", "+3V3"), ("CLKOUT", "/PHY_OUT"), ("GND", "GND")])])
    assert clk["/PHY_OUT"].role == "clock"


def test_a_clock_capable_fpga_pin_is_not_a_clock(tmp_path):
    r = roles_of(tmp_path, [("U1", "ECP5", [("GR_PCLK7_0", "/S24"), ("IO_L12P_MRCC", "/S25"), ("LPC_CLK", "/S26"), ("GND", "GND")])])
    assert (r["/S24"].role, r["/S25"].role, r["/S26"].role) == ("other", "other", "clock")


def test_analog_ground_under_another_name(tmp_path):
    ldo = [("IN", "V_ISO"), ("GND", "AVSS"), ("EP", "AVSS"), ("OUT", "AVDD_5V")]
    r = roles_of(tmp_path, [("U3", "LDO", ldo), ("U4", "LDO", ldo), ("U1", "ADC", [("AVSS", "AVSS"), ("VREFN", "AVSS"), ("AVDD", "AVDD_5V")])])
    assert r["AVSS"].role == "ground"
    # an inverting converter: its GND pin sits on the negative output rail
    r = roles_of(tmp_path, [("U1", "Buck", [("VIN", "+5V"), ("GND", "-12V"), ("SW", "/S"), ("FB", "/FB")]), *[two(f"C{i}", "-12V", "GND") for i in range(4)]])
    assert r["-12V"].role == "power"


def test_power_class_on_ground_keeps_ground(tmp_path):
    ns = {"classes": [{"name": "Power"}], "netclass_patterns": [{"netclass": "Power", "pattern": "GND"}]}
    b = board_of(tmp_path, [("U1", "X", [("VIN", "+5V"), ("GND", "GND")]), two("C1", "+5V", "GND")], ns)
    assert infer_roles(b)["GND"].role == "ground"


# ---- whole words and part types -----------------------------------------------------------------


def test_part_types_need_whole_words(tmp_path):
    b = board_of(tmp_path, [
        ("Q9", "PMOS", [("G", "/G"), ("S", "/VA"), ("D", "/VB")], "cynthion:X"),
        two("L1", "/IN", "/OUT", "80R 100Mhz"), two("FB1", "/IN", "/X", "600R@100MHz"),
        ("J7", "OSC OUT", [("Tip", "/MIX_OUT")], "Jack:PJ301"), ("J1", "TRST", [("Pin_1", "/T")], "hackrf:TESTPOINT-50MIL"),
        ("D4", "USBLED", [("K", "GND"), ("A", "/LED")]), ("J3", "MicroUSB", [("VBUS", "VBUS")], "lib:Conn"),
        ("U5", "12.288MHz", [("", "/MCK_SRC"), ("", "GND")]), ("U6", "ASE-25", [("OUT", "/O"), ("EN", "/PG")], "Oscillator:SMD_3225"),
    ])
    fps = {f.ref: f for f in b.footprints}
    assert {ref for ref, f in fps.items() if is_crystal(f)} == {"U5", "U6"}
    assert {ref for ref, f in fps.items() if is_connector(f)} == {"J7", "J3"}
    assert {c["ref"]: c["guess"] for c in connector_candidates(b)} == {"J7": "cable", "J3": "cable"}
    r = infer_roles(b)
    assert r["/MCK_SRC"].role == r["/O"].role == "clock"
    assert "clock" not in {r[n].role for n in ("/G", "/VA", "/IN", "/OUT", "/MIX_OUT", "/PG")}


def test_terminals_and_resistor_networks_are_not_ics(tmp_path):
    b = board_of(tmp_path, [("VP1", "Bolt", [("Pin_1", "VIN")] * 25), ("RN8", "10k", [(f"R{i}", f"/N{i}") for i in range(8)]), ("X9", "?", [("", "/A")] * 2)])
    assert not [f.ref for f in b.footprints if is_ic(f)]


def test_d_plus_needs_a_partner_or_a_usb_part(tmp_path):
    mains = roles_of(tmp_path, [two("D3", "/AC", "/D+"), ("C5", "33uF 400V", [("", "/D+"), ("", "GND")])])
    assert mains["/D+"].role != "fast_digital"
    pair = roles_of(tmp_path, [("U1", "MCU", [("IO", "/D+"), ("IO", "/D-")])])
    assert pair["/D+"].role == pair["/D-"].role == "fast_digital"
    usb = roles_of(tmp_path, [("J1", "USB_C", [("D+", "Net-(J1-D+-PadA6)"), ("D-", "Net-(J1-D--PadA7)"), ("GND", "GND")])])
    assert usb["Net-(J1-D+-PadA6)"].role == "fast_digital"


def test_kicad10_suffix_and_port_h(tmp_path):
    """LX2_33 on pad 33 is a switch pin; PH2 on a processor with ports is not."""
    b = board_of(tmp_path, [("U1", "PMIC", [("VCC", "+5V"), ("LX2", "/LX"), ("GND", "GND")]), ("U2", "SoC", [("PH1", "/A"), ("PH2", "/B"), ("PA0", "/C"), ("PB1", "/D")])])
    text = b.path.read_text().replace("20241229", "20260206")
    import re as _re

    b.path.write_text(_re.sub(r'\(pad "(\d+)"(.*?)\(pinfunction "(\w*)"\)', r'(pad "\1"\2(pinfunction "\3_\1")', text))
    r = infer_roles(load_board(b.path))
    assert r["/LX"].role == "switch_node" and "switch_node" not in (r["/A"].role, r["/B"].role)


# ---- edge times and rates ----------------------------------------------------------------------


def test_rare_lines_keep_a_real_edge_and_slow_clocks_are_not_fast(tmp_path):
    r = roles_of(tmp_path, [("U1", "MCU", [*MCU, ("P0", "/UART_TX"), ("P1", "/I2C_SDA"), ("P2", "/CLK_32K"), ("P3", "/CLK_24M")]),
                            two("Y1", "/XI", "/XO", "32.768kHz"), two("Y2", "/HI", "/HO", "16MHz")])
    assert r["/UART_TX"].rare and r["/UART_TX"].edge_ns == 5 and not r["/I2C_SDA"].rare
    assert AGGRESSOR_WEIGHT["slow_digital"] < 0.3
    assert (r["/CLK_32K"].role, r["/CLK_32K"].freq_hz) == ("slow_digital", 32e3)
    assert r["/XI"].role == "analog"  # a slow crystal is no aggressor, but its pins stay sensitive
    assert (r["/HI"].role, r["/HI"].freq_hz) == ("clock", 16e6) and r["/CLK_24M"].freq_hz == 24e6


# ---- bridges between nets and isolation ------------------------------------------------------------


@pytest.mark.parametrize("text,ohm", [("0", 0), ("0R", 0), ("0R_star", 0), ("0R01", 0.01), ("R010", 0.01), ("5m", 0.005), ("4k7", 4700), ("100k", 1e5), ("1M", 1e6), ("2.2R", 2.2), ("DNP", None), ("~", None),
                                      ("R-0R001-1206", 0.001), ("R_4k7_0402", 4700), ("R_0402", None), ("R-0603", None)])
def test_parse_ohms(text, ohm):
    assert parse_ohms(text) == (None if ohm is None else pytest.approx(ohm))


def test_net_bridges(tmp_path):
    b = board_of(tmp_path, [two("NB1", "AGND", "GND", "0R") + ("Resistor_SMD:R_0805",), two("NT1", "GND", "PGND", "NetTie_2"), two("R1", "/A", "/B", "10k"),
                            two("R2", "/A", "GND", "0R DNP"), two("JP1", "/C", "GND") + ("Jumper:SolderJumper-2_Open",), two("JP2", "/D", "GND") + ("Jumper:SolderJumper-2_Bridged",)])
    assert [(x.ref, x.kind, x.nets) for x in net_bridges(b)] == [("NB1", "0R", ("AGND", "GND")), ("NT1", "net_tie", ("GND", "PGND")), ("JP2", "solder_bridge", ("/D", "GND"))]


def isolated(barrier: list[tuple], other_gnd="GND_ISO") -> list[tuple]:
    a = [("U1", "MCU", [("VDD", "+3V3"), ("GND", "GND"), ("IO", "/TX")]), two("R9", "/TX", "/TXR", "33")]
    b = [("U2", "Driver", [("VCC", "+5V_ISO"), ("GND", other_gnd), ("IN", "/TX_ISO")])]
    return a + b + barrier


def test_isolation_with_a_known_part(tmp_path):
    parts = isolated([("U3", "ISO6721", [("VCC1", "+3V3"), ("GND1", "GND"), ("INA", "/TXR"), ("VCC2", "+5V_ISO"), ("GND2", "GND_ISO"), ("OUTA", "/TX_ISO")]),
                      two("C1", "GND", "GND_ISO", "1nF"), two("R1", "GND", "GND_ISO", "1M")])
    b = board_of(tmp_path, parts)
    iso = isolation_domains(b, infer_roles(b))
    assert iso.status == "likely" and sorted(iso.returns) == [["GND"], ["GND_ISO"]]
    assert {(s.ref, s.kind) for s in iso.straddlers} == {("U3", "digital isolator"), ("C1", "capacitor")}
    assert iso.domain_of("/TX") == iso.domain_of("GND") != iso.domain_of("/TX_ISO")
    assert iso.crosses(["/TX", "+5V_ISO"]) and not iso.crosses(["/TX", "GND", "nowhere"])


def test_unknown_part_across_two_grounds_is_only_possible(tmp_path):
    dcdc = [("U4", "XYZ-0505", [("", "+3V3"), ("", "GND"), ("", "+5V_ISO"), ("", "GND_ISO")])]
    b = board_of(tmp_path, isolated(dcdc))
    assert isolation_domains(b, infer_roles(b)).status == "possible"
    for tie in (two("R5", "GND", "GND_ISO", "0R"), two("FB5", "GND", "GND_ISO", "600R@100MHz"), two("NT5", "GND", "GND_ISO", "NetTie")):
        b = board_of(tmp_path, isolated([*dcdc, tie]))
        assert isolation_domains(b, infer_roles(b)).status == "none"
