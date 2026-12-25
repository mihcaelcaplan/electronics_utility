"""Net role inference: a confidence-tagged cascade the user later confirms.

Order (first match wins, confidence falls down the list):
  1. explicit KiCad net class names (a "power" class is a width class: ground names and
     switch pins still win inside it)
  2. pin-function rules on connected IC pins (SW, LX, BST-driven OUT, XTAL, BCLK ...);
     ambiguous pin names (BOOT, PH) need evidence of a converter around them
  3. debug ports, then high-speed interfaces (DDR, HDMI, MIPI, RGMII ...) by name, sheet and pins
  4. topology (crystal/oscillator parts)
  5. net-name patterns
Afterwards, converter outputs found through the inductor, diode, OUT pin or feedback divider
become power rails.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from functools import lru_cache, wraps

from .board import Board, Footprint, Pad, Track, net_bridges, not_fitted, parse_ohms

ROLES = (
    "ground",
    "power",
    "switch_node",
    "clock",
    "rf",
    "fast_digital",
    "gate_drive",
    "slow_digital",
    "analog",
    "other",
)

# Rough speed/aggression weight per role, used only for ranking.
AGGRESSOR_WEIGHT = {
    "switch_node": 1.0,
    "clock": 0.9,
    "rf": 0.9,
    "fast_digital": 0.65,
    "gate_drive": 0.4,
    "slow_digital": 0.2,
    "analog": 0.25,
    "power": 0.15,
    "ground": 0.0,
    "other": 0.3,
}
FAST_ROLES = {"switch_node", "clock", "rf", "fast_digital"}
PLANE_GAP_ROLES = FAST_ROLES | {"gate_drive"}  # gate loops need an unbroken plane, but no layer-change or edge check
SENSITIVE_ROLES = {"analog", "clock", "rf"}
OVERLAP_VICTIM_ROLES = SENSITIVE_ROLES | {"gate_drive"}  # hurt by switching copper above or below; a gate beside its own phase is normal

# Assumed 10-90 % edge time in ns per role until the user states real values. All are guesses, not sourced.
DEFAULT_EDGE_NS = {"switch_node": 5.0, "clock": 2.0, "rf": 0.5, "fast_digital": 3.0, "gate_drive": 10.0, "slow_digital": 50.0}
RARE_EDGE_NS = 5.0  # UARTs and chip selects: ordinary logic edges, only few of them (see NetRole.rare)
SLOW_CLOCK_HZ = 100e3  # own choice: at this rate and below, a clock's harmonics are too weak to rank it as fast

CONNECTOR_PREFIXES = {"J", "P", "CN", "X", "USB", "CON"}
CRYSTAL_PREFIXES = {"Y", "XTAL", "OSC"}
ANTENNA_PREFIXES = {"AE", "ANT"}

_GROUND = re.compile(r"^(?:[ADPSEC]?GND[A-Z0-9_]*|GROUND|GND_?[A-Z0-9]*|VSS[A-Z0-9_]*|0V|EARTH|CHASSIS)$", re.I)
_POWER = re.compile(
    r"^(?:[+-]?\d+V\d*[A-Z0-9_]*|[+-]?\d+V_[A-Z0-9_]+|\+?\d+\.\d+V.*|V(?!SYNC)(?:CC|DD|IN|BUS|BAT|SYS|REF|DRIVE|IO|CORE|M|S)[A-Z0-9_]*"
    r"|[APDG]VDD[A-Z0-9_]*|IOVDD|PVIN|VBATT?|\+?BATT?\+?|[A-Z0-9_]*_[+-]?\d+V\d*|USB_5V|[A-Z0-9]+_?VDD)$",
    re.I,
)
# Switch pins by name alone. SWDIO, SWCLK, SWO, SWIM ... are debug pins and must not match.
_SW_PIN = re.compile(r"^(?:SW_?(?:\d+|[ABCHLNP]\d?|\d[ABHLNP]|NODE|OUT)?|(?:V|VREG_)?LX(?:_?[A-D]?\d*|_?SMPS))$", re.I)
_PH_PIN = re.compile(r"^(?:PH|PHASE)_?[A-D]?\d*$", re.I)  # TI switch pin, but also STM32 port H and motor-driver inputs
_BRIDGE_OUT_PIN = re.compile(r"^OUT_?[A-D0-9]*_?[PMNA-D]?[LR]?$", re.I)
_BST_PIN = re.compile(r"^(?:BST[_A-Z0-9]*|VBST\d*|C_?BOOT\d*)$", re.I)
_BOOT_PIN = re.compile(r"^(?!BOOT_?(?:SEL|MODE|M\d|CFG)|CBUS)(?:BOOT|CB|BS)[_A-Z0-9]*$", re.I)  # bootstrap, or an MCU boot strap
_BOOT_PIN_PLAIN = re.compile(r"^(?:BOOT|CB|BS)_?[A-D1-9]?$", re.I)
_CONVERTER_PIN = re.compile(r"^(?:V?FB\d?|VSENSE\d?|PVIN\d?|BOOT|BST[_A-Z0-9]*|VBST\d*|C_?BOOT\d*)$", re.I)
_PORT_PIN = re.compile(r"^(?:P[A-K]\d{1,2}|GPIO_?\d+|IO\d+|P\d[._]\d+)(?:$|[^A-Z0-9])", re.I)
_FB_PIN = re.compile(r"^(?:V?FB\d?|ADJ|VSENSE\d?)$", re.I)
_VOUT_NAME = re.compile(r"^(?:\w+_)?(?:VOUT|VO)\d*(?:_\w+)?$", re.I)
_CLOCK = re.compile(
    r"(?:^|_)(?:[BLM]?CLK|[BLM]?CK|LRCK|LRCLK|BCLK|MCLK|SCLK|SCK|[A-Z]{1,6}CLK\d*|TXC|RXC|WCLK|FSYNC|FS|XTAL\w*|XIN|XOUT|XI|XO|OSC\w*|CLKIN|CLKOUT|CLK_?\w*|SYSTEM_CLK|Y\d)(?:$|_|/)",
    re.I,
)
_RF = re.compile(r"(?:^|_)(?:ANT\w*|RF\w*|RF_?IN|RF_?OUT)(?:$|_)", re.I)
_FAST_DIGITAL = re.compile(
    r"(?:^|_)(?:SDATA\w*|DATA|SDOUT|SDIN|DOUT|DIN|I2S\w*|MOSI\w*|MISO\w*|SDI|SDO|SI|SO|USB_D\w*|SDIO\w*|QSPI\w*|IO\d|SPI\w*|[TR]X(?:D\w*|[PNM]?\d*[PNM]?|CTR?L|DV|ER|EN))(?:$|_|/)",
    re.I,
)
_SLOW_DIGITAL = re.compile(
    r"(?:^|_)(?:SCL|SDA|I2C\w*|N?RESET\w*|N?RST\w*|EN|ENABLE|INT\w*|ALERT\w*|FAULT\w*|MUTE\w*|FLAG\w*|SEL\w*|FMT\d*|DEM|MONO|CHSL|GAIN|HEAD|CLIP\w*|LED\w*|BTN\w*|CC\d|PWR\w*|POWER\w*|BOOT\w*|SELFBOOT|SWITCH)(?:$|_)",
    re.I,
)
_ANALOG = re.compile(
    r"(?:^|_)(?:IOUT\w*|AIN\w*|IN\d*_?[PMN]?|INP|INN|VCOM\w*|IREF|REF\w*|FB|SENSE\w*|COMP|NR|SS|PLLFILT|FILT\w*|AUDIO\w*|MIC\w*|HP(?!D)\w*|LINE\w*|AOUT\w*)(?:$|_|/)",
    re.I,
)
_STRONG_ANALOG = re.compile(r"(?:^|_|/)(?:NR|FB|IREF|VCOM\w*|PLLFILT|VREF\w*|COMP)(?:$|_|/)", re.I)
_AUTO_NET = re.compile(r"^(?:Net|unconnected)-\((.+)\)$")


@dataclass
class NetRole:
    net: str
    role: str
    confidence: float  # 0..1
    source: str  # "netclass" | "pin" | "topology" | "name" | "default"
    reason: str
    io_connectors: list[str] = field(default_factory=list)  # connector refs this net reaches
    diff_partner: str | None = None
    edge_ns: float | None = None
    confirmed: bool = False
    rare: bool = False  # toggles rarely (UART, chip select): real edges, but weak harmonics
    freq_hz: float | None = None  # repetition rate, only where a crystal value or the net name gives it

    def to_dict(self) -> dict:
        return asdict(self)


def short_name(net: str) -> str:
    """'/DAC/BCK' -> 'BCK'; 'Net-(U11-OUT1_M)' -> 'OUT1_M'; unescape {slash}."""
    n = net.replace("{slash}", "/")
    m = _AUTO_NET.match(n)
    if m:
        inner = m.group(1)
        parts = inner.split("-")
        n = "-".join(parts[1:]) if len(parts) >= 2 else inner
        if n.startswith("Pad"):
            return ""
        return re.sub(r"~\{([^}]*)\}", r"\1", n)
    n = n.rsplit("/", 1)[-1]
    n = re.sub(r"~\{([^}]*)\}", r"\1", n)
    return n


_KIND_OF_LIBRARY = {"resistor": "R", "capacitor": "C", "inductor": "L", "ferrite": "FB", "diode": "D", "led": "D"}
_TRANSISTOR_PIN = re.compile(r"^(?:[GDS]\d?|GATE\d?|DRAIN\d?|SOURCE\d?|[BCE]\d?|BASE|COLLECTOR|EMITTER)$", re.I)
_NOT_ICS = {"R", "C", "L", "FB", "D", "Q", "H", "TP", "MH", "JP", "SW", "RN", "RA", "RP", "RV", "RT", "T", "TR", "K", "F", "FL", "Y", "LED", "NT"} | ANTENNA_PREFIXES


def part_words(text: str) -> list[str]:
    """Lower-case words of a value or library name. 'MicroUSB_Jack' gives micro, usb, jack; 'USBLED',
    'TRST' and 'PMOS' stay whole, so 'usb', 'trs' and 'osc' are not found inside them."""
    return list(_words(text))


@lru_cache(maxsize=20000)  # the same few names are asked hundreds of thousands of times
def _words(text: str) -> tuple[str, ...]:
    out = []
    for w in re.split(r"[^A-Za-z0-9]+", text):
        out += [q.lower() for q in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", w)]
    return tuple(out)


def _once(judge):
    """Keeps what ``judge`` said about a part with the part: it looks only at its reference, value, library name and pins, and those stay."""
    @wraps(judge)
    def ask(fp: Footprint):
        now = (fp.ref, fp.value, fp.lib_id)
        said = fp.__dict__.get("_said")
        if said is None or said[0] != now or said[1] is not fp.pads:
            said = fp.__dict__["_said"] = (now, fp.pads, {})
        if judge not in said[2]:
            said[2][judge] = judge(fp)
        return said[2][judge]
    return ask


def _part_text_words(fp: Footprint) -> set[str]:
    return {*_words(fp.value), *_words(fp.lib_id)}  # apart: 'PMOS' + 'cynthion' is not 'osc'


_TRANSFORMER_WORDS = {"transformer", "trafo", "xfmr"}


_FET_LETTERS = re.compile(r"^(?:MOSFET|FET|Q)(?:_|$)")  # MOSFET1, FET2, Q_CHG1
_SHUNT_LETTERS = re.compile(r"^(?:RS|RSH|RSENSE|SHUNT|R_\w+)$")  # RS1, R_CS1
_TRANSISTOR_WORDS = {"transistor", "transistors", "mosfet", "mosfets"}


def _unusual_kind(fp: Footprint) -> str:
    """The kind of a part whose reference letters say nothing by themselves (MOSFET1, Q_CHG1, RS1), or "": from its pins
    (gate, drain and source, or base, collector and emitter, and nothing else), its library, or letters backed by its pads."""
    if is_connector(fp):
        return ""
    names, pads = _pin_names(fp), len({p.number for p in fp.pads if p.number})
    ends = {f[:1].upper() for f in names if _TRANSISTOR_PIN.match(f)}
    if (ends >= set("GDS") or ends >= set("BCE")) and all(_TRANSISTOR_PIN.match(f) or re.match(r"^(?:NC|EP|\d+)$", f, re.I) for f in names if f):
        return "Q"
    if 3 <= pads <= 9 and not any(names) and (_FET_LETTERS.match(fp.prefix) or set(part_words(fp.lib_id.split(":")[0])) & _TRANSISTOR_WORDS):
        return "Q"
    if pads == 2 and _SHUNT_LETTERS.match(fp.prefix) and parse_ohms(fp.value) is not None:
        return "R"
    return fp.prefix[0] if pads == 2 and re.match(r"^[CDL]_", fp.prefix) else ""


@_once
def part_kind(fp: Footprint) -> str:
    """'R', 'C', 'L', 'FB', 'D', 'Q', 'T' (transformer), 'U' or the plain prefix. The library name decides
    for parts with an unusual prefix (CL32 from Capacitor_SMD, NB1 from Resistor_SMD), then the pins (_unusual_kind)."""
    p = "U" if fp.prefix == "IC" else fp.prefix
    if p in ("T", "TR", "XFMR"):  # T1 is a transistor only with all three of its pins: windings are called S1, B or C too
        ends = {f[:1].upper() for f in _pin_names(fp) if _TRANSISTOR_PIN.match(f)}
        return "Q" if (ends >= set("GDS") or ends >= set("BCE")) and not _part_text_words(fp) & _TRANSFORMER_WORDS else "T"
    if p in ("L", "U") and _part_text_words(fp) & _TRANSFORMER_WORDS:
        return "T"
    if p in ("R", "C", "L", "FB", "D", "Q", "U", "Y"):
        return p
    return next((_KIND_OF_LIBRARY[w] for w in part_words(fp.lib_id.split(":")[0]) if w in _KIND_OF_LIBRARY), "") or _unusual_kind(fp) or p


def is_ic(fp: Footprint) -> bool:
    if fp.prefix in {"U", "IC"}:
        return True
    if fp.prefix in _NOT_ICS or fp.prefix in CONNECTOR_PREFIXES or part_kind(fp) in _NOT_ICS or len(fp.pads) < 6:
        return False
    return len({p.net for p in fp.pads if p.net}) != 1  # a bolt-on terminal has many pads but one net


_CONN_WORDS = {"conn", "connector", "header", "socket", "terminal", "terminalblock", "usb", "jack", "receptacle"}


_USB_SOCKET = re.compile(r"(?<![a-z])usb[-_ ]?(?:\d(?:\.\d)?[-_ ]?)?(?:type[-_ ]?)?(?:a|b|c|micro|mini)(?![a-z0-9])", re.I)
_USB_CONTACT = re.compile(r"^(?:VBUS|GND\w*|D(?:[+-]|[PMN])\d?|(?:STDA_|STDB_)?SS[RT]X\d?[+\-PN]\d?|[RT]X\d?[+\-PN]\d?|CC\d?|SBU\d?|ID|SH(?:IE)?LD\w*|S\d?|EP|NC|)$", re.I)


def _usb_socket(fp: Footprint) -> bool:
    """A USB socket that is called U or IC: its footprint is named after a plug type, and it has D+, D-, VBUS and nothing but USB contacts."""
    names = {_clean(p.pinfunction).upper() for p in fp.pads}
    return bool(_USB_SOCKET.search(fp.lib_id)) and "VBUS" in names and any(n in names for n in ("D+", "DP")) and any(n in names for n in ("D-", "DM", "DN")) and all(_USB_CONTACT.match(n) for n in names)


@_once
def is_connector(fp: Footprint) -> bool:
    if fp.prefix in CONNECTOR_PREFIXES:
        return "testpoint" not in re.sub(r"[^a-z]", "", fp.lib_id.lower())
    if fp.prefix in {"U", "IC"}:
        return _usb_socket(fp)
    if fp.prefix in _NOT_ICS:
        return False
    words = _part_text_words(fp)
    return bool(words & _CONN_WORDS) or any(w.endswith("jack") for w in words)


_CRYSTAL_WORDS = {"crystal", "xtal", "osc", "oscillator", "resonator", "tcxo", "vcxo"}


CRYSTAL_MAX_PADS = 10  # own choice: crystals and oscillators have 2 to 8


@_once
def is_crystal(fp: Footprint) -> bool:
    """A crystal, resonator or oscillator, by reference or by a whole word in the value or library name.
    A frequency counts only when a small chip's value starts with it ('12.288MHz'), not in '600R@100MHz'."""
    if fp.prefix in CRYSTAL_PREFIXES:
        return len(fp.pads) <= CRYSTAL_MAX_PADS  # a motor driver for the Y axis may be called Y1 too
    if fp.prefix in _NOT_ICS or fp.prefix in {"J", "P", "CN", "CON", "USB"} or len(fp.pads) > 10:
        return False
    return bool(_part_text_words(fp) & _CRYSTAL_WORDS) or (
        fp.prefix in {"X", "U", "IC"} and bool(re.match(r"^\s*\d+(?:\.\d+)?\s*[MK]Hz\b", fp.value, re.I)))


