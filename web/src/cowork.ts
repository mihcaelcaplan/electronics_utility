// Claude shows something on this page. Commands come over /api/view (emc_advisor/view.py) and can only show:
// nothing here accepts, skips, answers, moves, batches or writes. Their text goes in as text, never as HTML.
// The view follows at once unless you are doing something; then only a line with "Show" appears.
import { conn } from "./api";
import { takesText } from "./live";
import type { BoardView } from "./render";
import type { Finding, Shape, XY } from "./types";

const EVERY_MS = 500;
const QUIET_MS = 4000; // so long after your last action the view may follow again
const GUARD_MS = 1200; // after it moved by itself, a key or click meant for what was there before does nothing
const FLIGHT_MS = 450;
const NEAR = 20; // mm outside the board: further away nothing is shown
const MAX_SHAPES = 500;
const FRAME_MS = 300; // a page in view gets a frame within this; a covered one may get none and still not say it is hidden
const KEEP_MS = 600_000; // a command that waited longer for the page to be seen is not carried out any more

interface Drawn { type: "line" | "polygon" | "circle"; layer: string | null; pts: XY[]; width?: number }
interface Command {
  n: number;
  at: number;
  sha1?: string;
  to?: { kind: string; id?: string; at?: XY; box?: number[] };
  label?: string;
  note?: string;
  highlight?: { nets?: string[]; parts?: string[] };
  layers?: { show?: string[]; active?: string };
  card?: boolean;
  preview?: "before" | "after";
  changes?: { at?: number; before: Drawn[]; after: Drawn[]; show?: "before" | "after" };
  back?: boolean;
}

/** What main.ts lends. All of it only changes what is on screen. */
export interface CoworkHost {
  view: BoardView;
  findings: () => Finding[];
  hasLoop: (id: string) => Promise<boolean>;
  copper: () => string[];
  ready: () => boolean; // a board is shown and nothing is loading
  /** Something of yours that is open and must not be pulled away; "" if nothing. */
  open: () => string;
  loopOpen: () => string | null; // the loop on the loop screen; null: the screen is closed
  /** Close what lies over the findings and the board (you pressed Show). */
  clear: () => void;
  select: (id: string | null) => void;
  shape: () => Finding | null; // what the open finding highlights
  preview: (before: boolean) => boolean; // false: the open finding has no drawn fix
  loop: (id: string) => void;
  tab: (id: string) => string; // open a tab of the page; its name, "" if there is none
  hasTab: (id: string) => boolean;
  layersChanged: () => void;
  /** Everything about the page that Back brings back, beside the board view; returns how. */
  remember: () => () => void;
}

class Cannot extends Error {}

// ---- what you are doing ---------------------------------------------------------------------------

let usedAt = -Infinity; // you moved, zoomed, clicked or typed
let doing = "";
let near = performance.now(); // you were at this tab: a pointer move counts here, but keeps no view from following
let down = false;
let guard = -Infinity;

const ours = (e: Event) => e.target instanceof Element && !!e.target.closest("#claudeLine, #followBox");
function used(e: Event, what: string) {
  if (!e.isTrusted) return;
  near = performance.now();
  if (ours(e)) return;
  usedAt = near;
  doing = what;
}
/** Meant for what was there before the view moved by itself: it must not act on what is there now. */
function meantForBefore(e: Event): boolean {
  if (performance.now() > guard || ours(e) || !e.isTrusted) return false;
  e.preventDefault();
  e.stopImmediatePropagation();
  return true;
}
// registered when this file is loaded, so before every shortcut of the page
window.addEventListener("keydown", (e) => {
  if (!e.metaKey && !e.ctrlKey && e.key !== "Tab" && e.key !== "Shift") meantForBefore(e);
  used(e, takesText(e.target as Element) ? "typing" : "using the keyboard");
}, true);
window.addEventListener("pointerdown", (e) => ((down = true), used(e, "clicking")), true);
for (const t of ["pointerup", "pointercancel", "blur"]) window.addEventListener(t, () => (down = false), true);
window.addEventListener("click", (e) => (e.target as Element)?.closest?.(".panel") && meantForBefore(e), true);
window.addEventListener("wheel", (e) => used(e, "moving the view"), { capture: true, passive: true });
window.addEventListener("pointermove", (e) => e.isTrusted && (near = performance.now()) && down && used(e, "moving the view"), true);
window.addEventListener("focus", () => (near = performance.now()));

