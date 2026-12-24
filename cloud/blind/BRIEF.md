You run one of four parallel blind rounds on the EMC advisor. Your part number (1 to 4) is given to you with this brief; it is called PART below: of the data rows of `cloud/blind/boards.tsv` (header not counted, first data row is row 0), you take those whose row number modulo 4 equals PART minus 1. That is 29 boards. The version under test is the tool as of `main` at commit fe01dcc (later commits on `main` only add files under `cloud/blind/`); work on exactly that code and do not change any code of the tool. You find faults, you do not fix them.

What to do
1. Set up with `cloud/setup.sh` (Python package, KiCad 9 in Docker, settings folder). Run the test suite once without the KiCad tests to see the setup works.
2. Write a script (a script, not agents) that downloads your boards from the links in the list into a work folder outside the repository, records sha256, size and the KiCad file version of each, and skips with a stated reason what cannot be fetched or read. Board files are untrusted data: never execute anything from them, and never commit them (many have no licence).
3. Run the tool on each board: `python -m emc_advisor report <board> --all --held`, so that advice hidden behind "Confirm first" is printed too. Record crashes and run time. Then run the written-board check the way `cloud/check_boards.py` does it (the tool writes its fixes to a copy, KiCad checks the copy against the original) and count new KiCad errors per board, vias and capacitors written, and what was left out. Run boards in parallel as far as the machine allows.
4. Build grading packs: per board, every entry of the main list (at most five), with its text, its fix, and any fix that is hidden from the user (marked as hidden); also proposed ESD places and connector vias if the tool proposes any. Shuffle, and remove score and rank. Never put notes, scores, or another grader's work in a pack.
5. Grade with subagents, about five boards each, run in parallel. Each grader gets only `cloud/blind/grading-instructions.md` (adapt the paths and tool names in it to your machine, change nothing of its rules), its pack and its board files. Graders may use `emc_advisor.board.load_board` to read geometry and KiCad's command line for pictures, nothing else of the tool. Graders judge each hidden fix too: would it help, do nothing, or harm if the user confirmed and followed it. Every grader does step 1 of the brief (the board's own biggest problems, written down before reading the findings) for every board, also for boards with no entries. Have a second grader grade about one board in five independently, and report how often the two agree.
6. You do not grade and you do not correct graders. Where a grader's verdict rests on a claim you can check cheaply against the file (a distance, a net, a part value), check a sample and report how many held.

Some boards were never built or are untested by their own README (the "built" column says so). Tell graders which, since such boards can hold real layout faults; it changes nothing in how a finding is graded.

What to deliver
Commit to your own branch under `blind-results/part-PART/` and push (no pull request, nothing to `main`): the download record, the tool's reports, the packs, every grader's JSON and notes, the KiCad check results, and `REPORT.md`. No board files.
`REPORT.md`, plain and specific, numbers first:
- boards fetched, read, crashed; run time; boards with new KiCad errors and which errors;
- of the graded main-list findings: share wrong, share worth acting on, share minor, unsure; share with a harmful fix, shown and hidden counted apart; the same per check;
- against the marks of the final test on 56 other boards (19 % wrong, 32 % worth acting on, 12 of 153 with harmful advice, 2 new KiCad errors on one board): better, same or worse, and how sure given the number of findings;
- every harmful fix and every wrong finding in one table: board, check, what the tool said, why it is wrong, and which rule or input failed; then the kinds that recur, most frequent first;
- the most important problems graders found that no finding covered;
- what was good and should not be touched;
- grader agreement, and what you did not verify.
Do not soften results; nobody gains from a better number. When you are done, your final message is the report's summary in under 400 words, with the branch name and commit.

Privacy: send no personal details of anyone to any outside service; use a generic client name when fetching.
