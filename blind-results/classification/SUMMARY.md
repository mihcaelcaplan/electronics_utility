# Why graders call findings "not worth acting on": classification of the blind rounds

Source: `blind-results/cases.json` (321 graded main-list findings: 149 TRUE-MINOR, 105 TRUE-ACT, 67 FALSE) and `blind-results/missed.json` (235 rows, 134 with no covering finding). Every row was classified by reading the grader's note. Per-row output: `A.json`, `B.json`, `C.json` (each row has `class`, `reason`, `low_confidence`).

Rows classified with low confidence (two classes fit about equally): A 13 of 149, B 10 of 105, C 7 of 134. No row was left unclassified.

## A. TRUE-MINOR findings (149): the main reason for "minor"

| class | rows |
|---|---|
| slow_or_quiet_net | 41 |
| not_fast_supply | 39 |
| already_mitigated | 37 |
| short_or_tiny | 14 |
| small_margin | 8 |
| duplicate_of_other_finding | 5 |
| true_but_unfixable_or_costly | 2 |
| question_not_worth_asking | 2 |
| design_intent | 1 |
| other | 0 |

No new class was needed. Three reasons cover 117 of 149 (79%): the net is not an aggressor, the supply pin draws no fast current, or something nearby already does the job.

### A: check x class

| check | slow_or_quiet | not_fast_supply | already_mitigated | short_or_tiny | small_margin | duplicate | unfixable | question | design_intent | total |
|---|---|---|---|---|---|---|---|---|---|---|
| edge_decap | 1 | 39 | 15 | 0 | 6 | 4 | 0 | 2 | 0 | 67 |
| return_gap | 27 | 0 | 14 | 12 | 0 | 0 | 0 | 0 | 0 | 53 |
| hot_loop | 6 | 0 | 1 | 2 | 2 | 1 | 2 | 0 | 0 | 14 |
| connector | 2 | 0 | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| via_current | 4 | 0 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 5 |
| io_ground | 0 | 0 | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| switch_node | 1 | 0 | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 2 |
| isolation | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 | 1 |

Reading:
- edge_decap (67): 39 are a distance rule applied to a pin that draws no switching current. The parts named by graders: load switches and eFuses, reset supervisors, comparators, op-amps, analog switches and muxes, temperature sensors, an IR receiver and MEMS microphones, VBAT backup pins, single gates on static lines, TVS clamp arrays, sockets and connectors, and bias or logic pins of a controller whose pulsed pin is a different one. A further 15 are plug-in modules with their own caps, or pins on a plane pair with other caps close by. Only 6 are plain threshold cases (5.0-6.6 mm against a 5 mm line).
- return_gap (53): 27 are nets that are not fast (handshake D+/D-, full-speed USB, GPIO, UART, static enables, config SPI, gate drives through 2-10 ohm); in at least 6 the grader says the "fast" role was read wrongly from a pin or pad name. 14 have a return the tool did not count (same-layer pour beside the trace, a second solid plane, a decoupled supply track under the trace). 12 are gaps of 0.2-5 mm (via antipads, clearance moats).
- hot_loop (14): slow or low-current converters (52 kHz LM2574/LM2575, LLC secondary rectifiers, aux and bias windings at tens of mA).

### A: most telling examples

**slow_or_quiet_net**
- pd-power-bank-30w, return_gap "DP crosses a gap in its reference plane": "charger D+/D- handshake lines (DC levels), not USB data ... role 'fast_digital' is wrong, no aggressor" (5.6 mm gap real).
- echook-bms-comms, return_gap "OUT3_HSD_LOGIC crosses a gap": role 'clock' was read from the Teensy pad name '20_A6_TX5_LRCLK1'; the net is the on/off input of a high-side switch; 30.7 mm gap real.
- llc-1200w-v4, hot_loop "longest switching loop ... IC3, C46, 69 mm": "52 kHz, about 1 A slow-edge regulator over a GND_ISO plane; not worth the question", while the 138 mm 400 V half-bridge loop was not read.

**not_fast_supply**
- rioctrl-controller, edge_decap "U22.VP is 97.5 mm away": U22 is an SRV05-4 rail-clamp TVS array, "draws no switching supply current"; issued once per array, 18 arrays on the board.
- artix-dev-board, edge_decap "U112.VCC is 22.7 mm away" (4 entries): NC7SZ125 buffering HDMI hot-plug-detect, "quasi-static line ... no repetitive aggressor, so no EMC consequence".
- bedcooler, edge_decap "U1.VBAT has no decoupling cap at all": "microamp backup-domain pin fed from a coin cell ... 99 mm is a placeholder, not a measurement".

