# Blind round, part 2 of 4

Tool as of `fe01dcc`, 29 boards (rows 1, 5, 9, ... of `cloud/blind/boards.tsv`), 24 December 2026. I ran the round and did not grade. No tool code was changed.

## Numbers

**Boards.** 29 fetched, 29 read, 0 skipped. The report took 0.6 to 11.0 s a board, 92 s for all. One check crashed on one board: ribbit-frog-solar, `check_return_gap`, `GEOSException: TopologyException: side location conflict`; the other checks ran there. One board (smartled-4ch) has no filled zone, so three checks did not run on it and the tool said so.

**KiCad (9.0.9), written-board check.** The tool wrote to 16 boards: 625 vias, 3 tracks, 9 zone changes, no capacitors, no moves. New KiCad errors: 0 on all 16. Connections torn: 0. Undo exact on all 16. 13 vias were left out after KiCad rejected them (llc-1200w-v4 12, shio88w 1). 12 boards had nothing to write. 1 was not checked: spirit-cm5-carrier breaks its own rules in more places than KiCad lists. adc-module-4ch is marked "look at this" only because `lib_footprint_mismatch` is at KiCad's listing limit before and after.

**Graded: 79 main-list findings on 27 boards** (2 boards had none), by six graders.

| | count | share |
|---|---|---|
| wrong (FALSE) | 22 | 28 % |
| worth acting on (TRUE-ACT) | 24 | 30 % |
| minor (TRUE-MINOR) | 33 | 42 % |
| unsure | 0 | 0 % |
| shown fix harmful | 6 | 8 % |
| hidden fix harmful | 0 of 9 hidden fixes | |

Shown fixes: 37 help, 36 no effect, 6 harmful. Hidden fixes: 2 help, 7 no effect. The explanation was graded wrong on 36 of 79 findings, also on many whose claim was true.

| check | findings | wrong | worth acting on | minor | harmful fix (shown) |
|---|---|---|---|---|---|
| edge_decap (capacitor at a pin) | 28 | 9 | 5 | 14 | 4 |
| hot_loop | 21 | 8 | 9 | 4 | 0 |
| return_gap | 15 | 3 | 4 | 8 | 2 |
| connector | 8 | 1 | 5 | 2 | 0 |
| isolation | 3 | 1 | 1 | 1 | 0 |
| io_ground | 2 | 0 | 0 | 2 | 0 |
| via_current | 2 | 0 | 0 | 2 | 0 |

ESD places (5): 2 usable, 3 usable with rework, none poor or harmful. Connector vias (7): 2 worth adding, 5 pointless, none harmful.

## Against the final test on 56 other boards

| | final test | this part | |
|---|---|---|---|
| wrong | 19 % (of 153) | 28 % (22 of 79) | worse by 9 points |
| worth acting on | 32 % | 30 % | same |
| harmful advice | 12 of 153 (8 %) | 6 of 79 (8 %) | same |
| new KiCad errors | 2 on one board | 0 | better |

How sure: with 79 findings the share wrong is 28 % give or take 10 points, and the difference to 19 % is about 1.5 standard errors. It points to worse; it does not prove it. The other three parts decide. The harmful share is the same within any error this size allows.

## Every wrong finding and every harmful fix

All six harmful fixes belong to findings graded wrong.

