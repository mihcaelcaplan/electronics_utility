# EMC routing advisor

A local web view that opens a KiCad board and shows a short, ranked list of EMC layout problems on the board itself. It runs only on this Mac and binds to `127.0.0.1`; design files never leave the machine. The one exception to know about: if you connect an agent (below), the text its tools return, exact coordinates and net names included, goes to that agent's model provider.

> **Not a safety check.** The tool does not check creepage or clearance between mains or high voltage and the parts people can touch, and it does not reliably notice when two circuits must stay isolated. It now names places where the copper of two circuits that look isolated comes close, and adds nothing within 8 mm of the other circuit (our own choice, not a safe distance). On at least one of our test boards it still misses the barrier, and on others it only calls it possible. On boards with mains, high voltage or an isolation barrier, check the spacing yourself against the standard that applies, and accept no fix near the barrier without doing so.

It reviews a board, lets you correct what it assumed, and offers fixes. Reviewing never touches the board. Only applying a batch writes to it, and only additively, with a restore point.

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

## What it does

- **Board view.** Copper layers, zone fills, pads, vias and the outline, drawn from the file. You can toggle layers (the eye) or focus one (click its name), zoom with the wheel, pan by dragging, and double-click to fit.
- **Since your last save** (the strip above the findings): what got worse, is new, got better or is gone, by check, with the value before and after and the limit. It comes with the re-analysis and stays until the next save.
  - Click a row: the board goes there; click again for the finding's text. A coloured edge marks what is worse or new among the ten highest-ranked findings.
  - **Never read as fixed:** a finding its check can no longer look at is "no longer checked". While a zone fill is older than your edit, changes on planes and pours wait for the refill (`B` in KiCad, save), and the next save is compared with the last one whose fills were good.
  - **Ignored:** a change under 5 % that is also under 0.1 of the unit; for areas, under 5 % alone. They are counted.
  - **Compare with** the last save, the board as it was opened, a version you keep, one of KiCad's own zip backups beside the board, a git commit, or another file. These are only read. Backups, commits and files are analysed first, in the background, as is any version after a setup answer: only copper is compared, never answers.
  - The page title says "2 worse · board" until you have seen the strip for three seconds. No sound, no notification. Earlier saves are kept in memory, so a restarted server starts without one.
- **Plane pieces** (`g`, or the button beside a layer): colours the ground and power pours of the active layer by what is joined *on that layer*, by the fill, tracks, pads and via rings of the same net. A map, not a finding: it does not say whether a layer is any good.
  - Each piece shows its **ties**: vias and plated pads that touch it and also touch other copper of the net on another layer. One tie or none: dashed outline. Point at a piece for its area, share, ties (ringed) and the parts that join its net to another.
  - A joint through a single ring (a mounting hole, a header pin) is thin; pointing at a piece names the pads and vias that hold parts of it together. KiCad's option to remove unused rings is not read, so a ring that is missing on a layer is taken to be there. Pieces under 5 mm² (own choice) stay grey and are only counted. A net with an unfilled zone on the layer says "not filled" and is not counted.
  - "Reference planes and roles" has the counts per layer. They are worked out after the page is drawn, so they do not slow the analysis.