@_once
def is_antenna(fp: Footprint) -> bool:
    return fp.prefix in ANTENNA_PREFIXES or (fp.prefix not in _NOT_ICS and "antenna" in _part_text_words(fp))


# ---- net class names -----------------------------------------------------------------

_CLASS_WORDS = {
    "ground": {"gnd", "agnd", "dgnd", "pgnd", "ground", "vss"},
    "power": {"power", "pwr", "supply", "supplies", "rail", "vcc", "vdd", "vbus", "vbat", "vin"},
    "switch_node": {"sw", "switch", "switching", "switchnode"},
    "clock": {"clk", "clks", "clock", "clocks", "sclk", "mclk", "bclk", "refclk"},
    "rf": {"rf", "ant", "antenna", "antennas"},
    "fast_digital": {
        "hs", "highspeed", "fast", "usb", "usbdiff", "diff", "differential", "diffpair", "ddr", "lpddr", "dram", "sdram", "pcie",
        "sata", "hdmi", "tmds", "lvds", "mipi", "csi", "dsi", "serdes", "sgmii", "rgmii", "rmii", "gmii", "mii", "mdi",
        "ethernet", "eth", "qspi", "ospi", "emmc", "sdmmc", "sdio", "ulpi",
    },
    "slow_digital": {"swd", "jtag", "debug", "i2c", "uart", "gpio", "slow"},
    "analog": {"analog", "analogue", "audio", "sense"},
}
_CLASS_WORD_ROLE = {w: r for r, ws in _CLASS_WORDS.items() for w in ws}
# words that may follow "power", "gnd" or "switch" without changing what the class is
_CLASS_TAIL = {"net", "nets", "class", "node", "nodes", "trace", "traces", "track", "tracks", "plane", "planes", "wide", "thick",
               "main", "high", "low", "hv", "lv", "v", "a", "mm"}
_RAIL_NAME = re.compile(r"^(?:[+-]?\d+(?:\.\d+)?V\d*(?:_\w+)?|\w+_\d+V\d*|V(?:CC|DD|BUS|BAT|SS)\w*|\w+_VBUS)$", re.I)
_IMPEDANCE_CLASS = re.compile(r"(?<![A-Za-z0-9])Z_?\d{2,3}(?!\d)|(?<!\d)\d{2,3}[ _-]?(?:ohms?|R)(?![A-Za-z])", re.I)


def _class_words(cls: str) -> list[str]:
    """'HighSpeed_DDR4' -> [high, speed, ddr, 4]; words the table knows ('eMMC') stay whole."""
    out: list[str] = []
    for w in re.split(r"[^A-Za-z0-9]+", cls):
        if not w:
            continue
        if w.lower() in _CLASS_WORD_ROLE:
            out.append(w.lower())
            continue
        for q in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", w):
            out.append(q.lower())
    return out


def _netclass_role(cls: str) -> str | None:
    """Role from a net class name, matched on whole words: 'Interface' is not rf, 'SWD' is not a switch node."""
    if re.match(r"^[+-]?\d+V\d*(?:$|_)", cls, re.I):  # classes named after a rail: +3V3, 1V8_IO
        return "power"
    words = _class_words(cls)
    found = [_CLASS_WORD_ROLE[w] for w in words if w in _CLASS_WORD_ROLE]
    if any(a == "high" and b == "speed" for a, b in zip(words, words[1:])):
        found.append("fast_digital")
    # signal words count wherever they stand
    for r in ("clock", "rf", "fast_digital", "slow_digital", "analog"):
        if r in found and not {"ground", "power"} & set(found):
            return r
    # "power", "ground" and "switch" only as the head of the name: 'High power' yes, 'Power_ctrl' no
    head = [w for w in words if not w.isdigit()]
    while head and head[-1] in _CLASS_TAIL:
        head.pop()
    r = _CLASS_WORD_ROLE.get(head[-1]) if head else None
    return r if r in ("ground", "power", "switch_node") else None


# ---- names ---------------------------------------------------------------------------


def _norm(name: str) -> str:
    """One spelling for matching: 'CAM0.CSI0_CLK+' -> 'CAM0_CSI0_CLK_P', 'DDR4-PS.A0' -> 'DDR4_PS_A0'."""
    n = re.sub(r"~\{([^}]*)\}", r"\1", name)
    n = re.sub(r"(?<=[A-Za-z0-9])[^A-Za-z0-9_+]+(?=[A-Za-z0-9])", "_", n).rstrip("])#")
    m = re.match(r"^(.*[A-Za-z0-9])_?([+-])$", n)
    return f"{m.group(1)}_{'P' if m.group(2) == '+' else 'N'}" if m else n


_CLOCK_CTRL = re.compile(
    r"(?:CLK|OSC|XTAL|CK)\d*_?(?:EN|ENA|ENABLE|OE|REQ|SEL\d*|DET|OK|GOOD|LOCK|PD|PWDN|STOP|RUN|FAIL)N?(?:_[NB])?(?:$|/)", re.I
)


# FPGA pins that can take a clock (GR_PCLK7_0, IO_L12P_MRCC): says nothing about what the net carries
_CLOCK_CAPABLE = re.compile(r"(?:^|_)(?:PCLK[TC]?\d+_\d+|[MS]RCC|GCLK[TC]?\d*|GPLL\w*|GBIN\d*|GSRN)(?:$|_)", re.I)


def _is_clock(s: str) -> bool:
    return bool(_CLOCK.search(s)) and not _CLOCK_CTRL.search(s) and not _DEBUG.search(s)


_DEBUG = re.compile(
    r"(?:^|_)(?:SWDIO|SWCLK|SWDCLK|SWDAT|SWDCK|SWO|SWD|SWIM|SWV|JTAG|N?JTRST|JT(?:CK|MS|DI|DO)|TCK|TMS|TDI|TDO|N?TRST)(?:$|_)", re.I
)
# interfaces whose every data line is fast: serial lanes, and parallel or clocked buses
_SERIAL = re.compile(
    r"^(?:HDMI|TMDS|LVDS|MIPI|CSI|DSI|Q?SGMII|USXGMII|XAUI|XFI|SFI|SFP|SATA|SAS|PCIE|SERDES|MGT|GT[PXHY]|EDP|DISPLAYPORT|MDI|SSTX|SSRX)"
    r"(?:[A-D]?\d*[A-D]?|X\d+)$"
)
_FAST_BUS = re.compile(r"^(?:RGMII|GMII|RMII|MII|ULPI|SDIO|SDMMC|SDHC|EMMC|QSPI|OSPI|OCTOSPI)\d*[A-D]?$")
_MII = re.compile(r"^(?:EPHY|RGMII|GMII|RMII|MII|ETH|ENET|EMAC|GMAC|PHY)\d*$")
_DDR = re.compile(r"^(?:(?:LP)?DDR\d?[A-Z]?\d*|S?DRAM\d*)$")
_LANE = re.compile(r"^(?:SS)?(?:TX|RX|TD|RD|TRD?|TRX|D|DA|DAT|DATA|LANE|LN|ML|CH|L)[A-D]?\d*[PNM]?\d*$")
_CLK_WORD = re.compile(r"^(?:\w*CLK[PN]?\d*|S?CK[PNTC]?\d*|TXC[PN]?|RXC[PN]?|C[PN])$")
_SIDE_SLOW = re.compile(
    r"^(?:S?N?RST\w*|N?RESET\w*|N?INT[NB]?\d*|N?IRQ\w*|N?EN\d?|ENABLE|PWDN|PDN|HPD\w*|CEC|SCL|SDA|DDC\w*|I2C\w*|MDIO|MDC|WAKE\w*|\w*CLKREQ\w*"
    r"|PERST\w*|PRSNT\w*|\w*LED\d*|DET\w*|CD|WP|GPIO\w*|BL|BACKLIGHT|SEL\d*|OC|\w*FAULT|FLT|ID|CC\d|TE|PG|PGOOD|LOS|\w*DIS|ALERT\w*|UTILITY|MODE\d*|[HV]SYNC)$"
)
_SIDE_NONE = re.compile(r"^(?:PWR\w*|REXT|RBIAS|BIAS|ISET|RSET|SENSE|SNS|VREF\w*|VTT\w*|V?REF|VDD\w*|VCC\w*|VIO\w*|VBUS|R?ZQ\d*|[TR]?CT\d?|SHIELD|GND\w*|\d+V\d*)$")
_DDR_DATA = re.compile(r"^S?(?:DQ[LU]?\d+|D\d+|DQS[LU]?\d*|[LU]DQS|DM[LU]?\d*|[LU]DM|DQM\d*|DBI\d*)[PNTCB]?\d*$")
_DDR_CMD = re.compile(r"^S?(?:A\d+|BA\d|BG\d|CA\d+|N?(?:RAS|CAS|WE|CS|ACT)[NB]?\d*|CKE\d*|ODT\d*|PAR)$")
_MII_CTRL = re.compile(r"^(?:TX_?EN|[TR]X_?CTR?L|[TR]X_?DV|[TR]X_?ER|CRS_?DV)$")
_SLOW_LINK = re.compile(
    r"^(?:(?:LP)?US?ART\d*|U\d|SERIAL\d*|CONSOLE|RS\d{3}|CAN\w*|LIN\d*|MIDI\d*|DMX\d*|GPS|GNSS|MODBUS|DEBUG|DBG|FTDI|BLE|BT)$"
)
_AUDIO_SPI = re.compile(r"^(?:Q?SPI\d*|SSP\d*|I2S\w*|SAI\w*|TDM\w*|S?PDIF\w*|PDM\w*|RF\w*|ANT\w*)$")
_TXRX = re.compile(r"^(?:(?:LP)?US?ART\d*|U\d)?[TR]XD?\d?$")
_CS_WORD = re.compile(r"^N?(?:CS|SS|SSEL)[NB]?[0-3]?$")
_BUS_LINE = re.compile(r"^(?P<p>(?:.*_)?)(?P<s>ADDR|DATA|DAT|AD|DB|DQ|D|A|R|G|B)_?(?P<n>\d{1,2})$")
_STROBE = re.compile(r"^(?:N?(?:WR|RD|WE|OE|WEN|REN|OEN|RAS|CAS|ALE)N?|[PDW]?CLK|DOTCLK)$")


