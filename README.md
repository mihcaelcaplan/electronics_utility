# EMC routing advisor

A local web view that opens a KiCad board and shows a short, ranked list of EMC layout problems on the board itself. It runs only on this Mac and binds to `127.0.0.1`; the board file never leaves the machine. Two things do send text about a board out, and only when you start them: the AI review sends net names, part names and values, coordinates, measurements and, if it asks for one, pictures of parts of the board to Anthropic, after you agreed to that for this board; and if you connect an agent (below), the text its tools return, exact coordinates and net names included, goes to that agent's model provider.

This branch opens on the AI review. The tool without it is on `main`; both can lie side by side: `git worktree add ../emc-ai claude/wonderful-brahmagupta-07efbp`.

> **Not a safety check.** The tool does not check creepage or clearance between mains or high voltage and the parts people can touch, and it does not reliably notice when two circuits must stay isolated. It now names places where the copper of two circuits that look isolated comes close, and adds nothing within 8 mm of the other circuit (our own choice, not a safe distance). On at least one of our test boards it still misses the barrier, and on others it only calls it possible. On boards with mains, high voltage or an isolation barrier, check the spacing yourself against the standard that applies, and accept no fix near the barrier without doing so.

It reviews a board, lets you correct what it assumed, and offers fixes. Reviewing never touches the board. Only applying a batch writes to it, and only additively, with a restore point.

## The page

The board picture stays; beside it are five tabs, one per kind of work. Their counts are amber where something needs you, red for something failed or under the fab's limits, dashed for "not checked", grey for a plain number.

- **Problems**: what changed since the last save, the main list, the less important ones. A click opens a problem's own page: its number, one next step, the rest folded; Previous, Next and back to the list.
- **Hot loops**: confirm, correct or draw the switched-current paths.
- **Changes**: what waits for you, accepted fixes and nudged traces ready to write, capacitors that were added, every write with Roll back.
- **Setup**: open questions, net roles, stackup, outside world, parts, fab, notes about the file.
- **Order**: the board against the fab's limits, the Gerbers as a zip, the way to JLCDFM. Nothing is uploaded: you drag the zip there, and that hands the design to JLCPCB.

The line under the header is always there: left, what was last seen in KiCad, with the button that goes there; right, what the page waits for. A link from a problem to another tab leaves "Back to the problem". `?` lists the keys. Under 860 px the picture goes above the tabs.

## Run it

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
(cd web && npm install && npm run build)      # Node 20+ (nvm use 24)
.venv/bin/python -m emc_advisor serve path/to/your/board
```

Then open http://127.0.0.1:8765. A text report without the web view:

```bash
.venv/bin/python -m emc_advisor report path/to/your/board --all
```

For frontend work, run `npm run dev` in `web/` (Vite on :5173, which proxies `/api` to :8765). The server answers only as `127.0.0.1`, `localhost` or `[::1]` on its own port, and refuses changes asked for by any other web page. Scripts that send no `Origin` work as they are.

## The AI review

The tab **Review**, first on the page. The checks and measurements run on this computer; Claude works out what the board is for, asks for what it needs to know, and hands in what it would change: up to eight findings, those that must be fixed first.

1. **The brief.** A few thousand characters instead of the file: what is on each layer, the power parts with the net on each pin, every supply with its widths and its capacitors, connectors, what is not joined, and the findings of the rule checks.
2. **Questions.** One tool, `measure`, takes many short lines at once: `rail: +BATT`, `loop: C3.1 Q1.5 Q1.3 C3.2`, `neck: U1.3 C1.1`, `gap: VIN | *`, `under: USB_DP`, `at: 31,12,5`, `area: In2.Cu,100,25,160,45`, `like: R12` (parts in the same position elsewhere), `close: HV+` (what comes nearest to a net). It can also ask for a picture of a part of the board.
3. **The review.** Each finding names parts and nets that exist, cites the answers it rests on, and says what to do. A number in mm, mm² or % that no cited answer holds is sent back; one that stays is marked **Not measured** on the page. So is a place in the advice, written as a point or as a rectangle, that no cited answer looked at. Every finding in the main list of the rule checks is either taken up or set aside with a reason.
4. **The rule checks.** Then Claude goes through every finding of the rule checks it did not take over, also those ranked low, and says *would look* or *would skip*, with the reason. It decides nothing: in the tab Rule checks each finding carries its word, what it would skip goes into a group at the end of the main list, from which you can move it back up, and what it would look at comes right after the main list. Its word on borderline findings can differ from one review to the next. After you save the board, its word is marked as older and moves nothing.
5. **The drawings.** Last, it draws each of its findings: the problem as it is, and the change. It names parts, pins and nets, and the geometry is worked out here, so it cannot show copper that is not there; what lies in the way of new copper is said beside the picture. It sees its own pictures and corrects them. They are sketches: KiCad has not checked them, and they cannot be written to the board.

The review is on the page as soon as it is handed in; if steps 4 or 5 fail or are stopped, it stays. All of it counts towards the same limit. **Not doing this…** on a finding asks for a reason, and waives the findings of the rule checks behind it with the same reason; a finding whose rule findings you waived counts as decided too.

It cannot write to a board. Where a finding is also one of the rule checks, a link leads there, to its drawn fix if it has one. It judges EMC, current, clearance, connection and manufacturing. An AI wrote it: it can be wrong, and an empty list is no approval.

Install it with `.venv/bin/pip install -e '.[ai]'`, and sign in on the page, or before starting the advisor:

```
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

A key typed into the page is kept in memory until the advisor is closed. A review is billed to that Claude Console account and stops at $3; the page shows what it cost. The default model needs an account with 30-day data retention. If it declines a request, Anthropic's fallback answers with another model. The result is kept beside the board in `<board>.emc-review.json`, with every question and its answer under `log`, also those of a review that failed.

In a terminal: `emc_advisor review BOARD`. `--brief` prints what Claude would be told and `--ask "rail: VIN"` what it would be answered; both cost nothing and send nothing.

### Tests

The tab **Tests** is there in a checkout of this repository, which holds the graded boards of the blind rounds. For the open board it shows Claude's findings, the problems the graders named themselves, and the graded rule checks; a click shows the place. You mark each of Claude's findings (worth acting on, minor, wrong) and which of the graders' problems it is. The table compares both tools, only on boards you marked to the end.

```
.venv/bin/python cloud/blind/review_graded.py --fetch-only     # fetches the graded boards
.venv/bin/python cloud/blind/review_graded.py --most-usd 25    # reviews 20 of them; costs money
```

Reviews and marks are in `review-results/`.

To try a change to the review or to the drawings on the graded boards, with Claude Code on a Claude subscription instead of the API (`claude auth login --claudeai`):

```
.venv/bin/python cloud/blind/tune.py run NAME --reps 3          # what the graders found, and how much of it the review finds
.venv/bin/python cloud/blind/tune.py compare OLD NEW
.venv/bin/python cloud/blind/grade.py run NAME                    # two graders judge, blind, the findings of a trial that nobody has graded
.venv/bin/python cloud/blind/fresh.py run NAME BOARDS.json        # boards nobody chose for the tool: one review each, graded blind
.venv/bin/python cloud/blind/tune_draw.py run NAME --from base  # does somebody who sees only the pictures understand the finding?
.venv/bin/python cloud/blind/tune_draw.py compare OLD NEW
```

`compare` says when a difference cannot be told from chance.

