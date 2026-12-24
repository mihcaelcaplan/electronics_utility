# grader1: review of layout findings (5 boards, 19 entries)

Caveat on order: the pack is one file, so I saw the entry titles while opening it, before looking at any board. The step 1 notes below were then made from geometry (my own scripts on the parser, drawings of every copper layer, raw-file checks), but they are not blind to the titles.

## thinkbook-hub (4 layers: F = +3V3 pour, In1 = GND, In2 = GND, B = VBUS pour)
Step 1
1. No ESD part on any of the five USB connectors of a clip-on hub; the only diode is D1 on upstream VBUS. Covered by /2 and /5.
2. Audio rail +3V3A has a single 1u cap (C55 at 111.75,118) for the LDO1 output and five PCM2704 supply pins, 7.3-12.8 mm away. Covered by /3 (which names only the VDD pin and asks for 100n; the need is 1u per pin and an LDO output cap).
3. RTL8153B 1.0 V rail: two caps for seven pins, fed by 20.8 mm of 0.4 mm B.Cu trace. Covered by /7.
Good on this board: both inner layers are unbroken ground; AP63203 input cap C44 sits on VIN/GND.

Entries: /1 POOR (no place given), /2 TRUE-ACT, /3 TRUE-ACT, /4 POOR (place is under the USB2 connector body), /5 TRUE-ACT (explanation wrong), /6 TRUE-MINOR, /7 TRUE-ACT.

## ikoka-pro (2 layers, B = ground)
Step 1
1. Both XC6206 LDOs (U6 -> GPS, U7 -> J9) have no output capacitor and no input capacitor within 46 mm. /3 covers the U6 output side by another route; U7 and the input side are not covered.
2. USB-C data lines unprotected. Covered by /2.
Good: RF feed U4.21 - FL1 - J3 is short with a via fence over solid B.Cu ground; boost output caps sit at the PA supply pins.

Entries: /1 FALSE (module treated as a bare chip), /2 TRUE-ACT (explanation wrong), /3 TRUE-ACT, /4 USABLE, /5 TRUE-MINOR (fix not practical).

## piccante-obd-dongle (4 layers, In1 = GND, In2 = +3.3V, 1.24 mm apart)
Step 1
1. No decoupling at any of the three CAN transceivers; the board's only +3.3V cap is 19.5-26.7 mm away. Covered by /1, /2, /3 (one root cause reported three times).
2. In1 and In2 are cut into three islands by the antipads of the Pico through-hole rows (In1: 1040/632/370 mm2), joined only through the thermal spokes of the ground pins; the CAN pairs cross the right-hand slit. Not covered.
3. Catch diode 9 mm from PH, anode 16.7 mm from the input cap ground, which is on thermal relief with no via within 6.5 mm. Covered by /4.
4. No transient protection on 12 V input or CAN lines (netlist-level). Not covered.

Entries: /1 /2 /3 TRUE-ACT, /4 TRUE-ACT (path right).

## rescue-robot-base (2 layers)
Step 1
1. B.Cu ground is in two pieces (1339 and 586 mm2), cut by 108.5 mm of +5V and 39 mm of +BATT track; the DRV8833 ground reaches the battery only through F.Cu and vias. Not covered.
2. DRV8833 VM is fed through 3.9 mm of 0.3 mm track after the bulk cap. Not covered.
3. Buck loop 33.5 mm / 53 mm2 with ground under 43%. Covered by /2.

Entries: /1 FALSE (Pico module treated as a chip), /2 TRUE-MINOR (path right, loop near what the parts allow).

## nimrs-21pin-decoder (4 layers, In1 = solid GND, In2 = routing layer with ground fill in 11 pieces)
Step 1
1. Unfiltered class-D speaker outputs run 8.5 mm at 0.30 mm from the board edge on B.Cu, no ferrite. Not covered.
Otherwise none found: every supply pin of U1, U2, U4, U60, U70 has a cap within 0.03-1.8 mm; In1 is one piece.

Entry: /1 TRUE-MINOR (LRCLK is a word clock; the layer taken as reference is not the plane; fix cannot be applied).

## Recurring faults in the findings
- Modules read as chips: a decoupling finding on a Pico W (rescue/1) and on an nRF52840 module (ikoka/1). Both false.
- The decoupling check reports a distance and always prescribes 100n. Where it was right for a bigger reason (LDO with no output cap on ikoka/3, one cap for a whole DAC rail on thinkbook/3, two caps for a 1.0 V rail on thinkbook/7) the text and the fix under-state the fault. One root cause gave three findings on piccante.
- Connector text for USB pairs on two of three findings argues emission ("carried straight onto the cable"); the reason is ESD. The fix text is right each time.
- Reference layer chosen by adjacency: on nimrs the adjacent layer is a routing layer and the real plane is one layer further.
- ESD place search ignores a connector body that has no courtyard (thinkbook/4).
- Return-gap fix on ikoka proposes moving a 2.5 mm power track to a layer where it cannot run.

## What was good
- All measured numbers I rechecked agree with mine within pad-edge versus pad-centre (12.8, 8.3, 8.2, 33.5, 38.6, 6.88 against 7.0, 39% against 43%).
- Both hot-loop paths are the true switching loops; asking instead of asserting was the right form.
- The ikoka ESD place is a good one: on the lines, right side, ground under it.
- Assumptions are stated in every finding.
