"""A test of one idea, not a part of the tool: one evidence record per chip pin, set beside what the tool decides today.

    python cloud/pin_evidence.py OUT BOARD.kicad_pcb [BOARD.kicad_pcb ...]

The idea: "is this a supply pin that needs a capacitor?" is answered in three places today (the net's role in roles.py, _supply_pads in
loops.py, _served_pins and what follows it in checks.py), each with its own patterns. Here every pin gets one record of three witnesses,
collected once and without those three places:

    name    what the pin's name says: supply, ground, return, pad, other, or none (the file has no name)
    type    what the symbol types it: power_in, power_out, signal, passive, or none
    net     what the net shows: its own rail name, a capacitor to ground, a feed (bead, inductor or small resistor from such a net, a
            regulator's output, a connector), supply pins of other parts, and what speaks against a supply (only gates, only series
            capacitors, the chip's own output, the chip's own inductor, a winding)

and one verdict from them: "yes" (two witnesses agree), "ask" (one witness and a feed), "no", or "unnamed" (the part has no pin names: no
pin can be a witness, only the net). It reads boards and writes OUT/pins.tsv, OUT/disagree.tsv and a summary; it changes nothing.

What it found, on 114 of the 118 boards in cloud/boards.tsv (four are KiCad 5 files), 14,622 chip pins:
    before the fix it led to (main f7b2a95): 358 pins where the table's "yes" and "served today" differ: table yes and tool no 197, tool yes
    and table no or ask 25, tool yes on parts without pin names 136. Of 70 read (all 25, and 45 of the 197 at random): table right 24,
    tool right 30, unclear 16. So the table was NOT built into the tool: where the tool is right it knows things three witnesses do not
    (clamp arrays, VBUS pins that only sense, op-amp inputs called IN+, plug-in boards, negative supply pins).
    19 of the 45 had one cause, a pin whose name and type both say supply on a net the roles did not call one; roles.py hears those
    two witnesses now. After that: 323 differ (163, 25, 135).
Run it again to see whether the three places have drifted apart: a jump in either count is where to look.
Board files are data: run it with python -I, from outside their folder."""
import collections, csv, pathlib, re, sys

from emc_advisor import checks
from emc_advisor.analysis import build_context
from emc_advisor.board import load_board, not_fitted, parse_ohms
from emc_advisor.loops import _supply_pads, parse_farads
from emc_advisor.project import Setup
from emc_advisor.roles import is_connector, is_ic, part_kind

SUPPLY = re.compile(r"^(?:[A-Z]{0,4}V(?:DD|CC|IN|BAT|BUS|SYS|S|M|IO|I|P|AA|BB|EE|GG|PP|L|LOGIC|CORE|REG)|IN|PV|V\+|\+V|\+?\d+V\d*|\+?\d+\.\d+V)(?:$|[_+A-Z0-9])", re.I)
GROUND = re.compile(r"^(?:[ADPSEC]?GND\w*|[ADP]?VSS\w*|0V|COM)$", re.I)
RETURN = re.compile(r"^(?:[-\u2212]V\w*|V\w*[-\u2212]|VEE\d?|VNEG\d?|RTN|RETURN)$", re.I)
PAD = re.compile(r"^(?:EP|E?PAD|(?:THERMAL|EXPOSED|POWER)_?PAD|TAB)\d*$", re.I)
RAIL = re.compile(r"^(?:[+-]?\d+V\d*\w*|[+-]?\d+\.\d+V\w*|V(?:CC|DD|IN|BUS|BAT|SYS|IO|CORE)\w*|[APD]VDD\w*|\w+_\d+V\d*|\w+_V(?:CC|DD|BUS|BAT))$", re.I)
SIGNAL = {"input", "output", "bidirectional", "tri_state", "open_collector", "open_emitter"}
SMALL_OHM, MIN_F = 10.0, 1e-9


def clean(name: str) -> str:
    return re.sub(r"[~_^]?\{([^}]*)\}", r"\1", name or "").split("/")[0]