- **What the result rests on.** Errors and warnings about the input stand above the findings, each with what to do; click one to read all of it. Notes on what was left out are folded. The line under "Findings" counts the checks that ran, ran in part or were withheld, and opens to the reasons. An empty list says what was checked and what was not; it is not an approval.
- **Older files.** A KiCad 5 board is refused, with the reason. KiCad 6 and 7 boards can be written to: KiCad 9 reads the result, but the new vias, tracks and group are in KiCad 8's syntax, so KiCad 6 or 7 may no longer open the file. The batch says so; write to a copy if you still use one of those.
- **Eight checks**, ranked (the page counts board edge and decoupling apart, so it says nine): (1) a fast trace over a gap in its reference plane, (2) switching hot-loop area, (3) a layer change with no ground via within 1.5 mm, (4) filter and protection parts at cable connectors: missing, or too far away, (5) switch-node copper area and nearby sensitive nets, (6) fast nets near the board or plane edge, and decoupling distance, (7) ground pads of cable connectors and protection parts far from a ground via, (8) overlapping ground pours with no via nearby.
- **Ranking.** Score = check weight × severity × aggressor (role speed) × input confidence. Scores order the list and never predict a compliance result.
- **Main list and Notes.** At most five findings are in the numbered main list, each with the reason it is there. Everything else is a note: one button per type with its count, opening to the same cards. Findings with one cause are one entry that names its members and highlights all of them; pick a member to see it alone. Skip and Waive act on the whole entry. An empty main list says so, next to what was not checked: it is not an approval.
- **Check 1 in detail.** A trace's centreline and both its edges are tested against the ground and power copper on its reference layer(s), so a trace whose edge hangs over a plane edge or a slot counts too (0.02 mm allowed for fill rounding). Holes are ignored only if they are antipad-sized: under 4 mm² *and* no longer than 1.5 mm. A thin slot or a row of merged antipads is a gap even when its area is small. A fast net that runs at least 1 mm over each of two different ground or power nets with no net in common (GND then 5V, on one layer or across a layer change) is reported as a **reference change**, even where no gap is crossed: its return current can only jump planes through a capacitor. It is ranked like a 2 mm gap and marked where it changes.
- **Inputs shown honestly.** The summary shows the stackup status (missing, placeholder, default materials, or set), the inferred reference planes, the guessed net roles, and the assumed cable connectors. Every finding lists its assumptions.
- **Staying in sync.** The page checks the file every 2 s. When KiCad saves, it re-analyses automatically, or flags the change if "auto" is off. Unsaved edits in KiCad are not visible. The pill at the top is green only while the server confirms that the page matches the file. It says so when the file has changed, when it cannot be read (what you see is then the last version that could), and when the server does not answer.
- **Queued moves survive a save.** Each one is checked against the new board. If its trace, via or pour is still as it was, the move is kept and goes through KiCad's DRC again; otherwise it is dropped, and a notice names it and says why. Queued moves are kept in the server's memory: restarting it loses them.
- **Two windows.** The server has one board open at a time. If another window opens a different board, this one stops and asks which board to show. Moves and skips wait for their board.
- **Show in KiCad.** Selects the finding's items in the running PCB editor over the IPC API (kicad-python). This needs Preferences › Plugins › *Enable KiCad API* and the same board open. Selecting and zooming were confirmed on KiCad 9.0.1. That version has no lookup-by-id call, so the advisor lists the board's items and matches their ids instead (about 0.6 s on a mid-size board).

## Questions

At most three questions stand above the findings, or on the finding they are about (the loop question). Each says what depends on it, and always takes "Not sure". They are looked for in the background after each analysis (up to 15 s), and nothing waits for them except a fix that would be wrong without the answer: that fix names its question. After an answer the page says what changed; every answer can be taken back under "Your answers". Answers are in `<board>.emc-advisor.json` (`asked`). The agent's tools cannot answer. While a question is shown, the warning or guess it is about is not repeated above it; after "Not sure" the warning is back. The search stops as soon as the board is saved again.

## Claude on the page

An agent connected over MCP can show things here: a finding, loop, part, net, point or area, layers, the drawn fix, what the last save changed. The view goes there by itself, with a line that says what and why, and **Back** returns to the view you had. It never does while you are busy (moved, zoomed, clicked or typed in the last 4 seconds, or a move, the loop screen, setup, the batch or a dialog is open): then only the line with **Show** appears. **Follow Claude** at the top turns the following off. For 1.2 seconds after the view moved by itself, shortcuts and clicks in the panel do nothing, so a key meant for one finding never lands on another. With several tabs, the one you used last follows. While nobody can see the page (hidden or covered), the newest command waits up to 10 minutes and is shown when the page is back in view. All of it is showing only: nothing is accepted, answered, moved or written.

## Hot loops

The **Hot loops** line above the findings (`l`) lists the loop of every power stage the advisor recognises, the small ones too. What needs you comes first: a loop that changed since your answer, one the tool is unsure about, one over the limit, then the rest. Switching parts whose loop the tool cannot tell are counted at the top, because the list does not cover them: draw their loop, or say that they have none.