| board | check | what the tool said | why it is wrong | rule or input that failed | fix |
|---|---|---|---|---|---|
| smart-motor-driver | edge_decap | IC1.IN_HS1 has no decoupling cap | logic input of an MC33883 gate driver, driven by a 74HC125; the net is called M39_5V | supply taken from a net name ending in _5V | **harmful**: 100 nF on a PWM input shifts dead time |
| smart-motor-driver | edge_decap | IC2.IN_HS1 has no decoupling cap | same | same | **harmful** |
| pen-oscilloscope | edge_decap | U2.INOUT2 has no decoupling cap | U2 is a solid-state relay; the pin is a contact on the probe input (net DCC_IN_40V) | supply taken from "40V" in a net name | **harmful**: 100 nF on a 10 MΩ scope input |
| llc-1200w-v4 | edge_decap | cap for IC9.VIOUT is 62.4 mm away | VIOUT is a current sensor's analog output | an output pin whose name begins with V taken for a supply | **harmful**: slows the over-current comparator |
| adc-module-4ch | return_gap | X12 crosses a gap in its reference plane | X12 is the crystal's shield island with its own zones; it carries no signal | a guard island read as a signal net, its island as a gap | **harmful**: filling it destroys the island |
| qzsi-leg-board | return_gap | no ground or power pour on this board | the board is nearly all DC+/DC-/AC pour and has no ground net | DC+ and DC- not known as supplies | **harmful**: a new ground pour would halve the bus copper |
| adc-module-4ch | edge_decap | JB3 pin has no decoupling cap | the net 2V5D_EN is an LDO enable on a board-to-board connector | supply by net name; connector taken for a chip | no effect |
| rusty-probe | edge_decap | U7.VBUS has no decoupling cap | U7 is a USB termination and ESD array | clamp array not recognised | no effect |
| ribbit-frog-solar | edge_decap | cap for U3.VCC 16.3 mm away | U3 is an EMIF03-SIM02M8 SIM filter array | filter array not recognised (its lines go to a SIM socket) | no effect |
| uzab | edge_decap | cap for U2.RSVDVCC1 9.8 mm away | reserved tie-high pin of a Zynq | pin role | no effect |
| imu-array-processing | edge_decap | IC2.VCC has no decoupling cap | a three-terminal feedthrough capacitor sits 1.2 mm from the pin | feedthrough capacitor in series not counted | no effect |
| rusty-probe | hot_loop | Q1 switch with no input capacitor | Q1 is a DC load switch; nothing switches | a transistor pair read as a converter | no effect (hidden fix too) |
| freeeeg32 | hot_loop | U18 switches with no input capacitor | U18 is a digital isolator with 100 nF 1.8 mm away, to its own side's ground | part role; an isolated side's ground not taken as ground | no effect |
| freeeeg32 | hot_loop | U19 switches with no input capacitor | same, another isolator | same | no effect |
| my-bikes-got-led | hot_loop | U2 switches with no input capacitor | on the IP5310 the converter runs between VOUT and BAT; VIN carries no switched current | wrong supply pin of a charger | no effect |
| spirit-cm5-carrier | hot_loop | U7 switches with no input capacitor | on the BQ25792 the switched current is drawn at PMID, which has capacitors | wrong supply pin of a charger | no effect |
| spirit-cm5-carrier | hot_loop | U11 switches with no output capacitor | U11, its inductor and its capacitors are parked outside the outline, unrouted; "none farther away either" is false | unplaced parts measured as a layout | no effect |
| spirit-cm5-carrier | hot_loop | U10 switches with no output capacitor | same | same | no effect |
| smartled-4ch | hot_loop | longest loop U9, C31, 25 mm: is this the path? | the switch current leaves on the CS pin through R22, not the ground pin; the loop is 36 mm | return leg of a converter with a sense resistor | no effect |
| rioctrl-controller | return_gap | +5V cuts a 56 mm slot on B.Cu and FLASH_CLK crosses it | FLASH_CLK returns in the unbroken plane 0.1 mm below it, not on B.Cu | the wrong layer taken as the reference | no effect |
| f1tenth-powerboard | connector | J1.D+ leaves the board with no protection | D+ and D- are shorted to each other and go nowhere: a charging port | a dead-end short read as a data pair | no effect |
| llc-1200w-v4 | isolation | IC11 separates two circuits within 0.00 mm | the two "sides" are the rails of one floating supply; 0.00 mm is the two ends of a planar winding | isolation partition; winding copper without a net | no effect |

## The kinds that recur, most frequent first

1. **A pin that is no supply asks for a capacitor: 9 of 22 wrong, 4 of 6 harmful.** Three ways in: a net name that contains a voltage (M39_5V, DCC_IN_40V, 2V5D_EN) makes a signal a supply; a pin name that begins with V (VIOUT, RSVDVCC1); a clamp or filter array is taken for a chip. Beside the wrong ones, graders called 14 more edge_decap findings minor, many with the note that the sentence "fast changes in the chip's supply current" does not fit the pin (a bias pin, a reset supervisor, a comparator, four TVS arrays on one board).
2. **A part's role guessed from its shape: 8 hot_loop findings.** Isolators as motor drivers (2), a load switch as a converter (1), chargers measured at the wrong supply pin (2), unplaced parts (2), a wrong return leg (1).
3. **A reference plane or pour misread: 3 return_gap findings**, two with harmful fixes.
4. One each: a shorted charging port as a data pair; a floating supply split by the isolation check.
5. Not wrong, but repeated by several graders: "99.0 mm" printed as a measured distance where there is no capacitor; the same fault reported once per part (four TVS arrays, two USB connectors); straight-line distances that hide a long thin track.