def name_says(p) -> str:
    n = clean(p.pinfunction)
    return "none" if not n else "pad" if PAD.match(n) else "ground" if GROUND.match(n) else "return" if RETURN.match(n) else "supply" if SUPPLY.match(n) else "other"


def type_says(p) -> str:
    t = (p.pintype or "").split("+")[0]
    return "none" if not t or t == "unspecified" else t if t in ("power_in", "power_out", "passive") else "signal" if t in SIGNAL else "other"


class Nets:
    """What each net shows, whatever its pins are called."""

    def __init__(self, board):
        self.fps = [f for f in board.footprints if not not_fitted(f)]
        self.on = collections.defaultdict(list)  # net -> [(part, pad)]
        for f in self.fps:
            for p in f.pads:
                if p.net:
                    self.on[p.net].append((f, p))
        self.grounds = {n for n in self.on if GROUND.match(self.short(n))}
        self.held = {n for n in self.on if n not in self.grounds and any(self.two(f, n) & self.grounds and (parse_farads(f.value) or 1.0) >= MIN_F for f, _ in self.on[n] if part_kind(f) == "C")}

    @staticmethod
    def short(net: str) -> str:
        return net.rsplit("/", 1)[-1]

    @staticmethod
    def two(f, net: str) -> set:
        nets = {p.net for p in f.pads if p.net}
        return nets - {net} if len(nets) == 2 else set()

    def shows(self, fp, pin) -> set:
        net, out = pin.net, set()
        rest = [(f, p) for f, p in self.on[net] if f.ref != fp.ref and part_kind(f) != "TP"]
        mine = {p.net for p in fp.pads if p.net} - {net}
        if net in self.grounds:
            return {"ground"}
        if not net.startswith(("Net-(", "unconnected-")) and RAIL.match(self.short(net)):
            out.add("rail-name")
        if net in self.held:
            out.add("capacitor")
        for f, p in rest:
            kind, far = part_kind(f), self.two(f, net)
            ohm = parse_ohms(f.value) if kind == "R" else None
            if kind in ("L", "FB") or kind == "R" and ohm is not None and ohm < SMALL_OHM:
                if far & self.held or any(RAIL.match(self.short(n)) for n in far):
                    out.add("feed")
                if kind == "L" and far & mine - self.grounds - self.held:
                    out.add("own-inductor")
            elif kind == "R" and (far & self.held or any(RAIL.match(self.short(n)) for n in far)):
                out.add("resistor-feed")
            elif is_connector(f):
                out.add("connector")
            elif kind == "T":
                out.add("winding")
            elif is_ic(f):
                if type_says(p) == "power_out":
                    out.add("feed")
                elif name_says(p) == "supply" and type_says(p) != "signal" or type_says(p) == "power_in":
                    out.add("other-supply-pin")
        if any(p.net == net and (p.pintype or "").split("+")[0] in ("output", "power_out") for p in fp.pads):
            out.add("own-output")
        if rest and all(part_kind(f) == "C" for f, _ in rest) and "capacitor" not in out:
            out.add("only-series-capacitors")
        if rest and any(part_kind(f) == "Q" and re.match(r"^(?:G|GATE|B|BASE)\d?$", clean(p.pinfunction), re.I) for f, p in rest) and all(part_kind(f) in ("Q", "D", "R") for f, _ in rest) and not out & {"capacitor", "rail-name"}:
            out.add("only-gates")
        if not rest:
            out.add("alone")
        return out


FOR = {"rail-name", "capacitor", "feed", "other-supply-pin"}
AGAINST = {"ground", "only-gates", "only-series-capacitors", "alone", "winding"}


def verdict(name: str, kind: str, net: set, named: bool) -> str:
    if name in ("ground", "return", "pad") or kind == "power_out" or net & AGAINST or "own-output" in net and "capacitor" not in net:
        return "no"
    if "own-inductor" in net and name != "supply":
        return "no"
    backed = bool(net & FOR)
    if not named:
        return "unnamed" if backed else "no"
    says = name == "supply" and kind != "signal"
    if says and kind == "power_in" or (says or kind == "power_in") and backed or name == "supply" and kind == "signal" and "capacitor" in net:
        return "yes"
    if (says or kind == "power_in") and net & {"resistor-feed", "connector"}:
        return "ask"
    return "no"


