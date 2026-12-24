"""Measure a sample of the graders' checkable claims on the board files. Usage: sample_check.py CODE_DIR BOARDS_DIR"""
import sys, re, math
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from emc_advisor.board import load_board
from shapely.geometry import box
R = Path(sys.argv[2])
raw = {}
def B(slug):
    p = next((R/slug).glob("*.kicad_pcb")); raw[slug] = p.read_text(errors="replace"); return load_board(p)
def pad(b, ref, n):
    return [p for p in b.pads if p.footprint == ref and p.number == n]
def d(a, c): return min(math.dist(x.center, y.center) for x in a for y in c)
def nets(b, ref): return sorted({(p.number, p.net) for p in b.pads if p.footprint == ref})
def fp(b, ref):
    f = b.footprint(ref); return {k: v for k, v in vars(f).items() if isinstance(v, (str, tuple, float)) and k != "uuid"} if f else None
def show(*a): print(*a)
def on(b, net, layer): return [t for t in b.tracks if t.net == net and t.layer == layer]

def under(b, c):
    q = box(c[0]-.2, c[1]-.2, c[0]+.2, c[1]+.2); out = []
    for l in b.copper_layers:
        for n in sorted({z.net for z in b.zones if z.net}):
            g = b.zone_fill(l, {n})
            if g is not None and g.intersects(q): out.append(l + ":" + n)
    return out
b = B("data-east-ps"); show("data-east C3", fp(b,"C3"), nets(b,"C3"), "Q1", nets(b,"Q1")); 
for n in {p.number for p in b.pads if p.footprint=="Q1"}: show("  Q1."+n, d(pad(b,"Q1",n), pad(b,"C3","1")))
b = B("switchbot-pdm"); show("switchbot U1.39", [(p.net,p.center) for p in pad(b,"U1","39")]); net=pad(b,"U1","39")[0].net
show("  on net", [(p.footprint,p.number,p.center) for p in b.pads if p.net==net], "len", sum(t.length for t in b.tracks if t.net==net)); show("  R8", nets(b,"R8"), "U3", fp(b,"U3"), nets(b,"U3"), "C12", nets(b,"C12"), d(pad(b,"U3","4"),pad(b,"C12","1")))
b = B("moco-rc1"); r=raw["moco-rc1"]; show("moco segments", r.count("(segment"), "zones", r.count("(zone"), "tracks", len(b.tracks), "vias", len(b.vias)); show("  outline", b.outline.bounds if b.outline else None)
for c in ("C19","C20","C21","C22","C25"): show("  ",c, b.footprint(c).at if hasattr(b.footprint(c),"at") else fp(b,c))
show("  J4", [(p.number,p.net,p.kind) for p in b.pads if p.footprint=="J4"], "J6", {(p.net,p.kind) for p in b.pads if p.footprint=="J6"})
b = B("sbc-allwinner-v3s"); show("sbc outline", b.outline and b.outline.bounds); 
for c in ("C903","U103","C106"): show("  ",c,fp(b,c))
pn={}; 
for p in b.pads: pn.setdefault(p.net,0); pn[p.net]+=1
tn={t.net for t in b.tracks}; m={n for n,k in pn.items() if n}; show("  nets", len(m), "without track", len([n for n in m if n not in tn]), "with >=2 pads", len([n for n in m if pn[n]>1]), "of which untracked", len([n for n in m if pn[n]>1 and n not in tn]))
b = B("hardware3driver"); show("h3d Y1", fp(b,"Y1"), [(p.number,p.net) for p in b.pads if p.footprint=="Y1" and p.number in("29","11","2")], "U5", fp(b,"U5"), "C15", nets(b,"C15"), "U5.1-C15.2", d(pad(b,"U5","1"),pad(b,"C15","2")))
b = B("dc-poe-injector"); show("poe T1", fp(b,"T1"), nets(b,"T1")); show("  J2", nets(b,"J2")); show("  net pads EthIN_12_N",[(p.footprint,p.number) for p in b.pads if "EthIN_12_N" in p.net], "D1", fp(b,"D1"), nets(b,"D1"))
b = B("atverter-flyback-r10"); by={}
for p in b.pads:
    if p.net.strip("/") in ("AGND","PGND"): by.setdefault(p.footprint,set()).add(p.net)
