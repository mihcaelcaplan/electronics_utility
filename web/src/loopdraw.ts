// Drawing for the loop screen: the path through the pads, what could replace a step, ghosts of moved parts.
import { layerColor, type BoardView, type Label } from "./render";
import type { BoardGeom, LoopMove, LoopStep, XY } from "./types";

export const LOOP = "#4cc9f0"; // the path; not the red, amber or green that mean problem, warning and fix
export const RETURN = "#c3a6ff"; // its ground return
export const LARGER = "#e6e9ee";
export const WARN = "#ffb454";
const BAD = "#ff6b6b";
const NEW = "#46e08a"; // a new part, as everywhere on the page
const BG = "#0b0e12";

export interface Pad { u: string; ref: string; pin: string; net: string; at: XY; poly: number[]; layers: string[] }

/** The board's pads and parts, to point at. */
export class Parts {
  pads: Pad[] = [];
  byId = new Map<string, Pad>();
  byRef = new Map<string, Pad[]>();
  private boxes = new Map<string, { at: XY; bbox: number[]; side: string }>();

  constructor(readonly geom: BoardGeom, pins: Record<string, string>) {
    for (const layer of geom.copper_layers)
      for (const p of geom.layers[layer].pads) {
        const known = this.byId.get(p.u);
        if (known) {
          known.layers.push(layer);
          continue;
        }
        const poly = p.poly[0];
        if (!poly?.length) continue;
        let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
        for (let i = 0; i < poly.length; i += 2) (x0 = Math.min(x0, poly[i])), (x1 = Math.max(x1, poly[i])), (y0 = Math.min(y0, poly[i + 1])), (y1 = Math.max(y1, poly[i + 1]));
        const pad: Pad = { u: p.u, ref: p.r, pin: pins[p.u] ?? "", net: geom.nets[p.n] ?? "", at: [(x0 + x1) / 2, (y0 + y1) / 2], poly, layers: [layer] };
        this.pads.push(pad);
        this.byId.set(p.u, pad);
        this.byRef.set(p.r, [...(this.byRef.get(p.r) ?? []), pad]);
      }
    for (const f of geom.footprints) if (f.bbox) this.boxes.set(f.ref, { at: f.at, bbox: f.bbox, side: f.side });
  }

  /** The pad at this spot, else the nearest within ``tol``; only layers that are shown, the active one first. */
  padAt([x, y]: XY, tol: number, view: BoardView): Pad | null {
    const shown = this.pads.filter((p) => p.layers.some((l) => view.visible.has(l)));
    const rank = (p: Pad) => (view.active && p.layers.includes(view.active) ? 0 : p.layers.includes(this.geom.copper_layers[0]) ? 1 : 2);
    const inside = shown.filter((p) => Math.abs(p.at[0] - x) < 30 && Math.abs(p.at[1] - y) < 30 && contains(p.poly, x, y)).sort((a, b) => rank(a) - rank(b));
    if (inside.length) return inside[0];
    let best: Pad | null = null, d = tol;
    for (const p of shown) {
      const e = edgeDistance(p.poly, x, y);
      if (e < d) (best = p), (d = e);
    }
    return best;
  }

  /** Which of these parts is under the pointer, with their moves applied. */
  partAt([x, y]: XY, refs: string[], moves: Map<string, LoopMove>): string | null {
    const hits = refs.filter((r) => contains(this.box(r, moves.get(r)).flat(), x, y));
    const size = (r: string) => { const b = this.boxes.get(r)!.bbox; return (b[2] - b[0]) * (b[3] - b[1]); };
    return hits.sort((a, b) => size(a) - size(b))[0] ?? null; // the small part in front of the big one
  }

  box(ref: string, m?: LoopMove): XY[] {
    const b = this.boxes.get(ref);
    if (!b) return [];
    const [x0, y0, x1, y1] = b.bbox;
    return ([[x0, y0], [x1, y0], [x1, y1], [x0, y1]] as XY[]).map((p) => this.moved(ref, p, m));
  }

  /** Where a point fixed to this part goes. Angles are counter-clockwise on a board whose y grows downwards. */
  moved(ref: string, [x, y]: XY, m?: LoopMove): XY {
    const b = this.boxes.get(ref);
    if (!m || !b) return [x, y];
    const a = (m.turn * Math.PI) / 180, c = Math.cos(a), s = Math.sin(a), dx = x - b.at[0], dy = y - b.at[1];
    return [b.at[0] + dx * c + dy * s + m.dx, b.at[1] - dx * s + dy * c + m.dy];
  }
}