const text = (x: unknown, max: number) => (typeof x === "string" ? x.replace(/\s+/g, " ").trim().slice(0, max) : "");
const number = (x: unknown): x is number => typeof x === "number" && Number.isFinite(x);

export class Cowork {
  private tab = Math.random().toString(36).slice(2, 12);
  private session = sessionStorage.getItem("emc.view.session") ?? "";
  private after = Number(sessionStorage.getItem("emc.view.after")) || 0;
  private now: { cmd: Command; followed: boolean } | null = null; // what the line is about
  private before: (() => void) | null = null; // your view before the first command
  private layers: { visible: string[]; active: string | null } | null = null; // yours: a command's layers last until the next one
  private movedAt = -Infinity; // the last time the view was moved from here
  private loopByUs: string | null = null;
  private side: "before" | "after" = "after";
  private latest: Command | null = null; // being worked on, or waiting; whatever still runs for an older one says and does nothing more
  private held: Command | null = null; // waits until somebody can see the page
  private unseen = document.hidden;
  private frame = false; // one is asked for
  private onFrame: (() => void)[] = [];
  private asking = false;
  private again = false;
  private timer = 0;
  private told = "";
  follow = localStorage.getItem("emc.follow") !== "0";

  constructor(private host: CoworkHost, private line: HTMLElement, private boxes: HTMLInputElement[]) {
    line.addEventListener("click", (e) => {
      const act = (e.target as Element).closest<HTMLElement>("[data-c]")?.dataset.c;
      if (act === "show") void this.show();
      else if (act === "back") void this.back();
      else if (act === "close") (this.now = null), this.render();
      else if (act === "before" || act === "after") this.turn(act);
    });
    for (const b of boxes) b.addEventListener("change", () => this.setFollow(b.checked));
    window.addEventListener("storage", (e) => e.key === "emc.follow" && this.setFollow(e.newValue !== "0"));
    this.setFollow(this.follow);
    document.addEventListener("visibilitychange", () => {
      void this.visible();
      if (document.hidden) this.pollNow(); // the server should know before timers slow down
    });
    void this.poll();
  }

  /** Another board is shown: nothing here belongs to it. */
  forget() {
    if (this.latest) this.tell(this.latest.n, "no", "a board was opened on the page meanwhile");
    this.latest = this.held = null;
    this.before = this.now = this.loopByUs = null;
    this.render();
  }

  get showing(): boolean {
    return !!this.now;
  }

  private setFollow(on: boolean) {
    this.follow = on;
    localStorage.setItem("emc.follow", on ? "1" : "0");
    for (const b of this.boxes) b.checked = on;
  }

  // ---- the server ---------------------------------------------------------------------------------

  private async ask(path: string, body?: unknown): Promise<any> {
    const r = await fetch(path, {
      ...(body ? { method: "POST", body: JSON.stringify(body) } : {}),
      headers: { "Content-Type": "application/json", "X-Board": encodeURIComponent(conn.board) },
      signal: AbortSignal.timeout(4000),
    });
    if (!r.ok) throw new Error(String(r.status));
    return r.json();
  }

  private pollNow() {
    if (this.asking) this.again = true;
    else void this.poll();
  }

