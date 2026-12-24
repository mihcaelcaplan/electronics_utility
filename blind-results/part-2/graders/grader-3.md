# grader-3: four boards, 15 entries

Note on order: the pack shows each board's entries together with the board, so I had seen the titles before measuring. The step 1 problems below were still derived from geometry only (parser plus rendered copper), and each is stated with its own numbers.

Totals: TRUE-ACT 6, TRUE-MINOR 7, FALSE 1, USABLE 1 (the ESD place). No harmful fix. No entry carried a hidden fix.

## powercore-v3-boost-module (4 layers, LM5156 boost to about 270 V)

Step 1
- Output switching loop C15 - D1 - U3 - R9 is spread over about 13 x 12 mm, 47 mm round; the return runs in the solid In1 plane 0.1 mm below. Modest: about 1 A peak. Covered by item 2.
- Switch-node copper 0.1 mm above ground planes: the B.Cu switch pour is 68.5 mm2 (about 27 pF alone) on a node that swings to about 270 V at about 450 kHz, and the pour is electrically redundant. An efficiency and common-mode point, estimated, not covered.
- HV spacing checked: COUT and switch node keep 1.0 mm or more to everything on F.Cu and B.Cu. Nothing to report.

Entries
- 1 edge_decap (BIAS, 6.6 mm): TRUE-MINOR. BIAS feeds the internal regulator; the fast current comes from the VCC capacitor, which is 2.2 mm from its pin. Reason given is wrong for this pin.
- 2 hot_loop (question): TRUE-MINOR. Path and all numbers right; low value over a plane at 0.1 mm.

## rtb-c02-railcom-logger (4 layers, three isolated domains)

Step 1
- Both isolation barriers are reduced to 0.15-0.2 mm. At U8 the GNDD/5V fills lie under the whole isolated IO side (J4 pins and IO vias 0.20 mm from the planes on In1, In2, B.Cu). Covered by item 2.
- At the USB barrier (U7, U2) the track-side LED nets are routed into the USB-side LED row: 0.15 mm on B.Cu at (63.09,34.89), 0.20 mm on F.Cu at (64.91,34.82), 0.20 mm on In1/In2 at (54.41,31.7). Not covered, and this is the barrier towards the PC.

Entries
- 1 edge_decap (NME0505 input, 9.4 mm): TRUE-MINOR. Plane fed; the fix names the right return (GNDS, own side of the gap).
- 2 isolation (U8, 0.20 mm): TRUE-ACT. Every number confirmed; asking instead of fixing is right.

## uzab (6 layers, Zynq 7Z020, DDR3, GbE, USB)

Step 1: no significant EMC fault found. Stackup is sound (F over In1 GND, In4 over the B.Cu GND pour, In2 over the In3 power layer); every active Zynq supply ball has a capacitor within 0-3.6 mm on the back; only slow nets cross In3 splits on In2; each buck has 4.7 uF 1.9 mm from VIN. Two smaller points, neither covered:
- SHIELD (USB-A, USB-C, RJ45 shells, H1, H2) has no part or via to GND anywhere.
- The DDR buck U4 is fed by about 150 mm of 1 mm In3 track along the board edge with one 4.7 uF.

Entries
- 1 edge_decap (RSVDVCC1, 9.8 mm): FALSE. Reserved tie-high pin, no switching current; the rule failed on the pin's role.
- 2 connector (USB-A D+): TRUE-MINOR. True, but the USB3320 has IEC-rated ESD built in.
- 3 esd_place (J5): USABLE. Square free, pair needs a 0.6 mm shift, ground 0.1 mm below and a GND via 0.65 mm away; tight against the connector body (0.2 mm from the square).
- 4 edge_decap (SGM706 supervisor, 11.9 mm): TRUE-MINOR. Reason given is wrong (microamp part); the capacitor is for glitch immunity.
- 5 return_gap (MDI0_N, 3V3 to GND): TRUE-MINOR. Geometry right; half of a short differential pair behind a magjack.
- 6 connector (USB-C UD+ to CH340N): TRUE-ACT, moderate confidence. No protection on a user port into a part without system-level ESD.

## rt-stack-ecu (6 layers, 150 x 150 mm engine ECU)

Step 1
- Twelve IFX007 half bridges with no DC-link capacitor in their block; nearest +BATT capacitor 1 uF at about 35 mm, bulk electrolytics far away and behind 5.1 ohm. Must fix. Covered by items 1 and 5 (two of the twelve).
- Two-phase injector boost with no ceramic at the diodes: 0.22 uF on a 0.3 mm track, electrolytics 29-38 mm of track away, loops 54-75 mm. Must fix. Covered by items 2 and 4.
- Ground stitching: 55 GND vias and 26 through GND pads on 225 cm2; power devices on B.Cu are 11-31 mm from the nearest tie to the In1 plane, and B.Cu sits 0.1 mm from the +BATT plane. Not covered.

Entries
- 1, 5 edge_decap (IFX007 VS): TRUE-ACT. Fix helps but 100 nF understates what a half bridge needs.
- 2, 4 hot_loop (boost phases): TRUE-ACT. Fix right, with a sensible voltage caveat. Reality is worse than stated (the 0.22 uF sits on a thin track).
- 3 edge_decap (ADCMP354, 28.8 mm): TRUE-MINOR, borderline. Reason given is wrong for a microamp comparator.

## Recurring faults
- edge_decap uses one sentence for every pin ("fast changes in the chip's supply current"). It was wrong for 4 of 7: a regulator input (LM5156 BIAS), a reserved strap pin (Zynq RSVDVCC), a reset supervisor and a micropower comparator. The check does not look at what the pin or part does, so a strap pin gets the same text as a half bridge.
- The same check gives the same fix ("100 nF within a few mm") to a 40 V half bridge, where it is too little, and to a strap pin, where it is nothing.
- Straight-line distance hides how the capacitor is actually connected. On RT-STACK the 0.22 uF "12 mm away" hangs on a 0.3 mm track; on Powercore the BIAS path is 12.5 mm of 0.2 mm track, not 6.6 mm.
- One instance reported where the fault is systematic: two of twelve half bridges, one of two isolation barriers (and the less important one), one of nine comparators.
- return_gap treats one half of a differential pair as a single-ended net.
- Connector findings cannot see that a PHY has system-level ESD built in.

## What was good
- The four RT-STACK power findings are the most important problems on that board, with correct paths and distances.
- The isolation entry measured every layer correctly, asked a question, and refused to add copper across the gap.
- The NME0505 fix names the isolated-side return, not board ground.
- Hot-loop paths were right on both boards, including the sense resistor in the Powercore loop; the boost fix warns about voltage rating.
- The ESD place is honest about what it did not check (re-laying the pair) and its ground via is clean.
- All measured numbers I recomputed agreed within about 10 percent (edge versus centre).
