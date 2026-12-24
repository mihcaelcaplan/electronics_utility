# Blind round, part 4 of 4

Tool under test: `main` at fe01dcc, unchanged. 29 boards: the rows of `cloud/blind/boards.tsv` whose number modulo 4 is 3.
I ran the tool and the graders; I did not grade and did not correct a grader. I wrote one of the checks under test (`via_current`), so read what is said about it with that in mind.

## Numbers first

| | |
|---|---|
| Boards fetched | 29 of 29, size and file version as listed |
| Boards read by the tool | 29 |
| Crashes, errors inside a check | 0 |
| Run time of `report --all --held` | 91 s for all 29; slowest catalina-mini 10 s |
| Findings in all | 982; 153 rows in main lists; 88 main-list entries on 26 boards; 3 boards with none |
| Boards with new KiCad errors | 0 |
| Written by the tool | 474 vias, 4 tracks, 6 zone changes on 19 boards; no capacitor (this script adds none) |
| Left out by the tool after KiCad rejected it | 0 vias; 21 fixes on 3 boards stayed unchecked (below) |
| Written-board check, time | 1159 s for all; slowest librevna 290 s |

Written-board check per state: 18 passed, 8 nothing to write, 1 partly checked, 2 not checked. Nothing torn off, every undo exact.
- librevna, partly checked: 4 fixes passed, 6 return-via fixes "broke a rule in every version tried, the check stops after 4 rounds".
- catalina-mini, not checked: KiCad cannot read the project's custom rule "sdcard-skew", so 7 fixes are offered as unchecked.
- internal-usb-hub, not checked: the board breaks its own clearance rule in more places than KiCad lists, so 8 fixes are offered as unchecked.

### Main-list findings, graded (88)

| Verdict | Count | Share |
|---|---|---|
| Wrong (FALSE) | 15 | 17 % |
| Worth acting on (TRUE-ACT) | 33 | 38 % |
| Minor (TRUE-MINOR) | 40 | 45 % |
| Unsure | 0 | 0 % |

- Fix shown to the user judged harmful: 6 of 88 (7 %).
- Hidden fixes: 6; judged helps 3, no effect 2, harmful 1.
- Shown and hidden together: 7 of 88 (8 %).
- Explanation judged wrong: 31 of 88 (35 %), often on a finding whose fact is true.

| Check | n | Worth acting | Minor | Wrong | Harmful fix shown | Harmful fix hidden |
|---|---|---|---|---|---|---|
| edge_decap | 38 | 8 | 20 | 10 | 6 | 0 |
| return_gap | 20 | 5 | 15 | 0 | 0 | 0 |
| hot_loop | 17 | 11 | 2 | 4 | 0 | 1 |
| connector | 5 | 4 | 1 | 0 | 0 | 0 |
| via_current | 3 | 0 | 2 | 1 | 0 | 0 |
| io_ground | 2 | 2 | 0 | 0 | 0 | 0 |
| isolation | 2 | 2 | 0 | 0 | 0 | 0 |
| switch_node | 1 | 1 | 0 | 0 | 0 | 0 |

Other entries: 4 proposed ESD places (3 usable with rework, 1 poor); 20 connector vias (14 worth adding, 6 pointless, 0 harmful).

### Against the final test on 56 other boards

| Mark | Final test | This part | Reading |
|---|---|---|---|
| Wrong | 19 % | 17 % (15 of 88) | same; with 88 findings the range is about 10 to 26 % |
| Worth acting on | 32 % | 38 % (33 of 88) | same; range about 28 to 48 % |
| Harmful advice | 12 of 153 (8 %) | 7 of 88 (8 %), 6 shown and 1 hidden | same |
| New KiCad errors | 2 on one board | 0 | no worse; 19 boards written are too few to show better |

88 findings cannot show a difference of a few points. The ranges are my own rough 95 % intervals, not a test.
The harm is concentrated: all 6 shown harmful fixes are `edge_decap` on two boards.

## Every wrong finding and every harmful fix

Verdicts are the first grader's; "second" is the independent second grader where the board had one.

