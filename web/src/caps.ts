// Stitching capacitors: the whole job on the problem's own page, from the offer to the symbols, and the same for the
// tab Changes: symbols that wait for the schematic, notes, what was added. The work is done by
// emc_advisor/caps_desk.py, whose texts are written for the user and shown as they are.
import { capsApi, kicadFront, partsApi, type CapOpt, type LoopCapReq } from "./api";
import type { Waits } from "./kline";
import { setHtml } from "./live";
import { halfPitch } from "./step";
import type { Finding, Need, Shape, Status, XY } from "./types";

export interface CapsJob { what: string; auto: boolean; loop?: string | null; text: string; step: string; since: number; elapsed: number; expected: number | null; now: string[]; can_stop: boolean;
  steps?: { id: string; label: string; state: "todo" | "now" | "skipped" | "done" }[];
  saved?: boolean; // KiCad had unsaved edits, saved them, and the job goes on with them
  finished?: boolean; // its answer is out; the server only reads the written board again
}
export interface CapsStatus { version: number; job: CapsJob | null; line: string; schematic: string; settling: boolean }
interface LoopSize { length: number | null; via_mm: number; whole: number | null } // whole: with the way through the board
export interface CapOffer {
  id: string; nets: string[]; at: XY; angle: number; side: string; distance_mm: number; findings: string[]; notes: string[];
  loop?: { id: string; before: LoopSize; after: LoopSize }; // of a capacitor for a hot loop
  half?: number; // middle to pad, by its size
  rating?: string; // the voltage between the nets, and what the part must stand
  worse?: string[]; // what it would make worse; ``notes`` starts with the same lines
  vias: { at: XY; size: number; drill: number }[];
  tracks: { start: XY; end: XY; width: number }[];
}
/** What to settle in KiCad. ``actions``: buttons, where the server offers any. */
export interface CapNote {
  kind: string; refs: string[]; text: string; add_again: boolean;
  sheet?: string; sheet_now?: string;
  moving?: boolean; pending?: string; // clicked, and waits for the schematic to be closed; ``pending``: the action
  actions?: { id: string; label: string; ready: boolean; why?: string }[];
}
interface Refusal { finding: string; title: string; at?: XY; reason: string; choice?: string; why?: string }
export interface Caps {
  version: number;
  part: { lib_id: string; value: string; footprint: string } | null;
  plan: { caps: CapOffer[]; refused: Refusal[]; warnings: string[]; asked: string[] | null; between?: string[]; current: boolean } | null;
  loop?: { loop: string; part: LoopCapReq["part"]; volts: number | null; caps: CapOffer[]; refused: Refusal[]; warnings: string[]; current: boolean } | null;
  last: { what: string; loop?: string | null; ok: boolean; stopped: boolean; at: number; message: string; refused: Refusal[]; notes: string[]; refs: string[]; status?: string; changed?: { title: string; text: string }[] } | null;
  done?: { route: string; refs: string[]; text: string } | null; // how the last of them got into the schematic
  routes?: { id: string; ready: boolean; why: string }[]; // the two ways into the schematic
  paste: { sheet: string; refs: string[]; text: string; label?: string }[];
  problems: string[];
  notes: CapNote[];
  events: { n: number; at: number; kind: string; refs: string[]; text: string }[];
  caps: { ref: string; nets: string[]; value: string; at: XY; sheet: string; status: string; findings: string[] }[];
  batches: { id: string; at: number; refs: string[]; undone: number | null; loop?: string | null }[];
}

interface Host {
  esc: (s: string) => string;
  findings: () => Finding[];
  name: (net: string) => string;
  /** Why nothing can be written or looked for now; "" if it can. */
  off: () => string;
  ask: (html: string, yes: string) => Promise<boolean>;
  toast: (msg: string, kind?: "info" | "error") => void;
  pickPart: () => void;
  goTo: (finding: string) => void;
  /** The open question about this net, if there is one. */
  question: (net: string) => string | null;
  sayRole: (net: string) => void; // the roles screen, at this net
  /** The findings whose card is open. */
  open: () => string[];
  /** The hot loop whose box is on the page, on a card or on the loop screen. */
  openLoop: () => string | null;
  goLoop: (id: string) => void;
  /** The tab Changes is open: what was added is on the page, with "Take out". */
  changesOpen: () => boolean;
  /** Can the advisor bring a KiCad window to the front? */
  canRaise: () => boolean;
  soon: () => void; // look at the server's state now
  changed: () => void; // draw the block, the cards and the board again
}

const SETTLING = "The schematic was closed. The advisor writes it in a moment.";
const TOLD = new Set(["pasted", "written", "relinked", "off_board", "moved", "dropped", "back", "removed"]); // the other kinds stand in ``notes``
const SAVE = /Mac/.test(navigator.platform) ? "Cmd" : "Ctrl";
const KIND: Record<string, string> = { fast_digital: "fast data", clock: "a clock", rf: "a radio line", ground: "a ground", power: "a supply", switch_node: "a switching node", gate_drive: "a gate drive", slow_digital: "slow logic", analog: "an analog line" };
/** What was asked for on a finding's card, so that a job that added nothing says so there. */
interface Tried {
  what: string; // as the server calls the job
  of: Pick<Finding, "id" | "check" | "key">[];
  was: number; // ``last.at`` at the click: a later one is the answer
  version: number;
  stopped: boolean; // with the page's Stop
  loop?: string; // asked for this hot loop, not for findings
  note: string; // what the server's ``last`` does not have: a call it turned down, a search that did not finish
}
const optKey = (o: { lib_id: string; value: string; footprint: string }) => [o.lib_id, o.value, o.footprint].join("|");
const pasteKey = (p: { sheet: string; refs: string[] }) => `${p.sheet} ${p.refs.join(" ")}`;
const listed = (x: string[]) => (x.length > 1 ? `${x.slice(0, -1).join(", ")} and ${x[x.length - 1]}` : (x[0] ?? ""));
const sheetName = (s: string) => s.replace(/^\/|\/$/g, "");
const onSheet = (s: string) => (sheetName(s) ? `sheet ${sheetName(s)}` : "the main sheet");

export class CapsBlock {
  data: Caps | null = null;
  private now: CapsStatus | null = null;
  private key = ""; // what ``data`` was read for
  private reading = false;
  private failed = "";
  private copied = new Set<string>(); // what was copied and still waits, as ``pasteKey``
  private unfolded = new Set<string>(); // refusals
  private asking = false; // a call is on its way
  private tried: Tried | null = null;
  private unsaved = ""; // the server's sentence about changes KiCad has not saved; "" if there are none, or it cannot be told
  private askedFor = ""; // where and for which analysis ``unsaved`` was asked
  private nth = 0;
  private rev = "";
  private openPlan = false;
  private closing = false; // you went to close the schematic
  private raised = ""; // which window to click, where it could not be brought to the front
  private picks = new Map<string, { part: string; volts: string }>(); // for a loop's capacitor: what you chose and typed
  private options: CapOpt[] | null = null; // the capacitors of this project
  private fetching = false;

