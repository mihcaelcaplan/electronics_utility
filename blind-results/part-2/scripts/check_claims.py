"""Blind round: a sample of the graders' cheap claims (a part's value, what is on a net, a distance) checked against the board files
with the parser alone. Prints one line per claim: held / did not hold, and what the file shows."""
import csv, math, pathlib, sys
from emc_advisor.board import load_board

WORK = pathlib.Path(sys.argv[1])
files = {r["slug"]: WORK / "boards" / r["slug"] / r["file"] for r in csv.DictReader(open(WORK / "download.tsv"), delimiter="\t")}
boards = {}


def B(slug):
    if slug not in boards:
        b = load_board(files[slug])
        boards[slug] = (b, {f.ref: f for f in b.footprints})
    return boards[slug]


def pads_on(slug, net):
    b, _ = B(slug)
    return sorted(f"{p.footprint}.{p.number}" for p in b.pads if p.net == net or p.net.endswith("/" + net))


def pad(slug, ref, num=None, name=None):
    _, fps = B(slug)
    return next(p for p in fps[ref].pads if (num and p.number == num) or (name and p.pinfunction == name))


def dist(a, b):
    return a.poly.distance(b.poly)


out = []
def claim(slug, grader, text, held, shows):
    out.append((slug, grader, text, "held" if held else "DID NOT HOLD", shows))


_, f = B("pen-oscilloscope"); claim("pen-oscilloscope", "grader-4, second-1", "U2 is a CPC1017N relay, C3 is 47 nF", "CPC1017" in f["U2"].value.upper() and "47" in f["C3"].value, f"U2={f['U2'].value}, C3={f['C3'].value}")
n = pad("f1tenth-powerboard", "J1", name="D+").net; on = pads_on("f1tenth-powerboard", n); claim("f1tenth-powerboard", "grader-6, second-1", "the D+ net holds only two pads of J1", len(on) == 2 and all(x.startswith("J1.") for x in on), f"{n}: {on}")
_, f = B("kururugi-esc"); claim("kururugi-esc", "grader-4, second-1", "C10 and Q1 are both on F.Cu already", pad("kururugi-esc", "C10", "1").layers[0] == pad("kururugi-esc", "Q1", "1").layers[0] == "F.Cu", f"C10 on {pad('kururugi-esc','C10','1').layers[0]}, Q1 on {pad('kururugi-esc','Q1','1').layers[0]}")
vb = pad("kururugi-esc", "C10", "1").net if "BAT" in pad("kururugi-esc", "C10", "1").net.upper() else pad("kururugi-esc", "C10", "2").net
caps = [r for r in ("C1", "C2", "C3", "C4", "C5") if any(p.net == vb for p in f[r].pads)]
claim("kururugi-esc", "grader-4, second-1", "C1 to C5 (2.2 uF) are on the bridge's supply", len(caps) == 5 and all("2.2" in f[r].value or "2u2" in f[r].value.lower() for r in caps), f"on {vb}: {caps}, values {[f[r].value for r in ('C1','C2','C3','C4','C5')]}")
_, f = B("rusty-probe"); claim("rusty-probe", "grader-1", "U7 is a NUF2042 USB termination and ESD array", "NUF2042" in f["U7"].value.upper(), f"U7={f['U7'].value}")
_, f = B("ribbit-frog-solar"); claim("ribbit-frog-solar", "grader-2", "U3 is an EMIF03-SIM02M8 filter array", "EMIF03" in f["U3"].value.upper(), f"U3={f['U3'].value}")
_, f = B("smart-motor-driver"); p = pad("smart-motor-driver", "IC1", name="IN_HS1"); on = pads_on("smart-motor-driver", p.net)
claim("smart-motor-driver", "grader-4", "IC1 is an MC33883 and IN_HS1 is driven by IC3 (74HC125), also feeding IC1.IN_LS2", "33883" in f["IC1"].value and any(x.startswith("IC3.") for x in on) and "125" in f["IC3"].value, f"IC1={f['IC1'].value}, IC3={f['IC3'].value}, {p.net}: {on}")
b, _ = B("smart-motor-driver"); w = sorted({round(t.width, 3) for t in b.tracks}); claim("smart-motor-driver", "grader-4", "every one of the 1907 tracks is 0.2 mm wide", w == [0.2] and len(b.tracks) == 1907, f"{len(b.tracks)} tracks, widths {w[:6]}")
_, f = B("llc-1200w-v4"); claim("llc-1200w-v4", "grader-5", "IC9 is an ACS70331 current sensor; C4 (100 nF) is about 4 mm from its VCC", "ACS70331" in f["IC9"].value.upper() and 2 < min(dist(pad("llc-1200w-v4", "IC9", name="VCC"), q) for q in f["C4"].pads) < 6, f"IC9={f['IC9'].value}, C4={f['C4'].value}, {min(dist(pad('llc-1200w-v4','IC9',name='VCC'), q) for q in f['C4'].pads):.1f} mm")
_, f = B("imu-array-processing"); c = f["C33"]; claim("imu-array-processing", "grader-5, second-2", "C33 is a three-terminal feedthrough capacitor about 1.2 mm from IC2.VCC", len(c.pads) >= 3 and min(dist(pad("imu-array-processing", "IC2", name="VCC"), q) for q in c.pads) < 2, f"C33={c.value}, {len(c.pads)} pads on {sorted({q.net for q in c.pads})}, {min(dist(pad('imu-array-processing','IC2',name='VCC'), q) for q in c.pads):.2f} mm edge to edge")
_, f = B("freeeeg32"); p16 = pad("freeeeg32", "U18", "16"); claim("freeeeg32", "grader-6", "U18 is an ADuM1402; C136 (100 n) is 1.8 mm from U18.16 and returns to that side's own ground", "ADUM1402" in f["U18"].value.upper() and min(dist(p16, q) for q in f["C136"].pads) < 2.5 and any(q.net == p16.net for q in f["C136"].pads), f"U18={f['U18'].value}, C136={f['C136'].value} on {sorted(q.net for q in f['C136'].pads)}, {min(dist(p16, q) for q in f['C136'].pads):.1f} mm edge to edge")
on = pads_on("adc-module-4ch", "2V5D_EN"); claim("adc-module-4ch", "grader-6", "2V5D_EN has two pads: U15.4 and a pin of JB3", len(on) == 2 and any(x.startswith("U15.") for x in on) and any(x.startswith("JB3.") for x in on), f"{on}")
on = pads_on("adc-module-4ch", "X12"); _, f = B("adc-module-4ch"); claim("adc-module-4ch", "grader-6", "X12 joins U24 (Si5342) to pads of crystal Y1 and nothing else", {x.split(".")[0] for x in on} == {"U24", "Y1"}, f"{on}, U24={f['U24'].value}")
b, f = B("qzsi-leg-board"); nets = sorted({z.net for z in b.zones if any(z.fills.values())}); claim("qzsi-leg-board", "grader-5", "the board has filled pours on DC+, DC- and AC, and no ground net", len(nets) >= 3 and not any("GND" in n.upper() for n in b.nets if n), f"filled pours on {nets}; nets with GND in the name: {[n for n in b.nets if n and 'GND' in n.upper()]}")
b, f = B("spirit-cm5-carrier"); x1 = b.outline.bounds[2] if b.outline is not None else None
claim("spirit-cm5-carrier", "grader-5", "U11 and U10 are parked outside the board outline; C60 to C62 (22 uF) are on the 5V net", x1 is not None and f["U11"].pads[0].center[0] > x1 and f["U10"].pads[0].center[0] > x1 and all("22" in f[r].value for r in ("C60", "C61", "C62")),
      f"outline x max {x1 and round(x1,1)}, U11 at x {f['U11'].pads[0].center[0]:.1f}, U10 at x {f['U10'].pads[0].center[0]:.1f}, C60..62 = {[f[r].value for r in ('C60','C61','C62')]} on {sorted({q.net for r in ('C60','C61','C62') for q in f[r].pads})}")
