// Release 5: drag a trace or plane edge; the snapped diff goes into the batch.
import { moveApi, type DroppedMove, type PlaneRow, type Hit, type MoveOut } from "./api";
import { inUse, setHtml, shortcutsOff } from "./live";
import type { BoardView } from "./render";
import { ruleTags, ruleNotes } from "./fab";

type Tool = BoardView["tool"];

const TOOLS: { tool: Tool; label: string; key: string; title: string }[] = [
  { tool: "view", label: "View", key: "Esc", title: "Pan and zoom; tools off" },
  { tool: "move", label: "Nudge trace", key: "m", title: "Drag a trace sideways, or pull a plane edge back" },
];

export interface MovesHost {
  view: BoardView;
  toast: (msg: string, kind?: "info" | "error") => void;
  esc: (s: string) => string;
  canReload: () => boolean;
  kicadHasItOpen: () => boolean;
  boardName: () => string;
  layers: () => string[];
  /** Approved moves changed: they go into the batch. */
  onChange: () => void;
  openBatch: () => void;
  cannotCheck: () => string; // why no move can be checked on this board; "" if it can
  fabName: () => string; // of the fab picked in Setup, or ""
  reroute: (uuid: string, ripUp: boolean) => void; // hand a trace segment to KiCad to reroute
}

export class Moves {
  private moves: MoveOut[] = [];
  private hit: Hit | null = null;
  private hoverSeq = 0;
  private busy = "";
  private lastHover = 0;
  private hoverLater = 0;
  private dragSeq = 0;
  push = localStorage.getItem("emc.push") !== "0"; // push other nets' traces aside
  private previewBusy = false;
  private previewNext: [[number, number], [number, number]] | null = null;

  constructor(private host: MovesHost, private el: HTMLElement) {
    const v = host.view;
    v.onMoveHover = (at) => this.hover(at);
    v.onMoveStart = () => {
      this.dragSeq++;
      clearTimeout(this.hoverLater);
    };
    v.onMoveDrag = (grab, cur) => this.livePreview(grab, cur);
    v.onMoveDrop = (grab, drop) => this.drop(grab, drop);
    window.addEventListener("keydown", (e) => this.key(e), true);
  }

  version = -1; // of the queue, as the server counts it
  dropped: DroppedMove[] = []; // moves a save made impossible, until you have seen them

  /** Read the queue from the server; the page is only touched if something in it changed. */
  async load() {
    try {
      const r = await moveApi.list();
      const same = JSON.stringify([r.moves, r.dropped]) === JSON.stringify([this.moves, this.dropped]);
      this.moves = r.moves;
      this.dropped = r.dropped;
      this.version = r.version;
      if (same) return this.poll();
    } catch {
      return this.poll(); // no board yet, or the server is away: what is shown stays, and is asked for again
    }
    this.sync();
  }

  /** Another board is shown: nothing here belongs to it. */
  clear() {
    this.moves = [];
    this.dropped = [];
    this.version = -1;
    this.forgetHit();
    this.sync();
  }

  /** The copper was read again: a trace under the pointer may be somewhere else. */
  forgetHit() {
    this.hit = null;
    this.nudgeHit = null;
    this.nudgeUuids.clear();
    this.host.view.moveHit = null;
  }

  get tool(): Tool {
    return this.host.view.tool;
  }

  setTool(t: Tool) {
    if (t === "move" && this.host.cannotCheck()) return this.host.toast(`Moves are off: ${this.host.cannotCheck()}`, "error");
    this.host.view.setTool(t);
    this.hit = null;
    this.render();
  }

  /** Every move dropped so far: they wait in the batch. */
  get approved(): MoveOut[] {
    return this.moves;
  }

  async reject(id: string) {
    await this.undo(id);
  }

  private pollTimer = 0;

  /** While KiCad's DRC is checking a move, ask every second. */
  private poll() {
    if (!this.moves.some((m) => m.drc === "pending") || this.pollTimer) return;
    this.pollTimer = window.setTimeout(() => {
      this.pollTimer = 0;
      void this.load();
    }, 1000);
  }