  constructor(private host: Host) {
    document.addEventListener("click", (e) => {
      const b = (e.target as Element).closest<HTMLElement>("[data-caps]");
      if (b) this.act(b.dataset.caps!, b.dataset.v ?? "", b.closest<HTMLElement>("[data-capof]")?.dataset.capof?.split(" ") ?? []);
    });
    document.addEventListener("toggle", (e) => {
      const d = e.target as HTMLDetailsElement, fold = d.dataset?.fold ?? "";
      if (fold.startsWith("why:")) d.open ? this.unfolded.add(fold) : this.unfolded.delete(fold);
      if (d.dataset.fold === "plan" && this.openPlan !== d.open) {
        this.openPlan = d.open;
        this.compare();
      }
    }, true);
    document.addEventListener("input", (e) => {
      const el = e.target as HTMLInputElement | HTMLSelectElement, what = el.dataset?.capin, id = el.dataset?.v ?? "";
      if (!what) return;
      this.picks.set(id, { ...this.pick(id), [what]: el.value });
      if (what === "part") return void (el.blur(), this.host.changed());
      const b = document.querySelector<HTMLButtonElement>(`[data-caps="lplan"][data-v="${CSS.escape(id)}"]`);
      if (b && !this.host.off() && !this.job) b.disabled = !(Number(el.value) > 0) || !this.pick(id).part;
    });
  }

  private pick = (id: string) => this.picks.get(id) ?? { part: "", volts: "" };

  forget() {
    this.picks.clear();
    this.options = null;
    this.data = this.now = this.tried = null;
    this.unsaved = this.askedFor = "";
    this.nth++;
    this.key = this.failed = this.raised = "";
    this.closing = false;
    this.copied.clear();
    this.unfolded.clear();
  }

  /** Something of yours is going on or about to: ask the server more often. */
  get lively(): boolean {
    return !!this.now?.settling || (!!this.now?.job && !this.now.job.auto);
  }

  private get job(): CapsJob | null {
    return this.now?.job && !this.now.job.auto && !this.now.job.finished ? this.now.job : null;
  }

  /** With every status answer. ``rev``: the analysis on the page; a plan is good for one of them. */
  follow(s: Status, rev: string) {
    if (!s.caps) return;
    this.now = s.caps;
    this.rev = `${rev} ${s.sha1}`;
    const key = JSON.stringify([s.path, s.session, s.caps.version, rev]);
    if (key !== this.key && !this.reading) void this.read(key, s.session);
  }

  private async read(key: string, session: string) {
    this.reading = true;
    const board = JSON.parse(key)[0];
    try {
      const d = await capsApi.get();
      if (this.now && JSON.parse(key)[0] === board) this.data = d;
      this.key = key;
      this.failed = "";
      if (!d.paste.length && !d.notes.some((n) => n.pending)) this.closing = false, this.raised = "";
      this.settle(d);
      this.tell(d, session);
    } catch (e) {
      this.key = key; // not again until something changes
      this.data = null;
      this.failed = (e as Error).message;
    }
    this.reading = false;
    this.host.changed();
  }

  /** A search that did not finish leaves nothing behind on the server: note it when it is over. */
  private settle(d: Caps) {
    const t = this.tried;
    if (t?.what !== "plan" || t.note || this.asking || this.job || this.now?.version !== d.version || d.version <= t.version) return;
    if (t.loop ? d.loop?.current && d.loop.loop === t.loop : d.plan?.current) this.tried = null; // the card shows what was found
    else if (!d.last || d.last.at === t.was) t.note = t.stopped ? "You stopped the search. Nothing was written." : "The search was interrupted, or a file was saved meanwhile. Nothing was written.";
  }

  /** Each event once, also over a reload of the page. */
  private tell(d: Caps, session: string) {
    const [was, n] = JSON.parse(sessionStorage.getItem("emc.caps.seen") ?? '["", 0]') as [string, number];
    const top = Math.max(0, ...d.events.map((e) => e.n));
    const from = was === session ? n : was ? 0 : top; // a page that was just opened does not repeat old ones
    const fresh = d.events.filter((e) => e.n > from && TOLD.has(e.kind));
    sessionStorage.setItem("emc.caps.seen", JSON.stringify([session, Math.max(top, was === session ? n : 0)]));
    if (fresh.length) this.host.toast(`${fresh.map((e) => e.text).join(". ")}.`);
  }

  // ---- doing something ----------------------------------------------------------------------------

  /** ``of``: the findings of the card that was clicked on; none for the block above. */
  private act(what: string, v: string, of: string[] = []) {
    const d = this.data;
    if (what === "part") return this.host.pickPart();
    if (what === "net") return this.host.sayRole(v);
    if (what === "goto") return v.startsWith("loop:") ? this.host.goLoop(v.slice(5)) : this.host.goTo(v);
    if (what === "stop") {
      if (this.tried) this.tried.stopped = true;
      return void this.send(() => capsApi.cancel());
    }
    if (what === "seen") {
      if (v) sessionStorage.setItem("emc.caps.last", v);
      this.tried = null;
      return this.host.changed();
    }
    if (!d) return;
    if (what === "copy") {
      const p = d.paste[Number(v)];
      if (!p) return;
      // in the click itself: later the browser no longer allows it
      navigator.clipboard.writeText(p.text).then(
        () => {
          this.copied.add(pasteKey(p));
          this.closing = false;
          this.host.changed();
          this.front();
        },
        () => this.host.toast("The browser did not allow copying. Click on the page once and try again.", "error"),
      );
      return;
    }
    if (what === "close") {
      this.closing = true;
      this.host.changed();
      return this.front();
    }
    if (this.asking) return;
    if (what.startsWith("note:")) {
      const id = what.slice(5), refs = v.split(" ");
      if (id === "put_back") return void this.send(() => capsApi.putBack(refs));
      const [name, cancel] = id.split(":"), go = { move: capsApi.move, drop_symbols: capsApi.dropSymbols }[name];
      if (!go) return;
      if (cancel) this.closing = false, this.raised = "";
      else if (this.now?.schematic === "open") this.front(), (this.closing = true); // it waits for you to close the schematic
      return void this.send(() => go(refs, !!cancel));
    }
    if (what === "lplan" || what === "ladd") {
      const r = this.request(v);
      if (!r) return;
      this.tried = { what: what === "lplan" ? "plan" : "accept", loop: v, of: [], was: d.last?.at ?? 0, version: this.now?.version ?? d.version, stopped: false, note: "" };
      return void this.send(() => (what === "lplan" ? capsApi.loopPlan(r) : capsApi.loopAccept(r)));
    }
    const from = this.host.findings().filter((f) => of.includes(f.id));
    if (what !== "out") this.tried = from.length
      ? { what: what === "plan" || what === "between" ? "plan" : "accept", of: from.map(({ id, check, key }) => ({ id, check, key })), was: d.last?.at ?? 0, version: this.now?.version ?? d.version, stopped: false, note: "" }
      : null;
    if (what === "plan") return void this.send(() => capsApi.plan());
    if (what === "sync") return void this.send(() => capsApi.sync());
    if (what === "again") return void this.send(() => capsApi.restore(v.split(" ")));
    if (what === "add") return void this.send(() => capsApi.accept(v.split(" ")));
    if (what === "between") return void this.send(() => capsApi.plan([v], [v])); // shows the spot; "Add capacitor" is the next click
    if (what === "all") return void this.send(() => capsApi.accept([...new Set(this.plain(d).flatMap((c) => c.findings))]));
    if (what === "out") {
      const b = d.batches.find((x) => x.id === v), refs = b?.refs.join(", ") ?? "";
      void this.host.ask(`<b>Take ${this.host.esc(refs)} out?</b><p class="muted">Out of the board and the schematic, with the vias and tracks that came along.</p>`, "Take out").then((yes) => { if (yes) void this.send(() => capsApi.undo(v)); });
    }
  }