- **Confirm** (`Enter`) says that the drawn path is the one the switched current takes. It says nothing about whether the loop is small enough. The next loop opens by itself; the findings are worked out again in the background, once for several answers.
- **Correct** it: click a step, on the board or in the panel, then one of the offered parts, any pad, or type a pad (`C12.1`). Where the tool sees a second reading of the whole loop, it is a button beside Confirm. A change is measured at once and saved only when you say so.
- **Draw** it (`d`): click the pads in order. A pad that does not join is refused with the reason. `u` undoes the last pad, `Esc` leaves without saving.
- **Not a hot loop** (`x`) sets it aside, where you can bring it back.
- **Its length is fine, leave it**: nothing is asked about the loop, and it leaves the main list, until it is more than 0.5 mm longer. This is not a check result.
- On the board: the path is solid blue, its ground return dashed violet, the same loop through the next larger capacitor dotted white. If no capacitor is near, the way to the nearest is drawn as a gap.
- **Try a move** (`m`): drag a part, or use the arrow keys (0.1 mm, `Shift` 0.5 mm) and `r` to turn it. Path length follows at once; area, overlaps the choice of capacitor, and whether the loop got smaller, larger or mixed (one number up, the other down) when the server has answered. Nothing is written. `n` keeps the result as a line of text on the loop.

Lengths and areas are of straight lines between pad centres. For a path that crosses itself the area is that of its outer outline, and the table says so.

Your answers are in `<board>.emc-advisor.json` (`loops`, `loop_notes`, `loops_left`). If a part of a confirmed loop is moved to another net, marked as not fitted or removed, the loop asks for another look.

## Confirming the board

The setup line at the top of the panel says how much rests on guesses; it opens on demand. A guess that matters for the main list, and a question of safety such as possible isolation, stay visible. It leads to a three-step setup. Each step is pre-filled with the tool's best guess:

1. **Net roles.** A review table grouped by role, with the lowest-confidence guesses first. Click a net to see it on the board, change its role, or confirm a whole group.
2. **Stackup.** Pick a fab preset (JLCPCB 2/4/6 layer, OSH Park 2/4/6 layer), confirm that the board's own stackup is real, or enter the dielectrics. Presets use only numbers stated on the fab's pages, and each one names its source and the date it was read. The preset whose thicknesses match the board is suggested. While the board has a placeholder or missing stackup, the plane-edge measure, which depends on height, is withheld.
3. **Outside world.** Mark which connectors carry cables, either in the list or on the board: press **M** or a number key (1 cable, 2 board-to-board, 3 no cable), then click near any hole. The pointer snaps to the nearest candidate. Then set the enclosure (none or plastic, or metal) and rough edge times per role.

The card also has **Fix parts** (step 4) and **Fab rules** (step 5), both described below.

Answers are saved next to the board in `<board>.emc-advisor.json`; commit it with the project if you want them shared. Confirmed answers raise each finding's confidence. Edge times scale the aggressor weight, cable marks decide where the connector checks apply, and a metal enclosure weights the connector findings up and the rest down.

## Fixes, decisions and the batch

Four kinds of fix are offered (more in the next section); the first is **ground return vias** next to signal vias that change layer (check 3). A finding with a fix shows a **fix ready** tag; when you open it, the proposed vias are drawn on the board in green. **b** toggles before and after, and the card shows the metric before and after.

- **Planning.** For each signal via, the planner looks for the nearest spot within 1.5 mm (2.5 mm at most, and then it says so) where a via fits:
  - inside the board with the edge clearance, and outside keepouts;
  - clear of other nets' copper and of every pad on every layer (no via-in-pad);
  - its hole at the hole-to-hole distance from every other hole;
  - its centre in ground copper on the planes the signal references.

  It uses the board's own usual ground via size, falling back to a smaller size the board already uses. Clearances come from the `.kicad_pro` design rules, never below 0.2 mm. With a fab picked, each limit is the stricter of the project's and the fab's.