  private sync() {
    this.poll();
    this.host.onChange();
    const v = this.host.view;
    v.moveDiffs = this.moves.map((m) => ({
      kind: m.kind,
      before: m.before,
      after: m.after,
      width: m.width,
      status: m.status,
      removed: m.zone?.removed,
      cuts: (m.fill_cuts || []).flatMap((c) => c.removed),
      beforeW: m.before_w,
      afterW: m.after_w,
      layer: m.layer,
      viaFrom: m.via_from ?? undefined,
      viaTo: m.via_to ?? undefined,
      viaSize: m.via_size,
      newVias: m.new_vias,
      // a move that leaves a fast net more over a plane gap is drawn amber, not green
      worse: (m.plane || []).reduce((d, p) => d + (p.warned ? (p.after ?? 0) - (p.before ?? 0) : 0), 0) > 0.05,
    }));
    v.draw();
    this.render();
  }

  private lastAt: [number, number] | null = null;

  private async hover(at: [number, number]) {
    this.lastAt = at;
    const now = performance.now();
    clearTimeout(this.hoverLater);
    if (now - this.lastHover < 60) return void (this.hoverLater = window.setTimeout(() => this.tool === "move" && this.lastAt && this.hover(this.lastAt), 60 - (now - this.lastHover))); // where the pointer comes to rest counts
    this.lastHover = now;
    const seq = ++this.hoverSeq;
    const tol = Math.max(0.15, 8 / this.host.view.scale);
    try {
      const { hit } = await moveApi.pick(at, this.host.layers(), tol);
      if (seq !== this.hoverSeq || this.tool !== "move") return;
      this.hit = hit;
      // hovering something else ends the nudge chain; the trace being nudged (or its new run) keeps it
      if (hit && !this.nudgeUuids.has(hit.uuid)) {
        this.nudgeHit = null;
        this.nudgeUuids.clear();
      }
      this.host.view.moveHit = hit ? { kind: hit.kind, pts: hit.pts, width: hit.width } : null;
      this.host.view.canvas.style.cursor = hit ? "grab" : "default";
      this.host.view.draw();
    } catch {
      /* ignore */
    }
  }

  /** Ask for the snapped shape while dragging: one request in flight, the latest position next. */
  private async livePreview(grab: [number, number], cur: [number, number]) {
    if (!this.hit || (this.hit.kind !== "track" && this.hit.kind !== "via")) return;
    if (this.previewBusy) {
      this.previewNext = [grab, cur];
      return;
    }
    this.previewBusy = true;
    const seq = this.dragSeq;
    try {
      const r = await moveApi.preview(this.hit, grab, cur, this.push);
      if (seq === this.dragSeq && this.host.view.moveHit) {
        this.host.view.dragPreview = r;
        this.host.view.draw();
        const live = document.getElementById("hud");
        if (live && this.tool === "move") live.hidden = false;
        if (live)
          live.innerHTML = !r.ok
            ? `<span class="warn-text">${esc(r.reason || "no legal spot")}</span>`
            : this.hit.kind === "via"
              ? `<span>${esc(r.note || "")}</span>`
              : planeHtml(r.plane || [], true);
      }
    } catch {
      /* keep the last preview */
    }
    this.previewBusy = false;
    const next = this.previewNext;
    this.previewNext = null;
    if (next && seq === this.dragSeq) this.livePreview(next[0], next[1]);
  }

  private async drop(grab: [number, number], drop: [number, number]) {
    this.dragSeq++;
    this.previewNext = null;
    let hit = this.hit;
    if (!hit) {
      const tol = Math.max(0.15, 8 / this.host.view.scale);
      hit = (await moveApi.pick(grab, this.host.layers(), tol)).hit;
      if (!hit) return;
    }
    if (Math.hypot(drop[0] - grab[0], drop[1] - grab[1]) < 0.02) return;
    this.busy = "Snapping…";
    this.render();
    try {
      const r = await moveApi.plan(hit, grab, drop, this.push);
      this.moves = r.moves;
    } catch (e) {
      this.host.toast(String((e as Error).message ?? e), "error");
    }
    this.busy = "";
    this.hit = null;
    this.host.view.moveHit = null;
    this.sync();
  }

  // ---- arrow-key nudges: small moves without dragging ----------------------------------------
  private nudgeHit: Hit | null = null;
  private nudgeUuids = new Set<string>(); // the segments this nudge chain has followed
  private nudgeQueued: [number, number] = [0, 0];
  private nudging = false;

