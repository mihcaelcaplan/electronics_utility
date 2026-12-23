// Stitching capacitors: the offer on a finding's card, and a block above the findings for everything that is
// going on with them: the job, symbols that wait for the schematic, notes, what was added. The work is done by
// emc_advisor/caps_desk.py, whose texts are written for the user and shown as they are.
import { capsApi } from "./api";
import type { Finding, Shape, Status, XY } from "./types";

export interface CapsJob { what: string; auto: boolean; text: string; step: string; since: number; elapsed: number; expected: number | null; now: string[]; can_stop: boolean }
export interface CapsStatus { version: number; job: CapsJob | null; line: string; schematic: string; settling: boolean }
export interface CapOffer {
  id: string; nets: string[]; at: XY; angle: number; side: string; distance_mm: number; findings: string[]; notes: string[];
  vias: { at: XY; size: number; drill: number }[];
  tracks: { start: XY; end: XY; width: number }[];
}
interface Refusal { finding: string; title: string; at?: XY; reason: string; choice?: string }
export interface Caps {
  version: number;
  part: { lib_id: string; value: string; footprint: string } | null;
  plan: { caps: CapOffer[]; refused: Refusal[]; warnings: string[]; asked: string[] | null; current: boolean } | null;
  last: { what: string; ok: boolean; stopped: boolean; at: number; message: string; refused: Refusal[]; notes: string[]; refs: string[] } | null;
  paste: { sheet: string; refs: string[]; text: string }[];
  problems: string[];
  notes: { kind: string; refs: string[]; text: string; add_again: boolean }[];
  events: { n: number; at: number; kind: string; refs: string[]; text: string }[];
  caps: { ref: string; nets: string[]; value: string; at: XY; sheet: string; status: string; findings: string[] }[];
  batches: { id: string; at: number; refs: string[]; undone: number | null }[];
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
  soon: () => void; // look at the server's state now
  changed: () => void; // draw the block, the cards and the board again
}

const SETTLING = "The schematic was closed. The symbols are added in a moment.";
const TOLD = new Set(["pasted", "written", "relinked", "off_board"]); // the other kinds stand in ``notes``
const SAVE = /Mac/.test(navigator.platform) ? "Cmd" : "Ctrl";
const KIND: Record<string, string> = { fast_digital: "fast data", clock: "a clock", rf: "a radio line", ground: "a ground", power: "a supply", switch_node: "a switching node", gate_drive: "a gate drive", slow_digital: "slow logic", analog: "an analog line" };
const pasteKey = (p: { sheet: string; refs: string[] }) => `${p.sheet} ${p.refs.join(" ")}`;
const listed = (x: string[]) => (x.length > 1 ? `${x.slice(0, -1).join(", ")} and ${x[x.length - 1]}` : (x[0] ?? ""));
const sheetName = (s: string) => s.replace(/^\/|\/$/g, "") || "the main sheet";

export class CapsBlock {
  data: Caps | null = null;
  private now: CapsStatus | null = null;
  private key = ""; // what ``data`` was read for
  private reading = false;
  private failed = "";
  private copied = new Set<string>(); // what was copied and still waits, as ``pasteKey``
  private unfolded = new Set<string>(); // refusals
  private asking = false; // a call is on its way
  private openAdded = false;
  private openPlan = false;

  constructor(private host: Host) {
    document.addEventListener("click", (e) => {
      const b = (e.target as Element).closest<HTMLElement>("[data-caps]");
      if (b) this.act(b.dataset.caps!, b.dataset.v ?? "");
    });
    document.addEventListener("toggle", (e) => {
      const d = e.target as HTMLDetailsElement, fold = d.dataset?.fold ?? "";
      if (fold.startsWith("why:")) d.open ? this.unfolded.add(fold) : this.unfolded.delete(fold);
      if (d.dataset.fold === "added") this.openAdded = d.open;
      if (d.dataset.fold === "plan") this.openPlan = d.open;
    }, true);
  }

  forget() {
    this.data = this.now = null;
    this.key = this.failed = "";
    this.copied.clear();
    this.unfolded.clear();
  }

  /** Something of yours is going on or about to: ask the server more often. */
  get lively(): boolean {
    return !!this.now?.settling || !!this.job;
  }

  private get job(): CapsJob | null {
    return this.now?.job && !this.now.job.auto ? this.now.job : null;
  }

  /** With every status answer. ``rev``: the analysis on the page; a plan is good for one of them. */
  follow(s: Status, rev: string) {
    if (!s.caps) return;
    this.now = s.caps;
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
      this.tell(d, session);
    } catch (e) {
      this.key = key; // not again until something changes
      this.data = null;
      this.failed = (e as Error).message;
    }
    this.reading = false;
    this.host.changed();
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

