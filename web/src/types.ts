export type XY = [number, number];

export interface Shape {
  type: "line" | "polygon" | "circle" | "label";
  layer: string | null;
  coords: any;
  style: "problem" | "context" | "fix" | "measure";
  width: number;
  text: string;
  hatch?: boolean; // copper that goes, or room to keep free
  also?: boolean; // another place with the same fault: a dot, at any zoom
}

/** Where a protection part for a USB connector could go. A place only: nothing is written. */
export interface EsdPlace { status: "found" | "no_room" | "unsure" | "wait" | "not_connected" | "taken" | "see"; connector: string; finding?: string; text?: string; notes?: string[]; ground_via_reason?: string }

export interface Finding {
  esd_place?: EsdPlace | null;
  id: string;
  check: string;
  check_rank: number;
  check_title: string;
  key: string;
  title: string;
  explanation: string;
  metric_name: string;
  metric_value: number;
  metric_unit: string;
  threshold: number | null;
  severity: number;
  confidence: number;
  nets: string[];
  refs: string[];
  layers: string[];
  item_uuids: string[];
  shapes: Shape[];
  fix: string;
  fix_kind: string;
  score: number;
  rank_note: string;
  extra?: Record<string, unknown>;
  stitch_cap?: { nets: string[][]; refused: { reason: string; choice?: string }[] }; // only with a part picked; not whether there is room
  folded: boolean;
  list?: "main" | "notes";
  list_reason?: string; // why it is there: a clause for display
  merged_into?: string | null; // id of the finding that stands for this one: the same fault
  group?: { id: string; title?: string; note?: string; members?: { id: string; name: string; title: string; metric_name: string; metric_value: number; metric_unit: string }[] };
  entry?: { id?: string; connector?: string; title?: string; parts?: string[] }; // several rows about one connector, shown as one
  assumptions: string[];
  bbox: [number, number, number, number] | null;
  preview: Preview | null;
  decision: "accepted" | "skipped" | "waived" | null;
  waiver?: { reason: string; at: number; title: string; check: string };
}

export interface NewVia {
  key: string;
  uuid: string;
  at: [number, number];
  size: number;
  drill: number;
  net: string;
  layers: [string, string];
  serves: string[];
  connects: string[];
  reach: number;
  note: string;
}

export interface NewTrack {
  key: string;
  uuid: string;
  start: [number, number];
  end: [number, number];
  width: number;
  layer: string;
  net: string;
}

export interface ZoneEdit {
  key: string;
  zone_uuid: string;
  layer: string;
  net: string;
  outline: [number, number][];
  removed: [number, number][][];
  fill: [number, number][];
  old_area: number;
  new_area: number;
  width: number;
}

export interface Variant {
  label: string;
  width: number;
  note: string;
  edits: ZoneEdit[];
  after: number;
  saved: number;
  drc?: "pending" | "passed" | "unavailable" | "when_chosen"; // when_chosen: it is checked once you choose it
}

export interface Preview {
  finding_id: string;
  kind: string;
  summary: string;
  vias: NewVia[];
  tracks: NewTrack[];
  variants: Variant[];
  chosen: number;
  unplaced: { uuid: string; at: [number, number]; reason: string; area_mm2?: number; blocked_by?: { kind: string; layer: string; net: string; part: string; uuid: string; missing_mm: number }[]; only_pours?: boolean }[]; // only_pours: a via is possible there if those pours give way
  also?: { metric_name: string; before: number; after: number; unit: string } | null; // stitching: the other of its two numbers
  // stitching: how dense it is planned (mm), the check's threshold, the densest there is, how many vias were shown when it was chosen, and
  // the vias of all densities in their order: [x, y, the distance it is needed for, farthest spot with this fix alone, with the others too, mm² beyond the rule]
  density?: { mm: number; rule: number; floor: number; shown: number | null; steps: [number, number, number, number, number, number][] } | null;
  metric_name: string;
  before: number;
  after: number;
  unit: string;
  drc: "pending" | "passed" | "unavailable"; // unavailable: the check could not run, which is no pass
  drc_notes: string[];
  rules: RulesPassed;
}