def today(ctx, fp) -> dict:
    """{pad id: (net is a supply, in _supply_pads, served)}: what the three places say now. Served: _served_pins less what
    _no_supply and _measures_only take out again; for a part the capacitor check passes over, nothing is served."""
    looked = is_ic(fp) and not is_connector(fp) and not checks._plug_in_board(fp) and not checks._passive_network(ctx, fp) and not checks.TVS_HINT.search(f"{fp.value} {fp.lib_id}")
    supply = {id(p) for p in _supply_pads(ctx, fp)}
    served = {id(p) for p in checks._served_pins(ctx, fp) if not checks._no_supply(ctx, fp, p) and not checks._measures_only(ctx, fp, p)} if looked else set()
    return {id(p): (p.net in ctx.power_nets, id(p) in supply, id(p) in served) for p in fp.pads}


def main(out: str, *boards: str) -> None:
    out = pathlib.Path(out)
    out.mkdir(parents=True, exist_ok=True)
    rows, failed = [], []
    for path in boards:
        slug = pathlib.Path(path).parent.name
        try:
            board = load_board(path)
            ctx = build_context(board, Setup())[0]
        except Exception as e:  # a KiCad 5 file: said, not hidden
            failed.append((slug, type(e).__name__))
            continue
        nets = Nets(board)
        for fp in board.footprints:
            if not is_ic(fp) or not_fitted(fp) or is_connector(fp):
                continue
            named, now = any(p.pinfunction for p in fp.pads), today(ctx, fp)
            seen = set()
            for p in fp.pads:
                if not p.net or p.net.startswith("unconnected-") or (key := (p.net, clean(p.pinfunction) or p.number if named else p.net)) in seen:
                    continue  # one row per pin name and net, as the check groups them
                seen.add(key)
                n, t, shows = name_says(p), type_says(p), nets.shows(fp, p)
                role, supply, served = now[id(p)]
                rows.append({"board": slug, "part": fp.ref, "value": fp.value[:24], "pin": p.pinfunction or p.number, "net": p.net, "name": n, "type": t, "shows": " ".join(sorted(shows)),
                             "table": verdict(n, t, shows, named), "role_power": int(role), "supply_pad": int(supply), "served": int(served), "pads": len(fp.pads)})
    with open(out / "pins.tsv", "w", newline="") as f:
        w = csv.DictWriter(f, list(rows[0]), delimiter="\t")
        w.writeheader()
        w.writerows(rows)
    differ = [r for r in rows if (r["table"] == "yes") != bool(r["served"])]
    with open(out / "disagree.tsv", "w", newline="") as f:
        w = csv.DictWriter(f, list(rows[0]), delimiter="\t")
        w.writeheader()
        w.writerows(differ)
    count = collections.Counter((r["table"], r["served"]) for r in rows)
    print(f"{len(boards) - len(failed)} boards read, {len(failed)} not ({', '.join(s for s, _ in failed)}); {len(rows)} pins of chips")
    print("table verdict x served today:", ", ".join(f"{t}/{'served' if s else 'not'} {n}" for (t, s), n in sorted(count.items())))
    print(f"disagreements (table 'yes' against served): {len(differ)}; of them table yes, tool no: {sum(r['table'] == 'yes' for r in differ)}; tool yes, table not: {sum(r['table'] != 'yes' for r in differ)}")
    print("tool yes, table not, by table verdict:", dict(collections.Counter(r["table"] for r in differ if r["served"])))
    inner = sum(1 for r in rows if r["role_power"] and not r["supply_pad"] and r["name"] not in ("ground", "return", "pad") and r["type"] != "power_out"), sum(1 for r in rows if r["supply_pad"] and not r["served"])
    print(f"inside the tool: on a supply net but not in _supply_pads {inner[0]}; in _supply_pads but not served {inner[1]}")


if __name__ == "__main__":
    main(*sys.argv[1:])
