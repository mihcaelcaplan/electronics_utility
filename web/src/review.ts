// The AI review: the first tab. It shows what was handed in, how a running review is going, and what is needed to start one.
// All text from the review and the board goes in escaped. Nothing here writes to a board.
import { conn } from "./api";
import { setHtml } from "./live";
import type { Finding, Shape } from "./types";

export interface AiFinding {
  id: string; title: string; importance: "must_fix" | "worth_fixing"; kind: string; problem: string; why: string; action: string;
  confidence: "sure" | "likely" | "check"; check: string; refs: string[]; nets: string[]; tool_findings: string[]; unproven: string[];
  evidence: { id: string; asked: string; text: string }[]; shapes: Shape[]; bbox: [number, number, number, number] | null;
}
export interface Review {
  summary: string; not_ready: string; findings: AiFinding[]; set_aside: { id: string; title: string; reason: string }[]; not_checked: string;
  at: number; seconds: number; model: string; turns: number; usd: number | null; questions: number;
}
interface SignIn { ready: boolean; how: string; ant: boolean; waiting: boolean; why: string; install: string }
export interface ReviewState {
  signin: SignIn; consent: boolean; sends: string; review: Review | null; stale: boolean; error: string; limit_usd: number;
  running: { here: boolean; board: string; since: number; turns: number; usd: number | null; steps: { kind: string; text: string }[]; stopping: boolean } | null;
}

export const esc = (s: unknown) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);
const KIND: Record<string, string> = { emc: "EMC", current: "Current", clearance: "Clearance", connectivity: "Connection", manufacturing: "Manufacturing" };
const SURE: Record<string, string> = { sure: "", likely: "likely", check: "needs a check" };
const money = (usd: number | null) => (usd == null ? "cost not known" : `$${usd.toFixed(2)}`);

/** The severity in words and colour; a number no answer holds is said, never hidden. */
export function tags(f: AiFinding): string {
  const must = f.importance === "must_fix";
  return `<span class="tag ${must ? "bad" : "warn"}">${must ? "Must fix" : "Worth fixing"}</span><span class="tag">${esc(KIND[f.kind] ?? f.kind)}</span>${SURE[f.confidence] ? `<span class="tag lowconf">${SURE[f.confidence]}</span>` : ""}${f.unproven.length ? `<span class="tag bad">Not measured: ${esc(f.unproven.join(", "))}</span>` : ""}`;
}

export const body = (f: AiFinding, more = "") => `<p>${esc(f.problem)}</p><p>${esc(f.why)}</p>
  <div class="aido"><b>What to do</b><p>${esc(f.action)}</p></div>
  ${f.check ? `<p class="aicheck"><b>Look up first:</b> ${esc(f.check)}</p>` : ""}${more}
  <details class="aiproof"><summary>Measured on the board (${f.evidence.length})</summary>${f.evidence.map((e) => `<div><code>${esc(e.asked)}</code><pre>${esc(e.text)}</pre></div>`).join("")}</details>`;

/** What the board shows for one of them. */
export const drawn = (f: AiFinding | undefined): Finding | null => (f ? ({ nets: f.nets, shapes: f.shapes, bbox: f.bbox } as unknown as Finding) : null);

export async function ask<T>(path: string, data?: unknown): Promise<T> {
  const r = await fetch(path, { ...(data ? { method: "POST", body: JSON.stringify(data) } : {}), headers: { "Content-Type": "application/json", "X-Board": encodeURIComponent(conn.board) } });
  const got = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof got.detail === "string" ? got.detail : `${r.status} ${r.statusText}`);
  return got as T;
}

export interface ReviewHost {
  show: (f: Finding | null, zoom: boolean) => void; // on the board, if this tab is open
  static: (id: string) => Finding | undefined;
  openStatic: (id: string) => void;
  toast: (text: string, kind?: "info" | "error") => void;
  onChange: () => void;
}

export class ReviewTab {
  state: ReviewState | null = null;
  open: string | null = null;
  private timer = 0;
  private asked = 0;
  private agreed = false;
  private again = false; // the user wants to start one although there is a review
  private failed = "";

