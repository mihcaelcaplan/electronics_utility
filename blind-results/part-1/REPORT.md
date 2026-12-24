# Blind round, part 1 of 4

Tool under test: `main` at fe01dcc, unchanged. 29 boards (rows 0, 4, 8, … of `cloud/blind/boards.tsv`). KiCad 9.0.9 in Docker.
The runner of this part wrote part of the tool; it graded nothing and corrected no grader. All verdicts below are the graders'.

## Numbers first

**Boards.** 29 of 29 fetched; 29 read; 0 crashed. The report took 0.4 to 16 s per board, 65 s for all.

**Written-board check** (the tool writes its fixes to a copy, KiCad compares copy and original), 17 minutes of board time:

| result | boards |
|---|---|
| fixes written, no new KiCad error, nothing torn, undo exact | 20 |
| nothing to write | 8 |
| not checked | 1 (dpf-monitor-esp32p4: the board already breaks its annular-width rule more often than KiCad lists, so the tool marks nothing as passed) |
| boards with new KiCad errors | **0** |

614 vias and 16 pour changes were written, no tracks. No capacitors: this check does not write them. Nothing was left out, and in 40 check rounds KiCad rejected no proposal. One new KiCad *warning*: silkscreen-ereader, thermal spokes 6 → 7.

**Graded main-list findings: 73** (six graders, all 29 boards; 6 boards had no main-list finding, 5 of them no entry at all).

| verdict | findings | share | 95 % range |
|---|---|---|---|
| wrong (FALSE) | 10 | 14 % | 8 to 23 % |
| worth acting on (TRUE-ACT) | 21 | 29 % | 20 to 40 % |
| minor (TRUE-MINOR) | 42 | 58 % | |
| unsure | 0 | 0 % | |

- Harmful fix shown to the user: 1 of 73.
- Harmful fix hidden behind "Confirm first": 1 of the 7 findings that hide one (3 would help, 3 do nothing).
- Harmful advice in all: 2 of 73 (3 %; range 1 to 9 %).
- Explanation wrong: 21 of 73 (29 %), mostly true distances with a mechanism that does not apply to the pin.

**Per check**

| check | findings | wrong | act | minor | shown fix harmful | hidden fix harmful / hidden |
|---|---|---|---|---|---|---|
| edge_decap (decoupling) | 38 | 8 | 7 | 23 | 1 | 0 / 0 |
| return_gap | 16 | 1 | 3 | 12 | 0 | 0 / 3 |
| hot_loop | 13 | 1 | 8 | 4 | 0 | 1 / 4 |
| connector | 4 | 0 | 2 | 2 | 0 | 0 / 0 |
| isolation | 1 | 0 | 1 | 0 | 0 | 0 / 0 |
| switch_node | 1 | 0 | 0 | 1 | 0 | 0 / 0 |

**Proposed places.** ESD place: 1, usable with rework. Connector vias: 10, of which 3 worth adding and **7 pointless**; none harmful.

## Against the final test on 56 other boards

| mark | final test | this part | judgement |
|---|---|---|---|
| wrong | 19 % | 14 % (10 of 73) | same within the noise; 19 % lies inside the range |
| worth acting on | 32 % | 29 % (21 of 73) | same within the noise, and soft: see agreement |
| harmful advice | 12 of 153 (8 %) | 2 of 73 (3 %) | fewer, but 73 findings cannot show it; the ranges overlap |
| new KiCad errors | 2 on one board | 0 on 20 written boards | better |

With 73 findings only a change of about ten points or more would be visible. Nothing here shows one.

## Every wrong finding and every harmful fix