function contains(poly: number[], x: number, y: number): boolean {
  let on = false;
  for (let i = 0, j = poly.length - 2; i < poly.length; j = i, i += 2)
    if (poly[i + 1] > y !== poly[j + 1] > y && x < ((poly[j] - poly[i]) * (y - poly[i + 1])) / (poly[j + 1] - poly[i + 1]) + poly[i]) on = !on;
  return on;
}

function edgeDistance(poly: number[], x: number, y: number): number {
  let d = Infinity;
  for (let i = 0, j = poly.length - 2; i < poly.length; j = i, i += 2) {
    const ax = poly[j], ay = poly[j + 1], dx = poly[i] - ax, dy = poly[i + 1] - ay;
    const t = Math.max(0, Math.min(1, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy || 1e-12)));
    d = Math.min(d, Math.hypot(x - ax - t * dx, y - ay - t * dy));
  }
  return d;
}

/** Length round the closed path. */
export const roundLength = (pts: XY[]) => pts.reduce((s, p, i) => s + Math.hypot(p[0] - pts[(i + 1) % pts.length][0], p[1] - pts[(i + 1) % pts.length][1]), 0);

export interface Scene {
  steps: LoopStep[];
  ret: string; // the return net: both ends on it, and a segment is ground return
  closed: boolean;
  length: number | null; // as measured; null while it is being changed
  gapRef: string | null; // no capacitor is near: the way to this one is a gap, not a loop
  gapText: string;
  larger: LoopStep[];
  largerText: string;
  picked: number | null; // step to be replaced
  options: { pads: Pad[]; text: string; warn: boolean }[]; // what may take its place
  next: Pad[]; // pads the next step can go to
  refused: { pad: Pad; why: string } | null; // clicked, but it does not join
  hover: Pad | null;
  moves: Map<string, LoopMove>;
  moving: string | null; // part whose ghost the keys act on
  overlaps: Set<string>;
  before: LoopStep[]; // the path before the change that is being tried
  copper?: XY[][]; // the way along the copper
  place?: { box: XY[]; path: XY[]; text: string } | null; // where a new capacitor would go
}

const poly = (ctx: CanvasRenderingContext2D, pts: XY[], close = true) => {
  ctx.beginPath();
  pts.forEach((p, i) => (i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])));
  if (close) ctx.closePath();
};

const pairs = (flat: number[]): XY[] => {
  const out: XY[] = [];
  for (let i = 0; i < flat.length; i += 2) out.push([flat[i], flat[i + 1]]);
  return out;
};

/** A line with a dark casing, readable over any copper. */
function cased(ctx: CanvasRenderingContext2D, a: XY, b: XY, col: string, w: number, px: number, dash: number[] = []) {
  poly(ctx, [a, b], false);
  ctx.setLineDash([]);
  ctx.strokeStyle = BG;
  ctx.lineWidth = (w + 3) * px;
  ctx.stroke();
  ctx.setLineDash(dash.map((d) => d * px));
  ctx.strokeStyle = col;
  ctx.lineWidth = w * px;
  ctx.stroke();
  ctx.setLineDash([]);
}

