// The tab Tests: the graded boards of the blind rounds. For each, what Claude says beside what the graders said, and your marks.
// The page counts marks; it never decides whether a finding is right.
import { setHtml } from "./live";
import { ask, body, drawn, esc, tags, type AiFinding, type Review } from "./review";
import type { Finding } from "./types";

export interface Row { slug: string; path: string; reviewed: boolean; ai: number; marked: number; ai_act: number; ai_wrong: number; ai_must: number; must: number; tool_must: number; tool: number; tool_act: number; tool_wrong: number }
interface Case { item: string; check: string; title: string; nets: string[]; refs: string[]; fix_shown: string; verdict: string; note: string }
interface Own { n: number; problem: string; where: string; measured: string; importance: string; covered_by: string | null; refs: string[] }
interface Mark { verdict: string; covers: number[] }
interface One { slug: string; graded: Case[]; own: Own[]; review: Review | null; marks: Record<string, Mark> }

const share = (n: number, of: number) => (of ? `${n} of ${of} (${Math.round((100 * n) / of)} %)` : "–");

/** Both tools on the same boards: those that were reviewed and marked to the end. The rest would compare unlike with unlike. */
export function totals(rows: Row[]): { boards: number; html: string } {
  const done = rows.filter((r) => r.reviewed && r.marked === r.ai), sum = (k: keyof Row) => done.reduce((n, r) => n + (r[k] as number), 0);
  if (!done.length) return { boards: 0, html: "" };
  const line = (name: string, act: string, wrong: string, must: string) => `<tr><th>${name}</th><td>${act}</td><td>${wrong}</td><td>${must}</td></tr>`;
  return {
    boards: done.length,
    html: `<table class="aitable"><tr><th></th><th>Worth acting on</th><th>Wrong</th><th>Must-fix found</th></tr>${line("AI review", share(sum("ai_act"), sum("ai")), share(sum("ai_wrong"), sum("ai")), share(sum("ai_must"), sum("must")))}${line("Rule checks", share(sum("tool_act"), sum("tool")), share(sum("tool_wrong"), sum("tool")), share(sum("tool_must"), sum("must")))}</table>`,
  };
}

export interface GradedHost {
  show: (f: Finding | null, zoom: boolean) => void;
  board: () => { path: string; refs: (refs: string[]) => Finding | null };
  open: (path: string) => void;
  toast: (text: string, kind?: "info" | "error") => void;
  onChange: () => void;
}
const VERDICT: Record<string, [string, string]> = { "TRUE-ACT": ["Worth acting on", "good"], "TRUE-MINOR": ["Minor", "warn"], FALSE: ["Wrong", "bad"], act: ["Worth acting on", "good"], minor: ["Minor", "warn"], wrong: ["Wrong", "bad"] };

export class GradedTab {
  there = false; // are there graded boards in this checkout?
  rows: Row[] = [];
  private folder = "";
  private one: One | null = null;
  private at = ""; // what is lit on the board: "ai:r1", "case:ID" or "own:N"

  constructor(private host: GradedHost, private el: HTMLElement) {
    el.addEventListener("click", (e) => void this.click(e.target as HTMLElement));
    el.addEventListener("change", (e) => {
      const t = e.target as HTMLInputElement;
      if (t.dataset.cover) void this.mark(t.dataset.of!, { covers: this.toggle(t.dataset.of!, Number(t.dataset.cover)) });
    });
  }

  get shown(): Finding | null {
    const [kind, id] = [this.at.slice(0, this.at.indexOf(":")), this.at.slice(this.at.indexOf(":") + 1)];
    if (!this.one || !kind) return null;
    if (kind === "ai") return drawn(this.one.review?.findings.find((f) => f.id === id));
    const x = kind === "own" ? this.one.own.find((o) => String(o.n) === id) : this.one.graded.find((g) => g.item === id);
    return x ? this.host.board().refs(x.refs) : null;
  }

  async refresh(): Promise<void> {
    try {
      const got = await ask<{ boards: Row[]; folder: string; open: string }>("/api/graded");
      this.rows = got.boards;
      this.folder = got.folder;
      this.there = got.boards.length > 0;
      const was = this.one?.slug;
      this.one = got.open ? await ask<One>(`/api/graded/${encodeURIComponent(got.open)}`) : null;
      if (was !== this.one?.slug) this.at = "";
    } catch {
      this.there = false;
    }
    this.render();
    this.host.onChange();
  }

  private toggle(of: string, n: number): number[] {
    const now = this.one!.marks[of]?.covers ?? [];
    return now.includes(n) ? now.filter((x) => x !== n) : [...now, n];
  }

  private async mark(finding: string, change: Partial<Mark>) {
    const one = this.one!, was = one.marks[finding] ?? { verdict: "", covers: [] };
    try {
      await ask("/api/graded/mark", { slug: one.slug, finding, ...was, ...change });
    } catch (e) {
      this.host.toast((e as Error).message, "error");
    }
    await this.refresh();
  }