/** Which rules a fix or a move has passed. */
export interface RulesPassed {
  project: "pending" | "passed" | "failed" | "not_run";
  fab: "none" | "pending" | "passed" | "failed" | "not_run"; // none: no fab picked
  reason: string; // why it could not run
  notes: RuleNote[];
  warned?: string; // "5 new silkscreen warnings": what a passed fix adds to the project's own warnings
  rejected: RuleNote[]; // what earlier proposals for the same finding broke
}
export interface RuleNote {
  kind: "fab_error" | "project_error" | "project_warning" | "cost_note" | "recommended_note" | "unclear_note" | "cut_note" | "notes_missing";
  text: string;
}

export interface FabBuild { id: string; fab: string; name: string; layers: number; copper_oz: number; source: string; read_on: string }

/** The board as saved, against the fab's published limits. */
export interface FabSummary {
  ran: boolean;
  meets: boolean | null; // null: it, or part of it, could not be checked
  message: string;
  last_gate: string;
  hard_count?: number;
  incomplete?: { title: string; value: string; why: string }[];
  notes_ran?: boolean;
  categories: FabCategory[];
  not_checked?: { title: string; value: string; why: string }[]; // on this board: also what unfilled pours left out
}
export interface FabCategory {
  limit: string;
  kind: "hard" | "cost" | "recommended" | "unclear";
  title: string;
  required: number;
  unit?: string; // of required, smallest and actual; "mm" if absent
  count: number;
  at_least: boolean;
  smallest: number | null;
  note: string;
  examples: { description: string; items: { uuid?: string; description?: string; pos?: { x: number; y: number } }[]; actual: number | null }[];
}
export interface FabState {
  build: string; // "": not checked against a fab
  options: FabBuild[]; // for this board's layer count
  suggested: string | null;
  last_gate: string;
  fab?: string;
  name?: string;
  promise?: string;
  source?: string;
  read_on?: string;
  not_checked?: { title: string; value: string; why: string }[];
  unknown?: { title: string; why: string }[];
  order: { state: "running" | "done"; since: number; summary: FabSummary | null } | null;
}

export interface BatchRecord {
  id: string;
  at: number;
  target: "board" | "copy";
  group: string;
  vias: string[];
  counts?: { vias: number; tracks: number; zones: number };
  findings: { id: string; title: string; metric: string; before: number; after: number; unit: string }[];
  fab_build?: string;
  unfinished?: boolean; // recorded before the write; still set if the setup file could not be updated after it
  held_back: { finding_id: string; title: string; reason: string }[];
  written_to: string;
  restore_point?: string;
  rolled_back: { at: number; removed: number; zones_restored?: number; zones_left?: string[] } | null;
}

export interface Batch {
  items: {
    finding_id: string; title: string; vias: number; tracks: number; zones: number; variant: string | null;
    drc: string; before: number; after: number; unit: string;
  }[];
  stale: string[];
  vias: number;
  tracks: number;
  zones: number;
  ready: boolean;
  history: BatchRecord[];
}

export interface NetRole {
  net: string;
  role: string;
  confidence: number;
  source: string;
  reason: string;
  io_connectors: string[];
  edge_ns: number | null;
  confirmed: boolean;
  display: string;
}

export interface Dielectric {
  name?: string;
  type: string;
  thickness: number | null;
  material: string | null;
  epsilon_r: number | null;
}

export interface Preset {
  id: string;
  fab: string;
  name: string;
  layers: number;
  copper: number[];
  dielectrics: Dielectric[];
  source: string;
  notes: string[];
  read_on: string;
}

export interface ConnectorCand {
  ref: string;
  value: string;
  lib_id: string;
  guess: string;
  why: string;
  pads: number[][];
  through_hole: boolean;
  nets: string[];
  kind: string;
  confirmed: boolean;
}

