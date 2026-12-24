# Why graders rate the EMC advisor as only partly helpful

A report for readers who have not followed the project. Date: 24 December 2026. Version tested: `main` at commit `fe01dcc`.

## The short answer

The tool measures copper correctly and no longer damages boards. Its advice is still acted on in only a third of cases, for five reasons, in order of weight:

1. **It does not know what matters.** It applies a geometry rule to every pin and net that fits a name, without knowing whether fast current flows there. More than half of the "minor" verdicts (80 of 149) are a true measurement on something that is not an aggressor.
2. **It does not see what already does the job.** A quarter of the "minor" verdicts (37 of 149) are cases where another capacitor, a plane pair, a pour beside the track or a module's own parts already solve the problem.
3. **When it is right, it often stops at a question.** Of 36 real switching loops it found, the shown text proposed the right change in 15. In the other 21 the grader had to work out the fix alone.
4. **The largest problems on a board are often ones it does not look for,** or looks for and passes over. Graders found 49 must-fix problems on their own; the tool covered 27.
5. **One finding in five is wrong, and the explanation is wrong in more than a third.** A user has to check every entry, which removes most of the time the tool should save.

Thresholds set too strict are not the cause. Only 8 of 149 "minor" verdicts were about a value just past the limit.

## What the tool is and how it was tested

The EMC advisor reads a KiCad board file (`.kicad_pcb`, no schematic) and lists layout findings that matter for electromagnetic compatibility. Each finding has a measured value, an explanation and a proposed fix. At most five go into a main list; the rest are notes. It can also write some fixes into a copy of the board (ground vias, pour changes), which KiCad's own rule check then verifies.

It has eight checks that produced findings here:

| Check | What it looks for |
|---|---|
| decoupling (`edge_decap`) | a chip supply pin with no capacitor nearby |
| plane gap (`return_gap`) | a signal crossing a gap in its reference plane |
| hot loop (`hot_loop`) | the switching current loop of a converter |
| connector | a line leaving the board with no protection part |
| I/O ground (`io_ground`) | ground connection of connectors and protection parts |
| isolation | two circuits that are meant to be apart and come close |
| switch node | oversized switch-node copper |
| via current (`via_current`) | switching current through too few vias |

**The test.** 116 public boards that nobody on the project had looked at, found by search with fixed exclusion rules: converters, motor drivers, class-D amplifiers, FPGA and interface boards, 2 to 10 layers. 115 were read. Four sessions each took a quarter. Grader agents, who saw none of the tool's code or history, judged every main-list finding against the board file:

- **wrong**: the claim or its premise is false
- **minor**: true, but a competent engineer would not change the layout for it
- **worth acting on**: real, with a mechanism, a real aggressor and a measured geometry

They also judged each fix (helps, no effect, harmful) and each explanation (right, wrong). Before reading any finding, each grader wrote down the board's own biggest problems, so that what the tool missed is visible too.

## The numbers

321 main-list findings on 101 boards (14 boards had none).

| Verdict | Findings | Share | Earlier test on 56 other boards |
|---|---|---|---|
| Wrong | 67 | 21 % | 19 % |
| Minor | 149 | 46 % | 49 % |
| Worth acting on | 105 | 33 % | 32 % |
| Harmful fix shown | 14 | 4 % | 12 of 153 (8 %), shown and hidden not split |
| Explanation wrong | 124 | 39 % | not measured |

Writing fixes into boards: 71 boards written, about 2,300 vias, no new KiCad error on any of them. The earlier test had two new errors on one board. This part of the tool works.

By check:

| Check | Findings | Wrong | Minor | Worth acting on | Harmful fix |
|---|---|---|---|---|---|
| decoupling | 131 | 32 | 67 | 32 | 11 |
| plane gap | 76 | 10 | 53 | 13 | 2 |
| hot loop | 66 | 18 | 14 | 34 | 0 |
| connector | 25 | 3 | 5 | 17 | 1 |
| I/O ground | 7 | 2 | 2 | 3 | 0 |
| isolation | 6 | 1 | 1 | 4 | 0 |
| via current | 6 | 1 | 5 | 0 | 0 |
| switch node | 4 | 0 | 2 | 2 | 0 |

Two checks, decoupling and plane gap, produce two thirds of all findings and four fifths of the minor ones. The connector, hot-loop and isolation checks are worth acting on more than half the time.

Per board: 43 of the 101 boards with findings got none worth acting on. 27 got one, 21 got two, 10 got three or four.

How helpful a finding is in the strict sense, "a real problem, and the text tells me the right thing to do":

| | Findings | Share of 321 |
|---|---|---|
| Fix judged "helps" on any true finding | 181 | 56 % |
| Worth acting on, and fix judged "helps" | 98 | 31 % |
| Worth acting on, and the shown text names the right action | 78 | 24 % |

So about one finding in four is fully useful.

