// The loop screen (l): every power stage's switched-current path, to confirm, correct or draw.
// The server proposes and measures; you say what the path is. "Confirmed" is about the path only: nothing
// here says that a loop is fine, and no number is a prediction. Nothing is ever written to the board.
import { loopApi } from "./api";
import { inUse, setHtml, shortcutsOff } from "./live";
import { paintScene, Parts, roundLength, sceneLabels, LOOP, type Pad, type Scene } from "./loopdraw";
import type { BoardView, Label, Overlay } from "./render";
import { capBox, moveOf, stepBox, withCapacitor, type StepHost } from "./step";
import type { Analysis, Finding, Loop, LoopCheck, LoopDetail, LoopList, LoopMeasure, LoopMove, LoopOption, LoopStep, SentStep, Step, XY, CopperReply } from "./types";

export interface LoopHost {
  view: BoardView;
  analysis: () => Analysis | null;
  esc: (s: string) => string;
  toast: (msg: string, kind?: "info" | "error") => void;
  /** Leave the screen, or go to a finding or to the Stackup step. */
  leave: (to?: { finding?: string; stackup?: boolean }) => void;
  /** The list arrived or changed: the tab counts it. */
  onChange: () => void;
  /** An answer was saved: findings follow in the background. */
  answered: () => void;
  reranking: () => string;
  /** A capacitor for a loop: the controls, and the place found. */
  capacitor: StepHost["capacitor"];
  name: (net: string) => string;
}

const NEW = "new";
const SETTLE_MS = 450; // after the next loop is shown, Enter is ignored this long: a double press must not confirm it unseen
const REACH_MM = 12; // how far the next pad is looked for on a big net

/** A path not saved yet. ``open``: being drawn, one pad after another; else a changed path, whole. */
interface Draft { steps: LoopStep[]; open: boolean; what: string; error: string; closes: string; loop?: Loop | null }

