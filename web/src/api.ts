import type { Analysis, BoardGeom, Loop, LoopCheck, LoopDetail, LoopList, LoopMove, RulesPassed, SentStep, SetupPatch, Status, BatchRecord, Versions } from "./types";

/** The server has one open board. Every call names the one this window shows, and is refused if another window changed it. */
export const conn = {
  board: "",
  onLost: () => {}, // the server did not answer
  onSwitched: () => {}, // it has another board open
};

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const board: Record<string, string> = conn.board ? { "X-Board": encodeURIComponent(conn.board) } : {};
  let r: Response;
  try {
    r = await fetch(path, { ...init, headers: { "Content-Type": "application/json", ...board, ...(init?.headers ?? {}) } });
  } catch {
    conn.onLost();
    throw new Error("the advisor server does not answer");
  }
  if (r.status === 412) conn.onSwitched();
  if (!r.ok) {
    let msg = `${r.status} ${r.statusText}`;
    try {
      const body = await r.json();
      if (body?.detail) msg = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* not JSON */
    }
    throw new Error(msg);
  }
  return r.json() as Promise<T>;
}

export interface MoveOut {
  name?: string; // readable net name, as the findings use
  id: string;
  kind: "track" | "zone" | "via";
  layer: string;
  net: string;
  requested: number;
  offset: number;
  note: string;
  before: number[][][];
  after: number[][][];
  width: number;
  status: "proposed" | "approved";
  drc: "pending" | "passed" | "failed" | "unchecked";
  drc_notes: string[];
  rules: RulesPassed | null; // null while it is being checked
  zone: { removed: number[][][] } | null;
  fill_cuts: { net: string; area: number; removed: number[][][] }[];
  before_w: number[];
  after_w: number[];
  plane: PlaneRow[];
  steps: number;
  via_uuid?: string;
  via_from?: [number, number] | null;
  via_to?: [number, number] | null;
  via_size?: number;
  new_vias?: { at: [number, number]; size: number; drill: number; net: string }[];
}
/** A queued move that no longer applies to the board as it was saved. */
export interface DroppedMove { id: string; kind: string; layer: string; name: string; note: string; reason: string }
export interface PlaneRow { net: string; name: string; layer: string; role: string; warned: boolean; before: number; after: number }
export interface Preview { ok: boolean; reason?: string; after?: number[][][]; after_w?: number[]; width?: number; plane?: PlaneRow[]; plane_gaps?: number[][][]; kind?: string; offset?: number; cuts?: number[][][]; note?: string;
  via_to?: [number, number] | null; via_size?: number; new_vias?: { at: [number, number]; size: number; drill: number }[] }
export interface Hit { kind: "track" | "zone" | "via"; uuid: string; edge?: number; layer: string; net: string; width?: number; pts: number[][]; at?: [number, number]; size?: number }

const post = (body: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(body) });

export interface Handoff { ripped: number; guide_lines: number; segments: number; layer: string; net: string; length: number; ripped_up: boolean; shown?: string[]; highlighted?: boolean }
export const kicadRefill = () => call<{ ok: boolean; analysis: unknown }>("/api/kicad/refill", { method: "POST", body: "{}" });

export const moveApi = {
  pick: (at: [number, number], layers: string[], tol: number) => call<{ hit: Hit | null }>("/api/moves/pick", post({ at, layers, tol })),
  plan: (hit: Hit, grab: [number, number], drop: [number, number], push = true) =>
    call<{ move: MoveOut; moves: MoveOut[] }>("/api/moves/plan", post({ kind: hit.kind, uuid: hit.uuid, edge: hit.edge ?? 0, grab, drop, push })),
  preview: (hit: Hit, grab: [number, number], drop: [number, number], push = true) =>
    call<Preview>("/api/moves/preview", post({ kind: hit.kind, uuid: hit.uuid, edge: hit.edge ?? 0, grab, drop, push })),
  decide: (id: string, action: "approve" | "reject") => call<{ moves: MoveOut[] }>("/api/moves/decide", post({ id, action })),
  list: () => call<{ moves: MoveOut[]; version: number; dropped: DroppedMove[] }>("/api/moves"),
  droppedSeen: () => call<unknown>("/api/moves/dropped/seen", { method: "POST" }),
};

export interface ViaOpt { size: number; drill: number; sources: string[]; count: number; default: boolean }
export interface CapOpt { lib_id: string; value: string; footprint: string; description: string; used: number; source: string; farads: number | null; size: string; suits: boolean }
export interface PartsChoice { gnd_via?: { size: number; drill: number }; stitch_cap?: { lib_id: string; value: string; footprint: string } }
export const partsApi = {
  options: () => call<{ vias: ViaOpt[]; caps: CapOpt[]; chosen: PartsChoice }>("/api/parts"),
  choose: (c: PartsChoice) => call<unknown>("/api/parts", { method: "POST", body: JSON.stringify({ gnd_via: c.gnd_via ?? null, stitch_cap: c.stitch_cap ?? null }) }),
};

/** Stitching capacitors. Every call but ``get`` and ``cancel`` starts a job; /api/status says how it goes. */
export const capsApi = {
  get: () => call<import("./caps").Caps>("/api/caps"),
  plan: () => call<unknown>("/api/caps/plan", post({ ids: null })),
  accept: (ids: string[], between: string[] = []) => call<unknown>("/api/caps/accept", post({ ids, between })),
  restore: (refs: string[]) => call<unknown>("/api/caps/restore", post({ refs })),
  sync: () => call<unknown>("/api/caps/sync", post({})),
  undo: (batch: string) => call<unknown>("/api/caps/undo", post({ batch })),
  cancel: () => call<unknown>("/api/caps/cancel", post({})),
};

