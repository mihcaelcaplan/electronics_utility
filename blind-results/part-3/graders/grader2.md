# grader2 - independent check of layout findings (5 boards, 15 entries)

Method: for each board I looked at stackup, pours, converters, clocks and connectors first (parser + KiCad plots of every copper layer), wrote the step-1 problems, and only then read that board's entries. Every number in the JSON notes was re-measured with my own scripts in this folder (ov.py, parts.py, net.py, cover.py, gap.py, near.py) from the parser's geometry. (Slip: on the first board I printed the first three entries of the pack while inspecting its structure, before step 1; I did not use them when writing step 1 for that board.)

## am32-ai8051u-esc (2-layer ESC, built)
Step 1 (before the findings):
1. MT3608 boost (U7/D17/C27): hot loop ~33 mm along copper, ground return is a 0.5-0.76 mm track through two vias (108.2,55.37) and (104.18,57.28), B.Cu bare underneath. Worth fixing. -> Covered by item 5.
2. Logic GND joins power ground only through one 1.27 mm x 46 mm B.Cu track to 0R R1 at the shunt (109,101); PWM lines cross the GND / bridge-GND split at y~61. Bridge commutation loop 55 mm (ceramics at y 74-77, low-side sources at y 101.5, return only via B.Cu). Worth fixing / worth knowing. -> Bridge loop covered by item 1; the single-point logic ground is not covered.
Grades: 1 TRUE-ACT (bridge loop question, path right), 5 TRUE-ACT (boost loop), 2-4 TRUE-MINOR with wrong explanation and no-effect fix: the three low-side gate-drive tracks are cut into the B.Cu ground pour, which is their return; the F.Cu VBAT strip above is not their reference and a VBAT-GND stitching capacitor changes nothing.

## pocketsdr-fe8ch-v4-1 (4-layer, GND pour on all four layers)
Step 1:
1. USB3 SuperSpeed pairs on B.Cu, in a deliberate B.Cu pour void under U16/J11, cross cuts in their reference layer In2 made by the USB2 D+/D- tracks (x 176.3..177.25, y 73.8..77.2) and by a +3.3V track (170.2..170.6, 73.8..74.3); SSTXN1 is on B.Cu while SSTXP1 stays on F.Cu. Worth fixing. -> Not covered as such; item 3 looks at the same spot from the USB2 line's side and its fix would cure it by accident.
2. Power rails as tracks in In2; all eight B.Cu channel buses cross the +3.3V/VANT trunk at x 143..144.6 (0.86 + 0.66 mm per crossing). Minor. -> Covered by item 1.
Grades: all five TRUE-MINOR. Items 2 and 4 count mostly inner-layer (In1) track with no F.Cu pour above it as "over a gap" although the track sits inside the In1 ground pour with In2 solid below. Item 5 (ADC_CLK_D meander on F.Cu over In1 tracks CLKOUT_A/PCLK for 6.8/5.35 mm) is the most real of them.

## dc-poe-injector (4-layer, LM5155 boost + TPS23861)
Step 1:
1. The LDO's VCC feed is a 1.2 mm track inside the In1 ground plane, 47.8 mm long, directly under the boost hot loop's ground leg (x=98.25 vs F.Cu GND leg at x=97.5, y 85.8..92.2) and under C20/C21. Worth fixing. -> Only hinted at by item 3 ("In1 lies under 73%"), cause not named.
2. Switch-node pour 166 mm2 (~30 pF to In1). Minor. -> Not covered.
Grades: item 3 TRUE-ACT (path right; worth a look because of the In1 cut). Items 1 and 2 FALSE: "no protection part" on Ethernet lines that are the cable side of magnetics on a passive mid-span; on the PoE side the proposed low-voltage ESD part to GND would sit on lines carrying 54 V -> harmful. Each also comes as 8 duplicates.

## rukus-rc-car (2-layer, RP2040 + TB6612)
Step 1:
1. AP62401 buck: nearest input capacitor C4 is 6.3 mm of track from VIN, and the IC ground pin reaches copper only through 0.18/0.30 mm stubs and two vias; loop ~17 mm through the board four times, no 0.1 uF at the pins. Worth fixing. -> Not covered by any entry.
2. USB-C data lines unprotected. -> Covered by item 2.
Grades: item 2 TRUE-ACT (modest confidence), item 1 (ESD place) USABLE-WITH-REWORK: right side, 0.5 mm from the pads, on the pair, but both tracks must be re-laid around a 3-pad part in a 1.9 mm corridor between R11 and R8; the proposed new ground via is redundant (existing GND via 0.11 mm from the square) and crowds R8.1 (0.22 mm).

## lab-ina-adc (4-layer analog, no entries)
Step 1: none found. Solid Earth plane on In1, SPI on F.Cu over it, no switcher. Minor: CNVST and Vref on B.Cu over the split power layer In2. No entry in the pack; I agree with silence here.

## Recurring faults in the findings
- return_gap treats the adjacent layer as the reference even when the track is embedded in a ground pour on its own layer (2-layer ESC gate drives; In1/In2 tracks on PocketSDR). The measured lengths are right, the mechanism ("return must detour / jump planes") and the fix (stitching capacitors, "fill the void") are not. 6 of 8 return_gap rows have this problem.
- Net roles over-read from pin names: SCLK of a configuration SPI bus ranked as a clock; low-side gate drive through 10R treated as a fast trace.
- connector check has no notion of magnetics or of PoE voltage: line-side Ethernet pairs flagged, and the suggested part would be damaged on the 54 V side.
- Slot headline numbers are totals (330 mm = all +3.3V track on In2), not one slot; "up to 5 mm away" does not match an 85 mm trunk.
- Pad names in loop texts are confusing ("C27.+" is the ground pad).
- Duplicates: 8 + 8 connector findings on one board, 13 siblings on the PocketSDR slot.

## What was good
- All three hot-loop paths were the real commutation loops, lengths within 1 mm of mine where I follow pad centres, and the texts say honestly that routing is not followed.
- Hot-loop fix text on the MT3608 admits a capacitor alone gains under a fifth.
- Numbers reproduce almost everywhere (coverage lengths to 0.1 mm).
- ESD placement text is candid about what was not checked; USB advice (no ferrite, no capacitor) is right.
- Silence on the analog board is correct.
