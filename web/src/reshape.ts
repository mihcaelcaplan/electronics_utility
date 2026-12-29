// The tab Shapes: make the outline of a zone prettier. Cosmetic only: it says nothing about interference, and neither does the page.
// The server fits the curves; this side shows the old outline and the proposed one, and never draws a point where the server did not put it.
import { known, request } from "./api";
import { inUse, setHtml, shortcutsOff } from "./live";
import type { BoardView, Label, Overlay } from "./render";
import type { Analysis, XY } from "./types";

/** Straight, or with ``mid`` the arc from start through mid to end. In mm, y grows down. */
export interface Piece { start: XY; end: XY; mid?: XY | null }
export interface Zone { uuid: string; net: string; layers: string[]; outlines: Piece[][]; why_not?: string }
export interface Curve { name: string; about: string }
export interface Handle { id: string; at: XY; kind: string }
export interface Axis { point: XY; direction: XY; what: string }
export interface Zones { zones: Zone[]; curves: Curve[]; sha1?: string }
type Side = "larger" | "left" | "right";
export interface Options { curve: string; tolerance_mm: number; min_radius_mm: number; follow: boolean; mirror: number | null; mirror_keep: Side }
export interface Body { zone: string; index: number; layer: string; options: Options; nudges: Record<string, XY>; sha1?: string }
export interface Answer { outline: Piece[]; handles: Handle[]; notes: string[]; moved_mm: number; guides: { piece: Piece; gap: number; what: string }[]; axes: Axis[]; problems: string[] }
/** The check runs on the exact text before it is written. No ``check``: it is not known what KiCad finds. */
export interface Applied extends Partial<Answer> {
  written: boolean;
  why?: string; // when not written
  check?: { errors: string[]; warnings: string[]; filled: "kicad" | "cut" } | null;
  batch_id?: string | null;
}

// ---- pure: web/tests runs these as they are ------------------------------------------------

export interface Circle { c: XY; r: number; from: number; to: number; anticlockwise: boolean }

/** The circle through the three points, as a canvas draws it from start through mid to end; null if they lie on a line. */
export function circleOf({ start: a, mid: m, end: b }: Piece): Circle | null {
  if (!m) return null;
  const ux = m[0] - a[0], uy = m[1] - a[1], vx = b[0] - a[0], vy = b[1] - a[1];
  const cross = ux * vy - uy * vx, uu = ux * ux + uy * uy, vv = vx * vx + vy * vy;
  if (Math.abs(cross) <= 1e-9 * Math.max(uu, vv)) return null;
  const x = (vy * uu - uy * vv) / (2 * cross), y = (ux * vv - vx * uu) / (2 * cross), c: XY = [a[0] + x, a[1] + y];
  const angle = (p: XY) => Math.atan2(p[1] - c[1], p[0] - c[0]);
  return { c, r: Math.hypot(x, y), from: angle(a), to: angle(b), anticlockwise: cross < 0 };
}

type Pen = Pick<CanvasRenderingContext2D, "moveTo" | "lineTo" | "arc" | "closePath">;

export function trace(pen: Pen, pieces: Piece[], close = true) {
  pieces.forEach((p, i) => {
    if (!i) pen.moveTo(p.start[0], p.start[1]);
    const o = circleOf(p);
    if (o) pen.arc(o.c[0], o.c[1], o.r, o.from, o.to, o.anticlockwise);
    else pen.lineTo(p.end[0], p.end[1]);
  });
  if (close && pieces.length) pen.closePath();
}

/** Points along the outline, arcs in short chords: to measure and to point at, not to draw. */
export function along(pieces: Piece[]): XY[] {
  return pieces.flatMap((p) => {
    const o = circleOf(p);
    if (!o) return [p.start];
    const full = 2 * Math.PI, turn = o.anticlockwise ? -((((o.from - o.to) % full) + full) % full) : (((o.to - o.from) % full) + full) % full;
    const n = Math.max(2, Math.ceil(Math.abs(turn) / 0.1));
    return Array.from({ length: n }, (_, i): XY => [o.c[0] + o.r * Math.cos(o.from + (turn * i) / n), o.c[1] + o.r * Math.sin(o.from + (turn * i) / n)]);
  });
}

export function boxOf(pts: XY[]): [number, number, number, number] {
  return pts.reduce((b, [x, y]) => [Math.min(b[0], x), Math.min(b[1], y), Math.max(b[2], x), Math.max(b[3], y)], [Infinity, Infinity, -Infinity, -Infinity] as [number, number, number, number]);
}

/** Twice the signed area is enough to tell the small zone from the large one it lies in. */
const area2 = (pts: XY[]) => Math.abs(pts.reduce((s, p, i) => { const q = pts[(i + 1) % pts.length]; return s + p[0] * q[1] - q[0] * p[1]; }, 0));

function inside(pts: XY[], [x, y]: XY): boolean {
  let on = false;
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++)
    if (pts[i][1] > y !== pts[j][1] > y && x < ((pts[j][0] - pts[i][0]) * (y - pts[i][1])) / (pts[j][1] - pts[i][1]) + pts[i][0]) on = !on;
  return on;
}