class _NetNames:
    """Interface recognition from a net's name, its sheet and its sibling nets."""

    def __init__(self, board: Board, by_net: dict[str, list[Pad]], fp_by_ref: dict[str, Footprint]):
        self.nets = set(board.nets)
        self.by_net, self.fp_by_ref = by_net, fp_by_ref
        self.key: dict[str, tuple[str, str]] = {}  # net -> (sheet path, normalised upper-case name)
        for n in board.nets:
            if n and not n.startswith("unconnected-"):
                full = n.replace("{slash}", "|")
                sheet = "" if _AUTO_NET.match(n) or "/" not in full else full.rsplit("/", 1)[0]
                self.key[n] = (sheet, _norm(short_name(n)).upper())
        self.taken = set(self.key.values())
        self.dram = {fp.ref for fp in board.footprints if self._is_dram(fp)}
        self.converters = {
            fp.ref for fp in board.footprints if is_ic(fp) and any(_FB_PIN.match(f) or _SW_PIN.match(f) for f in _pin_names(fp))
        }
        self.buses = self._buses()
        self.dq = self._count(re.compile(r"^((?:.*_)?)S?DQ[LU]?\d+$"))
        # an RMII/MII port shows as TXD0 and TXD1 beside a transmit-enable or data-valid line
        self.mii = set()
        groups: dict[tuple[str, str], set[str]] = defaultdict(set)
        for sheet, nm in self.key.values():
            if m := re.match(r"^((?:.*_)?)(TXD\d|TX_?EN|TX_?CTL|CRS_?DV|RX_?DV)$", nm):
                groups[(sheet, m.group(1))].add(m.group(2).replace("_", ""))
        for k, g in groups.items():
            if {"TXD0", "TXD1"} <= g and g & {"TXEN", "TXCTL", "CRSDV", "RXDV"}:
                self.mii.add(k)

    @staticmethod
    def _is_dram(fp: Footprint) -> bool:
        pins = {_norm(f.split("/")[0]).upper() for f in _pin_names(fp)}
        words = {re.sub(r"_?[NTCB]$", "", f) for f in pins}
        return sum(bool(re.match(r"^DQ[LU]?\d+$", f)) for f in pins) >= 4 and bool(words & {"RAS", "CAS", "ACT", "CKE"})

    def _count(self, rx) -> dict[tuple[str, str], int]:
        out: dict[tuple[str, str], int] = defaultdict(int)
        for sheet, nm in self.key.values():
            if m := rx.match(nm):
                out[(sheet, m.group(1))] += 1
        return out

    def _buses(self) -> dict[str, str]:
        """Members of a parallel bus: 8 or more numbered lines (5 for an RGB colour) that run together
        between the same two ICs, or come with a strobe or pixel clock. A lone D0 or A0 never qualifies."""
        groups: dict[tuple, dict[int, str]] = defaultdict(dict)
        strobes: dict[tuple, set[str]] = defaultdict(set)
        for net, (sheet, nm) in self.key.items():
            if m := _BUS_LINE.match(nm):
                groups[(sheet, m.group("p"), m.group("s"))][int(m.group("n"))] = net
            head, _, tail = nm.rpartition("_")
            if _STROBE.match(tail):
                strobes[(sheet, head + "_" if head else "")].add(nm)
        out: dict[str, str] = {}
        data_parts: list[set[str]] = []
        for (sheet, prefix, stem), lines in sorted(groups.items(), key=lambda kv: kv[0][2] in ("A", "ADDR")):
            strobe = sorted(strobes.get((sheet, prefix), ()))
            if len(lines) < (5 if stem in "RGB" else 8) or (stem in "RGB" and not strobe):
                continue
            count: dict[str, int] = defaultdict(int)
            for net in lines.values():
                for ref in {p.footprint for p in self.by_net.get(net, [])}:
                    if ref in self.fp_by_ref and is_ic(self.fp_by_ref[ref]):
                        count[ref] += 1
            ics = {r for r, c in count.items() if c >= 0.75 * len(lines)}
            is_addr = stem in ("A", "ADDR")
            if not strobe and (len(ics) < 2 or (is_addr and not any(len(ics & d) >= 2 for d in data_parts))):
                continue
            if not is_addr:
                data_parts.append(ics)
            ns = sorted(lines)
            why = f"one of {len(ns)} parallel bus lines {prefix}{stem}{ns[0]} to {prefix}{stem}{ns[-1]}"
            why += f" between {' and '.join(sorted(ics)[:3])}" if len(ics) >= 2 else ""
            why += f" with strobe {strobe[0]}" if strobe else ""
            for net in lines.values():
                out[net] = why + "; its clock rate is not known"
        return out

    def _has_partner(self, net: str) -> bool:
        """Is there a net that differs only in the polarity letter (P/N, P/M, +/-) near the end?"""
        m = re.search(r"([PNM+-])(\d*\)?)$", net, re.I)
        if not m:
            return False
        other = {"P": "NM", "N": "P", "M": "P", "+": "-", "-": "+", "p": "nm", "n": "p", "m": "p"}[m.group(1)]
        return any(net[: m.start(1)] + o + m.group(2) in self.nets for o in other)

    def debug(self, net: str, pinfuncs: list[str]):
        _, nm = self.key[net]
        hit = nm if _DEBUG.search(nm) else next((f for f in pinfuncs if _DEBUG.search(f) and "/" not in f), None)
        if hit and not (hit != nm and nm and not _AUTO_NET.match(net) and _is_clock(nm)):
            return "slow_digital", 0.6, "name" if hit == nm else "pin", f"debug port line ('{hit}'), idle unless a debugger is attached"
        return None

    def memory_pin(self, ic_pins: list[Pad]):
        """A net on a DRAM chip: the pin says what it is, whatever the net is called."""
        for p in ic_pins:
            if p.footprint not in self.dram:
                continue
            words = _norm(_clean(p.pinfunction).split("/")[0]).upper().split("_")
            role = "clock" if any(_CLK_WORD.match(w) for w in words) else None
            if role is None and any(_DDR_DATA.match(w) or _DDR_CMD.match(w) for w in words):
                role = "fast_digital"
            if role:
                return role, 0.8, "pin", f"memory pin {p.footprint}.{p.pinfunction}"
        return None

    def high_speed(self, net: str):
        sheet, nm = self.key[net]
        if not nm:
            return None
        return self.interface(nm, sheet, self._has_partner(net), net)

    def interface(self, nm: str, sheet: str, paired: bool, net: str | None = None):
        """(role, confidence, source, reason) if ``nm`` is a line of a known fast interface."""
        nm = nm.upper()
        words = nm.split("_")
        place = [w for w in re.split(r"[^A-Z0-9]+", sheet.upper()) if w]
        fam = next((w for w in words if _SERIAL.match(w) or _FAST_BUS.match(w)), None)
        mii = next((w for w in words if _MII.match(w)), None)
        # some designs name a net after its MCU pin as well: GPIO25_EMAC_RXD0
        rest = [w for w in words if w != fam and not (len(words) > 2 and re.match(r"^GPIO\d+$", w))]

        # memory: address and command names (A0, WE) only count next to a DDR or DRAM word
        ddr = next((w for w in words + place if _DDR.match(w)), None)
        if ddr or any(re.match(r"^S?(?:[LU]?DQS[LU]?\d*|DQM\d+)[PNTC]?\d*$", w) for w in words):
            sig = [w for w in words if not _DDR.match(w)]
            where = f"in a {ddr} context" if ddr else "by its strobe name"
            if any(_SIDE_NONE.match(w) or re.match(r"^S?N?RE?SE?T", w) for w in sig):
                pass
            elif any(_DDR_DATA.match(w) or (ddr and _DDR_CMD.match(w)) for w in sig):
                return "fast_digital", 0.8 if ddr else 0.7, "name", f"memory line '{nm}' {where}"
            elif any(_CLK_WORD.match(w) for w in sig):
                return "clock", 0.8, "name", f"memory clock '{nm}' {where}"
        if net and (m := re.match(r"^((?:.*_)?)S?DQ[LU]?\d+$", nm)) and self.dq[(sheet, m.group(1))] >= 4:
            return "fast_digital", 0.6, "name", f"'{nm}' is one of {self.dq[(sheet, m.group(1))]} DQ data lines"

        if fam or mii:
            if mii and any(_MII_CTRL.match(w) for w in words + ["_".join(p) for p in zip(words, words[1:])]):
                return "fast_digital", 0.7, "name", f"'{nm}' is a control line clocked with the {mii} data"
            if any(_CS_WORD.match(w) for w in rest):
                return None  # a chip select: see low_rate
            if any(_SIDE_SLOW.match(w) for w in rest) or _CLOCK_CTRL.search(nm):
                return "slow_digital", 0.6, "name", f"'{nm}' is a side-band line of {fam or mii}, not a data lane"
            if any(_CLK_WORD.match(w) for w in rest):
                return "clock", 0.8, "name", f"clock of the {fam or mii} interface"
            if any(_SIDE_NONE.match(w) for w in rest):
                return None
            lane = any(_LANE.match(w) for w in rest)
            if fam and (_FAST_BUS.match(fam) or lane or paired):
                return "fast_digital", 0.75, "name", f"data line of the {fam} interface"
            if fam:
                return "fast_digital", 0.5, "name", f"named after the {fam} interface; not clearly a data lane, so this is a guess"
            if paired or any(re.match(r"^[TR]XD?\d$", w) for w in rest):
                return "fast_digital", 0.75, "name", f"data line of the {mii} interface"

        # SD card lines, USB pairs, then unnamed lanes that at least have both polarities
        if any(re.match(r"^SD\d?$", w) for w in words) and any(re.match(r"^(?:D|DAT|DATA)\d$|^CMD$", w) for w in words):
            return "fast_digital", 0.65, "name", f"SD card line '{nm}'"
        if any(re.match(r"^USB\w*$", w) for w in words) and (paired or any(re.match(r"^D[PMN]\d?$", w) for w in words)):
            return "fast_digital", 0.75, "name", f"USB data line '{nm}'"
        if paired and not any(_SLOW_LINK.match(w) or _AUDIO_SPI.match(w) for w in words):
            body = words[:-1] if words[-1] in ("P", "N", "M") else words
            if body and _LANE.match(body[-1]) and not re.match(r"^(?:CH|L)[A-D]?\d*[PNM]?$", body[-1]):
                if body[-1] == "D":
                    return "fast_digital", 0.6, "name", f"'{nm}' looks like one half of a USB D+/D- pair"
                near = next((w for w in place if _SERIAL.match(w) or _MII.match(w)), None)
                return ("fast_digital", 0.7 if near else 0.55, "name",
                        f"one half of a differential data pair ('{nm}')" + (f" on the {near} sheet" if near else "; interface not identified"))
        if net and net in self.buses:
            return "fast_digital", 0.5, "name", self.buses[net]
        return None

    def low_rate(self, nm: str, net: str | None, ic_pins: list[Pad]):
        """(role, confidence, reason) for lines with fast edges but few of them: UARTs, chip selects,
        clock enables, sync pulses. Their harmonics are weak next to a clock's, so they rank as slow."""
        nm = _norm(nm).upper()
        words = nm.split("_")
        if _CLOCK_CTRL.search(nm):
            return "slow_digital", 0.6, f"'{nm}' switches a clock on or off; it is not a clock"
        if any(re.match(r"^[HV]SYNC\d*$", w) for w in words):
            return "slow_digital", 0.55, f"'{nm}' pulses once per video line or frame"
        if any(_AUDIO_SPI.match(w) for w in words) and not any(_CS_WORD.match(w) for w in words):
            return None
        if any(re.match(r"^[TR]XD?_?LED\d*$", w) for w in words) or "LED" in words:
            return "slow_digital", 0.6, f"'{nm}' drives an indicator"
        sheet = self.key[net][0] if net else ""
        if m := re.match(r"^((?:.*_)?)((?:[TR]XD\d|TX_?EN|TX_?CTL|RX_?CTL|CRS_?DV|RX_?DV|[TR]X_?ER))$", nm):
            if net and (sheet, m.group(1)) in self.mii:
                return "fast_digital", 0.65, f"'{nm}' belongs to an Ethernet MII group (TXD0, TXD1 and an enable line)"
            if re.match(r"^TX_?EN$", m.group(2)):
                return "slow_digital", 0.55, f"'{nm}' is a transmit enable"
        # TX or RX must end the name or stand beside a link word: RX_IF and TX_AMP are radio signals
        named = any(_SLOW_LINK.match(w) for w in words)
        uart = [i for i, w in enumerate(words) if _TXRX.match(w) or re.match(r"^N?(?:RTS|CTS)[NB]?\d*$", w)]
        if uart and (named or (uart[-1] == len(words) - 1 and not (net and self._has_partner(net)))):
            sure = any(_SLOW_LINK.match(w) or re.match(r"^(?:(?:LP)?US?ART\d*|U\d)[TR]X", w) for w in words)
            return ("slow_digital", 0.65 if sure else 0.5,
                    f"'{nm}' looks like a UART or similar serial line (kHz to a few MHz)" + ("" if sure else "; no fast interface is named, so check it"))
        if any(_CS_WORD.match(w) for w in words):
            conv = next((p for p in ic_pins if p.footprint in self.converters and _CS_WORD.match(_clean(p.pinfunction).upper())), None)
            if conv:
                return "analog", 0.6, f"soft-start or current-sense pin {conv.footprint}.{conv.pinfunction} of a converter"
            return "slow_digital", 0.55, f"chip select '{nm}': toggles once per transfer, not at the clock rate"
        return None


# ---- switching converters --------------------------------------------------------------


@lru_cache(maxsize=20000)
def _clean(pinfunction: str | None) -> str:
    return re.sub(r"~\{([^}]*)\}", r"\1", pinfunction or "")


