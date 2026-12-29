// The tab Shapes: the arcs drawn are the arcs meant, an old answer never shows, and nothing is written, or called checked, that is not.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { test } from "node:test";

registerHooks({
  resolve: (what, ctx, next) => next(/^\.\.?\//.test(what) && !/\.\w+$/.test(what) ? `${what}.ts` : what, ctx),
  load: (url, ctx, next) => (url.includes("/web/src/") ? { format: "module", shortCircuit: true, source: stripTypeScriptTypes(readFileSync(new URL(url), "utf8"), { mode: "transform" }) } : next(url, ctx)),
});
Object.assign(globalThis, { window: { addEventListener() {} }, document: { activeElement: null } });
const { aboutMirror, along, carry, circleOf, halves, Latest, outcome, outlineAt, symmetric, trace, whyNot, wrongNumber } = await import("../src/reshape.ts");
type P = [number, number];

const gap = (a: P, b: P) => Math.hypot(a[0] - b[0], a[1] - b[1]);
/** The spot a canvas pen reaches after the share ``t`` of the arc, by the rule of the canvas: growing angles unless anticlockwise. */
const penAt = (o: { c: P; r: number; from: number; to: number; anticlockwise: boolean }, t: number): P => {
  const tau = 2 * Math.PI, turn = o.anticlockwise ? -((((o.from - o.to) % tau) + tau) % tau) : (((o.to - o.from) % tau) + tau) % tau;
  return [o.c[0] + o.r * Math.cos(o.from + turn * t), o.c[1] + o.r * Math.sin(o.from + turn * t)];
};

test("an arc is drawn from its start through its middle to its end, whichever way round and however long", () => {
  for (const turn of [0.2, 1.5, 3, 3.5, 6, -0.2, -1.5, -3, -3.5, -6])
    for (const first of [0, 1, 2.5, 4, 5.9]) {
      const at = (a: number): P => [30 + 7 * Math.cos(a), -12 + 7 * Math.sin(a)];
      const p = { start: at(first), mid: at(first + turn * 0.4), end: at(first + turn) }, o = circleOf(p)!;
      assert.ok(gap(o.c, [30, -12]) < 1e-6 && Math.abs(o.r - 7) < 1e-6);
      for (const [t, spot] of [[0, p.start], [0.4, p.mid], [1, p.end]] as [number, P][]) assert.ok(gap(penAt(o, t), spot) < 1e-6, `${turn} ${first} ${t}`);
      for (const q of along([p])) assert.ok(Math.abs(gap(q, [30, -12]) - 7) < 1e-6);
    }
});

test("three points on a line are a straight piece, not a huge circle", () => {
  const drawn: string[] = [];
  const pen = { moveTo: () => drawn.push("move"), lineTo: (x: number, y: number) => drawn.push(`line ${x} ${y}`), arc: () => drawn.push("arc"), closePath: () => drawn.push("close") };
  trace(pen as never, [{ start: [0, 0], mid: [1, 1], end: [2, 2] }, { start: [2, 2], end: [0, 2] }]);
  assert.deepEqual(drawn, ["move", "line 2 2", "line 0 2", "close"]);
});

const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));

test("only the answer to the last question is handed on, in whatever order the answers come, and failures too", async () => {
  const pending: { q: number; ok: (n: number) => void; no: (e: Error) => void }[] = [], got: number[] = [], failed: string[] = [];
  const l = new Latest<number, number>((q) => new Promise((ok, no) => pending.push({ q, ok, no })), (a) => got.push(a), (e) => failed.push(e.message));
  l.ask(1, 0); await wait(5);
  l.ask(2, 0); await wait(5);
  l.ask(3, 0); await wait(5);
  assert.deepEqual(pending.map((p) => p.q), [1, 2, 3]);
  pending[1].ok(2); await wait(1);
  pending[0].no(new Error("old")); await wait(1);
  assert.deepEqual([got, failed, l.waiting], [[], [], true]);
  pending[2].ok(3); await wait(1);
  assert.deepEqual([got, failed, l.waiting], [[3], [], false]);
  l.ask(4, 0); await wait(5);
  l.stop();
  pending[3].ok(4); await wait(1);
  assert.deepEqual(got, [3]);
});

test("many changes in a short time are one question, and it is the last one", async () => {
  const asked: number[] = [];
  const l = new Latest<number, number>(async (q) => (asked.push(q), q), () => {}, () => {});
  for (let i = 0; i < 10; i++) l.ask(i, 20);
  await wait(60);
  assert.deepEqual(asked, [9]);
});

test("a nudge never lands on another point that has the same name", () => {
  const was = [{ id: "a", at: [0, 0] as P, kind: "corner" }, { id: "b", at: [5, 0] as P, kind: "corner" }, { id: "c", at: [5, 5] as P, kind: "corner" }];
  const now = [{ id: "a", at: [0, 0] as P, kind: "corner" }, { id: "b", at: [9, 9] as P, kind: "corner" }];
  assert.deepEqual(carry({ a: [1, 0], b: [6, 0], c: [6, 5] }, was, now), { a: [1, 0] });
});