  private act(what: string, v: string) {
    const d = this.data;
    if (what === "part") return this.host.pickPart();
    if (what === "net") return this.host.sayRole(v);
    if (what === "goto") return this.host.goTo(v);
    if (what === "stop") return void this.send(() => capsApi.cancel());
    if (what === "seen") return sessionStorage.setItem("emc.caps.last", v), this.host.changed();
    if (!d) return;
    if (what === "copy") {
      const p = d.paste[Number(v)];
      if (!p) return;
      // in the click itself: later the browser no longer allows it
      navigator.clipboard.writeText(p.text).then(
        () => (this.copied.add(pasteKey(p)), this.host.changed()),
        () => this.host.toast("The browser did not allow copying. Click on the page once and try again.", "error"),
      );
      return;
    }
    if (what === "plan") return void this.send(() => capsApi.plan());
    if (what === "sync") return void this.send(() => capsApi.sync());
    if (what === "again") return void this.send(() => capsApi.restore(v.split(" ")));
    if (what === "add") return void this.send(() => capsApi.accept(v.split(" ")));
    if (what === "between") return void this.send(() => capsApi.accept([v], [v]));
    if (what === "all") return void this.send(() => capsApi.accept([...new Set(d.plan!.caps.flatMap((c) => c.findings))]));
    if (what === "out") {
      const b = d.batches.find((x) => x.id === v), refs = b?.refs.join(", ") ?? "";
      void this.host.ask(`<b>Take ${this.host.esc(refs)} out?</b><p class="muted">Out of the board and the schematic, with the vias and tracks that came along.</p>`, "Take out").then((yes) => { if (yes) void this.send(() => capsApi.undo(v)); });
    }
  }

  private async send(call: () => Promise<unknown>) {
    if (this.asking) return;
    this.asking = true;
    try {
      await call();
    } catch (e) {
      const m = (e as Error).message;
      this.host.toast(m[0].toUpperCase() + m.slice(1), "error");
    }
    this.asking = false;
    this.host.soon();
  }

  // ---- on a finding's card ------------------------------------------------------------------------

  /** Does the tool advise a stitching capacitor here? */
  private wanted(f: Finding): boolean {
    const x = f.extra as { need?: string; reference_change?: { bridged_by?: unknown } } | undefined;
    return (f.check === "return_via" && x?.need === "cap") || (f.check === "return_gap" && !!x?.reference_change && !x.reference_change.bridged_by);
  }

  private offers(ids: string[]): CapOffer[] {
    const p = this.data?.plan;
    return p?.current ? p.caps.filter((c) => c.findings.some((i) => ids.includes(i))) : [];
  }

  private button(what: string, v: string, label: string, cls = "btn sm"): string {
    const off = this.host.off() || (this.job ? `${this.job.text} is still going on` : "");
    return `<button class="${cls}" data-caps="${what}" data-v="${this.host.esc(v)}" ${off ? `disabled title="${this.host.esc(off)}"` : ""}>${label}</button>`;
  }

  private offer(c: CapOffer): string {
    const { esc, name } = this.host;
    return `<div>${esc(c.nets.map(name).join(" to "))}, ${c.distance_mm} mm away, on the ${c.side === "B" ? "back" : "front"}${c.vias.length ? `, with ${c.vias.length} via${c.vias.length > 1 ? "s" : ""}` : ""}</div>${c.notes.map((n) => `<div class="small capnote">${esc(n)}</div>`).join("")}`;
  }

