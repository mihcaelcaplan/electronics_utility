# grader-2: five boards, 15 entries

Verdicts: TRUE-ACT 4, TRUE-MINOR 5, FALSE 3, UNSURE 0; connector vias POINTLESS 2; ESD place USABLE-WITH-REWORK 1.
Rows are in `grader-2.json`, step 1 problems in `grader-2_missed.json`.

Step 1 was written from geometry, but the pack shows the findings before the board, so it was not blind to them.

## ribbit-frog-solar (6 layers, 1 entry)

Step 1: none found. In1 and In4 are GND over 91-92% of the board. The BQ25798 PMID and SYS 100 nF caps (C24, C32) are 1.7 mm from their pins with GND vias 1.05 mm away, and SW1/SW2 run on In3 under the caps as in the TI reference. The TPS631010 caps are about 2 mm from the IC. RF tracks lie over In1 GND.

- Item 1 (edge_decap, U3.VCC): FALSE. U3 is an EMIF03-SIM02M8 SIM filter/ESD array; its VCC pin is a clamp tap, not a supply. The SIM cap C15 sits 0.25 mm from the socket pin J13.C1.

Covered: nothing to cover.

## smartled-4ch (2 layers, 4 entries)

Step 1:
1. The four OC5028B LED-buck loops are about 45 mm round. The sense resistor is on the far side of the IC from the input cap, so the ground return wraps around the IC (U9/R22/C31/D11: 36.1 mm pad to pad). The front GND pour is in nine or more pieces tied to B.Cu by 13 vias in total. Worth fixing.
2. Every zone in the file is saved unfilled (0 filled_polygon). Any check on the file as saved sees no planes. Worth fixing before plotting.

- Items 1, 2 (io_ground, D1/D2): TRUE-MINOR. The distances are right (8.9 and 13.7 mm to the nearest GND via). The fix text is wrong: it says no other layer has a GND pour, but a GND zone covers both layers and is merely unfilled. A via would help. The parts are secondary clamps behind GDTs.
- Item 3 (edge_decap, U7 op-amp): TRUE-MINOR. 20.8 mm to C13; a local 100 nF is sensible.
- Item 4 (hot_loop, U9): FALSE as a path. The switched current leaves the IC on CS through R22, not through the GND pin, so the loop is 36 mm pad to pad, not 24.7 mm. "No plane under it" is the same unfilled-zone failure. The loop itself is the right one to look at.

Covered: problem 1 partly, by item 4 with a wrong path. Problem 2 not covered, and it is the cause of three wrong statements.

## lm5116-buck-120w (2 layers, 2 entries)

Step 1:
1. Current sense is not Kelvin. CSG (U1.13) is grounded at the controller. CS is one 0.254 mm trace, 25.8 mm on B.Cu, taken from the Q3-source pour rather than the R5 pads, and it runs under the SW pour. Must fix: the full-load signal is 70 mV.
2. The SW pour is 418 mm2 and extends 9 mm past the inductor pad, against the control section. FB/COMP parts are 17.5-18.6 mm from the FB pin. The R6/C8 snubber is 18.5 mm from Q3's drain. Worth fixing.

- Item 1 (edge_decap, U1.VIN): TRUE-ACT. No cap at the pin; 52.7 mm of 0.2 mm trace tapped at Q1's drain, along the SW pour edge. The fix should name a voltage rating.
- Item 2 (hot_loop, Q1/C2/Q3/R5): TRUE-ACT. The path is right, 41.8 mm pad to pad, about 106 mm2.

Covered: neither step 1 problem. The two findings are real and are the next two things I would have listed.

## my-bikes-got-led (2 layers, 8 entries)

Step 1:
1. The IP5310 power stage is routed like a signal. LX leaves five pins through a 0.25 mm neck and one 0.8/0.4 mm via, runs 12.1 mm on B.Cu at 0.5 mm, and reaches L2 through one more via. The exposed pad has no vias and reaches -BATT by two 0.25 mm tracks. The VOUT cap loop is about 26 mm through two single vias, and the LX track cuts the B.Cu return between them. Must fix.
2. Two grounds (-BATT and GND) join only at Q1/JP5. USB D+/D- cross the split, and a 46 mm2 piece of -BATT pour under USBC2 is cut off by B.Cu tracks. Worth fixing.

- Items 1, 4 (connector, D+ at USBC2 and USBC1): TRUE-ACT. No TVS on the board. They are one defect reported twice.
- Item 2 (return_gap, D+): TRUE-MINOR. The numbers hold; it is full-speed USB.
- Item 5 (hot_loop, U2.VIN): FALSE. The converter sits between VOUT and BAT; VIN carries no switched current. The real loop is the VOUT one.
- Items 3, 6 (connector vias): POINTLESS. Both pads already have vias by track. Item 6 would land in the cut-off pour piece and 0.27 mm from pad B11.
- Item 7 (ESD place): USABLE-WITH-REWORK. D+ crosses the square on F.Cu; D- is on B.Cu there. The ground via clears a VBUS track by 0.21 mm.
- Item 8 (return_gap, ESP_IO1): TRUE-MINOR. A GPIO to a header; asking first is right. Hidden fix: no effect.

Covered: problem 2 by item 2. Problem 1 is not covered; item 5 looks at the wrong pin of the same chip.

## shio88w (2 layers, no entries)

Step 1: none found. The LMR51420 input cap C12 is 2.4 mm from VIN and the loop is about 13 mm. The ESP32 module antenna overhangs the board edge with almost no copper under it. GND pour is on both sides. Silence from the tool is the right result here.

## Recurring faults in the findings

- **Unfilled zones are read as "no plane".** On smartled this produced a wrong fix text twice and a wrong plane statement once. The tool should say the zones are unfilled and stop.
- **Part role is guessed from pin names.** A SIM ESD array's VCC clamp pin was treated as an IC supply (ribbit). A charger's VIN was treated as the switching input (bike).
- **Hot-loop return ignores a sense resistor on a CS pin** (smartled). The same tool got the LM5116 loop right, where the resistor is a separate net between FET and ground.
- **The same net at two connectors gives two findings** (bike D+).
- **Connector vias are proposed where a via already serves the pad**, with no check that the target pour piece connects to the rest.
- **The loop checks miss copper width and via count.** The worst power stage in the pack (bike IP5310) is a current-carrying path through single vias and 0.25 mm necks, and nothing reports it.

## What was good

- Measured distances and lengths matched mine within about 10% everywhere.
- Both LM5116 findings are right and actionable.
- The hot-loop entries are phrased as questions, and a doubtful return-gap fix is held back until the net's role is confirmed. That limits the damage when the path is wrong.
- The USB advice forbids ferrites and capacitors on the data lines.
- No entries on shio88w, and one only on ribbit: the tool is quiet on the two clean boards.
