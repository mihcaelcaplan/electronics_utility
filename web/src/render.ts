import type { LayerPieces } from "./api";
import { Copper, layerColor, pieceShapes, ringPath, type Cam, type PieceShape } from "./copper";
import { OTHER } from "./nettint";
import type { BoardGeom, Finding, Shape } from "./types";

export { layerColor };

const STYLE = {
  problem: "#ff4d4d",
  context: "#ffcf5a",
  fix: "#46e08a",
  measure: "#e8eaed",
};
/** Coloured by net, all layers: the pours are veils (copper.ts), so what lies under them keeps its colour, and the deeper a layer the weaker.
 *  With one layer in front: that one in full, the others a hint, shown by "darken" so that they come through its pours. */
const DEPTH = [1, 0.85, 0.7, 0.55], HINT = 0.2;
/** The same on white. */
const STYLE_LIGHT = { problem: "#d81f1f", context: "#c98a00", fix: "#0e8f4f", measure: "#1b2430" };
const BG = "#0b0e12";
const SUBSTRATE = "#12171e";

export interface Label {
  x: number; // board mm
  y: number;
  text: string;
  col: string;
  away?: [number, number]; // unit vector: put the text this way from the point
}

/** Something else that draws on the board and takes the pointer while it is there (the loop screen). */
export interface Overlay {
  paint(ctx: CanvasRenderingContext2D, px: number): void;
  labels(): Label[];
  hover(at: [number, number]): void;
  /** Pressed here: true if it is dragged from now on, false to let the board pan. */
  grab(at: [number, number]): boolean;
  drag(at: [number, number]): void;
  drop(): void;
  click(at: [number, number]): void;
}

export const MARK_COLORS: Record<string, string> = {
  cable: "#ff8a3d",
  board_to_board: "#7aa7ff",
  none: "#8c96a3",
};

export interface MarkCandidate {
  ref: string;
  kind: string;
  confirmed: boolean;
  pads: number[][];
}

const SNAP_PX = 28;

function pairsPath(p: Path2D, ring: number[][]) {
  if (!ring.length) return;
  p.moveTo(ring[0][0], ring[0][1]);
  for (let i = 1; i < ring.length; i++) p.lineTo(ring[i][0], ring[i][1]);
  p.closePath();
}

export class BoardView {
  private ctx: CanvasRenderingContext2D;
  private geom: BoardGeom | null = null;
  private copper = new Copper(() => this.next());
  private vias = new Path2D();
  private holes = new Path2D();
  private outline = new Path2D();
  /** Colour by net: net number -> colour. It is wanted; it shows where the marks on top are made for white too (``light``). */
  private tint: Record<number, string> | null = null;
  private tintSent: Record<number, string> | null = null;
  private tintVias = new Map<string, Path2D>();
  private netPaths: { layer: string; path: Path2D; width: number }[] = [];
  private finding: Finding | null = null;

  rev = ""; // sha1 of the board file the copper was read from
  fitted = true; // the whole board is framed: a resize frames it again, else it keeps the view
  private size: [number, number] | null = null; // of the canvas at the last resize
  private trackLayer = new Map<string, string>();

  scale = 4; // px per mm
  ox = 0;
  oy = 0;
  visible = new Set<string>();
  active: string | null = null; // focused layer, drawn on top at full strength
  showZones = true;
  onCursor: (x: number, y: number) => void = () => {};
  /** marking mode: candidates drawn as rings, click assigns the current tool */
  marking = false;
  markTool = "cable";
  markers: MarkCandidate[] = [];
  hoverRef: string | null = null;
  onMark: (ref: string) => void = () => {};
  private downAt: { x: number; y: number } | null = null;

  overlay: Overlay | null = null;
  private overlayDrag = false;

  /** Copper and part boxes as loaded. */
  get board(): BoardGeom | null {
    return this.geom;
  }

  private dragging: { x: number; y: number; ox: number; oy: number } | null = null;
  private frame = 0;

  constructor(public canvas: HTMLCanvasElement) {
    this.ctx = canvas.getContext("2d")!;
    new ResizeObserver(() => this.resize()).observe(canvas);
    canvas.addEventListener("wheel", (e) => this.onWheel(e), { passive: false });
    canvas.addEventListener("contextmenu", (e) => e.preventDefault());
    canvas.addEventListener("mousedown", (e) => {
      this.stopFlight?.();
      const at = this.toBoard(e);
      // with a tool active, the left button uses the tool; the right (or middle) button pans
      if (this.tool !== "view" && e.button === 0) {
        // drag even before the hover pick has come back: the drop picks at the grab point
        this.toolDrag = { grab: at, cur: at };
        this.onMoveStart(at);
        return;
      }
      if (e.button === 0 && this.overlay?.grab(at)) {
        this.overlayDrag = true;
        return;
      }
      this.downAt = { x: e.clientX, y: e.clientY };
      this.dragging = { x: e.clientX, y: e.clientY, ox: this.ox, oy: this.oy };
      canvas.classList.add("grabbing");
    });
    window.addEventListener("mouseup", (e) => {
      if (this.toolDrag) {
        const d = this.toolDrag;
        this.toolDrag = null;
        this.dragPreview = null;
        this.onMoveDrop(d.grab, this.toBoard(e));
        return;
      }
      if (this.overlayDrag) {
        this.overlayDrag = false;
        this.overlay?.drop();
        return;
      }
      const d = this.downAt;
      this.downAt = null;
      if (d && this.overlay && e.button === 0 && Math.hypot(e.clientX - d.x, e.clientY - d.y) < 4) this.overlay.click(this.toBoard(e));
      if (d && this.marking && Math.hypot(e.clientX - d.x, e.clientY - d.y) < 4 && this.hoverRef) this.onMark(this.hoverRef);
      this.dragging = null;
      canvas.classList.remove("grabbing");
    });
    window.addEventListener("mousemove", (e) => {
      const r = canvas.getBoundingClientRect();
      const inside = e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
      if (inside) {
        this.onCursor((e.clientX - r.left - this.ox) / this.scale, (e.clientY - r.top - this.oy) / this.scale);
        if (this.marking && !this.dragging) this.snap(e.clientX - r.left, e.clientY - r.top);
      }
      if (this.toolDrag) {
        this.toolDrag.cur = this.toBoard(e);
        this.onMoveDrag(this.toolDrag.grab, this.toolDrag.cur);
        this.draw();
        return;
      }
      if (this.overlayDrag) return this.overlay?.drag(this.toBoard(e));
      if (inside && this.overlay && !this.dragging) this.overlay.hover(this.toBoard(e));
      if (inside && this.tool === "move" && !this.dragging) this.onMoveHover(this.toBoard(e));
      if (!this.dragging) return;
      this.ox = this.dragging.ox + (e.clientX - this.dragging.x);
      this.oy = this.dragging.oy + (e.clientY - this.dragging.y);
      this.fitted = false;
      this.quickDraw();
    });
    canvas.addEventListener("dblclick", () => !this.overlay && this.fit()); // two quick clicks there pick two pads
  }

