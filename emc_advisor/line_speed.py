"""Is the line over a gap fast enough for the gap to matter, as far as the board shows it?

A gap finding says that the plane next to a trace is missing. On the 76 gap findings that independent graders looked at
(blind-results/cases.json) the measured gaps were right nearly always, and 13 were worth acting on. What the other
ones have in common is the line: an SPI bus of a few MHz, a USB pair at 12 Mbit/s, a pin of a microcontroller that
*could* put out a clock, a net whose only sign of speed is its name. ``modest_reason`` names that kind of line. The gap stays
in the notes with this reason; it does not take one of the few places in the main list.

Counted over those 76 (lines of the kind / worth acting on): role from a name alone 12 / 0, SPI 15 / 1, USB data 7 / 0, pairs at
a network transformer 3 / 0, leads of a crystal 1 / 0, word clocks 1 / 0, "this pin can also be a clock" 3 / 0. The one SPI line
worth acting on crossed an opening that held a line to the network cable: ``under_line.cable_in_opening`` keeps that case.

The other way round, nothing here says that a line is harmless: an SPI bus can be run at 50 MHz, and the reason says what was assumed.
A role the user confirmed is never second-guessed.
"""

from __future__ import annotations

import re

from .line_weight import _line
from .roles import _is_clock, _is_rail_name, _norm, is_crystal, is_ic, part_words
from .supply_need import pin_pitch

_SPI = re.compile(r"(?:^|[^A-Z])(?:MOSI|MISO|COPI|CIPO|SCK|SCLK|S-CLK|SDI|SDO)\d*(?:$|[^A-Z])", re.I)
_QUICK = re.compile(r"[QO]SPI|QUAD|OCTO|SDIO|E?MMC|SDMMC|FLASH|PSRAM|HYPER|LCD|TFT|OLED|DISP", re.I)  # serial buses that are run at tens of MHz and more
OLD_PITCH_MM = 2.5  # DIP packages and pin rows
_MEMORY = {"flash", "psram", "sram", "fram"}
_MEMORY_VALUE = re.compile(r"^(?:W25|GD25|MX25|IS25|AT25S|S25F|N25Q|MT25|EN25|XT25|ZB25|BY25|PY25|P25Q|SST2[56]|ESP-?PSRAM|APS\d|LY68)", re.I)
_USB_LINE = re.compile(r"^(?:USB\w*?_?)?D(?:[+-]|[PMN])\d*$|^(?:USB\w*?_?)?D(?:ATA)?[+-]$|^USB_?D(?:[PMN]|[+-])\d*$", re.I)
_USB_FAST = re.compile(r"SS[RT]X|USB[_-]?(?:[HS]S|3)|(?:^|[^A-Z])HS(?:$|[^A-Z])|480|ULPI|SUPERSPEED", re.I)
_USB_12M = re.compile(r"^(?:STM32(?:F[013]|L[014]|G[04])|RP2(?:040|35\d)|ATMEGA\d+U\d|AT90USB|(?:AT)?SAMD(?:21|51)|CH34[01]|CP210\d|FT23[012][RX]|ESP32-?[SC][23]|NRF528[234]\d|PIC18F)", re.I)  # parts whose data sheets name 12 Mbit/s as the fastest
_SHIFT_REGISTER = re.compile(r"(?<![0-9])74[A-Z]*(?:164|165|166|594|595|597)(?!\d)|(?<![0-9])(?:CD|HEF|HCF|MC1)?4(?:021|094)(?!\d)", re.I)
_SHIFT_PIN = re.compile(r"^(?:SRCLK|RCLK|SH_?CP|ST_?CP|CLK_?INH|SRCK|RCK)$", re.I)
_NETWORK_PAIR = re.compile(r"(?:^|_)(?:MDI?|TRD|ETH\w*?_?PAIR)_?\d_?(?:[+-]|[PN])(?:$|_)|(?:^|_)(?:ETH|EPHY|LAN|PHY)\w*?_?[TR][XD]_?(?:[+-]|[PN])$", re.I)  # a pair between a network chip and its transformer
_WORD_CLOCK = re.compile(r"(?:^|[^A-Z])(?:LRCK|LRCLK|LRC|WCLK|WSEL|I2S\w*?_?WS|FSYNC)\d*(?:$|[^A-Z])", re.I)
_CAN_BE = re.compile(r"GPIO|(?:^|_)IO(?:_|\d)|^\d+_|(?:^|_)P[A-K]\d{1,2}(?:_|$)", re.I)  # a pin label that lists what the pin may do
_PIN_SAYS = re.compile(r"IC pin function '([^']*)'")