export interface Spot { zone: string; index: number }
const samePick = (a: Spot | null, b: Spot | null) => a?.zone === b?.zone && a?.index === b?.index;

/** Only the first outline of a zone can be reshaped yet. The one round this spot on the layers shown, the smallest first; the next larger one if that is the one picked already. */
export function outlineAt(zones: Zone[], at: XY, layers: Iterable<string>, now: Spot | null): Spot | null {
  const shown = new Set(layers);
  const hits = zones.filter((z) => z.layers.some((l) => shown.has(l)))
    .flatMap((z) => z.outlines.slice(0, 1).map((o, index) => ({ zone: z.uuid, index, pts: along(o) })))
    .filter((o) => inside(o.pts, at)).sort((a, b) => area2(a.pts) - area2(b.pts));
  const i = hits.findIndex((h) => samePick(h, now)), h = hits[(i + 1) % hits.length];
  return h ? { zone: h.zone, index: h.index } : null;
}

/** Asks after a pause, and hands on only the answer to the last question; ``ask`` gets a way to see that it is no longer wanted. */
export class Latest<Q, A> {
  private seq = 0;
  private timer: ReturnType<typeof setTimeout> | undefined;
  waiting = false;

  constructor(private run: (q: Q) => Promise<A>, private got: (a: A, q: Q) => void, private failed: (e: Error) => void) {}

  ask(q: Q, pause: number) {
    this.stop();
    const seq = this.seq;
    this.waiting = true;
    this.timer = setTimeout(async () => {
      let end: () => void;
      try {
        const a = await this.run(q);
        end = () => this.got(a, q);
      } catch (e) {
        end = () => this.failed(e as Error);
      }
      if (seq !== this.seq) return;
      this.waiting = false;
      end();
    }, pause);
  }

  /** What was asked is no longer wanted: its answer is dropped. */
  stop() {
    this.seq++;
    clearTimeout(this.timer);
    this.waiting = false;
  }
}

const near = (a: XY | undefined, b: XY | undefined) => !!a && !!b && Math.hypot(a[0] - b[0], a[1] - b[1]) < 1e-3;

/** Without a neighbour to follow, or mirrored, the same names may mean other points: a nudge stays only with a point that is still where it was. */
export function carry(nudges: Record<string, XY>, was: Handle[], now: Handle[]): Record<string, XY> {
  const at = (hs: Handle[], id: string) => hs.find((h) => h.id === id)?.at;
  return Object.fromEntries(Object.entries(nudges).filter(([id]) => near(at(was, id), at(now, id))));
}

/** The two halves as the user sees them. ``left`` is the left hand of someone who walks along the axis on the screen. */
export function halves({ direction: [dx, dy] }: Axis): { left: string; right: string } {
  const l = Math.hypot(dx, dy) || 1, side = (x: number, y: number) => `${[y < -0.1 ? "upper" : y > 0.1 ? "lower" : "", x < -0.1 ? "left" : x > 0.1 ? "right" : ""].filter(Boolean).join(" ")} half`;
  return { left: side(dy / l, -dx / l), right: side(-dy / l, dx / l) };
}

/** Are both sides of the axis alike? Measured on the outline itself, so a mirroring that was refused is seen whatever the notes say. */
export function symmetric(o: Piece[], a: Axis, tol = 0.02): boolean {
  const l = Math.hypot(...a.direction) || 1, [ux, uy] = [a.direction[0] / l, a.direction[1] / l], pts = along(o);
  const off = ([x, y]: XY) => pts.reduce((d, p, i) => {
    const q = pts[(i + 1) % pts.length], dx = q[0] - p[0], dy = q[1] - p[1], t = Math.max(0, Math.min(1, ((x - p[0]) * dx + (y - p[1]) * dy) / (dx * dx + dy * dy || 1)));
    return Math.min(d, Math.hypot(x - p[0] - t * dx, y - p[1] - t * dy));
  }, Infinity);
  return pts.every(([x, y]) => {
    const rx = x - a.point[0], ry = y - a.point[1], k = 2 * (rx * ux + ry * uy);
    return off([a.point[0] + k * ux - rx, a.point[1] + k * uy - ry]) <= tol;
  });
}

/** What the server said about mirroring; the rest of the notes is about other things. */
export const aboutMirror = (notes: string[]) => notes.filter((n) => /mirror|\baxis\b|\bside to keep\b/i.test(n));

/** What is wrong with a number typed here; "" if it can be asked about. */
export function wrongNumber(o: Pick<Options, "tolerance_mm" | "min_radius_mm">): string {
  if (!(Number.isFinite(o.tolerance_mm) && o.tolerance_mm > 0)) return "The tolerance must be more than 0 mm.";
  if (!(Number.isFinite(o.min_radius_mm) && o.min_radius_mm >= 0)) return "The smallest radius must be 0 mm or more.";
  return "";
}

const key = (o: Piece[]) => JSON.stringify(o.map((p) => [p.start, p.mid ?? null, p.end].map((q) => q && q.map((v) => Math.round(v * 1e5)))));
export const sameOutline = (a: Piece[], b: Piece[]) => key(a) === key(b);