  /** Straight from your click, and only then: KiCad's schematic comes to the front. */
  private front() {
    this.raised = "";
    if (this.host.canRaise()) kicadFront("schematic").then((r) => { if (!r.raised) (this.raised = r.text), this.host.changed(); }, () => ((this.raised = "KiCad could not be brought to the front. Click on its schematic window."), this.host.changed()));
  }

  private async send(call: () => Promise<unknown>) {
    if (this.asking) return;
    this.asking = true;
    try {
      await call();
    } catch (e) {
      const m = (e as Error).message, text = m[0].toUpperCase() + m.slice(1), t = this.tried;
      if (t && !t.stopped && this.shown(t)) t.note = /[.!?]$/.test(text) ? text : `${text}.`;
      else this.host.toast(text, "error");
      this.host.changed();
    }
    this.asking = false;
    this.host.soon();
  }

  // ---- on a finding's card ------------------------------------------------------------------------

  /** Is this one of the findings it was asked for? A save can give a finding a new id. */
  private isOf(t: Tried, f: Finding): boolean {
    return t.of.some((x) => x.id === f.id || (x.check === f.check && x.key === f.key && !this.host.findings().some((g) => g.id === x.id)));
  }

  /** Is a card open that tells how it ended? */
  private shown(t: Tried): boolean {
    if (t.loop) return this.host.openLoop() === t.loop;
    const open = this.host.open();
    return this.host.findings().some((f) => open.includes(f.id) && this.isOf(t, f));
  }

  /** Why the last click on this card added nothing; the next click is the button below it. */
  private outcome(of: Finding[], loop?: string): { text: string; at: string; warn: boolean } | null {
    const t = this.tried, d = this.data, l = d?.last;
    if (!t || !d || this.job || !(loop ? t.loop === loop : of.some((f) => this.isOf(t, f)))) return null;
    if (t.note) return { text: t.note, at: "", warn: !t.stopped && t.what !== "plan" };
    if (!l || l.at === t.was || l.what !== t.what || this.now?.version !== d.version || sessionStorage.getItem("emc.caps.last") === String(l.at)) return null;
    const why = l.refused.filter((r) => loop || t.of.some((x) => x.id === r.finding)).map((r) => r.reason).join("; ");
    if (l.ok) return why ? { text: `None was added here: ${why}.`, at: String(l.at), warn: true } : null;
    if (l.status === "changed" && l.changed?.length)
      return { text: `KiCad saved your edits first. They change the offer, so nothing was added: ${l.changed.map((c) => (c.text.startsWith(`${c.title}: `) ? c.text.slice(c.title.length + 2) : c.text)).join("; ")}.`, at: String(l.at), warn: true }; // the title stands above
    const text = [l.message, why].filter(Boolean).join(" ").trim() || "Nothing was added.";
    return { text: /[.!?]$/.test(text) ? text : `${text}.`, at: String(l.at), warn: !l.stopped };
  }

  /** Does the tool advise a stitching capacitor here? */
  private wanted(f: Finding): boolean {
    const x = f.extra as { need?: string; reference_change?: { bridged_by?: unknown } } | undefined;
    return (f.check === "return_via" && x?.need === "cap") || (f.check === "return_gap" && !!x?.reference_change && !x.reference_change.bridged_by);
  }

  private offers(ids: string[]): CapOffer[] {
    const p = this.data?.plan;
    return p?.current ? p.caps.filter((c) => c.findings.some((i) => ids.includes(i))) : [];
  }

  /** Ask for KiCad's unsaved changes where a click would write, once for each place and analysis; ``again``: you
   *  come back to the window, perhaps from KiCad. Not on a timer: comparing takes up to 2 s. */
  compare(again = false) {
    const d = this.data, open = this.host.open();
    if (!d || this.job || this.now?.version !== d.version) return;
    const loop = this.host.openLoop(), add = (!!loop && !!this.loopOffer(loop)) || this.host.findings().some((f) => open.includes(f.id) && this.offers([f.id]).length);
    const live = d.batches.filter((b) => !b.undone && b.refs.length), here = d.caps.filter((c) => c.findings.some((i) => open.includes(i))).map((c) => c.ref);
    const out = live.some((b) => this.host.changesOpen() || b.refs.some((x) => here.includes(x))), all = this.host.changesOpen() && this.openPlan && !!d.plan?.current && this.plain(d).length > 1;
    const where = add || out || all ? JSON.stringify([add ? [...open, loop] : [], out, all, this.rev, d.last?.at]) : "";
    if (where === this.askedFor && !(again && where)) return;
    if (!again) this.unsaved = "";
    this.askedFor = where;
    const n = ++this.nth;
    if (!where) return;
    capsApi.unsaved().then((r) => r.text, () => "").then((text) => {
      if (n !== this.nth || text === this.unsaved) return;
      this.unsaved = text;
      this.host.changed();
    });
  }

  /** What "Add all" takes: never one between two supplies. */
  private plain(d: Caps): CapOffer[] {
    return d.plan?.caps.filter((c) => !c.findings.some((i) => d.plan!.between?.includes(i))) ?? [];
  }

  private unsavedLine(): string {
    return this.unsaved && !this.job ? `<div class="small capnote capunsaved" role="status">${this.host.esc(this.unsaved)}</div>` : "";
  }

  private button(what: string, v: string, label: string, cls = "btn sm"): string {
    const off = this.host.off() || (this.job ? `${this.job.text} is still going on` : "");
    return `<button class="${cls}" data-caps="${what}" data-v="${this.host.esc(v)}" ${off ? `disabled title="${this.host.esc(off)}"` : ""}>${label}</button>`;
  }