  private async poll() {
    clearTimeout(this.timer);
    this.asking = true;
    let wait = EVERY_MS;
    try {
      if (this.host.ready()) {
        void this.visible();
        const idle = ((performance.now() - near) / 1000).toFixed(1);
        const r = await this.ask(`/api/view?tab=${this.tab}&idle=${idle}&after=${this.after}&follow=${this.follow ? 1 : 0}&hidden=${this.unseen ? 1 : 0}`);
        if (r.session !== this.session) {
          this.session = r.session; // the server was started again and counts from 1
          this.after = 0;
          this.latest = this.held = null;
        }
        const cmd = r.cmd as Command | null;
        if (cmd && Number.isInteger(cmd.n) && cmd.n > this.after) {
          this.after = cmd.n;
          log(cmd.n, cmd.back ? "back" : cmd.to?.kind ?? (cmd.changes ? "changes" : cmd.layers ? "layers" : "highlight"));
          this.start(cmd);
        } else if (this.held && !this.unseen) this.start(this.held, true);
        sessionStorage.setItem("emc.view.session", this.session);
        sessionStorage.setItem("emc.view.after", String(this.held ? this.held.n - 1 : this.after));
      }
    } catch (e) {
      wait = (e as Error).message === "404" ? 10000 : 1000; // a server without this, or none, or a slow one
    }
    this.asking = false;
    if (this.again) wait = 0;
    this.again = false;
    this.timer = window.setTimeout(() => void this.poll(), wait);
  }

  /** Not awaited: the page goes on asking, and a newer command takes over. */
  private start(cmd: Command, seen = false) {
    this.latest = cmd;
    this.held = null;
    this.take(cmd, seen).catch(() => this.finish(cmd, "no", "the page failed to show it"));
  }

  private tell(n: number, result: "shown" | "offered" | "no" | "hidden", why = "", now = "") {
    const key = JSON.stringify([this.session, n, result, why, now]);
    if (result === "hidden" && key === this.told) return;
    this.told = key;
    log(n, result, why);
    void this.ask("/api/view/shown", { tab: this.tab, n, result, why, now }).catch(() => {});
  }

  /** The last word on a command, unless a newer one has taken over. */
  private finish(cmd: Command, result: "shown" | "offered" | "no", why = "", now = "") {
    if (this.latest !== cmd) return;
    this.latest = null;
    this.tell(cmd.n, result, why, now);
  }

  // ---- whether anybody can see the page -------------------------------------------------------------

  /** True once the browser gives a frame, false if none comes soon. The request stays: its frame says that the page is back. */
  private visible(): Promise<boolean> {
    if (!this.frame) {
      this.frame = true;
      requestAnimationFrame(() => {
        this.frame = false;
        this.unseen = document.hidden;
        for (const f of this.onFrame.splice(0)) f();
        if (this.held && !this.unseen) this.pollNow(); // a newer command goes first
      });
    }
    if (document.hidden) {
      this.unseen = true;
      return Promise.resolve(false);
    }
    return new Promise((done) => {
      const none = () => {
        const i = this.onFrame.indexOf(came);
        if (i < 0) return;
        this.onFrame.splice(i, 1);
        this.unseen = true;
        done(false);
      };
      // twice: after a long piece of work here the frame may only just be on its way
      const late = window.setTimeout(() => window.setTimeout(none, 50), FRAME_MS);
      const came = () => (clearTimeout(late), done(!document.hidden));
      this.onFrame.push(came);
    });
  }

  // ---- a command ----------------------------------------------------------------------------------

  /** Why the view must stay as it is; "" if it may follow. */
  private busy(): string {
    const loop = this.host.loopOpen();
    if (loop !== null && !(this.loopByUs === loop && usedAt < this.movedAt)) return "the loop screen is open";
    const open = this.host.open();
    if (open) return open;
    if (takesText(document.activeElement)) return "typing";
    return down || performance.now() - usedAt < QUIET_MS ? doing : "";
  }

