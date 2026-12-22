// The fab's published rules: which one is picked, what a fix has passed, and the board as it is.
import { inUse, setHtml } from "./live";
import type { Analysis, FabCategory, RuleNote, RulesPassed } from "./types";

function esc(s: string): string {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);
}

const TAG: Record<string, [string, string]> = {
  passed: ["good", "passed"],
  pending: ["warn", "checking…"],
  failed: ["bad", "broken"],
  not_run: ["off", "could not be checked"],
};

/** One tag for the project's rules and, with a fab picked, one for the fab's. */
export function ruleTags(r: RulesPassed | null | undefined, fab: string): string {
  const tag = (who: string, state: string, title: string) => `<span class="tag ${TAG[state][0]}" title="${esc(title)}">${esc(who)}: ${TAG[state][1]}</span>`;
  const p = r?.project ?? "pending";
  const f = r?.fab ?? (fab ? "pending" : "none");
  const why = r?.reason ?? "";
  return (
    tag("Project rules", p, p === "passed" ? "KiCad's design rule check, with this project's Board Setup and custom rules, finds no error in it" : why) +
    (p === "passed" && r?.warned ? ` <span class="small muted" title="Warnings of this project's own rules that this adds. They reject nothing.">${esc(r.warned)}</span>` : "") +
    (f === "none" || !fab ? "" : tag(`${fab} rules`, f, f === "passed" ? `Passes the published rules we check. ${fab}'s own check comes last.` : why))
  );
}

const NOTE: Record<RuleNote["kind"], (fab: string) => string> = {
  fab_error: (fab) => `Breaks a ${fab} rule`,
  project_error: () => "Breaks a project rule",
  project_warning: () => "Project warning",
  cost_note: (fab) => `May cost extra at ${fab}`,
  recommended_note: (fab) => `Below what ${fab} recommends`,
  unclear_note: (fab) => `Unclear at ${fab}`,
  cut_note: () => "Incomplete",
  notes_missing: () => "Incomplete",
};
const ORDER = Object.keys(NOTE) as RuleNote["kind"][];

function noteList(notes: RuleNote[], fab: string): string {
  return ORDER.filter((k) => notes.some((n) => n.kind === k))
    .map((k) => {
      const of = notes.filter((n) => n.kind === k);
      return `<li class="n-${k}"><b>${esc(NOTE[k](fab || "the fab"))}:</b> ${of.slice(0, 3).map((n) => esc(n.text)).join("; ")}${of.length > 3 ? ` and ${of.length - 3} more` : ""}</li>`;
    })
    .join("");
}

/** Why it could not be checked, what it breaks or costs, and what was tried before. */
export function ruleNotes(r: RulesPassed, fab: string): string {
  const could = r.project === "not_run" || r.fab === "not_run";
  const gone = r.rejected.length ? `<details class="small muted"><summary>Earlier spots for this fix broke a rule</summary><ul class="assume">${noteList(r.rejected, fab)}</ul></details>` : "";
  return `${could ? `<div class="notrun" role="status"><b>${r.reason.startsWith("every version") ? "Not passed." : "Could not be checked. This is not a pass."}</b> ${esc(r.reason.charAt(0).toUpperCase() + r.reason.slice(1))} <button class="linkbtn" data-retry-check>Check again</button></div>` : ""}
    ${r.notes.length ? `<ul class="assume rnotes">${noteList(r.notes, fab)}</ul>` : ""}${gone}`;
}

// ---- picking a fab --------------------------------------------------------------------------------

/** The line in the setup card. */
export function fabLine(a: Analysis): string {
  const f = a.fab;
  if (f.build) return f.name!;
  return `not checked against a fab`;
}

