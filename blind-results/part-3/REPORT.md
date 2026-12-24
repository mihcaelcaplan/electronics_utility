# Blind round, part 3 of 4

Version under test: `fe01dcc`. No tool code was changed during the round.

## The numbers

| | |
|---|---|
| Boards fetched / listed | 28 / 29 (`mnt-pocket-reform-charger` not fetched: the machine's network proxy refuses `source.mnt.re`, HTTP 403) |
| Read | 28 of 28 |
| Crashed | 0 runs; on 1 board one check failed inside the run (`thunderscope-rev5-3`, see "Faults seen by the runs") |
| Report time | 80 s for all 28; slowest 22.6 s (`thinkbook-hub`), 16.0 s (`thunderscope-rev5-3`), all others under 7 s |
| KiCad check of the written changes | 16 passed, 10 had nothing to write, 2 could not be checked |
| Boards with new KiCad errors in what was written | 0 of 16; no torn connections |
| Written on those 16 | 561 vias, 7 zone edits, no capacitors, no tracks |

Graded: 87 main-list entries on 25 boards, 81 findings and 6 places for an ESD part. Three boards had no main-list entry.

| 81 findings | count | share |
|---|---|---|
| Wrong | 20 | 25 % |
| Worth acting on | 27 | 33 % |
| Minor | 34 | 42 % |
| Unsure | 0 | 0 % |
| Harmful fix, shown to the user | 1 | 1.2 % |
| Harmful fix, hidden behind "Confirm first" | 0 of the 7 findings that have one | |

Fixes: 39 help, 41 have no effect, 1 is harmful. All 27 findings worth acting on have a fix that helps; of the 34 minor ones, 12 do. The explanation was marked wrong in 36 of 81, and 16 of those belong to findings that are not wrong themselves.

| Check | n | act | minor | wrong | harmful shown | harmful hidden |
|---|---|---|---|---|---|---|
| edge_decap | 27 | 12 | 10 | 5 | 0 | 0 |
| return_gap | 25 | 1 | 18 | 6 | 0 | 0 |
| hot_loop | 15 | 6 | 4 | 5 | 0 | 0 |
| connector | 8 | 6 | 0 | 2 | 1 | 0 |
| io_ground | 3 | 1 | 0 | 2 | 0 | 0 |
| switch_node | 2 | 1 | 1 | 0 | 0 | 0 |
| via_current | 1 | 0 | 1 | 0 | 0 | 0 |

ESD places (6): 2 usable, 1 usable with rework, 3 poor, 0 harmful.

## Against the final test (56 other boards, 153 findings)

| | final test | this part | verdict | how sure |
|---|---|---|---|---|
| Wrong | 29 of 153, 19 % | 20 of 81, 25 % (range 13 to 39 %) | same or worse, **not better** | the difference can be chance (p = 0.32) |
| Worth acting on | 32 % | 33 % (22 to 45 %) | same | p = 0.88 |
| Harmful fix | 12 of 153, 8 % | 1 of 81, 1 % (0 to 4 %) | better | fairly sure, not certain (p = 0.04) |
| New KiCad errors | 2, on one board | 0, on 16 written boards | no visible difference | far too few boards to tell |

The ranges are 95 % and resample whole boards, because wrong findings come in clusters: 4 of 4 on one board, 3 of 3 on another. The p values treat findings as independent and so look surer than they are. Other people's boards and other graders stand behind the final test's marks, which adds a difference nobody has measured.

## Every wrong finding and every harmful fix

The only harmful fix is `dc-poe-injector/2`. No other row has one.

| Board / item | Check | What the tool said | Why it is wrong | Rule or input that failed |
|---|---|---|---|---|
| **dc-poe-injector/2, HARMFUL** | connector | POE_Eth_45_N leaves on J2 with no protection; add a low-capacitance ESD part. Seven sibling nets are shown with it | The pair's transformer centre tap is the 54 V supply. An Ethernet ESD part for 3.3 to 5 V would conduct all the time. The rail already has an SMBJ58A | No notion of a line that carries power, nor of the voltage on it |
| dc-poe-injector/1 | connector | EthIN_12_N leaves on J3 with no protection. Seven siblings | It runs only from the jack to the Ethernet transformer; nothing on the board drives it | No notion of the cable side of a transformer |
| hexberry-v/1 | return_gap | GPIOB_CLKP0 crosses a gap, reference changes GND to 1V2 | In2 is solid ground under 15.5 of its 16.3 mm on In1; the "gap" is missing pour on the component side | Nearer, patchy layer taken as the reference; clock role from an FPGA pin name |
| hexberry-v/2 | return_gap | GPIOR_123 crosses a gap, GND to 3V3 | Same; ground under 21.6 of 24.0 mm | Same |
| hexberry-v/3 | return_gap | GPIOB_TXP07 crosses a gap | Same; 11.2 of 11.9 mm. The hidden fix cannot be done and changes nothing | Same |
| hexberry-v/4 | return_gap | SPI_MISO crosses a gap | Same; 37.1 of 39.6 mm. Hidden fix as above | Same |
| hardware3driver/2 | return_gap | IO19 DiagY, a clock, crosses a gap | It is a status output of a stepper driver | "Y1" read as a crystal; Y1 is a TMC2209 |
| hardware3driver/5 | return_gap | IO13 EnnY, a clock, crosses a gap | It is a static enable line | Same |
| moco-rc1/1 | hot_loop | Q1, Q3 have no input capacitor nearby | The file has no tracks and no zones; the capacitors are parked outside the outline | Unrouted board not recognised |
| moco-rc1/2 | io_ground | D3's ground has no via at all | Nothing is routed; and J4.2 and J6 are plated ground pads | Same |
| moco-rc1/3 | hot_loop | Longest loop Q2, C22, 34 mm | C22 is parked off the board | Same |
| sbc-allwinner-v3s/1 | edge_decap | U901.VBAT's capacitor is 8.3 mm away | C903 is parked off the board | Parts outside the outline are measured; outline not closed (0.064 mm gap), so the tool has none |
| sbc-allwinner-v3s/2 | edge_decap | U103.VDD-BUS's capacitor is 12.4 mm away | Both parts are parked off the board | Same |
| ikoka-pro/1 | edge_decap | U5.VDD has no decoupling at all | U5 is a radio module (E73) with its own capacitors | Module treated as a bare chip |
| rescue-robot-base/1 | edge_decap | A1.VSYS's capacitor is 33.5 mm away | A1 is a Raspberry Pi Pico W | Same |
| bt-speaker-tpa3118/1 | hot_loop | U1 switches with no input capacitor nearby | U1 is a ready-made MP1584 converter module | Same |
| data-east-ps/1 | hot_loop | Q1 has no input capacitor nearby | C3, 10 µF, sits 9.2 mm away on the same pour | Value given as a maker's part number (CGA9N3X7R1H106K…), not read |
| tesla-smps/1 | hot_loop | D12, a rectifier on a winding, has no output capacitor | D12 clamps the gate of the switching transistor to its 12 V supply | Rectifier role guessed from connections |
| switchbot-pdm/3 | edge_decap | U1.39's capacitor is 80.6 mm away | VBATT_SENSE is a divider tap going to a measuring input | Net called a supply because of its name |
| echook-bms-comms/4 | io_ground | D48's ground pad is 9.1 mm from a ground via | All other layers are +12 V there; the ground is on the pad's own layer. Also, 9.15 mm is the distance to mounting hole H2: the nearest ground via is 15.4 mm away | Assumes ground on another layer; calls any plated hole a via |

### Kinds that recur, most frequent first

1. **Unfinished board not recognised: 5 of 20**, on two boards. Without these two boards the wrong share would be 15 of 76, 20 %. They were in the list and count.
2. **Wrong reference layer: 4 wrong, and the commonest fault among the minor ones too** (am32, pocketsdr, nimrs, echook). The nearer layer counts as the reference even where it is a patchy pour on a component or routing layer, or where the track lies in a ground pour of its own layer with solid ground beyond. The lengths are right; the mechanism and "fill the void" are not. Only 1 of 25 return_gap findings was worth acting on.
3. **Ready-made module treated as a bare chip: 3.**
4. **Role taken from a name: 3** (Y1 as a crystal twice, VBATT_SENSE as a supply), plus several minor ones ranked as clocks.
5. **Ethernet behind a transformer, or carrying power: 2**, including the harmful one, each standing for 8 nets.
6. One each: part number as value, rectifier role, ground via with no ground layer to reach.

## Important problems no finding covered

Marked must-fix by a grader:
- **hardware3driver**: the heat pads of all three TMC2209 drivers have no net and touch no copper on any layer, so neither ground nor heat leaves through them.
- **atverter-flyback-r10**: AGND and PGND are never joined on the board, though control and sense signals cross between them.
- **libredab-lv-bridge** (tool silent): one 4.7 µF ceramic serves both legs of a high-current bridge, supply and ground overlap nowhere on any layer, and the loops are 78 and 88 mm round.
- **tesla-smps**: 3.2 mm between the 1,160 V bus and primary ground, 5.2 mm between primary and secondary. The second grader calls it must-fix; the first grader listed only the 5.2 mm, as worth fixing.
- **moco-rc1, sbc-allwinner-v3s**: nothing tells the user that the board is unrouted or has parts outside the outline.

Worth fixing: converters whose long input loop got no finding (hardware3driver XL1509, rukus-rc-car AP62401, switchbot-pdm U3, the 12 V converter on data-east-ps); piccante ground plane cut into three islands by pin rows; pocketsdr USB 3 pairs crossing cuts in their ground, and no ESD part on its USB-C; no ground plane in the echook stack; mystat BUF634A with its nearest supply capacitor 13.7 mm away; hexberry 50 MHz clock running 14 mm to a resistor at the wrong end. In all, the first graders listed 31 problems that no finding covered.

## Faults seen by the runs

- `thunderscope-rev5-3`: the return-gap check stops with a geometry error (GEOS TopologyException) on an invalid rule-area outline near (165.8, 140.1), in `under_line.py`. The board has no gap findings for that reason, so its silence there is not a judgement.
- `hexberry-v`: KiCad reported a new error, "Silkscreen clipped by solder mask", that names none of the proposed changes. The cause was not found in 30 more runs, and nothing was written. It is not counted as a new error above, but it is not a pass.
- `sbc-allwinner-v3s`: the board already breaks so many rules that KiCad stops listing them; nothing was written.
- "99.0 mm" is printed as a measured distance when no capacitor was found.

None of this was repaired, as the brief asks.

## What was good and should not be touched

- **Measurements.** Nearly every length and distance the graders recomputed agreed. Exceptions noted: the D48 distance above, and pocketsdr/3 (4.7 mm against a grader's 7.2 mm).
- **Missing or distant capacitors at real chips:** 12 of 27 worth acting on, the largest useful group.
- **Missing ESD parts on USB:** 6 of 8 connector findings, with the right advice (no ferrite, no capacitor).
- **Switching-loop paths, asked as a question:** where the board was routed, the paths were the real loops.
- **Fixes held back until confirmed:** no hidden fix was harmful, and several false readings did no damage because of it.
- **Silence on good boards:** the graders of `lab-ina-adc` and `thunderscope-rev5-3` found nothing important missed (but see the failed check).
- **What gets written:** no new error and no torn connection on 16 boards.

## Grader agreement

26 entries on 6 boards were graded twice. Same verdict on 20 (77 %). Of the 24 findings among them:
- worth acting on or not: 24 of 24 agree;
- wrong or not: 20 of 24. In all four the first grader said wrong and the second said minor (moco-rc1/2, echook-bms-comms/4, hexberry-v/3 and /4). With the second grader's marks on these, the wrong share would be 16 of 81, 20 %;
- fix verdict: 19 of 24; no harmful fix by either.

Both ESD places graded twice got different marks (thinkbook-hub/1 and /4).

**Sample of claims checked against the files:** 32 claims that verdicts or uncovered problems rest on; 30 held, 1 held in part, 1 did not. In part: "116 of 193 nets unrouted" on sbc-allwinner-v3s counts nets with a single pad; of nets that need a track it is 68 of 137. Did not hold: "number right" for D48, see the table. Neither changes a verdict. The list is in `sample_check.txt`. The check reads boards with the tool's own parser, so an error of that parser would go unseen.

## What was not verified, and what was not clean

- **Graders saw entries too early.** Each pack was one file, so graders 1, 3, 4 and 7, and 2 and 5 in part, saw some entries or titles before listing their own problems. That is my mistake in building the packs. It can make the lists of uncovered problems less independent.
- I wrote part of the code under test (the return-gap repairs and the held fixes). I graded nothing and changed no mark.
- The one harmful mark was given by one grader only; that board was not graded twice. I confirmed the voltage claim on the file.
- Graders worked without schematics, and part behaviour is from memory, not from datasheets.
- Sibling findings ("shown together with") were not graded one by one. Notes outside the main list were not graded.
- Some graders used no KiCad pictures and drew from the parsed geometry.
- Four graders were interrupted by a usage limit and resumed from their saved rows.
- Written vias and zone edits were checked by KiCad only for rule errors, not for whether they do any good.

Files: `download.tsv`, `report_runs.tsv`, `reports/`, `packs/`, `graders/`, `kicad/`, `tally.txt`, `compare.txt`, `sample_check.txt`, `scripts/`. No board files are included.