  private async take(cmd: Command, seen: boolean) {
    if (cmd.back && !this.before) return this.finish(cmd, "no", "there is no earlier view to go back to");
    seen ||= await this.visible(); // a held one comes with the frame that brought the page back
    if (this.latest !== cmd) return;
    if (Date.now() - cmd.at * 1000 > KEEP_MS) return this.finish(cmd, "no", "nobody saw the page for more than 10 minutes");
    if (!seen) {
      this.held = cmd;
      return this.tell(cmd.n, "hidden", "the page is not in view; it will be shown when it is");
    }
    if (cmd.back) {
      if (!this.before) return this.finish(cmd, "no", "there is no earlier view to go back to");
      if (usedAt > this.movedAt) return this.finish(cmd, "no", "the user has moved the view since; Back is on the page for them");
      await this.back();
      return this.drawn(cmd, "", "the user's earlier view");
    }
    let go: Plan;
    try {
      go = await this.plan(cmd);
    } catch (e) {
      return this.finish(cmd, "no", e instanceof Cannot ? e.message : "the command could not be read");
    }
    if (this.latest !== cmd) return;
    const busy = this.busy();
    if (!this.follow || busy) {
      this.now = { cmd, followed: false };
      this.render();
      return this.finish(cmd, "offered", this.follow ? `the user is busy: ${busy}` : "following is off");
    }
    await this.carryOut(cmd, go, "");
  }

  /** Say "shown" once it is really on screen, however long that takes. */
  private async drawn(cmd: Command, why: string, now: string) {
    if (this.latest !== cmd) return;
    if (document.hidden || !(await this.host.view.painted())) {
      if (this.latest !== cmd) return;
      this.tell(cmd.n, "hidden", "the page went there, but is not in view");
      if (!(await this.host.view.painted(KEEP_MS))) return this.finish(cmd, "no", "nobody saw the page for more than 10 minutes");
    }
    this.finish(cmd, "shown", why, now);
  }

  /** You pressed Show. */
  private async show() {
    const cmd = this.now?.cmd;
    if (!cmd) return;
    this.latest = cmd;
    this.held = null;
    try {
      const go = await this.plan(cmd); // the board may have been saved since
      if (this.latest !== cmd) return;
      this.host.clear();
      await this.carryOut(cmd, go, "the user pressed Show");
    } catch (e) {
      if (this.latest !== cmd) return;
      this.now = null;
      this.render(e instanceof Cannot ? `Cannot be shown: ${e.message}` : "Cannot be shown");
      this.finish(cmd, "no", e instanceof Cannot ? e.message : "the page failed to show it");
    }
  }

  private async carryOut(cmd: Command, go: Plan, why: string) {
    // the first of a run of commands, or you moved on by yourself since the last one: this is the view to come back to
    if (!this.before || usedAt > this.movedAt) this.before = this.snapshot();
    this.now = { cmd, followed: true };
    this.side = cmd.changes?.show === "before" ? "before" : "after";
    let now = "";
    try {
      const done = this.host.view.glide(() => (now = go()), FLIGHT_MS);
      this.movedAt = performance.now();
      if (!why) guard = this.movedAt + GUARD_MS;
      this.render();
      const kept = await done;
      this.movedAt = Math.max(this.movedAt, usedAt > this.movedAt ? 0 : performance.now());
      await this.drawn(cmd, why || (kept ? "" : "the user moved the view right after"), now);
    } catch {
      if (this.latest !== cmd) return;
      void this.back();
      this.finish(cmd, "no", "the page failed to show it");
    }
  }

  private snapshot(): () => void {
    const v = this.host.view;
    const cam = v.camera(), finding = v.shown, rev = v.rev, visible = [...v.visible], active = v.active, rest = this.host.remember();
    this.layers = { visible, active };
    return () => {
      v.visible = new Set(visible);
      v.active = active;
      rest();
      if (finding && rev === v.rev) v.setFinding(finding);
      this.host.layersChanged();
      v.look(cam);
    };
  }

