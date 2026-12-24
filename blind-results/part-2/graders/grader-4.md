# grader-4: five boards, 15 entries

Counts: 13 findings (TRUE-ACT 5, TRUE-MINOR 5, FALSE 3), one ESD place (USABLE), one connector via (POINTLESS).
Details with coordinates are in grader-4.json; step 1 problems are in grader-4_missed.json.

## smart-motor-driver (2 layers, built: likely)
Step 1, before reading the findings:
1. The whole power path is 0.2 mm track. All 1907 tracks are 0.2 mm wide and there is no pour: XT60 input net 60.9 mm of 0.2 mm on B.Cu, +BATT 145 mm, the motor nets and 579 mm of ground the same. Must-fix. **Not covered** (item 1 reports the missing pour as a return-path matter, not that the copper cannot carry motor current).
2. Supply capacitors are missing or do nothing: one +BATT-GND capacitor on the board (C1, 36.9 mm from the buck), none at the H-bridges or at the MC33883 VCC pins, C3/C4/C5 have both pads on +5V, bootstrap cap C2 is 30 mm from U1 so SW is 38 mm long. Must-fix. **Partly covered** by item 3 (buck input) and item 1 (SW length); the shorted capacitors and the missing driver/bridge capacitors are not reported.

Grades: 1 TRUE-ACT, 2 FALSE, 3 TRUE-ACT, 4 FALSE, 5 TRUE-MINOR.

## pen-oscilloscope (4 layers, built: unknown)
Step 1: none found. Buck input capacitor is directly under VIN, SW track 1.8 mm, USB pair stays on F.Cu with the USBLC6 4 mm from the wire pads, the 400 V tip track keeps 0.50 mm to ground on In1.

Grade: 1 FALSE, fix harmful (a relay contact on the 10 MOhm probe input was taken for a supply pin).

## tinkerforge-evse-v3 (4 layers, built: yes)
Step 1: none found. Mains nets keep at least 4.66 mm to GND/3V3 copper on inner layers and 2.6 mm (N' to PE) on outer layers.

Grade: 1 TRUE-MINOR (slow SPI clock over 1-2 mm slits; ground plane continuous beneath).

## pico2-ice (4 layers, built: yes)
Step 1:
1. In2 is a split power plane and a routing layer at once (899 mm of signal track, 42 nets) and is the reference for B.Cu at 0.1 mm; the ground plane is 1.27 mm away. 694 of 1136 mm of B.Cu track has no In2 fill beneath. Worth-fixing. **Covered in instances** by items 5 and 6, not named as the one cause.
2. USB-C without ESD part. Worth-fixing. **Covered** by item 4, with a usable place in item 3.

Grades: 1 POINTLESS, 2 TRUE-MINOR, 3 USABLE, 4 TRUE-ACT, 5 TRUE-ACT (borderline), 6 TRUE-MINOR.

## kururugi-esc (6 layers, built: likely)
Step 1:
1. No VBAT decoupling at the three half bridges. C1-C5 (5 x 2.2 uF) sit at x=84, 19-21 mm from the high-side drains, with no via at their VBAT pads; they are fed by two 1.0 mm tracks up to 13.2 mm long from the J1 via field. The nearest capacitors, C10/C11, are the buck's 0402 parts behind one 0.2 mm via. Must-fix. **Covered indirectly**: item 1 asks about the loop and so leads there, but names C10 as the loop capacitor; item 2 sees the single via but proposes a second via instead of capacitors at the bridge.

Grades: 1 TRUE-ACT (low confidence), 2 TRUE-MINOR.

## Recurring faults in the findings
- edge_decap takes signal pins for supply pins from their names: IN_HS1 on nets ending in "_5V" (twice) and a relay contact INOUT2 on a net with "40V". All three of its "no decoupling cap at all" entries are false, and the advice (100 nF to ground on a PWM line or on a scope input) would do harm. The fourth edge_decap entry is on an LM358, where the stated mechanism does not apply.
- via_current reports true geometry where the current is small (RP2350 core regulator) or where the capacitor is not the stage's capacitor (ESC). The ESC text also advises bringing two parts onto one layer that are already on the same layer, and the pico text contradicts itself on barrel against track area.
- return_gap numbers agree with mine within about 1 mm, but it treats a slow clock like a fast one and proposes a stitching capacitor for a stub to an unpopulated header.
- Hot-loop capacitor choice is by distance only; on the ESC that picks the buck's input capacitor for the bridge.

## What was good
- The "no pour on this board" entry is reported once for the board instead of per net, and its lengths are exact.
- The buck hot-loop entry on the motor driver is correct in every number, explains why nearer capacitors do not count, and warns about voltage rating.
- The USB ESD place on pico2-ice is in line after the point where both connector orientations join, with matching pad pitch, and its notes are honest about what was not checked.
- Path lengths and coordinates were reproducible throughout.
