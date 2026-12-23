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
const { ruleTags } = await import("../src/fab.ts");
const { counts, neighbour } = await import("../src/nav.ts");
const { seenLine } = await import("../src/kline.ts");
const { mainList, notesList } = await import("../src/lists.ts");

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

test("Next and Previous lead through the whole list and back", () => {
  const ids = ["a", "b", "c", "d"];
  for (const by of [1, -1] as const) {
    const seen: string[] = [];
    for (let at: string | null = by > 0 ? "a" : "d"; at && seen.length < 9; at = neighbour(ids, at, by)) seen.push(at);
    assert.deepEqual(seen, by > 0 ? ids : [...ids].reverse());
  }
});