## What it does

- **Board view.** Copper layers, zone fills, pads, vias and the outline, drawn from the file. You can toggle layers (the eye) or focus one (click its name), zoom with the wheel, pan by dragging, and double-click to fit.
- **Since your last save** (the strip above the findings): what got worse, is new, got better or is gone, by check, with the value before and after and the limit. It comes with the re-analysis and stays until the next save.
  - Click a row: the board goes there; click again for the finding's text. A coloured edge marks what is worse or new among the ten highest-ranked findings.
  - **Never read as fixed:** a finding its check can no longer look at is "no longer checked". While a zone fill is older than your edit, changes on planes and pours wait for the refill (`B` in KiCad, save), and the next save is compared with the last one whose fills were good.
  - **Ignored:** a change under 5 % that is also under 0.1 of the unit; for areas, under 5 % alone. They are counted.
  - **Compare with** the last save, the board as it was opened, a version you keep, one of KiCad's own zip backups beside the board, a git commit, or another file. These are only read. Backups, commits and files are analysed first, in the background, as is any version after a setup answer: only copper is compared, never answers.
  - The page title says "2 worse · board" until you have seen the strip for three seconds. No sound, no notification. Earlier saves are kept in memory, so a restarted server starts without one.
- **By net** (`c`, or the switch after the layers): colours the copper by net instead of by layer, on white. Ground is pale green, each supply has its own colour, everything else is grey; the key names them. When a board has more supplies than colours, the smallest share one and the key says how many. Which net is a supply comes from the net roles, so a wrong role shows as a wrong colour: correct it in Setup. The loop screen, nudging and plane pieces keep the dark picture.
- **Plane pieces** (`g`, or the button beside a layer): colours the ground and power pours of the active layer by what is joined *on that layer*, by the fill, tracks, pads and via rings of the same net. A map, not a finding: it does not say whether a layer is any good.
  - Each piece shows its **ties**: vias and plated pads that touch it and also touch other copper of the net on another layer. One tie or none: dashed outline. Point at a piece for its area, share, ties (ringed) and the parts that join its net to another.
  - A joint through a single ring (a mounting hole, a header pin) is thin; pointing at a piece names the pads and vias that hold parts of it together. KiCad's option to remove unused rings is not read, so a ring that is missing on a layer is taken to be there. Pieces under 5 mm² (own choice) stay grey and are only counted. A net with an unfilled zone on the layer says "not filled" and is not counted.
  - "Reference planes and roles" has the counts per layer. They are worked out after the page is drawn, so they do not slow the analysis.
- **What the result rests on.** Errors about the input stand above the problems; warnings and what was left out are in Setup, and a line above the problems counts them. The line beside "Look at these first" counts the checks that ran, ran in part or were withheld, and opens to the reasons. An empty list says what was checked and what was not; it is not an approval.
- **Older files.** A KiCad 5 board is refused, with the reason. KiCad 6 and 7 boards can be written to: KiCad 9 reads the result, but the new vias, tracks and group are in KiCad 8's syntax, so KiCad 6 or 7 may no longer open the file. The batch says so; write to a copy if you still use one of those.
- **Twelve checks**, ranked (the page counts board edge and decoupling apart, so it says thirteen): (1) a fast trace over a gap in its reference plane, (2) switching hot-loop area, (3) a layer change with no ground via within 1.5 mm, (4) filter and protection parts at cable connectors: missing, or a clamp far from the connector that stands at nothing else, (5) switch-node copper area and nearby sensitive nets, (6) fast nets near the board or plane edge, and decoupling distance, (7) ground pads of cable connectors, protection parts and filter capacitors far from a ground via (not the soldering tabs of a connector without a metal shell, not capacitors from 2.2 µF up on a signal line, not clamps behind series resistors of 100 ohm or more, and not a pad that reaches a via of its ground within 1.5 mm of its own copper, or several that together do as much; for a shell only a near one counts, for a clamp on a signal line one has to be within 2 mm; the ground pad of a connector is also left alone where its pour leads to a via or a plated hole within 3 mm), (8) overlapping ground pours with no via nearby, (9) switching or motor current that has to change layer through one via, or through fewer vias than the track into them has copper for (`via_current.py`). The tool does not know the current: it speaks only where a transistor, a shunt below 0.25 ohm or a wider track says it is large, and it never says a via is overloaded. The plating in the hole is taken as 20 µm, (10) pins that no copper joins to the rest of their net, and large pads under a part (from 5 mm²) that have no net, (11) copper of two nets that touches, or is less than 0.075 mm apart, (12) two supply labels on the silkscreen that stand at each other's pins (`printed.py`). The last three come first in the list, since such a board does not work as drawn. (10) and (11) (`joins.py`) say nothing about a board that is still being routed, nor about test points and parts that are not fitted. More than 12 places under 0.075 mm count as the board's own rule and go to the notes. A pour that is older than the tracks through it is not called a short: a warning says to refill it (press B in KiCad) and save.
- **Ranking.** Score = check weight × severity × aggressor (role speed) × input confidence. Scores order the list and never predict a compliance result.
- **Main list and Notes.** At most five findings are in the numbered main list, each with the reason it is there. Everything else is "less important": one button per type with its count. Findings with one cause are one entry that names its members and highlights all of them; pick a member to see it alone. Skip and Waive act on the whole entry. What is wrong at one connector (protection or filter, ground vias) is also one entry, at the rank of its most important part: its parts keep their ids, each has a tick box, and one accept takes the rest. Hot loops, planes and fast lines stay on their own. An empty main list says so, next to what was not checked: it is not an approval.
- **Check 1 in detail.** A trace's centreline and both its edges are tested against the ground and power copper on its reference layer(s), so a trace whose edge hangs over a plane edge or a slot counts too (0.02 mm allowed for fill rounding). Holes are ignored only if they are antipad-sized: under 4 mm² *and* no longer than 1.5 mm. A thin slot or a row of merged antipads is a gap even when its area is small. A fast net that runs at least 1 mm over each of two different ground or power nets with no net in common (GND then 5V, on one layer or across a layer change) is reported as a **reference change**, even where no gap is crossed: its return current can only jump planes through a capacitor. It is ranked like a 2 mm gap and marked where it changes.
- **Which gaps reach the main list.** In blind rounds on 115 public boards, graders would have changed the board for 13 of 76 gap findings. What set those apart is now the rule. In the main list: a board or layer with fast lines and no plane at all, a clock or fast bus (memory, QSPI, LVDS) over a slot, a gate drive with little ground under it, and fast lines laid across a split supply layer, which is one entry per layer however narrow the slit. Among the notes, each with its reason: lines that are seldom fast (SPI, USB with no sign of more than 12 Mbit/s, an audio word clock, crystal leads, pairs at a network transformer), lines that only their name calls fast, a plane 0.8 mm or more away with most of the line covered, ground close on both sides, and a supply track right under the line. Tell the tool a net's role and this guess about the line no longer applies. An inner line with ground on its other side has no gap. Nothing is said about the cable side of a network transformer, or on a board with no ground net (`line_speed.py`, `split_planes.py`, `under_line.py`).
- **Inputs shown honestly.** The summary shows the stackup status (missing, placeholder, default materials, or set), the inferred reference planes, the guessed net roles, and the assumed cable connectors. Every finding lists its assumptions.
- **Staying in sync.** The page checks the file every 2 s. When KiCad saves, it re-analyses automatically, or flags the change if that is off (**Details** in the line under the header). Unsaved edits in KiCad are not visible. Its dot is green only while the server confirms that the page matches the file and KiCad has this board open. It says so when the file has changed, when it cannot be read (what you see is then the last version that could), and when the server does not answer.
- **Queued moves survive a save.** Each one is checked against the new board. If its trace, via or pour is still as it was, the move is kept and goes through KiCad's DRC again; otherwise it is dropped, and a notice names it and says why. Queued moves are kept in the server's memory: restarting it loses them.
- **Two windows.** The server has one board open at a time. If another window opens a different board, this one stops and asks which board to show. Moves and skips wait for their board.
- **Show in KiCad.** Selects the finding's items in the running PCB editor over the IPC API (kicad-python). This needs Preferences › Plugins › *Enable KiCad API* and the same board open. Selecting and zooming were confirmed on KiCad 9.0.1. That version has no lookup-by-id call, so the advisor lists the board's items and matches their ids instead (about 0.6 s on a mid-size board).

