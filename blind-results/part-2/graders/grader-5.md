# grader-5

15 entries on 5 boards: 1 TRUE-ACT, 6 TRUE-MINOR, 7 FALSE, 1 esd_place USABLE-WITH-REWORK.

## llc-1200w-v4 (4 layers, built)

Step 1, before the findings:
1. 400 V gaps of 0.50 mm at the high-side driver: To_Jum_H to the GND_ISO planes at (148.4,136.4) on In1/In2/B.Cu, and G_P_H to HVP1 at (131.7,148.2) on F.Cu/In1 and (131.7,149.4) on B.Cu. Must-fix.
2. Transformer T3: secondary copper on F.Cu over the primary spiral on In1.Cu, about 2540 mm2 of overlap through one 0.1 mm prepreg (stackup as in the file). The windings are netless footprint graphics, so I assigned nets by touch; this needs confirming. Elsewhere primary to secondary is 3.87-4.0 mm in plane.
3. Half-bridge loop Q1 - R40 - Q2 - C67 about 138 mm centre to centre.

Covered? No. Item 2 (isolation at IC11) looks at the right chip but partitions the circuit wrongly and reports a winding's two ends as a 0.00 mm gap; it misses the real 0.50 mm gaps 10 mm away. Item 5 calls the LM2575 loop the longest readable loop and never reads the half bridge.

Grades: 1 FALSE (VIOUT is an output; fix harmful), 2 FALSE, 3 TRUE-MINOR, 4 TRUE-MINOR (hidden fix helps), 5 TRUE-MINOR.

## spirit-cm5-carrier (6 layers, in development)

Step 1:
1. Unfinished layout: 78 of 138 footprints parked outside the outline, 30 of 107 nets routed. Both planes are AGND; GND (140 pads) has no plane.
2. BQ25792 power path (SW1, SW2, PMID, GND pin) routed at 0.15 mm with single vias; PMID 0.1 uF is 6.7 mm from the pin.

Covered? Problem 1 partly, by item 5 (no plane next to F.Cu), which is the one finding worth acting on. Problem 2 not at all. Items 1, 3 and 4 measure distances between parked parts; item 2 names VBUS where the switching pin is PMID.

Grades: 1 TRUE-MINOR, 2 FALSE, 3 FALSE, 4 FALSE, 5 TRUE-ACT.

## powerline-usb-c (2 layers)

Step 1: J1 shell pads S1-S4 are unconnected, so the USB-C shell floats. Otherwise sound: GND pour both sides, module capacitors 2-3 mm from pins.

Covered? No. Both findings are about DP/DM, which carry only charger-detection levels to the CH224K.

Grades: 1 TRUE-MINOR (fix no effect), 2 TRUE-MINOR, 3 esd_place USABLE-WITH-REWORK (place is fine; drop the new ground via, 0.17 mm from R2's VBUS pad and 1.4 mm from an existing GND pin).

## qzsi-leg-board (2 layers)

Step 1:
1. No DC-link or snubber capacitor on the board, and DC+/DC- pours sit side by side (overlap 0.0 mm2), so the SiC commutation loop closes off-board. Must-fix for a 1200 V SiC leg, unless the mating board is meant to supply it.
2. DC- pour 0.76 mm from the module's plated mounting pads and from the NTC nets.

Covered? No. The one finding touches DC+/DC- but says the board has no pour (it is nearly all pour) and asks for a ground pour on a board with no ground net.

Grades: 1 FALSE (fix harmful).

## imu-array-processing (4 layers, built)

Step 1: none found. Solid In1 GND (2070 of 2147 mm2), 815 GND vias, input capacitors 1.3-1.6 mm from both power modules.

Grades: 1 FALSE (C33 is a feedthrough capacitor 1.24 mm from IC2.VCC).

## Recurring faults

- Pin and part roles misread: an analog output taken for a supply pin (LLC 1), VBUS taken for the switching input (spirit 2), a 3-terminal feedthrough capacitor not counted (imu 1), DC+/DC- not seen as power nets (qzsi 1).
- No check that a part is inside the board outline: three spirit findings are distances between parked parts.
- Isolation partition follows conduction through FETs, so the floating high-side rail lands on the ground side; netless winding copper is read as a 0.00 mm gap.
- Slow nets treated as fast: CH224K DP/DM, LM2575 loops.
- "Add a capacitor" where the design's own capacitor only needs placing (spirit 3, 4).
- The big items were missed on every board that had one: 0.5 mm at 400 V, 0.15 mm power tracks, floating shell, no DC-link.

## What was good

- Stated distances and loop lengths were accurate wherever I re-measured (68.5 mm loop, 9.6/10.9 mm cap distances, 23 of 26 mm uncovered, 7.4 vs my 8.4 mm).
- Returns are named correctly on the isolated board (GND_ISO, "its own side of the gap").
- Uncertain loops are posed as questions with the fix held back, which kept two weak findings from doing harm.
- The esd_place notes say honestly that the tracks must move and that only fit was checked.
- Spirit item 5 is right and important.

## Not checked

Schematics; the LLC .kicad_dru and all .kicad_pro files; component data sheets (pin roles from memory); current capacity and thermals; T1/L2 winding insulation; the actual fabricated stackup of the LLC board; the spirit board's routed USB3 pairs.