  /** ``of``: the findings the open card is about. */
  card(of: Finding[]): string {
    const d = this.data, { esc, name } = this.host;
    if (!d) return "";
    const there = d.caps.filter((c) => of.some((f) => c.findings.includes(f.id)));
    const done = there.length ? `<div>${esc(there.map((c) => c.ref).join(", "))} ${there.length > 1 ? "were" : "was"} added for this.</div>` : "";
    const open = of.filter((f) => !there.some((c) => c.findings.includes(f.id)));
    const wrap = (body: string, plain = true) => (done || body ? `<div class="fix capoffer ${plain ? "plain" : ""}"><span class="label">Stitching capacitor</span>${done}${body}</div>` : "");
    if (!d.part) return wrap(open.some((f) => this.wanted(f)) ? `<button class="linkbtn" data-caps="part">Pick a stitching capacitor in Fix parts</button>` : "");

    const want = open.filter((f) => f.stitch_cap), held = (f: Finding) => f.extra?.fix_waits_for as { kind: string; nets?: string[]; roles?: Record<string, string> } | undefined;
    const waits = this.waits(want.map(held).filter((w) => !!w));
    const free = want.filter((f) => !held(f)), ids = free.map((f) => f.id), p = d.plan;
    const whose = (id: string) => (of.length > 1 ? free.find((f) => f.id === id) : undefined);
    const no = (list: Refusal[]) => list.map((r) => this.refusal(r, whose(r.finding))).join("");
    if (p?.current && this.job?.what !== "plan" && ids.every((i) => !p.asked || p.asked.includes(i))) {
      const offers = this.offers(ids), served = ids.filter((i) => offers.some((c) => c.findings.includes(i)));
      return wrap(
        offers.map((c) => this.offer(c)).join("") +
          (offers.length ? `<div class="capacts">${this.button("add", served.join(" "), offers.length > 1 ? `Add ${offers.length} capacitors` : "Add capacitor", "btn sm primary")}</div>` : "") +
          no(p.refused.filter((r) => ids.includes(r.finding))) + waits,
        !offers.length,
      );
    }
    // not searched yet: what can be told without looking for a place
    const pairs = [...new Set(free.flatMap((f) => f.stitch_cap!.nets.map((n) => n.map(name).join(" and "))))];
    const look = !pairs.length ? "" : this.job?.what === "plan" ? `<div class="muted">Looking for places…</div>`
      : `<div>${this.button("plan", "", "Look for a place")}</div><div class="small muted">Between ${esc(pairs.join("; "))}. Whether there is room for one shows after the search.</div>`;
    return wrap(look + no(free.flatMap((f) => f.stitch_cap!.refused.map((r) => ({ ...r, finding: f.id, title: f.title })))) + waits);
  }