## Questions

At most three questions stand in Setup, or on the problem they are about (the loop question); a line above the problems says how many could change the list. Each says what depends on it, and always takes "Not sure". They are looked for in the background after each analysis (up to 15 s), and nothing waits for them except a fix that would be wrong without the answer: that fix names its question. After an answer the page says what changed; every answer can be taken back under "Your answers". Answers are in `<board>.emc-advisor.json` (`asked`). The agent's tools cannot answer. While a question is shown, the warning or guess it is about is not repeated above it; after "Not sure" the warning is back. The search stops as soon as the board is saved again.

## Stitching capacitors

Pick a capacitor under **Fix parts**. A finding that wants one then offers **Look for a place**, and **Add capacitor** where there is a legal one: a dashed mark and the new vias show where. It is added to the board and the schematic once KiCad has checked it on a copy; until it is being written, **Stop** ends it. Where there is no place, the card says what is in the way. A capacitor between two supplies is never offered with the others and has its own, quieter button, which first shows its spot and what gets worse; **Add capacitor** then adds it.

The symbol goes on the first sheet that has both nets by name and room for it; where no sheet has room, that is said before a place is offered. It never goes on a sheet that is used several times, because it would then exist several times. If you paste it on such a sheet, the page says so and offers to move it. Only capacitors that can be put into board and schematic are offered.

If the schematic is open in KiCad, its symbols wait: close the schematic and they are added, or press **Copy**, paste them on the sheet that is named, and save. Both ways stand side by side on the page of the problem and in the tab Changes, which also shows what is missing and **Take out**. If KiCad has unsaved changes on the board, your click on **Add capacitor** (or **Take out**) makes KiCad save them first and then goes on by itself. It stops, writes nothing and says what changed only if that save changed what you were shown. Without a click of yours the advisor never saves the board in KiCad.

A capacitor's vias and pads take copper from the planes. The advisor compares the findings with and without it, and looks for another spot if one becomes new or worse. If it finds none, the offer says what gets worse before you add it, for example "LRCK then crosses a 0.25 mm gap in its plane". If KiCad turns down the spot you saw and the next one makes something worse, nothing is added and the new spot is shown first. These capacitors are not part of the batch.

## Claude on the page

An agent connected over MCP can show things here: a finding, loop, part, net, point or area, a tab, layers, the drawn fix, what the last save changed. The view goes there by itself, with a line that says what and why, and **Back** returns to the view you had. It never does while you are busy (moved, zoomed, clicked or typed in the last 4 seconds, or a move, the loop screen, a setup step, the tab Changes or a dialog is open, or capacitors or Gerbers are being made): then only the line with **Show** appears. **Claude may show things** at the top turns the following off. For 1.2 seconds after the view moved by itself, shortcuts and clicks in the panel do nothing, so a key meant for one finding never lands on another. With several tabs, the one you used last follows. While nobody can see the page (hidden or covered), the newest command waits up to 10 minutes and is shown when the page is back in view. All of it is showing only: nothing is accepted, answered, moved or written.

## Hot loops

The tab **Hot loops** (`l`) lists the loop of every power stage the advisor recognises, the small ones too. What needs you comes first: a loop that changed since your answer, one the tool is unsure about, one over the limit, then the rest. Switching parts whose loop the tool cannot tell are counted at the top, because the list does not cover them: draw their loop, or say that they have none.

- **Confirm** (`Enter`) says that the drawn path is the one the switched current takes. It says nothing about whether the loop is small enough. The next loop opens by itself; the findings are worked out again in the background, once for several answers.
- **Correct** it: click a step, on the board or in the panel, then one of the offered parts, any pad, or type a pad (`C12.1`). Where the tool sees a second reading of the whole loop, it is a button beside Confirm. A change is measured at once and saved only when you say so.
- **Draw** it (`d`): click the pads in order. A pad that does not join is refused with the reason. `u` undoes the last pad, `Esc` leaves without saving.
- **Not a hot loop** (`x`) sets it aside, where you can bring it back.
- **Along the copper**: how far the current has to run on the traces and pours, with the way drawn thin, where that is clearly longer than straight between the pads. It is extra information: no limit uses it. There is no number where a ground plane carries the return.
- **Next step**: a loop over its limit gets one: move a part, add a capacitor, or a plain no with the reason. The loop now and then is drawn at the same scale. For a capacitor, confirm the path first; then you pick the part, **Look for a place** shows it, and **Add capacitor** writes it.
- **Its length is fine, leave it**: nothing is asked about the loop, and it leaves the main list, until it is more than 0.5 mm longer. This is not a check result.
- On the board: the path is solid blue, its ground return dashed violet, the same loop through the next larger capacitor dotted white. If no capacitor is near, the way to the nearest is drawn as a gap.
- **Try a move** (`m`): drag a part, or use the arrow keys (0.1 mm, `Shift` 0.5 mm) and `r` to turn it. Path length follows at once; area, overlaps the choice of capacitor, and whether the loop got smaller, larger or mixed (one number up, the other down) when the server has answered. Nothing is written. `n` keeps the result as a line of text on the loop.

Lengths and areas are of straight lines between pad centres. For a path that crosses itself the area is that of its outer outline, and the table says so.

Your answers are in `<board>.emc-advisor.json` (`loops`, `loop_notes`, `loops_left`). If a part of a confirmed loop is moved to another net, marked as not fitted or removed, the loop asks for another look.

## Confirming the board

The tab Setup says how much rests on guesses. A guess that matters for the main list is counted on the tab; a question of safety such as possible isolation also stands above the problems. It leads to a three-step setup. Each step is pre-filled with the tool's best guess:

1. **Net roles.** A review table grouped by role, with the lowest-confidence guesses first. Click a net to see it on the board, change its role, or confirm a whole group.
2. **Stackup.** Pick a fab preset (JLCPCB 2/4/6 layer, OSH Park 2/4/6 layer), confirm that the board's own stackup is real, or enter the dielectrics. Presets use only numbers stated on the fab's pages, and each one names its source and the date it was read. The preset whose thicknesses match the board is suggested. While the board has a placeholder or missing stackup, the plane-edge measure, which depends on height, is withheld.
3. **Outside world.** Mark which connectors carry cables, either in the list or on the board: press **M** or a number key (1 cable, 2 board-to-board, 3 no cable), then click near any hole. The pointer snaps to the nearest candidate. Then set the enclosure (none or plastic, or metal) and rough edge times per role.

