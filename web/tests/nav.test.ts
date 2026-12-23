// node --test web/tests/*.test.ts   (Node 23.6 or newer, no packages)
import assert from "node:assert/strict";
import test from "node:test";
import { counts, Nav, neighbour, tabForKey, TABS, type Counted } from "../src/nav.ts";

const none: Counted = { main: 0, loops: { wait: 0, blank: 0, failed: "" }, waiting: 0, failed: false, ready: 0, questions: 0, fab: { picked: true, ran: true, under: 0, atLeast: false, partly: false } };

test("five tabs, in this order", () => assert.deepEqual(TABS.map(([, n]) => n), ["Problems", "Hot loops", "Changes", "Setup", "Order"]));

test("a link on a problem's page leads back to it, a click on a tab does not", () => {
  const n = new Nav();
  n.go("setup", "a");
  assert.equal(n.from, "a");
  n.go("order", n.from);
  assert.equal(n.from, "a");
  n.go("problems", "a");
  assert.equal(n.from, null);
  n.go("changes");
  assert.equal(n.from, null);
});

test("arrow keys go round the tabs, Home and End to the ends", () => {
  assert.equal(tabForKey("ArrowRight", "problems"), "loops");
  assert.equal(tabForKey("ArrowRight", "order"), "problems");
  assert.equal(tabForKey("ArrowLeft", "problems"), "order");
  assert.equal(tabForKey("Home", "setup"), "problems");
  assert.equal(tabForKey("End", "setup"), "order");
  for (const k of ["j", "Enter", " ", "Tab"]) assert.equal(tabForKey(k, "setup"), null);
});

test("previous and next stop at the ends", () => {
  const ids = ["a", "b", "c"];
  assert.equal(neighbour(ids, "b", 1), "c");
  assert.equal(neighbour(ids, "b", -1), "a");
  assert.equal(neighbour(ids, "c", 1), null);
  assert.equal(neighbour(ids, "a", -1), null);
  assert.equal(neighbour(ids, null, 1), "a");
  assert.equal(neighbour([], null, 1), null);
});

test("from a problem that left the list, next is the one that moved up to its place", () => {
  assert.equal(neighbour(["a", "c"], null, 1, 1), "c"); // b was second
  assert.equal(neighbour(["a", "c"], null, -1, 1), "a");
  assert.equal(neighbour(["b", "c"], null, -1, 0), null);
  assert.equal(neighbour(["a"], null, 1, 1), null);
});

test("nothing to say, no counts", () => assert.deepEqual(counts(none), { problems: null, loops: null, changes: null, setup: null, order: null }));

test("what needs you is amber, a plain number is grey", () => {
  const c = counts({ ...none, main: 3, loops: { wait: 2, blank: 1, failed: "" }, questions: 1, ready: 4 });
  assert.deepEqual([c.problems!.kind, c.problems!.n], ["", 3]);
  assert.deepEqual([c.loops!.kind, c.loops!.n, c.loops!.title], ["need", 3, "2 to confirm, 1 part with no known loop"]);
  assert.deepEqual([c.setup!.kind, c.setup!.title], ["need", "1 question"]);
  assert.deepEqual([c.changes!.kind, c.changes!.n], ["", 4]);
});

test("in Changes a failed write comes first, then what waits, then what is ready", () => {
  assert.equal(counts({ ...none, failed: true, waiting: 1, ready: 2 }).changes!.kind, "bad");
  assert.deepEqual([counts({ ...none, waiting: 1, ready: 2 }).changes!.kind, counts({ ...none, waiting: 1, ready: 2 }).changes!.n], ["need", 1]);
});

test("not checked is dashed and never without a mark", () => {
  const f = (x: Partial<Counted["fab"]>) => counts({ ...none, fab: { ...none.fab, ...x } }).order;
  for (const x of [{ picked: false, ran: null }, { ran: false }, { partly: true }]) assert.equal(f(x)!.kind, "dash");
  assert.match(f({ ran: false })!.title, /not a pass/);
  assert.deepEqual([f({ under: 11 })!.kind, f({ under: 11 })!.n], ["bad", "11"]);
  assert.equal(f({ under: 11, atLeast: true })!.n, "11+");
  assert.equal(f({ ran: null }), null); // being checked
  assert.equal(counts({ ...none, loops: { wait: 0, blank: 0, failed: "HTTP 500" } }).loops!.kind, "dash");
});