| Board, entry | Check | What the tool said | Why it is wrong | Rule or input that failed |
|---|---|---|---|---|
| pic0rick-adc #3 | edge_decap | IC1.VIN+ has no decoupling cap; put 100 nF between VIN+ and VIN- | VIN+ is the ADC's analogue input. **Fix harmful**: with the two 18 ohm resistors it makes a low-pass near 44 kHz and removes the signal | pin taken for a supply by its name |
| pic0rick-adc #4 | edge_decap | IC2.VIN has no decoupling cap; put 100 nF to ground | VIN is the amplifier's negative signal input behind coupling capacitor C10. **Fix harmful**: shorts half the differential signal | pin taken for a supply by its name |
| pic0rick-adc #1 | edge_decap | nearest cap for U2.3V3 is 27 mm away | U2 is a Pico module; 3V3 is its regulator's output | module output taken for a supply pin |
| lc-rfe-reva2 #2, #3, #4, #5 | edge_decap | IC1201 / 1101 / 1401 / 1301 VDD has no decoupling cap at all; put 100 nF at the pin | Each is an LNA fed through a 68 nH choke with 1 nF and 1 uF behind it. **Fix harmful** (four times): a capacitor on the pin side loads the RF bias node. "99.0 mm" is a placeholder printed as a distance | the search does not follow a series inductor |
| pico-console-v2 #4 | edge_decap | nearest cap for U5.VBAT is 38 mm away | VBAT of the XPT2046 is its battery-measure input | pin taken for a supply by its name |
| driverino #2 | edge_decap | nearest cap for U1.7 is 5.7 mm away | pin 7 of the ATmega32U4 is the bus-detect input; no pin names in the file | any pin on a supply net counts as a supply pin |
| tv070wxm-hat #2 | edge_decap | nearest input capacitor for U3.VIN is 5.0 mm away | U3 has two VIN pads in one pour; the other has a 10 uF 1.55 mm away | measured from one of two pads of one supply |
| internal-usb-hub #3 | hot_loop | U24 switches with no input capacitor, none farther away either | five ceramics from +12V to GND, 2.2 to 6.5 mm from VIN in the same pour (second: also wrong) | capacitors not credited to this chip |
| llc-battery-charger #4 | hot_loop | Q11 switches with no input capacitor (fix held) | Q11 is a BC858 gate turn-off transistor. **Hidden fix harmful**: 100 nF or more on the gate node (second: also wrong, also harmful) | a small transistor with a pin on ground read as a power switch |
| 3-phase-energy-monitor #5 | hot_loop | U1 switches with no input capacitor nearby | U1 is an isolated DC-DC module; the return was taken from its output side, so the search wanted a capacitor across the barrier | return net of an isolated module |
| am32-esc-natsumi #2 | hot_loop | longest loop: Q5, C5, 27 mm. Is this the path? | the path closes through the small buck's capacitor; the bridge has six 10 uF parts under 3 mm from the drains (second: also wrong) | which capacitor closes the loop |
| am32-esc-natsumi #1 | via_current | GND: one 0.2 mm via between Q2 and C6 | the via is real, but C6 is the buck's capacitor, so the bridge current does not pass it (second: minor, explanation wrong) | inherits the loop's wrong capacitor |
| qsic #5 (ESD place) | esd place | room for an ESD part at J203, 3.8 mm square on F.Cu | the square, part and ground via lie under the body of the USB-A socket, whose footprint has no courtyard | room judged by courtyards only |