def _pin_names(fp: Footprint) -> list[str]:
    return [_clean(p.pinfunction) for p in fp.pads if p.pinfunction]


def _two_pin_links(board: Board, prefixes: set[str]) -> list[tuple[Footprint, str, str]]:
    """(part, net, net) for every part with one of the prefixes that joins exactly two nets."""
    out = []
    for fp in board.footprints:
        if part_kind(fp) in prefixes:
            nets = sorted({p.net for p in fp.pads if p.net})
            if len(nets) == 2:
                out.append((fp, nets[0], nets[1]))
    return out


_GATE_HIGH_PIN = re.compile(r"^(?:HO|GH|HG|UG|TG|UGATE|HGATE|HDRV|DRVH)_?[A-CU-W]?\d?$", re.I)
_GATE_LOW_PIN = re.compile(r"^(?:LO|GL|LG|BG|LGATE|LDRV|DRVL)_?[A-CU-W]?\d?$", re.I)
_HIGH_RETURN_PIN = re.compile(r"^(?:VS|SH|HS)_?[A-CU-W]?\d?$", re.I)  # high-side source of a gate driver
_HIGH_SUPPLY_PIN = re.compile(r"^(?:VB|HB)_?[A-CU-W]?\d?$", re.I)  # its bootstrap supply
_MOTOR_OUT_PIN = re.compile(r"^(?:O[AB][12]|[ABCUVW]OUT[12PNM+-]?|OUT_?(?:[ABUVW][12PNM+-]?|[1-4][AB]?))$", re.I)
_MOTOR_PIN = re.compile(r"^(?:VM[AB]?\d?|VMOT|STEP|BR[AB]|[AB]I?SEN(?:SE)?|ISEN[AB]?)$", re.I)
_AMP_OUT_PIN = re.compile(r"^(?P<ch>(?:SPK_?)?(?:V?O(?:UT)?_?[LRAB12]?|[LR]_?OUT|[LR]O))_?(?P<pol>[PNM+-])$", re.I)
_AMP_SUPPLY_PIN = re.compile(r"^(?:PVDD|PVCC|SPKVDD|VDDP|VCCP)[_LR\d]*$", re.I)
SHUNT_OHM = 10.0  # own choice: a resistor below this in a transistor's source is a current shunt


_RETURN_PIN = re.compile(r"^(?:[-\u2212]_?V(?:IN|OUT|DC|S|CC|DD)?|V(?:IN|OUT|DC|S|CC|DD)?_?[-\u2212]|VSS[A-Z0-9]?|VEE\d?|VNEG\d?|VINN|VIN_N|RTN|RETURN)(?:_?\d+)?$", re.I)
_STATUS_PIN = re.compile(r"^N?(?:P(?:WR|OWER)?_?(?:G|GD|GOOD|OK)|SYNC(?:_?(?:IN|OUT|I|O))?|CLK_?(?:IN|OUT)|FAULT|FLT|ALERT|STAT(?:US)?|UVLO|OVLO)[BN]?\d?$", re.I)
_PLAIN_SUPPLY_PIN = re.compile(r"^(?:[A-Z]{0,4}V(?:DD|CC|IN|BAT|BUS|SYS|S|M|IO|I|P)|IN|PV|V\+|\+V)(?:$|[_+A-Z0-9])", re.I)


def pin_name(p: Pad) -> str:
    """'~{PG}' -> 'PG', 'V_{IN}' -> 'VIN'."""
    return re.sub(r"[~_^]?\{([^}]*)\}", r"\1", p.pinfunction or "")


def is_return_pin(p: Pad) -> bool:
    """The negative or ground side of a supply (-VIN, V-, VSSA, VIN-): where its current returns, never a supply of its own."""
    return any(_RETURN_PIN.match(a) for a in pin_name(p).split("/"))


def is_status_pin(p: Pad) -> bool:
    """Power-good, fault and synchronisation pins, whatever their type says. 'VDD/SYNC' stays a supply."""
    alts = pin_name(p).split("/")
    return any(_STATUS_PIN.match(a) for a in alts) and not any(_PLAIN_SUPPLY_PIN.match(a) for a in alts)


def _positive_supply(p: Pad) -> bool:
    alts = pin_name(p).split("/")
    return (p.pintype == "power_in" and bool(p.net) and any(_PLAIN_SUPPLY_PIN.match(a) for a in alts) and not any(_GROUND.match(a) for a in alts)
            and not is_return_pin(p) and not is_status_pin(p))


_REGULATOR_PIN = re.compile(r"^(?:VOUT|VO|V?FB|V?ADJ|V?SENSE|SW|LX)\d?$", re.I)


def is_sense_input(fp: Footprint, p: Pad) -> bool:
    """A pin typed as an input beside a real supply pin (power_in) of the same chip: it measures a voltage, it draws no
    supply current (shunt monitors, isolated amplifiers). The type alone proves nothing: real supplies are typed input too."""
    if re.match(r"^P?VIN\d?$", pin_name(p), re.I) and any(_REGULATOR_PIN.match(a) for q in fp.pads for a in pin_name(q).split("/")):
        return False  # the input of a regulator
    return p.pintype.startswith("input") and any(_positive_supply(q) for q in fp.pads if q is not p and q.net != p.net)


_SIGNAL_TYPES = {"input", "output", "bidirectional", "tri_state", "open_collector", "open_emitter"}  # what a symbol says of a pin that is no supply
_THERMAL_PIN = re.compile(r"^(?:EP|E?PAD|(?:THERMAL|EXPOSED|POWER)_?PAD|TAB)\d*$", re.I)  # the pad under a chip, PowerPAD included: it cools, and sits on whatever the chip says


def is_thermal_pin(p: Pad) -> bool:
    return bool(_THERMAL_PIN.match(pin_name(p)))


def says_supply(p: Pad) -> bool:
    """Does the pin's name say supply? The first of its names counts, as for nets."""
    first = pin_name(p).split("/")[0]
    return bool(_POWER.match(first) or _PLAIN_SUPPLY_PIN.match(first))


def _backed_supplies(board: Board, grounds: set[str]) -> set[str]:
    """The nets on which something other than a chip's pin speaks for a supply: a capacitor to a ground, or a bead or inductor
    that filters it. A net that holds its voltage has one of them (derived); a gate drive, a sense line or the middle of a
    bridge has none."""
    out = {n for _, a, b in _two_pin_links(board, {"C"}) for n, o in ((a, b), (b, a)) if o in grounds}
    return out | {n for _, a, b in _two_pin_links(board, {"L", "FB"}) for n in (a, b)}


_DOUBTFUL_SUPPLY_NAME = re.compile(r"^(?:IN(?!\d?$)|[A-Z]?V_?(?:SNS|SENSE|SET|SEL|REF|MON|EN|SYNC|SD)|[ADPS]?(?:GND|VSS))", re.I)


def _witnesses(p: Pad, net: str, backed: set[str]) -> tuple[bool, bool, bool]:
    """The three witnesses for "this pin is a supply pin, and its net a supply": the pin's name, the pin's type, and the net itself.
    THE RULE, said here once for both of its uses below: two witnesses make a supply, one does not. One alone was how a gate
    drive typed "power input" became a supply (``_one_sided``); two that were not heard was how a regulator's input on a net
    named after a diode was never looked at (``_sure_supply_pin``). A name counts only where it leaves no doubt: IN is also a
    signal's name (INT, INH, IN+), so of that family only IN and IN1 count; VSNS, VSET, VSEL and VREF begin like supplies and look at
    one or set one; PVSS is a ground."""
    name = pin_name(p).split("/")[0]
    return says_supply(p) and not _DOUBTFUL_SUPPLY_NAME.match(name), p.pintype == "power_in", net in backed


def _one_sided(net: str, pins: list[Pad], backed: set[str]) -> bool:
    """Is the only word for a supply the label of one part's pins, and only half of it: the type "power input" under a name
    that says something else (ACDRV, IP+, MGTRREF), with nothing on the net to back it? Such a pin made its net a supply, and the
    net then made the pin a supply pin: two guesses that held each other up (measured on the grades: six such findings, all wrong)."""
    return net not in backed and len({p.footprint for p in pins}) == 1 and not any(says_supply(p) for p in pins)


BY_ITS_PIN = "supply pin"  # how the reason of such a role begins


def supply_by_its_pin(role: NetRole | None) -> bool:
    """Is this net a supply on the word of one pin's name and type, with no name of its own? What is found there is real, but it
    is the supply of one part behind a diode, a switch or a resistor, mostly a small one."""
    return role is not None and role.source == "pin" and role.reason.startswith(BY_ITS_PIN)


def _sure_supply_pin(net: str, pins: list[Pad], backed: set[str]) -> Pad | None:
    """A pin on this net whose name and type both say supply. That makes the net a supply whatever it is called: KiCad names a
    net after any pad on it (Net-(D1-Pad1) at a regulator's input behind a diode), and a designer after what feeds it."""
    return next((p for p in pins if all(_witnesses(p, net, backed)[:2]) and not is_status_pin(p) and not is_return_pin(p) and not is_thermal_pin(p)), None)


def _named_by_signal(net: str, name: str, pins: list[Pad], backed: set[str]) -> bool:
    """Is this net named by KiCad after a pin that its symbol types as a signal (Net-(U11-VIN1) on an input), with nothing
    on the net to back a supply? Then the name is the pin's and no word about the net: an amplifier's inputs are called VIN too."""
    if net in backed or not _AUTO_NET.match(net):
        return False
    mine = [p for p in pins if _clean(p.pinfunction) == name]
    return bool(mine) and all(p.pintype in _SIGNAL_TYPES for p in mine)


_BARE_PORT = re.compile(r"^(?:GP)?IO_?\d+$", re.I)
_RESET_WORD = re.compile(r"(?:^|_)N?(?:RST|RESET)N?(?:_|$)", re.I)


def _port_names(pads: list[Pad], fp_by_ref: dict[str, Footprint]) -> set[str]:
    """The names, without a leading GP, that the pins on a net bear as port pins: IO2 or GPIO2 on a chip with more than four such
    pins. A memory's IO0 to IO3 are its data lines; a controller's IO0 to IO48 are places where a line starts."""
    out = set()
    for p in pads:
        fp = fp_by_ref.get(p.footprint)
        mine = [a for a in _clean(p.pinfunction).split("/") if _BARE_PORT.match(a)]
        if mine and fp is not None and _many_ports(fp):
            out |= {re.sub(r"^GP", "", a, flags=re.I).upper() for a in mine}
    return out


@_once
def _many_ports(fp: Footprint) -> bool:
    return len({a for q in fp.pads for a in _clean(q.pinfunction).split("/") if _BARE_PORT.match(a)}) > 4


def _no_data_name(name: str, ports: set[str]) -> bool:
    """Names that match a fast data pattern and say no such thing: a port pin's name, on the pin or copied to the net (IO2 says
    where a line starts, not what it carries: a battery's voltage is measured on such a pin), and a bus's reset line
    (SPI_RST_EPD), which a later pattern takes as the slow line it is."""
    return bool(_BARE_PORT.match(name) and re.sub(r"^GP", "", name, flags=re.I).upper() in ports or _RESET_WORD.search(name))


def _strapped_switch(fp: Footprint, net: str) -> bool:
    """Does a chip's switch pin sit on its own supply input? Then the pin is unused, or is an open collector fed from
    that supply: the net is the supply, and nothing on it switches."""
    return any(p.net == net and (_positive_supply(p) or re.match(r"^(?:P?VIN|VM|VCC|VDD|VBAT|VSUP)[_A-D\d]*$", pin_name(p), re.I)) for p in fp.pads)


def _inverting_outputs(board: Board) -> dict[str, str]:
    """{net: why}: negative outputs of inverting converters. Such a chip's GND pin sits on its output, and its inductor runs
    from the switch pin to the real ground (derived: that is what makes the output negative)."""
    coils = _two_pin_links(board, {"L"})
    named = {n for n in board.nets if n and _GROUND.match(short_name(n) or "x") and not _AUTO_NET.match(n)}
    out = {}
    for fp in board.footprints:
        if not is_ic(fp):
            continue
        sw = {p.net for p in fp.pads if p.net and _SW_PIN.match(pin_name(p))}
        own = {p.net for p in fp.pads if p.net and _GROUND.match(pin_name(p) or "x")}
        far = {b if a in sw else a for _, a, b in coils if (a in sw) != (b in sw)}
        if len(own) == 1 and not own & named and far & named:
            out[next(iter(own))] = f"negative output of the inverting converter {fp.ref}: its inductor returns to {short_name(sorted(far & named)[0])}"
    return out


def _likely_grounds(board: Board) -> set[str]:
    """Ground nets by name or by IC ground pins, for topology rules that run before the roles exist."""
    out = {n for n in board.nets if n and _GROUND.match(short_name(n) or "x")}
    floating = _floating_nodes(board)
    return out | {p.net for fp in board.footprints if is_ic(fp) for p in fp.pads
                  if p.net and _GROUND.match(_clean(p.pinfunction) or "x") and not _POWER.match(short_name(p.net) or "x")
                  and p.net not in floating}