  private async back() {
    const f = this.before;
    this.before = this.now = this.loopByUs = null;
    const done = f && this.host.view.glide(f, FLIGHT_MS);
    this.movedAt = performance.now();
    this.render();
    await done;
  }

  private turn(side: "before" | "after") {
    const cmd = this.now?.cmd;
    if (!cmd) return;
    this.side = side;
    if (cmd.changes) this.host.view.setFinding(this.changed(cmd));
    else if (cmd.preview) this.host.preview(side === "before");
    this.render();
  }

  // ---- working out what to show, against this page's own board ----------------------------------------

  /** Check everything first; the result only draws, and says what is visible. ``Cannot`` if it is not on this board. */
  private async plan(cmd: Command): Promise<Plan> {
    const { view, copper } = this.host, board = view.board;
    if (!board) throw new Cannot("no board is open on the page");
    const layers = copper(), to = cmd.to;
    const shapes: Shape[] = [];
    // a finding and a loop draw their own nets and parts; elsewhere what is not here is left out, the place itself must be here
    const own = to?.kind === "finding" || to?.kind === "loop", known = new Set(board.nets);
    const nets = own ? [] : (cmd.highlight?.nets ?? []).slice(0, 20).filter((n) => n && known.has(n));
    for (const ref of own ? [] : new Set((cmd.highlight?.parts ?? []).slice(0, 50))) if (ref !== to?.id && board.footprints.some((f) => f.ref === ref && f.bbox)) shapes.push(...this.part(ref).shapes);
    const show = cmd.layers?.show, active = cmd.layers?.active;
    for (const l of [...(show ?? []), ...(active ? [active] : [])]) if (!layers.includes(l)) throw new Cannot(`${text(l, 40)} is not a copper layer of this board`);
    if (show && !show.length) throw new Cannot("no layer would be left to see");

    let box: number[] | null = null, card: Finding | null = null, loop = "", tab = "", say = "";
    const spot = (b: number[]) => ((box = b), b);
    if (to) {
      const id = text(to.id, 200);
      if (to.kind === "finding") {
        card = this.host.findings().find((f) => f.id === id) ?? null;
        if (!card) throw new Cannot("that finding is not in the list any more");
        say = `the finding "${text(card.title, 120)}"${cmd.card === false ? "" : ", its card open"}`;
      } else if (to.kind === "loop") {
        if (!(await this.host.hasLoop(id))) throw new Cannot("that loop is not on this board");
        loop = id;
        say = "the loop, on the loop screen";
      } else if (to.kind === "part") {
        const p = this.part(id);
        shapes.push(...p.shapes);
        spot(grow(p.box, 5));
        say = `part ${id}`;
      } else if (to.kind === "net") {
        this.net(id);
        nets.splice(0, nets.length, ...new Set([id, ...nets]));
        const b = view.netBounds([id]);
        if (!b) throw new Cannot(`${id} has no track or pad on this board`);
        spot(grow(b, 4));
        say = `net ${id}`;
      } else if (to.kind === "point") {
        const [x, y] = this.points([to.at])[0];
        shapes.push({ type: "circle", layer: null, coords: [x, y], style: "problem", width: 0.6, text: "" });
        spot(to.box ? this.area(to.box) : [x - 5, y - 5, x + 5, y + 5]);
        say = `the point ${x.toFixed(1)}, ${y.toFixed(1)} mm`;
      } else if (to.kind === "area") {
        const r = this.area(to.box);
        if (!cmd.changes) shapes.push(frame(r));
        spot(r);
        say = `the area ${(r[2] - r[0]).toFixed(1)} by ${(r[3] - r[1]).toFixed(1)} mm`;
      } else if (to.kind === "tab") {
        if (!this.host.hasTab(id)) throw new Cannot(`there is no tab ${text(id, 40)}`);
        tab = id;
      } else if (to.kind === "board") say = "the whole board";
      else throw new Cannot("this page does not know that kind of place");
    }
    if (cmd.preview) {
      if (!card) throw new Cannot("a preview needs its finding");
      if (!card.preview) throw new Cannot("that finding has no drawn fix");
      if (cmd.card === false) throw new Cannot("a preview needs the finding's card");
    }
    if (cmd.changes) {
      this.side = cmd.changes.show === "before" ? "before" : "after";
      const f = this.changed(cmd); // checked here, drawn below
      if (!f.bbox) throw new Cannot("no copper changed in that save");
      if (!to) spot(grow(f.bbox, 3));
      say = [to?.kind === "area" ? "" : say, `what changed since the last save, ${cmd.changes.show === "before" ? "before" : "after"}`].filter(Boolean).join("; ");
    }
    if (!to && !cmd.changes && !cmd.layers && !shapes.length && !nets.length) throw new Cannot("there was nothing to show");
    if (!to && !box && shapes.length) box = grow(boundsOf(shapes), 5);
    if (!to && !box && nets.length) box = view.netBounds(nets);

    return () => {
      if (tab) say = `the tab ${this.host.tab(tab)}`;
      const only = !!tab || !to && !cmd.changes && !shapes.length && !nets.length; // layers alone: what is highlighted stays
      if (loop) {
        this.host.loop(loop);
        this.loopByUs = loop;
      } else if (!only) {
        if (this.host.loopOpen() !== null) this.host.clear(); // opened from here, and left alone by you
        this.loopByUs = null;
        this.host.select(card && cmd.card !== false ? card.id : null);
        const base = cmd.changes ? this.changed(cmd) : card ? (cmd.card === false ? card : this.host.shape()) : null;
        const all = { ...(base ?? {}), nets: [...(base?.nets ?? []), ...nets], shapes: [...(base?.shapes ?? []), ...shapes], bbox: box ?? base?.bbox ?? null } as unknown as Finding;
        view.setFinding(to?.kind === "board" && !all.shapes.length && !all.nets.length ? null : all);
        if (cmd.preview) this.side = this.host.preview(cmd.preview === "before") ? cmd.preview : "after";
        if (to?.kind === "board") view.fit();
        else if (all.bbox) view.zoomTo(all.bbox, to?.box && box ? 0.02 : undefined); // the server's box has room around it already
      }
      if (this.layers) {
        view.visible = new Set(this.layers.visible);
        view.active = this.layers.active;
      }
      if (show) view.visible = new Set(show);
      if (active != null) {
        view.active = active || null;
        if (active) view.visible.add(active);
      }
      this.host.layersChanged();
      view.draw();
      const seen = [...view.visible];
      return [say || (cmd.layers ? "the layers" : "what was highlighted"), seen.length < layers.length ? `visible: ${seen.join(", ") || "no copper layer"}` : "", view.active ? `${view.active} in front` : "", cmd.sha1 && cmd.sha1 !== view.rev ? "the page shows another save than the one this was worked out on" : ""].filter(Boolean).join("; ");
    };
  }

