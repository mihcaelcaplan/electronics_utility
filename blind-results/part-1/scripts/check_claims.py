"""A sample of graders' claims that can be checked cheaply against the board files: nets, part values, a distance. Prints each claim and what the
file shows. No verdict is changed by it."""
import math, pathlib, re, sys
from emc_advisor.board import load_board

S = pathlib.Path(sys.argv[1])
def B(slug):
    return load_board(next((S / "boards" / slug).glob("*.kicad_pcb")))
def pads(b, net):
    return sorted(f"{p.footprint}.{p.number}" for p in b.pads if p.net == net)
def pad(b, ref, num):
    return next(p for p in b.pads if p.footprint == ref and p.number == num)
def value(b, ref):
    return next(f.value for f in b.footprints if f.ref == ref)
out = []
def claim(grader, slug, text, held, shown):
    out.append((grader, slug, text, "held" if held else "DID NOT HOLD", shown))

b = B("raziz1-bt-speaker"); g = [v for v in b.vias if "GND" in v.net.upper()]
claim("g1", "raziz1-bt-speaker", "no ground via on the board (0 of 23 vias)", len(g) == 0 and len(b.vias) == 23, f"{len(g)} ground vias of {len(b.vias)}")
b = B("azonenberg-common-ibc"); n = pad(b, "U5", next(p.number for p in b.pads if p.footprint == "U5" and p.pinfunction == "IN_N")).net
claim("g5/g7", "azonenberg-common-ibc", "U5.IN_N net joins only U5 and shunt R18; U5 is an AD8218", set(x.split(".")[0] for x in pads(b, n)) == {"U5", "R18"} and "AD8218" in value(b, "U5"), f"{pads(b, n)}; U5 = {value(b, 'U5')}")
b = B("icepi-sbc"); n = next(p.net for p in b.pads if p.footprint == "U24" and p.pinfunction == "VIN_LDO_OUT")
claim("g8", "icepi-sbc", "U24.VIN_LDO_OUT net has only two pads, U24.21 and L7.1", pads(b, n) == ["L7.1", "U24.21"], str(pads(b, n)))
b = B("sync-buck-58w")
c15, r10 = {p.number: p.net for p in b.pads if p.footprint == "C15"}, {p.number: p.net for p in b.pads if p.footprint == "R10"}
caps = [f.ref for f in b.footprints if f.ref.startswith("C") and {p.net for p in f.pads} >= {"/VIN_FILTERED", "/GND"}]
claim("g2/g7", "sync-buck-58w", "C15 returns through R10 (net /DAMPING); no capacitor from /VIN_FILTERED to /GND", "/DAMPING" in c15.values() and "/DAMPING" in r10.values() and not caps, f"C15 {c15}, R10 {r10}, caps VIN_FILTERED-GND: {caps}")
claim("g2/g7", "sync-buck-58w", "Q4 is a 2N5401 with a pad on /SW", "5401" in value(b, "Q4") and "/SW" in {p.net for p in b.pads if p.footprint == "Q4"}, f"Q4 = {value(b, 'Q4')}, nets {sorted({p.net for p in b.pads if p.footprint == 'Q4'})}")
b = B("silkscreen-ereader"); u, c2 = pad(b, "U11", "6"), [p for p in b.pads if p.footprint == "C2"]
near = min(c2, key=lambda p: p.poly.distance(u.poly)); other = next(p for p in c2 if p is not near)
claim("g3", "silkscreen-ereader", "C2 is on U11.6's net about 2.2 mm from the pin; its other pad goes to R84, not straight to ground", near.net == u.net and math.dist(near.center, u.center) < 3 and "R84" in {x.split(".")[0] for x in pads(b, other.net)} and "GND" not in other.net.upper(),
      f"C2 pad on {near.net}, {math.dist(near.center, u.center):.2f} mm centre to centre; other pad net {other.net}: {pads(b, other.net)}")
b = B("zynq-a9-mb"); n = next(p.net for p in b.pads if p.footprint == "U10" and p.pinfunction.startswith("VCCBATT"))
claim("g4", "zynq-a9-mb", "the VCCBATT net has exactly two pads, U10.F11 and R15.1", pads(b, n) == ["R15.1", "U10.F11"], f"{n}: {pads(b, n)}")
b = B("ac-dc-24v-5a"); n = next((x for x in b.nets if x.strip("/") == "FET+" or x.endswith("FET+")), None)
claim("g3", "ac-dc-24v-5a", "net FET+ has only two pads, Q5 drain and D23 anode", n is not None and {x.split(".")[0] for x in pads(b, n)} == {"Q5", "D23"} and len(pads(b, n)) == 2, f"{n}: {pads(b, n)}")
b = B("pd-power-bank-30w"); q = pad(b, "Q1", "5"); ts = [t for t in b.tracks if t.net == q.net]
claim("g2", "pd-power-bank-30w", "Q1.5 (net of D3.K) is fed by 0.2 mm track", any(abs(t.width - 0.2) < 1e-6 and t.line.distance(q.poly) < 0.01 for t in ts), f"net {q.net}: track widths touching Q1.5: {sorted({t.width for t in ts if t.line.distance(q.poly) < 0.01})}; all widths on the net {sorted({t.width for t in ts})}")
b = B("bedcooler"); f = next(f for f in b.footprints if f.ref == "C105")
from shapely.geometry import Point
d = b.outline.distance(Point(f.at)) if b.outline is not None else float("nan")
claim("g7", "bedcooler", "C105 sits about 36 mm outside the board outline", b.outline is not None and not b.outline.contains(Point(f.at)) and 30 < d < 42, f"C105 at {f.at}, {d:.1f} mm outside the outline")
b = B("dpf-monitor-esp32p4"); v = min((v for v in b.vias if "GND" in v.net.upper()), key=lambda v: math.dist(v.at, (134.68, 133.0)))
claim("g3", "dpf-monitor-esp32p4", "nearest ground via to D4's ground pad (134.68,133.0) is at (135.75,135.5), 2.7 mm away", math.dist(v.at, (135.75, 135.5)) < 0.05, f"nearest ground via at {v.at}, {math.dist(v.at, (134.68, 133.0)):.2f} mm")
b = B("steam-powerplant-dcdc3"); rules = (S / "boards/steam-powerplant-dcdc3").glob("*.kicad_pro")
import json
r = json.loads(next(rules).read_text())["board"]["design_settings"]["rules"]
claim("g8", "steam-powerplant-dcdc3", "the project's copper-to-edge clearance is set to 0", float(r.get("min_copper_edge_clearance", -1)) == 0, f"min_copper_edge_clearance = {r.get('min_copper_edge_clearance')}")
for o in out:
    print(" | ".join(map(str, o)))
print(sum(o[3] == "held" for o in out), "of", len(out), "held")
