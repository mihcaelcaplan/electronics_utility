# grader6: layout findings review

12 entries on 4 boards, all of kind "finding". Verdicts: TRUE-ACT 2, TRUE-MINOR 4, FALSE 6, UNSURE 0.
Per check: edge_decap 2 ACT + 2 MINOR; return_gap 1 MINOR + 6 FALSE; hot_loop 1 MINOR.
Fix verdicts: helps 3, no effect 9, harmful 0. Explanations: right 4, wrong 8.
Details with coordinates are in grader6.json; step 1 problems in grader6_missed.json.

## hardware3driver (3x TMC2209, XL1509 buck, ESP32; 4 layers, built)

Stackup F / 0.1 / In1 (GND + 36V + 556 mm of tracks) / 1.24 / In2 (GND + 554 mm of tracks) / 0.1 / B (GND).

Step 1 problems
1. Must-fix: the exposed pads of all three TMC2209 (X1, Y1, Z1; pad 29) have no net. They are isolated islands on all four layers (GND fill stays 0.15-0.27 mm away, zero overlap, no track or via). No ground and no heat path from the die pad. Checked in the raw file: pad "29" has no (net ...) entry.
2. Worth-fixing: XL1509 buck has no input capacitor at VIN (nearest, C15, 7.8 mm and only through the In1 fill) and the catch diode D2 sits 7.5 mm from the switch pin, beyond the inductor; loop about 40 mm round at 36 V.

Covered? Neither. The pack has no hot-loop entry for U5 and nothing about the die pads.

Findings
- /1 U1.VDD 35 mm from a capacitor: TRUE-ACT. The ESP32 module has no external capacitor and is fed by about 85-90 mm of 0.4-0.5 mm In1 track.
- /4 U3 11.4 mm: TRUE-ACT (borderline). LIS2HH12 has no capacitor and hangs downstream of the ESP32 feed.
- /3 slot under motor outputs: TRUE-MINOR. Geometry is true, aggressors are real, but the slot is about 0.9 mm wide, crossings sit at the connector pads, and I found crossings only for OA2 and OB1, not BRA or OA1. Proposed reroute buys nothing.
- /2 and /5 (IO19 DiagY, IO13 EnnY): FALSE. Both are called "clock" because they touch "crystal/oscillator Y1". Y1 is a TMC2209. They are a status flag and an enable.

## hexberry-v (Efinix T20 FPGA board; 4 layers)

Stackup F / 0.21 / In1 / 1.065 / In2 / 0.21 / B. In2 is a solid GND plane with no tracks. In1 is a routing layer (1031 mm) with a VCC island and GND fill on half its area.

Step 1 problems
1. Worth-fixing: layer assignment. The plane sits 1.07-1.28 mm from the F.Cu and In1 signals, which are broadside-coupled to each other at 0.21 mm.
2. Worth-fixing: 50 MHz oscillator output, 14 mm on F.Cu, series resistor at the far end, crossing five In1 nets that leave on headers.

Covered? Problem 1 only as a symptom and with the wrong mechanism (all four entries). Problem 2 not at all: the one certain clock on the board is not in my pack.

Findings: all four return_gap entries FALSE. In each, the "gap" is the absence of F.Cu pour above an In1 track, while In2 GND is continuous beneath (15.5 of 16.3 mm, 21.6 of 24.0, 11.2 of 11.9, 37.1 of 39.6; the remainder is at pins and vias). Where the nearer layer has no copper the far plane carries all the return, not 16 %. No void exists that could be filled; F.Cu is the component side. The stitching capacitor proposed in /2 would do nothing. Both hidden fixes (/3, /4): no effect.

## mystat (potentiostat; 4 layers, In1 and In2 solid GND)

Step 1 problem
1. Worth-fixing: BUF634A U11 has no bypass on V+ (13.7 mm to C34, which belongs to U16) and a shared one on V- (5.6 mm). Not covered by my pack.
The LTM8045 layout is good: C4 and C7 sit 3.6-3.9 mm from their ball banks with ground pads between.

Findings
- /1 U12.4 9.8 mm: TRUE-MINOR. Distance true (10.7 mm centre to centre), but an analog switch has no fast supply current; explanation wrong.
- /2 U2.G3 5.4 mm: TRUE-MINOR, fix no effect. The rule measured the farthest ball of the VIN bank; the nearest is 3.9 mm from the same capacitor.

## murphysdr (AD9364 + Artix-7 + FT601; 8 layers)

Stackup is sound: F / GND / signal / GND / power / signal / GND / B, 0.1 mm dielectrics. No signal track runs more than 0.7 mm without ground on its reference layer.

Step 1 problem
1. Worth-fixing (debatable): USB 3.0 shell joined to ground only by one 0402 bead in parallel with 100 nF, single point. Not covered.
Otherwise none found in the time spent; RF section and FPGA breakout were not examined in detail.

Finding
- /1 IC3/C80 hot loop question: TRUE-MINOR. Path right (I measure 22.0 mm), but it lies 0.109 mm over a ground plane on a 5 mm pour. IC2/C79 is the same length, so "longest" is a tie.

## Recurring faults in the findings

1. Reference-layer rule (6 of 7 return_gap entries). The nearer layer is taken as "the reference" even when it is a patchy pour on a routing layer, and its absence is reported as a gap with a detour. A continuous plane on the other side is discounted to a fixed share. This produced every hexberry entry.
2. Role inference from reference designators and pin names. "Y1" read as a crystal made two slow control lines into clocks; "CLK" in an FPGA pin-function name made header GPIOs into clocks.
3. Decap rule is per pin and straight-line. It measures to the farthest ball of a bank (mystat/2) and understates the real feed length (hardware3driver/1 and /4). It does not weigh what the part draws (mystat/1), and in my pack it missed the BUF634A.
4. Fix text "fill the void on the reference layer" is given where that layer is the component side.

## What was good

- Measured numbers were reproducible within about 10 % in every entry.
- Both decap entries on hardware3driver are real omissions; the note "C16 sits closer to U5: leave it there" is correct.
- The slot entry groups one cause instead of listing eight crossings.
- Hedging is honest: assumptions are listed, own thresholds are named as such, and uncertain roles are turned into a question before a fix is shown.
- The hot-loop path through the module pins is correct and the buck/boost caveat is stated.

## Not checked

- No schematics. Part behaviour (ESP32 bursts, TMC2209 die pad, BUF634A bypass, LTM8045 pinout) is from memory of the datasheets, not looked up.
- kicad-cli pictures were not used; I drew crops from the parser geometry. Raw file checked only for the TMC2209 pad nets and the mystat layer table.
- murphysdr RF, USB 3.0 pair routing and FPGA decoupling; hexberry ESD diodes and LDO section; thermal and manufacturability beyond the die pads.
- Project pages were not opened.