The card also has **Fix parts** (step 4) and **Fab rules** (step 5), both described below.

Answers are saved next to the board in `<board>.emc-advisor.json`; commit it with the project if you want them shared. If it comes back broken (a merge conflict, say), the board opens without it and the page says so. The first thing saved after that starts a new file; the old one stays beside it as `<board>.emc-advisor.kept-<time>.json`, and the page names it until you move it away. Confirmed answers raise each finding's confidence. Edge times scale the aggressor weight, cable marks decide where the connector checks apply, and a metal enclosure weights the connector findings up and the rest down.

## Fixes, decisions and the batch

Four kinds of fix are offered (more in the next section); the first is **ground return vias** next to signal vias that change layer (check 3). A finding with a fix shows a **fix ready** tag; when you open it, the proposed vias are drawn on the board in green. **b** toggles before and after, and the card shows the metric before and after.

- **Planning.** For each signal via, the planner looks for the nearest spot within 1.5 mm (2.5 mm at most, and then it says so) where a via fits:
  - inside the board with the edge clearance, and outside keepouts;
  - not under an opening of the solder mask that is no pad's: a text, a shape or a zone drawn on a mask layer. A ring there would lie bare in the middle of it. The same holds for a new track and for the pads of a new capacitor, on their side of the board;
  - clear of other nets' copper and of every pad on every layer (no via-in-pad), by the board's and the net classes' clearances and by a clearance set on one pad or footprint. Clearances that only a custom rule of the project sets are not known here: KiCad's check finds those;
  - its hole at the hole-to-hole distance from every other hole;
  - its centre in ground copper on the planes the signal references.

  It uses the board's own usual ground via size, falling back to a smaller size the board already uses. Clearances come from the `.kicad_pro` design rules, never below 0.2 mm. With a fab picked, each limit is the stricter of the project's and the fab's.
- **The rules as the gate.** In the background, every proposal is written into a temporary copy of the board and run through `kicad-cli pcb drc` with the project's rules, and, with a fab picked, against that fab's published rules (see "Fab rules"). A proposal that breaks one is moved to its next-best spot, or dropped; the card can list what the earlier spots broke. A fix can only be accepted once it has passed everything it was held against.
  - **Passed means passed together.** All the fixes on offer are checked on one board. When one is replaced, dragged, taken back from a waiver or gets another variant, they are all checked again, since a new via can break a rule only next to a fix that had passed. After four rounds in which something breaks a rule, what still fails is set aside and the rest is checked without it. A variant that is not chosen has not been checked; choosing it starts its check. When a stitching fix goes on without the spots where KiCad rejected every via tried, its line says how many are left out and what KiCad said last, and the check line counts them.
  - **Nothing is blamed from afar.** KiCad's new error may name none of the new copper: a pad loses a spoke because a via joined up the pour around it. The addition within 3 mm of it is replaced. If there is none, or the same error comes back, parts of the set are tried until the cause is found (at most 30 more KiCad runs per check). If the replacement causes the same error again, the piece of copper it sat in is left alone (or 1.5 mm around it); when no spot is left, that one via is left out, the fix says so, and the rest is checked together. If the runs are used up, nothing is passed.
  - **A distance KiCad asked for is kept from then on.** When KiCad rejects a via for a clearance, it says how far apart it wants the via and the item it names: by a custom rule of the project, which the planner cannot read, or by a clearance set on the item. The next plan keeps vias of that net that far from all copper of the item's net on those layers, where before it tried a step further away, round after round. This follows what the project's rules ask for and says nothing more about whether a distance is enough.
  - **What counts as a new error.** One that names something just written, always. Any other only if the board had no such error before: of the same kind, on the same items, no nearer to its limit. Each old error answers for one only, so where there was one and are now three alike, two are new. KiCad reports copper under a mask opening that way: with the opening and a track that lay there before, once more per via, never naming the via. Such an error is held against what was put under an opening, not against whatever is near.
  - **Open connections the board already had** count against no fix, whatever KiCad now names as their ends. They do if there are more of them than before. And on every net, a cut or move after which pads, vias or traces that were joined no longer are is refused, whatever KiCad lists: this is compared on the copper itself, also where the project tells KiCad to ignore open connections.
  - **Stop** beside the check line ends KiCad's run, also while a batch is being checked before it is written (nothing is written then). The line shows the time so far and roughly how long it takes. After **Stop** nothing is checked until you press **Check again**, place a via, choose a variant or queue a move yourself, or the board, the fab or the project's rules change. A save, another fab or another board ends a running check by itself. So does closing the advisor (Ctrl+C, SIGTERM, a closed terminal tab). After a crash, the next start ends the KiCad checks that were left behind, and only those.
- **"Could not be checked" is not a pass.** It has its own look (dashed), says why, and offers *Check again*. Such a fix cannot be accepted, and such a move is checked once more, together with the whole batch, before anything is written; if that check cannot be made either, nothing is written. It happens when:
  - a custom rule of the project cannot be relied on: KiCad drops it or never applies it, without a word, if it names a property, function or layer that does not exist, or has no constraint, or a clearance without a `min`. The rule is named. One bad rule is enough, because nobody can tell what it was meant to catch;
  - KiCad's report on a creepage rule does not say which nets it is about, or how far apart they must be;
  - the board already breaks a rule in so many places that KiCad stops listing them (199 of a kind, 499 for clearance), so a new one could go unseen;
  - KiCad is missing, too old for the file, crashed, or did not finish: you stopped it, or it reached its time limit (10 minutes for a small board, up to 2 hours for a very large one). Most boards take under 20 s; some take KiCad minutes, and the file does not tell which.
- **Creepage rules.** KiCad can take minutes and several GB of memory for them, so only one such check runs at a time, and spots are searched for without the rule; nothing passes before a run with every rule. KiCad lists only the shortest path of two nets. Where it lists one, new and moved copper on those nets must keep the distance in a straight line itself. With several creepage rules the strictest counts there. So a good fix can be refused, for example where a slot makes the path long enough.
- **What else it sees.** An old violation that a move or a pour cut makes worse counts as new. A pour's distance to the board edge is measured here, because KiCad 9.0.1 does not check it. An edge rule with a condition is held against every pour, whatever the condition says.
- **Decide.**
  - **Accept** (`a`) adds the fix to the batch; accepted vias stay drawn on the board.
  - **Skip** (`x`) hides the finding for now. It survives a save, and ends when you restore it (end of the list) or restart the advisor.
  - **Waive** (`w`) needs a short reason; waivers are kept in the project file and listed under the findings for design review. Taken back, a finding gets its place in the list and its fix again at once; if it was waived before the board was last read, the board is analysed again for that.
- **Apply the batch.** The whole batch is checked again, all together; a fix that clashes is held back, and a move that does stops the write. The record a roll back needs is saved before the board is touched. Then it is written in one go:
  - **to the board**, after a restore point is saved in `<board>-emc-restore/`. If KiCad's PCB editor has this board open, the advisor first asks KiCad to save (if that changes the file, nothing is written: the board is re-analysed and you check again), then writes, then has KiCad reload the file and save it once in its own format. If the reload fails, the write is undone. If KiCad has the board open but its API is not reachable, the write is refused, because KiCad would not see the change and could save over it.
  - **or to a copy**, `<board>-emc.kicad_pcb`, with the project file beside it. The board is unchanged and the batch stays, ready to be written to it. If that copy exists already, the page asks before replacing it.

  New vias are added as text before the board's closing parenthesis, wrapped in a group named `emc-advisor <date time>`; the rest of the file stays byte-identical. Refill zones in KiCad (B) after applying.
