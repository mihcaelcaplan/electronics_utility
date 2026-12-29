// Which kind of work is on the page, what each tab counts, and the way back to the problem you came from.
// No page in here: web/tests runs it as it is.
export type Tab = "review" | "problems" | "loops" | "changes" | "shapes" | "setup" | "order" | "tests";
export const TABS: [Tab, string][] = [["review", "Review"], ["problems", "Rule checks"], ["loops", "Hot loops"], ["changes", "Changes"], ["shapes", "Shapes"], ["setup", "Setup"], ["order", "Order"], ["tests", "Tests"]];

/** need: waits for you (amber); bad: worse or failed (red); dash: not checked; "": only a number (grey). */
export interface Count { n: number | string; kind: "" | "need" | "bad" | "dash"; title: string }

const many = (n: number, one: string, more = one + "s") => `${n} ${n === 1 ? one : more}`;

export class Nav {
  tab: Tab = "review";
  from: string | null = null; // the problem whose link brought you here

  /** ``from``: the problem you leave by a link on its page; a click on a tab leaves none. */
  go(tab: Tab, from: string | null = null) {
    this.from = tab === "problems" ? null : from;
    this.tab = tab;
  }

}

/** The tab that this key opens from the tab in focus; null for any other key. */
export function tabForKey(key: string, at: Tab, tabs = TABS): Tab | null {
  const i = tabs.findIndex(([t]) => t === at), n = tabs.length;
  const j = ({ ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: n - 1 } as Record<string, number>)[key];
  return j == null ? null : tabs[(j + n) % n][0];
}

/** The problem before or after this one; null at the end. ``at``: its place, for one that is no longer in the list. */
export function neighbour(ids: string[], open: string | null, by: 1 | -1, at = -1): string | null {
  const i = open ? ids.indexOf(open) : -1;
  if (i >= 0) return ids[i + by] ?? null;
  if (at < 0) return ids[0] ?? null;
  return ids[by > 0 ? at : at - 1] ?? null; // it left: the next one has moved up to its place
}

export interface Counted {
  review?: { found: number; stale: boolean; failed: boolean };
  main: number;
  loops: { wait: number; blank: number; failed: string };
  waiting: number; // capacitors without a symbol, notes, moves that were dropped
  failed: boolean; // the last write
  ready: number; // fixes and moves to be written
  questions: number;
  fab: { picked: boolean; ran: boolean | null; under: number; atLeast: boolean; partly: boolean }; // ran null: being checked
}

export function counts(c: Counted): Record<Tab, Count | null> {
  const need = (n: number, title: string): Count | null => (n ? { n, kind: "need", title } : null);
  const { wait, blank, failed } = c.loops, f = c.fab;
  const r = c.review;
  return {
    review: !r ? null : r.failed ? { n: "!", kind: "bad", title: "The last review failed" } : r.stale ? { n: "?", kind: "dash", title: "The board was saved after the review" } : r.found ? { n: r.found, kind: "", title: `${many(r.found, "finding")} of the AI review` } : null,
    tests: null,
    shapes: null,
    problems: c.main ? { n: c.main, kind: "", title: `${many(c.main, "problem")} worth a look` } : null,
    loops: failed
      ? { n: "?", kind: "dash", title: `The hot loops could not be read: ${failed}` }
      : need(wait + blank, [wait ? `${wait} to confirm` : "", blank ? `${many(blank, "part")} with no known loop` : ""].filter(Boolean).join(", ")),
    changes: c.failed ? { n: "!", kind: "bad", title: "The last write failed" }
      : need(c.waiting, `${c.waiting} waiting for you`) ?? (c.ready ? { n: c.ready, kind: "", title: `${c.ready} in the batch to write` } : null),
    setup: need(c.questions, many(c.questions, "question")),
    order: !f.picked ? { n: "?", kind: "dash", title: "Not checked: no fab is picked" }
      : f.ran === null ? null
        : !f.ran ? { n: "?", kind: "dash", title: "The fab's limits could not be checked, which is not a pass" }
          : f.under ? { n: `${f.under}${f.atLeast ? "+" : ""}`, kind: "bad", title: `${f.atLeast ? "At least " : ""}${many(f.under, "place")} under the fab's published limits` }
            : f.partly ? { n: "?", kind: "dash", title: "Part of the board could not be checked" } : null,
  };
}
