// The pictures of the layers: what is drawn again, what is thrown away, and when they are swapped.
import assert from "node:assert/strict";
import test from "node:test";
import { Copper, type Cam, type Job } from "../src/copper.ts";
import type { BoardGeom } from "../src/types.ts";

class FakeWorker {
  static all: FakeWorker[] = [];
  onmessage: (e: { data: unknown }) => void = () => {};
  sent: { kind: string; jobs?: Job[]; cam?: Cam }[] = [];
  constructor() { FakeWorker.all.push(this); }
  postMessage(m: never) { this.sent.push(m); }
  terminate() {}
}
const layers = ["F.Cu", "In1.Cu", "B.Cu"];
const cam = (x = 0): Cam => ({ s: 2, x, y: 0, w: 10, h: 10, px: 1 });
const board = (sha1: string) => ({ sha1, copper_layers: layers, layers: Object.fromEntries(layers.map((l) => [l, { tracks: [], pads: [], zones: [] }])) }) as unknown as BoardGeom;

function setup() {
  FakeWorker.all = [];
  Object.assign(globalThis, { Worker: FakeWorker });
  let ready = 0, open = 0;
  const c = new Copper(() => ready++);
  c.setBoard(board("a"), true);
  const asked = () => FakeWorker.all.flatMap((w) => w.sent.splice(0).flatMap((m) => (m.kind === "draw" ? m.jobs!.map((j) => ({ w, j, cam: m.cam! })) : [])));
  const answer = (xs: ReturnType<typeof asked>) => xs.forEach(({ w, j, cam }) => (open++, w.onmessage({ data: { key: j.key, layer: j.layer, cam, bmp: { close: () => open-- } } })));
  return { c, asked, answer, ready: () => ready, open: () => open };
}

test("swapped in together, and asked for once", () => {
  const { c, asked, answer, ready } = setup();
  assert.equal(c.ask(layers, cam(), true, null), false);
  assert.equal(c.ask(layers, cam(), true, null), false);
  const a = asked();
  assert.deepEqual(a.map((x) => x.j.layer).sort(), [...layers].sort());
  answer(a.slice(0, 2));
  assert.equal(c.sheets, null);
  answer(a.slice(2));
  assert.equal(ready(), 1);
  assert.equal(c.ask(layers, cam(), true, null), true);
});

test("a layer hidden and shown again is not drawn again; one that was hidden meanwhile is", () => {
  const { c, asked, answer } = setup();
  c.ask(layers, cam(), true, null);
  answer(asked());
  assert.equal(c.ask(["F.Cu"], cam(), true, null), true);
  assert.equal(c.ask(layers, cam(), true, null), true);
  assert.equal(asked().length, 0);
  c.ask(["F.Cu"], cam(5), true, null);
  answer(asked());
  assert.equal(c.ask(layers, cam(5), true, null), false);
  assert.deepEqual(asked().map((x) => x.j.layer).sort(), ["B.Cu", "In1.Cu"]);
});

test("late pictures of an earlier place or an earlier board are thrown away, and none is kept open", () => {
  const { c, asked, answer, open } = setup();
  c.ask(layers, cam(), true, null);
  const first = asked();
  c.ask(layers, cam(1), true, null);
  answer(first);
  assert.equal(c.sheets, null);
  assert.equal(open(), 0);
  const second = asked();
  answer(second.slice(0, 1));
  c.setBoard(board("b"), false);
  answer(second.slice(1));
  assert.equal(open(), 0);
  c.ask(layers, cam(1), true, null);
  answer(asked());
  assert.equal(c.sheets!.rev, c.rev);
  assert.equal(open(), 3);
  c.ask(layers, cam(2), true, null);
  answer(asked());
  assert.equal(open(), 3);
});