**already_mitigated**
- micromanipulator-control, edge_decap "U3.VM is 7.9 mm away" (3 entries): U3 is a plug-in TB6612 breakout on headers that "carries its own ceramic and bulk capacitors".
- zynq-a9-mb, edge_decap "U9.VDD is 6.6 mm away": DDR3 BGA with 11 x 0.47 uF within 8 mm (nearest 1.9 mm) on a plane pair; only 2 of 18 balls are beyond 5 mm; "the per-pin distance rule means little for a plane-fed BGA".
- am32-ai8051u-esc, return_gap "U3.LO crosses a gap ... (VBAT -> GND)" (3 entries): the trace is cut into the B.Cu GND pour with return on both sides; "F.Cu VBAT is not its reference, so no return 'jumps planes'".

**short_or_tiny**
- pocketsdr-fe8ch-v4-1, return_gap "+3.3V, VANT and +1.2V cut a 330 mm slot": each crossing is 1.5 mm, perpendicular, "~2 mm2 loop"; "the headline '330 mm slot' is the total +3.3V track length ... not one slot".
- freeeeg32, return_gap "ADC3_19_DCLK2_SCLK crosses a gap": 4.8 mm off plane, "all antipads of other nets' vias, each 0.4-1.1 mm ... cannot be filled".
- overlord-cm5, return_gap "ETH_3_N crosses a gap": one transformer-coupled pair, 26 mm, "electrically short; the effect is a small impedance bump".

**small_margin**
- easercat-2000, edge_decap "U4.VDD is 5.0 mm away": "exactly at the tool's own threshold".
- eload-slave-module, edge_decap "U34.VS+ is 5.2 mm away" (2 entries): "0.15 mm over the tool's own 5 mm line".
- mystat, edge_decap "U2.G3 is 5.4 mm away": "the rule took the farthest ball of a bank, 0.4 mm over a 5 mm default"; the 4.7 uF sits 3.9 mm from ball H5 as in the datasheet layout.

**duplicate_of_other_finding**
- rioctrl-controller, edge_decap U20/U19/U16.VP (3 entries): "duplicate in substance; one finding 'no +3V3 capacitor on the slot side, 18 clamp arrays share an unbypassed rail' would have been the useful form".
- ac-dc-24v-5a, hot_loop "Rectifier D18 ... no output capacitor nearby": "same loop as D29 reported again; three entries should be one".
- raziz1-bt-speaker, edge_decap "U3.VINA is 9.0 mm away": the defect that matters is VIN pin 5, "covered by the hot-loop entry".

**true_but_unfixable_or_costly** (2)
- rescue-robot-base, hot_loop "U2, C1, 34 mm": "with SO-8, SMA diode and 1210 caps on 2 layers this is close to what the parts allow".
- fan32, hot_loop "U301, C305, 28 mm": "already compact"; perhaps 30% by turning C305; board is built and works.

**question_not_worth_asking** (2)
- arduino-mini-amp, "Is DS1 pad 15 a supply?": LCD backlight anode through 330R; "the answer is obvious from the pin name 'LED(+)' ... so the question is noise".
- orbweaver, "Is DCDC_SW a supply?": switch node with a 6.8 uH inductor; "a wrong 'yes' would lead to a harmful capacitor on a switch node".

**design_intent** (1)
- foc8313, isolation "U10 and PS1 ... within 0.15 mm": open jumpers bridge the barrier, "the designer intends functional (ground-loop) isolation only; at the board's 36 V class 0.15 mm passes".

## B. TRUE-ACT findings (105): what made them worth acting on

| class | rows | grader said the tool's fix text was the right action |
|---|---|---|
| real_switching_loop | 36 | 15 |
| chip_without_near_cap | 32 | 28 |
| unprotected_external_connector | 17 | 17 |
| fast_signal_over_gap | 8 | 6 |
| missing_plane | 5 | 5 |
| isolation_or_creepage | 4 | 4 |
| other (ground of a connector/ESD part: io_ground) | 3 | 3 |
| total | 105 | 78 |

Fix flag false = 27 rows:
- 21 are hot_loop entries whose shown text is "Confirm the path ..." or "No change is proposed": the grader agrees the loop matters and usually names the change himself (turn the catch diode so the anode lands at the cap ground: pdb-48v-5rail 17.6 mm x 4, piccante 16.7 mm, creapunk ~12 mm; move D1/C to the IC; add GND vias at the caps).
- 4 are edge_decap entries where "100 nF at the pin" misses the real part: an LDO with no output capacitor (ikoka-pro), one 1 uF for five supply pins (thinkbook-hub), an FPGA core rail with no cap on its island (qsic), a driver-supply cap that should itself move (switchbot-pdm).
- 2 are return_gap entries (pico2-ice: remedy is to stop routing in the plane layer; glider DRAM_ADDR10: shown text only asks to confirm the role).