  private async nudge(dx: number, dy: number) {
    // the hovered trace, or the one being nudged (followed across its own moves)
    let hit = this.nudgeHit ?? this.hit;
    if (!hit && this.lastAt) {
      // the hover pick may not have come back yet: pick under the pointer now
      try {
        hit = (await moveApi.pick(this.lastAt, this.host.layers(), Math.max(0.15, 8 / this.host.view.scale))).hit;
        this.hit = hit;
      } catch {
        hit = null;
      }
    }
    if (hit && hit.kind === "via") {
      // a via moves straight in the arrow's direction
      this.nudgeHit = hit;
      this.nudgeUuids.add(hit.uuid);
      this.nudgeQueued = [this.nudgeQueued[0] + dx, this.nudgeQueued[1] + dy];
      if (!this.nudging) void this.sendNudge();
      return;
    }
    if (!hit || hit.kind !== "track") {
      this.host.toast("Point at a trace or via, then use the arrow keys to nudge it.");
      return;
    }
    // each press moves the full step straight across the trace, in the arrow's direction, so a
    // diagonal trace moves 0.05 mm too (not just the arrow's share across it)
    const p = hit.pts;
    const tx = p[p.length - 1][0] - p[0][0], ty = p[p.length - 1][1] - p[0][1];
    const L = Math.hypot(tx, ty) || 1;
    const step = Math.hypot(dx, dy);
    const across = (dx * -ty + dy * tx) / L;
    if (Math.abs(across) < 0.25 * step) {
      this.host.toast("That arrow runs along the trace; use one across it.");
      return;
    }
    const k = (Math.sign(across) * step) / L;
    dx = -ty * k;
    dy = tx * k;
    this.nudgeHit = hit;
    this.nudgeUuids.add(hit.uuid);
    this.nudgeQueued = [this.nudgeQueued[0] + dx, this.nudgeQueued[1] + dy];
    if (!this.nudging) void this.sendNudge();
  }

  private async sendNudge() {
    const hit = this.nudgeHit!;
    const [dx, dy] = this.nudgeQueued;
    this.nudgeQueued = [0, 0];
    if (Math.hypot(dx, dy) < 1e-6) return;
    if (hit.kind === "via") return this.sendViaNudge(hit, dx, dy);
    const p = hit.pts;
    const grab: [number, number] = [(p[0][0] + p[p.length - 1][0]) / 2, (p[0][1] + p[p.length - 1][1]) / 2];
    // only the part across the trace counts: a trace slides sideways
    const tx = p[p.length - 1][0] - p[0][0], ty = p[p.length - 1][1] - p[0][1];
    const L = Math.hypot(tx, ty) || 1;
    const across = (dx * -ty + dy * tx) / L;
    if (Math.abs(across) < 1e-6) {
      this.host.toast("That arrow runs along the trace; use one across it.");
      return;
    }
    const drop: [number, number] = [grab[0] + (-ty / L) * across, grab[1] + (tx / L) * across];
    this.nudging = true;
    this.busy = "Nudging…";
    this.render();
    try {
      const r = await moveApi.plan(hit, grab, drop, this.push);
      this.moves = r.moves;
      // follow the run: after a move, the hovered segment may now be a jog, and the run a new
      // segment. Pick again on the moved copper nearest where this nudge was aimed.
      let best: [number, number[], number[]] | null = null;
      for (const m of r.moves) {
        if (m.kind !== "track" || m.layer !== hit.layer) continue;
        for (const line of m.after) {
          for (let i = 0; i + 1 < line.length; i++) {
            const d = segDist(drop, line[i], line[i + 1]);
            if (!best || d < best[0]) best = [d, line[i], line[i + 1]];
          }
        }
      }
      if (best && best[0] < 1.5) {
        const mid: [number, number] = [(best[1][0] + best[2][0]) / 2, (best[1][1] + best[2][1]) / 2];
        const again = (await moveApi.pick(mid, [hit.layer], 0.05)).hit;
        if (again && again.kind === "track" && again.net === hit.net) {
          this.nudgeHit = again;
          this.nudgeUuids.add(again.uuid);
        }
        const snapped = best[0]; // across the trace; how far along it the new run's middle lies says nothing
        if (snapped > 0.03) this.host.toast(`Snapped ${snapped.toFixed(2)} mm from the nudge: the nearest spot where it fits (a jog needs room).`);
      }
    } catch (e) {
      this.host.toast(String((e as Error).message ?? e), "error");
    }
    this.busy = "";
    this.nudging = false;
    this.sync();
    if (Math.hypot(...this.nudgeQueued) > 1e-6) void this.sendNudge();
  }