export function openFab(dlg: HTMLDialogElement, a: Analysis, save: (build: string) => Promise<string>): void {
  const f = a.fab;
  const n = a.board.copper_layers.length;
  const link = (b: { source: string; fab: string; read_on: string }) => `<a href="${esc(b.source)}" target="_blank" rel="noreferrer">${esc(b.fab)}'s page</a>, read ${esc(b.read_on)}`;
  const list = (title: string, rows: { title: string; value?: string; why: string }[]) =>
    rows.length ? `<details class="small"><summary>${title} (${rows.length})</summary><ul class="assume">${rows.map((x) => `<li><b>${esc(x.title)}</b>${x.value ? ` ${esc(x.value)}` : ""}: ${esc(x.why)}</li>`).join("")}</ul></details>` : "";
  dlg.innerHTML = `
    <div class="pd-head"><b>Fab rules</b><span class="muted small">With a fab picked, a fix is offered only if it passes this project's rules and that fab's published rules, whichever is stricter. Kept for this board.</span></div>
    <div class="pd-body">
      <div class="pd-list">
        <label class="pd-opt"><input type="radio" name="fab" value="" ${f.build ? "" : "checked"}><b>None</b><span class="muted small">not checked against a fab; fixes pass this project's rules only</span></label>
        ${f.options
          .map(
            (b) => `<label class="pd-opt"><input type="radio" name="fab" value="${esc(b.id)}" ${f.build === b.id ? "checked" : ""}><b>${esc(b.name)}</b>${b.id === f.suggested ? ` <span class="tag good">fits your ${n}-layer board</span>` : ""}
              <span class="muted small">${link(b)}</span></label>`,
          )
          .join("")}
      </div>
      ${f.options.length ? "" : `<p class="muted small">There are no published rules here for a ${n}-layer board yet.</p>`}
      ${f.build ? list("Published rules that are not checked", f.not_checked ?? []) + list("What the page does not say", f.unknown ?? []) : ""}
      <p class="muted small">${esc(f.last_gate)}</p>
      <p class="error-text small" role="alert" data-error></p>
    </div>
    <div class="pd-foot"><button class="btn" data-close>Cancel</button><button class="btn primary" data-save>Use this</button></div>`;
  if (!dlg.open) dlg.showModal();
  dlg.querySelector("[data-close]")!.addEventListener("click", () => dlg.close());
  const button = dlg.querySelector<HTMLButtonElement>("[data-save]")!;
  button.addEventListener("click", async () => {
    button.disabled = true;
    button.textContent = "Planning the fixes again…";
    const why = await save(dlg.querySelector<HTMLInputElement>('input[name="fab"]:checked')?.value ?? "");
    if (!why) return dlg.close();
    dlg.querySelector("[data-error]")!.textContent = why;
    button.disabled = false;
    button.textContent = "Use this";
  });
}

// ---- before ordering --------------------------------------------------------------------------------

interface OrderHost {
  analysis: () => Analysis | null;
  pick: () => void;
  retry: () => void;
  show: (at: [number, number], label: string) => void;
}

const GROUP: [FabCategory["kind"], (fab: string) => string][] = [
  ["hard", (fab) => `Under ${fab}'s published limits`],
  ["cost", (fab) => `May cost extra at ${fab}`],
  ["recommended", (fab) => `Below what ${fab} recommends`],
  ["unclear", () => "The page does not say which limit applies"],
];

/** The section "Before ordering": the board as saved, against the fab picked in Setup. */
export class Ordering {
  private open = false;
  private spot: Record<string, number> = {}; // limit -> the example shown last
  private board = "";

  constructor(private host: OrderHost, private el: HTMLElement) {}

