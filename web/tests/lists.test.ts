// One entry per connector: its parts stay findings of their own.
import assert from "node:assert/strict";
import test from "node:test";
import { drawnOf, mainList, membersOf, noteTypes, partsOf, rowKey, rowOf, titleOf } from "../src/lists.ts";
import type { Analysis, Finding } from "../src/types.ts";

const entry = { id: "e1", connector: "J1", title: "J1: two things", parts: ["a", "b", "c"] };
const f = (id: string, more: Partial<Finding> = {}) =>
  ({ id, check: "io_ground", check_title: "Ground", key: id, title: id, list: "main", decision: null, merged_into: null, nets: [], refs: [], ...more }) as Finding;
const board = (...fs: Finding[]) => ({ findings: fs }) as unknown as Analysis;
const three = (d: Partial<Record<string, Finding["decision"]>> = {}) =>
  board(...["a", "b", "c"].map((id) => f(id, { entry, decision: d[id] ?? null })), f("a2", { merged_into: "a", entry: {} }), f("x"));
const ids = (fs: Finding[]) => fs.map((x) => x.id).join();

test("one row for the connector, the rest as before", () => {
  const a = three();
  a.findings[0].group = { id: "g", members: [{ id: "a" }, { id: "a2" }] as never };
  assert.equal(ids(mainList(a)), "a,x");
  assert.equal(ids(membersOf(a, a.findings[0])), "a,a2,b,c");
  assert.equal(titleOf(a, a.findings[1]), "J1: two things");
  assert.equal(rowOf(a, "a2")!.id, "a");
});

test("a part set aside leaves the others, and the entry goes only with its last part", () => {
  assert.equal(ids(mainList(three({ a: "skipped" }))), "b,x");
  assert.equal(partsOf(three({ a: "skipped" }), three().findings[1]).length, 3);
  assert.equal(ids(mainList(three({ a: "skipped", b: "skipped", c: "waived" }))), "x");
  assert.equal(rowKey(three(), three().findings[0]), rowKey(three({ a: "skipped" }), three().findings[1]));
});

test("a part you unticked is not drawn, and is again once ticked", () => {
  const all = three(), one = three({ b: "skipped" });
  assert.equal(ids(drawnOf(all, all.findings[0])), "a,b,c");
  assert.equal(ids(drawnOf(one, one.findings[0])), "a,c");
  const none = three({ a: "skipped", b: "skipped", c: "skipped" });
  assert.equal(ids(drawnOf(none, none.findings[0])), "");
  const alone = board(f("x", { decision: "skipped" }));
  assert.equal(ids(drawnOf(alone, alone.findings[0])), "x"); // no entry: opened to be looked at
});

test("a single part left is a plain finding again", () => {
  const a = three({ a: "waived", c: "waived" });
  assert.equal(ids(mainList(a)), "b,x");
  assert.equal(titleOf(a, a.findings[1]), "b");
});

test("an entry among the notes is counted once, under its own type", () => {
  const a = board(...["a", "b", "c"].map((id) => f(id, { entry, list: "notes" })), f("y", { list: "notes" }));
  assert.deepEqual(noteTypes(a).map((t) => [t.type, t.findings.length]), [["at_connector", 1], ["io_ground", 1]]);
});