- **Roll back.** Removes a batch's vias, tracks and group by uuid and puts back any zone outline or moved segment it changed, so later edits to the board are kept (an item you have edited again since is left alone). If a moved segment was edited again, the batch's zone edits stay too (old fill would overlap it), and the rollback is reported as partial with what was left.
- **Safety.** Right before writing into a board open in KiCad, KiCad saves once more; if that changed the file (you edited during the DRC), nothing is written. Every DRC run carries a sentinel rule that must fire, on a trace of its own beside the board; if it does not, or the run times out, nothing is marked as passed.
- **Refill zones in KiCad** (tab Changes, when KiCad has the board open): KiCad refills every zone and saves; the advisor re-reads the board.
- **If KiCad says it is busy:** KiCad 9 refuses API calls while an item is selected with its edit handles showing (a zone, say) or a tool is running. Press Esc in the PCB editor. If you closed the PCB editor window, KiCad keeps the board loaded out of sight; open the PCB editor again from the project window. The advisor waits up to 8 s for KiCad before giving up, and allows a save or reload 60 s. Every batch is recorded in the project file with its before and after metrics.

## More fixes

| Fix | Check | What it does |
|---|---|---|
| Return vias | 3, a layer change with no ground via | a ground via within 1.5 mm, else 2.5 mm. Another net's pour gives way only if no spot is free, and only where it keeps a way at least 1 mm wide, and half as wide as before or 3 mm (so 7 mm may become 3 mm), or where no way gets narrower; copper that leads nowhere needs none. Near these limits the width is known to about 6 % (0.02 mm under 0.3 mm): a way under 1 mm may lose that much unseen. Ways under 0.25 mm are not measured. The rule holds for all proposed fixes together, against the board as saved: accept as many as you like. The stated widths are "at least", in coarser steps, and count all proposed fixes as made; each is a way that leads somewhere, not just a wide patch. Otherwise the next spot within 1.5 mm is tried, then no cut is made and the reason is given. The fix says how wide a way the pour keeps |
| I/O ground vias | 7, connector, TVS/ESD part or filter capacitor at a connector with a far ground | a GND via within 1 mm of each of its ground pads, with a short track when no pour joins them. Pads close together share one, and a second via is added only for a pad that the first does not reach within 1.5 mm of copper. A via that the pad's own copper reaches only by a detour, or that makes its way less than 0.5 mm shorter, is not offered. Where no via fits otherwise, the pour of a supply gives way, never another ground, a switching node or a pour beside a fast line; it is not split, the pad's way to ground gets at least 1 mm shorter, and the fix says how wide a way the pour keeps |
| Ground stitching | 8, overlapping GND pours with no via nearby | as many vias as it takes, each placed where the overlap is farthest from one, until none of it is farther than 5 mm. That is the rule of thumb the check uses; a slider makes it denser if you like, down to 2 mm (more with large vias), and says at once how many vias that takes, how far the farthest spot is and how much stays beyond 5 mm. Other nets' pours are not cut for it. If no via fits near the farthest spot that way, the vias that mend the most ground beyond 5 mm instead: at least 5 mm² each, and together at least 25 mm² and 5 % of it (our own choice). Places that stay blocked are listed with what is in the way (`preview.unplaced`, or `extra.blocked` without a fix); `only_pours` marks those where a via is possible if you let the pour give way |
| Switch-node trim | 5, oversized switch-node copper | pulls the pour in to the ways between its pads and vias. It cuts off whole rectangles in line with the pads, unless that would give up too much of the gain. No way gets narrower than its narrowest spot today, to about 2 %: neither on the copper as it is, nor with the gaps of thermal reliefs counted as copper, since short spokes say nothing about the pour behind them. All spokes stay. Three ends need less: a small part such as a snubber no more than its own pad's width, a trace end no more than the trace's width, and the pads of one part among each other no more than the part's widest way out. The resistance between the parts that carry the current rises by at most 10 %; where that leaves too little to gain, no trim is offered. A node with a pour that gets no trim says why. Pick **Narrowest** or **Halfway** with `v` if both are there |

The rule for every fix: no change of topology. Vias and short ground tracks are added; a zone may shrink, but never so that a pad or via of its net loses copper, and only if it stays one piece. Previews show added copper in green and removed copper hatched red; a zone whose outline changes gets its new outline in green too. Where a pour only makes room for a new via, its outline stays, and KiCad cuts it the same way at the next refill. Mounting holes (NPTH) count as holes for clearance.

### Fix parts

Step 4 of the setup card, **Fix parts**, picks what proposals are built from:

- **Ground via**: one of the board's own sizes (ground vias on it, via presets, net classes). The default is the most common ground via.
- **Stitching capacitor**: a capacitor symbol from the libraries your schematics use (names like `C_…`, or "capacitor" in keywords), or one already on the board. Parts of 10–100 nF in 0402 or smaller are marked *suits*.

The picks are saved in the board's setup file. Proposed and dragged ground vias use that size, and stitching-cap fixes name the part.

### Fab rules

Step 5 in Setup picks the fab build the board is for. The default is **None**, and the page then says "not checked against a fab". On a 4-layer board JLCPCB (4 layers, 1 oz) is suggested, never picked for you. There are builds for JLCPCB boards with 2, 4, 6 and 8 layers, all 1 oz outside; the 6 and 8 layer ones also with 2 oz inside.

With a build picked:

- every fix and move must pass the project's rules **and** the fab's published rules, and the card shows each on its own;
- notes that reject nothing are listed apart: what may cost extra, what is below the fab's recommendation, and what its page leaves unclear;
- The tab **Order** holds the board as saved against the fab's published limits: each kind with its count, the smallest value and a button that jumps to the spot;
- picking another build, or changing the project's rules in KiCad, throws away every earlier verdict; fixes and queued moves are checked again.

A pass means "passes the published rules we check", as read on the date shown. The list says which published rules are not checked. The fab's own online check is still the last step before you order.

The limits are in `emc_advisor/fab/`, each with its source.

## Bringing KiCad forward

The line under the header says what KiCad has open. Its button brings this board forward:
- if KiCad already shows it, KiCad comes to the front;
- if KiCad's project window shows another project, the advisor asks first, then hands KiCad this project's `.kicad_pro` (KiCad asks about unsaved changes itself);
- **Open in a separate window** opens the board in a standalone PCB editor instead.

**Show in KiCad** on a finding selects and zooms to its items in the open editor and brings KiCad to the front. **Reroute** does the same, and **Move to sheet** brings the schematic forward so that you can close it. With several KiCads running, the one that has this board open is used. This happens only right after your own click, or for an agent that you asked to. KiCad offers no way to raise the board above its other editors, so the page then names the window to click. No macOS permission is needed.

## Tools for an agent (MCP)

`emc_advisor mcp` gives an agent, such as Claude, a few tools on top of the running advisor. It sees the board you have open, names the few concerns that matter, and within about 2 s of a save gets the edits you made, item by item, if they are significant.