## Reason 1: the tool does not know what matters

Every "minor" verdict was read and given the grader's main reason.

| Reason for "minor" | Findings | Mostly in |
|---|---|---|
| The net is slow, static or carries little current | 41 | plane gap (27) |
| The supply pin draws no fast current | 39 | decoupling (39) |
| Something nearby already does the job | 37 | decoupling (15), plane gap (14) |
| The length or area is too small to matter | 14 | plane gap (12) |
| Only just past the tool's limit | 8 | decoupling (6) |
| Says the same as another finding | 5 | decoupling (4) |
| Other | 5 | |

The first two rows are one fault: the tool decides from a name whether something is fast. A pin called VCC gets the full decoupling rule whatever the part is. Graders named the parts where that is pointless: TVS clamp arrays, load switches, reset supervisors, comparators, op-amps, temperature sensors, backup-battery pins, single gates on static lines, sockets.

Examples:

- **rioctrl-controller:** "Nearest decoupling cap for U22.VP is 97.5 mm away." U22 is a clamp array that draws no switching current. The board has 18 of them, each reported separately.
- **artix-dev-board:** four findings for a buffer on the HDMI hot-plug line, which changes state when a cable is plugged in.
- **pd-power-bank-30w:** "DP crosses a gap in its reference plane." The 5.6 mm gap is real, but the line is a charger handshake at DC levels, not USB data.
- **echook-bms-comms:** a net was taken for a clock because a module's pad is named `20_A6_TX5_LRCLK1`. It is the on/off input of a switch.

What separates "worth acting on" in the graders' own words: a named aggressor with numbers. Examples are 48 V at 3.5 A, a 400 V half bridge, a 1.2 MHz boost converter, a transceiver driving a cable, a 5 Gbit/s supply pin. The tool has the geometry and lacks the aggressor.

## Reason 2: it does not see what already does the job

37 findings were true as measured and irrelevant because the problem was already solved:

- **Plug-in modules:** on micromanipulator-control a motor-driver breakout on headers was treated as a bare chip. It carries its own capacitors.
- **Plane-fed packages:** on zynq-a9-mb a DDR3 memory has eleven capacitors within 8 mm on a plane pair. The rule took the farthest of 18 supply balls, 6.6 mm against a 5 mm limit.
- **Return paths the tool does not count:** a ground pour beside the track on the same layer, a second solid plane, a decoupled supply under the track (14 plane-gap findings).

The rule is per pin and per track. The engineer's question is per rail and per region.

## Reason 3: right, but no action

Of the 105 findings worth acting on, the grader said the shown text was the right action in 78.

| What was found | Findings | Text names the right action |
|---|---|---|
| A real switching loop | 36 | 15 |
| A chip with no capacitor near it | 32 | 28 |
| An unprotected connector to the outside | 17 | 17 |
| A fast signal over a gap | 8 | 6 |
| A missing plane | 5 | 5 |
| Isolation distance | 4 | 4 |
| Connector ground | 3 | 3 |

The hot-loop check is the weak one here, and deliberately: it asks "is this the path?" before it advises, because its guess at the loop is often wrong (18 of 66). When the guess was right, graders named the change themselves, often a simple one. On three boards it was "turn the catch diode so that its anode lands at the capacitor's ground".

The connector check shows the opposite: 17 of 17. Its premise is easy to verify from the board (a USB port with no clamp part on the line), and the action is unambiguous.

## Reason 4: the biggest problems are elsewhere

Graders listed each board's own problems before reading the findings.

| | Problems | Covered by a finding |
|---|---|---|
| Must-fix | 49 | 27 |
| Worth fixing | 133 | 53 |

About 100 distinct problems had no finding. By kind:

| Kind | Uncovered | Of these must-fix | An EMC problem? |
|---|---|---|---|
| Ground return or split ground | 24 | 3 | yes |
| Switching loop layout | 19 | 4 | yes |
| Input or bulk capacitor missing or far | 14 | 5 | yes |
| ESD or protection | 13 | 0 | yes |
| Clearance at high voltage | 11 | 5 | mostly no |
| Power track too thin | 9 | 5 | no |
| Manufacturability | 6 | 1 | no |
| Not routed or not connected | 5 | 5 | no |
| Other | 10 | 2 | mixed |

Two different things are in this table.

**EMC problems inside the tool's own territory that it passed over** (about 70). These hurt most, because the checks exist:

- **Wrong loop chosen:** on llc-1200w-v4 the "longest switching loop" was a 52 kHz auxiliary regulator. The 400 V half bridge with a loop of about 138 mm was not read.
- **No capacitor at all:** on hvgene the push-pull stage has no capacitor on its supply. On sync-buck-58w the only input capacitor is an electrolytic behind a 0.51 Ω resistor. The decoupling check measures distance to chip supply pins; a power stage made of discrete transistors has none.
- **Ground that is not a plane:** on am32-esc-natsumi the bridge's ground layer is cut into four islands by 236 track segments. On raziz1-bt-speaker the ground net has no vias at all.
- **Signals over a split power layer:** eight cases. The gap check reports small gaps in ground and ranks these below them or not at all.