## The most important problems graders found that no finding covered

Graders wrote down 48 problems of their own; of the 15 they called must-fix, 8 had no finding:

- hvgene: the push-pull power stage has no capacitor at all on its supply; the tool reported only the small regulator.
- lm5116-buck-120w: the current sense is not Kelvin (one thin trace from the FET's pour).
- my-bikes-got-led: the charger's power stage is routed like a signal (0.25 mm neck, single vias, no vias under the power pad).
- smart-motor-driver: every one of the 1907 tracks is 0.2 mm, the battery input and motor outputs included.
- llc-1200w-v4: 0.50 mm gaps at 400 V around the high-side driver; and the main half-bridge loop (about 138 mm) was never read.
- spirit-cm5-carrier: the charger's switch nodes at 0.15 mm.
- qzsi-leg-board: no DC-link capacitor on the board, bus pours side by side.
- rpi-managed-switch: no isolation void on the cable side of the Ethernet magnetics.

Also uncovered and called worth fixing: rtb-c02-railcom-logger's second isolation barrier at 0.15 mm (the tool reported the other one), and uzab's shield net with no connection to ground.

## What was good and should not be touched

- KiCad: 625 vias written on 16 boards without one new error or torn connection.
- No hidden fix was harmful (9 judged).
- rt-stack-ecu: its five findings are that board's real faults, four of them worth acting on, with correct paths and distances; both graders of that board agree.
- pdb-48v-5rail: four hot loops, all worth acting on, both graders agree.
- The isolation findings on rtb-c02-railcom-logger and foc8313: numbers reproduce exactly, and they ask rather than assert.
- The whole-board plane findings on freeeeg32, spirit-cm5-carrier and smart-motor-driver.
- ESD places: 5 of 5 usable, 3 of them after small rework. Connector findings: 5 of 8 worth acting on.
- Geometry: several graders say the measured numbers (distances, via sizes, plane distances) were right wherever they checked; the faults are in what a part or net is taken for.
- The tool's silence on shio88w was called correct.

## Grader agreement

Two second graders graded 14 entries on 6 boards again, without seeing the first grades. Same verdict: 12 of 14. Same on wrong or not: 12 of 14. Same on harmful or not: 14 of 14. Both disagreements are on kururugi-esc: the first grader called the loop question worth acting on and the via finding minor; the second called both wrong, because the capacitor named (C10) belongs to the buck regulator and the bridge's own are C1 to C5. The second graders' sample came out harsher than the whole (5 wrong of 14).

Claims I checked against the files with the parser (a part's value, what is on a net, a layer, a distance): 18 claims on 15 boards, all 18 held. List in `graders/claims.tsv`. I checked no judgement, only facts.

## What I did not verify, and what went wrong in the round

- **Step 1 was not blind for at least four graders.** My packs show a board's entries beside the board, and graders 1, 2, 3 and 6 say they had seen the titles before looking at the board. The "problems no finding covered" list is therefore less independent than the brief intends. That is a fault of my pack layout.
- The grading was cut off once by the account's usage limit and resumed in the same graders; nothing was regraded.
- Graders opened no datasheet; pin roles are from part names, wiring and memory. Several rendered no pictures. grader-6 listed the boards folder once and opened nothing outside its pack.
- I did not check any verdict, any loop length, or any "must-fix" problem myself.
- Capacitors written: none on any board, so that part of the written-board check had nothing to show.
- The full JSON reports (40 MB) are not committed; the text reports are.

## Faults seen, not fixed (no tool code was changed)

- `check_return_gap` crashes on ribbit-frog-solar (GEOS TopologyException).
- A voltage in a net name, or V at the start of a pin name, still makes a supply: the largest single source of wrong and harmful findings here.
- A filter array whose lines go to a SIM socket is not passed over (ribbit-frog-solar U3, the same part type as a case fixed earlier on another board).
- A feedthrough capacitor does not count as a capacitor.
- Parts outside the board outline are measured as if placed.
- "99.0 mm" is printed as a distance.

## Files

`download.tsv` (sha256, size, file version), `reports/` (the tool's text reports and run times), `kicad/` (one JSON per board), `packs/`, `graders/` (instructions as given, every grader's JSON, notes and missed-problems list, `all.json`, `claims.tsv`), `scripts/`.