**What leaves this Mac:** the board file does not, but **everything these tools return goes to the agent's model provider: the exact coordinates of the traces, vias and parts you edit, net names, part names and values, and measurements.** Over a session that can add up to a good part of the layout. Don't connect an agent to a board that must stay private.

```bash
.venv/bin/pip install -e '.[mcp]'
# Claude Code, for the folder you are in only; "claude mcp remove --scope local emc-advisor" takes it away again
claude mcp add --scope local emc-advisor -- "$PWD/.venv/bin/python" -m emc_advisor mcp
```

**Follow along:** `./emc-chat` starts Claude Code in your terminal with the advisor's events switched on, and asks it to subscribe. You route; the advisor tells Claude by itself. It adds the server as above if it is not there yet. Events are a beta in Claude Code: version 2.1.345 or later, a Pro, Max or Ultra plan, a terminal session. Claude stops after 20 reactions until you write something.

| Event | When |
|---|---|
| `edit.matters` | An edit changed a result of the quick checks, or took one back. Saved or not |
| `edit.settled` | An edit is finished and changed no result. For a word on every edit |

The desktop app's chat reads `claude_desktop_config.json` (Settings > Developer), which its Code tab loads too:

```json
{"mcpServers": {"emc-advisor": {"command": "/full/path/to/this/folder/.venv/bin/python", "args": ["-m", "emc_advisor", "mcp"]}}}
```

| Tool | What it does |
|---|---|
| `session` | Says what is loaded (KiCad, its open board, the file, zone fills, queue, custom rules, fab) and gives a short map of the board. Attaches to the advisor on port 8765 (or `EMC_ADVISOR_URL`) and its board. Never restarts one that runs; if none does, starts one that keeps running after the agent has gone. Asks before it changes the board in the advisor |
| `concerns` | The main list, the notes or the loops, always with what was not checked |
| `detail` | One finding, loop or block in full (`b:3`), or what is on the board now, saved or not: `net:NAME`, `zone:NET,LAYER` (how much is filled, and what keeps it out), `part:REF`, `at:X,Y,RADIUS`, `area:LAYER,X0,Y0,X1,Y1` |
| `wait_for_changes` | Waits for the next significant save, or a change of what KiCad has open. While it waits, the agent cannot hear you, so at most 50 s; in Claude Code the agent runs the `wait command` from `session` in the background instead |
| `drc` | KiCad's own design rule check of the saved board, with the project's rules, severities and exclusions: counts by kind, the errors with their places, or everything of one kind. Runs on a copy with `kicad-cli`. Says when it did not run, when KiCad dropped custom rules or cut a list short, and when zone fills are older than the copper (it does not refill them). Does not compare the board with the schematic |
| `reanalyse` | `diff` (every edit since the last full answer), `local` (the quick checks, provisional) or `full` |
| `point` | Shows one line on the page, "Agent points at ...", and leaves the view alone |
| `view` | Takes you to a finding, part, net, zone, point or area, on the page or in KiCad, there also to what is not saved yet; sets layers; shows before and after on the page; puts your view back (in KiCad not the zoom). Changes no board, and does nothing in KiCad while you route or drag. Says whether it was really shown |
| `kicad` | Only when you asked for it or said yes: opens the advisor's board in KiCad, saves it there, refills the zones and saves, or reloads it from the disk. Switching boards and reloading say first what would happen and which unsaved edits would be lost, or that this cannot be told; they act only on a second call. Nothing happens while a tool is active in KiCad |

- **You need not save.** While an agent listens, KiCad is asked about once a second for its board. An edit that has come to rest and changed a result of the quick checks is told at once; the rest waits for the save. The full analysis runs on saved files only.
- **Half-finished edits are not told:** a net that an edit tore is waited for, until it is whole again or 45 s after the last save.
- After a save the first answer comes from the file itself: which segments, vias, parts, zones and settings were added, removed or changed, old -> new, grouped by part, net and place. It is marked provisional. The full analysis takes longer (about 10 s on a 3 MB board); what it adds comes later for the same block, only if it matters.
- Small edits are counted and add up. An undone edit is reported once as undone.
- What KiCad rewrites without an edit is left out: ids, order, number formats. Refilled zones are only counted.
- **Outdated fills:** the edits are sent, plane results are held until you refill (B) and save.
- While an agent waits, it has new saves analysed even if the page does not read new saves by itself. A full analysis stops when you save again, and starts over on the newer file.
- No tool can accept, waive or confirm anything, or write to a board. Names from the board file are cut, quoted and marked as data, since anyone can write a board file.
- None of it is a sign that a board passes EMC tests, least of all an empty answer.

## Moves

Move (`m`) also drags a layer-change via: its trace ends follow, other nets' pours are cut back around it, and a ground via is placed within 1.5 mm (else 2.5 mm). Where the two layers sit over different planes (say GND and 3v3), a ground via can't help, so the finding asks for a stitching cap instead.


A human-in-the-loop push tool: you drag, the advisor snaps to the nearest legal spot, and you approve each move.
- **Move** (`m`): hover a trace or a plane edge until it lights up, then drag.
  - A trace moves sideways. A free end goes with it; an end on a pad, via or junction stays put and gets a 45° jog; a single neighbouring segment stretches along its own line, keeping its angle.
  - A plane edge can only be pulled back (inward), and only so far that every pad and via of its net keeps its copper and the pour stays joined to the pours of its net that it touched. A narrower way is said in the same words as for a trace.
  - The drop snaps (0.025 mm steps, up to 1 mm from where you let go) to a spot clear of other nets' traces, pads and vias, inside the board edge, and making no new connection.
  - Another net's pour gives way, as KiCad's refill would: its fill is cut back by the pour's clearance around the moved trace (shown in orange). The cut is refused if it would separate pads or vias the pour joined, or leave one without pour copper; leftover slivers that touch nothing of the pour's net are dropped. Only that layer's fill changes; the zone outline stays. When you drop it, the way each cut pour keeps around the place is measured; from about 10 % less width on, the move says so with both numbers ("narrower: +3V3 on In1.Cu keeps a way 1 mm wide there (1.4 mm before)"). It is your move, so it is not refused for that. Press B in KiCad afterwards to refill properly.