const box = (x0: number, y0: number, x1: number, y1: number) => [[[x0, y0], [x1, y0]], [[x1, y0], [x1, y1]], [[x1, y1], [x0, y1]], [[x0, y1], [x0, y0]]].map(([start, end]) => ({ start: start as P, end: end as P }));
const line = box(0, 0, 10, 10);

test("a click finds the zone round the spot, the small one before the large one behind it, and never one that is hidden", () => {
  const zones = [{ uuid: "big", net: "GND", layers: ["F.Cu"], outlines: [box(0, 0, 100, 100)] }, { uuid: "small", net: "VCC", layers: ["F.Cu"], outlines: [box(10, 10, 20, 20)] }, { uuid: "back", net: "SW", layers: ["B.Cu"], outlines: [box(14, 14, 16, 16)] }];
  const first = outlineAt(zones, [15, 15], ["F.Cu"], null), second = outlineAt(zones, [15, 15], ["F.Cu"], first);
  assert.deepEqual([first?.zone, second?.zone], ["small", "big"]);
  assert.equal(outlineAt(zones, [150, 15], ["F.Cu", "B.Cu"], null), null);
});

test("the halves have the names they have on the screen, whichever way the axis points", () => {
  const of = (direction: P) => halves({ point: [0, 0], direction, what: "" });
  assert.deepEqual(of([0, -1]), { left: "left half", right: "right half" });
  assert.deepEqual(of([1, 0]), { left: "upper half", right: "lower half" });
  assert.deepEqual(of([0, 3]), { left: "right half", right: "left half" });
  assert.deepEqual(of([1, -1]), { left: "upper left half", right: "lower right half" });
});

test("a mirroring that was refused is seen from the outline, and its reason is told apart from the other notes", () => {
  const upright = { point: [5, 0] as P, direction: [0, -1] as P, what: "" }, r = 2, k = r * Math.SQRT1_2;
  const round = [{ start: [2, 0] as P, end: [8, 0] as P }, { start: [8, 0] as P, mid: [8 + k, r - k] as P, end: [10, 2] as P }, { start: [10, 2] as P, end: [10, 9] as P }, { start: [10, 9] as P, end: [0, 9] as P }, { start: [0, 9] as P, end: [0, 2] as P }, { start: [0, 2] as P, mid: [2 - k, r - k] as P, end: [2, 0] as P }];
  assert.ok(symmetric(round, upright));
  assert.ok(symmetric(line, { ...upright, direction: [1, 1], point: [0, 0] }));
  assert.ok(!symmetric(round, { ...upright, point: [6, 0] }));
  assert.ok(!symmetric(round, { ...upright, point: [0, 4.5], direction: [1, 0] }));
  assert.ok(!symmetric(line, { ...upright, point: [30, 0] })); // wholly on one side
  const why = ["Not mirrored: the mirrored outline would lie across itself.", "The outline lies wholly on one side of this axis, so it has no symmetric form about it.", "Next to nothing of the outline lies on the side to keep. Keep the other side."];
  assert.deepEqual(aboutMirror(["Six corners rounded.", ...why]), why);
});

test("nothing can be written but the outline that is shown, whole, wanted and free of problems", () => {
  const other = box(0, 0, 10, 11), ok = { answer: { outline: other, problems: [] }, now: line, waiting: false, wrong: "", writing: false, blocked: "" };
  assert.equal(whyNot(ok), "");
  for (const bad of [{ answer: null }, { answer: { outline: other, problems: ["leaves the board"] } }, { answer: { outline: line, problems: [] } }, { waiting: true }, { wrong: "x" }, { writing: true }, { blocked: "KiCad" }])
    assert.notEqual(whyNot({ ...ok, ...bad }), "", JSON.stringify(bad));
});

test("a field that is empty or makes no sense is not asked about", () => {
  assert.equal(wrongNumber({ tolerance_mm: 0.1, min_radius_mm: 0 }), "");
  for (const [tolerance_mm, min_radius_mm] of [[NaN, 0], [0, 0], [-1, 0], [0.1, NaN], [0.1, -1]]) assert.notEqual(wrongNumber({ tolerance_mm, min_radius_mm }), "");
});

test("only a write with a check that found nothing is green; nothing written is never called written", () => {
  const clean = { errors: [], warnings: [], filled: "kicad" as const };
  assert.equal(outcome({ written: true, check: clean }).kind, "ok");
  for (const check of [undefined, null, { ...clean, errors: ["short"] }, { ...clean, warnings: ["thin"] }]) assert.notEqual(outcome({ written: true, check }).kind, "ok");
  assert.match(outcome({ written: true }).text, /did not report/);
  const no = outcome({ written: false, why: "a new short", check: clean });
  assert.notEqual(no.kind, "ok");
  assert.match(no.text, /Nothing was written/);
  assert.ok(no.more.includes("a new short"));
  assert.match(outcome({ written: true, check: { ...clean, filled: "cut" } }).more.join(), /refill/i);
});