  constructor(private host: ReviewHost, private el: HTMLElement) {
    el.addEventListener("click", (e) => void this.click(e.target as HTMLElement));
    el.addEventListener("change", (e) => {
      const t = e.target as HTMLInputElement;
      if (t.id === "aiAgree") (this.agreed = t.checked), this.render();
    });
    el.addEventListener("submit", (e) => {
      e.preventDefault();
      const field = el.querySelector<HTMLInputElement>("#aiKey")!, key = field.value;
      field.value = "";
      void this.act("/api/review/key", { key });
    });
  }

  get shown(): Finding | null {
    return drawn(this.state?.review?.findings.find((f) => f.id === this.open));
  }

  /** Another board: nothing here belongs to it. */
  forget() {
    clearTimeout(this.timer);
    this.asked++;
    this.state = this.open = null;
    this.agreed = this.again = false;
    this.failed = "";
    this.render();
  }

  async refresh(): Promise<void> {
    clearTimeout(this.timer);
    const n = ++this.asked, was = this.state;
    try {
      const got = await ask<ReviewState>("/api/review");
      if (n !== this.asked) return; // a newer question is on its way
      this.state = got;
      this.failed = "";
      if (got.review?.at !== was?.review?.at) {
        this.again = false;
        this.open = null;
        this.host.show(null, false);
      }
      if (got.running || got.signin.waiting) this.timer = window.setTimeout(() => void this.refresh(), 1000);
    } catch (e) {
      if (n !== this.asked) return;
      this.failed = (e as Error).message;
      this.timer = window.setTimeout(() => void this.refresh(), 5000);
    }
    this.render();
    this.host.onChange();
  }

  select(id: string | null, zoom = true) {
    this.open = id;
    this.host.show(this.shown, zoom);
    this.render();
    if (id) this.el.querySelector(".aicard.open")?.scrollIntoView({ block: "nearest" });
  }

  /** The next or the previous finding, for the arrow keys. */
  step(by: 1 | -1) {
    const ids = this.state?.review?.findings.map((f) => f.id) ?? [], i = this.open ? ids.indexOf(this.open) : by > 0 ? -1 : ids.length;
    if (ids[i + by]) this.select(ids[i + by]);
  }

  private async act(path: string, data: unknown) {
    try {
      await ask(path, data);
    } catch (e) {
      this.host.toast((e as Error).message, "error");
    }
    await this.refresh();
  }

  private async click(t: HTMLElement) {
    const link = t.closest<HTMLElement>("[data-static]")?.dataset.static;
    if (link) return this.host.openStatic(link);
    const what = t.closest<HTMLElement>("[data-ai]")?.dataset.ai;
    if (what === "start") return this.act("/api/review/start", { consent: this.agreed });
    if (what === "stop") return this.act("/api/review/stop", {});
    if (what === "signin") return this.act("/api/review/signin", {});
    if (what === "again" || what === "keep") return (this.again = what === "again"), this.render();
    const card = t.closest<HTMLElement>("[data-r]");
    if (card) this.select(this.open === card.dataset.r ? null : card.dataset.r!);
  }

  // ---- drawing --------------------------------------------------------------------------------------

  render() {
    const s = this.state;
    if (!s) return void setHtml(this.el, this.failed ? `<div class="aibox"><p class="error-text">The review could not be read: ${esc(this.failed)}</p></div>` : `<div class="aibox muted">Loading…</div>`);
    const run = s.running?.here ? this.running(s) : "";
    const err = s.error && !run ? `<div class="aibox aibad" role="alert">${esc(s.error)}</div>` : "";
    if (run) setHtml(this.el, run + (s.review ? this.result(s) : ""));
    else setHtml(this.el, err + (s.review && !this.again ? this.result(s) : this.start(s)));
  }

  private start(s: ReviewState): string {
    const other = s.running ? `<p class="aicheck">A review of ${esc(s.running.board)} is running. This one can start when it is done.</p>` : "";
    return `<div class="aibox"><h2>Have Claude review this board</h2>
      <p>This computer measures the copper. Claude works out what the board does, asks for the measurements it needs, and hands in at most five things to change. It cannot change the board.</p>
      ${s.signin.ready ? `<p class="muted small">Uses ${esc(s.signin.how)}.</p>` : this.signin(s.signin)}
      ${s.consent ? `<p class="muted small">${esc(s.sends)} You agreed to this for this board.</p>` : `<label class="aiagree"><input type="checkbox" id="aiAgree" ${this.agreed ? "checked" : ""}/><span>${esc(s.sends)} I agree to that for this board.</span></label>`}
      ${other}<div class="row"><button class="btn primary" data-ai="start" ${!s.signin.ready || s.running || !(s.consent || this.agreed) ? "disabled" : ""}>Start the review</button>${s.review ? `<button class="btn" data-ai="keep">Keep the last one</button>` : ""}</div>
      <p class="muted small">It is billed to your Claude Console account and stops at ${money(s.limit_usd)}. Without it, the tab Rule checks works as before.</p></div>`;
  }