export interface SetupState {
  sidecar: string;
  saved: boolean;
  guesses: Record<string, { role: string; confidence: number; reason: string }>;
  refused: Record<string, { role: string; why: string }>; // what you said, and why the pins rule it out: it is not used
  presets: Preset[];
  connectors: ConnectorCand[];
  enclosure: string;
  edge_ns: Record<string, number>;
  confirmed: Record<string, number>;
  stackup_choice: { source?: string; preset?: string; dielectrics?: Dielectric[] };
  progress: {
    roles_left: number;
    roles_total: number;
    stackup_needed: boolean;
    connectors_left: number;
    enclosure_needed: boolean;
    done: boolean;
  };
  orphans: string[];
}

export interface SetupPatch {
  roles?: Record<string, string | null>;
  stackup?: { source: string; preset?: string; dielectrics?: Dielectric[] };
  connectors?: Record<string, string | null>;
  enclosure?: string;
  edge_ns?: Record<string, number | null>;
  fab_build?: string; // "": none
  confirm?: string[];
  unconfirm?: string[];
}

/** One pad on a loop's path. ``at`` is the pad's centre. */
export interface LoopStep { ref: string; pin: string; name: string; net: string; at: XY; layer: string; pad: string; value: string; kind: string }
export interface SentStep { ref: string; pin: string; pad?: string }

export interface LoopMeasure {
  area?: number;
  area_of?: "path" | "hull"; // hull: the path crosses itself, so the area is that of its outer outline
  length?: number;
  cap_mm?: number | null; // supply pin to capacitor pad, edge to edge
  layer?: string;
  sides?: number;
  plane?: string | null;
  plane_net?: string | null;
  plane_share?: number | null;
  plane_filled?: boolean | null;
  height?: number | null;
  return?: { on_layer?: string | null; vias?: Record<string, number>; to_via?: number | null } | null;
  basis: "height" | "area" | "none";
  why?: string; // the basis is not the height
}

/** The path the switched current takes round one power stage, as proposed by the server or said by you. */
export interface Loop {
  id: string;
  owner: string;
  kind: string;
  title: string;
  state: "proposed" | "confirmed" | "corrected" | "drawn" | "rejected" | "needs_look";
  user_state: string;
  certain: boolean;
  scored: boolean;
  reason: string;
  unsure: string[];
  notes: string[];
  look: string[]; // what changed since you confirmed it
  tool_reads: string[]; // of a loop of yours the tool would read differently
  switch_net: string;
  node: string; // what to call it: the pins on it
  return_net: string;
  steps: LoopStep[];
  fine: number | null; // the length you said is fine, mm
  quiet: boolean; // it has not grown since: nothing is asked
  cap: string | null;
  larger_cap: { ref: string; value: string; mm: number; length: number } | null;
  missing: "input" | "output" | null;
  nearest: { ref: string; value: string; mm: number; serves: string | null } | null;
  readings: { when: string; steps: SentStep[] }[];
  measured: LoopMeasure;
  reported: { metric: string; value: number; unit: string; limit: number; over_limit: boolean } | null;
  may_move: boolean;
  overlaps?: string[];
  change?: { length: number; area: number; verdict: "better" | "worse" | "mixed" | "same" } | null; // of a tried move, against the board
}
export interface LoopMove { ref: string; dx: number; dy: number; turn: number }
export interface LoopNote { id: string; loop: string; title: string; text: string; moves: LoopMove[]; at: number }
export interface LoopList {
  loops: Loop[];
  ask: string | null; // the loop the one question is about
  rejected: { id: string; owner: string; kind: string }[];
  not_known: { ref: string; reason: string; left: boolean }[];
  notes: LoopNote[];
  sha1: string;
}
export interface LoopOption { ref: string; pin?: string; step?: number; value: string; mm: number; why: string; warning: string }
export interface LoopDetail { alternatives: { ref: string | null; steps: number[]; options: LoopOption[] }[]; larger: Loop | null; step?: Step | null }