def _floating_nodes(board: Board) -> dict[str, str]:
    """{net: why}: nodes between the two switches of a bridge that a driver uses as its reference. A driver's ground pin tells
    what the chip refers to, not that the net is a ground: where one transistor's source meets another's drain, the net swings.
    Only where every chip with a ground pin there is such a driver: isolated (a second ground on another net), or driving
    the upper transistor. A chip whose only ground this is keeps it a ground: behind a protection transistor, say.
    A power stage may call its source pins PGND: then a capacitor across the two switches proves the bridge, and without
    one the net is not known ("")."""
    fps = {fp.ref: fp for fp in board.footprints}
    by_pgnd: set[str] = set()  # parts whose source pins are named as a power ground
    ends: list[tuple[str, str, str, set[str]]] = []  # (ref, drain, source, its other nets); GaN and SiC stages with a driver inside have no gate pin
    for fp in board.footprints:
        if part_kind(fp) != "Q" and not (is_ic(fp) and len(fp.pads) <= 12):
            continue
        ch: dict[str, dict[str, str]] = defaultdict(dict)
        for p in fp.pads:
            if p.net and (m := re.match(r"^(D|S)(?:RAIN|OURCE)?_?(\d?)$", _clean(p.pinfunction), re.I)):
                ch[m.group(2)][m.group(1).upper()] = p.net
        if len(ch) == 1 and "" in ch and "S" not in ch[""]:
            power = {p.net for p in fp.pads if p.net and re.match(r"^P_?GND\d?$", _clean(p.pinfunction), re.I)}
            if len(power) == 1:
                ch[""]["S"] = power.pop()
                by_pgnd.add(fp.ref)
        ends += [(fp.ref, c["D"], c["S"], {p.net for p in fp.pads if p.net} - {c["D"], c["S"]}) for c in ch.values() if len(c) == 2 and c["D"] != c["S"]]
    nodes = {s for _, _, s, _ in ends} & {d for _, d, _, _ in ends}
    nodes = {n for n in nodes if not _GROUND.match(short_name(n) or "x") and not _is_rail_name(n)}
    if not nodes:
        return {}
    by_net: dict[str, list[Pad]] = defaultdict(list)
    for p in board.pads:
        by_net[p.net].append(p)
    links: dict[str, set[str]] = defaultdict(set)
    for _, a, b in _two_pin_links(board, {"R"}):
        links[a].add(b)
        links[b].add(a)
    out = {}
    for n in sorted(nodes):
        high = [(r, near) for r, d, s, near in ends if s == n]
        low = [r for r, d, s, _ in ends if d == n and r not in {h for h, _ in high}]
        if not low:
            continue
        switches = {r for r, _ in high} | set(low)
        inputs = set().union(*(near for _, near in high))
        inputs |= {o for i in inputs for o in links.get(i, ())}
        chips = {p.footprint for p in by_net[n] if p.footprint in fps and p.footprint not in switches and is_ic(fps[p.footprint]) and _GROUND.match(_clean(p.pinfunction) or "x")}

        def drives(ref):
            pads = fps[ref].pads
            return (any(_GROUND.match(_clean(p.pinfunction) or "x") and p.net and p.net != n for p in pads)
                    or any(p.net in inputs and (p.pintype.startswith("output") or _GATE_PIN.match(pin_name(p))) for p in pads))

        if not all(map(drives, chips)):
            continue
        across = {frozenset((d, s2)) for _, d, s, _ in ends if s == n for r2, d2, s2, _ in ends if d2 == n and r2 in low}
        if not chips and any(r in by_pgnd for r, _ in high):
            out[n] = (f"{high[0][0]}'s source, named as a power ground, meets {low[0]}'s drain, and a capacitor spans the two"
                      if across & {frozenset((a, b)) for _, a, b in _two_pin_links(board, {"C"})} else "")
        elif chips:
            out[n] = f"{high[0][0]}'s source meets {low[0]}'s drain, and {sorted(chips)[0]} drives the upper one from there"
    return out


_GATE_PIN = re.compile(r"^(?:V?OUT[A-D+\-HL]?|[HL]?O|GATE|DRV|G)\d?$", re.I)


def _is_rail_name(net: str) -> bool:
    name = short_name(net)
    return bool(_POWER.match(name) or _RAIL_NAME.match(name)) and not re.search(r"SW|LX", name, re.I)


def _transistors(board: Board) -> list[tuple[str, str, str, str]]:
    """(ref, drain net, gate net, source net) for each MOSFET channel with named pins."""
    out = []
    for fp in board.footprints:
        if part_kind(fp) != "Q" and not (is_ic(fp) and len(fp.pads) <= 12):
            continue
        ch: dict[str, dict[str, str]] = defaultdict(dict)
        for p in fp.pads:
            for f in _clean(p.pinfunction).upper().split("/"):
                if p.net and (m := re.match(r"^(G|D|S)(?:ATE|RAIN|OURCE)?_?(\d?)$", f)):
                    ch[m.group(2)][m.group(1)] = p.net
        out += [(fp.ref, c["D"], c["G"], c["S"]) for c in ch.values() if len(c) == 3]
    return out


def _bridge_nodes(board: Board) -> dict[str, tuple[str, float, str]]:
    """Switch nodes made of separate transistors: net -> (kind, confidence, reason).

    - half-bridge: one transistor joins the net to a rail, another to ground (directly or through a shunt);
      an inductor, a gate driver's return pin or an output connector on the net makes it certain
    - gate drivers: the high-side return pins (VS1, SHA) are the phases, not supplies
    - boost and flyback: a transistor to ground on a net with an inductor or transformer winding

    Grounds and nets named as supplies are never switch nodes here, whatever meets on them."""
    grounds = _likely_grounds(board)
    near_ground = set(grounds)
    for fp, a, b in _two_pin_links(board, {"R"}):
        ohm = parse_ohms(fp.value)
        if (a in grounds) != (b in grounds) and ohm is not None and ohm < SHUNT_OHM:
            near_ground |= {a, b}
    coil = {n for _, a, b in _two_pin_links(board, {"L"}) for n in (a, b)}

    def on(test) -> set[str]:
        return {p.net for fp in board.footprints if test(fp) for p in fp.pads if p.net}

    winding, diode = on(lambda f: part_kind(f) == "T"), on(lambda f: part_kind(f) == "D")
    outlet = on(is_connector)
    out: dict[str, tuple[str, float, str]] = {}

    def put(net, kind, conf, why):
        if net and net not in grounds and not _is_rail_name(net) and (net not in out or conf > out[net][1]):
            out[net] = (kind, conf, why)

    for n, why in _floating_nodes(board).items():
        if why:
            put(n, "sw", 0.85 if n in coil | winding else 0.75, f"half-bridge node: {why}")
    fets = _transistors(board)
    ends = {n for _, d, _, s in fets for n in (d, s)}
    returns = {}
    for fp in board.footprints:
        if not is_ic(fp) or not any(_GATE_HIGH_PIN.match(f) for f in _pin_names(fp)):
            continue
        for p in fp.pads:
            f = _clean(p.pinfunction)
            if p.net and p.net not in grounds and _HIGH_RETURN_PIN.match(f):
                returns[p.net] = f"{fp.ref}.{f}"
                put(p.net, "sw", 0.85 if p.net in ends else 0.7, f"high-side return pin {fp.ref}.{f} of a gate driver")
            elif p.net and _HIGH_SUPPLY_PIN.match(f):
                put(p.net, "bst", 0.7, f"bootstrap supply {fp.ref}.{f} swings with the switch node")
    for n in sorted(ends - grounds):
        low = [r for r, d, g, s in fets if d == n and s != n and s in near_ground and g != n]
        high = [r for r, d, g, s in fets if s == n and d != n and d not in grounds and g != n]
        high_p = [r for r, d, g, s in fets if d == n and s != n and s not in near_ground and g != n]
        if low and (high or high_p):
            q = f"{(high or high_p)[0]} and {low[0]}"
            if n in coil or n in winding or n in returns or (high and n in outlet):
                where = "an inductor" if n in coil else "a transformer" if n in winding else f"driver pin {returns[n]}" if n in returns else "a connector"
                put(n, "sw", 0.85, f"half-bridge node: joins {q} and {where}")
        elif low and (n in coil or n in winding):
            put(n, "sw", 0.8, f"{low[0]} switches {'an inductor' if n in coil else 'a transformer winding'} to ground")
    for fp in board.footprints:
        if part_kind(fp) == "Q" and not any(_TRANSISTOR_PIN.match(f) for f in _pin_names(fp)):
            nets = {p.net for p in fp.pads if p.net}
            for n in sorted(nets - near_ground):
                if nets & near_ground and n in diode and n in coil | winding:
                    put(n, "sw", 0.65, f"joins transistor {fp.ref} (no pin names in the file), a diode and "
                                       f"{'a transformer winding' if n in winding else 'an inductor'}")
        elif is_ic(fp):
            for p in fp.pads:
                if p.net in winding and re.match(r"^(?:D|DRAIN)\d?$", _clean(p.pinfunction), re.I):
                    put(p.net, "sw", 0.85, f"power switch {fp.ref}.{p.pinfunction} drives a transformer winding")
    return out


def _output_stage_pins(pins: list[tuple[str, str]]) -> dict[str, tuple[str, float, str]]:
    """Outputs of motor drivers and of class-D amplifiers without bootstrap pins, from one part's
    (net, pin) list: net -> (pin, confidence, note)."""
    out: dict[str, tuple[str, float, str]] = {}
    if any(_MOTOR_PIN.match(f) for _, f in pins):
        for net, f in pins:
            if _MOTOR_OUT_PIN.match(f):
                out[net] = (f, 0.8, "motor driver output {}")
    if any(_AMP_SUPPLY_PIN.match(f) for _, f in pins):
        chans: dict[str, dict[str, tuple[str, str]]] = defaultdict(dict)
        for net, f in pins:
            if m := _AMP_OUT_PIN.match(f):
                chans[m.group("ch").upper()]["+" if m.group("pol") in "Pp+" else "-"] = (net, f)
        for pair in chans.values():
            if len(pair) == 2:  # a bridge-tied output has both ends
                for net, f in pair.values():
                    out.setdefault(net, (f, 0.7, "bridge output {} of a power amplifier, taken as class-D; class-AB parts use the same pin names, so check"))
    return out


def _mark_gate_drives(board: Board, roles: dict[str, NetRole]) -> None:
    """Gates of transistors on a switch node, and the driver pins that feed them: their own role."""
    gates = {g: f"gate of {r}, which switches {short_name(d if roles[d].role == 'switch_node' else s)}" for r, d, g, s in _transistors(board)
             if any(n in roles and roles[n].role == "switch_node" for n in (d, s)) and d in roles and s in roles}
    fets = _transistors(board)
    for r, d, g, src in fets:  # a half-bridge under a supply, also where its middle was not recognised as a switch node
        for r2, d2, g2, s2 in fets:
            if r != r2 and src == d2 and g != g2 and s2 != src and d in roles and roles[d].role == "power" and src in roles and roles[src].role not in ("ground", "power"):
                gates.setdefault(g, f"gate of {r}, in series with {r2} under {short_name(d)}")
                gates.setdefault(g2, f"gate of {r2}, in series with {r} under {short_name(d)}")
    for fp in board.footprints:
        if is_ic(fp) and any(_GATE_HIGH_PIN.match(f) for f in _pin_names(fp)):
            for p in fp.pads:
                f = _clean(p.pinfunction)
                if p.net and (_GATE_HIGH_PIN.match(f) or _GATE_LOW_PIN.match(f)):
                    gates.setdefault(p.net, f"gate driver output {fp.ref}.{f}")
    for net, why in gates.items():
        r = roles.get(net)
        if r and r.role == "other":
            r.role, r.confidence, r.source, r.reason, r.edge_ns = "gate_drive", 0.75, "topology", why, DEFAULT_EDGE_NS["gate_drive"]


def _switching_pins(board: Board) -> dict[str, tuple[str, float, str]]:
    """net -> (kind, confidence, reason) for nets on switch, bootstrap and half-bridge pins.

    SW and LX pins count by name. PH/PHASE and BOOT/CB/BS are also STM32 port H, boot straps and
    motor-driver inputs, so they need evidence: an inductor on the net, a capacitor from the
    bootstrap pin to the switch pin, or other converter pins (FB, VSENSE, PVIN) on the part."""
    inductor_nets = {n for _, a, b in _two_pin_links(board, {"L"}) for n in (a, b)}
    grounds = _likely_grounds(board)
    cap_pairs = {frozenset((a, b)) for _, a, b in _two_pin_links(board, {"C"})}
    out: dict[str, tuple[str, float, str]] = {}

    def put(net: str, kind: str, conf: float, why: str) -> None:
        if net and (net not in out or conf > out[net][1]):
            out[net] = (kind, conf, why)

    for fp in board.footprints:
        if not is_ic(fp):
            continue
        pins = [(p.net, _clean(p.pinfunction)) for p in fp.pads if p.net and p.pinfunction]
        funcs = {f.upper() for _, f in pins}
        ports = sum(bool(_PORT_PIN.match(f)) for f in funcs) >= 3  # a microcontroller or FPGA with GPIO ports
        converter = not ports and any(_CONVERTER_PIN.match(f) for f in funcs)
        sw, strapped = {}, False
        for net, f in pins:
            if _SW_PIN.match(f) or (f.upper() == "SWD" and funcs & {"SWA", "SWB", "SWC"}) or (f.upper() == "SWE" and "SWC" in funcs):
                if _strapped_switch(fp, net):
                    strapped = True
                else:
                    sw[net] = (f, 0.9, "")
        for net, f in pins:
            if net in sw or not _PH_PIN.match(f):
                continue
            boot = [n for n, g in pins if (_BST_PIN.match(g) or _BOOT_PIN.match(g)) and frozenset((n, net)) in cap_pairs]
            if boot:
                sw[net] = (f, 0.9, "; a capacitor joins it to the bootstrap pin")
            elif net in inductor_nets:
                sw[net] = (f, 0.9, "; it drives an inductor")
            elif converter:
                sw[net] = (f, 0.85, "; the part has converter pins")
        bst = {}
        for net, f in pins:
            if net in sw:
                continue
            if _BST_PIN.match(f):
                bst[net] = f
            elif _BOOT_PIN.match(f):
                to_switch = any(
                    n != net and frozenset((n, net)) in cap_pairs and (n in sw or _BRIDGE_OUT_PIN.match(g) or _PH_PIN.match(g)) for n, g in pins
                )
                if to_switch or (sw and not ports and _BOOT_PIN_PLAIN.match(f)):
                    bst[net] = f
        for net, (f, conf, why) in sw.items():
            put(net, "sw", conf, f"connects to switch pin {fp.ref}.{f}{why}")
        for net, f in bst.items():
            put(net, "bst", 0.7, f"bootstrap node {fp.ref}.{f} swings with the switch node")
        if bst and not sw and not strapped:  # with a separate switch pin, OUT is the regulated output, not a half-bridge
            for net, f in pins:
                if (_BRIDGE_OUT_PIN.match(f) or _AMP_OUT_PIN.match(f)) and net not in bst:
                    put(net, "bridge", 0.85, f"half-bridge output {fp.ref}.{f} (part has bootstrap pins)")
        if not sw and not strapped:
            for net, (f, conf, note) in _output_stage_pins(pins).items():
                if net not in grounds:
                    put(net, "bridge", conf, note.format(f"{fp.ref}.{f}"))
    for net, hit in _bridge_nodes(board).items():
        put(net, *hit)
    return out