- **The rules as the gate.** In the background, every proposal is written into a temporary copy of the board and run through `kicad-cli pcb drc` with the project's rules, and, with a fab picked, against that fab's published rules (see "Fab rules"). A proposal that breaks one is moved to its next-best spot, or dropped; the card can list what the earlier spots broke. A fix can only be accepted once it has passed everything it was held against.
  - **Passed means passed together.** All the fixes on offer are checked on one board. When one is replaced, dragged, taken back from a waiver or gets another variant, they are all checked again, since a new via can break a rule only next to a fix that had passed. After four rounds in which something breaks a rule, what still fails is set aside and the rest is checked without it. A variant that is not chosen has not been checked; choosing it starts its check.
  - **Nothing is blamed from afar.** KiCad's new error may name none of the new copper: a pad loses a spoke because a via joined up the pour around it. The addition within 3 mm of it is replaced. If there is none, or the same error comes back, parts of the set are tried until the cause is found (at most 30 more KiCad runs per check). If the replacement causes the same error again, the piece of copper it sat in is left alone (or 1.5 mm around it); when no spot is left, that one via is left out, the fix says so, and the rest is checked together. If the runs are used up, nothing is passed.
  - **Stop** beside the check line ends KiCad's run, also while a batch is being checked before it is written (nothing is written then). The line shows the time so far and roughly how long it takes. A save, another fab or another board ends a running check by itself. So does closing the advisor (Ctrl+C, SIGTERM, a closed terminal tab). After a crash, the next start ends the KiCad checks that were left behind, and only those.
- **"Could not be checked" is not a pass.** It has its own look (dashed), says why, and offers *Check again*. Such a fix cannot be accepted, and such a move keeps the batch from being written. It happens when:
  - a custom rule of the project cannot be relied on: KiCad drops it or never applies it, without a word, if it names a property, function or layer that does not exist, or has no constraint. The rule is named. One bad rule is enough, because nobody can tell what it was meant to catch;
  - the board already breaks a rule in so many places that KiCad stops listing them (199 of a kind, 499 for clearance), so a new one could go unseen;
  - KiCad's report on a creepage rule does not say which nets it is about, or how far apart they must be;
  - KiCad is missing, too old for the file, crashed, or did not finish: you stopped it, or it reached its time limit (10 minutes for a small board, up to 2 hours for a very large one). Most boards take under 20 s; some take KiCad minutes, and the file does not tell which.
- **Creepage rules.** KiCad can take minutes and several GB of memory for them, so only one such check runs at a time, and spots are searched for without the rule; nothing passes before a run with every rule. KiCad lists only the shortest path of two nets. Where it lists one, new and moved copper on those nets must keep the distance in a straight line itself. With several creepage rules the strictest counts there. So a good fix can be refused, for example where a slot makes the path long enough.
- **What else it sees.** An old violation that a move or a pour cut makes worse counts as new. A pour's distance to the board edge is measured here, because KiCad 9.0.1 does not check it. An edge rule with a condition is held against every pour, whatever the condition says.
- **Decide.**
  - **Accept** (`a`) adds the fix to the batch; accepted vias stay drawn on the board.
  - **Skip** (`x`) hides the finding for now. It survives a save, and ends when you restore it (end of the list) or restart the advisor.
  - **Waive** (`w`) needs a short reason; waivers are kept in the project file and listed under the findings for design review.
- **Apply the batch.** The whole batch is checked again, all together; a fix that clashes is held back, and a move that does stops the write. The record a roll back needs is saved before the board is touched. Then it is written in one go:
  - **to the board**, after a restore point is saved in `<board>-emc-restore/`. If KiCad's PCB editor has this board open, the advisor first asks KiCad to save (if that changes the file, nothing is written: the board is re-analysed and you check again), then writes, then has KiCad reload the file and save it once in its own format. If the reload fails, the write is undone. If KiCad has the board open but its API is not reachable, the write is refused, because KiCad would not see the change and could save over it.
  - **or to a copy**, `<board>-emc.kicad_pcb`, with the project file beside it. The board is unchanged and the batch stays, ready to be written to it. If that copy exists already, the page asks before replacing it.

  New vias are added as text before the board's closing parenthesis, wrapped in a group named `emc-advisor <date time>`; the rest of the file stays byte-identical. Refill zones in KiCad (B) after applying.