What separates ACT from MINOR in the same check, in the graders' words: a named aggressor with numbers (48 V / 3.5 A, 400 V half bridge, 1.2 MHz boost, CAN transceiver driving a cable, PCIe/GbE/5 Gbit/s supply pin, 170 MHz MCU), and no other part nearby that does the job (no cap on the rail at all, planes 1.24 mm apart, zero GND vias). The 17 connector ACT rows are user-touched USB ports (16) and one filterless class-D speaker output, with no clamp or filter part on the net; in 6 the grader notes the explanation argues emission where the mechanism is ESD coming in. Several ACT rows are repeats of one fault (pdb-48v-5rail x4, steam-powerplant x3, piccante x3, mr-core x3, librevna x2 on one net).

## C. Problems graders found that no finding covers (134 rows)

23 of the 134 rows are not problems: the grader wrote "none found" (11 with importance empty, 12 marked worth-fixing by default). That leaves 111 real uncovered problems. About 10 boards appear twice because two graders reported the same fault (bedcooler, icepi-sbc, torxhat, steam-powerplant-dcdc3, sync-buck-58w, moco-rc1, tesla-smps x2, am32-esc-natsumi, pdb-48v-5rail), so distinct problems are about 100.

| class | rows | must-fix | worth-fixing | emc=true | emc=false |
|---|---|---|---|---|---|
| ground_return_or_split_ground | 24 | 3 | 21 | 24 | 0 |
| switching_loop_layout | 19 | 4 | 15 | 19 | 0 |
| missing_or_far_input_or_bulk_capacitor | 14 | 5 | 9 | 14 | 0 |
| esd_or_protection | 13 | 0 | 13 | 13 | 0 |
| creepage_clearance_high_voltage | 11 | 5 | 6 | 1 | 10 |
| power_track_too_thin_or_necked | 9 | 5 | 4 | 0 | 9 |
| manufacturability_dfm | 6 | 1 | 5 | 0 | 6 |
| unrouted_or_unconnected | 5 | 5 | 0 | 0 | 5 |
| signal_integrity_impedance_or_length | 4 | 0 | 4 | 2 | 2 |
| plane_or_stackup | 3 | 0 | 3 | 3 | 0 |
| crosstalk_or_coupling | 2 | 1 | 1 | 2 | 0 |
| other (current sense not Kelvin) | 1 | 1 | 0 | 0 | 1 |
| thermal | 0 | 0 | 0 | 0 | 0 |
| none_found (added class; not a problem) | 23 | 0 | 12 | n/a | n/a |

Of the 111 real rows: EMC 78 (14 must-fix, 64 worth-fixing); not EMC 33 (16 must-fix, 17 worth-fixing). So non-EMC faults are 30% of what was missed but 53% of the must-fix ones (16 of 30). No row has thermal as its main point (it is a side remark in the unconnected TMC2209 pads and the natsumi ground return, 12 W at 40 A).

`none_found` was added because 23 rows fit no problem class. `emc` is null for them.

### C: most telling examples

**ground_return_or_split_ground** (24)
- atverter-flyback-r10 (must-fix): AGND and PGND are separate B.Cu planes with no connection on the board, yet PWM, +5Vcc and sense signals cross the 0.40 mm gap.
- am32-esc-natsumi (must-fix, 2 graders): bridge ground return has no plane; In2 GND cut into four islands by 236 track segments; 7.5-8.1 mOhm return against 0.13 mOhm on the VM side.
- raziz1-bt-speaker: 0 vias on net GND out of 23; four ground layers join only at through-hole pads.
- (pattern, 8 rows) fast signals referenced to a split power layer and crossing the split: bedcooler 480 Mbit/s pair over a 0.50 mm +3.3V/+5V split, icepi-sbc SDIO clock across three islands, zuluscsi 14 nets, sdr-trx LO tracks.

**switching_loop_layout** (19)
- ac-dc-24v-5a (must-fix): PFC boost loop about 186 mm round, ~1090 mm2; switch node 58 mm x 2 mm along the board edge.
- libredab-lv-bridge (must-fix): four 100 V FETs with one 4.7 uF 1206; lateral loops 78-88.5 mm, 172-320 mm2, 0.0 mm2 of supply over ground on any layer.
- llc-1200w-v4: 400 V half-bridge loop about 138 mm; "the tool's 'longest loop' was the 52 kHz LM2575 instead".
- (pattern, 4 rows) switch-node copper far larger than needed: lm5116 417.8 mm2, dc-poe-injector 166 mm2 (~30 pF), powercore 68.5 mm2 at ~270 V.