  // ---- release 5: tools and moves -------------------------------------------------------------

  tool: "view" | "move" = "view";
  private toolDrag: { grab: [number, number]; cur: [number, number] } | null = null;
  moveHit: { kind: string; pts: number[][]; width?: number } | null = null;
  moveDiffs: { kind: string; before: number[][][]; after: number[][][]; width: number; status: string; removed?: number[][][]; cuts?: number[][][]; beforeW?: number[]; afterW?: number[]; layer?: string; worse?: boolean;
    viaFrom?: [number, number]; viaTo?: [number, number]; viaSize?: number; newVias?: { at: [number, number]; size: number; drill: number }[] }[] = [];
  onMoveHover: (at: [number, number]) => void = () => {};
  onMoveStart: (at: [number, number]) => void = () => {};
  onMoveDrag: (grab: [number, number], cur: [number, number]) => void = () => {};
  /** The snapped result of the drag in progress, recomputed by the server as you drag. */
  dragPreview: { ok: boolean; after?: number[][][]; after_w?: number[]; width?: number; cuts?: number[][][]; plane_gaps?: number[][][];
    via_to?: [number, number] | null; via_size?: number; new_vias?: { at: [number, number]; size: number; drill: number }[] } | null = null;
  onMoveDrop: (grab: [number, number], drop: [number, number]) => void = () => {};
  private labels: Label[] = [];

  toBoard(e: MouseEvent): [number, number] {
    const r = this.canvas.getBoundingClientRect();
    return [(e.clientX - r.left - this.ox) / this.scale, (e.clientY - r.top - this.oy) / this.scale];
  }

  setTool(t: BoardView["tool"]) {
    this.tool = t;
    this.moveHit = null;
    this.canvas.style.cursor = t === "view" ? "" : "default";
    this.draw();
  }