/** Why nothing can be written now; "" if what is on the screen can be, exactly as it is shown. */
export function whyNot(s: { answer: Pick<Answer, "outline" | "problems"> | null; now: Piece[]; waiting: boolean; wrong: string; writing: boolean; blocked: string }): string {
  if (s.writing) return "Wait for the write that is under way.";
  if (s.wrong) return s.wrong;
  if (s.waiting) return "The new outline is still being worked out.";
  if (!s.answer) return "There is no new outline to write.";
  if (s.answer.problems.length) return "Something stands against this outline.";
  if (sameOutline(s.answer.outline, s.now)) return "The outline would stay as it is.";
  return s.blocked;
}

/** What became of a write. Only a check that ran and found nothing is green; a refusal is no failure. */
export function outcome(r: Applied): { kind: "ok" | "need" | "bad" | "dash"; text: string; more: string[] } {
  const c = r.check, found = [...(c?.errors ?? []), ...(c?.warnings ?? [])];
  if (!r.written) return { kind: "need", text: "Nothing was written.", more: [...(r.why ? [r.why] : []), ...(r.problems ?? []), ...found].filter((x, i, all) => all.indexOf(x) === i) };
  const fill = !c ? [] : [c.filled === "kicad" ? "KiCad filled the copper again." : "The old copper was only cut to the new outline: refill the zones in KiCad (B)."];
  if (!c) return { kind: "dash", text: "The new outline is in the board file, but the check did not report.", more: ["Run the design rule check in KiCad."] };
  if (c.errors.length) return { kind: "bad", text: "The new outline is in the board file, and KiCad's check found errors.", more: [...found, ...fill] };
  if (c.warnings.length) return { kind: "need", text: "The new outline is in the board file. KiCad's check has new warnings.", more: [...found, ...fill] };
  return { kind: "ok", text: "The new outline is in the board file. KiCad's check found nothing new.", more: fill };
}

// ---- the tab --------------------------------------------------------------------------------

export interface ShapesHost {
  view: BoardView;
  analysis: () => Analysis | null;
  esc: (s: string) => string;
  /** Run a write as the tab Changes does: one at a time, and its result is told there too, unless it is "". */
  write: (what: string, run: () => Promise<string>) => Promise<void>;
  writing: () => boolean;
  blocked: () => string; // why the board file cannot be written at all; "" if it can
  reread: () => Promise<void>; // the board file, after a write
  rollBack: (id: string) => void;
  onChange: () => void;
}

const OLD = "#ff6b6b", NEW = "#46e08a", GUIDE = "#7aa7ff", AXIS = "#c3a6ff", BG = "#0b0e12"; // old and new as where a plane edge is moved
const FAR = 1; // mm; an edge that moves further may leave a pad of its own zone
const STEP = 0.05, LARGE = 0.5, HIT_PX = 9;
const mm = (n: number) => `${n.toFixed(n < 0.1 && n > 0 ? 3 : 2)} mm`;
const post = <T>(path: string, body: Body) => request<T>(path, { method: "POST", body: JSON.stringify(body) });
const optionsKey = (b: Body) => JSON.stringify({ ...b, nudges: 0 });

export class Shapes implements Overlay {
  there = false; // can this server do it?
  active = false;
  private list: Zones | null = null;
  private have = ""; // the board and version the list is of
  private error = "";
  private pick: Spot | null = null;
  private layer = "";
  private options: Options = { curve: "", tolerance_mm: 0.1, min_radius_mm: 0.5, follow: true, mirror: null, mirror_keep: "larger" };
  private nudges: Record<string, XY> = {};
  private base: { key: string; handles: Handle[]; answer: Answer } | null = null; // without any nudge: where the points were
  private shown: { body: Body; answer: Answer } | null = null;
  private lost = 0; // nudges that had no place without a neighbour, or mirrored
  private handle: string | null = null;
  private pull: { id: string; from: XY; at: XY } | null = null;
  private lit: Spot | null = null; // under the pointer
  private result: (ReturnType<typeof outcome> & { id?: string }) | null = null;
  private sent = false;

  private asker = new Latest<Body, { answer: Answer; body: Body; base: NonNullable<Shapes["base"]>; lost: number }>(
    async (q) => {
      // the points without a nudge first: they tell which nudges still mean the same point
      const k = optionsKey(q), was = this.base;
      const plain = was?.key === k ? was.answer : await post<Answer>("/api/reshape/preview", { ...q, nudges: {} });
      const nudges = was && was.key !== k ? carry(q.nudges, was.handles, plain.handles) : q.nudges, body = { ...q, nudges };
      const answer = Object.keys(nudges).length ? await post<Answer>("/api/reshape/preview", body) : plain;
      return { answer, body, base: { key: k, handles: plain.handles, answer: plain }, lost: Object.keys(q.nudges).length - Object.keys(nudges).length };
    },
    ({ answer, body, base, lost }) => {
      this.shown = { answer, body };
      this.base = base;
      if (lost) this.lost = lost;
      this.error = "";
      // a nudge that was refused altogether is not asked for again
      this.nudges = Object.fromEntries(Object.entries(body.nudges).filter(([id]) => { const h = answer.handles.find((x) => x.id === id); return h && !near(h.at, this.home(id)); }));
      if (this.handle && !answer.handles.some((h) => h.id === this.handle)) this.handle = null;
      this.render();
    },
    (e) => {
      this.shown = null;
      this.error = e.message;
      this.render();
    },
  );