- **Roll back.** Removes a batch's vias, tracks and group by uuid and puts back any zone outline or moved segment it changed, so later edits to the board are kept (an item you have edited again since is left alone). If a moved segment was edited again, the batch's zone edits stay too (old fill would overlap it), and the rollback is reported as partial with what was left.
- **Safety.** Right before writing into a board open in KiCad, KiCad saves once more; if that changed the file (you edited during the DRC), nothing is written. Every DRC run carries a sentinel rule that must fire, on a trace of its own beside the board; if it does not, or the run times out, nothing is marked as passed.
- **Refill zones in KiCad** (batch screen, when KiCad has the board open): KiCad refills every zone and saves; the advisor re-reads the board.
- **If KiCad says it is busy:** KiCad 9 refuses API calls while an item is selected with its edit handles showing (a zone, say) or a tool is running. Press Esc in the PCB editor. If you closed the PCB editor window, KiCad keeps the board loaded out of sight; open the PCB editor again from the project window. The advisor waits up to 8 s for KiCad before giving up, and allows a save or reload 60 s. Every batch is recorded in the project file with its before and after metrics.

## More fixes

| Fix | Check | What it does |
|---|---|---|
| I/O ground vias | 7, TVS/ESD part with a far ground | a GND via within 1 mm of each protection ground pad, with a short track when no pour joins them |
| Ground stitching | 8, overlapping GND pours with no via nearby | up to 80 vias, placed greedily where the overlap is farthest from one (5 mm target). Other nets' pours are not cut for it. If no via fits near the farthest spot that way, the vias that mend the most ground beyond 5 mm instead: at least 5 mm² each, and together at least 25 mm² and 5 % of it (our own choice). Places that stay blocked are listed with what is in the way (`preview.unplaced`, or `extra.blocked` without a fix); `only_pours` marks those where a via is possible if you let the pour give way |
| Switch-node trim | 5, oversized switch-node copper | pulls the pour in toward the copper that joins its pads; pick **Narrowest** or **Halfway** with `v` |

The rule for every fix: no change of topology. Vias and short ground tracks are added; a zone may shrink, but never so that a pad or via of its net loses copper, and only if it stays one piece. Previews show added copper in green and removed copper hatched red; a zone whose outline changes gets its new outline in green too. Where a pour only makes room for a new via, its outline stays, and KiCad cuts it the same way at the next refill. Mounting holes (NPTH) count as holes for clearance.

### Fix parts

Step 4 of the setup card, **Fix parts**, picks what proposals are built from:

- **Ground via**: one of the board's own sizes (ground vias on it, via presets, net classes). The default is the most common ground via.
- **Stitching capacitor**: a capacitor symbol from the libraries your schematics use (names like `C_…`, or "capacitor" in keywords), or one already on the board. Parts of 10–100 nF in 0402 or smaller are marked *suits*.

The picks are saved in the board's setup file. Proposed and dragged ground vias use that size, and stitching-cap fixes name the part.

### Fab rules

Step 5 of the setup card picks the fab build the board is for. The default is **None**, and the page then says "not checked against a fab". On a 4-layer board JLCPCB (4 layers, 1 oz) is suggested, never picked for you. There are builds for JLCPCB boards with 2, 4, 6 and 8 layers, all 1 oz outside; the 6 and 8 layer ones also with 2 oz inside.

With a build picked:

- every fix and move must pass the project's rules **and** the fab's published rules, and the card shows each on its own;
- notes that reject nothing are listed apart: what may cost extra, what is below the fab's recommendation, and what its page leaves unclear;
- **Before ordering**, above the findings, holds the board as saved against the fab's published limits: each kind with its count, the smallest value and a button that jumps to the spot;
- picking another build, or changing the project's rules in KiCad, throws away every earlier verdict; fixes and queued moves are checked again.

A pass means "passes the published rules we check", as read on the date shown. The list says which published rules are not checked. The fab's own online check is still the last step before you order.

The limits are in `emc_advisor/fab/`, each with its source.

## The KiCad pill

The pill at the top right shows what KiCad has open. Click it to bring this board forward:
- if KiCad already shows it, KiCad comes to the front;
- if KiCad's project window shows another project, the advisor asks first, then hands KiCad this project's `.kicad_pro` (KiCad asks about unsaved changes itself);
- **Open in a separate window** opens the board in a standalone PCB editor instead.

**Show in KiCad** on a finding selects and zooms to its items in the open editor.

## Tools for an agent (MCP)