  private signin(s: SignIn): string {
    if (s.waiting) return `<div class="aisign"><p>Finish the sign-in in the browser window that opened.</p></div>`;
    const by = s.ant ? `<button class="btn primary" data-ai="signin">Sign in with the browser</button>` : s.install ? `<p class="small">To sign in with the browser, install Anthropic's sign-in program once, in a terminal:</p><pre>${esc(s.install)}</pre>` : "";
    return `<div class="aisign">${s.why ? `<p class="error-text">${esc(s.why)}</p>` : ""}${by}
      ${s.install ? `<details ${s.ant ? "" : "open"}><summary>Use an API key instead</summary><form class="row"><input id="aiKey" type="password" autocomplete="off" spellcheck="false" placeholder="sk-ant-api…" aria-label="Claude API key"/><button class="btn">Use this key</button></form><p class="muted small">Kept in memory until the advisor is closed, never in a file.</p></details>` : ""}</div>`;
  }

  private running(s: ReviewState): string {
    const r = s.running!, sec = Math.max(0, Math.round(Date.now() / 1000 - r.since));
    return `<div class="aibox"><div class="row"><div class="spinner small"></div><b>${r.stopping ? "Stopping…" : "Claude is reviewing the board"}</b><span class="muted small">${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}, ${money(r.usd)} so far</span><button class="btn sm" data-ai="stop" ${r.stopping ? "disabled" : ""}>Stop</button></div>
      <ol class="aisteps" aria-label="What it asked">${r.steps.slice(-9).map((x) => `<li><span class="muted">${esc(x.kind)}</span> ${esc(x.text)}</li>`).join("")}</ol></div>`;
  }

  private result(s: ReviewState): string {
    const r = s.review!;
    const cards = r.findings.map((f, i) => {
      const on = f.id === this.open;
      const fixes = f.tool_findings.map((id) => this.host.static(id)).filter((x): x is Finding => !!x);
      const links = fixes.length ? `<p class="small">In the rule checks: ${fixes.map((x) => `<button class="linkbtn" data-static="${esc(x.id)}">${esc(x.title)}${x.preview ? " (has a drawn fix)" : ""}</button>`).join(", ")}</p>` : "";
      return `<li class="aicard ${on ? "open" : ""}"><button class="aihead" data-r="${esc(f.id)}" aria-expanded="${on}"><span class="ain">${i + 1}</span><span><span class="aititle">${esc(f.title)}</span><span class="aitags">${tags(f)}</span></span></button>${on ? `<div class="aibody">${body(f, links)}</div>` : ""}</li>`;
    }).join("");
    return `${s.stale ? `<div class="aibox aiwarn">The board was saved after this review. Places and numbers are those of the older file.</div>` : ""}
      ${r.not_ready ? `<div class="aibox aibad"><b>Not ready for a layout review.</b> ${esc(r.not_ready)}</div>` : ""}
      <div class="aibox"><p>${esc(r.summary)}</p></div>
      ${cards ? `<ol class="ailist">${cards}</ol>` : `<div class="aibox">Claude found nothing it would change. That is not an approval.</div>`}
      <div class="aibox small">${r.set_aside.length ? `<details><summary>Set aside from the rule checks (${r.set_aside.length})</summary><ul>${r.set_aside.map((x) => `<li><button class="linkbtn" data-static="${esc(x.id)}">${esc(x.title)}</button><br/>${esc(x.reason)}</li>`).join("")}</ul></details>` : ""}
      ${r.not_checked ? `<p><b>Not checked:</b> ${esc(r.not_checked)}</p>` : ""}
      <p class="muted">${new Date(r.at * 1000).toLocaleString()}, ${r.questions} measurements, ${r.seconds} s, ${money(r.usd)}, ${esc(r.model)}. An AI wrote this: check before you act.</p>
      ${s.running ? "" : `<button class="btn" data-ai="again">Review again</button>`}</div>`;
  }
}