  constructor(private host: ShapesHost, private el: HTMLElement) {
    el.innerHTML = `<h2>Shapes</h2><p class="muted small">Gives the outline of a zone smoother curves. This is for looks only: it is no check, and it says nothing about interference.</p><div data-s="pick"></div><div data-s="options"></div><div data-s="mirror"></div><div data-s="points"></div><div data-s="result"></div>`;
    el.addEventListener("click", (e) => this.clicked(e.target as HTMLElement));
    el.addEventListener("input", (e) => this.changed(e.target as HTMLInputElement));
    window.addEventListener("keydown", (e) => this.key(e), true);
    void known("/api/reshape/zones").then((yes) => ((this.there = yes), yes && host.onChange()));
  }

  open() {
    this.active = true;
    this.host.view.overlay = this;
    void this.sync();
  }

  close() {
    this.active = false;
    this.asker.stop();
    this.pull = this.lit = null;
    if (this.host.view.overlay === this) this.host.view.overlay = null;
    this.host.view.canvas.style.cursor = "";
    this.host.view.draw();
  }

  /** Read the zones again if the board was opened or saved since. A nudge belongs to the outline it was made on. */
  async sync(): Promise<void> {
    if (!this.active) return;
    const a = this.host.analysis(), want = a ? `${a.board.path}|${a.board.fingerprint.sha1}` : "";
    if (!a || want === this.have) {
      if (this.list && this.pick && !this.shown && !this.asker.waiting && !this.error) this.ask(0); // left while it was being worked out
      return this.render();
    }
    const other = this.have.split("|")[0] !== a.board.path;
    this.have = want;
    this.asker.stop();
    this.list = this.shown = this.base = this.pull = this.lit = null;
    this.error = "";
    if (other) (this.pick = this.result = null), (this.layer = ""), (this.options = { ...this.options, mirror: null, mirror_keep: "larger" });
    this.forgetPoints();
    this.render();
    try {
      const list = await request<Zones>("/api/reshape/zones");
      if (want !== this.have) return;
      this.list = list;
      if (!list.curves.some((c) => c.name === this.options.curve)) this.options.curve = list.curves[0]?.name ?? "";
      if (this.pick && !this.outline) this.pick = null;
      if (this.pick) this.ask(0);
    } catch (e) {
      if (want !== this.have) return;
      this.error = (e as Error).message;
    }
    this.render();
  }

  private forgetPoints() {
    this.nudges = {};
    this.handle = null;
    this.lost = 0;
  }

  private get zone(): Zone | undefined {
    return this.list?.zones.find((z) => z.uuid === this.pick?.zone);
  }

  private get outline(): Piece[] | undefined {
    return this.zone?.outlines[this.pick!.index];
  }

  private home(id: string): XY | undefined {
    return this.base?.handles.find((h) => h.id === id)?.at;
  }

  /** Where the point is, or is asked to be. */
  private place(h: Handle): XY {
    return this.pull?.id === h.id ? this.pull.at : (this.asker.waiting && this.nudges[h.id]) || h.at;
  }

  private choose(p: Spot | null, zoom: boolean) {
    if (samePick(p, this.pick)) return;
    this.pick = p;
    this.asker.stop();
    this.shown = this.base = this.result = null;
    this.error = "";
    this.options = { ...this.options, mirror: null, mirror_keep: "larger" };
    this.forgetPoints();
    const z = this.zone, v = this.host.view;
    if (z) {
      if (zoom) v.zoomTo(boxOf(along(this.outline!)));
      if (z.why_not) return this.render();
      this.layer = v.active && z.layers.includes(v.active) ? v.active : z.layers[0];
      this.ask(0);
    }
    this.render();
  }

  private ask(pause: number) {
    if (!this.pick || this.zone?.why_not || wrongNumber(this.options)) return this.asker.stop();
    this.asker.ask({ zone: this.pick.zone, index: this.pick.index, layer: this.layer, options: { ...this.options }, nudges: { ...this.nudges }, ...(this.list?.sha1 ? { sha1: this.list.sha1 } : {}) }, pause);
  }

  private nudge(id: string, to: XY | null, pause: number) {
    if (this.sent) return;
    if (to) this.nudges = { ...this.nudges, [id]: [Math.round(to[0] * 1e4) / 1e4, Math.round(to[1] * 1e4) / 1e4] };
    else delete this.nudges[id];
    this.result = null;
    this.lost = 0;
    this.ask(pause);
    this.render();
  }

  // ---- the page -------------------------------------------------------------------------------