def _converter_rails(board: Board, roles: dict[str, NetRole], switching: dict[str, tuple[str, float, str]]) -> None:
    """Output rails of converters that no name rule caught (VOUT, or any name): power, not 'other'."""
    grounds = {n for n, r in roles.items() if r.role == "ground"}

    def rail(net: str, conf: float, why: str) -> None:
        r = roles.get(net)
        if r and r.role == "other":
            r.role, r.confidence, r.source, r.reason = "power", conf, "topology", why

    fb_nets = {p.net: f"{fp.ref}.{p.pinfunction}" for fp in board.footprints if is_ic(fp)
               for p in fp.pads if p.net and _FB_PIN.match(_clean(p.pinfunction))}
    divided = {}  # rail -> the feedback pin a resistor joins it to
    for _, a, b in _two_pin_links(board, {"R"}):
        for fb, other in ((a, b), (b, a)):
            if fb in fb_nets and other not in grounds:
                divided[other] = fb_nets[fb]
    decoupled = {n for _, a, b in _two_pin_links(board, {"C"}) if (a in grounds) != (b in grounds) for n in (a, b)} - grounds
    real_sw = {n for n, (kind, conf, _) in switching.items() if kind == "sw" and conf >= 0.8}

    for fp, a, b in _two_pin_links(board, {"L"}):
        for sw, out in ((a, b), (b, a)):
            if sw in real_sw and out not in real_sw:
                rail(out, 0.75, f"converter rail: the far side of {fp.ref} from switch node {short_name(sw) or sw}")
    for fp, a, b in _two_pin_links(board, {"D"}):
        for sw, out in ((a, b), (b, a)):
            if sw in real_sw and (_VOUT_NAME.match(short_name(out)) or out in divided):
                rail(out, 0.75, f"converter output: rectified from switch node {short_name(sw) or sw} by {fp.ref}")
    for fp in board.footprints:
        if not is_ic(fp):
            continue
        funcs = [(p, _clean(p.pinfunction)) for p in fp.pads if p.net]
        fed = any(re.match(r"^(?:P?VIN\d?|VI|IN\d?)$", f, re.I) and roles.get(p.net) and roles[p.net].role == "power" for p, f in funcs)
        regulated = any(_FB_PIN.match(f) or _SW_PIN.match(f) for _, f in funcs)
        for p, f in funcs:
            if re.match(r"^(?:V?OUT\d?|VO\d?)$", f, re.I) and (p.pintype == "power_out" or fed or (regulated and f[:1] in "Vv")):
                rail(p.net, 0.7, f"output pin {fp.ref}.{p.pinfunction} of a regulator or power switch")
    loaded = {p.net for fp in board.footprints if fp.prefix not in {"R", "C", "TP"} for p in fp.pads}
    for net, pin in divided.items():
        if net in decoupled and net in loaded:  # R and C alone: a filtered trim voltage, not a rail
            rail(net, 0.6, f"a resistor feeds it back to {pin} and capacitors decouple it to ground")


_RAIL_WORD = re.compile(r"(?:^|_)(?:[+-]?\d+V\d*|V(?:DD|CC)(?:IO|A|D|Q|\d*)?|VBUS|VBAT)(?:$|_(?:\d+V\d*|IO|ISO|SW))", re.I)
_RAIL_IN = re.compile(r"^(?:\w+_)?(?:VBUS|VBAT|V(?:CC|DD)\w{0,3})_(?:IN|OUT|SW)$", re.I)
_OSC_SIDE_PIN = re.compile(r"^(?:V[DC]{2}\w*|GND|VSS|E(?:N|/D|NABLE)?|OE|ST(?:BY|ANDBY)?|INH(?:IBIT)?|TRI(?:STATE)?|NC|VC(?:ON)?)$", re.I)
_USB_PIN = re.compile(r"^(?:USB_?)?D(?:\+|-|P|M|N)\d?$", re.I)


def _usb_pin(pads: list[Pad], fp_by_ref: dict[str, Footprint]):
    """A net on the D+ or D- pin of a part that has both: a USB connector, PHY or protection array.
    The net name alone is not enough ('D+' is also the rectified mains bus of a power supply)."""
    for p in pads:
        f = _clean(p.pinfunction)
        if _USB_PIN.match(f) and p.footprint in fp_by_ref:
            ends = {q[-1] if q[-1] in "+-" else "+" if "P" in q else "-"
                    for q in (re.sub(r"\d$", "", g.upper()) for g in _pin_names(fp_by_ref[p.footprint]) if _USB_PIN.match(g))}
            if ends == {"+", "-"}:
                return "fast_digital", 0.75, "pin", f"USB data pin {p.footprint}.{f}"
    return None


_SENSE_OUT_PIN = re.compile(r"^(?:SO_?[A-CU-W1-3]?|CSO_?[A-CU-W1-3]?|I?SENSE?_?OUT\w?|CSA_?OUT\w?|IMON|ISMON)$", re.I)
_SENSE_CHIP_PIN = re.compile(r"^(?:VM|VMOT|[IH]N[HL][A-CU-W1-3]|G[HL][A-CU-W1-3]|S[HL][A-CU-W1-3]|S[NP][A-CU-W1-3]|CS[AP]?_?GAIN|I?SENSE?[+\-PN]|IN[+\-]|CS[+\-PN])$", re.I)
_SENSE_OUT_NAME = re.compile(r"^(?P<head>(?:.*_)?(?:DRV\d*|ADC\d*|AN|I?SENSE?|CSA))_SO_?[A-CU-W1-3]?$", re.I)
_TIMING_NAME = re.compile(r"^(?:RT|R_?OSC|RT_?(?:CLK|SYNC|CT))$", re.I)
_TIMING_PIN = re.compile(r"^RT(?:[_/](?:CLK|SYNC|CT|FS))*$", re.I)


def _analog_line(net: str, pads: list[Pad], fp_by_ref: dict[str, Footprint], names: _NetNames, links: dict[str, set[str]], by_net: dict[str, list[Pad]]):
    """Lines whose name looks fast but whose wiring says analog: the outputs of current-sense amplifiers (SO beside a gate
    driver's pins, also behind a resistor), the timing resistor of a converter (RT/CLK), and a transformer's centre tap."""
    for n in (net, *sorted(links.get(net, ()))):
        for p in by_net.get(n, ()):
            fp = fp_by_ref.get(p.footprint)
            if fp and is_ic(fp) and _SENSE_OUT_PIN.match(pin_name(p)) and sum(bool(_SENSE_CHIP_PIN.match(f)) for f in _pin_names(fp)) >= 2:
                return "analog", 0.75, "pin", f"output of a current-sense amplifier ({p.footprint}.{pin_name(p)})"
    sheet, nm = names.key.get(net, ("", ""))
    if (m := _SENSE_OUT_NAME.match(nm)) and not any((sheet, m.group("head") + "_" + w) in names.taken for w in ("SI", "SCK", "SCLK", "CLK", "CS", "NCS")):
        return "analog", 0.6, "name", f"'{nm}' names a sense output (SO) beside a driver or an analog input"
    ics = [p for p in pads if p.footprint in fp_by_ref and is_ic(fp_by_ref[p.footprint])]
    rest = [fp_by_ref[p.footprint] for p in pads if p.footprint in fp_by_ref and not is_ic(fp_by_ref[p.footprint])]
    if len({p.footprint for p in ics}) == 1 and rest and any(part_kind(f) == "R" for f in rest) and all(part_kind(f) in ("R", "C", "TP") for f in rest) \
            and (_TIMING_NAME.match(nm) or any(_TIMING_PIN.match(pin_name(p)) for p in ics)):
        return "analog", 0.7, "topology", f"timing resistor of {ics[0].footprint}: nothing drives a clock into this pin"
    if re.search(r"(?:^|_)(?:[TR]XD?|TD|RD)\d?_?CT\d?$", nm):
        return "analog", 0.6, "name", f"'{nm}' is a transformer's centre tap"
    return None


def _gpio_alternates(pinfunction: str) -> bool:
    """'GPIO47/SPICLK_P', 'PA5/SPI1_SCK': a port pin with a list of what it could do. It does not say what it does."""
    alts = pinfunction.split("/")
    return len(alts) > 1 and any(_PORT_PIN.match(a) for a in alts)


_LED_DATA_PIN = re.compile(r"^D(?:ATA)?_?(?:IN|OUT|I|O)$", re.I)
_LED_VALUE = re.compile(r"WS28\d\d|SK68\d\d|NEOPIXEL|PI15TAT", re.I)


def _slow_bus(net: str, pads: list[Pad], fp_by_ref: dict[str, Footprint], names: _NetNames):
    """Lines known to run at or below about 1 MHz (background: I2C 100 kHz to 1 MHz, addressable LEDs 800 kbit/s), whatever a
    pin or name says: I2C, told by its SDA line, and the data line of addressable LEDs, told by the part."""
    sheet, nm = names.key.get(net, ("", ""))
    if (m := re.match(r"^((?:.*_)?)(SCL|SCK|CLK|SDA)(\d*)$", nm)) and any(
            (sheet, m.group(1) + w + m.group(3)) in names.taken for w in (("SCL", "SCK", "CLK") if m.group(2) == "SDA" else ("SDA",))):
        return "slow_digital", 0.65, "name", f"'{nm}' is an I2C line: it comes with its SDA or clock partner"
    for p in pads:
        fp = fp_by_ref.get(p.footprint)
        if fp and _LED_DATA_PIN.match(_clean(p.pinfunction)) and (part_kind(fp) in ("D", "LED") or fp.prefix == "LED" or _LED_VALUE.search(f"{fp.value} {fp.lib_id}")) \
                and not any(re.match(r"^(?:CLK|CK|CI|CO|CKI|CKO|SCK)", f, re.I) for f in _pin_names(fp)):
            return "slow_digital", 0.7, "pin", f"data line of addressable LEDs ({p.footprint}.{p.pinfunction}), about 800 kbit/s"
    return None


def _default_edge(r: NetRole) -> float | None:
    return RARE_EDGE_NS if r.rare else DEFAULT_EDGE_NS.get(r.role)


def _hertz(text: str) -> float | None:
    if m := re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*([KM])(?:Hz)?(?![A-Za-z])", text, re.I):
        return float(m.group(1)) * {"K": 1e3, "M": 1e6}[m.group(2).upper()]
    return 32768.0 if re.search(r"(?<!\d)32\.?768(?!\d)|OSC32|XTAL32|(?:^|_)LSE(?:$|_)", text, re.I) else None


def _clock_rates(board: Board, roles: dict[str, NetRole], by_net: dict[str, list[Pad]], fp_by_ref: dict[str, Footprint]) -> None:
    """Fill in ``freq_hz`` where a crystal's value or the net name gives it; a 32 kHz clock is not fast.
    A slow crystal's own pins stay sensitive (analog); a slow logic clock becomes slow_digital."""
    for net, r in roles.items():
        if r.role != "clock":
            continue
        xtal = next((fp_by_ref[p.footprint] for p in by_net.get(net, []) if p.footprint in fp_by_ref and is_crystal(fp_by_ref[p.footprint])), None)
        r.freq_hz = (_hertz(xtal.value) or _hertz(xtal.lib_id.split(":")[-1]) if xtal else None) or _hertz(_norm(short_name(net)))
        if r.freq_hz and r.freq_hz <= SLOW_CLOCK_HZ:
            passive = xtal is not None and not any(re.match(r"^V[DC]{2}", f, re.I) for f in _pin_names(xtal))
            r.role = "analog" if passive else "slow_digital"
            r.reason += f"; {r.freq_hz / 1e3:.4g} kHz, too slow to count as a fast net"
            r.edge_ns = _default_edge(r)