def _usb_is_quick(ctx, pads, nets) -> bool:
    """Could this USB pair run at 480 Mbit/s: its name or a chip on it says so, or a chip on it has more than one USB port (a
    hub, a card reader, an isolator)."""
    if any(_USB_FAST.search(ctx.name(n)) for n in nets):
        return True
    if any(_USB_12M.match(fp.value or "") for _, fp, _ in pads):  # a pair is as fast as its slower end
        return False
    for _, fp, _ in pads:
        if not is_ic(fp):
            continue
        pins = [(p.pinfunction or "", p.net) for p in fp.pads]
        if any(_USB_FAST.search(f) for f, _ in pins):
            return True
        plus = {n for f, n in pins if n and _is_plus(f)}
        if len(plus) > 1:
            return True
    return False


def _is_usb(ctx, net: str, pads) -> bool:
    return ctx.roles[net].reason.startswith(("USB data pin", "USB data line")) or bool(_USB_LINE.match(ctx.name(net))) or any(n == net and _USB_LINE.match(p.pinfunction or "") for n, _, p in pads)


def quick_usb(ctx, net: str) -> bool:
    """Is ``net`` half of a USB pair that may run at 480 Mbit/s or more?"""
    pads, nets = _line(ctx, net)
    return net in ctx.roles and _is_usb(ctx, net, pads) and _usb_is_quick(ctx, pads, nets)


def _is_plus(pin: str) -> bool:
    return bool(re.search(r"(?:^|_|/|USB|[UD])D\d?_?(?:\+|P)\d?$", pin, re.I))


def _spi(ctx, net: str, pads, nets) -> bool:
    said = _SPI.search(ctx.name(net)) or any(n == net and _SPI.search(p.pinfunction or "") for n, _, p in pads)
    if not said or any(_QUICK.search(ctx.name(n)) for n in nets):
        return False
    return not any(set(part_words(fp.value)) & _MEMORY or set(part_words(fp.lib_id)) & _MEMORY or _MEMORY_VALUE.match(fp.value or "")
                   or any(_QUICK.search(q.pinfunction or "") for q in fp.pads if q.net == n) for n, fp, _ in pads)


def modest_reason(ctx, net: str) -> str:
    """Why a gap under this line is a note: what kind of line it is, in words. '' when it may well be fast."""
    from . import under_line  # here: both serve one check
    from .checks import SURE, _jack_pairs, _known_cable_nets

    r = ctx.roles.get(net)
    if r is None or r.confirmed or r.role not in ("fast_digital", "clock"):
        return ""
    pads, nets = _line(ctx, net)
    name = ctx.name(net)
    for _, fp, _ in pads:
        if is_crystal(fp) and len(fp.pads) <= 4 and any(p.net == net for p in fp.pads) and not any(p.net in ctx.power_nets for p in fp.pads):
            return f"it is a lead of crystal {fp.ref}: its current returns through the crystal's own capacitors, not along a plane"
    if net in _jack_pairs(ctx) or under_line.transformers_on(ctx, net) or _NETWORK_PAIR.search(name) or any(n == net and _NETWORK_PAIR.search(p.pinfunction or "") for n, _, p in pads):
        return "it is half of a pair at a network transformer: the pair carries its own return, and the plane under it matters little"
    if _is_usb(ctx, net, pads) and not _usb_is_quick(ctx, pads, nets):
        return "it is a USB data line, and nothing on the board says that it runs faster than 12 Mbit/s; at that speed a gap rarely matters"
    if _spi(ctx, net, pads, nets):
        return "it is a line of an SPI bus, taken to run at a few MHz; at tens of MHz the gap would matter"
    chips = [(fp, p) for _, fp, p in pads if is_ic(fp)]
    if any(_SHIFT_REGISTER.search(fp.value or "") or _SHIFT_PIN.match(p.pinfunction or "") for fp, p in chips) and not any(_QUICK.search(ctx.name(n)) for n in nets):
        return "it is a line of a shift register, taken to run at a few MHz; at tens of MHz the gap would matter"
    if "parallel bus" in r.reason and any((d := pin_pitch(fp)) and d >= OLD_PITCH_MM for fp, _ in chips) and not any(_QUICK.search(ctx.name(n)) for n in nets) and not any(set(part_words(fp.value)) & _MEMORY for fp, _ in chips):
        return "it is a line of a parallel bus with a chip or board on it whose pins stand 2.54 mm apart: such a bus is taken to run at a few MHz"
    if r.role == "clock" and _WORD_CLOCK.search(name) or any(n == net and _WORD_CLOCK.search(p.pinfunction or "") and not _CAN_BE.search(p.pinfunction or "") for n, _, p in pads):
        return "it is the word clock of an audio bus, at some tens of kHz"
    if (m := _PIN_SAYS.search(r.reason)) and _CAN_BE.search(m.group(1)) and not _is_clock(name) and not _is_clock(_norm(name)):
        return f"only a pin that can do several things ({m.group(1)}) makes it look like a clock; the net's name does not say so"
    if r.source == "name" and r.confidence < SURE and "parallel bus" not in r.reason and not _is_rail_name(net) and net not in _known_cable_nets(ctx):
        return "only its name says that it is fast; tell the tool what it is if it carries a clock or a fast bus"
    return ""