_, f = B("uzab"); claim("uzab", "grader-3", "U2 is a Zynq-7000 with a pin RSVDVCC1", any(p.pinfunction == "RSVDVCC1" for p in f["U2"].pads) and ("7Z" in f["U2"].value.upper() or "ZYNQ" in f["U2"].value.upper() or "XC7" in f["U2"].value.upper()), f"U2={f['U2'].value}")
b, f = B("rioctrl-controller"); srv = [r for r, x in f.items() if "SRV05" in x.value.upper()]; claim("rioctrl-controller", "grader-1", "the parts of its four capacitor findings are SRV05-4 TVS arrays", len(srv) >= 4, f"{len(srv)} parts with SRV05 in the value: {srv[:8]}")
_, f = B("my-bikes-got-led"); claim("my-bikes-got-led", "grader-2", "U2 is an IP5310; C22 to C25 are 22 uF", "IP5310" in f["U2"].value.upper() and all("22" in f[r].value for r in ("C22", "C23", "C24", "C25")), f"U2={f['U2'].value}, C22..25={[f[r].value for r in ('C22','C23','C24','C25')]}")
w = csv.writer(sys.stdout, delimiter="\t")
w.writerow(["board", "grader", "claim", "result", "the file shows"])
w.writerows(out)
print(f"# {sum(r[3] == 'held' for r in out)} of {len(out)} held", file=sys.stderr)
