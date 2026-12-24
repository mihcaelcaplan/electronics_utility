// The AI review: the first tab. It shows what was handed in, how a running review is going, and what is needed to start one.
// All text from the review and the board goes in escaped. Nothing here writes to a board.
import { conn } from "./api";
import { inUse, setHtml } from "./live";
import type { Said, Verdict } from "./lists";
import type { Finding, Shape } from "./types";

export interface AiFinding {
  id: string; title: string; importance: "must_fix" | "worth_fixing"; kind: string; problem: string; why: string; action: string;
  confidence: "sure" | "likely" | "check"; check: string; refs: string[]; nets: string[]; tool_findings: string[]; unproven: string[];
  evidence: { id: string; asked: string; text: string }[]; shapes: Shape[]; bbox: [number, number, number, number] | null;
  drawn?: Record<Side, { marks: string[]; shapes: Shape[]; bbox: [number, number, number, number] | null }> & { faults: string[] }; // Claude's own two pictures
}
/** The problem as it is, and the change. */
export type Side = "problem" | "fix";
export interface Review {
  summary: string; not_ready: string; findings: AiFinding[]; set_aside: { id: string; title: string; reason: string }[]; not_checked: string;
  at: number; seconds: number; model: string; turns: number; usd: number | null; questions: number;
  verdicts?: Record<string, Verdict>; unfinished?: string;
}
interface SignIn { ready: boolean; how: string; ant: boolean; waiting: boolean; why: string; install: string }
export interface ReviewState {
  signin: SignIn; consent: boolean; sends: string; review: Review | null; dismissed?: Record<string, { reason: string; at: number }>; raised?: string[]; stale: boolean; error: string; limit_usd: number;
  running: { here: boolean; board: string; since: number; turns: number; usd: number | null; phase?: string; steps: { kind: string; text: string }[]; stopping: boolean } | null;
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

export const canDraw = (f: AiFinding | undefined, side: Side) => !!f?.drawn?.[side]?.shapes.length;

/** What the board shows for one of them: Claude's drawing, or, if it made none, what its measurements mark. */
export const drawn = (f: AiFinding | undefined, side: Side = "problem"): Finding | null => {
  if (!f) return null;
  const d = canDraw(f, side) ? f.drawn![side] : canDraw(f, "problem") ? f.drawn!.problem : f;
  return { nets: f.nets, shapes: d.shapes, bbox: d.bbox } as unknown as Finding;
};

/** The buttons for the two pictures. ``on``: the one that is shown. */
export function sides(f: AiFinding, on: Side | null, attr: string): string {
  if (!f.drawn) return "";
  const b = (s: Side, name: string) => `<button class="seg ${on === s ? "on" : ""}" ${attr}="${s}" aria-pressed="${on === s}" ${canDraw(f, s) ? "" : `disabled title="Claude drew nothing for this"`}>${name}</button>`;
  return `${b("problem", "The problem")}${b("fix", "The change")}`;
}

/** What has to be known about a sketch: nobody checked it against the rules, and what our own geometry found in its way. */
export const sketchNote = (f: AiFinding, on: Side | null) =>
  !on || !f.drawn ? "" : `<p class="muted small">Claude's sketch, not checked by KiCad.${on === "fix" && f.drawn.faults.length ? ` <span class="warn-text">Does not fit as drawn:</span> ${esc(f.drawn.faults.slice(0, 3).join("; "))}${f.drawn.faults.length > 3 ? ` and ${f.drawn.faults.length - 3} more` : ""}` : ""}</p>`;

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
  openRules: () => void;
  decideStatic: (ids: string[], action: "waive" | "unwaive", reason: string) => Promise<void>;
  toast: (text: string, kind?: "info" | "error") => void;
  onChange: () => void;
}