### The kinds that recur, most frequent first
1. **`edge_decap`: a pin that is no supply pin** (5 wrong, 2 harmful): a signal input named VIN or VIN+, a measure input named VBAT or VBUS, a module's 3V3 output.
2. **`edge_decap`: decoupling behind a series choke is not seen** (4 wrong, all 4 harmful, one board).
3. **`hot_loop`: wrong capacitor, return or transistor role** (4 wrong, 1 hidden harmful), and `via_current` inherits it (1 wrong).
4. **True fact, wrong mechanism** (not counted as wrong): "fast changes in supply current, add 100 nF" said of load switches, sensors, eFuses and RF switches.
5. **`return_gap`: a track routed in the plane layer is not counted as reference** (mr-core #4 and #11, glider-mainboard #2; still true findings): "fill the void" cannot be done there.
6. **Connector vias that add nothing** (6 of 20): the pad already sits in a ground pour with vias about 1 to 2.5 mm away, or carries only slow signals; one lands 0.20 mm from a D+ pad (blackpants #4).
7. **`edge_decap` at the threshold**: distances of 5.0 to 5.2 mm against a 5 mm limit still make the main list (four entries).

## Important problems the graders found that no finding covered

Must-fix by the graders' own word, not covered:
- **am32-esc-natsumi**: the motor ground return from the low-side FETs to the bulk capacitors has no plane; In2 ground is 0.5 to 2.9 mm wide across the bridge. Two graders found it independently (about 7.6 mOhm as drawn).
- **qsic**: the 1V0, 1V8 and 1V5 rails are each three separate copper islands between regulator and FPGA (an open connection).
- **classe-d-v2**: the audio input runs 0.2 mm beside the high-side gate track for 41 mm; and 0.05 mm between a VCC track and a via of another net.
- **mr-core**: three more motor drivers on the bottom have no supply capacitor within 8.5 to 10.9 mm.
- **cheetah-mx4-mini**: heater switches Q5 and Q7 return their load through one 0.8 mm track and one 0.4 mm via each. `via_current` did not see it: it follows only the switching loops the tool reads.
- **llc-battery-charger** (second grader): mains neutral to protective earth 0.46 mm; 400 V clearances of 0.2 to 0.5 mm on the primary.

Of the first graders' 51 step-1 problems, 28 were covered by a finding (8 must-fix, 20 worth fixing) and 23 were not (5 must-fix, 17 worth fixing, 1 unrated).

## What was good and should not be touched
- **No new KiCad error on any written board**, nothing torn off, every undo exact.
- **Measured geometry**: where graders re-measured, distances mostly agreed within about 0.1 to 0.7 mm. One exception: blackpants #3 quotes 2.2 mm to a ground via that is really a shield tab; the nearest via is 5.2 mm away.
- **`hot_loop` on real converters**: 11 of 17 worth acting on. "Only an electrolytic closes this loop" was right four times of four, by one grader's count.
- **`isolation`**: both findings right, with the right place and number, and fixes near the gap withheld.
- **`connector` and `io_ground`**: 6 of 7 worth acting on; the advice against ferrites or capacitors on a fast pair was called right.
- **Unsure loops asked as questions**, and assumptions stated openly.

## Grader agreement
A second grader graded 6 boards (33 entries) independently.
- Same verdict: 28 of 33 (85 %); on findings alone 22 of 25 (88 %).
- Wrong or not wrong: 24 of 25 agreed. The one split is am32-esc-natsumi #1 (`via_current`): wrong against minor.
- Fix verdict the same: 21 of 25.
- The other four splits are act against minor (2), a connector via (pointless against worth adding) and an ESD place (usable with rework against usable).

## Graders' claims I checked against the files
12 claims (a part value, a net, a distance), chosen from the wrong and harmful table and the missed list: 12 held. I picked them, mostly from wrong verdicts, so they are not a random sample and say little about the "true" verdicts. On the first run claim 6 (a 100 nF capacitor on 3-phase-energy-monitor) printed NOT HELD: my script looked for "100" and the file says "0.1uF", the same value. I corrected the script and reran it. They are in `claims.txt`, the script in `scripts/claims.py`.

## What I did not verify, and faults of this round
- **Step 1 was not blind.** My packs put a board's entries beside its description, so graders saw the titles before looking at the board; g1, g2, g3 and g6 worked that way. The "not covered" list is still theirs, but "what would they have found unprompted" is not answered.
- **A usage limit stopped graders part-way.** They were resumed in their own conversations and all seven finished.
- **Graders are AI agents**, and nothing was measured on hardware. Six of g6's nine "worth acting on" verdicts are borderline by its own confidence (0.5 to 0.55), so 38 % could be read lower.
- Pictures were drawn from the parser's geometry, not by KiCad. No schematic, data sheet or project page was opened; part roles are from the graders' memory.
- I checked 12 claims, against 112 first-grader verdicts. I did not re-measure any verdict that rests on judgement (what is minor, what is worth acting on).
- The comparison with the final test uses its marks as given to me; I did not see its data.
- The written-board check wrote vias, tracks and zones only; adding capacitors and ESD parts was not exercised.
- Notes (the 829 findings outside the main lists) were not graded, except connector vias they propose.

## Fixes that look obvious and were not made
Tool code was not changed. For whoever takes these up:
- `edge_decap`: do not take a pin for a supply pin from its name when its net holds only signal parts (a series resistor, a coupling capacitor); follow a series inductor or ferrite to the capacitor behind it; with several pads of one supply on one chip, take the nearest capacitor of any of them.
- "99.0 mm" must not be printed as a measured distance.
- `hot_loop`: an isolated DC-DC module returns to its input side; a small-signal transistor in a gate path is not a power switch; a loop whose chosen capacitor serves another converter needs the nearer bulk capacitors considered first.
- `via_current`: it trusts the loop's capacitor, so it repeats the loop's mistake (am32). It should count the capacitors of the supply the transistor is really on.
- ESD place: a footprint without a courtyard still has a body.

## Files
`download.tsv`, `reports/` (text reports and run times), `packs/`, `kicad/` (one JSON per board and the log), `graders/` (each grader's JSON, notes and missed list), `aggregate.txt`, `claims.txt`, `scripts/`. No board files.