  private changed(t: HTMLInputElement) {
    const o = this.options, what = t.dataset.o;
    if (!what || this.sent) return;
    if (what === "zone") {
      const [index, zone] = [Number(t.value.slice(0, t.value.indexOf(":"))), t.value.slice(t.value.indexOf(":") + 1)];
      return this.choose(zone ? { zone, index } : null, true);
    }
    if (what === "layer") this.layer = t.value;
    else if (what === "curve") o.curve = t.value;
    else if (what === "tolerance") o.tolerance_mm = t.value.trim() ? Number(t.value) : NaN;
    else if (what === "radius") o.min_radius_mm = t.value.trim() ? Number(t.value) : NaN;
    else if (what === "follow") o.follow = t.checked;
    else if (what === "mirror") o.mirror = t.value === "" ? null : Number(t.value);
    else if (what === "keep") o.mirror_keep = t.value as Side;
    if (["curve", "tolerance", "radius"].includes(what)) {
      const n = Object.keys(this.nudges).length;
      this.forgetPoints(); // they are the points of the fit before
      this.lost = n;
    }
    this.result = null;
    this.ask(t.type === "number" ? 350 : 120);
    this.render();
  }

  private clicked(t: HTMLElement) {
    const b = t.closest<HTMLElement>("[data-s-do]"), what = b?.dataset.sDo, hs = this.shown?.answer.handles ?? [];
    if (!what) return;
    const i = hs.findIndex((h) => h.id === this.handle);
    if (what === "next" || what === "prev") return hs.length ? this.take(hs[what === "next" ? (i + 1) % hs.length : (i < 0 ? 0 : i + hs.length - 1) % hs.length].id, true) : undefined;
    if (what === "reset" && this.handle) return this.nudge(this.handle, null, 0);
    if (what === "resetAll") return (this.nudges = {}), (this.result = null), (this.lost = 0), this.ask(0), this.render();
    if (what === "again") return (this.error = ""), this.list ? this.ask(0) : (this.have = ""), void this.sync();
    if (what === "undo") return this.host.rollBack(b!.dataset.v!);
    if (what === "apply") void this.apply();
  }

  /** ``go``: chosen from the panel, so bring it into the picture. */
  private take(id: string | null, go = false) {
    this.handle = id;
    const h = this.shown?.answer.handles.find((x) => x.id === id), v = this.host.view;
    if (go && h) {
      const [x, y] = [h.at[0] * v.scale + v.ox, h.at[1] * v.scale + v.oy], w = v.canvas.clientWidth, t = v.canvas.clientHeight;
      if (x < 20 || y < 20 || x > w - 20 || y > t - 20) (v.ox += w / 2 - x), (v.oy += t / 2 - y), (v.fitted = false);
    }
    this.render();
  }