`emc_advisor mcp` gives an agent, such as Claude, a few tools on top of the running advisor. It sees the board you have open, names the few concerns that matter, and within about 2 s of a save gets the edits you made, item by item, if they are significant.

**What leaves this Mac:** the board file does not, but **everything these tools return goes to the agent's model provider: the exact coordinates of the traces, vias and parts you edit, net names, part names and values, and measurements.** Over a session that can add up to a good part of the layout. Don't connect an agent to a board that must stay private.

```bash
.venv/bin/pip install -e '.[mcp]'
# Claude Code, for the folder you are in only; "claude mcp remove --scope local emc-advisor" takes it away again
claude mcp add --scope local emc-advisor -- "$PWD/.venv/bin/python" -m emc_advisor mcp
```

The desktop app's chat reads `claude_desktop_config.json` (Settings > Developer), which its Code tab loads too:

```json
{"mcpServers": {"emc-advisor": {"command": "/full/path/to/this/folder/.venv/bin/python", "args": ["-m", "emc_advisor", "mcp"]}}}
```

| Tool | What it does |
|---|---|
| `session` | Says what is loaded (KiCad, its open board, the file, zone fills, queue, custom rules, fab) and gives a short map of the board. Attaches to the advisor on port 8765 (or `EMC_ADVISOR_URL`) and its board. Never restarts one that runs; if none does, starts one that keeps running after the agent has gone. Asks before it changes the board in the advisor |
| `concerns` | The main list, the notes or the loops, always with what was not checked |
| `detail` | One finding, loop or block in full (`b:3`), or what is on the board: `net:NAME`, `part:REF`, `at:X,Y,RADIUS`, `area:LAYER,X0,Y0,X1,Y1` |
| `wait_for_changes` | Waits for the next significant save, or a change of what KiCad has open. While it waits, the agent cannot hear you, so at most 50 s; in Claude Code the agent runs the `wait command` from `session` in the background instead |
| `reanalyse` | `diff` (every edit since the last full answer), `local` (the quick checks, provisional) or `full` |
| `point` | Shows one line on the page, "Agent points at ...", and leaves the view alone |
| `view` | Takes you to a finding, part, net, point or area, on the page or in KiCad; sets layers; shows before and after on the page; puts your view back (in KiCad not the zoom). Changes no board, and does nothing in KiCad while you route or drag. Says whether it was really shown |
| `kicad` | Only when you asked for it or said yes: opens the advisor's board in KiCad, saves it there, refills the zones and saves, or reloads it from the disk. Switching boards and reloading say first what would happen and which unsaved edits would be lost, or that this cannot be told; they act only on a second call. Nothing happens while a tool is active in KiCad |

- **Saving is the trigger.** The first answer comes from the file itself: which segments, vias, parts, zones and settings were added, removed or changed, old -> new, grouped by part, net and place. It is marked provisional. The full analysis takes longer (about 10 s on a 3 MB board); what it adds comes later for the same block, only if it matters.
- Small edits are counted and add up. An undone edit is reported once as undone. Unsaved edits are not seen.
- What KiCad rewrites without an edit is left out: ids, order, number formats. Refilled zones are only counted.
- **Outdated fills:** the edits are sent, plane results are held until you refill (B) and save.
- While an agent waits, it has new saves analysed even if the page's "auto" is off. A full analysis stops when you save again, and starts over on the newer file.
- No tool can accept, waive or confirm anything, or write to a board. Names from the board file are cut, quoted and marked as data, since anyone can write a board file.
- None of it is a sign that a board passes EMC tests, least of all an empty answer.

## Moves

Move (`m`) also drags a layer-change via: its trace ends follow, other nets' pours are cut back around it, and a ground via is placed within 1.5 mm (else 2.5 mm). Where the two layers sit over different planes (say GND and 3v3), a ground via can't help, so the finding asks for a stitching cap instead.