  render() {
    const a = this.host.analysis();
    if (!a) return void setHtml(this.el, "");
    if (inUse(this.el, () => this.render())) return;
    if (this.board !== a.board.path) {
      this.board = a.board.path;
      this.spot = {};
      this.open = false;
    }
    const f = a.fab;
    const s = f.order?.summary;
    const fab = f.fab ?? "";
    const unchecked = s?.not_checked ?? f.not_checked ?? [];
    let line: string, dot: string, body = "";
    if (!f.build) {
      [dot, line] = ["idle", "not checked against a fab"];
      body = `<p>Fixes pass this project's rules only, and nothing is known about what a fab would accept. <button class="linkbtn" data-pick>Pick a fab…</button></p>`;
    } else if (!s) {
      [dot, line] = ["warn", `checking the board against ${esc(fab)}'s published rules…`];
      body = `<p>This can take a few minutes on a large board. <button class="linkbtn" data-stop-check>Stop</button></p>`;
    } else {
      const [hard, ...rest] = GROUP.map(([k]) => s.categories.filter((c) => c.kind === k));
      const more = rest.reduce((t, c) => t + c.length, 0);
      [dot, line] = !s.ran
        ? ["off", "could not be checked, which is not a pass"]
        : s.meets === false
          ? ["bad", `${hard.some((c) => c.at_least) ? "at least " : ""}${s.hard_count} place${s.hard_count === 1 ? "" : "s"} under ${esc(fab)}'s published limits`]
          : s.meets
            ? ["good", `passes the published rules we check${more ? ", with notes" : ""}`]
            : ["warn", "nothing found, but part of the board could not be checked"];
      body = `<p>${esc(s.message)}${s.ran ? "" : ` <button class="linkbtn" data-retry>Check again</button>`}</p>
        ${s.incomplete?.length ? `<ul class="assume">${s.incomplete.map((x) => `<li><b>Not checked: ${esc(x.title)}</b>${x.value ? ` (${esc(x.value)})` : ""}. ${esc(x.why)}</li>`).join("")}</ul>` : ""}
        ${s.ran && !s.notes_ran ? `<p class="warn-text">Cost notes, recommendations and unclear rules could not be checked this time.</p>` : ""}
        ${GROUP.map(([k, title]) => this.group(title(fab), s.categories.filter((c) => c.kind === k))).join("")}
        ${unchecked.length ? `<details><summary class="muted">${unchecked.length} published rules are not checked here</summary><ul class="assume">${unchecked.map((x) => `<li><b>${esc(x.title)}</b>${x.value ? ` ${esc(x.value)}` : ""}${x.why ? `: ${esc(x.why)}` : ""}</li>`).join("")}</ul></details>` : ""}`;
    }
    const html = `<details ${this.open ? "open" : ""} data-order><summary><span class="dot ${dot}"></span><b>Before ordering</b> <span class="muted">${line}</span></summary>
      <div class="obody">${body}<p class="muted">${esc(f.last_gate)}</p></div></details>`;
    if (!setHtml(this.el, html)) return;
    this.el.querySelector<HTMLDetailsElement>("[data-order]")!.addEventListener("toggle", (e) => (this.open = (e.target as HTMLDetailsElement).open));
    this.el.querySelector("[data-pick]")?.addEventListener("click", () => this.host.pick());
    this.el.querySelector("[data-retry]")?.addEventListener("click", () => this.host.retry());
    this.el.querySelectorAll<HTMLButtonElement>("[data-spot]").forEach((b) =>
      b.addEventListener("click", () => {
        const c = s!.categories.find((x) => x.limit === b.dataset.spot)!;
        const k = (this.spot[c.limit] = ((this.spot[c.limit] ?? -1) + 1) % c.examples.length);
        const ex = c.examples[k];
        const at = ex.items.find((i) => i.pos)?.pos;
        if (at) this.host.show([at.x, at.y], ex.description || `${c.title}${ex.actual != null ? ` ${ex.actual.toFixed(3)} ${c.unit ?? "mm"}` : ""}`);
        b.textContent = c.examples.length > 1 ? `Show next (${k + 1} of ${c.examples.length})` : "Show";
      }),
    );
  }

  private group(title: string, cats: FabCategory[]): string {
    if (!cats.length) return "";
    const row = (c: FabCategory) => {
      const small = c.smallest != null ? ` · smallest ${c.smallest.toFixed(3)} ${esc(c.unit ?? "mm")}` : "";
      const ask = c.kind === "cost" ? "" : ` · ${c.kind === "recommended" ? "recommended" : "limit"} ${c.required} ${esc(c.unit ?? "mm")}`;
      const spots = c.examples.some((x) => x.items.some((i) => i.pos));
      return `<li><b>${esc(c.title)}</b> ${c.at_least ? "at least " : ""}${c.count}×<span class="muted">${small}${ask}</span>
        ${spots ? `<button class="linkbtn" data-spot="${esc(c.limit)}">Show${c.examples.length > 1 ? " the worst" : ""}</button>` : ""}
        ${c.note ? `<div class="muted">${esc(c.note)}</div>` : ""}</li>`;
    };
    return `<h4>${esc(title)}</h4><ul class="olist">${cats.map(row).join("")}</ul>`;
  }
}