- While you drag, the green preview shows where the trace will snap, with its neighbours and jogs, recomputed as you move. A drop goes straight into the batch; all queued moves are checked together in the background, against the same rules as the fixes, and the batch list shows each as checking, passed, broken or not checked. Drag the green line again to adjust (it folds into the same move); `u` (or `Cmd+Z`) undoes the last move. Moves are written with the batch, together with accepted fixes, after one more DRC of everything together.
- **Push** (on by default; `p` toggles it): other nets' traces in front of the drag move aside, by the larger of a falloff (strongest next to the trace, gone by about 10 trace widths) and what they need for clearance. Only traces running alongside are pushed (within 30°); crossing ones stay obstacles. If no push fits, the drop snaps to the nearest spot where the trace fits on its own. Pushed traces keep their joints, as dragged ones do.
- Every moved or pushed trace keeps what it connected: segment ends on pads, vias and junctions get a 45° jog, an end joined only by overlapping copper stays put, and a pad, via or trace it runs through in mid-segment must still overlap it by the minimum connection width.
- **Plane gaps, live:** while dragging, the panel shows how much more or less of each affected net runs over a gap in its reference plane (the measure of the return-gap check), for the dragged and pushed traces and for fast nets under any ground or power pour the move cuts back. Nets that get worse are drawn dashed amber over the stretches that cross a gap. Fast nets are listed first; others are dimmed (the check does not warn about them).
- Pour cut-backs also drop copper narrower than the zone's minimum width next to the cut, as a refill would, measured over all of the net's pours on that layer (KiCad's connection-width check does the same).
- **Nudge:** hover a trace with Nudge trace on and press an arrow key to move it 0.05 mm across its length (`Shift` 0.25 mm). Arrows that run along the trace do nothing. Nudges fold into one move, snap and push like a drag, and go into the batch.

## Rerouting in KiCad (hand-off)

Some fixes are a new path, not a small push; for slots and reference-plane problems this is usually the better tool. Every finding with traces has four equal actions: **Reroute in KiCad** (`r`), **Take up & reroute** (`t`), **Move trace** (`m`, for small jiggles here) and **Show in KiCad** (`s`). In Move mode, `r` and `t` act on the trace under the cursor instead.
- KiCad highlights the net and shows only the trace's layer(s), the plane(s) it returns on, **User.Comments** and **Edge.Cuts**. The plane gaps near the trace are outlined on User.Comments (never fabricated), the trace's layer becomes the active layer, KiCad zooms there and comes to the front. **Done** or **Close** on the hand-off bar puts your layer visibility back and clears the highlight.
- **Take up & reroute** also removes the segments that cross a gap, in one KiCad commit, so the ratsnest shows what to route (`X`). `Ctrl+Z` in KiCad puts them back.
- When you save in KiCad, the advisor re-analyses and the hand-off banner shows the finding's measure before and after ("Resolved" when the finding is gone). Not better yet? Keep going and save again. **Remove the guide and save** clears the outline when you're done. If the guide was saved with the board, a lasting line says so and offers **Remove guide lines**, also after a restart; it takes out only the lines the advisor drew, and nothing removes them on its own. The next hand-off also clears the previous guide.
- The hand-off needs the board open in KiCad with the API on (see "Bringing KiCad forward").

## Layout

| Path | Role |
|---|---|
| `emc_advisor/sexpr.py` | Fast S-expression reader |
| `emc_advisor/board.py` | Board model: tracks, arcs, vias, pads (absolute polygons), zone fills, outline, stackup |
| `emc_advisor/roles.py` | Net-role cascade: net class → pin functions → topology → names, each with a confidence |
| `emc_advisor/stackup.py` | Placeholder detection, dielectric gaps, plane inference |
| `emc_advisor/planes.py` | Plane pieces: what is joined on a layer, and its ties |
| `emc_advisor/findings.py` | Finding model, shared geometry context, ranking |
| `emc_advisor/checks.py` | The checks, with thresholds and their sources at the top |
| `emc_advisor/under_line.py`, `line_speed.py` | What lies in the opening under a line and beside it; whether the line is likely to be fast, or only named so |
| `emc_advisor/split_planes.py` | Fast lines laid across a split supply layer: one finding per layer |
| `emc_advisor/loops.py` | Hot loops: recognised, checked against your answers, measured, with parts moved |
| `emc_advisor/supply_need.py` | The capacitor check's three questions about a pin: is it a supply (its name is one witness, the other pins and the net are asked for more), where is its capacitor (also behind a bead, or through a small resistor to ground; never at an inductor's switching end), and does it matter (a true distance at an amplifier, a sensor, a gate, a power switch, a module or a backup supply is a note with that reason) |
| `emc_advisor/copper_path.py` | How long a hot loop is along the copper, measured in the background |
| `emc_advisor/questions.py`, `asking.py` | Which open questions would change the main list, and what an answer did; the background search and the text for the page |
| `emc_advisor/analysis.py` | One full run, packaged for the web view |
| `emc_advisor/brief.py`, `explore.py`, `picture.py` | The board in a few thousand characters; the questions Claude may ask and their measured answers; a drawing of a part of the board |
| `emc_advisor/reviewer.py`, `signin.py` | The conversation with Claude, its limits, and what a review must hold; the sign-in |
| `emc_advisor/oversee.py`, `drawing.py`, `illustrate.py` | What Claude says to the rule checks; its marks turned into geometry and held against the board; the conversation in which it draws |
| `emc_advisor/review_routes.py`, `cli_review.py`, `web/src/review.ts` | The review over HTTP, in a terminal and on the page |
| `emc_advisor/graded.py`, `web/src/graded.ts`, `cloud/blind/review_graded.py` | The graded boards: the tab Tests, and reviewing many of them |
| `emc_advisor/joins.py` | Is every pin joined, and does copper of two nets touch? |
| `emc_advisor/elsewhere.py` | Where else is it the same: parts in the same position, the other supplies of a chip, close pairs of nets |
| `cloud/blind/grade.py`, `fresh.py` | Blind grading of findings by two graders; the whole tool on boards picked at random |
| `cloud/blind/tune.py`, `tune_draw.py`, `by_code.py` | One change to the review or the drawings against what there was before; Claude Code as the reviewer |
| `emc_advisor/server.py` | FastAPI: `/api/open`, `/api/analysis`, `/api/board`, `/api/status`, `/api/planes/pieces`, `/api/setup`, `/api/check/retry`, `/api/check/cancel`, `/api/loops*`, `/api/questions/*`, `/api/decide`, `/api/batch/*`, `/api/kicad/*` |
| `emc_advisor/live.py`, `halfway.py` | The board as KiCad has it, saved or not, and whether an edit is finished |
| `emc_advisor/events.py` | The MCP extension for events: an agent subscribes and is told by itself |
| `emc_advisor/feed.py` | What changed since an agent last looked, in blocks: `/api/feed`, `/api/feed/local`, `/api/pointer` |
| `emc_advisor/items.py`, `pace.py` | The edits of a saved file item by item; how a full analysis gives way to a newer save |
| `emc_advisor/view.py` | Showing things for an agent, on the page and in KiCad |
| `emc_advisor/act.py` | Save and reload in KiCad for an agent; a reload names the unsaved edits first |
| `emc_advisor/orient.py`, `facts.py` | The board map and what is loaded, for `session`; where an edit belongs, and looking things up |
| `emc_advisor/mcp.py`, `quoting.py` | The agent's tools over stdio, and how names from a board file are quoted |
| `emc_advisor/kicad_bridge.py` | KiCad IPC: what is open, select and zoom, save and reload |
| `emc_advisor/project.py` | Sidecar setup file: load, patch, atomic save |
| `emc_advisor/presets.py` | Fab stackup presets, each with its source URL |
| `emc_advisor/barrier.py` | Circuits that may be isolated: which part separates them, how close their copper comes on each layer (one finding per board, always a question, never a required distance), and where nothing is added: the tool adds nothing near the gap, nor in the clearance of a high-voltage net. Saying "they are joined" does not lift that while an isolating part sits between them |
| `emc_advisor/way_width.py` | How wide the copper between two pads is all the way, its resistance, and the strips a trim keeps |
| `emc_advisor/fixes.py` | Fix planners (return vias, I/O ground, stitching, switch-node trim): legal-region geometry, board design rules |
| `emc_advisor/moves.py` | Release 5: picking, trace moves with jogs, plane pull-backs |
| `emc_advisor/drc.py` | `kicad-cli pcb drc` on a temporary copy; verdict per via, track, zone edit or move, against a baseline |
| `emc_advisor/open_ends.py` | Whether a change tore a connection, compared on the copper itself |
| `emc_advisor/kicad_run.py` | Running `kicad-cli`: time limits by board size, progress, stopping it with its children |
| `emc_advisor/project_rules.py` | Proof that KiCad loaded every custom rule of the project; the project's own edge limits |
| `emc_advisor/fab_rules.py`, `emc_advisor/fab/` | A fab's published limits, held against a fix, a move or the whole board |
| `emc_advisor/writer.py` | Text edits by uuid (insert, remove, zone reshape, segment edit), restore points, KiCad lock check |
| `emc_advisor/view.py`, `web/src/cowork.ts` | What an agent shows on the page or in KiCad; the page's side of it: when to follow, how to come back |
| `emc_advisor/caps_repair.py` | Capacitors pasted on the wrong sheet, or deleted on the board while their symbols stayed: put right in one write, only when asked |
| `emc_advisor/loop_caps.py` | A capacitor that shortens a hot loop the user confirmed: where to look and the loop before and after; the rest is `stitch_caps.py` |
| `emc_advisor/pour_room.py` | Which pours may give way to a new ground via, how wide a way they keep, and what a move by hand leaves |
| `emc_advisor/at_connector.py` | One entry in the list per connector, from the findings about it: its title, its rank, its parts |
| `emc_advisor/reshape/types.py`, `fit.py`, `curves.py` | A zone's outline drawn again, prettier (cosmetic, no EMC check). Jitter goes, runs of short steps become arcs, sides that nearly run alongside a neighbour do so exactly, corners get the chosen shape. New ground is only covered where that is allowed; otherwise that side or corner steps back, and the notes say so |
| `emc_advisor/unfinished.py` | Is the layout finished? Counts the nets that are not connected and the parts that stand outside the outline with no connection. Both are said once at the top. Nothing is measured to such a part, and on a board with more than half of its nets open the checks of switching loops, switch nodes and connector grounds give no opinion |
| `emc_advisor/usb_esd.py` | Where a missing ESD protection part for USB data lines can stand: a marked square per connector, a ground via, and what the place costs. No place is offered where the ground pad has no short way to ground, behind a branch that would stay unprotected, or under the drawn body of a connector without a courtyard; on the far side only where at least one of the lines runs. If a more important fix takes the place, another one is looked for around that fix. There is no entry without a place: the finding's own text then says that none was found. Writes nothing |
| `emc_advisor/isolation.py` | Whether a capacitor may go between two nets at all (isolation gap, mains, high voltage), where it may not be, and what to say about its rating |
| `emc_advisor/caps_desk.py`, `web/src/caps.ts` | Stitching capacitors as jobs beside the page; the page's side of it |
| `web/` | Vite + TypeScript, Canvas2D renderer, no framework; `web/src/nav.ts` (tabs, counts), `kline.ts` (the KiCad line); `npm test` runs `web/tests` (Node 23.6 or newer) |
| `tests/` | What must be true whatever the code looks like: the user's files, "not checked" is never "passed", fixes and capacitors do no harm, the physics, the order of the list, the Gerbers, what an agent may do, who may talk to the server. They use only the HTTP API, `analyse(path)`, the agent's tools and the written files, on tiny boards made in `boards.py`; `test_torn.py` alone asks an inner function, and says why. `.venv/bin/python -m pytest -m 'not kicad'` is quick; without `-m` the real `kicad-cli` runs too. The tests run side by side in as many processes as the computer has room for, each with a server of its own, those with KiCad first (`side_by_side.py`; `--jobs 1`: one after the other). |