/** The way of a loop along the copper (copper_path.py). A loop is missing from ``loops`` until it is measured as it is now. */
export interface CopperLoop { show: boolean; text: string; notes: string[]; confirmed: boolean; length: number | null; straight: number | null; reason: { code: string; text: string } | null; legs: { way: { layer: string; points: XY[] }[] }[] }
export interface CopperReply { sha1: string; state: "ready" | "working" | "fills_stale" | "failed"; loops: Record<string, CopperLoop> }

/** The one next step for a loop over its limit (work/round5/API.md). */
export interface Step {
  kind: "move" | "add_capacitor" | "none";
  text: string;
  confirm_first: boolean;
  move: (LoopMove & { before: number; after: number; unit: string; metric: string }) | null;
  notes?: string[]; // short lines below the text
  why?: { code: string; text: string } | null; // of "none"
  need: Need | null;
}
interface NearPad { ref: string; number: string; net: string; at: XY; layers: string[] }
/** What a new capacitor for a loop has to do. */
export interface Need {
  loop_id: string;
  supply: string;
  return: string;
  near: { supply: NearPad; return: NearPad } | null;
  today: { length: number | null; cap: string | null } | null;
  best?: { length: number } | null; // at the ideal spot: a real place can only be longer
  size?: string; // as the text puts it: "several µF"
  rating?: string; // the part of the text about value and voltage
  min_farads: number;
  volts: { value: number; from: string } | null;
}
export interface LoopCheck { ok: boolean; errors: { step: number; why: string }[]; warnings: string[]; steps: LoopStep[]; sent: SentStep[]; loop: Loop | null }

/** One finding that differs between two versions of the board. */
export interface ChangeRow {
  id: string | null; // in the current analysis; null if it is only in the earlier version
  before_id: string | null;
  check: string;
  title: string;
  change: string; // "1.8 → 4.6 mm"
  unit: string;
  limit: number | null;
  after: number | null;
  judged_by: "metric" | "extent" | "severity";
  bbox: number[] | null;
  top: boolean; // in the top ten of the whole board
  note: string;
}

export interface Changes {
  compared: boolean; // false: there is no earlier version, and only the five fields below are there
  choice: "last" | "opened" | "pinned" | "other";
  seq: number; // counts the saves in this run of the server
  pending: string; // a version is being analysed; what is shown is the comparison before
  error: string;
  kind?: Changes["choice"]; // what the rows were compared with
  baseline?: string;
  baseline_at?: number | null;
  skipped_at?: number; // the last save, passed over because its fills were out of date
  worse?: ChangeRow[];
  new?: ChangeRow[];
  better?: ChangeRow[];
  gone?: ChangeRow[];
  no_longer_checked?: ChangeRow[];
  waiting_for_refill?: ChangeRow[];
  unchanged?: number;
  ignored?: number;
  regrouped?: number;
  baseline_stale?: boolean;
  refill?: string | null;
  headline?: string;
  summary?: string;
}

export interface Versions {
  last: number | null;
  opened: number | null;
  pinned: number | null;
  backups: { name: string; at: number; same: boolean }[];
  commits: { id: string; at: number; subject: string }[];
}

export interface OpenQuestion {
  id: string;
  kind: string; // roles | ground | connector | stackup | enclosure | isolation | loop | grounds | load
  text: string;
  why: string; // what the answer bears on
  evidence: string[];
  nets: string[];
  refs: string[];
  safety: boolean;
  waiting: string[]; // findings of the main list that wait for it
  current: boolean; // false: found on the save before, being worked out again
  answers: { id: string; label: string }[];
}
export interface Questions {
  state: "idle" | "looking" | "question" | "done" | "waiting" | "unfinished" | "failed";
  message: string;
  open: OpenQuestion[];
  current: boolean; // false: they were found on an earlier save
  answered: { id: string; kind: string; text: string; answer: string; label: string; at: number; nets: string[]; refs: string[]; answers: { id: string; label: string }[] }[];
  effect: { id: string; text: string } | null; // what the last answer did
}

