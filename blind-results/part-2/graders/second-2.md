# second-2: grading notes

Boards: imu-array-processing, rt-stack-ecu, pdb-48v-5rail. 10 entries, all of kind "finding".
Verdicts: 8 TRUE-ACT, 1 TRUE-MINOR, 1 FALSE, 0 UNSURE.

## imu-array-processing (4 layers, built)

Step 1 (from geometry): no must-fix problem found. In1 is a solid GND plane (2070 of about 2190 mm2), B.Cu nearly so, dense stitching. Both power modules have their input capacitors 1.3-1.9 mm from VIN (C35 at U8, C25 at U6). The 12 MHz oscillator output is 1.7 mm long. One minor point: connector J2 (USB D+/D- and +5V) has no ESD clamp anywhere on the board.

Covered? Nothing to cover; the J2 point is not in any entry.

Item 1 (edge_decap, IC2.VCC "no decoupling cap at all"): FALSE. C33 is a 3-terminal feedthrough capacitor whose output pad sits 1.24 mm from the VCC pin, with two GND pads. The rule does not recognise a 3-pad filter capacitor in series with the rail. This was the board's only entry.

## rt-stack-ecu (6 layers, build unknown)

Step 1:
1. Two-phase boost to VBUS (L1/Q31/D50, L2/Q32/D49): the diode cathode tab reaches the output capacitors only through about 30 mm of 4 mm track on In4, the capacitors are THT electrolytics, and the only ceramic (0.22 uF) hangs on a 0.3 mm track. Loop over 50 mm.
2. Twelve IFX007 half bridges with no VS-GND capacitor; nearest +BATT capacitor about 36 mm away and belonging to another chip; the five 330 uF +BATT bulk capacitors each return to GND through 5.1 ohm.

Covered? Problem 1 fully, by items 2 and 4, with the right fix. Problem 2 only for IC7 and IC8 (items 1 and 5); the other ten bridges and the series resistors on the bulk capacitors are in no entry of this pack.

- Items 1, 5 (edge_decap, IC7/IC8 VS): TRUE-ACT, fix helps. Fix is undersized: a half bridge also needs bulk, not only 100 nF. Text names U43 as the owner of C105; it is U42.
- Items 2, 4 (hot_loop, Q32/Q31): TRUE-ACT, fix helps, explanation right. Best entries in the pack.
- Item 3 (edge_decap, U49.VCC): TRUE-MINOR. True distance, but a micropower comparator with plane vias 0.6-1.0 mm from its pins has no fast supply current; the template explanation is wrong for this part.

## pdb-48v-5rail (2 layers, build unknown)

Step 1:
1. Four diode-rectified 48 V bucks (U1, U2, U4, U5) have a hot loop of about 40 mm: catch diode GND pad 17.6 mm from the input capacitor GND pad, +48V stub between them on F.Cu, one 0.4 mm via at each end into the B.Cu plane.
2. Minor: C101's GND pad sits on a 23 mm2 isolated F.Cu island with one via (checked at buck 1).

Covered? Problem 1 by items 1-4. Problem 2 not covered.

- Items 1-4 (hot_loop questions): TRUE-ACT, path right (TPS54360/TPS54560 have no internal low-side switch). Shown fix asks only for confirmation: no effect by itself. Hidden fix on items 2-4 is the same sentence: no effect.

## Recurring faults in the findings

- edge_decap looks only for 2-pad capacitors between rail and ground: a feedthrough capacitor produced a flat false "no capacitor" claim.
- edge_decap uses one explanation ("fast changes in supply current") for every chip, including a microamp comparator.
- edge_decap flagged 2 of 12 identical half bridges; the fix value (100 nF) ignores what the part is.
- hot_loop area on pdb (58.6-59.0 mm2) is the convex hull of the pad centres; the polygon along the stated path is 32 mm2. Length (39.7 mm) is correct.
- Small number slips: "0.7 mm from U5.2" is 1.45 mm edge to edge; cap distances differ from centre-to-centre by about 3 mm.
- Four identical loops shown as four entries, one of them titled "longest".
- On pdb the hidden fix repeats the shown text, so nothing is actually held back.

## What was good

- The boost findings on rt-stack-ecu identify the right diode, switch and capacitor, state the loop honestly as straight-line, and propose the fix a reviewer would propose, with a voltage-rating caveat.
- pdb paths were read correctly from nets without pin names, and the uncertainty is stated.
- "Leave the capacitors that serve other chips where they are" is sound advice.
