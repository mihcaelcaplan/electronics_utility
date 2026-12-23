// The fab's published rules: which one is picked, what a fix has passed, and the board as it is.
import { fabApi, type FabExport } from "./api";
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

// ---- the tab Order: the board against the fab --------------------------------------------------------------------------------

interface OrderHost {
  analysis: () => Analysis | null;
  pick: () => void;
  setup: () => void; // where the choice is kept
  retry: () => void;
  show: (at: [number, number], label: string) => void;
}

const GROUP: [FabCategory["kind"], (fab: string) => string][] = [
  ["hard", (fab) => `Under ${fab}'s published limits`],
  ["cost", (fab) => `May cost extra at ${fab}`],
  ["recommended", (fab) => `Below what ${fab} recommends`],
  ["unclear", () => "The page does not say which limit applies"],
];

/** The board as saved, against the fab picked in Setup. */
export class Ordering {
  private spot: Record<string, number> = {}; // limit -> the example shown last
  private board = "";

  private unfolded = new Set<string>();

  constructor(private host: OrderHost, private el: HTMLElement) {
    el.addEventListener("toggle", (e) => {
      const d = e.target as HTMLDetailsElement, k = d.dataset.group;
      if (k) d.open ? this.unfolded.add(k) : this.unfolded.delete(k);
    }, true);
  }

