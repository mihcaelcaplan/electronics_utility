// The copper of each layer as a picture of its own, drawn beside the page (copper.worker.ts), so that a
// sharp redraw never holds up the pointer, and a highlight or a change of tab never redraws copper.
import type { LayerPieces } from "./api";
import { GROUND_COLORS, OTHER } from "./nettint";
import type { BoardGeom } from "./types";

const LAYER_COLORS: Record<string, string> = {
  "F.Cu": "#e0675c",
  "B.Cu": "#5b8fe6",
  "In1.Cu": "#d4b04e",
  "In2.Cu": "#4fbf8a",
  "In3.Cu": "#b67ee0",
  "In4.Cu": "#e0955a",
};
/** Plane pieces. Chosen by search: at least 0.09 apart in OKLab in normal, protan, deutan and tritan
 *  vision, and clear of the red, amber and green that mean problem, warning and fix. */
export const PIECE_COLORS = ["#5ba4ba", "#a64ba0", "#4057da", "#a2a8fc", "#7f1094", "#8d77e5", "#d6d4f1"];
const OTHER_COPPER = "#4d5560";

export function layerColor(layer: string): string {
  return LAYER_COLORS[layer] ?? "#9aa3ad";
}

function rgb(hex: string): [number, number, number] {
  const n = parseInt(hex.slice(1), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
/** a over b, opaque: pours as a dark tint of their layer colour, so overlaps never turn to mud. */
function mix(a: string, b: string, t: number): string {
  const x = rgb(a), y = rgb(b);
  return `rgb(${x.map((v, i) => Math.round(v * t + y[i] * (1 - t))).join(",")})`;
}

export type LayerGeom = BoardGeom["layers"][string];
type Ctx = CanvasRenderingContext2D | OffscreenCanvasRenderingContext2D;
interface LayerPaths { zones: Path2D; pads: Path2D; tracks: Map<number, Path2D> } // tracks: width -> path
export interface PieceShape { fill: Path2D; edge: Path2D; tracks: Map<number, Path2D>; colour: number }

export function ringPath(p: Path2D, ring: number[]) {
  if (ring.length < 4) return;
  p.moveTo(ring[0], ring[1]);
  for (let i = 2; i < ring.length; i += 2) p.lineTo(ring[i], ring[i + 1]);
  p.closePath();
}

function addTrack(m: Map<number, Path2D>, t: LayerGeom["tracks"][number]) {
  let path = m.get(t.w);
  if (!path) m.set(t.w, (path = new Path2D()));
  path.moveTo(t.p[0], t.p[1]);
  for (let i = 2; i < t.p.length; i += 2) path.lineTo(t.p[i], t.p[i + 1]);
}

export function layerPaths(lg: LayerGeom): LayerPaths {
  const lp: LayerPaths = { zones: new Path2D(), pads: new Path2D(), tracks: new Map() };
  for (const z of lg.zones) for (const ring of z.poly) ringPath(lp.zones, ring);
  for (const p of lg.pads) for (const ring of p.poly) ringPath(lp.pads, ring);
  for (const t of lg.tracks) addTrack(lp.tracks, t);
  return lp;
}

export function pieceShapes(lg: LayerGeom, p: LayerPieces): PieceShape[] {
  return p.pieces.map((q) => {
    const s: PieceShape = { fill: new Path2D(), edge: new Path2D(), tracks: new Map(), colour: q.colour };
    for (const i of q.fills) {
      lg.zones[i].poly.forEach((ring) => ringPath(s.fill, ring));
      ringPath(s.edge, lg.zones[i].poly[0]);
    }
    for (const i of q.tracks) addTrack(s.tracks, lg.tracks[i]);
    return s;
  });
}

/** Where the picture stands, in device pixels: ``s`` per mm; ``px``: one CSS pixel in mm. */
export interface Cam { s: number; x: number; y: number; w: number; h: number; px: number }

/** One layer, opaque where there are traces and pads: these never blend with each other or with the pours. */
export function paintLayer(c: Ctx, layer: string, lp: LayerPaths, pieces: PieceShape[] | null, cam: Cam, zones: boolean) {
  const col = layerColor(layer), px = cam.px;
  c.setTransform(1, 0, 0, 1, 0, 0);
  c.clearRect(0, 0, cam.w, cam.h);
  c.setTransform(cam.s, 0, 0, cam.s, cam.x, cam.y);
  const tracks = (m: Map<number, Path2D>) => m.forEach((path, w) => ((c.lineWidth = Math.max(w, px)), c.stroke(path)));
  c.lineCap = "round";
  c.lineJoin = "round";
  if (pieces) {
    // the pieces in colour and everything else on the layer grey
    c.fillStyle = c.strokeStyle = OTHER_COPPER;
    c.globalAlpha = 0.45;
    if (zones) c.fill(lp.zones, "evenodd");
    c.globalAlpha = 1;
    tracks(lp.tracks);
    if (zones)
      for (const s of pieces) {
        c.fillStyle = c.strokeStyle = PIECE_COLORS[s.colour];
        c.fill(s.fill, "evenodd");
        tracks(s.tracks);
      }
    c.fillStyle = mix("#ffffff", OTHER_COPPER, 0.15);
    return c.fill(lp.pads, "nonzero");
  }
  if (zones) {
    // pours as a light veil of their colour: the layers under them still show through
    c.globalAlpha = 0.2;
    c.fillStyle = col;
    c.fill(lp.zones, "evenodd");
    c.globalAlpha = 0.5;
    c.strokeStyle = col;
    c.lineWidth = px;
    c.stroke(lp.zones);
    c.globalAlpha = 1;
  }
  c.strokeStyle = col;
  tracks(lp.tracks);
  c.fillStyle = mix("#ffffff", col, 0.22);
  c.fill(lp.pads, "nonzero");
}

interface TintPaths { zones: Map<string, Path2D>; pads: Map<string, Path2D>; tracks: Map<string, Map<number, Path2D>> } // by colour

function tintPaths(lg: LayerGeom, of: Record<number, string>): TintPaths {
  const p: TintPaths = { zones: new Map(), pads: new Map(), tracks: new Map() };
  const at = (m: Map<string, Path2D>, c: string) => m.get(c) ?? (m.set(c, new Path2D()), m.get(c)!);
  for (const z of lg.zones) for (const ring of z.poly) ringPath(at(p.zones, of[z.n] ?? OTHER.zone), ring);
  for (const q of lg.pads) for (const ring of q.poly) ringPath(at(p.pads, of[q.n] ?? OTHER.pad), ring);
  for (const t of lg.tracks) {
    const c = of[t.n] ?? OTHER.track;
    if (!p.tracks.has(c)) p.tracks.set(c, new Map());
    addTrack(p.tracks.get(c)!, t);
  }
  return p;
}

/** One layer coloured by net. ``veil``: it lies among others, so its pours let those under them through, ground most of all. */
const VEIL = { ground: 0.3, supply: 0.75, other: 0.45 };
function paintTint(c: Ctx, p: TintPaths, cam: Cam, zones: boolean, veil: boolean) {
  c.setTransform(1, 0, 0, 1, 0, 0);
  c.clearRect(0, 0, cam.w, cam.h);
  c.setTransform(cam.s, 0, 0, cam.s, cam.x, cam.y);
  c.lineCap = c.lineJoin = "round";
  if (zones)
    p.zones.forEach((path, col) => {
      c.globalAlpha = !veil ? 1 : GROUND_COLORS.includes(col) ? VEIL.ground : col === OTHER.zone ? VEIL.other : VEIL.supply;
      c.fillStyle = col;
      c.fill(path, "evenodd");
    });
  c.globalAlpha = 1;
  p.tracks.forEach((m, col) => ((c.strokeStyle = col), m.forEach((path, w) => ((c.lineWidth = Math.max(w, cam.px)), c.stroke(path)))));
  p.pads.forEach((path, col) => ((c.fillStyle = col), c.fill(path, "nonzero")));
}

/** Draws layers one after the other; a newer request ends an older one. Runs in the worker, or in the page if there is none. */
export class Painter {
  private paths = new Map<string, LayerPaths>();
  private geom: Record<string, LayerGeom> = {};
  private pieces: { layer: string; shapes: PieceShape[] } | null = null;
  private canvas: OffscreenCanvas | null = null;
  private tint: Record<number, string> | null = null;
  private tinted = new Map<string, TintPaths>();

  take(m: ToPainter) {
    if (m.kind === "board") (this.geom = m.layers), this.paths.clear(), this.tinted.clear(), (this.pieces = null);
    else if (m.kind === "tint") (this.tint = m.of), this.tinted.clear();
    else if (m.kind === "pieces") this.pieces = m.pieces && this.geom[m.layer] ? { layer: m.layer, shapes: pieceShapes(this.geom[m.layer], m.pieces) } : null;
  }

  draw(layer: string, inPieces: boolean, cam: Cam, zones: boolean, veil: boolean): ImageBitmap {
    const c = (this.canvas ??= new OffscreenCanvas(cam.w, cam.h));
    if (c.width !== cam.w || c.height !== cam.h) (c.width = cam.w), (c.height = cam.h);
    // drawn by the processor: the outlines of the pours take the graphics chip several times longer, and the page waits for it
    const ctx = c.getContext("2d", { willReadFrequently: true })!;
    if (this.tint) {
      let tp = this.tinted.get(layer);
      if (!tp) this.tinted.set(layer, (tp = tintPaths(this.geom[layer], this.tint)));
      paintTint(ctx, tp, cam, zones, veil);
      return c.transferToImageBitmap();
    }
    let lp = this.paths.get(layer);
    if (!lp) this.paths.set(layer, (lp = layerPaths(this.geom[layer])));
    paintLayer(ctx, layer, lp, inPieces ? this.pieces?.shapes ?? null : null, cam, zones);
    return c.transferToImageBitmap();
  }
}

export interface Job { layer: string; key: string; pieces: boolean; veil: boolean }
export type ToPainter =
  | { kind: "board"; layers: Record<string, LayerGeom> }
  | { kind: "pieces"; layer: string; pieces: LayerPieces | null }
  | { kind: "tint"; of: Record<number, string> | null }
  | { kind: "draw"; jobs: Job[]; cam: Cam; zones: boolean };
export interface FromPainter { key: string; layer: string; bmp: ImageBitmap }

/** The layers as last drawn, all for the same place. ``pieces``: the layer shown in its pieces. */
export interface Sheets { n: number; cam: Cam; rev: string; pieces: string | null; of: Map<string, { key: string; bmp: ImageBitmap }> }

const PAINTERS = 4;
const same = (a: Cam, b: Cam) => a.s === b.s && a.x === b.x && a.y === b.y && a.w === b.w && a.h === b.h;

export class Copper {
  sheets: Sheets | null = null;
  private workers: Worker[] = [];
  private by = new Map<string, Worker>(); // who draws which layer
  private own: Painter | null = null; // no workers here: drawn in the page
  private kept: ToPainter[] = []; // what a painter must know, should the workers fail
  rev = "";
  private count = 0;
  private pieceN = 0;
  private want: { jobs: Job[]; cam: Cam; rev: string; pieces: string | null; got: Map<string, { key: string; bmp: ImageBitmap }>; zones: boolean } | null = null;

  private ready: () => void;

  constructor(ready: () => void) {
    this.ready = ready;
  }

  setBoard(g: BoardGeom, forget: boolean) {
    this.rev = `${g.sha1} ${++this.pieceN}`;
    this.drop();
    if (forget) this.clear();
    this.kept = [{ kind: "board", layers: g.layers }];
    if (!this.own && !this.workers.length) this.start();
    this.tintMsg = { kind: "tint", of: null }; // the numbers of the nets belong to the board
    if (this.own) return this.own.take(this.kept[0]), this.own.take(this.tintMsg);
    // the layer with the most to draw first, always to whoever has least
    const size = (l: string) => g.layers[l].zones.reduce((n, z) => n + z.poly.reduce((k, r) => k + r.length, 0), 0) + 4 * g.layers[l].tracks.length + 4 * g.layers[l].pads.length;
    const load = this.workers.map((w) => ({ w, n: 0, layers: {} as Record<string, LayerGeom> }));
    this.by.clear();
    for (const l of [...g.copper_layers].sort((a, b) => size(b) - size(a))) {
      const to = load.reduce((a, b) => (b.n < a.n ? b : a));
      to.n += size(l);
      to.layers[l] = g.layers[l];
      this.by.set(l, to.w);
    }
    for (const x of load) x.w.postMessage({ kind: "board", layers: x.layers } satisfies ToPainter), x.w.postMessage(this.tintMsg);
  }

  private tintMsg: ToPainter = { kind: "tint", of: null };
  private tintN = 0;

  /** Colour by net from now on; null: by layer. */
  setTint(of: Record<number, string> | null) {
    this.tintN++;
    this.tintMsg = { kind: "tint", of };
    if (this.own) this.own.take(this.tintMsg);
    else for (const w of this.workers) w.postMessage(this.tintMsg);
  }

  setPieces(layer: string, pieces: LayerPieces | null) {
    this.pieceN++;
    const m: ToPainter = { kind: "pieces", layer, pieces };
    this.kept = [this.kept[0], m];
    if (this.own) this.own.take(m);
    else this.by.get(layer)?.postMessage(m);
  }

  /** Is all of this drawn, for just this place? If not it is drawn now, and ``ready`` is called once it is there. */
  ask(layers: string[], cam: Cam, zones: boolean, pieces: string | null, veil: boolean): boolean {
    const jobs = layers.map((layer) => ({ layer, pieces: layer === pieces, veil, key: `${this.rev} ${zones} ${this.tintN} ${veil} ${layer === pieces ? this.pieceN : ""}` }));
    const s = this.sheets, here = s && same(s.cam, cam) ? s.of : null;
    if (here && s!.pieces === pieces && jobs.every((j) => here.get(j.layer)?.key === j.key)) return this.drop(), true;
    const w = this.want;
    if (w && same(w.cam, cam) && w.pieces === pieces && jobs.length === w.jobs.length && jobs.every((j, i) => j.layer === w.jobs[i].layer && j.key === w.jobs[i].key)) return false; // on its way
    this.drop();
    this.want = { jobs, cam, rev: this.rev, pieces, got: new Map(), zones };
    for (const j of jobs) {
      const have = here?.get(j.layer);
      if (have?.key === j.key) this.want.got.set(j.layer, have);
    }
    this.send(jobs.filter((j) => !this.want!.got.has(j.layer)));
    return !this.want;
  }

  /** Still drawing? */
  get busy(): boolean {
    return !!this.want;
  }

  clear() {
    this.sheets?.of.forEach((x) => x.bmp.close());
    this.sheets = null;
  }

  private send(jobs: Job[]) {
    const { cam, zones } = this.want!;
    if (!jobs.length) return this.settle();
    if (this.own) {
      for (const j of jobs) this.want!.got.set(j.layer, { key: j.key, bmp: this.own.draw(j.layer, j.pieces, cam, zones, j.veil) });
      return this.settle();
    }
    // every worker hears of it, so that one with nothing to do now stops what it was doing
    for (const w of this.workers) w.postMessage({ kind: "draw", jobs: jobs.filter((j) => this.by.get(j.layer) === w), cam, zones } satisfies ToPainter);
  }

  private take(m: FromPainter & { cam: Cam }) {
    const w = this.want;
    if (!w || !same(w.cam, m.cam) || w.got.has(m.layer) || !w.jobs.some((j) => j.layer === m.layer && j.key === m.key)) return m.bmp.close(); // for an earlier request
    w.got.set(m.layer, { key: m.key, bmp: m.bmp });
    if (w.jobs.every((j) => w.got.has(j.layer))) {
      this.settle();
      this.ready();
    }
  }

  /** All there: they take the place of the last ones together. A layer hidden meanwhile is kept if it still fits. */
  private settle() {
    const w = this.want!, old = this.sheets;
    this.want = null;
    if (old && same(old.cam, w.cam) && old.rev === w.rev) for (const [l, x] of old.of) if (!w.got.has(l)) w.got.set(l, x);
    const kept = new Set([...w.got.values()].map((x) => x.bmp));
    old?.of.forEach((x) => kept.has(x.bmp) || x.bmp.close());
    this.sheets = { n: ++this.count, cam: w.cam, rev: w.rev, pieces: w.pieces, of: w.got };
  }

  /** No longer wanted; what had come already goes, unless it is on show. */
  private drop() {
    const shown = new Set([...(this.sheets?.of.values() ?? [])].map((x) => x.bmp));
    this.want?.got.forEach((x) => shown.has(x.bmp) || x.bmp.close());
    this.want = null;
  }

  private start() {
    try {
      const n = Math.max(1, Math.min(PAINTERS, (navigator.hardwareConcurrency || 2) - 2));
      for (let i = 0; i < n; i++) {
        const w = new Worker(new URL("./copper.worker.ts", import.meta.url), { type: "module" });
        w.onmessage = (e) => this.take(e.data);
        w.onerror = () => this.fail();
        this.workers.push(w);
      }
    } catch {
      this.fail();
    }
  }

  private fail() {
    if (this.own) return;
    this.workers.forEach((w) => w.terminate());
    this.workers = [];
    this.own = new Painter();
    [...this.kept, this.tintMsg].forEach((m) => this.own!.take(m));
    this.drop();
    this.ready(); // asks again
  }
}