**missing_or_far_input_or_bulk_capacitor** (14)
- sync-buck-58w (must-fix, 2 graders): no VIN-to-GND capacitor; the only cap is a 100 uF electrolytic in series with a 0.51 ohm damper, ~114 mm loop.
- hvgene (must-fix): 0 capacitors Vdc-GND; push-pull primary current closes through the external supply leads.
- qzsi-leg-board (must-fix): no DC-link or snubber capacitor; SiC module commutation loop closes off-board.

**esd_or_protection** (13)
- overlord-cm5: connector shields float and no cable-facing line has protection (no diode/TVS footprint on the board).
- uzab: SHIELD net has 0 parts and 0 vias to GND; shells of USB-A, USB-C and RJ45 float.
- zynq-a9-mb: ESD array is ~32 mm from the USB-C connector, ~4 mm from the PHY.

**creepage_clearance_high_voltage** (11)
- llc-battery-charger (must-fix x2): mains neutral to protective earth 0.46 mm; 400 V primary clearances 0.22-0.48 mm.
- tesla-smps (must-fix): 1160 V bus to primary ground 3.23-3.45 mm; primary to secondary 5.22 mm for 820 V AC input.
- llc-1200w-v4 (must-fix): 400 V gaps of 0.50 mm around the high-side driver.

**power_track_too_thin_or_necked** (9)
- smart-motor-driver (must-fix): whole power path is 0.2 mm track (battery input 60.9 mm, +BATT 145 mm), no pour.
- spirit-cm5-carrier (must-fix): BQ25792 SW1/SW2/PMID/GND routed at 0.15 mm (SW1 23.7 mm).
- cheetah-mx4-mini (must-fix): heater FET source returns the whole load current through one 0.8 mm track and one 0.4 mm-drill via; the drain has 19 vias.

**manufacturability_dfm** (6)
- classe-d-v2 (must-fix): 0.05 mm clearance between a VCC track and a via; likely short.
- smartled-4ch: all 8 zones saved unfilled, so any check on the file sees no planes.
- sbc-allwinner-v3s: board outline not closed (0.064 mm gap); the parser returns no outline.

**unrouted_or_unconnected** (5, all must-fix)
- qsic: /1V0, /1V8, /1V5 are each three separate copper islands; regulators do not reach the FPGA.
- hardware3driver: exposed pads of all three TMC2209 carry no net.
- sbc-allwinner-v3s: 116 of 193 nets without any track; the two findings issued measure parked parts. (moco-rc1: 0 segments, 0 zones.)

**signal_integrity_impedance_or_length** (4)
- easercat-2000: Ethernet pairs more than 1 mm apart for 36 of 40 mm; mismatch up to 10.9 mm.
- sata-backplane-3port: SATA pairs estimated 150-180 ohm differential on a 2-layer stack.
- brainsmoke-usb2-hub: USB pairs about 55 ohm differential instead of 90 with the stackup in the file.

**plane_or_stackup** (3)
- hexberry-v: only continuous plane is In2; F.Cu and In1 signals are 1.07-1.28 mm from their return and broadside-coupled at 0.21 mm; "the four return_gap entries each see a symptom of this".
- data-east-ps: B.Cu ground under both converters is a hatch (1 mm bars, 2 mm gaps).
- tobor-arm-v3: layer 0.1 mm under the parts is +3V3, not ground; switch node ~16 pF to the logic rail.

**crosstalk_or_coupling** (2)
- classe-d-v2 (must-fix): audio input within 0.20 mm of the high-side gate track for 41 mm.
- arduino-mini-amp: audio input in a 42 mm ring directly under unfiltered class-D switch-node tracks.

**other** (1)
- lm5116-buck-120w (must-fix): current sense not Kelvin; the 7 mOhm signal (70 mV at 10 A) includes the ground drop.

## Limits

- Single-label: where a note gives two reasons (for example a slow regulator that is also 1.8 mm over the limit), the one the grader leaned on was taken; those rows carry `low_confidence: true`.
- In A, the split between slow_or_quiet_net and already_mitigated for return_gap is the least firm boundary: many notes say both "slow" and "pour beside it". The combined count (41 of 53) is firm.
- In B, the fix flag is false for every "confirm the path" entry even when `fix_verdict` is "helps", because the text proposes no change. By `fix_verdict` alone 98 of 105 are "helps".
- In C, `emc` for the Ethernet-magnetics row (rpi-managed-switch) and the two impedance rows is a judgement call.