export interface Analysis {
  questions?: Questions;
  fab: FabState;
  changes?: Changes;
  version: number; // of this analysis, counted by the server run ``session``
  session: string;
  batch: Batch;
  board: {
    path: string;
    name: string;
    version: string;
    copper_layers: string[];
    thickness: number;
    counts: Record<string, number>;
    fingerprint: { mtime: number; size: number; sha1: string };
  };
  stackup: {
    status: string;
    board_status: string;
    message: string;
    assumed: boolean;
    gaps: Record<string, Record<string, number>>;
    dielectrics: Dielectric[];
    board_dielectrics: Dielectric[];
    suggested_preset: string | null;
    preset: string | null;
  };
  setup: SetupState;
  provisional: boolean;
  warnings?: { code: string; severity: "error" | "warning" | "info"; message: string; action?: string; withheld?: number }[];
  coverage?: { complete: boolean; checks: { check: string; name: string; status: "ran" | "partial" | "withheld" | "failed"; why: string[] }[] };
  lists?: {
    main: string[];
    notes: { count: number; by_type: { type: string; title: string; count: number; ids: string[] }[] };
    empty: { text: string; caveat: string } | null;
  };
  planes: Record<string, { is_plane: boolean; nets: Record<string, number> }>;
  roles: Record<string, NetRole>;
  cable_connectors: string[];
  findings: Finding[];
  errors: { check: string; error: string }[];
  timings: Record<string, number>;
  analysed_at: number;
}

export interface Track { p: number[]; w: number; n: number; u: string }
export interface PadG { poly: number[][]; n: number; u: string; r: string }
export interface ZoneG { poly: number[][]; n: number }

export interface BoardGeom {
  path: string;
  sha1: string; // the file version this copper was read from
  nets: string[];
  copper_layers: string[];
  layers: Record<string, { tracks: Track[]; pads: PadG[]; zones: ZoneG[] }>;
  vias: { at: XY; d: number; h: number; n: number; u: string; l: string[] }[];
  holes: { at: XY; h: number }[];
  footprints: { ref: string; value: string; side: string; bbox: number[] | null; at: XY }[];
  outline: number[][] | null;
  bounds: [number, number, number, number] | null;
}

/** Something an agent working beside you points at. Its words are the agent's or the board file's: text, never HTML. */
export interface Pointer {
  n: number;
  id: string; // f:<finding>, l:<loop> or b:<block of changes>
  label: string;
  note: string;
  bbox: [number, number, number, number] | null;
}

/** A KiCad check that is running. ``expected``: seconds it takes for a board this size, or took last time. */
export interface CheckProgress { what: "fixes" | "moves" | "order" | "write"; since: number; elapsed: number; expected: number | null; now: string[] }

export interface Status {
  caps?: import("./caps").CapsStatus;
  pointer?: Pointer | null;
  guides?: { saved: number; text: string; label: string } | null; // guide lines of a reroute that are saved in the board
  open: boolean;
  session: string;
  sha1?: string;
  moves_version?: number;
  writing?: { what: string; step: string; since: number } | null;
  unreadable?: string; // the file on disk could not be read, and why
  path?: string;
  version?: number;
  check?: { state: "idle" | "running" | "done" | "unavailable" | "error"; message: string; since?: number; stopped?: boolean; progress?: CheckProgress };
  kicad_has_it_open?: boolean;
  kicad_can_reload?: boolean;
  copy_exists?: boolean;
  reranking?: string; // "running" while findings follow an answer about a loop; else why that failed
  stale?: boolean;
  analysed_at?: number;
  file_mtime?: number;
  reason?: string;
  refused?: { path: string; reason: string }; // the board named at the start could not be opened
}