  /** ``said``: what the box says already. */
  private offer(c: CapOffer, said = ""): string {
    const { esc, name } = this.host, worse = c.worse ?? [], volts = c.rating?.match(/\d+(\.\d+)? V\b/g) ?? [];
    const told = !!c.rating && (said.includes(c.rating) || (volts.length > 0 && volts.every((v) => said.includes(v)))), line = (n: string) => `<div class="small capnote">${esc(n[0].toUpperCase() + n.slice(1))}</div>`;
    return `<div>${esc(c.nets.map(name).join(" to "))}, ${c.distance_mm} mm away, on the ${c.side === "B" ? "back" : "front"}${c.vias.length ? `, with ${c.vias.length} via${c.vias.length > 1 ? "s" : ""}` : ""}</div>${worse.length ? line("What gets worse with it there:") : ""}${worse.map((n) => `<div class="small capworse">${esc(`• ${n[0].toUpperCase()}${n.slice(1)}`)}</div>`).join("")}${c.rating && !told ? line(c.rating) : ""}${c.notes.filter((n) => !worse.includes(n) && !(c.rating && /^check that the capacitor is rated/i.test(n))).map(line).join("")}`;
  }

  // ---- a capacitor for a hot loop -------------------------------------------------------------------

  /** The place that was found for this loop, while it is good for the board as it is. */
  loopOffer(id: string): CapOffer | null {
    const l = this.data?.loop, c = l?.current && l.loop === id ? l.caps[0] : undefined;
    return c ? { ...c, half: halfPitch(l!.part.footprint) } : null;
  }

  private request(id: string): LoopCapReq | null {
    const { part, volts } = this.pick(id), o = this.options?.find((x) => optKey(x) === part);
    return o ? { loop: id, part: { lib_id: o.lib_id, value: o.value, footprint: o.footprint }, volts: Number(volts) > 0 ? Number(volts) : null } : null;
  }

  /** The controls in the box "Next step": you pick the part, then look for a place, then add it. */
  capacitor(need: Need, said = ""): { html: string; offer: CapOffer | null; done?: boolean } {
    const d = this.data, { esc, name } = this.host, id = need.loop_id, none = { html: "", offer: null };
    if (!d) return none;
    const least = /^several/.test(need.size ?? "") ? 2e-6 : need.min_farads * 0.999, less = (o?: CapOpt) => !!o && (o.farads ?? 0) < least; // "several µF": from 2 µF on
    if (!this.picks.has(id) && d.loop?.loop === id && this.options && !less(this.options.find((o) => optKey(o) === optKey(d.loop!.part)))) this.picks.set(id, { part: optKey(d.loop.part), volts: String(d.loop.volts ?? "") }); // picked before the page was loaded again
    if (!this.options && !this.fetching) {
      this.fetching = true;
      partsApi.options().then((r) => (this.options = r.caps), () => (this.options = [])).finally(() => ((this.fetching = false), this.host.changed()));
    }
    const refs = d.batches.filter((b) => b.loop === id && !b.undone).flatMap((b) => b.refs);
    if (refs.length) return { ...none, done: true, html: `<div>${esc(refs.join(", "))} was added for this loop.</div>${this.after(refs)}` };
    if (this.job?.loop === id)
      return { offer: this.job.what === "plan" ? null : this.loopOffer(id), html: this.jobBar() };
    if (!this.options) return { ...none, html: `<div class="small muted">Reading the project's capacitors…</div>` };
    const fits = this.options.filter((o) => !/(^|:)(CP_|C_Rect_|C_Radial_|CAP-(SMD|TH)_BD)/.test(o.footprint) && !/(^|[^n])polari[sz]ed/i.test(o.description) && o.footprint && o.farads != null && o.farads >= need.min_farads * 0.999), small = need.min_farads >= 1e-6 ? `${+(need.min_farads * 1e6).toPrecision(3)} µF` : `${+(need.min_farads * 1e9).toPrecision(3)} nF`;
    const size = need.size ?? `${small} or more`;
    const r = this.request(id), l = d.loop?.current && d.loop.loop === id && r && optKey(d.loop.part) === this.pick(id).part && (d.loop.volts ?? null) === r.volts ? d.loop : null;
    const end = this.outcome([], id), offer = l ? this.loopOffer(id) : null, v = this.pick(id);
    const ended = end ? `<div class="caplast capended ${end.warn ? "warn" : ""}" role="status"><button class="btn tiny" data-caps="seen" data-v="${end.at}" aria-label="Dismiss" title="Dismiss">×</button>${esc(end.text.slice(0, 1).toUpperCase() + end.text.slice(1))}</div>` : "";
    const why = l && !offer ? l.refused[0] : undefined;
    const ask = !need.volts || why?.why === "volts";
    const form = !fits.length
      ? `<div class="capnote small">This project has no ceramic capacitor of ${esc(size)} with a footprint. Add one to its library or schematic first.</div>`
      : `<div class="capform"><select data-capin="part" data-v="${esc(id)}" aria-label="Capacitor to add"><option value="">Pick a part, ${esc(size)}…</option>${fits.map((o) => `<option value="${esc(optKey(o))}" ${optKey(o) === v.part ? "selected" : ""}>${esc([o.lib_id.split(":").pop(), o.value, o.size || o.footprint.split(":").pop()].filter((x, i, all) => x && all.findIndex((y) => y?.includes(x)) === i).join(" · "))}${less(o) ? " · smaller than asked for" : ""}</option>`).join("")}</select>
        ${less(fits.find((o) => optKey(o) === v.part)) ? `<div class="small capnote">Smaller than the step asks for (${esc(size)}). It may be too little for this current.</div>` : ""}
        ${ask ? `<label>Volts between ${esc(name(need.supply))} and ${esc(name(need.return))} <input type="number" min="0.1" step="any" data-capin="volts" data-v="${esc(id)}" value="${esc(v.volts)}" /></label>` : offer?.rating || /\bvoltage\b|\d ?V\b/.test(said) ? "" : `<div class="small muted">${need.volts!.value} V between ${esc(name(need.supply))} and ${esc(name(need.return))}, from their names. Pick one that is rated for more.</div>`}</div>`;
    const missing = !v.part ? "Pick a capacitor first" : ask && !(Number(v.volts) > 0) ? "Say how many volts first" : "";
    const word = "Look for a place"; // the step's text names it
    const look = !fits.length || offer ? "" : missing ? `<button class="btn sm" data-caps="lplan" data-v="${esc(id)}" disabled title="${missing}">${word}</button>` : this.button("lplan", id, word);
    const say = why ? `<div class="capnote small">${esc(why.reason[0].toUpperCase() + why.reason.slice(1))}${/[.!?]$/.test(why.reason) ? "" : "."}</div>` : "";
    return { offer, html: `${ended}${form}${say}${offer ? this.offer(offer, said) + this.unsavedLine() : ""}<div class="capacts">${offer ? this.button("ladd", id, "Add capacitor", "btn sm primary") : look}</div>${look && !end && !why ? `<div class="small muted">Whether there is room for one shows after the search.</div>` : ""}` };
  }