export function paintScene(ctx: CanvasRenderingContext2D, px: number, s: Scene, parts: Parts) {
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  const at = (st: LoopStep) => parts.moved(st.ref, st.at, s.moves.get(st.ref));
  const pts = s.steps.map(at);
  const isGap = (i: number) => {
    const a = s.steps[i], b = s.steps[(i + 1) % s.steps.length];
    return !!s.gapRef && (a.ref === s.gapRef) !== (b.ref === s.gapRef);
  };

  if (s.larger.length) {
    // the second loop: thin, dotted and pale, so the two never read as one
    const big = s.larger.map((x) => x.at);
    big.forEach((p, i) => cased(ctx, p, big[(i + 1) % big.length], LARGER, 1.4, px, [1, 4]));
  }
  if (s.closed && pts.length > 2 && !s.gapRef) {
    ctx.globalAlpha = 0.13;
    ctx.fillStyle = LOOP;
    poly(ctx, pts);
    ctx.fill("evenodd");
    ctx.globalAlpha = 1;
  }
  if (s.before.length) {
    ctx.globalAlpha = 0.5;
    const b = s.before.map((x) => x.at);
    b.forEach((p, i) => cased(ctx, p, b[(i + 1) % b.length], LOOP, 1.2, px, [5, 4]));
    ctx.globalAlpha = 1;
  }

  // pads: those on the path in its colour; those a click can use as rings
  const pad = (p: Pad | undefined, m: LoopMove | undefined, fill: string | null, edge: string, w = 1.5, dash: number[] = []) => {
    if (!p) return;
    poly(ctx, pairs(p.poly).map((q) => parts.moved(p.ref, q, m)));
    if (fill) (ctx.fillStyle = fill), ctx.fill();
    ctx.setLineDash(dash.map((d) => d * px));
    ctx.strokeStyle = edge;
    ctx.lineWidth = w * px;
    ctx.stroke();
    ctx.setLineDash([]);
  };
  for (const p of s.next) pad(p, undefined, null, "#8fdff5", 1, [2, 2]);
  for (const [ref, m] of s.moves) {
    // the ghost: the part's own pads, solid, and its box
    const over = s.overlaps.size > 0;
    poly(ctx, parts.box(ref, m));
    ctx.fillStyle = over ? "rgba(255,107,107,0.22)" : "rgba(230,233,238,0.10)";
    ctx.fill();
    ctx.setLineDash([5 * px, 3 * px]);
    ctx.strokeStyle = over ? BAD : "#e6e9ee";
    ctx.lineWidth = (ref === s.moving ? 2 : 1.2) * px;
    ctx.stroke();
    ctx.setLineDash([]);
    for (const p of parts.byRef.get(ref) ?? []) pad(p, m, layerColor(p.layers[0]), over ? BAD : "#e6e9ee", 1);
  }
  for (const ref of s.overlaps) {
    if (s.moves.has(ref)) continue;
    poly(ctx, parts.box(ref));
    ctx.fillStyle = "rgba(255,107,107,0.28)";
    ctx.fill();
    ctx.strokeStyle = BAD;
    ctx.lineWidth = 2 * px;
    ctx.stroke();
  }
  if (s.moving && !s.moves.has(s.moving)) {
    poly(ctx, parts.box(s.moving));
    ctx.setLineDash([5 * px, 3 * px]);
    ctx.strokeStyle = "#e6e9ee";
    ctx.lineWidth = 1.5 * px;
    ctx.stroke();
    ctx.setLineDash([]);
  }
  s.steps.forEach((st) => pad(parts.byId.get(st.pad), s.moves.get(st.ref), st.net === s.ret ? RETURN : LOOP, "#ffffff", 1));

  if (s.copper?.length) {
    ctx.globalAlpha = 0.6;
    for (const run of s.copper) for (let i = 1; i < run.length; i++) cased(ctx, run[i - 1], run[i], "#e6e9ee", 1.3, px, []);
    ctx.globalAlpha = 1;
  }
  const n = pts.length;
  for (let i = 0; i < (s.closed ? n : n - 1); i++) {
    const a = s.steps[i], b = s.steps[(i + 1) % n];
    const ground = !!s.ret && a.net === s.ret && b.net === s.ret && a.ref !== b.ref;
    if (isGap(i)) cased(ctx, pts[i], pts[(i + 1) % n], WARN, 1.6, px, [2, 6]);
    else cased(ctx, pts[i], pts[(i + 1) % n], ground ? RETURN : LOOP, a.ref === b.ref ? 2 : 3.2, px, ground ? [9, 5] : []);
  }
  for (const p of pts) {
    ctx.beginPath();
    ctx.arc(p[0], p[1], 3 * px, 0, Math.PI * 2);
    ctx.fillStyle = "#ffffff";
    ctx.fill();
    ctx.strokeStyle = BG;
    ctx.lineWidth = px;
    ctx.stroke();
  }

  if (s.place) {
    ctx.globalAlpha = 0.9;
    s.place.path.forEach((p, i) => cased(ctx, p, s.place!.path[(i + 1) % s.place!.path.length], NEW, 1.8, px, [6, 4]));
    poly(ctx, s.place.box);
    ctx.fillStyle = "rgba(70,224,138,0.25)";
    ctx.fill();
    ctx.strokeStyle = NEW;
    ctx.lineWidth = 2 * px;
    ctx.stroke();
    ctx.globalAlpha = 1;
  }
  if (s.picked != null && pts[s.picked]) {
    for (const [col, w] of [[BG, 5], ["#ffffff", 2.4]] as const) {
      ctx.beginPath();
      ctx.arc(pts[s.picked][0], pts[s.picked][1], 11 * px, 0, Math.PI * 2);
      ctx.strokeStyle = col;
      ctx.lineWidth = w * px;
      ctx.stroke();
    }
  }
  for (const o of s.options) for (const p of o.pads) pad(p, undefined, "rgba(255,255,255,0.18)", o.warn ? WARN : "#ffffff", 2.2);
  if (s.hover && !s.steps.some((x) => x.pad === s.hover!.u)) pad(s.hover, undefined, "rgba(76,201,240,0.35)", "#ffffff", 2);
  if (s.refused) {
    const last = pts[n - 1];
    if (last) cased(ctx, last, s.refused.pad.at, BAD, 2, px, [3, 5]);
    pad(s.refused.pad, undefined, "rgba(255,107,107,0.4)", BAD, 2.5);
  }
}

