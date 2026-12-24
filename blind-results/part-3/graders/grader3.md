# grader3: review of 5 boards, 14 entries

Procedure note: I printed the whole pack once before looking at any board, so the findings were seen before step 1. The step 1 problems below were nevertheless derived from geometry (parser, raw file, rendered copper), not from the findings. Per-item numbers are in grader3.json, step 1 rows in grader3_missed.json.

Counts: TRUE-ACT 2, TRUE-MINOR 5, FALSE 6, UNSURE 0; esd_place USABLE 1; connector_via: none in the pack.

## bt-speaker-tpa3118 (single-sided carrier for modules)

What it is in copper: all 540 segments on F.Cu, 0 vias, B.Cu empty, one GND pour on F.Cu (6131 of 10335 mm2, one connected piece). U1 is an MP1584 *module*, U3 a CSR8635 *module*, the TPA3118 amplifiers are off-board (U2/U4 are wire pads).

Step 1
1. Module supply: CSR_VBAT is a 0.5 mm track 246 mm long round the board edge (about 0.24 ohm) to D1; C5/C6/C7 are all before D1, and the net after D1 (U3.27 VBAT) has no capacitor. Worth fixing. Not covered.
2. USB-C J2: no ESD part, four shield pads floating, no VBUS capacitor. Worth fixing. Covered by item 2 (ESD), partly by 3 (VBUS).

Grades: /1 FALSE (U1 is a module with its own capacitors; the hedged wording was appropriate, the content was not). /2 TRUE-ACT, borderline (fix right, explanation argues emission instead of ESD). /3 TRUE-MINOR (charger input of a module; mechanism wrong). /4 TRUE-MINOR (true, but USB full speed and a strap line; a B.Cu pour would help). /5 USABLE (three data tracks already pass through the square, GND pour on its north edge, same side as J2).

## arduino-mini-amp (2-layer, YDA138 class D, built)

Step 1
1. Class-D PVDD pins have only 4.7 uF aluminium electrolytics 3.9 mm away; the one 0.1 uF ceramic on +12VA (C35) is 5.7 mm from one pin and 19 mm from the farthest. Must fix. Covered by item 4.
2. Left audio input INL runs 42 mm on B.Cu round the chip, directly under the unfiltered switch-node tracks of both channels (overlap 1.14 + 0.91 mm2, about 0.05 pF each); the two minus outputs run 32 and 40 mm before their inductors against 12.6 mm for the plus outputs. Worth fixing. Not covered.

Grades: /1 TRUE-MINOR (NE5532, 5.6 mm vs 5 mm is noise). /2 TRUE-MINOR (LCD backlight anode through 330R; the question answers itself from the pin name). /3 TRUE-MINOR, borderline ACT (DVDD/REFA rail has only a 10 uF electrolytic 13.6 mm away; the GNDD return advice is right). /4 TRUE-ACT (real switching loop, right fix; should name all four PVDD pins, and "15 V or more" is thin for a 12 V rail).

## moco-rc1 (4-layer motor driver)

Step 1
1. The file is an unrouted placement: 0 segments, 0 zones, 6 loose VM vias, and the VM bypass and bulk capacitors C19-C22, C25 are parked outside the r=17.5 mm circular outline. There is no layout to review. Must fix (finish it). Not covered: no finding says so.

Grades: /1 FALSE (12 mm is to a parked capacitor; "supply copper across the board" does not exist; the caps it asks to add already exist unplaced; a lenient reading is TRUE-MINOR because the placement guidance is sound). /2 FALSE (nothing is routed, and the statement that no plated pad carries GND is wrong: J4.2 and J6 are plated GND pads). /3 FALSE (right chain of parts, but the 34 mm path runs to a capacitor 2.7 mm outside the board).

## sbc-allwinner-v3s (4-layer SoC module)

Step 1
1. Unfinished layout: 116 of 193 nets have no track, all 286 mm of track is on F.Cu, 52 of 171 footprints sit outside the outline, including every decoupling capacitor of the Wi-Fi module. Must fix. Not covered.
2. Edge.Cuts is not closed: the right edge line starts at y=122.9358, the corner arc at 122.999994 (0.064 mm gap); the parser returns no outline. Worth fixing. Not covered.
Placed parts look competent: buck input caps 1.1 mm (U900/C901) and 1.5 mm (U910/C910) from VIN, solid GND on In1.

Grades: /1 FALSE (C903 is 6.5 mm below the board edge, parked). /2 FALSE (U103 and C106 are both parked, 22 and 13 mm outside the board).

## libredab-lv-bridge (4-layer LV full bridge, not built) - no entries

Step 1
1. Must fix. One ceramic DC-link capacitor (C13, 4.7 uF 1206) serves both legs of a bridge built for tens of amps (0.5 mohm shunt, 100 V TOLL FETs). V_LV+, both switch nodes and GND are the same shapes on all four layers, so V_LV+ overlaps GND on another layer by 0.0 mm2 and the commutation loop is flat and lateral: 78 mm round / 172 mm2 for leg 1, 88.5 mm / 320 mm2 for leg 2, measured through pad centres. The 47 uF electrolytic C4 is on the far side of the shunt. Expect overshoot of the order of the FET rating and a capacitor far below the ripple current.
2. Worth fixing. FETs of each leg are 28 mm apart with a 10 x 26 mm switch-node slab on all four layers (about 4 x 230 mm2 of dv/dt copper per leg).
Neither is covered: the tool reported nothing on the one board in the pack with a serious, demonstrable hot-loop fault.

## Recurring faults in the findings

- No check that the board is a finished layout. Five of six FALSE grades come from two boards that are unrouted or half placed, where distances were measured to parts parked outside Edge.Cuts. A single "board not routed / N parts outside the outline" message should replace all of them.
- Modules treated as bare chips (MP1584 module, CSR8635 module): hot-loop and decoupling rules do not apply at their pins.
- Decoupling distance rule applied without regard to what the part is (NE5532, I2C expander, LCD backlight pin, charger input). The stock sentence "fast changes in the chip's supply current" is then simply wrong.
- "99.0 mm" printed as a measurement where it is a not-found sentinel (four entries).
- The hot-loop check found the mild case (arduino-mini-amp) and stayed silent on the severe one (libredab): it seems not to recognise a bridge of discrete FETs whose supply is a pour and whose only capacitor is "near enough".
- Wording slips: arduino-mini-amp/4 lists capacitors as within 10 mm that are 20-25 mm away; moco-rc1/3 threads the loop through a gate-return pin.

## What was good

- arduino-mini-amp/4: correct loop, correct distinction between electrolytic and ceramic, correct fix.
- arduino-mini-amp/3: the instruction to return the capacitor to GNDD, not GNDA.
- bt-speaker/2 and /5: right part class, explicit "no ferrite, no capacitor" on a USB pair, and an honest list of what the placement check did not verify.
- Hedging is present where the tool is unsure (bt/1, amp/2, moco/3), and bt/4 is reported once per board rather than per net.

## Not checked

No schematics, datasheets or project pages were opened; part behaviour (YDA138, CSR8635, MP1584 module, FET ratings) is from general knowledge. Inductance and overshoot figures are order-of-magnitude estimates, not simulations. No DRC was run. Only the layers needed for each verdict were rendered.