  // ---- the card of a finding that a stitching capacitor would help -----------------------------------

  /** ``of``: the findings the open card is about. ``fix``: what the finding says to do, said here and only here; ``note``: it is
   *  no more than a note; ``held``: the question it waits for is on the card already. */
  card(of: Finding[], { fix = "", label = "Suggested fix", note = false, held: said = null as Finding | null } = {}): string {
    const d = this.data, { esc, name } = this.host;
    if (!d) return "";
    const there = d.caps.filter((c) => of.some((f) => c.findings.includes(f.id)));
    const done = there.length ? this.after(there.map((c) => c.ref)) : "";
    const open = of.filter((f) => !there.some((c) => c.findings.includes(f.id)));
    const end = this.outcome(of);
    const ended = end ? `<div class="caplast capended ${end.warn ? "warn" : ""}" role="status"><button class="btn tiny" data-caps="seen" data-v="${end.at}" aria-label="Dismiss" title="Dismiss">×</button>${esc(end.text.slice(0, 1).toUpperCase() + end.text.slice(1))}</div>` : "";
    if (this.job && !this.job.loop && this.tried && of.some((f) => this.isOf(this.tried!, f))) return `<div class="fix capoffer plain" data-capof="${esc(of.map((f) => f.id).join(" "))}">${this.jobBar()}</div>`;
    const wrap = (body: string, plain = true) => (done || body || ended ? `<div class="fix capoffer ${(plain && !fix) || note ? "plain" : ""}" data-capof="${esc(of.map((f) => f.id).join(" "))}"><span class="label">${fix ? esc(label) : "Stitching capacitor"}</span>${fix ? `<div class="capfix">${esc(fix)}</div>` : ""}${ended}${done}${body}</div>` : "");
    if (!d.part) return wrap(open.some((f) => this.wanted(f)) ? `<button class="linkbtn" data-caps="part">Pick the capacitor to use</button><div class="small muted">From your project's libraries and this board. It is kept for this board.</div>` : "");

    const want = open.filter((f) => f.stitch_cap), held = (f: Finding) => f.extra?.fix_waits_for as { kind: string; nets?: string[]; roles?: Record<string, string> } | undefined;
    const known = said && held(said), same = (w: ReturnType<typeof held>) => !!known && w?.kind === known.kind && (w.nets ?? []).every((n) => known.nets?.includes(n));
    const waits = this.heldFor(want.map(held).filter((w) => !!w && !same(w)).map((w) => w!));
    const free = want.filter((f) => !held(f)), ids = free.map((f) => f.id), p = d.plan;
    const whose = (id: string) => (of.length > 1 ? free.find((f) => f.id === id) : undefined);
    const no = (list: Refusal[]) => list.map((r) => this.refusal(r, whose(r.finding))).join("");
    if (this.job?.what === "plan" && !this.job.loop && ids.length) return wrap(`<div class="muted">Looking for places…</div>${waits}`);
    // the search may have been for one of the group only: the others stay as they were
    const asked = (f: Finding) => !!p?.current && (!p.asked || p.asked.includes(f.id)), rest = free.filter((f) => !asked(f));
    let found = "", got = false;
    if (p?.current && rest.length < free.length) {
      const offers = this.offers(ids), served = ids.filter((i) => offers.some((c) => c.findings.includes(i)));
      got = !!offers.length;
      found = offers.map((c) => this.offer(c)).join("") +
          (offers.length ? `${this.unsavedLine()}<div class="capacts">${this.button("add", served.join(" "), offers.length > 1 ? `Add ${offers.length} capacitors` : "Add capacitor", "btn primary")}${this.part()}</div>` : "") +
          no(p.refused.filter((r) => ids.includes(r.finding) && !rest.some((f) => f.id === r.finding)));
    }
    // not searched yet: what can be told without looking for a place
    const pairs = [...new Set(rest.flatMap((f) => f.stitch_cap!.nets.map((n) => n.map(name).join(" and "))))];
    const look = !pairs.length ? ""
      : `<div class="capacts">${this.button("plan", "", end ? "Look again" : "Look for a place", "btn primary")}${this.part()}</div><div class="small muted">Between ${esc(pairs.join("; "))}. Whether there is room for one shows after the search.</div>`;
    return wrap(found + look + no(rest.flatMap((f) => f.stitch_cap!.refused.map((r) => ({ ...r, finding: f.id, title: f.title })))) + waits, !got);
  }

  /** What you have to say first, with the way straight to it. */
  private heldFor(held: { kind: string; nets?: string[]; roles?: Record<string, string> }[]): string {
    const { esc, name } = this.host, nets = new Map(held.filter((w) => w.kind === "net").flatMap((w) => (w.nets ?? []).map((n) => [n, w.roles?.[n] ?? ""] as const)));
    const rows = [...nets].map(([n, role]) => {
      const q = this.host.question(n);
      return `<div class="capwait">Waits until you ${KIND[role] ? `confirm that ${esc(name(n))} is ${KIND[role]}` : `say what ${esc(name(n))} is`}. <button class="linkbtn" ${q ? `data-goto="${esc(q)}">Go to the question` : `data-caps="net" data-v="${esc(n)}">Confirm or change it`}</button></div>`;
    });
    if (held.some((w) => w.kind !== "net")) rows.push(`<div class="capwait">Waits for the answer named above.</div>`);
    return rows.join("");
  }

  /** One line that unfolds. ``of``: whose it is, where the card is about several. */
  private refusal(r: Refusal, of?: Finding): string {
    const { esc, name } = this.host, reason = r.reason[0].toUpperCase() + r.reason.slice(1), key = `why:${r.finding}:${r.reason}`;
    return `<div class="caprefused"><details data-fold="${esc(key)}" ${this.unfolded.has(key) ? "open" : ""}><summary title="${esc(reason)}">${of?.nets.length ? `<b>${esc(name(of.nets[0]))}:</b> ` : ""}${esc(reason)}${/[.!?]$/.test(reason) ? "" : "."}</summary></details>
      ${/say so first$/.test(r.reason) ? `<button class="linkbtn small" data-caps="net" data-v="">Say what it is in Setup</button>` : ""}
      ${r.choice === "between_supplies" ? this.button("between", r.finding, "Add one between the supplies anyway", "linkbtn small") : ""}</div>`;
  }

  /** The offers that the open card is about, those for its hot loop included. */
  private shownOffers(ids: string[]): CapOffer[] {
    const id = this.host.openLoop(), l = this.data?.loop, c = id && l && this.pick(id).part === optKey(l.part) ? this.loopOffer(id) : null;
    return c ? [...this.offers(ids), c] : this.offers(ids);
  }