/** Part names on the outside of the path, each once. */
export function sceneLabels(s: Scene, parts: Parts): Label[] {
  const out: Label[] = [];
  const at = (st: LoopStep) => parts.moved(st.ref, st.at, s.moves.get(st.ref));
  const pts = s.steps.map(at);
  const cx = pts.reduce((t, p) => t + p[0], 0) / (pts.length || 1), cy = pts.reduce((t, p) => t + p[1], 0) / (pts.length || 1);
  const away = (p: XY): [number, number] => {
    const d = Math.hypot(p[0] - cx, p[1] - cy);
    if (d < 0.01) return [0, -1]; // the only pad so far
    return [(p[0] - cx) / d, (p[1] - cy) / d];
  };
  for (const ref of new Set(s.steps.map((x) => x.ref))) {
    const own = s.steps.filter((x) => x.ref === ref);
    // at the outermost of its pads, so the names keep clear of the path
    const p = own.map(at).sort((a, b) => Math.hypot(b[0] - cx, b[1] - cy) - Math.hypot(a[0] - cx, a[1] - cy))[0];
    const value = own[0].kind === "C" && own[0].value ? ` ${own[0].value}` : "";
    out.push({ x: p[0], y: p[1], text: `${ref}${value}${s.moves.has(ref) ? " (trying)" : ""}`, col: LOOP, away: away(p) });
  }
  if (s.closed && !s.gapRef && s.picked == null && pts.length > 2) {
    // on the longest side: the line is no trace
    const side = (k: number) => Math.hypot(pts[k][0] - pts[(k + 1) % pts.length][0], pts[k][1] - pts[(k + 1) % pts.length][1]);
    const k = pts.reduce((best, _, j) => (side(j) > side(best) ? j : best), 0), b = pts[(k + 1) % pts.length];
    const mid: XY = [(pts[k][0] + b[0]) / 2, (pts[k][1] + b[1]) / 2];
    out.push({ x: mid[0], y: mid[1], text: `${(s.length ?? roundLength(pts)).toFixed(1)} mm round, straight between pads`, col: "#e6e9ee", away: away(mid) });
  }
  if (s.moving && !s.steps.length) {
    const box = parts.box(s.moving);
    if (box.length) out.push({ x: (box[0][0] + box[1][0]) / 2, y: box[0][1], text: s.moving, col: LOOP, away: [0, -1] });
  }
  if (s.gapRef) {
    const i = s.steps.findIndex((x, k) => (x.ref === s.gapRef) !== (s.steps[(k + 1) % s.steps.length].ref === s.gapRef));
    if (i >= 0) {
      const a = pts[i], b = pts[(i + 1) % pts.length];
      out.push({ x: (a[0] + b[0]) / 2, y: (a[1] + b[1]) / 2, text: s.gapText, col: WARN });
    }
  }
  if (s.larger.length) {
    const c = s.larger.find((x) => !s.steps.some((y) => y.ref === x.ref));
    if (c) out.push({ x: c.at[0], y: c.at[1], text: s.largerText, col: LARGER, away: away(c.at) });
  }
  for (const o of s.options) {
    const p = o.pads[0];
    if (p) out.push({ x: p.at[0], y: p.at[1], text: o.text, col: o.warn ? WARN : "#ffffff" });
  }
  if (s.place) out.push({ x: s.place.box[0][0], y: s.place.box[0][1], text: s.place.text, col: NEW });
  if (s.refused) out.push({ x: s.refused.pad.at[0], y: s.refused.pad.at[1], text: "does not join", col: BAD });
  if (s.hover) out.push({ x: s.hover.at[0], y: s.hover.at[1], text: `${s.hover.ref}.${s.hover.pin}${s.hover.net ? ` on ${s.hover.net.replace(/^\//, "")}` : ""}`, col: "#8c96a3", away: [0, 1] });
  return out;
}
