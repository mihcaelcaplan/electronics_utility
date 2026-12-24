# grader-1: five boards, 16 entries

Verdicts: 12 findings (4 TRUE-ACT, 5 TRUE-MINOR, 3 FALSE) and 4 connector vias (2 WORTH-ADDING, 2 POINTLESS, 0 HARMFUL).
Per-entry numbers and coordinates are in `grader-1.json`; step 1 problems are in `grader-1_missed.json`.

Step 1 caveat: the pack was read before the boards were opened, so the step 1 notes were not written blind to the findings. They are what the geometry shows, but they are not independent of the entries.

## Per board

### spinali-mcxn-t1-hub (6 layers, built)
- Step 1: none found. In1.Cu and In4.Cu are unbroken ground planes (1521 mm2 each). LM5160 has C11 100 nF 1.2 mm from VIN/PGND. T1 clamp and choke sit at the connector.
- Item 1, via at D14: POINTLESS. Two ground vias already lie 1.6 and 1.9 mm from the pad, in pour 0.1 mm over the In1 plane. The proposed via fits and cuts nothing. The pad's thermal spokes matter more than a third via.
- Covered: nothing to cover.

### hvgene (2 layers, built)
- Step 1, must-fix: the push-pull stage (Q1/Q2 IRFI4321, transformer on J3) has no capacitor on Vdc. C1/C2 are snubber capacitors, not Vdc-to-GND. The switched primary current closes through the supply leads at J1 (127.6,107.9), about 40 mm of 1.6 mm B.Cu track away from the centre tap at J3 (102.5,86.2).
- Step 1, worth-fixing: Q1/Q2 source pins join the pour only through thermal spokes.
- Item 1, LM2574 input capacitor 11.7 mm away: TRUE-MINOR. The 69 mm loop reproduces and is a real buck loop. But it is a 52 kHz, 0.5 A regulator, C8 is 1.8 mm over the limit, and the loop lies over unbroken pour. The hidden fix (add a ceramic at VIN) helps.
- Covered: no. The tool reported the small regulator and missed the power stage, which is the dominant emitter on this board.

### rusty-probe (4 layers, sold)
- Step 1: none found. In1.Cu is an unbroken ground plane.
- Item 1, U7.VBUS "no decoupling": FALSE. U7 is a NUF2042 USB termination and ESD array. Its VBUS pin is a clamp node on raw connector VBUS ahead of the fuse, with no supply current.
- Item 2, Q1 "switch with no input capacitor": FALSE. Q1 is a complementary pair used as a DC load switch for the 5V_KEY output. There is no inductor, diode or PWM, so no switching loop. The hidden fix adds capacitors for nothing.
- Both carry "99.0 mm", which is a sentinel on a 40 x 14 mm board.

### rioctrl-controller (4 layers, built and tested)
- Step 1: nothing that must be fixed. In1.Cu is an unbroken ground plane 0.1 mm under F.Cu, and both TPS54335 bucks have their 100 nF 3.4 mm from the pins.
- Step 1, worth-fixing: the slot half of the board (x > 104) has no +3V3 capacitor at all. 18 SRV05-4 arrays and five slot connectors sit on the bare plane.
- Items 1, 2, 3, 6, SRV05-4 VP "decoupling cap 47 to 97 mm away": TRUE-MINOR, explanation wrong. The distances are right. The parts are TVS arrays, so there are no supply-current edges; a 100 nF at VP helps the clamp slightly. "C64/C65 sits closer to U7" is wrong: they are under-BGA capacitors of U9.
- Item 7, "+5V cuts a 56 mm slot and FLASH_CLK crosses it": FALSE.
  - The F.Cu part of FLASH_CLK does pass above the +5V track, but its return is on In1 (0.1 mm away, unbroken), not on B.Cu.
  - The 5.4 mm In2 piece (94.6,90.6 to 96.0) is at least 3.9 mm from the +5V track. B.Cu is open under it because CFG_0, CFG_1 and DONE run there in the BGA escape.
  - The fix would not make B.Cu whole under FLASH_CLK.
- Item 4, via at D24: WORTH-ADDING. The nearest via is 5.8 mm away, the place is clean, and the via sits under the diode body.
- Item 5, via at D26: POINTLESS. A via exists 2.9 mm away, and the new one would sit 0.28 mm from FB19.1 in a 0.78 mm gap between four pads.
- Item 8, via at D16: WORTH-ADDING. It clamps a line from terminal block J7, the nearest via is 3.4 mm away, and the place is clean.
- Covered: the missing slot-side capacitors are touched by items 1, 2, 3, 6, with the wrong reason and split four ways.

### pdb-48v-5rail (2 layers, build status unknown)
- Step 1, must-fix: the four non-synchronous bucks (U1, U2 TPS54560; U4, U5 TPS54360) have the catch-diode anode on the far side from the input capacitor. Anode to capacitor ground is 17.6 mm, and the loop is 39.7 mm on a 2-layer board with the plane 1.5 mm away.
- Step 1, worth-fixing: C101, C201 and C501 ground pads sit on 22 to 31 mm2 F.Cu islands, each tied to ground by one 0.4 mm-drill via.
- Items 1 to 4, hot loops of U5, U2, U1, U4: all TRUE-ACT. Path, length (39.7 mm) and outside-parts length (24.4 mm) reproduce. The 59 mm2 area does not reproduce from pad centres (36 to 39 mm2); it may include pad extents.
- No fix is shown or hidden for any of the four; the text only asks to confirm.
- Covered: the hot loop yes (items 1 to 4). The single-via capacitor islands no.

## Recurring faults in the findings
- **Part role misread (5 of 12 findings).** TVS and ESD arrays are treated as powered ICs (rusty-probe item 1; rioctrl items 1, 2, 3, 6), and a load switch is treated as a converter (rusty-probe item 2). The edge_decap check has no notion of a clamp rail.
- **One fault reported many times.** There are four SRV05 findings on rioctrl and four identical cells on pdb. One grouped finding each would serve better.
- **Wrong return layer in return_gap.** On rioctrl it took B.Cu as the return for a track whose neighbour is an unbroken plane, and blamed the +5V track for voids made by BGA escape routing.
- **Sentinel distances shown as measurements.** "99.0 mm" appears twice on rusty-probe.
- **The largest problem on a board can go unseen.** On hvgene the tool flagged the 0.5 A regulator while the power stage with no bus capacitor got nothing.
- **True hot loops carry no remedy.** On pdb the obvious one (turn the diode so the anode meets the capacitor ground, add vias) is never offered, even as a hidden fix.
- **Connector vias ignore what is already there.** They do not weigh the 0.1 mm pour-over-plane or existing vias 1.6 to 2.9 mm away, and one is squeezed between four pads.

## What was good
- pdb hot-loop paths are right although the file has no pin names, the hedge about a possible internal low-side switch is honest, and the lengths reproduce to 0.1 mm.
- The hvgene loop geometry is right and is honestly marked unsure.
- The via proposals are mechanically sound: none cuts needed copper or joins separate grounds, and the plane-neck figures given are plausible.
- Uncertain loops are held behind a confirmation instead of pushing a fix, which kept the false rusty-probe item 2 from shipping advice.