  /** Where the offered capacitors of these findings would go. */
  marks(ids: string[]): Shape[] {
    return this.shownOffers(ids).flatMap((c): Shape[] => [
      { type: "circle", layer: null, coords: c.at, style: "fix", width: 0.5, text: "" },
      { type: "label", layer: null, coords: c.at, style: "measure", width: 0, text: "capacitor" },
    ]);
  }

  /** Those that are on the board for these findings, by name. */
  placed(ids: string[]): Shape[] {
    return (this.data?.caps ?? []).filter((c) => c.findings.some((i) => ids.includes(i))).flatMap((c): Shape[] => [
      { type: "circle", layer: null, coords: c.at, style: "fix", width: 0.8, text: "" },
      { type: "label", layer: null, coords: c.at, style: "fix", width: 0, text: c.ref },
    ]);
  }

  copper(ids: string[]): Pick<CapOffer, "vias" | "tracks"> {
    const o = this.shownOffers(ids);
    return { vias: o.flatMap((c) => c.vias), tracks: o.flatMap((c) => c.tracks) };
  }

  /** Which capacitor the tool would use, and the way to another one. */
  private part = () => (this.data?.part ? `<span class="small muted">${this.host.esc(this.data.part.value)}, ${this.host.esc(this.data.part.footprint.split(":").pop() ?? "")}</span> <button class="linkbtn small" data-caps="part">Other part</button>` : "");

  /** The job by name: the step it is at, what KiCad does now, how long it takes. */
  private jobBar(): string {
    const j = this.job;
    return j ? `<div class="capjob" role="status"><span class="spinner tiny"></span><div class="capnow">${this.jobNow(j)}</div>${j.can_stop ? `<button class="btn" data-caps="stop">Stop</button>` : ""}</div>` : "";
  }

  /** With every status answer: only the words in the box change, so that Stop keeps the focus. */
  tick() {
    const j = this.job;
    if (!j) return;
    document.querySelectorAll<HTMLElement>(".capjob").forEach((el) => {
      setHtml(el.querySelector(".capnow")!, this.jobNow(j));
      if (!j.can_stop) el.querySelector("[data-caps=stop]")?.remove();
    });
  }

  private jobNow(j: CapsJob): string {
    const { esc } = this.host;
    const steps = (j.steps ?? []).filter((x) => x.state !== "skipped");
    const now = [j.step, ...j.now].filter((x, i, all) => x && x !== j.text && all.indexOf(x) === i), s = Math.round(j.elapsed);
    return `<b>${esc(j.text)}</b>${steps.length ? `<ol class="steps" aria-label="Steps of this job">${steps.map((x) => `<li class="${x.state === "todo" ? "" : x.state}" ${x.state === "now" ? 'aria-current="step"' : ""}>${x.state === "done" ? "Done: " : ""}${esc(x.label)}</li>`).join("")}</ol>` : ""}${j.saved ? `<div class="small">KiCad had unsaved edits and saved them. This goes on with them.</div>` : ""}${now.map((x) => `<div class="small">${esc(x[0].toUpperCase() + x.slice(1))}</div>`).join("")}
      ${j.expected ? `<div class="bar"><i style="width:${Math.min(96, Math.round((j.elapsed / j.expected) * 100))}%"></i></div>` : ""}<div class="small muted">${s} s${!j.expected ? "" : j.elapsed > j.expected ? ", longer than usual" : ` of about ${Math.round(j.expected)} s`}${j.can_stop && j.what === "plan" ? ". Nothing is written." : ""}</div>`;
  }

  /** On its row in the list: something was begun here. */
  tag(of: Finding[]): string {
    const there = this.data?.caps.filter((c) => of.some((f) => c.findings.includes(f.id))) ?? [];
    return there.length ? (there.some((c) => c.status === "waiting") ? `<span class="tag need">waiting for the schematic</span>` : `<span class="tag good">${this.host.esc(listed(there.map((c) => c.ref)))} added</span>`) : "";
  }

  /** On the page of a problem that is no longer found: what was added for it, and what still waits. */
  goneCard(of: Finding[]): string {
    const ids = of.map((f) => f.id), there = this.data?.caps.filter((c) => c.findings.some((i) => ids.includes(i))) ?? [];
    return there.length ? this.steps(of) + this.after(there.map((c) => c.ref)) : "";
  }

  /** Is one of them still to be brought into the schematic, or to be settled? */
  unfinished(of: Finding[]): boolean {
    const ids = of.map((f) => f.id), d = this.data;
    return !!d?.caps.some((c) => c.findings.some((i) => ids.includes(i)) && (c.status === "waiting" || d.notes.some((n) => n.refs.includes(c.ref))));
  }

  /** Is what waits for the schematic on the page already? */
  get onPage(): boolean {
    const open = this.host.open();
    return this.host.changesOpen() || !!this.data?.caps.some((c) => c.findings.some((i) => open.includes(i)));
  }

  /** Four steps of one job. Empty where a capacitor is not what the problem asks for. */
  steps(of: Finding[]): string {
    const d = this.data, there = d?.caps.filter((c) => of.some((f) => c.findings.includes(f.id))) ?? [];
    if (!d || (!there.length && !of.some((f) => this.wanted(f) || f.stitch_cap?.nets.length))) return "";
    const job = this.job && this.tried && of.some((f) => this.isOf(this.tried!, f)) ? this.job.what : "";
    const at = there.length ? (there.some((c) => c.status === "waiting" || c.status === "gone") || this.wrong(there.map((c) => c.ref)) ? 3 : 4)
      : job === "accept" ? 2 : of.some((f) => f.extra?.fix_waits_for) && !of.some((f) => f.stitch_cap && !f.extra?.fix_waits_for) ? 0 : 1;
    return `<ol class="steps" aria-label="Steps">${["Check", "Place", "Board", "Schematic"].map((s, i) => `<li class="${i < at ? "done" : i === at ? "now" : ""}" ${i === at ? 'aria-current="step"' : ""}>${i < at ? "Done: " : ""}${s}</li>`).join("")}</ol>`;
  }

  private wrong = (refs: string[]) => this.data?.notes.some((n) => /^wrong_/.test(n.kind) && n.refs.some((r) => refs.includes(r))) ?? false;

  /** Capacitors that are on the board: how they stand, the way into the schematic, and "Take out". */
  private after(refs: string[]): string {
    const d = this.data!, { esc } = this.host, mine = d.caps.filter((c) => refs.includes(c.ref));
    const waiting = mine.filter((c) => c.status === "waiting").map((c) => c.ref), notes = d.notes.filter((n) => n.refs.some((r) => refs.includes(r)));
    const settled = mine.filter((c) => !waiting.includes(c.ref) && !notes.some((n) => n.refs.includes(c.ref)));
    const by = new Map<string, string[]>();
    for (const c of settled) by.set(c.sheet, [...(by.get(c.sheet) ?? []), c.ref]);
    const done = settled.length && d.done && settled.every((c) => d.done!.refs.includes(c.ref)) ? d.done.text : ""; // which of the two ways it went
    return `${done ? `<div class="card ok"><b>${esc(done)}</b></div>` : [...by].map(([sheet, r]) => `<div class="card ok"><b>${esc(listed(r))} ${r.length > 1 ? "are" : "is"} on the board and on ${esc(onSheet(sheet))}.</b></div>`).join("")}
      ${notes.map((n) => this.note(n)).join("")}${waiting.length ? this.twoWays(waiting) : ""}${this.takeOut(refs)}`;
  }