def infer_roles(board: Board) -> dict[str, NetRole]:
    by_net: dict[str, list[Pad]] = defaultdict(list)
    fp_by_ref = {fp.ref: fp for fp in board.footprints}
    for p in board.pads:
        if p.net:
            by_net[p.net].append(p)

    switching = _switching_pins(board)
    names = _NetNames(board, by_net, fp_by_ref)
    caps_on: dict[str, int] = defaultdict(int)
    for _, a, b in _two_pin_links(board, {"C"}):
        caps_on[a] += 1
        caps_on[b] += 1

    coils = {n for _, a, b in _two_pin_links(board, {"L"}) for n in (a, b)}
    links: dict[str, set[str]] = defaultdict(set)  # nets one resistor away
    for _, a, b in _two_pin_links(board, {"R"}):
        links[a].add(b)
        links[b].add(a)
    grounds = _likely_grounds(board)
    backed = _backed_supplies(board, grounds)
    links = {n: {o for o in ns if o not in grounds and not _is_rail_name(o)} for n, ns in links.items()}
    inverted = _inverting_outputs(board)
    floating = _floating_nodes(board)
    roles: dict[str, NetRole] = {}
    for net in board.nets:
        if not net or net.startswith("unconnected-"):
            continue
        name = re.sub(r"_?\{([^}]*)\}", r"_\1", short_name(net))  # KiCad's subscripts: '+5V_{SENSE}' is '+5V_SENSE'
        pads = by_net.get(net, [])
        ic_pins = [p for p in pads if p.footprint in fp_by_ref and is_ic(fp_by_ref[p.footprint])]
        pinfuncs = [re.sub(r"~\{([^}]*)\}", r"\1", p.pinfunction or "") for p in ic_pins]
        connectors = sorted({p.footprint for p in pads if p.footprint in fp_by_ref and is_connector(fp_by_ref[p.footprint])})

        role = None
        # 1. net class
        cls = board.netclasses.get(net)
        cls_role = _netclass_role(cls) if cls else None
        # a class named after a ground often holds a whole circuit: its supplies and signals are no grounds
        if cls_role == "ground" and not _GROUND.match(name) and (
                _POWER.match(name) or _RAIL_NAME.match(name) or not any(_GROUND.match(f.split("/")[0]) for f in pinfuncs) and (pinfuncs or _AUTO_NET.match(net))):
            cls_role = None
        # A "power" class usually means "wide traces" and often holds GND and switch nodes too, and a
        # bus class (USB, DDR) also holds the bus's supply and clock: what the net itself says wins there.
        if cls_role == "power" and (_GROUND.match(name) or net in switching):
            cls_role = None
        elif cls_role not in (None, "power", "ground") and (_GROUND.match(name) or _RAIL_NAME.match(name)):
            cls_role = None
        elif cls_role == "fast_digital" and re.search(r"(?:^|_)\w?N?(?:RST|RESET)N?(?:_|$)", _norm(name), re.I):
            cls_role = None  # the bus's reset line
        elif cls_role == "switch_node" and net not in switching and not (net in coils and ic_pins):
            cls_role = None  # 'BTN/SW' holds push-buttons: a class name alone does not make a net switch
        if cls_role == "fast_digital" and _is_clock(_norm(name)):
            role = NetRole(net, "clock", 0.9, "netclass", f"clock by name ('{name}') in the fast net class '{cls}'")
        elif cls_role:
            role = NetRole(net, cls_role, 0.95, "netclass", f"net class '{cls}'")

        if net in floating and not (role and role.role != "ground"):  # the ground pins on it only say what their chips refer to
            role = (NetRole(net, "switch_node", 0.75, "topology", f"half-bridge node: {floating[net]}") if floating[net] else
                    NetRole(net, "other", 0.3, "topology", "a power ground pin meets another transistor's drain: a ground or the middle of a bridge, not known"))
        if role is None and net in inverted:
            role = NetRole(net, "power", 0.8, "topology", inverted[net])
        # ground / power by name are strong and checked early
        if role is None and _GROUND.match(name):
            role = NetRole(net, "ground", 0.95, "name", f"name '{name}' matches a ground pattern")
        gnd_pins = [f for f in pinfuncs if _GROUND.match(f.split("/")[0])]
        if role is None and gnd_pins and len(gnd_pins) == len(pinfuncs) and not _POWER.match(name or "x"):
            role = NetRole(net, "ground", 0.9, "pin", f"all IC pins are ground pins ({', '.join(sorted(set(gnd_pins))[:3])})")
        # An analog or primary-side ground under another name (AVSS, /E): ground pins outnumber supply pins,
        # or one ground pin with several decoupling capacitors. A named rail is left alone: the GND pin of an
        # inverting converter sits on its negative output.
        supply_pins = [f for f in pinfuncs if _POWER.match(f.split("/")[0])]
        if role is None and gnd_pins and not _POWER.match(name or "x") and net not in switching and (
                (len(gnd_pins) >= 2 and len(gnd_pins) > len(supply_pins)) or (not supply_pins and caps_on[net] >= 3)):
            g = next(p for p in ic_pins if _GROUND.match(_clean(p.pinfunction).split("/")[0]))
            role = NetRole(net, "ground", 0.8, "pin", f"{len(gnd_pins)} IC ground pin{'s' if len(gnd_pins) > 1 else ''} ({g.footprint}.{g.pinfunction}) and "
                                                      f"{len(supply_pins)} supply pins sit on it")

        # 2. pin functions
        if role is None:
            if net in switching:
                _, conf, why = switching[net]
                role = NetRole(net, "switch_node", conf, "pin", why)

        # A port pin's list of alternates says nothing about the net, and neither does a net KiCad named after it
        unsure = [f for f in pinfuncs if _gpio_alternates(f)]
        pin_named = bool(_AUTO_NET.match(net)) and _gpio_alternates(name)
        if pin_named and role is None:
            name = ""

        # 3. debug ports and high-speed interfaces (before the generic pin and name patterns)
        if role is None and any(is_antenna(fp_by_ref[p.footprint]) for p in pads if p.footprint in fp_by_ref):
            ae = next(p.footprint for p in pads if p.footprint in fp_by_ref and is_antenna(fp_by_ref[p.footprint]))
            role = NetRole(net, "rf", 0.85, "topology", f"reaches antenna {ae}")
        if role is None and not _POWER.match(name or "x"):
            hit = (names.debug(net, pinfuncs) or _slow_bus(net, pads, fp_by_ref, names) or _analog_line(net, pads, fp_by_ref, names, links, by_net) or _usb_pin(pads, fp_by_ref)
                   or (None if pin_named else names.high_speed(net)) or names.memory_pin(ic_pins))
            if hit:
                role = NetRole(net, *hit)
        if role is None:
            pwr_pins = [p for p in ic_pins if (p.pintype == "power_in" or _POWER.match(pin_name(p).split("/")[0]))  # pin_name: V_{CC} is VCC
                        and not is_status_pin(p)]
            if pwr_pins and (_one_sided(net, pwr_pins, backed) or all(is_thermal_pin(p) or is_return_pin(p) for p in pwr_pins)):
                pwr_pins = []  # a label alone, or the pad under the chip: no word about the net
            measured = [p for p in ic_pins if _POWER.match(pin_name(p).split("/")[0]) and is_sense_input(fp_by_ref[p.footprint], p)]
            if measured and len(measured) == len(ic_pins) and _AUTO_NET.match(net):  # a named rail stays one when something measures it
                role = NetRole(net, "analog", 0.7, "pin", f"measuring input {measured[0].footprint}.{pin_name(measured[0])} beside the chip's own supply pin")
            # one clock-type pin strapped to a supply does not make the supply a clock
            pinfuncs_c = [f for f in pinfuncs if not _CLOCK_CAPABLE.search(f)]
            clocky = [f for f in pinfuncs_c if f not in unsure and any(_is_clock(a) or _RF.search(a) for a in f.split("/"))]
            strapped = role is None and bool(clocky) and bool(pwr_pins) and (bool(_RAIL_WORD.search(name or "")) or len(pwr_pins) >= max(3, 3 * len(clocky)))
            if strapped and not _POWER.match(name or "x"):
                role = NetRole(net, "power", 0.75, "pin", f"feeds {len(pwr_pins)} supply pins ({pwr_pins[0].footprint}.{pwr_pins[0].pinfunction}); "
                                                          f"the {clocky[0]} pin on it is only strapped")
            for f in [] if strapped or role else pinfuncs_c:
                alts_f = f.split("/")
                multi = len(alts_f) > 1
                for alt in alts_f:
                    # a multi-function pin only counts as a clock if the net name agrees
                    if _is_clock(alt) and (not multi or _is_clock(name) or _is_clock(_norm(name))):
                        role = NetRole(net, "clock", 0.8, "pin", f"IC pin function '{f}'")
                        break
                    if _RF.search(alt) and (f not in unsure or _RF.search(name)):
                        role = NetRole(net, "rf", 0.8, "pin", f"IC pin function '{f}'")
                        break
                if role:
                    break
            if role is None and pwr_pins and _POWER.match(name or "x") is None and len(pwr_pins) >= max(1, len(ic_pins) // 2) and not _AUTO_NET.match(net):
                role = NetRole(net, "power", 0.7, "pin", f"feeds power pins ({pwr_pins[0].footprint}.{pwr_pins[0].pinfunction})")
            # an unnamed rail (e.g. behind a ferrite: Net-(C41-Pad1)) that only feeds IC power pins
            elif role is None and _AUTO_NET.match(net) and len(pwr_pins) >= 2 and len(pwr_pins) == len(ic_pins):
                fns = sorted({(p.pinfunction or p.pintype).split("/")[0] for p in pwr_pins})
                role = NetRole(net, "power", 0.65, "pin",
                               f"unnamed net that only feeds power pins ({pwr_pins[0].footprint}: {', '.join(fns[:3])})")

        # 4. topology: crystals and oscillators
        if role is None:
            for p in pads:
                fp = fp_by_ref.get(p.footprint)
                if fp and is_crystal(fp) and not _OSC_SIDE_PIN.match(_clean(p.pinfunction)):
                    if not (_GROUND.match(name) or _POWER.match(name)):
                        role = NetRole(net, "clock", 0.75, "topology", f"connects to crystal/oscillator {fp.ref} ({fp.value})")
                        break

        # strong analog names beat the generic digital patterns
        if role is None and _STRONG_ANALOG.search(name or ""):
            role = NetRole(net, "analog", 0.6, "name", f"name '{name}' matches a reference/filter/feedback pattern")

        # 5. net name, then the names of the pins it reaches
        if role is None and (name or pin_named):
            pin_alts = [a for f in pinfuncs if f not in unsure for a in f.split("/")]
            # a pin's name on a signal pin is no word about the net, neither as the net's name nor as the pin's
            ports = _port_names(ic_pins, fp_by_ref)
            no_supply = _named_by_signal(net, name, ic_pins, backed)
            supply_alts = pin_alts if net in backed else [a for p in ic_pins if p.pintype not in _SIGNAL_TYPES and (f := _clean(p.pinfunction)) and f not in unsure for a in f.split("/")]
            for alts, own in ((list(dict.fromkeys([name, _norm(name)])) if name else [], True), (pin_alts, False)):
                if not own:
                    # a pin that has one function and names a fast interface (TMDS_D0+, RGMII_TXD1)
                    hit = next((h for f in pinfuncs if "/" not in f and (h := names.interface(_norm(f), "", False))), None)
                    if hit:
                        role = NetRole(net, hit[0], round(hit[1] - 0.1, 2), "pin", f"IC pin: {hit[3]}")
                        break
                for pattern, r, conf in (
                    (_POWER, "power", 0.75),
                    (_RAIL_IN, "power", 0.65),
                    (None, "", 0.0),
                    (_CLOCK, "clock", 0.7),
                    (_RF, "rf", 0.65),
                    (_FAST_DIGITAL, "fast_digital", 0.6),
                    (_SLOW_DIGITAL, "slow_digital", 0.6),
                    (_ANALOG, "analog", 0.55),
                ):
                    if pattern is None:
                        # a pin with several functions does not say which one is in use
                        single = alts if own else [f for f in pinfuncs if "/" not in f]
                        h = next((h for a in single if (h := names.low_rate(a, net if own else None, ic_pins))), None)
                        if h:
                            r, conf, why = h
                            role = NetRole(net, r, conf if own else round(conf - 0.1, 2), "name", ("" if own else "pin function: ") + why)
                            break
                        continue
                    if r == "clock" and not own:
                        alts = [a for a in alts if not _CLOCK_CAPABLE.search(a)]
                    if r == "power":
                        hit = None if own and no_supply else next((a for a in alts if (own or a in supply_alts) and pattern.match(a)), None)
                    elif r == "fast_digital":  # a net with neither a chip nor a connector on it carries no data, whatever it is called (TX_PL on a winding and a drain)
                        hit = None if own and not (ic_pins or connectors) else next((a for a in alts if pattern.search(a) and not _no_data_name(a, ports)), None)
                    else:
                        hit = next((a for a in alts if pattern.search(a)), None)
                    if hit:
                        what = f"name '{name}'" if own else f"pin function '{hit}'"
                        role = NetRole(net, r, conf if own else round(conf - 0.1, 2), "name", f"{what} matches {r.replace('_', ' ')} pattern")
                        break
                if role is not None:
                    break

        # two witnesses on the pin, where the rules above found no supply: they left the net without a role, or guessed one from a
        # name that is a pad's or a pin's (Net-(D1-Pad1), IN, EN) or the designer's word for what feeds it (V_IN_F)
        if (role is None or role.source == "name" and role.role in ("analog", "slow_digital") and role.confidence <= 0.6) and (sure := _sure_supply_pin(net, ic_pins, backed)):
            role = NetRole(net, "power", 0.7, "pin", f"{BY_ITS_PIN} {sure.footprint}.{pin_name(sure)}: its name and its type both say so")
        if role is None and cls and (m := _IMPEDANCE_CLASS.search(cls)):
            role = NetRole(net, "fast_digital", 0.5, "netclass", f"net class '{cls}' sets an impedance ({m.group(0)}), so the net is probably fast")
        if role is None:
            fast = next((f for f in unsure if any(_is_clock(a) or _RF.search(a) or _FAST_DIGITAL.search(a) for a in f.split("/"))), None)
            role = NetRole(net, "other", 0.3, "default", f"role unknown: pin '{fast}' can be fast, but the net name does not say so" if fast else "no rule matched")

        role.io_connectors = connectors
        if role.role == "slow_digital" and re.search(r"UART or similar|^(?:pin function: )?chip select", role.reason):
            role.rare = True
        role.edge_ns = _default_edge(role)
        roles[net] = role

    _clock_rates(board, roles, by_net, fp_by_ref)
    _converter_rails(board, roles, switching)
    _filtered_switch_outputs(board, roles)
    _mark_gate_drives(board, roles)
    _pair_differential(roles)
    return roles


def _filtered_switch_outputs(board: Board, roles: dict[str, NetRole]) -> None:
    """Nets on the far side of an inductor from a switch node (LC output filters)."""
    for fp in board.footprints:
        if fp.prefix not in {"L", "FB"}:
            continue
        nets = [p.net for p in fp.pads if p.net]
        sw = [n for n in nets if n in roles and roles[n].role == "switch_node" and roles[n].confidence >= 0.8]
        if not sw:
            continue
        for p in fp.pads:
            r = roles.get(p.net)
            if r and r.role in ("other",) and p.net not in sw:
                r.role, r.confidence, r.source = "analog", 0.6, "topology"
                r.reason = f"filtered output of switch node through {fp.ref} ({fp.value}); carries switching ripple"
                r.edge_ns = None


def _pair_differential(roles: dict[str, NetRole]) -> None:
    suffixes = (("_P", "_N"), ("_P", "_M"), ("+", "-"), ("P", "N"), ("_DP", "_DM"))
    names = {r.net: r for r in roles.values()}
    for net, r in names.items():
        for a, b in suffixes:
            if net.endswith(a):
                partner = net[: -len(a)] + b
                if partner in names:
                    r.diff_partner = partner
                    names[partner].diff_partner = net


# ---- return copper, antennas, isolation ------------------------------------------------


def reference_nets(board: Board, roles: dict[str, NetRole]) -> tuple[set[str], dict[str, str]]:
    """(nets whose pours count as return planes, {other poured net: why it does not count}).

    Grounds always count. A supply counts when at least one capacitor joins it to a ground (own choice of
    test: the return passes through that capacitor); on a board without any such capacitor the test cannot tell
    supplies apart and is not used. Switching nets never count; a pour on an unclassified
    net is an unknown reference, not a missing one."""
    grounds = {n for n, r in roles.items() if r.role == "ground"}
    supplies = {n for n, r in roles.items() if r.role == "power"}
    coupled = {n for fp, a, b in _two_pin_links(board, {"C"}) if (a in grounds) != (b in grounds) and not not_fitted(fp) for n in (a, b)}
    coupled |= {n for b in net_bridges(board) if set(b.nets) & (coupled | grounds) for n in b.nets}
    poured = {z.net for z in board.zones if z.net and not z.keepout and any(z.fills.values())}
    unknown = {}
    for n in sorted(poured):
        role = roles[n].role if n in roles else "other"
        if role == "power" and coupled and n not in coupled and not roles[n].confirmed:
            unknown[n] = "a supply with no capacitor to ground"
        elif role in ("other", "analog"):
            unknown[n] = "its role is not known" if role == "other" else "an analog net"
    return grounds | (supplies - {n for n, r in roles.items() if r.role == "switch_node"} - set(unknown)), unknown


ANTENNA_MIN_MM = 5.0  # own choice: shorter stretches without any copper beneath are treated as faults of the feed


def antenna_tracks(board: Board, roles: dict[str, NetRole]) -> dict[str, list[Track]]:
    """{net: tracks that are the printed antenna itself}: on a net that reaches an antenna part or is named
    after one, the connected run of tracks with no pour on any other layer. The rest of the net is the feed
    and stays subject to every check. Empty on boards without pours, where nothing tells the two apart."""
    fps = {fp.ref: fp for fp in board.footprints}
    nets = {p.net for fp in board.footprints if is_antenna(fp) for p in fp.pads if p.net}
    nets |= {n for n in roles if re.search(r"(?:^|_)(?:ANT|ANTENNA)\d*(?:$|_)", short_name(n), re.I)}
    nets = {n for n in nets if n in roles and roles[n].role == "rf"}
    if not nets or not any(any(z.fills.values()) for z in board.zones if not z.keepout):
        return {}
    fills = {l: board.zone_fill(l) for l in board.copper_layers}
    out: dict[str, list[Track]] = {}
    for net in sorted(nets):
        bare = [t for t in board.tracks if t.net == net and t.length > 0
                and all(t.line.intersection(g).length < 0.2 * t.length for l, g in fills.items() if l != t.layer)]
        runs: list[list[Track]] = []
        for t in bare:
            joined = [r for r in runs if any(t.line.distance(o.line) < (t.width + o.width) / 2 for o in r)]
            runs = [r for r in runs if r not in joined] + [[t] + [o for r in joined for o in r]]
        keep = [t for r in runs if sum(o.length for o in r) >= ANTENNA_MIN_MM for t in r]
        if keep and any(p.footprint in fps for p in board.pads if p.net == net):
            out[net] = keep
    return out


@dataclass
class Straddler:
    """A part whose pins sit in two domains."""

    ref: str
    kind: str  # "transformer" | "optocoupler" | "digital isolator" | "isolated converter" | "capacitor" | "unknown"
    domains: tuple[int, ...]  # indexes into Isolation.domains
    at: tuple[float, float]


@dataclass
class Isolation:
    """What ``barrier.find_gap`` found. ``status`` is "none", "possible" (only the wiring suggests it) or
    "likely" (a known isolating part straddles two domains). Neither says that the board is isolated or safe."""

    status: str = "none"
    domains: list[set[str]] = field(default_factory=list)  # nets per domain; only domains with a return or supply net
    returns: list[list[str]] = field(default_factory=list)  # the ground (else supply) nets that name each domain
    straddlers: list[Straddler] = field(default_factory=list)

    def domain_of(self, net: str) -> int | None:
        return next((i for i, d in enumerate(self.domains) if net in d), None)

    def crosses(self, nets) -> bool:
        """Do these nets lie in more than one domain?"""
        return len({d for d in map(self.domain_of, nets) if d is not None}) > 1

    def to_dict(self) -> dict:
        return {"status": self.status, "returns": self.returns, "straddlers": [asdict(s) for s in self.straddlers]}


_ISOLATOR_VALUE = (
    ("digital isolator", re.compile(r"^(?:ISO[WT]?\d{3,4}|ADUM\w?\d{3,4}|SI86\d\d|MAX(?:149|224|226)\d\d|NSI8\d|CA-?IS\d|IL7\d\d)", re.I)),
    ("optocoupler", re.compile(r"^(?:PC8\d\d|PC817|TLP\d{3}|4N[23]\d|6N13\d|MOC30\d|HCPL|ACPL|EL817|LTV-?\d{3}|VO\d{4}|CNY17|SFH6\d|K1010)", re.I)),
)
_ISOLATOR_WORDS = {"optocoupler": "optocoupler", "opto": "optocoupler", "photocoupler": "optocoupler", "isolator": "digital isolator",
                   "transformer": "transformer", "trafo": "transformer", "xfmr": "transformer"}
OPEN_OHM = 100e3  # own choice: a bleed or bias resistor from here up does not join two domains


def _isolator_kind(fp: Footprint) -> str | None:
    """A known isolating part, by type, value, library words or pins that pair up across a barrier."""
    if part_kind(fp) == "T":
        return "transformer"
    for kind, rx in _ISOLATOR_VALUE:
        if rx.match(fp.value) or rx.match(fp.lib_id.split(":")[-1]):
            return kind
    if fp.prefix in ("J", "P", "CN", "CON"):
        return None
    for w, kind in _ISOLATOR_WORDS.items():
        if w in _part_text_words(fp):
            return kind
    net = {}
    for p in fp.pads:
        if p.net:
            net.setdefault(_clean(p.pinfunction).upper(), p.net)
    if {"ANODE", "CATHODE", "EMITTER", "COLLECTOR"} <= set(net) or {"A", "K", "E", "C"} <= set(net):
        return "optocoupler"
    for a, b in (("GND1", "GND2"), ("GNDA", "GNDB"), ("GNDI", "GNDO"), ("VSS1", "VSS2"), ("-VIN", "-VOUT"), ("VIN-", "VOUT-")):
        if a in net and b in net and net[a] != net[b]:
            return "isolated converter" if "V" in a and "SS" not in a else "digital isolator"
    return None


def role_of(roles: dict[str, NetRole], net: str) -> str:
    r = roles.get(net)
    return r.role if r else "other"


# ---- connectors that may carry cables ----------------------------------------------

_CABLE_WORDS = {"screw", "terminal", "terminalblock", "wj", "usb", "jack", "rj", "barrel", "xlr", "banana", "phoenix", "jst", "molex", "audio",
                "trs", "trrs", "sma", "ufl", "bnc", "speaker", "spk", "wire", "xt", "magjack"}


def _cable_hint(fp: Footprint) -> bool:
    """A cable connector by whole words: 'usb' does not match 'USBLED', nor 'trs' 'TRST'."""
    words = _part_text_words(fp)
    if words & _CABLE_WORDS or any(w.endswith("jack") for w in words):
        return True
    return bool(re.search(r"(?<![A-Za-z])(?:u\.fl|M8|M12)(?![a-z0-9])", f"{fp.lib_id} {fp.value}", re.I))


BOARD_TO_BOARD_HINT = re.compile(r"pin_?header|pin_?socket|header|socket|mezzanine|board.?to.?board|fpc|ffc|edge", re.I)
_NOT_CONNECTOR_PREFIXES = {"R", "C", "L", "FB", "U", "IC", "Q", "D", "Y", "H", "MH", "TP", "SW", "F", "LED"}


def _may_be_wire_pad(fp: Footprint) -> bool:
    return fp.prefix not in _NOT_CONNECTOR_PREFIXES and part_kind(fp) not in _NOT_CONNECTOR_PREFIXES and not is_ic(fp)


def _filtered_exits(board: Board, driven: set[str]) -> tuple[set[str], set[str]]:
    """(switching outputs that go on through an inductor or ferrite to a connector or wire pad, the nets of those exits).
    A bare pad on the first kind is a measuring point; the cable is on the second. A supply made from the output is no exit."""
    links: dict[str, set[str]] = {}
    ends: set[str] = set()
    for fp in board.footprints:
        nets = {p.net for p in fp.pads if p.net}
        if part_kind(fp) in ("L", "FB"):
            if len(nets) == 2 and len(fp.pads) == 2:
                a, b = nets
                links.setdefault(a, set()).add(b)
                links.setdefault(b, set()).add(a)
        elif is_connector(fp) or (any(p.kind == "thru_hole" for p in fp.pads) and _may_be_wire_pad(fp)):
            ends |= nets
    ahead, behind = set(), set()
    for net in driven:
        seen, todo = {net}, [net]
        while todo:
            for n in links.get(todo.pop(), ()):
                if n not in seen and n not in driven and not _is_rail_name(n):
                    seen.add(n)
                    todo.append(n)
        found = (seen - {net}) & ends
        if found:
            ahead.add(net)
            behind |= found
    return ahead, behind


def connector_candidates(board: Board) -> list[dict]:
    """Footprints where a cable could attach: connectors, plus other through-hole parts (wire pads).

    Each entry carries the guess used until the user marks it.
    """
    out = []
    driven = {n for n, (kind, _, _) in _switching_pins(board).items() if kind == "bridge"}
    ahead, behind = _filtered_exits(board, driven)
    for fp in board.footprints:
        th = [p for p in fp.pads if p.kind == "thru_hole"]
        conn = is_connector(fp)
        if not conn and not (th and _may_be_wire_pad(fp)):
            continue
        text = fp.lib_id + " " + fp.value
        if _cable_hint(fp):
            guess, why = "cable", "footprint looks like a cable connector"
        elif not conn and any(p.net in ahead for p in fp.pads):
            guess, why = "none", "a pad ahead of the output filter: the wires leave behind the inductor"
        elif not conn and any(p.net in behind for p in fp.pads):
            guess, why = "cable", "carries an amplifier or motor output behind its filter, which normally leaves on wires"
        elif any(p.net in driven for p in fp.pads):
            guess, why = "cable", "carries amplifier or motor outputs, which normally leave on wires"
        elif BOARD_TO_BOARD_HINT.search(text):
            guess, why = "board_to_board", "footprint looks like a header or socket"
        else:
            guess, why = "none", "no hint in the footprint name"
        pads = [p for p in fp.pads]
        out.append(
            {
                "ref": fp.ref,
                "value": fp.value,
                "lib_id": fp.lib_id,
                "guess": guess,
                "why": why,
                "pads": [[round(p.at[0], 3), round(p.at[1], 3)] for p in pads],
                "through_hole": bool(th),
                "nets": sorted({p.net for p in pads if p.net and not p.net.startswith("unconnected")}),
            }
        )
    return out


def apply_user_roles(roles: dict[str, NetRole], user: dict[str, str], edge_ns: dict[str, float]) -> None:
    """Confirmed roles from the setup override the guesses; edge rates per role apply to all nets."""
    for net, role in user.items():
        r = roles.get(net)
        if r is None:
            continue
        if role != r.role:
            r.rare = False
            r.reason = f"set by you (guess was {r.role.replace('_', ' ')}: {r.reason})"
        else:
            r.reason = f"confirmed by you ({r.reason})"
        r.role, r.confidence, r.source, r.confirmed = role, 1.0, "user", True
    for r in roles.values():
        r.edge_ns = edge_ns.get(r.role, _default_edge(r))


def aggressor_weight(role: str, edge_ns: float | None) -> float:
    """Role weight, scaled by how much faster or slower the edges are than the role's default."""
    import math as _m

    base = AGGRESSOR_WEIGHT.get(role, 0.3)
    default = DEFAULT_EDGE_NS.get(role)
    if not default or not edge_ns:
        return base
    factor = min(1.4, max(0.6, (default / edge_ns) ** 0.25))
    return min(1.0, base * factor)
