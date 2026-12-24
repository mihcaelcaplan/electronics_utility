# grader7: review of 26 entries on 6 boards

Method: parser (`load_board`) for geometry, own scripts in this folder (`cov.py` plane coverage under a net, `decap.py`, `clr.py` copper clearance, `fp.py`, `dump.py`/`draw.py` layer pictures). Raw file checked where the verdict hinged on the parser (moco-rc1: segment/zone counts). No schematics, no project pages opened, no other tool module read. Honest note on step 1: I listed the pack's entry titles once, before looking at any board, to see its size; the step-1 notes below were then worked out from geometry before I read each board's explanations and fixes.

Totals: TRUE-ACT 5, TRUE-MINOR 14, FALSE 5; ESD places USABLE 1, USABLE-WITH-REWORK 1. Fix: helps 9, no effect 17, harmful 0. Explanation right 11, wrong 15.

## thinkbook-hub (4 layers: F sig/+3V3, In1 GND, In2 GND, B VBUS)
Step 1: (a) no ESD part on any user USB port, only D1 on VBUS in; (b) thin decoupling: RTL8153B 1.0 V core has two caps and 0.3 mm B.Cu tracks, PCM2704 has one 1 uF for five supply pins. Buck U5 is laid out well (C44 directly across VIN/GND, SW pour 29 mm2).
Covered: (a) by /2 and /5 (two ports of five), (b) by /7 and /3.
Grades: /2 TRUE-ACT, /5 TRUE-ACT (explanation is emission wording, the issue is ESD), /3 TRUE-ACT, /7 TRUE-ACT (says "plane", it is a 0.3 mm track), /6 TRUE-MINOR, /4 ESD place USABLE (pair runs through the middle of the square), /1 USABLE-WITH-REWORK (no coordinates given).

## pocketsdr-fe8ch-v4-1 (4 layers, all GND pours; supplies routed on In2, clocks on In1)
Step 1: (a) supply tree as tracks on In2 (trunk ~90 mm at x=143-147) under all eight B.Cu buses; (b) no ESD part at USB-C J11.
Covered: (a) by /1; (b) not covered.
Grades: all five TRUE-MINOR. /1 is the right observation with an inflated number (330 mm is summed track; the gap a signal crosses is 0.7-0.9 mm with GND vias 2 mm either side). /2, /4, /5 mostly count the net's own In1 run, or a sister clock under it, as a "gap". /4 is an SPI configuration clock.

## moco-rc1 (4-layer stack declared, nothing routed)
Step 1: the board is a placement draft: 0 tracks, 0 zones, five VM capacitors parked outside the outline.
Covered: no. All three findings treat it as a layout.
Grades: /1 FALSE, /3 FALSE (loops closed through off-board capacitors and copper that does not exist), /2 TRUE-MINOR (literally true, no value).

## tesla-smps (2 layers, mains, 1160 V bus)
Step 1: (a) clearances: HV+ to primary ground 3.23 mm, drain to ground 3.45 mm, primary to secondary 5.22 mm, for 100-820 V AC input; (b) primary loop ~72 mm via a 2.2 nF disc, ~180 mm via the bulk string.
Covered: neither.
Grades: /1 FALSE (D12 is a gate clamp diode, not a winding rectifier), /2 TRUE-MINOR (path right, but it is the bias winding behind 1 ohm; the output and primary loops were not picked).

## echook-bms-comms (4 layers: F GND pour, In1 +5V, In2 +3.3V, B GND pour)
Step 1: (a) no ground plane; In1 also carries 449 mm of signal that slots the +5V plane; (b) TVS parts on thin ground strips. Isolation moat measured 3.0-3.14 mm on all layers, fine for function.
Covered: (a) only as symptoms (/1, /2, /5); (b) by /3, /4.
Grades: /3 TRUE-ACT (one via at about (247.85,124.4) to the solid B.Cu ground; the tool's reason for not offering it is wrong), /4 TRUE-MINOR, /1 /2 /5 TRUE-MINOR (static control lines and a UART; roles "clock"/"fast" come from Teensy alternate-function labels).

## hexberry-v (4 layers: F sig, In1 sig + fragments, In2 GND, B GND/sig)
Step 1: In1 is a signal layer (1031 mm), its ground fill in 41 pieces; F.Cu/In1 signals return on In2 1.07-1.28 mm away.
Covered: only as per-net symptoms.
Grades: /1 /2 FALSE (In1 track judged against F.Cu pour; "reference change" to a regulator pour; clock role from a pin name), /3 /4 TRUE-MINOR.

## Recurring faults
1. return_gap treats a track on an inner layer as referenced to the outer-layer pour above it, and counts another signal track lying under or over the net as a "gap". 10 of 12 return_gap entries are dominated by this. The sentence "the return current must detour around each gap" is then wrong, and "fill the void" cannot be done.
2. Role inference from pin names: MCU alternate-function labels (LRCLK1, MOSI1), FPGA pin names (CLKP0, CLK12), "SCLK" for a configuration SPI. Slow or static nets get ranked as clocks. Where the tool asks first (echook /2 /5, hexberry /3 /4) the damage is contained; where it asserts (echook /1, hexberry /1 /2, pocketsdr /4) it is not.
3. hot_loop does not check that a board is routed or that a part is inside the outline (moco), and takes any diode on a transformer-connected net for a rectifier (tesla /1). It ranks by length, not by current (tesla /2).
4. Per-net findings where the cause is structural (inner layer used for routing, no ground plane, supplies routed on a ground layer). Only pocketsdr /1 names the cause.
5. No finding in the pack on high-voltage clearance, or on a missing ESD part at pocketsdr's USB-C.

## What was good
- Connector/ESD and decoupling findings on thinkbook-hub are correct, measured about right (my centre-to-centre distances are 0.6-1.2 mm larger) and worth acting on; the USB2 ESD place is a real, usable spot on the pair with ground beside it.
- io_ground distances agree with mine, and the tool rightly declines a via where no ground copper exists underneath (echook /4, moco /2).
- Asking before asserting, and holding severity, on uncertain roles and loops.
- No fix in this pack would make a board worse; the weak ones are simply ineffective.

## Not checked
Schematics; datasheet values (capacitor requirements quoted from memory); whether tesla's silk "insulator" marks are milled slots; current ratings, thermal, DRC; the other fix that "takes" the USB5 ESD place; signal frequencies were inferred from part types, not measured.