  /** What you have to say first, with the way straight to it. */
  private waits(held: { kind: string; nets?: string[]; roles?: Record<string, string> }[]): string {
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

  /** Where the offered capacitors of these findings would go. */
  marks(ids: string[]): Shape[] {
    return this.offers(ids).flatMap((c): Shape[] => [
      { type: "circle", layer: null, coords: c.at, style: "fix", width: 0.5, text: "" },
      { type: "label", layer: null, coords: c.at, style: "measure", width: 0, text: "capacitor" },
    ]);
  }

  copper(ids: string[]): Pick<CapOffer, "vias" | "tracks"> {
    const o = this.offers(ids);
    return { vias: o.flatMap((c) => c.vias), tracks: o.flatMap((c) => c.tracks) };
  }

  // ---- the block above the findings ----------------------------------------------------------------

  html(): string {
    const { esc } = this.host, d = this.data, job = this.job, out: string[] = [];
    if (job) {
      const s = Math.round(job.elapsed);
      out.push(`<div class="capjob" role="status"><span class="spinner tiny"></span><div><b>${esc(job.text)}</b> <span class="muted small">${s} s${job.expected ? ` of about ${Math.round(job.expected)} s` : ""}</span>
        <div class="small muted">${esc([job.step, ...job.now].filter((x, i, all) => x && x !== job.text && all.indexOf(x) === i).join(" · "))}</div></div>${job.can_stop ? `<button class="btn sm" data-caps="stop">Stop</button>` : ""}</div>`);
    }
    if (this.failed) out.push(`<div class="small muted">${esc(this.failed)}</div>`);
    if (d) {
      const settling = !!this.now?.settling;
      const refs = d.caps.filter((c) => c.status === "waiting").map((c) => c.ref), given = this.now?.line ?? "";
      // by name where they can be pasted; that they must be saved is said once they were copied
      const line = settling ? SETTLING : given && d.paste.length && refs.length && /close it, or paste/.test(given)
        ? `${listed(refs)} ${refs.length > 1 ? "wait" : "waits"} for the schematic: close it, or paste ${refs.length > 1 ? "them" : "it"}.` : given;
      if (line) out.push(`<div class="capline" role="status">${esc(line)}</div>`);
      if (!settling && this.now?.line)
        out.push(...d.paste.map((p, i) => {
          const sheet = esc(sheetName(p.sheet));
          return `<div class="cappaste"><button class="btn sm" data-caps="copy" data-v="${i}">Copy symbols${d.paste.length > 1 ? ` for ${sheet}` : ""}</button> <span class="muted small">${esc(p.refs.join(", "))}</span>
            <div class="small muted">This replaces the clipboard. Click on ${p.sheet === "/" ? sheet : `the sheet ${sheet}`}, press ${SAVE}+V, click to place.</div>${this.copied.has(pasteKey(p)) ? `<div role="status">Pasted? Save with ${SAVE}+S.</div>` : ""}</div>`;
        }));
      out.push(...d.notes.map((n) => `<div class="capnoteline">${esc(n.text)}${n.add_again ? ` ${this.button("again", n.refs.join(" "), "Add again", n.kind === "deleted" ? "linkbtn small" : "btn sm")}` : ""}</div>`));
      out.push(...d.problems.map((t) => `<div class="capnoteline">${esc(t)} ${this.button("sync", "", /is open in KiCad/.test(t) ? "Save it in KiCad and try again" : "Try again")}</div>`));
      out.push(this.last(d), this.places(d), this.added(d));
    }
    const body = out.filter(Boolean).join("");
    return body ? `<h3>Stitching capacitors</h3>${body}` : "";
  }

  /** How the last thing you asked for ended, until you close it or ask for another. */
  private last(d: Caps): string {
    const l = d.last, { esc } = this.host;
    if (!l || this.job || this.now?.version !== d.version || sessionStorage.getItem("emc.caps.last") === String(l.at)) return "";
    if (l.ok && (l.what === "sync" || l.what === "restore") && !l.notes.length) return ""; // its events were told
    if (!l.message && !l.refused.length && !l.notes.length) return "";
    // it was written while they still waited: say how it stands now, and what is waiting only once
    const theirs = d.caps.filter((c) => l.refs.includes(c.ref)), line = this.now?.line ?? "";
    const message = l.ok && l.what === "accept" && theirs.length && !theirs.some((c) => c.status === "waiting" || c.status === "gone" || c.status === "deleted")
      ? `${theirs.map((c) => c.ref).join(", ")} ${theirs.length > 1 ? "are" : "is"} on the board and in the schematic.`
      : line ? l.message.replace(line, "").trim() : l.message;
    const no = l.refused.map((r) => `<li><button class="linkbtn" data-caps="goto" data-v="${esc(r.finding)}">${esc(r.title)}</button>: ${esc(r.reason)}</li>`).join("");
    return `<div class="caplast ${l.ok || l.stopped ? "" : "warn"}" role="status"><button class="btn tiny" data-caps="seen" data-v="${l.at}" aria-label="Dismiss" title="Dismiss">×</button>${esc(message)}
      ${l.notes.map((n) => `<div class="small capnote">${esc(n[0].toUpperCase() + n.slice(1))}</div>`).join("")}${no ? `<div class="small">${l.ok ? "None was added for:" : "Why not:"}</div><ul class="small assume">${no}</ul>` : ""}</div>`;
  }

  private places(d: Caps): string {
    const p = d.plan, { esc } = this.host;
    if (!p?.current || this.job || !d.part || !p.caps.length) return "";
    const n = p.caps.length, title = (id: string) => this.host.findings().find((f) => f.id === id)?.title ?? "";
    return `<details class="small" data-fold="plan" ${this.openPlan ? "open" : ""}><summary>${n === 1 ? "A place for one capacitor" : `Places for ${n} capacitors`} (${esc(d.part.value)})</summary>
      ${p.warnings.map((w) => `<div class="capnote">${esc(w)}</div>`).join("")}
      <ul class="caplist">${p.caps.map((c) => `<li>${this.offer(c)}<button class="linkbtn" data-caps="goto" data-v="${esc(c.findings[0])}">${esc(title(c.findings[0]) || "Show the finding")}</button></li>`).join("")}</ul>
      ${n > 1 ? this.button("all", "", `Add all ${n}`) : ""}</details>`;
  }

  private added(d: Caps): string {
    const mine = d.batches.filter((b) => !b.undone && b.refs.length), { esc, name } = this.host;
    if (!mine.length) return "";
    const n = d.caps.length, of = (r: string) => d.caps.find((c) => c.ref === r);
    return `<details class="small" data-fold="added" ${this.openAdded ? "open" : ""}><summary>${n} added</summary><ul class="caplist">${mine
      .map((b) => `<li><b>${esc(b.refs.join(", "))}</b> <span class="muted">${esc([...new Set(b.refs.map(of).filter((c) => !!c).map((c) => c!.nets.map(name).join(" to ")))].join("; "))} · ${new Date(b.at * 1000).toLocaleString([], { dateStyle: "short", timeStyle: "short" })}</span> ${this.button("out", b.id, "Take out", "linkbtn")}</li>`)
      .join("")}</ul></details>`;
  }
}