  private async sendViaNudge(hit: Hit, dx: number, dy: number) {
    const at = hit.at ?? (hit.pts[0] as [number, number]);
    this.nudging = true;
    this.busy = "Nudging…";
    this.render();
    try {
      const r = await moveApi.plan(hit, at, [at[0] + dx, at[1] + dy], false);
      this.moves = r.moves;
      // keep nudging the same via, from where it is now
      const m = r.moves.find((x) => x.kind === "via" && x.via_uuid === hit.uuid);
      if (m?.via_to) {
        const to = m.via_to;
        this.nudgeHit = { ...hit, at: [to[0], to[1]], pts: [[to[0], to[1]], [to[0], to[1]]] };
        const asked = Math.hypot(dx, dy);
        const got = Math.hypot(to[0] - at[0], to[1] - at[1]);
        if (Math.abs(got - asked) > 0.03) this.host.toast(`Moved ${got.toFixed(2)} mm: the nearest legal spot.`);
      }
    } catch (e) {
      this.host.toast(String((e as Error).message ?? e), "error");
    }
    this.busy = "";
    this.nudging = false;
    this.sync();
    if (Math.hypot(...this.nudgeQueued) > 1e-6) void this.sendNudge();
  }

  setPush(on: boolean) {
    this.push = on;
    localStorage.setItem("emc.push", on ? "1" : "0");
    this.render();
  }

  private async undo(id: string) {
    try {
      this.moves = (await moveApi.decide(id, "reject")).moves;
    } catch (e) {
      this.host.toast(String((e as Error).message ?? e), "error");
      return this.load();
    }
    this.sync();
  }

