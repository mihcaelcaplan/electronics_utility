"""claims.py: a sample of graders' checkable claims (a distance, a net, a part value) against the board files. Parser only."""
import glob, math, sys
from shapely.geometry import Point
from emc_advisor.board import load_board
def B(s): return load_board(glob.glob(f"/tmp/blind4/boards/{s}/*.kicad_pcb")[0])
def fp(b, r): return b.footprint(r)
def pad(b, r, n): return [p for p in fp(b, r).pads if p.number == n]
def on(b, net): return sorted({f"{p.footprint}.{p.number}" for p in b.pads if p.net == net})
def gap(p, q): return round(p.poly.distance(q.poly), 2)
out = []
def say(n, claim, got, ok): out.append((n, claim, got, ok)); print(f"{n:2} {'HELD' if ok else 'NOT HELD'} | {claim} | found: {got}", flush=True)
b = B("internal-usb-hub"); c = fp(b, "C98"); v = pad(b, "U24", "10")[0]; d = min(gap(p, v) for p in c.pads if p.net == v.net)
say(1, "internal-usb-hub: C98 is 10 uF from +12V to GND, 2.2 mm from U24 pin 10", f"{c.value}, nets {sorted(p.net for p in c.pads)}, {d} mm", "10" in c.value and abs(d - 2.2) < 0.2 and v.net in [p.net for p in c.pads])
b = B("pic0rick-adc"); p = pad(b, "IC1", "13")[0]
say(2, "pic0rick-adc: IC1 is an ADC10065, pad 13 is VIN+, its net holds R11 (18R), C20 (50 pF) and the pin", f"{fp(b,'IC1').value}, pin {p.pinfunction}, net {on(b, p.net)}, R11 {fp(b,'R11').value}, C20 {fp(b,'C20').value}", "ADC10065" in fp(b, "IC1").value and "VIN+" in p.pinfunction and set(x.split('.')[0] for x in on(b, p.net)) == {"IC1", "R11", "C20"})
p = pad(b, "IC2", "8")[0]
say(3, "pic0rick-adc: IC2 is an AD8331, pad 8 VIN, its net holds only the pin and C10 (100 nF), whose other pad is on LON", f"{fp(b,'IC2').value}, pin {p.pinfunction}, net {on(b, p.net)}, C10 {fp(b,'C10').value}, C10 other net pads {[on(b, q.net) for q in fp(b,'C10').pads if q.net != p.net]}", "AD8331" in fp(b, "IC2").value and set(x.split('.')[0] for x in on(b, p.net)) == {"IC2", "C10"})
b = B("lc-rfe-reva2"); p = pad(b, "IC1201", "8")[0]
say(4, "lc-rfe-reva2: IC1201 is a TQL9063, pin 8 VDD goes to L1202 (68 nH) only", f"{fp(b,'IC1201').value}, pin {p.pinfunction}, net {on(b, p.net)}, L1202 {fp(b,'L1202').value}", "TQL9063" in fp(b, "IC1201").value and set(x.split('.')[0] for x in on(b, p.net)) == {"IC1201", "L1202"} and "68" in fp(b, "L1202").value)
b = B("llc-battery-charger"); q = fp(b, "Q11")
say(5, "llc-battery-charger: Q11 is a BC858 with base on LLC-LOA, emitter on LLC-LOA1, collector on PGND1", f"{q.value}, {[(p.number, p.pinfunction, p.net) for p in q.pads]}", "BC858" in q.value and any("PGND1" in p.net for p in q.pads) and any(p.net.endswith("LOA1") for p in q.pads))
b = B("3-phase-energy-monitor"); u = fp(b, "U1"); c = fp(b, "C13")
say(6, "3-phase-energy-monitor: U1 is an NMA0505; C13 is 100 nF from +5V_SYS to GND", f"{u.value}; C13 {c.value} {sorted(p.net for p in c.pads)}", "NMA0505" in u.value and c.value in ("100nF", "100n", "0.1uF") and any("5V_SYS" in p.net for p in c.pads) and any(p.net.endswith("GND") and "ISO" not in p.net for p in c.pads))
b = B("pico-console-v2"); p = pad(b, "U5", "7")[0]
say(7, "pico-console-v2: U5 is an XPT2046 and pin 7 is VBAT", f"{fp(b,'U5').value}, pin 7 {p.pinfunction} on {p.net}", "XPT2046" in fp(b, "U5").value and "BAT" in p.pinfunction.upper())
b = B("am32-esc-natsumi"); caps = [fp(b, f"C{n}") for n in range(18, 24)]; dr = [p for p in fp(b, "Q5").pads if p.net in {q.net for c in caps for q in c.pads} and "GND" not in p.net.upper()]
d = min(gap(p, q) for c in caps[4:] for q in c.pads for p in dr if q.net == p.net) if dr else None
say(8, "am32-esc-natsumi: C18 to C23 are six 10 uF capacitors on the bridge supply, under 3 mm from Q5's drain pads", f"values {[c.value for c in caps]}, nets {sorted({q.net for c in caps for q in c.pads})}, C22/C23 pad to Q5 drain pad {d} mm", dr and all("10" in c.value for c in caps) and d < 3)
b = B("driverino"); p = pad(b, "U1", "7")[0]
say(9, "driverino: U1 is an ATmega32U4 and its pin 7 is on VBUS", f"{fp(b,'U1').value}, pin 7 net {p.net}", "32U4" in fp(b, "U1").value.upper() and "VBUS" in p.net.upper())
b = B("tv070wxm-hat"); c = [p for p in fp(b, "C8").pads if p.number == "1"][0]; p1, p20 = pad(b, "U3", "1")[0], pad(b, "U3", "20")[0]
say(10, "tv070wxm-hat: U3 has two VIN pads on +5V; C8.1 is 1.55 mm from pin 1 and 4.95 mm from pin 20", f"pin 1 {p1.pinfunction}/{p1.net}, pin 20 {p20.pinfunction}/{p20.net}, C8.1 {c.net}: {gap(c, p1)} and {gap(c, p20)} mm", p1.net == p20.net == c.net and abs(gap(c, p1) - 1.55) < 0.15 and abs(gap(c, p20) - 4.95) < 0.15)
b = B("classe-d-v2"); vias = [v for v in b.vias if math.dist(v.at, (78.58, 31.78)) < 0.3]
if vias:
    v = vias[0]; ring = Point(v.at).buffer(v.size / 2); d = min((t.line.buffer(t.width / 2).distance(ring), t.net) for t in b.tracks if t.net != v.net and t.layer == "B.Cu")
    say(11, "classe-d-v2: 0.05 mm between a VCC track and a via of net L11 at (78.58, 31.78) on B.Cu", f"via net {v.net} size {v.size}; nearest other-net track on B.Cu: {d[1]} at {d[0]:.3f} mm", "L11" in v.net and abs(d[0] - 0.05) < 0.03)
else:
    pads = [p for p in b.pads if math.dist(p.at, (78.58, 31.78)) < 0.3]
    say(11, "classe-d-v2: 0.05 mm between a VCC track and a via of net L11 at (78.58, 31.78) on B.Cu", f"no via there; pads there: {[(p.footprint, p.number, p.net, p.size) for p in pads]}", False)
b = B("cheetah-mx4-mini"); q = fp(b, "Q5"); near = [v for v in b.vias if math.dist(v.at, (210.9, 99.5)) < 0.4]
say(12, "cheetah-mx4-mini: Q5's source pad 3 returns through one via with a 0.4 mm hole at (210.9, 99.5)", f"Q5 pad 3 net {[p.net for p in q.pads if p.number == '3']}, vias there {[(v.at, v.drill, v.net) for v in near]}", len(near) == 1 and abs(near[0].drill - 0.4) < 0.01)
print(sum(o[3] for o in out), "of", len(out), "held")