**Problems that are not EMC** (about 30, but more than half of the missed must-fix ones): whole power paths on 0.2 mm track, 0.5 mm gaps at 400 V, supply rails that do not reach the chip, a board that is not routed at all. An engineer who is told "five EMC findings" on a board whose motor current runs through a 0.2 mm track will not rate the tool as helpful, whatever the five findings say.

## Reason 5: trust

67 findings were wrong and 124 explanations were wrong. Sources, most frequent first:

- **A role taken from a name.** A pin called `VIOUT` or a net called `M39_5V` becomes a supply. A sense input, a backup-battery pin and a converter's switch output were each asked for a capacitor. The last would have put 100 nF on a switch node.
- **A wrong part in the loop.** A small driver transistor taken for the power switch, isolators taken for motor drivers, parts that are not fitted.
- **Boards that are not finished.** Five findings measured parts parked beside an unrouted board. The tool does not say that a board is unrouted.
- **A capacitor behind a series choke not seen,** with a placeholder of "99.0 mm" printed as if it were a measurement.

When graders re-measured a distance, the tool's number was right. The faults are in what the tool believes a part or net is, not in its geometry.

## What is being done now

A repair round is running, one check each, with the 374 graded entries as fixed test cases so that no new blind round is needed for every change:

- decoupling: a name alone no longer makes a supply; capacitors behind a series part are seen; pins that draw no fast current become notes
- hot loop: a part is a switch only on evidence from the board; otherwise the tool asks or stays silent
- plane gap: the main list keeps only the kind a grader acted on
- connector vias and ESD places: none at mounting tabs or beside an existing via; none without a place
- the tool says when a board is not routed

These address reasons 1, 2 and 5 in part. They will reduce wrong and minor findings. They do not raise the number of findings worth acting on, and they do not touch reasons 3 and 4.

## Questions for the think tank

1. **Where should knowledge of "what is fast here" come from?** The board file has part values and pin names, no schematic and no datasheets. Options seen so far: more evidence from the board itself (what hangs on a net), a part library with typical currents and edge rates, asking the user two or three questions up front, or reading the schematic. Each "minor" verdict in reason 1 is a case to test an answer against.
2. **Should the unit of a finding be the rail and the region, not the pin and the track?** "No capacitor on the slot side of the 3.3 V rail, 18 clamp arrays share it" was the form a grader asked for, in place of 18 entries.
3. **Should the tool start from the board's power stage?** Graders begin with "where does the big current switch, and where does it return". The tool begins with a list of checks. The best-rated findings and the worst misses are both about the power stage.
4. **How much should the tool say when it is unsure?** Questions protect against harmful advice (of 29 fixes held back behind a question, 2 were harmful) but leave 21 real loops without an action.
5. **Is "EMC only" the right scope?** Half of the missed must-fix problems are current capacity, clearance and connectivity. A short "this board is not ready for an EMC review, because…" may be worth more than five findings.
6. **What is the right measure of success?** The share of findings worth acting on has not moved in two tests (32 %, 33 %). Candidates: must-fix problems covered (now 27 of 49), boards with at least one fully useful finding (now 58 of 101 with one worth acting on), or findings a second grader confirms.

## Limits of this evidence

- Graders are AI agents working from the board file, without schematics or datasheets. Part behaviour is judged from memory.
- "Worth acting on" is the softest verdict. Where two graders judged the same finding (78 cases), they gave the same verdict in 65. Of 29 first called worth acting on, the second grader agreed on 22.
- The step "write the board's problems before reading the findings" was not fully blind. In all four parts some graders could see finding titles first. This affects the missed-problem lists, not the verdicts.
- The four sessions that ran the rounds had each written part of the tool. They graded nothing, and spot checks of graders' factual claims held in 72 of 74 cases.
- The reasons for "minor" and the kinds of missed problems were classified by one agent reading every note. Six cases quoted here were checked against the graders' notes and held; 30 of 388 classifications were marked as fitting two classes about equally.
- 14 boards had no main-list finding and are not in the per-board counts.

## Where the data is

All in this repository under `blind-results/`:

- `cases.json`: every graded entry, what the tool said and the grader's verdict and note
- `missed.json`: the problems graders found themselves
- `classification/`: the reason for each "minor" verdict (`A.json`), what made each finding worth acting on (`B.json`), the kind of each uncovered problem (`C.json`), with examples in `SUMMARY.md`
- `part-1/` to `part-4/`: each round's report, grader files, tool output and KiCad results
- `cloud/blind/boards.tsv`: the boards, with links; `cloud/blind/grading-instructions.md`: the graders' brief
