// The page's few pure pieces, only where a wrong word or colour would mislead: "not checked" must not look like "passed", and
// "following" must not be said when it is not so. Everything else on the page is better tried by hand.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { test } from "node:test";

// As Vite does: imports without ".ts", and TypeScript that needs more than its types taken out
registerHooks({
  resolve: (what, ctx, next) => next(/^\.\.?\//.test(what) && !/\.\w+$/.test(what) ? `${what}.ts` : what, ctx),
  load: (url, ctx, next) => (url.includes("/web/src/") ? { format: "module", shortCircuit: true, source: stripTypeScriptTypes(readFileSync(new URL(url), "utf8"), { mode: "transform" }) } : next(url, ctx)),
});
Object.assign(globalThis, { window: { addEventListener() {} }, document: { activeElement: null } });
const { densityHtml, scoreAt } = await import("../src/density.ts");
const { ruleTags } = await import("../src/fab.ts");
const { counts, neighbour } = await import("../src/nav.ts");
const { seenLine } = await import("../src/kline.ts");
const { mainList, notesList, sorted } = await import("../src/lists.ts");
const { MORE_SUPPLIES, netTint } = await import("../src/nettint.ts");

const rules = (project: string, fab: string) => ({ project, fab, reason: "KiCad crashed", notes: [], rejected: [], warned: "" }) as never;

test("a rule check that did not run, or is still running, is never shown as passed or in green", () => {
  for (const project of ["pending", "not_run", "failed"])
    for (const fab of ["pending", "not_run", "failed", "none"]) {
      const html = ruleTags(rules(project, fab), "JLCPCB");
      assert.doesNotMatch(html, /passed|good/);
    }
  assert.doesNotMatch(ruleTags(null, "JLCPCB"), /passed|good/);
  assert.match(ruleTags(rules("passed", "passed"), "JLCPCB"), /passed/);
});

test("the Order tab says so when nothing was held against a fab, or only a part", () => {
  const at = (fab: object) => counts({ main: 0, loops: { wait: 0, blank: 0, failed: "" }, waiting: 0, failed: false, ready: 0, questions: 0, fab: { picked: true, ran: true, under: 0, atLeast: false, partly: false, ...fab } as never }).order;
  for (const fab of [{ picked: false }, { ran: false }, { partly: true }]) assert.equal(at(fab)?.kind, "dash", JSON.stringify(fab));
  assert.equal(at({ under: 3 })?.kind, "bad");
  assert.equal(at({}), null);
});

test("the line about KiCad is green only while the page matches the file and KiCad has this board", () => {
  for (const sync of ["unknown", "ok", "busy", "stale", "unreadable", "offline", "other"] as const)
    for (const kicad of ["on", "empty", "other", "off", "ask"] as const)
      for (const follow of [true, false]) {
        const { dot } = seenLine({ sync, kicad, follow, why: "", at: "12:39", writing: "", other: "" });
        assert.equal(dot === "good", sync === "ok" && kicad === "on" && follow, `${sync} ${kicad} ${follow}`);
      }
});

test("every finding is in one of the two lists, unless the user set it aside or another stands for it", () => {
  const f = (id: string, list: string, more = {}) => ({ id, list, check: "return_via", key: id, decision: null, ...more });
  const findings = [f("a", "main"), f("b", "notes"), f("c", "main", { decision: "waived" }), f("d", "notes", { merged_into: "a" }), f("e", "main", { decision: "accepted" })];
  const a = { findings } as never;
  assert.deepEqual([...mainList(a), ...notesList(a)].map((x) => x.id).sort(), ["a", "b", "e"]);
  assert.ok(!mainList(a).some((x) => notesList(a).includes(x)));
});

test("Claude's word moves rows but loses none, and never outranks what the user did or an older file", () => {
  const f = (id: string, list: string, more = {}) => ({ id, list, check: "return_via", key: id, decision: null, ...more });
  const findings = [f("part", "main"), f("skip", "main"), f("raised", "main"), f("chosen", "main", { decision: "accepted" }), f("unjudged", "main"), f("group", "main", { group: { members: [{ id: "group" }, { id: "partner" }] } }),
    f("partner", "main", { group: { members: [] } }), f("low", "notes"), f("look", "notes"), f("waived", "main", { decision: "waived" })];
  const a = { findings } as never, skip = { verdict: "skip", finding: "", reason: "slow" };
  const said = { raised: ["raised"], stale: false, verdicts: { part: { verdict: "part", finding: "r1", reason: "" }, skip, raised: skip, chosen: skip, group: skip, partner: { verdict: "look", finding: "", reason: "x" }, low: skip, look: { verdict: "look", finding: "", reason: "x" } } } as never;
  const ids = (s: ReturnType<typeof sorted>) => Object.fromEntries(Object.entries(s).map(([k, v]) => [k, v.map((x) => x.id)]));
  const got = ids(sorted(a, said));
  assert.deepEqual(got, { up: ["part", "raised", "chosen", "unjudged", "group", "partner"], look: ["look"], low: ["skip"], notes: ["low"] });
  const all = [...mainList(a), ...notesList(a)].map((x) => x.id).sort();
  assert.deepEqual(Object.values(got).flat().sort(), all);
  for (const none of [null, { ...(said as object), stale: true } as never]) {
    const s = ids(sorted(a, none));
    assert.deepEqual([s.up, s.low, s.look], [mainList(a).map((x) => x.id), [], []]);
  }
});

test("Next and Previous lead through the whole list and back", () => {
  const ids = ["a", "b", "c", "d"];
  for (const by of [1, -1] as const) {
    const seen: string[] = [];
    for (let at: string | null = by > 0 ? "a" : "d"; at && seen.length < 9; at = neighbour(ids, at, by)) seen.push(at);
    assert.deepEqual(seen, by > 0 ? ids : [...ids].reverse());
  }
});

test("coloured by net, two supplies never look like one, unless the key says so", () => {
  const n = 40, nets = ["", "GND", "SIG", ...Array.from({ length: n }, (_, i) => `V${i}`)];
  const zones = nets.map((_, i) => ({ n: i, poly: [[0, 0, i, 0, i, 1, 0, 1]] }));
  const roles = Object.fromEntries(nets.slice(1).map((x) => [x, { role: x === "GND" ? "ground" : x === "SIG" ? "clock" : "power", display: x }]));
  const t = netTint({ nets, layers: { "F.Cu": { zones, tracks: [], pads: [] } } }, roles);
  assert.equal(t.of[2], undefined); // a signal has no colour of its own
  const own = nets.map((_, i) => t.of[i]).filter((c) => c && c !== MORE_SUPPLIES);
  assert.equal(new Set(own).size, own.length);
  const rest = nets.map((_, i) => i).filter((i) => t.of[i] === MORE_SUPPLIES);
  assert.deepEqual(t.key.find((k) => k.colour === MORE_SUPPLIES)!.nets.toSorted((a, b) => a - b), rest);
  assert.equal(own.length + rest.length, n + 1);
});

const { body, tags } = await import("../src/review.ts");
const { totals } = await import("../src/graded.ts");
const found = (more = {}) => ({ id: "r1", title: "t", importance: "must_fix", kind: "emc", problem: "<img src=x>", why: "", action: "", confidence: "sure", check: "", refs: [], nets: [], tool_findings: [], unproven: [], evidence: [{ id: "m1", asked: "net: <b>", text: "<script>" }], shapes: [], bbox: null, ...more }) as never;

test("a number that no measurement holds is said beside the finding, and text from the review cannot become part of the page", () => {
  assert.doesNotMatch(tags(found()), /Not measured/);
  assert.match(tags(found({ unproven: ["7.31 mm"] })), /tag bad">Not measured: 7\.31 mm/);
  assert.doesNotMatch(body(found()), /<img|<script|<b>net|net: <b>/);
});

test("the two tools are compared only on boards that were reviewed and marked to the end", () => {
  const row = (more: object) => ({ slug: "a", path: "", reviewed: true, ai: 2, marked: 2, ai_act: 1, ai_wrong: 0, ai_must: 1, must: 2, tool_must: 0, tool: 4, tool_act: 1, tool_wrong: 1, ...more }) as never;
  assert.equal(totals([row({ marked: 1 }), row({ reviewed: false, ai: 0, marked: 0 })]).html, "");
  const t = totals([row({}), row({ marked: 1, tool: 100, must: 50 })]);
  assert.equal(t.boards, 1);
  assert.match(t.html, /1 of 2 \(50 %\).*0 of 2 \(0 %\).*1 of 2 \(50 %\)/s);
  assert.match(t.html, /1 of 4 \(25 %\)/);
});

test("the stitching slider shows the vias that a density needs, and the plan's own numbers where it stands", () => {
  const via = (x: number) => ({ at: [x, 0], size: 0.6, drill: 0.3, note: "" });
  // x, y, needed for, farthest left alone, with the others, mm² beyond 5 mm
  const steps = [[1, 0, 9, 7, 7, 40], [2, 0, 7, 4.5, 4.5, 0], [3, 0, 4.5, 3.2, 3.2, 0], [4, 0, 3.2, 2, 2, 0]];
  const plan = (mm: number, n: number, shown: number | null) =>
    ({ vias: steps.slice(0, n).map((s) => via(s[0])), unit: "mm", after: steps[n - 1][3], also: { after: 0 }, density: { mm, rule: 5, floor: 2, shown, steps } }) as never;
  for (let mm = 2; mm <= 5; mm += 0.25) {
    const s = scoreAt(plan(5, 2, null), mm);
    assert.ok(s.farthest <= mm, `${mm}`);
    assert.ok(s.vias.length === 1 || steps[s.vias.length - 2][3] > mm, `${mm}`); // one fewer would not do
  }
  // KiCad left one via out: the page says how many there are, not how many there were to be
  const less = plan(3, 3, 4);
  assert.equal(scoreAt(less, 3).vias.length, 3);
  assert.match(densityHtml(less, 3, false), /4 vias were shown.*3 are planned/);
  assert.doesNotMatch(densityHtml(plan(3, 4, 4), 3, false), /were shown/);
});