export const loopApi = {
  list: () => call<LoopList>("/api/loops"),
  pins: () => call<{ sha1: string; pins: Record<string, string> }>("/api/loops/pins"),
  detail: (id: string) => call<LoopDetail>("/api/loops/detail", post({ id })),
  validate: (b: { id?: string; steps?: SentStep[]; return_net?: string; whole?: boolean; swap?: [string, string] }) => call<LoopCheck>("/api/loops/validate", post(b)),
  tryMove: (id: string, moves: LoopMove[]) => call<Loop>("/api/loops/try", post({ id, moves })),
  decide: (b: { action: string; id?: string; steps?: SentStep[]; return_net?: string }) => call<{ loops: LoopList; id: string }>("/api/loops/decide", post(b)),
  keepNote: (id: string, moves: LoopMove[]) => call<LoopList>("/api/loops/note", post({ id, moves })),
  dropNote: (remove: string) => call<LoopList>("/api/loops/note", post({ remove })),
};

/** Pours of one net on one layer. ``pieces`` are those of ``min_area`` or more. */
export interface PieceNet { net: string; role: string; filled: boolean; links: { ref: string; kind: string; nets: string[] }[]; area: number; pieces: number; smaller: number; largest: number; weak: number; ties: number }
/** Joined pour copper. ``fills`` and ``tracks`` are positions in the layer's lists of ``BoardGeom``. */
export interface Piece { net: string; area: number; share: number; ties: number; tie_at: [number, number][]; through: string[]; fills: number[]; tracks: number[]; bbox: [number, number, number, number]; colour: number }
export interface LayerPieces { nets: PieceNet[]; pieces: Piece[] }
export interface PiecesReply { sha1: string; min_area: number; weak_ties: number; layers: Record<string, LayerPieces> }

export const api = {
  answer: (id: string, answer: string) => call<Analysis>("/api/questions/answer", post({ id, answer })),
  unanswer: (id: string) => call<Analysis>("/api/questions/undo", post({ id })),
  planePieces: () => call<PiecesReply>("/api/planes/pieces"),
  status: () => call<Status>("/api/status", { signal: AbortSignal.timeout(8000) }),
  analysis: () => call<Analysis>("/api/analysis"),
  board: () => call<BoardGeom>("/api/board"),
  open: (path: string) => call<Analysis>("/api/open", { method: "POST", body: JSON.stringify({ path }) }),
  setup: (patch: SetupPatch) => call<Analysis>("/api/setup", { method: "POST", body: JSON.stringify(patch) }),
  reanalyse: () => call<Analysis>("/api/reanalyse", { method: "POST" }),
  versions: () => call<Versions>("/api/changes/versions"),
  compareWith: (kind: string, value: string) => call<Analysis>("/api/changes/compare", post({ kind, value })),
  projects: () => call<{ root: string; projects: { name: string; path: string; mtime: number }[] }>("/api/projects"),
  kicadSwitch: (beside = false) =>
    call<{ done?: string; needs?: "choice"; open_board?: string; open_path?: string | null; project?: string }>("/api/kicad/switch", {
      method: "POST",
      body: JSON.stringify({ beside }),
    }),
  kicadSwitchConfirm: () => call<{ done: string }>("/api/kicad/switch/confirm", { method: "POST", body: "{}" }),
  kicadStatus: () => call<{ connected: boolean; message?: string; open_board?: string; same_board?: boolean; version?: string }>("/api/kicad/status"),
  decide: (id: string, action: string, reason = "", variant: number | null = null, ids: string[] = []) =>
    call<Analysis>("/api/decide", { method: "POST", body: JSON.stringify({ id, action, reason, variant, ids }) }),
  applyBatch: (target: "board" | "copy", overwrite = false) =>
    call<{ record: BatchRecord; analysis: Analysis }>("/api/batch/apply", { method: "POST", body: JSON.stringify({ target, overwrite }) }),
  stopCheck: () => call<unknown>("/api/check/cancel", { method: "POST" }),
  retryCheck: () => call<Analysis>("/api/check/retry", { method: "POST" }),
  rollback: (batch_id: string) => call<Analysis>("/api/batch/rollback", { method: "POST", body: JSON.stringify({ batch_id }) }),
  openInKiCad: (path?: string) => call<{ opened: string }>("/api/kicad/open", { method: "POST", body: JSON.stringify({ path: path ?? null }) }),
  kicadHandoff: (body: { finding_id?: string; uuids?: string[]; rip_up: boolean }) =>
    call<Handoff>("/api/kicad/handoff", { method: "POST", body: JSON.stringify(body) }),
  kicadRestoreView: () =>
    call<{ layers: boolean; highlight_cleared: boolean }>("/api/kicad/view/restore", { method: "POST", body: "{}" }),
  kicadClearGuides: (save = false) =>
    call<{ removed: number; saved: boolean }>("/api/kicad/guides/clear", { method: "POST", body: JSON.stringify({ save }) }),
  kicadSelect: (uuids: string[]) =>
    call<{ selected: number; requested: number; zoomed: boolean }>("/api/kicad/select", {
      method: "POST",
      body: JSON.stringify({ uuids, zoom: true }),
    }),
};
