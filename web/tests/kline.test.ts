import assert from "node:assert/strict";
import test from "node:test";
import { apart, seenLine, waitLine, type Seen, type Sync, type Waits } from "../src/kline.ts";

const seen: Seen = { sync: "ok", why: "", at: "12:39", writing: "", kicad: "on", other: "", follow: true };
const idle: Waits = { job: "", settling: false, closing: false, paste: [], other: "", wrong: null, notes: 0, dropped: 0, reroute: "", seen: "" };
const c75 = { sheet: "sheet DAC", refs: ["C75"], copied: false };

test("green only when KiCad has this board and saves are followed", () => {
  const all: Sync[] = ["unknown", "ok", "busy", "stale", "unreadable", "offline", "other"];
  for (const sync of all) for (const kicad of ["on", "empty", "other", "off", "ask"] as const) for (const follow of [true, false]) for (const writing of ["", "Writing"])
    assert.equal(seenLine({ ...seen, sync, kicad, follow, writing }).dot === "good", sync === "ok" && kicad === "on" && follow && !writing, `${sync} ${kicad} ${follow}`);
});

test("a lost connection and an unreadable file are red and say so", () => {
  const off = seenLine({ ...seen, sync: "offline", writing: "Writing" });
  assert.deepEqual([off.dot, off.head], ["bad", "Connection lost"]);
  assert.match(off.rest, /may be old/);
  const bad = seenLine({ ...seen, sync: "unreadable" });
  assert.deepEqual([bad.dot, bad.act], ["bad", "reanalyse"]);
  assert.match(bad.rest, /12:39/); // which save is still on the page
});

test("each state has its words and its button", () => {
  assert.equal(seenLine(seen).label, "Go to KiCad");
  assert.deepEqual([seenLine({ ...seen, sync: "stale" }).act, seenLine({ ...seen, sync: "stale" }).dot], ["reanalyse", "need"]);
  assert.equal(seenLine({ ...seen, sync: "busy" }).dot, "busy");
  const other = seenLine({ ...seen, kicad: "other", other: "x.kicad_pcb" });
  assert.deepEqual([other.dot, other.label], ["need", "Switch KiCad"]);
  assert.match(other.rest, /x\.kicad_pcb/);
  assert.match(seenLine({ ...seen, kicad: "off" }).rest, /not connected/);
  assert.equal(seenLine({ ...seen, kicad: "ask" }).label, ""); // not known: no button
  assert.match(seenLine({ ...seen, follow: false }).head, /Not reading/);
});

test("every waiting state, amber, with the sheet named", () => {
  const w = (x: Partial<Waits>) => waitLine({ ...idle, ...x });
  const cases: [Partial<Waits>, RegExp, string, string][] = [
    [{ paste: [c75] }, /C75 is not in the schematic yet/, "sheet DAC", "show"],
    [{ paste: [{ ...c75, copied: true }] }, /Waiting for C75, saved on/, "sheet DAC", "copy"],
    [{ paste: [c75], closing: true }, /save and close the schematic/, "", "show"],
    [{ paste: [c75, { sheet: "sheet DSP", refs: ["C76"], copied: false }] }, /C75, C76 .*2 sheets/, "", "show"],
    [{ wrong: { refs: ["C75"], sheet: "sheet DAC", moving: false } }, /C75 is on the wrong sheet/, "", "show"],
    [{ wrong: { refs: ["C75"], sheet: "sheet DAC", moving: true } }, /C75 moves once the schematic is closed/, "sheet DAC", "show"],
    [{ other: "The schematic has unsaved edits" }, /unsaved edits/, "", "show"],
    [{ notes: 2 }, /2 things need you in Changes/, "", "show"],
    [{ dropped: 1 }, /One queued move was dropped/, "", "show"],
    [{ reroute: "ADC_CLK" }, /your save of the reroute: ADC_CLK/, "", ""],
  ];
  for (const [x, text, bold, act] of cases) {
    const l = w(x);
    assert.match(l.text, text);
    assert.deepEqual([l.kind, l.bold, l.act], ["need", bold, act], l.text);
    assert.ok(l.title, `the browser tab says it: ${l.text}`);
  }
});

test("work of the tool is not amber and leaves the browser tab alone", () => {
  for (const x of [{ job: "Adding the capacitors" }, { settling: true, paste: [c75] }]) {
    const l = waitLine({ ...idle, ...x });
    assert.deepEqual([l.kind, l.title], ["busy", ""]);
  }
});

test("nothing waits: the last thing that was seen", () => {
  assert.deepEqual([waitLine(idle).kind, waitLine(idle).text], ["", "Not waiting for anything"]);
  assert.equal(waitLine({ ...idle, seen: "C75 added to the schematic" }).text, "Last seen: C75 added to the schematic");
});

test("two boards of the same name are told apart by the folder that differs", () => {
  assert.deepEqual(apart("/x/u4/boardx/boardx.kicad_pcb", "/x/u5/boardx/boardx.kicad_pcb"), ["boardx.kicad_pcb in folder u4", "boardx.kicad_pcb in folder u5"]);
  assert.deepEqual(apart("/x/old/boardx.kicad_pcb", "/y/new/boardx.kicad_pcb"), ["boardx.kicad_pcb in folder old", "boardx.kicad_pcb in folder new"]);
  assert.deepEqual(apart("/x/u4/a.kicad_pcb", "/x/u4/b.kicad_pcb"), ["a.kicad_pcb", "b.kicad_pcb"]);
});

test("a wish that waits for the schematic to be closed says so", () => {
  assert.match(waitLine({ ...idle, notes: 1, closing: true }).text, /save and close the schematic/);
});