A human-in-the-loop push tool: you drag, the advisor snaps to the nearest legal spot, and you approve each move.
- **Move** (`m`): hover a trace or a plane edge until it lights up, then drag.
  - A trace moves sideways. A free end goes with it; an end on a pad, via or junction stays put and gets a 45° jog; a single neighbouring segment stretches along its own line, keeping its angle.
  - A plane edge can only be pulled back (inward), and only so far that every pad and via of its net keeps its copper.
  - The drop snaps (0.025 mm steps, up to 1 mm from where you let go) to a spot clear of other nets' traces, pads and vias, inside the board edge, and making no new connection.
  - Another net's pour gives way, as KiCad's refill would: its fill is cut back by the pour's clearance around the moved trace (shown in orange). The cut is refused if it would separate pads or vias the pour joined, or leave one without pour copper; leftover slivers that touch nothing of the pour's net are dropped. Only that layer's fill changes; the zone outline stays. Press B in KiCad afterwards to refill properly.
- While you drag, the green preview shows where the trace will snap, with its neighbours and jogs, recomputed as you move. A drop goes straight into the batch; all queued moves are checked together in the background, against the same rules as the fixes, and the batch list shows each as checking, passed, broken or not checked. Drag the green line again to adjust (it folds into the same move); `u` (or `Cmd+Z`) undoes the last move. Moves are written with the batch, together with accepted fixes, after one more DRC of everything together.
- **Push** (on by default; `p` toggles it): other nets' traces in front of the drag move aside, by the larger of a falloff (strongest next to the trace, gone by about 10 trace widths) and what they need for clearance. Only traces running alongside are pushed (within 30°); crossing ones stay obstacles. If no push fits, the drop snaps to the nearest spot where the trace fits on its own. Pushed traces keep their joints, as dragged ones do.
- Every moved or pushed trace keeps what it connected: segment ends on pads, vias and junctions get a 45° jog, an end joined only by overlapping copper stays put, and a pad, via or trace it runs through in mid-segment must still overlap it by the minimum connection width.
- **Plane gaps, live:** while dragging, the panel shows how much more or less of each affected net runs over a gap in its reference plane (the measure of the return-gap check), for the dragged and pushed traces and for fast nets under any ground or power pour the move cuts back. Nets that get worse are drawn dashed amber over the stretches that cross a gap. Fast nets are listed first; others are dimmed (the check does not warn about them).
- Pour cut-backs also drop copper narrower than the zone's minimum width next to the cut, as a refill would, measured over all of the net's pours on that layer (KiCad's connection-width check does the same).
- **Nudge:** hover a trace in Move mode and press an arrow key to move it 0.05 mm across its length (`Shift` 0.25 mm). Arrows that run along the trace do nothing. Nudges fold into one move, snap and push like a drag, and go into the batch.

## Rerouting in KiCad (hand-off)

Some fixes are a new path, not a small push; for slots and reference-plane problems this is usually the better tool. Every finding with traces has four equal actions: **Reroute in KiCad** (`r`), **Take up & reroute** (`t`), **Move trace** (`m`, for small jiggles here) and **Show in KiCad** (`s`). In Move mode, `r` and `t` act on the trace under the cursor instead.
- KiCad highlights the net and shows only the trace's layer(s), the plane(s) it returns on, **User.Comments** and **Edge.Cuts**. The plane gaps near the trace are outlined on User.Comments (never fabricated), the trace's layer becomes the active layer, KiCad zooms there and comes to the front. **Done** or **Close** on the hand-off bar puts your layer visibility back and clears the highlight.
- **Take up & reroute** also removes the segments that cross a gap, in one KiCad commit, so the ratsnest shows what to route (`X`). `Ctrl+Z` in KiCad puts them back.
- When you save in KiCad, the advisor re-analyses and the hand-off banner shows the finding's measure before and after ("Resolved" when the finding is gone). Not better yet? Keep going and save again. **Remove the guide and save** clears the outline when you're done. The next hand-off also clears the previous guide.
- The hand-off needs the board open in KiCad with the API on (see "The KiCad pill").

## Layout

| Path | Role |
|---|---|
| `emc_advisor/sexpr.py` | Fast S-expression reader |
| `emc_advisor/board.py` | Board model: tracks, arcs, vias, pads (absolute polygons), zone fills, outline, stackup |
| `emc_advisor/roles.py` | Net-role cascade: net class → pin functions → topology → names, each with a confidence |
| `emc_advisor/stackup.py` | Placeholder detection, dielectric gaps, plane inference |
| `emc_advisor/planes.py` | Plane pieces: what is joined on a layer, and its ties |
| `emc_advisor/findings.py` | Finding model, shared geometry context, ranking |
| `emc_advisor/checks.py` | The eight checks, with thresholds and their sources at the top |
| `emc_advisor/loops.py` | Hot loops: recognised, checked against your answers, measured, with parts moved |
| `emc_advisor/questions.py`, `asking.py` | Which open questions would change the main list, and what an answer did; the background search and the text for the page |
| `emc_advisor/analysis.py` | One full run, packaged for the web view |
| `emc_advisor/server.py` | FastAPI: `/api/open`, `/api/analysis`, `/api/board`, `/api/status`, `/api/planes/pieces`, `/api/setup`, `/api/check/retry`, `/api/check/cancel`, `/api/loops*`, `/api/questions/*`, `/api/decide`, `/api/batch/*`, `/api/kicad/*` |
| `emc_advisor/feed.py` | What changed since an agent last looked, in blocks: `/api/feed`, `/api/feed/local`, `/api/pointer` |
| `emc_advisor/items.py`, `pace.py` | The edits of a saved file item by item; how a full analysis gives way to a newer save |
| `emc_advisor/view.py` | Showing things for an agent, on the page and in KiCad |
| `emc_advisor/act.py` | Save and reload in KiCad for an agent; a reload names the unsaved edits first |
| `emc_advisor/orient.py`, `facts.py` | The board map and what is loaded, for `session`; where an edit belongs, and looking things up |
| `emc_advisor/mcp.py`, `quoting.py` | The agent's tools over stdio, and how names from a board file are quoted |
| `emc_advisor/kicad_bridge.py` | KiCad IPC: what is open, select and zoom, save and reload |
| `emc_advisor/project.py` | Sidecar setup file: load, patch, atomic save |
| `emc_advisor/presets.py` | Fab stackup presets, each with its source URL |
| `emc_advisor/fixes.py` | Fix planners (return vias, I/O ground, stitching, switch-node trim): legal-region geometry, board design rules |
| `emc_advisor/moves.py` | Release 5: picking, trace moves with jogs, plane pull-backs |
| `emc_advisor/drc.py` | `kicad-cli pcb drc` on a temporary copy; verdict per via, track, zone edit or move, against a baseline |
| `emc_advisor/open_ends.py` | Whether a change tore a connection, compared on the copper itself |
| `emc_advisor/kicad_run.py` | Running `kicad-cli`: time limits by board size, progress, stopping it with its children |
| `emc_advisor/project_rules.py` | Proof that KiCad loaded every custom rule of the project; the project's own edge limits |
| `emc_advisor/fab_rules.py`, `emc_advisor/fab/` | A fab's published limits, held against a fix, a move or the whole board |
| `emc_advisor/writer.py` | Text edits by uuid (insert, remove, zone reshape, segment edit), restore points, KiCad lock check |
| `emc_advisor/view.py`, `web/src/cowork.ts` | What an agent shows on the page or in KiCad; the page's side of it: when to follow, how to come back |
| `web/` | Vite + TypeScript, Canvas2D renderer, no framework |
| `tests/` | What must be true whatever the code looks like: the user's files, "not checked" is never "passed", fixes and capacitors do no harm, the physics, the order of the list, the Gerbers, what an agent may do, who may talk to the server. They use only the HTTP API, `analyse(path)`, the agent's tools and the written files, on tiny boards made in `boards.py`; `test_torn.py` alone asks an inner function, and says why. `.venv/bin/python -m pytest -m 'not kicad'` is quick; without `-m` the real `kicad-cli` runs too. The tests run side by side in as many processes as the computer has room for, each with a server of its own, those with KiCad first (`side_by_side.py`; `--jobs 1`: one after the other). |

## Known limits

- Return-via distance is a straight line, not measured through copper.
- The hot loop is drawn and measured through pad centres, not along the routed copper.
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
- **In the real KiCad**, on 118 public boards: where fixes were offered and could be checked, writing them caused no new error that KiCad reports, and undoing them gave back the same file. On 24 boards the fixes could not be checked at first; most of the causes on our side are mended.

So check every suggestion, and the power stages, yourself. Apply changes to a copy of your board first.

No licence has been chosen yet.