export class ReviewTab {
  state: ReviewState | null = null;
  open: string | null = null;
  side: Side = "problem"; // which of its two pictures the board shows
  private dismissing: string | null = null;
  private draft = "";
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
    el.addEventListener("input", (e) => {
      const t = e.target as HTMLInputElement;
      if (t.id === "aiWhy") this.draft = t.value;
    });
    el.addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || (e.target as HTMLElement).id !== "aiWhy") return;
      e.stopPropagation();
      this.dismissing = null;
      this.render(true);
    });
    el.addEventListener("submit", (e) => {
      e.preventDefault();
      if ((e.target as HTMLElement).id === "aiDismiss") return void this.dismiss();
      const field = el.querySelector<HTMLInputElement>("#aiKey")!, key = field.value;
      field.value = "";
      void this.act("/api/review/key", { key });
    });
  }

  get shown(): Finding | null {
    return drawn(this.finding(this.open), this.side);
  }

  finding(id: string | null | undefined): AiFinding | undefined {
    return this.state?.review?.findings.find((f) => f.id === id);
  }

  /** What it says to the rule checks' findings; null without a review. */
  get said(): Said | null {
    const s = this.state, v = s?.review?.verdicts;
    return v ? { verdicts: v, raised: s!.raised ?? [], stale: s!.stale } : null;
  }

  /** The rule checks' findings that a finding took over and that are still there. */
  private links(f: AiFinding): Finding[] {
    return f.tool_findings.map((id) => this.host.static(id)).filter((x): x is Finding => !!x);
  }

  /** You decided once, here or in the rule checks: why it is not done, or null. */
  setAside(f: AiFinding): { reason: string; there: boolean } | null {
    const own = this.state?.dismissed?.[f.id], ls = this.links(f);
    if (own) return { reason: own.reason, there: false };
    return ls.length && ls.every((x) => x.decision === "waived") ? { reason: ls[0].waiver?.reason ?? "", there: true } : null;
  }

  /** How many still wait for you. */
  get waiting(): number {
    return this.state?.review?.findings.filter((f) => !this.setAside(f)).length ?? 0;
  }

  /** Another board: nothing here belongs to it. */
  forget() {
    clearTimeout(this.timer);
    this.asked++;
    this.state = this.open = null;
    this.agreed = this.again = false;
    this.failed = "";
    this.dismissing = null;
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
        this.open = this.dismissing = null;
        this.host.show(null, false);
      } else if (this.open && this.finding(this.open)?.drawn && !was?.review?.findings.find((f) => f.id === this.open)?.drawn) this.host.show(this.shown, false); // its picture has come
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
    if (id !== this.open) (this.side = "problem"), (this.dismissing = null);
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

  private async act(path: string, data: unknown): Promise<boolean> {
    let ok = true;
    try {
      await ask(path, data);
    } catch (e) {
      ok = false;
      this.host.toast((e as Error).message, "error");
    }
    await this.refresh();
    return ok;
  }

  /** Move a finding of the rule checks that Claude would skip back up, or down again. */
  raise(id: string, up: boolean) {
    return this.act("/api/review/decide", { action: up ? "raise" : "lower", id });
  }

  /** Not done, for this reason. What the rule checks say about the same fault is waived with it. */
  private async dismiss() {
    const f = this.finding(this.dismissing), reason = this.draft.trim();
    if (!f) return;
    if (!reason) return this.host.toast("Say in a few words why.", "error");
    if (!(await this.act("/api/review/decide", { action: "dismiss", id: f.id, reason }))) return;
    this.dismissing = null;
    const same = this.links(f).filter((x) => x.decision !== "waived").map((x) => x.id);
    if (same.length) await this.host.decideStatic(same, "waive", reason);
    this.render(true);
    this.host.onChange();
  }

  private async restore(f: AiFinding) {
    const own = this.state?.dismissed?.[f.id];
    if (own && !(await this.act("/api/review/decide", { action: "restore", id: f.id }))) return;
    // only what was waived for this reason: another waiver there is a decision of its own
    const same = this.links(f).filter((x) => x.decision === "waived" && (!own || x.waiver?.reason === own.reason)).map((x) => x.id);
    if (same.length) await this.host.decideStatic(same, "unwaive", "");
    this.render(true);
    this.host.onChange();
  }

  private async click(t: HTMLElement) {
    const link = t.closest<HTMLElement>("[data-static]")?.dataset.static;
    if (link) return this.host.openStatic(link);
    const side = t.closest<HTMLElement>("[data-aiside]")?.dataset.aiside as Side | undefined;
    if (side) {
      this.side = side;
      this.host.show(this.shown, false);
      return this.render(true);
    }
    const what = t.closest<HTMLElement>("[data-ai]")?.dataset.ai;
    if (what === "start") return this.act("/api/review/start", { consent: this.agreed });
    if (what === "stop") return this.act("/api/review/stop", {});
    if (what === "signin") return this.act("/api/review/signin", {});
    if (what === "dismiss") {
      this.dismissing = this.open;
      this.draft = "";
      this.render(true);
      return this.el.querySelector<HTMLElement>("#aiWhy")?.focus();
    }
    if (what === "rules") return this.host.openRules();
    if (what === "nodismiss") return (this.dismissing = null), this.render(true);
    if (what === "restore") return this.restore(this.finding(this.open)!);
    if (what === "again" || what === "keep") return (this.again = what === "again"), this.render();
    const card = t.closest<HTMLElement>("[data-r]");
    if (card) this.select(this.open === card.dataset.r ? null : card.dataset.r!);
  }

  // ---- drawing --------------------------------------------------------------------------------------

  render(anyway = false) {
    if (inUse(this.el, () => this.render(), anyway)) return; // a reason being typed holds the page still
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
      <p>This computer measures the copper. Claude works out what the board does, asks for the measurements it needs, and hands in what it would change, up to eight things, the most important first. Then it goes through the rule checks and draws what it means. It cannot change the board.</p>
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
    return `<div class="aibox"><div class="row"><div class="spinner small"></div><b>${r.stopping ? "Stopping…" : r.phase === "rules" ? "The review is done. Claude is going through the rule checks" : r.phase === "draw" ? "The review is done. Claude is drawing its findings" : "Claude is reviewing the board"}</b><span class="muted small">${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}, ${money(r.usd)} so far</span><button class="btn sm" data-ai="stop" ${r.stopping ? "disabled" : ""}>Stop</button></div>
      <ol class="aisteps" aria-label="What it asked">${r.steps.slice(-9).map((x) => `<li><span class="muted">${esc(x.kind)}</span> ${esc(x.text)}</li>`).join("")}</ol></div>`;
  }

  private result(s: ReviewState): string {
    const r = s.review!;
    const cards = r.findings.map((f, i) => {
      const on = f.id === this.open, off = this.setAside(f), fixes = this.links(f), went = s.stale ? f.tool_findings.length - fixes.length : 0;
      const state = (x: Finding) => (x.decision === "waived" ? ` <span class="tag">waived</span>` : x.decision === "accepted" ? ` <span class="tag good">fix in Changes</span>` : x.decision === "skipped" ? ` <span class="tag">skipped</span>` : x.preview ? ` <span class="tag fixtag">has a fix to accept</span>` : "");
      const links = `${fixes.length ? `<div class="ailinks"><b>In the rule checks</b>${fixes.map((x) => `<div><button class="linkbtn" data-static="${esc(x.id)}">${esc(x.title)}</button>${state(x)}</div>`).join("")}</div>` : ""}${went ? `<p class="small">${went === 1 ? "One finding" : `${went} findings`} of the rule checks behind this ${went === 1 ? "is" : "are"} no longer there since you saved the board.</p>` : ""}`;
      const pics = f.drawn ? `<div class="aipics"><div class="seg-group">${sides(f, canDraw(f, this.side) ? this.side : "problem", "data-aiside")}</div>${sketchNote(f, this.side)}</div>` : "";
      const live = fixes.filter((x) => x.decision !== "waived").length;
      const end = off
        ? `<div class="row aiend"><span>${off.there ? "You waived this in the rule checks" : "You are not doing this"}: “${esc(off.reason)}”</span><button class="btn sm" data-ai="restore">Restore</button></div>`
        : this.dismissing === f.id
          ? `<form id="aiDismiss" class="aiend"><label class="small muted" for="aiWhy">Why not?${live ? ` The ${live === 1 ? "finding" : `${live} findings`} in the rule checks ${live === 1 ? "is" : "are"} waived with it.` : ""}</label><div class="row"><input id="aiWhy" value="${esc(this.draft)}" autocomplete="off" maxlength="300"/><button class="btn primary">Save</button><button type="button" class="btn" data-ai="nodismiss">Cancel</button></div></form>`
          : `<div class="aiend"><button class="btn sm" data-ai="dismiss">Not doing this…</button></div>`;
      const first = !i || r.findings[i - 1].importance !== f.importance, same = r.findings.filter((x) => x.importance === f.importance).length;
      const head = first ? `<li class="aihd"><h3>${f.importance === "must_fix" ? "Must fix" : "Worth fixing"} <span class="muted">${same}</span></h3></li>` : "";
      return `${head}<li class="aicard ${on ? "open" : ""} ${off ? "aioff" : ""}"><button class="aihead" data-r="${esc(f.id)}" aria-expanded="${on}"><span class="ain">${i + 1}</span><span><span class="aititle">${esc(f.title)}</span><span class="aitags">${off ? `<span class="tag">${off.there ? "Waived" : "Not doing"}</span>` : ""}${tags(f)}</span></span></button>${on ? `<div class="aibody">${pics}${body(f, links)}${end}</div>` : ""}</li>`;
    }).join("");
    // set aside for want of room, and later called worth a look, is not skipped
    const skips = r.set_aside.map((x) => ({ ...x, reason: r.verdicts?.[x.id]?.reason || x.reason, verdict: r.verdicts?.[x.id]?.verdict ?? "skip" })).filter((x) => x.verdict === "skip");
    const looks = Object.values(r.verdicts ?? {}).filter((v) => v.verdict === "look").length;
    return `${s.stale ? `<div class="aibox aiwarn">The board was saved after this review. Places and numbers are those of the older file.</div>` : ""}
      ${r.not_ready ? `<div class="aibox aibad"><b>Not ready for a layout review.</b> ${esc(r.not_ready)}</div>` : ""}
      <div class="aibox"><p>${esc(r.summary)}</p></div>
      ${cards ? `<ol class="ailist">${cards}</ol>` : `<div class="aibox">Claude found nothing it would change. That is not an approval.</div>`}
      ${r.unfinished ? `<div class="aibox aiwarn">What Claude says to the rule checks, or its drawings, are not complete. ${esc(r.unfinished)}</div>` : ""}
      <div class="aibox small">${looks && !s.stale ? `<p>Claude would also look at ${looks === 1 ? "one more finding" : `${looks} more findings`} of the rule checks. <button class="linkbtn" data-ai="rules">Show</button></p>` : ""}${skips.length ? `<details><summary>Claude would skip these of the rule checks (${skips.length})</summary><ul>${skips.map((x) => `<li><button class="linkbtn" data-static="${esc(x.id)}">${esc(x.title)}</button><br/>${esc(x.reason)}</li>`).join("")}</ul></details>` : ""}
      ${r.not_checked ? `<p><b>Not checked:</b> ${esc(r.not_checked)}</p>` : ""}
      <p class="muted">${new Date(r.at * 1000).toLocaleString()}, ${r.questions} measurements, ${r.seconds} s, ${money(r.usd)}, ${esc(r.model)}. An AI wrote this: check before you act.</p>
      ${s.running ? "" : `<button class="btn" data-ai="again">Review again</button>`}</div>`;
  }
}