  private async click(t: HTMLElement) {
    const d = t.closest<HTMLElement>("[data-open],[data-verdict],[data-lit]")?.dataset;
    if (!d || t.closest("summary, label")) return;
    if (d.open) return this.host.open(d.open);
    if (d.verdict) return this.mark(d.of!, { verdict: this.one!.marks[d.of!]?.verdict === d.verdict ? "" : d.verdict });
    this.at = this.at === d.lit ? "" : d.lit!;
    this.host.show(this.shown, true);
    this.render();
  }

  render() {
    if (!this.there) return void setHtml(this.el, "");
    setHtml(this.el, (this.one ? this.board(this.one) : "") + this.list());
  }

  private list(): string {
    const t = totals(this.rows), here = this.rows.filter((r) => r.path), missing = this.rows.length - here.length;
    return `<div class="aibox"><h2>Graded boards</h2>${t.html ? `<p class="small">On the ${t.boards} board${t.boards > 1 ? "s" : ""} whose AI findings you have all marked:</p>${t.html}` : `<p class="small">Review a board, then mark its findings. The comparison with the rule checks appears here.</p>`}
      ${missing ? `<p class="muted small">${missing} of ${this.rows.length} are not in ${esc(this.folder)}. <code>python cloud/blind/review_graded.py --fetch-only</code> gets them.</p>` : ""}
      <ul class="gradedlist">${here.map((r) => `<li><button class="linkbtn" data-open="${esc(r.path)}" ${r.slug === this.one?.slug ? 'aria-current="true"' : ""}>${esc(r.slug)}</button> <span class="muted small">${r.reviewed ? `${r.marked} of ${r.ai} marked` : "no AI review yet"}; graders named ${r.must} must-fix, the rule checks found ${r.tool_must}</span></li>`).join("")}</ul></div>`;
  }

  private board(o: One): string {
    const lit = (id: string) => `data-lit="${esc(id)}" aria-pressed="${this.at === id}"`;
    const ai = (f: AiFinding) => {
      const m = o.marks[f.id] ?? { verdict: "", covers: [] };
      const near = (x: Own) => x.refs.some((r) => f.refs.includes(r));
      return `<li class="aicard ${this.at === `ai:${f.id}` ? "open" : ""}"><button class="aihead" ${lit(`ai:${f.id}`)}><span><span class="aititle">${esc(f.title)}</span><span class="aitags">${tags(f)}</span></span></button>
        ${this.at === `ai:${f.id}` ? `<div class="aibody">${body(f)}</div>` : ""}
        <div class="aimark row"><span class="small muted">Your verdict</span>${["act", "minor", "wrong"].map((v) => `<button class="btn sm ${m.verdict === v ? "primary" : ""}" aria-pressed="${m.verdict === v}" data-verdict="${v}" data-of="${esc(f.id)}">${VERDICT[v][0]}</button>`).join("")}</div>
        <details class="aimark small" ${m.covers.length ? "open" : ""}><summary>Which of the graders' problems is this? (${m.covers.length})</summary>${[...o.own].sort((a, b) => Number(near(b)) - Number(near(a))).map((x) => `<label><input type="checkbox" data-cover="${x.n}" data-of="${esc(f.id)}" ${m.covers.includes(x.n) ? "checked" : ""}/><span>${near(x) ? "<b>Same parts.</b> " : ""}${esc(x.problem)}</span></label>`).join("")}</details></li>`;
    };
    const found = new Set(Object.values(o.marks).flatMap((m) => m.covers));
    return `<div class="aibox"><h2>${esc(o.slug)}</h2><h3>Claude</h3>${o.review ? (o.review.not_ready ? `<p><b>Not ready:</b> ${esc(o.review.not_ready)}</p>` : "") + (o.review.findings.length ? `<ol class="ailist">${o.review.findings.map(ai).join("")}</ol>` : `<p class="small">Nothing to change.</p>`) : `<p class="small">Not reviewed yet: start it in the tab Review.</p>`}
      <h3>Problems the graders named themselves</h3><ul class="gradedlist">${o.own.map((x) => `<li><button class="aihead" ${lit(`own:${x.n}`)}><span><span>${esc(x.problem)}</span><span class="aitags"><span class="tag ${x.importance === "must-fix" ? "bad" : "warn"}">${x.importance === "must-fix" ? "Must fix" : "Worth fixing"}</span><span class="tag ${found.has(x.n) ? "good" : ""}">Claude: ${found.has(x.n) ? "found" : "not marked as found"}</span><span class="tag ${x.covered_by ? "good" : ""}">Rule checks: ${x.covered_by ? "found" : "missed"}</span></span></span></button></li>`).join("") || `<li class="small">None.</li>`}</ul>
      <h3>Rule checks, as graded</h3><ul class="gradedlist">${o.graded.map((g) => `<li><button class="aihead" ${lit(`case:${g.item}`)}><span><span>${esc(g.title)}</span><span class="aitags"><span class="tag ${VERDICT[g.verdict]?.[1] ?? ""}">${esc(VERDICT[g.verdict]?.[0] ?? g.verdict)}</span></span></span></button>${this.at === `case:${g.item}` ? `<p class="small aibody">${esc(g.note)}</p>` : ""}</li>`).join("") || `<li class="small">None.</li>`}</ul></div>`;
  }
}