  private paintMoves(px: number) {
    const ctx = this.ctx;
    const poly = (pts: number[][]) => {
      ctx.beginPath();
      pts.forEach((p, i) => (i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])));
    };
    for (const d of this.moveDiffs) {
      const approved = d.status === "approved";
      if (d.cuts?.length) {
        // another net's pour, cut back around the moved trace (as KiCad's refill would)
        const gone = new Path2D();
        for (const r of d.cuts) pairsPath(gone, r);
        ctx.globalAlpha = 0.45;
        ctx.fillStyle = "#ffb454";
        ctx.fill(gone);
        ctx.globalAlpha = 1;
      }
      if (d.kind === "zone") {
        if (d.removed?.length) {
          const gone = new Path2D();
          for (const r of d.removed) pairsPath(gone, r);
          ctx.globalAlpha = 0.55;
          ctx.fillStyle = "#ff6b6b";
          ctx.fill(gone);
          ctx.globalAlpha = 1;
        }
        ctx.lineWidth = 1.5 * px;
        ctx.setLineDash([4 * px, 3 * px]);
        ctx.strokeStyle = "#ff6b6b";
        for (const r of d.before) { poly(r); ctx.closePath(); ctx.stroke(); }
        ctx.setLineDash(approved ? [] : [6 * px, 2 * px]);
        ctx.strokeStyle = "#46e08a";
        ctx.lineWidth = 2 * px;
        for (const r of d.after) { poly(r); ctx.closePath(); ctx.stroke(); }
        ctx.setLineDash([]);
        continue;
      }
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      // before: where the copper was, as a faint ghost with a dashed centre line
      const bw = (i: number) => d.beforeW?.[i] ?? d.width;
      const aw = (i: number) => d.afterW?.[i] ?? d.width;
      ctx.strokeStyle = BG;
      ctx.globalAlpha = 0.7;
      d.before.forEach((l, i) => { ctx.lineWidth = bw(i); poly(l); ctx.stroke(); });
      ctx.strokeStyle = "#e6e9ee";
      ctx.globalAlpha = 0.14;
      d.before.forEach((l, i) => { ctx.lineWidth = bw(i); poly(l); ctx.stroke(); });
      ctx.globalAlpha = 0.6;
      ctx.lineWidth = px;
      ctx.setLineDash([4 * px, 3 * px]);
      for (const l of d.before) { poly(l); ctx.stroke(); }
      ctx.setLineDash([]);
      // after: the new copper in its own layer colour (so it never reads as a short to another
      // layer), edged green, or red-orange when the move leaves a fast net more over a plane gap
      ctx.globalAlpha = 1;
      ctx.strokeStyle = d.worse ? "#ff6b3d" : "#46e08a";
      d.after.forEach((l, i) => { ctx.lineWidth = aw(i) + 6 * px; poly(l); ctx.stroke(); });
      ctx.strokeStyle = BG;
      d.after.forEach((l, i) => { ctx.lineWidth = aw(i) + 1.5 * px; poly(l); ctx.stroke(); });
      ctx.strokeStyle = d.layer ? layerColor(d.layer) : "#46e08a";
      d.after.forEach((l, i) => { ctx.lineWidth = aw(i); poly(l); ctx.stroke(); });
      if (d.kind === "via" && d.viaFrom && d.viaTo && d.viaSize) {
        // the via: a ghost where it was, the moved via edged green, and the ground via placed for it
        ctx.globalAlpha = 0.6;
        ctx.strokeStyle = "#e6e9ee";
        ctx.lineWidth = px;
        ctx.setLineDash([3 * px, 2 * px]);
        circle(ctx, d.viaFrom, d.viaSize / 2);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.globalAlpha = 1;
        viaMark(ctx, d.viaTo, d.viaSize, d.worse ? "#ff6b3d" : "#46e08a", "#c9ccd1", px);
        for (const g of d.newVias ?? []) viaMark(ctx, g.at, g.size, "#46e08a", "#4fe0a0", px, g.drill);
      }
    }
    if (this.moveHit) {
      const h = this.moveHit;
      ctx.strokeStyle = "#ffffff";
      ctx.globalAlpha = 0.85;
      ctx.lineCap = "round";
      ctx.lineWidth = 1.5 * px;
      const hw = (h.width ?? 0) / 2 + 2.5 * px;
      // two edge lines around the grabbed piece: it lights up without hiding its colour
      const [a0, b0] = [h.pts[0], h.pts[h.pts.length - 1]];
      const L0 = Math.hypot(b0[0] - a0[0], b0[1] - a0[1]) || 1;
      const nx = -(b0[1] - a0[1]) / L0, ny = (b0[0] - a0[0]) / L0;
      if (h.kind === "via") {
        circle(ctx, h.pts[0], (h.width ?? 0.5) / 2 + 2.5 * px);
        ctx.stroke();
      } else if (h.kind === "track" && h.pts.length === 2) {
        for (const sgn of [1, -1]) {
          poly(h.pts.map((q) => [q[0] + sgn * nx * hw, q[1] + sgn * ny * hw]));
          ctx.stroke();
        }
      } else {
        ctx.lineWidth = 2.5 * px;
        poly(h.pts);
        ctx.stroke();
      }
      const live = this.toolDrag && this.dragPreview;
      if (live && live.ok && live.after) {
        // live preview: the snapped shape, neighbours and jogs included, as the server plans it
        if (live.cuts?.length) {
          const gone = new Path2D();
          for (const r of live.cuts) pairsPath(gone, r);
          ctx.globalAlpha = 0.45;
          ctx.fillStyle = "#ffb454";
          ctx.fill(gone);
        }
        ctx.globalAlpha = 0.95;
        ctx.strokeStyle = "#46e08a";
        ctx.lineJoin = "round";
        live.after.forEach((l, i) => {
          ctx.lineWidth = Math.max(live.after_w?.[i] ?? live.width ?? h.width ?? 0, 2 * px);
          poly(l);
          ctx.stroke();
        });
        if (live.via_to && live.via_size) {
          viaMark(ctx, live.via_to, live.via_size, "#46e08a", "#c9ccd1", px);
          for (const g of live.new_vias ?? []) viaMark(ctx, g.at, g.size, "#46e08a", "#4fe0a0", px, g.drill);
        }
        if (live.plane_gaps?.length) {
          // nets this drag leaves more over a gap in their reference plane: their stretches over the gap
          ctx.save();
          ctx.globalAlpha = 0.9;
          ctx.strokeStyle = "#f1cf8a";
          ctx.setLineDash([5 * px, 4 * px]);
          ctx.lineWidth = 2 * px;
          for (const l of live.plane_gaps) { poly(l); ctx.stroke(); }
          ctx.restore();
        }
      }
      if (this.toolDrag && h.kind === "via") {
        const g = this.toolDrag;
        ctx.strokeStyle = live && !live.ok ? "#ff6b6b" : "#f1cf8a";
        ctx.lineWidth = 1.2 * px;
        ctx.setLineDash([4 * px, 3 * px]);
        circle(ctx, [h.pts[0][0] + g.cur[0] - g.grab[0], h.pts[0][1] + g.cur[1] - g.grab[1]], (h.width ?? 0.5) / 2);
        ctx.stroke();
        ctx.setLineDash([]);
      } else if (this.toolDrag) {
        // where the cursor is: the grabbed piece shifted by the raw drag (red while no legal spot)
        const [p, q] = h.pts;
        const L = Math.hypot(q[0] - p[0], q[1] - p[1]) || 1;
        const n = [-(q[1] - p[1]) / L, (q[0] - p[0]) / L];
        const g = this.toolDrag;
        const s = (g.cur[0] - g.grab[0]) * n[0] + (g.cur[1] - g.grab[1]) * n[1];
        ctx.strokeStyle = live && !live.ok ? "#ff6b6b" : "#f1cf8a";
        ctx.lineWidth = live && live.ok ? 1 * px : Math.max(h.width ?? 0, 2 * px);
        ctx.setLineDash([4 * px, 3 * px]);
        poly([[p[0] + n[0] * s, p[1] + n[1] * s], [q[0] + n[0] * s, q[1] + n[1] * s]]);
        ctx.stroke();
        ctx.setLineDash([]);
      }
      ctx.globalAlpha = 1;
    }
  }

  // ---- plane pieces ---------------------------------------------------------------------------

  /** What is joined on the active layer; null: layers in their own colours. */
  pieces: LayerPieces | null = null;
  private pieceShapes: PieceShape[] = [];
  private hoverPiece = -1;

  setPieces(p: LayerPieces | null) {
    const lg = this.active ? this.geom?.layers[this.active] : null;
    this.pieces = lg ? p : null;
    this.hoverPiece = -1;
    this.pieceShapes = lg && p ? pieceShapes(lg, p) : [];
    if (lg) this.copper.setPieces(this.active!, p);
    this.draw();
  }

  /** The piece whose pour is at this spot, or -1. */
  pieceAt([x, y]: [number, number]): number {
    if (!this.pieces) return -1;
    this.ctx.save();
    this.ctx.setTransform(1, 0, 0, 1, 0, 0);
    const i = this.pieces.pieces.findIndex((p, k) => x >= p.bbox[0] && x <= p.bbox[2] && y >= p.bbox[1] && y <= p.bbox[3] && this.ctx.isPointInPath(this.pieceShapes[k].fill, x, y, "evenodd"));
    this.ctx.restore();
    return i;
  }

  setPieceHover(i: number) {
    this.hoverPiece = i;
    this.draw();
  }

  /** Over the copper: dashed outlines of the pieces with one tie or none, and the ties of the piece under the pointer. */
  private paintPieceMarks(px: number) {
    if (!this.showZones) return;
    const ctx = this.ctx;
    this.pieceShapes.forEach((s, i) => {
      const hot = i === this.hoverPiece;
      const weak = this.pieces!.pieces[i].ties <= 1;
      if (!hot && !weak) return;
      ctx.strokeStyle = BG;
      ctx.lineWidth = 4 * px;
      ctx.stroke(s.edge);
      ctx.strokeStyle = "#f4f6f9";
      ctx.lineWidth = (hot ? 2.2 : 1.6) * px;
      ctx.setLineDash(weak ? [6 * px, 4 * px] : []);
      ctx.stroke(s.edge);
      ctx.setLineDash([]);
    });
    const p = this.pieces!.pieces[this.hoverPiece];
    if (!p) return;
    const rings = new Path2D();
    for (const [x, y] of p.tie_at) {
      rings.moveTo(x + 6 * px, y);
      rings.arc(x, y, 6 * px, 0, Math.PI * 2);
    }
    for (const [col, w] of [[BG, 4], ["#f4f6f9", 2]] as const) {
      ctx.strokeStyle = col;
      ctx.lineWidth = w * px;
      ctx.stroke(rings);
    }
  }

  setBoard(geom: BoardGeom, keepView = false) {
    this.geom = geom;
    this.copper.setBoard(geom, !keepView);
    this.tint = this.tintSent = null; // it goes by the numbers of the nets, which are this board's own: setTint comes again
    if (!keepView) this.baseKey = "";
    this.setPieces(null); // they point into the lists of the board they were worked out for
    this.rev = geom.sha1;
    this.trackLayer.clear();
    for (const layer of geom.copper_layers) {
      const lg = geom.layers[layer];
      for (const t of lg.tracks) this.trackLayer.set(t.u, layer);
      if (!keepView) this.visible.add(layer);
    }
    this.vias = new Path2D();
    this.holes = new Path2D();
    for (const v of geom.vias) {
      this.vias.moveTo(v.at[0] + v.d / 2, v.at[1]);
      this.vias.arc(v.at[0], v.at[1], v.d / 2, 0, Math.PI * 2);
      this.holes.moveTo(v.at[0] + v.h / 2, v.at[1]);
      this.holes.arc(v.at[0], v.at[1], v.h / 2, 0, Math.PI * 2);
    }
    for (const h of geom.holes) {
      this.holes.moveTo(h.at[0] + h.h / 2, h.at[1]);
      this.holes.arc(h.at[0], h.at[1], h.h / 2, 0, Math.PI * 2);
    }
    this.outline = new Path2D();
    for (const ring of geom.outline ?? []) ringPath(this.outline, ring);
    if (this.finding) this.setFinding(this.finding);
    if (!keepView) this.fit();
    else this.draw();
  }

  /** Nearest candidate within SNAP_PX of the cursor (screen space), forgiving small misses. */
  private snap(mx: number, my: number) {
    let best: string | null = null;
    let bd = SNAP_PX;
    for (const c of this.markers) {
      for (const [x, y] of c.pads) {
        const d = Math.hypot(x * this.scale + this.ox - mx, y * this.scale + this.oy - my);
        if (d < bd) {
          bd = d;
          best = c.ref;
        }
      }
    }
    if (best !== this.hoverRef) {
      this.hoverRef = best;
      this.canvas.style.cursor = best ? "pointer" : "";
      this.draw();
    }
  }

  setMarking(on: boolean) {
    this.marking = on;
    if (!on) {
      this.hoverRef = null;
      this.canvas.style.cursor = "";
    }
    this.draw();
  }

  /** The layers of the trace segments among these items, top to bottom; empty if there are none. */
  trackLayers(uuids: string[]): string[] {
    const on = new Set(uuids.map((u) => this.trackLayer.get(u)));
    return (this.geom?.copper_layers ?? []).filter((l) => on.has(l));
  }

  /** Bounding box of a set of nets' tracks and pads. */
  netBounds(nets: string[]): number[] | null {
    if (!this.geom) return null;
    const ids = new Set(nets.map((n) => this.geom!.nets.indexOf(n)).filter((i) => i >= 0));
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    const add = (x: number, y: number) => {
      x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x); y1 = Math.max(y1, y);
    };
    for (const l of this.geom.copper_layers) {
      for (const t of this.geom.layers[l].tracks) if (ids.has(t.n)) for (let i = 0; i < t.p.length; i += 2) add(t.p[i], t.p[i + 1]);
      for (const p of this.geom.layers[l].pads) if (ids.has(p.n)) for (let i = 0; i < p.poly[0].length; i += 2) add(p.poly[0][i], p.poly[0][i + 1]);
    }
    return isFinite(x0) ? [x0, y0, x1, y1] : null;
  }

  /** Where these parts are; one that is not on the board is left out. */
  partBounds(refs: string[]): number[][] {
    return (this.geom?.footprints ?? []).filter((f) => f.bbox && refs.includes(f.ref)).map((f) => f.bbox!);
  }

  setFinding(f: Finding | null, zoom = false) {
    this.finding = f;
    this.netPaths = [];
    if (f && this.geom) {
      const ids = new Set(f.nets.map((n) => this.geom!.nets.indexOf(n)).filter((i) => i >= 0));
      for (const layer of this.geom.copper_layers) {
        for (const t of this.geom.layers[layer].tracks) {
          if (!ids.has(t.n)) continue;
          const p = new Path2D();
          p.moveTo(t.p[0], t.p[1]);
          for (let i = 2; i < t.p.length; i += 2) p.lineTo(t.p[i], t.p[i + 1]);
          this.netPaths.push({ layer, path: p, width: t.w });
        }
      }
    }
    if (zoom && f?.bbox) this.zoomTo(f.bbox);
    else this.draw();
  }

  /** What is highlighted now. */
  get shown(): Finding | null {
    return this.finding;
  }

  /** Where the view stands: the whole board, or a spot and its zoom. */
  camera(): { fitted: boolean; scale: number; ox: number; oy: number } {
    return { fitted: this.fitted, scale: this.scale, ox: this.ox, oy: this.oy };
  }

  /** Is all of this on the screen, and large enough to be seen? */
  sees(b: number[]): boolean {
    const w = this.canvas.clientWidth, h = this.canvas.clientHeight, x0 = b[0] * this.scale + this.ox, y0 = b[1] * this.scale + this.oy, x1 = b[2] * this.scale + this.ox, y1 = b[3] * this.scale + this.oy;
    return x0 >= 0 && y0 >= 0 && x1 <= w && y1 <= h && Math.max(x1 - x0, y1 - y0) >= Math.min(w, h) / 6;
  }

  look(c: ReturnType<BoardView["camera"]>) {
    if (c.fitted) return this.fit();
    Object.assign(this, c);
    this.draw();
  }

  private flight = 0;

  /** Do ``change``, then travel to where it put the view instead of jumping there. False if you took over on the way. */
  glide(change: () => void, ms: number): Promise<boolean> {
    this.stopFlight?.();
    const a = this.camera();
    change();
    const b = this.camera(), w = this.canvas.clientWidth / 2, h = this.canvas.clientHeight / 2;
    const still = a.scale === b.scale && a.ox === b.ox && a.oy === b.oy;
    if (still || document.hidden || matchMedia("(prefers-reduced-motion: reduce)").matches) return Promise.resolve(true);
    // the spot in the middle and the zoom go over evenly
    const mid = (c: typeof a) => [(w - c.ox) / c.scale, (h - c.oy) / c.scale];
    const [ma, mb] = [mid(a), mid(b)];
    const put = (k: number) => {
      const s = a.scale * Math.pow(b.scale / a.scale, k);
      const t = Math.abs(b.scale - a.scale) < 1e-6 ? k : (1 / s - 1 / a.scale) / (1 / b.scale - 1 / a.scale); // straight on screen while zooming
      this.scale = s;
      this.ox = w - (ma[0] + (mb[0] - ma[0]) * t) * s;
      this.oy = h - (ma[1] + (mb[1] - ma[1]) * t) * s;
    };
    put(0);
    this.fitted = false;
    this.draw(); // what is new shows before the view moves
    return new Promise((done) => {
      let t0 = 0, last = "";
      const key = () => `${this.scale} ${this.ox} ${this.oy}`;
      const end = (ok: boolean) => (this.stopFlight = null, clearTimeout(late), done(ok));
      const arrive = () => {
        cancelAnimationFrame(this.flight);
        Object.assign(this, b);
        this.draw();
        end(true);
      };
      const late = window.setTimeout(arrive, ms + 200); // a page behind others gets no frames
      this.stopFlight = () => (cancelAnimationFrame(this.flight), end(false));
      const step = (t: number) => {
        if (last && key() !== last) return end(false); // you, or something else, moved it
        t0 ||= t;
        const k = Math.min(1, (t - t0) / ms);
        if (k >= 1) return arrive();
        put(k * k * (3 - 2 * k));
        last = key();
        this.quickDraw();
        this.flight = requestAnimationFrame(step);
      };
      this.flight = requestAnimationFrame(() => (this.flight = requestAnimationFrame(step)));
    });
  }
  private stopFlight: (() => void) | null = null;

  fit() {
    const b = this.geom?.bounds;
    if (!b) return this.draw();
    this.zoomTo(b, 0.04);
    this.fitted = true;
  }

  zoomTo(b: [number, number, number, number] | number[], padFrac = 0.25) {
    const w = this.canvas.clientWidth;
    const h = this.canvas.clientHeight;
    if (!w || !h) return;
    const bw = Math.max(b[2] - b[0], 4);
    const bh = Math.max(b[3] - b[1], 4);
    const pad = 1 + padFrac * 2;
    this.fitted = false;
    this.scale = Math.min(w / (bw * pad), h / (bh * pad));
    const cx = (b[0] + b[2]) / 2;
    const cy = (b[1] + b[3]) / 2;
    this.ox = w / 2 - cx * this.scale;
    this.oy = h / 2 - cy * this.scale;
    this.draw();
  }

  private onWheel(e: WheelEvent) {
    e.preventDefault();
    this.stopFlight?.();
    const r = this.canvas.getBoundingClientRect();
    const mx = e.clientX - r.left;
    const my = e.clientY - r.top;
    // lines (mouse wheels) count as ~40 px; a pinch (ctrlKey) zooms harder per pixel
    const dy = e.deltaMode === 1 ? e.deltaY * 40 : e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY;
    const k = Math.exp(-Math.max(-200, Math.min(200, dy)) * (e.ctrlKey ? 0.022 : 0.0045));
    const ns = Math.min(400, Math.max(0.5, this.scale * k));
    this.ox = mx - ((mx - this.ox) * ns) / this.scale;
    this.oy = my - ((my - this.oy) * ns) / this.scale;
    this.scale = ns;
    this.fitted = false;
    this.quickDraw();
  }

  // While zooming or panning, the copper as last drawn is stretched and the marks are drawn anew on it;
  // once the gesture pauses the copper is drawn sharp, beside the page.
  private settle = 0;
  private moving = false;
  private early = false;

  private quickDraw() {
    clearTimeout(this.settle);
    this.settle = window.setTimeout(() => this.draw(), 80);
    this.moving = true;
    this.next();
  }

  private resize() {
    const dpr = window.devicePixelRatio || 1;
    const w = this.canvas.clientWidth, h = this.canvas.clientHeight;
    if (!w || !h) return;
    this.canvas.width = Math.round(w * dpr);
    this.canvas.height = Math.round(h * dpr);
    if (this.geom && this.fitted) this.fit();
    else if (this.size) {
      // the same spot in the middle, and the same zoom, unless the picture got much smaller or larger (it moves above the list in a narrow window)
      const [w0, h0] = this.size, by = Math.min(w / w0, h / h0), k = by > 0.8 && by < 1.25 ? 1 : by;
      this.ox = w / 2 - (w0 / 2 - this.ox) * k;
      this.oy = h / 2 - (h0 / 2 - this.oy) * k;
      this.scale *= k;
    }
    this.size = [w, h];
    this.draw();
  }

  private onPaint: (() => void)[] = [];

  draw() {
    clearTimeout(this.settle);
    this.moving = false;
    this.next();
    if (this.early) return;
    this.early = true;
    // the copper is asked for as soon as the click is dealt with, not only with the next frame
    queueMicrotask(() => ((this.early = false), this.geom && !this.moving && this.ask()));
  }

  private next() {
    this.frame ||= requestAnimationFrame(() => this.fullFrame());
  }

  onLight: (on: boolean) => void = () => {};
  private wasLight = false;

  private fullFrame() {
    this.frame = 0;
    if (this.light !== this.wasLight) this.onLight((this.wasLight = this.light));
    if (this.paint()) for (const f of this.onPaint.splice(0)) f();
  }

  /** Draw it sharp; true once that is on screen, false if the browser gave no frame in time. */
  painted(ms = 1000): Promise<boolean> {
    return new Promise((done) => {
      const late = window.setTimeout(() => done(false), ms);
      this.onPaint.push(() => (clearTimeout(late), done(true)));
      this.draw();
    });
  }

  // The copper put together: layers, vias and board edge, as dim as they are now. Marks go on top of a copy.
  private base = document.createElement("canvas");
  private baseKey = "";
  private baseCam: Cam | null = null;

  setTint(of: Record<number, string> | null) {
    this.tint = of;
    this.tintVias.clear();
    if (of)
      for (const v of this.geom?.vias ?? []) {
        const c = of[v.n] ?? OTHER.track;
        if (!this.tintVias.has(c)) this.tintVias.set(c, new Path2D());
        const p = this.tintVias.get(c)!;
        p.moveTo(v.at[0] + v.d / 2, v.at[1]);
        p.arc(v.at[0], v.at[1], v.d / 2, 0, Math.PI * 2);
      }
    this.draw();
  }

  /** On white, coloured by net? Not on the loop screen, while nudging, or with a plane in its pieces: those are drawn for dark. */
  get light(): boolean {
    return !!this.tint && !this.overlay && this.tool === "view" && !(this.pieces && this.active) && !this.marking && !this.showMarkers;
  }

  /** The layers, bottom to top; the vias; the names of the parts once there is room for them. */
  private composeLight(ctx: CanvasRenderingContext2D, cam: Cam, order: string[], sheets: Map<string, { bmp: ImageBitmap }>, dimmed: boolean) {
    const toBoard = () => ctx.setTransform(cam.s, 0, 0, cam.s, cam.x, cam.y);
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, cam.w, cam.h);
    const all = dimmed ? 0.45 : 1, front = this.active && order.includes(this.active) ? this.active : null;
    ctx.globalCompositeOperation = front ? "darken" : "source-over";
    [...order].reverse().forEach((l, depth) => {
      const sheet = sheets.get(l);
      if (!sheet) return;
      ctx.globalAlpha = all * (front ? (l === front ? 1 : HINT) : DEPTH[Math.min(depth, DEPTH.length - 1)]);
      ctx.drawImage(sheet.bmp, 0, 0);
    });
    ctx.globalCompositeOperation = "source-over";
    ctx.globalAlpha = all;
    toBoard();
    this.tintVias.forEach((p, c) => ((ctx.fillStyle = c), ctx.fill(p, "nonzero")));
    ctx.globalAlpha = 1;
    ctx.fillStyle = "#ffffff";
    ctx.fill(this.holes, "nonzero");
    ctx.strokeStyle = "#4b5563";
    ctx.lineWidth = Math.max(0.1, 1.2 * cam.px);
    ctx.stroke(this.outline);
    const top = order[order.length - 1], side = top === "F.Cu" ? "F" : top === "B.Cu" ? "B" : "";
    if (!side) return;
    const k = cam.s * cam.px; // device pixels in a CSS pixel
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.font = `600 ${10.5 * k}px ui-sans-serif, system-ui, sans-serif`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.lineJoin = "round";
    ctx.lineWidth = 2.5 * k;
    ctx.strokeStyle = "rgba(255,255,255,0.8)";
    ctx.fillStyle = "#1d3fd1";
    ctx.globalAlpha = dimmed ? 0.55 : 1;
    for (const f of this.geom!.footprints) {
      if (!f.bbox || !f.side.startsWith(side)) continue;
      const [x0, y0, x1, y1] = f.bbox;
      if (Math.max(x1 - x0, y1 - y0) * cam.s < 22 * k) continue;
      const x = ((x0 + x1) / 2) * cam.s + cam.x, y = ((y0 + y1) / 2) * cam.s + cam.y;
      if (x < 0 || y < 0 || x > cam.w || y > cam.h) continue;
      ctx.strokeText(f.ref, x, y);
      ctx.fillText(f.ref, x, y);
    }
    ctx.globalAlpha = 1;
    ctx.textAlign = "start";
  }

  private compose(order: string[]) {
    const sheets = this.copper.sheets;
    // a finding or the loop screen dims the copper; where pieces are shown is as their layer was drawn
    const dimmed = !!this.finding || !!this.overlay, pieces = sheets?.pieces ?? null;
    if (!sheets || sheets.rev !== this.copper.rev) return; // the board was saved: the last picture stays until the new one is there
    const key = [sheets.n, order.filter((l) => sheets.of.has(l)), this.active, dimmed, this.light].join("|");
    if (key === this.baseKey) return;
    this.baseKey = key;
    const cam = (this.baseCam = sheets.cam), b = this.base;
    if (b.width !== cam.w || b.height !== cam.h) (b.width = cam.w), (b.height = cam.h);
    const ctx = b.getContext("2d")!;
    const px = cam.px;
    if (this.light) return this.composeLight(ctx, cam, order, sheets.of, dimmed);
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = BG;
    ctx.fillRect(0, 0, b.width, b.height);
    const toBoard = () => ctx.setTransform(cam.s, 0, 0, cam.s, cam.x, cam.y);
    toBoard();
    ctx.fillStyle = SUBSTRATE;
    ctx.fill(this.outline, "evenodd");
    for (const layer of order) {
      const sheet = sheets.of.get(layer);
      if (!sheet) continue;
      const inPieces = layer === pieces;
      const focus = !this.active || this.active === layer;
      const top = layer === order[order.length - 1];
      ctx.save();
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.globalAlpha = (this.active ? (focus ? 1 : 0.16) : top ? 0.95 : 0.55) * (dimmed ? 0.55 : 1);
      if (pieces) {
        // the pieces keep their colours, even behind a finding; the other layers are a grey hint
        ctx.globalAlpha = inPieces ? 0.9 : 0.1;
        if (!inPieces) ctx.filter = "grayscale(1)";
      } else if (dimmed) ctx.filter = "saturate(0.35) brightness(0.8)";
      ctx.drawImage(sheet.bmp, 0, 0);
      ctx.restore();
    }
    toBoard();
    ctx.globalAlpha = dimmed || pieces ? 0.45 : 0.95;
    ctx.fillStyle = "#c3c9d1";
    ctx.fill(this.vias, "nonzero");
    ctx.globalAlpha = 1;
    ctx.fillStyle = BG;
    ctx.fill(this.holes, "nonzero");
    ctx.strokeStyle = "#cbbf86";
    ctx.lineWidth = Math.max(0.12, 1.2 * px);
    ctx.stroke(this.outline);
  }

  /** The layers to show, bottom to top with the focused one last, and where. */
  private wanted(): { order: string[]; cam: Cam } {
    const order = [...this.geom!.copper_layers].reverse().filter((l) => this.visible.has(l));
    if (this.active && order.includes(this.active)) {
      order.splice(order.indexOf(this.active), 1);
      order.push(this.active);
    }
    const dpr = window.devicePixelRatio || 1;
    return { order, cam: { s: this.scale * dpr, x: this.ox * dpr, y: this.oy * dpr, w: this.canvas.width, h: this.canvas.height, px: 1 / this.scale } };
  }

  private ask(): boolean {
    const tint = this.light ? this.tint : null;
    if (tint !== this.tintSent) this.copper.setTint((this.tintSent = tint));
    const { order, cam } = this.wanted();
    return this.copper.ask(order, cam, this.showZones, this.pieces && this.active ? this.active : null, !!tint && !(this.active && order.includes(this.active)));
  }

  /** False while the copper under the marks is not sharp yet: it is on its way then, and this is called again. */
  private paint(): boolean {
    const ctx = this.ctx;
    const dpr = window.devicePixelRatio || 1;
    const W = this.canvas.width, H = this.canvas.height;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    const light = this.light;
    ctx.fillStyle = light ? "#ffffff" : BG;
    ctx.fillRect(0, 0, W, H);
    if (!this.geom) return true;
    this.labels = [];
    const s = this.scale * dpr;
    const toBoard = () => ctx.setTransform(s, 0, 0, s, this.ox * dpr, this.oy * dpr);
    const px = 1 / this.scale; // one CSS pixel in mm

    const { order, cam } = this.wanted();
    const sharp = !this.moving && this.ask();
    this.compose(order);
    const from = this.baseCam;
    if (from) {
      const r = s / from.s;
      ctx.setTransform(r, 0, 0, r, cam.x - from.x * r, cam.y - from.y * r);
      ctx.drawImage(this.base, 0, 0);
    }
    toBoard();
    ctx.globalAlpha = 1;

    if (this.pieces) this.paintPieceMarks(px);
    if (this.finding) this.paintFinding(this.finding, px);
    if (this.overlay) {
      toBoard();
      ctx.save();
      this.overlay.paint(ctx, px);
      ctx.restore();
      this.labels.push(...this.overlay.labels());
    }
    if (this.ghosts.length || this.ghostTracks.length || this.trims.length) {
      toBoard();
      this.paintTrims(px);
      this.paintGhosts(px);
    }
    if (this.moveDiffs.length || this.moveHit) {
      toBoard();
      this.paintMoves(px);
    }
    this.paintLabels();
    if (this.markers.length && (this.marking || this.showMarkers)) this.paintMarkers(px);
    return sharp;
  }

  /** Text last, above all copper and previews: a badge offset from its point, with a leader. */
  private paintLabels() {
    if (!this.labels.length) return;
    const ctx = this.ctx;
    const dpr = window.devicePixelRatio || 1;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.font = "600 11.5px ui-sans-serif, system-ui, -apple-system, sans-serif";
    ctx.textBaseline = "middle";
    const placed: number[][] = [];
    for (const l of this.labels) {
      const ax = l.x * this.scale + this.ox;
      const ay = l.y * this.scale + this.oy;
      const w = ctx.measureText(l.text).width + 14;
      const h = 20;
      let x = ax + 16, y = ay - 26;
      if (l.away) {
        x = ax + l.away[0] * 26 - (l.away[0] < -0.3 ? w : l.away[0] < 0.3 ? w / 2 : 0);
        y = ay + l.away[1] * 26 - h / 2;
        x = Math.max(8, x);
      }
      if (x + w > this.canvas.clientWidth - 8) x = ax - 16 - w;
      if (y < 8) y = ay + 10;
      // step down past badges already placed
      for (let i = 0; i < 8 && placed.some((b) => x < b[2] && x + w > b[0] && y < b[3] && y + h > b[1]); i++) y += h + 4;
      placed.push([x, y, x + w, y + h]);
      ctx.strokeStyle = l.col;
      ctx.globalAlpha = 0.8;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(ax, ay);
      ctx.lineTo(Math.max(x, Math.min(x + w, ax)), y + h / 2);
      ctx.stroke();
      ctx.globalAlpha = 1;
      ctx.beginPath();
      ctx.arc(ax, ay, 2.5, 0, Math.PI * 2);
      ctx.fillStyle = l.col;
      ctx.fill();
      ctx.fillStyle = "rgba(11,14,18,0.94)";
      ctx.beginPath();
      ctx.roundRect(x, y, w, h, 5);
      ctx.fill();
      ctx.strokeStyle = l.col;
      ctx.globalAlpha = 0.55;
      ctx.stroke();
      ctx.globalAlpha = 1;
      ctx.fillStyle = "#eef1f5";
      ctx.fillText(l.text, x + 7, y + h / 2 + 0.5);
    }
  }

  showMarkers = false;

  /** Proposed vias: accepted ones (solid) and the selected finding's preview (dashed). */
  ghosts: { at: [number, number]; size: number; drill: number; accepted: boolean; note?: string }[] = [];

  /** Proposed short tracks (pad to new via). */
  ghostTracks: { start: [number, number]; end: [number, number]; width: number; accepted: boolean }[] = [];
  /** Zone trims: the copper that goes (hatched red) and the new outline (green). */
  trims: { fill: [number, number][]; removed: [number, number][][]; outline: [number, number][]; accepted: boolean }[] = [];

  setGhosts(g: BoardView["ghosts"], tracks: BoardView["ghostTracks"] = [], trims: BoardView["trims"] = []) {
    this.ghosts = g;
    this.ghostTracks = tracks;
    this.trims = trims;
    this.draw();
  }

  private ring(path: Path2D, pts: [number, number][]) {
    pts.forEach(([x, y], i) => (i ? path.lineTo(x, y) : path.moveTo(x, y)));
    path.closePath();
  }

  private paintTrims(px: number) {
    const ctx = this.ctx;
    for (const t of this.trims) {
      const gone = new Path2D();
      for (const r of t.removed) this.ring(gone, r);
      // blank out the copper that goes, then hatch it red so it reads as "removed"
      ctx.globalAlpha = 0.8;
      ctx.fillStyle = "#0e1116";
      ctx.fill(gone, "evenodd");
      ctx.save();
      ctx.clip(gone, "evenodd");
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (const r of t.removed) for (const [x, y] of r) { x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x); y1 = Math.max(y1, y); }
      const step = Math.max(0.25, 7 * px);
      const hatch = new Path2D();
      for (let c = x0 - (y1 - y0); c < x1; c += step) {
        hatch.moveTo(c, y0);
        hatch.lineTo(c + (y1 - y0), y1);
      }
      ctx.globalAlpha = 0.9;
      ctx.strokeStyle = "#ff6b6b";
      ctx.lineWidth = 1.2 * px;
      ctx.stroke(hatch);
      ctx.restore();
      ctx.globalAlpha = 1;
      ctx.strokeStyle = "#ff6b6b";
      ctx.lineWidth = 1 * px;
      ctx.stroke(gone);
      // the copper that stays, then the new outline
      const keep = new Path2D();
      this.ring(keep, t.fill);
      ctx.globalAlpha = 0.25;
      ctx.fillStyle = "#4fe0a0";
      ctx.fill(keep);
      ctx.globalAlpha = 1;
      const out = new Path2D();
      this.ring(out, t.outline);
      ctx.strokeStyle = "#4fe0a0";
      ctx.lineWidth = 1.8 * px;
      ctx.setLineDash(t.accepted ? [] : [4 * px, 3 * px]);
      ctx.stroke(out);
      ctx.setLineDash([]);
    }
    for (const t of this.ghostTracks) {
      ctx.globalAlpha = t.accepted ? 0.9 : 0.65;
      ctx.strokeStyle = "#4fe0a0";
      ctx.lineCap = "round";
      ctx.lineWidth = t.width;
      ctx.beginPath();
      ctx.moveTo(t.start[0], t.start[1]);
      ctx.lineTo(t.end[0], t.end[1]);
      ctx.stroke();
      ctx.lineCap = "butt";
      ctx.globalAlpha = 1;
    }
  }

  private paintGhosts(px: number) {
    const ctx = this.ctx;
    for (const g of this.ghosts) {
      const ring = new Path2D();
      ring.arc(g.at[0], g.at[1], g.size / 2, 0, Math.PI * 2);
      const hole = new Path2D();
      hole.arc(g.at[0], g.at[1], g.drill / 2, 0, Math.PI * 2);
      ctx.globalAlpha = g.accepted ? 0.85 : 0.55;
      ctx.fillStyle = "#4fe0a0";
      ctx.fill(ring);
      ctx.globalAlpha = 1;
      ctx.fillStyle = "#0e1116";
      ctx.fill(hole);
      const halo = new Path2D();
      halo.arc(g.at[0], g.at[1], g.size / 2 + 4 * px, 0, Math.PI * 2);
      ctx.strokeStyle = g.note ? "#f1cf8a" : "#4fe0a0";
      ctx.lineWidth = 1.5 * px;
      ctx.setLineDash(g.accepted ? [] : [3 * px, 2 * px]);
      ctx.stroke(halo);
      ctx.setLineDash([]);
    }
  }

  private paintMarkers(px: number) {
    const ctx = this.ctx;
    const d0 = window.devicePixelRatio || 1;
    ctx.setTransform(this.scale * d0, 0, 0, this.scale * d0, this.ox * d0, this.oy * d0);
    const labels: { x: number; y: number; text: string; col: string }[] = [];
    for (const c of this.markers) {
      const col = MARK_COLORS[c.kind] ?? "#ccc";
      const hot = c.ref === this.hoverRef;
      ctx.strokeStyle = col;
      ctx.fillStyle = col;
      ctx.lineWidth = (hot ? 3 : c.confirmed ? 2 : 1.5) * px;
      ctx.setLineDash(c.confirmed ? [] : [3 * px, 2.5 * px]);
      ctx.globalAlpha = hot ? 1 : 0.9;
      for (const [x, y] of c.pads) {
        const p = new Path2D();
        p.arc(x, y, (hot ? 9 : 6) * px, 0, Math.PI * 2);
        ctx.stroke(p);
        if (c.confirmed) {
          ctx.globalAlpha = 0.25;
          ctx.fill(p);
          ctx.globalAlpha = hot ? 1 : 0.9;
        }
      }
      if (c.pads.length) {
        const xs = c.pads.map((q) => q[0]);
        const ys = c.pads.map((q) => q[1]);
        const label = hot && this.marking ? `${c.ref} → ${this.markTool.replace(/_/g, " ")}` : c.ref;
        labels.push({ x: Math.max(...xs), y: Math.min(...ys), text: label, col });
      }
    }
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;
    const dpr = window.devicePixelRatio || 1;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.font = "600 12px ui-sans-serif, system-ui, -apple-system, sans-serif";
    ctx.textBaseline = "middle";
    for (const l of labels) {
      const x = l.x * this.scale + this.ox + 10;
      const y = l.y * this.scale + this.oy - 10;
      const w = ctx.measureText(l.text).width + 10;
      ctx.fillStyle = "rgba(14,17,22,0.88)";
      ctx.fillRect(x - 5, y - 10, w, 20);
      ctx.fillStyle = l.col;
      ctx.fillText(l.text, x, y);
    }
  }

  private paintFinding(f: Finding, px: number) {
    const look = this.light ? STYLE_LIGHT : STYLE;
    const ctx = this.ctx;
    // the nets involved, at full strength in their layer colour
    ctx.lineCap = "round";
    for (const np of this.netPaths) {
      if (!this.visible.has(np.layer)) continue;
      ctx.strokeStyle = this.light ? "#3b4252" : layerColor(np.layer);
      ctx.globalAlpha = 1;
      ctx.lineWidth = Math.max(np.width, 2 * px);
      ctx.stroke(np.path);
    }
    // a loop is not drawn along the copper: said once, beside its length
    let said = f.check !== "hot_loop";
    const straight = (t: string) => (said || !/ mm\b/.test(t) ? t : ((said = true), `${t}, straight between pads`));
    const order: Shape["style"][] = ["context", "problem", "fix", "measure"];
    for (const style of order) {
      for (const sh of f.shapes) {
        if (sh.style !== style) continue;
        if (sh.layer && !this.visible.has(sh.layer)) continue;
        const col = look[style];
        ctx.strokeStyle = col;
        ctx.fillStyle = col;
        ctx.setLineDash([]);
        ctx.globalAlpha = style === "context" ? 0.7 : 1;
        if (sh.type === "line") {
          const p = new Path2D();
          sh.coords.forEach((c: number[], i: number) => (i ? p.lineTo(c[0], c[1]) : p.moveTo(c[0], c[1])));
          if (style === "measure") {
            ctx.setLineDash([6 * px, 4 * px]);
            ctx.lineWidth = 1.5 * px;
          } else {
            ctx.lineWidth = Math.max(sh.width, style === "problem" ? 3.5 * px : 2 * px);
          }
          if (style === "problem") {
            // a dark casing keeps the red readable over any copper colour
            const w = ctx.lineWidth;
            ctx.strokeStyle = this.light ? "#ffffff" : BG;
            ctx.lineWidth = w + 3 * px;
            ctx.stroke(p);
            ctx.strokeStyle = col;
            ctx.lineWidth = w;
          }
          const core = ctx.lineWidth;
          if (style === "context" && sh.layer) ctx.lineWidth = core + 3 * px;
          ctx.stroke(p);
          if (style === "context" && sh.layer) {
            // yellow at the edges only: inside, the trace keeps the colour of its layer
            ctx.globalAlpha = 1;
            ctx.strokeStyle = this.light ? "#3b4252" : layerColor(sh.layer);
            ctx.lineWidth = core;
            ctx.stroke(p);
          }
          if (sh.text) {
            const m = sh.coords[Math.floor(sh.coords.length / 2)];
            const a = sh.coords[0];
            this.labels.push({ x: (a[0] + m[0]) / 2, y: (a[1] + m[1]) / 2, text: straight(sh.text), col: look[style] });
          }
        } else if (sh.type === "polygon") {
          const p = new Path2D();
          for (const ring of sh.coords) pairsPath(p, ring);
          // big areas (a whole poorly-stitched plane) are washed in lightly, so the board stays readable
          let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
          for (const ring of sh.coords) for (const [x, y] of ring) { x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x); y1 = Math.max(y1, y); }
          const big = (x1 - x0) * (y1 - y0) > 400;
          ctx.globalAlpha = (style === "measure" ? 0.12 : style === "context" ? 0.2 : 0.4) * (big ? 0.45 : 1);
          if (sh.hatch) {
            // hatched: copper that goes must not look like copper that comes
            ctx.save();
            ctx.clip(p, "evenodd");
            ctx.globalAlpha = 0.8;
            ctx.lineWidth = 1.5 * px;
            const gap = Math.max(9 * px, (x1 - x0 + y1 - y0) / 400), h = y1 - y0;
            ctx.beginPath();
            for (let x = x0; x < x1 + h; x += gap) ctx.moveTo(x, y0), ctx.lineTo(x - h, y1);
            ctx.stroke();
            ctx.restore();
          } else ctx.fill(p, "evenodd");
          ctx.globalAlpha = (style === "context" ? 0.6 : 1) * (big ? 0.5 : 1);
          ctx.lineWidth = (big ? 0.8 : 1.5) * px;
          if (style === "measure") ctx.setLineDash([5 * px, 4 * px]);
          ctx.stroke(p);
        } else if (sh.type === "circle" && sh.also) {
          circle(ctx, sh.coords, 6 * px);
          ctx.globalAlpha = 1;
          ctx.fillStyle = look.problem;
          ctx.fill();
        } else if (sh.type === "circle") {
          const p = new Path2D();
          p.arc(sh.coords[0], sh.coords[1], sh.width, 0, Math.PI * 2);
          if (style === "fix") ctx.setLineDash([4 * px, 3 * px]);
          if (style === "problem") {
            ctx.globalAlpha = 0.1;
            ctx.fill(p);
            ctx.globalAlpha = 1;
          }
          ctx.lineWidth = 1.5 * px;
          ctx.stroke(p);
        } else if (sh.type === "label") {
          this.labels.push({ x: sh.coords[0], y: sh.coords[1], text: straight(sh.text), col: look[style] });
        }
      }
    }
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;
  }
}

function circle(ctx: CanvasRenderingContext2D, at: number[], r: number) {
  ctx.beginPath();
  ctx.arc(at[0], at[1], r, 0, Math.PI * 2);
}

/** A via in a move diff: its ring, its hole, and a coloured edge. */
function viaMark(ctx: CanvasRenderingContext2D, at: number[], size: number, edge: string, fill: string, px: number, drill = size * 0.6) {
  circle(ctx, at, size / 2 + 2 * px);
  ctx.fillStyle = edge;
  ctx.fill();
  circle(ctx, at, size / 2);
  ctx.fillStyle = fill;
  ctx.fill();
  circle(ctx, at, drill / 2);
  ctx.fillStyle = "#0b0e12";
  ctx.fill();
}