show("atverter both nets on", [k for k,v in by.items() if len(v)>1], "gnd-like", sorted({p.net for p in b.pads if "GND" in p.net}))
b = B("tesla-smps"); show("tesla D12", fp(b,"D12"), nets(b,"D12"), "T1", fp(b,"T1"), nets(b,"T1"), "Tr1", nets(b,"Tr1")); show("  D13", nets(b,"D13"), "C13", nets(b,"C13"), "C5", nets(b,"C5"), "R10", nets(b,"R10"))
b = B("hexberry-v"); g=b.zone_fill("In2.Cu",{"GND"})
for n in ("GPIOB_CLKP0","GPIOR_123","GPIOB_TXP07","SPI_MISO"):
    for nn in {t.net for t in b.tracks if t.net.split("/")[-1]==n}:
        ts=on(b,nn,"In1.Cu"); L=sum(t.length for t in ts); c=sum(t.line.intersection(g).length for t in ts); show("hexberry",nn,"In1 length %.2f over In2 GND %.2f"%(L,c))
b = B("echook-bms-comms"); p=pad(b,"D48","1")[0]; show("echook D48.1", p.center, p.net, under(b,p.center), "nearest GND via", min(math.dist(v.at,p.center) for v in b.vias if v.net==p.net))
b = B("ikoka-pro"); show("ikoka U5", fp(b,"U5"))
b = B("rescue-robot-base"); show("rescue A1", fp(b,"A1"), pad(b,"A1","39")[0].net)
b = B("bt-speaker-tpa3118"); show("bt U1", fp(b,"U1"), nets(b,"U1"))
b = B("libredab-lv-bridge")
for l in b.copper_layers: show("libredab",l, {n: round(b.zone_fill(l,{n}).area,0) for n in {z.net for z in b.zones} if b.zone_fill(l,{n}) is not None})
b = B("thinkbook-hub"); show("thinkbook USB2", fp(b,"USB2"), "pads", [p.center for p in b.pads if p.footprint=="USB2"][:12], "pads in square", [(p.footprint,p.number) for p in b.pads if p.poly.intersects(box(103.9,106.35,106.7,109.15))] if hasattr(b.pads[0],"poly") else "")
b = B("mystat"); show("mystat U11", fp(b,"U11"), nets(b,"U11")); n=pad(b,"U11","7")[0].net; show("  nearest cap on", n, sorted((round(math.dist(p.center,pad(b,"U11","7")[0].center),1),p.footprint) for p in b.pads if p.net==n and p.footprint.startswith("C"))[:2])
b = B("arduino-mini-amp"); show("amp U2", fp(b,"U2"), "U2.8-C30", d(pad(b,"U2","8"),pad(b,"C30","1")))
b = B("dc-poe-injector")
for n in ("POE_45","POE_78"): show("poe pads on", n, [(p.footprint, p.number, b.footprint(p.footprint).value) for p in b.pads if p.net == n])
b = B("libredab-lv-bridge")
for l in b.copper_layers:
    for m in b.copper_layers: show("libredab V_LV+ on", l, "over GND on", m, round(b.zone_fill(l,{"/LV_Bridge/V_LV+"}).intersection(b.zone_fill(m,{"GND"})).area, 2))
show("libredab caps on V_LV+", [(p.footprint, b.footprint(p.footprint).value) for p in b.pads if p.net == "/LV_Bridge/V_LV+" and p.footprint.startswith("C")])
b = B("hardware3driver"); i = raw["hardware3driver"].find('"TMC2209"'); show("raw pad 29 with a net:", len(re.findall(r'\(pad "29"[^\n]*\n(?:(?!\(pad ).*\n)*?\s*\(net ', raw["hardware3driver"])), "pads 29 in file:", raw["hardware3driver"].count('(pad "29"'))
b = B("sbc-allwinner-v3s"); f=b.zone_fill("F.Cu"); show("sbc edge segments", re.findall(r'\(gr_(?:line|arc)[^@]*?"Edge.Cuts"', raw["sbc-allwinner-v3s"])[:0], "tracks on layers", {t.layer for t in b.tracks}, len(b.tracks))
b = B("hardware3driver"); show("h3d pads 29", {(p.footprint, b.footprint(p.footprint).value, p.net) for p in b.pads if p.number == "29"})
from shapely.ops import unary_union
def copper(b, layer, ns):
    g = [t.line.buffer(t.width/2) for t in b.tracks if t.layer == layer and t.net in ns]
    z = b.zone_fill(layer, ns); g += [z] if z is not None else []
    g += [q for p in b.pads if p.net in ns for l, q in getattr(p, "polys", {}).items() if l == layer]
    from shapely.geometry import Point
    g += [Point(v.at).buffer(v.size/2) for v in b.vias if v.net in ns]
    return unary_union(g)