  private key(e: KeyboardEvent) {
    if (shortcutsOff(e)) return;
    // the setup review and the batch screen have their own keys
    if (!document.getElementById("setupView")!.hidden || !document.getElementById("loopView")!.hidden) return;
    const undoKey = e.key === "u" || ((e.metaKey || e.ctrlKey) && !e.shiftKey && e.key.toLowerCase() === "z");
    if (undoKey && this.moves.length && !this.busy) {
      e.preventDefault();
      e.stopImmediatePropagation();
      this.undo(this.moves[this.moves.length - 1].id); // u or Cmd/Ctrl+Z: undo the last move
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const t = TOOLS.find((x) => x.key === e.key && x.key !== "Esc");
    let handled = true;
    if (t) this.setTool(this.tool === t.tool ? "view" : t.tool);
    else if (e.key === "Escape" && this.tool !== "view") this.setTool("view");
    else if (this.tool === "move" && e.key.startsWith("Arrow")) {
      e.preventDefault();
      e.stopPropagation();
      const step = e.shiftKey ? 0.25 : 0.05;
      const d = { ArrowUp: [0, -step], ArrowDown: [0, step], ArrowLeft: [-step, 0], ArrowRight: [step, 0] }[e.key];
      if (d) this.nudge(d[0], d[1]);
    } else if (this.tool === "move" && (e.key === "r" || e.key === "t") && this.hit?.kind === "track") {
      // r / t on the trace under the cursor: reroute it in KiCad (t also takes it up); with no trace
      // under the cursor the keys fall through to the open finding
      this.host.reroute(this.hit.uuid, e.key === "t");
    } else if (this.tool === "move" && e.key === "p") {
      this.setPush(!this.push);
    } else handled = false;
    if (handled) {
      e.preventDefault();
      e.stopImmediatePropagation();
    }
  }

  render() {
    const esc = this.host.esc;
    const rail = document.getElementById("toolRail")!;
    const railNew = setHtml(rail, TOOLS.map(
      (t) => `<button class="rt ${this.tool === t.tool ? "on" : ""} tool-${t.tool}" data-tool="${t.tool}" ${t.tool === "move" && this.host.cannotCheck() ? "disabled" : ""} title="${esc(t.tool === "move" && this.host.cannotCheck() ? `Off: ${this.host.cannotCheck()}` : `${t.title} (${t.key})`)}"><span>${t.label}</span><kbd>${t.key}</kbd></button>`,
    ).join(""));
    if (railNew) rail.querySelectorAll<HTMLButtonElement>("[data-tool]").forEach((b) => b.addEventListener("click", () => this.setTool(b.dataset.tool as Tool)));
    const hud = document.getElementById("hud")!;
    const lastMove = this.moves[this.moves.length - 1];
    hud.hidden = this.tool !== "move";
    if (!hud.hidden)
      hud.innerHTML = lastMove
        ? lastMove.kind === "via"
          ? `<span>${esc(lastMove.note)}</span>`
          : `${planeHtml(lastMove.plane || [], true)} <span class="muted">· ${esc(lastMove.note)}</span>`
        : '<span class="muted">Drag or nudge a trace: its plane-gap effect shows here.</span>';
    document.querySelector(".viewport")?.classList.toggle("tooling", this.tool !== "view");
    const hint =
      this.tool === "move"
        ? "Drag a trace, via or plane edge; a moved signal via gets a ground via beside it. <kbd>←↑→↓</kbd> nudge (<kbd>⇧</kbd> ×5) · <kbd>u</kbd> undo · over a trace, <kbd>r</kbd> reroutes it in KiCad, <kbd>t</kbd> takes it up too · right-drag pans"
        : "";
    const n = this.moves.length;
    const lost = this.moves.filter((m) => m.drc === "unchecked").length;
    const checking = this.moves.filter((m) => m.drc === "pending").length;
    const failed = this.moves.filter((m) => m.drc === "failed").length;
    const last = this.moves[n - 1];
    const drcTag = (m: MoveOut) => ruleTags(m.rules, this.host.fabName());
    const toolName = TOOLS.find((t) => t.tool === this.tool)!.label;
    this.el.hidden = this.tool === "view" && !this.busy; // the tab Changes lists the moves
    if (inUse(this.el, () => this.render())) return;
    const html = `<div class="mv-head"><b>${this.tool === "view" ? "Moves" : toolName}</b>
        <span class="muted small">${n ? `${n} ${n === 1 ? "move" : "moves"} in the batch${checking ? ` · ${checking} checking` : ""}${lost ? ` · ${lost} could not be checked` : ""}${failed ? ` · <b class="warn-text">${failed} breaking a rule</b>` : ""}` : ""}</span></div>
      ${hint ? `<div class="small muted mv-hint">${hint}</div>` : ""}
      ${
        this.tool === "move"
          ? `<div class="mv-row small"><label class="push-toggle"><input type="checkbox" id="pushToggle" ${this.push ? "checked" : ""}/> Push nearby traces aside <kbd>p</kbd></label>
             ${last ? `<span class="mv-last">${drcTag(last)} <button class="linkbtn" id="undoLast">undo last${last.steps > 1 ? ` (${last.steps} edits)` : ""} <kbd>u</kbd></button></span>` : ""}</div>`
          : last
            ? `<div class="mv-row small"><span class="muted">Last move</span> ${drcTag(last)} <button class="linkbtn" id="undoLast">undo</button></div>`
            : ""
      }
      ${last?.rules ? ruleNotes(last.rules, this.host.fabName()) : ""}
      ${this.busy ? `<div class="small"><span class="spinner tiny"></span> ${esc(this.busy)}</div>` : ""}`;
    if (!setHtml(this.el, html)) return;
    this.el.querySelector<HTMLInputElement>("#pushToggle")?.addEventListener("change", (e) => this.setPush((e.target as HTMLInputElement).checked));
    this.el.querySelector("#undoLast")?.addEventListener("click", () => {
      const m = this.moves[this.moves.length - 1];
      if (m) void this.undo(m.id);
    });
  }
}


/** Return-path effect of a move: change in trace length over a reference-plane gap. Fast nets
 *  (the ones the return-gap check warns about) first and bold; others dimmed. */
export function planeHtml(rows: PlaneRow[], live: boolean): string {
  const ch = rows
    .map((p) => ({ ...p, before: p.before ?? 0, after: p.after ?? 0 }))
    .filter((p) => Math.abs(p.after - p.before) >= 0.05)
    .sort((a, b) => Number(b.warned) - Number(a.warned) || Math.abs(b.after - b.before) - Math.abs(a.after - a.before));
  if (!ch.length) return live ? '<span class="muted">Plane gaps: no change</span>' : "";
  const item = (p: PlaneRow) => {
    const d = p.after - p.before;
    const cls = d > 0 ? "warn-text" : "good-text";
    const tip = `${p.name}: ${p.before.toFixed(2)} → ${p.after.toFixed(2)} mm over a gap in its reference plane${p.warned ? "" : " (not a fast net: no warning)"}`;
    return `<b class="pn ${cls}${p.warned ? "" : " slow"}" title="${esc(tip)}">${esc(p.name)} ${d > 0 ? "+" : "−"}${Math.abs(d).toFixed(2)}</b>`;
  };
  return `<span class="plane-row"><span class="muted">Over a plane gap (mm):</span>${ch.map(item).join("")}</span>`;
}

function esc(s: string): string {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);
}

function segDist(p: number[], a: number[], b: number[]): number {
  const dx = b[0] - a[0], dy = b[1] - a[1];
  const L = dx * dx + dy * dy || 1e-12;
  const t = Math.max(0, Math.min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L));
  return Math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy);
}