## Known limits

- Return-via distance is a straight line, not measured through copper.
- The hot loop is drawn, measured and judged through pad centres. How long it is along the routed copper is extra information that changes no finding, rank or limit (`copper_path.py`, `GET /api/loops/copper`). It is told from 5 mm and 1.2 times longer than straight. No length is given where a ground plane lies under the loop and each end has a via to it within 2 mm: fast current then returns right under the loop. These three numbers are our own choice, not from a source. Where another pin of the same part on the same net is nearer, that one is used, assuming that they are joined inside the part.
- Edge times are per role, not per net. Signal voltage and load per net are not asked for yet.
- JLCPCB does not state a 2-layer core thickness; that preset derives it from 1.6 mm minus the copper, and says so.
- Checks 1, 2 and 6 are flags with advice; moves are how you act on them by hand.
- Fix planners place vias by the board clearance; a pour with a larger clearance of its own is caught by the DRC gate, which then moves the via.
- Moves shift one trace run or one plane edge at a time; they do not reroute.
- KiCad 9's `kicad-cli` cannot refill zones, so proposals are checked against the board's current fills.
- Writes go to the file, then KiCad reloads it; they are not one undo step in KiCad (roll back in the advisor instead).
- **Creepage rules have gaps in KiCad 9 itself**, and the advisor does not see past them:
  - conditions on areas (`insideArea`, `intersectsArea`) and on `A.Type` are ignored;
  - rectangular pads that are not turned in steps of 90° are left out;
  - arcs are misjudged (0.39 mm was read as 0.54 mm);
  - if the project sets creepage to *ignore*, no creepage rule is checked at all, not even one that says `error`.
- Tested against KiCad 9.0.1 board files (format 20241229), and with KiCad 9.0.9 on Linux.

## State of the tool

Early and under test. It has been tried on public KiCad boards, and its findings are heuristics: a short list, or an empty one, is not an approval.

- **On 30 public boards it had not seen before** (the version before this one): three reviewers judged 44 of 85 main findings worth acting on, 24 true but minor and 17 wrong; 6 came with advice that would have done harm. It found 49 of 83 switching loops.
- **Since then** the causes were worked on, on those same boards, so these numbers say less about new ones: it finds 59 of their 74 switching loops (power modules with the loop inside no longer count), and none of the 81 findings graded for this version came with harmful advice. A test on boards kept back until now is still to come.
- **In the real KiCad**, on 118 public boards: fixes were written on 69, with no new error that KiCad reports and no connection torn, and undoing them gave back the same file. 31 had nothing to write. On 18 the fixes could not be checked, and the tool says why: most were saved by another version of KiCad, or already break so many rules that KiCad cuts its list short.

- **The final test, on 56 more public boards it had not seen** (24 December 2026, the version before this one): four AI reviewers judged 29 of 153 main findings wrong and 32 % worth acting on; 12 came with advice that would have done harm. Writing fixes was clean on all 32 boards written, except for two new KiCad errors on one board. The reviewers found 39 must-fix problems themselves, and the tool had a finding for 12 of them.
- **Since that test** its causes were worked on, on those same boards, so nothing here says how the tool does on new ones: a pin is a supply pin only if something besides its type says so, input capacitors behind a current shunt count, an antenna's clearance and a cut-out over a deeper ground plane are no longer gaps to fill, no via goes under a solder mask opening that is not a pad's, and the check for current through single vias is new. A test on boards kept back until now is still to come.
- **Until that test:** look up what a pin does before following "has no decoupling cap", and do not fill a gap under an antenna feed or an impedance-controlled line because the tool says so.

So check every suggestion, and the power stages, yourself. Apply changes to a copy of your board first.

**Your KiCad settings.** KiCad's command-line tool rewrites its settings files every time it runs. The advisor therefore gives every KiCad it starts a copy of your settings folder to work on, with your library tables in it, and throws the copy away at the end. Set `KICAD_CONFIG_HOME` yourself to choose the place.

No licence has been chosen yet.