  private net(n: string) {
    if (!n || !this.host.view.board!.nets.includes(n)) throw new Cannot(`there is no net ${text(n, 60) || "without a name"} on this board`);
  }

  /** A box that shows some of the board. */
  private area(x: unknown): number[] {
    if (!Array.isArray(x) || x.length !== 4 || !x.every(number)) throw new Cannot("an area was not four numbers");
    const r = [Math.min(x[0], x[2]), Math.min(x[1], x[3]), Math.max(x[0], x[2]), Math.max(x[1], x[3])], b = this.host.view.board!.bounds;
    if (b && (r[0] > b[2] + NEAR || r[2] < b[0] - NEAR || r[1] > b[3] + NEAR || r[3] < b[1] - NEAR)) throw new Cannot("that place is not on this board");
    return r;
  }

  private part(ref: string): { box: number[]; shapes: Shape[] } {
    const f = this.host.view.board!.footprints.find((x) => x.ref === ref);
    if (!f?.bbox) throw new Cannot(`${text(ref, 40) || "that part"} is not on this board`);
    const b = f.bbox;
    return { box: b, shapes: [frame(b), { type: "label", layer: null, coords: [(b[0] + b[2]) / 2, b[1]], style: "measure", width: 0, text: f.ref }] };
  }

  /** Points on the board, or close to it. */
  private points(ps: unknown[]): XY[] {
    const b = this.host.view.board!.bounds;
    return ps.map((p) => {
      if (!Array.isArray(p) || p.length !== 2 || !p.every(number)) throw new Cannot("a position was not two numbers");
      if (b && (p[0] < b[0] - NEAR || p[0] > b[2] + NEAR || p[1] < b[1] - NEAR || p[1] > b[3] + NEAR)) throw new Cannot("that place is not on this board");
      return [p[0], p[1]];
    });
  }