  private takeOut(refs: string[]): string {
    const b = this.data!.batches.filter((x) => !x.undone && x.refs.some((r) => refs.includes(r)));
    return b.length ? `${this.unsavedLine()}<div class="capacts">${b.map((x) => this.button("out", x.id, `Take ${this.host.esc(listed(x.refs))} out again`, "btn")).join("")}</div>` : "";
  }

  /** The two ways to get symbols into the schematic. They are equals: same place, same size, same help. */
  private twoWays(only?: string[]): string {
    const d = this.data!, { esc } = this.host, raise = this.host.canRaise();
    if (this.now?.settling) return `<div class="card" role="status"><span class="spinner tiny"></span> ${SETTLING}</div>`;
    const paste = d.paste.map((p, i) => ({ ...p, i })).filter((p) => !only || p.refs.some((r) => only.includes(r)));
    const line = this.now?.line ?? "";
    if (!paste.length) return line ? `<div class="card need" role="status">${esc(line)}</div>` : "";
    const refs = paste.flatMap((p) => p.refs), one = refs.length === 1, sheets = paste.map((p) => onSheet(p.sheet)), copied = paste.some((p) => this.copied.has(pasteKey(p)));
    const on = listed(sheets.map((x) => `<b>${esc(x)}</b>`));
    const cls = copied || this.closing ? "btn" : "btn primary", crashed = this.now?.schematic === "unsaved", no = d.routes?.find((x) => x.id === "close" && !x.ready);
    return `<div class="ways"><p><b>${esc(listed(refs))} ${one ? "is" : "are"} on the board.</b> ${one ? "It still needs its symbol" : "They still need their symbols"} on ${on}. Two ways, both end the same:</p>
      ${crashed && line ? `<div class="small capnote">${esc(line)}</div>` : ""}
      <div class="two">
        <div class="card"><b>Paste ${one ? "it" : "them"} yourself</b><span class="muted small">Keeps the schematic open</span>
          <ol><li>Copy. ${raise ? "KiCad's schematic comes to the front." : "Then go to KiCad's schematic."}</li><li>On ${on}: ${SAVE}+V, click to place.${sheets.length > 1 ? " One sheet after the other." : ""}</li><li>${SAVE}+S. This page sees the save.</li></ol>
          <div class="capacts">${paste.map((p) => `<button class="${cls}" data-caps="copy" data-v="${p.i}" title="This replaces the clipboard">${this.copied.has(pasteKey(p)) ? "Copy again" : "Copy"} for ${esc(onSheet(p.sheet))}</button>`).join("")}</div></div>
        <div class="card"><b>Let the advisor write ${one ? "it" : "them"}</b><span class="muted small">Needs the schematic closed</span>
          <ol>${raise ? "<li>KiCad's schematic comes to the front.</li><li>Save and close it.</li>" : "<li>Go to KiCad's schematic.</li><li>Save and close it.</li>"}<li>The advisor adds ${one ? "it" : refs.length === 2 ? "both" : "them"} to ${on}.</li></ol>
          <div class="capacts">${no ? `<span class="nobtn">Not possible now: ${esc(no.why)}</span>` : raise ? `<button class="${cls}" data-caps="close">Go and close the schematic</button>` : `<span class="nobtn">Starts by itself when the schematic is closed</span>`}</div></div>
      </div>
      ${copied && !this.closing ? `<p class="waits" role="status">Copied. Waiting for your save with ${esc(listed(refs))} on ${on}.</p>` : this.closing ? `<p class="waits" role="status">Waiting for you to save and close the schematic.</p>` : ""}
      ${this.raised ? `<p class="waits" role="status">${esc(this.raised)}</p>` : ""}</div>`;
  }

  /** Something to settle in KiCad, with the buttons there are for it. */
  private note(n: CapNote): string {
    const { esc } = this.host, refs = n.refs.join(" ");
    const acts = (n.actions ?? []).filter((a) => ["move", "drop_symbols", "put_back"].includes(a.id));
    if (n.pending)
      return `<div class="card need"><div>${esc(n.text)}</div><p class="waits" role="status">${this.now?.settling ? SETTLING : `Waiting for you to save and close the schematic. ${n.pending === "move" ? `Then ${n.refs.length > 1 ? "they are" : "it is"} moved` : `Then the symbol${n.refs.length > 1 ? "s go" : " goes"} out`} without another click.`}</p>${this.raised ? `<p class="waits">${esc(this.raised)}</p>` : ""}
        ${this.now?.settling ? "" : `<div class="capacts">${this.host.canRaise() ? `<button class="btn" data-caps="close">Go and close the schematic</button>` : ""}${this.button(`note:${n.pending}:cancel`, refs, "Do not do it", "btn quiet")}</div>`}</div>`;
    const buttons = acts.map((a) => (a.ready ? this.button(`note:${a.id}`, refs, esc(a.label), acts.length > 1 ? "btn" : "btn primary") : `<button class="btn" disabled title="${esc(a.why ?? "")}">${esc(a.label)}</button>`));
    if (n.add_again) buttons.push(this.button("again", refs, "Add again", n.kind === "deleted" ? "btn quiet" : "btn"));
    return `<div class="card need"><div>${esc(n.text)}</div>${buttons.length ? `<div class="capacts">${buttons.join("")}</div>` : ""}${acts.filter((a) => !a.ready && a.why).map((a) => `<div class="small capnote">${esc(a.label)}: ${esc(a.why!)}</div>`).join("")}
      ${this.now?.schematic === "open" && acts.some((a) => a.ready && a.id !== "put_back") ? `<div class="small muted">${acts.length > 1 ? "For the symbols: " : ""}${this.host.canRaise() ? "KiCad's schematic comes to the front. Save and close it, and it is done." : "save and close the schematic in KiCad after your click, and it is done."}</div>` : ""}</div>`;
  }

  // ---- for the line at the top and the tab Changes ---------------------------------------------------