  private key(e: KeyboardEvent) {
    if (!this.active || !this.handle || this.host.view.tool !== "view" || e.metaKey || e.ctrlKey || e.altKey || shortcutsOff(e)) return;
    const d = ({ ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] } as Record<string, XY>)[e.key];
    if (!d && e.key !== "Escape") return;
    e.preventDefault();
    e.stopPropagation();
    if (!d) return (this.pull = null), this.take(null);
    const h = this.shown?.answer.handles.find((x) => x.id === this.handle), s = e.shiftKey ? LARGE : STEP;
    if (!h || this.pull) return;
    const at = this.place(h);
    this.nudge(h.id, [at[0] + d[0] * s, at[1] + d[1] * s], 200);
  }

  private why(): string {
    return whyNot({ answer: this.shown?.answer ?? null, now: this.outline ?? [], waiting: this.asker.waiting, wrong: wrongNumber(this.options), writing: this.sent || this.host.writing(), blocked: this.host.blocked() });
  }

  private async apply() {
    const s = this.shown;
    if (!s || this.why()) return;
    this.sent = true;
    this.result = null;
    this.render();
    // exactly what was asked for the outline on the screen
    await this.host.write("Writing the new outline", async () => {
      let r: Applied;
      try {
        r = await post<Applied>("/api/reshape/apply", s.body);
      } catch (e) {
        this.result = { kind: "bad", text: (e as Error).message, more: [] };
        throw e;
      }
      this.result = { ...outcome(r), id: (r.written && r.batch_id) || undefined };
      if (!r.written) return "";
      try {
        await this.host.reread();
      } catch (e) {
        this.result.more.push(`The page could not read the board again: ${(e as Error).message}`);
      }
      const text = [this.result.text, ...this.result.more].join(" ");
      if (this.result.kind === "bad") throw new Error(text);
      return text;
    });
    this.sent = false;
    void this.sync();
  }

  private part(name: string, html: string, render = () => this.render()) {
    const el = this.el.querySelector<HTMLElement>(`[data-s="${name}"]`)!;
    // not under a number that is being typed; a list that was just used may be drawn again
    if (!inUse(el, render, (document.activeElement as HTMLInputElement | null)?.type !== "number")) setHtml(el, html);
  }

  render() {
    if (!this.active) return;
    const { esc } = this.host, z = this.zone, o = this.options, a = this.shown?.answer, L = this.list;
    const off = this.sent ? "disabled" : "", why = this.pick ? this.why() : "", wrong = wrongNumber(o);
    const size = (p: Piece[]) => { const b = boxOf(along(p)); return `${(b[2] - b[0]).toFixed(1)} × ${(b[3] - b[1]).toFixed(1)} mm`; };
    const name = (n: string) => n || "no net";
    const opt = (value: string, text: string, on: boolean, no = false) => `<option value="${esc(value)}" ${on ? "selected" : ""} ${no ? "disabled" : ""}>${esc(text)}</option>`;
    const again = `<button class="btn sm" data-s-do="again">Try again</button>`;

    this.part("pick", !L ? (this.error ? `<div class="card bad" role="alert">${esc(this.error)} ${again}</div>` : `<p class="muted">Reading the zones…</p>`)
      : !L.zones.length ? `<p>This board has no zones.</p>`
        : `<div class="shfield"><label for="shZone">Zone</label><select id="shZone" data-o="zone" ${off}>${opt("", "Pick one here, or click it on the board", !this.pick)}${L.zones.flatMap((x) => x.outlines.slice(0, 1).map((p, i) =>
          opt(`${i}:${x.uuid}`, `${name(x.net)} · ${x.layers.join(", ")} · ${size(p)}${x.outlines.length > 1 ? ` · outline ${i + 1} of ${x.outlines.length}` : ""}${x.why_not ? " · cannot be changed" : ""}`, this.pick?.zone === x.uuid && this.pick.index === i, !!x.why_not))).join("")}</select></div>
          ${z ? "" : `<p class="muted small">Where zones lie in each other, click again for the next larger one.</p>`}
          ${z && z.why_not ? `<div class="card need" role="status"><b>This zone cannot be changed here.</b> ${esc(z.why_not)}</div>` : ""}
          ${z && !z.why_not && z.layers.length > 1 ? `<p class="small">This zone has one outline for ${esc(z.layers.join(", "))}: a change shows on all of them.</p>` : ""}
          ${!z && L.zones.some((x) => x.why_not) ? `<details class="small"><summary>Zones that cannot be changed here (${L.zones.filter((x) => x.why_not).length})</summary><ul>${L.zones.filter((x) => x.why_not).map((x) => `<li>${esc(`${name(x.net)} on ${x.layers.join(", ")}: ${x.why_not}`)}</li>`).join("")}</ul></details>` : ""}`);

    if (!z || !L || z.why_not) {
      for (const p of ["options", "mirror", "points"]) this.part(p, "");
      this.part("result", this.card());
      return this.host.view.draw();
    }
    // while the next answer is on its way there is none to read the axes from
    const axes = a?.axes ?? this.base?.answer.axes ?? [], axis = o.mirror == null ? undefined : axes[o.mirror];
    const about = L.curves.find((c) => c.name === o.curve)?.about ?? "", h = axis && halves(axis);
    const refused = !!a && !!axis && !this.asker.waiting && !symmetric(a.outline, axis), said = refused ? aboutMirror(a.notes) : [];
    this.part("options", `<h3>Curves</h3>
      <div class="shfield"><label for="shCurve">Kind</label><select id="shCurve" data-o="curve" aria-describedby="shAbout" ${off}>${L.curves.map((c) => opt(c.name, c.name, c.name === o.curve)).join("")}</select></div>
      <p class="muted small" id="shAbout">${esc(about)}</p>
      <div class="shfield"><label for="shTol">Tolerance</label><input id="shTol" data-o="tolerance" type="number" min="0.01" step="0.05" value="${Number.isFinite(o.tolerance_mm) ? o.tolerance_mm : ""}" aria-describedby="shWrong" ${off}/> mm</div>
      <div class="shfield"><label for="shRad">Smallest radius</label><input id="shRad" data-o="radius" type="number" min="0" step="0.1" value="${Number.isFinite(o.min_radius_mm) ? o.min_radius_mm : ""}" aria-describedby="shWrong" ${off}/> mm</div>
      <label class="field"><input type="checkbox" data-o="follow" ${o.follow ? "checked" : ""} ${off}/> Follow the edges of neighbours</label>
      ${o.follow && z.layers.length > 1 ? `<div class="shfield"><label for="shLayer">Neighbours on</label><select id="shLayer" data-o="layer" ${off}>${z.layers.map((l) => opt(l, l, l === this.layer)).join("")}</select></div>` : ""}
      ${axes.length ? `<div class="shfield"><label for="shMir">Try to mirror</label><select id="shMir" data-o="mirror" ${off}>${opt("", "no", o.mirror == null)}${axes.map((x, i) => opt(String(i), `about ${x.what}`, i === o.mirror)).join("")}</select></div>` : ""}
      ${h ? `<div class="shfield"><label for="shKeep">Keep</label><select id="shKeep" data-o="keep" ${off}>${([["larger", "the larger half"], ["left", `the ${h.left}`], ["right", `the ${h.right}`]] as [Side, string][]).map(([v, t]) => opt(v, t, v === o.mirror_keep)).join("")}</select></div><p class="muted small">If it fits, the half you keep is reflected onto the other side. Many zones cannot be mirrored: they lie on one side of the axis, or the copy would cover something else.</p>` : ""}`);
    // apart from the fields, so that it is right while a number is being typed
    this.part("mirror", refused ? `<div class="card need" role="status"><b>Not mirrored.</b> ${said.length ? esc(said.map((n) => n.replace(/^Not mirrored: (.)/, (_, c: string) => c.toUpperCase())).join(" ")) : "The server gave no reason; the notes below may tell."}</div>` : "");

    const hs = a?.handles ?? [], i = hs.findIndex((x) => x.id === this.handle), at = hs[i], moved = Object.keys(this.nudges).length;
    const from = at && this.home(at.id), p = at && this.place(at);
    this.part("points", !hs.length ? "" : `<h3>Control points</h3>
      <div class="row"><button class="btn sm" data-s-do="prev" ${off}>Previous</button><button class="btn sm" data-s-do="next" ${off}>Next</button><button class="btn sm" data-s-do="reset" ${at && this.nudges[at.id] && !off ? "" : "disabled"}>Reset this one</button><button class="btn sm" data-s-do="resetAll" ${moved && !off ? "" : "disabled"}>Reset all${moved ? ` (${moved})` : ""}</button></div>
      <p class="small" role="status">${at ? `Point ${i + 1} of ${hs.length} (${esc(at.kind)}) at ${p[0].toFixed(2)}, ${p[1].toFixed(2)} mm${from && !near(from, p) ? `, moved ${mm(Math.hypot(p[0] - from[0], p[1] - from[1]))}` : ""}. Arrow keys move it by ${STEP} mm, with Shift by ${LARGE} mm; Esc lets go of it.` : `${hs.length} points. Drag one on the board, or go through them here.`}</p>`);

    const count = new Map<string, number>();
    for (const g of a?.guides ?? []) { const t = `${g.what}, gap ${mm(g.gap)}`; count.set(t, (count.get(t) ?? 0) + 1); }
    const ul = (xs: string[]) => (xs.length ? `<ul class="small">${xs.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : "");
    const kept = this.host.analysis()?.board.name ?? "";
    this.part("result", `<h3>New outline</h3>
      <div class="shkey small"><span><i style="border-top:2px dashed ${OLD}"></i>as it is</span><span><i style="border-top:2px solid ${NEW}"></i>new</span>${count.size ? `<span><i style="border-top:2px dotted ${GUIDE}"></i>neighbours' edges</span>` : ""}${axes.length ? `<span><i style="border-top:2px dashed ${AXIS}"></i>axis of the board</span>` : ""}</div>
      <p role="status">${wrong ? `<span class="warn-text" id="shWrong">${esc(wrong)}</span>` : this.asker.waiting ? `<span class="spinner tiny"></span> Working it out${a ? "; the picture still shows the outline before this change" : ""}…` : a ? (sameOutline(a.outline, this.outline!) ? "Nothing to change with these settings." : `<span class="shmoved${a.moved_mm > FAR ? " far" : ""}">Moves the edge by up to <b>${mm(a.moved_mm)}</b></span>${a.moved_mm > FAR ? `<span class="small warn-text">That is far. The copper may come off one of the zone's own pads. The check when you write looks for lost connections.</span>` : ""}`) : ""}</p>
      ${this.error ? `<div class="card bad" role="alert">${esc(this.error)} ${again}</div>` : ""}
      ${a?.problems.length ? `<div class="card bad" role="alert"><b>This stands against writing it:</b>${ul(a.problems)}</div>` : ""}
      ${this.lost ? `<p class="small warn-text">${this.lost === 1 ? "One nudge was" : `${this.lost} nudges were`} dropped: the settings gave the outline other points.</p>` : ""}
      ${ul((a?.notes ?? []).filter((n) => !said.includes(n)))}
      ${count.size ? `<details class="small"><summary>Neighbours it may run alongside (${count.size})</summary>${ul([...count].map(([t, n]) => (n > 1 ? `${t} (${n} edges)` : t)))}</details>` : ""}
      ${this.card()}
      <div class="apply"><button class="btn primary" data-s-do="apply" aria-describedby="shWhy" ${why ? "disabled" : ""}>${this.sent ? "Writing…" : `Write to ${esc(kept)}.kicad_pcb`}</button>
      <p class="small muted" id="shWhy">This changes the board file. KiCad checks the new outline first: if that finds a new error, nothing is written. The copper is refilled; the answer says if you have to do that in KiCad yourself. Changes can take it back.${why ? ` <b>${esc(why)}</b>` : ""}</p></div>`);
    this.host.view.draw();
  }

  /** How the last write ended. */
  private card(): string {
    const r = this.result, { esc } = this.host;
    if (!r) return "";
    const past = r.id ? this.host.analysis()?.batch.history.find((h) => h.id === r.id) : undefined;
    return `<div class="card ${r.kind}" role="status"><b>${esc(r.text)}</b>${r.more.length ? `<ul class="small">${r.more.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}${past?.rolled_back ? `<p class="small">Rolled back since.</p>` : r.id ? `<p><button class="btn" data-s-do="undo" data-v="${esc(r.id!)}" ${this.host.writing() ? "disabled" : ""}>Roll back</button></p>` : ""}</div>`;
  }

  // ---- on the board ---------------------------------------------------------------------------

  private handleAt([x, y]: XY): Handle | null {
    let best: Handle | null = null, d = HIT_PX / this.host.view.scale;
    for (const h of this.shown?.answer.handles ?? []) {
      const p = this.place(h), e = Math.hypot(p[0] - x, p[1] - y);
      if (e <= d) (best = h), (d = e);
    }
    return best;
  }

  hover(at: XY) {
    const h = this.handleAt(at), lit = h || !this.list ? null : outlineAt(this.list.zones, at, this.host.view.visible, null);
    this.host.view.canvas.style.cursor = h ? "grab" : lit ? "pointer" : "";
    if (samePick(lit, this.lit)) return;
    this.lit = lit;
    this.host.view.draw();
  }

  grab(at: XY): boolean {
    const h = this.sent ? null : this.handleAt(at);
    if (!h) return false;
    this.pull = { id: h.id, from: at, at: this.place(h) };
    this.take(h.id);
    return true;
  }

  drag(at: XY) {
    if (!this.pull) return;
    const h = this.shown?.answer.handles.find((x) => x.id === this.pull!.id);
    if (!h) return void (this.pull = null);
    const was = (this.asker.waiting && this.nudges[h.id]) || h.at;
    this.pull.at = [was[0] + at[0] - this.pull.from[0], was[1] + at[1] - this.pull.from[1]];
    this.host.view.draw();
  }

  drop() {
    const p = this.pull, h = this.shown?.answer.handles.find((x) => x.id === p?.id);
    this.pull = null;
    if (!p || !h) return this.host.view.draw();
    // a click that slips by a pixel is no nudge
    if (Math.hypot(p.at[0] - this.place(h)[0], p.at[1] - this.place(h)[1]) * this.host.view.scale < 3) return this.render();
    this.nudge(p.id, p.at, 0);
  }

  click(at: XY) {
    if (this.sent || !this.list) return;
    const to = outlineAt(this.list.zones, at, this.host.view.visible, this.pick);
    if (to) this.choose(to, false);
  }

  labels(): Label[] {
    const x = this.options.mirror == null ? undefined : this.shown?.answer.axes[this.options.mirror];
    return x ? [{ x: x.point[0], y: x.point[1], text: x.what, col: AXIS }] : [];
  }

  paint(ctx: CanvasRenderingContext2D, px: number) {
    const draw = (p: Piece[], col: string, w: number, dash: number[] = [], alpha = 1, close = true) => {
      ctx.globalAlpha = alpha;
      ctx.beginPath();
      trace(ctx, p, close);
      if (alpha === 1) ctx.setLineDash([]), (ctx.strokeStyle = BG), (ctx.lineWidth = (w + 2.5) * px), ctx.stroke(); // readable over any copper
      ctx.setLineDash(dash.map((d) => d * px));
      ctx.strokeStyle = col;
      ctx.lineWidth = w * px;
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.globalAlpha = 1;
    };
    ctx.lineJoin = ctx.lineCap = "round";
    const lit = this.lit && !samePick(this.lit, this.pick) ? this.list?.zones.find((z) => z.uuid === this.lit!.zone)?.outlines[this.lit.index] : null;
    if (lit) draw(lit, "#ffffff", 1.2, [], 0.6);
    const now = this.outline, a = this.shown?.answer;
    if (!now) return;
    if (a) {
      const b = this.host.view.board?.bounds ?? boxOf(along(now)), far = Math.hypot(b[2] - b[0], b[3] - b[1]);
      a.axes.forEach((x, i) => {
        const l = Math.hypot(...x.direction) || 1, end = (s: number): XY => [x.point[0] + (s * far * x.direction[0]) / l, x.point[1] + (s * far * x.direction[1]) / l];
        draw([{ start: end(-1), end: end(1) }], AXIS, 1.2, [10, 4, 2, 4], i === this.options.mirror ? 0.9 : 0.35, false);
      });
      for (const g of a.guides) draw([g.piece], GUIDE, 1.6, [1.5, 4], 0.6, false);
    }
    draw(now, OLD, 1.5, [5, 4]);
    if (!a) return;
    draw(a.outline, NEW, 2.2, [], this.asker.waiting ? 0.45 : 1);
    for (const h of a.handles) {
      const p = this.place(h), from = this.home(h.id), on = h.id === this.handle, r = (on ? 5.5 : 3.5) * px;
      if (from && !near(from, p)) draw([{ start: from, end: p }], "#ffffff", 1, [3, 3], 0.7, false);
      ctx.beginPath();
      ctx.rect(p[0] - r, p[1] - r, 2 * r, 2 * r);
      ctx.fillStyle = on ? "#ffffff" : this.nudges[h.id] ? "#f1cf8a" : NEW;
      ctx.fill();
      ctx.strokeStyle = BG;
      ctx.lineWidth = 1.5 * px;
      ctx.stroke();
    }
  }
}