const HULL = `<span class="muted" title="The path crosses itself, so this is the area inside its outer outline">outline: it crosses itself</span>`;
const n1 = (v: number | null | undefined) => (v == null ? "–" : v >= 100 ? v.toFixed(0) : v.toFixed(1));
const sent = (s: LoopStep[]): SentStep[] => s.map(({ ref, pin, pad }) => ({ ref, pin, pad }));
const pinName = (s: LoopStep) => `${s.ref}.${s.name || s.pin}`;
const shortNet = (n: string) => n.replace(/^.*\//, "").replaceAll("{slash}", "/");
const asks = (l: Loop) => (l.state === "proposed" && !l.quiet) || l.state === "needs_look";
const refsOf = (l: { steps: { ref: string }[] }) => [...new Set(l.steps.map((s) => s.ref))];

export class LoopScreen implements Overlay {
  active = false;
  list: LoopList | null = null;
  failed = "";
  private have = ""; // the analysis the list was fetched for
  private seq = 0; // of the newest answer or fetch: an older reply never replaces a newer one
  private parts: Parts | null = null;
  private board = "";
  private sel: string | null = null; // loop id, "?Q4" for a part whose loop is not known, or NEW
  private shownAt = 0;
  private drafts = new Map<string, Draft>();
  private details = new Map<string, LoopDetail>();
  private copper: CopperReply | null = null; // lengths along the copper, for the list and the paths as they are now
  private copperAsk = 0;
  private fetching = new Set<string>(); // details asked for by a card
  private steps = new Map<string, Step | null>(); // the next step, once the server has said it
  private picked: number | null = null; // step of the open loop that is to be replaced
  private typed = "";
  private error = "";
  private refused: Scene["refused"] = null;
  private hovered: Pad | null = null;
  private busy = false;
  private saving = false;
  private trying: { moves: Map<string, LoopMove>; part: string | null; result: Loop | null } | null = null;
  private last: { id: string; action: string; was: Loop | null } | null = null; // the last answer, and the loop before it
  private pull: { ref: string; from: XY; base: LoopMove } | null = null;
  private asking = false;
  private askAgain = false;

  constructor(private host: LoopHost, private el: HTMLElement) {
    window.addEventListener("keydown", (e) => this.key(e), true);
    el.addEventListener("click", (e) => this.clicked(e));
    el.addEventListener("input", (e) => (this.typed = (e.target as HTMLInputElement).value));
    el.addEventListener("keydown", (e) => {
      if ((e.target as HTMLElement).id !== "padName") return;
      if (e.key === "Enter") e.preventDefault(), this.typePad();
      if (e.key === "Escape") e.stopPropagation(), (e.target as HTMLElement).blur();
    });
  }

  // ---- the list -------------------------------------------------------------------------------

  /** Another board: nothing here belongs to it. */
  clear() {
    this.list = this.parts = this.sel = this.trying = this.last = null;
    this.have = this.failed = this.board = "";
    this.drafts.clear();
    this.details.clear();
    this.steps.clear();
    this.forgetCopper();
    this.unpick();
  }

  /** Fetch the list for the analysis shown, unless it is here. Drafts and the open loop stay. */
  async refresh(): Promise<void> {
    const a = this.host.analysis();
    if (!a) return;
    const want = `${a.session}|${a.board.path}|${a.version}`;
    if (want === this.have) return;
    this.have = want;
    const seq = ++this.seq;
    try {
      const list = await loopApi.list();
      if (seq !== this.seq) return;
      const g = this.host.view.board;
      if (!g || g.sha1 !== list.sha1) return void (this.have = ""); // saved meanwhile: asked again with that version
      const other = this.board !== list.sha1;
      if (other) {
        const p = await loopApi.pins();
        if (seq !== this.seq || p.sha1 !== list.sha1) return void (this.have = "");
        this.parts = new Parts(g, p.pins);
        this.board = list.sha1;
      }
      this.failed = "";
      const first = !this.list;
      await this.take(list, other);
      if (first && this.active && !this.sel) this.show(this.waiting()[0] ?? null);
    } catch (e) {
      if (seq === this.seq) this.failed = (e as Error).message;
    }
    this.host.onChange();
    this.render();
  }

  private async take(list: LoopList, moved = false) {
    this.list = list;
    this.details.clear();
    this.steps.clear();
    this.forgetCopper();
    void this.askCopper();
    if (this.sel && !this.drafts.has(this.sel) && !this.find(this.sel) && !this.unknown(this.sel) && this.sel !== NEW) {
      this.sel = null;
      this.trying = null;
    }
    if (this.loop) void this.loadDetail(this.loop.id);
    if (!moved) return;
    // the board was saved: what you were drawing is held against the copper as it is now
    for (const [id, d] of this.drafts) {
      try {
        const r = await loopApi.validate({ id, steps: sent(d.steps), whole: !d.open });
        if (r.ok) (d.steps = r.steps), (d.loop = r.loop), (d.error = "");
        else d.error = `The board has changed: ${r.errors[0]?.why ?? "this path no longer joins"}.`;
      } catch (e) {
        d.error = `The board has changed: ${(e as Error).message}.`;
      }
    }
    if (this.trying) this.ask();
  }

  private find = (id: string | null) => this.list?.loops.find((l) => l.id === id) ?? null;
  has = (id: string) => !!this.find(id);
  /** Did you confirm, correct or draw this one? */
  yours = (id: string) => /^(confirmed|corrected|drawn)$/.test(this.find(id)?.state ?? "");
  /** What is open on the screen. */
  get at(): string | null {
    return this.sel;
  }
  /** The next step for this loop: the server's for it, else the one its finding carries, if that is not from before your answer. */
  private stepOf(l: Loop): Step | null {
    const known = this.steps.get(l.id);
    if (known !== undefined) return known;
    const x = this.finding(l)?.extra, s = x?.loop_id === l.id ? (x.step as Step | undefined) : undefined;
    return s && !(s.confirm_first && l.user_state !== "proposed") ? s : null;
  }

  /** Its next step is still on the way: the finding has one, but from before your answer. */
  private stepComing = (l: Loop) => !this.steps.has(l.id) && !this.stepOf(l) && !!this.finding(l)?.extra?.step;

  /** The box "Next step" on a finding's card. */
  cardStep(f: Finding): string {
    let s = f.extra?.step as Step | undefined;
    const id = f.extra?.loop_id as string | undefined;
    if (!s) return "";
    if (id && s.confirm_first && this.yours(id)) {
      // you answered, and the findings have not caught up: the step of the loop as it is now
      const now = this.steps.get(id);
      if (now === undefined && !this.details.has(id) && !this.fetching.has(id)) {
        this.fetching.add(id);
        void this.loadDetail(id).finally(() => this.fetching.delete(id));
      }
      if (!now || now.confirm_first) return `<div class="nextno" role="status"><span class="label">Next step</span>Working out the next step…</div>`;
      s = now;
    }
    const rest = ((f.extra?.step_loops as string[] | undefined) ?? []).filter((x) => x !== id).map((x) => this.find(x)).filter((x) => !!x);
    const more = rest.length ? `<div class="small stepmore">This is for ${this.host.esc(this.find(id ?? null)?.owner ?? "the first")}. Each has a step of its own: ${rest.map((x) => `<button class="linkbtn" data-act="loopat" data-v="${x.id}">${this.host.esc(x.owner)}</button>`).join(", ")}</div>` : "";
    // just after a save the loops may still be those of the board before: no picture then
    const same = this.list?.sha1 === this.host.view.board?.sha1;
    return stepBox(this.host, s, same ? this.find(id ?? null) : null, this.parts, "card", more);
  }

  /** Where the suggested move puts the part: its outline there. */
  ghost(s: Step | null): XY[] {
    const m = moveOf(s);
    return m && !s!.confirm_first ? (this.parts?.box(m.ref, m) ?? []) : [];
  }

  private unknown = (id: string | null) => (id?.startsWith("?") ? (this.list?.not_known.find((x) => x.ref === id.slice(1)) ?? null) : null);
  private get loop(): Loop | null { return this.find(this.sel); }
  private get draft(): Draft | null { return (this.sel && this.drafts.get(this.sel)) || null; }
  private get detail(): LoopDetail | null { return (this.sel && this.details.get(this.sel)) || null; }

  /** What needs you, in the order shown: changed since, unsure, over the limit, the rest; then the parts without a known loop. */
  private waiting(): string[] {
    if (!this.list) return [];
    const rank = (l: Loop) => (l.state === "needs_look" ? 0 : l.missing || !l.certain ? 1 : l.reported?.over_limit ? 3 : 4);
    const rows = [
      ...this.list.loops.filter(asks).map((l) => ({ id: l.id, r: rank(l) })),
      ...this.list.not_known.filter((x) => !x.left).map((x) => ({ id: `?${x.ref}`, r: 5 })),
    ];
    return rows.sort((a, b) => a.r - b.r).map((x) => x.id);
  }

  /** Switching parts without a loop: neither found nor drawn, and not set aside by you. */
  private get blank(): string[] {
    return this.waiting().filter((id) => id.startsWith("?"));
  }

  private answeredLoops(): Loop[] {
    return (this.list?.loops ?? []).filter((l) => !asks(l)).sort((a, b) => Number(!!b.reported?.over_limit) - Number(!!a.reported?.over_limit));
  }

  private get rows(): string[] {
    return [...this.waiting(), ...this.answeredLoops().map((l) => l.id)];
  }

  /** What the tab counts. */
  get counted(): { wait: number; blank: number; failed: string } {
    const blank = this.blank.length;
    return { wait: this.waiting().length - blank, blank, failed: this.failed };
  }

  // ---- opening and moving about ---------------------------------------------------------------

  /** Open the screen, at this loop or at the first that needs you. */
  open(id?: string, move?: LoopMove) {
    this.active = true;
    void this.askCopper();
    this.el.hidden = false;
    this.host.view.overlay = this;
    document.querySelector(".viewport")?.classList.add("looping");
    this.show(id ?? this.sel ?? this.waiting()[0] ?? null);
    if (move && this.loop?.may_move) {
      this.trying = { moves: new Map([[move.ref, { ...move }]]), part: move.ref, result: null };
      this.ask();
    }
    this.render();
  }

  close() {
    this.active = false;
    this.el.hidden = true;
    this.host.view.overlay = null;
    this.trying = null;
    this.unpick();
    document.querySelector(".viewport")?.classList.remove("looping");
  }

  private unpick() {
    this.picked = null;
    this.refused = this.hovered = null;
    this.typed = this.error = "";
  }

  private show(id: string | null) {
    this.unpick();
    this.trying = null;
    this.sel = id;
    this.shownAt = performance.now();
    if (this.loop) void this.loadDetail(this.loop.id);
    this.frame();
    this.render(true);
    this.el.querySelector(".lrow.open")?.scrollIntoView({ block: "nearest" });
  }

  private frame() {
    const steps = [...(this.draft?.steps ?? []), ...(this.loop?.steps ?? []), ...(this.detail?.larger?.steps ?? [])];
    let pts: XY[] = [...steps.map((s) => s.at), ...this.offered()];
    const ref = this.unknown(this.sel)?.ref;
    if (!pts.length) pts = this.parts?.box(ref ?? this.loop?.owner ?? "") ?? [];
    if (!pts.length) return this.sel ? this.host.view.draw() : this.host.view.fit();
    const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
    // never closer than the parts around it: there must be somewhere to move to
    const wide = (v: number[], least: number) => { const c = (Math.min(...v) + Math.max(...v)) / 2, h = Math.max(least, Math.max(...v) - Math.min(...v) + 2) / 2; return [c - h, c + h]; };
    const [x0, x1] = wide(xs, 10), [y0, y1] = wide(ys, 8);
    this.host.view.zoomTo([x0, y0, x1, y1], 0.2);
  }

  /** Where the parts are that may take the picked step's place. */
  private offered = (): XY[] => this.options().flatMap((o) => (this.parts?.byRef.get(o.ref) ?? []).filter((p) => o.pin == null || p.pin === o.pin).map((p) => p.at));

  /** Whatever is on its way belongs to a path or a board from before. */
  private forgetCopper() {
    ++this.copperAsk;
    this.copper = null;
  }

  /** The lengths are measured in the background: asked again until all are there, while the screen is open. */
  private async askCopper() {
    if (!this.active || !this.list || (this.copper && this.copper.state !== "working")) return;
    const ask = ++this.copperAsk;
    while (this.active && ask === this.copperAsk) {
      const r = await loopApi.copper().catch(() => null); // extra information only: nothing is said if it fails
      if (ask !== this.copperAsk || !r) return;
      const right = r.sha1 === this.list?.sha1; // else the board was saved meanwhile
      this.copper = right ? r : null;
      this.render();
      this.host.view.draw();
      if (right && r.state !== "working") return;
      await new Promise((ok) => setTimeout(ok, right ? 1000 : 3000));
    }
  }

  private async loadDetail(id: string) {
    if (this.details.has(id)) return;
    const seq = this.seq;
    try {
      const d = await loopApi.detail(id);
      if (seq !== this.seq && this.details.has(id)) return;
      this.details.set(id, d);
      if (d.step !== undefined) {
        this.steps.set(id, d.step);
        if (!this.active) this.host.onChange();
      }
      else void loopApi.step(id).then((r) => { if (this.details.get(id) === d) this.steps.set(id, r.step ?? null), this.render(), this.active || this.host.onChange(); }, () => { if (this.details.get(id) === d) this.steps.set(id, null), this.render(); });
      if (this.sel !== id || !this.active) return;
      if (d.larger && performance.now() - this.shownAt < 1500 && !this.trying && this.picked == null) this.frame();
      this.render();
    } catch {
      /* the loop has just gone; the list says so */
    }
  }

  // ---- answers --------------------------------------------------------------------------------

  private async answer(action: string, o: { steps?: SentStep[]; ret?: string } = {}) {
    const id = this.sel;
    if (this.busy || !id) return;
    this.busy = this.saving = true;
    this.error = "";
    this.render(true);
    const order = this.waiting(), was = this.find(id);
    // the answer opens the way to its next step: stay for it
    const next = was && this.stepOf(was), stay = /^(confirm|correct)$/.test(action) && !!next?.confirm_first && next.kind !== "none";
    const target = this.unknown(id) ? (action === "leave" ? id.slice(1) : "") : id === NEW ? "" : id;
    try {
      const r = await loopApi.decide({ action, id: target, steps: o.steps ?? [], return_net: o.ret ?? "" });
      ++this.seq;
      this.drafts.delete(id);
      this.last = action === "forget" ? null : { id: action === "leave" ? target : r.id, action, was };
      await this.take(r.loops);
      this.busy = this.saving = false;
      const left = this.waiting();
      const after = order.slice(order.indexOf(id) + 1).find((x) => left.includes(x)) ?? left[0] ?? null;
      this.show(stay && this.find(r.id) ? r.id : action === "forget" ? (this.find(r.id)?.id ?? after) : after);
      if (!after && action !== "forget") this.host.toast(`Nothing here is waiting for you.${this.answeredLoops().length ? " Your answers are about the paths; the numbers still say which loops are large." : ""}`);
      if (action !== "leave") this.host.answered();
      this.host.onChange();
    } catch (e) {
      this.error = (e as Error).message;
      this.busy = this.saving = false;
      this.render(true);
    }
  }

  /** The path as it stands: a draft is saved in place of the proposal. */
  private confirm() {
    const d = this.draft, l = this.loop;
    if (d?.open) return void this.finish();
    if (d) return void (d.error ? undefined : this.answer("correct", { steps: sent(d.steps), ret: this.returnOf(d.steps) }));
    if (this.unknown(this.sel)) return this.startDrawing();
    if (!l) return;
    if (!asks(l)) return this.show(this.waiting()[0] ?? null);
    void this.answer("confirm");
  }

  /** The proposal's return net, while the path still has ground return on it; else read from the steps. */
  private returnOf(steps: LoopStep[]): string {
    const net = this.loop?.return_net ?? "";
    return net && steps.filter((s) => s.net === net).length > 1 ? net : "";
  }

  private undo() {
    const d = this.draft;
    if (d?.open) return this.removeStep();
    if (this.last && !this.busy) void this.takeBack(this.last);
  }

  /** The last answer undone: the loop is again as it was before it, your earlier answer included. */
  private async takeBack({ id, action, was }: { id: string; action: string; was: Loop | null }) {
    this.last = null;
    if (action === "leave") return this.bring("unleave", id);
    if (action === "fine") return this.bring("not_fine", id);
    const before = was?.user_state ?? "proposed";
    if (was && before === "drawn") return this.bring(action === "reject" ? "draw" : "correct", was.id, was);
    await this.bring("forget", id, !was || before === "proposed" ? null : was);
  }

  // ---- correcting: one step, or the whole path ------------------------------------------------

  private pick(i: number | null) {
    const l = this.loop, steps = this.draft?.steps ?? l?.steps ?? [];
    if (!steps.length || this.draft?.open) return;
    this.trying = null;
    this.unpick();
    this.picked = i == null ? null : (i + steps.length) % steps.length;
    const v = this.host.view, w = v.canvas.clientWidth, h = v.canvas.clientHeight;
    const hidden = ([x, y]: XY) => { const px = x * v.scale + v.ox, py = y * v.scale + v.oy; return px < 20 || px > w - 20 || py < 90 || py > h - 40; };
    if (this.offered().some(hidden)) this.frame(); // an offer you cannot see is none
    this.render();
  }

  /** What may take the picked step's place, as the server ranks it. */
  private options(): LoopOption[] {
    const d = this.detail, l = this.loop;
    if (!d || !l) return [];
    if (!l.steps.length) return d.alternatives.flatMap((a) => a.options);
    if (this.picked == null) return [];
    const step = (this.draft?.steps ?? l.steps)[this.picked];
    const alt = d.alternatives.find((a) => a.ref === step.ref);
    return (alt?.options ?? []).filter((o) => o.pin == null || o.step == null || o.step === this.picked);
  }

  private async change(ask: () => Promise<LoopCheck>, what: string): Promise<boolean> {
    const id = this.sel;
    if (!id || this.busy) return false;
    this.busy = true;
    let ok = false;
    try {
      const r = await ask();
      if (this.sel !== id) return false;
      if (r.ok) {
        this.drafts.set(id, { steps: r.steps, open: false, what, error: "", closes: "", loop: r.loop });
        this.unpick();
        this.error = r.warnings.join(". ");
        ok = true;
      } else this.error = r.errors.map((e) => e.why).join(". ");
    } catch (e) {
      this.error = (e as Error).message;
    } finally {
      this.busy = false;
    }
    this.frame();
    this.render();
    return ok;
  }

  private choose(o: LoopOption) {
    const l = this.loop;
    if (!l) return;
    if (!l.steps.length) return void this.startDrawing(o.ref);
    const steps = this.draft?.steps ?? l.steps, old = steps[this.picked!];
    if (o.pin != null) return void this.replaceStep(o.step ?? this.picked!, { ref: o.ref, pin: o.pin });
    void this.swap(old.ref, o.ref);
  }

  private swap(from: string, to: string) {
    const l = this.loop!, d = this.draft;
    const what = `${from} → ${to}`;
    // the server knows which way round the new part goes; with other changes made already, those are kept
    if (!d) return this.change(() => loopApi.validate({ id: l.id, swap: [from, to] }), what);
    return this.change(async () => {
      const s = (await loopApi.validate({ id: l.id, swap: [l.steps.some((x) => x.ref === from) ? from : (l.cap ?? from), to] })).sent.filter((x) => x.ref === to);
      const nets = new Map((this.parts?.byRef.get(to) ?? []).map((p) => [p.pin, p.net]));
      const steps = d.steps.map((x) => (x.ref !== from ? sent([x])[0] : (s.find((y) => nets.get(y.pin) === x.net) ?? { ref: to, pin: x.pin })));
      return loopApi.validate({ id: l.id, steps });
    }, `${d.what}, ${what}`);
  }

  private replaceStep(i: number, by: SentStep) {
    const steps = sent(this.draft?.steps ?? this.loop!.steps);
    const what = `${steps[i].ref}.${steps[i].pin} → ${by.ref}.${by.pin}`;
    steps[i] = by;
    return this.change(() => loopApi.validate({ id: this.sel ?? "", steps }), this.draft ? `${this.draft.what}, ${what}` : what);
  }

  /** A pad clicked while a step is picked: that part instead, or that pin. */
  private async replaceWith(p: Pad) {
    const old = (this.draft?.steps ?? this.loop!.steps)[this.picked!], i = this.picked!;
    if (p.u === old.pad) return this.pick(null);
    const ok = p.ref === old.ref ? await this.replaceStep(i, this.step(p)) : (await this.swap(old.ref, p.ref)) || (await this.replaceStep(i, this.step(p)));
    if (!ok && this.loop) {
      this.refused = { pad: p, why: this.error };
      this.render();
    }
  }

  private step = (p: Pad): SentStep => ({ ref: p.ref, pin: p.pin, pad: p.u });

  // ---- drawing, pad by pad ----------------------------------------------------------------------

  private startDrawing(first?: string) {
    if (!this.sel) this.sel = NEW;
    const d = this.draft;
    this.trying = null;
    this.unpick();
    if (!d?.open) this.drafts.set(this.sel, { steps: [], open: true, what: "", error: "", closes: "" });
    if (first) {
      const p = this.parts?.byRef.get(first)?.[0];
      if (p) void this.add(p);
    }
    this.render();
  }

  private async add(p: Pad) {
    const d = this.draft, id = this.sel;
    if (!d?.open || this.busy) return;
    if (d.steps.length > 2 && d.steps[0].pad === p.u) return this.finish(); // back at the first pad: the loop is closed
    if (d.steps.some((s) => s.pad === p.u)) {
      this.refused = null;
      d.error = `${p.ref}.${p.pin} is on the path already.`;
      return this.render();
    }
    this.busy = true;
    try {
      const steps = [...sent(d.steps), this.step(p)];
      const r = await loopApi.validate({ steps, whole: false });
      if (r.ok) {
        d.steps = r.steps;
        d.error = r.warnings.join(". ");
        this.refused = null;
        d.closes = "";
        if (steps.length > 2) d.closes = (await loopApi.validate({ steps, whole: true })).ok ? "yes" : "";
      } else {
        d.error = `Not added: ${r.errors[0]?.why ?? "it does not join"}.`;
        this.refused = { pad: p, why: d.error };
      }
    } catch (e) {
      d.error = (e as Error).message;
    } finally {
      this.busy = false;
    }
    if (this.sel === id) this.render(true);
  }

  private removeStep() {
    const d = this.draft;
    if (!d?.open || !d.steps.length) return;
    d.steps = d.steps.slice(0, -1);
    d.closes = d.error = this.error = this.typed = "";
    this.refused = null;
    this.render(true);
  }

  /** Save what was drawn, if it closes. */
  private async finish() {
    const d = this.draft, id = this.sel;
    if (!d?.open || this.busy || !id) return;
    if (d.steps.length < 3) {
      d.error = "A loop needs at least three pads.";
      return this.render(true);
    }
    try {
      const r = await loopApi.validate({ steps: sent(d.steps), whole: true });
      if (!r.ok) {
        d.error = `It does not close: ${r.errors[0]?.why ?? "the ends do not join"}.`;
        return this.render(true);
      }
    } catch (e) {
      d.error = (e as Error).message;
      return this.render(true);
    }
    await this.answer(this.find(id) ? "correct" : "draw", { steps: sent(d.steps) });
  }

  /** Pads the next step can go to, nearest first: the same part's other pads, or the same net. */
  private nextPads(): Pad[] {
    const d = this.draft;
    if (!d?.open || !this.parts) return [];
    const last = d.steps[d.steps.length - 1];
    if (!last) return this.parts.byRef.get(this.unknown(this.sel)?.ref ?? this.loop?.owner ?? "") ?? [];
    const used = new Set(d.steps.map((s) => s.pad));
    const arrived = d.steps[d.steps.length - 2]?.ref !== last.ref; // came in over a net: now cross the part
    const far = (p: Pad) => Math.hypot(p.at[0] - last.at[0], p.at[1] - last.at[1]);
    return this.parts.pads
      .filter((p) => !used.has(p.u) && (p.ref === last.ref ? p.net !== last.net : !!p.net && p.net === last.net && far(p) < REACH_MM * 3))
      .sort((a, b) => Number((b.ref === last.ref) === arrived) - Number((a.ref === last.ref) === arrived) || far(a) - far(b))
      .filter((p, i, all) => all.findIndex((q) => q.ref === p.ref && q.pin === p.pin) === i); // a pad and its thermal vias share a number
  }

  private typePad() {
    if (!this.typed.trim() && this.draft?.closes) return void this.finish(); // the loop is closed: Enter saves it
    const m = this.typed.trim().match(/^([^.\s]+)[.\s]+(\S+)$/);
    const p = m && this.parts?.byRef.get([...(this.parts?.byRef.keys() ?? [])].find((r) => r.toLowerCase() === m[1].toLowerCase()) ?? "")?.find((x) => x.pin.toLowerCase() === m[2].toLowerCase());
    if (!p) {
      this.error = m ? `There is no pad ${this.typed.trim()} on this board.` : "Type a part and a pin, such as C12.1.";
      return this.render(true);
    }
    this.typed = this.error = "";
    if (this.draft?.open) void this.add(p);
    else if (this.picked != null) void this.replaceWith(p);
  }

  /** Leave a draft: nothing is saved, and a drawing of more than one pad can be taken up again. */
  private abandon() {
    const d = this.draft;
    if (!d || !this.sel) return;
    if (!d.open || d.steps.length < 2) this.drafts.delete(this.sel);
    else this.host.toast("Nothing was saved. The drawing is kept until you discard it.");
    this.unpick();
    if (this.sel === NEW || d.open) this.sel = this.find(this.sel) && !this.drafts.has(this.sel) ? this.sel : null;
    this.frame();
    this.render();
  }

  // ---- trying a move ----------------------------------------------------------------------------

  private movable(): string[] {
    const l = this.loop;
    if (!l) return [];
    return [...new Set([...refsOf(l), ...(l.larger_cap ? [l.larger_cap.ref] : []), ...(this.detail?.alternatives ?? []).flatMap((a) => a.options.map((o) => o.ref))])];
  }

  private tryMove() {
    const l = this.loop;
    if (!l) return;
    if (this.trying) {
      this.trying = null;
      return this.render();
    }
    if (!l.may_move) return this.host.toast("Moves are not tried on this loop: its circuits may be isolated from each other, or there is nothing to move.", "error");
    this.unpick();
    this.drafts.delete(l.id);
    this.trying = { moves: new Map(), part: l.cap ?? refsOf(l)[0] ?? null, result: null };
    this.render();
  }

  private shift(ref: string, by: Partial<LoopMove>) {
    const t = this.trying;
    if (!t) return;
    const m = { ...(t.moves.get(ref) ?? { ref, dx: 0, dy: 0, turn: 0 }), ...by };
    m.dx = Math.round(m.dx * 20) / 20; // 0.05 mm
    m.dy = Math.round(m.dy * 20) / 20;
    m.turn = ((m.turn % 360) + 360) % 360;
    if (m.dx || m.dy || m.turn) t.moves.set(ref, m);
    else t.moves.delete(ref);
    t.part = ref;
    this.ask();
    this.live();
    this.host.view.draw();
  }

  /** Measure the moved parts: one request at a time, the latest position next. */
  private ask() {
    if (this.asking) return void (this.askAgain = true);
    const t = this.trying, id = this.sel;
    if (!t || !id) return;
    if (!t.moves.size) {
      t.result = null;
      return this.render();
    }
    this.asking = true;
    void loopApi.tryMove(id, [...t.moves.values()]).then(
      (r) => this.trying === t && (t.result = r),
      (e) => this.trying === t && (this.error = (e as Error).message),
    ).finally(() => {
      this.asking = false;
      if (this.askAgain) {
        this.askAgain = false;
        this.ask();
      }
      if (this.pull) this.live();
      else this.render();
      this.host.view.draw();
    });
  }

  private pathNow(): LoopStep[] {
    // the server's steps are at the saved places when parts are moved in the picture; use its choice of parts
    const t = this.trying, l = this.loop!;
    return t?.result?.steps.length && t.result.cap !== l.cap ? this.atHome(t.result.steps) : l.steps;
  }

  private atHome = (steps: LoopStep[]) => steps.map((s) => ({ ...s, at: this.parts?.byId.get(s.pad)?.at ?? s.at }));

  /** The numbers while a ghost is dragged, without rebuilding the card. */
  private live() {
    const t = this.trying, l = this.loop;
    const len = document.getElementById("tryLen"), area = document.getElementById("tryArea"), cap = document.getElementById("tryCap"), say = document.getElementById("trySay");
    if (!t || !l || !len || !area || !cap || !say) return;
    const steps = this.pathNow();
    len.textContent = t.moves.size ? `${n1(roundLength(steps.map((s) => this.parts!.moved(s.ref, s.at, t.moves.get(s.ref)))))} mm` : "–";
    const moved = t.moves.size ? t.result?.measured : undefined;
    area.innerHTML = moved ? `${n1(moved.area)} mm²${moved.area_of === "hull" ? ` ${HULL}` : ""}` : "–";
    cap.textContent = t.moves.size && t.result ? `${n1(t.result.measured.cap_mm)} mm` : "–";
    say.innerHTML = this.trySay();
  }

  private trySay(): string {
    const { esc } = this.host, t = this.trying!, l = this.loop!;
    if (!t.moves.size) return `<span class="muted">Drag a part of the loop on the board. <b>${esc(t.part ?? "")}</b> moves with the arrow keys.</span>`;
    const over = t.result?.overlaps ?? [];
    const dir = (v: number, a: string, b: string) => (Math.abs(v) >= 0.05 ? `${Math.abs(v).toFixed(2).replace(/0$/, "")} mm ${v < 0 ? a : b}` : "");
    const what = [...t.moves.values()].map((m) => `<b>${esc(m.ref)}</b>: ${[dir(m.dx, "left", "right"), dir(m.dy, "up", "down"), m.turn ? `turned ${m.turn}°` : ""].filter(Boolean).join(", ")}`).join("; ");
    const ch = t.result?.change, rep = t.result?.reported;
    const by = (v: number, unit: string) => (Math.abs(v) < 0.05 ? "unchanged" : `${n1(Math.abs(v))} ${unit} ${v > 0 ? "more" : "less"}`);
    const size = ch
      ? `<div>${{ better: "Smaller loop", worse: "Larger loop", mixed: "Mixed: one number up, the other down", same: "Same size" }[ch.verdict]}. <span class="muted">Length ${by(ch.length, "mm")}, area ${by(ch.area, "mm²")}.</span>${rep?.over_limit ? ` <span class="warn-text">Still reported: ${esc(rep.metric)} ${n1(rep.value)}, above ${n1(rep.limit)} ${esc(rep.unit)}.</span>` : ""}</div>`
      : "";
    return `${what}${size}${over.length ? `<div class="lbad">Overlaps ${over.map(esc).join(", ")}: it cannot go there as it is.</div>` : ""}${
      t.result && t.result.cap !== l.cap ? `<div class="warn-text">The loop would then run through ${esc(t.result.cap ?? "no capacitor")}.</div>` : ""
    }`;
  }

  private async keep() {
    const t = this.trying;
    if (!t?.moves.size || !this.sel || this.busy) return;
    this.busy = true;
    try {
      this.list = await loopApi.keepNote(this.sel, [...t.moves.values()]);
      this.trying = null;
      this.host.toast("Kept as a note on this loop. The board is not changed: move the part in KiCad.");
    } catch (e) {
      this.error = (e as Error).message;
    }
    this.busy = false;
    this.render();
  }

  // ---- the board --------------------------------------------------------------------------------

  /** The way along the copper of the loop that is open, where the server says to tell it. */
  private copperWay(): XY[][] {
    const c = this.loop && !this.draft && !this.trying ? this.copper?.loops[this.loop.id] : undefined;
    return c?.show ? c.legs.flatMap((g) => g.way.map((r) => r.points)) : [];
  }

  private scene(): Scene | null {
    const l = this.loop, d = this.draft, p = this.parts;
    if (!p || !this.sel) return null;
    const t = this.trying;
    const steps = d ? d.steps : t ? this.pathNow() : (l?.steps ?? []);
    const opts = d?.open ? [] : this.options();
    const step = this.picked != null ? steps[this.picked] : null;
    const next = l ? this.stepOf(l) : null, need = next?.need, offer = need && !next!.confirm_first ? this.host.capacitor(need).offer : null;
    const path = l && offer ? withCapacitor(l, need!, offer.at, offer.angle, offer.half ?? 0.95) : null;
    return {
      steps,
      ret: l?.return_net ?? (this.groundOf(steps) || ""),
      closed: !d?.open,
      length: d || t?.moves.size ? null : (l?.measured.length ?? null),
      gapRef: !d && !t && l?.missing && steps.length ? (l.nearest?.ref ?? null) : null,
      gapText: l?.nearest ? `gap: ${n1(l.nearest.mm)} mm` : "",
      larger: !d && !t && this.picked == null ? (this.detail?.larger?.steps ?? []) : [],
      copper: this.copperWay(),
      largerText: l?.larger_cap ? `${l.larger_cap.ref} ${l.larger_cap.value}, loop ${n1(l.larger_cap.length)} mm` : "",
      picked: this.picked,
      options: opts.map((o, i) => ({
        pads: (p.byRef.get(o.ref) ?? []).filter((x) => (o.pin != null ? x.pin === o.pin : !step || x.net === step.net || (p.byRef.get(o.ref)?.length ?? 0) <= 2)),
        text: `${i + 1}  ${o.ref}${o.pin != null ? `.${o.pin}` : ""} ${o.value} · ${n1(o.mm)} mm${o.warning ? " ⚠" : ""}`,
        warn: !!o.warning,
      })),
      next: d?.open ? this.nextPads().slice(0, 60) : [],
      refused: this.refused,
      hover: this.hovered,
      moves: t?.moves ?? new Map(),
      moving: t?.part ?? (d ? null : (this.unknown(this.sel)?.ref ?? null)),
      overlaps: new Set(t?.moves.size ? t.result?.overlaps : []),
      before: t?.moves.size && l ? l.steps : d && !d.open && l ? l.steps : [],
      place: l && offer && path && !d && !t ? { box: capBox(offer.at, offer.angle, offer.half ?? 0.95), path, text: `new capacitor${offer.loop?.after.whole != null ? `, loop ${n1(offer.loop.after.whole)} mm` : ""}` } : null,
    };
  }

  /** A drawing has no return net yet: the ground net it runs on, if it runs on one. */
  private groundOf(steps: LoopStep[]): string {
    const roles = this.host.analysis()?.roles ?? {};
    return steps.find((s) => roles[s.net]?.role === "ground")?.net ?? "";
  }

  paint(ctx: CanvasRenderingContext2D, px: number) {
    const s = this.scene();
    if (s) return paintScene(ctx, px, s, this.parts!);
    // nothing open: every loop, to click
    for (const l of this.list?.loops ?? []) {
      ctx.beginPath();
      l.steps.forEach((x, i) => (i ? ctx.lineTo(x.at[0], x.at[1]) : ctx.moveTo(x.at[0], x.at[1])));
      ctx.closePath();
      ctx.strokeStyle = LOOP;
      ctx.lineWidth = 2 * px;
      ctx.stroke();
    }
  }

  labels(): Label[] {
    const s = this.scene();
    if (s) return sceneLabels(s, this.parts!);
    return (this.list?.loops ?? []).filter((l) => l.steps.length).map((l) => ({ x: l.steps[0].at[0], y: l.steps[0].at[1], text: refsOf(l).join(" – "), col: LOOP }));
  }

  private padAt = (at: XY) => this.parts?.padAt(at, 8 / this.host.view.scale, this.host.view) ?? null;

  hover(at: XY) {
    const pads = !!this.sel && !this.trying;
    const p = pads ? this.padAt(at) : null;
    const part = this.trying ? this.parts?.partAt(at, this.movable(), this.trying.moves) : null;
    this.host.view.canvas.style.cursor = part ? "grab" : p ? "pointer" : "";
    if (p === this.hovered) return;
    this.hovered = p;
    this.host.view.draw();
  }

  grab(at: XY): boolean {
    const t = this.trying;
    const ref = t && this.parts?.partAt(at, this.movable(), t.moves);
    if (!t || !ref) return false;
    this.pull = { ref, from: at, base: t.moves.get(ref) ?? { ref, dx: 0, dy: 0, turn: 0 } };
    t.part = ref;
    this.live();
    this.host.view.draw();
    return true;
  }

  drag(at: XY) {
    const p = this.pull;
    if (p) this.shift(p.ref, { dx: p.base.dx + at[0] - p.from[0], dy: p.base.dy + at[1] - p.from[1] });
  }

  drop() {
    this.pull = null;
    this.render();
  }

  click(at: XY) {
    if (this.trying) return;
    if (!this.sel) {
      const near = (l: Loop) => Math.min(...l.steps.map((s) => Math.hypot(s.at[0] - at[0], s.at[1] - at[1])));
      const best = (this.list?.loops ?? []).filter((l) => l.steps.length).sort((a, b) => near(a) - near(b))[0];
      if (best && near(best) < 5) this.show(best.id);
      return;
    }
    const p = this.padAt(at);
    if (!p) return;
    if (this.draft?.open) return void this.add(p);
    const steps = this.draft?.steps ?? this.loop?.steps ?? [];
    const o = this.options().find((x) => x.ref === p.ref && (x.pin == null || x.pin === p.pin));
    if (o) return this.choose(o);
    const i = steps.findIndex((s) => s.pad === p.u);
    if (this.picked != null && i < 0) return void this.replaceWith(p);
    if (i >= 0) return this.pick(i === this.picked ? null : i);
    if (!this.loop?.steps.length) return;
    this.error = `To change the path, click one of its steps first, then ${p.ref}.${p.pin}.`;
    this.render();
  }

  // ---- keys ---------------------------------------------------------------------------------------

  private key(e: KeyboardEvent) {
    if (!this.active || shortcutsOff(e) || e.metaKey || e.ctrlKey || e.altKey) return;
    const on = (e.target as HTMLElement).closest?.("button, a, summary");
    if ((e.key === "Enter" || e.key === " ") && on) return; // it presses the focused button
    const d = this.draft, t = this.trying, k = e.key;
    const step = e.shiftKey ? 0.5 : 0.1;
    const arrow = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] }[k];
    const go = (by: number) => {
      const rows = this.rows, i = rows.indexOf(this.sel ?? "");
      if (rows.length) this.show(rows[Math.max(0, Math.min(rows.length - 1, i < 0 ? 0 : i + by))]);
    };
    let used = true;
    if (e.repeat && !arrow) used = true; // a held key answers once
    else if (k === "Escape") this.back();
    else if (k === "Enter") {
      if (performance.now() - this.shownAt < SETTLE_MS) used = true;
      else if (t) this.host.toast("Trying a move changes nothing. n keeps it as a note; Esc goes back to the loop.");
      else if (!this.sel) this.show(this.waiting()[0] ?? null);
      else this.confirm();
    } else if (t && arrow && t.part) {
      const m = t.moves.get(t.part);
      this.shift(t.part, { dx: (m?.dx ?? 0) + arrow[0], dy: (m?.dy ?? 0) + arrow[1] });
    } else if (t && k.toLowerCase() === "r" && t.part) this.shift(t.part, { turn: (t.moves.get(t.part)?.turn ?? 0) + (e.shiftKey ? -90 : 90) });
    else if (t && k === "p") {
      const all = this.movable();
      t.part = all[(all.indexOf(t.part ?? "") + 1) % all.length] ?? null;
      this.render();
    } else if (t && k === "n") void this.keep();
    else if (k === "m" && !d) this.tryMove();
    else if (k === "u" || k === "Backspace") this.undo();
    else if (/^[1-9]$/.test(k)) {
      const p = d?.open ? this.nextPads()[Number(k) - 1] : null, o = d?.open ? null : this.options()[Number(k) - 1];
      if (p) void this.add(p);
      else if (o) this.choose(o);
    } else if (!d?.open && (k === "ArrowLeft" || k === "ArrowRight")) this.pick(this.picked == null ? 0 : this.picked + (k === "ArrowLeft" ? -1 : 1));
    else if (!d?.open && k === "c" && this.loop) this.pick(this.loop.steps.findIndex((s) => s.ref === this.loop!.cap));
    else if (!d?.open && k === "o" && this.loop?.readings[0]) this.reading(0);
    else if (k === "d") this.startDrawing();
    else if (k === "x" && !d && this.unknown(this.sel)) void this.answer("leave");
    else if (k === "x" && !d && this.loop && this.loop.state !== "rejected") void this.answer("reject");
    else if (!d?.open && (k === "ArrowDown" || k === "j")) go(1);
    else if (!d?.open && (k === "ArrowUp" || k === "k")) go(-1);
    else if (k === "f") this.frame();
    else used = k.length === 1 && k !== "?"; // "?" lists the keys; no other single key means something else here
    if (!used) return;
    e.preventDefault();
    e.stopImmediatePropagation();
  }

  private back() {
    if (this.trying) this.trying = null;
    else if (this.picked != null) this.unpick();
    else if (this.draft) return this.abandon();
    else if (this.sel) return this.show(null);
    else return this.host.leave();
    this.frame();
    this.render();
  }

  private reading(i: number) {
    const r = this.loop?.readings[i];
    if (r) void this.change(() => loopApi.validate({ id: this.sel ?? "", steps: r.steps }), r.when);
  }

  private clicked(e: MouseEvent) {
    const b = (e.target as HTMLElement).closest<HTMLElement>("[data-l]");
    if (!b) return;
    if (e.detail) (document.activeElement as HTMLElement | null)?.blur(); // else the next Enter would press it again
    const v = b.dataset.v ?? "", n = Number(v);
    const act: Record<string, () => void> = {
      leave: () => this.host.leave(),
      row: () => this.show(this.sel === v ? null : v),
      confirm: () => (this.loop?.quiet && !this.draft ? void this.answer("confirm") : this.confirm()), // ⏎ goes on to the next one there
      reading: () => this.reading(n),
      step: () => this.pick(this.picked === n ? null : n),
      option: () => this.choose(this.options()[n]),
      next: () => void this.add(this.nextPads()[n]),
      draw: () => this.startDrawing(),
      new: () => ((this.sel = NEW), this.startDrawing(), this.host.view.fit()),
      undo: () => this.undo(),
      discard: () => (this.drafts.delete(this.sel!), this.sel === NEW && (this.sel = null), this.unpick(), this.render(true)),
      reject: () => void this.answer("reject"),
      fine: () => void this.answer("fine"),
      notfine: () => void this.bring("not_fine", this.sel!),
      forget: () => void this.answer("forget"),
      leaveit: () => void this.answer("leave"),
      try: () => this.tryMove(),
      reset: () => this.trying && ((this.trying.moves = new Map()), (this.trying.result = null), this.render()),
      turn: () => this.trying?.part && this.shift(this.trying.part, { turn: (this.trying.moves.get(this.trying.part)?.turn ?? 0) + 90 }),
      keep: () => void this.keep(),
      stackup: () => this.host.leave({ stackup: true }),
      finding: () => this.host.leave({ finding: v }),
      again: () => ((this.have = ""), void this.refresh()),
      unreject: () => void this.bring("forget", v),
      unleave: () => void this.bring("unleave", v),
      unnote: () => void loopApi.dropNote(v).then((l) => ((this.list = l), this.render()), (x) => this.host.toast((x as Error).message, "error")),
      retry: () => {
        const m = this.list?.notes.find((x) => x.id === v);
        if (m && this.loop) (this.trying = { moves: new Map(m.moves.map((x) => [x.ref, { ...x }])), part: m.moves[0]?.ref ?? null, result: null }), this.ask(), this.render();
      },
      suggested: () => {
        const m = moveOf(this.stepOf(this.loop!)) ?? (this.finding(this.loop!)?.extra?.move as LoopMove | undefined);
        if (m) (this.trying = { moves: new Map([[m.ref, { ref: m.ref, dx: m.dx, dy: m.dy, turn: m.turn ?? 0 }]]), part: m.ref, result: null }), this.unpick(), this.ask(), this.render();
      },
    };
    act[b.dataset.l!]?.();
  }

  /** Take back a rejection, or a part that was left without a loop. */
  private async bring(action: string, id: string, again: Loop | null = null) {
    if (this.busy) return;
    this.busy = true;
    try {
      const path = again ? { steps: sent(again.steps), return_net: again.return_net } : {};
      let r = await loopApi.decide({ action, id: action === "draw" ? "" : id, ...(action === "forget" ? {} : path) });
      if (action === "forget" && again) r = await loopApi.decide(again.user_state === "confirmed" || again.missing ? { action: "confirm", id } : { action: "correct", id, ...path });
      ++this.seq;
      this.busy = false;
      await this.take(r.loops);
      const ref = action === "unleave" ? id : "";
      this.show(ref ? `?${ref}` : (this.find(r.id)?.id ?? this.waiting()[0] ?? null));
      if (action !== "unleave") this.host.answered();
      this.host.onChange();
    } catch (e) {
      this.host.toast((e as Error).message, "error");
    } finally {
      this.busy = false;
    }
  }

  // ---- the panel ------------------------------------------------------------------------------------

  /** The finding this loop is reported in, if there is one. */
  private finding(l: Loop): Finding | null {
    return this.host.analysis()?.findings.find((f) => f.check === "hot_loop" && (f.extra?.loop_id === l.id || (f.extra?.step_loops as string[] | undefined)?.includes(l.id))) ?? null;
  }

  render(anyway = false) {
    const { el, host } = this;
    if (!this.active) return;
    host.view.draw();
    document.querySelector(".viewport")?.classList.toggle("alongcopper", this.copperWay().length > 0);
    if (inUse(el, () => this.render(), anyway)) return;
    const { esc } = host, li = this.list;
    if (!li) return void setHtml(el, `${this.failed ? `<p class="error-text">The loops could not be read: ${esc(this.failed)} <button class="linkbtn" data-l="again">Try again</button></p>` : `<p class="muted"><span class="spinner tiny"></span> Reading the loops…</p>`}`);
    const blank = this.blank, wait = this.waiting().filter((id) => !blank.includes(id)), done = this.answeredLoops();
    const running = host.reranking();
    const fresh = this.sel === NEW ? this.newRow() : "";
    const left = li.not_known.filter((x) => x.left);
    const html = `<div class="muted small" role="status">${running === "running" ? `<span class="spinner tiny"></span> Findings are catching up with your answers…` : running ? `<span class="error-text">Findings could not be worked out again: ${esc(running)}</span>` : ""}</div>
      <div class="lhead"><h3>Hot loops</h3><span class="muted">${wait.length ? `${wait.length} ${wait.length === 1 ? "loop" : "loops"} to confirm` : "none to confirm"}${blank.length ? ` · ${blank.length} not known` : ""}${done.length ? ` · ${done.length} answered` : ""}</span></div>
      <p class="small muted lmeaning">Confirming says the path is right. It says nothing about whether the loop is small enough.</p>
      ${blank.length ? `<div class="lcover"><b>${blank.length} switching part${blank.length === 1 ? " has" : "s have"} no known loop:</b> ${blank.slice(0, 8).map((id) => `<button class="linkbtn" data-l="row" data-v="${esc(id)}">${esc(id.slice(1))}</button>`).join(" ")}${blank.length > 8 ? ` and ${blank.length - 8} more` : ""}. The loops below do not cover the whole board.</div>` : left.length ? `<div class="lcover quiet">You set ${left.length} switching part${left.length === 1 ? "" : "s"} aside as having no loop.</div>` : ""}
      ${wait.length ? `<h4 class="lgroup">Needs you</h4><ol class="llist">${wait.map((id) => this.row(id)).join("")}</ol>` : ""}
      ${blank.length ? `<h4 class="lgroup">Loop not known: draw it, or say it has none</h4><ol class="llist">${blank.map((id) => this.row(id)).join("")}</ol>` : ""}
      ${done.length ? `<h4 class="lgroup">Answered by you</h4><ol class="llist">${done.map((l) => this.row(l.id)).join("")}</ol>` : ""}
      ${!wait.length && !done.length && !blank.length && !left.length && !li.rejected.length ? `<p>No switching stage was recognised on this board. That does not mean there is none: draw the loop if you know of one.</p>` : ""}
      ${fresh}
      ${li.rejected.length || left.length ? `<h4 class="lgroup">Set aside</h4><ul class="lset small">${li.rejected.map((r) => `<li>${esc(r.owner)} ${esc(r.kind)}: not a hot loop <button class="linkbtn" data-l="unreject" data-v="${r.id}">Bring it back</button></li>`).join("")}${left.map((x) => `<li>${esc(x.ref)}: left without a loop <button class="linkbtn" data-l="unleave" data-v="${esc(x.ref)}">Bring it back</button></li>`).join("")}</ul>` : ""}
      ${fresh ? "" : `<div class="row lend"><button class="btn sm" data-l="new">Draw another loop</button></div>`}
      <div class="lkeys small muted">${this.keysLine()}</div>`;
    setHtml(el, html);
    if (this.trying) this.live();
  }

  private keysLine(): string {
    const k = (key: string, what: string) => `<span><kbd>${key}</kbd> ${what}</span>`;
    if (this.draft?.open) return [k("1–9", "add a suggested pad"), k("u", "undo the last"), k("⏎", "save"), k("Esc", "leave without saving")].join("");
    if (this.trying) return [k("←↑→↓", "move 0.1 mm"), k("⇧", "0.5 mm"), k("r", "turn"), k("p", "next part"), k("n", "keep as a note"), k("Esc", "stop")].join("");
    if (this.picked != null) return [k("1–9", "take that one"), k("←→", "other step"), k("Esc", "leave it")].join("");
    if (this.unknown(this.sel)) return [k("⏎", "draw its loop"), k("x", "it has none"), k("↑↓", "other loop"), k("Esc", "back")].join("");
    if (!this.loop) return [k("↑↓", "open a loop"), k("d", "draw one"), ...(this.last ? [k("u", "take back")] : []), k("Esc", "back")].join("");
    return [k("⏎", asks(this.loop) ? "confirm" : "next one"), k("↑↓", "other loop"), k("c", "change the capacitor"), k("←→", "pick a step"), k("d", "draw"), k("m", "try a move"), k("x", "not a hot loop"), k("u", "take back"), k("Esc", "back")].join("");
  }

  private numbers(l: Loop): string {
    const m = l.measured, r = l.reported;
    if (l.missing && l.nearest) return `no ${l.missing} capacitor near · nearest ${this.host.esc(l.nearest.ref)}, ${n1(l.nearest.mm)} mm`;
    if (l.missing) return `no ${l.missing} capacitor near`;
    if (m.length == null) return "nothing to measure";
    return `<b>${n1(m.length)} mm</b> round · <b>${n1(m.area)} mm²</b>${r?.over_limit ? ` <span class="tag warn">over ${n1(r.limit)} ${this.host.esc(r.unit)}</span>` : ""}`;
  }

  private row(id: string): string {
    const { esc } = this.host, l = this.find(id), open = this.sel === id;
    const draft = this.drafts.has(id) ? `<span class="tag warn">not saved</span>` : "";
    if (!l) {
      const x = this.unknown(id)!;
      return `<li class="lrow ${open ? "open" : ""}"><button class="lrhead" data-l="row" data-v="${esc(id)}" aria-expanded="${open}"><span class="lt"><b>${esc(x.ref)}</b> <span class="tag warn">loop not known</span>${draft}</span><span class="small muted">${esc(x.reason.charAt(0).toUpperCase() + x.reason.slice(1))}</span></button>
        ${open ? `<div class="lbody">${this.draft?.open ? this.drawing() : `<div class="lact"><button class="btn primary" data-l="draw">Draw its loop <kbd>⏎</kbd></button><button class="btn" data-l="leaveit" title="It stays listed under Set aside">It has none <kbd>x</kbd></button></div>`}${this.error && !this.draft?.open ? `<p class="lbad" role="alert">${esc(this.error)}</p>` : ""}</div>` : ""}</li>`;
    }
    const tag = {
      proposed: `<span class="tag ${l.certain ? "" : "warn"}">${l.certain ? "to confirm" : "to confirm, unsure"}</span>`,
      fine: `<span class="tag said">you said ${n1(l.fine)} mm is fine</span>`,
      needs_look: `<span class="tag warn">needs another look</span>`,
      confirmed: `<span class="tag said">path confirmed</span>`,
      corrected: `<span class="tag said">path corrected</span>`,
      drawn: `<span class="tag said">path drawn</span>`,
      rejected: `<span class="tag">path rejected</span>`,
    }[l.quiet && l.state === "proposed" ? "fine" : l.state];
    return `<li class="lrow ${open ? "open" : ""}"><button class="lrhead" data-l="row" data-v="${esc(id)}" aria-expanded="${open}"><span class="lt"><b>${esc(l.title)}</b>${l.node ? ` <span>${esc(l.node)}</span>` : ""} ${tag}${draft}</span>
      <span class="small muted">${esc(refsOf(l).join(" – "))}${l.steps.length ? " · " : ""}${this.numbers(l)}</span></button>${open ? this.card(l) : ""}</li>`;
  }

  private newRow(): string {
    return `<ol class="llist"><li class="lrow open"><div class="lrhead"><span class="lt"><b>New loop</b></span></div><div class="lbody">${this.drawing()}</div></li></ol>`;
  }

  private card(l: Loop): string {
    const { esc } = this.host, d = this.draft, t = this.trying;
    if (d?.open) return `<div class="lbody">${this.drawing()}</div>`;
    const say = (cls: string, lead: string, xs: string[]) => (xs.length ? `<p class="${cls}"><b>${lead}</b> ${xs.map(esc).join("; ")}.</p>` : "");
    const next = t || d ? null : this.stepOf(l);
    const f = this.finding(l), move = f?.extra?.move as (LoopMove & { before?: number; after?: number; unit?: string }) | undefined;
    const place = f ? this.host.analysis()!.findings.filter((x) => x.list === "main" && !x.merged_into && !x.decision).indexOf(f) + 1 : 0;
    const notes = this.list!.notes.filter((x) => x.loop === l.id);
    const mine = !asks(l) || l.user_state !== "proposed";
    const confirmText = d ? "Save this path" : l.state === "needs_look" ? "Confirm as it is now" : l.missing ? "Confirm: none is nearer" : "Confirm this path";
    const canBeFine = !d && !l.quiet && !l.missing && !l.look.length && l.measured.length != null && (this.list!.ask === l.id || l.fine != null || !!l.reported?.over_limit);
    const buttons = t
      ? ""
      : `<div class="lact">
        ${d || asks(l) || l.state === "proposed" ? `<button class="btn ${d || asks(l) ? "primary" : ""}" data-l="confirm" ${this.busy || d?.error ? "disabled" : ""}>${this.saving ? "Saving…" : `${confirmText}${d || asks(l) ? " <kbd>⏎</kbd>" : ""}`}</button>` : ""}
        ${d ? `<button class="btn" data-l="discard">Discard the change</button>` : l.readings.map((r, i) => `<button class="btn lreading" data-l="reading" data-v="${i}"><span>Other reading: ${esc(r.when)}</span>${i ? "" : " <kbd>o</kbd>"}</button>`).join("")}
        ${canBeFine ? `<button class="btn" data-l="fine" ${this.busy ? "disabled" : ""} title="It is not asked about again until it is more than 0.5 mm longer. The path stays unconfirmed">Its length is fine, leave it</button>` : ""}
        ${l.state === "needs_look" && !d ? `<button class="btn" data-l="step" data-v="0">Correct</button>` : ""}
        ${mine && !d && !(l.quiet && l.state === "proposed") ? `<button class="btn" data-l="forget" title="The tool's own proposal comes back">Forget my answer</button>` : ""}
      </div>`;
    return `<div class="lbody">
      ${say("lwarn", "Changed since you confirmed it:", l.look)}
      ${l.fine == null || d ? "" : `<p class="small">You said ${n1(l.fine)} mm is fine${l.quiet ? ". Nothing is asked about it until it is more than 0.5 mm longer" : `; it is ${n1(l.measured.length)} mm now`}. <button class="linkbtn" data-l="notfine">Take that back</button></p>`}
      ${l.missing ? `<p class="lwarn"><b>No ${l.missing} capacitor within 10 mm.</b> ${l.nearest ? `The nearest free one is ${esc(l.nearest.ref)} ${esc(l.nearest.value)}, ${n1(l.nearest.mm)} mm away${l.nearest.serves ? `; it probably serves ${esc(l.nearest.serves)}` : ""}.${d ? "" : " The way there is drawn as a gap."}` : "No free one was found."}</p>` : ""}
      ${d ? `<p class="lwarn"><b>Changed, not saved:</b> ${esc(d.what)}. The dashed line is the path before.</p>` : say("lwarn", "Not sure:", l.unsure)}
      ${d?.error ? `<p class="lbad" role="alert">${esc(d.error)}</p>` : ""}
      ${buttons}
      ${this.error ? `<p class="lbad" role="alert">${esc(this.error)}</p>` : ""}
      ${next ? stepBox(this.host, next, l, this.parts, "screen") : !t && !d && this.stepComing(l) ? `<p class="small muted" role="status">Working out the next step…</p>` : ""}
      ${t ? this.tryBox() : this.path(d?.steps ?? l.steps, d ? this.returnOf(d.steps) : l.return_net)}
      ${this.table(l)}
      ${t ? "" : `<div class="lact sub"><button class="btn sm" data-l="draw">Draw it myself <kbd>d</kbd></button><button class="btn sm" data-l="try" ${l.may_move && !d ? "" : "disabled"} title="${l.may_move ? "Move or turn a part in the picture and see the numbers. The board is not changed" : "Its circuits may be isolated from each other, or there is nothing to move"}">Try a move <kbd>m</kbd></button><button class="btn sm" data-l="reject">Not a hot loop <kbd>x</kbd></button></div>`}
      ${move && !t && !next && !d ? `<p class="small">Suggested: <b>${esc(move.ref)}</b>${move.before != null ? `, ${n1(move.before)} → ${n1(move.after)} ${esc(move.unit ?? "")}` : ""}. <button class="linkbtn" data-l="suggested">See it on the board</button></p>` : ""}
      ${notes.length ? `<ul class="lnotes small">${notes.map((x) => `<li><span>${esc(x.text)}</span> <button class="linkbtn" data-l="retry" data-v="${x.id}">show</button><button class="linkbtn" data-l="unnote" data-v="${x.id}">remove</button></li>`).join("")}</ul>` : ""}
      ${d ? "" : `<p class="small muted">${esc(l.reason.charAt(0).toUpperCase() + l.reason.slice(1))}.${l.tool_reads.length ? ` The tool would read it as ${l.tool_reads.map(esc).join(" – ")}.` : ""}${l.notes.length ? ` ${l.notes.map(esc).join(". ")}.` : ""}${f ? ` <button class="linkbtn" data-l="finding" data-v="${f.id}">${place ? `#${place} in the findings` : "See the finding"}</button>` : ""}</p>`}
    </div>`;
  }

  /** The path as buttons, and what may replace the one picked. No arrows: the measure has no direction. */
  private path(steps: LoopStep[], ret: string): string {
    const { esc } = this.host;
    const opts = this.options();
    const chips = steps.map((s, i) => `<button class="lstep ${s.net === ret ? "ret" : ""} ${this.picked === i ? "on" : ""}" data-l="step" data-v="${i}" aria-pressed="${this.picked === i}" title="${esc(s.net)}">${esc(pinName(s))}</button>`).join("");
    const step = this.picked != null ? steps[this.picked] : null;
    const list = opts.length
      ? `<ol class="lopts">${opts.map((o, i) => `<li><button data-l="option" data-v="${i}"><kbd>${i + 1}</kbd> <b>${esc(o.ref)}${o.pin != null ? `.${esc(o.pin)}` : ""}</b> ${esc(o.value)} · ${n1(o.mm)} mm <span class="muted">${esc(o.why)}</span>${o.warning ? `<span class="lowarn">⚠ ${esc(o.warning)}</span>` : ""}</button></li>`).join("")}</ol>`
      : "";
    return `<div class="lpath">${chips || `<span class="muted">No path yet.</span>`}</div>
      ${step ? `<div class="lpick"><div class="small">Instead of <b>${esc(pinName(step))}</b> on ${esc(shortNet(step.net))}${opts.length ? "" : ": nothing likely was found"}. Click any pad on the board, or type one:</div>${list}${this.padInput()}</div>` : !steps.length && list ? `<div class="lpick"><div class="small">Start from one of these capacitors:</div>${list}</div>` : `<div class="small muted">Wrong somewhere? Click that step, here or on the board.</div>`}`;
  }

  private padInput = () => `<input id="padName" type="text" spellcheck="false" autocomplete="off" placeholder="part and pin, e.g. C12.1" aria-label="Pad, as part and pin" value="${this.host.esc(this.typed)}" />`;

  private drawing(): string {
    const { esc } = this.host, d = this.draft!;
    const next = this.nextPads().slice(0, 6), last = d.steps[d.steps.length - 1];
    return `<p class="small">${!d.steps.length ? "Click the pads the current runs through, one after another, starting anywhere." : d.closes ? "This closes. Save it, or go on." : `Next: another pad of ${esc(last.ref)}, or a pad on ${esc(shortNet(last.net) || "its net")}.${d.steps.length > 2 ? " Click the first pad again to close." : ""}`}</p>
      <div class="lpath">${d.steps.map((s) => `<span class="lstep">${esc(pinName(s))}</span>`).join("") || `<span class="muted">No pad yet.</span>`}</div>
      ${[this.error, d.error].filter(Boolean).map((x) => `<p class="lbad" role="alert">${esc(x)}</p>`).join("")}
      ${next.length ? `<div class="lnext">${next.map((p, i) => `<button class="lstep" data-l="next" data-v="${i}"><kbd>${i + 1}</kbd> ${esc(p.ref)}.${esc(p.pin)} <span class="muted">${esc(shortNet(p.net))}</span></button>`).join("")}</div>` : ""}
      ${this.padInput()}
      <div class="lact"><button class="btn primary" data-l="confirm" ${d.closes && !this.saving ? "" : "disabled"}>${this.saving ? "Saving…" : "Save this loop <kbd>⏎</kbd>"}</button><button class="btn" data-l="undo" ${d.steps.length ? "" : "disabled"}>Undo last <kbd>u</kbd></button><button class="btn" data-l="discard">Discard</button></div>`;
  }

  private tryBox(): string {
    const t = this.trying!;
    return `<div class="ltry"><div class="small"><b>Trying a move.</b> <span class="muted">Only in this picture: nothing is written.</span></div><div id="trySay" class="small">${this.trySay()}</div>
      <div class="lact"><button class="btn primary" data-l="keep" ${t.moves.size ? "" : "disabled"}>Keep as a note <kbd>n</kbd></button><button class="btn" data-l="turn">Turn 90° <kbd>r</kbd></button><button class="btn" data-l="reset" ${t.moves.size ? "" : "disabled"}>Put back</button><button class="btn" data-l="try">Stop <kbd>Esc</kbd></button></div></div>`;
  }

  private table(l: Loop): string {
    const { esc } = this.host, t = this.trying, d = this.draft, big = !t && !d ? l.larger_cap : null;
    const m = l.measured, other = d?.loop?.measured ?? (big ? this.detail?.larger?.measured : undefined), about = d ? d.loop : l;
    if (m.length == null && m.cap_mm == null) return "";
    const extra = t ? "trying" : d ? "changed" : big ? `with ${big.ref}` : "";
    const row = (name: string, now: string, then = "", id = "") => `<tr><th>${name}</th><td ${extra ? "" : 'colspan="2"'}>${now}</td>${extra ? `<td class="then" ${id ? `id="${id}"` : ""}>${then}</td>` : ""}</tr>`;
    const area = (x: LoopMeasure) => `${n1(x.area)} mm²${x.area_of === "hull" ? ` ${HULL}` : ""}`;
    const wide = (name: string, text: string) => `<tr><th>${name}</th><td class="wide" colspan="2">${text}</td></tr>`;
    const c = d || t ? undefined : this.copper?.loops[l.id];
    const along = c?.show && c.length != null
      ? wide("Along the copper", `${n1(c.length)} mm${c.straight != null ? ` (straight ${n1(c.straight)})` : ""}${c.confirmed ? "" : ` <span class="muted">for the path as proposed</span>`}${c.notes.map((x) => `<div class="muted lcnote">${esc(x)}</div>`).join("")}`)
      : c?.reason?.code === "plane"
        ? wide("Along the copper", `<span class="muted" title="${esc(c.text)}">no number: ${esc((c.text || c.reason.text).split(", so ")[0].replace(/^T/, "t").replace(/\.$/, ""))}</span>`)
        : !c && !d && !t && !l.missing && l.steps.length && /^(working|fills_stale)$/.test(this.copper?.state ?? "")
          ? wide("Along the copper", `<span class="muted">${this.copper!.state === "working" ? "measuring…" : "not measured: the zones have to be filled again first"}</span>`) : "";
    const head = `<table class="lnum">
      ${extra ? `<tr><th></th><td class="muted">${d ? "before" : l.cap ? `with ${esc(l.cap)}` : "now"}</td><td class="then muted">${esc(extra)}</td></tr>` : ""}
      ${m.length != null ? row("Path length", `${n1(m.length)} mm`, d ? `${n1(roundLength(d.steps.map((s) => s.at)))} mm` : big ? `${n1(big.length)} mm` : "–", "tryLen") : ""}
      ${along}
      ${m.area != null ? row("Area", area(m), other?.area != null ? area(other) : big && this.detail ? "not measured: no path" : "–", "tryArea") : ""}
      ${m.cap_mm != null ? row("Supply pin to capacitor", `${n1(m.cap_mm)} mm`, big ? `${n1(big.mm)} mm` : other?.cap_mm != null ? `${n1(other.cap_mm)} mm` : "–", "tryCap") : ""}`;
    if (t || !about) return `${head}</table>`; // the rest is not known while parts are being moved
    const w = about.measured, rep = about.reported;
    const plane = !w.plane ? "none found" : w.plane_filled === false ? `${esc(shortNet(w.plane_net ?? ""))} on ${esc(w.plane)}, not filled yet` : `${esc(shortNet(w.plane_net ?? ""))} on ${esc(w.plane)}, under ${Math.round((w.plane_share ?? 0) * 100)} % of it`;
    const vias = Object.entries(w.return?.vias ?? {});
    const none = vias.length && vias.every(([, n]) => !n);
    return `${head}
      ${w.length != null ? wide("Plane under the loop", plane) : ""}
      ${vias.length ? wide("Vias at the ground ends", vias.map(([p, n]) => `${esc(p)} <b>${n}</b>`).join(", ") + (none && w.return?.to_via != null ? ` <span class="muted">(nearest ${n1(w.return.to_via)} mm)</span>` : "")) : ""}
      ${w.sides === 2 ? wide("Sides used", "both: the path changes side") : ""}
      ${w.height != null ? wide("Height to the plane", `${w.height} mm`) : w.why ? wide("Height to the plane", `not used: ${esc(w.why)}. <button class="linkbtn" data-l="stackup">Set the stackup</button>`) : ""}
      ${rep ? wide("Reported when", `${esc(rep.metric)} is above ${n1(rep.limit)} ${esc(rep.unit)}; ${rep.over_limit ? `<b class="warn-text">this one is ${n1(rep.value)}</b>` : `this one is ${n1(rep.value)}`}`) : about.scored ? "" : wide("Reported when", "never: this kind is only measured")}
    </table>`;
  }
}