b = B("tesla-smps"); print("pad fields", [k for k in vars(b.pads[0])])
show("tesla nets", {n: sorted({p.footprint for p in b.pads if p.net == n})[:14] for n in ("GNDREF","GNDPWR","Net-(C10-Pad1)","Net-(D4-Pad2)","HV+","Net-(C2-Pad1)")})
b = B("ikoka-pro"); n = pad(b,"U3","8")[0].net; show("ikoka U3.8", n, [(p.footprint,p.number,b.footprint(p.footprint).value) for p in b.pads if p.net == n])
b = B("piccante-obd-dongle"); show("piccante caps", [(f.ref,f.value) for f in b.footprints if f.ref.startswith("C") and f.ref[1:].isdigit()]); show("  In1 GND pieces", sorted((round(g.area) for g in getattr(b.zone_fill("In1.Cu",{"GND"}),"geoms",[])), reverse=True))
b = B("data-east-ps"); show("data-east U2", fp(b,"U2")["value"], "nearest 12VU cap", sorted((round(math.dist(p.center,q.center),1),p.footprint) for q in b.pads if q.footprint=="U2" and q.net=="/+12VU" for p in b.pads if p.net=="/+12VU" and p.footprint.startswith("C"))[:2])
show("data-east C18, C17, C26", nets(b,"C18"), nets(b,"C17"), nets(b,"C26"), "U2-C26", sorted((round(math.dist(p.center,q.center),1),p.number,q.number) for q in b.pads if q.footprint=="U2" and q.net=="/+12VU" for p in b.pads if p.footprint=="C26" and p.net=="/+12VU"))
b = B("tesla-smps")
def cu(layer, ns): return unary_union([t.line.buffer(t.width/2) for t in b.tracks if t.layer==layer and t.net in ns] + [b.zone_fill(layer, ns)] + [p.poly for p in b.pads if p.net in ns and layer in p.layers])
for l in ("F.Cu","B.Cu"):
    show("tesla", l, "bus-GNDREF %.2f drain-GNDREF %.2f GNDREF-GNDPWR %.2f" % (cu(l,{"Net-(C10-Pad1)"}).distance(cu(l,{"GNDREF"})), cu(l,{"Net-(D4-Pad2)"}).distance(cu(l,{"GNDREF"})), cu(l,{"GNDREF"}).distance(cu(l,{"GNDPWR"}))), "TP2 value", b.footprint("TP2").value)
b = B("echook-bms-comms"); c = pad(b,"D48","1")[0].center
show("echook near D48.1: vias", sorted((round(math.dist(v.at,c),2), v.net) for v in b.vias)[:4], "GND vias", sorted(round(math.dist(v.at,c),2) for v in b.vias if v.net=="GND")[:2], "plated GND pads", sorted((round(math.dist(p.center,c),2),p.footprint,p.number) for p in b.pads if p.net=="GND" and p.kind=="thru_hole")[:2])
b = B("thinkbook-hub"); t = raw["thinkbook-hub"]; i = [m.start() for m in re.finditer(r'\n\t\(footprint ', t)] + [len(t)]
for a, e in zip(i, i[1:]):
    k = t[a:e]
    if '"Reference" "USB2"' in k:
        X = [(float(x), float(y)) for l in re.findall(r'\(fp_line.*?\(layer "F.SilkS"\)', k, re.S) for x, y in re.findall(r'\((?:start|end) (\S+) (\S+)\)', l)]
        # at (110,110) turned -90: board x = 110 - y, board y = 110 + x
        show("thinkbook USB2 silk on the board: x", 110-max(y for x,y in X), 110-min(y for x,y in X), "y", 110+min(x for x,y in X), 110+max(x for x,y in X), "square x 103.9..106.7 y 106.35..109.15", "courtyard" , "CrtYd" in k)
b = B("echook-bms-comms")
for ref, n in (("D48","1"),("D46","3")):
    q = pad(b,ref,n)[0]
    show("echook", ref, "edge to GND via copper", sorted(round(q.poly.distance(__import__("shapely").Point(v.at).buffer(v.size/2)),2) for v in b.vias if v.net=="GND")[:1], "edge to plated GND pad", sorted((round(q.poly.distance(p.poly),2),p.footprint) for p in b.pads if p.net=="GND" and p.kind=="thru_hole")[:1], "centre to pad edge", sorted((round(__import__("shapely").Point(q.center).distance(p.poly),2),p.footprint) for p in b.pads if p.net=="GND" and p.kind=="thru_hole")[:1], "centre to via centre", sorted(round(math.dist(v.at,q.center),2) for v in b.vias if v.net=="GND")[:1])