  render() {
    const a = this.host.analysis();
    if (!a) return void setHtml(this.el, "");
    if (inUse(this.el, () => this.render())) return;
    if (this.board !== a.board.path) {
      this.board = a.board.path;
      this.spot = {};
    }
    const f = a.fab;
    const s = f.order?.summary;
    const fab = f.fab ?? "";
    const unchecked = s?.not_checked ?? f.not_checked ?? [];
    const { dot, line } = this.line()!;
    let body = "";
    if (!f.build) {
      body = `<p>Fixes pass this project's rules only, and nothing is known about what a fab would accept.</p><div class="capacts"><button class="btn primary" data-pick>Pick a fab…</button><span class="small muted">The choice is kept in Setup.</span></div>`;
    } else if (!s) {
      body = `<p><span class="spinner tiny"></span> This can take a few minutes on a large board.</p><div class="capacts"><button class="btn" data-stop-check title="It then counts as not checked, never as passed">Stop</button></div>`;
    } else {
      body = `<p>${esc(s.message)}${s.ran ? "" : ` <button class="btn" data-retry>Check again</button>`}</p>
        ${s.incomplete?.length ? `<ul class="assume">${s.incomplete.map((x) => `<li><b>Not checked: ${esc(x.title)}</b>${x.value ? ` (${esc(x.value)})` : ""}. ${esc(x.why)}</li>`).join("")}</ul>` : ""}
        ${s.ran && !s.notes_ran ? `<p class="warn-text">Cost notes, recommendations and unclear rules could not be checked this time.</p>` : ""}
        ${GROUP.map(([k, title]) => this.group(title(fab), s.categories.filter((c) => c.kind === k))).join("")}
        ${unchecked.length ? `<details class="fold" data-group="unchecked" ${this.unfolded.has("unchecked") ? "open" : ""}><summary>${unchecked.length} published rules are not checked here</summary><ul class="assume">${unchecked.map((x) => `<li><b>${esc(x.title)}</b>${x.value ? ` ${esc(x.value)}` : ""}${x.why ? `: ${esc(x.why)}` : ""}</li>`).join("")}</ul></details>` : ""}`;
    }
    const html = `<h2>Before ordering: the fab's limits</h2>
      <div class="card ${{ good: "ok", bad: "bad", idle: "dash", off: "dash", warn: s ? "dash" : "" }[dot]}"><b>${line[0].toUpperCase()}${line.slice(1)}</b>${f.build ? `<div class="small muted">${esc(f.name ?? fab)}, the board as saved. <button class="linkbtn" data-setup>Change the fab in Setup</button></div>` : ""}</div>
      <div class="obody">${body}<p class="muted small">${esc(f.last_gate)}</p></div>`;
    if (!setHtml(this.el, html)) return;
    this.el.querySelector("[data-setup]")?.addEventListener("click", () => this.host.setup());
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

  /** How the board stands, in a few words (HTML). ``dot`` is green only after a whole check that found nothing. */
  line(): { dot: "good" | "warn" | "bad" | "off" | "idle"; line: string } | null {
    const a = this.host.analysis(), f = a?.fab, s = f?.order?.summary, fab = f?.fab ?? "";
    if (!f) return null;
    if (!f.build) return { dot: "idle", line: "not checked against a fab" };
    if (!s) return { dot: "warn", line: `checking the board against ${esc(fab)}'s published rules…` };
    if (!s.ran) return { dot: "off", line: "could not be checked, which is not a pass" };
    if (s.meets === false) return { dot: "bad", line: `${s.categories.some((c) => c.kind === "hard" && c.at_least) ? "at least " : ""}${s.hard_count} place${s.hard_count === 1 ? "" : "s"} under ${esc(fab)}'s published limits` };
    return s.meets ? { dot: "good", line: `passes the published rules we check${s.categories.some((c) => c.kind !== "hard") ? ", with notes" : ""}` } : { dot: "warn", line: "nothing found, but part of the board could not be checked" };
  }

  private group(title: string, cats: FabCategory[]): string {
    if (!cats.length) return "";
    const open = cats[0].kind === "hard"; // what the fab may refuse; the rest is one click away
    const row = (c: FabCategory) => {
      const small = c.smallest != null ? ` · smallest ${c.smallest.toFixed(3)} ${esc(c.unit ?? "mm")}` : "";
      const ask = c.kind === "cost" ? "" : ` · ${c.kind === "recommended" ? "recommended" : "limit"} ${c.required} ${esc(c.unit ?? "mm")}`;
      const spots = c.examples.some((x) => x.items.some((i) => i.pos));
      return `<li><b>${esc(c.title)}</b> ${c.at_least ? "at least " : ""}${c.count}×<span class="muted">${small}${ask}</span>
        ${spots ? `<button class="btn sm" data-spot="${esc(c.limit)}">Show${c.examples.length > 1 ? " the worst" : ""}</button>` : ""}
        ${c.note ? `<div class="muted">${esc(c.note)}</div>` : ""}</li>`;
    };
    const list = `<ul class="olist">${cats.map(row).join("")}</ul>`;
    return open ? `<h4>${esc(title)}</h4>${list}` : `<details class="fold" data-group="${cats[0].kind}" ${this.unfolded.has(cats[0].kind) ? "open" : ""}><summary>${esc(title)}: ${cats.length}</summary>${list}</details>`;
  }
}

// ---- the tab Order: Gerbers, and the way to the fab's own check ------------------------------------------------

const DFM = "https://jlcdfm.com/";

interface GerberHost {
  analysis: () => Analysis | null;
  toast: (msg: string, kind?: "info" | "error") => void;
  soon: () => void; // KiCad may have saved: look now
}

/** One click makes a zip of the board as saved, the next shows it in Finder. You drag it onto the fab's page: nothing here uploads anything,
 *  and what the fab's check says is not known here. */
export class Gerbers {
  there = false; // does this server make Gerbers?
  private busy = "";
  private since = 0;
  private failed = "";
  private got: FabExport | null = null; // the zip that was made last
  private asked: FabExport | null = null; // KiCad has unsaved edits: your choice first
  private board = "";

  constructor(private host: GerberHost, private el: HTMLElement) {
    el.addEventListener("click", (e) => {
      const b = (e.target as Element).closest<HTMLElement>("[data-gerber]");
      if (!b) return;
      const act = b.dataset.gerber!;
      if (act === "show") void this.show();
      else if (act === "no") (this.asked = null), this.render();
      else void this.make(act === "make" ? "" : act);
    });
  }

  /** Being made, or waiting for your choice. */
  get working(): boolean {
    return !!this.busy || !!this.asked;
  }

  private async make(unsaved: string) {
    if (this.busy) return;
    this.busy = unsaved === "save" ? "KiCad saves the board, then the Gerbers are made…" : "Making the Gerbers and drill files…";
    this.failed = "";
    this.asked = null;
    this.since = Date.now();
    const tick = setInterval(() => this.render(), 1000);
    this.render();
    const of = this.host.analysis()?.board.path;
    try {
      const r = await fabApi.export(unsaved);
      if (this.host.analysis()?.board.path !== of) this.host.toast(`The Gerbers of ${of?.split("/").pop()} are done. Another board is open now.`);
      else if (r.needs === "choice") this.asked = r;
      else this.got = r;
    } catch (e) {
      const m = (e as Error).message;
      this.failed = `${m[0].toUpperCase()}${m.slice(1)}${/[.!?]$/.test(m) ? "" : "."}`;
    }
    clearInterval(tick);
    this.busy = "";
    this.render();
    if (unsaved === "save") this.host.soon();
  }

