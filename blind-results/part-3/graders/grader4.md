# grader4: layout findings review

14 entries on 4 boards, plus one board with no entries. Verdicts: TRUE-ACT 4, TRUE-MINOR 7, FALSE 2, esd_place POOR 1.

Procedure note: I read the whole pack in one go before looking at any board, so my step 1 for the four boards with entries was not blind to their findings. The step 1 problems below were all derived from my own geometry scripts (in this folder), but that order is a departure from the brief.

## data-east-ps (2 layers, LM3150 5 V buck + LM5085 12 V buck, pinball supply)

Step 1 problems
1. LM5085 (U2) is not Kelvin-connected to its sense resistor. U2.VIN reaches R7.1 through 224 mm of track (0.3 and 0.5 mm, joining the 3.5 mm +12VU bus near bulk C4, about 100 mm upstream of R7), ISEN runs 41 mm, PGATE 41 mm of 0.2 mm track. The bus drop of the load current adds to the 10 mOhm sense voltage. Must-fix. Only partly covered: item 4 flags the missing VIN capacitor, not the sense reference.
2. The 12 V buck's hot loop (C26, R7, Q3, D4) is about 95 mm round and its ground return necks through one 0.6 mm-drill via and a 1 mm track of 25.6 mm; only a 33 uF polymer capacitor, no ceramic. Not covered.
3. B.Cu ground is hatched (1 mm bars, 2 mm gaps) under both converters. Not covered (item 5 talks about B.Cu but says something else).

Findings
- /1 hot_loop FALSE. C3 is a 10 uF X7R (value given as a part number) 9.2 mm from Q1.D on the same pour; the tool missed it and proposed a duplicate.
- /2 edge_decap TRUE-MINOR. U1.VIN to C2 is 83.5 mm routed; VCC cap is close, so low risk, cheap to fix.
- /3 switch_node TRUE-MINOR. 235 mm2 pour, forced by TO-220 spacing; the "sensitive" neighbours are not sensitive.
- /4 edge_decap TRUE-ACT. No VIN-GND capacitor at U2; nearest is 219 mm away by track.
- /5 return_gap TRUE-MINOR, explanation wrong. 15 mm of via stubs inside the B.Cu ground hatch; fix not possible on F.Cu.

## atverter-flyback-r10 (2 layers, ATmega328P + flyback power stage)

Step 1 problems
1. AGND and PGND are separate B.Cu planes (0.40 mm gap) with no join on the board; PWM, +5Vcc, IH and VH cross the split. The MCU sits on AGND, its 5 V regulator and gate driver on PGND. Only an off-board wire between the SignGNDs and PowGNDs headers (about 60 mm apart) could join them. Must-fix. Not covered.
2. The power-stage netlist in the board file is inconsistent: Cin1-3 return to the MOSFET drain net, no capacitor from Vin(+) to PGND, transformer pads on stray "unconnected" nets, header Xfm(-) on the gate net. Must-fix or at least must-check. Partly covered by item 3.

Findings
- /1 return_gap (MOSI) TRUE-MINOR. 11 mm off-plane confirmed, but it runs above a 5 V track's clearance slot; slow SPI. Hidden fix: no effect.
- /2 return_gap (SCLK) TRUE-MINOR. 21 mm run in a slot of the ground plane; coplanar return is close.
- /3 edge_decap TRUE-ACT. No capacitor from Vin(+) to PGND on the whole rail.
- /4 edge_decap TRUE-ACT. ATmega has no bypass; C2 belongs to the ACS712. Small error: "closer to Header1".

## orbweaver (4 layers, CC1310 Pi HAT)

Step 1 problems
1. USB-C data lines have no ESD clamp (JTAG has a TPD6E004, USB has none). Covered by item 1.
Nothing else found: RF feed is 0.345 mm over a solid In1 plane with a via fence, every CC1310 supply pin has a capacitor within 2.1 mm, DC/DC node is 1.8 mm long.

Findings
- /1 connector TRUE-ACT.
- /2 edge_decap question TRUE-MINOR. DCDC_SW is the switch node; the name and the inductor say so. A wrong "yes" would put a capacitor on a switch node.
- /3 esd_place POOR. Top side has no room (true); the bottom under J1 is empty and would take the part with one new via, so "either side" is wrong.

## tesla-smps (2 layers, discrete HV flyback, 1,160 V bus)

Step 1 problems
1. Primary switching loop: bulk capacitors 59 mm from the transformer pin, only C18 2n2 nearby (loop about 67 mm). Worth fixing. Not covered.
2. Primary-secondary copper spacing is 5.22 mm at the optocoupler pads (slots appear to be drawn under them). Worth checking for an 820 V AC input. Not covered; not checked against a standard.

Findings
- /1 hot_loop FALSE. D12 is a gate-node clamp behind R10 4k7 and C5 1 nF, not a winding rectifier. Hidden fix: no effect.
- /2 hot_loop question TRUE-MINOR. Path and 59.8 mm reproduce exactly, but it is the damped auxiliary supply; the secondary power loop (about 54 mm) and the primary loop matter more.

## thunderscope-rev5-3 (6 layers, no entries)

Step 1: none found. Five switchers with input capacitors at 1.0-1.3 mm and inductors at 2.5-3.9 mm; every signal layer is 0.10-0.11 mm from a ground plane; the only off-plane runs are the intended front-end cut-outs. The tool's silence here is right as far as I looked.

## Recurring faults in the findings
- Part roles read from names or net shapes go wrong: a capacitor whose value is a part number is ignored (data-east /1); a gate clamp diode is taken for a winding rectifier (tesla /1); a switch node is asked about as a supply (orbweaver /2).
- The hot-loop check was wrong on two of its three entries and minor on the third, and it missed the real loops (LM5085 buck, tesla primary and secondary).
- return_gap counts millimetres without weighing edge rate or what the "gap" is (a neighbouring track's clearance, via stubs). All three are true and of little use.
- Straight-line distances understate badly on 2-layer boards: 20.5 mm was 83.5 mm by track, 34.9 mm was 219 mm.
- No check sees split grounds with no join, or sense lines that are not Kelvin-connected. Those were the worst problems on two boards.

## What was good
- edge_decap on missing capacitors was right three times out of five at act level and names the correct return net (PGND, not board ground).
- The tool marks its doubtful readings as unconfirmed and withholds the fix (tesla /1, orbweaver /2, atverter /1); that limited the harm of both false hot loops.
- Loop arithmetic is exact where the path is right (tesla /2).
- The USB finding is correct and its fix text is sound.
- Nothing reported on the well-made 6-layer board.

## Not checked
- Project pages (source_url) were not opened; no schematics read.
- Thunderscope: differential-pair impedance, length matching, DDR/PCIe routing, decoupling counts at the FPGA, thermal and manufacturing rules.
- Creepage against any safety standard; component ratings; anything needing simulation.
- Atverter: which reading of its inconsistent netlist the designer intended.