| board | check | what the tool said | why it is wrong | rule or input that failed |
|---|---|---|---|---|
| icepi-sbc | edge_decap | "U24.VIN_LDO_OUT has no decoupling cap at all"; fix: place 100 nF at the pin. **Shown fix harmful** | The pin is the module's internal buck switch output; its net is only U24.21 and inductor L7. The capacitor would sit on a switch node. Two graders agree. | a pin is taken for a supply by its name |
| sync-buck-58w | hot_loop | "Q4 switches with no input capacitor nearby". **Hidden fix harmful** | Q4 is a 2N5401 in the gate driver; its pad is on the switch node. The hidden fix puts 100 nF or more from the switch node to ground. Two graders agree. | a small driver transistor is taken for the power switch |
| azonenberg-common-ibc | edge_decap | "U4.IN_N has no decoupling cap at all" | AD8218 sense input from a shunt, not a supply | supply pin by name |
| azonenberg-common-ibc | edge_decap | "U5.IN_N has no decoupling cap at all" | the same | supply pin by name |
| zynq-a9-mb | edge_decap | "U18.VBAT has no decoupling cap at all" | coin-cell backup input of an RTC, no fast current | battery-backup pins treated as fast supplies |
| zynq-a9-mb | edge_decap | "U10.VCCBATT_0 has no decoupling cap at all" | static backup pin tied off through a resistor | the same |
| pd-power-bank-30w | edge_decap | "Nearest decoupling cap for U1.VBUSA is 14.7 mm away" | port sense pin behind a load switch (grader's confidence 0.6) | supply pin by name |
| battiny-guard-pmg001 | edge_decap | "Nearest decoupling cap for U$1.P$15/P$16 is 8.1 mm away" | U$1 is a pin header for a module, not a chip | a connector taken for a chip |
| silkscreen-ereader | edge_decap | "Nearest decoupling cap for U11.6 is 6.7 mm away" | a 10 µF capacitor sits 2.2 mm from the pin and returns to ground through 1 Ω | a capacitor that reaches ground through a series resistor is not seen |
| zynq-a9-mb | return_gap | "ETHT_TRD3+ crosses a gap in its reference plane" (8 nets in one entry) | cable-side Ethernet pairs between transformer and socket; the gap is there on purpose, with a keep-out on all six layers | a deliberate isolation gap at Ethernet magnetics |
| nrf9151-feather | connector via ×3 | ground vias at J4 and J5 | at mounting tabs, 0.2 mm from pads, not at the ground pins | tabs counted as ground pads |
| pd-power-bank-30w | connector via | ground via at J2 | the plated shell hole 1.8 mm away already joins the pours; the via lands 0.33 mm from D+ | a plated hole not counted as a via |
| dpf-monitor-esp32p4 | connector via | ground via at D4 | pad already in a pour 0.1 mm over a solid plane; via 0.215 mm from a pin | pour over a near plane not counted |
| tobor-arm-v3 | connector via | ground via at J108 | slow I2C connector, vias already 1.6 mm from the pad | |
| icepi-sbc | connector via | ground via at C135 | filter capacitor of a static LED line (the second grader called it worth adding, marginally) | |

**Kinds that recur, most frequent first**
1. **Decoupling: the pin is not a fast supply pin** (8 wrong of 38; the one harmful shown fix is among the 8). Sense inputs, backup-battery pins, a switch output, a port sense pin, a connector. Graders also marked many true ones as minor because the stated mechanism ("fast changes in the chip's supply current") does not fit load switches, eFuses, modules or plug-in breakouts, and "100 nF" is the wrong part there.
2. **Connector vias: pointless** (7 of 10). Mounting tabs, pins that already have a via or a plated hole, pads in a pour over a near plane; several stand 0.2 mm from a pad.
3. **Hot loop: wrong part taken as the switch** (1, with the only harmful hidden fix); also one rectifier bank listed three times on ac-dc-24v-5a.
4. **Plane gap: a gap that is there on purpose** (1), and slow nets treated as fast (minor: charger handshake lines, a GPIO, a shift-register line, full-speed USB).

## Most important problems the graders found that no finding covered

The six first graders wrote down 32 problems on 21 boards before reading the findings; on 8 boards they found nothing significant. 12 of the 32 were covered by a finding. Of 8 must-fix problems, 4 were covered.

Must-fix and not covered:
- **sync-buck-58w:** no capacitor from the input rail to ground at all; the only one returns through a 0.51 Ω damping resistor. (The tool's one finding on this board named the wrong transistor.)
- **steam-powerplant-dcdc3:** each stage's only input capacitor is joined by 0.25 mm tracks and one via; loop about 235 mm². The tool reported the gate-drive traces instead.
- **ac-dc-24v-5a:** the PFC boost loop, about 1090 mm², the largest hard-switched loop on the board; as netlisted the boost inductor does not reach the switch node.
- **pd-power-bank-30w:** power path routed as 0.2 mm signal track, FET drain pads with no net and no copper.

Worth fixing, not covered, and recurring: **signals whose nearest plane is a split power layer** cross the splits unseen (bedcooler's high-speed USB pair, icepi-sbc, zuluscsi-ultra-wide, sdr-trx; nrf9151-feather routes through its ground layer). On bedcooler the tool reported the slow USB pair and missed the fast one. Also: buck catch-diode loops (bedcooler, sdr-trx), a buck's input capacitors 4 to 8 mm from its supply pin (torxhat), floating connector shields and missing protection (overlord-cm5), unpaired Ethernet pairs (easercat-2000), no ground via on the whole board (raziz1-bt-speaker).

On pd-power-bank-30w no finding mentioned the 0.2 mm power tracks or the unconnected power pads. I did not check whether the tool has a rule that should have caught them.

## What was good and should not be touched

- **Measured numbers.** Every grader who re-measured found the tool's distances right, within about 0.5 to 1 mm or 10 %.
- **Hot loops on real half-bridges.** 8 of 13 worth acting on; the paths shown were correct, through sense resistors too.
- **The isolation finding** on the mains supply (1.0 mm between primary and secondary pours) was right, and its fix only flags.
- **Holding a fix behind a question** where the premise is a guess: 6 of 7 hidden fixes were harmless or helpful.
- **Writing to the board.** 20 boards, 614 vias, no new KiCad error, no torn connection, exact undo, no rejected proposal.
- Five boards had no entry at all. On vibecheck-mainboard the graders found nothing significant either, so silence was right there. On the other four they found something worth fixing (adum3165-usb-isolator, zuluscsi-ultra-wide, torxhat, photon-power-zero).

## Grader agreement

Two more graders graded 6 boards (19 entries) a second time, independently.
- Same verdict: 14 of 19 (74 %). Same fix verdict: 15 of 19.
- **Wrong or not wrong: 19 of 19.** Both harmful fixes were found by both.
- **Worth acting on is soft:** of the 4 findings a first grader called worth acting on, the second called all 4 minor (bedcooler's hot loop, three plane gaps on steam-powerplant-dcdc3). No second grader confirmed one, so read the 29 % as an upper figure. The fifth disagreement is a connector via on icepi-sbc (pointless / worth adding).

## Checked by the runner

12 graders' claims that could be checked cheaply against the files (nets, part values, distances): **12 of 12 held** (`graders/claims_checked.txt`).

## Not verified

- **Step 1 was not always blind.** g6 had seen the packs of three of its four boards before writing its step 1; g4 the three findings of steam-powerplant-dcdc3; g1 part of raziz1-bt-speaker. They said so themselves. The count of covered problems is affected, the verdicts are not.
- g4 was cut off by a usage limit with its grades written and resumed for its notes; g6 was held up and resumed.
- Graders judged parts from memory: no datasheets, no schematics, few project pages.
- Only main-list entries were graded. The notes lists, and the stitching vias the tool wrote (80 each on ac-dc-24v-5a, sync-buck-58w and scan2000-ssr), were checked by KiCad only, by no grader.
- KiCad's check compares rules, not function; refilled pours were not checked.
- The raw JSON reports (43 MB, the boards' full geometry) are not in this folder; `scripts/run_reports.py` makes them again.

## Obvious fixes seen, none made

- Decoupling: decide what a supply pin is by more than its name (pin type, what else is on the net, the part's kind); see a capacitor that returns through a small series resistor; do not word every case as fast supply current.
- Connector vias: skip mounting tabs, count plated holes and near pours as existing ground, keep a pad's width from signal pads.
- Hot loop: do not take a small-signal transistor on the switch node for the power switch.
- Plane gap: treat the transformer-to-socket zone of Ethernet as deliberate; take a split power layer as reference when it is the nearest plane.

## Files

`download.tsv` (sha256, size, file version), `reports/` and `reports.tsv`, `kicad/`, `packs/`, `graders/` (each grader's JSON, notes and missed list, `assignment.json`, `summary.md` with the full tables), `scripts/`.
