# grader-6: five boards, 15 entries

Method: parser geometry only (`emc_advisor.board.load_board`), raw file checked where a verdict hinged on the parser (FreeEEG32 zones). No pictures rendered, no project pages opened.

## rpi-managed-switch (4 layers, built)

Step 1, before the findings:
1. **No isolation void on the cable side of the magnetics.** 433 of 467 mm of line-side track (TRx secondaries, Bob Smith nets, RJ45 pins) runs over the In1 GND plane 0.1 mm below, 432 mm over In2 copper. Same-layer gap to the GND pour is 0.2 mm on F.Cu and B.Cu. GND covers 92-95% of the J4 area on In1, In2 and B.Cu. The Bob Smith capacitors C39-C42 return to digital GND and the RJ45 shields are unconnected. This defeats the transformer isolation and couples plane noise onto all four cables. Must-fix. **Not covered.**
2. RTL8367S decoupling is thin: 3 caps on 3.3 V and 4 on 1.1 V for 23 supply pins, none on the west side for 3.3 V. **Covered by item 1.**

Also looked at: both TPS562231 bucks (input caps 2.1-3.5 mm from VIN, acceptable), ENC28J60 supplies (all within 3.8 mm).

| item | check | verdict | fix | expl. |
|---|---|---|---|---|
| 1 | edge_decap | TRUE-ACT | helps | right |

## f1tenth-powerboard (2 layers, built)

Step 1: **none found.** The TPS51386 loop is on one layer (C3 100n at 3.3 mm, 22u at 5.3 and 7.3 mm, nine GND vias within 3 mm), B.Cu ground is one piece (4043 of 4416 mm2), and the battery paths show no neck under 15 mm. Not a geometry point: I saw no TVS on BAT_SYS for hot-plug.

| item | check | verdict | fix | expl. |
|---|---|---|---|---|
| 1 | connector | FALSE | no effect | wrong |

J1's D+ and D- are one net with no other pad: a charging-port short, not a data pair.

## adc-module-4ch (6 layers, built prototype)

Step 1:
1. **LT3579 inverting converter hot loop is long.** Switch pin to C73 is 2.2 mm, but the SMC Schottky D3 puts its ground pad at (198.5, 10.1), 12 mm from U10's ground, with no direct F.Cu path and only three GND vias within 5 mm. In1 GND is solid underneath, which limits the damage. Worth-fixing on an 18-bit ADC board. **Not covered.**
2. Nothing else found: the three Silent Switcher parts have their caps at 2-4 mm, and the LVDS clock and data pairs lose at most 1.7 mm of reference in 60 mm.

| item | check | verdict | fix | expl. |
|---|---|---|---|---|
| 1 | edge_decap | FALSE | no effect | wrong |
| 2 | return_gap | FALSE | **harmful** | wrong |
| 3 | edge_decap | TRUE-MINOR | helps | wrong |

Item 1 treats an LDO enable line (2V5D_EN) as a supply. Item 2 treats the Si5342 crystal shield island as a signal and advises filling the void that isolates it. Item 3 measures correctly but calls a SoM connector a chip.

## freeeeg32 (4 layers, built; this file is a variant)

Step 1:
1. **One partial ground plane only.** The raw file has a single zone: MCU_51_VSS on In2, 1579 mm2 of a 4060 mm2 board, with 60 holes. In1 is typed "power" but carries 1080 mm of tracks and no pour. Must-fix. **Covered by item 2.**
2. Isolation looks sound: same-layer gap between the USB/header sides and the MCU side is 4.1-4.4 mm on every layer. Cross-layer overlap not checked.

| item | check | verdict | fix | hidden fix | expl. |
|---|---|---|---|---|---|
| 1 | hot_loop | FALSE | no effect | no effect | wrong |
| 2 | return_gap | TRUE-ACT | helps | - | right |
| 3 | return_gap | TRUE-MINOR | helps | - | right |
| 4 | return_gap | TRUE-MINOR | no effect | - | right |
| 5 | hot_loop | FALSE | no effect | no effect | wrong |

Items 1 and 5 call two digital isolators motor drivers and say they have no capacitor. Each has a 100 nF cap 1.8 mm from VCC2 (C136, C138), returned to that isolated side's own ground.

## foc8313 (4 layers, likely built)

Step 1 (done after the pack had been printed, so not blind; geometry checked independently):
1. Isolator U10 has no bypass on its 3.3 V pin (nearest cap 7.2 mm). **Covered by item 1.**
2. USB-C data lines have 22R only and the shell is floating. **Covered by item 5** (the shell is not mentioned).
3. Minor, not covered: current-sense outputs run 2.3-3.5 mm beside motor phase copper at about 0.15-0.5 mm gap (ISENSE_B next to OUTA at 134.8-136.5, 112-113.2). They sit over a dedicated 3.3VA strip on In1, which looks deliberate.

The LMR36015 has 22 nF on both VIN pins at 0.9-1.1 mm and 2.2 uF at 3.1 mm; DRV8313 VM pins have 100 nF at 1.6 and 3.2 mm.

| item | kind / check | verdict | fix | expl. |
|---|---|---|---|---|
| 1 | edge_decap | TRUE-ACT | helps | right |
| 2 | esd_place | USABLE-WITH-REWORK | helps | - |
| 3 | isolation | TRUE-MINOR | no effect | right |
| 4 | edge_decap | TRUE-MINOR | helps | wrong |
| 5 | connector | TRUE-ACT | helps | right |

## Recurring faults

- **Net and part roles guessed from shape.** A signal named `..._EN` read as a supply, a connector read as a chip, a crystal shield read as a signal, digital isolators read as motor drivers, a D+/D- charging short read as a data pair. Five of fifteen entries fail here.
- **An isolated side's own ground is not accepted as ground**, so a correctly placed bypass cap is reported as missing (FreeEEG32 items 1 and 5).
- **Return-gap lengths do not reproduce.** MCLK: tool 6.61 mm, my centreline 15.1 mm. SCLK: tool's "longest 3.57 mm" versus 1.1 mm antipads.
- **Via antipads reported as plane gaps**, with a "fill the void" fix that cannot be applied.
- **One stock sentence for every decap finding** ("fast changes in the chip's supply current", "100 nF"), wrong for an LDO and for a connector.
- **Under-reporting in the ESD note**: two DP vias are in the square, the note says one.

## What was good

- The whole-board plane finding on FreeEEG32 is the right call, reported once instead of per net.
- The isolation finding on foc8313 reproduces to the hundredth of a millimetre, notices the jumpers, asks instead of asserting, and adds nothing across the gap.
- The "keep it on its own side of the gap" caveats are correct wherever they appear.
- The ESD place is in the right electrical position (connector, ESD, series resistor) and its limits are mostly disclosed.
- The hot-loop entries flag themselves as unsure and withhold a fix, which kept two false findings harmless.