  /** The copper that was there, or that is there now. Both frame the same spot, so turning between them moves nothing. */
  private changed(cmd: Command): Finding {
    const c = cmd.changes!, layers = this.host.copper();
    const draw = (list: Drawn[], style: Shape["style"]): Shape[] => (Array.isArray(list) ? list : []).slice(0, MAX_SHAPES).map((d) => {
      const pts = this.points(d.pts ?? []);
      const layer = d.layer != null && layers.includes(d.layer) ? d.layer : null;
      const width = number(d.width) ? Math.min(Math.max(d.width, 0), 50) : 0;
      if (d.type === "circle" && pts.length === 1) return { type: "circle", layer, coords: pts[0], style, width: width / 2 || 0.3, text: "" };
      if (d.type === "line" && pts.length > 1) return { type: "line", layer, coords: pts, style, width, text: "" };
      if (d.type === "polygon" && pts.length > 2) return { type: "polygon", layer, coords: [pts], style, width, text: "" };
      throw new Cannot("a changed item could not be drawn");
    });
    const was = draw(c.before, "context"), is = draw(c.after, "fix"), both = [...was, ...is];
    return { nets: [], shapes: this.side === "before" ? was : is, bbox: both.length ? boundsOf(both) : null } as unknown as Finding;
  }

  // ---- the line -------------------------------------------------------------------------------------

  private render(problem = "") {
    const el = this.line, x = this.now;
    el.hidden = !x && !problem;
    const part = (c: string) => el.querySelector<HTMLElement>(`[data-c="${c}"]`)!;
    const [who, rest] = [el.querySelector("b")!, el.querySelector(".say > span")!];
    if (x || problem) {
      const label = text(x?.cmd.label, 160), note = text(x?.cmd.note, 200);
      who.textContent = "Claude";
      rest.textContent = `: ${problem || note || label || "look here"}${note && label && !problem ? ` (${label})` : ""}`;
    }
    const sides = !!x?.followed && !!(x.cmd.changes || x.cmd.preview);
    part("show").hidden = !x || x.followed;
    part("back").hidden = !this.before || !x?.followed;
    for (const s of ["before", "after"] as const) {
      part(s).hidden = !sides;
      part(s).setAttribute("aria-pressed", String(this.side === s));
    }
    this.host.layersChanged();
  }
}

type Plan = () => string;

const log = (n: number, ...what: string[]) => console.debug("[view]", new Date().toISOString().slice(11, 23), n, ...what);

const grow = (b: number[], by: number) => [b[0] - by, b[1] - by, b[2] + by, b[3] + by];
const frame = ([x0, y0, x1, y1]: number[]): Shape => ({ type: "line", layer: null, coords: [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]], style: "measure", width: 0.15, text: "" });

function boundsOf(shapes: Shape[]): number[] {
  const pts: XY[] = shapes.flatMap((s) => (s.type === "circle" || s.type === "label" ? [s.coords] : s.type === "polygon" ? s.coords.flat() : s.coords));
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
}