  private async show() {
    try {
      await fabApi.show(this.got!.zip.name);
    } catch (e) {
      this.host.toast((e as Error).message, "error");
    }
  }

  render() {
    const a = this.host.analysis();
    if (!a) return void setHtml(this.el, "");
    if (this.board !== a.board.path) {
      this.board = a.board.path;
      this.got = this.asked = null;
      this.failed = "";
    }
    if (inUse(this.el, () => this.render())) return;
    const g = this.got, old = !!g && g.board.sha1 !== a.board.fingerprint.sha1, u = this.asked?.unsaved;
    const time = (t: number) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    const site = `<a class="btn ${g && !old ? "primary" : ""}" href="${DFM}" target="_blank" rel="noreferrer">Open JLCDFM in a new tab</a>`;
    const make = (cls: string, text: string) => `<button class="btn ${cls}" data-gerber="make" ${this.busy ? "disabled" : ""}>${text}</button>`;
    const step = (n: number, title: string, body: string) => `<li class="card ${this.there ? "" : "plain"}"><span class="snum">${n}</span><div><b>${title}</b>${body}</div></li>`;
    const first = `<div class="small muted">Of ${esc(a.board.name)}.kicad_pcb as it is saved now, beside the board.</div>
      ${this.busy ? `<div class="capjob" role="status"><span class="spinner tiny"></span><div>${esc(this.busy)} <span class="muted">${Math.round((Date.now() - this.since) / 1000)} s, usually under 20 s</span></div></div>` : ""}
      ${this.failed ? `<div class="card bad" role="alert">${esc(this.failed)}</div>` : ""}
      ${u ? `<div class="card need" role="alert">${esc(u.text)}${u.lines.length ? `<ul class="assume">${u.lines.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}<div class="capacts">${this.asked!.choices!.filter((c) => c.value === "save" || c.value === "without").map((c, i) => `<button class="btn ${i ? "" : "primary"}" data-gerber="${c.value}">${esc(c.label)}</button>`).join("")}<button class="btn quiet" data-gerber="no">Cancel</button></div></div>` : ""}
      ${g ? `<div class="gmade"><b>${esc(g.zip.name)}</b><div class="small muted">${g.zip.files.length} files, ${(g.zip.bytes / 1000).toFixed(0)} kB, of the save of ${time(g.board.saved_at)}</div>
        ${old ? `<div class="card need">This zip is older than the board: it was saved again since.</div>` : ""}
        ${g.warnings.map((w) => `<div class="card need">${esc(w.message === a.fab.order?.summary?.message && w.message.includes(". ") ? `${w.message.split(". ")[0]}. The list above says which.` : w.message)}</div>`).join("")}
        ${g.fab_check?.message && !g.warnings.some((w) => w.message === g.fab_check.message) ? `<div class="small muted">The fab's limits: ${esc(g.fab_check.message)}</div>` : ""}
        ${g.pours ? `<div class="small muted">${esc(g.pours)}</div>` : ""}
        <details class="small"><summary>What is in it</summary><ul class="assume">${g.zip.files.map((x) => `<li>${esc(x.name)}: ${esc(x.what || x.layer)}</li>`).join("")}</ul></details></div>` : ""}
      ${u ? "" : `<div class="capacts">${make(g && !old ? "" : "primary", g ? "Export again" : "Export the Gerbers")}${g ? `<button class="btn ${old ? "" : "primary"}" data-gerber="show">Show the zip in Finder</button>` : ""}</div>`}`;
    const upload = `<div>Drag the zip onto the page. <b>Uploading hands your design to JLCPCB.</b> The advisor uploads nothing and does not see what JLCDFM says.</div><div class="capacts">${site}</div>`;
    setHtml(this.el, `<h2>JLCPCB's own check</h2><ol class="gsteps">${
      this.there ? step(1, "Make the files", first) + step(2, "Hand them to JLCDFM", upload) : step(1, "Make the files", `<div class="small muted">Export Gerbers and drill files in KiCad (File, Fabrication Outputs) and zip them. This advisor cannot make them yet.</div>`) + step(2, "Hand them to JLCDFM", upload)}</ol>`);
  }
}