  /** What the line at the top says about capacitors. */
  get waits(): Pick<Waits, "job" | "settling" | "closing" | "paste" | "other" | "wrong" | "notes" | "seen"> {
    const d = this.data, j = this.job, line = this.now?.line ?? "", w = d?.notes.find((n) => n.kind === "wrong_sheet"), last = d?.events[d.events.length - 1];
    return {
      job: j ? [j.text, j.step !== j.text ? j.step : ""].filter(Boolean).join(": ") : "",
      settling: !!this.now?.settling,
      closing: this.closing,
      paste: line && d ? d.paste.map((p) => ({ sheet: onSheet(p.sheet), refs: p.refs, copied: this.copied.has(pasteKey(p)) })) : [],
      other: line,
      wrong: w ? { refs: w.refs, sheet: onSheet(w.sheet ?? "/"), moving: !!w.moving } : null,
      notes: (d?.notes.length ?? 0) + (d?.problems.length ?? 0) - (w ? 1 : 0),
      seen: last && TOLD.has(last.kind) && last.kind !== "off_board" ? last.text : "",
    };
  }

  /** Where in ``paste`` the one is that was copied, for "Copy again". */
  get copiedAt(): number {
    return this.data?.paste.findIndex((p) => this.copied.has(pasteKey(p))) ?? -1;
  }

  /** How many things wait for you in Changes. */
  get waiting(): number {
    const d = this.data;
    return d ? d.notes.length + d.problems.length + (this.now?.line && !this.now.settling ? 1 : 0) : 0;
  }

  /** "Waiting for you" in the tab Changes. */
  waitingHtml(): string {
    const { esc } = this.host, d = this.data, out: string[] = [this.jobBar()];
    if (this.failed) out.push(`<div class="card dash">The capacitors could not be read: ${esc(this.failed)}</div>`);
    if (d) {
      if ((this.now?.settling && !d.notes.some((n) => n.pending)) || (!this.now?.settling && this.now?.line)) out.push(this.twoWays());
      out.push(...d.notes.map((n) => this.note(n)));
      out.push(...d.problems.map((t) => `<div class="card need"><div>${esc(t)}</div><div class="capacts">${this.button("sync", "", /is open in KiCad/.test(t) ? "Save it in KiCad and try again" : "Try again", "btn primary")}</div></div>`));
      out.push(this.last(d));
    }
    return out.filter(Boolean).join("");
  }

  /** What was added, each with "Take out", and the places that were found and not used. */
  addedHtml(): string {
    const d = this.data;
    return d ? this.added(d) + this.places(d) : "";
  }

  /** How the last thing you asked for ended, until you close it or ask for another. */
  private last(d: Caps): string {
    const l = d.last, { esc } = this.host;
    if (!l || this.job || this.now?.version !== d.version || sessionStorage.getItem("emc.caps.last") === String(l.at)) return "";
    if (l.ok && (l.what === "sync" || l.what === "restore") && !l.notes.length) return ""; // its events were told
    if (!l.message && !l.refused.length && !l.notes.length) return "";
    if (l.status === "waiting" || l.status === "cancelled") return ""; // the note says it
    const t = this.tried;
    if (!l.ok && t && l.at !== t.was && l.what === t.what && this.shown(t)) return ""; // the card says it
    // it was written while they still waited: say how it stands now, and what is waiting only once
    const theirs = d.caps.filter((c) => l.refs.includes(c.ref)), line = this.now?.line ?? "";
    const message = l.ok && l.what === "accept" && theirs.length && !theirs.some((c) => c.status === "waiting" || c.status === "gone" || c.status === "deleted")
      ? `${theirs.map((c) => c.ref).join(", ")} ${theirs.length > 1 ? "are" : "is"} on the board and in the schematic.`
      : l.ok && l.what === "accept" && d.notes.some((n) => n.refs.some((r) => l.refs.includes(r))) ? `${listed(l.refs)} ${l.refs.length > 1 ? "were" : "was"} added to the board.`
      : line ? l.message.replace(line, "").trim() : l.message;
    const no = l.refused.map((r) => `<li><button class="linkbtn" data-caps="goto" data-v="${esc(r.finding)}">${esc(r.title)}</button>: ${esc(r.reason)}</li>`).join("");
    return `<div class="caplast ${l.ok || l.stopped ? "" : "warn"}" role="status"><button class="btn tiny" data-caps="seen" data-v="${l.at}" aria-label="Dismiss" title="Dismiss">×</button>${esc(message && message[0].toUpperCase() + message.slice(1))}
      ${l.notes.map((n) => `<div class="small capnote">${esc(n[0].toUpperCase() + n.slice(1))}</div>`).join("")}${no ? `<div class="small">${l.ok ? "None was added for:" : "Why not:"}</div><ul class="small assume">${no}</ul>` : ""}</div>`;
  }

  private places(d: Caps): string {
    const p = d.plan, { esc } = this.host;
    if (!p?.current || this.job || !d.part || !p.caps.length) return "";
    const n = p.caps.length, many = this.plain(d).length, title = (id: string) => this.host.findings().find((f) => f.id === id)?.title ?? "";
    return `<details class="small" data-fold="plan" ${this.openPlan ? "open" : ""}><summary>${n === 1 ? "A place for one capacitor" : `Places for ${n} capacitors`} (${esc(d.part.value)})</summary>
      ${p.warnings.map((w) => `<div class="capnote">${esc(w)}</div>`).join("")}
      <ul class="caplist">${p.caps.map((c) => `<li>${this.offer(c)}<button class="linkbtn" data-caps="goto" data-v="${esc(c.findings[0])}">${esc(title(c.findings[0]) || "Show the problem")}</button></li>`).join("")}</ul>
      ${many > 1 ? this.unsavedLine() + this.button("all", "", `Add all ${many}`) : ""}</details>`;
  }

  private added(d: Caps): string {
    const mine = d.batches.filter((b) => !b.undone && b.refs.length), { esc, name } = this.host;
    if (!mine.length) return "";
    const of = (r: string) => d.caps.find((c) => c.ref === r);
    return `${this.unsavedLine()}<ul class="caplist">${mine
      .map((b) => {
        const cs = b.refs.map(of).filter((c) => !!c).map((c) => c!), waiting = cs.some((c) => c.status === "waiting");
        const sheets = [...new Set(cs.map((c) => onSheet(c.sheet)))].join(", ");
        const state = !cs.length ? "The part is off the board and out of the schematic. Take out also removes the vias and traces that came with it." : d.notes.some((n) => n.refs.some((r) => b.refs.includes(r))) ? (cs.some((c) => c.status === "off_board") ? "Deleted on the board; see above." : "On the board; see above for the schematic.") : waiting ? `On the board; not in the schematic yet (${sheets}).` : `On the board and on ${sheets}.`;
        return `<li><div><b>${esc(b.refs.join(", "))}</b> ${esc([...new Set(cs.map((c) => c.value))].join(", "))} <span class="muted">${esc([...new Set(cs.map((c) => c.nets.map(name).join(" to ")))].join("; "))}</span><div class="small muted">${esc(state)} ${new Date(b.at * 1000).toLocaleString([], { dateStyle: "short", timeStyle: "short" })}</div></div>${this.button("out", b.id, "Take out", "btn")}</li>`;
      })
      .join("")}</ul>`;
  }
}
